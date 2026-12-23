"""What the settings of the worker do."""

import asyncio
import io
import logging
import os
import re
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from celery import exceptions, platforms
from celery.app.log import Logging
from celery.app.trace import ExceptionInfo, build_tracer
from celery.apps import worker as worker_program
from celery.bootsteps import RUN
from celery.concurrency.base import BasePool
from celery.contrib.testing.mocks import TaskMessage
from celery.utils.log import get_task_logger
from celery.worker import components, control, state, worker
from celery.worker.consumer.consumer import Consumer
from celery.worker.consumer.tasks import Tasks
from celery.worker.request import Request

from ..surface import class_name
from . import OURS, effect, make_app, outcome_of, row, settle, with_app
from .settings import add, nothing, register

HOSTNAME = "compat@example"


def create_worker(app, **options):
    return app.Worker(hostname=HOSTNAME, quiet=True, loglevel="CRITICAL", **options)


def create_consumer(app, **options):
    """Return the consumer that a worker of this app builds, with stand-ins for the parts before it."""
    controller = create_worker(app, **options)
    controller.pool = Mock(num_processes=2)
    controller.timer = controller.hub = controller.semaphore = Mock()
    return components.Consumer(controller).create(controller)


def slots(count):
    """Name the default concurrency, which depends on the machine or on the pool."""
    return "one per CPU" if count in {os.cpu_count(), os.process_cpu_count()} else count


class RecordingPool(BasePool):
    """Keep what the worker passes to its pool."""

    def __init__(self, limit=None, **options):
        super().__init__(limit)
        self.given = {"slots": slots(limit), **options}


def options_of_the_pool(app, *names):
    controller = create_worker(app, pool=RecordingPool)
    given = components.Pool(controller).create(controller).given
    return {name: given[name] for name in names}


@effect("options of the pool", worker_concurrency=[3, "auto"])
def slots_of_the_pool(app):
    return options_of_the_pool(app, "slots")


@effect("options of the pool", task_time_limit=[9], task_soft_time_limit=[8])
def time_limits_of_the_pool(app):
    return options_of_the_pool(app, "timeout", "soft_timeout")


@effect("options of the pool", worker_max_tasks_per_child=[5], worker_max_memory_per_child=[1234])
def limits_of_a_pool_process(app):
    return options_of_the_pool(app, "maxtasksperchild", "max_memory_per_child")


@effect("class of the pool", worker_pool=["solo", "prefork", "threads", "celery.concurrency.solo:TaskPool"])
def class_of_the_pool(app):
    return create_worker(app).pool_cls.__module__


@effect("file with the revoked tasks", worker_state_db=["compat-state"])
def state_of_the_worker(app):
    files = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(components.atexit, "register", Mock())
        patch.setattr(state, "Persistent", lambda state, filename, clock: files.append(filename) or Mock())
        create_worker(app)
    return files


@effect("queues of the worker", worker_direct=[True])
def queues_of_the_worker(app):
    create_worker(app)
    return sorted(app.amqp.queues.consume_from)


@effect("class of the consumer", worker_consumer=["compat_consumer:OwnConsumer"])
def class_of_the_consumer(app):
    class OwnConsumer(Consumer):
        pass

    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, "compat_consumer", SimpleNamespace(OwnConsumer=OwnConsumer))
        return type(create_consumer(app)).__name__


@effect("messages that a worker with two slots reserves", worker_prefetch_multiplier=[0, 1, 2])
def prefetch_count(app):
    return create_consumer(app, concurrency=2).initial_prefetch_count


@effect("messages that a worker with eight slots and three waiting tasks reserves", worker_eta_task_limit=[10, 20])
def prefetch_count_with_waiting_tasks(app):
    consumer = create_consumer(app, concurrency=2)
    consumer.connection = Mock()
    app.amqp.TaskConsumer = lambda *args, **kwargs: Mock(qos=lambda **options: nothing() if OURS else None)
    settle(Tasks(consumer).start(consumer))
    return consumer.qos.increment_eventually(3)


