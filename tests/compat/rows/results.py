"""What a caller sees of a result, and which exceptions reach it."""

import pickle
from datetime import datetime

from celery import _state, exceptions, states
from celery.app.task import Context
from celery.canvas import group
from celery.result import (
    AsyncResult,
    EagerResult,
    GroupResult,
    ResultSet,
    allow_join_result,
    assert_will_not_block,
    denied_join_result,
    result_from_tuple,
)
from kombu.exceptions import OperationalError

from . import row, settle, with_app
from .messages import sent_messages
from .settings import add, register
from .signals import describe

ASYNC_RESULT = "celery.result.AsyncResult"
RESULT_SET = "celery.result.ResultSet"
GROUP_RESULT = "celery.result.GroupResult"
EAGER_RESULT = "celery.result.EagerResult"
TASK = "celery.app.task.Task"
SOON = {"timeout": 0.01, "interval": 0.002}


class OwnError(Exception):
    """An exception of the user's own."""


class OwnErrorWithOwnArguments(Exception):
    """One that cannot be made again from its ``args``."""

    def __init__(self, first, second):
        super().__init__(f"{first} and {second}")
        self.first = first


class CannotBeStored:
    def __repr__(self):
        return "<cannot be stored>"

    def __reduce__(self):
        raise TypeError


def seen(func, *args, **kwargs):
    """Return what a call returns or raises, with the arguments of the exception."""
    try:
        return describe_result(settle(func(*args, **kwargs)))
    except Exception as exc:
        return f"raises {describe(exc)}"


def call(make, name):
    """Return a function that looks a method up only when it is called: a missing one is then a result too."""

    def method(*args, **kwargs):
        return getattr(make(), name)(*args, **kwargs)

    return method


def describe_result(value):
    if isinstance(value, (list, tuple)):
        return [describe_result(item) for item in value]
    if isinstance(value, (AsyncResult, ResultSet)):
        return repr(value)
    if isinstance(value, datetime):
        return f"datetime, tzinfo={value.tzinfo}"
    return describe(value) if isinstance(value, BaseException) else value


def store(backend, task_id, state, value=None, **request):
    """Put the result of a task into the backend with the method that a worker uses for it."""
    request = Context(id=task_id, task="tasks.add", args=[1], kwargs={"y": 2}, hostname="w@h", retries=1, **request)
    if state == states.STARTED:
        settle(backend.mark_as_started(task_id, pid=1, hostname="w@h"))
    elif state == states.SUCCESS:
        settle(backend.mark_as_done(task_id, value, request=request))
    elif state == states.FAILURE:
        settle(backend.mark_as_failure(task_id, value, traceback="the traceback", request=request))
    elif state == states.RETRY:
        settle(backend.mark_as_retry(task_id, value, traceback="the traceback", request=request))
    elif state == states.REVOKED:
        settle(backend.mark_as_revoked(task_id, value, request=request))
    elif state != states.PENDING:
        settle(backend.store_result(task_id, value, state, request=request))


STATES = {
    states.PENDING: None,
    states.STARTED: None,
    states.SUCCESS: 3,
    states.FAILURE: KeyError("boom"),
    states.RETRY: KeyError("again"),
    states.REVOKED: "revoked",
    "PROGRESS": {"done": 1},
}
ATTRIBUTES = [
    *("id", "task_id", "parent", "children", "state", "status", "result", "info", "traceback", "date_done"),
    *("name", "args", "kwargs", "worker", "retries", "queue", "ignored", "supports_native_join"),
]


