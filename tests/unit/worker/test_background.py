import asyncio
import gc
import logging
import threading
import time
from concurrent.futures import Future
from functools import partial
from unittest.mock import AsyncMock, Mock

import pytest

from celery import bootsteps
from celery.worker import background, state
from celery.worker.background import _running, call_blocking, spawn, spawn_threadsafe, wait_for_broker
from celery.worker.consumer.connection import Connection
from celery.worker.consumer.events import Events
from celery.worker.consumer.tasks import Tasks
from celery.worker.loops import _enter_draining
from celery.worker.pidbox import Pidbox


class test_spawn:
    async def test_the_task_survives_a_collection_while_it_waits(self):
        started, finished = asyncio.Event(), []

        async def work():
            started.set()
            await asyncio.sleep(0)
            finished.append(True)

        spawn(work(), name="ack")
        await started.wait()
        gc.collect()
        assert [task.get_name() for task in _running] == ["ack"]

        await asyncio.sleep(0.01)

        assert finished == [True]
        assert not _running

    async def test_reports_a_failure_instead_of_dropping_it(self, caplog):
        async def work():
            raise ValueError("no ack for you")

        with caplog.at_level(logging.ERROR):
            task = spawn(work(), name="ack")
            await asyncio.wait([task])
            await asyncio.sleep(0)

        assert "no ack for you" in caplog.text
        assert not _running

    async def test_a_cancelled_task_is_not_reported_as_a_failure(self, caplog):
        async def work():
            await asyncio.Event().wait()

        with caplog.at_level(logging.ERROR):
            task = spawn(work())
            task.cancel()
            await asyncio.wait([task])
            await asyncio.sleep(0)

        assert caplog.text == ""
        assert not _running


class test_spawn_threadsafe:
    async def test_runs_the_coroutine_on_the_given_loop(self):
        loop = asyncio.get_running_loop()
        ran = []

        async def work():
            ran.append(threading.current_thread())

        thread = threading.Thread(target=spawn_threadsafe, args=(work(), loop))
        thread.start()
        thread.join(5)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if ran:
                break

        assert ran == [threading.current_thread()]


class test_call_blocking:
    def test_a_call_queued_as_the_loop_ends_still_runs_before_it_returns(self):
        loop_thread, written = [], []

        def write():
            time.sleep(0.05)
            written.append(threading.current_thread())

        async def main():
            loop_thread.append(threading.current_thread())
            call_blocking(write)

        asyncio.run(main())

        assert len(written) == 1
        assert written[0] is not loop_thread[0]

    async def test_reports_a_failure_instead_of_dropping_it(self, caplog):
        def write():
            raise ValueError("backend down")

        with caplog.at_level(logging.ERROR):
            call_blocking(write)
            await asyncio.wait(tuple(_running))
            await asyncio.sleep(0)

        assert "backend down" in caplog.text
        assert not _running


def _pidbox(c, silent):
    step = Pidbox(c)
    step.consumer = Mock(cancel=silent)
    return step.stop


def _task_consumer(c, silent):
    step = Tasks(c)
    c.task_consumer = Mock(cancel=silent, close=silent)
    return step.shutdown


def _consumer_step(c, silent):
    step = bootsteps.ConsumerStep(c)
    step.consumers = [Mock(cancel=silent, _channel=Mock(close=silent))]
    return step.stop


def _event_dispatcher(c, silent):
    step = Events(c)
    c.event_dispatcher = Mock(connection=c.connection, pending_publishes=Mock(return_value=()))
    c.connection.close = silent
    return step.shutdown


def _connection(c, silent):
    connection = c.connection
    step = Connection(c)
    c.connection = connection
    connection.close = silent
    return step.shutdown


def _drain(c, silent):
    return partial(_enter_draining, c.connection, Mock(cancel=silent), reason="max tasks per child")


STEPS = [_pidbox, _task_consumer, _consumer_step, _event_dispatcher, _connection]


class test_wait_for_broker:
    @pytest.mark.parametrize("step", [*STEPS, _drain])
    async def test_a_silent_rabbitmq_does_not_hold_up_a_step(self, step, monkeypatch):
        monkeypatch.setattr(state, "is_draining", False)
        monkeypatch.setattr(background, "BROKER_REPLY_TIMEOUT", 0.01, raising=False)
        answer = asyncio.Event()
        outcomes = []

        async def silent():
            try:
                await answer.wait()
            except asyncio.CancelledError:
                outcomes.append("cancelled")
                raise
            outcomes.append("answered")

        c = Mock(connection_errors=(OSError,), channel_errors=())
        c.connection.transport.driver_type = "amqp"

        async with asyncio.timeout(5):
            await step(c, AsyncMock(side_effect=silent))(*([] if step is _drain else [c]))
        answer.set()
        await asyncio.sleep(0.01)

        assert outcomes
        assert set(outcomes) == {"answered"}
        assert not background._unanswered

    async def test_only_the_first_call_on_a_silent_connection_is_waited_for(self, monkeypatch):
        monkeypatch.setattr(background, "BROKER_REPLY_TIMEOUT", 0.01)
        answer = asyncio.Event()
        connection = Mock()
        connection.transport.driver_type = "amqp"

        await wait_for_broker(answer.wait(), connection)
        monkeypatch.setattr(background, "BROKER_REPLY_TIMEOUT", 60)
        async with asyncio.timeout(5):
            await wait_for_broker(answer.wait(), connection)
        answer.set()
        await asyncio.sleep(0.01)

        assert not background._unanswered

    @pytest.mark.parametrize("step", STEPS)
    async def test_a_call_that_the_driver_cancels_is_a_lost_connection(self, step):
        c = Mock(connection_errors=(), channel_errors=())
        c.connection.transport.driver_type = "amqp"

        await step(c, AsyncMock(side_effect=asyncio.CancelledError))(c)

    async def test_no_event_is_waited_for_once_the_consumer_got_no_answer(self, monkeypatch):
        answer = asyncio.Event()
        c = Mock(connection_errors=(), channel_errors=())
        c.connection.transport.driver_type = "amqp"
        step = Events(c)
        events = Mock(close=AsyncMock(side_effect=answer.wait))
        events.transport.driver_type = "amqp"
        publish = Future()
        c.event_dispatcher = Mock(connection=events, pending_publishes=Mock(return_value=[publish]))
        monkeypatch.setattr(background, "BROKER_REPLY_TIMEOUT", 0.01)
        await wait_for_broker(answer.wait(), c.connection)
        monkeypatch.setattr(background, "BROKER_REPLY_TIMEOUT", 60)

        async with asyncio.timeout(step.shutdown_publish_timeout / 2):
            await step.shutdown(c)
        answer.set()
        await asyncio.sleep(0.01)

        events.close.assert_awaited_once_with()
        assert publish.cancelled()
        assert not background._unanswered
