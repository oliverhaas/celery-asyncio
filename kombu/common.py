# Partially from Kombu by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/kombu
"""Common Utilities - Pure asyncio implementation."""

import asyncio
import os
import threading
import weakref
from itertools import count
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_OID, uuid3, uuid4, uuid5

from .entity import Exchange, Queue
from .log import get_logger
from .utils.awaiting import must_await
from .utils.uuid import uuid

if TYPE_CHECKING:
    from .connection import Connection
    from .transport.base import Channel

__all__ = (
    "Broadcast",
    "QoS",
    "eventloop",
    "maybe_declare",
    "uuid",
)

#: Prefetch count can't exceed short.
PREFETCH_COUNT_MAX = 0xFFFF

logger = get_logger(__name__)

_node_id = None
_node_id_lock = threading.Lock()


def get_node_id():
    global _node_id
    if _node_id is None:
        with _node_id_lock:
            if _node_id is None:
                _node_id = uuid4().int
    return _node_id


def generate_oid(node_id, process_id, thread_id, instance):
    ent = f"{node_id:x}-{process_id:x}-{thread_id:x}-{id(instance):x}"
    try:
        ret = str(uuid3(NAMESPACE_OID, ent))
    except ValueError:
        ret = str(uuid5(NAMESPACE_OID, ent))
    return ret


def oid_from(instance, threads=True):
    return generate_oid(
        get_node_id(),
        os.getpid(),
        threading.current_thread().ident if threads else 0,
        instance,
    )


class Broadcast(Queue):
    """Broadcast queue.

    Convenience class used to define broadcast queues.

    Every queue instance will have a unique name,
    and both the queue and exchange is configured with auto deletion.

    Arguments:
        name: This is used as the name of the exchange.
        queue: By default a unique id is used for the queue
            name for every consumer.  You can specify a custom
            queue name here.
        unique: Always create a unique queue
            even if a queue name is supplied.
        alias: The name for the routes of an app. By default that of the exchange.
        **kwargs: See Queue for additional keyword arguments.
    """

    def __init__(
        self,
        name: str | None = None,
        queue: str | None = None,
        unique: bool = False,
        auto_delete: bool = True,
        exchange: Exchange | None = None,
        alias: str | None = None,
        **kwargs: Any,
    ):
        if unique:
            queue = "{}.{}".format(queue or "bcast", uuid())
        else:
            queue = queue or f"bcast.{uuid()}"
        super().__init__(
            alias=alias or name,
            name=queue,
            auto_delete=auto_delete,
            exchange=(exchange if exchange is not None else Exchange(name or "", type="fanout")),
            **kwargs,
        )


#: What each channel has declared, for maybe_declare. Weak, so a channel that
#: is closed and dropped takes its record with it.
_declared_by_channel: weakref.WeakKeyDictionary[Any, set[tuple]] = weakref.WeakKeyDictionary()


def _declaration_key(entity: Exchange | Queue) -> tuple:
    """What a declaration of ``entity`` asks the broker for, as a hashable key.

    More than the name: a second queue of the same name bound under another
    routing key still has its binding to make.
    """
    if isinstance(entity, Queue):
        exchange = entity.exchange
        return (
            "queue",
            entity.name,
            entity._binding_keys,
            entity.durable,
            entity.exclusive,
            repr(entity.queue_arguments),
            repr(entity.binding_arguments),
            None if exchange is None else _declaration_key(exchange),
            frozenset(
                (B.exchange and _declaration_key(B.exchange), B.routing_key, repr(B.arguments)) for B in entity.bindings
            ),
        )
    return ("exchange", entity.name, entity.type, entity.durable, repr(entity.arguments))


def _declared_on(channel: Any) -> set[tuple] | None:
    """The declarations remembered for ``channel``, None if it cannot hold any."""
    try:
        declared = _declared_by_channel.get(channel)
        if declared is None:
            declared = _declared_by_channel[channel] = set()
    except TypeError:
        # Neither hashable nor weakly referenceable: nothing to remember it by.
        return None
    return declared


