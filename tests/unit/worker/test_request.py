import asyncio
import numbers
import os
import signal
import socket
import threading
from datetime import UTC, datetime, timedelta
from time import monotonic, time
from unittest.mock import ANY, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from kombu import Exchange, Queue
from kombu.transport.native_delayed_delivery import calculate_routing_key
from kombu.utils.encoding import safe_repr, safe_str
from kombu.utils.uuid import uuid

from celery import states
from celery.app.trace import (
    TraceInfo,
    build_tracer,
    fast_trace_task,
    mro_lookup,
    reset_worker_optimizations,
    setup_worker_optimizations,
    trace_task,
    trace_task_ret,
)
from celery.backends.base import BaseBackend
from celery.exceptions import (
    ExceptionInfo,
    Ignore,
    InvalidTaskError,
    Reject,
    Replaced,
    Retry,
    TaskRevokedError,
    Terminated,
    TimeLimitExceeded,
    WorkerLostError,
)
from celery.signals import before_task_publish, task_failure, task_retry, task_revoked
from celery.worker import background
from celery.worker import control
from celery.worker import request as module
from celery.worker import strategy
from celery.worker.request import Request, create_request_cls
from celery.worker.request import logger as req_logger
from celery.worker.state import revoked, revoked_stamps


class RequestCase:
    def setup_method(self):
        self.app.conf.result_serializer = "pickle"

        @self.app.task(shared=False)
        def add(x, y, **kw_):
            return x + y

        self.add = add

        @self.app.task(shared=False)
        def mytask(i, **kwargs):
            return i**i

        self.mytask = mytask

        @self.app.task(shared=False)
        def mytask_raising(i):
            raise KeyError(i)

        self.mytask_raising = mytask_raising

    def xRequest(
        self, name=None, id=None, args=None, kwargs=None, on_ack=None, on_reject=None, Request=Request, **head
    ):
        args = [1] if args is None else args
        kwargs = {"f": "x"} if kwargs is None else kwargs
        on_ack = on_ack or Mock(name="on_ack")
        on_reject = on_reject or Mock(name="on_reject")
        message = self.TaskMessage(name or self.mytask.name, id, args=args, kwargs=kwargs, **head)
        return Request(message, app=self.app, on_ack=on_ack, on_reject=on_reject)


class test_mro_lookup:
    def test_order(self):
        class A:
            pass

        class B(A):
            pass

        class C(B):
            pass

        class D(C):
            @classmethod
            def mro(cls):
                return ()

        A.x = 10
        assert mro_lookup(C, "x") == A
        assert mro_lookup(C, "x", stop={A}) is None
        B.x = 10
        assert mro_lookup(C, "x") == B
        C.x = 10
        assert mro_lookup(C, "x") == C
        assert mro_lookup(D, "x") is None


def jail(app, task_id, name, request_opts, args, kwargs):
    request = {"id": task_id}
    request.update(request_opts)
    task = app.tasks[name]
    task.__trace__ = None  # rebuild
    return trace_task(
        task,
        task_id,
        args,
        kwargs,
        request=request,
        eager=False,
        app=app,
    ).retval


class test_Retry:
    def test_retry_semipredicate(self):
        try:
            raise Exception("foo")
        except Exception as exc:
            ret = Retry("Retrying task", exc)
            assert ret.exc == exc


class test_trace_task(RequestCase):
    def test_process_cleanup_fails(self, patching):
        _logger = patching("celery.app.trace.logger")
        self.mytask.backend = Mock()
        self.mytask.backend.process_cleanup = Mock(side_effect=KeyError())
        tid = uuid()
        ret = jail(self.app, tid, self.mytask.name, {}, [2], {})
        assert ret == 4
        self.mytask.backend.mark_as_done.assert_called()
        assert "Process cleanup failed" in _logger.error.call_args[0][0]

    def test_process_cleanup_BaseException(self):
        self.mytask.backend = Mock()
        self.mytask.backend.process_cleanup = Mock(side_effect=SystemExit())
        with pytest.raises(SystemExit):
            jail(self.app, uuid(), self.mytask.name, {}, [2], {})

    def test_execute_jail_success(self):
        ret = jail(self.app, uuid(), self.mytask.name, {}, [2], {})
        assert ret == 4

    def test_marked_as_started(self):
        _started = []

        def store_result(tid, meta, state, **kwargs):
            if state == states.STARTED:
                _started.append(tid)

        self.mytask.backend.store_result = Mock(name="store_result")
        self.mytask.backend.store_result.side_effect = store_result
        self.mytask.track_started = True

        tid = uuid()
        jail(self.app, tid, self.mytask.name, {}, [2], {})
        assert tid in _started

        self.mytask.ignore_result = True
        tid = uuid()
        jail(self.app, tid, self.mytask.name, {}, [2], {})
        assert tid not in _started

    def test_execute_jail_failure(self):
        ret = jail(
            self.app,
            uuid(),
            self.mytask_raising.name,
            {},
            [4],
            {},
        )
        assert isinstance(ret, ExceptionInfo)
        assert ret.exception.args == (4,)

    def test_execute_task_ignore_result(self):
        @self.app.task(shared=False, ignore_result=True)
        def ignores_result(i):
            return i**i

        task_id = uuid()
        ret = jail(self.app, task_id, ignores_result.name, {}, [4], {})
        assert ret == 256
        assert not self.app.AsyncResult(task_id).ready()

    def test_execute_request_ignore_result(self):
        @self.app.task(shared=False)
        def ignores_result(i):
            return i**i

        task_id = uuid()
        ret = jail(self.app, task_id, ignores_result.name, {"ignore_result": True}, [4], {})
        assert ret == 256
        assert not self.app.AsyncResult(task_id).ready()

    def test_execute_request_ignore_result_false_overrides_the_task(self):
        # The task says "never store", the caller says "store this one".
        # The caller is the more specific instruction.
        @self.app.task(shared=False, ignore_result=True)
        def ignores_result(i):
            return i**i

        task_id = uuid()
        ret = jail(self.app, task_id, ignores_result.name, {"ignore_result": False}, [4], {})
        assert ret == 256
        assert self.app.AsyncResult(task_id).ready()


