import asyncio
import builtins
import copy
import json
import pickle
import re
import time
from contextlib import contextmanager
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, call, patch, sentinel
from uuid import UUID

import pytest
from kombu import Exchange, Queue
from kombu.serialization import dumps, prepare_accept_content
from kombu.utils.encoding import bytes_to_str, ensure_bytes

import celery
from celery import chain, chord, group, signals, signature, states, uuid
from celery.app import backends
from celery.app.task import Context, Task
from celery.app.trace import build_async_tracer, build_tracer
from celery.backends.base import (
    COMPRESSED_PAYLOAD_MAGIC,
    BaseBackend,
    DisabledBackend,
    KeyValueStoreBackend,
    _create_chord_error_with_cause,
    _create_fake_task_request,
    _nulldict,
    _store_retry,
    compress_payload,
    decompress_payload,
)
from celery.exceptions import (
    BackendGetMetaError,
    BackendStoreError,
    ChordError,
    ImproperlyConfigured,
    SecurityError,
    TimeoutError,
)
from celery.result import GroupResult, result_from_tuple
from celery.utils import serialization
from celery.utils.functional import pass1
from celery.utils.serialization import UnpickleableExceptionWrapper, subclass_exception
from celery.utils.serialization import find_pickleable_exception as fnpe
from celery.utils.serialization import get_pickleable_exception as gpe


class wrapobject:
    def __init__(self, *args, **kwargs):
        self.args = args


class paramexception(Exception):
    def __init__(self, param):
        self.param = param


class objectexception:
    class Nested(Exception):
        pass


class GroupWithCode(ExceptionGroup):
    def __new__(cls, errors, code):
        self = super().__new__(cls, f"failed with {code}", errors)
        self.code = code
        return self


Oldstyle = None

Unpickleable = subclass_exception(
    "Unpickleable",
    KeyError,
    "foo.module",
)
Impossible = subclass_exception(
    "Impossible",
    object,
    "foo.module",
)
Lookalike = subclass_exception(
    "Lookalike",
    wrapobject,
    "foo.module",
)


class test_nulldict:
    def test_nulldict(self):
        x = _nulldict()
        x["foo"] = 1
        x.update(foo=1, bar=2)
        x.setdefault("foo", 3)


class test_serialization:
    def test_create_exception_cls(self):
        assert serialization.create_exception_cls("FooError", "m")
        assert serialization.create_exception_cls("FooError", "m", KeyError)


class test_Backend_interface:
    def setup_method(self):
        self.app.conf.accept_content = ["json"]

    def test_accept_precedence(self):

        # default is app.conf.accept_content
        accept_content = self.app.conf.accept_content
        b1 = BaseBackend(self.app)
        assert prepare_accept_content(accept_content) == b1.accept

        # accept parameter
        b2 = BaseBackend(self.app, accept=["yaml"])
        assert len(b2.accept) == 1
        assert list(b2.accept)[0] == "application/x-yaml"
        assert prepare_accept_content(["yaml"]) == b2.accept

        # accept parameter over result_accept_content
        self.app.conf.result_accept_content = ["json"]
        b3 = BaseBackend(self.app, accept=["yaml"])
        assert len(b3.accept) == 1
        assert list(b3.accept)[0] == "application/x-yaml"
        assert prepare_accept_content(["yaml"]) == b3.accept

        # conf.result_accept_content if specified
        self.app.conf.result_accept_content = ["yaml"]
        b4 = BaseBackend(self.app)
        assert len(b4.accept) == 1
        assert list(b4.accept)[0] == "application/x-yaml"
        assert prepare_accept_content(["yaml"]) == b4.accept

    def test_get_result_meta(self):
        b1 = BaseBackend(self.app)
        meta = b1._get_result_meta(result={"fizz": "buzz"}, state=states.SUCCESS, traceback=None, request=None)
        assert meta["status"] == states.SUCCESS
        assert meta["result"] == {"fizz": "buzz"}
        assert meta["traceback"] is None

        self.app.conf.result_extended = True
        args = ["a", "b"]
        kwargs = {"foo": "bar"}
        task_name = "mytask"

        b2 = BaseBackend(self.app)
        request = Context(args=args, kwargs=kwargs, task=task_name, delivery_info={"routing_key": "celery"})
        meta = b2._get_result_meta(
            result={"fizz": "buzz"}, state=states.SUCCESS, traceback=None, request=request, encode=False
        )
        assert meta["name"] == task_name
        assert meta["args"] == args
        assert meta["kwargs"] == kwargs
        assert meta["queue"] == "celery"

    def test_get_result_meta_ignores_undeclared_stamps(self):
        self.app.conf.result_extended = True
        backend = BaseBackend(self.app)
        request = Context(
            stamped_headers=["team", "trace_id"],
            stamps={"team": "payments", "trace_id": ["trace-1", "trace-2"], "extra": "unexpected"},
        )
        meta = backend._get_result_meta(result=42, state=states.SUCCESS, traceback=None, request=request)
        assert meta["stamped_headers"] == ["team", "trace_id"]
        assert meta["team"] == "payments"
        assert meta["trace_id"] == ["trace-1", "trace-2"]
        assert "extra" not in meta

    @pytest.mark.parametrize("stamped_headers", [[], None])
    def test_get_result_meta_without_declared_stamps(self, stamped_headers):
        self.app.conf.result_extended = True
        backend = BaseBackend(self.app)
        request = Context(
            stamped_headers=stamped_headers,
            stamps={"extra": "unexpected", "status": "BOGUS", "result": "wrong"},
        )
        meta = backend._get_result_meta(result=42, state=states.SUCCESS, traceback=None, request=request)
        assert meta["status"] == states.SUCCESS
        assert meta["result"] == 42
        assert "extra" not in meta

    def test_get_result_meta_stamps_attribute_error(self):
        class Request:
            pass

        self.app.conf.result_extended = True
        b1 = BaseBackend(self.app)
        meta = b1._get_result_meta(result={"fizz": "buzz"}, state=states.SUCCESS, traceback=None, request=Request())
        assert meta["status"] == states.SUCCESS
        assert meta["result"] == {"fizz": "buzz"}
        assert meta["traceback"] is None

    def test_get_result_meta_encoded(self):
        self.app.conf.result_extended = True
        b1 = BaseBackend(self.app)
        args = ["a", "b"]
        kwargs = {"foo": "bar"}

        request = Context(args=args, kwargs=kwargs)
        meta = b1._get_result_meta(
            result={"fizz": "buzz"}, state=states.SUCCESS, traceback=None, request=request, encode=True
        )
        assert meta["args"] == ensure_bytes(b1.encode(args))
        assert meta["kwargs"] == ensure_bytes(b1.encode(kwargs))

    def test_get_result_meta_with_none(self):
        b1 = BaseBackend(self.app)
        meta = b1._get_result_meta(result=None, state=states.SUCCESS, traceback=None, request=None)
        assert meta["status"] == states.SUCCESS
        assert meta["result"] is None
        assert meta["traceback"] is None

        self.app.conf.result_extended = True
        args = ["a", "b"]
        kwargs = {"foo": "bar"}
        task_name = "mytask"

        b2 = BaseBackend(self.app)
        request = Context(args=args, kwargs=kwargs, task=task_name, delivery_info={"routing_key": "celery"})
        meta = b2._get_result_meta(result=None, state=states.SUCCESS, traceback=None, request=request, encode=False)
        assert meta["name"] == task_name
        assert meta["args"] == args
        assert meta["kwargs"] == kwargs
        assert meta["queue"] == "celery"

    def test_get_result_meta_format_date(self):
        from datetime import datetime

        self.app.conf.result_extended = True
        b1 = BaseBackend(self.app)
        args = ["a", "b"]
        kwargs = {"foo": "bar"}

        request = Context(args=args, kwargs=kwargs)
        meta = b1._get_result_meta(
            result={"fizz": "buzz"}, state=states.SUCCESS, traceback=None, request=request, format_date=True
        )
        assert isinstance(meta["date_done"], str)

        self.app.conf.result_extended = True
        b2 = BaseBackend(self.app)
        args = ["a", "b"]
        kwargs = {"foo": "bar"}

        request = Context(args=args, kwargs=kwargs)
        meta = b2._get_result_meta(
            result={"fizz": "buzz"}, state=states.SUCCESS, traceback=None, request=request, format_date=False
        )
        assert isinstance(meta["date_done"], datetime)


class test_BaseBackend_interface:
    def setup_method(self):
        self.b = BaseBackend(self.app)

        @self.app.task(shared=False)
        def callback(result):
            pass

        self.callback = callback

    def test__forget(self):
        with pytest.raises(NotImplementedError):
            self.b._forget("SOMExx-N0Nex1stant-IDxx-")

    def test_forget(self):
        with pytest.raises(NotImplementedError):
            self.b.forget("SOMExx-N0nex1stant-IDxx-")

    def test_on_chord_part_return(self):
        self.b.on_chord_part_return(None, None, None)

    def test_apply_chord(self, unlock="celery.chord_unlock"):
        self.app.tasks[unlock] = Mock()
        header_result_args = (
            uuid(),
            [self.app.AsyncResult(x) for x in range(3)],
        )
        self.b.apply_chord(header_result_args, self.callback.s())
        assert self.app.tasks[unlock].apply_async.call_count

    def test_chord_unlock_forwards_the_body_routing(self, unlock="celery.chord_unlock"):
        self.app.tasks[unlock] = Mock()
        header_result_args = (uuid(), [self.app.AsyncResult(x) for x in range(3)])
        body = self.callback.s().set(
            exchange="bodyexchange",
            exchange_type="topic",
            routing_key="body.key",
            headers={"k": "v"},
        )

        self.b.apply_chord(header_result_args, body)

        called_kwargs = self.app.tasks[unlock].apply_async.call_args[1]
        assert called_kwargs["exchange"] == "bodyexchange"
        assert called_kwargs["exchange_type"] == "topic"
        assert called_kwargs["routing_key"] == "body.key"
        assert called_kwargs["headers"] == {"k": "v"}

    def test_chord_unlock_leaves_stamped_headers_out_of_the_routing(self, unlock="celery.chord_unlock"):
        self.app.tasks[unlock] = Mock()
        header_result_args = (uuid(), [self.app.AsyncResult(x) for x in range(3)])
        body = self.callback.s().set(headers={"k": "v"}, stamped_headers=["headers"])

        self.b.apply_chord(header_result_args, body)

        assert "headers" not in self.app.tasks[unlock].apply_async.call_args[1]

    def test_chord_unlock_carries_the_exchange_type_for_retries(self, unlock="celery.chord_unlock"):
        self.app.tasks[unlock] = Mock()
        header_result_args = (uuid(), [self.app.AsyncResult(x) for x in range(3)])
        body = self.callback.s().set(exchange_type="topic")

        self.b.apply_chord(header_result_args, body)

        task_kwargs = self.app.tasks[unlock].apply_async.call_args[0][1]
        assert task_kwargs["_chord_unlock_exchange_type"] == "topic"

    def test_chord_unlock_takes_the_exchange_type_from_the_queue(self, unlock="celery.chord_unlock"):
        self.app.tasks[unlock] = Mock()
        header_result_args = (uuid(), [self.app.AsyncResult(x) for x in range(3)])
        self.app.amqp.queues.add(Queue("topicq", Exchange("topicx", type="topic"), routing_key="rk"))

        self.b.apply_chord(header_result_args, self.callback.s().set(queue="topicq"))

        assert self.app.tasks[unlock].apply_async.call_args[1]["exchange_type"] == "topic"

    def test_chord_unlock_queue(self, unlock="celery.chord_unlock"):
        self.app.tasks[unlock] = Mock()
        header_result_args = (
            uuid(),
            [self.app.AsyncResult(x) for x in range(3)],
        )
        body = self.callback.s()

        self.b.apply_chord(header_result_args, body)
        called_kwargs = self.app.tasks[unlock].apply_async.call_args[1]
        assert called_kwargs["queue"] == "testcelery"

        routing_queue = Mock()
        routing_queue.name = "routing_queue"
        self.app.amqp.router.route = Mock(return_value={"queue": routing_queue})
        self.b.apply_chord(header_result_args, body)
        assert self.app.amqp.router.route.call_args[0][1] == body.name
        called_kwargs = self.app.tasks[unlock].apply_async.call_args[1]
        assert called_kwargs["queue"] == "routing_queue"

        self.b.apply_chord(header_result_args, body.set(queue="test_queue"))
        called_kwargs = self.app.tasks[unlock].apply_async.call_args[1]
        assert called_kwargs["queue"] == "test_queue"

        @self.app.task(shared=False, queue="test_queue_two")
        def callback_queue(result):
            pass

        self.b.apply_chord(header_result_args, callback_queue.s())
        called_kwargs = self.app.tasks[unlock].apply_async.call_args[1]
        assert called_kwargs["queue"] == "test_queue_two"

        with self.Celery() as app2:

            @app2.task(name="callback_different_app", shared=False)
            def callback_different_app(result):
                pass

            callback_different_app_signature = self.app.signature("callback_different_app")
            self.b.apply_chord(header_result_args, callback_different_app_signature)
            called_kwargs = self.app.tasks[unlock].apply_async.call_args[1]
            assert called_kwargs["queue"] == "routing_queue"

            callback_different_app_signature.set(queue="test_queue_three")
            self.b.apply_chord(header_result_args, callback_different_app_signature)
            called_kwargs = self.app.tasks[unlock].apply_async.call_args[1]
            assert called_kwargs["queue"] == "test_queue_three"


