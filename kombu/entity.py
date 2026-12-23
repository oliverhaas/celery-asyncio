"""Exchange and Queue declarations for pure asyncio Kombu."""

from collections.abc import Callable, Iterable
from copy import copy
from typing import TYPE_CHECKING, Any, Self

from .exceptions import NotBoundError
from .log import get_logger
from .utils.awaiting import must_await

if TYPE_CHECKING:
    from .connection import Connection
    from .transport.base import Channel

__all__ = ("Exchange", "Queue", "binding", "maybe_delivery_mode")

TRANSIENT_DELIVERY_MODE = 1
PERSISTENT_DELIVERY_MODE = 2
DELIVERY_MODES = {
    "transient": TRANSIENT_DELIVERY_MODE,
    "persistent": PERSISTENT_DELIVERY_MODE,
}

logger = get_logger(__name__)


def maybe_delivery_mode(
    v: int | str | None,
    modes: dict | None = None,
    default: int = PERSISTENT_DELIVERY_MODE,
) -> int:
    """Get delivery mode by name (or none if undefined)."""
    modes = DELIVERY_MODES if modes is None else modes
    if v:
        # Settings from the command line are text, also the number.
        return int(v) if isinstance(v, int) or v.isdigit() else modes[v]
    return default


class _Entity:
    """What exchanges, queues and bindings have in common."""

    #: The options of the entity, each with the type it is converted to or None.
    attrs: tuple[tuple[str, Callable[[Any], Any] | None], ...] = ()

    def as_dict(self, recurse: bool = False) -> dict[str, Any]:
        """Return the options as a dictionary, with `recurse` those of the entities in it too."""

        def value(name: str, convert: Callable[[Any], Any] | None) -> Any:
            v = getattr(self, name)
            if recurse and isinstance(v, _Entity):
                return v.as_dict(recurse=True)
            return v if v is None or convert is None else convert(v)

        return {name: value(name, convert) for name, convert in self.attrs}


class _MaybeChannelBound(_Entity):
    """An entity whose methods can go without a channel once it is bound to one.

    Bound to a connection, it uses the default channel that this has at the
    time of the call, so it outlives a reconnect.
    """

    _channel: Channel | Connection | None = None

    def __call__(self, channel: Channel | Connection) -> Self:
        """The same as :meth:`bind`."""
        return self.bind(channel)

    def bind(self, channel: Channel | Connection) -> Self:
        """Return a copy that is bound to `channel`, a channel or a connection."""
        return copy(self).maybe_bind(channel)

    def maybe_bind(self, channel: Channel | Connection | None) -> Self:
        """Bind this instance to `channel` unless it is bound already."""
        if channel is not None and not self.is_bound:
            self._channel = channel
            self._when_bound()
        return self

    def _when_bound(self) -> None:
        pass

    @property
    def is_bound(self) -> bool:
        return self._channel is not None

    @property
    def channel(self) -> Channel | Connection:
        """The channel or the connection this is bound to."""
        if self._channel is None:
            raise NotBoundError(f"{self!r} is not bound to a channel: pass one, or use bind(channel)")
        return self._channel

    async def _open_channel(self, channel: Channel | Connection | None) -> Channel:
        """The channel for one call: `channel`, or the one this is bound to."""
        if channel is None:
            channel = self.channel
        if hasattr(type(channel), "default_channel"):  # a connection
            return await channel.default_channel()  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
        return channel  # type: ignore[return-value]  # ty: ignore[invalid-explicit-return]

    def __getstate__(self) -> dict[str, Any]:
        # For copies and pickles: neither the copy nor another process shares the channel.
        return {name: value for name, value in self.__dict__.items() if name != "_channel"}

    def _repr(self, item: str) -> str:
        return f"<{item} bound to {self._channel!r}>" if self.is_bound else f"<unbound {item}>"


