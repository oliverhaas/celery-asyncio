import asyncio
import json
import logging
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from kombu.transport import memory

from celery import platforms, signals
from celery.apps.worker import (
    REVOKED_HANDOVER,
    SELF_RESTART,
    Worker,
    _hand_over_revoked,
    _take_over_revoked,
    during_soft_shutdown,
    install_worker_int_handler,
    install_worker_restart_handler,
    install_worker_term_hard_handler,
    install_worker_term_handler,
    on_cold_shutdown,
)
from celery.exceptions import WorkerTerminate
from celery.platforms import EX_FAILURE, EX_OK, current_process
from celery.utils.collections import LimitedSet
from celery.utils.log import LoggingProxy
from celery.worker import components, state
from celery.worker.components import stop_pool


class WorkerCase:
    def create_worker(self, **kwargs):
        return Worker(app=self.app, hostname="worker@example.com", quiet=True, **kwargs)


class test_Worker_on_start(WorkerCase):
    async def test_purges_through_the_async_control_api(self):
        worker = self.create_worker(purge=True)
        purged = []

        async def apurge(connection=None):
            purged.append(connection)
            return 2

        worker.app.control.apurge = apurge
        worker.app.control.purge = Mock(name="purge")

        await worker.purge_messages()

        assert len(purged) == 1
        worker.app.control.purge.assert_not_called()

    @pytest.mark.parametrize(
        ("retry_on_startup", "retry"),
        [(True, False), (None, True)],
        ids=["retry_on_startup", "falls_back_to_broker_connection_retry"],
    )
    async def test_purge_waits_for_a_broker_that_is_not_up_yet(self, retry_on_startup, retry, capsys):
        self.app.conf.broker_connection_retry_on_startup = retry_on_startup
        self.app.conf.broker_connection_retry = retry
        worker = self.create_worker(purge=True)
        await self.app.control.apurge()
        await self.app.asend_task("tests.purged")
        refusals = [ConnectionRefusedError(111, "Connection refused")] * 2
        comes_up = memory.Transport.connect

        async def connect(transport):
            if refusals:
                raise refusals.pop()
            await comes_up(transport)

        with patch.object(memory.Transport, "connect", connect), patch("asyncio.sleep", new_callable=AsyncMock):
            await worker.purge_messages()

        assert "Erased 1 message" in capsys.readouterr().out

    async def test_purges_before_touching_the_process(self):
        worker = self.create_worker(purge=True)
        calls = []

        async def purge_messages():
            calls.append("purge")

        worker.purge_messages = purge_messages
        worker.set_process_status = calls.append
        worker.install_platform_tweaks = lambda w: calls.append("tweaks")

        await worker.on_start()

        assert calls == ["purge", "-active-", "tweaks"]

    async def test_leaves_the_queue_alone_without_purge(self):
        worker = self.create_worker(purge=False)
        worker.app.control.apurge = Mock(name="apurge")
        worker.set_process_status = Mock(name="set_process_status")
        worker.install_platform_tweaks = Mock(name="install_platform_tweaks")

        await worker.on_start()

        worker.app.control.apurge.assert_not_called()

    def test_does_not_purge_again_after_it_restarted_itself(self, monkeypatch):
        monkeypatch.setenv(SELF_RESTART, str(os.getpid()))

        assert not self.create_worker(purge=True).purge
        assert self.create_worker(purge=True).purge


class test_Worker_blueprint(WorkerCase):
    async def test_awaits_a_coroutine_on_start(self):
        worker = self.create_worker()
        started = []

        async def on_start():
            started.append(True)

        worker.blueprint.on_start = on_start

        await worker.blueprint.start(Mock(steps=[]))

        assert started == [True]


class FakePool:
    def __init__(self, block=None):
        self.block = block
        self.stopped_on = None

    def flush(self):
        pass

    def stop(self):
        self.stopped_on = threading.current_thread()
        if self.block is not None:
            self.block.wait(5)

    def terminate(self):
        pass


