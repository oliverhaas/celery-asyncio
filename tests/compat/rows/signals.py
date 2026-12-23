"""When each signal is sent, in which order, and with which arguments."""

import logging
import pickle
import time
import uuid
from contextlib import contextmanager
from functools import wraps
from inspect import isawaitable
from types import SimpleNamespace

import pytest
from celery import exceptions, signals
from celery.app import trace
from celery.app.log import Logging
from celery.app.trace import trace_task
from celery.apps import worker as worker_program
from celery.contrib.testing.mocks import TaskMessage
from celery.contrib.testing.worker import TestWorkController, start_worker
from celery.utils.dispatch import Signal
from celery.worker import state
from celery.worker.heartbeat import Heart
from celery.worker.request import Request
from kombu import Connection

from ..surface import class_name, value_text
from . import OURS, clean_slate, make_app, once, row

HOSTNAME = "compat@example"
SIGNALS = {name: signal for name, signal in vars(signals).items() if isinstance(signal, Signal)}
PUBLISHING = ("before_task_publish", "after_task_publish")
RECEIVING = ("task_received", "task_revoked", "task_unknown", "task_rejected")
RUNNING = ("task_prerun", "task_retry", "task_success", "task_failure", "task_internal_error", "task_postrun")
WORKER = (
    "celeryd_init",
    "worker_init",
    "celeryd_after_setup",
    "worker_ready",
    "worker_shutdown",
)
POOL = ("worker_process_init", "worker_process_shutdown")
OTHER_POOLS = (
    "eventlet_pool_apply",
    "eventlet_pool_postshutdown",
    "eventlet_pool_preshutdown",
    "eventlet_pool_started",
    "worker_before_create_process",
)
ONE_TASK_AT_A_TIME = {"worker_loop_workers": 1, "worker_loop_concurrency": 1, "worker_sync_workers": 1} if OURS else {}


def describe(value, task_id=None):
    """Return a text for a signal argument that is the same in every run."""
    if task_id is not None and value == task_id:
        return "<the task id>"
    if isinstance(value, BaseException):
        return f"{class_name(type(value))}({', '.join(value_text(arg) for arg in value.args)})"
    if hasattr(value, "request_stack"):
        return f"<task {value.name}>"
    if isinstance(value, dict) and value:
        return f"dict with {', '.join(sorted(map(str, value)))}"
    if isinstance(value, float):
        return "<float>"
    return value_text(value)


class Listener:
    """Note every signal with its arguments."""

    def __init__(self, names):
        self.names = names
        self.heard = []

    def __enter__(self):
        self.receivers = {name: self.receiver(name) for name in self.names if name in SIGNALS}
        for name, receiver in self.receivers.items():
            SIGNALS[name].connect(receiver, weak=False)
        return self

    def __exit__(self, *exc_info):
        for name, receiver in self.receivers.items():
            SIGNALS[name].disconnect(receiver)

    def receiver(self, name):
        def receive(sender=None, signal=None, **arguments):
            self.heard.append((name, {"sender": sender, **arguments}))

        return receive

    def order(self, names):
        return [name for name, _ in self.heard if name in names]

    def arguments(self, task_id=None):
        """Return the arguments of the first signal of each name."""
        first = {}
        for name, arguments in self.heard:
            first.setdefault(name, {key: describe(value, task_id) for key, value in arguments.items()})
        return first

    def wait_for(self, name, times=1):
        deadline = time.monotonic() + 10
        while len(self.order([name])) < times:
            assert time.monotonic() < deadline, f"no {name}, only {[name for name, _ in self.heard]}"
            time.sleep(0.005)


class SignallingWorker(TestWorkController, worker_program.Worker):
    """The worker of `celery worker`, without the parts that only the main thread of a process can do."""

    def on_consumer_ready(self, consumer):
        worker_program.Worker.on_consumer_ready(self, consumer)
        TestWorkController.on_consumer_ready(self, consumer)

    def install_platform_tweaks(self, worker):
        pass


