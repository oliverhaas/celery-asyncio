"""What kombu does with exchanges, queues and the content of messages."""

import enum
import gzip
from collections import namedtuple
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from inspect import isawaitable
from unittest.mock import Mock
from uuid import UUID

import kombu
import pytest
from kombu import compression, serialization
from kombu.common import Broadcast
from kombu.entity import maybe_delivery_mode
from kombu.utils import json
from kombu.utils.functional import lazy

from ..surface import value_text
from . import OURS, clean_slate, effect, outcome_of, row, settle
from .settings import add, register

Pair = namedtuple("Pair", "left right")


class Color(enum.Enum):
    RED = "red"


class Text(str):
    pass


class WithJson:
    def __json__(self):
        return {"written": "by __json__"}


VALUES = {
    "a naive time": datetime(2031, 1, 2, 3, 4, 5, 678900),
    "a time in UTC": datetime(2031, 1, 2, 3, 4, 5, tzinfo=UTC),
    "a time with an offset": datetime(2031, 1, 2, 3, 4, tzinfo=timezone(timedelta(hours=2))),
    "a date": date(2031, 1, 2),
    "a time of day": time(3, 4, 5),
    "a duration": timedelta(minutes=2),
    "a decimal": Decimal("1.10"),
    "a UUID": UUID("12345678123456781234567812345678"),
    "bytes": b"abc",
    "bytes that are no text": b"\xff\x00",
    "a tuple": (1, 2),
    "a named tuple": Pair(1, 2),
    "a set": {1},
    "an enum": Color.RED,
    "keys that are numbers": {1: "one"},
    "not a number": float("inf"),
    "umlauts": "äöü €",
    "a subclass of str": Text("abc"),
    "a lazy value": lazy(lambda: "computed"),
    "with __json__": WithJson(),
    "an exception": ValueError("x"),
    "an object": object,
}


def described(value):
    return [type(value).__name__, value if type(value) in {str, int, float} else value_text(value)]


def accepted(*names):
    return serialization.prepare_accept_content(names)


def changes(fields, usual):
    """Return only what is not as usual, so that each difference shows in one case."""
    return {name: value for name, value in fields.items() if usual.get(name, "") != value}


async def wait(result):
    """Return the result of a call that has to be awaited here and not in classic Celery."""
    return await result if isawaitable(result) else result


@row("values in a message, by serializer")
def values_by_serializer():
    def there_and_back(value, serializer):
        content_type, encoding, body = serialization.dumps(value, serializer=serializer)
        arrived = serialization.loads(body, content_type, encoding, accept=accepted(serializer))
        return {"arrives as": described(arrived), **({"body": body} if serializer == "json" else {})}

    return {
        serializer: {case: outcome_of(there_and_back, value, serializer) for case, value in VALUES.items()}
        for serializer in ("json", "pickle")
    }


@row("values in a message as YAML", needs=["yaml"])
def values_as_yaml():
    return {
        case: outcome_of(lambda value=value: kombu.serialization.dumps(value, serializer="yaml"))
        for case, value in VALUES.items()
        if case not in {"a lazy value", "with __json__", "an object"}
    }


@row("values in a message as msgpack", needs=["msgpack"])
def values_as_msgpack():
    return {
        case: outcome_of(lambda value=value: kombu.serialization.dumps(value, serializer="msgpack"))
        for case, value in VALUES.items()
    }


