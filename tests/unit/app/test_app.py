import asyncio
import gc
import importlib
import inspect
import os
import ssl
import threading
import time
import typing
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial
from pickle import dumps, loads
from unittest.mock import DEFAULT, Mock, call, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from kombu import Connection, Exchange, Queue
from kombu.exceptions import ConnectionError as KombuConnectionError
from kombu.exceptions import EncodeError
from kombu.transport.amqp import Transport as AMQPTransport
from kombu.transport.memory import Transport as MemoryTransport

pydantic = pytest.importorskip("pydantic")
from pydantic import BaseModel, SecretStr, ValidationInfo, model_validator

from celery import Celery, Task, _state, current_app, group, shared_task
from celery import app as _app
from celery.app import defaults
from celery.app.amqp import AMQP
from celery.backends.base import Backend
from celery.exceptions import DuplicateTaskNameWarning, ImproperlyConfigured
from celery.loaders.base import unconfigured
from celery.platforms import pyimplementation
from celery.signals import after_task_publish, before_task_publish
from celery.utils.collections import DictAttribute
from celery.utils.objects import Bunch
from celery.utils.promises import promise
from celery.utils.serialization import pickle
from celery.utils.time import LocalTimezone, localize, timezone, to_utc
from tests.unit import conftest

THIS_IS_A_KEY = "this is a value"


class PydanticArgModel(BaseModel):
    value: int


class PydanticSubModel(PydanticArgModel):
    extra: int = 0


class PydanticSecretModel(BaseModel):
    secret: SecretStr


class PydanticDatetimeModel(BaseModel):
    value: datetime


class ObjectConfig:
    FOO = 1
    BAR = 2


object_config = ObjectConfig()
dict_config = {"FOO": 10, "BAR": 20}


class ObjectConfig2:
    LEAVE_FOR_WORK = True
    MOMENT_TO_STOP = True
    CALL_ME_BACK = 123456789
    WANT_ME_TO = False
    UNDERSTAND_ME = True


class CustomReduceApp(Celery):
    """Defines ``__reduce_args__``, which sends ``__reduce__`` down the deprecated v1 path.

    Module level, because a class defined inside a test cannot be pickled.
    """

    def __reduce_args__(self):
        return super().__reduce_args__()


class BackendClassApp(Celery):
    backend_cls = Backend


class test_module:
    def test_default_app(self):
        assert _app.default_app == _state.default_app

    def test_bugreport(self, app):
        assert _app.bugreport(app=app)


class test_task_join_will_block:
    def test_task_join_will_block(self, patching):
        patching("celery._state._task_join_will_block", 0)
        assert _state._task_join_will_block == 0
        _state._set_task_join_will_block(True)
        assert _state._task_join_will_block is True
        # fixture 'app' sets this, so need to use orig_ function
        # set there by that fixture.
        res = _state.orig_task_join_will_block()
        assert res is True


