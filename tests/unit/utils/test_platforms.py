import errno
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
from unittest.mock import Mock, call, patch

import pytest

import tests.skip
from celery import platforms
from celery.exceptions import SecurityError, SecurityWarning
from celery.platforms import (
    ASSUMING_ROOT,
    ROOT_DISALLOWED,
    ROOT_DISCOURAGED,
    DaemonContext,
    LockFailed,
    Pidfile,
    check_privileges,
    close_open_fds,
    create_pidlock,
    detached,
    fd_by_path,
    get_fdmax,
    ignore_errno,
    isatty,
    maybe_drop_privileges,
    parse_gid,
    parse_uid,
    set_mp_process_title,
    set_process_title,
    signals,
)
from celery.utils.text import WhateverIO
from tests.unit import conftest

try:
    import resource
except ImportError:
    resource = None


def test_isatty():
    fh = Mock(name="fh")
    assert isatty(fh) is fh.isatty()
    fh.isatty.side_effect = AttributeError()
    assert not isatty(fh)


@tests.skip.if_win32
def test_fd_by_path():
    test_file = tempfile.NamedTemporaryFile()
    try:
        keep = fd_by_path([test_file.name])
        assert keep == [test_file.file.fileno()]
        with patch("os.open") as _open:
            _open.side_effect = OSError()
            assert not fd_by_path([test_file.name])
    finally:
        test_file.close()


class test_current_process:
    def test_reports_the_main_process(self):
        assert platforms.current_process().name == "MainProcess"
        assert platforms.current_process()._name == "MainProcess"

    def test_reports_the_main_process_from_a_worker_thread(self):
        names = []
        t = threading.Thread(target=lambda: names.append(platforms.current_process().name))
        t.start()
        t.join()
        assert names == ["MainProcess"]

    def test_index_is_zero(self):
        assert platforms.current_process().index == 0

    def test_pid_and_ident_are_the_running_process(self):
        assert platforms.current_process().pid == os.getpid()
        assert platforms.current_process().ident == os.getpid()

    def test_is_a_singleton(self):
        assert platforms.current_process() is platforms.current_process()


@pytest.mark.parametrize(
    "fd_dir",
    [{"return_value": ["0", "1", "2", "3", "4", "5"]}, {"side_effect": FileNotFoundError()}],
    ids=["listed", "missing"],
)
def test_close_open_fds(patching, fd_dir):
    _close = patching("os.close")
    patching("os.listdir", **fd_dir)
    fdmax = patching("celery.platforms.get_fdmax")
    fdmax.return_value = 6
    close_open_fds()
    assert _close.call_args_list == [call(3), call(4), call(5)]


def test_close_open_fds_ignores_already_closed_fds(patching):
    _close = patching("os.close")
    patching("os.listdir").return_value = ["0", "1", "2", "3", "4", "5"]
    _close.side_effect = OSError(errno.EBADF, "Bad file descriptor")
    close_open_fds()
    assert _close.call_count == 3


def test_close_open_fds_reraises_other_errors(patching):
    _close = patching("os.close")
    patching("os.listdir").return_value = ["0", "1", "2", "3", "4", "5"]
    _close.side_effect = OSError(errno.EIO, "Input/output error")
    with pytest.raises(OSError):
        close_open_fds()


def test_close_open_fds_keeps_a_list_of_fds_and_file_objects(patching):
    _close = patching("os.close")
    patching("os.listdir").return_value = [str(fd) for fd in range(9)]
    filelike = Mock(name="filelike")
    filelike.fileno.return_value = 7
    unopened = Mock(name="unopened")
    unopened.fileno.side_effect = ValueError("I/O operation on closed file")
    close_open_fds([5, filelike, unopened])
    assert [c.args[0] for c in _close.call_args_list] == [3, 4, 6, 8]


