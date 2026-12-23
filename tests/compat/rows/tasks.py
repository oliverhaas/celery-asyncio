"""What the options of a task and of a call do, what a task knows about itself, and when its handlers are called."""

import logging
import re
from copy import deepcopy
from datetime import timedelta
from inspect import isawaitable, iscoroutinefunction

import pytest
from celery import exceptions, group, signals
from celery.app import trace
from celery.app.routes import Router, prepare
from celery.app.task import Context
from celery.result import AsyncResult, EagerResult
from kombu import Producer, Queue
from kombu.common import Broadcast

from ..surface import value_text
from . import OURS, attempt, effect, label, outcome_of, row, settle, with_app
from .messages import NOW, brief_messages, changes, describe_message, nothing, sent_messages
from .settings import add, register
from .signals import asynchronous, describe
from .worker_settings import create_consumer

TASK = "celery.app.task.Task"
CONTEXT = "celery.app.task.Context"

KINDS = {"sync body": lambda func: func, "async body": lambda func: asynchronous(func) if OURS else func}
SEND_TASK = "celery.app.base.Celery.send_task"
APPLY_ASYNC = "celery.app.task.Task.apply_async"
CALLS = {
    "args": [{"args": [3]}, {"args": 5}, {"args": "text"}],
    "kwargs": [{"args": [1], "kwargs": {"y": 3}}, {"kwargs": 5}],
    "countdown": [{"countdown": 10}, {"countdown": 0}, {"countdown": 1.5}, {"countdown": "ten"}],
    "eta": [{"eta": NOW + timedelta(hours=1)}, {"eta": "2031-01-02T05:00:00"}],
    "expires": [
        {"expires": 60},
        {"expires": NOW + timedelta(hours=1)},
        {"expires": NOW - timedelta(hours=1)},
        {"expires": "2031-01-02T05:00:00"},
        {"expires": 60, "countdown": 100},
    ],
    "time_limit": [{"time_limit": 9}],
    "soft_time_limit": [{"soft_time_limit": 8}, {"soft_time_limit": 8, "time_limit": 9}],
    "task_id": [{"task_id": "own-id"}],
    "link": [
        {"link": {"task": "callback", "args": [1], "kwargs": {}, "options": {"queue": "other"}, "immutable": False}}
    ],
    "link_error": [
        {
            "link_error": {
                "task": "errback",
                "args": [1],
                "kwargs": {},
                "options": {"queue": "other"},
                "immutable": False,
            }
        }
    ],
    "chain": [
        {"chain": [{"task": "next", "args": [1], "kwargs": {}, "options": {"queue": "other"}, "immutable": False}]}
    ],
    "chord": [
        {"chord": {"task": "body", "args": [1], "kwargs": {}, "options": {"queue": "other"}, "immutable": False}}
    ],
    "root_id": [{"root_id": "root"}],
    "parent_id": [{"parent_id": "parent"}],
    "group_id": [{"group_id": "group"}],
    "group_index": [{"group_index": 3}],
    "retries": [{"retries": 2}],
    "reply_to": [{"reply_to": "queue"}],
    "shadow": [{"shadow": "another name"}],
    "headers": [{"headers": {"own": 1, "priority": 5}}, {"headers": {"id": "own"}}],
    "stamped_headers": [{"stamped_headers": ["stamp"], "stamp": "value"}],
    "ignore_result": [{"ignore_result": True}],
    "replaced_task_nesting": [{"replaced_task_nesting": 2}],
    "origin": [{"origin": "given"}],
    "argsrepr": [{"argsrepr": "(...)", "args": ("secret",)}],
    "kwargsrepr": [{"kwargsrepr": "{...}", "args": [1], "kwargs": {"y": "secret"}}],
    "queue": [
        {"queue": "other"},
        {"queue": Queue("made", routing_key="key")},
        {"queue": "other", "routing_key": "key"},
    ],
    "exchange": [{"exchange": "other"}, {"exchange": "other", "routing_key": "key"}],
    "routing_key": [{"routing_key": "key"}],
    "priority": [{"priority": 0}, {"priority": 7}],
    "serializer": [{"serializer": "pickle"}],
    "compression": [{"compression": "gzip"}],
    "delivery_mode": [{"delivery_mode": 1}, {"delivery_mode": "transient"}],
    "expiration": [{"expiration": 5}],
    "unknown": [{"own_option": 1}],
}


