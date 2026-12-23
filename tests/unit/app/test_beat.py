import asyncio
import concurrent.futures
import dbm
import errno
import heapq
import operator
import pickle
import sys
import threading
import time
import warnings
from datetime import UTC, datetime, timedelta
from pickle import dumps, loads
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch
from zoneinfo import ZoneInfo

import pytest
from redis.exceptions import ResponseError

from celery import __version__, beat, uuid
from celery.apps.beat import Beat
from celery.beat import BeatLazyFunc, event_t
from celery.schedules import crontab, schedule, solar
from celery.signals import beat_embedded_init
from celery.utils.nodenames import gethostname
from celery.utils.objects import Bunch


class MockShelve(dict):
    closed = False
    synced = False

    def close(self):
        self.closed = True

    def sync(self):
        self.synced = True


class MockService:
    started = False
    stopped = False

    def __init__(self, *args, **kwargs):
        pass

    def start(self, **kwargs):
        self.started = True

    def stop(self, **kwargs):
        self.stopped = True


class test_BeatLazyFunc:
    def test_beat_lazy_func(self):
        def add(a, b):
            return a + b

        result = BeatLazyFunc(add, 1, 2)
        assert add(1, 2) == result()
        assert add(1, 2) == result.delay()


class test_ScheduleEntry:
    Entry = beat.ScheduleEntry

    def create_entry(self, **kwargs):
        entry = {
            "name": "celery.unittest.add",
            "schedule": timedelta(seconds=10),
            "args": (2, 2),
            "options": {"routing_key": "cpu"},
            "app": self.app,
        }
        return self.Entry(**dict(entry, **kwargs))

    def test_next(self):
        entry = self.create_entry(schedule=10)
        assert entry.last_run_at
        assert isinstance(entry.last_run_at, datetime)
        assert entry.total_run_count == 0

        next_run_at = entry.last_run_at + timedelta(seconds=10)
        next_entry = entry._next_instance(next_run_at)
        assert next_entry.last_run_at >= next_run_at
        assert next_entry.total_run_count == 1

    def test_has_the_names_that_redbeat_uses(self):
        entry = self.create_entry()
        assert entry._default_now() >= entry.last_run_at
        assert entry.next().total_run_count == 1

    def test_is_due(self):
        entry = self.create_entry(schedule=timedelta(seconds=10))
        assert entry.app is self.app
        assert entry.schedule.app is self.app
        due1, next_time_to_run1 = entry.is_due()
        assert not due1
        assert next_time_to_run1 > 9

        next_run_at = entry.last_run_at - timedelta(seconds=10)
        next_entry = entry._next_instance(next_run_at)
        due2, next_time_to_run2 = next_entry.is_due()
        assert due2
        assert next_time_to_run2 > 9

    def test_repr(self):
        entry = self.create_entry()
        r = repr(entry)
        assert r.startswith("<ScheduleEntry: celery.unittest.add ")
        assert r.endswith(">")
        assert "(2, 2)" in r

    def test_reduce(self):
        entry = self.create_entry(schedule=timedelta(seconds=10))
        fun, args = entry.__reduce__()
        res = fun(*args)
        assert res.schedule == entry.schedule

    def test_lt_orders_entries_consistently(self):
        e1 = self.create_entry(schedule=timedelta(seconds=10))
        e2 = self.create_entry(schedule=timedelta(seconds=2))
        assert operator.lt(e1, e2) == (id(e1) < id(e2))
        assert operator.lt(e1, e2) != operator.lt(e2, e1)
        assert not operator.lt(e1, e1)

    def test_lt_breaks_ties_in_the_scheduler_heap(self):
        e1 = self.create_entry(schedule=timedelta(seconds=10))
        e2 = self.create_entry(schedule=timedelta(seconds=2))
        heap = []
        heapq.heappush(heap, (0, 5, e1))
        heapq.heappush(heap, (0, 5, e2))
        assert sorted(id(entry) for _, _, entry in heap) == sorted([id(e1), id(e2)])

    def test_lt_is_not_defined_for_other_types(self):
        e1 = self.create_entry(schedule=timedelta(seconds=10))
        assert e1.__lt__(object()) is NotImplemented
        with pytest.raises(TypeError):
            operator.lt(e1, object())

    def test_update(self):
        entry = self.create_entry()
        assert entry.schedule == timedelta(seconds=10)
        assert entry.args == (2, 2)
        assert entry.kwargs == {}
        assert entry.options == {"routing_key": "cpu"}

        entry2 = self.create_entry(
            schedule=timedelta(minutes=20),
            args=(16, 16),
            kwargs={"callback": "foo.bar.baz"},
            options={"routing_key": "urgent"},
        )
        entry.update(entry2)
        assert entry.schedule == schedule(timedelta(minutes=20))
        assert entry.args == (16, 16)
        assert entry.kwargs == {"callback": "foo.bar.baz"}
        assert entry.options == {"routing_key": "urgent"}


class mScheduler(beat.Scheduler):
    def __init__(self, *args, **kwargs):
        self.sent = []
        super().__init__(*args, **kwargs)

    def send_task(self, name=None, args=None, kwargs=None, **options):
        self.sent.append({"name": name, "args": args, "kwargs": kwargs, "options": options})
        return self.app.AsyncResult(uuid())


class mSchedulerSchedulingError(mScheduler):
    def send_task(self, *args, **kwargs):
        raise beat.SchedulingError("Could not apply task")


class BrokenBrokerScheduler(mScheduler):
    failure = None

    def send_task(self, name=None, *args, **kwargs):
        if self.failure is not None:
            raise self.failure
        return super().send_task(name, *args, **kwargs)

    def names_sent(self):
        return [message["name"] for message in self.sent]


class mSchedulerRuntimeError(mScheduler):
    def is_due(self, *args, **kwargs):
        raise RuntimeError("dict modified while itervalues")


class mocked_schedule(schedule):
    def now_func():
        return datetime.now(UTC)

    def __init__(self, is_due, next_run_at, nowfun=now_func):
        self._is_due = is_due
        self._next_run_at = next_run_at
        self.run_every = timedelta(seconds=1)
        self.nowfun = nowfun
        self.default_now = self.nowfun

    def is_due(self, last_run_at):
        return self._is_due, self._next_run_at


class raising_schedule(mocked_schedule):
    def __init__(self):
        super().__init__(False, 1)

    def is_due(self, last_run_at):
        raise RuntimeError("cannot calculate next run")


always_due = mocked_schedule(True, 1)
always_pending = mocked_schedule(False, 1)
always_pending_left_10_milliseconds = mocked_schedule(False, 0.01)


