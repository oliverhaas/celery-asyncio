"""What signatures are made of, how they combine, and which messages they send."""

import json
from collections import UserList

from celery import chain, chord, chunks, group, signature, xmap, xstarmap
from celery.canvas import Signature, StampingVisitor

from . import attempt, row, with_app
from .messages import NOW, Names, brief_messages, sent_messages
from .settings import add, register

SIGNATURE = "celery.canvas.Signature"
GROUP = "celery.canvas.group"
CHAIN = "celery.canvas._chain"
CHORD = "celery.canvas._chord"
CHUNKS = "celery.canvas.chunks"


def form(value):
    """Return a signature as nested dicts, without what is empty."""
    if isinstance(value, dict):
        kind = {"is a": type(value).__name__} if isinstance(value, Signature) else {}
        return kind | {key: form(item) for key, item in value.items() if item or type(item) is int}
    if isinstance(value, (list, tuple, UserList)):
        return [form(item) for item in value]
    return value


def signatures(app):
    """Return four signatures of tasks that need not exist."""
    return [app.signature(name, args=(number,)) for number, name in enumerate("abcd")]


def with_signatures(func):
    """Return what ``func`` makes of four signatures: its form, unless it is plain data already."""

    def program(app):
        app.finalize()
        with sent_messages(at=NOW) as sent:
            result = func(*signatures(app))
        names = Names()
        messages = brief_messages(sent, names)
        found = names(form(result))
        return {"result": found, **messages} if sent else found

    return attempt(program)


EXPRESSIONS = {
    "task | task": lambda a, b, c, d: a | b,
    "task | task | task": lambda a, b, c, d: a | b | c,
    "task | chain": lambda a, b, c, d: a | (b | c),
    "chain | chain": lambda a, b, c, d: (a | b) | (c | d),
    "task | group": lambda a, b, c, d: a | group(b, c),
    "chain | group": lambda a, b, c, d: (a | b) | group(c, d),
    "group | task": lambda a, b, c, d: group(a, b) | c,
    "group | group": lambda a, b, c, d: group(a, b) | group(c, d),
    "group | chain": lambda a, b, c, d: group(a, b) | (c | d),
    "task | group | task": lambda a, b, c, d: a | group(b, c) | d,
    "group | task | task": lambda a, b, c, d: group(a, b) | c | d,
    "chord | task": lambda a, b, c, d: chord([a, b], c) | d,
    "task | chord": lambda a, b, c, d: a | chord([b, c], d),
    "chord | group": lambda a, b, c, d: chord([a], b) | group(c, d),
    "empty group | task": lambda a, b, c, d: group() | a,
    "task | number": lambda a, b, c, d: a | 5,
    "group | number": lambda a, b, c, d: group(a) | 5,
    "chain()": lambda a, b, c, d: chain(a, b, c),
    "chain() of a list": lambda a, b, c, d: chain([a, b]),
    "chain() of one": lambda a, b, c, d: chain(a),
    "chain() of nothing": lambda a, b, c, d: chain(),
    "chain() of a group and a task": lambda a, b, c, d: chain(group(a, b), c),
    "chain() in a chain": lambda a, b, c, d: chain(a, chain(b, c), d),
    "group()": lambda a, b, c, d: group(a, b),
    "group() of a list": lambda a, b, c, d: group([a, b]),
    "group() of a generator": lambda a, b, c, d: group(sig for sig in (a, b)),
    "group() of a group": lambda a, b, c, d: group(a, group(b, c)),
    "group() of chains": lambda a, b, c, d: group(a | b, c | d),
    "group() of nothing": lambda a, b, c, d: group(),
    "chord()": lambda a, b, c, d: chord([a, b], c),
    "chord() of a group": lambda a, b, c, d: chord(group(a, b), c),
    "chord() of chains": lambda a, b, c, d: chord([a | b, c], d),
    "chord() of one task": lambda a, b, c, d: chord(a, b),
    "chord() with a chain as the body": lambda a, b, c, d: chord([a, b], c | d),
    "chord() with a group as the body": lambda a, b, c, d: chord([a, b], group(c, d)),
    "chord() of nothing": lambda a, b, c, d: chord([], a),
    "xmap": lambda a, b, c, d: xmap(a, [1, 2], app=a.app),
    "xstarmap": lambda a, b, c, d: xstarmap(a, [(1, 2)], app=a.app),
    "chunks": lambda a, b, c, d: chunks(a, [(1,), (2,), (3,)], 2, app=a.app),
}


