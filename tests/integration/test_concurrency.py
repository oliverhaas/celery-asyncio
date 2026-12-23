"""What happens while several tasks run or wait at the same time in one worker."""

import asyncio
import threading
import time
from itertools import pairwise
from uuid import uuid4

import pytest

from celery import chord, group, shared_task
from celery.exceptions import SoftTimeLimitExceeded, TaskRevokedError, TimeLimitExceeded

from .tasks import identity

TIMEOUT = 30

everybody = threading.Barrier(8)
released = threading.Event()


@shared_task
def meet():
    everybody.wait(TIMEOUT)


@shared_task
async def ameet():
    await asyncio.to_thread(everybody.wait, TIMEOUT)


@shared_task(bind=True)
def return_after(self, value, task_id):
    while self.app.backend.get_state(task_id) != "SUCCESS":
        time.sleep(0.05)
    return value


@shared_task(bind=True)
async def areturn_after(self, value, task_id):
    while (await self.app.backend.aget_task_meta(task_id))["status"] != "SUCCESS":
        await asyncio.sleep(0.05)
    return value


@shared_task
def wait_for_release():
    while not released.is_set():
        time.sleep(0.05)


@shared_task
async def await_release():
    while not released.is_set():
        await asyncio.sleep(0.05)


both_kinds = pytest.mark.parametrize("waiting", [wait_for_release, await_release], ids=["sync", "async"])


@pytest.fixture(autouse=True)
def release_the_tasks_at_the_end(manager):
    released.clear()
    yield
    released.set()


def wait_until(condition):
    deadline = time.monotonic() + TIMEOUT
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.1)


def count(tasks_by_worker):
    return sum(map(len, (tasks_by_worker or {}).values()))


def test_sync_and_async_tasks_run_at_the_same_time():
    result = group([meet.s(), ameet.s()] * 4).delay()

    assert result.get(timeout=TIMEOUT) == [None] * 8


@pytest.mark.parametrize("kinds", [[return_after], [areturn_after], [return_after, areturn_after]])
def test_a_chord_keeps_the_order_of_a_header_that_finishes_in_reverse(manager, kinds):
    manager.app.backend.ensure_chords_allowed()
    ids = [uuid4().hex for _ in range(4)]
    header = [
        kinds[i % len(kinds)].s(i, next_id).set(task_id=task_id) for i, (task_id, next_id) in enumerate(pairwise(ids))
    ]

    result = chord([*header, identity.s(3).set(task_id=ids[-1])], identity.s()).delay()

    assert result.get(timeout=TIMEOUT) == [0, 1, 2, 3]


@both_kinds
@pytest.mark.parametrize(
    ("limits", "error"),
    [({"soft_time_limit": 1}, SoftTimeLimitExceeded), ({"time_limit": 1}, TimeLimitExceeded)],
    ids=["soft", "hard"],
)
def test_a_time_limit_ends_only_the_task_that_exceeds_it(waiting, limits, error):
    other = waiting.delay()

    with pytest.raises(error):
        waiting.apply_async(**limits).get(timeout=TIMEOUT)

    released.set()
    assert other.get(timeout=TIMEOUT) is None


@both_kinds
def test_terminate_stops_a_running_task_and_frees_its_slot(manager, waiting):
    results = [waiting.delay() for _ in range(4)]
    wait_until(lambda: count(manager.inspect().active()) == 4)
    behind = waiting.delay()

    results[0].revoke(terminate=True)

    with pytest.raises(TaskRevokedError):
        results[0].get(timeout=TIMEOUT)
    wait_until(lambda: behind.id in {task["id"] for tasks in manager.inspect().active().values() for task in tasks})
    released.set()
    assert [result.get(timeout=TIMEOUT) for result in [*results[1:], behind]] == [None] * 4


@both_kinds
def test_a_busy_worker_reserves_no_more_than_its_prefetch_count(manager, waiting):
    [stats] = manager.inspect().stats().values()
    results = group([waiting.s()] * (stats["prefetch_count"] + 10)).delay()

    wait_until(lambda: count(manager.inspect().reserved()) >= stats["prefetch_count"])
    time.sleep(1)
    assert count(manager.inspect().active()) == 4
    assert count(manager.inspect().reserved()) == stats["prefetch_count"]

    released.set()
    assert results.get(timeout=TIMEOUT) == [None] * len(results)