class test_ignore_errno:
    def test_raises_EBADF(self):
        with ignore_errno("EBADF"):
            exc = OSError()
            exc.errno = errno.EBADF
            raise exc

    def test_otherwise(self):
        with pytest.raises(OSError), ignore_errno("EBADF"):
            exc = OSError()
            exc.errno = errno.ENOENT
            raise exc


class test_set_process_title:
    def test_no_setps(self):
        prev, platforms._setproctitle = platforms._setproctitle, None
        try:
            set_process_title("foo")
        finally:
            platforms._setproctitle = prev

    @patch("celery.platforms.set_process_title")
    def test_mp_no_hostname(self, set_process_title):
        set_mp_process_title("foo", info="hello")
        set_process_title.assert_called_with("foo:MainProcess", info="hello")

    @patch("celery.platforms.set_process_title")
    def test_mp_hostname(self, set_process_title):
        set_mp_process_title("foo", hostname="a@q.com", info="hello")
        set_process_title.assert_called_with("foo: a@q.com:MainProcess", info="hello")


class test_Signals:
    @patch("signal.getsignal")
    def test_getitem(self, getsignal):
        signals["SIGINT"]
        getsignal.assert_called_with(signal.SIGINT)

    def test_supported(self):
        assert signals.supported("INT")
        assert not signals.supported("SIGIMAGINARY")

    def test_signum(self):
        assert signals.signum(13) == 13
        assert signals.signum("INT") == signal.SIGINT
        assert signals.signum("SIGINT") == signal.SIGINT
        with pytest.raises(TypeError):
            signals.signum("int")
            signals.signum(object())

    @patch("signal.signal")
    def test_ignore(self, set):
        signals.ignore("SIGINT")
        set.assert_called_with(signals.signum("INT"), signals.ignored)
        signals.ignore("SIGTERM")
        set.assert_called_with(signals.signum("TERM"), signals.ignored)

    @patch("signal.signal")
    def test_reset(self, set):
        signals.reset("SIGINT")
        set.assert_called_with(signals.signum("INT"), signals.default)

    @patch("signal.signal")
    def test_setitem(self, set):
        def handle(*args):
            return args

        signals["INT"] = handle
        set.assert_called_with(signal.SIGINT, handle)

    @patch("signal.signal")
    def test_setitem_raises(self, set):
        set.side_effect = ValueError()
        signals["INT"] = lambda *a: a


@tests.skip.if_win32
@pytest.mark.parametrize("name", platforms.STOP_SIGNALS)
class test_release_stop_signals:
    def run(self, name, pid, then):
        script = f"""
import os, signal
from celery import platforms
os.getpid = lambda: {pid}
platforms.signals["{name}"] = lambda signum, frame: print("lost with this program", flush=True)
platforms.release_stop_signals()
signal.raise_signal(signal.{name})
{then}
"""
        return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False)

    def test_one_that_comes_now_ends_the_process(self, name):
        done = self.run(name, pid=2, then="print('still here')")

        assert done.returncode == -getattr(signal, name), done.stderr
        assert not done.stdout

    def test_pid_1_keeps_it_for_the_next_program(self, name):
        next_program = f"""
import os, signal
from celery import platforms
os.getpid = lambda: 1
signal.signal(signal.{name}, lambda signum, frame: print("received"))
platforms.unblock_stop_signals()
"""

        done = self.run(name, pid=1, then=f"os.execv({sys.executable!r}, [{sys.executable!r}, '-c', {next_program!r}])")

        assert done.stdout.split() == ["received"], done.stderr