@effect("heartbeat of the connection", broker_heartbeat=[0, 33], broker_heartbeat_checkrate=[5])
def heartbeat(app):
    consumer = create_consumer(app)
    return {"seconds": consumer.amqheartbeat, "checks per interval": consumer.amqheartbeat_rate}


@effect("steps of the consumer", worker_enable_remote_control=[False], worker_send_task_events=[True])
def steps_of_the_consumer(app):
    steps = {step.name.rpartition(".")[2]: step for step in create_consumer(app).steps}
    return {"remote control": "Control" in steps, "task events": "Events" in steps and steps["Events"].groups is None}


@effect(
    "strategy for a task with a rate limit",
    given={"task_default_rate_limit": "1/h"},
    worker_disable_rate_limits=[True],
)
def rate_limits(app):
    task = register(app, add)
    consumer = create_consumer(app)
    consumer._limit_task = Mock()
    consumer.qos = Mock()
    handle = consumer.on_task_request = Mock()
    strategy = task.start_strategy(app, consumer)
    message = TaskMessage(task.name, id="1", args=(1, 2))
    settle(strategy(message, None, Mock(), Mock(), []))
    return {"rate limit": consumer._limit_task.called, "runs at once": handle.called}


class Connection:
    """Note how the consumer connects."""

    alt = None

    def __init__(self):
        self.calls = []

    def connect(self):
        return self.note("one attempt")

    def ensure_connection(self, handler, max_retries, callback=None, **options):
        return self.note(f"up to {max_retries} retries")

    def note(self, call):
        self.calls.append(call)
        return nothing() if OURS else None


@effect(
    "attempts to connect",
    broker_connection_max_retries=[7],
    broker_connection_retry=[False],
    broker_connection_retry_on_startup=[False, True],
)
def attempts_to_connect(app):
    consumer, connection = create_consumer(app), Connection()
    settle(consumer.ensure_connected(connection))
    settle(consumer.ensure_connected(connection))
    return dict(zip(("at the start", "later"), connection.calls, strict=True))


@effect("reaction of the consumer to an error", broker_connection_retry=[False], broker_channel_error_retry=[True])
def reaction_to_an_error(app):
    outcome = {}
    for error in (ConnectionError, KeyError):
        consumer = create_consumer(app)
        consumer.connection = consumer.hub = consumer.timer = None
        consumer.connection_errors, consumer.channel_errors = (ConnectionError,), (KeyError,)

        def fail(consumer, error=error):
            raise error

        def restart(consumer):
            consumer.blueprint.state = consumer.blueprint.shutdown_state
            return nothing() if OURS else None

        consumer.blueprint = SimpleNamespace(state=0, shutdown_state=3, start=fail, restart=restart)
        try:
            settle(consumer.start())
            outcome[error.__name__] = "restarts"
        except (Exception, exceptions.WorkerShutdown) as exc:
            outcome[error.__name__] = f"raises {class_name(type(exc))}"
    return outcome


def create_request(app, task, eventer=None, **headers):
    calls = []
    request = Request(
        TaskMessage(task.name, id="1", args=(1, 2), **headers),
        app=app,
        task=task,
        hostname=HOSTNAME,
        eventer=eventer,
        on_ack=lambda *args, **options: calls.append("ack"),
        on_reject=lambda logger, errors, requeue: calls.append("reject and requeue" if requeue else "reject"),
    )
    return request, calls


@effect(
    "after a lost connection",
    given={"task_acks_late": True},
    worker_cancel_long_running_tasks_on_connection_loss=[True],
    worker_enable_prefetch_count_reduction=[False],
)
def lost_connection(app):
    request, _ = create_request(app, register(app, add))
    request.cancel = Mock()
    consumer = create_consumer(app, concurrency=2)
    consumer.connection = Mock()
    state.active_requests.add(request)
    try:
        settle(consumer.on_connection_error_after_connected(ConnectionError()))
    finally:
        state.active_requests.discard(request)
    return {"cancels the task": request.cancel.called, "prefetch count": consumer.initial_prefetch_count}


