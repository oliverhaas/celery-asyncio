# Partially from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Worker Pidbox (remote control) - async implementation."""

from kombu.utils.encoding import safe_str

from celery.exceptions import WorkerTerminate
from celery.platforms import EX_OK
from celery.utils.collections import AttributeDict
from celery.utils.functional import pass1
from celery.utils.log import get_logger

from . import control, state

__all__ = ("Pidbox",)

logger = get_logger(__name__)
debug, error, info = logger.debug, logger.error, logger.info


class Pidbox:
    """Worker mailbox - async implementation."""

    consumer = None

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
            # Redis runs this in a task of its own, where the exit would end the
            # event loop instead of the worker.
            code = exc.code if isinstance(exc.code, int) else EX_OK
            if isinstance(exc, WorkerTerminate):
                state.should_terminate = code
            else:
                state.should_stop = code
        except KeyError as exc:
            error("No such control command: %s", exc)
        except Exception as exc:
            error("Control command error: %r", exc, exc_info=True)
            await self._async_reset()

    async def start(self, c):
        # Use the default channel so pidbox messages are delivered
        # by the same drain_events loop as task messages.
        self.node.channel = await c.connection.default_channel()
        self.consumer = await self.node.listen(callback=self.on_message)
        self.consumer.on_decode_error = c.on_decode_error

    async def stop(self, c):
        # Don't close the default channel - it's shared.
        if self.consumer:
            debug("Canceling broadcast consumer...")
            try:
                await self.consumer.cancel()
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
