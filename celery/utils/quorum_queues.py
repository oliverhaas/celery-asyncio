# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Detection of quorum queues, for which RabbitMQ holds delayed tasks."""

__all__ = ("detect_quorum_queues",)


def detect_quorum_queues(app, driver_type: str) -> tuple[bool, str]:
    """Return whether the app has a quorum queue on RabbitMQ, and the name of the first one."""
    if driver_type == "amqp":
        for name, queue in list(app.amqp.queues.items()):
            if (queue.queue_arguments or {}).get("x-queue-type") == "quorum":
                return True, name
    return False, ""
