import asyncio
import logging
import socket
import tempfile
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest.mock import ANY, MagicMock, Mock, patch, sentinel

import pytest
from kombu import Producer
from kombu.exceptions import EncodeError

from celery import Task, chain, group, states, uuid
from celery.app.task import _DEPRECATED_ROUTING_ATTRS, _reprtask
from celery.app.trace import build_async_tracer, build_tracer
from celery.backends.asynchronous import AsyncBackendMixin
from celery.canvas import StampingVisitor, signature
from celery.contrib.testing.mocks import ContextMock
from celery.contrib.testing.worker import start_worker
from celery.exceptions import CDeprecationWarning, Ignore, ImproperlyConfigured, Replaced, Retry
from celery.result import AsyncResult, EagerResult
from celery.signals import after_task_publish
from celery.utils.serialization import UnpickleableExceptionWrapper

try:
    from urllib.error import HTTPError
except ImportError:
    from urllib2 import HTTPError


def return_True(*args, **kwargs):
    # Task run functions can't be closures/lambdas, as they're pickled.
    return True


class MockApplyTask(Task):
    abstract = True
    applied = 0

    def run(self, x, y):
        return x * y

    def apply_async(self, *args, **kwargs):
        self.applied += 1


class TaskWithPriority(Task):
    priority = 10


class TaskWithRetry(Task):
    autoretry_for = (TypeError,)
    retry_kwargs = {"max_retries": 5}
    retry_backoff = True
    retry_backoff_max = 700
    retry_jitter = False


class TaskWithRetryButForTypeError(Task):
    autoretry_for = (Exception,)
    dont_autoretry_for = (TypeError,)
    retry_kwargs = {"max_retries": 5}
    retry_backoff = True
    retry_backoff_max = 700
    retry_jitter = False


class TasksCase:
    def setup_method(self):
        self.mytask = self.app.task(shared=False)(return_True)

        @self.app.task(bind=True, count=0, shared=False)
        def increment_counter(self, increment_by=1):
            self.count += increment_by or 1
            return self.count

        self.increment_counter = increment_counter

        @self.app.task(shared=False)
        def raising():
            raise KeyError("foo")

        self.raising = raising

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False)
        def retry_task(self, arg1, arg2, kwarg=1, max_retries=None, care=True):
            self.iterations += 1
            rmax = self.max_retries if max_retries is None else max_retries

            assert repr(self.request)
            retries = self.request.retries
            if care and retries >= rmax:
                return arg1
            else:
                raise self.retry(countdown=0, max_retries=rmax)

        self.retry_task = retry_task

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False)
        def retry_task_noargs(self, **kwargs):
            self.iterations += 1

            if self.request.retries >= 3:
                return 42
            else:
                raise self.retry(countdown=0)

        self.retry_task_noargs = retry_task_noargs

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False)
        def retry_task_return_without_throw(self, **kwargs):
            self.iterations += 1
            try:
                if self.request.retries >= 3:
                    return 42
                else:
                    raise Exception("random code exception")
            except Exception as exc:
                return self.retry(exc=exc, throw=False)

        self.retry_task_return_without_throw = retry_task_return_without_throw

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False)
        def retry_task_return_with_throw(self, **kwargs):
            self.iterations += 1
            try:
                if self.request.retries >= 3:
                    return 42
                else:
                    raise Exception("random code exception")
            except Exception as exc:
                return self.retry(exc=exc, throw=True)

        self.retry_task_return_with_throw = retry_task_return_with_throw

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False, autoretry_for=(Exception,))
        def retry_task_auto_retry_with_single_new_arg(self, ret=None, **kwargs):
            if ret is None:
                return self.retry(exc=Exception("I have filled now"), args=["test"], kwargs=kwargs)
            else:
                return ret

        self.retry_task_auto_retry_with_single_new_arg = retry_task_auto_retry_with_single_new_arg

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False)
        def retry_task_auto_retry_with_new_args(self, ret=None, place_holder=None, **kwargs):
            if ret is None:
                return self.retry(args=[place_holder, place_holder], kwargs=kwargs)
            else:
                return ret

        self.retry_task_auto_retry_with_new_args = retry_task_auto_retry_with_new_args

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False, autoretry_for=(Exception,))
        def retry_task_auto_retry_exception_with_new_args(self, ret=None, place_holder=None, **kwargs):
            if ret is None:
                return self.retry(exc=Exception("I have filled"), args=[place_holder, place_holder], kwargs=kwargs)
            else:
                return ret

        self.retry_task_auto_retry_exception_with_new_args = retry_task_auto_retry_exception_with_new_args

        @self.app.task(bind=True, max_retries=10, iterations=0, shared=False, autoretry_for=(Exception,))
        def retry_task_max_retries_override(self, **kwargs):
            # Test for #6436
            self.iterations += 1
            if self.iterations == 3:
                # I wanna force fail here cause i have enough
                self.retry(exc=MyCustomException, max_retries=0)
            self.retry(exc=MyCustomException)

        self.retry_task_max_retries_override = retry_task_max_retries_override

        @self.app.task(bind=True, max_retries=0, iterations=0, shared=False, autoretry_for=(Exception,))
        def retry_task_explicit_exception(self, **kwargs):
            # Test for #6436
            self.iterations += 1
            raise MyCustomException()

        self.retry_task_explicit_exception = retry_task_explicit_exception

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False)
        def retry_task_raise_without_throw(self, **kwargs):
            self.iterations += 1
            try:
                if self.request.retries >= 3:
                    return 42
                else:
                    raise Exception("random code exception")
            except Exception as exc:
                raise self.retry(exc=exc, throw=False)

        self.retry_task_raise_without_throw = retry_task_raise_without_throw

        @self.app.task(bind=True, max_retries=3, iterations=0, base=MockApplyTask, shared=False)
        def retry_task_mockapply(self, arg1, arg2, kwarg=1):
            self.iterations += 1

            retries = self.request.retries
            if retries >= 3:
                return arg1
            raise self.retry(countdown=0)

        self.retry_task_mockapply = retry_task_mockapply

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False)
        def retry_task_customexc(self, arg1, arg2, kwarg=1, **kwargs):
            self.iterations += 1

            retries = self.request.retries
            if retries >= 3:
                return arg1 + kwarg
            else:
                try:
                    raise MyCustomException("Elaine Marie Benes")
                except MyCustomException as exc:
                    kwargs.update(kwarg=kwarg)
                    raise self.retry(countdown=0, exc=exc)

        self.retry_task_customexc = retry_task_customexc

        @self.app.task(bind=True, max_retries=3, iterations=0, shared=False)
        def retry_task_unpickleable_exc(self, foo, bar):
            self.iterations += 1
            raise self.retry(countdown=0, exc=UnpickleableException(foo, bar))

        self.retry_task_unpickleable_exc = retry_task_unpickleable_exc

        @self.app.task(bind=True, autoretry_for=(ZeroDivisionError,), shared=False)
        def autoretry_task_no_kwargs(self, a, b):
            self.iterations += 1
            return a / b

        self.autoretry_task_no_kwargs = autoretry_task_no_kwargs

        @self.app.task(bind=True, autoretry_for=(ZeroDivisionError,), retry_kwargs={"max_retries": 5}, shared=False)
        def autoretry_task(self, a, b):
            self.iterations += 1
            return a / b

        self.autoretry_task = autoretry_task

        @self.app.task(
            bind=True,
            autoretry_for=(ArithmeticError,),
            dont_autoretry_for=(ZeroDivisionError,),
            retry_kwargs={"max_retries": 5},
            shared=False,
        )
        def autoretry_arith_task(self, a, b):
            self.iterations += 1
            return a / b

        self.autoretry_arith_task = autoretry_arith_task

        @self.app.task(bind=True, base=TaskWithRetry, shared=False)
        def autoretry_for_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.autoretry_for_from_base_task = autoretry_for_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, autoretry_for=(ZeroDivisionError,), shared=False)
        def override_autoretry_for_from_base_task(self, a, b):
            self.iterations += 1
            return a / b

        self.override_autoretry_for = override_autoretry_for_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, shared=False)
        def retry_kwargs_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.retry_kwargs_from_base_task = retry_kwargs_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, retry_kwargs={"max_retries": 2}, shared=False)
        def override_retry_kwargs_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.override_retry_kwargs = override_retry_kwargs_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, shared=False)
        def retry_backoff_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.retry_backoff_from_base_task = retry_backoff_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, retry_backoff=False, shared=False)
        def override_retry_backoff_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.override_retry_backoff = override_retry_backoff_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, shared=False)
        def retry_backoff_max_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.retry_backoff_max_from_base_task = retry_backoff_max_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, retry_backoff_max=16, shared=False)
        def override_retry_backoff_max_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.override_backoff_max = override_retry_backoff_max_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, shared=False)
        def retry_backoff_jitter_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.retry_backoff_jitter_from_base = retry_backoff_jitter_from_base_task

        @self.app.task(bind=True, base=TaskWithRetry, retry_jitter=True, shared=False)
        def override_backoff_jitter_from_base_task(self, a, b):
            self.iterations += 1
            return a + b

        self.override_backoff_jitter = override_backoff_jitter_from_base_task

        @self.app.task(bind=True)
        def task_check_request_context(self):
            assert self.request.hostname == socket.gethostname()

        self.task_check_request_context = task_check_request_context

        @self.app.task(ignore_result=True)
        def task_with_ignored_result():
            pass

        self.task_with_ignored_result = task_with_ignored_result

        @self.app.task(bind=True)
        def task_called_by_other_task(self):
            pass

        @self.app.task(bind=True)
        def task_which_calls_other_task(self):
            # Couldn't find a better way to mimic an apply_async()
            # request with set priority
            self.request.delivery_info["priority"] = 5

            task_called_by_other_task.delay()

        self.task_which_calls_other_task = task_which_calls_other_task

        @self.app.task(bind=True)
        def task_replacing_another_task(self):
            return "replaced"

        self.task_replacing_another_task = task_replacing_another_task

        @self.app.task(bind=True)
        def task_replaced_by_other_task(self):
            return self.replace(task_replacing_another_task.si())

        @self.app.task(bind=True, autoretry_for=(Exception,))
        def task_replaced_by_other_task_with_autoretry(self):
            return self.replace(task_replacing_another_task.si())

        self.task_replaced_by_other_task = task_replaced_by_other_task
        self.task_replaced_by_other_task_with_autoretry = task_replaced_by_other_task_with_autoretry

        # kombu: Channel no longer has class-level queues


