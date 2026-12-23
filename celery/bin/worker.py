# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Program used to start a Celery worker instance."""

import asyncio
import atexit
import contextlib
import os
import sys

import click
from click import ParamType
from click.types import IntParamType, StringParamType

from celery import concurrency
from celery.bin.base import COMMA_SEPARATED_LIST, LOG_LEVEL, CeleryDaemonCommand, CeleryOption, handle_preload_options
from celery.concurrency.base import BasePool
from celery.exceptions import SecurityError, WorkerTerminate
from celery.platforms import EX_FAILURE, EX_OK, START_DIR, detached, maybe_drop_privileges
from celery.utils.log import get_logger
from celery.utils.nodenames import default_nodename, host_format, node_format

logger = get_logger(__name__)


class CeleryBeat(ParamType):
    """Celery Beat flag."""

    name = "beat"

    def convert(self, value, param, ctx):
        if ctx.obj.app.IS_WINDOWS and value:
            self.fail("-B option does not work on Windows.  Please run celery beat as a separate service.")

        return value


class WorkersPool(click.Choice):
    """Workers pool option."""

    name = "pool"

    def __init__(self):
        """Initialize the workers pool option with the relevant choices."""
        super().__init__(concurrency.get_available_pool_names())

    def convert(self, value, param, ctx):
        if isinstance(value, type) and issubclass(value, BasePool):
            return value

        value = super().convert(value, param, ctx)
        worker_pool = ctx.obj.app.conf.worker_pool
        value = concurrency.get_implementation(value)

        if not value:
            value = concurrency.get_implementation(worker_pool)

        return value


class Hostname(StringParamType):
    """Hostname option."""

    name = "hostname"

    def convert(self, value, param, ctx):
        return host_format(default_nodename(value))


class Concurrency(IntParamType):
    """Concurrency option: a number, or "auto" for the size of the pool."""

    def convert(self, value, param, ctx):
        if isinstance(value, str) and value.strip().lower() == "auto":
            return "auto"
        value = super().convert(value, param, ctx)
        if value < 0:
            self.fail(f"{value} is not a number of tasks.", param, ctx)
        return value


CELERY_BEAT = CeleryBeat()
CONCURRENCY = Concurrency()
WORKERS_POOL = WorkersPool()
HOSTNAME = Hostname()

C_FAKEFORK = os.environ.get("C_FAKEFORK")

#: Limit options and the setting each one writes. The worker reads its limits
#: from the configuration; passing them to the pool reached nothing that looks at them.
LIMIT_SETTINGS = {
    "time_limit": "task_time_limit",
    "soft_time_limit": "task_soft_time_limit",
    "max_tasks_per_child": "worker_max_tasks_per_child",
    "max_memory_per_child": "worker_max_memory_per_child",
}

#: The pid of a worker that has detached. ``-D`` may still reach it, in ``-DE`` or from the environment.
DETACHED = "_CELERY_DETACHED"

#: Flags the re-executed worker must not see again: it is already detached.
_DETACH_FLAGS = frozenset({"--detach", "-D"})

#: Options taking a value that the re-executed worker must not see again:
#: `detached()` has dropped the privileges before the exec.
_DETACH_OPTIONS_WITH_VALUE = ("--uid", "--gid")


def loop_concurrency_option(ctx, param, value):
    """Refuse 0, in the setting too, with a message: the pool refuses it with a traceback."""
    if (ctx.obj.app.conf.worker_loop_concurrency if value is None else value) < 1:
        raise click.BadParameter("worker_loop_concurrency must be at least 1")
    return value


def strip_detach_options(argv):
    """Drop the options that must not reach the detached worker.

    Removing the option name on its own left its value behind as a stray
    positional, and the daemon died on a usage error the moment it started,
    with stdout and stderr already detached.
    """
    stripped = []
    skip_value = False
    for arg in argv:
        if skip_value:
            skip_value = False
            continue
        if arg in _DETACH_FLAGS:
            continue
        if arg in _DETACH_OPTIONS_WITH_VALUE:
            skip_value = True
            continue
        if arg.startswith(tuple(f"{option}=" for option in _DETACH_OPTIONS_WITH_VALUE)):
            continue
        stripped.append(arg)
    return stripped