@row("what signatures become, and what they send")
def expressions():
    def outcome_of_an_expression(app, make):
        app.finalize()
        made = make(*signatures(app))
        outcome = {"form": form(made), "repr": Names()(repr(made))}
        with sent_messages(at=NOW) as sent:
            result = made.apply_async()
        names = Names()
        messages = brief_messages(sent, names)
        return {**outcome, "returns": type(result).__name__, "as_tuple": names(as_tuple(result)), **messages}

    return {
        name: attempt(lambda app, make=make: outcome_of_an_expression(app, make)) for name, make in EXPRESSIONS.items()
    }


def as_tuple(result):
    return result.as_tuple() if result is not None else None


KINDS = {
    "task": lambda a, b, c: a,
    "chain": lambda a, b, c: a | b,
    "group": lambda a, b, c: group(a, b),
    "chord": lambda a, b, c: chord([a, b], c),
}


@row("options and links of signatures", about=[SIGNATURE, GROUP, CHAIN, CHORD])
def options_and_links():
    def call(name, *args, **kwargs):
        def use(made, extra):
            values = [extra if value == "another" else value for value in args]
            result = getattr(made, name)(*values, **{k: extra if v == "another" else v for k, v in kwargs.items()})
            return type(result).__name__ if name in ("apply_async", "delay", "__call__") else made

        return use

    uses = {
        "apply_async, args": call("apply_async", (7, 8), {"y": 9}),
        "apply_async, countdown": call("apply_async", countdown=5),
        "apply_async, queue": call("apply_async", queue="other"),
        "apply_async, priority": call("apply_async", priority=5),
        "apply_async, expires": call("apply_async", expires=60),
        "apply_async, headers": call("apply_async", headers={"own": 1}),
        "apply_async, link": call("apply_async", link="another"),
        "apply_async, link_error": call("apply_async", link_error="another"),
        "apply_async, task_id": call("apply_async", task_id="the-id"),
        "delay": call("delay", 7, y=8),
        "call": call("__call__", 7),
        "set": call("set", queue="other", countdown=3),
        "set_immutable": call("set_immutable", True),
        "link": call("link", "another"),
        "link_error": call("link_error", "another"),
        "on_error": call("on_error", "another"),
        "stamp": call("stamp", own="stamp"),
    }
    return {
        name: {
            kind: with_signatures(lambda a, b, c, d, make=make, use=use: use(make(a, b, c), d))
            for kind, make in KINDS.items()
            if (name, kind) != ("call", "task")
        }
        for name, use in uses.items()
    }


@row("a signature after it was sent")
def signatures_after_sending():
    def after(app, make):
        app.finalize()
        made = make(*signatures(app)[:3])
        with sent_messages(at=NOW):
            made.apply_async()
        return Names()(form(made))

    return {kind: attempt(lambda app, make=make: after(app, make)) for kind, make in KINDS.items()}


@row("chord_size in the messages of a chord")
def sizes_of_chords():
    def sizes(app):
        app.finalize()
        a, b, c, d = signatures(app)
        with sent_messages(at=NOW) as sent:
            chord([a, b, c], d).apply_async()
        return {message.headers["task"]: message.body[2]["chord"].get("chord_size") for message in sent}

    return {"three tasks": attempt(sizes)}