class MyCustomException(Exception):
    """Random custom exception."""


class UnpickleableException(Exception):
    """Exception that doesn't survive a pickling roundtrip (dump + load)."""

    def __init__(self, foo, bar):
        super().__init__(foo)
        self.bar = bar


class test_task_retries(TasksCase):
    def test_retry(self):
        self.retry_task.max_retries = 3
        self.retry_task.iterations = 0
        self.retry_task.apply([0xFF, 0xFFFF])
        assert self.retry_task.iterations == 4

        self.retry_task.max_retries = 3
        self.retry_task.iterations = 0
        self.retry_task.apply([0xFF, 0xFFFF], {"max_retries": 10})
        assert self.retry_task.iterations == 11

    def test_retry_priority(self):
        priority = 7

        # Technically, task.priority doesn't need to be set here
        # since push_request() doesn't populate the delivery_info
        # with it. However, setting task.priority here also doesn't
        # cause any problems.
        self.retry_task.priority = priority

        self.retry_task.push_request()
        self.retry_task.request.delivery_info = {"priority": priority}
        sig = self.retry_task.signature_from_request()
        assert sig.options["priority"] == priority

    def test_retry_no_args(self):
        self.retry_task_noargs.max_retries = 3
        self.retry_task_noargs.iterations = 0
        self.retry_task_noargs.apply(propagate=True).get()
        assert self.retry_task_noargs.iterations == 4

    def test_retry_with_args_after_initial_kwargs(self):
        @self.app.task(bind=True, shared=False)
        def task(self_, foo, bar, label=None):
            if not self_.request.retries:
                raise self_.retry(args=(foo + 1, bar + 1), countdown=0)
            return foo, bar, label

        result = task.apply(kwargs={"foo": 1, "bar": 2, "label": "kept"}, propagate=True)
        assert result.get() == (2, 3, "kept")

    async def test_aretry_with_args_after_initial_kwargs(self):
        @self.app.task(bind=True, shared=False)
        async def task(self_, foo, bar, label=None):
            if not self_.request.retries:
                raise await self_.aretry(args=(foo + 1, bar + 1), countdown=0)
            return foo, bar, label

        result = await task.aapply(kwargs={"foo": 1, "bar": 2, "label": "kept"}, propagate=True)
        assert result.get() == (2, 3, "kept")

    def test_retry_with_kwargs_after_initial_args(self):
        @self.app.task(bind=True, shared=False)
        def task(self_, foo, bar):
            if not self_.request.retries:
                raise self_.retry(kwargs={"foo": foo + 1}, countdown=0)
            return foo, bar

        result = task.apply(args=(1, 2), propagate=True)
        assert result.get() == (2, 2)

    def test_retry_with_kwargs_overriding_last_positional(self):
        @self.app.task(bind=True, shared=False)
        def task(self_, foo, bar):
            if not self_.request.retries:
                raise self_.retry(kwargs={"bar": bar + 1}, countdown=0)
            return foo, bar

        result = task.apply(args=(1, 2), propagate=True)
        assert result.get() == (1, 3)

    def test_retry_with_a_type_hint_for_the_type_checker_only(self):
        if TYPE_CHECKING:
            from decimal import Decimal

        @self.app.task(bind=True, shared=False)
        def task(self_, foo, bar: Decimal = 0):
            if not self_.request.retries:
                raise self_.retry(kwargs={"bar": 3}, countdown=0)
            return foo, bar

        assert task.apply(args=(1,)).get() == (1, 3)

    def test_retry_preserves_non_conflicting_request_kwargs(self):
        @self.app.task(bind=True, shared=False)
        def task(self_, foo, bar=None):
            if not self_.request.retries:
                raise self_.retry(args=(foo + 1,), countdown=0)
            return foo, bar

        result = task.apply(args=(1,), kwargs={"bar": 2}, propagate=True)
        assert result.get() == (2, 2)

    def test_retry_keeps_explicit_args_and_kwargs(self):
        @self.app.task(bind=True, shared=False)
        def task(self_, foo, bar=None):
            if not self_.request.retries:
                raise self_.retry(args=(foo + 1,), kwargs={"bar": 3}, countdown=0)
            return foo, bar

        result = task.apply(kwargs={"foo": 1, "bar": 2}, propagate=True)
        assert result.get() == (2, 3)

    @pytest.mark.parametrize(
        ("retry_kwargs", "expected"),
        [({"foo": 10}, (10, 2, (3, 4))), ({"bar": 20}, (1, 20, (3, 4))), ({"foo": 10, "bar": 20}, (10, 20, (3, 4)))],
    )
    def test_retry_with_kwargs_overriding_parameters_before_varargs(self, retry_kwargs, expected):
        @self.app.task(bind=True, shared=False)
        def task(self_, foo, bar, *rest):
            if not self_.request.retries:
                raise self_.retry(kwargs=retry_kwargs, countdown=0)
            return foo, bar, rest

        original_kwargs = retry_kwargs.copy()
        result = task.apply(args=(1, 2, 3, 4), propagate=True)
        assert result.get() == expected
        assert retry_kwargs == original_kwargs

    def test_retry_keeps_positional_only_name_in_extra_kwargs(self):
        @self.app.task(bind=True, shared=False)
        def task(self_, foo, /, bar, **extra):
            if not self_.request.retries:
                raise self_.retry(kwargs={"foo": 10, "bar": 20}, countdown=0)
            return foo, bar, extra

        result = task.apply(args=(1, 2), propagate=True)
        assert result.get() == (1, 20, {"foo": 10})

    def test_retry_with_keyword_only_argument(self):
        @self.app.task(bind=True, shared=False)
        def task(self_, foo, *, label=None):
            if not self_.request.retries:
                raise self_.retry(kwargs={"label": "new"}, countdown=0)
            return foo, label

        result = task.apply(args=(1,), kwargs={"label": "old"}, propagate=True)
        assert result.get() == (1, "new")

    def test_retry_with_unbindable_request_args(self):
        task = self.retry_task_mockapply
        task.push_request(args=(1, 2, 3, 4), kwargs={}, called_directly=False, is_eager=True)
        try:
            with pytest.raises(Retry) as exc_info:
                task.retry(kwargs={"unknown": 5}, countdown=0)
            assert exc_info.value.sig.args == (1, 2, 3, 4)
            assert exc_info.value.sig.kwargs == {"unknown": 5}
        finally:
            task.pop_request()

    @pytest.mark.parametrize("error_type", [TypeError, ValueError])
    def test_retry_with_uninspectable_signature(self, error_type):
        task = self.retry_task_mockapply
        task.push_request(args=(1, 2), kwargs={}, called_directly=False, is_eager=True)
        try:
            with patch("celery.app.task.inspect.signature", side_effect=error_type), pytest.raises(Retry) as exc_info:
                task.retry(kwargs={"arg1": 3}, countdown=0)
            assert exc_info.value.sig.args == (1, 2)
            assert exc_info.value.sig.kwargs == {"arg1": 3}
        finally:
            task.pop_request()

    @pytest.mark.parametrize("override", [True, False])
    def test_signature_from_request__keeps_ignore_result(self, override):
        self.retry_task.push_request(ignore_result=override)
        sig = self.retry_task.signature_from_request()
        assert sig.options["ignore_result"] is override

    def test_signature_from_request__ignore_result_default(self):
        self.retry_task.push_request()
        sig = self.retry_task.signature_from_request()
        assert sig.options["ignore_result"] is self.retry_task.ignore_result

    def test_signature_from_request__passes_headers(self):
        self.retry_task.push_request()
        self.retry_task.request.headers = {"custom": 10.1}
        sig = self.retry_task.signature_from_request()
        assert sig.options["headers"]["custom"] == 10.1

    def test_signature_from_request__delivery_info(self):
        self.retry_task.push_request()
        self.retry_task.request.delivery_info = {
            "exchange": "testex",
            "routing_key": "testrk",
        }
        sig = self.retry_task.signature_from_request()
        assert sig.options["exchange"] == "testex"
        assert sig.options["routing_key"] == "testrk"

    def test_signature_from_request__shadow_name(self):
        self.retry_task.push_request()
        self.retry_task.request.shadow = "test"
        sig = self.retry_task.signature_from_request()
        assert sig.options["shadow"] == "test"

    def test_retry_kwargs_can_be_empty(self):
        self.retry_task_mockapply.push_request()
        try:
            with pytest.raises(Retry):
                import sys

                try:
                    sys.exc_clear()
                except AttributeError:
                    pass
                self.retry_task_mockapply.retry(args=[4, 4], kwargs=None)
        finally:
            self.retry_task_mockapply.pop_request()

    def test_retry_without_throw_eager(self):
        assert self.retry_task_return_without_throw.apply().get() == 42

    def test_raise_without_throw_eager(self):
        assert self.retry_task_raise_without_throw.apply().get() == 42

    def test_return_with_throw_eager(self):
        assert self.retry_task_return_with_throw.apply().get() == 42

    def test_eager_retry_with_single_new_params(self):
        assert self.retry_task_auto_retry_with_single_new_arg.apply().get() == "test"

    def test_eager_retry_with_new_params(self):
        assert self.retry_task_auto_retry_with_new_args.si(place_holder="test").apply().get() == "test"

    def test_eager_retry_with_autoretry_for_exception(self):
        assert self.retry_task_auto_retry_exception_with_new_args.si(place_holder="test").apply().get() == "test"

    def test_retry_task_max_retries_override(self):
        self.retry_task_max_retries_override.max_retries = 10
        self.retry_task_max_retries_override.iterations = 0
        result = self.retry_task_max_retries_override.apply()
        with pytest.raises(MyCustomException):
            result.get()
        assert self.retry_task_max_retries_override.iterations == 3

    def test_retry_task_explicit_exception(self):
        self.retry_task_explicit_exception.max_retries = 0
        self.retry_task_explicit_exception.iterations = 0
        result = self.retry_task_explicit_exception.apply()
        with pytest.raises(MyCustomException):
            result.get()
        assert self.retry_task_explicit_exception.iterations == 1

    def test_retry_eager_should_return_value(self):
        self.retry_task.max_retries = 3
        self.retry_task.iterations = 0
        assert self.retry_task.apply([0xFF, 0xFFFF]).get() == 0xFF
        assert self.retry_task.iterations == 4

    def test_retry_not_eager(self):
        self.retry_task_mockapply.push_request()
        try:
            self.retry_task_mockapply.request.called_directly = False
            exc = Exception("baz")
            try:
                self.retry_task_mockapply.retry(
                    args=[4, 4],
                    kwargs={"task_retries": 0},
                    exc=exc,
                    throw=False,
                )
                assert self.retry_task_mockapply.applied
            finally:
                self.retry_task_mockapply.applied = 0

            try:
                with pytest.raises(Retry):
                    self.retry_task_mockapply.retry(args=[4, 4], kwargs={"task_retries": 0}, exc=exc, throw=True)
                assert self.retry_task_mockapply.applied
            finally:
                self.retry_task_mockapply.applied = 0
        finally:
            self.retry_task_mockapply.pop_request()

    def test_retry_with_kwargs(self):
        self.retry_task_customexc.max_retries = 3
        self.retry_task_customexc.iterations = 0
        self.retry_task_customexc.apply([0xFF, 0xFFFF], {"kwarg": 0xF})
        assert self.retry_task_customexc.iterations == 4

    def test_retry_with_custom_exception(self):
        self.retry_task_customexc.max_retries = 2
        self.retry_task_customexc.iterations = 0
        result = self.retry_task_customexc.apply(
            [0xFF, 0xFFFF],
            {"kwarg": 0xF},
        )
        with pytest.raises(MyCustomException):
            result.get()
        assert self.retry_task_customexc.iterations == 3

    def test_retry_with_unpickleable_exception(self):
        self.retry_task_unpickleable_exc.max_retries = 2
        self.retry_task_unpickleable_exc.iterations = 0

        result = self.retry_task_unpickleable_exc.apply(["foo", "bar"])
        with pytest.raises(UnpickleableExceptionWrapper) as exc_info:
            result.get()

        assert self.retry_task_unpickleable_exc.iterations == 3

        exc_wrapper = exc_info.value
        assert exc_wrapper.exc_cls_name == "UnpickleableException"
        assert exc_wrapper.exc_args == ("foo",)

    def test_max_retries_exceeded(self):
        self.retry_task.max_retries = 2
        self.retry_task.iterations = 0
        result = self.retry_task.apply([0xFF, 0xFFFF], {"care": False})
        with pytest.raises(self.retry_task.MaxRetriesExceededError):
            result.get()
        assert self.retry_task.iterations == 3

        self.retry_task.max_retries = 1
        self.retry_task.iterations = 0
        result = self.retry_task.apply([0xFF, 0xFFFF], {"care": False})
        with pytest.raises(self.retry_task.MaxRetriesExceededError):
            result.get()
        assert self.retry_task.iterations == 2

    def test_max_retries_exceeded_task_args(self):
        self.retry_task.max_retries = 2
        self.retry_task.iterations = 0
        args = (0xFF, 0xFFFF)
        kwargs = {"care": False}
        result = self.retry_task.apply(args, kwargs)
        with pytest.raises(self.retry_task.MaxRetriesExceededError) as e:
            result.get()

        assert e.value.task_args == args
        assert e.value.task_kwargs == kwargs

    def test_autoretry_retries_an_async_task(self):
        # Calling a coroutine function only builds the coroutine, so wrapping
        # the call in try/except used to catch nothing and autoretry_for was
        # silently ignored on every async task.
        @self.app.task(bind=True, shared=False, autoretry_for=(ZeroDivisionError,), max_retries=3)
        async def task(self_, x, y):
            self_.iterations += 1
            return x / y

        task.iterations = 0

        task.apply((1, 0))

        assert task.iterations == 4

    def test_autoretry_does_not_retry_an_async_task_for_other_exceptions(self):
        @self.app.task(
            bind=True,
            shared=False,
            autoretry_for=(ArithmeticError,),
            dont_autoretry_for=(ZeroDivisionError,),
            max_retries=3,
        )
        async def task(self_, x, y):
            self_.iterations += 1
            return x / y

        task.iterations = 0

        task.apply((1, 0))

        assert task.iterations == 1

    def test_a_limit_given_to_retry_does_not_count_for_later_runs(self):
        runs = []

        @self.app.task(bind=True, shared=False, autoretry_for=(KeyError,), max_retries=1)
        def task(self_, limit=None):
            runs.append(self_.request.retries)
            if limit is None:
                raise KeyError("foo")
            if not self_.request.retries:
                raise self_.retry(max_retries=limit, countdown=0)

        task.apply((5,)).get()
        runs.clear()
        task.apply()

        assert runs == [0, 1]

    def test_autoretry_backoff_does_not_leak_between_attempts(self):
        # retry_kwargs is closed over and shared by every call to the task, so
        # writing the countdown into it let one attempt's backoff leak into the
        # next task that never asked for one.
        @self.app.task(
            bind=True,
            shared=False,
            autoretry_for=(ZeroDivisionError,),
            retry_kwargs={"max_retries": 3},
            retry_backoff=True,
            retry_jitter=False,
        )
        def task(self_, x, y):
            self_.iterations += 1
            return x / y

        task.iterations = 0

        task.apply((1, 0))

        assert "countdown" not in task.retry_kwargs

    def test_autoretry_no_kwargs(self):
        self.autoretry_task_no_kwargs.max_retries = 3
        self.autoretry_task_no_kwargs.iterations = 0
        self.autoretry_task_no_kwargs.apply((1, 0))
        assert self.autoretry_task_no_kwargs.iterations == 4

    def test_autoretry(self):
        self.autoretry_task.max_retries = 3
        self.autoretry_task.iterations = 0
        self.autoretry_task.apply((1, 0))
        assert self.autoretry_task.iterations == 6

    def test_autoretry_arith(self):
        self.autoretry_arith_task.max_retries = 3
        self.autoretry_arith_task.iterations = 0
        self.autoretry_arith_task.apply((1, 0))
        assert self.autoretry_arith_task.iterations == 1

    @pytest.mark.parametrize(
        "retry_backoff, expected_countdowns",
        [
            (False, [None, None, None, None]),
            (0, [None, None, None, None]),
            (0.0, [None, None, None, None]),
            (True, [1, 2, 4, 8]),
            (-1, [1, 2, 4, 8]),
            (0.1, [1, 2, 4, 8]),
            (1, [1, 2, 4, 8]),
            (1.9, [1, 2, 4, 8]),
            (2, [2, 4, 8, 16]),
        ],
    )
    def test_autoretry_backoff(self, retry_backoff, expected_countdowns):
        @self.app.task(
            bind=True,
            shared=False,
            autoretry_for=(ZeroDivisionError,),
            retry_backoff=retry_backoff,
            retry_jitter=False,
            max_retries=3,
        )
        def task(self_, x, y):
            self_.iterations += 1
            return x / y

        task.iterations = 0

        with patch.object(task, "retry", wraps=task.retry) as fake_retry:
            task.apply((1, 0))

        assert task.iterations == 4
        retry_call_countdowns = [call_[1].get("countdown") for call_ in fake_retry.call_args_list]
        assert retry_call_countdowns == expected_countdowns

    @pytest.mark.parametrize(
        "retry_backoff, expected_countdowns",
        [
            (False, [None, None, None, None]),
            (0, [None, None, None, None]),
            (0.0, [None, None, None, None]),
            (True, [0, 1, 3, 7]),
            (-1, [0, 1, 3, 7]),
            (0.1, [0, 1, 3, 7]),
            (1, [0, 1, 3, 7]),
            (1.9, [0, 1, 3, 7]),
            (2, [1, 3, 7, 15]),
        ],
    )
    @patch("random.randrange", side_effect=lambda i: i - 2)
    def test_autoretry_backoff_jitter(self, randrange, retry_backoff, expected_countdowns):
        @self.app.task(
            bind=True,
            shared=False,
            autoretry_for=(HTTPError,),
            retry_backoff=retry_backoff,
            retry_jitter=True,
            max_retries=3,
        )
        def task(self_, url):
            self_.iterations += 1
            if "error" in url:
                fp = tempfile.TemporaryFile()
                raise HTTPError(url, "500", "Error", "", fp)

        task.iterations = 0

        with patch.object(task, "retry", wraps=task.retry) as fake_retry:
            task.apply(("http://httpbin.org/error",))

        assert task.iterations == 4
        retry_call_countdowns = [call_[1].get("countdown") for call_ in fake_retry.call_args_list]
        assert retry_call_countdowns == expected_countdowns

    def test_autoretry_for_from_base(self):
        self.autoretry_for_from_base_task.iterations = 0
        self.autoretry_for_from_base_task.apply((1, "a"))
        assert self.autoretry_for_from_base_task.iterations == 6

    def test_override_autoretry_for_from_base(self):
        self.override_autoretry_for.iterations = 0
        self.override_autoretry_for.apply((1, 0))
        assert self.override_autoretry_for.iterations == 6

    def test_retry_kwargs_from_base(self):
        self.retry_kwargs_from_base_task.iterations = 0
        self.retry_kwargs_from_base_task.apply((1, "a"))
        assert self.retry_kwargs_from_base_task.iterations == 6

    def test_override_retry_kwargs_from_base(self):
        self.override_retry_kwargs.iterations = 0
        self.override_retry_kwargs.apply((1, "a"))
        assert self.override_retry_kwargs.iterations == 3

    def test_retry_backoff_from_base(self):
        task = self.retry_backoff_from_base_task
        task.iterations = 0
        with patch.object(task, "retry", wraps=task.retry) as fake_retry:
            task.apply((1, "a"))

        assert task.iterations == 6
        retry_call_countdowns = [call_[1]["countdown"] for call_ in fake_retry.call_args_list]
        assert retry_call_countdowns == [1, 2, 4, 8, 16, 32]

    @patch("celery.app.autoretry.get_exponential_backoff_interval")
    def test_override_retry_backoff_from_base(self, backoff):
        self.override_retry_backoff.iterations = 0
        self.override_retry_backoff.apply((1, "a"))
        assert self.override_retry_backoff.iterations == 6
        assert backoff.call_count == 0

    def test_retry_backoff_max_from_base(self):
        task = self.retry_backoff_max_from_base_task
        task.iterations = 0
        with patch.object(task, "retry", wraps=task.retry) as fake_retry:
            task.apply((1, "a"))

        assert task.iterations == 6
        retry_call_countdowns = [call_[1]["countdown"] for call_ in fake_retry.call_args_list]
        assert retry_call_countdowns == [1, 2, 4, 8, 16, 32]

    def test_override_retry_backoff_max_from_base(self):
        task = self.override_backoff_max
        task.iterations = 0
        with patch.object(task, "retry", wraps=task.retry) as fake_retry:
            task.apply((1, "a"))

        assert task.iterations == 6
        retry_call_countdowns = [call_[1]["countdown"] for call_ in fake_retry.call_args_list]
        assert retry_call_countdowns == [1, 2, 4, 8, 16, 16]

    def test_retry_backoff_jitter_from_base(self):
        task = self.retry_backoff_jitter_from_base
        task.iterations = 0
        with patch.object(task, "retry", wraps=task.retry) as fake_retry:
            task.apply((1, "a"))

        assert task.iterations == 6
        retry_call_countdowns = [call_[1]["countdown"] for call_ in fake_retry.call_args_list]
        assert retry_call_countdowns == [1, 2, 4, 8, 16, 32]

    @patch("random.randrange", side_effect=lambda i: i - 2)
    def test_override_backoff_jitter_from_base(self, randrange):
        task = self.override_backoff_jitter
        task.iterations = 0
        with patch.object(task, "retry", wraps=task.retry) as fake_retry:
            task.apply((1, "a"))

        assert task.iterations == 6
        retry_call_countdowns = [call_[1]["countdown"] for call_ in fake_retry.call_args_list]
        assert retry_call_countdowns == [0, 1, 3, 7, 15, 31]

    def test_retry_wrong_eta_when_not_enable_utc(self):
        """Issue #3753"""
        self.app.conf.enable_utc = False
        self.app.conf.timezone = "US/Eastern"
        self.autoretry_task.iterations = 0
        self.autoretry_task.default_retry_delay = 2

        self.autoretry_task.apply((1, 0))
        assert self.autoretry_task.iterations == 6

    @pytest.mark.parametrize(
        "backoff_value, expected_countdowns",
        [
            (False, [None, None, None]),
            (0, [None, None, None]),
            (0.0, [None, None, None]),
            (True, [1, 2, 4]),
            (-1, [1, 2, 4]),
            (0.1, [1, 2, 4]),
            (1, [1, 2, 4]),
            (1.9, [1, 2, 4]),
            (2, [2, 4, 8]),
        ],
    )
    def test_autoretry_class_based_task(self, backoff_value, expected_countdowns):
        class ClassBasedAutoRetryTask(Task):
            name = "ClassBasedAutoRetryTask"
            autoretry_for = (ZeroDivisionError,)
            retry_kwargs = {"max_retries": 2}
            retry_backoff = backoff_value
            retry_backoff_max = 700
            retry_jitter = False
            iterations = 0
            _app = self.app

            def run(self, x, y):
                self.iterations += 1
                return x / y

        task = ClassBasedAutoRetryTask()
        self.app.tasks.register(task)
        task.iterations = 0

        with patch.object(task, "retry", wraps=task.retry) as fake_retry:
            task.apply((1, 0))

        assert task.iterations == 3
        retry_call_countdowns = [call_[1].get("countdown") for call_ in fake_retry.call_args_list]
        assert retry_call_countdowns == expected_countdowns