class test_exception_pickle:
    def test_BaseException(self):
        assert fnpe(Exception()) is None

    def test_get_pickleable_exception(self):
        exc = Exception("foo")
        assert gpe(exc) == exc

    def test_unpickleable(self):
        assert isinstance(fnpe(Unpickleable()), KeyError)
        assert fnpe(Impossible()) is None


class test_prepare_exception:
    def setup_method(self):
        self.b = BaseBackend(self.app)

    def test_unpickleable(self):
        self.b.serializer = "pickle"
        x = self.b.prepare_exception(Unpickleable(1, 2, "foo"))
        assert isinstance(x, KeyError)
        y = self.b.exception_to_python(x)
        assert isinstance(y, KeyError)

    def test_json_exception_arguments(self):
        self.b.serializer = "json"
        x = self.b.prepare_exception(Exception(object))
        assert x == {
            "exc_message": serialization.ensure_serializable((object,), self.b.encode),
            "exc_type": Exception.__name__,
            "exc_module": Exception.__module__,
        }
        y = self.b.exception_to_python(x)
        assert isinstance(y, Exception)

    def test_json_exception_nested(self):
        self.b.serializer = "json"
        x = self.b.prepare_exception(objectexception.Nested("msg"))
        assert x == {
            "exc_message": ("msg",),
            "exc_type": "objectexception.Nested",
            "exc_module": objectexception.Nested.__module__,
        }
        y = self.b.exception_to_python(x)
        assert isinstance(y, objectexception.Nested)

    def test_json_exception_group(self):
        self.b.serializer = "json"
        group = ExceptionGroup("several", [KeyError("one"), ExceptionGroup("inner", [ValueError(2)])])

        restored = self.b.exception_to_python(self.b.decode(self.b.encode(self.b.prepare_exception(group))))

        assert repr(restored) == repr(group)

    def test_json_exception_group_with_its_own_constructor(self):
        self.b.serializer = "json"
        error = GroupWithCode([KeyError("one")], 7)

        restored = self.b.exception_to_python(self.b.decode(self.b.encode(self.b.prepare_exception(error))))

        assert (type(restored), restored.code, repr(restored)) == (GroupWithCode, 7, repr(error))

    def test_impossible(self):
        self.b.serializer = "pickle"
        x = self.b.prepare_exception(Impossible())
        assert isinstance(x, UnpickleableExceptionWrapper)
        assert str(x)
        y = self.b.exception_to_python(x)
        assert y.__class__.__name__ == "Impossible"
        assert y.__class__.__module__ == "foo.module"

    def test_regular(self):
        self.b.serializer = "pickle"
        x = self.b.prepare_exception(KeyError("baz"))
        assert isinstance(x, KeyError)
        y = self.b.exception_to_python(x)
        assert isinstance(y, KeyError)

    @pytest.mark.parametrize("serializer", ["json", "pickle"])
    @pytest.mark.parametrize("cause", [KeyError("why"), Unpickleable(1, 2, "why"), ChordError("inner")])
    def test_a_chord_error_keeps_its_cause(self, serializer, cause):
        b = KVBackend(self.app, serializer=serializer)
        error = ChordError("Dependency x raised")
        error.__cause__ = cause
        b.store_result("t", error, states.FAILURE)

        stored = b.get_result("t")

        assert type(stored) is ChordError
        assert str(stored) == "Dependency x raised"
        assert stored.__cause__.args == cause.args
        assert isinstance(stored.__cause__, KeyError) or type(stored.__cause__).__name__ == type(cause).__name__

    @pytest.mark.parametrize("serializer", ["json", "pickle"])
    @pytest.mark.parametrize("name", ["TimeLimitExceeded", "WorkerLostError"])
    def test_a_failure_that_celery_5_stored_with_a_billiard_exception(self, serializer, name):
        b = KVBackend(self.app, serializer=serializer)
        exc_type = getattr(celery.exceptions, name)
        error = {"exc_type": name, "exc_module": "billiard.exceptions", "exc_message": [3]}
        meta = {"status": states.FAILURE, "result": exc_type(3) if serializer == "pickle" else error}
        pickled = pickle.dumps(meta, protocol=2).replace(b"ccelery.exceptions\n", b"cbilliard.exceptions\n")
        b.db[b.get_key_for_task("t")] = pickled if serializer == "pickle" else json.dumps(meta)

        stored = b.get_result("t")

        assert type(stored) is exc_type
        assert stored.args == (3,)

    def test_unicode_message(self):
        message = "\u03ac"
        x = self.b.prepare_exception(Exception(message))
        assert x == {"exc_message": (message,), "exc_type": Exception.__name__, "exc_module": Exception.__module__}


class KVBackend(KeyValueStoreBackend):
    mget_returns_dict = False

    def __init__(self, app, *args, **kwargs):
        self.db = {}
        super().__init__(app, *args, **kwargs)

    def get(self, key):
        return self.db.get(key)

    def _set_with_state(self, key, value, state):
        self.db[key] = value

    def mget(self, keys):
        if self.mget_returns_dict:
            return {key: self.get(key) for key in keys}
        else:
            return [self.get(k) for k in keys]

    def delete(self, key):
        self.db.pop(key, None)


class DictBackend(BaseBackend):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._data = {"can-delete": {"result": "foo"}}

    def _restore_group(self, group_id):
        if group_id == "exists":
            return {"result": "group"}

    def _get_task_meta_for(self, task_id):
        if task_id == "task-exists":
            return {"result": "task"}
        return {"status": states.PENDING, "result": None}

    def _delete_group(self, group_id):
        self._data.pop(group_id, None)


