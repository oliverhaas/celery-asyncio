"""What the settings do for publishing, tasks, results, the broker connection, events, time and celery beat."""

import re
import sys
import threading
import traceback
import warnings
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from celery import chord
from celery.app.trace import build_tracer
from celery.beat import BeatPidbox, Scheduler, Service
from celery.result import GroupResult
from celery.schedules import crontab
from kombu import Exchange, Queue

from . import OURS, effect, make_app, outcome_of, row, settle

REDIS = ("redis", "valkey")


async def nothing():
    """Stand in for a call that is a coroutine here."""


class RecordingProducer:
    """Keep what would go to the broker."""

    auto_declare = True
    serializer = compression = None
    connection = SimpleNamespace(
        transport=SimpleNamespace(driver_type="amqp"),
        _reraise_as_library_errors=lambda *args, **kwargs: nullcontext(),
    )

    def __init__(self):
        self.sent = []

    def publish(self, body, headers=None, **options):
        self.sent.append(SimpleNamespace(body=body, headers=headers, **options))
        return nothing() if OURS else None

    def release(self):
        pass


def add(x=0, y=0):
    return x + y


def fail():
    raise KeyError("boom")


def register(app, func, **options):
    app.task(func, name=f"tasks.{func.__name__}", **options)
    app.finalize()
    return app.tasks[f"tasks.{func.__name__}"]


def publish(app, **options):
    """Return the message of ``tasks.add(1, 2)``."""
    producer = RecordingProducer()
    register(app, add).apply_async((1, 2), producer=producer, **options)
    return producer.sent[0]


def run(app, func, request=(), task_id="1", **options):
    """Run a task as the worker does, without a worker."""
    task = register(app, func, **options)
    settle(build_tracer(task.name, task, app=app)(task_id, (), {}, {"id": task_id, **dict(request)}))
    return task


def destination(message):
    exchange = getattr(message.exchange, "name", message.exchange)
    declared = [queue.name for queue in message.declare or ()]
    return f"exchange {exchange!r}, routing key {message.routing_key!r}, declares {declared}"


def describe_queue(queue):
    return {
        "exchange": f"{queue.exchange.name} ({queue.exchange.type})",
        "routing key": queue.routing_key,
        "arguments": queue.queue_arguments or {},
        "max priority": queue.max_priority,
    }


@effect(
    "attribute of the tasks",
    task_acks_late=[True],
    task_acks_on_failure=[False],
    task_acks_on_failure_or_timeout=[False],
    task_acks_on_timeout=[False],
    task_default_priority=[5],
    task_default_rate_limit=["10/m"],
    task_ignore_result=[True],
    task_reject_on_worker_lost=[True],
    task_retry_on_worker_lost=[True],
    task_serializer=["pickle"],
    task_soft_time_limit=[7],
    task_store_eager_result=[True],
    task_store_errors_even_if_ignored=[True],
    task_time_limit=[8],
    task_track_started=[True],
)
def task_attributes(app):
    task = register(app, add)
    names = (
        "acks_late",
        "acks_on_failure",
        "acks_on_failure_or_timeout",
        "acks_on_timeout",
        "ignore_result",
        "priority",
        "rate_limit",
        "reject_on_worker_lost",
        "retry_on_worker_lost",
        "serializer",
        "soft_time_limit",
        "store_eager_result",
        "store_errors_even_if_ignored",
        "time_limit",
        "track_started",
    )
    return {name: getattr(task, name, "no such attribute") for name in names}


@effect("message", task_compression=["gzip"])
def compression_of_messages(app):
    return publish(app).compression


@effect("message", task_serializer=["pickle", "yaml"])
def serializer_of_messages(app):
    return publish(app).serializer


@effect("message", task_default_delivery_mode=[1, "transient", "persistent"])
def delivery_mode_of_messages(app):
    return publish(app).delivery_mode


@effect("message", task_default_priority=[0, 7])
def priority_of_messages(app):
    return vars(publish(app)).get("priority")


