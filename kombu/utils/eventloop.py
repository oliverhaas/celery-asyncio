"""One long-lived event loop, for reaching async code from synchronous callers."""

import asyncio
import atexit
import concurrent.futures
import contextlib
import contextvars
import os
import selectors
import threading
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator, MutableMapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

__all__ = (
    "LoopRunner",
    "blocking_allowed",
    "close_with_loop",
    "current_loop",
    "default_loop_runner",
    "drop_closed_loops",
)

_R = TypeVar("_R")


def current_loop() -> asyncio.AbstractEventLoop | None:
    """Return the loop running in this thread, or None if there is none."""

    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class _ThreadState(threading.local):
    may_block = False
    #: The loop of a :class:`LoopRunner` waits for this thread.
    holds_runner = False


_state = _ThreadState()


@contextlib.contextmanager
def blocking_allowed() -> Generator[None]:
    """Let :meth:`LoopRunner.run` block the running loop of this thread, for sync code that cannot await."""

    # Not a context variable: a task that this code starts would inherit it.
    before, _state.may_block = _state.may_block, True
    try:
        yield
    finally:
        _state.may_block = before


def close_with_loop(
    loop: asyncio.AbstractEventLoop, close: Callable[[], Coroutine[Any, Any, None]]
) -> AsyncGenerator[None]:
    """Await `close()` on `loop` when it shuts down, or when the returned guard is dropped."""

    # Asyncio has no callback for a loop closing, but a runner closes the async
    # generators of its loop first. One parked on a `yield` can clean up then.
    # Dropping its last reference closes it too, so the caller has to keep it.
    async def close_at_loop_shutdown() -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await close()

    guard = close_at_loop_shutdown()
    loop.create_task(guard.__anext__())
    return guard


def drop_closed_loops(cache: MutableMapping[asyncio.AbstractEventLoop, Any]) -> None:
    """Remove the entries of closed loops from `cache`, a mapping keyed by loop."""

    # Weak keys alone do not: whatever is bound to a loop refers to it, so the
    # entry keeps its own key alive.
    for loop in list(cache):
        if loop.is_closed():
            cache.pop(loop, None)


def _cancel_all_tasks(loop: asyncio.AbstractEventLoop) -> None:
    """Cancel what is still running on `loop` and let it unwind.

    The same shutdown :func:`asyncio.run` performs, which this loop never gets
    because it is stopped rather than returned from. Without it a transport's
    long-lived background tasks (consumer iterations, heartbeats, expiry
    refreshes) are still pending when the loop closes, and the interpreter
    reports each of them as "Task was destroyed but it is pending!" on the way
    out, sometimes with a "no running event loop" traceback from whatever the
    dying coroutine tried to await next.
    """

    tasks = [task for task in asyncio.all_tasks(loop) if not task.done()]
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
    for task in tasks:
        if not task.cancelled() and task.exception() is not None:
            loop.call_exception_handler(
                {
                    "message": "unhandled exception during loop shutdown",
                    "exception": task.exception(),
                    "task": task,
                },
            )


class _Executor(ThreadPoolExecutor):
    """The default executor of a loop, which also works while the interpreter shuts down."""

    # A thread that outlives the main one, or an atexit handler, may be the first to connect.
    # Python refuses to hand work to a thread pool by then, and asyncio looks up host names in one.
    def submit(self, fn: Callable[..., _R], /, *args: Any, **kwargs: Any) -> concurrent.futures.Future[_R]:
        try:
            return super().submit(fn, *args, **kwargs)
        except RuntimeError:
            future: concurrent.futures.Future[_R] = concurrent.futures.Future()
            try:
                future.set_result(fn(*args, **kwargs))
            except Exception as exc:
                future.set_exception(exc)
            return future


def _run_apart[R](coro: Coroutine[Any, Any, R]) -> R:
    """Run `coro` in this thread, for the loop of a :class:`LoopRunner` that waits for it."""

    _state.holds_runner = True
    return asyncio.run(coro)


