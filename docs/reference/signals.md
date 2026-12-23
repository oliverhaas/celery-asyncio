# Signals

Celery uses signals to allow decoupled applications to receive
notifications when actions occur elsewhere.

## Task signals

A `task_prerun` receiver can stop the task: when it raises `Ignore`, `Reject` or
`Retry`, the body does not run, and the task ends as if the body had raised it.
A `task.retry()` there fails the task when it has no retries left. Any other
error is logged, and the task runs.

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
not send them.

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
