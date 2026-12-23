# Django Integration

## Django 6.0 Tasks

For Django 6.0's `django.tasks` API (DEP 14) with celery-asyncio, use the [django-tasks-celery](https://github.com/oliverhaas/django-tasks-celery) package. It provides a backend that bridges Django's `@task` / `enqueue()` API with Celery's message-passing infrastructure.

## Classic Django + Celery

The traditional Django integration also works. Create a Celery app in your Django project:

```python
# myproject/celery.py
import os
from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "myproject.settings")

app = Celery("myproject")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
```

```python
# myproject/__init__.py
from .celery import app as celery_app
__all__ = ("celery_app",)
```

## Send a task when the transaction commits

A task that is sent inside a transaction can start before the rows are visible to it. `delay_on_commit()` and `apply_async_on_commit()` send it with [`transaction.on_commit()`](https://docs.djangoproject.com/en/stable/topics/db/transactions/#performing-actions-after-commit), and at once when there is no transaction. They return nothing, because the task has no id yet.

```python
from django.db import transaction

def create_order(request):
    with transaction.atomic():
        order = Order.objects.create(customer=request.user)
        send_invoice.delay_on_commit(order.pk)
    return HttpResponse(status=201)
```

They use the database connection, so in an async view or task Django stops them with `SynchronousOnlyOperation`. Await `adelay_on_commit()` or `aapply_async_on_commit()` there. Django has no async transactions: code inside `transaction.atomic()` runs in a `sync_to_async` function and calls the sync form.

## Database connections

Django opens one database connection per thread. Its async ORM (`aget`, `acreate`, `async for`) runs the queries in a thread too.

- A sync task uses the connection of its sync worker thread.
- An async task gets a thread of its own at its first query. All its ORM calls and `sync_to_async` functions run there one after the other, as in an async Django view. The queries of different tasks run in parallel. A task that makes no such call starts no thread.

The worker closes the connections of a task when the task ends, also when it fails, is revoked or hits a time limit. So `CONN_MAX_AGE` and `CELERY_DB_REUSE_MAX` do not keep a connection from one async task to the next.

A query that is already running cannot be cancelled. The task is reported at once, but it keeps its slot in the loop worker until the query ends, so as many hung queries as there are slots stop all async tasks of that loop worker. Set a limit on the server, for example `"OPTIONS": {"options": "-c statement_timeout=30000"}` (milliseconds) for PostgreSQL.

### How many connections

A worker can open up to this many connections to each database:

```text
loop workers x loop concurrency + sync workers
```

That is 11 with the defaults (1 x 10 + 1). Add the numbers of all workers and web processes, and keep the sum below `max_connections` of the server, which is 100 by default in PostgreSQL. With `--loop-concurrency=1000`, a burst of async tasks that use the ORM needs 1000 connections, and the tasks above the limit of the server fail. Run tasks that need such a high concurrency in a worker of their own, with a separate queue, and keep the ORM out of them.

An error callback (`link_error`) with the arguments `request, exc, traceback` runs inside the worker, like the hooks of a task (`on_success`, `on_failure`, ...) and the receivers of its signals. For an async task the plain functions among them run in another thread than the task, so one that uses the ORM opens a second connection, which the worker closes when the function ends. If async tasks have such functions, count the loop concurrency twice, also for the `max_size` of a connection pool.

A task that has queried once holds its connection until it ends. Before a long wait, it can give the connection back (with `CONN_MAX_AGE = 0`, the default):

```python
from asgiref.sync import sync_to_async
from django.db import close_old_connections

@app.task
async def import_orders(shop_id):
    shop = await Shop.objects.aget(pk=shop_id)
    await sync_to_async(close_old_connections)()
    orders = await fetch_orders(shop.url)
```

### Connection pool

A new connection costs a few milliseconds per task. With Django's [connection pool](https://docs.djangoproject.com/en/stable/ref/databases/#connection-pool) (PostgreSQL, `psycopg[pool]`), tasks take an open connection and give it back when they end:

```python
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "CONN_MAX_AGE": 0,  # The pool does not work with persistent connections.
        "CONN_HEALTH_CHECKS": True,  # Replaces connections that the server has closed.
        "OPTIONS": {"pool": {"min_size": 2, "max_size": 11}},
    },
}
```

Set `max_size` to at least the number of slots, 11 with the defaults. All tasks of the worker share the pool, and a task that gets no connection within the `timeout` of the pool (30 seconds by default) fails. Without `max_size` the pool has 4 connections.

### SQLite

SQLite allows one writer at a time. Async tasks write over several connections, so tasks that write at the same time can fail with "database is locked". Use `--loop-concurrency=1`, or let the writers wait for each other with `"OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 20}`.

An embedded worker in a test that uses the in-memory test database fails with "database table is locked" instead. Set `CELERY_WORKER_LOOP_CONCURRENCY = 1` in the test settings.

### Thread-sensitive code

`sync_to_async` functions of different async tasks run in different threads, at the same time. If your code relied on only one of them running at a time, give it a thread of its own:

```python
from concurrent.futures import ThreadPoolExecutor

from asgiref.sync import sync_to_async

one_at_a_time = ThreadPoolExecutor(max_workers=1)

@app.task
async def print_label(order_id):
    await sync_to_async(send_to_printer, thread_sensitive=False, executor=one_at_a_time)(order_id)
```

Keep the ORM out of such a thread: the worker does not close its connections.

Await the asyncio tasks that a task starts. Those that are still running after their task ended share one connection that the worker does not close. If it drops once, their queries fail until the worker is restarted.
