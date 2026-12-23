import asyncio
import logging
import threading
import time
from unittest.mock import Mock, call

import pytest
from aiormq.exceptions import DeliveryError
from kombu import Connection
from kombu.utils.eventloop import default_loop_runner
from pamqp.commands import Basic

from celery.events import Event
from celery.events.receiver import CLIENT_CLOCK_SKEW
from celery.exceptions import ImproperlyConfigured


class MockProducer:
    """Stand-in for kombu's producer, whose `publish` is a coroutine."""

    raise_on_publish = False
    error = KeyError()

    def __init__(self, *args, **kwargs):
        self.sent = []

    async def publish(self, msg, *args, **kwargs):
        if self.raise_on_publish:
            raise self.error
        self.sent.append(msg)

    def close(self):
        pass

    def has_event(self, kind):
        for event in self.sent:
            if event["type"] == kind:
                return event
        return False


async def settle():
    """Let the scheduled publish tasks and their done callbacks run."""
    for _ in range(3):
        await asyncio.sleep(0)


def test_Event():
    event = Event("world war II")
    assert event["type"] == "world war II"
    assert event["timestamp"]


class test_EventDispatcher:
    def test_redis_uses_fanout_exchange(self):
        self.app.connection = Mock()
        conn = self.app.connection.return_value = Mock()
        conn.transport.driver_type = "redis"

        dispatcher = self.app.events.Dispatcher(conn, enabled=False)
        assert dispatcher.exchange.type == "fanout"

    def test_others_use_topic_exchange(self):
        self.app.connection = Mock()
        conn = self.app.connection.return_value = Mock()
        conn.transport.driver_type = "amqp"
        dispatcher = self.app.events.Dispatcher(conn, enabled=False)
        assert dispatcher.exchange.type == "topic"

    def test_takes_channel_connection(self):
        x = self.app.events.Dispatcher(channel=Mock())
        assert x.connection is x.channel.connection.client

    def test_sql_transports_disabled(self):
        conn = Mock()
        conn.transport.driver_type = "sql"
        x = self.app.events.Dispatcher(connection=conn)
        assert not x.enabled

    async def test_send(self):
        producer = MockProducer()
        producer.connection = self.app.connection_for_write()
        eventer = self.app.events.Dispatcher(Connection("amqp://"), enabled=False, buffer_while_offline=False)
        eventer.producer = producer
        eventer.enabled = True
        eventer.send("World War II", ended=True)
        await settle()
        assert producer.has_event("World War II")
        eventer.enabled = False
        eventer.send("World War III")
        await settle()
        assert not producer.has_event("World War III")

        evs = ("Event 1", "Event 2", "Event 3")
        eventer.enabled = True
        eventer.producer.raise_on_publish = True
        eventer.buffer_while_offline = False
        eventer.send("Event X")
        await settle()
        assert not producer.has_event("Event X")
        assert not eventer._outbound_buffer

        eventer.buffer_while_offline = True
        for ev in evs:
            eventer.send(ev)
        await settle()
        assert [routing_key for _, routing_key in eventer._outbound_buffer] == list(evs)

        eventer.producer.raise_on_publish = False
        eventer.flush()
        await settle()
        for ev in evs:
            assert producer.has_event(ev)
        assert not eventer._outbound_buffer

    async def test_flush_sends_only_the_newest_worker_offline(self):
        producer = MockProducer()
        producer.connection = self.app.connection_for_write()
        eventer = self.app.events.Dispatcher(Connection("amqp://"), enabled=False, buffer_while_offline=True)
        eventer.producer = producer
        eventer.enabled = True
        eventer.producer.raise_on_publish = True
        for type_, number in [("worker-offline", 1), ("worker-online", 2), ("worker-offline", 3), ("task-sent", 4)]:
            eventer.send(type_, number=number)
        await settle()

        eventer.producer.raise_on_publish = False
        eventer.flush()
        await settle()

        assert [event["number"] for event in producer.sent] == [2, 3, 4]

    async def test_send_buffers_what_the_publish_task_failed_to_deliver(self, caplog):
        producer = MockProducer()
        producer.raise_on_publish = True
        eventer = self.app.events.Dispatcher(Connection("memory://"), enabled=False, buffer_while_offline=True)
        eventer.producer = producer
        eventer.enabled = True

        with caplog.at_level(logging.WARNING, logger="celery.events.dispatcher"):
            eventer.send("task-sent", uuid=1)
            await settle()

        assert [routing_key for _, routing_key in eventer._outbound_buffer] == ["task.sent"]
        assert "task.sent buffered" in caplog.text

    async def test_an_event_that_a_deleted_queue_missed_is_not_sent_again(self, caplog):
        producer = MockProducer()
        producer.raise_on_publish = True
        producer.error = DeliveryError(None, Basic.Nack())
        eventer = self.app.events.Dispatcher(Connection("amqp://"), enabled=False, buffer_while_offline=True)
        eventer.producer = producer
        eventer.enabled = True

        eventer.send("worker-offline")
        await settle()

        assert not eventer._outbound_buffer
        assert "worker.offline" not in caplog.text

    async def test_send_without_buffering_warns_about_the_dropped_event(self, caplog):
        producer = MockProducer()
        producer.raise_on_publish = True
        eventer = self.app.events.Dispatcher(Connection("memory://"), enabled=False, buffer_while_offline=False)
        eventer.producer = producer
        eventer.enabled = True

        with caplog.at_level(logging.WARNING, logger="celery.events.dispatcher"):
            eventer.send("task-sent", uuid=1)
            await settle()

        assert not eventer._outbound_buffer
        assert "task.sent dropped" in caplog.text

    def test_send_from_a_thread_without_a_loop_reaches_the_broker(self):
        producer = MockProducer()
        eventer = self.app.events.Dispatcher(Mock(), enabled=False)
        eventer.producer = producer
        eventer.enabled = True
        assert eventer._event_loop is None

        eventer.send("task-sent", uuid=1)

        deadline = time.monotonic() + 5
        while not producer.sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert producer.has_event("task-sent")

    def test_send_buffer_group(self):
        buf_received = [None]
        producer = MockProducer()
        producer.connection = self.app.connection_for_write()
        connection = Mock()
        connection.transport.driver_type = "amqp"
        eventer = self.app.events.Dispatcher(
            connection,
            enabled=False,
            buffer_group={"task"},
            buffer_limit=2,
        )
        eventer.producer = producer
        eventer.enabled = True
        eventer._publish = Mock(name="_publish")

        def on_eventer_publish(events, *args, **kwargs):
            buf_received[0] = list(events)

        eventer._publish.side_effect = on_eventer_publish
        assert not eventer._group_buffer["task"]
        eventer.on_send_buffered = Mock(name="on_send_buffered")
        eventer.send("task-received", uuid=1)
        prev_buffer = eventer._group_buffer["task"]
        assert eventer._group_buffer["task"]
        eventer.on_send_buffered.assert_called_with()
        eventer.send("task-received", uuid=1)
        assert not eventer._group_buffer["task"]
        # The payload is a detached copy, so it still holds both events after
        # the live buffer was cleared. It used to be the live list itself, which
        # meant the recorded call was [] and, since publishing is a coroutine
        # here, so was what actually went to the broker.
        (published_events, published_producer, published_routing_key) = eventer._publish.call_args[0]
        assert len(published_events) == 2
        assert published_producer is eventer.producer
        assert published_routing_key == "task.multi"
        assert published_events is not prev_buffer
        # clear in place
        assert eventer._group_buffer["task"] is prev_buffer
        assert len(buf_received[0]) == 2
        eventer.on_send_buffered = None
        eventer.send("task-received", uuid=1)

    def test_a_full_group_buffer_leaves_the_failed_events_alone(self):
        eventer = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"}, buffer_limit=1)
        eventer.producer = MockProducer()
        eventer.enabled = True
        eventer._outbound_buffer.append((Event("task-sent", uuid=1), "task.sent"))
        eventer._publish = Mock(name="_publish")

        eventer.send("task-received", uuid=2)

        assert [args[2] for args, _ in eventer._publish.call_args_list] == ["task.multi"]
        assert len(eventer._outbound_buffer) == 1

    def test_flush_no_groups_no_errors(self):
        eventer = self.app.events.Dispatcher(Mock())
        eventer.flush(errors=False, groups=False)

    @pytest.mark.parametrize("flush_kwargs", [{"groups": False}, {"errors": False}])
    def test_flush_after_close_keeps_the_buffered_events(self, flush_kwargs):
        # A reconnect closes the dispatcher, and its successor takes the buffers over.
        eventer = self.app.events.Dispatcher(Mock(), enabled=False)
        error_event, group_event = Event("worker-heartbeat"), Event("task-received", uuid="t1")
        eventer._outbound_buffer.append((error_event, "worker.heartbeat"))
        eventer._group_buffer["task"].append(group_event)

        eventer.close()
        eventer.flush(**flush_kwargs)

        assert list(eventer._outbound_buffer) == [(error_event, "worker.heartbeat")]
        assert eventer._group_buffer["task"] == [group_event]

    @pytest.mark.parametrize("explicit_producer", [False, True])
    def test_close_waits_for_a_publish_in_progress(self, explicit_producer):
        publishing, finish = threading.Event(), threading.Event()
        sent, errors = [], []

        class BlockingProducer:
            def publish(self, event, **kwargs):
                publishing.set()
                finish.wait(5)
                sent.append(event["type"])

        producer = BlockingProducer()
        eventer = self.app.events.Dispatcher(Connection("memory://"), enabled=False, buffer_while_offline=False)
        eventer.producer = producer
        eventer.enabled = True

        def send():
            try:
                if explicit_producer:
                    eventer.publish("task-sent", {}, producer)
                else:
                    eventer.send("task-sent")
            except Exception as exc:
                errors.append(exc)

        publisher = threading.Thread(target=send)
        publisher.start()
        assert publishing.wait(5)
        closer = threading.Thread(target=eventer.close)
        closer.start()
        closer.join(0.1)
        close_was_blocked = closer.is_alive()
        finish.set()
        publisher.join(5)
        closer.join(5)

        assert close_was_blocked
        assert not errors
        assert sent == ["task-sent"]
        assert eventer.producer is None

    def test_close_drops_a_send_that_was_still_building_its_event(self):
        building, finish = threading.Event(), threading.Event()
        sent = []

        class RecordingProducer:
            def publish(self, event, **kwargs):
                sent.append(event)

        def slow_event(*args, **kwargs):
            building.set()
            finish.wait(5)
            return Event(*args, **kwargs)

        eventer = self.app.events.Dispatcher(Connection("memory://"), enabled=False, buffer_while_offline=False)
        eventer.producer = RecordingProducer()
        eventer.enabled = True
        publisher = threading.Thread(target=eventer.send, args=("task-sent",), kwargs={"Event": slow_event})
        publisher.start()
        assert building.wait(5)

        eventer.close()
        finish.set()
        publisher.join(5)

        assert sent == []

    def test_extend_buffer_takes_over_the_events_buffered_by_group(self):
        # A reconnect replaces the worker's dispatcher, and the task events
        # waiting for the next flush went down with the old one.
        old = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"})
        received, started = Event("task-received", uuid=1), Event("task-started", uuid=1)
        old._group_buffer["task"].extend([received, started])
        new = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"})

        new.extend_buffer(old)

        assert new._group_buffer["task"] == [received, started]
        assert old._group_buffer["task"] == []

    def test_extend_buffer_keeps_an_event_appended_to_the_old_list_afterwards(self):
        old = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"})
        received, succeeded = Event("task-received", uuid=1), Event("task-succeeded", uuid=1)
        held_by_pool_thread = old._group_buffer["task"]
        held_by_pool_thread.append(received)
        new = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"})

        new.extend_buffer(old)
        held_by_pool_thread.append(succeeded)

        assert new._group_buffer["task"] == [received, succeeded]
        assert old._group_buffer["task"] == []

    def test_extend_buffer_puts_the_old_events_first(self):
        old = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"})
        new = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"})
        first, second = Event("task-received", uuid=1), Event("task-received", uuid=2)
        old._group_buffer["task"].append(first)
        new._group_buffer["task"].append(second)

        new.extend_buffer(old)

        assert new._group_buffer["task"] == [first, second]

    def test_group_flush_keeps_events_appended_during_the_publish(self):
        # Appends that land while a publish is in flight belong to the next
        # flush. Clearing the whole list destroyed them silently.
        eventer = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"}, buffer_limit=100)
        eventer.producer = MockProducer()
        eventer.enabled = True
        buf = eventer._group_buffer["task"]

        def append_during_publish(events, *args, **kwargs):
            buf.append(Event("task-succeeded", uuid=99))

        eventer._publish = Mock(name="_publish", side_effect=append_during_publish)
        eventer.send("task-received", uuid=1)
        eventer.send("task-received", uuid=2)

        eventer.flush()

        assert len(eventer._publish.call_args[0][0]) == 2
        assert [e["uuid"] for e in buf] == [99]

    def test_error_flush_keeps_entries_that_failed_to_republish(self):
        # _publish re-buffers what it could not send, and clearing the buffer
        # after the replay threw that away again.
        eventer = self.app.events.Dispatcher(Mock(), enabled=False)
        eventer.producer = MockProducer()
        eventer.enabled = True
        eventer._outbound_buffer.append((Event("task-sent", uuid=1), "task.sent"))

        def rebuffer(event, producer, routing_key, **kwargs):
            eventer._outbound_buffer.append((event, routing_key))

        eventer._publish = Mock(name="_publish", side_effect=rebuffer)

        eventer.flush(groups=False)

        assert len(eventer._outbound_buffer) == 1

    async def test_buffered_entries_do_not_hold_on_to_the_exception(self):
        # The exception pins its traceback and every frame below it, which for a
        # dispatcher retrying against a dead broker is the leak.
        producer = MockProducer()
        producer.raise_on_publish = True
        eventer = self.app.events.Dispatcher(Connection("memory://"), enabled=False, buffer_while_offline=True)
        eventer.producer = producer
        eventer.enabled = True

        eventer.send("task-sent", uuid=1)
        await settle()

        (entry,) = eventer._outbound_buffer
        assert len(entry) == 2
        assert not any(isinstance(part, BaseException) for part in entry)

    async def test_publish_without_a_producer_is_a_no_op(self):
        # Stale timers keep calling a closed dispatcher after a reconnect. Each
        # call used to raise AttributeError and land in the buffer.
        eventer = self.app.events.Dispatcher(Connection("memory://"), enabled=False, buffer_while_offline=True)
        eventer.enabled = True
        eventer.producer = None

        eventer.send("worker-heartbeat")
        await settle()

        assert not eventer._outbound_buffer

    def test_enter_exit(self):
        conn = self.app.connection_for_write()
        d = self.app.events.Dispatcher(conn)
        d.close = Mock()
        with d as _d:
            assert _d
        d.close.assert_called_with()

    def test_enable_disable_callbacks(self):
        on_enable = Mock()
        on_disable = Mock()
        conn = self.app.connection_for_write()
        with self.app.events.Dispatcher(conn, enabled=False) as d:
            d.on_enabled.add(on_enable)
            d.on_disabled.add(on_disable)
            d.enable()
            on_enable.assert_called_with()
            d.disable()
            on_disable.assert_called_with()

    async def test_enabled_disable(self):
        connection = self.app.connection_for_write()
        channel = await connection.channel()
        try:
            dispatcher = self.app.events.Dispatcher(connection, enabled=True)
            on_channel = self.app.events.Dispatcher(connection, enabled=True, channel=channel)

            assert dispatcher.enabled
            assert dispatcher.producer.serializer == self.app.conf.event_serializer
            assert on_channel.producer._channel is channel

            dispatcher.disable()
            dispatcher.disable()  # disabling twice is a no-op
            on_channel.disable()
            assert not dispatcher.enabled
            assert dispatcher.producer is None
            assert on_channel.channel is channel

            dispatcher.enable()
            assert dispatcher.enabled
            assert dispatcher.producer
        finally:
            await connection.close()


