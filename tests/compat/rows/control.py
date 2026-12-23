"""Remote control: what is sent, and what a worker answers. Events: what is in them, and what is made of them."""

import threading
import time
from operator import methodcaller
from types import SimpleNamespace

from celery import exceptions
from celery.app.control import Inspect
from celery.contrib.testing.mocks import TaskMessage
from celery.events import Event
from celery.worker import state as worker_state
from celery.worker.request import Request

from . import clean_slate, make_app, once, outcome_of, row, with_app
from .messages import NOW, Names, sent_messages
from .settings import add, register
from .signals import HOSTNAME, ONE_TASK_AT_A_TIME, describe, running_worker

CONTROL = "celery.app.control.Control"
INSPECT = "celery.app.control.Inspect"
STATE = "celery.events.state"
TASK_EVENTS = [
    f"task-{name}" for name in ("sent", "received", "started", "succeeded", "failed", "retried", "revoked", "rejected")
]
WORKER_EVENTS = ["worker-online", "worker-heartbeat", "worker-offline"]
FOR_ONE_WORKER = {
    "revoke": ["the-id"],
    "revoke_by_stamped_headers": [{"stamp": ["value"]}],
    "terminate": ["the-id"],
    "rate_limit": ["tasks.add", "10/m"],
    "time_limit": ["tasks.add"],
    "add_consumer": ["other"],
    "cancel_consumer": ["other"],
    "enable_events": [],
    "disable_events": [],
    "heartbeat": [],
    "pool_restart": [],
    "shutdown": [],
}


@row("messages of app.control", about=[CONTROL, "celery.result.AsyncResult", "celery.result.ResultSet"])
def messages_of_control():
    calls = {
        "broadcast": lambda control: control.broadcast("own", {"x": 1}),
        "broadcast, destination": lambda control: control.broadcast("own", destination=["w1", "w2"]),
        "broadcast, pattern": lambda control: control.broadcast("own", pattern="w*", matcher="glob"),
        "revoke": lambda control: control.revoke("the-id"),
        "revoke, a list": lambda control: control.revoke(["1", "2"], terminate=True, signal="SIGKILL"),
        "revoke_by_stamped_headers": lambda control: control.revoke_by_stamped_headers({"stamp": ["value"]}),
        "terminate": lambda control: control.terminate("the-id"),
        "rate_limit": lambda control: control.rate_limit("tasks.add", "10/m"),
        "time_limit": lambda control: control.time_limit("tasks.add", soft=8, hard=9),
        "add_consumer": lambda control: control.add_consumer("other", "exchange", "topic", "key", {"durable": False}),
        "cancel_consumer": lambda control: control.cancel_consumer("other", destination=["w1"]),
        "enable_events": lambda control: control.enable_events(),
        "disable_events": lambda control: control.disable_events(),
        "heartbeat": lambda control: control.heartbeat(),
        "pool_restart": lambda control: control.pool_restart(["module"], reload=True),
        "shutdown": lambda control: control.shutdown(destination=["w1"]),
        "election": lambda control: control.election("the-id", "topic", "action"),
        "revoke, AsyncResult": lambda control: control.app.AsyncResult("the-id").revoke(terminate=True),
        "revoke_by_stamped_headers, AsyncResult": lambda control: control.app.AsyncResult(
            "the-id"
        ).revoke_by_stamped_headers({"stamp": ["value"]}, terminate=True),
        "revoke, ResultSet": lambda control: control.app.ResultSet([control.app.AsyncResult(i) for i in "ab"]).revoke(),
    }

    for name, args in FOR_ONE_WORKER.items():
        calls[f"{name}, one worker"] = methodcaller(name, *args, destination=["w1"])

    def program(app, call):
        with sent_messages(at=NOW) as sent:
            returned = call(app.control)
        message = sent[0]
        return {
            "returns": describe(returned),
            "body": Names()(message.body),
            "exchange": getattr(message.exchange, "name", message.exchange),
            "messages": len(sent),
        }

    return {name: with_app(lambda app, call=call: program(app, call)) for name, call in calls.items()}


def kinds_of(value):
    """Return the keys of a dict, and the types of the values that are not the same on each computer."""
    if isinstance(value, dict):
        return {key: kinds_of(item) for key, item in value.items()}
    return type(value).__name__


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


