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

    async def connect(**options):
        conn = Connection(POSTGRES_URL, transport_options={"table_prefix": prefix, **options})
        await conn.connect()
        opened.append(conn)
        return conn

    yield connect
    for conn in opened:
        await conn.close()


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
    async def test_an_acked_message_is_deleted(self, connect, prefix):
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
        await publish(conn, queue, {"n": 1}, eta=time.time() + 1.5)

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
