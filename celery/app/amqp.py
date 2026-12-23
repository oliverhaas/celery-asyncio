# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Sending/Receiving Messages (Kombu integration)."""

import numbers
import time
from collections import namedtuple
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import partial
from weakref import WeakKeyDictionary, WeakValueDictionary

from kombu import Connection, Consumer, Exchange, Producer, Queue
from kombu.common import Broadcast
from kombu.transport.native_delayed_delivery import (
    MAX_LEVEL,
    MAX_ROUTING_KEY_BYTES,
    DelayedQueue,
    calculate_routing_key,
    delayed_exchanges,
    forget_delayed_queues,
    level_name,
    split_routing_key,
)
from kombu.utils.eventloop import current_loop, default_loop_runner, drop_closed_loops
from kombu.utils.functional import maybe_list
from kombu.utils.objects import cached_property

from celery import signals
from celery.utils.log import get_logger
from celery.utils.nodenames import anon_nodename
from celery.utils.quorum_queues import detect_quorum_queues
from celery.utils.saferepr import saferepr
from celery.utils.text import indent as textindent
from celery.utils.time import add_seconds_to_datetime, maybe_make_aware

from . import routes as _routes

__all__ = ("AMQP", "Queues", "task_message")

logger = get_logger(__name__)

#: Set by the worker while it handles a task outside the task body, where it publishes the
#: task's links, the next chain step and a chord body: a publish retried forever there holds the
#: worker, not a caller.
_callback_publish_retry: ContextVar[bool] = ContextVar("callback_publish_retry", default=False)

#: The retries such a publish gets when its retry policy sets no limit.
_CALLBACK_PUBLISH_MAX_RETRIES = 3

#: Seconds until a broker that refused to hold delayed tasks is asked again, which it also is after a reconnect.
_DELAYS_REFUSED_FOR = 1800.0


def _eta_timestamp(eta):
    """The Unix timestamp for an `eta` header.

    The Redis transport delays delivery by this, and cannot read the ISO
    string in the header without importing celery.
    """
    if isinstance(eta, str):
        if eta.endswith("Z"):
            eta = eta[:-1] + "+00:00"
        eta = datetime.fromisoformat(eta)
    if isinstance(eta, numbers.Real):
        return float(eta)
    if eta.tzinfo is None:
        eta = eta.replace(tzinfo=UTC)
    return eta.timestamp()


def _warn_unbounded_once(name, max_retries, errback):
    """Return a publish errback that warns, on the first refused try, that a limit replaced none."""
    warned = False

    def warn(exc, interval):
        nonlocal warned
        if not warned:
            warned = True
            logger.warning("Unbounded max_retries for worker callback %r; using %s retries instead.", name, max_retries)
        if errback is not None:
            errback(exc, interval)

    return warn


def _is_bound_to(entity, exchange):
    """Whether `entity` is a queue with an exchange of this name."""
    return getattr(getattr(entity, "exchange", None), "name", None) == exchange


#: earliest date supported by time.mktime.
INT_MIN = -2147483648

#: Human readable queue declaration.
QUEUE_FORMAT = """
.> {0.name:<16} exchange={0.exchange.name}({0.exchange.type}) \
key={0.routing_key}
"""

task_message = namedtuple("task_message", ("headers", "properties", "body", "sent_event"))


def utf8dict(d, encoding="utf-8"):
    return {k.decode(encoding) if isinstance(k, bytes) else k: v for k, v in d.items()}


