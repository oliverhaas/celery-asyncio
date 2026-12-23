"""Integration tests for the AMQP transport against a live broker."""

import asyncio
import base64
import json
import os
import pickle
import shutil
import subprocess
import time
import uuid
from typing import Any

import pytest

from kombu import Connection, Exchange, Queue
from kombu.compression import compress
from kombu.exceptions import UnroutableError
from kombu.serialization import disable_insecure_serializers, enable_insecure_serializers
from kombu.transport.native_delayed_delivery import (
    bind_queue_to_native_delayed_delivery_exchange,
    calculate_routing_key,
    declare_native_delayed_delivery_exchanges_and_queues,
    level_name,
)

pytestmark = pytest.mark.asyncio(loop_scope="function")

AMQP_URL = os.environ.get("KOMBU_TEST_AMQP_URL", "amqp://guest:guest@localhost:5672//")


def envelope(
    payload: Any = None,
    properties: dict[str, Any] | None = None,
    headers: dict[str, Any] | None = None,
) -> bytes:
    """A kombu envelope, whose ``body`` is the *serialized* payload, not the payload itself."""
    return json.dumps(
        {
            "body": json.dumps({"v": 1} if payload is None else payload),
            "content-type": "application/json",
            "content-encoding": "utf-8",
            "properties": properties or {},
            "headers": headers or {},
        },
    ).encode()


@pytest.fixture
async def connection():
    conn = Connection(AMQP_URL)
    await conn.connect()
    yield conn
    await conn.close()


@pytest.fixture
async def channel(connection):
    return await connection.channel()


@pytest.fixture
async def queue(channel):
    """An auto-deleting queue with a name unique to the test that asked for it."""
    name = await channel.declare_queue(Queue(f"kombu-it-{uuid.uuid4().hex}", auto_delete=True))
    yield name
    await channel.queue_delete(name)


class TestPublishGet:
    async def test_round_trip(self, channel, queue):
        await channel.publish(envelope({"key": "hello"}), exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=True)
        assert msg is not None
        assert msg.payload == {"key": "hello"}

    async def test_get_on_an_empty_queue_returns_none(self, channel, queue):
        assert await channel.get(queue, no_ack=True) is None

    async def test_headers_survive_the_round_trip(self, channel, queue):
        await channel.publish(envelope(headers={"task": "add", "id": "xyz"}), exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=True)
        assert msg.headers == {"task": "add", "id": "xyz"}

    async def test_properties_survive_the_round_trip(self, channel, queue):
        properties = {
            "priority": 5,
            "delivery_mode": 2,
            "correlation_id": "corr-1",
            "reply_to": "reply-q",
            "message_id": "msg-1",
        }
        await channel.publish(envelope(properties=properties), exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=True)
        assert msg.properties["priority"] == 5
        assert msg.properties["delivery_mode"] == 2
        assert msg.properties["correlation_id"] == "corr-1"
        assert msg.properties["reply_to"] == "reply-q"
        assert msg.properties["message_id"] == "msg-1"

    async def test_expiration_survives_the_round_trip(self, channel, queue):
        # The regression this file exists for: aio-pika decodes the expiration
        # header to a float of seconds, so reading it back used to raise
        # AttributeError on every message that carried a TTL.
        await channel.publish(envelope(properties={"expiration": "60000"}), exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=True)
        assert msg.properties["expiration"] == "60000"

    async def test_delivery_info_names_the_queue(self, channel, queue):
        await channel.publish(envelope(), exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=True)
        assert msg.delivery_info["routing_key"] == queue
        assert msg.delivery_info["exchange"] == ""
        assert msg.delivery_info["redelivered"] is False