@tests.skip.if_win32
class test_get_fdmax:
    @patch("celery.platforms.resource")
    def test_when_infinity(self, mock_resource):
        with patch("os.sysconf") as sysconfig:
            sysconfig.side_effect = KeyError()
            mock_resource.getrlimit.return_value = [None, resource.RLIM_INFINITY]
            mock_resource.RLIMIT_NOFILE = resource.RLIMIT_NOFILE
            mock_resource.RLIM_INFINITY = resource.RLIM_INFINITY
            default = object()
            assert get_fdmax(default) is default

    @patch("celery.platforms.resource")
    def test_when_actual(self, mock_resource):
        with patch("os.sysconf") as sysconfig:
            sysconfig.side_effect = KeyError()
            mock_resource.getrlimit.return_value = [None, 13]
            mock_resource.RLIMIT_NOFILE = resource.RLIMIT_NOFILE
            mock_resource.RLIM_INFINITY = resource.RLIM_INFINITY
            assert get_fdmax(None) == 13


@tests.skip.if_win32
class test_maybe_drop_privileges:
    @patch("os.getegid")
    @patch("os.getgid")
    @patch("os.geteuid")
    @patch("os.getuid")
    @patch("celery.platforms.parse_uid")
    @patch("celery.platforms.parse_gid")
    @patch("pwd.getpwuid")
    @patch("os.setgid")
    @patch("os.setuid")
    @patch("os.initgroups")
    def test_with_uid(
        self, initgroups, setuid, setgid, getpwuid, parse_gid, parse_uid, getuid, geteuid, getgid, getegid
    ):
        geteuid.return_value = 10
        getuid.return_value = 10

        class pw_struct:
            pw_gid = 50001
            pw_name = "user"

        def raise_on_second_call(*args, **kwargs):
            setuid.side_effect = OSError()
            setuid.side_effect.errno = errno.EPERM

        setuid.side_effect = raise_on_second_call
        getpwuid.return_value = pw_struct()
        parse_uid.return_value = 5001
        parse_gid.return_value = 5001
        maybe_drop_privileges(uid="user")
        parse_uid.assert_called_with("user")
        getpwuid.assert_called_with(5001)
        setgid.assert_called()
        initgroups.assert_called()
        setuid.assert_called()

    @pytest.mark.parametrize("gid", [None, os.getgid()])
    def test_leaves_a_process_that_dropped_them_before_alone(self, gid):
        with (
            patch("os.getuid", return_value=5001),
            patch("os.geteuid", return_value=5001),
            patch("os.setuid") as setuid,
            patch("os.initgroups", side_effect=PermissionError(errno.EPERM, "Operation not permitted")),
        ):
            maybe_drop_privileges(uid=5001, gid=gid)

        setuid.assert_not_called()

    @patch("os.setgid")
    @patch("os.setuid")
    @patch("celery.platforms.parse_gid")
    def test_only_gid(self, parse_gid, setuid, setgid):
        parse_gid.return_value = 50001
        maybe_drop_privileges(gid="group")
        parse_gid.assert_called_with("group")
        setgid.assert_called_with(50001)
        setuid.assert_not_called()


@tests.skip.if_win32
class test_parse_uid_gid:
    def test_parse_uid_when_int(self):
        assert parse_uid(5001) == 5001

    @patch("pwd.getpwnam")
    def test_parse_uid_when_existing_name(self, getpwnam):
        class pwent:
            pw_uid = 5001

        getpwnam.return_value = pwent()
        assert parse_uid("user") == 5001

    @patch("pwd.getpwnam")
    def test_parse_uid_when_nonexisting_name(self, getpwnam):
        getpwnam.side_effect = KeyError("user")
        with pytest.raises(KeyError):
            parse_uid("user")

    def test_parse_gid_when_int(self):
        assert parse_gid(50001) == 50001

    @patch("grp.getgrnam")
    def test_parse_gid_when_existing_name(self, getgrnam):
        class grent:
            gr_gid = 50001

        getgrnam.return_value = grent()
        assert parse_gid("group") == 50001

    @patch("grp.getgrnam")
    def test_parse_gid_when_nonexisting_name(self, getgrnam):
        getgrnam.side_effect = KeyError("group")
        with pytest.raises(KeyError):
            parse_gid("group")