class test_canvas_utils(TasksCase):
    def test_si(self):
        assert self.retry_task.si()
        assert self.retry_task.si().immutable

    def test_chunks(self):
        assert self.retry_task.chunks(range(100), 10)

    def test_map(self):
        assert self.retry_task.map(range(100))

    def test_starmap(self):
        assert self.retry_task.starmap(range(100))

    def test_on_success(self):
        self.retry_task.on_success(1, 1, (), {})


class test_tasks(TasksCase):
    def now(self):
        return self.app.now()

    def test_task_body_reads_its_own_time_limits(self):
        # A task that wants to budget its own work needs the limits it is
        # running under, and only the positional `timelimit` pair was reaching
        # the request before.
        seen = {}

        @self.app.task(bind=True, time_limit=30, soft_time_limit=10, shared=False)
        def limited(self):
            seen["hard"] = self.request.time_limit
            seen["soft"] = self.request.soft_time_limit

        limited.apply()

        assert seen == {"hard": 30, "soft": 10}

    def test_task_body_without_time_limits(self):
        seen = {}

        @self.app.task(bind=True, shared=False)
        def unlimited(self):
            seen["hard"] = self.request.time_limit
            seen["soft"] = self.request.soft_time_limit

        unlimited.apply()

        assert seen == {"hard": None, "soft": None}

    def test_typing(self):
        @self.app.task()
        def add(x, y, kw=1):
            pass

        with pytest.raises(TypeError):
            add.delay(1)

        with pytest.raises(TypeError):
            add.delay(1, kw=2)

        with pytest.raises(TypeError):
            add.delay(1, 2, foobar=3)

        add.delay(2, 2)

    def test_shadow_name(self):
        def shadow_name(task, args, kwargs, options):
            return "fooxyz"

        @self.app.task(shadow_name=shadow_name)
        def shadowed():
            pass

        old_send_task = self.app.send_task
        self.app.send_task = Mock()

        shadowed.delay()

        self.app.send_task.assert_called_once_with(
            ANY,
            ANY,
            ANY,
            compression=ANY,
            delivery_mode=ANY,
            exchange=ANY,
            expires=ANY,
            immediate=ANY,
            link=ANY,
            link_error=ANY,
            mandatory=ANY,
            priority=ANY,
            producer=ANY,
            queue=ANY,
            result_cls=ANY,
            routing_key=ANY,
            serializer=ANY,
            soft_time_limit=ANY,
            task_id=ANY,
            task_type=ANY,
            time_limit=ANY,
            shadow="fooxyz",
            ignore_result=False,
        )

        self.app.send_task = old_send_task

    def test_inherit_parent_priority_child_task(self):
        self.app.conf.task_inherit_parent_priority = True

        # Mock _send_task_message to capture the send call without I/O
        self.app._send_task_message = Mock(name="_send_task_message")

        self.task_which_calls_other_task.apply(args=[])

        self.app._send_task_message.assert_called_once()
        call_kwargs = self.app._send_task_message.call_args
        # The options dict should contain priority=5 (inherited from parent)
        assert call_kwargs[1].get("priority") == 5 or call_kwargs[0][2].get("priority") == 5

    def test_typing__disabled(self):
        @self.app.task(typing=False)
        def add(x, y, kw=1):
            pass

        add.delay(1)
        add.delay(1, kw=2)
        add.delay(1, 2, foobar=3)

    @pytest.mark.parametrize("by", ["argument", "setting"])
    def test_typing__disabled_by_app(self, by):
        with self.Celery(set_as_current=False, strict_typing=by != "argument") as app:
            if by == "setting":
                app.conf.strict_typing = False

            @app.task()
            def add(x, y, kw=1):
                pass

            assert not add.typing
            add.delay(1)
            add.delay(1, kw=2)
            add.delay(1, 2, foobar=3)

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_unpickle_task(self):
        import pickle

        @self.app.task(shared=True)
        def xxx():
            pass

        assert pickle.loads(pickle.dumps(xxx)) is xxx.app.tasks[xxx.name]

    @patch("celery.app.task.current_app")
    @pytest.mark.usefixtures("depends_on_current_app")
    def test_bind__no_app(self, current_app):

        class XTask(Task):
            _app = None

        XTask._app = None
        XTask.__bound__ = False
        XTask.bind = Mock(name="bind")
        assert XTask.app is current_app
        XTask.bind.assert_called_with(current_app)

    def test_reprtask__no_fmt(self):
        assert _reprtask(self.mytask)

    def test_AsyncResult(self):
        task_id = uuid()
        result = self.retry_task.AsyncResult(task_id)
        assert result.backend == self.retry_task.backend
        assert result.id == task_id

    def test_incomplete_task_cls(self):

        class IncompleteTask(Task):
            app = self.app
            name = "c.unittest.t.itask"

        with pytest.raises(NotImplementedError):
            IncompleteTask().run()

    def test_task_kwargs_must_be_dictionary(self):
        with pytest.raises(TypeError):
            self.increment_counter.apply_async([], "str")

    def test_task_args_must_be_list(self):
        with pytest.raises(TypeError):
            self.increment_counter.apply_async("s", {})

    def test_regular_task(self):
        assert isinstance(self.mytask, Task)
        assert self.mytask.run()
        assert callable(self.mytask)
        assert self.mytask(), "Task class runs run() when called"

    def test_send_event(self):
        mytask = self.mytask._get_current_object()
        mytask.app.events = Mock(name="events")
        mytask.app.events.attach_mock(ContextMock(), "default_dispatcher")
        mytask.request.id = "fb"
        mytask.send_event("task-foo", id=3122)
        mytask.app.events.default_dispatcher().send.assert_called_with(
            "task-foo", uuid="fb", id=3122, retry=True, retry_policy=self.app.conf.task_publish_retry_policy
        )

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_on_replace(self):
        class CustomStampingVisitor(StampingVisitor):
            def on_signature(self, sig, **headers) -> dict:
                return {"header": "value"}

        class MyTask(Task):
            def on_replace(self, sig):
                sig.stamp(CustomStampingVisitor())
                return super().on_replace(sig)

        mytask = self.app.task(shared=False, base=MyTask)(return_True)

        sig1 = signature("sig1")
        with pytest.raises(Ignore):
            mytask.replace(sig1)
        assert sig1.options["header"] == "value"

    def test_replace(self):
        sig1 = MagicMock(name="sig1")
        sig1.options = {}
        self.mytask.request.id = sentinel.request_id
        with pytest.raises(Replaced):
            self.mytask.replace(sig1)
        sig1.freeze.assert_called_once_with(self.mytask.request.id, group_id=ANY, chord=ANY, group_index=ANY)
        sig1.set.assert_called_once_with(replaced_task_nesting=1, chord=ANY, group_id=ANY, group_index=ANY, root_id=ANY)

    def test_replace_with_chord(self):
        sig1 = Mock(name="sig1")
        sig1.options = {"chord": None}
        with pytest.raises(ImproperlyConfigured):
            self.mytask.replace(sig1)

    def test_replace_callback(self):
        c = group([self.mytask.s()], app=self.app)
        c.freeze = Mock(name="freeze")
        self.mytask.request.id = "id"
        self.mytask.request.group = "group"
        self.mytask.request.root_id = "root_id"
        self.mytask.request.callbacks = callbacks = "callbacks"
        self.mytask.request.errbacks = errbacks = "errbacks"

        # Replacement groups get uplifted to chords so that we can accumulate
        # the results and link call/errbacks - patch the appropriate `chord`
        # methods so we can validate this behaviour.
        # Also patch chord.delay since the group->chord uplift creates a new
        # object (the original group's delay mock is lost).
        with (
            patch("celery.canvas.chord.link") as mock_chord_link,
            patch("celery.canvas.chord.link_error") as mock_chord_link_error,
            patch("celery.canvas.chord.delay"),
            pytest.raises(Ignore),
        ):
            self.mytask.replace(c)
        # Confirm that the call/errbacks on the original signature are linked
        # to the replacement signature as expected
        mock_chord_link.assert_called_once_with(callbacks)
        mock_chord_link_error.assert_called_once_with(errbacks)

    def test_replace_group(self):
        c = group([self.mytask.s()], app=self.app)
        c.freeze = Mock(name="freeze")
        self.mytask.request.id = "id"
        self.mytask.request.group = "group"
        self.mytask.request.root_id = ("root_id",)
        # Group gets uplifted to chord in replace(), so patch chord.delay
        with patch("celery.canvas.chord.delay"), pytest.raises(Ignore):
            self.mytask.replace(c)

    def test_replace_chain(self):
        c = chain([self.mytask.si(), self.mytask.si()], app=self.app)
        c.freeze = Mock(name="freeze")
        c.delay = Mock(name="delay")
        self.mytask.request.id = "id"
        self.mytask.request.chain = c
        with pytest.raises(Ignore):
            self.mytask.replace(c)

    def test_replace_chain_links_callback_once(self):
        c = chain([self.mytask.si(), self.mytask.si()], app=self.app)
        callback = self.mytask.si()
        self.mytask.request.id = "id"
        self.mytask.request.callbacks = [callback]
        with patch.object(self.app, "send_task") as send_task, pytest.raises(Ignore):
            self.mytask.replace(c)
        # The first task is sent with the rest of the chain, which links the callback to its last task once
        (last_task,) = send_task.call_args.kwargs["chain"]
        assert last_task.options["link"] == [callback]

    @pytest.mark.parametrize("as_list", [True, False], ids=["list", "single"])
    def test_replace_does_not_change_the_link_of_the_last_task(self, as_list):
        own, callback = self.mytask.si("own"), self.mytask.si("callback")
        links = [own]
        self.mytask.request.id = "id"
        self.mytask.request.callbacks = [callback]
        last_task = self.mytask.si().set(link=links if as_list else own)

        replacement = self.mytask._prepare_replace(chain(self.mytask.si(), last_task))

        assert replacement.tasks[-1].options["link"] == [own, callback]
        assert links == [own]

    @pytest.mark.usefixtures("restore_logging")
    @pytest.mark.parametrize(
        "replacement",
        [
            lambda add, app: chain([add.s(1, 2), group(add.s(1), add.s(1))], app=app),
            lambda add, app: chain((add.s(1, 2), group(add.s(1), add.s(1))), app=app),
            lambda add, app: chain(add.s(1, 2), chain(add.s(0), group(add.s(1), add.s(1))), app=app),
        ],
        ids=["list", "tuple", "chain"],
    )
    def test_replace_with_a_chain_ending_in_a_group_returns_the_group_results(self, replacement):
        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        @self.app.task(bind=True, shared=False)
        def replaced(self_):
            return self_.replace(replacement(add, self.app))

        with start_worker(self.app, perform_ping_check=False, loglevel=logging.getLogger().level):
            assert replaced.delay().get(timeout=10) == [4, 4]

    def test_replace_run(self):
        with pytest.raises(Ignore):
            self.task_replaced_by_other_task.run()

    def test_replace_run_with_autoretry(self):
        with pytest.raises(Ignore):
            self.task_replaced_by_other_task_with_autoretry.run()

    def test_replace_delay(self):
        res = self.task_replaced_by_other_task.delay()
        assert isinstance(res, AsyncResult)

    def test_replace_apply(self):
        res = self.task_replaced_by_other_task.apply()
        assert isinstance(res, EagerResult)
        assert res.get() == "replaced"

    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize("form", ["return", "raise", "statement"])
    def test_replace_ends_an_eager_task_with_the_result_of_the_replacement(self, form, is_async):
        callback = Mock(return_value=None)

        @self.app.task(shared=False)
        def linked(value):
            callback(value)

        def replaced(self_):
            if form == "return":
                return self_.replace(group(self.mytask.si(), self.mytask.si()))
            if form == "raise":
                raise self_.replace(group(self.mytask.si(), self.mytask.si()))
            self_.replace(group(self.mytask.si(), self.mytask.si()))
            return "went on"

        async def areplaced(self_):
            return replaced(self_)

        self.app.conf.task_always_eager = True
        task = self.app.task(areplaced if is_async else replaced, bind=True, shared=False)

        assert task.apply_async(link=linked.s()).get() == [True, True]
        callback.assert_called_once_with([True, True])

    def test_add_trail__no_trail(self):
        mytask = self.increment_counter._get_current_object()
        mytask.trail = False
        mytask.add_trail("foo")

    @pytest.mark.parametrize(
        ("request_ignores", "store_errors", "children"),
        [(None, False, []), (True, False, []), (False, False, ["foo"]), (None, True, ["foo"])],
    )
    def test_add_trail_of_a_task_that_ignores_its_result(self, request_ignores, store_errors, children):
        @self.app.task(shared=False, ignore_result=True, store_errors_even_if_ignored=store_errors)
        def mytask():
            pass

        mytask.push_request(**({} if request_ignores is None else {"ignore_result": request_ignores}))
        try:
            assert mytask.add_trail("foo") == "foo"
            assert mytask.request.children == children
        finally:
            mytask.pop_request()

    def test_repr_v2_compat(self):
        self.mytask.__v2_compat__ = True
        assert "v2 compatible" in repr(self.mytask)

    def test_context_get(self):
        self.mytask.push_request()
        try:
            request = self.mytask.request
            request.foo = 32
            assert request.get("foo") == 32
            assert request.get("bar", 36) == 36
            request.clear()
        finally:
            self.mytask.pop_request()

    def test_annotate(self):
        with patch("celery.app.task.resolve_all_annotations") as anno:
            anno.return_value = [{"FOO": "BAR"}]

            @self.app.task(shared=False)
            def task():
                pass

            task.annotate()
            assert task.FOO == "BAR"

    def test_after_return(self):
        self.mytask.push_request()
        try:
            self.mytask.request.chord = self.mytask.s()
            self.mytask.after_return("SUCCESS", 1.0, "foobar", (), {}, None)
            self.mytask.request.clear()
        finally:
            self.mytask.pop_request()

    def test_update_state(self):

        @self.app.task(shared=False)
        def yyy():
            pass

        yyy.push_request()
        try:
            tid = uuid()
            # update_state should accept arbitrary kwargs, which are passed to
            # the backend store_result method
            yyy.update_state(tid, "FROBULATING", {"fooz": "baaz"}, arbitrary_kwarg=None)
            assert yyy.AsyncResult(tid).status == "FROBULATING"
            assert yyy.AsyncResult(tid).result == {"fooz": "baaz"}

            yyy.request.id = tid
            yyy.update_state(state="FROBUZATING", meta={"fooz": "baaz"})
            assert yyy.AsyncResult(tid).status == "FROBUZATING"
            assert yyy.AsyncResult(tid).result == {"fooz": "baaz"}
        finally:
            yyy.pop_request()

    def test_update_state_passes_request_to_backend(self):
        backend = Mock()

        @self.app.task(shared=False, backend=backend)
        def ttt():
            pass

        ttt.push_request()

        tid = uuid()
        ttt.update_state(tid, "SHRIMMING", {"foo": "bar"})

        backend.store_result.assert_called_once_with(tid, {"foo": "bar"}, "SHRIMMING", request=ttt.request)

    def test_repr(self):

        @self.app.task(shared=False)
        def task_test_repr():
            pass

        assert "task_test_repr" in repr(task_test_repr)

    def test_has___name__(self):

        @self.app.task(shared=False)
        def yyy2():
            pass

        assert yyy2.__name__

    def test_default_priority(self):

        @self.app.task(shared=False)
        def yyy3():
            pass

        @self.app.task(shared=False, priority=66)
        def yyy4():
            pass

        @self.app.task(shared=False, bind=True, base=TaskWithPriority)
        def yyy5(self):
            pass

        self.app.conf.task_default_priority = 42
        old_send_task = self.app.send_task

        self.app.send_task = Mock()
        yyy3.delay()
        self.app.send_task.assert_called_once_with(
            ANY,
            ANY,
            ANY,
            compression=ANY,
            delivery_mode=ANY,
            exchange=ANY,
            expires=ANY,
            immediate=ANY,
            link=ANY,
            link_error=ANY,
            mandatory=ANY,
            priority=42,
            producer=ANY,
            queue=ANY,
            result_cls=ANY,
            routing_key=ANY,
            serializer=ANY,
            soft_time_limit=ANY,
            task_id=ANY,
            task_type=ANY,
            time_limit=ANY,
            shadow=None,
            ignore_result=False,
        )

        self.app.send_task = Mock()
        yyy4.delay()
        self.app.send_task.assert_called_once_with(
            ANY,
            ANY,
            ANY,
            compression=ANY,
            delivery_mode=ANY,
            exchange=ANY,
            expires=ANY,
            immediate=ANY,
            link=ANY,
            link_error=ANY,
            mandatory=ANY,
            priority=66,
            producer=ANY,
            queue=ANY,
            result_cls=ANY,
            routing_key=ANY,
            serializer=ANY,
            soft_time_limit=ANY,
            task_id=ANY,
            task_type=ANY,
            time_limit=ANY,
            shadow=None,
            ignore_result=False,
        )

        self.app.send_task = Mock()
        yyy5.delay()
        self.app.send_task.assert_called_once_with(
            ANY,
            ANY,
            ANY,
            compression=ANY,
            delivery_mode=ANY,
            exchange=ANY,
            expires=ANY,
            immediate=ANY,
            link=ANY,
            link_error=ANY,
            mandatory=ANY,
            priority=10,
            producer=ANY,
            queue=ANY,
            result_cls=ANY,
            routing_key=ANY,
            serializer=ANY,
            soft_time_limit=ANY,
            task_id=ANY,
            task_type=ANY,
            time_limit=ANY,
            shadow=None,
            ignore_result=False,
        )

        self.app.send_task = old_send_task

    def test_soft_time_limit_failure(self):
        @self.app.task(soft_time_limit=5, time_limit=3)
        def yyy():
            pass

        try:
            yyy_result = yyy.apply_async()
            yyy_result.get(timeout=5)

            assert yyy_result.state == "FAILURE"
        except ValueError as e:
            assert str(e) == "soft_time_limit must be less than or equal to time_limit"