class test_EventReceiver:
    def test_process(self):
        message = {"type": "world-war"}

        got_event = [False]

        def my_handler(event):
            got_event[0] = True

        connection = Mock()
        connection.transport_cls = "memory"
        r = self.app.events.Receiver(
            connection,
            handlers={"world-war": my_handler},
            node_id="celery.tests",
        )
        r._receive(message, object())
        assert got_event[0]

    def test_accept_argument(self):
        r = self.app.events.Receiver(Mock(), accept={"app/foo"})
        assert r.accept == {"app/foo"}

    def test_event_queue_prefix__default(self):
        r = self.app.events.Receiver(Mock())
        assert r.queue.name.startswith("celeryev.")

    def test_event_queue_prefix__setting(self):
        self.app.conf.event_queue_prefix = "eventq"
        r = self.app.events.Receiver(Mock())
        assert r.queue.name.startswith("eventq.")

    def test_event_queue_prefix__argument(self):
        r = self.app.events.Receiver(Mock(), queue_prefix="fooq")
        assert r.queue.name.startswith("fooq.")

    def test_event_exchange__default(self):
        r = self.app.events.Receiver(Mock())
        assert r.exchange.name == "celeryev"

    def test_event_exchange__setting(self):
        self.app.conf.event_exchange = "exchange_ev"
        r = self.app.events.Receiver(Mock())
        assert r.exchange.name == "exchange_ev"

    def test_catch_all_event(self):
        message = {"type": "world-war"}
        got_event = [False]

        def my_handler(event):
            got_event[0] = True

        connection = Mock()
        connection.transport_cls = "memory"
        r = self.app.events.Receiver(connection, node_id="celery.tests")
        r.handlers["*"] = my_handler
        r._receive(message, object())
        assert got_event[0]

    def test_event_from_message_localize_disabled(self):
        r = self.app.events.Receiver(Mock(), node_id="celery.tests")
        r.adjust_clock = Mock()
        ts_adjust = Mock()

        r.event_from_message(
            {"type": "worker-online", "clock": 313},
            localize=False,
            adjust_timestamp=ts_adjust,
        )
        ts_adjust.assert_not_called()
        r.adjust_clock.assert_called_with(313)

    def test_event_from_message_clock_from_client(self):
        r = self.app.events.Receiver(Mock(), node_id="celery.tests")
        r.clock.value = 302
        r.adjust_clock = Mock()

        body = {"type": "task-sent"}
        r.event_from_message(
            body,
            localize=False,
            adjust_timestamp=Mock(),
        )
        assert body["clock"] == r.clock.value + CLIENT_CLOCK_SKEW

    def test_receive_multi(self):
        r = self.app.events.Receiver(Mock(name="connection"))
        r.process = Mock(name="process")
        efm = r.event_from_message = Mock(name="event_from_message")

        def on_efm(*args):
            return args

        efm.side_effect = on_efm
        r._receive([1, 2, 3], Mock())
        r.process.assert_has_calls([call(1), call(2), call(3)])

    def test_event_queue_is_exclusive_by_default(self):
        # RabbitMQ 4.3.0 refuses transient non-exclusive queues.
        q = self.app.events.Receiver(Mock(name="connection")).queue

        assert q.exclusive is True
        assert q.durable is False

    def test_asking_only_for_a_durable_event_queue_still_works(self):
        # The new default must not turn into an ImproperlyConfigured for a
        # caller that only asked for durability.
        self.app.conf.update(event_queue_durable=True)
        q = self.app.events.Receiver(Mock(name="connection")).queue

        assert q.durable is True
        assert q.exclusive is False

    def test_event_queue_exclusive(self):
        self.app.conf.update(event_queue_exclusive=True, event_queue_durable=False)

        ev_recv = self.app.events.Receiver(Mock(name="connection"))
        q = ev_recv.queue

        assert q.exclusive is True
        assert q.durable is False
        assert q.auto_delete is True

    def test_event_queue_durable_and_validation(self):
        self.app.conf.update(event_queue_exclusive=False, event_queue_durable=True)
        ev_recv = self.app.events.Receiver(Mock(name="connection"))
        q = ev_recv.queue

        assert q.durable is True
        assert q.exclusive is False
        assert q.auto_delete is False

        self.app.conf.update(event_queue_exclusive=True, event_queue_durable=True)

        with pytest.raises(ImproperlyConfigured):
            self.app.events.Receiver(Mock(name="connection"))


