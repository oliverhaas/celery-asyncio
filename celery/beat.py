# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""The periodic task scheduler."""

import asyncio
import contextlib
import copy
import dbm
import errno
import heapq
import os
import shelve
import sys
import time
import traceback
from calendar import timegm
from collections import namedtuple
from concurrent.futures import CancelledError
from functools import total_ordering
from operator import attrgetter
from pickle import UnpicklingError
from threading import Event, Thread

from kombu import pidbox
from kombu.exceptions import OperationalError
from kombu.utils.encoding import safe_str
from kombu.utils.functional import maybe_evaluate, reprcall
from kombu.utils.objects import cached_property

from . import __version__, platforms, signals
from .app.base import PublishPending, publish_timeout
from .exceptions import reraise
from .schedules import crontab, maybe_schedule
from .utils.collections import AttributeDict
from .utils.eventloop import default_loop_runner
from .utils.functional import is_numeric_value
from .utils.imports import load_extension_class_names, symbol_by_name
from .utils.log import get_logger
from .utils.nodenames import default_nodename, host_format
from .utils.time import humanize_seconds, maybe_make_aware

__all__ = (
    "SchedulingError",
    "ScheduleEntry",
    "Scheduler",
    "PersistentScheduler",
    "Service",
    "BeatPidbox",
    "EmbeddedService",
)

event_t = namedtuple("event_t", ("time", "priority", "entry"))

logger = get_logger(__name__)
debug, info, error, warning = (logger.debug, logger.info, logger.error, logger.warning)

DEFAULT_MAX_INTERVAL = 300  # 5 minutes

# Seconds. After a smaller step back the schedule just waits for the clock, or a
# crontab would run twice in the same minute.
CLOCK_SET_BACK = 60

# Seconds until a run is tried again that the broker did not take.
UNSENT_RETRY = 10

# Seconds that a worker waits for its beat at shutdown, which may be in the middle of a publish.
EMBEDDED_STOP_TIMEOUT = 5.0


class SchedulingError(Exception):
    """An error occurred while scheduling a task."""


class BeatLazyFunc:
    """A lazy function declared in 'beat_schedule' and called before sending to worker.

    Example:

        beat_schedule = {
            'test-every-5-minutes': {
                'task': 'test',
                'schedule': 300,
                'kwargs': {
                    "current": BeatCallBack(datetime.datetime.now)
                }
            }
        }

    """

    def __init__(self, func, *args, **kwargs):
        self._func = func
        self._func_params = {"args": args, "kwargs": kwargs}

    def __call__(self):
        return self.delay()

    def delay(self):
        return self._func(*self._func_params["args"], **self._func_params["kwargs"])

    def __eq__(self, other):
        # An entry that is read from the schedule file again has not changed.
        return isinstance(other, BeatLazyFunc) and vars(self) == vars(other)


_editable_fields = attrgetter("task", "args", "kwargs", "options", "schedule")