class TestBinarySerializers:
    """Binary payloads have to reach the broker as bytes, byte for byte.

    The producer base64-wraps them to fit the JSON envelope and labels the
    content encoding "binary", which is not a Python codec: encoding the
    envelope body with it raised LookupError on every apply_async.
    """

    @pytest.fixture(autouse=True)
    def _allow_insecure_serializers(self):
        enable_insecure_serializers()
        yield
        disable_insecure_serializers()

    @pytest.mark.parametrize("serializer", ["pickle", "msgpack", "json"])
    async def test_round_trip(self, connection, channel, queue, serializer):
        payload = {"task": "add", "args": [1, 2], "blob": b"\xff\xfe\x00"}
        producer = connection.Producer(channel=channel)

        await producer.publish(payload, serializer=serializer, routing_key=queue)
        await asyncio.sleep(0.2)

        msg = await channel.get(queue, no_ack=True)
        assert msg is not None
        assert msg.payload == payload

    @pytest.mark.parametrize("serializer", ["pickle", "msgpack", "yaml"])
    async def test_a_consumer_that_accepts_it_gets_it_without_a_warning(
        self, connection, channel, queue, serializer, caplog
    ):
        disable_insecure_serializers()
        received = []
        consumer = connection.Consumer(
            [Queue(queue, auto_delete=True)],
            channel=channel,
            callbacks=[lambda body, message: received.append(body)],
            accept=[serializer],
            no_ack=True,
        )
        await connection.Producer(channel=channel).publish({"x": 1}, serializer=serializer, routing_key=queue)
        await consumer.consume()

        await channel.drain_events(timeout=5)

        assert received == [{"x": 1}]
        assert caplog.messages == []

    async def test_pickle_body_is_not_base64_on_the_wire(self, connection, channel, queue):
        payload = {"task": "add"}
        producer = connection.Producer(channel=channel)

        await producer.publish(payload, serializer="pickle", routing_key=queue)
        await asyncio.sleep(0.2)

        msg = await channel.get(queue, no_ack=True)
        assert msg.body == pickle.dumps(payload)
        assert msg.content_encoding == "binary"
        assert "body_encoding" not in msg.headers


class TestCompressedBodies:
    """A compressed body reaches the broker compressed and comes back decompressed.

    The producer compresses the serialized payload, base64-wraps the result to
    fit the JSON envelope and names the method in a ``compression`` header. The
    wrapping describes the envelope, so it stops at the transport; the header
    describes the message and travels with it, which is what lets the receiving
    Message decompress the body.
    """

    @pytest.mark.parametrize("method", ["zlib", "bzip2", "lzma", "zstd"])
    async def test_round_trip(self, channel, queue, method):
        payload = json.dumps({"task": "add", "args": list(range(200))}).encode()
        compressed, content_type = compress(payload, method)
        message = json.dumps(
            {
                "body": base64.b64encode(compressed).decode("ascii"),
                "content-type": "application/json",
                "content-encoding": "utf-8",
                "properties": {},
                "headers": {"body_encoding": "base64", "compression": content_type},
            },
        ).encode()

        await channel.publish(message, exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=True)
        assert msg is not None
        assert msg.body == payload
        assert msg.payload == {"task": "add", "args": list(range(200))}
        assert msg.headers == {"compression": content_type}

    async def test_the_compressed_bytes_are_what_travel(self, channel, queue):
        """The wire carries the compressed bytes, not the base64 of them.

        Published without the ``compression`` header, so that nothing
        decompresses the body on the way back and the wire bytes show.
        """
        payload = b"x" * 4096
        compressed, _ = compress(payload, "zlib")
        message = json.dumps(
            {
                "body": base64.b64encode(compressed).decode("ascii"),
                "content-type": "application/octet-stream",
                "content-encoding": "binary",
                "properties": {},
                "headers": {"body_encoding": "base64"},
            },
        ).encode()

        await channel.publish(message, exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=True)
        assert msg.body == compressed
        assert len(compressed) < len(payload)


class TestAcknowledgement:
    async def test_ack_removes_the_message(self, channel, queue):
        await channel.publish(envelope(), exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=False)
        await msg.ack()

        assert await channel.get(queue, no_ack=True) is None

    async def test_a_multiple_ack_covers_every_tag_below_it(self, channel, queue):
        for i in range(3):
            await channel.publish(envelope({"i": i}), exchange="", routing_key=queue)
        messages = [await channel.get(queue, no_ack=False) for _ in range(3)]

        aio_channel = channel._aio_channel
        await messages[-1].ack(multiple=True)
        await messages[0].ack()
        await asyncio.sleep(0.3)

        assert not aio_channel.is_closed
        assert await channel.queue_purge(queue) == 0

    async def test_reject_without_requeue_drops_the_message(self, channel, queue):
        await channel.publish(envelope(), exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=False)
        await msg.reject(requeue=False)

        assert await channel.get(queue, no_ack=True) is None

    async def test_requeue_puts_the_message_back(self, channel, queue):
        await channel.publish(envelope({"v": "requeued"}), exchange="", routing_key=queue)

        msg = await channel.get(queue, no_ack=False)
        await msg.requeue()

        redelivered = await channel.get(queue, no_ack=True)
        assert redelivered is not None
        assert redelivered.payload == {"v": "requeued"}
        assert redelivered.delivery_info["redelivered"] is True


