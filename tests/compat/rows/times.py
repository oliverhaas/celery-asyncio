"""When a schedule is due, what celery beat does with its entries, and how times are read."""

import pickle
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from zoneinfo import ZoneInfo

from celery import beat, schedules
from celery.schedules import crontab, schedule
from celery.utils import time as times

from . import make_app, outcome_of, row, with_app
from .messages import NOW, brief_messages, sent_messages
from .settings import add, register

CRONTAB = "celery.schedules.crontab"
SCHEDULE = "celery.schedules.schedule"
BASE = "celery.schedules.BaseSchedule"
ENTRY = "celery.beat.ScheduleEntry"
SCHEDULER = "celery.beat.Scheduler"

CRONTABS = {
    "no argument": {},
    "minute": {"minute": "*/15"},
    "minute, a number": {"minute": 30},
    "minute, a list": {"minute": "0,20,40-42"},
    "minute, a set": {"minute": {1, 2}},
    "minute, a range with steps": {"minute": "10-30/10"},
    "minute, too large": {"minute": 60},
    "minute, None": {"minute": None},
    "minute, two ranges in one": {"minute": "10-20-30"},
    "minute, spaces around the steps": {"minute": "1-5 / 2"},
    "hour": {"minute": 0, "hour": "3,17,22"},
    "hour, */3 and a range": {"minute": 0, "hour": "*/3,8-17"},
    "hour, not a number": {"hour": "noon"},
    "day_of_week": {"minute": 0, "hour": 0, "day_of_week": "sunday"},
    "day_of_week, short": {"minute": 0, "hour": 0, "day_of_week": "mon-fri"},
    "day_of_week, upper case": {"minute": 0, "hour": 0, "day_of_week": "Mon,WED"},
    "day_of_week, with a space": {"minute": 0, "hour": 0, "day_of_week": "mon, wed"},
    "day_of_week, a number": {"minute": 0, "hour": 0, "day_of_week": 6},
    "day_of_week, 7": {"minute": 0, "hour": 0, "day_of_week": "7"},
    "day_of_week, over the weekend": {"minute": 0, "hour": 0, "day_of_week": "fri-mon"},
    "day_of_week, not a day": {"day_of_week": "someday"},
    "day_of_month": {"minute": 0, "hour": 0, "day_of_month": "1-7,15"},
    "day_of_month, 31": {"minute": 0, "hour": 0, "day_of_month": 31},
    "day_of_month, 0": {"day_of_month": 0},
    "month_of_year": {"minute": 0, "hour": 0, "day_of_month": 1, "month_of_year": "*/3"},
    "month_of_year, a name": {"minute": 0, "hour": 0, "day_of_month": 1, "month_of_year": "march"},
    "month_of_year, 13": {"month_of_year": 13},
    "29 february": {"minute": 0, "hour": 0, "day_of_month": 29, "month_of_year": 2},
    "month_of_year and day_of_week": {"minute": 0, "hour": 0, "day_of_week": "mon", "month_of_year": "6"},
}


def at(now, **conf):
    """Return the options that stop the clock of a schedule."""
    return {"nowfun": lambda: now, "app": make_app(**conf)}


def next_runs(options, start, count=3, **conf):
    """Return the times at which a crontab is due after ``start``."""
    runs = []
    for _ in range(count):
        start += crontab(**options, **at(start, **conf)).remaining_estimate(start)
        runs.append(start.isoformat())
    return runs


@row("crontab", about=[CRONTAB])
def crontabs():
    def described(options):
        made = crontab(**options)
        return {
            "hour": sorted(made.hour) if len(made.hour) < 24 else "every",
            "minute": sorted(made.minute) if len(made.minute) < 60 else "every",
            "day_of_week": sorted(made.day_of_week),
            "day_of_month": sorted(made.day_of_month) if len(made.day_of_month) < 31 else "every",
            "month_of_year": sorted(made.month_of_year),
            "repr": repr(made),
            "next runs": next_runs(options, NOW),
        }

    return {case: outcome_of(described, options) for case, options in CRONTABS.items()}