class test_App:
    def setup_method(self):
        self.app.add_defaults(deepcopy(self.CELERY_TEST_CONFIG))

    def test_now(self):
        timezone_setting_value = "US/Eastern"
        tz_utc = timezone.get_timezone("UTC")
        tz_us_eastern = timezone.get_timezone(timezone_setting_value)

        now = to_utc(datetime.now(UTC))
        app_now = self.app.now()

        assert app_now.tzinfo is tz_utc
        assert app_now - now <= timedelta(seconds=1)

        # Check that timezone conversion is applied from configuration
        self.app.conf.enable_utc = False
        self.app.conf.timezone = timezone_setting_value
        # timezone is a cached property
        del self.app.timezone

        app_now = self.app.now()

        assert app_now.tzinfo == tz_us_eastern

        diff = to_utc(datetime.now(UTC)) - localize(app_now, tz_utc)
        assert diff <= timedelta(seconds=1)

        # Verify that timezone setting overrides enable_utc=on setting
        self.app.conf.enable_utc = True
        del self.app.timezone
        app_now = self.app.now()
        assert self.app.timezone == tz_us_eastern
        assert app_now.tzinfo == tz_us_eastern

    @patch("celery.app.base.set_default_app")
    def test_set_default(self, set_default_app):
        self.app.set_default()
        set_default_app.assert_called_with(self.app)

    def test_setup_security(self):
        with pytest.raises(NotImplementedError):
            self.app.setup_security()

    def test_task_autofinalize_disabled(self):
        with self.Celery("xyzibari", autofinalize=False) as app:

            @app.task
            def ttafd():
                return 42

            with pytest.raises(RuntimeError):
                ttafd()

        with self.Celery("xyzibari", autofinalize=False) as app:

            @app.task
            def ttafd2():
                return 42

            app.finalize()
            assert ttafd2() == 42

    def test_registry_autofinalize_disabled(self):
        with self.Celery("xyzibari", autofinalize=False) as app:
            with pytest.raises(RuntimeError):
                app.tasks["celery.chain"]
            app.finalize()
            assert app.tasks["celery.chain"]

    def test_task(self):
        with self.Celery("foozibari") as app:

            def fun():
                pass

            fun.__module__ = "__main__"
            task = app.task(fun)
            assert task.name == app.main + ".fun"

    def test_task_too_many_args(self):
        with pytest.raises(TypeError):
            self.app.task(Mock(name="fun"), True)
        with pytest.raises(TypeError):
            self.app.task(Mock(name="fun"), True, 1, 2)

    def test_with_config_source(self):
        with self.Celery(config_source=ObjectConfig) as app:
            assert app.conf.FOO == 1
            assert app.conf.BAR == 2

    def test_task_takes_no_args(self):
        with pytest.raises(TypeError):

            @self.app.task(1)
            def foo():
                pass

    def test_add_defaults(self):
        assert not self.app.configured
        _conf = {"foo": 300}

        def conf():
            return _conf

        self.app.add_defaults(conf)
        assert conf in self.app._pending_defaults
        assert not self.app.configured
        assert self.app.conf.foo == 300
        assert self.app.configured
        assert not self.app._pending_defaults

        # defaults not pickled
        appr = loads(dumps(self.app))
        with pytest.raises(AttributeError):
            appr.conf.foo

        # add more defaults after configured
        conf2 = {"foo": "BAR"}
        self.app.add_defaults(conf2)
        assert self.app.conf.foo == "BAR"

        assert _conf in self.app.conf.defaults
        assert conf2 in self.app.conf.defaults

    def test_using_v1_reduce(self):
        self.app._using_v1_reduce = True
        assert loads(dumps(self.app))

    def test_autodiscover_tasks_force_fixup_fallback(self):
        self.app.loader.autodiscover_tasks = Mock()
        self.app.autodiscover_tasks([], force=True)
        self.app.loader.autodiscover_tasks.assert_called_with(
            [],
            "tasks",
        )

    def test_autodiscover_tasks_force(self):
        self.app.loader.autodiscover_tasks = Mock()
        self.app.autodiscover_tasks(["proj.A", "proj.B"], force=True)
        self.app.loader.autodiscover_tasks.assert_called_with(
            ["proj.A", "proj.B"],
            "tasks",
        )
        self.app.loader.autodiscover_tasks = Mock()

        def lazy_list():
            return ["proj.A", "proj.B"]

        self.app.autodiscover_tasks(
            lazy_list,
            related_name="george",
            force=True,
        )
        self.app.loader.autodiscover_tasks.assert_called_with(
            ["proj.A", "proj.B"],
            "george",
        )

    def test_autodiscover_tasks_lazy(self):
        with patch("celery.signals.import_modules") as import_modules:

            def lazy_list():
                return [1, 2, 3]

            self.app.autodiscover_tasks(lazy_list)
            import_modules.connect.assert_called()
            prom = import_modules.connect.call_args[0][0]
            assert isinstance(prom, promise)

    def test_autodiscover_tasks__no_packages(self):
        fixup1 = Mock(name="fixup")
        fixup2 = Mock(name="fixup")
        self.app._autodiscover_tasks_from_names = Mock(name="auto")
        self.app._fixups = [fixup1, fixup2]
        fixup1.autodiscover_tasks.return_value = ["A", "B", "C"]
        fixup2.autodiscover_tasks.return_value = ["D", "E", "F"]
        self.app.autodiscover_tasks(force=True)
        self.app._autodiscover_tasks_from_names.assert_called_with(
            ["A", "B", "C", "D", "E", "F"],
            related_name="tasks",
        )

    def test_with_broker(self, patching):
        patching.setenv("CELERY_BROKER_URL", "")
        with self.Celery(broker="foo://baribaz") as app:
            assert app.conf.broker_url == "foo://baribaz"

    def test_pending_configuration_non_true__kwargs(self):
        with self.Celery(task_create_missing_queues=False) as app:
            assert app.conf.task_create_missing_queues is False

    def test_pending_configuration__kwargs(self):
        with self.Celery(foo="bar") as app:
            assert app.conf.foo == "bar"

    def test_pending_configuration__setattr(self):
        with self.Celery(broker="foo://bar") as app:
            app.conf.task_default_delivery_mode = 44
            app.conf.worker_state_db = "foo.state"
            assert not app.configured
            assert app.conf.worker_state_db == "foo.state"
            assert app.conf.broker_url == "foo://bar"
            assert app._preconf["worker_state_db"] == "foo.state"

            assert app.configured
            reapp = pickle.loads(pickle.dumps(app))
            assert reapp._preconf["worker_state_db"] == "foo.state"
            assert not reapp.configured
            assert reapp.conf.worker_state_db == "foo.state"
            assert reapp.configured
            assert reapp.conf.broker_url == "foo://bar"
            assert reapp._preconf["worker_state_db"] == "foo.state"

    def test_pending_configuration__update(self):
        with self.Celery(broker="foo://bar") as app:
            app.conf.update(
                task_default_delivery_mode=44,
                worker_state_db="foo.state",
            )
            assert not app.configured
            assert app.conf.worker_state_db == "foo.state"
            assert app.conf.broker_url == "foo://bar"
            assert app._preconf["worker_state_db"] == "foo.state"

    def test_pending_configuration__compat_settings(self):
        with self.Celery(broker="foo://bar", backend="foo") as app:
            app.conf.update(
                CELERY_ALWAYS_EAGER=4,
                CELERY_DEFAULT_DELIVERY_MODE=63,
                CELERYD_STATE_DB="foo.statez",
            )
            assert app.conf.task_always_eager == 4
            assert app.conf.task_default_delivery_mode == 63
            assert app.conf.worker_state_db == "foo.statez"
            assert app.conf.broker_url == "foo://bar"
            assert app.conf.result_backend == "foo"

    def test_pending_configuration__compat_settings_mixing(self):
        with self.Celery(broker="foo://bar", backend="foo") as app:
            app.conf.update(
                CELERY_ALWAYS_EAGER=4,
                CELERY_DEFAULT_DELIVERY_MODE=63,
                CELERYD_STATE_DB="foo.statez",
                worker_consumer="foo:Fooz",
            )
            with pytest.raises(ImproperlyConfigured):
                assert app.conf.task_always_eager == 4

    def test_pending_configuration__django_settings(self):
        with self.Celery(broker="foo://bar", backend="foo") as app:
            app.config_from_object(
                DictAttribute(
                    Bunch(
                        CELERY_TASK_ALWAYS_EAGER=4,
                        CELERY_TASK_DEFAULT_DELIVERY_MODE=63,
                        CELERY_WORKER_STATE_DB="foo.statez",
                        CELERY_RESULT_SERIALIZER="pickle",
                    )
                ),
                namespace="CELERY",
            )
            assert app.conf.result_serializer == "pickle"
            assert app.conf.CELERY_RESULT_SERIALIZER == "pickle"
            assert app.conf.task_always_eager == 4
            assert app.conf.task_default_delivery_mode == 63
            assert app.conf.worker_state_db == "foo.statez"
            assert app.conf.broker_url == "foo://bar"
            assert app.conf.result_backend == "foo"

    def test_pending_configuration__compat_settings_mixing_new(self):
        with self.Celery(broker="foo://bar", backend="foo") as app:
            app.conf.update(
                task_always_eager=4,
                task_default_delivery_mode=63,
                CELERYD_CONSUMER="foo:Fooz",
            )
            with pytest.raises(ImproperlyConfigured):
                assert app.conf.worker_consumer == "foo:Fooz"

    def test_pending_configuration__compat_settings_mixing_alt(self):
        # An old name alongside the new one for the same setting is the one
        # mix that is allowed, as long as the two agree.
        with self.Celery(broker="foo://bar", backend="foo") as app:
            app.conf.update(
                task_always_eager=4,
                task_default_delivery_mode=63,
                CELERYD_CONSUMER="foo:Fooz",
                worker_consumer="foo:Fooz",
            )

            assert app.conf.worker_consumer == "foo:Fooz"
            assert app.conf.task_always_eager == 4
            assert app.conf.task_default_delivery_mode == 63

    def test_pending_configuration__setdefault(self):
        with self.Celery(broker="foo://bar") as app:
            assert not app.configured
            app.conf.setdefault("worker_state_db", "foo.state")
            assert not app.configured

    def test_pending_configuration__iter(self):
        with self.Celery(broker="foo://bar") as app:
            app.conf.worker_state_db = "foo.state"
            assert not app.configured
            assert list(app.conf.keys())
            assert app.configured
            assert "worker_state_db" in app.conf
            assert dict(app.conf)

    def test_pending_configuration__raises_ImproperlyConfigured(self):
        with self.Celery(set_as_current=False) as app:
            app.conf.worker_state_db = "foo.state"
            app.conf.task_default_delivery_mode = 44
            app.conf.CELERY_ALWAYS_EAGER = 5
            with pytest.raises(ImproperlyConfigured):
                app.finalize()

        with self.Celery() as app:
            assert not self.app.conf.task_always_eager

    def test_pending_configuration__ssl_settings(self):
        with self.Celery(
            broker="foo://bar",
            broker_use_ssl={
                "ssl_cert_reqs": ssl.CERT_REQUIRED,
                "ssl_ca_certs": "/path/to/ca.crt",
                "ssl_certfile": "/path/to/client.crt",
                "ssl_keyfile": "/path/to/client.key",
            },
            redis_backend_use_ssl={
                "ssl_cert_reqs": ssl.CERT_REQUIRED,
                "ssl_ca_certs": "/path/to/ca.crt",
                "ssl_certfile": "/path/to/client.crt",
                "ssl_keyfile": "/path/to/client.key",
            },
        ) as app:
            assert not app.configured
            assert app.conf.broker_url == "foo://bar"
            assert app.conf.broker_use_ssl["ssl_certfile"] == "/path/to/client.crt"
            assert app.conf.broker_use_ssl["ssl_keyfile"] == "/path/to/client.key"
            assert app.conf.broker_use_ssl["ssl_ca_certs"] == "/path/to/ca.crt"
            assert app.conf.broker_use_ssl["ssl_cert_reqs"] == ssl.CERT_REQUIRED
            assert app.conf.redis_backend_use_ssl["ssl_certfile"] == "/path/to/client.crt"
            assert app.conf.redis_backend_use_ssl["ssl_keyfile"] == "/path/to/client.key"
            assert app.conf.redis_backend_use_ssl["ssl_ca_certs"] == "/path/to/ca.crt"
            assert app.conf.redis_backend_use_ssl["ssl_cert_reqs"] == ssl.CERT_REQUIRED

    def test_repr(self):
        assert repr(self.app)

    def test_custom_task_registry(self):
        with self.Celery(tasks=self.app.tasks) as app2:
            assert app2.tasks is self.app.tasks

    def test_include_argument(self):
        with self.Celery(include=("foo", "bar.foo")) as app:
            assert app.conf.include, "foo" == "bar.foo"

    def test_set_as_current(self):
        current = _state._tls.current_app
        try:
            app = self.Celery(set_as_current=True)
            assert _state._tls.current_app is app
        finally:
            _state._tls.current_app = current

    def test_current_task(self):
        @self.app.task
        def foo(shared=False):
            pass

        _state._task_stack.push(foo)
        try:
            assert self.app.current_task.name == foo.name
        finally:
            _state._task_stack.pop()

    def test_task_not_shared(self):
        with patch("celery.app.base.connect_on_app_finalize") as sh:

            @self.app.task(shared=False)
            def foo():
                pass

            sh.assert_not_called()

    def test_task_compat_with_filter(self):
        with self.Celery() as app:
            check = Mock()

            def filter(task):
                check(task)
                return task

            @app.task(filter=filter, shared=False)
            def foo():
                pass

            check.assert_called_with(foo)

    def test_task_with_filter(self):
        with self.Celery() as app:
            check = Mock()

            def filter(task):
                check(task)
                return task

            @app.task(filter=filter, shared=False)
            def foo():
                pass

            check.assert_called_with(foo)

    def test_task_with_pydantic_with_no_args(self):
        """Test a pydantic task with no arguments or return value."""
        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo():
                check()

            assert foo() is None
            check.assert_called_once()

    def test_task_with_pydantic_with_arg_and_kwarg(self):
        """Test a pydantic task with simple (non-pydantic) arg/kwarg and return value."""
        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo(arg: int, kwarg: bool = True) -> int:
                check(arg, kwarg=kwarg)
                return 1

            assert foo(0) == 1
            check.assert_called_once_with(0, kwarg=True)

    def test_task_with_pydantic_with_optional_args(self):
        """Test pydantic task receiving and returning an optional argument."""
        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo(arg: int | None, kwarg: bool | None = True) -> int | None:
                check(arg, kwarg=kwarg)
                if isinstance(arg, int):
                    return 1
                return 2

            assert foo(0) == 1
            check.assert_called_once_with(0, kwarg=True)

            assert foo(None) == 2
            check.assert_called_with(None, kwarg=True)

    def test_task_with_pydantic_with_dict_args(self):
        """Test pydantic task receiving and returning a generic dict argument."""
        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo(arg: dict[str, str], kwarg: dict[str, str]) -> dict[str, str]:
                check(arg, kwarg=kwarg)
                return {"x": "y"}

            assert foo({"a": "b"}, kwarg={"c": "d"}) == {"x": "y"}
            check.assert_called_once_with({"a": "b"}, kwarg={"c": "d"})

    def test_task_with_pydantic_with_list_args(self):
        """Test pydantic task receiving and returning a generic dict argument."""
        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo(arg: list[str], kwarg: list[str] = True) -> list[str]:
                check(arg, kwarg=kwarg)
                return ["x"]

            assert foo(["a"], kwarg=["b"]) == ["x"]
            check.assert_called_once_with(["a"], kwarg=["b"])

    def test_task_with_pydantic_with_pydantic_arg_and_default_kwarg(self):
        """Test a pydantic task with pydantic arg/kwarg and return value."""

        class ArgModel(BaseModel):
            arg_value: int

        class KwargModel(BaseModel):
            kwarg_value: int

        kwarg_default = KwargModel(kwarg_value=1)

        class ReturnModel(BaseModel):
            ret_value: int

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo(arg: ArgModel, kwarg: KwargModel = kwarg_default) -> ReturnModel:
                check(arg, kwarg=kwarg)
                return ReturnModel(ret_value=2)

            assert foo({"arg_value": 0}) == {"ret_value": 2}
            check.assert_called_once_with(ArgModel(arg_value=0), kwarg=kwarg_default)
            check.reset_mock()

            # Explicitly pass kwarg (but as argument)
            assert foo({"arg_value": 3}, {"kwarg_value": 4}) == {"ret_value": 2}
            check.assert_called_once_with(ArgModel(arg_value=3), kwarg=KwargModel(kwarg_value=4))
            check.reset_mock()

            # Explicitly pass all arguments as kwarg
            assert foo(arg={"arg_value": 5}, kwarg={"kwarg_value": 6}) == {"ret_value": 2}
            check.assert_called_once_with(ArgModel(arg_value=5), kwarg=KwargModel(kwarg_value=6))

    def test_task_with_pydantic_with_non_strict_validation(self):
        """Test a pydantic task with where Pydantic has to apply non-strict validation."""

        class Model(BaseModel):
            value: timedelta

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo(arg: Model) -> Model:
                check(arg)
                return Model(value=timedelta(days=arg.value.days * 2))

            assert foo({"value": timedelta(days=1)}) == {"value": "P2D"}
            check.assert_called_once_with(Model(value=timedelta(days=1)))
            check.reset_mock()

            # Pass a serialized value to the task
            assert foo({"value": "P3D"}) == {"value": "P6D"}
            check.assert_called_once_with(Model(value=timedelta(days=3)))

    def test_task_with_pydantic_with_optional_pydantic_args(self):
        """Test pydantic task receiving and returning an optional argument."""

        class ArgModel(BaseModel):
            arg_value: int

        class KwargModel(BaseModel):
            kwarg_value: int

        class ReturnModel(BaseModel):
            ret_value: int

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo(arg: ArgModel | None, kwarg: KwargModel | None = None) -> ReturnModel | None:
                check(arg, kwarg=kwarg)
                if isinstance(arg, ArgModel):
                    return ReturnModel(ret_value=1)
                return None

            assert foo(None) is None
            check.assert_called_once_with(None, kwarg=None)

            assert foo({"arg_value": 1}, kwarg={"kwarg_value": 2}) == {"ret_value": 1}
            check.assert_called_with(ArgModel(arg_value=1), kwarg=KwargModel(kwarg_value=2))

    def test_task_with_pydantic_with_generic_return_value(self):
        """Test pydantic task receiving and returning an optional argument."""

        class ReturnModel(BaseModel):
            ret_value: int

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def foo() -> dict[str, str]:
                check()
                return ReturnModel(ret_value=1)  # type: ignore  # whole point here is that this doesn't match

            assert foo() == ReturnModel(ret_value=1)
            check.assert_called_once_with()

    def test_task_with_pydantic_with_task_name_in_context(self):
        """Test that the task name is passed to as additional context."""

        class ArgModel(BaseModel):
            value: int

            @model_validator(mode="after")
            def validate_context(self, info: ValidationInfo):
                context = info.context
                assert context
                assert context.get("celery_task_name") == "tests.unit.app.test_app.task"
                return self

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            def task(arg: ArgModel):
                check(arg)
                return 1

            assert task({"value": 1}) == 1

    def test_task_with_pydantic_with_strict_validation(self):
        """Test a pydantic task with/without strict model validation."""

        class ArgModel(BaseModel):
            value: int

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True, pydantic_strict=True)
            def strict(arg: ArgModel):
                check(arg)

            @app.task(pydantic=True, pydantic_strict=False)
            def loose(arg: ArgModel):
                check(arg)

            # In Pydantic, passing an "exact int" as float works without strict validation
            assert loose({"value": 1.0}) is None
            check.assert_called_once_with(ArgModel(value=1))
            check.reset_mock()

            # ... but a non-strict value will raise an exception
            with pytest.raises(ValueError):
                loose({"value": 1.1})
            check.assert_not_called()

            # ... with strict validation, even an "exact int" will not work:
            with pytest.raises(ValueError):
                strict({"value": 1.0})
            check.assert_not_called()

    def test_task_with_pydantic_with_extra_context(self):
        """Test passing additional validation context to the model."""

        class ArgModel(BaseModel):
            value: int

            @model_validator(mode="after")
            def validate_context(self, info: ValidationInfo):
                context = info.context
                assert context, context
                assert context.get("foo") == "bar"
                return self

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True, pydantic_context={"foo": "bar"})
            def task(arg: ArgModel):
                check(arg.value)
                return 1

            assert task({"value": 1}) == 1
            check.assert_called_once_with(1)

    def test_task_with_pydantic_with_dump_kwargs(self):
        """Test passing keyword arguments to model_dump()."""

        class ArgModel(BaseModel):
            value: int

        class RetModel(BaseModel):
            value: datetime
            unset_value: int | None = 99  # this would be in the output, if exclude_unset weren't True

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True, pydantic_dump_kwargs={"mode": "python", "exclude_unset": True})
            def task(arg: ArgModel) -> RetModel:
                check(arg)
                return RetModel(value=datetime(2024, 5, 14, tzinfo=timezone.utc))

            assert task({"value": 1}) == {"value": datetime(2024, 5, 14, tzinfo=timezone.utc)}
            check.assert_called_once_with(ArgModel(value=1))

    def test_task_with_pydantic_leaves_the_dump_kwargs_alone(self):
        class RetModel(BaseModel):
            value: int

        dump_kwargs = {"exclude_unset": True}
        with self.Celery() as app:

            @app.task(pydantic=True, pydantic_dump_kwargs=dump_kwargs)
            def task() -> RetModel:
                return RetModel(value=1)

            assert task() == {"value": 1}

        assert dump_kwargs == {"exclude_unset": True}

    async def test_task_with_pydantic_with_async_task(self):
        """An async pydantic task validates and dumps around the awaited body."""

        class ArgModel(BaseModel):
            value: int

        class RetModel(BaseModel):
            value: int

        with self.Celery() as app:
            check = Mock()

            @app.task(pydantic=True)
            async def task(arg: ArgModel) -> RetModel:
                check(arg)
                return RetModel(value=arg.value + 1)

            assert await task.arun({"value": 1}) == {"value": 2}
            assert await task({"value": 2}) == {"value": 3}
            assert check.call_args_list == [call(ArgModel(value=1)), call(ArgModel(value=2))]

    def test_task_with_pydantic_sends_models_passed_by_the_caller_as_dicts(self):
        with self.Celery() as app:

            @app.task(pydantic=True)
            def task(arg: PydanticArgModel, kwarg: PydanticDatetimeModel | None = None):
                pass

            with patch.object(app, "send_task") as send_task:
                task.delay(
                    PydanticArgModel(value=1), kwarg=PydanticDatetimeModel(value=datetime(2024, 5, 14, tzinfo=UTC))
                )
                task.apply_async((PydanticArgModel(value=2),), {"kwarg": None})
                task.s(PydanticArgModel(value=3)).delay()

            assert [sent.args[1:3] for sent in send_task.call_args_list] == [
                (({"value": 1},), {"kwarg": {"value": "2024-05-14T00:00:00Z"}}),
                (({"value": 2},), {"kwarg": None}),
                (({"value": 3},), {}),
            ]

    @pytest.mark.parametrize("bind", [False, True])
    def test_task_with_pydantic_runs_with_models_passed_by_the_caller(self, bind):
        with self.Celery() as app:
            app.conf.task_always_eager = True
            check = Mock()

            if bind:

                @app.task(pydantic=True, bind=True)
                def task(self, arg: PydanticArgModel, kwarg: PydanticArgModel | None = None):
                    check(arg, kwarg)

            else:

                @app.task(pydantic=True)
                def task(arg: PydanticArgModel, kwarg: PydanticArgModel | None = None):
                    check(arg, kwarg)

            task.delay(PydanticArgModel(value=1), kwarg=PydanticArgModel(value=2)).get()

            check.assert_called_once_with(PydanticArgModel(value=1), PydanticArgModel(value=2))

    async def test_task_with_pydantic_runs_an_async_task_with_models_passed_by_the_caller(self):
        with self.Celery() as app:
            app.conf.task_always_eager = True
            check = Mock()

            @app.task(pydantic=True)
            async def task(arg: PydanticArgModel):
                check(arg)

            (await task.adelay(PydanticArgModel(value=1))).get()

            check.assert_called_once_with(PydanticArgModel(value=1))

    @pytest.mark.parametrize(
        ("annotation", "arg", "strict"),
        [
            (PydanticSecretModel, PydanticSecretModel(secret="hunter2"), False),
            (PydanticArgModel, PydanticSubModel(value=1, extra=5), False),
            (PydanticDatetimeModel, PydanticDatetimeModel(value=datetime(2024, 5, 14, tzinfo=UTC)), True),
        ],
        ids=["masked-field", "subclass", "strict-validation"],
    )
    def test_task_with_pydantic_leaves_a_model_it_would_not_rebuild_to_the_serializer(self, annotation, arg, strict):
        with self.Celery() as app:
            app.conf.task_always_eager = True
            check = Mock()

            @app.task(pydantic=True, pydantic_strict=strict)
            def task(arg: annotation):  # type: ignore[valid-type]
                check(arg)

            with pytest.raises(EncodeError):
                task.delay(arg)
            check.assert_not_called()

    def test_task_with_pydantic_sends_models_as_they_are_with_pickle(self):
        with self.Celery() as app:

            @app.task(pydantic=True, serializer="pickle")
            def task(arg: PydanticArgModel):
                pass

            arg = PydanticArgModel(value=1)
            with patch.object(app, "send_task") as send_task:
                task.delay(arg)

            assert send_task.call_args.args[1][0] is arg

    def test_task_with_pydantic_with_type_hints_unknown_at_its_creation(self):
        if typing.TYPE_CHECKING:
            from decimal import Decimal

        class Known(BaseModel):
            arg_value: int

        with self.Celery() as app:

            @app.task(pydantic=True)
            def foo(known: Known, later: Later | None = None, never: Decimal = 0) -> Later:
                assert isinstance(known, Known)
                return later

            app.finalize()

            class Later(BaseModel):
                arg_value: int

            assert foo({"arg_value": 1}, {"arg_value": 2}) == {"arg_value": 2}

    def test_task_with_pydantic_with_a_quoted_model_defined_after_the_task(self):
        namespace = {"__name__": "later"}
        exec("def foo(arg: 'Later'): return arg.value", namespace)

        with self.Celery() as app:
            foo = app.task(pydantic=True)(namespace["foo"])
            app.finalize()
            namespace["Later"] = PydanticArgModel

            assert foo({"value": 1}) == 1

    def test_task_with_pydantic_with_pydantic_not_installed(self):
        """Test configuring a task with Pydantic when pydantic is not installed."""

        with self.Celery() as app:

            @app.task(pydantic=True)
            def task():
                return

            # mock function will raise ModuleNotFoundError only if pydantic is imported
            def import_module(name, *args, **kwargs):
                if name == "pydantic":
                    raise ModuleNotFoundError("Module not found.")
                return DEFAULT

            msg = r"^You need to install pydantic to use pydantic model serialization\.$"
            with (
                patch(
                    "celery.app.base.importlib.import_module", side_effect=import_module, wraps=importlib.import_module
                ),
                pytest.raises(ImproperlyConfigured, match=msg),
            ):
                task()

    def test_can_get_type_hints_for_tasks(self):

        with self.Celery() as app:

            @app.task
            def foo(parameter: int) -> None:
                pass

            assert typing.get_type_hints(foo) == {"parameter": int, "return": type(None)}

    def test_task_with_type_checking_annotation(self):
        # Registering a task read `fun.__annotations__`, which under PEP 649
        # resolves them -- so a parameter annotated with a type imported only
        # under TYPE_CHECKING raised NameError at decoration time. Fall back to
        # the strings when they cannot be resolved (upstream e49270e35).
        namespace = {}
        exec(compile("def foo(args: Sequence[str], x: int = 0): return args", "<deferred>", "exec"), namespace)

        with self.Celery() as app:
            task = app.task(namespace["foo"])

            assert task.apply(args=(["hello"],)).result == ["hello"]
            assert task.__annotations__["args"] == "Sequence[str]"

    def test_annotate_decorator(self):
        from celery.app.task import Task

        class adX(Task):
            def run(self, y, z, x):
                return y, z, x

        check = Mock()

        def deco(fun):

            def _inner(*args, **kwargs):
                check(*args, **kwargs)
                return fun(*args, **kwargs)

            return _inner

        self.app.conf.task_annotations = {adX.name: {"@__call__": deco}}
        adX.bind(self.app)
        assert adX.app is self.app

        i = adX()
        i(2, 4, x=3)
        check.assert_called_with(i, 2, 4, x=3)

        i.annotate()
        i.annotate()

    def test_apply_async_adds_children(self):
        from celery._state import _task_stack

        @self.app.task(bind=True, shared=False)
        def a3cX1(self):
            pass

        @self.app.task(bind=True, shared=False)
        def a3cX2(self):
            pass

        _task_stack.push(a3cX1)
        try:
            a3cX1.push_request(called_directly=False)
            try:
                res = a3cX2.apply_async(add_to_parent=True)
                assert res in a3cX1.request.children
            finally:
                a3cX1.pop_request()
        finally:
            _task_stack.pop()

    def test_pickle_app(self):
        changes = {"THE_FOO_BAR": "bars", "THE_MII_MAR": "jars"}
        self.app.conf.update(changes)
        saved = pickle.dumps(self.app)
        assert len(saved) < 2048
        restored = pickle.loads(saved)
        for key, value in changes.items():
            assert restored.conf[key] == value

    @patch("celery.bin.celery.celery")
    def test_worker_main(self, mocked_celery):
        self.app.worker_main(argv=["worker", "--help"])

        mocked_celery.main.assert_called_with(args=["worker", "--help"], standalone_mode=False)

    def test_config_from_envvar(self, monkeypatch):
        monkeypatch.setenv("CELERYTEST_CONFIG_OBJECT", "tests.unit.app.test_app")
        self.app.config_from_envvar("CELERYTEST_CONFIG_OBJECT")
        assert self.app.conf.THIS_IS_A_KEY == "this is a value"

    def assert_config2(self):
        assert self.app.conf.LEAVE_FOR_WORK
        assert self.app.conf.MOMENT_TO_STOP
        assert self.app.conf.CALL_ME_BACK == 123456789
        assert not self.app.conf.WANT_ME_TO
        assert self.app.conf.UNDERSTAND_ME

    def test_config_from_object__lazy(self):
        conf = ObjectConfig2()
        self.app.config_from_object(conf)
        assert self.app.loader._conf is unconfigured
        assert self.app._config_source is conf

        self.assert_config2()

    def test_config_from_object__force(self):
        self.app.config_from_object(ObjectConfig2(), force=True)
        assert self.app.loader._conf

        self.assert_config2()

    def test_config_from_object__silent_survives_the_lazy_load(self):
        self.app.config_from_object("nonexistent.module", silent=True)

        assert self.app.conf.get("SOME_CONFIG") is None

    def test_config_from_object__silent_survives_pickling(self):
        self.app.config_from_object("nonexistent.module", silent=True)
        assert not self.app.configured

        unpickled = loads(dumps(self.app))

        assert unpickled.conf.get("SOME_CONFIG") is None

    def test_config_from_object__silent_survives_the_v1_reduction(self):
        app = CustomReduceApp("silent-v1", set_as_current=False)
        assert app._using_v1_reduce
        app.config_from_object("nonexistent.module", silent=True)

        unpickled = loads(dumps(app))

        assert unpickled.conf.get("SOME_CONFIG") is None

    def test_config_from_object__takes_defaults_after_a_failed_silent_reload(self):
        self.app.config_from_object({"worker_prefetch_multiplier": 10})
        assert self.app.conf.worker_prefetch_multiplier == 10

        self.app.config_from_object("nonexistent.module", silent=True)
        self.app.add_defaults({"worker_prefetch_multiplier": 20})

        assert self.app.conf.worker_prefetch_multiplier == 20

    def test_config_from_object__compat(self):

        class Config:
            CELERY_ALWAYS_EAGER = 44
            CELERY_DEFAULT_DELIVERY_MODE = 30
            CELERY_TASK_PUBLISH_RETRY = False

        self.app.config_from_object(Config)
        assert self.app.conf.task_always_eager == 44
        assert self.app.conf.CELERY_ALWAYS_EAGER == 44
        assert not self.app.conf.task_publish_retry
        assert self.app.conf.task_default_routing_key == "testcelery"

    def test_config_from_object__supports_old_names(self):

        class Config:
            task_always_eager = 45
            task_default_delivery_mode = 301

        self.app.config_from_object(Config())
        assert self.app.conf.CELERY_ALWAYS_EAGER == 45
        assert self.app.conf.task_always_eager == 45
        assert self.app.conf.CELERY_DEFAULT_DELIVERY_MODE == 301
        assert self.app.conf.task_default_delivery_mode == 301
        assert self.app.conf.task_default_routing_key == "testcelery"

    def test_config_from_object__namespace_uppercase(self):

        class Config:
            CELERY_TASK_ALWAYS_EAGER = 44
            CELERY_TASK_DEFAULT_DELIVERY_MODE = 301

        self.app.config_from_object(Config(), namespace="CELERY")
        assert self.app.conf.task_always_eager == 44

    def test_config_from_object__namespace_lowercase(self):

        class Config:
            celery_task_always_eager = 44
            celery_task_default_delivery_mode = 301

        self.app.config_from_object(Config(), namespace="celery")
        assert self.app.conf.task_always_eager == 44

    @pytest.mark.parametrize(
        "config,namespace,name",
        [
            ({"CELERY_WORKER_PREFETCH_MULTIPLIER": 10}, "CELERY", "worker_prefetch_multiplier"),
            ({"worker_prefetch_multiplier": 10}, None, "CELERYD_PREFETCH_MULTIPLIER"),
        ],
        ids=["namespaced-config", "old-name"],
    )
    def test_config_from_object__runtime_changes_take_precedence(self, config, namespace, name):
        self.app.config_from_object(config, namespace=namespace, force=True)

        self.app.conf[name] = 20

        assert self.app.conf.worker_prefetch_multiplier == 20

    def test_config_from_object__mixing_new_and_old(self):

        class Config:
            task_always_eager = 44
            worker_state_db = "foo.state"
            worker_consumer = "foo:Consumer"
            beat_schedule = "/foo/schedule"
            CELERY_DEFAULT_DELIVERY_MODE = 301

        with pytest.raises(ImproperlyConfigured) as exc:
            self.app.config_from_object(Config(), force=True)
        assert "CELERY_DEFAULT_DELIVERY_MODE" in exc.value.args[0]
        assert "task_default_delivery_mode" in exc.value.args[0]

    def test_config_from_object__mixing_old_and_new(self):

        class Config:
            CELERY_ALWAYS_EAGER = 46
            CELERYD_STATE_DB = "foo.state"
            CELERYD_CONSUMER = "foo:Consumer"
            CELERYBEAT_SCHEDULE = "/foo/schedule"
            task_default_delivery_mode = 301

        with pytest.raises(ImproperlyConfigured) as exc:
            self.app.config_from_object(Config(), force=True)
        assert "task_default_delivery_mode" in exc.value.args[0]
        assert "CELERY_DEFAULT_DELIVERY_MODE" in exc.value.args[0]

    def test_config_form_object__module_attr_does_not_exist(self):
        module_name = __name__
        attr_name = "bar"
        # the module must exist, but it should not have the config attr
        self.app.config_from_object(f"{module_name}.{attr_name}")

        with pytest.raises(ModuleNotFoundError) as exc:
            assert self.app.conf.broker_url is None

        assert module_name in exc.value.args[0]
        assert attr_name in exc.value.args[0]

    def test_config_from_cmdline(self):
        cmdline = [
            "task_always_eager=no",
            "result_backend=/dev/null",
            "worker_prefetch_multiplier=368",
            ".foobarstring=(string)300",
            ".foobarint=(int)300",
            'result_backend_transport_options=(dict){"foo": "bar"}',
        ]
        self.app.config_from_cmdline(cmdline, namespace="worker")
        assert not self.app.conf.task_always_eager
        assert self.app.conf.result_backend == "/dev/null"
        assert self.app.conf.worker_prefetch_multiplier == 368
        assert self.app.conf.worker_foobarstring == "300"
        assert self.app.conf.worker_foobarint == 300
        assert self.app.conf.result_backend_transport_options == {"foo": "bar"}

    def test_setting__broker_transport_options(self):

        _args = {"foo": "bar", "spam": "baz"}

        self.app.config_from_object(Bunch())
        assert self.app.conf.broker_transport_options == {"polling_interval": 0.1}

        self.app.config_from_object(Bunch(broker_transport_options=_args))
        assert self.app.conf.broker_transport_options == _args

    def test_Windows_log_color_disabled(self):
        self.app.IS_WINDOWS = True
        assert not self.app.log.supports_color(True)

    def test_WorkController(self):
        x = self.app.WorkController
        assert x.app is self.app

    def test_Worker(self):
        x = self.app.Worker
        assert x.app is self.app

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_AsyncResult(self):
        x = self.app.AsyncResult("1")
        assert x.app is self.app
        r = loads(dumps(x))
        # not set as current, so ends up as default app after reduce
        assert r.app is current_app._get_current_object()

    def test_get_active_apps(self):
        assert list(_state._get_active_apps())

        app1 = self.Celery()
        appid = id(app1)
        assert app1 in _state._get_active_apps()
        app1.close()
        del app1

        gc.collect()

        # weakref removed from list when app goes out of scope.
        with pytest.raises(StopIteration):
            next(app for app in _state._get_active_apps() if id(app) == appid)

    def test_config_from_envvar_more(self, key="CELERY_HARNESS_CFG1"):
        assert not self.app.config_from_envvar("HDSAJIHWIQHEWQU", force=True, silent=True)
        with pytest.raises(ImproperlyConfigured):
            self.app.config_from_envvar(
                "HDSAJIHWIQHEWQU",
                force=True,
                silent=False,
            )
        os.environ[key] = __name__ + ".object_config"
        assert self.app.config_from_envvar(key, force=True)
        assert self.app.conf["FOO"] == 1
        assert self.app.conf["BAR"] == 2

        os.environ[key] = "unknown_asdwqe.asdwqewqe"
        with pytest.raises(ImportError):
            self.app.config_from_envvar(key, silent=False)
        assert not self.app.config_from_envvar(key, force=True, silent=True)

        os.environ[key] = __name__ + ".dict_config"
        assert self.app.config_from_envvar(key, force=True)
        assert self.app.conf["FOO"] == 10
        assert self.app.conf["BAR"] == 20

    @patch("celery.bin.celery.celery")
    def test_start(self, mocked_celery):
        self.app.start()
        mocked_celery.main.assert_called()

    def test_get_broker_info(self):
        info = self.app.connection("redis://localhost").info()
        assert info["hostname"] == "localhost"

    def test_canvas(self):
        assert self.app._canvas.Signature

    def test_signature(self):
        sig = self.app.signature("foo", (1, 2))
        assert sig.app is self.app

    def test_timezone_none_set(self):
        self.app.conf.timezone = None
        self.app.conf.enable_utc = True
        assert self.app.timezone == timezone.utc
        del self.app.timezone
        self.app.conf.enable_utc = False
        assert self.app.timezone == timezone.local

    def test_use_local_timezone(self):
        self.app.conf.timezone = None
        self.app.conf.enable_utc = False

        self._clear_timezone_cache()
        try:
            assert isinstance(self.app.timezone, ZoneInfo)
        finally:
            self._clear_timezone_cache()

    @patch("celery.utils.time.get_localzone")
    def test_use_local_timezone_failure(self, mock_get_localzone):
        mock_get_localzone.side_effect = Exception("Failed to get local timezone")
        self.app.conf.timezone = None
        self.app.conf.enable_utc = False

        self._clear_timezone_cache()
        try:
            assert isinstance(self.app.timezone, LocalTimezone)
        finally:
            self._clear_timezone_cache()

    def _clear_timezone_cache(self):
        del self.app.timezone
        del timezone.local

    def test_uses_utc_timezone(self):
        self.app.conf.timezone = None
        self.app.conf.enable_utc = True
        assert self.app.uses_utc_timezone() is True

        self.app.conf.enable_utc = False
        del self.app.timezone
        assert self.app.uses_utc_timezone() is False

        self.app.conf.timezone = "US/Eastern"
        del self.app.timezone
        assert self.app.uses_utc_timezone() is False

        self.app.conf.timezone = "UTC"
        del self.app.timezone
        assert self.app.uses_utc_timezone() is True

    def test_compat_on_configure(self):
        _on_configure = Mock(name="on_configure")

        class CompatApp(Celery):
            def on_configure(self, *args, **kwargs):
                # on pypy3 if named on_configure the class function
                # will be called, instead of the mock defined above,
                # so we add the underscore.
                _on_configure(*args, **kwargs)

        with CompatApp(set_as_current=False) as app:
            app.loader = Mock()
            app.loader.conf = {}
            app._load_config()
            _on_configure.assert_called_with()

    def test_add_periodic_task(self):

        @self.app.task
        def add(x, y):
            pass

        assert not self.app.configured
        self.app.add_periodic_task(
            10,
            self.app.signature("add", (2, 2)),
            name="add1",
            expires=3,
        )
        assert self.app._pending_periodic_tasks
        assert not self.app.configured

        sig2 = add.s(4, 4)
        assert self.app.configured
        self.app.add_periodic_task(20, sig2, name="add2", expires=4)
        assert "add1" in self.app.conf.beat_schedule
        assert "add2" in self.app.conf.beat_schedule

    def test_add_periodic_task_expected_override(self):

        @self.app.task
        def add(x, y):
            pass

        sig = add.s(2, 2)
        self.app.add_periodic_task(10, sig, name="add1", expires=3)
        self.app.add_periodic_task(20, sig, name="add1", expires=3)
        assert "add1" in self.app.conf.beat_schedule
        assert len(self.app.conf.beat_schedule) == 1

    def test_add_periodic_task_unexpected_override(self, caplog):

        @self.app.task
        def add(x, y):
            pass

        sig = add.s(2, 2)
        self.app.add_periodic_task(10, sig, expires=3)
        self.app.add_periodic_task(20, sig, expires=3)

        assert len(self.app.conf.beat_schedule) == 1
        assert caplog.records[0].message == (
            "Periodic task key='tests.unit.app.test_app.add(2, 2)' shadowed a"
            " previous unnamed periodic task. Pass a name kwarg to"
            " add_periodic_task to silence this warning."
        )

    def test_bugreport(self):
        assert self.app.bugreport()

    def test_select_queues(self):
        self.app.amqp = Mock(name="amqp")
        self.app.select_queues({"foo", "bar"})
        self.app.amqp.queues.select.assert_called_with({"foo", "bar"})

    def test_Beat(self):
        from celery.apps.beat import Beat

        beat = self.app.Beat()
        assert isinstance(beat, Beat)

    def test_registry_cls(self):

        class TaskRegistry(self.app.registry_cls):
            pass

        class CustomCelery(type(self.app)):
            registry_cls = TaskRegistry

        app = CustomCelery(set_as_current=False)
        assert isinstance(app.tasks, TaskRegistry)

    def test_oid(self):
        # Test that oid is global value.
        oid1 = self.app.oid
        oid2 = self.app.oid
        uuid.UUID(oid1)
        uuid.UUID(oid2)
        assert oid1 == oid2

    def test_global_oid(self):
        # Test that oid is global value also within threads
        main_oid = self.app.oid
        uuid.UUID(main_oid)
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(lambda: self.app.oid)
        thread_oid = future.result()
        uuid.UUID(thread_oid)
        assert main_oid == thread_oid

    def test_thread_oid(self):
        # Test that thread_oid is global value in single thread.
        oid1 = self.app.thread_oid
        oid2 = self.app.thread_oid
        uuid.UUID(oid1)
        uuid.UUID(oid2)
        assert oid1 == oid2

    def test_backend(self):
        # Test that app.backend returns the same backend in single thread
        backend1 = self.app.backend
        backend2 = self.app.backend
        assert isinstance(backend1, Backend)
        assert isinstance(backend2, Backend)
        assert backend1 is backend2

    @pytest.mark.parametrize(
        "make_app",
        [partial(Celery, backend=Backend), BackendClassApp],
        ids=["backend_argument", "backend_cls"],
    )
    def test_backend_given_as_a_class(self, make_app):
        with make_app("backend-class", set_as_current=False) as app:
            assert type(app.backend) is Backend
            assert app.backend.app is app

    def test_setting_the_backend_to_none_builds_a_new_one(self):
        with self.Celery(set_as_current=False, backend="cache+memory://") as app:
            old = app.backend
            app._backend = None
            assert isinstance(app.backend, type(old))
            assert app.backend is not old

    @pytest.mark.parametrize("namespace, name", [(None, "override_backends"), ("CELERY", "CELERY_OVERRIDE_BACKENDS")])
    def test_override_backends_is_read_from_the_configuration(self, namespace, name):
        with self.Celery(set_as_current=False, backend="mine://") as app:
            app.config_from_object({name: {"mine": f"{Backend.__module__}:Backend"}}, namespace=namespace)
            assert type(app.backend) is Backend

    def test_thread_backend(self):
        # Test that app.backend returns the new backend for each thread
        main_backend = self.app.backend
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(lambda: self.app.backend)
        thread_backend = future.result()
        assert isinstance(main_backend, Backend)
        assert isinstance(thread_backend, Backend)
        assert main_backend is not thread_backend

    def test_thread_oid_is_local(self):
        # Test that thread_oid is local to thread.
        main_oid = self.app.thread_oid
        uuid.UUID(main_oid)
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(lambda: self.app.thread_oid)
        thread_oid = future.result()
        uuid.UUID(thread_oid)
        assert main_oid != thread_oid

    def test_thread_backend_thread_safe(self):
        # Should share the backend object across threads
        from concurrent.futures import ThreadPoolExecutor

        with self.Celery() as app:
            app.conf.update(result_backend_thread_safe=True)
            main_backend = app.backend
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(lambda: app.backend)

            thread_backend = future.result()
            assert isinstance(main_backend, Backend)
            assert isinstance(thread_backend, Backend)
            assert main_backend is thread_backend

    def test_send_task_without_ignore_result_leaves_it_to_the_task(self):
        with patch.object(self.app, "_send_task_message") as send:
            result = self.app.send_task("foo")
        assert send.call_args.args[2].headers["ignore_result"] is None
        assert not result.ignored

    async def test_asend_task_without_ignore_result_leaves_it_to_the_task(self):
        with patch.object(self.app.amqp, "asend_task_message") as send:
            await self.app.asend_task("foo")
        assert send.call_args.args[2].headers["ignore_result"] is None

    def test_send_task_passes_an_explicit_ignore_result(self):
        with patch.object(self.app, "_send_task_message") as send:
            result = self.app.send_task("foo", ignore_result=True)
        assert send.call_args.args[2].headers["ignore_result"] is True
        assert result.ignored

    def test_send_task_expire_as_string(self):
        try:
            self.app.send_task("foo", (1, 2), expires="2023-03-16T17:21:20.663973")
        except TypeError as e:
            pytest.fail(f"raise unexcepted error {e}")

    @pytest.mark.parametrize("as_string", [False, True], ids=["datetime", "string"])
    @pytest.mark.parametrize(
        ("now", "expires", "expected_expiration"),
        [
            pytest.param(
                datetime(2026, 3, 8, 1, 30, tzinfo=ZoneInfo("America/New_York")),
                datetime(2026, 3, 8, 4, 0, tzinfo=ZoneInfo("America/New_York")),
                90 * 60,
                id="spring-forward",
            ),
            pytest.param(
                datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=0),
                datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=1),
                60 * 60,
                id="fall-back",
            ),
            pytest.param(
                datetime(2026, 11, 1, 1, 15, tzinfo=ZoneInfo("America/New_York"), fold=1),
                datetime(2026, 11, 1, 1, 45, tzinfo=ZoneInfo("America/New_York"), fold=0),
                0,
                id="past-during-fall-back",
            ),
            pytest.param(
                datetime(2026, 3, 8, 1, 30, tzinfo=ZoneInfo("America/New_York")),
                datetime(2026, 3, 8, 8, 0),
                90 * 60,
                id="naive-expiration-is-utc",
            ),
        ],
    )
    def test_send_task_expiration_across_dst(self, as_string, now, expires, expected_expiration):
        # The expiration becomes the AMQP message TTL, so it has to be elapsed time.
        self.app.amqp = Mock(name="amqp")
        self.app.amqp.router.route.return_value = {}
        self.app.now = Mock(return_value=now)

        with patch.object(self.app, "_send_task_message") as send_message:
            self.app.send_task("foo", (1, 2), expires=expires.isoformat() if as_string else expires)

        assert send_message.call_args.kwargs["expiration"] == expected_expiration


