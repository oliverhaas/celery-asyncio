import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from celery.bin.base import handle_preload_options
from celery.bin.celery import celery
from celery.signals import user_preload_options
from tests.unit.bin.proj.pyramid_celery_app import app as pyramid_app

PYRAMID = ["-A", "tests.unit.bin.proj.pyramid_celery_app"]


@pytest.fixture(autouse=True)
def reset_command_params_between_each_test():
    with contextlib.ExitStack() as stack:
        for command in celery.commands.values():
            # We only need shallow copy -- preload options are appended to the list,
            # existing options are kept as-is
            params_copy = command.params[:]
            patch_instance = patch.object(command, "params", params_copy)
            stack.enter_context(patch_instance)

        yield


@pytest.mark.parametrize(
    "subcommand_with_params",
    [
        ("purge", "-f"),
    ],
)
def test_preload_options(subcommand_with_params: tuple[str, ...], cli_runner: CliRunner):
    # Verify commands like shell and purge can accept preload options.
    # Projects like Pyramid-Celery's ini option should be valid preload
    # options.
    res_without_preload = cli_runner.invoke(
        celery,
        ["-A", "tests.unit.bin.proj.app", *subcommand_with_params, "--ini", "some_ini.ini"],
        catch_exceptions=False,
    )

    # Two assertions rather than one on the whole sentence: click punctuates
    # this message differently across versions (8.4 quotes the option name),
    # and what matters is that the option was rejected, not how it was phrased.
    assert "No such option" in res_without_preload.output
    assert "--ini" in res_without_preload.output
    assert res_without_preload.exit_code == 2

    res_with_preload = cli_runner.invoke(
        celery,
        [
            "-A",
            "tests.unit.bin.proj.pyramid_celery_app",
            *subcommand_with_params,
            "--ini",
            "some_ini.ini",
        ],
        catch_exceptions=False,
    )

    assert res_with_preload.exit_code == 0, res_with_preload.output


@pytest.fixture
def received():
    """Collect the options of every ``user_preload_options`` signal."""
    received = []

    def receive(sender=None, app=None, options=None, **kwargs):
        received.append(dict(options))

    user_preload_options.connect(receive, weak=False)
    yield received
    user_preload_options.disconnect(receive)


@contextlib.contextmanager
def temporary_command(command):
    celery.add_command(command)
    try:
        yield
    finally:
        celery.commands.pop(command.name, None)


def test_plugin_command_without_var_keyword_accepts_preload_options(received):
    """A ``celery.commands`` plugin such as Flower gets the preload options too."""
    entered = []

    @click.command("plugin")
    @click.pass_context
    def plugin(ctx):
        entered.append(True)

    with temporary_command(plugin):
        result = CliRunner().invoke(celery, [*PYRAMID, "plugin", "--ini", "some.ini"], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    assert entered == [True]
    assert received == [{"ini": "some.ini", "ini_var": None}]


def test_plugin_command_may_have_a_type_hint_for_the_type_checker_only(received):
    if TYPE_CHECKING:
        from decimal import Decimal

    @click.command("plugin")
    def plugin(price: Decimal = 0):
        pass

    with temporary_command(plugin):
        result = CliRunner().invoke(celery, [*PYRAMID, "plugin", "--ini", "some.ini"], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    assert received == [{"ini": "some.ini", "ini_var": None}]


def test_plugin_command_keeps_the_preload_options_it_can_accept(received):
    seen = {}

    @click.command("plugin")
    @click.pass_context
    def plugin(ctx, ini, **kwargs):
        seen.update(kwargs, ini=ini)

    with temporary_command(plugin):
        result = CliRunner().invoke(
            celery, [*PYRAMID, "plugin", "--ini", "some.ini", "--ini-var", "a=b"], catch_exceptions=False
        )

    assert result.exit_code == 0, result.output
    assert seen == {"ini": "some.ini", "ini_var": "a=b"}
    assert received == [{"ini": "some.ini", "ini_var": "a=b"}]


def test_decorated_command_without_var_keyword_accepts_preload_options(received):
    """Like ``celery call`` and ``celery result``, which take no ``**kwargs``."""
    entered = []

    @click.command("decorated")
    @click.option("--force", is_flag=True)
    @click.pass_context
    @handle_preload_options
    def decorated(ctx, force):
        entered.append(force)

    with temporary_command(decorated):
        result = CliRunner().invoke(
            celery, [*PYRAMID, "decorated", "--force", "--ini", "some.ini"], catch_exceptions=False
        )

    assert result.exit_code == 0, result.output
    assert entered == [True]
    assert received == [{"ini": "some.ini", "ini_var": None}]


def test_handle_preload_options_ignores_missing_values(received):
    called = []

    @handle_preload_options
    def command(ctx):
        called.append(True)

    command(SimpleNamespace(obj=SimpleNamespace(app=pyramid_app)))

    assert called == [True]
    assert received == []


def test_an_invocation_leaves_the_command_callbacks_as_it_found_them():
    before = {name: command.callback for name, command in celery.commands.items()}

    CliRunner().invoke(celery, [*PYRAMID, "purge", "--help"], catch_exceptions=False)

    assert {name: command.callback for name, command in celery.commands.items()} == before