@row("task_default_priority of a task that this process does not know")
def priority_of_an_unknown_task():
    producer = RecordingProducer()
    make_app(task_default_priority=7).send_task("unknown", producer=producer)
    return {"send_task": vars(producer.sent[0]).get("priority")}


@effect("nested arguments as text in a message", task_repr_maxlevels=[0, 1, 5, None])
def text_of_nested_arguments(app):
    nested, producer = [[[[[["deep"]]]]]], RecordingProducer()
    register(app, add).apply_async((nested,), {"y": nested}, producer=producer)
    return {name: producer.sent[0].headers[name] for name in ("argsrepr", "kwargsrepr")}


@effect(
    "message",
    task_default_queue=["other"],
    task_default_exchange_type=["topic"],
)
def destination_of_messages(app):
    return destination(publish(app))


@effect("message", task_publish_retry=[False], task_publish_retry_policy=[{"max_retries": 9}, {}])
def retry_of_messages(app):
    message = publish(app)
    return {"retry": message.retry, "policy": message.retry_policy}


@effect("message", task_protocol=[1, 2])
def layout_of_messages(app):
    message = publish(app)
    if isinstance(message.body, dict):
        return {"headers": sorted(message.headers), "body": sorted(message.body)}
    return {"headers": sorted(message.headers), "body": message.body}


def route(name, args, kwargs, options, task=None, **_):
    return {"queue": f"function-{name}"}


@effect(
    "message",
    task_routes=[
        {"tasks.add": "short"},
        {"tasks.add": {"queue": "first", "routing_key": "key"}},
        {"tasks.*": {"queue": "pattern"}},
        {"tasks.a?d": {"queue": "question mark"}},
        {"tasks.[ab]dd": {"queue": "brackets"}},
        [("tasks.*", {"queue": "earlier"}), ("tasks.add", {"queue": "later"})],
        ([("tasks.*", {"queue": "nested"})],),
        "compat_routes.route",
        {"tasks.add": {"exchange": "exchange", "exchange_type": "topic", "routing_key": "a.b"}},
        {"other": "short"},
    ],
)
def routing_of_messages(app):
    sys.modules["compat_routes"] = SimpleNamespace(route=route)
    try:
        return destination(publish(app))
    finally:
        del sys.modules["compat_routes"]


@row("task_routes, functions and compiled patterns")
def routing_functions():
    asked = []

    class OwnRouter:
        def route_for_task(self, task, args=None, kwargs=None):
            asked.append([task, args, kwargs])
            return "class"

    def curious(name, args, kwargs, options, task=None, **others):
        asked.append([name, args, kwargs, sorted(options), task.name, others])

    routes = {
        "a class that is asked after a function": (curious, OwnRouter()),
        "function": route,
        "function before a dict": (route, {"tasks.add": "later"}),
        "compiled pattern": {re.compile(r"tasks\..*"): {"queue": "compiled"}},
        "function that returns nothing": (lambda *args, **kwargs: None, {"tasks.add": "later"}),
    }
    found = {case: destination(publish(make_app(task_routes=value))) for case, value in routes.items()}
    app = make_app(task_routes={"tasks.add": "first"})
    publish(app)
    app.conf.task_routes = {"tasks.add": "second"}
    return {**found, "what they are told": asked, "new routes after the first message": destination(publish(app))}


@effect(
    "queue that nobody declared",
    task_create_missing_queues=[False],
    task_create_missing_queue_type=["quorum"],
    task_create_missing_queue_exchange_type=["topic"],
    task_queue_max_priority=[9],
)
def missing_queues(app):
    return describe_queue(app.amqp.queues["new"])


@effect(
    "default queue",
    task_default_queue=["other"],
    task_default_queue_type=["quorum"],
    task_default_exchange=["exchange"],
    task_default_exchange_type=["topic"],
    task_default_routing_key=["key"],
    task_queue_max_priority=[9],
)
def default_queue(app):
    return {name: describe_queue(queue) for name, queue in app.amqp.queues.items()}


