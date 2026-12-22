# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Worker <-> Worker communication Bootstep - async implementation."""

from collections import defaultdict
from functools import partial
from heapq import heappush
from operator import itemgetter

from kombu import Consumer
from kombu.exceptions import ContentDisallowed, DecodeError

from celery import bootsteps
from celery.events.event import worker_exchange
from celery.utils.log import get_logger
from celery.utils.objects import Bunch
from celery.worker.background import spawn

from .mingle import Mingle

__all__ = ("Gossip",)

logger = get_logger(__name__)
debug, info = logger.debug, logger.info


class Gossip(bootsteps.ConsumerStep):
    """Bootstep consuming events from other workers.

    This keeps the logical clock value up to date.
    """

    label = "Gossip"
    requires = (Mingle,)
    _cons_stamp_fields = itemgetter(
        "id",
        "clock",
        "hostname",
        "pid",
        "topic",
        "action",
        "cver",
    )
    compatible_transports = {"amqp", "redis"}

    def __init__(self, c, without_gossip=False, interval=5.0, heartbeat_interval=2.0, **kwargs):
        self.enabled = not without_gossip and self.compatible_transport(c.app)
        self.app = c.app
        c.gossip = self
        self.Receiver = c.app.events.Receiver
        self.hostname = c.hostname
        self.full_hostname = ".".join([self.hostname, str(c.pid)])
        self.on = Bunch(
            node_join=set(),
            node_leave=set(),
            node_lost=set(),
        )

        self.timer = c.timer
        if self.enabled:
            self.state = c.app.events.State(
                on_node_join=self.on_node_join,
                on_node_leave=self.on_node_leave,
                max_tasks_in_memory=1,
            )
            self.update_state = self.state.event
        self.interval = interval
        self.heartbeat_interval = heartbeat_interval
        self._tref = None
        self.consensus_requests = defaultdict(list)
        self.consensus_replies = {}
        self.event_handlers = {
            "worker.elect": self.on_elect,
            "worker.elect.ack": self.on_elect_ack,
        }
        self.clock = c.app.clock

        self.election_handlers = {"task": self.call_task}

        super().__init__(c, **kwargs)

    def compatible_transport(self, app):
        # Check transport compatibility without connecting.
        # Use the connection info's scheme to determine transport type.
        conninfo = app.connection_for_read()
        driver_type = conninfo.transport.driver_type if conninfo.transport else conninfo._scheme
        return driver_type in self.compatible_transports

    def election(self, id, topic, action=None):
        self.consensus_replies[id] = []
        self.dispatcher.send(
            "worker-elect",
            id=id,
            topic=topic,
            action=action,
            cver=1,
        )

    def call_task(self, task):
        # In the background: the publish may retry, and this reads the events.
        spawn(self._call_task(task), name="elected task")

    async def _call_task(self, task):
        try:
            await self.app.signature(task).aapply_async()
        except Exception as exc:
            logger.exception("Could not call task: %r", exc)

    def on_elect(self, event):
        try:
            (id_, clock, hostname, pid, topic, action, _) = self._cons_stamp_fields(event)
        except KeyError as exc:
            return logger.exception("election request missing field %s", exc)
        heappush(
            self.consensus_requests[id_],
            (clock, f"{hostname}.{pid}", topic, action),
        )
        self.dispatcher.send("worker-elect-ack", id=id_)

    async def start(self, c):
        await super().start(c)
        self.dispatcher = c.event_dispatcher

    def on_elect_ack(self, event):
        id = event["id"]
        try:
            replies = self.consensus_replies[id]
        except KeyError:
            return  # not for us
        alive_workers = set(self.state.alive_workers())
        replies.append(event["hostname"])

        if len(replies) >= len(alive_workers):
            _, leader, topic, action = self.clock.sort_heap(
                self.consensus_requests[id],
            )
            if leader == self.full_hostname:
                info("I won the election %r", id)
                try:
                    handler = self.election_handlers[topic]
                except KeyError:
                    logger.exception("Unknown election topic %r", topic)
                else:
                    handler(action)
            else:
                info("node %s elected for %r", leader, id)
            self.consensus_requests.pop(id, None)
            self.consensus_replies.pop(id, None)

    def on_node_join(self, worker):
        debug("%s joined the party", worker.hostname)
        self._call_handlers(self.on.node_join, worker)

    def on_node_leave(self, worker):
        debug("%s left", worker.hostname)
        self._call_handlers(self.on.node_leave, worker)

    def on_node_lost(self, worker):
        info("missed heartbeat from %s", worker.hostname)
        self._call_handlers(self.on.node_lost, worker)

    def _call_handlers(self, handlers, *args, **kwargs):
        for handler in handlers:
            try:
                handler(*args, **kwargs)
            except Exception as exc:
                logger.exception("Ignored error from handler %r: %r", handler, exc)

    def register_timer(self):
        if self._tref is not None:
            self._tref.cancel()
        self._tref = self.timer.call_repeatedly(self.interval, self.periodic)

    def periodic(self):
        workers = self.state.workers
        dirty = set()
        for worker in workers.values():
            if not worker.alive:
                dirty.add(worker)
                self.on_node_lost(worker)
        for worker in dirty:
            workers.pop(worker.hostname, None)

    def get_consumers(self, channel):
        self.register_timer()
        ev = self.Receiver(channel, routing_key="worker.#", queue_ttl=self.heartbeat_interval)
        if ev.queue.exchange.type == "fanout":
            # Without routing keys every worker would read the task events of all.
            ev.queue.exchange = worker_exchange(ev.queue.exchange)
        return [
            Consumer(
                channel,
                queues=[ev.queue],
                on_message=partial(self.on_message, ev.event_from_message),
                accept=ev.accept,
                no_ack=True,
            )
        ]

    def on_message(self, prepare, message):
        _type = message.delivery_info["routing_key"]
        if _type.split(".", 1)[0] == "task":
            return None

        try:
            payload = message.payload
        except (DecodeError, ContentDisallowed) as exc:
            logger.error(exc)
            return None
        # The routing key of a fanout delivery is the name of the queue.
        if isinstance(payload, dict):
            _type = payload["type"].replace("-", ".")

        try:
            handler = self.event_handlers[_type]
        except KeyError:
            pass
        else:
            return handler(payload)

        # proto2: hostname in header; proto1: in body
        hostname = message.headers.get("hostname") or payload["hostname"]
        if hostname != self.hostname:
            try:
                _, event = prepare(payload)
                self.update_state(event)
            except (DecodeError, ContentDisallowed, TypeError) as exc:
                logger.error(exc)
        else:
            self.clock.forward()
