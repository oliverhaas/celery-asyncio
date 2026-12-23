import asyncio
import errno
import json
import logging
import socket
import threading
from uuid import uuid4
from collections import deque
from contextlib import suppress
from functools import partial
from time import monotonic, time
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

try:
    from amqp import ChannelError
except ImportError:
    ChannelError = type("ChannelError", (Exception,), {})

from kombu import Connection as KombuConnection
from kombu import Consumer as KombuConsumer
from kombu import Message, Queue
from kombu.common import Broadcast, QoS
from kombu.exceptions import ContentDisallowed, DecodeError, OperationalError, SerializerNotInstalled
from kombu.transport.memory import Transport as MemoryTransport
from kombu.utils.limits import TokenBucket

from celery import bootsteps, signals
from celery.contrib.testing.mocks import ContextMock
from celery.exceptions import RestartFreqExceeded, WorkerShutdown, WorkerTerminate
from celery.utils.collections import LimitedSet
from celery.utils.scheduling import Timer
from celery.utils.time import utcoffset
from celery.worker import background, loops
from celery.worker import state as worker_state
from celery.worker.consumer.connection import Connection
from celery.worker.consumer.consumer import (
    CANCEL_TASKS_BY_DEFAULT,
    CLOSE,
    CONNECTION_RETRY,
    TERMINATE,
    Consumer,
    Evloop,
)
from celery.worker.consumer.events import Events
from celery.worker.consumer.gossip import Gossip
from celery.worker.consumer.heart import Heart
from celery.worker.consumer.mingle import Mingle
from celery.worker.consumer.tasks import Tasks
from celery.worker.request import Request
from celery.worker.state import REVOKE_EXPIRES, active_requests, successful_requests


class ConsumerTestCase:
    def get_consumer(self, no_hub=False, **kwargs):
        consumer = Consumer(
            on_task_request=Mock(),
            init_callback=Mock(),
            pool=Mock(),
            app=self.app,
            timer=Mock(queue=[]),
            controller=Mock(),
            hub=None if no_hub else Mock(),
            **kwargs,
        )
        consumer.blueprint = Mock(name="blueprint")
        consumer.blueprint.start = AsyncMock(name="blueprint.start")
        consumer.blueprint.restart = AsyncMock(name="blueprint.restart")
        consumer.blueprint.shutdown = AsyncMock(name="blueprint.shutdown")
        consumer.pool.num_processes = 2
        consumer._restart_state = Mock(name="_restart_state")
        consumer.connection = _amqp_connection()
        consumer.connection_errors = (socket.error, OSError)
        consumer.channel_errors = (ChannelError,)
        consumer.conninfo = consumer.connection
        return consumer


