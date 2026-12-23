import pickle
from collections.abc import Mapping
from itertools import count
from time import monotonic
from unittest.mock import Mock

import pytest

import tests.skip
from celery.app.utils import _new_key_to_old, _old_key_to_new
from celery.exceptions import ExceptionInfo
from celery.utils.collections import (
    AttributeDict,
    ChainMap,
    ConfigurationView,
    DictAttribute,
    LimitedSet,
)
from celery.utils.objects import Bunch


class test_DictAttribute:
    def test_get_set_keys_values_items(self):
        x = DictAttribute(Bunch())
        x["foo"] = "The quick brown fox"
        assert x["foo"] == "The quick brown fox"
        assert x["foo"] == x.obj.foo
        assert x.get("foo") == "The quick brown fox"
        assert x.get("bar") is None
        with pytest.raises(KeyError):
            x["bar"]
        x.foo = "The quick yellow fox"
        assert x["foo"] == "The quick yellow fox"
        assert ("foo", "The quick yellow fox") in list(x.items())
        assert "foo" in list(x.keys())
        assert "The quick yellow fox" in list(x.values())

    def test_setdefault(self):
        x = DictAttribute(Bunch())
        x.setdefault("foo", "NEW")
        assert x["foo"] == "NEW"
        x.setdefault("foo", "XYZ")
        assert x["foo"] == "NEW"

    def test_contains(self):
        x = DictAttribute(Bunch())
        x["foo"] = 1
        assert "foo" in x
        assert "bar" not in x

    def test_items(self):
        obj = Bunch(attr1=1)
        x = DictAttribute(obj)
        x["attr2"] = 2
        assert x["attr1"] == 1
        assert x["attr2"] == 2


class test_ConfigurationView:
    def setup_method(self):
        self.view = ConfigurationView(
            {"changed_key": 1, "both": 2},
            [
                {"default_key": 1, "both": 1},
            ],
        )

    def test_setdefault(self):
        self.view.setdefault("both", 36)
        assert self.view["both"] == 2
        self.view.setdefault("new", 36)
        assert self.view["new"] == 36

    def test_get(self):
        assert self.view.get("both") == 2
        sp = object()
        assert self.view.get("nonexisting", sp) is sp

    def test_update(self):
        changes = dict(self.view.changes)
        self.view.update(a=1, b=2, c=3)
        assert self.view.changes == dict(changes, a=1, b=2, c=3)

    def test_contains(self):
        assert "changed_key" in self.view
        assert "default_key" in self.view
        assert "new" not in self.view

    def test_repr(self):
        assert "changed_key" in repr(self.view)
        assert "default_key" in repr(self.view)

    def test_iter(self):
        expected = {
            "changed_key": 1,
            "default_key": 1,
            "both": 2,
        }
        assert dict(self.view.items()) == expected
        assert sorted(iter(self.view)) == sorted(expected.keys())
        assert sorted(self.view.keys()) == sorted(expected.keys())
        assert sorted(self.view.values()) == sorted(expected.values())
        assert "changed_key" in list(self.view.keys())
        assert 2 in list(self.view.values())
        assert ("both", 2) in list(self.view.items())

    def test_add_defaults_dict(self):
        defaults = {"foo": 10}
        self.view.add_defaults(defaults)
        assert self.view.foo == 10

    def test_add_defaults_object(self):
        defaults = Bunch(foo=10)
        self.view.add_defaults(defaults)
        assert self.view.foo == 10

    def test_clear(self):
        self.view.clear()
        assert self.view.both == 1
        assert "changed_key" not in self.view

    def test_bool(self):
        assert bool(self.view)
        self.view.maps[:] = []
        assert not bool(self.view)

    def test_len(self):
        assert len(self.view) == 3
        self.view.KEY = 33
        assert len(self.view) == 4
        self.view.clear()
        assert len(self.view) == 2

    def test_a_missing_key_names_both_forms_that_were_looked_for(self):
        view = ConfigurationView({}, [{}], prefix="celery")

        with pytest.raises(KeyError) as exc_info:
            view["broker_url"]

        assert "Key not found: 'broker_url' (with prefix: 'celery_broker_url')" in str(exc_info.value)

    def test_swap_with_carries_over_the_old_and_new_names(self):
        other = ConfigurationView({"task_always_eager": True}, keys=(_old_key_to_new, _new_key_to_old))

        self.view.swap_with(other)

        assert self.view["CELERY_ALWAYS_EAGER"] is True

    def test_isa_mapping(self):
        from collections.abc import Mapping

        assert issubclass(ConfigurationView, Mapping)

    def test_isa_mutable_mapping(self):
        from collections.abc import MutableMapping

        assert issubclass(ConfigurationView, MutableMapping)


class test_ExceptionInfo:
    def test_exception_info(self):

        try:
            raise LookupError("The quick brown fox jumps...")
        except Exception:
            einfo = ExceptionInfo()
            assert str(einfo) == einfo.traceback
            assert isinstance(einfo.exception, LookupError)
            assert einfo.exception.args == ("The quick brown fox jumps...",)
            assert einfo.traceback

            assert repr(einfo)