class test_Request(RequestCase):
    def get_request(self, sig, Request=Request, exclude_headers=None, **kwargs):
        msg = self.task_message_from_sig(self.app, sig)
        headers = None
        if exclude_headers:
            headers = msg.headers
            for header in exclude_headers:
                headers.pop(header)
        return Request(
            msg,
            on_ack=Mock(name="on_ack"),
            on_reject=Mock(name="on_reject"),
            eventer=Mock(name="eventer"),
            app=self.app,
            connection_errors=(socket.error,),
            task=sig.type,
            headers=headers,
            **kwargs,
        )

    @pytest.mark.parametrize("named_by_the_client", [True, False])
    def test_a_task_that_rabbitmq_held_knows_where_it_was_sent(self, named_by_the_client):
        self.app.amqp.queues.add(Queue("q", Exchange("tasks", "topic"), routing_key="tasks.*"))
        message = self.task_message_from_sig(self.app, self.add.s(2, 2))
        message.delivery_info = {
            "exchange": "celery_delayed_delivery",
            "routing_key": calculate_routing_key(5, "tasks.low", exchange="tasks" if named_by_the_client else None),
        }

        request = Request(message, app=self.app, task=self.add)

        assert request.delivery_info["exchange"] == "tasks"
        assert request.delivery_info["routing_key"] == "tasks.low"

    def test_shadow(self):
        assert self.get_request(self.add.s(2, 2).set(shadow="fooxyz")).name == "fooxyz"

    def test_args(self):
        args = (2, 2)
        assert self.get_request(self.add.s(*args)).args == args

    def test_kwargs(self):
        kwargs = {"1": "2", "3": "4"}
        assert self.get_request(self.add.s(**kwargs)).kwargs == kwargs

    def test_info_function(self):
        import random
        import string

        kwargs = {}
        for i in range(2):
            kwargs[str(i)] = "".join(random.choice(string.ascii_lowercase) for i in range(1000))
        assert (
            self.get_request(self.add.s(**kwargs)).info(safe=True).get("kwargs") == ""
        )  # mock message doesn't populate kwargsrepr
        assert self.get_request(self.add.s(**kwargs)).info(safe=False).get("kwargs") == kwargs
        args = []
        for i in range(2):
            args.append("".join(random.choice(string.ascii_lowercase) for i in range(1000)))
        assert (
            list(self.get_request(self.add.s(*args)).info(safe=True).get("args")) == []
        )  # mock message doesn't populate argsrepr
        assert list(self.get_request(self.add.s(*args)).info(safe=False).get("args")) == args

    def test_no_shadow_header(self):
        request = self.get_request(self.add.s(2, 2), exclude_headers=["shadow"])
        assert request.name == "tests.unit.worker.test_request.add"

    def test_invalid_eta_raises_InvalidTaskError(self):
        with pytest.raises(InvalidTaskError):
            self.get_request(self.add.s(2, 2).set(eta="12345"))

    def test_invalid_expires_raises_InvalidTaskError(self):
        with pytest.raises(InvalidTaskError):
            self.get_request(self.add.s(2, 2).set(expires="12345"))

    def test_valid_expires_with_utc_makes_aware(self):
        with patch("celery.worker.request.maybe_make_aware") as mma:
            self.get_request(self.add.s(2, 2).set(expires=10), maybe_make_aware=mma)
            mma.assert_called()

    def test_maybe_expire_when_expires_is_None(self):
        req = self.get_request(self.add.s(2, 2))
        assert not req.maybe_expire()

    @pytest.mark.parametrize(
        ("now", "expires", "should_expire"),
        [
            pytest.param(
                datetime(2026, 11, 1, 5, 45, tzinfo=UTC),
                datetime(2026, 11, 1, 6, 30, tzinfo=UTC),
                False,
                id="valid-until-second-occurrence",
            ),
            pytest.param(
                datetime(2026, 11, 1, 6, 15, tzinfo=UTC),
                datetime(2026, 11, 1, 5, 45, tzinfo=UTC),
                True,
                id="expired-in-first-occurrence",
            ),
            pytest.param(
                datetime(2026, 11, 1, 6, 30, tzinfo=UTC),
                datetime(2026, 11, 1, 6, 30, tzinfo=UTC),
                False,
                id="exact-expiration",
            ),
            pytest.param(
                datetime(2026, 11, 1, 6, 30, microsecond=1, tzinfo=UTC),
                datetime(2026, 11, 1, 6, 30, tzinfo=UTC),
                True,
                id="just-after-expiration",
            ),
        ],
    )
    def test_maybe_expire_across_dst(self, now, expires, should_expire):
        # 05:45 and 06:30 UTC are both 01:xx in New York, in the first and the
        # second occurrence of the repeated hour.
        new_york = ZoneInfo("America/New_York")
        job = self.xRequest(expires=expires.astimezone(new_york))

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.astimezone().replace(tzinfo=None)

        with patch.object(module, "datetime", FrozenDatetime):
            assert bool(job.maybe_expire()) is should_expire
        assert (job.id in revoked) is should_expire

    def test_on_retry_acks_if_late(self):
        self.add.acks_late = True
        req = self.get_request(self.add.s(2, 2))
        req.on_retry(Mock())
        req.on_ack.assert_called_with(req_logger, req.connection_errors)

    def test_on_failure_Terminated(self):
        einfo = None
        try:
            raise Terminated("9")
        except Terminated:
            einfo = ExceptionInfo()
        assert einfo is not None
        req = self.get_request(self.add.s(2, 2))
        req.on_failure(einfo)
        req.eventer.send.assert_called_with(
            "task-revoked",
            uuid=req.id,
            terminated=True,
            signum="9",
            expired=False,
        )

    def test_an_acks_late_task_that_runs_out_of_memory_is_acknowledged(self):
        try:
            raise MemoryError()
        except MemoryError:
            einfo = ExceptionInfo(internal=True)
        self.add.acks_late = True
        req = self.get_request(self.add.s(2, 2))

        req.on_failure(einfo)

        req.on_ack.assert_called_with(req_logger, req.connection_errors)

    def test_on_failure_Ignore_acknowledges(self):
        einfo = None
        try:
            raise Ignore()
        except Ignore:
            einfo = ExceptionInfo(internal=True)
        assert einfo is not None
        req = self.get_request(self.add.s(2, 2))
        req.on_failure(einfo)
        req.on_ack.assert_called_with(req_logger, req.connection_errors)

    def test_on_failure_Ignore_sends_task_ignored_event(self):
        try:
            raise Ignore()
        except Ignore:
            einfo = ExceptionInfo(internal=True)
        req = self.get_request(self.add.s(2, 2))
        req.on_failure(einfo)
        req.eventer.send.assert_called_with("task-ignored", uuid=req.id)
        req.on_ack.assert_called_with(req_logger, req.connection_errors)

    def test_on_failure_Replaced_sends_no_task_ignored_event(self):
        # A replaced task goes on under the same id: a monitor must not see it as ignored.
        try:
            raise Replaced()
        except Replaced:
            einfo = ExceptionInfo(internal=True)
        req = self.get_request(self.add.s(2, 2))
        req.on_failure(einfo)
        req.eventer.send.assert_not_called()
        req.on_ack.assert_called_with(req_logger, req.connection_errors)

    def test_on_failure_Reject_rejects(self):
        einfo = None
        try:
            raise Reject()
        except Reject:
            einfo = ExceptionInfo(internal=True)
        assert einfo is not None
        req = self.get_request(self.add.s(2, 2))
        req.on_failure(einfo)
        req.on_reject.assert_called_with(
            req_logger,
            req.connection_errors,
            False,
        )

    def test_on_failure_Reject_without_requeue_records_a_failure(self):
        # A task that rejects without requeueing will never run again, so
        # leaving the result PENDING strands anyone waiting on it.
        try:
            raise Reject("no thanks")
        except Reject:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.backend = Mock()
        req.send_event = Mock(name="send_event")

        with self.assert_signal_called(
            task_failure,
            sender=req.task,
            task_id=req.id,
            args=req.args,
            kwargs=req.kwargs,
            exception=ANY,
            traceback=ANY,
            einfo=einfo,
        ):
            req.on_failure(einfo)

        req.task.backend.mark_as_failure.assert_called_once_with(
            req.id, einfo.exception, request=req._context, store_result=True
        )
        # reject() sends task-rejected afterwards, so check the first event.
        assert req.send_event.call_args_list[0][0][0] == "task-failed"
        req.on_reject.assert_called_with(req_logger, req.connection_errors, False)

    def test_on_failure_Reject_with_requeue_records_nothing(self):
        # The broker will hand the message to someone else, so a result here
        # would be overwritten by the redelivery anyway.
        try:
            raise Reject("later", requeue=True)
        except Reject:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.backend = Mock()

        req.on_failure(einfo)

        req.task.backend.mark_as_failure.assert_not_called()

    def test_on_failure_Reject_rejects_with_requeue(self):
        einfo = None
        try:
            raise Reject(requeue=True)
        except Reject:
            einfo = ExceptionInfo(internal=True)
        assert einfo is not None
        req = self.get_request(self.add.s(2, 2))
        req.on_failure(einfo)
        req.on_reject.assert_called_with(
            req_logger,
            req.connection_errors,
            True,
        )

    def test_on_failure_WorkerLostError_rejects_with_requeue(self):
        try:
            raise WorkerLostError()
        except WorkerLostError:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.acks_late = True
        req.task.reject_on_worker_lost = True
        req.delivery_info["redelivered"] = False
        req.task.backend = Mock()

        req.on_failure(einfo)

        req.on_reject.assert_called_with(req_logger, req.connection_errors, True)
        req.task.backend.mark_as_failure.assert_not_called()

    def _lost_worker(self, retries=0, **options):
        try:
            raise WorkerLostError()
        except WorkerLostError:
            einfo = ExceptionInfo(internal=True)

        message = self.task_message_from_sig(self.app, self.add.s(2, 2).set(retries=retries, **options))
        message.properties, message.delivery_info = {}, {}
        req = Request(
            message,
            on_ack=Mock(name="on_ack"),
            on_reject=Mock(name="on_reject"),
            app=self.app,
            connection_errors=(socket.error,),
            task=self.add,
        )
        req.task.acks_late = True
        req.task.reject_on_worker_lost = True
        req.task.max_retries = 3
        return req, einfo

    def _sent_retries(self, act):
        sent = []

        def on_publish(headers=None, **kwargs):
            sent.append(headers["retries"])

        before_task_publish.connect(on_publish)
        try:
            act()
        finally:
            before_task_publish.disconnect(on_publish)
        return sent

    @pytest.mark.celery(task_retry_on_worker_lost=True)
    def test_on_failure_WorkerLostError_retry_on_worker_lost_sends_a_retry(self):
        req, einfo = self._lost_worker(retries=1)
        reasons = []

        def on_retry(reason=None, **kwargs):
            reasons.append(reason)

        task_retry.connect(on_retry)
        try:
            sent = self._sent_retries(lambda: req.on_failure(einfo))
        finally:
            task_retry.disconnect(on_retry)

        assert sent == [2]
        assert self.app.AsyncResult(req.id).state == states.RETRY
        req.on_ack.assert_called_once()
        req.on_reject.assert_not_called()
        assert isinstance(reasons[0].exc, WorkerLostError)

    @pytest.mark.celery(task_retry_on_worker_lost=True)
    def test_on_failure_WorkerLostError_retry_on_worker_lost_stores_nothing_for_an_ignored_result(self):
        req, einfo = self._lost_worker(ignore_result=True)

        sent = self._sent_retries(lambda: req.on_failure(einfo))

        assert sent == [1]
        assert self.app.AsyncResult(req.id).state == states.PENDING

    @pytest.mark.celery(task_retry_on_worker_lost=True)
    async def test_on_failure_WorkerLostError_retry_on_worker_lost_from_an_async_task(self):
        req, einfo = self._lost_worker()

        sent = self._sent_retries(lambda: req.on_failure(einfo))

        assert sent == [1]
        req.on_reject.assert_not_called()

    @pytest.mark.celery(task_retry_on_worker_lost=True)
    def test_on_failure_WorkerLostError_retry_on_worker_lost_exhausted(self):
        req, einfo = self._lost_worker(retries=3)

        sent = self._sent_retries(lambda: req.on_failure(einfo))

        assert sent == []
        assert self.app.AsyncResult(req.id).state == states.FAILURE
        req.on_reject.assert_not_called()
        req.on_ack.assert_called_once()

    @pytest.mark.celery(task_retry_on_worker_lost=True)
    @pytest.mark.parametrize(
        ("reject_on_worker_lost", "requeued", "state"), [(True, True, states.PENDING), (False, False, states.FAILURE)]
    )
    def test_on_failure_WorkerLostError_retry_on_worker_lost_send_fails(self, reject_on_worker_lost, requeued, state):
        req, einfo = self._lost_worker()
        req.task.reject_on_worker_lost = reject_on_worker_lost

        with patch("celery.canvas.Signature.apply_async", side_effect=ConnectionError("broker down")):
            req.on_failure(einfo)

        assert self.app.AsyncResult(req.id).state == state
        assert (req.on_reject.call_args == ((req_logger, req.connection_errors, True),)) is requeued

    def test_on_failure_WorkerLostError_redelivered_None(self):
        try:
            raise WorkerLostError()
        except WorkerLostError:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.acks_late = True
        req.task.reject_on_worker_lost = True
        req.delivery_info["redelivered"] = None
        req.task.backend = Mock()

        req.on_failure(einfo)

        req.on_reject.assert_called_with(req_logger, req.connection_errors, True)
        req.task.backend.mark_as_failure.assert_not_called()

    def test_on_failure_WorkerLostError_redelivered_True(self):
        try:
            raise WorkerLostError()
        except WorkerLostError:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.acks_late = False
        req.task.reject_on_worker_lost = True
        req.delivery_info["redelivered"] = True
        req.task.backend = Mock()

        with self.assert_signal_called(
            task_failure,
            sender=req.task,
            task_id=req.id,
            exception=einfo.exception,
            args=req.args,
            kwargs=req.kwargs,
            traceback=einfo.traceback,
            einfo=einfo,
        ):
            req.on_failure(einfo)

        req.task.backend.mark_as_failure.assert_called_once_with(
            req.id, einfo.exception, request=req._context, store_result=True
        )

    @pytest.mark.parametrize(
        "fail",
        [
            lambda req: req.on_failure(ExceptionInfo((WorkerLostError, WorkerLostError(), None))),
            lambda req: req.on_failure(ExceptionInfo((Reject, Reject("no", requeue=False), None))),
            lambda req: req.on_timeout(soft=False, timeout=1),
        ],
        ids=["worker_lost", "reject_without_requeue", "hard_time_limit"],
    )
    def test_task_failure_receivers_see_the_failed_request(self, patching, fail):
        patching("celery.worker.request.error")
        req = self.xRequest(tenant="acme")
        seen = []

        def on_task_failure(sender, **kwargs):
            seen.append((sender.request.id, sender.request.headers))

        task_failure.connect(on_task_failure)
        try:
            fail(req)
        finally:
            task_failure.disconnect(on_task_failure)

        assert seen == [(req.id, {"tenant": "acme"})]
        assert req.task.request_stack.top is None

    def test_on_failure_TimeLimitExceeded_acks(self):
        try:
            raise TimeLimitExceeded()
        except TimeLimitExceeded:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.acks_late = True
        req.task.acks_on_failure_or_timeout = True
        req.task.acks_on_failure = True
        req.task.acks_on_timeout = True
        req.delivery_info["redelivered"] = False
        req.task.backend = Mock()

        req.on_failure(einfo)

        req.on_ack.assert_called_with(req_logger, req.connection_errors)
        req.task.backend.mark_as_failure.assert_called_once_with(
            req.id, einfo.exception, request=req._context, store_result=True
        )

    def test_on_failure_TimeLimitExceeded_rejects_with_requeue(self):
        try:
            raise TimeLimitExceeded()
        except TimeLimitExceeded:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.acks_late = True
        req.task.acks_on_failure_or_timeout = False
        req.task.acks_on_failure = False
        req.task.acks_on_timeout = False
        req.delivery_info["redelivered"] = False
        req.task.backend = Mock()

        req.on_failure(einfo)

        req.on_reject.assert_called_with(req_logger, req.connection_errors, True)
        req.task.backend.mark_as_failure.assert_not_called()

    def test_tzlocal_is_cached(self):
        req = self.get_request(self.add.s(2, 2))
        req._tzlocal = "foo"
        assert req.tzlocal == "foo"

    def test_task_wrapper_repr(self):
        assert repr(self.xRequest())

    def test_sets_store_errors(self):
        self.mytask.ignore_result = True
        job = self.xRequest()
        assert not job.store_errors

        self.mytask.store_errors_even_if_ignored = True
        job = self.xRequest()
        assert job.store_errors

    def test_store_errors_follows_the_request_not_the_task(self):
        # store_errors read task.ignore_result directly, so a per-send
        # ignore_result had no effect on whether errors were stored.
        self.mytask.ignore_result = True
        assert self.xRequest(ignore_result=False).store_errors

        self.mytask.ignore_result = False
        assert not self.xRequest(ignore_result=True).store_errors

    def test_ignore_result_falls_back_to_the_task_when_unset(self):
        self.mytask.ignore_result = True
        assert self.xRequest().ignore_result is True

        self.mytask.ignore_result = False
        assert self.xRequest().ignore_result is False

    def test_send_event(self):
        job = self.xRequest()
        job.eventer = Mock(name=".eventer")
        job.send_event("task-frobulated")
        job.eventer.send.assert_called_with("task-frobulated", uuid=job.id)

    def test_send_events__disabled_at_task_level(self):
        job = self.xRequest()
        job.task.send_events = False
        job.eventer = Mock(name=".eventer")
        job.send_event("task-frobulated")
        job.eventer.send.assert_not_called()

    def test_on_retry(self):
        job = self.get_request(self.mytask.s(1, f="x"))
        job.eventer = Mock(name=".eventer")
        try:
            raise Retry("foo", KeyError("moofoobar"))
        except Retry:
            einfo = ExceptionInfo()
            job.on_failure(einfo)
            job.eventer.send.assert_called_with(
                "task-retried",
                uuid=job.id,
                exception=safe_repr(einfo.exception.exc),
                traceback=safe_str(einfo.traceback),
            )
            prev, module._does_info = module._does_info, False
            try:
                job.on_failure(einfo)
            finally:
                module._does_info = prev
            einfo.internal = True
            job.on_failure(einfo)

    def test_compat_properties(self):
        job = self.xRequest()
        assert job.task_id == job.id
        assert job.task_name == job.name
        job.task_id = "ID"
        assert job.id == "ID"
        job.task_name = "NAME"
        assert job.name == "NAME"

    def test_terminate__pool_ref(self):
        pool = Mock()
        signum = signal.SIGTERM
        job = self.get_request(self.mytask.s(1, f="x"))
        job._apply_result = Mock(name="_apply_result")
        with self.assert_signal_called(
            task_revoked, sender=job.task, request=job._context, terminated=True, expired=False, signum=signum
        ):
            job.time_start = monotonic()
            job.worker_pid = 314
            job.terminate(pool, signal="TERM")
            job._apply_result().terminate.assert_called_with(signum)

            job._apply_result = Mock(name="_apply_result2")
            job._apply_result.return_value = None
            job.terminate(pool, signal="TERM")

    def test_terminate__task_started(self):
        pool = Mock()
        signum = signal.SIGTERM
        job = self.get_request(self.mytask.s(1, f="x"))
        with self.assert_signal_called(
            task_revoked, sender=job.task, request=job._context, terminated=True, expired=False, signum=signum
        ):
            job.time_start = monotonic()
            job.worker_pid = 313
            job.terminate(pool, signal="TERM")
            pool.terminate_job.assert_called_with(job.id, signum, interrupt_thread=True)

    def test_cancel__pool_ref(self):
        pool = Mock()
        signum = signal.SIGTERM
        job = self.get_request(self.mytask.s(1, f="x"))
        job._apply_result = Mock(name="_apply_result")
        with self.assert_signal_called(task_retry, sender=job.task, request=job._context, einfo=None):
            job.time_start = monotonic()
            job.worker_pid = 314
            job.cancel(pool, signal="TERM")
            job._apply_result().terminate.assert_called_with(signum)

            job._apply_result = Mock(name="_apply_result2")
            job._apply_result.return_value = None
            job.cancel(pool, signal="TERM")

    def test_terminate__task_reserved(self):
        pool = Mock()
        job = self.get_request(self.mytask.s(1, f="x"))
        job.time_start = None
        job.terminate(pool, signal="TERM")
        pool.terminate_job.assert_not_called()
        assert job._terminate_on_ack == (pool, 15)
        job.terminate(pool, signal="TERM")

    def test_cancel__task_started(self):
        pool = Mock()
        signum = signal.SIGTERM
        job = self.get_request(self.mytask.s(1, f="x"))
        job._apply_result = Mock(name="_apply_result")
        with self.assert_signal_called(task_retry, sender=job.task, request=job._context, einfo=None):
            job.time_start = monotonic()
            job.worker_pid = 314
            job.cancel(pool, signal="TERM")
            job._apply_result().terminate.assert_called_with(signum)

    def test_cancel__task_reserved(self):
        pool = Mock()
        job = self.get_request(self.mytask.s(1, f="x"))
        job.time_start = None
        job.cancel(pool, signal="TERM")
        pool.terminate_job.assert_not_called()
        assert job._terminate_on_ack is None

    def test_cancel__without_emit_retry(self):
        # The broker redelivers an acks_late task by itself, so announcing
        # RETRY here only races the redelivery's own state write.
        pool = Mock()
        job = self.get_request(self.mytask.s(1, f="x"))
        job.task.backend = Mock(name="backend")
        job.task.on_retry = Mock(name="on_retry")
        job.time_start = monotonic()
        job.worker_pid = 314

        handler = Mock(name="task_retry_handler")
        task_retry.connect(handler)
        try:
            job.cancel(pool, signal="TERM", emit_retry=False)
        finally:
            task_retry.disconnect(handler)

        job.task.backend.mark_as_retry.assert_not_called()
        job.task.on_retry.assert_not_called()
        handler.assert_not_called()
        # Still cancelled, and still announced as such.
        assert job._already_cancelled

    def test_cancel__an_acknowledged_task_is_stored_as_failed(self):
        pool = Mock(name="pool")
        job = self.get_request(self.mytask.s(1, f="x"))
        job.task.on_retry = Mock(name="on_retry")
        job.time_start = monotonic()
        job.acknowledge()

        retried = Mock(name="task_retry_handler")
        task_retry.connect(retried)
        try:
            with self.assert_signal_called(
                task_failure,
                sender=job.task,
                task_id=job.id,
                exception=ANY,
                args=job.args,
                kwargs=job.kwargs,
                traceback=ANY,
                einfo=ANY,
            ) as failed:
                job.cancel(pool, signal="TERM")
        finally:
            task_retry.disconnect(retried)

        assert self.mytask.backend.get_state(job.id) == states.FAILURE
        assert isinstance(self.mytask.backend.get_result(job.id), WorkerLostError)
        assert isinstance(failed.call_args.kwargs["exception"], WorkerLostError)
        job.task.on_retry.assert_not_called()
        retried.assert_not_called()
        events = [c.args[0] for c in job.eventer.send.call_args_list]
        assert events == ["task-cancelled", "task-failed"]

    async def test_cancel__does_not_hold_the_loop_while_the_failure_is_stored(self, monkeypatch):
        release, released = threading.Event(), []
        monkeypatch.setattr(
            self.mytask.backend, "mark_as_failure", lambda *args, **kwargs: released.append(release.wait(2))
        )
        job = self.get_request(self.mytask.s(1, f="x"))
        job.time_start = monotonic()
        job.acknowledge()

        job.cancel(Mock(name="pool"), signal="TERM")
        release.set()
        await asyncio.gather(*tuple(background._running))

        assert released == [True]

    def test_cancel__an_unacknowledged_task_is_stored_as_retry(self):
        pool = Mock(name="pool")
        job = self.get_request(self.mytask.s(1, f="x"))
        job.task.on_retry = Mock(name="on_retry")
        job.time_start = monotonic()

        job.cancel(pool, signal="TERM")

        assert self.mytask.backend.get_state(job.id) == states.RETRY
        job.task.on_retry.assert_called_once()

    def test_cancel__a_job_the_pool_cannot_stop_reports_its_own_outcome(self):
        pool = Mock(name="pool")
        pool.terminate_job.return_value = False
        job = self.get_request(self.mytask.s(1, f="x"))
        job.task.backend = Mock(name="backend")
        job.eventer = Mock(name="eventer")
        job.time_start = monotonic()

        job.cancel(pool, signal="TERM")

        job.task.backend.mark_as_retry.assert_not_called()
        job.eventer.send.assert_not_called()
        assert not job._already_cancelled

    def test_revoked_expires_expired(self):
        job = self.get_request(self.mytask.s(1, f="x").set(expires=datetime.now(UTC) - timedelta(days=1)))
        with self.assert_signal_called(
            task_revoked, sender=job.task, request=job._context, terminated=False, expired=True, signum=None
        ):
            job.revoked()
            assert job.id in revoked
            self.app.set_current()
            assert self.mytask.backend.get_state(job.id) == states.REVOKED

    def test_revoked_expires_not_expired(self):
        job = self.xRequest(
            expires=datetime.now(UTC) + timedelta(days=1),
        )
        job.revoked()
        assert job.id not in revoked
        assert self.mytask.backend.get_state(job.id) != states.REVOKED

    def test_revoked_expires_ignore_result(self):
        self.mytask.ignore_result = True
        job = self.xRequest(
            expires=datetime.now(UTC) - timedelta(days=1),
        )
        job.revoked()
        assert job.id in revoked
        assert self.mytask.backend.get_state(job.id) != states.REVOKED

    def test_already_revoked(self):
        job = self.xRequest()
        job._already_revoked = True
        assert job.revoked()

    def test_revoked(self):
        job = self.xRequest()
        with self.assert_signal_called(
            task_revoked, sender=job.task, request=job._context, terminated=False, expired=False, signum=None
        ):
            revoked.add(job.id)
            assert job.revoked()
            assert job._already_revoked
            assert job.acknowledged

    @pytest.mark.parametrize(
        "header_to_revoke",
        [
            {"header_A": "value_1"},
            {"header_B": ["value_2", "value_3"]},
            {"header_C": ("value_2", "value_3")},
            {"header_D": {"value_2", "value_3"}},
            {"header_E": [1, "2", 3.0]},
        ],
    )
    def test_revoked_by_stamped_headers(self, header_to_revoke):
        revoked_stamps.clear()
        job = self.xRequest()
        stamps = header_to_revoke
        stamped_headers = list(header_to_revoke.keys())
        job._message.headers["stamps"] = stamps
        job._message.headers["stamped_headers"] = stamped_headers
        job._request_dict["stamps"] = stamps
        job._request_dict["stamped_headers"] = stamped_headers
        with self.assert_signal_called(
            task_revoked, sender=job.task, request=job._context, terminated=False, expired=False, signum=None
        ):
            revoked_stamps.update(stamps)
            assert job.revoked()
            assert job._already_revoked
            assert job.acknowledged

    @pytest.mark.parametrize(
        ("stamps", "is_revoked"),
        [
            ({"header_A": "kept", "header_B": "gone"}, True),
            ({"header_B": "gone"}, True),
            ({"header_A": "kept"}, False),
        ],
        ids=["second_header_revoked", "first_header_without_value", "second_header_without_value"],
    )
    def test_revoked_by_any_of_its_stamped_headers(self, stamps, is_revoked):
        job = self.xRequest()
        job._message.headers["stamps"] = job._request_dict["stamps"] = stamps
        job._message.headers["stamped_headers"] = job._request_dict["stamped_headers"] = ["header_A", "header_B"]
        revoked_stamps.clear()
        revoked_stamps.update({"header_A": ["other"], "header_B": ["gone"]})
        try:
            assert job.revoked() is is_revoked
        finally:
            revoked_stamps.clear()

    def test_execute_does_not_execute_revoked(self):
        ran = []

        @self.app.task(name="test_execute_revoked", shared=False)
        def marker(i, **kwargs):
            ran.append(i)

        job = self.xRequest(name="test_execute_revoked")
        revoked.add(job.id)

        assert job.execute() is None

        assert ran == []
        assert job._already_revoked
        assert self.app.backend.get_task_meta(job.id)["status"] == states.REVOKED

    def test_execute_acks_late(self):
        self.mytask_raising.acks_late = True
        job = self.xRequest(
            name=self.mytask_raising.name,
            kwargs={},
        )
        job.execute()
        assert job.acknowledged
        job.execute()

    def test_execute_using_pool_does_not_execute_revoked(self):
        job = self.xRequest()
        revoked.add(job.id)
        with pytest.raises(TaskRevokedError):
            job.execute_using_pool(None)

    def test_on_accepted_acks_early(self):
        job = self.xRequest()
        job.on_accepted(pid=os.getpid(), time_accepted=monotonic())
        assert job.acknowledged
        prev, module._does_debug = module._does_debug, False
        try:
            job.on_accepted(pid=os.getpid(), time_accepted=monotonic())
        finally:
            module._does_debug = prev

    def test_on_accepted_acks_late(self):
        job = self.xRequest()
        self.mytask.acks_late = True
        job.on_accepted(pid=os.getpid(), time_accepted=monotonic())
        assert not job.acknowledged

    def test_on_accepted_terminates(self):
        signum = signal.SIGTERM
        pool = Mock()
        job = self.xRequest()
        with self.assert_signal_called(
            task_revoked, sender=job.task, request=job._context, terminated=True, expired=False, signum=signum
        ):
            job.terminate(pool, signal="TERM")
            assert not pool.terminate_job.call_count
            job.on_accepted(pid=314, time_accepted=monotonic())
            pool.terminate_job.assert_called_with(job.id, signum, interrupt_thread=True)

    def test_on_accepted_time_start(self):
        job = self.xRequest()
        job.on_accepted(pid=os.getpid(), time_accepted=monotonic())
        assert time() - job.time_start < 1

    def test_on_success_acks_early(self):
        job = self.xRequest()
        job.time_start = 1
        job.on_success((0, 42, 0.001))
        prev, module._does_info = module._does_info, False
        try:
            job.on_success((0, 42, 0.001))
            assert not job.acknowledged
        finally:
            module._does_info = prev

    def test_on_success_BaseException(self):
        job = self.xRequest()
        job.time_start = 1
        with pytest.raises(SystemExit):
            try:
                raise SystemExit()
            except SystemExit:
                job.on_success((1, ExceptionInfo(), 0.01))
            else:
                raise AssertionError()

    def test_on_success_eventer(self):
        job = self.xRequest()
        job.time_start = 1
        job.eventer = Mock()
        job.eventer.send = Mock()
        job.on_success((0, 42, 0.001))
        job.eventer.send.assert_called()

    def test_on_success_when_failure(self):
        job = self.xRequest()
        job.time_start = 1
        job.on_failure = Mock()
        try:
            raise KeyError("foo")
        except Exception:
            job.on_success((1, ExceptionInfo(), 0.001))
            job.on_failure.assert_called()

    def test_on_success_acks_late(self):
        job = self.xRequest()
        job.time_start = 1
        self.mytask.acks_late = True
        job.on_success((0, 42, 0.001))
        assert job.acknowledged

    def test_on_failure_WorkerLostError(self):

        def get_ei():
            try:
                raise WorkerLostError("do re mi")
            except WorkerLostError:
                return ExceptionInfo()

        job = self.xRequest()
        exc_info = get_ei()
        job.on_failure(exc_info)
        self.app.set_current()
        assert self.mytask.backend.get_state(job.id) == states.FAILURE

        self.mytask.ignore_result = True
        exc_info = get_ei()
        job = self.xRequest()
        job.on_failure(exc_info)
        assert self.mytask.backend.get_state(job.id) == states.PENDING

    def test_on_failure_acks_late_reject_on_worker_lost_enabled(self):
        try:
            raise WorkerLostError()
        except WorkerLostError:
            exc_info = ExceptionInfo()
        self.mytask.acks_late = True
        self.mytask.reject_on_worker_lost = True

        job = self.xRequest()
        job.delivery_info["redelivered"] = False
        job.on_failure(exc_info)

        assert self.mytask.backend.get_state(job.id) == states.PENDING

        job = self.xRequest()
        job.delivery_info["redelivered"] = True
        job.on_failure(exc_info)

        assert self.mytask.backend.get_state(job.id) == states.PENDING

    def test_on_failure_acks_late(self):
        job = self.xRequest()
        job.time_start = 1
        self.mytask.acks_late = True
        try:
            raise KeyError("foo")
        except KeyError:
            exc_info = ExceptionInfo()
            job.on_failure(exc_info)
        assert job.acknowledged

    def test_on_failure_acks_on_failure_or_timeout_disabled_for_task(self):
        job = self.xRequest()
        job.time_start = 1
        job._on_reject = Mock()
        self.mytask.acks_late = True
        self.mytask.acks_on_failure_or_timeout = False
        self.mytask.acks_on_failure = False  # as bind() would set
        self.mytask.acks_on_timeout = False  # as bind() would set
        try:
            raise KeyError("foo")
        except KeyError:
            exc_info = ExceptionInfo()
            job.on_failure(exc_info)

        assert job.acknowledged is True
        job._on_reject.assert_called_with(req_logger, job.connection_errors, False)

    def test_on_failure_acks_on_failure_or_timeout_enabled_for_task(self):
        job = self.xRequest()
        job.time_start = 1
        self.mytask.acks_late = True
        self.mytask.acks_on_failure_or_timeout = True
        self.mytask.acks_on_failure = True  # as bind() would set
        self.mytask.acks_on_timeout = True  # as bind() would set
        try:
            raise KeyError("foo")
        except KeyError:
            exc_info = ExceptionInfo()
            job.on_failure(exc_info)
        assert job.acknowledged is True

    def test_on_failure_acks_on_failure_or_timeout_disabled(self):
        self.app.conf.acks_on_failure_or_timeout = False
        job = self.xRequest()
        job.time_start = 1
        self.mytask.acks_late = True
        self.mytask.acks_on_failure_or_timeout = False
        self.mytask.acks_on_failure = False  # as bind() would set
        self.mytask.acks_on_timeout = False  # as bind() would set
        try:
            raise KeyError("foo")
        except KeyError:
            exc_info = ExceptionInfo()
            job.on_failure(exc_info)
        assert job.acknowledged is True
        job._on_reject.assert_called_with(req_logger, job.connection_errors, False)
        self.app.conf.acks_on_failure_or_timeout = True

    def test_on_failure_acks_on_failure_or_timeout_enabled(self):
        self.app.conf.acks_on_failure_or_timeout = True
        job = self.xRequest()
        job.time_start = 1
        self.mytask.acks_late = True
        try:
            raise KeyError("foo")
        except KeyError:
            exc_info = ExceptionInfo()
            job.on_failure(exc_info)
        assert job.acknowledged is True

    def test_on_failure_task_cancelled(self):
        job = self.xRequest()
        job.eventer = Mock()
        job.time_start = 1
        job._already_cancelled = True

        try:
            raise Terminated()
        except Terminated:
            exc_info = ExceptionInfo()

            job.on_failure(exc_info)

        job.on_failure(exc_info)
        assert not job.eventer.send.called

    def test_from_message_invalid_kwargs(self):
        m = self.TaskMessage(self.mytask.name, args=(), kwargs="foo")
        req = Request(m, app=self.app)
        with pytest.raises(InvalidTaskError):
            raise req.execute().exception

    def test_on_hard_timeout_acks_late(self, patching):
        error = patching("celery.worker.request.error")

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.task.acks_late = True
        job.task.acks_on_timeout = True
        job.on_timeout(soft=False, timeout=1337)
        assert "Hard time limit" in error.call_args[0][0]
        assert self.mytask.backend.get_state(job.id) == states.FAILURE
        job.acknowledge.assert_called_with()

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.task.acks_late = False
        job.on_timeout(soft=False, timeout=1335)
        job.acknowledge.assert_not_called()

    def test_on_hard_timeout_runs_async_hooks(self, patching):
        patching("celery.worker.request.error")
        ran = []

        async def on_failure(exc, *args):
            await asyncio.sleep(0)
            ran.append(("on_failure", type(exc)))

        async def after_return(state, *args):
            await asyncio.sleep(0)
            ran.append(("after_return", state))

        job = self.xRequest()
        with patch.multiple(job.task, on_failure=on_failure, after_return=after_return):
            job.on_timeout(soft=False, timeout=1337)

        assert ran == [("on_failure", TimeLimitExceeded), ("after_return", states.FAILURE)]

    def test_on_hard_timeout_acks_on_failure_or_timeout(self, patching):
        error = patching("celery.worker.request.error")

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.task.acks_late = True
        job.task.acks_on_failure_or_timeout = True
        job.task.acks_on_timeout = True
        job.on_timeout(soft=False, timeout=1337)
        assert "Hard time limit" in error.call_args[0][0]
        assert self.mytask.backend.get_state(job.id) == states.FAILURE
        job.acknowledge.assert_called_with()

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.task.acks_late = False
        job.task.acks_on_failure_or_timeout = True
        job.task.acks_on_timeout = True
        job.on_timeout(soft=False, timeout=1335)
        job.acknowledge.assert_not_called()

    def test_on_hard_timeout_acks_on_timeout_is_independent_of_acks_on_failure(self, patching):
        # The two flags used to be one, so a task that wanted failures acked
        # but timeouts requeued had no way to say so.
        patching("celery.worker.request.error")

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.reject = Mock(name="reject")
        job.task.acks_late = True
        job.task.acks_on_timeout = True
        job.task.acks_on_failure = False
        job.on_timeout(soft=False, timeout=1337)
        job.acknowledge.assert_called_with()
        job.reject.assert_not_called()

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.reject = Mock(name="reject")
        job.task.acks_late = True
        job.task.acks_on_timeout = False
        job.task.acks_on_failure = True
        job.on_timeout(soft=False, timeout=1337)
        job.acknowledge.assert_not_called()
        job.reject.assert_called_once_with(requeue=True)

    def test_on_failure_timelimit_reads_acks_on_timeout_not_acks_on_failure(self):
        try:
            raise TimeLimitExceeded()
        except TimeLimitExceeded:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.acks_late = True
        req.task.acks_on_failure = True
        req.task.acks_on_timeout = False
        req.delivery_info["redelivered"] = False
        req.task.backend = Mock()

        req.on_failure(einfo)

        req.on_reject.assert_called_with(req_logger, req.connection_errors, True)
        req.on_ack.assert_not_called()

    def test_on_failure_reads_acks_on_failure_not_acks_on_timeout(self):
        try:
            raise KeyError("foo")
        except KeyError:
            einfo = ExceptionInfo(internal=True)

        req = self.get_request(self.add.s(2, 2))
        req.task.acks_late = True
        req.task.acks_on_failure = True
        req.task.acks_on_timeout = False
        req.delivery_info["redelivered"] = False
        req.task.backend = Mock()

        req.on_failure(einfo)

        req.on_ack.assert_called_with(req_logger, req.connection_errors)

    def test_bind_derives_the_new_ack_flags_from_the_old_one(self):
        # An app that only knows the combined setting must keep behaving the
        # same way once the split lands.
        @self.app.task(shared=False, acks_on_failure_or_timeout=False)
        def combined_off():
            pass

        assert combined_off.acks_on_failure is False
        assert combined_off.acks_on_timeout is False

        @self.app.task(shared=False)
        def unset():
            pass

        assert unset.acks_on_failure is True
        assert unset.acks_on_timeout is True

    @pytest.mark.parametrize(
        ("name", "acks_on_failure", "acks_on_timeout"),
        [
            ("acks_on_failure_or_timeout", False, False),
            ("acks_on_failure", False, True),
            ("acks_on_timeout", True, False),
        ],
    )
    def test_bind_takes_the_ack_flags_from_task_annotations(self, name, acks_on_failure, acks_on_timeout):
        self.app.conf.task_annotations = {"*": {name: False}}

        @self.app.task(shared=False)
        def annotated():
            pass

        assert annotated.acks_on_failure is acks_on_failure
        assert annotated.acks_on_timeout is acks_on_timeout

    def test_on_hard_timeout_during_cold_shutdown(self, patching):
        # A cold shutdown terminates running tasks on purpose and the broker
        # redelivers them, so a FAILURE here reports something that never
        # happened.
        from celery.worker import state as worker_state

        error = patching("celery.worker.request.error")

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.task.acks_late = True
        job.task.acks_on_failure_or_timeout = True

        worker_state.should_terminate = True
        try:
            job.on_timeout(soft=False, timeout=1337)
        finally:
            worker_state.should_terminate = None

        error.assert_not_called()
        assert self.mytask.backend.get_state(job.id) == states.PENDING
        # The message still has to be acked, or it sits unacked on the broker.
        job.acknowledge.assert_called_with()

    def test_on_hard_timeout_runs_the_failure_hooks(self, patching):
        # Only the backend used to be updated, so errbacks, on_failure and the
        # task_failure signal never fired for a task killed by the time limit.
        patching("celery.worker.request.error")

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.send_event = Mock(name="send_event")
        job.task.on_failure = Mock(name="on_failure")

        with self.assert_signal_called(
            task_failure,
            sender=job.task,
            task_id=job.id,
            args=job.args,
            kwargs=job.kwargs,
            exception=ANY,
            traceback=ANY,
            einfo=ANY,
        ):
            job.on_timeout(soft=False, timeout=1337)

        exc, task_id, args, kwargs, einfo = job.task.on_failure.call_args[0]
        assert isinstance(exc, TimeLimitExceeded)
        assert task_id == job.id
        assert einfo.type is TimeLimitExceeded

        assert job.send_event.call_args[0][0] == "task-failed"

    def test_on_hard_timeout_of_a_requeued_task_reports_no_failure(self, caplog):
        job = self.xRequest()
        job.task.acks_late = True
        job.task.acks_on_timeout = False
        job.send_event = Mock(name="send_event")
        job.task.backend = Mock(name="backend")
        job.task.on_failure = Mock(name="on_failure")
        job.task.after_return = Mock(name="after_return")
        on_task_failure = Mock(name="on_task_failure")

        task_failure.connect(on_task_failure)
        try:
            job.on_timeout(soft=False, timeout=1337)
        finally:
            task_failure.disconnect(on_task_failure)

        assert "Hard time limit (1337s) exceeded" in caplog.text
        assert "the task goes back to the queue" in caplog.text
        job.on_reject.assert_called_once_with(req_logger, job.connection_errors, True)
        job.send_event.assert_called_once_with("task-rejected", requeue=True)
        job.task.backend.mark_as_failure.assert_not_called()
        job.task.on_failure.assert_not_called()
        job.task.after_return.assert_not_called()
        on_task_failure.assert_not_called()

    def test_on_soft_timeout(self, patching):
        warn = patching("celery.worker.request.warn")

        job = self.xRequest()
        job.acknowledge = Mock(name="ack")
        job.task.acks_late = True
        job.on_timeout(soft=True, timeout=1337)
        assert "Soft time limit" in warn.call_args[0][0]
        assert self.mytask.backend.get_state(job.id) == states.PENDING
        job.acknowledge.assert_not_called()

        self.mytask.ignore_result = True
        job = self.xRequest()
        job.on_timeout(soft=True, timeout=1336)
        assert self.mytask.backend.get_state(job.id) == states.PENDING

    def test_fast_trace_task(self):
        assert self.app.use_fast_trace_task is False
        setup_worker_optimizations(self.app)
        assert self.app.use_fast_trace_task is True
        tid = uuid()
        message = self.TaskMessage(self.mytask.name, tid, args=[4])
        assert len(message.payload) == 3
        try:
            self.mytask.__trace__ = build_tracer(
                self.mytask.name,
                self.mytask,
                self.app.loader,
                "test",
                app=self.app,
            )
            failed, res, runtime = fast_trace_task(
                self.mytask.name, tid, message.headers, message.body, message.content_type, message.content_encoding
            )
            assert not failed
            assert res == repr(4**4)
            assert runtime is not None
            assert isinstance(runtime, numbers.Real)
        finally:
            reset_worker_optimizations(self.app)
            assert self.app.use_fast_trace_task is False
        delattr(self.mytask, "__trace__")
        failed, res, runtime = trace_task_ret(
            self.mytask.name,
            tid,
            message.headers,
            message.body,
            message.content_type,
            message.content_encoding,
            app=self.app,
        )
        assert not failed
        assert res == repr(4**4)
        assert runtime is not None
        assert isinstance(runtime, numbers.Real)

    def test_trace_task_ret(self):
        self.mytask.__trace__ = build_tracer(
            self.mytask.name,
            self.mytask,
            self.app.loader,
            "test",
            app=self.app,
        )
        tid = uuid()
        message = self.TaskMessage(self.mytask.name, tid, args=[4])
        _, R, _ = trace_task_ret(
            self.mytask.name,
            tid,
            message.headers,
            message.body,
            message.content_type,
            message.content_encoding,
            app=self.app,
        )
        assert repr(4**4) == R

    def test_trace_task_ret__no_trace(self):
        try:
            delattr(self.mytask, "__trace__")
        except AttributeError:
            pass
        tid = uuid()
        message = self.TaskMessage(self.mytask.name, tid, args=[4])
        _, R, _ = trace_task_ret(
            self.mytask.name,
            tid,
            message.headers,
            message.body,
            message.content_type,
            message.content_encoding,
            app=self.app,
        )
        assert repr(4**4) == R

    def test_trace_catches_exception(self):

        @self.app.task(request=None, shared=False)
        def raising():
            raise KeyError("baz")

        with pytest.warns(RuntimeWarning):
            res = trace_task(raising, uuid(), [], {}, app=self.app)[0]
            assert isinstance(res, ExceptionInfo)

    def test_worker_task_trace_handle_retry(self):
        tid = uuid()
        self.mytask.push_request(id=tid)
        try:
            raise ValueError("foo")
        except Exception as exc:
            try:
                raise Retry(str(exc), exc=exc)
            except Retry as exc:
                w = TraceInfo(states.RETRY, exc)
                w.handle_retry(
                    self.mytask,
                    self.mytask.request,
                    store_errors=False,
                )
                assert self.mytask.backend.get_state(tid) == states.PENDING
                w.handle_retry(
                    self.mytask,
                    self.mytask.request,
                    store_errors=True,
                )
                assert self.mytask.backend.get_state(tid) == states.RETRY
        finally:
            self.mytask.pop_request()

    def test_worker_task_trace_handle_failure(self):
        tid = uuid()
        self.mytask.push_request()
        try:
            self.mytask.request.id = tid
            try:
                raise ValueError("foo")
            except Exception as exc:
                w = TraceInfo(states.FAILURE, exc)
                w.handle_failure(
                    self.mytask,
                    self.mytask.request,
                    store_errors=False,
                )
                assert self.mytask.backend.get_state(tid) == states.PENDING
                w.handle_failure(
                    self.mytask,
                    self.mytask.request,
                    store_errors=True,
                )
                assert self.mytask.backend.get_state(tid) == states.FAILURE
        finally:
            self.mytask.pop_request()

    def test_from_message(self):
        us = "æØåveéðƒeæ"
        tid = uuid()
        m = self.TaskMessage(
            self.mytask.name,
            tid,
            args=[2],
            kwargs={us: "bar"},
        )
        job = Request(m, app=self.app)
        assert isinstance(job, Request)
        assert job.name == self.mytask.name
        assert job.id == tid
        assert job.message is m

    def test_from_message_empty_args(self):
        tid = uuid()
        m = self.TaskMessage(self.mytask.name, tid, args=[], kwargs={})
        job = Request(m, app=self.app)
        assert isinstance(job, Request)

    def test_from_message_missing_required_fields(self):
        m = self.TaskMessage(self.mytask.name)
        m.headers.clear()
        with pytest.raises(KeyError):
            Request(m, app=self.app)

    def test_from_message_nonexistant_task(self):
        m = self.TaskMessage(
            "cu.mytask.doesnotexist",
            args=[2],
            kwargs={"æØåveéðƒeæ": "bar"},
        )
        with pytest.raises(KeyError):
            Request(m, app=self.app)

    def test_execute(self):
        tid = uuid()
        job = self.xRequest(id=tid, args=[4], kwargs={})
        assert job.execute() == 256
        meta = self.mytask.backend.get_task_meta(tid)
        assert meta["status"] == states.SUCCESS
        assert meta["result"] == 256

    def test_execute_backend_error_acks_late(self):
        """direct call to execute should reject task in case of internal failure."""
        tid = uuid()
        self.mytask.acks_late = True
        job = self.xRequest(id=tid, args=[4], kwargs={})
        job._on_reject = Mock()
        job._on_ack = Mock()
        self.mytask.backend = BaseBackend(app=self.app)
        self.mytask.backend.mark_as_done = Mock()
        self.mytask.backend.mark_as_done.side_effect = Exception()
        self.mytask.backend.mark_as_failure = Mock()
        self.mytask.backend.mark_as_failure.side_effect = Exception()

        job.execute()

        assert job.acknowledged
        job._on_reject.assert_called_once()
        job._on_ack.assert_not_called()

    def test_execute_success_no_kwargs(self):

        @self.app.task  # traverses coverage for decorator without parens
        def mytask_no_kwargs(i):
            return i**i

        tid = uuid()
        job = self.xRequest(
            name=mytask_no_kwargs.name,
            id=tid,
            args=[4],
            kwargs={},
        )
        assert job.execute() == 256
        meta = mytask_no_kwargs.backend.get_task_meta(tid)
        assert meta["result"] == 256
        assert meta["status"] == states.SUCCESS

    def test_execute_ack(self):
        scratch = {"ACK": False}

        def on_ack(*args, **kwargs):
            scratch["ACK"] = True

        tid = uuid()
        job = self.xRequest(id=tid, args=[4], on_ack=on_ack)
        assert job.execute() == 256
        meta = self.mytask.backend.get_task_meta(tid)
        assert scratch["ACK"]
        assert meta["result"] == 256
        assert meta["status"] == states.SUCCESS

    def test_execute_fail(self):
        tid = uuid()
        job = self.xRequest(
            name=self.mytask_raising.name,
            id=tid,
            args=[4],
            kwargs={},
        )
        assert isinstance(job.execute(), ExceptionInfo)
        assert self.mytask_raising.backend.serializer == "pickle"
        meta = self.mytask_raising.backend.get_task_meta(tid)
        assert meta["status"] == states.FAILURE
        assert isinstance(meta["result"], KeyError)

    def test_execute_using_pool(self):
        tid = uuid()
        job = self.xRequest(id=tid, args=[4])
        p = Mock()
        job.execute_using_pool(p)
        p.apply_async.assert_called_once()
        trace = p.apply_async.call_args[0][0]
        assert trace == trace_task_ret
        args = p.apply_async.call_args[1]["args"]
        assert args[0] == self.mytask.name
        assert args[1] == tid
        assert args[2] == job.request_dict
        assert args[3] == job.message.body

    def test_execute_using_pool_fast_trace_task(self):
        self.app.use_fast_trace_task = True
        tid = uuid()
        job = self.xRequest(id=tid, args=[4])
        p = Mock()
        job.execute_using_pool(p)
        p.apply_async.assert_called_once()
        trace = p.apply_async.call_args[0][0]
        assert trace == fast_trace_task
        args = p.apply_async.call_args[1]["args"]
        assert args[0] == self.mytask.name
        assert args[1] == tid
        assert args[2] == job.request_dict
        assert args[3] == job.message.body

    def _test_on_failure(self, exception, **kwargs):
        tid = uuid()
        job = self.xRequest(id=tid, args=[4])
        job.send_event = Mock(name="send_event")
        job.task.backend.mark_as_failure = Mock(name="mark_as_failure")
        try:
            raise exception
        except type(exception):
            exc_info = ExceptionInfo()
            job.on_failure(exc_info, **kwargs)
            job.send_event.assert_called()
        return job

    def test_on_failure(self):
        self._test_on_failure(Exception("Inside unit tests"))

    def test_on_failure__unicode_exception(self):
        self._test_on_failure(Exception("Бобры атакуют"))

    def test_on_failure__WorkerLostError(self):
        exc = WorkerLostError()
        job = self._test_on_failure(exc)
        job.task.backend.mark_as_failure.assert_called_with(
            job.id,
            exc,
            request=job._context,
            store_result=True,
        )

    def test_on_failure__return_ok(self):
        self._test_on_failure(KeyError(), return_ok=True)

    def test_reject(self):
        job = self.xRequest(id=uuid())
        job.on_reject = Mock(name="on_reject")
        job.reject(requeue=True)
        job.on_reject.assert_called_with(
            req_logger,
            job.connection_errors,
            True,
        )
        assert job.acknowledged
        job.on_reject.reset_mock()
        job.reject(requeue=True)
        job.on_reject.assert_not_called()

    def test_group(self):
        gid = uuid()
        job = self.xRequest(id=uuid(), group=gid)
        assert job.group == gid

    def test_group_index(self):
        group_index = 42
        job = self.xRequest(id=uuid(), group_index=group_index)
        assert job.group_index == group_index


