"""Tests for kombu.entity - Exchange, Queue, binding."""

from operator import attrgetter

import pytest

from kombu import Connection
from kombu.entity import (
    PERSISTENT_DELIVERY_MODE,
    TRANSIENT_DELIVERY_MODE,
    Exchange,
    Queue,
    binding,
    maybe_delivery_mode,
)


class test_Exchange:
    """Tests for Exchange class."""

    def test_defaults(self):
        ex = Exchange("test")
        assert ex.name == "test"
        assert ex.type == "direct"
        assert ex.durable is True
        assert ex.auto_delete is False
        assert ex.delivery_mode is None
        assert ex.arguments == {}
        assert ex.no_declare is False

    def test_fanout(self):
        ex = Exchange("fanout_test", type="fanout")
        assert ex.type == "fanout"

    def test_topic(self):
        ex = Exchange("topic_test", type="topic")
        assert ex.type == "topic"

    def test_delivery_mode(self):
        ex = Exchange("test", delivery_mode="transient")
        assert ex.delivery_mode == TRANSIENT_DELIVERY_MODE

        ex = Exchange("test", delivery_mode="persistent")
        assert ex.delivery_mode == PERSISTENT_DELIVERY_MODE

    def test_hash(self):
        ex1 = Exchange("test")
        ex2 = Exchange("test")
        assert hash(ex1) == hash(ex2)
        assert hash(ex1) != hash(Exchange("other"))

    def test_eq(self):
        ex1 = Exchange("test", type="direct")
        ex2 = Exchange("test", type="direct")
        assert ex1 == ex2

    def test_eq_different_name(self):
        assert Exchange("a") != Exchange("b")

    def test_eq_different_type(self):
        assert Exchange("a", type="direct") != Exchange("a", type="fanout")

    def test_eq_not_exchange(self):
        assert Exchange("test").__eq__("not_exchange") is NotImplemented

    def test_repr(self):
        ex = Exchange("test", type="direct")
        assert "test" in repr(ex)
        assert "direct" in repr(ex)

    def test_str(self):
        ex = Exchange("test", type="direct")
        s = str(ex)
        assert "test" in s
        assert "direct" in s

    async def test_declare(self, mock_channel):
        ex = Exchange("test")
        await ex.declare(mock_channel)
        assert any(c[0] == "declare_exchange" for c in mock_channel.calls)

    async def test_declare_no_declare(self, mock_channel):
        ex = Exchange("test", no_declare=True)
        await ex.declare(mock_channel)
        assert not any(c[0] == "declare_exchange" for c in mock_channel.calls)

    async def test_declare_empty_name(self, mock_channel):
        ex = Exchange("")
        await ex.declare(mock_channel)
        # Empty name exchange still goes through declare (transport decides)
        assert any(c[0] == "declare_exchange" for c in mock_channel.calls)


@pytest.mark.parametrize("entity", [Exchange("test", type="topic"), Queue("test", Exchange("ex"))])
def test_bind_returns_a_copy_for_the_channel(entity):
    ch = object()
    bound = entity.bind(ch)
    assert bound == entity
    assert bound.channel is ch
    assert entity(ch).is_bound
    assert not entity.is_bound
    if isinstance(entity, Queue):
        assert bound.exchange.channel is ch
        assert not entity.exchange.is_bound


