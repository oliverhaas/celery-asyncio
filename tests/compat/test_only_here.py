"""Settings and options that classic Celery does not have, so that there is nothing to compare them with."""

import pytest
from celery import states
from celery.events.event import Event
from celery.events.state import State

from .rows import attempt, settle, worker_settings
from .rows.commands import outcome_of_line
from .rows.settings import nothing

SIZES = ("loop_workers", "loop_concurrency", "sync_workers")


def size_of_the_pool(name, line="worker", **conf):
    """Return a size that a worker of this command line makes its pool with."""

    def options_of_the_pool(outcome):
        outcome.worker.pool_cls = worker_settings.RecordingPool
        return worker_settings.components.Pool(outcome.worker).create(outcome.worker).given

    return outcome_of_line(line, options_of_the_pool, conf)[name]


@pytest.mark.parametrize("name", [f"worker_{size}" for size in SIZES])
def test_setting_is_a_size_of_the_pool(name):
    size = name.removeprefix("worker_")
    assert size_of_the_pool(size) != 7
    assert size_of_the_pool(size, **{name: 7}) == 7


@pytest.mark.parametrize("name", [f"celery worker --{size.replace('_', '-')}" for size in SIZES])
def test_option_wins_over_the_setting(name):
    option = name.removeprefix("celery ")
    size = option.partition("--")[2].replace("-", "_")
    assert size_of_the_pool(size, f"{option} 7", **{f"worker_{size}": 8}) == 7


@pytest.mark.parametrize("name", ["worker_warm_shutdown_timeout"])
def test_setting_is_how_long_a_warm_shutdown_waits(name, monkeypatch):
    waits = []
    monkeypatch.setattr(worker_settings.worker.asyncio, "sleep", lambda seconds: waits.append(seconds) or nothing())
    monkeypatch.setattr(worker_settings.state, "active_requests", ["a running task"])

    def shut_down(app):
        settle(worker_settings.create_worker(app).wait_for_warm_shutdown())
        return bool(waits)

    assert attempt(shut_down, **{name: 0}) is False
    assert attempt(shut_down, **{name: 0.01}) is True


@pytest.mark.parametrize("name", ["task-ignored"])
def test_event_sets_the_state_of_the_task(name):
    state = State()
    state.event(Event(name, uuid="the-id", hostname="w1", timestamp=1, local_received=1, clock=1))
    assert state.tasks["the-id"].state == states.IGNORED


def names_with_a_test():
    """Return the names that the tests of this module get as their parameter ``name``."""
    marks = [mark for value in globals().values() for mark in getattr(value, "pytestmark", ())]
    return {name for mark in marks if mark.args[0] == "name" for name in mark.args[1]}