@effect(
    "queues",
    task_queues=[{"a": {"exchange": "x", "routing_key": "k"}, "b": {"queue_arguments": {"x-max-length": 5}}}],
)
def declared_queues(app):
    return {name: describe_queue(queue) for name, queue in app.amqp.queues.items()}


@row("task_queues, a queue without a routing key")
def queue_without_a_routing_key():
    app = make_app(task_queues=[Queue("a", Exchange("e", "topic"))], task_default_routing_key="key")
    return {"bound with": app.amqp.queues["a"].routing_key}


@effect("event when a task is sent", task_send_sent_event=[True])
def sent_event(app):
    events = []

    def note(kind, fields, *args, **kwargs):
        events.append({"type": kind, "fields": sorted(fields)})
        return nothing() if OURS else None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(app.amqp), "_event_dispatcher", SimpleNamespace(publish=note))
        publish(app)
    return events


@effect(
    "rate limit of the task",
    task_annotations=[
        {"tasks.add": {"rate_limit": "3/s"}},
        {"*": {"rate_limit": "4/s"}},
        [{"tasks.add": {"rate_limit": "5/s"}}],
        "fractions.Missing",
    ],
)
def annotations(app):
    return outcome_of(lambda: register(app, add).rate_limit)


@effect("result of apply_async()", task_always_eager=[True])
def always_eager(app):
    producer = RecordingProducer()
    result = register(app, add).apply_async((1, 2), producer=producer)
    return f"{type(result).__name__}, {len(producer.sent)} messages"


@effect("task that fails eagerly", given={"task_always_eager": True}, task_eager_propagates=[True])
def eager_propagates(app):
    return register(app, fail).delay().state


@effect("state in the backend after an eager task", given={"task_always_eager": True}, task_store_eager_result=[True])
def store_eager_result(app):
    return app.AsyncResult(register(app, add).delay().id).state


@effect("state in the backend after a task", task_ignore_result=[True])
def ignore_result(app):
    return app.AsyncResult(run(app, add) and "1").state


@effect(
    "state in the backend after an error",
    given={"task_ignore_result": True},
    task_store_errors_even_if_ignored=[True],
)
def store_errors(app):
    run(app, fail, request={"ignore_result": True})
    return app.AsyncResult("1").state


@effect("state in the backend while a task runs", task_track_started=[True])
def track_started(app):
    seen = []

    def look():
        seen.append(app.AsyncResult("1").state)

    run(app, look)
    return seen


@effect("traceback of the error that get() raises", needs=("tblib",), task_remote_tracebacks=[True])
def remote_tracebacks(app):
    run(app, fail)
    with pytest.raises(KeyError) as caught:
        app.AsyncResult("1").get(timeout=3)
    return {"shows the task": "in fail" in "".join(traceback.format_exception(caught.value))}


@effect("errbacks of a chord", task_allow_error_cb_on_chord_header=[True])
def errbacks_of_a_chord(app):
    add_ = register(app, add).s
    errbacks = chord([add_(1), add_(2)], add_())
    errbacks.link_error(add_(9))
    count = [len(task.options.get("link_error") or ()) for task in (*errbacks.tasks, errbacks.body)]
    return dict(zip(("first header task", "second header task", "body"), count, strict=True))


@effect("priority of a task that a task sends", task_inherit_parent_priority=[True])
def inherit_priority(app):
    priorities = []

    def parent():
        priorities.append(publish(app).priority)

    run(app, parent, request={"delivery_info": {"priority": 6}})
    return priorities


@effect("chord_unlock", result_chord_retry_interval=[9.5])
def chord_retry_interval(app):
    app.finalize()
    return app.tasks["celery.chord_unlock"].default_retry_delay


@effect("wait of chord_unlock for the results", result_chord_join_timeout=[9.5])
def chord_join_timeout(app):
    timeouts = []

    def join(self, timeout=None, **options):
        timeouts.append(timeout)
        return [1]

    body = register(app, add).s(1)
    app.backend.mark_as_done("1", 1)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(GroupResult, "join", join)
        patch.setattr(GroupResult, "join_native", join)
        settle(app.tasks["celery.chord_unlock"].run("group", body, result=[("1", None)]))
    return timeouts


