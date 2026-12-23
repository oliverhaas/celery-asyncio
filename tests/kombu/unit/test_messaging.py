"""Tests for kombu.messaging - async Producer and Consumer."""

import asyncio
from itertools import count
from unittest.mock import AsyncMock, patch

import pytest

from kombu import Connection, Exchange, Queue
from kombu.exceptions import (
    ChannelError,
    ConnectionError,
    ContentDisallowed,
    DecodeError,
    OperationalError,
    UnroutableError,
)
from kombu.message import Message
from kombu.messaging import Consumer, Producer
from kombu.serialization import register, unregister
from kombu.simple import SimpleQueue
from kombu.transport.memory import Transport as MemoryTransport
from kombu.utils.json import dumps as json_dumps


class test_Producer:
    """Tests for Producer class."""

    def test_init_defaults(self):
        conn = Connection("memory://")
        p = Producer(conn)
        assert p.connection is conn
        assert p.exchange.name == ""
        assert p.routing_key == ""
        assert p.serializer is None
        assert p.auto_declare is True

    def test_an_option_the_producer_does_not_implement_is_rejected(self):
        with pytest.raises(TypeError, match="durable"):
            Producer(Connection("memory://"), durable=True)

    def test_init_with_exchange(self):
        conn = Connection("memory://")
        ex = Exchange("test", type="direct")
        p = Producer(conn, exchange=ex)
        assert p.exchange is ex

    def test_init_exchange_string(self):
        conn = Connection("memory://")
        p = Producer(conn, exchange="test")
        assert isinstance(p.exchange, Exchange)
        assert p.exchange.name == "test"

    def test_init_exchange_empty_string(self):
        conn = Connection("memory://")
        p = Producer(conn, exchange="")
        assert p.exchange.name == ""

    def test_init_custom_routing_key(self):
        conn = Connection("memory://")
        p = Producer(conn, routing_key="my_key")
        assert p.routing_key == "my_key"

    def test_repr(self):
        conn = Connection("memory://")
        p = Producer(conn)
        assert "Producer" in repr(p)

    async def test_publish(self):
        async with Connection("memory://") as conn:
            channel = await conn.default_channel()
            p = Producer(conn)
            await p.publish({"hello": "world"}, routing_key="test_q")

            # Verify message is in the queue
            msg = await channel.get("test_q", no_ack=True)
            assert msg is not None
            body = msg.decode()
            assert body == {"hello": "world"}

    async def test_publish_custom_serializer(self):
        async with Connection("memory://") as conn:
            p = Producer(conn, serializer="json")
            await p.publish({"data": 123}, routing_key="test_q")

            channel = await conn.default_channel()
            msg = await channel.get("test_q", no_ack=True)
            assert msg is not None

    async def test_publish_custom_exchange(self):
        async with Connection("memory://") as conn:
            ex = Exchange("myex", type="direct")
            p = Producer(conn, exchange=ex)
            await p.publish({"test": True}, routing_key="rk")

    async def test_context_manager(self):
        async with Connection("memory://") as conn, conn.Producer() as p:
            await p.publish({"test": True}, routing_key="test_q")

    async def test_declare(self):
        async with Connection("memory://") as conn:
            ex = Exchange("myex")
            p = Producer(conn, exchange=ex)
            await p.declare()
            assert p._declared is True
            # Second declare is a no-op
            await p.declare()

    async def test_auto_declare(self):
        async with Connection("memory://") as conn:
            ex = Exchange("myex")
            p = Producer(conn, exchange=ex, auto_declare=True)
            await p.publish({"test": True}, routing_key="test_q")
            assert p._declared is True

    async def test_no_auto_declare(self):
        async with Connection("memory://") as conn:
            p = Producer(conn, auto_declare=False)
            await p.publish({"test": True}, routing_key="test_q")
            assert p._declared is False

    async def test_publish_with_properties(self):
        async with Connection("memory://") as conn:
            p = Producer(conn)
            await p.publish(
                {"test": True},
                routing_key="test_q",
                priority=5,
                expiration=30.0,
                delivery_mode=2,
            )


async def _published(body="x", *, producer=None, **options):
    async with Connection("memory://") as conn:
        await Producer(conn, **(producer or {})).publish(body, routing_key="test_q", **options)
        channel = await conn.default_channel()
        return await channel.get("test_q", no_ack=True)


