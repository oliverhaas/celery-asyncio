from unittest.mock import AsyncMock, Mock

import pytest
from kombu import Exchange, Queue
from kombu.common import Broadcast

from celery.worker.consumer import Consumer, delayed_delivery
from celery.worker.consumer.delayed_delivery import DelayedDelivery

QUORUM = {"x-queue-type": "quorum"}


class Refused(Exception):
    pass


@pytest.fixture
def consumer(app):
    topic = Exchange("tasks", "topic")
    app.conf.task_queues = [
        Queue("first", topic, routing_key="first", queue_arguments=QUORUM),
        Queue("second", topic, routing_key="second"),
        Broadcast("everyone"),
    ]
    c = Mock(app=app)
    c.connection.refused_errors = (Refused,)
    c.task_consumer.declare = AsyncMock()
    return c


@pytest.fixture
def broker(monkeypatch):
    broker = Mock(declare=AsyncMock(), bind=AsyncMock())
    monkeypatch.setattr(delayed_delivery, "declare_native_delayed_delivery_exchanges_and_queues", broker.declare)
    monkeypatch.setattr(delayed_delivery, "bind_queue_to_native_delayed_delivery_exchange", broker.bind)
    return broker


def bound(broker):
    return [call.args[1].name for call in broker.bind.await_args_list]


@pytest.mark.parametrize(
    "url, arguments, included",
    [("amqp://", QUORUM, True), ("amqp://", {"x-queue-type": "classic"}, False), ("memory://", QUORUM, False)],
)
def test_a_consumer_runs_it_for_a_quorum_queue_on_rabbitmq(app, url, arguments, included):
    app.conf.broker_url = url
    app.conf.task_queues = [Queue("plain"), Queue("q", queue_arguments=arguments)]

    consumer = Consumer(Mock(), app=app, timer=Mock(), controller=Mock(), pool=Mock())

    assert any(isinstance(step, DelayedDelivery) for step in consumer.steps) is included


async def test_a_queue_that_is_new_exists_before_it_is_bound(consumer, broker):
    steps = Mock()
    steps.attach_mock(consumer.task_consumer.declare, "declare")
    steps.attach_mock(broker.bind, "bind")

    await DelayedDelivery(consumer).start(consumer)

    assert [call[0] for call in steps.mock_calls] == ["declare", "bind", "bind"]


async def test_what_the_broker_refuses_does_not_keep_the_other_queues_from_their_tasks(consumer, broker, caplog):
    consumer.app.conf.broker_native_delayed_delivery_queue_type = "classic"
    broker.bind.side_effect = [Refused("no such queue"), None]

    await DelayedDelivery(consumer).start(consumer)

    broker.declare.assert_awaited_once_with(consumer.connection, "classic")
    assert bound(broker) == ["first", "second"]
    assert "no delayed tasks for queue 'first'" in caplog.text


async def test_a_worker_starts_where_the_broker_refuses_to_hold_tasks(consumer, broker, caplog):
    broker.declare.side_effect = Refused("queue limit is reached")

    await DelayedDelivery(consumer).start(consumer)

    assert "workers hold them" in caplog.text
    assert "queue limit is reached" in caplog.text


async def test_a_lost_connection_restarts_the_consumer(consumer, broker):
    broker.bind.side_effect = ConnectionResetError

    with pytest.raises(ConnectionResetError):
        await DelayedDelivery(consumer).start(consumer)


async def test_a_wrong_queue_type_names_the_setting(consumer, broker):
    consumer.app.conf.broker_native_delayed_delivery_queue_type = "stream"

    with pytest.raises(ValueError, match="broker_native_delayed_delivery_queue_type"):
        await DelayedDelivery(consumer).start(consumer)