def exception_info(exc):
    try:
        raise exc
    except Exception:
        return ExceptionInfo()


ENDINGS = {
    "starts": lambda request: None,
    "succeeds": lambda request: request.on_success((False, "3", 0.1)),
    "fails": lambda request: request.on_failure(exception_info(ValueError("boom"))),
    "takes too long": lambda request: request.on_timeout(soft=False, timeout=3),
    "loses its worker": lambda request: request.on_failure(exception_info(exceptions.WorkerLostError("gone"))),
}


@effect(
    "message of a task",
    task_acks_late=[True],
)
@effect(
    "message of a task that is acknowledged late",
    given={"task_acks_late": True},
    task_acks_on_failure=[False],
    task_acks_on_failure_or_timeout=[False],
    task_acks_on_timeout=[False],
    task_reject_on_worker_lost=[True],
    task_retry_on_worker_lost=[True],
)
def acknowledgement(app):
    task = register(app, add)
    outcome = {}
    for case, finish in ENDINGS.items():
        request, calls = create_request(app, task)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(type(task), "apply_async", lambda *args, **options: calls.append("send again"), raising=False)
            settle(request.on_accepted(1, time.monotonic()))
            settle(finish(request))
        outcome[case] = calls
    return outcome


@row("events of a Request that a user makes")
def events_of_a_request():
    """A worker derives a class from Request with an on_success of its own, so its events do not show this one."""

    def events_of(app, finish):
        sent = []
        eventer = SimpleNamespace(enabled=True, send=lambda kind, **fields: sent.append([kind, sorted(fields)]))
        request, _ = create_request(app, register(app, add), eventer)
        settle(finish(request))
        return sent

    retry = exceptions.Retry(exc=ValueError("boom"))
    endings = {**ENDINGS, "is tried again": lambda request: request.on_retry(exception_info(retry))}
    return {case: with_app(lambda app, finish=finish: events_of(app, finish)) for case, finish in endings.items()}


@effect(
    "a message that comes a second time",
    given={"task_acks_late": True},
    worker_deduplicate_successful_tasks=[True],
)
def deduplicate(app):
    runs = []

    def count():
        runs.append(1)

    task = register(app, count)
    for redelivered in (False, True):
        request = {"id": "1", "delivery_info": {"redelivered": redelivered}}
        settle(build_tracer(task.name, task, app=app)("1", (), {}, request))
    return {"runs": len(runs)}


@row("worker of the user root")
def privileges():
    """It refuses pickle, which would let everyone who can send a message run programs as root."""

    def check(accepted, forced=False):
        with pytest.MonkeyPatch.context() as patch:
            for name in ("getuid", "geteuid", "getgid", "getegid"):
                patch.setattr(os, name, lambda: 0)
            if not forced:
                patch.delenv("C_FORCE_ROOT")
            return outcome_of(platforms.check_privileges, accepted)

    return {
        "json": check({"json"}),
        "pickle": check({"json", "pickle"}),
        "pickle, by its content type": check({"application/x-python-serialize"}),
        "application/group-python-serialize": check({"application/group-python-serialize"}),
        "pickle, C_FORCE_ROOT": check({"pickle"}, forced=True),
    }


@effect("remote control command pool_restart", worker_pool_restarts=[True])
def pool_restart(app):
    return control.pool_restart(SimpleNamespace(app=app, consumer=Mock()))