def outcomes_of_calls(call):
    """Return how each option changes the message that ``call(app, task, options)`` sends."""

    def message_of(app, options):
        with sent_messages(at=NOW) as sent:
            call(app, register(app, add), {"args": (1, 2), "task_id": "the-id", **options})
        return describe_message(*sent)

    plain = with_app(lambda app: message_of(app, {}))
    outcomes = {"no option": plain}
    for option, variants in CALLS.items():
        found = {}
        for options in variants:
            found[label(options)] = attempt(lambda app, options=options: changes(message_of(app, options), plain))
        outcomes[option] = found
    return outcomes


@row("message of Task.apply_async()", about=[APPLY_ASYNC, SEND_TASK])
def messages_of_apply_async():
    return outcomes_of_calls(lambda app, task, options: task.apply_async(**options))


@row("message of Celery.send_task()", about=[SEND_TASK])
def messages_of_send_task():
    return outcomes_of_calls(lambda app, task, options: app.send_task(task.name, **options))


TASK_OPTIONS = {
    "serializer": ("pickle", "yaml"),
    "compression": ("gzip", "bzip2"),
    "priority": (3, 5),
    "expires": (60, 90),
    "time_limit": (9, 19),
    "soft_time_limit": (8, 18),
    "ignore_result": (True, False),
    "queue": ("of the task", "of the call"),
    "exchange": ("of the task", "of the call"),
    "routing_key": ("of the task", "of the call"),
    "delivery_mode": (1, 2),
}


@row("what a call of send_task() uses", about=[SEND_TASK, APPLY_ASYNC])
def tools_of_a_call():
    """The producer, the connection and the router that a caller passes, and what comes back."""

    class OwnResult(AsyncResult):
        pass

    class OwnProducer(Producer):
        used = 0

        def publish(self, *args, **options):
            OwnProducer.used += 1
            return nothing() if OURS else None

    def program(app):
        app.conf.task_routes = {"tasks.add": {"queue": "of the task"}, "another": {"queue": "of route_name"}}
        task = register(app, add)
        producer, before = OwnProducer(app.connection_for_write()), []

        def uses(func, **options):
            before[:] = [OwnProducer.used]
            with sent_messages(at=NOW) as sent:
                result = func(**{"args": (1,), "task_id": "1", **options})
            queues = [message.routing_key for message in sent]
            return {
                "result": type(result).__name__,
                "own producer": OwnProducer.used - before[0],
                "queues": queues,
                "timelimit": [message.headers["timelimit"] for message in sent],
            }

        def send(**options):
            return app.send_task("tasks.add", **options)

        def parent(self):
            for option in ({}, {"add_to_parent": False}):
                app.send_task("tasks.add", (1,), task_id=f"child {option}", **option)
            return [child.id for child in self.request.children]

        own_router = Router(prepare({"tasks.add": {"queue": "of the router"}}), app.amqp.queues, app=app)
        with sent_messages():
            children = register(app, parent, bind=True).apply().get()
        return {
            "name": uses(send),
            "name, unknown": uses(lambda **options: app.send_task("unknown", **options)),
            "producer": uses(send, producer=producer),
            "producer, apply_async": uses(task.apply_async, producer=producer),
            "publisher": uses(send, publisher=producer),
            "connection": uses(send, connection=app.connection_for_write()),
            "router": uses(send, router=own_router),
            "route_name": uses(send, route_name="another"),
            "result_cls": uses(send, result_cls=OwnResult),
            "task_type": uses(
                send, task_type=type("Typed", (), {"time_limit": 5, "soft_time_limit": 4, "typing": False})
            ),
            "add_to_parent": children,
        }

    return {"a call": with_app(program)}


@row("message of a task with an option", about=[TASK])
def messages_of_options():
    def message_of(app, of_the_task, of_the_call):
        with sent_messages(at=NOW) as sent:
            register(app, add, **of_the_task).apply_async((1, 2), task_id="the-id", **of_the_call)
        return describe_message(*sent)

    plain = with_app(lambda app: message_of(app, {}, {}))
    return {
        name: {
            case: with_app(lambda app, options=options: changes(message_of(app, *options), plain))
            for case, options in {
                "option of the task": ({name: of_the_task}, {}),
                "option of both": ({name: of_the_task}, {name: of_the_call}),
            }.items()
        }
        for name, (of_the_task, of_the_call) in TASK_OPTIONS.items()
    }