class test_BaseBackend_dict:
    def setup_method(self):
        self.b = DictBackend(app=self.app)

        @self.app.task(shared=False, bind=True)
        def bound_errback(self, result):
            pass

        @self.app.task(shared=False)
        def errback(arg1, arg2):
            errback.last_result = arg1 + arg2

        self.bound_errback = bound_errback
        self.errback = errback

    def test_delete_group(self):
        self.b.delete_group("can-delete")
        assert "can-delete" not in self.b._data

    def test_prepare_exception_json(self):
        x = DictBackend(self.app, serializer="json")
        e = x.prepare_exception(KeyError("foo"))
        assert "exc_type" in e
        e = x.exception_to_python(e)
        assert e.__class__.__name__ == "KeyError"
        assert str(e).strip("u") == "'foo'"

    def test_save_group(self):
        b = BaseBackend(self.app)
        b._save_group = Mock()
        b.save_group("foofoo", "xxx")
        b._save_group.assert_called_with("foofoo", "xxx")

    def test_add_to_chord_interface(self):
        b = BaseBackend(self.app)
        with pytest.raises(NotImplementedError):
            b.add_to_chord("group_id", "sig")

    def test_forget_interface(self):
        b = BaseBackend(self.app)
        with pytest.raises(NotImplementedError):
            b.forget("foo")

    def test_restore_group(self):
        assert self.b.restore_group("missing") is None
        assert self.b.restore_group("missing") is None
        assert self.b.restore_group("exists") == "group"
        assert self.b.restore_group("exists") == "group"
        assert self.b.restore_group("exists", cache=False) == "group"

    def test_reload_group_result(self):
        self.b._cache = {}
        self.b.reload_group_result("exists")
        assert self.b._cache["exists"] == {"result": "group"}

    def test_reload_task_result(self):
        self.b._cache = {}
        self.b.reload_task_result("task-exists")
        assert self.b._cache["task-exists"] == {"result": "task"}

    def test_fail_from_current_stack(self):
        import inspect

        self.b.mark_as_failure = Mock()
        frame_list = []

        def raise_dummy():
            frame_str_temp = str(inspect.currentframe().__repr__)
            frame_list.append(frame_str_temp)
            raise KeyError("foo")

        try:
            raise_dummy()
        except KeyError as exc:
            self.b.fail_from_current_stack("task_id")
            self.b.mark_as_failure.assert_called()
            args = self.b.mark_as_failure.call_args[0]
            assert args[0] == "task_id"
            assert args[1] is exc
            assert args[2]

            tb_ = exc.__traceback__
            while tb_ is not None:
                if str(tb_.tb_frame.__repr__) == frame_list[0]:
                    assert len(tb_.tb_frame.f_locals) == 0
                tb_ = tb_.tb_next

    def test_prepare_value_serializes_group_result(self):
        self.b.serializer = "json"
        g = self.app.GroupResult("group_id", [self.app.AsyncResult("foo")])
        v = self.b.prepare_value(g)
        assert isinstance(v, (list, tuple))
        assert result_from_tuple(v, app=self.app) == g

        v2 = self.b.prepare_value(g[0])
        assert isinstance(v2, (list, tuple))
        assert result_from_tuple(v2, app=self.app) == g[0]

        self.b.serializer = "pickle"
        assert isinstance(self.b.prepare_value(g), self.app.GroupResult)

    @pytest.mark.parametrize(
        "status,exists",
        [
            (states.SUCCESS, True),
            (states.FAILURE, True),
            (states.RETRY, True),
            (states.PENDING, False),
        ],
    )
    def test_task_result_exists(self, status, exists):
        b = DictBackend(app=self.app)
        b._get_task_meta_for = Mock(return_value={"status": status, "result": None})
        assert b.task_result_exists("task-id") is exists

    @pytest.mark.parametrize("status,exists", [(states.SUCCESS, True), (states.PENDING, False)])
    async def test_atask_result_exists(self, status, exists):
        # The base backend has no native async store, so the async twin goes
        # through sync_to_async and has to agree with the sync one.
        b = DictBackend(app=self.app)
        b._get_task_meta_for = Mock(return_value={"status": status, "result": None})
        assert await b.atask_result_exists("task-id") is exists

    def test_is_cached(self):
        b = BaseBackend(app=self.app, max_cached_results=1)
        b._cache["foo"] = 1
        assert b.is_cached("foo")
        assert not b.is_cached("false")

    def test_mark_as_done__chord(self):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        request = Mock(name="request")
        b.on_chord_part_return = Mock()
        b.mark_as_done("id", 10, request=request)
        b.on_chord_part_return.assert_called_with(request, states.SUCCESS, 10)

    def test_mark_as_failure__bound_errback_eager(self):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        request = Mock(name="request")
        request.delivery_info = {"is_eager": True}
        request.errbacks = [self.bound_errback.signature(args=[1], immutable=True)]
        exc = KeyError()
        group = self.patching("celery.backends.base.group")
        b.mark_as_failure("id", exc, request=request)
        group.assert_called_with(request.errbacks, app=self.app)
        group.return_value.apply.assert_called_with((request.id,), parent_id=request.id, root_id=request.root_id)

    def test_mark_as_failure__bound_errback(self):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        request = Mock(name="request")
        request.delivery_info = {}
        request.errbacks = [self.bound_errback.signature(args=[1], immutable=True)]
        exc = KeyError()
        group = self.patching("celery.backends.base.group")
        b.mark_as_failure("id", exc, request=request)
        group.assert_called_with(request.errbacks, app=self.app)
        group.return_value.apply_async.assert_called_with((request.id,), parent_id=request.id, root_id=request.root_id)

    def test_mark_as_failure__errback(self):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        request = Mock(name="request")
        request.errbacks = [self.errback.signature(args=[2, 3], immutable=True)]
        exc = KeyError()
        b.mark_as_failure("id", exc, request=request)
        assert self.errback.last_result == 5

    @patch("celery.backends.base.group")
    def test_class_based_task_can_be_used_as_error_callback(self, mock_group):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()

        class TaskBasedClass(Task):
            def run(self):
                pass

        TaskBasedClass = self.app.register_task(TaskBasedClass())

        request = Mock(name="request")
        request.errbacks = [TaskBasedClass.signature(args=[], immutable=True)]
        exc = KeyError()
        b.mark_as_failure("id", exc, request=request)
        mock_group.assert_called_once_with(request.errbacks, app=self.app)

    @patch("celery.backends.base.group")
    def test_unregistered_task_can_be_used_as_error_callback(self, mock_group):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()

        request = Mock(name="request")
        request.errbacks = [signature("doesnotexist", immutable=True)]
        exc = KeyError()
        b.mark_as_failure("id", exc, request=request)
        mock_group.assert_called_once_with(request.errbacks, app=self.app)

    def test_new_style_errback_exception_does_not_halt_the_rest(self):
        # A new-style errback was called bare, so the first one to raise took
        # every errback behind it down with it (upstream 477c816f9).
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        called = []

        @self.app.task(shared=False)
        def failing_errback(request, exc, traceback):
            called.append("failing")
            raise RuntimeError("errback failed")

        @self.app.task(shared=False)
        def ok_errback(request, exc, traceback):
            called.append("ok")

        request = Mock(name="request")
        request.errbacks = [failing_errback.signature(), ok_errback.signature()]

        b.mark_as_failure("id", KeyError(), request=request)

        assert called == ["failing", "ok"]

    @pytest.mark.parametrize("variant", ["sync", "async"])
    async def test_an_async_new_style_errback_runs_to_its_end(self, variant):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        called = []

        @self.app.task(shared=False)
        async def failing_errback(request, exc, traceback):
            await asyncio.sleep(0)
            called.append("failing")
            raise RuntimeError("errback failed")

        @self.app.task(shared=False)
        async def ok_errback(request, exc, traceback):
            await asyncio.sleep(0)
            called.append(exc)

        exc = KeyError()
        request = Context(id="id", errbacks=[failing_errback.signature(), ok_errback.signature()])

        if variant == "sync":
            b.mark_as_failure("id", exc, request=request)
        else:
            await b.amark_as_failure("id", exc, request=request)

        assert called == ["failing", exc]

    @patch("celery.backends.base.group")
    def test_old_style_errback_with_a_stored_arg_is_called_with_the_task_id(self, mock_group):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()

        @self.app.task(shared=False)
        def old_style_errback(task_id, label):
            pass

        request = Mock(name="request")
        request.delivery_info = {}
        request.errbacks = [old_style_errback.s("label")]

        b.mark_as_failure("id", KeyError(), request=request)

        mock_group.assert_called_once_with(request.errbacks, app=self.app)
        mock_group.return_value.apply_async.assert_called_once_with(
            (request.id,), parent_id=request.id, root_id=request.root_id
        )

    @pytest.mark.parametrize(("takes_failure", "bind"), [(False, False), (True, False), (True, True)])
    def test_a_chain_as_errback_gets_what_its_first_task_takes(self, takes_failure, bind):
        @self.app.task(shared=False, bind=bind)
        def failure_errback(*args): ...

        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        request = Mock(name="request", delivery_info={})
        first = failure_errback.s() if takes_failure else self.errback.s(1)
        request.errbacks = [first | self.errback.s(2)]
        exc = KeyError()

        with patch("celery.canvas._chain.apply_async") as send, patch("celery.backends.base.group") as group:
            b.mark_as_failure("id", exc, request=request)

        call = send.call_args or group.return_value.apply_async.call_args
        assert call.args[0] == ((request, exc, None) if takes_failure else (request.id,))

    def test_new_style_errback_with_a_stored_arg_gets_the_failure(self):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        called = []

        @self.app.task(shared=False)
        def new_style_errback(request, exc, traceback, label):
            called.append((exc, label))

        request = Mock(name="request")
        request.errbacks = [new_style_errback.s("label")]
        exc = KeyError()

        b.mark_as_failure("id", exc, request=request)

        assert called == [(exc, "label")]

    def test_mark_as_failure__chord(self):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        request = Mock(name="request")
        request.errbacks = []
        b.on_chord_part_return = Mock()
        exc = KeyError()
        b.mark_as_failure("id", exc, request=request)
        b.on_chord_part_return.assert_called_with(request, states.FAILURE, exc)

    def _chained_chord(self):
        inner_chord = chord(
            group([signature("test.h1"), signature("test.h2")]),
            signature("test.body", immutable=True),
            app=self.app,
        )
        inner_chord.options["task_id"] = "inner-chord-id"
        inner_chord.body.options["task_id"] = "chord-body-id"
        return dict(inner_chord)

    def test_mark_as_failure__chained_chord_propagates_to_body(self):
        # A chord step finishes when its body does, so an enclosing chord waits
        # on the body id, not the chord's own. Marking only the latter left the
        # body PENDING and chord_unlock retried without bound (upstream
        # 1432d9b6c, issue #9674).
        b = BaseBackend(app=self.app)
        b.store_result = Mock()
        b.on_chord_part_return = Mock()
        request = Context()
        request.chain = [self._chained_chord()]
        request.errbacks = []

        b.mark_as_failure("fail-id", ValueError("boom"), request=request)

        assert "chord-body-id" in [c.args[0] for c in b.store_result.call_args_list]

    async def test_amark_as_failure__chained_chord_propagates_to_body(self):
        b = BaseBackend(app=self.app)
        b.astore_result = AsyncMock()
        b.aon_chord_part_return = AsyncMock()
        request = Context()
        request.chain = [self._chained_chord()]
        request.errbacks = []

        await b.amark_as_failure("fail-id", ValueError("boom"), request=request)

        assert "chord-body-id" in [c.args[0] for c in b.astore_result.call_args_list]

    def test_mark_as_revoked__chord(self):
        b = BaseBackend(app=self.app)
        b._store_result = Mock()
        request = Mock(name="request")
        request.errbacks = []
        b.on_chord_part_return = Mock()
        b.mark_as_revoked("id", "revoked", request=request)
        b.on_chord_part_return.assert_called_with(request, states.REVOKED, ANY)

    @pytest.mark.parametrize("variant", ["sync", "async"])
    async def test_mark_as_revoked_works_with_a_backend_from_another_package(self, variant):
        stored = []

        class OtherBackend(BaseBackend):
            def _store_result(self, task_id, result, state, traceback=None, request=None, **kwargs):
                assert not kwargs
                stored.append(state)

        b = OtherBackend(app=self.app)
        if variant == "sync":
            b.mark_as_revoked("id", "revoked", request=Context())
        else:
            await b.amark_as_revoked("id", "revoked", request=Context())

        assert stored == [states.REVOKED]

    def test_chord_error_from_stack_raises(self):
        class ExpectedException(Exception):
            pass

        b = BaseBackend(app=self.app)
        callback = MagicMock(name="callback")
        callback.options = {"link_error": []}
        callback.keys.return_value = []
        task = self.app.tasks[callback.task] = Mock()
        b.fail_from_current_stack = Mock()
        self.patching("celery.group")
        with patch.object(b, "_call_task_errbacks", side_effect=ExpectedException()) as mock_call_errbacks:
            b.chord_error_from_stack(callback, exc=ValueError())
        task.backend.fail_from_current_stack.assert_called_with(
            callback.id,
            exc=mock_call_errbacks.side_effect,
            callback=callback,
        )

    @pytest.mark.parametrize("errback_raises", [False, True], ids=["errbacks-ok", "errback-raises"])
    def test_chord_error_from_stack_without_a_callback_id(self, errback_raises):
        # A chord body that was never frozen has no id, and
        # fail_from_current_stack would then reach get_key_for_task(None) and
        # raise instead of recording the failure (upstream 72e9240aa, #4834).
        # The method has two exits and both must use the id we minted.
        b = BaseBackend(app=self.app)
        b.fail_from_current_stack = Mock()
        if errback_raises:
            b._call_task_errbacks = Mock(side_effect=RuntimeError("errback failed"))
        callback = signature("test.body", app=self.app)
        assert callback.id is None

        b.chord_error_from_stack(callback, exc=ValueError("boom"))

        (failed_id,) = b.fail_from_current_stack.call_args.args
        assert failed_id
        assert callback.options["task_id"] == failed_id

    def test_chord_error_from_stack_with_a_chord_callback(self):
        # A chord's task_id option is its header group's id -- freeze() sets
        # `self.id = self.tasks.id` -- so failing it would record the error
        # under a key nobody reads while the result the caller holds, the
        # innermost body's, stayed PENDING forever.
        b = BaseBackend(app=self.app)
        b.fail_from_current_stack = Mock()
        b._call_task_errbacks = Mock()
        b._handle_group_chord_error = Mock()
        header = [signature("test.h1", app=self.app), signature("test.h2", app=self.app)]
        inner = chord(header, signature("test.body", app=self.app), app=self.app)
        outer = chord([signature("test.o1", app=self.app)], inner, app=self.app)
        held = outer.freeze()

        b.chord_error_from_stack(inner, exc=ValueError("boom"))

        (failed_id,) = b.fail_from_current_stack.call_args.args
        assert failed_id == held.id
        # The header members will never run either, so they are failed too.
        assert b._handle_group_chord_error.call_args.kwargs["group_callback"] is inner.tasks

    def test_chord_error_from_stack_fails_a_group_callback_before_revoking_it(self, monkeypatch):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        states_at_revoke = []
        monkeypatch.setattr(
            self.app.control,
            "revoke",
            lambda task_ids, **kwargs: states_at_revoke.extend(self.app.AsyncResult(t).state for t in task_ids),
        )

        self.app.backend.chord_error_from_stack(group(add.s(1, 1), add.s(2, 2), app=self.app), exc=ValueError("boom"))

        assert states_at_revoke == [states.FAILURE, states.FAILURE]

    @pytest.mark.parametrize(
        ("link_error", "called"),
        [("single", ["errb"]), ("list", ["errb"]), ("two", ["errb", "errb2"]), ("none", [])],
    )
    def test_chord_error_from_stack_errback_forms(self, link_error, called):
        errb, errb2 = signature("errb", app=self.app), signature("errb2", app=self.app)
        options = {"task_id": "body-id"}
        if link_error != "none":
            options["link_error"] = {"single": errb, "list": [errb], "two": [errb, errb2]}[link_error]
        callback = signature("body", options=options, app=self.app)
        sent = []

        class RecordingGroup:
            def __init__(self, sigs, app=None):
                sent.extend(sig.task for sig in sigs)

            def apply_async(self, *args, **kwargs):
                pass

        with patch.object(self.b, "store_result"), patch("celery.backends.base.group", RecordingGroup):
            try:
                raise ValueError("header failed")
            except ValueError as exc:
                self.b.chord_error_from_stack(callback, exc=exc)

        assert sent == called

    @pytest.mark.parametrize("kind", ["task", "group", "chord"])
    def test_chord_error_from_stack_fails_the_chain_after_the_callback(self, kind):
        callbacks = {
            "task": signature("body", options={"task_id": "body-id"}),
            "group": group([signature("x1", options={"task_id": "x1-id"})]),
            "chord": chord([signature("h1")], signature("body", options={"task_id": "body-id"})),
        }
        callback = callbacks[kind]
        callback.options["chain"] = [chord([signature("h2")], signature("after", options={"task_id": "after-id"}))]

        with (
            patch.object(self.b, "store_result") as store_result,
            patch.object(self.b, "_handle_group_chord_error"),
        ):
            try:
                raise ValueError("header failed")
            except ValueError as exc:
                self.b.chord_error_from_stack(callback, exc=exc)

        failed = {c.args[0]: c.args[2] for c in store_result.call_args_list}
        assert failed["after-id"] == states.FAILURE

    def test_chord_error_from_stack_resolves_the_current_exception_for_the_chain(self):
        after = signature("after", options={"task_id": "after-id"})
        callback = signature("body", options={"task_id": "body-id", "chain": [after]})

        with patch.object(self.b, "store_result") as store_result:
            try:
                raise ValueError("header failed")
            except ValueError:
                self.b.chord_error_from_stack(callback)

        stored = {c.args[0]: c.args[1] for c in store_result.call_args_list}
        assert isinstance(stored["after-id"], ValueError)

    def test_chord_error_from_stack_fails_the_chain_with_the_errback_error(self):
        after = signature("after", options={"task_id": "after-id"})
        callback = signature("body", options={"task_id": "body-id", "chain": [after]})

        with (
            patch.object(self.b, "store_result") as store_result,
            patch.object(self.b, "_call_task_errbacks", side_effect=KeyError("errback crashed")),
        ):
            self.b.chord_error_from_stack(callback, exc=ValueError("header failed"))

        stored = {c.args[0]: type(c.args[1]) for c in store_result.call_args_list}
        assert stored == {"body-id": KeyError, "after-id": KeyError}

    @pytest.mark.parametrize("failing", ["chord", "task"])
    async def test_a_chain_that_fails_again_returns_its_chord_part_again(self, failing):
        backend = self.app.backend
        member = signature("member", options={"task_id": "member-id", "chord": signature("outer"), "group_id": "gid"})
        errors = [ValueError("first"), ValueError("second")]

        part_return = Mock()
        with (
            patch.object(backend, "on_chord_part_return", part_return),
            patch.object(backend, "aon_chord_part_return", AsyncMock(side_effect=part_return)),
        ):
            for exc in errors:
                if failing == "chord":
                    callback = signature("body", options={"task_id": "body-id", "chain": [member]})
                    backend.chord_error_from_stack(callback, exc=exc)
                else:
                    await backend.amark_as_failure("fail-id", exc, request=Context(chain=[member], errbacks=[]))
                assert backend.get_result("member-id").args == exc.args

        assert [(c.args[0].id, c.args[2]) for c in part_return.call_args_list] == [
            ("member-id", errors[0]),
            ("member-id", errors[1]),
        ]

    @pytest.mark.parametrize("kind", ["task", "chain", "chain-group", "group"])
    def test_chord_error_from_stack_returns_the_parts_of_an_enclosing_chord(self, kind):
        backend = self.app.backend
        a, b, c = (signature(name, app=self.app) for name in "abc")
        callback = {
            "task": a,
            "chain": chain(a, b, app=self.app),
            "chain-group": chain(a, group([b, c], app=self.app), app=self.app),
            "group": group([a, chain(b, c, app=self.app)], app=self.app),
        }[kind]
        result = callback.freeze(group_id="gid", chord=signature("outer"), group_index=0)
        members = result.results if isinstance(result, GroupResult) else [result]

        with (
            patch.object(backend, "store_result"),
            patch.object(backend, "on_chord_part_return") as part_return,
            patch.object(self.app.control, "revoke"),
        ):
            backend.chord_error_from_stack(callback, exc=ValueError("header failed"))

        assert [c.args[0].id for c in part_return.call_args_list] == [member.id for member in members]

    @pytest.mark.parametrize("prefix", ["", "a"])
    async def test_mark_as_failure_fails_a_group_later_in_the_chain(self, prefix):
        step = group([chain(signature("a"), signature("b")), signature("c")], app=self.app)
        members = {result.id for result in step.freeze(group_id="gid", chord=signature("outer")).results}
        request = Context(chain=[dict(step)], errbacks=[])

        with (
            patch.object(self.b, f"{prefix}store_result") as store_result,
            patch.object(self.b, f"{prefix}on_chord_part_return") as part_return,
        ):
            failing = getattr(self.b, f"{prefix}mark_as_failure")("fail-id", ValueError("boom"), request=request)
            if prefix:
                await failing

        assert members <= {c.args[0] for c in store_result.call_args_list}
        assert {c.args[0].id for c in part_return.call_args_list} == members

    @pytest.mark.parametrize("prefix", ["", "a"])
    async def test_mark_as_failure_with_a_step_whose_chord_is_none(self, prefix):
        request = Context(chain=[{"task": "a", "options": {"task_id": "tid", "chord": None}}], errbacks=[])

        with (
            patch.object(self.b, f"{prefix}store_result") as store_result,
            patch.object(self.b, f"{prefix}on_chord_part_return") as part_return,
        ):
            failing = getattr(self.b, f"{prefix}mark_as_failure")("fail-id", ValueError("boom"), request=request)
            if prefix:
                await failing

        assert store_result.call_args.args[0] == "tid"
        part_return.assert_not_called()

    def test_exception_to_python_when_None(self):
        b = BaseBackend(app=self.app)
        assert b.exception_to_python(None) is None

    def test_not_an_exception_but_a_callable(self):
        x = {"exc_message": ("echo 1",), "exc_type": "system", "exc_module": "os"}

        with pytest.raises(
            SecurityError, match=re.escape(r"Expected an exception class, got os.system with payload ('echo 1',)")
        ):
            self.b.exception_to_python(x)

    def test_not_an_exception_but_another_object(self):
        x = {"exc_message": (), "exc_type": "object", "exc_module": "builtins"}

        with pytest.raises(
            SecurityError, match=re.escape(r"Expected an exception class, got builtins.object with payload ()")
        ):
            self.b.exception_to_python(x)

    def test_exception_to_python_when_attribute_exception(self):
        b = BaseBackend(app=self.app)
        test_exception = {
            "exc_type": "AttributeDoesNotExist",
            "exc_module": "celery",
            "exc_message": ["Raise Custom Message"],
        }

        result_exc = b.exception_to_python(test_exception)
        assert str(result_exc) == "Raise Custom Message"

    def test_exception_to_python_when_type_error(self):
        b = BaseBackend(app=self.app)
        celery.TestParamException = paramexception
        test_exception = {"exc_type": "TestParamException", "exc_module": "celery", "exc_message": []}

        result_exc = b.exception_to_python(test_exception)
        del celery.TestParamException
        assert str(result_exc) == "<class 'tests.unit.backends.test_base.paramexception'>([])"

    def test_wait_for__on_interval(self):
        self.patching("time.sleep")
        b = BaseBackend(app=self.app)
        b._get_task_meta_for = Mock()
        b._get_task_meta_for.return_value = {"status": states.PENDING}
        callback = Mock(name="callback")
        with pytest.raises(TimeoutError):
            b.wait_for(task_id="1", on_interval=callback, timeout=1)
        callback.assert_called_with()

        b._get_task_meta_for.return_value = {"status": states.SUCCESS}
        b.wait_for(task_id="1", timeout=None)

    def test_wait_for_raises_at_once_on_a_timeout_of_zero(self):
        sleep = self.patching("time.sleep")
        sleep.side_effect = AssertionError("slept despite a spent budget")
        b = BaseBackend(app=self.app)
        b._get_task_meta_for = Mock(return_value={"status": states.PENDING})

        with pytest.raises(TimeoutError):
            b.wait_for(task_id="1", timeout=0)

    def test_wait_for_does_not_sleep_past_the_deadline(self):
        sleep = self.patching("time.sleep")
        b = BaseBackend(app=self.app)
        b._get_task_meta_for = Mock(return_value={"status": states.PENDING})

        with pytest.raises(TimeoutError):
            b.wait_for(task_id="1", timeout=0.1, interval=10)

        # The poll itself counts against the deadline, so the nap is at most what is left.
        ((nap,),) = (c.args for c in sleep.call_args_list)
        assert 0 < nap <= 0.1

    def test_wait_for_counts_the_poll_against_the_timeout(self):
        clock = [0.0]
        self.patching("time.sleep")
        self.patching("time.monotonic", lambda: clock[0])
        b = BaseBackend(app=self.app)

        def slow_poll(task_id):
            clock[0] += 1.0
            return {"status": states.PENDING}

        b._get_task_meta_for = Mock(side_effect=slow_poll)

        with pytest.raises(TimeoutError):
            b.wait_for(task_id="1", timeout=2, interval=0.5)

        assert b._get_task_meta_for.call_count == 2

    def test_get_children(self):
        b = BaseBackend(app=self.app)
        b._get_task_meta_for = Mock()
        b._get_task_meta_for.return_value = {}
        assert b.get_children("id") is None
        b._get_task_meta_for.return_value = {"children": 3}
        assert b.get_children("id") == 3

    @pytest.mark.parametrize(
        "message,original_exc,expected_cause_behavior",
        [
            # With exception - should preserve original exception
            (
                "Dependency failed",
                ValueError("original error"),
                "has_cause",
            ),
            # Without exception (None) - should not have __cause__
            (
                "Dependency failed",
                None,
                "no_cause",
            ),
            # With non-exception - should not have __cause__
            (
                "Dependency failed",
                "not an exception",
                "no_cause",
            ),
        ],
        ids=(
            "with_exception",
            "without_exception",
            "with_non_exception",
        ),
    )
    def test_create_chord_error_with_cause(self, message, original_exc, expected_cause_behavior):
        """Test _create_chord_error_with_cause with various parameter combinations."""
        chord_error = _create_chord_error_with_cause(message, original_exc)

        # Verify basic ChordError properties
        assert isinstance(chord_error, ChordError)
        assert str(chord_error) == message

        # Verify __cause__ behavior based on test case
        if expected_cause_behavior == "has_cause":
            assert chord_error.__cause__ is original_exc
        elif expected_cause_behavior == "no_cause":
            assert not hasattr(chord_error, "__cause__") or chord_error.__cause__ is None

    @pytest.mark.parametrize(
        "task_id,errbacks,task_name,extra_kwargs,expected_attrs",
        [
            # Basic parameters test
            (
                "test-task-id",
                ["errback1", "errback2"],
                "test.task",
                {},
                {
                    "id": "test-task-id",
                    "errbacks": ["errback1", "errback2"],
                    "task": "test.task",
                    "delivery_info": {},
                },
            ),
            # Default parameters test
            (
                "test-task-id",
                None,
                None,
                {},
                {
                    "id": "test-task-id",
                    "errbacks": [],
                    "task": "unknown",
                    "delivery_info": {},
                },
            ),
            # Extra parameters test
            (
                "test-task-id",
                None,
                None,
                {"extra_param": "extra_value"},
                {
                    "id": "test-task-id",
                    "errbacks": [],
                    "task": "unknown",
                    "delivery_info": {},
                    "extra_param": "extra_value",
                },
            ),
        ],
        ids=(
            "basic_parameters",
            "default_parameters",
            "extra_parameters",
        ),
    )
    def test_create_fake_task_request(self, task_id, errbacks, task_name, extra_kwargs, expected_attrs):
        """Test _create_fake_task_request with various parameter combinations."""
        # Build call arguments
        args = [task_id]
        if errbacks is not None:
            args.append(errbacks)
        if task_name is not None:
            args.append(task_name)

        fake_request = _create_fake_task_request(*args, **extra_kwargs)

        # Verify all expected attributes
        for attr_name, expected_value in expected_attrs.items():
            assert getattr(fake_request, attr_name) == expected_value

    def _create_mock_callback(self, task_name="test.task", spec=None, **options):
        """Helper to create mock callbacks with common setup."""
        from collections.abc import Mapping

        # Create a mock that properly implements the
        # mapping protocol for PyPy env compatibility
        class MockCallback(Mock, Mapping):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._mapping_data = {}

            def __getitem__(self, key):
                return self._mapping_data[key]

            def __iter__(self):
                return iter(self._mapping_data)

            def __len__(self):
                return len(self._mapping_data)

            def keys(self):
                return self._mapping_data.keys()

            def items(self):
                return self._mapping_data.items()

        callback = MockCallback(spec=spec)
        callback.task = task_name
        callback.options = {"link_error": [], **options}

        return callback

    def _setup_task_backend(self, task_name, backend=None):
        """Helper to set up task with backend in app registry."""
        if backend is None:
            backend = Mock()
            backend.fail_from_current_stack = Mock(return_value="backend_result")

        self.app.tasks[task_name] = Mock()
        self.app.tasks[task_name].backend = backend
        return backend

    @pytest.mark.parametrize(
        "callback_type,task_name,expected_group_handler_called",
        [
            ("group", "test.group.task", True),
            ("regular", "test.task", False),
        ],
        ids=["group_callback", "regular_callback"],
    )
    def test_chord_error_from_stack_callback_dispatch(self, callback_type, task_name, expected_group_handler_called):
        """Test chord_error_from_stack dispatches to correct handler based on callback type."""
        backend = self.b

        # Create callback based on type
        spec = group if callback_type == "group" else None
        callback = self._create_mock_callback(task_name, spec=spec)

        # Setup backend resolution
        mock_backend = self._setup_task_backend(task_name)

        # Mock handlers
        backend._handle_group_chord_error = Mock(return_value="group_result")
        backend._call_task_errbacks = Mock()

        exc = ValueError("test exception")
        result = backend.chord_error_from_stack(callback, exc)

        if expected_group_handler_called:
            backend._handle_group_chord_error.assert_called_once_with(
                group_callback=callback, backend=mock_backend, exc=exc
            )
            assert result == "group_result"
        else:
            mock_backend.fail_from_current_stack.assert_called_once()

    def test_chord_error_from_stack_backend_fallback(self):
        """Test chord_error_from_stack falls back to self when task not found."""
        backend = self.b

        callback = self._create_mock_callback("nonexistent.task")

        # Ensure task doesn't exist
        if "nonexistent.task" in self.app.tasks:
            del self.app.tasks["nonexistent.task"]

        backend._call_task_errbacks = Mock()
        backend.fail_from_current_stack = Mock(return_value="self_result")

        _ = backend.chord_error_from_stack(callback, ValueError("test"))

        # Verify self was used as fallback backend
        backend.fail_from_current_stack.assert_called_once()

    def _create_mock_frozen_group(self, group_id="group-id", task_ids=None, task_names=None):
        """Helper to create mock frozen group with results."""
        if task_ids is None:
            task_ids = ["task-id-1"]
        if task_names is None:
            task_names = ["test.task"] * len(task_ids)

        results = []
        for task_id, task_name in zip(task_ids, task_names, strict=False):
            result = Mock()
            result.id = task_id
            result.task = task_name
            results.append(result)

        frozen_group = Mock(spec=GroupResult)
        frozen_group.results = results
        frozen_group.id = group_id
        frozen_group.revoke = Mock()
        return frozen_group

    def _setup_group_chord_error_test(self, exc=None, errbacks=None, task_ids=None, task_errbacks=None):
        """Common setup for group chord error tests."""
        if exc is None:
            exc = ValueError("test error")
        if errbacks is None:
            errbacks = []
        if task_ids is None:
            task_ids = ["task-id-1"]
        if task_errbacks is None:
            task_errbacks = [[] for _ in task_ids]

        backend = Mock()
        backend._call_task_errbacks = Mock()
        backend.fail_from_current_stack = Mock()
        backend.mark_as_failure = Mock()

        group_callback = Mock(spec=group)
        group_callback.options = {"link_error": errbacks}
        group_callback.tasks = [
            signature("test.task", options={"task_id": task_id, "link_error": task_eb})
            for task_id, task_eb in zip(task_ids, task_errbacks, strict=True)
        ]

        frozen_group = self._create_mock_frozen_group(task_ids=task_ids)
        group_callback.freeze.return_value = frozen_group

        return self.b, backend, group_callback, frozen_group, exc

    @pytest.mark.parametrize(
        "exception_setup,expected_exc_used",
        [
            ("with_cause", "original"),
            ("without_cause", "direct"),
        ],
        ids=["extracts_cause", "without_cause"],
    )
    def test_handle_group_chord_error_exception_handling(self, exception_setup, expected_exc_used):
        """Test _handle_group_chord_error handles exceptions with and without __cause__."""
        # Setup exceptions based on test case
        if exception_setup == "with_cause":
            original_exc = ValueError("original error")
            exc = ChordError("wrapped error")
            exc.__cause__ = original_exc
            expected_exc = original_exc
        else:
            exc = ValueError("direct error")
            expected_exc = exc

        b, backend, group_callback, frozen_group, _ = self._setup_group_chord_error_test(exc=exc)

        # Call the method
        _ = b._handle_group_chord_error(group_callback, backend, exc)

        # Verify correct exception was used
        backend.fail_from_current_stack.assert_called_with(
            "task-id-1", exc=expected_exc, callback=group_callback.tasks[0]
        )
        backend.mark_as_failure.assert_called_with("group-id", expected_exc)
        frozen_group.revoke.assert_called_once()

    def test_handle_group_chord_error_multiple_tasks(self):
        """Test _handle_group_chord_error handles multiple tasks in group."""
        task_ids = ["task-id-1", "task-id-2"]
        b, backend, group_callback, frozen_group, exc = self._setup_group_chord_error_test(task_ids=task_ids)

        # Call the method
        b._handle_group_chord_error(group_callback, backend, exc)

        # Verify group revocation and all tasks handled
        frozen_group.revoke.assert_called_once()
        assert backend.fail_from_current_stack.call_count == 2
        backend.fail_from_current_stack.assert_any_call("task-id-1", exc=exc, callback=group_callback.tasks[0])
        backend.fail_from_current_stack.assert_any_call("task-id-2", exc=exc, callback=group_callback.tasks[1])

    def test_handle_group_chord_error_with_errbacks(self):
        """Test _handle_group_chord_error calls error callbacks for each task."""
        errbacks = ["errback1", "errback2"]
        b, backend, group_callback, frozen_group, exc = self._setup_group_chord_error_test(errbacks=errbacks)

        # Call the method
        b._handle_group_chord_error(group_callback, backend, exc)

        # Verify error callbacks were called
        backend._call_task_errbacks.assert_called_once()
        call_args = backend._call_task_errbacks.call_args
        fake_request = call_args[0][0]

        # Verify fake request was created correctly
        assert fake_request.id == "task-id-1"
        assert fake_request.errbacks == errbacks
        assert fake_request.task == "test.task"

    def test_handle_group_chord_error_with_a_single_signature_errback(self):
        errback = signature("errb", app=self.app)
        b, backend, group_callback, _, exc = self._setup_group_chord_error_test(errbacks=errback)

        b._handle_group_chord_error(group_callback, backend, exc)

        fake_request = backend._call_task_errbacks.call_args[0][0]
        assert fake_request.errbacks == [errback]

    def test_handle_group_chord_error_calls_errbacks_of_each_task(self):
        b, backend, group_callback, frozen_group, exc = self._setup_group_chord_error_test(
            errbacks=["group-eb", "shared-eb"],
            task_ids=["task-id-1", "task-id-2"],
            task_errbacks=[["own-eb", "shared-eb"], []],
        )

        b._handle_group_chord_error(group_callback, backend, exc)

        errbacks = {c[0][0].id: c[0][0].errbacks for c in backend._call_task_errbacks.call_args_list}
        assert errbacks == {
            "task-id-1": ["own-eb", "shared-eb", "group-eb"],
            "task-id-2": ["group-eb", "shared-eb"],
        }

    def test_handle_group_chord_error_errbacks_given_as_a_signature(self):
        b, backend, group_callback, frozen_group, exc = self._setup_group_chord_error_test(
            errbacks=signature("group.eb"),
            task_ids=["task-id-1", "task-id-2"],
            task_errbacks=[signature("own.eb"), []],
        )

        b._handle_group_chord_error(group_callback, backend, exc)

        errbacks = {c[0][0].id: c[0][0].errbacks for c in backend._call_task_errbacks.call_args_list}
        assert errbacks == {
            "task-id-1": [signature("own.eb"), signature("group.eb")],
            "task-id-2": [signature("group.eb")],
        }

    def test_handle_group_chord_error_calls_errbacks_of_chord_in_group(self):
        eb, own = signature("eb"), signature("own")
        group_callback = group(
            chord([signature("header")], signature("body", link_error=[eb])),
            chord(
                [signature("header")],
                group(signature("body", link_error=[own, eb]), signature("body", link_error=[eb])),
            ).set(link_error=[signature("chord.eb")]),
            chord([signature("header")], chord([signature("header")], signature("body", link_error=[eb]))),
            signature("task", link_error=[eb]),
            app=self.app,
        )
        backend = Mock()

        with patch.object(GroupResult, "revoke"):
            self.b._handle_group_chord_error(group_callback, backend, ValueError())

        calls = [c[0][0] for c in backend._call_task_errbacks.call_args_list]
        member, group_member, chord_member, task = group_callback.tasks
        assert [request.id for request in calls] == [
            member.body.id,
            group_member.body.id,
            chord_member.body.body.id,
            task.id,
        ]
        assert [request.errbacks for request in calls] == [[eb], [signature("chord.eb"), own, eb], [eb], [eb]]

    def test_handle_group_chord_error_chord_without_body_in_group(self):
        b, backend, group_callback, frozen_group, exc = self._setup_group_chord_error_test(
            task_ids=["task-id-1", "task-id-2"],
        )
        group_callback.tasks = [
            chord([signature("header")]),
            signature("task", task_id="task-id-2", link_error=["own-eb"]),
        ]

        b._handle_group_chord_error(group_callback, backend, exc)

        errbacks = {c[0][0].id: c[0][0].errbacks for c in backend._call_task_errbacks.call_args_list}
        assert errbacks == {"task-id-1": [], "task-id-2": ["own-eb"]}

    def test_handle_group_chord_error_cleanup_exception_handling(self):
        """Test _handle_group_chord_error handles cleanup exceptions gracefully."""
        b = self.b
        backend = Mock()

        exc = ValueError("test error")

        # Mock group callback that raises exception during freeze
        group_callback = Mock(spec=group)
        group_callback.freeze.side_effect = RuntimeError("freeze failed")

        # Mock fallback behavior
        backend.fail_from_current_stack = Mock(return_value="fallback_result")

        # Should not raise exception, but return fallback result
        result = b._handle_group_chord_error(group_callback, backend, exc)

        # Verify fallback was called - the method returns an ExceptionInfo when cleanup fails
        # and falls back to single task handling
        assert result is not None  # Method returns ExceptionInfo from fail_from_current_stack

    def test_handle_group_chord__exceptions_paths(self, caplog):
        """Test _handle_group_chord handles exceptions in various paths."""
        backend = Mock()

        # Mock group callback
        group_callback = Mock(spec=group)
        group_callback.options = {"link_error": []}
        group_callback.tasks = [
            signature("test.task", options={"task_id": task_id}) for task_id in ("task-id-1", "task-id-2")
        ]

        # Mock frozen group with multiple results
        mock_result1 = Mock()
        mock_result1.id = "task-id-1"
        mock_result2 = Mock()
        mock_result2.id = "task-id-2"

        frozen_group = Mock(spec=GroupResult)
        frozen_group.results = [mock_result1, mock_result2]
        frozen_group.revoke = Mock()

        group_callback.freeze.return_value = frozen_group

        # Test exception during fail_from_current_stack
        backend._call_task_errbacks.side_effect = RuntimeError("fail on _call_task_errbacks")

        backend.fail_from_current_stack.side_effect = RuntimeError("fail on fail_from_current_stack")

        _ = self.b._handle_group_chord_error(group_callback, backend, ValueError("test error"))

        assert "Failed to handle chord error for task" in caplog.text


