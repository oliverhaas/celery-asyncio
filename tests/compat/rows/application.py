"""What the app is and does: its tasks, its registry, its configuration as text, its loader, and signals in general."""

import pickle
import sys
from datetime import UTC, datetime
from importlib import import_module
from types import ModuleType
from unittest.mock import patch


from celery import Celery, Task, _state, current_app, shared_task, signals
from celery.app import app_or_default
from celery.app.amqp import AMQP
from celery.app.control import Control
from celery.app.events import Events
from celery.app.log import Logging
from celery.app.utils import find_app
from celery.loaders.base import BaseLoader
from celery.utils.dispatch import Signal
from celery.utils.imports import gen_task_name

from ..surface import value_text
from . import attempt, clean_slate, outcome_of, row, with_app
from .messages import brief_messages, sent_messages
from .settings import add, nothing, register
from .worker_settings import create_worker

APP = "celery.app.base.Celery"


@row("the app", about=[APP])
def attributes_of_an_app():
    def program(app):
        kinds = (
            *("AsyncResult", "GroupResult", "ResultSet", "Task", "Worker", "WorkController", "Beat"),
            *("amqp", "backend", "conf", "control", "events", "loader", "log", "tasks", "registry_cls"),
            *("amqp_cls", "backend_cls", "events_cls", "loader_cls", "log_cls", "control_cls", "task_cls"),
        )

        def kind(value):
            return getattr(value, "__name__", None) or (value if isinstance(value, str) else type(value).__name__)

        return {
            "on_init": app.on_init(),
            **{key: outcome_of(lambda key=key: kind(getattr(app, key))) for key in kinds},
            "main": app.main,
            "repr": repr(app).split(" at ")[0],
            "oid": len(app.oid) == 36,
            "thread_oid": app.thread_oid == app.thread_oid,
            "timezone": str(app.timezone),
            "uses_utc_timezone": app.uses_utc_timezone(),
            "now": app.now().tzinfo is not None,
            "current_task": app.current_task,
            "current_worker_task": app.current_worker_task,
            "annotations": app.annotations,
            "steps": app.steps,
            "user_options": {key: sorted(value) for key, value in app.user_options.items()},
            "builtin_fixups": sorted(app.builtin_fixups),
            "fixups": app.fixups,
            "autofinalize": app.autofinalize,
            "strict_typing": app.strict_typing,
            "set_as_current": app.set_as_current,
            "IS_WINDOWS": app.IS_WINDOWS,
            "IS_macOS": app.IS_macOS,
            "Pickler": app.Pickler.__name__,
            "clock": [type(app.clock).__name__, app.clock.forward() < app.clock.forward()],
            "use_fast_trace_task": app.use_fast_trace_task,
            "SYSTEM": app.SYSTEM == sys.modules["platform"].system(),
            "on_configure": app.on_configure is not None,
            "bugreport": "software -> celery:" in app.bugreport(),
            "either": app.either("broker_url", "a", None) == "memory://",
            "either, not set": app.either("timezone", None, "UTC"),
            "signature": app.signature("tasks.add", (1,)).app is app,
            "pickled": pickle.loads(pickle.dumps(app)).main,
            "find_app": outcome_of(find_app, "no.such:app"),
            "app_or_default": [app_or_default(app) is app, app_or_default() is app],
        }

    return {"an app": with_app(program)}


@row("current app and default app", about=[APP])
def current_and_default_app():
    def program(app):
        other = Celery("other", set_as_current=False)
        seen = {"set_as_current=False": current_app.main}
        other.set_current()
        seen["set_current"] = current_app.main
        other.set_default()
        seen["set_default"] = _state.default_app.main
        with Celery("inner") as inner:
            seen["with"] = current_app.main
            seen["with, value"] = inner.main
        seen["close"] = [current_app.main, inner.close()]
        app.set_current()
        return seen

    return {"two apps": with_app(program)}


