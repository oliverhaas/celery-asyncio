import asyncio
import copy
from datetime import UTC, datetime
import time
import traceback
from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from celery import _state, states, uuid
from celery.app.task import Context
from celery.backends.asynchronous import AsyncBackendMixin
from celery.backends.base import Backend, BaseKeyValueStoreBackend, SyncBackendMixin
from celery.exceptions import ChordError, Ignore, ImproperlyConfigured, IncompleteStream, TaskRevokedError, TimeoutError
from celery.result import (
    AsyncResult,
    EagerResult,
    GroupResult,
    ResultSet,
    allow_join_result,
    assert_will_not_block,
    denied_join_result,
    result_from_tuple,
)
from celery.utils.serialization import pickle

PYTRACEBACK = """\
Traceback (most recent call last):
  File "foo.py", line 2, in foofunc
    don't matter
  File "bar.py", line 3, in barfunc
    don't matter
Doesn't matter: really!\
"""


def mock_task(name, state, result, traceback=None):
    return {
        "id": uuid(),
        "name": name,
        "state": state,
        "result": result,
        "traceback": traceback,
    }


def save_result(app, task):
    traceback = task.get("traceback") or "Some traceback"
    if task["state"] == states.SUCCESS:
        app.backend.mark_as_done(task["id"], task["result"])
    elif task["state"] == states.RETRY:
        app.backend.mark_as_retry(
            task["id"],
            task["result"],
            traceback=traceback,
        )
    else:
        app.backend.mark_as_failure(
            task["id"],
            task["result"],
            traceback=traceback,
        )


def make_mock_group(app, size=10):
    tasks = [mock_task("ts%d" % i, states.SUCCESS, i) for i in range(size)]
    [save_result(app, task) for task in tasks]
    return [app.AsyncResult(task["id"]) for task in tasks]


class _MockBackend:
    def add_pending_result(self, *args, **kwargs):
        return True

    def wait_for_pending(self, *args, **kwargs):
        return True

    def remove_pending_result(self, *args, **kwargs):
        return True


class PolledBackend(BaseKeyValueStoreBackend, AsyncBackendMixin):
    """A backend that shows the next of the given states on each poll of a task, and then the last one again."""

    supports_native_join = True

    def __init__(self, app, **polls):
        super().__init__(app=app)
        self.polls = {
            self.get_key_for_task(task_id): [
                self.encode({"task_id": task_id, "status": state, "result": self.encode_result(result, state)})
                for state, result in task_states
            ]
            for task_id, task_states in polls.items()
        }

    def get(self, key):
        task_states = self.polls[key]
        return task_states.pop(0) if len(task_states) > 1 else task_states[0]

    def mget(self, keys):
        return [self.get(key) for key in keys]


async def wait_for(result, method, **options):
    value = getattr(result, method)(**options)
    return await value if method == "aget" else value


@pytest.mark.parametrize("method", ["get", "aget"])
class test_waits:
    async def test_on_message_gets_every_new_state_once(self, method):
        backend = PolledBackend(
            self.app,
            t=[
                (states.PENDING, None),
                (states.STARTED, {"pid": 1}),
                (states.STARTED, {"pid": 1}),
                (states.RETRY, KeyError("again")),
                (states.RETRY, KeyError("again")),
                (states.SUCCESS, 42),
            ],
        )
        seen = []

        value = await wait_for(
            self.app.AsyncResult("t", backend=backend),
            method,
            interval=0.001,
            on_message=lambda meta: seen.append((meta["task_id"], meta["status"])),
        )

        assert value == 42
        assert seen == [("t", states.STARTED), ("t", states.RETRY), ("t", states.SUCCESS)]

    async def test_on_interval_is_called_without_arguments(self, method):
        backend = PolledBackend(self.app, t=[(states.PENDING, None), (states.SUCCESS, 42)])
        on_interval = Mock()

        await wait_for(self.app.AsyncResult("t", backend=backend), method, on_interval=on_interval)

        assert on_interval.call_args_list == [call()]

    async def test_the_error_of_a_parent_comes_before_the_one_it_causes(self, method):
        backend = PolledBackend(
            self.app,
            header=[(states.PENDING, None), (states.FAILURE, ValueError("boom"))],
            body=[(states.FAILURE, ChordError("Dependency header raised"))],
        )
        header = self.app.GroupResult("group", [self.app.AsyncResult("header", backend=backend)])

        with pytest.raises(ValueError, match="boom"):
            await wait_for(self.app.AsyncResult("body", backend=backend, parent=header), method)

    async def test_a_group_raises_its_first_failure_at_once(self, method, monkeypatch):
        backend = PolledBackend(self.app, slow=[(states.PENDING, None)], failed=[(states.FAILURE, KeyError("why"))])
        monkeypatch.setattr("celery.Celery.backend", backend)
        group = self.app.GroupResult("group", [self.app.AsyncResult("slow"), self.app.AsyncResult("failed")])

        for _ in range(2):
            with pytest.raises(KeyError, match="why"):
                await wait_for(group, method, timeout=1)

    async def test_a_set_can_hold_a_result_twice(self, method, monkeypatch):
        backend = PolledBackend(self.app, a=[(states.SUCCESS, 1)], b=[(states.SUCCESS, 2)])
        monkeypatch.setattr("celery.Celery.backend", backend)
        results = self.app.ResultSet([self.app.AsyncResult(task_id) for task_id in "aba"])

        assert await wait_for(results, method, timeout=1) == [1, 2, 1]

    async def test_an_interval_of_none_means_the_default(self, method):
        self.app.conf.result_backend = "cache+memory://"
        result = self.app.AsyncResult(uuid())

        with pytest.raises(TimeoutError):
            await wait_for(result, method, timeout=0.01, interval=None)

    @pytest.mark.parametrize("propagate", [False, True])
    @pytest.mark.parametrize("state", [states.SUCCESS, states.FAILURE])
    async def test_an_eager_result_calls_the_callback_as_a_stored_one_does(self, method, state, propagate):
        callback = Mock()
        value = KeyError("why") if state == states.FAILURE else 42

        try:
            await wait_for(EagerResult("t", value, state), method, callback=callback, propagate=propagate)
        except KeyError:
            assert propagate
            callback.assert_not_called()
        else:
            callback.assert_called_once_with("t", value)