@tests.skip.if_win32
class test_LimitedSet:
    def test_add(self):
        s = LimitedSet(maxlen=2)
        s.add("foo")
        s.add("bar")
        for n in "foo", "bar":
            assert n in s
        s.add("baz")
        for n in "bar", "baz":
            assert n in s
        assert "foo" not in s

        s = LimitedSet(maxlen=10)
        for i in range(150):
            s.add(i)
        assert len(s) <= 10

        # make sure heap is not leaking:
        assert len(s._heap) < len(s) * (100.0 + s.max_heap_percent_overload) / 100

    def test_purge(self):
        # purge now enforces rules
        # can't purge(1) now. but .purge(now=...) still works
        s = LimitedSet(maxlen=10)
        [s.add(i) for i in range(10)]
        s.maxlen = 2
        s.purge()
        assert len(s) == 2

        # expired
        s = LimitedSet(maxlen=10, expires=1)
        [s.add(i) for i in range(10)]
        s.maxlen = 2
        s.purge(now=monotonic() + 100)
        assert len(s) == 0

        # not expired
        s = LimitedSet(maxlen=None, expires=1)
        [s.add(i) for i in range(10)]
        s.maxlen = 2
        s.purge(now=lambda: monotonic() - 100)
        assert len(s) == 2

        # expired -> minsize
        s = LimitedSet(maxlen=10, minlen=10, expires=1)
        [s.add(i) for i in range(20)]
        s.minlen = 3
        s.purge(now=monotonic() + 3)
        assert s.minlen == len(s)
        assert len(s._heap) <= s.maxlen * (100.0 + s.max_heap_percent_overload) / 100

    def test_minlen_without_a_maxlen(self):
        s = LimitedSet(minlen=2)
        s.update(["a", "b", "c"])
        assert len(s) == 3
        with pytest.raises(ValueError):
            LimitedSet(maxlen=1, minlen=2)

    def test_readding_an_item_refreshes_its_expiry(self):
        s = LimitedSet(expires=10)
        for i, item in enumerate("abcdefghij", start=1):
            s.add(item, now=float(i))
        s.add("a", now=100.0)
        s.purge(now=20.0)
        assert "a" in s
        assert list(s) == ["a"]

    def test_readding_an_item_moves_it_to_the_back_of_the_maxlen_queue(self):
        s = LimitedSet(maxlen=10)
        for i, item in enumerate("abcdefghij", start=1):
            s.add(item, now=float(i))
        s.add("a", now=100.0)
        s.add("k", now=101.0)
        assert "a" in s
        assert "b" not in s
        assert len(s) == 10

    def test_readding_an_item_does_not_grow_the_set(self):
        s = LimitedSet()
        s.add("a", now=1.0)
        s.add("a", now=2.0)
        assert len(s) == 1
        assert s.as_dict() == {"a": 2.0}

    def test_pop_skips_stale_heap_entries(self):
        s = LimitedSet()
        s.add("a", now=1.0)
        s.add("b", now=2.0)
        s.add("a", now=3.0)
        assert s.pop() == "b"
        assert s.pop() == "a"
        assert s.pop() is None

    def test_pickleable(self):
        s = LimitedSet(maxlen=2)
        s.add("foo")
        s.add("bar")
        assert pickle.loads(pickle.dumps(s)) == s

    def test_iter(self):
        s = LimitedSet(maxlen=3)
        items = ["foo", "bar", "baz", "xaz"]
        for item in items:
            s.add(item)
        l = list(iter(s))
        for item in items[1:]:
            assert item in l
        assert "foo" not in l
        assert l == items[1:], "order by insertion time"

    def test_repr(self):
        s = LimitedSet(maxlen=2)
        items = "foo", "bar"
        for item in items:
            s.add(item)
        assert "LimitedSet(" in repr(s)

    def test_discard(self):
        s = LimitedSet(maxlen=2)
        s.add("foo")
        s.discard("foo")
        assert "foo" not in s
        assert len(s._data) == 0
        s.discard("foo")

    def test_clear(self):
        s = LimitedSet(maxlen=2)
        s.add("foo")
        s.add("bar")
        assert len(s) == 2
        s.clear()
        assert not s

    def test_update(self):
        s1 = LimitedSet(maxlen=2)
        s1.add("foo")
        s1.add("bar")

        s2 = LimitedSet(maxlen=2)
        s2.update(s1)
        assert sorted(s2) == ["bar", "foo"]

        s2.update(["bla"])
        assert sorted(s2) == ["bar", "bla"]

        s2.update(["do", "re"])
        assert sorted(s2) == ["do", "re"]
        s1 = LimitedSet(maxlen=10, expires=None)
        s2 = LimitedSet(maxlen=10, expires=None)
        s3 = LimitedSet(maxlen=10, expires=None)
        s4 = LimitedSet(maxlen=10, expires=None)
        s5 = LimitedSet(maxlen=10, expires=None)
        for i in range(12):
            s1.add(i)
            s2.add(i * i)
        s3.update(s1)
        s3.update(s2)
        s4.update(s1.as_dict())
        s4.update(s2.as_dict())
        s5.update(s1._data)  # revoke is using this
        s5.update(s2._data)
        assert s3 == s4
        assert s3 == s5
        s2.update(s4)
        s4.update(s2)
        assert s2 == s4

    def test_comparison_with_other_types(self):
        s = LimitedSet(maxlen=2)
        s.add("foo")
        assert s != 1
        assert not s == "foo"
        assert s.__eq__(1) is NotImplemented
        assert s not in [1, "foo"]

    def test_iterable_and_ordering(self):
        s = LimitedSet(maxlen=35, expires=None)
        clock = count(1)
        for i in reversed(range(15)):
            s.add(i, now=next(clock))
        j = 40
        for i in s:
            assert i < j  # each item is smaller and smaller
            j = i
        assert i == 0  # last item is zero

    def test_pop_and_ordering_again(self):
        s = LimitedSet(maxlen=5)
        for i in range(10):
            s.add(i)
        j = -1
        for _ in range(5):
            i = s.pop()
            assert j < i
        i = s.pop()
        assert i is None

    def test_as_dict(self):
        s = LimitedSet(maxlen=2)
        s.add("foo")
        assert isinstance(s.as_dict(), Mapping)

    def test_add_removes_duplicate_from_small_heap(self):
        s = LimitedSet(maxlen=2)
        s.add("foo")
        s.add("foo")
        s.add("foo")
        assert len(s) == 1
        assert len(s._data) == 1
        assert len(s._heap) == 1

    def test_add_removes_duplicate_from_big_heap(self):
        s = LimitedSet(maxlen=1000)
        [s.add(i) for i in range(2000)]
        assert len(s) == 1000
        [s.add("foo") for i in range(1000)]
        # heap is refreshed when 15% larger than _data
        assert len(s._heap) < 1150
        [s.add("foo") for i in range(1000)]
        assert len(s._heap) < 1150

    def test_add_orders_items_within_the_clock_resolution(self):
        s = LimitedSet(maxlen=10)
        s.add("b", now=1.0)
        s.add(1, now=1.0)
        s.add("a", now=1.0)
        assert list(s) == ["b", 1, "a"]
        assert s.pop() == "b"

    def test_add_at_time_zero(self):
        s = LimitedSet(maxlen=10, expires=1)
        s.add("foo", now=0)
        assert s.as_dict()["foo"] == 0
        assert pickle.loads(pickle.dumps(s)) == s
        s.purge(now=2)
        assert "foo" not in s

    def test_add_after_update_from_limited_set(self):
        other = LimitedSet()
        other.add("x", now=5.0)
        s = LimitedSet()
        s.update(other)
        s.add(1, now=5.0)
        assert list(s) == ["x", 1]
        assert s.pop() == "x"
        assert s.pop() == 1

    def test_update_from_limited_set_into_non_empty_set(self):
        other = LimitedSet()
        other.add("x", now=5.0)
        s = LimitedSet()
        s.add(1, now=5.0)
        s.update(other)
        assert list(s) == [1, "x"]

    def test_init_from_limited_set(self):
        other = LimitedSet()
        other.add("x", now=5.0)
        s = LimitedSet(data=other)
        s.add(1, now=5.0)
        assert list(s) == ["x", 1]

    def test_update_from_limited_set_keeps_its_order(self):
        other = LimitedSet()
        for item in ("c", "b", "a"):
            other.add(item, now=1.0)
        s = LimitedSet(maxlen=2)
        s.update(other)
        assert list(s) == ["b", "a"]
        assert len(s._heap) == len(s)
        assert other.as_dict() == {"c": 1.0, "b": 1.0, "a": 1.0}


class test_AttributeDict:
    def test_getattr__setattr(self):
        x = AttributeDict({"foo": "bar"})
        assert x["foo"] == "bar"
        with pytest.raises(AttributeError):
            x.bar
        x.bar = "foo"
        assert x["bar"] == "foo"


class test_ChainMap:
    def test_observers_not_shared(self):
        a = ChainMap()
        b = ChainMap()
        callback = Mock()
        a.bind_to(callback)
        b.update(x=1)
        callback.assert_not_called()
        a.update(x=1)
        callback.assert_called_once_with(x=1)

    def test_pop_translates_the_key(self):
        cm = ChainMap(key_t=lambda key: key + "!")
        cm["foo"] = 1

        assert cm.pop("foo") == 1
        assert "foo" not in cm

    def test_setdefault_translates_the_key_once(self):
        cm = ChainMap(key_t=lambda key: key + "!")

        cm.setdefault("foo", 1)
        cm.setdefault("foo", 2)

        assert cm.changes == {"foo!": 1}