@effect("backend", result_expires=[None, 0, 3600, 3600.5, timedelta(hours=2), "3600"])
def result_expires(app):
    return app.backend.expires


@effect("clean-up task of celery beat", given={"result_backend": "file:///tmp"}, result_expires=[None, 3600])
def cleanup_task(app):
    beat = Scheduler(app=app)
    beat.install_default_entries({})
    return sorted(beat.schedule)


@effect("backend", result_serializer=["pickle"])
def result_serializer(app):
    backend = app.backend
    return {"content type": backend.content_type, "encoding": backend.content_encoding}


@effect("backend", given={"accept_content": ["yaml", "json"]}, result_accept_content=[["pickle"], ["application/json"]])
def result_accept_content(app):
    return app.backend.accept


@effect("backend and remote control", accept_content=[["pickle", "json"], ["application/json"], ["yaml"], []])
def accept_content(app):
    return {"backend": app.backend.accept, "remote control": app.control.mailbox.accept}


@effect("results that the backend keeps in memory", result_cache_max=[0, 1, 5, None])
def result_cache_max(app):
    for task_id in "123":
        app.backend.mark_as_done(task_id, 1)
        app.backend.get_task_meta(task_id)
    return len(app.backend._cache)


@effect("stored result", needs=REDIS, given={"result_backend": "redis://h/0"}, result_compression=["gzip", "zlib"])
def result_compression(app):
    return {"compression": app.backend.compression, "readable": "xxx" in str(app.backend.encode({"a": "x" * 50}))}


@effect("stored result", result_extended=[True])
def result_extended(app):
    run(
        app,
        add,
        request={"args": [4], "kwargs": {}, "hostname": "h", "retries": 0, "delivery_info": {"routing_key": "q"}},
    )
    return sorted(app.backend.get_task_meta("1"))


def failing_backend(app, exc=OSError):
    """Return a backend whose reads fail, the list of its reads and the list of its waits in milliseconds."""
    reads, waits = [], []

    def read(*args, **kwargs):
        reads.append(1)
        if len(reads) == 8:
            raise KeyboardInterrupt
        raise exc("no")

    backend = app.backend
    backend.exception_safe_to_retry = lambda error: True
    backend._get_task_meta_for = read
    backend._sleep = lambda amount: waits.append(round(amount * 1000))
    return backend, reads, waits


@effect("reads of a result that fail", result_backend_always_retry=[True])
@effect("reads of a result that fail", given={"result_backend_always_retry": True}, result_backend_max_retries=[3])
def result_backend_retries(app):
    backend, reads, _ = failing_backend(app)
    try:
        backend.get_task_meta("1")
    except KeyboardInterrupt:
        return "goes on trying"
    except Exception:
        return f"gives up after {len(reads)}"


@effect(
    "waits between the reads of a result that fail",
    given={"result_backend_always_retry": True},
    result_backend_base_sleep_between_retries_ms=[100],
    result_backend_max_sleep_between_retries_ms=[50],
)
def result_backend_waits(app):
    backend, _, waits = failing_backend(app)
    with pytest.MonkeyPatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr("random.randrange", lambda stop: stop - 1)
        backend.get_task_meta("1")
    return waits


@effect("backend in another thread", result_backend_thread_safe=[True])
def thread_safe_backend(app):
    here, there = app.backend, []
    thread = threading.Thread(target=lambda: there.append(app.backend is here))
    thread.start()
    thread.join()
    return {"is the same": there[0]}


@effect(
    "class of the backend",
    given={"result_backend": None},
    result_backend=[
        "cache+memory://",
        "disabled",
        "file:///tmp",
        "nonsense://",
    ],
)
def result_backend(app):
    return type(app.backend).__name__


@effect(
    "class of the redis backend",
    needs=REDIS,
    given={"result_backend": None},
    result_backend=["redis", "redis://h:1/2", "rediss://h/0?ssl_cert_reqs=none", "celery.backends.redis:RedisBackend"],
)
def result_backend_redis(app):
    return type(app.backend).__name__


