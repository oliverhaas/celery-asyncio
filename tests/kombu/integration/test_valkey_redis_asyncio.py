"""Integration tests for pure asyncio Redis transport."""

import asyncio
import os
import re
from contextlib import suppress
from time import time
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from kombu import Connection, Consumer, Exchange, Queue
from kombu.exceptions import InconsistencyError, OperationalError
from kombu.transport import valkey_redis
from kombu.utils.json import dumps as json_dumps

pytestmark = pytest.mark.asyncio(loop_scope="function")

REDIS_URL = os.environ.get("KOMBU_TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.fixture
async def connection():
    """Create a connection fixture."""
    conn = Connection(REDIS_URL)
    await conn.connect()
    yield conn
    await conn.close()


@pytest.fixture
async def channel(connection):
    """Create a channel fixture."""
    return await connection.channel()


class TestConnection:
    """Test Connection class."""

    async def test_connect(self):
        """Test basic connection."""
        async with Connection(REDIS_URL) as conn:
            assert conn.is_connected
            assert conn.transport is not None

    async def test_connect_and_close(self):
        """Test connect and close."""
        conn = Connection(REDIS_URL)
        await conn.connect()
        assert conn.is_connected
        await conn.close()
        assert not conn.is_connected

    @pytest.mark.parametrize("scheme", ["redis+socket", "valkey+socket"])
    async def test_a_unix_socket(self, scheme, tmp_path, channel):
        server = urlparse(REDIS_URL)

        async def forward(reader, writer):
            with suppress(ConnectionError):
                while data := await reader.read(65536):
                    writer.write(data)
            writer.close()

        async def serve(reader, writer):
            up_reader, up_writer = await asyncio.open_connection(server.hostname, server.port)
            await asyncio.gather(forward(reader, up_writer), forward(up_reader, writer))

        path = tmp_path / "redis.sock"
        queue = f"socket-{uuid4()}"
        async with (
            await asyncio.start_unix_server(serve, path),
            Connection(f"{scheme}://{path}?virtual_host={server.path.strip('/')}") as conn,
        ):
            await (await conn.channel()).publish(b"{}", exchange="", routing_key=queue)

        assert await channel.queue_purge(queue) == 1

    async def test_closing_the_connection_finishes_the_channel_work(self):
        """A channel does broker work as it closes: this must still reach Redis.

        Unacked messages go back on the queue and auto-delete queues that it
        consumed are removed. A transport that drops its clients before draining
        its channels turns all of it into a warning and leaves the queue behind.
        """
        conn = Connection(REDIS_URL)
        await conn.connect()
        channel = await conn.default_channel()
        queue = Queue("test_close_autodelete", durable=False, auto_delete=True)
        await channel.declare_queue(queue)
        await channel.basic_consume("test_close_autodelete", callback=lambda *args: None)
        queue_key = channel._queue_key("test_close_autodelete")
        await channel.client.zadd(queue_key, {"leftover": 1})
        assert await channel.client.exists(queue_key) == 1

        probe = Connection(REDIS_URL)
        await probe.connect()
        probe_channel = await probe.default_channel()
        try:
            await conn.close()
            assert await probe_channel.client.exists(queue_key) == 0
        finally:
            await probe.close()

    async def test_channel(self, connection):
        """Test creating a channel."""
        channel = await connection.channel()
        assert channel is not None
        assert channel.client is not None


@pytest.mark.parametrize("scheme", ["redis", "valkey"])
class TestFullPool:
    @pytest.fixture
    async def small_connection(self, scheme):
        url = REDIS_URL.replace("redis://", f"{scheme}://")
        async with Connection(url, transport_options={"max_connections": 2}) as conn:
            yield conn

    async def test_more_publishes_than_max_connections_wait_and_none_fails(self, small_connection):
        channel = await small_connection.default_channel()
        await channel.queue_purge("test_full_pool")

        await asyncio.gather(*(small_connection.Producer().publish(i, routing_key="test_full_pool") for i in range(50)))

        assert await channel.queue_purge("test_full_pool") == 50

    async def test_a_command_waiting_for_a_connection_fails_when_the_transport_closes(self, small_connection):
        channel = await small_connection.default_channel()
        client = channel.client
        commands = [asyncio.create_task(client.blpop("test_full_pool_empty", 5)) for _ in range(2)]
        commands += [asyncio.create_task(client.ping()) for _ in range(5)]
        await asyncio.sleep(0.1)

        await small_connection.close()

        for command in commands[2:]:
            with pytest.raises(small_connection.connection_errors, match="closed"):
                await asyncio.wait_for(command, 1)
        await asyncio.gather(*commands, return_exceptions=True)
        assert not any(c.is_connected for c in client.connection_pool._available_connections)


class TestChannel:
    """Test Channel class."""

    async def test_publish_and_get(self, channel):
        """Test publish and get message."""
        queue_name = "test_publish_and_get"

        # Clean up first
        await channel.queue_purge(queue_name)

        # Publish a message (body must be valid JSON since content-type is application/json)
        message = (
            b'{"body": {"key": "hello"}, "content-type": "application/json", '
            b'"content-encoding": "utf-8", "properties": {}, "headers": {}}'
        )
        await channel.publish(message, exchange="", routing_key=queue_name)

        # Get the message
        msg = await channel.get(queue_name, no_ack=True)
        assert msg is not None
        assert msg.payload == {"key": "hello"}

        # Clean up
        await channel.queue_purge(queue_name)

    async def test_queue_purge(self, channel):
        """Test queue purge."""
        queue_name = "test_queue_purge"

        # Publish some messages
        message = (
            b'{"body": {"v": "test"}, "content-type": "application/json", '
            b'"content-encoding": "utf-8", "properties": {}, "headers": {}}'
        )
        await channel.publish(message, exchange="", routing_key=queue_name)
        await channel.publish(message, exchange="", routing_key=queue_name)
        await channel.publish(message, exchange="", routing_key=queue_name)

        # Purge
        count = await channel.queue_purge(queue_name)
        assert count == 3

    async def test_ack_message(self, channel):
        """Test message acknowledgment."""
        queue_name = "test_ack_message"
        await channel.queue_purge(queue_name)

        # Publish
        message = (
            b'{"body": {"v": "ack_test"}, "content-type": "application/json", '
            b'"content-encoding": "utf-8", "properties": {}, "headers": {}}'
        )
        await channel.publish(message, exchange="", routing_key=queue_name)

        # Get without auto-ack
        msg = await channel.get(queue_name, no_ack=False)
        assert msg is not None

        # Should be in delivered (unacked tracking)
        assert msg.delivery_tag in channel._delivered

        # Ack it
        await msg.ack()

        # Should no longer be in delivered
        assert msg.delivery_tag not in channel._delivered
        assert msg.acknowledged

        await channel.queue_purge(queue_name)

    async def test_reject_message(self, channel):
        """Test message rejection with requeue."""
        queue_name = "test_reject_message"
        await channel.queue_purge(queue_name)

        # Publish
        message = (
            b'{"body": {"v": "reject_test"}, "content-type": "application/json", '
            b'"content-encoding": "utf-8", "properties": {}, "headers": {}}'
        )
        await channel.publish(message, exchange="", routing_key=queue_name)

        # Get without auto-ack
        msg = await channel.get(queue_name, no_ack=False)
        assert msg is not None

        # Reject with requeue
        await msg.reject(requeue=True)

        # Message should be back in queue
        msg2 = await channel.get(queue_name, no_ack=True)
        assert msg2 is not None

        await channel.queue_purge(queue_name)


class TestProducer:
    """Test Producer class."""

    async def test_publish(self, connection):
        """Test Producer publish."""
        queue_name = "test_producer_publish"
        channel = await connection.channel()
        await channel.queue_purge(queue_name)

        async with connection.Producer() as producer:
            await producer.publish(
                {"hello": "world"},
                routing_key=queue_name,
            )

        # Verify message
        msg = await channel.get(queue_name, no_ack=True)
        assert msg is not None
        assert msg.payload == {"hello": "world"}

        await channel.queue_purge(queue_name)

    async def test_publish_with_serializer(self, connection):
        """Test Producer with different serializer."""
        queue_name = "test_producer_serializer"
        channel = await connection.channel()
        await channel.queue_purge(queue_name)

        async with connection.Producer(serializer="json") as producer:
            await producer.publish(
                {"key": "value", "number": 42},
                routing_key=queue_name,
            )

        msg = await channel.get(queue_name, no_ack=True)
        assert msg is not None
        assert msg.payload["key"] == "value"
        assert msg.payload["number"] == 42

        await channel.queue_purge(queue_name)


class TestConsumer:
    """Test Consumer class."""

    async def test_consume(self, connection):
        """Test Consumer consume."""
        queue_name = "test_consumer_consume"
        channel = await connection.channel()
        await channel.queue_purge(queue_name)

        received = []

        def callback(body, message):
            received.append(body)

        queue = Queue(queue_name)

        # Publish first
        async with connection.Producer() as producer:
            await producer.publish({"test": "message"}, routing_key=queue_name)

        # Consume
        async with connection.Consumer([queue], callbacks=[callback]):
            # One iteration should deliver the message
            try:
                await asyncio.wait_for(
                    connection.drain_events(timeout=2),
                    timeout=5,
                )
            except Exception:
                pass  # Timeout is expected

        assert len(received) == 1
        assert received[0] == {"test": "message"}

        await channel.queue_purge(queue_name)

    async def test_a_content_type_only_the_consumer_accepts_is_delivered_without_a_warning(
        self, connection, channel, caplog
    ):
        caplog.set_level("WARNING", logger="kombu")
        queue_name = f"test_consumer_accept_{uuid4()}"
        await connection.Producer(channel=channel).publish({"n": 1}, routing_key=queue_name, serializer="pickle")
        received = []
        consumer = connection.Consumer(
            [Queue(queue_name)],
            channel=channel,
            callbacks=[lambda body, message: received.append(body)],
            accept=["pickle"],
            no_ack=True,
        )
        await consumer.consume()

        await channel.drain_events(timeout=5)

        assert received == [{"n": 1}]
        assert caplog.messages == []

    async def test_consumer_arguments_of_another_broker_are_accepted(self, channel):
        queue_name = f"test_consumer_arguments_{uuid4()}"
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)
        received = []
        await channel.basic_consume(
            queue_name,
            callback=lambda body, message: received.append(message),
            no_ack=True,
            arguments={"x-priority": 5},
        )

        assert await channel.drain_events(timeout=5)

        assert len(received) == 1


