"""Find programs that behave differently on classic Celery. See docs/development/compatibility.md."""

import argparse
import os
import pickle
import random
import shlex
import subprocess
import sys
import time
from collections import Counter
from itertools import groupby
from pathlib import Path

from hypothesis import HealthCheck, Phase, find, settings
from hypothesis.errors import Flaky, NoSuchExample

from .cases import AREAS
from .known import KNOWN

CLASSIC = "uv run --isolated --no-project --python 3.14 --with celery[msgpack,redis,yaml]==5.7.0 python"
SETTINGS = settings(
    database=None,
    deadline=None,
    max_examples=1000,
    phases=[Phase.generate, Phase.shrink],
    suppress_health_check=list(HealthCheck),
)


class Side:
    """A process that has one of the two packages."""

    def __init__(self, series, command):
        # A setting of the shell must not change one side only, and classic must not find this package.
        names = ["HOME", "PATH"] if series == "classic" else ["HOME", "PATH", "PYTHONPATH"]
        self.process = subprocess.Popen(
            [*command, str(Path(__file__).with_name("child.py"))],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={name: os.environ[name] for name in names if name in os.environ} | {"TZ": "Asia/Kolkata"},
        )
        found, version = pickle.load(self.process.stdout)
        if found != series:
            sys.exit(f"{shlex.join(command)} has Celery {version}, which is not the {series} one")
        print(f"{series}: {version}")


def ask(sides, *question):
    """Ask all sides at once and return their answers."""
    for side in sides:
        pickle.dump(question, side.process.stdin)
        side.process.stdin.flush()
    return [pickle.load(side.process.stdout) for side in sides]


def run(area, case, sides):
    """Return what both sides make of a case."""
    if area != "serialization":
        return ask(sides, area, case)
    # Each side reads what each side wrote, and all four have to see the same.
    wires = ask(sides, "write", case)
    if not all(isinstance(wire, list) for wire in wires):
        return wires
    (expected, by_ours), (from_ours, both_ours) = [ask(sides, "read", case, wire) for wire in wires]
    found = {"ours reads classic": by_ours, "classic reads ours": from_ours, "ours reads ours": both_ours}
    return dict.fromkeys(found, expected), found


def differences(classic, ours, path=()):
    """Yield ``(path, classic, ours)`` for each smallest part that differs."""
    if isinstance(classic, dict) and isinstance(ours, dict) and ("raises" in classic) == ("raises" in ours):
        for key in {**classic, **ours}:
            yield from differences(classic.get(key), ours.get(key), (*path, key))
    elif isinstance(classic, list) and isinstance(ours, list) and len(classic) == len(ours):
        for index, items in enumerate(zip(classic, ours, strict=True)):
            yield from differences(*items, (*path, index))
    elif classic != ours and path[-1:] != ("text",):  # Many errors have a better text here.
        yield path, classic, ours


def kind(value):
    if isinstance(value, dict) and "raises" in value:
        return f"raises {value['raises']}"
    return str(value) if value is None or isinstance(value, bool) else type(value).__name__


def title(path, *values):
    """Name a difference such that two with the same cause mostly get the same name."""
    keys = ["*" if isinstance(key, int) else key for key in path]
    where = ".".join(key for key, _ in groupby(keys))
    return f"{where}: {' -> '.join(map(kind, values))}"


class Search:
    """Look for one new difference after the other in an area."""

    def __init__(self, area, sides, seed):
        self.area, self.sides, self.random = area, sides, random.Random(f"{area} {seed}")
        self.cases, self.known, self.reported = 0, Counter(), set()

    def new_differences(self, case):
        self.cases += 1
        found = {}
        for difference in differences(*run(self.area, case, self.sides)):
            causes = (cause for cause, explains in KNOWN.get(self.area, {}).items() if explains(case, *difference))
            if cause := next(causes, None):
                self.known[cause] += 1
            elif (name := title(*difference)) not in self.reported:
                found.setdefault(name, difference)
        return found

    def report_next(self, end):
        """Print the next new difference with the smallest program that shows it."""
        wanted = None

        def differs(case):
            nonlocal wanted
            if wanted is None and time.monotonic() > end:
                return False
            found = self.new_differences(case)
            wanted = wanted or next(iter(found), None)
            return wanted in found

        try:
            case = find(AREAS[self.area], differs, settings=SETTINGS, random=self.random)
            path, classic, ours = self.new_differences(case)[wanted]
        except NoSuchExample:
            return
        except Flaky, KeyError:
            print(f"\n{self.area}: {wanted}\n  differs only sometimes")
        else:
            print(f"\n{self.area}: {wanted}\n  case     {case}\n  where    {path}")
            print(f"  classic  {classic}\n  ours     {ours}")
        self.reported.add(wanted)

    def run(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.report_next(end)
        print(f"\n{self.area}: {self.cases} cases, {len(self.reported)} new differences")
        for cause, count in self.known.most_common():
            print(f"  known, {count} times: {cause}")


def main():
    parser = argparse.ArgumentParser(prog="python -m tests.compat.fuzz", description=__doc__)
    parser.add_argument("areas", nargs="*", metavar="area", help=f"one or more of {', '.join(AREAS)}; default: all")
    parser.add_argument("--seed", type=int, default=random.randrange(10**6), help="repeat the run with this seed")
    parser.add_argument("--seconds", type=float, default=60, help="for each area; default: 60")
    parser.add_argument("--classic", default=CLASSIC, metavar="COMMAND", help="a Python that has the classic Celery")
    options = parser.parse_args()
    if unknown := set(options.areas) - AREAS.keys():
        parser.error(f"no such area: {', '.join(unknown)}")
    sides = [Side("classic", shlex.split(options.classic)), Side("asyncio", [sys.executable])]
    print(f"seed: {options.seed}")
    searches = [Search(area, sides, options.seed) for area in options.areas or AREAS]
    for search in searches:
        search.run(options.seconds)
    sys.exit(any(search.reported for search in searches))


if __name__ == "__main__":
    main()
