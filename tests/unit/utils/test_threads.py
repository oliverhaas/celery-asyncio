import asyncio
import contextvars
import threading
import time
import traceback
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async

from celery import _state
from celery.utils.eventloop import current_loop
from celery.utils.threads import Local, LocalManager, LocalStack, bgThread, call_in_thread, run_coroutine
from tests.unit import conftest


class test_bgThread:
    def test_crash(self):

        class T(bgThread):
            def body(self):
                raise KeyError()

        with patch("os._exit") as _exit, conftest.stdouts():
            _exit.side_effect = ValueError()
            t = T()
            with pytest.raises(ValueError):
                t.run()
            _exit.assert_called_with(1)

    def test_interface(self):
        x = bgThread()
        with pytest.raises(NotImplementedError):
            x.body()


class test_call_in_thread:
    async def test_the_call_sees_the_current_app_and_the_handled_exception_of_the_caller(self, monkeypatch):
        monkeypatch.setattr(_state._tls, "current_app", self.app)

        def fail_in_caller():
            raise KeyError("caller")

        def look():
            return threading.current_thread(), _state._tls.current_app, traceback.format_exc()

        try:
            fail_in_caller()
        except KeyError as exc:
            before = exc.__traceback__
            thread, app, report = await call_in_thread(look)
            after = exc.__traceback__

        assert thread is not threading.current_thread()
        assert app is self.app
        assert "fail_in_caller" in report
        assert after is before

    async def test_the_caller_sees_the_context_variables_that_the_call_sets(self):
        var = contextvars.ContextVar("var", default="default")

        token = await call_in_thread(var.set, "set")
        seen = var.get()
        await call_in_thread(var.reset, token)

        assert (seen, var.get()) == ("set", "default")

    @pytest.mark.parametrize("drop_cancel", [False, True])
    async def test_a_cancelled_caller_waits_for_the_call(self, drop_cancel):
        started, ended = threading.Event(), []

        def work():
            started.set()
            time.sleep(0.1)
            ended.append(True)
            return "result"

        caller = asyncio.ensure_future(call_in_thread(work, drop_cancel=drop_cancel))
        while not started.is_set():
            await asyncio.sleep(0.001)
        caller.cancel()
        [outcome] = await asyncio.gather(caller, return_exceptions=True)

        assert ended == [True]
        if drop_cancel:
            assert outcome == "result"
        else:
            assert isinstance(outcome, asyncio.CancelledError)


class test_run_coroutine:
    @pytest.mark.parametrize("in_a_loop", [False, True])
    def test_it_runs_to_its_end_with_or_without_a_running_loop(self, in_a_loop):
        var = contextvars.ContextVar("var")
        var.set("caller")
        loops = []

        async def coroutine():
            await asyncio.sleep(0)
            loops.append(current_loop())
            return var.get()

        async def caller():
            loops.append(current_loop())
            return run_coroutine(coroutine())

        result = asyncio.run(caller()) if in_a_loop else run_coroutine(coroutine())

        assert result == "caller"
        assert len(set(loops)) == 1 + in_a_loop


class test_Local:
    def test_iter(self):
        x = Local()
        x.foo = "bar"
        ident = x.__ident_func__()
        assert (ident, {"foo": "bar"}) in list(iter(x))

        delattr(x, "foo")
        assert (ident, {"foo": "bar"}) not in list(iter(x))
        with pytest.raises(AttributeError):
            delattr(x, "foo")

        assert x(lambda: "foo") is not None


class test_LocalStack:
    def test_stack(self):
        x = LocalStack()
        x.push(["foo"])
        x.push(["bar"])
        assert x.top == ["bar"]
        assert len(x) == 2
        x.pop()
        assert x.top == ["foo"]
        x.pop()
        assert x.top is None

    def test_pop_empty(self):
        assert LocalStack().pop() is None

    def test_isolated_in_a_fresh_context(self):
        # Whether a new thread starts from an empty context or a copy of its
        # parent's is Python's call, not this class's: free-threaded builds
        # default sys.flags.thread_inherit_context to 1 and the rest to 0. What
        # the stack has to guarantee is that an empty context is an empty
        # stack, and that a thread pushing onto its own copy cannot be seen by
        # the thread that spawned it.
        x = LocalStack()
        x.push("main")
        seen = []

        def run():
            seen.append(x.top)
            x.push("thread")

        thread = threading.Thread(target=run, context=contextvars.Context())
        thread.start()
        thread.join()
        assert seen == [None]
        assert x.top == "main"

    async def test_visible_from_sync_to_async(self):
        # The async worker runs sync task bodies in a thread through
        # sync_to_async, which copies the context but not thread locals. The
        # body has to see the request the trace pushed for it.
        x = LocalStack()
        x.push("request")
        assert await sync_to_async(lambda: x.top, thread_sensitive=False)() == "request"


class test_LocalManager:
    def test_init(self):
        x = LocalManager()
        assert x.locals == []
        assert x.ident_func

        def ident():
            return 1

        loc = Local()
        x = LocalManager([loc], ident_func=ident)
        assert x.locals == [loc]
        x = LocalManager(loc, ident_func=ident)
        assert x.locals == [loc]
        assert x.ident_func is ident
        assert x.locals[0].__ident_func__ is ident
        assert x.get_ident() == 1

        with patch("celery.utils.threads.release_local") as release:
            x.cleanup()
            release.assert_called_with(loc)

        assert repr(x)