class test_KeyValueStoreBackend:
    def setup_method(self):
        self.b = KVBackend(app=self.app)

    @pytest.mark.parametrize(
        ("mark", "outcome", "state"),
        [("mark_as_done", 42, states.SUCCESS), ("mark_as_failure", KeyError("foo"), states.FAILURE)],
    )
    def test_the_outcome_of_a_header_task_with_ignore_result_is_stored_for_the_body(self, mark, outcome, state):
        assert not self.b.implements_incr
        header_task, other_task = (
            Context(id=uuid(), group=gid, chord=chord_body, ignore_result=True)
            for gid, chord_body in ((uuid(), {"task": "body"}), (None, None))
        )

        for request in header_task, other_task:
            getattr(self.b, mark)(request.id, outcome, request=request, store_result=False)

        meta = self.b.get_task_meta(header_task.id)
        assert meta["status"] == state
        assert repr(meta["result"]) == repr(outcome)
        assert self.b.get_state(other_task.id) == states.PENDING

    def test_get_store_delete_result(self):
        tid = uuid()
        self.b.mark_as_done(tid, "Hello world")
        assert self.b.get_result(tid) == "Hello world"
        assert self.b.get_state(tid) == states.SUCCESS
        self.b.forget(tid)
        assert self.b.get_state(tid) == states.PENDING

    @pytest.mark.parametrize("exc", [BaseException("boom"), asyncio.CancelledError("stopped")])
    def test_a_base_exception_failure_is_stored_with_json(self, exc):
        b = KVBackend(app=self.app, serializer="json")
        tid = uuid()

        b.mark_as_failure(tid, exc)

        result = self.app.AsyncResult(tid, backend=b)
        assert result.state == states.FAILURE
        assert type(result.result) is type(exc)
        assert result.result.args == exc.args

    @pytest.mark.parametrize("serializer", ["json", "pickle", "yaml"])
    def test_store_result_parent_id(self, serializer):
        self.app.conf.accept_content = ("json", serializer)
        self.b = KVBackend(app=self.app, serializer=serializer)
        tid = uuid()
        pid = uuid()
        state = "SUCCESS"
        result = 10
        request = Context(parent_id=pid)
        self.b.store_result(
            tid,
            state=state,
            result=result,
            request=request,
        )
        stored_meta = self.b.decode(self.b.get(self.b.get_key_for_task(tid)))
        assert stored_meta["parent_id"] == request.parent_id

    def test_store_result_group_id(self):
        tid = uuid()
        state = "SUCCESS"
        result = 10
        request = Context(group="gid", children=[])
        self.b.store_result(
            tid,
            state=state,
            result=result,
            request=request,
        )
        stored_meta = self.b.decode(self.b.get(self.b.get_key_for_task(tid)))
        assert stored_meta["group_id"] == request.group

    def test_store_result_race_second_write_should_ignore_if_previous_success(self):
        tid = uuid()
        state = "SUCCESS"
        result = 10
        request = Context(group="gid", children=[])
        self.b.store_result(
            tid,
            state=state,
            result=result,
            request=request,
        )
        self.b.store_result(
            tid,
            state=states.FAILURE,
            result=result,
            request=request,
        )
        stored_meta = self.b.decode(self.b.get(self.b.get_key_for_task(tid)))
        assert stored_meta["status"] == states.SUCCESS

    def test_a_revoke_arriving_after_the_failure_leaves_it_alone(self):
        tid = uuid()
        request = Context(group="gid", children=[])
        self.b.store_result(tid, state=states.FAILURE, result=KeyError("boom"), request=request)

        self.b.mark_as_revoked(tid, reason="revoked", request=request)

        stored_meta = self.b.decode(self.b.get(self.b.get_key_for_task(tid)))
        assert stored_meta["status"] == states.FAILURE

    def test_a_revoke_is_stored_when_the_task_has_not_finished(self):
        tid = uuid()
        request = Context(group="gid", children=[])
        self.b.store_result(tid, state=states.STARTED, result=None, request=request)

        self.b.mark_as_revoked(tid, reason="revoked", request=request)

        stored_meta = self.b.decode(self.b.get(self.b.get_key_for_task(tid)))
        assert stored_meta["status"] == states.REVOKED

    def test_get_key_for_task_none_task_id(self):
        with pytest.raises(ValueError):
            self.b.get_key_for_task(None)

    def test_get_key_for_group_none_group_id(self):
        with pytest.raises(ValueError):
            self.b.get_key_for_task(None)

    def test_get_key_for_chord_none_group_id(self):
        with pytest.raises(ValueError):
            self.b.get_key_for_group(None)

    @pytest.mark.parametrize("get_key", ["get_key_for_task", "get_key_for_group", "get_key_for_chord"])
    def test_get_key_for_uuid_id(self, get_key):
        # A native UUID reaches the backend from any serializer that decodes
        # them; ensure_bytes passes it through unchanged and the bytes.join()
        # below then raises TypeError (upstream 6e0d68308).
        ident = UUID(uuid())
        assert getattr(self.b, get_key)(ident) == getattr(self.b, get_key)(str(ident))

    def test_strip_prefix(self):
        x = self.b.get_key_for_task("x1b34")
        assert self.b._strip_prefix(x) == "x1b34"
        assert self.b._strip_prefix("x1b34") == "x1b34"

    def test_global_keyprefix(self):
        global_keyprefix = "test_global_keyprefix"
        app = copy.deepcopy(self.app)
        app.conf.get("result_backend_transport_options", {}).update({"global_keyprefix": global_keyprefix})
        b = KVBackend(app=app)
        tid = uuid()
        assert bytes_to_str(b.get_key_for_task(tid)) == f"{global_keyprefix}_celery-task-meta-{tid}"
        assert bytes_to_str(b.get_key_for_group(tid)) == f"{global_keyprefix}_celery-taskset-meta-{tid}"
        assert bytes_to_str(b.get_key_for_chord(tid)) == f"{global_keyprefix}_chord-unlock-{tid}"

        global_keyprefix = "test_global_keyprefix_"
        app = copy.deepcopy(self.app)
        app.conf.get("result_backend_transport_options", {}).update({"global_keyprefix": global_keyprefix})
        b = KVBackend(app=app)
        tid = uuid()
        assert bytes_to_str(b.get_key_for_task(tid)) == f"{global_keyprefix}celery-task-meta-{tid}"
        assert bytes_to_str(b.get_key_for_group(tid)) == f"{global_keyprefix}celery-taskset-meta-{tid}"
        assert bytes_to_str(b.get_key_for_chord(tid)) == f"{global_keyprefix}chord-unlock-{tid}"

        global_keyprefix = "test_global_keyprefix:"
        app = copy.deepcopy(self.app)
        app.conf.get("result_backend_transport_options", {}).update({"global_keyprefix": global_keyprefix})
        b = KVBackend(app=app)
        tid = uuid()
        assert bytes_to_str(b.get_key_for_task(tid)) == f"{global_keyprefix}celery-task-meta-{tid}"
        assert bytes_to_str(b.get_key_for_group(tid)) == f"{global_keyprefix}celery-taskset-meta-{tid}"
        assert bytes_to_str(b.get_key_for_chord(tid)) == f"{global_keyprefix}chord-unlock-{tid}"

    def test_global_keyprefix_missing(self):
        tid = uuid()
        assert bytes_to_str(self.b.get_key_for_task(tid)) == f"celery-task-meta-{tid}"
        assert bytes_to_str(self.b.get_key_for_group(tid)) == f"celery-taskset-meta-{tid}"
        assert bytes_to_str(self.b.get_key_for_chord(tid)) == f"chord-unlock-{tid}"

    def test_get_many(self):
        for is_dict in True, False:
            self.b.mget_returns_dict = is_dict
            ids = {uuid(): i for i in range(10)}
            for id, i in ids.items():
                self.b.mark_as_done(id, i)
            it = self.b.get_many(list(ids), interval=0.01)
            for i, (got_id, got_state) in enumerate(it):
                assert got_state["result"] == ids[got_id]
            assert i == 9
            assert list(self.b.get_many(list(ids), interval=0.01))

            self.b._cache.clear()
            callback = Mock(name="callback")
            it = self.b.get_many(list(ids), on_message=callback, interval=0.05)
            for i, (got_id, got_state) in enumerate(it):
                assert got_state["result"] == ids[got_id]
            assert i == 9
            assert list(self.b.get_many(list(ids), interval=0.01))
            callback.assert_has_calls([call(ANY) for id in ids])

    def test_get_many_times_out(self):
        tasks = [uuid() for _ in range(4)]
        self.b._cache[tasks[1]] = {"status": "PENDING"}
        with pytest.raises(self.b.TimeoutError):
            list(self.b.get_many(tasks, timeout=0.01, interval=0.01))

    def test_get_many_raises_at_once_on_a_timeout_of_zero(self):
        sleep = self.patching("time.sleep")
        sleep.side_effect = AssertionError("slept despite a spent budget")

        with pytest.raises(self.b.TimeoutError):
            list(self.b.get_many([uuid() for _ in range(2)], timeout=0, interval=0.01))

    def test_get_many_returns_every_ready_result_on_a_spent_budget(self):
        self.patching("time.monotonic", lambda: 0.0)
        ids = {uuid(): i for i in range(3)}

        def results_arrive():
            for task_id, i in ids.items():
                self.b.mark_as_done(task_id, i)

        assert len(list(self.b.get_many(list(ids), timeout=0.01, interval=0.01, on_interval=results_arrive))) == 3

    def test_get_many_does_not_sleep_past_the_deadline(self):
        sleep = self.patching("time.sleep")

        with pytest.raises(self.b.TimeoutError):
            list(self.b.get_many([uuid()], timeout=0.1, interval=10))

        # The backend request counts against the deadline, so the nap is at most what is left.
        ((nap,),) = (c.args for c in sleep.call_args_list)
        assert 0 < nap <= 0.1

    def test_get_many_counts_the_backend_request_against_the_timeout(self):
        clock = [0.0]
        self.patching("time.sleep")
        self.patching("time.monotonic", lambda: clock[0])
        mget = self.b.mget

        def slow_mget(keys):
            clock[0] += 1.0
            return mget(keys)

        with patch.object(self.b, "mget", side_effect=slow_mget) as polls, pytest.raises(self.b.TimeoutError):
            list(self.b.get_many([uuid()], timeout=2, interval=0.5))

        assert polls.call_count == 2

    def test_get_many_counts_a_slow_on_interval_against_the_timeout(self):
        clock = [0.0]
        sleep = self.patching("time.sleep")
        self.patching("time.monotonic", lambda: clock[0])

        def slow_callback():
            clock[0] += 5.0

        with pytest.raises(self.b.TimeoutError):
            list(self.b.get_many([uuid()], timeout=2, interval=0.5, on_interval=slow_callback))

        sleep.assert_not_called()

    def test_get_many_does_not_sleep_after_the_last_iteration(self):
        sleep = self.patching("time.sleep")

        assert list(self.b.get_many([uuid()], interval=10, max_iterations=1)) == []

        sleep.assert_not_called()

    def test_get_many_passes_ready_states(self):
        tasks_length = 10
        ready_states = frozenset({states.SUCCESS})

        self.b._cache.clear()
        ids = {uuid(): i for i in range(tasks_length)}
        for id, i in ids.items():
            if i % 2 == 0:
                self.b.mark_as_done(id, i)
            else:
                self.b.mark_as_failure(id, Exception())

        it = self.b.get_many(list(ids), interval=0.01, max_iterations=1, READY_STATES=ready_states)
        it_list = list(it)

        assert all(got_state["status"] in ready_states for (got_id, got_state) in it_list)
        assert len(it_list) == tasks_length / 2

    def test_chord_part_return_no_gid(self):
        self.b.implements_incr = True
        task = Mock()
        state = "SUCCESS"
        result = 10
        task.request.group = None
        self.b.get_key_for_chord = Mock()
        self.b.get_key_for_chord.side_effect = AssertionError(
            "should not get here",
        )
        assert self.b.on_chord_part_return(task.request, state, result) is None

    @patch("celery.backends.base.GroupResult")
    @patch("celery.backends.base.maybe_signature")
    def test_chord_part_return_restore_raises(self, maybe_signature, GroupResult):
        self.b.implements_incr = True
        GroupResult.restore.side_effect = KeyError()
        self.b.chord_error_from_stack = Mock()
        callback = Mock(name="callback")
        request = Context(id=uuid(), group="gid", chord={})
        maybe_signature.return_value = callback
        self.b.on_chord_part_return(request, states.SUCCESS, 10)
        self.b.chord_error_from_stack.assert_called_with(
            callback,
            ANY,
        )

    @patch("celery.backends.base.GroupResult")
    @patch("celery.backends.base.maybe_signature")
    def test_chord_part_return_restore_empty(self, maybe_signature, GroupResult):
        self.b.implements_incr = True
        GroupResult.restore.return_value = None
        self.b.chord_error_from_stack = Mock()
        callback = Mock(name="callback")
        request = Context(id=uuid(), group="gid", chord={})
        maybe_signature.return_value = callback
        self.b.on_chord_part_return(request, states.SUCCESS, 10)
        self.b.chord_error_from_stack.assert_called_with(
            callback,
            ANY,
        )

    def test_filter_ready(self):
        self.b.decode_result = Mock()
        self.b.decode_result.side_effect = pass1
        assert (
            len(
                list(
                    self.b._filter_ready(
                        [
                            (1, {"status": states.RETRY}),
                            (2, {"status": states.FAILURE}),
                            (3, {"status": states.SUCCESS}),
                        ]
                    )
                )
            )
            == 2
        )

    @contextmanager
    def _chord_part_context(self, b):

        @self.app.task(shared=False)
        def callback(result):
            pass

        b.implements_incr = True
        b.client = Mock()
        with patch("celery.backends.base.GroupResult") as GR:
            deps = GR.restore.return_value = Mock(name="DEPS")
            deps.results = [self.app.AsyncResult(uuid()) for _ in range(10)]
            b.incr = Mock()
            b.incr.return_value = 10
            b.expire = Mock()
            cb = callback.s()
            cb.freeze()
            task = Mock()
            task.request = Context(id=uuid(), group="grid", chord=cb)
            callback.backend = b
            callback.backend.fail_from_current_stack = Mock()
            yield task, deps, cb

    def test_chord_part_return_timeout(self):
        with self._chord_part_context(self.b) as (task, deps, _):
            try:
                self.app.conf.result_chord_join_timeout += 1.0
                self.b.on_chord_part_return(task.request, "SUCCESS", 10)
            finally:
                self.app.conf.result_chord_join_timeout -= 1.0

            self.b.expire.assert_not_called()
            deps.delete.assert_called_with()
            deps.join_native.assert_called_with(propagate=True, timeout=4.0)

    def test_chord_part_return_propagate_set(self):
        with self._chord_part_context(self.b) as (task, deps, _):
            self.b.on_chord_part_return(task.request, "SUCCESS", 10)
            self.b.expire.assert_not_called()
            deps.delete.assert_called_with()
            deps.join_native.assert_called_with(propagate=True, timeout=3.0)

    def test_chord_part_return_propagate_default(self):
        with self._chord_part_context(self.b) as (task, deps, _):
            self.b.on_chord_part_return(task.request, "SUCCESS", 10)
            self.b.expire.assert_not_called()
            deps.delete.assert_called_with()
            deps.join_native.assert_called_with(propagate=True, timeout=3.0)

    def test_chord_part_return_join_raises_internal(self):
        with self._chord_part_context(self.b) as (task, deps, callback):
            deps._failed_join_report = lambda: iter([])
            deps.join_native.side_effect = cause = KeyError("foo")
            self.b.on_chord_part_return(task.request, "SUCCESS", 10)
            exc = self.b.fail_from_current_stack.call_args.kwargs["exc"]
            assert type(exc) is ChordError
            assert str(exc) == "KeyError('foo')"
            assert exc.__cause__ is cause

    def test_chord_part_return_join_raises_task(self):
        b = KVBackend(serializer="pickle", app=self.app)
        with self._chord_part_context(b) as (task, deps, callback):
            deps._failed_join_report = lambda: iter(
                [
                    self.app.AsyncResult("culprit"),
                ]
            )
            deps.join_native.side_effect = cause = KeyError("foo")
            b.on_chord_part_return(task.request, "SUCCESS", 10)
            exc = b.fail_from_current_stack.call_args.kwargs["exc"]
            assert type(exc) is ChordError
            assert str(exc) == "Dependency culprit raised KeyError('foo')"
            assert exc.__cause__ is cause

    def test_restore_group_from_json(self):
        b = KVBackend(serializer="json", app=self.app)
        g = self.app.GroupResult(
            "group_id",
            [self.app.AsyncResult("a"), self.app.AsyncResult("b")],
        )
        b._save_group(g.id, g)
        g2 = b._restore_group(g.id)["result"]
        assert g2 == g

    def test_restore_group_from_pickle(self):
        b = KVBackend(serializer="pickle", app=self.app)
        g = self.app.GroupResult(
            "group_id",
            [self.app.AsyncResult("a"), self.app.AsyncResult("b")],
        )
        b._save_group(g.id, g)
        g2 = b._restore_group(g.id)["result"]
        assert g2 == g

    def test_chord_apply_fallback(self):
        self.b.implements_incr = False
        self.b.fallback_chord_unlock = Mock()
        header_result_args = (
            "group_id",
            [self.app.AsyncResult(x) for x in range(3)],
        )
        self.b.apply_chord(
            header_result_args,
            "body",
            foo=1,
        )
        self.b.fallback_chord_unlock.assert_called_with(
            self.app.GroupResult(*header_result_args),
            "body",
            foo=1,
        )

    def test_get_missing_meta(self):
        assert self.b.get_result("xxx-missing") is None
        assert self.b.get_state("xxx-missing") == states.PENDING

    def test_save_restore_delete_group(self):
        tid = uuid()
        tsr = self.app.GroupResult(
            tid,
            [self.app.AsyncResult(uuid()) for _ in range(10)],
        )
        self.b.save_group(tid, tsr)
        self.b.restore_group(tid)
        assert self.b.restore_group(tid) == tsr
        self.b.delete_group(tid)
        assert self.b.restore_group(tid) is None

    def test_restore_missing_group(self):
        assert self.b.restore_group("xxx-nonexistant") is None

    def test_task_result_exists_missing(self):
        assert self.b.task_result_exists("xxx-nonexistant") is False

    @pytest.mark.parametrize(
        "store",
        [
            lambda b, tid: b.mark_as_done(tid, "result"),
            lambda b, tid: b.mark_as_failure(tid, RuntimeError("failed"), traceback="tb"),
            lambda b, tid: b.mark_as_retry(tid, RuntimeError("retry"), traceback="tb"),
        ],
        ids=["done", "failure", "retry"],
    )
    def test_task_result_exists_after_store(self, store):
        tid = uuid()
        store(self.b, tid)
        assert self.b.task_result_exists(tid) is True

    def test_task_result_exists_after_forget(self):
        tid = uuid()
        self.b.mark_as_done(tid, "result")
        assert self.b.task_result_exists(tid) is True
        self.b.forget(tid)
        assert self.b.task_result_exists(tid) is False

    async def test_atask_result_exists(self):
        # A key-value store only overrides the sync half, so the async twin
        # reaches it through the base sync_to_async wrapper.
        tid = uuid()
        assert await self.b.atask_result_exists(tid) is False
        self.b.mark_as_done(tid, "result")
        assert await self.b.atask_result_exists(tid) is True


