# Async Tasks

## Defining async tasks

Any task decorated with `@app.task` can be an `async def`:

```python
import asyncio
from celery import Celery

app = Celery("myapp", broker="redis://localhost:6379/0")

@app.task
async def fetch_url(url):
    import aiohttp
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            return await response.text()
```

Async tasks run directly on the asyncio event loop without any thread overhead. They can use `await`, `async with`, `async for`, and any asyncio-compatible library.

## Mixing async and sync tasks

Both async and sync tasks can coexist in the same worker:

```python
@app.task
async def async_task(x):
    await asyncio.sleep(1)
    return x * 2

@app.task
def sync_task(x):
    import time
    time.sleep(1)
    return x * 2
```

The worker automatically routes each task to the right executor:

- `async def` tasks go to loop worker threads (asyncio event loops)
- Regular `def` tasks go to sync worker threads (thread pool)

## Concurrency

Async tasks can achieve high concurrency because they don't block threads. A single loop worker can run hundreds of async tasks concurrently:

```console
# 1 loop worker with 1000 concurrent tasks
celery -A app worker --loop-workers=1 --loop-concurrency=1000
```

This is useful for I/O-bound workloads like HTTP requests or message publishing.

Async tasks that query a database need a lower number, because each running query occupies a database connection. With Django's ORM every running task can hold a connection of its own: see [Database connections](django.md#database-connections).

## Task timeouts

Timeouts work for both async and sync tasks:

```python
@app.task(soft_time_limit=30, time_limit=60)
async def long_task():
    ...
```

- Async tasks: the soft limit cancels the task at its current `await`, and the task fails with `SoftTimeLimitExceeded`. A task that catches the `CancelledError` runs on until the hard limit cancels it.
- Sync tasks: the soft limit raises `SoftTimeLimitExceeded` in the task's thread, after a blocking call such as `time.sleep` returns. The hard limit stops the task the same way and reports it as failed. A thread still blocked 2 seconds later is stuck, and the worker restarts to end it. Neither limit is raised after the task body has returned.
- Both limits count from when the task starts, not from when the worker receives it.

## Bound tasks

Bound tasks work the same as upstream Celery:

```python
@app.task(bind=True, max_retries=3)
async def retrying_task(self, url):
    try:
        return await fetch(url)
    except ConnectionError:
        await self.aretry(countdown=5)
```

Use `await self.aretry(...)` in an async task. It takes the arguments of `self.retry(...)` and raises the same exception. `self.retry()` works there too, but it blocks the event loop, and so all other tasks on it, until the state `RETRY` is stored and the message is sent. If the result backend does not answer, that takes 5 seconds.

## Hooks and signal receivers

The hooks of a task (`before_start`, `on_success`, `on_failure`, `on_retry`, `after_return`), the receivers of the signals around its body (`task_prerun`, `task_success`, `task_failure`, `task_retry`, `task_postrun`) and the error callbacks with the arguments `request, exc, traceback` can be plain functions or `async def`:

```python
from celery import Task, signals

class Notifying(Task):
    def on_failure(self, exc, task_id, args, kwargs, einfo):
        report_failure.delay(task_id)

@signals.task_prerun.connect
async def count_start(task_id, **kwargs):
    await redis.incr("started")
```

Around an async task:

- A plain hook or receiver runs in a thread, so it can block and send tasks with `delay()`. The task waits for it, and the other tasks of the loop go on.
- An `async def` hook or receiver runs on the event loop, like the task. It needs no thread, and must not block.
- They run in the same order as for a sync task. The task sees the context variables that a `task_prerun` receiver or `before_start` sets. It does not see a `threading.local`, because it runs in another thread. Keep such state in a `ContextVar`, or in a dict with the task id as key.
- An error callback always runs in a thread. An `async def` one gets an event loop of its own there.

Around a sync task, an `async def` hook or receiver runs to its end in the thread of the task, in an event loop of its own. It cannot use a connection that another loop opened.

To open and close such a resource once per loop worker, use `async def` receivers of `worker_process_init` and `worker_process_shutdown`. Both run on the event loop that later runs the async tasks.

`on_success`, `on_failure`, `on_retry` and `after_return` run after the worker has stored the outcome of the task. An error in one of them is logged and does not change the outcome.

## Many calls in one task

`task.map()` and `task.starmap()` call the task several times in one message, and `task.chunks()` does so in one message for each chunk. As in Celery, the calls of a message run one after the other, also for an async task. They share an event loop in a sync worker thread, not the loop of the loop worker. For calls that run at the same time, or that use a connection of the loop worker, send a `group`.

A `self.retry()` in one of the calls sends the rest of the message again: that call, and those that did not run yet. The results so far are kept. The hooks of the task do not run for the calls.

## Delayed and scheduled tasks

```python
from datetime import datetime, timedelta, UTC

# Countdown (seconds from now)
async_task.apply_async(args=(42,), countdown=30)

# ETA (specific time)
eta = datetime.now(tz=UTC) + timedelta(hours=1)
async_task.apply_async(args=(42,), eta=eta)
```

An `eta` or an `expires` without a time zone is read as UTC, whatever the
`timezone` setting is, as in Celery.

On Valkey and Redis a task that is due in more than 60 seconds waits in the
database, and any worker of its queue picks it up when it is due. A task that is
due sooner goes to a worker at once, which holds it until then. The transport
option `requeue_check_interval` sets this limit. Producers and workers must use
the same value.

`celery beat` sends one task by its name, so an entry of `beat_schedule` cannot
be a group, a chain or a chord. Send it from a task and schedule that task:

```python
from celery import group

@app.task
async def fetch_all():
    await group(fetch_url.s(url) for url in URLS).aapply_async()

app.conf.beat_schedule = {
    "fetch-all": {"task": fetch_all.name, "schedule": 30.0},
}
```

## Priority

A task with a higher number runs sooner. Valkey, Redis and PostgreSQL take 0 to
255 without any setup:

```python
async_task.apply_async(args=(42,), priority=9)
```

RabbitMQ ignores the priority unless the queue was declared with a maximum. Set
one for all queues, or `max_priority` of a single `Queue`:

```python
app.conf.task_queue_max_priority = 10
```

RabbitMQ refuses to change this for a queue that exists, so delete the queue
first. Quorum queues need no maximum. They know the levels 0 to 31 from RabbitMQ
4.3 on, and before that only two, normal (0 to 4) and high.

## Routing

`queue` is all that most tasks need. `exchange` names a direct exchange only
together with a `routing_key`. Without one it is ignored, as in Celery, and the
task goes to its queue:

```python
async_task.apply_async(args=(42,), queue="images")
async_task.apply_async(args=(42,), exchange="media", routing_key="image")
```