@contextmanager
def as_from_a_pool_process():
    """Pickle the errors of tasks in classic Celery: its default pool does, the pool used here does not."""
    if OURS:
        yield
        return
    with pytest.MonkeyPatch.context() as patch:
        make = trace.ExceptionInfo
        patch.setattr(trace, "ExceptionInfo", lambda *args, **kwargs: pickle.loads(pickle.dumps(make(*args, **kwargs))))
        yield


@contextmanager
def without_long_waits():
    """Shorten how long a worker waits for an idle broker, or each stop of a worker takes seconds."""
    drain_events = Connection.drain_events

    def drain_events_shortly(self, timeout=None):
        return drain_events(self, timeout=0.05 if timeout is None else min(timeout, 0.05))

    with pytest.MonkeyPatch.context() as change:
        change.setattr(Connection, "drain_events", drain_events_shortly)
        if OURS:
            change.setattr("celery.worker.loops._CHANNEL_DRAIN_TIMEOUT", 0.05)
            change.setattr("celery.concurrency.aio._CLEANUP_GRACE", 0.05)
        yield


@contextmanager
def running_worker(app, **options):
    app.conf.task_default_queue = "compat"
    app.conf.broker_transport_options = {"polling_interval": 0.01}
    given = {"pool": "asyncio" if OURS else "solo", "hostname": HOSTNAME, "loglevel": "CRITICAL", **options}
    state.should_stop = state.should_terminate = None
    with (
        without_long_waits(),
        as_from_a_pool_process(),
        start_worker(
            app,
            perform_ping_check=False,
            WorkController=SignallingWorker,
            quiet=True,
            redirect_stdouts=False,
            **given,
        ) as worker,
    ):
        yield worker
    state.should_stop = state.should_terminate = None


def bodies(app):
    """Return ``{kind of body: tasks}``; classic Celery runs ordinary functions for both kinds."""

    def add(x, y):
        return x + y

    def fail():
        raise ValueError("boom")

    def retry(self):
        if self.request.retries == 0:
            raise self.retry(countdown=0)
        return "done"

    def ignore():
        raise exceptions.Ignore

    def reject():
        raise exceptions.Reject("no", requeue=False)

    options = {"retry": {"bind": True}, "reject": {"acks_late": True}}
    functions = {func.__name__: func for func in (add, fail, retry, ignore, reject)}
    return {
        kind: SimpleNamespace(
            **{
                name: app.task(
                    asynchronous(func) if kind == "async body" and OURS else func,
                    name=name + suffix,
                    **options.get(name, {}),
                )
                for name, func in functions.items()
            },
        )
        for kind, suffix in (("sync body", ""), ("async body", "_async"))
    }


def asynchronous(func):
    """Return an ``async def`` function that does the same, and waits for what ``func`` returns if it has to."""

    @wraps(func)
    async def run(*args, **kwargs):
        result = func(*args, **kwargs)
        return await result if isawaitable(result) else result

    return run


@once
def life_of_a_worker():
    """Run a task of each kind in one worker, and return what was heard: ``{situation: {kind of body: outcome}}``.

    The worker is told to shut down at the end, since a cold shutdown sends no worker_shutdown.
    """
    heard = {}
    with clean_slate(), Listener(WORKER + POOL) as starting_and_stopping:
        app = make_app(**ONE_TASK_AT_A_TIME)
        tasks_of = bodies(app)
        with running_worker(app):
            for kind, tasks in tasks_of.items():
                for situation, (send, last, times) in situations(app, tasks).items():
                    task_id = uuid.uuid4().hex
                    has_a_body = situation != "cannot be read"
                    names = PUBLISHING + RECEIVING + RUNNING if has_a_body else RECEIVING
                    with Listener(names) as listener:
                        send(task_id)
                        listener.wait_for(last, times)
                    outcome = {
                        "publishing": listener.order(PUBLISHING),
                        "receiving": listener.order(RECEIVING),
                        "running": listener.order(RUNNING),
                        **listener.arguments(task_id),
                    }
                    heard.setdefault(situation, {})[kind] = without_suffix(outcome)
            app.control.shutdown()
            starting_and_stopping.wait_for("worker_shutdown")
    heard["worker"] = starting_and_stopping
    return heard


