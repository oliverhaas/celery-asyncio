# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Worker command-line program.

This module is the 'program-version' of :mod:`celery.worker`.

It does everything necessary to run that module
as an actual application, like installing signal handlers,
platform tweaks, and so on.
"""

import atexit
import contextlib
import logging
import os
import platform as _platform
import sys
import tempfile
from datetime import datetime
from functools import partial

from kombu.serialization import pickle
from kombu.utils.encoding import safe_str
from kombu.utils.eventloop import current_loop

# Signal constants - in asyncio mode we use threads not processes
REMAP_SIGTERM = os.environ.get("REMAP_SIGTERM")


from celery import VERSION_BANNER, platforms, signals
from celery.app import trace
from celery.loaders.app import AppLoader
from celery.platforms import EX_FAILURE, EX_OK, check_privileges, current_process, isatty
from celery.utils import static, term
from celery.utils.debug import cry
from celery.utils.imports import qualname
from celery.utils.log import get_logger, in_sighandler
from celery.utils.text import pluralize
from celery.utils.time import humanize_seconds
from celery.worker import WorkController
from celery.worker.background import spawn
from celery.worker.components import stop_pool

__all__ = ("Worker",)

logger = get_logger(__name__)

#: Set by a worker that restarts itself: its pid, and the file descriptor of what is revoked.
REVOKED_HANDOVER = "_CELERY_REVOKED_HANDOVER"

#: The pid of a worker that restarted itself at one of its limits, not at the wish of its user.
SELF_RESTART = "_CELERY_SELF_RESTART"

#: Set while the end of this process is a restart. A signal to stop takes it back.
_restart_at_exit = False

ARTLINES = [
    " --------------",
    "--- ***** -----",
    "-- ******* ----",
    "- *** --- * ---",
    "- ** ----------",
    "- ** ----------",
    "- ** ----------",
    "- ** ----------",
    "- *** --- * ---",
    "-- ******* ----",
    "--- ***** -----",
    " --------------",
]

BANNER = """\
{hostname} v{version}

{platform} {timestamp}

[config]
.> app:         {app}
.> transport:   {conninfo}
.> results:     {results}
.> concurrency: {concurrency}
.> task events: {events}

