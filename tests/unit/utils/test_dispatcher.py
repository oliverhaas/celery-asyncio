import asyncio
import gc
import weakref

import pytest

from celery.utils.dispatch import Signal
from celery.utils.dispatch.signal import runs_on_loop
from celery.utils.eventloop import current_loop


def garbage_collect():
    gc.collect()


def receiver_1_arg(val, **kwargs):
    return val


class Callable:
    def __call__(self, val, **kwargs):
        return val

    def a(self, val, **kwargs):
        return val


a_signal = Signal(providing_args=["val"], use_caching=False)


class test_Signal:
    """Test suite for dispatcher (barely started)"""

    def _testIsClean(self, signal):
        """Assert that everything has been cleaned up automatically"""
        assert not signal.has_listeners()
        assert signal.receivers == []

    def test_exact(self):
        a_signal.connect(receiver_1_arg, sender=self)
        try:
            expected = [(receiver_1_arg, "test")]
            result = a_signal.send(sender=self, val="test")
            assert result == expected
        finally:
            a_signal.disconnect(receiver_1_arg, sender=self)
        self._testIsClean(a_signal)

    def test_ignored_sender(self):
        a_signal.connect(receiver_1_arg)
        try:
            expected = [(receiver_1_arg, "test")]
            result = a_signal.send(sender=self, val="test")
            assert result == expected
        finally:
            a_signal.disconnect(receiver_1_arg)
        self._testIsClean(a_signal)

    def test_garbage_collected(self):
        a = Callable()
        a_signal.connect(a.a, sender=self)
        expected = []
        del a
        garbage_collect()
        result = a_signal.send(sender=self, val="test")
        assert result == expected
        self._testIsClean(a_signal)

    @pytest.mark.parametrize("disconnect", [False, True])
    def test_dead_receiver_cleanup_preserves_list_identity(self, disconnect):
        signal = Signal()
        receivers = signal.receivers
        receiver = Callable()
        signal.connect(receiver, sender=self)
        if disconnect:
            signal.disconnect(receiver, sender=self)
        del receiver
        garbage_collect()

        signal.connect(receiver_1_arg, sender=self, weak=False)

        assert signal.receivers is receivers
        assert len(receivers) == 1
        assert signal.send(sender=self, val="test") == [(receiver_1_arg, "test")]

    @pytest.mark.parametrize("options", [{"weak": False}, {"retry": True}])
    def test_staticmethod_receiver(self, options):
        signal = Signal()

        class Receivers:
            @signal.connect(**options)
            @staticmethod
            def on_signal(val, **kwargs):
                return val

        assert [response for _, response in signal.send(sender=self, val="test")] == ["test"]

    def test_multiple_registration(self):
        a = Callable()
        result = None
        try:
            a_signal.connect(a)
            a_signal.connect(a)
            a_signal.connect(a)
            a_signal.connect(a)
            a_signal.connect(a)
            a_signal.connect(a)
            result = a_signal.send(sender=self, val="test")
            assert len(result) == 1
            assert len(a_signal.receivers) == 1
        finally:
            del a
            del result
            garbage_collect()
            self._testIsClean(a_signal)

    def test_uid_registration(self):

        def uid_based_receiver_1(**kwargs):
            pass

        def uid_based_receiver_2(**kwargs):
            pass

        a_signal.connect(uid_based_receiver_1, dispatch_uid="uid")
        try:
            a_signal.connect(uid_based_receiver_2, dispatch_uid="uid")
            assert len(a_signal.receivers) == 1
        finally:
            a_signal.disconnect(dispatch_uid="uid")
        self._testIsClean(a_signal)

    def test_robust(self):

        def fails(val, **kwargs):
            raise ValueError("this")

        a_signal.connect(fails)
        try:
            a_signal.send(sender=self, val="test")
        finally:
            a_signal.disconnect(fails)
        self._testIsClean(a_signal)

    async def test_a_receiver_on_a_running_loop_can_send_a_task(self):
        @self.app.task
        def add(x, y):
            return x + y

        def send(val, **kwargs):
            return add.delay(2, 2).id

        a_signal.connect(send)
        try:
            [(_, task_id)] = a_signal.send(sender=self, val="test")
        finally:
            a_signal.disconnect(send)
        assert isinstance(task_id, str)

    def test_disconnection(self):
        receiver_1 = Callable()
        receiver_2 = Callable()
        receiver_3 = Callable()
        try:
            try:
                a_signal.connect(receiver_1)
                a_signal.connect(receiver_2)
                a_signal.connect(receiver_3)
            finally:
                a_signal.disconnect(receiver_1)
            del receiver_2
            garbage_collect()
        finally:
            a_signal.disconnect(receiver_3)
        self._testIsClean(a_signal)

    def test_retry(self):

        class non_local:
            counter = 1

        def succeeds_eventually(val, **kwargs):
            non_local.counter += 1
            if non_local.counter < 3:
                raise ValueError("this")

            return val

        a_signal.connect(succeeds_eventually, sender=self, retry=True)
        try:
            result = a_signal.send(sender=self, val="test")
            assert non_local.counter == 3
            assert result[0][1] == "test"
        finally:
            a_signal.disconnect(succeeds_eventually, sender=self)
        self._testIsClean(a_signal)

    def test_retry_with_dispatch_uid(self):
        uid = "abc123"
        a_signal.connect(receiver_1_arg, sender=self, retry=True, dispatch_uid=uid)
        assert a_signal.receivers[0][0][0] == uid
        a_signal.disconnect(receiver_1_arg, sender=self, dispatch_uid=uid)
        self._testIsClean(a_signal)

    def test_boundmethod(self):
        a = Callable()
        a_signal.connect(a.a, sender=self)
        expected = [(a.a, "test")]
        garbage_collect()
        result = a_signal.send(sender=self, val="test")
        assert result == expected
        del a, result, expected
        garbage_collect()
        self._testIsClean(a_signal)

    def test_disconnect_retryable_decorator(self):
        # Regression test for https://github.com/celery/celery/issues/9119

        @a_signal.connect(sender=self, retry=True)
        def succeeds_eventually(val, **kwargs):
            return val

        try:
            a_signal.send(sender=self, val="test")
        finally:
            a_signal.disconnect(succeeds_eventually, sender=self)
        self._testIsClean(a_signal)