@total_ordering
class ScheduleEntry:
    """An entry in the scheduler.

    Arguments:
        name (str): see :attr:`name`.
        schedule (~celery.schedules.schedule): see :attr:`schedule`.
        args (Tuple): see :attr:`args`.
        kwargs (Dict): see :attr:`kwargs`.
        options (Dict): see :attr:`options`.
        last_run_at (~datetime.datetime): see :attr:`last_run_at`.
        total_run_count (int): see :attr:`total_run_count`.
        relative (bool): Is the time relative to when the server starts?
    """

    #: The task name
    name = None

    #: The schedule (:class:`~celery.schedules.schedule`)
    schedule = None

    #: Positional arguments to apply.
    args = None

    #: Keyword arguments to apply.
    kwargs = None

    #: Task execution options.
    options = None

    #: The time and date of when this task was last scheduled.
    last_run_at = None

    #: Total number of times this task has been scheduled.
    total_run_count = 0

    def __init__(
        self,
        name=None,
        task=None,
        last_run_at=None,
        total_run_count=None,
        schedule=None,
        args=(),
        kwargs=None,
        options=None,
        relative=False,
        app=None,
    ):
        self.app = app
        self.name = name
        self.task = task
        self.args = args
        self.kwargs = kwargs or {}
        self.options = options or {}
        self.schedule = maybe_schedule(schedule, relative, app=self.app)
        self.last_run_at = last_run_at or self.default_now()
        self.total_run_count = total_run_count or 0

    def default_now(self):
        return self.schedule.now() if self.schedule else self.app.now()

    _default_now = default_now  # compat

    def _next_instance(self, last_run_at=None):
        """Return new instance, with date and count fields updated."""
        return self.__class__(
            **dict(
                self,
                last_run_at=last_run_at or self.default_now(),
                total_run_count=self.total_run_count + 1,
            )
        )

    __next__ = next = _next_instance

    def __reduce__(self):
        return self.__class__, (
            self.name,
            self.task,
            self.last_run_at,
            self.total_run_count,
            self.schedule,
            self.args,
            self.kwargs,
            self.options,
        )

    def update(self, other):
        """Update values from another entry.

        Will only update "editable" fields:
            ``task``, ``schedule``, ``args``, ``kwargs``, ``options``.
        """
        self.__dict__.update(
            {
                "task": other.task,
                "schedule": other.schedule,
                "args": other.args,
                "kwargs": other.kwargs,
                "options": other.options,
            }
        )

    def is_due(self):
        """See :meth:`~celery.schedules.schedule.is_due`."""
        return self.schedule.is_due(self.last_run_at)

    def __iter__(self):
        return iter(vars(self).items())

    def __repr__(self):
        call = reprcall(self.task, self.args or (), self.kwargs or {})
        return f"<{type(self).__name__}: {self.name} {call} {self.schedule}>"

    def __lt__(self, other):
        if isinstance(other, ScheduleEntry):
            # How the object is ordered doesn't really matter, as
            # in the scheduler heap, the order is decided by the
            # preceding members of the tuple ``(time, priority, entry)``.
            #
            # If all that's left to order on is the entry then it can
            # just as well be random.
            return id(self) < id(other)
        return NotImplemented

    def editable_fields_equal(self, other):
        # A tuple does not compare fields that both entries share, as they do after a run.
        return _editable_fields(self) == _editable_fields(other)

    def __eq__(self, other):
        """Test schedule entries equality.

        Will only compare "editable" fields:
        ``task``, ``schedule``, ``args``, ``kwargs``, ``options``.
        """
        return self.editable_fields_equal(other)


def _evaluate_entry_args(entry_args):
    if not entry_args:
        return []
    return [v() if isinstance(v, BeatLazyFunc) else v for v in entry_args]


def _evaluate_entry_kwargs(entry_kwargs):
    if not entry_kwargs:
        return {}
    return {k: v() if isinstance(v, BeatLazyFunc) else v for k, v in entry_kwargs.items()}