@row("a result in each state", about=[ASYNC_RESULT])
def results_in_each_state():
    def program(app, state, value):
        store(app.backend, "the-id", state, value, delivery_info={"routing_key": "celery"})

        def result(**options):
            return app.AsyncResult("the-id", **options)

        return {
            **{name: seen(lambda name=name: getattr(result(), name)) for name in ATTRIBUTES},
            "ready": seen(call(result, "ready")),
            "successful": seen(call(result, "successful")),
            "failed": seen(call(result, "failed")),
            "exists": seen(call(result, "exists")),
            "get": seen(call(result, "get"), **SOON),
            "get, propagate": seen(call(result, "get"), propagate=False, **SOON),
            "get_leaf": seen(call(result, "get_leaf")) if state in states.READY_STATES else "would wait",
            "collect": seen(lambda: list(result().collect(timeout=0.01))) if state == states.SUCCESS else "would wait",
            "iterdeps": seen(lambda: list(result().iterdeps(intermediate=True))),
            "maybe_throw": seen(call(result, "maybe_throw")),
            "maybe_throw, propagate": seen(call(result, "maybe_throw"), propagate=False),
            "throw": seen(call(result, "throw"), ValueError("thrown")),
        }

    return {
        state: with_app(lambda app, state=state, value=value: program(app, state, value), result_extended=True)
        for state, value in STATES.items()
    }


@row("what results can do", about=[ASYNC_RESULT, "celery.result.ResultBase"])
def methods_of_a_result():
    def program(app):
        store(app.backend, "child", states.SUCCESS, 2)
        parent, child = app.AsyncResult("parent"), app.AsyncResult("child")
        store(app.backend, "with children", states.SUCCESS, 1, children=[child])
        result = app.AsyncResult("the-id", parent=parent)
        tree = app.AsyncResult("with children")

        def then(times=1):
            calls, other = [], app.AsyncResult("called back")
            chained = other.then(lambda value: calls.append(describe_result(value)) or "returned")
            chained.then(lambda value: calls.append(describe_result(value)))
            store(app.backend, other.id, states.SUCCESS, 4)
            other.get(**SOON)
            for _ in range(times - 1):
                other.on_ready(other)
            return calls

        def forget():
            before = child.state
            settle(child.forget())
            return [before, child.state, app.AsyncResult("child").state]

        return {
            "str": str(result),
            "repr": repr(result),
            "equality": [result == app.AsyncResult("the-id"), result == "the-id", result == parent, result != parent],
            "hash": hash(result) == hash("the-id"),
            "parent": seen(lambda: result.parent),
            "as_tuple": result.as_tuple(),
            "as_list": result.as_list(),
            "pickled": seen(
                lambda: [pickle.loads(pickle.dumps(result)).id, pickle.loads(pickle.dumps(result)).parent.id]
            ),
            "children": seen(lambda: tree.children),
            "iterdeps": seen(lambda: list(tree.iterdeps())),
            "collect": seen(lambda: list(tree.collect(timeout=0.01))),
            "collect, intermediate": seen(lambda: list(tree.collect(intermediate=True, timeout=0.01))),
            "get_leaf": seen(call(lambda: tree, "get_leaf")),
            "graph": seen(lambda: str(tree.graph).splitlines()),
            "build_graph": seen(lambda: len(tree.build_graph(intermediate=True))),
            "then": seen(then),
            "then, on_ready again": len(then(2)),
            "on_ready": seen(lambda: type(result.on_ready).__name__),
            "forget": seen(forget),
            "TimeoutError": [
                result.TimeoutError is exceptions.TimeoutError,
                issubclass(result.TimeoutError, TimeoutError),
            ],
            "app": result.app is app,
            "backend": result.backend is app.backend,
        }

    return {"a result": with_app(program)}


@row("callbacks of get()", about=[ASYNC_RESULT, RESULT_SET])
def callbacks_of_get():
    def program(app):
        for number in (1, 2):
            store(app.backend, str(number), states.SUCCESS, number)
        found = {}
        for name, result in (
            ("AsyncResult", app.AsyncResult("1")),
            ("ResultSet", app.ResultSet([app.AsyncResult("1"), app.AsyncResult("2")])),
        ):
            called = []
            value = seen(
                call(lambda: result, "get"),
                callback=lambda *args, called=called: called.append(describe_result(args)),
                **SOON,
            )
            found[name] = {"get": value, "callback": sorted(called)}
        cached, called = app.AsyncResult("1"), []
        cached.get(**SOON)
        cached.get(callback=lambda *args: called.append(describe_result(args)), propagate=False, **SOON)
        return {**found, "AsyncResult, cached": called}

    return {"callback": with_app(program)}