@row("ways to call a task", about=[TASK])
def ways_to_call():
    calls = {
        "delay": lambda task: task.delay(1, y=2),
        "apply_async": lambda task: task.apply_async((1,), {"y": 2}),
        "s": lambda task: task.s(1, y=2).apply_async(),
        "si": lambda task: task.si(1, y=2).apply_async((3,)),
        "signature": lambda task: task.signature((1,), {"y": 2}, countdown=5).apply_async(),
        "chunks": lambda task: task.chunks([(1, 2), (3, 4), (5, 6)], 2).apply_async(),
        "map": lambda task: task.map([1, 2]).apply_async(),
        "starmap": lambda task: task.starmap([(1, 2), (3, 4)]).apply_async(),
    }

    def call(app, func):
        with sent_messages(at=NOW) as sent:
            result = func(register(app, add))
        return {"returns": type(result).__name__, **brief_messages(sent)}

    return {name: with_app(lambda app, func=func: call(app, func)) for name, func in calls.items()}


@row("message for a queue that all workers have")
def message_for_all_workers():
    def program(app):
        with sent_messages(at=NOW) as sent:
            register(app, add).delay()
        return describe_message(*sent)["properties"]

    queues = {"task_queues": (Broadcast("all"),), "task_routes": {"tasks.add": {"queue": "all"}}}
    return {"Broadcast": with_app(program, **queues)}


@effect("message of a task with a hard limit of 50", task_soft_time_limit=[8, 100])
def soft_limit_above_the_hard_one(app):
    with sent_messages() as sent:
        register(app, add, time_limit=50).delay()
    return "sent" if sent else "not sent"


@row("Task.apply()", about=[TASK])
def eager_calls():
    def program(app, make, options):
        seen = {}

        def look(self, x, y=2):
            names = ("id", "args", "kwargs", "retries", "is_eager", "called_directly", "logfile", "loglevel", "headers")
            seen.update(
                {name: getattr(self.request, name) for name in (*names, "hostname", "delivery_info", "root_id")}
            )
            seen["hostname"] = bool(seen["hostname"])
            if y == "fail":
                raise KeyError("boom")
            return x

        def callback(value):
            seen["callback"] = describe(value)

        task, linked = make(app, look, bind=True), register(app, callback)
        given = {name: linked.s() if value == "a callback" else value for name, value in options.items()}
        result = task.apply(**{"args": (1,), "task_id": "the-id", **given})
        return {
            "returns": type(result).__name__,
            "state": result.state,
            "result": describe(result.result),
            "seen": seen,
        }

    calls = {
        "args, kwargs": {"args": (1,), "kwargs": {"y": 3}},
        "retries": {"retries": 1},
        "logfile, loglevel": {"logfile": "file", "loglevel": 20},
        "headers": {"headers": {"own": 1}},
        "priority, queue": {"priority": 5, "queue": "other"},
        "link": {"link": "a callback"},
        "link_error": {"link_error": "a callback", "kwargs": {"y": "fail"}},
        "fails": {"kwargs": {"y": "fail"}},
        "throw, fails": {"kwargs": {"y": "fail"}, "throw": True},
    }
    return {
        kind: {
            f"apply, {case}": attempt(
                lambda app, options=options, convert=convert: program(
                    app, lambda app, func, **given: register(app, convert(func), **given), options
                )
            )
            for case, options in calls.items()
        }
        for kind, convert in KINDS.items()
    }


OPTIONS_OF_A_TASK = {
    "abstract": False,
    "acks_late": True,
    "acks_on_failure": False,
    "acks_on_failure_or_timeout": False,
    "acks_on_timeout": False,
    "default_retry_delay": 11,
    "expires": 60,
    "ignore_result": True,
    "max_retries": 7,
    "priority": 3,
    "rate_limit": "5/m",
    "reject_on_worker_lost": True,
    "resultrepr_maxsize": 20,
    "retry_on_worker_lost": True,
    "send_events": False,
    "serializer": "pickle",
    "soft_time_limit": 8,
    "store_eager_result": True,
    "store_errors_even_if_ignored": True,
    "throws": (KeyError,),
    "time_limit": 9,
    "track_started": True,
    "trail": False,
    "typing": False,
    "Strategy": "own:strategy",
    "Request": "own:Request",
}