class TestSimpleQueue:
    """Test SimpleQueue class."""

    async def test_put_and_get(self, connection):
        """Test SimpleQueue put and get."""
        async with connection.SimpleQueue("test_simple_queue") as queue:
            await queue.put({"hello": "simple"})

            msg = await queue.get(timeout=5)
            assert msg is not None
            assert msg.payload == {"hello": "simple"}
            await msg.ack()

            await queue.clear()

    async def test_get_nowait_empty(self, connection):
        """Test get_nowait on empty queue."""
        async with connection.SimpleQueue("test_simple_empty") as queue:
            await queue.clear()

            with pytest.raises(queue.Empty):
                await queue.get_nowait()

    async def test_multiple_messages(self, connection):
        """Test multiple messages through SimpleQueue."""
        async with connection.SimpleQueue("test_simple_multi") as queue:
            await queue.clear()

            # Put multiple messages
            for i in range(5):
                await queue.put({"index": i})

            received = set()
            for _ in range(5):
                msg = await queue.get(timeout=5)
                received.add(msg.payload["index"])
                await msg.ack()

            assert received == {0, 1, 2, 3, 4}

            await queue.clear()


class TestExchangeTypes:
    """Test exchange type routing."""

    async def test_direct_exchange(self, connection):
        """Test direct exchange routing."""
        queue_name = "test_direct_exchange_queue"
        exchange_name = "test_direct_exchange"

        channel = await connection.channel()
        await channel.queue_purge(queue_name)

        # Declare exchange and queue
        exchange = Exchange(exchange_name, type="direct")
        await channel.declare_exchange(exchange)

        # Bind queue to exchange
        await channel.queue_bind(
            queue=queue_name,
            exchange=exchange_name,
            routing_key="test.key",
        )

        # Publish to exchange
        async with connection.Producer(exchange=exchange) as producer:
            await producer.publish(
                {"data": "direct"},
                routing_key="test.key",
            )

        # Should receive message
        msg = await channel.get(queue_name, no_ack=True)
        assert msg is not None
        assert msg.payload["data"] == "direct"

        await channel.queue_purge(queue_name)

    async def test_direct_exchange_with_no_bindings_raises(self, channel):
        """PORT-PLAN fix 7.

        A direct binding is known to exist by name, so an empty table means the
        state is inconsistent, not that the message has nowhere to go. Dropping
        it silently loses work; InconsistencyError lets Connection.ensure
        redeclare and retry.
        """
        exchange_name = "test_direct_exchange_unbound"
        await channel.declare_exchange(Exchange(exchange_name, type="direct"))

        with pytest.raises(InconsistencyError):
            await channel.publish(JSON_MESSAGE, exchange=exchange_name, routing_key="nobody.listens")

    async def test_topic_exchange_with_no_bindings_is_silent(self, channel):
        """PORT-PLAN fix 7.

        Only direct is special. An empty topic table is the normal AMQP state
        for an exchange whose queues were all unbound, so the publish is
        discarded as kombu decided in PR #1404.
        """
        exchange_name = "test_topic_exchange_unbound"
        await channel.declare_exchange(Exchange(exchange_name, type="topic"))

        await channel.publish(JSON_MESSAGE, exchange=exchange_name, routing_key="nobody.listens")

    async def test_topic_exchange_pattern_matching(self, channel):
        """Test topic exchange pattern matching."""
        from kombu.transport.base import topic_match

        assert topic_match("user.created", "user.*") is True
        assert topic_match("user.created", "user.#") is True
        assert topic_match("user.profile.updated", "user.#") is True
        assert topic_match("user.created", "order.*") is False
        assert topic_match("user.profile.updated", "user.*") is False

    async def test_a_fanout_bind_leaves_no_binding_table(self, channel):
        """PORT-PLAN feature 10.

        Fanout delivery is one XADD to the stream and never reads the table,
        while every worker binds a fresh amq.gen-* pidbox queue to celeryev.
        A table nothing reads and nothing prunes grows for the cluster's life.
        """
        exchange_name = "test_fanout_no_binding_table"
        await channel.declare_exchange(Exchange(exchange_name, type="fanout"))

        await channel.queue_bind(queue="amq.gen-current", exchange=exchange_name)

        assert await channel.client.exists(channel._binding_key(exchange_name)) == 0
        assert "amq.gen-current" in channel._fanout_queues

    async def test_a_fanout_message_published_before_the_first_drain_arrives(self):
        """The pidbox pattern: subscribe, publish, then drain for the reply.

        Reading the stream from "$" meant the read only ever saw what was
        published while it was blocked, so a control command or an event that
        landed between two drains was dropped.
        """
        received = []
        async with Connection(REDIS_URL) as conn:
            exchange = Exchange("test_fanout_gap", type="fanout", durable=False)
            queue = Queue(
                "test_fanout_gap_q",
                exchange=exchange,
                routing_key="",
                durable=False,
                auto_delete=True,
            )
            channel = await conn.default_channel()
            consumer = Consumer(channel, [queue], callbacks=[lambda b, m: received.append(b)], no_ack=True)
            await consumer.consume()

            async with conn.Producer(channel=channel) as producer:
                await producer.publish({"hi": 1}, exchange=exchange, routing_key="", declare=[])

                deadline = time() + 5
                while not received and time() < deadline:
                    with suppress(TimeoutError):
                        await conn.drain_events(timeout=0.2)
                assert received == [{"hi": 1}]

                received.clear()
                await producer.publish({"hi": 2}, exchange=exchange, routing_key="", declare=[])

            deadline = time() + 5
            while not received and time() < deadline:
                with suppress(TimeoutError):
                    await conn.drain_events(timeout=0.2)
            assert received == [{"hi": 2}]

            await channel.client.delete(channel._fanout_stream_key("test_fanout_gap"))


async def load_bindings(channel, exchange):
    return [(queue, routing_key) for queue, routing_key, _ in await channel._load_bindings(exchange)]


