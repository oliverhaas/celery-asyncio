import asyncio
import gc
import inspect
import logging
from copy import copy

import pytest

from kombu import Connection, Producer, Queue
from kombu.common import maybe_declare
from kombu.message import Message, run_callback
from kombu.utils.awaiting import must_await


@must_await
async def answer(value=42):
    await asyncio.sleep(0)
    return value


CALLS = {
    "Producer.publish": lambda conn: Producer(conn).publish("x", routing_key="q"),
    "maybe_declare": lambda conn: maybe_declare(Queue("q"), conn),
    "Message.ack": lambda conn: Message(channel=conn).ack(),
}


@pytest.mark.parametrize("name", CALLS)
@pytest.mark.filterwarnings("ignore:coroutine .* was never awaited")
async def test_a_call_without_await_logs_an_error_with_its_line(name, caplog):
    call = CALLS[name]
    call(Connection("memory://"))
    gc.collect()
    (record,) = caplog.records
    assert record.levelname == "ERROR"
    line = call.__code__.co_firstlineno
    assert record.getMessage() == f"{name}() was called without `await` and did nothing ({__file__}:{line})"


@pytest.mark.filterwarnings("ignore:coroutine .* was never awaited")
def test_the_error_is_shown_without_any_logging_set_up(monkeypatch, capsys):
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    answer()
    gc.collect()
    assert "answer() was called without `await`" in capsys.readouterr().err


@pytest.mark.parametrize(
    "use",
    [
        pytest.param(answer, id="await"),
        pytest.param(lambda: asyncio.create_task(answer()), id="create_task"),
        pytest.param(lambda: asyncio.ensure_future(answer()), id="ensure_future"),
        pytest.param(lambda: asyncio.wait_for(answer(), 5), id="wait_for"),
        pytest.param(lambda: asyncio.shield(answer()), id="shield"),
        pytest.param(lambda: asyncio.to_thread(asyncio.run, answer()), id="run"),
    ],
)
async def test_the_call_is_a_coroutine_like_any_other(use, caplog):
    assert await use() == 42
    assert await asyncio.gather(answer(1), answer(2)) == [1, 2]
    gc.collect()
    assert not caplog.records


async def test_a_task_that_is_cancelled_before_it_starts_logs_nothing(caplog):
    task = asyncio.create_task(answer())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    del task
    gc.collect()
    assert not caplog.records


async def test_the_call_looks_like_a_coroutine():
    coro = answer()
    assert inspect.iscoroutine(coro)
    assert inspect.getcoroutinestate(coro) == inspect.CORO_CREATED
    with pytest.raises(TypeError, match="cannot pickle 'coroutine' object"):
        copy(coro)
    assert await coro == 42
    assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED


def test_the_decorated_function_still_looks_like_one():
    assert inspect.iscoroutinefunction(answer)
    assert inspect.iscoroutinefunction(Producer.publish)
    assert list(inspect.signature(answer).parameters) == ["value"]


@pytest.mark.filterwarnings("ignore:coroutine .* was never awaited")
async def test_a_coroutine_callback_that_forgets_an_await_is_told_so(mock_channel, caplog):
    message = Message(channel=mock_channel, delivery_tag="1")

    async def callback():
        message.ack()

    await run_callback(message, callback)
    gc.collect()
    assert not message.acknowledged
    assert "Message.ack() was called without `await`" in caplog.text


async def test_a_plain_callback_that_raises_after_its_ack_has_acknowledged(mock_channel):
    message = Message(channel=mock_channel, delivery_tag="1")

    def callback():
        message.ack()
        raise ValueError("later")

    with pytest.raises(ValueError, match="later"):
        await run_callback(message, callback)
    assert message.acknowledged
