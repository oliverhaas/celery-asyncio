# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Celery error types."""

import builtins
import numbers
import sys
import traceback
from types import TracebackType
from typing import TYPE_CHECKING

from click import ClickException
from kombu.exceptions import OperationalError

try:
    # OpenTelemetry finds the exception of a failed task only in an instance of this class.
    from billiard.einfo import ExceptionInfo as _BilliardExceptionInfo
except ImportError:
    _BilliardExceptionInfo = object

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = (
    "reraise",
    # Warnings
    "CeleryWarning",
    "AlwaysEagerIgnored",
    "DuplicateNodenameWarning",
    "DuplicateTaskNameWarning",
    "FixupWarning",
    "NotConfigured",
    "SecurityWarning",
    # Core errors
    "CeleryError",
    "ImproperlyConfigured",
    "SecurityError",
    # Kombu (messaging) errors.
    "OperationalError",
    # Task semi-predicates
    "TaskPredicate",
    "Ignore",
    "Replaced",
    "Reject",
    "Retry",
    # Task related errors.
    "TaskError",
    "QueueNotFound",
    "IncompleteStream",
    "NotRegistered",
    "AlreadyRegistered",
    "TimeoutError",
    "MaxRetriesExceededError",
    "TaskRevokedError",
    "InvalidTaskError",
    "ChordError",
    # Backend related errors.
    "BackendError",
    "BackendGetMetaError",
    "BackendStoreError",
    # Task execution errors.
    "SoftTimeLimitExceeded",
    "TimeLimitExceeded",
    "WorkerLostError",
    "Terminated",
    "RestartFreqExceeded",
    # Exception info utilities.
    "ExceptionInfo",
    "ExceptionWithTraceback",
    # Deprecation warnings (forcing Python to emit them).
    "CPendingDeprecationWarning",
    "CDeprecationWarning",
    # Worker shutdown semi-predicates (inherits from SystemExit).
    "WorkerShutdown",
    "WorkerTerminate",
    "CeleryCommandException",
)

from celery.utils.serialization import get_pickleable_exception

UNREGISTERED_FMT = """\
Task of kind {0} never registered, please make sure it's imported.\
"""


def reraise(tp, value, tb=None):
    """Reraise exception."""
    if value.__traceback__ is not tb:
        raise value.with_traceback(tb)
    raise value


class CeleryWarning(UserWarning):
    """Base class for all Celery warnings."""


class AlwaysEagerIgnored(CeleryWarning):
    """send_task ignores :setting:`task_always_eager` option."""


class DuplicateNodenameWarning(CeleryWarning):
    """Multiple workers are using the same nodename."""


class DuplicateTaskNameWarning(CeleryWarning):
    """Multiple callables are registered under the same task name."""


class FixupWarning(CeleryWarning):
    """Fixup related warning."""


class NotConfigured(CeleryWarning):
    """Celery hasn't been configured, as no config module has been found."""


class SecurityWarning(CeleryWarning):
    """Potential security issue found."""


class CeleryError(Exception):
    """Base class for all Celery errors."""


class TaskPredicate(CeleryError):
    """Base class for task-related semi-predicates."""


class Retry(TaskPredicate):
    """The task is to be retried later."""

    #: Optional message describing context of retry.
    message = None

    #: Exception (if any) that caused the retry to happen.
    exc = None

    #: Time of retry (ETA), either :class:`numbers.Real` or
    #: :class:`~datetime.datetime`.
    when = None

    # Set by Task.retry when it has stored the RETRY state.
    _stored = False

    def __init__(self, message=None, exc=None, when=None, is_eager=False, sig=None, **kwargs):
        from kombu.utils.encoding import safe_repr

        self.message = message
        if isinstance(exc, str):
            self.exc, self.excs = None, exc
        else:
            self.exc, self.excs = get_pickleable_exception(exc), safe_repr(exc) if exc else None
        self.when = when
        self.is_eager = is_eager
        self.sig = sig
        super().__init__(self, exc, when, **kwargs)

    def humanize(self):
        if isinstance(self.when, numbers.Number):
            return f"in {self.when}s"
        return f"at {self.when}"

    def __str__(self):
        if self.message:
            return self.message
        if self.excs:
            return f"Retry {self.humanize()}: {self.excs}"
        return f"Retry {self.humanize()}"

    def __reduce__(self):
        return self.__class__, (self.message, self.exc, self.when)


class Ignore(TaskPredicate):
    """A task can raise this to ignore doing state updates."""


class Replaced(Ignore):
    """The task was replaced by another one that keeps its id."""


class Reject(TaskPredicate):
    """A task can raise this if it wants to reject/re-queue the message."""

    def __init__(self, reason=None, requeue=False):
        self.reason = reason
        self.requeue = requeue
        super().__init__(reason, requeue)

    def __repr__(self):
        return f"reject requeue={self.requeue}: {self.reason}"


RetryTaskError = Retry  # XXX compat


class ImproperlyConfigured(CeleryError):
    """Celery is somehow improperly configured."""