class test_Scheduler:
    def test_custom_schedule_dict(self):
        custom = {"foo": "bar"}
        scheduler = mScheduler(app=self.app, schedule=custom, lazy=True)
        assert scheduler.data is custom

    def test_apply_async_uses_registered_task_instances(self):

        @self.app.task(shared=False)
        def foo():
            pass

        foo.apply_async = Mock(name="foo.apply_async")
        assert foo.name in foo._get_app().tasks

        scheduler = mScheduler(app=self.app)
        scheduler.apply_async(scheduler.Entry(task=foo.name, app=self.app))
        foo.apply_async.assert_called()

    def test_apply_async_with_null_args(self):

        @self.app.task(shared=False)
        def foo():
            pass

        foo.apply_async = Mock(name="foo.apply_async")

        scheduler = mScheduler(app=self.app)
        scheduler.apply_async(scheduler.Entry(task=foo.name, app=self.app, args=None, kwargs=None))
        foo.apply_async.assert_called()

    def test_apply_async_with_null_args_set_to_none(self):

        @self.app.task(shared=False)
        def foo():
            pass

        foo.apply_async = Mock(name="foo.apply_async")

        scheduler = mScheduler(app=self.app)
        entry = scheduler.Entry(task=foo.name, app=self.app, args=None, kwargs=None)
        entry.args = None
        entry.kwargs = None

        scheduler.apply_async(entry, advance=False)
        foo.apply_async.assert_called()

    def test_apply_async_without_null_args(self):

        @self.app.task(shared=False)
        def foo(moo: int):
            return moo

        foo.apply_async = Mock(name="foo.apply_async")

        scheduler = mScheduler(app=self.app)
        entry = scheduler.Entry(task=foo.name, app=self.app, args=None, kwargs=None)
        entry.args = (101,)
        entry.kwargs = None

        scheduler.apply_async(entry, advance=False)
        foo.apply_async.assert_called()
        assert foo.apply_async.call_args[0][0] == [101]

    def test_should_sync(self):

        @self.app.task(shared=False)
        def not_sync():
            pass

        not_sync.apply_async = Mock()

        s = mScheduler(app=self.app)
        s._do_sync = Mock()
        s.should_sync = Mock()
        s.should_sync.return_value = True
        s.apply_async(s.Entry(task=not_sync.name, app=self.app))
        s._do_sync.assert_called_with()

        s._do_sync = Mock()
        s.should_sync.return_value = False
        s.apply_async(s.Entry(task=not_sync.name, app=self.app))
        s._do_sync.assert_not_called()

    def test_should_sync_increments_sync_every_counter(self):
        self.app.conf.beat_sync_every = 2

        @self.app.task(shared=False)
        def not_sync():
            pass

        not_sync.apply_async = Mock()

        s = mScheduler(app=self.app)
        assert s.sync_every_tasks == 2
        s._do_sync = Mock()

        s.apply_async(s.Entry(task=not_sync.name, app=self.app))
        assert s._tasks_since_sync == 1
        s.apply_async(s.Entry(task=not_sync.name, app=self.app))
        s._do_sync.assert_called_with()

        self.app.conf.beat_sync_every = 0

    def test_sync_task_counter_resets_on_do_sync(self):
        self.app.conf.beat_sync_every = 1

        @self.app.task(shared=False)
        def not_sync():
            pass

        not_sync.apply_async = Mock()

        s = mScheduler(app=self.app)
        assert s.sync_every_tasks == 1

        s.apply_async(s.Entry(task=not_sync.name, app=self.app))
        assert s._tasks_since_sync == 0

        self.app.conf.beat_sync_every = 0

    @patch("celery.app.base.Celery.send_task")
    def test_send_task(self, send_task):
        b = beat.Scheduler(app=self.app)
        b.send_task("tasks.add", countdown=10)
        send_task.assert_called_with("tasks.add", countdown=10)

    def test_info(self):
        scheduler = mScheduler(app=self.app)
        assert isinstance(scheduler.info, str)

    def test_apply_entry_handles_empty_result(self):
        s = mScheduler(app=self.app)
        entry = s.Entry(name="a name", task="foo", app=self.app)

        with patch.object(s, "apply_async") as mock_apply_async, patch("celery.beat.debug") as mock_debug:
            mock_apply_async.return_value = None
            s.apply_entry(entry)
        mock_debug.assert_called_once_with("%s sent.", entry.task)

        with patch.object(s, "apply_async") as mock_apply_async, patch("celery.beat.debug") as mock_debug:
            mock_apply_async.return_value = object()
            s.apply_entry(entry)
        mock_debug.assert_called_once_with("%s sent.", entry.task)

        task_id = "taskId123456"
        with patch.object(s, "apply_async") as mock_apply_async, patch("celery.beat.debug") as mock_debug:
            mock_apply_async.return_value = self.app.AsyncResult(task_id)
            s.apply_entry(entry)
        mock_debug.assert_called_once_with("%s sent. id->%s", entry.task, task_id)

    def test_maybe_entry(self):
        s = mScheduler(app=self.app)
        entry = s.Entry(name="add every", task="tasks.add", app=self.app)
        assert s._maybe_entry(entry.name, entry) is entry
        assert s._maybe_entry("add every", {"task": "tasks.add"})

    def test_set_schedule(self):
        s = mScheduler(app=self.app)
        s.schedule = {"foo": "bar"}
        assert s.data == {"foo": "bar"}

    def test_a_tick_opens_no_broker_connection_of_its_own(self):
        # Publishing is async here and opens its own connection, so beat holds
        # none. It used to build one per tick and hand `apply_async` a Producer
        # wrapping an unawaited `ensure_connection()` coroutine, which nothing
        # downstream looked at.
        scheduler = mScheduler(app=self.app)
        scheduler.add(name="test_no_connection", schedule=always_due)

        with patch.object(self.app, "connection_for_write") as connection_for_write:
            with warnings.catch_warnings():
                warnings.simplefilter("error", RuntimeWarning)
                scheduler.tick()

        connection_for_write.assert_not_called()
        assert scheduler.sent

    def test_a_subclass_can_pass_the_producer_attribute_of_celery(self):
        scheduler = mScheduler(app=self.app)
        entry = scheduler.add(name="entry", task="t", schedule=always_due)

        scheduler.apply_entry(entry, producer=scheduler.producer)

        assert len(scheduler.sent) == 1

    def test_install_default_entries(self):
        self.app.conf.result_expires = None
        self.app.conf.beat_schedule = {}
        s = mScheduler(app=self.app)
        s.install_default_entries({})
        assert "celery.backend_cleanup" not in s.data
        self.app.backend.supports_autoexpire = False

        self.app.conf.result_expires = 30
        s = mScheduler(app=self.app)
        s.install_default_entries({})
        assert "celery.backend_cleanup" in s.data

        self.app.backend.supports_autoexpire = True
        self.app.conf.result_expires = 31
        s = mScheduler(app=self.app)
        s.install_default_entries({})
        assert "celery.backend_cleanup" not in s.data

    def test_a_backend_with_rows_that_always_expire_is_cleaned_up_without_result_expires(self):
        self.app.conf.result_expires = 0
        self.app.backend.supports_autoexpire = False
        self.app.backend.always_needs_cleanup = True
        scheduler = mScheduler(app=self.app)

        scheduler.install_default_entries({})

        assert "celery.backend_cleanup" in scheduler.schedule

    def test_due_tick(self):
        scheduler = mScheduler(app=self.app)
        scheduler.add(name="test_due_tick", schedule=always_due, args=(1, 2), kwargs={"foo": "bar"})
        assert scheduler.tick() == 0

    @patch("celery.beat.error")
    def test_due_tick_SchedulingError(self, error):
        scheduler = mSchedulerSchedulingError(app=self.app)
        scheduler.add(name="test_due_tick_SchedulingError", schedule=always_due)
        assert scheduler.tick() == 0
        error.assert_called()

    def overdue(self, scheduler_cls=BrokenBrokerScheduler, **kwargs):
        scheduler = scheduler_cls(app=self.app, **kwargs)
        yesterday = datetime.now(UTC) - timedelta(days=1, minutes=1)
        for name in ("daily", "weekly"):
            scheduler.add(name=name, task=name, schedule=timedelta(days=1), last_run_at=yesterday)
        return scheduler

    @pytest.mark.celery(broker_url="redis://")
    @pytest.mark.parametrize(
        "failure",
        [
            ConnectionRefusedError("refused"),
            TimeoutError("silent"),
            concurrent.futures.CancelledError(),
            ResponseError("OOM command not allowed when used memory > 'maxmemory'. script: f_1, on @user_script:9."),
        ],
    )
    def test_a_run_stays_due_until_the_broker_takes_it(self, failure, monkeypatch):
        scheduler = self.overdue()
        scheduler.failure = failure
        assert [scheduler.tick(), scheduler.tick()] == [0, 0]
        assert 5 < scheduler.tick() <= 10
        assert {entry.total_run_count for entry in scheduler.schedule.values()} == {0}

        scheduler.failure = None
        later = time.time() + 11
        monkeypatch.setattr(scheduler, "_when", lambda entry, delay: later + delay)
        assert [scheduler.tick(), scheduler.tick()] == [0, 0]
        assert scheduler.tick() > 0
        assert sorted(scheduler.names_sent()) == ["daily", "weekly"]
        assert {entry.total_run_count for entry in scheduler.schedule.values()} == {1}

    def test_a_run_that_can_never_be_sent_waits_for_its_next_time(self):
        def missing_file():
            raise FileNotFoundError("report.csv")

        scheduler = mScheduler(app=self.app)
        scheduler.add(name="unreadable", task="t", schedule=always_due, args=(BeatLazyFunc(missing_file),))
        scheduler.tick()
        assert scheduler.schedule["unreadable"].total_run_count == 1

    @pytest.mark.celery(broker_url="redis://")
    def test_the_error_of_an_eager_task_is_not_taken_for_the_broker(self):
        self.app.conf.task_always_eager = True
        scheduler = self.overdue()
        scheduler.failure = ConnectionResetError("raised by the task")
        scheduler.tick()
        assert sorted(entry.total_run_count for entry in scheduler.schedule.values()) == [0, 1]

    @pytest.mark.parametrize("sync_every", [0, 1])
    def test_a_run_is_stored_once_it_was_sent(self, sync_every, tmp_path):
        class Persistent(BrokenBrokerScheduler, beat.PersistentScheduler):
            stop = False

            def send_task(self, *args, **kwargs):
                if self.stop:
                    self.close()
                    raise SystemExit
                return super().send_task(*args, **kwargs)

        def open_schedule():
            return Persistent(
                app=self.app, schedule_filename=str(tmp_path / "schedule"), sync_every_tasks=sync_every, lazy=True
            )

        self.app.set_current()
        self.app.conf.result_expires = None
        self.app.conf.beat_schedule = {"daily": {"task": "daily", "schedule": timedelta(days=1)}}
        first = open_schedule()
        first.setup_schedule()
        first.schedule["daily"].last_run_at -= timedelta(days=2)
        first.stop = True
        with pytest.raises(SystemExit):
            first.tick()

        second = open_schedule()
        second.setup_schedule()
        assert second.schedule["daily"].total_run_count == 0
        second.sync = Mock(side_effect=second.sync)
        second.tick()
        assert second.names_sent() == ["daily"]
        if sync_every:
            second.sync.assert_called_once()
        second.close()

        third = open_schedule()
        third.setup_schedule()
        assert third.schedule["daily"].total_run_count == 1
        third.close()

    def test_a_time_that_passes_during_the_publish_still_runs(self, monkeypatch):
        now = datetime(2026, 5, 1, 12, 0, 59, tzinfo=UTC)
        scheduler = mScheduler(app=self.app)
        entry = scheduler.add(name="minutely", task="t", schedule=crontab(nowfun=lambda: now), last_run_at=now)
        entry.last_run_at -= timedelta(minutes=5)

        def slow(*args, **kwargs):
            nonlocal now
            now += timedelta(seconds=20)

        monkeypatch.setattr(scheduler, "send_task", slow)
        scheduler.tick()
        assert scheduler.schedule["minutely"].is_due().is_due

    @pytest.mark.celery(broker_url="memory://")
    def test_a_broker_that_does_not_answer_holds_up_beat_for_a_limited_time(self, monkeypatch):
        async def no_answer(*args, **kwargs):
            await asyncio.sleep(60)

        monkeypatch.setattr(self.app.amqp, "prepare_publish", lambda *args, **kwargs: (no_answer, None))
        scheduler = beat.Scheduler(app=self.app, schedule={})
        scheduler.publish_timeout = 0.1
        scheduler.add(name="stuck", task="t", schedule=always_due)
        connection = self.app.async_connection

        started = time.monotonic()
        scheduler.tick()

        assert time.monotonic() - started < 10
        assert scheduler.schedule["stuck"].total_run_count == 0
        assert self.app.async_connection is not connection

    def scheduler_in_an_alarm(self, monkeypatch, tmp_path):
        answers = []

        async def publish(*args, **kwargs):
            await self.app.async_connection.connect()
            answers.append(concurrent.futures.Future())
            await asyncio.wrap_future(answers[-1])

        published = Mock(name="published")
        monkeypatch.setattr(self.app.amqp, "prepare_publish", lambda *args, **kwargs: (publish, published))
        monkeypatch.setattr("kombu.transport.memory.Transport.has_heartbeat", True, raising=False)
        monkeypatch.setattr(beat, "UNSENT_RETRY", 0)
        self.app.set_current()
        self.app.conf.result_expires = None
        self.app.conf.beat_schedule = {
            "daily": {"task": "t", "schedule": timedelta(days=1), "args": (BeatLazyFunc(time.time),)}
        }
        scheduler = beat.PersistentScheduler(app=self.app, schedule_filename=str(tmp_path / "schedule"))
        scheduler.schedule["daily"].last_run_at -= timedelta(days=2)
        scheduler.publish_timeout = 0.5
        return scheduler, answers, published

    @pytest.mark.celery(broker_url="memory://")
    def test_a_run_is_not_sent_again_while_its_publish_can_still_succeed(self, monkeypatch, tmp_path):
        scheduler, answers, published = self.scheduler_in_an_alarm(monkeypatch, tmp_path)
        scheduler.tick()
        scheduler.sync()
        scheduler.tick()
        assert len(answers) == 1

        answers[0].set_exception(ConnectionResetError("heartbeat failed"))
        while len(answers) == 1:
            scheduler.tick()
        assert scheduler.schedule["daily"].total_run_count == 0
        published.assert_not_called()

        sent_before = datetime.now(UTC)
        answers[1].set_result(None)
        while not scheduler.schedule["daily"].total_run_count:
            scheduler.tick()
        assert scheduler.schedule["daily"].last_run_at < sent_before
        assert scheduler.tick() > 0
        assert len(answers) == 2
        published.assert_called_once_with()
        scheduler.close()

    @pytest.mark.celery(broker_url="memory://")
    def test_a_removed_entry_is_not_sent_later(self, monkeypatch, tmp_path):
        scheduler, answers, _ = self.scheduler_in_an_alarm(monkeypatch, tmp_path)
        scheduler.tick()
        del scheduler.schedule["daily"]
        scheduler.tick()
        with pytest.raises(concurrent.futures.CancelledError):
            answers[0].result(10)
        scheduler.close()

    def test_an_entry_that_is_removed_during_its_publish_does_not_come_back(self, monkeypatch):
        scheduler = mScheduler(app=self.app)
        scheduler.add(name="gone", task="t", schedule=always_due)
        monkeypatch.setattr(scheduler, "send_task", lambda *args, **kwargs: scheduler.schedule.pop("gone"))
        scheduler.tick()
        assert "gone" not in scheduler.schedule

    @pytest.mark.celery(broker_url="redis://")
    def test_a_scheduler_with_a_tick_of_its_own_waits_for_the_broker(self, monkeypatch):
        attempts = []

        async def connect(connection, errback=None):
            attempts.append(connection)
            if len(attempts) == 1:
                raise ConnectionRefusedError("refused")
            return connection

        class ThirdParty(BrokenBrokerScheduler):
            def tick(self):
                for entry in self.schedule.values():
                    self.apply_async(entry, producer=self.producer)

        monkeypatch.setattr("kombu.connection.Connection._connect_shared", connect)
        monkeypatch.setattr("kombu.connection.asyncio.sleep", AsyncMock())
        scheduler = self.overdue(ThirdParty)
        scheduler.tick()
        assert len(attempts) == 2
        assert sorted(scheduler.names_sent()) == ["daily", "weekly"]

    def test_pending_tick(self):
        scheduler = mScheduler(app=self.app)
        scheduler.add(name="test_pending_tick", schedule=always_pending)
        assert 0 < scheduler.tick() <= 1 - 0.010

    def test_pending_left_10_milliseconds_tick(self):
        scheduler = mScheduler(app=self.app)
        scheduler.add(name="test_pending_left_10_milliseconds_tick", schedule=always_pending_left_10_milliseconds)
        assert scheduler.tick() == 0.010 - 0.010

    def test_honors_max_interval(self):
        scheduler = mScheduler(app=self.app)
        maxi = scheduler.max_interval
        scheduler.add(name="test_honors_max_interval", schedule=mocked_schedule(False, maxi * 4))
        assert scheduler.tick() == maxi

    def test_ticks(self):
        scheduler = mScheduler(app=self.app)
        nums = [600, 300, 650, 120, 250, 36]
        s = {"test_ticks%s" % i: {"schedule": mocked_schedule(False, j)} for i, j in enumerate(nums)}
        scheduler.update_from_dict(s)
        assert 0 < scheduler.tick() <= min(nums) - 0.010

    def test_ticks_microseconds(self):
        scheduler = mScheduler(app=self.app)

        now_ts = 1514797200.2
        now = datetime.fromtimestamp(now_ts, tz=UTC)
        schedule_half = schedule(timedelta(seconds=0.5), nowfun=lambda: now)
        scheduler.add(name="half_second_schedule", schedule=schedule_half)

        scheduler.tick()
        # ensure those 0.2 seconds on now_ts don't get dropped
        expected_time = now_ts + 0.5 - 0.010
        assert scheduler._heap[0].time == expected_time

    @patch("celery.beat.error")
    def test_tick_survives_entry_failing_in_populate_heap(self, error):
        scheduler = mScheduler(app=self.app)
        scheduler.add(name="broken", task="c.broken", schedule=raising_schedule())
        scheduler.add(name="healthy", task="c.healthy", schedule=always_due)

        assert scheduler.tick() == 0

        assert [s["name"] for s in scheduler.sent] == ["c.healthy"]
        error.assert_called()
        assert "broken" in error.call_args[0]
        broken_event = next(e for e in scheduler._heap if e[2].name == "broken")
        assert broken_event[0] == pytest.approx(scheduler._when(broken_event[2], scheduler.max_interval), abs=1)

    @patch("celery.beat.error")
    def test_tick_survives_entry_failing_when_due(self, error):
        scheduler = mScheduler(app=self.app)
        broken = scheduler.add(name="broken", task="c.broken", schedule=raising_schedule())
        # So that populate_heap() does not run and replace this heap.
        scheduler.old_schedulers = scheduler.schedule
        scheduler._heap = [event_t(scheduler._when(broken, 0) - 1, 5, broken)]

        assert scheduler.tick() == scheduler.adjust(scheduler.max_interval)

        assert not scheduler.sent
        error.assert_called()
        assert scheduler._heap[0][0] == pytest.approx(scheduler._when(broken, scheduler.max_interval), abs=1)

    def test_tick_daily_relative_spring_forward(self, monkeypatch):
        self.app.conf.timezone = "America/New_York"
        tz = ZoneInfo("America/New_York")
        now = datetime(2026, 3, 8, tzinfo=tz)
        monkeypatch.setattr(self.app, "now", lambda: now)
        scheduler = mScheduler(app=self.app, lazy=True)
        entry = scheduler.add(
            name="daily",
            task="t.fake.task",
            schedule=timedelta(days=1),
            relative=True,
            last_run_at=datetime(2026, 3, 7, tzinfo=tz),
        )

        assert scheduler.tick() == 0
        assert scheduler.schedule[entry.name].total_run_count == 1

        # The next midnight is 23 elapsed hours away, give or take the heap drift.
        next_delay = scheduler._heap[0].time - now.timestamp()
        assert next_delay == pytest.approx(82800, abs=0.02, rel=0)

        now = datetime(2026, 3, 8, 23, 59, 59, tzinfo=tz)
        assert scheduler.tick() > 0
        assert scheduler.schedule[entry.name].total_run_count == 1

        now = datetime(2026, 3, 9, tzinfo=tz)
        assert scheduler.tick() == 0
        assert scheduler.schedule[entry.name].total_run_count == 2
        assert scheduler.tick() > 0
        assert scheduler.schedule[entry.name].total_run_count == 2

    @pytest.mark.parametrize(
        ("now", "last_run_at", "after_sunrise"),
        [
            pytest.param(
                datetime.fromisoformat("2026-03-08T01:30:00-05:00"),
                datetime.fromisoformat("2026-03-07T03:00:00-05:00"),
                datetime.fromisoformat("2026-03-08T03:08:00-04:00"),
                id="spring-forward",
            ),
            pytest.param(
                datetime.fromisoformat("2026-11-01T01:45:00-04:00"),
                datetime.fromisoformat("2026-10-31T03:00:00-04:00"),
                datetime.fromisoformat("2026-11-01T01:41:00-05:00"),
                id="fall-back",
            ),
        ],
    )
    def test_tick_solar_across_dst(self, now, last_run_at, after_sunrise):
        pytest.importorskip("ephem")
        tz = self.app.timezone = ZoneInfo("America/New_York")
        now_utc = now.astimezone(UTC)
        s = solar("sunrise", 0, -15, app=self.app, nowfun=lambda: now_utc.astimezone(tz))
        scheduler = mScheduler(app=self.app, lazy=True)
        entry = scheduler.add(name="sunrise", task="t.fake.task", schedule=s, last_run_at=last_run_at)

        delays = []
        for _ in range(5):
            delays.append(scheduler.tick())
            now_utc += timedelta(seconds=1)

        assert scheduler.sent == []
        assert all(delay > 0 for delay in delays)

        now_utc = after_sunrise.astimezone(UTC)
        scheduler.tick()
        assert [sent["name"] for sent in scheduler.sent] == ["t.fake.task"]
        reserved = scheduler.schedule[entry.name]
        assert reserved.total_run_count == 1
        assert reserved.last_run_at.astimezone(UTC) == now_utc

        now_utc += timedelta(seconds=1)
        assert scheduler.tick() > 0
        assert len(scheduler.sent) == 1

    @pytest.mark.parametrize("every", [schedule(10), crontab()], ids=["interval", "crontab"])
    def test_tick_after_the_clock_was_set_back(self, monkeypatch, every):
        now = 1_800_000_030.0
        every.nowfun = lambda: datetime.fromtimestamp(now, UTC)
        monkeypatch.setattr(beat.time, "time", lambda: now)
        scheduler = mScheduler(app=self.app)
        entry = scheduler.add(name="entry", task="t", schedule=every)
        scheduler.tick()

        now -= 86400
        assert 0 < scheduler.tick() <= 30
        assert scheduler.sent == []
        assert entry.last_run_at == every.now()

    def test_tick_after_a_small_step_of_the_clock_does_not_run_a_crontab_twice(self, monkeypatch):
        now = 1_800_000_000.1
        every = crontab(nowfun=lambda: datetime.fromtimestamp(now, UTC))
        monkeypatch.setattr(beat.time, "time", lambda: now)
        scheduler = mScheduler(app=self.app)
        scheduler.add(name="entry", task="t", schedule=every)

        now -= 0.5
        scheduler.tick()
        now += 0.5
        scheduler.tick()

        assert scheduler.sent == []

    def test_tick_keeps_a_last_run_that_was_set_ahead_on_purpose(self):
        scheduler = mScheduler(app=self.app)
        ahead = self.app.now() + timedelta(hours=1)
        entry = scheduler.add(name="entry", task="t", schedule=schedule(10), last_run_at=ahead)

        scheduler.tick()
        scheduler.tick()

        assert entry.last_run_at == ahead
        assert scheduler.sent == []

    @pytest.mark.parametrize("how", ["merge_inplace", "assignment"])
    def test_tick_notices_a_schedule_that_changed_in_place_after_a_run(self, how):
        scheduler = mScheduler(app=self.app)
        yesterday = self.app.now() - timedelta(days=1)
        scheduler.add(name="entry", task="t", schedule=schedule(3600), last_run_at=yesterday)
        assert scheduler.tick() == 0
        assert scheduler.tick() > 10

        if how == "merge_inplace":
            scheduler.merge_inplace({"entry": {"task": "t", "schedule": 10}})
        else:
            scheduler.schedule["entry"].schedule = schedule(10, app=self.app)

        assert 0 < scheduler.tick() <= 10

    def test_ticks_schedule_change(self):
        # initialise schedule and check heap is not initialized
        scheduler = mScheduler(app=self.app)
        assert scheduler._heap is None

        # set initial schedule and check heap is updated
        schedule_5 = schedule(5)
        scheduler.add(name="test_schedule", schedule=schedule_5)
        scheduler.tick()
        assert scheduler._heap[0].entry.schedule == schedule_5

        # update schedule and check heap is updated
        schedule_10 = schedule(10)
        scheduler.add(name="test_schedule", schedule=schedule(10))
        scheduler.tick()
        assert scheduler._heap[0].entry.schedule == schedule_10

    def test_schedule_no_remain(self):
        scheduler = mScheduler(app=self.app)
        scheduler.add(name="test_schedule_no_remain", schedule=mocked_schedule(False, None))
        assert scheduler.tick() == scheduler.max_interval - 0.01

    def test_not_due_top_entry_is_rescheduled_behind_the_due_one(self):
        # An entry the heap thinks is ready but whose schedule keeps saying
        # "not yet" used to sit on top forever, and every entry behind it
        # starved (upstream f52429cfd, celery#7649).
        scheduler = mScheduler(app=self.app)
        stuck = scheduler.add(name="stuck", task="c.stuck", schedule=always_pending)
        ready = scheduler.add(name="ready", task="c.ready", schedule=always_due)
        # Keeps populate_heap() from replacing the heap laid out below.
        scheduler.old_schedulers = scheduler.schedule
        scheduler._heap = [
            event_t(scheduler._when(stuck, 0) - 2, 5, stuck),
            event_t(scheduler._when(ready, 0) - 1, 5, ready),
        ]

        assert scheduler.tick() == 0
        assert not scheduler.sent
        assert scheduler._heap[0].entry is ready

        assert scheduler.tick() == 0
        assert scheduler.sent[0]["name"] == "c.ready"

    def test_tick_returns_a_relative_delay_when_a_due_entry_is_no_longer_on_top(self):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        scheduler = mScheduler(app=self.app)
        first = scheduler.add(name="first", task="c.first", schedule=mocked_schedule(True, 1, lambda: now))
        second = scheduler.add(name="second", task="c.second", schedule=mocked_schedule(True, 1, lambda: now))
        scheduler.old_schedulers = scheduler.schedule
        scheduler._heap = [event_t(now.timestamp() - 1, 5, first)]

        def intruding_is_due(_last_run_at):
            scheduler._heap.insert(0, event_t(now.timestamp() - 2, 5, second))
            return True, 1

        first.schedule.is_due = intruding_is_due

        assert scheduler.tick() == -2
        assert not scheduler.sent

    @pytest.mark.parametrize("is_due", [True, False])
    def test_tick_measures_the_delay_from_the_entry_that_ends_up_on_top(self, is_due):
        clock = [datetime(2026, 1, 1, tzinfo=UTC)]

        def nowfun():
            return clock[0]

        scheduler = mScheduler(app=self.app)
        first = scheduler.add(name="first", task="c.first", schedule=schedule(1, nowfun=nowfun))
        second = scheduler.add(name="second", task="c.second", schedule=schedule(1, nowfun=nowfun))
        scheduler.old_schedulers = scheduler.schedule
        scheduler._heap = [event_t(clock[0].timestamp() - 1, 5, first)]
        beyond_max_interval = timedelta(seconds=scheduler.max_interval + 1)

        def replace_heap_top(_last_run_at):
            clock[0] += beyond_max_interval
            scheduler._heap[0] = event_t(clock[0].timestamp() + 1, 5, second)
            return is_due, 1

        first.schedule.is_due = replace_heap_top

        assert scheduler.tick() == 1
        assert scheduler._heap[0].entry is second

    def test_reheap_skipped_when_is_due_mutates_the_heap(self):
        # `is_due()` can run arbitrary code, and a database-backed scheduler
        # may add an entry while it does. Reheaping then has the wrong event
        # in hand, so it puts back what it popped and leaves the top alone.
        scheduler = mScheduler(app=self.app)
        stuck = scheduler.add(name="stuck", task="c.stuck", schedule=mocked_schedule(False, 1))
        intruder = scheduler.add(name="other", task="c.other", schedule=always_due)
        scheduler.old_schedulers = scheduler.schedule
        stuck_event = event_t(scheduler._when(stuck, 0) - 1, 5, stuck)
        intruder_event = event_t(scheduler._when(intruder, 0) - 2, 5, intruder)
        scheduler._heap = [stuck_event]

        def mutating_stuck_entry_is_due(_last_run_at):
            scheduler._heap.insert(0, intruder_event)
            return False, 1

        # A fresh mocked_schedule, since the module-level ones are shared.
        stuck.schedule.is_due = mutating_stuck_entry_is_due

        assert scheduler.tick() < 0
        assert not scheduler.sent
        assert scheduler._heap[0] is intruder_event
        assert scheduler._heap[1] is stuck_event

    def test_interface(self):
        scheduler = mScheduler(app=self.app)
        scheduler.sync()
        scheduler.setup_schedule()
        scheduler.close()

    def test_merge_inplace(self):
        a = mScheduler(app=self.app)
        b = mScheduler(app=self.app)
        a.update_from_dict(
            {"foo": {"schedule": mocked_schedule(True, 10)}, "bar": {"schedule": mocked_schedule(True, 20)}}
        )
        b.update_from_dict(
            {"bar": {"schedule": mocked_schedule(True, 40)}, "baz": {"schedule": mocked_schedule(True, 10)}}
        )
        a.merge_inplace(b.schedule)

        assert "foo" not in a.schedule
        assert "baz" in a.schedule
        assert a.schedule["bar"].schedule._next_run_at == 40

    def test_when(self):
        now_time_utc = datetime(2000, 10, 10, 10, 10, 10, 10, tzinfo=ZoneInfo("UTC"))
        now_time_casey = now_time_utc.astimezone(ZoneInfo("Antarctica/Casey"))
        scheduler = mScheduler(app=self.app)
        result_utc = scheduler._when(mocked_schedule(True, 10, lambda: now_time_utc), 10)
        result_casey = scheduler._when(mocked_schedule(True, 10, lambda: now_time_casey), 10)
        assert result_utc == result_casey

    @patch("celery.beat.Scheduler._when", return_value=1)
    def test_populate_heap(self, _when):
        scheduler = mScheduler(app=self.app)
        scheduler.update_from_dict({"foo": {"schedule": mocked_schedule(True, 10)}})
        scheduler.populate_heap()
        assert scheduler._heap == [event_t(1, 5, scheduler.schedule["foo"])]

    def create_schedule_entry(self, schedule=None, args=(), kwargs=None, options=None, task=None):
        if options is None:
            options = {}
        if kwargs is None:
            kwargs = {}
        entry = {
            "name": "celery.unittest.add",
            "schedule": schedule,
            "app": self.app,
            "args": args,
            "kwargs": kwargs,
            "options": options,
            "task": task,
        }
        return beat.ScheduleEntry(**dict(entry))

    def test_schedule_equal_schedule_vs_schedule_success(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(schedule=schedule(5))}
        b = {"a": self.create_schedule_entry(schedule=schedule(5))}
        assert scheduler.schedules_equal(a, b)

    def test_schedule_equal_schedule_vs_schedule_fail(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(schedule=schedule(5))}
        b = {"a": self.create_schedule_entry(schedule=schedule(10))}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_crontab_vs_crontab_success(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(schedule=crontab(minute=5))}
        b = {"a": self.create_schedule_entry(schedule=crontab(minute=5))}
        assert scheduler.schedules_equal(a, b)

    def test_schedule_equal_crontab_vs_crontab_fail(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(schedule=crontab(minute=5))}
        b = {"a": self.create_schedule_entry(schedule=crontab(minute=10))}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_crontab_vs_schedule_fail(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(schedule=crontab(minute=5))}
        b = {"a": self.create_schedule_entry(schedule=schedule(5))}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_different_key_fail(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(schedule=schedule(5))}
        b = {"b": self.create_schedule_entry(schedule=schedule(5))}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_args_vs_args_success(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(args="a")}
        b = {"a": self.create_schedule_entry(args="a")}
        assert scheduler.schedules_equal(a, b)

    def test_schedule_equal_args_vs_args_fail(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(args="a")}
        b = {"a": self.create_schedule_entry(args="b")}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_kwargs_vs_kwargs_success(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(kwargs={"a": "a"})}
        b = {"a": self.create_schedule_entry(kwargs={"a": "a"})}
        assert scheduler.schedules_equal(a, b)

    def test_schedule_equal_kwargs_vs_kwargs_fail(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(kwargs={"a": "a"})}
        b = {"a": self.create_schedule_entry(kwargs={"b": "b"})}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_options_vs_options_success(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(options={"a": "a"})}
        b = {"a": self.create_schedule_entry(options={"a": "a"})}
        assert scheduler.schedules_equal(a, b)

    def test_schedule_equal_options_vs_options_fail(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(options={"a": "a"})}
        b = {"a": self.create_schedule_entry(options={"b": "b"})}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_task_vs_task_success(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(task="a")}
        b = {"a": self.create_schedule_entry(task="a")}
        assert scheduler.schedules_equal(a, b)

    def test_schedule_equal_task_vs_task_fail(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(task="a")}
        b = {"a": self.create_schedule_entry(task="b")}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_none_entry_vs_entry(self):
        scheduler = beat.Scheduler(app=self.app)
        a = None
        b = {"a": self.create_schedule_entry(task="b")}
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_entry_vs_none_entry(self):
        scheduler = beat.Scheduler(app=self.app)
        a = {"a": self.create_schedule_entry(task="a")}
        b = None
        assert not scheduler.schedules_equal(a, b)

    def test_schedule_equal_none_entry_vs_none_entry(self):
        scheduler = beat.Scheduler(app=self.app)
        a = None
        b = None
        assert scheduler.schedules_equal(a, b)

    def test_apply_async_marks_the_message_as_coming_from_beat(self):
        # A consumer cannot otherwise tell a scheduled run from a manual one
        # (upstream fe9457327).
        scheduler = mScheduler(app=self.app)
        entry = scheduler.Entry(
            name="test_task", task="test_task", schedule=schedule(10.0), options={"queue": "test_queue"}, app=self.app
        )

        assert scheduler.apply_async(entry).id
        assert scheduler.sent[0]["options"]["headers"]["celery_beat_task"] is True

    def test_apply_async_preserves_existing_headers(self):
        scheduler = mScheduler(app=self.app)
        entry = scheduler.Entry(
            name="test_task",
            task="test_task",
            schedule=schedule(10.0),
            options={"queue": "test_queue", "headers": {"existing_header": "value"}},
            app=self.app,
        )

        assert scheduler.apply_async(entry).id
        headers = scheduler.sent[0]["options"]["headers"]
        assert headers == {"existing_header": "value", "celery_beat_task": True}

    def test_apply_async_does_not_write_the_header_back_into_the_entry(self):
        # `entry.options.copy()` is shallow, so a `setdefault(...)[k] = v` would
        # reach through into the headers dict the schedule is holding.
        scheduler = mScheduler(app=self.app)
        headers = {"existing_header": "value"}
        entry = scheduler.Entry(
            name="test_task", task="test_task", schedule=schedule(10.0), options={"headers": headers}, app=self.app
        )

        scheduler.apply_async(entry)

        assert headers == {"existing_header": "value"}