@row("arguments of Celery()", about=[APP, f"{APP}.__init__"])
def arguments_of_an_app():
    class Loader(BaseLoader):
        def read_configuration(self, env="X"):
            return {"timezone": "Asia/Tokyo"}

    class OwnTask(Task):
        abstract = True

    class OwnAMQP(AMQP):
        pass

    class OwnEvents(Events):
        pass

    class OwnLogging(Logging):
        pass

    class OwnControl(Control):
        pass

    def made(**options):
        with clean_slate():
            return Celery("a", **options)

    return {
        "main": made().main,
        "loader": made(loader=Loader).conf.timezone,
        "loader, by name": outcome_of(lambda: type(made(loader="app").loader).__name__),
        "loader, unknown": outcome_of(lambda: made(loader="none").loader),
        "backend": made(backend="cache+memory://").conf.result_backend,
        "broker": made(broker="memory://").conf.broker_url,
        "include": made(include=["json"]).conf.include,
        "amqp": type(made(amqp=OwnAMQP).amqp).__name__,
        "events": type(made(events=OwnEvents).events).__name__,
        "log": type(made(log=OwnLogging).log).__name__,
        "control": type(made(control=OwnControl).control).__name__,
        "config_source_silent": outcome_of(
            lambda: made(config_source="no_such_module", config_source_silent=True).conf.timezone
        ),
        "changes": made(changes={"timezone": "Asia/Tokyo"}).conf.timezone,
        "config_source": made(config_source={"timezone": "Asia/Tokyo"}).conf.timezone,
        "namespace": made(namespace="X", config_source={"X_TIMEZONE": "Asia/Tokyo"}).conf.timezone,
        "task_cls": issubclass(made(task_cls=OwnTask).Task, OwnTask),
        "task_cls, by name": made(task_cls="celery.app.task:Task").Task.__name__,
        "tasks": "own" in made(tasks={"own": OwnTask()}).tasks,
        "autofinalize": outcome_of(lambda: len(made(autofinalize=False).tasks)),
        "set_as_current": outcome_of(lambda: made(set_as_current=False).set_as_current),
        "strict_typing": made(strict_typing=False).strict_typing,
        "fixups": made(fixups=[]).fixups,
        "setting as an argument": outcome_of(lambda: made(timezone="Asia/Tokyo").conf.timezone),
        "result_backend": outcome_of(lambda: made(result_backend="cache+memory://").conf.result_backend),
    }


@row("tasks of an app", about=[APP, "celery.app.registry.TaskRegistry"])
def tasks_of_an_app():
    def program(app):
        built_in = sorted(app.tasks)
        calls = []

        class Report(app.Task):
            name = "own.report"

            def run(self, x):
                return x

        @shared_task
        def shared():
            return 1

        def filtered(task):
            calls.append(task.name)
            return task

        @app.task(filter=filtered)
        def with_filter():
            pass

        @app.task(lazy=False, shared=False)
        def at_once():
            pass

        app.register_task(Report())
        named = app.task(add, name="tasks.named")
        again = app.task(lambda: 1, name="tasks.named")
        plain = app.task(nothing)
        app.finalize()
        registry = app.tasks
        found = {
            "built in": built_in,
            "register_task": [registry["own.report"](5), type(registry["own.report"]).__name__],
            "shared_task": shared.name.rpartition(".")[2] in {name.rpartition(".")[2] for name in registry},
            "filter": [name.rpartition(".")[2] for name in calls],
            "name": [plain.name.rpartition(".")[2], named.name, repr(named).split(" at ")[0]],
            "the same name again": again.run is named.run,
            "gen_task_name": [app.gen_task_name("f", "a.b"), gen_task_name(app, "f", "__main__")],
            "finalized": app.finalized,
            "lazy=False": type(at_once).__name__,
            "unknown": outcome_of(lambda: registry["none"]),
            "task": app.task(add, name="x")(1, 2),
            "task, not a function": outcome_of(app.task, 5),
            "task, two arguments": outcome_of(app.task, add, 1),
            "register, without a name": outcome_of(registry.register, type("NoName", (Task,), {"name": None})()),
        }
        registry.unregister("own.report")
        found["unregister"] = "own.report" in registry
        found["unregister, unknown"] = outcome_of(registry.unregister, "none")
        found["NotRegistered"] = issubclass(registry.NotRegistered, KeyError)
        found["create_task_cls"] = app.create_task_cls().__name__
        found["type_checker"] = outcome_of(app.type_checker(add), 1, 2, 3)
        return found

    return {"an app": with_app(program)}