@effect(
    "class of a backend that needs a server of its own",
    given={"result_backend": None},
    result_backend=["rpc://", "db+sqlite://", "mongodb://h/", "elasticsearch://h:9200/i/d", "cache+memcached://h/"],
)
def result_backend_of_classic_celery(app):
    try:
        return type(app.backend).__name__
    except Exception:
        return "not available"


@effect("backend", given={"result_backend": "cache"}, cache_backend=["memory", "memory://"])
def cache_backend(app):
    return app.backend.backend


@effect("backend", cache_backend_options=[{"binary": True}])
def cache_backend_options(app):
    return app.backend.options


@effect("backend", override_backends=[{"cache": "celery.backends.base:DisabledBackend"}])
def override_backends(app):
    return type(app.backend).__name__


@effect(
    "redis backend",
    needs=REDIS,
    given={"result_backend": "redis://h/0"},
    result_expires=[None, 3600],
    result_chord_expires=[60],
    result_failure_expires=[70],
)
def expiry_of_redis_keys(app):
    backend = app.backend
    failure = backend.failure_expires
    chord_keys = getattr(backend, "chord_expires", getattr(backend, "_chord_expires", None))
    return {"results": backend.expires, "failed results": failure, "chords": chord_keys or backend.expires}


@effect("backend that cannot do it", result_failure_expires=[70])
def failure_expires_unsupported(app):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        backend = app.backend
    return {"expires": backend.expires, "warnings": [warning.category.__name__ for warning in caught]}


@effect(
    "redis backend",
    needs=REDIS,
    given={"result_backend": "redis://h/0"},
    result_backend_transport_options=[
        {"global_keyprefix": "pre_"},
        {"socket_timeout": 3},
        {"retry_policy": {"max_retries": 2}},
    ],
)
def result_backend_transport_options(app):
    backend = app.backend
    return {
        "key": str(backend.get_key_for_task("1")),
        "socket timeout": backend.connparams.get("socket_timeout"),
        "max retries": backend.retry_policy["max_retries"],
    }


@effect(
    "connection to redis",
    needs=REDIS,
    given={"result_backend": "redis"},
    redis_backend_credential_provider=["redis.credentials:UsernamePasswordCredentialProvider"],
    redis_backend_health_check_interval=[33],
    redis_backend_use_ssl=[{"ssl_cert_reqs": "CERT_NONE"}, {"ssl_cert_reqs": "CERT_REQUIRED", "ssl_ca_certs": "/x"}],
    redis_client_name=["client"],
    redis_db=[7],
    redis_host=["h1"],
    redis_max_connections=[9],
    redis_password=["secret"],
    redis_port=[1234],
    redis_retry_on_timeout=[True],
    redis_socket_connect_timeout=[6.5],
    redis_socket_keepalive=[True],
    redis_socket_timeout=[5.5],
    redis_username=["user"],
)
def connection_to_redis(app):
    names = (
        "host",
        "port",
        "db",
        "username",
        "password",
        "socket_timeout",
        "socket_connect_timeout",
        "retry_on_timeout",
        "socket_keepalive",
        "health_check_interval",
        "client_name",
        "ssl_cert_reqs",
        "ssl_ca_certs",
    )
    params = app.backend.connparams
    used = {name: getattr(params[name], "name", params[name]) for name in names if name in params}
    used["credential_provider"] = type(params.get("credential_provider")).__name__
    used["TLS"] = "SSL" in getattr(params.get("connection_class"), "__name__", "")
    used["max_connections"] = app.backend.max_connections
    return used


def describe_connection(connection):
    """Say where a connection goes; classic Celery fills in the defaults of the URL, this package does not."""
    url = urlsplit(connection.as_uri(include_password=True))
    user = "" if url.username in {None, "", "guest"} else f"{url.username}:{url.password or 'guest'}@"
    port = url.port or {"amqp": 5672, "redis": 6379}.get(url.scheme)
    return f"{url.scheme}://{user}{url.hostname or 'localhost'}:{port}/{unquote(url.path).strip('/')}"


