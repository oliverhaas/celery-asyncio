import subprocess
import sys
import time
from uuid import uuid4

import pytest

from celery import Celery, group
from kombu import Queue
from tests.integration.conftest import TEST_BACKEND, TEST_BROKER
from tests.integration.tasks import get_redis_connection

WORKERS = 3
TIMEOUT = 60

app = Celery("quorum", broker=TEST_BROKER, backend=TEST_BACKEND, set_as_current=False)
app.conf.update(
    task_default_queue="quorum-test",
    task_queues=[Queue("quorum-test", queue_arguments={"x-queue-type": "quorum"}, expires=120)],
    task_acks_late=True,
    worker_prefetch_multiplier=1,
)


@app.task(bind=True)
def meet_the_other_workers(self, key):
    redis = get_redis_connection()
    redis.sadd(key, self.request.hostname)
    deadline = time.monotonic() + TIMEOUT
    while redis.scard(key) < WORKERS and time.monotonic() < deadline:
        time.sleep(0.05)
    return redis.scard(key)


@pytest.fixture
def workers():
    options = ["-c", "1", "--sync-workers", "1", "-n"]
    command = [sys.executable, "-m", "celery", "-A", __name__, "worker", *options]
    processes = [subprocess.Popen([*command, f"{uuid4().hex}@quorum"]) for _ in range(WORKERS)]
    yield
    for process in processes:
        process.kill()
        process.wait()


@pytest.mark.amqp
def test_workers_that_start_together_share_a_quorum_queue_task_by_task(workers):
    results = group([meet_the_other_workers.s(f"quorum-{uuid4()}")] * WORKERS).delay()

    assert results.get(timeout=2 * TIMEOUT) == [WORKERS] * WORKERS
