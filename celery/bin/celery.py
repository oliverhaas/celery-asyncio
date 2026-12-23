# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Celery Command Line Interface."""

import os
import pathlib
import traceback
from importlib.metadata import entry_points

import click
import click.exceptions
from click_didyoumean import DYMGroup
from click_plugins import with_plugins

from celery import VERSION_BANNER
from celery.app.utils import find_app
from celery.bin.base import CeleryCommand, CeleryOption, CLIContext, consume_preload_options
from celery.bin.beat import beat
from celery.bin.call import call
from celery.bin.control import control, inspect, status
from celery.bin.list import list_
from celery.bin.purge import purge
from celery.bin.result import result
from celery.bin.worker import worker

UNABLE_TO_LOAD_APP_MODULE_NOT_FOUND = click.style(
    """
Unable to load celery application.
The module {0} was not found.""",
    fg="red",
)

UNABLE_TO_LOAD_APP_ERROR_OCCURRED = click.style(
    """
Unable to load celery application.
While trying to load the module {0} the following error occurred:
{1}""",
    fg="red",
)

UNABLE_TO_LOAD_APP_APP_MISSING = click.style("""
Unable to load celery application.
{0}""")


_PLUGINS = entry_points(group="celery.commands")

# Commands of Celery that are not here, and what to do instead.
_REMOVED_COMMANDS = {
    "amqp": "Use the tools of the broker, such as rabbitmqadmin.",
    "events": "Use Flower, or read the events with app.events.Receiver().",
    "graph": "Nothing replaces it.",
    "logtool": "Nothing replaces it.",
    "migrate": "Use the tools of the broker, such as the shovel plugin of RabbitMQ.",
    "multi": "Start each worker from a service manager such as systemd, or with `celery worker --detach`.",
    "shell": "Start python and import your app.",
    "upgrade": "Run it in Celery, before the switch to celery-asyncio.",
}


class _Commands(DYMGroup):
    def resolve_command(self, ctx, args):
        name = args[0]
        if name in _REMOVED_COMMANDS and self.get_command(ctx, name) is None:
            ctx.fail(f"celery-asyncio has no `celery {name}`. {_REMOVED_COMMANDS[name]}")
        return super().resolve_command(ctx, args)


@with_plugins(_PLUGINS)
@click.group(cls=_Commands, invoke_without_command=True)
@click.option(
    "-A",
    "--app",
    envvar="APP",
    cls=CeleryOption,
    # May take either: a str when invoked from command line (Click),
    # or a Celery object when invoked from inside Celery; hence the
    # need to prevent Click from "processing" the Celery object and
    # converting it into its str representation.
    type=click.UNPROCESSED,
    help_group="Global Options",
)
@click.option("-b", "--broker", envvar="BROKER_URL", cls=CeleryOption, help_group="Global Options")
@click.option("--result-backend", envvar="RESULT_BACKEND", cls=CeleryOption, help_group="Global Options")
@click.option("--loader", envvar="LOADER", cls=CeleryOption, help_group="Global Options")
@click.option("--config", envvar="CONFIG_MODULE", cls=CeleryOption, help_group="Global Options")
@click.option(
    "--workdir",
    cls=CeleryOption,
    type=pathlib.Path,
    callback=lambda _, __, wd: os.chdir(wd) if wd else None,
    is_eager=True,
    help_group="Global Options",
)
@click.option("-C", "--no-color", envvar="NO_COLOR", is_flag=True, cls=CeleryOption, help_group="Global Options")
@click.option("-q", "--quiet", is_flag=True, cls=CeleryOption, help_group="Global Options")
@click.option("--version", cls=CeleryOption, is_flag=True, help_group="Global Options")
@click.option(
    "--skip-checks",
    envvar="SKIP_CHECKS",
    cls=CeleryOption,
    is_flag=True,
    help_group="Global Options",
    help="Skip Django core checks on startup. Setting the SKIP_CHECKS environment "
    "variable to any non-empty string will have the same effect.",
)
@click.pass_context
def celery(ctx, app, broker, result_backend, loader, config, workdir, no_color, quiet, version, skip_checks):
    """Celery command entrypoint."""
    if version:
        click.echo(VERSION_BANNER)
        ctx.exit()
    elif ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        ctx.exit()

    if loader:
        # Default app takes loader from this env (Issue #1066).
        os.environ["CELERY_LOADER"] = loader
    if broker:
        os.environ["CELERY_BROKER_URL"] = broker
    if result_backend:
        os.environ["CELERY_RESULT_BACKEND"] = result_backend
    if config:
        os.environ["CELERY_CONFIG_MODULE"] = config
    if skip_checks:
        os.environ["CELERY_SKIP_CHECKS"] = "true"

    if isinstance(app, str):
        try:
            app = find_app(app)
        except ModuleNotFoundError as e:
            if e.name != app:
                exc = traceback.format_exc()
                ctx.fail(UNABLE_TO_LOAD_APP_ERROR_OCCURRED.format(app, exc))
            ctx.fail(UNABLE_TO_LOAD_APP_MODULE_NOT_FOUND.format(e.name))
        except AttributeError as e:
            attribute_name = e.args[0].capitalize()
            ctx.fail(UNABLE_TO_LOAD_APP_APP_MISSING.format(attribute_name))
        except Exception:
            exc = traceback.format_exc()
            ctx.fail(UNABLE_TO_LOAD_APP_ERROR_OCCURRED.format(app, exc))

    ctx.obj = CLIContext(app=app, no_color=no_color, workdir=workdir, quiet=quiet)

    add_user_options(ctx, ctx.obj.app)