class test_routing_attribute_deprecation(TasksCase):
    @pytest.mark.parametrize("attr", _DEPRECATED_ROUTING_ATTRS)
    def test_warns_when_declared_on_the_task(self, attr):
        with pytest.warns(CDeprecationWarning, match=f"The {attr!r} task attribute is deprecated"):

            @self.app.task(shared=False, lazy=False, **{attr: "foo"})
            def task_with_routing_attr():
                pass

    def test_a_task_that_declares_none_of_them_does_not_warn(self):
        # The check is `attr in cls.__dict__`, not `getattr(cls, attr)`.
        # `priority` is both a Task class attribute and a from_config entry, so
        # a getattr check would warn on every task ever bound.
        with warnings.catch_warnings():
            warnings.simplefilter("error", CDeprecationWarning)

            @self.app.task(shared=False, lazy=False)
            def plain_task():
                pass

        # bind() has since put the configured default on the class. The
        # warning must not come back on a later bind either.
        assert "priority" in type(plain_task).__dict__
        with warnings.catch_warnings():
            warnings.simplefilter("error", CDeprecationWarning)
            type(plain_task).bind(self.app)

    def test_the_attribute_still_routes(self):
        # Deprecated, not disabled. Until it is actually removed the value has
        # to keep reaching the publisher, or the warning would be a lie.
        with pytest.warns(CDeprecationWarning):

            @self.app.task(shared=False, lazy=False, queue="some-queue")
            def routed_task():
                pass

        assert routed_task._get_exec_options()["queue"] == "some-queue"


