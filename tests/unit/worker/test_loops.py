import asyncio
import time
from collections import deque

import pytest
from kombu.common import QoS

from celery.bootsteps import CLOSE, RUN
from celery.platforms import EX_OK
from celery.utils.scheduling import Timer
from celery.worker import loops, state
from celery.worker.loops import _check_restart_conditions, _enter_draining, asynloop


class BlueprintState:
    """Stand-in for the consumer blueprint: the loop only reads ``state``."""

    def __init__(self, initial=RUN):
        self.state = initial


class ScriptedConnection:
    """Plays a scripted sequence of ``drain_events()`` outcomes.

    An entry is raised when it is an exception and called otherwise, one entry
    per pass through the loop body. The script running out ends the loop.
    """

    def __init__(self, blueprint, *script):
        self.blueprint = blueprint
        self.script = deque(script)
        self.drained = 0

    async def drain_events(self, timeout=None):
        if timeout == 0:
            raise TimeoutError
        if not self.script:
            self.blueprint.state = CLOSE
            raise TimeoutError
        self.drained += 1
        step = self.script.popleft()
        if isinstance(step, BaseException):
            raise step
        step()


class BacklogConnection:
    """Always has another message ready, and takes ``seconds`` to hand each one over.

    Each blocking drain starts a pass, and ``polls`` counts the non-blocking
    drains within it. The blocking drain after ``passes`` of them ends the loop.
    """

    def __init__(self, blueprint, seconds=0.0, passes=1):
        self.blueprint = blueprint
        self.seconds = seconds
        self.passes = passes
        self.polls = []

    async def drain_events(self, timeout=None):
        if timeout != 0:
            if len(self.polls) == self.passes:
                self.blueprint.state = CLOSE
                raise TimeoutError
            self.polls.append(0)
        else:
            self.polls[-1] += 1
        if self.seconds:
            await asyncio.sleep(self.seconds)


class FakeTaskConsumer:
    """Stand-in for the kombu task consumer the loop drives."""

    def __init__(self):
        self.callback = None
        self.consuming = False
        self.cancelled = False

    def register_callback(self, fun):
        self.callback = fun

    async def consume(self):
        self.consuming = True

    async def cancel(self):
        self.cancelled = True


class FakeConsumer:
    """Stand-in for :class:`celery.worker.consumer.Consumer`."""

    def __init__(self, app, timer=None, pool=None):
        self.app = app
        self.timer = timer if timer is not None else Timer(max_interval=0.01)
        self.pool = pool
        self.ready = False
        self.received = []

    def create_task_handler(self):
        return self.received.append

    def on_ready(self):
        self.ready = True


class FakeRequest:
    """Stand-in for :class:`celery.worker.request.Request`."""

    def __init__(self, id):
        self.id = id
        self.name = "tests.add"
        self.rejected = None

    def reject(self, requeue=False):
        self.rejected = requeue


class FakePool:
    def __init__(self, stuck_thread_count=0, sync_threads_all_stuck=False):
        self._stuck_thread_count = stuck_thread_count
        self.sync_threads_all_stuck = sync_threads_all_stuck


class LoopCase:
    def make_loop(self, *script, qos=None, timer=None, pool=None, blueprint=None):
        blueprint = blueprint if blueprint is not None else BlueprintState()
        obj = FakeConsumer(self.app, timer=timer, pool=pool)
        connection = ScriptedConnection(blueprint, *script)
        task_consumer = FakeTaskConsumer()
        coro = asynloop(obj, connection, task_consumer, blueprint, qos)
        return coro, obj, connection, task_consumer, blueprint


class test_asynloop_startup(LoopCase):
    async def test_registers_the_handler_and_announces_readiness(self):
        coro, obj, connection, task_consumer, blueprint = self.make_loop()

        await coro

        assert task_consumer.consuming
        assert obj.ready
        assert task_consumer.callback is not None

        message = object()
        task_consumer.callback(None, message)
        assert obj.received == [message]


class test_asynloop_connection_errors(LoopCase):
    async def test_broker_oserror_propagates_while_the_blueprint_runs(self):
        blueprint = BlueprintState()
        coro, _, connection, _, _ = self.make_loop(
            ConnectionResetError("broker went away"),
            blueprint=blueprint,
        )

        with pytest.raises(ConnectionResetError):
            await coro

        assert blueprint.state == RUN
        assert connection.drained == 1

    async def test_broker_oserror_ends_the_loop_once_the_blueprint_stopped(self):
        blueprint = BlueprintState()

        def close_then_fail():
            blueprint.state = CLOSE
            raise ConnectionResetError("broker went away during shutdown")

        coro, _, _, _, _ = self.make_loop(close_then_fail, blueprint=blueprint)

        await coro

        assert blueprint.state == CLOSE

    async def test_a_drain_timeout_is_not_an_error(self):
        coro, _, connection, _, _ = self.make_loop(TimeoutError(), TimeoutError())

        await coro

        assert connection.drained == 2


