from unittest.mock import AsyncMock

import pytest

from kombu import Exchange, Queue
from kombu.transport.base import topic_match
from kombu.transport.native_delayed_delivery import (
    DelayedQueue,
    bind_queue_to_native_delayed_delivery_exchange,
    calculate_routing_key,
    declare_native_delayed_delivery_exchanges_and_queues,
    delayed_exchanges,
    level_name,
    split_routing_key,
)

LONGEST = 2**28 - 1


class Refused(Exception):
    pass


class Broker:
    refused_errors = (Refused,)

    def __init__(self):
        self.exchanges, self.queues, self.bindings = {}, {}, set()

    async def create_channel(self):
        return Channel(self)

    channel = create_channel

    def route(self, exchange, routing_key):
        """Return each queue that a message reaches, as often as it does, and after how many seconds."""
        arrivals, todo = [], [(0, exchange, routing_key)]
        while todo:
            waited, exchange, routing_key = todo.pop()
            matching = {
                (is_queue, name)
                for source, pattern, is_queue, name in self.bindings
                if source == exchange and (self.exchanges[exchange] == "fanout" or topic_match(routing_key, pattern))
            }
            for is_queue, name in matching:
                if not is_queue:
                    todo.append((waited, name, routing_key))
                elif "x-message-ttl" in self.queues[name]:
                    arguments = self.queues[name]
                    ttl = arguments["x-message-ttl"] // 1000
                    todo.append((waited + ttl, arguments["x-dead-letter-exchange"], routing_key))
                else:
                    arrivals.append((name, waited))
        return sorted(arrivals)


class Channel:
    def __init__(self, broker):
        self._transport = self.broker = broker

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        pass

    async def declare_exchange(self, exchange):
        self.broker.exchanges[exchange.name] = exchange.type

    async def declare_queue(self, queue):
        self.broker.queues[queue.name] = queue.queue_arguments or {}
        return queue.name

    async def queue_bind(self, queue, exchange, routing_key="", arguments=None):
        if exchange:
            self.bind(self.broker.queues, queue, exchange, routing_key, is_queue=True)

    async def exchange_bind(self, destination, source="", routing_key="", arguments=None):
        self.bind(self.broker.exchanges, destination, source, routing_key, is_queue=False)

    def bind(self, destinations, destination, source, routing_key, is_queue):
        if destination not in destinations or source not in self.broker.exchanges:
            raise Refused(f"no {destination} or {source}")
        self.broker.bindings.add((source, routing_key, is_queue, destination))


@pytest.fixture
def broker():
    return Broker()


async def declare(broker, *queues):
    await declare_native_delayed_delivery_exchanges_and_queues(broker, "quorum")
    for queue in queues:
        await queue.declare(await broker.channel())
        await bind_queue_to_native_delayed_delivery_exchange(broker, queue)


@pytest.mark.parametrize("countdown", [1, 2, 5, 86400, LONGEST])
@pytest.mark.parametrize("exchange_type", ["topic", "fanout"])
async def test_a_message_reaches_its_queue_after_the_countdown(broker, countdown, exchange_type):
    await declare(broker, Queue("q", Exchange("my.tasks", exchange_type), routing_key="a.b"))

    for routing_key in (
        calculate_routing_key(countdown, "a.b", exchange="my.tasks"),
        calculate_routing_key(countdown, "a.b"),
    ):
        assert broker.route(level_name(27), routing_key) == [("q", countdown)]


@pytest.mark.parametrize(
    "exchange, routing_key, queues",
    [("x", "low", ["low"]), ("x", "tasks.low", ["tasks"]), ("other", "low", ["other"]), ("f", "low", ["f"])],
)
async def test_no_other_queue_gets_a_copy(broker, exchange, routing_key, queues):
    topic = Exchange("x", "topic")
    await declare(
        broker,
        Queue("low", topic, routing_key="low"),
        Queue("tasks", topic, routing_key="tasks.*"),
        Queue("other", Exchange("other", "topic"), routing_key="low"),
        Queue("f", Exchange("f", "fanout"), routing_key="low"),
    )

    arrivals = broker.route(level_name(27), calculate_routing_key(3, routing_key, exchange=exchange))

    assert [queue for queue, _waited in arrivals] == queues


async def test_a_message_that_is_not_delayed_arrives_once(broker):
    topic = Exchange("x", "topic")
    await declare(broker, Queue("low", topic, routing_key="low"), Queue("tasks", topic, routing_key="tasks.low"))

    assert broker.route("x", "tasks.low") == [("tasks", 0)]


async def test_a_queue_type_that_does_not_exist_is_refused(broker):
    with pytest.raises(ValueError, match="stream"):
        await declare_native_delayed_delivery_exchanges_and_queues(broker, "stream")


async def test_a_client_sets_everything_up_if_no_worker_has_run(broker):
    queue = Queue("q", Exchange("x", "topic"), routing_key="k")
    channel = await broker.channel()
    await queue.declare(channel)

    await DelayedQueue(queue, "quorum").declare(channel)
    assert broker.route(level_name(27), calculate_routing_key(6, "k", exchange="x")) == [("q", 6)]

    broker.bindings.clear()
    await DelayedQueue(queue, "quorum").declare(channel)
    assert not broker.bindings


async def test_a_client_that_may_not_bind_leaves_it_to_the_worker(broker, caplog):
    channel = await broker.channel()
    channel.exchange_bind = AsyncMock(side_effect=Refused("no permission"))

    await DelayedQueue(Queue("q", Exchange("x", "topic"), routing_key="k"), "quorum").declare(channel)

    assert "no permission" in caplog.text


@pytest.mark.parametrize(
    "countdown, routing_key, expected",
    [
        (1, "a.b", "0." * 27 + "1.a.b"),
        (6, "a.b", "0." * 25 + "1.1.0.a.b"),
        (LONGEST + 5, "a.b", "1." * 28 + "a.b"),
        (1, "1." * 28 + "a.b", "0." * 27 + "1.a.b"),
    ],
)
def test_calculate_routing_key(countdown, routing_key, expected):
    assert calculate_routing_key(countdown, routing_key) == expected


@pytest.mark.parametrize("countdown, routing_key", [(0, "a"), (-1, "a"), (1, "")])
def test_calculate_routing_key_refuses(countdown, routing_key):
    with pytest.raises(ValueError):
        calculate_routing_key(countdown, routing_key)


@pytest.mark.parametrize(
    "routing_key, expected",
    [
        (calculate_routing_key(9, "a.b", exchange="my.tasks"), ("my.tasks", "a.b")),
        (calculate_routing_key(9, "a.b"), (None, "a.b")),
        ("a.b", (None, "a.b")),
        ("exchange:99:a.b", (None, "exchange:99:a.b")),
    ],
)
def test_split_routing_key(routing_key, expected):
    assert split_routing_key(routing_key) == expected


@pytest.mark.parametrize(
    "exchange_type, routing_key, expected",
    [
        ("topic", "a.b", ["x"]),
        ("topic", "b", []),
        ("fanout", "b", ["x"]),
        ("direct", "a.b", []),
        ("headers", "a.b", []),
    ],
)
def test_delayed_exchanges(exchange_type, routing_key, expected):
    queue = Queue("q", Exchange("x", exchange_type), routing_key="a.*")

    assert delayed_exchanges(queue, routing_key) == expected
