"""Overrides of a sync method that count for its async twin, too."""

import asyncio
import functools
import inspect
from contextlib import contextmanager
from contextvars import ContextVar

from celery.utils.threads import call_in_own_thread

#: The overrides that run now: the class of each, and what it was called on.
_running: ContextVar[frozenset] = ContextVar("running_overrides", default=frozenset())


@contextmanager
def forget_overrides():
    """Around the body of an eager task: what it sends goes through the overrides again."""
    token = _running.set(frozenset())
    try:
        yield
    finally:
        _running.reset(token)


def use_override(cls, name, twin, *, waiting_loop, key):
    """Let the async method `twin` of `cls` call an override of the sync method `name`.

    This does nothing if `twin` is overridden, too. In the override, `twin` is the method of the base class.
    `waiting_loop` is set to the loop that waits for a sync override, and `key(self)` identifies `self`.
    """

    def depth(method):
        return next(depth for depth, base in enumerate(cls.__mro__) if method in vars(base))

    if depth(name) >= depth(twin):
        return
    override, inherited = getattr(cls, name), getattr(cls, twin)

    @contextmanager
    def running(self):
        token = _running.set(_running.get() | {(cls, key(self))})
        try:
            yield
        finally:
            _running.reset(token)

    if inspect.iscoroutinefunction(override):

        @functools.wraps(override)
        async def marked(self, *args, **kwargs):
            with running(self):
                return await override(self, *args, **kwargs)

    else:

        @functools.wraps(override)
        def marked(self, *args, **kwargs):
            with running(self):
                return override(self, *args, **kwargs)

    @functools.wraps(inherited)
    async def through_override(self, *args, **kwargs):
        if (cls, key(self)) in _running.get():
            # The override itself calls it, to send the task.
            return await inherited(self, *args, **kwargs)
        # Code can also replace the method of one object.
        method = vars(self).get(name) or functools.partial(marked, self)
        if inspect.iscoroutinefunction(method):
            return await method(*args, **kwargs)
        token = waiting_loop.set(asyncio.get_running_loop())
        try:
            return await call_in_own_thread(functools.partial(method, *args, **kwargs))
        finally:
            waiting_loop.reset(token)

    setattr(cls, name, marked)
    setattr(cls, twin, through_override)
