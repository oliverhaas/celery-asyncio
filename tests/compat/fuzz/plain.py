"""Turn what a probe saw into plain data that two processes can compare."""

import datetime as dt
import re
import sys
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet

ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
ADDRESS = re.compile(r"0x[0-9a-f]{6,}")


def attempt(call, *args, **kwargs):
    """Return what ``call`` returns, or the exception as data."""
    try:
        return plain(call(*args, **kwargs))
    except Exception as exc:
        return {"raises": type(exc).__name__, "text": attempt(str, exc)}


def plain(value):
    """Lists and tuples are the same here, and so are a subclass and its base: most of those differ on purpose."""
    match value:
        case None | bool():
            return value
        case str():
            return ADDRESS.sub("0x", str(value))
        case int():
            return int(value)
        case float():
            return {"float": repr(value)}
        case bytes() | bytearray() | memoryview():
            return {"bytes": repr(bytes(value))}
        case dt.datetime():
            return {"datetime": f"{value.isoformat()} {value.tzinfo}"}
        case BaseException():
            # What an `except` with the class sees. Where the class lives does not matter.
            found = getattr(sys.modules.get(type(value).__module__), type(value).__name__, None)
            return {"exception": type(value).__name__, "real": found is type(value), "args": plain(value.args)}
        case Mapping():
            return {key if type(key) is str else f"{type(key).__name__} {key!r}": plain(value[key]) for key in value}
        case AbstractSet():
            return {"set": sorted(map(plain, value), key=repr)}
        case Sequence():
            return [plain(item) for item in value]
        case _:
            return {type(value).__name__: ADDRESS.sub("0x", repr(value))}


def numbered(value, ids):
    """Replace each random id by its number, in the order in which they appear."""
    match value:
        case str():
            return ID.sub(lambda match: f"<id {ids.setdefault(match[0], len(ids) + 1)}>", value)
        case dict():
            return {numbered(key, ids): numbered(value[key], ids) for key in sorted(value)}
        case list():
            return [numbered(item, ids) for item in value]
    return value