def without_suffix(outcome):
    """Give the async tasks the names of the sync ones."""
    if isinstance(outcome, dict):
        return {key: without_suffix(value) for key, value in outcome.items()}
    if isinstance(outcome, list):
        return outcome
    return outcome.replace("_async", "")


def situations(app, tasks):
    """Return ``{situation: (function that sends a task, last signal of it, how often)}``."""

    def send_revoked(task_id):
        state.revoked.add(task_id)
        tasks.add.apply_async((1, 2), task_id=task_id)

    def send_malformed(task_id):
        with pytest.MonkeyPatch.context() as patch:
            message = app.amqp.create_task_message(task_id, "malformed")._replace(headers={}, body={"foo": 1})
            patch.setattr(app.amqp, "create_task_message", lambda *args, **kwargs: message)
            app.send_task("malformed", task_id=task_id)

    return {
        "succeeds": (lambda i: tasks.add.apply_async((1, 2), task_id=i), "task_postrun", 1),
        "fails": (lambda i: tasks.fail.apply_async(task_id=i), "task_postrun", 1),
        "is retried once": (lambda i: tasks.retry.apply_async(task_id=i), "task_postrun", 2),
        "raises Ignore": (lambda i: tasks.ignore.apply_async(task_id=i), "task_postrun", 1),
        "raises Reject": (lambda i: tasks.reject.apply_async(task_id=i), "task_failure", 1),
        "is revoked": (send_revoked, "task_revoked", 1),
        "has expired": (lambda i: tasks.add.apply_async((1, 2), task_id=i, expires=-5), "task_revoked", 1),
        "is not known": (lambda i: app.send_task("nowhere", (1,), task_id=i), "task_unknown", 1),
        "cannot be read": (send_malformed, "task_rejected", 1),
    }


SITUATIONS = {
    "succeeds": (*PUBLISHING, "task_received", "task_prerun", "task_success", "task_postrun"),
    "fails": ("task_failure",),
    "is retried once": ("task_retry",),
    "raises Ignore": (),
    "raises Reject": (),
    "is revoked": ("task_revoked",),
    "has expired": ("task_revoked",),
    "is not known": ("task_unknown",),
    "cannot be read": ("task_rejected",),
}
for name, covered in SITUATIONS.items():
    row(f"signals of a task that {name}", *covered)(lambda name=name: life_of_a_worker()[name])


@row("signals of a worker that starts and stops", *WORKER)
def start_and_stop():
    listener = life_of_a_worker()["worker"]
    return {"worker": {"order": listener.order(WORKER), **{name: listener.arguments()[name] for name in WORKER}}}


@row("signals of a pool process that starts and stops", *POOL)
def start_and_stop_a_pool_process():
    if OURS:
        listener = life_of_a_worker()["worker"]
    else:
        from celery.concurrency import prefork

        with Listener(POOL) as listener:
            prefork.process_initializer(make_app(), HOSTNAME)
            prefork.process_destructor(4321, 0)
    arguments = {name: listener.arguments()[name] for name in POOL}
    arguments["worker_process_shutdown"]["pid"] = "<the pid>"
    return {"pool process": {"order": listener.order(POOL), **arguments}}


