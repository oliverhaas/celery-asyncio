import asyncio
import logging
import socket
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from queue import Queue as FastQueue
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from kombu import pidbox
from kombu.utils.uuid import uuid

from celery import states
from celery.backends.base import DisabledBackend
from celery.exceptions import WorkerShutdown, WorkerTerminate
from celery.platforms import EX_OK
from celery.utils.collections import AttributeDict, LimitedSet
from celery.utils.functional import maybe_list
from celery.utils.scheduling import Timer
from celery.worker import WorkController as _WC
from celery.worker import background, consumer, control
from celery.worker import state as worker_state
from celery.worker.pidbox import Pidbox
from celery.worker.request import Request
from celery.worker.state import REVOKE_EXPIRES, revoked, revoked_stamps

hostname = socket.gethostname()


class WorkController:
    def stats(self):
        return {"total": worker_state.total_count}


class Consumer(consumer.Consumer):
    def __init__(self, app):
        self.app = app
        self.buffer = FastQueue()
        self.timer = Timer()
        self.event_dispatcher = Mock()
        self.controller = WorkController()
        self.task_consumer = Mock()
        self.prefetch_multiplier = 1
        self.initial_prefetch_count = 1

        from celery.concurrency.base import BasePool

        self.pool = BasePool(10)
        self.task_buckets = defaultdict(lambda: None)
        self.hub = None

    def call_soon(self, p, *args, **kwargs):
        return p(*args, **kwargs)


class test_Pidbox:
    async def test_shutdown(self):
        parent = Mock()
        pbox = Pidbox(parent)
        assert pbox.c is parent
        pconsumer = pbox.consumer = AsyncMock()
        await pbox.shutdown(parent)
        pconsumer.cancel.assert_called()

    async def test_stop_drops_the_cancelled_consumer(self):
        # A reset that cancels and then fails to start a replacement must not
        # leave the dead consumer behind for the next cycle to cancel again.
        parent = Mock()
        pbox = Pidbox(parent)
        pconsumer = pbox.consumer = AsyncMock()

        await pbox.stop(parent)
        assert pbox.consumer is None

        await pbox.stop(parent)
        pconsumer.cancel.assert_awaited_once()

    async def test_stop_lets_go_of_a_consumer_on_a_dead_channel(self):
        parent = Mock()
        parent.connection_errors = (OSError,)
        parent.channel_errors = (ValueError,)
        pbox = Pidbox(parent)
        pbox.consumer = AsyncMock()
        pbox.consumer.cancel.side_effect = ConnectionResetError("broker went away")

        await pbox.stop(parent)

        assert pbox.consumer is None

    async def test_stop_does_not_hide_an_unexpected_error(self):
        parent = Mock()
        parent.connection_errors = (OSError,)
        parent.channel_errors = ()
        pbox = Pidbox(parent)
        pbox.consumer = AsyncMock()
        pbox.consumer.cancel.side_effect = TypeError("bug")

        with pytest.raises(TypeError):
            await pbox.stop(parent)

    async def test_on_message_runs_the_command_and_forwards_the_clock(self):
        parent = Mock()
        pbox = Pidbox(parent)
        pbox.node = AsyncMock()

        await pbox.on_message({"method": "ping"}, None)

        pbox.node.handle_message.assert_awaited_once_with({"method": "ping"}, None)
        parent.app.clock.forward.assert_called_once_with()

    @pytest.mark.parametrize(
        ("exc", "should_stop", "should_terminate"),
        [(WorkerShutdown(3), 3, None), (WorkerTerminate(4), None, 4), (SystemExit(5), 5, None)],
    )
    async def test_a_command_that_exits_stops_the_worker_through_its_flags(
        self, exc, should_stop, should_terminate, monkeypatch
    ):
        monkeypatch.setattr(worker_state, "should_stop", None)
        monkeypatch.setattr(worker_state, "should_terminate", None)
        pbox = Pidbox(Mock())
        pbox.node = AsyncMock()
        pbox.node.handle_message.side_effect = exc

        await pbox.on_message({"method": "leave"}, None)

        assert (worker_state.should_stop, worker_state.should_terminate) == (should_stop, should_terminate)

    async def test_on_message_reopens_the_mailbox_after_a_command_error(self):
        parent = Mock()
        parent.connection_errors = (OSError,)
        parent.channel_errors = ()
        pbox = Pidbox(parent)
        pbox.node = AsyncMock()
        pbox.node.handle_message.side_effect = RuntimeError("boom")
        pbox.consumer = AsyncMock()
        pbox.start = AsyncMock()

        await pbox.on_message({"method": "ping"}, None)

        assert pbox.consumer is None
        pbox.start.assert_awaited_once_with(parent)

    async def test_on_message_keeps_the_mailbox_for_an_unknown_command(self):
        parent = Mock()
        pbox = Pidbox(parent)
        pbox.node = AsyncMock()
        pbox.node.handle_message.side_effect = KeyError("nosuchcommand")
        consumer = pbox.consumer = AsyncMock()
        pbox.start = AsyncMock()

        await pbox.on_message({"method": "nosuchcommand"}, None)

        assert pbox.consumer is consumer
        pbox.start.assert_not_awaited()

    async def test_a_control_message_that_cannot_be_decoded_is_not_handled_as_a_task(self, caplog):
        parent = Mock()
        parent.connection.default_channel = AsyncMock()
        parent.connection.resource_locked_errors = ()
        pbox = Pidbox(parent)
        pbox.node = pidbox.Mailbox("test").Node("worker")

        await pbox.start(parent)
        pbox.consumer.on_decode_error(Mock(), ValueError("not json"))

        parent.on_decode_error.assert_not_called()
        assert "Cannot decode message: ValueError('not json')" in caplog.text

    @pytest.fixture
    def locked(self, monkeypatch):
        """A mailbox whose queue another connection holds, and the channel that says so."""
        monkeypatch.setattr("celery.worker.pidbox._LOCKED_RETRY_INTERVAL_START", 0)
        monkeypatch.setattr("celery.worker.pidbox._LOCKED_RETRY_INTERVAL_MAX", 0)
        monkeypatch.setattr("celery.worker.pidbox._LOCKED_RETRY_LIMIT", 0)
        parent = Mock(connection_errors=(OSError,), channel_errors=(BlockingIOError,))
        parent.connection.resource_locked_errors = (BlockingIOError,)
        parent.connection.default_channel = AsyncMock()
        parent.connection.channel = AsyncMock()
        probe = parent.connection.channel.return_value.__aenter__.return_value
        pbox = Pidbox(parent)
        pbox.node = pidbox.Mailbox("test").Node("worker")
        return parent, pbox, probe

    async def test_a_control_queue_locked_for_too_long_is_logged_once(self, locked, caplog):
        parent, pbox, probe = locked
        probe.declare_queue.side_effect = [BlockingIOError, BlockingIOError, BlockingIOError, "worker.test.pidbox"]

        await pbox.start(parent)
        async with asyncio.timeout(5):
            await pbox._waiter

        assert caplog.text.count("another worker with the same node name") == 1

    async def test_stop_ends_the_wait_for_a_locked_control_queue(self, locked):
        parent, pbox, probe = locked
        probe.declare_queue.side_effect = BlockingIOError

        await pbox.start(parent)
        waiter = pbox._waiter
        await pbox.stop(parent)

        await asyncio.wait([waiter], timeout=5)
        assert waiter.cancelled()


