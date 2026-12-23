# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Tasks auto-retry functionality."""

from functools import wraps

from celery.exceptions import Ignore, Retry
from celery.utils.time import get_exponential_backoff_interval

from .utils import is_async_task


def add_autoretry_behaviour(task, **options):
    """Wrap task's `run` method with auto-retry functionality."""
    autoretry_for = tuple(options.get("autoretry_for", getattr(task, "autoretry_for", ())))
    dont_autoretry_for = tuple(options.get("dont_autoretry_for", getattr(task, "dont_autoretry_for", ())))
    retry_kwargs = dict(options.get("retry_kwargs", getattr(task, "retry_kwargs", {})))
    retry_backoff = float(options.get("retry_backoff", getattr(task, "retry_backoff", False)))
    retry_backoff_max = int(options.get("retry_backoff_max", getattr(task, "retry_backoff_max", 600)))
    retry_jitter = options.get("retry_jitter", getattr(task, "retry_jitter", True))

    def attempt_kwargs():
        """Build the keyword arguments for one retry attempt."""
        # A copy per attempt: `retry_kwargs` is closed over and therefore shared
        # by every call to this task, so writing the countdown into it lets one
        # attempt's backoff leak into a concurrent one (upstream 583fa06af).
        # With an asyncio pool that is the normal case, not a rare race.
        kwargs = retry_kwargs.copy()
        if retry_backoff:
            kwargs["countdown"] = get_exponential_backoff_interval(
                factor=int(max(1.0, retry_backoff)),
                retries=task.request.retries,
                maximum=retry_backoff_max,
                full_jitter=retry_jitter,
            )
        # The limit that the body gave to its own `retry()` counts for this run too.
        max_retries = task.request._max_retries
        if max_retries is None:
            max_retries = task.override_max_retries
        if max_retries is not None:
            kwargs["max_retries"] = max_retries
        return kwargs

    def raise_retry(exc):
        """Turn a caught exception into the Retry to raise in its place."""
        raise task.retry(exc=exc, **attempt_kwargs())

    async def araise_retry(exc):
        """Async version of `raise_retry`, which does not stall the loop."""
        raise await task.aretry(exc=exc, **attempt_kwargs())

    if autoretry_for and not hasattr(task, "_orig_run"):
        if is_async_task(task):
            # Calling a coroutine function only builds the coroutine; nothing in
            # it runs until it is awaited. Wrapping the call alone in try/except
            # therefore caught nothing at all, so `autoretry_for` was silently
            # ignored on exactly the tasks this fork exists for.
            @wraps(task.run)
            async def run(*args, **kwargs):
                try:
                    return await task._orig_run(*args, **kwargs)
                except Ignore:
                    # If Ignore signal occurs task shouldn't be retried,
                    # even if it suits autoretry_for list
                    raise
                except Retry:
                    raise
                except dont_autoretry_for:
                    raise
                except autoretry_for as exc:
                    await araise_retry(exc)

        else:

            @wraps(task.run)
            def run(*args, **kwargs):
                try:
                    return task._orig_run(*args, **kwargs)
                except Ignore:
                    raise
                except Retry:
                    raise
                except dont_autoretry_for:
                    raise
                except autoretry_for as exc:
                    raise_retry(exc)

        task._orig_run, task.run = task.run, run