def create_persistent_scheduler(shelv=None):
    if shelv is None:
        shelv = MockShelve()

    class MockPersistentScheduler(beat.PersistentScheduler):
        sh = shelv
        persistence = Bunch(
            open=lambda *a, **kw: shelv,
        )
        tick_raises_exit = False
        shutdown_service = None

        def tick(self):
            if self.tick_raises_exit:
                raise SystemExit()
            if self.shutdown_service:
                self.shutdown_service._is_shutdown.set()
            return 0.0

    return MockPersistentScheduler, shelv


def create_persistent_scheduler_w_call_logging(shelv=None):
    if shelv is None:
        shelv = MockShelve()

    class MockPersistentScheduler(beat.PersistentScheduler):
        sh = shelv
        persistence = Bunch(
            open=lambda *a, **kw: shelv,
        )

        def __init__(self, *args, **kwargs):
            self.sent = []
            super().__init__(*args, **kwargs)

        def send_task(self, task=None, args=None, kwargs=None, **options):
            self.sent.append({"task": task, "args": args, "kwargs": kwargs, "options": options})
            return self.app.AsyncResult(uuid())

    return MockPersistentScheduler, shelv


class test_PersistentScheduler:
    @patch("os.remove")
    def test_remove_db(self, remove):
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        s._remove_db()
        remove.assert_has_calls([call("schedule" + suffix) for suffix in s.known_suffixes])
        err = OSError()
        err.errno = errno.ENOENT
        remove.side_effect = err
        s._remove_db()
        err.errno = errno.EPERM
        with pytest.raises(OSError):
            s._remove_db()

    def test_create_schedule_corrupted(self):
        """
        Test that any decoding errors that might happen when opening beat-schedule.db are caught
        """
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        s._store = MagicMock()
        s._destroy_open_corrupted_schedule = Mock()
        s._destroy_open_corrupted_schedule.return_value = MagicMock()

        # self._store['entries'] will throw a KeyError
        s._store.__getitem__.side_effect = KeyError()
        # then, when _create_schedule tries to reset _store['entries'], throw another error
        expected_error = UnicodeDecodeError("ascii", b"ordinal not in range(128)", 0, 0, "")
        s._store.__setitem__.side_effect = expected_error

        s._create_schedule()
        s._destroy_open_corrupted_schedule.assert_called_with(expected_error)

    def test_create_schedule_corrupted_dbm_error(self):
        """
        Test that any dbm.error that might happen when opening beat-schedule.db are caught
        """
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        s._store = MagicMock()
        s._destroy_open_corrupted_schedule = Mock()
        s._destroy_open_corrupted_schedule.return_value = MagicMock()

        # self._store['entries'] = {} will throw a KeyError
        s._store.__getitem__.side_effect = KeyError()
        # then, when _create_schedule tries to reset _store['entries'], throw another error, specifically dbm.error
        expected_error = dbm.error[0]()
        s._store.__setitem__.side_effect = expected_error

        s._create_schedule()
        s._destroy_open_corrupted_schedule.assert_called_with(expected_error)

    def test_create_schedule_corrupted_pickle_error(self):
        """
        Test that any UnpicklingError that might happen when opening beat-schedule.db is caught
        """
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        s._store = MagicMock()
        s._destroy_open_corrupted_schedule = Mock()
        s._destroy_open_corrupted_schedule.return_value = MagicMock()

        # self._store['entries'] = {} will throw a pickle.UnpicklingError
        s._store.__getitem__.side_effect = pickle.UnpicklingError("test")
        # then, when _create_schedule tries to reset _store['entries'],
        # throw another error, specifically pickle.UnpicklingError
        expected_error = pickle.UnpicklingError("test")
        s._store.__setitem__.side_effect = expected_error

        s._create_schedule()
        s._destroy_open_corrupted_schedule.assert_called_with(expected_error)

    def test_create_schedule_missing_entries(self):
        """
        Test that if _create_schedule can't find the key "entries" in _store it will recreate it
        """
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        s._store = MagicMock()

        # self._store['entries'] will throw a KeyError
        s._store.__getitem__.side_effect = TypeError()

        s._create_schedule()
        s._store.__setitem__.assert_called_with("entries", {})

    def test_create_schedule_invalid_stored_crontab(self):
        # A db written before the crontab check can hold a date that never
        # occurs, which now raises ValueError when it is unpickled.
        stored = crontab(day_of_month=28, month_of_year=2)
        stored._orig_day_of_month = "30"
        pickled_entries = pickle.dumps({"invalid": stored})
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        s._store = MagicMock()
        s._store.__getitem__.side_effect = lambda key: pickle.loads(pickled_entries)

        with patch("celery.beat.warning") as warning:
            s._create_schedule()

        s._store.__setitem__.assert_called_with("entries", {})
        warning.assert_called_once()
        assert isinstance(warning.call_args[0][1], ValueError)

    def test_stored_entries_whose_schedule_class_is_gone_are_created_again(self, tmp_path, monkeypatch):
        module = ModuleType("schedules_of_the_project")
        module.Weekdays = type("Weekdays", (schedule,), {"__module__": module.__name__})
        monkeypatch.setitem(sys.modules, module.__name__, module)
        filename = str(tmp_path / "schedule")
        self.app.set_current()
        self.app.conf.beat_schedule = {"every": {"task": "t", "schedule": module.Weekdays(10, app=self.app)}}
        beat.PersistentScheduler(app=self.app, schedule_filename=filename).close()

        monkeypatch.delitem(sys.modules, module.__name__)
        self.app.conf.beat_schedule = {"every": {"task": "t", "schedule": 20}}
        scheduler = beat.PersistentScheduler(app=self.app, schedule_filename=filename)
        try:
            assert scheduler.schedule["every"].schedule.run_every == timedelta(seconds=20)
        finally:
            scheduler.close()

    def test_a_stored_crontab_runs_in_the_time_zone_of_the_app_of_beat(self, tmp_path):
        self.app.conf.timezone = "Asia/Kolkata"
        self.app.conf.beat_schedule = {"nightly": {"task": "t", "schedule": crontab(hour=3, minute=0)}}
        self.Celery("other", set_as_current=True)
        zones = []

        class Service(beat.Service):
            def start(self):
                zones.append(self.scheduler.schedule["nightly"].schedule.tz)
                self.scheduler.close()

        program = Beat(app=self.app, schedule=str(tmp_path / "schedule"), socket_timeout=None, quiet=True)
        program.Service = Service
        with patch.object(Beat, "setup_logging"), patch.object(Beat, "install_sync_handler"):
            program.start_scheduler()

        assert zones == [ZoneInfo("Asia/Kolkata")]

    def test_create_schedule_missing_entries_not_logged(self):
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        s._store = MagicMock()
        s._store.__getitem__.side_effect = KeyError("entries")

        with patch("celery.beat.warning") as warning:
            s._create_schedule()

        s._store.__setitem__.assert_called_with("entries", {})
        warning.assert_not_called()

    def test_close_closes_the_store_when_sync_raises(self):
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        s._store = Mock(name="store")
        s._store.sync.side_effect = OSError("disk full")

        with pytest.raises(OSError, match="disk full"):
            s.close()

        s._store.close.assert_called_once_with()

    def test_setup_schedule(self):
        s = create_persistent_scheduler()[0](app=self.app, schedule_filename="schedule")
        opens = s.persistence.open = Mock()
        s._remove_db = Mock()

        def effect(*args, **kwargs):
            if opens.call_count > 1:
                return s.sh
            raise OSError()

        opens.side_effect = effect
        s.setup_schedule()
        s._remove_db.assert_called_with()

        s._store = {"__version__": 1}
        s.setup_schedule()

        s._store.clear = Mock()
        op = s.persistence.open = Mock()
        op.return_value = s._store
        s._store["tz"] = "FUNKY"
        s.setup_schedule()
        op.assert_called_with(s.schedule_filename, writeback=True)
        s._store.clear.assert_called_with()
        s._store["utc_enabled"] = False
        s._store.clear = Mock()
        s.setup_schedule()
        s._store.clear.assert_called_with()

    def test_get_schedule(self):
        s = create_persistent_scheduler()[0](
            schedule_filename="schedule",
            app=self.app,
        )
        s._store = {"entries": {}}
        s.schedule = {"foo": "bar"}
        assert s.schedule == {"foo": "bar"}
        assert s._store["entries"] == s.schedule

    def test_run_all_due_tasks_after_restart(self):
        scheduler_class, shelve = create_persistent_scheduler_w_call_logging()

        shelve["tz"] = "UTC"
        shelve["utc_enabled"] = True
        shelve["__version__"] = __version__
        cur_seconds = 20

        def now_func():
            return datetime(2018, 1, 1, 1, 11, cur_seconds)

        app_schedule = {
            "first_missed": {"schedule": crontab(minute="*/10", nowfun=now_func), "task": "first_missed"},
            "second_missed": {"schedule": crontab(minute="*/1", nowfun=now_func), "task": "second_missed"},
            "non_missed": {"schedule": crontab(minute="*/13", nowfun=now_func), "task": "non_missed"},
        }
        shelve["entries"] = {
            "first_missed": beat.ScheduleEntry(
                "first_missed",
                "first_missed",
                last_run_at=now_func() - timedelta(minutes=2),
                total_run_count=10,
                app=self.app,
                schedule=app_schedule["first_missed"]["schedule"],
            ),
            "second_missed": beat.ScheduleEntry(
                "second_missed",
                "second_missed",
                last_run_at=now_func() - timedelta(minutes=2),
                total_run_count=10,
                app=self.app,
                schedule=app_schedule["second_missed"]["schedule"],
            ),
            "non_missed": beat.ScheduleEntry(
                "non_missed",
                "non_missed",
                last_run_at=now_func() - timedelta(minutes=2),
                total_run_count=10,
                app=self.app,
                schedule=app_schedule["non_missed"]["schedule"],
            ),
        }

        self.app.conf.beat_schedule = app_schedule

        scheduler = scheduler_class(self.app)

        max_iter_number = 5
        for i in range(max_iter_number):
            delay = scheduler.tick()
            if delay > 0:
                break
        assert {"first_missed", "second_missed"} == {item["task"] for item in scheduler.sent}
        # ensure next call on the beginning of next min
        assert abs(60 - cur_seconds - delay) < 1


