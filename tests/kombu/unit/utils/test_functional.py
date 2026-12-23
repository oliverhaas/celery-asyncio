import copy
import pickle
from itertools import count
from unittest.mock import Mock, patch

import pytest

from kombu.utils.functional import (
    LRUCache,
    fxrange,
    lazy,
    maybe_evaluate,
    maybe_list,
    memoize,
    reprcall,
    reprkwargs,
    retry_over_time,
)


def double(x):
    return x * 2


class test_LRUCache:
    def test_expires(self):
        limit = 100
        x = LRUCache(limit=limit)
        slots = list(range(limit * 2))
        for i in slots:
            x[i] = i
        assert list(x.keys()) == list(slots[limit:])
        assert x.items()
        assert x.values()

    def test_is_pickleable(self):
        x = LRUCache(limit=10)
        x.update(luke=1, leia=2)
        y = pickle.loads(pickle.dumps(x))
        assert y.limit == x.limit
        assert y == x

    def test_update_expires(self):
        limit = 100
        x = LRUCache(limit=limit)
        slots = list(range(limit * 2))
        for i in slots:
            x.update({i: i})

        assert list(x.keys()) == list(slots[limit:])

    def test_least_recently_used(self):
        x = LRUCache(3)

        x[1], x[2], x[3] = 1, 2, 3
        assert list(x.keys()) == [1, 2, 3]

        x[4], x[5] = 4, 5
        assert list(x.keys()) == [3, 4, 5]

        # access 3, which makes it the last used key.
        x[3]
        x[6] = 6
        assert list(x.keys()) == [5, 3, 6]

        x[7] = 7
        assert list(x.keys()) == [3, 6, 7]

    def test_update_larger_than_cache_size(self):
        x = LRUCache(2)
        x.update({i: i for i in range(100)})
        assert list(x.keys()) == [98, 99]

    def test_overwriting_a_key_does_not_evict(self):
        x = LRUCache(limit=2)
        x[1], x[2] = 1, 2

        x[2] = "two"

        assert list(x.keys()) == [1, 2]
        assert dict(x.items()) == {1: 1, 2: "two"}

    @pytest.mark.parametrize("write", [lambda x: x.update({1: "one", 3: 3}), lambda x: (x.incr(1), x.update({3: 3}))])
    def test_a_write_makes_a_key_the_most_recently_used(self, write):
        x = LRUCache(limit=2)
        x[1], x[2] = "1", "2"

        write(x)

        assert list(x.keys()) == [1, 3]

    def test_update_from_another_cache(self):
        x, y = LRUCache(limit=2), LRUCache()
        y.update({1: 1, 2: 2, 3: 3})

        x.update(y)

        assert list(x.items()) == [(2, 2), (3, 3)]

    @pytest.mark.parametrize(
        "make",
        [LRUCache.copy, copy.copy, lambda x: x | {}, lambda x: {} | x],
        ids=["copy", "copy-module", "or", "reflected-or"],
    )
    def test_a_copy_is_a_cache_of_its_own(self, make):
        x = LRUCache(limit=2)
        x.update({1: 1, 2: 2})

        y = make(x)
        y |= {3: 3}

        assert (type(y), y.limit) == (LRUCache, 2)
        assert list(y.items()) == [(2, 2), (3, 3)]
        assert list(x.items()) == [(1, 1), (2, 2)]
        assert y.mutex is not x.mutex

    def test_a_negative_limit_is_refused(self):
        with pytest.raises(ValueError, match="negative"):
            LRUCache(limit=-2)

    def test_items(self):
        c = LRUCache()
        c.update(a=1, b=2, c=3)
        assert list(c.items()) == [("a", 1), ("b", 2), ("c", 3)]

    def test_incr(self):
        c = LRUCache()
        c.update(a="1")
        c.incr("a")
        assert c["a"] == "2"

    def test_incr_keeps_a_value_that_is_not_a_number(self):
        c = LRUCache()
        c["a"] = "x"

        with pytest.raises(ValueError):
            c.incr("a")

        assert c["a"] == "x"


def test_memoize():
    counter = count(1)

    @memoize(maxsize=2)
    def x(i):
        return next(counter)

    assert x(1) == 1
    assert x(1) == 1
    assert x(2) == 2
    assert x(3) == 3
    assert x(1) == 4
    x.clear()
    assert x(3) == 5


class test_lazy:
    def test__str__(self):
        assert str(lazy(lambda: "the quick brown fox")) == "the quick brown fox"

    def test__repr__(self):
        assert repr(lazy(lambda: "fi fa fo")).strip("u") == "'fi fa fo'"

    def test_evaluate(self):
        assert lazy(lambda: 2 + 2)() == 4
        assert lazy(lambda x: x * 4, 2) == 8
        assert lazy(lambda x: x * 8, 2)() == 16

    def test_cmp(self):
        assert lazy(lambda: 10) == lazy(lambda: 10)
        assert lazy(lambda: 10) != lazy(lambda: 20)

    def test__reduce__(self):
        x = lazy(double, 4)
        y = pickle.loads(pickle.dumps(x))
        assert x() == y()

    def test__deepcopy__(self):
        from copy import deepcopy

        x = lazy(double, 4)
        y = deepcopy(x)
        assert x._fun == y._fun
        assert x._args == y._args
        assert x() == y()


