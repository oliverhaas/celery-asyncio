# Partially from Kombu by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/kombu
"""Native delayed delivery: RabbitMQ holds a message until it is due.

A message passes through a chain of 28 exchanges, each with a queue that holds
it for a power of two of seconds. Its routing key starts with the 28 bits of
the countdown, which say for each queue whether to wait there. The names, the
arguments and the keys are those of kombu, so Celery 5.5 and later share the chain.
"""

import asyncio
import re
import weakref
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from kombu.common import _declaration_key
from kombu.entity import Exchange, Queue
from kombu.log import get_logger
from kombu.transport.base import topic_match

if TYPE_CHECKING:
    from kombu.connection import Connection
    from kombu.transport.base import Channel

__all__ = (
    "DelayedQueue",
    "bind_queue_to_native_delayed_delivery_exchange",
    "calculate_routing_key",
    "declare_native_delayed_delivery_exchanges_and_queues",
    "delayed_exchanges",
    "forget_delayed_queues",
    "level_name",
    "split_routing_key",
)

logger = get_logger(__name__)

MAX_NUMBER_OF_BITS_TO_USE = 28
MAX_LEVEL = MAX_NUMBER_OF_BITS_TO_USE - 1
CELERY_DELAYED_DELIVERY_EXCHANGE = "celery_delayed_delivery"
#: AMQP has no longer ones.
MAX_ROUTING_KEY_BYTES = 255

_delay_prefix_re = re.compile(rf"^(?:[01]\.){{{MAX_NUMBER_OF_BITS_TO_USE}}}")
#: Matches the bits. Kombu binds with `#.` instead, so that a queue for the key
#: `low` also gets what is sent to `tasks.low`, and the task runs twice.
_ANY_DELAY = "*." * MAX_NUMBER_OF_BITS_TO_USE


class _Declared:
    """What a channel has declared for delayed messages."""

    __slots__ = ("incomplete", "lock", "queues")

    def __init__(self) -> None:
        self.queues: set[tuple] = set()
        # Whether the broker has refused a message since, so that a level may be missing.
        self.incomplete = False
        # Held while the channel declares, by its publishers that all found nothing.
        self.lock = asyncio.Lock()


_declared: weakref.WeakKeyDictionary[Any, _Declared] = weakref.WeakKeyDictionary()


def level_name(level: int, prefix: str | None = None) -> str:
    """Return the name of the exchange and of the queue of a level."""
    if level < 0:
        raise ValueError("level must be a non-negative number")
    return f"{prefix}_celery_delayed_{level}" if prefix else f"celery_delayed_{level}"


def _delivery_exchange(prefix: str | None) -> str:
    return f"{prefix}_{CELERY_DELAYED_DELIVERY_EXCHANGE}" if prefix else CELERY_DELAYED_DELIVERY_EXCHANGE


async def declare_native_delayed_delivery_exchanges_and_queues(
    connection: Connection,
    queue_type: str,
    prefix: str | None = None,
) -> None:
    """Declare the exchanges and the queues that hold the messages, `queue_type` is classic or quorum.

    Raises what the broker answers if it refuses, unless all of them exist
    already: with the other queue type, for example, which works as well.
    """
    if queue_type not in ("classic", "quorum"):
        raise ValueError(f"queue_type must be either classic or quorum, not {queue_type!r}")
    async with await connection.channel() as channel:
        await _declare_levels(channel, queue_type, prefix)


async def _declare_levels(channel: Channel, queue_type: str, prefix: str | None = None) -> None:
    transport: Any = channel._transport  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    delivery = _delivery_exchange(prefix)
    queues: list[str] = []
    try:
        await _declare_each_level(channel, queue_type, prefix, queues)
        # Last, so that whoever finds this one finds the others too.
        await Exchange(delivery, type="topic").declare(channel)
        await channel.exchange_bind(delivery, level_name(0, prefix), f"{'*.' * MAX_LEVEL}0.#")
    except transport.refused_errors as exc:
        try:
            await Exchange(delivery, type="topic", passive=True).declare(channel)
        except transport.refused_errors:
            # No message is in levels that were never finished, and the queues
            # may be the last ones that the virtual host has room for.
            for name in queues:
                await channel.queue_delete(name)
            raise exc from None
        logger.info("Using the queues for delayed messages that exist, they cannot be declared again: %r", exc)


async def _declare_each_level(channel: Channel, queue_type: str, prefix: str | None, queues: list[str]) -> None:
    next_name = _delivery_exchange(prefix)
    for level in range(MAX_NUMBER_OF_BITS_TO_USE):
        name = level_name(level, prefix)
        queue_arguments: dict[str, Any] = {
            "x-queue-type": queue_type,
            "x-overflow": "reject-publish",
            "x-message-ttl": 2**level * 1000,
            "x-dead-letter-exchange": next_name,
        }
        if queue_type == "quorum":
            queue_arguments["x-dead-letter-strategy"] = "at-least-once"
        higher_bits = "*." * (MAX_LEVEL - level)
        # The queue first, which may be refused: an exchange without one drops the messages.
        await Queue(name, queue_arguments=queue_arguments).declare(channel)
        queues.append(name)
        await Exchange(name, type="topic").declare(channel)
        await channel.queue_bind(name, name, f"{higher_bits}1.#")
        if level:
            await channel.exchange_bind(next_name, name, f"{higher_bits}0.#")
        next_name = name


