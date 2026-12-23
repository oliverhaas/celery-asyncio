"""One function for each area. It runs a random program and returns what it saw."""

import asyncio
import base64
import builtins
import datetime as dt
import itertools
import json
from types import SimpleNamespace

from kombu import Exchange, Queue, serialization
from kombu.messaging import Producer
from plain import ID, attempt

import celery
from celery import Celery, chain, chord, exceptions, group
from celery.app.task import Context
from celery.result import ResultSet

SERIES = "asyncio" if celery.SERIES == "asyncio" else "classic"
NOW = dt.datetime(2031, 3, 30, 0, 30, 5, 250000, tzinfo=dt.UTC)
CONTENT = ["json", "pickle", "yaml", "msgpack"]
published = []


def publish(self, body, **message):
    published.append(SimpleNamespace(body=body, **message))
    return None if SERIES == "classic" else asyncio.sleep(0)


Producer.publish = publish
Celery.now = lambda app: NOW.astimezone(app.timezone)


def new_app(**settings):
    app = Celery("fuzz", broker="memory://", backend="cache+memory://")
    app.conf.update(accept_content=CONTENT, result_accept_content=CONTENT, **settings)
    app.backend.supports_result_compression = True  # Classic has it for other backends.
    app.backend.client.cache.clear()
    return app


def exception(name, args):
    """Build a random exception."""
    if name == "Unknown":
        return type(name, (Exception,), {"__module__": "nowhere"})(*args)
    return (getattr(exceptions, name, None) or getattr(builtins, name))(*args)


def write(case):
    """Write a message body and a result, for read() of both sides."""
    app = new_app(result_serializer=case["serializer"], **case["settings"])
    state, content = case["result"]
    result = exception(*content) if state in ("FAILURE", "RETRY", "REVOKED") else content
    request = Context(case["request"], id="id")
    app.backend.store_result("id", result, state, traceback=case["traceback"], request=request)
    content_type, encoding, body = serialization.dumps(content, serializer=case["serializer"])
    return [content_type, encoding, as_text(body), as_text(app.backend.get(app.backend.get_key_for_task("id")))]


def as_text(data):
    return base64.b85encode(data.encode() if isinstance(data, str) else data).decode()


def read(case, wire):
    content_type, encoding, body, stored = wire
    app = new_app(result_serializer=case["serializer"], **case["settings"])
    app.backend.set(app.backend.get_key_for_task("id"), base64.b85decode(stored))
    result = app.AsyncResult("id")
    names = "state result traceback date_done name args kwargs worker retries children".split()
    return {
        "body": attempt(serialization.loads, base64.b85decode(body), content_type, encoding, accept=[content_type]),
        "result": attempt(lambda: {name: getattr(result, name) for name in names}),
    }


def entity(data):
    """Build a random queue or exchange, also inside of a list or a dict."""
    match data:
        case ("Exchange", name, kind):
            return Exchange(name, kind)
        case ("Queue", name, arguments):
            # Always with a routing key: without one it is the name of the queue here, and "" in classic.
            return Queue(name, **{"routing_key": "a.key", **entity(arguments)})
        case ("function", route):
            return lambda *args, **kwargs: dict(route)
        case list():
            return [entity(item) for item in data]
        case dict():
            return {key: entity(item) for key, item in data.items()}
    return data


def call_options(app, options):
    options = entity(options)
    for name in {"link", "link_error"} & options.keys():
        options[name] = [sign(app, item) for item in options[name]]
    return options


def sent(message):
    """Return a published message as data. An option that is None is the same as one that is not given."""
    message = {name: item for name, item in vars(message).items() if item is not None}
    message["headers"] = {name: item for name, item in message["headers"].items() if name != "origin"}
    message["exchange"] = getattr(message["exchange"], "name", message["exchange"])
    message.pop("eta", None)  # Only ours has it, for transports that hold a message back.
    message["declare"] = [declared(queue) for queue in message.get("declare", ())]
    return message


def declared(queue):
    """Return a queue or an exchange as data. Without an exchange the two sides have different names for the default binding."""
    if isinstance(queue, Exchange):
        return [queue.name, queue.type]
    arguments = dict(queue.queue_arguments or {})
    if queue.max_priority is not None:
        arguments["x-max-priority"] = queue.max_priority
    exchange = queue.exchange and [queue.exchange.name, queue.exchange.type, queue.routing_key]
    named = exchange if exchange and exchange[0] else None
    return [queue.name, queue.alias, queue.durable, queue.auto_delete, arguments, named]


def messages(case):
    published.clear()
    app = new_app(**entity(case["settings"]))
    add = app.task(lambda *args, **kwargs: None, name="mod.add", shared=False, **case["task"])
    args, kwargs, options = case["args"], case["kwargs"], call_options(app, case["options"])
    match case["how"]:
        case "apply_async":
            add.apply_async(args, kwargs, **options)
        case "signature":
            add.signature(args, kwargs, **options).apply_async()
        case "send_task":
            app.send_task("mod.add", args, kwargs, **options)
        case "send_task, unknown name":
            app.send_task("unknown", args, kwargs, **options)
    return [sent(message) for message in published]


def sign(app, data, numbers=None):
    """Build a random canvas. Each task gets a number as its first argument, to tell it from the others."""
    numbers = numbers or itertools.count(100)
    match data:
        case ("chain", items):
            return chain(*[sign(app, item, numbers) for item in items], app=app)
        case ("group", items):
            return group(*[sign(app, item, numbers) for item in items], app=app)
        case ("chord", header, body):
            return chord([sign(app, item, numbers) for item in header], sign(app, body, numbers), app=app)
        case (name, args, options, immutable):
            args = [next(numbers), *args]
            return app.signature(name, args=args, options=call_options(app, options), immutable=immutable)


def step(app, made, name, *args):
    """Do one step with a canvas and return what comes out."""
    match name:
        case "set":
            return made.set(**call_options(app, args[0]))
        case "link" | "link_error":
            getattr(made, name)(sign(app, args[0]))
        case "|":
            return made | sign(app, args[0], itertools.count(200))
        case "freeze":
            made.freeze()
        case "json":
            return app.signature(json.loads(json.dumps(made)))
    return made


def canvas(case):
    published.clear()
    app, ran = new_app(task_store_eager_result=True), []

    def body(self, *args):
        ran.append([self.name, args, self.request.id, self.request.root_id, self.request.parent_id])
        if self.name == "fail":
            raise ValueError(args[0])
        return args[0]

    for name in ("add", "sub", "fail"):
        app.task(body, name=name, bind=True, shared=False)
    # The current app is another one, so a signature that loses its app sends to another queue.
    new_app(task_default_queue="queue of another app").set_current()
    made = sign(app, case["canvas"])
    for one in case["steps"]:
        made = step(app, made, *one)
    call = made.apply_async if case["how"] == "send" else made.apply
    result = tree(call(tuple(case["args"]), **call_options(app, case["options"])))
    published.sort(key=lambda message: ID.sub("", message.headers["argsrepr"]))
    messages = [sent(message) for message in published]
    for message in messages:
        # Classic retries what a callback publishes around the publish, not inside of it.
        message["retry"] = None
        if message["headers"]["task"] == "celery.chord_unlock":
            message["headers"]["argsrepr"] = None  # The body has the same as data.
    return {"result": result, "messages": messages, "ran": ran, "stored": len(app.backend.client.cache)}


def tree(result):
    """Return the ids of a result, of those in it and of its parents."""
    if result is None:
        return None
    inside = [tree(item) for item in result.results] if isinstance(result, ResultSet) else []
    return [type(result).__name__, result.id, inside, tree(result.parent)]