@pytest.mark.parametrize(
    "obj,expected",
    [
        (lazy(lambda: 10), 10),
        (20, 20),
    ],
)
def test_maybe_evaluate(obj, expected):
    assert maybe_evaluate(obj) == expected


class test_retry_over_time:
    class Predicate(Exception):
        pass

    def setup_method(self):
        self.index = 0

    def myfun(self):
        if self.index < 9:
            raise self.Predicate
        return 42

    def errback(self, exc, intervals, retries):
        interval = next(intervals)
        sleepvals = (None, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0, 14.0, 14.0)
        self.index += 1
        assert interval == sleepvals[self.index]
        return interval

    @patch("kombu.utils.functional.sleep", return_value=None)
    def test_simple(self, mock_sleep):
        cb = Mock()
        x = retry_over_time(self.myfun, self.Predicate, errback=self.errback, callback=cb, interval_max=14)
        assert x == 42
        assert self.index == 9
        cb.assert_called_with()

    def test_retry_timeout(self):
        with pytest.raises(self.Predicate):
            retry_over_time(self.myfun, self.Predicate, errback=self.errback, interval_max=14, timeout=1)
        assert self.index == 1

        # no errback
        with pytest.raises(self.Predicate):
            retry_over_time(
                self.myfun,
                self.Predicate,
                errback=None,
                timeout=1,
            )

    @patch("kombu.utils.functional.sleep", return_value=None)
    def test_retry_zero(self, mock_sleep):
        with pytest.raises(self.Predicate):
            retry_over_time(
                self.myfun,
                self.Predicate,
                max_retries=0,
                errback=self.errback,
                interval_max=14,
            )
        assert self.index == 0
        # no errback
        with pytest.raises(self.Predicate):
            retry_over_time(
                self.myfun,
                self.Predicate,
                max_retries=0,
                errback=None,
                interval_max=14,
            )

    @patch("kombu.utils.functional.sleep", return_value=None)
    def test_retry_once(self, mock_sleep):
        with pytest.raises(self.Predicate):
            retry_over_time(
                self.myfun,
                self.Predicate,
                max_retries=1,
                errback=self.errback,
                interval_max=14,
            )
        assert self.index == 1
        # no errback
        with pytest.raises(self.Predicate):
            retry_over_time(
                self.myfun,
                self.Predicate,
                max_retries=1,
                errback=None,
                interval_max=14,
            )

    @patch("kombu.utils.functional.sleep", return_value=None)
    def test_retry_always(self, mock_sleep):
        Predicate = self.Predicate

        class Fun:
            def __init__(self):
                self.calls = 0

            def __call__(self, *args, **kwargs):
                try:
                    if self.calls >= 10:
                        return 42
                    raise Predicate
                finally:
                    self.calls += 1

        fun = Fun()

        assert retry_over_time(fun, self.Predicate, max_retries=None, errback=None, interval_max=14) == 42
        assert fun.calls == 11

    def test_stops_when_the_timeout_is_over(self):
        now = [1000.0]

        def sleep(seconds):
            now[0] += seconds

        def fun():
            now[0] += 0.001
            raise self.Predicate

        with (
            patch("kombu.utils.functional.sleep", sleep),
            patch("kombu.utils.functional.time", lambda: now[0]),
            pytest.raises(self.Predicate),
        ):
            retry_over_time(fun, self.Predicate, timeout=3)

        assert now[0] == pytest.approx(1003, abs=0.1)

    @pytest.mark.parametrize(
        "errback",
        [
            lambda exc, intervals, retries: next(intervals),
            lambda exc, intervals, retries: 20,
            None,
        ],
        ids=["errback-takes-from-the-range", "errback-returns-more", "no-errback"],
    )
    def test_never_sleeps_longer_than_interval_max(self, errback):
        waits = []

        def fun():
            waits.append(0.0)
            raise self.Predicate

        def sleep(seconds):
            waits[-1] += seconds

        with patch("kombu.utils.functional.sleep", sleep), pytest.raises(self.Predicate):
            retry_over_time(
                fun,
                self.Predicate,
                max_retries=10,
                errback=errback,
                interval_start=1,
                interval_step=2,
                interval_max=6,
            )

        assert max(waits) == 6


@pytest.mark.parametrize(
    "obj,expected",
    [
        (None, None),
        (1, [1]),
        ([1, 2, 3], [1, 2, 3]),
    ],
)
def test_maybe_list(obj, expected):
    assert maybe_list(obj) == expected


def test_fxrange__no_repeatlast():
    assert list(fxrange(1.0, 3.0, 1.0)) == [1.0, 2.0, 3.0]


def test_reprkwargs():
    assert reprkwargs({"foo": "bar", 1: 2, "k": "v"}) == "foo='bar', 1=2, k='v'"


@pytest.mark.parametrize(
    "args,kwargs,expected",
    [
        ((2, 2), {"copy": True}, "add(2, 2, copy=True)"),
        ((2, 2), None, "add(2, 2)"),
        ((), {"copy": True}, "add(copy=True)"),
        ((), None, "add()"),
    ],
)
def test_reprcall(args, kwargs, expected):
    assert reprcall("add", args, kwargs) == expected
