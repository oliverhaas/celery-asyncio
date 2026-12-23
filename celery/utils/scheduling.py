"""Scheduling primitives for celery-asyncio.

Provides the timer the worker and the pools schedule delayed work on.
"""

import heapq
import logging
import threading
import time
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = (
    "DummyLock",
    "Timer",
    "Entry",
    "to_timestamp",
)

logger = logging.getLogger(__name__)

#: Recorded in each new entry. What an entry schedules as it runs, also from a coroutine it
#: starts, has the same owner.
entry_owner: ContextVar[Any] = ContextVar("timer_entry_owner", default=None)


class DummyLock:
    """Dummy lock that does nothing.

    Used to replace threading locks in async contexts.
    """

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return True

    def release(self) -> None:
        pass

    def __enter__(self) -> DummyLock:
        return self

    def __exit__(self, *args: Any) -> None:
        pass


def to_timestamp(dt: float | None, default_timezone: Any = None) -> float:
    """Convert to timestamp."""
    if dt is None:
        return time.time()
    if isinstance(dt, (int, float)):
        return float(dt)
    # Assume datetime
    return dt.timestamp()


def _monotonic_at(timestamp: float) -> float:
    """Map a wall-clock POSIX timestamp onto the monotonic timeline.

    The mapping is taken once, when the entry is scheduled, so a later
    clock step cannot delay every pending entry or fire them all at once.
    """
    return time.monotonic() + (timestamp - time.time())


@dataclass(order=True)
class Entry:
    """Timer entry."""

    eta: float
    priority: int = field(compare=True, default=0)
    fun: Callable[..., Any] = field(compare=False, default=lambda: None)
    args: tuple[Any, ...] = field(compare=False, default_factory=tuple)
    kwargs: dict[str, Any] = field(compare=False, default_factory=dict)
    cancelled: bool = field(compare=False, default=False)
    owner: Any = field(compare=False, repr=False, default_factory=entry_owner.get)

    def __call__(self) -> Any:
        if not self.cancelled:
            return self.fun(*self.args, **self.kwargs)
        return None

    def cancel(self) -> None:
        """Cancel this entry."""
        self.cancelled = True


_Entry = Entry


class Timer:
    """Scheduler for timed events.

    This is a heap-based timer that can be used both synchronously
    and with asyncio.
    """

    Entry = _Entry

    def __init__(
        self,
        max_interval: float | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self.max_interval = max_interval or 1.0
        self.on_error = on_error
        self._queue: list[_Entry] = []
        self._lock = threading.Lock()

    @property
    def queue(self) -> list[_Entry]:
        return self._queue

    def __len__(self) -> int:
        return len(self._queue)

    def clear(self) -> None:
        """Clear all scheduled entries."""
        with self._lock:
            self._queue.clear()

    def _enter(
        self,
        eta: float,
        priority: int,
        fun: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
    ) -> _Entry:
        """Schedule entry at an absolute time on the monotonic clock."""
        kwargs = kwargs or {}
        entry = _Entry(eta=eta, priority=priority, fun=fun, args=args, kwargs=kwargs)
        with self._lock:
            heapq.heappush(self._queue, entry)
        return entry

    def enter_at(
        self,
        entry: _Entry,
        eta: float,
        priority: int | None = None,
    ) -> _Entry:
        """Enter entry at a specific wall-clock time."""
        entry.eta = _monotonic_at(eta)
        entry.owner = entry_owner.get()
        if priority is not None:
            entry.priority = priority
        with self._lock:
            heapq.heappush(self._queue, entry)
        return entry

    def enter_after(
        self,
        secs: float,
        entry: _Entry,
        priority: int = 0,
    ) -> _Entry:
        """Enter entry after delay."""
        entry.eta = time.monotonic() + secs
        entry.priority = priority
        entry.owner = entry_owner.get()
        with self._lock:
            heapq.heappush(self._queue, entry)
        return entry

    def call_at(
        self,
        eta: float,
        fun: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        priority: int = 0,
    ) -> _Entry:
        """Call function at a specific wall-clock time."""
        return self._enter(_monotonic_at(eta), priority, fun, args, kwargs)

    def call_after(
        self,
        secs: float,
        fun: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        priority: int = 0,
    ) -> _Entry:
        """Call function after delay."""
        return self._enter(time.monotonic() + secs, priority, fun, args, kwargs)

    def call_repeatedly(
        self,
        secs: float,
        fun: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        priority: int = 0,
    ) -> _Entry:
        """Call function repeatedly."""

        def _repeat() -> None:
            try:
                fun(*args, **(kwargs or {}))
            finally:
                if not entry.cancelled:
                    entry.eta = time.monotonic() + secs
                    with self._lock:
                        heapq.heappush(self._queue, entry)

        entry = _Entry(eta=time.monotonic() + secs, priority=priority, fun=_repeat)
        with self._lock:
            heapq.heappush(self._queue, entry)
        return entry

    def cancel(self, entry: _Entry) -> None:
        """Cancel a scheduled entry."""
        entry.cancel()

    def discard(self, entries: Iterable[_Entry]) -> None:
        """Cancel entries and take them off the queue, where :meth:`cancel` leaves them until they are due."""
        with self._lock:
            for entry in entries:
                entry.cancel()
            self._queue[:] = [entry for entry in self._queue if not entry.cancelled]
            heapq.heapify(self._queue)

    def apply_entry(self, entry: _Entry) -> float | None:
        """Apply scheduled entry."""
        if entry.cancelled:
            return None
        token = entry_owner.set(entry.owner)
        try:
            entry()
        except Exception as exc:
            if self.on_error:
                self.on_error(exc)
            else:
                logger.error("Timer error: %r", exc, exc_info=True)
        finally:
            entry_owner.reset(token)
        return None

    def empty(self) -> bool:
        """Return True if the queue is empty."""
        return not self._queue

    def stop(self) -> None:
        """Stop the timer (clear all entries)."""
        self.clear()

    def join(self, timeout: float | None = None) -> None:
        """No-op for compatibility (heap timer has no background thread)."""

    def __iter__(self) -> Iterator[tuple[float | None, _Entry | None]]:
        """Iterate over scheduled entries."""
        return self

    def __next__(self) -> tuple[float | None, _Entry | None]:
        """Get next entry to execute."""
        with self._lock:
            if not self._queue:
                return self.max_interval, None

            entry = self._queue[0]
            now = time.monotonic()

            if entry.eta <= now:
                heapq.heappop(self._queue)
                if entry.cancelled:
                    return 0, None
                return 0, entry

            delay = min(entry.eta - now, self.max_interval)
            return delay, None