@once
def replies_of_a_worker():
    """Ask one worker everything, while it seems to run one task, has reserved another and keeps a third for later."""
    with clean_slate():
        app = make_app(
            worker_send_task_events=False,
            **ONE_TASK_AT_A_TIME,
        )
        task = register(app, add, rate_limit="10/m", time_limit=9)
        with running_worker(app) as worker:
            replies = {
                "inspect": replies_to_inspect(app, worker, task),
                "destination": replies_by_destination(app),
                "control": replies_to_control(app, worker),
            }
        return replies


def make_request(app, task, task_id):
    message = TaskMessage(task.name, id=task_id, args=(1,), kwargs={"y": 2})
    message.delivery_info = {"exchange": "", "routing_key": "compat", "redelivered": False}
    message.properties = {"priority": 3}
    return Request(message, app=app, task=task, hostname=HOSTNAME, eventer=SimpleNamespace(enabled=False))


def replies_to_inspect(app, worker, task):
    later = task.apply_async((1,), {"y": 2}, countdown=1000, task_id="later")
    active, reserved = (make_request(app, task, name) for name in ("active", "reserved"))
    active.time_start, active.worker_pid = 1.5, 99
    ask = app.control.inspect([HOSTNAME], timeout=10)
    wait_until(lambda: ask.scheduled()[HOSTNAME])
    worker_state.reserved_requests.update({active, reserved})
    worker_state.total_count.clear()
    worker_state.task_accepted(active)
    worker_state.revoked.clear()
    worker_state.revoked.add("revoked")
    try:
        found = {
            name: getattr(ask, name)()[HOSTNAME]
            for name in ("active", "reserved", "revoked", "registered", "registered_tasks", "active_queues", "ping")
            if hasattr(ask, name)
        }
        found["active_queues"] = {queue["name"]: queue for queue in found["active_queues"]}
        found["active, safe"] = ask.active(safe=True)[HOSTNAME]
        found["registered, options"] = ask.registered("rate_limit", "time_limit")[HOSTNAME]
        known = ask.query_task("active", "reserved", later.id, "unknown")[HOSTNAME]
        found["query_task"] = {task_id: {place: request} for task_id, (place, request) in known.items()}
        found["query_task, a list"] = sorted(ask.query_task(["active"])[HOSTNAME])
        scheduled = ask.scheduled()[HOSTNAME]
        found["scheduled"] = {
            entry["request"]["id"]: {**entry, "eta": type(entry["eta"]).__name__} for entry in scheduled
        }
        conf = ask.conf()[HOSTNAME]
        found["conf"] = {
            "is set": [
                name in conf for name in ("broker_url", "result_backend", "worker_send_task_events", "timezone")
            ],
            "include": sorted(conf["include"]),
            "task_default_queue": conf["task_default_queue"],
            "with_defaults": ask.conf(with_defaults=True)[HOSTNAME]["task_serializer"],
        }
        found["clock"] = kinds_of(ask.clock()[HOSTNAME])
        found["report"] = kinds_of(ask.report()[HOSTNAME])
        found["memsample"] = type(ask.memsample()[HOSTNAME]).__name__ in {"str", "NoneType"}
        found["hello"] = kinds_of(ask.hello("other@host", revoked={"from the other": 1.0})[HOSTNAME])
        stats = ask.stats()[HOSTNAME]
        found["stats"] = {**kinds_of(stats), "total": stats["total"]}
    finally:
        worker_state.reserved_requests.clear()
        worker_state.active_requests.clear()
    return found


def replies_by_destination(app):
    everyone = {"timeout": 0.05}
    callback = []
    return {
        "one, a list": app.control.inspect([HOSTNAME], timeout=10).ping(),
        "one, a string": outcome_of(app.control.inspect(HOSTNAME, timeout=10).ping),
        "all": app.control.inspect(limit=1, timeout=10).ping(),
        "nobody": app.control.inspect(["nobody@example"], **everyone).ping(),
        "pattern": app.control.inspect(pattern="compat@*", matcher="glob", limit=1, timeout=10).ping(),
        "pattern of others": app.control.inspect(pattern="other@*", matcher="glob", **everyone).ping(),
        "callback": [
            app.control.inspect([HOSTNAME], timeout=10, callback=callback.append).ping(),
            callback,
        ],
        "ping, of app.control": app.control.ping([HOSTNAME], timeout=10),
        "broadcast": app.control.broadcast("ping", destination=[HOSTNAME], reply=True, timeout=10),
        "broadcast, not known": app.control.broadcast(
            "no_such_command", destination=[HOSTNAME], reply=True, **everyone
        ),
    }


