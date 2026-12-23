"""The consumer's async event loop.

In celery-asyncio, this is a thin wrapper around connection.drain_events().
The old Hub-based asynloop and blocking synloop are removed.
"""

import asyncio
import os
import sys
import threading
import time
from multiprocessing import parent_process

from celery.bootsteps import RUN
from celery.platforms import EX_OK
from celery.utils.log import get_logger
from celery.worker import state
from celery.worker.background import wait_for_broker
from celery.worker.state import maybe_shutdown

logger = get_logger(__name__)

# How often to check memory (seconds).
_MEMORY_CHECK_INTERVAL = 5.0

# Most messages the inner drain may take before the outer loop gets a turn.
# Without a cap a deep backlog starves the restart checks below.
_MAX_DRAIN_BATCH = 1000

# Longest a consumer step's channel is waited on in one go, as in the loop below.
_CHANNEL_DRAIN_TIMEOUT = 1.0

# Pause before a consumer step's channel that failed is read again (seconds).
_CHANNEL_RETRY_INTERVAL = 1.0

# Guard: only register the atexit restart handler once. Process-global on
# purpose -- atexit is process-global, and a restart execs over this process.
_restart_registered = False


def _get_rss_kib() -> int:
    """Return the current process RSS in KiB, or 0 where it cannot be read."""
    # /proc/self/status is the current RSS. The getrusage fallback below is
    # the high-water mark, so off procfs this over-estimates.
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError, ValueError:
        pass
    try:
        import resource
    except ImportError:
        return 0
    rusage = resource.getrusage(resource.RUSAGE_SELF)
    if sys.platform == "darwin":
        return rusage.ru_maxrss // 1024  # bytes -> KiB
    return rusage.ru_maxrss  # KiB on Linux


def _trigger_restart(reason: str) -> None:
    """Have the process start again once the worker has shut down, and shut it down."""
    global _restart_registered

    if _restart_registered:
        return

    from celery.apps.worker import SELF_RESTART, restart_at_exit

    logger.info("Worker restart: %s", reason)
    os.environ[SELF_RESTART] = str(os.getpid())
    restart_at_exit()
    _restart_registered = True
    state.should_stop = EX_OK


def _owns_process() -> bool:
    """Return whether the worker is the program of this process, or runs embedded in another one."""
    return threading.current_thread() is threading.main_thread() and parent_process() is None


async def _enter_draining(connection, consumer, reason: str) -> None:
    """Stop consuming new messages and let the tasks already in hand finish."""
    state.is_draining = True
    with state._lock:
        unfinished = len(state.reserved_requests)
    logger.info(
        "Worker draining: %s. Stopped accepting new tasks, waiting for %d task(s) in hand to finish.",
        reason,
        unfinished,
    )

    # Stop fetching new messages from the broker.
    await wait_for_broker(consumer.cancel(), connection)

    # Prefetched tasks stay here: once the pool has a job, rejecting the message
    # would run it twice. The drain waits on the reserved set, running and queued alike.


def _check_restart_conditions(obj, pool) -> str | None:
    """Check if the worker should restart.

    Returns a reason string if draining should be initiated (or restart
    triggered), or None if nothing to do.
    """
    if state.shutdown_requested():
        # Told to stop, which the loop acts on next. A restart would undo it.
        return None
    if not _owns_process():
        # A restart would start the program around the worker again.
        return None

    app = obj.app
    now = time.monotonic()

    # Reserved covers both the running tasks and the ones still queued behind
    # the pool's concurrency limit.
    if state.is_draining:
        # With every sync thread stuck, a queued task cannot start. The
        # restart's shutdown returns it to the queue.
        all_stuck = getattr(pool, "sync_threads_all_stuck", False)
        with state._lock:
            unfinished = bool(state.active_requests if all_stuck else state.reserved_requests)
        if not unfinished:
            reason = "all started tasks finished during drain" if all_stuck else "all tasks finished during drain"
            _trigger_restart(reason)
        return None

    # Build reason parts for conditions that require draining + restart.
    reason_parts = []

    # --- max_tasks_per_child ---
    max_tasks = app.conf.worker_max_tasks_per_child
    if max_tasks and state.all_total_count[0] >= max_tasks:
        reason_parts.append(f"max tasks per child ({max_tasks}) reached")

    # --- max_memory_per_child ---
    max_memory = app.conf.worker_max_memory_per_child
    # Before the first task a restart frees nothing, so a limit below the size of the worker had it restart for ever.
    ran_tasks = state.all_total_count[0]
    if max_memory and ran_tasks and (now - getattr(obj, "_last_memory_check", 0.0)) >= _MEMORY_CHECK_INTERVAL:
        obj._last_memory_check = now
        rss = _get_rss_kib()
        if rss > max_memory:
            reason_parts.append(f"memory limit exceeded (RSS {rss} KiB > {max_memory} KiB)")

    # --- stuck threads ---
    if pool and getattr(pool, "_stuck_thread_count", 0) > 0:
        reason_parts.append("stuck thread(s) detected after hard timeout")

    return "; ".join(reason_parts) if reason_parts else None


