import asyncio
import gc
import logging
import os
import threading
import time
import types
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import count
from unittest.mock import Mock, call, patch

import pytest

from celery import concurrency, signals, states
from celery.app.trace import build_tracer, fast_trace_task, trace_task_ret
from celery.concurrency.aio import (
    ApplyResult,
    AsyncApplyResult,
    LoopWorker,
    SyncJob,
    TaskPool,
    _TaskTerminated,
    _TaskTimedOut,
)
from celery.concurrency.base import BasePool, apply_target
from celery.exceptions import (
    ImproperlyConfigured,
    Reject,
    Retry,
    SoftTimeLimitExceeded,
    TaskError,
    Terminated,
    WorkerLostError,
    WorkerShutdown,
    WorkerTerminate,
)
from celery.local import Proxy
from celery.result import AsyncResult
from celery.utils import uuid
from celery.worker import state as worker_state
from celery.worker.request import Request


def report_when_done(handler, done):
    """Wrap a request handler so a test can wait for it to have run."""

    def wrapper(*args, **kwargs):
        try:
            return handler(*args, **kwargs)
        finally:
            done.set()

    return wrapper


def wait_until(predicate, timeout=10.0):
    """Poll until the predicate holds, returning whether it did."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


@contextmanager
def collect_signal(signal):
    """Collect what a signal is sent with while the block runs."""
    received = []

    def receiver(**kwargs):
        received.append(kwargs)

    signal.connect(receiver, weak=False)
    try:
        yield received
    finally:
        signal.disconnect(receiver)


class CustomBaseException(BaseException):
    pass


class Recorder:
    """Collects what the pool reports back for one task."""

    def __init__(self):
        self.done = threading.Event()
        self.results = []
        self.failures = []
        self.timeouts = []
        self.accepted = []

    def on_success(self, result):
        self.results.append(result)
        self.done.set()

    def on_failure(self, exc_info, **kwargs):
        self.failures.append(exc_info)
        self.done.set()

    def on_accepted(self, pid, time_accepted):
        self.accepted.append((pid, time_accepted))

    def on_timeout(self, soft, timeout):
        self.timeouts.append((soft, timeout))
        self.done.set()

    @property
    def result(self):
        assert len(self.results) == 1, self.results
        return self.results[0]

    @property
    def failure(self):
        assert len(self.failures) == 1, self.failures
        return self.failures[0].exception


class AioPoolCase:
    """Runs tasks through a started pool the way the worker does."""

    def setup_method(self):
        self._pools = []

    def teardown_method(self):
        for pool in self._pools:
            pool.stop()

    def start_pool(self, **kwargs):
        pool = TaskPool(10, app=self.app, **kwargs)
        pool.start()
        self._pools.append(pool)
        return pool

    def apply(
        self,
        pool,
        name,
        recorder,
        args=(),
        kwargs=None,
        task_id=None,
        request=None,
        target=trace_task_ret,
        **options,
    ):
        task_id = task_id or uuid()
        request = {"id": task_id, "task": name, "hostname": "testhost", "delivery_info": {}, **(request or {})}
        pool.apply_async(
            target,
            args=(name, task_id, request, (args, kwargs or {}, {}), None, None),
            accept_callback=recorder.on_accepted,
            timeout_callback=recorder.on_timeout,
            callback=recorder.on_success,
            error_callback=recorder.on_failure,
            **options,
        )
        return task_id

    def meta(self, task_id):
        return self.app.backend.get_task_meta(task_id)


class test_BasePool:
    def test_apply_target(self):

        scratch = {}
        counter = count(0)

        def gen_callback(name, retval=None):

            def callback(*args):
                scratch[name] = (next(counter), args)
                return retval

            return callback

        apply_target(
            gen_callback("target", 42),
            args=(8, 16),
            callback=gen_callback("callback"),
            accept_callback=gen_callback("accept_callback"),
        )

        assert scratch["target"] == (1, (8, 16))
        assert scratch["callback"] == (2, (42,))
        pa1 = scratch["accept_callback"]
        assert pa1[0] == 0
        assert pa1[1][0] == os.getpid()
        assert pa1[1][1]

        # No accept callback
        scratch.clear()
        apply_target(gen_callback("target", 42), args=(8, 16), callback=gen_callback("callback"), accept_callback=None)
        assert scratch == {
            "target": (3, (8, 16)),
            "callback": (4, (42,)),
        }

    def test_apply_target__propagate(self):
        target = Mock(name="target")
        target.side_effect = KeyError()
        with pytest.raises(KeyError):
            apply_target(target, propagate=(KeyError,))

    def test_apply_target__raises(self):
        target = Mock(name="target")
        target.side_effect = KeyError()
        with pytest.raises(KeyError):
            apply_target(target)

    def test_apply_target__raises_WorkerShutdown(self):
        target = Mock(name="target")
        target.side_effect = WorkerShutdown()
        with pytest.raises(WorkerShutdown):
            apply_target(target)

    def test_apply_target__raises_WorkerTerminate(self):
        target = Mock(name="target")
        target.side_effect = WorkerTerminate()
        with pytest.raises(WorkerTerminate):
            apply_target(target)

    def test_apply_target__raises_BaseException(self):
        target = Mock(name="target")
        callback = Mock(name="callback")
        target.side_effect = BaseException()
        apply_target(target, callback=callback)
        callback.assert_called()

    @patch("celery.concurrency.base.reraise")
    def test_apply_target__raises_BaseException_raises_else(self, reraise):
        target = Mock(name="target")
        callback = Mock(name="callback")
        reraise.side_effect = KeyError()
        target.side_effect = BaseException()
        with pytest.raises(KeyError):
            apply_target(target, callback=callback)
        callback.assert_not_called()

    def test_does_not_debug(self):
        x = BasePool(10)
        x._does_debug = False
        x.apply_async(object)

    def test_num_processes(self):
        assert BasePool(7).num_processes == 7

    def test_interface_on_start(self):
        BasePool(10).on_start()

    def test_interface_on_stop(self):
        BasePool(10).on_stop()

    def test_interface_on_apply(self):
        BasePool(10).on_apply()

    def test_interface_info(self):
        assert BasePool(10).info == {
            "implementation": "celery.concurrency.base:BasePool",
            "max-concurrency": 10,
        }

    def test_interface_flush(self):
        assert BasePool(10).flush() is None

    def test_active(self):
        p = BasePool(10)
        assert not p.active
        p._state = p.RUN
        assert p.active

    def test_restart(self):
        p = BasePool(10)
        with pytest.raises(NotImplementedError):
            p.restart()

    def test_interface_on_terminate(self):
        p = BasePool(10)
        p.on_terminate()

    def test_interface_terminate_job(self):
        with pytest.raises(NotImplementedError):
            BasePool(10).terminate_job(101)

    def test_interface_did_start_ok(self):
        assert BasePool(10).did_start_ok()

    def test_interface_register_with_event_loop(self):
        assert BasePool(10).register_with_event_loop(Mock()) is None

    def test_interface_on_soft_timeout(self):
        assert BasePool(10).on_soft_timeout(Mock()) is None

    def test_interface_on_hard_timeout(self):
        assert BasePool(10).on_hard_timeout(Mock()) is None

    def test_interface_close(self):
        p = BasePool(10)
        p.on_close = Mock()
        p.close()
        assert p._state == p.CLOSE
        p.on_close.assert_called_with()

    def test_interface_no_close(self):
        assert BasePool(10).on_close() is None


class test_get_available_pool_names:
    def test_returns_asyncio_pool_names(self):
        expected_pool_names = ("asyncio",)
        assert concurrency.get_available_pool_names() == expected_pool_names


class test_LoopWorker:
    def test_start_and_stop(self):
        app = Mock()
        w = LoopWorker(concurrency=5, app=app, index=0)
        w.start()
        try:
            assert w._loop is not None
            assert w._loop.is_running()
            assert w._semaphore is not None
            assert w._thread.is_alive()
            assert w._thread.name == "celery-loop-worker-0"
            app.set_current.assert_called_once()
        finally:
            w.stop()
        assert not w._thread.is_alive()

    def test_stop_closes_the_loop(self):
        w = LoopWorker(concurrency=5, app=Mock(), index=0)
        w.start()
        w.stop()
        assert w._loop.is_closed()

    def test_stop_ends_what_a_task_left_running_before_the_generators_close(self, caplog):
        started = threading.Event()

        async def items():
            started.set()
            await asyncio.sleep(60)
            yield

        async def listen():
            async for _ in items():
                pass

        listeners = []

        async def leave_a_listener():
            listeners.append(asyncio.create_task(listen()))

        w = LoopWorker(concurrency=5, app=Mock(), index=0)
        w.start()
        w.submit(leave_a_listener)
        assert started.wait(timeout=5)
        w.stop()

        assert listeners[0].cancelled()
        assert not caplog.records

    def test_a_task_that_exits_at_the_stop_does_not_cut_off_the_others(self):
        started, cleaned_up = threading.Event(), threading.Event()

        async def exits():
            try:
                await asyncio.sleep(60)
            finally:
                raise SystemExit(1)

        async def cleans_up():
            started.set()
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(0.1)
                cleaned_up.set()

        w = LoopWorker(concurrency=5, app=Mock(), index=0)
        w.start()
        w.submit(exits)
        w.submit(cleans_up)
        assert started.wait(timeout=5)
        w.stop()

        assert cleaned_up.is_set()
        assert w._loop.is_closed()

    def test_stop_is_idempotent(self):
        w = LoopWorker(concurrency=5, app=Mock(), index=0)
        w.start()
        w.stop()
        w.stop()

    def test_submit_runs_coroutine(self):
        app = Mock()
        w = LoopWorker(concurrency=5, app=app, index=0)
        w.start()
        try:
            result = []
            done = threading.Event()

            async def coro():
                result.append(42)
                done.set()

            w.submit(coro)
            assert done.wait(timeout=5)
            assert result == [42]
        finally:
            w.stop()

    def test_semaphore_limits_concurrency(self):
        app = Mock()
        concurrency_limit = 2
        w = LoopWorker(concurrency=concurrency_limit, app=app, index=0)
        w.start()
        try:
            threading.Event()
            max_concurrent = []
            current_count = [0]
            lock = threading.Lock()
            all_done = threading.Event()
            total = 4

            async def coro():
                with lock:
                    current_count[0] += 1
                    max_concurrent.append(current_count[0])
                await asyncio.sleep(0.1)
                with lock:
                    current_count[0] -= 1
                    if len(max_concurrent) >= total * 2 - 1:
                        # Approximation: we've recorded enough
                        pass

            done_count = [0]
            done_lock = threading.Lock()

            async def coro_with_done():
                with lock:
                    current_count[0] += 1
                    max_concurrent.append(current_count[0])
                await asyncio.sleep(0.1)
                with lock:
                    current_count[0] -= 1
                with done_lock:
                    done_count[0] += 1
                    if done_count[0] == total:
                        all_done.set()

            for _ in range(total):
                w.submit(coro_with_done)

            assert all_done.wait(timeout=5)
            # The max concurrent should never exceed the semaphore limit
            assert max(max_concurrent) <= concurrency_limit
        finally:
            w.stop()

    def test_active_count_tracking(self):
        app = Mock()
        w = LoopWorker(concurrency=10, app=app, index=0)
        w.start()
        try:
            started = threading.Event()
            release = threading.Event()

            async def coro():
                started.set()
                # Wait for release signal - poll since threading.Event
                # can't be awaited
                while not release.is_set():
                    await asyncio.sleep(0.01)

            w.submit(coro)
            assert started.wait(timeout=5)
            # While task is running, active_count should be >= 1
            assert w._active_count >= 1
            release.set()
            assert wait_until(lambda: w._active_count == 0)
        finally:
            w.stop()

    def test_a_job_discarded_before_its_first_step_frees_its_slot(self):
        w = LoopWorker(concurrency=10, app=Mock(), index=0)
        w.start()
        try:
            ran = []
            on_done = Mock(name="on_done")
            job = AsyncApplyResult(w, "job-id", on_done)
            job.discard()

            async def coro():
                ran.append(True)

            w.submit(coro, job=job)

            assert wait_until(lambda: on_done.called)
            assert wait_until(lambda: w._active_count == 0)
            assert ran == []
        finally:
            w.stop()


class test_TaskPool:
    def test_init_defaults(self):
        pool = TaskPool(10, app=Mock())
        assert pool._loop_worker_count == 1
        assert pool._loop_concurrency == 10
        assert pool._sync_worker_count == 1

    def test_init_custom(self):
        pool = TaskPool(10, app=Mock(), loop_workers=3, loop_concurrency=20, sync_workers=4)
        assert pool._loop_worker_count == 3
        assert pool._loop_concurrency == 20
        assert pool._sync_worker_count == 4

    def test_a_loop_without_a_slot_is_refused(self):
        with pytest.raises(ImproperlyConfigured, match="worker_loop_concurrency"):
            TaskPool(10, app=Mock(), loop_concurrency=0)

    def test_start_stop(self):
        app = Mock()
        pool = TaskPool(10, app=app, loop_workers=2, loop_concurrency=5, sync_workers=2)
        pool.on_start()
        try:
            assert len(pool._loop_workers) == 2
            assert pool._executor is not None
            for w in pool._loop_workers:
                assert w._loop.is_running()
                assert w._thread.is_alive()
        finally:
            pool.on_stop()
        assert len(pool._loop_workers) == 0
        assert pool._executor is None

    def test_least_loaded_dispatch(self):
        pool = TaskPool(10, app=Mock(), loop_workers=3)
        w0 = Mock(_active_count=5)
        w1 = Mock(_active_count=2)
        w2 = Mock(_active_count=8)
        pool._loop_workers = [w0, w1, w2]

        # Should pick w1 (lowest active count)
        assert pool._pick_loop_worker() is w1

        # After w1 gets more load, should pick w0
        w1._active_count = 7
        assert pool._pick_loop_worker() is w0

        w0._active_count = 3
        w1._active_count = 3
        w2._active_count = 3
        assert pool._pick_loop_worker() is w0

    def test_is_async_task(self):
        app = Mock()
        pool = TaskPool(10, app=app)

        # Async task
        async def async_run():
            pass

        task = Mock()
        task.run = async_run
        app.tasks.__getitem__ = Mock(return_value=task)
        assert pool._is_async_task(("my.task",))

        # Sync task
        def sync_run():
            pass

        task.run = sync_run
        assert not pool._is_async_task(("my.task",))

        # No args
        assert not pool._is_async_task(())

        # Unknown task
        app.tasks.__getitem__ = Mock(side_effect=KeyError)
        assert not pool._is_async_task(("unknown.task",))

    def test_sync_task_dispatch(self):
        app = Mock()
        pool = TaskPool(10, app=app, sync_workers=1)
        pool.on_start()
        try:
            result_holder = []
            done = threading.Event()

            def target(*args, **kwargs):
                result_holder.append("executed")
                done.set()
                return (0, "ok", 0.1)

            result = pool._apply_sync_task(
                target,
                ("my.task", "uuid", {}, b"body", None, None),
                {},
                callback=None,
                accept_callback=None,
            )
            assert isinstance(result, ApplyResult)
        finally:
            pool.on_stop()

    def test_get_info(self):
        app = Mock()
        pool = TaskPool(10, app=app, loop_workers=2, loop_concurrency=5, sync_workers=3)
        pool._loop_workers = [Mock(_active_count=1), Mock(_active_count=2)]
        info = pool._get_info()
        assert info["implementation"] == "asyncio+threads"
        assert info["max-concurrency"] == 13
        assert info["loop-workers"] == 2
        assert info["loop-concurrency"] == 5
        assert info["sync-workers"] == 3
        assert info["loop-active"] == [1, 2]


class test_async_task_with_a_plain_wrapper(AioPoolCase):
    def test_it_runs_on_the_loop(self):
        threads = []

        @self.app.task(name="aio.wrapped", shared=False)
        async def wrapped():
            threads.append(threading.current_thread())

        wrapped.run = Mock(side_effect=wrapped.run)
        pool = self.start_pool()
        rec = Recorder()

        self.apply(pool, "aio.wrapped", rec)

        assert rec.done.wait(10)
        assert threads == [pool._loop_workers[0]._thread]


class test_async_task_failures(AioPoolCase):
    def test_soft_time_limit_fails_the_task(self, caplog):
        @self.app.task(name="aio.soft_limit", shared=False)
        async def sleeper():
            await asyncio.sleep(30)

        pool = self.start_pool()
        rec = Recorder()
        with caplog.at_level(logging.ERROR):
            with collect_signal(signals.task_failure) as failures:
                task_id = self.apply(pool, "aio.soft_limit", rec, soft_timeout=0.2)
                assert rec.done.wait(10)

        failed, retval, _ = rec.result
        assert failed
        assert isinstance(retval.exception, SoftTimeLimitExceeded)
        assert self.meta(task_id)["status"] == states.FAILURE
        assert isinstance(self.meta(task_id)["result"], SoftTimeLimitExceeded)
        assert [f["task_id"] for f in failures] == [task_id]
        assert isinstance(failures[0]["exception"], SoftTimeLimitExceeded)
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        with pytest.raises(SoftTimeLimitExceeded):
            AsyncResult(task_id, app=self.app).get(timeout=5)

    def test_an_error_outside_the_tracer_goes_to_the_error_callback(self):
        @self.app.task(name="aio.escaping", shared=False)
        async def escaping():
            return 1

        async def broken_tracer(*args, **kwargs):
            raise RuntimeError("the result backend is gone")

        escaping.__async_trace__ = broken_tracer

        pool = self.start_pool()
        rec = Recorder()
        self.apply(pool, "aio.escaping", rec)
        assert rec.done.wait(10)
        assert rec.results == []
        assert isinstance(rec.failure, RuntimeError)

    def test_an_error_outside_the_tracer_fails_the_request(self, caplog):
        @self.app.task(name="aio.escaping_request", shared=False)
        async def escaping():
            return 1

        async def broken_tracer(*args, **kwargs):
            raise RuntimeError("the result backend is gone")

        escaping.__async_trace__ = broken_tracer

        pool = self.start_pool()
        message = self.TaskMessage("aio.escaping_request", args=(), kwargs={})
        req = Request(message, app=self.app, on_ack=Mock(), on_reject=Mock())
        reported = threading.Event()
        req.on_failure = report_when_done(req.on_failure, reported)
        with caplog.at_level(logging.ERROR):
            with collect_signal(signals.task_failure) as failures:
                req.execute_using_pool(pool)
                assert reported.wait(10)

        assert self.meta(req.id)["status"] == states.FAILURE
        assert isinstance(self.meta(req.id)["result"], RuntimeError)
        assert [f["task_id"] for f in failures] == [req.id]
        assert any("the result backend is gone" in r.getMessage() for r in caplog.records)

    def test_an_old_style_errback_is_sent(self):
        @self.app.task(name="aio.fails_with_errback", shared=False)
        async def fails_with_errback():
            raise ValueError("boom")

        @self.app.task(name="aio.old_style_errback", shared=False)
        def old_style_errback(task_id):
            pass

        pool = self.start_pool()
        rec = Recorder()
        task_id = uuid()
        with collect_signal(signals.after_task_publish) as published:
            request = {"errbacks": [old_style_errback.s()]}
            self.apply(pool, "aio.fails_with_errback", rec, task_id=task_id, request=request)
            assert rec.done.wait(10)

        assert isinstance(rec.result[1].exception, ValueError)
        assert isinstance(self.meta(task_id)["result"], ValueError)
        assert [(p["sender"], p["body"][0]) for p in published] == [("aio.old_style_errback", (task_id,))]

    @pytest.mark.parametrize("ending", ["hard limit", "reject", "exit", "outside the tracer"])
    def test_a_failure_the_request_stores_is_reported_off_the_loop(self, ending):
        errors = {"reject": Reject("no", requeue=False), "exit": SystemExit(3)}
        loops = []

        class LoopRecorder(Recorder):
            def _call(self, handler, *args, **kwargs):
                loops.append(asyncio._get_running_loop())
                handler(*args, **kwargs)

            def on_success(self, result):
                self._call(super().on_success, result)

            def on_failure(self, exc_info, **kwargs):
                self._call(super().on_failure, exc_info, **kwargs)

            def on_timeout(self, soft, timeout):
                self._call(super().on_timeout, soft, timeout)

        @self.app.task(name="aio.ends_badly", shared=False)
        async def ends_badly():
            if ending == "hard limit":
                await asyncio.sleep(30)
            raise errors[ending]

        async def broken_tracer(*args, **kwargs):
            raise RuntimeError("the result backend is gone")

        if ending == "outside the tracer":
            ends_badly.__async_trace__ = broken_tracer

        pool = self.start_pool()
        rec = LoopRecorder()
        self.apply(pool, "aio.ends_badly", rec, timeout=0.2 if ending == "hard limit" else None)
        assert rec.done.wait(10)
        assert loops == [None]


class test_async_task_termination(AioPoolCase):
    def _long_task(self, name, **options):
        """Register an async task that reports how it ended."""
        marks = {"started": threading.Event(), "cancelled": threading.Event(), "completed": threading.Event()}

        @self.app.task(name=name, shared=False, **options)
        async def long_one():
            marks["started"].set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                marks["cancelled"].set()
                raise
            marks["completed"].set()
            return "finished"

        return marks

    def test_terminate_job_cancels_the_running_coroutine(self):
        marks = self._long_task("aio.terminate_me")
        pool = self.start_pool()
        rec = Recorder()
        task_id = self.apply(pool, "aio.terminate_me", rec)
        assert marks["started"].wait(10)

        assert pool.terminate_job(task_id) is True

        assert rec.done.wait(10)
        assert marks["cancelled"].is_set()
        assert not marks["completed"].is_set()
        assert rec.results == []
        assert isinstance(rec.failure, Terminated)

    def test_revoked_task_is_not_overwritten_by_its_own_result(self):
        marks = self._long_task("aio.revoke_me")
        pool = self.start_pool()
        message = self.TaskMessage("aio.revoke_me", args=(), kwargs={})
        req = Request(message, app=self.app, on_ack=Mock(), on_reject=Mock())
        req.execute_using_pool(pool)
        assert marks["started"].wait(10)

        req.terminate(pool)

        assert marks["cancelled"].wait(10)
        assert wait_until(lambda: not pool._async_jobs)
        assert not marks["completed"].is_set()
        assert self.meta(req.id)["status"] == states.REVOKED

    def test_cancelling_on_connection_loss_stops_the_coroutine(self):
        marks = self._long_task("aio.cancel_me")
        pool = self.start_pool()
        message = self.TaskMessage("aio.cancel_me", args=(), kwargs={})
        req = Request(message, app=self.app, on_ack=Mock(), on_reject=Mock())
        req.execute_using_pool(pool)
        assert marks["started"].wait(10)

        req.cancel(pool)

        assert marks["cancelled"].wait(10)
        assert wait_until(lambda: not pool._async_jobs)
        assert not marks["completed"].is_set()
        assert self.meta(req.id)["status"] == states.FAILURE

    def test_cancelling_is_a_failure_not_a_revoke_when_the_pool_reports_first(self):
        # The pool reports the cancelled coroutine from its loop thread, here
        # while cancel() is still publishing its task-failed event.
        reported = threading.Event()

        def send(type, **fields):
            if type == "task-failed":
                reported.wait(10)

        marks = self._long_task("aio.cancel_me_slowly")
        pool = self.start_pool()
        message = self.TaskMessage("aio.cancel_me_slowly", args=(), kwargs={})
        eventer = Mock(enabled=True, send=Mock(side_effect=send))
        req = Request(message, app=self.app, on_ack=Mock(), on_reject=Mock(), eventer=eventer)
        req.on_failure = report_when_done(req.on_failure, reported)
        req.execute_using_pool(pool)
        assert marks["started"].wait(10)

        with collect_signal(signals.task_revoked) as revoked:
            req.cancel(pool)

        assert reported.is_set()
        assert revoked == []
        assert self.meta(req.id)["status"] == states.FAILURE

    def test_terminating_announces_the_revoke_once_when_the_pool_reports_first(self):
        # As above, with terminate() still publishing its task-revoked event.
        reported = threading.Event()
        revokes = []

        def send(type, **fields):
            if type == "task-revoked":
                revokes.append(fields)
                if len(revokes) == 1:
                    reported.wait(10)

        marks = self._long_task("aio.terminate_me_slowly")
        pool = self.start_pool()
        message = self.TaskMessage("aio.terminate_me_slowly", args=(), kwargs={})
        eventer = Mock(enabled=True, send=Mock(side_effect=send))
        req = Request(message, app=self.app, on_ack=Mock(), on_reject=Mock(), eventer=eventer)
        req.on_failure = report_when_done(req.on_failure, reported)
        req.execute_using_pool(pool)
        assert marks["started"].wait(10)

        req.terminate(pool)

        assert len(revokes) == 1

    def test_terminating_a_job_storing_its_result_leaves_it_to_finish(self):
        storing = threading.Event()

        @self.app.task(name="aio.finishes_while_revoked", shared=False)
        async def finishes_while_revoked():
            return "finished"

        backend_cls = type(self.app.backend)
        store = backend_cls.amark_as_done

        async def slow_store(backend, *args, **kwargs):
            storing.set()
            await asyncio.sleep(0.1)
            return await store(backend, *args, **kwargs)

        pool = self.start_pool()
        message = self.TaskMessage("aio.finishes_while_revoked", args=(), kwargs={})
        req = Request(message, app=self.app, on_ack=Mock(), on_reject=Mock())
        done = threading.Event()
        req.on_success = report_when_done(req.on_success, done)
        with patch.object(backend_cls, "amark_as_done", slow_store), collect_signal(signals.task_revoked) as revoked:
            req.execute_using_pool(pool)
            assert storing.wait(10)
            req.terminate(pool)
            assert done.wait(10)

        assert revoked == []
        assert self.meta(req.id)["status"] == states.SUCCESS


def revoke_by_id(req, pool):
    worker_state.revoked.add(req.id)


def revoke_by_stamp(req, pool):
    worker_state.revoked_stamps["tenant"] = ["acme"]


def revoke_with_terminate(req, pool):
    worker_state.revoked.add(req.id)
    req.terminate(pool)


def let_expire(req, pool):
    req.expires = datetime.now(UTC) - timedelta(seconds=1)


class test_tasks_waiting_in_the_pool(AioPoolCase):
    def setup_method(self):
        super().setup_method()
        self.release = threading.Event()

    def teardown_method(self):
        self.release.set()
        super().teardown_method()
        worker_state.revoked.clear()
        worker_state.revoked_stamps.clear()

    def _tasks(self, kind):
        ran = []
        started = threading.Event()

        def record(name):
            ran.append(name)
            started.set()

        @self.app.task(name="sync.recorded", shared=False)
        def recorded(name):
            record(name)
            if name == "blocker":
                self.release.wait(10)

        @self.app.task(name="async.recorded", shared=False)
        async def arecorded(name):
            record(name)
            while name == "blocker" and not self.release.is_set():
                await asyncio.sleep(0.01)

        return f"{kind}.recorded", ran, started

    @pytest.mark.parametrize("revoke", [revoke_by_id, revoke_by_stamp, revoke_with_terminate, let_expire])
    @pytest.mark.parametrize("kind", ["sync", "async"])
    def test_a_task_revoked_while_it_waits_never_runs(self, kind, revoke, caplog):
        gc.collect()
        caplog.clear()
        name, ran, started = self._tasks(kind)
        pool = self.start_pool(sync_workers=1, loop_concurrency=1)
        self.apply(pool, name, Recorder(), args=("blocker",))
        assert started.wait(10)
        message = self.TaskMessage(
            name, args=("held",), kwargs={}, stamped_headers=["tenant"], stamps={"tenant": "acme"}
        )
        req = Request(message, app=self.app, on_ack=Mock(), on_reject=Mock())
        storing_threads = []
        mark_as_revoked = type(req.task.backend).mark_as_revoked

        def store(*args, **kwargs):
            storing_threads.append(threading.current_thread())
            return mark_as_revoked(*args, **kwargs)

        with patch.object(type(req.task.backend), "mark_as_revoked", autospec=True, side_effect=store):
            with collect_signal(signals.task_revoked) as revoked:
                req.execute_using_pool(pool)
                worker_state.task_reserved(req)
                assert kind == "sync" or wait_until(lambda: req._apply_result()._task)
                revoke(req, pool)
                self.release.set()
                last = Recorder()
                self.apply(pool, name, last, args=("last",))
                assert last.done.wait(10)
                assert wait_until(lambda: self.meta(req.id)["status"] == states.REVOKED)

        assert ran == ["blocker", "last"]
        assert len(revoked) == 1
        assert revoked[0]["expired"] is (revoke is let_expire)
        req.on_ack.assert_called_once()
        assert req not in worker_state.reserved_requests
        assert not {worker._thread for worker in pool._loop_workers} & set(storing_threads)
        gc.collect()
        assert "never retrieved" not in caplog.text


class test_sync_task_termination(AioPoolCase):
    def setup_method(self):
        super().setup_method()
        self.release = threading.Event()

    def teardown_method(self):
        self.release.set()
        super().teardown_method()

    def _busy_task(self, name, **options):
        marks = {"started": threading.Event(), "completed": threading.Event()}

        @self.app.task(name=name, shared=False, **options)
        def busy():
            marks["started"].set()
            while not self.release.is_set():
                time.sleep(0.01)
            marks["completed"].set()
            return "finished"

        return marks

    def _request(self, name, on_ack=None, on_reject=None):
        message = self.TaskMessage(name, args=(), kwargs={})
        req = Request(message, app=self.app, on_ack=on_ack or Mock(), on_reject=on_reject or Mock())
        reported = threading.Event()
        req.on_failure = report_when_done(req.on_failure, reported)
        return req, reported

    def test_terminating_a_running_task_revokes_it(self):
        marks = self._busy_task("sync.terminate_me")
        pool = self.start_pool(sync_workers=1)
        req, reported = self._request("sync.terminate_me")
        req.execute_using_pool(pool)
        assert marks["started"].wait(10)

        with collect_signal(signals.task_failure) as failures, collect_signal(signals.task_revoked) as revoked:
            req.terminate(pool)
            assert reported.wait(10)

        assert not marks["completed"].is_set()
        assert failures == []
        assert len(revoked) == 1
        assert self.meta(req.id)["status"] == states.REVOKED

    def test_cancelling_a_running_task_fails_it(self):
        marks = self._busy_task("sync.cancel_me")
        pool = self.start_pool(sync_workers=1)
        req, reported = self._request("sync.cancel_me")
        req.execute_using_pool(pool)
        assert marks["started"].wait(10)

        with collect_signal(signals.task_revoked) as revoked:
            req.cancel(pool)
            assert reported.wait(10)

        assert not marks["completed"].is_set()
        assert revoked == []
        assert self.meta(req.id)["status"] == states.FAILURE

    def test_cancelling_an_acks_late_task_leaves_its_message_for_redelivery(self):
        marks = self._busy_task("sync.redeliver_me", acks_late=True)
        pool = self.start_pool(sync_workers=1)
        on_ack, on_reject = Mock(name="on_ack"), Mock(name="on_reject")
        req, reported = self._request("sync.redeliver_me", on_ack=on_ack, on_reject=on_reject)
        req.execute_using_pool(pool)
        assert marks["started"].wait(10)

        req.cancel(pool, emit_retry=False)

        assert reported.wait(10)
        assert not marks["completed"].is_set()
        on_ack.assert_not_called()
        on_reject.assert_not_called()
        assert self.meta(req.id)["status"] == states.PENDING

    def test_a_cancel_that_spares_threads_lets_the_task_finish(self):
        marks = self._busy_task("sync.outlives_the_cancel")
        pool = self.start_pool(sync_workers=1)
        req, _ = self._request("sync.outlives_the_cancel")
        done = threading.Event()
        req.on_success = report_when_done(req.on_success, done)
        req.execute_using_pool(pool)
        assert marks["started"].wait(10)

        req.cancel(pool, interrupt_thread=False)
        self.release.set()

        assert done.wait(10)
        assert marks["completed"].is_set()
        assert self.meta(req.id)["status"] == states.SUCCESS

    def test_a_task_terminated_before_it_starts_never_runs(self):
        marks = self._busy_task("sync.terminated_early")
        pool = self.start_pool(sync_workers=1)
        req, reported = self._request("sync.terminated_early")

        req.terminate(pool)
        req.execute_using_pool(pool)

        assert reported.wait(10)
        assert not marks["started"].is_set()
        assert self.meta(req.id)["status"] == states.REVOKED

    def test_a_task_that_swallows_the_termination_is_still_stopped(self):
        started = threading.Event()

        @self.app.task(name="sync.swallows_it", shared=False)
        def swallows_it():
            started.set()
            try:
                while not self.release.is_set():
                    time.sleep(0.01)
            except BaseException:
                pass
            return "swallowed"

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        task_id = self.apply(pool, "sync.swallows_it", rec)
        assert started.wait(10)

        assert pool.terminate_job(task_id) is True

        assert rec.done.wait(10)
        assert rec.results == []
        assert isinstance(rec.failure, Terminated)

    def test_terminating_a_task_storing_its_result_leaves_it_to_finish(self):
        storing = threading.Event()

        @self.app.task(name="sync.finishes_while_revoked", shared=False)
        def finishes_while_revoked():
            return "finished"

        backend_cls = type(self.app.backend)
        store = backend_cls.mark_as_done

        def slow_store(backend, *args, **kwargs):
            storing.set()
            for _ in range(10):
                time.sleep(0.01)
            return store(backend, *args, **kwargs)

        pool = self.start_pool(sync_workers=1)
        req, _ = self._request("sync.finishes_while_revoked")
        done = threading.Event()
        req.on_success = report_when_done(req.on_success, done)
        with patch.object(backend_cls, "mark_as_done", slow_store), collect_signal(signals.task_revoked) as revoked:
            req.execute_using_pool(pool)
            assert storing.wait(10)
            req.terminate(pool)
            assert done.wait(10)

        assert revoked == []
        assert self.meta(req.id)["status"] == states.SUCCESS

    @pytest.mark.parametrize("caught", [False, True])
    def test_a_lock_that_an_interrupt_left_held_is_released(self, caught):
        lock, held = threading.RLock(), threading.Event()

        def hold():
            lock.acquire()
            held.set()
            while not self.release.is_set():
                time.sleep(0.01)

        @self.app.task(name="sync.holds_a_lock", shared=False)
        def holds_a_lock():
            try:
                hold()
            except SoftTimeLimitExceeded as exc:
                raise KeyError("gave up") from exc

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        task_id = self.apply(pool, "sync.holds_a_lock", rec, soft_timeout=0.1 if caught else None)
        assert held.wait(10)

        assert caught or pool.terminate_job(task_id)

        assert rec.done.wait(10)
        assert lock.acquire(timeout=5)
        lock.release()

    def test_a_lock_that_a_hook_holds_is_left_to_the_hook(self):
        lock, released = threading.RLock(), []

        def acquire(task, *args):
            lock.acquire()

        def release(task, *args):
            lock.release()
            released.append(True)

        @self.app.task(name="sync.runs_under_a_lock", shared=False, before_start=acquire, after_return=release)
        def runs_under_a_lock():
            assert lock._is_owned()
            wait()

        def wait():
            while not self.release.is_set():
                time.sleep(0.01)

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        self.apply(pool, "sync.runs_under_a_lock", rec, soft_timeout=0.1)

        assert rec.done.wait(10)
        assert isinstance(rec.result[1].exception, SoftTimeLimitExceeded)
        assert released == [True]

    def test_the_search_for_left_locks_runs_no_code_of_the_task(self):
        evaluated = []

        class Unusual:
            __dict__ = property(lambda self: evaluated.append("dict"))

        @self.app.task(name="sync.has_unusual_variables", shared=False)
        def has_unusual_variables():
            lazy, unusual = Proxy(lambda: evaluated.append("proxy")), Unusual()
            while not self.release.is_set():
                time.sleep(0.01)
            return lazy, unusual

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        self.apply(pool, "sync.has_unusual_variables", rec, soft_timeout=0.1)

        assert rec.done.wait(10)
        assert isinstance(rec.result[1].exception, SoftTimeLimitExceeded)
        assert evaluated == []

    def test_a_logging_lock_that_a_caught_soft_limit_left_held_is_released(self):
        handler = logging.StreamHandler()

        @self.app.task(name="sync.holds_a_logging_lock", shared=False)
        def holds_a_logging_lock():
            try:
                handler.lock.acquire()
                while not self.release.is_set():
                    time.sleep(0.01)
            except SoftTimeLimitExceeded:
                return "gave up"

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        self.apply(pool, "sync.holds_a_logging_lock", rec, soft_timeout=0.1)

        assert rec.done.wait(10)
        assert rec.result[0] == 0
        assert handler.lock.acquire(timeout=5)
        handler.lock.release()

    def test_the_thread_runs_the_next_task_after_a_termination(self):
        marks = self._busy_task("sync.terminated_first")

        @self.app.task(name="sync.runs_next", shared=False)
        def runs_next():
            return "ok"

        pool = self.start_pool(sync_workers=1)
        first = Recorder()
        task_id = self.apply(pool, "sync.terminated_first", first)
        assert marks["started"].wait(10)

        assert pool.terminate_job(task_id) is True
        assert first.done.wait(10)
        assert isinstance(first.failure, Terminated)
        assert wait_until(lambda: not pool._active_futures)
        assert pool.terminate_job(task_id) is False

        second = Recorder()
        next_id = self.apply(pool, "sync.runs_next", second)
        assert second.done.wait(10)
        assert second.result[0] == 0
        assert self.meta(next_id)["result"] == "ok"


class test_trace_of_a_closed_loop:
    def test_ends_without_a_report(self):
        @types.coroutine
        def tracer(*args):
            yield

        traced = TaskPool._trace(tracer, "id", (), {}, {})
        traced.send(None)

        traced.close()


class test_async_task_time_limits(AioPoolCase):
    def test_a_hard_limit_still_fires_after_a_soft_one(self):
        soft_seen = threading.Event()

        @self.app.task(name="aio.stubborn", shared=False)
        async def stubborn():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                soft_seen.set()
            await asyncio.sleep(30)

        pool = self.start_pool()
        rec = Recorder()
        self.apply(pool, "aio.stubborn", rec, soft_timeout=0.2, timeout=0.6)

        assert rec.done.wait(10)
        assert soft_seen.is_set()
        assert rec.timeouts == [(False, 0.6)]
        assert rec.results == []
        assert rec.failures == []

    def test_no_limit_lands_while_the_result_is_stored(self):
        @self.app.task(name="aio.stores_slowly", shared=False)
        async def stores_slowly():
            return "ok"

        backend_cls = type(self.app.backend)
        store = backend_cls.amark_as_done

        async def slow_store(backend, *args, **kwargs):
            await asyncio.sleep(0.5)
            return await store(backend, *args, **kwargs)

        pool = self.start_pool()
        rec = Recorder()
        with patch.object(backend_cls, "amark_as_done", slow_store):
            task_id = self.apply(pool, "aio.stores_slowly", rec, soft_timeout=0.2, timeout=0.3)
            assert rec.done.wait(10)

        assert rec.result[0] == 0
        assert rec.timeouts == []
        assert self.meta(task_id)["status"] == states.SUCCESS

    def test_a_limit_passing_during_the_errbacks_does_not_fail_the_task_again(self):
        called = []

        @self.app.task(name="aio.fails_in_time", shared=False)
        async def fails_in_time():
            raise ValueError("boom")

        @self.app.task(name="aio.slow_errback", shared=False)
        def slow_errback(request, exc, traceback):
            called.append(exc)
            time.sleep(1.5)

        pool = self.start_pool()
        rec = Recorder()
        request = {"errbacks": [slow_errback.s()]}
        task_id = self.apply(pool, "aio.fails_in_time", rec, request=request, timeout=1.0)
        assert rec.done.wait(10)

        assert wait_until(lambda: not pool._async_jobs)
        assert isinstance(rec.result[1].exception, ValueError)
        assert (rec.failures, rec.timeouts) == ([], [])
        assert [type(exc) for exc in called] == [ValueError]
        assert isinstance(self.meta(task_id)["result"], ValueError)


class test_async_task_shutdown(AioPoolCase):
    def test_a_job_storing_its_result_is_left_to_finish(self):
        storing = threading.Event()

        @self.app.task(name="aio.finishes_at_shutdown", shared=False)
        async def finishes_at_shutdown():
            return "finished"

        backend_cls = type(self.app.backend)
        store = backend_cls.amark_as_done

        async def slow_store(backend, *args, **kwargs):
            storing.set()
            await asyncio.sleep(0.1)
            return await store(backend, *args, **kwargs)

        pool = self.start_pool()
        rec = Recorder()
        with patch.object(backend_cls, "amark_as_done", slow_store):
            task_id = self.apply(pool, "aio.finishes_at_shutdown", rec)
            assert storing.wait(10)

            pool.stop()

        assert rec.failures == []
        assert len(rec.results) == 1
        assert self.meta(task_id)["status"] == states.SUCCESS

    def test_a_job_running_errbacks_longer_than_the_cancel_grace_is_left_to_finish(self):
        running = threading.Event()

        @self.app.task(name="aio.fails_at_shutdown", shared=False)
        async def fails_at_shutdown():
            raise ValueError("boom")

        @self.app.task(name="aio.errback_at_shutdown", shared=False)
        def errback_at_shutdown(request, exc, traceback):
            running.set()
            time.sleep(0.8)

        pool = self.start_pool()
        rec = Recorder()
        self.apply(pool, "aio.fails_at_shutdown", rec, request={"errbacks": [errback_at_shutdown.s()]})
        assert running.wait(10)

        pool.stop()

        assert rec.failures == []
        assert isinstance(rec.result[1].exception, ValueError)

    def test_a_job_still_running_its_body_is_cancelled(self):
        started, cancelled = threading.Event(), threading.Event()

        @self.app.task(name="aio.runs_into_shutdown", shared=False)
        async def runs_into_shutdown():
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        pool = self.start_pool()
        rec = Recorder()
        self.apply(pool, "aio.runs_into_shutdown", rec)
        assert started.wait(10)

        pool.stop()

        assert cancelled.is_set()
        assert isinstance(rec.failure, Terminated)

    def _cleanup_task(self, name, seconds):
        marks = {mark: threading.Event() for mark in ("started", "cleaning_up", "cleaned_up")}

        @self.app.task(name=name, shared=False)
        async def cleans_up():
            marks["started"].set()
            try:
                await asyncio.sleep(30)
            finally:
                marks["cleaning_up"].set()
                await asyncio.sleep(seconds)
                marks["cleaned_up"].set()

        return marks

    def test_a_cancelled_job_finishes_its_cleanup(self):
        marks = self._cleanup_task("aio.cleans_up", 0.05)
        pool = self.start_pool()
        rec = Recorder()
        task_id = self.apply(pool, "aio.cleans_up", rec)
        assert marks["started"].wait(10)

        assert pool.terminate_job(task_id)
        assert marks["cleaning_up"].wait(10)
        pool.stop()

        assert marks["cleaned_up"].is_set()
        assert isinstance(rec.failure, Terminated)

    def test_a_cleanup_that_takes_too_long_is_cut_off_and_reported_cancelled(self):
        marks = self._cleanup_task("aio.cleans_up_slowly", 30)
        pool = self.start_pool()
        rec = Recorder()
        task_id = self.apply(pool, "aio.cleans_up_slowly", rec)
        assert marks["started"].wait(10)

        assert pool.terminate_job(task_id)
        assert marks["cleaning_up"].wait(10)
        with patch("celery.concurrency.aio._CLEANUP_GRACE", 0.1):
            pool.stop()
        gc.collect()

        assert not marks["cleaned_up"].is_set()
        assert isinstance(rec.failure, Terminated)

    def test_a_job_that_catches_every_cancel_is_reported_cancelled(self, caplog):
        started = threading.Event()

        @self.app.task(name="aio.catches_every_cancel", shared=False)
        async def catches_every_cancel():
            started.set()
            while True:
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    pass

        pool = self.start_pool()
        rec = Recorder()
        self.apply(pool, "aio.catches_every_cancel", rec)
        assert started.wait(10)

        with patch("celery.concurrency.aio._CLEANUP_GRACE", 0.1):
            pool.stop()
        gc.collect()

        assert isinstance(rec.failure, Terminated)
        assert not [record for record in caplog.records if record.name == "asyncio"]

    def test_the_stop_leaves_a_blocking_call_of_a_cancelled_job_behind(self):
        started, release = threading.Event(), threading.Event()

        def block():
            started.set()
            release.wait(10)

        @self.app.task(name="aio.blocks_a_thread", shared=False)
        async def blocks_a_thread():
            await asyncio.to_thread(block)

        pool = self.start_pool()
        pool.stuck_thread_grace = 0.1
        rec = Recorder()
        self.apply(pool, "aio.blocks_a_thread", rec)
        assert started.wait(10)
        try:
            pool.stop()

            assert isinstance(rec.failure, Terminated)
            assert pool.stuck_threads == 1
            assert not pool.sync_threads_all_stuck
        finally:
            release.set()
        assert wait_until(lambda: pool.stuck_threads == 0)

    def test_a_report_that_outlasts_the_stop_of_its_loop_arrives(self):
        failing, release = threading.Event(), threading.Event()

        def fail_slowly(task, *args):
            failing.set()
            release.wait(10)

        @self.app.task(name="aio.fails_slowly", shared=False, on_failure=fail_slowly)
        async def fails_slowly():
            raise KeyError("boom")

        pool = self.start_pool()
        pool.stuck_thread_grace = 0.1
        loop_worker = pool._loop_workers[0]
        rec = Recorder()
        self.apply(pool, "aio.fails_slowly", rec)
        assert failing.wait(10)
        try:
            with patch.object(loop_worker, "stop"):
                pool.stop()
            release.set()

            assert rec.done.wait(10)
            assert isinstance(rec.result[1].exception, KeyError)
        finally:
            release.set()
            loop_worker.stop()

    @pytest.mark.parametrize("error", [None, OSError("rollback failed")])
    def test_a_cancelled_job_does_not_report_how_its_body_ends(self, error):
        started = threading.Event()

        @self.app.task(name="aio.outlives_its_cancel", shared=False)
        async def outlives_its_cancel():
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(0.01)
            if error is not None:
                raise error
            return "finished"

        pool = self.start_pool()
        rec = Recorder()
        task_id = self.apply(pool, "aio.outlives_its_cancel", rec)
        assert started.wait(10)

        assert pool.terminate_job(task_id)
        pool.stop()

        assert isinstance(rec.failure, Terminated)
        assert rec.results == []
        assert self.meta(task_id)["status"] == states.PENDING


class test_flush(AioPoolCase):
    def test_async_jobs_that_have_not_started_are_dropped(self):
        release = threading.Event()
        started = []

        @self.app.task(name="aio.holds_the_slot", shared=False)
        async def holds_the_slot():
            started.append("first")
            while not release.is_set():
                await asyncio.sleep(0.01)
            return "first"

        @self.app.task(name="aio.waits_for_the_slot", shared=False)
        async def waits_for_the_slot():
            started.append("second")
            return "second"

        pool = self.start_pool(loop_workers=1, loop_concurrency=1)
        first, second = Recorder(), Recorder()
        self.apply(pool, "aio.holds_the_slot", first)
        assert wait_until(lambda: started == ["first"])
        self.apply(pool, "aio.waits_for_the_slot", second)

        pool.flush()
        release.set()

        assert first.done.wait(10)
        assert wait_until(lambda: not pool._async_jobs)
        assert wait_until(lambda: pool._loop_workers[0]._active_count == 0)
        assert started == ["first"]
        assert len(first.results) == 1
        assert (second.accepted, second.results, second.failures) == ([], [], [])

    def test_sync_jobs_that_have_not_started_are_dropped(self):
        release = threading.Event()
        started = []

        @self.app.task(name="aio.holds_the_thread", shared=False)
        def holds_the_thread():
            started.append("first")
            release.wait(10)
            return "first"

        @self.app.task(name="aio.waits_for_the_thread", shared=False)
        def waits_for_the_thread():
            started.append("second")
            return "second"

        pool = self.start_pool(sync_workers=1)
        first, second = Recorder(), Recorder()
        self.apply(pool, "aio.holds_the_thread", first)
        assert wait_until(lambda: started == ["first"])
        self.apply(pool, "aio.waits_for_the_thread", second)

        pool.flush()
        release.set()

        assert first.done.wait(10)
        assert wait_until(lambda: not pool._active_futures)
        assert started == ["first"]
        assert len(first.results) == 1
        assert (second.accepted, second.results, second.failures) == ([], [], [])


class test_async_task_exits(AioPoolCase):
    @pytest.mark.parametrize("in_child", [False, True])
    @pytest.mark.parametrize(
        ("exc_type", "reported"),
        [
            (SystemExit, WorkerLostError),
            (KeyboardInterrupt, WorkerLostError),
            (CustomBaseException, WorkerLostError),
            (asyncio.CancelledError, TaskError),
        ],
    )
    def test_a_task_exiting_leaves_its_loop_worker_running(self, exc_type, reported, in_child):
        async def leave():
            raise exc_type("from the task")

        @self.app.task(name="aio.exiting", shared=False)
        async def exiting():
            await (asyncio.gather(leave()) if in_child else leave())

        @self.app.task(name="aio.after_the_exit", shared=False)
        async def after_the_exit():
            return "ran"

        pool = self.start_pool()
        rec = Recorder()
        self.apply(pool, "aio.exiting", rec)
        assert rec.done.wait(10)
        assert type(rec.failure) is reported
        assert pool._loop_workers[0]._thread.is_alive()

        after = Recorder()
        task_id = self.apply(pool, "aio.after_the_exit", after)
        assert after.done.wait(10)
        assert self.meta(task_id)["status"] == states.SUCCESS
        assert self.meta(task_id)["result"] == "ran"

    @pytest.mark.parametrize(
        ("exc", "flag", "expected"),
        [
            (WorkerShutdown(3), "should_stop", 3),
            (WorkerTerminate(2), "should_terminate", 2),
        ],
    )
    def test_a_shutdown_request_reaches_the_worker(self, exc, flag, expected):
        @self.app.task(name="aio.asks_for_shutdown", shared=False)
        async def asks_for_shutdown():
            raise exc

        pool = self.start_pool()
        rec = Recorder()
        try:
            self.apply(pool, "aio.asks_for_shutdown", rec)
            assert rec.done.wait(10)
            assert getattr(worker_state, flag) == expected
            assert isinstance(rec.failure, WorkerLostError)
            assert pool._loop_workers[0]._thread.is_alive()
        finally:
            worker_state.should_stop = None
            worker_state.should_terminate = None

    @pytest.mark.parametrize(
        ("exc", "expected_stop"),
        [(SystemExit(), None), (WorkerShutdown(3), 3), (CustomBaseException(), None), (MemoryError(), None)],
    )
    def test_a_task_exiting_after_it_succeeded_is_reported_as_succeeded(self, exc, expected_stop):
        def exit_on_success(self, retval, task_id, args, kwargs):
            raise exc

        @self.app.task(name="aio.exits_after_success", shared=False, on_success=exit_on_success)
        async def exits_after_success():
            return "done"

        pool = self.start_pool()
        rec = Recorder()
        try:
            task_id = self.apply(pool, "aio.exits_after_success", rec)
            assert rec.done.wait(10)
            assert rec.failures == []
            assert rec.result[:2] == (0, "'done'")
            assert self.meta(task_id)["status"] == states.SUCCESS
            assert worker_state.should_stop == expected_stop
        finally:
            worker_state.should_stop = None

    def test_a_reject_after_the_success_still_decides_over_the_message(self):
        def reject(self, retval, task_id, args, kwargs):
            raise Reject("put it back", requeue=True)

        @self.app.task(name="aio.rejects_after_success", shared=False, on_success=reject)
        async def rejects_after_success():
            return "done"

        pool = self.start_pool()
        rec = Recorder()
        self.apply(pool, "aio.rejects_after_success", rec)
        assert rec.done.wait(10)
        assert isinstance(rec.failure, Reject)
        assert rec.results == []

    @pytest.mark.parametrize(
        ("handler", "error", "state"),
        [("on_failure", KeyError("boom"), states.FAILURE), ("on_retry", Retry(), states.RETRY)],
    )
    def test_a_task_exiting_after_its_failure_is_stored_is_reported_with_it(self, handler, error, state):
        def exit_from_handler(self, *args):
            raise WorkerShutdown(3)

        @self.app.task(name="aio.exits_after_failure", shared=False, **{handler: exit_from_handler})
        async def exits_after_failure():
            raise error

        pool = self.start_pool()
        rec = Recorder()
        try:
            task_id = self.apply(pool, "aio.exits_after_failure", rec)
            assert rec.done.wait(10)
            assert rec.failures == []
            failed, einfo, _ = rec.result
            assert failed
            assert type(einfo.exception) is type(error)
            assert self.meta(task_id)["status"] == state
            assert worker_state.should_stop == 3
        finally:
            worker_state.should_stop = None


class test_sync_task_exits(AioPoolCase):
    @pytest.mark.parametrize("is_async", [False, True])
    def test_a_cancelled_error_of_the_task_fails_it_for_good(self, is_async):
        def cancels():
            raise asyncio.CancelledError("from a library")

        async def cancels_on_the_loop():
            cancels()

        options = {"name": "aio.cancels", "shared": False, "acks_late": True, "reject_on_worker_lost": True}
        self.app.task(cancels_on_the_loop if is_async else cancels, **options)

        pool = self.start_pool(sync_workers=1)
        message = self.TaskMessage("aio.cancels", args=(), kwargs={})
        req = Request(message, app=self.app, on_ack=Mock(), on_reject=Mock())
        reported = threading.Event()
        req.on_failure = report_when_done(req.on_failure, reported)
        req.execute_using_pool(pool)
        assert reported.wait(10)

        req._on_ack.assert_called_once()
        req._on_reject.assert_not_called()
        assert self.meta(req.id)["status"] == states.FAILURE
        assert type(self.meta(req.id)["result"]) is TaskError
        assert "from a library" in str(self.meta(req.id)["result"])

    @pytest.mark.parametrize("exc_type", [SystemExit, KeyboardInterrupt, CustomBaseException])
    def test_a_task_exiting_is_reported_as_worker_lost(self, exc_type):
        @self.app.task(name="sync.exiting", shared=False)
        def exiting():
            raise exc_type("from the task")

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        self.apply(pool, "sync.exiting", rec)
        assert rec.done.wait(10)
        assert isinstance(rec.failure, WorkerLostError)
        assert rec.results == []

    @pytest.mark.parametrize(
        ("exc", "expected_stop"), [(SystemExit(), None), (WorkerShutdown(3), 3), (CustomBaseException(), None)]
    )
    def test_a_task_exiting_after_it_succeeded_is_reported_as_succeeded(self, exc, expected_stop):
        def exit_on_success(self, retval, task_id, args, kwargs):
            raise exc

        @self.app.task(name="sync.exits_after_success", shared=False, on_success=exit_on_success)
        def exits_after_success():
            return "done"

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        try:
            task_id = self.apply(pool, "sync.exits_after_success", rec)
            assert rec.done.wait(10)
            assert rec.failures == []
            assert rec.result[:2] == (0, "'done'")
            assert self.meta(task_id)["status"] == states.SUCCESS
            assert worker_state.should_stop == expected_stop
        finally:
            worker_state.should_stop = None

    def test_a_task_out_of_memory_after_it_succeeded_is_reported_as_succeeded(self):
        def exhaust_the_memory(self, retval, task_id, args, kwargs):
            raise MemoryError

        @self.app.task(name="sync.exhausts_the_memory", shared=False, on_success=exhaust_the_memory)
        def exhausts_the_memory():
            return "done"

        exhausts_the_memory.__trace__ = build_tracer(exhausts_the_memory.name, exhausts_the_memory, app=self.app)
        worker_trace = partial(fast_trace_task, _loc=(self.app.tasks, None, "testhost"))

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        self.apply(pool, "sync.exhausts_the_memory", rec, target=worker_trace)
        assert rec.done.wait(10)
        assert rec.failures == []
        assert rec.result[:2] == (0, "'done'")

    @pytest.mark.parametrize(
        ("handler", "error", "state"),
        [("on_failure", KeyError("boom"), states.FAILURE), ("on_retry", Retry(), states.RETRY)],
    )
    def test_a_task_exiting_after_its_failure_is_stored_is_reported_with_it(self, handler, error, state):
        def exit_from_handler(self, *args):
            raise WorkerShutdown(3)

        @self.app.task(name="sync.exits_after_failure", shared=False, **{handler: exit_from_handler})
        def exits_after_failure():
            raise error

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        try:
            task_id = self.apply(pool, "sync.exits_after_failure", rec)
            assert rec.done.wait(10)
            assert rec.failures == []
            failed, einfo, _ = rec.result
            assert failed
            assert type(einfo.exception) is type(error)
            assert self.meta(task_id)["status"] == state
            assert worker_state.should_stop == 3
        finally:
            worker_state.should_stop = None


class test_sync_task_time_limits(AioPoolCase):
    def test_a_soft_limit_is_raised_inside_the_task(self):
        @self.app.task(name="sync.soft_limit", shared=False)
        def sleeper():
            for _ in range(3000):
                time.sleep(0.01)

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        task_id = self.apply(pool, "sync.soft_limit", rec, soft_timeout=0.2)

        assert rec.done.wait(10)
        failed, retval, _ = rec.result
        assert failed
        assert isinstance(retval.exception, SoftTimeLimitExceeded)
        assert self.meta(task_id)["status"] == states.FAILURE

    def test_a_hard_limit_is_reported_for_a_stuck_task(self):
        release = threading.Event()

        @self.app.task(name="sync.hard_limit", shared=False)
        def stuck():
            release.wait(10)

        pool = self.start_pool(sync_workers=1)
        pool.stuck_thread_grace = 0.1
        rec = Recorder()
        self.apply(pool, "sync.hard_limit", rec, timeout=0.3)
        try:
            assert rec.done.wait(10)
            assert rec.timeouts == [(False, 0.3)]
            assert wait_until(lambda: pool._stuck_thread_count == 1)
        finally:
            release.set()
        assert wait_until(lambda: not pool._active_futures)
        assert rec.results == []
        assert rec.failures == []

    def test_a_hard_limit_stops_a_task_running_python_code(self):
        completed = threading.Event()

        @self.app.task(name="sync.runs_past_its_limit", shared=False)
        def runs_past_its_limit():
            for _ in range(3000):
                time.sleep(0.01)
            completed.set()

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        self.apply(pool, "sync.runs_past_its_limit", rec, timeout=0.3)

        assert rec.done.wait(10)
        assert rec.timeouts == [(False, 0.3)]
        assert wait_until(lambda: not pool._active_futures)
        assert not completed.is_set()
        assert pool._stuck_thread_count == 0
        assert rec.results == []
        assert rec.failures == []

    def test_no_limit_lands_while_the_result_is_stored(self):
        @self.app.task(name="sync.stores_slowly", shared=False)
        def stores_slowly():
            return "ok"

        backend_cls = type(self.app.backend)
        store = backend_cls.mark_as_done
        stuck = []

        def slow_store(backend, *args, **kwargs):
            for _ in range(50):
                time.sleep(0.01)
            stuck.append(pool.stuck_threads)
            return store(backend, *args, **kwargs)

        pool = self.start_pool(sync_workers=1)
        pool.stuck_thread_grace = 0.05
        rec = Recorder()
        with patch.object(backend_cls, "mark_as_done", slow_store):
            task_id = self.apply(pool, "sync.stores_slowly", rec, soft_timeout=0.2, timeout=0.3)
            assert rec.done.wait(10)

        assert rec.result[0] == 0
        assert rec.timeouts == []
        assert stuck == [0]
        assert self.meta(task_id)["status"] == states.SUCCESS

    def test_a_soft_limit_does_not_land_in_the_next_task(self):
        @self.app.task(name="sync.slow_one", shared=False)
        def slow_one():
            for _ in range(3000):
                time.sleep(0.01)

        @self.app.task(name="sync.quick_one", shared=False)
        def quick_one():
            return "ok"

        pool = self.start_pool(sync_workers=1)
        first = Recorder()
        self.apply(pool, "sync.slow_one", first, soft_timeout=0.2)
        assert first.done.wait(10)

        second = Recorder()
        task_id = self.apply(pool, "sync.quick_one", second)
        assert second.done.wait(10)
        assert second.result[0] == 0
        assert self.meta(task_id)["status"] == states.SUCCESS
        assert self.meta(task_id)["result"] == "ok"

    @pytest.mark.parametrize("limit", ["soft_timeout", "timeout"])
    def test_a_queued_task_is_timed_from_when_it_starts(self, limit):
        release = threading.Event()

        @self.app.task(name="sync.holds_the_thread", shared=False)
        def holds_the_thread():
            release.wait(10)

        @self.app.task(name="sync.queued_behind_it", shared=False)
        def queued_behind_it():
            for _ in range(5):
                time.sleep(0.01)
            return "ok"

        pool = self.start_pool(sync_workers=1)
        second = Recorder()
        try:
            self.apply(pool, "sync.holds_the_thread", Recorder())
            task_id = self.apply(pool, "sync.queued_behind_it", second, **{limit: 0.3})
            assert not second.done.wait(0.6)
        finally:
            release.set()

        assert second.done.wait(10)
        assert second.timeouts == []
        assert second.result[0] == 0
        assert self.meta(task_id)["result"] == "ok"
        assert pool._stuck_thread_count == 0


class test_sync_threads_all_stuck(AioPoolCase):
    @pytest.mark.parametrize(("sync_workers", "all_stuck"), [(1, True), (2, False)])
    def test_tells_whether_a_queued_sync_task_can_start(self, sync_workers, all_stuck):
        release = threading.Event()

        @self.app.task(name="sync.stuck_on_a_thread", shared=False)
        def stuck_on_a_thread():
            release.wait(10)

        pool = self.start_pool(sync_workers=sync_workers)
        pool.stuck_thread_grace = 0.1
        rec = Recorder()
        assert not pool.sync_threads_all_stuck
        self.apply(pool, "sync.stuck_on_a_thread", rec, timeout=0.2)
        try:
            assert rec.done.wait(10)
            assert wait_until(lambda: pool.stuck_threads == 1)
            assert pool.sync_threads_all_stuck is all_stuck
        finally:
            release.set()
        assert wait_until(lambda: pool.stuck_threads == 0)
        assert not pool.sync_threads_all_stuck


class test_sync_task_stop(AioPoolCase):
    def test_the_stop_waits_for_a_running_task_to_report(self):
        started = threading.Event()

        @self.app.task(name="sync.running_at_the_stop", shared=False)
        def running_at_the_stop():
            started.set()
            time.sleep(0.3)
            return "done"

        pool = self.start_pool(sync_workers=1)
        rec = Recorder()
        task_id = self.apply(pool, "sync.running_at_the_stop", rec)
        assert started.wait(10)

        pool.stop()

        assert rec.result[0] == 0
        assert self.meta(task_id)["result"] == "done"

    def test_the_stop_leaves_a_stuck_task_behind(self):
        release = threading.Event()

        @self.app.task(name="sync.stuck_at_the_stop", shared=False)
        def stuck_at_the_stop():
            release.wait(10)

        pool = self.start_pool(sync_workers=1)
        pool.stuck_thread_grace = 0.1
        rec = Recorder()
        self.apply(pool, "sync.stuck_at_the_stop", rec, timeout=0.2)
        try:
            assert rec.done.wait(10)
            stopping = threading.Thread(target=pool.stop)
            stopping.start()
            stopping.join(5)

            assert not stopping.is_alive()
            assert pool.stuck_threads == 1
        finally:
            release.set()
        assert wait_until(lambda: pool.stuck_threads == 0)


def from_another_thread(fn, *args):
    result = []
    thread = threading.Thread(target=lambda: result.append(fn(*args)))
    thread.start()
    thread.join(10)
    return result[0]


class test_SyncJob:
    @pytest.fixture(autouse=True)
    def inject(self):
        with patch("celery.concurrency.aio._raise_in_thread", return_value=1) as inject:
            yield inject

    def started_job(self):
        job = SyncJob("job-1", soft_timeout=None, timeout=None, timeout_callback=None)
        job.start(Mock(name="target"), Mock(name="on_hard_limit"))
        return job

    def test_the_limit_timers_stop_when_the_task_finishes(self):
        timers = []

        class _Timer(threading.Timer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                timers.append(self)

        job = SyncJob("job-1", soft_timeout=30.0, timeout=30.0, timeout_callback=None)
        with patch("threading.Timer", _Timer):
            guarded = job.start(Mock(return_value="ok"), Mock(name="on_hard_limit"))
        assert len(timers) == 2
        assert all(timer.is_alive() for timer in timers)

        assert guarded() == "ok"

        for timer in timers:
            timer.join(timeout=5)
        assert not any(timer.is_alive() for timer in timers)
        assert job.finished.is_set()

    def test_the_hard_limit_leaves_a_finished_task_alone(self):
        job = self.started_job()
        job.finish()

        assert from_another_thread(job.expire) is False
        assert not job.timed_out

    def test_an_interrupt_before_the_body_is_raised_as_the_body_starts(self, inject):
        job = self.started_job()

        assert from_another_thread(job.interrupt, _TaskTerminated) is True
        with pytest.raises(_TaskTerminated):
            job.open()
        job.close()

        inject.assert_not_called()

    def test_a_task_that_ends_before_its_body_can_no_longer_time_out(self):
        job = self.started_job()
        job.close()

        assert from_another_thread(job.expire) is True
        assert not job.timed_out

    def test_a_task_that_timed_out_before_its_body_hears_of_it_as_it_ends(self):
        job = self.started_job()
        assert from_another_thread(job.expire) is True

        with pytest.raises(_TaskTimedOut):
            job.close()

    @pytest.mark.parametrize("end", ["close", "finish"])
    def test_an_interrupt_that_has_not_landed_is_dropped(self, inject, end):
        job = self.started_job()
        job.open()

        assert from_another_thread(job.interrupt, SoftTimeLimitExceeded) is True
        getattr(job, end)()

        thread_id = threading.get_ident()
        assert inject.call_args_list == [call(thread_id, SoftTimeLimitExceeded), call(thread_id, None)]
        assert from_another_thread(job.interrupt, _TaskTerminated) is False

    def test_an_interrupt_from_the_task_thread_waits_for_the_body_to_end(self, inject):
        job = self.started_job()
        job.open()

        assert job.interrupt(_TaskTerminated) is True
        with pytest.raises(_TaskTerminated):
            job.close()

        inject.assert_not_called()

    def test_a_termination_replaces_a_soft_limit(self, inject):
        job = self.started_job()
        job.open()

        assert from_another_thread(job.interrupt, SoftTimeLimitExceeded) is True
        assert from_another_thread(job.interrupt, _TaskTerminated) is True

        thread_id = threading.get_ident()
        assert inject.call_args_list == [call(thread_id, SoftTimeLimitExceeded), call(thread_id, _TaskTerminated)]

    def test_a_terminated_task_is_terminated_once_and_does_not_time_out(self, inject):
        job = self.started_job()
        job.open()

        assert from_another_thread(job.interrupt, _TaskTerminated) is True
        assert from_another_thread(job.interrupt, _TaskTerminated) is True
        assert from_another_thread(job.interrupt, SoftTimeLimitExceeded) is False
        assert from_another_thread(job.expire) is True

        assert not job.timed_out
        assert inject.call_args_list == [call(threading.get_ident(), _TaskTerminated)]

    def test_a_task_past_its_hard_limit_can_no_longer_be_terminated(self, inject):
        job = self.started_job()
        job.open()

        assert from_another_thread(job.expire) is True
        assert from_another_thread(job.interrupt, _TaskTerminated) is False

        assert job.timed_out
        assert inject.call_args_list == [call(threading.get_ident(), _TaskTimedOut)]


class test_AsyncApplyResult:
    def test_terminate_cancels_on_the_owning_loop(self):
        worker = Mock(name="worker")
        job = AsyncApplyResult(worker, "job-id", Mock(name="on_done"))
        task = Mock(name="task")
        job.attach(task)
        job.start()

        job.terminate()

        worker.cancel_task.assert_called_once_with(task)
        task.cancel.assert_not_called()

    @pytest.mark.parametrize("attached", [False, True])
    def test_a_job_terminated_before_it_starts_is_left_to_its_request(self, attached):
        worker = Mock(name="worker")
        job = AsyncApplyResult(worker, "job-id", Mock(name="on_done"))
        task = Mock(name="task")
        if attached:
            job.attach(task)
        assert job.terminate() is True
        if not attached:
            job.attach(task)

        task.cancel.assert_not_called()
        worker.cancel_task.assert_not_called()
        assert job.start()
        job.terminate()
        worker.cancel_task.assert_called_once_with(task)

    def test_terminating_twice_cancels_once(self):
        worker = Mock(name="worker")
        job = AsyncApplyResult(worker, "job-id", Mock(name="on_done"))
        task = Mock(name="task")
        job.attach(task)
        job.start()

        job.terminate()
        job.cancel()

        assert worker.cancel_task.call_count == 1

    def test_the_finished_task_is_handed_back(self):
        on_done = Mock(name="on_done")
        job = AsyncApplyResult(Mock(name="worker"), "job-id", on_done)
        task = Mock(name="task")
        job.attach(task)

        task.add_done_callback.call_args[0][0](task)

        on_done.assert_called_once_with(job)
        assert job._task is None

    def test_a_job_discarded_before_it_is_scheduled_is_cancelled_on_arrival(self):
        job = AsyncApplyResult(Mock(name="worker"), "job-id", Mock(name="on_done"))
        job.discard()

        task = Mock(name="task")
        job.attach(task)

        task.cancel.assert_called_once_with()

    def test_terminate_reports_the_job_cancelled(self):
        job = AsyncApplyResult(Mock(name="worker"), "job-id", Mock(name="on_done"))
        job.attach(Mock(name="task"))

        assert job.terminate() is True
        assert job.terminate() is True


class test_process_signals:
    def test_a_loop_worker_signals_its_own_lifetime(self):
        with collect_signal(signals.worker_process_init) as started:
            with collect_signal(signals.worker_process_shutdown) as stopped:
                worker = LoopWorker(concurrency=1, app=Mock(), index=0)
                worker.start()
                try:
                    assert len(started) == 1
                    assert stopped == []
                finally:
                    worker.stop()
                assert len(stopped) == 1

        assert stopped[0]["sender"] is None
        assert stopped[0]["pid"] == os.getpid()
        assert stopped[0]["exitcode"] == 0

    def test_an_async_receiver_runs_on_the_loop_of_the_loop_worker(self):
        loops = []

        async def receiver(**kwargs):
            await asyncio.sleep(0)
            loops.append(asyncio.get_running_loop())

        async def job_loop():
            return asyncio.get_running_loop()

        for signal in signals.worker_process_init, signals.worker_process_shutdown:
            signal.connect(receiver)
        worker = LoopWorker(concurrency=1, app=Mock(), index=0)
        worker.start()
        try:
            loops.append(asyncio.run_coroutine_threadsafe(job_loop(), worker._loop).result(5))
        finally:
            worker.stop()

        assert len(loops) == 3
        assert len(set(loops)) == 1

    def test_every_loop_worker_of_a_pool_is_signalled_with_the_worker_hostname(self):
        app = Mock()
        pool = TaskPool(10, app=app, loop_workers=2, initargs=(app, "worker@example.com"))
        with collect_signal(signals.worker_process_init) as started:
            with collect_signal(signals.worker_process_shutdown) as stopped:
                pool.start()
                try:
                    assert [s["sender"] for s in started] == ["worker@example.com"] * 2
                    assert stopped == []
                finally:
                    pool.stop()
                assert [s["sender"] for s in stopped] == ["worker@example.com"] * 2
