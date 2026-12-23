import subprocess
import sys

import pytest
from click import Command, Option, echo
from click.testing import CliRunner

from celery.bin.celery import celery

_PYRAMID = ["-A", "tests.unit.bin.proj.pyramid_celery_app"]
_PLAIN = ["-A", "tests.unit.bin.proj.app"]


def test_preload_options_are_gone_again_for_the_next_app(cli_runner: CliRunner):
    with_options = cli_runner.invoke(celery, [*_PYRAMID, "purge", "--help"], catch_exceptions=False)
    assert "--ini" in with_options.output

    without_options = cli_runner.invoke(celery, [*_PLAIN, "purge", "--help"], catch_exceptions=False)
    assert "--ini" not in without_options.output


def test_worker_options_are_gone_again_for_the_next_app(cli_runner: CliRunner):
    from tests.unit.bin.proj.pyramid_celery_app import app

    app.user_options["worker"].add(Option(("--replicas",), help="How many of them to run."))
    try:
        with_options = cli_runner.invoke(celery, [*_PYRAMID, "worker", "--help"], catch_exceptions=False)
    finally:
        app.user_options["worker"].clear()
    assert "--replicas" in with_options.output

    without_options = cli_runner.invoke(celery, [*_PLAIN, "worker", "--help"], catch_exceptions=False)
    assert "--replicas" not in without_options.output


def test_an_invocation_leaves_the_command_parameters_as_it_found_them(cli_runner: CliRunner):
    before = {name: command.params[:] for name, command in celery.commands.items()}

    cli_runner.invoke(celery, [*_PYRAMID, "purge", "--help"], catch_exceptions=False)

    assert {name: command.params for name, command in celery.commands.items()} == before


def test_a_removed_command_says_what_to_use_instead(cli_runner: CliRunner):
    done = cli_runner.invoke(celery, [*_PLAIN, "multi", "start", "w1"])

    assert done.exit_code == 2
    assert "celery-asyncio has no `celery multi`" in done.output
    assert "systemd" in done.output


def test_a_plugin_can_bring_a_removed_command_back(cli_runner: CliRunner, monkeypatch):
    monkeypatch.setitem(celery.commands, "shell", Command("shell", callback=lambda: echo("a shell")))

    done = cli_runner.invoke(celery, [*_PLAIN, "shell"], catch_exceptions=False)

    assert done.output == "a shell\n"


@pytest.mark.parametrize(("pid", "name", "returncode"), [(1, "SIGTERM", 143), (1, "SIGQUIT", 131), (2, "SIGTERM", -15)])
def test_a_signal_during_the_imports_ends_pid_1_as_any_other_process(pid, name, returncode):
    script = f"""
import os, signal, sys
from types import SimpleNamespace
from celery.__main__ import main
os.getpid = lambda: {pid}
sys.modules["celery.bin.celery"] = SimpleNamespace(main=lambda: signal.raise_signal(signal.{name}))
main()
"""

    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False)

    assert done.returncode == returncode, done.stderr
