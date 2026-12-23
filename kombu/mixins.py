"""Mixins - Pure asyncio implementation."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from itertools import count
from typing import TYPE_CHECKING, Any

from .exceptions import UnroutableError
from .log import get_logger
from .messaging import Consumer
from .utils.awaiting import must_await
from .utils.encoding import safe_repr
from .utils.limits import TokenBucket
from .utils.objects import cached_property

if TYPE_CHECKING:
    from collections.abc import Callable

    from .connection import Connection
    from .transport.base import Channel

__all__ = ("ConsumerMixin",)

# ConsumerMixin.Consumer shadows the imported name inside the class body, which
# makes the bare name ambiguous in annotations there.
_Consumer = Consumer

logger = get_logger(__name__)
debug, info, warn, error = (logger.debug, logger.info, logger.warning, logger.error)

W_CONN_LOST = """\
Connection to broker lost, trying to re-establish connection...\
"""

W_CONN_ERROR = """\
Broker connection error, trying again in %s seconds: %r.\
"""


async def _call(hook: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Call a hook of a subclass, which can be a plain function too."""
    result = hook(*args, **kwargs)
    if asyncio.iscoroutine(result):
        await result


class ConsumerMixin:
    """Convenience mixin for implementing async consumer programs.

    Pure asyncio implementation.

    The basic class would need a :attr:`connection` attribute
    which must be a :class:`~kombu.Connection` instance,
    and define a :meth:`get_consumers` method that returns a list
    of :class:`kombu.Consumer` instances to use.

    Example:
        class Worker(ConsumerMixin):
            task_queue = Queue('tasks', Exchange('tasks'), 'tasks')

            def __init__(self, connection):
                self.connection = connection

            def get_consumers(self, Consumer, channel):
                return [Consumer(queues=[self.task_queue],
                                 callbacks=[self.on_task])]

            async def on_task(self, body, message):
                print(f'Got task: {body!r}')
                await message.ack()

        # Run the worker:
        async with Connection('redis://localhost') as conn:
            worker = Worker(conn)
            await worker.run()

    The hooks below, like the callbacks, can be plain or coroutine functions.

    Methods:
        * extra_context(connection, channel)

            Optional extra async context manager that will be entered
            after the connection and consumers have been set up.
            Takes arguments (connection, channel).

        * on_connection_error(exc, interval)

            Handler called if the connection is lost or unavailable.
            Takes arguments (exc, interval), where interval is the time
            in seconds when the connection will be retried.
            The default handler will log the exception.

        * on_connection_revived()

            Handler called as soon as the connection is re-established
            after connection failure. Takes no arguments.

        * on_consume_ready(connection, channel, consumers)

            Handler called when the consumer is ready to accept messages.
            Takes arguments (connection, channel, consumers).

        * on_consume_end(connection, channel)

            Handler called after the consumers are canceled.
            Takes arguments (connection, channel).

        * on_iteration()

            Handler called for every iteration while draining events.
            Takes no arguments.

        * on_decode_error(message, exc)

            Handler called if a consumer was unable to decode
            the body of a message. Takes arguments (message, exc).
    """

    #: The connection to use
    connection: Connection

    #: maximum number of retries trying to re-establish the connection,
    #: if the connection is lost/unavailable.
    connect_max_retries: int | None = None

    #: When this is set to true the consumer should stop consuming
    #: and return, so that it can be joined if it is the implementation
    #: of a task.
    should_stop: bool = False

    def get_consumers(self, ConsumerFactory, channel: Channel) -> list[_Consumer]:
        """Return list of consumers.

        Override this method to define the consumers.

        Args:
            ConsumerFactory: Partial Consumer class bound to channel.
            channel: The channel to use.

        Returns:
            List of Consumer instances.
        """
        raise NotImplementedError("Subclass responsibility")

    async def on_connection_revived(self) -> None:
        """Called when connection is re-established after failure."""

    async def on_consume_ready(
        self,
        connection: Connection,
        channel: Channel,
        consumers: list[_Consumer],
        **kwargs: Any,
    ) -> None:
        """Called when consumer is ready to receive messages."""

    async def on_consume_end(self, connection: Connection, channel: Channel) -> None:
        """Called after consumers are canceled."""

    async def on_iteration(self) -> None:
        """Called for every iteration while draining events."""

    async def on_decode_error(self, message: Any, exc: Exception) -> None:
        """Called when message body cannot be decoded."""
        error(
            "Can't decode message body: %r (type:%r encoding:%r raw:%r')",
            exc,
            message.content_type,
            message.content_encoding,
            safe_repr(message.body),
        )
        await message.ack()

    def on_connection_error(self, exc: Exception, interval: float) -> None:
        """Called when connection error occurs."""
        warn(W_CONN_ERROR, interval, exc, exc_info=1)

    @asynccontextmanager
    async def extra_context(self, connection: Connection, channel: Channel):
        """Optional extra async context manager.

        Override to add custom context around consumption.
        """
        yield

    @must_await
    async def run(self, _tokens: int = 1, **kwargs: Any) -> None:
        """Run the consumer.

        This will loop forever (or until should_stop is True),
        consuming messages and handling connection errors.
        """
        restart_limit = self.restart_limit
        errors = self.connection.connection_errors + self.connection.channel_errors

        while not self.should_stop:
            try:
                if restart_limit.can_consume(_tokens):
                    async for _ in self.consume(limit=None, **kwargs):
                        pass
                else:
                    await asyncio.sleep(restart_limit.expected_time(_tokens))
            except UnroutableError:
                raise  # of a callback that publishes, the broker is fine
            except errors:
                # Only the broker going away is worth starting over for. The
                # rate limiter above is what keeps that from spinning.
                warn(W_CONN_LOST, exc_info=1)

    @asynccontextmanager
    async def consumer_context(self, **kwargs: Any):
        """Async context manager for consumer setup.

        Yields (connection, channel, consumers) tuple.
        """
        async with self.Consumer() as (connection, channel, consumers), self.extra_context(connection, channel):
            await _call(self.on_consume_ready, connection, channel, consumers, **kwargs)
            yield connection, channel, consumers

    async def consume(
        self,
        limit: int | None = None,
        timeout: float | None = None,
        safety_interval: float = 1.0,
        **kwargs: Any,
    ):
        """Async generator for consuming messages.

        Args:
            limit: Maximum number of messages to consume.
            timeout: Overall timeout in seconds.
            safety_interval: Timeout for each drain_events call.
            **kwargs: Additional arguments passed to consumer_context.

        Yields:
            None after each message is processed.
        """
        elapsed = 0.0

        async with self.consumer_context(**kwargs) as (conn, channel, consumers):
            for _i in range(limit) if limit else count():
                if self.should_stop:
                    break

                await _call(self.on_iteration)

                try:
                    await conn.drain_events(timeout=safety_interval)
                    yield
                    elapsed = 0.0
                except TimeoutError:
                    elapsed += safety_interval
                    if timeout and elapsed >= timeout:
                        raise
                except OSError:
                    if not self.should_stop:
                        raise

        debug("consume exiting")

    def create_connection(self) -> Connection:
        """Create a new connection (clone of current)."""
        return self.connection.clone()

    @asynccontextmanager
    async def establish_connection(self):
        """Async context manager to establish and yield connection."""
        conn = self.create_connection()
        try:
            await conn.ensure_connection(
                errback=self.on_connection_error,
                max_retries=self.connect_max_retries,
            )
            yield conn
        finally:
            await conn.close()

    @asynccontextmanager
    async def Consumer(self):
        """Async context manager for consumer setup.

        Yields (connection, channel, consumers) tuple.
        """
        async with self.establish_connection() as conn:
            await _call(self.on_connection_revived)
            info("Connected to %s", conn.as_uri())

            channel = await conn.default_channel()
            ConsumerFactory = partial(
                Consumer,
                conn,
                channel=channel,
                on_decode_error=self.on_decode_error,
            )

            consumers = self.get_consumers(ConsumerFactory, channel)

            # Enter all consumers
            for consumer in consumers:
                await consumer.consume()

            try:
                yield conn, channel, consumers
            finally:
                # Cancel all consumers
                for consumer in consumers:
                    await consumer.cancel()

                debug("Consumers canceled")
                await _call(self.on_consume_end, conn, channel)

        debug("Connection closed")

    @cached_property
    def restart_limit(self) -> TokenBucket:
        """Rate limiter for connection restarts."""
        return TokenBucket(1)