class SecurityError(CeleryError):
    """Security related exception."""


class TaskError(CeleryError):
    """Task related errors."""


class QueueNotFound(KeyError, TaskError):
    """Task routed to a queue not in ``conf.queues``."""


class IncompleteStream(TaskError):
    """Found the end of a stream of data, but the data isn't complete."""


class NotRegistered(KeyError, TaskError):
    """The task is not registered."""

    def __repr__(self):
        return UNREGISTERED_FMT.format(self)


class AlreadyRegistered(TaskError):
    """The task is already registered."""

    # XXX Unused


class TimeoutError(TaskError):
    """The operation timed out."""


class MaxRetriesExceededError(TaskError):
    """The tasks max restart limit has been exceeded."""

    def __init__(self, *args, **kwargs):
        self.task_args = kwargs.pop("task_args", [])
        self.task_kwargs = kwargs.pop("task_kwargs", {})
        super().__init__(*args, **kwargs)


class TaskRevokedError(TaskError):
    """The task has been revoked, so no result available."""


class InvalidTaskError(TaskError):
    """The task has invalid data or ain't properly constructed."""


class ChordError(TaskError):
    """A task part of the chord raised an exception: the ``__cause__`` of this one."""

    def __reduce__(self):
        # Pickle leaves out __cause__.
        from celery.utils.serialization import get_pickleable_exception

        cause = self.__cause__
        if not isinstance(cause, Exception):
            return super().__reduce__()
        return type(self), self.args, {**self.__dict__, "__cause__": get_pickleable_exception(cause)}


class CPendingDeprecationWarning(PendingDeprecationWarning):
    """Warning of pending deprecation."""


class CDeprecationWarning(DeprecationWarning):
    """Warning of deprecation."""


class WorkerTerminate(SystemExit):
    """Signals that the worker should terminate immediately."""


SystemTerminate = WorkerTerminate  # XXX compat


class WorkerShutdown(SystemExit):
    """Signals that the worker should perform a warm shutdown."""


# Task execution exceptions
class SoftTimeLimitExceeded(Exception):
    """The soft time limit has been exceeded."""

    def __str__(self):
        return f"SoftTimeLimitExceeded{self.args}"


class TimeLimitExceeded(Exception):
    """The time limit has been exceeded."""

    def __str__(self):
        return f"TimeLimitExceeded{self.args}"


class WorkerLostError(Exception):
    """The worker processing the task has been lost."""


class Terminated(Exception):
    """The process was terminated."""


class RestartFreqExceeded(Exception):
    """Too many restarts within a time window."""


class BackendError(Exception):
    """An issue writing or reading to/from the backend."""


class BackendGetMetaError(BackendError):
    """An issue reading from the backend."""

    def __init__(self, *args, **kwargs):
        self.task_id = kwargs.pop("task_id", "")
        super().__init__(*args, **kwargs)

    def __repr__(self):
        return super().__repr__() + " task_id:" + self.task_id


class BackendStoreError(BackendError):
    """An issue writing to the backend."""

    def __init__(self, *args, **kwargs):
        self.state = kwargs.pop("state", "")
        self.task_id = kwargs.pop("task_id", "")
        super().__init__(*args, **kwargs)

    def __repr__(self):
        return super().__repr__() + " state:" + self.state + " task_id:" + self.task_id


class CeleryCommandException(ClickException):
    """A general command exception which stores an exit code."""

    def __init__(self, message, exit_code):
        super().__init__(message=message)
        self.exit_code = exit_code


# =============================================================================
# Exception Info - for storing traceback information
# =============================================================================


class ExceptionInfo(_BilliardExceptionInfo):
    """Exception wrapping an exception and its traceback.

    This stores exception information for later reporting.
    """

    exception: BaseException | None
    type: builtins.type[BaseException] | None
    tb: TracebackType | None
    internal: bool

    def __init__(
        self,
        exc_info: tuple[builtins.type[BaseException], BaseException, TracebackType | None] | None = None,
        internal: bool = False,
    ):
        self.internal = internal
        if exc_info is None:
            exc_info = sys.exc_info()  # type: ignore[assignment]
        self.type, self.exception, self.tb = exc_info  # type: ignore[misc]
        self.traceback = "".join(traceback.format_exception(*exc_info)) if exc_info[0] else ""  # type: ignore[index,misc]

    @property
    def exc_info(self) -> tuple[builtins.type[BaseException] | None, BaseException | None, TracebackType | None]:
        return self.type, self.exception, self.tb

    def __str__(self) -> str:
        return self.traceback

    def __repr__(self) -> str:
        return f"<{type(self).__name__}: {self.exception!r}>"


class ExceptionWithTraceback:
    """Exception wrapper that includes stringified traceback.

    Used for serialization to result backends.
    """

    exc: BaseException
    tb: str

    def __init__(self, exc: BaseException, tb: str | None = None):
        self.exc = exc
        self.tb = tb or ""

    def __reduce__(self) -> tuple[Callable, tuple[BaseException, str]]:
        return self.__class__, (self.exc, self.tb)
