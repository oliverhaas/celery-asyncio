# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Internal worker state (global).

This includes the currently active and reserved tasks,
statistics, and revoked tasks.

Thread-safety: All mutable state is protected by _lock for
Python 3.14t free-threading compatibility. The lock is a
simple threading.Lock; callers should not hold it across
await points.
"""

import os
import platform
import shelve
import sys
import threading
import weakref
import zlib
from collections import Counter
from typing import TYPE_CHECKING, Any

from kombu.serialization import pickle, pickle_protocol
from kombu.utils.objects import cached_property

if TYPE_CHECKING:
    from celery.worker.request import Request

from celery import __version__
from celery.exceptions import ImproperlyConfigured, WorkerShutdown, WorkerTerminate
from celery.platforms import EX_OK
from celery.utils.collections import LimitedSet

__all__ = (
    "SOFTWARE_INFO",
    "reserved_requests",
    "active_requests",
    "scheduled_requests",
    "total_count",
    "revoked",
    "task_reserved",
    "task_scheduled",
    "maybe_shutdown",
    "task_accepted",
    "task_ready",
    "merge_revoked",
    "Persistent",
)

#: Lock protecting mutable module-level state for free-threading safety.
#: RLock because inspect commands may nest calls (e.g. _find_requests_by_id
#: yields under lock, then _state_of_task re-acquires).
_lock = threading.RLock()

#: Worker software/platform information.
SOFTWARE_INFO = {
    "sw_ident": "py-celery",
    "sw_ver": __version__,
    "sw_sys": platform.system(),
}


def _env(name: str, default: float, cast: type) -> int | float:
    # This runs at import, before logging: a bare ValueError names nothing
    # (upstream 4623c4c84).
    value = os.environ.get(name)
    if value is None:
        return cast(default)
    try:
        return cast(value)
    except ValueError as exc:
        raise ImproperlyConfigured(f"Invalid value for {name}: expected {cast.__name__}, got {value!r}") from exc


#: maximum number of revokes to keep in memory.
REVOKES_MAX = _env("CELERY_WORKER_REVOKES_MAX", 50000, int)

#: maximum number of successful tasks to keep in memory.
SUCCESSFUL_MAX = _env("CELERY_WORKER_SUCCESSFUL_MAX", 1000, int)

#: how many seconds a revoke will be active before
#: being expired when the max limit has been exceeded.
REVOKE_EXPIRES = _env("CELERY_WORKER_REVOKE_EXPIRES", 10800, float)

#: how many seconds a successful task will be cached in memory
#: before being expired when the max limit has been exceeded.
SUCCESSFUL_EXPIRES = _env("CELERY_WORKER_SUCCESSFUL_EXPIRES", 10800, float)

#: Mapping of reserved task_id->Request.
requests: dict[str, Request] = {}

#: set of all reserved :class:`~celery.worker.request.Request`'s.
reserved_requests: weakref.WeakSet[Request] = weakref.WeakSet()

#: set of currently active :class:`~celery.worker.request.Request`'s.
active_requests: weakref.WeakSet[Request] = weakref.WeakSet()

#: set of :class:`~celery.worker.request.Request`'s waiting for their
#: ETA/countdown.
scheduled_requests: weakref.WeakSet[Request] = weakref.WeakSet()

#: set of :class:`~celery.worker.request.Request`'s waiting for their rate limit.
limited_requests: weakref.WeakSet[Request] = weakref.WeakSet()

#: A limited set of successful :class:`~celery.worker.request.Request`'s.
successful_requests = LimitedSet(maxlen=SUCCESSFUL_MAX, expires=SUCCESSFUL_EXPIRES)

#: count of tasks accepted by the worker, sorted by type.
total_count: Counter[str] = Counter()

#: count of all tasks accepted by the worker
all_total_count = [0]

#: the list of currently revoked tasks.  Persistent if ``statedb`` set.
revoked = LimitedSet(maxlen=REVOKES_MAX, expires=REVOKE_EXPIRES)

#: Mapping of stamped headers flagged for revoking.
revoked_stamps: dict[str, Any] = {}


def merge_revoked(task_ids):
    """Add task ids revoked on another worker, or before a restart.

    Only the ids are taken, and they are stamped with the local clock.
    :data:`revoked` stamps with :func:`time.monotonic`, which counts from the
    boot of the host, so a stamp from another host or from before a reboot
    can be ahead of ours. Such a stamp never expires here, and once they fill
    the set, an id revoked here is the oldest and is dropped as it is added.

    Arguments:
        task_ids (Iterable): The ids, oldest first, or the dict or
            :class:`~celery.utils.collections.LimitedSet` an older worker
            sends, whose stamps are ignored.
    """
    if task_ids:
        with _lock:
            revoked.update(list(task_ids))


should_stop: int | bool | None = None
should_terminate: int | bool | None = None

#: Set to True when the worker is draining (no new tasks, waiting for active to finish).
is_draining: bool = False


def reset_state():
    global is_draining
    with _lock:
        requests.clear()
        reserved_requests.clear()
        active_requests.clear()
        scheduled_requests.clear()
        limited_requests.clear()
        successful_requests.clear()
        total_count.clear()
        is_draining = False
        all_total_count[:] = [0]
        revoked.clear()
        revoked_stamps.clear()


def maybe_shutdown():
    """Shutdown if flags have been set."""
    if should_terminate is not None and should_terminate is not False:
        raise WorkerTerminate(should_terminate)
    if should_stop is not None and should_stop is not False:
        raise WorkerShutdown(should_stop)


def exit_soon(exc: SystemExit) -> None:
    """Have maybe_shutdown() raise the exit of a message callback.

    Redis runs callbacks in a task of its own, where the exit would end the
    event loop instead of the worker.
    """
    global should_stop, should_terminate
    code = exc.code if isinstance(exc.code, int) else EX_OK
    if isinstance(exc, WorkerTerminate):
        should_terminate = code
    else:
        should_stop = code


def shutdown_requested() -> bool:
    """Whether maybe_shutdown() would raise. A flag holds an exit code, which can be 0."""
    return any(flag is not None and flag is not False for flag in (should_terminate, should_stop))


def task_reserved(request):
    """Update global state when a task has been reserved."""
    with _lock:
        requests[request.id] = request
        reserved_requests.add(request)
        scheduled_requests.discard(request)
        limited_requests.discard(request)


def task_scheduled(request):
    """Update global state when a task is set aside for its ETA/countdown."""
    with _lock:
        requests[request.id] = request
        scheduled_requests.add(request)


def task_limited(request):
    """Update global state when a task is set aside for its rate limit."""
    with _lock:
        requests[request.id] = request
        limited_requests.add(request)
        scheduled_requests.discard(request)


def task_accepted(request):
    """Update global state when a task has been accepted."""
    with _lock:
        requests[request.id] = request
        active_requests.add(request)
        total_count[request.name] = total_count.get(request.name, 0) + 1
        all_total_count[0] += 1


def task_ready(request, successful=False):
    """Update global state when a task is ready."""
    with _lock:
        if successful:
            successful_requests.add(request.id)
        # A retry or a redelivery has the same id, and can be here before this run is reported.
        if requests.get(request.id) is request:
            del requests[request.id]
        active_requests.discard(request)
        reserved_requests.discard(request)


C_BENCH = os.environ.get("C_BENCH") or os.environ.get("CELERY_BENCH")
C_BENCH_EVERY = int(os.environ.get("C_BENCH_EVERY") or os.environ.get("CELERY_BENCH_EVERY") or 1000)
if C_BENCH:  # pragma: no cover
    import atexit
    from time import monotonic

    from celery.platforms import current_process
    from celery.utils.debug import memdump, sample_mem

    all_count = 0
    bench_first = None
    bench_start = None
    bench_last = None
    bench_every = C_BENCH_EVERY
    bench_sample: list[str] = []
    __reserved = task_reserved
    __ready = task_ready

    if current_process()._name == "MainProcess":

        @atexit.register
        def on_shutdown():
            if bench_first is not None and bench_last is not None:
                print(f"- Time spent in benchmark: {bench_last - bench_first!r}")
                print(f"- Avg: {sum(bench_sample) / len(bench_sample)}")
                memdump()

    def task_reserved(request):
        """Called when a task is reserved by the worker."""
        global bench_start
        global bench_first
        now = None
        if bench_start is None:
            bench_start = now = monotonic()
        if bench_first is None:
            bench_first = now

        return __reserved(request)

    def task_ready(request):  # type: ignore[misc]
        """Called when a task is completed."""
        global all_count
        global bench_start
        global bench_last
        all_count += 1
        if not all_count % bench_every:
            now = monotonic()
            diff = now - bench_start
            print(f"- Time spent processing {bench_every} tasks (since first task received): ~{diff:.4f}s\n")
            sys.stdout.flush()
            bench_start = bench_last = now
            bench_sample.append(diff)
            sample_mem()
        return __ready(request)


class Persistent:
    """Stores worker state between restarts.

    This is the persistent data stored by the worker when
    :option:`celery worker --statedb` is enabled.

    Currently only stores revoked task id's.
    """

    storage = shelve
    protocol = pickle_protocol
    compress = zlib.compress
    decompress = zlib.decompress
    _is_open = False

    def __init__(self, state, filename, clock=None):
        self.state = state
        self.filename = filename
        self.clock = clock
        self.merge()

    def open(self):
        return self.storage.open(
            self.filename,
            protocol=self.protocol,
            writeback=True,
        )

    def merge(self):
        self._merge_with(self.db)

    def sync(self):
        self._sync_with(self.db)
        self.db.sync()

    def close(self):
        if self._is_open:
            self.db.close()
            self._is_open = False

    def save(self):
        self.sync()
        self.close()

    def _merge_with(self, d):
        self._merge_revoked(d)
        self._merge_clock(d)
        return d

    def _sync_with(self, d):
        with _lock:
            self._revoked_tasks.purge()
            revoked = self._dumps(self._revoked_tasks)
        d.update(
            {
                "__proto__": 3,
                "zrevoked": self.compress(revoked),
                "clock": self.clock.forward() if self.clock else 0,
            }
        )
        return d

    def _merge_clock(self, d):
        if self.clock:
            d["clock"] = self.clock.adjust(d.get("clock") or 0)

    def _merge_revoked(self, d):
        try:
            self._merge_revoked_v3(d["zrevoked"])
        except KeyError:
            try:
                self._merge_revoked_v2(d.pop("revoked"))
            except KeyError:
                pass
        # purge expired items at boot
        self._revoked_tasks.purge()

    def _merge_revoked_v3(self, zrevoked):
        if zrevoked:
            self._merge_revoked_v1(pickle.loads(self.decompress(zrevoked)))

    def _merge_revoked_v2(self, saved):
        # A LimitedSet, or (pre 3.0.18) a dict.
        self._merge_revoked_v1(saved)

    def _merge_revoked_v1(self, saved):
        # The saved stamps may be from before a reboot, see merge_revoked().
        self.state.merge_revoked(saved)

    def _dumps(self, obj):
        return pickle.dumps(obj, protocol=self.protocol)

    @property
    def _revoked_tasks(self):
        return self.state.revoked

    @cached_property
    def db(self):
        self._is_open = True
        return self.open()