@row("attributes of a task", about=[TASK])
def attributes_of_a_task():
    """Without an option, with the option, and with the setting that stands in for it."""

    def program(app):
        app.conf.update(task_acks_late=True, task_default_priority=4, task_track_started=True, task_time_limit=5)
        plain, full = register(app, add), register(app, other_function, **OPTIONS_OF_A_TASK)
        return {name: [value_text(getattr(task, name)) for task in (plain, full)] for name in OPTIONS_OF_A_TASK}

    return {
        "attributes": with_app(program),
        "from_config": with_app(lambda app: dict(app.Task.from_config)),
        "run": with_app(lambda app: register(app, add).run(1, 2)),
        "request": with_app(lambda app: type(register(app, add).request).__name__),
        "start_strategy": with_app(lambda app: callable(register(app, add).start_strategy(app, create_consumer(app)))),
    }


def other_function():
    """One more function to make a task of."""


@row("hooks of a task", about=[TASK])
def hooks_of_a_task():
    def program(app):
        calls = []

        class Base(app.Task):
            abstract = True

            @classmethod
            def on_bound(cls, app):
                calls.append(["on_bound", cls.name, app.main])

            def on_replace(self, sig):
                calls.append(["on_replace", sig.task])
                return super().on_replace(sig)

        def replaced(self):
            return self.replace(self.app.signature("tasks.add", (4, 5)))

        task = register(app, add, base=Base)
        found = {"annotate, own base": [task(1, 2), task.rate_limit]}
        type(task).add_around("__call__", lambda call: lambda *args: -call(*args))
        found["add_around"] = task(1, 2)
        replacing = register(app, replaced, base=Base, bind=True)
        found["on_replace"] = outcome_of(lambda: replacing.apply().get())
        found["on_bound"] = calls
        with sent_messages():
            found["add_to_chord"] = outcome_of(lambda: task.add_to_chord(task.s(1)))
        return found

    def twice(call):
        return lambda *args, **kwargs: 2 * call(*args, **kwargs)

    annotations = {"tasks.add": {"@__call__": twice, "rate_limit": "1/m"}}
    return {
        "hooks": with_app(program, task_annotations=annotations),
        "annotate": with_app(
            lambda app: [register(app, add)(1, 2), app.tasks["tasks.add"].rate_limit], task_annotations=annotations
        ),
    }


@row("definition of a task", about=[TASK])
def definition_of_a_task():
    def wrong_arguments(app, **options):
        with sent_messages() as sent:
            register(app, add, **options).delay(1, 2, 3)
        return f"{len(sent)} sent"

    def positional_only_as_a_keyword(app):
        def negate(x, /):
            return -x

        with sent_messages() as sent:
            register(app, negate).delay(x=1)
        return f"{len(sent)} sent"

    def shadow(app):
        def shadow_name(self, args, kwargs, options):
            return f"{self.name} {args} {kwargs} {sorted(options)}"

        with sent_messages() as sent:
            register(app, add, shadow_name=shadow_name).apply_async((1,), {"y": 2}, countdown=3)
        return sent[0].headers["shadow"]

    def attributes(app, **options):
        task = app.task(**options)(add)
        return {
            "name": task.name,
            "__name__": task.__name__,
            "bases": [cls.__name__ for cls in type(task).__mro__[:3]],
            "own option": getattr(task, "own_option", "no such attribute"),
            "is registered": app.tasks[task.name] is not None,
            "calls": task(2, 3),
        }

    class Base:
        abstract = True

        def __call__(self, *args, **kwargs):
            return ["base", self.run(*args, **kwargs)]

    def with_base(app):
        base = type("Base", (app.Task,), {"abstract": True, "__call__": Base.__call__, "own_option": "of the base"})
        return attributes(app, base=base)

    def class_based(app):
        class Adder(app.Task):
            name = "own.Adder"

            def run(self, x, y):
                return [self.name, x + y]

        task = app.register_task(Adder())
        return {"name": task.name, "calls": task(2, 3), "is registered": app.tasks["own.Adder"] is task}

    def bound(app):
        def me(self, *args):
            return [type(self).__name__, self.name, *args]

        return app.task(me, bind=True, name="own.me")(1)

    def twice(app):
        first, second = (app.task(func, name="same") for func in (add, asynchronous(add)))
        return {"the first stays": second is first or app.tasks["same"].run is first.run}

    return {
        "typing": {
            "True": attempt(wrong_arguments),
            "False": attempt(lambda app: wrong_arguments(app, typing=False)),
            "strict_typing in the configuration": attempt(wrong_arguments, strict_typing=False),
            "a positional-only argument as a keyword": attempt(positional_only_as_a_keyword),
        },
        "shadow_name": with_app(shadow),
        "no option": with_app(attributes),
        "name": with_app(lambda app: attributes(app, name="own.name", own_option=1)),
        "base": with_app(with_base),
        "register_task": with_app(class_based),
        "bind": with_app(bound),
        "same name twice": with_app(twice),
        "repr": with_app(lambda app: repr(register(app, add)).partition(" at ")[0]),
    }