class test_stop_pool:
    async def test_stops_the_pool_off_the_calling_thread(self):
        pool = FakePool()

        await stop_pool(pool)

        assert pool.stopped_on is not threading.current_thread()

    async def test_the_loop_keeps_running_while_the_pool_comes_down(self):
        release = threading.Event()
        ticks = []

        async def tick():
            for _ in range(3):
                await asyncio.sleep(0.01)
                ticks.append(1)
            release.set()

        await asyncio.gather(stop_pool(FakePool(release)), tick())

        assert ticks == [1, 1, 1]

    async def test_waits_for_a_pool_that_takes_its_time(self):
        release = threading.Event()
        stopping = asyncio.ensure_future(stop_pool(FakePool(release)))

        await asyncio.sleep(0.3)
        assert not stopping.done()

        release.set()
        await asyncio.wait_for(stopping, 5)


class test_Pool_bootstep:
    def make_step(self):
        step = components.Pool(Mock(name="worker"))
        return step

    async def test_stop_does_not_join_on_the_loop_thread(self):
        w = Mock(name="worker", pool=FakePool())

        await self.make_step().stop(w)

        assert w.pool.stopped_on is not threading.current_thread()

    async def test_terminate_stops_the_pool(self):
        w = Mock(name="worker", pool=FakePool())

        await self.make_step().terminate(w)

        assert w.pool.stopped_on is not threading.current_thread()


class test_Worker_setup_defaults(WorkerCase):
    def test_keeps_what_a_subclass_setup_defaults_sets(self):
        class CustomWorker(Worker):
            def setup_defaults(self, **kwargs):
                super().setup_defaults(**kwargs)
                self.max_tasks_per_child = 7

        worker = CustomWorker(app=self.app, hostname="worker@example.com", quiet=True)

        assert worker.max_tasks_per_child == 7


