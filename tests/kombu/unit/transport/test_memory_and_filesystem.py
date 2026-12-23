"""What the two transports without a server have in common."""

import asyncio

import pytest

from kombu import Connection, Exchange
from kombu.utils.json import dumps as json_dumps


def envelope(body: str) -> bytes:
    return json_dumps({"body": body, "content-type": "text/plain", "content-encoding": "utf-8"}).encode()


@pytest.fixture(params=["memory", "filesystem"])
async def channel(request, tmp_path):
    folders = {name: str(tmp_path) for name in ("data_folder_in", "data_folder_out")}
    folders["control_folder"] = str(tmp_path / "control")
    options = folders if request.param == "filesystem" else {}
    async with Connection(f"{request.param}://", transport_options=options) as conn:
        yield await conn.default_channel()


@pytest.mark.parametrize("exchange_type", ["fanout", "topic"])
async def test_a_queue_with_two_matching_bindings_gets_one_copy(channel, exchange_type):
    await channel.declare_exchange(Exchange("two.ex", type=exchange_type))
    await channel.queue_bind("q", "two.ex", "a.*")
    await channel.queue_bind("q", "two.ex", "#.b")

    await channel.publish(envelope("hi"), "two.ex", "a.b")

    assert (await channel.get("q")).body == b"hi"
    assert await channel.get("q") is None


async def test_a_binding_without_a_routing_key_takes_the_messages_without_one(channel):
    await channel.declare_exchange(Exchange("ex", type="direct"))
    await channel.queue_bind("q", "ex")

    for key in ("q", ""):
        await channel.publish(envelope(f"key {key!r}"), "ex", key)

    assert (await channel.get("q")).body == b"key ''"
    assert await channel.get("q") is None


async def test_recover_without_requeue_is_refused(channel):
    await channel.publish(envelope("hi"), "", "q")
    message = await channel.get("q")

    with pytest.raises(NotImplementedError):
        await channel.basic_recover(requeue=False)

    await message.requeue()
    assert await channel.get("q") is not None


async def test_recover_requeues_everything_outstanding(channel):
    await channel.publish(envelope("one"), "", "q")
    await channel.publish(envelope("two"), "", "q")
    await channel.get("q")
    await channel.get("q")

    await channel.basic_recover(requeue=True)

    assert (await channel.get("q")).body == b"one"
    assert (await channel.get("q")).body == b"two"


async def test_the_prefetch_count_limits_the_unacknowledged_messages(channel):
    for body in ("one", "two", "three"):
        await channel.publish(envelope(body), "", "q")
    received = []
    await channel.basic_qos(prefetch_count=1)
    await channel.basic_consume("q", lambda body, message: received.append(message))

    assert await channel.drain_events(timeout=0)
    assert not await channel.drain_events(timeout=0)

    waiting = asyncio.create_task(channel.drain_events(timeout=5))
    await asyncio.sleep(0.01)
    await received[0].ack()
    assert await asyncio.wait_for(waiting, 0.5)
    assert [message.body for message in received] == [b"one", b"two"]


async def test_the_prefetch_count_does_not_hold_back_a_consumer_that_does_not_acknowledge(channel):
    for queue in ("acks", "no_ack", "no_ack"):
        await channel.publish(envelope("hi"), "", queue)
    received = []
    await channel.basic_qos(prefetch_count=1)
    await channel.basic_consume("acks", lambda body, message: received.append("acks"))
    await channel.basic_consume("no_ack", lambda body, message: received.append("no_ack"), no_ack=True)

    while await channel.drain_events(timeout=0):
        pass

    assert received == ["acks", "no_ack", "no_ack"]