class test_Consumer(ConsumerTestCase):
    def setup_method(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        self.add = add

    def test_repr(self):
        assert repr(self.get_consumer())

    def test_taskbuckets_defaultdict(self):
        c = self.get_consumer()
        assert c.task_buckets["fooxasdwx.wewe"] is None

    def test_sets_heartbeat(self):
        c = self.get_consumer(amqheartbeat=10)
        assert c.amqheartbeat == 10
        self.app.conf.broker_heartbeat = 20
        c = self.get_consumer(amqheartbeat=None)
        assert c.amqheartbeat == 20

    def test_limit_moved_to_pool(self):
        with patch("celery.worker.consumer.consumer.task_reserved") as task_reserved:
            c = self.get_consumer()
            c.qos = Mock(name="qos")
            c.on_task_request = Mock(name="on_task_request")
            request = Mock(name="request")
            c._limit_move_to_pool(request)
            task_reserved.assert_called_with(request)
            c.on_task_request.assert_called_with(request)

    @pytest.mark.parametrize(
        "active_requests_count,expected_initial,expected_maximum,enabled",
        [
            (0, 2, True, True),
            (1, 1, False, True),
            (2, 1, False, True),
            (0, 2, True, False),
            (1, 2, True, False),
            (2, 2, True, False),
        ],
    )
    @patch("celery.worker.consumer.consumer.active_requests", new_callable=set)
    async def test_restore_prefetch_count_on_restart(
        self,
        active_requests_mock,
        active_requests_count,
        expected_initial,
        expected_maximum,
        enabled,
        subtests,
    ):
        self.app.conf.worker_enable_prefetch_count_reduction = enabled

        reqs = {Mock() for _ in range(active_requests_count)}
        active_requests_mock.update(reqs)

        c = self.get_consumer()
        c.qos = Mock()

        def bp_start(*_, **__):
            if c.restart_count > 1:
                c.blueprint.state = CLOSE
            else:
                raise ConnectionError

        c.blueprint.start.side_effect = bp_start

        await c.start()

        with subtests.test("initial prefetch count is never 0"):
            assert c.initial_prefetch_count != 0

        with subtests.test(f"initial prefetch count is equal to {expected_initial}"):
            assert c.initial_prefetch_count == expected_initial

        with subtests.test("maximum prefetch is reached"):
            assert c._maximum_prefetch_restored is expected_maximum

    @patch("celery.worker.consumer.consumer.active_requests", new_callable=set)
    async def test_acks_after_a_reconnect_give_the_reduced_prefetch_count_back(self, active_requests_mock, caplog):
        caplog.set_level("INFO")
        self.app.conf.worker_enable_prefetch_count_reduction = True
        active_requests_mock.update({Mock(), Mock()})
        c = self.get_consumer(initial_prefetch_count=3, prefetch_multiplier=1)
        c.pool.num_processes = 3

        def bp_start(*_, **__):
            if c.restart_count > 1:
                c.blueprint.state = CLOSE
            else:
                raise ConnectionError

        c.blueprint.start.side_effect = bp_start
        await c.start()
        c.qos = QoS(AsyncMock(), c.initial_prefetch_count)
        c.qos.increment_eventually()

        sig = self.add.s(2, 2)
        acks = []
        c.strategies[sig.task] = lambda message, payload, ack, reject, callbacks: acks.append(ack)
        on_task_received = c.create_task_handler()
        for _ in range(3):
            on_task_received(self.task_message_from_sig(self.app, sig))

        values = []
        with patch("celery.worker.consumer.consumer.spawn_threadsafe", side_effect=lambda coro, loop: coro.close()):
            for ack in acks:
                ack()
                values.append(c.qos.value)

        assert values == [3, 4, 4]
        assert caplog.text.count("Prefetch count has been restored to the maximum of 3") == 1

    async def test_create_task_handler(self):
        c = self.get_consumer()

        sig = self.add.s(2, 2)
        message = self.task_message_from_sig(self.app, sig)

        called = []

        def strategy(msg, payload, ack, reject, callbacks):
            called.append(msg)

        c.strategies[sig.task] = strategy
        on_task_received = c.create_task_handler()
        on_task_received(message)

        assert len(called) == 1

    def test_flush_events(self):
        c = self.get_consumer()
        c.event_dispatcher = None
        c._flush_events()
        c.event_dispatcher = Mock(name="evd")
        c._flush_events()
        c.event_dispatcher.flush.assert_called_with()

    async def test_buffered_events_are_flushed_once_per_loop_pass(self):
        c = self.get_consumer()
        c.event_dispatcher = Mock(name="evd", _event_loop=asyncio.get_running_loop())

        c.on_send_event_buffered()
        c.on_send_event_buffered()
        await asyncio.sleep(0)
        c.event_dispatcher.flush.assert_called_once()

        # The next pass flushes again.
        c.on_send_event_buffered()
        await asyncio.sleep(0)
        assert c.event_dispatcher.flush.call_count == 2

    async def test_an_event_buffered_by_a_pool_thread_is_flushed_on_the_loop(self):
        # task-started and task-succeeded are sent from the pool's threads.
        c = self.get_consumer()
        loop = asyncio.get_running_loop()
        c.event_dispatcher = Mock(name="evd", _event_loop=loop)
        flushed_on = []
        c.event_dispatcher.flush.side_effect = lambda **kwargs: flushed_on.append(asyncio.get_running_loop())

        await asyncio.to_thread(c.on_send_event_buffered)
        await asyncio.sleep(0)

        assert flushed_on == [loop]

    async def test_an_event_buffered_while_the_flush_runs_gets_a_flush_of_its_own(self):
        c = self.get_consumer()
        c.event_dispatcher = Mock(name="evd", _event_loop=asyncio.get_running_loop())

        def flush_and_buffer_one_more(**kwargs):
            c.event_dispatcher.flush.side_effect = None
            c.on_send_event_buffered()

        c.event_dispatcher.flush.side_effect = flush_and_buffer_one_more
        c.on_send_event_buffered()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert c.event_dispatcher.flush.call_count == 2

    async def test_failed_events_are_retried_at_most_once_an_interval(self):
        c = self.get_consumer()
        c.event_dispatcher = Mock(name="evd", _event_loop=asyncio.get_running_loop())
        c.events_retry_interval = 0.2

        for wait in (0, 0, 0.25):
            await asyncio.sleep(wait)
            c.on_send_event_buffered()
            await asyncio.sleep(0)

        assert [kwargs["errors"] for _, kwargs in c.event_dispatcher.flush.call_args_list] == [True, False, True]

    def test_without_a_dispatcher_loop_nothing_is_scheduled(self):
        c = self.get_consumer()
        c.event_dispatcher = None
        c.on_send_event_buffered()
        c.event_dispatcher = Mock(name="evd", _event_loop=None)
        c.on_send_event_buffered()
        c.event_dispatcher.flush.assert_not_called()

    def test_schedule_bucket_request(self):
        c = self.get_consumer()
        c.timer = Mock()

        bucket = Mock()
        request = Mock()
        bucket.contents = deque()
        bucket.pop = bucket.contents.popleft
        bucket.can_consume.return_value = True

        with patch("celery.worker.consumer.consumer.Consumer._limit_move_to_pool") as task_reserved:
            bucket.contents.append((request, 3))
            c._schedule_bucket_request(bucket)
            bucket.can_consume.assert_called_with(3)
            task_reserved.assert_called_with(request)

        bucket.can_consume.return_value = False
        bucket.contents = deque()
        bucket.pop = bucket.contents.popleft
        bucket.expected_time.return_value = 3.33
        bucket.contents.append((request, 4))
        limit_order = c._limit_order
        c._schedule_bucket_request(bucket)
        assert c._limit_order == limit_order + 1
        bucket.can_consume.assert_called_with(4)
        c.timer.call_after.assert_called_with(
            3.33,
            c._on_bucket_wakeup,
            (bucket,),
            priority=c._limit_order,
        )
        bucket.expected_time.assert_called_with(4)
        assert bucket.pop() == (request, 4)

        bucket.contents = deque()
        bucket.pop = bucket.contents.popleft
        bucket.can_consume.reset_mock()
        c._schedule_bucket_request(bucket)
        bucket.can_consume.assert_not_called()

    def test_rate_limited_requests_share_one_timer_per_bucket(self):
        c = self.get_consumer()
        c.qos = Mock(name="qos")
        c.timer = Timer()
        c._limit_move_to_pool = Mock(name="_limit_move_to_pool")
        bucket = TokenBucket(1.0, capacity=1)

        for _ in range(5):
            c._limit_task(Mock(name="request"), bucket, 1)

        assert c._limit_move_to_pool.call_count == 1
        assert len(c.timer) == 1

    def test_a_rate_limited_bucket_gets_a_timer_again_after_the_connection_closes(self):
        c = self.get_consumer()
        c.qos = Mock(name="qos")
        c.timer = Timer()
        c._limit_move_to_pool = Mock(name="_limit_move_to_pool")
        bucket = c.task_buckets["limited"] = TokenBucket(1.0, capacity=1)
        for _ in range(2):
            c._limit_task(Mock(name="request"), bucket, 1)

        c.on_close()
        c._limit_task(Mock(name="request"), bucket, 1)

        assert len(c.timer) == 1

    def limited(self, c, name="limited"):
        return Request(self.TaskMessage(self.add.name, id=name, args=(1, 1)), app=self.app, task=self.add)

    @pytest.mark.parametrize(
        ("limit", "tasks", "while_waiting", "after"),
        [(None, 5, 6, 2), (None, 20, 10, 2), (12, 20, 12, 2), (4, 5, 4, 2), (1, 5, 1, 1)],
        ids=["few", "many", "higher limit", "limit", "limit below the prefetch count"],
    )
    async def test_a_rate_limited_task_leaves_its_prefetch_slot_to_the_others(self, limit, tasks, while_waiting, after):
        self.app.conf.worker_eta_task_limit = limit
        c = self.get_consumer(initial_prefetch_count=2)
        c.app.amqp.TaskConsumer = Mock(name="TaskConsumer", return_value=Mock(qos=AsyncMock()))
        await Tasks(c).start(c)
        bucket = c.task_buckets[self.add.name] = TokenBucket(1.0, capacity=1)
        requests = [self.limited(c, f"id-{n}") for n in range(tasks)]

        for request in requests:
            c._limit_task(request, bucket, 1)

        assert c.on_task_request.call_args_list == [call(requests[0])]
        assert c.qos.value == while_waiting

        bucket.can_consume = Mock(return_value=True)
        c._on_bucket_wakeup(bucket)

        assert c.on_task_request.call_args_list == [call(request) for request in requests]
        assert c.qos.value == after

    def consumer_with_waiting_tasks(self, waiting, **kwargs):
        c = self.get_consumer(**kwargs)
        c.qos = QoS(AsyncMock(), 2)
        bucket = c.task_buckets[self.add.name] = TokenBucket(1.0, capacity=1)
        bucket.can_consume = Mock(return_value=False)
        for n in range(waiting):
            c._limit_task(self.limited(c, f"id-{n}"), bucket, 1)
        return c, bucket

    def test_the_next_waiting_task_takes_over_the_place_of_one_that_starts(self):
        c, bucket = self.consumer_with_waiting_tasks(11)

        values = []
        for _ in range(11):
            bucket.can_consume.side_effect = [True, False]
            c._on_bucket_wakeup(bucket)
            values.append(c.qos.value)

        assert values == [10, 10, 10, 9, 8, 7, 6, 5, 4, 3, 2]

    @pytest.mark.parametrize(("waiting", "value"), [(0, 3), (8, 10)], ids=["none", "as many as may wait"])
    def test_a_task_past_its_eta_waits_as_a_rate_limited_one(self, waiting, value):
        c, bucket = self.consumer_with_waiting_tasks(waiting)
        c.qos.increment_eventually()

        c._limit_post_eta(self.limited(c), bucket, 1)

        assert c.qos.value == value
        c.on_task_request.assert_not_called()

        bucket.can_consume.return_value = True
        c._on_bucket_wakeup(bucket)

        assert c.qos.value == 2
        assert c.on_task_request.call_count == waiting + 1

    def test_the_tasks_of_a_lost_connection_no_longer_count(self):
        c, _ = self.consumer_with_waiting_tasks(20)

        c.on_close()
        c.qos = QoS(AsyncMock(), 2)
        c._limit_task(self.limited(c), c.task_buckets[self.add.name], 1)

        assert c.qos.value == 3

    @pytest.mark.parametrize(("multiplier", "warnings"), [(1, 1), (0, 0)], ids=["prefetch count", "no prefetch count"])
    def test_one_warning_when_waiting_tasks_begin_to_hold_up_others(self, multiplier, warnings, caplog):
        self.consumer_with_waiting_tasks(20, prefetch_multiplier=multiplier)

        assert caplog.text.count("worker_eta_task_limit") == warnings

    def test_a_drain_starts_no_task_that_waits_for_its_rate_limit(self, monkeypatch):
        c, bucket = self.consumer_with_waiting_tasks(1)
        monkeypatch.setattr(worker_state, "is_draining", True)
        bucket.can_consume.return_value = True

        c._on_bucket_wakeup(bucket)

        c.on_task_request.assert_not_called()

    @pytest.mark.parametrize("rate_limit", ["1000/s", None])
    def test_a_new_rate_limit_reaches_the_tasks_that_wait_for_the_old_one(self, rate_limit):
        self.add.rate_limit = "1/h"
        c = self.get_consumer()
        c.qos = QoS(AsyncMock(), 2)
        c.timer = Timer()
        old = c.task_buckets[self.add.name]
        for n in range(12):
            c._limit_task(self.limited(c, f"id-{n}"), old, 1)
        c.timer.call_after(0, c._limit_post_eta, (self.limited(c, "with an eta"), old, 1))
        c.qos.increment_eventually()

        self.add.rate_limit = rate_limit
        c.reset_rate_limits()
        end = monotonic() + 10
        while c.on_task_request.call_count < 13 and monotonic() < end:
            _, entry = next(c.timer)
            if entry:
                c.timer.apply_entry(entry)

        assert c.on_task_request.call_count == 13
        assert c.qos.value == 2
        assert not c.timer.queue

    def test_another_rate_limit_gives_no_token_to_this_task(self):
        self.add.rate_limit = "1/h"
        c = self.get_consumer()
        bucket = c.task_buckets[self.add.name]

        c.reset_rate_limits()

        assert c.task_buckets[self.add.name] is bucket

    async def test_max_restarts_exceeded(self):
        c = self.get_consumer()

        def se(*args, **kwargs):
            c.blueprint.state = CLOSE
            raise RestartFreqExceeded()

        c._restart_state.step.side_effect = se
        c.blueprint.start.side_effect = OSError()

        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            await c.start()
            sleep.assert_called_with(1)

    async def test_do_not_restart_when_closed(self):
        c = self.get_consumer()

        c.blueprint.state = None

        def bp_start(*args, **kwargs):
            c.blueprint.state = CLOSE

        c.blueprint.start.side_effect = bp_start
        await c.start()

        c.blueprint.start.assert_called_once_with(c)

    async def test_do_not_restart_when_terminated(self):
        c = self.get_consumer()

        c.blueprint.state = None

        def bp_start(*args, **kwargs):
            c.blueprint.state = TERMINATE

        c.blueprint.start.side_effect = bp_start
        await c.start()

        c.blueprint.start.assert_called_once_with(c)

    async def test_too_many_open_files_raises_error(self):
        c = self.get_consumer()
        err = OSError()
        err.errno = errno.EMFILE
        c.blueprint.start.side_effect = err
        with pytest.raises(WorkerTerminate):
            await c.start()

    def _closer(self, c):
        def se(*args, **kwargs):
            c.blueprint.state = CLOSE

        return se

    @pytest.mark.parametrize("broker_connection_retry", [True, False])
    async def test_blueprint_restart_when_state_not_in_stop_conditions(self, broker_connection_retry):
        c = self.get_consumer()

        # ensure that WorkerShutdown is not raised
        c.app.conf["broker_connection_retry"] = broker_connection_retry
        c.app.conf["broker_connection_retry_on_startup"] = True
        c.restart_count = -1

        # ensure that blueprint state is not in stop conditions
        c.blueprint.state = bootsteps.RUN
        c.blueprint.start.side_effect = ConnectionError()

        # stops test from running indefinitely in the while loop
        c.blueprint.restart.side_effect = self._closer(c)

        await c.start()
        c.blueprint.restart.assert_called_once()

    async def test_connection_error_stops_the_steps_before_starting_them_again(self):
        c = self.get_consumer()
        c.app.conf["broker_connection_retry"] = True
        c.app.conf["broker_connection_retry_on_startup"] = True
        c.restart_count = -1
        c.blueprint.state = bootsteps.RUN

        calls = []

        async def start(parent):
            calls.append("start")
            if len(calls) == 1:
                raise ConnectionError("broker went away")
            c.blueprint.state = CLOSE

        async def restart(parent, *args, **kwargs):
            calls.append("restart")

        c.blueprint.start = start
        c.blueprint.restart = restart

        await c.start()

        assert calls == ["start", "restart", "start"]

    @pytest.mark.parametrize("broker_channel_error_retry", [True, False])
    async def test_blueprint_restart_for_channel_errors(self, broker_channel_error_retry):
        c = self.get_consumer()

        # ensure that WorkerShutdown is not raised
        c.app.conf["broker_connection_retry"] = True
        c.app.conf["broker_connection_retry_on_startup"] = True
        c.app.conf["broker_channel_error_retry"] = broker_channel_error_retry
        c.restart_count = -1

        # ensure that blueprint state is not in stop conditions
        c.blueprint.state = bootsteps.RUN
        c.blueprint.start.side_effect = ChannelError()

        # stops test from running indefinitely in the while loop
        c.blueprint.restart.side_effect = self._closer(c)

        # restarted only when broker_channel_error_retry is True
        if broker_channel_error_retry:
            await c.start()
            c.blueprint.restart.assert_called_once()
        else:
            with pytest.raises(ChannelError):
                await c.start()

    @pytest.mark.parametrize(("lifetime", "pauses"), [(0, 1), (60, 0)])
    async def test_only_a_connection_that_is_lost_at_once_is_replaced_after_a_pause(self, lifetime, pauses):
        c = self.get_consumer()
        c.app.conf["broker_connection_retry_on_startup"] = True
        c.blueprint.state = bootsteps.RUN
        c.connection_for_read = AsyncMock(name="connection_for_read")
        c.connection_for_read.return_value.close = AsyncMock(name="close")

        async def start(parent):
            c.connection = await c.connect()
            c._connected_at -= lifetime
            raise ConnectionError("not writable")

        c.blueprint.start = start
        c.blueprint.restart.side_effect = self._closer(c)

        with patch("celery.worker.consumer.consumer.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await c.start()

        assert sleep.await_count == pauses

    @pytest.mark.parametrize("lost_in", ["step", "loop"])
    async def test_a_lost_connection_cancels_its_own_timers_and_no_others(self, lost_in):
        c = self.get_consumer()
        c.app.conf["broker_connection_retry_on_startup"] = True
        c.steps = []
        c.loop_args = tuple
        c.timer = Timer()
        kept = [c.timer.call_repeatedly(30, Mock(name="worker step"))]
        cancelled = []

        async def start(parent):
            cancelled.append(c.timer.call_repeatedly(30, Mock(name="consumer step")))
            if lost_in == "loop":
                await Evloop(c).start(c)
            raise ConnectionError

        async def loop():
            kept.append(c.timer.call_after(30, Mock(name="worker step")))
            cancelled.append(c.timer.call_after(30, c.apply_eta_task, (Mock(spec=Request, id="eta"),)))
            raise ConnectionError

        c.loop = loop
        c.blueprint.state = bootsteps.RUN
        c.blueprint.start = start
        c.blueprint.restart.side_effect = self._closer(c)

        await c.start()

        assert sorted(c.timer.queue) == kept
        assert [entry.cancelled for entry in kept + cancelled] == [False] * len(kept) + [True] * len(cancelled)

    async def test_a_lost_connection_ends_the_timers_that_arm_themselves_again(self):
        c = self.get_consumer()
        c.app.conf["broker_connection_retry_on_startup"] = True
        c.steps = []
        c.loop_args = tuple
        c.timer = Timer()

        def tick(name):
            c.timer.call_after(30, tick, (name,))

        async def tick_later():
            tick("coroutine of a consumer step")

        entry = Timer.Entry(0, fun=lambda: c.timer.enter_after(30, entry), args=())
        tick("worker step")

        async def start(parent):
            tick("consumer step")
            c.timer.call_after(30, lambda: background.spawn(tick_later()))
            c.timer.enter_after(30, entry)
            await Evloop(c).start(c)

        async def loop():
            entries = tuple(c.timer.queue)
            c.timer.clear()
            for due in entries:
                c.timer.apply_entry(due)
            tick("control command")
            await asyncio.sleep(0)
            assert len(c.timer) == 5
            raise ConnectionError

        c.loop = loop
        c.blueprint.state = bootsteps.RUN
        c.blueprint.start = start
        c.blueprint.restart.side_effect = self._closer(c)

        await c.start()

        assert {entry.args for entry in c.timer.queue} == {("worker step",), ("control command",)}

    def test_on_close_clears_the_requests(self):
        with patch("celery.worker.consumer.consumer.reserved_requests") as res:
            c = self.get_consumer()
            c.on_close()
            res.clear.assert_called_with()
            c.pool.flush.assert_called_with()

            c.controller = None
            c.timer = None
            c.pool = None
            c.on_close()

    def test_on_close_keeps_the_requests_that_are_still_running(self):
        # Wiping an executing task's entry loses what revoke/terminate looks
        # up by id and makes the reserved count wrong until it finishes.
        from celery.worker import state as worker_state

        running = Mock(id="running")
        merely_reserved = Mock(id="merely-reserved")
        worker_state.requests.update({r.id: r for r in (running, merely_reserved)})
        worker_state.reserved_requests.update((running, merely_reserved))
        worker_state.active_requests.add(running)
        try:
            c = self.get_consumer()
            c.on_close()

            assert "running" in worker_state.requests
            assert "merely-reserved" not in worker_state.requests
            assert running in worker_state.reserved_requests
            assert merely_reserved not in worker_state.reserved_requests
        finally:
            worker_state.requests.clear()
            worker_state.reserved_requests.clear()
            worker_state.active_requests.clear()

    async def test_connect_error_handler(self):
        self.app._connection = _amqp_connection()
        conn = self.app._connection.return_value
        conn.ensure_connection = AsyncMock(return_value=conn)
        c = self.get_consumer()
        assert await c.connect()
        conn.ensure_connection.assert_called()
        errback = conn.ensure_connection.call_args[0][0]
        errback(Mock(), 0)

    @patch("celery.worker.consumer.consumer.error")
    async def test_connect_error_handler_progress(self, error):
        self.app.conf.broker_connection_retry = True
        self.app.conf.broker_connection_max_retries = 3
        self.app._connection = _amqp_connection()
        conn = self.app._connection.return_value
        conn.ensure_connection = AsyncMock(return_value=conn)
        # Placeholder alt connection to satisfy failover condition
        conn.alt = [conn]
        c = self.get_consumer()
        assert await c.connect()
        errback = conn.ensure_connection.call_args[0][0]
        errback(Mock(), 2)
        assert error.call_args[0][3] == "Trying again in 2.00 seconds... (1/3)"
        errback(Mock(), 4)
        assert error.call_args[0][3] == "Trying again in 4.00 seconds... (2/3)"
        errback(Mock(), 12)
        assert error.call_args[0][3] == "Trying again in 12.00 seconds... (3/3)"
        errback(Mock(), 0)
        assert getattr(c, "broker_connection_retry_attempt", 0) == 3

    async def test_a_broker_that_stays_away_ends_the_retries(self):
        self.app.conf.broker_connection_max_retries = 0
        c = self.get_consumer()
        c.app.connection_for_read = lambda **_: KombuConnection("memory://")

        with (
            patch.object(MemoryTransport, "connect", side_effect=ConnectionError("refused")),
            pytest.raises(OperationalError, match="refused"),
        ):
            await c.connect()

    async def test_cancel_long_running_tasks_on_connection_loss(self):
        c = self.get_consumer()
        c.app.conf.worker_cancel_long_running_tasks_on_connection_loss = True

        mock_request_acks_late_not_acknowledged = Mock()
        mock_request_acks_late_not_acknowledged.task.acks_late = True
        mock_request_acks_late_not_acknowledged.acknowledged = False
        mock_request_acks_late_acknowledged = Mock()
        mock_request_acks_late_acknowledged.task.acks_late = True
        mock_request_acks_late_acknowledged.acknowledged = True
        mock_request_acks_early = Mock()
        mock_request_acks_early.task.acks_late = False
        mock_request_acks_early.acknowledged = False

        active_requests.add(mock_request_acks_late_not_acknowledged)
        active_requests.add(mock_request_acks_late_acknowledged)
        active_requests.add(mock_request_acks_early)

        await c.on_connection_error_after_connected(Mock())

        mock_request_acks_late_not_acknowledged.cancel.assert_called_once_with(c.pool)
        mock_request_acks_late_acknowledged.cancel.assert_not_called()
        mock_request_acks_early.cancel.assert_not_called()

        active_requests.clear()

    async def test_cancel_long_running_tasks_on_connection_loss__cancel_raises(self):
        # cancel() announces itself through the result backend, which on a
        # broker outage is often unreachable too. One failure must not skip
        # the requests behind it.
        c = self.get_consumer()
        c.app.conf.worker_cancel_long_running_tasks_on_connection_loss = True

        first, second = Mock(), Mock()
        for request in (first, second):
            request.task.acks_late = True
            request.acknowledged = False
            active_requests.add(request)
        first.cancel.side_effect = OSError("backend unreachable")

        try:
            await c.on_connection_error_after_connected(Mock())
            first.cancel.assert_called_once_with(c.pool)
            second.cancel.assert_called_once_with(c.pool)
        finally:
            active_requests.clear()

    async def test_cancel_long_running_tasks_on_connection_loss__warning(self):
        c = self.get_consumer()
        c.app.conf.worker_cancel_long_running_tasks_on_connection_loss = False

        with pytest.deprecated_call(match=CANCEL_TASKS_BY_DEFAULT):
            await c.on_connection_error_after_connected(Mock())

    async def test_connection_error_after_connected_closes_the_broken_connection(self):
        # The Connection bootstep has no stop(), so blueprint.restart() leaves
        # the dead socket in place and start() just overwrites the attribute,
        # leaking it (upstream feb789acc).
        c = self.get_consumer()
        c.app.conf.worker_cancel_long_running_tasks_on_connection_loss = True
        connection = c.connection = AsyncMock()

        await c.on_connection_error_after_connected(Mock())

        connection.close.assert_awaited_once_with()
        assert c.connection is None

    async def test_connection_loss_flushes_the_pool_before_the_close_requeues(self):
        c = self.get_consumer()
        c.app.conf.worker_cancel_long_running_tasks_on_connection_loss = True
        order = []
        c.pool.flush.side_effect = lambda: order.append("flush")
        connection = c.connection = AsyncMock()
        connection.close.side_effect = lambda: order.append("close")

        await c.on_connection_error_after_connected(Mock())

        assert order == ["flush", "close"]

    async def test_connection_loss_logs_its_traceback_at_debug_level(self, caplog):
        c = self.get_consumer()
        c.connection = AsyncMock()
        exc = ConnectionError("broker went away")

        with caplog.at_level(logging.DEBUG, logger="celery.worker.consumer.consumer"):
            await c.on_connection_error_after_connected(exc)

        [warning] = [r for r in caplog.records if r.levelno == logging.WARNING and CONNECTION_RETRY in r.getMessage()]
        assert warning.exc_info is None
        assert repr(exc) in warning.getMessage()
        assert any(r.levelno == logging.DEBUG and r.exc_info and r.exc_info[1] is exc for r in caplog.records)

    async def test_connection_error_after_connected_survives_a_failing_close(self):
        # The connection is already broken, so close() failing is expected and
        # must not stop the reconnect.
        c = self.get_consumer()
        c.app.conf.worker_cancel_long_running_tasks_on_connection_loss = True
        connection = c.connection = AsyncMock()
        connection.close.side_effect = OSError("broken pipe")

        await c.on_connection_error_after_connected(Mock())

        assert c.connection is None

    async def test_connection_error_after_connected_gives_up_on_a_close_that_hangs(self):
        c = self.get_consumer()
        c.app.conf.worker_cancel_long_running_tasks_on_connection_loss = True
        c.app.conf.broker_connection_timeout = 0.01
        connection = c.connection = AsyncMock()
        connection.close.side_effect = asyncio.Event().wait

        await asyncio.wait_for(c.on_connection_error_after_connected(Mock()), timeout=5)

        assert c.connection is None

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_cancel_active_requests(self):
        c = self.get_consumer()

        mock_request_acks_late_not_acknowledged = Mock(id="1")
        mock_request_acks_late_not_acknowledged.task.acks_late = True
        mock_request_acks_late_not_acknowledged.acknowledged = False
        mock_request_acks_late_acknowledged = Mock(id="2")
        mock_request_acks_late_acknowledged.task.acks_late = True
        mock_request_acks_late_acknowledged.acknowledged = True
        mock_request_acks_early = Mock(id="3")
        mock_request_acks_early.task.acks_late = False

        active_requests.add(mock_request_acks_late_not_acknowledged)
        active_requests.add(mock_request_acks_late_acknowledged)
        active_requests.add(mock_request_acks_early)

        c.cancel_active_requests()

        # The broker redelivers an acks_late task, so no RETRY announcement.
        mock_request_acks_late_not_acknowledged.cancel.assert_called_once_with(
            c.pool, emit_retry=False, interrupt_thread=True
        )
        mock_request_acks_late_acknowledged.cancel.assert_not_called()
        mock_request_acks_early.cancel.assert_called_once_with(c.pool, emit_retry=True, interrupt_thread=True)

        active_requests.clear()

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_cancel_active_requests_leaves_successful_tasks_alone(self):
        # A task that finished during the soft shutdown but has not been acked
        # yet: cancelling it would announce RETRY over its own result.
        c = self.get_consumer()

        request = Mock(id="successful-task")
        request.task.acks_late = True
        request.acknowledged = False
        active_requests.add(request)
        successful_requests.add("successful-task")

        try:
            c.cancel_active_requests()
            request.cancel.assert_not_called()
        finally:
            active_requests.clear()
            successful_requests.clear()

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_cancel_active_requests_goes_on_past_a_failing_cancel(self):
        c = self.get_consumer()
        failing, other = Mock(id="failing"), Mock(id="other")
        for request in (failing, other):
            request.task.acks_late = False
            active_requests.add(request)
        failing.cancel.side_effect = ConnectionError("result backend unreachable")

        try:
            c.cancel_active_requests()
        finally:
            active_requests.clear()

        failing.cancel.assert_called_once_with(c.pool, emit_retry=True, interrupt_thread=True)
        other.cancel.assert_called_once_with(c.pool, emit_retry=True, interrupt_thread=True)

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_cancel_active_requests_can_spare_the_threads(self):
        c = self.get_consumer()
        request = Mock(id="sync-task")
        request.task.acks_late = False
        active_requests.add(request)

        try:
            c.cancel_active_requests(interrupt_threads=False)
        finally:
            active_requests.clear()

        request.cancel.assert_called_once_with(c.pool, emit_retry=True, interrupt_thread=False)

    @pytest.mark.parametrize("broker_connection_retry", [True, False])
    @pytest.mark.parametrize("broker_connection_retry_on_startup", [None, False])
    @pytest.mark.parametrize("first_connection_attempt", [True, False])
    async def test_ensure_connected(
        self,
        subtests,
        broker_connection_retry,
        broker_connection_retry_on_startup,
        first_connection_attempt,
    ):
        c = self.get_consumer()
        c.first_connection_attempt = first_connection_attempt
        c.app.conf.broker_connection_retry_on_startup = broker_connection_retry_on_startup
        c.app.conf.broker_connection_retry = broker_connection_retry

        if broker_connection_retry is False:
            if broker_connection_retry_on_startup is None:
                with subtests.test("Deprecation warning when startup is None"):
                    with pytest.deprecated_call():
                        await c.ensure_connected(AsyncMock())

            with subtests.test("Does not retry when connect throws an error and retry is set to false"):
                conn = AsyncMock()
                conn.connect.side_effect = ConnectionError()
                with pytest.raises(ConnectionError):
                    await c.ensure_connected(conn)

    async def test_ensure_connected_retries_on_startup_without_broker_connection_retry(self):
        c = self.get_consumer()
        c.app.conf.broker_connection_retry_on_startup = True
        c.app.conf.broker_connection_retry = False
        conn = AsyncMock()

        await c.ensure_connected(conn)

        conn.ensure_connection.assert_awaited_once()
        conn.connect.assert_not_called()


@pytest.mark.parametrize(
    "broker_connection_retry_on_startup,is_connection_loss_on_startup",
    [
        pytest.param(False, True, id="shutdown on connection loss on startup"),
        pytest.param(None, True, id="shutdown on connection loss on startup when retry on startup is undefined"),
        pytest.param(False, False, id="shutdown on connection loss not on startup but startup is defined as false"),
        pytest.param(None, False, id="shutdown on connection loss not on startup and startup is not defined"),
        pytest.param(True, False, id="shutdown on connection loss not on startup but startup is defined as true"),
    ],
)
class test_Consumer_WorkerShutdown(ConsumerTestCase):
    async def test_start_raises_connection_error(
        self,
        broker_connection_retry_on_startup,
        is_connection_loss_on_startup,
        caplog,
        subtests,
    ):
        c = self.get_consumer()
        c.first_connection_attempt = bool(is_connection_loss_on_startup)
        c.app.conf["broker_connection_retry"] = False
        c.app.conf["broker_connection_retry_on_startup"] = broker_connection_retry_on_startup
        c.blueprint.start.side_effect = ConnectionError()

        with subtests.test("Consumer raises WorkerShutdown on connection restart"):
            with pytest.raises(WorkerShutdown):
                await c.start()

        record = caplog.records[0]
        with subtests.test("Critical error log message is outputted to the screen"):
            assert record.levelname == "CRITICAL"
            action = "establish" if is_connection_loss_on_startup else "re-establish"
            expected_prefix = f"Retrying to {action}"
            assert record.msg.startswith(expected_prefix)
            conn_type_name = c._get_connection_retry_type(is_connection_loss_on_startup)
            expected_connection_retry_type = f"app.conf.{conn_type_name}=False"
            assert expected_connection_retry_type in record.msg


class test_Heart:
    async def test_start(self):
        c = Mock()
        c.timer = Mock()
        c.event_dispatcher = Mock()

        with patch("celery.worker.heartbeat.Heart") as hcls:
            h = Heart(c)
            assert h.enabled
            assert h.heartbeat_interval is None
            assert c.heart is None

            await h.start(c)
            assert c.heart
            hcls.assert_called_with(c.timer, c.event_dispatcher, h.heartbeat_interval)
            c.heart.start.assert_called_with()

    async def test_start_heartbeat_interval(self):
        c = Mock()
        c.timer = Mock()
        c.event_dispatcher = Mock()

        with patch("celery.worker.heartbeat.Heart") as hcls:
            h = Heart(c, False, 20)
            assert h.enabled
            assert h.heartbeat_interval == 20
            assert c.heart is None

            await h.start(c)
            assert c.heart
            hcls.assert_called_with(c.timer, c.event_dispatcher, h.heartbeat_interval)
            c.heart.start.assert_called_with()


class test_Tasks:
    def setup_method(self):
        self.c = Mock()
        self.c.app.conf.worker_detect_quorum_queues = True
        self.c.app.conf.worker_eta_task_limit = None
        self.c.connection_errors = (socket.error, OSError)
        self.c.channel_errors = (ChannelError,)

    async def test_stop_cancels_the_task_consumer(self):
        c = self.c
        tasks = Tasks(c)
        assert c.task_consumer is None
        assert c.qos is None
        c.task_consumer = Mock()
        c.task_consumer.cancel = AsyncMock()

        await tasks.stop(c)

        c.task_consumer.cancel.assert_awaited_once_with()

    async def test_stop_without_a_consumer_does_nothing(self):
        c = self.c
        await Tasks(c).stop(c)

        assert c.task_consumer is None

    async def test_stop_survives_a_broker_that_already_went_away(self):
        c = self.c
        tasks = Tasks(c)
        c.task_consumer = Mock()
        c.task_consumer.cancel = AsyncMock(side_effect=ConnectionResetError("broker went away"))

        await tasks.stop(c)

        c.task_consumer.cancel.assert_awaited_once_with()

    async def test_stop_does_not_hide_an_unexpected_error(self):
        c = self.c
        tasks = Tasks(c)
        c.task_consumer = Mock()
        c.task_consumer.cancel = AsyncMock(side_effect=ValueError("bug"))

        with pytest.raises(ValueError):
            await tasks.stop(c)

    async def test_shutdown_closes_the_consumer_and_drops_it(self):
        c = self.c
        tasks = Tasks(c)
        c.task_consumer = consumer = Mock()
        consumer.cancel = AsyncMock()
        consumer.close = AsyncMock()

        await tasks.shutdown(c)

        consumer.close.assert_awaited_once_with()
        assert c.task_consumer is None

    async def test_start_creates_consumer_and_qos(self):
        """Test that Tasks.start creates task consumer and QoS."""
        c = self.c
        c.update_strategies = Mock()
        c.on_decode_error = Mock()
        c.initial_prefetch_count = 10
        c.app.amqp.TaskConsumer = Mock()

        tasks = Tasks(c)
        await tasks.start(c)

        c.update_strategies.assert_called_once()
        c.app.amqp.TaskConsumer.assert_called_once_with(
            c.connection,
            on_decode_error=c.on_decode_error,
        )
        assert c.task_consumer is c.app.amqp.TaskConsumer.return_value
        assert c.qos is not None
        assert c.qos.value == 10

    async def test_start_applies_the_prefetch_count_to_the_channel(self):
        c = self.c
        c.update_strategies = Mock()
        c.on_decode_error = Mock()
        c.initial_prefetch_count = 10
        c.app.amqp.TaskConsumer = Mock()
        c.app.amqp.TaskConsumer.return_value.qos = AsyncMock()

        await Tasks(c).start(c)

        c.task_consumer.qos.assert_awaited_once_with(prefetch_count=10)


class test_Events:
    def setup_method(self):
        self.c = Mock()
        self.c.connection_errors = (socket.error, OSError)
        self.c.channel_errors = (ChannelError,)
        self.c.connection_for_write = AsyncMock()

    def previous_dispatcher(self, step, close=None):
        dispatcher = self.c.event_dispatcher = Mock(name="event_dispatcher")
        dispatcher.connection.close = AsyncMock(side_effect=close)
        dispatcher.pending_publishes.return_value = set()
        return dispatcher

    def dispatcher_with_a_buffered_event(self, publish):
        dispatcher = self.c.event_dispatcher = self.app.events.Dispatcher(Mock(), enabled=False, buffer_group={"task"})
        dispatcher.producer = Mock(publish=AsyncMock(side_effect=publish))
        dispatcher.enabled = True
        dispatcher.connection = Mock(close=AsyncMock())
        dispatcher.send("task-succeeded", uuid=1)
        return dispatcher

    async def test_start_sends_task_events_in_batches(self):
        # Upstream buffers task events whenever it runs its hub. This worker
        # has none, and dropping the condition with it sent every task event
        # as a publish of its own.
        step = Events(self.c)
        self.c.event_dispatcher = None

        await step.start(self.c)

        kwargs = self.c.app.events.Dispatcher.call_args.kwargs
        assert kwargs["buffer_group"] == ["task"]
        assert kwargs["on_send_buffered"] == self.c.on_send_event_buffered

    async def test_start_closes_the_dispatcher_the_last_connection_left(self):
        step = Events(self.c)
        previous = self.previous_dispatcher(step)

        await step.start(self.c)

        previous.connection.close.assert_awaited_once_with()
        previous.disable.assert_called_once_with()
        assert self.c.event_dispatcher is not previous
        self.c.event_dispatcher.extend_buffer.assert_called_once_with(previous)
        self.c.event_dispatcher.flush.assert_called_once_with()

    @pytest.mark.parametrize("previous_start", ["succeeded", "failed"])
    async def test_a_task_still_running_after_a_reconnect_sends_its_events(self, previous_start):
        step = Events(self.c)
        request = Mock(name="request", eventer=self.previous_dispatcher(step))
        if previous_start == "failed":
            self.c.event_dispatcher = None

        with patch("celery.worker.consumer.events.active_requests", {request}):
            await step.start(self.c)

        assert request.eventer is self.c.event_dispatcher

    async def test_shutdown_closes_the_dispatcher(self):
        step = Events(self.c)
        previous = self.previous_dispatcher(step)

        await step.shutdown(self.c)

        previous.connection.close.assert_awaited_once_with()
        previous.disable.assert_called_once_with()
        assert self.c.event_dispatcher is None

    async def test_shutdown_sends_the_buffered_task_events_before_it_closes(self):
        step = Events(self.c)
        sent = []

        async def publish(body, routing_key, **kwargs):
            await asyncio.sleep(0)
            sent.append(routing_key)

        dispatcher = self.dispatcher_with_a_buffered_event(publish)
        dispatcher.connection.close.side_effect = lambda: sent.append("closed")

        await step.shutdown(self.c)

        assert sent == ["task.multi", "closed"]

    async def test_shutdown_gives_up_on_a_publish_that_does_not_finish(self, caplog):
        step = Events(self.c)
        step.shutdown_publish_timeout = 0.01

        async def publish(body, routing_key, **kwargs):
            await asyncio.Event().wait()

        dispatcher = self.dispatcher_with_a_buffered_event(publish)

        with caplog.at_level(logging.WARNING, logger="celery.worker.consumer.events"):
            await step.shutdown(self.c)

        dispatcher.connection.close.assert_awaited_once_with()
        (stuck,) = dispatcher.pending_publishes()
        with pytest.raises(asyncio.CancelledError):
            await stuck
        assert "Dropped 1 event publishes" in caplog.text

    async def test_a_connection_that_will_not_close_still_disables_the_dispatcher(self):
        step = Events(self.c)
        previous = self.previous_dispatcher(step, close=ConnectionResetError("broker went away"))

        await step.shutdown(self.c)

        previous.disable.assert_called_once_with()
        assert self.c.event_dispatcher is None

    async def test_an_unexpected_close_error_is_not_hidden(self):
        step = Events(self.c)
        self.previous_dispatcher(step, close=ValueError("bug"))

        with pytest.raises(ValueError):
            await step.shutdown(self.c)


class test_Mingle:
    async def test_start_no_replies(self):
        c = Mock()
        c.app.connection_for_read = _amqp_connection()
        mingle = Mingle(c)
        c.controller.state.revoked = LimitedSet()
        I = c.app.control.inspect.return_value = Mock()
        I._arequest = AsyncMock(return_value={})
        await mingle.start(c)

    async def test_start(self):
        c = Mock()
        c.app.connection_for_read = _amqp_connection()
        mingle = Mingle(c)
        assert mingle.enabled

        Aig = LimitedSet()
        Big = LimitedSet()
        Aig.add("Aig-1")
        Aig.add("Aig-2")
        Big.add("Big-1")

        I = c.app.control.inspect.return_value = Mock()
        I._arequest = AsyncMock(
            return_value={
                "A@example.com": {
                    "clock": 312,
                    "revoked": Aig._data,
                },
                "B@example.com": {
                    "clock": 29,
                    "revoked": Big._data,
                },
                "C@example.com": {
                    "error": "unknown method",
                },
            },
        )

        our_revoked = LimitedSet()
        our_revoked.add("ours")
        c.controller.state = worker_state

        with patch.object(worker_state, "revoked", our_revoked):
            await mingle.start(c)
        I._arequest.assert_called_with(
            "hello",
            from_node=c.hostname,
            revoked=["ours"],
        )
        c.app.clock.adjust.assert_has_calls(
            [
                call(312),
                call(29),
            ],
            any_order=True,
        )
        assert "Aig-1" in our_revoked
        assert "Aig-2" in our_revoked
        assert "Big-1" in our_revoked

    async def test_start_with_a_neighbour_whose_clock_is_ahead_keeps_local_revokes(self):
        c = Mock()
        c.app.connection_for_read = _amqp_connection()
        mingle = Mingle(c)
        ahead = monotonic() + 10**6
        theirs = {"theirs-1": [ahead, "theirs-1"], "theirs-2": [ahead + 1, "theirs-2"]}
        I = c.app.control.inspect.return_value = Mock()
        I._arequest = AsyncMock(return_value={"A@example.com": {"clock": 312, "revoked": theirs}})
        c.controller.state = worker_state

        with patch.object(worker_state, "revoked", LimitedSet(maxlen=2, expires=REVOKE_EXPIRES)) as ours:
            await mingle.start(c)
            ours.add("ours")
            assert "ours" in ours
            ours.purge(now=monotonic() + REVOKE_EXPIRES + 1)
            assert not ours


class test_Evloop:
    class Step(bootsteps.ConsumerStep):
        def __init__(self, c, handle=None, **kwargs):
            self.queue = Queue(f"step-{uuid4()}")
            self.handle = handle
            self.received = []
            super().__init__(c, **kwargs)

        def get_consumers(self, channel):
            return [KombuConsumer(channel, queues=[self.queue], callbacks=[self.on_message], accept=["json"])]

        async def on_message(self, body, message):
            self.received.append(body)
            if self.handle is not None:
                await self.handle(body)
            await message.ack()

    @pytest.fixture
    async def c(self):
        async with KombuConnection("memory://") as connection:
            c = Mock(name="consumer", steps=[], connection=connection)
            c.loop_args.return_value = ()
            yield c
            for step in c.steps:
                await step.stop(c)

    async def run(self, c, step, bodies, until, error=None):
        async def loop():
            async with asyncio.timeout(10):
                while not until():
                    await asyncio.sleep(0.001)
            if error is not None:
                raise error

        c.loop = loop
        c.steps.append(step)
        await step.start(c)
        producer = c.connection.Producer()
        for body in bodies:
            await producer.publish(body, routing_key=step.queue.name, serializer="json")
        await Evloop(c).start(c)

    @pytest.mark.parametrize("error", [ValueError("cannot handle this"), ConnectionResetError("no route")], ids=repr)
    async def test_a_step_reads_on_after_its_callback_raised(self, c, error, caplog, monkeypatch):
        monkeypatch.setattr(loops, "_CHANNEL_RETRY_INTERVAL", 0.01)
        step = self.Step(c, AsyncMock(side_effect=[error, None]))

        await self.run(c, step, ["bad", "good"], until=lambda: len(step.received) == 2)

        assert step.received == ["bad", "good"]
        (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert record.exc_info[1] is error

    async def test_no_reader_outlives_a_lost_broker(self, c):
        step = self.Step(c, AsyncMock(side_effect=asyncio.Event().wait))
        before = asyncio.all_tasks()

        with pytest.raises(ConnectionResetError):
            await self.run(c, step, ["in hand"], until=lambda: step.received, error=ConnectionResetError())

        assert asyncio.all_tasks() == before

    async def test_a_callback_that_swallows_the_cancel_does_not_hold_up_the_stop(self, c):
        async def wait_and_swallow_the_cancel(body):
            with suppress(asyncio.CancelledError):
                await asyncio.Event().wait()

        step = self.Step(c, wait_and_swallow_the_cancel)

        async with asyncio.timeout(1):
            await self.run(c, step, ["in hand"], until=lambda: step.received)

    async def test_an_exit_out_of_a_step_callback_stops_the_worker(self, c, monkeypatch):
        monkeypatch.setattr(worker_state, "should_stop", None)
        step = self.Step(c, AsyncMock(side_effect=WorkerShutdown(3)))

        await self.run(c, step, ["exit"], until=worker_state.shutdown_requested)

        assert worker_state.should_stop == 3

    @pytest.mark.parametrize("argument", ["callbacks", "on_message"])
    async def test_a_plain_callback_of_a_step_can_acknowledge(self, c, argument, caplog):
        messages = []

        def handle(*args):
            messages.append(args[-1])
            args[-1].ack()

        step = self.Step(c)
        step.get_consumers = lambda channel: [
            KombuConsumer(channel, [step.queue], **{argument: [handle] if argument == "callbacks" else handle})
        ]

        await self.run(c, step, ["a", "b"], until=lambda: len(messages) == 2 and messages[-1].acknowledged)

        assert [message.acknowledged for message in messages] == [True, True]
        assert not caplog.records


def _amqp_connection():
    connection = ContextMock(name="Connection")
    connection.return_value = ContextMock(name="connection")
    connection.return_value.driver_type = "amqp"
    return connection


@pytest.mark.parametrize(
    ("url", "with_gossip"),
    [
        *((f"{scheme}://", True) for scheme in ("amqp", "amqps", "redis", "rediss", "valkey", "valkeys")),
        *((f"{scheme}://", False) for scheme in ("postgres", "postgresql", "postgresql+psycopg")),
    ],
)
def test_mingle_and_gossip_run_on_every_url_of_their_brokers(url, with_gossip):
    c = Mock(hostname="worker@example.com")
    c.app.connection_for_read.return_value = KombuConnection(url)

    assert Mingle(c).enabled
    assert Gossip(c).enabled is with_gossip


class test_Gossip:
    def test_init(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        assert g.enabled
        assert c.gossip is g

    def test_callbacks(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        on_node_join = Mock(name="on_node_join")
        on_node_join2 = Mock(name="on_node_join2")
        on_node_leave = Mock(name="on_node_leave")
        on_node_lost = Mock(name="on.node_lost")
        g.on.node_join.add(on_node_join)
        g.on.node_join.add(on_node_join2)
        g.on.node_leave.add(on_node_leave)
        g.on.node_lost.add(on_node_lost)

        worker = Mock(name="worker")
        g.on_node_join(worker)
        on_node_join.assert_called_with(worker)
        on_node_join2.assert_called_with(worker)
        g.on_node_leave(worker)
        on_node_leave.assert_called_with(worker)
        g.on_node_lost(worker)
        on_node_lost.assert_called_with(worker)

    async def _start_gossip(self, g, c):
        """Start gossip with ConsumerStep.start patched out."""
        with patch.object(bootsteps.ConsumerStep, "start", new_callable=AsyncMock):
            await g.start(c)

    async def test_election(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        await self._start_gossip(g, c)
        g.election("id", "topic", "action")
        assert g.consensus_replies["id"] == []
        g.dispatcher.send.assert_called_with(
            "worker-elect",
            id="id",
            topic="topic",
            cver=1,
            action="action",
        )

    async def test_call_task(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        await self._start_gossip(g, c)
        signature = g.app.signature = Mock(name="app.signature")
        aapply_async = signature.return_value.aapply_async = AsyncMock()
        task = Mock()
        g.call_task(task)
        await asyncio.gather(*background._running)
        signature.assert_called_with(task)
        aapply_async.assert_awaited_once_with()

        aapply_async.side_effect = MemoryError()
        with patch("celery.worker.consumer.gossip.logger") as logger:
            g.call_task(task)
            await asyncio.gather(*background._running)
            logger.exception.assert_called()

    def Event(self, id="id", clock=312, hostname="foo@example.com", pid=4312, topic="topic", action="action", cver=1):
        return {
            "id": id,
            "clock": clock,
            "hostname": hostname,
            "pid": pid,
            "topic": topic,
            "action": action,
            "cver": cver,
        }

    async def test_on_elect(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        await self._start_gossip(g, c)

        event = self.Event("id1")
        g.on_elect(event)
        in_heap = g.consensus_requests["id1"]
        assert in_heap
        g.dispatcher.send.assert_called_with("worker-elect-ack", id="id1")

        event.pop("clock")
        with patch("celery.worker.consumer.gossip.logger") as logger:
            g.on_elect(event)
            logger.exception.assert_called()

    def Consumer(self, hostname="foo@x.com", pid=4312):
        c = Mock()
        c.app.connection = _amqp_connection()
        c.hostname = hostname
        c.pid = pid
        c.app.events.Receiver.return_value = Mock(accept=[])
        return c

    async def setup_election(self, g, c):
        await self._start_gossip(g, c)
        g.clock = self.app.clock
        assert "idx" not in g.consensus_replies
        assert g.on_elect_ack({"id": "idx"}) is None

        g.state.alive_workers.return_value = [
            "foo@x.com",
            "bar@x.com",
            "baz@x.com",
        ]
        g.consensus_replies["id1"] = []
        g.consensus_requests["id1"] = []
        e1 = self.Event("id1", 1, "foo@x.com")
        e2 = self.Event("id1", 2, "bar@x.com")
        e3 = self.Event("id1", 3, "baz@x.com")
        g.on_elect(e1)
        g.on_elect(e2)
        g.on_elect(e3)
        assert len(g.consensus_requests["id1"]) == 3

        with patch("celery.worker.consumer.gossip.info"):
            g.on_elect_ack(e1)
            assert len(g.consensus_replies["id1"]) == 1
            g.on_elect_ack(e2)
            assert len(g.consensus_replies["id1"]) == 2
            g.on_elect_ack(e3)
            with pytest.raises(KeyError):
                g.consensus_replies["id1"]

    async def test_on_elect_ack_win(self):
        c = self.Consumer(hostname="foo@x.com")  # I will win
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        handler = g.election_handlers["topic"] = Mock()
        await self.setup_election(g, c)
        handler.assert_called_with("action")

    async def test_on_elect_ack_lose(self):
        c = self.Consumer(hostname="bar@x.com")  # I will lose
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        handler = g.election_handlers["topic"] = Mock()
        await self.setup_election(g, c)
        handler.assert_not_called()

    async def test_on_elect_ack_win_but_no_action(self):
        c = self.Consumer(hostname="foo@x.com")  # I will win
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        g.election_handlers = {}
        with patch("celery.worker.consumer.gossip.logger") as logger:
            await self.setup_election(g, c)
            logger.exception.assert_called()

    def test_on_node_join(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        with patch("celery.worker.consumer.gossip.debug") as debug:
            g.on_node_join(c)
            debug.assert_called_with("%s joined the party", "foo@x.com")

    def test_on_node_leave(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        with patch("celery.worker.consumer.gossip.debug") as debug:
            g.on_node_leave(c)
            debug.assert_called_with("%s left", "foo@x.com")

    def test_on_node_lost(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        with patch("celery.worker.consumer.gossip.info") as info:
            g.on_node_lost(c)
            info.assert_called_with("missed heartbeat from %s", "foo@x.com")

    def test_register_timer(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        g.register_timer()
        c.timer.call_repeatedly.assert_called_with(g.interval, g.periodic)
        tref = g._tref
        g.register_timer()
        tref.cancel.assert_called_with()

    def test_periodic(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        g.on_node_lost = Mock()
        state = g.state = Mock()
        worker = Mock()
        state.workers = {"foo": worker}
        worker.alive = True
        worker.hostname = "foo"
        g.periodic()

        worker.alive = False
        g.periodic()
        g.on_node_lost.assert_called_with(worker)
        with pytest.raises(KeyError):
            state.workers["foo"]

    def test_on_message__task(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        assert g.enabled
        message = Mock(name="message")
        message.delivery_info = {"routing_key": "task.failed"}
        g.on_message(Mock(name="prepare"), message)

    def test_on_message(self):
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        g = Gossip(c)
        assert g.enabled
        prepare = Mock()
        prepare.return_value = "worker-online", {}
        c.app.events.State.assert_called_with(
            on_node_join=g.on_node_join,
            on_node_leave=g.on_node_leave,
            max_tasks_in_memory=1,
        )
        g.update_state = Mock()
        worker = Mock()
        g.on_node_join = Mock()
        g.on_node_leave = Mock()
        g.update_state.return_value = worker, 1
        message = Mock()
        message.delivery_info = {"routing_key": "worker-online"}
        message.headers = {"hostname": "other"}

        handler = g.event_handlers["worker-online"] = Mock()
        g.on_message(prepare, message)
        handler.assert_called_with(message.payload)
        g.event_handlers = {}

        g.on_message(prepare, message)

        message.delivery_info = {"routing_key": "worker-offline"}
        prepare.return_value = "worker-offline", {}
        g.on_message(prepare, message)

        message.delivery_info = {"routing_key": "worker-baz"}
        prepare.return_value = "worker-baz", {}
        g.update_state.return_value = worker, 0
        g.on_message(prepare, message)

        message.headers = {"hostname": g.hostname}
        g.on_message(prepare, message)
        g.clock.forward.assert_called_with()

    @pytest.fixture
    def deliver_from_fanout(self):
        c = self.Consumer(hostname="me@x.com")
        c.app.connection_for_read = _amqp_connection()
        c.app.events.State = self.app.events.State
        g = Gossip(c)
        g.dispatcher = Mock(name="dispatcher")
        g.event_handlers = {"worker.elect": Mock(), "worker.elect.ack": Mock()}
        receiver = self.app.events.Receiver(Mock(name="channel"))

        def deliver(payload):
            message = Message(
                body=json.dumps(payload),
                content_type="application/json",
                content_encoding="utf-8",
                delivery_info={"exchange": "", "routing_key": "celeryev.0a1b"},
                headers={"hostname": "other@x.com"},
                accept={"json"},
            )
            g.on_message(receiver.event_from_message, message)
            return g

        return deliver

    @pytest.mark.parametrize("type_", ["worker-elect", "worker-elect-ack"])
    def test_an_election_event_from_a_fanout_exchange_reaches_its_handler(self, deliver_from_fanout, type_):
        event = {"type": type_, "id": "id1", "hostname": "other@x.com"}

        g = deliver_from_fanout(event)

        g.event_handlers[type_.replace("-", ".")].assert_called_once_with(event)

    async def test_the_clock_of_a_worker_in_another_time_zone_is_not_taken_for_wrong(self):
        c = self.Consumer(hostname="me@x.com")
        c.app.connection_for_read = _amqp_connection()
        c.app.events = self.app.events
        g = Gossip(c)
        [consumer] = g.get_consumers(Mock(name="channel"))
        sent_at = time()
        message = Message(
            body=json.dumps(
                {
                    "type": "worker-heartbeat",
                    "hostname": "other@x.com",
                    "timestamp": sent_at,
                    "utcoffset": utcoffset() + 9,
                }
            ),
            content_type="application/json",
            content_encoding="utf-8",
            delivery_info={"exchange": "celeryev", "routing_key": "worker.heartbeat"},
            headers={"hostname": "other@x.com"},
            accept={"json"},
        )

        await consumer._on_message(None, message)

        assert g.state.workers["other@x.com"].timestamp == sent_at

    async def test_with_a_fanout_exchange_gossip_gets_the_worker_events_and_a_monitor_each_event_once(
        self, monkeypatch
    ):
        monkeypatch.setattr("kombu.transport.memory.Transport.driver_type", "redis")
        self.app.conf.event_exchange = f"events-{uuid4()}"
        gossiped, monitored = [], []
        c = self.Consumer()
        c.app.connection_for_read = _amqp_connection()
        c.app.events.Receiver = self.app.events.Receiver
        g = Gossip(c)
        g.on_message = lambda prepare, message: gossiped.append(message.payload["type"])
        async with KombuConnection("memory://") as connection:
            channel = await connection.default_channel()
            monitor = self.app.events.Receiver(channel, {"*": lambda event: monitored.append(event["type"])})
            for consumer in g.get_consumers(channel) + monitor.get_consumers(partial(KombuConsumer, channel), channel):
                await consumer.consume()
            dispatcher = self.app.events.Dispatcher(connection)
            for type_ in ("worker-heartbeat", "task-sent"):
                await dispatcher.send(type_)
            with suppress(TimeoutError):
                while True:
                    await connection.drain_events(timeout=0.01)

        assert gossiped == ["worker-heartbeat"]
        assert monitored == ["worker-heartbeat", "task-sent"]


class test_Connection:
    def _step_and_consumer(self, info):
        c = Mock(name="consumer")
        # Connection.__init__ resets c.connection to None, so the connection
        # has to be attached after the step is built.
        step = Connection(c)
        c.connection = Mock(name="conn")
        c.connection.info.return_value = info
        return step, c

    def test_info_censors_password_and_alternates(self):
        # `alternates` are whole failover URLs, so popping the top-level
        # password left the same credential readable in userinfo form. It ends
        # up in `inspect stats`, which is routinely pasted into bug reports
        # (upstream 56d80409a).
        step, c = self._step_and_consumer(
            {
                "transport": "amqp",
                "password": "supersecret",
                "alternates": [
                    "amqp://user:secret1@host-1:5672//",
                    "amqp://user:secret2@host-2:5672//",
                ],
            },
        )

        broker = step.info(c)["broker"]

        assert "password" not in broker
        assert "secret1" not in broker["alternates"][0]
        assert "secret2" not in broker["alternates"][1]
        assert "**" in broker["alternates"][0]
        assert "**" in broker["alternates"][1]

    def test_info_censors_alternates_string(self):
        step, c = self._step_and_consumer({"alternates": "amqp://user:secret@host:5672//"})

        broker = step.info(c)["broker"]

        assert "secret" not in broker["alternates"]
        assert "**" in broker["alternates"]

    @pytest.mark.parametrize(
        "alternates",
        [None, [], ["amqp://host:5672//"], [None], 42],
        ids=["absent", "empty", "no-credentials", "non-string-entry", "not-a-sequence"],
    )
    def test_info_leaves_everything_else_alone(self, alternates):
        step, c = self._step_and_consumer({"transport": "amqp", "alternates": alternates})

        broker = step.info(c)["broker"]

        assert broker["alternates"] == alternates

    def test_info_without_a_connection(self):
        c = Mock(name="consumer")
        c.connection = None

        assert Connection(c).info(c) == {"broker": "N/A"}

    async def test_shutdown_releases_the_connection(self):
        step, c = self._step_and_consumer({})
        c.connection.close = AsyncMock()
        connection = c.connection

        await step.shutdown(c)

        connection.close.assert_awaited_once_with()
        assert c.connection is None

    async def test_shutdown_lets_go_of_a_connection_that_will_not_close(self):
        step, c = self._step_and_consumer({})
        c.connection_errors = (socket.error, OSError)
        c.channel_errors = (ChannelError,)
        c.connection.close = AsyncMock(side_effect=ConnectionResetError("broker went away"))

        await step.shutdown(c)

        assert c.connection is None

    async def test_shutdown_does_not_hide_an_unexpected_error(self):
        step, c = self._step_and_consumer({})
        c.connection_errors = (socket.error, OSError)
        c.channel_errors = (ChannelError,)
        c.connection.close = AsyncMock(side_effect=ValueError("bug"))

        with pytest.raises(ValueError):
            await step.shutdown(c)


class test_Consumer_TaskQueues(ConsumerTestCase):
    def setup_method(self):
        self.first = f"first-{uuid4().hex}"
        self.extra = f"extra-{uuid4().hex}"

    async def consumer_on(self, conn, received):
        """A consumer already consuming from one queue."""
        c = self.get_consumer()
        c.task_consumer = conn.Consumer(
            [Queue(self.first)],
            callbacks=[lambda body, message: received.append(body)],
        )
        await c.task_consumer.consume()
        return c

    async def test_add_task_queue_starts_delivering_from_the_new_queue(self):
        received = []
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, received)

            await c.add_task_queue(self.extra)

            assert c.task_consumer.consuming_from(self.extra)
            async with conn.Producer() as producer:
                await producer.publish({"to": "first"}, routing_key=self.first)
                await producer.publish({"to": "extra"}, routing_key=self.extra)
            for _ in range(4):
                try:
                    await conn.drain_events(timeout=0.2)
                except TimeoutError:
                    break

        assert received == [{"to": "first"}, {"to": "extra"}]

    async def test_add_task_queue_reselects_a_known_queue_that_was_cancelled(self):
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, [])
            known = c.app.conf.task_default_queue
            assert known in c.app.amqp.queues.consume_from

            await c.cancel_task_queue(known)
            assert known not in c.app.amqp.queues.consume_from

            await c.add_task_queue(known)

            assert known in c.app.amqp.queues.consume_from

    async def test_a_broadcast_queue_is_cancelled_and_added_again_by_its_alias(self):
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, [])
            queue = Broadcast(self.extra)
            c.app.amqp.queues = c.app.amqp.Queues([queue])

            await c.add_task_queue(self.extra)
            assert c.task_consumer.consuming_from(queue)
            await c.cancel_task_queue(self.extra)
            assert not c.task_consumer.consuming_from(queue)
            await c.add_task_queue(self.extra)

            assert c.task_consumer.consuming_from(queue)
            assert list(c.app.amqp.queues.consume_from) == list(c.app.amqp.queues) == [queue.name]

    @pytest.mark.parametrize(
        ("arguments", "queue_arguments", "exchange_type"),
        [
            ({}, {"x-queue-type": "quorum"}, "topic"),
            ({"exchange": "other", "routing_key": "key"}, {"x-queue-type": "quorum"}, "direct"),
            ({"durable": False}, {}, "direct"),
        ],
        ids=["a name", "exchange and routing key", "options"],
    )
    async def test_add_task_queue_creates_a_queue_as_the_clients_do(self, arguments, queue_arguments, exchange_type):
        self.app.conf.update(task_create_missing_queue_type="quorum", task_create_missing_queue_exchange_type="topic")
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, [])

            await c.add_task_queue(self.extra, exchange_type="direct", **arguments)

            queue = c.app.amqp.queues[self.extra]
            assert queue.queue_arguments == queue_arguments
            assert queue.exchange.type == exchange_type

    async def test_a_worker_that_drains_takes_no_new_queue(self, monkeypatch):
        monkeypatch.setattr(worker_state, "is_draining", True)
        received = []
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, received)
            await c.task_consumer.cancel()

            await c.add_task_queue(self.extra)
            async with conn.Producer() as producer:
                await producer.publish({"to": "first"}, routing_key=self.first)
            with pytest.raises(TimeoutError):
                await conn.drain_events(timeout=0.2)

        assert received == []

    async def test_a_queue_the_broker_refuses_costs_no_channel_with_tasks_and_is_forgotten(self):
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, [])
            c.connection.transport.driver_type = "amqp"
            c.connection.channel = AsyncMock()
            channel = c.connection.channel.return_value.__aenter__.return_value
            channel.declare_queue.side_effect = ChannelError("PRECONDITION_FAILED")
            c.task_consumer._channel.declare_queue = AsyncMock()

            with pytest.raises(ChannelError):
                await c.add_task_queue(self.extra)

            c.task_consumer._channel.declare_queue.assert_not_awaited()
            assert not c.task_consumer.consuming_from(self.extra)
            assert self.extra not in c.app.amqp.queues
            assert self.extra not in c.app.amqp.queues.consume_from

    @pytest.mark.parametrize("refused", [None, ChannelError("no permission")])
    async def test_a_quorum_queue_added_later_gets_delayed_tasks_too(self, refused):
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, [])
            c.connection.transport.driver_type = "amqp"
            c.connection.channel = AsyncMock()
            channel = c.connection.channel.return_value.__aenter__.return_value
            c.connection.refused_errors = channel._transport.refused_errors = (ChannelError,)
            channel.exchange_bind.side_effect = refused

            await c.add_task_queue(
                self.extra,
                exchange_type="topic",
                routing_key=self.extra,
                queue_arguments={"x-queue-type": "quorum"},
            )
            assert c.task_consumer.consuming_from(self.extra)

        assert {call.args[:2] for call in channel.exchange_bind.await_args_list} == {
            (self.extra, "celery_delayed_delivery")
        }

    async def test_cancel_task_queue_stops_consuming_from_it(self):
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, [])
            await c.add_task_queue(self.extra)

            await c.cancel_task_queue(self.extra)

            assert not c.task_consumer.consuming_from(self.extra)
            assert self.extra not in c.app.amqp.queues.consume_from

    async def test_cancel_task_queue_by_alias_stops_consuming_from_the_queue(self):
        async with KombuConnection("memory://") as conn:
            c = await self.consumer_on(conn, [])
            c.app.amqp.queues.add(Queue(self.extra, alias="short"))
            await c.add_task_queue(self.extra)

            await c.cancel_task_queue("short")

            assert not c.task_consumer.consuming_from(self.extra)
            assert self.extra not in c.app.amqp.queues.consume_from


class FakeMessage:
    """Stand-in for a kombu message the consumer cannot turn into a task."""

    def __init__(self, headers=None, body=b"{}"):
        self.headers = headers
        self.body = body
        self.content_type = "application/json"
        self.content_encoding = "utf-8"
        self.delivery_info = {"exchange": "", "routing_key": "celery"}
        self.properties = {}
        self.acked = 0
        self.rejected = 0

    def decode(self):
        return json.loads(self.body)

    async def ack(self):
        self.acked += 1

    async def reject_log_error(self, logger, errors, requeue=False):
        self.rejected += 1


class test_Consumer_undeliverable_messages(ConsumerTestCase):
    """A message the consumer refuses has to be handed back to the broker.

    The reject and the ack are coroutines started from synchronous callbacks,
    and the loop keeps only a weak reference to what it is running, so one
    that nothing holds on to can be collected before the broker hears of it.
    """

    async def settle(self):
        await asyncio.gather(*tuple(background._running))

    async def test_rejects_a_message_in_an_unknown_format(self):
        message = FakeMessage()

        self.get_consumer().on_unknown_message({}, message)
        await self.settle()

        assert message.rejected == 1

    async def test_rejects_a_task_this_worker_does_not_have(self):
        c = self.get_consumer()
        message = FakeMessage(headers={"id": "abc", "task": "tests.nonexistent"})

        with patch.object(type(c.app), "backend", Mock(name="backend")) as backend:
            c.on_unknown_task(None, message, KeyError("tests.nonexistent"))
            await self.settle()

            backend.mark_as_failure.assert_called_once()
        assert message.rejected == 1

    async def test_an_unknown_task_fails_the_rest_of_its_chain_and_calls_its_errbacks(self):
        c = self.get_consumer()
        failed = []

        @self.app.task(shared=False)
        def on_error(request, exc, traceback):
            failed.append((request.id, type(exc).__name__))

        next_step = self.app.signature("tests.next_step", options={"task_id": "next-step"})
        embed = {"chain": [next_step], "errbacks": [on_error.s()], "chord": None, "callbacks": None}
        message = FakeMessage(
            headers={"id": "unknown", "task": "tests.nonexistent"},
            body=json.dumps([[], {}, embed]),
        )

        c.create_task_handler()(message)
        await self.settle()

        assert self.app.AsyncResult("unknown").state == "FAILURE"
        assert self.app.AsyncResult("next-step").state == "FAILURE"
        assert failed == [("unknown", "NotRegistered")]
        assert message.rejected == 1

    async def test_an_unknown_task_the_backend_cannot_fail_is_still_rejected(self):
        c = self.get_consumer()
        message = FakeMessage(headers={"id": "abc", "task": "tests.nonexistent"})

        with patch.object(type(c.app), "backend", Mock(name="backend")) as backend:
            backend.mark_as_failure.side_effect = ConnectionError("backend down")
            c.create_task_handler()(message)
            await self.settle()

        assert message.rejected == 1

    async def test_an_unknown_task_does_not_hold_the_loop_while_its_failure_is_stored(self):
        c = self.get_consumer()
        message = FakeMessage(headers={"id": "abc", "task": "tests.nonexistent"})
        release, released = threading.Event(), []

        with patch.object(type(c.app), "backend", Mock(name="backend")) as backend:
            backend.mark_as_failure.side_effect = lambda *args, **kwargs: released.append(release.wait(2))
            c.create_task_handler()(message)
            release.set()
            await self.settle()

        assert released == [True]
        assert message.rejected == 1

    async def test_rejects_a_task_with_invalid_arguments(self):
        message = FakeMessage()

        self.get_consumer().on_invalid_task({}, message, ValueError("bad args"))
        await self.settle()

        assert message.rejected == 1

    async def test_acks_a_message_it_cannot_decode(self):
        message = FakeMessage()

        self.get_consumer().on_decode_error(message, ValueError("not json"))
        await self.settle()

        assert message.acked == 1

    @pytest.mark.parametrize(
        ("task", "error", "state"),
        [
            pytest.param("tests.known", ContentDisallowed("pickle"), "PENDING", id="content-type-not-accepted"),
            pytest.param("tests.known", SerializerNotInstalled("yaml"), "PENDING", id="serializer-not-installed"),
            pytest.param("tests.nonexistent", DecodeError("not json"), "FAILURE", id="unknown-task"),
        ],
    )
    async def test_rejects_an_undecodable_message_it_would_not_run_anyway(self, task, error, state):
        c = self.get_consumer()
        c.strategies["tests.known"] = Mock()
        message = FakeMessage(headers={"id": "abc", "task": task}, body=b"{{")

        c.on_decode_error(message, error)
        await self.settle()

        assert (message.acked, message.rejected) == (0, 1)
        assert self.app.AsyncResult("abc").state == state


class test_Consumer_malformed_task_messages(ConsumerTestCase):
    def setup_method(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        self.add = add

    @pytest.fixture
    def rejected(self):
        received = []

        def on_rejected(message=None, **kwargs):
            received.append(message)

        signals.task_rejected.connect(on_rejected)
        yield received
        signals.task_rejected.disconnect(on_rejected)

    def get_consumer(self):
        c = super().get_consumer()
        c.event_dispatcher = Mock()
        c.controller.state.revoked = set()
        c.strategies = {self.add.name: self.add.start_strategy(self.app, c, task_reserved=Mock())}
        return c

    def get_message(self, body='[[2, 2], {}, {"chain": null}]', without=(), **headers):
        headers = {"task": self.add.name, "id": "abc", **headers}
        return Message(
            body=body,
            headers={key: value for key, value in headers.items() if key not in without},
            content_type="application/json",
            content_encoding="utf-8",
            delivery_tag="tag",
            channel=Mock(basic_reject=AsyncMock()),
        )

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param({"without": ["id"]}, id="no-id"),
            pytest.param({"task": ["add"]}, id="name-is-a-list"),
            pytest.param({"timelimit": 5}, id="timelimit-is-a-number"),
            pytest.param({"body": "[[2, 2], {}]"}, id="body-is-too-short"),
            pytest.param({"without": ["task", "id"], "body": '{"task": ["add"], "id": "abc"}'}, id="protocol-1"),
        ],
    )
    async def test_a_malformed_message_is_rejected_and_the_next_task_runs(self, fields, rejected):
        c = self.get_consumer()
        on_task_received = c.create_task_handler()
        malformed = self.get_message(**fields)

        on_task_received(malformed)
        on_task_received(self.get_message(id="good"))
        await asyncio.gather(*tuple(background._running))

        malformed.channel.basic_reject.assert_awaited_once_with("tag", requeue=False)
        assert rejected == [malformed]
        assert [args[0].id for args, _ in c.on_task_request.call_args_list] == ["good"]

    async def test_an_error_of_the_tasks_own_request_class_leaves_the_message_unacknowledged(self, rejected):
        class DatabaseRequest(Request):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                raise ValueError("database down")

        self.add.Request = DatabaseRequest
        message = self.get_message()

        with pytest.raises(ValueError, match="database down"):
            self.get_consumer().create_task_handler()(message)
        await asyncio.gather(*tuple(background._running))

        assert not message.acknowledged
        assert rejected == []
