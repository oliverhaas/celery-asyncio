"""Coroutines that report it when nobody awaits them.

A program written for classic kombu calls ``producer.publish()`` as a plain
function. Here that only creates a coroutine, and Python mentions one that is
thrown away in a ``RuntimeWarning``, once per line of code and not in any log.
"""

import sys
from collections.abc import Callable, Coroutine
from functools import wraps
from inspect import markcoroutinefunction
from itertools import islice
from typing import TYPE_CHECKING, Any

from kombu.log import get_logger

if TYPE_CHECKING:
    from types import CodeType, FrameType

__all__ = ("AwaitedCoroutine", "must_await")

logger = get_logger(__name__)


class AwaitedCoroutine(Coroutine):
    """A coroutine that logs an error with the caller's line if it is dropped before it ran.

    With `dropped`, a list, it does not log but adds the coroutine to that list.
    """

    __slots__ = ("_caller", "_coro", "_dropped", "_instruction")

    def __init__(self, coro: Coroutine, caller: FrameType, dropped: list | None = None):
        self._coro = coro
        # Not the frame, which would keep the variables of the caller alive.
        self._caller: CodeType | None = caller.f_code
        self._instruction = caller.f_lasti
        self._dropped = dropped

    def __await__(self):
        self._caller = None
        return self._coro.__await__()

    def send(self, value: Any) -> Any:
        self._caller = None
        return self._coro.send(value)

    def throw(self, *args: Any) -> Any:
        self._caller = None
        return self._coro.throw(*args)

    def close(self) -> None:
        self._caller = None
        self._coro.close()

    def __getattr__(self, name: str) -> Any:
        # asyncio shows the name and the line of a task by the attributes of its coroutine.
        return getattr(self._coro, name)

    def __del__(self) -> None:
        caller = self._caller
        if caller is None:
            return
        if self._dropped is not None:
            self._dropped.append(self._coro)
            return
        position = next(islice(caller.co_positions(), self._instruction // 2, None), (None,))
        logger.error(
            "%s() was called without `await` and did nothing (%s:%s)",
            getattr(self._coro, "__qualname__", self._coro),
            caller.co_filename,
            position[0],
        )


def must_await[**P, R](fun: Callable[P, Coroutine[Any, Any, R]]) -> Callable[P, Coroutine[Any, Any, R]]:
    """Make a coroutine function log an error for each call that nobody awaits."""

    @wraps(fun)
    def call(*args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, R]:
        return AwaitedCoroutine(fun(*args, **kwargs), sys._getframe(1))

    return markcoroutinefunction(call)