class test_Queue:
    """Tests for Queue class."""

    def test_an_option_the_queue_does_not_implement_is_rejected(self):
        with pytest.raises(TypeError, match="on_declared"):
            Queue("test", on_declared=print)

    @pytest.mark.parametrize(
        ("options", "expected"),
        [
            pytest.param(
                {"exchange": "ex", "durable": False}, {"exchange.durable": False, "durable": False}, id="durable"
            ),
            pytest.param(
                {"exchange": "ex", "auto_delete": True},
                {"exchange.auto_delete": True, "auto_delete": True},
                id="auto_delete",
            ),
            pytest.param(
                {"exchange": "ex", "queue_durable": False, "exchange_durable": True},
                {"exchange.durable": True, "durable": False},
                id="durable-of-each",
            ),
            pytest.param(
                {"exchange": "ex", "queue_auto_delete": True, "exchange_auto_delete": False},
                {"exchange.auto_delete": False, "auto_delete": True},
                id="auto_delete-of-each",
            ),
            pytest.param({"exchange": "ex", "delivery_mode": 1}, {"exchange.delivery_mode": 1}, id="delivery_mode"),
            pytest.param(
                {"exchange": "ex", "exchange_arguments": {"alternate-exchange": "other"}},
                {"exchange.arguments": {"alternate-exchange": "other"}},
                id="exchange_arguments",
            ),
            pytest.param({"binding_key": "a", "routing_key": "b"}, {"routing_key": "a"}, id="binding_key"),
            pytest.param({"exchange_type": "topic"}, {"exchange": None}, id="no-exchange"),
            pytest.param({"exchange": "ex", "unknown": 1}, {"exchange.name": "ex"}, id="unknown"),
        ],
    )
    def test_from_dict_takes_the_options_of_the_task_queues_setting(self, options, expected):
        queue = Queue.from_dict("q", **options)
        assert {name: attrgetter(name)(queue) for name in expected} == expected

    @pytest.mark.parametrize("argument", ["exchange", "bindings"])
    async def test_a_queue_with_several_bindings_gets_the_messages_of_each(self, argument):
        media = Exchange("media", type="direct")
        news = Exchange("news", type="topic")
        queue = Queue("all", **{argument: [binding(media, "video"), binding(media, "image"), binding(news, "a.#")]})
        async with Connection("memory://") as conn:
            channel = await conn.default_channel()
            await queue.declare(channel)
            producer = conn.Producer()
            for exchange, key in [(media, "video"), (media, "image"), (media, "audio"), (news, "a.b"), (news, "b.a")]:
                await producer.publish(key, exchange=exchange, routing_key=key)
            received = [(await queue.get(channel)).payload for _ in range(3)]
            assert received == ["video", "image", "a.b"]
            assert await queue.get(channel) is None

    @pytest.mark.parametrize("exchange_type", ["direct", "topic"])
    async def test_a_queue_without_a_routing_key_is_reached_with_none_and_with_its_name(self, exchange_type):
        exchange = Exchange("ex", type=exchange_type)
        async with Connection("memory://") as conn:
            queue = Queue("q", exchange, channel=conn)
            await queue.declare()
            producer = conn.Producer(exchange=exchange)
            for key in ("", "q", "other"):
                await producer.publish(f"key {key!r}", routing_key=key)
            assert [(await queue.get()).payload, (await queue.get()).payload] == ["key ''", "key 'q'"]
            assert await queue.get() is None

            await queue.queue_unbind()
            for key in ("", "q"):
                await producer.publish("unbound", routing_key=key)
            assert await queue.get() is None

    def test_the_limits_do_not_end_up_in_the_arguments_of_the_caller(self):
        shared = {"x-queue-mode": "lazy"}
        assert Queue("a", max_priority=5, queue_arguments=shared).queue_arguments["x-max-priority"] == 5
        assert shared == {"x-queue-mode": "lazy"}

    @pytest.mark.parametrize(
        "other",
        [
            Queue("other", Exchange("ex"), "rk"),
            Queue("q", Exchange("other"), "rk"),
            Queue("q", Exchange("ex", type="topic"), "rk"),
            Queue("q", Exchange("ex"), "other"),
            Queue("q", Exchange("ex"), "rk", durable=False),
            Queue("q", Exchange("ex"), "rk", max_priority=5),
        ],
        ids=repr,
    )
    def test_queues_with_other_options_are_not_equal(self, other):
        queue = Queue("q", Exchange("ex"), "rk")
        assert queue == Queue("q", Exchange("ex"), "rk")
        assert queue != other

    def test_defaults(self):
        q = Queue("test")
        assert q.name == "test"
        assert q.exchange is None
        assert q.routing_key == "test"  # Defaults to name
        assert q.durable is True
        assert q.exclusive is False
        assert q.auto_delete is False
        assert q.no_ack is False

    def test_with_exchange(self):
        ex = Exchange("myex", type="direct")
        q = Queue("myq", exchange=ex, routing_key="rk")
        assert q.exchange is ex
        assert q.routing_key == "rk"

    def test_exchange_string(self):
        q = Queue("myq", exchange="myex")
        assert isinstance(q.exchange, Exchange)
        assert q.exchange.name == "myex"

    def test_exchange_empty_string(self):
        q = Queue("myq", exchange="")
        assert q.exchange is None

    def test_routing_key_defaults_to_name(self):
        q = Queue("myq")
        assert q.routing_key == "myq"

    def test_routing_key_explicit(self):
        q = Queue("myq", routing_key="custom")
        assert q.routing_key == "custom"

    def test_queue_arguments(self):
        q = Queue("test", expires=60, message_ttl=30, max_length=100)
        assert q.queue_arguments["x-expires"] == 60000
        assert q.queue_arguments["x-message-ttl"] == 30000
        assert q.queue_arguments["x-max-length"] == 100

    def test_max_priority(self):
        q = Queue("test", max_priority=10)
        assert q.queue_arguments["x-max-priority"] == 10

    def test_hash(self):
        q1 = Queue("test")
        q2 = Queue("test")
        assert hash(q1) == hash(q2)

    def test_eq(self):
        assert Queue("test") == Queue("test")

    def test_eq_different_name(self):
        assert Queue("a") != Queue("b")

    def test_eq_not_queue(self):
        assert Queue("test").__eq__("not_queue") is NotImplemented

    def test_repr(self):
        assert "test" in repr(Queue("test"))

    def test_str(self):
        assert "test" in str(Queue("test"))

    async def test_declare(self, mock_channel):
        q = Queue("test")
        name = await q.declare(mock_channel)
        assert name == "test"
        assert any(c[0] == "declare_queue" for c in mock_channel.calls)

    async def test_declare_covers_the_exchange_and_the_binding(self, mock_channel):
        q = Queue("test", exchange=Exchange("myex"), routing_key="rk")
        await q.declare(mock_channel)

        assert [call[0] for call in mock_channel.calls] == [
            "declare_exchange",
            "declare_queue",
            "queue_bind",
        ]
        assert mock_channel.calls[2][1] == ("test", "myex", "rk")

    async def test_declare_no_declare(self, mock_channel):
        q = Queue("test", no_declare=True)
        name = await q.declare(mock_channel)
        assert name == "test"
        assert not any(c[0] == "declare_queue" for c in mock_channel.calls)

    async def test_queue_bind(self, mock_channel):
        ex = Exchange("myex")
        q = Queue("test", exchange=ex, routing_key="rk")
        await q.queue_bind(channel=mock_channel)
        assert any(c[0] == "queue_bind" for c in mock_channel.calls)

    async def test_queue_bind_no_exchange(self, mock_channel):
        q = Queue("test")
        await q.queue_bind(channel=mock_channel)
        # No binding if no exchange
        assert not any(c[0] == "queue_bind" for c in mock_channel.calls)

    async def test_get(self, mock_channel):
        q = Queue("test")
        result = await q.get(mock_channel)
        assert result is None  # Empty queue
        assert any(c[0] == "get" for c in mock_channel.calls)

    async def test_purge(self, mock_channel):
        q = Queue("test")
        count = await q.purge(mock_channel)
        assert count == 0
        assert any(c[0] == "queue_purge" for c in mock_channel.calls)

    async def test_delete(self, mock_channel):
        q = Queue("test")
        count = await q.delete(mock_channel)
        assert count == 0
        assert any(c[0] == "queue_delete" for c in mock_channel.calls)

    @pytest.mark.parametrize("bindings", [None, [binding(Exchange("ex", type="topic"), "a.#")]])
    @pytest.mark.parametrize("recurse", [True, False])
    def test_from_dict_rebuilds_what_as_dict_returns(self, recurse, bindings):
        exchange = Exchange(
            "ex", type="topic", durable=False, auto_delete=True, delivery_mode=1, arguments={"a": 1}, no_declare=True
        )
        queue = Queue(
            "q",
            exchange,
            "rk",
            durable=False,
            exclusive=True,
            auto_delete=True,
            no_ack=True,
            alias="other",
            no_declare=True,
            queue_arguments={"x-queue-mode": "lazy"},
            binding_arguments={"x-match": "all"},
            consumer_arguments={"x-priority": 5},
            expires=30.0,
            message_ttl=20.0,
            max_length=100,
            max_length_bytes=1000,
            max_priority=9,
            bindings=bindings,
        )

        rebuilt = Queue.from_dict(**queue.as_dict(recurse=recurse))

        assert rebuilt.as_dict(recurse=True) == queue.as_dict(recurse=True)
        assert vars(rebuilt).keys() == vars(queue).keys()