REQUEST = {
    "id": "the-id",
    "args": [1],
    "kwargs": {"y": 2},
    "retries": 0,
    "delivery_info": {"exchange": "", "routing_key": "own", "priority": 4},
}


def run_as_a_worker(task, request, args=(1,), kwargs=None):
    """Run a task with the function that a worker has for it. The task gets its own copy of the request."""
    request = deepcopy(request)
    build = trace.build_async_tracer if OURS and iscoroutinefunction(task.run) else trace.build_tracer
    settle(build(task.name, task, app=task.app)(request["id"], args, kwargs or {"y": 2}, request))


def both_kinds(program, conf=None):
    """Return the outcome of ``program(app, function that makes a task)`` for a sync and an async function."""
    outcomes = {}
    for kind, convert in KINDS.items():

        def make(app, func, convert=convert, **options):
            return register(app, convert(func), **options)

        outcomes[kind] = with_app(lambda app, make=make: program(app, make), **(conf or {}))
    return outcomes


class Handlers:
    """Note the calls of all handlers of a task."""

    calls = None

    def before_start(self, *args):
        self.calls.append(["before_start", *(describe(arg) for arg in args)])

    def on_success(self, *args):
        self.calls.append(["on_success", *(describe(arg) for arg in args)])

    def on_failure(self, *args):
        self.calls.append(["on_failure", *(describe(arg) for arg in args)])

    def on_retry(self, *args):
        self.calls.append(["on_retry", *(describe(arg) for arg in args)])

    def after_return(self, *args):
        self.calls.append(["after_return", *(describe(arg) for arg in args)])


@row("handlers of a task", about=[TASK])
def handlers_of_a_task():
    def succeed(self, x, y):
        return x + y

    def fail(self, x, y):
        raise ValueError("boom", x, y)

    def retry(self, x, y):
        raise self.retry(countdown=1, exc=KeyError("again"))

    def ignore(self, x, y):
        raise exceptions.Ignore

    def reject(self, x, y):
        raise exceptions.Reject("no", requeue=False)

    def handlers_of(func):
        def program(app, make):
            base = type("Base", (Handlers, app.Task), {"abstract": True, "calls": []})
            task = make(app, func, bind=True, base=base)
            with sent_messages():
                run_as_a_worker(task, REQUEST)
            return {call[0]: {"number": number, "arguments": call[1:]} for number, call in enumerate(base.calls)}

        return both_kinds(program)

    def handlers_in_the_process_of_the_caller(app, make):
        base = type("Base", (Handlers, app.Task), {"abstract": True, "calls": []})
        error = outcome_of(make(app, fail, bind=True, base=base).delay, 1, 2)
        return {"delay": type(error).__name__ if isinstance(error, EagerResult) else error} | {
            name: "called" for name, *_ in base.calls
        }

    eager = {"task_always_eager": True}
    return {
        **{func.__name__: handlers_of(func) for func in (succeed, fail, retry, ignore, reject)},
        "fail, eagerly": both_kinds(handlers_in_the_process_of_the_caller, eager),
        "fail, task_eager_propagates": both_kinds(
            handlers_in_the_process_of_the_caller, {**eager, "task_eager_propagates": True}
        ),
    }


