import asyncio
import sys
from unittest.mock import AsyncMock, Mock, patch

import pytest

from celery.apps.worker import safe_say
from celery.bootsteps import CLOSE, RUN, TERMINATE, StartStopStep
from celery.concurrency.base import BasePool
from celery.exceptions import ImproperlyConfigured, WorkerShutdown, WorkerTerminate
from celery.platforms import EX_FAILURE, EX_OK
from celery.utils.nodenames import worker_direct
from celery.utils.scheduling import Timer
from celery.worker import components, state
from celery.worker import worker as worker_module
from celery.worker.request import Request


def MockStep(step=None):
    if step is None:
        step = Mock(name="step")
    else:
        step.blueprint = Mock(name="step.blueprint")
    step.blueprint.name = "MockNS"
    step.name = f"MockStep({id(step)})"
    return step


def mock_consumer():
    consumer = AsyncMock(name="consumer")
    consumer.cancel_active_requests = Mock(name="cancel_active_requests")
    return consumer


class ConsumerCase:
    def create_task_message(self, channel, *args, **kwargs):
        m = self.TaskMessage(*args, **kwargs)
        m.channel = channel
        m.delivery_info = {"consumer_tag": "mock"}
        return m


class test_WorkController(ConsumerCase):
    def setup_method(self):
        self.worker = self.create_worker()
        self._logger = worker_module.logger
        self._comp_logger = components.logger
        self.logger = worker_module.logger = Mock()
        self.comp_logger = components.logger = Mock()

        @self.app.task(shared=False)
        def foo_task(x, y, z):
            return x * y * z

        self.foo_task = foo_task

    def teardown_method(self):
        worker_module.logger = self._logger
        components.logger = self._comp_logger

    def create_worker(self, **kw):
        worker = self.app.WorkController(concurrency=1, loglevel=0, **kw)
        worker.blueprint.shutdown_complete.set()
        return worker

    def test_on_consumer_ready(self):
        self.worker.on_consumer_ready(Mock())

    def test_setup_queues_worker_direct(self):
        self.app.conf.worker_direct = True
        self.app.amqp.__dict__["queues"] = Mock()
        self.worker.setup_queues({})
        self.app.amqp.queues.select_add.assert_called_with(
            worker_direct(self.worker.hostname),
        )

    def test_setup_queues__missing_queue(self):
        self.app.amqp.queues.select = Mock(name="select")
        self.app.amqp.queues.deselect = Mock(name="deselect")
        self.app.amqp.queues.select.side_effect = KeyError()
        self.app.amqp.queues.deselect.side_effect = KeyError()
        with pytest.raises(ImproperlyConfigured):
            self.worker.setup_queues("x,y", exclude="foo,bar")
        self.app.amqp.queues.select = Mock(name="select")
        with pytest.raises(ImproperlyConfigured):
            self.worker.setup_queues("x,y", exclude="foo,bar")

    def test_send_worker_shutdown(self):
        with patch("celery.signals.worker_shutdown") as ws:
            self.worker._send_worker_shutdown()
            ws.send.assert_called_with(sender=self.worker)

    @pytest.mark.parametrize("calls", [("stop", "terminate"), ("terminate", "stop"), ("terminate", "terminate")])
    async def test_a_warm_or_cold_shutdown_sends_worker_shutdown_once(self, calls):
        self.worker.blueprint = Mock(state=RUN, stop=AsyncMock(), join=AsyncMock())
        self.worker.consumer = mock_consumer()

        with patch("celery.signals.worker_shutdown") as ws:
            for call in calls:
                await getattr(self.worker, call)()
                ws.send.assert_called_once_with(sender=self.worker)

    async def test_shutdown_no_blueprint(self):
        self.worker.blueprint = None
        await self.worker._shutdown()

    @patch("celery.worker.worker.create_pidlock")
    async def test_use_pidfile(self, create_pidlock):
        create_pidlock.return_value = Mock()
        worker = self.create_worker(pidfile="pidfilelockfilepid")
        worker.steps = []
        await worker.start()
        create_pidlock.assert_called()
        worker.consumer = mock_consumer()
        await worker.stop()
        worker.pidlock.release.assert_called()

    @patch("celery.worker.worker.logger.exception")
    @patch("celery.worker.worker.create_pidlock")
    async def test_stop_goes_on_past_a_failing_consumer_shutdown(self, create_pidlock, log_exception):
        create_pidlock.return_value = Mock()
        worker = self.create_worker(pidfile="pidfilelockfilepid")
        worker.steps = []
        await worker.start()
        worker.consumer = mock_consumer()
        worker.consumer.shutdown.side_effect = RuntimeError("broken")

        await worker.stop()

        worker.pidlock.release.assert_called_once_with()
        assert worker.blueprint.state == TERMINATE
        log_exception.assert_called_once_with("Failed to shut down the consumer")

    def test_attrs(self):
        worker = self.worker
        assert worker.timer is not None
        assert isinstance(worker.timer, Timer)
        assert worker.pool is not None
        assert worker.consumer is not None
        assert worker.steps

    def test_with_embedded_beat(self):
        worker = self.app.WorkController(concurrency=1, loglevel=0, beat=True)
        assert worker.beat
        assert worker.beat in [w.obj for w in worker.steps]

    async def test_dont_stop_or_terminate(self):
        worker = self.app.WorkController(concurrency=1, loglevel=0)
        # stop/terminate on non-RUN worker should not crash
        await worker.stop()
        assert worker.blueprint.state != CLOSE
        await worker.terminate()
        assert worker.blueprint.state != CLOSE

    def test_process_task(self):
        worker = self.worker
        worker.pool = Mock()
        channel = Mock()
        m = self.create_task_message(
            channel,
            self.foo_task.name,
            args=[4, 8, 10],
            kwargs={},
        )
        task = Request(m, app=self.app)
        worker._process_task(task)
        assert worker.pool.apply_async.call_count == 1
        worker.pool.stop()

    def test_process_task_raise_base(self):
        worker = self.worker
        worker.pool = Mock()
        worker.pool.apply_async.side_effect = KeyboardInterrupt("Ctrl+C")
        channel = Mock()
        m = self.create_task_message(
            channel,
            self.foo_task.name,
            args=[4, 8, 10],
            kwargs={},
        )
        task = Request(m, app=self.app)
        worker.steps = []
        worker.blueprint.state = RUN
        with pytest.raises(KeyboardInterrupt):
            worker._process_task(task)

    def test_process_task_raise_WorkerTerminate(self):
        worker = self.worker
        worker.pool = Mock()
        worker.pool.apply_async.side_effect = WorkerTerminate()
        channel = Mock()
        m = self.create_task_message(
            channel,
            self.foo_task.name,
            args=[4, 8, 10],
            kwargs={},
        )
        task = Request(m, app=self.app)
        worker.steps = []
        worker.blueprint.state = RUN
        with pytest.raises(SystemExit):
            worker._process_task(task)

    def test_process_task_raise_regular(self):
        worker = self.worker
        worker.pool = Mock()
        worker.pool.apply_async.side_effect = KeyError("some exception")
        channel = Mock()
        m = self.create_task_message(
            channel,
            self.foo_task.name,
            args=[4, 8, 10],
            kwargs={},
        )
        task = Request(m, app=self.app)
        with pytest.raises(KeyError):
            worker._process_task(task)
        worker.pool.stop()

    def test_process_task_starts_nothing_once_a_shutdown_is_requested(self):
        worker = self.worker
        worker.pool = Mock()
        request = Mock(name="request")
        state.should_stop = EX_OK
        try:
            worker.process_task(request)
        finally:
            state.should_stop = None

        request.execute_using_pool.assert_not_called()

    async def test_start_catches_base_exceptions(self):
        worker1 = self.create_worker()
        worker1.blueprint.state = RUN
        stc = MockStep()
        stc.start = AsyncMock(side_effect=WorkerTerminate())
        stc.terminate = AsyncMock()
        stc.stop = AsyncMock()
        stc.close = Mock()
        worker1.steps = [stc]
        await worker1.start()
        stc.start.assert_called_with(worker1)
        assert stc.terminate.call_count

        worker2 = self.create_worker()
        worker2.blueprint.state = RUN
        sec = MockStep()
        sec.start = AsyncMock(side_effect=WorkerShutdown())
        sec.terminate = None
        sec.stop = AsyncMock()
        sec.close = Mock()
        worker2.steps = [sec]
        await worker2.start()
        assert sec.stop.call_count

    async def test_a_stop_request_ends_every_running_worker_but_none_started_later(self):
        async def poll(worker):
            while True:
                state.maybe_shutdown()
                await asyncio.sleep(0)

        workers = [self.create_worker() for _ in range(3)]
        for worker in workers:
            worker.blueprint = Mock(name="blueprint", start=poll)
            worker.stop = AsyncMock(name="stop")
        running = [asyncio.create_task(worker.start()) for worker in workers[:2]]
        await asyncio.sleep(0)

        state.should_stop = EX_OK
        await asyncio.wait_for(asyncio.gather(*running), 5)
        later = asyncio.create_task(workers[2].start())
        await asyncio.sleep(0.01)

        assert not later.done()
        later.cancel()

    def test_statedb(self, tmp_path):
        with patch("celery.worker.worker.state.Persistent") as Persistent:
            worker = self.create_worker(statedb=str(tmp_path / "statefilename"))

        assert worker._persistence is Persistent.return_value
        Persistent.assert_called_once_with(worker.state, str(tmp_path / "statefilename"), worker.app.clock)
        assert list(tmp_path.iterdir()) == []

    async def test_signal_consumer_close(self):
        worker = self.worker
        worker.consumer = mock_consumer()

        await worker.signal_consumer_close()

        worker.consumer.close.assert_awaited_once_with()

    async def test_signal_consumer_close_without_a_consumer(self):
        worker = self.worker
        worker.consumer = None

        await worker.signal_consumer_close()

    async def test_signal_consumer_close_does_not_hide_a_broken_consumer(self):
        worker = self.worker
        worker.consumer = mock_consumer()
        worker.consumer.close.side_effect = AttributeError("close is broken")

        with pytest.raises(AttributeError):
            await worker.signal_consumer_close()

    def test_rusage__no_resource(self):
        from celery.worker import worker

        prev, worker.resource = worker.resource, None
        try:
            self.worker.pool = Mock(name="pool")
            with pytest.raises(NotImplementedError):
                self.worker.rusage()
            self.worker.stats()
        finally:
            worker.resource = prev

    def test_repr(self):
        assert repr(self.worker)

    def test_str(self):
        assert str(self.worker) == self.worker.hostname

    async def test_start__stop(self):
        worker = self.worker
        worker.blueprint.shutdown_complete.set()
        worker.steps = [MockStep(StartStopStep(self)) for _ in range(4)]
        worker.blueprint.state = RUN
        worker.blueprint.started = 4
        for w in worker.steps:
            w.start = AsyncMock()
            w.close = Mock()
            w.stop = AsyncMock()

        await worker.start()
        for w in worker.steps:
            w.start.assert_called()
        worker.consumer = mock_consumer()
        await worker.stop(exitcode=3)
        for stopstep in worker.steps:
            stopstep.close.assert_called()
            stopstep.stop.assert_called()
        worker.consumer.shutdown.assert_awaited_once_with()

        # Doesn't close pool if no pool.
        await worker.start()
        worker.pool = None
        worker.consumer = mock_consumer()
        await worker.stop()

        # test that stop of None is not attempted
        worker.steps[-1] = None
        await worker.start()
        worker.consumer = mock_consumer()
        await worker.stop()

    async def test_start__KeyboardInterrupt(self):
        worker = self.worker
        worker.blueprint = Mock(name="blueprint")
        worker.blueprint.start = AsyncMock(side_effect=KeyboardInterrupt())
        worker.stop = AsyncMock(name="stop")
        await worker.start()
        worker.stop.assert_called_with(exitcode=EX_FAILURE)

    async def test_step_raises(self):
        worker = self.worker
        step = Mock()
        step.start = AsyncMock(side_effect=TypeError())
        worker.steps = [step]
        worker.stop = AsyncMock()
        await worker.start()
        worker.stop.assert_called_with(exitcode=EX_FAILURE)

    def test_state(self):
        assert self.worker.state

    async def test_start__terminate(self):
        worker = self.worker
        worker.blueprint.shutdown_complete.set()
        worker.blueprint.started = 5
        worker.blueprint.state = RUN
        worker.steps = [MockStep() for _ in range(5)]
        for s in worker.steps:
            s.start = AsyncMock()
            s.stop = AsyncMock()
            s.terminate = AsyncMock()
            s.close = Mock()
        await worker.start()
        for w in worker.steps[:3]:
            w.start.assert_called()
        assert worker.blueprint.started == len(worker.steps)
        assert worker.blueprint.state == RUN
        worker.consumer = mock_consumer()
        await worker.terminate()
        for step in worker.steps:
            step.terminate.assert_called()
        worker.blueprint.state = TERMINATE
        await worker.terminate()

    @pytest.fixture
    def active_request(self):
        request = Mock(name="task", id="is-running")
        state.task_accepted(request)
        yield request
        state.task_ready(request)

    @pytest.mark.parametrize(
        ("wait", "conf"),
        [
            ("wait_for_soft_shutdown", {"worker_soft_shutdown_timeout": 30}),
            ("wait_for_warm_shutdown", {"worker_warm_shutdown_timeout": 30}),
            ("wait_for_warm_shutdown", {"worker_soft_shutdown_timeout": 0.01}),
        ],
        ids=["soft", "warm", "warm without a limit"],
    )
    async def test_shutdown_waits_until_the_running_tasks_are_done(self, active_request, wait, conf):
        self.app.conf.update(conf)
        self.worker.consumer = Mock(name="consumer")
        waiting = asyncio.create_task(getattr(self.worker, wait)())
        await asyncio.sleep(0.05)
        assert not waiting.done()

        state.task_ready(active_request)

        await asyncio.wait_for(waiting, 5)
        self.worker.consumer.cancel_active_requests.assert_not_called()

    @pytest.mark.parametrize(("on_idle", "waits"), [(False, False), (True, True)])
    async def test_soft_shutdown_of_an_idle_worker(self, on_idle, waits):
        self.app.conf.worker_soft_shutdown_timeout = 30
        self.app.conf.worker_enable_soft_shutdown_on_idle = on_idle
        waiting = asyncio.create_task(self.worker.wait_for_soft_shutdown())
        await asyncio.sleep(0.05)

        assert waiting.done() is not waits

        waiting.cancel()

    @pytest.mark.parametrize("timeout", [0, 0.01])
    async def test_warm_shutdown_cancels_the_async_tasks_that_outlast_its_time(self, active_request, timeout):
        self.app.conf.worker_warm_shutdown_timeout = timeout
        self.worker.consumer = Mock(name="consumer")

        await asyncio.wait_for(self.worker.wait_for_warm_shutdown(), 5)

        self.worker.consumer.cancel_active_requests.assert_called_once_with(interrupt_threads=False)
        active_request.cancel.assert_not_called()

    @pytest.mark.usefixtures("active_request")
    async def test_a_cold_shutdown_ends_the_wait_of_a_warm_one(self, monkeypatch):
        self.worker.consumer = Mock(name="consumer")
        waiting = asyncio.create_task(self.worker.wait_for_warm_shutdown())
        await asyncio.sleep(0.05)
        assert not waiting.done()

        monkeypatch.setattr(state, "should_terminate", True)

        await asyncio.wait_for(waiting, 5)
        self.worker.consumer.cancel_active_requests.assert_not_called()