class test_KeyValueStoreBackend_interface:
    def test_get(self):
        with pytest.raises(NotImplementedError):
            KeyValueStoreBackend(self.app).get("a")

    def test_set(self):
        with pytest.raises(NotImplementedError):
            KeyValueStoreBackend(self.app)._set_with_state("a", 1, states.SUCCESS)

    def test_incr(self):
        with pytest.raises(NotImplementedError):
            KeyValueStoreBackend(self.app).incr("a")

    def test_cleanup(self):
        assert not KeyValueStoreBackend(self.app).cleanup()

    def test_delete(self):
        with pytest.raises(NotImplementedError):
            KeyValueStoreBackend(self.app).delete("a")

    def test_mget(self):
        with pytest.raises(NotImplementedError):
            KeyValueStoreBackend(self.app).mget(["a"])

    def test_forget(self):
        with pytest.raises(NotImplementedError):
            KeyValueStoreBackend(self.app).forget("a")


class test_DisabledBackend:
    def test_store_result(self):
        DisabledBackend(self.app).store_result()

    async def test_astore_result(self):
        assert await DisabledBackend(self.app).astore_result("id", 42, states.SUCCESS) is None

    def test_is_disabled(self):
        with pytest.raises(NotImplementedError):
            DisabledBackend(self.app).get_state("foo")

    def test_mark_as_failure_with_a_plain_chain(self):
        request = Context(chain=[signature("after", options={"task_id": "after-id"})], errbacks=[])

        DisabledBackend(self.app).mark_as_failure("fail-id", ValueError("boom"), request=request)

    async def test_amark_as_failure_with_a_plain_chain(self):
        request = Context(chain=[signature("after", options={"task_id": "after-id"})], errbacks=[])

        await DisabledBackend(self.app).amark_as_failure("fail-id", ValueError("boom"), request=request)

    @pytest.mark.celery(result_backend="disabled")
    def test_state_and_exists_report_no_backend(self):
        result = self.app.AsyncResult(uuid())
        with pytest.raises(NotImplementedError):
            result.state
        with pytest.raises(NotImplementedError):
            result.exists()

    @pytest.mark.celery(result_backend="disabled")
    async def test_aexists_reports_no_backend(self):
        result = self.app.AsyncResult(uuid())
        with pytest.raises(NotImplementedError):
            await result.aexists()

    @pytest.mark.celery(result_backend="disabled")
    def test_sync_tracer_reports_success(self):
        assert isinstance(self.app.backend, DisabledBackend)

        @self.app.task(shared=False)
        def add_without_backend(x, y):
            return x + y

        on_success = Mock()
        signals.task_success.connect(on_success)
        try:
            tracer = build_tracer(add_without_backend.name, add_without_backend, app=self.app, eager=False)
            traced = tracer(uuid(), (2, 3), {})
        finally:
            signals.task_success.receivers[:] = []
        assert traced.info is None
        assert traced.retval == 5
        assert on_success.call_args.kwargs["result"] == 5

    @pytest.mark.celery(result_backend="disabled")
    async def test_async_tracer_reports_success(self):
        assert isinstance(self.app.backend, DisabledBackend)

        @self.app.task(shared=False)
        async def aadd_without_backend(x, y):
            return x + y

        on_success = Mock()
        signals.task_success.connect(on_success)
        try:
            tracer = build_async_tracer(aadd_without_backend.name, aadd_without_backend, app=self.app, eager=False)
            traced = await tracer(uuid(), (2, 3), {})
        finally:
            signals.task_success.receivers[:] = []
        assert traced.info is None
        assert traced.retval == 5
        assert on_success.call_args.kwargs["result"] == 5

    def test_as_uri(self):
        assert DisabledBackend(self.app).as_uri() == "disabled://"

    @pytest.mark.celery(result_backend="disabled")
    def test_chord_raises_error(self):
        with pytest.raises(NotImplementedError):
            chord(self.add.s(i, i) for i in range(10))(self.add.s([2]))

    @pytest.mark.celery(result_backend="disabled")
    def test_chain_with_chord_raises_error(self):
        with pytest.raises(NotImplementedError):
            (self.add.s(2, 2) | group(self.add.s(2, 2), self.add.s(5, 6)) | self.add.s()).delay()