@row("crontab, what it can do", about=[CRONTAB, BASE])
def methods_of_crontab():
    noon = datetime(2031, 1, 2, 12, tzinfo=UTC)
    daily = crontab(minute=0, hour=12, **at(noon + timedelta(seconds=5)))

    def is_due(last, now, **conf):
        due = crontab(minute=0, hour=12, **at(now, **conf)).is_due(last)
        return [due.is_due, due.next]

    return {
        "is_due": {
            "one second late": is_due(noon - timedelta(days=1), noon + timedelta(seconds=1)),
            "ran already": is_due(noon, noon + timedelta(seconds=1)),
            "one second early": is_due(noon - timedelta(days=1), noon - timedelta(seconds=1)),
            "two days late": is_due(noon - timedelta(days=2), noon + timedelta(hours=1)),
            "deadline": is_due(noon - timedelta(days=1), noon + timedelta(hours=1), beat_cron_starting_deadline=60),
        },
        "remaining_delta": [str(part) for part in daily.remaining_delta(noon)],
        "remaining_estimate": str(daily.remaining_estimate(noon)),
        "from_string": repr(crontab.from_string("0 12 * * mon")),
        "from_string, wrong": outcome_of(crontab.from_string, "0 12"),
        "equality": [daily == crontab(minute=0, hour=12), daily == crontab(minute=1, hour=12), daily == "0 12 * * *"],
        "pickled": pickle.loads(pickle.dumps(crontab(minute=0, hour=12))) == daily,
        "now": str(daily.now()),
        "nowfun": daily.nowfun() == daily.now(),
        "utc_enabled": daily.utc_enabled,
        "tz": str(daily.tz),
        "to_local": str(daily.to_local(noon)),
        "maybe_make_aware": str(daily.maybe_make_aware(datetime(2031, 1, 2))),
        "app": type(daily.app).__name__,
    }


@row("crontab, summer and winter time")
def crontab_and_summer_time():
    zone = ZoneInfo("Europe/Berlin")
    starts = {"spring": datetime(2031, 3, 29, 0, tzinfo=zone), "autumn": datetime(2031, 10, 25, 0, tzinfo=zone)}
    specs = {"02:30": {"minute": 30, "hour": 2}, "every two hours": {"minute": 0, "hour": "*/2"}}
    return {
        f"{season}, {case}": next_runs(options, start, 14 if "every" in case else 3, timezone="Europe/Berlin")
        for season, start in starts.items()
        for case, options in specs.items()
    }


@row("schedule", about=[SCHEDULE, BASE])
def interval_schedules():
    def program(app):
        every = schedule(run_every=30, relative=False, nowfun=lambda: NOW, app=app)
        relative = schedule(timedelta(hours=1), relative=True, nowfun=lambda: NOW, app=app)
        return {
            "run_every": [str(every.run_every), str(relative.run_every)],
            "relative": [every.relative, relative.relative],
            "seconds": every.seconds,
            "human_seconds": [every.human_seconds, relative.human_seconds],
            "remaining_estimate": [
                str(one.remaining_estimate(NOW - timedelta(seconds=20))) for one in (every, relative)
            ],
            "is_due": {
                f"{ago} seconds ago": tuple(every.is_due(NOW - timedelta(seconds=ago))) for ago in (0, 20, 30, 100)
            },
            "is_due, relative": tuple(relative.is_due(NOW - timedelta(minutes=10))),
            "equality": [every == schedule(30), every == schedule(31), every == 30],
            "repr": [repr(every), repr(relative)],
            "pickled": pickle.loads(pickle.dumps(schedule(30))) == schedule(30),
            "maybe_schedule": [
                repr(schedules.maybe_schedule(value, app=app)) for value in (30, 1.5, timedelta(minutes=1), every)
            ],
            "BaseSchedule": outcome_of(schedules.BaseSchedule(app=app).is_due, NOW),
        }

    return {"a schedule": with_app(program)}


@row("an entry of the schedule", about=[ENTRY])
def schedule_entries():
    def program(app):
        def entry(**options):
            given = {"name": "a", "task": "tasks.add", "schedule": 30, "args": (1,), "kwargs": {"y": 2}}
            return beat.ScheduleEntry(**{**given, "last_run_at": NOW, "app": app, **options})

        one = entry(options={"queue": "other"}, total_run_count=4)
        following = next(one)
        changed = entry()
        changed.update(entry(schedule=60, args=(3,), last_run_at=None))
        app.now = lambda: NOW
        return {
            **{name: getattr(one, name) for name in ("name", "task", "args", "kwargs", "options", "total_run_count")},
            "schedule": repr(one.schedule),
            "last_run_at": str(one.last_run_at),
            "default_now": str(one.default_now()),
            "next": [following.total_run_count, following.last_run_at > NOW - timedelta(days=9999), following.name],
            "is_due": entry(last_run_at=datetime.now(UTC) - timedelta(seconds=31)).is_due().is_due,
            "update": [repr(changed.schedule), changed.args, str(changed.last_run_at)],
            "editable_fields_equal": [
                entry().editable_fields_equal(other)
                for other in (entry(), entry(total_run_count=9), entry(args=()), entry(options={"queue": "x"}))
            ],
            "equality": [entry() == entry(), entry() == entry(schedule=1)],
            "repr": repr(one),
            "items": dict(one)["task"],
            "pickled": pickle.loads(pickle.dumps(entry(app=None))).name,
            "app": one.app is app,
        }

    return {"an entry": with_app(program)}