class Queues(dict):
    """Queue name⇒ declaration mapping.

    Arguments:
        queues (Iterable): Initial list/tuple or dict of queues.
        create_missing (bool): By default any unknown queues will be
            added automatically, but if this flag is disabled the occurrence
            of unknown queues in `wanted` will raise :exc:`KeyError`.
        create_missing_queue_type (str): Type of queue to create for missing queues.
            Must be either 'classic' (default) or 'quorum'. If set to 'quorum',
            the broker will declare new queues using the quorum type.
        create_missing_queue_exchange_type (str): Type of exchange to use
            when creating missing queues. If not set, the default exchange type
            will be used. If set, the exchange type will be set to this value
            when creating missing queues.
        max_priority (int): Default x-max-priority for queues with none set.
    """

    #: If set, this is a subset of queues to consume from.
    #: The rest of the queues are then used for routing only.
    _consume_from = None

    def __init__(
        self,
        queues=None,
        default_exchange=None,
        create_missing=True,
        create_missing_queue_type=None,
        create_missing_queue_exchange_type=None,
        autoexchange=None,
        max_priority=None,
        default_routing_key=None,
    ):
        super().__init__()
        self.aliases = WeakValueDictionary()
        self.default_exchange = default_exchange
        self.default_routing_key = default_routing_key
        self.create_missing = create_missing
        self.create_missing_queue_type = create_missing_queue_type
        self.create_missing_queue_exchange_type = create_missing_queue_exchange_type
        self.autoexchange = Exchange if autoexchange is None else autoexchange
        self.max_priority = max_priority
        if queues is not None and not isinstance(queues, Mapping):
            queues = {q.name: q for q in queues}
        queues = queues or {}
        for name, q in queues.items():
            self.add(q) if isinstance(q, Queue) else self.add_compat(name, **q)
        # What to consume from when no -Q was given. A snapshot, not `self`:
        # `__missing__` adds every queue a task is merely *routed* to, and
        # returning `self` meant the worker picked those up as things to
        # consume the next time it read the routing table (upstream 066e96e01).
        self._default_consume_from = {**self}

    def __getitem__(self, name):
        try:
            return self.aliases[name]
        except KeyError:
            return super().__getitem__(name)

    def __setitem__(self, name, queue):
        if self.default_exchange and not queue.exchange:
            queue.exchange = self.default_exchange
        if self.default_routing_key and queue._routing_key_omitted and queue.routing_key == queue.name:
            queue.routing_key = self.default_routing_key
            queue._routing_key_omitted = False
        if self.max_priority is not None:
            if queue.queue_arguments is None:
                queue.queue_arguments = {}
            self._set_max_priority(queue.queue_arguments)
        super().__setitem__(name, queue)
        if queue.alias:
            self.aliases[queue.alias] = queue

    def __missing__(self, name):
        if self.create_missing:
            return self.add(self.new_missing(name))
        raise KeyError(name)

    def add(self, queue, **kwargs):
        """Add new queue.

        The first argument can either be a :class:`kombu.Queue` instance,
        or the name of a queue.  If the former the rest of the keyword
        arguments are ignored, and options are simply taken from the queue
        instance.

        Arguments:
            queue (kombu.Queue, str): Queue to add.
            exchange (kombu.Exchange, str):
                if queue is str, specifies exchange name.
            routing_key (str): if queue is str, specifies binding key.
            exchange_type (str): if queue is str, specifies type of exchange.
            **options (Any): Additional declaration options used when
                queue is a str.
        """
        if not isinstance(queue, Queue):
            return self.add_compat(queue, **kwargs)
        return self._add(queue)

    def add_compat(self, name, **options):
        # docs used to use binding_key as routing key
        options.setdefault("routing_key", options.pop("binding_key", None))
        if options["routing_key"] is None:
            options["routing_key"] = name
        return self._add(Queue.from_dict(name, **options))

    def _add(self, queue):
        if queue.exchange is None or queue.exchange.name == "":
            queue.exchange = self.default_exchange
        self[queue.name] = queue
        return queue

    def _set_max_priority(self, args):
        if "x-max-priority" not in args and self.max_priority is not None:
            return args.update({"x-max-priority": self.max_priority})

    def format(self, indent=0, indent_first=True):
        """Format routing table into string for log dumps."""
        active = self.consume_from
        if not active:
            return ""
        info = [QUEUE_FORMAT.strip().format(q) for _, q in sorted(active.items())]
        if indent_first:
            return textindent("\n".join(info), indent)
        return info[0] + "\n" + textindent("\n".join(info[1:]), indent)

    def select_add(self, queue, **kwargs):
        """Add new task queue that'll be consumed from.

        The queue will be active even when a subset has been selected
        using the :option:`celery worker -Q` option.
        """
        q = self.add(queue, **kwargs)
        if self._consume_from is not None:
            self._consume_from[q.name] = q
        else:
            self._default_consume_from[q.name] = q
        return q

    def select(self, include):
        """Select a subset of currently defined queues to consume from.

        Arguments:
            include (Sequence[str], str): Names of queues to consume from.
        """
        if include:
            self._consume_from = {}
            for name in maybe_list(include):
                q = self[name]
                # Key by the real name, not by whatever `include` said. An
                # alias key does not match the `q.name` key `select_add` uses,
                # so after a reconnect the same queue landed in here twice and
                # got consumed twice (upstream 2e150f833).
                self._consume_from[q.name] = q

    def deselect(self, exclude):
        """Deselect queues so that they won't be consumed from.

        Arguments:
            exclude (Sequence[str], str): Names or aliases of queues to
                avoid consuming from.
        """
        if exclude:
            exclude = maybe_list(exclude)
            if self._consume_from is None:
                # Narrow the defaults in place. Calling select() here instead
                # froze the whole routing table into an explicit selection,
                # routing-only queues included (upstream ece686299).
                consume_from = self._default_consume_from
            else:
                consume_from = self._consume_from
            for name in exclude:
                # By the real name, which consume_from is keyed by. Not
                # self[name]: __missing__ would create an unknown queue.
                queue = self.aliases.get(name)
                consume_from.pop(queue.name if queue is not None else name, None)

    def new_missing(self, name):
        queue_arguments = None
        if self.create_missing_queue_type and self.create_missing_queue_type != "classic":
            if self.create_missing_queue_type not in ("classic", "quorum"):
                raise ValueError(
                    f"Invalid queue type '{self.create_missing_queue_type}'. Valid types are 'classic' and 'quorum'."
                )
            queue_arguments = {"x-queue-type": self.create_missing_queue_type}

        if self.create_missing_queue_exchange_type:
            exchange = Exchange(name, self.create_missing_queue_exchange_type)
        else:
            exchange = self.autoexchange(name)

        return Queue(name, exchange, name, queue_arguments=queue_arguments)

    @property
    def consume_from(self):
        if self._consume_from is not None:
            return self._consume_from
        return self._default_consume_from