def detach(
    path,
    argv,
    logfile=None,
    pidfile=None,
    uid=None,
    gid=None,
    umask=None,
    workdir=None,
    fake=False,
    app=None,
    executable=None,
    hostname=None,
):
    """Detach program by argv."""
    fake = 1 if C_FAKEFORK else fake
    # `detached()` will attempt to touch the logfile to confirm that error
    # messages won't be lost after detaching stdout/err, but this means we need
    # to pre-format it rather than relying on `setup_logging_subsystem()` like
    # we can elsewhere.
    logfile = node_format(logfile, hostname)
    with detached(logfile, pidfile, uid, gid, umask, workdir, fake, after_forkers=False):
        try:
            if executable is not None:
                path = executable
            if START_DIR:
                with contextlib.suppress(OSError):
                    # --workdir comes again, and may be relative.
                    os.chdir(START_DIR)
            os.environ[DETACHED] = str(os.getpid())
            os.execv(path, [path] + argv)
            return EX_OK
        except Exception:
            if app is None:
                from celery import current_app

                app = current_app
            app.log.setup_logging_subsystem("ERROR", logfile, hostname=hostname)
            logger.critical("Can't exec %r", " ".join([path] + argv), exc_info=True)
            return EX_FAILURE


def unset_if_empty(ctx, param, value):
    """Let the worker read the setting: one given after ``--`` is not in the configuration yet."""
    return value or None


def exit_past_stuck_threads(pool, exitcode):
    """Exit now if threads that the pool gave up on are still running.

    The interpreter joins them at exit, which holds the exit, and any restart, until they return.
    """
    stuck = getattr(pool, "stuck_threads", 0)
    if not stuck:
        return
    logger.warning("Exiting past %d stuck thread(s)", stuck)
    exit_now(exitcode)


def exit_now(exitcode):
    """Run the exit handlers and exit, without waiting for any thread."""
    atexit._run_exitfuncs()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    if exitcode is None:
        exitcode = EX_OK
    elif not isinstance(exitcode, int):
        exitcode = EX_FAILURE
    os._exit(exitcode)


