"""Integration tests for the PostgreSQL transport against a live database.

Each test gets tables of its own through a unique ``table_prefix`` and drops
them afterwards, so tests never see each other's messages.
"""

import asyncio
import contextlib
import os
import time
import uuid
from urllib.parse import urlsplit

import pytest

from kombu import Connection, Exchange, Queue
from kombu.exceptions import InconsistencyError
from kombu.transport.postgres import Transport
from kombu.utils.postgres import SyncPool
from tests.proxy import Proxy

psycopg = pytest.importorskip("psycopg")

pytestmark = pytest.mark.asyncio(loop_scope="function")

POSTGRES_URL = os.environ.get(
    "KOMBU_TEST_POSTGRES_URL",
    "postgresql://postgres:postgres@localhost:5432/kombu_test",
)


@pytest.fixture
def prefix():
    prefix = f"kt_{uuid.uuid4().hex[:12]}_"
    yield prefix
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        for table in ("message", "binding", "broadcast"):
            conn.execute(f'DROP TABLE IF EXISTS "{prefix}{table}"')


@pytest.fixture
async def connect(prefix):
    """Open connections that share the test's tables; all are closed afterwards."""
    opened = []

    async def connect(url=POSTGRES_URL, **options):
        conn = Connection(url, transport_options={"table_prefix": prefix, **options})
        await conn.connect()
        opened.append(conn)
        return conn

    yield connect
    for conn in opened:
        await conn.close()


@pytest.fixture
def proxy():
    proxy = Proxy(POSTGRES_URL, 5432)
    yield proxy
    proxy.close()


def terminate_connections(application_name):
    """Ends the connections and returns their number once the server has closed them."""
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        return conn.execute(
            "SELECT count(*) FILTER (WHERE pg_terminate_backend(pid, 5000)) FROM pg_stat_activity"
            " WHERE application_name = %s AND pid <> pg_backend_pid()",
            (application_name,),
        ).fetchone()[0]


def rows(prefix, where="true"):
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        return conn.execute(f'SELECT count(*) FROM "{prefix}message" WHERE {where}').fetchone()[0]


async def publish(conn, queue, *bodies, **properties):
    channel = await conn.default_channel()
    await queue.declare(channel)
    async with conn.Producer(auto_declare=False) as producer:
        for body in bodies:
            await producer.publish(body, routing_key=queue.routing_key, exchange=queue.exchange, **properties)


async def consume(conn, queue, count, timeout=5.0, ack=True, prefetch_count=None):
    received = []

    async def on_message(body, message):
        received.append((body, message))
        if ack:
            await message.ack()

    consumer = conn.Consumer([queue], callbacks=[on_message], prefetch_count=prefetch_count)
    await consumer.consume()
    deadline = time.monotonic() + timeout
    while len(received) < count and time.monotonic() < deadline:
        with contextlib.suppress(TimeoutError):
            await conn.drain_events(timeout=max(deadline - time.monotonic(), 0.01))
    await consumer.cancel()
    return received


def direct_queue(name="q"):
    exchange = Exchange(f"ex-{name}", type="direct")
    return Queue(name, exchange=exchange, routing_key=name)