@row("celery beat, the scheduler", about=[SCHEDULER])
def schedulers():
    def program(app):
        register(app, add)
        entries = {
            "due": {"task": "tasks.add", "schedule": 30, "args": (1,), "kwargs": {"y": 2}, "options": {"queue": "q"}},
            "crontab": {"task": "tasks.add", "schedule": crontab(minute=0, hour=12)},
            "lazy": {"task": "tasks.unknown", "schedule": 50, "args": (beat.BeatLazyFunc(lambda x: x + 1, 4),)},
        }
        long_ago = datetime.now(UTC) - timedelta(hours=1)
        scheduler = beat.Scheduler(app, schedule={}, max_interval=77)
        scheduler.update_from_dict({name: dict(entry) for name, entry in entries.items()})
        for name in ("due", "lazy"):
            scheduler.schedule[name].last_run_at = long_ago
        syncs = []
        scheduler.sync = lambda: syncs.append("sync")
        with sent_messages(at=NOW) as sent:
            waits = [scheduler.tick() for _ in range(3)]
            message = brief_messages(sorted(sent, key=lambda message: message.headers["argsrepr"]))
            sent.clear()
            result = scheduler.apply_async(scheduler.schedule["due"], advance=False)
            scheduler.send_task("tasks.other", (7,), queue="other")
            scheduler.apply_entry(scheduler.schedule["due"], producer=scheduler.producer)
        scheduler.add(name="added", task="tasks.add", schedule=5)
        merged = beat.Scheduler(app, schedule={}, lazy=True)
        merged.update_from_dict(entries)
        merged.merge_inplace({"crontab": entries["crontab"], "new": entries["due"]})
        return {
            "tick": [wait if wait == 0 else "waits" if wait < 77 else "max_interval" for wait in waits],
            "tick, populate_heap": message,
            "apply_async": type(result).__name__,
            "send_task, apply_entry": brief_messages(sent),
            "total_run_count": {name: entry.total_run_count for name, entry in scheduler.schedule.items()},
            "schedule, update_from_dict": sorted(scheduler.schedule),
            "get_schedule, set_schedule": [scheduler.get_schedule() is scheduler.schedule, replaced(app)],
            "setup_schedule": beat.Scheduler(app, schedule={}, lazy=True).setup_schedule(),
            "Producer": scheduler.Producer.__name__,
            "connection": type(scheduler.connection).__name__,
            "producer": type(scheduler.producer).__name__,
            "data": sorted(scheduler.data),
            "add": repr(scheduler.schedule["added"].schedule),
            "merge_inplace": sorted(merged.schedule),
            "reserve": scheduler.reserve(scheduler.schedule["due"]).total_run_count,
            "is_due": scheduler.is_due(scheduler.schedule["due"]).is_due,
            "schedules_equal": [
                scheduler.schedules_equal({"a": 1}, {"a": 1}),
                scheduler.schedules_equal({"a": 1}, {"a": 2}),
                scheduler.schedules_equal({"a": 1}, {}),
            ],
            "adjust": [scheduler.adjust(5), scheduler.adjust(0)],
            "max_interval": scheduler.max_interval,
            "should_sync": bool(scheduler.should_sync()),
            "sync_every": scheduler.sync_every,
            "sync_every_tasks": scheduler.sync_every_tasks,
            "close, sync": [scheduler.close(), syncs],
            "info": scheduler.info,
            "Entry": scheduler.Entry.__name__,
            "app": scheduler.app is app,
            "logger": scheduler.logger.name,
            "old_schedulers": scheduler.old_schedulers is not None,
        }

    def default_entries(app):
        scheduler = beat.Scheduler(app, schedule={}, lazy=True)
        scheduler.install_default_entries(scheduler.data)
        return scheduler.data

    def replaced(app):
        scheduler = beat.Scheduler(app, schedule={}, lazy=True)
        scheduler.set_schedule({"a": 1})
        return scheduler.schedule

    def syncs_after(app):
        """Return after how many tasks the scheduler writes its state."""
        syncs, scheduler = [], beat.Scheduler(app, schedule={})
        scheduler.sync = lambda: syncs.append(tasks)
        scheduler._last_sync = beat.time.monotonic()
        with sent_messages():
            for tasks in range(1, 6):
                scheduler.apply_async(scheduler.Entry(name="a", task="tasks.add", schedule=1, app=app), advance=False)
        return syncs

    return {
        "a scheduler": with_app(program),
        "install_default_entries": with_app(
            lambda app: {
                name: [entry.task, repr(entry.schedule), entry.options] for name, entry in default_entries(app).items()
            },
            result_backend="file:///tmp",
        ),
        "tasks until it writes, not set": with_app(syncs_after),
        "tasks until it writes, 2": with_app(syncs_after, beat_sync_every=2),
        "tasks until it writes, 1": with_app(syncs_after, beat_sync_every=1),
    }


