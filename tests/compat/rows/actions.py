"""What a running worker and a publishing app do, where another row only sees a stored value."""

import asyncio
import tempfile
import threading
import time
from contextlib import suppress
from functools import partial
from unittest.mock import AsyncMock, Mock, patch

import pytest
from celery import chain, chord, current_app, group, signals
from celery.worker.consumer import delayed_delivery
from kombu.transport import memory

from . import OURS, clean_slate, effect, make_app, once, outcome_of, row, settle, with_app
from .messages import sent_messages
from .settings import add, nothing, register
from .signals import Listener, running_worker
from .worker_settings import create_consumer

CONTENT = {"json": "a JSON message", "pickle": "a pickled message"}


def wait_until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "nothing happened"
        time.sleep(0.005)


def total(numbers):
    return sum(numbers)


def unchanged(value):
    return value


def broken(*args):
    raise KeyError("broken")


def noted(app, notes):
    """Register a task that writes down with what it was called."""

    def note(*args, **kwargs):
        notes.append([describe(arg) for arg in args] + ([kwargs] if kwargs else []))

    return register(app, note)


def describe(value):
    if isinstance(value, (Exception, dict)) or type(value).__name__ in {"Context", "str"}:
        return type(value).__name__
    return value


@once
def canvas_on_a_worker():
    with clean_slate():
        app, notes = make_app(result_extended=True), []
        plus, fail, summed, same = (register(app, func) for func in (add, broken, total, unchanged))
        note = noted(app, notes)
        twice = chain(plus.s(1, 1), plus.s(1))
        programs = {
            "a task": partial(plus.delay, 1, 2),
            "a chain": chain(plus.s(1, 2), plus.s(3), plus.s(4)).delay,
            "a chain, in its other form": (plus.s(1, 2) | plus.s(3)).apply_async,
            "a chain, first arguments given later": lambda: chain(plus.s(3), plus.s(4)).delay(5),
            "a group": lambda: group(plus.s(i, i) for i in range(3)).delay(),
            "a group of chains": lambda: group(chain(plus.s(1, 1), plus.s(1)), plus.s(5, 5)).delay(),
            "a chord": lambda: chord([plus.s(i, i) for i in range(3)])(summed.s()),
            "a chord with an immutable body": lambda: chord([plus.s(1, 1)])(plus.si(7, 7)),
            "a group in a chain": lambda: chain(plus.s(1, 1), group(plus.s(1), plus.s(2)), summed.s()).delay(),
            "a chord in a chain": lambda: chain(group(plus.s(1, 1), plus.s(2, 2)), summed.s(), plus.s(1)).delay(),
            "an empty group": group([]).delay,
            "chunks": lambda: plus.chunks([(1, 1), (2, 2), (3, 3)], 2).group().delay(),
            "map": lambda: summed.map([[1, 2], [3]]).delay(),
            "starmap": lambda: plus.starmap([(1, 2), (3, 4)]).delay(),
            "a failing task": fail.delay,
            "a failing chain": lambda: chain(plus.s(1, 1), fail.s(), plus.s(1)).delay(),
            "a failing group": lambda: group(plus.s(1, 1), fail.s()).delay(),
        }
        found = {}
        with running_worker(app):
            for case, program in programs.items():
                result = program()
                found[case] = outcome_of(result.get, timeout=10, interval=0.01)
            result = chord([plus.s(1, 1), fail.s()])(summed.s())
            wait_until(result.ready)
            found["a failing chord"] = type(app.backend.get_result(result.id)).__name__
            result = chain(plus.s(1, 1), fail.s(), plus.s(1)).delay()
            found["states of a failing chain"] = [
                outcome_of(node.get, timeout=10, interval=0.01) for node in (result.parent, result.parent.parent)
            ]
            found["a chain sent twice"] = len({twice.delay().id for _ in range(2)})
            for case, send in {
                "link": lambda: plus.apply_async((1, 2), link=note.s("linked")),
                "link_error": lambda: fail.apply_async(link_error=note.si("failed")),
                "link_error with its arguments": lambda: fail.apply_async(link_error=note.s()),
                "link_error of a chain": lambda: chain(plus.s(1, 1), fail.s()).apply_async(link_error=note.si("chain")),
                "link_error of a chord": lambda: chord([fail.s()])(summed.s().on_error(note.si("chord"))),
                "link_error, a chain": lambda: fail.apply_async(link_error=chain(same.s(), note.s())),
            }.items():
                notes.clear()
                send()
                with suppress(AssertionError):
                    wait_until(lambda: notes, seconds=2)
                found[case] = list(notes[0]) if notes else "nothing runs"
        return found


@row("canvas on a worker")
def results_of_canvas():
    return canvas_on_a_worker()


@row("tasks in a queue that is added while the worker runs")
def added_queues():
    cases = {
        "a name": {},
        "exchange and routing key": {"exchange": "other", "exchange_type": "topic", "routing_key": "key.#"},
        "options": {"options": {"queue_durable": False, "exchange_durable": False}},
    }
    with clean_slate():
        app, found = make_app(), {}
        task = register(app, add)
        with running_worker(app):
            for number, (case, options) in enumerate(cases.items()):
                (answer,) = app.control.add_consumer(f"added {number}", reply=True, limit=1, timeout=10, **options)
                result = task.apply_async((1, 2), queue=f"added {number}")
                found[case] = {
                    "answer of the worker": [name for reply in answer.values() for name in reply],
                    "result": outcome_of(result.get, timeout=2, interval=0.01),
                }
    return found


