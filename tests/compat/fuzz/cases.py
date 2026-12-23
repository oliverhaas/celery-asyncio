"""Random programs. They are sent to both packages, so a tuple with a name stands for what neither can unpickle."""

import datetime as dt
from zoneinfo import ZoneInfo

from hypothesis import strategies as st


def record(**fields):
    return st.fixed_dictionaries(fields)


def some(**optional):
    """Return a strategy for a dict with any of these keys."""
    return st.fixed_dictionaries({}, optional=optional)


def texts(*names):
    """Return options that take any text, each with a text of its own."""
    return {name: st.just(f"the {name}") for name in names}


digits = st.integers(0, 9)
zones = st.sampled_from(["UTC", "Europe/Berlin", "Asia/Kolkata"])
serializers = st.sampled_from(["json", "json", "pickle", "yaml", "msgpack"])
scalars = st.none() | st.booleans() | st.integers(-(2**63), 2**64 - 1) | st.floats() | st.text(max_size=5)
special = st.one_of(
    st.datetimes(timezones=st.none() | zones.map(ZoneInfo)), st.dates(), st.times(), st.decimals(), st.uuids()
)
values = st.recursive(
    scalars | special | st.binary(max_size=5),
    lambda inner: st.one_of(
        st.lists(inner, max_size=4),
        st.dictionaries(st.text(max_size=5), inner, max_size=4),
        st.lists(inner, max_size=3).map(tuple),
        st.sets(st.integers(), max_size=3),
        # The keys that the JSON serializer uses itself.
        st.fixed_dictionaries({"__type__": st.sampled_from(["bytes", "unknown"]), "__value__": inner}),
    ),
    max_leaves=8,
)
EXCEPTIONS = """
    ValueError KeyError OSError SystemExit Unknown Retry Ignore
    Reject MaxRetriesExceededError ChordError SoftTimeLimitExceeded TimeLimitExceeded WorkerLostError Terminated
"""
exceptions = st.tuples(st.sampled_from(EXCEPTIONS.split()), st.lists(scalars | special, max_size=2))
serialization = record(
    serializer=serializers,
    settings=some(
        result_extended=st.booleans(),
        result_compression=st.sampled_from(["gzip", "bzip2", "zstd", "lzma"]),
        timezone=zones,
        enable_utc=st.booleans(),
    ),
    result=st.tuples(st.sampled_from(["SUCCESS", "CUSTOM"]), values)
    | st.tuples(st.sampled_from(["FAILURE", "RETRY", "REVOKED"]), exceptions),
    traceback=st.sampled_from([None, "Traceback: ä"]),
    request=some(
        args=st.lists(values, max_size=2),
        kwargs=st.dictionaries(st.text(max_size=3), values, max_size=2),
        **texts("task", "hostname", "group"),
        retries=digits,
    ),
)