def replies_to_control(app, worker):
    def ask(name, *args, **kwargs):
        reply = getattr(app.control, name)(*args, reply=True, destination=[HOSTNAME], timeout=10, **kwargs)
        return reply[0][HOSTNAME]

    task = app.tasks["tasks.add"]
    return {
        "rate_limit": [ask("rate_limit", task.name, "5/m"), task.rate_limit],
        "rate_limit, none": ask("rate_limit", task.name, 0),
        "rate_limit, not a rate": ask("rate_limit", task.name, "many"),
        "rate_limit, unknown task": ask("rate_limit", "unknown", "5/m"),
        "time_limit": [ask("time_limit", task.name, soft=1, hard=2), task.soft_time_limit, task.time_limit],
        "time_limit, unknown task": ask("time_limit", "unknown", soft=1),
        "add_consumer": ask("add_consumer", "other"),
        "add_consumer, twice": ask("add_consumer", "other"),
        "queues": sorted(
            queue["name"] for queue in app.control.inspect([HOSTNAME], timeout=10).active_queues()[HOSTNAME]
        ),
        "cancel_consumer": ask("cancel_consumer", "other"),
        "enable_events": ask("enable_events"),
        "enable_events, twice": ask("enable_events"),
        "disable_events": ask("disable_events"),
        "disable_events, twice": ask("disable_events"),
        "revoke": [ask("revoke", "a-task"), "a-task" in worker_state.revoked],
        "revoke, a list": [ask("revoke", ["task-1"]), "task-1" in worker_state.revoked],
        "terminate": ask("terminate", "a-task"),
        "revoke_by_stamped_headers": ask("revoke_by_stamped_headers", {"stamp": ["value"]}),
        "pool_restart": sorted(ask("pool_restart")),
    }


@row("replies to app.control.inspect()", about=[INSPECT])
def replies_to_inspections():
    return replies_of_a_worker()["inspect"]


@row("replies by destination", about=[INSPECT, CONTROL])
def replies_from_whom():
    return replies_of_a_worker()["destination"]


@row("replies to app.control", about=[CONTROL])
def replies_to_commands():
    return replies_of_a_worker()["control"]


@row("the objects behind remote control", about=[CONTROL, INSPECT])
def control_objects():
    def program(app):
        inspect = app.control.inspect(["w1"], timeout=3, limit=4, pattern="w*", matcher="glob")
        return {
            "inspect": type(inspect).__name__,
            "control": issubclass(type(inspect), Inspect),
            "app": [app.control.app is app, inspect.app is app],
            "mailbox": [app.control.mailbox.namespace, app.control.mailbox.type],
            "Mailbox": app.control.Mailbox.__name__,
            **{name: getattr(inspect, name) for name in ("destination", "timeout", "limit", "pattern", "matcher")},
            "callback": inspect.callback,
            "connection": inspect.connection,
        }

    return {"objects": with_app(program)}


@row("emptying the queues", about=[CONTROL])
def empty_queues():
    def program(app):
        task = register(app, add)

        def after_three_tasks(name):
            for _ in range(3):
                task.delay()
            return [getattr(app.control, name)() for _ in range(2)]

        return {name: after_three_tasks(name) for name in ("purge", "discard_all")}

    return {"memory": with_app(program)}


