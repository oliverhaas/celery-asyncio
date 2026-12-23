"""Pure asyncio AMQP transport using aio-pika.

This transport wraps aio-pika (a high-level AMQP 0.9.1 client library built
on aiormq) to provide native AMQP support. All exchange, queue, and binding
management is handled server-side by the broker (e.g. RabbitMQ).

Connection String
=================
.. code-block::

    amqp://[USER:PASSWORD@]HOST[:PORT][/VHOST]
    amqps://[USER:PASSWORD@]HOST[:PORT][/VHOST]

Transport Options
=================
* ``prefetch_count``: how many unacknowledged messages the broker may have
  outstanding per consumer (default: 0, unlimited). This is the only
  backpressure AMQP offers a consumer: RabbitMQ answers ``channel.flow`` with
  NOT_IMPLEMENTED, so a consumer that sets no prefetch is sent the whole queue.
* ``publisher_confirms``: Enable publisher confirms (default: True)
* ``heartbeat``: AMQP heartbeat interval in seconds, 0 for none
* ``connection_timeout``: seconds to wait for the connection and for the
  broker's answers to it
* ``ssl``: True, an :class:`ssl.SSLContext`, or a mapping of ``ca_certs``,
  ``certfile``, ``keyfile`` and ``cert_reqs`` as kombu spells them. Each
  makes the connection TLS, whichever scheme the URL names.
"""

import asyncio
import base64
import math
import ssl
import time
import uuid
import weakref
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if TYPE_CHECKING:
    import aio_pika
    import aio_pika.abc
    from aiormq import exceptions as aiormq_exc
    from aiormq.abc import DeliveredMessage
else:
    try:
        import aio_pika
        import aio_pika.abc
        from aiormq import exceptions as aiormq_exc
        from aiormq.abc import DeliveredMessage
    except ImportError:
        aio_pika = None
        aiormq_exc = None

from kombu.exceptions import ContentDisallowed, UnroutableError
from kombu.log import get_logger
from kombu.message import Message
from kombu.transport.base import Transport as BaseTransport
from kombu.utils.json import loads as json_loads
from kombu.utils.url import maybe_sanitize_url

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping
    from collections.abc import Set as AbstractSet

    from kombu.entity import Exchange, Queue

__all__ = ("Channel", "Transport")

logger = get_logger("kombu.transport.amqp")

# ---------------------------------------------------------------------------
# Error tuples
# ---------------------------------------------------------------------------

if aio_pika is not None:
    _amqp_connection_errors: tuple[type[Exception], ...] = (
        ConnectionError,
        ConnectionRefusedError,
        ConnectionResetError,
        TimeoutError,
        OSError,
        aiormq_exc.AMQPConnectionError,
    )
    _amqp_closed_channel_errors: tuple[type[Exception], ...] = (
        aiormq_exc.AMQPChannelError,
        # A bare RuntimeError aio-pika raises for any operation on a channel
        # the broker took away, including reopening one whose connection is gone.
        aiormq_exc.ChannelInvalidStateError,
    )
    # Transient, as py-amqp's MessageNacked, so a retry publish retries it.
    _amqp_nacked_errors: tuple[type[Exception], ...] = (aiormq_exc.DeliveryError,)
    _amqp_channel_errors: tuple[type[Exception], ...] = (*_amqp_closed_channel_errors, *_amqp_nacked_errors)
    # What the broker answers to the same request each time: 403, 404 and 406.
    _amqp_refused_errors: tuple[type[Exception], ...] = (
        aiormq_exc.ChannelAccessRefused,
        aiormq_exc.ChannelNotFoundEntity,
        aiormq_exc.ChannelPreconditionFailed,
    )
    # aiormq raises a distinct class per AMQP reply code and, unlike py-amqp,
    # puts no `code` attribute on the exception, so 405 is matched by type.
    _amqp_resource_locked_errors: tuple[type[Exception], ...] = (aiormq_exc.ChannelLockedResource,)
else:
    _amqp_connection_errors = ()
    _amqp_closed_channel_errors = ()
    _amqp_nacked_errors = ()
    _amqp_channel_errors = ()
    _amqp_refused_errors = ()
    _amqp_resource_locked_errors = ()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _as_connection_error(exc: BaseException | None) -> Exception:
    """Return the close reason as something :attr:`Transport.connection_errors` covers.

    aio-pika reports a close with whatever ended the connection, from an
    aiormq ``ConnectionClosed`` down to a bare ``CancelledError`` or nothing
    at all, and a caller that is about to reconnect has to be able to catch it.
    """
    if isinstance(exc, _amqp_connection_errors):
        return exc
    return aiormq_exc.ConnectionClosed(exc if exc is not None else "connection closed")


#: kombu's TLS option names mapped onto the query parameters aiormq reads.
_SSL_QUERY_PARAMETERS = {
    "ca_certs": "cafile",
    "cafile": "cafile",
    "capath": "capath",
    "cadata": "cadata",
    "certfile": "certfile",
    "keyfile": "keyfile",
}


def _ssl_query(options: Mapping[str, Any]) -> dict[str, str]:
    """Translate kombu's ``ssl`` mapping into URL query parameters."""
    options = {name: value for name, value in options.items() if value is not None}
    cert_reqs = options.pop("cert_reqs", ssl.CERT_REQUIRED)
    if isinstance(cert_reqs, str):
        name = f"CERT_{cert_reqs.upper().removeprefix('CERT_')}"
        if name not in ssl.VerifyMode.__members__:
            raise ValueError(f"The TLS option cert_reqs is {cert_reqs!r}, but must be none, optional or required.")
        cert_reqs = ssl.VerifyMode[name]
    if unknown := options.keys() - _SSL_QUERY_PARAMETERS.keys():
        raise ValueError(
            f"The AMQP transport does not know the TLS options {', '.join(sorted(unknown))}, only "
            f"{', '.join(sorted({*_SSL_QUERY_PARAMETERS, 'cert_reqs'}))}. "
            "For others pass an ssl.SSLContext that has them as `ssl`.",
        )
    query = {_SSL_QUERY_PARAMETERS[name]: str(value) for name, value in options.items()}
    if cert_reqs == ssl.CERT_NONE:
        query["no_verify_ssl"] = "1"
    return query


#: How many messages to buffer for a consumer that set no prefetch count.
_UNTHROTTLED_BUFFER_SIZE = 1000

#: How many broker consumers one consumer may be spread over before they are merged.
#: Small, because RabbitMQ deals the messages of a queue out in turn to its
#: consumers: a worker with many of them gets most of what other workers could run.
_MAX_WINDOWS = 4

#: Seconds in which the messages settled outside a window are collected before
#: a new window takes their place, so that not every ack registers a consumer.
_REPLACE_DELAY = 0.25

#: Bytes from which a body is published on its own. RabbitMQ refuses a message
#: above ``max_message_size``, 16 MiB by default.
_LARGE_BODY = 1024 * 1024

#: How many exchanges that refuse a publish are remembered.
_MAX_REFUSING_EXCHANGES = 1000

#: The longest expiration RabbitMQ takes, in milliseconds.
_MAX_EXPIRATION = 2**32 - 1

#: Content encodings that name a byte stream rather than a Python text codec.
_BINARY_CONTENT_ENCODINGS = frozenset({"binary", "ascii-8bit"})


