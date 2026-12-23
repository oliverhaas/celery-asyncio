import asyncio
import gc
from unittest.mock import ANY, AsyncMock, Mock, PropertyMock, patch
from uuid import uuid4

import pytest
from kombu.exceptions import ConnectionError as KombuConnectionError
from kombu.exceptions import EncodeError
from kombu.messaging import Producer

from celery import Task, group, signals, states, uuid
from celery.app.amqp import _CALLBACK_PUBLISH_MAX_RETRIES
from celery.app.task import Context
from celery.app.trace import (
    _STORE_RETRY_LIMIT_MARGIN,
    _STORE_RETRY_TIMEOUT,
    TraceInfo,
    async_body_done,
    build_async_tracer,
    build_tracer,
    fast_trace_task,
    get_actual_ignore_result,
    get_log_policy,
    get_task_name,
    log_policy_expected,
    log_policy_ignore,
    log_policy_internal,
    log_policy_reject,
    log_policy_unexpected,
    reset_worker_optimizations,
    setup_worker_optimizations,
    sync_body_window,
    trace_task,
    trace_task_ret,
    traceback_clear,
)
from celery.backends.base import BaseBackend, _store_retry
from celery.backends.cache import CacheBackend
from celery.exceptions import (
    BackendGetMetaError,
    ExceptionInfo,
    Ignore,
    InvalidTaskError,
    MaxRetriesExceededError,
    Reject,
    Retry,
)
from celery.states import PENDING
from celery.utils.eventloop import current_loop
from celery.worker.state import successful_requests


def refused_publishes(attempts, refusals):
    """Patch the broker publish to refuse the first ``refusals`` tries, counting them all."""
    publish = Producer._publish

    async def refuse(producer, *args, **kwargs):
        attempts.append(1)
        if len(attempts) <= refusals:
            raise KombuConnectionError("refused")
        await publish(producer, *args, **kwargs)

    return patch.object(Producer, "_publish", refuse)


UNBOUNDED_RETRY_POLICY = {"max_retries": None, "interval_start": 0, "interval_step": 0, "interval_max": 0}


def trace(app, task, args=(), kwargs=None, propagate=False, eager=True, request=None, task_id="id-1", **opts):
    if kwargs is None:
        kwargs = {}
    t = build_tracer(task.name, task, eager=eager, propagate=propagate, app=app, **opts)
    ret = t(task_id, args, kwargs, request)
    return ret.retval, ret.info


async def atrace(app, task, args=(), kwargs=None, propagate=False, eager=True, request=None, task_id="id-1", **opts):
    """``trace``, but through the async tracer the aio pool actually runs."""
    if kwargs is None:
        kwargs = {}
    t = build_async_tracer(task.name, task, eager=eager, propagate=propagate, app=app, **opts)
    ret = await t(task_id, args, kwargs, request)
    return ret.retval, ret.info


