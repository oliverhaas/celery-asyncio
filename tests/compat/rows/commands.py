"""What the commands and their options do.

Nothing is started: a worker and a beat are built and then kept, and what leaves the process is written down.
"""

import contextlib
import importlib
import os
import re
import shlex
import sys
import time
from datetime import datetime
from functools import partial, partialmethod
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import click
import pytest
from celery import VERSION_BANNER, Celery, _state
from celery.app.control import Control
from celery.apps.beat import Beat
from celery.apps.worker import Worker
from celery.backends import base as backends
from celery.bin.celery import celery as program
from celery.worker import components, state
from celery.worker.consumer.gossip import Gossip
from celery.worker.consumer.mingle import Mingle
from click.testing import CliRunner

from ..surface import class_name
from . import NOT_GIVEN, OURS, clean_slate, make_app, row, settle
from .settings import add, register
from .signals import Listener

PROJECT = "compat_project"
VARIABLE = re.compile(r"[A-Z_]+=")


class Outcome:
    """What one command line left behind."""

    def __init__(self, app):
        self.app = app
        self.worker = None
        self.beat = None
        self.calls = {}

    def called(self, name, returns=None):
        """Return a function that notes its arguments and then returns ``returns``."""

        def note(*args, **kwargs):
            self.calls[name] = {**{str(number): arg for number, arg in enumerate(args)}, **kwargs}
            return returns

        return note


def answer(self, command, arguments=None, destination=None, callback=None, timeout=1.0, **_):
    """Stand in for Control.broadcast: one worker answers."""
    reply = {"w1@example": {"ok": "pong"}}
    if callback:
        callback(reply)
    self.app.sent_to_workers = {
        "command": command,
        "arguments": arguments or {},
        "destination": destination,
        "timeout": timeout,
    }
    return [reply]


def discard_self(self, function, *args, **kwargs):
    return function(*args, **kwargs)


async def done():
    """Stand in for the coroutine that Worker.start() is here."""