[queues]
{queues}
"""

EXTRA_INFO_FMT = """
[tasks]
{tasks}
"""


def safe_say(msg, f=sys.__stderr__):
    if hasattr(f, "fileno") and f.fileno() is not None:
        try:
            os.write(f.fileno(), f"\n{msg}\n".encode())
        except OSError:
            # A closed pipe (`celery worker | tee`, then Ctrl+C) must not stop the shutdown.
            pass


class Worker(WorkController):
    """Worker as a program."""

    def on_before_init(self, quiet=False, **kwargs):
        self.quiet = quiet
        trace.setup_worker_optimizations(self.app, self.hostname)

        # this signal can be used to set up configuration for
        # workers by name.
        signals.celeryd_init.send(
            sender=self.hostname,
            instance=self,
            conf=self.app.conf,
            options=kwargs,
        )
        check_privileges(self.app.conf.accept_content)

    def on_after_init(self, purge=False, no_color=None, redirect_stdouts=None, redirect_stdouts_level=None, **kwargs):
        self.redirect_stdouts = self.app.either("worker_redirect_stdouts", redirect_stdouts)
        self.redirect_stdouts_level = self.app.either("worker_redirect_stdouts_level", redirect_stdouts_level)
        # What is in the queues now was sent to this worker, or is what it gave back.
        self.purge = os.environ.pop(SELF_RESTART, "") != str(os.getpid()) and purge
        self.no_color = no_color
        self._isatty = isatty(sys.stdout)
        self.colored = self.app.log.colored(self.logfile, enabled=not no_color if no_color is not None else no_color)

    def on_init_blueprint(self):
        self._custom_logging = self.setup_logging()
        # apply task execution optimizations
        # -- This will finalize the app!
        trace.setup_worker_optimizations(self.app, self.hostname)
        _take_over_revoked()

    async def on_start(self):
        app = self.app
        super().on_start()

        # this signal can be used to, for example, change queues after
        # the -Q option has been applied.
        signals.celeryd_after_setup.send(
            sender=self.hostname,
            instance=self,
            conf=app.conf,
        )

        if self.purge:
            await self.purge_messages()

        if not self.quiet:
            self.emit_banner()

        self.set_process_status("-active-")
        self.install_platform_tweaks(self)
        if not self._custom_logging and self.redirect_stdouts:
            app.log.redirect_stdouts(self.redirect_stdouts_level)

    def emit_banner(self):
        # Dump configuration to screen so we have some basic information
        # for when users sends bug reports.
        use_image = term.supports_images()
        if use_image:
            print(term.imgcat(static.logo()))
        print(
            safe_str(
                "".join(
                    [
                        str(self.colored.cyan(" \n", self.startup_info(artlines=not use_image))),
                        str(self.colored.reset(self.extra_info() or "")),
                    ]
                )
            ),
            file=sys.__stdout__,
            flush=True,
        )

    def on_consumer_ready(self, consumer):
        signals.worker_ready.send(sender=consumer)
        logger.info("%s ready.", safe_str(self.hostname))

    def setup_logging(self, colorize=None):
        if colorize is None and self.no_color is not None:
            colorize = not self.no_color
        return self.app.log.setup(
            self.loglevel,
            self.logfile,
            redirect_stdouts=False,
            colorize=colorize,
            hostname=self.hostname,
        )

    async def purge_messages(self):
        # This runs on the worker's own event loop, so the blocking
        # Control.purge() would ask the loop it is on to run something for it.
        conn = self.app.connection_for_write()
        try:
            await self._ensure_connected(conn)
            count = await self.app.control.apurge(connection=conn)
        finally:
            await conn.close()
        if count:  # pragma: no cover
            print(f"purge: Erased {count} {pluralize(count, 'message')} from the queue.\n", flush=True)

    async def _ensure_connected(self, conn):
        """Connect to the broker, retrying if the app is configured to.

        ``--purge`` runs from :meth:`on_start`, before the consumer and its
        retries, which makes ``broker_connection_retry_on_startup`` the setting
        that decides whether to retry, falling back to ``broker_connection_retry``
        for apps that predate it.
        """
        retry = self.app.conf.broker_connection_retry_on_startup
        if retry is None:
            retry = self.app.conf.broker_connection_retry
        if not retry:
            await conn.connect()
            return

        def _error_handler(exc, interval):
            logger.error(
                "purge: Connection error: %s. Trying again %s...",
                exc,
                humanize_seconds(interval, "in", " "),
            )

        await conn.ensure_connection(_error_handler, self.app.conf.broker_connection_max_retries)

    def tasklist(self, include_builtins=True, sep="\n", int_="celery."):
        return sep.join(
            f"  . {task}"
            for task in sorted(self.app.tasks)
            if (not task.startswith(int_) if not include_builtins else task)
        )

    def extra_info(self):
        if self.loglevel is None:
            return None
        if self.loglevel <= logging.INFO:
            include_builtins = self.loglevel <= logging.DEBUG
            tasklist = self.tasklist(include_builtins=include_builtins)
            return EXTRA_INFO_FMT.format(tasks=tasklist)

    def startup_info(self, artlines=True):
        app = self.app
        info = self.pool.info
        concurrency = str(info["max-concurrency"])
        if "sync-workers" in info:
            concurrency += f" ({info['loop-workers'] * info['loop-concurrency']} async + {info['sync-workers']} sync)"
        appr = "{}:{:#x}".format(app.main or "__main__", id(app))
        if not isinstance(app.loader, AppLoader):
            loader = qualname(app.loader)
            loader = loader.removeprefix("celery.loaders")
            appr += f" ({loader})"
        pool = self.pool_cls
        if not isinstance(pool, str):
            pool = pool.__module__
        concurrency += f" ({pool.split('.')[-1]})"
        events = "ON"
        if not self.task_events:
            events = "OFF (enable -E to monitor tasks in this worker)"

        banner = BANNER.format(
            app=appr,
            hostname=safe_str(self.hostname),
            timestamp=datetime.now().replace(microsecond=0),
            version=VERSION_BANNER,
            conninfo=self.app.connection().as_uri(),
            results=self.app.backend.as_uri(),
            concurrency=concurrency,
            platform=safe_str(_platform.platform()),
            events=events,
            queues=app.amqp.queues.format(indent=0, indent_first=False),
        ).splitlines()

        # integrate the ASCII art.
        if artlines:
            for i, _ in enumerate(banner):
                try:
                    banner[i] = " ".join([ARTLINES[i], banner[i]])
                except IndexError:
                    banner[i] = " " * 16 + banner[i]
        return "\n".join(banner) + "\n"

    def install_platform_tweaks(self, worker):
        """Install platform specific tweaks and workarounds."""
        if self.app.IS_macOS:
            self.macOS_proxy_detection_workaround()

        # Install signal handler so SIGHUP restarts the worker.
        if not self._isatty:
            # only install HUP handler if detached from terminal,
            # so closing the terminal window doesn't restart the worker
            # into the background.
            if self.app.IS_macOS:
                # macOS can't exec from a process using threads.
                # See https://github.com/celery/celery/issues#issue/152
                install_HUP_not_supported_handler(worker)
            else:
                install_worker_restart_handler(worker)
        install_worker_term_handler(worker)
        install_worker_term_hard_handler(worker)
        install_worker_int_handler(worker)
        install_cry_handler()
        platforms.unblock_stop_signals()

    def macOS_proxy_detection_workaround(self):
        """See https://github.com/celery/celery/issues#issue/161."""
        os.environ.setdefault("celery_dummy_proxy", "set_by_celeryd")

    def set_process_status(self, info):
        return platforms.set_mp_process_title(
            "celeryd",
            info=f"{info} ({platforms.strargv(sys.argv)})",
            hostname=self.hostname,
        )