def calculate_routing_key(countdown: int, routing_key: str, exchange: str | None = None) -> str:
    """Return the key that has the first level hold a message for `countdown` seconds.

    With the `exchange` that the message is for, no other one gets it that has
    a queue for the same key. The workers of Celery 5.x accept both forms.
    """
    if countdown < 1:
        raise ValueError("countdown must be a positive number")
    if not routing_key:
        raise ValueError("routing_key must be non-empty")
    # A task that is retried may still have the bits of its last delivery.
    routing_key = _delay_prefix_re.sub("", routing_key)
    if exchange is not None:
        routing_key = _exchange_word(exchange) + routing_key
    bits = f"{min(countdown, 2**MAX_NUMBER_OF_BITS_TO_USE - 1):0{MAX_NUMBER_OF_BITS_TO_USE}b}"
    return f"{'.'.join(bits)}.{routing_key}"


def _exchange_word(exchange: str) -> str:
    # The length tells where the name ends, which may have dots.
    return f"exchange:{len(exchange)}:{exchange}."


def split_routing_key(routing_key: str) -> tuple[str | None, str]:
    """Return the exchange, if the key names it, and the key that a delayed message was sent with."""
    routing_key = _delay_prefix_re.sub("", routing_key)
    if match := re.match(r"exchange:(\d+):", routing_key):
        start, end = match.end(), match.end() + int(match[1])
        if routing_key[end : end + 1] == ".":
            return routing_key[start:end], routing_key[end + 1 :]
    return None, routing_key


def _delayed_bindings(queue: Queue) -> list[tuple[Exchange, str, dict | None]]:
    """Return the exchange, the key and the arguments of each binding that delayed messages can come through."""
    entries = [(queue.exchange, queue.routing_key, queue.binding_arguments)]
    entries.extend((entry.exchange, entry.routing_key, entry.arguments) for entry in getattr(queue, "bindings", ()))
    # A direct exchange compares the whole key, and the bits are part of it.
    return [
        (exchange, routing_key or "", arguments)
        for exchange, routing_key, arguments in entries
        if exchange and exchange.name and exchange.type != "direct"
    ]


def delayed_exchanges(queue: Queue, routing_key: str) -> list[str]:
    """Return the exchanges through which the queue gets a delayed message with this key."""
    return [
        exchange.name
        for exchange, pattern, _arguments in _delayed_bindings(queue)
        if exchange.type == "fanout" or (exchange.type == "topic" and topic_match(routing_key, pattern))
    ]


async def bind_queue_to_native_delayed_delivery_exchange(
    connection: Connection,
    queue: Queue,
    prefix: str | None = None,
) -> None:
    """Have a queue get its messages when they are due, from our clients and from those of Celery 5.x.

    Not through a direct exchange: a client sends no delayed messages to one.
    """
    async with await connection.channel() as channel:
        await _bind_queue(channel, queue, prefix)


async def _bind_queue(channel: Channel, queue: Queue, prefix: str | None = None) -> None:
    for exchange, pattern, arguments in _delayed_bindings(queue):
        uses_key = exchange.type not in ("fanout", "headers")
        own_pattern = _exchange_word(exchange.name) + (pattern if uses_key else "#")
        for routing_key in (_ANY_DELAY + pattern, _ANY_DELAY + own_pattern):
            if len(routing_key.encode()) > MAX_ROUTING_KEY_BYTES:
                continue  # then no message can have it either
            await channel.exchange_bind(exchange.name, _delivery_exchange(prefix), routing_key)
            if uses_key:
                await channel.queue_bind(queue.name, exchange.name, routing_key, arguments)


class DelayedQueue:
    """What to declare before a delayed message is sent for `queue`: also without a worker none is lost.

    The queue itself has to be declared before.
    """

    def __init__(self, queue: Queue, queue_type: str):
        self.queue = queue
        self.queue_type = queue_type

    def __repr__(self) -> str:
        return f"<{type(self).__name__}: {self.queue!r}>"

    async def declare(self, channel: Channel) -> None:
        """Bind the queue, once per channel, and declare the levels if they are missing.

        Raises what the broker answers if it refuses: then no message may be sent.
        """
        declared = _declared.setdefault(channel, _Declared())
        key = _declaration_key(self.queue)
        if key in declared.queues:
            return
        async with declared.lock:
            if key in declared.queues:
                return
            transport: Any = channel._transport  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            complete = False
            with suppress(transport.refused_errors):
                # Also when a level is missing: it fails at once on a channel that is closed by now.
                await Exchange(level_name(MAX_LEVEL), type="topic", passive=True).declare(channel)
                await _bind_queue(channel, self.queue)
                complete = not declared.incomplete
            if not complete:
                # On its own channel: this one would declare all of it again on each reconnect.
                async with await transport.create_channel() as own_channel:
                    await _declare_levels(own_channel, self.queue_type)
                await _bind_queue(channel, self.queue)
                declared.incomplete = False
            declared.queues.add(key)


def forget_delayed_queues(channel: Channel) -> bool:
    """Have the next delayed message declare the levels again, after the broker refused one.

    Somebody may have deleted them. Returns False if the channel could never
    declare them, so that another try is of no use.
    """
    declared = _declared.get(channel)
    if declared is None or not (declared.queues or declared.incomplete):
        return False
    declared.queues.clear()
    declared.incomplete = True
    return True