class test_WorkController_pool_sizing:
    """The pool sizes come from the command line, else the configuration."""

    SIZES = [
        ("loop_workers", "worker_loop_workers", 1),
        ("loop_concurrency", "worker_loop_concurrency", 10),
        ("sync_workers", "worker_sync_workers", 1),
    ]

    def create_worker(self, concurrency=1, **kw):
        worker = self.app.WorkController(concurrency=concurrency, loglevel=0, **kw)
        worker.blueprint.shutdown_complete.set()
        return worker

    @pytest.mark.parametrize(("attribute", "setting", "default"), SIZES)
    def test_falls_back_to_the_shipped_default(self, attribute, setting, default):
        assert getattr(self.create_worker(), attribute) == default

    def test_the_prefetch_count_follows_the_pools_slots(self):
        worker = self.create_worker(
            concurrency=None, loop_workers=4, loop_concurrency=25, sync_workers=1, prefetch_multiplier=16
        )

        assert worker.consumer.initial_prefetch_count == 101 * 16

    @pytest.mark.parametrize("setting", [8, "8"])
    def test_the_concurrency_setting_wins_over_the_slot_count(self, setting):
        self.app.conf.worker_concurrency = setting

        worker = self.create_worker(concurrency=None, loop_workers=4, loop_concurrency=25, prefetch_multiplier=2)

        assert worker.concurrency == 8
        assert worker.consumer.initial_prefetch_count == 16

    @pytest.mark.parametrize(("argument", "setting"), [(None, "auto"), ("auto", None), ("auto", 8), (None, " AUTO ")])
    def test_an_auto_concurrency_is_the_slot_count(self, argument, setting):
        self.app.conf.worker_concurrency = setting

        assert self.create_worker(concurrency=argument, loop_workers=4, loop_concurrency=25).concurrency == 101

    def test_a_pool_of_another_kind_defaults_to_the_cpu_count(self):
        class OtherPool(BasePool):
            pass

        with patch.object(worker_module, "cpu_count", return_value=3):
            worker = self.create_worker(concurrency=None, pool_cls=OtherPool, loop_workers=4, loop_concurrency=25)

        assert worker.concurrency == 3

    @pytest.mark.parametrize(("attribute", "setting", "default"), SIZES)
    def test_the_setting_replaces_the_default(self, attribute, setting, default):
        self.app.conf[setting] = 7

        assert getattr(self.create_worker(), attribute) == 7

    @pytest.mark.parametrize(("attribute", "setting", "default"), SIZES)
    def test_the_command_line_wins_over_the_setting(self, attribute, setting, default):
        self.app.conf[setting] = 7

        assert getattr(self.create_worker(**{attribute: 3}), attribute) == 3


class test_WorkerApp:
    def test_safe_say_defaults_to_stderr(self, capfd):
        safe_say("hello")
        captured = capfd.readouterr()
        assert captured.err == "\nhello\n"
        assert captured.out == ""

    def test_safe_say_writes_to_std_out(self, capfd):
        safe_say("out", sys.stdout)
        captured = capfd.readouterr()
        assert captured.out == "\nout\n"
        assert captured.err == ""
