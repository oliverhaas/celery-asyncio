# Configuration

## Broker

```python
app.config_from_object({
    # Valkey/Redis
    "broker_url": "redis://localhost:6379/0",  # or valkey://

    # RabbitMQ (AMQP)
    # "broker_url": "amqp://guest:guest@localhost:5672//",

    # PostgreSQL
    # "broker_url": "postgresql://user:password@localhost:5432/app",
})
```

The environment variable `CELERY_BROKER_URL` wins over all of this, also over
`Celery(broker=...)`. `CELERY_RESULT_BACKEND` does the same for the results.

### Login and TLS

The URL can hold the login and the TLS files. Quote special characters in it,
for example `/` as `%2F`:

```python
# RabbitMQ
broker_url = "amqps://user:p%2Fw@rabbit:5671/vhost?cafile=/etc/ssl/ca.pem"

# Valkey or Redis
broker_url = "valkeys://user:p%2Fw@valkey:6379/0?ssl_ca_certs=/etc/ssl/ca.pem"
```

Or keep them apart. The URL wins over these settings where it says the same:

```python
broker_url = "amqp://rabbit"
broker_user = "user"
broker_password = "p/w"
broker_vhost = "vhost"
broker_use_ssl = {"ca_certs": "/etc/ssl/ca.pem"}
```

`broker_use_ssl` is `True` for the certificates of the system, or a dict:

| Broker | Keys |
|--------|------|
| RabbitMQ | `ca_certs`, `certfile`, `keyfile`, `cert_reqs`. An `ssl.SSLContext` works too |
| Valkey, Redis | `ssl_ca_certs`, `ssl_certfile`, `ssl_keyfile`, `ssl_cert_reqs` and the other `ssl_` arguments of the client library |

For a login with a client certificate on RabbitMQ, set
`broker_login_method = "EXTERNAL"`. For PostgreSQL, the login and the TLS have to
be in the URL, such as `?sslmode=verify-full`.

The certificate has to be for the host in the URL. `valkeys://` checks this only
with `"ssl_check_hostname": True`, or `?ssl_check_hostname=True` in the URL.

### Several brokers

A list of URLs, or one text that joins them with `;`, is for failover. It works
in `broker_url`, `broker_read_url`, `broker_write_url` and `Celery(broker=...)`:

```python
app.conf.broker_url = ["redis://a:6379/1", "redis://b:6379/1"]
```

