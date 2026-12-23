"""Pure asyncio PostgreSQL transport for Kombu, on psycopg 3.

A project that already runs PostgreSQL can use it as the broker and needs no
Redis, Valkey or RabbitMQ. Messages are rows: a worker claims a batch with
``FOR UPDATE SKIP LOCKED``, so any number of workers share a queue without
handing one message to two of them, and ``LISTEN/NOTIFY`` wakes idle workers
the moment something is published.

Features
========
* Type: PostgreSQL
* Supports Direct: Yes
* Supports Topic: Yes
* Supports Fanout: Yes (broadcasts, as remote control and ``inspect`` need)
* Supports Priority: Yes, 0-255, higher first as in RabbitMQ
* Supports Delayed delivery: Yes, a message with a distant ``eta`` waits in the table
* Supports TTL: Queue ``x-expires``

Connection String
=================
.. code-block::

    postgresql://[USER[:PASSWORD]@][HOST][:PORT][/DBNAME][?PARAMS]
    postgres://...
    postgresql+psycopg://...

The URL is a libpq connection URI, so ``sslmode`` and the other libpq
parameters work as query parameters. Several hosts work too, as in
``postgresql://db1:5432,db2:5432/app?target_session_attrs=read-write``.
TCP keepalives and ``tcp_user_timeout`` find a server that vanished within
about 30 seconds, unless the URL sets them.

Tables
======
The transport creates three tables on connect, unless ``create_tables`` is
False: ``<prefix>message`` holds the queued messages, ``<prefix>binding`` the
routes of direct and topic exchanges, and ``<prefix>broadcast`` the recent
fanout messages. A message row is ready when ``visible_at`` is NULL. A claimed
row carries the claiming channel in ``claimed_by`` and a visibility deadline
in ``visible_at``; a delayed row carries its ``eta`` there. A sweep makes due
rows ready again, so a message whose worker died comes back after the
visibility timeout.

Transport Options
=================
* ``table_prefix``: Prefix of the table names, at most 46 bytes (default: ``"kombu_"``)
* ``schema``: Schema for the tables (default: the connection's search path)
* ``unlogged``: Create the tables UNLOGGED: faster writes, but PostgreSQL
  empties them after a crash (default: False)
* ``create_tables``: Create the tables and indexes on connect (default: True)
* ``visibility_timeout``: Seconds before an unacknowledged message is
  delivered again (default: 300). A live channel extends the deadline of what
  it holds every third of that.
* ``requeue_check_interval``: Seconds between the sweeps that make due
  messages ready (default: 1, at most a third of ``visibility_timeout``).
  Delayed messages are made ready this much early and wait for their ``eta``
  in the worker.
* ``delayed_delivery_threshold``: A message whose ``eta`` is more than this
  many seconds away waits in the table until it is due. A nearer one goes to
  a worker at once, which holds it until its ``eta`` and lists it in
  ``inspect scheduled``, as with the other brokers (default: 60)
* ``polling_interval``: Longest wait between two looks at the queues while
  idle, in case a notification was missed (default: 2)
* ``delivery_limit``: How often a message may be delivered before it is
  dropped, a positive integer (default: 20, None for no limit)
* ``broadcast_ttl``: Seconds a fanout message is kept for a listener that
  reconnects (default: 60)
* ``synchronous_commit``: ``synchronous_commit`` for the transport's own
  connections, such as ``"off"``: a commit no longer waits for its WAL flush,
  which makes publishing and acking about ten times faster. A database crash
  can then lose the last fraction of a second of commits; the tables stay
  consistent. (default: None, the server's setting)
* ``pool_min_size``, ``pool_max_size``: Size of the connection pool, which each
  event loop that uses the transport has for itself (default: 1, 10)
* ``connect_timeout``: Seconds each host has to accept a connection, in whole
  seconds and at least 2 (default: 10)
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import uuid
from collections import deque
from functools import partial
from time import time
from typing import TYPE_CHECKING, Any, LiteralString, NamedTuple

from kombu.exceptions import ContentDisallowed, InconsistencyError
from kombu.log import get_logger
from kombu.message import Message
from kombu.utils.json import loads as json_loads

from .base import Channel as BaseChannel
from .base import Transport as BaseTransport
from .base import decode_envelope, delivery_info, topic_match

if TYPE_CHECKING:
    import psycopg.conninfo
    from psycopg import sql

    from kombu.utils import postgres as pg
else:
    try:
        import psycopg.conninfo
        from psycopg import sql

        from kombu.utils import postgres as pg
    except ImportError:
        psycopg = sql = pg = None

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from collections.abc import Set as AbstractSet

    from kombu.entity import Exchange, Queue

__all__ = ("Channel", "Transport")

logger = get_logger("kombu.transport.postgres")

MIN_PRIORITY = 0
MAX_PRIORITY = 255
DEFAULT_TABLE_PREFIX = "kombu_"
DEFAULT_VISIBILITY_TIMEOUT = 300.0
DEFAULT_REQUEUE_CHECK_INTERVAL = 1.0
DEFAULT_POLLING_INTERVAL = 2.0
DEFAULT_DELAYED_DELIVERY_THRESHOLD = 60.0
DEFAULT_DELIVERY_LIMIT: int | None = 20
DEFAULT_BROADCAST_TTL = 60.0
DEFAULT_CONNECT_TIMEOUT = 10.0
#: Most messages one claim takes.
MAX_CLAIM_BATCH = 100
#: Most acks one DELETE sends.
MAX_ACK_BATCH = 100
#: Fanout messages a channel keeps for a bound queue nobody consumes yet.
MAX_INBOX = 1000
#: Longest a ``drain_events`` that does not wait gives the server to answer.
READY_CLAIM_TIMEOUT = 5.0
#: Seconds between the sweeps that drop old broadcasts and expired bindings.
CLEANUP_INTERVAL = 60.0
#: Seconds the listener waits for a notification before it checks its connection.
LISTENER_CHECK_INTERVAL = 30.0
#: Longest wait before the listener reconnects after losing its connection.
MAX_RECONNECT_DELAY = 10.0
#: Longest identifier PostgreSQL keeps: table, index and LISTEN/NOTIFY channel names.
MAX_IDENTIFIER_LENGTH = 63


def _option_seconds(options: dict, name: str, default: float) -> float:
    value = options.get(name, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(f"{name} must be a number of seconds, got {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0 seconds, got {value!r}")
    return float(value)


def _channel_name(namespace: str, suffix: str) -> str:
    """A LISTEN/NOTIFY channel name for the tables in ``namespace``, hashed if too long."""
    name = f"{namespace}{suffix}"
    if len(name.encode()) <= MAX_IDENTIFIER_LENGTH:
        return name
    digest = hashlib.blake2b(name.encode(), digest_size=8).hexdigest()
    return f"kombu_{suffix}_{digest}"


def _message_meta(message: bytes) -> tuple[int, float | None]:
    """The priority and eta a published envelope asks for."""
    try:
        payload = json_loads(message)
    except ValueError, TypeError:
        return MIN_PRIORITY, None
    properties = payload.get("properties") if isinstance(payload, dict) else None
    if not isinstance(properties, dict):
        return MIN_PRIORITY, None
    try:
        priority = int(properties.get("priority") or MIN_PRIORITY)
    except ValueError, TypeError:
        priority = MIN_PRIORITY
    eta = properties.get("eta")
    try:
        eta = None if eta is None else float(eta)
    except ValueError, TypeError:
        eta = None
    return max(MIN_PRIORITY, min(MAX_PRIORITY, priority)), eta


def _consume_outcome(future: asyncio.Future) -> None:
    """Mark a future's exception as retrieved, whoever else reads it."""
    if not future.cancelled():
        future.exception()


