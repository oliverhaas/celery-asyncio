"""Every setting, command and public name of classic Celery and kombu is still there, and is the same."""

import pytest

from . import known
from .fresh import describe

COMMANDS = [path for path, entry in known.recorded("commands").items() if entry[0] in {"group", "command"}]


def command_of(path):
    """Return the longest recorded command that ``path`` starts with."""
    while path not in COMMANDS:
        path = path.rpartition(" ")[0]
    return path


@pytest.mark.parametrize("setting", known.recorded("settings"))
def test_setting_is_what_classic_celery_has(setting):
    known.check("settings", setting, [line for line in known.found("settings") if known.subject(line) == setting])


@pytest.mark.parametrize("command", COMMANDS)
def test_command_takes_what_classic_celery_takes(command):
    lines = [line for line in known.found("commands") if command_of(known.subject(line)) == command]
    known.check("commands", command, lines)


@pytest.mark.parametrize("module", known.modules())
def test_module_offers_what_classic_celery_offers(module):
    error = describe("definitions")["failed"].get(module)
    assert error is None, f"{module} cannot be imported: {error}"
    known.check("api", module, [line for line in known.found("api") if known.module_of(known.subject(line)) == module])