class Scheduler:
    """Scheduler for periodic tasks.

    The :program:`celery beat` program may instantiate this class
    multiple times for introspection purposes, but then with the
    ``lazy`` argument set.  It's important for subclasses to
    be idempotent when this argument is set.

    Arguments:
        schedule (~celery.schedules.schedule): see :attr:`schedule`.
        max_interval (int): see :attr:`max_interval`.
        lazy (bool): Don't set up the schedule.
    """

    Entry = ScheduleEntry

    #: The schedule dict/shelve (property backed by get_schedule/set_schedule).

    #: Maximum time to sleep between re-checking the schedule.
    max_interval = DEFAULT_MAX_INTERVAL

    #: How often to sync the schedule (3 minutes by default)
    sync_every = 3 * 60

    #: How many tasks can be called before a sync is forced.
    sync_every_tasks = None

    #: Seconds that one publish may take before the run is put off.
    publish_timeout = 30.0

    #: When :meth:`tick` began to send an entry, which it marks as run afterwards.
    _sending = None
    #: True if the broker did not take the message that was sent last.
    _unsent = False

    _last_sync = None
    _tasks_since_sync = 0
    _last_tick = 0.0

    logger = logger  # compat

    def __init__(
        self, app, schedule=None, max_interval=None, Producer=None, lazy=False, sync_every_tasks=None, **kwargs
    ):
        self.app = app
        self.data = maybe_evaluate({} if schedule is None else schedule)
        self.max_interval = max_interval or app.conf.beat_max_loop_interval or self.max_interval
        # Kept for subclasses that publish for themselves. The scheduler no
        # longer uses it: see the note on `apply_entry`.
        self.Producer = Producer or app.amqp.Producer
        self._heap = None
        #: Entries whose publish has no answer yet: ``{name: (entry, sent_at, PublishPending)}``.
        self._pending = {}
        self.old_schedulers = None
        self.sync_every_tasks = app.conf.beat_sync_every if sync_every_tasks is None else sync_every_tasks
        if not lazy:
            self.setup_schedule()

    def install_default_entries(self, data):
        entries = {}
        backend = self.app.backend
        if (self.app.conf.result_expires or backend.always_needs_cleanup) and not backend.supports_autoexpire:
            if "celery.backend_cleanup" not in data:
                entries["celery.backend_cleanup"] = {
                    "task": "celery.backend_cleanup",
                    "schedule": crontab("0", "4", "*"),
                    "options": {"expires": 12 * 3600},
                }
        self.update_from_dict(entries)

    def apply_entry(self, entry, producer=None):
        # `producer` is accepted for signature compatibility and passed along,
        # but `tick()` never supplies one, see :attr:`producer`.
        info("Scheduler: Sending due task %s (%s)", entry.name, entry.task)
        try:
            result = self.apply_async(entry, producer=producer, advance=False)
        except Exception as exc:
            if self._sending and self._unsent:
                error("beat: %s (it stays due, trying again within %s seconds)", exc, UNSENT_RETRY)
            else:
                error("Message Error: %s\n%s", exc, traceback.format_stack(), exc_info=True)
        else:
            if result and hasattr(result, "id"):
                debug("%s sent. id->%s", entry.task, result.id)
            else:
                debug("%s sent.", entry.task)

    def adjust(self, n, drift=-0.010):
        if n and n > 0:
            return n + drift
        return n

    def is_due(self, entry):
        return entry.is_due()

    def _is_due_failed(self, entry):
        # One entry whose next run cannot be worked out must not stop beat and
        # every other entry with it, so log it and try again later.
        error(
            "beat: Cannot calculate the next run of %r, trying again in %s.",
            entry.name,
            humanize_seconds(self.max_interval),
            exc_info=True,
        )
        return False, self.max_interval

    def _when(self, entry, next_time_to_run, mktime=timegm):
        """Return a utc timestamp, make sure heapq in correct order."""
        adjust = self.adjust

        as_now = maybe_make_aware(entry.default_now())

        return mktime(as_now.utctimetuple()) + as_now.microsecond / 1e6 + (adjust(next_time_to_run) or 0)

    def _forget_future_runs(self):
        """Let entries count from now on that ran before the clock was set back."""
        for entry in self.schedule.values():
            if entry.last_run_at is None:
                continue
            now = entry.default_now()
            ahead = maybe_make_aware(entry.last_run_at).timestamp() - maybe_make_aware(now).timestamp()
            if ahead > CLOCK_SET_BACK:
                entry.last_run_at = now

    def populate_heap(self, event_t=event_t, heapify=heapq.heapify):
        """Populate the heap with the data contained in the schedule."""
        priority = 5
        self._heap = []
        for entry in self.schedule.values():
            try:
                is_due, next_call_delay = entry.is_due()
            except Exception:
                is_due, next_call_delay = self._is_due_failed(entry)
            self._heap.append(event_t(self._when(entry, 0 if is_due else next_call_delay) or 0, priority, entry))
        heapify(self._heap)

    def tick(self, event_t=event_t, min=min, heappop=heapq.heappop, heappush=heapq.heappush):
        """Run a tick - one iteration of the scheduler.

        Executes one due task per call.

        Returns:
            float: preferred delay in seconds for next call.
        """
        adjust = self.adjust
        max_interval = self.max_interval

        def _delay_until(event):
            # The heap holds absolute timestamps and the entry keeps its own clock,
            # which `is_due()` can move. Re-read it, don't reuse `now`.
            return min(event[0] - self._when(event[2], 0), max_interval)

        clock = time.time()
        if clock < self._last_tick - CLOCK_SET_BACK:
            # The heap and the entries hold times of the clock before it was set back.
            self._forget_future_runs()
            self._heap = None
        self._last_tick = clock

        if self._heap is None or not self.schedules_equal(self.old_schedulers, self.schedule):
            self.old_schedulers = copy.copy(self.schedule)
            self._drop_pending()
            self.populate_heap()

        H = self._heap

        if not H:
            return max_interval

        event = H[0]
        entry = event[2]
        now = self._when(entry, 0)
        if event[0] > now:
            # The heap already says this one is not ready, so there is nothing
            # to ask its schedule about.
            return min(event[0] - now, max_interval)

        try:
            is_due, next_time_to_run = self.is_due(entry)
        except Exception:
            is_due, next_time_to_run = self._is_due_failed(entry)
        if is_due:
            verify = heappop(H)
            if verify is event:
                next_entry, next_time_to_run = self._send_due(entry, next_time_to_run)
                heappush(H, event_t(self._when(next_entry, next_time_to_run), event[1], next_entry))
                return 0
            else:
                heappush(H, verify)
                return _delay_until(verify)

        # The heap said ready, the entry says not yet. Move it to the time it
        # asked for, or it stays on top and everything behind it starves
        # (upstream f52429cfd, celery#7649).
        reschedule_delay = next_time_to_run if is_numeric_value(next_time_to_run) else max_interval
        verify = heappop(H)
        if verify is not event:
            # `is_due()` runs arbitrary code and a database-backed scheduler may
            # have added an entry while it did. Put back what was popped.
            heappush(H, verify)
            return _delay_until(verify)
        heappush(H, event_t(self._when(entry, reschedule_delay), event[1], entry))
        # Something else is on top now, so go round again without sleeping.
        return 0 if H and H[0][2] is not entry else min(adjust(reschedule_delay), max_interval)

    def _send_due(self, entry, next_time_to_run):
        """Send `entry` and return what goes on the heap: the entry of the next run and its delay.

        It is marked as run only now, so that a run which an outage or a SIGTERM prevents stays
        due in the stored schedule too. A crash right after the publish sends it a second time.
        """
        put_off = min(next_time_to_run, UNSENT_RETRY) if is_numeric_value(next_time_to_run) else UNSENT_RETRY
        _, due_at, pending = self._pending.get(entry.name, (None, None, None))
        if pending is not None and not pending.publish.done():
            return entry, put_off
        self._pending.pop(entry.name, None)
        if pending is not None and not pending.publish.cancelled() and pending.publish.exception() is None:
            pending.published()
            info("Scheduler: The broker has taken due task %s (%s)", entry.name, entry.task)
            # Its next run can be due already.
            next_time_to_run = 0
        else:
            self._unsent, self._sending = False, entry.default_now()
            due_at = self._sending
            try:
                self.apply_entry(entry)
            except Exception:
                # Or it would stop beat again at the next start.
                self.reserve(entry)
                raise
            finally:
                self._sending = None
            if self._unsent:
                return entry, put_off
        next_entry = self.reserve(entry)
        ran_at = next_entry.last_run_at
        if ran_at is not None and maybe_make_aware(ran_at) > maybe_make_aware(due_at):
            # A time of the schedule that passed during the publish is still to run.
            next_entry.last_run_at = due_at
        if self.should_sync():
            self._do_sync()
        return next_entry, next_time_to_run

    def _drop_pending(self):
        """Give up the publishes of entries that were changed or removed."""
        for name, (entry, _, pending) in list(self._pending.items()):
            if not self._is_scheduled(entry):
                # Its retry would send it again when the connection is lost.
                pending.publish.cancel()
                del self._pending[name]

    def _is_scheduled(self, entry):
        # Not by identity: a schedule file makes new entries after each sync.
        stored = self.schedule.get(entry.name)
        return stored is not None and stored == entry

    def schedules_equal(self, old_schedules, new_schedules):
        if old_schedules is new_schedules is None:
            return True
        if old_schedules is None or new_schedules is None:
            return False
        if set(old_schedules.keys()) != set(new_schedules.keys()):
            return False
        for name, old_entry in old_schedules.items():
            new_entry = new_schedules.get(name)
            if not new_entry:
                return False
            if new_entry is not old_entry and new_entry != old_entry:
                return False
        return True

    def should_sync(self):
        return (not self._last_sync or (time.monotonic() - self._last_sync) > self.sync_every) or (
            self.sync_every_tasks and self._tasks_since_sync >= self.sync_every_tasks
        )

    def reserve(self, entry):
        new_entry = next(entry)
        # Another thread may have changed or removed it during the publish.
        if self._is_scheduled(entry):
            self.schedule[entry.name] = new_entry
        return new_entry

    def apply_async(self, entry, producer=None, advance=True, **kwargs):
        # Update time-stamps and run counts before we actually execute,
        # so we have that done if an exception is raised (doesn't schedule
        # forever.)
        entry = self.reserve(entry) if advance else entry
        task = self.app.tasks.get(entry.task)
        publishing = False

        try:
            entry_args = _evaluate_entry_args(entry.args)
            entry_kwargs = _evaluate_entry_kwargs(entry.kwargs)

            # Marks the message as scheduled rather than sent by hand, which a
            # consumer has no other way to tell (upstream fe9457327). A fresh
            # headers dict rather than upstream's `setdefault(...)[k] = v`: the
            # copy above is shallow, so mutating in place would reach through
            # into the dict the schedule entry is holding.
            options = entry.options.copy()
            options["headers"] = {**(entry.options.get("headers") or {}), "celery_beat_task": True}

            publishing = True
            with publish_timeout.set(self.publish_timeout):
                if task:
                    return task.apply_async(entry_args, entry_kwargs, producer=producer, **options)
                else:
                    return self.send_task(entry.task, entry_args, entry_kwargs, producer=producer, **options)
        except Exception as exc:
            if publishing and self._is_connection_error(exc):
                self._unsent = True
                if self._sending and isinstance(exc, PublishPending):
                    self._pending[entry.name] = entry, self._sending, exc
            reraise(
                SchedulingError,
                SchedulingError(f"Couldn't apply scheduled task {entry.name}: {str(exc) or repr(exc)}"),
                sys.exc_info()[2],
            )
        finally:
            self._tasks_since_sync += 1
            # tick() has yet to mark the entry as run, and syncs after that.
            if not self._sending and self.should_sync():
                self._do_sync()

    def _is_connection_error(self, exc):
        if self.app.conf.task_always_eager:
            return False  # The error of a task that ran right here.
        if isinstance(exc, OperationalError):
            exc = exc.__cause__
        if "command not allowed when used memory" in str(exc):
            return True  # A Redis without free memory, which refuses the message as a full queue does.
        # aiormq cancels a publish that waits for an answer when it gives up the connection.
        lost = (*self.app.async_connection.connection_errors, ConnectionError, TimeoutError, CancelledError)
        return isinstance(exc, lost)

    @cached_property
    def connection(self):
        """A connection to the broker for schedulers that publish for themselves, not opened yet."""
        return self.app.connection_for_write()

    @cached_property
    def producer(self):
        """Always None, with which a publish finds its connection by itself.

        A scheduler with a :meth:`tick` of its own passes this to :meth:`apply_async`. As in Celery
        the first read waits for the broker, so that nothing counts as run before it is there.
        """

        def on_error(exc, interval):
            error("beat: Connection error: %s. Trying again in %s seconds...", exc, interval)

        if not self.app.conf.task_always_eager:
            default_loop_runner().run(
                self.app.async_connection.ensure_connection(on_error, self.app.conf.broker_connection_max_retries)
            )

    def send_task(self, *args, **kwargs):
        return self.app.send_task(*args, **kwargs)

    def setup_schedule(self):
        self.install_default_entries(self.data)
        self.merge_inplace(self.app.conf.beat_schedule)

    def _do_sync(self):
        try:
            debug("beat: Synchronizing schedule...")
            self.sync()
        finally:
            self._last_sync = time.monotonic()
            self._tasks_since_sync = 0

    def sync(self):
        pass

    def close(self):
        self.sync()

    def add(self, **kwargs):
        entry = self.Entry(app=self.app, **kwargs)
        self.schedule[entry.name] = entry
        return entry

    def _maybe_entry(self, name, entry):
        if isinstance(entry, self.Entry):
            entry.app = self.app
            return entry
        return self.Entry(**dict(entry, name=name, app=self.app))

    def update_from_dict(self, dict_):
        self.schedule.update({name: self._maybe_entry(name, entry) for name, entry in dict_.items()})

    def merge_inplace(self, b):
        schedule = self.schedule
        A, B = set(schedule), set(b)

        # Remove items from disk not in the schedule anymore.
        for key in A - B:
            schedule.pop(key, None)

        # Update and add new items in the schedule
        for key in B:
            entry = self.Entry(**dict(b[key], name=key, app=self.app))
            if schedule.get(key):
                schedule[key].update(entry)
            else:
                schedule[key] = entry

    def get_schedule(self):
        return self.data

    def set_schedule(self, schedule):
        self.data = schedule

    schedule = property(get_schedule, set_schedule)

    @property
    def info(self):
        return ""


