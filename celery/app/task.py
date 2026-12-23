# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Task implementation: request context and the task base class."""

import annotationlib
import asyncio
import functools
import inspect
import sys
import types
from contextlib import contextmanager
from contextvars import ContextVar

from asgiref.sync import sync_to_async
from kombu import serialization
from kombu.exceptions import OperationalError
from kombu.utils.uuid import uuid

from celery import current_app, states
from celery._state import _task_stack
from celery.backends.asynchronous import AsyncBackendMixin
from celery.canvas import _chain, _chord, group, signature
from celery.exceptions import (
    ExceptionInfo,
    ExceptionWithTraceback,
    ImproperlyConfigured,
    MaxRetriesExceededError,
    Reject,
    Replaced,
    Retry,
)
from celery.local import class_property
from celery.result import EagerResult, allow_join_result, denied_join_result
from celery.utils import abstract, deprecated
from celery.utils.eventloop import current_loop, default_loop_runner
from celery.utils.functional import mattrgetter, maybe_list
from celery.utils.imports import instantiate
from celery.utils.nodenames import gethostname
from celery.utils.serialization import raise_with_context
from celery.utils.threads import call_in_own_thread

from .annotations import resolve_all as resolve_all_annotations
from .registry import _unpickle_task_v2
from .utils import appstr

__all__ = ("Context", "Task")

# Sentinel used by Context.update() to detect whether 'timelimit' was changed.
_UNSET = object()

#: Routing declared on the task class still works, but `task_routes` is the
#: supported place for it: it is one table you can read, it can be changed
#: without touching task code, and it does not silently lose to a route on the
#: call. These warn on bind (upstream 571efe812).
_DEPRECATED_ROUTING_ATTRS = ("queue", "exchange", "exchange_type", "routing_key", "delivery_mode", "priority")

#: What RabbitMQ writes into a message that it dead-letters. Sent back with a retry, they
#: make it drop the message as a cycle at its next dead-lettering (upstream #10095).
_DEAD_LETTER_HEADERS = {
    "x-death",
    "x-first-death-exchange",
    "x-first-death-queue",
    "x-first-death-reason",
    "x-last-death-exchange",
    "x-last-death-queue",
    "x-last-death-reason",
}

#: extracts attributes related to publishing a message from an object.
extract_exec_options = mattrgetter(
    "queue",
    "routing_key",
    "exchange",
    "priority",
    "expires",
    "serializer",
    "delivery_mode",
    "compression",
    "time_limit",
    "soft_time_limit",
    "immediate",
    "mandatory",  # imm+man is deprecated
)

# We take __repr__ very seriously around here ;)
R_BOUND_TASK = "<class {0.__name__} of {app}{flags}>"
R_UNBOUND_TASK = "<unbound {0.__name__}{flags}>"
R_INSTANCE = "<@task: {0.name} of {app}{flags}>"

#: Here for backwards compatibility as tasks no longer use a custom meta-class.
TaskType = type


def _strflags(flags, default=""):
    if flags:
        return " ({})".format(", ".join(flags))
    return default


def _stores_errors(task, req):
    return task.store_errors_even_if_ignored or not get_actual_ignore_result(task, req)


def _format_retry(retry):
    """Return the traceback that `retry` has when the calling method raises it to the tracer."""
    retry.__context__ = sys.exception()
    frame, tb = sys._getframe(1), None
    while frame is not None and frame.f_globals.get("__name__") != "celery.app.trace":
        tb = types.TracebackType(tb, frame, frame.f_lasti, frame.f_lineno)
        frame = frame.f_back
    return ExceptionInfo((type(retry), retry, tb)).traceback


def _has_async_store(backend):
    """Whether `backend` stores a state without a thread, and overrides no sync method only."""
    cls = type(backend)

    def depth(method):
        return next((depth for depth, base in enumerate(cls.__mro__) if method in vars(base)), len(cls.__mro__))

    return isinstance(backend, AsyncBackendMixin) and all(
        depth(async_method) <= depth(method)
        for method, async_method in (
            ("mark_as_retry", "amark_as_retry"),
            ("store_result", "astore_result"),
            ("_store_result", "_astore_result"),
        )
    )


def _store_retry_from_any_context(task, retry, traceback):
    """Store the RETRY state of the current run, on a loop as :func:`_publish_from_any_context` does."""
    # trace imports Task, so need to import inline.
    from celery.app.trace import astore_retry, store_retry

    if current_loop() is None and not _has_async_store(task.backend):
        store_retry(task, task.request, retry, traceback)
    else:
        # Also from a sync body: a blocking client cannot give up before its socket timeout.
        default_loop_runner().run_from_any_thread(astore_retry(task, task.request, retry, traceback))


def _publish_from_any_context(sig):
    """Send `sig` to the broker whether or not a loop is running here.

    An async task body runs on a loop, and the shared background loop refuses
    to be blocked on from inside one. Handing the publish over to that loop's
    thread and waiting there works from a sync body and an async body alike,
    at the cost of stalling the caller's loop while the publish is in flight.
    The ``a``-prefixed twins (:meth:`~celery.app.task.Task.aretry`,
    :meth:`~celery.app.task.Task.areplace`,
    :meth:`~celery.app.task.Task.aadd_to_chord`) are the forms that do not.
    """
    if current_loop() is None:
        return sig.apply_async()
    return default_loop_runner().run_from_any_thread(sig.aapply_async())


def _end_with_one_task(sig, accumulate):
    """Return `sig` with a group at its end linked to `accumulate`.

    A replacement takes the id of the task it replaces and returns one part to
    its chord. A group does neither: no result is stored under its id, and each
    of its tasks returns a part.
    """
    if isinstance(sig, group):
        return sig | accumulate
    if isinstance(sig, _chain) and sig.tasks:
        sig.tasks = [*sig.tasks[:-1], _end_with_one_task(sig.tasks[-1], accumulate)]
    elif isinstance(sig, _chord) and sig.body is not None:
        sig.body = _end_with_one_task(sig.body, accumulate)
    return sig


def _reprtask(task, fmt=None, flags=None):
    flags = list(flags) if flags is not None else []
    flags.append("v2 compatible") if task.__v2_compat__ else None
    if not fmt:
        fmt = R_BOUND_TASK if task._app else R_UNBOUND_TASK
    return fmt.format(
        task,
        flags=_strflags(flags),
        app=appstr(task._app) if task._app else None,
    )


def get_actual_ignore_result(task, req):
    """Return the effective ``ignore_result``, with the request overriding the task.

    A per-send ``ignore_result`` is the caller's decision about this one
    invocation, so it beats the task definition's default.
    """
    if req is None:
        return task.ignore_result

    actual = getattr(req, "ignore_result", None)

    # Context sets `ignore_result = False` at class level, so getattr() alone
    # cannot tell "the sender asked for False" from "the sender said nothing".
    # Only an instance attribute counts as an explicit choice.
    if isinstance(req, Context) and "ignore_result" not in req.__dict__:
        actual = None

    return actual if actual is not None else task.ignore_result