class TestFanoutDelivery:
    async def test_a_failing_callback_does_not_cost_another_queue_of_the_exchange_its_message(self, channel):
        exchange = Exchange(f"fanout-{uuid4()}", type="fanout")
        await channel.declare_exchange(exchange)
        seen = []

        def explode(body, message):
            seen.append(message.delivery_info["routing_key"])
            raise ValueError("bad event")

        for name in ("one", "two"):
            await channel.declare_queue(Queue(name, exchange))
            await channel.basic_consume(name, callback=explode, no_ack=True)
        await channel.publish(JSON_MESSAGE, exchange=exchange.name, routing_key="")

        with pytest.raises(ValueError, match="bad event"):
            await channel.drain_events(timeout=5)

        assert sorted(seen) == ["one", "two"]
        await channel.client.delete(channel._fanout_stream_key(exchange.name))

    async def test_a_backlog_does_not_hold_up_control_commands(self, channel):
        name, exchange = "test_backlog", Exchange(f"control-{uuid4()}", type="fanout")
        await channel.queue_purge(name)
        for _ in range(300):
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=name)
        await channel.declare_exchange(exchange)
        await channel.declare_queue(Queue("control", exchange))
        commands = []
        await channel.basic_consume("control", callback=lambda *args: commands.append(args))
        await channel.basic_consume(name, callback=lambda *args: None, no_ack=True)
        await channel.drain_events(timeout=5)

        for number in range(1, 4):
            await channel.publish(JSON_MESSAGE, exchange=exchange.name, routing_key="")
            while len(commands) < number:
                assert await channel.drain_events(timeout=0)

        assert await channel.client.zcard(channel._queue_key(name)) > 0
        await channel.queue_purge(name)
        await channel.client.delete(channel._fanout_stream_key(exchange.name))


class TestBindingLifetime:
    """PORT-PLAN feature 8c: bindings carry a staleness deadline."""

    async def test_a_binding_whose_queue_expired_is_pruned_on_read(self, channel):
        """Celery's control clients each bind a unique reply queue and never unbind it."""
        exchange_name = "test_binding_prune"
        await channel.declare_exchange(Exchange(exchange_name, type="direct"))
        binding_key = channel._binding_key(exchange_name)
        await channel.client.delete(binding_key)

        await channel.queue_bind(queue="q-live", exchange=exchange_name, routing_key="rk")
        # What a control client that exited mid-call leaves behind.
        abandoned = channel._binding_member("rk", "q-abandoned")
        await channel.client.zadd(binding_key, {abandoned: time() - 1})

        assert await load_bindings(channel, exchange_name) == [("q-live", "rk")]
        assert await channel.client.zscore(binding_key, abandoned) is None

    async def test_a_queue_without_expires_keeps_its_binding(self, channel):
        """It has no owner that could refresh it, and no deadline that could drop it."""
        exchange_name = "test_binding_no_expiry"
        await channel.declare_exchange(Exchange(exchange_name, type="direct"))
        binding_key = channel._binding_key(exchange_name)
        await channel.client.delete(binding_key)

        await channel.queue_bind(queue="q1", exchange=exchange_name, routing_key="rk")

        member = channel._binding_member("rk", "q1")
        assert await channel.client.zscore(binding_key, member) == float("inf")
        assert await load_bindings(channel, exchange_name) == [("q1", "rk")]

    async def test_the_bindings_of_an_older_version_are_taken_over_once(self, own_db):
        first, second = [await conn.default_channel() for conn in own_db]
        old_key = first._prefixed("_kombu.binding.ex")
        old = {first._binding_member(key, f"q-{key}"): score for key, score in (("a", "inf"), ("b", time() + 60))}
        await first.client.zadd(old_key, old)

        assert sorted(await load_bindings(first, "ex")) == [("q-a", "a"), ("q-b", "b")]
        await first.queue_delete("q-a")
        await first.queue_unbind("q-b", "ex", "b")
        await second.queue_bind("q-new", "ex", "new")

        assert await load_bindings(second, "ex") == [("q-new", "new")]
        assert await first.client.zcard(old_key) == 2

    async def test_the_bindings_of_celery_are_left_alone(self, own_db):
        channel = await own_db[0].default_channel()
        key, member = channel._prefixed("_kombu.binding.ex"), channel._binding_member("rk", "of-celery")
        await channel.client.sadd(key, member)

        await channel.queue_bind("ours", "ex", "rk")
        assert await load_bindings(channel, "ex") == [("ours", "rk")]
        await channel.queue_delete("of-celery")
        await channel.queue_unbind("of-celery", "ex", "rk")
        await channel.exchange_delete("ex")

        assert await channel.client.smembers(key) == {member.encode()}

    async def test_a_refresh_pushes_the_deadline_out(self, channel):
        exchange_name = "test_binding_refresh"
        await channel.declare_exchange(Exchange(exchange_name, type="direct"))
        binding_key = channel._binding_key(exchange_name)
        await channel.client.delete(binding_key)
        queue = Queue("q-refreshed", exchange=Exchange(exchange_name, type="direct"), routing_key="rk")
        queue.queue_arguments = {"x-expires": 20_000}
        await channel.declare_queue(queue)

        member = channel._binding_member("rk", "q-refreshed")
        before = await channel.client.zscore(binding_key, member)
        await asyncio.sleep(0.05)
        await channel._refresh_queue_expires()

        assert await channel.client.zscore(binding_key, member) > before

    async def test_a_transient_direct_exchange_drops_instead_of_raising(self, channel):
        """A pidbox reply exchange loses its binding the moment the control client leaves."""
        exchange_name = "test_binding_transient"
        await channel.declare_exchange(Exchange(exchange_name, type="direct", durable=False))
        await channel.client.delete(channel._binding_key(exchange_name))

        await channel.publish(JSON_MESSAGE, exchange=exchange_name, routing_key="nobody.listens")

    async def test_a_deleted_exchange_does_not_get_its_bindings_back(self, channel):
        await channel.queue_purge("test_deleted_ex_q")
        await channel.declare_exchange(Exchange("test_deleted_ex", type="topic"))
        for exchange in ("test_deleted_ex", "test_kept_ex"):
            await channel.queue_bind("test_deleted_ex_q", exchange, "a.b")

        await channel.exchange_delete("test_deleted_ex")
        await channel.declare_exchange(Exchange("test_deleted_ex", type="topic"))
        await channel.publish(json_dumps({"body": "1"}).encode(), "test_deleted_ex", "a.b")

        try:
            assert await channel.get("test_deleted_ex_q") is None
            assert await channel.client.exists(channel._binding_key("test_deleted_ex")) == 0
            assert [exchange for exchange, _ in channel._binding_members["test_deleted_ex_q"]] == ["test_kept_ex"]
        finally:
            await channel.exchange_delete("test_kept_ex")

    async def test_a_publish_restores_a_binding_the_table_lost(self, channel):
        exchange_name = "test_binding_restore"
        exchange = Exchange(exchange_name, type="topic")
        await channel.declare_exchange(exchange)
        binding_key = channel._binding_key(exchange_name)
        await channel.declare_queue(Queue("q-restored", exchange=exchange, routing_key="restore.#"))
        await channel.queue_purge("q-restored")
        await channel.client.delete(binding_key)

        await channel.publish(JSON_MESSAGE, exchange=exchange_name, routing_key="restore.me")

        message = await channel.get("q-restored", no_ack=True)
        bindings = await load_bindings(channel, exchange_name)
        await channel.queue_delete("q-restored")
        await channel.client.delete(binding_key)
        assert message is not None
        assert message.payload == {"v": "x"}
        assert bindings == [("q-restored", "restore.#")]


JSON_MESSAGE = (
    b'{"body": {"v": "x"}, "content-type": "application/json", '
    b'"content-encoding": "utf-8", "properties": {}, "headers": {}}'
)