@contextlib.contextmanager
def nothing_starts(outcome):
    def keep(name, returns=None):
        return lambda self: setattr(outcome, name, self) or (returns and returns())

    sent = SimpleNamespace(id="the task id")
    worker_command, beat_command = map(importlib.import_module, ("celery.bin.worker", "celery.bin.beat"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Worker, "start", keep("worker", returns=OURS and done))
        patch.setattr(Beat, "run", keep("beat"))
        patch.setattr(Control, "broadcast", answer)
        patch.setattr(components.atexit, "register", Mock())
        patch.setattr(state, "Persistent", Mock())
        patch.setattr(Gossip, "compatible_transport", lambda self, app: True)
        patch.setattr(Mingle, "compatible_transport", lambda self, app: True)
        patch.setattr(os, "chdir", outcome.called("chdir"))
        patch.setattr(worker_command, "detach", outcome.called("detach"))
        patch.setattr(worker_command, "maybe_drop_privileges", outcome.called("privileges"))
        patch.setattr(beat_command, "maybe_drop_privileges", outcome.called("privileges"))
        patch.setattr(beat_command, "detached", outcome.called("detached", contextlib.nullcontext()))
        patch.setattr(Celery, "send_task", partialmethod(discard_self, outcome.called("send_task", sent)))
        yield patch


@contextlib.contextmanager
def running(line, app=None, **typed):
    """Run ``VARIABLE=value celery ...`` in this process, and keep its environment for the block."""
    words = shlex.split(line)
    arguments = [word for word in words if not VARIABLE.match(word)]
    outcome = Outcome(app)
    with nothing_starts(outcome) as patch:
        project = ModuleType(PROJECT)
        project.app = app
        patch.setitem(sys.modules, PROJECT, project)
        patch.setattr(sys, "argv", ["celery", *arguments])
        for word in words:
            if VARIABLE.match(word):
                patch.setenv(*word.split("=", 1))
        result = CliRunner().invoke(program, arguments, auto_envvar_prefix="CELERY", prog_name="celery", **typed)
        outcome.output, outcome.exit_code = result.output, result.exit_code
        if result.exception and not isinstance(result.exception, SystemExit):
            raise result.exception
        yield outcome


def outcomes_of_lines(command, probe, lines, conf):
    """Return the outcome of ``celery <command> <line>`` for each line, with an app that has these settings."""
    return {line or NOT_GIVEN: outcome_of_line(f"{command} {line}", probe, conf) for line in lines}


def outcome_of_line(line, probe, conf, before=f"-A {PROJECT}"):
    """Return what ``probe`` finds, or how the command ended; variables may stand anywhere in the line."""
    with clean_slate():
        try:
            with running(f"{before} {line}", make_app(**conf)) as outcome:
                return probe(outcome) if outcome.exit_code == 0 else f"exit code {outcome.exit_code}"
        except Exception as exc:
            return f"raises {class_name(type(exc))}"


def command_lines(command, options, **conf):
    """Register a function that gets the outcome of ``celery command`` without and with each way to give an option."""

    def register_all(probe):
        for option, lines in options.items():
            name = f"celery {command.partition(' ')[0]} {option}"
            row(name, name)(partial(outcomes_of_lines, command, probe, ["", *lines], conf))
        return probe

    return register_all


def attribute_of_the_worker(name, outcome):
    return getattr(outcome.worker, name)


WORKER_ATTRIBUTES = {
    "hostname": (
        "--hostname",
        ["-n w1@example", "--hostname w1@%h", "-n %n-1@%d", "-n w1", "CELERY_WORKER_HOSTNAME=e"],
    ),
    "loglevel": ("--loglevel", ["-l info", "--loglevel DEBUG", "-l 10", "-l loud", "CELERY_WORKER_LOGLEVEL=info"]),
    "logfile": ("--logfile", ["-f w.log", "--logfile w-%n.log"]),
    "pidfile": ("--pidfile", ["--pidfile w.pid", "--pidfile w-%n.pid", "CELERY_WORKER_PIDFILE=w.pid"]),
    "statedb": ("--statedb", ["-S revoked", "--statedb revoked-%n"]),
    "concurrency": ("--concurrency", ["-c 3", "--concurrency 3", "CELERY_WORKER_CONCURRENCY=3", "-c many"]),
    "prefetch_multiplier": ("--prefetch-multiplier", ["--prefetch-multiplier 7"]),
    "task_events": ("--task-events", ["-E", "--task-events", "--events", "CELERY_WORKER_TASK_EVENTS=1"]),
    "time_limit": ("--time-limit", ["--time-limit 30", "--time-limit 1.5"]),
    "soft_time_limit": ("--soft-time-limit", ["--soft-time-limit 20"]),
    "max_tasks_per_child": ("--max-tasks-per-child", ["--max-tasks-per-child 5"]),
    "max_memory_per_child": ("--max-memory-per-child", ["--max-memory-per-child 1000"]),
    "purge": ("--discard", ["--purge", "--discard"]),
    "schedule_filename": ("--schedule-filename", ["-s file", "--schedule file", "--schedule-filename file"]),
    "scheduler": ("--scheduler", ["--scheduler own:Scheduler"]),
}
for attribute, (option, lines) in WORKER_ATTRIBUTES.items():
    command_lines("worker", {option: lines}, worker_concurrency=2)(partial(attribute_of_the_worker, attribute))


@command_lines("worker", {"--beat": ["-B", "--beat"]})
def beat_in_the_worker(outcome):
    return bool(outcome.worker.beat)


@command_lines("worker", {"--pool": ["-P solo", "--pool prefork", "-P threads", "CELERY_WORKER_POOL=solo", "-P no"]})
def pool_of_the_worker(outcome):
    return outcome.worker.pool_cls.__module__


@command_lines(
    "worker",
    {
        "--queues": ["-Q one,two", "--queues=one,two", "-Q new", "-Q one -Q two", "CELERY_WORKER_QUEUES=one,two"],
        "--exclude-queues": ["-X one", "--exclude-queues one,two", "-Q one,two -X two"],
    },
    task_queues={"one": {}, "two": {}, "three": {}},
)
def queues_of_the_worker(outcome):
    return sorted(outcome.app.amqp.queues.consume_from)


@command_lines("worker", {"--include": ["-I string,textwrap", "--include string"]})
def imports_of_the_worker(outcome):
    return sorted(name for name in outcome.app.conf.include if not name.startswith("celery."))


@command_lines(
    "worker",
    {
        "--without-gossip": ["--without-gossip"],
        "--without-mingle": ["--without-mingle"],
        "--without-heartbeat": ["--without-heartbeat"],
        "--heartbeat-interval": ["--heartbeat-interval 5"],
    },
)
def steps_of_the_consumer(outcome):
    controller = outcome.worker
    controller.pool = Mock(num_processes=2)
    controller.timer = controller.hub = controller.semaphore = Mock()
    steps = {step.name.rpartition(".")[2]: step for step in components.Consumer(controller).create(controller).steps}
    return {
        "gossip": "Gossip" in steps,
        "mingle": "Mingle" in steps,
        "heartbeat": steps["Heart"].heartbeat_interval if "Heart" in steps else "none",
    }


@command_lines("worker", {"--uid": ["--uid nobody"], "--gid": ["--gid nogroup"]})
@command_lines("beat", {"--uid": ["--uid nobody"], "--gid": ["--gid nogroup"]})
def privileges(outcome):
    return outcome.calls["privileges"]


@command_lines(
    "worker",
    {
        "--detach": [
            "-D",
            "--detach -n w1@example -c 3 --pidfile w.pid -f w.log",
            "-D --uid nobody --gid nogroup",
            "-D --uid=nobody --gid=nogroup",
        ],
        "--umask": ["-D --umask 022"],
        "--executable": ["-D --executable /own/python"],
    },
)
def detached_worker(outcome):
    given = outcome.calls.get("detach", {})
    return {
        **{name: value for name, value in given.items() if name not in {"0", "1", "app"} and value is not None},
        "hostname": given.get("hostname"),
        "command": given.get("1"),
    }


@row("celery worker", "celery worker")
def settings_after_the_options():
    def probe(outcome):
        conf = outcome.app.conf
        return [conf.worker_prefetch_multiplier, conf.task_acks_late, conf.broker_heartbeat]

    lines = [
        "",
        "worker.prefetch_multiplier=9",
        "-- worker_prefetch_multiplier=9",
        "-- .prefetch_multiplier=9 task.acks_late=true broker.heartbeat=9",
        "-- worker.no_such_setting=9",
        "-- worker.prefetch_multiplier=many",
    ]
    return outcomes_of_lines("worker", probe, lines, {})


BEAT_ATTRIBUTES = {
    "schedule": ("--schedule", ["-s file", "--schedule file"]),
    "scheduler_cls": ("--scheduler", ["-S own:Scheduler", "--scheduler own:Scheduler", "CELERY_BEAT_SCHEDULER=own:S"]),
    "max_interval": ("--max-interval", ["--max-interval 5", "CELERY_BEAT_MAX_INTERVAL=5"]),
    "loglevel": ("--loglevel", ["-l info", "--loglevel debug"]),
    "logfile": ("--logfile", ["-f b.log", "--logfile b.log"]),
    "pidfile": ("--pidfile", ["--pidfile b.pid"]),
    "remote_control": ("--no-enable-remote-control", ["--no-enable-remote-control"]),
    "hostname": ("--hostname", ["--hostname beat@example", "-n beat@%h"]),
}


def attribute_of_beat(name, outcome):
    return getattr(outcome.beat, name)


for attribute, (option, lines) in BEAT_ATTRIBUTES.items():
    command_lines("beat", {option: lines})(partial(attribute_of_beat, attribute))


@command_lines(
    "beat",
    {
        "--detach": ["--detach", "--detach --pidfile b.pid -f b.log --uid nobody --gid nogroup"],
        "--umask": ["--detach --umask 022"],
    },
)
def detached_beat(outcome):
    return list(outcome.calls.get("detached", {}).values())


@row("celery beat", "celery beat")
def settings_of_beat():
    def probe(outcome):
        return outcome.app.conf.beat_max_loop_interval

    return outcomes_of_lines("beat", probe, ["", "beat.max_loop_interval=7", "-- beat.no_such_setting=7"], {})


CALL_ARGUMENTS = {
    "args": ("--args", ["-a [2,2]", "--args [2,2]", "--args {}", "--args nonsense"]),
    "kwargs": ("--kwargs", ["""-k '{"y": 3}'""", """--kwargs '{"y": 3}'"""]),
    "eta": ("--eta", ["--eta 2031-01-02T03:04:05", "--eta 2031-01-02T03:04:05+02:00", "--eta tomorrow"]),
    "countdown": ("--countdown", ["--countdown 10"]),
    "expires": ("--expires", ["--expires 60", "--expires 2031-01-02T03:04:05", "--expires soon"]),
    "serializer": ("--serializer", ["--serializer pickle", "CELERY_CALL_SERIALIZER=pickle"]),
    "queue": ("--queue", ["--queue other", "CELERY_CALL_QUEUE=other"]),
    "exchange": ("--exchange", ["--exchange other"]),
    "routing_key": ("--routing-key", ["--routing-key other"]),
}


def argument_of_call(name, outcome):
    value = outcome.calls["send_task"][name]
    return value.isoformat() if isinstance(value, datetime) else value


for argument, (option, lines) in CALL_ARGUMENTS.items():
    command_lines("call proj.add", {option: lines})(partial(argument_of_call, argument))


@row("celery call name", "celery call", "celery call name")
def call_without_options():
    def probe(outcome):
        given = {name: value for name, value in outcome.calls["send_task"].items() if value is not None}
        return {**given, "output": outcome.output}

    return outcomes_of_lines("call", probe, ["", "proj.add", "proj.add proj.mul"], {})


for command in ("status", "inspect ping", "control enable_events"):
    destinations = ["-d w1@example,w2@example", "--destination w1@example"]
    timeouts = ["-t 3", "--timeout 0.5", f"CELERY_{command.partition(' ')[0].upper()}_TIMEOUT=4"]
    command_lines(command, {"--destination": destinations})(lambda outcome: outcome.app.sent_to_workers["destination"])
    command_lines(command, {"--timeout": timeouts})(lambda outcome: outcome.app.sent_to_workers["timeout"])
    command_lines(command, {"--json": ["-j", "--json"]})(lambda outcome: outcome.output)


def sent_to_workers(outcome):
    sent = outcome.app.sent_to_workers
    return {"command": sent["command"], **sent["arguments"]}


@row("celery status", "celery status")
def status():
    return outcomes_of_lines("status", sent_to_workers, [""], {})


@row("celery inspect command", "celery inspect", "celery inspect command")
def inspect_commands():
    lines = [
        *("", "ping", "active", "scheduled", "reserved", "revoked", "registered", "registered rate_limit", "stats"),
        *("conf", "conf true", "query_task id1 id2", "active_queues", "report", "clock", "objgraph Request 5"),
        *("memsample", "memdump 5", "no_such_command"),
    ]
    return outcomes_of_lines("inspect", sent_to_workers, lines, {})


@row("celery control command", "celery control", "celery control command")
def control_commands():
    lines = [
        *("", "enable_events", "disable_events", "heartbeat", "election", "shutdown", "no_such_command"),
        *("add_consumer q", "add_consumer q e direct r", "cancel_consumer q", "rate_limit proj.add 10/m", "rate_limit"),
        *("time_limit proj.add 5", "time_limit proj.add 5 10", "revoke id1 id2", "terminate SIGKILL id1 id2"),
        *("revoke_by_stamped_headers key=value", "revoke_by_stamped_headers key=value key=other"),
        "terminate_by_stamped_headers SIGKILL key=value",
        *("pool_restart", "pool_grow 2", "pool_shrink 2", "autoscale 10 3"),
    ]
    return outcomes_of_lines("control", sent_to_workers, lines, {})


def names_of_the_commands(outcome):
    return dict.fromkeys(re.findall(r"^  (\w+)", outcome.output, re.MULTILINE), "listed")


for command in ("inspect", "control"):
    row(f"celery {command} --list", f"celery {command} --list")(
        partial(outcomes_of_lines, command, names_of_the_commands, ["", "--list"], {})
    )


@command_lines(
    "purge",
    {
        "--force": ["-f", "--force"],
        "--queues": ["-f -Q one", "--force --queues one,two,three"],
        "--exclude-queues": ["-f -X one", "--force --exclude-queues one,two"],
    },
    task_queues={"one": {}, "two": {}},
)
def purge(outcome):
    return outcome.output


@row("celery purge", "celery purge")
def purge_asks_first():
    outcomes = {}
    for typed in ("y", "n"):
        with clean_slate():
            app = make_app(task_default_queue="purged")
            task = register(app, add)
            settle((task.aapply_async if OURS else task.apply_async)((1, 2)))
            with running(f"-A {PROJECT} purge", app, input=typed) as outcome:
                outcomes[typed] = {"exit code": outcome.exit_code, "output": outcome.output.splitlines()}
    return outcomes


class Waiting(Exception):
    pass


@row("celery result", "celery result", "celery result task_id", "celery result --traceback", "celery result --task")
def result():
    outcomes = {}
    for line in (
        "",
        "done",
        "failed",
        "not_done",
        "failed --traceback",
        "done --traceback",
        "done -t add",
        "done --task no",
    ):
        with clean_slate(), pytest.MonkeyPatch.context() as patch:
            patch.setattr(backends, "time", Mock(wraps=time, sleep=Mock(side_effect=Waiting)))
            app = make_app()
            register(app, add, backend=app.backend)
            app.backend.store_result("done", 3, "SUCCESS")
            app.backend.store_result("failed", ValueError("why"), "FAILURE", traceback="the traceback")
            try:
                with running(f"-A {PROJECT} result {line}", app) as outcome:
                    outcomes[line or NOT_GIVEN] = [outcome.exit_code, outcome.output.splitlines()[-1]]
            except Exception as exc:
                outcomes[line] = "waits" if isinstance(exc, Waiting) else f"raises {class_name(type(exc))}"
    return outcomes


@row("celery report", "celery report")
def report():
    def probe(outcome):
        found = dict(re.findall(r"^(loader|settings) +-> (.*)$", outcome.output, re.MULTILINE))
        return {name: re.sub(r"\*+", "***", text) for name, text in found.items()}

    return outcomes_of_lines("report", probe, [""], {"result_backend": "redis://:secret@example/1"})


@row("celery list bindings", "celery list", "celery list bindings")
def bindings():
    def probe(outcome):
        return [line.split() for line in outcome.output.splitlines()]

    return outcomes_of_lines("list", probe, ["bindings"], {"task_queues": {"one": {}, "two": {}}})


@row("celery", "celery")
def without_a_command():
    outcomes = {}
    for line in ("", "--help", "no_such_command"):
        with clean_slate(), running(line) as outcome:
            outcomes[line or NOT_GIVEN] = [outcome.exit_code, outcome.output.partition("[")[0]]
    return outcomes


@row("celery --version", "celery --version")
def version():
    outcomes = {}
    for line in ("", "--version"):
        with clean_slate(), running(line) as outcome:
            outcomes[line or NOT_GIVEN] = {"prints only the version": outcome.output.strip() == VERSION_BANNER}
    return outcomes


def global_option(option, *lines, before=f"-A {PROJECT}"):
    """Register a function that gets the outcome of ``celery <option> worker``."""

    def register_probe(probe):
        def outcomes():
            return {line or NOT_GIVEN: outcome_of_line(f"{line} worker", probe, {}, before) for line in ("", *lines)}

        name = f"celery {option}"
        row(name, name)(outcomes)
        return probe

    return register_probe


@global_option(
    "--app",
    f"-A {PROJECT}",
    f"--app {PROJECT}",
    f"-A {PROJECT}.app",
    f"-A {PROJECT}:app",
    f"CELERY_APP={PROJECT}",
    f"-A {PROJECT}:no_such_name",
    "-A no_such_module",
    before="CELERY_BROKER_URL=memory://",
)
def app_of_the_worker(outcome):
    return "the app of the project" if outcome.worker.app is outcome.app else "another app"


@global_option("--broker", "-b memory://other", "--broker memory://other", "CELERY_BROKER_URL=memory://other")
def broker_of_the_worker(outcome):
    return outcome.worker.app.conf.broker_url


@global_option(
    "--result-backend", "--result-backend cache+memory://other", "CELERY_RESULT_BACKEND=cache+memory://other"
)
def backend_of_the_worker(outcome):
    return outcome.worker.app.conf.result_backend


@global_option("--workdir", "--workdir /tmp", "CELERY_WORKDIR=/tmp")
def working_directory(outcome):
    return [str(path) for path in outcome.calls.get("chdir", {}).values()]


@global_option("--no-color", "-C", "--no-color", "CELERY_NO_COLOR=1")
def colour(outcome):
    return outcome.worker.no_color


@global_option("--quiet", "-q", "--quiet", "CELERY_QUIET=1")
def quiet(outcome):
    return outcome.worker.quiet


@global_option("--skip-checks", "--skip-checks", "CELERY_SKIP_CHECKS=1")
def skip_checks(_):
    return "CELERY_SKIP_CHECKS" in os.environ


@row("celery --config and --loader", "celery --config", "celery --loader")
def configuration_of_the_default_app():
    outcomes = {}
    for line in (
        "",
        "--config compat_config",
        "CELERY_CONFIG_MODULE=compat_config",
        "--loader app",
        "CELERY_LOADER=app",
    ):
        with clean_slate(), pytest.MonkeyPatch.context() as patch:
            _state._tls.current_app = _state.default_app = None
            patch.setitem(sys.modules, "compat_config", SimpleNamespace(broker_url="memory://", timezone="Asia/Tokyo"))
            with running(f"CELERY_BROKER_URL=memory:// {line} worker") as outcome:
                app = outcome.worker.app
                outcomes[line or NOT_GIVEN] = {"loader": type(app.loader).__module__, "timezone": app.conf.timezone}
    return outcomes


@row("options that an app declares", "user_preload_options")
def options_of_the_app():
    app = make_app()
    app.user_options["preload"].add(click.Option(["--tenant"], help="Read by the signal."))
    app.user_options["worker"].add(click.Option(["--zone"]))
    with Listener(["user_preload_options"]) as listener, pytest.MonkeyPatch.context() as patch:
        passed_on = {}
        patch.setattr(Worker, "on_before_init", lambda self, **options: passed_on.update(options))
        with running(f"-A {PROJECT} worker --tenant blue --zone east", app):
            pass
    (name, arguments), *more = listener.heard
    return {
        name: {**arguments, "app": arguments["app"] is app, "options": arguments["options"].get("tenant")},
        "sent": 1 + len(more),
        "passed on to the worker": {key: passed_on.get(key, "nothing") for key in ("tenant", "zone")},
    }


@row("settings that stand for an option of the worker or beat")
def daemon_settings():
    def of_the_worker(outcome):
        return [outcome.worker.logfile, outcome.worker.pidfile, *outcome.calls["privileges"].values()]

    def of_beat(outcome):
        return [outcome.beat.logfile, outcome.beat.pidfile, *outcome.calls["privileges"].values()]

    values = {"logfile": "x.log", "pidfile": "x.pid", "uid": "nobody", "gid": "nogroup"}
    worker_conf, beat_conf = ({f"{name}_{key}": value for key, value in values.items()} for name in ("worker", "beat"))
    return {
        "worker_logfile, worker_pidfile, worker_uid, worker_gid": outcome_of_line("worker", of_the_worker, worker_conf),
        "beat_logfile, beat_pidfile, beat_uid, beat_gid": outcome_of_line("beat", of_beat, beat_conf),
        "worker_logfile and --logfile": outcome_of_line("worker --logfile y.log", of_the_worker, worker_conf),
    }