@row("waiting for a result inside a task", about=[ASYNC_RESULT, RESULT_SET])
def waiting_inside_a_task():
    def program(app):
        store(app.backend, "1", states.SUCCESS, 1)
        results = {"get": app.AsyncResult("1"), "join": app.ResultSet([app.AsyncResult("1")])}

        def calls():
            return {name: seen(getattr(result, name), **SOON) for name, result in results.items()} | {
                "disable_sync_subtasks": seen(results["get"].get, disable_sync_subtasks=False, **SOON),
                "get of an eager result": seen(EagerResult("1", 1, states.SUCCESS).get),
            }

        _state._set_task_join_will_block(True)
        found = {"in a task": calls(), "assert_will_not_block": seen(assert_will_not_block)}
        with allow_join_result():
            found["allow_join_result"] = calls()
            with denied_join_result():
                found["denied_join_result"] = calls()
        return found

    return {"get": with_app(program)}


def members_of(app, **values):
    """Return results, each with a state and a value in the backend."""
    for name, value in values.items():
        state = states.FAILURE if isinstance(value, Exception) else states.SUCCESS
        store(app.backend, name, value if value in STATES else state, value)
    return [app.AsyncResult(name) for name in values]


SETS = {
    "all done": {"a": 1, "b": 2},
    "one waits": {"a": 1, "b": states.PENDING},
    "one failed": {"a": 1, "b": KeyError("boom"), "c": 3},
    "one failed, one waits": {"a": KeyError("boom"), "b": states.PENDING},
    "empty": {},
}


@row("a set of results", about=[RESULT_SET, GROUP_RESULT])
def sets_of_results():
    def program(app, values, make):
        def results():
            return make(app, members_of(app, **values))

        def joined(name, **options):
            return seen(call(results, name), **SOON, **options)

        return {
            "ready": seen(call(results, "ready")),
            "successful": seen(call(results, "successful")),
            "failed": seen(call(results, "failed")),
            "waiting": seen(call(results, "waiting")),
            "completed_count": seen(call(results, "completed_count")),
            "get": joined("get"),
            "get, propagate": joined("get", propagate=False),
            "join": joined("join"),
            "join, propagate": joined("join", propagate=False),
            "join_native": joined("join_native"),
            "join_native, propagate": joined("join_native", propagate=False),
            "iter_native": seen(
                lambda: sorted((id, describe_result(meta["result"])) for id, meta in results().iter_native(**SOON))
            )
            if states.PENDING not in values.values()
            else "would wait",
            "maybe_throw": seen(call(results, "maybe_throw")),
            "supports_native_join": seen(lambda: results().supports_native_join),
            "bool and len": [bool(results()), len(results())],
        }

    kinds = {
        "ResultSet": lambda app, results: app.ResultSet(results),
        "GroupResult": lambda app, results: app.GroupResult("the-group", results),
    }
    return {
        f"{kind}, {case}": with_app(lambda app, values=values, make=make: program(app, values, make))
        for kind, make in kinds.items()
        for case, values in SETS.items()
    }


@row("what sets of results can do", about=[RESULT_SET, GROUP_RESULT])
def methods_of_a_set():
    def program(app):
        def after(name, *args):
            results = app.ResultSet(members_of(app, a=1, b=2))
            outcome = seen(getattr(results, name), *args)
            return [outcome, [result.id for result in results.results]]

        def forget():
            results = app.ResultSet(members_of(app, a=1, b=2))
            settle(results.forget())
            return [app.AsyncResult(name).state for name in "ab"]

        def then():
            called, results = [], app.ResultSet(members_of(app, a=1, b=2))
            results.then(lambda result: called.append(len(result)))
            for result in results:
                result.on_ready(result)
            return called

        third = app.AsyncResult("c")
        results = app.ResultSet(members_of(app, a=1, b=2))
        return {
            "add": after("add", third),
            "add, twice, results": after("add", app.AsyncResult("a")),
            "remove": after("remove", app.AsyncResult("a")),
            "remove, an id": after("remove", "a"),
            "remove, a stranger": after("remove", third),
            "discard": after("discard", app.AsyncResult("a")),
            "discard, a stranger": after("discard", third),
            "update": after("update", [third]),
            "clear": after("clear"),
            "forget": forget(),
            "then": seen(then),
            "on_ready": type(results.on_ready).__name__,
            "iteration": [result.id for result in results],
            "index": [results[0].id, results[1].id, seen(lambda: results[2])],
            "equality": [results == app.ResultSet(list(results)), results == app.ResultSet([]), results == 1],
            "repr": repr(results),
            "app": results.app is app,
            "backend": results.backend is app.backend,
        }

    return {"a set": with_app(program)}


