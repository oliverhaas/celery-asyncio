# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Entry-point for the :program:`celery` umbrella command."""

import os
import signal
import sys

__all__ = ("main",)


def main() -> None:
    """Entrypoint to the ``celery`` umbrella command."""
    if os.getpid() == 1:
        # The kernel drops a signal that PID 1 of a container has no handler for. Until the
        # command installs its own handlers, exit as every other process does by default.
        # Python itself has a handler for SIGINT.
        for signum in (signal.SIGTERM, signal.SIGQUIT):
            signal.signal(signum, lambda signum, frame: os._exit(128 + signum))

        from celery.platforms import unblock_stop_signals

        unblock_stop_signals()

    from celery.bin.celery import main as _main

    sys.exit(_main())


if __name__ == "__main__":  # pragma: no cover
    main()