class TestMessageLifetime:
    @pytest.fixture(autouse=True)
    def short_lifetimes(self, monkeypatch):
        monkeypatch.setattr(valkey_redis, "MIN_QUEUE_EXPIRES", 600)
        monkeypatch.setattr(valkey_redis, "MESSAGE_LIFETIME_MARGIN", 0.4)
        monkeypatch.setattr(valkey_redis, "MESSAGE_RENEWAL_INTERVAL", 0.2)
        monkeypatch.setattr(valkey_redis, "MESSAGE_RENEWAL_BATCH", 50)

    async def test_messages_live_as_long_as_their_queue_and_not_much_longer(self):
        name, backlog = "test_message_lifetime", 300
        async with Connection(REDIS_URL) as conn:
            channel = await conn.default_channel()
            await channel.queue_purge(name)
            await channel.declare_queue(Queue(name, expires=0.6))
            index_key = channel._messages_index_key(name)
            await channel.publish(envelope("x", eta=time() + 3600), exchange="", routing_key=name)
            [delayed] = [tag.decode() for tag in await channel.client.zrange(index_key, 0, -1)]
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=name)
            unacked = await channel.get(name, no_ack=False)
            for _ in range(backlog):
                await channel.publish(JSON_MESSAGE, exchange="", routing_key=name)
            keys = [channel._message_key(tag.decode()) for tag in await channel.client.zrange(index_key, 0, -1)]
            lifetime = await channel.client.pttl(channel._message_key(delayed)) / 1000

            await asyncio.sleep(lifetime * 2)

            assert await channel.client.exists(*keys) == len(keys) == backlog + 2
            for tag in (unacked.delivery_tag, delayed):
                await expire_visibility(channel, name, tag)
            await run_sweep(channel, name)
            received = [await channel.get(name, no_ack=False) for _ in keys]
            assert None not in received
            assert {unacked.delivery_tag, delayed} < {message.delivery_tag for message in received}

        async with Connection(REDIS_URL) as conn:
            client = (await conn.default_channel()).client
            left = [index_key, *keys]
            assert await client.exists(*left) == len(left)
            await asyncio.sleep(lifetime + 1)
            assert await client.exists(*left) == 0

    async def test_a_declare_renews_the_messages_unless_another_did_for_this_x_expires(self, monkeypatch):
        monkeypatch.setattr(valkey_redis, "MESSAGE_RENEWAL_INTERVAL", 60)
        name, renewed = "test_message_renewal", []
        async with Connection(REDIS_URL) as conn:
            channel = await conn.default_channel()
            await channel.queue_purge(name)
            await channel.client.delete(channel._messages_renewed_key(name))
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=name)
            [tag] = await channel.client.zrange(channel._messages_index_key(name), 0, -1)
            for expires in (30, 30, 60, 30):
                await channel.client.pexpire(channel._message_key(tag.decode()), 5_000)
                await (await conn.channel()).declare_queue(Queue(name, expires=expires))
                renewed.append(await channel.client.pttl(channel._message_key(tag.decode())) > 5_000)
            await channel.queue_delete(name)

        assert renewed == [True, False, True, False]

    async def test_a_queue_keeps_the_longest_x_expires_of_its_processes(self):
        name, ttls = "test_longest_expires", []
        async with Connection(REDIS_URL) as conn:
            short, long = await conn.channel(), await conn.channel()
            await short.queue_delete(name)
            await short.publish(JSON_MESSAGE, exchange="", routing_key=name)

            async def note_ttls():
                keys = short._queue_key(name), short._messages_index_key(name)
                ttls.append([round(await short.client.ttl(key), -1) for key in keys])

            for channel, expires in ((short, 30), (long, 60)):
                await channel.declare_queue(Queue(name, expires=expires))
                await note_ttls()
            await short._refresh_queue_expires()
            await note_ttls()
            await short.publish(JSON_MESSAGE, exchange="", routing_key=name)
            await note_ttls()
            await short.queue_delete(name)

        assert ttls == [[30, 30], [60, 60], [60, 60], [60, 60]]


def envelope(body, **properties):
    return json_dumps({"body": json_dumps(body), "content-type": "application/json", "properties": properties}).encode()


async def run_sweep(channel, queue):
    """Run one enqueue_due_messages pass over ``queue``.

    The sweep only visits queues that have a consumer, so register one. Its
    callback is never invoked: the sweep moves tags between keys and does not
    deliver.
    """
    channel._consumers["sweep-probe"] = (queue, lambda *args: None, False)
    try:
        return await channel._enqueue_due_messages()
    finally:
        del channel._consumers["sweep-probe"]


async def expire_visibility(channel, queue, delivery_tag):
    """Backdate a delivery's visibility deadline so the next sweep restores it."""
    await channel.client.zadd(channel._messages_index_key(queue), {delivery_tag: 0})