@row("the content of messages, encoding and trust")
def content_types():
    def loaded(body, *arguments, **options):
        return described(serialization.loads(body, *arguments, **options))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            serialization.registry, "_disabled_content_types", set(serialization.registry._disabled_content_types)
        )
        pickled = serialization.dumps([1], serializer="pickle")
        return {
            "without a serializer": {
                "text": serialization.dumps("abc"),
                "bytes": serialization.dumps(b"abc"),
                "a list": serialization.dumps([1]),
            },
            "raw": {
                "text": serialization.dumps("ä", serializer="raw"),
                "bytes": serialization.dumps(b"a", serializer="raw"),
            },
            "unknown serializer": outcome_of(serialization.dumps, 1, serializer="none"),
            "bytes from the broker": outcome_of(loaded, b"[1]", "application/json", "utf-8"),
            "content type with a charset": outcome_of(loaded, b"[1]", "application/json; charset=utf-8", "utf-8"),
            "text from the broker": outcome_of(loaded, "[1]", "application/json", "utf-8"),
            "pickle, not accepted": outcome_of(loaded, pickled[2], pickled[0], pickled[1], accept=accepted("json")),
            "pickle, no list": outcome_of(loaded, pickled[2], pickled[0], pickled[1]),
            "pickle, accepted": outcome_of(loaded, pickled[2], pickled[0], pickled[1], accept=accepted("pickle")),
            "pickle, accepted by its name": outcome_of(loaded, pickled[2], pickled[0], pickled[1], accept=["pickle"]),
            "broken JSON": outcome_of(loaded, "{", "application/json", "utf-8"),
            "unknown content type": outcome_of(loaded, b"abc", "text/none", "utf-8"),
            "unknown content type, binary": outcome_of(loaded, b"abc", "text/none", "binary"),
            "prepare_accept_content": outcome_of(
                serialization.prepare_accept_content, ["json", "application/x-other", "pickle"]
            ),
            "disable_insecure_serializers": {
                "": serialization.disable_insecure_serializers(),
                "then pickle": outcome_of(loaded, pickled[2], pickled[0], pickled[1]),
                "then enable": serialization.enable_insecure_serializers(),
                "then pickle again": outcome_of(loaded, pickled[2], pickled[0], pickled[1]),
            },
        }


@row("serializers and types that a user adds")
def registered_serializers():
    class Money:
        def __init__(self, amount):
            self.amount = amount

    with pytest.MonkeyPatch.context() as patch:
        for registry, names in ((serialization.registry, ("_encoders", "_decoders", "name_to_type", "type_to_name")),):
            for name in names:
                patch.setattr(registry, name, dict(getattr(registry, name)))
        for name in ("_encoders", "_decoders"):
            patch.setattr(json, name, dict(getattr(json, name)))
        json.register_type(Money, "money", lambda money: money.amount, Money)
        json.register_type(Color, None, lambda color: color.value)
        serialization.register("upper", str.upper, str.lower, content_type="text/upper", content_encoding="utf-8")
        text = json.dumps({"money": Money(5), "color": Color.RED})
        sent = serialization.dumps("abc", serializer="upper")
        arrived = serialization.loads(sent[2], sent[0], sent[1], accept=["text/upper"])
        serialization.unregister("upper")
        return {
            "register_type": {"text": text, "arrives as": type(json.loads(text)["money"]).__name__},
            "register": [sent, arrived],
            "unregister": outcome_of(serialization.dumps, "abc", serializer="upper"),
            "unregister, unknown": outcome_of(serialization.unregister, "none"),
            "unknown type in a message": outcome_of(json.loads, '{"__type__": "none", "__value__": 1}'),
        }


@row("compression of messages")
def compressions():
    body = "abc" * 50

    def there_and_back(name):
        compressed, content_type = compression.compress(body, name)
        return {
            "content type": content_type,
            "smaller": len(compressed) < len(body),
            "arrives as": compression.decompress(compressed, content_type) == body.encode(),
            "by its name": compression.decompress(compressed, name) == body.encode(),
        }

    names = ("zlib", "gzip", "bzip2", "bzip", "lzma", "xz", "zstd", "zstandard", "brotli", "none", "application/x-gzip")
    return {
        "names": {
            name: outcome_of(there_and_back, name) for name in names if not name.startswith(("zstd", "zstand", "bro"))
        },
        "encoders": sorted(
            {"application/x-gzip", "application/x-bz2", "application/x-lzma"} & set(compression.encoders())
        ),
        "a gzip file": outcome_of(
            lambda: compression.decompress(gzip.compress(b"abc"), "application/x-gzip").decode(),
        ),
    }