@row("the result of a group", about=[GROUP_RESULT])
def results_of_a_group():
    def program(app):
        made = app.GroupResult("the-group", members_of(app, a=1, b=2), parent=app.AsyncResult("parent"))

        def restored():
            result = settle(app.GroupResult.restore("the-group"))
            return result and [type(result).__name__, repr(result), result == made, describe_result(result.parent)]

        found = {
            "id": made.id,
            "parent": repr(made.parent),
            "children": repr(made.children),
            "results": repr(made.results),
            "str and repr": [str(made), repr(made)],
            "as_tuple": made.as_tuple(),
            "equality": [
                made == app.GroupResult("the-group", made.results, parent=made.parent),
                made == app.GroupResult("the-group", made.results),
                made == app.GroupResult("other", made.results, parent=made.parent),
            ],
            "restore, before it was saved": restored(),
        }
        with sent_messages():
            of_a_group = group(app.signature("a"), app.signature("b")).apply_async()
        settle(made.save())
        found["save"] = found["restore"] = restored()
        found["restore, GroupResult"] = repr(settle(GroupResult.restore("the-group", app=app)))
        settle(made.delete())
        found["delete"] = restored()
        settle(of_a_group.save())
        found["restore, of a group"] = settle(app.GroupResult.restore(of_a_group.id)) == of_a_group
        found["result_from_tuple"] = [
            result_from_tuple(made.as_tuple(), app=app) == made,
            repr(result_from_tuple(app.AsyncResult("1"), app=app)),
            repr(result_from_tuple(app.AsyncResult("1", parent=app.AsyncResult("2")).as_tuple(), app=app).parent),
            repr(result_from_tuple([["1", None], None], app=app)),
        ]
        return found

    return {"a group": with_app(program)}


@row("an eager result", about=[EAGER_RESULT])
def eager_results():
    def program(app, state, value):
        result = EagerResult("the-id", value, state, traceback="the traceback" if state != states.SUCCESS else None)
        called = []
        return {
            "id": result.id,
            "result": seen(lambda: result.result),
            "state": result.state,
            "status": result.status,
            "traceback": result.traceback,
            "ready": seen(call(lambda: result, "ready")),
            "successful": seen(call(lambda: result, "successful")),
            "failed": seen(call(lambda: result, "failed")),
            "exists": seen(call(lambda: result, "exists")),
            "get": seen(call(lambda: result, "get")),
            "get, propagate": seen(call(lambda: result, "get"), propagate=False),
            "then": [seen(call(lambda: result, "then"), called.append), len(called)],
            "on_ready": type(getattr(result, "on_ready", None)).__name__,
            "revoke": [seen(call(lambda: result, "revoke")), result.state],
            "forget": seen(call(lambda: result, "forget")),
            "supports_native_join": seen(lambda: result.supports_native_join),
            "repr": repr(result),
        }

    return {
        state: with_app(lambda app, state=state, value=value: program(app, state, value))
        for state, value in STATES.items()
        if state in states.READY_STATES or state == states.RETRY
    }