class test_shutdown_signals(WorkerCase):
    @pytest.fixture(autouse=True)
    def _restore(self):
        names = ("SIGTERM", "SIGINT", "SIGQUIT", "SIGHUP")
        saved = {name: platforms.signals[name] for name in names}
        process_name = current_process()._name
        current_process()._name = "MainProcess"
        yield
        current_process()._name = process_name
        for name, handler in saved.items():
            platforms.signals[name] = handler
        state.should_stop = None
        state.should_terminate = None

    def raise_signal(self, name):
        platforms.signals[name](getattr(signal, name), None)

    def test_sigterm_announces_a_warm_shutdown(self):
        install_worker_term_handler(self.create_worker())
        announced = []

        def on_shutting_down(**kwargs):
            announced.append(kwargs)

        signals.worker_shutting_down.connect(on_shutting_down)
        try:
            self.raise_signal("SIGTERM")
        finally:
            signals.worker_shutting_down.disconnect(on_shutting_down)

        assert [(a["sig"], a["how"], a["exitcode"]) for a in announced] == [("SIGTERM", "Warm", EX_OK)]
        assert state.should_stop == EX_OK
        assert state.should_terminate is None

    def test_the_tasks_can_still_print_after_sighup(self, monkeypatch, caplog):
        monkeypatch.setattr("celery.apps.worker.restart_at_exit", Mock())
        install_worker_restart_handler(self.create_worker())

        self.raise_signal("SIGHUP")
        LoggingProxy(logging.getLogger("tests.sighup"), logging.WARNING).write("still here")

        assert "still here" in caplog.text

    def test_sigterm_stops_the_worker_when_stdout_is_a_closed_pipe(self, monkeypatch):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        install_worker_term_handler(self.create_worker())

        with os.fdopen(write_fd, "w") as stdout:
            monkeypatch.setattr(sys, "__stdout__", stdout)
            self.raise_signal("SIGTERM")

        assert state.should_stop == EX_OK

    def test_sigterm_stops_the_worker_when_the_announcement_fails(self):
        install_worker_term_handler(self.create_worker())

        with patch("celery.apps.worker.safe_say", side_effect=RuntimeError("reentrant call")):
            with pytest.raises(RuntimeError):
                self.raise_signal("SIGTERM")

        assert state.should_stop == EX_OK

    async def test_the_cold_shutdown_cancels_on_the_loop_after_the_signal_handler_returns(self):
        worker = self.create_worker()
        worker.consumer = Mock(name="consumer")
        install_worker_term_hard_handler(worker)
        cold = platforms.signals["SIGQUIT"]

        self.raise_signal("SIGQUIT")

        assert platforms.signals["SIGQUIT"] is not cold
        worker.consumer.pool.flush.assert_not_called()
        worker.consumer.cancel_active_requests.assert_not_called()
        assert state.should_terminate is None

        await asyncio.sleep(0)

        worker.consumer.pool.flush.assert_called_once_with()
        worker.consumer.cancel_active_requests.assert_called_once_with()
        assert state.should_terminate == EX_FAILURE
        await next(task for task in asyncio.all_tasks() if task.get_name() == "celery-pool-stop")
        worker.consumer.pool.stop.assert_called_once_with()

    async def shut_down_cold_with_a_running_task(self):
        self.app.conf.worker_soft_shutdown_timeout = 30
        worker = self.create_worker()
        worker.consumer = Mock(name="consumer")
        request = Mock(name="request", id="is-running")
        state.task_accepted(request)
        install_worker_term_hard_handler(worker)
        self.raise_signal("SIGQUIT")
        await asyncio.sleep(0.05)
        return worker, request

    async def test_the_soft_shutdown_lets_a_running_task_end_as_usual(self):
        worker, request = await self.shut_down_cold_with_a_running_task()

        assert (state.should_stop, state.should_terminate) == (EX_OK, None)
        worker.consumer.cancel_active_requests.assert_not_called()

        state.task_ready(request)
        await asyncio.wait_for(worker.soft_shutdown, 5)

        assert state.should_terminate
        worker.consumer.cancel_active_requests.assert_called_once_with()

    async def test_a_second_signal_ends_the_soft_shutdown(self):
        worker, request = await self.shut_down_cold_with_a_running_task()

        self.raise_signal("SIGQUIT")
        await asyncio.wait_for(worker.soft_shutdown, 5)

        state.task_ready(request)
        assert state.should_terminate
        worker.consumer.cancel_active_requests.assert_called_with()

    def test_the_second_sigint_shuts_down_cold(self):
        worker = self.create_worker()
        install_worker_int_handler(worker)
        warm = platforms.signals["SIGINT"]

        self.raise_signal("SIGINT")

        cold = platforms.signals["SIGINT"]
        assert cold is not warm
        assert state.should_stop == EX_FAILURE
        assert state.should_terminate is None

        self.raise_signal("SIGINT")

        assert state.should_terminate == EX_FAILURE

    def test_the_soft_shutdown_cancels_the_unacked_requests(self):
        worker = self.create_worker()
        worker.consumer = Mock(name="consumer")

        during_soft_shutdown(worker)

        worker.consumer.cancel_active_requests.assert_called_once_with()

    def test_the_soft_shutdown_escalates_without_a_consumer(self):
        worker = self.create_worker()
        worker.consumer = None

        during_soft_shutdown(worker)

        with pytest.raises(WorkerTerminate):
            self.raise_signal("SIGQUIT")

    def test_the_cold_shutdown_drops_the_jobs_not_started_before_cancelling(self):
        worker = self.create_worker()
        worker.consumer = Mock(name="consumer")
        calls = Mock(name="calls")
        worker.consumer.pool.flush = calls.flush
        worker.consumer.cancel_active_requests = calls.cancel_active_requests

        on_cold_shutdown(worker)

        assert calls.mock_calls == [call.flush(), call.cancel_active_requests()]

    async def test_the_cold_shutdown_stops_the_pool_off_the_loop(self):
        worker = self.create_worker()
        worker.consumer = Mock(name="consumer")
        worker.consumer.pool = FakePool()

        on_cold_shutdown(worker)

        assert worker.consumer.pool.stopped_on is None
        for _ in range(200):
            await asyncio.sleep(0.01)
            if worker.consumer.pool.stopped_on is not None:
                break
        assert worker.consumer.pool.stopped_on is not threading.current_thread()


