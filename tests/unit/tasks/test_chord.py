import threading
from contextlib import contextmanager
from unittest.mock import Mock, PropertyMock, patch, sentinel

import pytest

from celery import canvas, group, result, uuid
from celery.app.amqp import _callback_publish_retry
from celery.canvas import Signature
from celery.backends.base import CHORD_UNLOCK_DONE
from celery.exceptions import ChordError, MaxRetriesExceededError, Reject, Retry
from celery.result import AsyncResult, EagerResult, GroupResult


def passthru(x):
    return x


class AnySignatureWithTask(Signature):
    def __eq__(self, other):
        return self.task == other.task


class ChordCase:
    def setup_method(self):

        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        self.add = add


class TSR(GroupResult):
    is_ready = True
    value = None

    def ready(self):
        return self.is_ready

    def join(self, propagate=True, **kwargs):
        if propagate:
            for value in self.value:
                if isinstance(value, Exception):
                    raise value
        return self.value

    join_native = join

    def _failed_join_report(self):
        for value in self.value:
            if isinstance(value, Exception):
                yield EagerResult("some_id", value, "FAILURE")


class TSRNoReport(TSR):
    def _failed_join_report(self):
        return iter([])


@contextmanager
def patch_unlock_retry(app):
    unlock = app.tasks["celery.chord_unlock"]
    retry = Mock()
    retry.return_value = Retry()
    prev, unlock.retry = unlock.retry, retry
    try:
        yield unlock, retry
    finally:
        unlock.retry = prev


