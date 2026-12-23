import importlib.util
import os
import pickle
import sys
import zlib
from time import monotonic, time
from unittest.mock import Mock, patch

import pytest

from celery import uuid
from celery.exceptions import ImproperlyConfigured, WorkerShutdown, WorkerTerminate
from celery.platforms import EX_OK
from celery.utils.collections import LimitedSet
from celery.worker import state


@pytest.fixture
def reset_state():
    yield
    state.active_requests.clear()
    state.revoked.clear()
    state.revoked_stamps.clear()
    state.total_count.clear()


class MockShelve(dict):
    filename = None
    in_sync = False
    closed = False

    def open(self, filename, **kwargs):
        self.filename = filename
        return self

    def sync(self):
        self.in_sync = True

    def close(self):
        self.closed = True


class MyPersistent(state.Persistent):
    storage = MockShelve()


class test_maybe_shutdown:
    def teardown_method(self):
        state.should_stop = None
        state.should_terminate = None

    def test_should_stop(self):
        state.should_stop = True
        with pytest.raises(WorkerShutdown):
            state.maybe_shutdown()
        state.should_stop = 0
        with pytest.raises(WorkerShutdown):
            state.maybe_shutdown()
        state.should_stop = False
        try:
            state.maybe_shutdown()
        except SystemExit:
            raise RuntimeError("should not have exited")
        state.should_stop = None
        try:
            state.maybe_shutdown()
        except SystemExit:
            raise RuntimeError("should not have exited")

        state.should_stop = 0
        try:
            state.maybe_shutdown()
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise RuntimeError("should have exited")

        state.should_stop = 303
        try:
            state.maybe_shutdown()
        except SystemExit as exc:
            assert exc.code == 303
        else:
            raise RuntimeError("should have exited")

    @pytest.mark.parametrize("should_stop", [None, False, True, EX_OK])
    def test_should_terminate(self, should_stop):
        state.should_stop = should_stop
        state.should_terminate = True
        with pytest.raises(WorkerTerminate):
            state.maybe_shutdown()


@pytest.mark.usefixtures("reset_state")
class test_Persistent:
    @pytest.fixture
    def p(self, monkeypatch):
        monkeypatch.setattr(MyPersistent, "storage", MockShelve())
        return MyPersistent(state, filename="celery-state")

    def test_close_twice(self, p):
        p._is_open = False
        p.close()

    def test_constructor(self, p):
        assert p.db == {}
        assert p.db.filename == p.filename

    def test_save(self, p):
        p.db["foo"] = "bar"
        p.save()
        assert p.db.in_sync
        assert p.db.closed

    def add_revoked(self, p, *ids):
        for id in ids:
            p.db.setdefault("revoked", LimitedSet()).add(id)

    def test_merge(self, p, data=None):
        if data is None:
            data = ["foo", "bar", "baz"]
        state.revoked.update(data)
        p.merge()
        for item in data:
            assert item in state.revoked

    def test_merge_dict(self, p):
        p.clock = Mock()
        p.clock.adjust.return_value = 626
        d = {"revoked": {"abc": time()}, "clock": 313}
        p._merge_with(d)
        p.clock.adjust.assert_called_with(313)
        assert d["clock"] == 626
        assert "abc" in state.revoked

    def test_sync_clock_and_purge(self, p):
        passthrough = Mock()
        passthrough.side_effect = lambda x: x
        with patch("celery.worker.state.revoked") as revoked:
            d = {"clock": 0}
            p.clock = Mock()
            p.clock.forward.return_value = 627
            p._dumps = passthrough
            p.compress = passthrough
            p._sync_with(d)
            revoked.purge.assert_called_with()
            assert d["clock"] == 627
            assert "revoked" not in d
            assert d["zrevoked"] is revoked

    def test_merge_of_ids_saved_before_a_reboot_keeps_local_revokes(self):
        ahead = monotonic() + 10**6
        saved = LimitedSet()
        saved.add("saved-1", now=ahead)
        saved.add("saved-2", now=ahead + 1)
        db = MockShelve(zrevoked=zlib.compress(pickle.dumps(saved)))
        ours = LimitedSet(maxlen=2, expires=state.REVOKE_EXPIRES)
        with patch.object(MyPersistent, "storage", db), patch.object(state, "revoked", ours):
            MyPersistent(state, filename="celery-state")
            ours.add("ours")
            assert "ours" in ours
            ours.purge(now=monotonic() + state.REVOKE_EXPIRES + 1)
            assert not ours

    def test_sync(self, p, data1=None, data2=None):
        if data2 is None:
            data2 = ["baz", "ini", "koz"]
        if data1 is None:
            data1 = ["foo", "bar", "baz"]
        self.add_revoked(p, *data1)
        for item in data2:
            state.revoked.add(item)
        p.sync()

        assert p.db["zrevoked"]
        pickled = p.decompress(p.db["zrevoked"])
        assert pickled
        saved = pickle.loads(pickled)
        for item in data2:
            assert item in saved


