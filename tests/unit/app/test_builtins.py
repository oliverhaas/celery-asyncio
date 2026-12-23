import asyncio
from unittest.mock import ANY, Mock, patch

import pytest

from celery import chord, group
from celery.app import builtins
from celery.exceptions import Replaced, Retry
from celery.utils.functional import pass1


class BuiltinsCase:
    def setup_method(self):
        @self.app.task(shared=False)
        def xsum(x):
            return sum(x)

        self.xsum = xsum

        @self.app.task(shared=False)
        def add(x, y):
            return x + y

        self.add = add


class test_backend_cleanup(BuiltinsCase):
    def test_run(self):
        self.app.backend.cleanup = Mock()
        self.app.backend.cleanup.__name__ = "cleanup"
        cleanup_task = builtins.add_backend_cleanup_task(self.app)
        cleanup_task()
        self.app.backend.cleanup.assert_called()


class test_accumulate(BuiltinsCase):
    def setup_method(self):
        self.accumulate = self.app.tasks["celery.accumulate"]

    def test_with_index(self):
        assert self.accumulate(1, 2, 3, 4, index=0) == 1

    def test_no_index(self):
        assert self.accumulate(1, 2, 3, 4), (1, 2, 3 == 4)


class test_map(BuiltinsCase):
    def test_run(self):

        @self.app.task(shared=False)
        def map_mul(x):
            return x[0] * x[1]

        res = self.app.tasks["celery.map"](
            map_mul,
            [(2, 2), (4, 4), (8, 8)],
        )
        assert res, [4, 16 == 64]


class test_starmap(BuiltinsCase):
    def test_run(self):

        @self.app.task(shared=False)
        def smap_mul(x, y):
            return x * y

        res = self.app.tasks["celery.starmap"](
            smap_mul,
            [(2, 2), (4, 4), (8, 8)],
        )
        assert res, [4, 16 == 64]


class test_items_of_map_and_starmap(BuiltinsCase):
    @pytest.mark.parametrize("name, items", [("celery.map", [1, 2, 3]), ("celery.starmap", [(1,), (2,), (3,)])])
    def test_async_items_run_one_after_the_other(self, name, items):
        steps = []

        @self.app.task(shared=False)
        async def double(x):
            steps.append(f"start {x}")
            await asyncio.sleep(0)
            steps.append(f"end {x}")
            return x * 2

        assert self.app.tasks[name].apply((double.s(), items)).get() == [2, 4, 6]
        assert steps == ["start 1", "end 1", "start 2", "end 2", "start 3", "end 3"]

    @pytest.mark.parametrize("is_async", [False, True])
    def test_a_retry_runs_only_the_items_that_are_not_done(self, is_async):
        runs = []

        def flaky(self_, x):
            runs.append((x, self_.request.retries))
            if x == 2 and self_.request.retries < 2:
                raise self_.retry(countdown=0)
            return x

        async def aflaky(self_, x):
            return flaky(self_, x)

        task = self.app.task(aflaky if is_async else flaky, bind=True, shared=False)

        assert self.app.tasks["celery.map"].apply((task.s(), [1, 2, 3])).get() == [1, 2, 3]
        assert runs == [(1, 0), (2, 0), (2, 1), (2, 2), (3, 0)]

    def test_a_worker_without_batches_can_run_a_retried_batch(self):
        @self.app.task(bind=True, shared=False)
        def retrying(self_, x):
            raise self_.retry(countdown=0)

        xmap = self.app.tasks["celery.map"]
        xmap.push_request(id="the-id", called_directly=False)
        try:
            with pytest.raises(Retry) as retry:
                xmap.run(retrying.s(), [1, 2])
        finally:
            xmap.pop_request()

        kwargs = retry.value.sig.kwargs
        assert kwargs == {"task": ANY, "it": [1, 2]}
        assert kwargs["task"]["task"] == retrying.name

    def test_an_item_out_of_retries_fails_the_batch_with_its_error(self):
        @self.app.task(bind=True, shared=False, max_retries=1)
        def failing(self_, x):
            raise self_.retry(exc=KeyError(x), countdown=0)

        with pytest.raises(KeyError, match="1"):
            self.app.tasks["celery.map"].apply((failing.s(), [1, 2])).get()


