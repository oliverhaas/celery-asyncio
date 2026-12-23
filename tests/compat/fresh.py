"""Describe this package in a new process, because other tests leave their traces in the process of pytest."""

import faulthandler
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from functools import cache
from pathlib import Path

from . import computer

HERE = Path(__file__).parent
SECONDS = 120
TOO_LATE = f"Not run, because the rows before it took {SECONDS} seconds. Look at those that failed first."


def definitions():
    """Describe the API, the settings and the commands; ``failed`` has the modules that cannot be imported."""
    from . import surface

    wanted = json.loads((HERE / "recorded" / "api.json").read_text("utf-8")).keys()
    api, failed = surface.describe_api(wanted)
    return {
        "api": api,
        "failed": {module: repr(exc) for module, exc in failed.items()},
        "settings": surface.describe_settings(),
        "commands": surface.describe_commands(),
    }


def behaviour():
    """Run the rows; ``failed`` has the end of the traceback of those that raise.

    A package that is broken in a central place lets many rows wait for nothing, so there is a limit for all.
    """
    from . import rows

    outcomes, failed = {}, {}
    deadline = time.monotonic() + SECONDS
    for title, row in rows.load().items():
        if time.monotonic() > deadline:
            failed[title] = TOO_LATE
            continue
        try:
            if row.can_run():
                outcomes[title] = row.outcomes()
        except Exception as exc:
            failed[title] = "".join(traceback.format_exception(exc, limit=-3))
    return {"outcomes": outcomes, "failed": failed}


PARTS = {part.__name__: part for part in (definitions, behaviour)}


def describe(part):
    """Return what the function of that name returns in a new process."""
    description, errors = run(part)
    if description is None:
        raise RuntimeError(errors.pop() if len(errors) > 1 else errors[0])
    return description


@cache
def run(part):
    """Start the process once, also if it fails; the long text of the error is there for the first test only."""
    environment = {**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory, "description.json")
        command = [sys.executable, "-W", "ignore", "-m", __name__, part, str(path)]
        ended = subprocess.run(command, env=environment, cwd=directory, capture_output=True, check=False)
        if ended.returncode:
            error = f"tests/compat/fresh.py {part} ended with code {ended.returncode}"
            return None, [
                f"{error}, see the first test that failed",
                f"{error}:\n{ended.stderr.decode(errors='replace')}",
            ]
        return json.loads(path.read_text("utf-8")), []


if __name__ == "__main__":
    faulthandler.dump_traceback_later(2 * SECONDS, exit=True)
    computer.hide()
    Path(sys.argv[2]).write_text(json.dumps(PARTS[sys.argv[1]]()), "utf-8")
