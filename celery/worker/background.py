"""Work the worker starts from synchronous code without awaiting it."""

import asyncio
import contextvars
import functools
from collections.abc import Callable, Coroutine
from typing import Any

from celery.utils.log import get_logger

__all__ = ("call_blocking", "is_silent", "spawn", "spawn_threadsafe", "wait_for_broker")

logger = get_logger(__name__)

#: The loop holds running tasks only weakly, so every task started here
#: stays in this set until it is done.
_running: set[asyncio.Future] = set()

#: Seconds RabbitMQ gets to answer when the worker cancels a consumer or closes something.
BROKER_REPLY_TIMEOUT = 5.0

#: The calls it did not answer in that time, with their connections.
_unanswered: dict[asyncio.Future, Any] = {}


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


def _answered(call: asyncio.Future) -> None:
    _unanswered.pop(call, None)
    if not call.cancelled() and (exc := call.exception()) is not None:
        logger.debug("A call to the broker failed after the worker stopped waiting for it: %r", exc)


def is_silent(connection: Any) -> bool:
    """Whether RabbitMQ still owes an answer on this connection."""
    return connection in list(_unanswered.values())


async def wait_for_broker(coro: Coroutine[Any, Any, Any], connection: Any, silent: bool = False) -> None:
    """Await a consumer cancel or a close, but not for minutes on a silent RabbitMQ.

    It is not waited for again when it is known to be `silent`, or still owes an answer
    on this connection. The other transports get the time they take: an acknowledgement
    there needs an answer, and is lost when the worker does not wait for a slow broker.
    """
    transport = getattr(connection, "transport", None)
    if getattr(transport, "driver_type", None) != "amqp":
        await coro
        return
    call = asyncio.get_running_loop().create_task(coro)
    silent = silent or is_silent(connection)
    try:
        done, _ = await asyncio.wait({call}, timeout=0 if silent else BROKER_REPLY_TIMEOUT)
    except asyncio.CancelledError:
        call.cancel()
        raise
    if done:
        if call.cancelled():
            # By aiormq, which found the connection dead in the meantime.
            raise ConnectionError("The connection to the broker was lost")
        call.result()
        return
    # Left running: aiormq closes the channel of a call that is cancelled, and
    # the tasks that still run could not be acknowledged any more.
    if not silent:
        logger.warning("The broker did not answer for %s seconds, going on without it", BROKER_REPLY_TIMEOUT)
    _unanswered[call] = connection
    call.add_done_callback(_answered)