class TestUnroutable:
    async def test_publish_to_a_nonexistent_queue_is_dropped(self, channel):
        # AMQP drops an unroutable message rather than reporting it back.
        await channel.publish(envelope(), exchange="", routing_key=f"kombu-it-missing-{uuid.uuid4().hex}")

    async def test_a_mandatory_message_goes_to_on_return(self, connection, channel):
        returned = []
        producer = connection.Producer(channel=channel, on_return=lambda *args: returned.append(args))

        await producer.publish({"v": 1}, routing_key=f"no-such-queue-{uuid.uuid4()}", mandatory=True)

        ((error, exchange, routing_key, message),) = returned
        assert isinstance(error, UnroutableError)
        assert (exchange, routing_key[:13]) == ("", "no-such-queue")
        assert message.payload == {"v": 1}

    async def test_a_mandatory_message_without_on_return_is_an_error(self, connection, channel, queue):
        producer = connection.Producer(channel=channel)
        with pytest.raises(UnroutableError, match="reached no queue"):
            await producer.publish({"v": 1}, routing_key=f"no-such-queue-{uuid.uuid4()}", mandatory=True, retry=True)
        await producer.publish({"v": 2}, routing_key=queue, mandatory=True)
        assert (await channel.get(queue, no_ack=True)).payload == {"v": 2}


class TestEntityOptions:
    async def test_a_passive_exchange_is_not_created(self, connection, channel):
        name = f"kombu-it-{uuid.uuid4().hex}"
        with pytest.raises(connection.channel_errors, match="NOT_FOUND"):
            await Exchange(name, passive=True).declare(channel)

        async with Connection(AMQP_URL) as other:
            await Exchange(name, "fanout").declare(other)
            await Exchange(name, passive=True).declare(await other.channel())
            await Exchange(name).delete(other)

    async def test_the_consumer_with_the_highest_priority_is_served_first(self, connection, queue):
        received = []
        low = connection.Consumer(
            [Queue(queue, auto_delete=True)],
            channel=await connection.channel(),
            callbacks=[lambda body, message: received.append("low")],
        )
        high = connection.Consumer(
            [Queue(queue, auto_delete=True, consumer_arguments={"x-priority": 10})],
            channel=await connection.channel(),
            callbacks=[lambda body, message: received.append("high")],
        )
        await low.consume()
        await high.consume()
        for _ in range(4):
            await connection.Producer().publish({"v": 1}, routing_key=queue)
        for _ in range(4):
            await high.channel.drain_events(timeout=5)
        assert received == ["high"] * 4

    async def test_a_queue_with_several_bindings(self, connection, channel):
        exchange = Exchange(f"kombu-it-{uuid.uuid4().hex}", "topic", auto_delete=True)
        queue = Queue(f"{exchange.name}-q", [exchange.binding("a.#"), exchange.binding("b.*")], auto_delete=True)
        await queue.declare(channel)
        producer = connection.Producer(channel=channel)
        for key in ("a.b.c", "c.d", "b.c"):
            await producer.publish(key, exchange=exchange, routing_key=key)
        assert [(await queue.get(channel, no_ack=True)).payload for _ in range(2)] == ["a.b.c", "b.c"]
        assert await queue.get(channel) is None
        await queue.delete(channel)

    @pytest.mark.parametrize(("mode", "expected"), [(None, 2), ("transient", 1), ("persistent", 2), (1, 1)])
    async def test_the_delivery_mode_reaches_the_broker(self, connection, channel, queue, mode, expected):
        await connection.Producer(channel=channel).publish({"v": 1}, routing_key=queue, delivery_mode=mode)
        message = await channel.get(queue, no_ack=True)
        assert message.properties["delivery_mode"] == expected