@tests.skip.if_win32
class test_detached:
    def test_without_resource(self):
        prev, platforms.resource = platforms.resource, None
        try:
            with pytest.raises(RuntimeError):
                detached()
        finally:
            platforms.resource = prev

    @patch("celery.platforms._create_pidlock")
    @patch("celery.platforms.signals")
    @patch("celery.platforms.maybe_drop_privileges")
    @patch("os.geteuid")
    @patch("builtins.open")
    def test_default(self, open, geteuid, maybe_drop, signals, pidlock):
        geteuid.return_value = 0
        context = detached(uid="user", gid="group")
        assert isinstance(context, DaemonContext)
        signals.reset.assert_called_with("SIGCLD")
        maybe_drop.assert_called_with(uid="user", gid="group")
        open.return_value = Mock()

        geteuid.return_value = 5001
        context = detached(uid="user", gid="group", logfile="/foo/bar")
        assert isinstance(context, DaemonContext)
        assert context.after_chdir
        context.after_chdir()
        open.assert_called_with("/foo/bar", "a")
        open.return_value.close.assert_called_with()

        context = detached(pidfile="/foo/bar/pid")
        assert isinstance(context, DaemonContext)
        assert context.after_chdir
        context.after_chdir()
        pidlock.assert_called_with("/foo/bar/pid")