class Context:
    """Task request variables (Task.request)."""

    _batch_item = False  # see celery.app.builtins
    _children = None  # see property
    _eager_chord_added = None  # see Task.add_to_chord
    _max_retries = None  # what Task.retry was called with
    _protected = 0
    _retries_used_up = False  # see Task.retry
    args = None
    callbacks = None
    called_directly = True
    chain = None
    chord = None
    correlation_id = None
    delivery_info = None
    errbacks = None
    eta = None
    expires = None
    group = None
    group_index = None
    headers = None
    hostname = None
    id = None
    ignore_result = False
    is_eager = False
    kwargs = None
    logfile = None
    loglevel = None
    origin = None
    parent_id = None
    properties = None
    retries = 0
    reply_to = None
    replaced_task_nesting = 0
    root_id = None
    shadow = None
    taskset = None  # compat alias to group
    timelimit = None
    time_limit = None
    soft_time_limit = None
    utc = None
    stamped_headers = None
    stamps = None

    def __init__(self, *args, **kwargs):
        self.update(*args, **kwargs)
        if self.headers is None:
            self.headers = self._get_custom_headers(*args, **kwargs)

    def _get_custom_headers(self, *args, **kwargs):
        headers = {}
        headers.update(*args, **kwargs)
        celery_keys = {*Context.__dict__.keys(), "lang", "task", "argsrepr", "kwargsrepr", "compression"}
        for key in celery_keys:
            headers.pop(key, None)
        if not headers:
            return None
        return headers

    def update(self, *args, **kwargs):
        # `timelimit` is the wire format, a [hard, soft] pair. `time_limit`
        # and `soft_time_limit` are what a task body wants to read off
        # `self.request` (upstream 1fe2a08d0). Compare identity before and
        # after rather than scanning the arguments: every input form
        # dict.update accepts replaces the stored object if the key was there.
        old_timelimit = self.__dict__.get("timelimit", _UNSET)

        self.__dict__.update(*args, **kwargs)

        new_timelimit = self.__dict__.get("timelimit", _UNSET)
        if new_timelimit is not old_timelimit:
            if isinstance(new_timelimit, (list, tuple)) and len(new_timelimit) >= 2:
                self.time_limit, self.soft_time_limit = new_timelimit[0], new_timelimit[1]
            else:
                # timelimit was given but is None or malformed: clear whatever
                # a previous update put there.
                self.time_limit = None
                self.soft_time_limit = None

    def clear(self):
        return self.__dict__.clear()

    def get(self, key, default=None):
        return getattr(self, key, default)

    def __repr__(self):
        return f"<Context: {vars(self)!r}>"

    def as_execution_options(self):
        limit_hard, limit_soft = self.timelimit or (None, None)
        headers = self.headers and {k: v for k, v in self.headers.items() if k not in _DEAD_LETTER_HEADERS}
        execution_options = {
            "task_id": self.id,
            "root_id": self.root_id,
            "parent_id": self.parent_id,
            "group_id": self.group,
            "group_index": self.group_index,
            "shadow": self.shadow,
            "chord": self.chord,
            "chain": self.chain,
            "link": self.callbacks,
            "link_error": self.errbacks,
            "expires": self.expires,
            "soft_time_limit": limit_soft,
            "time_limit": limit_hard,
            "headers": headers,
            "retries": self.retries,
            "reply_to": self.reply_to,
            "replaced_task_nesting": self.replaced_task_nesting,
            "origin": self.origin,
        }
        if hasattr(self, "stamps") and hasattr(self, "stamped_headers"):
            if self.stamps is not None and self.stamped_headers is not None:
                execution_options["stamped_headers"] = self.stamped_headers
                for k, v in self.stamps.items():
                    if k in self.stamped_headers:
                        execution_options[k] = v
        return execution_options

    @property
    def children(self):
        # children must be an empty list for every thread
        if self._children is None:
            self._children = []
        return self._children


#: Set in an `apply_async` that runs in a thread for `aapply_async`: the loop that waits for it.
_aapply_async_loop: ContextVar[asyncio.AbstractEventLoop | None] = ContextVar("aapply_async_loop", default=None)

#: Set in an override of `apply_async`: the name of its task.
_overriding_task: ContextVar[str | None] = ContextVar("overriding_task", default=None)


@contextmanager
def _in_override(task_name):
    token = _overriding_task.set(task_name)
    try:
        yield
    finally:
        _overriding_task.reset(token)


def _mark_override(apply_async):
    """Return `apply_async`, an override of :meth:`Task.apply_async`, so that `aapply_async` can tell its own calls."""
    if inspect.iscoroutinefunction(apply_async):

        @functools.wraps(apply_async)
        async def marked(self, *args, **kwargs):
            with _in_override(self.name):
                return await apply_async(self, *args, **kwargs)

    else:

        @functools.wraps(apply_async)
        def marked(self, *args, **kwargs):
            with _in_override(self.name):
                return apply_async(self, *args, **kwargs)

    return marked


async def _aapply_async_with_apply_async(self, *args, **kwargs):
    """:meth:`Task.aapply_async` of a task class that only overrides :meth:`Task.apply_async`."""
    if _overriding_task.get() == self.name:
        # The override itself calls it, to send the task.
        return await Task.aapply_async(self, *args, **kwargs)
    if inspect.iscoroutinefunction(self.apply_async):
        return await self.apply_async(*args, **kwargs)
    token = _aapply_async_loop.set(asyncio.get_running_loop())
    try:
        return await call_in_own_thread(functools.partial(self.apply_async, *args, **kwargs))
    finally:
        _aapply_async_loop.reset(token)


async def _run_with_arun(self, *args, **kwargs):
    """:meth:`Task.run` of a task class that only overrides :meth:`Task.arun`."""
    return await self.arun(*args, **kwargs)


class EagerReplaced(Replaced):
    """Ends the body of an eager task: its replacement has run already and gave `result`."""

    def __init__(self, result):
        self.result = result
        super().__init__(result)