def add_user_options(ctx, app):
    """Give the commands the options `app` declares, for this invocation only.

    The commands are module-level singletons, so extending their parameter
    lists in place left one app's options on them for good: a later invocation
    with a different app accepted an option that app knows nothing about and
    then handed the command a keyword argument it has no parameter for.
    """
    preload_options = list(app.user_options.get("preload", []))
    additions = {command: list(preload_options) for command in celery.commands.values()}
    for command, group in ((worker, "worker"), (beat, "beat")):
        additions.setdefault(command, []).extend(app.user_options.get(group, []))

    originals = {command: (command.params, command.callback) for command in additions}

    def restore():
        for command, (params, callback) in originals.items():
            command.params = params
            command.callback = callback

    ctx.call_on_close(restore)
    for command, options in additions.items():
        if options:
            command.params = [*command.params, *options]
        if preload_options:
            # Plugin callbacks such as Flower's have no parameter for these options.
            command.callback = consume_preload_options(command.callback)


@celery.command(cls=CeleryCommand)
@click.pass_context
def report(ctx, **kwargs):
    """Shows information useful to include in bug-reports."""
    app = ctx.obj.app
    app.loader.import_default_modules()
    ctx.obj.echo(app.bugreport())


celery.add_command(purge)
celery.add_command(call)
celery.add_command(beat)
celery.add_command(list_)
celery.add_command(result)
celery.add_command(status)
celery.add_command(worker)
celery.add_command(inspect)
celery.add_command(control)

# Monkey-patch click to display a custom error
# when -A or --app are used as sub-command options instead of as options
# of the global command.

previous_show_implementation = click.exceptions.NoSuchOption.show

WRONG_APP_OPTION_USAGE_MESSAGE = """You are using `{option_name}` as an option of the {info_name} sub-command:
celery {info_name} {option_name} celeryapp <...>

The support for this usage was removed in Celery 5.0. Instead you should use `{option_name}` as a global option:
celery {option_name} celeryapp {info_name} <...>"""


def _show(self, file=None):
    if self.option_name in ("-A", "--app"):
        self.ctx.obj.error(
            WRONG_APP_OPTION_USAGE_MESSAGE.format(option_name=self.option_name, info_name=self.ctx.info_name), fg="red"
        )
    previous_show_implementation(self, file=file)


click.exceptions.NoSuchOption.show = _show  # type: ignore[method-assign]


def main() -> int:
    """Start celery umbrella command.

    This function is the main entrypoint for the CLI.

    :return: The exit code of the CLI.
    """
    return celery(auto_envvar_prefix="CELERY")
