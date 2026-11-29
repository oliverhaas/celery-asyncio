"""Work the worker starts from synchronous code without awaiting it."""

import asyncio
import contextvars
import functools
from collections.abc import Callable, Coroutine
from typing import Any

from celery.utils.log import get_logger

__all__ = ("call_blocking", "spawn", "spawn_threadsafe")

logger = get_logger(__name__)

#: The loop holds running tasks only weakly, so every task started here
#: stays in this set until it is done.
_running: set[asyncio.Future] = set()


def _finished(future: asyncio.Future, name: str) -> None:
    _running.discard(future)
    if not future.cancelled() and (exc := future.exception()) is not None:
        logger.error("Background task %s failed: %r", name, exc, exc_info=exc)


def spawn(coro: Coroutine[Any, Any, Any], name: str | None = None) -> asyncio.Task:
    """Start `coro` on the running loop and return its task without awaiting it.

    The caller must be on the event loop thread; `spawn_threadsafe` is for the
    ones that are not.
    """
    task = asyncio.get_running_loop().create_task(coro, name=name)
    _running.add(task)
    task.add_done_callback(functools.partial(_finished, name=task.get_name()))
    return task


def call_blocking(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> None:
    """Run ``fn(*args, **kwargs)`` in the running loop's executor, or inline with no loop.

    Errors are logged, and ``asyncio.run`` waits for the call, so a store made at shutdown lands.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        fn(*args, **kwargs)
        return
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    future = loop.run_in_executor(None, call)
    _running.add(future)
    future.add_done_callback(functools.partial(_finished, name=getattr(fn, "__qualname__", repr(fn))))


def spawn_threadsafe(coro: Coroutine[Any, Any, Any], loop: asyncio.AbstractEventLoop, name: str | None = None) -> None:
    """Start `coro` on `loop` from any thread."""
    loop.call_soon_threadsafe(spawn, coro, name)
