# Migration Guide

How to migrate from upstream Celery to celery-asyncio.

!!! warning "Alpha software"

    celery-asyncio is in alpha. APIs may change between releases.
    This guide covers the current state of the project.

!!! warning "Priorities on Valkey/Redis are the other way round"

    A higher number means a higher priority here, as on RabbitMQ. In Celery, 0
    comes first on Redis. A task without a priority counts as 0, so it now comes
    last. Swap the numbers of your tasks when you move from Celery on Redis.

## What changed

celery-asyncio is a ground-up asyncio rewrite. The worker, transport layer,
and concurrency model are completely different from upstream Celery.

| Area | Upstream Celery | celery-asyncio |
|------|----------------|----------------|
| Python | 3.8+ | 3.14+ only |
| Concurrency | prefork, eventlet, gevent, threads | asyncio + threads |
| Messaging | kombu (sync) | kombu (asyncio, bundled) |
| Transport | AMQP, Redis, SQS, ... | Valkey/Redis, AMQP, PostgreSQL, Memory, Filesystem |
| Result backend | Redis, DB, memcached, ... | Valkey/Redis, PostgreSQL, Filesystem |
| Dependencies | billiard, vine, kombu | asgiref (kombu bundled) |
| Task types | sync only (async via eventlet/gevent) | native `async def` + sync |

## Installation

Replace `celery` with `celery-asyncio`:

```bash
# Before
pip install celery[redis]

# After
pip uninstall celery kombu
pip install celery-asyncio[redis]
# or
pip install celery-asyncio[valkey]
```

celery-asyncio installs the packages `celery` and `kombu`, the same folders as
the distributions `celery` and `kombu`. With both installed, the files of one
overwrite those of the other, and what runs is a mix. `import celery` warns when
it finds such a mix, but only if `celery-asyncio` was installed last. Otherwise
the code that warns is overwritten too. This check has to print a version that
starts with 6:

```bash
python -c "import celery; print(celery.__version__)"
```

To repair a mix, uninstall `celery`, `kombu` and `celery-asyncio`, then install
`celery-asyncio` again.

A package that requires `celery`, such as Flower or django-celery-beat, brings
the mix back. With uv, tell the resolver that nothing needs the two:

```toml
[tool.uv]
override-dependencies = [
  "celery; sys_platform == 'never'",
  "kombu; sys_platform == 'never'",
]
```

pip has no such option. Install that package with `pip install --no-deps`, and
its other dependencies by name.

## Task definitions

**Sync tasks work unchanged.** No code changes needed:

```python
@app.task
def add(x, y):
    return x + y
```

**Async tasks are now native.** No eventlet/gevent needed:

```python
@app.task
async def fetch_url(url):
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            return await resp.text()
```

Async tasks run directly on the asyncio event loop. Sync tasks run in a
thread pool. Both can coexist in the same worker.

## Configuration

Most configuration keys are the same. Key differences:

```python
# The asyncio pool is the only one left, and it is the default
worker_pool = 'asyncio'

# valkey:// is new, redis:// still works
broker_url = 'valkey://localhost:6379/0'

# Same key, same meaning
result_backend = 'valkey://localhost:6379/1'
```

### Broker URL schemes

A URL scheme names a transport directly. The aliases upstream kept for the two
AMQP libraries are gone, so `pyamqp://` and `librabbitmq://` raise a
`ValueError` naming the schemes that do work:

| Scheme | Transport |
|--------|-----------|
| `amqp://`, `amqps://` | RabbitMQ, over aio-pika |
| `redis://`, `rediss://`, `valkey://`, `valkeys://` | Valkey or Redis |
| `redis+socket://`, `valkey+socket://` | Valkey or Redis on a unix socket: `redis+socket:///run/redis.sock?virtual_host=1` |
| `postgresql://`, `postgres://`, `postgresql+psycopg://` | PostgreSQL |
| `filesystem://` | a directory of message files |
| `memory://` | in-process, for tests |

`pyamqp://guest@localhost//` becomes `amqp://guest@localhost//`. There is no
`sentinel://` broker, only the result backend works with Sentinel.

The options `priority_steps`, `sep`, `queue_order_strategy` and
`fanout_patterns` of the Redis transport have no effect. The worker logs a
warning that names them.