@row("exchanges")
def exchanges():
    first = kombu.Exchange("a", type="topic")
    others = {
        "the same": kombu.Exchange("a", "topic"),
        "other name": kombu.Exchange("b", "topic"),
        "other type": kombu.Exchange("a", "direct"),
        "not durable": kombu.Exchange("a", "topic", durable=False),
        "auto_delete": kombu.Exchange("a", "topic", auto_delete=True),
        "arguments": kombu.Exchange("a", "topic", arguments={"x": 1}),
        "delivery_mode": kombu.Exchange("a", "topic", delivery_mode=1),
        "no_declare": kombu.Exchange("a", "topic", no_declare=True),
        "its name": "a",
    }
    names = (
        "name",
        "type",
        "durable",
        "auto_delete",
        "delivery_mode",
        "arguments",
        "no_declare",
        "can_cache_declaration",
    )
    return {
        "equality": {case: first == other for case, other in others.items()},
        "hash": {case: hash(first) == hash(other) for case, other in others.items()},
        "text": [str(first), repr(first)],
        "defaults": {name: getattr(kombu.Exchange(), name) for name in names},
        "values": {
            name: getattr(
                kombu.Exchange("a", "fanout", durable=False, auto_delete=True, delivery_mode="transient"), name
            )
            for name in names
            if name != "arguments"
        },
        "delivery modes": {
            value: outcome_of(maybe_delivery_mode, value) for value in ("transient", "persistent", 1, 2, None, "other")
        },
    }


def arguments_of_the_caller():
    given = {"x": 1}
    kombu.Queue("a", queue_arguments=given, max_priority=3, expires=5)
    return given


@row("queues")
def queues():
    exchange = kombu.Exchange("e")
    first = kombu.Queue("a", exchange, routing_key="k")
    others = {
        "the same": kombu.Queue("a", exchange, "k"),
        "other name": kombu.Queue("b", exchange, "k"),
        "other exchange": kombu.Queue("a", kombu.Exchange("f"), "k"),
        "other routing key": kombu.Queue("a", exchange, "l"),
        "not durable": kombu.Queue("a", exchange, "k", durable=False),
        "queue_arguments": kombu.Queue("a", exchange, "k", queue_arguments={"x": 1}),
        "max_priority": kombu.Queue("a", exchange, "k", max_priority=5),
        "its name": "a",
    }
    transient = kombu.Exchange("e", "topic", durable=False, auto_delete=True)
    names = (
        "name",
        "routing_key",
        "durable",
        "exclusive",
        "auto_delete",
        "no_ack",
        "no_declare",
        "alias",
        "queue_arguments",
        "binding_arguments",
        "consumer_arguments",
        "can_cache_declaration",
    )
    options = {
        "exclusive": True,
        "auto_delete": True,
        "no_ack": True,
        "alias": "other",
        "queue_arguments": {"x": 1},
        "binding_arguments": {"y": 2},
        "consumer_arguments": {"z": 3},
    }

    def fields(queue):
        return {name: getattr(queue, name) for name in names} | {"exchange": queue.exchange and queue.exchange.name}

    def unusual(queue):
        return changes(fields(queue), fields(kombu.Queue("a")))

    return {
        "equality": {case: first == other for case, other in others.items()},
        "hash": {case: hash(first) == hash(other) for case, other in others.items()},
        "text": [str(first), repr(first)],
        "defaults": fields(kombu.Queue("a")),
        "every option": outcome_of(lambda: unusual(kombu.Queue("a", exchange, "k", **options))),
        "from_dict": outcome_of(
            lambda: unusual(kombu.Queue.from_dict("a", exchange="e", exchange_type="topic", routing_key="k"))
        ),
        "from_dict, exchange": outcome_of(
            lambda: {
                name: getattr(kombu.Queue.from_dict("a", exchange=transient).exchange, name)
                for name in ("type", "durable", "auto_delete")
            }
        ),
        "as_dict": outcome_of(lambda: dict.fromkeys(first.as_dict(), "given")),
        "arguments of the caller": arguments_of_the_caller(),
        "Broadcast": outcome_of(lambda: unusual(Broadcast("a"))["exchange"]),
        "Broadcast, queue": outcome_of(lambda: unusual(Broadcast("a", queue="q"))),
    }


@row("a connection that is not open yet")
def closed_connection():
    connection = kombu.Connection("memory://user:secret@host:1/name")
    with_a_text = {
        "Connection": connection,
        "Producer": kombu.Producer(connection),
        "Consumer": connection.Consumer([kombu.Queue("a")]),
    }
    info = connection.info()
    return {
        "as_uri": connection.as_uri(),
        "as_uri, include_password": connection.as_uri(include_password=True),
        "as_uri, virtual hosts": [kombu.Connection(f"amqp://u:p@h:1/{name}").as_uri() for name in ("a", "/", "%2F")],
        "clone": connection.clone().as_uri(include_password=True),
        "info": {name: info[name] for name in ("hostname", "port", "transport")},
        "supports_exchange_type": [connection.supports_exchange_type(name) for name in ("topic", "fanout", "own")],
        "password in the text": {name: "secret" in repr(thing) for name, thing in with_a_text.items()},
    }


