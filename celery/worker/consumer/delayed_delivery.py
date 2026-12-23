# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Worker native delayed delivery (Bootstep) - async implementation."""

import logging

from kombu.common import Broadcast
from kombu.transport.native_delayed_delivery import (
    bind_queue_to_native_delayed_delivery_exchange,
    declare_native_delayed_delivery_exchanges_and_queues,
)

from celery import bootsteps
from celery.utils.log import get_logger
from celery.utils.quorum_queues import detect_quorum_queues

from .tasks import Tasks

__all__ = ("DelayedDelivery",)

logger = get_logger(__name__)


class DelayedDelivery(bootsteps.StartStopStep):
    """Bootstep that has RabbitMQ hand delayed tasks to the queues of the app when they are due.

    Clients send tasks with a countdown or an ETA that way if the app has a
    quorum queue. RabbitMQ drops such a task if no worker has bound its queue.
    """

    requires = (Tasks,)

    def include_if(self, c):
        return detect_quorum_queues(c.app, c.app.connection_for_write().driver_type)[0]

    async def start(self, c):
        queue_type = c.app.conf.broker_native_delayed_delivery_queue_type
        if queue_type not in ("classic", "quorum"):
            raise ValueError(
                f"broker_native_delayed_delivery_queue_type must be 'classic' or 'quorum', not {queue_type!r}"
            )
        # Consuming starts later, and only a queue that exists can be bound.
        await c.task_consumer.declare()
        refused = c.connection.refused_errors
        try:
            await declare_native_delayed_delivery_exchanges_and_queues(c.connection, queue_type)
        except refused as exc:
            # Declared with the other queue type, for example. That works as well.
            logger.warning("Cannot declare the queues for delayed tasks, using those that exist: %r", exc)

        queues = c.app.amqp.queues
        for queue in list(queues.values()):
            if isinstance(queue, Broadcast):
                continue
            try:
                await bind_queue_to_native_delayed_delivery_exchange(c.connection, queue)
            except refused as exc:
                # A queue that is only routed to may not exist yet. Its own worker binds it.
                level = logging.WARNING if queue.name in queues.consume_from else logging.DEBUG
                logger.log(level, "Queue %r gets no delayed tasks: %r", queue.name, exc)