class test_AsyncResult:
    def setup_method(self):
        self.app.conf.result_cache_max = 100
        self.app.conf.result_serializer = "pickle"
        self.app.conf.result_extended = True
        self.task1 = mock_task("task1", states.SUCCESS, "the")
        self.task2 = mock_task("task2", states.SUCCESS, "quick")
        self.task3 = mock_task("task3", states.FAILURE, KeyError("brown"))
        self.task4 = mock_task("task3", states.RETRY, KeyError("red"))
        self.task5 = mock_task(
            "task3",
            states.FAILURE,
            KeyError("blue"),
            PYTRACEBACK,
        )
        self.task6 = mock_task("task6", states.SUCCESS, None)
        for task in (self.task1, self.task2, self.task3, self.task4, self.task5, self.task6):
            save_result(self.app, task)

        @self.app.task(shared=False)
        def mytask():
            pass

        self.mytask = mytask

    def test_forget(self):
        first = Mock()
        second = self.app.AsyncResult(self.task1["id"], parent=first)
        third = self.app.AsyncResult(self.task2["id"], parent=second)
        last = self.app.AsyncResult(self.task3["id"], parent=third)
        last.forget()
        first.forget.assert_called_once()
        assert last.result is None
        assert second.result is None

    def test_ignored_getter(self):
        result = self.app.AsyncResult(uuid())
        assert result.ignored is False
        result.__delattr__("_ignored")
        assert result.ignored is False

    @patch("celery.result.task_join_will_block")
    def test_assert_will_not_block(self, task_join_will_block):
        task_join_will_block.return_value = True
        with pytest.raises(RuntimeError):
            assert_will_not_block()
        task_join_will_block.return_value = False
        assert_will_not_block()

    @patch("celery.result.task_join_will_block")
    def test_get_sync_subtask_option(self, task_join_will_block):
        task_join_will_block.return_value = True
        tid = uuid()
        backend = _MockBackend()
        res_subtask_async = AsyncResult(tid, backend=backend)
        with pytest.raises(RuntimeError):
            res_subtask_async.get()
        res_subtask_async.get(disable_sync_subtasks=False)

    def test_without_id(self):
        with pytest.raises(ValueError):
            AsyncResult(None, app=self.app)

    def test_compat_properties(self):
        x = self.app.AsyncResult("1")
        assert x.task_id == x.id
        x.task_id = "2"
        assert x.id == "2"

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_reduce_direct(self):
        x = AsyncResult("1", app=self.app)
        fun, args = x.__reduce__()
        assert fun(*args) == x

    def test_children(self):
        x = self.app.AsyncResult("1")
        children = [EagerResult(str(i), i, states.SUCCESS) for i in range(3)]
        x._cache = {"children": children, "status": states.SUCCESS}
        x.backend = Mock()
        assert x.children
        assert len(x.children) == 3

    def test_propagates_for_parent(self):
        x = self.app.AsyncResult(uuid())
        x.backend = Mock(name="backend")
        x.backend.get_task_meta.return_value = {}
        x.backend.wait_for_pending.return_value = 84
        x.parent = EagerResult(uuid(), KeyError("foo"), states.FAILURE)
        with pytest.raises(KeyError):
            x.get(propagate=True)
        x.backend.wait_for_pending.assert_not_called()

        x.parent = EagerResult(uuid(), 42, states.SUCCESS)
        assert x.get(propagate=True) == 84
        x.backend.wait_for_pending.assert_called()

    def test_get_children(self):
        tid = uuid()
        x = self.app.AsyncResult(tid)
        child = [self.app.AsyncResult(uuid()).as_tuple() for i in range(10)]
        x._cache = {"children": child}
        assert x.children
        assert len(x.children) == 10

        x._cache = {"status": states.SUCCESS}
        x.backend._cache[tid] = {"result": None}
        assert x.children is None

    def test_build_graph_get_leaf_collect(self):
        x = self.app.AsyncResult("1")
        x.backend._cache["1"] = {"status": states.SUCCESS, "result": None}
        c = [EagerResult(str(i), i, states.SUCCESS) for i in range(3)]
        x.iterdeps = Mock()
        x.iterdeps.return_value = ((None, x), (x, c[0]), (c[0], c[1]), (c[1], c[2]))
        x.backend.READY_STATES = states.READY_STATES
        assert x.graph
        assert x.get_leaf() == 2

        it = x.collect()
        assert list(it) == [
            (x, None),
            (c[0], 0),
            (c[1], 1),
            (c[2], 2),
        ]

    def test_iterdeps(self):
        x = self.app.AsyncResult("1")
        c = [EagerResult(str(i), i, states.SUCCESS) for i in range(3)]
        x._cache = {"status": states.SUCCESS, "result": None, "children": c}
        for child in c:
            child.backend = Mock()
            child.backend.get_children.return_value = []
        it = x.iterdeps()
        assert list(it) == [
            (None, x),
            (x, c[0]),
            (x, c[1]),
            (x, c[2]),
        ]
        x._cache = None
        x.ready = Mock()
        x.ready.return_value = False
        with pytest.raises(IncompleteStream):
            list(x.iterdeps())
        list(x.iterdeps(intermediate=True))

    def test_eq_not_implemented(self):
        assert self.app.AsyncResult("1") != object()

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_reduce(self):
        a1 = self.app.AsyncResult("uuid")
        restored = pickle.loads(pickle.dumps(a1))
        assert restored.id == "uuid"

        a2 = self.app.AsyncResult("uuid")
        assert pickle.loads(pickle.dumps(a2)).id == "uuid"

    def test_maybe_set_cache_empty(self):
        self.app.AsyncResult("uuid")._maybe_set_cache(None)

    def test_set_cache__children(self):
        r1 = self.app.AsyncResult("id1")
        r2 = self.app.AsyncResult("id2")
        r1._set_cache({"children": [r2.as_tuple()]})
        assert r2 in r1.children

    def test_successful(self):
        ok_res = self.app.AsyncResult(self.task1["id"])
        nok_res = self.app.AsyncResult(self.task3["id"])
        nok_res2 = self.app.AsyncResult(self.task4["id"])

        assert ok_res.successful()
        assert not nok_res.successful()
        assert not nok_res2.successful()

        pending_res = self.app.AsyncResult(uuid())
        assert not pending_res.successful()

    def test_raising(self):
        notb = self.app.AsyncResult(self.task3["id"])
        withtb = self.app.AsyncResult(self.task5["id"])

        with pytest.raises(KeyError):
            notb.get()
        with pytest.raises(KeyError) as excinfo:
            withtb.get()

        tb = [t.strip() for t in traceback.format_tb(excinfo.tb)]
        assert 'File "foo.py", line 2, in foofunc' not in tb
        assert 'File "bar.py", line 3, in barfunc' not in tb
        assert excinfo.value.args[0] == "blue"
        assert excinfo.typename == "KeyError"

    def test_raising_remote_tracebacks(self):
        pytest.importorskip("tblib")

        withtb = self.app.AsyncResult(self.task5["id"])
        self.app.conf.task_remote_tracebacks = True
        with pytest.raises(KeyError) as excinfo:
            withtb.get()
        tb = [t.strip() for t in traceback.format_tb(excinfo.tb)]
        assert 'File "foo.py", line 2, in foofunc' in tb
        assert 'File "bar.py", line 3, in barfunc' in tb
        assert excinfo.value.args[0] == "blue"
        assert excinfo.typename == "KeyError"

    def test_str(self):
        ok_res = self.app.AsyncResult(self.task1["id"])
        ok2_res = self.app.AsyncResult(self.task2["id"])
        nok_res = self.app.AsyncResult(self.task3["id"])
        assert str(ok_res) == self.task1["id"]
        assert str(ok2_res) == self.task2["id"]
        assert str(nok_res) == self.task3["id"]

        pending_id = uuid()
        pending_res = self.app.AsyncResult(pending_id)
        assert str(pending_res) == pending_id

    def test_repr(self):
        ok_res = self.app.AsyncResult(self.task1["id"])
        ok2_res = self.app.AsyncResult(self.task2["id"])
        nok_res = self.app.AsyncResult(self.task3["id"])
        assert repr(ok_res) == f"<AsyncResult: {self.task1['id']}>"
        assert repr(ok2_res) == f"<AsyncResult: {self.task2['id']}>"
        assert repr(nok_res) == f"<AsyncResult: {self.task3['id']}>"

        pending_id = uuid()
        pending_res = self.app.AsyncResult(pending_id)
        assert repr(pending_res) == f"<AsyncResult: {pending_id}>"

    def test_hash(self):
        assert hash(self.app.AsyncResult("x0w991")) == hash(self.app.AsyncResult("x0w991"))
        assert hash(self.app.AsyncResult("x0w991")) != hash(self.app.AsyncResult("x1w991"))

    def test_get_traceback(self):
        ok_res = self.app.AsyncResult(self.task1["id"])
        nok_res = self.app.AsyncResult(self.task3["id"])
        nok_res2 = self.app.AsyncResult(self.task4["id"])
        assert not ok_res.traceback
        assert nok_res.traceback
        assert nok_res2.traceback

        pending_res = self.app.AsyncResult(uuid())
        assert not pending_res.traceback

    def test_get__backend_gives_None(self):
        res = self.app.AsyncResult(self.task1["id"])
        res.backend.wait_for = Mock(name="wait_for")
        res.backend.wait_for.return_value = None
        assert res.get() is None

    def test_get(self):
        ok_res = self.app.AsyncResult(self.task1["id"])
        ok2_res = self.app.AsyncResult(self.task2["id"])
        nok_res = self.app.AsyncResult(self.task3["id"])
        nok2_res = self.app.AsyncResult(self.task4["id"])
        none_res = self.app.AsyncResult(self.task6["id"])

        callback = Mock(name="callback")

        assert ok_res.get(callback=callback) == "the"
        callback.assert_called_with(ok_res.id, "the")
        assert ok2_res.get() == "quick"
        with pytest.raises(KeyError):
            nok_res.get()
        assert nok_res.get(propagate=False)
        assert isinstance(nok2_res.result, KeyError)
        assert ok_res.info == "the"
        assert none_res.get() is None
        assert none_res.state == states.SUCCESS

    @pytest.mark.parametrize("propagate", [False, True])
    @pytest.mark.parametrize("task", ["task1", "task3"], ids=["success", "failure"])
    @pytest.mark.parametrize("method", ["get", "aget"])
    async def test_a_cached_result_calls_the_callback_as_a_fetched_one_does(self, method, task, propagate):
        async def values_given_to_the_callback(result):
            callback = Mock()
            try:
                value = getattr(result, method)(callback=callback, propagate=propagate)
                if method == "aget":
                    await value
            except KeyError:
                pass
            return callback.call_args_list

        cached = self.app.AsyncResult(getattr(self, task)["id"])
        assert cached.ready()

        fetched = await values_given_to_the_callback(self.app.AsyncResult(cached.id))
        assert len(fetched) == (task == "task1" or not propagate)
        assert repr(await values_given_to_the_callback(cached)) == repr(fetched)

    def test_get_when_ignored(self):
        result = self.app.AsyncResult(uuid())
        result.ignored = True
        # Does not block
        assert result.get() is None

    def test_eq_ne(self):
        r1 = self.app.AsyncResult(self.task1["id"])
        r2 = self.app.AsyncResult(self.task1["id"])
        r3 = self.app.AsyncResult(self.task2["id"])
        assert r1 == r2
        assert r1 != r3
        assert r1 == r2.id
        assert r1 != r3.id

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_reduce_restore(self):
        r1 = self.app.AsyncResult(self.task1["id"])
        fun, args = r1.__reduce__()
        assert fun(*args) == r1

    def test_get_timeout(self):
        res = self.app.AsyncResult(self.task4["id"])  # has RETRY state
        with pytest.raises(TimeoutError):
            res.get(timeout=0.001)

        pending_res = self.app.AsyncResult(uuid())
        with patch("celery.backends.base.time", wraps=time) as _time, pytest.raises(TimeoutError):
            pending_res.get(timeout=0.01, interval=60)
        assert 0 < _time.sleep.call_args.args[0] <= 0.01

    def test_get_timeout_longer(self):
        res = self.app.AsyncResult(self.task4["id"])  # has RETRY state
        with patch("celery.backends.base.time.sleep") as sleep, pytest.raises(TimeoutError):
            res.get(timeout=1, interval=0.4)
        assert [round(slept.args[0], 1) for slept in sleep.call_args_list] == [0.4, 0.4, 0.2]

    def test_ready(self):
        oks = (
            self.app.AsyncResult(self.task1["id"]),
            self.app.AsyncResult(self.task2["id"]),
            self.app.AsyncResult(self.task3["id"]),
        )
        assert all(result.ready() for result in oks)
        assert not self.app.AsyncResult(self.task4["id"]).ready()

        assert not self.app.AsyncResult(uuid()).ready()

    def test_exists(self):
        # PENDING is reported both for a task that is genuinely waiting and for
        # an id the backend has never heard of, so ready()/state cannot tell
        # the two apart -- exists() can.
        for task in (self.task1, self.task2, self.task3, self.task4):
            assert self.app.AsyncResult(task["id"]).exists() is True

        assert self.app.AsyncResult(uuid()).exists() is False
        assert self.app.AsyncResult("totally-fake-id").exists() is False

    async def test_aexists(self):
        assert await self.app.AsyncResult(self.task1["id"]).aexists() is True
        assert await self.app.AsyncResult(uuid()).aexists() is False

    def test_del(self):
        backend = Mock(name="backend")
        result = self.app.AsyncResult(self.task1["id"], backend=backend)
        result_clone = copy.copy(result)
        del result
        backend.remove_pending_result.assert_called_once_with(result_clone)

        result = self.app.AsyncResult(self.task1["id"])
        result.backend = None
        del result

    def test_then_callback_runs_and_the_result_stops_being_pending(self):
        backend = Mock(name="backend")
        backend.meta_from_decoded.side_effect = lambda meta: meta
        result = self.app.AsyncResult(uuid(), backend=backend)
        seen = []
        result.then(seen.append)

        result._maybe_set_cache({"status": states.SUCCESS, "result": 42, "task_id": result.id})

        assert seen == [result]
        backend.remove_pending_result.assert_called_once_with(result)

    def test_get_request_meta(self):

        x = self.app.AsyncResult("1")
        request = Context(
            task="foo",
            children=None,
            args=["one", "two"],
            kwargs={"kwarg1": "three"},
            hostname="foo",
            retries=1,
            delivery_info={"routing_key": "celery"},
        )
        x.backend.store_result(task_id="1", result="foo", state=states.SUCCESS, traceback=None, request=request)
        assert x.name == "foo"
        assert x.args == ["one", "two"]
        assert x.kwargs == {"kwarg1": "three"}
        assert x.worker == "foo"
        assert x.retries == 1
        assert x.queue == "celery"
        assert isinstance(x.date_done, datetime)
        assert x.task_id == "1"
        assert x.state == "SUCCESS"
        result = self.app.AsyncResult(self.task4["id"])
        assert result.date_done is None

    @patch("celery.app.base.to_utc")
    @pytest.mark.parametrize(
        "timezone, date",
        [
            ("UTC", "2024-08-24T00:00:00+00:00"),
            ("America/Los_Angeles", "2024-08-23T17:00:00-07:00"),
            ("Pacific/Kwajalein", "2024-08-24T12:00:00+12:00"),
            ("Europe/Berlin", "2024-08-24T02:00:00+02:00"),
        ],
    )
    def test_date_done(self, utc_datetime_mock, timezone, date):
        utc_datetime_mock.return_value = datetime(2024, 8, 24, 0, 0, 0, 0, UTC)
        self.app.conf.timezone = timezone
        del self.app.timezone  # reset cached timezone

        result = Backend(app=self.app)._get_result_meta(None, states.SUCCESS, None, None)
        assert result.get("date_done") == date

    def test_forget_remove_pending_result(self):
        backend = Mock(name="backend")
        result = self.app.AsyncResult(self.task1["id"], backend=backend)
        result_clone = copy.copy(result)
        result.forget()
        backend.remove_pending_result.assert_called_once_with(result_clone)

        result = self.app.AsyncResult(self.task1["id"])
        result.backend = None
        del result