class TestRefusal:
    """The broker closes a channel over what it refuses. That is the affair of one caller only."""

    @pytest.fixture
    async def bound(self, connection):
        """A queue with a binding, declared on the channel that the connection shares."""
        name = f"kombu-it-{uuid.uuid4().hex}"
        channel = await connection.default_channel()
        yield await self.declare(channel, name)
        await channel.queue_delete(name)
        await channel.exchange_delete(name)

    @staticmethod
    async def declare(channel, name, **options):
        queue = Queue(name, exchange=Exchange(name, **options), routing_key="k")
        await queue.declare(channel)
        return queue

    @staticmethod
    async def arrived(connection, queue):
        channel = await connection.channel()
        bodies = []
        while message := await channel.get(queue.name, no_ack=True):
            bodies.append(message.payload)
        return bodies

    @pytest.mark.parametrize(
        ("refused", "error"),
        [
            pytest.param(lambda name: {"declare": [Queue(name, durable=False)]}, "inequivalent arg", id="declare"),
            pytest.param(lambda name: {"exchange": f"{name}-missing"}, "no exchange", id="exchange"),
            pytest.param(lambda name: {"body": "x" * 17_000_000}, "larger than", id="size"),
            pytest.param(lambda name: {"expiration": -5}, "PRECONDITION_FAILED", id="expiration"),
            pytest.param(lambda name: {"user_id": "nobody"}, "user_id property", id="user_id"),
        ],
    )
    async def test_only_the_refused_publish_fails_and_the_others_arrive_once(self, connection, bound, refused, error):
        retries = []
        policy = {"interval_start": 0.01, "errback": lambda exc, interval: retries.append(exc)}
        async with connection.Producer(auto_declare=False) as producer:

            async def publish(i):
                target = {"routing_key": bound.name} if i % 2 else {"exchange": bound.exchange, "routing_key": "k"}
                options = {"body": i, **target, **(refused(bound.name) if i == 30 else {})}
                await producer.publish(**options, retry=True, retry_policy=policy)

            results = await asyncio.gather(*map(publish, range(60)), return_exceptions=True)

        assert error in str(results.pop(30))
        assert results == [None] * 59
        assert retries == []
        assert sorted(await self.arrived(connection, bound)) == [i for i in range(60) if i != 30]

    async def test_an_exchange_that_has_refused_a_publish_disturbs_no_other(self, connection, bound):
        async with Connection(AMQP_URL) as other:
            admin = (await other.default_channel())._aio_channel
            internal = await admin.declare_exchange(f"{bound.name}-internal", auto_delete=False, internal=True)
        async with connection.Producer(auto_declare=False) as producer:
            with pytest.raises(connection.refused_errors, match="internal exchange"):
                await producer.publish(0, exchange=internal.name, routing_key="k")

            results = await asyncio.gather(
                *(
                    producer.publish(i, exchange=bound.exchange if i % 2 else internal.name, routing_key="k")
                    for i in range(60)
                ),
                return_exceptions=True,
            )
            await producer.channel.exchange_delete(internal.name)

        assert results[1::2] == [None] * 30
        assert all("internal exchange" in str(error) for error in results[::2])
        assert sorted(await self.arrived(connection, bound)) == list(range(1, 60, 2))

    async def test_an_exchange_deleted_by_somebody_else_comes_back_with_its_bindings(self, connection, bound):
        async with connection.Producer(auto_declare=False) as producer, Connection(AMQP_URL) as other:
            await producer.publish(1, exchange=bound.exchange, routing_key="k")
            await (await other.default_channel()).exchange_delete(bound.exchange.name)
            await producer.publish(2, exchange=bound.exchange, routing_key="k")

        assert await self.arrived(connection, bound) == [1, 2]

    async def test_an_auto_delete_exchange_can_be_declared_again(self, connection, channel):
        name = f"kombu-it-{uuid.uuid4().hex}"
        for i in range(2):
            queue = await self.declare(channel, name, auto_delete=True)
            await channel.publish(envelope(i), exchange=name, routing_key="k")
            assert await self.arrived(connection, queue) == [i]
            await channel.queue_delete(name)

    async def test_a_consumer_on_a_missing_queue_leaves_the_others_in_place(self, connection, channel, queue):
        received = []
        await channel.basic_consume(queue, callback=lambda body, message: received.append(body), no_ack=True)

        with pytest.raises(connection.channel_errors):
            await channel.basic_consume(f"{queue}-missing", callback=received.append)
        with pytest.raises(connection.connection_errors):
            await channel.drain_events(timeout=5)
        await channel.publish(envelope(1), exchange="", routing_key=queue)

        assert await channel.drain_events(timeout=5)
        assert received == [1]


