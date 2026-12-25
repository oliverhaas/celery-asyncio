"""What becomes of the running and the waiting tasks when a worker process ends."""

import asyncio
import signal
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from celery import Celery, group
from celery.exceptions import WorkerLostError
from kombu import Queue
from tests.integration.conftest import TEST_BACKEND, TEST_BROKER
from tests.integration.tasks import get_redis_connection

TIMEOUT = 60

app = Celery("shutdown", broker=TEST_BROKER, backend=TEST_BACKEND, set_as_current=False)
app.conf.update(
    broker_transport_options={"visibility_timeout": 5, "requeue_check_interval": 1},
    task_default_queue="shutdown-test",
    task_queues=[Queue("shutdown-test", expires=120)],
)


@app.task
def sync_task(name, log):
    redis = get_redis_connection()
    redis.rpush(log, name)
    while not redis.exists(f"{log}-released"):
        time.sleep(0.05)
    return name


@app.task
async def async_task(name, log):
    redis = get_redis_connection()
    redis.rpush(log, name)
    while not redis.exists(f"{log}-released"):
        await asyncio.sleep(0.05)
    return name


sync_task_acked_late = app.task(name="sync_task_acked_late", acks_late=True)(sync_task.run)
async_task_acked_late = app.task(name="async_task_acked_late", acks_late=True)(async_task.run)


@pytest.fixture
def start_worker():
    workers = []

    def start(*settings):
        options = ["--loop-concurrency", "1", "--sync-workers", "1", "-n", f"{uuid4().hex}@shutdown", "--", *settings]
        workers.append(subprocess.Popen([sys.executable, "-m", "celery", "-A", __name__, "worker", *options]))
        return workers[-1]

    yield start
    for worker in workers:
        worker.kill()
        worker.wait()


@pytest.fixture
def log():
    name = f"shutdown-{uuid4()}"
    yield name
    release(name)


def release(log):
    get_redis_connection().set(f"{log}-released", 1, ex=3600)


def runs(log):
    return [name.decode() for name in get_redis_connection().lrange(log, 0, -1)]


def send_three(task, log):
    result = group(task.s(name, log) for name in "abc").delay()
    deadline = time.monotonic() + TIMEOUT
    while not runs(log):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    time.sleep(1)
    return result


@pytest.mark.parametrize("task", [sync_task, async_task], ids=["sync", "async"])
def test_sigterm_lets_a_task_finish_and_leaves_the_waiting_ones_to_the_next_worker(start_worker, log, task):
    worker = start_worker()
    results = send_three(task, log)
    worker.send_signal(signal.SIGTERM)
    time.sleep(1)
    release(log)

    assert worker.wait(TIMEOUT) == 0
    assert results[0].get(timeout=TIMEOUT) == "a"
    assert runs(log) == ["a"]

    start_worker()
    assert results.get(timeout=TIMEOUT) == ["a", "b", "c"]
    assert sorted(runs(log)) == ["a", "b", "c"]


def test_an_async_task_that_was_acknowledged_early_fails_when_the_time_of_sigterm_is_over(start_worker, log):
    worker = start_worker("worker.warm_shutdown_timeout=1")
    results = send_three(async_task, log)
    worker.send_signal(signal.SIGTERM)

    assert worker.wait(TIMEOUT) == 0
    with pytest.raises(WorkerLostError):
        results[0].get(timeout=TIMEOUT)

    release(log)
    start_worker()
    assert [result.get(timeout=TIMEOUT) for result in results[1:]] == ["b", "c"]
    assert sorted(runs(log)) == ["a", "b", "c"]


@pytest.mark.parametrize(
    ("task", "signum"),
    [
        (async_task_acked_late, signal.SIGTERM),
        (async_task_acked_late, signal.SIGKILL),
        (sync_task_acked_late, signal.SIGKILL),
    ],
    ids=["async-SIGTERM", "async-SIGKILL", "sync-SIGKILL"],
)
def test_an_interrupted_acks_late_task_runs_again_in_the_next_worker(start_worker, log, task, signum):
    worker = start_worker("worker.warm_shutdown_timeout=1")
    results = send_three(task, log)
    worker.send_signal(signum)
    worker.wait(TIMEOUT)

    release(log)
    start_worker()
    assert results.get(timeout=TIMEOUT) == ["a", "b", "c"]
    assert sorted(runs(log)) == ["a", "a", "b", "c"]