class test_unlock_chord_task(ChordCase):
    def test_unlock_ready(self):

        class AlwaysReady(TSR):
            is_ready = True
            value = [2, 4, 8, 6]

        with self._chord_context(AlwaysReady) as (cb, retry, _):
            cb.type.apply_async.assert_called_with(
                ([2, 4, 8, 6],),
                {},
                task_id=cb.id,
            )
            # didn't retry
            assert not retry.call_count

    def test_deps_ready_fails(self):
        GroupResult = Mock(name="GroupResult")
        GroupResult.return_value.ready.side_effect = KeyError("foo")
        unlock_chord = self.app.tasks["celery.chord_unlock"]

        with patch.object(self.app.backend, "chord_error_from_stack") as fail, pytest.raises(KeyError):
            unlock_chord("groupid", Mock(), result=[Mock()], GroupResult=GroupResult, result_from_tuple=Mock())
        fail.assert_called_once()
        assert isinstance(fail.call_args.kwargs["exc"], ChordError)

    @pytest.mark.parametrize("error", [Reject(OSError("refused"), requeue=False), MaxRetriesExceededError()])
    def test_a_retry_that_cannot_be_scheduled_fails_the_chord(self, error):
        class NeverReady(TSR):
            is_ready = False

        def setup(callback):
            self.app.tasks["celery.chord_unlock"].retry.side_effect = error

        with (
            patch.object(self.app.backend, "chord_error_from_stack") as fail,
            pytest.raises(type(error)),
            self._chord_context(NeverReady, setup),
        ):
            pass
        fail.assert_called_once()
        assert fail.call_args.kwargs["callback"].id == "callback_id"
        assert isinstance(fail.call_args.kwargs["exc"], ChordError)

    def test_a_ready_error_then_a_refused_retry_names_both(self):
        class ReadyRaises(TSR):
            def ready(self):
                raise KeyError("backend down")

        def setup(callback):
            self.app.tasks["celery.chord_unlock"].retry.side_effect = Reject(OSError("refused"), requeue=False)

        with (
            patch.object(self.app.backend, "chord_error_from_stack") as fail,
            pytest.raises(Reject),
            self._chord_context(ReadyRaises, setup),
        ):
            pass
        message = str(fail.call_args.kwargs["exc"])
        assert "refused" in message
        assert "backend down" in message

    def test_a_redelivered_run_does_not_dispatch_the_body_again(self):
        class AlwaysReady(TSR):
            is_ready = True
            value = [2, 4]

        with self._chord_context(AlwaysReady, group_id="gid-redelivered") as (cb, retry, fail):
            cb.type.apply_async.assert_called_once()
            unlock = self.app.tasks["celery.chord_unlock"]
            unlock("gid-redelivered", cb, result=[self.app.AsyncResult("1")], GroupResult=AlwaysReady)
            cb.type.apply_async.assert_called_once()
            retry.assert_not_called()
            fail.assert_not_called()

    def test_a_run_waits_while_another_run_finishes_the_chord(self):
        class AlwaysReady(TSR):
            is_ready = True
            value = [2, 4]

        self.app.backend.try_claim_chord_unlock("gid-claimed")
        with self._chord_context(AlwaysReady, group_id="gid-claimed", interval=10, max_retries=30) as (cb, retry, _):
            cb.type.apply_async.assert_not_called()
            retry.assert_called_with(countdown=10, max_retries=30)

    def test_a_run_takes_over_the_claim_of_a_lost_run(self):
        class AlwaysReady(TSR):
            is_ready = True
            value = [2, 4]

        backend = self.app.backend
        backend.set(backend.get_key_for_chord("gid-lost", ".unlock"), "0")
        with self._chord_context(AlwaysReady, group_id="gid-lost") as (cb, retry, _):
            cb.type.apply_async.assert_called_once()
            retry.assert_not_called()
        assert backend.get(backend.get_key_for_chord("gid-lost", ".unlock")) == CHORD_UNLOCK_DONE

    def test_a_claim_that_raises_does_not_keep_the_body_back(self):
        class AlwaysReady(TSR):
            is_ready = True
            value = [2, 4]

        with patch.object(self.app.backend, "try_claim_chord_unlock", side_effect=OSError("read-only")):
            with self._chord_context(AlwaysReady) as (cb, retry, fail):
                cb.type.apply_async.assert_called_once()
                retry.assert_not_called()
                fail.assert_not_called()

    def test_the_body_publish_is_bounded_like_that_of_a_link(self):
        class AlwaysReady(TSR):
            is_ready = True
            value = [2, 4]

        bounded = []

        def setup(callback):
            callback.apply_async.side_effect = lambda *a, **kw: bounded.append(_callback_publish_retry.get())

        with self._chord_context(AlwaysReady, setup):
            assert bounded == [True]
            assert not _callback_publish_retry.get()

    def test_callback_fails(self):

        class AlwaysReady(TSR):
            is_ready = True
            value = [2, 4, 8, 6]

        def setup(callback):
            callback.apply_async.side_effect = OSError()

        with self._chord_context(AlwaysReady, setup) as (cb, retry, fail):
            fail.assert_called()
            assert fail.call_args[0][0] == cb.id
            assert isinstance(fail.call_args[1]["exc"], ChordError)
            assert isinstance(fail.call_args[1]["exc"].__cause__, OSError)

    def test_unlock_ready_failed(self):

        class Failed(TSR):
            is_ready = True
            value = [2, KeyError("foo"), 8, 6]

        with self._chord_context(Failed) as (cb, retry, fail_current):
            cb.type.apply_async.assert_not_called()
            # didn't retry
            assert not retry.call_count
            fail_current.assert_called()
            assert fail_current.call_args[0][0] == cb.id
            error = fail_current.call_args[1]["exc"]
            assert isinstance(error, ChordError)
            assert str(error) == "Dependency some_id raised KeyError('foo')"
            assert isinstance(error.__cause__, KeyError)

    def test_unlock_ready_failed_no_culprit(self):
        class Failed(TSRNoReport):
            is_ready = True
            value = [2, KeyError("foo"), 8, 6]

        with self._chord_context(Failed) as (cb, retry, fail_current):
            fail_current.assert_called()
            assert fail_current.call_args[0][0] == cb.id
            assert isinstance(fail_current.call_args[1]["exc"], ChordError)
            assert isinstance(fail_current.call_args[1]["exc"].__cause__, KeyError)

    @contextmanager
    def _chord_context(self, ResultCls, setup=None, group_id=None, **kwargs):
        @self.app.task(shared=False)
        def callback(*args, **kwargs):
            pass

        self.app.finalize()

        pts, result.GroupResult = result.GroupResult, ResultCls
        callback.apply_async = Mock()
        callback_s = callback.s()
        callback_s.id = "callback_id"
        fail_current = self.app.backend.fail_from_current_stack = Mock()
        try:
            with patch_unlock_retry(self.app) as (unlock, retry):
                signature, canvas.maybe_signature = (
                    canvas.maybe_signature,
                    passthru,
                )
                if setup:
                    setup(callback)
                try:
                    assert self.app.tasks["celery.chord_unlock"] is unlock
                    try:
                        unlock(
                            group_id or uuid(),
                            callback_s,
                            result=[self.app.AsyncResult(r) for r in ["1", 2, 3]],
                            GroupResult=ResultCls,
                            **kwargs,
                        )
                    except Retry:
                        pass
                finally:
                    canvas.maybe_signature = signature
                yield callback_s, retry, fail_current
        finally:
            result.GroupResult = pts

    def test_when_not_ready(self):
        class NeverReady(TSR):
            is_ready = False

        with self._chord_context(NeverReady, interval=10, max_retries=30) as (cb, retry, fail):
            cb.type.apply_async.assert_not_called()
            # did retry, and didn't fail the chord
            retry.assert_called_with(countdown=10, max_retries=30)
            fail.assert_not_called()

    def test_retry_carries_the_exchange_type_when_the_header_is_not_ready(self):
        class NeverReady(TSR):
            is_ready = False

        with self._chord_context(
            NeverReady,
            interval=10,
            max_retries=30,
            _chord_unlock_exchange_type="topic",
        ) as (cb, retry, _):
            cb.type.apply_async.assert_not_called()
            retry.assert_called_with(countdown=10, max_retries=30, exchange_type="topic")

    def test_retry_carries_the_exchange_type_when_the_header_check_fails(self):
        class Exploding(TSR):
            def ready(self):
                raise KeyError("boom")

        with self._chord_context(
            Exploding,
            interval=10,
            max_retries=30,
            _chord_unlock_exchange_type="topic",
        ) as (cb, retry, _):
            cb.type.apply_async.assert_not_called()
            assert retry.call_args.kwargs["exchange_type"] == "topic"

    def test_when_not_ready_with_configured_chord_retry_interval(self):
        class NeverReady(TSR):
            is_ready = False

        self.app.conf.result_chord_retry_interval, prev = 42, self.app.conf.result_chord_retry_interval
        try:
            with self._chord_context(NeverReady, max_retries=30) as (cb, retry, _):
                cb.type.apply_async.assert_not_called()
                # did retry
                retry.assert_called_with(countdown=42, max_retries=30)
        finally:
            self.app.conf.result_chord_retry_interval = prev

    def test_is_in_registry(self):
        assert "celery.chord_unlock" in self.app.tasks

    def _test_unlock_join_timeout(self, timeout):
        class MockJoinResult(TSR):
            is_ready = True
            value = [(None,)]
            join = Mock(return_value=value)
            join_native = join

        self.app.conf.result_chord_join_timeout = timeout
        with self._chord_context(MockJoinResult):
            MockJoinResult.join.assert_called_with(
                timeout=timeout,
                propagate=True,
            )

    def test_unlock_join_timeout_default(self):
        self._test_unlock_join_timeout(
            timeout=self.app.conf.result_chord_join_timeout,
        )

    def test_unlock_join_timeout_custom(self):
        self._test_unlock_join_timeout(timeout=5.0)

    def test_unlock_with_chord_params_default(self):
        @self.app.task(shared=False)
        def mul(x, y):
            return x * y

        from celery import chord

        g = group(mul.s(1, 1), mul.s(2, 2))
        body = mul.s()
        ch = chord(g, body, interval=10)

        with patch.object(ch, "run") as run:
            ch.apply_async()
            run.assert_called_once_with(
                AnySignatureWithTask(g),
                mul.s(),
                (),
                task_id=None,
                kwargs={},
                interval=10,
            )

    def test_unlock_with_chord_params_and_task_id(self):
        @self.app.task(shared=False)
        def mul(x, y):
            return x * y

        from celery import chord

        g = group(mul.s(1, 1), mul.s(2, 2))
        body = mul.s()
        ch = chord(g, body, interval=10)

        with patch.object(ch, "run") as run:
            ch.apply_async(task_id=sentinel.task_id)

            run.assert_called_once_with(
                AnySignatureWithTask(g),
                mul.s(),
                (),
                task_id=sentinel.task_id,
                kwargs={},
                interval=10,
            )