@row("a receiver of task_prerun that raises")
def receivers_that_raise():
    def outcome_with(error):
        def program(app, make):
            calls = []

            def body(x, y):
                calls.append(x)

            def receiver(**_):
                raise error

            task = make(app, body)
            signals.task_prerun.connect(receiver, sender=task)
            try:
                with sent_messages() as sent:
                    run_as_a_worker(task, REQUEST)
            finally:
                signals.task_prerun.disconnect(receiver, sender=task)
            state = app.backend.get_task_meta("the-id")["status"]
            return {"the body runs": bool(calls), "state": state, "messages": len(sent)}

        return both_kinds(program)

    errors = (exceptions.Reject("no", requeue=False), exceptions.Ignore(), exceptions.Retry("later"), KeyError("boom"))
    return {type(error).__name__: outcome_with(error) for error in errors}


RETRIES = {
    "no argument": {},
    "countdown": {"countdown": 7},
    "countdown 0": {"countdown": 0},
    "eta": {"eta": NOW + timedelta(hours=1)},
    "args": {"args": (5, 6)},
    "kwargs": {"kwargs": {"y": 7}},
    "queue": {"queue": "other"},
    "priority": {"priority": 9},
    "time_limit": {"time_limit": 19, "soft_time_limit": 18},
    "expires": {"expires": 60},
    "exc": {"exc": KeyError("why")},
    "throw": {"throw": False},
    "max_retries": {"max_retries": 0},
    "max_retries, exc": {"max_retries": 0, "exc": KeyError("why")},
}


def retry_with(options, **request):
    """Return the message of a retry and what the backend has afterwards."""

    def again(self, x, y):
        self.retry(**options)
        return "goes on"

    def program(app, make):
        task = make(app, again, bind=True, max_retries=2, default_retry_delay=30)
        with sent_messages(at=NOW) as sent:
            run_as_a_worker(task, {**REQUEST, **request})
        meta = app.backend.get_task_meta("the-id")
        return {
            "state": meta["status"],
            "result": describe(meta["result"]),
            **brief_messages(sent),
        }

    return both_kinds(program)


@row("Task.retry()", about=[f"{TASK}.retry", TASK])
def retries_of_a_task():
    return {case: retry_with(options) for case, options in RETRIES.items()} | {
        "headers of a dead letter": retry_with(
            {}, headers={"x-death": [{"count": 1}], "x-first-death-queue": "q", "own": 1}
        ),
        "the last retry": retry_with({}, retries=1),
        "one retry too many": retry_with({}, retries=2),
        "one retry too many, exc": retry_with({"exc": KeyError("why")}, retries=2),
        "one retry too many, max_retries": retry_with({"max_retries": 5}, retries=2),
    }


FULL_REQUEST = {
    "retries": 1,
    "root_id": "root",
    "parent_id": "parent",
    "group": "group",
    "group_index": 3,
    "shadow": "another name",
    "timelimit": [9, 8],
    "expires": "2031-01-02T05:00:00+00:00",
    "reply_to": "reply",
    "ignore_result": True,
    "replaced_task_nesting": 2,
    "stamped_headers": ["stamp"],
    "stamps": {"stamp": "value"},
    "stamp": "value",
    "origin": "elsewhere",
    "own_header": "own",
    "callbacks": [{"task": "callback", "args": [], "kwargs": {}, "options": {}}],
    "errbacks": [{"task": "errback", "args": [], "kwargs": {}, "options": {}}],
    "chain": [{"task": "next", "args": [], "kwargs": {}, "options": {}}],
    "chord": {"task": "body", "args": [], "kwargs": {}, "options": {}},
}


@row("Task.retry() keeps what came with the message", about=[CONTEXT])
def retry_keeps():
    return {"as_execution_options": retry_with({"countdown": 5}, **FULL_REQUEST)}