class test_Producer_message:
    @pytest.mark.parametrize(
        ("producer", "options", "mode"),
        [
            pytest.param({}, {}, 2, id="default"),
            pytest.param({"exchange": Exchange(delivery_mode="transient")}, {}, 1, id="of-the-exchange"),
            pytest.param({"exchange": Exchange(delivery_mode=1)}, {"exchange": ""}, 1, id="exchange-by-name"),
            pytest.param({}, {"exchange": Exchange(delivery_mode=1)}, 1, id="of-the-exchange-of-the-message"),
            pytest.param({}, {"delivery_mode": "transient"}, 1, id="by-name"),
            pytest.param({"exchange": Exchange(delivery_mode=1)}, {"delivery_mode": "persistent"}, 2, id="both"),
        ],
    )
    async def test_the_delivery_mode_is_persistent_unless_somebody_says_otherwise(self, producer, options, mode):
        message = await _published(producer=producer, **options)
        assert message.properties["delivery_mode"] == mode

    @pytest.mark.parametrize(
        ("body", "options", "encoding", "raw"),
        [
            pytest.param('{"a": 1}', {}, "utf-8", b'{"a": 1}', id="text"),
            pytest.param("ä", {"content_encoding": "latin-1"}, "latin-1", b"\xe4", id="text-in-another-encoding"),
            pytest.param(b"\x00\xff", {}, "binary", b"\x00\xff", id="bytes"),
            pytest.param(bytearray(b"\x00\xff"), {}, "binary", b"\x00\xff", id="bytearray"),
        ],
    )
    async def test_a_body_with_a_content_type_is_sent_as_it_is(self, body, options, encoding, raw):
        message = await _published(body, content_type="application/x-mine", serializer="json", **options)
        assert (message.content_type, message.content_encoding) == ("application/x-mine", encoding)
        assert message.body == raw

    @pytest.mark.parametrize("body", [3, [65, 66]])
    async def test_a_content_type_needs_a_body_of_text_or_bytes(self, body):
        with pytest.raises(TypeError):
            await _published(body, content_type="application/x-mine")

    @pytest.mark.parametrize("option", ["timeout", "confirm_timeout"])
    async def test_a_publish_that_takes_too_long_raises(self, option):
        async with Connection("memory://") as conn:
            channel = await conn.default_channel()
            channel.publish = lambda **kwargs: asyncio.sleep(60)
            with pytest.raises(TimeoutError):
                await conn.Producer().publish("x", routing_key="test_q", **{option: 0.01})

    @pytest.mark.parametrize(
        ("exchange", "expected"),
        [
            pytest.param(Exchange("ex", type="topic"), ("ex", "a.b"), id="topic"),
            pytest.param(Exchange("fan", type="fanout"), ("fan", "a.b"), id="fanout"),
            pytest.param("", ("", "test_q"), id="default"),
        ],
    )
    async def test_a_message_knows_its_exchange_and_its_routing_key(self, exchange, expected):
        queue = Queue("test_q", exchange, "a.#" if exchange else "")
        async with Connection("memory://") as conn:
            channel = await conn.default_channel()
            await queue.declare(channel)
            await conn.Producer().publish("x", exchange=exchange, routing_key=expected[1])
            message = await queue.get(channel)
        assert (message.delivery_info["exchange"], message.delivery_info["routing_key"]) == expected
        assert "delivery_info" not in message.properties


@pytest.mark.parametrize("make", [Producer, Consumer, lambda channel: SimpleQueue(channel, "test_q")])
async def test_a_channel_can_take_the_place_of_the_connection(make):
    async with Connection("memory://") as conn:
        channel = await conn.channel()
        user = make(channel)
        assert await user._ensure_channel() is channel


