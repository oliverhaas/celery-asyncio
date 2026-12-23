# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Django-specific customization."""

import asyncio
import os
import sys
import threading
import warnings
from collections.abc import Callable, Coroutine
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast

from asgiref.sync import SyncToAsync, ThreadSensitiveContext
from kombu.utils.imports import symbol_by_name
from kombu.utils.objects import cached_property

from celery import _state, signals
from celery.exceptions import FixupWarning, ImproperlyConfigured
from celery.local import Proxy
from celery.utils.dispatch.signal import runs_on_loop
from celery.utils.log import get_logger
from celery.utils.threads import thread_cleanup

if TYPE_CHECKING:
    from types import ModuleType
    from typing import Protocol

    from django.db.utils import ConnectionHandler

    from celery.app.base import Celery
    from celery.app.task import Task
    from celery.worker import WorkController

    class DjangoDBModule(Protocol):
        connections: ConnectionHandler


__all__ = ("DjangoFixup", "fixup")

logger = get_logger(__name__)

ERR_NOT_INSTALLED = """\
Environment variable DJANGO_SETTINGS_MODULE is defined
but Django isn't installed.  Won't apply Django fix-ups!
"""


def _unwrap_app(app: Celery) -> Celery:
    """Return the app behind a proxy such as ``current_app``."""
    return app._get_current_object() if isinstance(app, Proxy) else app


def _verify_django_version(django: ModuleType) -> None:
    # 4.1 is the first with ``connections.all(initialized_only=...)``.
    if django.VERSION < (4, 1):
        raise ImproperlyConfigured("celery-asyncio requires Django 4.1 or later.")


def fixup(app: Celery, env: str = "DJANGO_SETTINGS_MODULE") -> DjangoFixup | None:
    """Install Django fixup if settings module environment is set."""
    SETTINGS_MODULE = os.environ.get(env)
    if SETTINGS_MODULE and "django" not in (app.loader_cls or "").lower():
        try:
            import django
        except ImportError:
            warnings.warn(FixupWarning(ERR_NOT_INSTALLED), stacklevel=2)
        else:
            _verify_django_version(django)
            return DjangoFixup(app).install()
    return None


class DjangoFixup:
    """Fixup installed when using Django."""

    def __init__(self, app: Celery):
        self.app = app
        if _state.default_app is None:
            self.app.set_default()
        self._worker_fixup: DjangoWorkerFixup | None = None

    def install(self) -> DjangoFixup:
        # Need to add project directory to path.
        # The project directory has precedence over system modules,
        # so we prepend it to the path.
        sys.path.insert(0, os.getcwd())

        self._settings = symbol_by_name("django.conf:settings")
        self.app.loader.now = self.now

        if not self.app._custom_task_cls_used:
            self.app.task_cls = "celery.contrib.django.task:DjangoTask"

        # Several Django apps can share a process, and each fixup handles only its own app.
        signals.import_modules.connect(self.on_import_modules, sender=self.app)
        signals.worker_init.connect(self.on_worker_init)
        return self

    @property
    def worker_fixup(self) -> DjangoWorkerFixup:
        if self._worker_fixup is None:
            self._worker_fixup = DjangoWorkerFixup(self.app)
        return self._worker_fixup

    @worker_fixup.setter
    def worker_fixup(self, value: DjangoWorkerFixup) -> None:
        self._worker_fixup = value

    def on_import_modules(self, **kwargs: Any) -> None:
        # call django.setup() before task modules are imported
        self.worker_fixup.validate_models()

    def on_worker_init(self, sender: WorkController | None = None, **kwargs: Any) -> None:
        # The worker is the sender of worker_init, so the app is checked here and not in connect().
        worker_app = getattr(sender, "app", None)
        if worker_app is not None and _unwrap_app(worker_app) is not _unwrap_app(self.app):
            return
        self.worker_fixup.install()

    def now(self, utc: bool = False) -> datetime:
        return datetime.now(UTC) if utc else self._now()

    def autodiscover_tasks(self) -> list[str]:
        from django.apps import apps

        return [config.name for config in apps.get_app_configs()]

    @cached_property
    def _now(self) -> datetime:
        return symbol_by_name("django.utils.timezone:now")