@effect("wait before a cold shutdown", worker_soft_shutdown_timeout=[0.01])
@effect(
    "wait before a cold shutdown",
    given={"worker_soft_shutdown_timeout": 0.01},
    worker_enable_soft_shutdown_on_idle=[True],
)
def soft_shutdown(app):
    request, _ = create_request(app, register(app, add))
    outcome = {}
    for case, active in (("idle", ()), ("with an active task", (request,))):
        sleep = Mock(side_effect=lambda seconds: nothing() if OURS else None)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(state, "active_requests", active)
            if OURS:
                patch.setattr(worker, "asyncio", SimpleNamespace(sleep=sleep))
            else:
                patch.setattr(worker, "sleep", sleep)
            settle(worker.WorkController.wait_for_soft_shutdown(SimpleNamespace(app=app, consumer=Mock())))
        outcome[case] = "waits" if sleep.called else "does not wait"
    return outcome


@row("worker_soft_shutdown_timeout, shutdown that waits")
def shutdown_that_waits():
    outcome = {}
    for signal in ("SIGTERM", "SIGQUIT"):
        calls = []

        def call(name, calls=calls):
            calls.append(name)
            return nothing() if OURS else None

        controller = Mock(
            app=make_app(worker_soft_shutdown_timeout=1),
            blueprint=SimpleNamespace(state=RUN),
            signal_consumer_close=lambda call=call: call("close"),
            wait_for_soft_shutdown=lambda call=call: call("wait"),
            wait_for_warm_shutdown=lambda call=call: call("wait for all tasks"),
            _shutdown=lambda warm, call=call: call("stop"),
        )

        async def shut_down_cold(controller=controller):
            worker_program.on_cold_shutdown(controller)
            await asyncio.sleep(0)
            await controller.soft_shutdown

        with pytest.MonkeyPatch.context() as patch:
            for name in ("safe_say", "install_worker_term_hard_handler"):
                patch.setattr(worker_program, name, Mock())
            if signal == "SIGTERM":
                settle(worker.WorkController.stop(controller))
            elif OURS:
                settle(shut_down_cold())
            else:
                worker_program.on_cold_shutdown(controller)
        outcome[signal] = "waits" if "wait" in calls else "does not wait"
    return outcome


class Terminal(io.StringIO):
    """A log file that can show colours."""

    def isatty(self):
        return True


@effect(
    "lines in the log",
    worker_log_datefmt=["at %H"],
    worker_log_format=["own %(message)s"],
    worker_task_log_datefmt=["at %H"],
    worker_task_log_format=["own %(task_name)s %(message)s"],
)
def lines_in_the_log(app):
    Logging._setup = False
    log = Terminal()
    app.log.setup(loglevel=logging.INFO, logfile=log)
    logging.getLogger("compat").error("text")
    app.log.setup_task_loggers(loglevel=logging.INFO, logfile=log)
    get_task_logger("compat.task").error("text")
    return [re.sub(r"(?<!\[)\d", "0", line) for line in log.getvalue().splitlines()]


@effect("lines in the log on a terminal", worker_log_color=[False, True])
def colours_in_the_log(app):
    Logging._setup = False
    sys.stderr = log = Terminal()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "__stderr__", log)
        app.log.setup(loglevel=logging.INFO)
        logging.getLogger("compat").error("text")
    return {"colours": "\x1b[" in log.getvalue()}


@effect("handlers of the root logger", worker_hijack_root_logger=[False])
def handlers_of_the_root_logger(app):
    own = logging.NullHandler()
    logging.getLogger().handlers[:] = [own]
    Logging._setup = False
    app.log.setup(loglevel=logging.INFO, logfile=io.StringIO())
    return {"keeps the handler of the program": own in logging.getLogger().handlers}


@effect("output of print()", worker_redirect_stdouts=[False], worker_redirect_stdouts_level=["INFO"])
def output_of_print(app):
    controller = create_worker(app)
    controller.install_platform_tweaks = controller.set_process_status = lambda *args: None
    app.log.redirect_stdouts = Mock()
    settle(controller.on_start())
    return [f"to the log as {call.args[0]}" for call in app.log.redirect_stdouts.call_args_list]