class test_ResultSet:
    def test_resultset_repr(self):
        assert repr(self.app.ResultSet([self.app.AsyncResult(t) for t in ["1", "2", "3"]]))

    def test_eq_other(self):
        assert self.app.ResultSet([self.app.AsyncResult(t) for t in [1, 3, 3]]) != 1
        rs1 = self.app.ResultSet([self.app.AsyncResult(1)])
        rs2 = self.app.ResultSet([self.app.AsyncResult(1)])
        assert rs1 == rs2

    def test_join_forwards_a_timeout_of_zero(self):
        x = self.app.ResultSet([self.app.AsyncResult("1")])
        x.results[0].get = Mock(return_value="v")

        assert x.join(timeout=0) == ["v"]
        assert x.results[0].get.call_args.kwargs["timeout"] == 0.0

    def test_join_clamps_a_spent_budget_instead_of_raising(self):
        x = self.app.ResultSet([self.app.AsyncResult(t) for t in ["1", "2"]])
        for result in x.results:
            result.get = Mock(return_value="v")

        with patch("celery.result.time.monotonic", side_effect=[0.0, 5.0, 5.0]):
            assert x.join(timeout=1) == ["v", "v"]

        assert x.results[1].get.call_args.kwargs["timeout"] == 0.0

    async def test_ajoin_forwards_a_timeout_of_zero(self):
        x = self.app.ResultSet([self.app.AsyncResult("1")])
        x.results[0].aget = AsyncMock(return_value="v")

        assert await x.ajoin(timeout=0) == ["v"]
        assert x.results[0].aget.call_args.kwargs["timeout"] == 0.0

    def test_get(self):
        x = self.app.ResultSet([self.app.AsyncResult(t) for t in [1, 2, 3]])
        b = x.results[0].backend = Mock()
        b.supports_native_join = False
        x.join_native = Mock()
        x.join = Mock()
        x.get()
        x.join.assert_called()
        b.supports_native_join = True
        x.get()
        x.join_native.assert_called()

    @patch("celery.result.task_join_will_block")
    def test_get_sync_subtask_option(self, task_join_will_block):
        task_join_will_block.return_value = True
        x = self.app.ResultSet([self.app.AsyncResult(str(t)) for t in [1, 2, 3]])
        b = x.results[0].backend = Mock()
        b.supports_native_join = False
        with pytest.raises(RuntimeError):
            x.get()
        with pytest.raises(TimeoutError):
            x.get(disable_sync_subtasks=False, timeout=0.1)

    def test_join_native_with_group_chain_group(self):
        """Test group(chain(group)) case, join_native can be run correctly.
        In group(chain(group)) case, GroupResult has no _cache property, and
        AsyncBackendMixin.iter_native returns a node instead of node._cache,
        this test make sure ResultSet.join_native can process correctly both
        values of AsyncBackendMixin.iter_native returns.
        """

        def _get_meta(tid, result=None, children=None):
            return {
                "status": states.SUCCESS,
                "result": result,
                "children": children,
                "task_id": tid,
            }

        results = [self.app.AsyncResult(t) for t in [1, 2, 3]]
        values = [(_.id, _get_meta(_.id, _)) for _ in results]
        g_res = GroupResult(6, [self.app.AsyncResult(t) for t in [4, 5]])
        results += [g_res]
        values += [(6, g_res.children)]
        x = self.app.ResultSet(results)
        x.results[0].backend = Mock()
        x.results[0].backend.join = Mock()
        x.results[3][0].get = Mock()
        x.results[3][0].get.return_value = g_res.results[0]
        x.results[3][1].get = Mock()
        x.results[3][1].get.return_value = g_res.results[1]
        x.iter_native = Mock()
        x.iter_native.return_value = values.__iter__()
        x.join_native()
        x.iter_native.assert_called()

    def test_eq_ne(self):
        g1 = self.app.ResultSet(
            [
                self.app.AsyncResult("id1"),
                self.app.AsyncResult("id2"),
            ]
        )
        g2 = self.app.ResultSet(
            [
                self.app.AsyncResult("id1"),
                self.app.AsyncResult("id2"),
            ]
        )
        g3 = self.app.ResultSet(
            [
                self.app.AsyncResult("id3"),
                self.app.AsyncResult("id1"),
            ]
        )
        assert g1 == g2
        assert g1 != g3
        assert g1 != object()

    def test_takes_app_from_first_task(self):
        x = ResultSet([self.app.AsyncResult("id1")])
        assert x.app is x.results[0].app
        x.app = self.app
        assert x.app is self.app

    def test_get_empty(self):
        x = self.app.ResultSet([])
        assert x.supports_native_join is None
        x.join = Mock(name="join")
        x.get()
        x.join.assert_called()

    def test_add(self):
        x = self.app.ResultSet([self.app.AsyncResult(1)])
        x.add(self.app.AsyncResult(2))
        assert len(x) == 2
        x.add(self.app.AsyncResult(2))
        assert len(x) == 2

    def test_add_after_ready(self):
        x = self.app.ResultSet([self.app.AsyncResult(uuid()) for _ in range(2)])
        for result in x.results:
            self.app.backend.mark_as_done(result.id, 1)
        assert x.ready()
        new = self.app.AsyncResult(uuid())

        x.add(new)

        assert len(x) == 3
        assert not x.ready()
        self.app.backend.mark_as_done(new.id, 1)
        assert x.ready()

    def test_then_waits_for_a_result_added_after_ready(self):
        x = self.app.ResultSet([self.app.AsyncResult(uuid())])
        done, pending = self.app.AsyncResult(uuid()), self.app.AsyncResult(uuid())
        first, second, third = Mock(name="first"), Mock(name="second"), Mock(name="third")
        with patch.object(type(x.backend), "is_async", True):
            x.then(first)
            for result in (x.results[0], done):
                self.app.backend.mark_as_done(result.id, 1)
            assert x.ready()
            assert done.ready()
            first.assert_called_once()
            # Adding a result that is ready already keeps the set ready.
            x.add(done)
            x.then(second)
            second.assert_called_once()
            x.add(pending)
            x.then(third)
            third.assert_not_called()
            self.app.backend.mark_as_done(pending.id, 1)
            assert x.ready()
            third.assert_called_once()
        first.assert_called_once()

    @contextmanager
    def dummy_copy(self):
        with patch("celery.result.copy") as copy:

            def pass_value(arg):
                return arg

            copy.side_effect = pass_value

            yield

    def test_add_discard(self):
        x = self.app.ResultSet([])
        x.add(self.app.AsyncResult("1"))
        assert self.app.AsyncResult("1") in x.results
        x.discard(self.app.AsyncResult("1"))
        x.discard(self.app.AsyncResult("1"))
        x.discard("1")
        assert self.app.AsyncResult("1") not in x.results

        x.update([self.app.AsyncResult("2")])

    def test_clear(self):
        x = self.app.ResultSet([])
        r = x.results
        x.clear()
        assert x.results is r