class test_Consumer:
    """Tests for Consumer class."""

    async def test_no_ack_and_the_arguments_of_a_queue_are_honoured(self):
        channel = RecordingChannel()
        queues = [Queue("one", no_ack=True, consumer_arguments={"x-priority": 5}), Queue("two")]
        await Consumer(channel, queues).consume()
        await Consumer(channel, queues[:1], no_ack=False).consume()
        await Consumer(channel, queues[1:]).consume(no_ack=True)
        assert channel.consumer_options == [
            {"no_ack": True, "arguments": {"x-priority": 5}},
            {"no_ack": False},
            {"no_ack": False, "arguments": {"x-priority": 5}},
            {"no_ack": True},
        ]

    async def test_without_auto_declare_it_declares_nothing(self):
        channel = RecordingChannel()
        await Consumer(channel, [Queue("one")], auto_declare=False).consume()
        assert (channel.declared, channel.consumed) == ([], ["one"])

    async def test_a_subclass_can_receive_the_messages(self):
        received = []

        class Mine(Consumer):
            no_ack = True

            def receive(self, body, message):
                received.append(body)

        async with Connection("memory://") as conn:
            await conn.Producer().publish({"a": 1}, routing_key="test_q")
            async with Mine(conn, Queue("test_q")):
                await conn.drain_events(timeout=1)
        assert received == [{"a": 1}]

    @pytest.mark.parametrize("where", ["class", "list filled later"])
    async def test_the_callbacks_can_come_from_somewhere_else_than_the_call(self, where):
        received = []

        class Mine(Consumer):
            callbacks = [lambda body, message: received.append(body)] if where == "class" else None

        callbacks = None if where == "class" else []
        async with Connection("memory://") as conn:
            await conn.Producer().publish({"a": 1}, routing_key="test_q")
            consumer = Mine(conn, Queue("test_q"), callbacks=callbacks)
            if where == "list filled later":
                callbacks.append(lambda body, message: received.append(body))
            async with consumer:
                await conn.drain_events(timeout=1)
        assert received == [{"a": 1}]

    async def test_a_message_nobody_handles_is_an_error(self):
        async with Connection("memory://") as conn:
            await conn.Producer().publish("x", routing_key="test_q")
            async with conn.Consumer([Queue("test_q")]):
                with pytest.raises(NotImplementedError):
                    await conn.drain_events(timeout=1)

    @pytest.mark.parametrize("argument", ["callbacks", "on_message", "on_decode_error"])
    async def test_a_plain_function_can_acknowledge(self, argument, caplog):
        messages = []

        def handle(*args):
            message = next(arg for arg in args if isinstance(arg, Message))
            messages.append(message)
            message.ack()

        options = {argument: [handle] if argument == "callbacks" else handle}
        async with Connection("memory://") as conn:
            body = {"content_type": "application/json"} if argument == "on_decode_error" else {}
            await conn.Producer().publish("{truncated", routing_key="test_q", **body)
            async with conn.Consumer([Queue("test_q")], **options):
                await conn.drain_events(timeout=1)
            assert [message.acknowledged for message in messages] == [True]
            assert await Queue("test_q").get(conn) is None
        assert "await" not in caplog.text

    def test_init_defaults(self):
        conn = Connection("memory://")
        q = Queue("test")
        c = Consumer(conn, queues=[q])
        assert c.connection is conn
        assert c.queues == [q]
        assert c.callbacks == []
        assert not c.no_ack
        assert c.auto_declare is True
        assert c.accept is None

    def test_an_option_the_consumer_does_not_implement_is_rejected(self):
        with pytest.raises(TypeError, match="tag_prefix"):
            Consumer(Connection("memory://"), queues=[Queue("test")], tag_prefix="a")

    def test_init_with_callbacks(self):
        conn = Connection("memory://")

        def cb(body, msg):
            pass

        c = Consumer(conn, queues=[], callbacks=[cb])
        assert c.callbacks == [cb]

    def test_queues_property(self):
        conn = Connection("memory://")
        q = Queue("test")
        c = Consumer(conn, queues=[q])
        assert c.queues == [q]

    def test_add_queue(self):
        conn = Connection("memory://")
        c = Consumer(conn, queues=[])
        q = Queue("test")
        c.add_queue(q)
        assert q in c.queues
        # Adding same queue again is a no-op
        c.add_queue(q)
        assert len(c.queues) == 1

    def test_repr(self):
        conn = Connection("memory://")
        c = Consumer(conn, queues=[Queue("test")])
        assert "Consumer" in repr(c)
        assert "1 queues" in repr(c)

    async def test_consume_and_callback(self):
        received = []

        def on_message(body, message):
            received.append(body)

        async with Connection("memory://") as conn:
            q = Queue("test_q")
            # Publish a message first
            async with conn.Producer() as p:
                await p.publish({"hello": "world"}, routing_key="test_q")

            # Consume it
            async with conn.Consumer([q], callbacks=[on_message]):
                await conn.drain_events(timeout=1.0)

            assert len(received) == 1
            assert received[0] == {"hello": "world"}

    async def test_consume_no_ack(self):
        received = []

        def on_message(body, message):
            received.append(body)

        async with Connection("memory://") as conn:
            q = Queue("test_q")
            async with conn.Producer() as p:
                await p.publish({"test": True}, routing_key="test_q")

            async with conn.Consumer([q], callbacks=[on_message], no_ack=True):
                await conn.drain_events(timeout=1.0)

            assert len(received) == 1

    async def test_cancel(self):
        async with Connection("memory://") as conn:
            q = Queue("test_q")
            consumer = conn.Consumer([q])
            await consumer.consume()
            assert consumer._running
            await consumer.cancel()
            assert not consumer._running

    async def test_context_manager(self):
        async with Connection("memory://") as conn:
            q = Queue("test_q")
            async with conn.Consumer([q]) as consumer:
                assert consumer._running
            assert not consumer._running

    async def test_purge_declares_the_queues_and_counts_their_messages(self):
        async with Connection("memory://") as conn:
            queue = Queue("test_purge", Exchange("test_purge"), routing_key="key")
            consumer = conn.Consumer([queue])
            assert await consumer.purge() == 0

            async with conn.Producer(exchange=queue.exchange) as producer:
                await producer.publish({"a": 1}, routing_key="key")
                await producer.publish({"b": 2}, routing_key="key")
            assert await consumer.purge() == 2

    async def test_multiple_callbacks(self):
        received1 = []
        received2 = []

        def cb1(body, message):
            received1.append(body)

        def cb2(body, message):
            received2.append(body)

        async with Connection("memory://") as conn:
            q = Queue("test_q")
            async with conn.Producer() as p:
                await p.publish({"data": 1}, routing_key="test_q")

            async with conn.Consumer([q], callbacks=[cb1, cb2]):
                await conn.drain_events(timeout=1.0)

            assert len(received1) == 1
            assert len(received2) == 1