class PersistentScheduler(Scheduler):
    """Scheduler backed by :mod:`shelve` database."""

    persistence = shelve
    known_suffixes = ("", ".db", ".dat", ".bak", ".dir")

    _store = None

    def __init__(self, *args, **kwargs):
        self.schedule_filename = kwargs.get("schedule_filename")
        super().__init__(*args, **kwargs)

    def _remove_db(self):
        for suffix in self.known_suffixes:
            with platforms.ignore_errno(errno.ENOENT):
                os.remove(self.schedule_filename + suffix)

    def _open_schedule(self):
        return self.persistence.open(self.schedule_filename, writeback=True)

    def _destroy_open_corrupted_schedule(self, exc):
        error("Removing corrupted schedule file %r: %r", self.schedule_filename, exc, exc_info=True)
        self._remove_db()
        return self._open_schedule()

    def setup_schedule(self):
        try:
            self._store = self._open_schedule()
            # In some cases there may be different errors from a storage
            # backend for corrupted files.  Example - DBPageNotFoundError
            # exception from bsddb.  In such case the file will be
            # successfully opened but the error will be raised on first key
            # retrieving.
            self._store.keys()
        except Exception as exc:
            self._store = self._destroy_open_corrupted_schedule(exc)

        self._create_schedule()

        tz = self.app.conf.timezone
        stored_tz = self._store.get("tz")
        if stored_tz is not None and stored_tz != tz:
            warning("Reset: Timezone changed from %r to %r", stored_tz, tz)
            self._store.clear()  # Timezone changed, reset db!
        utc = self.app.conf.enable_utc
        stored_utc = self._store.get("utc_enabled")
        if stored_utc is not None and stored_utc != utc:
            choices = {True: "enabled", False: "disabled"}
            warning("Reset: UTC changed from %s to %s", choices[stored_utc], choices[utc])
            self._store.clear()  # UTC setting changed, reset db!
        entries = self._store.setdefault("entries", {})
        self.merge_inplace(self.app.conf.beat_schedule)
        self.install_default_entries(self.schedule)
        self._store.update(
            {
                "__version__": __version__,
                "tz": tz,
                "utc_enabled": utc,
            }
        )
        self.sync()
        debug("Current schedule:\n" + "\n".join(repr(entry) for entry in entries.values()))

    def _create_schedule(self):
        for _ in (1, 2):
            try:
                self._store["entries"]
            except Exception as exc:
                # A new schedule db, or stored entries that no longer load, such as a
                # schedule whose class was renamed or a crontab for a date that never occurs.
                if not isinstance(exc, KeyError):
                    warning("DB Reset: Cannot load the stored entries, recreating them from beat_schedule: %r", exc)
                try:
                    self._store["entries"] = {}
                except (KeyError, UnicodeDecodeError, TypeError, UnpicklingError) + dbm.error as exc:
                    self._store = self._destroy_open_corrupted_schedule(exc)
                    continue
            else:
                if "__version__" not in self._store:
                    warning("DB Reset: Account for new __version__ field")
                    self._store.clear()  # remove schedule at 2.2.2 upgrade.
                elif "tz" not in self._store:
                    warning("DB Reset: Account for new tz field")
                    self._store.clear()  # remove schedule at 3.0.8 upgrade
                elif "utc_enabled" not in self._store:
                    warning("DB Reset: Account for new utc_enabled field")
                    self._store.clear()  # remove schedule at 3.0.9 upgrade
            break

    def get_schedule(self):
        return self._store["entries"]

    def set_schedule(self, schedule):
        self._store["entries"] = schedule

    schedule = property(get_schedule, set_schedule)

    def sync(self):
        if self._store is not None:
            self._store.sync()

    def close(self):
        try:
            self.sync()
        finally:
            if self._store is not None:
                self._store.close()

    @property
    def info(self):
        return f"    . db -> {self.schedule_filename}"