@row("autodiscover_tasks()", about=[APP, f"{APP}.autodiscover_tasks"])
def autodiscovery():
    def program(app):
        package, tasks, jobs = (ModuleType(name) for name in ("shop", "shop.tasks", "shop.jobs"))
        package.__path__ = []
        looked_for = []

        def found(package, related_name):
            looked_for.append([package, related_name])

        with (
            patch.dict(sys.modules, {"shop": package, "shop.tasks": tasks, "shop.jobs": jobs}),
            patch("celery.loaders.base.find_related_module", found),
        ):
            app.autodiscover_tasks(["shop"])
            seen = {"lazy": list(looked_for)}
            app.loader.import_default_modules()
            seen["after import_default_modules"] = list(looked_for)
            looked_for.clear()
            app.autodiscover_tasks(lambda: ["shop"], related_name="jobs", force=True)
            seen["force and related_name"] = list(looked_for)
            looked_for.clear()
            app.autodiscover_tasks(["shop"], None, force=True)
            seen["related_name=None"] = list(looked_for)
        return {
            "autodiscover_tasks, packages": seen,
            "force": seen["force and related_name"],
            "related_name": seen["related_name=None"],
        }

    return {"an app": with_app(program)}


@row("the configuration as text and as a table", about=["celery.app.utils.Settings"])
def configuration_as_text():
    def program(app):
        app.conf.update(broker_url="amqp://user:secret@example//", worker_concurrency=3, own_setting="x", api_key="y")
        conf = app.conf
        return {
            "humanize": dict(line.split(": ", 1) for line in conf.humanize().splitlines()),
            "humanize, type": type(conf.humanize()).__name__,
            "humanize, censored": "secret" in conf.humanize(censored=False),
            "humanize, with_defaults": len(conf.humanize(with_defaults=True).splitlines()) > 100,
            "table": {key: value_text(value) for key, value in sorted(conf.table().items())},
            "table, with_defaults": len(conf.table(with_defaults=True)) > 100,
            "table, censored": conf.table(censored=False)["api_key"],
            "without_defaults": type(conf.without_defaults()).__name__,
            "value_set_for": [conf.value_set_for("worker_concurrency"), conf.value_set_for("timezone")],
            "find_option": [
                option if isinstance(option, str) else type(option).__name__
                for option in conf.find_option("concurrency", "worker")
            ],
            "find_value_for_key": conf.find_value_for_key("concurrency", "worker"),
            "get_by_parts": conf.get_by_parts("worker", "concurrency"),
            "copy": dict(conf.copy())["worker_concurrency"],
            "finalize": conf.finalize(),
            "broker_url": conf.broker_url,
            "broker_read_url": conf.broker_read_url,
            "broker_write_url": conf.broker_write_url,
            "result_backend": conf.result_backend,
            "timezone": conf.timezone,
            "task_default_exchange": conf.task_default_exchange,
            "task_default_routing_key": conf.task_default_routing_key,
            "attribute": outcome_of(lambda: conf.no_such_setting),
            "key": outcome_of(lambda: conf["no_such_setting"]),
            "get": conf.get("no_such_setting", "default"),
            "in": ["worker_concurrency" in conf, "no_such_setting" in conf],
            "setdefault": conf.setdefault("own_setting", "y"),
            "add_defaults": [app.add_defaults({"own_default": 5}), conf.own_default],
        }

    return {"an app": with_app(program)}


