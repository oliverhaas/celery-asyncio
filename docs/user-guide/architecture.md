# Architecture

## Worker model

The celery-asyncio worker uses a multi-threaded architecture:

```
Main thread
  |
  +-- Consumer event loop (asyncio)
  |     - Broker connection (Redis/AMQP)
  |     - Message dispatch
  |     - Timer/scheduler
  |
  +-- Loop worker threads (N)
  |     - Each runs its own asyncio event loop
  |     - Async tasks dispatched here
  |     - Semaphore limits concurrency per thread
  |
  +-- Sync worker threads (M)
        - ThreadPoolExecutor
        - Sync tasks dispatched here
```

### Main thread

Owns the broker connection and runs the consumer event loop. Messages are received here and dispatched to the appropriate worker thread based on whether the task is async or sync.

### Loop workers

Each loop worker runs its own asyncio event loop. Async tasks (`async def`) are scheduled directly on these loops. A semaphore controls how many tasks can run concurrently per loop worker.

The number of loop workers and per-worker concurrency are configurable:

```console
# 2 loop workers, 500 concurrent tasks each = 1000 total
celery -A app worker --loop-workers=2 --loop-concurrency=500
```

### Sync workers

Synchronous tasks run in a `ThreadPoolExecutor`. The number of sync worker threads is configurable:

```console
celery -A app worker --sync-workers=4
```

### Python 3.14t free-threading

With Python 3.14t (free-threaded build), all threads run with true parallelism since the GIL is disabled. This means sync tasks in the thread pool actually execute in parallel, not just concurrently.

## Consumer loop

The consumer loop in the main thread:

1. Drains the timer heap (fires scheduled entries like ETA/countdown tasks)
2. Blocks on `drain_events()` until a message arrives or timeout
3. Batch-drains remaining messages non-blocking to fill the concurrency pipeline
4. Checks restart conditions (max tasks, max memory, stuck threads)

## Bootsteps

The worker startup/shutdown sequence uses async bootsteps. The `start()` and `stop()` methods of a `StartStopStep` are coroutines:

```python
from celery import bootsteps

class MyStep(bootsteps.StartStopStep):
    async def start(self, parent):
        ...

    async def stop(self, parent):
        ...

app.steps["worker"].add(MyStep)
```

A plain `bootsteps.Step` has only `create()`, which runs when the worker is made.

A `ConsumerStep` consumes messages of its own in the worker:

```python
class AuditStep(bootsteps.ConsumerStep):
    def get_consumers(self, channel):
        return [
            kombu.Consumer(
                channel, queues=[kombu.Queue("audit")], callbacks=[self.on_message], accept=["json"], prefetch_count=10
            )
        ]

    async def on_message(self, body, message):
        ...
        await message.ack()

app.steps["consumer"].add(AuditStep)
```

The step has a channel of its own, which the worker reads beside the consumer loop. A callback that waits holds up its own step and not the tasks. An error in it is logged, and the message stays unacknowledged until the worker stops or reconnects. Callbacks run on the worker's event loop, so they must not block. `message.ack()`, `reject()` and `requeue()` are coroutines. A plain function, as in classic Celery, can call them without `await`: they run when it returns. An `async def` callback has to await them. Set `prefetch_count` to limit how many unacknowledged messages the step holds.

A worker that stops or reconnects cancels a running callback and waits until it has ended. On RabbitMQ it cancels at once. On Valkey and Redis it first gives the callback time to finish: about 12 seconds when the worker stops, longer than the 10 seconds Docker gives a container, and `broker_connection_timeout` (4 seconds by default) when it reconnects.

## Shutdown and restart

