"""Base transport interface for pure asyncio Kombu.

All transports inherit from these base classes and implement
the async methods for their specific backend.
"""

import base64
import re
from abc import ABC, abstractmethod
from json import JSONDecodeError
from typing import TYPE_CHECKING, Any, NamedTuple

from kombu.exceptions import ChannelError, ConnectionError, UnroutableError
from kombu.log import get_logger
from kombu.utils.encoding import safe_repr
from kombu.utils.json import dumps as json_dumps
from kombu.utils.json import loads as json_loads

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Set as AbstractSet

    from kombu.entity import Exchange, Queue
    from kombu.message import Message

__all__ = ("Channel", "Envelope", "Transport", "decode_envelope", "delivery_info", "topic_match")

logger = get_logger(__name__)


class Envelope(NamedTuple):
    """The fields a stored payload contributes to a :class:`~kombu.Message`."""

    body: bytes
    content_type: str | None
    content_encoding: str
    properties: dict
    headers: dict


def _opaque(data: bytes) -> Envelope:
    """Wrap a payload that is not a kombu envelope."""
    return Envelope(data, "application/data", "binary", {}, {})


def decode_envelope(data: bytes, queue: str) -> Envelope:
    """Split a stored payload into the fields a message is built from.

    A payload that cannot be read as a kombu envelope is logged and handed on
    as opaque ``application/data`` bytes. The consumer can reject that, where
    an error would end its loop and leave the message to the next consumer.
    """
    try:
        payload = json_loads(data)
    except JSONDecodeError, UnicodeDecodeError:
        # Not JSON at all: a raw body published by something else.
        return _opaque(data)
    except MemoryError:
        raise
    except Exception:
        # JSON, but with a value that cannot be restored, such as one of a type
        # that only the producer has registered.
        logger.exception("Cannot read a message on queue %r; delivering the payload as raw bytes", queue)
        return _opaque(data)

    if not isinstance(payload, dict):
        logger.error(
            "Message on queue %r is not an envelope but a JSON %s; delivering the payload as raw bytes",
            queue,
            type(payload).__name__,
        )
        return _opaque(data)

    try:
        return _read_envelope(payload, data)
    except MemoryError:
        raise
    except Exception:
        logger.exception(
            "Cannot decode a message on queue %r with headers %.1024s; delivering the payload as raw bytes",
            queue,
            safe_repr(payload.get("headers")),
        )
        return _opaque(data)


def _read_envelope(payload: dict, data: bytes) -> Envelope:
    # A null is what other languages write for a field that is not set.
    content_type = payload.get("content-type", "application/json")
    content_encoding = payload.get("content-encoding") or "utf-8"
    properties = payload.get("properties") or {}
    headers = payload.get("headers") or {}
    body = payload.get("body", data)

    if not isinstance(headers, dict) or not isinstance(properties, dict):
        raise TypeError("the headers and the properties of a message must be mappings")
    if not isinstance(content_type, str | None) or not isinstance(content_encoding, str):
        raise TypeError("the content type and encoding of a message must be strings")

    if isinstance(body, str):
        if headers.get("body_encoding") == "base64":
            body = base64.b64decode(body)
            # It describes the envelope. A retry publishes the headers again, with a body of its own.
            headers = {name: value for name, value in headers.items() if name != "body_encoding"}
        elif content_encoding in ("binary", "ascii-8bit"):
            body = body.encode("utf-8")
        else:
            body = body.encode(content_encoding)
    elif not isinstance(body, bytes):
        body = json_dumps(body).encode("utf-8")
    return Envelope(body, content_type, content_encoding, properties, headers)


def delivery_info(envelope: Envelope, queue: str, *, redelivered: bool) -> dict[str, Any]:
    """Say where a message was sent, as a broker does that keeps the exchanges itself.

    A producer writes that into the envelope, but not for the default exchange,
    where it is the queue anyway.
    """
    sent_to = envelope.properties.pop("delivery_info", None)
    if not isinstance(sent_to, dict):
        sent_to = {}
    return {
        "exchange": sent_to.get("exchange", ""),
        "routing_key": sent_to.get("routing_key", queue),
        "redelivered": redelivered,
    }