class test_apply_task(TasksCase):
    def test_apply_throw(self):
        with pytest.raises(KeyError):
            self.raising.apply(throw=True)

    def test_apply_with_task_eager_propagates(self):
        self.app.conf.task_eager_propagates = True
        with pytest.raises(KeyError):
            self.raising.apply()

    def test_apply_request_context_is_ok(self):
        self.app.conf.task_eager_propagates = True
        self.task_check_request_context.apply()

    def test_apply(self):
        self.increment_counter.count = 0

        e = self.increment_counter.apply()
        assert isinstance(e, EagerResult)
        assert e.get() == 1

        e = self.increment_counter.apply(args=[1])
        assert e.get() == 2

        e = self.increment_counter.apply(kwargs={"increment_by": 4})
        assert e.get() == 6

        assert e.successful()
        assert e.ready()
        assert e.name == "tests.unit.tasks.test_tasks.increment_counter"
        assert repr(e).startswith("<EagerResult:")

        f = self.raising.apply()
        assert f.ready()
        assert not f.successful()
        assert f.traceback
        with pytest.raises(KeyError):
            f.get()

    @pytest.mark.parametrize(
        ("ignore_result", "options", "expected_state"),
        [
            (True, {}, "PENDING"),
            (False, {}, "SUCCESS"),
            (True, {"ignore_result": False}, "SUCCESS"),
            (False, {"ignore_result": True}, "PENDING"),
        ],
    )
    def test_apply_respects_ignore_result(self, ignore_result, options, expected_state):
        self.app.conf.task_store_eager_result = True

        @self.app.task(shared=False, ignore_result=ignore_result)
        def task():
            pass

        result = task.apply(**options)
        assert self.app.AsyncResult(result.id).state == expected_state

    @pytest.mark.parametrize(
        ("ignore_result", "options", "expected_state"),
        [(True, {}, "PENDING"), (True, {"ignore_result": False}, "SUCCESS")],
    )
    async def test_aapply_respects_ignore_result(self, ignore_result, options, expected_state):
        self.app.conf.task_store_eager_result = True

        @self.app.task(shared=False, ignore_result=ignore_result)
        async def task():
            pass

        result = await task.aapply(**options)
        assert self.app.AsyncResult(result.id).state == expected_state

    async def test_a_hidden_async_function_gives_its_result(self):
        async def double(x):
            await asyncio.sleep(0)
            return x * 2

        @self.app.task(shared=False)
        def hiding(x):
            return double(x)

        result = await hiding.aapply((2,))

        assert result.get() == 4

    @pytest.mark.parametrize("variant", ["sync", "async"])
    async def test_a_task_class_that_overrides_only_arun(self, variant):
        class ArunTask(Task):
            name = "test_a_task_class_that_overrides_only_arun"

            async def arun(self, x):
                await asyncio.sleep(0)
                return x * 2

        task = self.app.register_task(ArunTask())

        result = task.apply((2,)) if variant == "sync" else await task.aapply((2,))

        assert result.get() == 4

    def test_apply_eager_populates_request_task(self):
        task_to_apply = self.task_check_request_context
        with patch.object(
            task_to_apply.request_stack,
            "push",
            wraps=task_to_apply.request_stack.push,
        ) as mock_push:
            task_to_apply.apply()

        mock_push.assert_called_once()

        request = mock_push.call_args[0][0]

        assert request.is_eager is True
        assert request.task == "tests.unit.tasks.test_tasks.task_check_request_context"

    def test_apply_simulates_delivery_info(self):
        task_to_apply = self.task_check_request_context
        with patch.object(
            task_to_apply.request_stack,
            "push",
            wraps=task_to_apply.request_stack.push,
        ) as mock_push:
            task_to_apply.apply(
                priority=4,
                routing_key="myroutingkey",
                exchange="myexchange",
            )

        mock_push.assert_called_once()

        request = mock_push.call_args[0][0]

        assert request.delivery_info == {
            "is_eager": True,
            "exchange": "myexchange",
            "routing_key": "myroutingkey",
            "priority": 4,
        }

    def test_apply_single_task_ids(self):
        """Test that a single task called via apply() has correct IDs."""

        @self.app.task(bind=True)
        def simple_task(task_self):
            return {
                "task_id": task_self.request.id,
                "parent_id": task_self.request.parent_id,
                "root_id": task_self.request.root_id,
            }

        result = simple_task.apply()
        assert isinstance(result, EagerResult)

        data = result.get()

        # Single task should have no parent and root_id should equal task_id
        assert data["parent_id"] is None
        assert data["root_id"] == data["task_id"]

    def test_apply_nested_parent_child_relationship(self):
        """Test parent-child relationship when one task calls another via apply()."""

        @self.app.task(bind=True)
        def grandchild_task(task_self):
            return {
                "task_id": task_self.request.id,
                "parent_id": task_self.request.parent_id,
                "root_id": task_self.request.root_id,
                "name": "grandchild_task",
            }

        @self.app.task(bind=True)
        def child_task(task_self):

            # Call grandchild task via apply()
            grandchild_data = grandchild_task.apply().get()
            return {
                "task_id": task_self.request.id,
                "parent_id": task_self.request.parent_id,
                "root_id": task_self.request.root_id,
                "name": "child_task",
                "grandchild_data": grandchild_data,
            }

        @self.app.task(bind=True)
        def parent_task(task_self):
            # Call child task via apply()
            child_data = child_task.apply().get()
            parent_data = {
                "task_id": task_self.request.id,
                "parent_id": task_self.request.parent_id,
                "root_id": task_self.request.root_id,
                "name": "parent_task",
                "child_data": child_data,
            }
            return parent_data

        result = parent_task.apply()
        assert isinstance(result, EagerResult)

        parent_data = result.get()
        child_data = parent_data["child_data"]
        grandchild_data = child_data["grandchild_data"]

        # Verify parent task
        assert parent_data["name"] == "parent_task"
        assert parent_data["parent_id"] is None
        assert parent_data["root_id"] == parent_data["task_id"]

        # Verify child task
        assert child_data["name"] == "child_task"
        assert child_data["parent_id"] == parent_data["task_id"]
        assert child_data["root_id"] == parent_data["task_id"]

        # Verify grandchild task
        assert grandchild_data["name"] == "grandchild_task"
        assert grandchild_data["parent_id"] == child_data["task_id"]
        assert grandchild_data["root_id"] == parent_data["task_id"]

    def test_apply_with_parent_task_no_root_id(self):
        """Test apply() behavior when parent task has no root_id."""

        @self.app.task(bind=True)
        def test_task(task_self):
            return {
                "task_id": task_self.request.id,
                "parent_id": task_self.request.parent_id,
                "root_id": task_self.request.root_id,
            }

        # Create a mock parent task with no root_id
        mock_parent = Mock()
        mock_parent.request = Mock(id="parent-id-123", root_id=None, callbacks=[])

        # Mock _task_stack to return our mock parent
        with patch("celery.app.task._task_stack") as mock_task_stack:
            mock_task_stack.top = mock_parent
            result = test_task.apply()
            data = result.get()

            # Should use current task_id as root_id when parent has no root_id
            assert data["parent_id"] == "parent-id-123"
            assert data["root_id"] == data["task_id"]