class test_duplicate_task_names:
    """Two callables under one task name collapsed into one task unnoticed."""

    def scaler(self, factor, **options):
        @self.app.task(shared=False, **options)
        def scale(x):
            return x * factor

        return scale

    @pytest.mark.parametrize("lazy", [True, False], ids=["on_first_use", "at_decoration"])
    def test_a_second_function_under_a_taken_name_warns_once_at_the_caller(self, lazy):
        with pytest.warns(DuplicateTaskNameWarning) as record:
            tasks = [self.scaler(factor, lazy=lazy) for factor in (2, 3, 4)]
            assert len({task.name for task in tasks}) == 1

        duplicates = [w for w in record if w.category is DuplicateTaskNameWarning]
        assert len(duplicates) == 1
        assert tasks[0].name in str(duplicates[0].message)
        assert duplicates[0].filename == __file__

    @pytest.mark.parametrize("options", [{}, {"bind": True}, {"pydantic": True}], ids=["plain", "bind", "pydantic"])
    def test_registering_the_same_function_again_stays_quiet(self, options):
        def double(x):
            return x * 2

        with warnings.catch_warnings():
            warnings.simplefilter("error", DuplicateTaskNameWarning)
            first = self.app.task(double, shared=False, lazy=False, **options)
            second = self.app.task(double, shared=False, lazy=False, **options)

        assert second is first

    def test_an_app_on_another_apps_registry_stays_quiet(self):
        registry = self.app.tasks

        with warnings.catch_warnings():
            warnings.simplefilter("error", DuplicateTaskNameWarning)
            with self.Celery(tasks=registry) as other:
                other.finalize()

    def test_register_task_warns_when_a_different_class_replaces_the_task(self):
        class First(Task):
            name = "t.duplicate"

            def run(self):
                return "first"

        class Second(Task):
            name = "t.duplicate"

            def run(self):
                return "second"

        self.app.register_task(First)
        with warnings.catch_warnings():
            warnings.simplefilter("error", DuplicateTaskNameWarning)
            self.app.register_task(First)

        with pytest.warns(DuplicateTaskNameWarning, match="t.duplicate"):
            self.app.register_task(Second)

    def test_register_task_on_another_apps_registry_stays_quiet(self):
        class First(Task):
            name = "t.duplicate"

        class Second(Task):
            name = "t.duplicate"

        self.app.register_task(First)
        with self.Celery(tasks=self.app.tasks) as other:
            other.finalize()
            with warnings.catch_warnings():
                warnings.simplefilter("error", DuplicateTaskNameWarning)
                other.register_task(Second)