- **Signals and remote control**: `SIGTERM` and the first `SIGINT` start a warm shutdown. So do `app.control.shutdown()` and `celery control shutdown`, which answer as soon as the worker has been told to stop. `SIGQUIT` or a second `SIGINT` starts a cold one, and so does `SIGTERM` with `REMAP_SIGTERM=SIGQUIT`. When a cold shutdown hangs, two more `SIGINT` end the worker at once, without waiting for any task or thread. `SIGHUP` restarts a worker detached from its terminal, after a warm shutdown.
- **Warm shutdown**: the worker stops consuming and drops the prefetched tasks that have not started, leaving their messages for the broker to redeliver. It then waits until the running tasks are done, without a limit, as in classic Celery. Set `worker_warm_shutdown_timeout` to a few seconds less than what your supervisor waits before it kills the worker, such as the 10 seconds of Docker or the 30 of Kubernetes. The async tasks still running after that time are cancelled as a cold shutdown cancels them, so an `acks_late` task goes back to the queue at once. Sync tasks are left to finish.
- **Cold shutdown**: the worker drops the prefetched tasks as a warm shutdown does, and cancels the running tasks, sync ones as far as their thread can be stopped. With `worker_soft_shutdown_timeout` it first gives them that many seconds to finish, and stops as soon as they have. `worker_enable_soft_shutdown_on_idle` makes it wait out the time in any case. One more `SIGQUIT` or `SIGINT` ends the wait. An `acks_late` task is left unacknowledged for the broker to redeliver. Any other task was acknowledged when it started and does not run again, so it is stored as `FAILURE` with `WorkerLostError`, and its errbacks and chord run as for any failure. A task whose body has returned is left to report its result.
- **A silent broker**: a shutdown waits 5 seconds for a RabbitMQ that does not answer, then ends without it, about 2 seconds later. The broker redelivers what was not acknowledged once it notices that the connection is gone. Redis and PostgreSQL have no such limit, because an acknowledgement there needs an answer: an idle worker takes about a minute to stop on a silent Redis, and more than two on a silent PostgreSQL.
- **Async cleanup**: a cancelled async task gets half a second after the pool begins to stop to finish its cleanup, such as a `finally:` block. A cleanup still running then is cancelled too. The task stays reported as cancelled, or as revoked after `revoke(terminate=True)`, whatever its body returns or raises after that. A blocking call that a cancelled task left in a thread, such as `asyncio.to_thread`, cannot be stopped: the worker waits 2 seconds for it, and the exit then ends it.
- **Sync tasks**: a cold shutdown and `revoke(terminate=True)` stop a sync task by raising an exception in its thread, only while the task body runs. Python code stops immediately. A call blocked in C code, such as `time.sleep` or a socket read, sees the exception when it returns, and the worker waits for that before it closes the broker connection, as it waits for the sync tasks a warm shutdown leaves to finish. The exception can arrive between any two steps of the code, also in a `finally` block or while the task holds a lock, so a cleanup can end halfway. A lock that this leaves held is released when it is one of `logging`, or a `threading.RLock` that the interrupted function itself uses, as a variable or as an attribute of one. If the task catches the soft time limit and then returns normally, only those of `logging` are. Any other lock can stay held, for every later task that uses it: a plain `threading.Lock`, which has no owner, the one in a `queue.Queue`, or one that `before_start` took, as `after_return` does not run for a terminated task. Prefer a warm shutdown for tasks that must not leave a half-done state.
- **Draining**: `worker_max_tasks_per_child`, `worker_max_memory_per_child` or a stuck thread makes the worker stop consuming and finish the tasks it already holds, prefetched ones included. The tasks that wait for their `rate_limit` go back to the queue. When every sync thread is stuck, a task that has not started cannot start, so the worker finishes only the started ones and leaves the others for the broker to redeliver. It then runs its exit handlers, which save the `--statedb` file, and restarts itself with `os.execv`, with the command line and in the folder it was started with. The new process keeps its process id, does not empty the queues again for `--purge`, and still knows which tasks were revoked. Rate limits, time limits and queues changed by remote control go back to the configured ones. A worker told to stop before its drain is over stops without a restart. A worker that runs in a thread or in a child process of another program, such as the one of a test, ignores these limits, because the restart would start that program again.
- **Hard time limit**: an async task is cancelled, and a sync task is stopped as above. Either is reported as failed, unless `task_acks_late` with `task_acks_on_timeout` off puts it back into the queue, see [Acknowledgement](configuration.md#acknowledgement). A sync task's thread still running 2 seconds later counts as stuck. Neither the restart that follows nor a shutdown waits for that thread, which the exec or the exit ends.
