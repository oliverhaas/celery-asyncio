"""What a worker does when RabbitMQ refuses, locks or takes away one of its queues."""

import asyncio
import logging
from contextlib import suppress
from uuid import uuid4

import pytest
from kombu import Connection, Queue
from kombu.common import Broadcast

from celery import Celery
from celery.contrib.testing.worker import start_worker
from celery.result import allow_join_result
from celery.utils.eventloop import default_loop_runner
from tests.integration.conftest import TEST_BACKEND, TEST_BROKER

pytestmark = [pytest.mark.amqp, pytest.mark.timeout(90)]


async def on_broker(function):
    async with Connection(TEST_BROKER) as connection:
        return await function(await connection.default_channel())


def run_on_broker(function):
    return default_loop_runner().run(on_broker(function))


@pytest.fixture
def app():
    name = f"worker-{uuid4().hex[:8]}"
    app = Celery(name, broker=TEST_BROKER, backend=TEST_BACKEND, set_as_current=False)
    app.conf.update(
        task_default_queue=name,
        task_queues=[Queue(name)],
        task_acks_late=True,
        worker_prefetch_multiplier=1,
    )
    yield app
    run_on_broker(lambda channel: channel.queue_delete(name))


@pytest.fixture
def runs():
    return []


@pytest.fixture
def job(app, runs):
    @app.task(name="job", shared=False)
    async def job(number, seconds=0):
        await asyncio.sleep(seconds)
        runs.append(number)
        return number

    return job


@pytest.fixture
def hostname(app):
    return f"{app.main}@localhost"


@pytest.fixture
def worker(app, job, hostname):
    with allow_join_result():
        yield start_worker(
            app,
            hostname=hostname,
            concurrency=2,
            loglevel=logging.getLogger().level,
            perform_ping_check=False,
        )


def test_a_queue_the_broker_refuses_is_an_error_reply_and_no_task_runs_twice(app, job, runs, worker, hostname):
    refused = f"{app.main}-refused"
    run_on_broker(lambda channel: channel.declare_queue(Queue(refused, queue_arguments={"x-max-priority": 5})))
    try:
        with worker:
            results = [job.delay(number, 1.5) for number in range(6)]
            assert results[0].get(timeout=30) == 0
            [reply] = app.control.add_consumer(refused, destination=[hostname], reply=True, timeout=5)
            assert "PRECONDITION_FAILED" in reply[hostname]["error"]
            assert [result.get(timeout=30) for result in results] == list(range(6))
            [active] = app.control.inspect([hostname], timeout=5).active_queues().values()
            assert [queue["name"] for queue in active] == [app.main]
    finally:
        run_on_broker(lambda channel: channel.queue_delete(refused))
    assert sorted(runs) == list(range(6))


def test_a_locked_control_queue_holds_up_no_task_and_is_taken_once_it_is_free(app, job, worker, hostname):
    control_queue = app.control.mailbox.get_queue(hostname)
    holder = Connection(TEST_BROKER)

    async def lock():
        await control_queue.declare(await holder.default_channel())

    async def ping_until_answered():
        replies = None
        while not replies:
            with suppress(*holder.connection_errors):
                replies = await app.control.aping([hostname], timeout=1)
        return replies

    default_loop_runner().run(lock())
    try:
        with worker:
            assert job.delay(1).get(timeout=30) == 1
            default_loop_runner().run(holder.close())
            replies = default_loop_runner().run(asyncio.wait_for(ping_until_answered(), 60))
            assert replies == [{hostname: {"ok": "pong"}}]
    finally:
        default_loop_runner().run(holder.close())


def test_a_broadcast_queue_outlives_a_task_with_a_countdown(app, job, worker):
    app.conf.task_queues = [*app.conf.task_queues, Broadcast(f"{app.main}-all")]
    with worker:
        assert job.apply_async((1,), countdown=1).get(timeout=30) == 1
        assert job.apply_async((2,), exchange=f"{app.main}-all").get(timeout=30) == 2


def test_a_queue_deleted_and_created_again_is_consumed_again(app, job, worker):
    async def replace(channel):
        await channel.queue_delete(app.main)
        await channel.declare_queue(Queue(app.main))

    with worker:
        assert job.delay(1).get(timeout=30) == 1
        run_on_broker(replace)
        assert job.delay(2).get(timeout=30) == 2