def _envelope_body_to_bytes(
    body: Any,
    content_encoding: str,
    headers: dict[str, Any],
) -> bytes:
    """Return the bytes an envelope body puts on the wire.

    AMQP bodies are bytes, so a binary serializer's payload travels exactly as
    it was produced. The producer base64-wraps such a payload only to fit it
    into the JSON envelope and records that with a ``body_encoding`` header;
    the header describes the envelope, not the AMQP message, so it is consumed
    here rather than published.
    """
    if isinstance(body, bytes):
        return body
    if not isinstance(body, str):
        body = str(body)
    if headers.get("body_encoding") == "base64":
        del headers["body_encoding"]
        return base64.b64decode(body)
    if content_encoding in _BINARY_CONTENT_ENCODINGS:
        return body.encode("utf-8")
    return body.encode(content_encoding)


def _to_aio_message(envelope: Mapping[str, Any]) -> aio_pika.Message:
    """Build the message for aio-pika from the envelope of kombu."""
    content_encoding = envelope.get("content-encoding", "utf-8")
    properties = envelope.get("properties", {})
    headers = envelope.get("headers", {})

    msg_kwargs: dict[str, Any] = {
        "body": _envelope_body_to_bytes(envelope.get("body", ""), content_encoding, headers),
        "content_type": envelope.get("content-type", "application/json"),
        "content_encoding": content_encoding,
        "headers": headers or None,
    }

    if "priority" in properties:
        msg_kwargs["priority"] = int(properties["priority"])
    if "delivery_mode" in properties:
        msg_kwargs["delivery_mode"] = aio_pika.DeliveryMode(int(properties["delivery_mode"]))
    if "expiration" in properties:
        msg_kwargs["expiration"] = timedelta(milliseconds=int(properties["expiration"]))
    if "timestamp" in properties:
        msg_kwargs["timestamp"] = datetime.fromtimestamp(
            float(properties["timestamp"]),
            tz=UTC,
        )
    for name in ("correlation_id", "reply_to", "message_id", "app_id", "user_id", "type"):
        if name in properties:
            msg_kwargs[name] = properties[name]

    return aio_pika.Message(**msg_kwargs)


def _log_unconfirmed_loss(_sender: Any, exc: BaseException | None = None) -> None:
    """aio-pika callback: say why messages are lost, which nobody hears without confirms."""
    if exc is not None and not isinstance(exc, asyncio.CancelledError):
        logger.warning("AMQP channel closed by the broker, messages sent to it are lost: %r", exc)


def _expiration_to_millis(expiration: float | timedelta | datetime) -> int:
    """Normalise aio-pika's expiration to the AMQP wire format (milliseconds).

    Incoming messages carry a float in seconds (aio-pika decodes the header for
    us), but the same attribute holds a timedelta or an absolute datetime on
    messages we built ourselves, so every form has to be handled.
    """
    if isinstance(expiration, timedelta):
        return int(expiration.total_seconds() * 1000)
    if isinstance(expiration, datetime):
        return int((expiration - datetime.now(UTC)).total_seconds() * 1000)
    return int(expiration * 1000)


# ---------------------------------------------------------------------------
# Channel
# ---------------------------------------------------------------------------


class _Windows:
    """The broker consumers that share the prefetch count of one consumer."""

    __slots__ = ("consumer_tag", "excess", "live", "no_ack", "opened", "queue", "served", "strays")

    def __init__(self, consumer_tag: str, queue: str, no_ack: bool) -> None:
        self.consumer_tag = consumer_tag
        self.queue = queue
        self.no_ack = no_ack
        # Broker consumer tag -> prefetch count, 0 for no limit, oldest first.
        self.live: dict[str, int] = {}
        # Unacknowledged deliveries of the broker consumers cancelled since.
        self.strays: set[str] = set()
        # How many strays are above the prefetch count, so not to be replaced.
        self.excess = 0
        self.opened = 0
        # Whether the broker has delivered to it.
        self.served = False

    @property
    def size(self) -> int:
        """How many messages the consumer may hold once the excess is settled."""
        return sum(self.live.values()) + len(self.strays) - self.excess

    def write_off(self, limit: int) -> None:
        """Give up the place of strays above the limit, or take it back for a higher one."""
        self.excess = max(0, min(self.excess + self.size - limit, len(self.strays)))


class _Lane:
    """An aio-pika channel for some of the operations of a channel, opened when it is first used."""

    __slots__ = ("aio_channel", "broken", "lock")

    def __init__(self) -> None:
        self.aio_channel: aio_pika.abc.AbstractChannel | None = None
        # Whether an operation failed on it, so that the next one needs a new channel.
        self.broken = False
        self.lock = asyncio.Lock()


