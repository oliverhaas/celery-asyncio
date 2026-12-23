import asyncio
import os
import sys
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from celery import platforms
from celery.app.log import Logging
from celery.apps.worker import Worker, on_hard_shutdown
from celery.bin.celery import celery
from celery.bin.worker import DETACHED, detach, exit_past_stuck_threads, strip_detach_options

from .proj.app import app as proj_app


@pytest.fixture(scope="session")
def use_celery_app_trap():
    return False


@pytest.fixture
def restore_app_conf():
    """Undo what a CLI invocation writes into the shared app configuration."""
    changes = dict(proj_app.conf.changes)
    yield proj_app
    proj_app.conf.changes.clear()
    proj_app.conf.changes.update(changes)


def run_worker(cli_runner, argv):
    """Invoke `celery worker` with `argv` and return the worker it built."""
    started = []

    async def record(self):
        started.append(self)

    with patch.object(Worker, "start", record):
        res = cli_runner.invoke(
            celery,
            ["-A", "tests.unit.bin.proj.app", "worker", "--pool", "asyncio", *argv],
            catch_exceptions=False,
        )

    assert started, (res, res.output)
    return started[0]


@pytest.mark.usefixtures("logging_already_set_up")
def test_cli(cli_runner: CliRunner):
    res = cli_runner.invoke(
        celery, ["-A", "tests.unit.bin.proj.app", "worker", "--pool", "asyncio"], catch_exceptions=False
    )
    assert res.exit_code == 1, (res, res.stdout)


@pytest.mark.usefixtures("logging_already_set_up")
def test_cli_skip_checks(cli_runner: CliRunner):
    with patch.dict(os.environ, clear=True):
        res = cli_runner.invoke(
            celery,
            ["-A", "tests.unit.bin.proj.app", "--skip-checks", "worker", "--pool", "asyncio"],
            catch_exceptions=False,
        )
        assert res.exit_code == 1, (res, res.stdout)
        assert os.environ["CELERY_SKIP_CHECKS"] == "true", "should set CELERY_SKIP_CHECKS"


def test_setup_logging_subsystem_is_not_left_disabled(cli_runner: CliRunner):
    assert Logging._setup is False


@pytest.mark.usefixtures("logging_already_set_up")
@pytest.mark.parametrize(
    ("flag", "argument", "setting", "expected"),
    [
        ("--time-limit", "30", "task_time_limit", 30.0),
        ("--soft-time-limit", "20", "task_soft_time_limit", 20.0),
        ("--max-tasks-per-child", "7", "worker_max_tasks_per_child", 7),
        ("--max-memory-per-child", "1024", "worker_max_memory_per_child", 1024),
    ],
)
def test_limit_flags_reach_the_setting_the_worker_reads(
    flag, argument, setting, expected, cli_runner: CliRunner, restore_app_conf
):
    worker = run_worker(cli_runner, [flag, argument])

    assert worker.app.conf[setting] == expected


@pytest.mark.usefixtures("logging_already_set_up")
def test_time_limit_flags_reach_the_task(cli_runner: CliRunner, restore_app_conf):
    worker = run_worker(cli_runner, ["--time-limit", "30", "--soft-time-limit", "20"])

    @worker.app.task(name="tests.unit.bin.test_worker.limited")
    def limited():
        pass

    assert limited.time_limit == 30.0
    assert limited.soft_time_limit == 20.0


@pytest.mark.usefixtures("logging_already_set_up")
@pytest.mark.parametrize(
    ("flag", "attribute"),
    [
        ("--loop-workers", "loop_workers"),
        ("--loop-concurrency", "loop_concurrency"),
        ("--sync-workers", "sync_workers"),
    ],
)
def test_pool_sizing_flags_reach_the_worker(flag, attribute, cli_runner: CliRunner, restore_app_conf):
    worker = run_worker(cli_runner, [flag, "3"])

    assert getattr(worker, attribute) == 3


@pytest.mark.parametrize("in_the_settings", [False, True])
def test_a_loop_worker_without_a_slot_is_refused(in_the_settings, cli_runner: CliRunner, restore_app_conf):
    if in_the_settings:
        restore_app_conf.conf.worker_loop_concurrency = 0
    argument = [] if in_the_settings else ["--loop-concurrency", "0"]

    res = cli_runner.invoke(celery, ["-A", "tests.unit.bin.proj.app", "worker", *argument])

    assert res.exit_code == 2, (res, res.output)
    assert "worker_loop_concurrency must be at least 1" in res.output


@pytest.mark.usefixtures("logging_already_set_up")
def test_the_banner_shows_the_async_and_sync_slots(cli_runner: CliRunner, restore_app_conf):
    worker = run_worker(cli_runner, ["-c", "1", "--loop-workers", "2", "--sync-workers", "3"])

    assert "concurrency: 23 (20 async + 3 sync) (aio)" in worker.startup_info()


@pytest.mark.usefixtures("logging_already_set_up")
@pytest.mark.parametrize(("argument", "expected"), [("3", 3), ("auto", 11), (" AUTO", 11)])
def test_the_concurrency_flag_takes_a_number_or_auto(argument, expected, cli_runner: CliRunner, restore_app_conf):
    assert run_worker(cli_runner, ["-c", argument]).concurrency == expected


@pytest.mark.usefixtures("logging_already_set_up")
@pytest.mark.parametrize(
    ("setting", "attribute"),
    [
        ("worker_concurrency", "concurrency"),
        ("worker_prefetch_multiplier", "prefetch_multiplier"),
        ("worker_loop_concurrency", "loop_concurrency"),
        ("worker_sync_workers", "sync_workers"),
    ],
)
def test_a_setting_after_the_options_reaches_the_worker(setting, attribute, cli_runner: CliRunner, restore_app_conf):
    assert getattr(run_worker(cli_runner, ["--", f"{setting}=7"]), attribute) == 7


