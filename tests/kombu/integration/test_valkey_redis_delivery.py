"""What a consumer gets from Valkey/Redis, seen through the public API."""

import os
import uuid

import pytest

from kombu import Connection, Consumer, Producer, Queue
from kombu.transport.valkey_redis import DEFAULT_DELIVERY_LIMIT

pytestmark = pytest.mark.asyncio(loop_scope="function")

REDIS_URL = os.environ.get("KOMBU_TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.fixture
def queue_name():
    return f"test_delivery_{uuid.uuid4().hex}"


async def test_the_highest_priority_of_all_queues_comes_first(queue_name):
    queues = [Queue(f"{queue_name}_{suffix}", expires=60) for suffix in "ab"]
    received = []
    async with Connection(REDIS_URL) as conn:
        producer = Producer(conn)
        for priority, queue in ((1, queues[0]), (0, queues[1]), (9, queues[1]), (5, queues[0]), (7, queues[1])):
            await producer.publish(priority, routing_key=queue.name, priority=priority, declare=[queue])

        async def on_message(message):
            received.append(message.payload)
            await message.ack()

        async with Consumer(conn, queues=queues, on_message=on_message):
            while len(received) < 5:
                await conn.drain_events(timeout=5)

    assert received == [9, 7, 5, 1, 0]


async def test_without_a_delivery_limit_a_message_keeps_coming_back(queue_name):
    queue = Queue(queue_name, expires=60)
    async with Connection(REDIS_URL, transport_options={"delivery_limit": None}) as conn:
        channel = await conn.channel()
        await Producer(conn).publish("again", routing_key=queue_name, declare=[queue])

        for _ in range(DEFAULT_DELIVERY_LIMIT + 1):
            message = await channel.get(queue_name, no_ack=False)
            await message.reject(requeue=True)
        message = await channel.get(queue_name, no_ack=False)
        await message.ack()

    assert message.headers["x-delivery-count"] == DEFAULT_DELIVERY_LIMIT + 1


async def test_without_a_delivery_limit_an_abandoned_message_comes_back(queue_name):
    queue = Queue(queue_name, expires=60)
    received = []
    options = {"delivery_limit": None, "requeue_check_interval": 1}
    async with Connection(REDIS_URL) as conn, Connection(REDIS_URL, transport_options=options) as other_conn:
        channel = await conn.channel()
        await Producer(conn).publish("abandoned", routing_key=queue_name, declare=[queue])
        abandoned = await channel.get(queue_name, no_ack=False)
        await channel.client.zadd(channel._messages_index_key(queue_name), {abandoned.delivery_tag: 0})

        async def on_message(message):
            received.append(message.payload)
            await message.ack()

        async with Consumer(other_conn, queues=[queue], on_message=on_message):
            while not received:
                await other_conn.drain_events(timeout=10)

    assert received == ["abandoned"]