class test_Service:
    def get_service(self):
        Scheduler, mock_shelve = create_persistent_scheduler()
        return beat.Service(app=self.app, scheduler_cls=Scheduler), mock_shelve

    def test_pickleable(self):
        s = beat.Service(app=self.app, scheduler_cls=Mock)
        assert loads(dumps(s))

    def test_start(self):
        s, sh = self.get_service()
        schedule = s.scheduler.schedule
        assert isinstance(schedule, dict)
        assert isinstance(s.scheduler, beat.Scheduler)
        scheduled = list(schedule.keys())
        for task_name in sh["entries"].keys():
            assert task_name in scheduled

        s.sync()
        assert sh.closed
        assert sh.synced
        assert s._is_stopped.is_set()
        s.sync()
        s.stop(wait=False)
        assert s._is_shutdown.is_set()
        s.stop(wait=True)
        assert s._is_shutdown.is_set()

        p = s.scheduler._store
        s.scheduler._store = None
        try:
            s.scheduler.sync()
        finally:
            s.scheduler._store = p

    def test_start_embedded_process(self):
        s, sh = self.get_service()
        s._is_shutdown.set()
        s.start(embedded_process=True)

    def test_start_thread(self):
        s, sh = self.get_service()
        s._is_shutdown.set()
        s.start(embedded_process=False)

    def test_start_tick_raises_exit_error(self):
        s, sh = self.get_service()
        s.scheduler.tick_raises_exit = True
        s.start()
        assert s._is_shutdown.is_set()

    def test_start_manages_one_tick_before_shutdown(self):
        s, sh = self.get_service()
        s.scheduler.shutdown_service = s
        s.start()
        assert s._is_shutdown.is_set()

    def test_start_releases_stop_when_the_scheduler_cannot_be_built(self):
        class BrokenScheduler:
            def __init__(self, *args, **kwargs):
                raise OSError("cannot open schedule database")

        s = beat.Service(app=self.app, scheduler_cls=BrokenScheduler)
        with pytest.raises(OSError, match="cannot open schedule database"):
            s.start()
        assert s._is_stopped.is_set()
        assert s._is_shutdown.is_set()
        s.stop(wait=True)

    def test_sync_does_not_build_a_scheduler_that_start_failed_to_build(self):
        built = []

        class BrokenScheduler:
            def __init__(self, *args, **kwargs):
                built.append(1)
                raise OSError("cannot open schedule database")

        s = beat.Service(app=self.app, scheduler_cls=BrokenScheduler)
        with pytest.raises(OSError):
            s.start()
        assert built == [1]

    def test_start_releases_stop_when_ticking_fails(self):
        s, sh = self.get_service()
        s.scheduler.tick = Mock(side_effect=RuntimeError("broker gone"))
        with pytest.raises(RuntimeError, match="broker gone"):
            s.start()
        assert s._is_stopped.is_set()
        assert sh.closed