class SimpleReq:
    def __init__(self, name):
        self.id = uuid()
        self.name = name


@pytest.mark.usefixtures("reset_state")
class test_state:
    def test_accepted(self, requests=None):
        if requests is None:
            requests = [SimpleReq("foo"), SimpleReq("bar"), SimpleReq("baz"), SimpleReq("baz")]
        for request in requests:
            state.task_accepted(request)
        for req in requests:
            assert req in state.active_requests
        assert state.total_count["foo"] == 1
        assert state.total_count["bar"] == 1
        assert state.total_count["baz"] == 2

    def test_ready(self, requests=None):
        if requests is None:
            requests = [SimpleReq("foo"), SimpleReq("bar")]
        for request in requests:
            state.task_accepted(request)
        assert len(state.active_requests) == 2
        for request in requests:
            state.task_ready(request)
        assert len(state.active_requests) == 0

    def test_a_finished_request_leaves_the_entry_of_its_own_retry(self):
        request, retry = Mock(id="same-id"), Mock(id="same-id")
        state.task_reserved(request)
        state.task_reserved(retry)

        state.task_ready(request)
        assert state.requests["same-id"] is retry

        state.task_ready(retry)
        assert "same-id" not in state.requests


class test_state_configuration:
    @staticmethod
    def import_state():
        """Execute celery/worker/state.py into a throwaway module object.

        Re-importing it under its own name rebinds the ``state`` attribute of
        the ``celery.worker`` package, and every later ``from celery.worker
        import state`` then resolves to the replacement while the modules that
        imported it at startup keep the original. Loading it off to the side
        reads the environment afresh without touching either.
        """
        spec = importlib.util.find_spec("celery.worker.state")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @patch.dict(
        os.environ,
        {
            "CELERY_WORKER_REVOKES_MAX": "50001",
            "CELERY_WORKER_SUCCESSFUL_MAX": "1001",
            "CELERY_WORKER_REVOKE_EXPIRES": "10801",
            "CELERY_WORKER_SUCCESSFUL_EXPIRES": "10801",
        },
    )
    def test_custom_configuration(self):
        state = self.import_state()
        assert state.REVOKES_MAX == 50001
        assert state.SUCCESSFUL_MAX == 1001
        assert state.REVOKE_EXPIRES == 10801
        assert state.SUCCESSFUL_EXPIRES == 10801

    def test_default_configuration(self):
        state = self.import_state()
        assert state.REVOKES_MAX == 50000
        assert state.SUCCESSFUL_MAX == 1000
        assert state.REVOKE_EXPIRES == 10800
        assert state.SUCCESSFUL_EXPIRES == 10800

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("CELERY_WORKER_REVOKES_MAX", "int"),
            ("CELERY_WORKER_SUCCESSFUL_MAX", "int"),
            ("CELERY_WORKER_REVOKE_EXPIRES", "float"),
            ("CELERY_WORKER_SUCCESSFUL_EXPIRES", "float"),
        ],
    )
    def test_a_value_that_is_not_a_number_names_its_variable(self, name, expected):
        with patch.dict(os.environ, {name: "abc"}):
            with pytest.raises(ImproperlyConfigured) as exc_info:
                self.import_state()

        assert name in str(exc_info.value)
        assert f"expected {expected}" in str(exc_info.value)

    def test_import_state_leaves_the_package_attribute_alone(self):
        import celery.worker

        loaded = self.import_state()

        assert loaded is not state
        assert celery.worker.state is state
        assert sys.modules["celery.worker.state"] is state