class test_chunks(BuiltinsCase):
    @patch("celery.canvas.chunks.apply_chunks")
    def test_run(self, apply_chunks):

        @self.app.task(shared=False)
        def chunks_mul(l):
            return l

        self.app.tasks["celery.chunks"](
            chunks_mul,
            [(2, 2), (4, 4), (8, 8)],
            1,
        )
        apply_chunks.assert_called()

    def test_the_next_task_gets_the_results_of_the_chunks(self):
        received = []

        @self.app.task(shared=False)
        def next_task(results):
            received.append(results)

        chunks = self.app.tasks["celery.chunks"]
        chunks.push_request(id="chunks-id", callbacks=[next_task.s()], called_directly=False)
        try:
            with patch("celery.app.task._publish_from_any_context") as publish, pytest.raises(Replaced):
                chunks(self.add.s(), [(1, 1), (2, 2), (3, 3)], 2)
        finally:
            chunks.pop_request()

        self.app.conf.task_always_eager = True
        publish.call_args.args[0].apply()
        assert received == [[[2, 4], [6]]]


class test_group(BuiltinsCase):
    def setup_method(self):
        self.maybe_signature = self.patching("celery.canvas.maybe_signature")
        self.maybe_signature.side_effect = pass1
        self.app.conf.task_always_eager = True
        self.task = builtins.add_group_task(self.app)
        super().setup_method()

    def test_apply_async_eager(self):
        self.task.apply = Mock(name="apply")
        self.task.apply_async((1, 2, 3, 4, 5))
        self.task.apply.assert_called()

    def mock_group(self, *tasks):
        g = group(*tasks, app=self.app)
        result = g.freeze()
        for task in g.tasks:
            task.clone = Mock(name="clone")
            task.clone.attach_mock(Mock(), "apply_async")
        return g, result

    @patch("celery.app.base.Celery.current_worker_task")
    def test_task(self, current_worker_task):
        g, result = self.mock_group(self.add.s(2), self.add.s(4))
        self.task(g.tasks, result, result.id, (2,)).results
        g.tasks[0].clone().apply_async.assert_called_with(
            group_id=result.id,
            add_to_parent=False,
        )
        current_worker_task.add_trail.assert_called_with(result)

    @patch("celery.app.base.Celery.current_worker_task")
    def test_task__disable_add_to_parent(self, current_worker_task):
        g, result = self.mock_group(self.add.s(2, 2), self.add.s(4, 4))
        self.task(g.tasks, result, result.id, None, add_to_parent=False)
        current_worker_task.add_trail.assert_not_called()


class test_chain(BuiltinsCase):
    def setup_method(self):
        super().setup_method()
        self.task = builtins.add_chain_task(self.app)

    def test_not_implemented(self):
        with pytest.raises(NotImplementedError):
            self.task()


class test_chord(BuiltinsCase):
    def setup_method(self):
        self.task = builtins.add_chord_task(self.app)
        super().setup_method()

    def test_apply_async(self):
        x = chord([self.add.s(i, i) for i in range(10)], body=self.xsum.s())
        r = x.apply_async()
        assert r
        assert r.parent

    def test_run_header_not_group(self):
        self.task([self.add.s(i, i) for i in range(10)], self.xsum.s())

    def test_forward_options(self):
        body = self.xsum.s()
        x = chord([self.add.s(i, i) for i in range(10)], body=body)
        x.run = Mock(name="chord.run(x)")
        x.apply_async(group_id="some_group_id")
        x.run.assert_called()
        resbody = x.run.call_args[0][1]
        assert resbody.options["group_id"] == "some_group_id"
        x2 = chord([self.add.s(i, i) for i in range(10)], body=body)
        x2.run = Mock(name="chord.run(x2)")
        x2.apply_async(chord="some_chord_id")
        x2.run.assert_called()
        resbody = x2.run.call_args[0][1]
        assert resbody.options["chord"] == "some_chord_id"

    def test_apply_eager(self):
        self.app.conf.task_always_eager = True
        x = chord([self.add.s(i, i) for i in range(10)], body=self.xsum.s())
        r = x.apply_async()
        assert r.get() == 90

    def test_apply_eager_with_arguments(self):
        self.app.conf.task_always_eager = True
        x = chord([self.add.s(i) for i in range(10)], body=self.xsum.s())
        r = x.apply_async([1])
        assert r.get() == 55
