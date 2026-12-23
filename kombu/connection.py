"""Connection - Pure asyncio connection management for Kombu.

This module provides the Connection class for establishing connections
to message brokers using pure asyncio.

Example:
    async with Connection('redis://localhost') as conn:
        async with conn.Producer() as producer:
            await producer.publish({'hello': 'world'}, routing_key='my_queue')

    # Memory transport for testing
    async with Connection('memory://') as conn:
        ...
"""

import asyncio
from importlib import import_module
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .log import get_logger
from .transport.base import Transport as BaseTransport  # noqa: TC001
from .utils.awaiting import must_await
from .utils.eventloop import default_loop_runner
from .utils.url import maybe_sanitize_url, url_to_parts, urlparts

if TYPE_CHECKING:
    from .entity import Queue

    # Aliased: the same-named methods below shadow these inside the class body,
    # which makes the bare names ambiguous in the return annotations.
    from .messaging import Consumer as _Consumer
    from .messaging import Producer as _Producer
    from .simple import SimpleBuffer as _SimpleBuffer
    from .simple import SimpleQueue as _SimpleQueue
    from .transport.base import Channel

__all__ = ("Connection",)

logger = get_logger(__name__)

#: The module below ``kombu.transport`` for each URL scheme.
_TRANSPORT_MODULES = {
    "amqp": "amqp",
    "amqps": "amqp",
    "valkey": "valkey_redis",
    "valkeys": "valkey_redis",
    "redis": "valkey_redis",
    "rediss": "valkey_redis",
    "memory": "memory",
    "filesystem": "filesystem",
    "postgres": "postgres",
    "postgresql": "postgres",
    "postgresql+psycopg": "postgres",
}

#: The transports in use, by URL scheme.
TRANSPORT_REGISTRY: dict[str, type[BaseTransport]] = {}


def _get_transport_class(scheme: str) -> type[BaseTransport]:
    """Get transport class for a URL scheme.

    Imports no other transport, as that may need what this system does not have.
    """
    if scheme not in TRANSPORT_REGISTRY:
        if scheme not in _TRANSPORT_MODULES:
            raise ValueError(
                f"Unsupported transport scheme: {scheme}. "
                f"Supported schemes: {', '.join(sorted({*_TRANSPORT_MODULES, *TRANSPORT_REGISTRY}))}",
            )
        module = import_module(f"kombu.transport.{_TRANSPORT_MODULES[scheme]}")
        TRANSPORT_REGISTRY[scheme] = module.Transport
    return TRANSPORT_REGISTRY[scheme]


