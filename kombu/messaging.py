"""Sending and receiving messages - Pure asyncio implementation."""

import asyncio
import base64
import uuid
from collections.abc import Awaitable, Callable, Iterable
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING, Any

from .common import maybe_declare
from .compression import compress
from .entity import Exchange, Queue, maybe_delivery_mode
from .exceptions import UnroutableError
from .log import get_logger
from .message import decodes_itself, run_callback
from .serialization import dumps, prepare_accept_content
from .utils.awaiting import must_await
from .utils.functional import maybe_list
from .utils.json import dumps as json_dumps

logger = get_logger(__name__)

if TYPE_CHECKING:
    from .connection import Connection
    from .message import Message
    from .transport.base import Channel

__all__ = ("Consumer", "Exchange", "Producer", "Queue")


def connection_and_channel(
    connection: Connection | Channel | None,
    channel: Channel | None,
) -> tuple[Any, Any]:
    """Tell what the first argument is: programs pass a connection or, as in the docs of kombu, a channel."""
    if connection is None:
        connection = channel
    if hasattr(connection, "basic_consume") and not hasattr(connection, "default_channel"):
        return getattr(connection, "connection", None), channel or connection
    return connection, channel


class Producer:
    """Message Producer - Pure asyncio implementation.

    Arguments:
        connection: The connection to use, or a channel.
        exchange: Default exchange for publishing.
        routing_key: Default routing key.
        serializer: Default serializer. Without one text and bytes are sent as
            they are, and everything else as JSON.
        auto_declare: Automatically declare the exchange. Default is True.
        compression: Default compression method. Disabled by default.
        on_return: Called with (exception, exchange, routing_key, message) for a
            `mandatory` message that the broker could not route. For AMQP.
        channel: Optional channel. If not provided, uses connection's channel.

    Example:
        async with connection.Producer() as producer:
            await producer.publish({'hello': 'world'}, routing_key='my_queue')
    """

    exchange: Exchange
    routing_key: str = ""
    serializer: str | None = None
    compression: str | None = None
    auto_declare: bool = True
    on_return: Callable[..., Any] | None = None

    def __init__(
        self,
        connection: Connection | Channel | None = None,
        exchange: Exchange | str | None = None,
        routing_key: str | None = None,
        serializer: str | None = None,
        auto_declare: bool | None = None,
        compression: str | None = None,
        on_return: Callable[..., Any] | None = None,
        *,
        channel: Channel | None = None,
    ):
        self._connection: Connection
        self._channel: Channel | None
        self._connection, self._channel = connection_and_channel(connection, channel)
        # Without a channel of its own the producer uses the connection's
        # default channel, which is another one after a reconnect.
        self._use_default_channel = self._channel is None
        self._declared = False

        self.exchange = exchange if isinstance(exchange, Exchange) else Exchange(exchange or "")

        self.routing_key = routing_key if routing_key is not None else self.routing_key
        self.serializer = serializer if serializer is not None else self.serializer
        self.compression = compression if compression is not None else self.compression

        if auto_declare is not None:
            self.auto_declare = auto_declare
        if on_return is not None:
            self.on_return = on_return

    @property
    def connection(self) -> Connection:
        """The connection that the producer sends on."""
        return self._connection

    @property
    def channel(self) -> Channel | None:
        """The channel in use, None before the first message without a channel of its own."""
        return self._channel

    async def _ensure_channel(self) -> Channel:
        """Ensure we have a channel."""
        if self._channel is not None and not self._use_default_channel:
            return self._channel
        channel = await self._connection.default_channel()
        if channel is not self._channel:
            self._channel = channel
            self._declared = False
        return channel

    @must_await
    async def maybe_declare(self, entity: Exchange | Queue) -> bool:
        """Declare an exchange or a queue on the channel in use, unless that has already."""
        return await maybe_declare(entity, await self._ensure_channel())

    @must_await
    async def declare(self) -> None:
        """Declare the exchange, once per channel."""
        if self.exchange.name:
            channel = await self._ensure_channel()
            if self._declared:
                return
            await self.exchange.declare(channel)
            if channel is not self._channel:
                return  # replaced meanwhile, and not declared on the new one
        self._declared = True

    @must_await
    async def publish(
        self,
        body: Any,
        routing_key: str | None = None,
        delivery_mode: int | str | None = None,
        mandatory: bool = False,
        immediate: bool = False,
        priority: int | None = None,
        content_type: str | None = None,
        content_encoding: str | None = None,
        serializer: str | None = None,
        headers: dict | None = None,
        compression: str | None = None,
        exchange: Exchange | str | None = None,
        retry: bool = False,
        retry_policy: dict | None = None,
        declare: list | None = None,
        expiration: float | None = None,
        timeout: float | None = None,
        confirm_timeout: float | None = None,
        **kwargs: Any,
    ) -> None:
        """Publish a message.

        Args:
            body: Message body (will be serialized).
            routing_key: Routing key. Uses default if not specified.
            delivery_mode: 1 or "transient", 2 or "persistent". Default is that
                of the exchange, or else persistent.
            mandatory: Have the broker return a message that it cannot route: it
                goes to `on_return`, or else raises an UnroutableError. For AMQP.
            immediate: Not supported by RabbitMQ since version 3, nor by the other brokers.
            priority: Message priority (0-9).
            content_type: The type of a body that is serialized already, which is
                then sent as it is.
            content_encoding: The encoding of such a body. Default is "utf-8" for
                text and "binary" for bytes.
            serializer: Serializer to use. Uses default if not specified.
            headers: Optional message headers.
            compression: Compression method. Uses default if not specified.
            exchange: Exchange to publish to. Uses default if not specified.
            retry: Retry the publish if the connection or the channel fails.
            retry_policy: Options for the retry: ``max_retries``,
                ``interval_start``, ``interval_step``, ``interval_max``,
                ``errback`` and ``retry_errors``, as taken by :meth:`ensure`.
            declare: List of Exchange/Queue objects to declare before publishing.
            expiration: Message TTL in seconds.
            timeout: Seconds the broker has to take the message.
            confirm_timeout: Seconds it has on top of that to confirm it.
            **kwargs: Additional properties.
        """
        attempt = partial(
            self._publish,
            body,
            routing_key=routing_key,
            delivery_mode=delivery_mode,
            mandatory=mandatory,
            immediate=immediate,
            priority=priority,
            content_type=content_type,
            content_encoding=content_encoding,
            serializer=serializer,
            headers=headers,
            compression=compression,
            exchange=exchange,
            declare=declare,
            expiration=expiration,
            timeout=timeout,
            confirm_timeout=confirm_timeout,
            **kwargs,
        )
        if not retry:
            await attempt()
            return
        # The reply can get lost, not only the message. The id lets the broker see that it has this one.
        attempt = partial(attempt, publish_id=str(uuid.uuid7()))
        await self.ensure(attempt, **(retry_policy or {}))

    async def ensure(
        self,
        attempt: Callable[[], Awaitable[None]],
        max_retries: int | None = None,
        interval_start: float = 2.0,
        interval_step: float = 2.0,
        interval_max: float = 30.0,
        errback: Callable[[Exception, float], None] | None = None,
        retry_errors: Iterable[type[Exception]] | None = None,
    ) -> None:
        """Call `attempt` again whenever the broker breaks under it.

        Args:
            attempt: The operation to run, and to run again after a reconnect.
            max_retries: How many times to retry, or None to retry forever.
            interval_start: Seconds to wait before the first retry.
            interval_step: Seconds added to the wait after each retry.
            interval_max: Longest wait between two retries.
            errback: Called with (exc, interval) before each wait.
            retry_errors: More errors to retry on, which do not reconnect.

        Raises:
            kombu.exceptions.OperationalError: The broker still fails after `max_retries` retries.
        """
        with self._connection._reraise_as_library_errors():
            await self._ensure(
                attempt, max_retries, interval_start, interval_step, interval_max, errback, tuple(retry_errors or ())
            )

    async def _ensure(self, attempt, max_retries, interval_start, interval_step, interval_max, errback, retry_errors):
        broker_errors = self._connection.connection_errors + self._connection.channel_errors
        retries = 0
        interval = min(interval_start, interval_max)
        reconnect = False
        session = None

        while True:
            try:
                # Inside the try, so a redial that fails counts as one more retry.
                if reconnect:
                    await self._reconnect(session)
                # Connects first if it has to, so that there is a session to note.
                await self._ensure_channel()
                # A channel handed to this producer may be older than the
                # connection, so its failure is no reason to close that.
                session = self._connection._session if self._use_default_channel else None
                await attempt()
                return
            except UnroutableError:
                raise  # the answer of a broker that works
            except (*retry_errors, *broker_errors) as exc:
                if isinstance(exc, self._connection.refused_errors) and not isinstance(exc, retry_errors):
                    raise  # so is this
                if max_retries is not None and retries >= max_retries:
                    raise
                if not isinstance(exc, self._connection.connection_errors):
                    session = None  # only the channel failed, others still use the connection

                if errback is not None:
                    errback(exc, interval)

                logger.warning("Publish failed, retrying in %.2fs: %r", interval, exc)
                await asyncio.sleep(interval)

                retries += 1
                interval = min(interval + interval_step, interval_max)
                reconnect = not isinstance(exc, retry_errors)

    async def revive(self) -> None:
        """Reconnect and start over on a new channel.

        The broker state this producer built up is gone with the connection, so
        the exchange is declared again on the next publish.
        """
        await self._reconnect(self._connection._session)

    async def _reconnect(self, session: object | None) -> None:
        """Replace `session`, unless another user of the connection already has."""
        self._channel = None
        self._use_default_channel = True
        self._declared = False
        await self._connection._close_session(session)
        await self._connection.connect()

    async def _publish(
        self,
        body: Any,
        *,
        routing_key: str | None,
        delivery_mode: int | str | None,
        mandatory: bool,
        immediate: bool,
        priority: int | None,
        content_type: str | None,
        content_encoding: str | None,
        serializer: str | None,
        headers: dict | None,
        compression: str | None,
        exchange: Exchange | str | None,
        declare: list | None,
        expiration: float | None,
        timeout: float | None,
        confirm_timeout: float | None,
        publish_id: str | None = None,
        **kwargs: Any,
    ) -> None:
        channel = await self._ensure_channel()

        # Auto declare
        if self.auto_declare and not self._declared:
            await self.declare()

        # A failed declare means the broker's entity does not match this one,
        # which the caller has to hear about; the channel is dead afterwards anyway.
        if declare:
            for entity in declare:
                await maybe_declare(entity, channel)

        # Resolve defaults
        routing_key = routing_key if routing_key is not None else self.routing_key
        compression = compression if compression is not None else self.compression
        # Copied so the envelope keys below do not leak into a headers dict the
        # caller reuses for the next publish.
        headers = {} if headers is None else dict(headers)

        if exchange is None:
            exchange = self.exchange
        exchange_name = exchange if isinstance(exchange, str) else exchange.name

        # Serialize the body
        if not content_type:
            content_type, content_encoding, serialized_body = dumps(body, serializer or self.serializer)
        else:
            content_encoding = content_encoding or ("utf-8" if isinstance(body, str) else "binary")
            serialized_body = body.encode(content_encoding) if isinstance(body, str) else bytes(memoryview(body))

        if compression:
            serialized_body, headers["compression"] = compress(serialized_body, compression)

        # Build message envelope
        properties = {
            **kwargs,
            # Of an exchange given by name only that of the producer is known.
            "delivery_mode": maybe_delivery_mode(
                delivery_mode or (self.exchange if isinstance(exchange, str) else exchange).delivery_mode
            ),
        }
        if exchange_name:
            # For the brokers without exchanges, whose messages know only their queue.
            properties["delivery_info"] = {"exchange": exchange_name, "routing_key": routing_key}
        if priority is not None:
            properties["priority"] = priority
        if expiration is not None:
            properties["expiration"] = str(int(expiration * 1000))
        if isinstance(properties.get("reply_to"), Queue):
            properties["reply_to"] = properties["reply_to"].name

        # Encode body for JSON envelope
        body_str = serialized_body
        if isinstance(serialized_body, bytes):
            if compression:
                # Compressed bytes are not text, even when they happen to decode.
                body_str = None
            else:
                try:
                    body_str = serialized_body.decode(content_encoding or "utf-8")
                except UnicodeDecodeError, LookupError:  # fmt: skip
                    # Binary serializers (pickle, msgpack) produce non-UTF-8 bytes
                    body_str = None
            if body_str is None:
                body_str = base64.b64encode(serialized_body).decode("ascii")
                headers["body_encoding"] = "base64"

        message = {
            "body": body_str,
            "content-type": content_type,
            "content-encoding": content_encoding,
            "properties": properties,
            "headers": headers,
        }

        # Encode and publish
        message_bytes = json_dumps(message).encode("utf-8")
        options: dict[str, Any] = {}
        if mandatory:
            options.update(mandatory=True, on_return=self.on_return)
        if immediate:
            options["immediate"] = True
        limits = [limit for limit in (timeout, confirm_timeout) if limit is not None]
        async with asyncio.timeout(sum(limits)) if limits else nullcontext():
            await channel.publish(
                message=message_bytes,
                exchange=exchange_name,
                routing_key=routing_key,
                publish_id=publish_id,
                **options,
            )

    @must_await
    async def release(self) -> None:
        """Release the producer (alias for close)."""
        await self.close()

    @must_await
    async def close(self) -> None:
        """Close the producer."""
        # Channel is managed by connection, don't close it

    async def __aenter__(self) -> Producer:
        """Async context manager entry.

        The channel opens and the exchange is declared on the first publish,
        so that a ``retry`` publish also covers them.
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """Async context manager exit."""
        await self.close()

    def __repr__(self) -> str:
        return f"<Producer: {self._connection}>"


class Consumer:
    """Message Consumer - Pure asyncio implementation.

    Arguments:
        connection: The connection to use, or a channel.
        queues: List of queues to consume from.
        no_ack: Don't require message acknowledgment. Default is what each queue says.
        auto_declare: Declare the queues when consuming starts. Default is True.
        callbacks: List of callbacks to call with (body, message) when a message
            is received, plain or coroutine functions.
        on_decode_error: Called with (message, exc) when a body will not
            decode. Without one the error reaches the caller draining events.
        on_message: Called with the raw message instead of the callbacks.
        accept: List of accepted content types.
        prefetch_count: Number of messages to prefetch, applied when
            consuming starts.
        channel: Optional channel. If not provided, uses connection's channel.

    Example:
        async with connection.Consumer([queue], callbacks=[on_message]):
            await connection.drain_events(timeout=1.0)
    """

    #: What a subclass can define in place of the arguments.
    callbacks: list[Callable]
    no_ack: bool | None = None
    auto_declare: bool = True
    on_message: Callable | None = None
    on_decode_error: Callable | None = None
    prefetch_count: int | None = None

    def __init__(
        self,
        connection: Connection | Channel | None = None,
        queues: Iterable[Queue] | Queue | None = None,
        no_ack: bool | None = None,
        auto_declare: bool | None = None,
        callbacks: list[Callable] | None = None,
        on_decode_error: Callable | None = None,
        on_message: Callable | None = None,
        accept: Iterable[str] | None = None,
        prefetch_count: int | None = None,
        *,
        channel: Channel | None = None,
    ):
        self._connection: Connection | None
        self._channel: Channel | None
        self._connection, self._channel = connection_and_channel(connection, channel)
        # As for a producer: the default channel is another one after a reconnect.
        self._use_default_channel = self._channel is None
        #: The queues to consume from.
        self.queues: list[Queue] = list(maybe_list(queues) or ())
        # The list of the caller itself, who may fill it later.
        self.callbacks = list(getattr(self, "callbacks", None) or ()) if callbacks is None else callbacks
        # None accepts everything, an empty list nothing.
        self.accept = prepare_accept_content(accept)
        if no_ack is not None:
            self.no_ack = no_ack
        if auto_declare is not None:
            self.auto_declare = auto_declare
        # on_message receives just (message,): the raw message, no body decode.
        # Regular callbacks receive (body, message).
        if on_message is not None:
            self.on_message = on_message
        if on_decode_error is not None:
            self.on_decode_error = on_decode_error
        if prefetch_count is not None:
            self.prefetch_count = prefetch_count
        #: The queues to consume from, by name. The tag is None as long as the
        #: queue has no consumer on the current channel.
        self._consumer_tags: dict[str, str | None] = {}
        # Held while registering, so that a queue gets no second consumer.
        self._register_lock = asyncio.Lock()
        self._running = False
        self._declared: set[str] = set()

    @property
    def connection(self) -> Connection | None:
        """The connection that the consumer uses."""
        return self._connection

    @property
    def channel(self) -> Channel | None:
        """The channel in use, None before :meth:`consume` without a channel of its own."""
        return self._channel

    def register_callback(self, callback: Callable) -> None:
        """Register a callback to be called when a message is received."""
        self.callbacks.append(callback)

    async def _ensure_channel(self) -> Channel:
        """Ensure we have a channel."""
        # A closed connection would connect again to answer with a new one.
        if self._channel is not None and (not self._use_default_channel or getattr(self._connection, "_closed", False)):
            return self._channel
        channel = await self._connection.default_channel()  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
        if channel is not self._channel:
            self._channel = channel
            self._running = False
            self._declared.clear()
            self._consumer_tags = dict.fromkeys(self._consumer_tags)
        return channel

    @must_await
    async def declare(self) -> None:
        """Declare the queues that have not been declared yet."""
        await self._declare(self.queues)

    async def _declare(self, queues: list[Queue]) -> None:
        channel = await self._ensure_channel()
        for queue in queues:
            if queue.name in self._declared:
                continue
            await queue.declare(channel)
            if channel is not self._channel:
                return  # replaced meanwhile, and not declared on the new one
            self._declared.add(queue.name)

    @must_await
    async def consume(self, no_ack: bool | None = None) -> None:
        """Start consuming from every queue that has no broker consumer yet.

        Called again after :meth:`add_queue`, it declares and consumes the new
        queue and leaves the queues it is already consuming alone.
        `no_ack` replaces that of the consumer.
        """
        if no_ack is not None:
            self.no_ack = no_ack
        channel = await self._ensure_channel()
        shared = channel is getattr(self._connection, "_default_channel", None)
        if shared:
            self._use_default_channel = True

        added = [queue.name for queue in self.queues if queue.name not in self._consumer_tags]
        self._consumer_tags.update(dict.fromkeys(added))
        try:
            await self._register()
        except BaseException:
            for name in added:
                if self._consumer_tags.get(name) is None:
                    self._consumer_tags.pop(name, None)
            raise

        if shared:
            self._connection._add_consumer(self)  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]

    async def _register(self) -> None:
        """Register a consumer for each queue in `_consumer_tags` without one.

        The connection calls this too, when its default channel is a new one.
        """
        async with self._register_lock:
            channel = await self._ensure_channel()

            if not self._running:
                if self.prefetch_count is not None:
                    # Before the first basic_consume: the broker applies a prefetch
                    # count to the consumers registered after it, not before.
                    await self.qos(prefetch_count=self.prefetch_count)
                self._running = True

            queues = [queue for queue in self.queues if queue.name in self._consumer_tags]
            if self.auto_declare:
                await self._declare(queues)

            for queue in queues:
                if self._consumer_tags.get(queue.name, "") is not None:
                    continue
                # Only if there are some, for the channels of others that do not know them.
                arguments: dict[str, Any] = {"arguments": queue.consumer_arguments} if queue.consumer_arguments else {}
                tag = await channel.basic_consume(
                    queue=queue.name,
                    callback=self._on_message,
                    no_ack=bool(queue.no_ack if self.no_ack is None else self.no_ack),
                    **arguments,
                )
                if channel is self._channel and queue.name in self._consumer_tags:
                    self._consumer_tags[queue.name] = tag
                else:
                    # Cancelled, or the channel replaced, during the call.
                    await channel.basic_cancel(tag)

    @decodes_itself
    async def _on_message(self, _body: None, message: Message) -> None:
        """Handle received message."""
        if self.accept is not None:
            message.accept = self.accept

        if self.on_message is not None:
            # Raw message callback: it receives the message and decodes if it
            # wants to, which is where `accept` is then enforced.
            await run_callback(message, self.on_message, message)
            return

        try:
            if message.errors:
                message._reraise_error()
            body = message.decode()
        except Exception as exc:
            if self.on_decode_error is None:
                raise
            await run_callback(message, self.on_decode_error, message, exc)
            return

        await run_callback(message, self.receive, body, message)

    @must_await
    async def receive(self, body: Any, message: Message) -> None:
        """Call the callbacks. A subclass can handle the message itself instead."""
        if not self.callbacks:
            raise NotImplementedError("Consumer does not have any callbacks")
        for callback in self.callbacks:
            await run_callback(message, callback, body, message)

    @must_await
    async def cancel(self) -> None:
        """Cancel consuming."""
        self._running = False
        if self._use_default_channel and hasattr(self._connection, "_remove_consumer"):
            self._connection._remove_consumer(self)  # type: ignore[union-attr]

        # Name by name, as _register() may still add a tag meanwhile.
        while self._consumer_tags:
            name, tag = next(iter(self._consumer_tags.items()))
            if tag is not None and self._channel is not None:
                await self._channel.basic_cancel(tag)
            self._consumer_tags.pop(name, None)
            # An auto-delete queue is gone with its last consumer.
            self._declared.discard(name)

    @must_await
    async def qos(self, prefetch_count: int = 0) -> None:
        """Set the prefetch count on this consumer's channel."""
        self.prefetch_count = prefetch_count
        channel = await self._ensure_channel()
        await channel.basic_qos(prefetch_count=prefetch_count)

    @must_await
    async def purge(self) -> int:
        """Purge all queues, which are declared first if ``auto_declare`` is set.

        Returns the total number of messages purged.
        """
        total = 0
        channel = await self._ensure_channel()
        if self.auto_declare:
            await self.declare()
        for queue in self.queues:
            total += await channel.queue_purge(queue.name)
        return total

    def add_queue(self, queue: Queue) -> Queue:
        """Add a queue to consume from."""
        if all(q.name != queue.name for q in self.queues):
            self.queues.append(queue)
        return queue

    def consuming_from(self, queue: str | Queue) -> bool:
        """Check if currently consuming from the given queue: after :meth:`consume`, until it is cancelled."""
        return (queue if isinstance(queue, str) else queue.name) in self._consumer_tags

    @must_await
    async def cancel_by_queue(self, queue: str | Queue) -> None:
        """Stop consuming from one queue, leaving the others running."""
        name = queue if isinstance(queue, str) else queue.name
        tag = self._consumer_tags.pop(name, None)
        if tag is not None and self._channel is not None:
            await self._channel.basic_cancel(tag)
        self.queues = [q for q in self.queues if q.name != name]
        self._declared.discard(name)

    @must_await
    async def close(self) -> None:
        """Close the consumer."""
        await self.cancel()

    async def __aenter__(self) -> Consumer:
        """Async context manager entry."""
        await self.consume()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """Async context manager exit."""
        await self.close()

    def __repr__(self) -> str:
        return f"<Consumer: {len(self.queues)} queues on {self._connection}>"