@effect(
    "connection to the broker",
    given={"broker_url": None},
    broker_url=[
        "memory://",
        "redis://h:1/2",
        "amqp://u:p@h:3/v",
        "filesystem://",
        "amqp://a//;amqp://b//",
        ["amqp://a//", "amqp://b//"],
    ],
)
@effect("connection to the broker", broker_read_url=["amqp://r//"], broker_write_url=["amqp://w//"])
def connection_to_the_broker(app):
    return {
        "read": describe_connection(app.connection_for_read()),
        "write": describe_connection(app.connection_for_write()),
    }


@effect("options of the transport", broker_transport_options=[{"visibility_timeout": 77}])
def transport_options(app):
    return getattr(app.connection_for_read(), "_transport_options" if OURS else "transport_options")


@effect("connection to the broker", given={"broker_url": "h"}, broker_transport=["memory", "redis"])
@effect("connection to the broker", given={"broker_url": None}, broker_host=["h", "redis://h/1"])
@effect("connection to the broker", given={"broker_url": "amqp://h"}, broker_port=[1], broker_user=["u"])
@effect("connection to the broker", given={"broker_url": "amqp://u@h"}, broker_password=["p/w"])
@effect("connection to the broker", given={"broker_url": "amqp://h"}, broker_vhost=["v"])
@effect("connection to Redis", given={"broker_url": "redis://h"}, broker_vhost=["2"])
def url_of_the_connection(app):
    return describe_connection(app.connection_for_write())


@effect("connection to the broker", given={"broker_url": "amqp://h//"}, broker_connection_timeout=[1.5])
def timeout_of_the_connection(app):
    return getattr(app.connection_for_write(), "connect_timeout", "no such attribute")


def last_one_next(urls):
    """Order brokers from the last to the first; the first item is skipped, because it is the broker in use."""
    return iter([urls[0], *reversed(urls)])


@effect(
    "next brokers after a failure",
    given={"broker_url": ["amqp://a//", "amqp://b//", "amqp://c//"]},
    broker_failover_strategy=["round-robin", last_one_next],
)
def next_brokers(app):
    connection, hosts = app.connection_for_write(), []
    for _ in range(3):
        connection.maybe_switch_next()
        hosts.append(urlsplit(connection.as_uri()).hostname)
    return hosts


@effect("connection to the broker", given={"broker_url": "amqp://h//"}, broker_use_ssl=[True, {"keyfile": "/k"}])
@effect("connection to Redis", given={"broker_url": "redis://h/1"}, broker_use_ssl=[{"ssl_cert_reqs": "required"}])
def tls_of_the_connection(app):
    connection = app.connection_for_write()
    by_scheme = connection.as_uri().startswith(("amqps:", "rediss:"))
    return {"TLS": by_scheme or bool(getattr(connection, "ssl", False))}


@effect("login", given={"broker_url": "amqp://h//"}, broker_login_method=["PLAIN", "EXTERNAL"])
def login_method_of_the_connection(app):
    connection = app.connection_for_write()
    if OURS:
        return parse_qs(urlsplit(connection.as_uri()).query).get("auth", ["PLAIN"])[0]
    return connection.login_method or "PLAIN"


def describe_reply_queue(queue):
    return {
        "exchange": f"{queue.exchange.name} ({queue.exchange.type})",
        "durable": queue.durable,
        "exclusive": queue.exclusive,
        "auto delete": queue.auto_delete,
        "expires": queue.expires,
        "message ttl": queue.message_ttl,
    }


@effect(
    "queues of the remote control",
    control_exchange=["other"],
    control_queue_ttl=[11.0],
    control_queue_expires=[12.0],
    control_queue_durable=[True],
    control_queue_exclusive=[True, False],
)
def control_queues(app):
    mailbox = app.control.mailbox
    return {
        "worker": describe_reply_queue(mailbox.get_queue("h")),
        "replies": describe_reply_queue(mailbox.get_reply_queue()),
    }