def _shutdown_handler(worker: Worker, sig="SIGTERM", how="Warm", callback=None, exitcode=EX_OK, verbose=True):
    """Install signal handler for warm/cold shutdown.

    The handler will run from the MainProcess.

    Args:
        worker (Worker): The worker that received the signal.
        sig (str, optional): The signal that was received. Defaults to 'TERM'.
        how (str, optional): The type of shutdown to perform. Defaults to 'Warm'.
        callback (Callable, optional): Signal handler. Defaults to None.
        exitcode (int, optional): The exit code to use. Defaults to EX_OK.
        verbose (bool, optional): Whether to print the type of shutdown. Defaults to True.
    """

    def _handle_request(*args):
        global _restart_at_exit

        _restart_at_exit = False
        flag, code = {"Warm": "should_stop", "Cold": "should_terminate"}[how], exitcode
        with in_sighandler():
            from celery.worker import state

            try:
                if current_process()._name == "MainProcess":
                    if callback and callback(worker) is True:
                        # A soft shutdown begins as a warm one: the other flag would keep
                        # the errors of the tasks it waits for out of the backend. The
                        # exit code is the one of a cold shutdown, which reports no failure.
                        flag, code = "should_stop", EX_OK
                    if verbose:
                        safe_say(f"worker: {how} shutdown (MainProcess)", sys.__stdout__)
                    signals.worker_shutting_down.send(
                        sender=worker.hostname,
                        sig=sig,
                        how=how,
                        exitcode=exitcode,
                    )
            finally:
                # Queued behind the work the callback handed to the loop, so the
                # worker does not start to shut down before that work is done.
                call_soon(setattr, state, flag, code)

    _handle_request.__name__ = str(f"worker_{how}")
    platforms.signals[sig] = _handle_request


def on_hard_shutdown(worker: Worker):
    """Signal handler for hard shutdown.

    The handler will terminate the worker immediately by force using the exit code ``EX_FAILURE``.

    In practice, you should never get here, as the standard shutdown process should be enough.
    This handler is only for the worst-case scenario, where the worker is stuck and cannot be
    terminated gracefully (e.g., spamming the Ctrl+C in the terminal to force the worker to terminate).

    Args:
        worker (Worker): The worker that received the signal.

    Raises:
        WorkerTerminate: This exception will be raised in the MainProcess to terminate the worker immediately.
    """
    from celery.exceptions import WorkerTerminate

    raise WorkerTerminate(EX_FAILURE)