class test_chord(ChordCase):
    def test_eager(self):
        from celery import chord

        @self.app.task(shared=False)
        def addX(x, y):
            return x + y

        @self.app.task(shared=False)
        def sumX(n):
            return sum(n)

        self.app.conf.task_always_eager = True
        x = chord(addX.s(i, i) for i in range(10))
        body = sumX.s()
        result = x(body)
        assert result.get() == sum(i + i for i in range(10))

    def test_apply(self):
        self.app.conf.task_always_eager = False
        from celery import chord

        m = Mock()
        m.app.conf.task_always_eager = False
        m.AsyncResult = AsyncResult
        prev, chord.run = chord.run, m
        try:
            x = chord(self.add.s(i, i) for i in range(10))
            body = self.add.s(2)
            result = x(body)
            assert result.id
            # does not modify original signature
            with pytest.raises(KeyError):
                body.options["task_id"]
            chord.run.assert_called()
        finally:
            chord.run = prev

    def test_init(self):
        from celery import chord
        from celery.utils.serialization import pickle

        @self.app.task(shared=False)
        def addX(x, y):
            return x + y

        @self.app.task(shared=False)
        def sumX(n):
            return sum(n)

        x = chord(addX.s(i, i) for i in range(10))
        # kwargs used to nest and recurse in serialization/deserialization
        # (#6810)
        assert x.kwargs["kwargs"] == {}
        assert pickle.loads(pickle.dumps(x)).kwargs == x.kwargs