ERRORS = {
    "built in": KeyError("boom", 1),
    "without arguments": ValueError(),
    "own": OwnError("boom", 1),
    "own arguments": OwnErrorWithOwnArguments("one", "two"),
    "cannot be stored": OwnError(CannotBeStored()),
    "OSError": OSError(2, "no file"),
    "Retry": exceptions.Retry("why", KeyError("boom"), 5),
    "Ignore": exceptions.Ignore("why"),
    "Reject": exceptions.Reject("why", requeue=True),
    "SoftTimeLimitExceeded": exceptions.SoftTimeLimitExceeded(3),
    "TimeLimitExceeded": exceptions.TimeLimitExceeded(3),
    "WorkerLostError": exceptions.WorkerLostError("lost", 9),
    "Terminated": exceptions.Terminated(9),
    "TaskRevokedError": exceptions.TaskRevokedError("revoked"),
    "NotRegistered": exceptions.NotRegistered("tasks.add"),
    "MaxRetriesExceededError": exceptions.MaxRetriesExceededError("too often", task_args=(1,), task_kwargs={"y": 2}),
    "ChordError": exceptions.ChordError("chord"),
    "TimeoutError": exceptions.TimeoutError("late"),
    "OperationalError": OperationalError("broker"),
    "BackendStoreError": exceptions.BackendStoreError("store", state="FAILURE", task_id="1"),
    "BackendGetMetaError": exceptions.BackendGetMetaError("get", task_id="1"),
}


@row("exceptions that reach the caller")
def exceptions_of_a_task():
    def program(app, error):
        store(app.backend, "the-id", states.FAILURE, error)
        try:
            app.AsyncResult("the-id").get(**SOON)
        except Exception as exc:
            return {
                "module": type(exc).__module__.partition(".")[0].replace("billiard", "celery"),
                "class": type(exc).__qualname__,
                "bases": [cls.__name__ for cls in type(exc).__mro__[1:-1]],
                "args": [describe(arg) for arg in exc.args],
                "str": str(exc),
                "cause": describe(exc.__cause__),
            }

    return {
        serializer: {
            name: with_app(
                lambda app, error=error: program(app, error),
                result_serializer=serializer,
                accept_content=[serializer],
            )
            for name, error in ERRORS.items()
        }
        for serializer in ("json", "pickle")
    }


@row("exceptions of Celery")
def exceptions_of_celery():
    def described(error):
        attributes = {name: describe(getattr(error, name)) for name in sorted(vars(error)) if not name.startswith("__")}
        return {"str": str(error), "repr": repr(error), "args": [describe(arg) for arg in error.args], **attributes}

    def program(error):
        return {"as made": described(error), "pickled": described(pickle.loads(pickle.dumps(error)))}

    retries = {
        "Retry, no arguments": exceptions.Retry(),
        "Retry, message": exceptions.Retry("why"),
        "Retry, exc": exceptions.Retry(exc=KeyError("boom")),
        "Retry, eta": exceptions.Retry("why", when=datetime(2031, 1, 1)),
        "Reject, no arguments": exceptions.Reject(),
    }
    celery_errors = {name: error for name, error in ERRORS.items() if hasattr(exceptions, name)}
    return {
        name: with_app(lambda app, error=error: program(error)) for name, error in {**celery_errors, **retries}.items()
    }


@row("old names of methods", about=[TASK, ASYNC_RESULT, EAGER_RESULT, RESULT_SET])
def old_names_of_methods():
    def program(app):
        task = register(app, add)
        store(app.backend, "failed", states.FAILURE, KeyError("boom"))
        results = {
            "AsyncResult": app.AsyncResult("failed"),
            "EagerResult": EagerResult("eager", KeyError("boom"), states.FAILURE),
            "ResultSet": app.ResultSet([app.AsyncResult("failed")]),
        }
        return {
            "wait": {kind: seen(results[kind].wait, **SOON) for kind in ("AsyncResult", "EagerResult")},
            "maybe_reraise": {kind: seen(result.maybe_reraise) for kind, result in results.items()},
            "subtask": dict(task.subtask((1, 2), countdown=3)),
            "subtask_from_request": repr(task.subtask_from_request(Context(id="1", args=[1], kwargs={"y": 2}))),
            "get_status": app.backend.get_status("failed"),
        }

    return {"a program": with_app(program)}