def test_State(app):
    state = app.events.State()
    assert dict(state.workers) == {}


def test_default_dispatcher(app):
    with app.events.default_dispatcher() as d:
        assert d.connection is app.async_connection
        assert d._event_loop is default_loop_runner().loop


class DummyConn:
    class transport:
        driver_type = "amqp"


def test_get_exchange_default_type():
    from celery.events import event

    conn = DummyConn()
    ex = event.get_exchange(conn)
    assert ex.type == "topic"
    assert ex.name == event.EVENT_EXCHANGE_NAME


def test_get_exchange_redis_type():
    from celery.events import event

    class RedisConn:
        class transport:
            driver_type = "redis"

    conn = RedisConn()
    ex = event.get_exchange(conn)
    assert ex.type == "fanout"
    assert ex.name == event.EVENT_EXCHANGE_NAME


@pytest.mark.parametrize("scheme", ["redis", "rediss", "valkey", "valkeys"])
def test_get_exchange_of_each_redis_scheme(scheme):
    from celery.events import event

    assert event.get_exchange(Connection(f"{scheme}://")).type == "fanout"


def test_get_exchange_custom_name():
    from celery.events import event

    conn = DummyConn()
    ex = event.get_exchange(conn, name="custom")
    assert ex.name == "custom"


def test_group_from():
    from celery.events import event

    print("event.py loaded from:", event.__file__)
    assert event.group_from("task-sent") == "task"
    assert event.group_from("custom-my-event") == "custom"
    assert event.group_from("foo") == "foo"