class Channel:
    """AMQP channel wrapping aio-pika channels.

    Bridges aio-pika's callback-based consume model to kombu's
    drain_events pull model using an asyncio.Queue buffer.

    The broker answers a declare or a publish that it refuses by closing the
    AMQP channel, with all that runs on it. So the consumers have one of their
    own, and an operation that may be refused runs where nothing else does.

    A channel that is lost takes its consumers and its unacknowledged
    deliveries with it. drain_events reports that once with a member of
    :attr:`Transport.connection_errors`; the next use opens a new channel and
    puts the queues, bindings and consumers back. The broker sends the
    deliveries again, so an ack for one of the old channel does nothing.
    """

    def __init__(
        self,
        aio_channel: aio_pika.abc.AbstractChannel,
        transport: Transport | None = None,
        prefetch_count: int = 0,
    ) -> None:
        # The transport is what a channel goes back to for a new aio-pika
        # channel after the connection it was opened on has gone.
        self._transport = transport
        self._closed = False
        # Whether close() gave the open deliveries back, instead of a loss.
        self._handed_back = False

        # Consumer state: tag -> (queue_name, callback, no_ack)
        self._consumers: dict[str, tuple[str, Callable, bool]] = {}
        self._consumer_arguments: dict[str, dict] = {}
        self.no_ack_consumers: set[str] | None = set()

        # What it takes to put the exchanges, the queues and their bindings back
        # after a connection loss, or after an auto-delete queue lost its consumer.
        self._exchange_declarations: dict[str, dict[str, Any]] = {}
        self._queue_declarations: dict[str, dict[str, Any]] = {}
        self._bindings: list[dict[str, Any]] = []
        # Whether some of it may be missing.
        self._undeclared = False

        # Declares, bindings and deletes, one at a time.
        self._admin = _Lane()
        # Publishes to exchanges that exist, all at the same time.
        self._shared = _Lane()
        # Publishes that the broker may refuse, one at a time.
        self._single = _Lane()
        self._known_exchanges: set[str] = set()
        # Those that this user may not publish to, or not with each routing key.
        self._refusing_exchanges: set[str] = set()

        # The prefetch window bounds the incoming buffer; without one aiormq
        # runs a task per delivery, so the bound below is all that limits a deep queue.
        self._prefetch_count = prefetch_count
        self._windows: dict[str, _Windows] = {}
        self._refit_timer: asyncio.TimerHandle | None = None
        self._refit_due = False
        self._message_queue: asyncio.Queue[tuple[str, Message]] = asyncio.Queue(
            maxsize=prefetch_count or _UNTHROTTLED_BUFFER_SIZE,
        )

        # delivery_tag bridging: str(offset + amqp_int_tag) -> aio-pika IncomingMessage.
        # Every new channel of the broker counts from 1 again, so the offset
        # keeps an ack for a lost delivery from settling a newer one.
        self._delivery_tag_map: dict[str, aio_pika.abc.AbstractIncomingMessage] = {}
        self._tag_offset = 0
        self._last_tag = 0

        # Wakes up a parked drain_events: a message has arrived, or none can
        # arrive any more because the broker took the channel or connection away.
        self._wakeup = asyncio.Event()
        self._connection_error: Exception | None = None
        self._lost_connection = False
        # Only for drain_events, whose caller holds the deliveries that are void.
        # A publisher that finds the connection gone must not use this one up.
        self._consumer_loss: Exception | None = None
        # The consumers' channel has to be rebuilt although it may be open: they
        # are not all in place, or drain_events has reported them lost.
        self._incomplete = False
        # Held while the channel is rebuilt and while broker consumers change.
        # close() does not take it: the transport closes its channels under a
        # lock that a rebuild waits for.
        self._lock = asyncio.Lock()

        self._underlay: Any = None
        self._aio_channel: aio_pika.abc.AbstractChannel
        self._attach(aio_channel)

    # ---- recovery ----------------------------------------------------------

    def _attach(self, aio_channel: aio_pika.abc.AbstractChannel) -> None:
        self._aio_channel = aio_channel
        aio_channel.close_callbacks.add(self._on_aio_channel_closed)

    def _on_aio_channel_closed(
        self,
        _sender: Any,
        exc: BaseException | None = None,
    ) -> None:
        """aio-pika callback: this channel is gone."""
        if self._closed:
            return
        if isinstance(exc, asyncio.CancelledError):
            # The loop is shutting down under it, not the broker closing it.
            logger.debug("AMQP channel closed by its loop shutting down")
        else:
            logger.warning("AMQP channel closed by the broker: %r", exc)
        self._undeclared = True
        self._note_consumer_loss(_as_connection_error(exc))
        self._wakeup.set()

    def _on_consumer_cancelled(self, _frame: Any) -> None:
        """aiormq callback: the broker cancelled a consumer. drain_events finds out which."""
        self._wakeup.set()

    def _note_consumer_loss(self, exc: Exception) -> None:
        """Keep a loss for drain_events, unless there was none or it is known already."""
        if self._incomplete or self._consumer_loss is not None:
            return
        if any(windows.live for windows in self._windows.values()):
            self._consumer_loss = exc

    def on_connection_closed(self, exc: BaseException | None = None) -> None:
        """Record that the connection this channel was opened on is gone.

        Called by the transport. The loss is reported to the next caller, once,
        so it can rebuild whatever state it keeps alongside the channel; the
        channel itself then moves to the connection that replaced the lost one.
        """
        if self._closed:
            return
        self._undeclared = True
        self._known_exchanges.clear()
        self._refusing_exchanges.clear()  # the permissions may be others by now
        for lane in (self._admin, self._shared, self._single):
            lane.aio_channel = None
        if self._lost_connection:
            return
        self._lost_connection = True
        if not self._incomplete:
            self._connection_error = _as_connection_error(exc)
            self._note_consumer_loss(self._connection_error)
        self._wakeup.set()

    def _raise_if_connection_lost(self) -> None:
        """Report a lost connection to one caller and then stop reporting it."""
        if self._connection_error is not None:
            exc, self._connection_error = self._connection_error, None
            raise exc

    def _raise_if_consumers_lost(self) -> None:
        """Report once that the consumers and what they delivered are gone.

        The broker cancels a consumer on its own when the queue is deleted, and
        a quorum queue does it for a message that stays unacknowledged too long.
        """
        cancelled = None
        if self._needs_rebuild:
            self._note_consumer_loss(aiormq_exc.ConnectionClosed("channel closed"))
        else:
            # aiormq before 7 tells nobody about it, but drops the tag.
            cancelled = next(
                (
                    windows.queue
                    for windows in self._windows.values()
                    if any(broker_tag not in self._underlay.consumers for broker_tag in windows.live)
                ),
                None,
            )
        if cancelled is not None:
            logger.warning("AMQP consumer of queue %r cancelled by the broker", cancelled)
            self._note_consumer_loss(
                aiormq_exc.ConnectionClosed(f"the broker cancelled the consumer of queue {cancelled!r}"),
            )
        if self._consumer_loss is None:
            return

        exc, self._consumer_loss = self._consumer_loss, None
        self._connection_error = None
        if cancelled is not None or self._needs_rebuild:
            self._incomplete = self._undeclared = True
        raise exc

    def _raise_if_closed(self) -> None:
        if self._closed:
            # Not a connection error: a caller cannot cure this by reconnecting.
            raise aiormq_exc.ChannelInvalidStateError("channel closed")

    async def _ensure_declared(self) -> None:
        """Put back what this channel declared, for an operation that needs no consumer."""
        self._raise_if_closed()
        self._raise_if_connection_lost()
        if self._undeclared:
            async with self._lock:
                if self._undeclared:
                    await self._restore_declarations()

    async def _ensure_open(self) -> None:
        """Make the channel usable again after the broker or the network cut it.

        A closed channel takes its consumers and its unacknowledged deliveries
        with it, and a lost connection takes the channel itself, so both are
        rebuilt here before the caller's operation runs.
        """
        self._raise_if_closed()
        self._raise_if_connection_lost()

        if self._needs_rebuild:
            async with self._lock:
                # Another caller may have done it while this one waited.
                if self._needs_rebuild:
                    await self._rebuild()

    @property
    def _needs_rebuild(self) -> bool:
        return self._lost_connection or self._incomplete or self._aio_channel.is_closed

    async def _rebuild(self) -> None:
        """Open a channel and put everything back that the old one held."""
        # The close callbacks may not have run yet.
        self._note_consumer_loss(aiormq_exc.ConnectionClosed("channel closed"))
        # Reset only at the end: a restore that failed or was cancelled leaves
        # a channel that is open, but without some of its consumers.
        self._incomplete = True
        if self._lost_connection or not self._aio_channel.is_closed:
            await self._reattach()
        else:
            logger.info("Reopening AMQP channel")
            try:
                await self._aio_channel.reopen()
            except RuntimeError as exc:
                if self._transport is not None and not self._transport._on_own_loop:
                    raise
                # aio-pika refuses to reopen a channel whose connection has no
                # transport any more or was just lost, so the connection went too.
                self.on_connection_closed(exc)
                raise _as_connection_error(exc) from exc
        await self._restore()
        self._incomplete = False
        if self._closed:
            await self._aio_channel.close()

    async def _reattach(self) -> None:
        """Move to a new channel, on the connection that replaced a lost one."""
        if self._transport is None:
            raise _as_connection_error(None)

        logger.info("Moving to a new AMQP channel")
        old = self._aio_channel
        self._attach(await self._transport.new_aio_channel())
        self._lost_connection = False
        self._connection_error = None
        old.close_callbacks.discard(self._on_aio_channel_closed)
        # Its deliveries go back to the queue only when it closes.
        await self._close_aio_channel(old)

    async def _close_aio_channel(self, aio_channel: aio_pika.abc.AbstractChannel) -> None:
        if aio_channel.is_closed:
            return
        try:
            await aio_channel.close()
        except (*_amqp_connection_errors, *_amqp_channel_errors) as exc:
            logger.debug("AMQP channel was already gone when closing it: %r", exc)

    async def _restore(self) -> None:
        """Put back what the closed channel took with it."""
        self._drop_buffered_redeliveries()
        self._void_deliveries()
        self._windows.clear()

        await self._restore_declarations()
        for tag in list(self._consumers):
            await self._fit_windows(tag)

    async def _restore_declarations(self) -> None:
        """Declare everything again, except for what the broker refuses now.

        Such a queue or exchange was deleted or replaced by somebody else. To
        fail for it would leave this channel without all the others for good.
        """
        complete = set(self._exchange_declarations)
        for name in list(self._exchange_declarations):
            try:
                await self._declare_exchange(name)
            except _amqp_refused_errors as exc:
                logger.warning("Exchange %r cannot be declared again: %r", name, exc)
                complete.discard(name)
        for name in list(self._queue_declarations):
            try:
                await self._declare_queue(name)
            except _amqp_refused_errors as exc:
                logger.warning("Queue %r cannot be declared again: %r", name, exc)
        for binding in list(self._bindings):
            name, exchange = binding["name"], binding["exchange"]
            try:
                await self._bind(**binding)
            except _amqp_refused_errors as exc:
                logger.warning("%r cannot be bound to exchange %r again: %r", name, exchange, exc)
                complete.discard(exchange)
        # Only now, or a message would get there before the bindings.
        self._known_exchanges |= complete
        self._undeclared = False

    def _void_deliveries(self) -> None:
        """Forget the deliveries of a channel that is gone, and never use their tags again."""
        self._delivery_tag_map.clear()
        self._tag_offset = self._last_tag

    def _drop_buffered_redeliveries(self) -> None:
        """Forget the buffered messages the broker is about to send again."""
        buffered = []
        while True:
            try:
                buffered.append(self._message_queue.get_nowait())
            except asyncio.QueueEmpty:
                break

        for item in buffered:
            # The broker requeues unacked deliveries on close, so keeping this
            # copy would run it twice; a no-ack delivery is not coming back, so it stays.
            if item[1].delivery_tag not in self._delivery_tag_map:
                self._message_queue.put_nowait(item)

    # ---- lanes -------------------------------------------------------------

    async def _open_lane(self, lane: _Lane) -> aio_pika.abc.AbstractChannel:
        """Return the channel of a lane, a new one if the last one is gone. Needs its lock."""
        self._raise_if_closed()
        if self._transport is None:
            return self._aio_channel
        aio_channel = lane.aio_channel
        if aio_channel is not None:
            if not lane.broken and not aio_channel.is_closed:
                return aio_channel
            lane.aio_channel = None
            await self._close_aio_channel(aio_channel)
        lane.aio_channel = aio_channel = await self._transport.new_aio_channel(publishes=lane is not self._admin)
        lane.broken = False
        if self._closed:
            await self._close_aio_channel(aio_channel)
            self._raise_if_closed()
        # The transport may have found out only now, and connected again.
        self._raise_if_connection_lost()
        return aio_channel

    @asynccontextmanager
    async def _alone(self, lane: _Lane) -> AsyncGenerator[aio_pika.abc.AbstractChannel]:
        """Give one operation the channel of a lane, so that a refusal can only be about that one."""
        async with lane.lock:
            aio_channel = await self._open_lane(lane)
            try:
                yield aio_channel
            except BaseException:
                # aiormq closes a channel also when a call on it is cancelled.
                lane.broken = True
                raise

    # ---- close -------------------------------------------------------------

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        if self._refit_timer is not None:
            self._refit_timer.cancel()

        if not self._lost_connection and not self._aio_channel.is_closed:
            self._handed_back = True
            try:
                for tag in list(self._consumers):
                    await self._cancel_consumer(tag)
                await self._aio_channel.close()
            except (*_amqp_connection_errors, *_amqp_channel_errors) as exc:
                # The broker took the channel away while we were handing it
                # back, which leaves nothing left to cancel or close.
                logger.debug("AMQP channel was already gone when closing it: %r", exc)
        for lane in (self._admin, self._shared, self._single):
            if lane.aio_channel is not None:
                await self._close_aio_channel(lane.aio_channel)

        self._consumers.clear()
        self._windows.clear()
        self._void_deliveries()
        # A parked drain_events would wait for good on a channel that is gone.
        self._wakeup.set()

    # ---- exchange operations -----------------------------------------------

    async def declare_exchange(self, exchange: Exchange) -> None:
        if not exchange.name:
            return
        await self._ensure_declared()
        if exchange.passive:
            async with self._alone(self._admin) as aio_channel:
                await aio_channel.get_exchange(exchange.name, ensure=True)
            return
        declared_before = exchange.name in self._exchange_declarations
        await self._declare_exchange(
            exchange.name,
            {
                "type": exchange.type,
                "durable": exchange.durable,
                "auto_delete": exchange.auto_delete,
                "arguments": exchange.arguments or None,
            },
        )
        if not declared_before:
            # Else it may have been deleted since, and its bindings are not back yet.
            self._known_exchanges.add(exchange.name)

    async def _declare_exchange(self, name: str, declaration: dict[str, Any] | None = None) -> None:
        """Declare an exchange, by default as this channel has declared it before."""
        if declaration is None:
            declaration = self._exchange_declarations[name]
        async with self._alone(self._admin) as aio_channel:
            await aio_channel.declare_exchange(name=name, **declaration)
        self._exchange_declarations[name] = declaration

    async def exchange_delete(self, exchange: str) -> None:
        await self._ensure_declared()
        self._known_exchanges.discard(exchange)
        async with self._alone(self._admin) as aio_channel:
            await aio_channel.exchange_delete(exchange)
        self._exchange_declarations.pop(exchange, None)
        self._bindings = [
            b for b in self._bindings if b["exchange"] != exchange and (b["is_queue"] or b["name"] != exchange)
        ]

    async def exchange_bind(
        self,
        destination: str,
        source: str = "",
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        """Have the exchange ``destination`` get what the exchange ``source`` routes by the key."""
        await self._add_binding(destination, source, routing_key, arguments, is_queue=False)

    async def _find_exchange(self, exchange: str) -> None:
        """Make sure that an exchange exists, or fail with the 404 of the broker.

        One that was declared here and deleted by somebody else is declared
        again. Not an auto-delete one: that goes when nobody needs it.
        """
        if not exchange or exchange in self._known_exchanges:
            return
        async with self._lock:
            declaration = self._exchange_declarations.get(exchange)
            for _ in range(2):
                # The second time if it went, with a binding, while that was put back.
                if exchange not in self._known_exchanges and declaration and not declaration["auto_delete"]:
                    await self._restore_declarations()
            if exchange not in self._known_exchanges:
                async with self._alone(self._admin) as aio_channel:
                    await aio_channel.get_exchange(exchange, ensure=True)
                self._known_exchanges.add(exchange)

    # ---- queue operations --------------------------------------------------

    async def declare_queue(self, queue: Queue) -> str:
        await self._ensure_declared()
        name = await self._declare_queue(
            queue.name,
            {
                "durable": queue.durable,
                "exclusive": queue.exclusive,
                "auto_delete": queue.auto_delete,
                "arguments": dict(getattr(queue, "queue_arguments", None) or {}) or None,
            },
        )
        queue.name = name
        return name

    async def _declare_queue(self, name: str, declaration: dict[str, Any] | None = None) -> str:
        """Declare a queue, by default as this channel has declared it before.

        A name that the broker chose is kept, so that the queue the caller is
        bound to is declared again and not a second one.
        """
        if declaration is None:
            declaration = self._queue_declarations[name]
        async with self._alone(self._admin) as aio_channel:
            aio_queue = await aio_channel.declare_queue(name=name or None, **declaration)
        self._queue_declarations[aio_queue.name] = declaration
        return aio_queue.name

    async def queue_bind(
        self,
        queue: str,
        exchange: str,
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        if not exchange:
            return  # Default exchange: bindings are implicit in AMQP

        await self._add_binding(queue, exchange, routing_key, arguments, is_queue=True)

    async def _add_binding(
        self,
        name: str,
        exchange: str,
        routing_key: str,
        arguments: dict | None,
        *,
        is_queue: bool,
    ) -> None:
        await self._ensure_declared()
        binding: dict[str, Any] = {
            "name": name,
            "exchange": exchange,
            "routing_key": routing_key,
            "arguments": arguments,
            "is_queue": is_queue,
        }
        await self._bind(**binding)
        if binding not in self._bindings:
            self._bindings.append(binding)

    async def _bind(
        self,
        name: str,
        exchange: str,
        routing_key: str,
        arguments: dict | None,
        is_queue: bool,
    ) -> None:
        """Bind a queue or an exchange to an exchange."""
        async with self._alone(self._admin) as aio_channel:
            destination = await (aio_channel.get_queue if is_queue else aio_channel.get_exchange)(name, ensure=False)
            await destination.bind(exchange, routing_key=routing_key, arguments=arguments)

    async def queue_unbind(
        self,
        queue: str,
        exchange: str,
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        await self._ensure_declared()
        async with self._alone(self._admin) as aio_channel:
            aio_queue = await aio_channel.get_queue(queue, ensure=False)
            await aio_queue.unbind(exchange, routing_key=routing_key, arguments=arguments)

        binding = {
            "name": queue,
            "exchange": exchange,
            "routing_key": routing_key,
            "arguments": arguments,
            "is_queue": True,
        }
        if binding in self._bindings:
            self._bindings.remove(binding)

    async def queue_purge(self, queue: str) -> int:
        await self._ensure_declared()
        async with self._alone(self._admin) as aio_channel:
            result = await (await aio_channel.get_queue(queue, ensure=False)).purge()
        return getattr(result, "message_count", 0)

    async def queue_delete(
        self,
        queue: str,
        if_unused: bool = False,
        if_empty: bool = False,
    ) -> int:
        await self._ensure_declared()
        async with self._lock:
            consumers = [tag for tag, entry in self._consumers.items() if entry[0] == queue]
            # The broker cancels these now, which is no loss to report.
            windows = {tag: self._windows.pop(tag) for tag in consumers if tag in self._windows}
            try:
                async with self._alone(self._admin) as aio_channel:
                    result = await aio_channel.queue_delete(
                        queue,
                        if_unused=if_unused,
                        if_empty=if_empty,
                    )
            except BaseException:
                self._windows.update(windows)
                raise
            for tag in consumers:
                self._forget_consumer(tag)
        self._forget_queue(queue)
        return getattr(result, "message_count", 0)

    def _forget_queue(self, queue: str) -> None:
        self._queue_declarations.pop(queue, None)
        self._bindings = [b for b in self._bindings if not b["is_queue"] or b["name"] != queue]

    async def after_reply_message_received(self, queue: str) -> None:
        # The broker deletes the queue itself. A reconnect must not declare it
        # again: the lost connection may still hold it, which is an error.
        self._forget_queue(queue)

    # ---- publish -----------------------------------------------------------

    async def publish(
        self,
        message: bytes,
        exchange: str,
        routing_key: str,
        **kwargs: Any,
    ) -> None:
        await self._ensure_declared()
        envelope = json_loads(message)

        aio_message = _to_aio_message(envelope)

        # AMQP (and py-amqp before us) defaults `mandatory` to off, aio-pika
        # defaults it to on.
        mandatory = kwargs.get("mandatory", False)

        async def send(aio_channel: aio_pika.abc.AbstractChannel) -> Any:
            if exchange:
                aio_exchange = await aio_channel.get_exchange(exchange, ensure=False)
            else:
                aio_exchange = aio_channel.default_exchange
            return await aio_exchange.publish(aio_message, routing_key=routing_key, mandatory=mandatory)

        # The exchange is looked for last: one that is put back meanwhile has no
        # bindings yet, and the broker would confirm the message and drop it.
        properties = envelope.get("properties", {})
        expiration = int(properties.get("expiration", 0))
        may_be_refused = (
            len(aio_message.body) >= _LARGE_BODY
            or not 0 <= expiration <= _MAX_EXPIRATION
            or "user_id" in properties  # only that of the connection is accepted
            or exchange in self._refusing_exchanges
        )
        if not may_be_refused:
            async with self._shared.lock:
                aio_channel = await self._open_lane(self._shared)
                await self._find_exchange(exchange)
            try:
                answer = await send(aio_channel)
            except _amqp_closed_channel_errors as exc:
                # The broker refused one of the publishes in flight and closed
                # the channel for all, so each is repeated to find out which.
                logger.debug("AMQP channel closed under a publish, repeating it: %r", exc)
                if self._shared.aio_channel is aio_channel:
                    self._shared.broken = True
                if not isinstance(exc, (aiormq_exc.ChannelAccessRefused, aiormq_exc.ChannelPreconditionFailed)):
                    self._known_exchanges.discard(exchange)
            else:
                await self._check_routed(answer, exchange, routing_key, kwargs.get("on_return"))
                return
        try:
            async with self._alone(self._single) as aio_channel:
                await self._find_exchange(exchange)
                answer = await send(aio_channel)
        except aiormq_exc.ChannelNotFoundEntity:
            self._known_exchanges.discard(exchange)
            raise
        except aiormq_exc.ChannelAccessRefused:
            if len(self._refusing_exchanges) >= _MAX_REFUSING_EXCHANGES:
                self._refusing_exchanges.clear()
            self._refusing_exchanges.add(exchange)
            raise
        await self._check_routed(answer, exchange, routing_key, kwargs.get("on_return"))

    async def _check_routed(
        self,
        answer: Any,
        exchange: str,
        routing_key: str,
        on_return: Callable[..., Any] | None,
    ) -> None:
        """Report a `mandatory` message that reached no queue, to `on_return` or else as an error."""
        if not isinstance(answer, DeliveredMessage):
            return
        error = UnroutableError(f"Message to exchange {exchange!r} with routing key {routing_key!r} reached no queue")
        if on_return is None:
            raise error
        message = self._convert_message(aio_pika.IncomingMessage(answer, no_ack=True), "", "")
        message.channel = None  # nothing to acknowledge
        result = on_return(error, exchange, routing_key, message)
        if asyncio.iscoroutine(result):
            await result

    # ---- get (synchronous single fetch) ------------------------------------

    async def get(
        self,
        queue: str,
        no_ack: bool = False,
        accept: AbstractSet[str] | None = None,
    ) -> Message | None:
        await self._ensure_open()
        aio_queue = await self._aio_channel.get_queue(queue, ensure=False)

        # fail=False makes aio-pika answer an empty queue with None rather
        # than raising; every other error is the caller's to see.
        incoming = await aio_queue.get(no_ack=no_ack, fail=False)

        if incoming is None:
            return None

        delivery_tag = self._number(incoming)
        if not no_ack:
            self._delivery_tag_map[delivery_tag] = incoming

        return self._convert_message(incoming, queue, delivery_tag, accept=accept)

    # ---- consumer operations -----------------------------------------------

    async def basic_consume(
        self,
        queue: str,
        callback: Callable,
        consumer_tag: str | None = None,
        no_ack: bool = False,
        arguments: dict | None = None,
    ) -> str:
        await self._ensure_open()
        if consumer_tag is None:
            consumer_tag = str(uuid.uuid4())

        async with self._lock:
            self._consumers[consumer_tag] = (queue, callback, no_ack)
            if arguments:
                self._consumer_arguments[consumer_tag] = arguments
            if no_ack and self.no_ack_consumers is not None:
                self.no_ack_consumers.add(consumer_tag)
            try:
                await self._fit_windows(consumer_tag)
            except BaseException:
                # The caller hears about it, so nothing is left to restore.
                self._forget_consumer(consumer_tag)
                raise
        return consumer_tag

    async def _fit_windows(self, consumer_tag: str) -> None:
        """Let a consumer hold as many messages as the prefetch count says.

        RabbitMQ fixes the prefetch count of a consumer when it is registered
        and gives a new one a full window, whatever the channel still holds.
        So a change registers or cancels broker consumers beside the running
        one, and the messages held through a cancelled one keep their place.
        """
        windows = self._windows.get(consumer_tag)
        if windows is None:
            queue, _callback, no_ack = self._consumers[consumer_tag]
            windows = self._windows[consumer_tag] = _Windows(consumer_tag, queue, no_ack)
        live = windows.live
        if live and "x-stream-offset" in self._consumer_arguments.get(consumer_tag, ()):
            return  # each consumer of a stream gets all of it
        limit = self._prefetch_count
        if windows.no_ack or not limit:
            if 0 not in live.values():
                await self._open_window(windows, 0)
                for broker_tag in [tag for tag, size in live.items() if size]:
                    await self._close_window(windows, broker_tag)
            return

        for broker_tag in [tag for tag, size in live.items() if size == 0]:
            await self._close_window(windows, broker_tag)

        if live and self._is_single_active(windows.queue) is not False:
            # A consumer beside the running one would get nothing, so a new one
            # takes over. It gets the whole count and not only what is free, or
            # each settled message would replace it again. Without a priority a
            # change can pass the queue on, so there it is made less often.
            replaced = list(live)
            most = limit if self._is_single_active(windows.queue) else 2 * limit
            if windows.size < limit or sum(live.values()) > most:
                await self._open_window(windows, limit)
                for broker_tag in replaced:
                    await self._close_window(windows, broker_tag)
            return

        # Give up the places of messages held outside a broker consumer first.
        windows.write_off(limit)
        while windows.size > limit:
            await self._close_window(windows, next(reversed(live)))
            windows.write_off(limit)

        if windows.size < limit:
            if len(live) >= _MAX_WINDOWS:
                largest = max(live, key=live.__getitem__)
                for broker_tag in [tag for tag in live if tag != largest]:
                    await self._close_window(windows, broker_tag)
            await self._open_window(windows, limit - windows.size)

    def _is_single_active(self, queue: str) -> bool | None:
        """Whether the broker serves one consumer of the queue at a time, None if unknown."""
        declaration = self._queue_declarations.get(queue)
        if declaration is None:
            return None
        return bool((declaration["arguments"] or {}).get("x-single-active-consumer"))

    async def _open_window(self, windows: _Windows, size: int) -> None:
        """Register a broker consumer that may hold ``size`` messages."""
        queue, no_ack = windows.queue, windows.no_ack
        aio_queue = await self._aio_channel.get_queue(queue, ensure=False)
        underlay: Any = await self._aio_channel.get_underlay_channel()
        if underlay is not self._underlay:
            self._underlay = underlay
            if hasattr(underlay, "on_consumer_cancel_callbacks"):
                underlay.on_consumer_cancel_callbacks.add(self._on_consumer_cancelled)

        async def _on_incoming(incoming: aio_pika.abc.AbstractIncomingMessage) -> None:
            if underlay is not self._underlay and not no_ack:
                return  # from a channel that is gone, so it is sent again
            windows.served = True
            tag = self._number(incoming)
            readable = False
            try:
                if not no_ack:
                    self._delivery_tag_map[tag] = incoming
                msg = self._convert_message(incoming, queue, tag, consumer_tag=windows.consumer_tag)
                readable = True
                await self._message_queue.put((queue, msg))
                self._wakeup.set()
            except Exception as exc:
                # aiormq runs this in a task per delivery and drops the result,
                # so an error raised here reaches nobody. Hand it back to the broker,
                # but not to the queue if it cannot be read: it would return at once.
                logger.exception("Failed to accept delivery %s on queue %s", tag, queue)
                self._settle(tag)
                if not no_ack:
                    await incoming.nack(requeue=readable or isinstance(exc, MemoryError))

        if not no_ack:
            await self._aio_channel.set_qos(prefetch_count=size)
        broker_tag = f"{windows.consumer_tag}.{windows.opened}" if windows.opened else windows.consumer_tag
        windows.opened += 1
        # The next one to be served is the one of the highest priority. Without
        # it the queue would go to another worker while this one runs its tasks.
        # Never for a consumer that waits: a quorum queue would hand over to it.
        arguments = self._consumer_arguments.get(windows.consumer_tag, {})
        if windows.served and self._is_single_active(queue):
            arguments = {**arguments, "x-priority": arguments.get("x-priority", 0) + 1}
        await aio_queue.consume(
            callback=_on_incoming,
            no_ack=no_ack,
            arguments=arguments or None,
            consumer_tag=broker_tag,
        )
        windows.live[broker_tag] = size

    async def _close_window(self, windows: _Windows, broker_tag: str) -> None:
        """Cancel a broker consumer and keep track of the messages it still holds."""
        if len(windows.live) == 1:
            # An auto-delete queue goes with its last consumer.
            await self._open_window(windows, 1)
        aio_queue = await self._aio_channel.get_queue(windows.queue, ensure=False)
        # First, or drain_events takes it for one that the broker cancelled.
        size = windows.live.pop(broker_tag)
        try:
            await aio_queue.cancel(broker_tag)
        except BaseException:
            windows.live[broker_tag] = size
            raise
        # What the broker sent before it read the cancel has arrived by now.
        windows.strays |= {
            tag for tag, incoming in self._delivery_tag_map.items() if incoming.consumer_tag == broker_tag
        }

    async def _fit_all_windows(self) -> None:
        async with self._lock:
            self._refit_due = False
            try:
                for tag in list(self._consumers):
                    await self._fit_windows(tag)
            except _amqp_closed_channel_errors:
                # The channel went meanwhile, or the queue under a consumer did.
                # Either way the consumers are gone, which the caller can cure.
                self._raise_if_consumers_lost()
                raise

    def _refit_soon(self) -> None:
        """Have drain_events fit the windows, once more messages were settled."""

        def due() -> None:
            self._refit_timer = None
            self._refit_due = True
            self._wakeup.set()

        if self._refit_timer is None:
            self._refit_timer = asyncio.get_running_loop().call_later(_REPLACE_DELAY, due)

    async def basic_cancel(self, consumer_tag: str) -> None:
        async with self._lock:
            await self._cancel_consumer(consumer_tag)

    async def _cancel_consumer(self, consumer_tag: str) -> None:
        windows = self._windows.get(consumer_tag)
        self._forget_consumer(consumer_tag)
        if windows is None:
            return

        for broker_tag in list(windows.live):
            # A channel the broker has taken away carries no consumers any more,
            # and cancelling on it would only raise.
            if not self._lost_connection and not self._aio_channel.is_closed:
                await (await self._aio_channel.get_queue(windows.queue, ensure=False)).cancel(broker_tag)

    def _forget_consumer(self, consumer_tag: str) -> None:
        self._consumers.pop(consumer_tag, None)
        self._consumer_arguments.pop(consumer_tag, None)
        self._windows.pop(consumer_tag, None)
        if self.no_ack_consumers is not None:
            self.no_ack_consumers.discard(consumer_tag)

    # ---- drain_events ------------------------------------------------------

    async def drain_events(self, timeout: float | None = None) -> bool:
        """Deliver one buffered message to its consumer.

        Returns False when nothing arrived before ``timeout``. Raises a member
        of :attr:`Transport.connection_errors` once the connection is gone, or
        the channel or a consumer on it: what the caller holds unacknowledged
        is sent again. The next call puts the queues and consumers back.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while not await self._drain_event(timeout):
            # Maybe it was woken up only to fit the windows, so time can be left.
            if deadline is not None:
                timeout = deadline - time.monotonic()
            if self._closed or (timeout is not None and timeout <= 0):
                return False
        return True

    async def _drain_event(self, timeout: float | None) -> bool:
        # Cleared before the state it announces is read, so that nothing is missed.
        self._wakeup.clear()
        self._raise_if_consumers_lost()
        await self._ensure_open()
        if self._refit_due:
            await self._fit_all_windows()

        if self._message_queue.empty() and (timeout is None or timeout > 0):
            # Waits for the event and takes the message in one go afterwards:
            # a cancelled Queue.get() can have taken one, which would be lost.
            with suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    await self._wakeup.wait()
            # The other messages that have arrived get here in one more pass,
            # and each wait that they save costs more than the pass.
            await asyncio.sleep(0)
            self._raise_if_consumers_lost()
            self._raise_if_connection_lost()

        try:
            queue_name, message = self._message_queue.get_nowait()
        except asyncio.QueueEmpty:
            return False
        await self._deliver_to_consumer(queue_name, message)
        return True

    async def _deliver_to_consumer(self, queue: str, message: Message) -> None:
        """Hand a message to the consumer the broker delivered it to."""
        consumer_tag = message.delivery_info.get("consumer_tag", "")
        entry = self._consumers.get(consumer_tag)
        if entry is not None and not entry[2] and self._is_void(message.delivery_tag):
            # It waited for room in the buffer while its channel was replaced.
            return
        callback = self._callback_for(queue, consumer_tag)
        if callback is None:
            # The consumer was cancelled between the delivery and this drain.
            # Hand the message back rather than dropping it.
            logger.warning(
                "No consumer left on queue %s for delivery %s, requeueing it",
                queue,
                message.delivery_tag,
            )
            if message.delivery_tag is not None:
                await self.basic_reject(message.delivery_tag, requeue=True)
            return

        try:
            body = message.decode()
        except ContentDisallowed:
            # Only the consumer knows what it accepts, and decodes it again.
            body = message.body
        except Exception:
            # The callback still gets the message, but a payload that cannot
            # be read must not pass for a normal one without a word.
            logger.exception(
                "Failed to decode message %s from queue %s, delivering it undecoded",
                message.delivery_tag,
                queue,
            )
            body = message.body

        result = callback(body, message)
        if asyncio.iscoroutine(result):
            await result

    def _callback_for(self, queue: str, consumer_tag: str) -> Callable | None:
        """Return the callback registered for a delivery.

        Several consumers can share a queue with a callback each, so the
        consumer tag the broker sent the message to picks the one that asked
        for it. A message that carries no tag we know falls back to whoever
        consumes that queue.
        """
        entry = self._consumers.get(consumer_tag)
        if entry is not None:
            return entry[1]
        for registered_queue, callback, _no_ack in self._consumers.values():
            if registered_queue == queue:
                return callback
        return None

    # ---- ack / reject / recover -------------------------------------------

    def _number(self, incoming: aio_pika.abc.AbstractIncomingMessage) -> str:
        """Return a delivery tag that no earlier channel has used."""
        number = self._tag_offset + incoming.delivery_tag  # type: ignore[operator]  # ty: ignore[unsupported-operator]
        self._last_tag = max(self._last_tag, number)
        return str(number)

    def _is_void(self, delivery_tag: str | None) -> bool:
        """Whether a delivery belongs to a channel that is gone."""
        if not self._tag_offset or not delivery_tag:
            return False
        return int(delivery_tag) <= self._tag_offset

    def _settle(self, delivery_tag: str) -> aio_pika.abc.AbstractIncomingMessage | None:
        """Stop tracking a delivery, and return what acknowledges it."""
        incoming = self._delivery_tag_map.pop(delivery_tag, None)
        if incoming is None:
            if self._is_void(delivery_tag):
                # A task that outlives the shutdown of its worker is no news.
                log = logger.debug if self._handed_back else logger.warning
                log(
                    "Delivery %s cannot be settled: its channel is gone and the broker sends the message again",
                    delivery_tag,
                )
            return None
        for windows in self._windows.values():
            if delivery_tag in windows.strays:
                windows.strays.discard(delivery_tag)
                if windows.excess:
                    windows.excess -= 1
                else:
                    self._refit_soon()
        return incoming

    async def basic_ack(self, delivery_tag: str, multiple: bool = False) -> None:
        incoming = self._settle(delivery_tag)
        if incoming is None:
            return
        if multiple:
            self._settle_up_to(delivery_tag)
        await incoming.ack(multiple=multiple)

    def _settle_up_to(self, delivery_tag: str) -> None:
        """Drop every tracked tag the broker considers acknowledged.

        A multiple ack covers every delivery tag up to and including the one
        it names. Keeping the lower tags would let a later ack send a tag the
        broker has already forgotten, which it answers with PRECONDITION_FAILED
        and a closed channel.
        """
        acknowledged = int(delivery_tag)
        for tag in [t for t in self._delivery_tag_map if int(t) <= acknowledged]:
            self._settle(tag)

    async def basic_reject(self, delivery_tag: str, requeue: bool = True) -> None:
        incoming = self._settle(delivery_tag)
        if incoming is not None:
            await incoming.reject(requeue=requeue)

    async def basic_qos(self, prefetch_count: int = 0) -> None:
        """Set Quality of Service (prefetch count) on the channel.

        Args:
            prefetch_count: Number of unacknowledged messages the broker
                will deliver to each consumer before waiting. 0 means unlimited.

        It applies to the running consumers too, without a moment in which a
        queue has no consumer. A lower count takes messages back from nobody:
        those above it are not replaced once they are acknowledged.
        """
        await self._ensure_open()
        self._prefetch_count = prefetch_count
        if any(not no_ack for _queue, _callback, no_ack in self._consumers.values()):
            await self._fit_all_windows()
        else:
            async with self._lock:
                await self._aio_channel.set_qos(prefetch_count=prefetch_count)

    async def basic_recover(self, requeue: bool = True) -> None:
        """Request the broker to redeliver all unacknowledged messages.

        aio-pika has no wrapper for basic.recover, so the frame goes out
        through the aiormq channel underneath.

        Args:
            requeue: If True (default), the broker requeues messages so
                they may be delivered to other consumers. If False, they
                are redelivered to this consumer.
        """
        await self._ensure_open()
        # The broker sends all of them again, under other tags.
        self._drop_buffered_redeliveries()
        self._delivery_tag_map.clear()
        for windows in self._windows.values():
            windows.strays.clear()
            windows.excess = 0
        underlay = await self._aio_channel.get_underlay_channel()
        await underlay.basic_recover(requeue=requeue)
        self._refit_soon()

    # ---- message conversion ------------------------------------------------

    def _convert_message(
        self,
        incoming: aio_pika.abc.AbstractIncomingMessage,
        queue: str,
        delivery_tag: str,
        consumer_tag: str = "",
        accept: AbstractSet[str] | None = None,
    ) -> Message:
        """Convert an aio-pika IncomingMessage to a kombu Message."""
        properties: dict[str, Any] = {"delivery_tag": delivery_tag}

        if incoming.priority is not None:
            properties["priority"] = incoming.priority
        if incoming.delivery_mode is not None:
            properties["delivery_mode"] = incoming.delivery_mode.value
        if incoming.expiration is not None:
            properties["expiration"] = str(_expiration_to_millis(incoming.expiration))
        if incoming.correlation_id:
            properties["correlation_id"] = incoming.correlation_id
        if incoming.reply_to:
            properties["reply_to"] = incoming.reply_to
        if incoming.message_id:
            properties["message_id"] = incoming.message_id
        if incoming.timestamp:
            properties["timestamp"] = incoming.timestamp.timestamp()
        if incoming.app_id:
            properties["app_id"] = incoming.app_id
        if incoming.user_id:
            properties["user_id"] = incoming.user_id
        if incoming.type:
            properties["type"] = incoming.type

        headers = dict(incoming.headers) if incoming.headers else {}
        body = incoming.body
        if headers.get("body_encoding") == "base64":
            try:
                body = base64.b64decode(body)
                del headers["body_encoding"]
            except ValueError:
                # Not base64 after all. The consumer finds out what the body is.
                pass

        return Message(
            body=body,
            delivery_tag=delivery_tag,
            # Without one the consumer gets the text as it is, whatever it accepts.
            content_type=incoming.content_type,
            content_encoding=incoming.content_encoding or "utf-8",
            delivery_info={
                "exchange": incoming.exchange or "",
                "routing_key": incoming.routing_key or "",
                "delivery_tag": delivery_tag,
                "consumer_tag": consumer_tag,
                "redelivered": getattr(incoming, "redelivered", False),
            },
            properties=properties,
            headers=headers,
            accept=accept,
            channel=self,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )

    # ---- context manager ---------------------------------------------------

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


_Channel = Channel


class Transport(BaseTransport):
    """AMQP transport using aio-pika.

    Wraps aio-pika to provide native AMQP 0.9.1 support.
    Exchange, queue, and binding management is done server-side
    by the broker (e.g. RabbitMQ).
    """

    Channel = _Channel  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    default_port = 5672
    connect_timeout_option = "connection_timeout"

    driver_type = "amqp"
    driver_name = "aio-pika"

    exchange_types = {"direct", "fanout", "topic", "headers"}

    connection_errors = tuple(
        set(
            BaseTransport.connection_errors + (ConnectionRefusedError, TimeoutError) + _amqp_connection_errors,
        ),
    )

    channel_errors = BaseTransport.channel_errors + _amqp_channel_errors

    resource_locked_errors = _amqp_resource_locked_errors

    refused_errors = (*_amqp_refused_errors, UnroutableError)

    nacked_errors = _amqp_nacked_errors

    def __init__(
        self,
        url: str = "amqp://guest:guest@localhost/",
        **options: Any,
    ) -> None:
        if aio_pika is None:
            raise ImportError(
                "aio-pika package is required for AMQP transport. Install it with: pip install 'celery-asyncio[amqp]'",
            )
        super().__init__(url, **options)
        self._connection: aio_pika.abc.AbstractConnection | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Weak: a channel the caller has dropped must not be kept alive just
        # so close() can walk it.
        self._channels: weakref.WeakSet[Channel] = weakref.WeakSet()
        # Held by connect and close, so callers racing for the first channel share one connection.
        self._lock = asyncio.Lock()
        self._closed = False

    async def connect(self) -> None:
        """Open a connection, or replace one the broker has taken away.

        aio-pika only marks a connection closed when the close came from this
        side, so a broker restart or a server-side close leaves an object that
        answers every request with "closed". Reconnecting here is what lets
        ``Connection.ensure_connection`` mean anything on this transport.
        """
        async with self._lock:
            self._closed = False
            await self._connect()

    async def _connect(self) -> None:
        if self.is_connected:
            return

        if self._connection is not None:
            self._discard_connection()

        url, kwargs = self._connect_arguments()
        connection = await aio_pika.connect(url, **kwargs)
        self._connection = connection
        self._loop = asyncio.get_running_loop()
        connection.close_callbacks.add(self._on_connection_closed)
        logger.debug("Connected to AMQP broker at %s", maybe_sanitize_url(self._url))

    def _connect_arguments(self) -> tuple[str, dict[str, Any]]:
        """Return the URL and the keyword arguments to connect with.

        aio-pika builds a URL out of its keyword arguments only when it is not
        given one, and ignores them otherwise, while aiormq reads the
        heartbeat, the timeout and the TLS files from the URL query alone. An
        option that arrives as a transport option therefore has to be folded
        into the URL; passing it alongside would drop it without a word.
        """
        url = urlsplit(self._url)
        query = dict(parse_qsl(url.query))
        scheme = url.scheme
        kwargs: dict[str, Any] = {}

        if self._options.get("heartbeat") is not None:
            # aiormq takes a number with a fraction for none at all.
            query.setdefault("heartbeat", str(math.ceil(self._options["heartbeat"])))
        if self._options.get("connection_timeout") is not None:
            query.setdefault("timeout", str(self._options["connection_timeout"]))
            kwargs["timeout"] = float(query["timeout"])

        ssl_options = self._options.get("ssl")
        if ssl_options:
            scheme = "amqps"
            if isinstance(ssl_options, ssl.SSLContext):
                kwargs["ssl_context"] = ssl_options
            elif ssl_options is not True:
                query.update(_ssl_query(ssl_options))

        return urlunsplit(url._replace(scheme=scheme, query=urlencode(query))), kwargs

    def _on_connection_closed(self, connection: Any, exc: BaseException | None = None) -> None:
        """aio-pika callback: this connection is gone."""
        if connection is not self._connection:
            return  # left over from a connection this transport has replaced
        if isinstance(exc, asyncio.CancelledError):
            # The loop is shutting down under it, not the broker closing it.
            logger.debug("AMQP connection to %s closed by its loop shutting down", maybe_sanitize_url(self._url))
        else:
            logger.warning("AMQP connection to %s closed: %r", maybe_sanitize_url(self._url), exc)
        for channel in list(self._channels):
            channel.on_connection_closed(exc)

    def _discard_connection(self) -> None:
        """Drop a connection that is no longer usable.

        The channels are kept: each one reports the loss to its next caller
        and then moves itself to the connection that replaces this one.
        """
        for channel in list(self._channels):
            channel.on_connection_closed(None)
        self._connection = None

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            # A no-ack consumer still open would get, and lose, what the others give back.
            for channel in sorted(self._channels, key=lambda channel: not channel.no_ack_consumers):
                await channel.close()
            self._channels.clear()

            connection, self._connection = self._connection, None
            if connection is not None and not connection.is_closed:
                await connection.close()

    async def new_aio_channel(self, *, publishes: bool = False) -> aio_pika.abc.AbstractChannel:
        """Open an aio-pika channel, with the transport's option for confirms if it publishes."""
        async with self._lock:
            if self._closed:
                # Closed while a channel waited to move to a new connection,
                # which nobody would be left to close.
                raise _as_connection_error(None)
            await self._connect()

        publisher_confirms = publishes and self._options.get("publisher_confirms", True)
        try:
            aio_channel = await self._connection.channel(  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
                publisher_confirms=publisher_confirms,
            )
        except RuntimeError as exc:
            if not self._on_own_loop:
                raise
            # aiormq refuses with a bare one when the connection was lost a
            # moment ago and aio-pika has not reported it yet.
            raise _as_connection_error(exc) from exc

        if publishes and not publisher_confirms:
            aio_channel.close_callbacks.add(_log_unconfirmed_loss)
        return aio_channel

    async def create_channel(self) -> _Channel:  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        await self.connect()
        channel = Channel(
            await self.new_aio_channel(),
            transport=self,
            prefetch_count=self._options.get("prefetch_count", 0),
        )
        self._channels.add(channel)
        return channel

    @property
    def is_connected(self) -> bool:
        connection = self._connection
        return (
            connection is not None
            # is_closed only covers a close this side asked for; the event is
            # what aio-pika clears when the peer or the network ends it.
            and not connection.is_closed
            and connection.connected.is_set()
            # It clears it in a task of its own, though, which a caller that
            # retries at once never lets run. aiormq knows right away.
            and connection.transport is not None
            and not connection.transport.connection.is_closed
        )

    @property
    def has_heartbeat(self) -> bool:
        """Whether the connection is open and ends by itself when the broker falls silent."""
        underlay = self._connection.transport if self.is_connected and self._connection else None
        return underlay is not None and getattr(underlay.connection, "heartbeat_timeout", 0) > 0

    @property
    def _on_own_loop(self) -> bool:
        """Whether the caller runs on the loop the connection was opened on.

        On any other loop asyncio raises a RuntimeError too, and no reconnect
        can cure that one.
        """
        return self._loop is asyncio.get_running_loop()

    @property
    def _session(self) -> object | None:
        # Not the transport: connect() replaces a lost connection inside it.
        return self._connection

    def driver_version(self) -> str:
        try:
            return aio_pika.__version__
        except AttributeError:
            return "N/A"
