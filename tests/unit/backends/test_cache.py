import threading
from unittest.mock import Mock, call, patch

import pytest

from celery import signature, states, uuid
from celery.app.task import Context
from celery.backends.base import COMPRESSED_PAYLOAD_MAGIC
from celery.backends.cache import CacheBackend, backends
from celery.exceptions import ImproperlyConfigured
from celery.result import GroupResult


class SomeClass:
    def __init__(self, data):
        self.data = data


class test_CacheBackend:
    def setup_method(self):
        self.app.conf.result_serializer = "pickle"
        self.tb = CacheBackend(backend="memory://", app=self.app)
        self.tid = uuid()

    def test_no_backend(self):
        self.app.conf.cache_backend = None
        with pytest.raises(ImproperlyConfigured):
            CacheBackend(backend=None, app=self.app)

    def test_memory_client_is_shared(self):
        """This test verifies that memory:// backend state is shared over multiple threads"""
        from threading import Thread

        t = Thread(target=lambda: CacheBackend(backend="memory://", app=self.app).set("test", 12345))
        t.start()
        t.join()
        assert self.tb.client.get("test") == 12345

    def test_mark_as_done(self):
        assert self.tb.get_state(self.tid) == states.PENDING
        assert self.tb.get_result(self.tid) is None

        self.tb.mark_as_done(self.tid, 42)
        assert self.tb.get_state(self.tid) == states.SUCCESS
        assert self.tb.get_result(self.tid) == 42

    def test_a_compressed_result_survives_a_round_trip(self):
        self.app.conf.result_compression = "gzip"
        tb = CacheBackend(backend="memory://", app=self.app)
        tb.mark_as_done(self.tid, 42)
        assert tb.get(tb.get_key_for_task(self.tid)).startswith(COMPRESSED_PAYLOAD_MAGIC)
        assert tb.get_result(self.tid) == 42

    def test_is_pickled(self):
        result = {"foo": "baz", "bar": SomeClass(12345)}
        self.tb.mark_as_done(self.tid, result)
        # is serialized properly.
        rindb = self.tb.get_result(self.tid)
        assert rindb.get("foo") == "baz"
        assert rindb.get("bar").data == 12345

    def test_mark_as_failure(self):
        try:
            raise KeyError("foo")
        except KeyError as exception:
            self.tb.mark_as_failure(self.tid, exception)
            assert self.tb.get_state(self.tid) == states.FAILURE
            assert isinstance(self.tb.get_result(self.tid), KeyError)

    def test_apply_chord(self):
        tb = CacheBackend(backend="memory://", app=self.app)
        result_args = (
            uuid(),
            [self.app.AsyncResult(uuid()) for _ in range(3)],
        )
        tb.apply_chord(result_args, None)
        assert self.app.GroupResult.restore(result_args[0], backend=tb) == self.app.GroupResult(*result_args)

    @patch("celery.result.GroupResult.restore")
    def test_on_chord_part_return(self, restore):
        tb = CacheBackend(backend="memory://", app=self.app)

        deps = Mock()
        restore.return_value = deps
        task = Mock()
        task.name = "foobarbaz"
        self.app.tasks["foobarbaz"] = task
        task.request.chord = signature(task)

        result_args = (
            uuid(),
            [self.app.AsyncResult(uuid()) for _ in range(3)],
        )
        task.request.group = result_args[0]
        tb.apply_chord(result_args, None)

        header_ids = [uuid(), uuid()]
        deps.results = [self.app.AsyncResult(task_id) for task_id in header_ids]
        for task_id in header_ids:
            tb.mark_as_done(task_id, 10)

        deps.join_native.assert_not_called()
        task.request.id = header_ids[0]
        tb.on_chord_part_return(task.request, "SUCCESS", 10)
        deps.join_native.assert_not_called()

        task.request.id = header_ids[1]
        tb.on_chord_part_return(task.request, "SUCCESS", 10)
        deps.join_native.assert_called_with(propagate=True, timeout=3.0)
        deps.delete.assert_called_with()

    def test_mget(self):
        self.tb._set_with_state("foo", 1, states.SUCCESS)
        self.tb._set_with_state("bar", 2, states.SUCCESS)

        assert self.tb.mget(["foo", "bar"]) == {"foo": 1, "bar": 2}

    def test_forget(self):
        self.tb.mark_as_done(self.tid, {"foo": "bar"})
        x = self.app.AsyncResult(self.tid, backend=self.tb)
        x.forget()
        assert x.result is None

    def test_process_cleanup(self):
        self.tb.process_cleanup()

    def test_expires_as_int(self):
        tb = CacheBackend(backend="memory://", expires=10, app=self.app)
        assert tb.expires == 10

    def test_unknown_backend_raises_ImproperlyConfigured(self):
        with pytest.raises(ImproperlyConfigured):
            CacheBackend(backend="unknown://", app=self.app)

    def test_as_uri_no_servers(self):
        assert self.tb.as_uri() == "memory:///"

    def test_backends(self):
        for name, fun in backends.items():
            assert fun()