@row("options of canvas functions", about=[GROUP, CHUNKS, CHORD, CHAIN])
def options_of_canvas_functions():
    def run(made, *args, **options):
        return type(made.apply_async(*args, **options)).__name__

    return {
        "group, countdown and own options": with_signatures(
            lambda a, b, c, d: run(group(a, b.set(countdown=3)), countdown=5)
        ),
        "group, add_to_parent": with_signatures(lambda a, b, c, d: run(group(a, b), add_to_parent=False)),
        "skew": with_signatures(lambda a, b, c, d: run(group(a, b, c).skew(start=1, stop=5, step=2))),
        "group, options": with_signatures(lambda a, b, c, d: run(group(a, b, queue="other"))),
        "group, an option of None": with_signatures(lambda a, b, c, d: run(group(a, b, queue="other"), queue=None)),
        "chain, options": with_signatures(lambda a, b, c, d: run(chain(a, b, queue="other"))),
        "chain of a group, arguments": with_signatures(lambda a, b, c, d: run(chain(group(a, b)), (7,), {"y": 1})),
        "chain, immutable": with_signatures(lambda a, b, c, d: run(a.set(immutable=True) | b, (7,))),
        "run, chain": with_signatures(lambda a, b, c, d: (a | b).run(countdown=5).as_tuple()),
        "unchain_tasks": with_signatures(lambda a, b, c, d: (a | b).on_error(c).unchain_tasks()),
        "chain, on_error": with_signatures(lambda a, b, c, d: run(chain(a, b).on_error(c))),
        "chord, interval": with_signatures(lambda a, b, c, d: run(chord([a, b], c, interval=7, max_retries=2))),
        "chord, empty header and countdown": with_signatures(lambda a, b, c, d: run(chord([], c), countdown=5)),
        "chord, call": with_signatures(lambda a, b, c, d: chord([a, b])(c).as_tuple()),
        "chord, call without a body": with_signatures(lambda a, b, c, d: chord([a, b])()),
        "chord, body": with_signatures(lambda a, b, c, d: chord([a, b], c.set(queue="body")).body),
        "run, chord": with_signatures(
            lambda a, b, c, d: chord([a, b], c).run(group(a, b), c, (), countdown=5).as_tuple()
        ),
        "chunks, group": with_signatures(lambda a, b, c, d: chunks(a, [(1,), (2,), (3,)], 2, app=a.app).group()),
        "apply_chunks": with_signatures(
            lambda a, b, c, d: len(chunks.apply_chunks(a, [(1,), (2,), (3,)], 2, app=a.app))
        ),
        "chunks, queue": with_signatures(
            lambda a, b, c, d: run(chunks(a, [(1,), (2,), (3,)], 2, app=a.app), queue="other")
        ),
        "chunks, set": with_signatures(lambda a, b, c, d: run(chunks(a, [(1,)], 2, app=a.app).set(queue="other"))),
        "tasks": with_signatures(lambda a, b, c, d: [chain(a, b).tasks, group(a, b).tasks, chord([a, b], c).tasks]),
        "app": with_signatures(
            lambda a, b, c, d: [sig.app is a.app for sig in (chain(a, b), group(a, b), chord([a, b], c))]
        ),
        "id": with_signatures(
            lambda a, b, c, d: [
                (sig.freeze("the-id").id, sig.id) for sig in (chain(a, b), group(a, b), chord([a, b], c))
            ]
        ),
        "clone": with_signatures(lambda a, b, c, d: [chain(a, b).clone((7,)), chord([a, b], c).clone((7,))]),
        "prepare_steps": with_signatures(
            lambda a, b, c, d: sorted(sig.task for sig in chain(a, b).prepare_steps((7,), {}, [a, b])[0])
        ),
    }


class Stamps(StampingVisitor):
    """Stamp each kind of signature in its own way."""

    def on_signature(self, sig, **headers):
        return {"on_signature": sig.task, "stamped_headers": ["on_signature"], "not a stamp": 1}

    def on_group_start(self, sig, **headers):
        return {"on_group_start": 1}

    def on_chain_start(self, sig, **headers):
        return {"on_chain_start": 1}

    def on_chord_header_start(self, sig, **header):
        return super().on_chord_header_start(sig, **header) or {}

    def on_chord_body(self, sig, **header):
        return {"on_chord_body": 1}

    def on_callback(self, callback, **header):
        return {"on_callback": 1}

    def on_errback(self, errback, **header):
        return {"on_errback": 1}


class Notes(StampingVisitor):
    """Note which method is called for which kind of signature."""

    def __init__(self):
        self.calls = []

    def note(self, name, sig, headers):
        self.calls.append([name, type(sig).__name__, sorted(headers)])
        return {name: 1}

    def on_signature(self, sig, **headers):
        return self.note("on_signature", sig, headers)


for method in (
    *("on_group_start", "on_group_end", "on_chain_start", "on_chain_end", "on_chord_header_start"),
    *("on_chord_header_end", "on_chord_body", "on_callback", "on_errback"),
):
    setattr(Notes, method, lambda self, sig, method=method, **headers: self.note(method, sig, headers))


@row("calls of a visitor", about=["celery.canvas.StampingVisitor"])
def calls_of_a_visitor():
    def calls_for(make):
        def use(a, b, c, d):
            made, visitor = make(a, b, c), Notes()
            a.link(d)
            made.link_error(d)
            made.stamp(visitor)
            return {
                name: [[number, *call[1:]] for number, call in enumerate(visitor.calls) if call[0] == name]
                for name, _, _ in visitor.calls
            }

        return with_signatures(use)

    return {kind: calls_for(make) for kind, make in KINDS.items()}