class test_countdown_on_a_quorum_queue:
    """countdown and eta with a quorum queue reached a stub that raised.

    Native delayed delivery routes the message through a chain of RabbitMQ
    delay exchanges, which this fork does not build. What is left is the eta
    header, which the worker holds the message on until.
    """

    def _app(self):
        app = self.Celery(set_as_current=False, broker="amqp://guest@localhost//")
        app.conf.task_queues = [
            Queue(
                "q",
                Exchange("topic-ex", type="topic"),
                routing_key="q",
                queue_arguments={"x-queue-type": "quorum"},
            ),
        ]

        @app.task(name="t.quorum", shared=False)
        def t():
            pass

        return app

    @pytest.mark.parametrize(
        "options",
        [{"countdown": 30}, {"eta": datetime(2030, 1, 1, tzinfo=UTC)}],
        ids=["countdown", "eta"],
    )
    def test_it_publishes_to_the_queue_with_an_eta(self, options):
        app = self._app()

        with patch.object(app, "_send_task_message") as send:
            app.send_task("t.quorum", queue="q", **options)

        message = send.call_args.args[2]
        assert message.headers["eta"]
        assert send.call_args.kwargs["queue"].name == "q"


class test_send_task_exec_options:
    """`send_task("name")` picks up the options the task declares for itself.

    Until upstream fbd01579c the task's own serializer, queue, compression and
    so on only applied through `apply_async`; calling the same task by name
    silently fell back to the app defaults (upstream #8542).
    """

    def _send(self, name, **kwargs):
        """Send by name with the broker stubbed out, and report what was built."""
        self.app.finalize()
        router = Mock(name="router")
        router.route.side_effect = lambda options, *args, **kw: options
        self.app.amqp = Mock(name="amqp")
        with patch.object(self.app, "_send_task_message") as send_message:
            self.app.send_task(name, (1,), router=router, **kwargs)
        message = self.app.amqp.create_task_message
        message.assert_called_once()
        # Named parameters rather than positional indexes, so this does not
        # break the next time a field is inserted into as_task_v2.
        bound = inspect.signature(AMQP.as_task_v2).bind(None, *message.call_args.args, **message.call_args.kwargs)
        return bound.arguments, message.call_args.kwargs, send_message.call_args.kwargs

    def test_serializer_comes_from_the_task(self):
        @self.app.task(name="t.serializer", serializer="json", shared=False)
        def t():
            pass

        self.app.conf.task_serializer = "msgpack"
        _, _, published = self._send("t.serializer")
        assert published["serializer"] == "json"

    def test_explicit_serializer_beats_the_task(self):
        @self.app.task(name="t.serializer2", serializer="json", shared=False)
        def t():
            pass

        _, _, published = self._send("t.serializer2", serializer="pickle")
        assert published["serializer"] == "pickle"

    def test_a_name_this_process_does_not_know_still_sends(self):
        # The whole point of send_task is naming a task that lives elsewhere.
        _, _, published = self._send("not.registered.anywhere")
        assert "serializer" not in published

    @pytest.mark.parametrize("options, priority", [({}, 7), ({"priority": 0}, 0), ({"priority": 3}, 3)])
    def test_a_name_this_process_does_not_know_gets_the_default_priority(self, options, priority):
        self.app.conf.task_default_priority = 7
        _, _, published = self._send("not.registered.anywhere", **options)
        assert published["priority"] == priority

    def test_it_does_not_finalize_the_app(self):
        # Looking the name up must not force finalization, which would raise
        # under autofinalize=False.
        app = self.Celery(set_as_current=False, autofinalize=False)
        app.conf.broker_url = "memory://"
        app.amqp = Mock(name="amqp")
        router = Mock(name="router")
        router.route.side_effect = lambda options, *args, **kw: options
        with patch.object(app, "_send_task_message"):
            app.send_task("not.registered.anywhere", (1,), router=router)
        assert not app.finalized

    @pytest.mark.parametrize("option", ["time_limit", "soft_time_limit", "expires"])
    def test_task_level_value_is_used_and_not_duplicated(self, option):
        # These three are named parameters of as_task_v2 *and* keys in
        # _get_exec_options(), so before the fix this was "got multiple values
        # for argument".
        @self.app.task(name=f"t.{option}", shared=False, **{option: 300})
        def t():
            pass

        arguments, as_kwargs, _ = self._send(f"t.{option}")
        assert arguments[option] == 300
        assert option not in as_kwargs

    @pytest.mark.parametrize("option", ["time_limit", "soft_time_limit", "expires"])
    def test_explicit_value_beats_the_task(self, option):
        @self.app.task(name=f"t.{option}.override", shared=False, **{option: 300})
        def t():
            pass

        arguments, _, _ = self._send(f"t.{option}.override", **{option: 60})
        assert arguments[option] == 60

    @pytest.mark.parametrize("option", ["time_limit", "soft_time_limit", "expires"])
    def test_explicit_none_clears_the_task_value(self, option):
        # This is why the defaults are a sentinel and not None: otherwise
        # "clear the task's 300" is indistinguishable from "did not say".
        @self.app.task(name=f"t.{option}.clear", shared=False, **{option: 300})
        def t():
            pass

        arguments, _, _ = self._send(f"t.{option}.clear", **{option: None})
        assert arguments[option] is None

    def test_apply_async_is_left_alone(self):
        # apply_async merges exec options itself and then passes task_type, so
        # merging again here would clobber whatever it just decided.
        @self.app.task(name="t.viaapply", shared=False, time_limit=300)
        def t(x):
            pass

        self.app.finalize()
        with patch.object(self.app, "send_task") as send_task:
            t.apply_async((1,), time_limit=60)
        assert send_task.call_args.kwargs["time_limit"] == 60
        # Non-None task_type is what tells _prepare_task_message to skip.
        assert send_task.call_args.kwargs["task_type"].name == "t.viaapply"

    def test_a_class_left_in_the_registry_is_skipped(self):
        # `_get_exec_options` is an unbound function on a class, so calling it
        # would raise. Registered names normally hold instances.
        self.app.finalize()
        with patch.dict(self.app._tasks, {"t.raw.class": Task}):
            _, _, published = self._send("t.raw.class")
        assert "serializer" not in published