def during_soft_shutdown(worker: Worker):
    """This signal handler is called when the worker is in the middle of the soft shutdown process.

    When the worker is in the soft shutdown process, it is waiting for tasks to finish. If the worker
    receives a SIGINT (Ctrl+C) or SIGQUIT signal (or possibly SIGTERM if REMAP_SIGTERM is set to "SIGQUIT"),
    the handler will cancels all unacked requests to allow the worker to terminate gracefully and replace the
    signal handler for SIGINT and SIGQUIT with the hard shutdown handler ``on_hard_shutdown`` to terminate
    the worker immediately by force next time the signal is received.

    It will give the worker once last chance to gracefully terminate (the cold shutdown), after canceling all
    unacked requests, before using the hard shutdown handler to terminate the worker forcefully.

    Args:
        worker (Worker): The worker that received the signal.
    """
    # Replace the signal handler for SIGINT (Ctrl+C) and SIGQUIT (and possibly SIGTERM)
    # with the hard shutdown handler to terminate the worker immediately by force
    install_worker_term_hard_handler(worker, sig="SIGINT", callback=on_hard_shutdown, verbose=False)
    install_worker_term_hard_handler(worker, sig="SIGQUIT", callback=on_hard_shutdown)

    # Cancel all unacked requests and allow the worker to terminate naturally
    if worker.consumer:
        call_soon(worker.consumer.cancel_active_requests)

    safe_say("Waiting gracefully for cold shutdown to complete...", sys.__stdout__)


def on_cold_shutdown(worker: Worker) -> bool:
    """Escalate the next signal and cancel the running tasks, returning whether they get time to finish first.

    Called for SIGQUIT, a second SIGINT (Ctrl+C), and SIGTERM when REMAP_SIGTERM is "SIGQUIT".
    """
    safe_say("worker: Hitting Ctrl+C again will terminate all running tasks!", sys.__stdout__)

    # Replace the signal handler for SIGINT (Ctrl+C) and SIGQUIT (and possibly SIGTERM)
    install_worker_term_hard_handler(worker, sig="SIGINT", callback=during_soft_shutdown)
    install_worker_term_hard_handler(worker, sig="SIGQUIT", callback=during_soft_shutdown)
    if REMAP_SIGTERM == "SIGQUIT":
        install_worker_term_hard_handler(worker, sig="SIGTERM", callback=during_soft_shutdown)

    if current_loop() is not None and worker.app.conf.worker_soft_shutdown_timeout > 0:
        call_soon(start_soft_shutdown, worker)
        return True
    call_soon(cancel_running_tasks, worker)
    return False


def start_soft_shutdown(worker: Worker):
    """Let the running tasks finish for a while, then cancel them."""

    async def soft_shutdown():
        await worker.wait_for_soft_shutdown()
        cancel_running_tasks(worker)

    if worker.pool:
        worker.pool.flush()
    worker.soft_shutdown = spawn(soft_shutdown(), name="celery-soft-shutdown")


def cancel_running_tasks(worker: Worker):
    """Drop the jobs that have not started, cancel the running ones and stop the pool."""
    # Before anything is cancelled, so the hard-timeout handler knows the
    # terminations below are deliberate and does not record them as task
    # failures (upstream 63c191022). The signal handler sets this too, but only
    # after this runs.
    from celery.worker import state

    state.should_terminate = True

    # Cancel all unacked requests and allow the worker to terminate naturally
    if worker.consumer:
        # Before the cancels: a slot one of them frees would start a queued job,
        # acknowledge it, and cancel it with the rest.
        if worker.consumer.pool:
            worker.consumer.pool.flush()
        worker.consumer.cancel_active_requests()

        # Stop the pool so finished tasks still reach on_success(). The pool joins
        # its threads, so the stop goes to a helper thread the loop waits on.
        if worker.consumer.pool:
            if current_loop() is None:
                worker.consumer.pool.stop()
            else:
                spawn(stop_pool(worker.consumer.pool), name="celery-pool-stop")


def call_soon(fun, *args):
    """Run ``fun`` on this thread's event loop once the current callback returns, or now without a loop.

    A signal handler runs on the loop thread between two bytecodes, so the code it
    interrupted can hold a lock the handler needs, such as the pool's job lock.
    """
    loop = current_loop()
    if loop is None:
        fun(*args)
    else:
        loop.call_soon_threadsafe(fun, *args)


# Allow SIGTERM to be remapped to SIGQUIT to initiate cold shutdown instead of warm shutdown using SIGTERM
if REMAP_SIGTERM == "SIGQUIT":
    install_worker_term_handler = partial(
        _shutdown_handler,
        sig="SIGTERM",
        how="Cold",
        callback=on_cold_shutdown,
        exitcode=EX_FAILURE,
    )
