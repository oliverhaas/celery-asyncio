# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Worker Consumer Blueprint - async implementation.

This module contains the components responsible for consuming messages
from the broker, processing the messages and keeping the broker connections
up and running. All lifecycle methods are async.
"""

import asyncio
import errno
import logging
import os
import time
import warnings
from collections import defaultdict

from kombu.exceptions import DecodeError, OperationalError, SerializerNotInstalled
from kombu.transport.native_delayed_delivery import DelayedQueue
from kombu.utils.encoding import safe_repr
from kombu.utils.limits import TokenBucket

from celery import bootsteps, signals
from celery.app.trace import build_tracer
from celery.app.utils import is_async_task
from celery.exceptions import (
    CPendingDeprecationWarning,
    InvalidTaskError,
    NotRegistered,
    RestartFreqExceeded,
    WorkerShutdown,
    WorkerTerminate,
)
from celery.utils.eventloop import current_loop
from celery.utils.functional import noop
from celery.utils.log import get_logger
from celery.utils.nodenames import gethostname
from celery.utils.objects import Bunch
from celery.utils.quorum_queues import detect_quorum_queues
from celery.utils.scheduling import entry_owner
from celery.utils.text import truncate
from celery.utils.time import humanize_seconds, rate
from celery.worker import loops, state
from celery.worker.background import call_blocking, spawn, spawn_threadsafe
from celery.worker.request import Request
from celery.worker.state import (
    active_requests,
    limited_requests,
    maybe_shutdown,
    requests,
    reserved_requests,
    scheduled_requests,
    successful_requests,
    task_limited,
    task_reserved,
)

__all__ = ("Consumer", "Evloop", "dump_body")

#: Seconds the worker waits before it replaces a connection that did not even last
#: this long. A broker that accepts connections and refuses to write, as Redis does
#: during a failover, passes the retries of the connection itself.
RECONNECT_PAUSE = 1.0

CLOSE = bootsteps.CLOSE
TERMINATE = bootsteps.TERMINATE
STOP_CONDITIONS = {CLOSE, TERMINATE}
logger = get_logger(__name__)
debug, info, warn, error, crit = (logger.debug, logger.info, logger.warning, logger.error, logger.critical)

CONNECTION_RETRY = """\
consumer: Connection to broker lost. \
Trying to re-establish the connection...\
"""

CONNECTION_RETRY_STEP = """\
Trying again {when}... ({retries}/{max_retries})\
"""

CONNECTION_ERROR = """\
consumer: Cannot connect to %s: %s.
%s
"""

CONNECTION_FAILOVER = """\
Will retry using next failover.\
"""

UNKNOWN_FORMAT = """\
Received and deleted unknown message.  Wrong destination?!?

The full contents of the message body was: %s
"""

#: Error message for when an unregistered task is received.
UNKNOWN_TASK_ERROR = """\
Received unregistered task of type %s.
The message has been ignored and discarded.

Did you remember to import the module containing this task?
Or maybe you're using relative imports?

Please see
https://docs.celeryq.dev/en/latest/internals/protocol.html
for more information.

The full contents of the message body was:
%s

The full contents of the message headers:
%s

The delivery info for this task is:
%s
"""

#: Error message for when an invalid task message is received.
INVALID_TASK_ERROR = """\
Received invalid task message: %s
The message has been ignored and discarded.

Please ensure your message conforms to the task
message protocol as described here:
https://docs.celeryq.dev/en/latest/internals/protocol.html

The full contents of the message body was:
%s
"""

MESSAGE_DECODE_ERROR = """\
Can't decode message body: %r [type:%r encoding:%r headers:%s]

body: %s
"""

MESSAGE_REPORT = """\
body: {0}
{{content_type:{1} content_encoding:{2}
  delivery_info:{3} headers={4}}}
