"""Small programs that show what a setting, a signal or a command line option does.

The recorder runs them on classic Celery and stores what comes out, test_behaviour.py runs them on this package.
Each of them has to work on both.
"""

import asyncio
import inspect
import logging
import os
import sys
import warnings
import weakref
from contextlib import contextmanager
from functools import cache, partial
from importlib.util import find_spec

import celery
from celery import Celery, _state
from celery.app import trace
from celery.app.log import Logging
from celery.backends import cache as memory_backend
from kombu.transport import memory as memory_transport

from ..computer import FROM_THE_SHELL
from ..surface import class_name, value_text

ROWS = {}
OURS = getattr(celery, "SERIES", None) == "asyncio"
LOGGERS = ("", "celery", "celery.task", "celery.redirected", "kombu")
NOT_SET = "not set"
NOT_GIVEN = "not given"


class Row:
    """One program that shows what something does.

    ``covers`` names settings, signals or options. ``about`` has the paths of classes and functions; it covers those
    of their members and parameters that are a key in the outcome.
    """

    def __init__(self, title, covers, run, needs=(), about=()):
        self.title = title
        self.covers = frozenset(covers)
        self.run = run
        self.needs = needs
        self.about = about

    def can_run(self):
        """Whether one of the optional packages that the row needs is installed."""
        return not self.needs or any(map(find_spec, self.needs))

    def outcomes(self):
        """Return ``{case: outcome}`` as plain data."""
        with clean_slate():
            return {case: plain(outcome) for case, outcome in self.run().items()}


def row(title, *covers, needs=(), about=()):
    """Register a function that returns ``{case: outcome}``."""

    def register(func):
        assert title not in ROWS
        ROWS[title] = Row(title, covers, func, needs, about)
        return func

    return register


def effect(what, *, given=None, needs=(), **settings):
    """Register a function that gets an app, once with the default and once with each value of a setting.

    ``given`` holds other settings that all of these apps have.
    """

    def register(probe):
        for name, values in settings.items():
            row(f"{name}, {what}", name, needs=needs)(partial(outcomes_of_values, probe, name, values, given or {}))
        return probe

    return register


def outcomes_of_values(probe, name, values, given):
    configurations = {NOT_SET: given, **{label(value): {**given, name: value} for value in values}}
    return {case: attempt(probe, **conf) for case, conf in configurations.items()}


def attempt(probe, **conf):
    """Return what a function finds with an app that has these settings, or the exception that it raises."""
    with clean_slate():
        return outcome_of(lambda: probe(make_app(**conf)))


def with_app(program, **conf):
    """The same for a longer program; it has to run to its end, because an error would hide what comes after."""
    with clean_slate():
        return settle(program(make_app(**conf)))


def outcome_of(func, *args, **kwargs):
    """Return the result, or the type of the exception; its text is not part of the promise."""
    try:
        return settle(func(*args, **kwargs))
    except Exception as exc:
        return f"raises {class_name(type(exc))}"


def make_app(**conf):
    app = Celery("compat", set_as_current=True)
    app.config_from_object({"broker_url": "memory://", "result_backend": "cache+memory://", **conf})
    return app


def label(value):
    """Return a short text for a value, without the characters that mean something in known_differences.toml."""
    if isinstance(value, dict):
        return f"dict({', '.join(f'{k}={label(v)}' for k, v in value.items())})"
    if isinstance(value, (list, tuple)):
        return f"{type(value).__name__}({', '.join(map(label, value))})"
    return value_text(value).replace(": ", "=")


def plain(value):
    """Return the value as JSON can store it."""
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(plain(item) for item in value)
    if type(value) is str and "\n" in value:
        return value.splitlines()
    return value if value is None or type(value) in {bool, int, float, str} else value_text(value)


def once(func):
    """Call a function only once, also if it fails: each row that needs its result gets the same error."""

    @cache
    def outcome():
        try:
            return func(), None
        except Exception as exc:
            return None, exc

    def result():
        value, error = outcome()
        if error:
            raise error
        return value

    return result


def settle(result):
    """Return the result of a call that is a coroutine here and an ordinary call in classic Celery."""
    if not inspect.isawaitable(result):
        return result

    async def wait():
        return await result

    return asyncio.run(wait())


def clear_memory_broker():
    """Forget the queues of the memory transport, which the whole process shares."""
    if OURS:
        memory_transport.Transport.reset_state()
    else:
        memory_transport.Transport.global_state.clear()
        memory_transport.Channel.queues.clear()


@contextmanager
def clean_slate():
    """Hide the variables of the shell, and undo what a row changes in the process."""
    current, default = getattr(_state._tls, "current_app", None), _state.default_app
    finalizers, apps = set(_state._on_app_finalizers), weakref.WeakSet(_state._apps)
    loggers = [
        (logger, logger.handlers[:], logger.level, logger.propagate) for logger in map(logging.getLogger, LOGGERS)
    ]
    was_set_up, output, environment = Logging._setup, (sys.stdout, sys.stderr), dict(os.environ)
    captured = logging._warnings_showwarning is not None
    for name in {name for name, value in FROM_THE_SHELL.items() if os.environ.get(name) == value}:
        del os.environ[name]
    memory_backend._DUMMY_CLIENT_CACHE.clear()
    clear_memory_broker()
    Logging._setup = True
    try:
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("ignore")
            try:
                yield
            finally:
                logging.captureWarnings(captured)
    finally:
        trace.reset_worker_optimizations()
        _state._set_task_join_will_block(False)
        _state._tls.current_app, _state._on_app_finalizers, _state._apps = current, finalizers, apps
        _state.set_default_app(default)
        for logger, handlers, level, propagate in loggers:
            logger.handlers[:], logger.propagate = handlers, propagate
            logger.setLevel(level)
        Logging._setup, (sys.stdout, sys.stderr) = was_set_up, output
        os.environ.clear()
        os.environ.update(environment)


def load():
    """Import the modules with the rows and return all of them."""
    from . import (  # noqa: F401
        actions,
        application,
        canvas,
        commands,
        configuration,
        control,
        messaging,
        results,
        settings,
        signals,
        tasks,
        times,
        worker_settings,
    )

    return ROWS
