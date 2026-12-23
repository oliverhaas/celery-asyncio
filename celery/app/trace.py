# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Trace task execution.

This module defines how the task execution is traced:
errors are recorded, handlers are applied and so on.
"""

import asyncio
import inspect
import logging
import os
import sys
import time
from collections import namedtuple
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from warnings import warn

from kombu.exceptions import EncodeError
from kombu.serialization import loads as loads_message
from kombu.serialization import prepare_accept_content
from kombu.utils.encoding import safe_repr, safe_str

from celery import current_app, group, signals, states
from celery._state import _task_stack
from celery.app.amqp import _callback_publish_retry
from celery.app.task import Context, EagerReplaced
from celery.app.task import Task as BaseTask
from celery.app.task import get_actual_ignore_result
from celery.app.utils import is_async_task
from celery.backends.base import _store_retry
from celery.exceptions import (
    BackendGetMetaError,
    ExceptionInfo,
    ExceptionWithTraceback,
    Ignore,
    InvalidTaskError,
    Reject,
    Retry,
    TaskPredicate,
)
from celery.result import AsyncResult
from celery.utils.log import get_logger
from celery.utils.nodenames import gethostname
from celery.utils.objects import mro_lookup
from celery.utils.saferepr import saferepr
from celery.utils.serialization import get_pickleable_etype, get_pickleable_exception, get_pickled_exception
from celery.utils.threads import call_in_thread, run_coroutine

# ## ---
# This is the heart of the worker, the inner loop so to speak.
# It used to be split up into nice little classes and methods,
# but in the end it only resulted in bad performance and horrible tracebacks,
# so instead we now use one closure per task class.

# We cache globals and attribute lookups, so disable this warning.
# We know what we're doing...


__all__ = (
    "TraceInfo",
    "build_tracer",
    "build_async_tracer",
    "trace_task",
    "setup_worker_optimizations",
    "reset_worker_optimizations",
)

from celery.worker.state import _lock as _state_lock
from celery.worker.state import successful_requests

logger = get_logger(__name__)

#: Format string used to log task receipt.
LOG_RECEIVED = """\
Task %(name)s[%(id)s] received\
"""

#: Format string used to log task success.
LOG_SUCCESS = """\
Task %(name)s[%(id)s] succeeded in %(runtime)ss: %(return_value)s\
"""

#: Format string used to log task failure.
LOG_FAILURE = """\
Task %(name)s[%(id)s] %(description)s: %(exc)s\
"""

#: Format string used to log task internal error.
LOG_INTERNAL_ERROR = """\
Task %(name)s[%(id)s] %(description)s: %(exc)s\
"""

#: Format string used to log task ignored.
LOG_IGNORED = """\
Task %(name)s[%(id)s] %(description)s\
"""

#: Format string used to log task rejected.
LOG_REJECTED = """\
Task %(name)s[%(id)s] %(exc)s\
"""

#: Format string used to log task retry.
LOG_RETRY = """\
Task %(name)s[%(id)s] retry: %(exc)s\
"""

log_policy_t = namedtuple(
    "log_policy_t",
    ("format", "description", "severity", "traceback", "mail"),
)

log_policy_reject = log_policy_t(LOG_REJECTED, "rejected", logging.WARNING, 1, 1)
log_policy_ignore = log_policy_t(LOG_IGNORED, "ignored", logging.INFO, 0, 0)
log_policy_internal = log_policy_t(
    LOG_INTERNAL_ERROR,
    "INTERNAL ERROR",
    logging.CRITICAL,
    1,
    1,
)
log_policy_expected = log_policy_t(
    LOG_FAILURE,
    "raised expected",
    logging.INFO,
    0,
    0,
)
log_policy_unexpected = log_policy_t(
    LOG_FAILURE,
    "raised unexpected",
    logging.ERROR,
    1,
    1,
)

send_prerun = signals.task_prerun.send
send_postrun = signals.task_postrun.send
send_success = signals.task_success.send
STARTED = states.STARTED
SUCCESS = states.SUCCESS
IGNORED = states.IGNORED
REJECTED = states.REJECTED
RETRY = states.RETRY
FAILURE = states.FAILURE
EXCEPTION_STATES = states.EXCEPTION_STATES
IGNORE_STATES = frozenset({IGNORED, RETRY, REJECTED})

#: set by :func:`setup_worker_optimizations`
_localized: list[Any] = []
_patched: dict[str, Any] = {}

trace_ok_t = namedtuple("trace_ok_t", ("retval", "info", "runtime", "retstr"))

#: Set by the pool: returns the exception a cancellation stands for (soft time
#: limit), or None when it is a termination that has to propagate.
async_cancellation_reason: ContextVar[Callable[[], BaseException | None] | None] = ContextVar(
    "async_cancellation_reason",
    default=None,
)

#: Set by the pool: called after the task body has returned or raised. The
#: outcome is decided from then on, and cancelling would only lose its report.
#: Raises CancelledError for a job that was cancelled before that.
async_body_done: ContextVar[Callable[[], None] | None] = ContextVar(
    "async_body_done",
    default=None,
)

#: Set by the pool for a sync task: opened as the task body starts and closed
#: after it returns or raises. The pool raises in the thread only in between.
sync_body_window: ContextVar[Any] = ContextVar(
    "sync_body_window",
    default=None,
)

#: Set by the pool to receive the stored outcome: ``(0, result repr, runtime)`` or
#: ``(1, ExceptionInfo, None)``. A task that exits the worker afterwards keeps it.
task_outcome: ContextVar[Callable[[tuple[int, Any, float | None]], None] | None] = ContextVar(
    "task_outcome",
    default=None,
)

#: How long a task's state stores keep retrying while the result backend is unreachable, so a
#: short outage loses neither the task nor its result. An acks_late task that still cannot store
#: STARTED is then requeued.
_STORE_RETRY_TIMEOUT = 20.0

#: How long before the task's time limit that wait stops, so the task is requeued, not interrupted.
_STORE_RETRY_LIMIT_MARGIN = 1.0

#: How long a retry waits for the store of its RETRY state, which only informs: it is sent without it.
_RETRY_STATE_TIMEOUT = 5.0


def info(fmt, context):
    """Log 'fmt % context' with severity 'INFO'.

    'context' is also passed in extra with key 'data' for custom handlers.
    """
    logger.info(fmt, context, extra={"data": context})


def task_has_custom(task, attr):
    """Return true if the task overrides ``attr``."""
    return mro_lookup(task.__class__, attr, stop={BaseTask, object}, monkey_patched=["celery.app.task"])


def get_log_policy(task, einfo, exc):
    if isinstance(exc, Reject):
        return log_policy_reject
    elif isinstance(exc, Ignore):
        return log_policy_ignore
    elif einfo.internal:
        return log_policy_internal
    else:
        if task.throws and isinstance(exc, task.throws):
            return log_policy_expected
        return log_policy_unexpected


def get_task_name(request, default):
    """Use 'shadow' in request for the task name if applicable."""
    # request.shadow could be None or an empty string.
    # If so, we should use default.
    return getattr(request, "shadow", None) or default


def prerun_refusal(responses, req):
    """Return what a ``task_prerun`` receiver raised to stop the task, if anything.

    That is ``Reject``, ``Ignore``, ``Retry``, or the error of a retry with no retries left.
    """
    for _, response in responses:
        if isinstance(response, TaskPredicate) or (req._retries_used_up and isinstance(response, Exception)):
            return response
    return None


def _call_hook(task, hook, *args):
    """Call a hook of a sync task; an ``async def`` one runs to its end in an event loop of its own."""
    result = hook(*args)
    if asyncio.iscoroutine(result):
        run_coroutine(result, task.app)


async def _acall_hook(hook, *args, drop_cancel=False):
    """Call a hook of an async task: an ``async def`` one on the event loop, another one in a thread as it may block."""
    if getattr(hook, "__module__", None) == BaseTask.__module__:
        # Not overridden, so it does nothing.
        return
    if inspect.iscoroutinefunction(hook):
        await hook(*args)
        return
    result = await call_in_thread(hook, *args, drop_cancel=drop_cancel)
    if asyncio.iscoroutine(result):
        await result


def _call_end_hook(task, req, name, *args, eager=False):
    """Call a hook of a task whose outcome is stored: its error must not record another one."""
    try:
        _call_hook(task, getattr(task, name), *args)
    except Reject, MemoryError:
        raise
    except Exception as exc:
        # Eager callers still see the error.
        if eager:
            raise
        _log_hook_error(task, req, name, exc)
        traceback_clear(exc)


async def _acall_end_hook(task, req, name, *args, eager=False):
    """Async version of :func:`_call_end_hook`."""
    try:
        await _acall_hook(getattr(task, name), *args, drop_cancel=not eager)
    except Reject, MemoryError:
        raise
    except (Exception, asyncio.CancelledError) as exc:
        if eager:
            raise
        _log_hook_error(task, req, name, exc)
        traceback_clear(exc)


def _log_hook_error(task, req, name, exc):
    logger.error("Task %s[%s] %s handler raised: %r", get_task_name(req, task.name), req.id, name, exc, exc_info=exc)


def _failure_hooks(req, exc):
    """Return the hooks of a failed eager task whose exception goes to the caller, with their arguments."""
    return (
        ("on_failure", (exc, req.id, req.args, req.kwargs, ExceptionInfo())),
        ("after_return", (FAILURE, exc, req.id, req.args, req.kwargs, None)),
    )


def run_failure_hooks(task, req, exc):
    """Run the hooks of a failed eager task whose exception goes to the caller."""
    for name, args in _failure_hooks(req, exc):
        try:
            _call_hook(task, getattr(task, name), *args)
        except Exception as hook_exc:
            # The caller has to get the error of the task, not this one.
            _log_hook_error(task, req, name, hook_exc)


async def arun_failure_hooks(task, req, exc):
    """Async version of :func:`run_failure_hooks`."""
    for name, args in _failure_hooks(req, exc):
        try:
            await _acall_hook(getattr(task, name), *args)
        except Exception as hook_exc:
            _log_hook_error(task, req, name, hook_exc)


@contextmanager
def _storing_retry(task, req, retry):
    retry._stored = True
    token = _store_retry.set((_RETRY_STATE_TIMEOUT, time.monotonic() + _RETRY_STATE_TIMEOUT))
    try:
        yield
    except Exception as exc:
        logger.warning("Task %s[%s] retries without a stored RETRY: %r", get_task_name(req, task.name), req.id, exc)
    finally:
        _store_retry.reset(token)


def store_retry(task, req, retry, traceback):
    """Store the RETRY state of a run before its retry is sent."""
    with _storing_retry(task, req, retry):
        task.backend.mark_as_retry(req.id, retry.exc, traceback, request=req)


async def astore_retry(task, req, retry, traceback):
    """Async version of :func:`store_retry`."""
    with _storing_retry(task, req, retry):
        async with asyncio.timeout(_RETRY_STATE_TIMEOUT):
            await task.backend.amark_as_retry(req.id, retry.exc, traceback, request=req)


class TraceInfo:
    """Information about task execution."""

    __slots__ = ("retval", "state")

    def __init__(self, state, retval=None):
        self.state = state
        self.retval = retval

    def handle_error_state(self, task, req, eager=False, call_errbacks=True):
        if get_actual_ignore_result(task, req):
            store_errors = task.store_errors_even_if_ignored
        elif eager and task.store_eager_result:
            store_errors = True
        else:
            store_errors = not eager

        return {
            RETRY: self.handle_retry,
            FAILURE: self.handle_failure,
        }[self.state](
            task,
            req,
            store_errors=store_errors,
            call_errbacks=call_errbacks,
            report_outcome=None if eager else task_outcome.get(),
            eager=eager,
        )

    def handle_reject(self, task, req, **kwargs):
        self._log_error(task, req, ExceptionInfo())

    def handle_ignore(self, task, req, **kwargs):
        self._log_error(task, req, ExceptionInfo())

    def handle_retry(self, task, req, store_errors=True, report_outcome=None, eager=False, **kwargs):
        """Handle retry exception."""
        # the exception raised is the Retry semi-predicate,
        # and it's exc' attribute is the original exception raised (if any).
        type_, _, tb = sys.exc_info()
        einfo = None
        try:
            reason = self.retval
            einfo = ExceptionInfo((type_, reason, tb))
            if store_errors and not reason._stored:
                task.backend.mark_as_retry(
                    req.id,
                    reason.exc,
                    einfo.traceback,
                    request=req,
                )
            if report_outcome is not None:
                report_outcome((1, einfo, None))
            _call_end_hook(task, req, "on_retry", reason.exc, req.id, req.args, req.kwargs, einfo, eager=eager)
            signals.task_retry.send(sender=task, request=req, reason=reason, einfo=einfo)
            info(
                LOG_RETRY,
                {
                    "id": req.id,
                    "name": get_task_name(req, task.name),
                    "exc": str(reason),
                },
            )
            # MEMORY LEAK FIX: Clear traceback frames to prevent memory retention (Issue #8882)
            traceback_clear(einfo.exception)
            return einfo
        finally:
            # MEMORY LEAK FIX: Clean up direct traceback reference to prevent
            # retention of frame objects and their local variables (Issue #8882)
            if tb is not None:
                del tb

    def handle_failure(self, task, req, store_errors=True, call_errbacks=True, report_outcome=None, eager=False):
        """Handle exception."""
        orig_exc = self.retval
        tb_ref = None

        try:
            exc = get_pickleable_exception(orig_exc)
            if exc.__traceback__ is None:
                # `get_pickleable_exception` may have created a new exception without
                # a traceback.
                _, _, tb_ref = sys.exc_info()
                exc.__traceback__ = tb_ref

            exc_type = get_pickleable_etype(type(orig_exc))

            # make sure we only send pickleable exceptions back to parent.
            einfo = ExceptionInfo(exc_info=(exc_type, exc, exc.__traceback__))

            task.backend.mark_as_failure(
                req.id,
                exc,
                einfo.traceback,
                request=req,
                store_result=store_errors,
                call_errbacks=call_errbacks,
            )
            # Stored and its errbacks run: a task that exits from here on has failed, not been lost.
            if report_outcome is not None:
                report_outcome((1, einfo, None))

            _call_end_hook(task, req, "on_failure", exc, req.id, req.args, req.kwargs, einfo, eager=eager)
            signals.task_failure.send(
                sender=task,
                task_id=req.id,
                exception=exc,
                args=req.args,
                kwargs=req.kwargs,
                traceback=exc.__traceback__,
                einfo=einfo,
            )
            self._log_error(task, req, einfo)
            # MEMORY LEAK FIX: Clear traceback frames to prevent memory retention (Issue #8882)
            traceback_clear(exc)
            # Note: We return einfo, so we can't clean it up here
            # The calling function is responsible for cleanup
            return einfo
        finally:
            # MEMORY LEAK FIX: Clean up any direct traceback references we may have created
            # to prevent retention of frame objects and their local variables (Issue #8882)
            if tb_ref is not None:
                del tb_ref

    async def ahandle_error_state(self, task, req, eager=False, call_errbacks=True):
        """Async version of handle_error_state."""
        if get_actual_ignore_result(task, req):
            store_errors = task.store_errors_even_if_ignored
        elif eager and task.store_eager_result:
            store_errors = True
        else:
            store_errors = not eager

        return await {
            RETRY: self.ahandle_retry,
            FAILURE: self.ahandle_failure,
        }[self.state](
            task,
            req,
            store_errors=store_errors,
            call_errbacks=call_errbacks,
            report_outcome=None if eager else task_outcome.get(),
            eager=eager,
        )

    async def ahandle_retry(self, task, req, store_errors=True, report_outcome=None, eager=False, **kwargs):
        """Async version of handle_retry."""
        type_, _, tb = sys.exc_info()
        einfo = None
        try:
            reason = self.retval
            einfo = ExceptionInfo((type_, reason, tb))
            if store_errors and not reason._stored:
                await task.backend.amark_as_retry(
                    req.id,
                    reason.exc,
                    einfo.traceback,
                    request=req,
                )
            if report_outcome is not None:
                report_outcome((1, einfo, None))
            await _acall_end_hook(task, req, "on_retry", reason.exc, req.id, req.args, req.kwargs, einfo, eager=eager)
            await signals.task_retry._asend(
                task, {"request": req, "reason": reason, "einfo": einfo}, drop_cancel=not eager
            )
            info(
                LOG_RETRY,
                {
                    "id": req.id,
                    "name": get_task_name(req, task.name),
                    "exc": str(reason),
                },
            )
            traceback_clear(einfo.exception)
            return einfo
        finally:
            if tb is not None:
                del tb

    async def ahandle_failure(self, task, req, store_errors=True, call_errbacks=True, report_outcome=None, eager=False):
        """Async version of handle_failure."""
        orig_exc = self.retval
        tb_ref = None
        try:
            exc = get_pickleable_exception(orig_exc)
            if exc.__traceback__ is None:
                _, _, tb_ref = sys.exc_info()
                exc.__traceback__ = tb_ref
            exc_type = get_pickleable_etype(type(orig_exc))
            einfo = ExceptionInfo(exc_info=(exc_type, exc, exc.__traceback__))

            await task.backend.amark_as_failure(
                req.id,
                exc,
                einfo.traceback,
                request=req,
                store_result=store_errors,
                call_errbacks=call_errbacks,
            )
            # Stored and its errbacks run: a task that exits from here on has failed, not been lost.
            if report_outcome is not None:
                report_outcome((1, einfo, None))

            await _acall_end_hook(task, req, "on_failure", exc, req.id, req.args, req.kwargs, einfo, eager=eager)
            await signals.task_failure._asend(
                task,
                {
                    "task_id": req.id,
                    "exception": exc,
                    "args": req.args,
                    "kwargs": req.kwargs,
                    "traceback": exc.__traceback__,
                    "einfo": einfo,
                },
                drop_cancel=not eager,
            )
            self._log_error(task, req, einfo)
            traceback_clear(exc)
            return einfo
        finally:
            if tb_ref is not None:
                del tb_ref

    def _log_error(self, task, req, einfo):
        eobj = get_pickled_exception(einfo.exception)
        if isinstance(eobj, ExceptionWithTraceback):
            eobj = eobj.exc
        exception, traceback, exc_info, sargs, skwargs = (
            safe_repr(eobj),
            safe_str(einfo.traceback),
            einfo.exc_info,
            req.get("argsrepr") or safe_repr(req.args),
            req.get("kwargsrepr") or safe_repr(req.kwargs),
        )
        policy = get_log_policy(task, einfo, eobj)

        context = {
            "hostname": req.hostname,
            "id": req.id,
            "name": get_task_name(req, task.name),
            "exc": exception,
            "traceback": traceback,
            "args": sargs,
            "kwargs": skwargs,
            "description": policy.description,
            "internal": einfo.internal,
        }

        logger.log(
            policy.severity,
            policy.format.strip(),
            context,
            exc_info=exc_info if policy.traceback else None,
            extra={"data": context},
        )


def traceback_clear(exc=None):
    """Clear traceback frames to prevent memory leaks.

    MEMORY LEAK FIX: This function helps break reference cycles between
    traceback objects and frame objects that can prevent garbage collection.
    Clearing frames releases local variables that may be holding large objects.
    """
    # Cleared Tb, but einfo still has a reference to Traceback.
    # exc cleans up the Traceback at the last moment that can be revealed.
    tb = None
    if exc is not None:
        if hasattr(exc, "__traceback__"):
            tb = exc.__traceback__
        else:
            _, _, tb = sys.exc_info()
    else:
        _, _, tb = sys.exc_info()

    while tb is not None:
        try:
            # MEMORY LEAK FIX: tb.tb_frame.clear() clears ALL frame data including
            # local variables, which is more efficient than accessing f_locals separately.
            # Removed redundant tb.tb_frame.f_locals access that was creating unnecessary references.
            tb.tb_frame.clear()
        except RuntimeError:
            # Ignore the exception raised if the frame is still executing.
            pass
        tb = tb.tb_next


def build_tracer(
    name,
    task,
    loader=None,
    hostname=None,
    Info=TraceInfo,
    eager=False,
    propagate=False,
    app=None,
    monotonic=time.monotonic,
    trace_ok_t=trace_ok_t,
    IGNORE_STATES=IGNORE_STATES,
):
    """Return a function that traces task execution.

    Catches all exceptions and updates result backend with the
    state and result.

    If the call was successful, it saves the result to the task result
    backend, and sets the task status to `"SUCCESS"`.

    If the call raises :exc:`~@Retry`, it extracts
    the original exception, uses that as the result and sets the task state
    to `"RETRY"`.

    If the call results in an exception, it saves the exception as the task
    result, and sets the task state to `"FAILURE"`.

    Return a function that takes the following arguments:

        :param uuid: The id of the task.
        :param args: List of positional args to pass on to the function.
        :param kwargs: Keyword arguments mapping to pass on to the function.
        :keyword request: Request dict.

    """

    # If the task doesn't define a custom __call__ method
    # we optimize it away by simply calling the run method directly,
    # saving the extra method call and a line less in the stack trace.
    fun = task if task_has_custom(task, "__call__") else task.run

    loader = loader or app.loader
    deduplicate_successful_tasks = (
        (app.conf.task_acks_late or task.acks_late)
        and app.conf.worker_deduplicate_successful_tasks
        and app.backend.persistent
    )

    hostname = hostname or gethostname()
    inherit_parent_priority = app.conf.task_inherit_parent_priority

    loader_task_init = loader.on_task_init
    loader_cleanup = loader.on_process_cleanup

    task_before_start = None
    task_on_success = None
    task_after_return = None
    if task_has_custom(task, "before_start"):
        task_before_start = task.before_start
    if task_has_custom(task, "on_success"):
        task_on_success = task.on_success
    if task_has_custom(task, "after_return"):
        task_after_return = task.after_return

    pid = os.getpid()

    request_stack = task.request_stack
    push_request = request_stack.push
    pop_request = request_stack.pop
    push_task = _task_stack.push
    pop_task = _task_stack.pop
    # Intentionally cached at build time for performance: this runs per-task
    # in the hot path.  If the log level changes at runtime the cached value
    # will be stale, but the trade-off is acceptable.
    _does_info = logger.isEnabledFor(logging.INFO)
    resultrepr_maxsize = task.resultrepr_maxsize

    prerun_receivers = signals.task_prerun.receivers
    postrun_receivers = signals.task_postrun.receivers
    success_receivers = signals.task_success.receivers

    from celery import canvas

    signature = canvas.maybe_signature  # maybe_ does not clone if already

    def on_error(request, exc, state=FAILURE, call_errbacks=True):
        if propagate:
            if state == FAILURE:
                run_failure_hooks(task, request, exc)
            raise
        I = Info(state, exc)
        R = I.handle_error_state(
            task,
            request,
            eager=eager,
            call_errbacks=call_errbacks,
        )
        return I, R, I.state, I.retval

    def _dispatch_callbacks_and_chain(retval, callbacks, chain, parent_id, root_id, priority):
        """Send the link callbacks and the next chain step for a finished task.

        Only the dispatch. No lifecycle signals, no ``mark_as_done``: callers
        do those themselves.

        Dispatch is not atomic. If the callbacks go out and the chain step
        then fails, a requeue re-sends the callbacks, which is what
        at-least-once delivery already means everywhere else.
        """
        # groups are called inline and will store trail separately, so need
        # to call them separately so that the trail's not added multiple
        # times :( (Issue #1936)
        if callbacks:
            if len(callbacks) > 1:
                sigs, groups = [], []
                for sig in callbacks:
                    sig = signature(sig, app=app)
                    if isinstance(sig, group):
                        groups.append(sig)
                    else:
                        sigs.append(sig)
                for group_ in groups:
                    group_.apply_async((retval,), parent_id=parent_id, root_id=root_id, priority=priority)
                if sigs:
                    group(sigs, app=app).apply_async((retval,), parent_id=parent_id, root_id=root_id, priority=priority)
            else:
                signature(callbacks[0], app=app).apply_async(
                    (retval,), parent_id=parent_id, root_id=root_id, priority=priority
                )

        # execute first task in chain
        if chain:
            # Indexing, not pop(): the list belongs to task_request, and a
            # retry or a redelivery traces the same request again. Popping
            # would hand the second attempt a chain one step short
            # (upstream 865922abd).
            _chsig = signature(chain[-1], app=app)
            _chsig.apply_async((retval,), chain=chain[:-1], parent_id=parent_id, root_id=root_id, priority=priority)

    def _trace_task(uuid, args, kwargs, request=None):
        # R      - is the possibly prepared return value.
        # I      - is the Info object.
        # T      - runtime
        # Rstr   - textual representation of return value
        # retval - is the always unmodified return value.
        # state  - is the resulting task state.

        # This function is very long because we've unrolled all the calls
        # for performance reasons, and because the function is so long
        # we want the main variables (I, and R) to stand out visually from the
        # the rest of the variables, so breaking PEP8 is worth it ;)
        R = I = T = Rstr = retval = state = None
        task_request = None
        time_start = monotonic()
        try:
            try:
                kwargs.items
            except AttributeError:
                raise InvalidTaskError("Task keyword arguments is not a mapping") from None

            task_request = Context(request or {}, args=args, called_directly=False, kwargs=kwargs)

            # Per request, not per tracer: the tracer is built once and reused
            # for every message, so a caller's ignore_result could not be seen
            # from up there (upstream b8f85213f).
            ignore_result = get_actual_ignore_result(task, task_request)
            track_started = not eager and (task.track_started and not ignore_result)
            # #6476
            if eager and not ignore_result and task.store_eager_result:
                publish_result = True
            else:
                publish_result = not eager and not ignore_result

            redelivered = task_request.delivery_info and task_request.delivery_info.get("redelivered", False)
            if deduplicate_successful_tasks and redelivered:
                if task_request.id in successful_requests:
                    return trace_ok_t(R, I, T, Rstr)
                r = AsyncResult(task_request.id, app=app)

                try:
                    state = r.state
                except BackendGetMetaError:
                    pass
                else:
                    if state == SUCCESS:
                        info(
                            LOG_IGNORED,
                            {
                                "id": task_request.id,
                                "name": get_task_name(task_request, name),
                                "description": "Task already completed successfully.",
                            },
                        )
                        # The result was stored but the ack never reached the
                        # broker, so the previous worker may have died between
                        # dispatching nothing and storing this. Skipping the
                        # dispatch here loses the rest of the chain for good
                        # (upstream 865922abd).
                        _root_id = task_request.root_id or uuid
                        _priority = task_request.delivery_info.get("priority") if inherit_parent_priority else None
                        try:
                            # Cached: reading r.state above already fetched it.
                            _meta = r._get_task_meta()
                            # mark_as_done fills in children on the original
                            # run, so their presence means the callbacks did go
                            # out and re-sending them would duplicate. Needs a
                            # backend storing extended metadata to be visible.
                            # A task without a trail stores no children, and
                            # its callbacks go out before SUCCESS is stored.
                            _children = _meta.get("children")
                            _callbacks = task_request.callbacks
                            _chain = task_request.chain
                            if (_callbacks or _chain) and task.trail and not _children:
                                _dispatch_callbacks_and_chain(
                                    _meta.get("result"),
                                    _callbacks,
                                    _chain,
                                    parent_id=uuid,
                                    root_id=_root_id,
                                    priority=_priority,
                                )
                            if task_request.chord:
                                # Its part is counted after SUCCESS is stored,
                                # and a part that comes twice counts once.
                                push_task(task)
                                push_request(task_request)
                                try:
                                    task.backend.on_chord_part_return(task_request, SUCCESS, _meta.get("result"))
                                finally:
                                    pop_task()
                                    pop_request()
                            with _state_lock:
                                successful_requests.add(task_request.id)
                        except MemoryError:
                            raise
                        except Exception as exc:
                            # Requeue rather than ack: the result is stored but
                            # the chain is not out yet, so acking here strands
                            # it. A permanently broken signature will requeue
                            # forever, which is what the broker's dead-letter
                            # and max-delivery policies are for.
                            logger.error(
                                "Failed to dispatch chain/callbacks for deduplicated task %s",
                                task_request.id,
                                exc_info=True,
                            )
                            raise Reject(exc, requeue=True) from exc
                        return trace_ok_t(R, I, T, Rstr)

            push_task(task)
            root_id = task_request.root_id or uuid
            task_priority = task_request.delivery_info.get("priority") if inherit_parent_priority else None
            push_request(task_request)
            # An eager call inherits the context of the task that made it.
            body_window = None if eager else sync_body_window.get()
            outcome = None if eager else task_outcome.get()
            try:
                # -*- PRE -*-
                refusal = None
                if prerun_receivers:
                    refusal = prerun_refusal(
                        send_prerun(sender=task, task_id=uuid, task=task, args=args, kwargs=kwargs), task_request
                    )
                loader_task_init(uuid, task)
                if track_started and refusal is None:
                    not_after = _started_not_after(task, task_request, time_start)
                    started_token = _store_retry.set((_STORE_RETRY_TIMEOUT, not_after))
                    try:
                        task.backend.store_result(
                            uuid,
                            {"pid": pid, "hostname": hostname},
                            STARTED,
                            request=task_request,
                        )
                    except Exception as exc:
                        # What is reported now is the outcome, and the time limit must not report another.
                        if body_window is not None:
                            body_window.close()
                        # The body has not run, and an acks_late message is still unacked: requeue it.
                        if task.acks_late and task.backend._store_error_safe_to_retry(exc):
                            logger.warning(
                                "Task %s[%s] requeued: storing STARTED failed: %r",
                                get_task_name(task_request, name),
                                uuid,
                                exc,
                            )
                            raise Reject(exc, requeue=True) from exc
                        raise
                    finally:
                        _store_retry.reset(started_token)

                # -*- TRACE -*-
                try:
                    # Stores the task makes itself, such as update_state(), fail fast, and its
                    # publishes keep their own retry policy.
                    body_token = _store_retry.set(None)
                    body_publish_token = _callback_publish_retry.set(False)
                    try:
                        if body_window is not None:
                            body_window.open()
                        if refusal is not None:
                            raise refusal
                        if task_before_start:
                            _call_hook(task, task_before_start, uuid, args, kwargs)

                        result = fun(*args, **kwargs)
                        if asyncio.iscoroutine(result):
                            result = run_coroutine(result, app)
                        R = retval = result
                    except EagerReplaced as exc:
                        R = retval = exc.result
                    finally:
                        try:
                            if body_window is not None:
                                body_window.close()
                        except BaseException:
                            # The interrupt can land on the way into close(), which then has done nothing.
                            body_window.close()
                            raise
                        finally:
                            _callback_publish_retry.reset(body_publish_token)
                            _store_retry.reset(body_token)
                    state = SUCCESS
                except Reject as exc:
                    I, R = Info(REJECTED, exc), ExceptionInfo(internal=True)
                    state, retval = I.state, I.retval
                    I.handle_reject(task, task_request)
                    # MEMORY LEAK FIX: Clear traceback frames to prevent memory retention (Issue #8882)
                    traceback_clear(exc)
                except Ignore as exc:
                    I, R = Info(IGNORED, exc), ExceptionInfo(internal=True)
                    state, retval = I.state, I.retval
                    I.handle_ignore(task, task_request)
                    # MEMORY LEAK FIX: Clear traceback frames to prevent memory retention (Issue #8882)
                    traceback_clear(exc)
                except Retry as exc:
                    I, R, state, retval = on_error(task_request, exc, RETRY, call_errbacks=False)
                    # MEMORY LEAK FIX: Clear traceback frames to prevent memory retention (Issue #8882)
                    traceback_clear(exc)
                except Exception as exc:
                    I, R, state, retval = on_error(task_request, exc)
                    # MEMORY LEAK FIX: Clear traceback frames to prevent memory retention (Issue #8882)
                    traceback_clear(exc)
                except BaseException:
                    raise
                else:
                    callbacks_sent = False
                    try:
                        # callback tasks must be applied before the result is
                        # stored, so that result.children is populated.
                        _dispatch_callbacks_and_chain(
                            retval,
                            task.request.callbacks,
                            task_request.chain,
                            parent_id=uuid,
                            root_id=root_id,
                            priority=task_priority,
                        )
                        callbacks_sent = True
                        task.backend.mark_as_done(
                            uuid,
                            retval,
                            task_request,
                            publish_result,
                        )
                    except Reject, MemoryError:
                        raise
                    except Exception as exc:
                        # A callback the broker still refused after its retries fails the task, as a
                        # result that cannot be encoded does. Other errors storing it are internal.
                        if callbacks_sent and not isinstance(exc, EncodeError):
                            raise
                        I, R, state, retval = on_error(task_request, exc)
                        # MEMORY LEAK FIX: Clear traceback frames to prevent memory retention (Issue #8882)
                        traceback_clear(exc)
                    else:
                        Rstr = saferepr(R, resultrepr_maxsize)
                        T = monotonic() - time_start
                        if outcome is not None:
                            outcome((0, Rstr, T))
                        if task_on_success:
                            # SUCCESS is stored: a FAILURE now would run the errbacks of a task that succeeded.
                            _call_end_hook(task, task_request, "on_success", retval, uuid, args, kwargs, eager=eager)
                        if success_receivers:
                            send_success(sender=task, result=retval, runtime=T)
                        if _does_info:
                            info(
                                LOG_SUCCESS,
                                {
                                    "id": uuid,
                                    "name": get_task_name(task_request, name),
                                    "return_value": Rstr,
                                    "runtime": T,
                                    "args": task_request.get("argsrepr") or safe_repr(args),
                                    "kwargs": task_request.get("kwargsrepr") or safe_repr(kwargs),
                                },
                            )

                # -* POST *-
                if state not in IGNORE_STATES:
                    if task_after_return:
                        _call_end_hook(
                            task, task_request, "after_return", state, retval, uuid, args, kwargs, None, eager=eager
                        )
            finally:
                try:
                    if postrun_receivers:
                        send_postrun(
                            sender=task, task_id=uuid, task=task, args=args, kwargs=kwargs, retval=retval, state=state
                        )
                finally:
                    pop_task()
                    pop_request()
                    if not eager:
                        try:
                            task.backend.process_cleanup()
                            loader_cleanup()
                        except KeyboardInterrupt, SystemExit, MemoryError:
                            raise
                        except Exception as exc:
                            logger.error("Process cleanup failed: %r", exc, exc_info=True)
        except MemoryError:
            raise
        except Reject:
            # A control-flow signal for the consumer, not an internal error: it
            # has to reach the caller so the message gets requeued. A Reject
            # raised by the task body is handled further in and never arrives
            # here (upstream 865922abd).
            raise
        except Exception as exc:
            _signal_internal_error(task, uuid, args, kwargs, request, exc)
            if eager:
                raise
            R = report_internal_error(task, exc)
            if task_request is not None:
                I, _, _, _ = on_error(task_request, exc)
        return trace_ok_t(R, I, T, Rstr)

    if eager:
        return _trace_task

    def trace_task(uuid, args, kwargs, request=None):
        # The task's stores wait out a short backend outage, and the publishes of its callbacks
        # do not retry forever.
        token = _store_retry.set((_STORE_RETRY_TIMEOUT, None))
        publish_token = _callback_publish_retry.set(True)
        try:
            return _trace_task(uuid, args, kwargs, request)
        finally:
            _callback_publish_retry.reset(publish_token)
            _store_retry.reset(token)

    return trace_task


def build_async_tracer(
    name,
    task,
    loader=None,
    hostname=None,
    Info=TraceInfo,
    eager=False,
    propagate=False,
    app=None,
    monotonic=time.monotonic,
    trace_ok_t=trace_ok_t,
    IGNORE_STATES=IGNORE_STATES,
):
    """Return an async function that traces task execution.

    This is the async version of build_tracer for use with aapply().
    See build_tracer for full documentation.
    """
    if task_has_custom(task, "__call__"):
        fun = task
    else:
        # arun() takes a sync body to a thread.
        fun = task.run if is_async_task(task) else task.arun

    loader = loader or app.loader
    deduplicate_successful_tasks = (
        (app.conf.task_acks_late or task.acks_late)
        and app.conf.worker_deduplicate_successful_tasks
        and app.backend.persistent
    )

    hostname = hostname or gethostname()
    inherit_parent_priority = app.conf.task_inherit_parent_priority

    loader_task_init = loader.on_task_init
    loader_cleanup = loader.on_process_cleanup

    task_before_start = None
    task_on_success = None
    task_after_return = None
    if task_has_custom(task, "before_start"):
        task_before_start = task.before_start
    if task_has_custom(task, "on_success"):
        task_on_success = task.on_success
    if task_has_custom(task, "after_return"):
        task_after_return = task.after_return

    pid = os.getpid()

    request_stack = task.request_stack
    push_request = request_stack.push
    pop_request = request_stack.pop
    push_task = _task_stack.push
    pop_task = _task_stack.pop
    # Intentionally cached at build time for performance: this runs per-task
    # in the hot path.  If the log level changes at runtime the cached value
    # will be stale, but the trade-off is acceptable.
    _does_info = logger.isEnabledFor(logging.INFO)
    resultrepr_maxsize = task.resultrepr_maxsize

    prerun_receivers = signals.task_prerun.receivers
    postrun_receivers = signals.task_postrun.receivers
    success_receivers = signals.task_success.receivers

    from celery import canvas

    signature = canvas.maybe_signature

    async def on_error(request, exc, state=FAILURE, call_errbacks=True):
        if propagate:
            if state == FAILURE:
                await arun_failure_hooks(task, request, exc)
            raise
        I = Info(state, exc)
        R = await I.ahandle_error_state(
            task,
            request,
            eager=eager,
            call_errbacks=call_errbacks,
        )
        return I, R, I.state, I.retval

    async def _adispatch_callbacks_and_chain(retval, callbacks, chain, parent_id, root_id, priority):
        """Async version of ``_dispatch_callbacks_and_chain``."""
        # groups are called inline and will store trail separately, so need
        # to call them separately so that the trail's not added multiple
        # times :( (Issue #1936)
        if callbacks:
            if len(callbacks) > 1:
                sigs, groups = [], []
                for sig in callbacks:
                    sig = signature(sig, app=app)
                    if isinstance(sig, group):
                        groups.append(sig)
                    else:
                        sigs.append(sig)
                for group_ in groups:
                    await group_.aapply_async((retval,), parent_id=parent_id, root_id=root_id, priority=priority)
                if sigs:
                    await group(sigs, app=app).aapply_async(
                        (retval,), parent_id=parent_id, root_id=root_id, priority=priority
                    )
            else:
                await signature(callbacks[0], app=app).aapply_async(
                    (retval,), parent_id=parent_id, root_id=root_id, priority=priority
                )

        # execute first task in chain
        if chain:
            # Indexing, not pop(): the list belongs to task_request, and a
            # retry or a redelivery traces the same request again. Popping
            # would hand the second attempt a chain one step short
            # (upstream 865922abd).
            _chsig = signature(chain[-1], app=app)
            await _chsig.aapply_async(
                (retval,), chain=chain[:-1], parent_id=parent_id, root_id=root_id, priority=priority
            )

    async def _trace_task_async(uuid, args, kwargs, request=None):
        """Async version of trace_task."""
        R = I = T = Rstr = retval = state = None
        task_request = None
        time_start = monotonic()
        try:
            try:
                kwargs.items
            except AttributeError:
                raise InvalidTaskError("Task keyword arguments is not a mapping") from None

            task_request = Context(request or {}, args=args, called_directly=False, kwargs=kwargs)

            # Per request, not per tracer: the tracer is built once and reused
            # for every message, so a caller's ignore_result could not be seen
            # from up there (upstream b8f85213f).
            ignore_result = get_actual_ignore_result(task, task_request)
            track_started = not eager and (task.track_started and not ignore_result)
            # #6476
            if eager and not ignore_result and task.store_eager_result:
                publish_result = True
            else:
                publish_result = not eager and not ignore_result

            redelivered = task_request.delivery_info and task_request.delivery_info.get("redelivered", False)
            if deduplicate_successful_tasks and redelivered:
                if task_request.id in successful_requests:
                    return trace_ok_t(R, I, T, Rstr)
                r = AsyncResult(task_request.id, app=app)

                try:
                    state = await call_in_thread(getattr, r, "state")
                except BackendGetMetaError:
                    pass
                else:
                    if state == SUCCESS:
                        info(
                            LOG_IGNORED,
                            {
                                "id": task_request.id,
                                "name": get_task_name(task_request, name),
                                "description": "Task already completed successfully.",
                            },
                        )
                        # The result was stored but the ack never reached the
                        # broker, so the previous worker may have died between
                        # dispatching nothing and storing this. Skipping the
                        # dispatch here loses the rest of the chain for good
                        # (upstream 865922abd).
                        _root_id = task_request.root_id or uuid
                        _priority = task_request.delivery_info.get("priority") if inherit_parent_priority else None
                        try:
                            # Cached: reading r.state above already fetched it.
                            _meta = r._get_task_meta()
                            # mark_as_done fills in children on the original
                            # run, so their presence means the callbacks did go
                            # out and re-sending them would duplicate. Needs a
                            # backend storing extended metadata to be visible.
                            # A task without a trail stores no children, and
                            # its callbacks go out before SUCCESS is stored.
                            _children = _meta.get("children")
                            _callbacks = task_request.callbacks
                            _chain = task_request.chain
                            if (_callbacks or _chain) and task.trail and not _children:
                                await _adispatch_callbacks_and_chain(
                                    _meta.get("result"),
                                    _callbacks,
                                    _chain,
                                    parent_id=uuid,
                                    root_id=_root_id,
                                    priority=_priority,
                                )
                            if task_request.chord:
                                # Its part is counted after SUCCESS is stored,
                                # and a part that comes twice counts once.
                                push_task(task)
                                push_request(task_request)
                                try:
                                    await task.backend.aon_chord_part_return(task_request, SUCCESS, _meta.get("result"))
                                finally:
                                    pop_task()
                                    pop_request()
                            with _state_lock:
                                successful_requests.add(task_request.id)
                        except MemoryError:
                            raise
                        except Exception as exc:
                            # Requeue rather than ack: the result is stored but
                            # the chain is not out yet, so acking here strands
                            # it. A permanently broken signature will requeue
                            # forever, which is what the broker's dead-letter
                            # and max-delivery policies are for.
                            logger.error(
                                "Failed to dispatch chain/callbacks for deduplicated task %s",
                                task_request.id,
                                exc_info=True,
                            )
                            raise Reject(exc, requeue=True) from exc
                        return trace_ok_t(R, I, T, Rstr)

            push_task(task)
            root_id = task_request.root_id or uuid
            task_priority = task_request.delivery_info.get("priority") if inherit_parent_priority else None
            push_request(task_request)
            # An eager call inherits the context of the task that made it.
            body_done = None if eager else async_body_done.get()
            outcome = None if eager else task_outcome.get()
            try:
                # -*- PRE -*-
                refusal = None
                if prerun_receivers:
                    refusal = prerun_refusal(
                        await signals.task_prerun.asend(sender=task, task_id=uuid, task=task, args=args, kwargs=kwargs),
                        task_request,
                    )
                loader_task_init(uuid, task)
                if track_started and refusal is None:
                    not_after = _started_not_after(task, task_request, time_start)
                    started_token = _store_retry.set((_STORE_RETRY_TIMEOUT, not_after))
                    try:
                        await task.backend.astore_result(
                            uuid,
                            {"pid": pid, "hostname": hostname},
                            STARTED,
                            request=task_request,
                        )
                    except Exception as exc:
                        # What is reported now is the outcome, and the time limit must not report another.
                        if body_done is not None:
                            body_done()
                        # The body has not run, and an acks_late message is still unacked: requeue it.
                        if task.acks_late and task.backend._store_error_safe_to_retry(exc):
                            logger.warning(
                                "Task %s[%s] requeued: storing STARTED failed: %r",
                                get_task_name(task_request, name),
                                uuid,
                                exc,
                            )
                            raise Reject(exc, requeue=True) from exc
                        raise
                    finally:
                        _store_retry.reset(started_token)

                # -*- TRACE -*-
                try:
                    # Stores the task makes itself, such as update_state(), fail fast, and its
                    # publishes keep their own retry policy.
                    body_token = _store_retry.set(None)
                    body_publish_token = _callback_publish_retry.set(False)
                    try:
                        if refusal is not None:
                            raise refusal
                        if task_before_start:
                            await _acall_hook(task_before_start, uuid, args, kwargs)

                        result = fun(*args, **kwargs)
                        if inspect.isawaitable(result):
                            result = await result
                        R = retval = result
                    except EagerReplaced as exc:
                        R = retval = exc.result
                    finally:
                        _callback_publish_retry.reset(body_publish_token)
                        _store_retry.reset(body_token)
                        if body_done is not None:
                            body_done()
                    state = SUCCESS
                except Reject as exc:
                    I, R = Info(REJECTED, exc), ExceptionInfo(internal=True)
                    state, retval = I.state, I.retval
                    I.handle_reject(task, task_request)
                    traceback_clear(exc)
                except Ignore as exc:
                    I, R = Info(IGNORED, exc), ExceptionInfo(internal=True)
                    state, retval = I.state, I.retval
                    I.handle_ignore(task, task_request)
                    traceback_clear(exc)
                except Retry as exc:
                    I, R, state, retval = await on_error(task_request, exc, RETRY, call_errbacks=False)
                    traceback_clear(exc)
                except Exception as exc:
                    I, R, state, retval = await on_error(task_request, exc)
                    traceback_clear(exc)
                except asyncio.CancelledError:
                    reason = async_cancellation_reason.get()
                    cancelled_as = reason() if reason is not None else None
                    if cancelled_as is None:
                        raise
                    I, R, state, retval = await on_error(task_request, cancelled_as)
                    traceback_clear(cancelled_as)
                except BaseException:
                    raise
                else:
                    callbacks_sent = False
                    try:
                        # callback tasks must be applied before the result is
                        # stored, so that result.children is populated.
                        await _adispatch_callbacks_and_chain(
                            retval,
                            task.request.callbacks,
                            task_request.chain,
                            parent_id=uuid,
                            root_id=root_id,
                            priority=task_priority,
                        )
                        callbacks_sent = True
                        await task.backend.amark_as_done(
                            uuid,
                            retval,
                            task_request,
                            publish_result,
                        )
                    except Reject, MemoryError:
                        raise
                    except Exception as exc:
                        # A callback the broker still refused after its retries fails the task, as a
                        # result that cannot be encoded does. Other errors storing it are internal.
                        if callbacks_sent and not isinstance(exc, EncodeError):
                            raise
                        I, R, state, retval = await on_error(task_request, exc)
                        traceback_clear(exc)
                    else:
                        Rstr = saferepr(R, resultrepr_maxsize)
                        T = monotonic() - time_start
                        if outcome is not None:
                            outcome((0, Rstr, T))
                        if task_on_success:
                            # SUCCESS is stored: a FAILURE now would run the errbacks of a task that succeeded.
                            await _acall_end_hook(
                                task, task_request, "on_success", retval, uuid, args, kwargs, eager=eager
                            )
                        if success_receivers:
                            await signals.task_success._asend(
                                task, {"result": retval, "runtime": T}, drop_cancel=not eager
                            )
                        if _does_info:
                            info(
                                LOG_SUCCESS,
                                {
                                    "id": uuid,
                                    "name": get_task_name(task_request, name),
                                    "return_value": Rstr,
                                    "runtime": T,
                                    "args": task_request.get("argsrepr") or safe_repr(args),
                                    "kwargs": task_request.get("kwargsrepr") or safe_repr(kwargs),
                                },
                            )

                # -* POST *-
                if state not in IGNORE_STATES:
                    if task_after_return:
                        await _acall_end_hook(
                            task, task_request, "after_return", state, retval, uuid, args, kwargs, None, eager=eager
                        )
            finally:
                try:
                    if postrun_receivers:
                        await signals.task_postrun._asend(
                            task,
                            {
                                "task_id": uuid,
                                "task": task,
                                "args": args,
                                "kwargs": kwargs,
                                "retval": retval,
                                "state": state,
                            },
                            drop_cancel=not eager,
                        )
                finally:
                    pop_task()
                    pop_request()
                    if not eager:
                        try:
                            task.backend.process_cleanup()
                            loader_cleanup()
                        except KeyboardInterrupt, SystemExit, MemoryError:
                            raise
                        except Exception as exc:
                            logger.error("Process cleanup failed: %r", exc, exc_info=True)
        except MemoryError:
            raise
        except Reject:
            # A control-flow signal for the consumer, not an internal error: it
            # has to reach the caller so the message gets requeued. A Reject
            # raised by the task body is handled further in and never arrives
            # here (upstream 865922abd).
            raise
        except Exception as exc:
            await call_in_thread(_signal_internal_error, task, uuid, args, kwargs, request, exc, drop_cancel=not eager)
            if eager:
                raise
            R = report_internal_error(task, exc)
            if task_request is not None:
                I, _, _, _ = await on_error(task_request, exc)
        return trace_ok_t(R, I, T, Rstr)

    if eager:
        return _trace_task_async

    async def trace_task_async(uuid, args, kwargs, request=None):
        token = _store_retry.set((_STORE_RETRY_TIMEOUT, None))
        publish_token = _callback_publish_retry.set(True)
        try:
            return await _trace_task_async(uuid, args, kwargs, request)
        finally:
            _callback_publish_retry.reset(publish_token)
            _store_retry.reset(token)

    return trace_task_async


def _started_not_after(task, request, time_start):
    """Return the :func:`time.monotonic` time to stop retrying the store of STARTED by, or None.

    At its hard limit another thread reports the task, and a STARTED stored later would replace that.
    """
    hard, soft = request.timelimit or (None, None)
    limits = [limit for limit in (hard or task.time_limit, soft or task.soft_time_limit) if limit]
    return time_start + min(limits) - _STORE_RETRY_LIMIT_MARGIN if limits else None


def trace_task(task, uuid, args, kwargs, request=None, **opts):
    """Trace task execution."""
    request = {} if not request else request
    try:
        if task.__trace__ is None:
            task.__trace__ = build_tracer(task.name, task, **opts)
        return task.__trace__(uuid, args, kwargs, request)
    except Reject:
        # A control-flow signal for the consumer, not an internal error: it has
        # to reach the caller so the message gets requeued (upstream 865922abd).
        raise
    except Exception as exc:
        _signal_internal_error(task, uuid, args, kwargs, request, exc)
        return trace_ok_t(report_internal_error(task, exc), TraceInfo(FAILURE, exc), 0.0, None)


def _signal_internal_error(task, uuid, args, kwargs, request, exc):
    """Send a special `internal_error` signal to the app for outside body errors."""
    tb = None
    einfo = None
    try:
        _, _, tb = sys.exc_info()
        einfo = ExceptionInfo()
        einfo.exception = get_pickleable_exception(einfo.exception)
        einfo.type = get_pickleable_etype(einfo.type)
        signals.task_internal_error.send(
            sender=task,
            task_id=uuid,
            args=args,
            kwargs=kwargs,
            request=request,
            exception=exc,
            traceback=tb,
            einfo=einfo,
        )
    finally:
        # MEMORY LEAK FIX: Clean up local references to prevent memory leaks (Issue #8882)
        # Both 'tb' and 'einfo' can hold references to frame objects and their local variables.
        # Explicitly clearing these prevents reference cycles that block garbage collection.
        if tb is not None:
            del tb
        if einfo is not None:
            # Clear traceback frames to ensure consistent cleanup
            traceback_clear(einfo.exception)
            # Break potential reference cycles by deleting the einfo object
            del einfo


def trace_task_ret(
    name, uuid, request, body, content_type, content_encoding, loads=loads_message, app=None, **extra_request
):
    app = app or current_app._get_current_object()
    embed = None
    if content_type:
        accept = prepare_accept_content(app.conf.accept_content)
        args, kwargs, embed = loads(
            body,
            content_type,
            content_encoding,
            accept=accept,
        )
    else:
        args, kwargs, embed = body
    hostname = gethostname()
    request.update(
        {
            "args": args,
            "kwargs": kwargs,
            "hostname": hostname,
            "is_eager": False,
        },
        **embed or {},
    )
    R, I, T, Rstr = trace_task(app.tasks[name], uuid, args, kwargs, request, app=app)
    return (1, R, T) if I else (0, Rstr, T)


def fast_trace_task(
    task, uuid, request, body, content_type, content_encoding, loads=loads_message, _loc=None, hostname=None, **_
):
    _loc = _localized if not _loc else _loc
    embed = None
    tasks, accept, hostname = _loc
    if content_type:
        args, kwargs, embed = loads(
            body,
            content_type,
            content_encoding,
            accept=accept,
        )
    else:
        args, kwargs, embed = body
    request.update(
        {
            "args": args,
            "kwargs": kwargs,
            "hostname": hostname,
            "is_eager": False,
        },
        **embed or {},
    )
    R, I, T, Rstr = tasks[task].__trace__(
        uuid,
        args,
        kwargs,
        request,
    )
    return (1, R, T) if I else (0, Rstr, T)


def report_internal_error(task, exc):
    _type, _value, _tb = sys.exc_info()
    try:
        _value = task.backend.prepare_exception(exc, "pickle")
        exc_info = ExceptionInfo((_type, _value, _tb), internal=True)
        warn(RuntimeWarning(f"Exception raised outside body: {exc!r}:\n{exc_info.traceback}"), stacklevel=2)
        return exc_info
    finally:
        del _tb


def setup_worker_optimizations(app, hostname=None):
    """Setup worker related optimizations."""
    hostname = hostname or gethostname()

    # make sure custom Task.__call__ methods that calls super
    # won't mess up the request/task stack.
    _install_stack_protection()

    # all new threads start without a current app, so if an app is not
    # passed on to the thread it will fall back to the "default app",
    # which then could be the wrong app.  So for the worker
    # we set this to always return our app.  This is a hack,
    # and means that only a single app can be used for workers
    # running in the same process.
    app.set_current()
    app.set_default()

    # evaluate all task classes by finalizing the app.
    app.finalize()

    # set fast shortcut to task registry
    _localized[:] = [
        app._tasks,
        prepare_accept_content(app.conf.accept_content),
        hostname,
    ]

    app.use_fast_trace_task = True


def reset_worker_optimizations(app=current_app):
    """Reset previously configured optimizations."""
    try:
        delattr(BaseTask, "_stackprotected")
    except AttributeError:
        pass
    try:
        BaseTask.__call__ = _patched.pop("BaseTask.__call__")
    except KeyError:
        pass
    app.use_fast_trace_task = False


def _install_stack_protection():
    # Patches BaseTask.__call__ in the worker to handle the edge case
    # where people override it and also call super.
    #
    # - The worker optimizes away BaseTask.__call__ and instead
    #   calls task.run directly.
    # - so with the addition of current_task and the request stack
    #   BaseTask.__call__ now pushes to those stacks so that
    #   they work when tasks are called directly.
    #
    # The worker only optimizes away __call__ in the case
    # where it hasn't been overridden, so the request/task stack
    # will blow if a custom task class defines __call__ and also
    # calls super().
    if not getattr(BaseTask, "_stackprotected", False):
        _patched["BaseTask.__call__"] = orig = BaseTask.__call__

        def __protected_call__(self, *args, **kwargs):
            stack = self.request_stack
            req = stack.top
            if req and not req._protected and len(stack) == 1 and not req.called_directly:
                req._protected = 1
                return self.run(*args, **kwargs)
            return orig(self, *args, **kwargs)

        BaseTask.__call__ = __protected_call__
        BaseTask._stackprotected = True