class MockAsyncResultFailure(AsyncResult):
    @property
    def result(self):
        return KeyError("baz")

    @property
    def state(self):
        return states.FAILURE

    def get(self, propagate=True, **kwargs):
        if propagate:
            raise self.result
        return self.result


class MockAsyncResultSuccess(AsyncResult):
    forgotten = False

    def __init__(self, *args, **kwargs):
        self._result = kwargs.pop("result", 42)
        super().__init__(*args, **kwargs)

    def forget(self):
        self.forgotten = True

    @property
    def result(self):
        return self._result

    @property
    def state(self):
        return states.SUCCESS

    def get(self, **kwargs):
        return self.result


class SimpleBackend(SyncBackendMixin):
    ids = []

    def __init__(self, ids=None):
        if ids is None:
            ids = []
        self.ids = ids

    def _ensure_not_eager(self):
        pass

    def get_many(self, *args, **kwargs):
        return ((id, {"result": i, "status": states.SUCCESS}) for i, id in enumerate(self.ids))


class test_GroupResult:
    def setup_method(self):
        self.size = 10
        self.ts = self.app.GroupResult(
            uuid(),
            make_mock_group(self.app, self.size),
        )

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_is_pickleable(self):
        ts = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid())])
        assert pickle.loads(pickle.dumps(ts)) == ts
        ts2 = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid())])
        assert pickle.loads(pickle.dumps(ts2)) == ts2

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_reduce(self):
        ts = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid())])
        fun, args = ts.__reduce__()
        ts2 = fun(*args)
        assert ts2.id == ts.id
        assert ts == ts2

    def test_then_fires_once_every_member_is_ready(self):
        ts = self.app.GroupResult(uuid(), [EagerResult(uuid(), i, states.SUCCESS) for i in range(3)])
        seen = []

        ts.then(seen.append)

        assert [r.id for r in seen] == [ts.id]

    def test_then_waits_for_the_members_that_are_not_ready(self):
        pending = self.app.AsyncResult(uuid())
        ts = self.app.GroupResult(uuid(), [EagerResult(uuid(), 1, states.SUCCESS), pending])
        seen = []

        ts.then(seen.append)

        assert seen == []

    def test_eq_ne(self):
        ts = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid())])
        ts2 = self.app.GroupResult(ts.id, ts.results)
        ts3 = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid())])
        ts4 = self.app.GroupResult(ts.id, [self.app.AsyncResult(uuid())])
        assert ts == ts2
        assert ts != ts3
        assert ts != ts4
        assert ts != object()

    def test_len(self):
        assert len(self.ts) == self.size

    def test_eq_other(self):
        assert self.ts != 1

    def test_eq_with_parent(self):
        # GroupResult instances with different .parent are not equal
        grp_res = self.app.GroupResult(
            uuid(), [self.app.AsyncResult(uuid()) for _ in range(10)], parent=self.app.AsyncResult(uuid())
        )
        grp_res_2 = self.app.GroupResult(grp_res.id, grp_res.results)
        assert grp_res != grp_res_2

        grp_res_2.parent = self.app.AsyncResult(uuid())
        assert grp_res != grp_res_2

        grp_res_2.parent = grp_res.parent
        assert grp_res == grp_res_2

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_pickleable(self):
        assert pickle.loads(pickle.dumps(self.ts))

    def test_forget(self):
        subs = [MockAsyncResultSuccess(uuid(), app=self.app), MockAsyncResultSuccess(uuid(), app=self.app)]
        ts = self.app.GroupResult(uuid(), subs)
        ts.forget()
        for sub in subs:
            assert sub.forgotten

    def test_get_nested_without_native_join(self):
        backend = SimpleBackend()
        backend.supports_native_join = False
        ts = self.app.GroupResult(
            uuid(),
            [
                MockAsyncResultSuccess(uuid(), result="1.1", app=self.app, backend=backend),
                self.app.GroupResult(
                    uuid(),
                    [
                        MockAsyncResultSuccess(uuid(), result="2.1", app=self.app, backend=backend),
                        self.app.GroupResult(
                            uuid(),
                            [
                                MockAsyncResultSuccess(uuid(), result="3.1", app=self.app, backend=backend),
                                MockAsyncResultSuccess(uuid(), result="3.2", app=self.app, backend=backend),
                            ],
                        ),
                    ],
                ),
            ],
        )

        with patch("celery.Celery.backend", new=backend):
            vals = ts.get()
            assert vals == [
                "1.1",
                [
                    "2.1",
                    [
                        "3.1",
                        "3.2",
                    ],
                ],
            ]

    def test_getitem(self):
        subs = [MockAsyncResultSuccess(uuid(), app=self.app), MockAsyncResultSuccess(uuid(), app=self.app)]
        ts = self.app.GroupResult(uuid(), subs)
        assert ts[0] is subs[0]

    def test_save_restore(self):
        subs = [MockAsyncResultSuccess(uuid(), app=self.app), MockAsyncResultSuccess(uuid(), app=self.app)]
        ts = self.app.GroupResult(uuid(), subs)
        ts.save()
        with pytest.raises(AttributeError):
            ts.save(backend=object())
        assert self.app.GroupResult.restore(ts.id).results == ts.results
        ts.delete()
        assert self.app.GroupResult.restore(ts.id) is None
        with pytest.raises(AttributeError):
            self.app.GroupResult.restore(ts.id, backend=object())

    def test_save_restore_empty(self):
        subs = []
        ts = self.app.GroupResult(uuid(), subs)
        ts.save()
        assert isinstance(
            self.app.GroupResult.restore(ts.id),
            self.app.GroupResult,
        )
        assert self.app.GroupResult.restore(ts.id).results == ts.results == []

    def test_restore_app(self):
        subs = [MockAsyncResultSuccess(uuid(), app=self.app)]
        ts = self.app.GroupResult(uuid(), subs)
        ts.save()
        restored = GroupResult.restore(ts.id, app=self.app)
        assert restored.id == ts.id

    def test_restore_current_app_fallback(self):
        subs = [MockAsyncResultSuccess(uuid(), app=self.app)]
        ts = self.app.GroupResult(uuid(), subs)
        ts.save()
        with pytest.raises(RuntimeError, match="Test depends on current_app"):
            GroupResult.restore(ts.id)

    def test_join_native(self):
        backend = SimpleBackend()
        results = [self.app.AsyncResult(uuid(), backend=backend) for i in range(10)]
        ts = self.app.GroupResult(uuid(), results)

        with patch("celery.Celery.backend", new=backend):
            backend.ids = [result.id for result in results]
            res = ts.join_native()
            assert res == list(range(10))
            callback = Mock(name="callback")
            assert not ts.join_native(callback=callback)
            callback.assert_has_calls([call(r.id, i) for i, r in enumerate(ts.results)])

    def test_join_native_raises(self):
        ts = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid())])
        ts.iter_native = Mock()
        ts.iter_native.return_value = iter([(uuid(), {"status": states.FAILURE, "result": KeyError()})])
        with pytest.raises(KeyError):
            ts.join_native(propagate=True)

    async def test_a_nested_group_is_joined_with_the_callers_options(self, monkeypatch):
        monkeypatch.setattr("celery.result.task_join_will_block", _state.orig_task_join_will_block)
        failed = mock_task("failed", states.FAILURE, ValueError("failed"))
        save_result(self.app, failed)
        first, second = make_mock_group(self.app, 2)
        nested = self.app.GroupResult(uuid(), [second, self.app.AsyncResult(failed["id"])])
        ts = self.app.GroupResult(uuid(), [first, nested])
        assert ts.supports_native_join

        with denied_join_result():
            joined = ts.get(propagate=False, disable_sync_subtasks=False)
            ajoined = await ts.aget(propagate=False, disable_sync_subtasks=False)

        assert repr(joined) == repr(ajoined) == "[0, [1, ValueError('failed')]]"

    async def test_overlapping_blocks_do_not_change_each_other(self):
        will_block = _state.orig_task_join_will_block
        before = will_block()
        seen = []

        async def enter(block, seconds):
            with block():
                await asyncio.sleep(seconds)
                seen.append(will_block())

        await asyncio.gather(
            enter(denied_join_result, 0.02), enter(allow_join_result, 0.05), enter(denied_join_result, 0.08)
        )

        assert seen == [True, False, True]
        assert will_block() == before

    @pytest.mark.parametrize("variant", ["sync", "async"])
    async def test_the_timeout_of_a_join_covers_its_nested_groups(self, variant):
        waits = []

        def wait(timeout=None, **kwargs):
            waits.append(timeout)
            time.sleep(0.1)

        children = [Mock(get=wait, aget=AsyncMock(side_effect=wait)) for _ in range(2)]
        ts = self.app.GroupResult(uuid(), [self.app.GroupResult(uuid(), children)])
        if variant == "sync":
            ts.join_native(timeout=0.1)
        else:
            await ts.ajoin_native(timeout=0.1)

        first, second = waits
        assert 0 < first <= 0.1
        assert second == 0

    def test_failed_join_report(self):
        res = Mock()
        ts = self.app.GroupResult(uuid(), [res])
        res.state = states.FAILURE
        res.backend.is_cached.return_value = True
        assert next(ts._failed_join_report()) is res
        res.backend.is_cached.return_value = False
        with pytest.raises(StopIteration):
            next(ts._failed_join_report())

    def test_repr(self):
        assert repr(self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid())]))

    def test_children_is_results(self):
        ts = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid())])
        assert ts.children is ts.results

    def test_iter_native(self):
        backend = SimpleBackend()
        results = [self.app.AsyncResult(uuid(), backend=backend) for i in range(10)]
        ts = self.app.GroupResult(uuid(), results)
        with patch("celery.Celery.backend", new=backend):
            backend.ids = [result.id for result in results]
            assert len(list(ts.iter_native())) == 10

    def test_join_timeout(self):
        ar = MockAsyncResultSuccess(uuid(), app=self.app)
        ar2 = MockAsyncResultSuccess(uuid(), app=self.app)
        ar3 = self.app.AsyncResult(uuid())
        ts = self.app.GroupResult(uuid(), [ar, ar2, ar3])
        with pytest.raises(TimeoutError):
            ts.join(timeout=0.0000001)

        ar4 = self.app.AsyncResult(uuid())
        ar4.get = Mock()
        ts2 = self.app.GroupResult(uuid(), [ar4])
        assert ts2.join(timeout=0.1)
        callback = Mock(name="callback")
        assert not ts2.join(timeout=0.1, callback=callback)
        callback.assert_called_with(ar4.id, ar4.get())

    def test_iter_native_when_empty_group(self):
        ts = self.app.GroupResult(uuid(), [])
        assert list(ts.iter_native()) == []

    def test___iter__(self):
        assert list(iter(self.ts)) == self.ts.results

    def test_join(self):
        joined = self.ts.join()
        assert joined == list(range(self.size))

    def test_successful(self):
        assert self.ts.successful()

    def test_failed(self):
        assert not self.ts.failed()

    def test_maybe_throw(self):
        self.ts.results = [Mock(name="r1")]
        self.ts.maybe_throw()
        self.ts.results[0].maybe_throw.assert_called_with(
            callback=None,
            propagate=True,
        )

    def test_join__on_message(self):
        with pytest.raises(ImproperlyConfigured):
            self.ts.join(on_message=Mock())

    def test_waiting(self):
        assert not self.ts.waiting()

    def test_ready(self):
        assert self.ts.ready()

    def test_completed_count(self):
        assert self.ts.completed_count() == len(self.ts)