class TestDeliveryTracking:
    """Regressions for the fixes ported from celery-redis-plus (see PORT-PLAN.md)."""

    async def test_acking_after_a_restore_cancels_the_restored_copy(self, channel):
        """PORT-PLAN fix 1."""
        queue_name = "test_ack_cancels_restore"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

        msg = await channel.get(queue_name, no_ack=False)
        assert msg is not None
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 0

        # The consumer is still working on it when the deadline passes, so the
        # sweep puts a second poppable copy back in the queue.
        await expire_visibility(channel, queue_name, msg.delivery_tag)
        stats = await run_sweep(channel, queue_name)
        assert (stats.enqueued, stats.redelivered) == (1, 1)
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 1

        # The ack has to cancel that copy, or a second worker runs the task.
        await msg.ack()
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 0

        await channel.queue_purge(queue_name)

    @pytest.mark.parametrize("task_factory", [None, asyncio.eager_task_factory])
    async def test_acks_sent_together_remove_every_message(self, channel, task_factory):
        """Acks made at once share one script call and each still does its whole job."""
        asyncio.get_running_loop().set_task_factory(task_factory)
        queue_name = "test_acks_sent_together"
        await channel.queue_purge(queue_name)
        for _ in range(5):
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)
        messages = [await channel.get(queue_name, no_ack=False) for _ in range(5)]
        # Two of them outlive their deadline, so the sweep restores a copy of each.
        for msg in messages[:2]:
            await expire_visibility(channel, queue_name, msg.delivery_tag)
        await run_sweep(channel, queue_name)
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 2

        script = await channel._get_ack_script()
        with patch.object(channel, "_ack_script", wraps=script) as sent:
            await asyncio.gather(*(msg.ack() for msg in messages))

        assert sent.call_count == 1
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 0
        assert await channel.client.zcard(channel._messages_index_key(queue_name)) == 0
        for msg in messages:
            assert not await channel.client.exists(channel._message_key(msg.delivery_tag))

        await channel.queue_purge(queue_name)

    async def test_rejecting_without_requeue_cancels_the_restored_copy(self, channel):
        """PORT-PLAN fix 1, the other caller of the ack script."""
        queue_name = "test_reject_cancels_restore"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

        msg = await channel.get(queue_name, no_ack=False)
        assert msg is not None

        await expire_visibility(channel, queue_name, msg.delivery_tag)
        await run_sweep(channel, queue_name)
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 1

        await msg.reject(requeue=False)
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 0

        await channel.queue_purge(queue_name)

    @pytest.mark.parametrize("dated", [None, 1], ids=["not in the index", "due"])
    async def test_a_claim_gives_the_message_a_full_visibility_timeout(self, channel, dated):
        queue_name = "test_claim_dates_the_message"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)
        index_key = channel._messages_index_key(queue_name)
        if dated is None:
            await channel.client.delete(index_key)
        else:
            await channel.client.zadd(index_key, dict.fromkeys(await channel.client.zrange(index_key, 0, -1), dated))

        msg = await channel.get(queue_name, no_ack=False)

        deadline = time() + channel._visibility_timeout + channel._requeue_check_interval
        assert await channel.client.zscore(index_key, msg.delivery_tag) == pytest.approx(deadline, abs=30)
        await msg.ack()

    async def test_a_backlogged_message_is_not_counted_as_redelivered(self, channel):
        """PORT-PLAN fix 3."""
        queue_name = "test_backlog_not_redelivered"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

        index_key = channel._messages_index_key(queue_name)
        [tag_raw] = await channel.client.zrange(index_key, 0, -1)
        tag = tag_raw.decode() if isinstance(tag_raw, bytes) else tag_raw

        # Nobody consumed it. It is still in the queue, waiting behind a
        # backlog, and its deadline passes. That is not a redelivery.
        await expire_visibility(channel, queue_name, tag)
        stats = await run_sweep(channel, queue_name)

        assert (stats.enqueued, stats.redelivered) == (0, 0)
        counter = await channel.client.hget(channel._message_key(tag), "delivery_count")
        assert int(counter or 0) == 0

        # The deadline still moves forward, or every cycle re-checks the tag.
        assert await channel.client.zscore(index_key, tag) > 0

        await channel.queue_purge(queue_name)

    async def test_a_no_ack_delivery_leaves_nothing_behind(self, channel):
        """PORT-PLAN fix 4."""
        queue_name = "test_no_ack_dequeues"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

        msg = await channel.get(queue_name, no_ack=True)
        assert msg is not None

        # Nothing will ever ack a no_ack delivery, so an index entry left here
        # leaks and the next sweep redelivers the message.
        assert await channel.client.zcard(channel._messages_index_key(queue_name)) == 0
        assert await channel.client.exists(channel._message_key(msg.delivery_tag)) == 0

        await channel.queue_purge(queue_name)

    async def test_a_first_delivery_is_not_flagged_as_redelivered(self, channel):
        """PORT-PLAN fix 5."""
        queue_name = "test_first_delivery_not_redelivered"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

        msg = await channel.get(queue_name, no_ack=False)
        assert msg.delivery_info["redelivered"] is False
        assert "x-delivery-count" not in msg.headers

        await msg.ack()
        await channel.queue_purge(queue_name)

    async def test_a_restored_message_is_flagged_as_redelivered(self, channel):
        """PORT-PLAN fix 5.

        celery gates ``worker_deduplicate_successful_tasks`` on
        ``delivery_info['redelivered']``, so the counter has to surface there.
        """
        queue_name = "test_restore_sets_redelivered"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

        first = await channel.get(queue_name, no_ack=False)
        await expire_visibility(channel, queue_name, first.delivery_tag)
        await run_sweep(channel, queue_name)

        second = await channel.get(queue_name, no_ack=False)
        assert second.delivery_info["redelivered"] is True
        assert second.headers["x-delivery-count"] == 1

        await second.ack()
        await channel.queue_purge(queue_name)

    async def test_rejecting_with_requeue_counts_as_a_redelivery(self, channel):
        """PORT-PLAN fix 5.

        A reject-with-requeue is a redelivery in AMQP, the same as a visibility
        timeout restore, so it moves the same counter.
        """
        queue_name = "test_requeue_counts"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

        first = await channel.get(queue_name, no_ack=False)
        await first.reject(requeue=True)

        second = await channel.get(queue_name, no_ack=False)
        assert second.delivery_info["redelivered"] is True
        assert second.headers["x-delivery-count"] == 1

        await second.ack()
        await channel.queue_purge(queue_name)

    async def test_the_delivery_limit_counts_attempts(self):
        """PORT-PLAN fix 6.

        RabbitMQ's delivery-limit is the number of attempts allowed, so a limit
        of 1 means the message is delivered once and then dropped.
        """
        queue_name = "test_delivery_limit_counts_attempts"
        async with Connection(REDIS_URL, transport_options={"delivery_limit": 1}) as conn:
            channel = await conn.channel()
            await channel.queue_purge(queue_name)
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

            msg = await channel.get(queue_name, no_ack=False)
            await expire_visibility(channel, queue_name, msg.delivery_tag)
            stats = await run_sweep(channel, queue_name)

            assert (stats.enqueued, stats.dropped) == (0, 1)
            assert await channel.client.exists(channel._message_key(msg.delivery_tag)) == 0
            assert await channel.client.zcard(channel._queue_key(queue_name)) == 0

    async def test_the_sweep_names_the_messages_it_dropped(self):
        """PORT-PLAN feature 9.

        The drop deletes the hash, so the log line is the message's last trace
        and has to carry enough of the payload to identify the task.
        """
        queue_name = "test_sweep_names_dropped"
        payload = json_dumps(
            {
                "body": {"v": "x"},
                "content-type": "application/json",
                "content-encoding": "utf-8",
                "properties": {},
                "headers": {"task": "proj.add", "id": "the-id"},
            },
        ).encode()
        async with Connection(REDIS_URL, transport_options={"delivery_limit": 1}) as conn:
            channel = await conn.channel()
            await channel.queue_purge(queue_name)
            await channel.publish(payload, exchange="", routing_key=queue_name)

            msg = await channel.get(queue_name, no_ack=False)
            await expire_visibility(channel, queue_name, msg.delivery_tag)
            with patch("kombu.transport.valkey_redis.logger") as mock_logger:
                stats = await run_sweep(channel, queue_name)

            assert stats.dropped == 1
            fmt, *rest = mock_logger.error.call_args[0]
            assert "proj.add (id the-id)" in fmt % tuple(rest)

    async def test_the_sweep_counts_the_index_entries_it_cleaned_up(self):
        """PORT-PLAN feature 9.

        An index entry whose hash is gone was acked or expired underneath the
        sweep. Removing it is routine, but a steady stream of them is not.
        """
        queue_name = "test_sweep_counts_orphans"
        async with Connection(REDIS_URL) as conn:
            channel = await conn.channel()
            await channel.queue_purge(queue_name)
            index_key = channel._messages_index_key(queue_name)
            await channel.client.zadd(index_key, {"a-tag-with-no-hash": 0})

            stats = await run_sweep(channel, queue_name)

            assert stats.orphaned == 1
            assert await channel.client.zscore(index_key, "a-tag-with-no-hash") is None

    async def test_a_reject_loop_stops_at_the_delivery_limit(self):
        """PORT-PLAN fix 6.

        The sweep cannot catch a live reject loop, because every consume
        re-stamps the index deadline and the entry never comes due there. So the
        requeue script enforces the limit itself.
        """
        queue_name = "test_reject_loop_stops"
        async with Connection(REDIS_URL, transport_options={"delivery_limit": 2}) as conn:
            channel = await conn.channel()
            await channel.queue_purge(queue_name)
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

            first = await channel.get(queue_name, no_ack=False)
            await first.reject(requeue=True)

            second = await channel.get(queue_name, no_ack=False)
            assert second.headers["x-delivery-count"] == 1
            await second.reject(requeue=True)

            # A third attempt would exceed a limit of 2, so this requeue drops.
            assert await channel.client.zcard(channel._queue_key(queue_name)) == 0
            assert await channel.client.exists(channel._message_key(second.delivery_tag)) == 0
            assert await channel.get(queue_name, no_ack=False) is None

    async def test_a_channel_that_closes_does_not_use_up_the_delivery_limit(self):
        queue_name = "test_close_is_not_counted"
        async with Connection(REDIS_URL, transport_options={"delivery_limit": 1}) as conn:
            channel = await conn.channel()
            await channel.queue_purge(queue_name)
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

            for _ in range(3):
                holder = await conn.channel()
                assert await holder.get(queue_name, no_ack=False) is not None
                await holder.close()

            await channel.queue_purge(queue_name)

    async def test_the_error_of_a_callback_reaches_the_caller_and_counts_when_the_channel_closes(self):
        queue_name = "test_failing_callback_limit"
        seen: list[int] = []

        def explode(body, message):
            seen.append(message.headers.get("x-delivery-count", 0))
            raise ValueError("bad task")

        async with Connection(REDIS_URL, transport_options={"delivery_limit": 3}) as conn:
            channel = await conn.channel()
            await channel.queue_purge(queue_name)
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)
            for _ in range(3):
                consumer = await conn.channel()
                await consumer.basic_consume(queue_name, callback=explode)
                with pytest.raises(ValueError, match="bad task"):
                    await consumer.drain_events(timeout=5)
                assert not await consumer.drain_events(timeout=0)
                await consumer.close()

            assert seen == [0, 1, 2]
            assert await channel.client.zcard(channel._queue_key(queue_name)) == 0
            assert await channel.client.zcard(channel._messages_index_key(queue_name)) == 0

    @pytest.mark.parametrize(
        "payload",
        [
            b"\xff\xfe",
            b"[1]",
            b'{"body": "{}", "headers": [1]}',
            b'{"body": "{}", "content-encoding": "no-such-codec"}',
        ],
    )
    async def test_payloads_that_cannot_be_read_do_not_block_the_queue(self, channel, payload):
        queue_name = f"test_unreadable_payloads_{payload!r}"
        good = []

        async def on_message(body, message):
            if isinstance(body, bytes):
                await message.reject()
            else:
                good.append(body)
                await message.ack()

        await channel.queue_purge(queue_name)
        for _ in range(5):
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)
        for tag in await channel.client.zrange(channel._queue_key(queue_name), 0, -1):
            await channel.client.hset(channel._message_key(tag.decode()), "payload", payload)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)
        await channel.basic_qos(prefetch_count=2)
        await channel.basic_consume(queue_name, callback=on_message)

        while await channel.drain_events(timeout=0):
            pass

        assert len(good) == 1
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 0
        assert await channel.client.zcard(channel._messages_index_key(queue_name)) == 0

    async def test_a_blocking_consume_outlasts_the_client_socket_timeout(self):
        """The client reads a blocking reply under its own socket timeout.

        That default is five seconds, shorter than the default block, so every
        blocking consume ended in a read timeout and a dropped connection.
        """
        queue_name = "test_block_outlasts_socket_timeout"
        block = 5.5
        async with Connection(REDIS_URL, transport_options={"block_timeout": block}) as conn:
            channel = await conn.channel()
            await channel.queue_purge(queue_name)

            start = time()
            assert await channel._slow_consume([queue_name], block) is False
            assert time() - start >= block

    async def test_a_delayed_message_is_not_delivered_before_its_eta(self):
        """The sweep looks one check interval ahead.

        A delayed message stored without that margin was enqueued, and
        delivered, up to a full check interval early.
        """
        queue_name = "test_eta_not_early"
        interval = 2.0
        async with Connection(REDIS_URL, transport_options={"requeue_check_interval": interval}) as conn:
            channel = await conn.channel()
            await channel.queue_purge(queue_name)
            await channel.basic_consume(queue_name, callback=lambda *args: None)

            eta = time() + 3.0
            body = json_dumps(
                {
                    "body": {"v": "x"},
                    "content-type": "application/json",
                    "content-encoding": "utf-8",
                    "properties": {"eta": eta},
                    "headers": {},
                },
            ).encode()
            await channel.publish(body, exchange="", routing_key=queue_name)
            assert await channel.client.zcard(channel._queue_key(queue_name)) == 0

            enqueued_at = None
            while time() < eta + interval:
                await asyncio.sleep(0.1)
                await channel._enqueue_due_messages()
                if await channel.client.zcard(channel._queue_key(queue_name)):
                    enqueued_at = time()
                    break

            assert enqueued_at is not None
            assert enqueued_at >= eta

            await channel.queue_purge(queue_name)


