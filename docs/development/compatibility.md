# Compatibility Tests

`tests/compat/` compares this package with a release of Celery. The Celery side
is recorded from the real packages and stored in `tests/compat/recorded/`, so
the tests need no broker, no network and no second installation. They are part
of the normal unit test run and take about 20 seconds:

```console
uv run pytest --no-cov tests/compat
```

| What is compared | Recorded in |
|---|---|
| Public names, `__all__`, signatures, defaults, base classes, members, exceptions and signal arguments of `celery` and `kombu`, and which calls can return a coroutine | `api.json` |
| Settings with their default, type and old names | `settings.json` |
| Commands with their options | `commands.json` |
| What settings, options, signals, tasks, canvas, results, remote control, events, schedules and messages do | `behaviour.json` |

A name is public if its module lists it in `__all__`, or defines it without a
leading underscore. In a module without `__all__`, the names that it imports
from `celery` and `kombu` count too.

## When a test fails

**Something differs from Celery and is not listed.** The message shows each
difference as one line, for example:

```text
celery.app.task.Task.apply_async: parameter link_error renamed to on_error
```

If you did not mean it, repair the code. If you did, add that exact line to an
entry in `tests/compat/known_differences.toml` and tell the users in the
[migration guide](../getting-started/migration.md). Where the message also shows
a line that is listed so far, replace that one. If many tests fail, start with
those of `test_api.py`: one missing setting can stop every test that needs a
worker.

**A listed difference no longer exists.** Remove the lines that the message
shows. Remove the entry when it has no lines left.

**Nothing tests what a new setting, option, signal or method does.** If only
this package has it, there is nothing to compare: write a test in
`tests/compat/test_only_here.py`, with the name of the setting, option or event
as its parameter `name`. If Celery has it too, write a row, see below.

**A row has not been recorded yet.** Record again, see the end of this page.

Never edit the files in `recorded/` by hand.

## Known differences

`known_differences.toml` has one entry per cause, not one per symptom:

```toml
[[difference]]
cause = "A short sentence that names the cause"
kind = "deliberate"
reason = "Why it differs."
docs = "getting-started/migration.md#What changed"
api = '''
kombu.entity.Queue.{bind,declare,delete}: became async
'''
```

| `kind` | Meaning |
|---|---|
| `deliberate` | We want the difference. `docs` names the page and the heading that tell the users. In the changelog, take the heading of a release: all others can come again. |
| `bug` | Lost by accident, to be repaired. |
| `undecided` | Only the maintainer can say. |

The differences are in the keys `api`, `settings`, `commands` and `behaviour`,
one per line. Names that share the rest of a line can be put together in
braces. A line that starts with a space continues the line before.

## Rows

A row is a small program that runs on Celery and on this package and returns
what it saw. Most settings need only a probe and the values to try. The probe
gets an app without the setting, and then one app for each value:

```python
@effect("message", task_default_priority=[0, 7])
def priority_of_messages(app):
    return vars(publish(app)).get("priority")
```

Everything else uses `@row` and returns `{case: outcome}` itself. After the
title come the settings, signals or options that the row covers, and `about`
names the classes and functions whose members or parameters it covers:

```python
@row("an entry of the schedule", about=["celery.beat.ScheduleEntry"])
```

Inside a row, `with_app` runs a program with a new app and lets errors through,
so that a mistake cannot hide what the rest of the program would show.
`attempt` is for a single call that can fail, and returns `raises KeyError`.

A name does not count because the row claims it. The recorded outcomes have to
show it:

| Name | Covered if |
|---|---|
| Setting or option | the outcome with a value differs from the one of the case "not set" or "not given" |
| Command | one of its cases works |
| Signal or event | it is a key in the outcome |
| Member or parameter of what `about` names | it is a key in the outcome; `is_due, too late` counts for `is_due` |

Rows are in `tests/compat/rows/`. They have to run on both versions, and their
outcomes must not depend on time, order or the computer.
`tests/compat/computer.py` hides what does: the name of the computer, the time
zone, the variables of the shell and whether the user is root. After adding or
changing a row, record again.

The tests describe this package in a new process (`tests/compat/fresh.py`), so a
breakpoint in a row does not stop there. Call the row instead:

```console
uv run python -c "from tests.compat import rows; print(rows.load()['signal of a heartbeat'].outcomes())"
```

Every setting, signal, event, command, option and measured member has a row, or
a line with a reason in `tests/compat/not_covered_yet.toml`. That list may only
get shorter. `test_completeness.py` says which classes are measured.

## Fuzzing

The rows only show what somebody thought of. `tests/compat/fuzz/` makes up
random programs, runs each on both versions and reports what differs. It is not
part of the test run. Start it before a release, and after changes to messages,
canvas or serializers:

```console
uv run --with hypothesis python -m tests.compat.fuzz messages --seed 1
```

`uv` starts the classic Celery in an environment of its own, as for the
recording below. Nothing needs a broker or a worker.

| Area | What a program does |
|---|---|
| `messages` | sends one task with random queues, routes, settings and options |
| `canvas` | combines tasks to chains, groups and chords, changes them, then sends them or runs them eagerly |
| `serialization` | writes a value and a result, which both versions then read |

Without an area, all of them run. `--seconds` is the time for each area,
`--seed` repeats a run, and `--classic "path/to/python"` takes an environment
that has Celery already.

Each new difference comes with the smallest program that shows it:

```text
messages: *.priority: None -> int
  case     {'settings': {'task_default_priority': 0}, …, 'how': 'send_task'}
  where    (0, 'priority')
  classic  None
  ours     0
```

First run that program by hand on both versions. Then repair the code, and add a
row if no row would have shown it. If the difference is meant to be, or is a bug
of Celery, add its cause to `tests/compat/fuzz/known.py`, so that the next run
finds what is behind it:

```python
@known("messages", "task_default_priority is also for send_task()")
def _(case, path, classic, ours):
    default = case["settings"].get("task_default_priority")
    return path[-1:] == ("priority",) and case["how"].startswith("send_task") and classic is None and ours == default
```

Look at as much as possible there: whatever the function returns true for is
never shown again. Do not add bugs that are still open.

## Recording again

After a new release of Celery, put its version into this command. It runs in an
environment of its own, takes one to three minutes and rewrites the files in
`recorded/`:

```console
uv run --isolated --no-project --python 3.14 \
    --with 'celery[django,msgpack,pytest,redis,sqlalchemy,tblib,yaml]==5.7.0' \
    python tests/compat/record.py
```

The extras are there because some modules cannot be imported without them. The
files have one entry per line, so `git diff` shows what the release changed.
Then run the tests. Each difference that is new needs a repair or an entry.