class Connection:
    """A connection to a message broker.

    Pure asyncio implementation. All methods are async.

    Example:
        async with Connection('redis://localhost:6379') as conn:
            channel = await conn.channel()
            await channel.publish(b'hello', exchange='', routing_key='myqueue')

        # Memory transport (useful for testing)
        async with Connection('memory://') as conn:
            ...

    Arguments:
        hostname: Broker URL (e.g., 'redis://localhost:6379', 'memory://').

    Keyword Arguments:
        transport_options: Additional options for the transport. Everything
            else a broker needs, credentials, virtual host, port, TLS, is
            part of the URL.
    """

    def __init__(
        self,
        hostname: str = "redis://localhost:6379",
        transport_options: dict | None = None,
    ):
        self._url = hostname
        self._transport_options = transport_options or {}
        self._transport: BaseTransport | None = None
        self._default_channel: Channel | None = None
        self._default_channel_lock = asyncio.Lock()
        #: What consumes on the default channel, in the order it started to.
        self._consumers: list[_Consumer] = []
        #: The channel they all are on, None if that has to be checked.
        self._consumers_channel: Channel | None = None
        # Held while the transport is opened or closed and while a channel is
        # opened on it. Taken after _default_channel_lock, never before it.
        self._lock = asyncio.Lock()
        #: Why the last attempt to connect failed, None if it did not.
        self._failure: Exception | None = None
        self._closed = False

        # Parse URL and validate scheme
        parsed = urlparse(hostname)
        self._scheme = parsed.scheme
        # Validate by trying to get the transport class
        _get_transport_class(self._scheme)

    @property
    def transport(self) -> BaseTransport | None:
        """Get the transport."""
        return self._transport

    @property
    def is_connected(self) -> bool:
        """Check if connection is established."""
        return self._transport is not None and self._transport.is_connected

    @property
    def _session(self) -> object | None:
        """What the connection runs over right now, see ``Transport._session``."""
        return getattr(self._transport, "_session", self._transport)

    @must_await
    async def connect(self) -> Connection:
        """Establish connection to the broker.

        Returns self for chaining.
        """
        known = self._failure
        async with self._lock:
            self._share_failure(known)
            await self._connect()
        return self

    def _share_failure(self, known: Exception | None) -> None:
        """Raise the error of an attempt to connect that failed after `known`.

        Whoever waited for that attempt shares its error. They would otherwise
        try one after the other, each for a full timeout.
        """
        if self._failure is not None and self._failure is not known:
            raise self._failure.with_traceback(None)

    async def _connect(self) -> None:
        self._closed = False
        if self._transport is None:
            transport_class = _get_transport_class(self._scheme)
            self._transport = transport_class(
                url=self._url,
                **self._transport_options,
            )
        try:
            await self._transport.connect()
        except Exception as exc:
            self._failure = exc
            raise
        self._failure = None
        logger.debug("Connected to %s", self.as_uri())

    @must_await
    async def close(self) -> None:
        """Close the connection.

        A close that fails leaves the connection open rather than closed: the
        transport is still there to try again on, where marking the connection
        closed first would have made a second :meth:`close` a no-op and left
        the transport running with nothing able to reach it.
        """
        async with self._lock:
            await self._close()
            self._consumers.clear()

    async def _close_session(self, session: object | None) -> None:
        """Close the connection if it still runs over `session`.

        Everybody sharing the connection sees it break. The first one to get
        here closes it; the others must leave its replacement alone.
        """
        async with self._lock:
            if session is not None and self._session is session:
                await self._close()

    async def _close(self) -> None:
        if self._closed:
            return

        self._default_channel = None
        if self._transport is not None:
            await self._transport.close()
            self._transport = None
        self._closed = True

    @must_await
    async def channel(self) -> Channel:
        """Create a new channel.

        Returns a Channel object that can be used for messaging operations.
        """
        # One lock for both: a transport asked for a channel while it is being
        # closed connects again, with nothing left to close it.
        known = self._failure
        async with self._lock:
            if not self.is_connected:
                self._share_failure(known)
                await self._connect()
            ch = await self._transport.create_channel()  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
        # Back-reference so channel.connection.client works
        ch.connection = self  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        return ch

    @must_await
    async def default_channel(self) -> Channel:
        """Get or create the default channel.

        The default channel is reused for convenience operations. Opening one
        is an await, so the check and the assignment are held under a lock:
        without it two concurrent first callers each opened a channel and one
        of them was left behind, still registered on the broker.
        """
        if self._default_channel is None:
            known = self._failure
            async with self._default_channel_lock:
                if self._default_channel is None:
                    self._share_failure(known)
                    self._default_channel = await self.channel()
        return self._default_channel

    def _add_consumer(self, consumer: _Consumer) -> None:
        """Keep `consumer` consuming when the default channel is replaced."""
        if consumer not in self._consumers:
            self._consumers.append(consumer)
        self._consumers_channel = None

    def _remove_consumer(self, consumer: _Consumer) -> None:
        if consumer in self._consumers:
            self._consumers.remove(consumer)

    async def _resume_consumers(self, channel: Channel) -> None:
        """Move the consumers to `channel`, the new default channel.

        A producer that reconnects closes the channel they were on.
        """
        self._consumers_channel = channel
        try:
            for consumer in tuple(self._consumers):
                await consumer._register()
        except BaseException:
            self._consumers_channel = None
            raise

    def Producer(
        self,
        channel: Channel | None = None,
        **kwargs: Any,
    ) -> _Producer:
        """Create a Producer for this connection.

        Args:
            channel: Optional channel to use. If not provided,
                     the default channel will be used.
            **kwargs: Additional arguments passed to Producer.

        Returns:
            A Producer instance.
        """
        from .messaging import Producer

        return Producer(self, channel=channel, **kwargs)

    def Consumer(
        self,
        queues: list[Queue] | Queue | None = None,
        channel: Channel | None = None,
        **kwargs: Any,
    ) -> _Consumer:
        """Create a Consumer for this connection.

        Args:
            queues: List of queues to consume from.
            channel: Optional channel to use.
            **kwargs: Additional arguments passed to Consumer.

        Returns:
            A Consumer instance.
        """
        from .messaging import Consumer

        return Consumer(self, queues=queues, channel=channel, **kwargs)

    def SimpleQueue(
        self,
        name: str,
        no_ack: bool | None = None,
        queue_opts: dict | None = None,
        queue_args: dict | None = None,
        exchange_opts: dict | None = None,
        channel: Channel | None = None,
        **kwargs: Any,
    ) -> _SimpleQueue:
        """Create a SimpleQueue for easy point-to-point messaging.

        Args:
            name: Queue name.
            no_ack: Don't require message acknowledgment.
            queue_opts: Options passed to Queue declaration.
            queue_args: The `queue_arguments` of the queue.
            exchange_opts: Options passed to Exchange declaration.
            channel: Optional channel to use.
            **kwargs: Additional arguments.

        Returns:
            A SimpleQueue instance.
        """
        from .simple import SimpleQueue

        return SimpleQueue(
            self,
            name=name,
            no_ack=no_ack,
            queue_opts=queue_opts,
            queue_args=queue_args,
            exchange_opts=exchange_opts,
            channel=channel,
            **kwargs,
        )

    def SimpleBuffer(self, name: str, *args: Any, **kwargs: Any) -> _SimpleBuffer:
        """Create a SimpleBuffer, for messages that need not survive. Arguments as for SimpleQueue."""
        from .simple import SimpleBuffer

        return SimpleBuffer(self, name, *args, **kwargs)

    @must_await
    async def drain_events(self, timeout: float | None = None) -> None:
        """Wait for a single event from the broker.

        This will block until a message arrives or timeout is reached.

        Only the default channel is drained. A consumer built on a channel of
        its own, from :meth:`channel`, has to be drained through that channel.

        Args:
            timeout: Maximum time to wait in seconds.

        Raises:
            TimeoutError: If timeout is reached with no events.
        """

        channel = await self.default_channel()
        if channel is not self._consumers_channel:
            await self._resume_consumers(channel)
        delivered = await channel.drain_events(timeout=timeout)
        if not delivered and timeout is not None:
            raise TimeoutError("timed out")

    @must_await
    async def ensure_connection(
        self,
        errback: Any = None,
        max_retries: int | None = None,
        interval_start: float = 2.0,
        interval_step: float = 2.0,
        interval_max: float = 30.0,
        callback: Any = None,
    ) -> Connection:
        """Ensure we have a connection to the broker.

        Will reconnect if connection is lost.

        Args:
            errback: Optional callback called on each retry with (exc, interval).
            max_retries: Maximum number of retries (None = unlimited).
            interval_start: Initial retry interval.
            interval_step: Interval increase per retry.
            interval_max: Maximum retry interval.
            callback: Optional callback called between retries (e.g., for shutdown checks).

        Returns:
            self
        """
        retries = 0
        interval = min(interval_start, interval_max)

        # Only broker failures, so that a bad argument does not retry forever.
        # OSError covers the socket and DNS errors under the transport's tuple.
        recoverable: tuple[type[BaseException], ...] = (*self.connection_errors, OSError)

        while True:
            try:
                await self.connect()
                return self
            except recoverable as exc:
                if max_retries is not None and retries >= max_retries:
                    raise

                if errback:
                    errback(exc, interval)

                if callback:
                    # No arguments: this is upstream's between-retries hook, and
                    # celery passes `maybe_shutdown`, which takes none. Calling it
                    # like an errback turned every retry into a TypeError that
                    # killed the worker outright.
                    callback()

                logger.warning(
                    "Connection failed, retrying in %.2fs: %r",
                    interval,
                    exc,
                )
                await asyncio.sleep(interval)

                retries += 1
                interval = min(interval + interval_step, interval_max)

    def clone(self, **kwargs: Any) -> Connection:
        """Create a copy of this connection with optional overrides.

        Args:
            **kwargs: Override connection parameters.

        Returns:
            A new Connection instance.
        """
        return Connection(
            hostname=kwargs.pop("hostname", self._url),
            transport_options=kwargs.pop("transport_options", self._transport_options.copy()),
            **kwargs,
        )

    @must_await
    async def release(self) -> None:
        """Release the connection (alias for close)."""
        await self.close()

    async def __aenter__(self) -> Connection:
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """Async context manager exit."""
        await self.close()

    def __enter__(self) -> Connection:
        """Sync context manager entry (for compatibility with sync code like Flower)."""
        # Shared loop, not a throwaway one: a transport belongs to the loop that
        # opened it, and __exit__ has to reach that same loop.
        default_loop_runner().run_from_any_thread(self.connect())
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """Sync context manager exit (for compatibility with sync code like Flower)."""
        default_loop_runner().run_from_any_thread(self.close())

    def __repr__(self) -> str:
        return f"<Connection: {self.as_uri()} connected={self.is_connected}>"

    # What the URL and the options say

    @property
    def _parts(self) -> urlparts:
        return url_to_parts(self._url)

    @property
    def hostname(self) -> str:
        """The host of the broker."""
        return self._parts.hostname or "localhost"

    @property
    def port(self) -> int | None:
        """The port of the broker, None for a transport without one."""
        return self._parts.port or self._transport_cls.default_port

    @property
    def host(self) -> str:
        """The host and the port of the broker."""
        return f"{self.hostname}:{self.port}"

    @property
    def userid(self) -> str | None:
        """The user in the URL."""
        return self._parts.username

    @property
    def password(self) -> str | None:
        """The password in the URL."""
        return self._parts.password

    @property
    def virtual_host(self) -> str:
        """The path of the URL: a virtual host of AMQP, or the number or the name of a database."""
        return self._parts.path or "/"

    @property
    def transport_options(self) -> dict[str, Any]:
        """The options for the transport."""
        return self._transport_options

    @property
    def ssl(self) -> Any:
        """The TLS options, or else whether the URL asks for TLS."""
        return self._transport_options.get("ssl") or self._scheme in ("amqps", "rediss", "valkeys")

    @property
    def heartbeat(self) -> float:
        """Seconds between two AMQP heartbeats, 0 if the broker says it."""
        return self._transport_options.get("heartbeat") or 0

    @property
    def transport_cls(self) -> type[BaseTransport]:
        """The class of the transport."""
        return self._transport_cls

    # Connection error tuples

    @property
    def _transport_cls(self) -> type[BaseTransport]:
        """The transport class for this connection's URL.

        The error tuples below are class attributes, so they can be read
        before anything is connected, which they have to be. A caller asking
        which errors are recoverable is usually about to connect for the first
        time, or has just been disconnected (:meth:`close` drops
        ``_transport``); answering with a generic default in either case sends
        transport-specific connection errors, such as aiormq's
        ``AMQPConnectionError``, straight past the handler that was meant to
        retry them.
        """
        if self._transport is not None:
            return type(self._transport)
        return _get_transport_class(self._scheme)

    @property
    def driver_type(self) -> str:
        """The kind of broker, the same for all its URL schemes and known before connecting."""
        return getattr(self._transport_cls, "driver_type", self._scheme)

    @property
    def connection_errors(self) -> tuple[type[Exception], ...]:
        """Tuple of connection exceptions.

        These are exceptions that indicate the connection was lost
        and the operation should be retried.
        """
        return self._transport_cls.connection_errors

    @property
    def recoverable_connection_errors(self) -> tuple[type[Exception], ...]:
        """The same as :attr:`connection_errors`: a new connection can help with all of them."""
        return self.connection_errors

    @property
    def channel_errors(self) -> tuple[type[Exception], ...]:
        """Tuple of channel exceptions.

        These are exceptions that indicate the channel is broken
        but the connection itself may be fine.
        """
        return self._transport_cls.channel_errors

    @property
    def resource_locked_errors(self) -> tuple[type[Exception], ...]:
        """Tuple of exceptions meaning an exclusive resource is already held.

        A subset of :attr:`channel_errors`; empty for transports that have no
        notion of exclusive ownership.
        """
        return self._transport_cls.resource_locked_errors

    def as_uri(self, include_password: bool = False, mask: str = "**") -> str:
        """Return the connection URI, with password masked by default.

        Args:
            include_password: If True, include the actual password.
            mask: What to write in place of the password.

        Returns:
            Connection URI string.
        """
        if include_password:
            return self._url
        return maybe_sanitize_url(self._url, mask)

    def info(self) -> dict[str, Any]:
        """Return connection info as a dict, for the statistics of a worker.

        Neither the password nor the transport options, which can have one too.

        Returns:
            Dictionary with connection details.
        """
        transport = self._transport
        return {
            "hostname": self.hostname,
            "port": self.port,
            "userid": self.userid,
            "virtual_host": self.virtual_host,
            "ssl": bool(self.ssl),
            "heartbeat": self.heartbeat,
            "transport": self._scheme,
            "is_connected": self.is_connected,
            "uri": self.as_uri(),
            "driver_type": transport.driver_type if transport else self._scheme,
            "driver_name": transport.driver_name if transport else self._scheme,
        }

    def supports_exchange_type(self, exchange_type: str) -> bool:
        """Check if the transport supports a given exchange type.

        Args:
            exchange_type: Exchange type (e.g., 'direct', 'fanout', 'topic').

        Returns:
            True if the exchange type is supported.
        """
        if self._transport is not None:
            return exchange_type in getattr(
                self._transport,
                "exchange_types",
                {"direct", "fanout", "topic"},
            )
        # Default: assume all standard types are supported
        return exchange_type in {"direct", "fanout", "topic"}

    # Aliases for backwards compatibility concepts
    @property
    def client(self) -> Connection:
        """Self-reference for old-style channel.connection.client access."""
        return self

    @property
    def connected(self) -> bool:
        """Alias for is_connected."""
        return self.is_connected


BrokerConnection = Connection  # compat