class _Row(NamedTuple):
    """A claimed message row."""

    id: int
    queue: str
    payload: bytes
    delivery_count: int
    #: Whether the claim deleted the row, as nobody would ack it.
    deleted: bool


class _Delivery(NamedTuple):
    """A delivered message waiting for its ack: the row and which claim of it."""

    queue: str
    id: int
    delivery_count: int


class _Statements:
    """The SQL of one transport, with its table names filled in."""

    def __init__(self, schema: str | None, prefix: str, unlogged: bool) -> None:
        def table(name: str) -> Any:
            return sql.Identifier(schema, f"{prefix}{name}") if schema else sql.Identifier(f"{prefix}{name}")

        def index(name: str) -> Any:
            return sql.Identifier(f"{prefix}{name}")

        names = {
            "message": table("message"),
            "binding": table("binding"),
            "broadcast": table("broadcast"),
            "message_ready": index("message_ready"),
            "message_due": index("message_due"),
            "message_claimed": index("message_claimed"),
            "broadcast_created": index("broadcast_created"),
            "persistence": sql.SQL("UNLOGGED " if unlogged else ""),
        }

        def q(text: LiteralString) -> Any:
            return sql.SQL(text).format(**{key: value for key, value in names.items() if "{" + key + "}" in text})

        self.tables = [names["message"], names["binding"], names["broadcast"]]
        self.schema = [
            q(
                "CREATE {persistence}TABLE IF NOT EXISTS {message} ("
                " id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
                " queue text NOT NULL,"
                " payload bytea NOT NULL,"
                " priority smallint NOT NULL DEFAULT 0,"
                " visible_at timestamptz,"
                " claimed_by uuid,"
                " delivery_count integer NOT NULL DEFAULT 0,"
                " created_at timestamptz NOT NULL DEFAULT now())"
            ),
            q(
                "CREATE INDEX IF NOT EXISTS {message_ready} ON {message} (queue, priority DESC, id)"
                " WHERE visible_at IS NULL"
            ),
            q("CREATE INDEX IF NOT EXISTS {message_due} ON {message} (visible_at) WHERE visible_at IS NOT NULL"),
            q("CREATE INDEX IF NOT EXISTS {message_claimed} ON {message} (claimed_by) WHERE claimed_by IS NOT NULL"),
            q(
                "CREATE {persistence}TABLE IF NOT EXISTS {binding} ("
                " exchange text NOT NULL,"
                " routing_key text NOT NULL,"
                " queue text NOT NULL,"
                " expires_at timestamptz,"
                " PRIMARY KEY (exchange, routing_key, queue))"
            ),
            q(
                "CREATE {persistence}TABLE IF NOT EXISTS {broadcast} ("
                " id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,"
                " exchange text NOT NULL,"
                " payload bytea NOT NULL,"
                " created_at timestamptz NOT NULL DEFAULT now())"
            ),
            q("CREATE INDEX IF NOT EXISTS {broadcast_created} ON {broadcast} (created_at)"),
        ]

        # Publishing. Statements that make rows ready return their queues, whose
        # consumers are notified once that is committed.
        self.put = q(
            "INSERT INTO {message} (queue, payload, priority, visible_at)"
            " SELECT name, %(payload)s, %(priority)s, to_timestamp(%(eta)s) FROM unnest(%(queues)s::text[]) AS name"
            " RETURNING queue"
        )
        self.put_routed = q(
            "INSERT INTO {message} (queue, payload, priority, visible_at)"
            " SELECT b.queue, %(payload)s, %(priority)s, to_timestamp(%(eta)s) FROM {binding} b"
            " WHERE b.exchange = %(exchange)s AND b.routing_key = %(routing_key)s"
            " AND (b.expires_at IS NULL OR b.expires_at > now())"
            " RETURNING queue"
        )
        self.has_bindings = q(
            "SELECT EXISTS (SELECT 1 FROM {binding} WHERE exchange = %s AND (expires_at IS NULL OR expires_at > now()))"
        )
        self.bindings = q(
            "SELECT queue, routing_key FROM {binding}"
            " WHERE exchange = %s AND (expires_at IS NULL OR expires_at > now())"
        )
        # Notifies in the transaction: nobody looks for a broadcast whose notification got lost.
        self.broadcast = q(
            "WITH sent AS (INSERT INTO {broadcast} (exchange, payload) VALUES (%s, %s) RETURNING id, exchange)"
            " SELECT pg_notify(%s, id || ':' || exchange) FROM sent"
        )
        self.broadcast_by_id = q("SELECT payload FROM {broadcast} WHERE id = %s")
        self.broadcasts_since = q(
            "SELECT id, exchange, payload FROM {broadcast} WHERE exchange = ANY(%s) AND id > %s ORDER BY id"
        )
        self.last_broadcast = q("SELECT coalesce(max(id), 0) FROM {broadcast}")

        # Bindings.
        self.bind = q(
            "INSERT INTO {binding} (exchange, routing_key, queue, expires_at)"
            " VALUES (%s, %s, %s, now() + %s * interval '1 millisecond')"
            " ON CONFLICT (exchange, routing_key, queue) DO UPDATE SET expires_at = EXCLUDED.expires_at"
        )
        self.unbind = q("DELETE FROM {binding} WHERE exchange = %s AND routing_key = %s AND queue = %s")
        self.delete_exchange = q("DELETE FROM {binding} WHERE exchange = %s")

        # One index scan per queue, in the order given, skipping rows another
        # channel is claiming; the outer LIMIT stops once the first queues fill it.
        picked = q(
            "WITH picked AS ("
            " SELECT c.id FROM unnest(%(queues)s::text[]) AS q(name)"
            " CROSS JOIN LATERAL ("
            "  SELECT m.id FROM {message} m WHERE m.queue = q.name AND m.visible_at IS NULL"
            "  ORDER BY m.priority DESC, m.id LIMIT %(limit)s FOR UPDATE SKIP LOCKED) c"
            " LIMIT %(limit)s)"
        )
        self.claim = picked + q(
            " UPDATE {message} m"
            " SET visible_at = now() + %(visibility)s * interval '1 second',"
            " claimed_by = %(channel)s, delivery_count = m.delivery_count + 1"
            " FROM picked WHERE m.id = picked.id"
            " RETURNING m.id, m.queue, m.payload, m.delivery_count, m.priority"
        )
        self.claim_no_ack = picked + q(
            " DELETE FROM {message} m USING picked WHERE m.id = picked.id"
            " RETURNING m.id, m.queue, m.payload, m.delivery_count + 1, m.priority"
        )
        self.ack = q(
            "DELETE FROM {message} m USING unnest(%s::bigint[], %s::integer[]) AS d(id, delivery_count)"
            " WHERE m.id = d.id AND m.delivery_count = d.delivery_count"
        )
        # Puts rows back. %(undo)s is 1 for rows claimed but never handed to a
        # consumer, so their claim does not count as a delivery.
        self.requeue = q(
            "UPDATE {message} m SET visible_at = NULL, claimed_by = NULL,"
            " delivery_count = m.delivery_count - %(undo)s"
            " FROM unnest(%(ids)s::bigint[], %(counts)s::integer[]) AS d(id, delivery_count)"
            " WHERE m.id = d.id AND m.delivery_count = d.delivery_count AND m.claimed_by = %(owner)s"
            " RETURNING m.queue"
        )
        self.release = q(
            "UPDATE {message} SET visible_at = NULL, claimed_by = NULL WHERE claimed_by = %s RETURNING queue"
        )
        self.drop_over_limit = q("DELETE FROM {message} WHERE id = ANY(%s::bigint[]) AND claimed_by = %s")
        # Only the rows a channel still tracks: a row it lost track of times out.
        # It waits for no lock, or it would deadlock with an ack of the same rows.
        self.heartbeat = q(
            "WITH held AS ("
            " SELECT m.id FROM {message} m JOIN unnest(%s::bigint[], %s::uuid[]) AS h(id, owner)"
            " ON m.id = h.id AND m.claimed_by = h.owner"
            " FOR UPDATE OF m SKIP LOCKED)"
            " UPDATE {message} m SET visible_at = now() + %s * interval '1 second'"
            " FROM held WHERE m.id = held.id RETURNING m.id"
        )
        # Due rows: a lost claim (its deadline passed) and a delayed message
        # whose eta is within one check interval, as the sweep runs that often.
        self.promote = q(
            "WITH due AS ("
            " SELECT id FROM {message}"
            " WHERE visible_at <= now() + %s * interval '1 second'"
            " AND (claimed_by IS NULL OR visible_at <= now())"
            " ORDER BY visible_at LIMIT 1000 FOR UPDATE SKIP LOCKED)"
            " UPDATE {message} m SET visible_at = NULL, claimed_by = NULL FROM due WHERE m.id = due.id"
            " RETURNING m.queue"
        )

        # Queues. The condition on visible_at is always true: with it PostgreSQL
        # combines two partial indexes, where it would read the whole table.
        self.purge = q(
            "DELETE FROM {message}"
            " WHERE queue = %s AND (visible_at IS NULL OR visible_at IS NOT NULL) AND claimed_by IS NULL"
        )
        self.queue_has_messages = q(
            "SELECT EXISTS (SELECT 1 FROM {message}"
            " WHERE queue = %s AND (visible_at IS NULL OR visible_at IS NOT NULL))"
        )
        self.delete_queue_messages = q(
            "DELETE FROM {message} WHERE queue = %s AND (visible_at IS NULL OR visible_at IS NOT NULL)"
        )
        self.delete_queue_bindings = q("DELETE FROM {binding} WHERE queue = %s")

        # Cleanup.
        self.drop_old_broadcasts = q("DELETE FROM {broadcast} WHERE created_at < now() - %s * interval '1 second'")
        # Returns the queues that have no binding left.
        self.drop_expired_bindings = q(
            "WITH gone AS (DELETE FROM {binding} WHERE expires_at <= now() RETURNING queue)"
            " SELECT queue FROM gone EXCEPT SELECT queue FROM {binding} WHERE expires_at IS NULL OR expires_at > now()"
        )