class test_apply_async(TasksCase):
    def common_send_task_arguments(self):
        return (ANY, ANY, ANY), {
            "compression": ANY,
            "delivery_mode": ANY,
            "exchange": ANY,
            "expires": ANY,
            "immediate": ANY,
            "link": ANY,
            "link_error": ANY,
            "mandatory": ANY,
            "priority": ANY,
            "producer": ANY,
            "queue": ANY,
            "result_cls": ANY,
            "routing_key": ANY,
            "serializer": ANY,
            "soft_time_limit": ANY,
            "task_id": ANY,
            "task_type": ANY,
            "time_limit": ANY,
            "shadow": None,
            "ignore_result": False,
        }

    def test_eager_serialization_failure(self):
        @self.app.task
        def task(*args, **kwargs):
            pass

        with pytest.raises(EncodeError):
            task.apply_async((1, 2, 3, 4, {1}))

    def test_eager_serialization_uses_task_serializer_setting(self):
        @self.app.task
        def task(*args, **kwargs):
            pass

        with pytest.raises(EncodeError):
            task.apply_async((1, 2, 3, 4, {1}))

        self.app.conf.task_serializer = "pickle"

        @self.app.task
        def task2(*args, **kwargs):
            pass

        task2.apply_async((1, 2, 3, 4, {1}))

    def test_always_eager_with_task_serializer_option(self):
        self.app.conf.task_always_eager = True
        self.app.conf.task_serializer = "pickle"

        @self.app.task
        def task(*args, **kwargs):
            pass

        task.apply_async((1, 2, 3, 4, {1}))

    def test_always_eager_uses_task_serializer_setting(self):
        self.app.conf.task_always_eager = True

        @self.app.task(serializer="pickle")
        def task(*args, **kwargs):
            pass

        task.apply_async((1, 2, 3, 4, {1}))

    def test_task_with_ignored_result(self):
        with patch.object(self.app, "send_task") as send_task:
            self.task_with_ignored_result.apply_async()
            expected_args, expected_kwargs = self.common_send_task_arguments()
            expected_kwargs["ignore_result"] = True
            send_task.assert_called_once_with(*expected_args, **expected_kwargs)

    def test_task_with_result(self):
        with patch.object(self.app, "send_task") as send_task:
            self.mytask.apply_async()
            expected_args, expected_kwargs = self.common_send_task_arguments()
            send_task.assert_called_once_with(*expected_args, **expected_kwargs)

    def test_task_with_result_ignoring_on_call(self):
        with patch.object(self.app, "send_task") as send_task:
            self.mytask.apply_async(ignore_result=True)
            expected_args, expected_kwargs = self.common_send_task_arguments()
            expected_kwargs["ignore_result"] = True
            send_task.assert_called_once_with(*expected_args, **expected_kwargs)

    @pytest.mark.parametrize("always_eager", [False, True])
    async def test_an_override_of_apply_async_counts_for_adelay(self, always_eager):
        self.app.conf.task_always_eager = always_eager
        calls = []

        class OnceTask(Task):
            def apply_async(self, args=None, kwargs=None, **options):
                calls.append(args)
                if args in calls[:-1]:
                    return None
                return super().apply_async(args, kwargs, **options)

        @self.app.task(base=OnceTask, shared=False)
        async def once(x):
            return x

        with collect_published() as published:
            sent = await once.adelay(1)
            skipped = await once.adelay(1)

        assert calls == [(1,), (1,)]
        assert skipped is None
        assert [headers["id"] for headers in published] == ([] if always_eager else [sent.id])
        if always_eager:
            assert sent.get() == 1

    async def test_more_overridden_sends_at_once_than_the_loop_has_threads(self):
        class OverridingTask(Task):
            def apply_async(self, *args, **kwargs):
                return super().apply_async(*args, **kwargs)

        async def send(*args, **kwargs):
            await asyncio.wait_for(loop.run_in_executor(None, socket.getaddrinfo, "127.0.0.1", 0), 5)
            return "sent"

        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(1))
        task = self.app.task(return_True, base=OverridingTask, shared=False)

        with patch.object(self.app, "asend_task", side_effect=send):
            assert await asyncio.gather(task.adelay(), task.adelay()) == ["sent", "sent"]

    @pytest.mark.parametrize("variant", ["sync", "async"])
    async def test_an_override_of_apply_async_can_send_with_aapply_async(self, variant):
        calls = []

        class SyncTask(Task):
            def apply_async(self, *args, **kwargs):
                assert not calls
                calls.append("sync")
                return asyncio.run(self.aapply_async(*args, **kwargs))

        class AsyncTask(Task):
            async def apply_async(self, *args, **kwargs):
                assert not calls
                calls.append("async")
                return await self.aapply_async(*args, **kwargs)

        task = self.app.task(return_True, base=SyncTask if variant == "sync" else AsyncTask, shared=False)

        with collect_published() as published:
            sent = await task.adelay()

        assert calls == [variant]
        assert [headers["id"] for headers in published] == [sent.id]

    async def test_an_override_leads_to_the_ones_of_its_base_classes(self):
        calls = []

        class FirstTask(Task):
            def apply_async(self, *args, **kwargs):
                calls.append("first")
                return super().apply_async(*args, **kwargs)

        class SecondTask(FirstTask):
            async def aapply_async(self, *args, **kwargs):
                calls.append("second")
                return await super().aapply_async(*args, **kwargs)

        class ThirdTask(SecondTask):
            def apply_async(self, *args, **kwargs):
                calls.append("third")
                return asyncio.run(self.aapply_async(*args, **kwargs))

        with collect_published() as published:
            await self.app.task(return_True, base=ThirdTask, shared=False).adelay()

        assert calls == ["third", "second", "first"]
        assert len(published) == 1

    async def test_an_override_of_aapply_async_is_not_bypassed(self):
        class BothTask(Task):
            def apply_async(self, *args, **kwargs):
                return "sync"

            async def aapply_async(self, *args, **kwargs):
                return "async"

        both = self.app.task(return_True, base=BothTask, shared=False)

        assert (both.delay(), await both.adelay()) == ("sync", "async")

    def test_apply_async_without_options_leaves_send_task_to_the_task_default(self):
        task = self.task_with_ignored_result

        task.apply_async()
        result = self.app.send_task(task.name)

        assert "ignore_result" not in task._get_exec_options()
        assert result.ignored is None