@row("signal when the worker is told to stop", "worker_shutting_down")
def tell_the_worker_to_stop():
    handlers, outcome = {}, {}
    worker = SimpleNamespace(hostname=HOSTNAME)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(worker_program.platforms, "signals", handlers)
        patch.setattr(worker_program, "safe_say", lambda *args: None)
        patch.setattr(state, "should_stop", None)
        worker_program.install_worker_term_handler(worker)
        with Listener(["worker_shutting_down"]) as listener:
            handlers["SIGTERM"]()
        outcome["SIGTERM"] = listener.arguments()
    return outcome


@row("signals of an eager task", "task_prerun", "task_postrun")
def run_eagerly():
    app = make_app()
    outcome = {}
    for kind, tasks in bodies(app).items():
        with Listener(RUNNING) as listener:
            tasks.add.apply((1, 2), task_id="eager")
            tasks.fail.apply(task_id="eager")
        outcome[kind] = without_suffix({"order": listener.order(RUNNING), **listener.arguments("eager")})
    return outcome


@row("signal of a task that runs into its hard time limit", "task_failure")
def hard_time_limit():
    app = make_app()
    task = bodies(app)["sync body"].add
    request = Request(TaskMessage(task.name, id="late", args=(1, 2)), app=app, task=task, hostname=HOSTNAME)
    with Listener(RUNNING) as listener:
        request.on_timeout(soft=False, timeout=3)
    return {"timeout": listener.arguments("late")}


@row("signal of an error in Celery itself", "task_internal_error")
def internal_error():
    app = make_app()
    task = bodies(app)["sync body"].add
    with pytest.MonkeyPatch.context() as patch, Listener(["task_internal_error"]) as listener:
        patch.setattr(app.loader, "on_task_init", lambda *args: 1 / 0)
        trace_task(task, "broken", (1, 2), {}, request={}, app=app)
    return {"error": listener.arguments("broken")}


@row("signal of a heartbeat", "heartbeat_sent")
def heartbeat():
    timer = SimpleNamespace(call_repeatedly=lambda *args: None)
    eventer = SimpleNamespace(on_enabled=set(), on_disabled=set(), enabled=True, send=lambda *args, **fields: None)
    with Listener(["heartbeat_sent"]) as listener:
        Heart(timer, eventer).start()
    return {"start": {"order": listener.order(["heartbeat_sent"]), **listener.arguments()}}


@row("signals of celery beat", "beat_init", "beat_embedded_init")
def beat():
    outcome = {}
    for case, embedded in (("celery beat", False), ("celery worker --beat", True)):
        service = (
            make_app(beat_scheduler="celery.beat:Scheduler")
            .Beat(quiet=True)
            .Service(
                make_app(),
                scheduler_cls="celery.beat:Scheduler",
            )
        )
        with Listener(["beat_init", "beat_embedded_init"]) as listener:
            service.stop()
            service.start(embedded_process=embedded)
        outcome[case] = {"order": [name for name, _ in listener.heard], **listener.arguments()}
    return outcome


@row("signal when the task modules are imported", "import_modules")
def import_modules():
    app = make_app()
    with Listener(["import_modules"]) as listener:
        app.loader.import_default_modules()
    return {"import": listener.arguments()}


@row("signals of the logging setup", "setup_logging", "after_setup_logger", "after_setup_task_logger")
def logging_setup():
    outcome = {}
    names = ["setup_logging", "after_setup_logger", "after_setup_task_logger"]
    for case, listen_to in (("no receiver of setup_logging", names[1:]), ("a receiver of setup_logging", names)):
        with clean_slate(), Listener(listen_to) as listener:
            Logging._setup = False
            app = make_app()
            app.log.setup(loglevel=logging.INFO, colorize=False)
            outcome[case] = {"order": [name for name, _ in listener.heard], **listener.arguments()}
    return outcome


@row("signals of the pools of classic Celery, sent by hand", *OTHER_POOLS)
def signals_of_other_pools():
    with Listener(OTHER_POOLS) as listener:
        for name in OTHER_POOLS:
            SIGNALS[name].send(sender="a pool")
    return {"sent": listener.arguments()}