class _TaskThread(ThreadPoolExecutor):
    """The thread for the ORM calls of one async task, started by the first of them."""

    used = False
    _ident: int | None = None

    def __init__(self) -> None:
        super().__init__(max_workers=1)

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        # ``asyncio.run`` in the thread would wait forever for the thread that it blocks.
        if threading.get_ident() == self._ident:
            raise RuntimeError("Single thread executor already being used, would deadlock")
        self.used = True
        return super().submit(self._call, fn, *args, **kwargs)

    def _call(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        self._ident = threading.get_ident()
        return fn(*args, **kwargs)


class _Recycles(threading.local):
    """How often this thread kept its connections, which are its own as well."""

    count = 0


class DjangoWorkerFixup:
    def __init__(self, app: Celery) -> None:
        self.app = app
        self._db_recycles = _Recycles()
        self.db_reuse_max = self.app.conf.get("CELERY_DB_REUSE_MAX", None)
        self._db = cast("DjangoDBModule", import_module("django.db"))
        self._cache = import_module("django.core.cache")
        self._settings = symbol_by_name("django.conf:settings")

        self.interface_errors = (symbol_by_name("django.db.utils.InterfaceError"),)
        self.DatabaseError = symbol_by_name("django.db:DatabaseError")

    def django_setup(self) -> None:
        import django

        django.setup()

    def validate_models(self) -> None:
        from django.core.checks import run_checks

        self.django_setup()
        if not os.environ.get("CELERY_SKIP_CHECKS"):
            run_checks()

    def install(self) -> DjangoWorkerFixup:
        signals.beat_embedded_init.connect(self.close_database)
        signals.task_prerun.connect(self.on_task_prerun)
        signals.task_postrun.connect(self.on_task_postrun)
        self.app._async_task_wrapper = self.run_async_task
        self.close_database()
        self.close_cache()
        return self

    # Both for the connections of the thread that the task's body runs in.
    @runs_on_loop
    def on_task_prerun(self, sender: Task, **kwargs: Any) -> None:
        """Called before every task."""
        if not getattr(sender.request, "is_eager", False):
            self.close_database()

    @runs_on_loop
    def on_task_postrun(self, sender: Task, **kwargs: Any) -> None:
        # See https://groups.google.com/group/django-users/browse_thread/thread/78200863d0c07c6d/
        if not getattr(sender.request, "is_eager", False):
            self.close_database()
            self.close_cache()

    async def run_async_task(self, run: Callable[..., Coroutine[Any, Any, Any]], *args: Any) -> Any:
        """Run an async task with its own thread for the ORM, as Django runs an ASGI request.

        Only that thread can close the connections that the async ORM opens in it.
        """
        context, thread = ThreadSensitiveContext(), _TaskThread()
        # Not entered: before asgiref 3.12 its exit blocks the event loop until the thread is done.
        SyncToAsync.thread_sensitive_context.set(context)
        executors = SyncToAsync.context_to_thread_executor
        executors[context] = thread
        # Its errbacks run in a thread of the event loop, where no task ends to close their connections.
        thread_cleanup.set(self._close_task_database)
        try:
            return await run(*args)
        finally:
            # An asyncio task that outlives this one must not use a thread that has ended.
            executors[context] = SyncToAsync.single_thread_executor
            if thread.used:
                # A cancelled task can leave its query running, and the close is queued behind it. The
                # task keeps its slot until then, so that the slots limit the number of connections.
                closed = thread.submit(self._close_task_database)
                thread.shutdown(wait=False)
                # The task is reported, so a loop that stops during this wait loses nothing.
                cast("Any", asyncio.current_task())._log_destroy_pending = False
                await asyncio.shield(asyncio.wrap_future(closed))

    def _close_task_database(self) -> None:
        # The thread ends with the task or can idle for long, so CELERY_DB_REUSE_MAX keeps no connection in it.
        try:
            self._close_database()
        except Exception:
            logger.exception("Failed to close the database connections of an async task")

    def close_database(self, **kwargs: Any) -> None:
        if not self.db_reuse_max:
            return self._close_database()
        if self._db_recycles.count >= self.db_reuse_max * 2:
            self._db_recycles.count = 0
            self._close_database()
        self._db_recycles.count += 1

    def _close_database(self) -> None:
        # The connection *pool* is deliberately left alone. Upstream closes it
        # under prefork (a4f9beb41), where each child owns one. This worker is a
        # single process sharing one pool, and this runs on every task prerun and
        # postrun, so closing it would leave pooling adding a layer and nothing
        # else. `initialized_only` is upstream cc3350ef9.
        for conn in self._db.connections.all(initialized_only=True):
            # Async ORM calls leave a wrapper with nothing open, and close() on it
            # raises SynchronousOnlyOperation inside the event loop.
            if conn.connection is None:
                continue
            try:
                conn.close()
            except self.interface_errors:
                pass
            except self.DatabaseError as exc:
                str_exc = str(exc)
                if "closed" not in str_exc and "not connected" not in str_exc:
                    raise

    def close_cache(self) -> None:
        try:
            self._cache.close_caches()
        except TypeError, AttributeError:
            pass