class test_pending_AsyncResult:
    def test_result(self, app):
        res = app.AsyncResult(uuid())
        assert res.result is None


class test_failed_AsyncResult:
    def setup_method(self):
        self.size = 11
        self.app.conf.result_serializer = "pickle"
        results = make_mock_group(self.app, 10)
        failed = mock_task("ts11", states.FAILURE, KeyError("Baz"))
        save_result(self.app, failed)
        failed_res = self.app.AsyncResult(failed["id"])
        self.ts = self.app.GroupResult(uuid(), results + [failed_res])

    def test_completed_count(self):
        assert self.ts.completed_count() == len(self.ts) - 1

    def test_join(self):
        with pytest.raises(KeyError):
            self.ts.join()

    def test_successful(self):
        assert not self.ts.successful()

    def test_failed(self):
        assert self.ts.failed()


class test_pending_Group:
    def setup_method(self):
        self.ts = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid()), self.app.AsyncResult(uuid())])

    def test_completed_count(self):
        assert self.ts.completed_count() == 0

    def test_ready(self):
        assert not self.ts.ready()

    def test_waiting(self):
        assert self.ts.waiting()

    def test_join(self):
        with pytest.raises(TimeoutError):
            self.ts.join(timeout=0.001)

    def test_join_longer(self):
        with pytest.raises(TimeoutError):
            self.ts.join(timeout=1)