class TestPublishConsume:
    @pytest.mark.parametrize("task_factory", [None, asyncio.eager_task_factory])
    async def test_an_acked_message_is_deleted(self, connect, prefix, task_factory):
        asyncio.get_running_loop().set_task_factory(task_factory)
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1}, {"n": 2})

        received = await consume(conn, queue, 2)

        assert [body for body, _ in received] == [{"n": 1}, {"n": 2}]
        assert rows(prefix) == 0

    async def test_a_message_to_the_default_exchange_reaches_the_named_queue(self, connect):
        conn = await connect()
        queue = Queue("plain")
        channel = await conn.default_channel()
        await queue.declare(channel)
        async with conn.Producer(auto_declare=False) as producer:
            await producer.publish({"n": 1}, routing_key="plain")

        assert [body for body, _ in await consume(conn, queue, 1)] == [{"n": 1}]

    async def test_a_topic_exchange_routes_by_pattern(self, connect):
        conn = await connect()
        exchange = Exchange("topics", type="topic")
        eu = Queue("eu", exchange=exchange, routing_key="orders.eu.*")
        everything = Queue("all", exchange=exchange, routing_key="orders.#")
        channel = await conn.default_channel()
        await eu.declare(channel)
        await everything.declare(channel)
        async with conn.Producer(exchange=exchange, auto_declare=False) as producer:
            await producer.publish({"to": "eu"}, routing_key="orders.eu.de")
            await producer.publish({"to": "us"}, routing_key="orders.us.ny")

        assert [body for body, _ in await consume(conn, eu, 1)] == [{"to": "eu"}]
        assert [body for body, _ in await consume(conn, everything, 2)] == [{"to": "eu"}, {"to": "us"}]

    async def test_a_durable_exchange_without_bindings_refuses_the_message(self, connect):
        conn = await connect()
        channel = await conn.default_channel()
        exchange = Exchange("nowhere", type="direct")
        await exchange.declare(channel)

        with pytest.raises(InconsistencyError):
            await channel.publish(b'{"body": "x"}', exchange="nowhere", routing_key="x")

    async def test_a_content_type_only_the_consumer_accepts_is_delivered_without_a_warning(self, connect, caplog):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1}, serializer="pickle")
        received = []
        consumer = conn.Consumer(
            [queue], callbacks=[lambda body, message: received.append(body)], accept=["pickle"], no_ack=True
        )
        await consumer.consume()

        await conn.drain_events(timeout=5)

        assert received == [{"n": 1}]
        assert caplog.messages == []

    async def test_a_higher_priority_is_delivered_first(self, connect):
        conn = await connect()
        queue = direct_queue()
        channel = await conn.default_channel()
        await queue.declare(channel)
        async with conn.Producer(auto_declare=False) as producer:
            for priority in (1, 9, 5):
                await producer.publish(
                    {"p": priority},
                    exchange=queue.exchange,
                    routing_key=queue.routing_key,
                    priority=priority,
                )

        received = await consume(conn, queue, 3, prefetch_count=1)

        assert [body["p"] for body, _ in received] == [9, 5, 1]

    async def test_a_publish_wakes_an_idle_consumer_at_once(self, connect):
        consumer_conn = await connect(polling_interval=30)
        producer_conn = await connect()
        queue = direct_queue()
        channel = await consumer_conn.default_channel()
        await queue.declare(channel)
        received = []
        consumer = consumer_conn.Consumer([queue], callbacks=[lambda body, message: received.append(body)], no_ack=True)
        await consumer.consume()
        await asyncio.sleep(0.5)

        async def publish_soon():
            await asyncio.sleep(0.2)
            await publish(producer_conn, queue, {"n": 1})

        started = time.monotonic()
        task = asyncio.create_task(publish_soon())
        await consumer_conn.drain_events(timeout=10)
        await task

        assert received == [{"n": 1}]
        assert time.monotonic() - started < 2

    async def test_a_channel_knows_the_exchanges_that_another_declared(self, connect):
        conn = await connect()
        queue = Queue("news-1", exchange=Exchange("news", type="fanout"))
        await queue.declare(await conn.default_channel())
        other_channel = await conn.channel()
        async with conn.Producer(channel=other_channel, auto_declare=False) as producer:
            await producer.publish({"n": 1}, exchange="news", routing_key="")

        assert [body for body, _ in await consume(conn, queue, 1)] == [{"n": 1}]

    async def test_publishers_at_the_same_time_wake_the_consumers_of_all_their_queues(self, connect):
        consuming, publishing = await connect(polling_interval=60), await connect()
        queues = [direct_queue(f"q{n}") for n in range(8)]
        channel = await consuming.default_channel()
        for queue in queues:
            await queue.declare(channel)
        received = asyncio.Queue()
        consumer = consuming.Consumer(queues, callbacks=[lambda body, message: received.put_nowait(body)], no_ack=True)
        await consumer.consume()
        with contextlib.suppress(TimeoutError):
            await consuming.drain_events(timeout=1)

        async def drain():
            while True:
                await consuming.drain_events()

        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            draining = group.create_task(drain())
            for n, queue in enumerate(queues):
                group.create_task(publish(publishing, queue, n))
            bodies = [await received.get() for _ in queues]
            draining.cancel()

        assert sorted(bodies) == list(range(8))

    async def test_a_queue_name_too_long_for_a_notification_does_not_disturb_other_queues(self, connect, prefix):
        conn = await connect()
        async with conn.Producer(auto_declare=False) as producer:
            await producer.publish(1, exchange="", routing_key="x" * 8100)

        await publish(conn, direct_queue(), 2)

        assert rows(prefix, "queue = 'q'") == 1

    async def test_a_channel_without_a_prefetch_limit_receives_all_messages_before_an_ack(self, connect):
        conn = await connect(synchronous_commit="off")
        queue = direct_queue()
        await publish(conn, queue, *range(120))

        received = await consume(conn, queue, 120, ack=False, prefetch_count=0)

        assert [body for body, _ in received] == list(range(120))