class test_broker_connection_reuse:
    """One broker connection per app and event loop, not one per message.

    `_asend_task_message` used to call `connection_for_write()` itself, and the
    sync path ran it through `async_to_sync`, which builds a throwaway loop per
    call. A transport belongs to the loop that opened it, so every published
    message opened a connection and abandoned it unclosed.
    """

    def _counting_connect(self, connected):
        real_connect = Connection._connect

        async def connect(conn, *args):
            connected.append(conn)
            await real_connect(conn, *args)

        return patch.object(Connection, "_connect", connect)

    def _app(self, name):
        app = self.Celery(set_as_current=False, broker="memory://")

        @app.task(name=name, shared=False)
        def t():
            pass

        return app

    def test_repeated_sync_sends_share_one_connection(self):
        app = self._app("t.reuse.sync")
        connected = []

        with self._counting_connect(connected):
            for _ in range(3):
                app.send_task("t.reuse.sync")

        assert len(connected) == 1
        assert len(app._async_connections) == 1

    async def test_repeated_async_sends_share_one_connection(self):
        app = self._app("t.reuse.async")
        connected = []

        with self._counting_connect(connected):
            for _ in range(3):
                await app.asend_task("t.reuse.async")

        assert len(connected) == 1
        assert app._async_connections[asyncio.get_running_loop()] is connected[0]

    async def test_a_caller_with_its_own_loop_gets_its_own_connection(self):
        # Not an inefficiency to fix later: a transport opened on the
        # background loop cannot be driven from this one.
        app = self._app("t.reuse.both")
        await app.asend_task("t.reuse.both")
        await asyncio.to_thread(app.send_task, "t.reuse.both")

        assert len(app._async_connections) == 2

    def test_a_closing_loop_hands_its_connection_back(self):
        # A cached connection outliving its loop leaks a socket nothing can
        # close, one per asyncio.run().
        app = self._app("t.reuse.loop")
        connected = []

        with self._counting_connect(connected):
            asyncio.run(app.asend_task("t.reuse.loop"))

        assert len(connected) == 1
        assert not connected[0].is_connected
        assert not app._async_connections

    def test_nothing_is_kept_for_a_loop_that_was_closed_by_hand(self):
        app = self._app("t.reuse.by_hand")
        app.conf.task_send_sent_event = True

        loops = [asyncio.new_event_loop() for _ in range(3)]
        for loop in loops:
            loop.run_until_complete(app.asend_task("t.reuse.by_hand"))
            loop.close()

        assert list(app._async_connections) == loops[-1:]
        assert list(app._async_connection_guards) == loops[-1:]
        assert list(app.amqp._event_dispatchers) == loops[-1:]

    def test_send_task_publishes_on_the_connection_it_is_given(self):
        app = self._app("t.reuse.given")
        given = app.connection_for_write()
        connected = []

        with self._counting_connect(connected):
            app.send_task("t.reuse.given", connection=given)

        assert connected == [given]
        assert not app._async_connections

    async def test_asend_task_publishes_on_the_connection_it_is_given(self):
        app = self._app("t.reuse.agiven")
        given = app.connection_for_write()
        connected = []

        with self._counting_connect(connected):
            await app.asend_task("t.reuse.agiven", connection=given)

        assert connected == [given]
        assert not app._async_connections

    async def test_the_retry_policy_covers_the_first_connect(self):
        app = self._app("t.reuse.down")
        app.conf.task_publish_retry_policy = {"max_retries": 3, "interval_start": 0, "interval_step": 0}
        failures = [KombuConnectionError("broker down"), KombuConnectionError("broker down")]
        connect = MemoryTransport.connect

        async def flaky_connect(transport):
            if failures:
                raise failures.pop()
            return await connect(transport)

        with patch.object(MemoryTransport, "connect", flaky_connect):
            await app.asend_task("t.reuse.down")

        assert not failures
        channel = await app.async_connection.default_channel()
        assert await channel.get("celery", no_ack=True) is not None

    def test_send_task_publishes_with_the_producer_it_is_given(self):
        app = self._app("t.reuse.producer")
        given = app.amqp.Producer(app.connection_for_write())

        with patch.object(given, "publish") as publish:
            app.send_task("t.reuse.producer", producer=given)

        publish.assert_awaited_once()

    def test_a_group_publishes_with_the_producer_it_is_given(self):
        app = self._app("t.reuse.group")
        given = app.amqp.Producer(app.connection_for_write())

        with patch.object(given, "publish") as publish:
            group([app.signature("t.reuse.group")] * 2).apply_async(producer=given)

        assert publish.await_count == 2

    async def test_an_async_group_publishes_with_the_producer_it_is_given(self):
        app = self._app("t.reuse.agroup")
        given = app.amqp.Producer(app.connection_for_write())
        published = []

        with patch.object(app.amqp, "asend_task_message") as send:
            send.side_effect = lambda producer, *a, **kw: published.append(producer)
            await group([app.signature("t.reuse.agroup")] * 2).aapply_async(producer=given)

        assert published == [given, given]

    def test_close_hands_the_connection_back(self):
        app = self._app("t.reuse.close")
        app.send_task("t.reuse.close")
        connection = next(iter(app._async_connections.values()))

        # Closing is a coroutine and has to run on the loop that owns the
        # transport, so `close()` hands it over and waits for it there.
        app.close()

        assert not connection.is_connected
        assert not app._async_connections