class test_binding:
    """Tests for binding class."""

    def test_init(self):
        ex = Exchange("test")
        b = binding(exchange=ex, routing_key="rk")
        assert b.exchange is ex
        assert b.routing_key == "rk"

    def test_repr(self):
        b = binding(exchange=Exchange("test"), routing_key="rk")
        assert "test" in repr(b)

    def test_str(self):
        b = binding(exchange=Exchange("test"), routing_key="rk")
        s = str(b)
        assert "rk" in s

    async def test_declare(self, mock_channel):
        ex = Exchange("test")
        b = binding(exchange=ex)
        await b.declare(mock_channel)
        assert any(c[0] == "declare_exchange" for c in mock_channel.calls)

    async def test_bind_queue(self, mock_channel):
        ex = Exchange("test")
        b = binding(exchange=ex, routing_key="rk")
        q = Queue("myq")
        q._channel = mock_channel
        await b.bind(q, mock_channel)
        assert any(c[0] == "queue_bind" for c in mock_channel.calls)

    async def test_unbind_queue(self, mock_channel):
        ex = Exchange("test")
        b = binding(exchange=ex, routing_key="rk")
        q = Queue("myq")
        q._channel = mock_channel
        await b.unbind(q, mock_channel)
        assert any(c[0] == "queue_unbind" for c in mock_channel.calls)


class test_maybe_delivery_mode:
    """Tests for maybe_delivery_mode utility."""

    def test_none(self):
        assert maybe_delivery_mode(None) == PERSISTENT_DELIVERY_MODE

    def test_string(self):
        assert maybe_delivery_mode("transient") == TRANSIENT_DELIVERY_MODE
        assert maybe_delivery_mode("persistent") == PERSISTENT_DELIVERY_MODE

    def test_int(self):
        assert maybe_delivery_mode(1) == 1
        assert maybe_delivery_mode(2) == 2
        assert maybe_delivery_mode("1") == 1