@row("adding periodic tasks", about=["celery.app.base.Celery"])
def periodic_tasks():
    def program(app):
        task = register(app, add)
        names = [
            app.add_periodic_task(30, task.s(1), name="own name", queue="q"),
            app.add_periodic_task(crontab(minute=0), task.s(1, y=2)),
        ]
        entries = {
            name: [entry["task"], repr(entry["schedule"]), entry["args"], entry["kwargs"], entry["options"]]
            for name, entry in app.conf.beat_schedule.items()
        }
        return {"add_periodic_task": names, "beat_schedule": entries}

    def on_configure(app):
        calls = []
        for name in ("on_configure", "on_after_configure", "on_after_finalize"):
            getattr(app, name).connect(lambda name=name, **_: calls.append(name), weak=False)
        configured = [app.configured, bool(app.conf.broker_url), app.configured]
        app.finalize()
        app.tasks
        return {"on_configure, on_after_configure, on_after_finalize, finalize": calls, "configured": configured}

    return {"add_periodic_task": with_app(program), "signals of the app": with_app(on_configure)}


@row("times and durations")
def helpers_for_times():
    berlin, naive = ZoneInfo("Europe/Berlin"), datetime(2031, 7, 2, 3, 4, 5)
    calls = {
        "rate": [(times.rate, value) for value in ("10/s", "10/m", "10/h", "3", 5, 2.5, None, 0, "many")],
        "humanize_seconds": [
            (times.humanize_seconds, value) for value in (0, 0.5, 1, 65, 3600, 3725, 90000, 200000.5, -5)
        ]
        + [(times.humanize_seconds, 65, "in "), (times.humanize_seconds, 0.123456, "", "", "now", True)],
        "weekday": [(times.weekday, value) for value in ("mon", "Sunday", "SAT", "x")],
        "yearmonth": [(times.yearmonth, value) for value in ("jan", "December", "x")],
        "maybe_timedelta": [(times.maybe_timedelta, value) for value in (30, 1.5, timedelta(1), None)],
        "delta_resolution": [
            (times.delta_resolution, naive, delta)
            for delta in (timedelta(days=1), timedelta(hours=2), timedelta(seconds=9))
        ],
        "remaining": [
            (times.remaining, NOW, timedelta(seconds=30), NOW + timedelta(seconds=10)),
            (times.remaining, NOW, timedelta(seconds=30), NOW + timedelta(seconds=50)),
            (times.remaining, NOW, timedelta(hours=2), NOW + timedelta(minutes=9), True),
        ],
        "is_naive": [(times.is_naive, value) for value in (naive, NOW)],
        "make_aware": [(times.make_aware, naive, zone) for zone in (UTC, berlin)],
        "maybe_make_aware": [(times.maybe_make_aware, value, berlin) for value in (naive, NOW)],
        "localize": [(times.localize, NOW, zone) for zone in (berlin, timezone(timedelta(hours=2)))],
        "to_utc": [(times.to_utc, value) for value in (naive, NOW.astimezone(berlin))],
        "utcoffset": [(times.utcoffset,)],
        "adjust_timestamp": [(partial(times.adjust_timestamp, here=lambda: 1), 100, 2)],
        "add_seconds_to_datetime": [(times.add_seconds_to_datetime, NOW, 5)],
        "subtract_datetimes": [(times.subtract_datetimes, NOW, NOW - timedelta(1))],
        "get_exponential_backoff_interval": [
            (times.get_exponential_backoff_interval, factor, retries, 600)
            for factor, retries in ((1, 0), (1, 5), (3, 2), (1, 20))
        ],
        "get_timezone": [(times.timezone.get_timezone, zone) for zone in ("Europe/Berlin", UTC)],
        "ffwd": [
            (NOW.__add__, times.ffwd(**options))
            for options in ({"hour": 1}, {"day": 31, "month": 2}, {"weeks": 1, "weekday": 0}, {"hour": 5, "minute": 0})
        ],
        "maybe_iso8601": [
            (times.maybe_iso8601, value)
            for value in ("2031-01-02T03:04:05Z", "2031-01-02T03:04:05.5+02:00", "2031-01-02", "x", naive, None)
        ],
    }
    return {
        name: {
            ", ".join(map(str, arguments)) if name != "ffwd" else repr(arguments[0]): str(outcome_of(func, *arguments))
            for func, *arguments in tried
        }
        for name, tried in calls.items()
    }
