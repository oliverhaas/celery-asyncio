# Partially from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Worker Pidbox (remote control) - async implementation."""

import asyncio

from kombu.utils.encoding import safe_str

from celery.utils.collections import AttributeDict
from celery.utils.functional import pass1
from celery.utils.log import get_logger

from . import control, state
from .background import spawn, wait_for_broker

__all__ = ("Pidbox",)

#: Seconds between two looks at a control queue that another connection holds.
_LOCKED_RETRY_INTERVAL_START = 1.0
_LOCKED_RETRY_INTERVAL_MAX = 30.0

#: Seconds after which a lost connection does not explain the lock any more.
#: RabbitMQ gives one up after two to three heartbeat intervals of 60 seconds.
_LOCKED_RETRY_LIMIT = 300.0

logger = get_logger(__name__)
debug, error, info, warning = logger.debug, logger.error, logger.info, logger.warning


class Pidbox:
    """Worker mailbox - async implementation."""

    consumer = None

    #: Waits for the control queue while another connection holds it.
    _waiter: asyncio.Task | None = None

    def __init__(self, c):
        self.c = c
        self.hostname = c.hostname
        self.node = c.app.control.mailbox.Node(
            safe_str(c.hostname),
            handlers=control.Panel.data,
            state=AttributeDict(
                app=c.app,
                hostname=c.hostname,
                consumer=c,
                tset=pass1,
            ),
        )
        self._forward_clock = self.c.app.clock.forward

    async def on_message(self, body, message):
        """Handle incoming control messages (async).

        This is an async callback - kombu's Consumer detects the returned
        coroutine and schedules it as a task.
        """
        self._forward_clock()
        try:
            await self.node.handle_message(body, message)
        except SystemExit as exc:
            state.exit_soon(exc)
        except KeyError as exc:
            error("No such control command: %s", exc)
        except Exception as exc:
            error("Control command error: %r", exc, exc_info=True)
            await self._async_reset()

    async def start(self, c):
        # Use the default channel so pidbox messages are delivered
        # by the same drain_events loop as task messages.
        self.node.channel = await c.connection.default_channel()
        if await self._is_locked(c):
            warning(
                "Another connection holds the control queue of %s, most likely a lost one that the broker "
                "has not given up yet. The worker runs tasks, but answers no control commands until it is free.",
                self.hostname,
            )
            self._waiter = spawn(self._listen_when_free(c))
            return
        self.consumer = await self.node.listen(callback=self.on_message)

    async def _is_locked(self, c):
        locked_errors = c.connection.resource_locked_errors
        if not locked_errors:
            return False
        # On a channel of its own: the broker closes the one that it refuses
        # something on, and the shared one carries the tasks.
        async with await c.connection.channel() as channel:
            try:
                await self.node.mailbox.get_queue(self.node.hostname).declare(channel)
            except locked_errors:
                return True
        return False

    async def _listen_when_free(self, c):
        interval, waited = _LOCKED_RETRY_INTERVAL_START, 0.0
        locked, reported = True, False
        while locked:
            await asyncio.sleep(interval)
            waited += interval
            interval = min(interval * 2, _LOCKED_RETRY_INTERVAL_MAX)
            try:
                locked = await self._is_locked(c)
            except (OSError, *c.connection_errors, *c.channel_errors):
                # A lost connection restarts the consumer, which cancels this.
                debug("Error looking at the control queue", exc_info=True)
            if locked and waited >= _LOCKED_RETRY_LIMIT and not reported:
                reported = True
                error(
                    "The control queue of %s is still taken after %d seconds. Is there another worker "
                    "with the same node name? Give each worker its own with -n.",
                    self.hostname,
                    waited,
                )
        # Cancelled while it registers the consumer, this would close the shared channel.
        self._waiter = None
        self.consumer = await self.node.listen(callback=self.on_message)
        info("The control queue of %s is free, the worker answers control commands again.", self.hostname)

    async def stop(self, c):
        if self._waiter is not None:
            self._waiter.cancel()
            self._waiter = None
        # Don't close the default channel - it's shared.
        if self.consumer:
            debug("Canceling broadcast consumer...")
            try:
                await wait_for_broker(self.consumer.cancel(), c.connection)
            except (OSError, *c.connection_errors, *c.channel_errors):
                # The channel this consumer sits on is the shared one, and it
                # is gone whenever this fails, so there is nothing to cancel.
                debug("Error cancelling broadcast consumer", exc_info=True)
            # Drop the reference too. Otherwise a cancelled consumer that
            # start() then failed to replace stays around and gets cancelled
            # again on every later reset cycle (upstream 201573a11).
            self.consumer = None

    async def _async_reset(self):
        await self.stop(self.c)
        await self.start(self.c)

    async def shutdown(self, c):
        await self.stop(c)
