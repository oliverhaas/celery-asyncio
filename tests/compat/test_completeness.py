"""Everything a user can set, call or receive has a row that shows what it does, or is on a list that may only shrink."""

import json
import tomllib
from pathlib import Path

import pytest
from celery.events.state import TASK_EVENT_TO_STATE

from . import known, rows, test_only_here
from .fresh import describe
from .rows.control import WORKER_EVENTS
from .rows.signals import SIGNALS

NOT_COVERED = tomllib.loads((Path(__file__).parent / "not_covered_yet.toml").read_text("utf-8"))
AT_MOST = {"settings": 0, "signals": 0, "commands": 1, "events": 0, "members": 2}
READ_WITHOUT_A_DEFAULT = {
    "override_backends",
    "redis_backend_health_check_interval",
    "redis_client_name",
    "result_backend_thread_safe",
}
CLASSES = (
    "celery.app.base.Celery",
    "celery.app.control.Control",
    "celery.app.control.Inspect",
    "celery.app.registry.TaskRegistry",
    "celery.app.task.Context",
    "celery.app.task.Task",
    "celery.app.utils.Settings",
    "celery.beat.ScheduleEntry",
    "celery.beat.Scheduler",
    "celery.canvas.Signature",
    "celery.canvas.StampingVisitor",
    "celery.canvas._chain",
    "celery.canvas._chord",
    "celery.canvas.chunks",
    "celery.canvas.group",
    "celery.events.state.State",
    "celery.events.state.Task",
    "celery.events.state.Worker",
    "celery.loaders.base.BaseLoader",
    "celery.result.AsyncResult",
    "celery.result.EagerResult",
    "celery.result.GroupResult",
    "celery.result.ResultBase",
    "celery.result.ResultSet",
    "celery.schedules.BaseSchedule",
    "celery.schedules.crontab",
    "celery.schedules.schedule",
    "celery.utils.dispatch.Signal",
)
FUNCTIONS = (
    "celery.app.base.Celery.__init__",
    "celery.app.base.Celery.autodiscover_tasks",
    "celery.app.base.Celery.send_task",
    "celery.app.task.Task.apply_async",
    "celery.app.task.Task.retry",
)
EVENTS = {f"task-{kind}" for kind in TASK_EVENT_TO_STATE}.union(WORKER_EVENTS)

NO_ROW = """
Nothing tests what these {area} do:

{names}

Write a row for each in tests/compat/rows, or a test in tests/compat/test_only_here.py if classic Celery
does not have it. More in docs/development/compatibility.md.
"""


def members():
    """Return the public members of the classes and the parameters of the functions, as far as both sides have them."""
    ours, classic = describe("definitions")["api"], known.recorded("api")
    found = set()
    for path in classic.keys() & ours.keys():
        owner, _, name = path.rpartition(".")
        if owner in CLASSES and not name.startswith("_"):
            found.add(path)
    for path in FUNCTIONS:
        parameters = [{entry.partition("=")[0] for entry in side[path][1:]} for side in (ours, classic)]
        found |= {f"{path}.{name}" for name in set.intersection(*parameters) if not name.startswith("*")} - {
            f"{path}.self"
        }
    return found


def keys(outcome):
    """Yield every key of an outcome; ``get, propagate`` counts for both of them."""
    if isinstance(outcome, dict):
        for key, value in outcome.items():
            yield from key.split(", ")
            yield from keys(value)
    elif isinstance(outcome, list):
        for value in outcome:
            yield from keys(value)


def is_shown(name, outcomes):
    """Whether the recorded outcomes of a row show what a setting, signal, event, command or option does."""
    if name in SIGNALS or name in EVENTS:
        return name in keys(outcomes)
    if known.recorded("commands").get(name, [""])[0] in {"command", "group"}:
        return any(not str(outcome).startswith(("raises", "exit code")) for outcome in outcomes.values())
    different = {json.dumps(outcome, sort_keys=True) for outcome in outcomes.values()}
    return len(different) > 1 and not {rows.NOT_SET, rows.NOT_GIVEN}.isdisjoint(outcomes)


def shown_by_a_row():
    for title, row in rows.load().items():
        outcomes = known.recorded("behaviour").get(title, {})
        yield from (name for name in row.covers if is_shown(name, outcomes))
        yield from (f"{path}.{key}" for path in row.about for key in keys(outcomes))


@pytest.fixture(scope="module")
def existing():
    described = describe("definitions")
    return {
        "settings": described["settings"].keys(),
        "signals": SIGNALS.keys(),
        "commands": described["commands"].keys(),
        "events": EVENTS,
        "members": members(),
    }


COVERED = {*shown_by_a_row(), *test_only_here.names_with_a_test()}


@pytest.mark.parametrize("area", AT_MOST)
def test_each_one_has_a_row_or_is_listed(area, existing):
    missing = sorted(existing[area] - COVERED - NOT_COVERED[area].keys())
    if missing:
        pytest.fail(NO_ROW.format(area=area, names=known.indented(missing)), pytrace=False)


@pytest.mark.parametrize("area", AT_MOST)
def test_list_of_what_is_not_covered_only_shrinks(area):
    assert len(NOT_COVERED[area]) == AT_MOST[area], (
        "Is it longer? Write a row instead of a new line. Is it shorter? Lower AT_MOST, so that it cannot grow again."
    )


@pytest.mark.parametrize("area", AT_MOST)
def test_list_names_only_what_exists_and_has_no_row(area, existing):
    assert sorted(NOT_COVERED[area].keys() - (existing[area] - COVERED)) == []


def test_rows_cover_only_what_exists(existing):
    claimed = frozenset().union(*(row.covers for row in rows.load().values()))
    gone = claimed - READ_WITHOUT_A_DEFAULT - set().union(*existing.values())
    assert sorted(gone) == [], "Nothing has these names any more. If that is meant, take them out of the rows."


@pytest.mark.parametrize("title", [title for title, row in rows.load().items() if row.covers])
def test_row_shows_what_it_covers(title):
    outcomes = known.recorded("behaviour").get(title, {})
    assert [name for name in sorted(rows.load()[title].covers) if not is_shown(name, outcomes)] == []


def test_classes_that_rows_are_about_are_measured():
    about = {path for row in rows.load().values() for path in row.about}
    assert sorted(about - {*CLASSES, *FUNCTIONS}) == []