@tests.skip.if_win32
class test_DaemonContext:
    @patch("os.fork")
    @patch("os.setsid")
    @patch("os._exit")
    @patch("os.chdir")
    @patch("os.umask")
    @patch("os.close")
    @patch("os.open")
    @patch("os.dup2")
    @patch("celery.platforms.close_open_fds")
    def test_open(self, _close_fds, dup2, open, close, umask, chdir, _exit, setsid, fork):
        x = DaemonContext(workdir="/opt/workdir", umask=0o22)
        x.stdfds = [0, 1, 2]

        fork.return_value = 0
        with x:
            assert x._is_open
            with x:
                pass
        assert fork.call_count == 2
        setsid.assert_called_with()
        _exit.assert_not_called()

        chdir.assert_called_with(x.workdir)
        umask.assert_called_with(0o22)
        dup2.assert_called()

        fork.reset_mock()
        fork.return_value = 1
        x = DaemonContext(workdir="/opt/workdir")
        x.stdfds = [0, 1, 2]
        with x:
            pass
        assert fork.call_count == 1
        _exit.assert_called_with(0)

        x = DaemonContext(workdir="/opt/workdir", fake=True)
        x.stdfds = [0, 1, 2]
        x._detach = Mock()
        with x:
            pass
        x._detach.assert_not_called()

        x.after_chdir = Mock()
        with x:
            pass
        x.after_chdir.assert_called_with()

        x = DaemonContext(workdir="/opt/workdir", umask="0755")
        assert x.umask == 493
        x = DaemonContext(workdir="/opt/workdir", umask="493")
        assert x.umask == 493

    @patch("os.fork")
    @patch("os.setsid")
    @patch("os._exit")
    @patch("os.chdir")
    @patch("os.dup2")
    @patch("os.close")
    @patch("os.open")
    @patch("celery.platforms.fd_by_path", return_value=[])
    @patch("celery.platforms.close_open_fds")
    def test_open_closes_the_devnull_it_duplicates(
        self, _close_fds, _fd_by_path, open, close, dup2, chdir, _exit, setsid, fork
    ):
        fork.return_value = 0
        open.return_value = 37
        x = DaemonContext(workdir="/opt/workdir")
        x.stdfds = [0, 1, 2]
        x.open()
        assert dup2.call_args_list == [call(37, 0), call(37, 1), call(37, 2)]
        close.assert_called_once_with(37)

    def test_open_closes_fds_and_redirects_stdio(self, tmp_path):
        script = tmp_path / "daemonize.py"
        script.write_text(
            textwrap.dedent(
                """
                import os
                import resource
                import sys

                from celery.platforms import DaemonContext

                marker, workdir = sys.argv[1], sys.argv[2]
                _soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
                resource.setrlimit(resource.RLIMIT_NOFILE, (64, hard))
                keeper = open(os.path.join(workdir, "keeper"), "w")
                keeper_fd = keeper.fileno()

                context = DaemonContext(workdir=workdir)
                context._detach = lambda: context
                context.open()

                try:
                    os.fstat(keeper_fd)
                except OSError:
                    keeper_closed = True
                else:
                    keeper_closed = False
                on_devnull = os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev
                with open(marker, "w") as fh:
                    fh.write(f"{keeper_closed} {on_devnull}")
                """
            )
        )
        marker = tmp_path / "marker"
        result = subprocess.run(
            [sys.executable, str(script), str(marker), str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert marker.read_text() == "True True"

    def test_open_does_not_walk_a_container_sized_fdmax(self, tmp_path):
        script = tmp_path / "daemonize.py"
        script.write_text(
            textwrap.dedent(
                """
                import os
                import sys

                from celery import platforms

                def is_open(fd):
                    try:
                        os.fstat(fd)
                    except OSError:
                        return False
                    return True

                platforms.get_fdmax = lambda default=None: 1073741816
                marker, workdir = sys.argv[1], sys.argv[2]
                urandom_fd = os.open("/dev/urandom", os.O_RDONLY)
                keeper = open(os.path.join(workdir, "keeper"), "w")
                keeper_fd = keeper.fileno()

                context = platforms.DaemonContext(workdir=workdir)
                context._detach = lambda: context
                context.open()

                still_open = f"{is_open(urandom_fd)} {is_open(keeper_fd)}"
                with open(marker, "w") as fh:
                    fh.write(still_open)
                """
            )
        )
        marker = tmp_path / "marker"
        result = subprocess.run(
            [sys.executable, str(script), str(marker), str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env={**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(platforms.__file__))},
        )
        assert result.returncode == 0, result.stderr
        assert marker.read_text() == "True False"


@tests.skip.if_win32
class test_Pidfile:
    @patch("celery.platforms.Pidfile")
    def test_create_pidlock(self, Pidfile):
        p = Pidfile.return_value = Mock()
        p.is_locked.return_value = True
        p.remove_if_stale.return_value = False
        with conftest.stdouts() as (_, err):
            with pytest.raises(SystemExit):
                create_pidlock("/var/pid")
            assert "already exists" in err.getvalue()

        p.remove_if_stale.return_value = True
        ret = create_pidlock("/var/pid")
        assert ret is p

    def test_context(self):
        p = Pidfile("/var/pid")
        p.write_pid = Mock()
        p.remove = Mock()

        with p as _p:
            assert _p is p
        p.write_pid.assert_called_with()
        p.remove.assert_called_with()

    def test_acquire_raises_LockFailed(self):
        p = Pidfile("/var/pid")
        p.write_pid = Mock()
        p.write_pid.side_effect = OSError()

        with pytest.raises(LockFailed), p:
            pass

    @patch("os.path.exists")
    def test_is_locked(self, exists):
        p = Pidfile("/var/pid")
        exists.return_value = True
        assert p.is_locked()
        exists.return_value = False
        assert not p.is_locked()

    def test_read_pid(self):
        with conftest.open() as s:
            s.write("1816\n")
            s.seek(0)
            p = Pidfile("/var/pid")
            assert p.read_pid() == 1816

    def test_read_pid_partially_written(self):
        with conftest.open() as s:
            s.write("1816")
            s.seek(0)
            p = Pidfile("/var/pid")
            with pytest.raises(ValueError):
                p.read_pid()

    def test_read_pid_raises_ENOENT(self):
        exc = OSError()
        exc.errno = errno.ENOENT
        with conftest.open(side_effect=exc):
            p = Pidfile("/var/pid")
            assert p.read_pid() is None

    def test_read_pid_raises_IOError(self):
        exc = OSError()
        exc.errno = errno.EAGAIN
        with conftest.open(side_effect=exc):
            p = Pidfile("/var/pid")
            with pytest.raises(IOError):
                p.read_pid()

    def test_read_pid_bogus_pidfile(self):
        with conftest.open() as s:
            s.write("eighteensixteen\n")
            s.seek(0)
            p = Pidfile("/var/pid")
            with pytest.raises(ValueError):
                p.read_pid()

    @patch("os.unlink")
    def test_remove(self, unlink):
        unlink.return_value = True
        p = Pidfile("/var/pid")
        p.remove()
        unlink.assert_called_with(p.path)

    @patch("os.unlink")
    def test_remove_ENOENT(self, unlink):
        exc = OSError()
        exc.errno = errno.ENOENT
        unlink.side_effect = exc
        p = Pidfile("/var/pid")
        p.remove()
        unlink.assert_called_with(p.path)

    @patch("os.unlink")
    def test_remove_EACCES(self, unlink):
        exc = OSError()
        exc.errno = errno.EACCES
        unlink.side_effect = exc
        p = Pidfile("/var/pid")
        p.remove()
        unlink.assert_called_with(p.path)

    @patch("os.unlink")
    def test_remove_OSError(self, unlink):
        exc = OSError()
        exc.errno = errno.EAGAIN
        unlink.side_effect = exc
        p = Pidfile("/var/pid")
        with pytest.raises(OSError):
            p.remove()
        unlink.assert_called_with(p.path)

    @patch("os.kill")
    def test_remove_if_stale_process_alive(self, kill):
        p = Pidfile("/var/pid")
        p.read_pid = Mock()
        p.read_pid.return_value = 1816
        kill.return_value = 0
        assert not p.remove_if_stale()
        kill.assert_called_with(1816, 0)
        p.read_pid.assert_called_with()

        kill.side_effect = OSError()
        kill.side_effect.errno = errno.ENOENT
        assert not p.remove_if_stale()

    @patch("os.kill")
    def test_remove_if_stale_process_dead(self, kill):
        with conftest.stdouts():
            p = Pidfile("/var/pid")
            p.read_pid = Mock()
            p.read_pid.return_value = 1816
            p.remove = Mock()
            exc = OSError()
            exc.errno = errno.ESRCH
            kill.side_effect = exc
            assert p.remove_if_stale()
            kill.assert_called_with(1816, 0)
            p.remove.assert_called_with()

    def test_remove_if_stale_broken_pid(self):
        with conftest.stdouts():
            p = Pidfile("/var/pid")
            p.read_pid = Mock()
            p.read_pid.side_effect = ValueError()
            p.remove = Mock()

            assert p.remove_if_stale()
            p.remove.assert_called_with()

    @patch("os.kill")
    def test_remove_if_stale_unprivileged_user(self, kill):
        with conftest.stdouts():
            p = Pidfile("/var/pid")
            p.read_pid = Mock()
            p.read_pid.return_value = 1817
            p.remove = Mock()
            exc = OSError()
            exc.errno = errno.EPERM
            kill.side_effect = exc
            assert p.remove_if_stale()
            kill.assert_called_with(1817, 0)
            p.remove.assert_called_with()

    def test_remove_if_stale_no_pidfile(self):
        p = Pidfile("/var/pid")
        p.read_pid = Mock()
        p.read_pid.return_value = None
        p.remove = Mock()

        assert p.remove_if_stale()
        p.remove.assert_called_with()

    def test_remove_if_stale_same_pid(self):
        p = Pidfile("/var/pid")
        p.read_pid = Mock()
        p.read_pid.return_value = os.getpid()
        p.remove = Mock()

        assert p.remove_if_stale()
        p.remove.assert_called_with()

    @patch("os.fsync")
    @patch("os.getpid")
    @patch("os.open")
    @patch("os.fdopen")
    @patch("builtins.open")
    def test_write_pid(self, open_, fdopen, osopen, getpid, fsync):
        getpid.return_value = 1816
        osopen.return_value = 13
        w = fdopen.return_value = WhateverIO()
        w.close = Mock()
        r = open_.return_value = WhateverIO()
        r.write("1816\n")
        r.seek(0)

        p = Pidfile("/var/pid")
        p.write_pid()
        w.seek(0)
        assert w.readline() == "1816\n"
        w.close.assert_called()
        getpid.assert_called_with()
        osopen.assert_called_with(
            p.path,
            platforms.PIDFILE_FLAGS,
            platforms.PIDFILE_MODE,
        )
        fdopen.assert_called_with(13, "w", encoding="utf-8")
        fsync.assert_called_with(13)
        open_.assert_called_with(p.path, encoding="utf-8")

    @patch("os.fsync")
    @patch("os.getpid")
    @patch("os.open")
    @patch("os.fdopen")
    @patch("builtins.open")
    def test_write_reread_fails(self, open_, fdopen, osopen, getpid, fsync):
        getpid.return_value = 1816
        osopen.return_value = 13
        w = fdopen.return_value = WhateverIO()
        w.close = Mock()
        r = open_.return_value = WhateverIO()
        r.write("11816\n")
        r.seek(0)

        p = Pidfile("/var/pid")
        with pytest.raises(LockFailed):
            p.write_pid()


@pytest.mark.parametrize(
    "accept_content",
    [{"pickle"}, {"application/group-python-serialize"}, {"pickle", "application/group-python-serialize"}],
)
def test_check_privileges(accept_content, recwarn):
    check_privileges(accept_content)

    assert len(recwarn) == 0


@tests.skip.if_win32
@pytest.mark.parametrize(
    "accept_content",
    [{"pickle"}, {"application/group-python-serialize"}, {"pickle", "application/group-python-serialize"}],
)
@patch("celery.platforms.os")
def test_check_privileges_without_c_force_root(os_module, accept_content):
    os_module.environ = {}
    os_module.getuid.return_value = 0
    os_module.getgid.return_value = 0
    os_module.geteuid.return_value = 0
    os_module.getegid.return_value = 0

    expected_message = re.escape(ROOT_DISALLOWED.format(uid=0, euid=0, gid=0, egid=0))
    with pytest.raises(SecurityError, match=expected_message):
        check_privileges(accept_content)


@tests.skip.if_win32
@pytest.mark.parametrize(
    "accept_content",
    [{"pickle"}, {"application/group-python-serialize"}, {"pickle", "application/group-python-serialize"}],
)
@patch("celery.platforms.os")
def test_check_privileges_with_c_force_root(os_module, accept_content):
    os_module.environ = {"C_FORCE_ROOT": "true"}
    os_module.getuid.return_value = 0
    os_module.getgid.return_value = 0
    os_module.geteuid.return_value = 0
    os_module.getegid.return_value = 0

    with pytest.warns(SecurityWarning):
        check_privileges(accept_content)


@tests.skip.if_win32
@pytest.mark.parametrize(
    ("accept_content", "group_name"),
    [
        ({"pickle"}, "sudo"),
        ({"application/group-python-serialize"}, "sudo"),
        ({"pickle", "application/group-python-serialize"}, "sudo"),
        ({"pickle"}, "wheel"),
        ({"application/group-python-serialize"}, "wheel"),
        ({"pickle", "application/group-python-serialize"}, "wheel"),
    ],
)
@patch("celery.platforms.os")
@patch("celery.platforms.grp")
def test_check_privileges_with_c_force_root_and_with_suspicious_group(
    grp_module, os_module, accept_content, group_name
):
    os_module.environ = {"C_FORCE_ROOT": "true"}
    os_module.getuid.return_value = 60
    os_module.getgid.return_value = 60
    os_module.geteuid.return_value = 60
    os_module.getegid.return_value = 60

    grp_module.getgrgid.return_value = [group_name]
    grp_module.getgrgid.return_value = [group_name]

    expected_message = re.escape(ROOT_DISCOURAGED.format(uid=60, euid=60, gid=60, egid=60))
    with pytest.warns(SecurityWarning, match=expected_message):
        check_privileges(accept_content)


@tests.skip.if_win32
@pytest.mark.parametrize(
    ("accept_content", "group_name"),
    [
        ({"pickle"}, "sudo"),
        ({"application/group-python-serialize"}, "sudo"),
        ({"pickle", "application/group-python-serialize"}, "sudo"),
        ({"pickle"}, "wheel"),
        ({"application/group-python-serialize"}, "wheel"),
        ({"pickle", "application/group-python-serialize"}, "wheel"),
    ],
)
@patch("celery.platforms.os")
@patch("celery.platforms.grp")
def test_check_privileges_without_c_force_root_and_with_suspicious_group(
    grp_module, os_module, accept_content, group_name
):
    os_module.environ = {}
    os_module.getuid.return_value = 60
    os_module.getgid.return_value = 60
    os_module.geteuid.return_value = 60
    os_module.getegid.return_value = 60

    grp_module.getgrgid.return_value = [group_name]
    grp_module.getgrgid.return_value = [group_name]

    expected_message = re.escape(ROOT_DISALLOWED.format(uid=60, euid=60, gid=60, egid=60))
    with pytest.raises(SecurityError, match=expected_message):
        check_privileges(accept_content)


@tests.skip.if_win32
@pytest.mark.parametrize(
    "accept_content",
    [{"pickle"}, {"application/group-python-serialize"}, {"pickle", "application/group-python-serialize"}],
)
@patch("celery.platforms.os")
@patch("celery.platforms.grp")
def test_check_privileges_with_c_force_root_and_no_group_entry(grp_module, os_module, accept_content, recwarn):
    os_module.environ = {"C_FORCE_ROOT": "true"}
    os_module.getuid.return_value = 60
    os_module.getgid.return_value = 60
    os_module.geteuid.return_value = 60
    os_module.getegid.return_value = 60

    grp_module.getgrgid.side_effect = KeyError

    expected_message = ROOT_DISCOURAGED.format(uid=60, euid=60, gid=60, egid=60)

    check_privileges(accept_content)
    assert len(recwarn) == 2

    assert recwarn[0].message.args[0] == ASSUMING_ROOT
    assert recwarn[1].message.args[0] == expected_message


@tests.skip.if_win32
@pytest.mark.parametrize(
    "accept_content",
    [{"pickle"}, {"application/group-python-serialize"}, {"pickle", "application/group-python-serialize"}],
)
@patch("celery.platforms.os")
@patch("celery.platforms.grp")
def test_check_privileges_without_c_force_root_and_no_group_entry(grp_module, os_module, accept_content, recwarn):
    os_module.environ = {}
    os_module.getuid.return_value = 60
    os_module.getgid.return_value = 60
    os_module.geteuid.return_value = 60
    os_module.getegid.return_value = 60

    grp_module.getgrgid.side_effect = KeyError

    expected_message = re.escape(ROOT_DISALLOWED.format(uid=60, euid=60, gid=60, egid=60))
    with pytest.raises(SecurityError, match=expected_message):
        check_privileges(accept_content)

    assert recwarn[0].message.args[0] == ASSUMING_ROOT


def test_skip_checking_privileges_when_grp_is_unavailable(recwarn):
    with patch("celery.platforms.grp", new=None):
        check_privileges({"pickle"})

    assert len(recwarn) == 0


def test_skip_checking_privileges_when_pwd_is_unavailable(recwarn):
    with patch("celery.platforms.pwd", new=None):
        check_privileges({"pickle"})

    assert len(recwarn) == 0