class test_ControlPanel:
    def setup_method(self):
        self.panel = self.create_panel(consumer=Consumer(self.app))

        @self.app.task(name="c.unittest.mytask", rate_limit=200, shared=False)
        def mytask():
            pass

        self.mytask = mytask

    def create_state(self, **kwargs):
        kwargs.setdefault("app", self.app)
        kwargs.setdefault("hostname", hostname)
        kwargs.setdefault("tset", set)
        return AttributeDict(kwargs)

    def create_panel(self, **kwargs):
        return self.app.control.mailbox.Node(
            hostname=hostname,
            state=self.create_state(**kwargs),
            handlers=control.Panel.data,
        )

    def test_enable_events(self):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        evd = consumer.event_dispatcher
        evd.groups = set()
        panel.handle("enable_events")
        assert not evd.groups
        evd.groups = {"worker"}
        panel.handle("enable_events")
        assert "task" in evd.groups
        evd.groups = {"task"}
        assert "already enabled" in panel.handle("enable_events")["ok"]

    @pytest.mark.parametrize("groups", [{"task"}, set()], ids=["enabled by a command", "enabled by -E"])
    def test_disable_events(self, groups):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        evd = consumer.event_dispatcher
        evd.enabled = True
        evd.groups = groups
        panel.handle("disable_events")
        assert evd.groups
        assert "task" not in evd.groups
        assert "already disabled" in panel.handle("disable_events")["ok"]

    def test_event_commands_without_a_dispatcher(self):
        # event_dispatcher is None between a connection loss and the next
        # Events bootstep start, and for the whole run under
        # --without-heartbeat. These used to raise AttributeError.
        consumer = Consumer(self.app)
        consumer.event_dispatcher = None
        panel = self.create_panel(consumer=consumer)

        assert "unavailable" in panel.handle("enable_events")["error"]
        assert "unavailable" in panel.handle("disable_events")["error"]
        assert panel.handle("heartbeat") is None

    def test_clock(self):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        panel.state.app.clock.value = 313
        x = panel.handle("clock")
        assert x["clock"] == 313

    def test_hello(self):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        panel.state.app.clock.value = 313
        panel.state.hostname = "elaine@vandelay.com"
        worker_state.revoked.add("revoked1")
        try:
            assert (
                panel.handle(
                    "hello",
                    {
                        "from_node": "elaine@vandelay.com",
                    },
                )
                is None
            )
            x = panel.handle(
                "hello",
                {
                    "from_node": "george@vandelay.com",
                },
            )
            assert x["clock"] == 314  # incremented
            x = panel.handle("hello", {"from_node": "george@vandelay.com", "revoked": {"1234", "4567", "891"}})
            assert "revoked1" in x["revoked"]
            assert "1234" in x["revoked"]
            assert "4567" in x["revoked"]
            assert "891" in x["revoked"]
            assert x["clock"] == 315  # incremented
        finally:
            worker_state.revoked.discard("revoked1")

    def test_hello_does_not_send_expired_revoked_items(self):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        panel.state.app.clock.value = 313
        panel.state.hostname = "elaine@vandelay.com"
        # Add an expired revoked item to the revoked set.
        worker_state.revoked.add("expired_in_past", now=time.monotonic() - REVOKE_EXPIRES - 1)
        x = panel.handle("hello", {"from_node": "george@vandelay.com", "revoked": {"1234", "4567", "891"}})
        assert "expired_in_past" not in x["revoked"]

    def test_hello_trades_revoked_ids_but_not_their_stamps(self):
        panel = self.create_panel(consumer=Consumer(self.app))
        ahead = time.monotonic() + 10**6
        theirs = {"theirs-1": [ahead, "theirs-1"], "theirs-2": [ahead + 1, "theirs-2"]}
        with patch.object(worker_state, "revoked", LimitedSet(maxlen=2, expires=REVOKE_EXPIRES)) as ours:
            reply = panel.handle("hello", {"from_node": "george@vandelay.com", "revoked": theirs})
            panel.handle("revoke", {"task_id": "ours"})
            assert reply["revoked"] == ["theirs-1", "theirs-2"]
            assert "ours" in ours
            ours.purge(now=time.monotonic() + REVOKE_EXPIRES + 1)
            assert not ours

    def test_conf(self):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        panel.app = self.app
        panel.app.finalize()
        self.app.conf.some_key6 = "hello world"
        x = panel.handle("dump_conf")
        assert "some_key6" in x

    def test_election(self):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        consumer.gossip = Mock()
        panel.handle(
            "election",
            {"id": "id", "topic": "topic", "action": "action"},
        )
        consumer.gossip.election.assert_called_with("id", "topic", "action")

    def test_election__no_gossip(self):
        consumer = Mock(name="consumer")
        consumer.gossip = None
        panel = self.create_panel(consumer=consumer)
        panel.handle(
            "election",
            {"id": "id", "topic": "topic", "action": "action"},
        )

    def test_heartbeat(self):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        event_dispatcher = consumer.event_dispatcher
        event_dispatcher.enabled = True
        panel.handle("heartbeat")
        assert ("worker-heartbeat",) in event_dispatcher.send.call_args

    def test_time_limit(self):
        panel = self.create_panel(consumer=Mock())
        r = panel.handle("time_limit", arguments={"task_name": self.mytask.name, "hard": 30, "soft": 10})
        assert self.mytask.time_limit == 30
        assert self.mytask.soft_time_limit == 10
        assert "ok" in r
        r = panel.handle("time_limit", arguments={"task_name": self.mytask.name, "hard": None, "soft": None})
        assert self.mytask.time_limit is None
        assert self.mytask.soft_time_limit is None
        assert "ok" in r

        r = panel.handle("time_limit", arguments={"task_name": "248e8afya9s8dh921eh928", "hard": 30})
        assert "error" in r

    def test_active_queues(self):
        import kombu

        x = kombu.Consumer(
            self.app.connection_for_read(),
            [kombu.Queue("foo", kombu.Exchange("foo"), "foo"), kombu.Queue("bar", kombu.Exchange("bar"), "bar")],
        )
        consumer = Mock()
        consumer.task_consumer = x
        panel = self.create_panel(consumer=consumer)
        r = panel.handle("active_queues")
        assert sorted(q["name"] for q in r) == ["bar", "foo"]

    def test_active_queues__empty(self):
        consumer = Mock(name="consumer")
        panel = self.create_panel(consumer=consumer)
        consumer.task_consumer = None
        assert not panel.handle("active_queues")

    def test_dump_tasks(self):
        info = "\n".join(self.panel.handle("dump_tasks"))
        assert "mytask" in info
        assert "rate_limit=200" in info

    def test_dump_tasks2(self):
        prev, control.DEFAULT_TASK_INFO_ITEMS = (control.DEFAULT_TASK_INFO_ITEMS, [])
        try:
            info = "\n".join(self.panel.handle("dump_tasks"))
            assert "mytask" in info
            assert "rate_limit=200" not in info
        finally:
            control.DEFAULT_TASK_INFO_ITEMS = prev

    def test_dump_tasks_reads_no_private_or_dunder_attribute(self):
        read = []

        class LeakyTask(self.app.Task):
            @property
            def _secret(self):
                read.append(True)
                return "s3cret"

        @self.app.task(base=LeakyTask, name="c.unittest.leaky", rate_limit=10, shared=False)
        def leaky():
            pass

        info = self.panel.handle("dump_tasks", arguments={"taskinfoitems": ["__dict__", "_secret", "rate_limit"]})

        assert "c.unittest.leaky [rate_limit=10]" in info
        assert not read

    def test_stats(self):
        prev_count, worker_state.total_count = worker_state.total_count, 100
        try:
            assert self.panel.handle("stats")["total"] == 100
        finally:
            worker_state.total_count = prev_count

    def test_report(self):
        self.panel.handle("report")

    def test_active(self):
        r = Request(
            self.TaskMessage(self.mytask.name, "do re mi"),
            app=self.app,
        )
        worker_state.active_requests.add(r)
        try:
            assert self.panel.handle("dump_active")
        finally:
            worker_state.active_requests.discard(r)

    def test_active_safe(self):
        kwargsrepr = "<anything>"
        r = Request(
            self.TaskMessage(self.mytask.name, id="do re mi", kwargsrepr=kwargsrepr),
            app=self.app,
        )
        worker_state.active_requests.add(r)
        try:
            active_resp = self.panel.handle("dump_active", {"safe": True})
            assert active_resp[0]["kwargs"] == kwargsrepr
        finally:
            worker_state.active_requests.discard(r)

    def test_reserved_safe(self):
        kwargsrepr = "<anything>"
        r = Request(
            self.TaskMessage(self.mytask.name, id="do re mi", kwargsrepr=kwargsrepr),
            app=self.app,
        )
        worker_state.reserved_requests.add(r)
        try:
            reserved_resp = self.panel.handle("dump_reserved", {"safe": True})
            assert reserved_resp[0]["kwargs"] == kwargsrepr
        finally:
            worker_state.reserved_requests.discard(r)

    async def test_add__cancel_consumer(self):
        class MockConsumer:
            queues = []
            canceled = []

            def add_queue(self, queue):
                self.queues.append(queue.name)

            async def consume(self):
                pass

            async def cancel_by_queue(self, queue):
                self.canceled.append(queue)

            def consuming_from(self, queue):
                return queue in self.queues

        consumer = Consumer(self.app)
        consumer.connection = Mock()
        consumer.task_consumer = MockConsumer()
        panel = self.create_panel(consumer=consumer)

        for _ in range(2):
            assert await panel.dispatch("add_consumer", {"queue": "MyQueue"}) == {"ok": "add consumer MyQueue"}
        assert consumer.task_consumer.queues == ["MyQueue"]
        await panel.dispatch("cancel_consumer", {"queue": "MyQueue"})
        assert consumer.task_consumer.canceled == ["MyQueue"]

    def test_revoked(self):
        worker_state.revoked.clear()
        worker_state.revoked.add("a1")
        worker_state.revoked.add("a2")

        try:
            assert sorted(self.panel.handle("dump_revoked")) == ["a1", "a2"]
        finally:
            worker_state.revoked.clear()

    def test_dump_schedule(self):
        consumer = Consumer(self.app)
        panel = self.create_panel(consumer=consumer)
        assert not panel.handle("dump_schedule")
        r = Request(
            self.TaskMessage(self.mytask.name, "CAFEBABE"),
            app=self.app,
        )
        eta = (datetime.now() + timedelta(seconds=10)).timestamp()
        consumer.timer.enter_at(consumer.timer.Entry(eta=0, fun=lambda x: x, args=(r,)), eta)
        consumer.timer.enter_at(consumer.timer.Entry(eta=0, fun=lambda x: x, args=(object(),)), eta)
        assert panel.handle("dump_schedule")

    def test_dump_reserved(self):
        consumer = Consumer(self.app)
        req = Request(
            self.TaskMessage(self.mytask.name, args=(2, 2)),
            app=self.app,
        )  # ^ need to keep reference for reserved_tasks WeakSet.
        worker_state.task_reserved(req)
        try:
            panel = self.create_panel(consumer=consumer)
            response = panel.handle("dump_reserved", {"safe": True})
            assert response[0]["name"] == self.mytask.name
            assert response[0]["hostname"] == socket.gethostname()
            worker_state.reserved_requests.clear()
            assert not panel.handle("dump_reserved")
        finally:
            worker_state.reserved_requests.clear()

    def test_a_task_that_waits_for_its_rate_limit_is_reserved(self):
        request = Request(self.TaskMessage(self.mytask.name, id="waits", args=(2, 2)), app=self.app)
        worker_state.task_limited(request)
        try:
            assert [task["id"] for task in self.panel.handle("dump_reserved")] == ["waits"]
            assert self.panel.handle("query_task", {"ids": ["waits"]})["waits"][0] == "reserved"
        finally:
            worker_state.task_reserved(request)
            worker_state.task_ready(request)

        assert not self.panel.handle("dump_reserved")

    def test_rate_limit_invalid_rate_limit_string(self):
        e = self.panel.handle("rate_limit", arguments={"task_name": "tasks.add", "rate_limit": "x1240301#%!"})
        assert "Invalid rate limit string" in e.get("error")

    def test_rate_limit(self):

        class xConsumer:
            reset = False

            def reset_rate_limits(self):
                self.reset = True

        consumer = xConsumer()
        panel = self.create_panel(app=self.app, consumer=consumer)

        task = self.app.tasks[self.mytask.name]
        panel.handle("rate_limit", arguments={"task_name": task.name, "rate_limit": "100/m"})
        assert task.rate_limit == "100/m"
        assert consumer.reset
        consumer.reset = False
        panel.handle(
            "rate_limit",
            arguments={
                "task_name": task.name,
                "rate_limit": 0,
            },
        )
        assert task.rate_limit == 0
        assert consumer.reset

    def test_rate_limit_nonexistant_task(self):
        self.panel.handle("rate_limit", arguments={"task_name": "xxxx.does.not.exist", "rate_limit": "1000/s"})

    def test_unexposed_command(self):
        with pytest.raises(KeyError):
            self.panel.handle("foo", arguments={})

    async def test_revoke_with_name(self):
        tid = uuid()
        m = {
            "method": "revoke",
            "destination": hostname,
            "arguments": {
                "task_id": tid,
                "task_name": self.mytask.name,
            },
        }
        await self.panel.handle_message(m, None)
        assert tid in revoked

    async def test_revoke_with_name_not_in_registry(self):
        tid = uuid()
        m = {
            "method": "revoke",
            "destination": hostname,
            "arguments": {
                "task_id": tid,
                "task_name": "xxxxxxxxx33333333388888",
            },
        }
        await self.panel.handle_message(m, None)
        assert tid in revoked

    async def test_revoke(self):
        tid = uuid()
        m = {
            "method": "revoke",
            "destination": hostname,
            "arguments": {
                "task_id": tid,
            },
        }
        await self.panel.handle_message(m, None)
        assert tid in revoked

        m = {
            "method": "revoke",
            "destination": "does.not.exist",
            "arguments": {
                "task_id": tid + "xxx",
            },
        }
        await self.panel.handle_message(m, None)
        assert tid + "xxx" not in revoked

    async def test_revoke_marks_the_task_revoked_in_the_backend(self):
        # A task revoked before it was ever delivered has no worker to fail
        # it, so its result would otherwise sit at PENDING forever and anyone
        # waiting on it would wait forever.
        tid = uuid()
        self.app.backend.amark_as_revoked = AsyncMock()

        m = {"method": "revoke", "destination": hostname, "arguments": {"task_id": tid}}
        await self.panel.handle_message(m, None)
        await asyncio.gather(*tuple(background._running))

        self.app.backend.amark_as_revoked.assert_awaited_once_with(
            tid, reason="revoked", store_result=True, overwrite_only=control.UNSTARTED_STATES
        )

    async def test_revoke_leaves_the_state_of_a_task_another_worker_runs(self):
        started, progress, unstarted = uuid(), uuid(), uuid()
        self.app.backend.store_result(started, None, states.STARTED)
        self.app.backend.store_result(progress, {"done": 1}, "PROGRESS")

        m = {"method": "revoke", "destination": hostname, "arguments": {"task_id": [started, progress, unstarted]}}
        await self.panel.handle_message(m, None)
        await asyncio.gather(*tuple(background._running))

        assert self.app.backend.get_state(started) == states.STARTED
        assert self.app.backend.get_state(progress) == "PROGRESS"
        assert self.app.backend.get_state(unstarted) == states.REVOKED

    def test_revoke_without_a_result_backend_logs_no_warning(self, caplog):
        tid = uuid()
        state = self.create_state()
        state.app = Mock()
        state.app.backend = DisabledBackend(app=self.app)

        with caplog.at_level(logging.WARNING, logger="celery.worker.control"):
            control.revoke(state, tid)
        revoked.discard(tid)

        assert not caplog.records

    async def test_revoke_still_revokes_when_the_backend_is_unreachable(self):
        tid = uuid()
        self.app.backend.amark_as_revoked = AsyncMock(side_effect=OSError("redis down"))

        m = {"method": "revoke", "destination": hostname, "arguments": {"task_id": tid}}
        await self.panel.handle_message(m, None)
        await asyncio.gather(*tuple(background._running))

        # The local flag is what stops the worker running it, and that must
        # not depend on the backend being up.
        assert tid in revoked

    def test_revoke_marks_the_backend_without_a_running_loop(self):
        # Called directly rather than through the pidbox: there is no loop to
        # schedule on, so the coroutine has to be run to completion instead.
        tid = uuid()
        state = self.create_state()
        state.app = Mock()
        state.app.backend.get_state.return_value = states.PENDING
        state.app.backend.amark_as_revoked = AsyncMock()

        control.revoke(state, tid)

        state.app.backend.amark_as_revoked.assert_awaited_once_with(tid, reason="revoked", store_result=True)

    def test_revoke_stores_the_result_on_the_task_backend(self):
        request = Mock()
        request.id = tid = uuid()
        request.task.backend.get_state.return_value = states.PENDING
        request.task.backend.amark_as_revoked = AsyncMock()
        state = self.create_state()
        state.app = Mock()
        state.app.backend.amark_as_revoked = AsyncMock()
        worker_state.task_reserved(request)
        try:
            control.revoke(state, tid)
        finally:
            worker_state.task_ready(request)
            revoked.discard(tid)

        request.task.backend.amark_as_revoked.assert_awaited_once_with(tid, reason="revoked", store_result=True)
        state.app.backend.amark_as_revoked.assert_not_awaited()

    def test_revoke_leaves_a_running_task_to_report_its_own_result(self):
        request = Mock()
        request.id = tid = uuid()
        request.task.backend.amark_as_revoked = AsyncMock()
        state = self.create_state()
        state.app = Mock()
        state.app.backend.amark_as_revoked = AsyncMock()
        worker_state.task_reserved(request)
        worker_state.task_accepted(request)
        try:
            control.revoke(state, tid)
        finally:
            worker_state.task_ready(request)
            revoked.discard(tid)

        request.task.backend.amark_as_revoked.assert_not_awaited()
        state.app.backend.amark_as_revoked.assert_not_awaited()

    def test_revoke_terminate(self):
        request = Mock()
        request.id = tid = uuid()
        state = self.create_state()
        state.consumer = Mock()
        worker_state.task_reserved(request)
        try:
            r = control.revoke(state, tid, terminate=True)
            assert tid in revoked
            assert request.terminate.call_count
            assert "terminate:" in r["ok"]
            # unknown task id only revokes
            r = control.revoke(state, uuid(), terminate=True)
            assert "tasks unknown" in r["ok"]
        finally:
            worker_state.task_ready(request)

    @pytest.mark.parametrize(
        "terminate",
        [True, False],
    )
    def test_revoke_by_stamped_headers_terminate(self, terminate):
        request = Mock()
        request.id = uuid()
        request.options = stamped_header = {"stamp": "foo"}
        request.options["stamped_headers"] = ["stamp"]
        state = self.create_state()
        state.consumer = Mock()
        worker_state.task_reserved(request)
        try:
            worker_state.revoked_stamps.clear()
            assert stamped_header.keys() != revoked_stamps.keys()
            control.revoke_by_stamped_headers(state, stamped_header, terminate=terminate)
            assert stamped_header.keys() == revoked_stamps.keys()
            for key in stamped_header.keys():
                assert maybe_list(stamped_header[key]) == revoked_stamps[key]
        finally:
            worker_state.task_ready(request)

    @pytest.mark.parametrize(
        "header_to_revoke",
        [
            {"header_A": "value_1"},
            {"header_B": ["value_2", "value_3"]},
            {"header_C": ("value_2", "value_3")},
            {"header_D": {"value_2", "value_3"}},
            {"header_E": [1, "2", 3.0]},
        ],
    )
    def test_revoke_by_stamped_headers(self, header_to_revoke):
        ids = []

        # Create at least more than one request with the same stamped header
        for _ in range(2):
            headers = {
                "id": uuid(),
                "task": self.mytask.name,
                "stamped_headers": header_to_revoke.keys(),
                "stamps": header_to_revoke,
            }
            ids.append(headers["id"])
            message = self.TaskMessage(
                self.mytask.name,
                "do re mi",
            )
            message.headers.update(headers)
            request = Request(
                message,
                app=self.app,
            )

            # Add the request to the active_requests so the request is found
            # when the revoke_by_stamped_headers is called
            worker_state.active_requests.add(request)
            worker_state.task_reserved(request)

        state = self.create_state()
        state.consumer = Mock()
        # Revoke by header
        revoked_stamps.clear()
        r = control.revoke_by_stamped_headers(state, header_to_revoke, terminate=True)
        # Check all of the requests were revoked by a single header
        for header, stamp in header_to_revoke.items():
            assert header in r["ok"]
            for s in maybe_list(stamp):
                assert str(s) in r["ok"]
        assert header_to_revoke.keys() == revoked_stamps.keys()
        for key in header_to_revoke.keys():
            assert list(maybe_list(header_to_revoke[key])) == revoked_stamps[key]
        revoked_stamps.clear()

    def test_revoke_by_stamped_headers_given_as_pairs_keeps_every_value(self):
        revoked_stamps.clear()
        try:
            control.revoke_by_stamped_headers(self.create_state(), ["team=a", "team=b", "url=/x?y=z"])
            assert revoked_stamps == {"team": ["a", "b"], "url": ["/x?y=z"]}
        finally:
            revoked_stamps.clear()

    def test_revoke_by_stamped_headers_skips_a_stamped_header_without_a_value(self):
        message = self.TaskMessage(self.mytask.name, "do re mi")
        message.headers.update({"stamped_headers": ["empty", "foo"], "stamps": {"foo": "bar"}})
        request = Request(message, app=self.app)
        worker_state.active_requests.add(request)
        worker_state.task_reserved(request)
        state = self.create_state()
        state.consumer = Mock()
        try:
            r = control.revoke_by_stamped_headers(state, {"empty": "x", "foo": "bar"}, terminate=True)
        finally:
            worker_state.active_requests.discard(request)
            worker_state.task_ready(request)
            revoked_stamps.clear()

        assert "{'foo': {'bar'}}" in r["ok"]

    def test_revoke_return_value_terminate_true(self):
        header_to_revoke = {"foo": "bar"}
        headers = {
            "id": uuid(),
            "task": self.mytask.name,
            "stamped_headers": header_to_revoke.keys(),
            "stamps": header_to_revoke,
        }
        message = self.TaskMessage(
            self.mytask.name,
            "do re mi",
        )
        message.headers.update(headers)
        request = Request(
            message,
            app=self.app,
        )
        worker_state.active_requests.add(request)
        worker_state.task_reserved(request)
        state = self.create_state()
        state.consumer = Mock()
        r_headers = control.revoke_by_stamped_headers(state, header_to_revoke, terminate=True)
        # revoke & revoke_by_stamped_headers are not aligned anymore in their return values
        assert "{'foo': {'bar'}}" in r_headers["ok"]

    async def test_ping(self):
        m = {"method": "ping", "destination": hostname}
        r = await self.panel.handle_message(m, None)
        assert r == {"ok": "pong"}

    async def test_shutdown(self):
        m = {"method": "shutdown", "destination": hostname}
        try:
            r = await self.panel.handle_message(m, None)
            assert worker_state.should_stop == EX_OK
        finally:
            worker_state.should_stop = None
        assert r == {"ok": "shutdown started"}

    async def test_panel_reply(self):

        replies = []

        class _Node(pidbox.Node):
            async def reply(self, data, exchange, routing_key, **kwargs):
                replies.append(data)

        panel = _Node(
            hostname=hostname,
            state=self.create_state(consumer=Consumer(self.app)),
            handlers=control.Panel.data,
            mailbox=self.app.control.mailbox,
        )
        r = await panel.dispatch(
            "ping",
            reply_to={
                "exchange": "x",
                "routing_key": "x",
            },
        )
        assert r == {"ok": "pong"}
        assert replies[0] == {panel.hostname: {"ok": "pong"}}

    def test_pool_restart(self):
        consumer = Consumer(self.app)
        consumer.controller = _WC(app=self.app)
        consumer.controller.consumer = consumer
        consumer.controller.pool.restart = Mock()
        consumer.reset_rate_limits = Mock(name="reset_rate_limits()")
        consumer.update_strategies = Mock(name="update_strategies()")
        consumer.event_dispatcher = Mock(name="evd")
        panel = self.create_panel(consumer=consumer)
        assert panel.state.consumer.controller.consumer is consumer
        panel.app = self.app
        _import = panel.app.loader.import_from_cwd = Mock()
        _reload = Mock()

        with pytest.raises(ValueError):
            panel.handle("pool_restart", {"reloader": _reload})

        self.app.conf.worker_pool_restarts = True
        panel.handle("pool_restart", {"reloader": _reload})
        consumer.controller.pool.restart.assert_called()
        consumer.reset_rate_limits.assert_called_with()
        consumer.update_strategies.assert_called_with()
        _reload.assert_not_called()
        _import.assert_not_called()
        consumer.controller.pool.restart.side_effect = NotImplementedError()
        panel.handle("pool_restart", {"reloader": _reload})
        consumer.controller.consumer = None
        panel.handle("pool_restart", {"reloader": _reload})

    @patch("celery.worker.worker.logger.debug")
    def test_pool_restart_import_modules(self, _debug):
        consumer = Consumer(self.app)
        consumer.controller = _WC(app=self.app)
        consumer.controller.consumer = consumer
        consumer.controller.pool.restart = Mock()
        consumer.reset_rate_limits = Mock(name="reset_rate_limits()")
        consumer.update_strategies = Mock(name="update_strategies()")
        panel = self.create_panel(consumer=consumer)
        panel.app = self.app
        assert panel.state.consumer.controller.consumer is consumer
        _import = consumer.controller.app.loader.import_from_cwd = Mock()
        _reload = Mock()

        self.app.conf.worker_pool_restarts = True
        with patch("sys.modules"):
            panel.handle(
                "pool_restart",
                {
                    "modules": ["foo", "bar"],
                    "reloader": _reload,
                },
            )
        consumer.controller.pool.restart.assert_called()
        consumer.reset_rate_limits.assert_called_with()
        consumer.update_strategies.assert_called_with()
        _reload.assert_not_called()
        _import.assert_has_calls([call("bar"), call("foo")], any_order=True)
        assert _import.call_count == 2

    def test_pool_restart_reload_modules(self):
        consumer = Consumer(self.app)
        consumer.controller = _WC(app=self.app)
        consumer.controller.consumer = consumer
        consumer.controller.pool.restart = Mock()
        consumer.reset_rate_limits = Mock(name="reset_rate_limits()")
        consumer.update_strategies = Mock(name="update_strategies()")
        panel = self.create_panel(consumer=consumer)
        panel.app = self.app
        _import = panel.app.loader.import_from_cwd = Mock()
        _reload = Mock()

        self.app.conf.worker_pool_restarts = True
        with patch.dict(sys.modules, {"foo": None}):
            panel.handle(
                "pool_restart",
                {
                    "modules": ["foo"],
                    "reload": False,
                    "reloader": _reload,
                },
            )

            consumer.controller.pool.restart.assert_called()
            _reload.assert_not_called()
            _import.assert_not_called()

            _import.reset_mock()
            _reload.reset_mock()
            consumer.controller.pool.restart.reset_mock()

            panel.handle(
                "pool_restart",
                {
                    "modules": ["foo"],
                    "reload": True,
                    "reloader": _reload,
                },
            )
            consumer.controller.pool.restart.assert_called()
            _reload.assert_called()
            _import.assert_not_called()

    def test_query_task(self):
        consumer = Consumer(self.app)
        consumer.controller = _WC(app=self.app)
        consumer.controller.consumer = consumer
        panel = self.create_panel(consumer=consumer)
        panel.app = self.app
        req1 = Request(
            self.TaskMessage(self.mytask.name, args=(2, 2)),
            app=self.app,
        )
        worker_state.task_reserved(req1)
        try:
            assert not panel.handle("query_task", {"ids": {"1daa"}})
            ret = panel.handle("query_task", {"ids": {req1.id}})
            assert req1.id in ret
            assert ret[req1.id][0] == "reserved"
            worker_state.active_requests.add(req1)
            try:
                ret = panel.handle("query_task", {"ids": {req1.id}})
                assert ret[req1.id][0] == "active"
            finally:
                worker_state.active_requests.clear()
            ret = panel.handle("query_task", {"ids": {req1.id}})
            assert ret[req1.id][0] == "reserved"
        finally:
            worker_state.reserved_requests.clear()

    @pytest.mark.parametrize(
        ("rate_limited", "starts", "after_connection_loss"),
        [(False, False, []), (True, False, []), (False, True, ["active"])],
        ids=["waiting", "waiting_with_rate_limit", "started"],
    )
    def test_query_task_finds_a_task_with_an_eta(self, rate_limited, starts, after_connection_loss):
        c = consumer.Consumer(
            on_task_request=Mock(),
            app=self.app,
            pool=Mock(),
            timer=Timer(),
            controller=Mock(state=worker_state),
            disable_rate_limits=not rate_limited,
        )
        c.qos = Mock()
        panel = self.create_panel(consumer=c)
        message = self.task_message_from_sig(self.app, self.mytask.s().set(countdown=60))
        task_id = message.headers["id"]
        receive = self.mytask.start_strategy(self.app, c)

        def states():
            return [state for state, _ in panel.handle("query_task", {"ids": [task_id]}).values()]

        try:
            receive(message, None, message.ack, message.reject, [])
            assert states() == ["scheduled"]
            if starts:
                c.timer.apply_entry(c.timer.queue[0])
                worker_state.task_accepted(c.on_task_request.call_args[0][0])
            c.on_close()
            assert states() == after_connection_loss
        finally:
            worker_state.reset_state()