class test_connection_options:
    """What reaches the transport when a connection is built."""

    def _app(self, broker, **conf):
        app = self.Celery(set_as_current=False, broker=broker)
        app.conf.update(conf)
        return app

    def test_the_heartbeat_setting_reaches_an_amqp_connection(self):
        app = self._app("amqp://guest:guest@h:5672//", broker_heartbeat=17)
        assert app.connection_for_write()._transport_options["heartbeat"] == 17

    def test_an_explicit_heartbeat_wins_over_the_setting(self):
        app = self._app("amqp://guest:guest@h:5672//", broker_heartbeat=17)
        assert app.connection(heartbeat=3)._transport_options["heartbeat"] == 3

    def test_transport_options_win_over_the_setting(self):
        app = self._app(
            "amqp://guest:guest@h:5672//",
            broker_heartbeat=17,
            broker_transport_options={"heartbeat": 5},
        )
        assert app.connection_for_write()._transport_options["heartbeat"] == 5

    @pytest.mark.parametrize(
        ("query", "settings", "expected"),
        [
            ("?heartbeat=20", {}, "20"),
            ("?heartbeat=0", {"broker_heartbeat": 30}, "0"),
            ("?heartbeat=20", {"broker_transport_options": {"heartbeat": 5}}, "20"),
            ("", {"broker_heartbeat": 0}, "0"),
        ],
    )
    def test_the_heartbeat_of_the_url_wins_over_the_setting(self, query, settings, expected):
        app = self._app(f"amqp://guest:guest@h:5672//{query}", **settings)
        connection = app.connection_for_read(heartbeat=app.conf.broker_heartbeat)  # As the worker does.
        url, _ = AMQPTransport(connection._url, **connection._transport_options)._connect_arguments()
        assert parse_qs(urlsplit(url).query)["heartbeat"] == [expected]

    def test_the_heartbeat_of_one_url_is_not_for_the_others(self):
        app = self._app("amqp://a//?heartbeat=20;amqp://b//", broker_heartbeat=30)
        connection = app.connection_for_write()
        heartbeats = [
            parse_qs(urlsplit(AMQPTransport(url, **connection._transport_options)._connect_arguments()[0]).query)
            for url in connection.alt
        ]
        assert heartbeats == [{"heartbeat": ["20"]}, {"heartbeat": ["30"]}]

    def test_a_redis_connection_is_left_without_a_heartbeat(self):
        # Redis has no protocol-level heartbeat, and its transport hands
        # every option it does not know to redis-py, which rejects this one.
        app = self._app("redis://h:6379/13", broker_heartbeat=17)
        assert "heartbeat" not in app.connection_for_write()._transport_options

    def test_the_url_carries_the_credentials(self):
        app = self._app("amqp://me:s3cret@h:5672/vhost")
        assert app.connection_for_write().as_uri(include_password=True) == "amqp://me:s3cret@h:5672/vhost"

    def test_a_read_connection_uses_the_read_url(self):
        app = self._app("amqp://h//", broker_read_url="amqp://reader//")
        assert app.connection_for_read().as_uri() == "amqp://reader//"

    @pytest.mark.parametrize("broker", [["memory://a/", "memory://b/"], "memory://a/;memory://b/"])
    def test_several_broker_urls_are_for_failover(self, broker):
        app = self._app(broker, broker_failover_strategy=lambda urls: iter([None, "memory://z/"]))
        for conn in (app.connection(), app.connection_for_read(), app.connection_for_write()):
            assert conn.alt == ["memory://a/", "memory://b/"]
            conn.maybe_switch_next()
            assert conn.as_uri() == "memory://z/"

    def test_a_missing_broker_url_says_how_to_set_one(self):
        with pytest.raises(ImproperlyConfigured, match="broker_url"):
            Celery(set_as_current=False).send_task("t")