class test_asynloop_qos(LoopCase):
    async def test_pushes_the_prefetch_count_back_down_after_an_eta_task(self):
        applied = []
        pushed = []

        async def basic_qos(prefetch_count=None):
            pushed.append(prefetch_count)

        qos = QoS(basic_qos, 2)
        await qos.update()
        assert pushed == [2]

        timer = Timer(max_interval=0.01)

        def apply_eta_task():
            applied.append("eta")
            qos.decrement_eventually()

        qos.increment_eventually()
        timer.call_at(time.time() - 1, apply_eta_task)

        coro, _, _, _, _ = self.make_loop(lambda: None, qos=qos, timer=timer)
        await coro

        assert applied == ["eta"]
        assert pushed == [2, 3, 2]
        assert qos.value == 2

    async def test_leaves_the_channel_alone_while_the_count_is_unchanged(self):
        pushed = []

        async def basic_qos(prefetch_count=None):
            pushed.append(prefetch_count)

        qos = QoS(basic_qos, 4)
        await qos.update()

        coro, _, _, _, _ = self.make_loop(lambda: None, lambda: None, qos=qos)
        await coro

        assert pushed == [4]

    async def test_runs_without_a_qos(self):
        coro, _, connection, _, _ = self.make_loop(lambda: None, qos=None)

        await coro

        assert connection.drained == 1


class test_asynloop_backlog(LoopCase):
    async def test_a_due_timer_is_not_held_back_by_a_deep_backlog(self):
        blueprint = BlueprintState()
        connection = BacklogConnection(blueprint, seconds=0.001, passes=1000)
        timer = Timer(max_interval=1.0)
        fired_after = []

        def tick():
            fired_after.append(sum(connection.polls))
            blueprint.state = CLOSE

        timer.call_after(0.05, tick)

        await asynloop(FakeConsumer(self.app, timer=timer), connection, FakeTaskConsumer(), blueprint)

        assert fired_after
        assert fired_after[0] < loops._MAX_DRAIN_BATCH // 2

    async def test_the_inner_drain_still_takes_a_full_batch_while_time_remains(self):
        blueprint = BlueprintState()
        connection = BacklogConnection(blueprint)
        obj = FakeConsumer(self.app, timer=Timer(max_interval=1.0))

        await asynloop(obj, connection, FakeTaskConsumer(), blueprint)

        assert connection.polls == [loops._MAX_DRAIN_BATCH]


class test_enter_draining:
    async def test_stops_consuming_and_keeps_the_tasks_in_hand(self):
        queued = FakeRequest("queued")
        running = FakeRequest("running")
        for req in (queued, running):
            state.task_reserved(req)
        state.task_accepted(running)
        task_consumer = FakeTaskConsumer()

        await _enter_draining(None, task_consumer, "max tasks per child (1) reached")

        assert task_consumer.cancelled
        assert queued.rejected is None
        assert running.rejected is None
        assert set(state.reserved_requests) == {queued, running}
        assert state.is_draining


