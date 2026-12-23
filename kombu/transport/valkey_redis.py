"""Pure asyncio Valkey/Redis transport with priority queues, Streams fanout, and delayed delivery.

This transport uses valkey.asyncio or redis.asyncio for all operations and provides:
1. BZMPOP + sorted sets for regular queues, with full 0-255 priority support
2. Streams for fanout exchanges, reliable rather than lossy like PUB/SUB
3. Native delayed delivery, with the delay part of the sorted set scoring
4. Per-message hash storage for reliability and visibility tracking
5. Global key prefixing for multi-tenant setups
6. FAST/SLOW consume mode: atomic Lua script with a BZMPOP fallback
7. Atomic publish and ack: one Lua script each, a publish that is sent twice counts once
8. Delivery count tracking for delivery_limit enforcement

Supports both valkey-py and redis-py client libraries. The URL scheme selects the
preferred library (with automatic fallback if only one is installed):

- ``valkey://`` / ``valkeys://`` → prefer valkey-py, fallback redis-py
- ``redis://`` / ``rediss://`` → prefer redis-py, fallback valkey-py

Requires Valkey 7.2+ or Redis 7.0+ for BZMPOP support.

Connection String
=================
.. code-block::

    valkey://[USER:PASSWORD@]ADDRESS[:PORT][/DB]
    valkeys://[USER:PASSWORD@]ADDRESS[:PORT][/DB]
    redis://[USER:PASSWORD@]ADDRESS[:PORT][/DB]
    rediss://[USER:PASSWORD@]ADDRESS[:PORT][/DB]
    redis+socket://[USER:PASSWORD@]/PATH[?virtual_host=DB]
    valkey+socket://[USER:PASSWORD@]/PATH[?virtual_host=DB]

``valkeys://`` and ``rediss://`` check the certificate of the server and that it is for
ADDRESS. ``?ssl_check_hostname=false`` turns off only the second check, for a server whose
certificate has another name. Sentinel URLs are not supported.

Transport Options
=================
* ``global_keyprefix``: Global prefix for all keys (multi-tenant)
* ``visibility_timeout``: Seconds before unacked messages are restored (default: 300)
* ``requeue_check_interval``: Longest pause in seconds between two sweeps that restore
  timed-out and delayed messages (default: 60). A sweep runs as soon as the next message is
  due, so this is no lower limit for either. A message with a longer delay than this waits in
  the database, one with a shorter delay goes to a consumer at once, which has to hold it.
  Use the same value for producers and consumers.
* ``queue_expires``: Fallback ``x-expires`` in seconds for queues declared without one,
  which also puts the same TTL on fanout streams (default: None, queues live until deleted).
  The messages of a queue that expired go away after twice that time and a week
* ``message_ttl``: TTL for per-message hashes in seconds (-1 = no TTL). It starts at the eta
  of a message that waits for one in the database
* ``stream_maxlen``: Maximum stream length for fanout streams (default: 10000)
* ``fanout_prefix``: Prefix for fanout stream keys (default: '/{db}.')
* ``delivery_limit``: Max times a message may be delivered before it is dropped, as in
  RabbitMQ's quorum-queue ``delivery-limit`` policy (default: 20, None = no limit)
* ``block_timeout``: Server-side BZMPOP/XREAD BLOCK duration per consumer iteration in seconds (default: 10)
* ``credential_provider``: A CredentialProvider instance or dotted import path
* ``socket_timeout``: Socket timeout in seconds
* ``socket_connect_timeout``: Socket connection timeout in seconds
* ``health_check_interval``: Health check interval for connections
* ``max_connections``: Maximum connections of each of the two pools (default: 100). A
  command that finds them all busy waits for one.

Other options go to the client library if it knows them. The rest, such as ``priority_steps``,
``sep``, ``queue_order_strategy`` and ``fanout_patterns`` of kombu, only cause a warning.

Binding lifetime
================
``_kombu.binding.{exchange}`` is a sorted set scored with the unix time each binding goes
stale, which is ``x-expires`` after its last refresh (at least ``MIN_BINDING_LIFETIME``).
A queue without ``x-expires`` is scored ``+inf`` and its binding only ever goes away on an
explicit unbind. Declaring, refreshing and publishing all rescore; the publish path drops
whatever has aged out, so cleanup rides the read path and nothing has to sweep. A channel
declares each queue once, so a publish that misses a binding its channel declared binds it
again. The key is a sorted set rather than the set kombu's own Redis transport writes, so
the two can no longer share it; the first bind converts an inherited set in place.
"""

import asyncio
import inspect
import math
import re
import uuid
from collections import deque
from contextlib import suppress
from contextvars import ContextVar
from functools import cache, partial
from pathlib import Path
from ssl import CERT_NONE
from time import monotonic, time
from typing import TYPE_CHECKING, Any, NamedTuple

from kombu.exceptions import ConnectionError, ContentDisallowed, InconsistencyError, OperationalError
from kombu.log import get_logger
from kombu.message import Message
from kombu.transport._valkey_redis_compat import (
    client_cert_reqs,
    follow_token_rotation,
    get_all_channel_errors,
    get_all_connection_errors,
    normalize_url,
    resolve_async_lib,
    resolve_lib,
)
from kombu.transport.base import Transport as BaseTransport
from kombu.transport.base import decode_envelope, delivery_info, topic_match
from kombu.utils.json import dumps as json_dumps
from kombu.utils.json import loads as json_loads
from kombu.utils.url import maybe_sanitize_url, url_to_parts

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from collections.abc import Set as AbstractSet

    from kombu.entity import Exchange, Queue

__all__ = ("Channel", "Transport")

logger = get_logger("kombu.transport.valkey_redis")

#: The task that runs a consumer's callback, seen by whatever the callback starts.
_delivering_task: ContextVar[asyncio.Task | None] = ContextVar("delivering_task", default=None)


class IterationOutcome(NamedTuple):
    """What the consumer iterations that finished in one wait produced."""

    delivered: bool = False
    #: Whether one ran to completion with nothing to deliver; only then is
    #: another worth starting, a failed or cancelled one returns to the caller.
    exhausted: bool = False


class LostClaim(NamedTuple):
    """A claim whose answer never came, so that nobody knows whether Redis has done it."""

    #: The key where the script notes what it took, and the id it notes there.
    note: str
    claim_id: str
    #: The key, the score and the tag of what BZMPOP had popped for it.
    popped: tuple[str, float, str] | None
    #: Monotonic time from which on the visibility timeout may have restored the messages.
    until: float


class SweepStats(NamedTuple):
    """What one requeue sweep did, summed over the queues it visited."""

    enqueued: int = 0
    dropped: int = 0
    redelivered: int = 0
    orphaned: int = 0


# ---------------------------------------------------------------------------
# Constants (ported from celery-redis-plus constants.py)
# ---------------------------------------------------------------------------

QUEUE_KEY_PREFIX = "queue:"
MESSAGE_KEY_PREFIX = "message:"
MESSAGES_INDEX_PREFIX = "messages_index:"
MESSAGES_RENEWED_PREFIX = "messages_renewed:"
BINDING_KEY_PREFIX = "_kombu.binding."
# An application can have keys of its own in this database, so a new one starts with `_kombu.`.
QUEUE_CONSUMERS_PREFIX = "_kombu.queue_consumers."
LAST_CLAIM_PREFIX = "_kombu.last_claim."
PUBLISHED_KEY = "_kombu.published"
DELETED_PREFIX = "_kombu.deleted."

PRIORITY_SCORE_MULTIPLIER = 10**13
MIN_PRIORITY = 0
MAX_PRIORITY = 255
DEFAULT_PRIORITY = 0

DEFAULT_VISIBILITY_TIMEOUT = 300
DEFAULT_STREAM_MAXLEN = 10000
DEFAULT_REQUEUE_CHECK_INTERVAL = 60
# Messages that one script run of a sweep handles, which blocks Redis for about 1 ms.
REQUEUE_BATCH_LIMIT = 250
# Shortest pause between two sweeps, so that messages which come due one after the other do
# not keep every worker sweeping, and the pause after a failed one.
MIN_SWEEP_PAUSE = 0.25
FAILED_SWEEP_PAUSE = 5.0
# Ceiling on one consume batch, so a large prefetch_count cannot make a single
# script run hold the Redis event loop for long.
MAX_CONSUME_BATCH = 100
# The same ceiling for the acks sent together in one script run.
MAX_ACK_BATCH = 100
# How long messages whose claim lost its answer can come back before their visibility timeout, in seconds.
LOST_CLAIM_LIFETIME = 600
# How long acks are sent again after a lost connection, and the pause between two tries, in seconds.
ACK_RETRY_WINDOW = 5.0
ACK_RETRY_PAUSE = 0.25
# How long the id of a publish is kept for a retry that comes late, in seconds. Only of a
# publish whose reply nobody confirmed.
PUBLISH_ID_LIFETIME = 3600
# How many ids of confirmed publishes one publish removes at most.
MAX_CONFIRMED_IDS = 500
# Messages deleted in one script run, which blocks Redis for about 1 ms.
DELETE_BATCH_LIMIT = 500
# When the lists of a deleted queue go away if deleting its messages was interrupted, in seconds.
DELETED_KEY_LIFETIME = 3600
DEFAULT_MESSAGE_TTL = -1
MIN_QUEUE_EXPIRES = 10_000
# Fallback x-expires in seconds for queues declared without one. None keeps
# kombu semantics, where a queue lives until something deletes it.
DEFAULT_QUEUE_EXPIRES: int | None = None
# Matches RabbitMQ, which has applied a delivery-limit of 20 to quorum queues
# since 4.0. None disables the limit and lets a poison message redeliver forever.
DEFAULT_DELIVERY_LIMIT: int | None = 20

# Cap on how many dropped messages a single sweep names per queue in the error
# log. The drop deletes the hash, so that line is the message's last trace.
DROPPED_REPORT_LIMIT = 10

# Floor under how long a binding survives without a refresh, in seconds.
# Bindings are scored with their queue's x-expires, but the processes leaving
# them behind cannot refresh: a celery control client has no event loop, and its
# reply queue's 10s x-expires is shorter than the call the binding must outlive.
MIN_BINDING_LIFETIME = 300

# How much longer than twice its queue's x-expires a message lives, in seconds. Only a
# renewal extends it, and 6.0.0a8 and older have none, although they keep the queue alive.
# So a week: for a rollback, for old and new processes side by side, and for workers that
# are off for some days.
MESSAGE_LIFETIME_MARGIN = 7 * 24 * 3600
# Seconds between two renewals. Short, so that most of the week is left after the last one.
MESSAGE_RENEWAL_INTERVAL = 3600
# How long a renewal that stopped halfway keeps other channels from starting one, in seconds.
MESSAGE_RENEWAL_CLAIM = 60
# Messages renewed in one script run, which blocks Redis for about 0.5 ms.
MESSAGE_RENEWAL_BATCH = 250

# Default server-side block duration for BZMPOP/XREAD inside a single consumer
# iteration. Overridable via the `block_timeout` transport option.
DEFAULT_BLOCK_TIMEOUT = 10.0

# Socket reads get this much longer than `block_timeout`: the client reads every
# reply under its own socket timeout, and one shorter than the block aborts the consume.
SOCKET_TIMEOUT_HEADROOM = 5.0

# Sockets per client, of which each consuming channel keeps one in a blocking read.
DEFAULT_MAX_CONNECTIONS = 100

# How long past its `block_timeout` a consumer iteration may stay pending before
# it is reported as stalled; Redis returns within BLOCK, so beyond this something hung.
CONSUMER_STALL_HEADROOM = 30.0

# How long drain_events waits when there is nothing to wait for, so a caller
# that ignores the return value cannot spin. Capped at the caller's timeout.
IDLE_POLL_INTERVAL = 0.1

# Additional headroom layered on top of `block_timeout` for close()'s graceful
# drain. The iteration should complete within block_timeout; we give it a small
# extra window before cancelling as a last resort. Cancellation during close
# may strand a message, but visibility-timeout restore recovers them on the
# next worker startup. Handing back the messages of the channel gets as long.
CLOSE_DRAIN_HEADROOM = 2.0

DEFAULT_EXCHANGE = ""
DEFAULT_FANOUT_PREFIX = "/{db}."

# Separator for binding encoding (cross-compatible with celery-redis-plus)
BINDING_SEP = "\x06\x16"

# How kombu's own Redis transport names the lists of a queue: the queue, and for each
# of these priorities but 0 the queue, the separator and the priority.
KOMBU_PRIORITY_STEPS = (0, 3, 6, 9)
KOMBU_SEP = "\x06\x16"

# ---------------------------------------------------------------------------
# Lua scripts (loaded from files copied from celery-redis-plus)
# ---------------------------------------------------------------------------

_PACKAGE_DIR = Path(__file__).parent
_ENQUEUE_DUE_MESSAGES_LUA = (_PACKAGE_DIR / "transport_enqueue_due_messages.lua").read_text(encoding="utf-8")
_REQUEUE_MESSAGE_LUA = (_PACKAGE_DIR / "transport_requeue_message.lua").read_text(encoding="utf-8")
_CONSUME_MESSAGE_LUA = (_PACKAGE_DIR / "transport_consume_message.lua").read_text(encoding="utf-8")
_ACK_MESSAGE_LUA = (_PACKAGE_DIR / "transport_ack_message.lua").read_text(encoding="utf-8")
_CONVERT_BINDINGS_LUA = (_PACKAGE_DIR / "transport_convert_bindings.lua").read_text(encoding="utf-8")
_RENEW_MESSAGES_LUA = (_PACKAGE_DIR / "transport_renew_messages.lua").read_text(encoding="utf-8")
_DELETE_MESSAGES_LUA = (_PACKAGE_DIR / "transport_delete_messages.lua").read_text(encoding="utf-8")
_DELETE_QUEUE_LUA = (_PACKAGE_DIR / "transport_delete_queue.lua").read_text(encoding="utf-8")
_PUBLISH_MESSAGE_LUA = (_PACKAGE_DIR / "transport_publish_message.lua").read_text(encoding="utf-8")

