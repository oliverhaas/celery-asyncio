import asyncio
import socket
import sys
import threading
from contextlib import contextmanager
from unittest.mock import MagicMock, Mock, patch

import pytest
from asgiref.sync import sync_to_async

from celery import Celery, signals
from celery.app.trace import trace_task_ret
from celery.concurrency.aio import TaskPool
from celery.exceptions import ImproperlyConfigured
from celery.fixups.django import DjangoFixup, DjangoWorkerFixup, FixupWarning, fixup
from celery.local import Proxy
from celery.utils.threads import call_in_thread, run_coroutine
from tests.unit import conftest


class FixupCase:
    Fixup = None

    @contextmanager
    def fixup_context(self, app):
        with patch("celery.fixups.django.DjangoWorkerFixup.validate_models"):
            with patch("celery.fixups.django.symbol_by_name") as symbyname:
                with patch("celery.fixups.django.import_module") as impmod:
                    f = self.Fixup(app)
                    yield f, impmod, symbyname


class test_DjangoFixup(FixupCase):
    Fixup = DjangoFixup

    def test_setting_default_app(self):
        from celery import _state

        prev, _state.default_app = _state.default_app, None
        try:
            app = Mock(name="app")
            DjangoFixup(app)
            app.set_default.assert_called_with()
        finally:
            _state.default_app = prev

    @patch("celery.fixups.django.DjangoWorkerFixup")
    def test_worker_fixup_property(self, DjangoWorkerFixup):
        f = DjangoFixup(self.app)
        f._worker_fixup = None
        assert f.worker_fixup is DjangoWorkerFixup()
        assert f.worker_fixup is DjangoWorkerFixup()

    def test_on_import_modules(self):
        f = DjangoFixup(self.app)
        f.worker_fixup = Mock(name="worker_fixup")
        f.on_import_modules()
        f.worker_fixup.validate_models.assert_called_with()

    def test_autodiscover_tasks(self, patching):
        patching.modules("django.apps")
        from django.apps import apps

        f = DjangoFixup(self.app)
        configs = [Mock(name="c1"), Mock(name="c2")]
        apps.get_app_configs.return_value = configs
        assert f.autodiscover_tasks() == [c.name for c in configs]

    @pytest.mark.masked_modules("django")
    def test_fixup_no_django(self, patching, mask_modules):
        with patch("celery.fixups.django.DjangoFixup") as Fixup:
            patching.setenv("DJANGO_SETTINGS_MODULE", "")
            fixup(self.app)
            Fixup.assert_not_called()

            patching.setenv("DJANGO_SETTINGS_MODULE", "settings")
            with pytest.warns(FixupWarning):
                fixup(self.app)
            Fixup.assert_not_called()

    def test_fixup(self, patching):
        with patch("celery.fixups.django.DjangoFixup") as Fixup:
            patching.setenv("DJANGO_SETTINGS_MODULE", "")
            fixup(self.app)
            Fixup.assert_not_called()

            patching.setenv("DJANGO_SETTINGS_MODULE", "settings")
            with conftest.module_exists("django"):
                import django

                django.VERSION = (4, 1, 0)
                fixup(self.app)
                Fixup.assert_called()

                django.VERSION = (4, 0, 9)
                with pytest.raises(ImproperlyConfigured, match=r"Django 4\.1"):
                    fixup(self.app)

    def test_init(self):
        with self.fixup_context(self.app) as (f, importmod, sym):
            assert f

    @pytest.mark.patched_module(
        "django",
        "django.db",
        "django.db.transaction",
    )
    def test_install(self, patching, module):
        self.app.loader = Mock()
        self.cw = patching("os.getcwd")
        self.p = patching("sys.path")
        self.sigs = patching("celery.fixups.django.signals")
        with self.fixup_context(self.app) as (f, _, _):
            self.cw.return_value = "/opt/vandelay"
            f.install()
            self.sigs.worker_init.connect.assert_called_with(f.on_worker_init)
            assert self.app.loader.now == f.now

            # Specialized DjangoTask class is used
            assert self.app.task_cls == "celery.contrib.django.task:DjangoTask"
            from celery.contrib.django.task import DjangoTask

            assert issubclass(f.app.Task, DjangoTask)
            assert hasattr(f.app.Task, "delay_on_commit")
            assert hasattr(f.app.Task, "apply_async_on_commit")

            self.p.insert.assert_called_with(0, "/opt/vandelay")

    def test_install_custom_user_task(self, patching):
        patching("celery.fixups.django.signals")

        self.app.task_cls = "myapp.celery.tasks:Task"
        self.app._custom_task_cls_used = True

        with self.fixup_context(self.app) as (f, _, _):
            f.install()
            # Specialized DjangoTask class is NOT used,
            # The one from the user's class is
            assert self.app.task_cls == "myapp.celery.tasks:Task"

    def test_install_custom_user_task_as_class_attribute(self, patching):
        patching("celery.fixups.django.signals")

        from celery.app import Celery

        class MyCeleryApp(Celery):
            task_cls = "myapp.celery.tasks:Task"

        app = MyCeleryApp("mytestapp")

        with self.fixup_context(app) as (f, _, _):
            f.install()
            # Specialized DjangoTask class is NOT used,
            # The one from the user's class is
            assert app.task_cls == "myapp.celery.tasks:Task"

    @pytest.mark.patched_module("django", "django.db", "django.db.transaction")
    def test_install_on_a_celery_subclass_that_sets_no_task_class(self, patching, module):
        patching("celery.fixups.django.signals")

        from celery.app import Celery

        class MyCeleryApp(Celery):
            pass

        app = MyCeleryApp("mytestapp")

        with self.fixup_context(app) as (f, _, _):
            f.install()
            assert app.task_cls == "celery.contrib.django.task:DjangoTask"
            from celery.contrib.django.task import DjangoTask

            assert issubclass(app.Task, DjangoTask)

    def test_now(self):
        with self.fixup_context(self.app) as (f, _, _):
            assert f.now(utc=True)
            f._now.assert_not_called()
            assert f.now(utc=False)
            f._now.assert_called()

    def test_on_worker_init(self):
        with self.fixup_context(self.app) as (f, _, _), patch("celery.fixups.django.DjangoWorkerFixup") as DWF:
            f.on_worker_init()
            DWF.assert_called_with(f.app)
            DWF.return_value.install.assert_called_with()
            assert f._worker_fixup is DWF.return_value

    @pytest.fixture
    def two_fixups(self, monkeypatch):
        """Installed fixups of two apps in one process, with mocked worker fixups."""
        monkeypatch.setattr(sys, "path", sys.path[:])
        apps = Celery("first", set_as_current=False), Celery("second", set_as_current=False)
        with self.fixup_context(apps[0]) as (first, _, _):
            fixups = first, DjangoFixup(apps[1])
            for f in fixups:
                f.worker_fixup = Mock(name="worker_fixup")
                f.install()
        yield fixups
        for f in fixups:
            signals.import_modules.disconnect(f.on_import_modules, sender=f.app)
            signals.worker_init.disconnect(f.on_worker_init)

    def test_import_modules_reaches_only_the_fixup_of_the_sending_app(self, two_fixups):
        first, second = two_fixups

        signals.import_modules.send(sender=second.app)

        first.worker_fixup.validate_models.assert_not_called()
        second.worker_fixup.validate_models.assert_called_once_with()

    @pytest.mark.parametrize("proxied", [False, True])
    def test_worker_init_reaches_only_the_fixup_of_the_worker_app(self, two_fixups, proxied):
        first, second = two_fixups
        app = Proxy(lambda: second.app) if proxied else second.app

        signals.worker_init.send(sender=Mock(name="worker", app=app))

        first.worker_fixup.install.assert_not_called()
        second.worker_fixup.install.assert_called_once_with()