@effect(
    "queue of an event receiver",
    event_exchange=["other"],
    event_queue_ttl=[11.0],
    event_queue_expires=[12.0],
    event_queue_durable=[True],
    event_queue_exclusive=[True, False],
    event_queue_prefix=["prefix"],
    event_serializer=["yaml"],
)
def event_queue(app):
    receiver = app.events.Receiver(app.connection_for_read(), node_id="n")
    return {"name": receiver.queue.name, "accept": receiver.accept, **describe_reply_queue(receiver.queue)}


@effect("dispatcher", event_exchange=["other"], event_serializer=["yaml"])
def event_dispatcher(app):
    dispatcher = app.events.Dispatcher(app.connection_for_write(), enabled=False)
    return {"exchange": dispatcher.exchange.name, "serializer": dispatcher.serializer}


@effect("time of the app and of an eta", timezone=["Europe/Berlin", "UTC", "Asia/Tokyo"])
def time_of_the_app(app):
    return {
        "timezone": str(app.timezone),
        "now": str(app.now().utcoffset()),
        "offset of the eta": publish(app, countdown=10).headers["eta"][-6:],
    }


@effect("time of the app without a timezone", enable_utc=[False])
def time_without_a_timezone(app):
    return {"timezone": type(app.timezone).__name__, "tasks say that they are in UTC": app.uses_utc_timezone()}


@effect("next run of a crontab", timezone=["Asia/Tokyo", UTC])
def time_of_a_crontab(app):
    now = datetime(2026, 1, 5, 23, 30, tzinfo=UTC)
    schedule = crontab(hour=9, minute=0, app=app, nowfun=lambda: now)
    return str(schedule.remaining_estimate(now - timedelta(minutes=30)))


@effect("modules that the worker imports", imports=[("json",), "json", ["json", "os"]], include=[("json",), "json"])
def imported_modules(app):
    return [name for name in app.loader.default_modules if not name.startswith("celery.")]


@effect(
    "scheduler",
    beat_max_loop_interval=[7, 0.5],
    beat_sync_every=[3],
    beat_schedule=[
        {
            "a": {"task": "tasks.add", "schedule": 10.0},
            "b": {"task": "tasks.add", "schedule": timedelta(seconds=5), "args": [1]},
        }
    ],
)
def scheduler(app):
    beat = Scheduler(app=app)
    entries = {name: f"{entry.task}{tuple(entry.args)} {entry.schedule}" for name, entry in beat.schedule.items()}
    return {"max interval": beat.max_interval, "sync every": beat.sync_every_tasks, "entries": entries}


@effect(
    "celery beat",
    beat_schedule_filename=["other"],
    beat_scheduler=["celery.beat:Scheduler"],
    beat_max_loop_interval=[7],
)
def beat_service(app):
    program, service = app.Beat(quiet=True), Service(app)
    return {
        "schedule of the program": program.schedule,
        "scheduler of the program": str(program.scheduler_cls),
        "schedule of the service": service.schedule_filename,
        "scheduler of the service": str(service.scheduler_cls),
        "max interval": service.max_interval,
    }


@effect("remote control of celery beat", beat_enable_remote_control=[True])
def beat_remote_control(app):
    service = Service(app, scheduler_cls="celery.beat:Scheduler")
    service.stop()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("celery.beat.BeatPidbox", pidbox := Mock())
        service.start()
    return {"answers": pidbox.return_value.start.called}


@effect("remote control of celery beat", beat_remote_control_max_tick_age=[5, 0])
def beat_max_tick_age(app):
    return BeatPidbox(Service(app, max_interval=100)).max_tick_age


@effect("a crontab whose last run is long ago", beat_cron_starting_deadline=[60, 7200])
def cron_starting_deadline(app):
    now = datetime(2026, 1, 5, 12, 30, tzinfo=UTC)
    return {"is due": crontab(hour=12, minute=0, app=app, nowfun=lambda: now).is_due(now - timedelta(hours=20))[0]}