class test_unreachable_broker:
    @pytest.fixture
    def redis_app(self):
        app = Celery(set_as_current=False, broker="redis://:secret@127.0.0.1:1/0")
        app.conf.task_publish_retry_policy = {"max_retries": 0}
        return app

    @pytest.mark.parametrize(
        "use",
        [
            lambda app, task: task.delay(),
            lambda app, task: task.apply_async(retry=False),
            lambda app, task: asyncio.run(task.adelay()),
            lambda app, task: app.control.ping(timeout=0.1),
            lambda app, task: app.control.inspect(timeout=0.1).stats(),
            lambda app, task: app.control.purge(),
            lambda app, task: app.connection().__enter__(),
            lambda app, task: asyncio.run(app.connection().ensure_connection(max_retries=0)),
        ],
    )
    def test_raises_the_operational_error_of_the_task(self, redis_app, use):
        @redis_app.task
        def t():
            pass

        with pytest.raises(t.OperationalError, match="127.0.0.1:1") as raised:
            use(redis_app, t)
        assert isinstance(raised.value.__cause__, redis_app.connection().connection_errors)
        assert "secret" not in str(raised.value)


class test_publish_signals:
    def test_a_receiver_can_send_a_task_from_the_thread_of_the_caller(self):
        app = Celery(set_as_current=False, broker="memory://")
        threads = []

        def record(sender, headers, **kwargs):
            if sender == "t.outer":
                threads.append(threading.current_thread())
                headers["added"] = "yes"
                app.send_task("t.nested", queue="signals")

        before_task_publish.connect(record)
        after_task_publish.connect(record)
        try:
            app.send_task("t.outer", queue="signals")
        finally:
            before_task_publish.disconnect(record)
            after_task_publish.disconnect(record)

        assert threads == [threading.current_thread()] * 2

        async def read():
            async with app.connection_for_read() as conn:
                channel = await conn.default_channel()
                return [(await channel.get("signals", no_ack=True)).headers for _ in range(3)]

        headers = asyncio.run(read())
        assert [h["task"] for h in headers] == ["t.nested", "t.outer", "t.nested"]
        assert headers[1]["added"] == "yes"

    async def test_nothing_is_announced_for_a_task_that_a_running_loop_refuses(self):
        announced = []

        def record(sender, **kwargs):
            announced.append(sender)

        before_task_publish.connect(record)
        try:
            with pytest.raises(RuntimeError, match="asend_task"):
                self.app.send_task("t.refused")
        finally:
            before_task_publish.disconnect(record)

        assert announced == []