#: The name half of the node name beat answers remote control commands on.
NODENAME_DEFAULT = "celerybeat"


def beat_nodename(hostname=None):
    """Return the node name beat answers remote control commands on.

    It is resolved as a worker's ``-n`` is, with ``celerybeat`` as the default name.
    """
    return host_format(default_nodename(hostname, NODENAME_DEFAULT))


class _BeatNode(pidbox.Node):
    """Pidbox node that does not answer while the scheduler is stalled.

    The check is here because only messages addressed to this node reach
    :meth:`dispatch`, so a broadcast meant for the workers logs nothing.
    """

    #: The :class:`BeatPidbox` that built this node.
    beat_pidbox = None

    async def dispatch(self, method, arguments=None, reply_to=None, ticket=None, **kwargs):
        owner = self.beat_pidbox
        if owner is not None and owner.is_stale():
            warning(
                "beat pidbox: not answering %s, the scheduler has not ticked for %.1fs (over the %ss limit).",
                method,
                owner.tick_age(),
                owner.max_tick_age,
            )
            return None
        return await super().dispatch(method, arguments, reply_to, ticket, **kwargs)


class BeatPidbox:
    """Remote control node for beat.

    Binds a ``celerybeat@hostname`` node to the workers' ``celery.pidbox``
    fanout exchange, so ``celery inspect ping`` reaches beat too. Only
    ``ping`` is answered. Other commands get no reply, which keeps the output
    of worker commands like ``inspect active`` free of beat.

    The node runs its own event loop in a daemon thread, on a connection of
    its own, and stops answering once the scheduler has not ticked for
    :attr:`max_tick_age` seconds: ``celery inspect`` exits non-zero only when
    no node replies.
    """

    #: Seconds to wait before reconnecting after a connection that was up drops.
    retry_interval = 5.0

    #: Seconds :meth:`stop` waits for the thread to end.
    join_timeout = 3.0

    #: The lowest :attr:`max_tick_age` derived from the loop interval, so a
    #: scheduler with a short interval isn't counted as stalled after one slow pass.
    min_tick_age = 60.0

    def __init__(self, service):
        self.service = service
        self.app = service.app
        self.hostname = beat_nodename(service.hostname)
        self.node = _BeatNode(
            safe_str(self.hostname),
            state=AttributeDict(app=self.app, service=service),
            handlers={"ping": lambda state, **kwargs: {"ok": "pong"}},
            mailbox=self.app.control.mailbox,
        )
        self.node.beat_pidbox = self
        self.thread = None
        #: As in the worker, broker_connection_retry_on_startup governs the
        #: first attempt and broker_connection_retry the later ones.
        self.first_connection_attempt = True
        self._shutdown = Event()
        self._loop = None
        self._task = None

    @property
    def max_tick_age(self):
        """Seconds the scheduler may go without a tick before beat stops answering.

        Defaults to twice the scheduler's loop interval, at least
        :attr:`min_tick_age`. ``0`` turns the check off.
        """
        configured = self.app.conf.beat_remote_control_max_tick_age
        if configured is not None:
            return configured
        interval = self.service.effective_max_interval or self.service.max_interval or DEFAULT_MAX_INTERVAL
        return max(interval * 2, self.min_tick_age)

    def tick_age(self):
        last_tick = self.service._last_tick
        if last_tick is None:
            return None
        return time.monotonic() - last_tick

    def is_stale(self):
        max_tick_age = self.max_tick_age
        if not max_tick_age:
            return False
        tick_age = self.tick_age()
        return tick_age is not None and tick_age > max_tick_age

    async def on_message(self, body, message):
        try:
            if not isinstance(body, dict) or body.get("method") not in self.node.handlers:
                return
            await self.node.handle_message(body, message)
        except Exception as exc:
            error("beat pidbox command error: %r", exc, exc_info=True)

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.first_connection_attempt = True
        self._shutdown.clear()
        self.thread = Thread(target=asyncio.run, args=(self._run(),), name="BeatPidbox", daemon=True)
        self.thread.start()

    def stop(self):
        self._shutdown.set()
        loop, task = self._loop, self._task
        if loop is not None and task is not None:
            with contextlib.suppress(RuntimeError):  # The loop has closed.
                loop.call_soon_threadsafe(task.cancel)
        if self.thread is not None:
            self.thread.join(timeout=self.join_timeout)
            if self.thread.is_alive():
                warning(
                    "beat pidbox: the consumer thread did not stop within %s seconds. "
                    "It is a daemon thread and does not hold up the exit.",
                    self.join_timeout,
                )
            else:
                self.thread = None

    def _error_handler(self, exc, interval):
        error("beat pidbox: Connection error: %s. Trying again in %s seconds...", exc, interval)

    def _connection_retry_setting(self):
        conf = self.app.conf
        if self.first_connection_attempt and conf.broker_connection_retry_on_startup is not None:
            return "broker_connection_retry_on_startup"
        return "broker_connection_retry"

    async def _connect(self):
        # A connection of its own, on this thread's loop.
        conf = self.app.conf
        retry_setting = self._connection_retry_setting()
        self.first_connection_attempt = False
        connection = self.app.connection_for_read()
        try:
            await connection.ensure_connection(
                self._error_handler, conf.broker_connection_max_retries if conf[retry_setting] else 0
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await connection.release()
            raise
        return connection

    async def _consume_from(self, connection):
        info("beat pidbox: Connected to %s.", connection.as_uri())
        # drain_events() only drains the default channel.
        self.node.channel = await connection.default_channel()
        consumer = await self.node.listen(callback=self.on_message)
        try:
            while not self._shutdown.is_set():
                with contextlib.suppress(TimeoutError):
                    await connection.drain_events(timeout=1.0)
        finally:
            with contextlib.suppress(Exception):
                await consumer.cancel()

    async def _run(self):
        self._loop, self._task = asyncio.get_running_loop(), asyncio.current_task()
        shutdown = self._shutdown
        try:
            while not shutdown.is_set():
                try:
                    connection = await self._connect()
                except Exception as exc:
                    # ensure_connection() applied the retry settings, so a
                    # second round would make broker_connection_max_retries meaningless.
                    error(
                        "beat pidbox: could not connect to the broker, so beat answers no remote control "
                        "commands until it restarts. See broker_connection_retry, "
                        "broker_connection_retry_on_startup and broker_connection_max_retries: %r",
                        exc,
                        exc_info=True,
                    )
                    break
                try:
                    await self._consume_from(connection)
                except Exception as exc:
                    if shutdown.is_set():
                        break
                    error("beat pidbox connection error: %r", exc, exc_info=True)
                    if not self.app.conf.broker_connection_retry:
                        break
                    await asyncio.sleep(self.retry_interval)
                finally:
                    with contextlib.suppress(Exception):
                        await connection.release()
        except asyncio.CancelledError:
            pass
        finally:
            if not shutdown.is_set():
                warning("beat pidbox: Consumer stopped, beat no longer answers remote control commands.")


class Service:
    """Celery periodic task service."""

    scheduler_cls = PersistentScheduler

    def __init__(
        self, app, max_interval=None, schedule_filename=None, scheduler_cls=None, remote_control=None, hostname=None
    ):
        self.app = app
        self.max_interval = max_interval or app.conf.beat_max_loop_interval
        self.scheduler_cls = scheduler_cls or self.scheduler_cls
        self.schedule_filename = schedule_filename or app.conf.beat_schedule_filename
        self.remote_control = app.conf.beat_enable_remote_control if remote_control is None else remote_control
        self.hostname = hostname

        #: The scheduler's loop interval, kept so the pidbox thread never builds the scheduler.
        self.effective_max_interval = None
        self._pidbox = None
        #: Monotonic time of the last scheduler pass, read by the pidbox thread.
        self._last_tick = None
        self._is_shutdown = Event()
        self._is_stopped = Event()

    def __reduce__(self):
        return self.__class__, (
            self.app,
            self.max_interval,
            self.schedule_filename,
            self.scheduler_cls,
            self.remote_control,
            self.hostname,
        )

    def start(self, embedded_process=False):
        info("beat: Starting...")
        try:
            scheduler = self.scheduler
            debug("beat: Ticking with max interval->%s", humanize_seconds(scheduler.max_interval))

            signals.beat_init.send(sender=self)
            if embedded_process:
                signals.beat_embedded_init.send(sender=self)

            self.effective_max_interval = scheduler.max_interval
            if self.remote_control:
                self._pidbox = BeatPidbox(self)
                self._pidbox.start()
            # A beat that hangs before its first tick goes stale too.
            self._last_tick = time.monotonic()

            while not self._is_shutdown.is_set():
                interval = scheduler.tick()
                self._last_tick = time.monotonic()
                if interval and interval > 0.0:
                    debug("beat: Waking up %s.", humanize_seconds(interval, prefix="in "))
                    time.sleep(interval)
                    if scheduler.should_sync():
                        scheduler._do_sync()
        except KeyboardInterrupt, SystemExit:
            pass
        finally:
            self._is_shutdown.set()
            try:
                # The schedule first: a supervisor can follow SIGTERM with SIGKILL.
                self.sync()
            finally:
                if self._pidbox is not None:
                    self._pidbox.stop()
                self._is_stopped.set()

    def sync(self):
        # scheduler is a cached_property, and start() may have failed while
        # building it.  Closing must not build a second one.
        scheduler = self.__dict__.get("scheduler")
        if scheduler is not None:
            scheduler.close()
        self._is_stopped.set()

    def stop(self, wait=False, timeout=None):
        info("beat: Shutting down...")
        self._is_shutdown.set()
        if wait and not self._is_stopped.wait(timeout):  # block until shutdown done.
            warning("beat: Did not stop within %s seconds, going on without it.", timeout)

    def get_scheduler(self, lazy=False, extension_namespace="celery.beat_schedulers"):
        filename = self.schedule_filename
        aliases = dict(load_extension_class_names(extension_namespace))
        return symbol_by_name(self.scheduler_cls, aliases=aliases)(
            app=self.app,
            schedule_filename=filename,
            max_interval=self.max_interval,
            lazy=lazy,
        )

    @cached_property
    def scheduler(self):
        return self.get_scheduler()


class _Threaded(Thread):
    """Embedded task scheduler using threading."""

    def __init__(self, app, **kwargs):
        super().__init__()
        self.app = app
        self.service = Service(app, **kwargs)
        self.daemon = True
        self.name = "Beat"

    def run(self):
        self.app.set_current()
        try:
            self.service.start(embedded_process=True)
        except Exception as exc:
            error("beat: Embedded scheduler raised %s: %r", exc.__class__, exc, exc_info=True)
            raise

    def stop(self):
        self.service.stop(wait=True, timeout=EMBEDDED_STOP_TIMEOUT)


def EmbeddedService(app, **kwargs):
    """Return embedded clock service.

    The scheduler sleeps between ticks and only then looks at the shutdown
    flag, so the interval is capped at a second to keep stopping quick.
    Remote control is off by default, as the worker answers for the process.
    """
    kwargs.setdefault("remote_control", False)
    return _Threaded(app, max_interval=1, **kwargs)