class Channel(BaseChannel):
    """A channel of the PostgreSQL transport.

    Claims messages in batches into a buffer, hands them out one per
    ``drain_events`` call and deletes each row on its ack. Fanout messages
    arrive through the transport's listener and wait in an inbox.
    """

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self._sql = transport._sql
        self.channel_id = uuid.uuid4()
        self._closed = False
        self._delivery_tag_counter = 0

        # Consumer state: tag -> (queue, callback, no_ack)
        self._consumers: dict[str, tuple[str, Callable, bool]] = {}
        self.no_ack_consumers: set[str] | None = set()

        # Those of the connection, as what one channel declared the others can use.
        self._exchanges = transport.exchanges
        # Bindings this channel made in the table: (exchange, routing_key, queue) -> x-expires in ms.
        self._bindings: dict[tuple[str, str, str], int | None] = {}
        self._expires: dict[str, int] = {}
        self.auto_delete_queues: set[str] = set()
        # Fanout: queue -> exchange, and the messages that arrived for each queue.
        self._fanout_queues: dict[str, str] = {}
        self._inbox: dict[str, deque[bytes]] = {}

        # Claimed rows not handed out yet, delivered rows waiting for their ack.
        self._buffer: deque[_Row] = deque()
        self._delivered: dict[str, _Delivery] = {}
        self._fanout_tags: set[str] = set()
        self._prefetch_count = 0
        self._claim_task: asyncio.Task | None = None
        self._claim_size = 0
        self._has_claimed = False
        self._next_queue = 0
        self._claim_no_ack_next = False
        self._wakeup = asyncio.Event()
        self._ack_batch: tuple[list[_Delivery], asyncio.Future] | None = None
        self._ack_flushes: set[asyncio.Task] = set()

    # ---- helpers ----------------------------------------------------------

    def _next_delivery_tag(self) -> str:
        self._delivery_tag_counter += 1
        return f"{self.channel_id}.{self._delivery_tag_counter}"

    def wake(self) -> None:
        """Make a waiting ``drain_events`` look again."""
        self._wakeup.set()

    @property
    def consumed_queues(self) -> set[str]:
        return {queue for queue, _cb, _na in self._consumers.values()}

    @property
    def fanout_exchanges(self) -> set[str]:
        return set(self._fanout_queues.values())

    def held_rows(self) -> list[int]:
        return [entry.id for entry in self._delivered.values()] + [row.id for row in self._buffer]

    def _consumer_for(self, queue: str) -> tuple[Callable, bool] | None:
        for consumed, callback, no_ack in self._consumers.values():
            if consumed == queue:
                return callback, no_ack
        return None

    def _room(self) -> int:
        """How many rows the next claim may take."""
        if not self._prefetch_count:
            # No limit, but one at a time, so a channel that consumes little
            # does not sit on messages others could run.
            return 1
        held = len(self._delivered) + len(self._buffer) + self._claim_size
        return min(max(self._prefetch_count - held, 0), MAX_CLAIM_BATCH)

    async def _execute(self, query: Any, params: Any = None, **limits: float | None) -> list[tuple]:
        return await self._transport.fetch(query, params, **limits)

    # ---- exchanges and queues ---------------------------------------------

    async def declare_exchange(self, exchange: Exchange) -> None:
        self._exchanges[exchange.name] = {
            "type": exchange.type,
            "durable": exchange.durable,
            "auto_delete": exchange.auto_delete,
            "arguments": exchange.arguments,
        }

    async def exchange_delete(self, exchange: str) -> None:
        self._exchanges.pop(exchange, None)
        for queue in [queue for queue, bound in self._fanout_queues.items() if bound == exchange]:
            self._fanout_queues.pop(queue, None)
        self._bindings = {key: value for key, value in self._bindings.items() if key[0] != exchange}
        await self._execute(self._sql.delete_exchange, (exchange,))

    async def declare_queue(self, queue: Queue) -> str:
        name = queue.name or f"amq.gen-{uuid.uuid4()}"
        queue.name = name
        arguments = getattr(queue, "queue_arguments", None) or getattr(queue, "arguments", None) or {}
        expires = arguments.get("x-expires")
        if expires is None:
            self._expires.pop(name, None)
        else:
            self._expires[name] = int(expires)
        if getattr(queue, "auto_delete", False):
            self.auto_delete_queues.add(name)
        if queue.exchange:
            await self.queue_bind(queue=name, exchange=queue.exchange.name, routing_key=queue.routing_key)
        return name

    async def queue_bind(
        self,
        queue: str,
        exchange: str,
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        if self._exchanges.get(exchange, {}).get("type") == "fanout":
            self._fanout_queues[queue] = exchange
            self._inbox.setdefault(queue, deque(maxlen=MAX_INBOX))
            await self._transport.watch_broadcasts(exchange)
            return
        expires = self._expires.get(queue)
        self._bindings[(exchange, routing_key or "", queue)] = expires
        await self._execute(self._sql.bind, (exchange, routing_key or "", queue, expires))

    async def queue_unbind(
        self,
        queue: str,
        exchange: str,
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        if self._fanout_queues.get(queue) == exchange:
            self._fanout_queues.pop(queue, None)
            self._inbox.pop(queue, None)
            return
        self._bindings.pop((exchange, routing_key or "", queue), None)
        await self._execute(self._sql.unbind, (exchange, routing_key or "", queue))

    async def queue_purge(self, queue: str) -> int:
        inbox = self._inbox.get(queue)
        if inbox is not None:
            count = len(inbox)
            inbox.clear()
            return count
        async with self._transport.pool.connection(answer_timeout=None) as conn:
            cursor = await conn.execute(self._sql.purge, (queue,))
            return cursor.rowcount

    async def queue_delete(
        self,
        queue: str,
        if_unused: bool = False,
        if_empty: bool = False,
    ) -> int:
        if queue in self._fanout_queues:
            inbox = self._inbox.pop(queue, deque())
            if if_empty and inbox:
                self._inbox[queue] = inbox
                return 0
            self._fanout_queues.pop(queue, None)
            return len(inbox)
        # Deleting many messages takes long, but a channel that closes does not wait for it.
        answer_timeout = self._transport.connect_timeout if self._closed else None
        async with self._transport.pool.connection(answer_timeout=answer_timeout) as conn:
            if if_empty:
                cursor = await conn.execute(self._sql.queue_has_messages, (queue,))
                row = await cursor.fetchone()
                if row and row[0]:
                    return 0
            async with conn.transaction():
                # The bindings first, as in the sweep, or the two could deadlock.
                await conn.execute(self._sql.delete_queue_bindings, (queue,))
                cursor = await conn.execute(self._sql.delete_queue_messages, (queue,))
                count = cursor.rowcount
        self._bindings = {key: value for key, value in self._bindings.items() if key[2] != queue}
        self._expires.pop(queue, None)
        self.auto_delete_queues.discard(queue)
        return count

    # ---- publishing ---------------------------------------------------------

    async def publish(
        self,
        message: bytes,
        exchange: str,
        routing_key: str,
        **kwargs: Any,
    ) -> None:
        if isinstance(message, str):
            message = message.encode("utf-8")
        exchange = exchange or ""
        exchange_type = self._exchanges.get(exchange, {}).get("type", "direct")
        if exchange_type == "fanout":
            await self._execute(self._sql.broadcast, (exchange, message, self._transport.broadcast_channel))
            return

        priority, eta = _message_meta(message)
        if eta is not None and eta - time() <= self._transport.delayed_delivery_threshold:
            eta = None
        params = {
            "payload": message,
            "priority": priority,
            "eta": eta,
        }
        if not exchange:
            rows = await self._execute(self._sql.put, {**params, "queues": [routing_key]})
        elif exchange_type == "topic":
            bindings = await self._execute(self._sql.bindings, (exchange,))
            queues = sorted({queue for queue, pattern in bindings if topic_match(routing_key, pattern)})
            rows = await self._execute(self._sql.put, {**params, "queues": queues}) if queues else []
        else:
            rows = await self._execute(
                self._sql.put_routed,
                {**params, "exchange": exchange, "routing_key": routing_key},
            )
            if not rows:
                await self._check_bindings(exchange, routing_key)
        if eta is None:
            await self._transport.notify_queues(rows)

    async def _check_bindings(self, exchange: str, routing_key: str) -> None:
        """Raise when a message went nowhere because nothing declared the queues of ``exchange``."""
        [(has_bindings,)] = await self._execute(self._sql.has_bindings, (exchange,))
        if has_bindings:
            # Routed nowhere, as AMQP drops a message no binding matches.
            return
        if not self._exchanges.get(exchange, {}).get("durable", True):
            # A transient exchange empties by design once its consumer leaves,
            # as the pidbox reply exchanges do.
            logger.info(
                "Dropped message to transient exchange %r with routing key %r: it has no bindings.",
                exchange,
                routing_key,
            )
            return
        # A connection error, so Connection.ensure declares the queue and publishes again.
        raise InconsistencyError(f"Cannot route to {exchange}: no bindings declared.")

    # ---- consuming ----------------------------------------------------------

    async def basic_consume(
        self,
        queue: str,
        callback: Callable[..., Any],
        consumer_tag: str | None = None,
        no_ack: bool = False,
        arguments: dict | None = None,
    ) -> str:
        if consumer_tag is None:
            consumer_tag = str(uuid.uuid4())
        self._consumers[consumer_tag] = (queue, callback, no_ack)
        if no_ack and self.no_ack_consumers is not None:
            self.no_ack_consumers.add(consumer_tag)
        await self._transport.start_consuming()
        self.wake()
        return consumer_tag

    async def basic_cancel(self, consumer_tag: str) -> None:
        entry = self._consumers.pop(consumer_tag, None)
        if self.no_ack_consumers is not None:
            self.no_ack_consumers.discard(consumer_tag)
        if entry is None or entry[0] in self.consumed_queues:
            return
        # Nobody here reads the queue any more: give back what was claimed for it.
        rows = [row for row in self._buffer if row.queue == entry[0]]
        if rows:
            self._buffer = deque(row for row in self._buffer if row.queue != entry[0])
            await self._requeue([(row.id, row.delivery_count) for row in rows], delivered=False)

    async def basic_qos(self, prefetch_count: int = 0) -> None:
        self._prefetch_count = max(int(prefetch_count), 0)
        self.wake()

    async def drain_events(self, timeout: float | None = None) -> bool:
        """Deliver at most one message to one of this channel's consumers.

        ``timeout=0`` delivers what is ready without waiting; a positive
        timeout waits at most that long and None waits until a message
        arrives. Returns True if a message was delivered.

        A cancelled call loses nothing: a claim in progress finishes in its
        own task and its rows wait in the buffer for the next call.
        """
        loop = asyncio.get_running_loop()
        if timeout is not None and timeout <= 0:
            return await self._deliver_next(loop.time() + READY_CLAIM_TIMEOUT)
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            # Cleared before looking, so a wake-up during the look is not lost.
            self._wakeup.clear()
            if await self._deliver_next(deadline):
                return True
            wait = self._transport.polling_interval
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                wait = min(wait, remaining)
            try:
                async with asyncio.timeout(wait):
                    await self._wakeup.wait()
            except TimeoutError:
                if deadline is not None and loop.time() >= deadline:
                    return False

    async def _deliver_next(self, deadline: float | None) -> bool:
        if self._closed:
            return False
        if await self._deliver_buffered():
            return True
        if await self._deliver_broadcast():
            return True
        # A claim whose rows were all over the delivery limit claims again.
        while await self._claim(deadline):
            if await self._deliver_buffered():
                return True
        return False

    async def _deliver_buffered(self) -> bool:
        while self._buffer:
            row = self._buffer.popleft()
            consumer = self._consumer_for(row.queue)
            if consumer is None:
                await self._requeue([(row.id, row.delivery_count)], delivered=False)
                continue
            callback, no_ack = consumer
            tag = self._next_delivery_tag()
            message = self._create_message(tag, row.queue, row.payload, row.delivery_count)
            delivery = _Delivery(row.queue, row.id, row.delivery_count)
            if not no_ack:
                self._delivered[tag] = delivery
            elif not row.deleted:
                await self._delete_acked([delivery])
            await self._call(callback, message, tag)
            return True
        return False

    async def _deliver_broadcast(self) -> bool:
        for queue, inbox in self._inbox.items():
            if not inbox:
                continue
            consumer = self._consumer_for(queue)
            if consumer is None:
                continue
            callback, no_ack = consumer
            tag = self._next_delivery_tag()
            message = self._create_message(tag, queue, inbox.popleft(), 1)
            if not no_ack:
                self._fanout_tags.add(tag)
            await self._call(callback, message, tag)
            return True
        return False

    def _claims_to_try(self) -> list[tuple[list[str], bool]]:
        """The table queues to claim from, as (queues, no_ack) groups in the order to try them.

        Ack and no-ack queues take turns going first, and the queues in a group rotate, so none starves.
        """
        queues: dict[str, bool] = {}
        for queue, _cb, consumer_no_ack in self._consumers.values():
            if queue not in self._fanout_queues:
                # One consumer that acks is enough to keep the rows.
                queues[queue] = queues.get(queue, True) and consumer_no_ack
        ack = [queue for queue, all_no_ack in queues.items() if not all_no_ack]
        no_ack = [queue for queue, all_no_ack in queues.items() if all_no_ack]
        groups = [(ack, False), (no_ack, True)]
        if ack and no_ack:
            self._claim_no_ack_next = not self._claim_no_ack_next
            if self._claim_no_ack_next:
                groups.reverse()
        start = self._next_queue
        self._next_queue += 1
        return [
            (names[start % len(names) :] + names[: start % len(names)], is_no_ack)
            for names, is_no_ack in groups
            if names
        ]

    async def _claim(self, deadline: float | None) -> bool:
        task = self._claim_task
        if task is None:
            if self._closed:
                return False
            groups = self._claims_to_try()
            limit = self._room()
            if not groups or not limit:
                return False
            self._claim_size = limit
            task = self._claim_task = asyncio.ensure_future(self._claim_rows(groups, limit))
            task.add_done_callback(_consume_outcome)
        # On a server that does not answer the claim goes on without the caller.
        wait = None if deadline is None else max(deadline - asyncio.get_running_loop().time(), 0)
        done, _ = await asyncio.wait({task}, timeout=wait)
        if not done:
            return False
        if self._claim_task is task:
            self._claim_task = None
        return task.result()

    async def _claim_rows(self, groups: list[tuple[list[str], bool]], limit: int) -> bool:
        self._has_claimed = True
        rows: list[tuple] = []
        try:
            for queues, no_ack in groups:
                rows = await self._execute(
                    self._sql.claim_no_ack if no_ack else self._sql.claim,
                    {
                        "queues": queues,
                        # A no-ack claim deletes its rows. It takes one, as rows left
                        # in the buffer would be lost on cancel or close.
                        "limit": 1 if no_ack else limit,
                        "visibility": self._transport.visibility_timeout,
                        "channel": self.channel_id,
                    },
                )
                if rows:
                    break
        finally:
            self._claim_size = 0
        if not rows:
            return False
        order = {queue: index for index, queue in enumerate(queues)}
        rows.sort(key=lambda row: (order.get(row[1], 0), -row[4], row[0]))
        claimed = await self._drop_over_limit(
            [_Row(row[0], row[1], bytes(row[2]), row[3], no_ack) for row in rows], no_ack
        )
        if self._closed:
            if not no_ack:
                await self._requeue([(row.id, row.delivery_count) for row in claimed], delivered=False)
            return False
        self._buffer.extend(claimed)
        return True

    async def _drop_over_limit(self, claimed: list[_Row], no_ack: bool) -> list[_Row]:
        """Drop the claimed rows delivered more often than ``delivery_limit`` and return the rest."""
        limit = self._transport.delivery_limit
        if limit is None:
            return claimed
        over = [row for row in claimed if row.delivery_count > limit]
        if not over:
            return claimed
        if not no_ack:
            await self._execute(self._sql.drop_over_limit, ([row.id for row in over], self.channel_id))
        for row in over:
            logger.warning(
                "Dropped message %d from queue %r: delivered %d times, more than delivery_limit=%d.",
                row.id,
                row.queue,
                row.delivery_count - 1,
                limit,
            )
        return [row for row in claimed if row.delivery_count <= limit]

    async def _call(self, callback: Callable[..., Any], message: Message, tag: str) -> None:
        """Pass a message on. When that fails the caller gets the error, and the message stays unacknowledged."""
        try:
            body = message.decode()
        except ContentDisallowed:
            # Only the consumer knows what it accepts, and decodes it again.
            body = message.body
        except Exception:
            logger.warning("Could not decode message %s; passing the raw body.", tag, exc_info=True)
            body = message.body
        result = callback(body, message)
        if asyncio.iscoroutine(result):
            await result

    def _create_message(
        self,
        tag: str,
        queue: str,
        data: bytes,
        delivery_count: int,
        accept: AbstractSet[str] | None = None,
    ) -> Message:
        envelope = decode_envelope(data, queue)
        headers = envelope.headers
        if delivery_count > 1:
            headers["x-delivery-count"] = delivery_count - 1
        return Message(
            body=envelope.body,
            delivery_tag=tag,
            content_type=envelope.content_type,
            content_encoding=envelope.content_encoding,
            delivery_info=delivery_info(envelope, queue, redelivered=delivery_count > 1),
            properties=envelope.properties,
            headers=headers,
            accept=accept,
            channel=self,
        )

    async def get(
        self,
        queue: str,
        no_ack: bool = False,
        accept: AbstractSet[str] | None = None,
    ) -> Message | None:
        """Take one message without waiting, or None when the queue is empty."""
        inbox = self._inbox.get(queue)
        if inbox is not None:
            if not inbox:
                return None
            tag = self._next_delivery_tag()
            message = self._create_message(tag, queue, inbox.popleft(), 1, accept)
            if not no_ack:
                self._fanout_tags.add(tag)
            return message
        self._has_claimed = True
        while True:
            rows = await self._execute(
                self._sql.claim_no_ack if no_ack else self._sql.claim,
                {
                    "queues": [queue],
                    "limit": 1,
                    "visibility": self._transport.visibility_timeout,
                    "channel": self.channel_id,
                },
            )
            if not rows:
                return None
            row_id, _queue, payload, delivery_count, _priority = rows[0]
            if await self._drop_over_limit([_Row(row_id, queue, b"", delivery_count, no_ack)], no_ack):
                break
        tag = self._next_delivery_tag()
        message = self._create_message(tag, queue, bytes(payload), delivery_count, accept)
        if not no_ack:
            self._delivered[tag] = _Delivery(queue, row_id, delivery_count)
        return message

    # ---- ack / reject / recover ----------------------------------------------

    def _tags_up_to(self, delivery_tag: str) -> list[str]:
        if delivery_tag not in self._delivered and delivery_tag not in self._fanout_tags:
            return []
        tags = []
        for tag in self._delivered:
            tags.append(tag)
            if tag == delivery_tag:
                break
        return tags

    async def basic_ack(self, delivery_tag: str, multiple: bool = False) -> None:
        if delivery_tag in self._fanout_tags:
            self._fanout_tags.discard(delivery_tag)
            return
        tags = self._tags_up_to(delivery_tag) if multiple else [delivery_tag]
        deliveries = [entry for entry in (self._delivered.pop(tag, None) for tag in tags) if entry]
        if not deliveries:
            return
        self.wake()
        await self._delete_acked(deliveries)

    async def _delete_acked(self, deliveries: list[_Delivery]) -> None:
        """Delete acked rows, with the others acked in the same pass of the event loop.

        A worker running tasks side by side acks many messages at once, and one
        DELETE (one commit) for all of them is far cheaper than one each. Each
        caller still returns only once its own rows are gone, and sees the
        error if the batch failed.
        """
        batch = self._ack_batch
        if batch is None or len(batch[0]) >= MAX_ACK_BATCH:
            loop = asyncio.get_running_loop()
            done = loop.create_future()
            done.add_done_callback(_consume_outcome)
            batch = self._ack_batch = ([], done)
            # Not loop.create_task: an eager task would send the batch before anybody has joined it.
            flush = asyncio.Task(self._flush_acked(batch), loop=loop)
            self._ack_flushes.add(flush)
            flush.add_done_callback(partial(self._acked_flushed, batch))
        batch[0].extend(deliveries)
        # Shielded: a caller cancelled while waiting must not cancel the batch for the others in it.
        await asyncio.shield(batch[1])

    def _acked_flushed(self, batch: tuple[list[_Delivery], asyncio.Future], flush: asyncio.Task) -> None:
        self._ack_flushes.discard(flush)
        if self._ack_batch is batch:
            self._ack_batch = None
        if not batch[1].done():
            batch[1].cancel()

    async def _flush_acked(self, batch: tuple[list[_Delivery], asyncio.Future]) -> None:
        acked, done = batch
        if self._ack_batch is batch:
            self._ack_batch = None
        try:
            await self._execute(
                self._sql.ack,
                ([entry.id for entry in acked], [entry.delivery_count for entry in acked]),
            )
        except asyncio.CancelledError:
            done.cancel()
            raise
        except Exception as exc:
            done.set_exception(exc)
        else:
            done.set_result(None)

    async def basic_reject(self, delivery_tag: str, requeue: bool = True) -> None:
        if delivery_tag in self._fanout_tags:
            self._fanout_tags.discard(delivery_tag)
            return
        entry = self._delivered.pop(delivery_tag, None)
        if entry is None:
            return
        self.wake()
        if requeue:
            await self._requeue([(entry.id, entry.delivery_count)])
        else:
            await self._execute(self._sql.ack, ([entry.id], [entry.delivery_count]))

    async def _requeue(self, rows: Iterable[tuple[int, int]], *, delivered: bool = True) -> None:
        """Put claimed rows back; ``delivered=False`` for rows no consumer saw, so the claim does not count."""
        rows = list(rows)
        if not rows:
            return
        queues = await self._execute(
            self._sql.requeue,
            {
                "ids": [row[0] for row in rows],
                "counts": [row[1] for row in rows],
                "undo": 0 if delivered else 1,
                "owner": self.channel_id,
            },
            # A worker that stops waits for this, also when the server is gone.
            answer_timeout=self._transport.connect_timeout,
        )
        await self._transport.notify_queues(queues)

    async def basic_recover(self, requeue: bool = True) -> None:
        if not requeue:
            raise NotImplementedError("Does not support recover(requeue=False)")
        buffered = [(row.id, row.delivery_count) for row in self._buffer]
        self._buffer.clear()
        delivered = [(entry.id, entry.delivery_count) for entry in self._delivered.values()]
        self._delivered.clear()
        self._fanout_tags.clear()
        await self._requeue(buffered, delivered=False)
        await self._requeue(delivered)

    async def close(self) -> None:
        """Close the channel and put back every message it holds unacknowledged."""
        if self._closed:
            return
        self._closed = True
        self._transport.forget_channel(self)
        # The claim requeues its rows itself once it sees the channel closed.
        pending = {task for task in (self._claim_task, *self._ack_flushes) if task is not None}
        if pending:
            _, pending = await asyncio.wait(pending, timeout=self._transport.connect_timeout)
        self._consumers.clear()
        buffered = [(row.id, row.delivery_count) for row in self._buffer]
        self._buffer.clear()
        self._delivered.clear()
        self._fanout_tags.clear()
        self._inbox.clear()
        if not self._transport.is_connected:
            return
        if pending:
            # The visibility timeout brings the messages back.
            logger.warning("Channel %s closed without the PostgreSQL server, which does not answer.", self.channel_id)
            return
        if self._has_claimed:
            try:
                await self._requeue(buffered, delivered=False)
                queues = await self._execute(
                    self._sql.release, (self.channel_id,), answer_timeout=self._transport.connect_timeout
                )
                await self._transport.notify_queues(queues)
            except self._transport.connection_errors:
                logger.warning("Could not release the messages of channel %s on close.", self.channel_id, exc_info=True)
                return
        for queue in list(self.auto_delete_queues):
            try:
                await self.queue_delete(queue)
            except self._transport.connection_errors:
                logger.warning("Could not delete auto-delete queue %r.", queue, exc_info=True)

    def bindings_to_refresh(self) -> list[tuple[str, str, str, int]]:
        return [
            (exchange, routing_key, queue, expires)
            for (exchange, routing_key, queue), expires in self._bindings.items()
            if expires is not None
        ]

    def receive_broadcast(self, exchange: str, payload: bytes) -> None:
        for queue, bound in self._fanout_queues.items():
            if bound == exchange:
                inbox = self._inbox.setdefault(queue, deque(maxlen=MAX_INBOX))
                inbox.append(payload)
                if len(inbox) == MAX_INBOX - 1:
                    logger.warning(
                        "%d messages of exchange %r wait in queue %r; more will push out the oldest.",
                        len(inbox),
                        exchange,
                        queue,
                    )
        self.wake()


_Channel = Channel


class Transport(BaseTransport):
    """PostgreSQL transport: a connection pool for the channels, plus one
    listening connection and a sweep task once something consumes."""

    Channel = _Channel
    default_port = 5432
    connect_timeout_option = "connect_timeout"

    driver_type = "postgresql"
    driver_name = "psycopg"

    if pg is not None:
        connection_errors = BaseTransport.connection_errors + pg.CONNECTION_ERRORS
        channel_errors = BaseTransport.channel_errors + pg.CHANNEL_ERRORS

    def __init__(self, url: str = "postgresql://localhost/", **options: Any) -> None:
        if psycopg is None:
            raise ImportError(
                "The PostgreSQL transport needs psycopg 3: pip install 'celery-asyncio[postgres]'",
            )
        super().__init__(pg.normalize_url(url), **options)
        self._schema: str | None = options.get("schema")
        self._prefix: str = options.get("table_prefix", DEFAULT_TABLE_PREFIX)
        if self._schema and len(self._schema.encode()) > MAX_IDENTIFIER_LENGTH:
            raise ValueError(f"schema {self._schema!r} is longer than {MAX_IDENTIFIER_LENGTH} bytes")
        # PostgreSQL cuts longer names short, and two tables could end up with the same one.
        if len(f"{self._prefix}broadcast_created".encode()) > MAX_IDENTIFIER_LENGTH:
            raise ValueError(
                f"table_prefix {self._prefix!r} makes table names longer than {MAX_IDENTIFIER_LENGTH} bytes"
            )
        self._unlogged = bool(options.get("unlogged", False))
        self._create_tables = bool(options.get("create_tables", True))
        self.visibility_timeout = _option_seconds(options, "visibility_timeout", DEFAULT_VISIBILITY_TIMEOUT)
        # The sweep also sends the heartbeat, which must come every third of the visibility timeout.
        self.requeue_check_interval = min(
            _option_seconds(options, "requeue_check_interval", DEFAULT_REQUEUE_CHECK_INTERVAL),
            self.visibility_timeout / 3,
        )
        self.polling_interval = _option_seconds(options, "polling_interval", DEFAULT_POLLING_INTERVAL)
        self.delayed_delivery_threshold = max(
            _option_seconds(options, "delayed_delivery_threshold", DEFAULT_DELAYED_DELIVERY_THRESHOLD),
            self.requeue_check_interval,
        )
        self.broadcast_ttl = _option_seconds(options, "broadcast_ttl", DEFAULT_BROADCAST_TTL)
        self.connect_timeout = _option_seconds(options, "connect_timeout", DEFAULT_CONNECT_TIMEOUT)
        in_url = psycopg.conninfo.conninfo_to_dict(self._url)
        if "connect_timeout" in in_url:
            self.connect_timeout = psycopg.conninfo.timeout_from_conninfo(in_url)
        delivery_limit = options.get("delivery_limit", DEFAULT_DELIVERY_LIMIT)
        if delivery_limit is not None and (
            not isinstance(delivery_limit, int) or isinstance(delivery_limit, bool) or delivery_limit < 1
        ):
            raise ValueError(f"delivery_limit must be None or a positive integer, got {delivery_limit!r}")
        self.delivery_limit: int | None = delivery_limit
        self._synchronous_commit: str | None = options.get("synchronous_commit")
        self._pool_min_size = int(options.get("pool_min_size", 1))
        self._pool_max_size = int(options.get("pool_max_size", 10))

        namespace = f"{self._schema}.{self._prefix}" if self._schema else self._prefix
        # Channel names of LISTEN/NOTIFY are database-wide, so they carry the
        # table names: two prefixes in one database do not wake each other.
        self.queue_channel = _channel_name(namespace, "message")
        self.broadcast_channel = _channel_name(namespace, "broadcast")
        self._sql = _Statements(self._schema, self._prefix, self._unlogged)

        self._pool: Any = None
        self._channels: list[Channel] = []
        #: What the channels declared: exchange -> its type and arguments.
        self.exchanges: dict[str, dict] = {}
        self._connected = False
        self._closing = False
        self._lock = asyncio.Lock()
        self._listener_task: asyncio.Task | None = None
        self._sweep_task: asyncio.Task | None = None
        self.listening = False
        # Fanout: each watched exchange with the newest broadcast id at the start.
        # The recent ids keep a catch-up from delivering a broadcast twice.
        self._watched_exchanges: dict[str, int] = {}
        self._last_broadcast = 0
        self._seen_broadcasts: deque[int] = deque(maxlen=MAX_INBOX)

    @property
    def pool(self) -> Any:
        if self._pool is None:
            raise InconsistencyError("The PostgreSQL transport is not connected.")
        return self._pool

    async def connect(self) -> None:
        async with self._lock:
            if self._connected:
                return
            self._closing = False
            pool = pg.AsyncPool(
                self._url,
                connect_timeout=self.connect_timeout,
                synchronous_commit=self._synchronous_commit,
                min_size=self._pool_min_size,
                max_size=self._pool_max_size,
                name="kombu",
            )
            try:
                await pool.open()
                async with pool.connection(answer_timeout=None) as conn:
                    if self._create_tables:
                        await self._ensure_tables(conn)
            except BaseException:
                await pool.close()
                raise
            self._pool = pool
            self._connected = True

    async def _ensure_tables(self, conn: Any) -> None:
        cursor = await conn.execute(
            "SELECT bool_and(to_regclass(name) IS NOT NULL) FROM unnest(%s::text[]) AS name",
            ([table.as_string(conn) for table in self._sql.tables],),
        )
        row = await cursor.fetchone()
        if row and row[0]:
            return
        async with conn.transaction():
            # Several workers starting at once would race on CREATE TABLE IF NOT EXISTS.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (self._schema or self.queue_channel,))
            if self._schema:
                # CREATE SCHEMA IF NOT EXISTS needs CREATE on the database even when the schema exists.
                cursor = await conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (self._schema,))
                if await cursor.fetchone() is None:
                    await conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self._schema)))
            for statement in self._sql.schema:
                await conn.execute(statement)

    async def close(self) -> None:
        async with self._lock:
            self._closing = True
            closing = asyncio.ensure_future(self._close_channels())
            try:
                # One limit for all channels together, as a worker that stops may not have much time.
                silent_for = self._pool.silent_for() if self._pool is not None else 0
                done, _ = await asyncio.wait({closing}, timeout=max(self.connect_timeout - silent_for, 0))
                if not done:
                    logger.warning(
                        "Closed without the PostgreSQL server, which does not answer."
                        " Unacknowledged messages return after the visibility timeout."
                    )
            finally:
                # Also when a channel's close fails or is cancelled.
                self._connected = False
                pool, self._pool = self._pool, None
                if pool is not None:
                    await pool.close()
                tasks = [task for task in (self._listener_task, self._sweep_task) if task is not None]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                self._listener_task = self._sweep_task = None
                self.listening = False
                self._channels.clear()
            await closing

    async def _close_channels(self) -> None:
        for channel in list(self._channels):
            await channel.close()

    async def create_channel(self) -> _Channel:
        if not self._connected:
            await self.connect()
        channel = Channel(self)
        self._channels.append(channel)
        return channel

    def forget_channel(self, channel: _Channel) -> None:
        if channel in self._channels:
            self._channels.remove(channel)

    @property
    def is_connected(self) -> bool:
        return self._connected

    def driver_version(self) -> str:
        return psycopg.__version__

    # ---- listener and sweep ---------------------------------------------------

    async def start_consuming(self) -> None:
        """Start listening and sweeping, which only consumers need."""
        if self._closing:
            return
        if self._listener_task is None or self._listener_task.done():
            self._listener_task = asyncio.ensure_future(self._listen())
        if self._sweep_task is None or self._sweep_task.done():
            self._sweep_task = asyncio.ensure_future(self._sweep())

    async def watch_broadcasts(self, exchange: str) -> None:
        """Receive the fanout messages of ``exchange`` from now on."""
        if exchange in self._watched_exchanges:
            return
        rows = await self.fetch(self._sql.last_broadcast)
        newest = rows[0][0] if rows else 0
        if not self._watched_exchanges:
            self._last_broadcast = max(self._last_broadcast, newest)
        self._watched_exchanges[exchange] = newest
        await self.start_consuming()

    async def fetch(self, query: Any, params: Any = None, **limits: float | None) -> list[tuple]:
        """Run one statement and return its rows; ``limits`` go to :meth:`AsyncPool.connection`."""
        async with self.pool.connection(**limits) as conn:
            cursor = await conn.execute(query, params)
            return await cursor.fetchall() if cursor.description else []

    async def notify_queues(self, rows: Iterable[tuple[str]]) -> None:
        """Wake the consumers of the queues in ``rows``, which got ready messages."""
        # A notification that gets lost costs the polling interval.
        await self.pool.notify(self.queue_channel, {queue for (queue,) in rows})

    def _wake_queue(self, queue: str) -> None:
        for channel in self._channels:
            if queue in channel.consumed_queues:
                channel.wake()

    def _deliver_broadcast(self, broadcast_id: int, exchange: str, payload: bytes) -> None:
        if broadcast_id in self._seen_broadcasts or broadcast_id <= self._watched_exchanges.get(exchange, 0):
            return
        self._seen_broadcasts.append(broadcast_id)
        self._last_broadcast = max(self._last_broadcast, broadcast_id)
        for channel in self._channels:
            if exchange in channel.fanout_exchanges:
                channel.receive_broadcast(exchange, payload)

    async def _catch_up_broadcasts(self) -> None:
        if not self._watched_exchanges:
            return
        rows = await self.fetch(self._sql.broadcasts_since, (sorted(self._watched_exchanges), self._last_broadcast))
        for broadcast_id, exchange, payload in rows:
            self._deliver_broadcast(broadcast_id, exchange, bytes(payload))

    async def _on_notify(self, channel: str, payload: str) -> None:
        if channel == self.queue_channel:
            self._wake_queue(payload)
            return
        if channel != self.broadcast_channel:
            return
        raw_id, _sep, exchange = payload.partition(":")
        if exchange not in self._watched_exchanges:
            return
        rows = await self.fetch(self._sql.broadcast_by_id, (int(raw_id),))
        if rows:
            self._deliver_broadcast(int(raw_id), exchange, bytes(rows[0][0]))

    async def _listen(self) -> None:
        """Keep one connection listening, reconnecting with backoff when it drops."""
        delay = 0.5
        while not self._closing:
            conn = None
            try:
                conn = await pg.AsyncConnection.connect(
                    self._url, **pg.connection_options(self._url, self.connect_timeout)
                )
                with conn.answer_within(self.connect_timeout):
                    for name in (self.queue_channel, self.broadcast_channel):
                        await conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(name)))
                self.listening = True
                delay = 0.5
                # Whatever was published while nobody listened.
                for channel in self._channels:
                    channel.wake()
                await self._catch_up_broadcasts()
                while not self._closing:
                    async for notify in conn.notifies(timeout=LISTENER_CHECK_INTERVAL):
                        await self._on_notify(notify.channel, notify.payload)
                    # No notification for a while: make sure the connection is alive.
                    with conn.answer_within(self.connect_timeout):
                        await conn.execute("SELECT 1")
            except asyncio.CancelledError:
                raise
            except Exception:
                if not self._closing:
                    logger.warning(
                        "PostgreSQL listener lost its connection; reconnecting in %.1fs.", delay, exc_info=True
                    )
            finally:
                self.listening = False
                if conn is not None:
                    with contextlib.suppress(Exception):
                        await conn.close()
            if not self._closing:
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def _sweep(self) -> None:
        """Make due messages ready, keep claims and bindings alive, drop what expired."""
        loop = asyncio.get_running_loop()
        last_heartbeat = last_refresh = last_cleanup = loop.time()
        skipped: set[int] = set()
        while not self._closing:
            await asyncio.sleep(self.requeue_check_interval)
            now = loop.time()
            try:
                # Before the promote, which would take back a live channel's overdue claims.
                is_due = now - last_heartbeat >= self.visibility_timeout / 3
                held = [
                    (row_id, channel.channel_id)
                    for channel in self._channels
                    for row_id in channel.held_rows()
                    if is_due or row_id in skipped
                ]
                if held:
                    ids, owners = zip(*held, strict=True)
                    renewed = await self.fetch(self._sql.heartbeat, (list(ids), list(owners), self.visibility_timeout))
                    # Somebody has them locked. By the next heartbeat their claims could have lapsed.
                    skipped = set(ids) - {row_id for (row_id,) in renewed}
                if is_due:
                    last_heartbeat = now
                await self.notify_queues(await self.fetch(self._sql.promote, (self.requeue_check_interval,)))
                bindings = [b for channel in self._channels for b in channel.bindings_to_refresh()]
                if bindings and now - last_refresh >= min(b[3] for b in bindings) / 3000:
                    # An upsert: another worker's cleanup can have dropped a lapsed binding.
                    async with self.pool.connection() as conn:
                        for binding in bindings:
                            await conn.execute(self._sql.bind, binding)
                    last_refresh = now
                if now - last_cleanup >= CLEANUP_INTERVAL:
                    await self.fetch(self._sql.drop_old_broadcasts, (self.broadcast_ttl,), answer_timeout=None)
                    await self._drop_expired_queues()
                    last_cleanup = now
                if not self.listening:
                    # No notifications: look at the queues and broadcasts anyway.
                    for channel in self._channels:
                        channel.wake()
                    await self._catch_up_broadcasts()
            except asyncio.CancelledError:
                raise
            except Exception:
                if not self._closing:
                    logger.warning("PostgreSQL transport sweep failed; trying again.", exc_info=True)

    async def _drop_expired_queues(self) -> None:
        async with self.pool.connection(answer_timeout=None) as conn, conn.transaction():
            cursor = await conn.execute(self._sql.drop_expired_bindings)
            for (queue,) in await cursor.fetchall():
                await conn.execute(self._sql.delete_queue_messages, (queue,))