"""

TERMINATING_TASK_ON_RESTART_AFTER_A_CONNECTION_LOSS = """\
Task %s cannot be acknowledged after a connection loss since late acknowledgement is enabled for it.
Terminating it instead.
"""

LIMITED_TASKS_KEEP_SLOTS = """
%d tasks wait for their rate limit, the most this worker sets aside: %d times its prefetch count. The ones that come
after them keep their prefetch slots, so they can hold up other tasks. Give the rate-limited tasks a queue and a worker
of their own, or set worker_eta_task_limit to the number of tasks that this worker may hold.
"""

CANCEL_TASKS_BY_DEFAULT = """
The connection to the broker is gone, so the running tasks with late acknowledgement cannot be acknowledged.
The broker delivers them again, and they may run twice, because this worker lets them finish. To have them
cancelled instead, set worker_cancel_long_running_tasks_on_connection_loss to True.
"""


def dump_body(m, body):
    """Format message body for debugging purposes."""
    # v2 protocol does not deserialize body
    body = m.body if body is None else body
    return f"{truncate(safe_repr(body), 1024)} ({len(m.body)}b)"


class _RestartState:
    """Track restart frequency."""

    def __init__(self, maxR=100, maxT=100):
        self.maxR = maxR
        self.maxT = maxT
        self.R = 0
        self.T = None

    def step(self, now=None):
        now = now or time.time()
        if self.T is None:
            self.T = now
        self.R += 1
        if self.maxR <= self.R:
            if now - self.T < self.maxT:
                raise RestartFreqExceeded(f"Max restarts ({self.maxR}) exceeded in {self.maxT}s")
            self.R = 0
            self.T = now


def restart_state(maxR=100, maxT=100):
    """Create a restart state tracker."""
    return _RestartState(maxR, maxT)


class Consumer:
    """Consumer blueprint - async implementation."""

    Strategies = dict

    #: Optional callback called the first time the worker
    #: is ready to receive tasks.
    init_callback = None

    #: The current worker pool instance.
    pool = None

    #: A timer used for high-priority internal tasks, such
    #: as sending heartbeats.
    timer = None

    restart_count = -1  # first start is the same as a restart

    #: This flag will be turned off after the first failed
    #: connection attempt.
    first_connection_attempt = True

    #: Counter to track number of conn retry attempts
    #: to broker. Will be reset to 0 once successful
    broker_connection_retry_attempt = 0

    #: How many rate-limited tasks may wait without a prefetch slot, as a multiple of the prefetch
    #: count. A worker that takes them all leaves none to a second worker.
    limited_tasks_multiplier = 4
    _warned_of_limited_tasks = False

    #: Whether a flush of the buffered task events is already scheduled.
    _events_flush_pending = False

    #: Seconds between two retries of the events whose publish failed.
    events_retry_interval = 1.0
    _events_retry_at = 0.0

    class Blueprint(bootsteps.Blueprint):
        """Consumer blueprint."""

        name = "Consumer"
        default_steps = [
            "celery.worker.consumer.connection:Connection",
            "celery.worker.consumer.mingle:Mingle",
            "celery.worker.consumer.events:Events",
            "celery.worker.consumer.gossip:Gossip",
            "celery.worker.consumer.heart:Heart",
            "celery.worker.consumer.control:Control",
            "celery.worker.consumer.tasks:Tasks",
            "celery.worker.consumer.delayed_delivery:DelayedDelivery",
            "celery.worker.consumer.consumer:Evloop",
        ]

        async def shutdown(self, parent):
            await self.send_all(parent, "shutdown")

    def __init__(
        self,
        on_task_request,
        init_callback=noop,
        hostname=None,
        pool=None,
        app=None,
        timer=None,
        controller=None,
        amqheartbeat=None,
        worker_options=None,
        disable_rate_limits=False,
        initial_prefetch_count=2,
        prefetch_multiplier=1,
        **kwargs,
    ):
        self.app = app
        self.controller = controller
        self.init_callback = init_callback
        self.hostname = hostname or gethostname()
        self.pid = os.getpid()
        self.pool = pool
        self.timer = timer
        self.strategies = self.Strategies()
        self.conninfo = self.app.connection_for_read()
        self.connection_errors = self.conninfo.connection_errors
        self.channel_errors = self.conninfo.channel_errors
        self._restart_state = restart_state(maxR=5, maxT=1)
        self._connected_at = 0.0

        self._does_info = logger.isEnabledFor(logging.INFO)
        self._limit_order = 0
        #: The pending timer entry of each rate limit bucket that waits for tokens.
        self._limit_timers = {}
        #: How many tasks wait for their rate limit, and by how much the prefetch count is raised for them.
        self._limited_count = self._limited_raise = 0
        self.on_task_request = on_task_request
        self.on_task_message = set()
        self.amqheartbeat_rate = self.app.conf.broker_heartbeat_checkrate
        self.disable_rate_limits = disable_rate_limits
        self.initial_prefetch_count = initial_prefetch_count
        self.prefetch_multiplier = prefetch_multiplier
        self._maximum_prefetch_restored = True

        # this contains a tokenbucket for each task type by name, used for
        # rate limits, or None if rate limits are disabled for that task.
        self.task_buckets = defaultdict(lambda: None)
        self.reset_rate_limits()

        self.amqheartbeat = amqheartbeat
        if self.amqheartbeat is None:
            self.amqheartbeat = self.app.conf.broker_heartbeat

        self.loop = loops.asynloop

        self.steps = []
        self.blueprint = self.Blueprint(
            steps=self.app.steps["consumer"],
            on_close=self.on_close,
        )
        self.blueprint.apply(self, **dict(worker_options or {}, **kwargs))

    def bucket_for_task(self, type):
        limit = rate(getattr(type, "rate_limit", None))
        return TokenBucket(limit, capacity=1) if limit else None

    def reset_rate_limits(self):
        for name, task in self.app.tasks.items():
            old, new = self.task_buckets[name], self.bucket_for_task(task)
            if old and new and old.fill_rate == new.fill_rate:
                continue
            self.task_buckets[name] = new
            if old:
                if old in self._limit_timers:
                    self.timer.discard([self._limit_timers.pop(old)])
                for request, tokens in old.contents:
                    self._limit_again(request, tokens)

    def _limit_move_to_pool(self, request):
        task_reserved(request)
        self.on_task_request(request)
        self._count_limited(-1)

    def _schedule_bucket_request(self, bucket):
        # A drain ends once no task is reserved. The restart gives back the ones that wait here.
        while not state.is_draining:
            try:
                request, tokens = bucket.pop()
            except IndexError:
                break

            if bucket.can_consume(tokens):
                self._limit_move_to_pool(request)
                continue
            bucket.contents.appendleft((request, tokens))
            # One timer per bucket: it moves what it can and arms the next one. A
            # timer per waiting request would keep that many timers alive.
            if bucket not in self._limit_timers:
                pri = self._limit_order = (self._limit_order + 1) % 10
                hold = bucket.expected_time(tokens)
                self._limit_timers[bucket] = self.timer.call_after(
                    hold,
                    self._on_bucket_wakeup,
                    (bucket,),
                    priority=pri,
                )
            break

    def _on_bucket_wakeup(self, bucket):
        self._limit_timers.pop(bucket, None)
        self._schedule_bucket_request(bucket)

    def _limit_task(self, request, bucket, tokens):
        self._count_limited(1)
        task_limited(request)
        bucket.add((request, tokens))
        return self._schedule_bucket_request(bucket)

    def _limit_post_eta(self, request, bucket, tokens):
        self.qos.decrement_eventually()  # raised for its ETA
        self._count_limited(1)
        return self._limit_again(request, tokens)

    def _count_limited(self, change):
        """Leave the prefetch slots of the rate-limited tasks that wait to other tasks, up to a number of them."""
        self._limited_count = raise_by = self._limited_count + change
        most = self.limited_tasks_multiplier * self.max_prefetch_count
        # worker_eta_task_limit takes the place of this number, and the prefetch count itself keeps to it.
        if most and raise_by > most and not self.app.conf.worker_eta_task_limit:
            raise_by = most
            if not self._warned_of_limited_tasks:
                self._warned_of_limited_tasks = True
                warn(LIMITED_TASKS_KEEP_SLOTS, most, self.limited_tasks_multiplier)
        if raise_by > self._limited_raise:
            self.qos.increment_eventually(raise_by - self._limited_raise)
        elif raise_by < self._limited_raise:
            self.qos.decrement_eventually(self._limited_raise - raise_by)
        self._limited_raise = raise_by

    def _limit_again(self, request, tokens):
        """Set a task aside by the rate its type has now, which may have changed since it came."""
        bucket = self.task_buckets[request.task.name]
        if bucket is None:
            return self._limit_move_to_pool(request)
        task_limited(request)
        bucket.add((request, tokens))
        return self._schedule_bucket_request(bucket)

    async def start(self):
        blueprint = self.blueprint
        while blueprint.state not in STOP_CONDITIONS:
            maybe_shutdown()
            if self.restart_count:
                try:
                    self._restart_state.step()
                except RestartFreqExceeded as exc:
                    crit("Frequent restarts detected: %r", exc, exc_info=1)
                    await asyncio.sleep(1)
            self.restart_count += 1
            if self.app.conf.broker_channel_error_retry:
                recoverable_errors = self.connection_errors + self.channel_errors
            else:
                recoverable_errors = self.connection_errors
            entry_owner.set(self)
            try:
                await blueprint.start(self)
            except recoverable_errors as exc:
                is_connection_loss_on_startup = self.first_connection_attempt
                self.first_connection_attempt = False
                connection_retry_type = self._get_connection_retry_type(is_connection_loss_on_startup)
                connection_retry = self.app.conf[connection_retry_type]
                if not connection_retry:
                    crit(
                        f"Retrying to {'establish' if is_connection_loss_on_startup else 're-establish'} "
                        f"a connection to the message broker after a connection loss has "
                        f"been disabled (app.conf.{connection_retry_type}=False). Shutting down..."
                    )
                    raise WorkerShutdown(1) from exc
                if isinstance(exc, OSError) and exc.errno == errno.EMFILE:
                    crit("Too many open files. Aborting...")
                    raise WorkerTerminate(1) from exc
                maybe_shutdown()
                if blueprint.state not in STOP_CONDITIONS:
                    pause = self.connection and time.monotonic() - self._connected_at < RECONNECT_PAUSE
                    if self.connection:
                        await self.on_connection_error_after_connected(exc)
                    else:
                        self.on_connection_error_before_connected(exc)
                    self.on_close()
                    await blueprint.restart(self)
                    if pause:
                        await asyncio.sleep(RECONNECT_PAUSE)

    def _get_connection_retry_type(self, is_connection_loss_on_startup):
        return (
            "broker_connection_retry_on_startup"
            if (is_connection_loss_on_startup and self.app.conf.broker_connection_retry_on_startup is not None)
            else "broker_connection_retry"
        )

    def on_connection_error_before_connected(self, exc):
        error(CONNECTION_ERROR, self.conninfo.as_uri(), exc, "Trying to reconnect...")

    async def on_connection_error_after_connected(self, exc):
        # The traceback goes to debug: a log handler that reports warnings with a
        # traceback as errors would otherwise report every reconnect.
        warn("%s (%r)", CONNECTION_RETRY, exc)
        debug("Connection error: %r", exc, exc_info=exc)

        # The restart requeues the prefetched messages, so drop the unstarted jobs
        # now: the cancellations below can block while the pool keeps starting them.
        if self.pool and self.pool.flush:
            self.pool.flush()

        if self.app.conf.worker_cancel_long_running_tasks_on_connection_loss:
            with state._lock:
                active_snapshot = tuple(active_requests)
            for request in active_snapshot:
                if request.task.acks_late and not request.acknowledged:
                    warn(TERMINATING_TASK_ON_RESTART_AFTER_A_CONNECTION_LOSS, request)
                    try:
                        request.cancel(self.pool)
                    except Exception:
                        # cancel() announces the cancellation through the
                        # result backend, which on a broker outage is often
                        # unreachable too. One failure must not skip the
                        # remaining requests (upstream d6131816f).
                        warn("Failed to cancel active request %r after connection loss", request, exc_info=True)
        else:
            warnings.warn(CANCEL_TASKS_BY_DEFAULT, CPendingDeprecationWarning, stacklevel=2)

        if self.app.conf.worker_enable_prefetch_count_reduction:
            with state._lock:
                active_count = len(active_requests)
            self.initial_prefetch_count = max(
                self.prefetch_multiplier,
                self.max_prefetch_count - active_count * self.prefetch_multiplier,
            )

            self._maximum_prefetch_restored = self.initial_prefetch_count == self.max_prefetch_count
            if not self._maximum_prefetch_restored:
                logger.info(
                    f"Temporarily reducing the prefetch count to {self.initial_prefetch_count} to avoid "
                    f"over-fetching since {active_count} tasks are currently being processed.\n"
                    f"The prefetch count will be gradually restored to {self.max_prefetch_count} as the tasks "
                    "complete processing."
                )

        # Release the broken socket before blueprint.restart() opens a new
        # one. The Connection bootstep has no stop(), so restart() leaves the
        # dead connection in place and start() simply overwrites the attribute
        # (upstream feb789acc). Closing it in the bootstep's stop() instead
        # would be wrong: stop() also runs on a graceful shutdown, where the
        # connection has to stay up for in-flight tasks to ack.
        connection, self.connection = self.connection, None
        if connection is not None:
            try:
                # A half-open socket can hold the close, and the worker, forever.
                async with asyncio.timeout(self.app.conf.broker_connection_timeout):
                    await connection.close()
            except Exception:
                # The connection is already broken; how it fails to close is
                # not interesting, and must not stop the reconnect.
                warn("Failed to close the broken broker connection", exc_info=True)

    async def shutdown(self):
        await self.blueprint.shutdown(self)

    async def stop(self):
        await self.blueprint.stop(self)

    async def close(self):
        await self.blueprint.stop(self, close=True)

    def on_ready(self):
        callback, self.init_callback = self.init_callback, None
        if callback:
            callback(self)

    def loop_args(self):
        return (
            self,
            self.connection,
            self.task_consumer,
            self.blueprint,
            self.qos,
            self.amqheartbeat,
            self.app.clock,
            self.amqheartbeat_rate,
        )

    def on_decode_error(self, message, exc):
        """Callback called if an error occurs while decoding a message."""
        name = (message.headers or {}).get("task")
        if isinstance(name, str) and name not in self.strategies:
            # The body is decoded before anything looks at the name.
            return self.on_unknown_task(None, message, KeyError(name))
        if isinstance(exc, SerializerNotInstalled):  # ContentDisallowed too
            return self.on_invalid_task(None, message, exc)
        crit(
            MESSAGE_DECODE_ERROR,
            exc,
            message.content_type,
            message.content_encoding,
            safe_repr(message.headers),
            dump_body(message, message.body),
            exc_info=1,
        )
        spawn(message.ack())

    def _cancel_connection_timers(self):
        """Cancel the timer entries of the lost connection and leave the worker's own.

        A worker bootstep starts once, so nothing would arm its timer again.
        """
        self.timer.discard(
            [
                *self._limit_timers.values(),
                *(
                    entry
                    for entry in tuple(self.timer.queue)
                    if entry.owner is self or (entry.args and isinstance(entry.args[0], Request))
                ),
            ]
        )

    def on_close(self):
        # Clear internal queues to get rid of old messages.
        if self.timer:
            self._cancel_connection_timers()
        for bucket in self.task_buckets.values():
            if bucket:
                bucket.clear_pending()
        # The buckets are empty and their timers are cancelled above, so
        # a bucket that waits on the next connection must get a timer again.
        self._limit_timers.clear()
        self._limited_count = self._limited_raise = 0
        with state._lock:
            # Active requests are still executing. Dropping them loses the
            # `requests` entry that revoke/terminate looks up by id and makes
            # the reserved count wrong until they finish, so only the merely
            # reserved ones go (upstream 1cc9ecf43).
            for request in tuple(reserved_requests):
                if request not in active_requests:
                    requests.pop(request.id, None)
            reserved_requests.clear()
            reserved_requests.update(tuple(active_requests))
            # Their timer entries are cancelled above, so none of them runs here
            # and the broker delivers them again.
            for waiting in (scheduled_requests, limited_requests):
                for request in tuple(waiting):
                    requests.pop(request.id, None)
                waiting.clear()
        if self.pool and self.pool.flush:
            self.pool.flush()

    async def connect(self):
        """Establish the broker connection used for consuming tasks."""
        conn = await self.connection_for_read(heartbeat=self.amqheartbeat)
        self._connected_at = time.monotonic()
        return conn

    async def connection_for_read(self, heartbeat=None):
        return await self.ensure_connected(self.app.connection_for_read(heartbeat=heartbeat))

    async def connection_for_write(self, url=None, heartbeat=None):
        return await self.ensure_connected(self.app.connection_for_write(url=url, heartbeat=heartbeat))

    async def ensure_connected(self, conn):
        """Ensure the connection is established, with retries."""

        def _error_handler(exc, interval, next_step=CONNECTION_RETRY_STEP):
            if getattr(conn, "alt", None) and interval == 0:
                next_step = CONNECTION_FAILOVER
            elif interval > 0:
                self.broker_connection_retry_attempt += 1
            next_step = next_step.format(
                when=humanize_seconds(interval, "in", " "),
                retries=self.broker_connection_retry_attempt,
                max_retries=self.app.conf.broker_connection_max_retries,
            )
            error(CONNECTION_ERROR, conn.as_uri(), exc, next_step)

        retry_disabled = False

        if self.app.conf.broker_connection_retry_on_startup is None:
            retry_disabled = not self.app.conf.broker_connection_retry
            if retry_disabled:
                warnings.warn(
                    CPendingDeprecationWarning(
                        "broker_connection_retry is False. It turns off the retries at startup as well, because\n"
                        "broker_connection_retry_on_startup is not set. Set that one too, to say what you want at startup."
                    ),
                    stacklevel=2,
                )
        elif self.first_connection_attempt:
            retry_disabled = not self.app.conf.broker_connection_retry_on_startup
        else:
            retry_disabled = not self.app.conf.broker_connection_retry

        if retry_disabled:
            await conn.connect()
            self.first_connection_attempt = False
            return conn

        try:
            conn = await conn.ensure_connection(
                _error_handler,
                self.app.conf.broker_connection_max_retries,
                callback=maybe_shutdown,
            )
        except (*self.connection_errors, OSError) as exc:
            # The retries are used up, and start() would begin them again.
            raise OperationalError(str(exc)) from exc
        self.first_connection_attempt = False
        self.broker_connection_retry_attempt = 0
        return conn

    def _flush_events(self):
        if self.event_dispatcher:
            self.event_dispatcher.flush()

    def on_send_event_buffered(self):
        """Send the buffered task events on the next pass of the worker loop.

        Upstream added the flush to its hub's ready set. The events arrive
        from whichever thread sent them, the consumer's for task-received and
        a pool thread's for task-started and task-succeeded, so the flush is
        scheduled on the loop the dispatcher publishes on, once per pass.
        """
        dispatcher = self.event_dispatcher
        loop = dispatcher._event_loop if dispatcher is not None else None
        if loop is None or self._events_flush_pending:
            return
        self._events_flush_pending = True
        try:
            if loop is current_loop():
                loop.call_soon(self._flush_buffered_events)
            else:
                loop.call_soon_threadsafe(self._flush_buffered_events)
        except RuntimeError:
            # The loop closed under us, and the dispatcher with it.
            self._events_flush_pending = False

    def _flush_buffered_events(self):
        # Cleared before the flush reads the buffer: an event buffered while
        # the flush runs schedules the next one instead of being left behind.
        self._events_flush_pending = False
        if not self.event_dispatcher:
            return
        # Each failed event is a publish of its own: retrying them all on
        # every pass of a busy loop swamps a struggling broker.
        now = time.monotonic()
        retry = now >= self._events_retry_at
        if retry:
            self._events_retry_at = now + self.events_retry_interval
        self.event_dispatcher.flush(errors=retry)

    async def add_task_queue(self, queue, exchange=None, exchange_type=None, routing_key=None, **options):
        cset = self.task_consumer
        queues = self.app.amqp.queues
        alias = queues.aliases.get(queue)
        if alias is not None:
            queue = alias.name  # by which the consumer knows it
        known = queue in queues
        if known:
            # Re-select, don't just look up: a queue left out of `consume_from`
            # by an earlier cancel is dropped on reconnect (upstream 7f9a6e5d0).
            q = queues.select_add(queues[queue])
        elif not (exchange or routing_key or options) and exchange_type in (None, "direct"):
            # As the clients that send to it declare it, because RabbitMQ refuses a declaration that differs.
            # "direct" is what control.add_consumer() sends when it got no type.
            q = queues.select_add(queues.new_missing(queue))
        else:
            if not options:
                options["queue_arguments"] = queues.new_missing(queue).queue_arguments
            exchange = queue if exchange is None else exchange
            exchange_type = "direct" if exchange_type is None else exchange_type
            q = queues.select_add(
                queue, exchange=exchange, exchange_type=exchange_type, routing_key=routing_key, **options
            )
        if cset.consuming_from(queue) or state.is_draining:
            return
        try:
            if self.connection.transport.driver_type == "amqp":
                # A broker that refuses a declaration closes the channel, and the
                # tasks in hand could not be acknowledged on the next one.
                async with await self.connection.channel() as channel:
                    await q.declare(channel)
                    if detect_quorum_queues(self.app, "amqp")[0]:
                        queue_type = self.app.conf.broker_native_delayed_delivery_queue_type
                        try:
                            await DelayedQueue(q, queue_type).declare(channel)
                        except self.connection.refused_errors as exc:
                            self.app.amqp.warn_delays_refused(exc)
            cset.add_queue(q)
            await cset.consume()
        except Exception:
            # Every restart of the consumer would ask for the queue again.
            queues.deselect(queue)
            if not known:
                queues.pop(q.name, None)
            await cset.cancel_by_queue(q.name)
            raise
        info("Started consuming from %s", queue)

    async def cancel_task_queue(self, queue):
        info("Canceling queue %s", queue)
        queues = self.app.amqp.queues
        queues.deselect(queue)
        # The task consumer knows its queues by their real names only.
        await self.task_consumer.cancel_by_queue(queues.aliases.get(queue, queue))

    def apply_eta_task(self, task):
        """Method called by the timer to apply a task with an ETA/countdown."""
        task_reserved(task)
        self.on_task_request(task)
        self.qos.decrement_eventually()

    def _message_report(self, body, message):
        return MESSAGE_REPORT.format(
            dump_body(message, body),
            safe_repr(message.content_type),
            safe_repr(message.content_encoding),
            safe_repr(message.delivery_info),
            safe_repr(message.headers),
        )

    def on_unknown_message(self, body, message):
        warn(UNKNOWN_FORMAT, self._message_report(body, message))
        spawn(message.reject_log_error(logger, self.connection_errors))
        signals.task_rejected.send(sender=self, message=message, exc=None)

    def on_unknown_task(self, body, message, exc):
        error(UNKNOWN_TASK_ERROR, exc, dump_body(message, body), message.headers, message.delivery_info, exc_info=True)
        payload = body
        if payload is None:
            try:
                payload = message.decode()
            except Exception:
                payload = None
        # The failure has to reach the rest of the chain, the chord and the
        # errbacks, or they wait on this task forever.
        embed = {}
        if "task" in message.headers:  # protocol v2: (args, kwargs, embed)
            meta = message.headers
            if isinstance(payload, list | tuple) and len(payload) == 3 and isinstance(payload[2], dict):
                embed = payload[2]
        else:  # protocol v1
            meta = embed = payload if isinstance(payload, dict) else {}
        id_, name = meta.get("id"), meta.get("task")
        if id_ is None:
            return self.on_unknown_message(body, message)
        request = Bunch(
            id=id_,
            name=name,
            root_id=meta.get("root_id"),
            parent_id=meta.get("parent_id"),
            group=meta.get("group") or meta.get("taskset"),
            group_index=meta.get("group_index"),
            chord=embed.get("chord"),
            chain=embed.get("chain"),
            errbacks=embed.get("errbacks"),
            correlation_id=message.properties.get("correlation_id"),
            reply_to=message.properties.get("reply_to"),
            delivery_info=message.delivery_info or {},
        )
        spawn(message.reject_log_error(logger, self.connection_errors))

        def store_failure():
            try:
                self.app.backend.mark_as_failure(id_, NotRegistered(name), request=request)
            except Exception:
                # The message is rejected already: a backend error or malformed canvas
                # options must not take the consumer down with it.
                logger.exception("Could not store the failure of unknown task %s[%s]", name, id_)

        call_blocking(store_failure)
        if self.event_dispatcher:
            self.event_dispatcher.send(
                "task-failed",
                uuid=id_,
                exception=f"NotRegistered({name!r})",
            )
        signals.task_unknown.send(
            sender=self,
            message=message,
            exc=exc,
            name=name,
            id=id_,
        )

    def on_invalid_task(self, body, message, exc):
        error(INVALID_TASK_ERROR, exc, dump_body(message, body), exc_info=True)
        spawn(message.reject_log_error(logger, self.connection_errors))
        signals.task_rejected.send(sender=self, message=message, exc=exc)

    def update_strategies(self):
        from celery.app.trace import build_async_tracer

        loader = self.app.loader
        for name, task in self.app.tasks.items():
            self.strategies[name] = task.start_strategy(self.app, self)
            task.__trace__ = build_tracer(name, task, loader, self.hostname, app=self.app)
            if is_async_task(task):
                task.__async_trace__ = build_async_tracer(name, task, loader, self.hostname, app=self.app)

    def create_task_handler(self):
        strategies = self.strategies
        on_unknown_message = self.on_unknown_message
        on_unknown_task = self.on_unknown_task
        on_invalid_task = self.on_invalid_task
        callbacks = self.on_task_message
        # Capture the event loop reference for thread-safe scheduling.
        # ack/reject are async (kombu) but called from sync Request
        # code that may run in a ThreadPoolExecutor.
        loop = asyncio.get_running_loop()

        def on_task_received(message):
            # payload will only be set for v1 protocol, since v2
            # will defer deserializing the message body to the pool.
            payload = None
            try:
                type_ = message.headers["task"]  # protocol v2
            except TypeError:
                return on_unknown_message(None, message)
            except KeyError:
                try:
                    payload = message.decode()
                except Exception as exc:
                    return self.on_decode_error(message, exc)
                try:
                    type_, payload = payload["task"], payload  # protocol v1
                except TypeError, KeyError:
                    return on_unknown_message(payload, message)
            try:
                strategy = strategies[type_]
            except KeyError as exc:
                return on_unknown_task(payload, message, exc)
            except TypeError:
                # A name that is a list or a mapping names no task.
                return on_unknown_message(payload, message)
            else:
                try:
                    # ack/reject are async in kombu but called from
                    # sync Request code (possibly in a thread pool).
                    # Use call_soon_threadsafe to schedule on the event loop.
                    def _ack(*args, _msg=message, **kwargs):
                        spawn_threadsafe(_msg.ack_log_error(logger, self.connection_errors), loop)
                        self._restore_prefetch_count()

                    def _reject(_logger=None, _errors=None, requeue=False, _msg=message, **kwargs):
                        spawn_threadsafe(_msg.reject_log_error(logger, self.connection_errors, requeue=requeue), loop)
                        self._restore_prefetch_count()

                    strategy(
                        message,
                        payload,
                        _ack,
                        _reject,
                        callbacks,
                    )
                except (InvalidTaskError, SerializerNotInstalled) as exc:
                    return on_invalid_task(payload, message, exc)
                except DecodeError as exc:
                    return self.on_decode_error(message, exc)

        return on_task_received

    def _restore_prefetch_count(self):
        """Give back a step of the prefetch count reduced at the last reconnect.

        Every task acked or rejected since then returns one multiplier's worth
        until the count is whole again. Only the value is set here, which can
        happen on a pool thread; the worker loop sends it to the broker, as it
        does for an ETA task's increment. That increment is kept: the step is
        added to the value rather than setting it.
        """
        qos = self.qos
        if self._maximum_prefetch_restored or qos is None:
            return
        with qos._mutex:
            if self._maximum_prefetch_restored:
                return
            restored = min(self.initial_prefetch_count + self.prefetch_multiplier, self.max_prefetch_count)
            qos.increment_eventually(restored - self.initial_prefetch_count)
            self.initial_prefetch_count = restored
            self._maximum_prefetch_restored = done = restored == self.max_prefetch_count
        if done:
            logger.info(
                "Resuming normal operations following a restart.\n"
                f"Prefetch count has been restored to the maximum of {self.max_prefetch_count}"
            )

    @property
    def max_prefetch_count(self):
        return self.pool.num_processes * self.prefetch_multiplier

    def __repr__(self):
        """``repr(self)``."""
        return f"<Consumer: {self.hostname} ({self.blueprint.human_state()})>"

    def cancel_active_requests(self, interrupt_threads=True):
        """Cancel active requests during shutdown.

        Cancels every active request that either does not require a late
        acknowledgment or, if it does, has not been acknowledged yet. With
        ``interrupt_threads=False`` the sync tasks are left to finish.

        A task that already succeeded is left alone even when unacknowledged:
        it has stored its result, and cancelling it would only send a
        task-cancelled event for a task that ran to the end.
        """

        def should_cancel(request):
            if not request.task.acks_late:
                return True
            if not request.acknowledged:
                return request.id not in successful_requests
            return False

        with state._lock:
            requests_to_cancel = tuple(filter(should_cancel, active_requests))

        if requests_to_cancel:
            for request in requests_to_cancel:
                # The broker redelivers an acks_late task by itself, so the
                # RETRY announcement would only race the redelivery.
                try:
                    request.cancel(
                        self.pool,
                        emit_retry=not request.task.acks_late,
                        interrupt_thread=interrupt_threads,
                    )
                except Exception:
                    # The announcement goes through the result backend. One that
                    # fails must not leave the remaining tasks running.
                    warn("Failed to cancel active request %r at shutdown", request, exc_info=True)


class Evloop(bootsteps.StartStopStep):
    """Event loop service.

    Note:
        This is always started last.
    """

    label = "event loop"
    last = True

    async def start(self, c):
        # The steps have started: what comes on the timer from now on is not theirs.
        entry_owner.set(None)
        # Read from here and not from the steps' own start(): a callback may
        # use what a later step sets up, and must not run on a dead connection.
        readers = [
            asyncio.create_task(loops.read_channel(step, channel))
            for step in c.steps
            if isinstance(step, bootsteps.ConsumerStep)
            for channel in step._own_channels(c)
        ]
        try:
            await c.loop(*c.loop_args())
        finally:
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