@click.command(cls=CeleryDaemonCommand, context_settings={"allow_extra_args": True})
@click.option(
    "-n",
    "--hostname",
    default=host_format(default_nodename(None)),
    cls=CeleryOption,
    type=HOSTNAME,
    help_group="Worker Options",
    help="Set custom hostname (e.g., 'w1@%h').  Expands: %h (hostname), %n (name) and %d, (domain).",
)
@click.option(
    "-D",
    "--detach",
    cls=CeleryOption,
    is_flag=True,
    default=False,
    help_group="Worker Options",
    help="Start worker as a background process.",
)
@click.option(
    "-S",
    "--statedb",
    cls=CeleryOption,
    type=click.Path(),
    callback=unset_if_empty,
    help_group="Worker Options",
    help="Path to the state database. The extension '.db' may be appended to the filename.",
)
@click.option(
    "-l",
    "--loglevel",
    default="WARNING",
    cls=CeleryOption,
    type=LOG_LEVEL,
    help_group="Worker Options",
    help="Logging level.",
)
@click.option(
    "--prefetch-multiplier",
    type=int,
    metavar="<prefetch multiplier>",
    callback=unset_if_empty,
    cls=CeleryOption,
    help_group="Worker Options",
    help="Set custom prefetch multiplier value for this worker instance.",
)
@click.option(
    "-c",
    "--concurrency",
    type=CONCURRENCY,
    metavar="<concurrency>",
    callback=unset_if_empty,
    cls=CeleryOption,
    help_group="Pool Options",
    help="Concurrency the prefetch count is based on. The asyncio pool takes its size from --loop-workers, "
    "--loop-concurrency and --sync-workers, and this defaults to that size, as does 'auto'.",
)
@click.option(
    "-P",
    "--pool",
    default="asyncio",
    type=WORKERS_POOL,
    cls=CeleryOption,
    help_group="Pool Options",
    help="Pool implementation.",
)
@click.option(
    "--loop-workers",
    type=click.IntRange(min=0),
    cls=CeleryOption,
    callback=unset_if_empty,
    help_group="Pool Options",
    help="Number of event loop threads for async tasks.",
)
@click.option(
    "--loop-concurrency",
    type=click.IntRange(min=0),
    cls=CeleryOption,
    callback=loop_concurrency_option,
    help_group="Pool Options",
    help="Max concurrent async tasks per event loop thread.",
)
@click.option(
    "--sync-workers",
    type=click.IntRange(min=0),
    cls=CeleryOption,
    callback=unset_if_empty,
    help_group="Pool Options",
    help="Number of threads for sync tasks.",
)
@click.option(
    "-E",
    "--task-events",
    "--events",
    is_flag=True,
    default=None,
    cls=CeleryOption,
    help_group="Pool Options",
    help="Send task-related events that can be captured by monitors like celery events, celerymon, and others.",
)
@click.option(
    "--time-limit",
    type=float,
    cls=CeleryOption,
    help_group="Pool Options",
    help="Enables a hard time limit (in seconds int/float) for tasks.",
)
@click.option(
    "--soft-time-limit",
    type=float,
    cls=CeleryOption,
    help_group="Pool Options",
    help="Enables a soft time limit (in seconds int/float) for tasks.",
)
@click.option(
    "--max-tasks-per-child",
    type=int,
    cls=CeleryOption,
    help_group="Pool Options",
    help="Maximum number of tasks a pool worker can execute before it's terminated and replaced by a new worker.",
)
@click.option(
    "--max-memory-per-child",
    type=int,
    cls=CeleryOption,
    help_group="Pool Options",
    help="Maximum amount of resident memory, in KiB, that may be "
    "consumed by a child process before it will be replaced "
    "by a new one.  If a single task causes a child process "
    "to exceed this limit, the task will be completed and "
    "the child process will be replaced afterwards.\n"
    "Default: no limit.",
)
@click.option("--purge", "--discard", is_flag=True, cls=CeleryOption, help_group="Queue Options")
@click.option("--queues", "-Q", type=COMMA_SEPARATED_LIST, cls=CeleryOption, help_group="Queue Options")
@click.option("--exclude-queues", "-X", type=COMMA_SEPARATED_LIST, cls=CeleryOption, help_group="Queue Options")
@click.option("--include", "-I", type=COMMA_SEPARATED_LIST, cls=CeleryOption, help_group="Queue Options")
@click.option("--without-gossip", is_flag=True, cls=CeleryOption, help_group="Features")
@click.option("--without-mingle", is_flag=True, cls=CeleryOption, help_group="Features")
@click.option("--without-heartbeat", is_flag=True, cls=CeleryOption, help_group="Features")
@click.option("--heartbeat-interval", type=int, cls=CeleryOption, help_group="Features")
@click.option("-B", "--beat", type=CELERY_BEAT, cls=CeleryOption, is_flag=True, help_group="Embedded Beat Options")
@click.option(
    "-s",
    "--schedule-filename",
    "--schedule",
    callback=unset_if_empty,
    cls=CeleryOption,
    help_group="Embedded Beat Options",
)
@click.option("--scheduler", cls=CeleryOption, help_group="Embedded Beat Options")
@click.pass_context
@handle_preload_options
def worker(
    ctx,
    hostname=None,
    pool_cls=None,
    app=None,
    uid=None,
    gid=None,
    loglevel=None,
    logfile=None,
    pidfile=None,
    statedb=None,
    **kwargs,
):
    """Start worker instance.

    \b
    Examples
    --------

    \b
    $ celery --app=proj worker -l INFO
    $ celery -A proj worker -l INFO -Q hipri,lopri
    $ celery -A proj worker --concurrency=4

    """
    try:
        app = ctx.obj.app
        for option, setting in LIMIT_SETTINGS.items():
            value = kwargs.pop(option, None)
            if value is not None:
                app.conf[setting] = value
        if ctx.args:
            try:
                app.config_from_cmdline(ctx.args, namespace="worker")
            except (KeyError, ValueError) as e:
                # TODO: Improve the error messages
                raise click.UsageError(
                    f"Unable to parse extra configuration from command line.\nReason: {e}", ctx=ctx
                ) from e
        if kwargs.get("detach", False) and os.environ.get(DETACHED) != str(os.getpid()):
            argv = ["-m", "celery"] + strip_detach_options(sys.argv[1:])

            return detach(
                sys.executable,
                argv,
                logfile=logfile,
                pidfile=node_format(pidfile, hostname),
                uid=uid,
                gid=gid,
                umask=kwargs.get("umask"),
                workdir=kwargs.get("workdir"),
                app=app,
                executable=kwargs.get("executable"),
                hostname=hostname,
            )

        maybe_drop_privileges(uid=uid, gid=gid)
        worker = app.Worker(
            hostname=hostname,
            pool_cls=pool_cls,
            loglevel=loglevel,
            logfile=logfile,  # node format handled by celery.app.log.setup
            pidfile=node_format(pidfile, hostname),
            statedb=node_format(statedb or app.conf.worker_state_db, hostname),
            no_color=ctx.obj.no_color,
            quiet=ctx.obj.quiet,
            **kwargs,
        )
        with asyncio.Runner() as runner:
            try:
                runner.run(worker.start())
            except WorkerTerminate as exc:
                # Ctrl+C once more during a cold shutdown: the runner and the interpreter would wait for the tasks.
                exit_now(exc.code)
        exit_past_stuck_threads(worker.pool, worker.exitcode)
        ctx.exit(worker.exitcode)
    except SecurityError as e:
        ctx.obj.error(e.args[0])
        ctx.exit(1)
