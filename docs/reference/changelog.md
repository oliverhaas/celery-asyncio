# Changelog

## Unreleased

### Fixed

- Redis: after `channel.basic_recover()`, the channel could forget a message
  that it had delivered again already. The ack of that message did nothing, and
  the message came back after the visibility timeout. Celery itself does not
  call this method
- A message with an empty text as its body arrives as `""`, not as `b""`. An
  empty binary body stays `b""`

## v6.0.0a10

### Read before you upgrade

- `broker_use_ssl`, `broker_user`, `broker_password`, `broker_vhost`,
  `broker_port`, `broker_transport` and `broker_login_method` were ignored, so
  the app connected without TLS, as `guest`, to the vhost `/`. They work again,
  and the broker URL wins where it says the same. For PostgreSQL, the login has
  to be in the URL
- The body of a chord whose header task failed, its errbacks and the results
  that wait for the body get a `ChordError` again, as in Celery: `Dependency
  <id> raised ValueError('boom')`. They got the error of the header task
  itself. That error is now the `__cause__` of the `ChordError`, also after a
  result backend with JSON or pickle has stored it. `get()` still raises the
  error of the header task when the result has its parents, as it checks them
  first. An errback that handled the type of that error must look at
  `exc.__cause__`
- A worker ends with exit code 1 once it has tried to reach the broker
  `broker_connection_max_retries` times, as in Celery. It began the retries
  again, so the setting did nothing. With the default of 100 this takes about
  47 minutes. Without a supervisor that starts the worker again, set it to
  `None` for no limit
- A warm shutdown (`SIGTERM`, the first `SIGINT`) waits until the running async
  tasks are done, as in Celery. It cancelled them, at once or after
  `worker_soft_shutdown_timeout`, and those without `acks_late` were lost. That
  setting is for a cold shutdown only now. If your supervisor kills the worker
  after some time, such as Docker after 10 seconds and Kubernetes after 30, set
  `worker_warm_shutdown_timeout` to a few seconds less. The worker then cancels
  the async tasks itself, and an `acks_late` task goes back to the queue at once
- Tasks that wait for their `rate_limit` no longer take the prefetch slots of
  other tasks. A burst of them stopped the worker from running anything else
  until the rate let them go. The worker now sets up to 4 times its prefetch
  count of them aside, 176 with the default pool, and logs a warning when there
  are more. Give them a queue and a worker of their own then, or set
  `worker_eta_task_limit` to the number that the worker may hold. The tasks
  that a worker holds are not there for other workers, take memory, and on
  RabbitMQ go back to the queue after 30 minutes, so a high number has a price
- Messages that a `kombu.Producer` sends are persistent unless they or their
  exchange say something else, as in kombu 5. RabbitMQ lost them at a restart.
  `delivery_mode="transient"` sends one as before
- `Queue.bind(channel)` returns a copy of the queue that is bound to the
  channel, as in kombu 5. `await queue.queue_bind(channel)` makes the binding
  at the broker, which `declare()` does too. `bind_to_channel()` is gone
- The positional arguments of `Producer`, `Producer.publish()`, `Consumer`,
  `Exchange`, `Queue` and `SimpleQueue` have the order of kombu 5. `Producer`
  and `Consumer` take a channel or a connection first
- A `kombu.Producer` sends text without a serializer as `text/plain`, and bytes
  as `application/data`, as in kombu 5. Both were JSON. A consumer that accepts
  only JSON refuses the text: let it accept `text/plain` before you upgrade the
  producers, or name the serializer in `publish()`
- A task that was routed to a `Broadcast` queue by its name went into an
  ordinary queue of that name, which no worker reads any more. Let the old
  workers empty that queue before the upgrade
- The RabbitMQ transport raises `ValueError` for an option in `ssl` that it
  cannot use, such as `ciphers`, `ssl_version`, `check_hostname` or
  `server_hostname`, and for a `cert_reqs` that does not exist. It dropped the
  option without a word, and now the worker does not start. Pass an
  `ssl.SSLContext` instead
- A `Channel` of the RabbitMQ transport uses up to four AMQP channels: one for
  its consumers, one for declares, and two for publishes. A worker opens about
  11 in all, where it had 4. Raise the `max-channels` limit of the RabbitMQ
  user if it is smaller
- With a quorum queue and more than one topic exchange, a queue whose key
  starts with `#` or `*` can get a copy of the delayed tasks for another one of
  the exchanges, as with Celery 5.x
- A broker or result backend URL with `valkeys://` checks that the certificate
  of the server has the name of its host, as `rediss://` does. Add
  `?ssl_check_hostname=false` if it does not
- On Valkey/Redis the bindings of an exchange are in `_kombu.bindings.{exchange}`.
  The old name, `_kombu.binding.{exchange}`, belongs to a key of another type in
  Celery, which failed with a `WRONGTYPE` error in the same database. The new
  version copies the old bindings once, so programs of both versions can run side
  by side and send tasks to each other. Until all are updated, `inspect` and
  `control` only get the answers of workers of their own version, and a worker
  that starts does not learn from the others which tasks were revoked. If Celery
  uses the database too, delete the keys `_kombu.binding.*` when no older version
  runs any more
- A Valkey/Redis user with ACL rules needs more permissions, or it can no
  longer publish: the keys `_kombu.*` (before, `_kombu.binding.*`) and the
  commands `TIME`, `TYPE`, `ZSCORE`, `ZMSCORE`, `ZREMRANGEBYRANK`, `SCAN` and
  `RENAME`. Change the rules before the upgrade. The configuration page has all
  keys and commands

### Added

#### Settings, commands and old names

- `import celery` warns when `celery` or `kombu` from PyPI was in the same
  folder before celery-asyncio was installed. The two overwrite each other's
  files, and packages such as django-celery-beat pull them in. If they were
  installed last, the warning is overwritten too, so check that `python -c
  "import celery; print(celery.__version__)"` prints a version that starts with
  6. The migration guide says how to keep them out
- `adelay_on_commit()` and `aapply_async_on_commit()` of Django tasks, for
  async tasks and views, where Django stops the sync forms with
  `SynchronousOnlyOperation`

#### Sending tasks

- `broker_failover_strategy` is back: `"round-robin"` (the default),
  `"shuffle"` or an own function. `Connection` has `alt`, `failover_strategy`,
  `connect_timeout` and `maybe_switch_next()` again
- `retry_policy={"retry_errors": (MyError,)}` works. Every publish with it
  raised a `TypeError`

#### Tasks

- Hooks of a task, signal receivers and new-style error callbacks can be `async
  def`: before, their body never ran. Around an async task they run on its
  event loop, elsewhere in a loop of their own
- `await signal.asend(...)` sends a signal from async code: it awaits the
  `async def` receivers and calls the others in a thread
- `async def` receivers of `worker_process_init` and `worker_process_shutdown`
  run on the event loop of the loop worker, so they can open and close what its
  async tasks share
- A task class can override only `arun()`, as its docstring says. On a worker
  such a task failed with `NotImplementedError`

#### Worker

- `worker_warm_shutdown_timeout` sets how many seconds a warm shutdown
  (`SIGTERM`, the first `SIGINT`) lets the running async tasks finish before it
  cancels them. Not set, there is no limit
- `worker_eta_task_limit` is back. It caps the messages a worker holds, tasks
  that wait for their `eta`, `countdown` or `rate_limit` included. The default
  is `None`: no limit for tasks with an `eta` or `countdown`, as in Celery, and
  4 times the prefetch count for tasks that wait for their `rate_limit`

#### Beat

