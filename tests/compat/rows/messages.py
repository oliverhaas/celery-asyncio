"""What leaves the process, described so that it is the same in every run."""

import re
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from celery import Celery
from kombu.messaging import Producer

from . import OURS

NOW = datetime(2031, 1, 2, 3, 4, 5, tzinfo=UTC)
ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ADDRESS = re.compile(r"(@| at )0x[0-9a-f]+")
STAMPS = "stamped_headers"
FOR_THE_PRODUCER = {"declare", "retry", "retry_policy", "eta"}
PLAIN_HEADERS = {
    "lang": "py",
    "origin": "<this process>",
    "retries": 0,
    "timelimit": [None, None],
    "ignore_result": False,
    "replaced_task_nesting": 0,
    "stamps": {},
    **dict.fromkeys(("shadow", "eta", "expires", "group", "group_index", "parent_id", STAMPS)),
}
PLAIN_PROPERTIES = {"exchange": "", "routing_key": "celery", "serializer": "json", "delivery_mode": 2, "reply_to": ""}


async def nothing():
    """Stand in for a call that is a coroutine here."""


@contextmanager
def sent_messages(*, at=None):
    """Catch every message before it leaves the process, and stop the clock of the app."""
    sent = []

    def publish(self, body, routing_key=None, **options):
        sent.append(SimpleNamespace(body=body, routing_key=routing_key, **options))
        return nothing() if OURS else None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Producer, "publish", publish)
        if at:
            patch.setattr(Celery, "now", lambda self: at)
        yield sent


class Names:
    """Give each task id a number, in the order in which they are seen."""

    def __init__(self):
        self.numbers = {}

    def number(self, match):
        return f"<id {self.numbers.setdefault(match.group(), len(self.numbers) + 1)}>"

    def __call__(self, value):
        """Return a copy of the value with names instead of ids, and with sorted stamps, which come from a set."""
        if isinstance(value, str):
            return ID.sub(self.number, ADDRESS.sub("", value))
        if isinstance(value, dict):
            return {self(key): self(sorted(item) if key == STAMPS and item else item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self(item) for item in value]
        return value


def without_chord_size(value):
    """Return a copy without the number of tasks in a chord, which has a row of its own."""
    if isinstance(value, dict):
        return {name: without_chord_size(item) for name, item in value.items() if name != "chord_size"}
    return [without_chord_size(item) for item in value] if isinstance(value, list) else value


def describe_message(message, names=None):
    """Return the headers, the arguments, the embedded options and the properties of a task message."""
    names = names or Names()
    given = {name: value for name, value in vars(message).items() if name not in FOR_THE_PRODUCER}
    headers, (args, kwargs, embedded) = dict(given.pop("headers")), given.pop("body")
    given["exchange"] = getattr(given.get("exchange"), "name", given.get("exchange"))
    headers["origin"] = "given" if headers["origin"] == "given" else "<this process>"
    first = names({name: headers[name] for name in ("id", "root_id", "parent_id", "group")})
    return {
        "headers": {**first, **names(headers)},
        "args": names(args),
        "kwargs": names(kwargs),
        "embedded": names(without_chord_size({name: value for name, value in embedded.items() if value})),
        "properties": names({name: value for name, value in given.items() if value is not None}),
    }


def brief(message, names=None):
    """Return the description of a message without what most messages have."""
    described = describe_message(message, names)
    for part, plain in (("headers", PLAIN_HEADERS), ("properties", PLAIN_PROPERTIES)):
        described[part] = {
            name: value
            for name, value in described[part].items()
            if repr(value) != repr(plain.get(name, "not plain")) and name != "correlation_id"
        }
    return described


def brief_messages(sent, names=None):
    """Return ``{"message 1": description, ...}`` with the same names for the ids in all of them."""
    names = names or Names()
    return {f"message {number}": brief(message, names) for number, message in enumerate(sent, 1)}


def changes(message, plain):
    """Return what a message has more than, or different from, a plain one."""
    found = {}
    for part in message:
        if not isinstance(message[part], dict):
            if message[part] != plain[part]:
                found[part] = message[part]
            continue
        for name in {**message[part], **plain[part]}:
            value = message[part].get(name, "missing")
            if name not in plain[part] or value != plain[part][name]:
                found[f"{part} {name}"] = value
    return found