class test_DjangoWorkerFixup(FixupCase):
    Fixup = DjangoWorkerFixup

    def test_init(self):
        with self.fixup_context(self.app) as (f, importmod, sym):
            assert f

    def test_install(self):
        self.app.conf = {"CELERY_DB_REUSE_MAX": None}
        self.app.loader = Mock()
        with self.fixup_context(self.app) as (f, _, _), patch("celery.fixups.django.signals") as sigs:
            f.install()
            sigs.beat_embedded_init.connect.assert_called_with(
                f.close_database,
            )
            sigs.task_prerun.connect.assert_called_with(f.on_task_prerun)
            sigs.task_postrun.connect.assert_called_with(f.on_task_postrun)
            sigs.worker_process_init.connect.assert_not_called()

    def test_the_pool_starting_leaves_open_connections_alone(self):
        with self.fixup_context(self.app) as (f, _, _):
            left, right = socket.socketpair()
            with left, right:
                connection = MagicMock()
                connection.connection = left
                f._db.connections.all = Mock(return_value=[connection])
                f.install()

                signals.worker_process_init.send(sender=None)

                left.send(b"still open")
                assert right.recv(16) == b"still open"

    def test_on_task_prerun(self):
        task = Mock()
        with self.fixup_context(self.app) as (f, _, _):
            task.request.is_eager = False
            with patch.object(f, "close_database"):
                f.on_task_prerun(task)
                f.close_database.assert_called_with()

            task.request.is_eager = True
            with patch.object(f, "close_database"):
                f.on_task_prerun(task)
                f.close_database.assert_not_called()

    def test_on_task_postrun(self):
        task = Mock()
        with self.fixup_context(self.app) as (f, _, _):
            with patch.object(f, "close_cache"):
                task.request.is_eager = False
                with patch.object(f, "close_database"):
                    f.on_task_postrun(task)
                    f.close_database.assert_called()
                    f.close_cache.assert_called()

            # when a task is eager, don't close connections
            with patch.object(f, "close_cache"):
                task.request.is_eager = True
                with patch.object(f, "close_database"):
                    f.on_task_postrun(task)
                    f.close_database.assert_not_called()
                    f.close_cache.assert_not_called()

    def test_close_database(self):
        with self.fixup_context(self.app) as (f, _, _), patch.object(f, "_close_database") as _close:
            f.db_reuse_max = None
            f.close_database()
            _close.assert_called_with()
            _close.reset_mock()

            f.db_reuse_max = 2
            for _ in range(4):
                f.close_database()
            _close.assert_not_called()

            f.close_database()
            _close.assert_called_once_with()

            for _ in range(3):
                f.close_database()
            _close.assert_called_once_with()

            f.close_database()
            assert _close.call_count == 2

    def test_each_thread_counts_the_reuse_of_its_own_connection(self):
        with self.fixup_context(self.app) as (f, _, _), patch.object(f, "_close_database") as _close:
            f.db_reuse_max = 2

            def run_two_tasks():
                for _ in range(4):
                    f.close_database()

            for _ in range(3):
                thread = threading.Thread(target=run_two_tasks)
                thread.start()
                thread.join()

            _close.assert_not_called()

    def test__close_database(self):
        with self.fixup_context(self.app) as (f, _, _):
            conns = [Mock(), Mock(), Mock()]
            conns[1].close.side_effect = KeyError("already closed")
            f.DatabaseError = KeyError
            f.interface_errors = ()

            f._db.connections = Mock()  # ConnectionHandler
            f._db.connections.all.side_effect = lambda **kwargs: conns

            f._close_database()
            conns[0].close.assert_called_with()
            conns[1].close.assert_called_with()
            conns[2].close.assert_called_with()

            conns[1].close.side_effect = KeyError("omg")
            with pytest.raises(KeyError):
                f._close_database()

    def test_close_database_always_closes_connections(self):
        with self.fixup_context(self.app) as (f, _, _):
            conn = Mock()
            f._db.connections.all = Mock(return_value=[conn])
            f.close_database()
            conn.close.assert_called_once_with()
            # close_if_unusable_or_obsolete is not safe to call in all conditions, so avoid using
            # it to optimize connection handling.
            conn.close_if_unusable_or_obsolete.assert_not_called()

    def test_close_database_only_looks_at_connections_that_exist(self):
        # Without `initialized_only`, closing after a task that never touched
        # the database opens a connection just to close it (upstream cc3350ef9).
        with self.fixup_context(self.app) as (f, _, _):
            f._db.connections.all = Mock(return_value=[])
            f.close_database()
            f._db.connections.all.assert_called_once_with(initialized_only=True)

    def test_close_database_skips_wrappers_without_a_connection(self):
        with self.fixup_context(self.app) as (f, _, _):
            idle = Mock(connection=None)
            idle.close.side_effect = RuntimeError("SynchronousOnlyOperation")
            used = Mock()
            f._db.connections.all = Mock(return_value=[idle, used])
            f.close_database()
            idle.close.assert_not_called()
            used.close.assert_called_once_with()

    def test_close_database_leaves_the_pool_alone(self):
        # One process, one shared pool, and this runs on every task prerun and
        # postrun. Closing the pool here would leave pooling doing nothing.
        # Upstream closes it under prefork only (upstream a4f9beb41).
        with self.fixup_context(self.app) as (f, _, _):
            conn = Mock()
            conn.alias = "default"
            f._db.connections.all = Mock(return_value=[conn])
            f._settings.DATABASES = {"default": {"OPTIONS": {"pool": True}}}
            f.close_database()
            conn.close.assert_called_once_with()
            conn.close_pool.assert_not_called()

    def test_close_cache_raises_error(self):
        with self.fixup_context(self.app) as (f, _, _):
            f._cache.close_caches.side_effect = AttributeError
            f.close_cache()

    def test_close_cache(self):
        with self.fixup_context(self.app) as (f, _, _):
            f.close_cache()
            f._cache.close_caches.assert_called_with()

    @pytest.mark.patched_module(
        "django",
        "django.db",
        "django.core",
        "django.core.cache",
        "django.core.checks",
        "django.conf",
        "django.db.utils",
    )
    def test_validate_models(self, patching, module):
        f = self.Fixup(self.app)
        f.django_setup = Mock(name="django.setup")
        from django.core.checks import run_checks

        f.validate_models()
        f.django_setup.assert_called_with()
        run_checks.assert_called_with()

        # test --skip-checks flag
        f.django_setup.reset_mock()
        run_checks.reset_mock()

        patching.setenv("CELERY_SKIP_CHECKS", "true")
        f.validate_models()
        f.django_setup.assert_called_with()
        run_checks.assert_not_called()

    def test_django_setup(self, patching):
        patching("celery.fixups.django.symbol_by_name")
        patching("celery.fixups.django.import_module")
        (django,) = patching.modules("django")
        f = self.Fixup(self.app)
        f.django_setup()
        django.setup.assert_called_with()