class AMQP:
    """App AMQP API: app.amqp."""

    Connection = Connection
    Consumer = Consumer
    Producer = Producer

    #: compat alias to Connection
    BrokerConnection = Connection

    queues_cls = Queues

    #: Cached and prepared routing table.
    _rtable = None

    # Exchange class/function used when defining automatic queues.
    # For example, you can use ``autoexchange = lambda n: None`` to use the
    # AMQP default exchange: a shortcut to bypass routing
    # and instead send directly to the queue named in the routing key.
    autoexchange = None

    #: Max size of positional argument representation used for
    #: logging purposes.
    argsrepr_maxsize = 1024

    #: Max size of keyword argument representation used for logging purposes.
    kwargsrepr_maxsize = 1024

    def __init__(self, app):
        self.app = app
        self.task_protocols = {
            1: self.as_task_v1,
            2: self.as_task_v2,
        }
        self.app._conf.bind_to(self._handle_conf_update)
        self._event_dispatchers = WeakKeyDictionary()
        # Until when the workers hold the delayed tasks sent on a connection.
        self._delays_refused = WeakKeyDictionary()
        self._next_refusal_warning = 0.0

    @cached_property
    def create_task_message(self):
        return self.task_protocols[self.app.conf.task_protocol]

    def Queues(
        self,
        queues,
        create_missing=None,
        create_missing_queue_type=None,
        create_missing_queue_exchange_type=None,
        autoexchange=None,
        max_priority=None,
    ):
        # Create new :class:`Queues` instance, using queue defaults
        # from the current configuration.
        conf = self.app.conf
        default_routing_key = conf.task_default_routing_key
        if create_missing is None:
            create_missing = conf.task_create_missing_queues
        if create_missing_queue_type is None:
            create_missing_queue_type = conf.task_create_missing_queue_type
        if create_missing_queue_exchange_type is None:
            create_missing_queue_exchange_type = conf.task_create_missing_queue_exchange_type
        if max_priority is None:
            max_priority = conf.task_queue_max_priority
        if not queues and conf.task_default_queue:
            queue_arguments = None
            if conf.task_default_queue_type == "quorum":
                queue_arguments = {"x-queue-type": "quorum"}
            queues = (
                Queue(
                    conf.task_default_queue,
                    exchange=self.default_exchange,
                    routing_key=default_routing_key,
                    queue_arguments=queue_arguments,
                ),
            )
        autoexchange = self.autoexchange if autoexchange is None else autoexchange
        return self.queues_cls(
            queues,
            default_exchange=self.default_exchange,
            create_missing=create_missing,
            create_missing_queue_type=create_missing_queue_type,
            create_missing_queue_exchange_type=create_missing_queue_exchange_type,
            autoexchange=autoexchange,
            max_priority=max_priority,
            default_routing_key=default_routing_key,
        )

    def Router(self, queues=None):
        """Return the current task router."""
        return _routes.Router(self.routes, queues or self.queues, app=self.app)

    def flush_routes(self):
        self._rtable = _routes.prepare(self.app.conf.task_routes)

    def TaskConsumer(self, channel, queues=None, accept=None, **kw):
        if accept is None:
            accept = self.app.conf.accept_content
        return self.Consumer(channel, accept=accept, queues=queues or list(self.queues.consume_from.values()), **kw)

    def as_task_v2(
        self,
        task_id,
        name,
        args=None,
        kwargs=None,
        countdown=None,
        eta=None,
        group_id=None,
        group_index=None,
        expires=None,
        retries=0,
        chord=None,
        callbacks=None,
        errbacks=None,
        reply_to=None,
        time_limit=None,
        soft_time_limit=None,
        create_sent_event=False,
        root_id=None,
        parent_id=None,
        shadow=None,
        chain=None,
        now=None,
        timezone=None,
        origin=None,
        ignore_result=False,
        argsrepr=None,
        kwargsrepr=None,
        stamped_headers=None,
        replaced_task_nesting=0,
        **options,
    ):

        args = args or ()
        kwargs = kwargs or {}
        if not isinstance(args, (list, tuple)):
            raise TypeError("task args must be a list or tuple")
        if not isinstance(kwargs, Mapping):
            raise TypeError("task keyword arguments must be a mapping")
        if countdown:  # convert countdown to ETA
            self._verify_seconds(countdown, "countdown")
            now = now or self.app.now()
            timezone = timezone or self.app.timezone
            eta = maybe_make_aware(
                add_seconds_to_datetime(now, countdown),
                tz=timezone,
            )
        if isinstance(expires, numbers.Real):
            self._verify_seconds(expires, "expires")
            now = now or self.app.now()
            timezone = timezone or self.app.timezone
            expires = maybe_make_aware(
                add_seconds_to_datetime(now, expires),
                tz=timezone,
            )
        if not isinstance(eta, str):
            eta = eta and eta.isoformat()
        # If we retry a task `expires` will already be ISO8601-formatted.
        if not isinstance(expires, str):
            expires = expires and expires.isoformat()

        if argsrepr is None:
            argsrepr = saferepr(args, self.argsrepr_maxsize, self.app.conf.task_repr_maxlevels)
        if kwargsrepr is None:
            kwargsrepr = saferepr(kwargs, self.kwargsrepr_maxsize, self.app.conf.task_repr_maxlevels)

        if not root_id:  # empty root_id defaults to task_id
            root_id = task_id

        stamps = {header: options[header] for header in stamped_headers or []}
        headers = {
            "lang": "py",
            "task": name,
            "id": task_id,
            "shadow": shadow,
            "eta": eta,
            "expires": expires,
            "group": group_id,
            "group_index": group_index,
            "retries": retries,
            "timelimit": [time_limit, soft_time_limit],
            "root_id": root_id,
            "parent_id": parent_id,
            "argsrepr": argsrepr,
            "kwargsrepr": kwargsrepr,
            "origin": origin or anon_nodename(),
            "ignore_result": ignore_result,
            "replaced_task_nesting": replaced_task_nesting,
            "stamped_headers": stamped_headers,
            "stamps": stamps,
        }

        return task_message(
            headers=headers,
            properties={
                "correlation_id": task_id,
                "reply_to": reply_to or "",
            },
            body=(
                args,
                kwargs,
                {
                    "callbacks": callbacks,
                    "errbacks": errbacks,
                    "chain": chain,
                    "chord": chord,
                },
            ),
            sent_event={
                "uuid": task_id,
                "root_id": root_id,
                "parent_id": parent_id,
                "name": name,
                "args": argsrepr,
                "kwargs": kwargsrepr,
                "retries": retries,
                "eta": eta,
                "expires": expires,
            }
            if create_sent_event
            else None,
        )

    def as_task_v1(
        self,
        task_id,
        name,
        args=None,
        kwargs=None,
        countdown=None,
        eta=None,
        group_id=None,
        group_index=None,
        expires=None,
        retries=0,
        chord=None,
        callbacks=None,
        errbacks=None,
        reply_to=None,
        time_limit=None,
        soft_time_limit=None,
        create_sent_event=False,
        root_id=None,
        parent_id=None,
        shadow=None,
        now=None,
        timezone=None,
        **compat_kwargs,
    ):
        args = args or ()
        kwargs = kwargs or {}
        utc = self.utc
        if not isinstance(args, (list, tuple)):
            raise TypeError("task args must be a list or tuple")
        if not isinstance(kwargs, Mapping):
            raise TypeError("task keyword arguments must be a mapping")
        if countdown:  # convert countdown to ETA
            self._verify_seconds(countdown, "countdown")
            now = now or self.app.now()
            eta = add_seconds_to_datetime(now, countdown)
        if isinstance(expires, numbers.Real):
            self._verify_seconds(expires, "expires")
            now = now or self.app.now()
            expires = add_seconds_to_datetime(now, expires)
        # A retried task passes eta and expires already ISO 8601-formatted.
        if not isinstance(eta, str):
            eta = eta and eta.isoformat()
        if not isinstance(expires, str):
            expires = expires and expires.isoformat()

        return task_message(
            headers={},
            properties={
                "correlation_id": task_id,
                "reply_to": reply_to or "",
            },
            body={
                "task": name,
                "id": task_id,
                "args": args,
                "kwargs": kwargs,
                "group": group_id,
                "group_index": group_index,
                "retries": retries,
                "eta": eta,
                "expires": expires,
                "utc": utc,
                "callbacks": callbacks,
                "errbacks": errbacks,
                "timelimit": (time_limit, soft_time_limit),
                "taskset": group_id,
                "chord": chord,
            },
            sent_event={
                "uuid": task_id,
                "name": name,
                "args": saferepr(args),
                "kwargs": saferepr(kwargs),
                "retries": retries,
                "eta": eta,
                "expires": expires,
            }
            if create_sent_event
            else None,
        )

    def _verify_seconds(self, s, what):
        if s < INT_MIN:
            raise ValueError(f"{what} is out of range: {s!r}")
        return s

    def _create_publish_preparer(self):
        """Build the function behind :attr:`prepare_publish`."""
        amqp = self
        default_retry = self.app.conf.task_publish_retry
        default_policy = self.app.conf.task_publish_retry_policy
        default_delivery_mode = self.app.conf.task_default_delivery_mode
        queues = self.queues
        send_before_publish = signals.before_task_publish.send
        before_receivers = signals.before_task_publish.receivers
        send_after_publish = signals.after_task_publish.send
        after_receivers = signals.after_task_publish.receivers

        default_exchange = self.default_exchange

        default_rkey = self.app.conf.task_default_routing_key
        default_serializer = self.app.conf.task_serializer
        default_compressor = self.app.conf.task_compression

        def prepare_publish(
            name,
            message,
            exchange=None,
            routing_key=None,
            queue=None,
            event_dispatcher=None,
            retry=None,
            retry_policy=None,
            serializer=None,
            delivery_mode=None,
            compression=None,
            declare=None,
            headers=None,
            exchange_type=None,
            **kwargs,
        ):
            """Return how to publish one task message, after sending `before_task_publish`.

            Anything left in `kwargs` becomes a message property, so every
            option that steers the publish rather than describing the message
            is named above: unnamed, `retry` and `retry_policy` went out on the
            wire as properties of the message.
            """
            retry = default_retry if retry is None else retry
            # A copy either way: a before_task_publish receiver may change the
            # policy of this publish, and must not change the configured one.
            _rp = dict(default_policy, **retry_policy) if retry_policy else dict(default_policy)
            if retry and _rp.get("max_retries") is None and _callback_publish_retry.get():
                default_max_retries = default_policy.get("max_retries")
                _rp["max_retries"] = (
                    _CALLBACK_PUBLISH_MAX_RETRIES if default_max_retries is None else default_max_retries
                )
                _rp["errback"] = _warn_unbounded_once(name, _rp["max_retries"], _rp.get("errback"))
            headers2, properties, body, sent_event = message
            if headers:
                headers2.update(headers)
            if kwargs:
                properties.update(kwargs)
            if headers2.get("eta") is not None:
                properties["eta"] = _eta_timestamp(headers2["eta"])

            qname = queue
            if queue is None and exchange is None:
                queue = amqp.default_queue
            if queue is not None:
                if isinstance(queue, str):
                    qname, queue = queue, queues[queue]
                else:
                    qname = queue.name

            if delivery_mode is None:
                try:
                    delivery_mode = queue.exchange.delivery_mode
                except AttributeError:
                    pass
                delivery_mode = delivery_mode or default_delivery_mode

            if exchange_type is None:
                try:
                    exchange_type = queue.exchange.type
                except AttributeError:
                    exchange_type = "direct"

            # convert to anon-exchange, when exchange not set and direct ex.
            if (not exchange or not routing_key) and exchange_type == "direct":
                exchange, routing_key = "", qname
            elif exchange is None and queue is not None and queue.exchange is None:
                exchange, routing_key = "", qname
            elif exchange is None:
                # not topic exchange, and exchange not undefined
                exchange = queue.exchange.name or default_exchange
                routing_key = routing_key or queue.routing_key or default_rkey

            if declare is None and queue is not None and not isinstance(queue, Broadcast):
                # Declare the target queue, or the broker drops a task sent
                # before the worker has ever run. Once per channel is enough,
                # and every declare after the first cost broker round trips.
                declare = [queue]

            if before_receivers:
                send_before_publish(
                    sender=name,
                    body=body,
                    exchange=exchange,
                    routing_key=routing_key,
                    declare=declare,
                    headers=headers2,
                    properties=properties,
                    retry_policy=_rp,
                )

            async def publish(producer):
                # Declared by the publish, so the retry policy covers them too.
                declarations = [entity for entity in declare or () if hasattr(entity, "declare")]
                # RabbitMQ knows its exchanges, and refuses a declaration that differs from the one it has.
                if exchange and getattr(producer.connection, "driver_type", None) != "amqp":
                    exname = exchange.name if isinstance(exchange, Exchange) else exchange
                    if not any(_is_bound_to(entity, exname) for entity in declarations):
                        # Without a server that does, the transport has to be told the type. The queue of
                        # a retry is not known here, that of a Broadcast is not the one to declare.
                        declarations += [q.exchange for q in (queue, *queues.values()) if _is_bound_to(q, exname)][:1]

                send = partial(
                    producer.publish,
                    body,
                    serializer=serializer or default_serializer,
                    compression=compression or default_compressor,
                    retry=retry,
                    retry_policy=_rp,
                    delivery_mode=delivery_mode,
                    headers=headers2,
                    **properties,
                )
                # The signals and the event name the exchange that the task is for.
                delayed = amqp._delay_natively(producer, exchange, routing_key, properties.get("eta"))
                refusal = None
                if delayed:
                    refusal = await amqp._publish_delayed(producer, send, declarations, *delayed)
                if refusal or not delayed:
                    await send(exchange=exchange, routing_key=routing_key, declare=declarations)
                if refusal:
                    # Only now: with a queue of its own that is refused, the task has failed again.
                    amqp._leave_delays_to_workers(producer, refusal)
                if sent_event:
                    evd = event_dispatcher or amqp._event_dispatcher
                    exname = exchange
                    if isinstance(exname, Exchange):
                        exname = exname.name
                    sent_event.update(
                        {
                            "queue": qname,
                            "exchange": exname,
                            "routing_key": routing_key,
                        }
                    )
                    evd.publish("task-sent", sent_event, producer, retry=retry, retry_policy=_rp)

            def published():
                if after_receivers:
                    send_after_publish(
                        sender=name, body=body, headers=headers2, exchange=exchange, routing_key=routing_key
                    )

            return publish, published

        return prepare_publish

    @cached_property
    def prepare_publish(self):
        """Prepare the publish of a task message in the thread of the caller.

        Takes the arguments of :meth:`asend_task_message` but the producer, and
        returns two functions: ``await publish(producer)``, for the event loop
        that has the connection, and ``published()``, to call after it. Both
        publish signals are sent by the thread that calls the synchronous parts.
        """
        return self._create_publish_preparer()

    async def asend_task_message(self, producer, name, message, **options):
        """Publish one task message."""
        publish, published = self.prepare_publish(name, message, **options)
        await publish(producer)
        published()

    def _delay_natively(self, producer, exchange, routing_key, eta):
        """Return the key and the queues for a task that RabbitMQ can hold until the last second before `eta`.

        None if the worker has to: as in Celery 5.x without a quorum queue, and
        for a direct exchange. Also after RabbitMQ has refused to.
        """
        delay = int(eta - time.time()) if eta is not None else 0
        name = getattr(exchange, "name", exchange)
        if delay < 1 or not name or not routing_key:
            return None
        connection = producer.connection
        if not detect_quorum_queues(self.app, getattr(connection, "driver_type", None))[0]:
            return None
        session = connection._session
        if session is not None and time.monotonic() < self._delays_refused.get(session, 0.0):
            return None
        queues = [
            queue
            for queue in list(self.queues.values())
            if not isinstance(queue, Broadcast) and name in delayed_exchanges(queue, routing_key)
        ]
        key = calculate_routing_key(delay, routing_key, name)
        return (key, queues) if queues and len(key.encode()) <= MAX_ROUTING_KEY_BYTES else None

    async def _publish_delayed(self, producer, publish, declarations, key, queues):
        """Have RabbitMQ hold a task, or return the error with which it refused to."""
        queue_type = self.app.conf.broker_native_delayed_delivery_queue_type
        declare = [*declarations, *(entity for queue in queues for entity in (queue, DelayedQueue(queue, queue_type)))]
        # Mandatory, as RabbitMQ drops a task without a word where one of its queues is missing.
        publish = partial(publish, exchange=level_name(MAX_LEVEL), routing_key=key, declare=declare, mandatory=True)
        refused_errors = producer.connection.refused_errors
        try:
            await publish()
        except refused_errors as exc:
            if not forget_delayed_queues(producer.channel):
                return exc
        else:
            return None
        # They were there before, so somebody may have deleted them.
        try:
            await publish()
        except refused_errors as exc:
            return exc
        return None

    def _leave_delays_to_workers(self, producer, refusal):
        """Send no delayed tasks through RabbitMQ for a while, which has refused one."""
        session = producer.connection._session
        if session is not None:
            self._delays_refused[session] = time.monotonic() + _DELAYS_REFUSED_FOR
        self.warn_delays_refused(refusal)

    def warn_delays_refused(self, refusal):
        """Log that RabbitMQ holds no delayed tasks, once for all connections and queues that find out."""
        now = time.monotonic()
        if now >= self._next_refusal_warning:
            self._next_refusal_warning = now + _DELAYS_REFUSED_FOR
            logger.warning(
                "RabbitMQ refuses to hold delayed tasks, so the workers hold them until they are due. "
                "It needs the permission and the room for the queues %s to %s: %s",
                level_name(0),
                level_name(MAX_LEVEL),
                refusal,
            )

    def sent_to(self, exchange, routing_key):
        """Return the exchange and the key that a task was sent to which RabbitMQ held."""
        name, key = split_routing_key(routing_key)
        if name is None:
            # From a client of Celery 5.x, whose key does not say it.
            names = (name for queue in list(self.queues.values()) for name in delayed_exchanges(queue, key))
            name = next(names, None)
        return (exchange, routing_key) if name is None else (name, key)

    @cached_property
    def default_queue(self):
        return self.queues[self.app.conf.task_default_queue]

    @cached_property
    def queues(self):
        """Queue name⇒ declaration mapping."""
        return self.Queues(self.app.conf.task_queues)

    @queues.setter  # type: ignore[no-redef]
    def queues(self, queues):
        return self.Queues(queues)

    @property
    def routes(self):
        if self._rtable is None:
            self.flush_routes()
        return self._rtable

    @cached_property
    def router(self):
        return self.Router()

    @router.setter  # type: ignore[no-redef]
    def router(self, value):
        return value

    @cached_property
    def default_exchange(self):
        return Exchange(self.app.conf.task_default_exchange, self.app.conf.task_default_exchange_type)

    @cached_property
    def utc(self):
        return self.app.conf.enable_utc

    @property
    def _event_dispatcher(self):
        """The `task-sent` dispatcher for the loop this runs on.

        A dispatcher publishes on the loop it was built on and drops what it is
        handed once that loop is gone, so one cached dispatcher meant every
        `task-sent` event after the first loop closed went nowhere.
        """
        loop = current_loop() or default_loop_runner().loop
        dispatcher = self._event_dispatchers.get(loop)
        if dispatcher is None:
            drop_closed_loops(self._event_dispatchers)
            # publish() is called with the task's own producer, so this needs
            # no connection of its own and never has to be enabled.
            dispatcher = self._event_dispatchers[loop] = self.app.events.Dispatcher(enabled=False)
            dispatcher._event_loop = loop
        return dispatcher

    def _handle_conf_update(self, *args, **kwargs):
        for key in self.app.conf._to_keys("task_routes"):
            if key in kwargs or (args and key in args[0]):
                self.flush_routes()
                self.router = self.Router()
                return