def topic_match(routing_key: str, pattern: str) -> bool:
    """Match a routing key against an AMQP topic pattern.

    ``*`` stands for exactly one word and ``#`` for zero or more words. Every
    other character is literal: a routing key or pattern may contain regex
    metacharacters, so both are escaped word by word rather than substituted
    into a regex whole.
    """
    words: list[str] = []
    for word in pattern.split("."):
        # A second `#` in a row stands for no words that the first one does not.
        if word != "#" or words[-1:] != ["#"]:
            words.append(word)
    if words == ["#"]:
        return True

    parts: list[str] = []
    separator_pending = False
    for index, word in enumerate(words):
        if word == "#":
            if index == 0:
                # Leading zero or more words, each followed by its separator.
                parts.append(r"(?:[^.]+\.)*")
                separator_pending = False
            else:
                # The hash swallows the separator in front of it, so the words
                # it stands for may also be none at all.
                parts.append(r"(?:\.[^.]+)*")
                separator_pending = index < len(words) - 1
            continue
        if separator_pending:
            parts.append(r"\.")
        parts.append(r"[^.]+" if word == "*" else re.escape(word))
        separator_pending = True
    return re.fullmatch("".join(parts), routing_key) is not None


class Channel(ABC):
    """Abstract base class for async channels.

    A channel represents a virtual connection within a transport.
    Each channel manages its own consumers and message delivery.
    """

    #: Set of consumer tags that don't require acknowledgment
    no_ack_consumers: set[str] | None = None

    @abstractmethod
    async def close(self) -> None:
        """Close the channel and clean up resources."""
        ...

    # Exchange operations

    @abstractmethod
    async def declare_exchange(self, exchange: Exchange) -> None:
        """Declare an exchange."""
        ...

    @abstractmethod
    async def exchange_delete(self, exchange: str) -> None:
        """Delete an exchange."""
        ...

    # Queue operations

    @abstractmethod
    async def declare_queue(self, queue: Queue) -> str:
        """Declare a queue.

        Returns the queue name (may be auto-generated).
        """
        ...

    @abstractmethod
    async def queue_bind(
        self,
        queue: str,
        exchange: str,
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        """Bind a queue to an exchange."""
        ...

    @abstractmethod
    async def queue_unbind(
        self,
        queue: str,
        exchange: str,
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        """Unbind a queue from an exchange."""
        ...

    async def exchange_bind(
        self,
        destination: str,
        source: str = "",
        routing_key: str = "",
        arguments: dict | None = None,
    ) -> None:
        """Bind an exchange to another one, which only RabbitMQ can."""
        raise NotImplementedError(f"{type(self).__module__} cannot bind an exchange to an exchange")

    @abstractmethod
    async def queue_purge(self, queue: str) -> int:
        """Purge all messages from a queue.

        Returns the number of messages purged.
        """
        ...

    @abstractmethod
    async def queue_delete(
        self,
        queue: str,
        if_unused: bool = False,
        if_empty: bool = False,
    ) -> int:
        """Delete a queue.

        `if_unused` is passed to the broker by the AMQP transport. The memory,
        filesystem and Valkey/Redis transports count no consumers per queue, so
        they delete the queue whether or not one is attached.

        Returns the number of messages deleted.
        """
        ...

    # Message operations

    @abstractmethod
    async def publish(
        self,
        message: bytes,
        exchange: str,
        routing_key: str,
        **kwargs: Any,
    ) -> None:
        """Publish a message to an exchange.

        ``publish_id`` in ``kwargs`` is the same for every attempt of one publish.
        """
        ...

    @abstractmethod
    async def get(
        self,
        queue: str,
        no_ack: bool = False,
        accept: AbstractSet[str] | None = None,
    ) -> Message | None:
        """Get a single message from a queue.

        Returns None if queue is empty.
        """
        ...

    @abstractmethod
    async def basic_consume(
        self,
        queue: str,
        # Transports call this back as (body, message); Consumer.on_message
        # callbacks take just (message).
        callback: Callable[..., Any],
        consumer_tag: str | None = None,
        no_ack: bool = False,
        arguments: dict | None = None,
    ) -> str:
        """Register a consumer for a queue.

        `arguments` are for a broker that knows some, such as the
        ``x-priority`` of RabbitMQ. The other transports ignore them.

        Returns the consumer tag.
        """
        ...

    @abstractmethod
    async def basic_cancel(self, consumer_tag: str) -> None:
        """Cancel a consumer."""
        ...

    @abstractmethod
    async def drain_events(self, timeout: float | None = None) -> bool:
        """Wait for and deliver messages to consumers.

        `timeout` of 0 polls: deliver what is ready and return without
        blocking. A positive timeout returns within that many seconds, and
        None waits indefinitely. Returns True if a message was delivered,
        False on timeout.
        """
        ...

    # Acknowledgment operations

    @abstractmethod
    async def basic_ack(self, delivery_tag: str, multiple: bool = False) -> None:
        """Acknowledge a message."""
        ...

    @abstractmethod
    async def basic_reject(self, delivery_tag: str, requeue: bool = True) -> None:
        """Reject a message."""
        ...

    @abstractmethod
    async def basic_recover(self, requeue: bool = True) -> None:
        """Recover unacknowledged messages.

        Default implementation does nothing.
        """
        ...

    async def basic_qos(self, prefetch_count: int = 0) -> None:  # noqa: B027
        """Set the channel prefetch count.

        Concrete on purpose rather than abstract: a transport with nothing to
        prefetch should not have to implement it.
        """

    async def after_reply_message_received(self, queue: str) -> None:
        """Drop a reply queue whose caller has stopped collecting.

        Each call has a queue of its own, so nobody asks for this one again.
        """
        await self.queue_delete(queue)

    # Async context manager support

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()


_Channel = Channel


class Transport(ABC):
    """Abstract base class for async transports.

    A transport is responsible for managing the connection to
    a message broker and creating channels.
    """

    #: The Channel class used by this transport
    Channel: type[_Channel]

    #: Default port for this transport
    default_port: int | None = None

    #: Tuple of errors that can happen due to connection failure
    connection_errors: tuple[type[Exception], ...] = (ConnectionError,)

    #: Tuple of errors that can happen due to channel/method failure
    channel_errors: tuple[type[Exception], ...] = (ChannelError,)

    #: Subset of :attr:`channel_errors` for "another connection already holds
    #: this exclusive resource" (AMQP 405). Types rather than a reply code,
    #: since not every driver exposes one; empty where there is no exclusive
    #: ownership, so callers can catch it unconditionally.
    resource_locked_errors: tuple[type[Exception], ...] = ()

    #: The transport option that limits how long a connect takes, None without one.
    connect_timeout_option: str | None = None

    #: Subset of :attr:`channel_errors` for an operation the broker refuses
    #: each time, such as a declare that does not fit the existing queue.
    refused_errors: tuple[type[Exception], ...] = (UnroutableError,)

    #: Subset of :attr:`channel_errors` for a message that not every queue took.
    nacked_errors: tuple[type[Exception], ...] = ()

    #: Type of driver (e.g., 'redis', 'memory', 'amqp')
    driver_type: str = "N/A"

    #: Name of driver library (e.g., 'redis-py', 'memory')
    driver_name: str = "N/A"

    def __init__(self, url: str = "", **options: Any):
        """Initialize the transport.

        Args:
            url: Connection URL for the transport.
            **options: Additional transport-specific options.
        """
        self._url = url
        self._options = options

    @abstractmethod
    async def connect(self) -> None:
        """Establish connection to the broker."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the transport and all channels."""
        ...

    @abstractmethod
    async def create_channel(self) -> _Channel:
        """Create a new channel."""
        ...

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Check if transport is connected."""
        ...

    @property
    def _session(self) -> object | None:
        """What stands for the current connection to the broker, None without one.

        Compared by identity, to tell whether somebody has reconnected. A
        transport that reconnects without being closed has to override this.
        """
        return self if self.is_connected else None

    def driver_version(self) -> str:
        """Return the version of the underlying driver."""
        return "N/A"

    # Async context manager support

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()