class test_as_uri:
    def setup_method(self):
        self.b = BaseBackend(app=self.app, url="sch://uuuu:pwpw@hostname.dom")

    def test_as_uri_include_password(self):
        assert self.b.as_uri(True) == self.b.url

    def test_as_uri_exclude_password(self):
        assert self.b.as_uri() == "sch://uuuu:**@hostname.dom/"


class test_backend_retries:
    def test_should_retry_exception(self):
        assert not BaseBackend(app=self.app).exception_safe_to_retry(Exception("test"))

    def test_get_failed_never_retries(self):
        self.app.conf.result_backend_always_retry, prev = False, self.app.conf.result_backend_always_retry

        expected_exc = Exception("failed")
        try:
            b = BaseBackend(app=self.app)
            b.exception_safe_to_retry = lambda exc: True
            b._sleep = Mock()
            b._get_task_meta_for = Mock()
            b._get_task_meta_for.side_effect = [expected_exc, {"status": states.SUCCESS, "result": 42}]
            try:
                b.get_task_meta(sentinel.task_id)
                raise AssertionError()
            except Exception as exc:
                assert b._sleep.call_count == 0
                assert exc == expected_exc
        finally:
            self.app.conf.result_backend_always_retry = prev

    def test_get_with_retries(self):
        self.app.conf.result_backend_always_retry, prev = True, self.app.conf.result_backend_always_retry

        try:
            b = BaseBackend(app=self.app)
            b.exception_safe_to_retry = lambda exc: True
            b._sleep = Mock()
            b._get_task_meta_for = Mock()
            b._get_task_meta_for.side_effect = [Exception("failed"), {"status": states.SUCCESS, "result": 42}]
            res = b.get_task_meta(sentinel.task_id)
            assert res == {"status": states.SUCCESS, "result": 42}
            assert b._sleep.call_count == 1
        finally:
            self.app.conf.result_backend_always_retry = prev

    def test_get_reaching_max_retries(self):
        self.app.conf.result_backend_always_retry, prev = True, self.app.conf.result_backend_always_retry
        self.app.conf.result_backend_max_retries, prev_max_retries = 0, self.app.conf.result_backend_max_retries

        try:
            b = BaseBackend(app=self.app)
            b.exception_safe_to_retry = lambda exc: True
            b._sleep = Mock()
            b._get_task_meta_for = Mock()
            b._get_task_meta_for.side_effect = [Exception("failed"), {"status": states.SUCCESS, "result": 42}]
            try:
                b.get_task_meta(sentinel.task_id)
                raise AssertionError()
            except BackendGetMetaError:
                assert b._sleep.call_count == 0
        finally:
            self.app.conf.result_backend_always_retry = prev
            self.app.conf.result_backend_max_retries = prev_max_retries

    def test_get_unsafe_exception(self):
        self.app.conf.result_backend_always_retry, prev = True, self.app.conf.result_backend_always_retry

        expected_exc = Exception("failed")
        try:
            b = BaseBackend(app=self.app)
            b._sleep = Mock()
            b._get_task_meta_for = Mock()
            b._get_task_meta_for.side_effect = [expected_exc, {"status": states.SUCCESS, "result": 42}]
            try:
                b.get_task_meta(sentinel.task_id)
                raise AssertionError()
            except Exception as exc:
                assert b._sleep.call_count == 0
                assert exc == expected_exc
        finally:
            self.app.conf.result_backend_always_retry = prev

    def test_store_result_never_retries(self):
        self.app.conf.result_backend_always_retry, prev = False, self.app.conf.result_backend_always_retry

        expected_exc = Exception("failed")
        try:
            b = BaseBackend(app=self.app)
            b.exception_safe_to_retry = lambda exc: True
            b._sleep = Mock()
            b._get_task_meta_for = Mock()
            b._get_task_meta_for.return_value = {
                "status": states.RETRY,
                "result": {
                    "exc_type": "Exception",
                    "exc_message": ["failed"],
                    "exc_module": "builtins",
                },
            }
            b._store_result = Mock()
            b._store_result.side_effect = [expected_exc, 42]
            try:
                b.store_result(sentinel.task_id, 42, states.SUCCESS)
            except Exception as exc:
                assert b._sleep.call_count == 0
                assert exc == expected_exc
        finally:
            self.app.conf.result_backend_always_retry = prev

    def test_store_result_with_retries(self):
        self.app.conf.result_backend_always_retry, prev = True, self.app.conf.result_backend_always_retry

        try:
            b = BaseBackend(app=self.app)
            b.exception_safe_to_retry = lambda exc: True
            b._sleep = Mock()
            b._get_task_meta_for = Mock()
            b._get_task_meta_for.return_value = {
                "status": states.RETRY,
                "result": {
                    "exc_type": "Exception",
                    "exc_message": ["failed"],
                    "exc_module": "builtins",
                },
            }
            b._store_result = Mock()
            b._store_result.side_effect = [Exception("failed"), 42]
            res = b.store_result(sentinel.task_id, 42, states.SUCCESS)
            assert res == 42
            assert b._sleep.call_count == 1
        finally:
            self.app.conf.result_backend_always_retry = prev

    def test_store_result_reaching_max_retries(self):
        self.app.conf.result_backend_always_retry, prev = True, self.app.conf.result_backend_always_retry
        self.app.conf.result_backend_max_retries, prev_max_retries = 0, self.app.conf.result_backend_max_retries

        try:
            b = BaseBackend(app=self.app)
            b.exception_safe_to_retry = lambda exc: True
            b._sleep = Mock()
            b._get_task_meta_for = Mock()
            b._get_task_meta_for.return_value = {
                "status": states.RETRY,
                "result": {
                    "exc_type": "Exception",
                    "exc_message": ["failed"],
                    "exc_module": "builtins",
                },
            }
            b._store_result = Mock()
            b._store_result.side_effect = [Exception("failed"), 42]
            try:
                b.store_result(sentinel.task_id, 42, states.SUCCESS)
                raise AssertionError()
            except BackendStoreError:
                assert b._sleep.call_count == 0
        finally:
            self.app.conf.result_backend_always_retry = prev
            self.app.conf.result_backend_max_retries = prev_max_retries

    def test_store_result_waits_out_an_outage_while_the_tracer_asks(self):
        b = BaseBackend(app=self.app)
        b.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        b._sleep = Mock()
        b._store_result = Mock(side_effect=[ConnectionError(), ConnectionError(), None])

        token = _store_retry.set((10.0, None))
        try:
            assert b.store_result(sentinel.task_id, 42, states.SUCCESS) == 42
        finally:
            _store_retry.reset(token)

        assert b._store_result.call_count == 3
        assert b._sleep.call_count == 2

    async def test_astore_result_waits_out_an_outage_while_the_tracer_asks(self):
        b = BaseBackend(app=self.app)
        b.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        b._astore_result = AsyncMock(side_effect=[ConnectionError(), None])

        token = _store_retry.set((10.0, None))
        try:
            assert await b.astore_result(sentinel.task_id, 42, states.SUCCESS) == 42
        finally:
            _store_retry.reset(token)

        assert b._astore_result.await_count == 2

    @pytest.mark.parametrize("always_retry", [False, True])
    def test_store_result_gives_up_at_the_task_time_limit(self, always_retry):
        b = BaseBackend(app=self.app)
        b.always_retry = always_retry
        b.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        b._sleep = Mock()
        b._store_result = Mock(side_effect=ConnectionError())

        token = _store_retry.set((10.0, time.monotonic()))
        try:
            with pytest.raises(BackendStoreError if always_retry else ConnectionError):
                b.store_result(sentinel.task_id, 42, states.SUCCESS)
        finally:
            _store_retry.reset(token)

        b._sleep.assert_not_called()

    @pytest.mark.parametrize("prefix", ["", "a"])
    @pytest.mark.parametrize("operation", ["get_task_meta", "forget", "save_group", "restore_group", "delete_group"])
    @pytest.mark.parametrize("scheme", ["redis", "postgresql"])
    async def test_client_operations_outlive_a_lost_connection(self, scheme, operation, prefix):
        if scheme == "postgresql":
            pytest.importorskip("psycopg_pool")
        self.app.conf.result_backend_always_retry = True
        cls, url = backends.by_url(f"{scheme}://localhost/0", self.app.loader)
        b = cls(app=self.app, url=url)
        b.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        b._sleep = Mock()
        request = (AsyncMock if prefix else Mock)(side_effect=[ConnectionError(), None])
        for name in ("get", "set", "delete"):
            setattr(b, prefix + name, request)
        args = ("gid", self.app.GroupResult("gid", [])) if operation == "save_group" else ("gid",)

        result = getattr(b, prefix + operation)(*args)
        if prefix:
            await result

        assert request.call_count == 2

    def test_a_state_read_never_waits_out_an_outage_for_the_tracer(self):
        b = BaseBackend(app=self.app)
        b.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        b._sleep = Mock()
        b._get_task_meta_for = Mock(side_effect=ConnectionError())

        token = _store_retry.set((10.0, None))
        try:
            with pytest.raises(ConnectionError):
                b.get_task_meta(sentinel.task_id)
        finally:
            _store_retry.reset(token)

        b._sleep.assert_not_called()

    def get_async_backend(self, scheme):
        if scheme == "postgresql":
            pytest.importorskip("psycopg_pool")
        cls, url = backends.by_url(f"{scheme}://localhost/0", self.app.loader)
        return cls(app=self.app, url=url)

    @pytest.mark.parametrize("outage", ["refused", "no answer"])
    @pytest.mark.parametrize("scheme", ["redis", "postgresql"])
    async def test_an_async_wait_ends_at_its_timeout_during_an_outage(self, scheme, outage, monkeypatch):
        monkeypatch.setattr("celery.backends.base._LAST_READ_TIMEOUT", 0.01)
        self.app.conf.result_backend_always_retry = True
        b = self.get_async_backend(scheme)
        b.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)

        async def read(_key):
            if outage == "refused":
                raise ConnectionError
            await asyncio.Event().wait()

        b.aget = read

        async with asyncio.timeout(10):
            with pytest.raises(TimeoutError):
                await b.await_for("task", timeout=0.05)

    @pytest.mark.parametrize("scheme", ["redis", "postgresql"])
    async def test_an_async_group_wait_ends_at_its_timeout_without_an_answer(self, scheme, monkeypatch):
        monkeypatch.setattr("celery.backends.base._LAST_READ_TIMEOUT", 0.01)
        b = self.get_async_backend(scheme)
        b.amget = lambda _keys: asyncio.Event().wait()

        async with asyncio.timeout(10):
            with pytest.raises(TimeoutError):
                await b.aget_many(["task"], timeout=0.05)

    @staticmethod
    async def wait_for(backend, method, **options):
        value = getattr(backend.app.AsyncResult("task", backend=backend), method)(**options)
        return await value if method == "aget" else value

    @pytest.fixture
    def flaky_backend(self):
        b = KVBackend(app=self.app)
        b.retry_policy = {"max_retries": 4, "interval_start": 0, "interval_step": 0.05, "interval_max": 0.05}
        b.exception_safe_to_retry = lambda exc: isinstance(exc, ConnectionError)
        return b

    @pytest.mark.parametrize("method", ["get", "aget"])
    async def test_a_wait_rides_out_a_short_outage(self, flaky_backend, method):
        found = flaky_backend.encode({"status": states.SUCCESS, "result": 42})
        flaky_backend.get = Mock(side_effect=[None, ConnectionError(), ConnectionError(), found])

        assert await self.wait_for(flaky_backend, method, interval=0.01) == 42

    @pytest.mark.parametrize("method", ["get", "aget"])
    async def test_a_wait_without_a_timeout_ends_in_a_long_outage(self, flaky_backend, method):
        flaky_backend.get = Mock(side_effect=ConnectionError("down"))

        with pytest.raises(ConnectionError, match="down"):
            await self.wait_for(flaky_backend, method)

    @pytest.mark.parametrize("method", ["get", "aget"])
    @pytest.mark.parametrize("always_retry", [False, True])
    async def test_a_wait_ends_at_its_timeout_in_an_outage(self, flaky_backend, method, always_retry):
        flaky_backend.always_retry = always_retry
        flaky_backend.retry_policy = {"max_retries": None}
        flaky_backend.get = Mock(side_effect=ConnectionError("down"))
        started = time.monotonic()

        with pytest.raises(TimeoutError):
            await self.wait_for(flaky_backend, method, timeout=0.1)

        assert 0.1 <= time.monotonic() - started < 5

    async def test_a_cancelled_async_wait_stops_polling(self):
        b = KVBackend(app=self.app)
        b.get = Mock(return_value=None)

        with pytest.raises(builtins.TimeoutError):
            async with asyncio.timeout(0.05):
                await self.app.AsyncResult("task", backend=b).aget(interval=0.01)

        polls = b.get.call_count
        await asyncio.sleep(0.1)
        assert polls <= b.get.call_count <= polls + 1

    async def test_an_async_wait_raises_the_timeout_of_a_socket_as_it_is(self):
        b = self.get_async_backend("redis")
        b.aget = AsyncMock(side_effect=builtins.TimeoutError("socket"))

        with pytest.raises(builtins.TimeoutError, match="socket"):
            await b.await_for("task", timeout=5)

    async def test_an_async_wait_without_time_still_reads_the_result(self):
        b = self.get_async_backend("redis")

        async def read(_key):
            await asyncio.sleep(0.01)
            return b.encode({"status": states.SUCCESS, "result": 1})

        b.aget = read

        assert (await b.await_for("task", timeout=0))["result"] == 1

    def test_result_backend_thread_safe(self):
        # Should identify the backend as thread safe
        self.app.conf.result_backend_thread_safe = True
        b = BaseBackend(app=self.app)
        assert b.thread_safe is True

    def test_result_backend_not_thread_safe(self):
        # Should identify the backend as not being thread safe
        self.app.conf.result_backend_thread_safe = False
        b = BaseBackend(app=self.app)
        assert b.thread_safe is False