class TestRejectAndRedelivery:
    async def test_a_requeued_message_comes_back_marked_redelivered(self, connect):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1})
        channel = await conn.default_channel()

        first = await channel.get(queue.name)
        await first.reject(requeue=True)
        second = await channel.get(queue.name)

        assert first.delivery_info["redelivered"] is False
        assert second.delivery_info["redelivered"] is True
        assert second.headers["x-delivery-count"] == 1
        await second.ack()

    async def test_a_rejected_message_is_dropped(self, connect, prefix):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1})
        channel = await conn.default_channel()

        message = await channel.get(queue.name)
        await message.reject(requeue=False)

        assert rows(prefix) == 0

    async def test_an_unacked_message_returns_after_the_visibility_timeout(self, connect):
        options = {"visibility_timeout": 1, "requeue_check_interval": 0.2}
        holder = await connect(**options)
        other = await connect(**options)
        queue = direct_queue()
        await publish(holder, queue, {"n": 1})
        held = await (await holder.default_channel()).get(queue.name)
        assert held is not None

        received = await consume(other, queue, 1, timeout=5)

        assert [body for body, _ in received] == [{"n": 1}]
        assert received[0][1].delivery_info["redelivered"] is True

    async def test_a_live_channel_keeps_its_claim_past_the_visibility_timeout(self, connect):
        options = {"visibility_timeout": 1.5, "requeue_check_interval": 0.2}
        holder = await connect(**options)
        other = await connect(**options)
        queue = direct_queue()
        await publish(holder, queue, {"n": 1})
        received = await consume(holder, queue, 1, ack=False, prefetch_count=1)
        assert len(received) == 1

        assert await consume(other, queue, 1, timeout=3) == []
        await received[0][1].ack()

    async def test_a_message_over_the_delivery_limit_is_dropped(self, connect, prefix):
        conn = await connect(delivery_limit=2)
        queue = direct_queue()
        await publish(conn, queue, {"n": 1})
        channel = await conn.default_channel()

        for _ in range(2):
            message = await channel.get(queue.name)
            await message.reject(requeue=True)
        received = await consume(conn, queue, 1, timeout=1)

        assert received == []
        assert rows(prefix) == 0

    async def test_get_drops_a_message_over_the_delivery_limit(self, connect, prefix):
        conn = await connect(delivery_limit=1)
        queue = direct_queue()
        await publish(conn, queue, {"n": 1})
        channel = await conn.default_channel()
        await (await channel.get(queue.name)).reject(requeue=True)

        assert await channel.get(queue.name) is None
        assert rows(prefix) == 0

    async def test_prefetched_messages_put_back_unseen_do_not_count_as_delivered(self, connect):
        conn = await connect(delivery_limit=1)
        queue = direct_queue()
        await publish(conn, queue, {"n": 1}, {"n": 2}, {"n": 3})
        assert len(await consume(conn, queue, 1, prefetch_count=5)) == 1

        received = await consume(conn, queue, 2, prefetch_count=5)

        assert [body for body, _ in received] == [{"n": 2}, {"n": 3}]
        assert [message.delivery_info["redelivered"] for _, message in received] == [False, False]

    async def test_a_message_the_channel_let_go_of_returns_while_it_holds_another(self, connect):
        options = {"visibility_timeout": 1, "requeue_check_interval": 0.2}
        holder = await connect(**options)
        other = await connect(**options)
        queue = direct_queue()
        await publish(holder, queue, {"n": 1}, {"n": 2})
        assert len(await consume(holder, queue, 1, ack=False, prefetch_count=1)) == 1
        channel = await holder.default_channel()
        channel._delivered.clear()
        assert await channel.get(queue.name) is not None

        received = await consume(other, queue, 1, timeout=5)

        assert [body for body, _ in received] == [{"n": 1}]

    async def test_a_no_ack_consumer_leaves_the_messages_it_has_not_received(self, connect, prefix):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, *({"n": n} for n in range(5)))
        received = []
        consumer = conn.Consumer(
            [queue], callbacks=[lambda body, message: received.append(body)], no_ack=True, prefetch_count=10
        )
        await consumer.consume()
        await conn.drain_events(timeout=5)
        await consumer.cancel()

        assert received == [{"n": 0}]
        assert rows(prefix) == 4

    async def test_an_ack_and_a_no_ack_consumer_of_one_queue_receive_each_message_once(self, connect, prefix):
        conn = await connect(visibility_timeout=1, requeue_check_interval=0.2)
        queue = direct_queue()
        await publish(conn, queue, *range(6))
        received = []

        async def on_message(body, message):
            received.append(body)
            await message.ack()

        for no_ack in (True, False):
            await conn.Consumer([queue], callbacks=[on_message], no_ack=no_ack, prefetch_count=10).consume()
        deadline = time.monotonic() + 2.5
        while (remaining := deadline - time.monotonic()) > 0:
            with contextlib.suppress(TimeoutError):
                await conn.drain_events(timeout=remaining)

        assert received == list(range(6))
        assert rows(prefix) == 0

    async def test_a_locked_row_delays_only_the_renewal_of_its_own_claim(self, connect, prefix):
        conn = await connect(visibility_timeout=6, requeue_check_interval=0.2)
        queue = direct_queue()
        await publish(conn, queue, 1, 2)
        assert len(await consume(conn, queue, 2, ack=False, prefetch_count=2)) == 2

        with psycopg.connect(POSTGRES_URL) as acking:
            (first_deadline,) = acking.execute(
                f'SELECT visible_at FROM "{prefix}message" ORDER BY id LIMIT 1 FOR UPDATE'
            ).fetchone()
            renewed = f"visible_at > '{first_deadline}'::timestamptz + interval '0.5 seconds'"
            await asyncio.sleep(2.5)
            assert rows(prefix, renewed) == 1
        await asyncio.sleep(0.8)

        assert rows(prefix, renewed) == 2

    async def test_the_error_of_a_callback_reaches_the_caller_and_the_message_stays_unacked(self, connect):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1})
        channel = await conn.channel()

        def fail(body, message):
            raise RuntimeError("no database")

        await channel.basic_consume(queue.name, callback=fail)
        with pytest.raises(RuntimeError, match="no database"):
            await channel.drain_events(timeout=5)
        await channel.close()

        assert [body for body, _ in await consume(conn, queue, 1)] == [{"n": 1}]

    async def test_recover_without_requeue_is_refused(self, connect):
        channel = await (await connect()).default_channel()

        with pytest.raises(NotImplementedError):
            await channel.basic_recover(requeue=False)

    async def test_a_channel_with_ack_and_no_ack_consumers_claims_from_either(self, connect):
        conn = await connect()
        acked, unacked = direct_queue("acked"), direct_queue("unacked")
        await publish(conn, acked, {"n": 1})
        channel = await conn.default_channel()
        await unacked.declare(channel)
        received = []
        for queue, no_ack in ((acked, False), (unacked, True)):
            consumer = conn.Consumer(
                [queue], channel=channel, callbacks=[lambda body, message: received.append(body)], no_ack=no_ack
            )
            await consumer.consume()

        assert await channel.drain_events(timeout=0) is True
        assert received == [{"n": 1}]

    async def test_closing_a_channel_puts_its_messages_back(self, connect, prefix):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1}, {"n": 2})
        channel = await conn.channel()
        assert await channel.get(queue.name) is not None

        await channel.close()

        assert rows(prefix, "visible_at IS NULL") == 2