class TestQueue:
    async def test_purge_reports_what_it_dropped(self, channel, queue):
        for _ in range(3):
            await channel.publish(envelope(), exchange="", routing_key=queue)
        # Publishes are confirmed, but the queue counter lags them slightly.
        await asyncio.sleep(0.2)

        assert await channel.queue_purge(queue) == 3
        assert await channel.get(queue, no_ack=True) is None

    async def test_purge_reaches_a_queue_this_channel_did_not_declare(self, connection, channel, queue):
        for _ in range(3):
            await channel.publish(envelope(), exchange="", routing_key=queue)
        await asyncio.sleep(0.2)

        other = await connection.channel()

        assert await other.queue_purge(queue) == 3
        assert await channel.get(queue, no_ack=True) is None

    async def test_purging_a_queue_the_broker_does_not_have_is_a_channel_error(self, connection, channel):
        with pytest.raises(connection.channel_errors):
            await channel.queue_purge(f"kombu-it-missing-{uuid.uuid4().hex}")

    async def test_server_names_an_anonymous_queue(self, channel):
        name = await channel.declare_queue(Queue("", auto_delete=True))
        assert name
        await channel.queue_delete(name)


class TestExchangeRouting:
    async def test_direct_exchange_routes_on_the_key(self, channel, queue):
        exchange = Exchange(f"kombu-it-direct-{uuid.uuid4().hex}", type="direct", auto_delete=True)
        await channel.declare_exchange(exchange)
        await channel.queue_bind(queue, exchange.name, routing_key="rk")

        await channel.publish(envelope({"v": "routed"}), exchange=exchange.name, routing_key="rk")
        await channel.publish(envelope({"v": "dropped"}), exchange=exchange.name, routing_key="other")
        await asyncio.sleep(0.2)

        msg = await channel.get(queue, no_ack=True)
        assert msg.payload == {"v": "routed"}
        assert await channel.get(queue, no_ack=True) is None

        await channel.exchange_delete(exchange.name)

    async def test_fanout_exchange_reaches_every_bound_queue(self, channel):
        exchange = Exchange(f"kombu-it-fanout-{uuid.uuid4().hex}", type="fanout", auto_delete=True)
        await channel.declare_exchange(exchange)
        names = [await channel.declare_queue(Queue(f"kombu-it-{uuid.uuid4().hex}", auto_delete=True)) for _ in range(2)]
        for name in names:
            await channel.queue_bind(name, exchange.name)

        await channel.publish(envelope({"v": "broadcast"}), exchange=exchange.name, routing_key="")
        await asyncio.sleep(0.2)

        for name in names:
            msg = await channel.get(name, no_ack=True)
            assert msg is not None, name
            assert msg.payload == {"v": "broadcast"}
            await channel.queue_delete(name)

        await channel.exchange_delete(exchange.name)


class TestConsume:
    async def test_consumer_receives_published_messages(self, channel, queue):
        received = []
        await channel.basic_consume(queue, callback=lambda body, message: received.append(body), no_ack=True)

        await channel.publish(envelope({"v": "consumed"}), exchange="", routing_key=queue)

        async with asyncio.timeout(5):
            while not received:
                await channel.drain_events(timeout=1)

        assert received[0] == {"v": "consumed"}

    async def test_two_consumers_on_one_queue_keep_their_own_callbacks(self, channel, queue):
        first: list = []
        second: list = []
        await channel.basic_consume(queue, callback=lambda body, message: first.append(body), no_ack=True)
        await channel.basic_consume(queue, callback=lambda body, message: second.append(body), no_ack=True)

        for i in range(6):
            await channel.publish(envelope({"i": i}), exchange="", routing_key=queue)

        async with asyncio.timeout(5):
            while len(first) + len(second) < 6:
                await channel.drain_events(timeout=1)

        assert first
        assert second
        assert sorted(m["i"] for m in first + second) == list(range(6))

    async def test_cancel_stops_delivery(self, channel):
        # Deliberately not auto-delete: the broker drops an auto-delete queue as
        # soon as its last consumer cancels, leaving nothing to publish to.
        name = await channel.declare_queue(Queue(f"kombu-it-{uuid.uuid4().hex}"))
        received = []
        tag = await channel.basic_consume(
            name,
            callback=lambda body, message: received.append(body),
            no_ack=True,
        )
        await channel.basic_cancel(tag)

        await channel.publish(envelope(), exchange="", routing_key=name)
        await asyncio.sleep(0.3)

        assert received == []
        # The message is still on the queue, not silently eaten.
        assert await channel.get(name, no_ack=True) is not None

        await channel.queue_delete(name)