class Exchange(_MaybeChannelBound):
    """An Exchange declaration.

    Arguments:
        name: Name of the exchange. Default is '' (default exchange).
        type: Exchange type ('direct', 'fanout', 'topic'). Default is 'direct'.
        channel: The channel or the connection this exchange is bound to.
        durable: Survive broker restart. Default is True.
        auto_delete: Delete when no queues bound. Default is False.
        passive: Do not create the exchange, only make sure that it is there.
            For AMQP, the other transports have no exchange to look for.
        delivery_mode: Default delivery mode for messages.
        arguments: Additional exchange arguments.
        no_declare: Never declare this exchange.

    In Redis, exchanges are emulated:
        - direct: Messages go to queue matching routing_key
        - fanout: Messages go to all bound queues (via pub/sub)
        - topic: Messages match queue patterns
    """

    TRANSIENT_DELIVERY_MODE = TRANSIENT_DELIVERY_MODE
    PERSISTENT_DELIVERY_MODE = PERSISTENT_DELIVERY_MODE

    attrs = (
        ("name", None),
        ("type", None),
        ("arguments", None),
        ("durable", bool),
        ("passive", bool),
        ("auto_delete", bool),
        ("delivery_mode", None),
        ("no_declare", bool),
    )

    def __init__(
        self,
        name: str = "",
        type: str = "",
        channel: Channel | Connection | None = None,
        *,
        durable: bool = True,
        auto_delete: bool = False,
        passive: bool = False,
        delivery_mode: int | str | None = None,
        arguments: dict | None = None,
        no_declare: bool = False,
    ):
        self.name = name
        self.type = type or "direct"
        self.durable = durable
        self.auto_delete = auto_delete
        self.passive = passive
        self.delivery_mode = maybe_delivery_mode(delivery_mode) if delivery_mode else None
        self.arguments = dict(arguments or {})
        self.no_declare = no_declare
        self.maybe_bind(channel)

    def __hash__(self) -> int:
        return hash(f"E|{self.name}")

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Exchange):
            return (
                self.name == other.name
                and self.type == other.type
                and self.arguments == other.arguments
                and self.durable == other.durable
                and self.auto_delete == other.auto_delete
                and self.delivery_mode == other.delivery_mode
            )
        return NotImplemented

    def __repr__(self) -> str:
        return self._repr(str(self))

    def __str__(self) -> str:
        return f"Exchange {self.name or repr('')}({self.type})"

    @property
    def can_cache_declaration(self) -> bool:
        """Whether one declaration holds for as long as the channel does.

        The broker drops an auto-delete exchange once its last queue lets go
        of it, so that one has to be declared every time, as upstream does.
        """
        return not self.auto_delete

    @must_await
    async def declare(self, channel: Channel | Connection | None = None, *, nowait: bool = False) -> None:
        """Declare the exchange.

        For Redis, this is a no-op since Redis doesn't have real exchanges.
        We track exchange metadata for routing purposes.
        `nowait` is taken for programs that pass it, the answer is always awaited.
        """
        if not self.no_declare:
            await (await self._open_channel(channel)).declare_exchange(self)

    @must_await
    async def delete(self, channel: Channel | Connection | None = None, *, nowait: bool = False) -> None:
        """Delete the exchange, and its bindings with it."""
        await (await self._open_channel(channel)).exchange_delete(self.name)

    def binding(
        self,
        routing_key: str = "",
        arguments: dict | None = None,
        unbind_arguments: dict | None = None,
    ) -> binding:  # ty: ignore[invalid-type-form]
        """Return a binding to this exchange, for the `bindings` of a queue."""
        return binding(self, routing_key, arguments, unbind_arguments)