class TestDelayedDelivery:
    async def test_a_message_with_a_near_eta_goes_to_the_consumer_at_once(self, connect):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1}, eta=time.time() + 30)

        received = await consume(conn, queue, 1, timeout=2)

        assert [body for body, _ in received] == [{"n": 1}]

    async def test_a_message_with_a_distant_eta_waits_until_then(self, connect):
        conn = await connect(requeue_check_interval=0.2, delayed_delivery_threshold=0.5)
        queue = direct_queue()
        await publish(conn, queue, {"n": 1}, eta=time.time() + 3)

        assert await consume(conn, queue, 1, timeout=0.6) == []
        received = await consume(conn, queue, 1, timeout=5)

        assert [body for body, _ in received] == [{"n": 1}]


class TestSharing:
    async def test_two_consumers_split_the_messages_without_overlap(self, connect):
        first = await connect()
        second = await connect()
        queue = direct_queue()
        await publish(first, queue, *({"n": n} for n in range(200)))

        async def take(conn):
            return [body["n"] for body, _ in await consume(conn, queue, 200, timeout=3, prefetch_count=10)]

        a, b = await asyncio.gather(take(first), take(second))

        assert not set(a) & set(b)
        assert sorted(a + b) == list(range(200))

    async def test_prefetch_caps_what_a_channel_holds(self, connect, prefix):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, *({"n": n} for n in range(10)))

        received = await consume(conn, queue, 10, timeout=1, ack=False, prefetch_count=3)

        assert len(received) == 3
        assert rows(prefix, "claimed_by IS NOT NULL") == 3

    async def test_a_fanout_message_reaches_every_bound_queue(self, connect):
        first = await connect()
        second = await connect()
        exchange = Exchange("broadcast", type="fanout", durable=False)
        queues = [
            Queue(f"bc-{uuid.uuid4().hex}", exchange=exchange, auto_delete=True),
            Queue(f"bc-{uuid.uuid4().hex}", exchange=exchange, auto_delete=True),
        ]
        received = {0: [], 1: []}
        consumers = []
        for index, (conn, queue) in enumerate(zip((first, second), queues, strict=True)):
            consumer = conn.Consumer(
                [queue],
                callbacks=[lambda body, message, index=index: received[index].append(body)],
                no_ack=True,
            )
            await consumer.consume()
            consumers.append(consumer)
        await asyncio.sleep(0.5)

        async with first.Producer(exchange=exchange, auto_declare=False) as producer:
            await producer.publish({"hello": "all"}, routing_key="")
        for conn in (first, second):
            await conn.drain_events(timeout=5)

        assert received == {0: [{"hello": "all"}], 1: [{"hello": "all"}]}

    async def test_a_second_fanout_exchange_does_not_replay_its_older_messages(self, connect, prefix):
        listener = await connect()
        sender = await connect()
        first = Exchange("first", type="fanout", durable=False)
        second = Exchange("second", type="fanout", durable=False)
        received = []

        async def listen_to(exchange):
            queue = Queue(f"bc-{uuid.uuid4().hex}", exchange=exchange, auto_delete=True)
            await listener.Consumer(
                [queue], callbacks=[lambda body, message: received.append(body)], no_ack=True
            ).consume()

        await listen_to(first)
        await asyncio.sleep(0.5)
        async with sender.Producer(exchange=second) as producer:
            await producer.publish({"sent": "before"}, routing_key="")
        await listen_to(second)
        with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE query LIKE %s", (f"LISTEN %{prefix}%",)
            )
        with contextlib.suppress(TimeoutError):
            await listener.drain_events(timeout=2)
        async with sender.Producer(exchange=second) as producer:
            await producer.publish({"sent": "after"}, routing_key="")
        await listener.drain_events(timeout=5)

        assert received == [{"sent": "after"}]

    async def test_a_consumer_restores_its_binding_after_another_worker_dropped_it(self, connect, prefix):
        conn = await connect(requeue_check_interval=0.2)
        queue = Queue("expiring", exchange=Exchange("ex-expiring", type="direct"), routing_key="expiring", expires=1.5)
        consumer = conn.Consumer([queue], callbacks=[lambda body, message: None])
        await consumer.consume()
        with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
            admin.execute(f'DELETE FROM "{prefix}binding" WHERE queue = %s', (queue.name,))
            async with asyncio.timeout(10):
                while not admin.execute(f'SELECT 1 FROM "{prefix}binding" WHERE queue = %s', (queue.name,)).fetchall():
                    await asyncio.sleep(0.1)
        await consumer.cancel()