class RecordingChannel:
    """A channel that records what a Consumer asks the broker to do."""

    no_ack_consumers = None

    def __init__(self):
        self.declared = []
        self.bound = []
        self.consumed = []
        self.consumer_options = []
        self.cancelled = []
        self.ops = []
        self._tags = count()

    async def declare_exchange(self, exchange):
        pass

    async def declare_queue(self, queue):
        self.declared.append(queue.name)
        return queue.name

    async def queue_bind(self, queue, exchange, routing_key="", arguments=None):
        self.bound.append((queue, exchange, routing_key))

    async def basic_consume(self, queue, callback, consumer_tag=None, **options):
        self.consumed.append(queue)
        self.consumer_options.append(options)
        self.ops.append(("consume", queue))
        return f"tag-{next(self._tags)}"

    async def basic_qos(self, prefetch_count):
        self.ops.append(("qos", prefetch_count))

    async def basic_cancel(self, consumer_tag):
        self.cancelled.append(consumer_tag)


class test_Consumer_registration:
    async def test_two_calls_at_once_make_one_consumer(self):
        channel = RecordingChannel()
        basic_consume = channel.basic_consume

        async def slow_basic_consume(**kwargs):
            await asyncio.sleep(0)
            return await basic_consume(**kwargs)

        channel.basic_consume = slow_basic_consume
        consumer = Consumer(channel, queues=[Queue("one")])
        await asyncio.gather(consumer.consume(), consumer.consume())

        assert channel.consumed == ["one"]


class test_Consumer_with_a_connection_of_the_user:
    async def test_it_needs_the_channel_only(self):
        channel = RecordingChannel()

        class Broker:
            async def default_channel(self):
                return channel

        async with Consumer(Broker(), queues=[Queue("one")]) as consumer:
            await consumer.qos(prefetch_count=2)
            await SimpleQueue(Broker(), "two")._consume()

        assert channel.ops == [("consume", "one"), ("qos", 2), ("consume", "two")]
        assert channel.cancelled == ["tag-0"]


class test_Consumer_consume:
    """consume() after add_queue()."""

    def _queue(self, name):
        return Queue(name, exchange=Exchange("ex", type="direct"), routing_key=name)

    async def test_declares_and_consumes_a_queue_added_after_the_first_consume(self):
        channel = RecordingChannel()
        consumer = Consumer(channel, queues=[self._queue("one")])
        await consumer.consume()
        consumer.add_queue(self._queue("two"))
        await consumer.consume()

        assert channel.declared == ["one", "two"]
        assert channel.bound == [("one", "ex", "one"), ("two", "ex", "two")]
        assert channel.consumed == ["one", "two"]

    async def test_it_consumes_from_a_queue_between_consume_and_cancel(self):
        consumer = Consumer(RecordingChannel(), queues=[self._queue("one")])
        assert not consumer.consuming_from("one")
        await consumer.consume()
        assert consumer.consuming_from("one")
        await consumer.cancel()
        assert not consumer.consuming_from("one")

    async def test_does_not_register_a_second_consumer_for_a_queue(self):
        channel = RecordingChannel()
        consumer = Consumer(channel, queues=[self._queue("one")])
        await consumer.consume()
        await consumer.consume()
        await consumer.consume()

        assert channel.consumed == ["one"]
        assert channel.declared == ["one"]

    async def test_a_queue_added_later_delivers_messages(self):
        received = []

        async with Connection("memory://") as conn:
            exchange = Exchange("ex", type="direct")
            consumer = conn.Consumer(
                [Queue("one", exchange=exchange, routing_key="one")],
                callbacks=[lambda body, message: received.append(body)],
            )
            await consumer.consume()
            consumer.add_queue(Queue("two", exchange=exchange, routing_key="two"))
            await consumer.consume()

            async with conn.Producer(exchange=exchange) as producer:
                await producer.publish({"for": "two"}, routing_key="two")
            await conn.drain_events(timeout=1.0)

        assert received == [{"for": "two"}]