NODENAME = "celerybeat@unit-test"


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [
        (None, f"celerybeat@{gethostname()}"),
        ("example.com", "celerybeat@example.com"),
        ("beat1@%h", f"beat1@{gethostname()}"),
    ],
)
def test_beat_nodename(hostname, expected):
    assert beat.beat_nodename(hostname) == expected


class test_BeatPidbox:
    @pytest.fixture
    def start_beat(self):
        """Run beat in a thread. Its scheduler blocks in its first tick until the beat is stopped."""
        released, ticked, stops = threading.Event(), threading.Event(), []

        class BlockingScheduler(beat.Scheduler):
            def tick(self, *args, **kwargs):
                ticked.set()
                released.wait()
                return 0.0

        def start(make_service=beat.Service):
            service = make_service(self.app, scheduler_cls=BlockingScheduler, hostname=NODENAME)
            thread = threading.Thread(target=service.start, daemon=True)
            thread.start()
            assert ticked.wait(10)

            def stop():
                service.stop()
                released.set()
                thread.join(10)
                assert not thread.is_alive()

            stops.append(stop)
            return stop

        self.app.conf.beat_enable_remote_control = True
        yield start
        for stop in stops:
            stop()

    def ping(self, timeout=0.5):
        return self.app.control.ping(destination=[NODENAME], timeout=timeout)

    def wait_for_pong(self):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if replies := self.ping(timeout=0.2):
                return replies
        pytest.fail(f"{NODENAME} did not answer ping")

    def test_answers_ping(self, start_beat):
        start_beat()
        assert self.wait_for_pong() == [{NODENAME: {"ok": "pong"}}]

    def test_ignores_commands_other_than_ping(self, start_beat):
        start_beat()
        self.wait_for_pong()
        assert self.app.control.inspect(destination=[NODENAME], timeout=0.5).active() is None

    @pytest.mark.parametrize(("max_tick_age", "answers"), [(0.001, False), (0, True)])
    def test_stops_answering_while_the_scheduler_hangs(self, start_beat, max_tick_age, answers):
        start_beat()
        hanging_since = time.monotonic()
        self.wait_for_pong()
        self.app.conf.beat_remote_control_max_tick_age = max_tick_age
        while time.monotonic() - hanging_since <= max_tick_age:
            time.sleep(0.001)
        assert bool(self.ping()) is answers

    def test_stops_answering_once_beat_stops(self, start_beat):
        stop = start_beat()
        self.wait_for_pong()
        stop()
        assert self.ping() == []

    def test_embedded_beat_leaves_remote_control_to_the_worker(self, start_beat):
        start_beat(lambda app, **kwargs: beat.EmbeddedService(app, **kwargs).service)
        assert self.ping(timeout=1.0) == []

    def test_pickled_service_keeps_remote_control(self):
        service = beat.Service(app=self.app, scheduler_cls=Mock, remote_control=True, hostname=NODENAME)
        clone = loads(dumps(service))
        assert (clone.remote_control, clone.hostname) == (True, NODENAME)

    @pytest.mark.celery(broker_url="amqp://guest:guest@127.0.0.1:1//", broker_connection_retry_on_startup=False)
    def test_gives_up_when_the_broker_is_down_and_retry_is_off(self, caplog):
        pidbox = beat.BeatPidbox(beat.Service(app=self.app, scheduler_cls=Mock, hostname=NODENAME))
        pidbox.start()
        try:
            pidbox.thread.join(10)
            assert not pidbox.thread.is_alive()
        finally:
            pidbox.stop()
        assert "could not connect to the broker" in caplog.text