@row("limits of a queue as RabbitMQ gets them")
def limits_of_a_queue():
    def arguments(**options):
        queue = kombu.Queue("a", queue_arguments={"own": 1}, **options)
        if OURS:
            return queue.queue_arguments
        channel = Mock(prepare_queue_arguments=kombu.transport.base.to_rabbitmq_queue_arguments)
        queue(channel).queue_declare()
        return channel.queue_declare.call_args.kwargs["arguments"]

    return {
        "none": arguments(),
        "expires": arguments(expires=1.5),
        "message_ttl": arguments(message_ttl=2.5),
        "max_length": arguments(max_length=10),
        "max_length_bytes": arguments(max_length_bytes=99),
        "max_priority": arguments(max_priority=3),
    }


async def read_from(connection, queue):
    """Take the next message out of a queue; the default channel is a coroutine here."""
    channel = connection.default_channel
    channel = await wait(channel() if callable(channel) and not hasattr(channel, "basic_consume") else channel)
    return await wait(queue(channel).get() if callable(queue) else queue.get(channel))


@effect("message of a task at the broker", task_default_delivery_mode=[1, "transient"])
def message_at_the_broker(app):
    register(app, add).delay()

    async def read():
        connection = app.connection_for_read()
        message = await read_from(connection, app.amqp.queues["celery"])
        await wait(connection.close())
        return {name: value for name, value in message.properties.items() if name in {"delivery_mode", "priority"}}

    return settle(read())


@row("messages from a producer to a consumer")
def producer_and_consumer():
    async def published(body, during=None, **options):
        """Send one message and return what the callback gets."""
        arrived = []
        with clean_slate():
            connection = kombu.Connection("memory://")
            queue = kombu.Queue("a", kombu.Exchange("e"), routing_key="k")

            async def handle(message):
                fields = {
                    "body": described(message.payload),
                    "content_type": message.content_type,
                    "content_encoding": message.content_encoding,
                    "headers": message.headers,
                    **{
                        f"property {name}": value
                        for name, value in message.properties.items()
                        if name not in {"delivery_info", "delivery_tag", "body_encoding"}
                    },
                    **{name: message.delivery_info.get(name) for name in ("exchange", "routing_key")},
                    "acknowledged": message.acknowledged,
                }
                if during:
                    fields["after"] = [await wait(during(message)), message.acknowledged]
                arrived.append(fields)

            producer = connection.Producer()
            await wait(
                producer.publish(
                    body, exchange=queue.exchange, routing_key="k", declare=[queue], retry=False, **options
                )
            )
            for _ in range(2):
                message = await read_from(connection, queue)
                if message is not None:
                    await handle(message)
            await wait(connection.close())
        return arrived[0] | ({"arrives again": True} if arrived[1:] else {})

    cases = {
        "a text": ("abc", {}),
        "bytes": (b"abc", {}),
        "pickle": ([1], {"serializer": "pickle"}),
        "compression": ({"a": 1}, {"compression": "zlib"}),
        "headers": ({"a": 1}, {"headers": {"h": 1}}),
        "priority": ({"a": 1}, {"priority": 3}),
        "transient": ({"a": 1}, {"delivery_mode": "transient"}),
        "expiration": ({"a": 1}, {"expiration": 30}),
        "own properties": ({"a": 1}, {"correlation_id": "c", "reply_to": "r"}),
        "reply_to, a queue": ({"a": 1}, {"reply_to": kombu.Queue("r")}),
        "ack": ({"a": 1}, {"during": lambda message: message.ack()}),
        "reject": ({"a": 1}, {"during": lambda message: message.reject()}),
        "requeue": ({"a": 1}, {"during": lambda message: message.requeue()}),
    }
    usual = outcome_of(published, {"a": 1})
    return {"a dict": usual} | {
        case: outcome_of(lambda body=body, options=options: changes(settle(published(body, **options)), usual))
        for case, (body, options) in cases.items()
    }