class test_Consumer_cancel_by_queue:
    async def test_cancels_the_broker_consumer_for_that_queue_only(self):
        channel = RecordingChannel()
        consumer = Consumer(channel, queues=[Queue("one"), Queue("two")])
        await consumer.consume()

        await consumer.cancel_by_queue("one")

        assert channel.cancelled == ["tag-0"]
        assert consumer.consuming_from("one") is False
        assert consumer.consuming_from("two") is True

    async def test_stops_delivery_from_the_cancelled_queue(self):
        received = []

        async with Connection("memory://") as conn:
            consumer = conn.Consumer(
                [Queue("one"), Queue("two")],
                callbacks=[lambda body, message: received.append(body)],
                no_ack=True,
            )
            await consumer.consume()
            await consumer.cancel_by_queue("one")

            async with conn.Producer() as producer:
                await producer.publish({"for": "one"}, routing_key="one")
                await producer.publish({"for": "two"}, routing_key="two")
            await conn.drain_events(timeout=1.0)

        assert received == [{"for": "two"}]

    async def test_an_unknown_queue_is_left_alone(self):
        channel = RecordingChannel()
        consumer = Consumer(channel, queues=[Queue("one")])
        await consumer.consume()

        await consumer.cancel_by_queue("nope")

        assert channel.cancelled == []
        assert consumer.consuming_from("one") is True


class test_Producer_declare:
    async def test_a_failing_declare_reaches_the_caller(self):
        class Mismatched:
            async def declare(self, channel):
                raise ChannelError("PRECONDITION_FAILED - inequivalent arg 'x-max-priority'")

        async with Connection("memory://") as conn:
            producer = conn.Producer()
            with pytest.raises(ChannelError, match="x-max-priority"):
                await producer.publish({"a": 1}, routing_key="declare_q", declare=[Mismatched()])

            channel = await conn.default_channel()
            assert await channel.get("declare_q", no_ack=True) is None


class test_Consumer_accept:
    """`accept` restricts what a delivered message may be decoded as.

    The disallowed cases publish JSON, which decodes fine without a
    restriction, so what they assert on is the restriction and nothing else.
    """

    async def _consume(self, *, serializer, accept, on_decode_error=None, url="memory://", **options):
        received = []
        async with Connection(url, transport_options=options) as conn:
            async with conn.Producer() as producer:
                await producer.publish({"x": 1}, routing_key="accept_q", serializer=serializer)

            consumer = conn.Consumer(
                [Queue("accept_q")],
                callbacks=[lambda body, message: received.append(body)],
                accept=accept,
                no_ack=True,
                on_decode_error=on_decode_error,
            )
            await consumer.consume()
            await conn.drain_events(timeout=1.0)
        return received

    async def test_an_accepted_content_type_is_delivered_decoded(self):
        assert await self._consume(serializer="json", accept=["json"]) == [{"x": 1}]

    @pytest.mark.parametrize("url", ["memory://", "filesystem://"])
    async def test_a_content_type_that_only_the_consumer_accepts_is_delivered_without_a_warning(
        self, caplog, tmp_path, url
    ):
        folders = {
            name: str(tmp_path / name.removesuffix("_in").removesuffix("_out"))
            for name in ("data_folder_in", "data_folder_out", "control_folder")
        }
        options = folders if url == "filesystem://" else {}

        assert await self._consume(serializer="pickle", accept=["pickle"], url=url, **options) == [{"x": 1}]
        assert caplog.messages == []

    async def test_a_disallowed_content_type_raises_content_disallowed(self):
        with pytest.raises(ContentDisallowed, match="application/json"):
            await self._consume(serializer="json", accept=["yaml"])

    async def test_a_disallowed_content_type_goes_to_on_decode_error(self):
        errors = []
        received = await self._consume(
            serializer="json",
            accept=["yaml"],
            on_decode_error=lambda message, exc: errors.append(exc),
        )
        assert received == []
        assert [type(exc) for exc in errors] == [ContentDisallowed]

    @pytest.mark.parametrize(("accept", "calls"), [(["json"], 0), (["recorded"], 1)])
    async def test_only_an_accepted_body_is_decoded_and_only_once(self, accept, calls):
        decoded = []
        register("recorded", str, decoded.append, "application/x-recorded")
        try:
            await self._consume(serializer="recorded", accept=accept, on_decode_error=lambda message, exc: None)
        finally:
            unregister("recorded")

        assert len(decoded) == calls

    async def test_an_empty_list_accepts_nothing(self):
        with pytest.raises(ContentDisallowed):
            await self._consume(serializer="json", accept=[])

    async def test_a_raw_on_message_callback_still_gets_the_restriction(self):
        seen = []
        async with Connection("memory://") as conn:
            async with conn.Producer() as producer:
                await producer.publish({"x": 1}, routing_key="accept_q", serializer="json")

            consumer = conn.Consumer(
                [Queue("accept_q")],
                on_message=seen.append,
                accept=["yaml"],
                no_ack=True,
            )
            await consumer.consume()
            await conn.drain_events(timeout=1.0)

        assert len(seen) == 1
        with pytest.raises(ContentDisallowed):
            seen[0].payload