class test_add_to_chord:
    def setup_method(self):

        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        self.add = add

        @self.app.task(shared=False, bind=True)
        def adds(self, sig, lazy=False):
            return self.add_to_chord(sig, lazy)

        self.adds = adds

        @self.app.task(shared=False, bind=True)
        def add_to_all(self, nums, val):
            for num in nums:
                self.add_to_chord(add.s(num, val))
            return 0

        self.add_to_all = add_to_all

        @self.app.task(shared=False)
        def identity(x):
            return x

        self.identity = identity

    def test_add_to_chord_in_an_eager_chord(self):
        self.app.conf.task_always_eager = True
        c = canvas.chord([self.add_to_all.s([1, 2], 4), self.add.si(10, 10)], self.identity.s())

        assert c.delay().get() == [0, 20, 5, 6]

    async def test_aadd_to_chord_in_an_eager_chord(self):
        add = self.add

        @self.app.task(shared=False, bind=True)
        async def aadd_to_all(self, nums, val):
            for num in nums:
                await self.aadd_to_chord(add.s(num, val))
            return 0

        c = canvas.chord([aadd_to_all.s([1, 2], 4), self.add.si(10, 10)], self.identity.s())

        assert (await c.aapply()).get() == [0, 20, 5, 6]

    def test_add_to_chord_lazy_in_an_eager_chord_is_refused(self):
        add = self.add

        @self.app.task(shared=False, bind=True)
        def add_lazy(self):
            self.add_to_chord(add.s(1, 2), lazy=True)
            return 0

        with pytest.raises(NotImplementedError):
            canvas.chord([add_lazy.s()], self.identity.s()).apply().get()

    def test_add_to_chord_from_a_task_added_to_an_eager_chord(self):
        add_to_all = self.add_to_all

        @self.app.task(shared=False, bind=True)
        def add_one_that_adds(self):
            self.add_to_chord(add_to_all.s([1], 4))
            return "outer"

        c = canvas.chord([add_one_that_adds.s()], self.identity.s())

        assert sorted(c.apply().get(), key=str) == [0, 5, "outer"]

    def test_add_to_chord_after_a_retry_in_an_eager_chord(self):
        add = self.add

        @self.app.task(shared=False, bind=True, max_retries=1)
        def add_then_retry(self):
            if self.request.retries < 1:
                raise self.retry(countdown=0)
            self.add_to_chord(add.s(1, 2))
            return "retried"

        c = canvas.chord([add_then_retry.s()], self.identity.s())

        assert c.apply().get() == ["retried", 3]

    def test_a_failed_task_added_to_an_eager_chord_fails_it_like_a_header_task(self):
        @self.app.task(shared=False)
        def fail():
            raise KeyError("added")

        @self.app.task(shared=False, bind=True)
        def add_failing(self):
            self.add_to_chord(fail.s())
            return 0

        c = canvas.chord([add_failing.s()], self.identity.s())

        with pytest.raises(KeyError):
            c.apply().get()
        first, second = c.apply(propagate=False).get()
        assert first == 0
        assert isinstance(second, KeyError)

    @pytest.mark.parametrize(
        ("make_added", "parts"),
        [
            (lambda add: canvas.chain(add.s(1, 1), add.s(3)), [5]),
            (lambda add: canvas.group(add.s(1, 1), add.s(2, 2)), [2, 4]),
            (lambda add: canvas.chain(add.s(1, 1), canvas.group(add.s(1), add.s(2))), [3, 4]),
            (lambda add: canvas.chord([add.s(1, 1)], canvas.group(add.s([1]), add.s([2]))), [[2, 1], [2, 2]]),
        ],
        ids=["chain", "group", "chain_with_group", "chord"],
    )
    @pytest.mark.parametrize("eager", [False, True])
    def test_a_canvas_added_to_a_chord_adds_every_result_it_ends_with(self, make_added, parts, eager):
        adds, added = self.adds, make_added(self.add)
        if eager:

            @self.app.task(shared=False, bind=True)
            def add_canvas(self):
                self.add_to_chord(added)
                return "header"

            assert canvas.chord([add_canvas.s()], self.identity.s()).apply().get() == ["header", *parts]
            return
        self.app.backend.add_to_chord = Mock(name="add_to_chord")
        adds.request.update(id=uuid(), group="gid", chord=self.identity.s())

        adds.run(added, lazy=True)

        results = [call.args for call in self.app.backend.add_to_chord.call_args_list]
        assert [group_id for group_id, _ in results] == ["gid"] * len(parts)
        assert len({result.id for _, result in results}) == len(parts)

    async def test_aadd_to_chord_does_not_block_the_loop(self):
        threads = []
        self.app.backend.add_to_chord = Mock(side_effect=lambda *args: threads.append(threading.get_ident()))
        self.adds.request.update(id=uuid(), group="gid", chord=self.identity.s())

        await self.adds.aadd_to_chord(self.add.s(1, 1), lazy=True)

        assert threads
        assert threading.get_ident() not in threads

    @patch("celery.Celery.backend", new=PropertyMock(name="backend"))
    def test_add_to_chord(self):
        sig = self.add.s(2, 2)
        sig.apply_async = Mock(name="sig.apply_async")
        self.adds.request.group = uuid()
        self.adds.request.id = uuid()

        with pytest.raises(ValueError):
            # task not part of chord
            self.adds.run(sig)
        self.adds.request.chord = self.add.s()

        res1 = self.adds.run(sig, True)
        assert res1 == sig
        assert sig.options["task_id"]
        assert sig.options["group_id"] == self.adds.request.group
        assert sig.options["chord"] == self.adds.request.chord
        sig.apply_async.assert_not_called()
        self.app.backend.add_to_chord.assert_called_with(
            self.adds.request.group,
            sig.freeze(),
        )

        self.app.backend.reset_mock()
        sig2 = self.add.s(4, 4)
        sig2.apply_async = Mock(name="sig2.apply_async")
        res2 = self.adds.run(sig2)
        assert res2 == sig2.apply_async.return_value
        assert sig2.options["task_id"]
        assert sig2.options["group_id"] == self.adds.request.group
        assert sig2.options["chord"] == self.adds.request.chord
        sig2.apply_async.assert_called_with()
        self.app.backend.add_to_chord.assert_called_with(
            self.adds.request.group,
            sig2.freeze(),
        )