class TestQueues:
    async def test_purge_removes_the_waiting_messages(self, connect, prefix):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1}, {"n": 2}, {"n": 3})
        channel = await conn.default_channel()

        assert await channel.queue_purge(queue.name) == 3
        assert rows(prefix) == 0

    async def test_delete_if_empty_keeps_a_queue_with_messages(self, connect, prefix):
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, {"n": 1})
        channel = await conn.default_channel()

        assert await channel.queue_delete(queue.name, if_empty=True) == 0
        assert await channel.queue_delete(queue.name) == 1
        assert rows(prefix) == 0


class TestLostServer:
    async def test_a_server_that_falls_silent_holds_up_neither_the_consumer_nor_the_close(self, connect, proxy):
        conn = await connect(proxy.url, connect_timeout=1)
        queue = direct_queue()
        await publish(conn, queue, 1)
        assert len(await consume(conn, queue, 1, ack=False)) == 1
        await conn.Consumer([queue], callbacks=[lambda body, message: None]).consume()
        proxy.fall_silent()

        async with asyncio.timeout(15):
            with pytest.raises(TimeoutError):
                await conn.drain_events(timeout=1)
            await conn.close()

    async def test_the_close_of_many_channels_waits_only_once_for_a_silent_server(self, connect, proxy):
        conn = await connect(proxy.url, connect_timeout=3)
        queue = direct_queue()
        await publish(conn, queue, *range(4))
        for _ in range(4):
            assert await (await conn.channel()).get(queue.name) is not None
        proxy.fall_silent()
        unanswered = asyncio.ensure_future(conn.transport.fetch("SELECT 1"))
        await asyncio.sleep(2.5)

        async with asyncio.timeout(2.5):
            await conn.close()
        with pytest.raises(conn.connection_errors):
            await unanswered

    async def test_a_statement_without_an_answer_ends_as_a_lost_connection(self, connect, proxy):
        conn = await connect(proxy.url)
        proxy.fall_silent()

        async with asyncio.timeout(10):
            with pytest.raises(conn.connection_errors):
                await conn.transport.fetch("SELECT 1", answer_timeout=1)

    async def test_a_server_that_only_reads_counts_as_a_lost_connection(self, connect):
        queue = direct_queue()
        await publish(await connect(), queue, 1)
        separator = "&" if urlsplit(POSTGRES_URL).query else "?"
        standby = await connect(f"{POSTGRES_URL}{separator}options=-c%20default_transaction_read_only%3Don")

        with pytest.raises(standby.connection_errors):
            await consume(standby, queue, 1)

    async def test_the_first_publish_after_a_restart_succeeds(self, connect, prefix, monkeypatch):
        monkeypatch.setenv("PGAPPNAME", prefix)
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, 1)
        assert terminate_connections(prefix) == 1

        await publish(conn, queue, 2)

        assert rows(prefix) == 2

    async def test_a_close_after_a_restart_gives_unacked_messages_back(self, connect, prefix, monkeypatch):
        monkeypatch.setenv("PGAPPNAME", prefix)
        conn = await connect()
        queue = direct_queue()
        await publish(conn, queue, 1)
        assert len(await consume(conn, queue, 1, ack=False)) == 1
        assert terminate_connections(prefix) >= 1

        await conn.close()

        assert rows(prefix, "claimed_by IS NULL") == 1

    async def test_a_failed_connect_says_why_at_once(self, connect):
        missing = urlsplit(POSTGRES_URL)._replace(path="/no_such_database").geturl()

        async with asyncio.timeout(5):
            with pytest.raises(psycopg.OperationalError, match="no_such_database"):
                await connect(missing)