class TestPublishedOrder:
    async def test_messages_come_out_by_priority_and_then_as_published(self, channel):
        name = "test_order"
        await channel.queue_purge(name)
        priorities = [0, 3, 300, -5, 3, 255]
        for number in range(300):
            message = envelope(number, priority=priorities[number % len(priorities)])
            await channel.publish(message, exchange="", routing_key=name)

        received = [(await channel.get(name, no_ack=True)).payload for _ in range(300)]

        clamped = [max(0, min(255, priority)) for priority in priorities]
        assert received == sorted(range(300), key=lambda number: (-clamped[number % len(clamped)], number))

    async def test_a_requeued_message_is_the_next_of_its_priority(self, channel):
        name = "test_requeue_order"
        await channel.queue_purge(name)
        for body, priority in (("first", 0), ("second", 0), ("urgent", 9)):
            await channel.publish(envelope(body, priority=priority), exchange="", routing_key=name)
        urgent, first = [await channel.get(name, no_ack=False) for _ in range(2)]

        await first.reject(requeue=True)
        await urgent.reject(requeue=True)

        assert [(await channel.get(name, no_ack=True)).payload for _ in range(3)] == ["urgent", "first", "second"]


class TestDelayedDelivery:
    async def test_messages_that_are_due_together_all_come_out_in_order(self, channel):
        name, count = "test_many_due", 3 * valkey_redis.REQUEUE_BATCH_LIMIT + 1
        await channel.queue_purge(name)
        for number in range(count):
            await channel.publish(envelope(number, eta=time() + 3600), exchange="", routing_key=name)
        index_key = channel._messages_index_key(name)
        due = dict.fromkeys(await channel.client.zrange(index_key, 0, -1), 0)
        await channel.client.zadd(index_key, due)
        eta = time()
        for tag in due:
            await channel.client.hset(channel._message_key(tag.decode()), "eta", eta)

        stats = await run_sweep(channel, name)

        assert (stats.enqueued, stats.redelivered) == (count, 0)
        assert [(await channel.get(name, no_ack=True)).payload for _ in range(count)] == list(range(count))

    async def test_a_consumer_gets_a_delayed_message_when_it_is_due(self):
        name, received = "test_eta_on_time", []
        async with Connection(REDIS_URL, transport_options={"requeue_check_interval": 1}) as conn:
            channel = await conn.channel()
            await channel.queue_purge(name)
            await channel.basic_consume(name, callback=lambda body, message: received.append(time() - body))
            for delay in (1.2, 1.7, 2.3):
                await channel.publish(envelope(time() + delay, eta=time() + delay), exchange="", routing_key=name)

            while len(received) < 3:
                await channel.drain_events(timeout=5)
            await channel.queue_purge(name)

        assert all(0 <= late < 0.9 for late in received), received

    async def test_the_ttl_of_a_delayed_message_starts_at_its_eta(self, channel):
        name = "test_ttl_eta"
        await channel.queue_purge(name)
        await channel.declare_queue(Queue(name, message_ttl=0.5))
        ttls = []
        for eta in (None, time() + 100):
            await channel.publish(envelope("x", eta=eta), exchange="", routing_key=name)
            [tag] = await channel.client.zrange(channel._messages_index_key(name), 0, -1)
            ttls.append(await channel.client.pttl(channel._message_key(tag.decode())))
            await channel.queue_purge(name)

        assert 0 < ttls[0] <= 500
        assert 90_000 < ttls[1] <= 100_500


class TestRepeatedPublish:
    @pytest.mark.parametrize("taken", [False, True])
    async def test_a_publish_that_is_sent_again_counts_once(self, connection, channel, taken):
        name = f"test_publish_twice_{taken}"
        exchange = Exchange(name, type="direct")
        await channel.declare_exchange(exchange)
        await channel.declare_queue(Queue(name, exchange, routing_key="rk"))
        await channel.queue_purge(name)

        publish_id = str(uuid4())
        await channel.publish(JSON_MESSAGE, exchange=name, routing_key="rk", publish_id=publish_id)
        if taken:
            await (await channel.get(name, no_ack=False)).ack()
        again = await connection.channel()
        await again.publish(JSON_MESSAGE, exchange=name, routing_key="rk", publish_id=publish_id)

        assert await channel.client.zcard(channel._queue_key(name)) == (0 if taken else 1)
        await channel.queue_purge(name)

    async def test_a_lost_reply_does_not_put_the_message_twice(self, connection):
        name = "test_lost_reply"
        channel = await connection.default_channel()
        await channel.queue_purge(name)
        script = await channel._get_publish_script()

        async def lose_the_reply(**kwargs):
            await script(**kwargs)
            channel._publish_script = script
            raise RedisConnectionError

        channel._publish_script = lose_the_reply
        policy = {"interval_start": 0, "max_retries": 1}
        await connection.Producer().publish("x", routing_key=name, retry=True, retry_policy=policy)

        channel = await connection.default_channel()
        assert await channel.client.zcard(channel._queue_key(name)) == 1
        await channel.queue_purge(name)

    async def test_the_ids_of_finished_publishes_do_not_pile_up(self):
        name = "test_publish_ids"
        async with Connection(REDIS_URL, transport_options={"global_keyprefix": f"{name}:"}) as conn:
            producer = conn.Producer()
            for _ in range(20):
                await producer.publish("x", routing_key=name, retry=True)
            channel = await conn.default_channel()

            assert await channel.client.zcard(f"{name}:_kombu.published") == 1

            await channel.queue_purge(name)
            await channel.client.delete(f"{name}:_kombu.published")

    async def test_a_forwarded_message_survives_the_ack_of_the_original(self, connection):
        name = "test_forward"
        channel = await connection.default_channel()
        await channel.queue_purge(name)
        await connection.Producer().publish("x", routing_key=name)
        original = await channel.get(name, no_ack=False)

        await connection.Producer().publish("x", routing_key=name, **original.properties)
        await original.ack()

        forwarded = await channel.get(name, no_ack=True)
        assert forwarded is not None
        assert forwarded.payload == "x"


@pytest.fixture
async def own_db():
    """Two connections that share a key prefix which nobody else uses."""
    options = {"global_keyprefix": f"own-{uuid4()}:"}
    async with (
        Connection(REDIS_URL, transport_options=options) as first,
        Connection(REDIS_URL, transport_options=options) as second,
    ):
        yield first, second


class TestDatabaseOfCelery:
    async def test_the_messages_that_wait_there_are_named_once(self, own_db, caplog, monkeypatch):
        monkeypatch.setattr(valkey_redis, "_searched_queues", set())
        caplog.set_level("WARNING", logger="kombu")
        first, second = [await conn.default_channel() for conn in own_db]
        prefix = first._global_keyprefix
        await first.client.rpush(f"{prefix}tasks", "a", "b")
        await first.client.rpush(f"{prefix}tasks\x06\x166", "c")
        await first.client.rpush(f"{prefix}replies", "d")

        for channel in (first, second):
            await channel.declare_queue(Queue("tasks", Exchange("tasks", type="direct"), routing_key="tasks"))
            await channel.declare_queue(Queue("empty"))
            await channel.declare_queue(Queue("replies", queue_arguments={"x-expires": 10_000}))

        assert [record.args for record in caplog.records if "never delivered" in record.msg] == [(3, "tasks")]

    @pytest.mark.parametrize("key", ["queue:mail", "_kombu.published"])
    async def test_a_publish_names_the_key_of_another_program(self, own_db, key):
        channel = await own_db[0].default_channel()
        await channel.client.rpush(channel._prefixed(key), "x")

        with pytest.raises(OperationalError, match=f"the key '{channel._prefixed(key)}'"):
            await channel.publish(JSON_MESSAGE, exchange="", routing_key="mail", publish_id="1")

        assert not await channel.client.exists(channel._messages_index_key("mail"))

    async def test_its_own_keys_do_not_have_names_that_an_application_would_use(self, own_db):
        queue = Queue("mail", Exchange("ex"), routing_key="rk", auto_delete=True)
        channel = await own_db[0].default_channel()
        await channel.declare_queue(queue)
        await channel.basic_consume("mail", callback=lambda *args: None)
        await own_db[0].Producer().publish("x", exchange=queue.exchange, routing_key="rk", retry=True)
        assert await channel.drain_events(timeout=5)

        assert {re.sub("[0-9a-f-]{36}", "ID", key) for key in await TestQueueRemoval.keys(channel)} == {
            "_kombu.bindings.ex",
            "_kombu.last_claim.ID",
            "_kombu.published",
            "_kombu.queue_consumers.mail",
            "messages_index:mail",
        }