- `ScheduleEntry.next()`, `ScheduleEntry._default_now()` and
  `Scheduler.connection` exist again. RedBeat needs the second one, and its
  first tick ended beat with an `AttributeError`. The first read of
  `Scheduler.producer` now waits for the broker, as in Celery, so RedBeat marks
  nothing as run before the broker is there. Runs that fall due in a later
  outage are lost with RedBeat, as in Celery. The page
  [Configuration](../user-guide/configuration.md#other-schedulers) says how to
  install RedBeat and django-celery-beat

#### kombu

- `Connection` has `host`, `hostname`, `port`, `userid`, `password`,
  `virtual_host`, `ssl`, `heartbeat`, `transport_options`, `transport_cls`,
  `recoverable_connection_errors`, `SimpleBuffer()` and `as_uri(mask=...)`
  again. The broker in the `stats` of a worker shows `userid`, `virtual_host`,
  `ssl` and `heartbeat`, and `active_queues` shows the bindings of a queue
- `Exchange`, `Queue` and `binding` have `attrs`, `as_dict()`, `bind()`,
  `maybe_bind()`, `is_bound` and `channel` again, `Exchange` has `binding()`,
  `delete()` and `passive`, and `Queue` has `bind_to()`, `unbind_from()`,
  `queue_bind()` and `queue_unbind()`
- `Producer` has `on_return`, `maybe_declare()`, `release()`, `channel` and
  `connection`, and `Consumer` has `receive()`, `auto_declare`,
  `consume(no_ack=...)` and its options as attributes: `accept`, `callbacks`,
  `no_ack`, `on_message`, `prefetch_count`, `channel` and `connection`
- `kombu.exceptions.UnroutableError`, a `ChannelError` for a `mandatory`
  message that the broker sent back. Such a message is not sent again
- A subclass of `Consumer` can define `callbacks`, as in kombu 5
- `kombu.uuid`, `kombu.exceptions.TimeoutError`,
  `kombu.exceptions.NotBoundError`, `kombu.utils.compat.register_after_fork()`
  and `kombu.pools.reset()` exist again. The last one does nothing, as there
  are no pools, and an app opens new connections in a forked process by itself

#### RabbitMQ

- RabbitMQ holds the tasks with a `countdown` or an `eta` if the app has a
  quorum queue, as with Celery 5.5 and later, unless the exchange of their
  queue is `direct`. Before, a worker held them, and it did not bind its queues
  to the exchanges of these versions: RabbitMQ dropped the delayed tasks of a
  Celery 5.5 client without an error.
  `broker_native_delayed_delivery_queue_type` works again, and clients and
  workers of both can run side by side. Where RabbitMQ refuses the 28 queues
  for it, for want of a permission or of room, the workers hold the tasks as
  before, and a warning says why (upstream #9207)
- `Channel.exchange_bind()` on RabbitMQ binds an exchange to another one
- The RabbitMQ transport passes the consumer arguments, such as `x-priority`,
  to the broker, and several consumers of a stream each read all of it

### Changed

#### Settings, commands and old names

- Settings of Celery that do not exist here are no longer accepted in silence.
  The app warns once and names each of them with what to do instead. Names that
  other software uses too, such as `s3_bucket` or `database_url`, are reported
  only when the app uses that part of Celery or has a `namespace`
- `broker_login_method` other than `PLAIN` and `EXTERNAL`, options in
  `broker_use_ssl` that the driver cannot use, and `broker_use_ssl` with
  PostgreSQL raise `ImproperlyConfigured`
- `broker_use_ssl=True` means TLS on Redis and Valkey too. Celery ignores it
  there. With a server that has no TLS the app cannot connect any more
- The commands that are not here, such as `celery multi` and `celery shell`,
  stop with an error that says what to do instead
- The Django integration refuses a Django before 4.1, which it cannot use. The
  check still asked for 1.11

#### Sending tasks

- When the broker cannot be reached, `delay()`, `apply_async()`, `send_task()`,
  their async forms, `app.control` and `Connection.ensure_connection()` raise
  `kombu.exceptions.OperationalError`, as in Celery. They raised the error of
  the driver, so `except task.OperationalError` did not catch it. The error of
  the driver is the `__cause__`, and the text names the broker without its
  password. `Connection.connect()` still raises the error of the driver
- `broker_connection_timeout` is the time to wait for a connection to the
  broker. `delay()` waited for minutes when a firewall dropped its packets. For
  PostgreSQL this changes the default from 10 to 4 seconds. A timeout in
  `broker_transport_options` wins over the setting, and one in the URL over
  both: `?socket_connect_timeout=` for Valkey and Redis, `?timeout=` for
  RabbitMQ and `?connect_timeout=` for PostgreSQL
- `delay()`, `apply_async()` and `send_task()` no longer call
  `asend_task_message()` of the app's `AMQP` class. An `amqp_cls` that
  overrides it now changes only `adelay()` and the other async forms. Override
  `Celery.send_task()` to change both
- Without a broker URL, sending a task raises `ImproperlyConfigured` with a
  text that says how to set one. It was `Unsupported transport scheme: b''`
- Broker URLs of different transports in one list raise a `ValueError`

#### Tasks

- The plain hooks and signal receivers of an async task run in a thread and no
  longer on the event loop. A `threading.local` that a `task_prerun` receiver
  sets is not visible in the task; a `ContextVar` is
- `self.replace()` always ends the body of an eager task, as it does in a
  worker. Before, a call without `return` went on with the body
- An override of `Task.apply_async()` also counts for `adelay()` and
  `aapply_async()`, unless the class overrides `aapply_async()` as well

#### Canvases

- A step after a chord that ends in a group runs once and gets the list of all
  results of that group, also when the step is a group or a chain. The third
  group of `group | group | group` ran once for each member of the second one,
  each time with one result, and the result of the canvas was that of one of
  these runs. Celery still does this
- A step after `chunks(...)` gets the list of the results of all chunks. It was
  started before the chunks had run and failed with an `EncodeError`, or got
  the id of their group. A chunks that is the last step, a header task or a
  body works as before

#### Results

- A wait for a result reads it again after 2 ms, and then less and less often
  up to every `interval` seconds. `get()` over Redis took at least 0.5 seconds,
  and a quick task now takes a few milliseconds
- `on_interval` of `get()` and `aget()` is called without arguments, as in
  Celery. It got a `None`, so a callback without parameters failed and only the
  log said so
- `on_message` of `get()` and `aget()` is called once for each new state of a
  task that the wait sees, as in Celery on Redis. It was called for every poll,
  first with a body that had no `task_id`. For a group it is called once for
  each finished task
- A result backend that only Celery has, such as `rpc://`, `mongodb://` or
  `db+sqlite://`, raises an `ImproperlyConfigured` that names the alternatives.
  It raised a `ModuleNotFoundError`

#### Worker

- An async task that ends with a `CancelledError` of its own, or one that a
  library let through, was stored as `REVOKED`, without errbacks, although
  nobody had revoked it. It now fails with a `TaskError` that names the
  `CancelledError`, and runs its errbacks. Tasks that the worker cancels, for
  `revoke(terminate=True)`, a time limit or a shutdown, are reported as before
- With `-c`, the startup banner and `max-concurrency` in `inspect stats` showed
  its value, which does not size the pool. They now show the slots of the pool
  with and without `-c`, and the banner splits them, as in `11 (10 async + 1
  sync)`
- A worker with `worker_loop_concurrency` set to 0 accepted async tasks and
  never ran them. It now refuses to start, also with `--loop-concurrency 0`,
  which was ignored
- `worker_soft_shutdown_timeout` also applies to `SIGQUIT` and a second
  `SIGINT`: the running tasks get that time before they are cancelled, as in
  Celery, and `worker_enable_soft_shutdown_on_idle` has an effect. A cold
  shutdown cancelled them at once, also with `REMAP_SIGTERM=SIGQUIT`
- A worker that runs in a thread or in a child process of another program, such
  as the one of a test, ignores `worker_max_tasks_per_child` and
  `worker_max_memory_per_child`. It started that program again, pytest for
  example
- `worker_max_memory_per_child` has an effect only after the first task. With a
  limit below the size of an idle worker, the worker restarted every 2 seconds
- `-c`, `--loop-workers`, `--loop-concurrency` and `--sync-workers` refuse a
  negative number. It ended in a traceback

#### Beat

- Beat marks an entry as run after the broker has taken its message, no longer
  before. While the broker is away the entry stays due, also in the schedule
  file, and is tried again within 10 seconds. A daily task that fell due then
  waited for the next day. The same holds for a RabbitMQ queue that is full and
  a Redis that is out of memory. A run can be sent twice when the connection is
  lost, or beat ends, before the broker has confirmed the message
- `beat_embedded_init` is sent for the beat of `celery worker -B`. It was never
  sent. Its receivers run in a thread of the worker process
- The worker waits at most 5 seconds for the beat of `-B` when it shuts down. A
  beat that waited for its broker held up the shutdown without a limit

#### kombu

- A queue without a routing key is bound to its exchange with an empty key too,
  as in kombu 5, and not only with its name. `Queue.routing_key` is still the
  name
- `Consumer.consuming_from()` is true only between `consume()` and `cancel()`.
  It was true for each queue of the consumer
- A coroutine of kombu that nobody awaits logs an error with the file and the
  line of the call. Before, `producer.publish(...)` without `await` did nothing
  and left only a `RuntimeWarning`
- Queues are equal only if their exchange, routing key, arguments and flags
  are, and exchanges only if their delivery mode is. Only the names of queues
  counted
- An exclusive queue is also deleted automatically, as in kombu 5
- A `Consumer` without callbacks raises `NotImplementedError` when a message
  arrives, and one with `accept=[]` refuses every message. The first left them
  unacknowledged, the second accepted JSON
- The memory transport drops a message for a named direct exchange that has no
  matching binding. It went into a queue with the name of the routing key
- `basic_recover(requeue=False)` of the memory and the filesystem transport
  raises `NotImplementedError` as in kombu 5. It deleted the messages
- The filesystem transport keeps the messages in work in one directory per
  channel below `inflight`. Hosts that share the folder need a file system
  whose `flock()` holds between them. Messages that a worker of an older
  version left directly in `inflight` stay there: move them to the data folder
  by hand
- `Connection.transport` returns the transport before the connection is open,
  as in kombu. It was `None`.
- A message that a consumer refuses for its content type is no longer decoded.
  With `enable_insecure_serializers()`, a consumer with `accept=["json"]`
  refused a pickled message only after it had been unpickled. A consumer now
  also decodes an accepted message once instead of twice. The warning about a
  body that cannot be decoded comes from the logger `kombu.message` on every
  transport.

#### RabbitMQ

- With a quorum queue, a delayed task can run some minutes late after a restart
  of RabbitMQ, which now holds it

#### Valkey and Redis

- On Valkey/Redis `message_ttl` and `x-message-ttl` of a message with an `eta`
  or a `countdown` that waits in the database start at the `eta`. A TTL shorter
  than the delay removed the task before it was due
- On Valkey/Redis messages of the same priority come out in the order in which
  one process published them. Those of the same millisecond came out in random
  order
- On Valkey/Redis an auto-delete queue goes away when its last consumer leaves,
  as on RabbitMQ. A program that only declares it and publishes to it leaves it
  there
- `basic_recover(requeue=False)` of the Valkey/Redis transport raises a
  `NotImplementedError`, as in kombu. It forgot the messages
- A Valkey/Redis broker URL whose database is no number raises a `ValueError`.
  It used database 0
- On Valkey/Redis a worker or another program that declares a queue in which
  Celery left tasks logs a warning with their number. celery-asyncio never
  delivers them. The migration guide has the steps for the switch
- An error raised by a consumer callback comes out of `drain_events()` on
  Valkey/Redis, and the message stays unacknowledged, as in classic Celery.
  Before, the callback ran 20 times in a row and then the message was gone.
  When the channel closes, the message goes back and the failed delivery counts
  for the `delivery_limit`
- An error outside the body of a task, for example in a custom `Request`, stops
  the worker with exit code 1, as in Celery 5.7. The worker logged it and went
  on

#### PostgreSQL

- PostgreSQL connections use TCP keepalives and `tcp_user_timeout`, unless the
  URL sets them. A statement of the broker, or of async code that uses the
  result backend, that gets no answer for 60 seconds ends the connection
- A call to a PostgreSQL broker or result backend that is down raises the error
  of the connection at once, not `PoolTimeout` after 30 seconds. `get()` and
  `aget()` go on for up to 20 seconds
- `connect_timeout` of the PostgreSQL broker and result backend is the time
  each host has to accept a connection, and one in the URL wins
- All threads of a process share one pool of the PostgreSQL result backend.
  Before, each thread had its own. `result_backend_thread_safe = False` brings
  that back
- `result_chord_join_timeout` has no effect with the PostgreSQL result backend.
  Before, twice its value was the time during which only the worker that
  started the body of a chord could send it
- `recover(requeue=False)` on a channel of the PostgreSQL transport raises
  `NotImplementedError`. Before, the messages stayed claimed until the
  visibility timeout
- An error raised by a consumer callback comes out of `drain_events()` on
  PostgreSQL, and the message stays unacknowledged, as in classic Celery.
  Before, the callback ran 20 times in a row and then the message was gone
- Chords with PostgreSQL as the result backend count their header tasks about
  twice as fast, because a task that finishes no longer reads the results of
  all others
- Publishers and workers that store results on PostgreSQL no longer wait for
  each other because of `NOTIFY`. With many callers at once this is up to 6
  times as fast for publishing, and up to 4 times for results
- Purging or deleting a PostgreSQL queue does not read the whole message table

### Fixed

#### Settings, commands and old names

- `broker_host="rabbit"` raised `ValueError: Unsupported transport scheme`
- `celery result` printed an empty line for a task that was not done, and
  exited with 0 for one that had failed. It waits for the result and raises the
  error of the task again
- Old names of Celery that packages still import raised an `ImportError` or an
  `AttributeError`: `celery.registry`, `celery.execute`, `celery.log`,
  `celery.messaging`, `subtask`, `maybe_subtask`, `Task.subtask()`,
  `AsyncResult.wait()`, `maybe_reraise()`, `get_status()`, `gen_unique_id`,
  `get_cls_by_name`, `celery.utils.iso8601`, `AlreadyRegistered`,
  `maybe_patch_concurrency`, `b64encode` and `b64decode` of
  `celery.utils.serialization`, and `kombu.BrokerConnection`
- `from kombu.utils import uuid` gave the module, so `uuid()` raised a
  `TypeError`. `kombu.utils` also has `cached_property`, `fileno`, `fxrange`,
  `maybe_fileno`, `maybe_list`, `reprcall`, `reprkwargs`, `retry_over_time` and
  `symbol_by_name` again
- Importing `worker_before_create_process` or one of the `eventlet_pool_*`
  signals raised an `ImportError`. The signals are here again, and nothing
  sends them
- `worker_concurrency="4"`, as it comes from an environment variable, gave a
  prefetch count of 4444. Text is read as a number, and `auto` in upper case
  works too
- `str()` of a `TimeLimitExceeded` or `SoftTimeLimitExceeded` was only the
  number. It names the error again, as in the logs of Celery
- `CELERY_DB_REUSE_MAX` counted the tasks of all threads together, so with
  several sync workers each thread closed its connection too early or kept it
  too long
- The example scripts `examples/simple/run.py` and `examples/rabbitmq/run.py`
  no longer end with `MaxRetriesExceededError` when the flaky task fails four
  times in a row
- `celery purge` and `celery call` say in one line that no broker answers, as
  `celery status` does. They printed a traceback of more than 100 lines.

#### Sending tasks

- Several broker URLs did not fail over: a list raised an `AttributeError`, and
  of `"redis://a/1;redis://b/1"` only the first host was used, with database 0.
  Workers and publishers now move to the next URL when a broker is gone
- `before_task_publish` and `after_task_publish` receivers of `delay()` ran in
  another thread. A Django receiver did not see the transaction of the caller,
  thread locals and `current_app` were wrong, and `delay()` in a receiver
  raised a `RuntimeError`. They run in the thread that calls `delay()`
- Several threads that used a new app for the first time could read an empty
  configuration, for example no broker URL, or get two instances of one lazy
  task. This happened mostly on free-threaded Python
- `adelay()` and the other async forms ignored a `send_task()` that a subclass
  of `Celery` overrides
- `delay()` in an `atexit` handler or in a thread that outlives the main thread
  failed if it was the first one of the process
- `app.close()` also closes the result backend
- `celery report` works without a broker URL
- `?heartbeat=20` in an `amqp://` broker URL was ignored: the connection used
  `broker_heartbeat`, 120 seconds by default. It now also wins over the
  `heartbeat` in `broker_transport_options`. `broker_heartbeat=0` gave a
  heartbeat of 60 seconds and now turns it off

#### Tasks

- A task that failed right after a retry with a short countdown could stay in
  the state `RETRY` for ever, and its `get()` never returned: `RETRY` was
  stored after the retry was sent, over the outcome of the next run. It is
  stored first now. If the result backend does not answer within 5 seconds, the
  retry is sent without it, where before the task failed with an internal error
  although its retry was on the way
- `task_postrun` got a coroutine object as `retval` when an async task ended by
  a hard time limit, a `SystemExit` or `revoke(terminate=True)`
- `other.delay()` in a hook or a signal receiver of an async task raised a
  `RuntimeError`, and blocking code there stopped all tasks of the event loop
- `map()`, `starmap()` and `chunks()` of an `async def` task failed with an
  `EncodeError`, as the calls were never awaited
- `self.retry()` in a call of `map()`, `starmap()` or `chunks()` left the whole
  batch in the state `RETRY` for ever, and an automatic retry failed it. Both
  now send that call and those after it again
- A task linked to `chunks()` was never sent, because the message could not be
  encoded. It gets the list of the results
- An `async def` error callback with the arguments `(request, exc, traceback)`
  never ran
- An error in `on_retry` turned a retry that was already sent into a failure,
  and one in `on_failure` made the error callbacks run two or three times. Such
  an error is now only logged
- `aapply()` of a task whose async function is hidden by a decorator returned
  the coroutine as its result
- One `self.retry(max_retries=...)` changed the retry limit of all later runs
  of a task with `autoretry_for`
- With `worker_deduplicate_successful_tasks`, a redelivered async task blocked
  the event loop while the worker read its old state
- `raise self.replace(...)` in an eager task failed with a `TypeError`, and
  replacing it by a group, chain or chord failed under `task_always_eager`
- The error callbacks of an eager task ran twice when its replacement failed
- Two overlapping `adelay()` calls with `task_always_eager` made every later
  `result.get()` raise "Never call result.get() within a task!"
- A lock taken in an overridden `Task.apply_async()`, as in celery-once and
  celery-singleton, was skipped by `adelay()` and by every task that async code
  sent
- Revoking a task failed with a result backend from another package whose
  `_store_result()` does not take `overwrite_only`
- An `ExceptionGroup` reached the client as a plain `Exception` without the
  exceptions in it. This also holds for a subclass with a constructor of its
  own
- `async def on_failure` and `after_return` never ran when a task ended by its
  hard time limit, and an error in a plain one left the message without an ack
- A task that `task_retry_on_worker_lost` sends again could stay in the state
  `RETRY`, stored over the outcome of the next run
- A message whose serializer is not installed on the worker, such as YAML
  without PyYAML, was acknowledged and lost. It is rejected, so a dead-letter
  queue gets it
- OpenTelemetry's instrumentation for Celery reports failed tasks. It checks
  for `billiard.einfo.ExceptionInfo`, so `celery.exceptions.ExceptionInfo`
  derives from that class if `billiard` is installed. The instrumentation also
  needs `instrument(skip_dep_check=True)`, because it looks for the package
  `celery`.
- Async tasks run on the event loop when Sentry's Celery integration is in use.
  It puts a plain function in front of the body of a task, so the worker took
  each task for a sync one and ran it in a thread. The migration guide shows
  how to report the failures of async tasks to Sentry.

#### Canvases

- A chord whose header tasks all end in a chord with an empty group as its
  body, such as `chord([chord([task.s()], group())], body)`, runs its body with
  an empty list for each of them. The body never ran
- The results of a group inside the header of a chord keep their order when the
  header comes from a generator or holds groups in groups. The members of the
  inner group came last to first
- A chord header from a generator, with chains in it that end in a group, gives
  the body one list for each of those groups. With the Redis and PostgreSQL
  result backends the body got all results in one flat list, in an order that
  changed from run to run
- A chord in a generator header that fails and has a group as its body fails
  the outer chord. With the Redis and PostgreSQL result backends the outer
  chord never finished
- Sending a chord whose body is a chain with a group in it no longer raises
  `AttributeError: 'list' object has no attribute 'options'` when that group
  holds a chord and another chord follows it
- `chain.freeze()` gives a chain with several groups the ids it is sent with.
  `get()` on the frozen result of some of these chains blocked for ever
- `result.parent` of a chain with several groups leads through every group. The
  results of the groups in the middle were missing. A `chunks(...)` at the
  start of a chord body is still not among the parents
- `chain.from_dict()`, and with it every chain that was stored as JSON or
  passed to a task, keeps `immutable` and the arguments set on the chain
- `route_name` given to `apply_async()` of a signature or of `chunks(...)`
  picks the route. It was ignored
- `chord.clone(kwargs=...)` gives the keyword arguments to the header tasks. A
  worker never got them, and eager mode dropped the positional ones as well
- An errback that is a chain runs when its first task takes one argument, and
  gets the id of the failed task. The chain was sent with the request, the
  exception and the traceback, which JSON can't encode, so nothing ran
- `add_to_chord()` works with a group, a chord and a chain that ends in one of
  them. The body started without their results, or never. A task that is added
  to a chord with a group in its header no longer gets lost
- `await chain.aapply_async()` in eager mode runs the tasks on the running
  event loop. An async task that used a client or a lock of that loop failed
- Eager mode gives only the last task of a chain the id of the chain. All tasks
  of a chain that was frozen, was a member of a group or was sent with
  `task_id` ran with one id, so their stored results replaced each other
- Eager mode uses the arguments that are set on a chain itself
- A step after `chunks(...)` gets the list of the results in eager mode as
  well. It got a `GroupResult`
- An eager group with a chain that ends in a group no longer needs a connection
  to the result backend (upstream #10750)
- In a process with two apps, the tasks of a group in a group that comes from a
  dict or from JSON are sent through the app that was asked for, not through
  the current one
- Sending chords that are nested deeply no longer copies every task once for
  each level. A chord nested 32 deep takes 55 ms to send, not 190 ms

#### Results

- With redis-py 8, more than 100 async tasks that ended together raised
  `MaxConnectionsError`, and their chords never ran the body. More than 100
  `aget()` at once failed too. A call of the async result client now waits for
  a free connection, for up to `redis_socket_timeout` seconds, and there is no
  limit for the sync client unless `redis_max_connections` sets one
- `aget()` of a group raises the first failure when it arrives, as `get()`
  does. It waited for the slowest task, or ended in a `TimeoutError`
- A `sentinel://` result backend with valkey-py raised a `TypeError` on every
  call
- `get()` and `aget()` wait through an outage of the result backend of up to 20
  seconds, as in Celery. They raised the error of the connection at once
- Sending a chord while the Redis result backend was away for a moment raised
  the error of the connection at once, and a task that replaced itself with a
  chord failed. Sending a chord and `add_to_chord()` now try again for up to 20
  seconds, as in Celery, and `aadd_to_chord()` no longer blocks the event loop
  meanwhile
- `get(timeout=...)` ends at its timeout when Redis accepts the call and never
  answers. It waited for up to `redis_socket_timeout` seconds, 120 by default.
  With `result_backend_always_retry` it waited through any outage until the
  server was back
- Clients of Celery 5.x can wait for results that celery-asyncio workers store
  on Redis. They waited for ever, unless the result was there before the wait
  began
- `except TimeLimitExceeded`, `SoftTimeLimitExceeded`, `WorkerLostError` and
  `Terminated` match a failure that a Celery 5.x worker stored. With JSON the
  error had another class of the same name, and with pickle the result could
  not be read
- A callback that is chained to `result.then(first)` gets what `first`
  returned, and not the result. No callback runs again when the result becomes
  ready twice
- A `ResultSet` that holds the same result twice returns its value twice. One
  of the two was `None`
- `aget(interval=None)` raised a `TypeError`
- `get()` and `aget()` of an `EagerResult` ignored `callback`
- A `result_expires` of less than one second kept the results for ever. It
  counts as one second now
- A retry that ran again very fast could log the error "Dropped duplicate
  result write"
- The Redis result backend no longer calls `setex()`, which redis-py deprecates
- A credential provider of valkey-py was refused by a `valkey://` result
  backend when redis-py was installed too
- A chord on Redis was lost when the worker that was about to start its body
  died and its last task ran again within a few seconds. That task now waits
  until the claim of the dead worker runs out, for at most 7 seconds
- A chord that is sent again as soon as its last run failed could stay open for
  ever with the cache and filesystem result backends
- A chord with an `ignore_result` task in its header never ran its body with
  the filesystem result backend, and failed with the cache backend. The body
  gets what that task returned, as on Redis and PostgreSQL. It is deleted with
  the chord
- With the cache result backend a frozen chord that was sent again ran its body
  with the results of its last run
- With the cache and filesystem result backends each `aget()` held a thread of
  the executor, also after it was cancelled, so many waits blocked all other
  calls

#### Worker

- `celery worker --purge` ended the worker at startup, and `app.control.purge()`
  failed, when RabbitMQ did not have the queue yet. The queue is now declared
  first, as in Celery
- Stopping a sync task by a time limit, `revoke(terminate=True)` or a cold
  shutdown could freeze the whole worker, most often on free-threaded Python:
  when it hit the task while it wrote a log line, the lock of the log handler
  stayed locked, and every thread that logged after that waited for ever. The
  worker now releases such a lock when the task ends. It also releases a
  `threading.RLock` that the interrupted function itself uses, as a variable or
  an attribute of one, unless the task catches the soft limit and returns
  normally. A plain `threading.Lock` or a `queue.Queue` can still stay locked
- A sync task that raised a `CancelledError` was reported as `WorkerLostError`,
  so with `task_acks_late` and `task_reject_on_worker_lost` it ran again and
  again. It now fails once, with a `TaskError` that names the `CancelledError`
- `sys.exit()` or a `KeyboardInterrupt` in a child coroutine of an async task,
  such as one started by `asyncio.gather()`, ended the event loop of its loop
  worker: the worker went on taking async tasks and never ran another one. The
  task that awaits the child now fails with `WorkerLostError`, and the loop
  goes on
- An `acks_late` task that raised `MemoryError` was stored as failed but never
  acknowledged. Each one held a prefetch slot until the worker stopped taking
  tasks, and ran again after a restart. It is now acknowledged as any other
  failed task
- An async task that caught every cancel while the worker stopped was stored as
  failed with an internal `ValueError` about a context variable. It is now
  reported as cancelled, and the worker logs that it did not stop
- An async task blocked in `asyncio.to_thread()` held up the shutdown of the
  worker until the call returned, also after the hard time limit. The worker
  now waits 2 seconds for such a call and then exits
- Pressing Ctrl+C again to force a worker out of a cold shutdown still waited
  for the running sync tasks. The worker now exits at once
- `revoke(terminate=True)` and `inspect query_task` could not find a task that
  runs again after `retry()`, when its retry had arrived before the first run
  was reported as done
- A worker started with `python -m celery` could not import the modules of its
  project after it had restarted itself for `worker_max_tasks_per_child`
- A worker started with `--purge` emptied its queues again at each restart of
  its own
- A worker with `--uid` or a relative `--workdir` ended instead of restarting
  itself
- `SIGTERM` and `SIGQUIT` were lost while a worker restarted itself, so a
  container had to be killed. `SIGQUIT` was also lost while a container started
- `celery worker -DE` and `CELERY_WORKER_DETACH=1` started new processes
  without end
- Tasks could no longer print after the worker had got a `SIGHUP`
- `inspect reserved` and `query_task` show the tasks that wait for their rate
  limit, and a rate set with `control.rate_limit` reaches them
- A worker that had many tasks with an `eta` or `countdown` ended with a
  prefetch count below its initial value when the count had been capped
- A worker that waited for its last tasks before a restart took new ones after
  it had lost the broker connection, and on a busy queue never restarted. The
  same happened with `control.add_consumer`
- `SIGTERM` during a broker outage took up to 30 seconds to have an effect
- `delay()` works in a receiver of `worker_ready`, `celeryd_after_setup`,
  `task_received` and the other signals that a worker sends on its event loop.
  The error was only logged, and the task was never sent. It also works in a
  receiver of `before_task_publish` or `after_task_publish` when the task is
  sent with `adelay()`, or by another receiver
- `celery worker -- worker_prefetch_multiplier=2` had no effect, nor had the
  other settings that also have an option of their own
- `celery worker -D --pidfile %n.pid` on a node that runs already says that the
  file exists. It ended without a message
- `celery worker --help` shows `%h` and not `%%h`
- `celery control time_limit` with something that is not a number, and `celery
  call --serializer` with an unknown name, say what is wrong. They printed a
  traceback
- `inspect().aping(destination=...)` changed the destination of other requests
  made with the same object while it waited
- `control.time_limit()` had no effect on a running worker, which answered that
  the new limits were set. They apply to the tasks that start after it
- `control.add_consumer()` made a classic queue also with
  `task_create_missing_queue_type="quorum"`. RabbitMQ then refused either the
  worker or the clients. It follows `task_create_missing_queue_exchange_type`
  too
- The warnings about `worker_cancel_long_running_tasks_on_connection_loss` and
  `broker_connection_retry` announced changes for Celery 6.0 that did not come
- `control.disable_events()` had no effect on a worker that was started with
  `-E`
- `control.revoke_by_stamped_headers(..., reply=True)` returns the error that a
  worker answers with. It raised `KeyError`

#### Beat

- In the hour that comes twice in autumn a `crontab` could be due at each tick,
  and beat sent thousands of messages. In that hour each local time now runs
  once, and a schedule for all hours of the day, such as `*/5 * * * *`, runs in
  both passes of the hour, where it paused for an hour. In spring a time that
  the clock skips runs as much later as the clock jumped
- `LocalTimezone`, which stands in when the time zone of the host cannot be
  read, had the wrong offset around a clock change, and in zones that changed
  their standard time
- A Redis or PostgreSQL that stopped answering without closing the connection
  stopped all schedules until the operating system gave the connection up. Beat
  now waits at most 30 seconds for a publish and tries the entry again over a
  new connection. Over RabbitMQ it goes on with the other entries after 30
  seconds, but keeps the connection until the heartbeat fails, so that a memory
  or disk alarm does not multiply the messages: each run has one when the alarm
  ends
- With two apps in one process, `celery beat` read the crontabs of its schedule
  file in the time zone of the app that was created last
- `celery beat` failed at each start when a stored entry used a schedule class
  that was renamed or moved. It now warns and creates the stored schedule again
  from `beat_schedule`
- `crontab.from_string()` refused two spaces or a tab between the fields
- `schedule.is_due()` raised an `OverflowError` for a `last_run_at` of
  `datetime.min` in zones such as America/New_York

#### kombu

- A task that was routed to a `Broadcast` queue by its name reached only one
  worker, or raised a `ChannelPreconditionFailed` on RabbitMQ
- `Queue(name, [binding(...), binding(...)])` from the routing guide of Celery
  failed with an `AttributeError`, and `Queue(bindings=...)` with a `TypeError`
- `task_queues` as a dictionary and `control.add_consumer()` refused or ignored
  `exchange_durable`, `queue_durable`, `exchange_auto_delete`,
  `queue_auto_delete`, `exchange_arguments`, `delivery_mode`, `binding_key` and
  `bindings`
- `delivery_mode="persistent"` and `"transient"`, also in an `Exchange` and in
  `task_default_delivery_mode`, raised a `ValueError` on RabbitMQ
- `Producer.publish()` ignored `content_type`, `content_encoding`, `mandatory`,
  `timeout` and `confirm_timeout`. A `mandatory` message that RabbitMQ cannot
  route goes to `on_return`, or raises an `UnroutableError`
- `delivery_info` of a message named no exchange, and the queue instead of the
  routing key, on all brokers but RabbitMQ. A retry of a task goes through the
  exchange and with the routing key of the first message again
- A plain function as a callback of a `Consumer`, `ConsumerMixin` or
  `ConsumerStep` can call `message.ack()` without `await`. The message was
  never acknowledged. The hooks of a `ConsumerMixin` can be plain functions too
- `Queue(no_ack=True)` and `consumer_arguments`, for example the `x-priority`
  of RabbitMQ, had no effect
- `Queue(queue_arguments=d, max_priority=3)` wrote the limit into `d`, so the
  next queue with the same dictionary had it too
- `control.add_consumer()` with the name of a `Broadcast` queue consumed from
  an ordinary queue of that name, or failed on RabbitMQ. It could not undo
  `control.cancel_consumer()`
- `exchange_type` in a route or in `apply_async()` raised an `AttributeError`
  with a queue that has no exchange
- No broker could be used on Windows, because kombu imported all transports and
  the one for the filesystem needs `fcntl`. That one still does not work there
- Filesystem transport: messages that a killed worker held, and a message whose
  reader was cancelled, stayed in `inflight` for ever. They go back to their
  queue after about 10 seconds
- Filesystem transport: a consumer could read a message before it was
  completely written
- Filesystem and memory transports ignored the prefetch count, so the first
  worker took the whole queue
- Filesystem and memory transports delivered a message twice to a queue with
  two bindings that both match
- Filesystem and memory transports kept closed channels in memory until the
  connection was closed
- The topic pattern `#.#` did not match a routing key of one word

#### RabbitMQ

- One publish that RabbitMQ refused, for example to a queue declared with other
  arguments or to a missing exchange, failed other publishes of the same
  connection with its error, or sent them twice. The error now goes only to the
  publish that caused it, which is not repeated either, because the broker
  gives the same answer again. Only the first refusal for want of a permission
  can still disturb others, once for each exchange and connection
- With `pickle`, `msgpack` or `yaml` as the serializer, each task logged
  `Refusing to deserialize disabled content` as an error although
  `accept_content` allowed it
- A consumer on a missing queue, or an exchange that somebody else deleted,
  left a RabbitMQ channel unable to work until the process ended. The exchange
  and its bindings are declared again
- A publish to an auto-delete exchange that was declared again got a 404,
  because the channel believed that the exchange was still there
- A message was lost until the channel closed if `drain_events()` was cancelled
  in the moment it arrived
- An exchange of a type that a RabbitMQ plugin adds, such as
  `x-delayed-message`, was declared as `direct`
- `ssl=True` crashed the RabbitMQ transport
- A `heartbeat` of 10.5 or `None` turned the heartbeats of RabbitMQ off, and a
  `connection_timeout` of `None` raised an error
- `basic_recover()` on RabbitMQ delivered messages twice that had arrived but
  not been handed out yet
- Closing a connection to RabbitMQ could lose a message that one channel had
  not acknowledged, if another channel consumed the same queue with `no_ack`
- The RabbitMQ transport dropped the `user_id` of a message, on publish and on
  receipt
- A consumer with `accept` refused each RabbitMQ message without a content
  type, for example one from the management UI. It gets the text as it is
- A worker on RabbitMQ no longer keeps events that a deleted queue missed, and
  sends no event twice for it. Workers that stopped at the same time printed
  warnings about it.

#### Valkey and Redis

- On Valkey/Redis a task with a `countdown` or an `eta` of more than 60 seconds
  started up to 60 seconds late with the default settings. Workers now look
  again at the moment when the next task is due
- On Valkey/Redis each worker released at most 1000 delayed tasks per queue and
  minute, and tasks that had waited in the queue for longer than the visibility
  timeout used up the same number. There is no limit any more
- On Valkey/Redis a publish that was sent again because the reply to it got
  lost put the task into the queue twice
- On Valkey/Redis a message that a consumer sent on with the properties of the
  original was lost when the original was acknowledged
- On Valkey/Redis an `x-message-ttl` below one second deleted the messages at
  once
- On Valkey/Redis the first consumer of an auto-delete queue that closed
  deleted the queue with all its messages, also while other workers still
  consumed it. So did a producer that had declared it
- On Valkey/Redis a deleted queue kept its bindings, so later messages to its
  exchange filled it again, and nothing removed them. The same happened to the
  reply of a worker that came after the timeout of `inspect` or `control`
- On Valkey/Redis `celery purge` and `queue_purge()` also deleted the tasks
  that were running, so that they were lost if they had to run again. They were
  not in the reported number, and neither were the waiting tasks with a
  `countdown` or an `eta`, which still go
- On Valkey/Redis deleting or purging a queue with very many messages held up
  the server and could run out of memory
- On Valkey/Redis a queue with two bindings that both match a message got it
  twice
- On Valkey/Redis a message to a topic or fanout exchange went nowhere if
  another channel of the connection had declared the exchange
- On Valkey/Redis the `priority` of a message below 0 or above 255 stays within
  the limits also when the message is requeued
- On Valkey/Redis a worker with a backlog of tasks read about one control
  command per second, so `inspect`, `ping` and `revoke` came late or got no
  answer
- On Valkey/Redis only the first of two queues that one connection consumes on
  the same fanout exchange got messages
- On Valkey/Redis up to 100 tasks that had just finished ran again when the
  connection dropped while they were acknowledged. The worker now sends the
  acknowledgements again
- On Valkey/Redis a worker that stopped while the server was unreachable waited
  up to 15 seconds for each unacknowledged message
- On Valkey/Redis transport options that only Celery knows, such as
  `priority_steps` or `queue_order_strategy`, failed each publish with a
  `TypeError`. Now a warning says that they have no effect
- On Valkey/Redis the transport option `socket_timeout=None` raised a
  `TypeError`
- `redis+socket://` works as broker URL again, and so does `valkey+socket://`
- On Valkey/Redis a publish to a queue whose key belongs to another program
  raises an `OperationalError` that says so, and no `WRONGTYPE` error
- On Valkey/Redis each lost connection logged a traceback for the auto-delete
  queue of the control commands, and one line for each unacknowledged message
- On Valkey/Redis tasks that a worker took in the moment its connection broke
  started up to 6 minutes late, when the visibility timeout was over. The
  worker now puts them back once the server answers again. This does not help
  if the worker was idle and the answer with its next task got lost, or if it
  ended
- On Valkey/Redis finished tasks were not acknowledged and ran again after the
  visibility timeout if the event loop used `asyncio.eager_task_factory`

#### PostgreSQL

- A chord with PostgreSQL as the result backend never ended when the worker
  that ran its last header task died before it had sent the body. Another
  worker now sends it when it gets the last header task again
- A chord failed on PostgreSQL when a header task that had succeeded ran again
  and failed the second time
- `add_to_chord()` failed on PostgreSQL when the connection was lost before the
  reply, and calling it again counted the task twice, so the body of the chord
  never ran
- A worker hung and ignored SIGTERM when its PostgreSQL server vanished without
  closing the connection. When it has no task left to wait for, it now stops
  within about 20 seconds
- A PostgreSQL server that was read-only for a moment, as during a failover,
  ended the worker with exit code 1
- On a busy worker the heartbeat of the PostgreSQL transport could deadlock
  with acknowledgements, and finished tasks ran again
- A PostgreSQL URL with several hosts stopped the worker at the start, and
  `Connection.info()` raised a `ValueError` for it
- The first publish after a restart of the PostgreSQL server failed
- The unacknowledged messages of a channel that was closed after its PostgreSQL
  connections were cut came back only after the visibility timeout
- `postgresql+psycopg2://` as the result backend showed the password in the
  error message, and so did a password with an unescaped `%`. The message now
  says which scheme to use, also for the broker
- `delay()` blocked for up to 40 seconds with a wrong PostgreSQL password or a
  server that was down, and the error did not name the reason
- `get(timeout=1)` took 10 seconds or more while the PostgreSQL server was down
- With `worker_prefetch_multiplier = 0`, a worker on PostgreSQL stopped at 100
  unacknowledged messages
- Every chord failed when the default isolation level of the PostgreSQL
  database was above `READ COMMITTED`
- A `table_prefix` of the PostgreSQL result backend that is too long says so.
  Before, it failed with an unclear error from the database
- A message published to a fanout or topic exchange that another channel of the
  same PostgreSQL connection had declared was routed as if the exchange were
  direct
- An acknowledging and a `no_ack` consumer of one PostgreSQL queue on the same
  channel lost messages or received them twice
- Fanout messages that push out older ones in a PostgreSQL channel nobody reads
  were dropped without a warning
- With `result_expires` set to 0, `celery beat` never scheduled the cleanup of
  the PostgreSQL result backend, so finished chords and failed results with an
  expiry of their own were never deleted
- With `asyncio.eager_task_factory` set, acknowledged PostgreSQL messages came
  back after the visibility timeout, and storing a result on Redis or Valkey
  raised an `IndexError`

## v6.0.0a9

### Added

- `group.apply_async()` and `aapply_async()` raised
  `TypeError: Cannot add link to group` for `link_error`. The option now goes to
  each task of the group and replaces the errbacks the task has, as it does for
  a single task. `link` is still refused (upstream #4281)
- `task_repr_maxlevels` sets how many levels of nested arguments the logs and
  the events show. The default stays 3, and 0 or `None` means no limit. The
  setting was accepted before and did nothing (upstream #10371)
- `redis_client_name` and `redis_backend_credential_provider` have a default of
  `None`. Reading them from `app.conf` raised `AttributeError` when they were
  not set
- `Scheduler.producer` exists again. It is `None`, because each publish finds
  its own connection. A scheduler written for Celery that passes it to
  `apply_entry()` works
- `from kombu.utils import reprkwargs` works, as in kombu
- `Queue.as_dict()` also returns `no_declare`, `expires`, `message_ttl`,
  `max_length`, `max_length_bytes`, `max_priority` and `consumer_arguments`,
  and `Queue.from_dict()` rebuilds the queue from it (upstream kombu #2580 and
  #2942)
- `kombu.transport.valkey_redis` and the Valkey/Redis result backend follow a
  redis-py `StreamingCredentialProvider`, such as the one of `redis-entraid`.
  Each new token is sent on the open connections. Before, the server closed
  them when the old token ran out. This needs redis-py: valkey-py cannot
  replace the credentials of an open connection

### Changed

- `clone()` of a group and of a chain now clones the tasks too, and gives
  `args` and `kwargs` to the tasks that run first. A chord among them gets only
  the `args`. A chord with a group as its header no longer shares the tasks with
  that group. Code that changed a task through the original group after it had
  built the chord must change the chord's own tasks
- An option of `None` given to `apply_async()` of a group, chain or chord no
  longer replaces the option set on the canvas, as for a single task
- `self.request.children` stays empty in a task that ignores its result, unless
  `store_errors_even_if_ignored` is set
- `app.backend.async_client` of the Redis and Valkey result backends is the client
  of the running event loop. It raises `RuntimeError` when no loop runs, and
  it can no longer be assigned. `redis_max_connections` limits the connections
  of each event loop, not of each thread
- `on_failure` and `after_return` run for a task that fails with
  `task_eager_propagates` or `apply(throw=True)`. The error still goes to the
  caller, and an error of these hooks is only logged
- A `task_prerun` receiver that raises `Reject`, `Ignore` or `Retry` stops the
  task: the body does not run, and the task ends as if the body had raised it.
  A `task.retry()` there with no retries left fails the task. The exception was
  only logged, and the task ran
- A path in `task_annotations` to a class that the module does not have raises
  an error when the task is bound. It was ignored, so for example a rate limit
  set there did not apply (upstream #10774)
- `task_default_priority` applies to `send_task()` with a name that the sending
  process does not know
- `crontab` refuses an expression of which it dropped a part before:
  `"10-20-30"` was read as `"10-20"`, and `"1-5 / 2"` as `"1-5"`
- **Upgrade note:** a `Queue` in `task_queues` without a `routing_key` is bound
  with `task_default_routing_key`, as in Celery 5. It was bound with its own
  name, so a task sent with the default key did not arrive. The setting
  defaults to `task_default_queue`. Queues in the dict form keep their name as
  the key. The change matters when several `Queue` objects without a key share
  an exchange, which can also be the default one:
  - On a shared topic exchange every task sent to one of these queues reaches
    all of them and runs once for each, also a task sent with `queue="a"`
  - On a shared direct exchange a task sent with that exchange and the default
    key reaches all of them. A task sent with `queue="a"` still reaches only
    `a`
  - On a new broker a task sent with that exchange and `routing_key="a"` no
    longer reaches queue `a`. An existing broker keeps the old binding beside
    the new one

  To keep the old routing, give each queue its key:
  `Queue("a", exchange, routing_key="a")`
- `Connection.as_uri()`, `info()` and `repr()` show the path of a URL as it was
  written: the RabbitMQ virtual host `%2F` stays `%2F`. A URL that cannot be
  read is shown as `<unparsable url>`, where `as_uri()` raised `ValueError`
- On Redis and Valkey, a message in a queue with `x-expires` or
  `queue_expires` has a TTL of twice that time plus seven days. Processes of
  this release renew it when they declare the queue and regularly while they
  run. Older releases do not renew it, although they keep the queue. After a
  rollback, or while old workers run beside new producers, a message that waits
  longer than the TTL is lost, unless a process of this release declares the
  queue within that time
- A process with a shorter `queue_expires` or `x-expires` than another one no
  longer shortens the time of a queue on Redis and Valkey. A lower value
  applies when the old time is over
- `LRUCache` raises `ValueError` for a negative limit
- Workers now look for each other at start (mingle) with every URL of a RabbitMQ
  or Redis/Valkey broker and with PostgreSQL, not only with `amqp://` and
  `redis://`. The start, and each reconnect to the broker, takes about one second
  longer there. `--without-mingle` turns it off. With `amqps://`, `rediss://`,
  `valkey://` and `valkeys://` they also follow each other's events (gossip),
  which `--without-gossip` turns off
- The PostgreSQL result backend checks a connection when it takes it from its
  pool, which costs one short round trip per operation. While the server is
  down, a call now waits up to 30 seconds for a connection and then raises
  `psycopg_pool.PoolTimeout`. Before, some calls failed at once with the error
  of the broken connection. A sync call inside a running event loop blocks the
  loop for that time, from the first call of the outage on
- `add_consumer()` and `cancel_consumer()` in `celery.worker.control` are
  coroutines. A program that calls them directly has to await them. Remote
  control through `app.control` stays the same
- `result_backend_always_retry` now also covers `await result.aget()`,
  `forget()`, checking whether a result exists, and saving, restoring and
  deleting a group, both sync and async. Before, it covered only storing a
  result and the sync read. With the setting on and the default
  `result_backend_max_retries`, such a call waits as long as the backend is
  down. `get()` and `aget()` of a group still raise the connection error
- `result_chord_join_timeout` no longer limits the join of a chord with a group
  in its header on Valkey/Redis and PostgreSQL, as no task waits for other
  results there. It still limits the join on the other backends and sets the
  lease on the start of a chord's body
- When a task of a group inside a chord header fails, the chord on Valkey/Redis
  and PostgreSQL now fails with the error of that task, as it does for every
  other header task. Before, it was `ChordError("Join error: ...")`

### Fixed

- A chain that is sent twice gets a new id each time. The first send left its id
  in the chain, so `workflow.delay()` a second time returned the result of the
  first run, and both runs wrote to the same key. A chain that you froze
  yourself keeps its ids (upstream #11239)
- A chain that ends in a group no longer waits for ever when an earlier step
  fails. The failure was stored under the id of the group and not for its
  members, so `get()` on the result blocked, and as a chord header the chain kept
  the body from running without an error (upstream #11223)
- A chord inside the header of another chord fails the outer chord when its own
  header fails. The outer chord stayed `PENDING`, in most forms without an
  errback. An errback that is linked to the outer chord now runs once, with the
  id of the outer body, unless `task_allow_error_cb_on_chord_header` also links
  it to the header tasks. It ran for the inner chord only, more than once or not
  at all. Upgrade the workers before the processes that send such chords, as an
  older worker runs no errback for them (upstream #10784)
- A chord whose header task ends in a group with another chord in it, such as
  `chain(a, group(chord([b], c), d))`, no longer stays `PENDING` after every
  task has succeeded
- A chord header task that replaces itself with a chord returns its result to
  the outer chord when the body of the new chord is a chain, a group or a chord.
  The outer chord stayed `PENDING`, although every task had succeeded
- `chord.set_immutable()` works on a chord that was frozen, where it raised
  `AttributeError`
- `chunks` ignored its own options: `add.chunks(...).set(queue="q")` went to the
  default queue, and `countdown`, `priority`, `expires` and a frozen id were
  lost as well. They are now used if the `chunks` is sent on its own or through
  `.group()`, but a `link` is still dropped. Inside a group, chain or chord, or
  after JSON, only the task that sends the chunks gets the options, and the
  chunks still go to the default queue
- Changing one signature could change another. Signatures made with
  `sig.replace(...)` or from one dict shared their ids, arguments and tasks, a
  group or chain used the list of the caller, and `link()` added to a list given
  to several signatures. Each signature now has its own (upstream #5193, #11190)
- `self.replace()` with a chain added the callbacks of the running task to the
  `link` list of the last task in that chain. If the code kept that list, the
  next run called the old callbacks again. A single signature as the `link`
  raised `AttributeError`
- `clone(args, kwargs)` of a chain lost both, and so did
  `chain(group(...)).apply_async(args, kwargs)`. The first tasks now get them. A
  chain that begins with a chord passes on only the `args`
- Stamps leaked: a second `link` or `link_error` also got the stamps of the
  first one, the tasks of a group added to one shared list, and clones of a task
  with a chain or group as its callback stamped the same callback
- `chord.stamp(key="value")` did not stamp the body, only a visitor did
  (upstream #10698)
- The priority set on a chord body, group or chain was lost when a worker sent
  the canvas as the next step of a chain (upstream #7517)
- `countdown` and `eta` were ignored by a chord with an empty header, so the body
  ran at once. The body now waits, unless it has a delay of its own. If the body
  is a chain or group, a delay set on its first tasks is replaced
- `result.get(callback=f, propagate=False)` and `aget()` did not call `f` when the
  result was cached already
- A signature with a callback, and any chain, group or chord, could not be sent
  with the yaml serializer: "cannot represent an object" (upstream #6901)
- A task that ignores its result kept the result objects of all tasks it sent in
  memory until it ended (upstream #11197)
- A chain built from dicts that contained a group returned another id for that
  group than the one it was frozen with
- The example for `collect()` in the API docs returned an empty list
- The question of `celery purge` and the help of `celery beat --schedule` missed a
  space between two sentences
- `asyncio.run(result.aget())` no longer fails with `RuntimeError: Event loop
  is closed` on every second call in the same thread. The same error made
  `asyncio.run(chord(...).aapply_async())` send the header tasks of a chord
  whose body then never ran. The Redis and Valkey result backends kept one async
  client per thread, but its connections only work on the event loop that
  opened them. Each event loop now has a client of its own, which is closed when
  the loop shuts down
- `result_backend_thread_safe = True` no longer loses results and chord parts in
  a worker with more than one loop worker. The loop workers shared the
  connections of one async client, and tasks failed with errors such as
  `attached to a different loop`
- A worker no longer logs `asynchronous generator is already running`, `Task was
  destroyed but it is pending!` or `Event loop is closed` errors when it shuts
  down with the PostgreSQL result backend, and the loop workers close their
  result connections. A loop worker now cancels what still runs on its event loop
  before it closes the loop, as `asyncio.run()` does
- A process that sends tasks from many short event loops no longer keeps data of
  the closed ones. With `task_send_sent_event` each `asyncio.run` left one event
  loop in memory, and loops closed without `shutdown_asyncgens()` also left
  their broker connections open
- A worker that is PID 1 of a container no longer ignores a `SIGTERM` that
  arrives while it starts. The container ran on until it was killed
- With `acks_late`, `acks_on_failure_or_timeout: False` in `task_annotations`
  rejects the message of a failed task again. The message was acknowledged and
  so did not reach a dead letter queue
- `self.retry(kwargs=...)` and `@app.task(pydantic=True)` no longer fail with
  `NameError` when the task has a type hint that is imported only under
  `TYPE_CHECKING`. An argument whose model is imported only there is not
  validated
- `task_routes` patterns with `?` or `[...]` match. Only patterns with `*` did
- `app.conf.task_routes = ...` after the first task was sent takes effect. Only
  `app.conf.update()` did
- `celery control revoke_by_stamped_headers` with several values for one header
  revokes the tasks of all of them, not only of the last one. A value can
  contain `=`
- Workers no longer look offline in `celery.events.State` when the clocks of
  the hosts differ. A task event swapped the time of the sender and of the
  receiver
- `EagerResult.get()` works inside a task, so `task.apply().get()` no longer
  raises "Never call result.get() within a task!"
- `exists()` and `aexists()` of an eager result return `True` instead of raising
  `AttributeError`
- `celery status`, `inspect` and `control` say "Could not connect to the message
  broker" when Valkey, Redis or RabbitMQ is down
- Beat goes on when the clock of the host is set back by more than a minute
  while it runs. It sent nothing until the clock had caught up. A `crontab` time
  that comes again runs again
- A tick of beat with 1,000 entries takes 0.1 to 0.4 ms instead of 0.7 to
  1.4 ms, and sending 1,000 due tasks takes less than half the time. After beat
  wrote its schedule file, a tick takes nearly as long as before (upstream
  #10167)
- A retry no longer copies the `x-death`, `x-first-death-*` and
  `x-last-death-*` headers of the message. RabbitMQ before 4.0.1 could take the
  retry for a dead letter cycle and drop it (upstream #10095)
- `override_backends` works. The setting was ignored
- `beat.cron_starting_deadline=60` on the command line is read as a number
- `strict_typing` in the configuration applies to the tasks
- `crontab(minute=None)` means every minute, and `None` works for the other
  fields too. It raised a `TypeError`
- `crontab(day_of_week="mon, wed")` works. The space before a name raised a
  `ValueError`
- A setting with a namespace, such as `CELERY_TASK_ALWAYS_EAGER`, is no longer
  reported as deprecated
- A task with positional-only arguments refuses them as keywords when it is
  sent. The worker failed the task later
- `LimitedSet(minlen=5)` without a `maxlen` no longer raises an error
- An argument that just fits the length limit no longer gets an ellipsis in logs
  and events
- `app._backend = None` drops the backend, so that the next use builds a new one
- A `Consumer` or `SimpleQueue` goes on receiving after a producer on the same
  connection had to reconnect. The reconnect opened a new channel without the
  consumers, and `drain_events()` waited for ever without an error. A consumer
  whose own callback publishes and reconnects goes on as well; on Redis that
  publish waited for the callback it ran in. Messages that were not acked
  before the reconnect are delivered again (upstream kombu b1fa8baa3)
- Messages of an expired queue no longer stay in Redis for ever. `x-expires`
  removed the queue and its index, but not the messages
- Waiting messages of a queue with `x-expires` or `queue_expires` on Redis and
  Valkey were lost around a restart of the workers. A new process first
  prolonged the queue after half of that time, which was too late when less was
  left, and a process with a shorter time cut the queue of the others down to
  its own
- A broker URL with `ssl_cert_reqs=CERT_REQUIRED`, `CERT_OPTIONAL` or
  `CERT_NONE` works for `rediss://` and `valkeys://`, as in Celery and in the
  result backend. Only `required`, `optional` and `none` did. The option of the
  same name in `broker_transport_options` also takes the constants of `ssl`
  with valkey-py
- `Queue.from_dict()` keeps the type and the options of an `Exchange` object.
  It made each exchange durable and direct
- A message with the content type `application/json; charset=utf-8` is read as
  JSON. It was refused as untrusted content
- Passwords are masked in the second and later failover URLs, in the query
  (`password`, `sslpassword`, `token`, `secret`, `api_key`), in PostgreSQL
  connection strings, and in each server of a Sentinel backend URL. The worker
  banner, `celery report`, `as_uri()`, `info()`, `repr()` and the logs showed
  them
- A broker or result URL with a raw `/`, `#` or `?` in the password no longer
  shows the start of the password in `Port could not be cast to integer value`.
  The error now says to quote these characters
- Masked URLs with an IPv6 host keep the brackets around it
- `zoneinfo` finds its zones on Windows and in very small images: `tzdata` is a
  dependency now, as in Celery
- The first wait of a connection or publish retry is no longer than
  `interval_max`. A larger `interval_start` was used as it was
- The YAML serializer reads `memoryview` and `bytearray` bodies
- `retry_over_time(timeout=...)` ends when the time is up. It could wait one
  more interval
- Bodies compressed with real gzip can be read. Only the zlib format was, under
  the same content type
- `register_type()` for a subclass wins over the one for its base class,
  whatever the order they were registered in
- `Producer.publish(reply_to=Queue(...))` sends the name of the queue. It
  raised `TypeError`
- `exchange_delete()` on Redis and Valkey also forgets the bindings in this
  process. The next publish brought them back
- `delivery_info["redelivered"]` is set on the memory and filesystem transports
- On the filesystem transport, a problem with the control folder raises
  `ChannelError`, and two connections with different control folders no longer
  share the types of their exchanges
- `LRUCache` keeps its limit and gets a lock of its own when it is copied or
  merged with `|`, counts an overwritten key as recently used, and `incr()`
  keeps the entry when its value is not a number
- `LamportClock.sort_heap()` returns the event with the lowest process id when
  all events have the same clock value. It left the last one out
- `version_string_as_tuple()` reads versions with build metadata, such as
  `4.0.0+beta.2.6.g65c3daf`
- On RabbitMQ, a task is no longer lost after the broker closes the worker's
  channel. The transport opened a new channel without a word, and the ack of a
  task from the old one then acknowledged another message, which never ran if
  the worker stopped before it got to it. The worker now restarts its consumer,
  as after a lost connection, and the broker sends the open messages again. The
  new channel gets the prefetch count too, where the broker used to send the
  whole queue at once
- `app.control.add_consumer()` and `celery control add_consumer` answer with the
  error when the broker refuses the queue, for example because it exists with
  other arguments. They answered "ok", and the refusal closed the channel under
  the running tasks. `cancel_consumer` also answers only after it is done
- On RabbitMQ, a worker consumes again after a queue of its own is deleted and
  created again, and after the broker stops a consumer whose message stayed
  unacknowledged for too long, which quorum queues do after 30 minutes. It
  took no more tasks until a restart, but still answered `inspect ping`
- On RabbitMQ, a worker with `eta`, `countdown` or retry tasks no longer takes
  far more messages than its prefetch count allows. Each change of the count
  gave it a full new window, so one worker could take a whole classic queue
  while the others had nothing to do. For one queue the management UI can now
  show up to four consumers of a worker, whose prefetch counts add up, and a
  quorum queue also counts cancelled ones until their messages are acked
- A RabbitMQ queue with `x-single-active-consumer` stays with its worker when
  that worker gets tasks with an `eta` or `countdown` or finishes tasks after a
  reconnect. Each of them could pass the queue to a waiting worker while the
  first one still ran tasks. A worker that uses the queue with `no_declare`
  passes it on less often than before, but still does
- On RabbitMQ, a waiting `drain_events()` returns when its channel is closed, and
  the next call on that channel raises a channel error. Both waited forever
- On RabbitMQ, a loop that calls `ensure_connection()` after an error from
  `drain_events()` no longer blocks the event loop forever when the connection is
  cut while another task publishes on it. Both calls took the dead connection for
  a live one, and never let the event loop report the loss
- On RabbitMQ, a worker with a `Broadcast` or another auto-delete queue no
  longer stops with "NOT_FOUND - no queue" at the first task with an `eta` or
  `countdown`, and again after each restart
- On RabbitMQ, a worker no longer exits with "RESOURCE_LOCKED - cannot obtain
  exclusive access to locked queue" after it loses its connection or restarts
  under the same node name. The broker can keep the control queue locked for a
  few minutes. The worker logs a warning, runs tasks and answers control
  commands once the queue is free. If the queue is still locked after five
  minutes, it logs an error that names the likely cause, a second worker with
  the same node name
- Two `inspect` or `control` calls in a row on RabbitMQ no longer fail at random
  with `ChannelLockedResource`. Each connection gets a reply queue with a new
  name
- A worker on RabbitMQ could stop with `ChannelLockedResource` after a lost
  connection, because it declared the reply queue of its startup sync again. The
  reply queue of an `inspect` or `control` call is now dropped, on every broker,
  when the call ends
- A task that its hard time limit put back into the queue (`task_acks_late` with
  `task_acks_on_timeout` off) was reported as failed first: `get()` raised
  `TimeLimitExceeded`, a chord ran its errback, and errbacks and `task_failure`
  ran, for a task that then ran again and could succeed. Nothing is reported
  for such a run now (upstream a651e086b)
- An async task that ended with an exception that is not an `Exception`, such
  as one that derives from `BaseException` directly or a `BaseExceptionGroup`,
  never ended for its caller: nothing was stored, `get()` and a chord waited
  for ever, and the worker listed the task as active until it stopped. It now
  fails with `WorkerLostError`, as a sync task does (upstream 13d88ca82)
- A sync task whose `on_success` handler, or other code that runs after the
  result is stored, raised such an exception was stored as `FAILURE` over its
  result. It is reported as succeeded, as for `SystemExit`
- A revoked task ran anyway when the worker had already handed it to its pool,
  where it waited for a free slot. The same went for one revoked by a stamped
  header and one that passed its `expires` there. Its state went from
  `REVOKED` to `SUCCESS`, and a chord that had failed over the revoke still had
  its member run. The worker now checks again when the task gets its slot, and
  acknowledges it without running it (upstream d3548df3b)
- `revoke(terminate=True)` of an async task that waited for a slot in the pool
  left its message unacknowledged: it held a prefetch slot, stayed listed as
  reserved, and ran after the next restart of the worker
- A worker whose RabbitMQ connection had gone silent, for example after a failed
  node or a dropped NAT entry, did not stop on `SIGTERM`, and not on `SIGQUIT`
  either: it waited up to six minutes for an answer, longer than an orchestrator
  does. It now waits 5 seconds for an answer and ends about 2 seconds later. A
  running task can still be acknowledged when the broker is only slow. Redis and
  PostgreSQL have no such limit: an idle worker takes about a minute to stop on
  a silent Redis, and more than two on a silent PostgreSQL (upstream e48dc8e6d)
- During a short outage of the result backend, the time limits of a task ran on
  while it stored its state. A task that had finished in time, or had returned a
  partial result after its soft time limit, could be stored as failed. Both
  limits now leave a finished task the 20 seconds its result store may take. An
  `acks_late` task with a hard limit shorter than its soft one failed with
  `TimeLimitExceeded` without having run, where it now goes back to the queue
  (upstream 8fde6a01c)
- A sync task could stay `STARTED` for ever when its hard time limit fired during
  an outage of the result backend: the late `STARTED` replaced the stored
  failure, and `get()` never returned. The worker now stops trying to store
  `STARTED` a second before the time limit, with `result_backend_always_retry`
  as well
- A repeating timer of a custom worker bootstep stopped for good at the first
  reconnect to the broker: the worker emptied its whole timer. It now cancels
  only the entries of the lost connection (upstream 5138433e0)
- A worker that restarted itself, after `worker_max_tasks_per_child`,
  `worker_max_memory_per_child` or a stuck thread, forgot what had been revoked
  and ran a revoked task with an ETA. It now hands the revoked ids and stamps to
  the new process, without `--statedb` as well
- With a `valkey://`, `valkeys://`, `rediss://`, `amqps://` or `postgresql://`
  broker, a new worker did not learn from the others what had been revoked. With
  `valkey://`, `valkeys://` and `rediss://` the `task-sent` events of a client
  never reached a monitor either (upstream 263584bab)
- A task that ran while the worker reconnected to the broker sent no
  `task-succeeded`, `task-failed` or `task-retried` event, so Flower showed it as
  started for ever (upstream 730ab395c)
- `worker_concurrency = "auto"` ended the worker with a `TypeError`, and `-c auto`
  was refused. Both now mean the default: the pool takes its size from
  `--loop-workers`, `--loop-concurrency` and `--sync-workers` (upstream
  c174222e8)
- With `worker_deduplicate_successful_tasks`, a chord body never ran when the
  worker of a header task died between storing the result and counting it for the
  chord: the redelivered task was skipped as already done. It is still skipped,
  but counted
- With `worker_deduplicate_successful_tasks`, a redelivered task with
  `trail=False` that had already succeeded sent its callbacks and the next step
  of its chain a second time
- While Redis was read-only, as it is during a failover, the worker reconnected
  several times a second and logged more `Event worker.offline buffered` warnings
  with each try. It now waits a second before it replaces a connection that was
  lost at once
- Handlers of the `worker_shutdown` signal did not run on a cold shutdown, for
  example after `SIGQUIT` or a second `Ctrl+C`. They now run once for every
  shutdown (upstream e9239d3de)
- With `task_retry_on_worker_lost`, a task whose result is ignored stayed `RETRY`
  in the result backend after its worker was lost, although the next run
  succeeded (upstream 5d83c46eb)
- Workers in different time zones warned about each other with `Substantial drift
  ... may mean clocks are out of sync`, although their clocks were right (upstream
  6e435fc9c)
- The first calls to the PostgreSQL result backend after its server closed the
  idle connections, for example in a restart, no longer raise `AdminShutdown` or
  `OperationalError`. A waiting `get()` or `aget()` also goes on when its
  connection is cut
- A frozen chord that is sent again after one of its header tasks failed runs
  its body. On Valkey/Redis it failed at once with the old error, and on
  PostgreSQL it could fail or stay `PENDING` when it was sent again within five
  minutes (upstream #11238). This also holds when it is sent again as soon as
  its failure can be read
- The filesystem backend runs the body of a frozen chord each time the chord is
  sent, not only the first time
- Chords finish with a filesystem backend on a file system without hard links.
  The body never ran there. When a chord cannot be claimed, its body is now sent
  without the claim (upstream #11135)
- A chord with a header chain that ends in a group no longer stays `PENDING` on
  `cache+memory://` and the other key/value backends (upstream #11186)
- On the same backends only the last header task of a chord loads the saved
  header. Before, every header task loaded all of it (upstream #11176)
- A chord with a group in its header no longer fails with a `TimeoutError` on
  Valkey/Redis and PostgreSQL when the result of a header task expires before the
  last one finishes. `result_chord_expires` had no effect there
- A chord inside another chord that is sent again and fails again calls its
  errbacks again, and the outer chord fails with the new error. It kept the
  error of the first run
- `await result.aget(timeout=2)` ends at its timeout while the PostgreSQL server
  is down. It took up to 30 seconds
- Large chords finish faster on PostgreSQL. Each header task that finished
  renewed the rows of all others, which are now renewed only when they near
  their expiry
- `get()` and `aget()` of a group whose task ids are `uuid.UUID` objects no
  longer raise `KeyError` on PostgreSQL (upstream #10406)
- `group_result.then(callback)` calls back after `await group_result.aget()` on
  Valkey/Redis
- `forget()`, `aforget()` and `delete()` of the filesystem backend no longer
  raise `FileNotFoundError` for a result that does not exist, and `cleanup()`
  goes on when another process removes a file first
- A pickled filesystem backend keeps its `expires`
- With `max_retries` set to `None` in `task_publish_retry_policy` and the broker
  down, `celery.chord_unlock` no longer tries for ever to send the chord body,
  which held its worker slot (upstream #10975)
- `valkeys://` result backend URLs accept `ssl_cert_reqs=CERT_REQUIRED`,
  `CERT_OPTIONAL` and `CERT_NONE` with valkey-py, and log a warning when the
  certificate is not verified. Every connection failed with `Invalid SSL
  Certificate Requirements Flag`. The constants of the `ssl` module in
  `redis_backend_use_ssl` now also work for async calls with valkey-py, and
  `None` as `ssl_cert_reqs` there turns the check off with both client libraries
- Options in the URL of a Valkey result backend, such as `socket_timeout=5`, are
  converted to numbers when redis-py is not installed

## v6.0.0a8

### Added

- A PostgreSQL result backend: `result_backend = "postgresql://..."` (and
  `postgres://`) stores task results, saved groups and chords in PostgreSQL
  through psycopg 3, so a project running the PostgreSQL broker needs no Valkey
  or Redis for results either. Waiting callers wake through `LISTEN/NOTIFY`
  with a polling fallback, chord headers count atomically under concurrent
  workers, and `cleanup()` removes expired rows for `result_expires`,
  `result_failure_expires` and `result_chord_expires`. It supports the sync and
  async result APIs, `result_serializer`, `result_compression`,
  `result_extended` and optional `UNLOGGED` tables. Install it with the
  `postgres` extra (#82)
- A PostgreSQL transport: `broker_url = "postgresql://..."` runs Celery on a
  database the project already has, with no Valkey, Redis or RabbitMQ. Workers
  claim messages with `FOR UPDATE SKIP LOCKED` and wake through
  `LISTEN/NOTIFY`. It supports direct, topic and fanout exchanges, priorities,
  `eta`, remote control, a visibility timeout that a live worker extends, a
  delivery limit and optional `UNLOGGED` tables. Install it with the
  `postgres` extra (#66)

### Changed

- With Django, each async task of the worker runs its ORM calls and its
  thread-sensitive `sync_to_async` functions in a thread of its own, as an
  async Django view does. All async tasks shared one thread before. A worker
  can now open one database connection per running async task, so
  `loop workers x loop concurrency + sync workers` has to stay below
  `max_connections` of the server. Code that relied on the thread-sensitive
  functions of different tasks never running at the same time needs an
  executor of its own. The Django page of the docs explains both, and how to
  use a connection pool
- With Django's connection pool, `max_size` has to be at least the number of
  slots of the worker. A task that has queried once holds its connection until
  it ends, so tasks that then wait for long can leave others without one:
  "couldn't get a connection after 30.00 sec". The Django page of the docs
  shows how to give the connection back before a long wait
- With SQLite, async tasks that write at the same time can fail with "database
  is locked", because they no longer share one connection. Use
  `--loop-concurrency=1`, or `"OPTIONS": {"transaction_mode": "IMMEDIATE",
  "timeout": 20}`. An embedded worker with an in-memory test database needs a
  loop concurrency of 1

### Fixed

- Tasks that used Django's async ORM no longer log `SynchronousOnlyOperation`
  from the Django fixup when they finish. The async ORM leaves a sync
  connection wrapper with nothing open, and closing it inside the event loop
  raised, which also skipped closing the caches. Wrappers without an open
  connection are now skipped (#83)
- A running async task can finish its cleanup when the worker shuts down. The
  shutdown cancelled each running async task twice within milliseconds, and
  the second cancel hit the first `await` in the task's `finally:` block, so
  the cleanup never completed. The worker now cancels such a task once and
  gives it half a second. The same goes for a task that `revoke(terminate=True)`
  cancelled just before the shutdown. A cleanup that takes longer is cancelled
  as well, and the task is still reported once, as cancelled
- An async task stopped by `revoke(terminate=True)` stays `REVOKED`. One that
  caught the `CancelledError` and returned was stored as `SUCCESS` afterwards
  and ran its callbacks, and one whose cleanup raised was stored as `FAILURE`
  and ran its errbacks. The same applies to a task cancelled by a shutdown,
  which has one outcome and runs its errbacks once
- `app.control.shutdown()` and `celery control shutdown` shut a worker down the
  way SIGTERM does. On Redis and Valkey the command ended the worker's event
  loop instead: the process was gone after 0.1 seconds, running tasks stayed
  `PENDING`, prefetched ones waited for the visibility timeout or were stored
  as failed with "Event loop is closed", and `worker_shutdown` was not sent.
  The worker now also answers the command with "shutdown started", where
  `celery control shutdown` used to end with "No nodes replied within time
  constraint" on every broker. A worker told to stop, by the command or by a
  signal, while it drains for a restart of its own no longer restarts when its
  last task ends in that moment
- A control command of your own that raises `WorkerShutdown`, `WorkerTerminate`
  or `SystemExit` shuts the worker down on Redis and Valkey as it does on the
  other brokers. It ended the event loop there too, with the running tasks left
  `PENDING`
- A second worker started in the same process no longer stops at once because
  the first one was told to stop
- One dropped database connection no longer breaks every async task that uses
  Django's ORM until the worker is restarted. The async tasks shared a
  connection in a thread that the worker never closed, so after a database
  restart or an idle timeout each of them failed with "the connection is
  closed". The worker now closes the connections of an async task when the
  task ends, also when it fails, is revoked or hits a time limit
- Async tasks that use Django's ORM run their queries in parallel. The queries
  of all async tasks went through one thread, so twelve queries of 0.3 seconds
  took 4 seconds with a loop concurrency of 20
- One malformed message no longer stops the worker, and the next worker after
  it. On Redis an unknown `content-encoding`, broken base64 or `"headers": null`
  ended the worker with "Unrecoverable error". On RabbitMQ a task without an
  `id`, with a wrong body or with `timelimit=5` did, and the message went
  straight to the next worker. Such a message is now logged, rejected without
  requeue and announced through `task_rejected`. A dead letter exchange on a
  RabbitMQ queue receives it. Null `headers`, `properties` and
  `content-encoding` count as not set. An error of a task's own `Request` class
  or an unknown `timezone` setting is not the message's fault. It still stops
  the worker on RabbitMQ, and the message stays in the queue
- A message whose content type the worker does not accept is rejected, and an
  unknown task whose body cannot be read is stored as failed, as in Celery. Both
  were acked with nothing but a log line. Any other body that does not decode is
  still acked
- A time limit that is text or a decimal, such as `"20"`, works as in Celery. It
  failed the task
- On Redis a remote control message that could not be read stopped every worker
  that received it. It is now logged and dropped
- RabbitMQ: a delivery with a `body_encoding` header but no valid base64 body
  went back to the queue at once, over and over. The body is now delivered as it
  is
- Retrying a task sent with `serializer="pickle"` or `compression=...` over
  Valkey or Redis stopped the worker with `Incorrect padding`, and the retry was
  lost. The header that marks the first message's base64 envelope went out again
  with the retry, whose body is not encoded that way. The memory, filesystem and
  PostgreSQL transports had the same error
- A client that published many tasks at once no longer breaks for good after a
  short broker outage. Every publish that failed closed and reopened the
  connection they all share, also when another one had already reconnected.
  With ten or more publishes in flight this could leave the client on a closed
  Redis connection, where each later publish raised `AttributeError: 'NoneType'
  object has no attribute 'pipeline'` until the process restarted. The first
  failed publish now reconnects and the others use the new connection. This
  also fixes failed publishes and connections left open on RabbitMQ, and
  connections left open on PostgreSQL
- Bursts of more than 100 publishes at once on Redis no longer fail with
  `MaxConnectionsError` or send tasks twice. redis-py 8 limits its pool to 100
  connections, and the client took the error for a lost connection. A publish
  now waits until a connection is free. `max_connections` changes the limit,
  which is now 100 with valkey-py too
- On RabbitMQ, a publish at the moment the connection is lost is now retried.
  It could raise a plain `RuntimeError: <Connection ...> closed`, which the
  retry policy does not cover
- Gossip works, and so does a `ConsumerStep` of your own. A consumer step opens
  a channel for its consumers, and the worker only read the default one, so
  nothing ever arrived: no worker saw another one join, leave or get lost,
  `Signature.election()` never ran its task, a custom step never got a message,
  and on RabbitMQ the unread events piled up in the memory of the worker. The
  worker now reads the channel of every consumer step while its loop runs. A
  callback that waits or raises holds up its own step and not the tasks. On
  Valkey and Redis a worker with gossip keeps one more connection open for it
- On Valkey and Redis the events about workers also go to a second exchange,
  `<event_exchange>.worker`, and gossip reads only that one. A fanout has no
  routing keys, so every worker would otherwise read the task events of all
  workers under `-E`. Monitors such as Flower read `<event_exchange>` as before.
  A Redis ACL that lists the keys needs the new one
- `WorkerShutdown` or `WorkerTerminate` raised by the callback of a
  `ConsumerStep` stops the worker as a shutdown command does
- A `ConsumerStep` logs a warning when its callback is not `async` and leaves a
  message unacknowledged. `message.ack()` is a coroutine here, and a callback
  from classic Celery only created it
- `Signature.election()` runs its task on the worker that wins. Gossip published
  it with the blocking `apply_async()`, which raises on the event loop
- Gossip works on Valkey and Redis, where a fanout message carries the name of
  the queue and not its routing key, so election events ended in an error. Gossip
  now goes by the type of the event
- A lost Valkey or Redis connection no longer logs "Task exception was never
  retrieved" for a channel whose read had failed before it was closed
- A Valkey or Redis channel no longer keeps the tag of every fanout message that
  a `no_ack` consumer got. The tags piled up in the memory of anything that reads
  events or remote control commands for a long time
- After a lost Valkey or Redis connection a channel could stay open for good and
  log "Error in periodic expires refresh" every 5 seconds. The channels of a
  connection now close all at once, so that one which is slow or fails no
  longer keeps the others open
- An `async def` task that fails now runs its errbacks like a sync task does.
  An errback that takes only the task id was never sent, and neither was one
  that the worker does not know. The task and its chord were stored with
  "Cannot block on the background loop from inside a running event loop"
  instead of their own error. The same happened when an async task reached its
  hard time limit, raised `Reject(requeue=False)` or tried to exit the worker.
  An errback that takes the request, the exception and the traceback did run,
  but it stopped every other task on the event loop until it returned. The
  errbacks now run in a thread. For a hard time limit this includes
  `on_failure`, `after_return` and the receivers of `task_failure`
- An async task that is still reporting its outcome when the worker stops may
  now finish that. The event loop stopped after 0.5 seconds, so the message of
  an `acks_late` task was delivered again, or the task was stored as failed
  with an internal error. The worker therefore exits only after a running
  errback has returned, as it already did for sync tasks. An errback that runs
  for more than about 10 seconds longer is still finished, but the message of an
  `acks_late` task is no longer acknowledged, so the task and its errback can
  run again
- A result backend connection that drops no longer fails a chord whose header
  tasks all succeeded. Storing a result was tried again, but the chord
  bookkeeping right after it was not. The chord body was stored with "Join
  error" or never ran, and with PostgreSQL the chord could stay `PENDING`. With
  Valkey, Redis and PostgreSQL each bookkeeping step is now tried again as long
  as storing a result is, and `result_backend_always_retry` applies to it too.
  The chord body is still sent only once
- The timeout of `GroupResult.get()` and of `result_chord_join_timeout` now also
  covers a group inside the group. When a nested task had been lost, the wait
  for it never ended, and in a chord it blocked a worker thread for good
- A chord with Redis or Valkey no longer stays `PENDING` when an async header
  task reaches its time limit while the worker sends the chord body, for example
  because the broker does not answer. The body is now stored as failed

## v6.0.0a7

Sweeps of the main branches of upstream Celery and Kombu for fixes that still
apply here. The packages parted ways, but the parts that came from the same
place drifted the same way, and each entry that came out of a sweep names the
upstream commit it came from.

### Added

- `result_compression` compresses the stored result. Celery registered and
  documented the setting from 4.0 on without anything reading it, so results
  were always stored uncompressed. A task message keeps its compression method
  in a header, and a stored result has no header, so the method is written in
  front of the payload behind a marker that cannot begin the output of any
  serializer this package ships with. Reading is driven by that marker rather
  than by the setting, so a result written before compression was turned on
  stays readable and a reader without the setting can still read a compressed
  one. Only a backend that hands arbitrary bytes back unchanged honours the
  setting, which every backend that stores a result here does; one that cannot
  warns once and stores uncompressed. An unrecognised method raises
  `ImproperlyConfigured` when the backend is built (upstream 7c846b63b)
- The `task_success` signal passes `runtime` to its receivers: the time in
  seconds the task took, as the worker logs it in "Task ... succeeded in ...s"
  (upstream 261c33faa)
- A `DuplicateTaskNameWarning` is issued when an app registers a second,
  different callable under a task name that one of its own tasks already has,
  such as a closure made twice by one factory. The task decorator kept the
  first callable without a word, so calls meant for the second ran the first,
  and `register_task` replaced the task just as silently. The warning names
  both callables and points at the line that registered the second one;
  registering the same function again stays quiet, and so does a name held by
  a task of another app in a registry shared through `Celery(tasks=...)`
  (upstream ea1db4a55)
- A running sync task can be stopped, on a best-effort basis, as upstream PR
  #10491 does for Celery's `threads` pool. `revoke(terminate=True)`, a cold
  shutdown and, with `worker_cancel_long_running_tasks_on_connection_loss`, a
  lost broker connection raise an exception in the task's thread, and the task
  ends as an async one does: stored as `REVOKED`, or as `FAILURE` with
  `WorkerLostError` when a shutdown or a lost connection stopped it, or left
  unacknowledged for the broker to redeliver if it is `acks_late`. The
  exception is only raised while the task body runs. Python code stops
  immediately, while a call blocked in C code, such as a socket read, sees it
  when it returns. A warm shutdown still lets sync tasks finish. The hard time
  limit stops a sync task the same way, so its thread now counts as stuck,
  which restarts the worker, only if it is still running 2 seconds later
- `result_failure_expires` keeps a result in the `FAILURE` state for its own
  time instead of `result_expires`, for example to keep failures around longer
  for debugging. It defaults to `result_expires`, and 0 means never. Only the
  Valkey/Redis backend reads it, in its sync and async stores; another backend
  warns when it is built with the setting and expires failures like any other
  result (upstream 74dddaa92)
- `result_chord_expires` sets how long the Valkey/Redis backend keeps a chord's
  bookkeeping after the chord starts or one of its header tasks finishes. Those
  keys expired with `result_expires`, so a short `result_expires` and a header
  task that ran longer lost them mid-chord, and the body never ran and nothing
  reported an error. It defaults to `result_expires`, and 0 means never. The
  group key keeps at least `result_expires`, as it can also hold a
  `GroupResult` saved with `save()` (upstream 77529b9c4)
- A task that raised `Ignore` sent no event, so a monitor such as Flower or
  `events.State` showed it as started for good. The worker now sends
  `task-ignored`, which `events.State` records as `IGNORED`. `Task.replace`
  raises the new `Replaced`, a subclass of `Ignore`, and sends no such event,
  because the replacement keeps the task's id and sends the last one (upstream
  bffee14b2)
- A `pydantic=True` task can be called with its models, not only with dicts:
  `delay()`, `apply_async()`, their async twins, signatures and eager mode
  send each model as its `model_dump()` with the task's `pydantic_dump_kwargs`.
  Before, the serializer raised `EncodeError`. A model is dumped only if
  validating the dump the way the worker does gives back an equal model, so a
  `SecretStr` field, a subclass passed for its base class or a `datetime`
  field under `pydantic_strict=True` still raises `EncodeError` instead of
  reaching the task changed. Models inside lists or dicts, in later chain
  steps or chord bodies, and those sent with `send_task()` or the pickle
  serializer go out as they are (upstream f5dbef350)
- `add_to_chord()` and `aadd_to_chord()` work in a chord that runs eagerly,
  with `task_always_eager` or `chord.apply()`. They raised "Current task is
  not member of any chord". The added signature runs at once, and its result
  goes to the body after the header's results. A task added this way, and a
  header task run again by `retry()`, can add more. `lazy=True` raises
  `NotImplementedError` there, as the eager chord cannot wait for a later
  `sig.delay()` (upstream 22be744ff)
- A liveness probe can check beat with `celery inspect ping`: with
  `beat_enable_remote_control` or `celery beat --enable-remote-control`, beat
  answers ping as `celerybeat@<hostname>`, or the name given with `-n`. It
  answers nothing else, and stops answering once its scheduler has not ticked
  for `beat_remote_control_max_tick_age` seconds, by default twice the loop
  interval and at least 60. A beat embedded with `-B` does not answer (upstream
  debd39c54)
- With `task_reject_on_worker_lost`, a task that kept failing with
  `WorkerLostError` was requeued without end. `task_retry_on_worker_lost`, or
  the task attribute `retry_on_worker_lost`, sends such a task again the way
  `retry()` does, so `max_retries` and `default_retry_delay` apply, and the task
  fails once its retries run out. If the retry cannot be sent,
  `task_reject_on_worker_lost` applies as before (upstream c09b6ff37)

### Fixed

#### Worker

- On Valkey and Redis the prefetch count only sized the batch a consume
  round-trip claimed, and every poll of the worker loop claimed another one. A
  worker kept taking messages off the queue however many it already held, so
  one worker could take a whole queue while the others had nothing to do. The
  count now caps the unacknowledged messages there as it does on AMQP: a worker
  at the cap claims nothing more, and an ack or a reject lets the waiting
  consume claim the next message at once
- A worker that reconnected while tasks were still running lowered its prefetch
  count and never raised it again, although it logged that it would. Every task
  acked or rejected after the reconnect now gives one multiplier back until the
  count is whole again
- A task the worker cancelled, on a lost broker connection or at a cold
  shutdown, could be stored as `REVOKED`, so `AsyncResult.get()` raised
  `TaskRevokedError` for a task the broker was about to redeliver, and at a cold
  shutdown a late-acknowledged task was acknowledged and never redelivered.
  Terminating a task could announce its revoke twice. The asyncio pool reports
  a stopped task from its own thread, and could do so before the request had
  noted that it stopped the task itself
- A `revoke` control command stored `REVOKED` for a task that was already
  running. A revoke without `terminate` does not stop it, so the task went on
  to store its real result over that, and a caller polling in between saw
  `REVOKED` for a task that then finished. The command also wrote to the app's
  backend when the task names a backend of its own. It now leaves a running
  task to report its own result and writes to the task's backend (upstream
  a6bc479c5)
- `add_task_queue` looked a known queue up instead of selecting it again, so a
  queue that a `cancel_consumer` had deselected stayed deselected and was
  dropped from `consume_from` on the next reconnect (upstream 7f9a6e5d0)
- The four `CELERY_WORKER_REVOKES_MAX`, `CELERY_WORKER_SUCCESSFUL_MAX`,
  `CELERY_WORKER_REVOKE_EXPIRES` and `CELERY_WORKER_SUCCESSFUL_EXPIRES`
  variables raised a bare `ValueError` on a value that is not a number, naming
  neither the variable nor what it expects, at import time before the
  worker could log anything. They now raise `ImproperlyConfigured` naming both
  (upstream 4623c4c84)
- The `registered` control command read any task attribute the caller named,
  so anyone who could publish to the broker could dump a task's `__dict__` or
  run a private property getter. Names that start with an underscore are now
  ignored (upstream 86ee09300)
- An exception raised by a `setup_logging` receiver was logged and ignored. The
  worker ran without the logging the receiver was meant to set up, and a second
  setup did nothing because the first one counted as done. The exception now
  propagates, and the setup can be run again (upstream 2c1439757)
- A `task_failure` receiver saw an empty `sender.request`, with no id and no
  headers, when the worker rather than the task reported the failure: a
  `WorkerLostError`, a `Reject` without requeue, or a hard time limit. The
  failed task's request is now current while the signal is sent (upstream
  beef13ac9)
- `inspect().query_task()` found nothing for a task that was waiting for its
  ETA or countdown, although `inspect().scheduled()` listed it. It now reports
  such a task as `scheduled` (upstream 4d386839b)
- Revoked ids that a worker received from another worker through mingle or the
  `hello` command, or read from its state db after a reboot, kept the stamps of
  the other host's monotonic clock. A stamp ahead of the local clock never
  expired, and once such stamps filled the set, a task revoked on the worker was
  dropped from the set as it was added and ran anyway. The worker now stamps
  such ids with its own clock, and workers exchange only the ids (upstream
  263584bab)
- `celery worker --purge` gave up on the first connection error when the broker
  was not up yet, and the worker exited, whatever
  `broker_connection_retry_on_startup` said. The purge now retries like the
  consumer does: `broker_connection_retry_on_startup` decides, falling back to
  `broker_connection_retry`, up to `broker_connection_max_retries` (upstream
  4c6619c50)
- `celery worker --detach`, `celery beat --detach` and a worker restart on
  `SIGHUP` tried every descriptor number up to the open files limit to find the
  open ones. With the limit of about a billion that containers often have, that
  stalled them for up to half an hour. Only the descriptors listed in
  `/proc/self/fd`, or `/dev/fd` on macOS and FreeBSD, are tried now, with the
  old scan left for systems that list neither (upstream b171416e0)
- Excluding a queue by its alias with `worker -X`, or cancelling it with the
  `cancel_consumer` control command, did nothing, because `Queues.deselect` and
  the task consumer only matched the real name, so the worker went on consuming
  from the queue. Both now resolve an alias to its queue (upstream 95c1bf2d4)
- On Valkey and Redis every ack was a script call of its own, one round trip
  per task and the largest single cost of the worker's consumer loop. The acks
  made in one pass of the event loop now go out in one script call, up to a
  hundred at a time. Each ack still returns once its message is gone from
  Redis and still sees the error if that failed, and closing the channel waits
  for the acks on their way before it requeues what is left. On a local Redis,
  trivial async tasks ran a quarter faster at a fifth less CPU each
- On Valkey and Redis a worker could log "Connection to broker lost" and
  reconnect while the broker was fine, and a busy worker then ran tasks it had
  already run a second time. The fanout read for control commands and events
  waits for what is left of the consumer loop's wait, and with less than a
  millisecond left it was sent as `XREAD BLOCK 0`, which waits for a message
  however long that takes. On a quiet stream that outlived the socket timeout
  and failed as a lost connection. The wait is now rounded up to whole
  milliseconds. The regression came with 6.0.0a6
- When the worker lost its broker connection, the asyncio pool kept the tasks
  it had been handed but not started yet, while closing the connection returned
  their messages to the queue. Each of those tasks ran twice, once from the pool
  and once on redelivery. The pool now drops the tasks it has not started
  before the connection is closed
- A warm shutdown cancelled every async task in the pool, including one whose
  body had already returned or raised and that was storing its outcome. The
  task was then reported as `REVOKED`: over a stored result that logged a
  "Dropped duplicate result write" error, dozens per shutdown under load, and
  before the result was stored it could replace the real outcome. A task whose
  body is done is now left to report it
- The worker loop took up to a thousand messages in a row before it came back
  to its timers, its shutdown and restart checks and the transport's read for
  control commands and events. A delivery can take 20 ms while CPU-bound tasks
  hold the GIL, so on the GIL build a busy worker went about 20 s at a time
  without reading a control command. The loop now also comes back when the next
  timer entry is due, and after a second at most
- A warm shutdown with `worker_soft_shutdown_timeout` left at 0, the default,
  cancelled the running async tasks from the pool. The pool reported each one
  as `REVOKED` and acknowledged it, so a late-acknowledged task was lost
  instead of redelivered. With a timeout set, the tasks still running when it
  ran out were all stored as `RETRY`, late-acknowledged ones too, although the
  broker was about to redeliver them. A warm shutdown now cancels the async
  tasks still running as a cold shutdown does: an `acks_late` task is left
  unacknowledged for the broker to redeliver, and any other task is stored as
  `FAILURE` with `WorkerLostError`. A cancellation that fails to store its
  outcome no longer keeps the tasks after it from being cancelled
- `revoke(terminate=True)` cancelled a task even when its body had already
  returned or raised and the task was storing its outcome or sending its
  callbacks. Depending on the moment, the task was stored as `REVOKED` instead
  of its outcome, its callbacks were cut off, or the late `REVOKED` was dropped
  with a "Dropped duplicate result write" error. Terminating a sync task
  reported it as `REVOKED` while it ran on, until its real result replaced
  that. A task whose body is done is now left to report its own outcome, and
  the worker logs that the task could no longer be stopped. A sync task still
  in its body is stopped, as described under Added
- The worker never shut its consumer down, and left its broker connection for
  the process exit to close. On Valkey and Redis, the messages it still held,
  its prefetched tasks and the `acks_late` tasks a shutdown cancelled, then
  waited out the visibility timeout before another worker could take them. The
  consumer is now shut down after the pool stops, which returns them to the
  queue at once
- A cold shutdown cancelled the running async tasks before it dropped the
  prefetched ones that had not started, so a slot freed by a cancel started the
  next of them. The pool's stop then cancelled that task too, stored it as
  `REVOKED` and acknowledged it, although it had not run. A task received after
  the shutdown signal could meet the same end. The prefetched tasks are now
  dropped first, and nothing starts after a shutdown is signalled, so the broker
  redelivers them
- A sync task's soft and hard time limits counted from when the worker handed it
  to the thread pool, not from when a thread started it, so a task that waited
  for a free thread lost that wait from its time. It could be interrupted with
  `SoftTimeLimitExceeded` as it started, or run with no soft limit if it waited
  more than 2 seconds past it. It could be reported as failed with
  `TimeLimitExceeded` before its time was up, and its thread counted as stuck,
  which restarted the worker. Both limits now count from when the task starts
- A shutdown waited at most 30 seconds for the pool to stop. A sync task still
  running then lost its ack when the broker connection closed under it, so an
  `acks_late` task went back to the queue and ran again although it had
  succeeded. The shutdown now waits for the running sync tasks to finish and
  report, except for a thread past its hard time limit
- A thread past its hard time limit held the worker until it returned: the
  interpreter joins the pool's threads at exit, so neither the restart that the
  limit set off nor a shutdown could finish. The worker now runs its exit
  handlers and exits, or restarts, without waiting for such a thread
- A restart, from `SIGHUP`, `worker_max_tasks_per_child`,
  `worker_max_memory_per_child` or a stuck thread, replaced the process before
  the exit handlers registered earlier had run, since atexit runs the newest
  handler first. The `--statedb` file was never saved, so the revoked tasks were
  forgotten, and other handlers, such as a tracing exporter's flush, never ran.
  They now run before the restart
- A thread past its hard time limit left the sync tasks queued behind it unable
  to start when no other sync thread was free, as with the default
  `worker_sync_workers` of 1. The drain before the restart waited for them, so
  the worker stopped consuming and did not restart until the stuck thread
  returned. With every sync thread stuck, the drain now waits only for the tasks
  that have started, and the restart returns the others to the queue
- A sync task's soft time limit could go off after the task body had returned,
  while the task stored its result or sent its callbacks, and the task was
  stored as failed with `SoftTimeLimitExceeded` although its body had
  succeeded. The limit is now only raised in the task body
- A sync task that reached its hard time limit while it stored its result was
  reported as failed with `TimeLimitExceeded` and then as succeeded, and its
  thread counted as stuck, which restarted the worker. With
  `task_acks_on_timeout` off, an `acks_late` one was requeued as well and ran
  again. A task whose body is done is now left to report its outcome, unless
  its thread is still stuck 2 seconds later
- An async task that ran another one eagerly with `aapply()` counted as past its
  body when the eager call returned, so `revoke(terminate=True)` and a shutdown
  left it running and logged that it could no longer be stopped
- The worker compared a task's expiry time with the current time on the wall
  clock of the app's timezone, which cannot tell the two passes of the hour
  repeated at the fall-back change apart. A task that had expired could run,
  and one that had not could be dropped as expired. The comparison is now in
  UTC (upstream 2fa4aa287)
- A task that a shutdown or a lost broker connection cancelled after the worker
  had acknowledged it, which is any running task without `acks_late`, was
  stored as `RETRY`. The broker does not redeliver an acknowledged message, so
  nothing ran the task again, and `AsyncResult.get()` and a chord waiting on it
  waited forever. Such a task is now stored as `FAILURE` with `WorkerLostError`,
  the rest of its chain, its chord and its errbacks see the failure, and the
  `task_failure` signal and the `task-failed` event are sent. A task cancelled
  before it was acknowledged is still stored as `RETRY` (upstream 992e9b5d7)
- A cold shutdown (`SIGQUIT` or a second `SIGINT`), or one more such signal
  while it waited, could hang the worker for good. The signal handler flushed
  the pool and cancelled the running tasks itself, and it runs on the event
  loop's thread between two bytecodes: when that thread held the pool's lock at
  that moment, the handler waited on the lock forever. The handler now hands
  that work to the event loop and returns (upstream 629d784be)
- A `SIGTERM` or `SIGINT` did not stop the worker when announcing the shutdown
  failed, for example on a stdout that is a closed pipe: the handler raised
  before it set the shutdown flag. The flag is now set however the announcement
  ends, and a failed write to stdout is ignored (upstream 769b5e8f7)
- A `Worker` subclass that set attributes in its own `setup_defaults` lost them,
  because `on_after_init` ran the base `setup_defaults` a second time with the
  same arguments. It now runs once (upstream 8a2f38723)
- A rate-limited task type armed a new timer for every task that found no token
  in its bucket, and each timer re-armed itself while the bucket held tasks. On
  a busy queue the timers grew with the tasks received, and so did the CPU time
  the worker spent on each task. Each bucket now has one timer at most
  (upstream de2850960)
- A message for a task the worker did not know was stored as `FAILURE` without
  its chain, chord or errbacks, so the rest of the chain stayed `PENDING`, the
  chord never completed and the errbacks never ran. A message without an id
  raised in the consumer, and a backend error while storing the failure was
  not caught. The failure now reaches the chain, the chord and the errbacks, a
  message without an id is dropped as an unknown message, and a failure that
  cannot be stored is logged; the message is rejected in every case (upstream
  fddb3f83a)
- A task revoked by stamped header ran anyway when the first of its stamps
  named in the revoke did not match and a later one did, and a stamped header
  that the task listed without a value raised `KeyError`. On the worker running
  the task, such a header made the `revoke_by_stamped_headers` command fail with
  `TypeError` part way. Every named stamp is now checked, and one without a
  value is skipped (upstream 54f5a21d2)
- A `revoke` stored `REVOKED` for a task that another worker was running, or
  that had set a custom state such as `PROGRESS`. A revoke without `terminate`
  does not stop the task, so it then stored its real result, and a caller that
  read the state in between saw `REVOKED`, and `get()` raised
  `TaskRevokedError`, for a task that went on to succeed. A revoke now stores
  `REVOKED` only for a task that has not started. On Valkey and Redis the check
  and the write are one step, so a task that starts between them keeps its
  state; the other key/value backends check just before they write
  (upstream bff6c2f53)
- A lost broker connection logged its full traceback at warning level, so
  application log handlers such as Sentry reported every reconnect as an error.
  The warning now names the error, and the traceback is logged at debug level
  (upstream 2e22ce074)
- A task whose ETA could not be converted, such as a date past what the
  platform supports, was rejected and stayed `PENDING`, so a caller waiting on
  it waited forever. It is now stored as `FAILURE` with the conversion error
  before its message is rejected (upstream 3ce29f9ed)
- `worker_process_init` and `worker_process_shutdown` were sent with `None` as
  the sender, so a receiver could not tell which worker a loop worker belonged
  to or connect for one worker only. The worker's hostname is now the sender,
  as for `celeryd_init` (upstream 756e79f13)
- A `heartbeat_sent` receiver connected after the worker started never got the
  signal: the worker checked once, at startup, whether the signal had any
  receivers. The signal is now sent with every heartbeat
- An `acks_late` task with `task_track_started` whose `STARTED` store failed
  because the result backend was unreachable was recorded as a failure and
  acknowledged, so it was lost without running. The worker's stores of a
  task's state, `STARTED`, the result and the failure, now retry errors that
  are safe to retry for up to 20 seconds, and stop a second before the task's
  time limit. An `acks_late` task that still cannot store `STARTED` is
  requeued with a warning. Stores that the task body makes itself, such as
  `update_state()`, still fail at once (upstream 5aaeb86ba)
- A task that raised `SystemExit`, `KeyboardInterrupt`, `WorkerShutdown` or
  `WorkerTerminate` after its success was stored, from `on_success`,
  `after_return`, a `task_success` or `task_postrun` receiver or the backend's
  process cleanup, was reported as a `WorkerLostError` failure. Its errbacks
  ran, its chord part was counted again, and with `task_reject_on_worker_lost`
  it was requeued and ran twice. It is now reported as succeeded, with a
  warning, and a shutdown it asked for still happens. The same holds for one
  that raised after its failure or retry was stored, from `on_failure`,
  `on_retry` or their signals: it is reported with that outcome instead of a
  second time as a `WorkerLostError` (upstream e3cc7cc53)
- A link, the next step of a chain or a chord body whose retry policy set no
  limit on retries was published forever while the broker refused it, holding
  the worker. The worker now gives such a publish three retries, or the
  `max_retries` of `task_publish_retry_policy` when that sets a limit, and
  warns once. A publish the broker still refuses fails the task through its
  own failure handling, with `on_failure`, `after_return` and the errbacks,
  where it was reported as an internal error. Publishes from the task body
  keep their retry policy (upstream 9378c31ed)
- A slow or unreachable result backend stalled the worker's event loop, and
  with it consuming and broker heartbeats, while the worker stored the outcome
  of an unknown task, a revoked or expired one, one with an ETA it could not
  convert, or one it cancelled. These stores now run in a thread; a worker that
  shuts down waits for them
- A worker whose broker connection dropped without the socket closing could
  hang in the reconnect while it closed the old connection, and never
  reconnected. The close now gives up after `broker_connection_timeout`

#### Beat and schedules

- `Scheduler.tick()` returned an absolute timestamp instead of a delay when the
  entry on top of the heap changed while `is_due()` ran, so the caller slept
  until an instant that had already passed, or for the wrong entry's interval
  (upstream 777edfcb0, 574f31091)
- `crontab.remaining_estimate` restricted a missed hour or minute slot to the
  current day, so a slot missed on an earlier day was reported as next due far
  later than it was (upstream f37bb7350)
- `crontab.is_due` walked forward from the last run one estimate at a time to
  decide whether a missed run fell inside `beat_cron_starting_deadline`, and
  each step was the length of the previous gap. The gaps between slots are not
  all equal, so on a non-uniform schedule it stepped over feasible runs and
  reported one as too stale to catch up on. It now asks the schedule once
  whether anything was due since the deadline (upstream 93431e7b4)
- A crontab lost its `nowfun` on its second pickle round trip, because
  unpickling left empty the arguments that pickling reads. Beat's
  `PersistentScheduler` round-trips the schedule on every sync, so from the
  first sync after startup the crontab read the time from `app.now` instead.
  Unpickling now keeps those arguments (upstream 1c7a47132)
- An interval schedule counted its interval on the wall clock, so at the
  fall-back change of daylight saving time a schedule of 10 seconds, or of
  any interval under an hour, paused for an hour, and `timedelta(days=1)` ran
  after 23 or 25 real hours. Intervals are now elapsed time: a task last run
  at noon with `timedelta(days=1)` is due at 13:00 the next day across
  spring-forward and at 11:00 across fall-back. Use `crontab` to run at the
  same local time every day (upstream c523c009b)
- A relative schedule lost track of which occurrence of a repeated hour it last
  ran in, so an hourly relative task last run at 02:15 in the first pass of the
  hour skipped the next run and was due at 03:00 in the second pass. A relative
  interval of a day or more now advances by local calendar days and is due at
  the next midnight, even on a day of 23 or 25 hours. A relative task that ran
  late, for example after a beat restart, was next checked a full interval
  after the late run; it is now checked at the next rounded boundary
  (upstream f8d52588e)
- A solar schedule took the remaining time on the local wall clock, so on the
  day of a daylight saving time change a sunrise task ran an hour late, or ran
  on every tick of beat when the remaining time came out negative. The
  remaining time is now elapsed time (upstream 451381d52)
- `celery beat` exited when a solar event did not happen on a day, which is
  every summer for astronomical dawn and dusk at latitudes around 49 to 60
  degrees (London, Berlin, Stockholm) and every polar night for sunrise and
  sunset. The schedule now runs on the first day the event happens, and checks
  again after a year if the event never happens (upstream c13d6219a)
- `celery beat` exited when the `is_due()` of one entry raised, for example in
  a custom schedule class that reads from a database that is down. It now logs
  the error with its traceback, tries that entry again after `max_interval`,
  and keeps running the other entries (upstream c13d6219a)
- A crontab for a date that never occurs, such as `day_of_month=30` with
  `month_of_year=2`, was accepted and then made `celery beat` exit when it
  calculated the next run. The crontab now raises `ValueError` when it is
  created. A beat schedule database that still holds such an entry is reset
  with a warning, and its entries are recreated from `beat_schedule`, losing
  their last run times (upstream c13d6219a)
- `PersistentScheduler.close()` left the schedule database open when saving
  the schedule raised. It now closes the database in any case

#### Chords

- `chord_unlock` publishes the chord body, but was applied without the routing
  the body asked for, so a body bound to a topic or fanout exchange went out on
  the default exchange and never arrived. The unlock task now carries the body's
  `exchange`, `exchange_type`, `routing_key` and `headers`, falling back to the
  exchange type of the queue it routes to, and leaves a stamped option alone
  because a stamp is not routing. A retry is routed from `delivery_info`, which
  carries the exchange but not its type, so the type travels with the task and
  the retry puts it back (upstream e997039a2)
- When a chord header failed and the body was a group, the body's tasks were
  revoked before their failures were stored. A worker that handled the revoke
  first stored them as `REVOKED`, and a caller polling in that window got
  `TaskRevokedError` instead of the header's exception. The failures are now
  stored before the revoke goes out, and the worker's `REVOKED` write gives way
  to them (upstream 135b83c71)
- On Valkey/Redis, two copies of a chord's last header task that returned at
  the same time, for example after a redelivery, both saw the chord complete
  and both dispatched the body. The first one now claims the dispatch with an
  expiring `SET NX` key and renews the claim before it publishes the body. Once
  the chord is done, the chord's keys are deleted and a "done" marker is left
  for a while, but only by the worker that still holds the claim, so a copy that
  returns later does nothing. Applying a frozen chord again clears the marker
  (upstream 89ce90041)
- On Valkey/Redis, a chord whose header held the same task id twice, such as one
  frozen signature at two positions, never ran its body: the header task was
  counted once, so the count never reached the chord size. A header task is now
  counted once for each position in the header. A chord that failed also kept
  its size, so a copy of a header task that the broker delivered again failed
  the chord a second time and its errbacks ran twice. A failed chord now drops
  its size, so such a copy does nothing, and keeps the header results it saved
  (upstream 4543e46ec)
- With the in-memory cache backend, a header task that the broker delivered
  again was counted twice, so the body could run before every header task had
  returned, and a copy that returned after the chord completed could run it
  again. The count is now only a hint: the body runs once every header result
  is stored, and only once. A header task that returned without a stored
  result, or a chord whose group expired, now fails the chord once instead of
  each time a header task returns (upstream 2a2c2c891)
- On the filesystem backend, a `chord_unlock` task that the broker delivered
  again after it had dispatched the body dispatched the body a second time. The
  first run now claims the chord in the result directory. A copy that finds the
  chord dispatched does nothing, and one that finds a claim younger than 60
  seconds polls again; an older claim counts as lost with its worker and is
  taken over by one copy only (upstream 9cb646b32)
- When the broker refused the publish of a `chord_unlock` retry, or its retries
  ran out, nothing polled the chord again and its body stayed `PENDING`
  forever. The chord now fails with a `ChordError` that names the cause, and
  the error is raised again (upstream 316838203)
- An errback given to a chord body as a single signature rather than a list
  never ran when the chord failed: the signature was iterated as if it were a
  list of errbacks. It now runs (upstream a94212e38)
- An old-style errback whose signature held arguments, such as
  `on_error.s("tag")` for `def on_error(tag, task_id)`, was taken for a
  new-style one because its arity was counted without those arguments. It was
  called with the request, the exception and the traceback, raised `TypeError`
  and never ran. The arguments the signature holds now count, so it gets the
  task id (upstream 90d86db45)
- `apply_async(countdown=...)` on a chord sent the header tasks at once and only
  changed the interval at which `chord_unlock` retries. A countdown set with
  `.set()` did delay the header, but changed that interval too. A `countdown` or
  `eta` given either way now delays the header tasks only (upstream 550861801)
- In a chain of chords, a header that failed failed its own chord's body but
  left the chords after it `PENDING`, so `get()` on the chain waited forever.
  The failure now reaches the rest of the chain, also when the failed chord's
  body is a group or a chord, and an errback that raises passes its own
  exception on (upstream bc584a2a5, 30535856f)
- A chain of tasks and groups, where each group becomes a chord, sent messages
  that grew about five times with every group, because each header task carried
  the rest of the chain in its `chord` option: 9 MB for the first message of a
  chain with six groups. A chord whose body is such a chain grew the same way,
  690 KB for five groups. A chord now carries only the first task of its body,
  and that task carries the rest of the chain once (upstream 508c11292,
  6cb6ff929, e870e8078)
- Sending one chord twice gave its header tasks the same ids both times,
  because freezing wrote the ids into the caller's signatures. Each send now
  gets new ids (upstream e870e8078)
- `chord.apply_async(link=...)` raised `TypeError: Cannot add link to group`,
  and `link_error=` raised a `TypeError` as well. A chain that ended in a chord
  and had a callback linked with `link()` failed on the worker at the chord
  step, so the header was never sent and the callback never ran. Both options
  now go to the body, as `chord.link()` and `chord.link_error()` do (upstream
  50470192b)
- When a header task failed and the body was a group, only the errbacks linked
  to the group ran, not those linked to the group's tasks. Each task now calls
  its own errbacks and the group's, each errback once (upstream 50470192b)
- Options set on a group with `.set()`, such as `countdown` or `queue`, were
  dropped when the group became a chord header, through `chord(group, body)` or
  `group | task`, so the header tasks ran at once on the default queue. The
  header tasks now get them, as from `group.apply_async()` (upstream 11d5d873f)

#### Canvas

- `clone()` deep-copied a signature's options, but a signature inside them, such
  as a callback under `link`, `link_error` or `chord`, came out sharing its
  options with the original. Stamping or freezing a clone's callback therefore
  changed the original's. A deep copy of a signature now copies its options too
  (upstream cdd516f71)
- `stamp(..., append_stamps=False)` still collected the values that two stamps
  gave one key of a dict stamp into a list, because the merge dropped the flag
  on its way into the nested dict. A dict stamp now follows `append_stamps` like
  any other (upstream 0c950f6af)
- `clone()` shared the original's `kwargs` dict whenever it was given no
  keyword arguments. Freezing a group that holds a chord with a group body
  therefore wrote the frozen body tasks, ids and all, into the caller's chord,
  and running that chord in a group again returned the previous run's results.
  A clone now gets its own `kwargs` (upstream a8e89e541)
- `apply()` and `aapply()` on a chain lost the call's arguments when the first
  step was a nested chain or a chord, so its first task failed with a missing
  argument `TypeError`, and a `tasks` keyword replaced the nested chain's tasks.
  The arguments now reach that step's first tasks (upstream d98d4114e)
- An eager chain did not skip an empty group the way a worker does:
  `chain(add.s(2, 2), group()).apply()` returned `[]`, where a worker gave 4.
  Built with `chain()`, an empty group followed by a task also became a chord
  with an empty header, which failed with a `TypeError`. `chain()` now drops
  empty groups, and `apply()` and `aapply()` skip one unless the chain has
  nothing else to run (upstream 4debc0511)
- A chain sent to a worker that started with an empty group or an empty nested
  chain handed the call's arguments to that step, so its first task never got
  them, and an empty chain in a group or a chord header raised `IndexError`.
  The arguments now reach the first task, and a group leaves an empty chain out
  (upstream ff6e7b972)
- The repr of a chain or a group shortened the names of tasks from other
  modules and changed argument values. With `app.tasks.add` first,
  `webapp.tasks.mul` showed as `webmul` and `my-app.tasks.b` as `my-b`, and
  with a first task name that has no module, such as `add`, every later dot
  was removed, so `proj.tasks.mul(2.5)` showed as `projtasksmul(25)`. Only a
  whole module prefix at the start of a name is removed now, and nothing when
  the first task name has no module (upstream 0120a9ec1)
- `add.s(3, 4) | group() | mul.s(2)` returned `[]` instead of 14, eagerly and
  on a worker, because the empty group became a chord header with `mul` as the
  body. Piping a task into an empty group now leaves the task as it was
  (upstream 3546e947c)
- In eager mode, a callback given to a chain with `apply_async(link=...)` or
  `.set(link=...)` ran once for every task of the chain, and when the chain
  ended in a chord it got a header task's result. It now runs once, with the
  chain's result (upstream 83f1c5cb2)
- A chain with a group followed by a task, sent with a `task_id`, returned a
  result whose `as_tuple()` held the same results more than once, and freezing
  a chord whose body was such a chain raised `RuntimeError: Recursive result
  parents`. Each result now appears once (upstream 155a8f720)
- Outside the main thread, `chain(chord(...), add.s(1)).apply_async()` raised
  `NotImplementedError: Starting chords requires a result backend`, and so did a
  chord whose header and body were chains. Only the first task was asked for
  its app, and a nested chain or chord has none of its own, so the thread's
  default app was used. The app is now found through nested canvases. A chain,
  chord or group whose first task was a plain dict raised `AttributeError` for
  its app, and now gets the default app (upstream 63db2f7e2, 775652a6e)
- `task.map()` and `task.starmap()` sent with `apply_async()` dropped their own
  options: the `task_id` from `freeze()`, and `queue`, `countdown` or `link`
  set on the signature, so the frozen result never got the outcome. Those
  options are now sent, and options passed to `apply_async()` still win
  (upstream c27f751da)
- `chain(group(), chain())` raised `IndexError` on `freeze()`, and
  `apply_async()` returned `None`. Both now return an empty group result
  (upstream 0dc4cff6e)
- An empty chain with a `link` or `link_error` raised `IndexError` when piped
  into or after another signature. It now adds nothing, like an empty chain
  without callbacks (upstream ebfd0de41)
- A signature kept the caller's `kwargs` dict, so changing that dict afterwards
  changed the signature's keyword arguments, and the other way round. The
  signature now copies the dict (upstream a239c1637)
- A task with a link callback that replaced itself with a chain ran the
  callback twice: the callback stayed on the chain and was copied to the
  chain's last task too. It is now moved to the last task (upstream e301e8185)

#### App and configuration

- Every subclass of `Celery` looked as though it brought its own task class,
  because the `hasattr` check saw the `task_cls` that `Celery` itself defines.
  The Django fixup therefore skipped installing `DjangoTask` on any subclassed
  app, and `delay_on_commit` was missing from its tasks (upstream 8ea291fb4)
- `config_from_object(silent=True)` was dropped on the floor, because the import
  it asks to silence happens later, in `_load_config`. The flag is now kept and
  carried through the reductions, so an app pickled before its configuration was
  read does not lose it (upstream 2c4d47da0)
- `filter_hidden_settings` matched `broker_url` as a substring, and `broker_url`
  does not occur in `broker_read_url`, so a split broker setup printed both
  passwords in full in a bug report (upstream 835d5bce8)
- `before_task_publish` receivers got the per-call `retry_policy` as passed,
  which is `None` unless the caller gave one, and the `task-sent` event was
  published with the same value. Without a per-call policy the event therefore
  retried forever on a broker outage instead of giving up as
  `task_publish_retry_policy` says. Both now get a copy of the merged policy the
  task is published with, which a receiver can change for that publish without
  changing the configured one (upstream e1dba84f8)
- A queue assigned with `app.amqp.queues[name] = queue` did not get
  `task_queue_max_priority`, which only `Queues.add` applied, so on RabbitMQ it
  was declared without `x-max-priority` and message priorities had no effect on
  it. Assigning a queue now applies the setting too, and a queue that sets its
  own `x-max-priority` keeps it (upstream a3908d4a1)
- `filter_hidden_settings` and `bugreport` read a `result_backend` that joins
  several URLs or servers with `;` as one URL. The passwords of a Sentinel list
  after its first URL were printed in full, and a server list such as
  `cache+memcached://h1:11211;h2:11211/`, or a Sentinel list whose first URL had
  no path, made `celery report`, `inspect conf` and `conf.humanize()` raise
  `ValueError`. Each URL is now masked on its own, a server list no longer
  raises, and a URL that can't be parsed shows as `<unparsable url>`
  (upstream d977c27e7)
- `ConfigurationView.__contains__` ignored the old and new names of a setting,
  which a lookup honours. With `task_always_eager` configured,
  `"CELERY_ALWAYS_EAGER" in app.conf` was false, and a `setdefault` under that
  name stored a second value that the other name did not see. Membership now
  tries every name a lookup tries (upstream 560d97298)
- A setting changed at runtime was ignored when the configuration or the
  defaults held it under another name. Assigning
  `app.conf.worker_prefetch_multiplier` still read
  `CELERY_WORKER_PREFETCH_MULTIPLIER` from a config loaded with
  `namespace="CELERY"`, and `conf.update(CELERY_ALWAYS_EAGER=True)` left
  `task_always_eager` at its default. Runtime changes now win under any name
  (upstream 319d9c7e0)
- `ConfigurationView.swap_with` took over the other view's maps and prefix but
  not its translation between old and new setting names, so a view built
  without one raised `KeyError` for `CELERY_ALWAYS_EAGER` after the swap. The
  translation is now swapped in as well (upstream 0e737e633)
- `copy(app.conf)` and `app.conf.copy()` raised, because the inherited
  `ChainMap.copy` passed the defaults maps where `ConfigurationView` takes its
  name translation and prefix. A copy now loads a pending configuration first,
  reads the same settings under every name and keeps its changes to itself
  (upstream 2c91273bc)
- `app.conf.update()` rebuilt the task router only when `task_routes` came as a
  keyword. Routes passed in a dict, as pairs or from a generator, or under
  `CELERY_ROUTES` or a namespaced name such as `CELERY_TASK_ROUTES`, were
  stored, but tasks kept going to their old queues. The router is now rebuilt
  for every form and name (upstream 6ed1ec1ad)
- `app.conf.find_option()` and `celery.app.defaults.find()` returned a
  setting's default value in place of its `Option` for a full name such as
  `task_always_eager`, although a short name such as `always_eager` got the
  `Option`. Every name now finds the `Option`, whose `default` holds the value
  (upstream 07ee451b5)
- Settings passed to the `Celery` constructor were copied into the defaults, so
  `app.conf.clear()`, `pop()` and `del` could not remove them, and
  `Celery(task_always_eager=True)` stayed eager after `clear()`. Removing one
  now brings back the real default, and `clear()` drops `broker=` and
  `backend=` as well (upstream 3e40f4332)
- A backend class passed as `Celery(backend=...)`, or set as `backend_cls` on a
  subclass, raised `TypeError` the first time `app.backend` was read, because it
  was searched for `://` like a URL. The class is now used as given (upstream
  c1fd34ebc)
- A failed `config_from_object(..., silent=True)` on an app that had already
  read its configuration left the app without a settings object, so
  `add_defaults`, `add_periodic_task`, `config_from_cmdline` and pickling the
  app raised `AttributeError`. The settings are now only replaced once the new
  source has loaded (upstream 1a3ea2eb8)
- A `task_annotations` object whose `annotate()` method raised an
  `AttributeError` of its own was skipped without a word, so its annotations
  never applied. The error now propagates; only an object without the method
  is skipped (upstream 9258b0bb0)
- A command-line override of a setting that does not exist, such as
  `broker.port=5672`, raised a bare `KeyError: 'port'`. It now raises a
  `ValueError` that names the setting and says how to set an unknown one with an
  explicit type
- A command installed through the `celery.commands` entry point, such as
  Flower, failed with `TypeError: ... got an unexpected keyword argument` when
  the app declared a preload option, and so did the built-in `celery call`,
  `celery result` and `celery list`. A command now only receives the preload
  options it has a parameter for, and all of them reach the
  `user_preload_options` signal (upstream be75e2cf1)
- A command-line setting with a type cast, such as
  `worker.prefetch_multiplier=(int)abc`, failed with an error that did not name
  the setting. The error now starts with the setting name, as it does without a
  cast (upstream f8dee9dab)
- With two Django-enabled Celery apps in one process, the Django fixup of each
  app also handled the `import_modules` and `worker_init` signals of the other,
  so the Django checks ran twice and a worker installed the worker fixup twice.
  Each fixup now handles only its own app (upstream e29d3294e)
- A router that returned the same dict on every call, such as a lookup in a
  settings mapping, had that dict changed in place when a task was sent. The
  next task routed through it got the earlier task's priority, expiration and
  other options, and on a broker that honours the expiration such tasks
  expired without a word. The route is now copied first (upstream 53ec273ff)
- `@shared_task` applied twice to the same function made the app fail at
  finalize with a confusing `NotRegistered` error. It now raises a `TypeError`
  that says to remove the extra decorator (upstream 121eb7917)
- `app.conf.value_set_for()` returned false for a setting given with the
  app's namespace prefix, such as `CELERY_BROKER_URL`, or under its old name,
  such as `BROKER_URL`, and for any setting asked for before the configuration
  was read. It now finds a setting under each of its names

#### Tasks

- `apply_async` and `aapply_async` called with no options wrote the task's
  `ignore_result` into its cached execution options, which `app.send_task` also
  reads. After one such call on an `ignore_result=True` task, every later
  `send_task` for that task dropped its result and `get()` returned `None`. The
  options are now copied before they are filled in (upstream 72a968def)
- `Task.replace` and `areplace` with a chain that ends in a group left the
  result `PENDING` forever, because the replaced task's id goes to that group
  and a group stores no result under its own id. The group is now turned into a
  chord, as a bare group already was, so `get()` returns the group's results
  (upstream 01608ff3b, 8aed8200c)
- Sending a task declared its queue again before every publish: two extra
  round trips per task on Valkey and Redis, a `queue.declare` and a `queue.bind`
  on AMQP. Upstream's `maybe_declare` remembered what a connection had declared,
  and the asyncio rewrite had lost that. It now remembers what each channel has
  declared, so the queue is declared on the first send and again after a
  reconnect. An auto-delete queue, a queue with `x-expires` and a queue bound to
  an auto-delete exchange can be dropped by the broker, so those are still
  declared every time, as upstream does. On Valkey and Redis a binding can also
  go missing under a live channel, through a flush, an eviction or the
  `queue_expires` option aging it out, so a send that misses a binding its
  channel declared binds it again and delivers. On Redis a send is back to a
  single round trip, and `delay()` and `adelay()` take about a quarter and a
  third less time
- The `task_prerun`, `task_postrun`, `task_success`, `before_task_publish` and
  `after_task_publish` signals could stop reaching their receivers for good.
  The worker's tracer and the task publisher hold on to the signal's list of
  receivers and skip the send while it is empty, and the signal replaced that
  list with a new one whenever it removed a garbage-collected weak receiver.
  After a receiver was disconnected and a weak one collected, receivers
  connected later went into the new list and the signal was never sent. The
  list is now cleaned up in place (upstream 36596d094)
- `countdown` and a number of seconds in `expires` were counted on the wall
  clock, so `apply_async(countdown=86400)` across a daylight saving time
  change ran the task after 23 or 25 real hours, and the task expired an hour
  early or late. `send_task` with an aware `expires` datetime in the app's
  timezone set the AMQP message TTL an hour off the same way. The seconds are
  now elapsed time, also across a DST change (upstream c523c009b, 357e629eb)
- An exception raised by `on_success` or `after_return` after the task's
  `SUCCESS` was stored failed the task: its errbacks ran, `on_failure` and
  `task_failure` saw an error, and `task_success` and `after_return` were
  skipped. The worker now logs the exception and finishes the success path.
  An eager call still raises it (upstream 380b4a930)
- A task declared with `ignore_result=True` stored its results when it was sent
  with `app.send_task()`, because the message carried an explicit
  `ignore_result=False`. A caller's `ignore_result=False` was lost on a retry,
  so the final result was never stored and `get()` waited forever. `apply()`
  and `aapply()` with `task_store_eager_result` stored the result of such a
  task. All three now follow the caller's choice, and the task's own setting
  when the caller makes none (upstream 26251bdf0, 680b9a632, 719ca8f30)
- `self.retry(args=...)` in a task called with keyword arguments, or
  `self.retry(kwargs=...)` in one called with positional arguments, failed with
  `TypeError: multiple values for argument`. The retry now drops the inherited
  values that the new ones replace (upstream fc8019a81)
- Keys in a message's `stamps` header that were not listed in its
  `stamped_headers` could override `retries` or `task_id` on a retry, and the
  `status` of an extended result. Only declared stamps are copied now
  (upstream ef37e616e)
- With `task_protocol=1`, a string `eta` or `expires`, such as the one any
  retry of a task with an expiry passes on, raised `AttributeError` and the
  retry was rejected. Strings are now sent as they are (upstream f3f6e793e)
- A `pydantic_dump_kwargs` dict passed to the task decorator was changed in
  place, so a dict that the caller shared with other code got `mode="json"`
  added. The task now works on a copy

#### Results

- `ResultSet.join()` and `ajoin()` raised `TimeoutError` without polling
  anything after the budget was spent, and read `timeout=0` as no timeout at all.
  A spent or zero budget now means each result is polled once and raises on its
  own if it is not ready (upstream 79f3ed8d8)
- `wait_for` counted its budget in whole poll intervals and read `timeout=0` as
  no timeout, so a wait shorter than one interval was rounded up to a full one
  and a zero timeout polled forever. It now checks the budget against `None` and
  trims the last sleep to what is left of it (upstream 79f3ed8d8)
- `get_many` and its async counterpart had the same two faults, and also raised
  `TimeoutError` after handing back every result that was asked for. They now
  return once nothing is outstanding, the way `wait_for` returns a ready result
  before it looks at the deadline (upstream 1ea3d4f64)
- With `decode_responses` in the Valkey/Redis result backend URL, the client
  decodes every reply as text, yet `result_compression` still compressed the
  stored results, so every read of one failed with `UnicodeDecodeError`. The
  backend now ignores `result_compression` in that case, warns when it is built
  and stores results uncompressed (upstream 28a3d8774)
- `join_native` and `ajoin_native`, which `GroupResult.get()` and `aget()` use,
  fetched the members of a nested group without the caller's `propagate` and
  `disable_sync_subtasks`. `get(propagate=False)` raised a nested member's
  failure instead of returning it, and a join allowed inside a task raised
  `RuntimeError` on a nested group. Both are now passed on (upstream eb3dfa384)
- A failure whose exception derives from `BaseException` but not `Exception`,
  such as `asyncio.CancelledError`, could not be stored with any result
  serializer but pickle. `mark_as_failure` raised `EncodeError` and left the
  task `PENDING`, and a task that reported one through `update_state` failed
  with `EncodeError` instead. It is now stored like any other exception
  (upstream 05e0ea423)
- A sync task stored its result on Valkey and Redis in two round trips: the
  backend read the stored result back and decoded it before it wrote, as
  upstream does, while an async task's store was already one atomic script
  call. Sync tasks now go through the same script, under the same rule about
  which stored states a write leaves alone. A write the script drops is logged
  as it is for an async task. A lost connection is retried as before, and a
  retry that finds its own write already stored is not logged as dropped. A
  result too large for Redis still raises `BackendStoreError` naming the task.
  Trivial sync tasks on four pool threads ran half as fast again, at a third
  less CPU each
- An async task's result store on Valkey and Redis was a script call of its
  own, one round trip per task and the largest single cost of a loop worker.
  The results a loop worker stores in one pass of its event loop now go out in
  one script call, up to a hundred of them and a megabyte of payload, so a
  large result still goes out on its own. The script applies the writes in
  order under the same rule as before, each task waits for its own write and
  sees the error if the call or its own write failed, and a write dropped
  because a stored state won is still logged. On a local Redis, trivial async
  tasks on one loop worker ran 44% faster on the GIL build and 51% faster
  free-threaded
- Every worker a `revoke` reaches stores `REVOKED` for a task it is not
  running, so revoking a task that had already finished logged a "Dropped
  duplicate result write" error on Valkey and Redis once per worker. The
  stored outcome still stands, and such a write is now logged at debug level
- `wait_for` and `get_many`, and the async `aget_many` of the Valkey/Redis
  backend, counted only their sleeps against the timeout, so a slow backend or
  a slow `on_interval` kept them waiting well past it. The time spent in the
  backend request and in `on_interval` now counts too (upstream 07ec498c4)
- `get_many` and `aget_many` with `max_iterations` slept one more interval
  after the last poll before they returned. They now return right after it
  (upstream c7d74ffc7)
- A `then()` callback on a `ResultSet` ran again each time the set became ready
  once more after `add()`, and one registered after a pending result was added
  to a ready set ran at once instead of waiting for it. A callback now runs
  once, and one registered after `add()` waits for the added result (upstream
  1e90daa77)
- `EagerResult.get()` after `revoke()` or `arevoke()` raised the task's return
  value as an exception, and `.result` kept the value. The result is now a
  `TaskRevokedError`, which `get()` raises, as for a task revoked on a worker
  (upstream 2d6c4785f)
- An `EagerResult` lost its `name` when copied or pickled (upstream a8c07d6ee)
- After a first `import redis` was interrupted, the Sentinel result backend
  refused to start with "You need to install a Valkey/Redis client library with
  sentinel support", and over TLS it used a connection class that does not ask
  Sentinel for the master. Both reached `redis.sentinel` through the parent
  package, which the retried import rebuilds without it. They now import from
  the submodule (upstream kombu 9799a6d6)
- On the filesystem backend a reader could find a result file half written,
  and a write that failed part way, on a full disk for example, left a
  truncated file in place of the old value. A value is now written to a
  separate file and moved into place

#### Transports and connections

- A task sent while the broker could not be reached failed at once with the
  connection error, whatever its retry policy said: the connection, the channel
  and the queue declarations were set up before the retried publish began. A
  redial that failed during the retries also ended them with its error, however
  many were left. All of it now happens inside the retried publish, so
  `retry_policy` covers the first connection too and a failed redial counts as
  one more retry. A declaration the broker refuses, such as a queue declared
  again with other arguments, now goes through the retries as well before it
  raises (upstream ae0c086d)
- On AMQP a publish the broker nacked raised `aiormq.exceptions.DeliveryError`
  at once, even with `retry=True`, because the transport did not count it as a
  connection error. It is retried now, as upstream retries py-amqp's
  `MessageNacked` (upstream 9378c31ed)
- On Valkey/Redis, a message claimed into a channel's prefetch buffer and not
  handed out within `visibility_timeout` could run twice: the visibility
  heartbeat refreshed only the delivered messages, so the sweep put the
  buffered one back on the queue while the channel could still deliver it. The
  heartbeat now refreshes the buffered messages too
- A broadcast control command that waits for a set number of replies, such as
  `inspect(destination=[...]).ping()`, could return no replies at all: a late
  reply to an earlier command that had timed out used up one of the slots, and
  the reply the call waited for was left unread. Only replies to the call's own
  ticket count toward the limit now (upstream 1acad929)
- A `TokenBucket` that sat full for a while admitted more than its capacity once
  drained, because the time it spent full was counted as refill time. A
  rate-limited task type therefore ran tasks back to back after an idle spell.
  The bucket's timestamp now moves on while it is full (upstream 6170fb81)
- `retry_over_time`, which the Redis result backend uses for its retries, could
  wait longer than `interval_max` between two attempts: the intervals ran up to
  `interval_max` plus `interval_start`, and a time an errback returned was not
  capped. No wait is longer than `interval_max` now (upstream a16dd843)
- On the filesystem transport an exchange name went into the path of its control
  file unchecked, so a name such as `../escaped` wrote outside `control_folder`.
  An exchange name may now only use ASCII letters, digits, `.`, `-` and `_`; any
  other name raises `ChannelError`, and a file in `control_folder` that no
  exchange can own is skipped (upstream b43c9c8c)
- On the memory and filesystem transports a topic binding read regex
  metacharacters in its pattern as regex, so `a|b` matched the routing key `b`
  and `a+b` matched `ab`. They match literally now, as on Valkey and Redis
- On Valkey and Redis a worker whose node became a replica, after a failover
  that kept the old primary running, exited: the node answered every write with
  `READONLY` and ended a blocked read with `UNBLOCKED`, and both were channel
  errors, which the worker treats as fatal unless `broker_channel_error_retry`
  is set. Both are connection errors now, so the worker reconnects. Other error
  replies stay channel errors (upstream 93957999)
- The Valkey and Redis transports raised `AttributeError` on every import for
  the rest of the process when the first import of `redis` or `valkey` had been
  interrupted: the package was imported again without its `exceptions` and
  `credentials` attributes. The transport now imports from the submodules
  (upstream 9799a6d6)
- On Valkey and Redis a message the worker had claimed but not handed out yet
  went back to its queue at priority 0 and at the tail when its consumer was
  cancelled, the channel closed or the delivery was cancelled, so a priority 9
  task waited behind everything else. It now goes back at the priority and place
  it was claimed from
- On AMQP several coroutines that needed the first channel at the same time each
  opened a connection, and all but one were left open and unused. They share one
  connection now
- `import kombu` turned the GIL back on for the whole process on a free-threaded
  3.14t build when brotli was installed, with a `RuntimeWarning`, because the
  compression registry imported brotli at once. Brotli is now imported the first
  time something compresses or decompresses with it

#### Events

- `State._tasks_to_resolve` was an unbounded dict. An entry is only dropped when
  an event for the parent arrives, and a parent that was already processed or
  evicted never sends one, so a monitor left running grew without limit. It is
  now bounded like every other mapping there (upstream e522ec899)
- `utcoffset` floor-divided the local offset into whole hours, so a node in a
  half- or quarter-hour zone such as India, Nepal or Newfoundland put an offset
  30 or 15 minutes off into every event, and a monitor in another zone shifted
  that node's event timestamps by as much. The offset is now exact. Until the
  monitor and the workers all run this version, a monitor in such a zone shifts
  the events of a worker in the same zone by that amount (upstream 208a80365)
- A worker running with `-E` sent every task event as a publish of its own, and
  under load lost many of them. Upstream buffers task events whenever it runs
  its event-loop hub and sends them as one `task.multi` message per loop
  iteration; the worker here has no hub, and the condition went with it. So each
  task-received, task-started and task-succeeded started a publish of its own,
  a burst of them ran the connection pool out with `MaxConnectionsError`, and
  the failed events went into the offline buffer, which nothing flushed until
  the next reconnect. A monitor then showed those tasks stuck as received or
  started. Task events are buffered again and flushed once per pass of the
  worker loop, which also retries what the offline buffer holds, at most once
  a second, and a reconnect carries the buffered events over to the new
  dispatcher. A worker shutting down sends the events still buffered and gives
  the events on their way up to five seconds to reach the broker before it
  closes the connection, which also lets `worker-offline` arrive. On a local
  Redis, trivial async tasks with events on ran twice as fast, and 3000 tasks
  delivered all of their events where 400 had lost two thirds of them
- `State.tasks_by_worker` filed a task under the host that sent the first event
  for it. With `task_send_sent_event` that is the client's `task-sent`, so the
  task was listed under the client and never under the worker that ran it, and
  a task whose first event had no name never reached `State.tasks_by_type`. Both
  indexes now follow the name and the worker as events report them, and a task
  that moves to another worker moves with it (upstream 14115f05e)
- Closing an event dispatcher released the lock of a thread that was still
  publishing, which then failed with `RuntimeError: release unlocked lock`.
  This can happen when the worker reconnects while a task sends an event.
  Closing now waits for
  the publish in progress, an event that is still being sent is dropped, and a
  closed dispatcher keeps its buffered events for its successor instead of
  discarding them on a flush (upstream 5e2dca76c)

#### Utilities

- `load_extension_class_names` read the metadata of every installed package on
  each call, and the result backend is resolved per thread, so each new thread
  paid for the scan again. Cached, since entry points cannot change while the
  process runs (upstream 937b06654)
- `_regen.__getitem__` raised `TypeError` on a slice, and on any object that is
  not an `int` but defines `__index__` (upstream 8d2bccca0)
- `ChainMap.pop` did not translate the key, so a key could not be popped by the
  name it was set with, while `setdefault` translated it a second time on top of
  the translation `__setitem__` already does (upstream a277d3d67)
- `ConfigurationView` printed the prefixed key in both halves of its `KeyError`,
  so the message read as if the prefix had never been applied (upstream
  53b3245eb)
- The `%%` escape in the formats of `-n`, `--logfile`, `--pidfile` and
  `--statedb` was never matched, so the letter after it was expanded anyway:
  `logs/%%n-%n.log` became `logs/%worker-worker.log`, and `%%x` raised a
  `ValueError` that recommended `%%`. `%%` now gives a literal `%` (upstream
  31b6167d9)
- `FallbackContext` kept what the fallback's `__enter__` returned instead of the
  fallback itself, and called `__exit__` on that value. A `@contextmanager`
  fallback that yielded a value raised `AttributeError` at the end of the block,
  and one that yielded `None` ran its cleanup before the block. The fallback is
  now exited after the block (upstream d1f8d8f9f)
- `saferepr` found the closing brackets of a truncated repr by walking
  everything after the cut, so it cost as much as a full repr however small
  `maxlen` was. Every task message carries the `argsrepr` and `kwargsrepr` it
  builds, and a task sent with a million-item list spent 95 ms printing the
  first 1024 characters of it. The brackets still open are now tracked as they
  open, and the output is the same
- Looping over a generator group's `tasks`, or any `regen`, stopped after the
  first items when something in the loop consumed the rest of the generator:
  `len()`, indexing or a nested loop over the same object. With
  `g = group(add.s(i, i) for i in range(4))`,
  `[(t.args, len(g.tasks)) for t in g.tasks]` returned one entry instead of
  four. Each loop now keeps its own position. When the generator raised
  partway, a second pass returned the items read so far as if they were all
  there and marked the `regen` complete; it now replays them and raises the
  same error again, as do indexing past them and `.data` (upstream 0d8514c69,
  a49e5092a, 6b3b7cbaf)
- `saferepr` with `maxlen`, which builds `argsrepr`, `kwargsrepr` and the
  result reprs in the worker log, dropped the closing bracket when the value it
  cut was the last one in its container (`['vvv...', ...` for a list of one long
  string), showed only the closing bracket of a container that began past the
  limit, and could cut the `[...]` placeholder of a container below
  `maxlevels` in half. The brackets now always balance (upstream 933183fc3)
- `LimitedSet` raised `TypeError` when two items that cannot be compared, such
  as a string and an int, were added with the same timestamp, or when
  `update()` with another `LimitedSet` copied in an entry with the same
  timestamp as one already there. Items with the same timestamp now leave the
  set in the order they were added, and `add(item, now=0)` uses 0 instead of
  the current time (upstream 263584bab, 37624e97d)
- Connecting a `staticmethod` object as a signal receiver, as
  `@signal.connect(weak=False)` or `@signal.connect(retry=True)` placed above
  `@staticmethod` in a class body does, raised `AttributeError`. The regression
  came with 6.0.0a6

#### Testing

- The function-scoped app fixtures build an app per test, and the app held on
  to its backend, and with it the backend's connections, after the test ended.
  The fixture now lets go of the backend at teardown (upstream a7e0b3876,
  9f5d35872)
- `Manager.wait_for` took `interval_max` but did not pass it on, so the wait
  between retries grew to 30 seconds whatever the caller asked for
- `Manager.wait_for(..., emit_warning=True)` from `celery.contrib.testing`
  failed with `AttributeError: 'Manager' object has no attribute 'warn'` on its
  first retry. The warning is now written to the manager's stderr
  (upstream a5ca4c853)
- `task_message_from_sig()` from `celery.contrib.testing.mocks` turned a
  `countdown` or `expires` into a time one hour off when a daylight saving
  change in the app's timezone fell inside it. It now counts elapsed seconds,
  as `apply_async()` does

### Changed

- Left unset, `-c` (`worker_concurrency`) is the asyncio pool's slots,
  `worker_loop_workers × worker_loop_concurrency + worker_sync_workers`, rather
  than the CPU count. The pool never read it for its size, so all it set was the
  prefetch count, which followed the machine rather than the pool
- With `task_acks_late` on Valkey or Redis, a prefetch count below what the pool
  runs at once now leaves the rest of the pool idle, as it already did on AMQP.
  The count is `-c` times `worker_prefetch_multiplier`, so only a `-c` below the
  pool's slots can cause it
- `--prefetch-multiplier 1` with `task_acks_late` and the default `-c` now does
  on Valkey and Redis what the removed `--disable-prefetch` did: the worker only
  takes a message when a slot is free
- The static-analysis hack in `celery/__init__.py` is a `TYPE_CHECKING` guard
  (upstream ceb5f9655)
- `EventReceiver` documents its first argument under the name it actually has
  (upstream d6fa93d12)
- `on_timeout` no longer calls `traceback_clear` on an exception whose frame is
  still executing, which could not release anything (upstream 2c42237d3)
- `chord_unlock` builds its callback signature once instead of twice (upstream
  d7e81785b)
- The `user_preload_options` signal is sent for every `celery` sub-command when
  the app declares preload options, including `celery report` and commands
  installed through the `celery.commands` entry point (upstream be75e2cf1)
- `Consumer.perform_pending_operations` and the consumer's pending operations
  list are gone. Nothing added to the list, so the shutdown ran an empty one
- `chain(*tasks)` cloned every task already collected for each task it added,
  so building a chain took time quadratic in its length: 620 ms for 800 tasks.
  It now clones each task about once, 3.5 ms for 800 tasks, and builds the same
  chain (upstream e39d0313e)

## v6.0.0a6

A production-readiness audit of the whole package. Every module in `celery` and
`kombu` was read through; this release is what that turned up, plus the removal
of the code and settings nothing calls any more.

### Fixed

#### Worker and pool

- A broken broker socket ended the consumer loop quietly, and the worker then
  started a second Heart, Tasks and Evloop on top of the ones still running
  while the dead connection stayed open. The error now reaches the
  recoverable-error handler, which stops the running steps before starting them
  again
- Every task with an ETA raised the prefetch count and nothing ever lowered it
  again, so a worker that had scheduled a hundred ETA tasks over its lifetime
  was a hundred prefetch slots short. The consumer loop now sends a changed
  count to the broker once per pass
- A worker restarting for `worker_max_tasks_per_child` or
  `worker_max_memory_per_child` handed its prefetched tasks back to the broker
  while the pool was still going to run them, so a batch of tasks ran twice:
  once here and once on the worker that got the redelivery. The drain keeps them
  now and waits for the tasks in hand to finish
- An exception that escaped the async tracer, from message decoding, an
  unregistered task or the tracer itself, was reported to nobody: the pool
  logged nothing, the task stayed `PENDING` and `get()` blocked until it timed
  out. Such an error is now reported through the request's failure path, which
  stores `FAILURE`, sends `task_failure` and logs the traceback
- Revoking or cancelling a running async task did nothing. The pool handed the
  worker a result object with no handle on the coroutine, so `terminate()` and
  `cancel()` were silent no-ops and `terminate_job()` was not implemented at
  all. A revoked task ran to completion and its own success overwrote the
  `REVOKED` state with `SUCCESS`, and a task cancelled on connection loss kept
  running. The pool now keeps the asyncio task behind every async job and
  cancels it on its own loop thread
- A task's soft time limit was reported through the success path, which stores
  nothing, so the result stayed `PENDING` and no `task_failure` was sent. The
  soft limit now fails the task the way any other exception does, with the
  state, the signal and the log entry that go with it
- A hard time limit that followed a soft one was mistaken for the soft limit
  that had already fired, so `on_timeout` never ran and a task that swallowed
  its soft limit was never reported at all. The two limits now act on different
  tasks and cannot be confused
- The soft time limit for a sync task was thrown into a thread by id without
  checking that the thread was still running the task it was meant for, so a
  limit that fired late landed in an unrelated task, or in an idle pool thread
  where it was never delivered and stayed pending for whatever ran next. The
  injection is now bound to the run it belongs to, and any undelivered exception
  is cleared when the task ends
- `SystemExit` or `KeyboardInterrupt` raised by an async task, `WorkerShutdown`
  and `WorkerTerminate` included, was re-raised by asyncio into the loop that
  ran it and closed it. The loop worker thread died with every task on it, and
  every later task sent to that worker raised `Event loop is closed`. Both are
  now contained in the task that raised them and reported as `WorkerLostError`,
  and a shutdown request reaches the worker thread that can act on it
- The `cancel_consumer` control command reported a queue as cancelled while the
  worker kept consuming from it
- `celery worker --purge` died at startup with "Cannot block on the background
  loop from inside a running event loop"
- A cold shutdown joined the pool's threads on the worker's event loop, so a
  worker with several loop workers and a long-running sync task could spend a
  minute answering nothing: no heartbeats, no control commands, no task
  callbacks
- Acks and rejects sent from the consumer's synchronous callbacks were tasks the
  loop held only weakly, so handing a message back to the broker was at the
  mercy of a garbage collection, and a failure in one of them was never reported
- The event dispatcher's old connection was closed by a task nobody kept, so a
  worker that reconnected often left connections open on the broker
- Cancelling the task consumer, closing the broker connection and cancelling the
  pidbox consumer each caught every exception on the way out, two of them
  without a word in the log, so a shutdown that failed for a reason other than a
  broker that had already gone looked exactly like a clean one
- A failure raised inside the consumer's own `close()` was swallowed as if the
  worker had no consumer at all
- A second interrupt arriving after the consumer was torn down raised
  `AttributeError` from inside the signal handler instead of escalating the
  shutdown
- The memory limit could not fire on a platform without `/proc` where importing
  `resource` fails, because the reader reported 0 KiB for its own failure
- Every `MainProcess` check in the worker was false, because the single-process
  stand-in for `multiprocessing.current_process()` never set its name. Warm and
  cold shutdown sent no `worker_shutting_down` signal, printed no shutdown
  banner and installed no second-Ctrl+C cold shutdown handler. The stand-in now
  reports `MainProcess` with index 0, the way `multiprocessing` describes a
  program that never forked
- `celery worker --detach` died in the daemonized grandchild. Closing the
  inherited descriptors raised `AttributeError` on the list of descriptors to
  keep, which every caller passes, and the daemon context passes the standard
  streams themselves rather than their numbers. Both forms are accepted now,
  only `EBADF` is ignored while closing so a real failure is no longer hidden,
  and the null device duplicated over the standard streams is closed again
  instead of leaking
- The node-name substitutions `%i` and `%I` read a process attribute that did
  not exist, so `-n w%i@host` silently produced `w0@host` from a fallback rather
  than from the process index. There is one process, so `%i` is `0` and `%I` is
  empty by design, and that is now what they expand from
- `celery beat` hung on shutdown when the scheduler could not be built. A bad
  `--scheduler` or a failing `setup_schedule` escaped before the service marked
  itself stopped, so `stop()` waited forever and took worker shutdown with it.
  Closing no longer builds a second scheduler either, which used to mask the
  original error, and the embedded thread logs what went wrong before it dies
- The worker's SIGUSR1 stack dump printed a `LOCAL VARIABLES` heading and a
  separator with nothing under them. The frame locals are printed again

#### Tasks and canvas

- `self.request` inside a sync task body was blank: no `id`, no `retries`, and
  `called_directly` still true. The worker runs sync task bodies in a thread
  through `sync_to_async`, and the request stack was a `threading.local`, so
  nothing the trace pushed was visible there. Most visibly this made
  `self.retry()` take its "called directly" branch and re-raise without ever
  publishing the retry, so a retried task hung in the `RETRY` state forever. The
  stack is now backed by a `ContextVar`, which `sync_to_async` carries into the
  thread
- `self.retry()`, `self.replace()` and `self.add_to_chord()` raised or published
  nothing from an async task body, and `autoretry_for` was ignored on async
  bodies entirely: wrapping the call to a coroutine function in `try/except`
  catches nothing, because calling it only builds the coroutine. Async bodies
  now retry, replace and extend a chord through the awaitable twins
- A `pydantic=True` task with an async body returned the coroutine instead of
  awaiting it
- `Task.send_event()` dropped the event when called from a task body, and from a
  sync body it blocked on the loop it was already standing on
- `Task.__call__` popped the request before the coroutine it returned had run,
  so an async body saw an empty `self.request`
- The async tracer ignored a task's custom `__call__`, reported a `RuntimeError`
  from the task as an internal error, and ran the body without the caller's
  context
- Task messages were published on whatever loop `async_to_sync` had just built,
  one connection per message, and the queue they were routed to was never
  declared, so a task published before the worker had ever run went to a queue
  the broker did not have. Messages now go out on the caller's loop, over that
  loop's connection, and declare their queue
- A connection cached for a loop that then closed left a socket nothing could
  close afterwards, one per `asyncio.run()`. A loop is now handed its connection
  back while it can still close it
- `send_task(connection=…)` and `send_task(producer=…)` were ignored on the sync
  path, which published on the app's own connection instead
- `group.apply_async(producer=…)` published with a producer of the app's
  choosing: `producer_or_acquire()` yielded `None` whatever it was given, and
  callers rebound their producer to its result. The async group ignored the
  argument outright
- A task with a `countdown` or an `eta` was published to the default queue on a
  quorum setup, and the eta rode along in a header no transport reads. Both now
  go out with the eta header on the queue the task routes to
- An `eta` header that is not a time was swallowed, and the task published for
  immediate delivery. It now raises where it is published
- A chord whose body was itself a chord never reported the header's failure. A
  chord's `task_id` option is its *header group's* id, since `freeze` assigns
  `self.id = self.tasks.id`, so `chord_error_from_stack` stored the error under
  a key nobody reads, while the result the caller was handed, the innermost
  body's, stayed `PENDING` and `get()` blocked until it timed out. The error now
  walks down to the body, and the inner header's members, which will never run
  either, are failed alongside it
- A chord header built from a generator was unrolled completely before any of
  its tasks were published, so the header could not be produced incrementally
  (upstream #3021). `_apply_tasks` had materialised the header to write
  `set_chord_size` before the first dispatch. It now looks one task ahead and
  writes the size before the last dispatch instead, so the final part return
  still always sees the size, without draining the generator
- A group nested inside another group froze its children in reverse, so a chord
  body received `group(a, group(b, c))` as `[a, c, b]`
- `group.apply_async(task_id="X")` returned a `GroupResult` with a random id
  under `task_always_eager`; the eager branch forwarded already-prepared options
  to `apply()`, which prepared them a second time and invented a new group id
- Group callbacks never ran. `promise(fun, weak=True)` wrapped bound methods in
  a plain weak reference, which a bound method cannot survive, so the callback
  was dead before first use; `barrier` marked itself ready on the first arrival
  and fired on `finalize()` having received none; a promise built with default
  arguments ignored them when called with none, so `ResultSet.on_ready` handed
  its callbacks `None` instead of the result set; and a result set only fired
  `on_ready` for async backends, so an eager group's `then()` callbacks never
  ran at all
- Exceptions raised inside a promise callback were dropped without a trace when
  no error handler was registered. They are logged now

#### Result backends

- Every async task failed outright when the result backend was disabled.
  `DisabledBackend` overrode the sync storage hooks but not their async twins or
  the abstract ones, so `astore_result` fell through to the base class and
  raised `AttributeError` from inside the tracer instead of quietly discarding
  the result. Reading a result or a group without a backend now reports the same
  "no result backend" message the sync path gives
- The async Redis backend saved and restored groups, and built its client,
  through the synchronous client library. A `rediss://` or `socket://` URL put a
  blocking `SSLConnection` or `UnixDomainSocketConnection` into an async pool,
  which connected with blocking socket code and then failed on its first
  command. The connection class is now swapped for its async twin, and a missing
  twin is reported as a configuration error rather than a crash
- `RedisBackend.on_task_call` returned `None` where the caller unpacks the
  result with `**`, so `Signature.election()` raised `TypeError`
- The async Redis wait ignored `timeout` and `on_message` and could overshoot a
  deadline by a full poll interval. It now trims the last sleep to whatever is
  left of the timeout
- `_astore_result` refused to overwrite a stored `FAILURE` or `REVOKED`, so a
  task that succeeded on retry stayed failed. Only `SUCCESS` is sticky now,
  decided in Python and enforced in one round trip by a Lua script, and a
  dropped duplicate write is logged with both states
- The filesystem backend computed its expiry cutoff from a naive epoch, so with
  the app on any timezone but UTC the subtraction shifted by the offset and
  deleted results that were still fresh
- `wait_for_pending()` and `iter_native()` took an `interval` argument and threw
  it away, always polling at `timeout / 20`. `iter_native()` also raised
  `TimeoutError` after it had already collected every result
- A revoke that arrived after the task had finished overwrote the result with
  `REVOKED`. `Control.revoke` reaches the worker over the broker, so the write
  lands whenever it lands; a chord header failure with a group body revoked and
  failed the body tasks in one breath, and `get()` raised `TaskRevokedError`
  instead of the error that had actually stopped the chord. A write of
  `REVOKED` now loses to any finished state, in the same check-then-set that
  already made `SUCCESS` sticky
- `EagerResult` overrode `forget()` and `revoke()` but inherited `aforget()` and
  `arevoke()`, which assigned to a read-only property and reached for an app an
  eager result does not have. Both raised `AttributeError`, which broke every
  await of them under `task_always_eager`

#### Broker connections

- `Mailbox._collect` waited for replies until `drain_events` timed out, which on
  a channel shared with a busy consumer it never does: it returns for as long as
  messages keep arriving. With no reply limit nothing ended the loop, so
  `inspect` and any other `broadcast(reply=True)` blocked on a set of replies
  that was already complete. The `timeout` is now the window it says it is
- The shared loop was stopped and closed with whatever was still running on it,
  so a transport's background tasks, among them consumer iterations, heartbeats
  and expiry refreshes, were reported as `Task was destroyed but it is pending!`
  at interpreter exit, sometimes trailed by a `no running event loop` traceback
  from the coroutine's next `await`. It now performs the same shutdown
  `asyncio.run` does
- `Connection.connection_errors`, `channel_errors` and `resource_locked_errors`
  answered with a generic default until something had been connected, which is
  exactly when they are asked, since the caller is usually about to connect or
  has just been disconnected. Against an unreachable AMQP broker the worker's
  recoverable-error handler therefore never saw aiormq's `AMQPConnectionError`
  and died with an unhandled traceback instead of the shutdown it was supposed
  to report. The tuples now come from the transport class, which does not
  require an instance
- `with Connection(...)` opened the connection on a throwaway event loop and
  closed it on another, so leaving the block raised `RuntimeError: Event loop is
  closed`. The sync context manager, `Control.purge()`, `Control.broadcast()`
  and `app.events.default_dispatcher()` now share one long-lived loop, which
  also unbreaks Flower and `celery -A app worker --purge`
- `with Connection(...)` raised from inside a running event loop, which is where
  Flower's tornado request handlers call it, so Flower's pages 500'd
- The sync `Connection` context manager entered from a coroutine running on the
  shared loop deadlocked instead of saying so
- `ensure_connection` retried on any exception at all, so a transport option
  that does not exist, which raises `TypeError` before a socket is opened, was
  retried forever behind one warning per attempt instead of being reported. It
  now retries what the transport calls a connection error, plus `OSError` for
  the socket and DNS failures underneath, and raises everything else
- Two concurrent first callers of `Connection.default_channel` each opened a
  channel, and one was left registered on the broker with nothing able to reach
  it. A `close` that failed left the connection marked closed and unrecoverable
- `Consumer.consume()` called again after `add_queue` re-consumed the queues it
  was already consuming and never declared the new one, so a queue added at
  runtime received nothing and the old ones delivered twice
- `cancel_by_queue` forgot the queue locally but left the broker consumer
  running, so messages kept arriving from a queue the caller had cancelled
- A consumer's `accept` list was not applied to the message it handed to
  callbacks, so a body in a content type the consumer had refused was decoded
  anyway
- `Producer.publish(retry=True)` ignored the retry policy and published once,
  and a `prefetch_count` was applied after the first consumer was registered,
  where the broker no longer applies it to that consumer
- A failed `declare` during `publish` was swallowed, so a queue or exchange that
  did not match the one on the broker looked like a successful publish into
  nothing
- Declaring a queue declared the queue alone, so a message published to its
  exchange was routed nowhere until something else declared the exchange and the
  binding
- A message body that would not decode was reported as a decode failure only if
  the transport happened to pass it on, and `Consumer.on_decode_error` was
  stored and never called
- `SimpleQueue(accept=[...])` applied the restriction only to `get(block=False)`,
  so a blocking `get` decoded content types the caller had refused
- `ConsumerMixin` passed its connection error handler where kombu expected a
  between-retries callback, so a broker that was down turned every retry into a
  `TypeError` instead of the handler's log line
- `ConsumerMixin.run()` caught every exception and started over, so a bug in
  `get_consumers` looped forever instead of reaching the caller
- A `broadcast(pattern=..., matcher=...)` did not carry the pattern to the
  nodes, so every worker ran a command meant for a few
- A pidbox reply ignored the serializer the mailbox was configured with and
  always went out as JSON
- A pidbox command handler defined as a coroutine function was never awaited:
  its coroutine object was sent back as the reply
- `Mailbox._collect` resolved the channel it was given and then built its reply
  consumer without it
- A mailbox read from two threads handed out two different reply queues, because
  its identity mixes in the calling thread while the reply queue it caches does
  not, so the collecting thread waited on a queue no reply was routed to

#### Valkey and Redis transport

- The transport rejected `block_timeout`, `queue_expires` and
  `requeue_check_interval`, three options its own documentation advertises. They
  were passed straight through to the client library, which raised `TypeError`
  before the first command ran. They are consumed by the transport now
- Every blocking consume ended in a read timeout. The client libraries read
  replies under a socket timeout of their own, five seconds by default, and pass
  no separate deadline for a blocking command, so a ten second `block_timeout`
  never survived. An idle worker churned a connection every five seconds. The
  socket timeout is now derived from `block_timeout`, and one configured shorter
  than the block is refused with an explanation
- `drain_events` ignored the timeout it was given and blocked for the full
  `block_timeout` instead. An idle worker fired ETA tasks up to ten seconds
  late, `SimpleQueue.get(timeout=0.5)` reported an empty queue after ten
  seconds, and `inspect ping --timeout 1` waited ten seconds with no workers
  running. The call now returns within the time it was given, and a timeout of
  zero polls without blocking
- A fanout message published while no consumer was blocked on the stream was
  dropped. The read asked for the end of the stream each time it ran rather than
  resuming from where the queue subscribed, so anything published between two
  drains was skipped: control commands and events vanished, and a mailbox call,
  which publishes before it drains, never saw its reply. The reader now resumes
  from the last message it saw, starting at the position the queue was bound at
- A delayed message went onto its queue up to a full `requeue_check_interval`
  before its eta, so with default settings an eta could fire a minute early. The
  sweep that moves due messages looks one interval ahead so that nothing falls
  due between two runs, and the deadline written for a delayed message now
  carries the same margin. The deadline written when the sweep restores a timed
  out message had the same gap and counted an early redelivery against
  `delivery_limit`
- A consumer callback that raised put its message back without counting the
  attempt, and said so only at debug level, so a message that breaks its
  callback every time circulated forever and `delivery_limit` could never act on
  it. The failure is now reported at error level with its traceback and the
  redelivery is counted. The path that drains expired messages skipped the same
  bookkeeping entirely and lost a message outright when the consumer never acked
  it
- An outage was reported as an empty queue. The consume script call, the
  blocking pop, the stream read and `get()` each caught every exception, logged
  one debug line and answered "nothing there", so a worker kept polling a dead
  socket and never saw a reason to reconnect, and `SimpleQueue.get_nowait()`
  raised `Empty` instead of the connection error. Broker failures now reach the
  caller
- A `drain_events` call could be cancelled although nobody had cancelled it,
  because it re-raised the cancellation of a consumer iteration that `close()`
  had stopped
- A binding pattern or routing key containing a regular expression metacharacter
  broke topic routing: `a(b` raised out of `publish()`, and `a+b` matched
  `aab`. Words are escaped individually now, which also fixes a `#` between two
  words, which could not match its zero word expansion
- A failed second ping left a connected pool behind with nothing referencing it,
  and two callers racing for the first channel orphaned a whole pair of clients.
  A `close()` cancelled while draining a channel left both sockets open although
  the connection had already marked itself closed. Neither path can leak a
  client now
- Closing a connection detached its clients before it drained its channels, so
  the requeue of what a channel held unacked, the restore of its prefetch buffer
  and the deletion of its auto-delete queues each ran against nothing and came
  out as a warning. The queue was left behind on the broker and its messages sat
  out the visibility timeout
- Cancelling one of two consumers on the same fanout queue stopped the stream
  read for both, so the remaining consumer went silent
- `Channel.get()` accepted a set of content types and ignored it, so a message
  came back willing to deserialise any content type at all
- A binding entry that cannot be parsed is now reported instead of skipped in
  silence, where it used to send a queue's whole traffic nowhere while the
  exchange looked correctly configured
- Celery opens a channel per unit of work on some paths, and the transport held
  every one of them until it closed. Channels now leave the list as they close

#### AMQP transport

- Every worker against RabbitMQ died at startup with `NOT_FOUND - no queue
  '<node>.celery.pidbox'`, and the tasks already sent were never run. Setting a
  prefetch count registers the running consumers again, because RabbitMQ fixes
  a consumer's credit when it is registered; that cancelled the mailbox
  consumer, and its queue is auto-delete, so the broker took the queue away
  between the cancel and the consume that followed. A consumer that does not
  acknowledge is now left alone, prefetch having no meaning for one
- The transport reported a healthy connection after the broker had closed it.
  aio-pika only resolves its "closed" future for a close this side asked for, so
  a broker restart or a server-side close left `connect()` returning at once,
  `is_connected` True and `drain_events` waiting on a buffer nothing could fill.
  A worker sat in RUN consuming nothing, and `ensure_connection()` reported
  success on a dead socket. The transport now follows aio-pika's connected event
  and its close callbacks: every channel of a lost connection reports the loss
  to its next caller as a `connection_errors` member and then moves itself to
  the replacement, with its queues, bindings and consumers restored, and a
  channel the broker closed on its own is reopened the same way
- `drain_events(timeout=0)` reported an empty buffer even with messages waiting,
  because `asyncio.wait_for` cancels the get before it has run at a zero
  timeout. That cost the worker a pass through its outer loop per message
- `apply_async` with `task_serializer="pickle"` or `"msgpack"` raised
  `LookupError: unknown encoding: binary`. The producer base64-wraps a binary
  payload to fit it into the JSON envelope and labels the content encoding
  "binary", which is not a Python codec. The wrapper is consumed on the way out
  and the serializer's own bytes are published unchanged, which is also what
  lets a compressed body reach the consumer intact
- A message fetched with `basic.get` decoded any content type the registry knew,
  including pickle, because the `accept` set was dropped on the way
- A multiple ack dropped only the tag it named from the channel's bookkeeping,
  so acking a lower tag afterwards sent the broker a tag it had already
  forgotten and got PRECONDITION_FAILED and a closed channel back
- The incoming buffer was fixed at a thousand messages whatever the prefetch, so
  it neither followed the credit window nor pushed back; with the default
  unlimited prefetch a deep queue put one parked task in memory per message on
  it. The buffer is sized from the prefetch now
- A prefetch count set while consumers were running changed nothing, since
  RabbitMQ fixes a consumer's credit when the consumer is registered. The
  running consumers are registered again
- The documented `heartbeat` transport option was dropped on the way to the
  broker, and `connection_timeout` and `ssl` were never forwarded at all.
  aio-pika ignores its keyword arguments when it is handed a URL, and aiormq
  reads the heartbeat, the timeout and the TLS files from the URL query alone,
  so they are folded into the URL
- A delivery whose buffering failed disappeared without a word, because aiormq
  runs that callback in a task per delivery and never looks at the result. It is
  logged and handed back to the broker now, and a body that cannot be decoded is
  reported rather than reaching the consumer as if nothing happened
- `get`, `purge`, `bind` and `unbind` on a queue the channel had not declared
  itself did nothing and said nothing: `get` answered None, which is what an
  empty queue looks like, and `purge` answered zero. A queue another channel
  declared is an ordinary thing to address, so these reach the broker, and a
  name that really does not exist comes back as its 404
- A message whose consumer was cancelled between the delivery and the drain was
  dropped and left unacknowledged until the channel closed
- Two consumers on one queue shared the first one's callback, so the second
  never ran and the first saw messages it had not asked for. The consumer tag on
  the delivery picks the callback
- A channel the broker closed replayed its buffered deliveries on top of the
  redeliveries the broker was already sending, running the same message twice

#### In-memory and filesystem transports

- The in-memory transport kept its queues as `asyncio.Queue` objects on the
  channel class, and each bound itself to the first event loop that blocked on
  it, so every later loop got "bound to a different event loop". A second
  `asyncio.run()` in the same process, or a suite with function-scoped loops,
  failed unless it cleared the class attributes in between. The queues are plain
  deques now: a drain that has to wait registers a future on its own running
  loop and a publish resolves those futures through the loop each came from, so
  a producer and a consumer on different loops or threads still exchange
  messages
- Cancelling a drain on the memory transport ate the next message. Each drain
  left a pending queue read per consumer behind, and the orphan took the
  following message and dropped it, which is what happened to every inspect
  reply after a `broadcast(reply=True)` timed out. Nothing leaves a queue now
  until there is a consumer to hand it to
- `drain_events(timeout=0)` blocked for a full second on the memory and
  filesystem transports instead of polling, and a timeout longer than a second
  came back early as a spurious timeout. The worker's batch loop drains with a
  zero timeout after each message, so ETA and shutdown checks were held up by a
  second per batch. Both transports honour the timeout now: zero polls and
  returns, a positive timeout returns within it, and no timeout waits
- A JSON payload that was not an object crashed the memory and filesystem
  channels with an `AttributeError` raised after the message had already been
  taken off the queue, so the message was gone and the drain loop broke. A
  payload that is not an envelope, and an envelope whose body cannot be decoded,
  is logged and delivered as opaque `application/data` bytes that a consumer can
  reject
- The filesystem transport deleted a message file while reading it and recorded
  nothing as unacknowledged, so requeue, reject with requeue, recover and
  closing a channel had nothing to put back and the message was lost. A message
  is claimed into an in-flight directory now and stays there until it is
  acknowledged or rejected
- Two workers binding queues to the same filesystem fanout exchange each erased
  the other's bindings, because a bind wrote the process's own view over the
  control file without reading it and a process that already knew the exchange
  never re-read the file. The control file is the record now: a bind reads it,
  changes it and writes it back under a lock, and the replacement is atomic
- A control file the filesystem transport could not parse was treated as no
  bindings at all, so a fanout publish went nowhere and said nothing.
  Unparsable content, text or binary, raises a channel error now
- The filesystem transport matched a queue name anywhere at the end of a
  filename, so queue `a` consumed the messages of queue `b.a`, and its
  millisecond timestamps let two messages published in the same millisecond come
  back out of order. Names are matched exactly and timestamps are nanosecond
- A `basic_cancel` from another task while a drain was in progress raised
  "dictionary changed size during iteration". Drains work from a snapshot of the
  consumers
- Acknowledging a delivery tag that was not outstanding with `multiple=True`
  acknowledged and destroyed every message in flight on the channel. An unknown
  tag acknowledges nothing now
- A drain always started at the first consumer, so a queue that always had
  messages starved the others and a control command queued behind a saturated
  task queue was never delivered. Consumers are served in turn
- A body the serializer could not decode was handed to the consumer as raw bytes
  with the exception swallowed, leaving no trace of why. The failure is logged,
  and only decoding errors are caught
- The filesystem transport's documentation had the incoming and outgoing data
  folders the wrong way round, and its example configured two directories that
  could never see each other's messages

#### Command line and control

- `celery list bindings` always ended in `AttributeError: 'Connection' object
  has no attribute 'manager'`. It now says which transports can list bindings
  and exits with an error on the ones that cannot
- `celery status -q` printed the full report anyway, and `celery status --json`
  put the node count after the JSON document, so nothing could parse its output.
  Both options now produce what they promise
- `celery inspect` and `celery control` repeated the last positional argument,
  so a command given two arguments received three
- `celery purge` reported success while purging nothing. Two separate faults: a
  queue the broker does not have raised a channel error that was swallowed, and
  because the broker closes the channel it raised on, every queue after it
  silently failed too; and underneath, the AMQP transport only purged queues
  that had been declared through the same channel, which the freshly opened
  channel of the command never had. Missing queues are now reported one by one
  on stderr, the rest are still purged, and the count at the end is the real one
- `celery worker --detach` passed the value of `--uid` and `--gid` on to the
  detached process as a stray positional argument after dropping the flag itself
- `--time-limit`, `--soft-time-limit`, `--max-tasks-per-child` and
  `--max-memory-per-child` were accepted, validated, and then dropped into a
  pool attribute nothing reads. They now set the settings the worker takes those
  limits from
- Options an app declares through `app.user_options` were added to the CLI
  commands for good rather than for the invocation, so a second app in the same
  process was offered options it knows nothing about and its command was then
  called with a keyword argument it has no parameter for
- `Inspect.scheduled()` and `reserved()` took `safe` and dropped it, so a caller
  asking for censored arguments got the arguments. Both ends now pass it to
  `Request.info()`, as `active` already did
- `celery report` printed an empty transport and an empty driver line for every
  app: it read `conn.transport.driver_name`, which is `None` until something
  connects, and `conn.transport_cls`, which no longer exists, and swallowed the
  `AttributeError`
- `conf.humanize()` and `celery report` raised on a broker URL no transport can
  serve, which is the configuration most worth reporting. Censoring no longer
  builds a `Connection` to mask the password
- `Celery.connection()` took `userid`, `password`, `virtual_host`, `port`,
  `ssl`, `transport`, `login_method` and `failover_strategy` and passed none of
  them on, so a caller spelling out its credentials got an anonymous connection
  instead of an error

#### Events, monitoring and Django

- Events were never buffered while the dispatcher was offline. The publish is a
  coroutine, so the failure it was watching for could not surface where it was
  looked for. Events that fail to publish are now buffered, logged at warning
  level, and flushed on the next successful publish
- A dispatcher constructed with an explicit channel handed that channel to the
  producer where its connection belongs, so the first publish asked the channel
  for a channel of its own
- `State.tasks_by_worker()` raised `AttributeError` on any task that had not
  been assigned to a worker yet
- The Django fixup closed the raw file descriptor of every open database
  connection when the worker pool started. That is what a forked child has to do
  with inherited descriptors, and nothing forks here, so Django went on using a
  socket whose number the operating system was free to hand out again
- Importing `celery.contrib.django.task` pulled in `django.db` at import time,
  which fails before Django is configured. The import now happens when the
  on-commit helpers run
- Two handlers bound to different instances of the same class collided in the
  signal dispatcher, and the second `connect()` was dropped without a word. A
  second app in a process with `DJANGO_SETTINGS_MODULE` set therefore received
  none of its Django fixup handlers. In the same dispatcher, reconnecting an
  already connected receiver leaked one finalizer per call, and a signal with
  caching enabled raised `TypeError` for `sender=None` or for the hostname
  strings the worker sends with
- `start_worker()` ran the embedded test worker under its own `asyncio.run()`
  while the test published through the process-wide loop, so the two shared
  transports across two loops. It now runs on the shared loop, which un-skips
  the `celery.contrib.testing` tests
- `start_worker()` hung forever when the embedded worker failed to start,
  instead of raising what went wrong
- `start_worker(logfile=None)` passed `""` on to the logging setup, which took
  it for a filename and opened the working directory

#### Serialization and utilities

- `accept` was matched against content types only, so the serializer names the
  same setting takes everywhere else (`accept=["json"]`) were refused with
  `ContentDisallowed`. Names and content types are now both accepted, and an
  unknown name raises `SerializerNotInstalled` instead of silently disallowing
  everything
- `Producer.publish(compression=...)`, `Producer(compression=...)` and celery's
  `task_compression` setting were accepted and ignored: the body went out
  uncompressed, even though messages carrying a `compression` header have always
  been decompressed on receipt. A headers mapping passed to `publish` is no
  longer written into, so a caller reusing one dict does not publish the
  previous message's envelope keys
- `enable_insecure_serializers` and `disable_insecure_serializers` raised a bare
  `KeyError` for a serializer name, and `disable_insecure_serializers` resolved
  names while it was already disabling, so a typo left the registry with
  everything disabled and nothing re-enabled. Names are resolved before any
  state changes
- Deserializing a type that is no longer registered reported `<class 'type'>`
  instead of the name recorded in the payload
- Sorting a heap holding a single event raised `IndexError`, and comparing a
  `timetuple` with a plain tuple recursed until the stack ran out, because the
  reflected comparison landed back in the same method. Both comparison
  directions are now computed directly, and an operand that is not an event
  returns `NotImplemented`
- `as_url` took a query string and threw it away, so the broker URL in the
  startup banner lost `ssl_cert_reqs` and every other option. Values keep their
  slashes, so certificate paths stay readable
- Overwriting an existing key in an `LRUCache` that was at its limit evicted the
  oldest entry, so a cache of N keys could hold N-1
- Re-adding an item to a `LimitedSet` refreshed its expiry everywhere except the
  eviction heap, so a task id revoked twice still expired at the time of the
  first revoke and was dropped first under length pressure. Eviction now skips
  heap entries that no longer match the item's current one
- Comparing a `LimitedSet` with anything that was not a `LimitedSet` raised
  `AttributeError`, so even a membership test against a plain list blew up. Such
  a comparison is simply false now
- A `regen` wrapping anything re-iterable other than a generator handed out its
  already consumed elements a second time, because every lookahead called
  `iter()` on the source afresh and restarted it. The source is bound once now,
  and exhausting it marks the sequence complete on the first lookahead rather
  than on the one that overshoots
- `matcher.match` used `glob` whatever `_set_default_matcher` had been given,
  and reported an unregistered matcher as a `KeyError`
- `setup_logging(loglevel=None)`, documented as attaching the handler without
  touching the level, raised `TypeError`
- `draw_node(obj)` and `draw_edge(a, b)` on a graph formatter raised `dict()
  argument after ** must be a mapping, not NoneType`, so drawing a graph without
  explicit attributes was impossible
- The repr of a beat schedule entry never closed its angle bracket
- `imgcat` accepted and discarded arbitrary keyword arguments, so asking for a
  width or a height returned a plain inline image and no error. Unknown options
  are rejected
- The fast-forward date delta accepted and discarded arbitrary keyword
  arguments, so a misspelled field such as `minutes=` produced a delta that
  moved nothing. Unknown fields are rejected

### Changed

- Moved the shared loop runner to `kombu.utils.eventloop`, so kombu and celery
  drive a connection from the same loop; `celery.utils.eventloop` re-exports it
- `Message`, `Queue`, `SimpleQueue`, `Connection`, `Producer` and `Consumer` no
  longer end their signatures in `**kwargs`. Options they do not implement,
  upstream kombu's `bindings` and `auto_declare` and the broker settings this
  fork takes in the URL among them, were accepted and dropped; they are now a
  `TypeError`. `Consumer(on_decode_error=...)` is a named argument
- `Producer.publish` gained `ensure` and `revive`: a retried publish reconnects
  and starts over on a fresh channel
- `Celery.connection()`, `connection_for_read()` and `connection_for_write()`
  take `(url, transport_options, heartbeat)`. The URL carries the credentials,
  the virtual host and the port; passing them separately is now a `TypeError`
- `broker_heartbeat` is read again: it becomes a transport option for `amqp` and
  `amqps` URLs, where the transport turns it into a protocol-level heartbeat.
  Other transports are left alone, since Redis hands options it does not
  recognise to redis-py
- Every remote control command has an awaitable twin, `Control.apurge()` among
  them, and `Consumer.cancel_task_queue` is a coroutine
- The eta a transport delays delivery by is set where the message is published,
  not by a signal receiver registered once per process, so `before_task_publish`
  receivers see the properties that go on the wire
- `worker_process_init` is now sent from each loop worker thread as it comes up,
  rather than once from the thread that starts the pool, and
  `worker_process_shutdown` is sent when a loop worker stops. Nothing was ever
  sent at shutdown, so listeners that release per-worker resources never ran
- `terminate_job()` takes the id of the job to stop instead of a process id. The
  asyncio pool runs tasks in threads and has no per-task pid to address
- A blueprint's `on_start` callback may be a coroutine function, and the
  worker's is one
- `block_timeout`, `visibility_timeout` and `requeue_check_interval` are checked
  when a Valkey or Redis channel is created. Zero turned the consumer wait and
  the visibility sweep into busy loops and a negative value put every deadline
  in the past, both without complaint; `requeue_check_interval` used to warn and
  fall back to its default rather than telling the caller its setting was wrong
- `store_processed` on the filesystem transport now decides what happens when a
  message is acknowledged, keeping the file in the processed folder instead of
  deleting it. It used to decide whether a copy was kept while the message was
  being read. Unacknowledged messages live in an `inflight` subdirectory of the
  incoming data folder until they are acknowledged, rejected or the channel
  closes
- `basic_recover` on the AMQP transport reaches the aiormq channel through
  `get_underlay_channel()` instead of aio-pika's deprecated `channel` property,
  which warns and raises on a channel that is not open
- `parse_iso8601` is gone. Nothing called it and it was wrong: it passed the raw
  fraction digits to the microsecond argument, so a half-second parsed as five
  microseconds, and a year-only string raised `TypeError` instead of
  `ValueError`. `maybe_iso8601` parses both correctly and is what the codebase
  uses
- The `flower` extra no longer installs Flower itself, only Flower's other
  dependencies. Flower requires upstream `celery` from PyPI, which installed
  over this package for anyone who was not resolving inside this workspace.
  Install it with `pip install "celery-asyncio[flower]" && pip install flower
  --no-deps`
- Dropped the `[tool.uv] override-dependencies` entry that neutralised upstream
  `celery`; nothing in the project pulls it in any more
- The `amqp` extra takes `aio-pika>=9.5.0,<11`, and the development pin moves to
  10.0.1, which the AMQP suite is verified against
- Raised the minimum `asgiref` version to 3.8.0
- The `3.14t` CI job ran with the GIL re-enabled. msgpack 1.2.2 declares
  free-threading support, but `_brotli` and `ephem._libastro` do not, and either
  one turns the GIL back on for the whole process, so the job sets `PYTHON_GIL=0`
- Bumped the dev dependencies to ty 0.0.77, msgpack 1.2.2 and requests 2.34.2,
  moved `pre-commit-hooks` to v6.0.0, and refreshed 28 locked transitive
  packages including click 8.5.0 and mkdocstrings-python 2.0.8
- `ephem` and `tblib` join the dev group, so the solar schedule tests and the
  remote-traceback test run instead of being skipped
- Merged the `kombu-asyncio` package into this repository; `kombu` now ships as
  a top-level package of `celery-asyncio` instead of a separate install
- Restored the per-rule reasons on the ruff `ignore` list, lost in the merge

### Added

- A Broker API (kombu) section in the docs nav: Connection, producers and
  consumers, exchanges and queues, and the simple interface
- A testing page in the user guide: how to enable the `celery.contrib.pytest`
  fixtures with `pytest_plugins`, what each fixture does, and how an `async def`
  task behaves called directly versus through a worker
- Documentation for `task_acks_on_failure`, `task_acks_on_timeout`,
  `worker_prefetch_multiplier`, `worker_enable_prefetch_count_reduction`,
  `worker_cancel_long_running_tasks_on_connection_loss`,
  `worker_deduplicate_successful_tasks`, the two soft-shutdown settings, and the
  Valkey/Redis backend's `additional_connection_errors` transport option
- CI runs the celery integration suite, which nothing had ever run
- Each pytest-xdist worker runs the integration suite against a Redis database
  of its own, so parallel workers no longer share broker queues, fanout channels
  or the keys the test tasks write to. Without it `inspect` saw every worker's
  embedded worker. Both integration suites stay in databases 10 to 15 and leave
  the low ones, database 0 above all, to whatever else is on the machine
- A `global_pubsub` marker for the three tests that assert on the set of active
  Redis PUBSUB channels. Redis reports those per server rather than per
  database, so CI runs them in a step of their own

### Removed

- Autoscaling: the `--autoscale` option, the `worker_autoscaler` setting, the
  `pool_grow`, `pool_shrink` and `autoscale` control commands and their client
  methods. The bootstep was never in the worker blueprint, its `create()`
  returned `None`, and the asyncio pool has no `grow()` or `shrink()`, so the
  commands raised `AttributeError` and `--autoscale` only pinned concurrency to
  the low end of the range
- 20 settings that nothing read: `broker_failover_strategy`,
  `broker_login_method`, `broker_native_delayed_delivery_queue_type`,
  `broker_pool_limit`, `broker_port`, `broker_user`, `broker_password`,
  `broker_vhost`, `result_compression`, `result_exchange`,
  `result_exchange_type`, `worker_agent`, `worker_detect_quorum_queues`,
  `worker_disable_prefetch`, `worker_eta_task_limit`, `worker_lost_wait`,
  `worker_pool_putlocks`, `worker_proc_alive_timeout`, `worker_timer` and
  `worker_timer_precision`, along with the worker attributes that carried the
  prefork ones
- The worker options `-O` / `--optimization`, `--disable-prefetch` and
  `--autoscale`. The only optimization profile described how the prefork pool
  handed work to its children, and prefetching in the asyncio pool is bounded by
  its semaphore
- `app.producer_pool`, which only raised, and `app.producer_or_acquire()`, which
  acquired nothing: producers are passed as ordinary arguments. `app.pool`,
  `app._acquire_connection()` and `app.connection_or_acquire()` go with them
- The sync `amqp.send_task_message`; use `asend_task_message`
- `store_errors` from `build_tracer()` and `build_async_tracer()`, which never
  read it, `create_missing` from `Router`, which routed by it nowhere, `eager`
  from `chord.run()` and `chord.arun()`, which neither read nor forwarded it,
  and `TaskRegistry.regular()`, `periodic()` and `filter_types()`
- `BaseResultConsumer` and the Valkey/Redis `ResultConsumer`. Result fetching
  polls, so both were no-op stubs nothing called, as were the `_pending_results`
  and `_pending_messages` maps the backends built for them, along with
  `Backend.prepare_persistent`, `Backend.subpolling_interval`,
  `MESSAGE_BUFFER_MAX`, `pending_results_t` and both `_iter_meta`
  implementations
- `Consumer.recover`, `Consumer.iterate` and the consumer's async iterator
  protocol, `ConsumerMixin.maybe_conn_error`, `ConsumerProducerMixin`,
  `Connection.qos_semantics_matches_spec`, `Mailbox.producer_pool` and the
  transport alias table
- `kombu.common.drain_consumer`, `itermessages`, `collect_replies`, `send_reply`
  and `ignore_errors`. Draining is what `Connection.drain_events` and
  `kombu.common.eventloop` are for
- `kombu.utils.scheduling`, `kombu.utils.collections`, `kombu.utils.div` and
  `kombu.utils.time`, none of which had a caller left
- The unused half of `kombu.log` (`LogMixin`, `Log`, `setup_logging`,
  `get_loglevel`, `safeify_format`, `naive_format_parts`, `DISABLE_TRACEBACKS`),
  of `kombu.utils.encoding` (`from_utf8`, `default_encode`, `default_encoding`
  and the encoding-file globals), of `kombu.utils.compat` (`coro`,
  `detect_environment`, `register_after_fork`), of `kombu.utils.text`
  (`escape_regex`, `fmatch_iter`, `fmatch_best`), of `kombu.utils.functional`
  (`ChannelPromise`, `shufflecycle`, `fxrangemax`, `accepts_argument`, and the
  `promise`/`maybe_promise` aliases), and `Logwrapped` from `kombu.utils.debug`
- `parse_url`, `parse_ssl_cert_reqs` and the `ssl_available` flag: connections
  parse URLs through `url_to_parts`, and the Valkey backend builds its own ssl
  options
- The kombu exceptions nothing raises: `VersionMismatch`, `LimitExceeded`,
  `ConnectionLimitExceeded`, `ChannelLimitExceeded`, `ResourceError`,
  `NotBoundError` and `HttpError`
- The deprecated re-exports from `kombu.utils`; import from the module that
  defines the name. `symbol_by_name` stays. `safe_str`, `safe_repr` and
  `_safe_str` no longer take an `errors` argument they never used
- `Hub`, `get_event_loop`, `set_event_loop` and `LaxBoundedSemaphore` from
  `celery.utils.scheduling`, and `default_socket_timeout` from
  `celery.utils.threads`. Nothing in celery, kombu, the tests or the examples
  called them; the worker schedules through `Timer` and asyncio directly
- The embedded beat service no longer takes a `thread` flag or a
  `max_interval`. Neither did anything: there is no process variant left, and
  the thread always runs on a one second interval so that stopping does not wait
  out a long sleep. Passing either is now an error instead of a silent no-op
- The compat-module machinery in `celery.local`. Its module list was an empty
  literal, so nothing it fed could ever run; `create_module` loses the two
  arguments only that path passed
- `Signal.send_robust`, which was a plain alias of `send`, the alarm helpers on
  the signal wrapper, `CeleryOption.default_value_from_context`,
  `EventReceiver.itercapture`, the synchronous `wakeup_workers`,
  `State.tasks_by_timestamp`, and `BaseLoader.init_worker_process` /
  `on_worker_process_init`
- `Blueprint.connect_with`, `CycleError`, `fill_paragraphs`,
  `load_extension_classes`, `iter_open_logger_fds`, the process-aware logger
  patch, the deprecated `Callable` alias and the base64 wrappers in the
  serialization utilities, none of which had a reference outside their own
  definition and tests
- The billiard-era `MP_MAIN_FILE` branch in task naming. A task defined in
  `__main__` is still named after the app's main module
- Unused Valkey/Redis transport state: the `supports_native_delayed_delivery`
  flag no caller consults, a default health check interval nothing read, a
  resolved exception tuple and the helper behind it, an exchange to queue map,
  an in memory mirror of the binding table that routing never consulted, and a
  connection id stored by both the transport and every channel. The memory and
  filesystem channels lose the same kind of unread state, along with the unused
  pattern field of the filesystem binding tuple
- The blanket `except` around an AMQP `basic.get`, which turned a real broker or
  channel error into "the queue is empty", and two unreachable "cannot recover"
  branches in `basic_recover`
- The `zstd` extra. PEP 784 put zstd in the stdlib as of 3.14, this package's
  floor, so `zstandard` was already unused
- The unused `unit` and `integration` pytest markers, and the vestigial
  `UV_NO_SOURCES` from the workflows: there is no `[tool.uv.sources]` table
- Requirements no longer list `kombu-asyncio` as a dependency
- `UPSTREAM-PLAN.md`. The sweep it planned has landed and git history keeps the
  document

## v6.0.0a5

### Fixed

- Receiving an AMQP message with a TTL raised `AttributeError` (kombu-asyncio 6.0.0a5)

### Changed

- Every re-raise now names its cause, so a traceback points at the original error
  instead of stopping at the exception celery raised in its place

## v6.0.0a4

Ported every applicable fix from a sweep of upstream Celery and Kombu, and
fixed the fork-only defects the sweep turned up along the way.

### Added

- `AsyncResult.exists()` and its async twin
- `time_limit` and `soft_time_limit` on `task.request`
- Separate `acks_on_failure` and `acks_on_timeout` task options
- `additional_connection_errors` transport option for the Valkey/Redis backend
- Warning when routing is declared as a task attribute

### Fixed

- Publishing opened a broker connection per task
- Chord counter double-counted on redelivery
- A failing step in a chain never reached the chord body
- Chains of chords were nested instead of flat; empty groups broke `as_tuple`
- Eager chains kept running past `Ignore` and `Reject`; `EagerResult` had no `aget()`
- Crontabs matched against the wrong timezone, and DST gaps were skipped
- Beat kept a broker connection it never used, and lost entries that asked to wait
- `send_task` by name ignored the task's own options
- PEP 649 lazy annotations broke task registration
- Revoked tasks were not marked `REVOKED` in the backend
- Cold-shutdown terminations were reported as task failures
- Reconnects lost in-flight bookkeeping, and broken connections were reused
- The event dispatcher dropped and leaked buffered events
- `autoretry_for` was ignored on async tasks
- Passwords in failover URLs were logged in the clear
- `redis_backend_use_ssl` was ignored on `redis://`, and sentinel ACL credentials were dropped
- Routing-only queues were added to the consumer set
- Control and event queues are now exclusive by default
- Django connections were opened only to be closed again

### Fixed (production readiness audit)

- `LoopWorker.start()` returned before its event loop was running
- `LoopWorker.stop()` left the loop unclosed, leaking its self-pipe on every pool restart
- The hard-timeout timer for sync tasks was never cancelled, parking a thread per task
- `CancelledError` was swallowed in the async task path instead of propagating
- The timer scheduled on the wall clock, so a clock step shifted or stampeded pending entries
- A deep backlog could starve the `max_tasks_per_child` and `max_memory_per_child` checks
- `celery-asyncio[hiredis]` and `[libvalkey]` installed nothing
- A local `uv build` swept vendored virtualenvs into the sdist

## v6.0.0a3

- Dual Valkey/Redis support; `redis` backend module renamed to `valkey_redis`
- API reference (mkdocstrings) and migration guide
- Flower packaged as a `[flower]` extra
- Soft time limits for sync tasks in the thread pool
- Redis PUBSUB replaced with polling in the result backend
- Django 6.0 Tasks backend removed in favour of
  [django-tasks-celery](https://github.com/oliverhaas/django-tasks-celery)
- Memcached backend, Python 2 compat shims, and dead code removed

## v6.0.0a2

Initial alpha of celery-asyncio.

### What works

- Async worker with hybrid asyncio + thread pool
- `async def` and regular `def` tasks in the same worker
- Valkey/Redis transport (with sorted-set priority queues, Lua scripts, fanout)
- AMQP transport (via aio-pika, RabbitMQ)
- Full CLI (`celery worker`, `celery inspect`, `celery control`, `celery result`)
- Task events and Celery Flower monitoring
- Worker restart (max tasks, max memory, stuck threads)
- Task timeouts (soft and hard, async and sync)
- Django 6.0 Tasks support via [django-tasks-celery](https://github.com/oliverhaas/django-tasks-celery)
- Delayed/scheduled tasks (countdown, eta)
- Task priority
- Task retries

### What's not yet tested

- Multi-worker deployments
- Rate limiting and autoscaling

### Breaking changes from upstream Celery

- Requires Python 3.14+
- Requires kombu-asyncio (not upstream kombu)
- Removed eventlet, gevent, and prefork pool backends
- Removed billiard dependency
- Default pool is `asyncio` (not `prefork`)
- Bootsteps are async (`async def start/stop`)