@pytest.fixture
def sleeps(monkeypatch):
    """Record what the retry loop waits for, without waiting for it."""
    recorded = []

    async def sleep(delay, result=None):
        recorded.append(delay)
        return result

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return recorded


class test_Producer_retry:
    """`retry` and `retry_policy` on publish."""

    async def _flaky_connection(self, failures):
        """A memory connection whose channels fail the first publishes.

        The failures are attached per channel, so a publish retried on a
        reconnected channel meets the next one.
        """
        conn = Connection("memory://")
        await conn.connect()
        attempts = []
        open_channel = conn.channel

        async def flaky_channel():
            channel = await open_channel()
            publish = channel.publish

            async def flaky_publish(*args, **kwargs):
                attempts.append(kwargs["publish_id"])
                if failures:
                    raise failures.pop(0)
                return await publish(*args, **kwargs)

            channel.publish = flaky_publish
            return channel

        conn.channel = flaky_channel
        return conn, attempts

    async def test_a_failed_publish_is_retried_until_the_broker_takes_it(self):
        conn, attempts = await self._flaky_connection(
            [ConnectionError("broker went away"), ChannelError("channel closed")],
        )
        async with conn:
            producer = conn.Producer(auto_declare=False)
            await producer.publish(
                {"a": 1},
                routing_key="retry_q",
                retry=True,
                retry_policy={"max_retries": 3, "interval_start": 0, "interval_step": 0},
            )

            assert len(attempts) == 3
            channel = await conn.default_channel()
            message = await channel.get("retry_q", no_ack=True)
            assert message.decode() == {"a": 1}

    async def test_a_message_that_reaches_no_queue_is_not_sent_again(self, sleeps):
        conn, attempts = await self._flaky_connection([UnroutableError("reached no queue")])
        async with conn:
            channel = await conn.default_channel()
            with pytest.raises(UnroutableError):
                await conn.Producer().publish({"a": 1}, routing_key="retry_q", mandatory=True, retry=True)
            assert await conn.default_channel() is channel
        assert (len(attempts), sleeps) == (1, [])

    async def test_what_the_broker_refuses_is_not_retried(self, monkeypatch):
        monkeypatch.setattr(MemoryTransport, "refused_errors", (ChannelError,))
        conn, attempts = await self._flaky_connection([ChannelError("no such exchange")])
        async with conn:
            with pytest.raises(ChannelError, match="no such exchange"):
                await conn.Producer(auto_declare=False).publish({"a": 1}, routing_key="retry_q", retry=True)

        assert len(attempts) == 1

    @pytest.mark.parametrize(
        ("failure", "reconnects"),
        [(ChannelError("channel closed"), False), (ConnectionError("broker went away"), True)],
    )
    async def test_a_retry_reconnects_only_if_the_connection_failed(self, failure, reconnects):
        conn, _ = await self._flaky_connection([failure])
        async with conn:
            used = conn.transport
            await conn.Producer(auto_declare=False).publish(
                {"a": 1}, routing_key="retry_q", retry=True, retry_policy={"interval_start": 0}
            )
            assert (conn.transport is not used) is reconnects

    async def test_every_attempt_of_one_publish_has_the_same_id(self):
        conn, attempts = await self._flaky_connection([ConnectionError("no reply")])
        async with conn:
            producer = conn.Producer(auto_declare=False)
            for _ in range(2):
                await producer.publish(1, routing_key="retry_q", retry=True, retry_policy={"interval_start": 0})
            message = await (await conn.default_channel()).get("retry_q", no_ack=True)

        first, repeated, second = attempts
        assert first == repeated != second
        assert "publish_id" not in message.properties

    async def test_the_retry_policy_backs_off_and_reports_every_failure(self, sleeps):
        failures = [ConnectionError(f"attempt {i}") for i in range(10)]
        conn, attempts = await self._flaky_connection(failures)
        reported = []

        async with conn:
            producer = conn.Producer(auto_declare=False)
            with pytest.raises(OperationalError, match="attempt 3"):
                await producer.publish(
                    {"a": 1},
                    routing_key="retry_q",
                    retry=True,
                    retry_policy={
                        "max_retries": 3,
                        "interval_start": 1.0,
                        "interval_step": 2.0,
                        "interval_max": 4.0,
                        "errback": lambda exc, interval: reported.append((str(exc), interval)),
                    },
                )

        assert len(attempts) == 4
        assert reported == [("attempt 0", 1.0), ("attempt 1", 3.0), ("attempt 2", 4.0)]
        assert sleeps == [1.0, 3.0, 4.0]

    async def test_the_first_wait_is_capped_at_interval_max(self, sleeps):
        conn, _ = await self._flaky_connection([ConnectionError("broker went away")])
        async with conn:
            producer = conn.Producer(auto_declare=False)
            await producer.publish({"a": 1}, routing_key="retry_q", retry=True, retry_policy={"interval_max": 0.5})

        assert sleeps == [0.5]

    async def test_reply_to_can_be_a_queue(self):
        async with Connection("memory://") as conn:
            await conn.Producer(auto_declare=False).publish(1, routing_key="reply_q", reply_to=Queue("answers"))
            message = await (await conn.default_channel()).get("reply_q", no_ack=True)

        assert message.properties["reply_to"] == "answers"

    async def test_a_redial_that_fails_is_retried_too(self):
        conn, attempts = await self._flaky_connection([ConnectionError("broker went away")])
        connect = conn.connect
        redials = []

        async def flaky_connect():
            redials.append(1)
            if len(redials) <= 2:
                raise ConnectionError("still down")
            return await connect()

        conn.connect = flaky_connect
        producer = conn.Producer(auto_declare=False)
        await producer.publish(
            {"a": 1},
            routing_key="retry_q",
            retry=True,
            retry_policy={"max_retries": 5, "interval_start": 0, "interval_step": 0},
        )

        assert len(redials) == 3
        assert len(attempts) == 2
        channel = await conn.default_channel()
        message = await channel.get("retry_q", no_ack=True)
        assert message.decode() == {"a": 1}
        await conn.close()

    async def test_the_retry_policy_covers_the_first_connect(self, monkeypatch):
        conn = Connection("memory://")
        connect = MemoryTransport.connect
        dials = []

        async def flaky_connect(transport):
            dials.append(1)
            if len(dials) <= 2:
                raise ConnectionError("broker down")
            await connect(transport)

        monkeypatch.setattr(MemoryTransport, "connect", flaky_connect)
        async with conn.Producer(exchange=Exchange("ex", type="direct")) as producer:
            await producer.publish(
                {"a": 1},
                routing_key="retry_q",
                retry=True,
                retry_policy={"max_retries": 3, "interval_start": 0, "interval_step": 0},
            )

        assert len(dials) == 3
        await conn.close()

    async def test_without_retry_the_first_failure_reaches_the_caller(self):
        conn, attempts = await self._flaky_connection([ConnectionError("broker went away")])
        async with conn:
            producer = conn.Producer(auto_declare=False)
            with pytest.raises(ConnectionError, match="broker went away"):
                await producer.publish({"a": 1}, routing_key="retry_q")

        assert len(attempts) == 1