class Queue(_MaybeChannelBound):
    """A Queue declaration.

    Arguments:
        name: Name of the queue. Default is '' (auto-generated).
        exchange: The Exchange the queue binds to, or a list of bindings.
        routing_key: The binding key. Interpretation depends on exchange type.
        channel: The channel or the connection this queue is bound to.
        bindings: Bindings (:class:`binding`) of a queue that has several, to
            one exchange or to more. `exchange` and `routing_key` do not count then.
        durable: Survive broker restart. Default is True.
        exclusive: Only consumable by current connection. Implies `auto_delete`.
            Default is False.
        auto_delete: Delete when all consumers finished. Default is False.
        queue_arguments: Arguments for queue declare.
        binding_arguments: Arguments for queue bind.
        consumer_arguments: Arguments for consume.
        no_declare: Never declare this queue.
        expires: Queue expiry time in seconds.
        message_ttl: Message TTL in seconds.
        max_length: Maximum number of messages.
        max_length_bytes: Maximum total size in bytes.
        max_priority: Enable priority queue with max priority level.
        no_ack: Don't require acknowledgment. Default is False.
        alias: Another name for the queue, for the routes of an app.
    """

    attrs = (
        ("name", None),
        ("exchange", None),
        ("routing_key", None),
        ("queue_arguments", None),
        ("binding_arguments", None),
        ("consumer_arguments", None),
        ("durable", bool),
        ("exclusive", bool),
        ("auto_delete", bool),
        ("no_ack", None),
        ("alias", None),
        ("bindings", list),
        ("no_declare", bool),
        ("expires", float),
        ("message_ttl", float),
        ("max_length", int),
        ("max_length_bytes", int),
        ("max_priority", int),
    )

    #: Whether the routing key is the name only because no key was given.
    _routing_key_omitted = False

    def __init__(
        self,
        name: str = "",
        exchange: Exchange | str | Iterable[binding] | None = None,
        routing_key: str = "",
        channel: Channel | Connection | None = None,
        bindings: Iterable[binding] | None = None,
        *,
        durable: bool = True,
        exclusive: bool = False,
        auto_delete: bool = False,
        queue_arguments: dict | None = None,
        binding_arguments: dict | None = None,
        consumer_arguments: dict | None = None,
        no_declare: bool = False,
        expires: float | None = None,
        message_ttl: float | None = None,
        max_length: int | None = None,
        max_length_bytes: int | None = None,
        max_priority: int | None = None,
        no_ack: bool = False,
        alias: str | None = None,
    ):
        self.name = name
        self.bindings = set(bindings or ())
        self.exchange: Exchange | None = None
        if isinstance(exchange, str):
            self.exchange = Exchange(exchange) if exchange else None
        elif isinstance(exchange, Exchange):
            self.exchange = exchange
        elif exchange is not None:
            self.bindings.update(exchange)
        if self.bindings:
            self.exchange = None
        self.routing_key = routing_key or name
        self._routing_key_omitted = not routing_key
        self.durable = durable
        self.exclusive = exclusive
        self.auto_delete = auto_delete or exclusive
        # Copies, as the limits below and `task_queue_max_priority` are written into them.
        self.queue_arguments = dict(queue_arguments or {})
        self.binding_arguments = dict(binding_arguments or {})
        self.consumer_arguments = dict(consumer_arguments or {})
        self.no_declare = no_declare
        self.expires = expires
        self.message_ttl = message_ttl
        self.max_length = max_length
        self.max_length_bytes = max_length_bytes
        self.max_priority = max_priority
        self.no_ack = no_ack
        self.alias = alias

        # Build queue_arguments from convenience properties
        if expires is not None:
            self.queue_arguments["x-expires"] = int(expires * 1000)
        if message_ttl is not None:
            self.queue_arguments["x-message-ttl"] = int(message_ttl * 1000)
        if max_length is not None:
            self.queue_arguments["x-max-length"] = max_length
        if max_length_bytes is not None:
            self.queue_arguments["x-max-length-bytes"] = max_length_bytes
        if max_priority is not None:
            self.queue_arguments["x-max-priority"] = max_priority

        self.maybe_bind(channel)

    def _when_bound(self) -> None:
        if self.exchange:
            self.exchange = self.exchange.bind(self.channel)

    @classmethod
    def from_dict(
        cls,
        name: str,
        *,
        exchange: Exchange | dict[str, Any] | str | None = None,
        exchange_type: str | None = None,
        exchange_durable: bool | None = None,
        exchange_auto_delete: bool | None = None,
        exchange_arguments: dict | None = None,
        delivery_mode: int | str | None = None,
        routing_key: str | None = None,
        binding_key: str | None = None,
        durable: bool | None = None,
        auto_delete: bool | None = None,
        queue_durable: bool | None = None,
        queue_auto_delete: bool | None = None,
        bindings: Iterable[binding | dict[str, Any]] | None = None,
        **options: Any,
    ) -> Queue:
        """Create a queue from the options of `task_queues` and `control.add_consumer()`.

        `durable` and `auto_delete` count for the queue and for an exchange given by name.
        Takes what :meth:`as_dict` returns, the exchange as a dictionary included.
        """

        def first(*values: bool | None, default: bool) -> bool:
            return next((value for value in values if value is not None), default)

        if isinstance(exchange, dict):
            exchange = Exchange(**exchange)
        elif exchange and not isinstance(exchange, Exchange):
            exchange = Exchange(
                exchange,
                exchange_type or "",
                durable=first(exchange_durable, durable, default=True),
                auto_delete=first(exchange_auto_delete, auto_delete, default=False),
                delivery_mode=delivery_mode,
                arguments=exchange_arguments,
            )

        known = {attr for attr, _ in cls.attrs}
        unknown = [option for option in options if option not in known]
        if unknown:
            # An option from a newer release, or a typing error in a queue that worked so far.
            logger.warning("Queue %r: ignoring unknown options: %s", name, ", ".join(sorted(unknown)))

        return cls(
            name,
            exchange or None,
            binding_key or routing_key or "",
            bindings=[B if isinstance(B, binding) else binding.from_dict(**B) for B in bindings or ()],
            durable=first(queue_durable, durable, default=True),
            auto_delete=first(queue_auto_delete, auto_delete, default=False),
            **{option: value for option, value in options.items() if option in known},
        )

    def as_dict(self, recurse: bool = False) -> dict[str, Any]:
        """Return the options as a dictionary, with `recurse` the exchange and the bindings too."""
        options = super().as_dict(recurse)
        if recurse:
            options["bindings"] = [B.as_dict(recurse=True) for B in options["bindings"]]
        return options

    def __hash__(self) -> int:
        return hash(f"Q|{self.name}")

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Queue):
            return (
                self.name == other.name
                and self.exchange == other.exchange
                and self.routing_key == other.routing_key
                and self.queue_arguments == other.queue_arguments
                and self.binding_arguments == other.binding_arguments
                and self.consumer_arguments == other.consumer_arguments
                and self.durable == other.durable
                and self.exclusive == other.exclusive
                and self.auto_delete == other.auto_delete
            )
        return NotImplemented

    def __repr__(self) -> str:
        if self.bindings:
            return self._repr(f"Queue {self.name} -> [{', '.join(map(str, self.bindings))}]")
        return self._repr(f"Queue {self.name} -> {self.exchange!r} -> {self.routing_key}")

    @property
    def _binding_keys(self) -> tuple[str, ...]:
        """The keys that :meth:`queue_bind` binds with.

        Without a key classic kombu binds with "" and this one always did with the name: both, for the publishers of either.
        """
        omitted = self._routing_key_omitted and self.routing_key == self.name
        # Every binding of a fanout exchange gets everything.
        if omitted and self.name and self.exchange and self.exchange.type != "fanout":
            return "", self.name
        return (self.routing_key,)

    @property
    def can_cache_declaration(self) -> bool:
        """Whether one declaration holds for as long as the channel does.

        The broker deletes an auto-delete queue when its last consumer goes and
        an expiring one once it sits unused, taking the binding with it, so
        those are declared every time, as upstream does. So is a queue bound to
        an exchange that can go away on its own.
        """
        if self.auto_delete or "x-expires" in self.queue_arguments:
            return False
        exchanges = [self.exchange, *(B.exchange for B in self.bindings)]
        return all(exchange is None or exchange.can_cache_declaration for exchange in exchanges)

    @must_await
    async def declare(self, channel: Channel | Connection | None = None, *, nowait: bool = False) -> str:
        """Declare the exchange, the queue, and the binding between the two.

        A queue on its own receives nothing on a broker with real exchanges, so
        declaring one means declaring all three, or all its `bindings`.

        Returns the queue name (useful for auto-generated names).
        """
        if self.no_declare:
            return self.name
        ch = await self._open_channel(channel)
        if self.exchange is not None:
            await self.exchange.declare(ch)
        name = await ch.declare_queue(self)
        await self.queue_bind(ch)
        for B in self.bindings:
            await B.declare(ch)
            await B.bind(self, ch)
        return name

    @must_await
    async def queue_bind(self, channel: Channel | Connection | None = None, *, nowait: bool = False) -> None:
        """Bind the queue to its exchange, at the broker."""
        # Every queue is bound to the default exchange.
        if self.exchange and self.exchange.name:
            for routing_key in self._binding_keys:
                await self.bind_to(self.exchange, routing_key, self.binding_arguments, channel=channel)

    @must_await
    async def bind_to(
        self,
        exchange: Exchange | str = "",
        routing_key: str = "",
        arguments: dict | None = None,
        *,
        nowait: bool = False,
        channel: Channel | Connection | None = None,
    ) -> None:
        """Bind the queue to `exchange`, at the broker."""
        await (await self._open_channel(channel)).queue_bind(
            queue=self.name,
            exchange=exchange.name if isinstance(exchange, Exchange) else exchange,
            routing_key=routing_key,
            arguments=arguments,
        )

    @must_await
    async def queue_unbind(
        self,
        arguments: dict | None = None,
        *,
        nowait: bool = False,
        channel: Channel | Connection | None = None,
    ) -> None:
        """Undo :meth:`queue_bind`."""
        if self.exchange and self.exchange.name:
            for routing_key in self._binding_keys:
                await self.unbind_from(self.exchange, routing_key, arguments, channel=channel)

    @must_await
    async def unbind_from(
        self,
        exchange: Exchange | str = "",
        routing_key: str = "",
        arguments: dict | None = None,
        *,
        nowait: bool = False,
        channel: Channel | Connection | None = None,
    ) -> None:
        """Remove a binding of the queue from the broker."""
        await (await self._open_channel(channel)).queue_unbind(
            queue=self.name,
            exchange=exchange.name if isinstance(exchange, Exchange) else exchange,
            routing_key=routing_key,
            arguments=arguments,
        )

    @must_await
    async def get(
        self,
        channel: Channel | Connection | None = None,
        no_ack: bool | None = None,
        accept: set[str] | None = None,
    ) -> Any:
        """Get a single message from the queue.

        Returns None if queue is empty.
        """
        return await (await self._open_channel(channel)).get(
            self.name,
            no_ack=no_ack if no_ack is not None else self.no_ack,
            accept=accept,
        )

    @must_await
    async def purge(self, channel: Channel | Connection | None = None, *, nowait: bool = False) -> int:
        """Remove all messages from the queue.

        Returns the number of messages deleted.
        """
        return await (await self._open_channel(channel)).queue_purge(self.name)

    @must_await
    async def delete(
        self,
        channel: Channel | Connection | None = None,
        if_unused: bool = False,
        if_empty: bool = False,
        *,
        nowait: bool = False,
    ) -> int:
        """Delete the queue.

        Returns the number of messages deleted.
        """
        return await (await self._open_channel(channel)).queue_delete(
            self.name,
            if_unused=if_unused,
            if_empty=if_empty,
        )