class TraceCase:
    def setup_method(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        self.add = add

        @self.app.task(shared=False, ignore_result=True)
        def add_cast(x, y):
            return x + y

        self.add_cast = add_cast

        @self.app.task(shared=False)
        def raises(exc):
            raise exc

        self.raises = raises

    def trace(self, *args, **kwargs):
        return trace(self.app, *args, **kwargs)


class test_trace(TraceCase):
    def teardown_method(self):
        # successful_requests is module-global, and the dedup fast path now
        # writes to it, so a test that takes that path would leak its id.
        successful_requests.clear()
        self.app.conf.worker_deduplicate_successful_tasks = False

    def test_trace_successful(self):
        retval, info = self.trace(self.add, (2, 2), {})
        assert info is None
        assert retval == 4

    def test_trace_before_start(self):
        @self.app.task(shared=False, before_start=Mock())
        def add_with_before_start(x, y):
            return x + y

        self.trace(add_with_before_start, (2, 2), {})
        add_with_before_start.before_start.assert_called()

    def test_trace_on_success(self):
        @self.app.task(shared=False, on_success=Mock())
        def add_with_success(x, y):
            return x + y

        self.trace(add_with_success, (2, 2), {})
        add_with_success.on_success.assert_called()

    def test_get_actual_ignore_result(self):
        # Context defaults ignore_result to False at class level, so only an
        # instance attribute counts as the caller having said anything.
        self.add.ignore_result = True

        assert get_actual_ignore_result(self.add, None) is True
        assert get_actual_ignore_result(self.add, Context({})) is True
        assert get_actual_ignore_result(self.add, Context({"ignore_result": False})) is False
        assert get_actual_ignore_result(self.add, Context({"ignore_result": True})) is True

        self.add.ignore_result = False
        assert get_actual_ignore_result(self.add, Context({})) is False
        assert get_actual_ignore_result(self.add, Context({"ignore_result": True})) is True

    def test_trace_request_ignore_result_beats_the_task(self):
        # The tracer is built once and reused for every message, so these used
        # to be frozen from the task definition at build time.
        self.add.ignore_result = True
        self.add.backend = Mock(name="backend")

        self.trace(self.add, (2, 2), {}, eager=False, request={"ignore_result": False})

        assert self.add.backend.mark_as_done.called

    def test_get_log_policy(self):
        einfo = Mock(name="einfo")
        einfo.internal = False
        assert get_log_policy(self.add, einfo, Reject()) is log_policy_reject
        assert get_log_policy(self.add, einfo, Ignore()) is log_policy_ignore

        self.add.throws = (TypeError,)
        assert get_log_policy(self.add, einfo, KeyError()) is log_policy_unexpected
        assert get_log_policy(self.add, einfo, TypeError()) is log_policy_expected

        einfo2 = Mock(name="einfo2")
        einfo2.internal = True
        assert get_log_policy(self.add, einfo2, KeyError()) is log_policy_internal

    def test_get_task_name(self):
        assert get_task_name(Context({}), "default") == "default"
        assert get_task_name(Context({"shadow": None}), "default") == "default"
        assert get_task_name(Context({"shadow": ""}), "default") == "default"
        assert get_task_name(Context({"shadow": "test"}), "default") == "test"

    def test_trace_after_return(self):
        @self.app.task(shared=False, after_return=Mock())
        def add_with_after_return(x, y):
            return x + y

        self.trace(add_with_after_return, (2, 2), {})
        add_with_after_return.after_return.assert_called()

    @pytest.mark.parametrize("hook", ["on_success", "after_return"])
    def test_a_raising_success_hook_keeps_the_success(self, hook):
        @self.app.task(shared=False, **{hook: Mock(side_effect=KeyError("hook"))})
        def add(x, y):
            return x + y

        add.backend.mark_as_done = Mock()
        add.backend.mark_as_failure = Mock()
        on_task_success = Mock()
        signals.task_success.connect(on_task_success)
        try:
            with patch("celery.app.trace.logger") as logger:
                retval, info = self.trace(add, (2, 2), {}, eager=False)
        finally:
            signals.task_success.disconnect(on_task_success)

        assert (retval, info) == (4, None)
        add.backend.mark_as_failure.assert_not_called()
        on_task_success.assert_called_once()
        logger.error.assert_called_once()

    @pytest.mark.parametrize("hook", ["on_success", "after_return"])
    @pytest.mark.parametrize(("eager", "exc"), [(True, KeyError("hook")), (False, Reject("hook", requeue=True))])
    def test_a_success_hook_error_still_propagates(self, hook, eager, exc):
        @self.app.task(shared=False, **{hook: Mock(side_effect=exc)})
        def add(x, y):
            return x + y

        add.backend.mark_as_done = Mock()

        with pytest.raises(type(exc)):
            self.trace(add, (2, 2), {}, eager=eager)

    @pytest.mark.parametrize("always_retry", [False, True])
    def test_an_unreachable_backend_requeues_an_acks_late_task_before_it_starts(self, always_retry):
        body = Mock()

        @self.app.task(shared=False, acks_late=True, track_started=True)
        def started():
            body()

        started.backend.always_retry = always_retry
        started.backend.max_retries = 0
        started.backend.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        started.backend._store_result = Mock(side_effect=ConnectionError("backend down"))

        with patch("celery.app.trace._STORE_RETRY_TIMEOUT", 0), pytest.raises(Reject) as excinfo:
            self.trace(started, (), {}, eager=False)

        assert excinfo.value.requeue is True
        body.assert_not_called()

    def test_the_store_wait_stops_before_the_soft_time_limit(self):
        @self.app.task(shared=False, acks_late=True, track_started=True, soft_time_limit=_STORE_RETRY_LIMIT_MARGIN)
        def started():
            pass

        started.backend.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        started.backend._store_result = Mock(side_effect=ConnectionError("backend down"))

        with pytest.raises(Reject):
            self.trace(started, (), {}, eager=False)

        assert started.backend._store_result.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize(
        ("timelimit", "wait"),
        [((None, None), None), ((10, 5), 4), ((4, 100), 3), ((None, 5), 4), ((4, None), 3)],
    )
    async def test_only_the_store_of_started_stops_before_the_time_limits(self, timelimit, wait, is_async):
        retry = {}

        @self.app.task(shared=False, track_started=True)
        def limited():
            pass

        def store(task_id, result, state, *args, **kwargs):
            retry[state] = _store_retry.get()

        limited.backend._store_result = Mock(side_effect=store)
        limited.backend._astore_result = AsyncMock(side_effect=store)

        options = {"eager": False, "request": {"timelimit": timelimit}, "monotonic": lambda: 100.0}
        traced = (atrace if is_async else trace)(self.app, limited, **options)
        if is_async:
            await traced

        assert retry == {
            states.STARTED: (_STORE_RETRY_TIMEOUT, wait and 100.0 + wait),
            states.SUCCESS: (_STORE_RETRY_TIMEOUT, None),
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_async", [False, True])
    async def test_the_time_limit_is_told_of_a_failed_store_of_started_before_it_is_reported(self, is_async):
        @self.app.task(shared=False, track_started=True)
        def started():
            pass

        started.backend._store_result = Mock(side_effect=ConnectionError("backend down"))
        started.backend._astore_result = AsyncMock(side_effect=ConnectionError("backend down"))
        pool_hook = Mock(name="body_done", side_effect=asyncio.CancelledError)

        hook, value = (async_body_done, pool_hook) if is_async else (sync_body_window, Mock(close=pool_hook))
        token = hook.set(value)
        try:
            with pytest.raises(asyncio.CancelledError):
                traced = (atrace if is_async else trace)(self.app, started, eager=False)
                if is_async:
                    await traced
        finally:
            hook.reset(token)

        pool_hook.assert_called_once_with()

    def test_the_task_states_wait_out_an_outage_but_the_body_stores_do_not(self):
        tries = []

        def store(task_id, result, state, *args, **kwargs):
            tries.append(state)
            if tries.count(state) == 1:
                raise ConnectionError("backend down")

        @self.app.task(shared=False, bind=True)
        def progress(task_self):
            with pytest.raises(ConnectionError):
                task_self.update_state(state="PROGRESS")
            return 1

        progress.backend.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        progress.backend._store_result = Mock(side_effect=store)

        retval, info = self.trace(progress, (), {}, eager=False)

        assert (retval, info) == (1, None)
        assert tries == ["PROGRESS", states.SUCCESS, states.SUCCESS]

    def test_a_callback_the_broker_keeps_refusing_fails_the_task_after_bounded_retries(self):
        @self.app.task(shared=False)
        def link(value):
            return value

        @self.app.task(shared=False, after_return=Mock())
        def add(x, y):
            return x + y

        attempts = []
        request = {"id": "id-1", "callbacks": [link.s().set(retry_policy=UNBOUNDED_RETRY_POLICY)]}
        with refused_publishes(attempts, refusals=10):
            _, info = self.trace(add, (2, 2), {}, eager=False, request=request)

        assert info.state == states.FAILURE
        assert len(attempts) == _CALLBACK_PUBLISH_MAX_RETRIES + 1
        assert add.after_return.call_args.args[0] == states.FAILURE

    def test_a_publish_from_the_task_body_keeps_its_retry_policy(self):
        @self.app.task(shared=False)
        def link(value):
            return value

        @self.app.task(shared=False)
        def send():
            link.apply_async((1,), retry_policy=UNBOUNDED_RETRY_POLICY)

        attempts = []
        with refused_publishes(attempts, refusals=10):
            _, info = self.trace(send, (), {}, eager=False, request={"id": "id-1"})

        assert info is None
        assert len(attempts) == 11

    def test_with_prerun_receivers(self):
        on_prerun = Mock()
        signals.task_prerun.connect(on_prerun)
        try:
            self.trace(self.add, (2, 2), {})
            on_prerun.assert_called()
        finally:
            signals.task_prerun.receivers[:] = []

    def test_with_postrun_receivers(self):
        on_postrun = Mock()
        signals.task_postrun.connect(on_postrun)
        try:
            self.trace(self.add, (2, 2), {})
            on_postrun.assert_called()
        finally:
            signals.task_postrun.receivers[:] = []

    def test_success_receivers_get_the_runtime(self):
        received = []

        def on_success(sender, **kwargs):
            received.append(kwargs.get("runtime"))

        signals.task_success.connect(on_success)
        try:
            ret = build_tracer(self.add.name, self.add, eager=True, app=self.app)("id-1", (2, 2), {}, None)
        finally:
            signals.task_success.disconnect(on_success)
        assert received == [ret.runtime]

    @pytest.mark.parametrize(
        "signal",
        [signals.task_prerun, signals.task_postrun, signals.task_success],
        ids=lambda signal: signal.name,
    )
    def test_trace_sends_after_receivers_disconnect_and_connect(self, signal):
        received_senders = []

        def temporary_receiver(**kwargs):
            pass

        def receiver(sender, **kwargs):
            received_senders.append(sender)

        signal.connect(temporary_receiver)
        try:
            tracer = build_tracer(self.add.name, self.add, app=self.app)
            signal.disconnect(temporary_receiver)
            del temporary_receiver
            gc.collect()
            signal.connect(receiver)
            tracer("id-1", (2, 2), {})
        finally:
            signal.disconnect(receiver)

        assert received_senders == [self.add]

    def test_when_chord_part(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        add.backend = Mock()

        request = {"chord": uuid()}
        self.trace(add, (2, 2), {}, request=request)
        add.backend.mark_as_done.assert_called()
        args, kwargs = add.backend.mark_as_done.call_args
        assert args[0] == "id-1"
        assert args[1] == 4
        assert args[2].chord == request["chord"]
        assert not args[3]

    def test_when_backend_cleanup_raises(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        add.backend = Mock(name="backend")
        add.backend.process_cleanup.side_effect = KeyError()
        self.trace(add, (2, 2), {}, eager=False)
        add.backend.process_cleanup.assert_called_with()
        add.backend.process_cleanup.side_effect = MemoryError()
        with pytest.raises(MemoryError):
            self.trace(add, (2, 2), {}, eager=False)

    def test_eager_task_does_not_store_result_even_if_not_ignore_result(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        add.backend = Mock(name="backend")
        add.ignore_result = False

        self.trace(add, (2, 2), {}, eager=True)

        add.backend.mark_as_done.assert_called_once_with(
            "id-1",  # task_id
            4,  # result
            ANY,  # request
            False,  # store_result
        )

    def test_eager_task_does_not_call_store_result(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        backend = BaseBackend(app=self.app)
        backend.store_result = Mock()
        add.backend = backend
        add.ignore_result = False

        self.trace(add, (2, 2), {}, eager=True)

        add.backend.store_result.assert_not_called()

    def test_eager_task_will_store_result_if_proper_setting_is_set(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        add.backend = Mock(name="backend")
        add.store_eager_result = True
        add.ignore_result = False

        self.trace(add, (2, 2), {}, eager=True)

        add.backend.mark_as_done.assert_called_once_with(
            "id-1",  # task_id
            4,  # result
            ANY,  # request
            True,  # store_result
        )

    def test_eager_task_with_setting_will_call_store_result(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        backend = BaseBackend(app=self.app)
        backend.store_result = Mock()
        add.backend = backend
        add.store_eager_result = True
        add.ignore_result = False

        self.trace(add, (2, 2), {}, eager=True)

        add.backend.store_result.assert_called_once_with("id-1", 4, states.SUCCESS, request=ANY)

    def test_when_backend_raises_exception(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        add.backend = Mock(name="backend")
        add.backend.mark_as_done.side_effect = Exception()
        add.backend.mark_as_failure.side_effect = Exception("failed mark_as_failure")

        with pytest.raises(Exception):
            self.trace(add, (2, 2), {}, eager=False)

    def test_traceback_clear(self):
        import inspect
        import sys

        sys.exc_clear = Mock()
        frame_list = []

        def raise_dummy():
            frame_str_temp = str(inspect.currentframe().__repr__)
            frame_list.append(frame_str_temp)
            raise KeyError("foo")

        try:
            raise_dummy()
        except KeyError as exc:
            traceback_clear(exc)

            tb_ = exc.__traceback__
            while tb_ is not None:
                if str(tb_.tb_frame.__repr__) == frame_list[0]:
                    assert len(tb_.tb_frame.f_locals) == 0
                tb_ = tb_.tb_next

        try:
            raise_dummy()
        except KeyError as exc:
            traceback_clear()

            tb_ = exc.__traceback__
            while tb_ is not None:
                if str(tb_.tb_frame.__repr__) == frame_list[0]:
                    assert len(tb_.tb_frame.f_locals) == 0
                tb_ = tb_.tb_next

        try:
            raise_dummy()
        except KeyError as exc:
            traceback_clear(str(exc))

            tb_ = exc.__traceback__
            while tb_ is not None:
                if str(tb_.tb_frame.__repr__) == frame_list[0]:
                    assert len(tb_.tb_frame.f_locals) == 0
                tb_ = tb_.tb_next

    @patch("celery.app.trace.traceback_clear")
    def test_when_Ignore(self, mock_traceback_clear):
        @self.app.task(shared=False)
        def ignored():
            raise Ignore()

        retval, info = self.trace(ignored, (), {})
        assert info.state == states.IGNORED
        mock_traceback_clear.assert_called()

    @patch("celery.app.trace.traceback_clear")
    def test_when_Reject(self, mock_traceback_clear):
        @self.app.task(shared=False)
        def rejecting():
            raise Reject()

        retval, info = self.trace(rejecting, (), {})
        assert info.state == states.REJECTED
        mock_traceback_clear.assert_called()

    def test_backend_cleanup_raises(self):
        self.add.backend.process_cleanup = Mock()
        self.add.backend.process_cleanup.side_effect = RuntimeError()
        self.trace(self.add, (2, 2), {})

    @patch("celery.canvas.maybe_signature")
    def test_callbacks__scalar(self, maybe_signature):
        sig = Mock(name="sig")
        request = {"callbacks": [sig], "root_id": "root"}
        maybe_signature.return_value = sig
        retval, _ = self.trace(self.add, (2, 2), {}, request=request)
        sig.apply_async.assert_called_with((4,), parent_id="id-1", root_id="root", priority=None)

    @patch("celery.canvas.maybe_signature")
    def test_chain_proto2(self, maybe_signature):
        sig = Mock(name="sig")
        sig2 = Mock(name="sig2")
        request = {"chain": [sig2, sig], "root_id": "root"}
        maybe_signature.return_value = sig
        retval, _ = self.trace(self.add, (2, 2), {}, request=request)
        sig.apply_async.assert_called_with((4,), parent_id="id-1", root_id="root", chain=[sig2], priority=None)

    @patch("celery.canvas.maybe_signature")
    def test_chain_inherit_parent_priority(self, maybe_signature):
        self.app.conf.task_inherit_parent_priority = True
        sig = Mock(name="sig")
        sig2 = Mock(name="sig2")
        request = {
            "chain": [sig2, sig],
            "root_id": "root",
            "delivery_info": {"priority": 42},
        }
        maybe_signature.return_value = sig
        retval, _ = self.trace(self.add, (2, 2), {}, request=request)
        sig.apply_async.assert_called_with((4,), parent_id="id-1", root_id="root", chain=[sig2], priority=42)

    @patch("celery.canvas.maybe_signature")
    def test_callbacks__EncodeError(self, maybe_signature):
        sig = Mock(name="sig")
        request = {"callbacks": [sig], "root_id": "root"}
        maybe_signature.return_value = sig
        sig.apply_async.side_effect = EncodeError()
        retval, einfo = self.trace(self.add, (2, 2), {}, request=request)
        assert einfo.state == states.FAILURE

    @patch("celery.canvas.maybe_signature")
    @patch("celery.app.trace.group.apply_async")
    def test_callbacks__sigs(self, group_, maybe_signature):
        sig1 = Mock(name="sig")
        sig2 = Mock(name="sig2")
        sig3 = group([Mock(name="g1"), Mock(name="g2")], app=self.app)
        sig3.apply_async = Mock(name="gapply")
        request = {"callbacks": [sig1, sig3, sig2], "root_id": "root"}

        def pass_value(s, *args, **kwargs):
            return s

        maybe_signature.side_effect = pass_value
        retval, _ = self.trace(self.add, (2, 2), {}, request=request)
        group_.assert_called_with((4,), parent_id="id-1", root_id="root", priority=None)
        sig3.apply_async.assert_called_with((4,), parent_id="id-1", root_id="root", priority=None)

    @patch("celery.canvas.maybe_signature")
    @patch("celery.app.trace.group.apply_async")
    def test_callbacks__only_groups(self, group_, maybe_signature):
        sig1 = group([Mock(name="g1"), Mock(name="g2")], app=self.app)
        sig2 = group([Mock(name="g3"), Mock(name="g4")], app=self.app)
        sig1.apply_async = Mock(name="gapply")
        sig2.apply_async = Mock(name="gapply")
        request = {"callbacks": [sig1, sig2], "root_id": "root"}

        def pass_value(s, *args, **kwargs):
            return s

        maybe_signature.side_effect = pass_value
        retval, _ = self.trace(self.add, (2, 2), {}, request=request)
        sig1.apply_async.assert_called_with((4,), parent_id="id-1", root_id="root", priority=None)
        sig2.apply_async.assert_called_with((4,), parent_id="id-1", root_id="root", priority=None)

    def test_trace_SystemExit(self):
        with pytest.raises(SystemExit):
            self.trace(self.raises, (SystemExit(),), {})

    @patch("celery.app.trace.traceback_clear")
    def test_trace_Retry(self, mock_traceback_clear):
        exc = Retry("foo", "bar")
        _, info = self.trace(self.raises, (exc,), {})
        assert info.state == states.RETRY
        assert info.retval is exc
        mock_traceback_clear.assert_called()

    @patch("celery.app.trace.traceback_clear")
    def test_trace_exception(self, mock_traceback_clear):
        exc = KeyError("foo")
        _, info = self.trace(self.raises, (exc,), {})
        assert info.state == states.FAILURE
        assert info.retval is exc
        mock_traceback_clear.assert_called()

    def test_trace_task_ret__no_content_type(self):
        trace_task_ret(
            self.add.name,
            "id1",
            {},
            ((2, 2), {}, {}),
            None,
            None,
            app=self.app,
        )

    def test_fast_trace_task__no_content_type(self):
        self.app.tasks[self.add.name].__trace__ = build_tracer(
            self.add.name,
            self.add,
            app=self.app,
        )
        fast_trace_task(
            self.add.name,
            "id1",
            {},
            ((2, 2), {}, {}),
            None,
            None,
            app=self.app,
            _loc=[self.app.tasks, {}, "hostname"],
        )

    def test_trace_exception_propagate(self):
        with pytest.raises(KeyError):
            self.trace(self.raises, (KeyError("foo"),), {}, propagate=True)

    @patch("celery.app.trace.signals.task_internal_error.send")
    @patch("celery.app.trace.build_tracer")
    @patch("celery.app.trace.report_internal_error")
    def test_outside_body_error(self, report_internal_error, build_tracer, send):
        tracer = Mock()
        tracer.side_effect = KeyError("foo")
        build_tracer.return_value = tracer

        @self.app.task(shared=False)
        def xtask():
            pass

        trace_task(xtask, "uuid", (), {})
        assert report_internal_error.call_count
        assert send.call_count
        assert xtask.__trace__ is tracer

    def test_backend_error_should_report_failure(self):
        """check internal error is reported as failure.

        In case of backend error, an exception may bubble up from trace and be
        caught by trace_task.
        """

        @self.app.task(shared=False)
        def xtask():
            pass

        xtask.backend = BaseBackend(app=self.app)
        xtask.backend.mark_as_done = Mock()
        xtask.backend.mark_as_done.side_effect = Exception()
        xtask.backend.mark_as_failure = Mock()
        xtask.backend.mark_as_failure.side_effect = Exception()

        ret, info, _, _ = trace_task(xtask, "uuid", (), {}, app=self.app)
        assert info is not None
        assert isinstance(ret, ExceptionInfo)

    def test_deduplicate_successful_tasks__deduplication(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        backend = CacheBackend(app=self.app, backend="memory")
        add.backend = backend
        add.store_eager_result = True
        add.ignore_result = False
        add.acks_late = True

        self.app.conf.worker_deduplicate_successful_tasks = True
        task_id = str(uuid4())
        request = {"id": task_id, "delivery_info": {"redelivered": True}}

        assert trace(self.app, add, (1, 1), task_id=task_id, request=request) == (2, None)
        assert trace(self.app, add, (1, 1), task_id=task_id, request=request) == (None, None)

        self.app.conf.worker_deduplicate_successful_tasks = False

    def test_deduplicate_successful_tasks__no_deduplication(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        backend = CacheBackend(app=self.app, backend="memory")
        add.backend = backend
        add.store_eager_result = True
        add.ignore_result = False
        add.acks_late = True

        self.app.conf.worker_deduplicate_successful_tasks = True
        task_id = str(uuid4())
        request = {"id": task_id, "delivery_info": {"redelivered": True}}

        with patch("celery.app.trace.AsyncResult") as async_result_mock:
            async_result_mock().state.return_value = PENDING
            assert trace(self.app, add, (1, 1), task_id=task_id, request=request) == (2, None)
            assert trace(self.app, add, (1, 1), task_id=task_id, request=request) == (2, None)

        self.app.conf.worker_deduplicate_successful_tasks = False

    def test_deduplicate_successful_tasks__result_not_found(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        backend = CacheBackend(app=self.app, backend="memory")
        add.backend = backend
        add.store_eager_result = True
        add.ignore_result = False
        add.acks_late = True

        self.app.conf.worker_deduplicate_successful_tasks = True
        task_id = str(uuid4())
        request = {"id": task_id, "delivery_info": {"redelivered": True}}

        with patch("celery.app.trace.AsyncResult") as async_result_mock:
            assert trace(self.app, add, (1, 1), task_id=task_id, request=request) == (2, None)
            state_property = PropertyMock(side_effect=BackendGetMetaError)
            type(async_result_mock()).state = state_property
            assert trace(self.app, add, (1, 1), task_id=task_id, request=request) == (2, None)

        self.app.conf.worker_deduplicate_successful_tasks = False

    def test_deduplicate_successful_tasks__cached_request(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        backend = CacheBackend(app=self.app, backend="memory")
        add.backend = backend
        add.store_eager_result = True
        add.ignore_result = False
        add.acks_late = True

        self.app.conf.worker_deduplicate_successful_tasks = True

        task_id = str(uuid4())
        request = {"id": task_id, "delivery_info": {"redelivered": True}}

        successful_requests.add(task_id)

        assert trace(self.app, add, (1, 1), task_id=task_id, request=request) == (None, None)

        successful_requests.clear()
        self.app.conf.worker_deduplicate_successful_tasks = False

    # -- dedup fast path: chain and callback dispatch (upstream 865922abd) --

    def _redelivered_after_success(self):
        """A task whose result is already stored, as a redelivery finds it.

        Returns the task and its id. The id is dropped from
        ``successful_requests`` again: a real redelivery is picked up by a
        worker that has never seen the message, so only the backend knows.
        """

        @self.app.task(shared=False, name="t.redelivered")
        def add(x, y):
            return x + y

        add.backend = CacheBackend(app=self.app, backend="memory")
        add.store_eager_result = True
        add.ignore_result = False
        add.acks_late = True

        self.app.conf.worker_deduplicate_successful_tasks = True
        task_id = str(uuid4())
        request = {"id": task_id, "delivery_info": {"redelivered": True}}

        trace(self.app, add, (1, 1), task_id=task_id, request=request)
        successful_requests.discard(task_id)
        return add, task_id

    def _redelivery(self, task_id, **extra):
        return dict({"id": task_id, "delivery_info": {"redelivered": True}}, **extra)

    def test_dedup_dispatches_the_chain(self):
        # The first worker stored the result and died before the ack, so the
        # rest of the chain never went out. Returning early here strands it.
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            apply_async = signature.return_value.apply_async = Mock()
            trace(self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[self.add.s(10)]))

        apply_async.assert_called_once()
        args, kwargs = apply_async.call_args
        # The stored result, not a fresh one: the task did not run again.
        assert args == ((2,),)
        assert kwargs["parent_id"] == task_id
        assert kwargs["root_id"] == task_id

    def test_dedup_chain_dispatch_keeps_the_remaining_steps(self):
        add, task_id = self._redelivered_after_success()
        step2, step3 = self.add.s(20), self.add.s(30)

        with patch("celery.canvas.maybe_signature") as signature:
            apply_async = signature.return_value.apply_async = Mock()
            trace(self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[step3, step2]))

        assert apply_async.call_args[1]["chain"] == [step3]

    def test_dedup_dispatches_the_callbacks(self):
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            apply_async = signature.return_value.apply_async = Mock()
            trace(self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, callbacks=[self.add.s(99)]))

        apply_async.assert_called_once()
        assert apply_async.call_args[0] == ((2,),)
        assert apply_async.call_args[1]["parent_id"] == task_id

    def test_dedup_dispatches_the_callbacks_and_the_chain(self):
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            apply_async = signature.return_value.apply_async = Mock()
            trace(
                self.app,
                add,
                (1, 1),
                task_id=task_id,
                request=self._redelivery(task_id, chain=[self.add.s(10)], callbacks=[self.add.s(99)]),
            )

        assert apply_async.call_count == 2

    def test_dedup_marks_the_request_successful(self):
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature"):
            trace(self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id))

        assert task_id in successful_requests

    def test_dedup_skips_dispatch_when_the_result_has_children(self):
        # Children mean the first worker did get the callbacks out before it
        # stored the result, so sending them again would duplicate them.
        add, task_id = self._redelivered_after_success()
        meta = {"status": "SUCCESS", "result": 2, "children": [("some-child-id", None)]}

        with patch("celery.canvas.maybe_signature") as signature:
            apply_async = signature.return_value.apply_async = Mock()
            with patch("celery.result.AsyncResult._get_task_meta", return_value=meta):
                trace(self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[self.add.s(10)]))

        apply_async.assert_not_called()

    def test_dedup_skips_dispatch_when_there_is_nothing_to_dispatch(self):
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            apply_async = signature.return_value.apply_async = Mock()
            trace(self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[], callbacks=[]))

        apply_async.assert_not_called()

    def test_dedup_dispatch_failure_requeues_instead_of_acking(self):
        # Acking here would strand the chain: the result is stored, so the
        # next delivery is the only chance left to send it.
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            signature.return_value.apply_async.side_effect = RuntimeError("broker down")
            with patch("celery.app.trace.logger") as logger:
                with pytest.raises(Reject) as exc_info:
                    trace(
                        self.app,
                        add,
                        (1, 1),
                        task_id=task_id,
                        request=self._redelivery(task_id, chain=[self.add.s(10)]),
                    )

        assert exc_info.value.requeue is True
        logger.error.assert_called_once()
        assert "deduplicated task" in logger.error.call_args[0][0]
        # Not marked successful, or the redelivery would take the early return
        # and never retry the dispatch.
        assert task_id not in successful_requests

    def test_dedup_dispatch_memory_error_is_not_turned_into_a_reject(self):
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            signature.return_value.apply_async.side_effect = MemoryError()
            with pytest.raises(MemoryError):
                trace(self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[self.add.s(10)]))

    def test_dedup_reject_survives_the_trace_task_wrapper(self):
        # trace_task() turns stray exceptions into a failure result. A Reject
        # is control flow for the consumer and has to get past it.
        add, task_id = self._redelivered_after_success()
        add.__trace__ = None

        with patch("celery.canvas.maybe_signature") as signature:
            signature.return_value.apply_async.side_effect = RuntimeError("broker down")
            with patch("celery.app.trace.logger"):
                with pytest.raises(Reject):
                    trace_task(
                        add,
                        task_id,
                        (1, 1),
                        {},
                        request=self._redelivery(task_id, chain=[self.add.s(10)]),
                        app=self.app,
                    )

    def test_dedup_from_memory_skips_dispatch(self):
        # This worker ran the task itself, so it already sent the chain.
        add, task_id = self._redelivered_after_success()
        successful_requests.add(task_id)

        with patch("celery.canvas.maybe_signature") as signature:
            apply_async = signature.return_value.apply_async = Mock()
            trace(self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[self.add.s(10)]))

        apply_async.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_async", [False, True])
    async def test_dedup_returns_the_part_of_a_chord(self, is_async):
        add, task_id = self._redelivered_after_success()
        request = self._redelivery(task_id, group="gid", chord=self.add.s(10))

        with patch.object(add.backend, "aon_chord_part_return" if is_async else "on_chord_part_return") as part_return:
            traced = (atrace if is_async else trace)(self.app, add, (1, 1), task_id=task_id, request=request)
            if is_async:
                await traced

        part_return.assert_called_once_with(ANY, states.SUCCESS, 2)
        assert part_return.call_args[0][0].id == task_id
        assert part_return.call_args[0][0].group == "gid"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_async", [False, True])
    async def test_dedup_sends_the_chain_of_a_task_without_a_trail_once(self, is_async):
        add, task_id = self._redelivered_after_success()
        add.trail = False
        request = self._redelivery(task_id, chain=[self.add.s(10)])

        with patch("celery.canvas.maybe_signature") as signature:
            signature.return_value.aapply_async = AsyncMock()
            traced = (atrace if is_async else trace)(self.app, add, (1, 1), task_id=task_id, request=request)
            if is_async:
                await traced

        signature.return_value.apply_async.assert_not_called()
        signature.return_value.aapply_async.assert_not_called()

    def test_chain_dispatch_does_not_mutate_the_request_chain(self):
        # pop() emptied the caller's list, so a retry or a redelivery traced
        # the same request with a chain one step short.
        @self.app.task(shared=False, name="t.first_step")
        def add(x, y):
            return x + y

        add.backend = CacheBackend(app=self.app, backend="memory")
        add.store_eager_result = True
        add.ignore_result = False

        chain = [self.add.s(10), self.add.s(20)]
        task_id = str(uuid4())

        with patch("celery.canvas.maybe_signature") as signature:
            signature.return_value.apply_async = Mock()
            trace(
                self.app,
                add,
                (1, 1),
                task_id=task_id,
                request={"id": task_id, "delivery_info": {"redelivered": False}, "chain": chain},
            )
            assert signature.return_value.apply_async.call_args[1]["chain"] == chain[:-1]

        assert len(chain) == 2

    @pytest.mark.asyncio
    async def test_async_dedup_dispatches_the_chain(self):
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            aapply_async = signature.return_value.aapply_async = AsyncMock()
            await atrace(
                self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[self.add.s(10)])
            )

        aapply_async.assert_awaited_once()
        args, kwargs = aapply_async.call_args
        assert args == ((2,),)
        assert kwargs["parent_id"] == task_id
        assert kwargs["root_id"] == task_id

    @pytest.mark.asyncio
    async def test_async_dedup_dispatch_failure_requeues_instead_of_acking(self):
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            signature.return_value.aapply_async = AsyncMock(side_effect=RuntimeError("broker down"))
            with patch("celery.app.trace.logger"):
                with pytest.raises(Reject) as exc_info:
                    await atrace(
                        self.app,
                        add,
                        (1, 1),
                        task_id=task_id,
                        request=self._redelivery(task_id, chain=[self.add.s(10)]),
                    )

        assert exc_info.value.requeue is True
        assert task_id not in successful_requests

    @pytest.mark.asyncio
    async def test_async_dedup_skips_dispatch_when_the_result_has_children(self):
        add, task_id = self._redelivered_after_success()
        meta = {"status": states.SUCCESS, "result": 2, "children": [self.add.s(10)]}

        with patch("celery.canvas.maybe_signature") as signature:
            aapply_async = signature.return_value.aapply_async = AsyncMock()
            with patch("celery.result.AsyncResult._get_task_meta", return_value=meta):
                await atrace(
                    self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[self.add.s(10)])
                )

        aapply_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_async_dedup_dispatch_memory_error_is_not_turned_into_a_reject(self):
        add, task_id = self._redelivered_after_success()

        with patch("celery.canvas.maybe_signature") as signature:
            signature.return_value.aapply_async = AsyncMock(side_effect=MemoryError())
            with pytest.raises(MemoryError):
                await atrace(
                    self.app, add, (1, 1), task_id=task_id, request=self._redelivery(task_id, chain=[self.add.s(10)])
                )

    @pytest.mark.asyncio
    async def test_async_chain_dispatch_does_not_mutate_the_request_chain(self):
        @self.app.task(shared=False, name="t.first_step")
        def add(x, y):
            return x + y

        add.backend = CacheBackend(app=self.app, backend="memory")
        add.store_eager_result = True
        add.ignore_result = False

        chain = [self.add.s(10), self.add.s(20)]
        task_id = str(uuid4())

        with patch("celery.canvas.maybe_signature") as signature:
            signature.return_value.aapply_async = AsyncMock()
            await atrace(
                self.app,
                add,
                (1, 1),
                task_id=task_id,
                request={"id": task_id, "delivery_info": {"redelivered": False}, "chain": chain},
            )
            assert signature.return_value.aapply_async.call_args[1]["chain"] == chain[:-1]

        assert len(chain) == 2

    @pytest.mark.parametrize("fails", [False, True])
    def test_the_pool_window_closes_before_the_outcome_is_stored(self, fails):
        events = []
        window = Mock(name="window")
        window.open.side_effect = lambda: events.append("open")
        window.close.side_effect = lambda: events.append("close")

        @self.app.task(shared=False)
        def body():
            events.append("body")
            if fails:
                raise KeyError("boom")
            return 1

        body.backend = Mock(name="backend")
        store = body.backend.mark_as_failure if fails else body.backend.mark_as_done
        store.side_effect = lambda *args, **kwargs: events.append("stored")
        token = sync_body_window.set(window)
        try:
            self.trace(body, (), {}, eager=False)
        finally:
            sync_body_window.reset(token)

        assert events == ["open", "body", "close", "stored"]

    def test_an_eager_call_leaves_the_pool_window_alone(self):
        window = Mock(name="window")
        token = sync_body_window.set(window)
        try:
            retval, _ = self.trace(self.add, (2, 2), {})
        finally:
            sync_body_window.reset(token)

        assert retval == 4
        window.open.assert_not_called()
        window.close.assert_not_called()


@pytest.mark.asyncio
class test_async_trace(TraceCase):
    """The aio pool runs build_async_tracer, not build_tracer.

    Every branch below has a sync twin in ``test_trace``; the two tracers are
    separate code paths, so a fix applied to one silently misses the other.
    """

    def teardown_method(self):
        successful_requests.clear()
        self.app.conf.worker_deduplicate_successful_tasks = False

    def atrace(self, *args, **kwargs):
        return atrace(self.app, *args, **kwargs)

    async def test_trace_successful(self):
        retval, info = await self.atrace(self.add, (2, 2), {})
        assert info is None
        assert retval == 4

    async def test_trace_before_start(self):
        @self.app.task(shared=False, before_start=Mock())
        def add_with_before_start(x, y):
            return x + y

        await self.atrace(add_with_before_start, (2, 2), {})
        add_with_before_start.before_start.assert_called()

    async def test_trace_on_success(self):
        @self.app.task(shared=False, on_success=Mock())
        def add_with_success(x, y):
            return x + y

        await self.atrace(add_with_success, (2, 2), {})
        add_with_success.on_success.assert_called()

    async def test_trace_after_return(self):
        @self.app.task(shared=False, after_return=Mock())
        def add_with_after_return(x, y):
            return x + y

        await self.atrace(add_with_after_return, (2, 2), {})
        add_with_after_return.after_return.assert_called()

    @pytest.mark.parametrize("hook", ["on_success", "after_return"])
    async def test_a_raising_success_hook_keeps_the_success(self, hook):
        @self.app.task(shared=False, **{hook: Mock(side_effect=KeyError("hook"))})
        def add(x, y):
            return x + y

        add.backend.amark_as_done = AsyncMock()
        add.backend.amark_as_failure = AsyncMock()
        on_task_success = Mock()
        signals.task_success.connect(on_task_success)
        try:
            with patch("celery.app.trace.logger") as logger:
                retval, info = await self.atrace(add, (2, 2), {}, eager=False)
        finally:
            signals.task_success.disconnect(on_task_success)

        assert (retval, info) == (4, None)
        add.backend.amark_as_failure.assert_not_called()
        on_task_success.assert_called_once()
        logger.error.assert_called_once()

    @pytest.mark.parametrize("hook", ["on_success", "after_return"])
    @pytest.mark.parametrize(("eager", "exc"), [(True, KeyError("hook")), (False, Reject("hook", requeue=True))])
    async def test_a_success_hook_error_still_propagates(self, hook, eager, exc):
        @self.app.task(shared=False, **{hook: Mock(side_effect=exc)})
        def add(x, y):
            return x + y

        add.backend.amark_as_done = AsyncMock()

        with pytest.raises(type(exc)):
            await self.atrace(add, (2, 2), {}, eager=eager)

    @pytest.mark.parametrize("always_retry", [False, True])
    async def test_an_unreachable_backend_requeues_an_acks_late_task_before_it_starts(self, always_retry):
        body = Mock()

        @self.app.task(shared=False, acks_late=True, track_started=True)
        def started():
            body()

        started.backend.always_retry = always_retry
        started.backend.max_retries = 0
        started.backend.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        started.backend._astore_result = AsyncMock(side_effect=ConnectionError("backend down"))

        with patch("celery.app.trace._STORE_RETRY_TIMEOUT", 0), pytest.raises(Reject) as excinfo:
            await self.atrace(started, (), {}, eager=False)

        assert excinfo.value.requeue is True
        body.assert_not_called()

    async def test_the_task_states_wait_out_an_outage_but_the_body_stores_do_not(self):
        tries = []

        async def store(task_id, result, state, *args, **kwargs):
            tries.append(state)
            if tries.count(state) == 1:
                raise ConnectionError("backend down")

        @self.app.task(shared=False, bind=True)
        async def progress(task_self):
            with pytest.raises(ConnectionError):
                await task_self.backend.astore_result(task_self.request.id, None, "PROGRESS", request=task_self.request)
            return 1

        progress.backend.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        progress.backend._astore_result = store

        retval, info = await self.atrace(progress, (), {}, eager=False)

        assert (retval, info) == (1, None)
        assert tries == ["PROGRESS", states.SUCCESS, states.SUCCESS]

    async def test_a_callback_the_broker_keeps_refusing_fails_the_task_after_bounded_retries(self):
        @self.app.task(shared=False)
        def link(value):
            return value

        @self.app.task(shared=False, after_return=Mock())
        def add(x, y):
            return x + y

        attempts = []
        request = {"id": "id-1", "callbacks": [link.s().set(retry_policy=UNBOUNDED_RETRY_POLICY)]}
        with refused_publishes(attempts, refusals=10):
            _, info = await self.atrace(add, (2, 2), {}, eager=False, request=request)

        assert info.state == states.FAILURE
        assert len(attempts) == _CALLBACK_PUBLISH_MAX_RETRIES + 1
        assert add.after_return.call_args.args[0] == states.FAILURE

    async def test_a_publish_from_the_task_body_keeps_its_retry_policy(self):
        @self.app.task(shared=False)
        def link(value):
            return value

        @self.app.task(shared=False)
        async def send():
            await link.aapply_async((1,), retry_policy=UNBOUNDED_RETRY_POLICY)

        attempts = []
        with refused_publishes(attempts, refusals=10):
            _, info = await self.atrace(send, (), {}, eager=False, request={"id": "id-1"})

        assert info is None
        assert len(attempts) == 11

    async def test_kwargs_that_are_not_a_mapping(self):
        with pytest.raises(InvalidTaskError):
            await self.atrace(self.add, (2, 2), ["not", "a", "mapping"])

    async def test_with_prerun_receivers(self):
        on_prerun = Mock()
        signals.task_prerun.connect(on_prerun)
        try:
            await self.atrace(self.add, (2, 2), {})
            on_prerun.assert_called()
        finally:
            signals.task_prerun.receivers[:] = []

    async def test_with_postrun_receivers(self):
        on_postrun = Mock()
        signals.task_postrun.connect(on_postrun)
        try:
            await self.atrace(self.add, (2, 2), {})
            on_postrun.assert_called()
        finally:
            signals.task_postrun.receivers[:] = []

    async def test_success_receivers_get_the_runtime(self):
        received = []

        def on_success(sender, **kwargs):
            received.append(kwargs.get("runtime"))

        signals.task_success.connect(on_success)
        try:
            ret = await build_async_tracer(self.add.name, self.add, eager=True, app=self.app)("id-1", (2, 2), {}, None)
        finally:
            signals.task_success.disconnect(on_success)
        assert received == [ret.runtime]

    async def test_the_pool_hears_when_the_body_has_raised(self):
        events = []
        self.raises.backend = Mock(name="backend")
        self.raises.backend.amark_as_failure = AsyncMock(side_effect=lambda *args, **kwargs: events.append("stored"))
        token = async_body_done.set(lambda: events.append("body done"))
        try:
            await self.atrace(self.raises, (KeyError("boom"),), {}, eager=False)
        finally:
            async_body_done.reset(token)

        assert events == ["body done", "stored"]

    async def test_an_eager_call_leaves_the_pool_hook_alone(self):
        body_done = Mock(name="body_done")
        token = async_body_done.set(body_done)
        try:
            retval, _ = await self.atrace(self.add, (2, 2), {})
        finally:
            async_body_done.reset(token)

        assert retval == 4
        body_done.assert_not_called()

    async def test_track_started_stores_the_started_state(self):
        self.add.track_started = True
        self.add.ignore_result = False
        self.add.backend = Mock(name="backend")
        self.add.backend.astore_result = AsyncMock()
        self.add.backend.amark_as_done = AsyncMock()

        await self.atrace(self.add, (2, 2), {}, eager=False)

        args, _ = self.add.backend.astore_result.call_args
        assert args[2] == states.STARTED

    async def test_when_backend_cleanup_raises(self):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        add.backend = Mock(name="backend")
        add.backend.amark_as_done = AsyncMock()
        add.backend.process_cleanup.side_effect = KeyError()

        await self.atrace(add, (2, 2), {}, eager=False)

        add.backend.process_cleanup.assert_called_with()
        add.backend.process_cleanup.side_effect = MemoryError()
        with pytest.raises(MemoryError):
            await self.atrace(add, (2, 2), {}, eager=False)

    @patch("celery.app.trace.traceback_clear")
    async def test_when_Ignore(self, mock_traceback_clear):
        @self.app.task(shared=False)
        def ignored():
            raise Ignore()

        _, info = await self.atrace(ignored, (), {})
        assert info.state == states.IGNORED
        mock_traceback_clear.assert_called()

    @patch("celery.app.trace.traceback_clear")
    async def test_when_Reject(self, mock_traceback_clear):
        @self.app.task(shared=False)
        def rejecting():
            raise Reject()

        _, info = await self.atrace(rejecting, (), {})
        assert info.state == states.REJECTED
        mock_traceback_clear.assert_called()

    @patch("celery.app.trace.traceback_clear")
    async def test_trace_Retry(self, mock_traceback_clear):
        exc = Retry("foo", "bar")
        _, info = await self.atrace(self.raises, (exc,), {})
        assert info.state == states.RETRY
        assert info.retval is exc
        mock_traceback_clear.assert_called()

    @patch("celery.app.trace.traceback_clear")
    async def test_trace_exception(self, mock_traceback_clear):
        exc = KeyError("foo")
        _, info = await self.atrace(self.raises, (exc,), {})
        assert info.state == states.FAILURE
        assert info.retval is exc
        mock_traceback_clear.assert_called()

    async def test_trace_exception_propagate(self):
        with pytest.raises(KeyError):
            await self.atrace(self.raises, (KeyError("foo"),), {}, propagate=True)

    async def test_trace_SystemExit(self):
        with pytest.raises(SystemExit):
            await self.atrace(self.raises, (SystemExit(),), {})

    @patch("celery.canvas.maybe_signature")
    async def test_callbacks__scalar(self, maybe_signature):
        sig = Mock(name="sig")
        sig.aapply_async = AsyncMock()
        maybe_signature.return_value = sig

        await self.atrace(self.add, (2, 2), {}, request={"callbacks": [sig], "root_id": "root"})

        sig.aapply_async.assert_awaited_with((4,), parent_id="id-1", root_id="root", priority=None)

    @patch("celery.canvas.maybe_signature")
    async def test_chain_proto2(self, maybe_signature):
        sig, sig2 = Mock(name="sig"), Mock(name="sig2")
        sig.aapply_async = AsyncMock()
        maybe_signature.return_value = sig

        await self.atrace(self.add, (2, 2), {}, request={"chain": [sig2, sig], "root_id": "root"})

        sig.aapply_async.assert_awaited_with((4,), parent_id="id-1", root_id="root", chain=[sig2], priority=None)

    @patch("celery.canvas.maybe_signature")
    async def test_chain_inherit_parent_priority(self, maybe_signature):
        self.app.conf.task_inherit_parent_priority = True
        sig, sig2 = Mock(name="sig"), Mock(name="sig2")
        sig.aapply_async = AsyncMock()
        maybe_signature.return_value = sig
        request = {"chain": [sig2, sig], "root_id": "root", "delivery_info": {"priority": 42}}

        await self.atrace(self.add, (2, 2), {}, request=request)

        sig.aapply_async.assert_awaited_with((4,), parent_id="id-1", root_id="root", chain=[sig2], priority=42)

    @patch("celery.canvas.maybe_signature")
    async def test_callbacks__EncodeError(self, maybe_signature):
        sig = Mock(name="sig")
        sig.aapply_async = AsyncMock(side_effect=EncodeError())
        maybe_signature.return_value = sig

        _, einfo = await self.atrace(self.add, (2, 2), {}, request={"callbacks": [sig], "root_id": "root"})

        assert einfo.state == states.FAILURE

    @patch("celery.canvas.maybe_signature")
    @patch("celery.app.trace.group.aapply_async")
    async def test_callbacks__sigs(self, group_, maybe_signature):
        """A group among the callbacks is applied on its own, so the trail is stored once."""
        sig1, sig2 = Mock(name="sig1"), Mock(name="sig2")
        sig3 = group([Mock(name="g1"), Mock(name="g2")], app=self.app)
        sig3.aapply_async = AsyncMock(name="gapply")
        maybe_signature.side_effect = lambda s, *args, **kwargs: s
        request = {"callbacks": [sig1, sig3, sig2], "root_id": "root"}

        await self.atrace(self.add, (2, 2), {}, request=request)

        group_.assert_awaited_with((4,), parent_id="id-1", root_id="root", priority=None)
        sig3.aapply_async.assert_awaited_with((4,), parent_id="id-1", root_id="root", priority=None)

    @patch("celery.canvas.maybe_signature")
    async def test_callbacks__only_groups(self, maybe_signature):
        sig1 = group([Mock(name="g1"), Mock(name="g2")], app=self.app)
        sig2 = group([Mock(name="g3"), Mock(name="g4")], app=self.app)
        sig1.aapply_async = AsyncMock(name="gapply1")
        sig2.aapply_async = AsyncMock(name="gapply2")
        maybe_signature.side_effect = lambda s, *args, **kwargs: s

        await self.atrace(self.add, (2, 2), {}, request={"callbacks": [sig1, sig2], "root_id": "root"})

        sig1.aapply_async.assert_awaited_with((4,), parent_id="id-1", root_id="root", priority=None)
        sig2.aapply_async.assert_awaited_with((4,), parent_id="id-1", root_id="root", priority=None)

    @patch("celery.app.trace.signals.task_internal_error.send")
    async def test_error_outside_the_body_is_reported_as_internal(self, send):
        """The body never ran, so there is no einfo: report it and fail the task."""
        # The real backend, not a Mock: report_internal_error runs the exception
        # through prepare_exception, and a Mock return value is not an exception.
        self.add.backend.amark_as_done = AsyncMock(side_effect=RuntimeError("backend down"))
        self.add.backend.amark_as_failure = AsyncMock()

        _, info = await self.atrace(self.add, (2, 2), {}, eager=False)

        assert send.call_count
        assert info.state == states.FAILURE

    async def test_an_internal_error_propagates_when_eager(self):
        self.add.backend = Mock(name="backend")
        self.add.backend.amark_as_done = AsyncMock(side_effect=RuntimeError("backend down"))
        self.add.ignore_result = False
        self.add.store_eager_result = True

        with pytest.raises(RuntimeError):
            await self.atrace(self.add, (2, 2), {})

    async def test_dedup_returns_early_for_a_request_already_known_successful(self):
        self.app.conf.worker_deduplicate_successful_tasks = True
        self.add.backend = Mock(name="backend", persistent=True)
        self.add.backend.amark_as_done = AsyncMock()
        self.add.acks_late = True
        successful_requests.add("id-1")

        retval, _ = await self.atrace(
            self.add,
            (2, 2),
            {},
            eager=False,
            request={"id": "id-1", "delivery_info": {"redelivered": True}},
        )

        assert retval is None
        self.add.backend.amark_as_done.assert_not_called()

    async def test_dedup_runs_the_task_when_the_result_is_not_stored(self):
        """BackendGetMetaError means nothing is known, so the redelivery is a real run."""
        self.app.conf.worker_deduplicate_successful_tasks = True
        self.add.backend = Mock(name="backend", persistent=True)
        self.add.backend.amark_as_done = AsyncMock()
        self.add.acks_late = True

        with patch("celery.app.trace.AsyncResult") as result:
            type(result.return_value).state = PropertyMock(side_effect=BackendGetMetaError("no meta"))
            retval, _ = await self.atrace(
                self.add,
                (2, 2),
                {},
                eager=False,
                request={"id": "id-1", "delivery_info": {"redelivered": True}},
            )

        assert retval == 4

    async def test_dedup_reads_the_stored_state_in_a_thread(self):
        self.app.conf.worker_deduplicate_successful_tasks = True
        self.add.acks_late = True
        loops = []

        def state():
            loops.append(current_loop())
            return PENDING

        with patch("celery.app.trace.AsyncResult") as result:
            type(result.return_value).state = PropertyMock(side_effect=state)
            await self.atrace(
                self.add, (2, 2), {}, eager=False, request={"id": "id-1", "delivery_info": {"redelivered": True}}
            )

        assert loops == [None]


class test_hooks_and_receivers_of_an_async_task(TraceCase):
    HOOKS = ("before_start", "on_success", "on_failure", "on_retry", "after_return")
    SIGNALS = ("task_prerun", "task_success", "task_failure", "task_retry", "task_postrun")

    @pytest.fixture
    def make_task(self):
        """Return a function that creates an async task with hooks and receivers, given by name."""
        connected = []

        def make_task(body, **observers):
            hooks = {name: observers[name] for name in self.HOOKS if name in observers}
            task = self.app.task(body, shared=False, **hooks)
            task.backend = Mock(
                amark_as_done=AsyncMock(), amark_as_failure=AsyncMock(), amark_as_retry=AsyncMock(), name="backend"
            )
            for name in self.SIGNALS:
                if name in observers:
                    signal = getattr(signals, name)
                    signal.connect(observers[name], sender=task, weak=False)
                    connected.append((signal, observers[name], task))
            return task

        yield make_task
        for signal, receiver, task in connected:
            signal.disconnect(receiver, sender=task)

    @pytest.mark.parametrize("variant", ["sync", "async"])
    @pytest.mark.parametrize(
        "error, end",
        [
            (None, ["on_success", "task_success", "after_return"]),
            (KeyError("foo"), ["on_failure", "task_failure", "after_return"]),
            (Retry("later"), ["on_retry", "task_retry"]),
        ],
        ids=["success", "failure", "retry"],
    )
    async def test_they_run_in_order_where_they_can_send_tasks(self, make_task, variant, error, end):
        steps = []

        def observe(name):
            def observer(*args, **kwargs):
                self.add.delay(1, 1)
                steps.append(name)

            async def aobserver(*args, **kwargs):
                await self.add.adelay(1, 1)
                steps.append(name)

            return observer if variant == "sync" else aobserver

        async def body():
            steps.append("body")
            if error is not None:
                raise error

        task = make_task(body, **{name: observe(name) for name in self.HOOKS + self.SIGNALS})

        await atrace(self.app, task, eager=False)

        assert steps == ["task_prerun", "before_start", "body", *end, "task_postrun"]

    @pytest.mark.parametrize(("variant", "name"), [("sync", "on_success"), ("async", "task_postrun")])
    async def test_a_cancel_after_the_body_keeps_the_outcome(self, make_task, variant, name):
        loop = asyncio.get_running_loop()

        async def cancel():
            tracing.cancel()

        def observer(*args, **kwargs):
            asyncio.run_coroutine_threadsafe(cancel(), loop).result(5)

        async def aobserver(*args, **kwargs):
            tracing.cancel()
            await asyncio.sleep(60)

        async def body():
            return "result"

        task = make_task(body, **{name: observer if variant == "sync" else aobserver})
        tracing = asyncio.ensure_future(atrace(self.app, task, eager=False))

        assert await tracing == ("result", None)
        task.backend.amark_as_done.assert_awaited_once()
        task.backend.amark_as_failure.assert_not_called()

    async def test_a_cancel_before_the_body_ends_the_task(self, make_task):
        body = Mock()

        async def before_start(*args):
            tracing.cancel()
            await asyncio.sleep(60)

        async def run():
            body()

        tracing = asyncio.ensure_future(atrace(self.app, make_task(run, before_start=before_start), eager=False))
        await asyncio.wait([tracing], timeout=5)

        assert tracing.done()
        body.assert_not_called()

    @pytest.mark.parametrize("error", [None, KeyError("foo"), Retry("later")], ids=["success", "failure", "retry"])
    async def test_a_task_without_them_starts_no_thread(self, make_task, error):
        async def body():
            if error is not None:
                raise error

        with patch.object(asyncio.get_running_loop(), "run_in_executor") as run_in_executor:
            _, info = await atrace(self.app, make_task(body), eager=False)

        assert (info and info.retval) is error
        run_in_executor.assert_not_called()


@pytest.mark.parametrize("build", [build_tracer, build_async_tracer], ids=["sync", "async"])
class test_both_tracers(TraceCase):
    def trace(self, build, task, args=(), request=None, **opts):
        ret = build(task.name, task, app=self.app, **opts)("id-1", args, {}, request)
        return asyncio.run(ret) if asyncio.iscoroutine(ret) else ret

    @pytest.fixture
    def body(self):
        return Mock()

    @pytest.fixture
    def guarded(self, body):
        @self.app.task(shared=False, track_started=True, max_retries=0)
        def guarded():
            body()

        guarded.backend = Mock(astore_result=AsyncMock(), amark_as_retry=AsyncMock(), amark_as_failure=AsyncMock())
        return guarded

    @pytest.mark.parametrize(
        "refusal, state",
        [(Reject(), states.REJECTED), (Ignore(), states.IGNORED), (Retry("later"), states.RETRY)],
    )
    def test_a_prerun_receiver_can_stop_the_task(self, build, guarded, body, refusal, state):
        postrun = Mock()

        def refuse(**kwargs):
            raise refusal

        signals.task_prerun.connect(refuse, sender=guarded)
        signals.task_postrun.connect(postrun, sender=guarded)
        try:
            info = self.trace(build, guarded).info
        finally:
            signals.task_prerun.disconnect(refuse, sender=guarded)
            signals.task_postrun.disconnect(postrun, sender=guarded)

        assert info.state == state
        assert info.retval is refusal
        assert postrun.call_args.kwargs["state"] == state
        body.assert_not_called()
        guarded.backend.store_result.assert_not_called()
        guarded.backend.astore_result.assert_not_called()

    @pytest.mark.parametrize("exc, expected", [(None, MaxRetriesExceededError), (KeyError("foo"), KeyError)])
    def test_a_retry_in_a_prerun_receiver_fails_a_task_with_no_retries_left(self, build, guarded, body, exc, expected):
        def retry(task, **kwargs):
            raise task.retry(exc=exc)

        signals.task_prerun.connect(retry, sender=guarded)
        try:
            info = self.trace(build, guarded).info
        finally:
            signals.task_prerun.disconnect(retry, sender=guarded)

        assert info.state == states.FAILURE
        assert isinstance(info.retval, expected)
        body.assert_not_called()

    @pytest.mark.parametrize(
        "hook, error, state",
        [("on_failure", KeyError("foo"), states.FAILURE), ("on_retry", Retry("later"), states.RETRY)],
    )
    def test_a_raising_hook_keeps_the_failure_or_retry(self, build, guarded, body, hook, error, state):
        body.side_effect = error
        setattr(guarded, hook, Mock(side_effect=RuntimeError("hook")))
        postrun = Mock()
        signals.task_postrun.connect(postrun, sender=guarded)
        try:
            info = self.trace(build, guarded).info
        finally:
            signals.task_postrun.disconnect(postrun, sender=guarded)

        backend = guarded.backend
        assert (info.state, info.retval) == (state, error)
        assert backend.mark_as_failure.call_count + backend.amark_as_failure.call_count == (state == states.FAILURE)
        assert backend.mark_as_retry.call_count + backend.amark_as_retry.call_count == (state == states.RETRY)
        assert postrun.call_args.kwargs["state"] == state

    def test_postrun_of_an_async_body_that_exits_gets_no_return_value(self, build):
        @self.app.task(shared=False)
        async def exiting():
            raise SystemExit(3)

        postrun = Mock()
        signals.task_postrun.connect(postrun, sender=exiting)
        try:
            with pytest.raises(SystemExit):
                self.trace(build, exiting)
        finally:
            signals.task_postrun.disconnect(postrun, sender=exiting)

        assert postrun.call_args.kwargs["retval"] is None

    def test_an_async_hook_of_a_sync_task_runs_to_its_end(self, build):
        ended = []

        async def on_success(self_, retval, task_id, args, kwargs):
            await asyncio.sleep(0)
            ended.append(retval)

        @self.app.task(shared=False, on_success=on_success)
        def add(x, y):
            return x + y

        self.trace(build, add, (1, 2))

        assert ended == [3]

    def test_propagate_runs_the_failure_hooks(self, build):
        exc = KeyError("foo")
        self.raises.on_failure = Mock()
        self.raises.after_return = Mock()

        with pytest.raises(KeyError):
            self.trace(
                build, self.raises, (exc,), {"id": "id-1", "args": (exc,), "kwargs": {}}, eager=True, propagate=True
            )

        self.raises.on_failure.assert_called_once_with(exc, "id-1", (exc,), {}, ANY)
        self.raises.after_return.assert_called_once_with(states.FAILURE, exc, "id-1", (exc,), {}, None)

    def test_propagate_keeps_the_error_of_the_task_when_the_hooks_raise(self, build):
        self.raises.on_failure = Mock(side_effect=RuntimeError("on_failure"))
        self.raises.after_return = Mock(side_effect=RuntimeError("after_return"))

        with pytest.raises(KeyError):
            self.trace(build, self.raises, (KeyError("foo"),), eager=True, propagate=True)

        self.raises.on_failure.assert_called_once()
        self.raises.after_return.assert_called_once()


class test_async_body_under_the_sync_tracer(TraceCase):
    """`build_tracer` with a coroutine body, which it runs on a thread of its own."""

    async def test_the_body_reads_the_request(self):
        # A thread starts with an empty context unless the caller's is copied
        # into it, and the request stack lives in one.
        seen = {}

        @self.app.task(bind=True, shared=False)
        async def peek(self_):
            seen["id"] = self_.request.id
            seen["args"] = self_.request.args
            return "ok"

        retval, info = trace(self.app, peek, (), {}, request={"id": "id-1", "args": ()})

        assert info is None
        assert retval == "ok"
        assert seen == {"id": "id-1", "args": ()}

    async def test_a_runtime_error_from_the_body_is_reported(self):
        # Catching RuntimeError around the hand-off caught the body's own, and
        # reran the spent coroutine to report asyncio's complaint about that.
        exc = RuntimeError("boom")

        @self.app.task(bind=True, shared=False)
        async def failing(self_):
            raise exc

        _, info = trace(self.app, failing, (), {}, request={"id": "id-1"})

        assert info.state == states.FAILURE
        assert info.retval is exc


class test_custom_call_under_the_async_tracer(TraceCase):
    """A task with its own ``__call__``, which only the sync tracer used to run."""

    async def test_the_async_tracer_calls_it(self):
        calls = []

        class CallingTask(Task):
            name = "test_custom_call_under_the_async_tracer"

            def __call__(self, *args, **kwargs):
                calls.append(args)
                return super().__call__(*args, **kwargs)

            async def run(self, x):
                return x * 2

        task = self.app.register_task(CallingTask())

        retval, info = await atrace(self.app, task, (3,), {})

        assert info is None
        assert retval == 6
        assert calls == [(3,)]

    def test_the_sync_tracer_calls_it_too(self):
        calls = []

        class CallingTask(Task):
            name = "test_custom_call_under_the_sync_tracer"

            def __call__(self, *args, **kwargs):
                calls.append(args)
                return super().__call__(*args, **kwargs)

            def run(self, x):
                return x * 2

        task = self.app.register_task(CallingTask())

        retval, info = trace(self.app, task, (3,), {})

        assert info is None
        assert retval == 6
        assert calls == [(3,)]


class test_TraceInfo(TraceCase):
    class TI(TraceInfo):
        __slots__ = TraceInfo.__slots__ + ("__dict__",)

    def test_handle_error_state(self):
        x = self.TI(states.FAILURE)
        x.handle_failure = Mock()
        x.handle_error_state(self.add_cast, self.add_cast.request)
        x.handle_failure.assert_called_with(
            self.add_cast,
            self.add_cast.request,
            store_errors=self.add_cast.store_errors_even_if_ignored,
            call_errbacks=True,
            report_outcome=None,
            eager=False,
        )

    def test_handle_error_state_for_eager_task(self):
        x = self.TI(states.FAILURE)
        x.handle_failure = Mock()

        x.handle_error_state(self.add, self.add.request, eager=True)
        x.handle_failure.assert_called_once_with(
            self.add,
            self.add.request,
            store_errors=False,
            call_errbacks=True,
            report_outcome=None,
            eager=True,
        )

    def test_handle_error_for_eager_saved_to_backend(self):
        x = self.TI(states.FAILURE)
        x.handle_failure = Mock()

        self.add.store_eager_result = True

        x.handle_error_state(self.add, self.add.request, eager=True)
        x.handle_failure.assert_called_with(
            self.add,
            self.add.request,
            store_errors=True,
            call_errbacks=True,
            report_outcome=None,
            eager=True,
        )

    @patch("celery.app.trace.ExceptionInfo")
    def test_handle_reject(self, ExceptionInfo):
        x = self.TI(states.FAILURE)
        x._log_error = Mock(name="log_error")
        req = Mock(name="req")
        x.handle_reject(self.add, req)
        x._log_error.assert_called_with(self.add, req, ExceptionInfo())


@pytest.mark.asyncio
class test_TraceInfo_async(TraceCase):
    """The ``a``-prefixed handlers the async tracer dispatches to.

    Twins of the ones above, and separate code paths, so a change to one
    silently misses the other.
    """

    class TI(TraceInfo):
        __slots__ = TraceInfo.__slots__ + ("__dict__",)

    async def test_ahandle_error_state(self):
        x = self.TI(states.FAILURE)
        x.ahandle_failure = AsyncMock()
        await x.ahandle_error_state(self.add_cast, self.add_cast.request)
        x.ahandle_failure.assert_awaited_with(
            self.add_cast,
            self.add_cast.request,
            store_errors=self.add_cast.store_errors_even_if_ignored,
            call_errbacks=True,
            report_outcome=None,
            eager=False,
        )

    async def test_ahandle_error_state_for_eager_task(self):
        x = self.TI(states.FAILURE)
        x.ahandle_failure = AsyncMock()

        await x.ahandle_error_state(self.add, self.add.request, eager=True)
        x.ahandle_failure.assert_awaited_once_with(
            self.add,
            self.add.request,
            store_errors=False,
            call_errbacks=True,
            report_outcome=None,
            eager=True,
        )

    async def test_ahandle_error_for_eager_saved_to_backend(self):
        x = self.TI(states.FAILURE)
        x.ahandle_failure = AsyncMock()
        self.add.store_eager_result = True

        await x.ahandle_error_state(self.add, self.add.request, eager=True)
        x.ahandle_failure.assert_awaited_with(
            self.add,
            self.add.request,
            store_errors=True,
            call_errbacks=True,
            report_outcome=None,
            eager=True,
        )

    async def test_ahandle_error_state_dispatches_a_retry(self):
        x = self.TI(states.RETRY)
        x.ahandle_retry = AsyncMock()
        await x.ahandle_error_state(self.add, self.add.request)
        x.ahandle_retry.assert_awaited_once()

    async def test_ahandle_retry_stores_the_reason(self):
        self.add.backend.amark_as_retry = AsyncMock()
        reason = Retry("retry me", KeyError("the cause"))
        x = self.TI(states.RETRY, reason)

        try:
            raise reason
        except Retry:
            einfo = await x.ahandle_retry(self.add, self.add.request)

        assert einfo.type is Retry
        args = self.add.backend.amark_as_retry.await_args
        assert args.args[1] is reason.exc

    async def test_ahandle_retry_without_store_errors_skips_the_backend(self):
        self.add.backend.amark_as_retry = AsyncMock()
        reason = Retry("retry me", KeyError("the cause"))
        x = self.TI(states.RETRY, reason)

        try:
            raise reason
        except Retry:
            await x.ahandle_retry(self.add, self.add.request, store_errors=False)

        self.add.backend.amark_as_retry.assert_not_awaited()

    async def test_ahandle_failure_marks_the_task_failed(self):
        self.add.backend.amark_as_failure = AsyncMock()
        x = self.TI(states.FAILURE)

        try:
            raise KeyError("the cause")
        except KeyError as exc:
            x.retval = exc
            einfo = await x.ahandle_failure(self.add, self.add.request)

        assert einfo.type is KeyError
        self.add.backend.amark_as_failure.assert_awaited_once()
        assert self.add.backend.amark_as_failure.await_args.kwargs["store_result"] is True

    async def test_ahandle_failure_borrows_the_traceback_being_handled(self):
        """An exception that was never raised carries no traceback of its own."""
        self.add.backend.amark_as_failure = AsyncMock()
        x = self.TI(states.FAILURE, KeyError("never raised"))

        try:
            raise RuntimeError("the one actually being handled")
        except RuntimeError:
            einfo = await x.ahandle_failure(self.add, self.add.request)

        assert einfo.exception.__traceback__ is not None


class test_stackprotection:
    def test_stackprotection(self):
        setup_worker_optimizations(self.app)
        try:

            @self.app.task(shared=False, bind=True)
            def foo(self, i):
                if i:
                    return foo(0)
                return self.request

            assert foo(1).called_directly
        finally:
            reset_worker_optimizations(self.app)

    def test_stackprotection_headers_passed_on_new_request_stack(self):
        setup_worker_optimizations(self.app)
        try:

            @self.app.task(shared=False, bind=True)
            def foo(self, i):
                if i:
                    return foo.apply(args=(i - 1,), headers=456)
                return self.request

            task = foo.apply(args=(2,), headers=123, loglevel=5)
            assert task.result.result.result.args == (0,)
            assert task.result.result.result.headers == 456
            assert task.result.result.result.loglevel == 0
        finally:
            reset_worker_optimizations(self.app)

    def test_stackprotection_headers_persisted_calling_task_directly(self):
        setup_worker_optimizations(self.app)
        try:

            @self.app.task(shared=False, bind=True)
            def foo(self, i):
                if i:
                    return foo(i - 1)
                return self.request

            task = foo.apply(args=(2,), headers=123, loglevel=5)
            assert task.result.args == (0,)
            assert task.result.headers == 123
            assert task.result.loglevel == 5
        finally:
            reset_worker_optimizations(self.app)