class Handler:
    def __init__(self, name):
        self.name = name

    def on_signal(self, **kwargs):
        return self.name


class test_bound_method_receivers:
    def test_two_instances_both_receive(self):
        signal = Signal(name="two-instances")
        first, second = Handler("first"), Handler("second")
        signal.connect(first.on_signal, weak=False)
        signal.connect(second.on_signal, weak=False)
        assert len(signal.receivers) == 2
        assert sorted(response for _, response in signal.send(sender=None)) == ["first", "second"]

    def test_the_same_bound_method_connects_once(self):
        signal = Signal(name="same-instance")
        handler = Handler("only")
        signal.connect(handler.on_signal, weak=False)
        signal.connect(handler.on_signal, weak=False)
        assert len(signal.receivers) == 1

    def test_disconnect_only_removes_the_given_instance(self):
        signal = Signal(name="disconnect-one")
        first, second = Handler("first"), Handler("second")
        signal.connect(first.on_signal, weak=False)
        signal.connect(second.on_signal, weak=False)
        assert signal.disconnect(first.on_signal)
        assert [response for _, response in signal.send(sender=None)] == ["second"]


class test_reconnect_does_not_leak_finalizers:
    def test_reconnecting_registers_one_finalizer(self):
        signal = Signal(name="reconnect")

        def receiver(**kwargs):
            return "ok"

        for _ in range(5):
            signal.connect(receiver)
        targets = [(finalizer.peek() or [None])[0] for finalizer in list(weakref.finalize._registry)]
        assert sum(target is receiver for target in targets) == 1
        assert len(signal.receivers) == 1


class test_caching_senders:
    def test_none_sender(self):
        signal = Signal(name="cached-none", use_caching=True)
        signal.connect(receiver_1_arg, weak=False)
        assert signal.send(sender=None, val="x") == [(receiver_1_arg, "x")]
        assert signal.send(sender=None, val="x") == [(receiver_1_arg, "x")]

    def test_string_sender(self):
        signal = Signal(name="cached-str", use_caching=True)
        signal.connect(receiver_1_arg, sender="worker@host", weak=False)
        assert signal.send(sender="worker@host", val="x") == [(receiver_1_arg, "x")]
        assert signal.send(sender="worker@host", val="x") == [(receiver_1_arg, "x")]
        assert signal.send(sender="other@host", val="x") == []

    def test_string_sender_cache_is_invalidated_by_connect(self):
        signal = Signal(name="cached-invalidate", use_caching=True)
        assert signal.send(sender="worker@host", val="x") == []
        signal.connect(receiver_1_arg, sender="worker@host", weak=False)
        assert signal.send(sender="worker@host", val="x") == [(receiver_1_arg, "x")]

    def test_weakrefable_sender_is_not_kept_alive(self):
        signal = Signal(name="cached-weak", use_caching=True)
        signal.connect(receiver_1_arg, weak=False)

        class Sender:
            pass

        sender = Sender()
        ref = weakref.ref(sender)
        signal.send(sender=sender, val="x")
        del sender
        garbage_collect()
        assert ref() is None


class test_async_receivers:
    @pytest.fixture
    def signal(self):
        signal = Signal(name="async", providing_args=["val"])

        async def areceiver(val, **kwargs):
            await asyncio.sleep(0)
            return f"async {val}", current_loop()

        async def failing(val, **kwargs):
            raise KeyError(val)

        def receiver(val, **kwargs):
            return f"sync {val}", current_loop()

        @runs_on_loop
        def quick(val, **kwargs):
            return f"quick {val}", current_loop()

        for some in areceiver, failing, receiver, quick:
            signal.connect(some, weak=False)
        return signal

    @pytest.mark.parametrize("loop_is_running", [False, True])
    def test_send_runs_them_to_their_end(self, signal, loop_is_running):
        async def send():
            return signal.send(sender=None, val="x")

        responses = asyncio.run(send()) if loop_is_running else signal.send(sender=None, val="x")

        (first, _), error, (third, _), (fourth, _) = [response for _, response in responses]
        assert [first, repr(error), third, fourth] == ["async x", "KeyError('x')", "sync x", "quick x"]

    async def test_asend_awaits_them_and_calls_the_others_in_a_thread(self, signal):
        loop = asyncio.get_running_loop()

        first, error, third, fourth = [response for _, response in await signal.asend(sender=None, val="x")]

        assert first == ("async x", loop)
        assert repr(error) == "KeyError('x')"
        assert third == ("sync x", None)
        assert fourth == ("quick x", loop)

    async def test_a_cancel_ends_asend(self, signal):
        async def hang(**kwargs):
            await asyncio.sleep(60)

        signal.connect(hang, weak=False)
        sending = asyncio.ensure_future(signal.asend(sender=None, val="x"))
        done, _ = await asyncio.wait([sending], timeout=0.1)
        assert not done
        sending.cancel()

        with pytest.raises(asyncio.CancelledError):
            await sending