@contextmanager
def collect_published():
    """Collect the headers of every task message that reaches the broker."""
    published = []

    def on_published(headers=None, **kwargs):
        published.append(headers)

    after_task_publish.connect(on_published, weak=False)
    try:
        yield published
    finally:
        after_task_publish.disconnect(on_published)


@contextmanager
def collect_events():
    """Collect the events whose publish actually completed."""
    published = []
    real = Producer.publish

    async def publish(self, body, **kwargs):
        result = await real(self, body, **kwargs)
        published.append(body)
        return result

    with patch.object(Producer, "publish", publish):
        yield published


class test_send_event(TasksCase):
    """`Task.send_event` from a sync and from an async task body.

    From a sync body the dispatcher had no loop to publish on and dropped the
    event without a word; from an async body closing its connection raised.
    """

    def test_sync_body_sends_the_event(self):
        @self.app.task(bind=True, shared=False)
        def emitting(self_):
            self_.send_event("task-custom", data=1)
            return "ok"

        tracer = build_tracer(emitting.name, emitting, app=self.app)
        task_id = uuid()
        with collect_events() as events:
            ret = tracer(task_id, (), {}, {"id": task_id, "task": emitting.name})

        assert ret.retval == "ok"
        assert [(e["type"], e["uuid"], e["data"]) for e in events] == [("task-custom", task_id, 1)]

    async def test_async_body_sends_the_event(self):
        @self.app.task(bind=True, shared=False)
        async def emitting(self_):
            self_.send_event("task-custom", data=2)
            return "ok"

        tracer = build_async_tracer(emitting.name, emitting, app=self.app)
        task_id = uuid()
        with collect_events() as events:
            ret = await tracer(task_id, (), {}, {"id": task_id, "task": emitting.name})

        assert ret.retval == "ok"
        assert [(e["type"], e["uuid"], e["data"]) for e in events] == [("task-custom", task_id, 2)]

    async def test_async_body_asend_event_sends_it_on_this_loop(self):
        publish_loops = []

        @self.app.task(bind=True, shared=False)
        async def emitting(self_):
            await self_.asend_event("task-custom", data=3)
            publish_loops.append(asyncio.get_running_loop())
            return "ok"

        tracer = build_async_tracer(emitting.name, emitting, app=self.app)
        task_id = uuid()
        with collect_events() as events:
            ret = await tracer(task_id, (), {}, {"id": task_id, "task": emitting.name})

        assert ret.retval == "ok"
        assert [(e["type"], e["uuid"], e["data"]) for e in events] == [("task-custom", task_id, 3)]
        assert publish_loops == [asyncio.get_running_loop()]