class TestPrefetch:
    """The prefetch window is the only backpressure AMQP gives a consumer.

    RabbitMQ answers channel.flow(active=false) with NOT_IMPLEMENTED, so
    without a prefetch the broker sends the whole queue at once and aiormq
    runs a task per delivery.
    """

    async def test_the_broker_sends_no_more_than_the_prefetch_allows(self):
        conn = Connection(AMQP_URL, transport_options={"prefetch_count": 2})
        await conn.connect()
        try:
            channel = await conn.channel()
            name = await channel.declare_queue(Queue(f"kombu-it-{uuid.uuid4().hex}", durable=True))
            for i in range(10):
                await channel.publish(envelope({"n": i}), exchange="", routing_key=name)

            await channel.basic_consume(name, callback=lambda body, message: None, no_ack=False)
            await asyncio.sleep(1.0)

            assert len(channel._delivery_tag_map) == 2

            for tag in list(channel._delivery_tag_map):
                await channel.basic_ack(tag)
            await asyncio.sleep(1.0)

            assert len(channel._delivery_tag_map) == 2

            await channel.queue_delete(name)
        finally:
            await conn.close()

    async def test_a_prefetch_set_while_consuming_takes_effect(self):
        conn = Connection(AMQP_URL)
        await conn.connect()
        try:
            channel = await conn.channel()
            name = await channel.declare_queue(Queue(f"kombu-it-{uuid.uuid4().hex}", durable=True))
            await channel.basic_consume(name, callback=lambda body, message: None, no_ack=False)
            await channel.basic_qos(prefetch_count=2)

            for i in range(10):
                await channel.publish(envelope({"n": i}), exchange="", routing_key=name)
            await asyncio.sleep(1.0)

            assert len(channel._delivery_tag_map) == 2

            await channel.queue_delete(name)
        finally:
            await conn.close()

    @staticmethod
    async def hold(channel, held, prefetch_count, expected):
        await channel.basic_qos(prefetch_count=prefetch_count)
        async with asyncio.timeout(10):
            while len(held) < expected:
                await channel.drain_events(timeout=1)
        while await channel.drain_events(timeout=0.5):
            pass
        return len(held)

    @pytest.mark.parametrize("queue_type", ["classic", "quorum"])
    async def test_each_change_gives_the_consumer_the_difference_and_not_a_new_window(self, channel, queue_type):
        name = await channel.declare_queue(
            Queue(f"kombu-it-{uuid.uuid4().hex}", queue_arguments={"x-queue-type": queue_type})
        )
        for i in range(60):
            await channel.publish(envelope({"n": i}), exchange="", routing_key=name)
        held = []
        await channel.basic_qos(prefetch_count=4)
        await channel.basic_consume(name, callback=lambda body, message: held.append(message))

        for prefetch_count, expected in ((5, 5), (6, 6), (7, 7), (6, 7)):
            assert await self.hold(channel, held, prefetch_count, expected) == expected
        for message in held:
            await message.ack()
        held.clear()

        assert await self.hold(channel, held, 6, 6) == 6
        await channel.queue_delete(name)

    @pytest.mark.parametrize("queue_type", ["classic", "quorum"])
    async def test_a_single_active_consumer_gets_a_raised_count_and_keeps_its_queue(
        self, connection, channel, queue_type
    ):
        arguments = {"x-queue-type": queue_type, "x-single-active-consumer": True}
        queue = Queue(f"kombu-it-{uuid.uuid4().hex}", queue_arguments=arguments)
        name = await channel.declare_queue(queue)
        standby = await connection.channel()
        await standby.declare_queue(queue)
        for i in range(40):
            await channel.publish(envelope(i), exchange="", routing_key=name)

        first, second = [], []
        for consuming, held in ((channel, first), (standby, second)):
            await consuming.basic_qos(prefetch_count=2)
            await consuming.basic_consume(name, callback=lambda body, message, held=held: held.append(message))
        assert await self.hold(channel, first, 2, 2) == 2
        for prefetch_count in (3, 6, 12):
            assert await self.hold(channel, first, prefetch_count, prefetch_count) >= prefetch_count
            assert await self.hold(standby, second, 2, 0) == 0

        await channel.close()
        assert await self.hold(standby, second, 2, 2) == 2
        assert await self.hold(standby, second, 3, 3) >= 3
        await standby.basic_qos(prefetch_count=2)
        for message in second:
            await message.ack()
        second.clear()
        assert await self.hold(standby, second, 2, 2) == 2
        await standby.queue_delete(name)

    async def test_a_change_leaves_an_auto_delete_queue_in_place(self, channel, queue):
        received = []
        await channel.basic_qos(prefetch_count=5)
        await channel.basic_consume(queue, callback=lambda body, message: received.append(body))

        for prefetch_count in (6, 2):
            await channel.basic_qos(prefetch_count=prefetch_count)
        await channel.publish(envelope({"v": "after"}), exchange="", routing_key=queue)

        assert await channel.drain_events(timeout=5)
        assert received == [{"v": "after"}]


