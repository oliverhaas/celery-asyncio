"""Hide what differs from one computer to the next: the shell, the host name, the time zone and the user root."""

import os
import socket
import time

KEPT = ("HOME", "LANG", "LC_", "LD_", "PATH", "PYTHON", "SYSTEMROOT", "TMPDIR", "VIRTUAL_ENV")
FROM_THE_SHELL = {name: value for name, value in os.environ.items() if not name.startswith(KEPT)}


def hide():
    """Call this before celery is imported, which reads some of it only once."""
    while FROM_THE_SHELL:
        os.environ.pop(FROM_THE_SHELL.popitem()[0], None)
    os.environ["C_FORCE_ROOT"] = "1"
    os.environ["TZ"] = "Asia/Kolkata"
    time.tzset()
    socket.gethostname = lambda: "computer.example"