@row("stamps", about=[SIGNATURE, "celery.canvas.StampingVisitor"])
def stamps():
    def stamped(make, visitor=None, **headers):
        def use(a, b, c, d):
            made = make(a, b, c)
            made.link(d)
            made.link_error(d)
            made.stamp(visitor and visitor(), **headers)
            stamped = form(made)
            made.apply_async()
            return stamped

        return with_signatures(use)

    outcomes = {
        case: {kind: stamped(make, visitor, **headers) for kind, make in KINDS.items()}
        for case, visitor, headers in (
            ("stamp, headers", None, {"own": "value"}),
            ("stamp, a visitor", Stamps, {}),
        )
    }
    outcomes["stamp_links"] = with_signatures(
        lambda a, b, c, d: [a.link(b), a.stamp_links(Stamps()), a][-1],
    )
    return outcomes


@row("methods of signatures", about=[SIGNATURE, GROUP, CHAIN, CHORD, CHUNKS])
def methods_of_signatures():
    def changed(func):
        def use(a, b, c, d):
            func(a, b)
            return a

        return with_signatures(use)

    def in_place(a, b, c, d):
        before = a
        a |= b
        before.args = (9,)
        return [type(a).__name__, a]

    def added_twice(a, b, c, d):
        a.link(b)
        a.link(b)
        return a

    def register_type(a, b, c, d):
        @Signature.register_type("own")
        class Own(Signature):
            pass

        try:
            return type(Signature.from_dict({"task": "a", "subtask_type": "own"}, app=a.app)).__name__
        finally:
            del Signature.TYPES["own"]

    def full(a):
        return a.clone((7,), {"y": 1}, queue="other")

    return {
        "attributes": with_signatures(
            lambda a, b, c, d: {
                name: getattr(full(a), name)
                for name in (
                    "task",
                    "args",
                    "kwargs",
                    "options",
                    "subtask_type",
                    "immutable",
                    "id",
                    "parent_id",
                    "root_id",
                )
            }
        ),
        "app": with_signatures(lambda a, b, c, d: a.app is a.type.app if a.app.tasks.get("a") else "not registered"),
        "name": with_signatures(lambda a, b, c, d: a.name),
        "type": with_app(lambda app: register(app, add).s().type.name),
        "items": with_signatures(lambda a, b, c, d: sorted(a)),
        "TYPES": sorted(Signature.TYPES),
        "register_type": with_signatures(register_type),
        "repr": with_signatures(lambda a, b, c, d: [repr(full(a)), repr(a), str(a)]),
        "reprcall": with_signatures(lambda a, b, c, d: a.reprcall(7, y=1)),
        "clone": with_signatures(lambda a, b, c, d: [full(a), a]),
        "clone, an immutable one": with_signatures(lambda a, b, c, d: full(a.set(immutable=True))),
        "clone, options": with_signatures(lambda a, b, c, d: a.set(queue="one", priority=1).clone(queue="other")),
        "clone, kwargs": with_app(lambda app: form(app.signature("a", kwargs={"x": 1, "y": 2}).clone(kwargs={"y": 3}))),
        "partial": with_signatures(lambda a, b, c, d: a.partial((7,), {"y": 1})),
        "replace": with_signatures(lambda a, b, c, d: a.replace((7,), {"y": 1}, {"queue": "other"})),
        "set": changed(lambda a, b: a.set(queue="other", immutable=True)),
        "set, None": changed(lambda a, b: a.set(queue=None)),
        "set_immutable": changed(lambda a, b: a.set_immutable(True)),
        "link": changed(lambda a, b: a.link(b)),
        "link, twice": with_signatures(added_twice),
        "link, a list": with_signatures(lambda a, b, c, d: a.set(link=[b, c])),
        "link_error": changed(lambda a, b: a.link_error(b)),
        "on_error": changed(lambda a, b: a.on_error(b)),
        "flatten_links": with_signatures(lambda a, b, c, d: [b.link(c), a.link(b), a.flatten_links()][-1]),
        "append_to_list_option": changed(lambda a, b: a.append_to_list_option("own", 1)),
        "extend_list_option": changed(lambda a, b: a.extend_list_option("own", [1, 2])),
        "freeze": with_signatures(
            lambda a, b, c, d: [
                a.freeze("the-id", group_id="group", chord=dict(b), root_id="root", parent_id="parent").id,
                a,
            ]
        ),
        "freeze, no id": with_signatures(lambda a, b, c, d: a.freeze().id == a.id),
        "from_dict": with_signatures(
            lambda a, b, c, d: [
                [
                    type(Signature.from_dict(dict(sig), app=a.app)).__name__,
                    Signature.from_dict(dict(sig), app=a.app) == sig,
                ]
                for sig in (a, a | b, group(a, b), chord([a, b], c), chunks(a, [1], 1, app=a.app))
            ]
        ),
        "signature()": with_signatures(
            lambda a, b, c, d: [signature(a) is a, signature(dict(a), app=a.app) == a, signature("a", (1,), app=a.app)]
        ),
        "|=": with_signatures(in_place),
        "~": with_app(lambda app: ~register(app, add).s(1, 2), task_always_eager=True),
        "apply": with_app(lambda app: register(app, add).s(1).apply((2,)).get()),
        "apply_async": with_signatures(lambda a, b, c, d: a.apply_async((7,), {"y": 1}).id),
        "delay": with_signatures(lambda a, b, c, d: a.delay(7, y=1).id),
        "AsyncResult": with_signatures(lambda a, b, c, d: a.AsyncResult("the-id").id),
        "equality": with_signatures(lambda a, b, c, d: [a == a.clone(), a == b, a == dict(a), {**a} == a]),
        "election": with_app(election),
    }