Hosts that share the directory of `filesystem://` need a file system whose locks
(`flock`) hold between them, or one host delivers the messages again that another
one is working on.

### An existing Redis or Valkey broker

Celery and celery-asyncio store their queues in Redis in different ways, so they
cannot share a broker database. Neither sees the tasks of the other. As soon as
celery-asyncio has declared a queue there, Celery fails with a `WRONGTYPE` error
when it starts or sends a task. RabbitMQ has no such limit.

To switch in one step:

1. Stop beat and all programs that send tasks
2. Wait until the workers of Celery have finished all tasks, also those with a
   `countdown` or an `eta`, and stop them
3. Start the workers, beat and the other programs with celery-asyncio

To switch without a break, give celery-asyncio another database, such as
`redis://localhost:6379/5`. Move the programs that send tasks one by one, and stop
the workers of Celery when their queues are empty.

A program that declares a queue in which Celery left tasks logs a warning with
their number. To deliver them, stop all programs of celery-asyncio, delete the
keys `_kombu.binding.*`, and let the workers of Celery finish the tasks. The same
steps lead back to Celery, but it does not see the tasks that wait in the queues
of celery-asyncio.

### Removed settings

The app warns once when its configuration sets one of these, and names what to
do instead. They have no effect:

- `worker_autoscaler`, with the rest of autoscaling. The asyncio pool has no
  `grow()` or `shrink()`, so there was nothing for an autoscaler to drive
- The prefork settings `worker_timer`, `worker_timer_precision`,
  `worker_pool_putlocks`, `worker_pool_start_method`, `worker_lost_wait` and
  `worker_proc_alive_timeout`, and `worker_agent`, which named a class nothing
  loaded
- `worker_detect_quorum_queues` and `worker_disable_prefetch`
- `broker_pool_limit` and `broker_pool_acquire_timeout`. There is no producer
  pool; a connection belongs to the loop that opened it
- `result_exchange`, `result_exchange_type` and `result_persistent`, which were
  for the `rpc` result backend
- `security_key`, `security_key_password`, `security_certificate`,
  `security_cert_store` and `security_digest`. Messages are not signed
- The settings of the result backends that are gone: `database_*`,
  `mongodb_backend_settings`, `cassandra_*`, `elasticsearch_*`,
  `couchbase_backend_settings`, `arangodb_backend_settings`, `cosmosdbsql_*`,
  `azureblockblob_*`, `gcs_*` and `s3_*`

Old upper-case names that another package could use as well, such as
`S3_BUCKET`, are not reported. In lower case and without a `namespace`, they are
reported only when the app uses that part of Celery, for example `s3_bucket`
with `result_backend = "s3"`.

`worker_pool` can only be `asyncio`. The settings `prefork`, `eventlet`,
`gevent` and `solo` had are gone with these pools.

### Login and TLS settings of the broker