class test_check_restart_conditions(LoopCase):
    def make_obj(self, **conf):
        self.app.conf.update(conf)
        return FakeConsumer(self.app)

    def test_no_reason_below_the_limits(self):
        obj = self.make_obj(worker_max_tasks_per_child=10, worker_max_memory_per_child=None)
        state.all_total_count[0] = 9

        assert _check_restart_conditions(obj, FakePool()) is None

    def test_max_tasks_per_child_reached(self):
        obj = self.make_obj(worker_max_tasks_per_child=10)
        state.all_total_count[0] = 10

        assert _check_restart_conditions(obj, FakePool()) == "max tasks per child (10) reached"

    async def test_no_limit_restarts_the_program_a_worker_is_embedded_in(self):
        obj = self.make_obj(worker_max_tasks_per_child=10)
        state.all_total_count[0] = 10

        assert await asyncio.to_thread(_check_restart_conditions, obj, FakePool(stuck_thread_count=1)) is None

    def test_max_memory_per_child_exceeded(self, monkeypatch):
        monkeypatch.setattr(loops, "_get_rss_kib", lambda: 2048)
        obj = self.make_obj(worker_max_tasks_per_child=None, worker_max_memory_per_child=1024)
        state.all_total_count[0] = 1

        assert _check_restart_conditions(obj, FakePool()) == "memory limit exceeded (RSS 2048 KiB > 1024 KiB)"

    def test_a_memory_limit_below_the_size_of_an_idle_worker_restarts_nothing(self, monkeypatch):
        monkeypatch.setattr(loops, "_get_rss_kib", lambda: 2048)
        obj = self.make_obj(worker_max_tasks_per_child=None, worker_max_memory_per_child=1024)

        assert _check_restart_conditions(obj, FakePool()) is None

    def test_memory_is_only_sampled_every_few_seconds(self, monkeypatch):
        samples = []
        monkeypatch.setattr(loops, "_get_rss_kib", lambda: samples.append(1) or 2048)
        obj = self.make_obj(worker_max_tasks_per_child=None, worker_max_memory_per_child=1024)
        state.all_total_count[0] = 1

        assert _check_restart_conditions(obj, FakePool())
        assert _check_restart_conditions(obj, FakePool()) is None
        assert len(samples) == 1

    def test_stuck_threads(self):
        obj = self.make_obj(worker_max_tasks_per_child=None, worker_max_memory_per_child=None)

        reason = _check_restart_conditions(obj, FakePool(stuck_thread_count=1))

        assert reason == "stuck thread(s) detected after hard timeout"

    def test_a_drain_waits_for_a_task_the_pool_would_not_release(self, monkeypatch):
        restarts = []
        monkeypatch.setattr(loops, "_trigger_restart", restarts.append)
        obj = self.make_obj()
        state.is_draining = True
        queued = FakeRequest("queued")
        state.task_reserved(queued)

        assert _check_restart_conditions(obj, FakePool()) is None
        assert restarts == []

        state.task_ready(queued)

        assert _check_restart_conditions(obj, FakePool()) is None
        assert restarts == ["all tasks finished during drain"]

    def test_a_drain_with_every_sync_thread_stuck_waits_only_for_the_started_tasks(self, monkeypatch):
        restarts = []
        monkeypatch.setattr(loops, "_trigger_restart", restarts.append)
        obj = self.make_obj()
        state.is_draining = True
        running = FakeRequest("running")
        state.task_reserved(running)
        state.task_accepted(running)
        queued = FakeRequest("queued")
        state.task_reserved(queued)
        pool = FakePool(sync_threads_all_stuck=True)

        assert _check_restart_conditions(obj, pool) is None
        assert restarts == []

        state.task_ready(running)

        assert _check_restart_conditions(obj, pool) is None
        assert restarts == ["all started tasks finished during drain"]

    def test_a_worker_told_to_stop_during_its_drain_does_not_restart(self, monkeypatch):
        restarts = []
        monkeypatch.setattr(loops, "_trigger_restart", restarts.append)
        monkeypatch.setattr(state, "should_stop", EX_OK)
        obj = self.make_obj()
        state.is_draining = True

        assert _check_restart_conditions(obj, FakePool()) is None
        assert restarts == []


class test_asynloop_draining(LoopCase):
    async def test_drains_and_restarts_when_max_tasks_per_child_is_reached(self, monkeypatch):
        restarts = []
        monkeypatch.setattr(loops, "_trigger_restart", restarts.append)
        self.app.conf.worker_max_tasks_per_child = 1
        state.all_total_count[0] = 1
        prefetched = FakeRequest("prefetched")
        state.task_reserved(prefetched)
        blueprint = BlueprintState()

        def finish_the_prefetched_task():
            state.task_ready(prefetched)
            blueprint.state = CLOSE

        coro, _, _, task_consumer, _ = self.make_loop(
            lambda: None,
            finish_the_prefetched_task,
            pool=FakePool(),
            blueprint=blueprint,
        )
        await coro

        assert task_consumer.cancelled
        assert prefetched.rejected is None
        assert restarts == ["all tasks finished during drain"]

    async def test_a_reconnect_does_not_end_the_drain(self, monkeypatch):
        monkeypatch.setattr(loops, "_trigger_restart", lambda reason: None)
        monkeypatch.setattr(state, "is_draining", True)
        coro, obj, _, task_consumer, _ = self.make_loop()

        await coro

        assert obj.ready
        assert not task_consumer.consuming


@pytest.fixture(autouse=True)
def _reset_worker_state():
    state.reset_state()
    yield
    state.reset_state()