@pytest.mark.usefixtures("logging_already_set_up")
def test_an_empty_option_leaves_the_setting_after_the_options(cli_runner: CliRunner, restore_app_conf):
    worker = run_worker(cli_runner, ["--schedule", "", "--", "beat_schedule_filename=beat.db"])

    assert worker.schedule_filename == "beat.db"


@pytest.mark.parametrize("option", ["--concurrency", "--loop-workers", "--loop-concurrency", "--sync-workers"])
def test_a_negative_size_is_a_usage_error(option, cli_runner: CliRunner):
    res = cli_runner.invoke(celery, ["-A", "tests.unit.bin.proj.app", "worker", option, "-1"])

    assert res.exit_code == 2, (res, res.output)


@pytest.mark.usefixtures("logging_already_set_up")
def test_the_worker_exits_past_stuck_threads(cli_runner: CliRunner, restore_app_conf):
    with patch("celery.bin.worker.exit_past_stuck_threads") as exit_past:
        worker = run_worker(cli_runner, [])

    exit_past.assert_called_once_with(worker.pool, worker.exitcode)


@pytest.mark.usefixtures("logging_already_set_up")
def test_a_forced_shutdown_exits_without_waiting_for_the_tasks(cli_runner: CliRunner, restore_app_conf):
    async def interrupted(worker):
        asyncio.get_running_loop().call_soon(on_hard_shutdown, worker)
        await asyncio.sleep(30)

    with (
        patch.object(Worker, "start", interrupted),
        patch("atexit._run_exitfuncs"),
        patch("os._exit", side_effect=SystemExit) as exit_,
    ):
        cli_runner.invoke(celery, ["-A", "tests.unit.bin.proj.app", "worker"])

    exit_.assert_called_once_with(1)


@pytest.mark.parametrize(("exitcode", "status"), [(3, 3), (None, 0), ("broken", 1)])
def test_exits_past_threads_a_hard_time_limit_left_running(exitcode, status):
    with (
        patch("atexit._run_exitfuncs") as run_exitfuncs,
        patch("os._exit", side_effect=SystemExit) as exit_,
        pytest.raises(SystemExit),
    ):
        exit_past_stuck_threads(Mock(stuck_threads=1), exitcode)

    run_exitfuncs.assert_called_once_with()
    exit_.assert_called_once_with(status)


@pytest.mark.parametrize("removed", ["-O", "--optimization", "--disable-prefetch"])
def test_removed_options_are_rejected(removed, cli_runner: CliRunner):
    res = cli_runner.invoke(celery, ["-A", "tests.unit.bin.proj.app", "worker", removed, "fair"])

    assert res.exit_code == 2, (res, res.output)
    assert "No such option" in res.output


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["worker", "--detach"], ["worker"]),
        (["worker", "-D"], ["worker"]),
        (["worker", "--detach", "--uid", "1000", "--gid", "2000"], ["worker"]),
        (["worker", "-D", "--uid=1000", "--gid=2000"], ["worker"]),
        (["worker", "-D", "--uid", "nobody", "-l", "INFO"], ["worker", "-l", "INFO"]),
        (["worker", "-l", "INFO", "-Q", "gid"], ["worker", "-l", "INFO", "-Q", "gid"]),
    ],
)
def test_strip_detach_options(argv, expected):
    assert strip_detach_options(argv) == expected


def test_detach_reexecutes_without_the_uid_and_gid_values(cli_runner: CliRunner):
    command = [
        "celery",
        "-A",
        "tests.unit.bin.proj.app",
        "worker",
        "--detach",
        "--uid",
        "1000",
        "--gid",
        "2000",
        "--hostname",
        "w1@example.com",
        "--pidfile",
        "%n.pid",
    ]
    with patch("celery.bin.worker.detach", return_value=0) as detach, patch.object(sys, "argv", command):
        res = cli_runner.invoke(celery, command[1:], catch_exceptions=False)

    assert res.exit_code == 0, (res, res.output)
    assert detach.call_args.args[1][:5] == ["-m", "celery", "-A", "tests.unit.bin.proj.app", "worker"]
    assert detach.call_args.kwargs["pidfile"] == "w1.pid"
    assert detach.call_args.kwargs["uid"] == "1000"
    assert detach.call_args.kwargs["gid"] == "2000"


@pytest.mark.usefixtures("logging_already_set_up")
@pytest.mark.parametrize("argv", [["-DE"], ["-D"]])
def test_a_detached_worker_does_not_detach_again(argv, monkeypatch, cli_runner: CliRunner, restore_app_conf):
    monkeypatch.setenv(DETACHED, str(os.getpid()))

    with patch("celery.bin.worker.detach") as detach_again:
        run_worker(cli_runner, argv)

    detach_again.assert_not_called()


def test_detach_starts_the_worker_where_a_relative_path_of_its_command_line_counts_from(tmp_path, monkeypatch):
    started = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(platforms.DaemonContext, "_detach", lambda self: self)
    monkeypatch.setattr(platforms, "close_open_fds", lambda keep: None)
    monkeypatch.setattr(os, "dup2", lambda *fds: None)
    monkeypatch.setenv(DETACHED, "")
    monkeypatch.setattr(os, "execv", lambda path, argv: started.append((os.getcwd(), os.environ[DETACHED])))

    detach(sys.executable, ["-m", "celery"], hostname="worker@example.com")

    assert started == [(platforms.START_DIR, str(os.getpid()))]