@once
def events_of_a_worker():
    """Return ``{type: first event of this type}`` for a worker that runs a few tasks."""
    heard = []

    def fail():
        raise KeyError("boom")

    def retry(self):
        if self.request.retries == 0:
            raise self.retry(countdown=0, exc=KeyError("again"))

    def reject():
        raise exceptions.Reject("no", requeue=False)

    with clean_slate():
        app = make_app(
            worker_send_task_events=True,
            task_send_sent_event=True,
            task_track_started=True,
            **ONE_TASK_AT_A_TIME,
        )
        tasks = [register(app, add), register(app, fail), register(app, retry, bind=True)]
        rejecting = register(app, reject, acks_late=True)

        def listen():
            with app.connection_for_read() as connection:
                receiver = app.events.Receiver(connection, handlers={"*": heard.append})
                receiver.capture(limit=None, timeout=10, wakeup=False)

        def types():
            return [event["type"] for event in heard]

        listener = threading.Thread(target=quietly(listen), daemon=True)
        listener.start()
        time.sleep(0.3)
        with running_worker(app, without_heartbeat=False, heartbeat_interval=0.05):
            tasks[0].apply_async((1, 2), task_id="succeeds", root_id="root", parent_id="parent", expires=1000)
            tasks[1].apply_async(task_id="fails")
            tasks[2].apply_async(task_id="is retried")
            rejecting.apply_async(task_id="rejects")
            worker_state.revoked.add("is revoked")
            tasks[0].apply_async(task_id="is revoked")
            wait_until(lambda: {*TASK_EVENTS, *WORKER_EVENTS[:2]} <= {*types()})
        wait_until(lambda: "worker-offline" in types())
    return heard


def quietly(func):
    def run():
        try:
            func()
        except Exception:
            return

    return run


@row("events of a task and of a worker", *TASK_EVENTS, *WORKER_EVENTS)
def events():
    outcome = {}
    for event in sorted(events_of_a_worker(), key=lambda event: str(event.get("uuid"))):
        described = {name: describe_field(name, value) for name, value in event.items()}
        outcome.setdefault(event["type"], {}).setdefault(event.get("uuid", "worker"), described)
    return outcome


def describe_field(name, value):
    varies = {"active", "clock", "expires", "loadavg", "local_received", "pid", "processed", "timestamp", "traceback"}
    if name in varies or name.startswith("sw_"):
        return type(value).__name__
    return "<this process>" if str(value).startswith("gen") else describe(value)


def task_event(kind, at, **fields):
    return Event(f"task-{kind}", uuid="the-id", hostname="w1", timestamp=at, local_received=at, clock=at, **fields)


STORIES = {
    "sent": [("sent", 1)],
    "received": [("sent", 1), ("received", 2)],
    "started": [("received", 2), ("started", 3)],
    "succeeded": [("received", 2), ("started", 3), ("succeeded", 5)],
    "failed": [("received", 2), ("started", 3), ("failed", 5)],
    "retried": [("received", 2), ("started", 3), ("retried", 5)],
    "revoked": [("received", 2), ("revoked", 5)],
    "rejected": [("received", 2), ("rejected", 5)],
    "in the wrong order": [("succeeded", 5), ("started", 3), ("received", 2)],
    "own": [("received", 2), ("own", 5)],
}
FIELDS = {
    "sent": {"queue": "q", "exchange": "", "routing_key": "q"},
    "received": {
        "name": "tasks.add",
        "args": "(1,)",
        "kwargs": "{}",
        "retries": 0,
        "eta": None,
        "expires": None,
        "root_id": "root",
        "parent_id": "parent",
    },
    "started": {"pid": 1},
    "succeeded": {"result": "3", "runtime": 1.5},
    "failed": {"exception": "KeyError()", "traceback": "Traceback"},
    "retried": {"exception": "KeyError()", "traceback": "Traceback"},
    "revoked": {"terminated": True, "signum": 9, "expired": False},
}


def plain_attributes(thing):
    """Return the values of all public attributes of something in the event state, but not what classic does not have."""
    names = (name for name in dir(thing) if not name.startswith("_") and name != "ignored")
    values = {name: getattr(thing, name) for name in names}
    return {name: describe_state(value) for name, value in values.items() if not callable(value)}