class TestChannelLoss:
    """The broker takes the channel or a consumer away while the connection stays."""

    @staticmethod
    async def drain(channel, until):
        async with asyncio.timeout(10):
            while not until():
                await channel.drain_events(timeout=1)

    async def test_messages_of_a_closed_channel_come_back_and_none_is_settled_by_an_old_ack(self, connection, channel):
        name = await channel.declare_queue(Queue(f"kombu-it-{uuid.uuid4().hex}"))
        for i in range(3):
            await channel.publish(envelope(i), exchange="", routing_key=name)
        held = []
        await channel.basic_qos(prefetch_count=2)
        await channel.basic_consume(name, callback=lambda body, message: held.append((body, message)))
        await self.drain(channel, lambda: len(held) == 2)

        await (await channel._aio_channel.get_underlay_channel()).basic_ack(delivery_tag=999)
        with pytest.raises(connection.connection_errors):
            await channel.drain_events(timeout=5)
        old = [message for _body, message in held]
        held.clear()
        await self.drain(channel, lambda: len(held) == 2)
        for message in old:
            await message.ack()
        assert not await channel.drain_events(timeout=0.5)
        assert [body for body, _message in held] == [0, 1]

        for _body, message in held:
            await message.ack()
        await self.drain(channel, lambda: len(held) == 3)
        assert held[2][0] == 2
        await channel.queue_delete(name)

    async def test_what_a_closed_connection_held_is_back_in_its_queue(self, channel):
        names = [await channel.declare_queue(Queue(f"kombu-it-{uuid.uuid4().hex}")) for _ in range(4)]
        async with Connection(AMQP_URL) as other:
            for name in names:
                await channel.publish(envelope(), exchange="", routing_key=name)
                holder, no_ack = await other.channel(), await other.channel()
                assert await holder.get(name) is not None
                await no_ack.basic_consume(name, callback=print, no_ack=True)

        await asyncio.sleep(0.2)
        left = [await channel.get(name, no_ack=True) for name in names]
        for name in names:
            await channel.queue_delete(name)
        assert None not in left


RABBITMQ_CONTAINER = os.environ.get("KOMBU_TEST_RABBITMQ_CONTAINER", "audit-rabbitmq")