class test_async_task_body(TasksCase):
    """The task API called from inside an ``async def`` task body.

    Publishing from there cannot block on the shared background loop, which is
    what every one of these used to do.
    """

    async def trace(self, task, args=(), kwargs=None, **request):
        tracer = build_async_tracer(task.name, task, app=self.app)
        task_id = uuid()
        return await tracer(task_id, args, kwargs or {}, {"id": task_id, "task": task.name, **request})

    def test_sync_body_retry_publishes_the_retry(self):
        @self.app.task(bind=True, shared=False, max_retries=3)
        def retrying(self_):
            raise self_.retry(countdown=0)

        tracer = build_tracer(retrying.name, retrying, app=self.app)
        task_id = uuid()
        with collect_published() as published:
            ret = tracer(task_id, (), {}, {"id": task_id, "task": retrying.name})

        assert ret.info.state == states.RETRY
        assert [(h["task"], h["retries"]) for h in published] == [(retrying.name, 1)]

    async def test_async_body_retry_publishes_the_retry(self):
        @self.app.task(bind=True, shared=False, max_retries=3)
        async def retrying(self_):
            raise self_.retry(countdown=0)

        with collect_published() as published:
            ret = await self.trace(retrying)

        assert ret.info.state == states.RETRY
        assert [(h["task"], h["retries"]) for h in published] == [(retrying.name, 1)]

    async def test_async_body_aretry_publishes_the_retry(self):
        @self.app.task(bind=True, shared=False, max_retries=3)
        async def retrying(self_):
            raise await self_.aretry(countdown=0)

        with collect_published() as published:
            ret = await self.trace(retrying)

        assert ret.info.state == states.RETRY
        assert [(h["task"], h["retries"]) for h in published] == [(retrying.name, 1)]

    @pytest.fixture(params=["retry", "async retry", "aretry"])
    def trace_a_retry(self, request):
        @self.app.task(bind=True, shared=False)
        def retrying(self_):
            try:
                raise KeyError("first run")
            except KeyError as exc:
                raise self_.retry(exc=exc, countdown=0)

        @self.app.task(bind=True, shared=False)
        async def async_retrying(self_):
            try:
                raise KeyError("first run")
            except KeyError as exc:
                raise (await self_.aretry(exc=exc) if request.param == "aretry" else self_.retry(exc=exc))

        def trace(task_id):
            if request.param != "retry":
                return asyncio.run(self.trace(async_retrying, id=task_id))
            message = {"id": task_id, "task": retrying.name}
            return build_tracer(retrying.name, retrying, app=self.app)(task_id, (), {}, message)

        return trace

    def test_a_retry_does_not_replace_the_outcome_of_the_next_run(self, trace_a_retry):
        backend, seen = self.app.backend, []

        def next_run(headers, **kwargs):
            seen.append(backend.get_task_meta(headers["id"], cache=False))
            backend.mark_as_failure(headers["id"], ValueError("next run"))

        after_task_publish.connect(next_run, weak=False)
        try:
            ret = trace_a_retry("the-id")
        finally:
            after_task_publish.disconnect(next_run)

        assert ret.info.state == states.RETRY
        assert [(meta["status"], repr(meta["result"])) for meta in seen] == [(states.RETRY, "KeyError('first run')")]
        assert 'raise KeyError("first run")' in seen[0]["traceback"]
        assert "in retrying" in seen[0]["traceback"] or "in async_retrying" in seen[0]["traceback"]
        assert repr(backend.get_task_meta("the-id", cache=False)["result"]) == "ValueError('next run')"

    def test_a_retry_is_sent_while_the_result_backend_is_away(self, trace_a_retry):
        away = patch.object(self.app.backend, "_get_result_meta", side_effect=ConnectionError("away"))
        with away, collect_published() as published:
            ret = trace_a_retry("the-id")

        assert ret.info.state == states.RETRY
        assert [headers["id"] for headers in published] == ["the-id"]

    def test_a_retry_is_sent_while_the_result_backend_does_not_answer(self, trace_a_retry):
        class SilentBackend(AsyncBackendMixin, type(self.app.backend)):
            def mark_as_retry(self, *args, **kwargs):
                time.sleep(60)

            async def amark_as_retry(self, *args, **kwargs):
                await asyncio.sleep(60)

        self.app.conf.result_backend_thread_safe = True
        self.app._backend = SilentBackend(app=self.app, backend="memory")

        with patch("celery.app.trace._RETRY_STATE_TIMEOUT", 0.01), collect_published() as published:
            ret = trace_a_retry("the-id")

        assert ret.info.state == states.RETRY
        assert [headers["id"] for headers in published] == ["the-id"]

    async def test_async_body_autoretry_publishes_the_retry_on_this_loop(self):
        # The sync `retry` blocks this loop on the background one. `aretry`
        # publishes on the loop the body already runs on.
        @self.app.task(bind=True, shared=False, autoretry_for=(ZeroDivisionError,), max_retries=3)
        async def dividing(self_, x, y):
            return x / y

        publish_loops = []

        def on_published(**kwargs):
            publish_loops.append(asyncio.get_running_loop())

        after_task_publish.connect(on_published, weak=False)
        try:
            with collect_published() as published:
                ret = await self.trace(dividing, args=(1, 0))
        finally:
            after_task_publish.disconnect(on_published)

        assert ret.info.state == states.RETRY
        assert [(h["task"], h["retries"]) for h in published] == [(dividing.name, 1)]
        assert publish_loops == [asyncio.get_running_loop()]

    async def test_async_body_replace_publishes_the_replacement(self):
        @self.app.task(bind=True, shared=False)
        async def replacing(self_):
            return self_.replace(self.mytask.s())

        with collect_published() as published:
            ret = await self.trace(replacing)

        assert ret.info.state == states.IGNORED
        assert [h["task"] for h in published] == [self.mytask.name]

    async def test_async_body_areplace_publishes_the_replacement(self):
        @self.app.task(bind=True, shared=False)
        async def replacing(self_):
            return await self_.areplace(self.mytask.s())

        with collect_published() as published:
            ret = await self.trace(replacing)

        assert ret.info.state == states.IGNORED
        assert isinstance(ret.info.retval, Replaced)
        assert [h["task"] for h in published] == [self.mytask.name]

    async def test_async_body_add_to_chord_publishes_the_signature(self):
        self.app.backend.add_to_chord = Mock(name="add_to_chord")

        @self.app.task(bind=True, shared=False)
        async def extending(self_):
            return self_.add_to_chord(self.mytask.s())

        with collect_published() as published:
            await self.trace(extending, chord=self.mytask.s(), group="gid")

        assert [h["task"] for h in published] == [self.mytask.name]
        self.app.backend.add_to_chord.assert_called_once()

    async def test_async_body_aadd_to_chord_publishes_the_signature_and_does_not_block_the_loop(self):
        threads = []
        self.app.backend.add_to_chord = lambda *_args: threads.append(threading.current_thread())

        @self.app.task(bind=True, shared=False)
        async def extending(self_):
            return await self_.aadd_to_chord(self.mytask.s())

        with collect_published() as published:
            await self.trace(extending, chord=self.mytask.s(), group="gid")

        assert [h["task"] for h in published] == [self.mytask.name]
        assert len(threads) == 1
        assert threads[0] is not threading.current_thread()

    async def test_add_to_chord_lazy_publishes_nothing(self):
        self.app.backend.add_to_chord = Mock(name="add_to_chord")

        @self.app.task(bind=True, shared=False)
        async def extending(self_):
            return self_.add_to_chord(self.mytask.s(), lazy=True)

        with collect_published() as published:
            await self.trace(extending, chord=self.mytask.s(), group="gid")

        assert published == []


class test_calling_an_async_task(TasksCase):
    async def test_calling_an_async_task_keeps_the_request_pushed(self):
        # Calling a coroutine function runs none of the body, so popping the
        # request around the call left the body reading a blank one.
        seen = {}

        @self.app.task(bind=True, shared=False)
        async def peek(self_, x):
            seen["args"] = self_.request.args
            seen["called_directly"] = self_.request.called_directly
            seen["current"] = self_.app.current_task

        await peek(5)

        assert seen == {"args": (5,), "called_directly": True, "current": peek}
        assert peek.request_stack.top is None