def describe_state(value):
    if type(value).__module__ == "celery.events.state":
        return repr(value).partition(" at 0x")[0]
    if isinstance(value, dict):
        return {str(key): describe_state(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [describe_state(item) for item in value]
    return value


@row("a task as the events tell it", about=[f"{STATE}.Task"])
def tasks_of_the_state():
    def program(app, story):
        state = app.events.State()
        for kind, at in story:
            state.event(task_event(kind, at, **FIELDS.get(kind, {})))
        task = state.tasks["the-id"]
        found = {
            **plain_attributes(task),
            "as_dict": sorted(task.as_dict().keys() - {"ignored"}),
            "info": {name: describe_state(value) for name, value in task.info().items()},
            "info, extra": task.info(["state"], ["uuid"]),
            "repr": repr(task),
        }
        task.event("failed", 20, 20, {"exception": "KeyError()"})
        found["event"] = [task.state, task.timestamp, task.exception]
        return found

    return {name: with_app(lambda app, story=story: program(app, story)) for name, story in STORIES.items()}


@row("the state that is made of events", about=[f"{STATE}.State", f"{STATE}.Worker"])
def state_of_events():
    def program(app):
        called = []
        state = app.events.State(callback=lambda state, event: called.append(event["type"]), max_tasks_in_memory=3)
        state.on_node_join = lambda worker: called.append(f"{worker.hostname} joins")
        state.on_node_leave = lambda worker: called.append(f"{worker.hostname} leaves")
        now = time.time()
        fields = {"local_received": now, "timestamp": now, "pid": 7}
        online = {"freq": 2, "active": 1, "processed": 5, "loadavg": [1, 2, 3], "sw_ident": "i", "sw_sys": "s"}
        for clock, hostname in enumerate(("w1", "w2"), 1):
            state.event(Event("worker-online", hostname=hostname, clock=clock, **fields, **online, sw_ver="v"))
        for number in range(4):
            event = task_event("received", number, **FIELDS["received"])
            state.event(
                {**event, "uuid": f"task-{number}", "name": f"tasks.{number % 2}", "hostname": f"w{number % 2 + 1}"}
            )
        worker, leaving = state.workers["w1"], state.workers["w2"]
        about_a_worker = {
            name: value
            if name not in {"heartbeats", "heartbeat_expires", "id", "local_received", "timestamp"}
            else type(value).__name__
            for name, value in plain_attributes(worker).items()
        }
        state.event(Event("worker-offline", hostname="w2", clock=9, **fields))
        found = {
            "worker": about_a_worker,
            "repr": [repr(state), repr(worker)],
            "event_count": state.event_count,
            "task_count": state.task_count,
            "tasks": list(state.tasks),
            "workers": sorted(state.workers),
            "alive_workers": [worker.hostname for worker in state.alive_workers()],
            "alive": [worker.alive, leaving.alive],
            "status_string": [worker.status_string, leaving.status_string],
            "task_types": state.task_types(),
            "itertasks": [uuid for uuid, _ in state.itertasks(limit=2)],
            "tasks_by_time": [uuid for uuid, _ in state.tasks_by_time()],
            "tasks_by_time, limit": [uuid for uuid, _ in state.tasks_by_time(limit=2)],
            "tasks_by_type": [uuid for uuid, _ in state.tasks_by_type("tasks.1")],
            "tasks_by_worker": [uuid for uuid, _ in state.tasks_by_worker("w1")],
            "tasks_by_worker, limit": [uuid for uuid, _ in state.tasks_by_worker("w1", limit=1)],
            "rebuild_taskheap": [state.rebuild_taskheap(), len(list(state.tasks_by_time()))],
            "get_or_create_task": [state.get_or_create_task(name)[1] for name in ("task-3", "new")],
            "get_or_create_worker": [state.get_or_create_worker(name)[1] for name in ("w1", "new")],
            "handlers": sorted(state.handlers),
            "max_tasks_in_memory": state.max_tasks_in_memory,
            "max_workers_in_memory": state.max_workers_in_memory,
            "heap_multiplier": state.heap_multiplier,
            "freeze_while": state.freeze_while(lambda: 5),
            "event_callback, on_node_join, on_node_leave": called,
        }
        found["Task, Worker"] = [state.Task.__name__, state.Worker.__name__]
        found["update"] = [worker.update({"active": 4}, freq=9), worker.active, worker.freq]
        found["clear_tasks"] = [
            [state.clear_tasks(ready), len(state.tasks), len(state.workers)] for ready in (True, False)
        ]
        state.clear()
        found["clear"] = [len(state.tasks), len(state.workers), state.event_count]
        found["event"] = [type(item).__name__ for item in state.event(dict(task_event("sent", 13)))[0]]
        return found

    return {"a state": with_app(program)}