@row("signatures that were made from one another")
def related_signatures():
    def original_after(derive):
        def use(a, b, c, d):
            original = signature("a", kwargs={"x": 1}, app=a.app)
            derived = derive(original)
            derived.kwargs["y"] = 2
            derived.options["queue"] = "other"
            return original

        return with_signatures(use)

    def one_dict(a, b, c, d):
        given = dict(a, kwargs={"x": 1})
        first, second = (Signature.from_dict(given, app=a.app) for _ in range(2))
        first.kwargs["y"] = 2
        return second

    def one_dict_of_options(a, b, c, d):
        options = {"queue": "one"}
        a.replace(options=options).set(priority=1)
        return options

    def one_list_of_tasks(kind):
        def use(a, b, c, d):
            tasks = [a, b]
            made = kind(tasks, app=a.app)
            tasks.append(c)
            return made

        return with_signatures(use)

    def one_list_of_links(a, b, c, d):
        links = [c]
        a.set(link=links)
        b.set(link=links).link(d)
        return a

    def chain_from_json(a, b, c, d):
        made = chain(a, b, app=a.app).clone((7,)).set(immutable=True)
        return Signature.from_dict(json.loads(json.dumps(made)), app=a.app)

    return {
        "clone": original_after(lambda sig: sig.clone()),
        "replace": original_after(lambda sig: sig.replace()),
        "replace, options of the caller": with_signatures(one_dict_of_options),
        "from_dict": with_signatures(one_dict),
        "group of a list": one_list_of_tasks(group),
        "chain of a list": one_list_of_tasks(chain),
        "link, one list": with_signatures(one_list_of_links),
        "clone of a chain with arguments": with_signatures(lambda a, b, c, d: [(made := a | b).clone((7,)), made][1]),
        "a chain from JSON": with_signatures(chain_from_json),
    }


def election(app):
    with sent_messages() as sent:
        register(app, add).s(1).election()
    return [(message.body["method"], sorted(message.body["arguments"])) for message in sent]


@row("canvas in one process", about=[GROUP, CHAIN, CHORD])
def run_eagerly():
    def eager(make):
        def program(app):
            def add(x, y=10):
                return x + y

            def total(numbers):
                return sum(numbers)

            def fail(x):
                raise KeyError(x)

            tasks = [app.task(func, name=func.__name__) for func in (add, total, fail)]
            result = make(*tasks)
            return {"returns": type(result).__name__, "state": getattr(result, "state", None), "get": result.get()}

        return program

    calls = {
        "chain": lambda add, total, fail: add.s(1, 2) | add.s(3) | add.si(1),
        "group": lambda add, total, fail: group(add.s(1), add.s(2)),
        "chord": lambda add, total, fail: chord([add.s(1), add.s(2)], total.s()),
        "chain of a group and a task": lambda add, total, fail: add.s(1) | group(add.s(1), add.s(2)) | total.s(),
        "chain that fails": lambda add, total, fail: fail.s(1) | add.s(3),
        "group that fails": lambda add, total, fail: group(add.s(1), fail.s(2)),
        "chord that fails": lambda add, total, fail: chord([add.s(1), fail.s(2)], total.s()),
        "map": lambda add, total, fail: add.map([1, 2]),
        "starmap": lambda add, total, fail: add.starmap([(1, 2), (3, 4)]),
        "chunks": lambda add, total, fail: add.chunks([(1, 2), (3, 4), (5, 6)], 2),
        "chain of chunks and a task": lambda add, total, fail: add.chunks([(1, 2), (3, 4)], 1) | total.map([[1], [2]]),
    }
    return {
        "apply": {name: attempt(eager(lambda *tasks, make=make: make(*tasks).apply())) for name, make in calls.items()},
        "apply_async": {
            name: attempt(eager(lambda *tasks, make=make: make(*tasks).apply_async()), task_always_eager=True)
            for name, make in calls.items()
        },
    }