@effect("messages that the worker refuses", accept_content=[["json", "pickle"], ["pickle"]])
def content_that_a_worker_accepts(app):
    task = register(app, add)
    with (
        Listener(["task_success", "task_rejected"]) as listener,
        patch("celery.worker.consumer.consumer.crit", lambda *args, **kwargs: listener.heard.append(("refused", args))),
        running_worker(app),
    ):
        found = {}
        for serializer, name in CONTENT.items():
            before = len(listener.heard)
            task.apply_async((1, 2), serializer=serializer)
            wait_until(lambda before=before: len(listener.heard) > before)
            found[name] = "runs" if listener.heard[-1][0] == "task_success" else "refused"
        return found


@effect("what the broker is told", given={"worker_concurrency": 3}, worker_prefetch_multiplier=[1, 2, 0])
def prefetch_count_of_the_broker(app):
    counts, original = [], memory.Channel.basic_qos

    def basic_qos(self, *args, **kwargs):
        counts.append(kwargs.get("prefetch_count", args[-2] if len(args) == 3 else args[0] if args else None))
        return original(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as change:
        change.setattr(memory.Channel, "basic_qos", basic_qos)
        with running_worker(app) as worker:
            return {"as calculated": counts[0] == worker.consumer.initial_prefetch_count, "no limit": counts[0] == 0}


@effect("the worker's connection", broker_heartbeat=[7])
def heartbeat_of_the_connection(app):
    class Connected(Exception):
        pass

    consumer, given = create_consumer(app), []

    def connect(heartbeat=None):
        given.append(heartbeat)
        raise Connected

    app.connection_for_read = connect
    outcome_of(consumer.connect)
    return given


def slow():
    for _ in range(1000):
        time.sleep(0.01)


async def slow_async():
    await asyncio.sleep(10)


@row("time limits stop a task")
def time_limits():
    def state(func, **options):
        with clean_slate(), tempfile.TemporaryDirectory() as folder:
            app = make_app(result_backend=f"file://{folder}", worker_concurrency=1, **options.pop("conf", {}))
            task = register(app, func)
            pool = {} if OURS else {"pool": "prefork"}
            with running_worker(app, **pool):
                result = task.apply_async(**options)
                wait_until(result.ready)
                return [result.state, type(result.result).__name__]

    return {
        kind: {
            "soft_time_limit": outcome_of(state, func, soft_time_limit=0.1),
            "task_soft_time_limit": outcome_of(state, func, conf={"task_soft_time_limit": 0.1}),
            "time_limit": outcome_of(state, func, time_limit=0.1),
            "task_time_limit": outcome_of(state, func, conf={"task_time_limit": 0.1}),
        }
        for kind, func in {"sync body": slow, "async body": slow_async if OURS else slow}.items()
    }


@effect("message", task_time_limit=[9], task_soft_time_limit=[8])
def time_limits_in_a_message(app):
    with sent_messages() as sent:
        register(app, add).delay()
        register(app, add, time_limit=5).delay()
    return [message.headers["timelimit"] for message in sent]


@row("receivers of the publish signals", "before_task_publish", "after_task_publish")
def receivers_of_publish_signals():
    def program(app):
        task, seen = register(app, add), {}

        def before(headers=None, body=None, properties=None, **_):
            headers["added"] = "by a receiver"
            seen["before_task_publish"] = {
                "in the thread of the caller": threading.current_thread() is caller,
                "current_app": current_app.main,
            }

        def after(**_):
            signals.after_task_publish.disconnect(after)
            seen["after_task_publish"] = {
                "in the thread of the caller": threading.current_thread() is caller,
                "can send a task": type(outcome_of(task.delay)).__name__,
            }

        caller = threading.current_thread()
        signals.before_task_publish.connect(before)
        signals.after_task_publish.connect(after)
        try:
            with sent_messages() as sent:
                task.delay()
        finally:
            signals.before_task_publish.disconnect(before)
        return seen | {"headers": sent[0].headers.get("added")}

    return with_app(program)


@row("receivers of worker_ready")
def receiver_of_worker_ready():
    def program(app):
        task, errors = register(app, add), []

        def ready(**_):
            try:
                task.delay()
            except Exception as exc:
                errors.append(type(exc).__name__)

        signals.worker_ready.connect(ready)
        try:
            with Listener(["task_success"]) as listener, running_worker(app):
                wait_until(lambda: listener.heard or errors)
        finally:
            signals.worker_ready.disconnect(ready)
        return {"a task that it sends": errors or "runs"}

    return with_app(program)


@effect("queues that hold delayed tasks", broker_native_delayed_delivery_queue_type=["classic"])
def queues_for_delayed_tasks(app):
    types = []

    def declare(connection, queue_type):
        types.append(queue_type)
        return nothing() if OURS else None

    consumer = Mock(app=app, task_consumer=AsyncMock())
    consumer.connection.refused_errors = ()
    with (
        patch.object(delayed_delivery, "declare_native_delayed_delivery_exchanges_and_queues", declare),
        patch.object(
            delayed_delivery,
            "bind_queue_to_native_delayed_delivery_exchange",
            lambda connection, queue: nothing() if OURS else None,
        ),
    ):
        settle(delayed_delivery.DelayedDelivery(consumer).start(consumer))
    return types