class TestQueueRemoval:
    @staticmethod
    async def keys(channel):
        prefix = channel._global_keyprefix
        found = [key.decode().removeprefix(prefix) async for key in channel.client.scan_iter(match=f"{prefix}*")]
        return sorted(key for key in found if not key.startswith("message:"))

    async def test_purge_keeps_what_a_consumer_holds(self, channel, monkeypatch):
        name = "test_purge_held"
        monkeypatch.setattr(valkey_redis, "DELETE_BATCH_LIMIT", 2)
        await channel.queue_purge(name)
        for _ in range(6):
            await channel.publish(JSON_MESSAGE, exchange="", routing_key=name)
        for _ in range(3):
            await channel.publish(envelope("later", eta=time() + 3600), exchange="", routing_key=name)
        held = await channel.get(name)

        assert await channel.queue_purge(name) == 5 + 3

        assert await channel.client.zrange(channel._messages_index_key(name), 0, -1) == [held.delivery_tag.encode()]
        await held.reject(requeue=True)
        assert (await channel.get(name, no_ack=True)).delivery_tag == held.delivery_tag

    async def test_a_deleted_queue_gets_no_messages_any_more(self, own_db):
        exchange, other = Exchange("ex", type="topic"), Exchange("other", type="topic")
        owner, visitor = [await conn.default_channel() for conn in own_db]
        for channel in (owner, visitor):
            await channel.declare_exchange(exchange)
            await channel.declare_exchange(other)
            await channel.declare_queue(Queue("kept", exchange, routing_key="rk"))
        await owner.declare_queue(Queue("gone", exchange, routing_key="rk"))
        await visitor.queue_bind("gone", "other", "rk")
        await visitor.publish(JSON_MESSAGE, exchange="ex", routing_key="rk")
        await visitor.publish(JSON_MESSAGE, exchange="other", routing_key="rk")

        assert await owner.queue_delete("gone") == 2

        await owner.publish(JSON_MESSAGE, exchange="other", routing_key="rk")
        await owner.publish(JSON_MESSAGE, exchange="ex", routing_key="rk")
        assert await self.keys(owner) == ["_kombu.bindings.ex", "messages_index:kept", "queue:kept"]
        assert await owner.queue_delete("kept") == 2
        assert await self.keys(owner) == []

    async def test_a_publish_that_overlaps_the_deletion_does_not_bring_the_queue_back(self, own_db, monkeypatch):
        owner, late = [await conn.default_channel() for conn in own_db]
        await owner.declare_queue(Queue("gone", Exchange("ex"), routing_key="rk", auto_delete=True))
        load_bindings = late._load_bindings

        async def load_then_delete(exchange):
            bindings = await load_bindings(exchange)
            await owner.after_reply_message_received("gone")
            return bindings

        monkeypatch.setattr(late, "_load_bindings", load_then_delete)
        await late.publish(JSON_MESSAGE, exchange="ex", routing_key="rk")

        assert await self.keys(late) == []

    @pytest.mark.parametrize("leave", ["cancel", "close"])
    async def test_an_auto_delete_queue_lives_until_its_last_consumer_leaves(self, own_db, leave):
        queue = Queue("shared", Exchange("ex", type="topic"), routing_key="rk", auto_delete=True)
        channels = [await conn.default_channel() for conn in own_db]
        tags = []
        for channel in channels:
            await channel.declare_exchange(queue.exchange)
            await channel.declare_queue(queue)
            tags.append(await channel.basic_consume("shared", callback=lambda *args: None))
        await channels[0].publish(JSON_MESSAGE, exchange="ex", routing_key="rk")
        reader = await own_db[1].channel()

        async def leave_with(number):
            await (channels[number].basic_cancel(tags[number]) if leave == "cancel" else channels[number].close())

        await leave_with(0)
        assert "queue:shared" in await self.keys(reader)
        await leave_with(1)
        assert await self.keys(reader) == []

    async def test_a_producer_does_not_delete_the_auto_delete_queue_that_it_declares(self, own_db):
        queue = Queue("filled", Exchange("ex"), routing_key="rk", auto_delete=True)
        producer = await own_db[0].channel()
        await producer.declare_queue(queue)
        await producer.publish(JSON_MESSAGE, exchange="ex", routing_key="rk")
        await producer.close()

        reader = await own_db[1].default_channel()
        assert await reader.get("filled", no_ack=True) is not None
        await reader.declare_queue(queue)
        await reader.queue_delete("filled")

    async def test_a_consumer_that_comes_as_the_last_one_leaves_keeps_its_binding(self, own_db):
        queue = Queue("handover", Exchange("ex"), routing_key="rk", auto_delete=True)
        old, new = [await conn.default_channel() for conn in own_db]
        await old.declare_queue(queue)
        tag = await old.basic_consume("handover", callback=lambda *args: None)
        await new.declare_queue(queue)
        await old.basic_cancel(tag)
        await new.basic_consume("handover", callback=lambda *args: None)

        assert await load_bindings(old, "ex") == [("handover", "rk")]

    async def test_the_heartbeat_renews_the_note_of_a_consumer(self, own_db):
        channel = await own_db[0].default_channel()
        await channel.declare_queue(Queue("held", auto_delete=True))
        await channel.basic_consume("held", callback=lambda *args: None)
        key = channel._queue_consumers_key("held")
        await channel.client.zadd(key, {channel._channel_id: 0})

        await channel._update_messages_index()

        assert await channel.client.zscore(key, channel._channel_id) > time()

    async def test_a_consumer_that_was_cancelled_can_start_again(self, own_db):
        queue = Queue("again", Exchange("ex"), routing_key="rk", auto_delete=True)
        channel = await own_db[0].default_channel()
        received = []
        consumer = Consumer(channel, [queue], callbacks=[lambda body, message: received.append(body)], no_ack=True)
        await consumer.consume()
        await consumer.cancel()
        await consumer.consume()

        await channel.publish(JSON_MESSAGE, exchange="ex", routing_key="rk")

        assert await channel.drain_events(timeout=5)
        assert len(received) == 1

    async def test_a_channel_knows_the_exchanges_that_another_one_declared(self, own_db):
        first, second = await own_db[0].channel(), await own_db[0].channel()
        await first.declare_exchange(Exchange("ex", type="topic"))
        await first.declare_queue(Queue("by_pattern", Exchange("ex", type="topic"), routing_key="a.#"))

        await second.publish(JSON_MESSAGE, exchange="ex", routing_key="a.b")

        assert await second.queue_delete("by_pattern") == 1


class TestConsumerCancellation:
    """Regressions for the upstream kombu fixes ported into this transport."""

    async def test_a_message_popped_for_a_cancelled_consumer_goes_back(self, channel):
        """Upstream kombu 77a5dee8, adapted: a cancel racing an in-flight consume."""
        queue_name = "test_cancel_races_consume"
        await channel.queue_purge(queue_name)
        await channel.publish(JSON_MESSAGE, exchange="", routing_key=queue_name)

        tag = await channel.basic_consume(queue_name, callback=lambda *args: None)
        await channel.basic_cancel(tag)

        # The stale queue list the in-flight iteration is still holding.
        assert await channel._fast_consume([queue_name]) is False
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 1
        assert not channel._delivered

        await channel.queue_purge(queue_name)

    async def test_the_sweep_visits_queues_in_declaration_order(self, channel, monkeypatch):
        """Upstream kombu 9d096dd0, adapted: the sweep used to iterate a set."""
        queues = [f"test_sweep_order_{i}" for i in range(8)]
        for i, queue in enumerate(queues):
            channel._consumers[f"probe-{i}"] = (queue, lambda *args: None, False)

        visited = []
        index_key = channel._messages_index_key
        monkeypatch.setattr(
            channel,
            "_messages_index_key",
            lambda queue: (visited.append(queue), index_key(queue))[1],
        )
        try:
            await channel._enqueue_due_messages()
        finally:
            for i in range(len(queues)):
                del channel._consumers[f"probe-{i}"]

        assert visited == queues