async def asynloop(
    obj, connection, consumer, blueprint, qos=None, amqheartbeat=None, clock=None, amqheartbeat_rate=None, **kwargs
):
    """Async consumer event loop.

    Drains events from the broker connection using native asyncio.

    Called with arguments from Consumer.loop_args():
        obj: Consumer instance
        connection: broker connection
        consumer: task consumer (kombu Consumer)
        blueprint: consumer blueprint
        qos: QoS manager
        amqheartbeat: AMQP heartbeat interval
        clock: Lamport clock
        amqheartbeat_rate: heartbeat check rate
    """
    # Create the task message handler and register it on the consumer.
    # kombu callbacks receive (body, message) but celery's handler expects (message).
    on_task_received = obj.create_task_handler()
    consumer.register_callback(lambda body, message: on_task_received(message))
    if not state.is_draining:
        # A reconnect ends the drain of a busy queue otherwise.
        await consumer.consume()

    # Notify that the consumer is ready
    obj.on_ready()

    pool = getattr(obj, "pool", None)
    timer = obj.timer

    while blueprint.state == RUN:
        maybe_shutdown()

        # Push out prefetch changes the strategy and the ETA timer only recorded,
        # or an ETA task's increment_eventually() holds a slot for the worker's lifetime.
        if qos is not None and qos.prev != qos.value:
            await qos.update()

        # Drain the timer: fire any scheduled entries whose ETA has passed
        # (e.g. countdown/eta tasks, rate-limit buckets).
        drain_timeout = 1.0
        while True:
            delay, entry = next(timer)
            if entry is not None:
                timer.apply_entry(entry)
            else:
                # delay = time until next scheduled entry (or max_interval)
                drain_timeout = min(delay, 1.0)
                break
        # The inner drain stops by then too. Under the GIL a delivery can take
        # 20 ms, too long for timers and the control-command read to wait out a batch.
        deadline = time.monotonic() + drain_timeout

        try:
            # Block until at least one message arrives (or timeout).
            await connection.drain_events(timeout=drain_timeout)
            # Got one, now drain remaining available messages non-blocking
            # to fill the concurrency pipeline.
            batch = 0
            while blueprint.state == RUN and batch < _MAX_DRAIN_BATCH and time.monotonic() < deadline:
                try:
                    await connection.drain_events(timeout=0)
                    batch += 1
                    # Yield to the event loop periodically so other coroutines
                    # (ack/reject, timer callbacks) get a chance to run.
                    if batch % 100 == 0:
                        await asyncio.sleep(0)
                except TimeoutError:
                    break
        except TimeoutError:
            pass
        except OSError:
            # A broken broker socket. Letting it out reaches the recoverable-error
            # handler, which stops the running bootsteps; a break here stacked a second set.
            if blueprint.state == RUN:
                raise
            break

        # Check restart conditions (max_tasks, max_memory, stuck threads).
        drain_reason = _check_restart_conditions(obj, pool)
        if drain_reason and not state.is_draining:
            await _enter_draining(connection, consumer, drain_reason)


async def read_channel(step, channel):
    """Deliver what arrives on the channel of a consumer step, until cancelled.

    `asynloop` reads the default channel only. A task of its own per channel
    also keeps a callback that waits from holding up the tasks.
    """
    # Not `while True`: a callback may catch the cancel.
    while not asyncio.current_task().cancelling():  # ty: ignore[missing-union-attribute]
        try:
            await channel.drain_events(timeout=_CHANNEL_DRAIN_TIMEOUT)
        except Exception as exc:
            # A lost broker also ends the worker's loop, which reports it and
            # cancels this task meanwhile. What gets past the pause is the
            # trouble of this channel alone, or an error out of a callback,
            # whose message may be back already.
            await asyncio.sleep(_CHANNEL_RETRY_INTERVAL)
            logger.error("Consumer step %s failed, reading on: %r", step.alias, exc, exc_info=exc)
        # A drain that finds a message ready may not suspend at all.
        await asyncio.sleep(0)