else:
    install_worker_term_handler = partial(
        _shutdown_handler,
        sig="SIGTERM",
        how="Warm",
    )


install_worker_term_hard_handler = partial(
    _shutdown_handler,
    sig="SIGQUIT",
    how="Cold",
    callback=on_cold_shutdown,
    exitcode=EX_FAILURE,
)


def on_SIGINT(worker):
    safe_say("worker: Hitting Ctrl+C again will initiate cold shutdown, terminating all running tasks!", sys.__stdout__)
    install_worker_term_hard_handler(worker, sig="SIGINT", verbose=False)


install_worker_int_handler = partial(
    _shutdown_handler,
    sig="SIGINT",
    callback=on_SIGINT,
    exitcode=EX_FAILURE,
)


def _hand_over_revoked():
    """Return an unnamed file with what is revoked, for the process this one is about to become."""
    from celery.worker import state

    with state._lock:
        revoked = list(state.revoked), dict(state.revoked_stamps)
    # Up to 50,000 ids are too many for the environment. Unnamed, the file is
    # private to this process and gone if the restart fails.
    if hasattr(os, "memfd_create"):
        file = os.fdopen(os.memfd_create("celery-revoked"), "w+b")
    else:
        file = tempfile.TemporaryFile()
    pickle.dump(revoked, file)
    file.seek(0)
    os.set_inheritable(file.fileno(), True)
    # The pid stays over an exec. A child process with this variable has another one.
    os.environ[REVOKED_HANDOVER] = f"{os.getpid()}:{file.fileno()}"
    return file


def _take_over_revoked():
    """Revoke again what was revoked in this worker before it restarted itself."""
    from celery.worker import state

    pid, _, fd = os.environ.pop(REVOKED_HANDOVER, "").partition(":")
    if pid != str(os.getpid()):
        return
    try:
        with open(int(fd), "rb") as file:
            task_ids, stamps = pickle.load(file)
    except Exception:
        logger.exception("Cannot read what was revoked before the restart")
        return
    state.merge_revoked(task_ids)
    with state._lock:
        state.revoked_stamps.update(stamps)


def restart_at_exit():
    """Start this process again, as it was started, once the worker has shut down."""
    global _restart_at_exit

    _restart_at_exit = True
    atexit.unregister(_reload_current_worker)
    atexit.register(_reload_current_worker)


def _reload_current_worker():
    if not _restart_at_exit:
        return
    keep = [sys.__stdin__, sys.__stdout__, sys.__stderr__]
    try:
        keep.append(_hand_over_revoked())
    except Exception:
        logger.exception("The restarted worker will not know what was revoked")
    # atexit runs the newest handler first, so the ones registered before this
    # one, such as the statedb save, would never run past the exec.
    atexit.unregister(_reload_current_worker)
    atexit._run_exitfuncs()
    platforms.release_stop_signals()
    if not _restart_at_exit:
        return
    platforms.close_open_fds(keep)
    # sys.argv has lost `-m` and the options of the interpreter, and a relative
    # path in the command line counts from the first working directory.
    if platforms.START_DIR:
        with contextlib.suppress(OSError):
            os.chdir(platforms.START_DIR)
    os.execv(sys.executable, [sys.executable, *(sys.orig_argv[1:] if sys.orig_argv else sys.argv)])


def install_worker_restart_handler(worker, sig="SIGHUP"):

    def restart_worker_sig_handler(*args):
        """Signal handler restarting the current python program."""
        with in_sighandler():
            safe_say(f"Restarting celery worker ({' '.join(sys.argv)})", sys.__stdout__)
        restart_at_exit()
        from celery.worker import state

        state.should_stop = EX_OK

    platforms.signals[sig] = restart_worker_sig_handler


def install_cry_handler(sig="SIGUSR1"):
    def cry_handler(*args):
        """Signal handler logging the stack-trace of all active threads."""
        with in_sighandler():
            safe_say(cry())

    platforms.signals[sig] = cry_handler


def install_HUP_not_supported_handler(worker, sig="SIGHUP"):

    def warn_on_HUP_handler(signum, frame):
        with in_sighandler():
            safe_say(f"{sig} not supported: Restarting with {sig} is unstable on this platform!")

    platforms.signals[sig] = warn_on_HUP_handler