names = st.sampled_from(["celery", "one", "two", "alias", "unknown"])
kinds = st.sampled_from(["direct", "topic", "fanout"])
exchanges = st.tuples(st.just("Exchange"), st.just("exchange"), kinds)
# What a queue takes as an object and as a dict in task_queues.
queue = {
    "routing_key": st.just("a.key"),
    "alias": st.just("alias"),
    "max_priority": digits,
    "queue_arguments": st.sampled_from([{"x-max-priority": 3}, {"x-queue-type": "quorum"}]),
    "durable": st.booleans(),
    "auto_delete": st.booleans(),
}
queues = st.tuples(st.just("Queue"), names, some(**queue, exchange=exchanges))
queue_dicts = some(**queue, exchange=st.just("exchange"), exchange_type=kinds, delivery_mode=st.just(1))
datetimes = st.datetimes(dt.datetime(2031, 3, 1), dt.datetime(2031, 5, 1))
# What a route, a task and apply_async() take.
common = {
    "queue": names,
    "exchange": st.just("exchange"),
    "exchange_type": kinds,
    "routing_key": st.just("other.key"),
    "priority": digits,
    "serializer": serializers,
    "delivery_mode": st.sampled_from([1, 2]),
    "expires": st.integers(-5, 100) | st.floats(0, 3) | datetimes,
    "compression": st.just("zlib"),
}
limits = {"time_limit": digits, "soft_time_limit": digits, "ignore_result": st.booleans()}
routers = st.dictionaries(st.sampled_from(["mod.add", "mod.*", "*"]), names | some(**common), min_size=1, max_size=2)
signatures = st.tuples(st.just("sub"), st.lists(digits, max_size=1), some(queue=st.just("two")), st.booleans())
messages = record(
    settings=some(
        task_queues=st.lists(queues, max_size=3) | st.dictionaries(names, queue_dicts, max_size=2),
        task_routes=routers | st.lists(routers, max_size=2) | st.tuples(st.just("function"), some(**common)),
        task_annotations=st.sampled_from([{"*": {"priority": 4}}, [{"mod.add": {"queue": "two", "time_limit": 3}}]]),
        task_create_missing_queues=st.booleans(),
        task_default_delivery_mode=st.sampled_from([1, 2, "transient"]),
        **texts("task_default_exchange", "task_default_routing_key"),
        **dict.fromkeys(["task_default_priority", "task_queue_max_priority", "task_time_limit"], digits),
        task_default_exchange_type=kinds,
        task_default_queue=st.sampled_from(["default", "one"]),
        task_protocol=st.sampled_from([1, 2]),
        task_serializer=serializers,
        timezone=zones,
        enable_utc=st.booleans(),
    ),
    task=some(**common, **limits, typing=st.booleans(), immutable=st.booleans()),
    options=some(
        **{**common, "queue": names | queues, "exchange": st.just("exchange") | exchanges},
        **limits,
        countdown=st.integers(-5, 5000) | st.floats(0, 100),
        eta=st.none() | datetimes,
        headers=st.dictionaries(st.sampled_from(["a", "task", "retries", "timelimit"]), scalars, max_size=2),
        link=st.lists(signatures, max_size=2),
        link_error=st.lists(signatures, max_size=2),
        **texts("task_id", "root_id", "parent_id", "group_id", "reply_to", "shadow", "argsrepr", "unknown_option"),
        group_index=digits,
        retry=st.booleans(),
        retries=digits,
    ),
    args=st.lists(values, max_size=2),
    kwargs=st.dictionaries(st.sampled_from("kl"), values, max_size=2),
    how=st.sampled_from(["apply_async", "signature", "send_task", "send_task, unknown name"]),
)

few_options = st.just({}) | some(
    queue=st.just("two"),
    countdown=st.just(5),
    headers=st.just({"a": 1}),
    link=st.lists(signatures, min_size=1, max_size=1),
    link_error=st.lists(signatures, min_size=1, max_size=1),
)
tasks = st.tuples(st.sampled_from(["add", "sub", "fail"]), st.lists(digits, max_size=1), few_options, st.booleans())
canvases = st.recursive(
    tasks,
    lambda inner: st.one_of(
        st.tuples(st.just("chain"), st.lists(inner, min_size=2, max_size=4)),
        st.tuples(st.just("group"), st.lists(inner, min_size=1, max_size=3)),
        st.tuples(st.just("chord"), st.lists(inner, min_size=1, max_size=3), inner),
    ),
    max_leaves=6,
)
steps = st.one_of(
    st.tuples(st.just("set"), few_options),
    st.tuples(st.sampled_from(["link", "link_error"]), signatures),
    st.tuples(st.just("|"), canvases),
    st.tuples(st.sampled_from(["freeze", "json"])),
)
canvas = record(
    canvas=canvases,
    steps=st.lists(steps, max_size=3),
    args=st.lists(digits, max_size=1),
    options=few_options,
    how=st.sampled_from(["send", "run eagerly"]),
)

AREAS = {"messages": messages, "canvas": canvas, "serialization": serialization}