class test_create_request_class(RequestCase):
    def setup_method(self):
        self.task = Mock(name="task", _sent_time_limits=None)
        self.pool = Mock(name="pool")
        self.eventer = Mock(name="eventer")
        super().setup_method()

    def create_request_cls(self, **kwargs):
        return create_request_cls(Request, self.task, self.pool, "foo", self.eventer, app=self.app, **kwargs)

    def zRequest(self, Request=None, revoked_tasks=None, ref=None, **kwargs):
        return self.xRequest(
            Request=Request
            or self.create_request_cls(
                ref=ref,
                revoked_tasks=revoked_tasks,
            ),
            **kwargs,
        )

    def test_on_success(self):
        self.zRequest(id=uuid()).on_success((False, "hey", 3.1222))

    def test_on_success__SystemExit(self, errors=(SystemExit, KeyboardInterrupt)):
        for exc in errors:
            einfo = None
            try:
                raise exc()
            except exc:
                einfo = ExceptionInfo()
            with pytest.raises(exc):
                self.zRequest(id=uuid()).on_success((True, einfo, 1.0))

    def test_on_success__calls_failure(self):
        job = self.zRequest(id=uuid())
        einfo = Mock(name="einfo")
        job.on_failure = Mock(name="on_failure")
        job.on_success((True, einfo, 1.0))
        job.on_failure.assert_called_with(einfo, return_ok=True)

    def test_on_success__acks_late_enabled(self):
        self.task.acks_late = True
        job = self.zRequest(id=uuid())
        job.acknowledge = Mock(name="ack")
        job.on_success((False, "foo", 1.0))
        job.acknowledge.assert_called_with()

    def test_on_success__acks_late_disabled(self):
        self.task.acks_late = False
        job = self.zRequest(id=uuid())
        job.acknowledge = Mock(name="ack")
        job.on_success((False, "foo", 1.0))
        job.acknowledge.assert_not_called()

    def test_on_success__no_events(self):
        self.eventer = None
        job = self.zRequest(id=uuid())
        job.send_event = Mock(name="send_event")
        job.on_success((False, "foo", 1.0))
        job.send_event.assert_not_called()

    def test_on_success__with_events(self):
        job = self.zRequest(id=uuid())
        job.send_event = Mock(name="send_event")
        job.on_success((False, "foo", 1.0))
        job.send_event.assert_called_with(
            "task-succeeded",
            result="foo",
            runtime=1.0,
        )

    def test_execute_using_pool__revoked(self):
        tid = uuid()
        job = self.zRequest(id=tid, revoked_tasks={tid})
        job.revoked = Mock()
        job.revoked.return_value = True
        with pytest.raises(TaskRevokedError):
            job.execute_using_pool(self.pool)

    def test_execute_using_pool__expired(self):
        tid = uuid()
        job = self.zRequest(id=tid, revoked_tasks=set())
        job.expires = 1232133
        job.revoked = Mock()
        job.revoked.return_value = True
        with pytest.raises(TaskRevokedError):
            job.execute_using_pool(self.pool)

    def test_execute_using_pool(self):
        weakref_ref = Mock(name="weakref.ref")
        job = self.zRequest(id=uuid(), revoked_tasks=set(), ref=weakref_ref)
        job.execute_using_pool(self.pool)
        self.pool.apply_async.assert_called_with(
            trace_task_ret,
            args=(job.type, job.id, job.request_dict, job.body, job.content_type, job.content_encoding),
            accept_callback=job.on_accepted,
            timeout_callback=job.on_timeout,
            callback=job.on_success,
            error_callback=job.on_failure,
            soft_timeout=self.task.soft_time_limit,
            timeout=self.task.time_limit,
            correlation_id=job.id,
        )
        assert job._apply_result
        weakref_ref.assert_called_with(self.pool.apply_async())
        assert job._apply_result is weakref_ref()

    @pytest.mark.parametrize(
        ("sent", "applied", "prepared"),
        [
            ([None, None], (30, 10), True),
            ([60, 50], (30, 10), True),
            ([60, 5], (30, 5), True),
            ([20, 50], (20, 10), False),
        ],
        ids=["no limits", "limits of the task", "own soft limit", "own hard limit without a prepared class"],
    )
    def test_limits_set_by_a_command_apply_to_the_tasks_that_start_after_it(self, sent, applied, prepared):
        @self.app.task(shared=False, time_limit=60, soft_time_limit=50)
        def limited():
            pass

        self.task = limited
        ref = Mock(name="weakref.ref")
        job = self.xRequest(
            limited.name,
            id=uuid(),
            timelimit=sent,
            Request=self.create_request_cls(ref=ref, revoked_tasks=set()) if prepared else Request,
        )

        control.time_limit(Mock(app=self.app), limited.name, hard=30, soft=10)
        job.execute_using_pool(self.pool)

        options = self.pool.apply_async.call_args.kwargs
        assert (options["timeout"], options["soft_timeout"]) == applied

    def test_execute_using_pool_with_use_fast_trace_task(self):
        self.app.use_fast_trace_task = True
        weakref_ref = Mock(name="weakref.ref")
        job = self.zRequest(id=uuid(), revoked_tasks=set(), ref=weakref_ref)
        job.execute_using_pool(self.pool)
        self.pool.apply_async.assert_called_with(
            fast_trace_task,
            args=(job.type, job.id, job.request_dict, job.body, job.content_type, job.content_encoding),
            accept_callback=job.on_accepted,
            timeout_callback=job.on_timeout,
            callback=job.on_success,
            error_callback=job.on_failure,
            soft_timeout=self.task.soft_time_limit,
            timeout=self.task.time_limit,
            correlation_id=job.id,
        )
        assert job._apply_result
        weakref_ref.assert_called_with(self.pool.apply_async())
        assert job._apply_result is weakref_ref()

    def test_execute_using_pool_with_none_timelimit_header(self):
        weakref_ref = Mock(name="weakref.ref")
        job = self.zRequest(id=uuid(), revoked_tasks=set(), ref=weakref_ref, headers={"timelimit": None})
        job.execute_using_pool(self.pool)
        self.pool.apply_async.assert_called_with(
            trace_task_ret,
            args=(job.type, job.id, job.request_dict, job.body, job.content_type, job.content_encoding),
            accept_callback=job.on_accepted,
            timeout_callback=job.on_timeout,
            callback=job.on_success,
            error_callback=job.on_failure,
            soft_timeout=self.task.soft_time_limit,
            timeout=self.task.time_limit,
            correlation_id=job.id,
        )
        assert job._apply_result
        weakref_ref.assert_called_with(self.pool.apply_async())
        assert job._apply_result is weakref_ref()

    def test_execute_using_pool__defaults_of_hybrid_to_proto2(self):
        weakref_ref = Mock(name="weakref.ref")
        headers = strategy.hybrid_to_proto2(Mock(headers=None), {"id": uuid(), "task": self.mytask.name})[1]
        job = self.zRequest(revoked_tasks=set(), ref=weakref_ref, **headers)
        job.execute_using_pool(self.pool)
        assert job._apply_result
        weakref_ref.assert_called_with(self.pool.apply_async())
        assert job._apply_result is weakref_ref()