class test_Producer_shared_connection:
    RETRY = {"retry": True, "retry_policy": {"max_retries": 3, "interval_start": 0, "interval_step": 0}}

    async def test_publishes_that_fail_together_reconnect_once(self, network_transports):
        conn = Connection("network://")
        await conn.connect()
        network_transports[0].lost = True

        await asyncio.gather(*(conn.Producer().publish(i, routing_key="q", **self.RETRY) for i in range(20)))
        await conn.Producer().publish("later", routing_key="q")

        old, new = network_transports
        assert (old.count("close"), new.count("close")) == (1, 0)
        channel = await conn.default_channel()
        assert channel._transport is new
        assert channel._queues["q"].qsize() == 21
        await conn.close()

    async def test_a_producer_follows_a_reconnect_by_another_and_declares_its_exchange_again(self, network_transports):
        conn = Connection("network://")
        producer = conn.Producer(exchange=Exchange("ex", type="fanout"))
        await producer.publish("before", routing_key="q")

        await conn.Producer().revive()
        await producer.publish("after", routing_key="q")
        await producer.publish("again", routing_key="q")

        channel = await conn.default_channel()
        assert channel._transport is network_transports[1]
        assert [name for name, *_ in channel.calls] == ["declare_exchange", "publish", "publish"]
        await conn.close()