def close_connection_server_side(name: str) -> None:
    """Make the broker drop the named connection, as a restart or a network cut would."""
    listing = subprocess.run(
        ["docker", "exec", RABBITMQ_CONTAINER, "rabbitmqctl", "list_connections", "pid", "client_properties"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for line in listing.splitlines():
        if name in line:
            pid = line.split("\t")[0]
            subprocess.run(
                ["docker", "exec", RABBITMQ_CONTAINER, "rabbitmqctl", "close_connection", pid, "test"],
                capture_output=True,
                check=True,
            )
            return
    raise AssertionError(f"connection {name} not found on the broker")


def rabbitmqctl_columns(*columns: str, match: str) -> str:
    """Return the last column of the connection listing row naming ``match``."""
    listing = subprocess.run(
        ["docker", "exec", RABBITMQ_CONTAINER, "rabbitmqctl", "list_connections", *columns],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for line in listing.splitlines():
        if match in line:
            return line.split("\t")[-1].strip()
    raise AssertionError(f"connection {match} not found on the broker")


@pytest.fixture
def rabbitmqctl_listing(_rabbitmqctl):
    return rabbitmqctl_columns


@pytest.fixture
def rabbitmqctl(_rabbitmqctl):
    return close_connection_server_side


@pytest.fixture
def _rabbitmqctl():
    unavailable = pytest.fail if "KOMBU_TEST_RABBITMQ_CONTAINER" in os.environ else pytest.skip
    if shutil.which("docker") is None:
        unavailable("docker is needed to close a connection from the broker side")
    probe = subprocess.run(
        ["docker", "exec", RABBITMQ_CONTAINER, "rabbitmqctl", "status"],
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        unavailable(f"rabbitmqctl is not reachable in container {RABBITMQ_CONTAINER}")


class TestDelayedDelivery:
    @pytest.fixture
    async def prefix(self, connection, channel):
        prefix = f"kombu-it-{uuid.uuid4().hex}"
        await declare_native_delayed_delivery_exchanges_and_queues(connection, "quorum", prefix=prefix)
        yield prefix
        for level in range(28):
            await channel.queue_delete(level_name(level, prefix))
            await channel.exchange_delete(level_name(level, prefix))
        await channel.exchange_delete(f"{prefix}_celery_delayed_delivery")

    async def test_a_message_reaches_the_queue_it_was_sent_to_when_it_is_due(self, connection, channel, prefix):
        exchanges = [Exchange(f"{prefix}-{i}", "topic", auto_delete=True) for i in range(2)]
        queues = [Queue(exchange.name, exchange, routing_key="a.*", auto_delete=True) for exchange in exchanges]
        received = []
        for queue in queues:
            await queue.declare(channel)
            await bind_queue_to_native_delayed_delivery_exchange(connection, queue, prefix=prefix)
            await channel.basic_consume(
                queue.name, lambda body, message, name=queue.name: received.append((name, body)), no_ack=True
            )
        sent = time.monotonic()
        for name, body in [(exchanges[0].name, "named"), (None, "as Celery 5 sends it")]:
            key = calculate_routing_key(3, "a.b", exchange=name)
            await channel.publish(envelope(body), exchange=level_name(27, prefix), routing_key=key)

        for _ in range(3):
            assert await channel.drain_events(timeout=20)

        assert time.monotonic() - sent >= 3
        assert not await channel.drain_events(timeout=0.5)
        assert sorted(received) == [
            (queues[0].name, "as Celery 5 sends it"),
            (queues[0].name, "named"),
            (queues[1].name, "as Celery 5 sends it"),
        ]


class TestTransportOptions:
    async def test_the_heartbeat_reaches_the_broker(self, rabbitmqctl_listing):
        """aio-pika drops its keyword arguments once it is handed a URL.

        The heartbeat has to travel in the URL query, and the broker's timeout
        column is where it shows up.
        """
        name = f"kombu-it-{uuid.uuid4().hex}"
        conn = Connection(f"{AMQP_URL}?name={name}", transport_options={"heartbeat": 7})
        await conn.connect()
        try:
            assert rabbitmqctl_listing("client_properties", "timeout", match=name) == "7"
        finally:
            await conn.close()


class TestRecover:
    async def test_recover_redelivers_what_was_not_acknowledged(self, channel, queue):
        await channel.publish(envelope({"v": "unacked"}), exchange="", routing_key=queue)

        first = await channel.get(queue, no_ack=False)
        assert first is not None

        await channel.basic_recover(requeue=True)

        again = await channel.get(queue, no_ack=True)
        assert again is not None
        assert again.payload == {"v": "unacked"}


class TestConnectionLoss:
    """The broker drops the connection; the transport has to notice and recover."""

    @pytest.fixture
    async def named_connection(self):
        name = f"kombu-it-{uuid.uuid4().hex}"
        conn = Connection(f"{AMQP_URL}?name={name}")
        await conn.connect()
        conn.test_name = name
        yield conn
        await conn.close()

    async def test_a_lost_connection_is_reported_and_then_reconnected(self, named_connection, rabbitmqctl):
        conn = named_connection
        channel = await conn.default_channel()
        name = await channel.declare_queue(Queue(f"kombu-it-{uuid.uuid4().hex}", durable=True))
        received = []
        await channel.basic_consume(name, callback=lambda body, message: received.append(body), no_ack=True)

        await channel.publish(envelope({"v": "before"}), exchange="", routing_key=name)
        async with asyncio.timeout(5):
            while not received:
                await channel.drain_events(timeout=1)

        rabbitmqctl(conn.test_name)
        async with asyncio.timeout(5):
            while conn.is_connected:
                await asyncio.sleep(0.05)

        with pytest.raises(conn.transport.connection_errors):
            await channel.drain_events(timeout=1)

        await conn.ensure_connection(max_retries=3)
        assert conn.is_connected

        await channel.publish(envelope({"v": "after"}), exchange="", routing_key=name)
        async with asyncio.timeout(10):
            while len(received) < 2:
                await channel.drain_events(timeout=1)

        assert received == [{"v": "before"}, {"v": "after"}]
        await channel.queue_delete(name)

    async def test_ensure_connection_does_not_report_success_on_a_dead_connection(
        self,
        named_connection,
        rabbitmqctl,
    ):
        conn = named_connection
        await conn.default_channel()

        rabbitmqctl(conn.test_name)
        async with asyncio.timeout(5):
            while conn.is_connected:
                await asyncio.sleep(0.05)

        old_connection = conn.transport._connection
        await conn.ensure_connection(max_retries=3)

        assert conn.is_connected
        assert conn.transport._connection is not old_connection
