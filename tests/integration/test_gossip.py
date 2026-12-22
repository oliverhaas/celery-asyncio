import json
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from celery import Celery, bootsteps
from kombu import Connection, Consumer, Producer, Queue
from tests.integration.conftest import TEST_BACKEND, TEST_BROKER
from tests.integration.tasks import get_redis_connection

app = Celery("gossip", broker=TEST_BROKER, backend=TEST_BACKEND, set_as_current=False)


def step_queue(hostname):
    return Queue(f"step.{hostname}", auto_delete=True)


class AliveWorkersStep(bootsteps.ConsumerStep):
    def __init__(self, c, **kwargs):
        self.c = c
        super().__init__(c, **kwargs)

    def get_consumers(self, channel):
        return [Consumer(channel, queues=[step_queue(self.c.hostname)], callbacks=[self.on_message], accept=["json"])]

    async def on_message(self, reply_to, message):
        alive = [worker.hostname for worker in self.c.gossip.state.alive_workers()]
        get_redis_connection().rpush(reply_to, json.dumps(alive))
        await message.ack()


app.steps["consumer"].add(AliveWorkersStep)


@pytest.fixture
def two_workers():
    hostnames = [f"{name}-{uuid4().hex[:8]}@gossip" for name in ("first", "second")]
    command = [sys.executable, "-m", "celery", "-A", __name__, "worker", "-c", "1", "-Q", "gossip-test", "-n"]
    workers = [subprocess.Popen([*command, hostname]) for hostname in hostnames]
    yield hostnames
    for worker in workers:
        worker.terminate()
    for worker in workers:
        try:
            worker.wait(timeout=30)
        finally:
            worker.kill()


async def test_a_consumer_step_gets_its_message_and_gossip_sees_the_other_worker(two_workers):
    first, second = two_workers
    queue = step_queue(first)
    reply_to = f"gossip-reply-{uuid4()}"
    alive = None
    deadline = time.monotonic() + 60
    async with Connection(TEST_BROKER) as connection:
        while alive != [second] and time.monotonic() < deadline:
            await Producer(connection).publish(reply_to, routing_key=queue.name, serializer="json", declare=[queue])
            if reply := get_redis_connection().blpop(reply_to, timeout=2):
                alive = json.loads(reply[1])

    assert alive == [second]