class test_overridden_send_task:
    async def test_it_also_sends_what_an_async_caller_sends(self):
        class TenantApp(Celery):
            def send_task(self, name, args=None, kwargs=None, **options):
                headers = {"tenant": "acme", "seen": sorted(options)}
                return super().send_task(name, args, kwargs, headers=headers, **options)

        app = TenantApp(set_as_current=False, broker="memory://")
        connection = app.connection_for_write()

        result = await app.asend_task("t.tenant", (1,), connection=connection, queue="tenant")

        message = await (await connection.default_channel()).get("tenant", no_ack=True)
        assert message.headers["id"] == result.id
        assert message.headers["tenant"] == "acme"
        assert message.headers["seen"] == ["connection", "queue"]

    @pytest.mark.parametrize("variant", ["sync", "async"])
    async def test_it_can_send_with_asend_task(self, variant):
        calls = []

        class SyncApp(Celery):
            def send_task(self, *args, **kwargs):
                assert not calls
                calls.append("sync")
                return asyncio.run(self.asend_task(*args, **kwargs))

        class AsyncApp(Celery):
            async def send_task(self, *args, **kwargs):
                assert not calls
                calls.append("async")
                return await self.asend_task(*args, **kwargs)

        app = (SyncApp if variant == "sync" else AsyncApp)(set_as_current=False, broker="memory://")

        result = await app.asend_task("t.sends", task_id="sent")

        assert (calls, result.id) == ([variant], "sent")

    async def test_it_leaves_the_threads_of_the_loop_to_the_publish(self, monkeypatch):
        async def look_up_the_host(transport):
            try:
                await asyncio.wait_for(asyncio.to_thread(int), 1)
            except TimeoutError:
                raise AssertionError("no thread left for the publish") from None

        class TenantApp(Celery):
            def send_task(self, *args, **kwargs):
                return super().send_task(*args, **kwargs)

        monkeypatch.setattr(MemoryTransport, "connect", look_up_the_host)
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))

        await TenantApp(set_as_current=False, broker="memory://").asend_task("t")


class test_first_use_by_several_threads:
    def _run(self, *functions):
        with ThreadPoolExecutor(len(functions)) as pool:
            return [future.result() for future in [pool.submit(fun) for fun in functions]]

    def test_the_configuration_is_loaded_once(self):
        app = Celery(set_as_current=False)
        app.config_from_object({"broker_url": "memory://configured"})
        app.add_defaults(lambda: {"from_defaults": 1})
        loaded = []

        def load_slowly(**kwargs):
            loaded.append(1)
            time.sleep(0.1)

        app.on_configure.connect(load_slowly)
        seen = self._run(*[lambda: (app.conf.broker_url, app.conf.from_defaults)] * 4)

        assert seen == [("memory://configured", 1)] * 4
        assert loaded == [1]

    def test_a_receiver_can_send_a_task_when_the_configuration_is_loaded(self):
        app = Celery(set_as_current=False)
        app.config_from_object({"broker_url": "memory://"})
        sent = []

        def send(**kwargs):
            sent.append(app.send_task("t.configured"))

        app.on_after_configure.connect(send)
        assert app.conf.broker_url == "memory://"
        assert len(sent) == 1

    def test_a_lazy_task_is_created_once(self):
        app = Celery(set_as_current=False)
        together = threading.Barrier(2)
        type_checker = app.type_checker

        def check_together(fun, **kwargs):
            if fun.__name__ == "lazy":
                together.wait(timeout=5)
            return type_checker(fun, **kwargs)

        app.type_checker = check_together

        @app.task(shared=False)
        def lazy():
            pass

        first, second = self._run(lazy._get_current_object, lazy._get_current_object)

        assert first is second is app.tasks[lazy.name]


def test_close_closes_the_result_backend():
    app = Celery(set_as_current=False, backend="cache+memory://")
    backend = app.backend
    with patch.object(backend, "close", create=True) as close:
        app.close()
    close.assert_called_once_with()
    assert app.backend is not backend


class test_defaults:
    def test_strtobool(self):
        for s in ("false", "no", "0"):
            assert not defaults.strtobool(s)
        for s in ("true", "yes", "1"):
            assert defaults.strtobool(s)
        with pytest.raises(TypeError):
            defaults.strtobool("unsure")


class test_debugging_utils:
    def test_enable_disable_trace(self):
        try:
            _app.enable_trace()
            assert _state.app_or_default == _state._app_or_default_trace
            _app.disable_trace()
            assert _state.app_or_default == _state._app_or_default
        finally:
            _app.disable_trace()


class test_pyimplementation:
    def test_platform_python_implementation(self):
        with conftest.platform_pyimp(lambda: "Xython"):
            assert pyimplementation() == "Xython"


class test_shared_task:
    def test_applied_twice_raises(self):
        with pytest.raises(TypeError, match="more than once"):

            @shared_task
            @shared_task
            def foo():
                return 42

        with pytest.raises(TypeError, match="more than once"):

            @shared_task(name="xproj.foo")
            @shared_task()
            def bar():
                return 42

    def test_can_wrap_app_task(self):
        with self.Celery("xproj", set_as_current=True) as xproj:
            xproj.conf.task_always_eager = True

            @shared_task
            @xproj.task
            def mul(x, y):
                return x * y

            assert mul.delay(2, 3).get() == 6

    def test_registers_to_all_apps(self):
        with self.Celery("xproj", set_as_current=True) as xproj:
            xproj.finalize()

            @shared_task
            def foo():
                return 42

            @shared_task()
            def bar():
                return 84

            assert foo.app is xproj
            assert bar.app is xproj
            assert foo._get_current_object()

            with self.Celery("yproj", set_as_current=True) as yproj:
                assert foo.app is yproj
                assert bar.app is yproj

                @shared_task()
                def baz():
                    return 168

                assert baz.app is yproj