class test_result_failure_expires:
    def test_a_backend_without_support_warns(self):
        self.app.conf.result_failure_expires = 60
        with pytest.warns(UserWarning, match="BaseBackend.*result_failure_expires"):
            BaseBackend(app=self.app)


class CompressibleBackend(BaseBackend):
    supports_result_compression = True


class test_result_compression:
    def test_a_compressed_payload_is_smaller_than_the_original(self):
        payload = ensure_bytes('{"result": ' + '"x" ' * 500 + "}")
        assert len(compress_payload(payload, "gzip")) < len(payload)

    @pytest.mark.parametrize("method", ["gzip", "bzip2", "lzma", "zstd"])
    def test_every_registered_method_round_trips(self, method):
        assert decompress_payload(compress_payload(b"hello", method)) == b"hello"

    def test_a_text_payload_is_left_alone(self):
        assert decompress_payload('{"status": "SUCCESS"}') == '{"status": "SUCCESS"}'

    def test_a_memoryview_is_decompressed(self):
        payload = memoryview(compress_payload(b"hello", "gzip"))
        assert decompress_payload(payload) == b"hello"

    def test_the_marker_cannot_start_a_serialized_payload(self):
        for serializer in ("json", "pickle", "msgpack", "yaml"):
            _, _, payload = dumps({"status": "SUCCESS", "result": 42}, serializer=serializer)
            assert not ensure_bytes(payload).startswith(COMPRESSED_PAYLOAD_MAGIC)

    @pytest.mark.parametrize("method", ["gzip", "zlib"])
    def test_a_compressed_result_reads_back(self, method):
        self.app.conf.result_compression = method
        b = CompressibleBackend(app=self.app)

        encoded = b.encode({"status": states.SUCCESS, "result": 42})

        assert encoded.startswith(COMPRESSED_PAYLOAD_MAGIC)
        assert b.decode(encoded) == {"status": states.SUCCESS, "result": 42}

    def test_a_result_stored_before_the_setting_was_turned_on_still_reads(self):
        plain = CompressibleBackend(app=self.app).encode({"status": states.SUCCESS})
        self.app.conf.result_compression = "gzip"
        assert CompressibleBackend(app=self.app).decode(plain) == {"status": states.SUCCESS}

    def test_a_reader_without_the_setting_can_read_a_compressed_result(self):
        self.app.conf.result_compression = "gzip"
        compressed = CompressibleBackend(app=self.app).encode({"status": states.SUCCESS})
        self.app.conf.result_compression = None
        assert CompressibleBackend(app=self.app).decode(compressed) == {"status": states.SUCCESS}

    def test_a_binary_serializer_survives_compression(self):
        self.app.conf.result_compression = "gzip"
        b = CompressibleBackend(app=self.app, serializer="pickle", accept=["pickle"])
        assert b.decode(b.encode({"status": states.SUCCESS, "result": 42})) == {
            "status": states.SUCCESS,
            "result": 42,
        }

    def test_a_backend_that_cannot_hold_bytes_ignores_the_setting(self):
        self.app.conf.result_compression = "gzip"
        with pytest.warns(UserWarning, match="BaseBackend"):
            b = BaseBackend(app=self.app)
        assert b.compression is None
        assert not ensure_bytes(b.encode({"status": states.SUCCESS})).startswith(COMPRESSED_PAYLOAD_MAGIC)

    def test_an_unknown_method_names_the_ones_that_exist(self):
        self.app.conf.result_compression = "rot13"
        with pytest.raises(ImproperlyConfigured) as exc_info:
            CompressibleBackend(app=self.app)
        assert "rot13" in str(exc_info.value)
        assert "application/x-gzip" in str(exc_info.value)
