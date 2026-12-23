"""The recorded side and the list of known differences, and the messages of the tests that use them."""

import json
import re
import tomllib
from functools import cache
from pathlib import Path

import pytest

from . import rows
from .differences import MODULE, compare_apis, compare_commands, compare_outcomes, compare_settings
from .fresh import describe

HERE = Path(__file__).parent
RECORDED = HERE / "recorded"
LIST = HERE / "known_differences.toml"
KINDS = ("deliberate", "bug", "undecided")
AREAS = ("api", "settings", "commands", "behaviour")

NEW = """
{title} differs from Celery {version}, and the list of known differences does not say so:

{lines}
{listed}
Not meant? Then repair the code.
Meant? Then add exactly these lines to an entry in tests/compat/known_differences.toml, with the reason,
and tell the users in docs/getting-started/migration.md. More in docs/development/compatibility.md.
"""
STALE = """
These lines of the entry "{cause}" describe differences that no longer exist:

{lines}

Remove them from tests/compat/known_differences.toml, and from the docs if a page mentions them.
If a line only reads differently now, the test of that name shows the new text.
"""
DOES_NOT_RUN = """
The row "{title}" does not run on this package any more:

{error}

Look at the failures of test_api.py first, they may name the cause.
"""
NOT_RECORDED = """
The row "{title}" has not been recorded with classic Celery yet, so there is nothing to compare it with.
Run tests/compat/record.py as docs/development/compatibility.md says.
"""


@cache
def recorded(name):
    """Return one recording of classic Celery, such as ``api``."""
    return json.loads((RECORDED / f"{name}.json").read_text("utf-8"))


@cache
def entries():
    return tomllib.loads(LIST.read_text("utf-8"))["difference"]


def expand(line):
    """Yield ``a.b: gone`` and ``a.c: gone`` for ``a.{b,c}: gone``."""
    path, colon, text = line.partition(": ")
    head, brace, rest = path.partition("{")
    if not brace:
        yield line
        return
    names, _, tail = rest.partition("}")
    for name in names.split(","):
        yield from expand(f"{head}{name}{tail}{colon}{text}")


def lines_of(entry, area):
    lines = re.sub(r"\n +", "", entry.get(area, "")).splitlines()
    return [one for line in lines for one in expand(line)]


@cache
def listed(area):
    """Return the known differences of one area as a set of lines."""
    return {line for entry in entries() for line in lines_of(entry, area)}


def subject(line):
    return line.partition(": ")[0]


@cache
def found(area):
    """Return the differences there are, as a set of lines."""
    if area == "behaviour":
        return frozenset().union(*map(differences_of_row, describe("behaviour")["outcomes"]))
    compare = {"api": compare_apis, "settings": compare_settings, "commands": compare_commands}[area]
    return frozenset(compare(recorded(area), describe("definitions")[area]))


def differences_of_row(title):
    return compare_outcomes(title, recorded("behaviour").get(title, {}), describe("behaviour")["outcomes"][title])


def can_be_checked(area, line):
    """Whether what a listed difference is about can be run: some rows need an optional package."""
    title = line.partition(" [")[0]
    return area != "behaviour" or title not in rows.load() or title in describe("behaviour")["outcomes"]


def check_row(title):
    """Fail if a row does not run, or shows a difference that is not on the list."""
    error = describe("behaviour")["failed"].get(title)
    if error:
        pytest.fail(DOES_NOT_RUN.format(title=title, error=indented(error.splitlines())), pytrace=False)
    if title not in recorded("behaviour"):
        pytest.fail(NOT_RECORDED.format(title=title), pytrace=False)
    check("behaviour", title, differences_of_row(title))


@cache
def modules():
    return sorted(path for path, entry in recorded("api").items() if entry[0] in MODULE)


@cache
def module_of(path):
    """Return the recorded module that ``path`` belongs to: the longest one it starts with."""
    path = path.partition("[")[0]
    known = set(modules())
    while path and path not in known:
        path = path.rpartition(".")[0]
    return path


def check(area, title, lines):
    """Fail if a difference is not on the list of known differences."""
    unknown = sorted(set(lines) - listed(area))
    subjects = {subject(line) for line in unknown}
    before = sorted(line for line in listed(area) if subject(line) in subjects and line not in lines)
    if unknown:
        listed_so_far = f"\nListed so far, and to be replaced:\n\n{indented(before)}\n" if before else ""
        version = recorded("versions")["celery"]
        message = NEW.format(title=title, version=version, lines=indented(unknown), listed=listed_so_far)
        pytest.fail(message, pytrace=False)


def check_still_there(entry, listed_lines, lines):
    """Fail if an entry lists a difference that no longer exists."""
    stale = [line for line in listed_lines if line not in lines]
    if stale:
        pytest.fail(STALE.format(cause=entry["cause"], lines=indented(stale)), pytrace=False)


def indented(lines):
    return "\n".join(f"    {line}" for line in lines)