`broker_user`, `broker_password`, `broker_port`, `broker_vhost`, `broker_host`,
`broker_transport` and `broker_use_ssl` work as before. What the broker URL says
wins over them, also over `broker_transport`, which wins over the URL in Celery.
New projects can put everything into the URL, see
[Configuration](../user-guide/configuration.md#login-and-tls).

Two things raise `ImproperlyConfigured` when the app connects:

- `broker_login_method` other than `PLAIN` and `EXTERNAL`
- Options in `broker_use_ssl` that aio-pika cannot use, such as `ciphers`,
  `ssl_version` or `check_hostname`. Set `broker_use_ssl` to an `ssl.SSLContext`
  with them instead

TLS is stricter than in Celery:

- `broker_use_ssl=True` means TLS on Redis too. Celery ignores it there
- The certificate has to be for the host in the URL. There is no
  `server_hostname` for another name, so write the name of the certificate into
  the URL. For Valkey and Redis, `?ssl_check_hostname=false` turns this check
  off, for the broker and for the results
- A private CA whose certificate has no "key usage" extension is refused, with
  `CA cert does not include key usage extension`. Make a new CA certificate, or
  accept the old one as below. valkey-py has no option for this

```python
# RabbitMQ
context = ssl.create_default_context(cafile="/etc/ssl/ca.pem")
context.verify_flags &= ~ssl.VERIFY_X509_STRICT
app.conf.broker_use_ssl = context

# Redis, with redis-py
app.conf.broker_use_ssl = {
    "ssl_ca_certs": "/etc/ssl/ca.pem",
    "ssl_exclude_verify_flags": [ssl.VERIFY_X509_STRICT],
}
```

### Settings that mean something different

`worker_prefetch_multiplier` still applies, and the count it gives caps the
messages a worker holds unacknowledged on every broker, same as upstream. What
differs is the concurrency it multiplies: `worker_concurrency` (`-c`), which the
asyncio pool does not read for its size. Left unset, it is the pool's slots,
`worker_loop_workers × worker_loop_concurrency + worker_sync_workers`, so the
count follows the pool as it does upstream. With `task_acks_late`, a `-c` below
the slots can leave part of the pool idle. The default multiplier is 4.

`broker_heartbeat_checkrate` has no effect. The RabbitMQ driver checks the
heartbeat of `broker_heartbeat` by itself. A `?heartbeat=20` in the URL wins over
that setting and, unlike in Celery, over the `heartbeat` in
`broker_transport_options`.

## Worker startup

A worker starts as before:

```bash
celery -A myapp worker --loglevel=info
```

The `-P` flag only accepts `asyncio`, which is also the default, so you can
drop it.

The worker is a single process, so the node name substitutions `%i` and `%I`
always expand to `0` and to the empty string.

While Celery 5.x and celery-asyncio workers run side by side on RabbitMQ, start
the 5.x ones with `--without-gossip`. A `Signature.election()` can otherwise
crash them with an `IndexError`; with the option it only logs an error there.

### Removed commands

`beat`, `call`, `control`, `inspect`, `list`, `purge`, `report`, `result`,
`status` and `worker` are here. The others stop with an error that says what to
do instead:

| Command | Instead |
|---------|---------|
| `celery amqp`, `celery migrate` | The tools of the broker, such as `rabbitmqadmin` and the shovel plugin of RabbitMQ |
| `celery events` | [Flower](#monitoring-with-flower), or a program with `app.events.Receiver()` |
| `celery multi` | A service manager such as systemd that starts each worker, or `celery worker --detach` |
| `celery shell` | Start `python` or `ipython` and import the app |
| `celery upgrade` | Run it in Celery, before the switch |
| `celery graph`, `celery logtool` | Nothing |

### Quorum queues and delayed tasks

If the app has a quorum queue, RabbitMQ holds the tasks with a `countdown` or an
`eta` until they are due, as it does with Celery 5.5 and later. The exchanges,
the queues and the setting are the same, so the clients and the workers of both
can run side by side, and you can move them in any order. Which tasks this covers
is described under
[Configuration](../user-guide/configuration.md#rabbitmq-delayed-tasks-and-quorum-queues).

Celery 5.x workers bind a queue for the key `low` so that it also gets the
delayed tasks for `tasks.low`, and a queue for the same key on another exchange
gets a copy too. The workers here bind the key alone, but the bindings of the 5.x
ones stay in RabbitMQ. If you have such queues, remove the bindings that start
with `#.` once the last 5.x worker is gone.

### Removed worker options

- `-O` / `--optimization`: the `fair` profile only ever described the prefork
  pool, and nothing read the value.
- `--disable-prefetch`: use `--prefetch-multiplier 1` with `task_acks_late`,
  and leave `-c` at its default, the pool's size. The worker then holds no more
  messages than it can run, so it only takes one when a slot is free.
- `--autoscale`: it only ever pinned concurrency to the low end of the range,
  since the asyncio pool cannot grow or shrink.

## Canvas primitives

`chain`, `group`, `chord`, `chunks` work the same way:

```python
from celery import chain, group, chord

# All of these work as before. `tsum` is a task that takes a list
chain(add.s(1, 2), add.s(3)).delay()
group(add.s(i, i) for i in range(10)).delay()
chord((add.s(i, i) for i in range(10)), tsum.s()).delay()
```

Canvas also supports async dispatch via `aapply_async()` and `adelay()`.

## Sending tasks and reading results

`delay()`, `apply_async()` and the methods of `AsyncResult` work as before in
code without an event loop, and in sync tasks:

```python
result = add.delay(2, 3)
result.get(timeout=10)
```

In a coroutine, so also in an async task or an async view, use the async forms,
which start with an `a`. There `delay()`, `apply_async()` and `revoke()` raise a
`RuntimeError`, and `get()`, `state` and `ready()` block the event loop, so
every other coroutine waits too:

```python
result = await add.adelay(2, 3)
await result.aget(timeout=10)
```

With results on Redis, clients of Celery 5.x and celery-asyncio can wait for the
results that workers of the other version store.

!!! warning "Chords while both versions run"

    With results on Redis, all header tasks of a chord have to run on workers of
    one version, because each version counts the finished tasks in its own way.
    A chord whose header tasks run on both never starts its body. Give each
    version its own queues while you move the workers.

## Behaviour that differs

### Tasks and results

- A `task_prerun` receiver that raises `Reject`, `Ignore` or `Retry` stops the
  task. Celery only logs the exception and runs the task
- `on_failure` and `after_return` also run when `task_eager_propagates` or
  `apply(throw=True)` raises the error of the task to the caller
- An override of `Celery.send_task()` also counts for the tasks that async code
  sends, unless the class overrides `asend_task()` too. It then runs in a
  thread. A `send_task` that is patched into an app or a class that exists
  counts only for the sync calls
- Hooks, signal receivers and error callbacks can be `async def`. Celery never
  runs the body of such a function
- An override of `Task.apply_async()` also counts for `adelay()` and
  `aapply_async()`, unless the class overrides `aapply_async()` too. It then
  runs in a thread, or on the event loop if it is an `async def`
- `self.replace()` always ends the task, also in an eager one. In Celery an
  eager `raise self.replace(...)` fails with a `TypeError`, and without `return`
  the body goes on
- `self.retry()` works in the calls of `map()`, `starmap()` and `chunks()`. It
  sends that call and those after it again. A Celery worker that gets this
  message runs all calls again
- `self.retry(max_retries=...)` does not change the limit of later runs of a
  task with `autoretry_for`
- `RETRY` is stored before the retry is sent. In Celery a late `RETRY` can
  replace the outcome of the next run, and `get()` then waits for ever
- An `ExceptionGroup` keeps its exceptions in a JSON result. Celery returns a
  plain `Exception`
- A task with positional-only arguments refuses them as keywords when it is
  sent. In Celery it fails in the worker
- `self.request.children` stays empty in a task that ignores its result
- `EagerResult.get()` works inside a task. Celery raises a `RuntimeError` in a
  worker. `EagerResult.exists()` works too
- `result.get(callback=f, propagate=False)` also calls `f` for a result that is
  already known
- The `ChordError` of a failed chord has the error of the header task as its
  `__cause__`. In Celery only its text names that error
- `get()` over Redis polls. It reads the result again after 2 ms, then less and
  less often, up to every `interval` seconds, which is 0.5 by default.
  `on_message` gets the states that a read finds, so it can miss a short one
- `on_message` of a group gets each member once, when it has finished. Celery
  also reports `STARTED`, and leaves out a member that finished before the wait

### Signatures and canvases

- Sending a signature does not change it. A chain that is sent twice gets a new
  id each time
- Signatures that are made from the same dict or list do not share arguments,
  options or tasks. `clone()` of a group also copies the tasks, into a list
- `clone(args, kwargs)` of a chain gives the arguments to the tasks that run
  first, and so does sending a chain that begins with a group. Celery loses them
- A chain that was stored as JSON keeps its arguments and stays immutable. In
  Celery it loses both
- A chain works as `link_error`. Its first task gets what a single task gets
  there. In Celery nothing runs, because it sends the exception as JSON
- An option of `None` does not replace the one that is set on the canvas, and
  the options from `chunks(...).set()` are used
- `group.apply_async(link_error=...)` works, `chord.stamp(key="value")` also
  stamps the body, and a chord with an empty header waits for its `countdown`
- The messages of a chord also hold `chord_size`. Celery reads this key too
- A step after a chord that ends in a group runs once and gets all results of
  that group, also when the step is a group or a chain. Celery runs the third
  group of `group | group | group` once for each member of the second one, with
  one result each
- A step after `chunks(...)` gets the list of the results of all chunks. In Celery
  it gets the id of their group and does not wait for them
- The messages of a chord also hold `chord_size`. Celery reads this key too, so
  workers of both versions can share a chord
- `fallback_chord_unlock()` of a result backend takes `countdown` as one of its
  `**kwargs` and passes it on

### Settings and schedules

- `acks_on_failure_or_timeout` in `task_annotations` applies to failures and to
  timeouts. Celery 5.7 ignores it there
- `task_default_priority` also applies to `send_task()` with a name that the
  sending process does not know
- `strict_typing` can be set in the configuration too. In Celery it is only an
  argument of the app
- The patterns in `task_routes` can use `?` and `[...]`, and
  `app.conf.task_routes = ...` also works after the first message
- `crontab` refuses an expression of which it would drop a part, such as
  `"10-20-30"`. Celery reads that as `"10-20"`. `crontab(minute=None)` and
  `day_of_week="mon, wed"` work
- When the clock goes forward, a crontab runs every time that is skipped, as much
  later as the clock jumped: `*/15 2 * * *` runs four times from 03:00 on. In
  Celery it runs once. When the clock goes back, a crontab for every hour runs in
  both of the equal hours. In Celery `*/5` pauses for 65 minutes, and a beat that
  starts in the second hour sends the same task without a pause. See
  [`crontab`](../reference/schedules.md)
- Beat goes on when the clock of the host is set back while it runs. The beat of
  Celery sends nothing until the clock has caught up
- A task that falls due while the broker is away is sent when the broker is back. The
  beat of Celery waits only for its first connection, and later loses such a run. It
  also ends after `broker_connection_max_retries` attempts, which ours does not. See
  [Beat](../user-guide/configuration.md#beat)
- A stored schedule that cannot be loaded, for example because a schedule class was
  renamed, is created again from `beat_schedule`. The beat of Celery fails at each start
- With `-B` beat runs in a thread of the worker, also for the receivers of
  `beat_embedded_init`. The worker waits for it at most 5 seconds at shutdown

### Messages, workers and commands

- A content type can have a charset, a gzip body can come from any program, and
  `Queue.from_dict()` keeps the options of an `Exchange`
- `Connection.as_uri()` shows the virtual host as it was written, so `%2F` stays
  `%2F`
- Workers also look for each other at start (mingle) on Valkey and PostgreSQL
- A worker opens about 11 AMQP channels on RabbitMQ over its connections. With a
  smaller `max-channels` limit for its user, RabbitMQ closes them again
- `worker_process_init` is sent once for each loop worker, in its thread, and
  not in the threads of the sync tasks. Code that opens one global connection
  there runs `worker_loop_workers` times, so open it in `worker_init`, and use a
  client that threads can share
- An `acks_late` task that raises `MemoryError` fails and is acknowledged. Celery
  stops the worker and leaves the message for the next one
- A task that raises `CancelledError` fails with a `TaskError` that names it. In
  Celery it fails with the `CancelledError`, which would cancel the task that
  awaits the result here
- `Connection.ensure_connection()` and `Connection.connect()` are
  coroutines. A synchronous program checks the broker with
  `with app.connection():`
- Several broker URLs need the same transport. Celery also takes a mix, such as
  Redis and RabbitMQ
- Without a broker URL, sending a task and starting a worker raise
  `ImproperlyConfigured`. Celery uses `amqp://guest@localhost//`
- A warm shutdown cancels the running `async def` tasks after
  `worker_warm_shutdown_timeout`, or `worker_soft_shutdown_timeout` when that is
  not set, which is 0 seconds by default. Celery waits for every task, as
  `worker_warm_shutdown_timeout = float("inf")` does here. Both wait for sync
  tasks without a limit
- A cold shutdown that waits `worker_soft_shutdown_timeout` goes on as soon as
  the running tasks are done. Celery always waits the whole time
- A task that waits for its `rate_limit` does not keep a prefetch slot, so the
  tasks behind it run. This goes for 4 times the prefetch count of such tasks,
  or up to `worker_eta_task_limit`, which counts them too. The ones after that
  hold up other tasks, as in Celery. `inspect reserved` and `query_task` show
  the ones that wait
- `control.time_limit()` applies to the tasks that start after it. In Celery the
  worker says that it has set the limits, and goes on with the old ones
- `control.add_consumer()` makes a queue that no worker has yet as sending a task
  to it does, with `task_create_missing_queue_type`. In Celery it is always a
  classic queue
- `celery purge` on Valkey and Redis also deletes the tasks with an `eta` or a
  `countdown` that wait in the database. With Celery a worker holds them, and
  they stay
- `celery purge` has a space after `WARNING:`, and
  `beat.cron_starting_deadline=60` after `--` on the command line is read as a
  number. Celery raises a `KeyError`

### Small details

- A message that is sent without a priority has no `priority` property, except
  on RabbitMQ. Celery writes 0
- `kombu.serialization.loads(accept=[...])` takes the names of serializers too,
  such as `"pickle"`, and not only content types
- Pickle writes protocol 5, and Celery 4. The environment variable
  `PICKLE_PROTOCOL` sets another one
- `ResultSet.then(callback)` calls the callback. In Celery it does nothing
- A URL that is shown, for example by `celery report`, has no default port
- The type of `result_compression` is a text. `crontab` keeps the days of the
  months in a read-only mapping
- `get_fdmax()` returns 1024 without a limit of the system. `cached_property`
  needs its function, and `iter_native()` and `wait_for_pending()` of a result
  backend take their options by name

## Monitoring with Flower

Flower works, but has to be installed with `--no-deps`: it requires upstream
`celery` from PyPI, which would install over the `celery` package this
distribution provides. The `flower` extra carries Flower's other dependencies,
so install the two together:

```bash
pip install "celery-asyncio[flower]"
pip install flower --no-deps
```

Or with uv:

```bash
uv sync --extra flower
uv pip install flower --no-deps
```

Then start as usual:

```bash
celery -A myapp flower
```

## Sentry and OpenTelemetry

The Celery integrations of both import `billiard`, so install it next to
celery-asyncio. Celery itself does not use it. This was tested with sentry-sdk
3.1 and opentelemetry-instrumentation-celery 0.67b2.

**Sentry** reports sync tasks as before. It does not see the end of an async
task, so it records no transaction for one, and it does not report its failure.
A signal receiver can report it:

```python
import sentry_sdk
from celery.signals import task_failure


@task_failure.connect
def report_failure(sender, task_id, exception, **kwargs):
    if sender.throws and isinstance(exception, sender.throws):
        return
    with sentry_sdk.new_scope() as scope:
        scope.set_transaction_name(sender.name)
        scope.set_tag("celery_task_id", task_id)
        sentry_sdk.capture_exception(exception)
```

Sentry drops the second report of an exception, so a failed sync task is still
reported once.

**OpenTelemetry** looks for the package `celery`, and does nothing without it. Turn
that check off:

```python
CeleryInstrumentor().instrument(skip_dep_check=True)
```

## kombu used directly

`Connection`, `Producer`, `Consumer`, `Exchange`, `Queue`, `SimpleQueue` and
`ConsumerMixin` keep their names, options and results, but each call that
reaches the broker is a coroutine:

```python
# Before
producer.publish({"hello": "world"}, exchange=exchange, routing_key="a.b")

# After
await producer.publish({"hello": "world"}, exchange=exchange, routing_key="a.b")
```

A call without `await` does nothing, and logs an error with its file and line.
Only a plain function that a consumer calls may leave it out for
`message.ack()`, `reject()` and `requeue()`: the consumer awaits them when the
function returns.

These parts are not there:

- The pools: `kombu.pools`, `kombu.connections`, `kombu.producers` and
  `Connection.Pool()`. The tasks of an event loop share one `Connection`, and an
  app opens a new one in a forked process. `kombu.pools.reset()` does nothing
- All arguments of `Connection` but the URL, `transport_options`,
  `connect_timeout` and `failover_strategy`. The user, the password, the port and
  the virtual host belong into the URL, `ssl` and `heartbeat` into
  `transport_options`
- `Connection.ensure()`, `autoretry()`, `heartbeat_check()` and
  `get_manager()`. A `Producer` retries with `publish(retry=True)`, and the
  transports send the heartbeats
- `Exchange.publish()`, `Queue.consume()` and `Queue.queue_declare()`: use a
  `Producer`, a `Consumer` and `Queue.declare()`
- `on_declared` of a `Queue` and `tag_prefix` of a `Consumer`, which raise a
  `TypeError`. `nowait` is accepted, but the answer is always awaited
- `len()` and `qsize()` of a `SimpleQueue`: only the tools of the broker can tell
  how many messages wait
- `ConsumerProducerMixin`, `itermessages()`, `collect_replies()` and the modules
  `kombu.abstract`, `kombu.compat`, `kombu.resource`, `kombu.utils.amq_manager`
  and `kombu.utils.eventio`
- What only kombu itself used, such as `kombu.message.IS_PYPY`

The first argument of `declare()`, `get()`, `purge()` and `delete()` of an
exchange or a queue is the channel or the connection. After
`queue = queue.bind(channel)` it can be left out. Two queues that differ only in
a limit such as `max_priority` are not equal. A queue without a routing key is
bound with an empty key and with its name.

## What's removed

- prefork pool, replaced by asyncio + thread pool
- eventlet/gevent, native `async def` replaces green threads
- billiard, no longer needed (no forking)
- vine, promises replaced by asyncio futures
- Message signing, that is `app.setup_security()`, `celery.security` and the
  `auth` serializer. `setup_security()` raises `NotImplementedError`. Protect the
  broker with a login and TLS
- `AbortableTask`. Stop a task with `result.revoke(terminate=True)`
- The remote debugger `celery.contrib.rdb`, the Sphinx extension
  `celery.contrib.sphinx` and [eight commands](#removed-commands)
- SQS, Zookeeper, Consul transports, not yet ported
- The result backend `rpc://`. Use Valkey, Redis or PostgreSQL for the results of
  an app with RabbitMQ
- The result backends for SQLAlchemy databases (`db+...`), Memcached, MongoDB,
  Elasticsearch, Cassandra, Couchbase, CouchDB, DynamoDB, Cosmos DB, ArangoDB,
  Riak, Consul, Azure Block Blob, Google Cloud Storage and S3, not yet ported

### Names that are gone

Apart from the list above, the public names of Celery are here, also old ones
such as `subtask` and `celery.registry`. These helpers are not:

| Name | Instead |
|------|---------|
| The signal `task_sent` | `after_task_publish` |
| `app.connection_or_acquire()`, `app.default_connection()`, `app.pool` | `app.connection_for_write()` |
| `app.producer_or_acquire()`, `app.default_producer()`, `app.producer_pool` | `app.amqp.Producer(connection)` |
| `setuid()`, `setgid()`, `setgroups()` and `initgroups()` of `celery.platforms` | The functions of the same name in `os`, or `maybe_drop_privileges()` |
| `get_signal()`, `signal_name()`, `ignore_signal()`, `reset_signal()`, `install_signal_handler()`, `SIGNAMES` and `SIGMAP` of `celery.platforms` | `celery.platforms.signals`, or the module `signal` |
| `PIDFile`, `EX_USAGE` and `DAEMON_WORKDIR` of `celery.platforms` | `Pidfile`, `os.EX_USAGE`, `"/"` |
| `set_pdeathsig()`, `DaemonContext.redirect_to_null()`, `celery.utils.debug.signals` | Nothing, there are no child processes |
| `task_event()` and `worker_event()` of `celery.events.state.State` | `event()` |
| `EventDispatcher.publisher` | `EventDispatcher.producer` |
| `Scheduler.connection` of beat | `app.connection_for_write()` |
| `BufferMap` and `Messagebuffer` of `celery.utils.collections` | `collections.deque` |
| `celery.utils.annotations`, `celery.utils.sysinfo.df` | `annotationlib`, `shutil.disk_usage()` |

Some names came with Celery 5.7 for parts that are not here:

- `Producer.batch()`, `BatchPublishError` and `broker_pool_acquire_timeout` of the
  producer pool
- `worker_pool_start_method` and `--pool-start-method` of the prefork pool
- `cpu_budget()` and `available_cpu_count()` of `celery.utils.sysinfo`. Python has
  `os.process_cpu_count()`. `-c auto` means the slots of the pool here

## What's new

- Native async tasks: `async def` tasks run on the event loop
- `result_compression` compresses the stored result. Celery registered and
  documented the setting from 4.0 on without anything ever reading it, so
  results were always stored uncompressed
- Valkey support: first-class `valkey://` URL scheme
- AMQP via aio-pika: native asyncio RabbitMQ support
- Python 3.14 only, uses latest language features
- Free-threading ready, designed for Python 3.14t