@row("connections and producers of an app", about=[APP])
def connections_of_an_app():
    def program(app):
        connection = app.connection()
        read = app.connection_for_read()
        with sent_messages() as sent:
            result = app.send_task("tasks.other", (1,), {"y": 2}, task_id="1", queue="other")
        return {
            "connection": type(connection).__name__,
            "connection_for_read": type(read).__name__,
            "broker_connection": type(app.broker_connection()).__name__,
            "connection_for_write": type(app.connection_for_write()).__name__,
            "send_task": [type(result).__name__, result.id, brief_messages(sent)],
            "select_queues": [app.select_queues(["a", "b"]), sorted(app.amqp.queues.consume_from)],
            "prepare_config": app.prepare_config({"a": 1}),
        }

    return {"an app": with_app(program)}


@row("queues that an app consumes from")
def chosen_queues():
    def program(app):
        queues = app.amqp.queues
        steps = {"the default": sorted(queues.consume_from)}
        queues.select_add("early")
        steps["one more without a selection"] = sorted(queues.consume_from)
        queues.select(["a", "b"])
        steps["selected"] = sorted(queues.consume_from)
        queues.select_add("late", exchange="other", exchange_type="topic", routing_key="late.#")
        steps["one more"] = sorted(queues.consume_from)
        queues.deselect("a")
        return {
            **steps,
            "without one": sorted(queues.consume_from),
            "all": sorted(queues),
            "text": queues.format(indent=2),
            "unknown": outcome_of(lambda: queues["unknown"].name),
        }

    return {
        "missing queues are made": with_app(program),
        "missing queues are an error": attempt(program, task_create_missing_queues=False),
    }


@row("programs of an app", about=[APP])
def programs_of_an_app():
    def program(app):
        started = []
        with patch("celery.bin.celery.celery.main", lambda *args, **options: started.append(options["args"])):
            app.start(["report"])
            app.worker_main(["worker", "-l", "info"])
            wrong = outcome_of(app.worker_main, ["beat"])
        return {
            "start": started[0],
            "worker_main": started[1],
            "worker_main, another command": wrong,
            "Worker": create_worker(app).app is app,
            "Beat": app.Beat(max_interval=3).max_interval,
            "subclass_with_self": app.subclass_with_self("celery.app.task:Task").app is app,
        }

    return {"an app": with_app(program)}


@row("the loader", about=["celery.loaders.base.BaseLoader"])
def loaders():
    def program(app):
        loader, calls = app.loader, []
        for signal in ("worker_init", "worker_shutdown"):
            setattr(loader, f"on_{signal}", lambda signal=signal: calls.append(signal))
        with patch("celery.loaders.base.BaseLoader.import_default_modules", lambda self: calls.append("import")):
            loader.init_worker()
            loader.shutdown_worker()
        with patch("celery.loaders.base.autodiscover_tasks", lambda *args: [ModuleType("shop.jobs")]):
            loader.autodiscover_tasks(["shop"], related_name="jobs")
        discovered = sorted(loader.task_modules)
        app.conf.imports, app.conf.include = ("json",), ("pickle",)
        return {
            "init_worker, shutdown_worker, on_worker_init, on_worker_shutdown": calls,
            "autodiscover_tasks": discovered,
            "app": loader.app is app,
            "import_default_modules": [module.__name__ for module in loader.import_default_modules()],
            "default_modules": sorted(loader.default_modules),
            "builtin_modules": sorted(loader.builtin_modules),
            "import_task_module": loader.import_task_module("json").__name__,
            "task_modules": sorted(loader.task_modules),
            "import_module": loader.import_module("json").__name__,
            "import_from_cwd": loader.import_from_cwd("json").__name__,
            "import_from_cwd, unknown": outcome_of(loader.import_from_cwd, "no_such_module"),
            "find_module": loader.find_module("json") is not None,
            "cmdline_config_parser": loader.cmdline_config_parser(["worker.concurrency=5", "worker.pool=solo"]),
            "cmdline_config_parser, beat": outcome_of(loader.cmdline_config_parser, ["beat.cron_starting_deadline=60"]),
            "read_configuration": outcome_of(lambda: dict(loader.read_configuration() or {})),
            "config_from_object": loader.config_from_object({"a": 1}),
            "conf": type(loader.conf).__name__,
            "now": [loader.now().tzinfo is not None, abs((loader.now() - datetime.now(UTC)).total_seconds()) < 5],
            "override_backends": loader.override_backends,
            "configured": loader.configured,
            "worker_initialized": loader.worker_initialized,
            "on_task_init": loader.on_task_init("1", None),
            "on_process_cleanup": loader.on_process_cleanup(),
        }

    return {"the loader of an app": with_app(program)}