class TestPool:
    async def test_threads_get_the_connections_in_the_order_they_asked(self):
        served = []

        def use(pool, name):
            with pool.connection():
                served.append(name)

        with SyncPool(POSTGRES_URL, connect_timeout=5, min_size=0, max_size=1) as pool:
            async with asyncio.TaskGroup() as group:
                with pool.connection():
                    for name in range(4):
                        group.create_task(asyncio.to_thread(use, pool, name))
                        await asyncio.sleep(0.2)

        assert served == [0, 1, 2, 3]

    async def test_all_threads_that_wait_learn_at_once_why_connecting_failed(self):
        missing = urlsplit(POSTGRES_URL)._replace(path="/no_such_database").geturl()

        with SyncPool(missing, connect_timeout=5, min_size=0, max_size=1) as pool:
            async with asyncio.timeout(10):
                errors = await asyncio.gather(
                    *(asyncio.to_thread(pool.getconn) for _ in range(5)), return_exceptions=True
                )

        assert [type(error) for error in errors] == [psycopg.OperationalError] * 5


class TestTables:
    async def test_unlogged_tables_are_created_unlogged(self, connect, prefix):
        await connect(unlogged=True)

        with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
            persistence = conn.execute(
                "SELECT relname, relpersistence FROM pg_class WHERE relname = ANY(%s) ORDER BY relname",
                ([f"{prefix}binding", f"{prefix}broadcast", f"{prefix}message"],),
            ).fetchall()

        assert persistence == [
            (f"{prefix}binding", "u"),
            (f"{prefix}broadcast", "u"),
            (f"{prefix}message", "u"),
        ]

    async def test_many_connections_create_the_tables_at_once(self, connect, prefix):
        await asyncio.gather(*(connect() for _ in range(5)))

        assert rows(prefix) == 0

    @pytest.mark.parametrize(
        "options",
        [{"table_prefix": "p" * 50}, {"schema": "s" * 64}, {"delivery_limit": 0}, {"delivery_limit": "3"}],
    )
    async def test_options_postgres_cannot_honor_are_refused(self, options):
        with pytest.raises(ValueError):
            Transport(POSTGRES_URL, **options)

    async def test_a_long_schema_and_prefix_get_a_short_notify_channel(self):
        schema = f"kt_{uuid.uuid4().hex[:12]}_{'s' * 34}"
        conn = Connection(POSTGRES_URL, transport_options={"schema": schema})
        try:
            await conn.connect()
            queue = direct_queue()
            await publish(conn, queue, {"n": 1})

            assert [body for body, _ in await consume(conn, queue, 1)] == [{"n": 1}]
        finally:
            await conn.close()
            with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
                admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

    async def test_close_shuts_the_pool_when_a_channel_fails_to_close(self, connect, monkeypatch):
        conn = await connect()
        channel = await conn.channel()

        async def fail():
            raise RuntimeError("closing failed")

        monkeypatch.setattr(channel, "close", fail)

        with pytest.raises(RuntimeError):
            await conn.transport.close()
        assert not conn.transport.is_connected

    async def test_synchronous_commit_applies_to_the_pool_connections(self, connect):
        conn = await connect(synchronous_commit="off")

        async with conn.transport.pool.connection() as pooled:
            cursor = await pooled.execute("SHOW synchronous_commit")
            setting = (await cursor.fetchone())[0]

        assert setting == "off"

    async def test_a_role_without_create_on_the_database_uses_its_own_existing_schema(self):
        name = f"kt_{uuid.uuid4().hex[:12]}"
        url = urlsplit(POSTGRES_URL)
        with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
            admin.execute(f"CREATE ROLE {name} LOGIN PASSWORD 'pw'")
            admin.execute(f"CREATE SCHEMA {name} AUTHORIZATION {name}")
        try:
            conn = Connection(
                url._replace(netloc=f"{name}:pw@{url.hostname}:{url.port}").geturl(),
                transport_options={"schema": name},
            )
            await conn.connect()
            await conn.close()

            with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
                tables = admin.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = %s ORDER BY tablename",
                    (name,),
                ).fetchall()
            assert tables == [("kombu_binding",), ("kombu_broadcast",), ("kombu_message",)]
        finally:
            with psycopg.connect(POSTGRES_URL, autocommit=True) as admin:
                admin.execute(f"DROP SCHEMA {name} CASCADE")
                admin.execute(f"DROP ROLE {name}")