class test_CacheBackend_chord_parts:
    """A chord on the memory cache completes once, however often its header tasks run."""

    def setup_method(self):
        self.app.conf.result_chord_join_timeout = 0.1
        self.tb = CacheBackend(backend="memory://", app=self.app)
        self.gid = uuid()
        self.ids = [uuid(), uuid()]
        self.body = signature("body", app=self.app)
        self.body.delay = Mock(name="body.delay")
        self.tb.apply_chord((self.gid, [self.app.AsyncResult(task_id) for task_id in self.ids]), self.body)

    def header_returns(self, index, retval):
        request = Context(id=self.ids[index], group=self.gid, group_index=index, chord=self.body)
        self.tb.mark_as_done(self.ids[index], retval, request=request)

    def test_a_header_task_run_twice_does_not_complete_the_chord_early(self):
        with patch.object(self.tb, "chord_error_from_stack") as fail:
            self.header_returns(0, 1)
            self.header_returns(0, 1)
            fail.assert_not_called()
            self.body.delay.assert_not_called()
            self.header_returns(1, 2)
        fail.assert_not_called()
        self.body.delay.assert_called_once_with([1, 2])

    @pytest.mark.parametrize("size_is_sent", [True, False])
    def test_a_group_at_the_end_of_a_header_chain(self, size_is_sent):
        self.ids.append(uuid())
        nested = self.app.GroupResult(uuid(), [self.app.AsyncResult(task_id) for task_id in self.ids[:2]])
        self.tb.apply_chord((self.gid, [nested, self.app.AsyncResult(self.ids[2])]), self.body)
        if not size_is_sent:
            del self.body["chord_size"]

        with patch.object(GroupResult, "restore", wraps=GroupResult.restore) as restore:
            for index in range(3):
                self.body.delay.assert_not_called()
                self.header_returns(index, index)

        self.body.delay.assert_called_once_with([[0, 1], 2])
        assert restore.call_count == (1 if size_is_sent else 3)

    def test_a_header_task_run_again_after_the_chord_completed_is_ignored(self):
        with patch.object(self.tb, "chord_error_from_stack") as fail:
            self.header_returns(0, 1)
            self.header_returns(1, 2)
            self.header_returns(1, 2)
        fail.assert_not_called()
        self.body.delay.assert_called_once_with([1, 2])

    def test_a_chord_applied_again_completes_again(self):
        self.header_returns(0, 1)
        self.header_returns(1, 2)
        self.tb.apply_chord((self.gid, [self.app.AsyncResult(task_id) for task_id in self.ids]), self.body)
        self.header_returns(0, 3)
        self.header_returns(1, 4)
        assert [c.args for c in self.body.delay.call_args_list] == [([1, 2],), ([3, 4],)]

    def test_a_chord_sent_again_while_its_last_run_ends_completes_again(self):
        header = [self.app.AsyncResult(task_id) for task_id in self.ids]
        resend = threading.Thread(target=self.tb.apply_chord, args=((self.gid, header), self.body))

        def send_again(results):
            resend.start()
            resend.join(0.05)

        self.body.delay.side_effect = send_again
        self.header_returns(0, 1)
        self.header_returns(1, 2)
        resend.join()
        self.body.delay.side_effect = None
        self.header_returns(0, 1)
        self.header_returns(1, 2)

        assert self.body.delay.call_args_list == [call([1, 2]), call([1, 2])]

    def test_the_outcome_of_a_header_task_with_ignore_result_goes_with_the_chord(self):
        ignored = Context(id=self.ids[0], group=self.gid, group_index=0, chord=self.body, ignore_result=True)
        self.tb.mark_as_done(self.ids[0], 1, request=ignored, store_result=False)
        assert self.tb.get_state(self.ids[0]) == states.SUCCESS

        self.header_returns(1, 2)

        self.body.delay.assert_called_once_with([1, 2])
        assert [self.tb.get_state(task_id) for task_id in self.ids] == [states.PENDING, states.SUCCESS]
        assert not [key for key in self.tb.client.cache if b"chord" in key and self.ids[0].encode() in key]

    def test_an_expired_group_fails_the_chord_once(self):
        self.tb.delete_group(self.gid)
        with patch.object(self.tb, "chord_error_from_stack") as fail:
            self.header_returns(0, 1)
            self.header_returns(1, 2)
        fail.assert_called_once()
        self.body.delay.assert_not_called()

    def test_a_lost_header_result_fails_the_chord_once(self):
        self.header_returns(0, 1)
        self.tb.delete(self.tb.get_key_for_task(self.ids[0]))
        with patch.object(self.tb, "chord_error_from_stack") as fail:
            self.header_returns(1, 2)
            self.header_returns(1, 2)
        fail.assert_called_once()
        assert self.ids[0] in str(fail.call_args.args[1])
        self.body.delay.assert_not_called()