class test_EagerResult:
    def setup_method(self):
        @self.app.task(shared=False)
        def raising(x, y):
            raise KeyError(x, y)

        self.raising = raising

    def test_get_raises(self):
        res = self.raising.apply(args=[3, 3])
        with pytest.raises(KeyError):
            res.get()
        assert res.get(propagate=False)

    def test_get(self):
        res = EagerResult("x", "x", states.RETRY)
        res.get()
        assert res.state == states.RETRY
        assert res.status == states.RETRY

    async def test_exists(self):
        res = EagerResult("x", 42, states.SUCCESS)

        assert res.exists() is True
        assert await res.aexists() is True

    @pytest.mark.parametrize("state", [states.IGNORED, states.REJECTED])
    async def test_aget_agrees_with_get_for_a_task_that_produced_no_result(self, state):
        # EagerResult overrides get() but inherited aget() from AsyncResult,
        # which reads the cache directly -- so the two disagreed on exactly the
        # states where the stored "result" is the control-flow exception rather
        # than a return value.
        res = EagerResult("x", Ignore(), state)

        assert res.get() is None
        assert await res.aget() is None

    async def test_aget_raises(self):
        res = self.raising.apply(args=[3, 3])
        with pytest.raises(KeyError):
            await res.aget()
        assert await res.aget(propagate=False)

    async def test_aget_returns_the_result(self):
        res = EagerResult("x", 42, states.SUCCESS)
        assert await res.aget() == 42

    def test_forget(self):
        res = EagerResult("x", "x", states.SUCCESS)
        res.forget()
        assert res.get() == "x"

    async def test_aforget_keeps_the_result_readable(self):
        res = EagerResult("x", 42, states.SUCCESS)

        await res.aforget()

        assert await res.aget() == 42

    def test_revoke(self):
        res = self.raising.apply(args=[3, 3])
        assert not res.revoke()
        assert res.state == states.REVOKED

    async def test_arevoke_marks_the_result_revoked_without_asking_workers(self):
        res = self.raising.apply(args=[3, 3])

        with patch.object(self.app, "control") as control:
            await res.arevoke()

        control.revoke.assert_not_called()
        assert res.state == states.REVOKED

    def test_get_after_revoke_raises_task_revoked_error(self):
        res = EagerResult("x", 4, states.SUCCESS)

        res.revoke()

        with pytest.raises(TaskRevokedError):
            res.get()
        assert isinstance(res.get(propagate=False), TaskRevokedError)
        assert res.traceback is None

    async def test_aget_after_arevoke_raises_task_revoked_error(self):
        res = self.raising.apply(args=[3, 3])

        await res.arevoke()

        with pytest.raises(TaskRevokedError):
            await res.aget()

    @patch("celery.result.task_join_will_block", return_value=True)
    def test_get_is_allowed_inside_a_task(self, task_join_will_block):
        assert EagerResult(uuid(), "x", states.SUCCESS).get() == "x"

    def test_populate_name(self):
        res = EagerResult("x", "x", states.SUCCESS, None, "test_task")
        assert res.name == "test_task"

        res = EagerResult("x", "x", states.SUCCESS, name="test_task_named_argument")
        assert res.name == "test_task_named_argument"

    @pytest.mark.parametrize("name", ["proj.add", None])
    def test_copy_and_pickle_keep_the_name(self, name):
        res = EagerResult("x", 4, states.SUCCESS, name=name)

        assert copy.copy(res).name == name
        assert pickle.loads(pickle.dumps(res)).name == name