class binding(_Entity):
    """One of the bindings of a queue that has several.

    Arguments:
        exchange: Exchange to bind to.
        routing_key: Routing key used as binding key.
        arguments: Arguments for bind operation.
        unbind_arguments: Arguments for unbind operation.
    """

    attrs = (
        ("exchange", None),
        ("routing_key", None),
        ("arguments", None),
        ("unbind_arguments", None),
    )

    def __init__(
        self,
        exchange: Exchange | None = None,
        routing_key: str = "",
        arguments: dict | None = None,
        unbind_arguments: dict | None = None,
    ):
        self.exchange = exchange
        self.routing_key = routing_key
        self.arguments = arguments
        self.unbind_arguments = unbind_arguments

    @classmethod
    def from_dict(cls, exchange: Exchange | dict[str, Any] | None = None, **options: Any) -> binding:
        """Create a binding from what :meth:`as_dict` returns."""
        return cls(Exchange(**exchange) if isinstance(exchange, dict) else exchange, **options)

    @must_await
    async def declare(self, channel: Channel | Connection, *, nowait: bool = False) -> None:
        """Declare destination exchange."""
        if self.exchange and self.exchange.name:
            await self.exchange.declare(channel)

    @must_await
    async def bind(self, entity: Queue, channel: Channel | Connection | None = None, *, nowait: bool = False) -> None:
        """Bind `entity`, a queue, to the exchange."""
        if self.exchange and self.exchange.name:
            await entity.bind_to(self.exchange, self.routing_key, self.arguments, channel=channel)

    @must_await
    async def unbind(self, entity: Queue, channel: Channel | Connection | None = None, *, nowait: bool = False) -> None:
        """Unbind `entity`, a queue, from the exchange."""
        if self.exchange and self.exchange.name:
            await entity.unbind_from(self.exchange, self.routing_key, self.unbind_arguments, channel=channel)

    def __repr__(self) -> str:
        return f"<binding: {self}>"

    def __str__(self) -> str:
        return f"{self.exchange.name if self.exchange else ''}->{self.routing_key}"