@row("a signal", about=["celery.utils.dispatch.Signal"])
def signal():
    heard, sender, other = [], object(), object()

    def hears(name, answer=None):
        def receive(sender=None, **arguments):
            heard.append([name, sorted(arguments)])
            return answer

        return receive

    def fails(**_):
        raise KeyError

    own = Signal(name="own", providing_args={"x"})
    everyone, only_one, twice = hears("everyone", 1), hears("only one sender"), hears("dispatch_uid")
    own.connect(everyone)
    own.connect(only_one, sender=sender)
    own.connect(twice, dispatch_uid="a")
    own.connect(hears("the same uid"), weak=False, dispatch_uid="a")
    own.connect(hears("weak"))
    decorated = own.connect(weak=False)(hears("decorator"))
    with_sender = own.connect(sender=sender, weak=False)(hears("decorator with a sender"))

    def sent(**arguments):
        heard.clear()
        answers = own.send(**arguments)
        return {"received by": list(heard), "answers": [answer for _, answer in answers]}

    found = {
        "send, to its sender": sent(sender=sender, x=1),
        "send, from another sender": sent(sender=other, x=1),
        "send, without a sender": sent(sender=None, x=1),
        "has_listeners": [own.has_listeners(sender), Signal(name="none").has_listeners()],
        "disconnect": [own.disconnect(everyone), own.disconnect(everyone), own.disconnect(dispatch_uid="a")],
        "disconnect, wrong sender": own.disconnect(only_one),
        "then": sent(sender=sender),
        "repr": [repr(own), str(own)],
        "connect returns": [decorated is not None, with_sender is not None],
        "connect, not callable": outcome_of(own.connect, 5),
        "connect, without **kwargs": outcome_of(own.connect, lambda sender: None, weak=False),
    }
    failing = Signal(name="failing")
    failing.connect(fails, weak=False)
    failing.connect(everyone)
    heard.clear()
    found["a receiver that fails"] = [type(answer).__name__ for _, answer in failing.send(sender=None)] + heard
    return found


@row("signals for one task", "task_prerun", "before_task_publish")
def signals_for_one_task():
    def program(app):
        task, other, heard = register(app, add), app.task(add, name="tasks.other"), []

        def before_publish(sender=None, headers=None, **_):
            headers["added"] = "by a receiver"
            heard.append(f"before_task_publish {sender}")

        def prerun(sender=None, **_):
            heard.append(f"task_prerun {sender.name}")

        signals.before_task_publish.connect(before_publish, sender="tasks.add")
        signals.task_prerun.connect(prerun, sender=task)
        try:
            with sent_messages() as sent:
                task.delay()
                other.delay()
            task.apply()
            other.apply()
        finally:
            signals.before_task_publish.disconnect(before_publish, sender="tasks.add")
            signals.task_prerun.disconnect(prerun, sender=task)
        return {
            "headers": [message.headers.get("added") for message in sent],
            "before_task_publish": heard[0],
            "task_prerun": heard[1:],
        }

    return {"sender=": with_app(program)}


@row("old modules")
def old_modules():
    def program(app):
        task = register(app, add)
        with sent_messages() as sent:
            import_module("celery.execute").send_task("tasks.add", (1, 2))
        return {
            "celery.execute": brief_messages(sent),
            "celery.log": import_module("celery.log").get_default_logger().name,
            "celery.messaging": type(import_module("celery.messaging").establish_connection()).__name__,
            "celery.registry": import_module("celery.registry").tasks.get("tasks.add") is task,
            "celery.utils.iso8601": str(import_module("celery.utils.iso8601").parse_iso8601("2031-01-02T03:04:05Z")),
        }

    return {"a program": with_app(program)}
