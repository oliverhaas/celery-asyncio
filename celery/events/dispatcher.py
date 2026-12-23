# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Event dispatcher sends events."""

import asyncio
import os
import threading
import time
from collections import defaultdict, deque
from functools import partial

from kombu import Producer
from kombu.utils.eventloop import default_loop_runner

from celery.app import app_or_default
from celery.utils.log import get_logger
from celery.utils.nodenames import anon_nodename
from celery.utils.time import utcoffset

from .event import Event, get_driver_type, get_exchange, group_from, worker_exchange

__all__ = ("EventDispatcher",)

logger = get_logger(__name__)


class EventDispatcher:
    """Dispatches event messages.

    Arguments:
        connection (kombu.Connection): Connection to the broker.

        hostname (str): Hostname to identify ourselves as,
            by default uses the hostname returned by
            :func:`~celery.utils.anon_nodename`.

        groups (Sequence[str]): List of groups to send events for.
            :meth:`send` will ignore send requests to groups not in this list.
            If this is :const:`None`, all events will be sent.
            Example groups include ``"task"`` and ``"worker"``.

        enabled (bool): Set to :const:`False` to not actually publish any
            events, making :meth:`send` a no-op.

        channel (kombu.Channel): Can be used instead of `connection` to specify
            an exact channel to use when sending events.

        buffer_while_offline (bool): If enabled events will be buffered
            while the connection is down. :meth:`flush` must be called
            as soon as the connection is re-established.

    Note:
        You need to :meth:`close` this after use.
    """

    DISABLED_TRANSPORTS = {"sql"}

    app = None

    # set of callbacks to be called when :meth:`enabled`.
    on_enabled = None

    # set of callbacks to be called when :meth:`disabled`.
    on_disabled = None

    def __init__(
        self,
        connection=None,
        hostname=None,
        enabled=True,
        channel=None,
        buffer_while_offline=True,
        app=None,
        serializer=None,
        groups=None,
        delivery_mode=1,
        buffer_group=None,
        buffer_limit=24,
        on_send_buffered=None,
    ):
        self.app = app_or_default(app or self.app)
        self.connection = connection
        self.channel = channel
        self.hostname = hostname or anon_nodename()
        self.buffer_while_offline = buffer_while_offline
        self.buffer_group = buffer_group or frozenset()
        self.buffer_limit = buffer_limit
        self.on_send_buffered = on_send_buffered
        self._group_buffer = defaultdict(list)
        self.mutex = threading.Lock()
        self._closed = False
        self.producer = None
        # Bound the outbound buffer to prevent OOM when the broker is down.
        # At ~1KB per event, 10000 events ≈ 10MB worst case.
        self._outbound_buffer = deque(maxlen=10000)
        self._pending_publishes = set()
        self.serializer = serializer or self.app.conf.event_serializer
        self.on_enabled = set()
        self.on_disabled = set()
        self.groups = set(groups or [])
        self.tzoffset = [-time.timezone, -time.altzone]
        self.clock = self.app.clock
        self.delivery_mode = delivery_mode
        if not connection and channel:
            self.connection = channel.connection.client
        self.enabled = enabled
        conninfo = self.connection or self.app.connection_for_write()
        self.exchange = get_exchange(conninfo, name=self.app.conf.event_exchange)
        if get_driver_type(conninfo) in self.DISABLED_TRANSPORTS:
            self.enabled = False
        if self.enabled:
            self.enable()
        self.headers = {"hostname": self.hostname}
        self.pid = os.getpid()
        # Capture the event loop if we're created from an async context
        # (e.g. the Events bootstep). This allows _publish to schedule
        # coroutines from threads via call_soon_threadsafe.
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._event_loop = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def enable(self):
        # The channel goes in the channel argument; passed first it sat where
        # the connection belongs, and the producer asked it for a channel of its own.
        with self.mutex:
            self.producer = Producer(
                self.connection,
                channel=self.channel,
                exchange=self.exchange,
                serializer=self.serializer,
                auto_declare=False,
            )
            self._closed = False
            self.enabled = True
        for callback in self.on_enabled:
            callback()

    def disable(self):
        if self.enabled:
            self.enabled = False
            self.close()
            for callback in self.on_disabled:
                callback()

    def publish(self, type, fields, producer, blind=False, Event=Event, **kwargs):
        """Publish event using custom :class:`~kombu.Producer`.

        The producer passed in stays usable after the dispatcher is closed.

        Arguments:
            type (str): Event type name, with group separated by dash (`-`).
                fields: Dictionary of event fields, must be json serializable.
            producer (kombu.Producer): Producer instance to use:
                only the ``publish`` method will be called.
            retry (bool): Retry in the event of connection failure.
            retry_policy (Mapping): Map of custom retry policy options.
                See :meth:`~kombu.Connection.ensure`.
            blind (bool): Don't set logical clock value (also don't forward
                the internal logical clock).
            Event (Callable): Event type used to create event.
                Defaults to :func:`Event`.
            utcoffset (Callable): Function returning the current
                utc offset in hours.
        """
        clock = None if blind else self.clock.forward()
        event = Event(type, hostname=self.hostname, utcoffset=utcoffset(), pid=self.pid, clock=clock, **fields)
        with self.mutex:
            return self._publish(event, producer, routing_key=type.replace("-", "."), **kwargs)

    def _publish(self, event, producer, routing_key, retry=False, retry_policy=None, utcoffset=utcoffset):
        if producer is None:
            # After a reconnect the old dispatcher is closed, but stale timers
            # such as Heart keep calling this. Without the guard every one of
            # them raised AttributeError and got buffered (upstream acce2acc7).
            return None
        exchange = self.exchange
        publish = partial(
            producer.publish,
            event,
            routing_key=routing_key,
            retry=retry,
            retry_policy=retry_policy,
            serializer=self.serializer,
            headers=self.headers,
            delivery_mode=self.delivery_mode,
        )
        try:
            if exchange.type == "fanout" and routing_key.startswith("worker."):
                coro = self._publish_worker_event(publish)
            else:
                coro = publish(exchange=exchange.name, declare=[exchange])
        except Exception as exc:
            self._publish_failed(event, routing_key, exc)
            return None

        if not asyncio.iscoroutine(coro):
            return None

        # `producer.publish()` is a coroutine, so nothing can have failed yet;
        # a broker that is down surfaces on the task, hence the done callback.
        loop = self._event_loop
        if loop is None:
            # Built outside a running loop, by a client sending task-sent events,
            # say; the connection then belongs to the shared background loop.
            loop = default_loop_runner().loop
        elif loop.is_closed():
            coro.close()
            self._publish_failed(event, routing_key, RuntimeError("the loop this dispatcher publishes on is closed"))
            return None

        done = partial(self._on_publish_done, event, routing_key)
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            scheduled = loop.create_task(coro)
        else:
            # On a LoopWorker loop, or on a thread with no loop at all.
            scheduled = asyncio.run_coroutine_threadsafe(coro, loop)
        self._pending_publishes.add(scheduled)
        scheduled.add_done_callback(self._pending_publishes.discard)
        scheduled.add_done_callback(done)
        # Handed back for a caller that has to know the event is out, such as
        # `Task.send_event`. Fire and forget stays the default.
        return scheduled

    async def _publish_worker_event(self, publish):
        """Publish to the exchange that gossip reads and to the one for all events."""
        # In this order a failure between the two, which has the event sent
        # again, repeats it for gossip and not for the monitors.
        for exchange in (worker_exchange(self.exchange), self.exchange):
            await publish(exchange=exchange.name, declare=[exchange])

    def _on_publish_done(self, event, routing_key, outcome):
        """Buffer the event if the publish it was scheduled for failed."""
        if outcome.cancelled():
            return
        exc = outcome.exception()
        if exc is None:
            return
        if self.connection and isinstance(exc, self.connection.nacked_errors):
            # A monitor or another worker is stopping, which deletes its queue. The rest have the event.
            logger.debug("Event %s missed a queue: %r", routing_key, exc)
            return
        self._publish_failed(event, routing_key, exc)

    def _publish_failed(self, event, routing_key, exc):
        if self.buffer_while_offline:
            # The entry holds no exception: that would pin its traceback and
            # every frame below it on every failed publish (upstream 8b4b29c93).
            self._outbound_buffer.append((event, routing_key))
            logger.warning("Event %s buffered, publishing it failed: %r", routing_key, exc)
        else:
            logger.warning("Event %s dropped, publishing it failed: %r", routing_key, exc)

    def send(self, type, blind=False, utcoffset=utcoffset, retry=False, retry_policy=None, Event=Event, **fields):
        """Send event.

        Arguments:
            type (str): Event type name, with group separated by dash (`-`).
            retry (bool): Retry in the event of connection failure.
            retry_policy (Mapping): Map of custom retry policy options.
                See :meth:`~kombu.Connection.ensure`.
            blind (bool): Don't set logical clock value (also don't forward
                the internal logical clock).
            Event (Callable): Event type used to create event,
                defaults to :func:`Event`.
            utcoffset (Callable): unction returning the current utc offset
                in hours.
            **fields (Any): Event fields -- must be json serializable.
        """
        if self.enabled:
            groups, group = self.groups, group_from(type)
            if groups and group not in groups:
                return None
            if group in self.buffer_group:
                clock = self.clock.forward()
                event = Event(type, hostname=self.hostname, utcoffset=utcoffset(), pid=self.pid, clock=clock, **fields)
                buf = self._group_buffer[group]
                buf.append(event)
                if len(buf) >= self.buffer_limit:
                    # Retrying the failed events is up to the regular flush.
                    self.flush(errors=False)
                elif self.on_send_buffered:
                    self.on_send_buffered()
            else:
                clock = None if blind else self.clock.forward()
                event = Event(type, hostname=self.hostname, utcoffset=utcoffset(), pid=self.pid, clock=clock, **fields)
                with self.mutex:
                    if self._closed:
                        return None
                    return self._publish(
                        event, self.producer, routing_key=type.replace("-", "."), retry=retry, retry_policy=retry_policy
                    )

    def flush(self, errors=True, groups=True):
        """Flush the outbound buffer.

        A closed dispatcher keeps its buffers, for :meth:`enable` or a
        successor's :meth:`extend_buffer` to pick up.
        """
        if errors:
            with self.mutex:
                if self._closed:
                    return
                buf = list(self._outbound_buffer)
                # Clear before republishing, not after: a failing _publish appends
                # the entry back, and clearing afterwards threw that away again
                # (upstream 10f24ce07).
                self._outbound_buffer.clear()
                # Each reconnect that fails adds a worker.offline, and one says it all.
                offline = [entry for entry in buf if entry[1] == "worker.offline"]
                for entry in buf:
                    if entry[1] != "worker.offline" or entry is offline[-1]:
                        self._publish(entry[0], self.producer, entry[1])
        if groups:
            with self.mutex:
                if self._closed:
                    return
                for group, events in self._group_buffer.items():
                    if not events:
                        continue
                    # Publish a detached copy. `producer.publish()` is a
                    # coroutine here, so the payload is not read until the task
                    # scheduled below actually runs, and handing over the live
                    # list meant the clear on the next line emptied the batch
                    # before anyone serialized it: every group-buffered flush
                    # went out as `[]`. Upstream (97ed017c0) had the milder
                    # version of this, where only the offline re-buffer was
                    # lost.
                    batch = list(events)
                    self._publish(batch, self.producer, "%s.multi" % group)
                    # Only what was published: events appended while the publish
                    # was in flight belong to the next flush (upstream
                    # f85031f61). Appends go to the tail and flushes are
                    # serialized by the mutex, so the leading slice is exact.
                    del events[: len(batch)]

    def extend_buffer(self, other):
        """Copy the outbound buffer of another instance.

        The events it holds by group come along too: a reconnect replaces the
        worker's dispatcher, and the task events buffered for the next pass
        of the loop would otherwise go down with the old one.
        """
        self._outbound_buffer.extend(other._outbound_buffer)
        with other.mutex:
            # A pool thread still in `send()` can append to these lists, or add one.
            for group, events in other._group_buffer.copy().items():
                events.extend(self._group_buffer.pop(group, ()))
                self._group_buffer[group] = events
                other._group_buffer[group] = []

    def pending_publishes(self):
        """Return the publishes this dispatcher scheduled that have not finished."""
        return self._pending_publishes.copy()

    def close(self):
        """Close the event dispatcher, after any publish or flush in progress."""
        with self.mutex:
            self._closed = True
            self.producer = None