class LoopRunner:
    """Runs coroutines on one event loop kept alive in a daemon thread."""

    # `asgiref.async_to_sync` builds a throwaway loop per call when the caller
    # is purely synchronous. Asyncio transports belong to the loop that opened
    # them, so nothing a coroutine reaches for can outlive a single call, and a
    # broker connection ends up opened and abandoned per published message.
    # One loop kept alive means what the first call opens, the second can use.

    def __init__(self, name: str = "celery-loop") -> None:
        self.name = name
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._pid: int | None = None
        # Reentrant, so that the worker can release it when a time limit stops a task that has just acquired it.
        self._lock = threading.RLock()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """The background loop, started on first use."""

        pid = os.getpid()
        with self._lock:
            loop = self._loop
            if loop is not None and self._pid == pid and not loop.is_closed():
                return loop
            # Either there is none yet, or we are looking at one inherited
            # through fork(): the thread running it did not come with us, so it
            # is not ours to stop and there is nothing left to drive it.
            self._loop = loop = asyncio.new_event_loop()
            loop.set_default_executor(_Executor(thread_name_prefix="asyncio"))
            self._pid = pid
            self._thread = threading.Thread(target=self._run, args=(loop,), name=self.name, daemon=True)
            self._thread.start()
            return loop

    def _run(self, loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        finally:
            try:
                _cancel_all_tasks(loop)
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                asyncio.set_event_loop(None)
                loop.close()

    def run(self, coro: Coroutine[Any, Any, _R]) -> _R:
        """Run `coro` on the background loop, blocking until it returns.

        Refuses to run from inside a running loop, where the caller has an
        async form to await instead. A caller with no such choice, a sync
        dunder invoked by third-party code, uses `run_from_any_thread`, and
        what calls user code that has none uses `blocking_allowed`.
        """

        try:
            self.refuse_in_running_loop()
        except RuntimeError:
            coro.close()
            raise
        loop = current_loop()
        if _state.holds_runner or (loop is not None and loop is self._loop):
            # The caller blocks the background loop, so the coroutine needs another one, and so does what it calls.
            with concurrent.futures.ThreadPoolExecutor(1) as executor:
                return executor.submit(contextvars.copy_context().run, _run_apart, coro).result()
        return self.run_from_any_thread(coro)

    def refuse_in_running_loop(self) -> None:
        """Raise the RuntimeError of :meth:`run` if a loop runs in this thread."""

        if current_loop() is not None and not _state.may_block:
            raise RuntimeError(
                "Cannot block on the background loop from inside a running event loop. "
                "Await the async form instead, for example asend_task() rather than send_task(), "
                "or adelay()/aapply_async() rather than delay()/apply_async()."
            )

    def run_from_any_thread(self, coro: Coroutine[Any, Any, _R]) -> _R:
        """Run `coro` on the background loop, blocking the caller either way.

        The background loop runs in its own thread, so blocking a caller that
        has a loop of its own stalls that loop but cannot deadlock. For a sync
        API reached from async code there is nothing else to do, so this is
        what `Connection.__enter__` and friends use.

        The one caller it cannot serve is a coroutine already running on this
        runner's own loop: the loop would be waiting on work only it can run.
        """

        loop = self.loop
        if _state.holds_runner or current_loop() is loop:
            coro.close()
            raise RuntimeError(
                "Cannot block on the background loop from a coroutine running on it. "
                "Await the async form instead, for example `async with Connection(...)` "
                "rather than `with Connection(...)`."
            )
        # Copied rather than inherited: the coroutine runs on another thread,
        # which has a context of its own that the caller never touched.
        context = contextvars.copy_context()
        outcome: concurrent.futures.Future[_R] = concurrent.futures.Future()

        def _finish(task: asyncio.Task) -> None:
            if task.cancelled():
                outcome.cancel()
                outcome.set_running_or_notify_cancel()
            elif (exc := task.exception()) is not None:
                outcome.set_exception(exc)
            else:
                outcome.set_result(task.result())

        def _start() -> None:
            try:
                task = loop.create_task(coro, context=context)
            except BaseException as exc:
                outcome.set_exception(exc)
            else:
                task.add_done_callback(_finish)

        loop.call_soon_threadsafe(_start)
        return outcome.result()

    def stop(self) -> None:
        """Stop the loop and its thread. A later run() starts a fresh one."""

        with self._lock:
            loop, thread = self._loop, self._thread
            self._loop = self._thread = self._pid = None
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            return
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def _abandon_in_child(self) -> None:
        """Give up the loop inherited through a fork."""
        loop, self._loop, self._lock = self._loop, None, threading.RLock()
        if loop is not None:
            # On Linux both processes use one epoll instance. What this one frees of the
            # inherited connections would take the sockets of the parent off that instance:
            # the parent then waits for an answer that has arrived.
            loop._selector = selectors.SelectSelector()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


_default_runner: LoopRunner | None = None
_default_runner_lock = threading.RLock()


def default_loop_runner() -> LoopRunner:
    """Return the process-wide runner, creating it on first use."""

    global _default_runner
    with _default_runner_lock:
        if _default_runner is None:
            _default_runner = LoopRunner()
            # A daemon thread parked in the selector is a poor thing to leave
            # for the interpreter to shoot down on the way out.
            atexit.register(_default_runner.stop)
        return _default_runner


def _after_fork_in_child() -> None:
    global _default_runner_lock
    _default_runner_lock = threading.RLock()
    if _default_runner is not None:
        _default_runner._abandon_in_child()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
