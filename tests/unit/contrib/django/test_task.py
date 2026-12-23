import subprocess
import sys
import threading

import pytest

from celery.contrib.django.task import DjangoTask


@pytest.mark.patched_module("django", "django.db")
class test_DjangoTask:
    @pytest.fixture
    def on_commit(self, module):
        from django.db import transaction

        return transaction.on_commit

    @pytest.mark.parametrize("method", ["delay", "apply_async"])
    def test_the_transaction_sends_the_task(self, method, on_commit):
        task = DjangoTask()

        assert getattr(task, f"{method}_on_commit")(1, key=2) is None

        [send] = on_commit.call_args.args
        assert (send.func, send.args, send.keywords) == (getattr(task, method), (1,), {"key": 2})

    @pytest.mark.parametrize("method", ["delay", "apply_async"])
    async def test_async_code_leaves_the_event_loop_to_do_it(self, method, on_commit):
        task = DjangoTask()
        threads = []
        on_commit.side_effect = lambda send: threads.append(threading.get_ident())

        await getattr(task, f"a{method}_on_commit")(1, key=2)

        [send] = on_commit.call_args.args
        assert (send.func, send.args, send.keywords) == (getattr(task, method), (1,), {"key": 2})
        assert threads != [threading.get_ident()]


class test_DjangoTask_without_django:
    def test_the_module_imports(self):
        result = subprocess.run(
            [sys.executable, "-c", "from celery.contrib.django.task import DjangoTask"],
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize("method", ["delay_on_commit", "apply_async_on_commit"])
    def test_calling_it_says_what_is_missing(self, method):
        with pytest.raises(ModuleNotFoundError, match="django"):
            getattr(DjangoTask(), method)()