class test_Consumer_shared_connection:
    async def _consuming(self, received, **options):
        conn = Connection("network://")
        consumer = conn.Consumer([Queue("q")], callbacks=[lambda body, _: received.append(body)], **options)
        await consumer.consume()
        return conn, consumer

    async def test_it_goes_on_after_a_producer_reconnected(self, network_transports):
        received = []
        conn, consumer = await self._consuming(received, no_ack=True)
        await consumer.qos(prefetch_count=7)
        consumer.add_queue(Queue("not_consumed"))
        await conn.drain_events()

        await conn.Producer().revive()
        channel = await conn.default_channel()
        with patch.object(channel, "basic_qos", AsyncMock()) as basic_qos:
            await conn.drain_events()
        await conn.Producer().publish("after", routing_key="q")
        await conn.drain_events()
        await consumer.consume()

        assert received == ["after"]
        basic_qos.assert_awaited_once_with(prefetch_count=7)
        assert [(queue, no_ack) for queue, _, no_ack in channel._consumers.values()] == [
            ("q", True),
            ("not_consumed", True),
        ]
        await conn.close()

    async def test_a_resume_that_fails_is_tried_again_by_the_next_drain(self, network_transports):
        received = []
        conn, _ = await self._consuming(received)
        await conn.Producer().revive()
        channel = await conn.default_channel()

        with (
            patch.object(channel, "basic_consume", side_effect=ConnectionError("gone")),
            pytest.raises(ConnectionError, match="gone"),
        ):
            await conn.drain_events()
        await conn.Producer().publish("after", routing_key="q")
        await conn.drain_events()

        assert received == ["after"]
        await conn.close()

    async def test_a_cancel_while_it_is_resumed_leaves_nothing_registered(self, network_transports):
        conn, consumer = await self._consuming([])
        await conn.Producer().revive()
        channel = await conn.default_channel()
        basic_consume = channel.basic_consume

        async def cancelled_meanwhile(**kwargs):
            tag = await basic_consume(**kwargs)
            await consumer.cancel()
            return tag

        with patch.object(channel, "basic_consume", cancelled_meanwhile):
            await conn.drain_events()

        assert channel._consumers == {}
        await conn.close()

    async def test_closing_the_connection_ends_it_until_it_consumes_again(self, network_transports):
        conn, consumer = await self._consuming([])
        await conn.close()
        await consumer.qos(prefetch_count=1)
        assert len(network_transports) == 1

        await conn.drain_events()
        channel = await conn.default_channel()
        assert channel._consumers == {}

        await consumer.consume()
        await conn.drain_events()
        assert len(channel._consumers) == 1
        await conn.close()


class test_Consumer_prefetch_count:
    async def test_the_prefetch_count_is_applied_before_consuming(self):
        channel = RecordingChannel()
        consumer = Consumer(channel, queues=[Queue("one")], prefetch_count=10)
        await consumer.consume()

        assert channel.ops == [("qos", 10), ("consume", "one")]

    async def test_a_queue_added_later_does_not_reapply_it(self):
        channel = RecordingChannel()
        consumer = Consumer(channel, queues=[Queue("one")], prefetch_count=10)
        await consumer.consume()
        consumer.add_queue(Queue("two"))
        await consumer.consume()

        assert channel.ops == [("qos", 10), ("consume", "one"), ("consume", "two")]

    async def test_no_prefetch_count_leaves_the_channel_alone(self):
        channel = RecordingChannel()
        consumer = Consumer(channel, queues=[Queue("one")])
        await consumer.consume()

        assert channel.ops == [("consume", "one")]


class test_Consumer_on_decode_error:
    """A body the message cannot decode reaches `on_decode_error`."""

    async def _publish_undecodable(self, channel):
        envelope = {
            "body": "{ this is not json",
            "content-type": "application/json",
            "content-encoding": "utf-8",
            "properties": {},
            "headers": {},
        }
        await channel.publish(
            message=json_dumps(envelope).encode("utf-8"),
            exchange="",
            routing_key="broken_q",
        )

    async def test_a_body_that_will_not_decode_goes_to_on_decode_error(self):
        errors = []
        received = []

        async with Connection("memory://") as conn:
            await self._publish_undecodable(await conn.default_channel())
            consumer = conn.Consumer(
                [Queue("broken_q")],
                callbacks=[lambda body, message: received.append(body)],
                no_ack=True,
                on_decode_error=lambda message, exc: errors.append((message, exc)),
            )
            await consumer.consume()
            await conn.drain_events(timeout=1.0)

        assert received == []
        assert len(errors) == 1
        message, exc = errors[0]
        assert isinstance(exc, DecodeError)
        assert message.body == b"{ this is not json"

    async def test_without_a_handler_the_decode_error_reaches_the_caller(self):
        async with Connection("memory://") as conn:
            await self._publish_undecodable(await conn.default_channel())
            consumer = conn.Consumer([Queue("broken_q")], callbacks=[lambda body, message: None], no_ack=True)
            await consumer.consume()
            with pytest.raises(DecodeError):
                await conn.drain_events(timeout=1.0)