class TestPrefetchWindow:
    """basic_qos caps the unacked messages, and one consume round-trip claims
    as many of them as the window has room for.
    """

    async def _publish(self, channel, queue_name, count):
        await channel.queue_purge(queue_name)
        for i in range(count):
            body = json_dumps({"n": i}).encode()
            await channel.publish(
                b'{"body": ' + body + b', "content-type": "application/json", '
                b'"content-encoding": "utf-8", "properties": {}, "headers": {}}',
                exchange="",
                routing_key=queue_name,
            )

    async def test_one_script_call_serves_the_whole_batch(self, channel):
        queue_name = "test_prefetch_batch"
        await self._publish(channel, queue_name, 5)

        delivered = []
        await channel.basic_consume(
            queue_name,
            no_ack=True,
            callback=lambda body, message: delivered.append(message),
        )
        await channel.basic_qos(prefetch_count=5)

        script = await channel._get_consume_script()
        calls = 0
        original = script.__call__

        async def counting(*args, **kwargs):
            nonlocal calls
            calls += 1
            return await original(*args, **kwargs)

        with patch.object(channel, "_get_consume_script", return_value=counting):
            for _ in range(5):
                assert await channel._fast_consume([queue_name])

        assert len(delivered) == 5
        assert calls == 1

    async def test_a_message_comes_again_although_the_queue_also_has_a_consumer_without_acks(self, channel):
        queue_name = "test_mixed_acks"
        await self._publish(channel, queue_name, 1)
        delivered = []
        await channel.basic_consume(queue_name, callback=lambda body, message: delivered.append(message))
        await channel.basic_consume(queue_name, callback=lambda *args: None, no_ack=True)

        assert await channel._fast_consume([queue_name])
        await delivered[0].requeue()
        assert await channel._fast_consume([queue_name])

        assert [message.payload for message in delivered] == [{"n": 0}, {"n": 0}]
        await delivered[1].ack()

    @staticmethod
    def _lose_the_answer(channel, monkeypatch, *, ran):
        script = channel._consume_script

        async def cut(**kwargs):
            monkeypatch.setattr(channel, "_consume_script", script)
            if ran:
                await script(**kwargs)
            raise RedisConnectionError("Connection closed by server.")

        monkeypatch.setattr(channel, "_consume_script", cut)

    @pytest.mark.parametrize("ran", [True, False])
    @pytest.mark.parametrize("fast_mode", [True, False])
    @pytest.mark.parametrize("ending", ["none", "close", "close without server"])
    async def test_messages_whose_claim_lost_its_answer_come_at_once(
        self, connection, channel, monkeypatch, ending, fast_mode, ran
    ):
        queue_name = f"test_lost_claim_{uuid4()}"
        await self._publish(channel, queue_name, 3)
        await channel._get_consume_script()
        received = []

        def on_message(body, message):
            received.append(body["n"])

        await channel.basic_consume(queue_name, callback=on_message)
        await channel.basic_qos(prefetch_count=3)
        channel._consume_fast_mode = fast_mode
        self._lose_the_answer(channel, monkeypatch, ran=ran)
        with pytest.raises(RedisConnectionError):
            await channel.drain_events(timeout=5)

        reader = channel
        if ending != "none":
            with monkeypatch.context() as outage:
                if ending == "close without server":
                    outage.setattr(channel.client, "get", AsyncMock(side_effect=RedisConnectionError))
                await channel.close()
            reader = await connection.channel()
            await reader.basic_consume(queue_name, callback=on_message)
        while await reader.drain_events(timeout=0):
            pass

        assert sorted(received) == [0, 1, 2]

    async def test_a_claim_that_never_ran_leaves_the_messages_of_others_alone(self, connection, channel, monkeypatch):
        queue_name = f"test_claim_not_run_{uuid4()}"
        await self._publish(channel, queue_name, 1)
        first = await self._consume_one(channel, queue_name)
        await first.requeue()
        other = await connection.channel()
        await self._consume_one(other, queue_name)
        self._lose_the_answer(channel, monkeypatch, ran=False)
        with pytest.raises(RedisConnectionError):
            await channel._fast_consume([queue_name])

        await channel.close()

        assert await other.client.zcard(other._queue_key(queue_name)) == 0

    async def test_a_lost_claim_comes_back_although_the_channel_claimed_again(self, channel, monkeypatch):
        queue_name = f"test_claim_after_lost_claim_{uuid4()}"
        await self._publish(channel, queue_name, 2)
        await channel._get_consume_script()
        self._lose_the_answer(channel, monkeypatch, ran=True)
        with pytest.raises(RedisConnectionError):
            await channel._claim([queue_name])
        assert await channel._claim([queue_name])

        await channel._return_lost_claims()

        assert await channel.client.zcard(channel._queue_key(queue_name)) == 1

    async def test_a_lost_claim_goes_back_once_although_that_loses_its_answer_too(
        self, connection, channel, monkeypatch
    ):
        queue_name = f"test_claim_lost_twice_{uuid4()}"
        await self._publish(channel, queue_name, 1)
        await channel._get_consume_script()
        self._lose_the_answer(channel, monkeypatch, ran=True)
        with pytest.raises(RedisConnectionError):
            await channel._claim([queue_name])
        pipeline = type(channel.client.pipeline())
        execute = pipeline.execute

        async def cut(pipe):
            await execute(pipe)
            raise RedisConnectionError("Connection closed by server.")

        with monkeypatch.context() as outage, pytest.raises(RedisConnectionError):
            outage.setattr(pipeline, "execute", cut)
            await channel._return_lost_claims()
        other = await connection.channel()
        assert await other.get(queue_name) is not None

        await channel._return_lost_claims()

        assert await other.client.zcard(other._queue_key(queue_name)) == 0

    async def _consume_one(self, channel, queue_name):
        received = []
        await channel.basic_consume(queue_name, callback=lambda body, message: received.append(message))
        assert await channel._fast_consume([queue_name])
        return received[0]

    async def test_a_cancel_puts_the_unread_batch_back(self, channel):
        queue_name = "test_prefetch_cancel"
        await self._publish(channel, queue_name, 4)

        delivered = []
        tag = await channel.basic_consume(
            queue_name,
            no_ack=False,
            callback=lambda body, message: delivered.append(message),
        )
        await channel.basic_qos(prefetch_count=4)
        assert await channel._fast_consume([queue_name])
        assert len(channel._prefetch_buffer) == 3

        await channel.basic_cancel(tag)

        assert not channel._prefetch_buffer
        assert await channel.client.zcard(channel._queue_key(queue_name)) == 3

    async def test_the_heartbeat_keeps_the_sweep_off_buffered_messages(self, channel, monkeypatch):
        queue_name = "test_prefetch_heartbeat"
        monkeypatch.setattr(channel, "_start_periodic_tasks", lambda: None)
        await self._publish(channel, queue_name, 3)
        await channel.basic_consume(queue_name, no_ack=False, callback=lambda body, message: None)
        await channel.basic_qos(prefetch_count=3)
        assert await channel._fast_consume([queue_name])
        assert len(channel._prefetch_buffer) == 2
        for tag in await channel.client.zrange(channel._messages_index_key(queue_name), 0, -1):
            await expire_visibility(channel, queue_name, tag)

        await channel._update_messages_index()
        await run_sweep(channel, queue_name)

        assert await channel.client.zcard(channel._queue_key(queue_name)) == 0

    async def test_polls_stop_once_the_window_is_full(self, channel):
        """What the window has no room for stays in Redis, as it would on AMQP."""
        queue_name = "test_prefetch_window"
        await self._publish(channel, queue_name, 5)

        delivered = []
        await channel.basic_consume(
            queue_name,
            no_ack=False,
            callback=lambda body, message: delivered.append(message),
        )
        await channel.basic_qos(prefetch_count=2)

        while await channel.drain_events(timeout=0):
            pass

        assert len(delivered) == 2
        assert await channel.queue_purge(queue_name) == 3


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