# ---------------------------------------------------------------------------
# Valkey/Redis error tuples (from ALL installed libraries for catch-all)
# ---------------------------------------------------------------------------

_redis_connection_errors = get_all_connection_errors()
_redis_channel_errors = get_all_channel_errors()

#: The values of `ssl_cert_reqs` with which there is no name to check.
_NO_CERTIFICATE = (None, "none", "CERT_NONE", CERT_NONE)

#: The queues that this process has searched for messages of kombu's own transport, with their URL.
_searched_queues: set[tuple[str, str]] = set()

#: The lost claims of this process by URL and key prefix. A channel that ends with its connection
#: leaves them to the one that follows.
_lost_claims: dict[tuple[str, str], deque[LostClaim]] = {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _consume_outcome(future: asyncio.Future) -> None:
    """Mark a future's exception as retrieved, whoever else reads it."""
    if not future.cancelled():
        future.exception()


def _is_wrongtype(exc: Exception) -> bool:
    """Whether the server rejected a command because the key holds another type.

    Substring, not prefix: a pipeline reply arrives wrapped as
    "Command # 1 (ZRANGEBYSCORE ...) of pipeline caused error: WRONGTYPE ...".
    """
    return "WRONGTYPE" in str(exc)


def _unless_connection_lost(exc: BaseException) -> BaseException | None:
    """The error to log with its traceback, which says nothing about a lost connection."""
    return None if isinstance(exc, _redis_connection_errors) else exc


def _parse_db_from_url(url: str) -> str:
    """Extract database number from Redis URL."""
    # The client libraries parse the URL as well, but show the password when that fails.
    parts = url_to_parts(url)
    if parts.scheme.endswith("+socket"):
        db = parts.query.get("virtual_host", "0")
    else:
        db = (parts.path or "").strip("/") or "0"
    if not db.isdecimal():
        # The libraries would use database 0. Without the value, which can be a part of the password.
        raise ValueError("The database in a Valkey/Redis URL has to be a number.")
    return db


@cache
def _connection_options(connection_class: Any) -> frozenset[str]:
    """The options that the client library takes for a connection of this class, or for its pool."""
    names = {name for cls in connection_class.__mro__ for name in inspect.signature(cls.__init__).parameters}
    return frozenset(names | {"connection_class", "max_connections"})


@cache
def _warn_without_effect(options: tuple[str, ...]) -> None:
    """Name the options that nobody reads, once per process and not for each connection."""
    logger.warning(
        "These transport options have no effect on Valkey/Redis: %s. The docstring of %s lists those that have one.",
        ", ".join(options),
        __name__,
    )


@cache
def _pool_class(aiolib: Any) -> Any:
    """The library's pool whose full state makes a command wait, but not past its close.

    The library reconnects a closed pool for whoever still waits on it, and
    nobody is left to close that connection.
    """

    class Pool(aiolib.BlockingConnectionPool):
        closed = False

        async def ensure_connection(self, connection: Any) -> None:
            if not self.closed:
                await super().ensure_connection(connection)
            if self.closed:
                await connection.disconnect()
                raise InconsistencyError("The Redis transport was closed.")

    return Pool


def _duration_option(opts: dict, name: str, default: float) -> float:
    """Read a duration transport option, in seconds.

    Zero and negative durations have no meaning for any of them and would turn
    a wait into a busy loop or put a deadline in the past, so they are refused
    at channel creation rather than misbehaving later.
    """
    value = opts.get(name, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool):  # fmt: skip
        raise TypeError(f"{name} must be a number of seconds, got {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0 seconds, got {value!r}")
    return float(value)


# ---------------------------------------------------------------------------
# Channel
# ---------------------------------------------------------------------------


class Channel:
    """Redis channel with BZMPOP priority queues, Streams fanout, and delayed delivery.

    Each channel manages its own consumers, message delivery, and
    background tasks for visibility heartbeat and delayed enqueue.

    Supports FAST/SLOW consume mode:
    - FAST: atomic Lua script (ZPOPMIN + ZADD index + HMGET), non-blocking
    - SLOW: blocking BZMPOP fallback when queues are empty
    """

    _warned_expires_clamp = False
    _warned_queue_expires_clamp = False

    # Lua script handles. Registered on first use; the accessor's assignment
    # shadows the class default, so each channel keeps its own handle.
    _enqueue_script = _requeue_script = _consume_script = _ack_script = None
    _convert_bindings_script = _publish_script = None
    _delete_messages_script = _delete_queue_script = None
    _renew_messages_script = None
    _renew_task: asyncio.Task | None = None
    _delivery_tag_counter = 0

    def __init__(self, transport: Transport) -> None:  # noqa: PLR0915
        self._transport = transport
        self._channel_id = str(uuid.uuid4())
        self._closed = False

        # Consumer state: tag → (queue, callback, no_ack)
        self._consumers: dict[str, tuple[str, Callable, bool]] = {}
        self.no_ack_consumers: set[str] | None = set()

        # Exchange / binding state
        # Shared, as one channel can publish to what another one declared.
        self._exchanges = transport._exchanges
        # queue → {(exchange, member)} for the bindings this channel declared,
        # which are the only ones it may rescore on refresh or publish.
        self._binding_members: dict[str, set[tuple[str, str]]] = {}

        # Fanout state
        self._fanout_queues: dict[str, tuple[str, str]] = {}  # queue → (exchange, rk)
        self.active_fanout_queues: set[str] = set()
        self.auto_delete_queues: set[str] = set()
        self._stream_offsets: dict[str, str] = {}  # stream_key → last ID

        # Message tracking
        self._delivered: dict[str, tuple[str, Message]] = {}  # tag → (queue, msg)
        self._fanout_tags: set[str] = set()
        # The unacked messages whose callback raised.
        self._failed_tags: set[str] = set()
        self._prefetch_count = 0
        self._prefetch_buffer: deque[tuple[str, str, bytes, int, float]] = deque()
        # Messages a consume round-trip is fetching that are not in _delivered
        # or the buffer yet. They count against the prefetch window already.
        self._claims_in_flight = 0
        # Set whenever the prefetch window can have room again; a consume
        # iteration facing a full window waits on it.
        self._slot_freed = asyncio.Event()
        # Acks waiting to be sent to Redis together, and the tasks sending the
        # batches that are on their way.
        self._ack_batch: tuple[list[tuple[str, str]], asyncio.Future] | None = None
        self._ack_flushes: set[asyncio.Task] = set()

        # Per-queue TTL state
        self._expires: dict[str, int] = {}  # queue → TTL ms
        self._message_ttls: dict[str, int] = {}  # queue → message TTL ms
        self._renewed: dict[str, tuple[int, float]] = {}  # queue → (lifetime ms, monotonic time of the next renewal)

        # Ids of publishes that got their reply, which Redis need not remember any more.
        self._confirmed_ids: list[str] = []

        # Config from transport options
        opts = transport._options
        self._global_keyprefix: str = opts.get("global_keyprefix", "")
        self._visibility_timeout: float = _duration_option(
            opts,
            "visibility_timeout",
            DEFAULT_VISIBILITY_TIMEOUT,
        )
        # How often timed-out and delayed messages are restored, and the margin on
        # every visibility deadline; configurable since it bounds the real wait (upstream 9ee8595b).
        self._requeue_check_interval: float = _duration_option(
            opts,
            "requeue_check_interval",
            DEFAULT_REQUEUE_CHECK_INTERVAL,
        )
        self._lost_claims = _lost_claims.setdefault((transport._url, self._global_keyprefix), deque())
        self._claim_note = self._new_claim_note()
        self._message_ttl: int = opts.get("message_ttl", DEFAULT_MESSAGE_TTL)
        self._queue_expires: int | None = opts.get("queue_expires", DEFAULT_QUEUE_EXPIRES)
        self._stream_maxlen: int = opts.get("stream_maxlen", DEFAULT_STREAM_MAXLEN)
        self._delivery_limit: int | None = opts.get(
            "delivery_limit",
            DEFAULT_DELIVERY_LIMIT,
        )

        # Fanout prefix: True → default, False → none, str → custom
        fanout_prefix = opts.get("fanout_prefix", True)
        if fanout_prefix is True:
            self._fanout_prefix = DEFAULT_FANOUT_PREFIX.format(db=transport._db)
        elif fanout_prefix:
            self._fanout_prefix = str(fanout_prefix).format(db=transport._db)
        else:
            self._fanout_prefix = ""

        # FAST/SLOW consume mode
        self._consume_fast_mode: bool = True

        # Server-side block for BZMPOP/XREAD in one consumer iteration, and the
        # ceiling on how long one drain_events wait blocks in Redis. Zero would spin.
        self._block_timeout: float = _duration_option(opts, "block_timeout", DEFAULT_BLOCK_TIMEOUT)

        # Never cancelled: close() waits for the running cycle to end. The per-task
        # start times catch one iteration hanging while the other keeps delivering.
        self._consume_iter_task: asyncio.Task | None = None
        self._consume_iter_started_at: float = 0.0
        self._consume_iter_stall_warned: bool = False
        self._xread_iter_task: asyncio.Task | None = None
        self._xread_block: float = self._block_timeout
        self._xread_iter_started_at: float = 0.0
        self._xread_iter_stall_warned: bool = False
        self._closing: bool = False

        # Periodic task handles
        self._enqueue_task: asyncio.Task | None = None
        # Set when a queue is new here, whose messages may be due already.
        self._sweep_wanted = asyncio.Event()
        self._sweep_at: dict[str, float] = {}  # queue → monotonic time when its next message is due
        self._heartbeat_task: asyncio.Task | None = None
        self._expires_task: asyncio.Task | None = None

    # ---- key helpers -------------------------------------------------------

    def _prefixed(self, key: str) -> str:
        """Add global key prefix."""
        if self._global_keyprefix:
            return f"{self._global_keyprefix}{key}"
        return key

    def _queue_key(self, queue: str) -> str:
        return self._prefixed(f"{QUEUE_KEY_PREFIX}{queue}")

    def _message_key(self, delivery_tag: str) -> str:
        return self._prefixed(f"{MESSAGE_KEY_PREFIX}{delivery_tag}")

    def _messages_index_key(self, queue: str) -> str:
        return self._prefixed(f"{MESSAGES_INDEX_PREFIX}{queue}")

    def _new_claim_note(self) -> str:
        return self._prefixed(f"{LAST_CLAIM_PREFIX}{uuid.uuid4()}")

    def _messages_renewed_key(self, queue: str) -> str:
        return self._prefixed(f"{MESSAGES_RENEWED_PREFIX}{queue}")

    def _queue_consumers_key(self, queue: str) -> str:
        return self._prefixed(f"{QUEUE_CONSUMERS_PREFIX}{queue}")

    def _binding_key(self, exchange: str) -> str:
        return self._prefixed(f"{BINDING_KEY_PREFIX}{exchange}")

    def _fanout_stream_key(self, exchange: str) -> str:
        return self._prefixed(f"{self._fanout_prefix}{exchange}")

    def _global_expires_ms(self) -> int | None:
        """The queue_expires option in milliseconds, floored like x-expires."""
        if self._queue_expires is None:
            return None
        expires_ms = int(self._queue_expires * 1000)
        if expires_ms < MIN_QUEUE_EXPIRES:
            if not self._warned_queue_expires_clamp:
                logger.warning(
                    "queue_expires %dms is below minimum %dms, clamping.",
                    expires_ms,
                    MIN_QUEUE_EXPIRES,
                )
                Channel._warned_queue_expires_clamp = True
            expires_ms = MIN_QUEUE_EXPIRES
        return expires_ms

    def _message_lifetime_ms(self, queue: str) -> int | None:
        """TTL that removes the messages of a queue some time after the queue expired.

        None for a queue that stays, and for one whose messages have a TTL of their own.
        """
        expires_ms = self._expires.get(queue)
        if expires_ms is None or self._message_ttl >= 0 or queue in self._message_ttls:
            return None
        return 2 * expires_ms + int(MESSAGE_LIFETIME_MARGIN * 1000)

    async def _extend_queue(self, pipe: Any, queue: str) -> None:
        """Put the x-expires of a queue on its keys, unless another process set a longer one."""
        for key in (self._queue_key(queue), self._messages_index_key(queue)):
            # GT declines on a key without a TTL, so that one gets it from NX.
            await pipe.pexpire(key, self._expires[queue], nx=True)
            await pipe.pexpire(key, self._expires[queue], gt=True)

    # ---- binding lifetime --------------------------------------------------

    @staticmethod
    def _binding_member(routing_key: str, queue: str) -> str:
        return BINDING_SEP.join([routing_key or "", routing_key or "", queue or ""])

    def _binding_stale_at(self, queue: str, now: float | None = None) -> float:
        """Unix time the bindings of this queue go stale.

        Only a queue that expires can leave a binding behind that nobody wants:
        one that stays around has to keep its route, so it is scored +inf and
        goes away on an explicit unbind or not at all.

        The window never drops below MIN_BINDING_LIFETIME, because the processes
        that abandon bindings are the ones that cannot refresh them. A celery
        control client has no event loop, and the 10s x-expires on its reply
        queue is shorter than the control call the binding has to outlive.
        """
        expires_ms = self._expires.get(queue)
        if expires_ms is None:
            return float("inf")
        return (time() if now is None else now) + max(expires_ms / 1000, MIN_BINDING_LIFETIME)

    def _binding_ttl_ms(self, queue: str) -> int | None:
        """TTL to put on a binding key touched on behalf of this queue.

        Only with the global queue_expires option: a per-queue x-expires alone
        must not put a TTL on a table that may also hold the bindings of queues
        that never expire. The floor mirrors _binding_stale_at, so the key
        outlives its own members' staleness deadlines.
        """
        global_ms = self._global_expires_ms()
        if global_ms is None:
            return None
        return max(self._expires.get(queue, global_ms), MIN_BINDING_LIFETIME * 1000)

    async def _touch_binding_key(self, exchange: str, queue: str) -> None:
        """Give the binding key a TTL when the global queue_expires option is on.

        GT, so a queue with a short window cannot shrink a TTL that another
        queue's touch pushed further out. GT treats a key without a TTL as
        infinite and declines, so a key that has none yet gets one directly.
        """
        ttl_ms = self._binding_ttl_ms(queue)
        if ttl_ms is None:
            return
        key = self._binding_key(exchange)
        if not await self.client.pexpire(key, ttl_ms, gt=True) and await self.client.pttl(key) == -1:
            await self.client.pexpire(key, ttl_ms)

    async def _convert_binding_set(self, exchange: str) -> None:
        """Turn a binding table left behind as a plain set into a sorted set."""
        script = await self._get_convert_bindings_script()
        converted = await script(keys=[self._binding_key(exchange)])
        logger.info(
            "Converted the binding table of exchange %r from a set to a sorted set, "
            "carrying over %s member(s) with no staleness deadline",
            exchange,
            converted,
        )

    # ---- client access -----------------------------------------------------

    @property
    def client(self):
        """Main Redis client (BZMPOP, sorted set ops, publish)."""
        return self._connected_client(self._transport._client)

    @property
    def subclient(self):
        """Dedicated client for XREAD BLOCK (fanout streams)."""
        return self._connected_client(self._transport._subclient)

    @staticmethod
    def _connected_client(client: Any) -> Any:
        if client is None:
            # A connection error, so that a publish caught by somebody else's
            # reconnect is retried.
            raise InconsistencyError("The Redis transport is not connected.")
        return client

    def _next_delivery_tag(self) -> str:
        self._delivery_tag_counter += 1
        return f"{self._channel_id}.{self._delivery_tag_counter}"

    # ---- Lua scripts -------------------------------------------------------

    async def _get_enqueue_script(self):
        if self._enqueue_script is None:
            self._enqueue_script = self.client.register_script(
                _ENQUEUE_DUE_MESSAGES_LUA,
            )
        return self._enqueue_script

    async def _get_requeue_script(self):
        if self._requeue_script is None:
            self._requeue_script = self.client.register_script(
                _REQUEUE_MESSAGE_LUA,
            )
        return self._requeue_script

    async def _get_consume_script(self):
        if self._consume_script is None:
            self._consume_script = self.client.register_script(
                _CONSUME_MESSAGE_LUA,
            )
        return self._consume_script

    async def _get_ack_script(self):
        if self._ack_script is None:
            self._ack_script = self.client.register_script(
                _ACK_MESSAGE_LUA,
            )
        return self._ack_script

    async def _get_publish_script(self):
        if self._publish_script is None:
            self._publish_script = self.client.register_script(
                _PUBLISH_MESSAGE_LUA,
            )
        return self._publish_script

    async def _get_delete_messages_script(self):
        if self._delete_messages_script is None:
            self._delete_messages_script = self.client.register_script(
                _DELETE_MESSAGES_LUA,
            )
        return self._delete_messages_script

    async def _get_delete_queue_script(self):
        if self._delete_queue_script is None:
            self._delete_queue_script = self.client.register_script(
                _DELETE_QUEUE_LUA,
            )
        return self._delete_queue_script

    async def _get_convert_bindings_script(self):
        if self._convert_bindings_script is None:
            self._convert_bindings_script = self.client.register_script(
                _CONVERT_BINDINGS_LUA,
            )
        return self._convert_bindings_script

    async def _get_renew_messages_script(self):
        if self._renew_messages_script is None:
            self._renew_messages_script = self.client.register_script(
                _RENEW_MESSAGES_LUA,
            )
        return self._renew_messages_script

    # ---- exchange operations -----------------------------------------------

    async def declare_exchange(self, exchange: Exchange) -> None:
        self._exchanges[exchange.name] = {
            "type": exchange.type,
            "durable": exchange.durable,
            "auto_delete": exchange.auto_delete,
            "arguments": exchange.arguments,
        }

    async def exchange_delete(self, exchange: str) -> None:
        self._exchanges.pop(exchange, None)
        # Its bindings go with it, or the next publish restores them.
        for queue, members in list(self._binding_members.items()):
            kept = {(bound, member) for bound, member in members if bound != exchange}
            if kept:
                self._binding_members[queue] = kept
            else:
                del self._binding_members[queue]
        await self.client.delete(self._binding_key(exchange))

    # ---- queue operations --------------------------------------------------

    async def declare_queue(self, queue: Queue) -> str:
        name = queue.name or f"amq.gen-{uuid.uuid4()}"
        queue.name = name

        # Parse queue arguments for TTL
        arguments = getattr(queue, "queue_arguments", None) or {}
        if not arguments:
            arguments = getattr(queue, "arguments", None) or {}

        # Recomputed on every declare, never skipped when the queue is already
        # known: a redeclare is how a caller changes or drops a TTL, and the old
        # "first declare wins" rule silently kept a stale one forever.
        x_expires = arguments.get("x-expires")
        if x_expires is None:
            x_expires = self._global_expires_ms()
        else:
            x_expires = int(x_expires)
            if x_expires < MIN_QUEUE_EXPIRES:
                if not self._warned_expires_clamp:
                    logger.warning(
                        "x-expires %dms is below minimum %dms (10s), clamping."
                        " This warning is shown once; other queues may also"
                        " be affected.",
                        x_expires,
                        MIN_QUEUE_EXPIRES,
                    )
                    Channel._warned_expires_clamp = True
                x_expires = MIN_QUEUE_EXPIRES
        previous_expires = self._expires.get(name)
        if x_expires is None:
            self._expires.pop(name, None)
        else:
            self._expires[name] = x_expires
        if x_expires != previous_expires:
            # The refresh interval is derived from the smallest TTL, so it has
            # to be recomputed whenever the set of TTLs changes.
            self._update_expires_task()
            if x_expires is not None:
                # The first refresh can be too late for what is left of the TTL.
                async with self.client.pipeline(transaction=False) as pipe:
                    await self._extend_queue(pipe, name)
                    await pipe.execute()

        x_message_ttl = arguments.get("x-message-ttl")
        if x_message_ttl is None:
            self._message_ttls.pop(name, None)
        else:
            self._message_ttls[name] = int(x_message_ttl)

        # Not only from the timer: a producer may never live long enough for it.
        await self._renew_messages(name)

        if getattr(queue, "auto_delete", False):
            self.auto_delete_queues.add(name)
        await self._warn_about_kombu_messages(name)

        if queue.exchange:
            await self.queue_bind(
                queue=name,
                exchange=queue.exchange.name,
                routing_key=queue.routing_key,
            )
        return name

    async def _warn_about_kombu_messages(self, queue: str) -> None:
        """Say once per process that Celery left messages in the queue which nobody reads here."""
        search = (self._transport._url, queue)
        # One of the others is new for each program, and there can be many.
        if queue in self._expires or queue in self.auto_delete_queues or search in _searched_queues:
            return
        options = self._transport._options
        steps = options.get("priority_steps", KOMBU_PRIORITY_STEPS)
        name = self._prefixed(queue)
        async with self.client.pipeline(transaction=False) as pipe:
            for step in steps:
                await pipe.llen(f"{name}{options.get('sep', KOMBU_SEP)}{step}" if step else name)
            # A key that is no list belongs to somebody else.
            waiting = sum(length for length in await pipe.execute(raise_on_error=False) if isinstance(length, int))
        if waiting and search not in _searched_queues:
            logger.warning(
                "%d message(s) that Celery put into the queue %r wait in this database and are never delivered: "
                "celery-asyncio stores its queues in another way. Let the workers of Celery finish them, and use "
                "another database until then. The migration guide has the steps.",
                waiting,
                queue,
            )
        _searched_queues.add(search)

    async def queue_bind(
        self,
        queue: str,
        exchange: str,
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        # Detect fanout
        exchange_meta = self._exchanges.get(exchange, {})
        if exchange_meta.get("type") == "fanout":
            self._fanout_queues[queue] = (exchange, routing_key.replace("#", "*"))
            # A binding takes effect when it is made, not when a consumer
            # attaches, so the read position is fixed here.
            await self._remember_stream_position(exchange)
            # Fanout delivery is one XADD to the stream and never consults the
            # table, yet every worker binds its own amq.gen-* queues to it, so
            # the table only grows: one dead member per worker that ever ran.
            # Drop what earlier versions accumulated.
            await self.client.delete(self._binding_key(exchange))
            return

        member = self._binding_member(routing_key, queue)
        self._binding_members.setdefault(queue, set()).add((exchange, member))
        key = self._binding_key(exchange)
        try:
            await self.client.zadd(key, {member: self._binding_stale_at(queue)})
        except _redis_channel_errors as exc:
            if not _is_wrongtype(exc):
                raise
            await self._convert_binding_set(exchange)
            await self.client.zadd(key, {member: self._binding_stale_at(queue)})
        await self._touch_binding_key(exchange, queue)

    async def queue_unbind(
        self,
        queue: str,
        exchange: str,
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        if self._exchanges.get(exchange, {}).get("type") == "fanout":
            # Nothing was written for it, so there is nothing to remove.
            self._fanout_queues.pop(queue, None)
            self.active_fanout_queues.discard(queue)
            return

        member = self._binding_member(routing_key, queue)
        declared = self._binding_members.get(queue)
        if declared is not None:
            declared.discard((exchange, member))
            if not declared:
                del self._binding_members[queue]
        try:
            await self.client.zrem(self._binding_key(exchange), member)
        except _redis_channel_errors as exc:
            if not _is_wrongtype(exc):
                raise
            # Table still a plain set from an older deployment. Unbinding is
            # no reason to convert it, so just remove the member in place.
            await self.client.srem(self._binding_key(exchange), member)

    async def queue_purge(self, queue: str) -> int:
        """Delete the messages that wait in a queue, the delayed ones as well.

        Those that a consumer holds stay, as on RabbitMQ.
        """
        queue_key, index_key = self._queue_key(queue), self._messages_index_key(queue)
        # In this order, as a delayed message can become ready meanwhile.
        delayed = await self._delete_messages(index_key, queue_key, delayed_only=True)
        return delayed + await self._delete_messages(queue_key, index_key)

    async def _delete_messages(self, key: str, other: str, delayed_only: bool = False) -> int:
        """Delete the messages in one of the two sorted sets of a queue, in short batches."""
        script = await self._get_delete_messages_script()
        deleted, cursor = 0, b"0" if delayed_only else b""
        while True:
            count, cursor = await script(
                keys=[key, other],
                args=[DELETE_BATCH_LIMIT, self._prefixed(MESSAGE_KEY_PREFIX), cursor],
            )
            deleted += count
            if cursor == b"0":
                return deleted

    async def queue_delete(
        self,
        queue: str,
        if_unused: bool = False,
        if_empty: bool = False,
    ) -> int:
        if if_empty and await self.client.zcard(self._queue_key(queue)):
            return 0
        self._fanout_queues.pop(queue, None)
        self.active_fanout_queues.discard(queue)
        bindings = set(self._binding_members.get(queue, ()))
        # Other processes can have bound a lasting queue as well. A temporary one belongs to
        # the program that declared it, which often deletes one per request.
        if queue not in self._expires and queue not in self.auto_delete_queues:
            bindings |= await self._find_bindings(queue)
        return await self._remove_queue(queue, bindings)

    async def _find_bindings(self, queue: str) -> set[tuple[str, str]]:
        """Look for a queue in the binding tables of all exchanges."""
        prefix = self._binding_key("")
        found = set()
        async for key in self.client.scan_iter(match=re.sub(r"([*?\[\]\\])", r"\\\1", prefix) + "*", count=1000):
            exchange = key.decode()[len(prefix) :]
            found |= {(exchange, member) for bound, _, member in await self._load_bindings(exchange) if bound == queue}
        return found

    async def _remove_queue(self, queue: str, bindings: set[tuple[str, str]], leaving: str = "") -> int:
        """Delete a queue with its bindings and messages, and return how many were waiting.

        With ``leaving``, the id of a channel that consumed it, only if no other channel
        still consumes it, and -1 if one does.
        """
        aside = self._prefixed(f"{DELETED_PREFIX}{uuid.uuid4()}")
        old_queue, old_index = f"{aside}.queue", f"{aside}.index"
        script = await self._get_delete_queue_script()
        size = await script(
            keys=[
                self._queue_key(queue),
                self._messages_index_key(queue),
                self._messages_renewed_key(queue),
                self._queue_consumers_key(queue),
                old_queue,
                old_index,
                *(self._binding_key(exchange) for exchange, _ in bindings),
            ],
            args=[leaving, DELETED_KEY_LIFETIME, *(member for _, member in bindings)],
        )
        if size < 0:
            return size

        self._expires.pop(queue, None)
        self._message_ttls.pop(queue, None)
        self._renewed.pop(queue, None)
        self.auto_delete_queues.discard(queue)
        self._binding_members.pop(queue, None)
        await self._delete_messages(old_queue, old_index)
        await self._delete_messages(old_index, old_queue)
        return size

    async def after_reply_message_received(self, queue: str) -> None:
        await self.queue_delete(queue)

    # ---- auto-delete queues ------------------------------------------------

    def _shares_auto_delete(self, queue: str) -> bool:
        """Whether the last consumer of this queue has to delete it.

        A fanout queue is a position in a stream, which nobody else can use.
        """
        return queue in self.auto_delete_queues and queue not in self._fanout_queues

    async def _hold_queue(self, pipe: Any, queue: str, until: float) -> None:
        """Note that this channel consumes an auto-delete queue, so that nobody else deletes it.

        Each heartbeat renews it, so that the note of a process that died does not count for ever.
        """
        key = self._queue_consumers_key(queue)
        lifetime = math.ceil(self._visibility_timeout + self._requeue_check_interval)
        await pipe.zadd(key, {self._channel_id: until})
        # GT declines on a key without a TTL, so that one gets it from NX.
        await pipe.expire(key, lifetime, nx=True)
        await pipe.expire(key, lifetime, gt=True)

    async def _join_queue(self, queue: str) -> None:
        """Start to consume an auto-delete queue."""
        seconds, _ = await self.client.time()
        async with self.client.pipeline(transaction=False) as pipe:
            await self._hold_queue(pipe, queue, seconds + self._visibility_timeout + self._requeue_check_interval)
            await pipe.execute()
        # The last consumer can have left, and deleted the queue, since it was declared here.
        for exchange, member in list(self._binding_members.get(queue, ())):
            await self.queue_bind(queue, exchange, member.split(BINDING_SEP, 1)[0])

    async def _leave_queue(self, queue: str) -> None:
        """Stop to consume an auto-delete queue, and delete it if nobody else consumes it."""
        try:
            await self._remove_queue(queue, set(self._binding_members.get(queue, ())), leaving=self._channel_id)
        except Exception as exc:
            # Reported rather than raised, as the rest of a shutdown still has to happen.
            # After a lost connection x-expires or the next consumer that leaves does it.
            logger.warning(
                "Could not delete auto-delete queue %r: %s", queue, exc, exc_info=_unless_connection_lost(exc)
            )

    # ---- publish -----------------------------------------------------------

    async def publish(
        self,
        message: bytes,
        exchange: str,
        routing_key: str,
        publish_id: str | None = None,
        **kwargs: Any,
    ) -> None:
        exchange = exchange or DEFAULT_EXCHANGE
        exchange_meta = self._exchanges.get(exchange, {"type": "direct"})
        exchange_type = exchange_meta.get("type", "direct")

        if exchange_type == "fanout":
            await self._fanout_publish(exchange, message)
        elif exchange_type == "topic":
            await self._topic_publish(exchange, routing_key, message, publish_id)
        else:
            await self._direct_publish(exchange, routing_key, message, publish_id)

    def _exchange_is_durable(self, exchange: str) -> bool:
        """Whether the exchange was declared durable.

        An exchange this channel never declared has no state entry. Assume
        durable then, which keeps the raise-and-redeclare path the default for
        exchanges whose bindings are supposed to outlive their consumers.
        """
        entry = self._exchanges.get(exchange)
        if not entry:
            return True
        return bool(entry.get("durable", True))

    async def _read_bindings(self, exchange: str) -> Any:
        """Read the live bindings of an exchange, dropping the ones that aged out.

        Pruning rides the read path because nothing else can reach these members:
        a binding is only ever unbound by the process that declared it, and the
        ones that pile up are precisely the ones whose process is gone. The
        removal costs no extra round trip, and in steady state it removes
        nothing, so Redis has nothing to propagate.

        The pruned members are read back first and logged: dropping a binding
        silently reroutes messages, so the log line is the only way to tell an
        aged-out route from one that never existed.
        """
        key = self._binding_key(exchange)
        now = time()
        try:
            # Not a transaction: this runs on the publish path, and a bind
            # landing between the commands is indistinguishable from one
            # landing just after the read.
            async with self.client.pipeline(transaction=False) as pipe:
                await pipe.zrangebyscore(key, "-inf", now)
                await pipe.zremrangebyscore(key, "-inf", now)
                await pipe.zrange(key, 0, -1)
                stale, _removed, live = await pipe.execute()
        except _redis_channel_errors as exc:
            if not _is_wrongtype(exc):
                raise
            # Table still a plain set from an older deployment or from kombu's
            # own Redis transport. Readable as it is; the next bind converts it.
            return await self.client.smembers(key)
        if stale:
            logger.info(
                "Exchange %r: dropped %d abandoned binding(s): %s",
                exchange,
                len(stale),
                ", ".join(sorted(m.decode() if isinstance(m, bytes) else m for m in stale)),
            )
        return live

    async def _load_bindings(self, exchange: str) -> list[tuple[str, str, str]]:
        """Load bindings from Redis, supporting both sep and JSON formats.

        Returns the queue, the routing key and the member of the table for each.
        """
        members = await self._read_bindings(exchange)
        bindings = []
        for member in members:
            if isinstance(member, bytes):
                member = member.decode()
            if BINDING_SEP in member:
                parts = member.split(BINDING_SEP)
                while len(parts) < 3:
                    parts.append("")
                bindings.append((parts[2], parts[0], member))
            else:
                try:
                    data = json_loads(member)
                    bindings.append((data["queue"], data.get("routing_key", ""), member))
                except (ValueError, KeyError):  # fmt: skip
                    # Skipping it means every message that should have gone to
                    # that queue goes nowhere, which is worth saying out loud.
                    logger.warning(
                        "Exchange %r: ignoring a binding that cannot be read: %r",
                        exchange,
                        member,
                    )
        return bindings

    async def _direct_publish(
        self,
        exchange: str,
        routing_key: str,
        message: bytes,
        publish_id: str | None,
    ) -> None:
        if exchange:
            bindings = await self._load_bindings(exchange)
            queues = {queue: member for queue, rk, member in bindings if rk == routing_key}
            queues |= await self._restore_lost_bindings(exchange, queues, lambda rk: rk == routing_key)
            if not queues and not bindings:
                # An empty table is inconsistent state here, not nowhere to go:
                # a direct binding is known by name (topic and fanout may empty
                # legitimately). InconsistencyError is a connection error, so
                # Connection.ensure redeclares rather than lose the publish.
                if not self._exchange_is_durable(exchange):
                    # A transient direct exchange empties by design once its
                    # consumers leave (pidbox reply exchanges do this), and
                    # redeclaring cannot recreate someone else's binding, so
                    # retrying would only churn.
                    logger.info(
                        "Dropped message to transient exchange %r with routing key %r: binding table is empty.",
                        exchange,
                        routing_key,
                    )
                    return
                key = self._binding_key(exchange)
                raise InconsistencyError(
                    f"Cannot route to {exchange}: no bindings declared."
                    f" Probably the key {key!r} has been removed from the database,"
                    f" or every binding in it went stale.",
                )
            for queue, member in queues.items():
                await self._put_message(queue, message, publish_id, (exchange, member))
        else:
            # Default exchange: routing_key is the queue name
            await self._put_message(routing_key, message, publish_id)

    async def _fanout_publish(self, exchange: str, message: bytes) -> None:
        stream_key = self._fanout_stream_key(exchange)
        payload = message.decode("utf-8") if isinstance(message, bytes) else message
        await self.client.xadd(
            name=stream_key,
            fields={"uuid": str(uuid.uuid4()), "payload": payload},
            id="*",
            maxlen=self._stream_maxlen,
            approximate=True,
        )
        expires_ms = self._global_expires_ms()
        if expires_ms is not None:
            # Refreshed by the publisher, because only a publisher can say the
            # exchange is still in use. A consumer that reconnects after the
            # stream expired resumes from "$" and has missed nothing: the
            # stream can only have expired if nobody published for that long.
            await self.client.pexpire(stream_key, expires_ms)

    async def _topic_publish(
        self,
        exchange: str,
        routing_key: str,
        message: bytes,
        publish_id: str | None,
    ) -> None:
        bindings = await self._load_bindings(exchange)
        queues = {queue: member for queue, pattern, member in bindings if topic_match(routing_key, pattern)}
        queues |= await self._restore_lost_bindings(exchange, queues, partial(topic_match, routing_key))
        for queue, member in queues.items():
            await self._put_message(queue, message, publish_id, (exchange, member))

    async def _restore_lost_bindings(
        self,
        exchange: str,
        routed: Collection[str],
        matches: Callable[[str], bool],
    ) -> dict[str, str]:
        """Bind again each binding this channel declared that ``matches`` and the table lost.

        A channel declares each queue once, so its declare cannot put one back.
        Returns the queues they route to with one member of the table each,
        skipping the queues in ``routed``.
        """
        lost: dict[str, list[str]] = {}
        for queue, members in self._binding_members.items():
            if queue in routed:
                continue
            for bound, member in members:
                routing_key = member.split(BINDING_SEP, 1)[0]
                if bound == exchange and matches(routing_key):
                    lost.setdefault(queue, []).append(routing_key)
        for queue, routing_keys in lost.items():
            for routing_key in routing_keys:
                await self.queue_bind(queue=queue, exchange=exchange, routing_key=routing_key)
        if lost:
            logger.info(
                "Exchange %r: restored the binding(s) of %s, which this channel declared and the table had lost",
                exchange,
                ", ".join(sorted(lost)),
            )
        return {queue: self._binding_member(routing_keys[0], queue) for queue, routing_keys in lost.items()}

    async def _put_message(
        self,
        queue: str,
        raw_message: bytes,
        publish_id: str | None = None,
        binding: tuple[str, str] | None = None,
    ) -> None:
        """Publish a message to a queue via sorted set with per-message hash.

        ``binding`` is the exchange and the member of its table that led here.
        """
        # Parse envelope
        payload: dict[str, Any]
        try:
            payload = json_loads(raw_message)
        except (ValueError, TypeError):  # fmt: skip
            payload = {
                "body": raw_message.decode("utf-8", errors="replace")
                if isinstance(raw_message, bytes)
                else str(raw_message),
                "properties": {},
                "headers": {},
            }

        props = payload.setdefault("properties", {})
        priority = max(MIN_PRIORITY, min(MAX_PRIORITY, int(props.get("priority") or DEFAULT_PRIORITY)))
        # Always a new one. The properties of a message that a consumer sends on hold its
        # old tag, and one tag is one message in Redis. The tag decides between messages
        # of the same millisecond, and the uuid7 of one process are in order.
        delivery_tag = props["delivery_tag"] = str(uuid.uuid7())

        ttls = [self._message_ttls[queue]] if queue in self._message_ttls else []
        if self._message_ttl >= 0:
            ttls.append(int(self._message_ttl * 1000))
        lifetime_ms = self._message_lifetime_ms(queue)

        if queue in self._expires and queue in self._binding_members:
            await self._keep_bindings(queue)

        exchange, member = binding or ("", "")
        # One id per queue, as a publish can go to several.
        published = f"{publish_id}:{queue}" if publish_id else ""
        confirmed, self._confirmed_ids = (
            self._confirmed_ids[:MAX_CONFIRMED_IDS],
            self._confirmed_ids[MAX_CONFIRMED_IDS:],
        )
        sorted_sets = [self._queue_key(queue), self._messages_index_key(queue), self._prefixed(PUBLISHED_KEY)]
        script = await self._get_publish_script()
        try:
            await script(
                keys=[*sorted_sets, self._message_key(delivery_tag), self._binding_key(exchange)],
                args=[
                    delivery_tag,
                    json_dumps(payload),
                    queue,
                    priority,
                    PRIORITY_SCORE_MULTIPLIER,
                    float(props.get("eta") or 0),
                    self._visibility_timeout,
                    self._requeue_check_interval,
                    min(ttls, default=-1),
                    published,
                    PUBLISH_ID_LIFETIME,
                    member,
                    self._expires.get(queue, -1),
                    -1 if lifetime_ms is None else lifetime_ms,
                    *confirmed,
                ],
            )
        except _redis_channel_errors as exc:
            foreign = await self._foreign_keys(sorted_sets) if _is_wrongtype(exc) else []
            if not foreign:
                raise
            raise OperationalError(
                f"Cannot put a message into the queue {queue!r}: another program uses the key {foreign[0]!r} in this "
                "database. Use another database or a `global_keyprefix`.",
            ) from exc
        if published:
            self._confirmed_ids.append(published)

    async def _foreign_keys(self, sorted_sets: list[str]) -> list[str]:
        """Those of the keys that hold something else than a sorted set."""
        async with self.client.pipeline(transaction=False) as pipe:
            for key in sorted_sets:
                await pipe.type(key)
            kinds = await pipe.execute()
        return [key for key, kind in zip(sorted_sets, kinds, strict=True) if kind not in (b"zset", b"none")]

    async def _keep_bindings(self, queue: str) -> None:
        """Rescore the bindings of a queue with x-expires, as a producer runs no refresh timer."""
        stale_at = self._binding_stale_at(queue)
        ttl_ms = self._binding_ttl_ms(queue)
        async with self.client.pipeline(transaction=False) as pipe:
            for exchange, member in self._binding_members[queue]:
                # GT never pulls back another channel's longer deadline.
                await pipe.zadd(self._binding_key(exchange), {member: stale_at}, gt=True)
                if ttl_ms is not None:
                    await pipe.pexpire(self._binding_key(exchange), ttl_ms, gt=True)
            await pipe.execute()

    # ---- consumer operations -----------------------------------------------

    async def basic_consume(
        self,
        queue: str,
        callback: Callable[[Message], Any],
        consumer_tag: str | None = None,
        no_ack: bool = False,
        arguments: dict | None = None,
    ) -> str:
        if consumer_tag is None:
            consumer_tag = str(uuid.uuid4())

        self._consumers[consumer_tag] = (queue, callback, no_ack)

        if no_ack and self.no_ack_consumers is not None:
            self.no_ack_consumers.add(consumer_tag)

        if queue in self._fanout_queues:
            await self._remember_stream_position(self._fanout_queues[queue][0])
            self.active_fanout_queues.add(queue)
        elif queue in self.auto_delete_queues:
            await self._join_queue(queue)
        else:
            await self._warn_about_kombu_messages(queue)

        self._sweep_wanted.set()
        self._start_periodic_tasks()
        return consumer_tag

    async def basic_cancel(self, consumer_tag: str) -> None:
        entry = self._consumers.pop(consumer_tag, None)
        if entry:
            queue, _, _ = entry
            # Another consumer may still be reading the same queue.
            if not any(q == queue for q, _cb, _na in self._consumers.values()):
                self.active_fanout_queues.discard(queue)
                self._sweep_at.pop(queue, None)
                await self._restore_prefetch_buffer(queue)
                if self._shares_auto_delete(queue):
                    await self._leave_queue(queue)
        if self.no_ack_consumers is not None:
            self.no_ack_consumers.discard(consumer_tag)

    # ---- drain_events (FAST/SLOW consume) ----------------------------------

    async def drain_events(self, timeout: float | None = None) -> bool:
        """Deliver at most one message to one of this channel's consumers.

        The call returns within ``timeout`` seconds, which is what the celery
        worker loop needs to fire an ETA whose deadline is closer than the
        transport's own block duration. ``timeout=0`` polls what is already
        available and never blocks; ``timeout=None`` runs a single consume
        iteration bounded by ``block_timeout``.

        The blocking wait rides on consumer iteration tasks, each one a single
        FAST/SLOW (or XREAD) cycle. They are never cancelled here, because a
        cancel mid-script or post-BZMPOP strands the message that was about to
        be delivered; a call that runs out of time leaves its iteration
        pending and the next call waits on the same one.

        A broker failure is raised, not reported as an idle queue, so the
        consumer can reconnect.
        """
        if timeout is not None and timeout <= 0:
            return await self._poll_ready()

        if self._closing or not self._consumers:
            await self._idle_sleep(timeout)
            return False

        loop = asyncio.get_running_loop()
        return await self._drain_until(None if timeout is None else loop.time() + timeout)

    async def _drain_until(self, deadline: float | None) -> bool:
        """Run consumer iterations until one delivers or the deadline passes.

        A ``deadline`` of ``None`` means a single iteration.
        """
        loop = asyncio.get_running_loop()
        while True:
            remaining = None if deadline is None else deadline - loop.time()
            if remaining is not None and remaining <= 0:
                return False

            # An earlier call may have run out of time and left its iteration
            # running; collect it first so its result and any failure are kept.
            finished = {t for t in (self._consume_iter_task, self._xread_iter_task) if t is not None and t.done()}
            if finished and self._collect_iterations(finished).delivered:
                return True

            self._ensure_consumer_tasks(remaining)
            tasks = [t for t in (self._consume_iter_task, self._xread_iter_task) if t is not None]
            if not tasks:
                await self._idle_sleep(remaining)
                return False

            # With no deadline the wait rides on the iteration's block; the
            # backstop only catches a client or server that stopped answering.
            done, _pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
                timeout=self._block_timeout + CONSUMER_STALL_HEADROOM if remaining is None else remaining,
            )

            # Per-task stall warning: FIRST_COMPLETED returns as soon as any
            # task finishes, so a hung iteration beside a healthy one would be silent.
            self._warn_stalled_iterations()

            if not done:
                return False
            outcome = self._collect_iterations(done)
            if outcome.delivered:
                return True
            # An empty iteration starts another while time remains; a failed or
            # cancelled one returns at once so a dead broker is reported, not retried.
            if not outcome.exhausted or deadline is None:
                return False

    async def _idle_sleep(self, timeout: float | None) -> None:
        """Wait out a call that has nothing to wait on, without spinning."""
        await asyncio.sleep(IDLE_POLL_INTERVAL if timeout is None else min(timeout, IDLE_POLL_INTERVAL))

    async def _poll_ready(self) -> bool:
        """Deliver whatever is already available, without blocking."""
        if self._closing:
            return False
        # First, or a backlog of tasks keeps the control commands waiting until it is gone.
        if self._xread_iter_task is not None and self._xread_iter_task.done():
            delivered = self._collect_iterations({self._xread_iter_task}).delivered
            self._ensure_xread_task(self._xread_block)
            if delivered:
                return True
        regular_queues = self._regular_queues()
        if regular_queues and await self._fast_consume(regular_queues):
            return True
        # Only when no blocking XREAD is outstanding: both reads would start
        # from the same stream offset and deliver the same message twice.
        if self.active_fanout_queues and (self._xread_iter_task is None or self._xread_iter_task.done()):
            return await self._xread_wait(0)
        return False

    def _collect_iterations(self, done: AbstractSet[asyncio.Task]) -> IterationOutcome:
        """Read the results of the iterations that finished.

        A task that ends cancelled was cancelled by ``close()``, not by this
        caller, so its ``CancelledError`` stays here: re-raising it would
        cancel a caller that nobody asked to cancel. A broker failure does
        travel out, so the consumer can reconnect rather than sit on a dead
        socket reporting an empty queue.
        """
        delivered = exhausted = False
        failure: BaseException | None = None
        for task in done:
            if task is self._consume_iter_task:
                self._consume_iter_task = None
            elif task is self._xread_iter_task:
                self._xread_iter_task = None
            if task.cancelled():
                continue
            error = task.exception()
            if error is None:
                if task.result():
                    delivered = True
                else:
                    exhausted = True
            elif failure is None:
                failure = error
            else:
                # Both iterations failed in the same wait. Only one can be
                # raised, so the other is reported here.
                logger.warning("Consumer iteration failed: %r", error, exc_info=_unless_connection_lost(error))
        if failure is not None:
            if isinstance(failure, _redis_channel_errors) and str(failure).startswith("UNBLOCKED"):
                # The server ended the blocking read (the node became a replica, or CLIENT UNBLOCK ... ERROR).
                raise ConnectionError(str(failure)) from failure
            raise failure
        return IterationOutcome(delivered=delivered, exhausted=exhausted)

    def _regular_queues(self) -> list[str]:
        return list(
            dict.fromkeys(q for q, _cb, _no_ack in self._consumers.values() if q not in self.active_fanout_queues),
        )

    def _ensure_consumer_tasks(self, remaining: float | None) -> None:
        """Start the iterations that are not running, bounded by `remaining`.

        A new iteration never blocks longer than the caller is prepared to
        wait, so drain_events can honour its timeout without cancelling
        anything. `block_timeout` stays the ceiling.
        """
        if self._closing:
            return
        block = self._block_timeout if remaining is None else min(remaining, self._block_timeout)
        loop = asyncio.get_running_loop()
        regular_queues = self._regular_queues()
        if regular_queues and (self._consume_iter_task is None or self._consume_iter_task.done()):
            self._consume_iter_task = asyncio.create_task(
                self._consume_regular(regular_queues, block),
            )
            self._consume_iter_started_at = loop.time()
            self._consume_iter_stall_warned = False
        self._ensure_xread_task(block)

    def _ensure_xread_task(self, block: float) -> None:
        if self.active_fanout_queues and (self._xread_iter_task is None or self._xread_iter_task.done()):
            self._xread_iter_task = asyncio.create_task(
                self._xread_wait(block),
            )
            self._xread_block = block
            self._xread_iter_started_at = asyncio.get_running_loop().time()
            self._xread_iter_stall_warned = False

    def _warn_stalled_iterations(self) -> None:
        loop = asyncio.get_running_loop()
        now = loop.time()
        threshold = self._block_timeout + CONSUMER_STALL_HEADROOM
        for kind, task_attr, started_attr, warned_attr in (
            ("consume_regular", "_consume_iter_task", "_consume_iter_started_at", "_consume_iter_stall_warned"),
            ("xread_wait", "_xread_iter_task", "_xread_iter_started_at", "_xread_iter_stall_warned"),
        ):
            task = getattr(self, task_attr)
            if (
                task is not None
                and not task.done()
                and not getattr(self, warned_attr)
                and now - getattr(self, started_attr) > threshold
            ):
                logger.warning(
                    "%s iteration has been pending for %.1fs (> %.1fs); Redis "
                    "BLOCK reply may be stalled. Iteration left running.",
                    kind,
                    now - getattr(self, started_attr),
                    threshold,
                )
                setattr(self, warned_attr, True)

    async def _consume_regular(self, queues: list[str], timeout: float) -> bool:
        """Consume from regular queues using FAST/SLOW mode.

        FAST is the non-blocking atomic Lua script (ZPOPMIN + ZADD index +
        HMGET), SLOW the blocking BZMPOP in front of it once the script has
        reported every queue empty.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        # Here rather than in Redis, where an ack could not end the wait.
        if not await self._wait_for_room(deadline):
            return False
        if await self._deliver_buffered():
            return True

        if self._consume_fast_mode:
            if await self._fast_consume(queues):
                return True
            if self._room() == 0:
                # The window filled up meanwhile, which says nothing about the
                # queues being empty.
                return False
            # FAST returned nil, so all queues are empty: switch to SLOW.
            self._consume_fast_mode = False

        # What the wait for room left over, and never zero: BZMPOP reads that
        # as "block forever".
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        return await self._slow_consume(queues, remaining)

    def _room(self) -> int | None:
        """How many more messages the prefetch window lets this channel claim.

        Unacked deliveries, buffered messages and claims in flight each hold a
        slot. None when no prefetch count is set, which leaves the window open.
        """
        if not self._prefetch_count:
            return None
        held = len(self._delivered) + len(self._prefetch_buffer) + self._claims_in_flight
        return max(self._prefetch_count - held, 0)

    async def _wait_for_room(self, deadline: float) -> bool:
        """Wait until the prefetch window has room, or the deadline passes.

        Buffered messages are inside the window already, so they end the wait
        too. False means the deadline passed or the channel is closing.
        """
        while not self._prefetch_buffer and self._room() == 0:
            if self._closing:
                return False
            self._slot_freed.clear()
            try:
                async with asyncio.timeout_at(deadline):
                    await self._slot_freed.wait()
            except TimeoutError:
                return False
        return not self._closing

    async def basic_qos(self, prefetch_count: int = 0) -> None:
        """Cap the unacked messages this channel holds; zero lifts the cap.

        One window covers all regular queues, unlike RabbitMQ's per-consumer count,
        so a no_ack consumer on a capped channel waits too. Fanout and get() never wait.
        """
        self._prefetch_count = max(int(prefetch_count), 0)
        self._slot_freed.set()

    async def _fast_consume(self, queues: list[str]) -> bool:
        """FAST mode: atomic Lua script for non-blocking consume."""
        await self._return_lost_claims()
        if await self._deliver_buffered():
            return True
        if self._room() == 0 or not await self._claim(queues):
            return False
        return await self._deliver_buffered()

    async def _claim(self, queues: list[str], popped: tuple[str, float, str] | None = None) -> bool:
        """Take what the prefetch window has room for into the buffer.

        ``popped`` is the key, the score and the tag of what BZMPOP took. The
        script puts it back first, so there is one way to claim a message.
        """
        room = self._room()
        batch = 1 if room is None else min(max(room, 1), MAX_CONSUME_BATCH)
        queue_keys = [self._queue_key(q) for q in queues]
        lifetime = min(self._visibility_timeout, LOST_CLAIM_LIFETIME)
        claim = LostClaim(self._claim_note, str(uuid.uuid4()), popped, monotonic() + lifetime)

        self._claims_in_flight += batch
        try:
            script = await self._get_consume_script()
            result = await script(
                keys=queue_keys,
                args=[
                    self._global_keyprefix,
                    MESSAGE_KEY_PREFIX,
                    # Set at the pop, so a worker that dies holding a full buffer loses nothing.
                    self._visibility_timeout + self._requeue_check_interval,
                    MESSAGES_INDEX_PREFIX,
                    batch,
                    # Not even for a no_ack consumer: it can go before it gets the message.
                    0,
                    claim.note,
                    claim.claim_id,
                    math.ceil(lifetime),
                    *queues,
                    *(popped or ()),
                ],
            )
        except BaseException:
            self._lost_claims.append(claim)
            # The next claim must not overwrite the note of this one.
            self._claim_note = self._new_claim_note()
            raise
        finally:
            # The script can claim fewer than it was asked for.
            self._claims_in_flight -= batch
            self._slot_freed.set()

        if not result:
            return False

        # Buffered before anything awaits, so the window never loses count.
        self._prefetch_buffer.extend(self._parse_consume_result(result[i : i + 5]) for i in range(0, len(result), 5))
        return True

    async def _return_lost_claims(self) -> None:
        """Put back what claims took or popped although their answer got lost."""
        while self._lost_claims:
            try:
                # Before anything awaits, or two callers put the same messages back.
                claim = self._lost_claims.popleft()
            except IndexError:  # another thread was faster
                return
            if monotonic() >= claim.until:
                continue
            try:
                noted_id, *tags = (await self.client.get(claim.note) or b"-").decode().split()
                async with self.client.pipeline() as pipe:
                    if noted_id == claim.claim_id:
                        for delivery_tag in tags:
                            await self._requeue_by_tag(delivery_tag, leftmost=True, counted=False, client=pipe)
                    elif claim.popped:
                        # The script never ran, or it would have put this back.
                        key, score, delivery_tag = claim.popped
                        await pipe.zadd(key, {delivery_tag: score}, nx=True)
                    # Nothing is left for a second try, should the answer to this get lost as well.
                    await pipe.set(claim.note, claim.claim_id, ex=LOST_CLAIM_LIFETIME)
                    await pipe.execute()
            except BaseException:
                self._lost_claims.append(claim)
                raise

    async def _deliver_buffered(self) -> bool:
        """Hand out the next claimed message waiting in the buffer."""
        # Looping, so one undeliverable message cannot strand the rest behind it.
        while self._prefetch_buffer:
            if await self._deliver_claimed(*self._prefetch_buffer.popleft()):
                return True
        return False

    async def _deliver_claimed(
        self,
        queue_name: str,
        delivery_tag: str,
        payload: bytes,
        delivery_count: int,
        score: float,
    ) -> bool:
        message = self._create_message(queue_name, payload, delivery_tag, delivery_count)
        try:
            delivered = await self._deliver_to_consumer(queue_name, message)
        except Exception:
            # The consumer has it. As in kombu, its error goes to the caller of
            # drain_events and the message stays unacked.
            raise
        except BaseException:
            # The script already popped this tag, so a cancellation here would hide
            # the message until the visibility timeout. Put it back uncounted: nobody saw it.
            self._forget_delivery(delivery_tag)
            await self._restore_to_queues({queue_name: {delivery_tag: score}})
            raise
        if not delivered:
            await self._restore_undeliverable(queue_name, delivery_tag, score)
        return delivered

    async def _restore_undeliverable(
        self,
        queue: str,
        delivery_tag: str,
        score: float,
    ) -> None:
        """Put back a message popped for a queue that no longer has a consumer.

        Unlike `_restore_to_queues` this is not a cancellation path, so it is
        worth a warning: it means a `basic_cancel` raced an in-flight consume.
        """
        logger.warning(
            "No consumer for %s when message %s was delivered; restoring it. "
            "A basic_cancel raced an in-flight consume.",
            queue,
            delivery_tag,
        )
        self._forget_delivery(delivery_tag)
        await self._restore_to_queues({queue: {delivery_tag: score}})

    async def _restore_to_queues(self, scores: dict[str, dict[str, float]]) -> None:
        """Put popped tags, with their scores, back on the ZSETs of their queues. Best-effort recovery."""
        try:
            for queue, tags in scores.items():
                await self.client.zadd(self._queue_key(queue), tags)
        except Exception as exc:
            # Reported rather than raised so the cancellation is not masked; the
            # messages stay in messages_index and the sweep re-enqueues them.
            logger.warning(
                "Could not put %d message(s) back on %s; the visibility timeout restores them: %s",
                sum(map(len, scores.values())),
                ", ".join(map(repr, scores)),
                exc,
                exc_info=_unless_connection_lost(exc),
            )

    async def _slow_consume(self, queues: list[str], timeout: float) -> bool:
        """SLOW mode: blocking BZMPOP, then the script claims what it popped."""
        if self._room() == 0:
            return False
        queue_keys = [self._queue_key(q) for q in queues]

        # Taken before the pop, as a popped message is outside the window until it is claimed.
        self._claims_in_flight += 1
        try:
            result = await self.client.bzmpop(
                timeout,
                len(queue_keys),
                queue_keys,
                min=True,
            )

        finally:
            self._claims_in_flight -= 1
            self._slot_freed.set()
        if not result:
            return False

        # There can be more behind it.
        self._consume_fast_mode = True
        queue_key_raw, members = result
        queue_key = queue_key_raw.decode() if isinstance(queue_key_raw, bytes) else queue_key_raw
        delivery_tag_raw, score = members[0]
        delivery_tag = delivery_tag_raw.decode() if isinstance(delivery_tag_raw, bytes) else delivery_tag_raw
        claimed = await self._claim(queues, (queue_key, float(score), delivery_tag))
        return claimed and await self._deliver_buffered()

    def _parse_consume_result(self, result: list) -> tuple[str, str, bytes, int, float]:
        """Parse the result from consume_message Lua script.

        Returns (queue_name, delivery_tag, payload, delivery_count, score). The payload stays
        undecoded: one that is not UTF-8 would take the rest of its batch down here.
        """
        queue_name = result[0].decode() if isinstance(result[0], bytes) else result[0]
        delivery_tag = result[1].decode() if isinstance(result[1], bytes) else result[1]
        delivery_count = int(result[3] or 0)
        return queue_name, delivery_tag, result[2], delivery_count, float(result[4])

    async def _remember_stream_position(self, exchange: str) -> None:
        """Note where a fanout stream ends, so the reader can resume from it.

        Without a recorded position the read asks for ``$``, which is the end
        of the stream at the moment that read runs, not at the moment the
        queue subscribed. Everything published in the gaps between reads is
        then skipped: a control command or an event published while the worker
        was between two `drain_events` calls simply never arrives.
        """
        stream_key = self._fanout_stream_key(exchange)
        if stream_key in self._stream_offsets:
            return
        last = await self.client.xrevrange(stream_key, count=1)
        if not last:
            self._stream_offsets[stream_key] = "0-0"
            return
        last_id = last[0][0]
        self._stream_offsets[stream_key] = last_id.decode() if isinstance(last_id, bytes) else last_id

    async def _xread_wait(self, timeout: float) -> bool:
        """Wait for fanout messages from Redis Streams."""
        streams: dict[str, str] = {}
        for queue in self.active_fanout_queues:
            if queue in self._fanout_queues:
                exchange, _ = self._fanout_queues[queue]
                stream_key = self._fanout_stream_key(exchange)
                # "$" only as a fallback: a subscribed queue has its position
                # recorded and everything published since is still to come.
                streams[stream_key] = self._stream_offsets.get(stream_key, "$")

        if not streams:
            return False

        # block=None is a non-blocking read; block=0 would block forever, so a
        # wait under a millisecond rounds up to one rather than down to that.
        result = await self.subclient.xread(
            streams,
            count=1,
            block=math.ceil(timeout * 1000) if timeout > 0 else None,
        )

        if not result:
            return False

        for stream_bytes, messages in result:
            stream_key = stream_bytes.decode() if isinstance(stream_bytes, bytes) else stream_bytes
            for message_id, fields in messages:
                self._stream_offsets[stream_key] = message_id.decode() if isinstance(message_id, bytes) else message_id

                payload = fields.get(b"payload") or fields.get("payload")
                if not payload:
                    continue

                # One read serves every queue that is bound to the exchange.
                queues = [
                    queue
                    for queue, (exchange, _) in self._fanout_queues.items()
                    if queue in self.active_fanout_queues and self._fanout_stream_key(exchange) == stream_key
                ]
                delivered = False
                failure: Exception | None = None
                for queue in queues:
                    delivery_tag = self._next_delivery_tag()
                    message = self._create_message(queue, payload, delivery_tag)
                    message.properties["delivery_tag"] = delivery_tag
                    self._fanout_tags.add(delivery_tag)
                    try:
                        if await self._deliver_to_consumer(queue, message):
                            delivered = True
                        else:
                            # Nothing to restore to, as the stream offset has moved.
                            self._fanout_tags.discard(delivery_tag)
                    except Exception as error:
                        # The other queues first, as nobody reads this again.
                        failure = failure or error
                if failure is not None:
                    raise failure
                return delivered

        return False

    # ---- message creation / delivery ---------------------------------------

    def _create_message(
        self,
        queue: str,
        data: bytes,
        delivery_tag: str,
        delivery_count: int = 0,
        accept: AbstractSet[str] | None = None,
    ) -> Message:
        """Create a Message from the stored payload.

        The AMQP redelivery flags are derived from ``delivery_count`` rather than
        a stored field of their own, so every path that can redeliver moves one
        counter. ``delivery_info['redelivered']`` is where kombu's own redis
        transport puts the flag and the only place celery looks for it when
        applying ``worker_deduplicate_successful_tasks``.

        ``accept`` is the set of content types the caller will deserialise, and
        it has to reach the message: it is what stops a body arriving in a
        format the application never agreed to read.
        """
        envelope = decode_envelope(data, queue)
        headers = envelope.headers
        if delivery_count > 0:
            headers["x-delivery-count"] = delivery_count

        return Message(
            body=envelope.body,
            delivery_tag=delivery_tag,
            content_type=envelope.content_type,
            content_encoding=envelope.content_encoding,
            delivery_info=delivery_info(envelope, queue, redelivered=delivery_count > 0),
            properties=envelope.properties,
            headers=headers,
            accept=accept,
            channel=self,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )

    async def _deliver_to_consumer(
        self,
        queue: str,
        message: Message,
    ) -> bool:
        """Find matching consumer and deliver message.

        Returns False when the queue has no consumer any more. A consume
        iteration captures its queue list when it starts and then blocks in
        Redis for up to ``block_timeout``, so a ``basic_cancel`` landing in
        that window pops a message nobody is listening for. Callers put it
        back rather than leaving it invisible until the visibility timeout,
        which would also count a redelivery against ``delivery_limit``.
        """
        # Every message this transport builds carries a delivery tag.
        delivery_tag: str = message.delivery_tag  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        for q, callback, no_ack in self._consumers.values():
            if q == queue:
                if not no_ack:
                    self._delivered[delivery_tag] = (queue, message)
                elif delivery_tag not in self._fanout_tags:
                    # Only now that somebody takes it, and before the callback, as RabbitMQ does.
                    await self._remove_acked(queue, delivery_tag)

                try:
                    body = message.decode()
                except ContentDisallowed:
                    # Only the consumer knows what it accepts, and decodes it again.
                    body = message.body
                except Exception:
                    # The consumer gets the raw body; the transport cannot know
                    # which content types this consumer accepts.
                    logger.warning(
                        "Could not decode message %s on queue %r; passing the raw body.",
                        delivery_tag,
                        queue,
                        exc_info=True,
                    )
                    body = message.body

                _delivering_task.set(asyncio.current_task())
                try:
                    result = callback(body, message)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    if delivery_tag in self._delivered:
                        self._failed_tags.add(delivery_tag)
                    raise
                finally:
                    if no_ack:
                        # No ack will come to drop the tag, and gossip gets one per event.
                        self._fanout_tags.discard(delivery_tag)
                return True
        return False

    # ---- ack / reject / recover -------------------------------------------

    def _forget_delivery(self, delivery_tag: str) -> tuple[str, Message] | None:
        """Stop tracking a delivery, which frees its slot in the prefetch window.

        Callers run it before their own round-trip to Redis, so an iteration
        waiting for room claims the next message meanwhile.
        """
        self._failed_tags.discard(delivery_tag)
        entry = self._delivered.pop(delivery_tag, None)
        if entry is not None:
            self._slot_freed.set()
        return entry

    async def basic_ack(self, delivery_tag: str, multiple: bool = False) -> None:
        if delivery_tag in self._fanout_tags:
            self._fanout_tags.discard(delivery_tag)
            self._forget_delivery(delivery_tag)
            return

        entry = self._forget_delivery(delivery_tag)
        if entry:
            queue, _ = entry
            await self._remove_acked(queue, delivery_tag)

    async def _remove_acked(self, queue: str, delivery_tag: str) -> None:
        """Delete an acked message from Redis, with the others acked alongside it.

        One ack script call per message was a round trip per task, the largest
        single cost of a worker's consumer loop. The first ack of a pass of the
        event loop opens a batch and starts the task that sends it; every ack
        made before that task runs joins the batch, and the batch goes out as
        one script call. Each caller still returns only once its own message
        is gone from Redis, and sees the error if the batch failed for good.
        """
        batch = self._ack_batch
        if batch is None or len(batch[0]) >= MAX_ACK_BATCH:
            loop = asyncio.get_running_loop()
            done = loop.create_future()
            # Every waiter reads the outcome through a shield, and one that
            # was cancelled never does, which asyncio would log as never
            # retrieved.
            done.add_done_callback(_consume_outcome)
            batch = self._ack_batch = ([], done)
            # Not loop.create_task: an eager task would send the batch before anybody has joined it.
            flush = asyncio.Task(self._flush_acked(batch), loop=loop)
            self._ack_flushes.add(flush)
            flush.add_done_callback(partial(self._acked_flushed, batch))
        batch[0].append((queue, delivery_tag))
        # Shielded: a caller that is cancelled while waiting must not cancel
        # the batch for everyone else in it.
        await asyncio.shield(batch[1])

    def _acked_flushed(self, batch: tuple[list[tuple[str, str]], asyncio.Future], flush: asyncio.Task) -> None:
        """Release a batch however its task ended, cancelled before it ran included."""
        self._ack_flushes.discard(flush)
        if self._ack_batch is batch:
            self._ack_batch = None
        if not batch[1].done():
            batch[1].cancel()

    async def _flush_acked(self, batch: tuple[list[tuple[str, str]], asyncio.Future]) -> None:
        acked, done = batch
        # Acks made from here on open the next batch.
        if self._ack_batch is batch:
            self._ack_batch = None
        keys: list[str] = []
        for queue, delivery_tag in acked:
            keys += (self._messages_index_key(queue), self._message_key(delivery_tag), self._queue_key(queue))
        deadline = monotonic() + ACK_RETRY_WINDOW
        try:
            while True:
                try:
                    script = await self._get_ack_script()
                    await script(keys=keys, args=[delivery_tag for _, delivery_tag in acked])
                    break
                except _redis_connection_errors:
                    # These tasks are done, and run again without their ack. It may have
                    # arrived already, but a second one finds nothing to delete.
                    if monotonic() >= deadline:
                        raise
                    await asyncio.sleep(ACK_RETRY_PAUSE)
        except asyncio.CancelledError:
            done.cancel()
            raise
        except Exception as exc:
            done.set_exception(exc)
        else:
            done.set_result(None)

    async def basic_reject(
        self,
        delivery_tag: str,
        requeue: bool = True,
    ) -> None:
        if delivery_tag in self._fanout_tags:
            self._fanout_tags.discard(delivery_tag)
            self._forget_delivery(delivery_tag)
            return

        entry = self._forget_delivery(delivery_tag)
        if entry:
            queue, _ = entry
            if requeue:
                await self._requeue_by_tag(delivery_tag, leftmost=True)
            else:
                await self._remove_acked(queue, delivery_tag)

    async def _restore_prefetch_buffer(self, queue: str | None = None) -> None:
        """Put back messages claimed for this channel but never handed out.

        The loop re-reads the buffer on every pass, so a consume iteration
        that finishes during a restore has its claim picked up here too.
        """
        while True:
            scores: dict[str, dict[str, float]] = {}
            keep: deque[tuple[str, str, bytes, int, float]] = deque()
            for claimed in self._prefetch_buffer:
                if queue is None or claimed[0] == queue:
                    scores.setdefault(claimed[0], {})[claimed[1]] = claimed[4]
                else:
                    keep.append(claimed)
            if not scores:
                break
            self._prefetch_buffer = keep
            await self._restore_to_queues(scores)
        self._slot_freed.set()

    async def basic_recover(self, requeue: bool = True) -> None:
        if not requeue:
            raise NotImplementedError("Does not support recover(requeue=False)")
        await self._restore_prefetch_buffer()
        for delivery_tag in list(self._delivered):
            if delivery_tag not in self._fanout_tags:
                await self._requeue_by_tag(delivery_tag, leftmost=True)
        self._delivered.clear()
        self._fanout_tags.clear()
        self._failed_tags.clear()
        self._slot_freed.set()

    async def _requeue_by_tag(
        self,
        delivery_tag: str,
        leftmost: bool = False,
        counted: bool = True,
        client: Any = None,
    ) -> bool:
        """Requeue a rejected message to its queue using Lua script.

        The Lua script atomically reads the routing_key (queue) from the message
        hash, adds the message back to that queue with NX flag, and updates
        the messages_index with a new queue_at score. It also enforces
        ``delivery_limit``, since a consumer rejecting in a tight loop never
        lets the sweep see the message come due. ``counted=False`` leaves that
        limit alone, for messages that only go back because the channel closes.
        ``client`` can be a pipeline, which has no result yet.

        Returns False when the message was not found or was dropped at the
        delivery limit.
        """
        message_key = self._message_key(delivery_tag)

        script = await self._get_requeue_script()
        result = await script(
            keys=[message_key],
            args=[
                1 if leftmost else 0,
                PRIORITY_SCORE_MULTIPLIER,
                -1 if self._message_ttl < 0 else int(self._message_ttl * 1000),
                self._global_keyprefix,
                QUEUE_KEY_PREFIX,
                MESSAGE_KEY_PREFIX,
                self._visibility_timeout + self._requeue_check_interval,
                MESSAGES_INDEX_PREFIX,
                -1 if self._delivery_limit is None else self._delivery_limit,
                1 if counted else 0,
            ],
            client=client,
        )
        if result == -1:
            logger.warning(
                "Dropped message %s: requeue would exceed delivery_limit=%s.",
                delivery_tag,
                self._delivery_limit,
            )
            return False
        return bool(result)

    # ---- periodic background tasks ----------------------------------------

    def _start_periodic_tasks(self) -> None:
        """Start background tasks if not already running."""
        if self._enqueue_task is None or self._enqueue_task.done():
            self._enqueue_task = asyncio.ensure_future(
                self._periodic_enqueue_due(),
            )
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.ensure_future(
                self._periodic_heartbeat(),
            )

    async def _periodic_enqueue_due(self) -> None:
        """Enqueue delayed and timed-out messages when they are due."""
        while not self._closed:
            self._sweep_wanted.clear()
            now = monotonic()
            # Not all of them, or one queue with messages that come due keeps every worker at all queues.
            due = [queue for queue in self._regular_queues() if self._sweep_at.get(queue, 0) <= now]
            try:
                await self._enqueue_due_messages(due)
            except Exception:
                logger.exception("Error in periodic enqueue")
                self._sweep_at.update(dict.fromkeys(due, now + FAILED_SWEEP_PAUSE))
            next_at = min((self._sweep_at.get(queue, 0) for queue in self._regular_queues()), default=math.inf)
            pause = min(next_at - monotonic(), self._requeue_check_interval)
            rest = min(MIN_SWEEP_PAUSE, self._requeue_check_interval)
            await asyncio.sleep(rest)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._sweep_wanted.wait(), pause - rest)

    async def _periodic_heartbeat(self) -> None:
        """Periodically update message index scores (visibility heartbeat)."""
        interval = self._visibility_timeout / 3
        while not self._closed:
            try:
                await asyncio.sleep(interval)
                if self._closed:
                    break
                await self._update_messages_index()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in periodic heartbeat")

    async def _periodic_refresh_expires(self) -> None:
        """Periodically refresh PEXPIRE on queues with x-expires."""
        if not self._expires:
            return
        min_ttl_ms = min(self._expires.values())
        interval = min_ttl_ms / 2 / 1000  # ms → s, ÷2
        while not self._closed:
            try:
                await asyncio.sleep(interval)
                if self._closed:
                    break
                await self._refresh_queue_expires()
                # On its own, as a large backlog takes longer than a short x-expires.
                if self._renew_task is None or self._renew_task.done():
                    self._renew_task = asyncio.ensure_future(self._renew_all_messages())
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in periodic expires refresh")

    def _update_expires_task(self) -> None:
        """(Re)start the expires refresh task when TTL config changes."""
        if self._expires_task is not None and not self._expires_task.done():
            self._expires_task.cancel()
        if self._expires:
            self._expires_task = asyncio.ensure_future(
                self._periodic_refresh_expires(),
            )

    async def _enqueue_due_messages(self, active_queues: list[str] | None = None) -> SweepStats:
        """Run Lua script to enqueue the messages whose queue_at has passed, until none is left."""
        # Same predicate the consume path uses, and deliberately the same
        # order-preserving dedupe: a set here made the sweep visit queues in
        # hash order, so which backlog got restored first under the batch limit
        # differed between two workers with identical configuration.
        if active_queues is None:
            active_queues = self._regular_queues()
        if not active_queues:
            return SweepStats()

        totals = SweepStats()
        script = await self._get_enqueue_script()

        # Compute delivery_limit arg (-1 = no limit)
        limit = -1 if self._delivery_limit is None else self._delivery_limit

        while active_queues:
            unfinished = []
            # One batch of each per round, so a large backlog does not hold up the other queues.
            for queue in active_queues:
                try:
                    result = await script(
                        keys=[self._messages_index_key(queue), self._queue_key(queue)],
                        args=[
                            self._requeue_check_interval,
                            REQUEUE_BATCH_LIMIT,
                            self._visibility_timeout + self._requeue_check_interval,
                            PRIORITY_SCORE_MULTIPLIER,
                            self._prefixed(MESSAGE_KEY_PREFIX),
                            limit,
                            DROPPED_REPORT_LIMIT,
                        ],
                    )
                except Exception as exc:
                    # One unreachable or misbehaving queue must not cost the
                    # others their sweep.
                    logger.warning(
                        "Failed to enqueue due messages for queue %s, will retry in %.0fs: %s",
                        queue,
                        FAILED_SWEEP_PAUSE,
                        exc,
                        exc_info=_unless_connection_lost(exc),
                    )
                    self._sweep_at[queue] = monotonic() + FAILED_SWEEP_PAUSE
                    continue
                enqueued, dropped, redelivered, orphaned, dropped_payloads, next_in_ms = result
                self._log_sweep(queue, dropped, redelivered, orphaned, dropped_payloads)
                if next_in_ms:
                    self._sweep_at[queue] = monotonic() + next_in_ms / 1000
                else:
                    unfinished.append(queue)
                totals = SweepStats(
                    totals.enqueued + enqueued,
                    totals.dropped + dropped,
                    totals.redelivered + redelivered,
                    totals.orphaned + orphaned,
                )
            active_queues = unfinished

        return totals

    def _log_sweep(self, queue: str, dropped: int, redelivered: int, orphaned: int, dropped_payloads: list) -> None:
        if dropped:
            # The script deleted these hashes, so this line is the only
            # remaining trace of the messages.
            described = ", ".join(self._describe_message(payload) for payload in dropped_payloads)
            if dropped > len(dropped_payloads):
                described += ", ..."
            logger.error(
                "Queue %s: %d message(s) dropped after reaching the delivery limit of %s: %s",
                queue,
                dropped,
                self._delivery_limit,
                described,
            )
        if redelivered:
            logger.info(
                "Queue %s: %d message(s) redelivered after their visibility timeout expired.",
                queue,
                redelivered,
            )
        if orphaned:
            logger.info(
                "Queue %s: removed %d orphaned index entries (message already acked or expired).",
                queue,
                orphaned,
            )

    @staticmethod
    def _describe_message(payload: bytes | str) -> str:
        """Name a payload for a log line, its hash being already deleted."""
        try:
            message = json_loads(
                payload.decode("utf-8", "replace") if isinstance(payload, bytes) else payload,
            )
            headers = message.get("headers") or {}
            task = headers.get("task")
            task_id = headers.get("id")
            if task or task_id:
                return f"{task or '<unknown task>'} (id {task_id or '?'})"
            delivery_tag = (message.get("properties") or {}).get("delivery_tag")
            if delivery_tag:
                return f"<non-task message {delivery_tag}>"
        except Exception:
            logger.debug("Could not decode a dropped message payload for logging.", exc_info=True)
        return "<undecodable message>"

    async def _update_messages_index(self) -> None:
        """Push back the requeue deadline of the delivered and the buffered messages.

        A buffered message the sweep put back would run twice.
        """
        held = [(queue, tag) for tag, (queue, _) in self._delivered.items() if tag not in self._fanout_tags]
        held += [(claimed[0], claimed[1]) for claimed in self._prefetch_buffer]
        auto_delete = [queue for queue in self._regular_queues() if self._shares_auto_delete(queue)]
        if not held and not auto_delete:
            return
        # By the clock of the server, like every other deadline in the index.
        seconds, _ = await self.client.time()
        queue_at = seconds + self._visibility_timeout + self._requeue_check_interval
        async with self.client.pipeline(transaction=False) as pipe:
            for queue, tag in held:
                # XX = only update if member already exists
                await pipe.zadd(self._messages_index_key(queue), {tag: queue_at}, xx=True)
            for queue in auto_delete:
                await self._hold_queue(pipe, queue, queue_at)
            await pipe.execute()

    async def _refresh_queue_expires(self) -> None:
        """Refresh the queue, index and binding keys of queues with x-expires.

        A binding lives exactly as long as some channel keeps rescoring it. The
        rescore also re-adds a member another process pruned while this one was
        stalled, so a queue that is still declared here keeps its route.
        """
        if not self._expires:
            return
        now = time()
        touch: set[tuple[str, str]] = set()
        async with self.client.pipeline(transaction=False) as pipe:
            for queue in self._expires:
                await self._extend_queue(pipe, queue)
                # GT, as in _put_message: never pull a deadline backwards that
                # another channel pushed further out.
                stale_at = self._binding_stale_at(queue, now=now)
                for exchange, member in self._binding_members.get(queue, ()):
                    await pipe.zadd(self._binding_key(exchange), {member: stale_at}, gt=True)
                    touch.add((exchange, queue))
            await pipe.execute()
        # Off the pipeline because the bootstrap needs the PTTL reply:
        # PEXPIRE GT declines on a key that lost its TTL.
        for exchange, queue in touch:
            await self._touch_binding_key(exchange, queue)

    async def _renew_all_messages(self) -> None:
        for queue in list(self._expires):
            try:
                await self._renew_messages(queue)
            except Exception:
                logger.warning(
                    "Failed to renew the messages of queue %s, will retry with the next refresh",
                    queue,
                    exc_info=True,
                )

    async def _renew_messages(self, queue: str) -> None:
        """Renew the TTL of all messages of a queue with x-expires, unless a channel did so lately."""
        lifetime_ms = self._message_lifetime_ms(queue)
        if lifetime_ms is None:
            return
        # Celery declares the queue with every publish, so not a script call each time.
        renewed_ms, renew_at = self._renewed.get(queue, (0, 0.0))
        if renewed_ms >= lifetime_ms and monotonic() < renew_at:
            return
        script = await self._get_renew_messages_script()
        cursor = 0
        while True:
            cursor = int(
                await script(
                    keys=[self._messages_index_key(queue), self._messages_renewed_key(queue)],
                    args=[
                        cursor,
                        MESSAGE_RENEWAL_BATCH,
                        lifetime_ms,
                        self._prefixed(MESSAGE_KEY_PREFIX),
                        int(MESSAGE_RENEWAL_INTERVAL * 1000),
                        int(MESSAGE_RENEWAL_CLAIM * 1000),
                    ],
                )
            )
            if not cursor:
                self._renewed[queue] = (lifetime_ms, monotonic() + MESSAGE_RENEWAL_INTERVAL)
                return

    # ---- get() and close() ------------------------------------------------

    async def get(
        self,
        queue: str,
        no_ack: bool = False,
        accept: AbstractSet[str] | None = None,
    ) -> Message | None:
        """Fetch one message without blocking, or None when the queue is empty.

        A broker failure is not an empty queue: the script call is left to
        raise, so a caller such as ``SimpleQueue.get_nowait`` reports the
        outage instead of a spurious ``Empty``.
        """
        script = await self._get_consume_script()
        result = await script(
            keys=[self._queue_key(queue)],
            args=[
                self._global_keyprefix,
                MESSAGE_KEY_PREFIX,
                self._visibility_timeout + self._requeue_check_interval,
                MESSAGES_INDEX_PREFIX,
                1,
                1 if no_ack else 0,
                "",
                "",
                0,
                queue,
            ],
        )

        if not result:
            return None

        queue_name, delivery_tag, payload, delivery_count, _ = self._parse_consume_result(result)
        message = self._create_message(queue_name, payload, delivery_tag, delivery_count, accept)
        if not no_ack:
            self._delivered[delivery_tag] = (queue_name, message)
        return message

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._closing = True
        # An iteration waiting for room would otherwise hold up the drain below.
        self._slot_freed.set()
        # Deregister first: celery opens a channel per unit of work on some paths,
        # and doing it here also covers a close cancelled while draining.
        self._transport.forget_channel(self)

        # Let iterations finish within `block_timeout` so an in-flight pop is
        # delivered, then cancel a hung one; the visibility sweep recovers what that strands.
        # One that failed already is included, or asyncio logs its error as never retrieved.
        # One whose callback closes the channel, as a publish that reconnects does, waits for this.
        consumer_tasks = [
            t
            for t in (self._consume_iter_task, self._xread_iter_task)
            if t is not None and t is not _delivering_task.get()
        ]
        if consumer_tasks:
            drain_timeout = self._block_timeout + CLOSE_DRAIN_HEADROOM
            try:
                await asyncio.wait_for(
                    asyncio.gather(*consumer_tasks, return_exceptions=True),
                    timeout=drain_timeout,
                )
            except TimeoutError:
                logger.warning(
                    "consumer iterations did not drain within %.1fs at close "
                    "(block_timeout=%.1fs + headroom=%.1fs); cancelling them. "
                    "In-flight messages may be stranded until the "
                    "visibility timeout restores them.",
                    drain_timeout,
                    self._block_timeout,
                    CLOSE_DRAIN_HEADROOM,
                )
                for task in consumer_tasks:
                    task.cancel()
                await asyncio.gather(*consumer_tasks, return_exceptions=True)
        self._consume_iter_task = None
        self._xread_iter_task = None

        # Cancel periodic tasks
        periodic_tasks = [
            t for t in (self._enqueue_task, self._heartbeat_task, self._expires_task, self._renew_task) if t is not None
        ]
        for periodic_task in periodic_tasks:
            periodic_task.cancel()
        await asyncio.gather(*periodic_tasks, return_exceptions=True)

        # One limit for all of it: with a server that went silent, every single
        # command would wait for the socket timeout.
        limit = self._block_timeout + CLOSE_DRAIN_HEADROOM
        try:
            async with asyncio.timeout(limit):
                await self._hand_back()
        except TimeoutError:
            logger.warning(
                "Redis did not take back the messages of a channel within %.1fs at close; "
                "the visibility timeout restores the rest.",
                limit,
            )
        self._delivered.clear()
        self._fanout_tags.clear()
        self._consumers.clear()

    async def _hand_back(self) -> None:
        """Return what this channel holds, and leave its auto-delete queues."""
        await self._restore_prefetch_buffer()

        # The acks on their way must land, and gather would cancel them along with a cancelled close.
        while self._ack_flushes:
            await asyncio.wait(set(self._ack_flushes))

        # Requeue unacked messages. The snapshot is iterated across awaits and
        # basic_ack runs on the same loop, so a tag can be acked mid-drain;
        # skipping it then keeps the intent explicit rather than relying on the
        # requeue script's missing-hash guard to no-op.
        errors = []
        try:
            await self._return_lost_claims()
        except Exception as exc:
            errors.append(exc)
        for delivery_tag in list(self._delivered):
            if delivery_tag not in self._fanout_tags and delivery_tag in self._delivered:
                try:
                    # One that always fails must reach the delivery limit some day.
                    failed = delivery_tag in self._failed_tags
                    await self._requeue_by_tag(delivery_tag, leftmost=True, counted=failed)
                except Exception as exc:
                    errors.append(exc)
        if errors:
            logger.warning(
                "Could not return all unacked messages, the visibility timeout restores them. %d error(s), the first: %r",
                len(errors),
                errors[0],
            )

        for queue in self._regular_queues():
            if self._shares_auto_delete(queue):
                await self._leave_queue(queue)


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


_Channel = Channel


class Transport(BaseTransport):
    """Pure asyncio Valkey/Redis transport with priority queues, reliable fanout, and delayed delivery.

    Uses two clients:
    - Main client for BZMPOP, sorted set ops, hash ops, publish
    - Sub-client dedicated to XREAD BLOCK for fanout streams

    Supports both valkey-py and redis-py. The URL scheme selects which library
    to prefer (with fallback if only one is installed).
    """

    Channel = _Channel  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    default_port = 6379
    connect_timeout_option = "socket_connect_timeout"

    driver_type = "redis"
    driver_name = "redis"

    connection_errors = (
        BaseTransport.connection_errors
        + (
            ConnectionRefusedError,
            TimeoutError,
        )
        + _redis_connection_errors
    )

    channel_errors = BaseTransport.channel_errors + _redis_channel_errors

    def __init__(
        self,
        url: str = "redis://localhost:6379",
        **options: Any,
    ) -> None:
        self._lib = resolve_lib(url)
        self._aiolib = resolve_async_lib(url)
        self._pool_class = _pool_class(self._aiolib)
        self.driver_name = self._lib.__name__

        super().__init__(url, **options)
        self._url = normalize_url(self._url, self._lib)
        self._client = None
        self._subclient = None
        self._channels: list[Channel] = []
        self._exchanges: dict[str, dict] = {}
        self._connected = False
        self._db = _parse_db_from_url(url)
        #: Serialises connect against close and a second connect, so two callers
        #: racing for the first channel cannot each build and orphan a client pair.
        self._lock = asyncio.Lock()

    #: Options this transport consumes itself. Of the rest of ``transport_options``,
    #: what the client library knows goes to ``from_url``.
    _TRANSPORT_ONLY_OPTIONS = frozenset(
        {
            "block_timeout",
            "credential_provider",
            "delivery_limit",
            "fanout_prefix",
            "global_keyprefix",
            "message_ttl",
            "queue_expires",
            "requeue_check_interval",
            "stream_maxlen",
            "visibility_timeout",
        },
    )

    def _client_kwargs(self) -> dict[str, Any]:
        """The options for the client library, with a socket timeout that fits the block.

        redis-py and valkey-py read a reply under their own socket timeout,
        five seconds by default, and pass no separate deadline for a blocking
        command. A BZMPOP or XREAD blocking longer than that fails with a read
        timeout and the connection is dropped, which with the default
        ``block_timeout`` of ten seconds is every blocking consume on an idle
        queue. So the socket timeout is derived from the block unless the
        caller set one, and a setting that is too short is refused rather than
        breaking the consume loop.
        """
        kwargs = {k: v for k, v in self._options.items() if k not in self._TRANSPORT_ONLY_OPTIONS}
        known = _connection_options(self._connection_class())
        unknown = tuple(sorted(kwargs.keys() - known))
        if tls := [name for name in unknown if name == "ssl" or name.startswith("ssl_")]:
            # Not only a warning, as somebody relies on these.
            raise ValueError(
                f"Cannot use the transport options {', '.join(tls)}: TLS needs a rediss:// or valkeys:// URL, "
                f"and {self._lib.__name__}-py has to know the option.",
            )
        if unknown:
            _warn_without_effect(unknown)
            kwargs = {k: v for k, v in kwargs.items() if k in known}
        kwargs.setdefault("max_connections", DEFAULT_MAX_CONNECTIONS)
        if "ssl_cert_reqs" in kwargs:
            kwargs["ssl_cert_reqs"] = client_cert_reqs(kwargs["ssl_cert_reqs"])
        if "ssl_check_hostname" in known and self._configured("ssl_cert_reqs", "required") not in _NO_CERTIFICATE:
            # valkey-py takes the certificate of any host unless it is told not to.
            kwargs.setdefault("ssl_check_hostname", True)
        block_timeout = _duration_option(self._options, "block_timeout", DEFAULT_BLOCK_TIMEOUT)
        configured = self._configured("socket_timeout")
        if configured is None:
            kwargs["socket_timeout"] = block_timeout + SOCKET_TIMEOUT_HEADROOM
        elif float(configured) <= block_timeout:
            raise ValueError(
                f"socket_timeout ({configured}s) must be greater than block_timeout "
                f"({block_timeout}s), or every blocking consume ends in a read "
                "timeout and a dropped connection",
            )
        return kwargs

    def _connection_class(self) -> Any:
        """The class of the client library that ``from_url`` takes for the connections."""
        scheme = url_to_parts(self._url).scheme
        library = self._lib.asyncio
        if scheme == "unix":
            return library.UnixDomainSocketConnection
        return library.SSLConnection if scheme in ("rediss", "valkeys") else library.Connection

    def _configured(self, option: str, default: Any = None) -> Any:
        """What the caller set for an option of the client. The URL wins, as in ``from_url``."""
        return url_to_parts(self._url).query.get(option, self._options.get(option, default))

    def _process_credential_provider(self) -> dict[str, Any]:
        """Process credential_provider option and return extra kwargs for Redis client.

        Accepts a CredentialProvider instance or a dotted import path string.
        When set, returns credential_provider kwarg (username/password in URL
        are still used by from_url but credential_provider takes precedence).
        """
        credential_provider = self._options.get("credential_provider")
        if credential_provider is None:
            return {}

        if isinstance(credential_provider, str):
            # Import dotted path
            from kombu.utils.imports import symbol_by_name

            credential_provider_cls = symbol_by_name(credential_provider)
            credential_provider = credential_provider_cls()

        # Validate using the resolved library's CredentialProvider
        try:
            CredentialProvider = self._lib.CredentialProvider
        except (AttributeError, ImportError):  # fmt: skip
            CredentialProvider = None

        if CredentialProvider is not None and not isinstance(credential_provider, CredentialProvider):
            raise ValueError(
                "credential_provider must be an instance of "
                f"{CredentialProvider.__module__}.CredentialProvider (or a subclass)",
            )

        return {"credential_provider": credential_provider}

    async def connect(self) -> None:
        async with self._lock:
            if self._connected:
                return

            client_kw = self._client_kwargs()
            client_kw.update(self._process_credential_provider())

            # Built into locals and published only once both answer; until then
            # nothing else can reach their pools, so a failure must close them here.
            clients: list[Any] = []
            try:
                for _ in range(2):
                    # No limit on the wait: running into one raises a connection
                    # error, for which the client would close a healthy connection.
                    pool = self._pool_class.from_url(self._url, decode_responses=False, timeout=None, **client_kw)
                    follow_token_rotation(client_kw.get("credential_provider"), pool)
                    clients.append(self._aiolib.Redis.from_pool(pool))
                    await clients[-1].ping()
            except BaseException:
                await self._aclose_clients(clients)
                raise

            self._client, self._subclient = clients
            self._connected = True
            logger.debug("Connected via %s at %s (dual clients)", self._lib.__name__, maybe_sanitize_url(self._url))

    async def close(self) -> None:
        async with self._lock:
            channels, self._channels = self._channels, []
            # Closed to new work, but the clients stay up for the drain: a
            # channel requeues, restores prefetch and deletes queues as it goes.
            self._connected = False
            try:
                # All at once, or one that waits for a callback would leave the
                # rest open when the caller stops waiting.
                outcomes = await asyncio.gather(*(channel.close() for channel in channels), return_exceptions=True)
            finally:
                # Draining a channel can be cancelled or can fail on a broker
                # that has gone away. Either way the sockets go.
                clients = [c for c in (self._subclient, self._client) if c is not None]
                self._client = self._subclient = None
                await self._aclose_clients(clients)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

    @staticmethod
    async def _aclose_clients(clients: list[Any]) -> None:
        for client in clients:
            client.connection_pool.closed = True
        for client in clients:
            try:
                await client.aclose()
            except Exception:
                # Reported rather than raised: another error may already be on
                # its way out, or the rest of the shutdown still has to happen.
                logger.warning("Could not close a Redis client.", exc_info=True)

    def forget_channel(self, channel: _Channel) -> None:
        """Drop a channel that has closed itself."""
        if channel in self._channels:
            self._channels.remove(channel)

    async def create_channel(self) -> _Channel:  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        await self.connect()
        channel = Channel(self)
        async with self._lock:
            self._channels.append(channel)
        return channel

    @property
    def is_connected(self) -> bool:
        return self._connected and self._client is not None

    def driver_version(self) -> str:
        try:
            return self._lib.__version__
        except AttributeError:
            return "N/A"