class test_restart:
    @pytest.mark.parametrize(
        "command", [["prog.py"], ["-m", "prog"], ["-O", "-m", "prog"]], ids=["script", "module", "options"]
    )
    def test_the_new_process_is_started_as_the_first_one(self, tmp_path, command):
        (tmp_path / "prog.py").write_text(
            textwrap.dedent(
                """
                import os
                import sys

                from celery.apps.worker import restart_at_exit

                print(sys.flags.optimize, os.getcwd(), sys.argv, sys.path[0], flush=True)
                if not os.environ.get("RESTARTED"):
                    os.environ["RESTARTED"] = "1"
                    os.chdir("/")
                    restart_at_exit()
                """
            )
        )

        done = subprocess.run(
            [sys.executable, *command, "--workdir", "proj"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            cwd=tmp_path,
        )

        first, again = done.stdout.splitlines()
        assert again == first, done.stderr

    @pytest.mark.parametrize(
        ("name", "when", "pid", "said"),
        [
            ("SIGQUIT", "before the exit", 2, ["started", "shutdown"]),
            ("SIGINT", "during the exit handlers", 2, ["started", "shutdown"]),
            ("SIGTERM", "before the new program", 2, ["started"]),
            ("SIGTERM", "before the new program", 1, ["started", "started", "shutdown"]),
        ],
    )
    def test_a_signal_to_stop_is_not_lost(self, tmp_path, name, when, pid, said):
        script = tmp_path / "restart.py"
        script.write_text(
            textwrap.dedent(
                f"""
                import atexit
                import os
                import signal
                from unittest.mock import Mock

                from celery.apps import worker

                def stop(*args):
                    signal.raise_signal(signal.{name})

                os.getpid = lambda: {pid}
                print("started", flush=True)
                worker.Worker.install_platform_tweaks(Mock(), Mock())
                if not os.environ.get("RESTARTED"):
                    os.environ["RESTARTED"] = "1"
                    if {when!r} == "during the exit handlers":
                        atexit.register(stop)
                    if {when!r} == "before the new program":
                        worker.platforms.close_open_fds = stop
                    worker.restart_at_exit()
                    if {when!r} == "before the exit":
                        stop()
                """
            )
        )

        done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60, check=False)

        assert re.findall("started|shutdown(?= .MainProcess)", done.stdout) == said, done.stderr

    def test_runs_the_exit_handlers_registered_before_it(self, tmp_path):
        script = tmp_path / "restart.py"
        script.write_text(
            textwrap.dedent(
                """
                import atexit
                import os
                import signal

                from celery.apps.worker import install_worker_restart_handler

                if os.environ.get("RESTARTED"):
                    print("exec", flush=True)
                else:
                    os.environ["RESTARTED"] = "1"
                    atexit.register(print, "saved", flush=True)
                    install_worker_restart_handler(None)
                    signal.raise_signal(signal.SIGHUP)
                """
            )
        )

        done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60, check=False)

        assert done.stdout.split()[-2:] == ["saved", "exec"], done.stdout + done.stderr

    @pytest.mark.parametrize(
        ("before", "revoked"),
        [
            ("pass", [[f"id-{n}" for n in range(20_000)], {"customer": [7]}]),
            ("del os.memfd_create", [[f"id-{n}" for n in range(20_000)], {"customer": [7]}]),
            ("state.revoked_stamps['not to pickle'] = [lambda: None]", [[], {}]),
        ],
        ids=["memfd", "temporary-file", "failure"],
    )
    def test_the_new_process_knows_what_was_revoked(self, tmp_path, before, revoked):
        script = tmp_path / "restart.py"
        script.write_text(
            textwrap.dedent(
                f"""
                import json
                import os

                from celery import Celery
                from celery.apps.worker import Worker, restart_at_exit
                from celery.worker import state

                if os.environ.get("RESTARTED"):
                    Worker(app=Celery(broker="memory://"), hostname="worker@example.com", quiet=True)
                    print(json.dumps([list(state.revoked), state.revoked_stamps]))
                else:
                    os.environ["RESTARTED"] = "1"
                    state.revoked.update(f"id-{{n}}" for n in range(20_000))
                    state.revoked_stamps["customer"] = [7]
                    {before}
                    restart_at_exit()
                """
            )
        )

        done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60, check=False)

        assert done.stdout, done.stderr
        assert json.loads(done.stdout) == revoked

    def test_a_child_process_does_not_take_over_what_was_revoked(self, monkeypatch):
        monkeypatch.setattr(state, "revoked", LimitedSet(data=["id"]))
        with _hand_over_revoked():
            state.revoked.clear()
            monkeypatch.setattr(os, "getpid", lambda pid=os.getpid(): pid + 1)
            _take_over_revoked()

        assert not state.revoked
        assert REVOKED_HANDOVER not in os.environ