class test_tuples:
    def test_AsyncResult(self):
        x = self.app.AsyncResult(uuid())
        assert x, result_from_tuple(x.as_tuple() == self.app)
        assert x, result_from_tuple(x == self.app)

    def test_with_parent(self):
        x = self.app.AsyncResult(uuid())
        x.parent = self.app.AsyncResult(uuid())
        y = result_from_tuple(x.as_tuple(), self.app)
        assert y == x
        assert y.parent == x.parent
        assert isinstance(y.parent, AsyncResult)

    def test_compat(self):
        uid = uuid()
        x = result_from_tuple([uid, []], app=self.app)
        assert x.id == uid

    def test_as_list(self):
        uid = uuid()
        x = self.app.AsyncResult(uid)
        assert x.id == x.as_list()[0]
        assert isinstance(x.as_list(), list)

    def test_GroupResult(self):
        x = self.app.GroupResult(
            uuid(),
            [self.app.AsyncResult(uuid()) for _ in range(10)],
        )
        assert x, result_from_tuple(x.as_tuple() == self.app)
        assert x, result_from_tuple(x == self.app)

    def test_GroupResult_with_parent(self):
        parent = self.app.AsyncResult(uuid())
        result = self.app.GroupResult(uuid(), [self.app.AsyncResult(uuid()) for _ in range(10)], parent)
        second_result = result_from_tuple(result.as_tuple(), self.app)
        assert second_result == result
        assert second_result.parent == parent

    def test_GroupResult_as_tuple(self):
        parent = self.app.AsyncResult(uuid())
        result = self.app.GroupResult(
            "group-result-1", [self.app.AsyncResult(f"async-result-{i}") for i in range(2)], parent
        )
        (result_id, parent_tuple), group_results = result.as_tuple()
        assert result_id == result.id
        assert parent_tuple == parent.as_tuple()
        assert parent_tuple[0][0] == parent.id
        assert isinstance(group_results, list)
        expected_grp_res = [((f"async-result-{i}", None), None) for i in range(2)]
        assert group_results == expected_grp_res