@abstract.CallableTask.register
class Task:
    """Task base class.

    Note:
        When called tasks apply the :meth:`run` method.  This method must
        be defined by all tasks (that is unless the :meth:`__call__` method
        is overridden).
    """

    __trace__ = None
    __async_trace__ = None
    __v2_compat__ = False  # set by old base in celery.task.base

    MaxRetriesExceededError = MaxRetriesExceededError
    OperationalError = OperationalError

    #: Execution strategy used, or the qualified name of one.
    Strategy = "celery.worker.strategy:default"

    #: Request class used, or the qualified name of one.
    Request = "celery.worker.request:Request"

    #: The application instance associated with this task class.
    _app = None

    #: Name of the task.
    name = None

    #: Enable argument checking.
    #: You can set this to false if you don't want the signature to be
    #: checked when calling the task.
    #: Defaults to :attr:`app.strict_typing <@Celery.strict_typing>`.
    typing = None

    #: Maximum number of retries before giving up.  If set to :const:`None`,
    #: it will **never** stop retrying.
    max_retries = 3

    #: Maximum number of retries for :attr:`autoretry_for`, instead of :attr:`max_retries`.
    override_max_retries = None

    #: Default time in seconds before a retry of the task should be
    #: executed.  3 minutes by default.
    default_retry_delay = 3 * 60

    #: Rate limit for this task type.  Examples: :const:`None` (no rate
    #: limit), `'100/s'` (hundred tasks a second), `'100/m'` (hundred tasks
    #: a minute),`'100/h'` (hundred tasks an hour)
    rate_limit = None

    #: If enabled the worker won't store task state and return values
    #: for this task.  Defaults to the :setting:`task_ignore_result`
    #: setting.
    ignore_result = None

    #: If enabled the request will keep track of subtasks started by
    #: this task, and this information will be sent with the result
    #: (``result.children``).  Not used if the result of this task is
    #: not stored.
    trail = True

    #: If enabled the worker will send monitoring events related to
    #: this task (but only if the worker is configured to send
    #: task related events).
    #: Note that this has no effect on the task-failure event case
    #: where a task is not registered (as it will have no task class
    #: to check this flag).
    send_events = True

    #: When enabled errors will be stored even if the task is otherwise
    #: configured to ignore results.
    store_errors_even_if_ignored = None

    #: The name of a serializer that are registered with
    #: :mod:`kombu.serialization.registry`.  Default is `'json'`.
    serializer = None

    #: Hard time limit.
    #: Defaults to the :setting:`task_time_limit` setting.
    time_limit = None

    #: Soft time limit.
    #: Defaults to the :setting:`task_soft_time_limit` setting.
    soft_time_limit = None

    # The hard and the soft limit before control.time_limit() changed them. Clients still send these.
    _sent_time_limits: tuple[float | None, float | None] | None = None

    #: The result store backend used for this task.
    backend = None

    #: If enabled the task will report its status as 'started' when the task
    #: is executed by a worker.  Disabled by default as the normal behavior
    #: is to not report that level of granularity.  Tasks are either pending,
    #: finished, or waiting to be retried.
    #:
    #: Having a 'started' status can be useful for when there are long
    #: running tasks and there's a need to report what task is currently
    #: running.
    #:
    #: The application default can be overridden using the
    #: :setting:`task_track_started` setting.
    track_started = None

    #: When enabled messages for this task will be acknowledged **after**
    #: the task has been executed, and not *right before* (the
    #: default behavior).
    #:
    #: Please note that this means the task may be executed twice if the
    #: worker crashes mid execution.
    #:
    #: The application default can be overridden with the
    #: :setting:`task_acks_late` setting.
    acks_late = None

    #: When enabled messages for this task will be acknowledged even if it
    #: fails or times out.
    #:
    #: Configuring this setting only applies to tasks that are
    #: acknowledged **after** they have been executed and only if
    #: :setting:`task_acks_late` is enabled.
    #:
    #: The application default can be overridden with the
    #: :setting:`task_acks_on_failure_or_timeout` setting.
    #:
    #: .. deprecated:: 6.0
    #:     Use :attr:`acks_on_failure` and :attr:`acks_on_timeout` instead.
    acks_on_failure_or_timeout = None

    #: When enabled messages for this task will be acknowledged on failure.
    #: Falls back to :attr:`acks_on_failure_or_timeout` if :const:`None`.
    #:
    #: Configuring this setting only applies to tasks that are
    #: acknowledged **after** they have been executed and only if
    #: :setting:`task_acks_late` is enabled.
    #:
    #: The application default can be overridden with the
    #: :setting:`task_acks_on_failure` setting.
    acks_on_failure = None

    #: When enabled messages for this task will be acknowledged on timeout.
    #: Falls back to :attr:`acks_on_failure_or_timeout` if :const:`None`.
    #:
    #: Configuring this setting only applies to tasks that are
    #: acknowledged **after** they have been executed and only if
    #: :setting:`task_acks_late` is enabled.
    #:
    #: The application default can be overridden with the
    #: :setting:`task_acks_on_timeout` setting.
    acks_on_timeout = None

    #: Even if :attr:`acks_late` is enabled, the worker will
    #: acknowledge tasks when the worker process executing them abruptly
    #: exits or is signaled (e.g., :sig:`KILL`/:sig:`INT`, etc).
    #:
    #: Setting this to true allows the message to be re-queued instead,
    #: so that the task will execute again by the same worker, or another
    #: worker.
    #:
    #: Warning: Enabling this can cause message loops; make sure you know
    #: what you're doing.
    reject_on_worker_lost = None

    #: Send a task that raised :exc:`SystemExit` or :exc:`KeyboardInterrupt`
    #: again the way :meth:`retry` does, so :attr:`max_retries` and
    #: :attr:`default_retry_delay` apply. After the retries run out, it fails.
    #: Takes precedence over :attr:`reject_on_worker_lost`, which applies only
    #: if the retry cannot be sent. Default: :setting:`task_retry_on_worker_lost`.
    retry_on_worker_lost = None

    #: Tuple of expected exceptions.
    #:
    #: These are errors that are expected in normal operation
    #: and that shouldn't be regarded as a real error by the worker.
    #: Currently this means that the state will be updated to an error
    #: state, but the worker won't log the event as an error.
    throws = ()

    #: Default task expiry time.
    expires = None

    #: Default task priority.
    priority = None

    #: Max length of result representation used in logs and events.
    resultrepr_maxsize = 1024

    #: Task request stack, the current request will be the topmost.
    request_stack = None

    #: Some may expect a request to exist even if the task hasn't been
    #: called.  This should probably be deprecated.
    _default_request = None

    #: Deprecated attribute ``abstract`` here for compatibility.
    abstract = True

    _exec_options = None

    #: Set for tasks created with ``pydantic=True``: dumps the models passed
    #: by the caller that the task gets back as equal models.
    _dump_pydantic_arguments = None

    __bound__ = False

    from_config = (
        ("serializer", "task_serializer"),
        ("rate_limit", "task_default_rate_limit"),
        ("priority", "task_default_priority"),
        ("time_limit", "task_time_limit"),
        ("soft_time_limit", "task_soft_time_limit"),
        ("track_started", "task_track_started"),
        ("acks_late", "task_acks_late"),
        ("acks_on_failure_or_timeout", "task_acks_on_failure_or_timeout"),
        ("acks_on_failure", "task_acks_on_failure"),
        ("acks_on_timeout", "task_acks_on_timeout"),
        ("reject_on_worker_lost", "task_reject_on_worker_lost"),
        ("retry_on_worker_lost", "task_retry_on_worker_lost"),
        ("ignore_result", "task_ignore_result"),
        ("store_eager_result", "task_store_eager_result"),
        ("store_errors_even_if_ignored", "task_store_errors_even_if_ignored"),
    )

    _backend = None  # set by backend property.

    # - Tasks are lazily bound, so that configuration is not set
    # - until the task is actually used

    @classmethod
    def bind(cls, app):
        was_bound, cls.__bound__ = cls.__bound__, True
        cls._app = app
        conf = app.conf
        cls._exec_options = None  # clear option cache

        if not was_bound:
            for attr in _DEPRECATED_ROUTING_ATTRS:
                # `cls.__dict__`, not `getattr`: only a value declared on this
                # task counts. Every task inherits these from Task itself.
                if attr in cls.__dict__:
                    deprecated.warn(
                        description=f"The {attr!r} task attribute",
                        removal="7.0",
                        alternative="Use the task_routes setting instead.",
                    )

        if cls.typing is None:
            cls.typing = conf.get("strict_typing", app.strict_typing)

        for attr_name, config_name in cls.from_config:
            if getattr(cls, attr_name, None) is None:
                setattr(cls, attr_name, conf[config_name])

        # decorate with annotations from config.
        if not was_bound:
            cls.annotate()

            from celery.utils.threads import LocalStack

            cls.request_stack = LocalStack()

        # Neither of the new flags was set anywhere, so inherit whatever the
        # one they replace says (upstream 40c234919). After annotate(), which
        # can set that one.
        if cls.acks_on_failure is None:
            cls.acks_on_failure = cls.acks_on_failure_or_timeout if cls.acks_on_failure_or_timeout is not None else True
        if cls.acks_on_timeout is None:
            cls.acks_on_timeout = cls.acks_on_failure_or_timeout if cls.acks_on_failure_or_timeout is not None else True

        # PeriodicTask uses this to add itself to the PeriodicTask schedule.
        cls.on_bound(app)

        return app

    @classmethod
    def on_bound(cls, app):
        """Called when the task is bound to an app.

        Note:
            This class method can be defined to do additional actions when
            the task class is bound to an app.
        """

    @classmethod
    def _get_app(cls):
        if cls._app is None:
            cls._app = current_app
        if not cls.__bound__:
            # The app property's __set__  method is not called
            # if Task.app is set (on the class), so must bind on use.
            cls.bind(cls._app)
        return cls._app

    app = class_property(_get_app, bind)

    @classmethod
    def annotate(cls):
        for d in resolve_all_annotations(cls.app.annotations, cls):
            for key, value in d.items():
                if key.startswith("@"):
                    cls.add_around(key[1:], value)
                else:
                    setattr(cls, key, value)

    @classmethod
    def add_around(cls, attr, around):
        orig = getattr(cls, attr)
        if getattr(orig, "__wrapped__", None):
            orig = orig.__wrapped__
        meth = around(orig)
        meth.__wrapped__ = orig
        setattr(cls, attr, meth)

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

        def depth(method):
            return next(depth for depth, base in enumerate(cls.__mro__) if method in vars(base))

        if cls.run is Task.run and cls.arun is not Task.arun:
            # The worker looks at `run` to tell an async task.
            cls.run = _run_with_arun
        if depth("apply_async") < depth("aapply_async"):
            # The override counts for a task that an async caller sends, too.
            cls.apply_async = _mark_override(cls.apply_async)
            cls.aapply_async = _aapply_async_with_apply_async

    def __call__(self, *args, **kwargs):
        if inspect.iscoroutinefunction(self.run):
            # The body runs after this returns, so the request has to stay
            # pushed for longer than the call.
            return self._acall(args, kwargs)
        _task_stack.push(self)
        self.push_request(args=args, kwargs=kwargs)
        try:
            return self.run(*args, **kwargs)
        finally:
            self.pop_request()
            _task_stack.pop()

    async def _acall(self, args, kwargs):
        _task_stack.push(self)
        self.push_request(args=args, kwargs=kwargs)
        try:
            return await self.run(*args, **kwargs)
        finally:
            self.pop_request()
            _task_stack.pop()

    __class_getitem__ = classmethod(types.GenericAlias)  # type: ignore[var-annotated]

    def __reduce__(self):
        # - tasks are pickled into the name of the task only, and the receiver
        # - simply grabs it from the local registry.
        # - in later versions the module of the task is also included,
        # - and the receiving side tries to import that module so that
        # - it will work even if the task hasn't been registered.
        mod = type(self).__module__
        mod = mod if mod and mod in sys.modules else None
        return (_unpickle_task_v2, (self.name, mod), None)

    def run(self, *args, **kwargs):
        """The body of the task executed by workers."""
        raise NotImplementedError("Tasks must define the run method.")

    async def arun(self, *args, **kwargs):
        """Async version of the task body.

        Override this method and not :meth:`run` to define an async task. If
        not overridden, this will delegate to :meth:`run` - calling it directly
        if it's async, or wrapping with sync_to_async if it's sync.

        Example:
            .. code-block:: python

                class MyAsyncTask(Task):
                    async def arun(self, x, y):
                        result = await some_async_operation(x, y)
                        return result
        """
        if inspect.iscoroutinefunction(self.run):
            return await self.run(*args, **kwargs)
        result = await sync_to_async(self.run, thread_sensitive=False)(*args, **kwargs)
        # A decorator can hide an async function.
        return await result if asyncio.iscoroutine(result) else result

    def start_strategy(self, app, consumer, **kwargs):
        return instantiate(self.Strategy, self, app, consumer, **kwargs)

    def delay(self, *args, **kwargs):
        """Star argument version of :meth:`apply_async`.

        Does not support the extra options enabled by :meth:`apply_async`.

        Arguments:
            *args (Any): Positional arguments passed on to the task.
            **kwargs (Any): Keyword arguments passed on to the task.
        Returns:
            celery.result.AsyncResult: Future promise.
        """
        return self.apply_async(args, kwargs)

    async def adelay(self, *args, **kwargs):
        """Async version of :meth:`delay`.

        Star argument version of :meth:`aapply_async`.

        Does not support the extra options enabled by :meth:`aapply_async`.

        Arguments:
            *args (Any): Positional arguments passed on to the task.
            **kwargs (Any): Keyword arguments passed on to the task.
        Returns:
            celery.result.AsyncResult: Future promise.
        """
        return await self.aapply_async(args, kwargs)

    def apply_async(
        self, args=None, kwargs=None, task_id=None, producer=None, link=None, link_error=None, shadow=None, **options
    ):
        """Apply tasks asynchronously by sending a message.

        Arguments:
            args (Tuple): The positional arguments to pass on to the task.

            kwargs (Dict): The keyword arguments to pass on to the task.

            countdown (float): Number of seconds into the future that the
                task should execute.  Defaults to immediate execution.
                The seconds are elapsed time, also across a DST change.

            eta (~datetime.datetime): Absolute time and date of when the task
                should be executed.  May not be specified if `countdown`
                is also supplied.

            expires (float, ~datetime.datetime): Datetime or
                seconds in the future for the task should expire.
                The task won't be executed after the expiration time.
                Seconds are elapsed time, also across a DST change.

            shadow (str): Override task name used in logs/monitoring.
                Default is retrieved from :meth:`shadow_name`.

            connection (kombu.Connection): Reuse existing broker connection
                instead of acquiring one from the connection pool.

            retry (bool): If enabled sending of the task message will be
                retried in the event of connection loss or failure.
                Default is taken from the :setting:`task_publish_retry`
                setting.  Note that you need to handle the
                producer/connection manually for this to work.

            retry_policy (Mapping): Override the retry policy used.
                See the :setting:`task_publish_retry_policy` setting.

            time_limit (int): If set, overrides the default time limit.

            soft_time_limit (int): If set, overrides the default soft
                time limit.

            queue (str, kombu.Queue): The queue to route the task to.
                This must be a key present in :setting:`task_queues`, or
                :setting:`task_create_missing_queues` must be
                enabled.  See :ref:`guide-routing` for more
                information.

            exchange (str, kombu.Exchange): Named custom exchange to send the
                task to.  Usually not used in combination with the ``queue``
                argument.  A direct exchange needs a ``routing_key`` too,
                otherwise the task goes to the queue.

            routing_key (str): Custom routing key used to route the task to a
                worker server.  If in combination with a ``queue`` argument
                only used to specify custom routing keys to topic exchanges.

            priority (int): The task priority, a number between 0 and 9.
                Defaults to the :attr:`priority` attribute.

            serializer (str): Serialization method to use.
                Can be `pickle`, `json`, `yaml`, `msgpack` or any custom
                serialization method that's been registered
                with :mod:`kombu.serialization.registry`.
                Defaults to the :attr:`serializer` attribute.

            compression (str): Optional compression method
                to use.  Can be one of ``zlib``, ``bzip2``,
                or any custom compression methods registered with
                :func:`kombu.compression.register`.
                Defaults to the :setting:`task_compression` setting.

            link (Signature): A single, or a list of tasks signatures
                to apply if the task returns successfully.

            link_error (Signature): A single, or a list of task signatures
                to apply if an error occurs while executing the task.

            producer (kombu.Producer): custom producer to use when publishing
                the task.

            add_to_parent (bool): If set to True (default) and the task
                is applied while executing another task, then the result
                will be appended to the parent tasks ``request.children``
                attribute.  Trailing can also be disabled by default using the
                :attr:`trail` attribute

            ignore_result (bool): If set to `False` (default) the result
                of a task will be stored in the backend. If set to `True`
                the result will not be stored. This can also be set
                using the :attr:`ignore_result` in the `app.task` decorator.

            publisher (kombu.Producer): Deprecated alias to ``producer``.

            headers (Dict): Message headers to be included in the message.
                The headers can be used as an overlay for custom labeling
                using the :ref:`canvas-stamping` feature.

            task_id (str): Optional argument to override the default task id.
                By default, Celery generates a unique id (UUID4) for every task
                submission. You can instead provide your own string identifier.
                If supplied, this value will be used as the task’s id instead
                of generating one automatically. Be careful to avoid collisions
                when overriding task ids.

        Returns:
            celery.result.AsyncResult: Promise of future evaluation.

        Raises:
            TypeError: If not enough arguments are passed, or too many
                arguments are passed.  Note that signature checks may
                be disabled by specifying ``@task(typing=False)``.
            ValueError: If soft_time_limit and time_limit both are set
                but soft_time_limit is greater than time_limit
            kombu.exceptions.OperationalError: If a connection to the
               transport cannot be made, or if the connection is lost.

        Note:
            Also supports all keyword arguments supported by
            :meth:`kombu.Producer.publish`.
        """
        return self._apply_async_impl(
            args=args,
            kwargs=kwargs,
            task_id=task_id,
            producer=producer,
            link=link,
            link_error=link_error,
            shadow=shadow,
            **options,
        )

    def _prepare_apply_async(self, args=None, kwargs=None, shadow=None, **options):
        """Prepare for apply_async without performing I/O.

        This method handles validation and option merging. It is shared
        by both sync and async apply_async implementations.

        Returns:
            tuple: (args, kwargs, shadow, options, app) with prepared values.

        Raises:
            ValueError: If soft_time_limit > time_limit.
            TypeError: If typing is enabled and arguments don't match signature.
        """
        if self.soft_time_limit and self.time_limit and self.soft_time_limit > self.time_limit:
            raise ValueError("soft_time_limit must be less than or equal to time_limit")

        if self.typing:
            try:
                check_arguments = self.__header__
            except AttributeError:  # pragma: no cover
                pass
            else:
                check_arguments(*(args or ()), **(kwargs or {}))

        if self.__v2_compat__:
            shadow = shadow or self.shadow_name(self(), args, kwargs, options)
        else:
            shadow = shadow or self.shadow_name(args, kwargs, options)

        options = dict(self._get_exec_options(), **options)

        # Pickle sends models as they are.
        if self._dump_pydantic_arguments is not None and options.get("serializer") != "pickle":
            args, kwargs = self._dump_pydantic_arguments(args, kwargs)

        options.setdefault("ignore_result", self.ignore_result)

        app = self._get_app()
        return args, kwargs, shadow, options, app

    def _apply_async_impl(
        self, args=None, kwargs=None, task_id=None, producer=None, link=None, link_error=None, shadow=None, **options
    ):
        """Internal implementation of apply_async.

        Separated to allow async version to share preparation logic.
        """
        loop = _aapply_async_loop.get()
        if loop is not None and loop.is_running():
            return self._apply_async_on(
                loop,
                args,
                kwargs,
                task_id=task_id,
                producer=producer,
                link=link,
                link_error=link_error,
                shadow=shadow,
                **options,
            )
        args, kwargs, shadow, options, app = self._prepare_apply_async(
            args=args, kwargs=kwargs, shadow=shadow, **options
        )

        if app.conf.task_always_eager:
            serializer = options.get("serializer") or app.conf.task_serializer
            body = args, kwargs
            content_type, content_encoding, data = serialization.dumps(
                body,
                serializer,
            )
            args, kwargs = serialization.loads(data, content_type, content_encoding, accept=[content_type])
            # The body may send its own task again.
            with denied_join_result(), _in_override(None):
                return self.apply(args, kwargs, task_id=task_id or uuid(), link=link, link_error=link_error, **options)
        else:
            return app.send_task(
                self.name,
                args,
                kwargs,
                task_id=task_id,
                producer=producer,
                link=link,
                link_error=link_error,
                result_cls=self.AsyncResult,
                shadow=shadow,
                task_type=self,
                **options,
            )

    def _apply_async_on(self, loop, args, kwargs, **options):
        """Do what :meth:`aapply_async` does, on the loop that waits for this thread."""
        token = _aapply_async_loop.set(None)
        try:
            return asyncio.run_coroutine_threadsafe(Task.aapply_async(self, args, kwargs, **options), loop).result()
        finally:
            _aapply_async_loop.reset(token)

    async def aapply_async(
        self, args=None, kwargs=None, task_id=None, producer=None, link=None, link_error=None, shadow=None, **options
    ):
        """Async version of :meth:`apply_async`.

        Apply tasks asynchronously by sending a message.

        This method shares validation and preparation logic with :meth:`apply_async`,
        only wrapping the actual I/O operations with sync_to_async. For the normal
        path (not task_always_eager), it delegates to :meth:`app.asend_task` which
        has the same shared-core design.

        Arguments and return value are the same as :meth:`apply_async`.
        """
        args, kwargs, shadow, options, app = self._prepare_apply_async(
            args=args, kwargs=kwargs, shadow=shadow, **options
        )

        if app.conf.task_always_eager:
            serializer = options.get("serializer") or app.conf.task_serializer
            body = args, kwargs
            content_type, content_encoding, data = serialization.dumps(
                body,
                serializer,
            )
            eager_args, eager_kwargs = serialization.loads(data, content_type, content_encoding, accept=[content_type])
            # The body may send its own task again.
            with denied_join_result(), _in_override(None):
                # Use aapply() which uses the async tracer - this properly handles
                # async task functions without blocking the event loop
                return await self.aapply(
                    eager_args, eager_kwargs, task_id=task_id or uuid(), link=link, link_error=link_error, **options
                )
        else:
            # Normal path: delegate to asend_task which has its own shared-core design
            return await app.asend_task(
                self.name,
                args,
                kwargs,
                task_id=task_id,
                producer=producer,
                link=link,
                link_error=link_error,
                result_cls=self.AsyncResult,
                shadow=shadow,
                task_type=self,
                **options,
            )

    def shadow_name(self, args, kwargs, options):
        """Override for custom task name in worker logs/monitoring.

        Example:
            .. code-block:: python

                from celery.utils.imports import qualname

                def shadow_name(task, args, kwargs, options):
                    return qualname(args[0])

                @app.task(shadow_name=shadow_name, serializer='pickle')
                def apply_function_async(fun, *args, **kwargs):
                    return fun(*args, **kwargs)

        Arguments:
            args (Tuple): Task positional arguments.
            kwargs (Dict): Task keyword arguments.
            options (Dict): Task execution options.
        """

    def signature_from_request(self, request=None, args=None, kwargs=None, queue=None, **extra_options):
        request = self.request if request is None else request
        args = request.args if args is None else args
        kwargs = request.kwargs if kwargs is None else kwargs
        options = {
            **request.as_execution_options(),
            # The caller's per-send override, which Context's class-level default would hide.
            "ignore_result": get_actual_ignore_result(self, request),
            **extra_options,
        }
        delivery_info = request.delivery_info or {}
        priority = delivery_info.get("priority")
        if priority is not None:
            options["priority"] = priority
        if queue:
            options["queue"] = queue
        else:
            exchange = delivery_info.get("exchange")
            routing_key = delivery_info.get("routing_key")
            if exchange == "" and routing_key:
                # sent to anon-exchange
                options["queue"] = routing_key
            else:
                options.update(delivery_info)
        return self.signature(args, kwargs, options, type=self, **extra_options)

    subtask_from_request = signature_from_request  # XXX compat

    def retry(
        self, args=None, kwargs=None, exc=None, throw=True, eta=None, countdown=None, max_retries=None, **options
    ):
        """Retry the task, adding it to the back of the queue.

        Example:
            >>> from imaginary_twitter_lib import Twitter
            >>> from proj.celery import app

            >>> @app.task(bind=True)
            ... def tweet(self, auth, message):
            ...     twitter = Twitter(oauth=auth)
            ...     try:
            ...         twitter.post_status_update(message)
            ...     except twitter.FailWhale as exc:
            ...         # Retry in 5 minutes.
            ...         raise self.retry(countdown=60 * 5, exc=exc)

        Note:
            Although the task will never return above as `retry` raises an
            exception to notify the worker, we use `raise` in front of the
            retry to convey that the rest of the block won't be executed.

        Note:
            From an ``async def`` task body this stalls the loop the body runs
            on while the retry is published. ``raise await self.aretry(...)``
            does the same without stalling it.

        Arguments:
            args (Tuple): Positional arguments to retry with.
            kwargs (Dict): Keyword arguments to retry with.
            exc (Exception): Custom exception to report when the max retry
                limit has been exceeded (default:
                :exc:`~@MaxRetriesExceededError`).

                If this argument is set and retry is called while
                an exception was raised (``sys.exc_info()`` is set)
                it will attempt to re-raise the current exception.

                If no exception was raised it will raise the ``exc``
                argument provided.
            countdown (float): Time in seconds to delay the retry for.
            eta (~datetime.datetime): Explicit time and date to run the
                retry at.
            max_retries (int): If set, overrides the default retry limit for
                this execution.  Changes to this parameter don't propagate to
                subsequent task retry attempts.  A value of :const:`None`,
                means "use the default", so if you want infinite retries you'd
                have to set the :attr:`max_retries` attribute of the task to
                :const:`None` first.
            time_limit (int): If set, overrides the default time limit.
            soft_time_limit (int): If set, overrides the default soft
                time limit.
            throw (bool): If this is :const:`False`, don't raise the
                :exc:`~@Retry` exception, that tells the worker to mark
                the task as being retried.  Note that this means the task
                will be marked as failed if the task raises an exception,
                or successful if it returns after the retry call.
            **options (Any): Extra options to pass on to :meth:`apply_async`.

        Raises:

            celery.exceptions.Retry:
                To tell the worker that the task has been re-sent for retry.
                This always happens, unless the `throw` keyword argument
                has been explicitly set to :const:`False`, and is considered
                normal operation.
        """
        S, ret, is_eager = self._prepare_retry(
            args=args,
            kwargs=kwargs,
            exc=exc,
            throw=throw,
            eta=eta,
            countdown=countdown,
            max_retries=max_retries,
            **options,
        )

        if is_eager:
            # if task was executed eagerly using apply(),
            # then the retry must also be executed eagerly in apply method
            if throw:
                raise ret
            return ret

        if _stores_errors(self, self.request):
            # Stored after the publish, it could replace the outcome of the next run.
            _store_retry_from_any_context(self, ret, _format_retry(ret))
        try:
            _publish_from_any_context(S)
        except Exception as exc:
            raise Reject(exc, requeue=False) from exc
        if throw:
            raise ret
        return ret

    def _prepare_retry(
        self, args=None, kwargs=None, exc=None, throw=True, eta=None, countdown=None, max_retries=None, **options
    ):
        """Prepare for retry without performing I/O.

        Returns:
            tuple: (signature, retry_exc, is_eager) where:
                - signature: The signature to apply for retry
                - retry_exc: The Retry exception to raise/return
                - is_eager: Whether this is an eager execution
        """
        request = self.request
        retries = request.retries + 1

        # Not in worker or emulated by (apply/always_eager),
        # so just raise the original exception.
        if request.called_directly and not request._batch_item:
            # raises orig stack if PyErr_Occurred,
            # and augments with exc' if that argument is defined.
            raise_with_context(exc or Retry("Task can be retried", None))

        if max_retries is None:
            max_retries = self.max_retries
        else:
            request._max_retries = max_retries

        if not eta and countdown is None:
            countdown = self.default_retry_delay

        # Explicit args or kwargs can switch how the task's parameters are
        # passed: keep the inherited values that do not conflict with them.
        if (args is not None and kwargs is None and request.kwargs) or (
            kwargs is not None and args is None and request.args
        ):
            try:
                # FORWARDREF: a type hint may exist for the type checker only.
                run_signature = inspect.signature(self.run, annotation_format=annotationlib.Format.FORWARDREF)
            except TypeError, ValueError:
                pass  # Left to the task's argument check.
            else:
                if args is not None:
                    positional = [
                        p
                        for p in run_signature.parameters.values()
                        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    ]
                    kwargs = dict(request.kwargs)
                    for p in positional[: len(args)]:
                        if p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD:
                            kwargs.pop(p.name, None)
                else:
                    # An explicit keyword may replace an inherited positional argument. Binding
                    # the inherited values to names keeps *args and positional-only parameters in place.
                    try:
                        bound = run_signature.bind_partial(*request.args)
                    except TypeError:
                        pass  # Left to the task's argument check.
                    else:
                        kwargs = dict(kwargs)
                        for name in list(kwargs):
                            if (
                                name in bound.arguments
                                and run_signature.parameters[name].kind == inspect.Parameter.POSITIONAL_OR_KEYWORD
                            ):
                                bound.arguments[name] = kwargs.pop(name)
                        args, kwargs = bound.args, {**bound.kwargs, **kwargs}

        is_eager = request.is_eager
        S = self.signature_from_request(request, args, kwargs, countdown=countdown, eta=eta, retries=retries, **options)

        if max_retries is not None and retries > max_retries:
            # A `task_prerun` receiver can get here as well, and then the task must not run.
            request._retries_used_up = True
            if exc:
                # On Py3: will augment any current exception with
                # the exc' argument provided (raise exc from orig)
                raise_with_context(exc)
            raise self.MaxRetriesExceededError(
                f"Can't retry {self.name}[{request.id}] args:{S.args} kwargs:{S.kwargs}",
                task_args=S.args,
                task_kwargs=S.kwargs,
            )

        ret = Retry(exc=exc, when=eta or countdown, is_eager=is_eager, sig=S)
        if request._batch_item:
            # The batch is retried instead, whatever `throw` says.
            raise ret
        return S, ret, is_eager

    async def aretry(
        self, args=None, kwargs=None, exc=None, throw=True, eta=None, countdown=None, max_retries=None, **options
    ):
        """Async version of :meth:`retry`.

        Arguments and return value are the same as :meth:`retry`.
        """
        S, ret, is_eager = self._prepare_retry(
            args=args,
            kwargs=kwargs,
            exc=exc,
            throw=throw,
            eta=eta,
            countdown=countdown,
            max_retries=max_retries,
            **options,
        )

        if is_eager:
            if throw:
                raise ret
            return ret

        if _stores_errors(self, self.request):
            # trace imports Task, so need to import inline.
            from celery.app.trace import astore_retry

            # Stored after the publish, it could replace the outcome of the next run.
            await astore_retry(self, self.request, ret, _format_retry(ret))
        try:
            await S.aapply_async()
        except Exception as exc:
            raise Reject(exc, requeue=False) from exc
        if throw:
            raise ret
        return ret

    def _prepare_apply(
        self,
        args=None,
        kwargs=None,
        link=None,
        link_error=None,
        task_id=None,
        retries=None,
        throw=None,
        logfile=None,
        loglevel=None,
        headers=None,
        **options,
    ):
        """Prepare for apply without performing task execution.

        Returns:
            tuple: (task, args, kwargs, task_id, retries, throw, request)
        """
        app = self._get_app()
        args = args or ()
        kwargs = kwargs or {}
        task_id = task_id or uuid()
        retries = retries or 0
        if throw is None:
            throw = app.conf.task_eager_propagates

        parent_task = _task_stack.top
        if parent_task and parent_task.request:
            parent_id = parent_task.request.id
            root_id = parent_task.request.root_id or task_id
        else:
            parent_id = None
            root_id = task_id

        # Make sure we get the task instance, not class.
        task = app._tasks[self.name]

        request = {
            "id": task_id,
            "task": self.name,
            "parent_id": parent_id,
            "root_id": root_id,
            "retries": retries,
            "is_eager": True,
            "logfile": logfile,
            "loglevel": loglevel or 0,
            "hostname": gethostname(),
            "callbacks": maybe_list(link),
            "errbacks": maybe_list(link_error),
            "headers": headers,
            "timelimit": (
                None
                if self.time_limit is None and self.soft_time_limit is None
                else [self.time_limit, self.soft_time_limit]
            ),
            "ignore_result": options.get("ignore_result", self.ignore_result),
            "delivery_info": {
                "is_eager": True,
                "exchange": options.get("exchange"),
                "routing_key": options.get("routing_key"),
                "priority": options.get("priority"),
            },
        }
        if "stamped_headers" in options:
            request["stamped_headers"] = maybe_list(options["stamped_headers"])
            request["stamps"] = {header: maybe_list(options.get(header, [])) for header in request["stamped_headers"]}
        if "_eager_chord_added" in options:
            request["_eager_chord_added"] = options["_eager_chord_added"]
        return task, args, kwargs, task_id, retries, throw, request

    @staticmethod
    def _eager_retry_options(retries, options):
        retry_options = {"retries": retries + 1}
        if "_eager_chord_added" in options:
            # The retried run is still a member of the eager chord.
            retry_options["_eager_chord_added"] = options["_eager_chord_added"]
        return retry_options

    def _process_apply_result(self, ret, retries, task_id):
        """Process result from tracer execution.

        Returns:
            tuple: (retval, tb, state, retry_sig) where retry_sig is the
                   signature to retry with, or None if no retry needed.
        """
        tb = None
        retval = ret.retval
        if isinstance(retval, ExceptionInfo):
            retval, tb = retval.exception, retval.traceback
            if isinstance(retval, ExceptionWithTraceback):
                retval = retval.exc
        if isinstance(retval, Retry) and retval.sig is not None:
            return retval, tb, None, retval.sig
        state = states.SUCCESS if ret.info is None else ret.info.state
        return retval, tb, state, None

    def apply(
        self,
        args=None,
        kwargs=None,
        link=None,
        link_error=None,
        task_id=None,
        retries=None,
        throw=None,
        logfile=None,
        loglevel=None,
        headers=None,
        **options,
    ):
        """Execute this task locally, by blocking until the task returns.

        Arguments:
            args (Tuple): positional arguments passed on to the task.
            kwargs (Dict): keyword arguments passed on to the task.
            throw (bool): Re-raise task exceptions.
                Defaults to the :setting:`task_eager_propagates` setting.

        Returns:
            celery.result.EagerResult: pre-evaluated result.
        """
        # trace imports Task, so need to import inline.
        from celery.app.trace import build_tracer

        task, args, kwargs, task_id, retries, throw, request = self._prepare_apply(
            args=args,
            kwargs=kwargs,
            link=link,
            link_error=link_error,
            task_id=task_id,
            retries=retries,
            throw=throw,
            logfile=logfile,
            loglevel=loglevel,
            headers=headers,
            **options,
        )

        tracer = build_tracer(task.name, task, eager=True, propagate=throw, app=self._get_app())
        ret = tracer(task_id, args, kwargs, request)
        retval, tb, state, retry_sig = self._process_apply_result(ret, retries, task_id)

        if retry_sig is not None:
            return retry_sig.apply(**self._eager_retry_options(retries, options))
        return EagerResult(task_id, retval, state, traceback=tb, name=self.name)

    async def aapply(
        self,
        args=None,
        kwargs=None,
        link=None,
        link_error=None,
        task_id=None,
        retries=None,
        throw=None,
        logfile=None,
        loglevel=None,
        headers=None,
        **options,
    ):
        """Async version of :meth:`apply`.

        If the task's run method is async, it is awaited directly.
        If it's sync, it's wrapped with sync_to_async.

        Arguments and return value are the same as :meth:`apply`.
        """
        # trace imports Task, so need to import inline.
        from celery.app.trace import build_async_tracer

        task, args, kwargs, task_id, retries, throw, request = self._prepare_apply(
            args=args,
            kwargs=kwargs,
            link=link,
            link_error=link_error,
            task_id=task_id,
            retries=retries,
            throw=throw,
            logfile=logfile,
            loglevel=loglevel,
            headers=headers,
            **options,
        )

        # Build async tracer that can await async tasks directly
        async_tracer = build_async_tracer(
            task.name,
            task,
            eager=True,
            propagate=throw,
            app=self._get_app(),
        )

        # Task execution with native async tracer
        ret = await async_tracer(task_id, args, kwargs, request)
        retval, tb, state, retry_sig = self._process_apply_result(ret, retries, task_id)

        if retry_sig is not None:
            return await retry_sig.aapply(**self._eager_retry_options(retries, options))
        return EagerResult(task_id, retval, state, traceback=tb, name=self.name)

    def AsyncResult(self, task_id, **kwargs):
        """Get AsyncResult instance for the specified task.

        Arguments:
            task_id (str): Task id to get result for.
        """
        return self._get_app().AsyncResult(task_id, backend=self.backend, task_name=self.name, **kwargs)

    def signature(self, args=None, *starargs, **starkwargs):
        """Create signature.

        Returns:
            :class:`~celery.signature`:  object for
                this task, wrapping arguments and execution options
                for a single task invocation.
        """
        starkwargs.setdefault("app", self.app)
        return signature(self, args, *starargs, **starkwargs)

    subtask = signature  # XXX compat

    def s(self, *args, **kwargs):
        """Create signature.

        Shortcut for ``.s(*a, **k) -> .signature(a, k)``.
        """
        return self.signature(args, kwargs)

    def si(self, *args, **kwargs):
        """Create immutable signature.

        Shortcut for ``.si(*a, **k) -> .signature(a, k, immutable=True)``.
        """
        return self.signature(args, kwargs, immutable=True)

    def chunks(self, it, n):
        """Create a :class:`~celery.canvas.chunks` task for this task."""
        from celery import chunks

        return chunks(self.s(), it, n, app=self.app)

    def map(self, it):
        """Create a :class:`~celery.canvas.xmap` task from ``it``."""
        from celery import xmap

        return xmap(self.s(), it, app=self.app)

    def starmap(self, it):
        """Create a :class:`~celery.canvas.xstarmap` task from ``it``."""
        from celery import xstarmap

        return xstarmap(self.s(), it, app=self.app)

    def send_event(self, type_, retry=True, retry_policy=None, **fields):
        """Send monitoring event message.

        This can be used to add custom event types in :pypi:`Flower`
        and other monitors.

        Arguments:
            type_ (str):  Type of event, e.g. ``"task-failed"``.

        Keyword Arguments:
            retry (bool):  Retry sending the message
                if the connection is lost.  Default is taken from the
                :setting:`task_publish_retry` setting.
            retry_policy (Mapping): Retry settings.  Default is taken
                from the :setting:`task_publish_retry_policy` setting.
            **fields (Any): Map containing information about the event.
                Must be JSON serializable.

        Note:
            From an ``async def`` task body this stalls the loop the body runs
            on until the event is out. :meth:`asend_event` does the same
            without stalling it.
        """
        return default_loop_runner().run_from_any_thread(
            self.asend_event(type_, retry=retry, retry_policy=retry_policy, **fields)
        )

    async def asend_event(self, type_, retry=True, retry_policy=None, **fields):
        """Async version of :meth:`send_event`.

        Arguments and return value are the same as :meth:`send_event`.
        """
        req = self.request
        if retry_policy is None:
            retry_policy = self.app.conf.task_publish_retry_policy
        with self.app.events.default_dispatcher(hostname=req.hostname) as d:
            sent = d.send(type_, uuid=req.id, retry=retry, retry_policy=retry_policy, **fields)
            # A disabled or buffering dispatcher schedules nothing and
            # returns None instead of an awaitable.
            return await sent if inspect.isawaitable(sent) else sent

    def replace(self, sig):
        """Replace this task, with a new task inheriting the task id.

        Execution of the host task ends immediately and no subsequent statements
        will be run.

        .. versionadded:: 4.0

        Arguments:
            sig (Signature): signature to replace with.

        Raises:
            ~@Replaced: This is always raised, also when the task runs eagerly.
            It is best to always use ``return self.replace(...)`` to convey
            to the reader that the task won't continue after being replaced.

        Note:
            From an ``async def`` task body this stalls the loop the body runs
            on while the replacement is published. ``return await
            self.areplace(...)`` does the same without stalling it.
        """
        result = self.on_replace(self._prepare_replace(sig))
        if self.request.is_eager:
            raise EagerReplaced(result)
        return result

    async def areplace(self, sig):
        """Async version of :meth:`replace`.

        Arguments and return value are the same as :meth:`replace`.
        """
        result = await self.aon_replace(self._prepare_replace(sig))
        if self.request.is_eager:
            raise EagerReplaced(result)
        return result

    def _prepare_replace(self, sig):
        """Build the replacement signature without sending it."""
        chord = self.request.chord
        if "chord" in sig.options:
            raise ImproperlyConfigured("A signature replacing a task must not be part of a chord")
        if isinstance(sig, _chain) and not getattr(sig, "tasks", True):
            raise ImproperlyConfigured("Cannot replace with an empty chain")

        # Ensure callbacks or errbacks from the replaced signature are retained
        sig = _end_with_one_task(sig, self.app.tasks["celery.accumulate"].s(index=0))
        if not self.request.is_eager:
            # An eager task runs them itself, with the result of its replacement.
            for callback in maybe_list(self.request.callbacks) or []:
                sig.link(callback)
            for errback in maybe_list(self.request.errbacks) or []:
                sig.link_error(errback)
        # If the replacement signature is a chain, we need to move callbacks
        # down to the final task so they run at the right time even if we
        # proceed to link further tasks from the original request below.
        # Leaving them on the chain as well would link them twice.
        if isinstance(sig, _chain) and "link" in sig.options:
            sig.tasks[-1].extend_list_option("link", sig.options.pop("link"))
        # We need to freeze the replacement signature with the current task's
        # ID to ensure that we don't disassociate it from the existing task IDs
        # which would break previously constructed results objects. The chord
        # goes to the task that returns the result, as in a chord header.
        sig.freeze(self.request.id, group_id=self.request.group, chord=chord, group_index=self.request.group_index)
        # Ensure the important options from the original signature are retained
        replaced_task_nesting = self.request.get("replaced_task_nesting", 0) + 1
        sig.set(
            chord=chord,
            group_id=self.request.group,
            group_index=self.request.group_index,
            root_id=self.request.root_id,
            replaced_task_nesting=replaced_task_nesting,
        )

        # If the replaced task is a chain, we want to set all of the chain tasks
        # with the same replaced_task_nesting value to mark their replacement nesting level
        if isinstance(sig, _chain):
            for chain_task in maybe_list(sig.tasks) or []:
                chain_task.set(replaced_task_nesting=replaced_task_nesting)

        # If the task being replaced is part of a chain, we need to re-create
        # it with the replacement signature - these subsequent tasks will
        # retain their original task IDs as well
        for t in reversed(self.request.chain or []):
            chain_task = signature(t, app=self.app)
            chain_task.set(replaced_task_nesting=replaced_task_nesting)
            sig |= chain_task
        return sig

    def add_to_chord(self, sig, lazy=False):
        """Add signature to the chord the current task is a member of.

        .. versionadded:: 4.0

        Supported by the Valkey/Redis result backend, and by chords run
        eagerly (:setting:`task_always_eager` or ``chord.apply()``). There the
        signature is applied at once and its result goes to the chord body
        after the results of the header. On a worker the results can come in
        any order, so the body shouldn't rely on their order.

        Arguments:
            sig (Signature): Signature to extend chord with.
            lazy (bool): If enabled the new task won't actually be called,
                and ``sig.delay()`` must be called manually.

        Raises:
            ValueError: If the current task isn't a member of any chord.
            NotImplementedError: If ``lazy`` is enabled in a chord that
                runs eagerly.

        Note:
            From an ``async def`` task body this stalls the loop the body runs
            on while the signature is published. :meth:`aadd_to_chord` does the
            same without stalling it.
        """
        added = self._eager_chord_added(lazy)
        if added is not None:
            # The added task is a member of the eager chord too.
            result = sig.apply(_eager_chord_added=added)
            added.append(result)
            return result
        result = self._prepare_add_to_chord(sig)
        self.backend.add_to_chord(self.request.group, result)
        return sig if lazy else _publish_from_any_context(sig)

    async def aadd_to_chord(self, sig, lazy=False):
        """Async version of :meth:`add_to_chord`.

        Arguments and return value are the same as :meth:`add_to_chord`.
        """
        added = self._eager_chord_added(lazy)
        if added is not None:
            result = await sig.aapply(_eager_chord_added=added)
            added.append(result)
            return result
        result = self._prepare_add_to_chord(sig)
        await sync_to_async(self.backend.add_to_chord, thread_sensitive=False)(self.request.group, result)
        return sig if lazy else await sig.aapply_async()

    def _eager_chord_added(self, lazy):
        """Return the list an eager chord keeps the added tasks' results in, if any."""
        added = self.request._eager_chord_added
        if added is not None and lazy:
            # The result of a later sig.delay() can't reach the body.
            raise NotImplementedError("add_to_chord(lazy=True) is not supported in a chord that runs eagerly")
        return added

    def _prepare_add_to_chord(self, sig):
        """Stamp `sig` with the current chord and freeze it."""
        if not self.request.chord:
            raise ValueError("Current task is not member of any chord")
        sig.set(
            group_id=self.request.group,
            group_index=self.request.group_index,
            chord=self.request.chord,
            root_id=self.request.root_id,
        )
        return sig.freeze()

    def update_state(self, task_id=None, state=None, meta=None, **kwargs):
        """Update task state.

        Arguments:
            task_id (str): Id of the task to update.
                Defaults to the id of the current task.
            state (str): New state.
            meta (Dict): State meta-data.
        """
        if task_id is None:
            task_id = self.request.id
        self.backend.store_result(task_id, meta, state, request=self.request, **kwargs)

    def before_start(self, task_id, args, kwargs):
        """Handler called before the task starts.

        .. versionadded:: 5.2

        Arguments:
            task_id (str): Unique id of the task to execute.
            args (Tuple): Original arguments for the task to execute.
            kwargs (Dict): Original keyword arguments for the task to execute.

        Returns:
            None: The return value of this handler is ignored.
        """

    def on_success(self, retval, task_id, args, kwargs):
        """Success handler.

        Run by the worker if the task executes successfully.

        Arguments:
            retval (Any): The return value of the task.
            task_id (str): Unique id of the executed task.
            args (Tuple): Original arguments for the executed task.
            kwargs (Dict): Original keyword arguments for the executed task.

        Returns:
            None: The return value of this handler is ignored.
        """

    def on_retry(self, exc, task_id, args, kwargs, einfo):
        """Retry handler.

        This is run by the worker when the task is to be retried.

        Arguments:
            exc (Exception): The exception sent to :meth:`retry`.
            task_id (str): Unique id of the retried task.
            args (Tuple): Original arguments for the retried task.
            kwargs (Dict): Original keyword arguments for the retried task.
            einfo (ExceptionInfo): Exception information.

        Returns:
            None: The return value of this handler is ignored.
        """

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """Error handler.

        This is run by the worker when the task fails.

        Arguments:
            exc (Exception): The exception raised by the task.
            task_id (str): Unique id of the failed task.
            args (Tuple): Original arguments for the task that failed.
            kwargs (Dict): Original keyword arguments for the task that failed.
            einfo (ExceptionInfo): Exception information.

        Returns:
            None: The return value of this handler is ignored.
        """

    def after_return(self, status, retval, task_id, args, kwargs, einfo):
        """Handler called after the task returns.

        Arguments:
            status (str): Current task state.
            retval (Any): Task return value/exception.
            task_id (str): Unique id of the task.
            args (Tuple): Original arguments for the task.
            kwargs (Dict): Original keyword arguments for the task.
            einfo (ExceptionInfo): Exception information.

        Returns:
            None: The return value of this handler is ignored.
        """

    def on_replace(self, sig):
        """Handler called when the task is replaced.

        Must return super().on_replace(sig) when overriding to ensure the task replacement
        is properly handled.

        .. versionadded:: 5.3

        Arguments:
            sig (Signature): signature to replace with.
        """
        # Finally, either apply or send the new signature!
        if self.request.is_eager:
            with allow_join_result():
                return sig.apply().get()
        _publish_from_any_context(sig)
        raise Replaced("Replaced by new task")

    async def aon_replace(self, sig):
        """Async handler called when the task is replaced.

        Override this alongside :meth:`on_replace` for an async task body, and
        return ``await super().aon_replace(sig)``.

        Arguments:
            sig (Signature): signature to replace with.
        """
        if self.request.is_eager:
            with allow_join_result():
                return (await sig.aapply()).get()
        await sig.aapply_async()
        raise Replaced("Replaced by new task")

    def add_trail(self, result):
        # The children are only kept to be stored with the result.
        stored = self.store_errors_even_if_ignored or not get_actual_ignore_result(self, self.request)
        if self.trail and stored:
            self.request.children.append(result)
        return result

    def push_request(self, *args, **kwargs):
        self.request_stack.push(Context(*args, **{**self.request.__dict__, **kwargs}))

    def pop_request(self):
        self.request_stack.pop()

    def __repr__(self):
        """``repr(task)``."""
        return _reprtask(self, R_INSTANCE)

    def _get_request(self):
        """Get current request object."""
        req = self.request_stack.top
        if req is None:
            # task was not called, but some may still expect a request
            # to be there, perhaps that should be deprecated.
            if self._default_request is None:
                self._default_request = Context()
            return self._default_request
        return req

    request = property(_get_request)

    def _get_exec_options(self):
        if self._exec_options is None:
            self._exec_options = extract_exec_options(self)
        return self._exec_options

    @property  # type: ignore[no-redef]
    def backend(self):  # noqa: F811
        backend = self._backend
        if backend is None:
            return self.app.backend
        return backend

    @backend.setter
    def backend(self, value):
        self._backend = value

    @property
    def __name__(self):
        return self.__class__.__name__


BaseTask = Task  # XXX compat alias