class ThreadConnections:
    def __init__(self):
        self.local = threading.local()
        self.open = []

    def query(self):
        if not hasattr(self.local, "connection"):
            self.local.connection = connection = Mock(name="connection")
            connection.close.side_effect = lambda: self.open.remove(connection)
            self.open.append(connection)
        return threading.current_thread()

    def all(self, initialized_only=False):
        return [self.local.connection] if hasattr(self.local, "connection") else []


class test_DjangoWorkerFixup_async_tasks(FixupCase):
    Fixup = DjangoWorkerFixup

    @pytest.fixture
    def db(self):
        return ThreadConnections()

    @pytest.fixture
    def worker_fixup(self, db):
        with self.fixup_context(self.app) as (f, _, _):
            f._db.connections = db
            yield f

    def test_no_async_task_of_the_worker_gets_the_connection_of_another(self, worker_fixup, db):
        opened, finished = [], threading.Event()

        @self.app.task(name="fixups.query", shared=False)
        async def query():
            await sync_to_async(db.query)()
            opened.append(db.open[:])
            if len(opened) == 2:
                finished.set()

        worker_fixup.install()
        pool = TaskPool(app=self.app, loop_concurrency=1)
        pool.start()
        try:
            for task_id in ("1", "2"):
                request = {"id": task_id, "task": query.name, "hostname": "testhost", "delivery_info": {}}
                pool.apply_async(trace_task_ret, args=(query.name, task_id, request, ((), {}, {}), None, None))
            assert finished.wait(10)
        finally:
            pool.stop()

        (first,), (second,) = opened
        assert first is not second
        first.close.assert_called_once_with()

    async def test_an_errback_of_an_async_task_leaves_no_connection_open(self, worker_fixup, db):
        query = Mock(side_effect=db.query)

        await asyncio.create_task(worker_fixup.run_async_task(call_in_thread, query))

        query.assert_called_once_with()
        assert db.open == []

    @pytest.mark.parametrize("in_a_loop", [False, True])
    def test_an_async_function_that_sync_code_runs_leaves_no_connection_open(self, worker_fixup, db, in_a_loop):
        self.app._async_task_wrapper = worker_fixup.run_async_task

        async def caller():
            return run_coroutine(sync_to_async(db.query)(), self.app)

        thread = asyncio.run(caller()) if in_a_loop else run_coroutine(sync_to_async(db.query)(), self.app)

        assert isinstance(thread, threading.Thread)
        assert db.open == []

    async def test_two_tasks_use_the_database_at_once(self, worker_fixup, db):
        both = threading.Barrier(2, timeout=10)
        threads = []

        def query():
            both.wait()
            threads.append(db.query())

        await asyncio.gather(*(worker_fixup.run_async_task(sync_to_async(query)) for _ in range(2)))

        assert threads[0] is not threads[1]
        assert db.open == []

    @pytest.mark.parametrize("cancel_the_wait", [False, True])
    async def test_a_query_that_outlives_its_cancelled_task_gets_its_connection_closed(
        self,
        worker_fixup,
        db,
        cancel_the_wait,
    ):
        started, release, threads = threading.Event(), threading.Event(), []
        reported = asyncio.Event()

        def slow_query():
            threads.append(db.query())
            started.set()
            assert release.wait(10)

        async def run():
            try:
                await sync_to_async(slow_query)()
            finally:
                reported.set()

        task = asyncio.create_task(worker_fixup.run_async_task(run))
        try:
            assert await asyncio.to_thread(started.wait, 10)
            task.cancel()
            await asyncio.wait_for(reported.wait(), 10)
            assert not task.done()
            assert len(db.open) == 1
            if cancel_the_wait:
                task.cancel()
                await asyncio.wait([task], timeout=10)
                assert task.cancelled()
        finally:
            release.set()

        await asyncio.wait([task], timeout=10)
        await asyncio.to_thread(threads[0].join, 10)
        assert task.cancelled()
        assert db.open == []

    async def test_an_asyncio_task_that_outlives_its_task_uses_the_shared_thread(self, worker_fixup):
        finished, leftovers = asyncio.Event(), []

        async def left_behind():
            await finished.wait()
            return await sync_to_async(threading.current_thread)()

        async def run():
            leftovers.append(asyncio.create_task(left_behind()))

        await asyncio.create_task(worker_fixup.run_async_task(run))
        finished.set()

        assert await leftovers[0] is await sync_to_async(threading.current_thread)()

    async def test_asyncio_run_in_the_thread_of_a_task_raises_instead_of_hanging(self, worker_fixup):
        def nested():
            asyncio.run(asyncio.wait_for(sync_to_async(threading.current_thread)(), 5))

        with pytest.raises(RuntimeError, match="would deadlock"):
            await asyncio.create_task(worker_fixup.run_async_task(sync_to_async(nested)))