class test_apply_tasks_ordering(ChordCase):
    """Verify set_chord_size is written before the last header task is dispatched.

    The header may be a generator that has to be published as it is consumed
    (#3021), so the size cannot be known before the first dispatch. Writing it
    before the last one is what matters: every part return after that point
    sees the size, and the last one always does, so the completion check
    cannot be skipped by the whole header finishing early.
    """

    def test_set_chord_size_called_before_last_apply_async(self):
        from celery import chord

        body = self.add.signature((0, 0))
        header = [self.add.signature((i, i)) for i in range(5)]
        chord_sig = chord(header, body)

        call_order = []
        with (
            patch.object(self.app.backend, "set_chord_size") as mock_set_size,
            patch("celery.canvas.Signature.apply_async") as mock_apply,
        ):
            mock_set_size.side_effect = lambda *a, **kw: call_order.append("set_chord_size")
            mock_apply.side_effect = lambda *a, **kw: call_order.append("apply_async")
            chord_sig.apply_async()

        assert call_order.count("set_chord_size") == 1
        assert call_order.count("apply_async") == len(header)
        assert call_order[-2:] == ["set_chord_size", "apply_async"]

    def test_generator_group_is_published_as_it_is_consumed(self):
        from celery import group

        events = []

        def members():
            for i in range(6):
                events.append(f"yield {i}")
                yield self.add.signature((i, i))

        with patch("celery.canvas.Signature.apply_async") as mock_apply:
            mock_apply.side_effect = lambda *a, **kw: events.append("apply_async")
            group(members()).apply_async()

        # Members are published while the generator is still being consumed,
        # not after it runs out (#3021). How far ahead the regen layers read is
        # an implementation detail, so this only pins the ordering property.
        assert "apply_async" in events[: events.index("yield 5")]
        assert events.count("apply_async") == 6


class test_Chord_task(ChordCase):
    @patch("celery.Celery.backend", new=PropertyMock(name="backend"))
    def test_run(self):
        self.app.backend.cleanup = Mock()
        self.app.backend.cleanup.__name__ = "cleanup"
        Chord = self.app.tasks["celery.chord"]

        body = self.add.signature()
        Chord(group(self.add.signature((i, i)) for i in range(5)), body)
        Chord([self.add.signature((j, j)) for j in range(5)], body)
        assert self.app.backend.apply_chord.call_count == 2

    @patch("celery.Celery.backend", new=PropertyMock(name="backend"))
    def test_run__chord_size_set(self):
        Chord = self.app.tasks["celery.chord"]
        body = self.add.signature()
        group_size = 4
        group1 = group(self.add.signature((i, i)) for i in range(group_size))
        result = Chord(group1, body)

        self.app.backend.set_chord_size.assert_called_once_with(result.parent.id, group_size)
