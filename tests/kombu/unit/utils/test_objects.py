import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from kombu.utils.objects import cached_property


class test_cached_property:
    def test_deleting(self):
        class X:
            xx = False

            @cached_property
            def foo(self):
                return 42

            @foo.deleter
            def foo(self, value):
                self.xx = value

        x = X()
        del x.foo
        assert not x.xx
        x.__dict__["foo"] = "here"
        del x.foo
        assert x.xx == "here"

    def test_when_access_from_class(self):
        class X:
            xx = None

            @cached_property
            def foo(self):
                return 42

            @foo.setter
            def foo(self, value):
                self.xx = 10

        desc = X.__dict__["foo"]
        assert X.foo is desc

        assert desc.__get__(None, X) is desc
        assert desc.setter(1)

        x = X()
        x.foo = 30
        assert x.xx == 10

        del x.foo

    def test_locks_on_access(self):
        class X:
            @cached_property
            def foo(self):
                return 42

        x = X()

        # Getting does not take the lock: functools.cached_property dropped
        # its own in 3.12. A racing first access may compute the value twice,
        # and then all of them get the same one.
        with mock.patch.object(X.foo, "lock") as mock_lock:
            assert x.foo == 42
        mock_lock.__enter__.assert_not_called()

        # Setting a value does acquire the lock.
        with mock.patch.object(X.foo, "lock") as mock_lock:
            x.foo = 314
        assert x.foo == 314
        mock_lock.__enter__.assert_called_once()
        mock_lock.__exit__.assert_called_once()

        # .. as does clearing the cached value to recompute it.
        with mock.patch.object(X.foo, "lock") as mock_lock:
            del x.foo
        assert x.foo == 42
        mock_lock.__enter__.assert_called_once()
        mock_lock.__exit__.assert_called_once()

    def test_threads_that_get_there_together_share_one_value(self):
        together = threading.Barrier(2)

        class X:
            @cached_property
            def foo(self):
                together.wait(timeout=5)
                return object()

        x = X()
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda _: x.foo, range(2))
        assert first is second is x.foo