@row("options for retries", about=[TASK])
def automatic_retries():
    def of_options(error=KeyError, retries=(0, 1, 5, 12), **options):
        def fail(x, y):
            raise error("boom")

        def program(app, make):
            task = make(app, fail, **options)
            found = {}
            for number in retries:
                with sent_messages(at=NOW) as sent, pytest.MonkeyPatch.context() as patch:
                    patch.setattr("random.randrange", lambda stop: stop // 3)
                    run_as_a_worker(task, {**REQUEST, "id": f"id-{number}", "retries": number})
                found[f"after {number} retries"] = [
                    app.backend.get_task_meta(f"id-{number}")["status"],
                    *(message.headers["eta"] for message in sent),
                ]
            return found

        return both_kinds(program)

    keys = {"autoretry_for": (KeyError,)}
    return {
        "none": of_options(),
        "autoretry_for": of_options(**keys),
        "autoretry_for, a base class": of_options(autoretry_for=(LookupError,)),
        "autoretry_for, another error": of_options(ValueError, **keys),
        "dont_autoretry_for": of_options(autoretry_for=(Exception,), dont_autoretry_for=(KeyError,)),
        "max_retries": of_options(max_retries=1, **keys),
        "max_retries, no limit": of_options(max_retries=None, **keys),
        "default_retry_delay": of_options(default_retry_delay=11, **keys),
        "retry_kwargs": of_options(retry_kwargs={"max_retries": 6, "countdown": 2}, **keys),
        "retry_backoff": of_options(max_retries=99, retry_backoff=True, **keys),
        "retry_backoff, a number": of_options(max_retries=99, retry_backoff=3, **keys),
        "retry_backoff_max": of_options(max_retries=99, retry_backoff=True, retry_backoff_max=20, **keys),
        "retry_jitter": of_options(max_retries=99, retry_backoff=True, retry_jitter=False, **keys),
        "override_max_retries": of_options(override_max_retries=1, max_retries=99, **keys),
    }


@row("log of a task that ends", about=[TASK])
def log_of_a_task():
    def succeed(self, x, y):
        return "a long result " * 5

    def fail(self, x, y):
        raise KeyError("boom")

    def retry(self, x, y):
        raise self.retry(exc=KeyError("again"))

    def ignore(self, x, y):
        raise exceptions.Ignore

    def reject(self, x, y):
        raise exceptions.Reject("no", requeue=False)

    def log_of(func, **options):
        def program(app, make):
            records = []
            handler = logging.Handler()
            handler.emit = records.append
            logger = logging.getLogger("celery.app.trace")
            logger.addHandler(handler)
            level = logger.level
            logger.setLevel(logging.DEBUG)
            try:
                with sent_messages():
                    run_as_a_worker(make(app, func, bind=True, **options), REQUEST)
            finally:
                logger.removeHandler(handler)
                logger.setLevel(level)
            return [
                [
                    record.levelname,
                    re.sub(r"[\d.e-]+s:", "<seconds>s:", record.getMessage().splitlines()[0]),
                    "with traceback" if record.exc_info else "without",
                ]
                for record in records
            ]

        return both_kinds(program)

    return {
        "resultrepr_maxsize": log_of(succeed, resultrepr_maxsize=20),
        "fails": log_of(fail),
        "throws": log_of(fail, throws=(LookupError,)),
        "retry": log_of(retry),
        "Ignore": log_of(ignore),
        "Reject": log_of(reject),
    }


@row("request of a task", about=[CONTEXT])
def request_of_a_task():
    def program(app, make):
        seen = {}

        def look(self, x, y=2):
            request = self.request
            seen.update({name: describe(getattr(request, name)) for name in names_of(Context)})
            seen["get"] = [describe(request.get(name, "default")) for name in ("id", "own_header", "no_such_name")]

        def names_of(cls):
            return sorted(n for n in dir(cls) if not n.startswith("_") and not callable(getattr(cls, n)))

        task = make(app, look, bind=True)

        def after(run):
            seen.clear()
            settle(run())
            return dict(seen)

        return {
            "called directly": after(lambda: task(1)),
            "apply()": after(lambda: task.apply((1,), task_id="the-id", retries=1)),
            "from a small message": after(lambda: run_as_a_worker(task, REQUEST)),
            "from a full message": after(lambda: run_as_a_worker(task, {**REQUEST, **FULL_REQUEST})),
        }

    return both_kinds(program)


@row("methods of a request", about=[CONTEXT])
def methods_of_a_request():
    request = Context({"id": "1", "timelimit": [9, 8], "own": 2})
    outcome = {
        "__init__": sorted(name for name in vars(request) if not name.startswith("_")),
        "headers": request.headers,
        "time_limit": [request.time_limit, request.soft_time_limit],
    }
    request.update({"id": "2"}, timelimit=None)
    outcome["update"] = [request.id, request.time_limit, request.soft_time_limit]
    request.clear()
    outcome["clear"] = [request.id, vars(request)]
    outcome["children"] = [request.children, request.children is request.children]
    return {"a request": outcome}


@row("what a task does with itself", about=[TASK])
def methods_of_a_task():
    def program_of(body, **request):
        def program(app, make):
            found = {}

            def run(self, x, y):
                result = body(self, app.tasks["tasks.other"])
                if isawaitable(result):
                    return result
                found["returns"] = describe(result)
                return "goes on"

            def other(z):
                return z

            register(app, other)
            task = make(app, run, bind=True)
            with sent_messages(at=NOW) as sent:
                run_as_a_worker(task, {**REQUEST, **request})
            meta = app.backend.get_task_meta("the-id")
            found["backend"] = [meta["status"], describe(meta["result"])]
            events = [message.body for message in sent if isinstance(message.body, dict)]
            for event in events:
                found["event"] = {**event, **dict.fromkeys(("hostname", "timestamp", "pid"), "...")}
            return found | brief_messages(message for message in sent if message.body not in events)

        return both_kinds(program)

    def subtasks(self, other):
        other.delay(3)
        other.delay(4)
        return [child.id == self.request.children[n].id for n, child in enumerate(self.request.children)]

    def push_and_pop(self, other):
        self.push_request(id="pushed")
        pushed = self.request.id
        self.pop_request()
        return [pushed, self.request.id]

    def replace(self, signature):
        return self.areplace(signature) if iscoroutinefunction(self.run) else self.replace(signature)

    linked = {"callbacks": FULL_REQUEST["callbacks"], "errbacks": FULL_REQUEST["errbacks"]}
    member = {name: FULL_REQUEST[name] for name in ("group", "group_index")}
    family = {name: FULL_REQUEST[name] for name in ("root_id", "parent_id")}
    in_a_chord = {"chord": FULL_REQUEST["chord"], **member, **family}
    last = {"task_id": "next-id", "chord": FULL_REQUEST["chord"], "group_id": "group", "group_index": 3}
    in_a_chain = {"chain": [{**FULL_REQUEST["chain"][0], "options": last}], **family}
    return {
        "update_state": program_of(lambda self, other: self.update_state(state="PROGRESS", meta={"done": 1})),
        "update_state, task_id": program_of(lambda self, other: self.update_state("other", "PROGRESS", {"done": 1})),
        "send_event": program_of(lambda self, other: self.send_event("task-own", retry=False, field=1)),
        "replace": program_of(lambda self, other: replace(self, other.s(5))),
        "replace, links": program_of(lambda self, other: replace(self, other.s(5)), **linked),
        "replace, in a chord": program_of(lambda self, other: replace(self, other.s(5)), **in_a_chord),
        "replace, in a chain of a chord": program_of(lambda self, other: replace(self, other.s(5)), **in_a_chain),
        "replace, a chain in a chord": program_of(
            lambda self, other: replace(self, other.s(5) | other.s()), **in_a_chord
        ),
        "replace, a chain in a chain of a chord": program_of(
            lambda self, other: replace(self, other.s(5) | other.s()), **in_a_chain
        ),
        "replace, a group": program_of(lambda self, other: replace(self, group(other.s(1), other.s(2)))),
        "add_trail": program_of(lambda self, other: self.add_trail(other.AsyncResult("child")).id),
        "trail": program_of(subtasks)["sync body"],
        "trail, without a result": program_of(subtasks, ignore_result=True)["sync body"],
        "push_request": program_of(push_and_pop),
        "pop_request": program_of(push_and_pop),
        "signature_from_request": program_of(lambda self, other: dict(self.signature_from_request(countdown=3))),
        "AsyncResult": program_of(lambda self, other: self.AsyncResult("other").id),
        "backend": program_of(lambda self, other: self.backend is self.app.backend),
        "app": program_of(lambda self, other: self.app.main),
        "request_stack": program_of(lambda self, other: self.request_stack.top is self.request),
        "MaxRetriesExceededError": program_of(lambda self, other: self.MaxRetriesExceededError.__name__),
        "OperationalError": program_of(lambda self, other: self.OperationalError.__name__),
    }
