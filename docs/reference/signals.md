# Signals

Celery uses signals to allow decoupled applications to receive
notifications when actions occur elsewhere.

A receiver can be a plain function or an `async def`. The code that sends a
signal waits for both, and in an async program so does its event loop.

A plain receiver can call `delay()` and the other sync methods there, for
example one of `after_task_publish` when the program awaits `adelay()`. The loop
then stands still until the task is sent, for a minute or more when the broker
does not answer. To avoid that, `await other.adelay()` in the program before the
call that sends the signal, or let the receiver start an asyncio task for it,
with `asyncio.create_task(other.adelay())`.

An `async def` receiver uses `await other.adelay()`. It runs to its end in an
event loop of its own, in another thread if the thread of the sender runs a loop.
It cannot use a connection that another loop opened.

The signals around the body of an async task do not stop its event loop:
`task_prerun`, `task_success`, `task_failure`, `task_retry` and `task_postrun`.
See [Hooks and signal receivers](../user-guide/async-tasks.md#hooks-and-signal-receivers).

A signal of your own has a method for each case. `signal.send()` works as
described above. `await signal.asend()` awaits the `async def` receivers on the
running loop and calls the others in a thread, so it does not stop the loop.

## Task signals

A `task_prerun` receiver can stop the task: when it raises `Ignore`, `Reject` or
`Retry`, the body does not run, and the task ends as if the body had raised it.
A `task.retry()` there fails the task when it has no retries left. Any other
error is logged, and the task runs.

The receivers of `before_task_publish` and `after_task_publish` run in the
thread that sends the task, so `delay()` in a request or in a sync task gives
them its database transaction and its thread locals. They run once for each
task, however often the publish is retried, and `after_task_publish` runs when
the broker has the message. With `adelay()` and the other async forms they run
on the event loop, which waits for them.

::: celery.signals
    options:
      members:
        - before_task_publish
        - after_task_publish
        - task_received
        - task_prerun
        - task_postrun
        - task_success
        - task_failure
        - task_retry
        - task_revoked
        - task_rejected
        - task_unknown
        - task_internal_error
      show_root_heading: false

## Worker signals

`worker_process_init` and `worker_process_shutdown` are sent once for each loop
worker (`worker_loop_workers`), in its thread. The threads of the sync tasks do
not send them. An `async def` receiver runs on the event loop that also runs the
async tasks, so it can open and close a connection that they share.

The receivers of `celeryd_init` and `worker_init` run before the worker starts
its event loop.

The receivers of the others run in the main thread, on the event loop, and so do
those of `task_received`, `task_unknown`, `task_rejected` and the `task_revoked`
of a task that has not started. They can call `delay()` and the other sync
methods, and the loop waits for them: a receiver that takes long holds up
everything else in the worker. `asyncio.run()` and the sync ORM of Django refuse
to work next to a running loop, so use an `async def` receiver, or do that in a
task which the receiver sends.

::: celery.signals
    options:
      members:
        - worker_init
        - worker_ready
        - worker_shutdown
        - worker_shutting_down
        - worker_process_init
        - worker_process_shutdown
        - celeryd_init
        - celeryd_after_setup
      show_root_heading: false

## Beat signals

::: celery.signals
    options:
      members:
        - beat_init
        - beat_embedded_init
        - heartbeat_sent
      show_root_heading: false

## Logging signals

::: celery.signals
    options:
      members:
        - setup_logging
        - after_setup_logger
        - after_setup_task_logger
      show_root_heading: false