Workers and publishers use the first broker. When it cannot be reached, they
move to the next one, and after the last one they start again with the first.
A publisher stays with a broker that works. A worker that loses its broker, and
a program that starts, try the first URL first. The tasks that wait in a broker
stay there until a worker connects to it again. All URLs need the same
transport. The settings for [login and TLS](#login-and-tls) apply to each URL.

`broker_failover_strategy` decides the order: `"round-robin"` (the default),
`"shuffle"`, or a function that takes the list of URLs and returns an iterator.
The first item of the iterator is skipped, because it is the broker in use.

### When the broker cannot be reached

`broker_connection_timeout` (4) is the number of seconds to wait for a
connection to one broker. A timeout in `broker_transport_options` wins over it,
and one in the URL wins over both:

| Broker | In the URL | In `broker_transport_options` |
|--------|------------|-------------------------------|
| Valkey, Redis | `?socket_connect_timeout=10` | `socket_connect_timeout` |
| RabbitMQ | `?timeout=10` | `connection_timeout` |
| PostgreSQL | `?connect_timeout=10` | `connect_timeout` |

`delay()` tries again as `task_publish_retry_policy` says, and then raises
`kombu.exceptions.OperationalError`, which is also `task.OperationalError`:

```python
try:
    add.delay(2, 2)
except add.OperationalError as exc:
    ...  # exc.__cause__ is the error of the driver
```

A broker that refuses the connection fails at once, so the error comes after
less than a second. If a firewall drops the packets, each of the 4 tries takes
the 4 seconds, together about 17. A Valkey or Redis server that accepts the
connection but does not answer takes 15 seconds for each try, whatever
`broker_connection_timeout` says: `block_timeout` plus 5. Lower `max_retries` in
the policy, or send with `retry=False`, for an earlier error.

`app.connection()` does not connect by itself. To check that the broker answers,
use one of these. Both raise the `OperationalError` if it does not:

```python
with app.connection():
    ...

await app.connection().ensure_connection(max_retries=1)
```

### Valkey and Redis

The transport keeps its messages under these keys, in the database of the
broker URL:

| Key | Content |
|-----|---------|
| `queue:{queue}` | The messages that wait |
| `messages_index:{queue}`, `messages_renewed:{queue}` | When delayed and unacknowledged messages are due |
| `message:{id}` | The content of a message |
| `_kombu.*` | Bindings, the consumers of auto-delete queues, the ids of the latest publishes and claims |
| `/{db}.{exchange}` | The messages of a fanout exchange, such as `/0.celery.pidbox` |

The transport option `global_keyprefix` goes in front of all of them, so that
several applications can share a database.

A user with ACL rules needs these keys, `celery-task*` if the results are in the
same database, and these commands:

```bash
redis-cli ACL SETUSER celery on '>secret' \
    '~queue:*' '~messages_index:*' '~messages_renewed:*' '~message:*' \
    '~_kombu.*' '~/0.*' '~celery-task*' \
    -@all +@read +@write +@connection +@scripting +@transaction +time
```

A rule that names each command needs these for the broker: `BZMPOP`, `CLIENT`,
`DEL`, `EVALSHA`, `EXEC`, `EXISTS`, `EXPIRE`, `GET`, `HELLO`, `HGET`, `HINCRBY`,
`HMGET`, `HSET`, `LLEN`, `MULTI`, `PEXPIRE`, `PING`, `PTTL`, `RENAME`, `SCAN`,
`SCRIPT`, `SELECT`, `SET`, `SMEMBERS`, `SREM`, `TIME`, `TYPE`, `XADD`, `XREAD`,
`XREVRANGE`, `ZADD`, `ZCARD`, `ZMSCORE`, `ZPOPMIN`, `ZRANGE`, `ZRANGEBYSCORE`,
`ZREM`, `ZREMRANGEBYRANK`, `ZREMRANGEBYSCORE`, `ZSCAN` and `ZSCORE`.

A worker also reads the length of the lists in which Celery keeps tasks, to warn
about [tasks that nobody delivers](../getting-started/migration.md#an-existing-redis-or-valkey-broker). Without the
permission for the key `{queue}*` there is no warning, and all else works.

### PostgreSQL

A project that already runs PostgreSQL can use it as the broker and run no
Valkey, Redis or RabbitMQ. Install the extra, which brings psycopg 3:

```bash
uv add "celery-asyncio[postgres]"
```

psycopg needs libpq. Where the system has none, install `psycopg[binary]` as
well. The URL is a libpq connection URI, so `sslmode` and the other libpq
parameters work as query parameters; `postgres://` and `postgresql+psycopg://`
work too. For a failover, name several servers and ask for the one that takes
writes: `postgresql://app:secret@db1:5432,db2:5432/app?target_session_attrs=read-write`.
Give each host its port, as one without gets 5432.

Messages are rows of an ordinary table. A worker claims a batch with
`FOR UPDATE SKIP LOCKED`, so any number of workers share a queue and no message
goes to two of them, and `LISTEN/NOTIFY` wakes an idle worker as soon as
something is published. On connect the transport creates three tables:
`kombu_message`, `kombu_binding` and `kombu_broadcast`. It supports direct,
topic and fanout exchanges, priorities (0 to 255, higher first), delayed
delivery through `eta` and `countdown`, remote control (`inspect`, `control`)
and queue `x-expires`.

A message a worker claimed and did not acknowledge comes back after
`visibility_timeout`. A worker that is alive extends that deadline for what it
holds, so a long task does not run twice; only the messages of a worker that
died come back.

| Key | Default | Description |
|-----|---------|-------------|
| `table_prefix` | `"kombu_"` | Prefix of the table names, at most 46 bytes |
| `schema` | search path | Schema of the tables, created if missing |
| `create_tables` | `True` | Create the tables and indexes on connect |
| `unlogged` | `False` | Create the tables `UNLOGGED`: faster, but PostgreSQL empties them after a crash |
| `synchronous_commit` | server setting | `synchronous_commit` of the transport's connections, such as `"off"` |
| `visibility_timeout` | 300 | Seconds before an unacknowledged message is delivered again |
| `requeue_check_interval` | 1 | Seconds between the sweeps that make due and delayed messages ready; at most a third of `visibility_timeout` |
| `delayed_delivery_threshold` | 60 | A message whose `eta` is further away waits in the table; a nearer one goes to a worker at once, which holds it until then |
| `polling_interval` | 2 | Longest idle wait between two looks at the queues, in case a notification was lost |
| `delivery_limit` | 20 | Deliveries after which a message is dropped, a positive integer; `None` for no limit |
| `broadcast_ttl` | 60 | Seconds a fanout message is kept for a listener that reconnects |
| `pool_min_size`, `pool_max_size` | 1, 10 | Size of each connection pool, see below for how many there are |
| `connect_timeout` | `broker_connection_timeout` | Seconds each host has to accept a connection, in whole seconds and at least 2; a `connect_timeout` in the URL wins |

```python
app.config_from_object({
    "broker_url": "postgresql://app:secret@db:5432/app",
    "broker_transport_options": {"synchronous_commit": "off"},
})
```

Every publish and every acknowledgement is a commit, and with the default
settings a commit waits until its WAL record is on disk. On a local SSD that
allows a few hundred messages a second per connection. `synchronous_commit`
set to `"off"` raised that about tenfold in our measurements (2,000 messages
published in 4.8 s before, 0.55 s after). A database crash can then lose the
commits of the last fraction of a second, but the tables stay consistent: a
lost publish never reached the worker, and a lost acknowledgement makes the
task run again. `unlogged` gives the same speed and loses every message on a
crash. Acknowledgements made in the same pass of the event loop share one
`DELETE`.

A server that restarts, or that only reads for a while during a failover, is a
lost connection to the worker, which connects again. A server that vanishes
without closing the connection is noticed in about 30 seconds through TCP
keepalives and `tcp_user_timeout`, which the libpq parameters of the same names
in the URL change, and one that accepts data but does not answer after 60
seconds.

Each event loop that uses the broker has a pool of its own, of up to
`pool_max_size` connections: a worker has one for consuming, one in each loop
worker whose tasks publish, and one for the sync tasks that publish. It holds
another connection for `LISTEN`. So a worker with one loop worker uses at most
31 connections with the default pool size, and 4 while it is idle. A process
that only publishes uses one pool. Add the connections of the result backend, if
that is PostgreSQL too, and keep the sum below `max_connections`.

A pooler such as PgBouncer has to run in session mode. In transaction mode the
notifications of `LISTEN` do not arrive, the settings that the transport makes
on its connections (`default_transaction_isolation`, `synchronous_commit`) reach
the wrong ones, and prepared statements can fail.

### RabbitMQ: delayed tasks and quorum queues

If one of the queues in `task_queues` is a quorum queue, RabbitMQ holds the tasks
with a `countdown` or an `eta` and hands them to their queue when they are due. No
worker has them in memory, and none has to run meanwhile. This needs a topic or a
fanout exchange:

```python
from kombu import Exchange, Queue

app.conf.task_queues = [
    Queue(
        "reports",
        Exchange("tasks", type="topic"),
        routing_key="reports",
        queue_arguments={"x-queue-type": "quorum"},
    ),
]
```

A direct exchange, which is the default, cannot deliver such a task. There the
task goes to its queue at once, and a worker holds it until it is due, as it does
without quorum queues. So does a task for a `Broadcast` queue.

The tasks wait in 28 queues, `celery_delayed_0` to `celery_delayed_27`, which the
first worker or client that needs them creates. `celery purge` and
`inspect scheduled` do not see the tasks in there. A worker remembers a revoked
task for three hours, so a task that is due later runs although it was revoked.
After a restart of RabbitMQ, a task can run some minutes late.

The RabbitMQ user needs the configure, write and read permissions for the names
that start with `celery_delayed`, and a limit on the queues of the virtual host
needs room for 28 more. Where RabbitMQ refuses the queues, a warning in the log
says why, and the workers hold the tasks. After a reconnect or 30 minutes, the
next delayed task tries it again.

With more than one topic exchange, a queue whose key starts with `#` or `*` can
get a copy of the delayed tasks for another one of them. Such a task runs twice.
Start the key with a word to prevent it.

| Setting | Default | Description |
|---------|---------|-------------|
| `broker_native_delayed_delivery_queue_type` | `"quorum"` | Type of these 28 queues, `"quorum"` or `"classic"`. RabbitMQ cannot change it for queues that exist |

## Result backend

```python
app.config_from_object({
    # Valkey/Redis
    "result_backend": "redis://localhost:6379/1",

    # PostgreSQL
    # "result_backend": "postgresql://user:password@localhost:5432/app",
})
```

Without a result backend, task return values are discarded. Set `result_extended = True` to store extra metadata (task name, args, kwargs, worker hostname).

### PostgreSQL

A project that already runs PostgreSQL can store task results there too, with
no Valkey or Redis. Install the `postgres` extra, which brings psycopg 3:

```bash
uv add "celery-asyncio[postgres]"
```

The URL is a libpq connection URI, so `sslmode`, several hosts and the other
libpq parameters work as with the broker; `postgres://` and
`postgresql+psycopg://` work too.

On first use the backend creates three tables under an advisory lock, unless
`create_tables` is `False`: `celery_result` holds task results and saved
groups, and `celery_chord` and `celery_chord_part` hold chord counters and
partial results. Payloads use the same encoding as the other key/value
backends, so `result_serializer`, `result_compression` and `result_extended`
work unchanged.

Waiting callers (`AsyncResult.get()`, `await AsyncResult.aget()`, native group
joins) wake through `LISTEN/NOTIFY` when a result is written, with a polling
fallback if a notification is missed or the listener cannot connect. Rows keep
an expiry timestamp from `result_expires`, `result_failure_expires` and
`result_chord_expires`; expired rows are ignored on read and deleted by
`backend.cleanup()`, which `celery beat` schedules daily through
`celery.backend_cleanup`.

Pass PostgreSQL options in `result_backend_transport_options`:

| Key | Default | Description |
|-----|---------|-------------|
| `table_prefix` | `"celery_"` | Prefix of the table names |
| `schema` | search path | Schema of the tables, created if missing |
| `create_tables` | `True` | Create the tables and indexes on first use |
| `unlogged` | `False` | Create the tables `UNLOGGED`: faster, but PostgreSQL empties them after a crash |
| `synchronous_commit` | server setting | `synchronous_commit` of the backend's connections, such as `"off"` |
| `polling_interval` | 2 | Longest idle wait in seconds between fallback reads while listening for notifications |
| `pool_min_size`, `pool_max_size` | 1, 10 | Size of each pool: one for the threads of a process, and one per event loop |
| `connect_timeout` | 10 | Seconds each host has to accept a connection, in whole seconds and at least 2; a `connect_timeout` in the URL wins |

```python
app.config_from_object({
    "result_backend": "postgresql://app:secret@db:5432/app",
    "result_backend_transport_options": {"synchronous_commit": "off"},
})
```

Each waiting caller uses one `LISTEN` connection in addition to pooled query
connections (shared across concurrent `aget()` calls on the same event loop).
Workers that only write results open no `LISTEN` connection. Run any connection
pooler in session mode, for the reasons given for the broker.

A connection that the server closed in the meantime is replaced when it is taken
from the pool. While the server is down, a call raises the error that names the
reason, unless `result_backend_always_retry` is set. A caller that already waits
for a result goes on for up to 30 seconds, so a restart of the server does not
end the wait, and a worker tries again to store a result. A sync call inside a
running event loop, such as `result.state` in an async view, blocks the loop, so
use `await result.aget()` there. The timeout of `get()` cuts short neither a
connection attempt nor a query, so with a server that vanished it can take 30
seconds longer. `aget()` keeps to its timeout. As with the broker, a query of
async code that gets no answer for 60 seconds fails and ends its connection.

### Connections to Valkey/Redis

| Setting | Default | Description |
|---------|---------|-------------|
| `redis_max_connections` | see below | Most connections that one process opens for results |

Without the setting, async tasks and `await aget()` share up to 100 connections
for each event loop. When all are in use, the next call waits for one, for up to
`redis_socket_timeout` seconds, 120 by default. So `--loop-concurrency=1000`
does not need 1000 connections.

Sync tasks and `get()` use one connection for each thread, without a limit. With
the setting, a sync call fails when all connections are in use, so set it above
the number of threads.

### Expiry

| Setting | Default | Description |
|---------|---------|-------------|
| `result_expires` | 1 day | Seconds, or a `timedelta`, a stored result is kept |
| `result_failure_expires` | `result_expires` | Seconds, or a `timedelta`, a result in the `FAILURE` state is kept |
| `result_chord_expires` | `result_expires` | Seconds, or a `timedelta`, a chord's bookkeeping is kept after the chord starts or one of its header tasks finishes |

A value of 0 means never, and a value below one second counts as one second.
`result_failure_expires` keeps failures longer, or shorter, than other results.

A chord whose bookkeeping expires before its next header task finishes never
runs its body, so set `result_chord_expires` longer than the slowest header
task. On Valkey/Redis and PostgreSQL the stored results of the header tasks can
expire earlier, as the bookkeeping holds what they returned. With 0 the
bookkeeping of a chord that never completes, for example after a lost header
task, is never removed. The group key keeps at least `result_expires`, as it can
also hold a `GroupResult` saved with `save()`.

The Valkey/Redis and PostgreSQL backends read `result_failure_expires` and
`result_chord_expires`. Other backends ignore `result_failure_expires` and
warn when they are built.

### Chord join timeout

`result_chord_join_timeout` (default 3 seconds) limits how long the task that
completes a chord waits for the results of the header. It applies to the cache
and filesystem backends, where that task or `celery.chord_unlock` reads each
result again. Valkey/Redis and PostgreSQL keep what the header tasks returned
and read it in one step, so the setting does not limit that step.

There, the worker that starts the body holds a lease of 6 seconds, which it
renews until the body is sent. When it dies, another copy of a header task can
start the body after the lease.

### Retries during an outage

| Setting | Default | Description |
|---------|---------|-------------|
| `result_backend_always_retry` | `False` | Retry a call that fails because the backend cannot be reached |
| `result_backend_max_retries` | no limit | Retries of one call before it raises |
| `result_backend_base_sleep_between_retries_ms` | 10 | Milliseconds from which the wait between two retries grows |
| `result_backend_max_sleep_between_retries_ms` | 10000 | Longest wait between two retries in milliseconds |

The Valkey/Redis and PostgreSQL backends read these settings. With
`result_backend_always_retry` and no limit, these calls wait as long as the
backend is down:

- Reading a task's state or result, with `state`, `ready()`, or `get()` and
  `await aget()` without a timeout
- `join()`, `ready()` and the other state methods of a group
- Storing a result, and `forget()`
- `save()`, `restore()` and `delete()` of a group
- Sending a chord and counting its header tasks

Set `result_backend_max_retries` where a call must not wait without end.

`get()` and `aget()`, also of a group, wait through a short outage without these
settings, and so does sending a chord. After 20 seconds they raise the error of
the connection. With a `timeout` they raise `TimeoutError` when it ends first,
or up to a second later. For `aget()`, a PostgreSQL server that accepts a query
and never answers it can add 10 seconds. `get()` can also take longer when the
host of Valkey/Redis does not answer a new connection, which
`redis_socket_connect_timeout` limits, or when PostgreSQL accepts a query and
does not answer it.

The 20 seconds are the default `retry_policy` of the backend. On Valkey/Redis,
`result_backend_transport_options` can change it:

```python
app.conf.result_backend_transport_options = {
    "retry_policy": {"max_retries": 60, "interval_start": 0, "interval_step": 1, "interval_max": 1},
}
```

### TLS

`rediss://` and `valkeys://` connect with TLS:

```python
app.config_from_object({
    "result_backend": (
        "valkeys://cache:6379/1"
        "?ssl_cert_reqs=required&ssl_check_hostname=true&ssl_ca_certs=/etc/ssl/ca.pem"
    ),
})
```

| Parameter | Description |
|-----------|-------------|
| `ssl_cert_reqs` | `required`, `optional` or `none`. A `rediss://` URL must have it. `valkeys://` uses `required` without it |
| `ssl_check_hostname` | Refuse a certificate that belongs to another host |
| `ssl_ca_certs`, `ssl_certfile`, `ssl_keyfile` | Paths of the CA certificates, the client certificate and its key |

Set `ssl_check_hostname=true` for `valkeys://`. valkey-py does not check the
host name by default, so it accepts a valid certificate of another host, even
with `ssl_cert_reqs=required`. `rediss://` uses redis-py, which checks it by
default, but valkey-py where redis-py is not installed.

The parameters also work as keys of `redis_backend_use_ssl`, a dict.

### Your own backend class

`override_backends` maps a URL scheme to the class that handles it:

```python
app.config_from_object({
    "result_backend": "redis://localhost:6379/1",
    "override_backends": {"redis": "mypackage.backends:MyRedisBackend"},
})
```

### Transport options

`result_backend_transport_options` is passed through to the backend. The
Valkey/Redis backend reads one key of its own:

| Key | Default | Description |
|-----|---------|-------------|
| `additional_connection_errors` | `()` | Extra exception classes, or dotted paths to them, to treat as connection errors and retry |

A proxy or a managed Valkey/Redis service in front of the server raises its own
exception type when it drops a connection, and the retry machinery only knows
the client library's types. List those here so they are retried instead of
surfacing as a hard failure. An entry that does not resolve to an exception
class is skipped with a warning rather than failing backend construction:

```python
app.config_from_object({
    "result_backend_transport_options": {
        "additional_connection_errors": ["mypackage.errors.ProxyDisconnected"],
    },
})
```

## Pool sizing

The asyncio pool is sized by three settings, not by `worker_concurrency`:

| Setting | CLI flag | Default | Description |
|---------|----------|---------|-------------|
| `worker_loop_workers` | `--loop-workers` | 1 | Threads running an event loop |
| `worker_loop_concurrency` | `--loop-concurrency` | 10 | Concurrent async tasks per loop worker |
| `worker_sync_workers` | `--sync-workers` | 1 | Threads for sync tasks |

Async task capacity is `worker_loop_workers × worker_loop_concurrency`. Sync tasks
run in a separate pool of `worker_sync_workers` threads. On Python 3.14t both pools
run in parallel. The startup banner shows both, such as `11 (10 async + 1 sync)`,
and `max-concurrency` in `inspect stats` is their sum. `worker_loop_concurrency`
must be at least 1.

`worker_concurrency` and `-c` are accepted for compatibility with upstream Celery
and size the prefetch count, but the asyncio pool does not read them for capacity.
Left unset, or set to `"auto"`, the concurrency is the pool's slots,
`worker_loop_workers × worker_loop_concurrency + worker_sync_workers`.

## Worker settings

| Setting | Default | Description |
|---------|---------|-------------|
| `worker_max_tasks_per_child` | None | Restart worker after N tasks |
| `worker_max_memory_per_child` | None | Restart worker if RSS exceeds N KiB once it has run a task |
| `broker_connection_max_retries` | 100 | How often the worker tries to reach a broker that is away, with pauses of 2 to 30 seconds. After that it ends with exit code 1, which is about 47 minutes with the default. `None` for no limit |
| `task_soft_time_limit` | None | Soft time limit in seconds |
| `task_time_limit` | None | Hard time limit in seconds |
| `task_acks_late` | False | Acknowledge tasks after execution |
| `worker_soft_shutdown_timeout` | 0.0 | Seconds a cold shutdown (`SIGQUIT`, a second `SIGINT`) lets the running tasks finish before it cancels them; 0 cancels straight away |
| `worker_enable_soft_shutdown_on_idle` | False | Wait out `worker_soft_shutdown_timeout` even with no running tasks |
| `worker_warm_shutdown_timeout` | None | Seconds a warm shutdown (`SIGTERM`, the first `SIGINT`) lets the running async tasks finish before it cancels them. `None` takes `worker_soft_shutdown_timeout`, `float("inf")` has no limit, as in classic Celery |
| `worker_deduplicate_successful_tasks` | False | On a redelivered message, look the task id up in the result backend first and skip it if it already succeeded. Needs `task_acks_late` and a persistent backend |

## Acknowledgement

`task_acks_late` moves the acknowledgement to after the task has run, so a task
whose worker dies mid-execution is redelivered. These settings decide what
happens to a message when the task that ran late-acknowledged did not succeed:

| Setting | Default | Description |
|---------|---------|-------------|
| `task_acks_on_failure` | None | Acknowledge the message when the task raises |
| `task_acks_on_timeout` | None | Acknowledge the message when the task hits its time limit |
| `task_acks_on_failure_or_timeout` | True | Covers both of the above; deprecated in 6.0, to be removed in 7.0 |

`None` means "fall back to `task_acks_on_failure_or_timeout`", so the default
behaviour is unchanged from upstream: a failed or timed-out task is
acknowledged and not redelivered. Set one of the two to `False` to have that
kind of outcome redelivered instead. All three only apply to tasks that are
acknowledged late; without `task_acks_late` the message is already gone by the
time the task runs. The per-task attributes `acks_on_failure` and
`acks_on_timeout` override the app setting.

A task that goes back into the queue after its hard time limit is not stored as
failed, and its errbacks and `task_failure` do not run, because the task runs
again. A task that exceeds the limit on each run goes back each time, until the
[redelivery limit](#redelivery-limit) drops its message. A classic queue on
RabbitMQ has no such limit and repeats the task for ever.

### Redelivery limit

A message that comes back again and again, for example because its task ends the
worker each time, is dropped after a number of deliveries. The task then has no
result.

| Broker | Default limit | Where to change it |
|--------|---------------|--------------------|
| RabbitMQ 4, quorum queue | 20 redeliveries | The queue argument `x-delivery-limit`, or a `delivery-limit` policy for a queue that exists. A dead letter exchange keeps the dropped messages |
| Valkey, Redis, PostgreSQL | 20 deliveries | `delivery_limit` in `broker_transport_options`; `None` for no limit |
| RabbitMQ, classic queue | none | |

### Worker loss

A task that raises `SystemExit` or `KeyboardInterrupt` fails with
`WorkerLostError`, as a task that ends its worker process does upstream.

A task that ends with a `CancelledError` of its own or of a library is no lost
worker. It fails with a `TaskError` that names the `CancelledError`, and
`task_reject_on_worker_lost` does not requeue it. A task that the worker
cancelled, for `revoke(terminate=True)`, a time limit or a shutdown, is reported
as that.

| Setting | Default | Description |
|---------|---------|-------------|
| `task_reject_on_worker_lost` | None | With `task_acks_late`, requeue the message instead of storing the failure |
| `task_retry_on_worker_lost` | False | Send the task again as `retry()` does, so `max_retries` and `default_retry_delay` apply. When the retries run out, the task fails |

`task_reject_on_worker_lost` requeues such a task each time, with no limit. `task_retry_on_worker_lost` sets a limit. It takes precedence,
and `task_reject_on_worker_lost` applies only when the retry cannot be sent.
The task attributes `reject_on_worker_lost` and `retry_on_worker_lost` override
the settings.

## Prefetch

| Setting | CLI flag | Default | Description |
|---------|----------|---------|-------------|
| `worker_prefetch_multiplier` | `--prefetch-multiplier` | 4 | Multiplied by the concurrency to get the prefetch count the worker asks the transport for |
| `worker_eta_task_limit` | | None | The most messages the worker holds unacknowledged, tasks that wait for their `eta`, `countdown` or `rate_limit` included. `None` for no limit on tasks with an `eta` or `countdown`, and 4 times the prefetch count for tasks that wait for their `rate_limit` |
| `worker_enable_prefetch_count_reduction` | | True | After a connection loss, reconnect with a prefetch count reduced by the number of tasks still running |

The prefetch count caps how many messages the worker holds unacknowledged. On
AMQP, RabbitMQ enforces it for each queue the worker consumes. Valkey and Redis
cannot push, so there the transport enforces it, for all of the worker's queues
together: one consume round-trip claims as many messages as the cap has room
for, up to 100, and a worker at the cap claims nothing more until it acks or
rejects one.

A task acknowledged late holds its slot while it runs. With `task_acks_late`,
a prefetch count below what the pool can run at once leaves the rest of the
pool idle. The count follows the pool's slots unless `-c` is set, so only a
`-c` below `worker_loop_workers × worker_loop_concurrency + worker_sync_workers`
can cause it: with `-c 1` the worker runs 4 tasks at a time, although the banner
shows the 11 slots of the pool.

A task that waits for its `eta` or `countdown` holds no slot: the worker raises
the count by one for it, so the tasks behind it still run. The worker therefore
takes such tasks without a limit, and a long queue of them ends up in its memory.

A task that waits for its `rate_limit` holds no slot either, but only for 4
times the prefetch count of them, 176 in a worker with the default pool. The
ones after that keep their slots, and can hold up the other tasks until the rate
lets them go. The worker then logs a warning. Give such tasks a queue and a
worker of their own, or raise the number with `worker_eta_task_limit`. A task
with a `rate_limit` and a `countdown` starts at the later of the two times.

`worker_eta_task_limit` caps the count, and with it the tasks the worker holds in
all. The 4 times do not apply then. At the cap, waiting tasks do keep the others
back. A high number has a price for tasks with a `rate_limit`:

- No other worker gets the tasks that this one holds, so more workers do not
  help with them.
- RabbitMQ takes a message back that stays unacknowledged for longer than its
  `consumer_timeout`, 30 minutes by default. Do not let the worker hold more
  tasks than the rate lets go in that time.
- The tasks take memory, and the worker needs longer to stop, because it gives
  them back first.

With `worker_enable_prefetch_count_reduction` on, a worker that reconnects
while N tasks are still running comes back with the count lowered by one
multiplier for each of them. Every task acked or rejected after that gives one
multiplier back until the count is whole again, so the worker does not claim a
second full window on top of the work already in hand.

RabbitMQ cannot change the count of a running consumer, so the worker registers
further consumers to raise it. The management UI can show
up to four for one queue, and their prefetch counts add up to the worker's. For
a quorum queue it also counts the cancelled ones until their messages are acked.
RabbitMQ gives messages to the consumers in turn, so a worker with several of
them gets more of the new tasks than a worker with one.

RabbitMQ serves only one consumer of a queue with `x-single-active-consumer`.
There the worker replaces its consumer when the count changes, and the new one
gets the whole count, whatever the worker still holds. So as many extra tasks can
run at once as tasks wait for their `eta` or `countdown`, and for a moment after a
change up to about twice the count. The new consumer has an `x-priority` of 1, so
the queue stays with this worker while others wait for it.

A worker that does not declare a queue itself (`no_declare`) does not know its
arguments, and treats it as one with `x-single-active-consumer`. It sets no
priority, so each replacement can pass such a queue to a waiting worker while this
one still runs its tasks. To do that less often, it keeps a consumer until that
has more than twice the count, so more tasks can run at once than the count
allows, on a normal queue too. A lost connection passes the queue on in any case.

## Connection loss

| Setting | Default | Description |
|---------|---------|-------------|
| `worker_cancel_long_running_tasks_on_connection_loss` | False | On losing the broker connection, cancel the running tasks that have `task_acks_late` set |

A late-acknowledged task cannot be acknowledged once the connection is gone, so
the broker redelivers it and the work is done twice. Turning this on cancels
those tasks instead and lets the redelivery be the only run. It is off by
default, and leaving it off logs a pending-deprecation warning on every
reconnect.

On RabbitMQ the worker reconnects as well when the broker closes its channel or
stops one of its consumers, for example because the queue was deleted.

RabbitMQ can take a few minutes to notice that a connection is lost, and the
control queue of the worker stays locked for as long. The worker then runs
tasks and logs a warning, and answers `inspect` and `control` once the queue is
free. A second worker with the same node name waits in the same way, so give
each worker its own name with `-n`.

## Beat

`celery beat` marks an entry of the schedule as run when the broker has taken its
message. While the broker is away the entry stays due, also in the schedule file,
and beat tries it again within 10 seconds, so a daily task does not wait for the
next day. However long the outage was, the entry then runs once.

Beat waits 30 seconds for the answer to one publish and then goes on with the other
entries. Over Redis and PostgreSQL it gives up the connection and tries the entry again
over a new one. Over RabbitMQ the message can still arrive as long as the heartbeat
shows that the connection is alive: during a memory or disk alarm RabbitMQ accepts
nothing, and takes what was sent when the alarm ends. So beat does not send the run
again until the connection has ended, and each run has one message after an alarm. A
RabbitMQ that falls silent for another reason holds up the schedule until the heartbeat
fails, which takes six minutes with the default `broker_heartbeat` of 120 seconds. When
the heartbeat is off, beat gives up the connection after 30 seconds here too, and each
attempt during an alarm adds a copy of the message.

A run can be sent twice when the connection is lost before the broker has confirmed the
message, or when beat is stopped or killed before that, also during an alarm.

### Other schedulers

`celery beat -S` and `beat_scheduler` take a scheduler of another package, as in
Celery. The scheduler of beat has the names that those of
[django-celery-beat](https://pypi.org/project/django-celery-beat/) and
[celery-redbeat](https://pypi.org/project/celery-redbeat/) use. celery-redbeat 2.4.2 and
django-celery-beat 2.9.0 were run by hand with this version, over Redis and RabbitMQ.
The test suite does not run them. Both require `celery` from PyPI, which would install
over this distribution, so install them with `--no-deps` and add their other
requirements yourself.

A scheduler with a `tick()` of its own, such as RedBeat, marks an entry as run before it
sends it. It waits for the broker only at the start. Runs that fall due in a later
outage are lost, as in Celery.

## Beat remote control

| Setting | CLI flag | Default | Description |
|---------|----------|---------|-------------|
| `beat_enable_remote_control` | `--enable-remote-control` | False | Beat answers `celery inspect ping` as `celerybeat@<hostname>`. `-n` sets another name |
| `beat_remote_control_max_tick_age` | | None | Seconds beat can go without a scheduler pass before it stops answering. None means twice the loop interval, at least 60 seconds. 0 turns the check off |

Beat answers only `ping`. It does not reply to other commands, so the output of
`celery inspect active` and similar commands lists only the workers. A beat
whose scheduler hangs stops answering, so a liveness probe can run
`celery inspect ping -d celerybeat@<hostname>` and use its exit code. A beat
embedded in a worker (`-B`) does not answer, because the worker answers for the
process.

## Serialization

```python
app.config_from_object({
    "task_serializer": "json",       # json, pickle, msgpack, yaml
    "result_serializer": "json",
    "accept_content": ["json"],
})
```

### Compression

```python
app.config_from_object({
    "task_compression": "gzip",      # gzip, bzip2, lzma, zstd
    "result_compression": "gzip",
})
```

`brotli` joins that list when the `brotli` extra is installed.

`task_compression` compresses the task message body, and the broker carries the
method in a message header. `result_compression` compresses the stored result,
which has no header, so the method is written in front of the payload instead.

A compressed result is binary, so `result_compression` is only honoured by a
backend that hands arbitrary bytes back unchanged. The Valkey/Redis, PostgreSQL,
filesystem and cache backends do, except Valkey/Redis with `decode_responses` in its URL,
set to any value, `false` included. A backend that cannot ignores the setting
and warns once, when it is built. A client with `decode_responses` cannot read
a result that another worker stored compressed either, so drop the parameter
from every result backend URL before turning compression on.

Reading is driven by the stored payload rather than by the setting, so results
written before compression was turned on stay readable, and a reader with no
compression configured can still read a compressed result. Roll the setting out
to readers first if writers and readers run different versions.

An unrecognised method raises `ImproperlyConfigured` when the backend is built.

### Arguments in logs and events

`task_repr_maxlevels` sets how many levels of nested arguments the logs and the
events show. The default is 3, and anything deeper appears as `...`. 0 or `None`
means no limit. The process that sends the task applies it.

## Task autodiscovery

```python
app = Celery("myapp")
app.config_from_object({
    "include": ["myapp.tasks", "myapp.other_tasks"],
})
```

Or with Django:

```python
app.autodiscover_tasks()
```

## CLI options

```console
celery -A app worker [OPTIONS]

Options:
  --loglevel=INFO          Log level (DEBUG, INFO, WARNING, ERROR)
  -E / --task-events       Enable task events for Flower
  --loop-workers=N         Number of async loop workers (default: 1)
  --loop-concurrency=N     Max concurrent async tasks per loop worker (default: 10)
  --sync-workers=N         Number of sync worker threads (default: 1)
  -c / --concurrency=N     Sizes the prefetch count, not the pool (default: the pool's slots)
  --max-tasks-per-child=N  Restart after N tasks
  --max-memory-per-child=N Restart if RSS exceeds N KiB once a task has run
  --prefetch-multiplier=N  Prefetch count per concurrency slot (default: 4)
```