class test_EmbeddedService:
    def test_start_stop_threaded(self):
        s = beat.EmbeddedService(self.app)
        from threading import Thread

        assert isinstance(s, Thread)
        assert isinstance(s.service, beat.Service)
        assert s.service.max_interval == 1
        s.service = MockService()

        s.run()
        assert s.service.started

        s.stop()
        assert s.service.stopped

    def test_sends_the_signal_of_an_embedded_beat(self):
        embedded = beat.EmbeddedService(self.app, scheduler_cls=mScheduler)
        embedded.service.stop()
        receiver = Mock()
        beat_embedded_init.connect(receiver, weak=False)
        try:
            embedded.run()
        finally:
            beat_embedded_init.disconnect(receiver)
        receiver.assert_called_once()

    def test_stop_does_not_wait_for_a_stuck_scheduler(self, monkeypatch, caplog):
        monkeypatch.setattr("celery.beat.EMBEDDED_STOP_TIMEOUT", 0.05)
        embedded = beat.EmbeddedService(self.app)
        embedded.stop()
        assert "Did not stop within 0.05 seconds" in caplog.text

    def test_rejects_the_dropped_pool_options(self):
        with pytest.raises(TypeError):
            beat.EmbeddedService(self.app, thread=True)
        with pytest.raises(TypeError):
            beat.EmbeddedService(self.app, max_interval=30)


class test_schedule:
    def test_maybe_make_aware(self):
        x = schedule(10, app=self.app)
        x.utc_enabled = True
        d = x.maybe_make_aware(datetime.now(UTC))
        assert d.tzinfo
        x.utc_enabled = False
        d2 = x.maybe_make_aware(datetime.now(UTC))
        assert d2.tzinfo

    def test_to_local(self):
        x = schedule(10, app=self.app)
        x.utc_enabled = True
        d = x.to_local(datetime.now())
        assert d.tzinfo is None
        x.utc_enabled = False
        d = x.to_local(datetime.now(UTC))
        assert d.tzinfo