@must_await
async def maybe_declare(
    entity: Exchange | Queue,
    channel: Channel | Connection | None = None,
) -> bool:
    """Declare an exchange or a queue on a channel, unless the channel already has.

    The declaration is remembered per channel, as upstream remembers it per
    connection. A publisher declares its target queue before every send, and
    declaring again is a broker round trip that learns nothing: two on Redis,
    a queue.declare and a queue.bind on AMQP. A reconnect opens a new channel,
    which declares afresh. An entity the broker can drop on its own, see
    ``can_cache_declaration``, is declared every time.

    Args:
        entity: Exchange or Queue to declare.
        channel: Channel to use for declaration, by default the one that the entity is bound to.

    Returns:
        True if the entity was declared, False if the channel already had.
    """
    declared = None
    if isinstance(entity, (Exchange, Queue)):
        channel = await entity._open_channel(channel)
        if entity.can_cache_declaration:
            declared = _declared_on(channel)
    if declared is not None and _declaration_key(entity) in declared:
        return False

    await entity.declare(channel)
    if declared is not None:
        # After the declare: a queue declared without a name has one now.
        declared.add(_declaration_key(entity))
    return True


async def eventloop(
    conn: Connection,
    limit: int | None = None,
    timeout: float | None = None,
    ignore_timeouts: bool = False,
):
    """Async generator for draining events from connection.

    Best practice async generator wrapper around Connection.drain_events.

    Able to drain events forever, with a limit, and optionally ignoring
    timeout errors (a timeout of 1 is often used in environments where
    the socket can get "stuck", and is a best practice for Kombu consumers).

    Example:
        async def run(conn):
            async for _ in eventloop(conn, timeout=1, ignore_timeouts=True):
                pass  # loop forever

        # With a limit:
        async for _ in eventloop(conn, limit=10, timeout=1):
            pass

    Args:
        conn: Connection instance.
        limit: Maximum number of iterations.
        timeout: Timeout for each drain_events call.
        ignore_timeouts: If True, continue on timeout instead of raising.

    Yields:
        None after each successful drain.
    """
    for _i in range(limit) if limit else count():
        try:
            await conn.drain_events(timeout=timeout)
            yield
        except TimeoutError:
            if timeout is not None and not ignore_timeouts:
                raise
            yield


class QoS:
    """Thread safe increment/decrement of a channels prefetch_count.

    Arguments:
        callback: Async function to set new prefetch count.
        initial_value: Initial prefetch count value.
        max_prefetch: Maximum allowed prefetch count. If None (default),
            there is no upper limit. An initial value of 0 has none either.

    Example:
        >>> qos = QoS(channel.basic_qos, initial_prefetch_count=2)
        >>> await qos.update()  # set initial

        >>> qos.increment_eventually()
        >>> qos.decrement_eventually()

        >>> while True:
        ...     if qos.prev != qos.value:
        ...         await qos.update()
    """

    prev: int | None = None

    def __init__(
        self,
        callback,
        initial_value: int,
        max_prefetch: int | None = None,
    ):
        self.callback = callback
        self._mutex = threading.RLock()
        self.value = initial_value or 0
        self.max_prefetch = max_prefetch
        #: How far the count would be above max_prefetch. A decrement takes from this first,
        #: or as many decrements as increments would end below the initial value.
        self._above_max = 0
        self._cap()

    def increment_eventually(self, n: int = 1) -> int:
        """Increment the value, but do not update the channels QoS.

        Note:
            Call update() to apply changes. If max_prefetch is set,
            the value will not exceed this limit.
        """
        with self._mutex:
            if self.value:
                self.value += max(n, 0)
                self._cap()
        return self.value

    def _cap(self) -> None:
        if self.max_prefetch is not None and self.value > self.max_prefetch:
            self._above_max += self.value - self.max_prefetch
            self.value = self.max_prefetch

    def decrement_eventually(self, n: int = 1) -> int:
        """Decrement the value, but do not update the channels QoS.

        Note:
            Call update() to apply changes.
        """
        with self._mutex:
            if self.value:
                held_back = min(n, self._above_max)
                self._above_max -= held_back
                self.value = max(self.value - (n - held_back), 1)
        return self.value

    async def set(self, pcount: int) -> int:
        """Set channel prefetch_count setting."""
        if pcount != self.prev:
            new_value = pcount
            if pcount > PREFETCH_COUNT_MAX:
                logger.warning("QoS: Disabled: prefetch_count exceeds %r", PREFETCH_COUNT_MAX)
                new_value = 0
            logger.debug("basic.qos: prefetch_count->%s", new_value)
            result = self.callback(prefetch_count=new_value)
            if asyncio.iscoroutine(result):
                await result
            self.prev = pcount
        return pcount

    async def update(self) -> int:
        """Update prefetch count with current value."""
        with self._mutex:
            value = self.value
        return await self.set(value)
