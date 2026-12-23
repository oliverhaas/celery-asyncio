# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Built-in Tasks.

The built-in tasks are always available in all app instances.
"""

import asyncio
from collections import deque
from contextlib import contextmanager
from datetime import datetime

from celery._state import _task_stack, connect_on_app_finalize
from celery.exceptions import Retry
from celery.utils.log import get_logger

__all__ = ()
logger = get_logger(__name__)


@connect_on_app_finalize
def add_backend_cleanup_task(app):
    """Task used to clean up expired results.

    If the configured backend requires periodic cleanup this task is also
    automatically configured to run every day at 4am (requires
    :program:`celery beat` to be running).
    """

    @app.task(name="celery.backend_cleanup", shared=False, lazy=False)
    def backend_cleanup():
        app.backend.cleanup()

    return backend_cleanup


@connect_on_app_finalize
def add_accumulate_task(app):
    """Task used by Task.replace when replacing task with group."""

    @app.task(bind=True, name="celery.accumulate", shared=False, lazy=False)
    def accumulate(self, *args, **kwargs):
        index = kwargs.get("index")
        return args[index] if index is not None else args

    return accumulate


@connect_on_app_finalize
def add_unlock_chord_task(app):
    """Task used by result backends without native chord support.

    Will joins chord by creating a task chain polling the header
    for completion.
    """
    from celery.app.amqp import _callback_publish_retry
    from celery.backends.base import ChordUnlockClaim, _create_chord_error_with_cause
    from celery.canvas import maybe_signature
    from celery.exceptions import Retry
    from celery.result import allow_join_result, result_from_tuple

    @app.task(
        name="celery.chord_unlock",
        max_retries=None,
        shared=False,
        default_retry_delay=app.conf.result_chord_retry_interval,
        ignore_result=True,
        lazy=False,
        bind=True,
    )
    def unlock_chord(
        self,
        group_id,
        callback,
        interval=None,
        max_retries=None,
        result=None,
        Result=app.AsyncResult,
        GroupResult=app.GroupResult,
        result_from_tuple=result_from_tuple,
        **kwargs,
    ):
        if interval is None:
            interval = self.default_retry_delay

        # check if the task group is ready, and if so apply the callback.
        deps = GroupResult(
            group_id,
            [result_from_tuple(r, app=app) for r in result],
            app=app,
        )
        j = deps.join_native if deps.supports_native_join else deps.join

        # A retry is routed from `delivery_info`, which carries the exchange but
        # not its type, so a topic-routed chord would come back as a direct one.
        exchange_type = kwargs.pop("_chord_unlock_exchange_type", None)
        retry_options = {} if exchange_type is None else {"exchange_type": exchange_type}

        callback = maybe_signature(callback, app=app)
        ready_error = None
        try:
            try:
                ready = deps.ready()
            except Exception as exc:
                ready_error = exc
                raise self.retry(
                    exc=exc,
                    countdown=interval,
                    max_retries=max_retries,
                    **retry_options,
                ) from exc
            if not ready:
                raise self.retry(countdown=interval, max_retries=max_retries, **retry_options)
        except Retry:
            raise
        except Exception as exc:
            # The broker refused the retry, or retries ran out: nothing polls the chord again, so fail it.
            logger.exception("Chord %r: chord_unlock could not be retried: %r", group_id, exc)
            cause = getattr(exc, "reason", None) or exc
            reason = f"chord_unlock could not be retried: {cause!r}"
            if ready_error is not None and ready_error is not cause:
                reason += f" (after deps.ready() raised {ready_error!r})"
            chord_error = _create_chord_error_with_cause(message=reason, original_exc=cause)
            app.backend.chord_error_from_stack(callback=callback, exc=chord_error)
            raise

        # A copy of this run that the broker delivers again must not finish the chord twice.
        try:
            claim = app.backend.try_claim_chord_unlock(group_id)
        except Exception as exc:
            # A second body run is better than none.
            logger.exception("Chord %r: chord_unlock goes on without its claim: %r", group_id, exc)
            claim = ChordUnlockClaim.CLAIMED
        if claim == ChordUnlockClaim.DISPATCHED:
            logger.info("Chord %r: an earlier chord_unlock run finished it", group_id)
            return
        if claim == ChordUnlockClaim.IN_PROGRESS:
            raise self.retry(countdown=interval, max_retries=max_retries, **retry_options)
        # A refused publish of the body or its errbacks ends like that of a link, also without max_retries.
        publish_token = _callback_publish_retry.set(True)
        try:
            with allow_join_result():
                ret = j(
                    timeout=app.conf.result_chord_join_timeout,
                    propagate=True,
                )
        except Exception as exc:
            try:
                culprit = next(deps._failed_join_report())
                reason = f"Dependency {culprit.id} raised {exc!r}"
            except StopIteration:
                reason = repr(exc)
            logger.exception("Chord %r raised: %r", group_id, exc)
            chord_error = _create_chord_error_with_cause(message=reason, original_exc=exc)
            app.backend.chord_error_from_stack(callback=callback, exc=chord_error)
        else:
            try:
                callback.delay(ret)
            except Exception as exc:
                logger.exception("Chord %r raised: %r", group_id, exc)
                chord_error = _create_chord_error_with_cause(message=f"Callback error: {exc!r}", original_exc=exc)
                app.backend.chord_error_from_stack(callback=callback, exc=chord_error)
        finally:
            _callback_publish_retry.reset(publish_token)
            app.backend.forget_ignored_header_results(group_id, deps)
            # Last: from here on the chord can be sent again.
            app.backend.mark_chord_unlock_dispatched(group_id)

    return unlock_chord


class _Batch:
    """The items of a celery.map or celery.starmap task, called one after the other."""

    #: What the options of an item's retry say about the item itself.
    ITEM_OPTIONS = frozenset({"retries", "ignore_result", "replaced_task_nesting"})

    #: The key in the signature of the task for what the runs before did. A worker that
    #: does not know it, such as one of Celery, runs all items again.
    STATE = "batch"

    def __init__(self, batch, sig, it, to_args):
        from celery.canvas import signature

        self.batch = batch
        self.sig = signature(sig, app=batch.app)
        self.task = self.sig.type
        self.items = list(it)
        self.to_args = to_args
        #: The results so far, and the args, kwargs and number of retries of the item that asked for a retry.
        self.results, self.retry = self.sig.get(self.STATE) or ([], None)
        self.left = deque(self.items[len(self.results) + (self.retry is not None) :])

    def run(self):
        while self._next_item():
            with self._item_request():
                result = self.task(*self.args, **self.kwargs)
                if not asyncio.iscoroutine(result):
                    self.results.append(result)
                    continue
            # The tracer runs it, so all items of an async task share one loop.
            return self._arun(result)
        return self.results

    async def _arun(self, coroutine):
        with self._item_request():
            self.results.append(await coroutine)
        while self._next_item():
            with self._item_request():
                self.results.append(await self.task(*self.args, **self.kwargs))
        return self.results

    def _next_item(self):
        if self.retry is not None:
            (self.args, self.kwargs, self.retries), self.retry = self.retry, None
        elif self.left:
            self.args, self.kwargs, self.retries = self.to_args(self.left.popleft()), {}, 0
        else:
            return False
        return True

    @contextmanager
    def _item_request(self):
        """Give the item a request, and turn its retry into one of the batch with the items that are left."""
        _task_stack.push(self.task)
        self.task.push_request(args=self.args, kwargs=self.kwargs, retries=self.retries, _batch_item=True)
        try:
            yield
            return
        except Retry as exc:
            if exc.sig is None:
                raise
            retry = exc
        finally:
            self.task.pop_request()
            _task_stack.pop()
        options = {k: v for k, v in retry.sig.options.items() if v is not None and k not in self.ITEM_OPTIONS}
        options["eta" if isinstance(retry.when, datetime) else "countdown"] = retry.when
        raise self.batch.retry(
            args=(),
            kwargs={
                "task": {
                    **self.sig,
                    self.STATE: (self.results, (retry.sig.args, retry.sig.kwargs, self.retries + 1)),
                },
                "it": self.items,
            },
            exc=retry.exc,
            **options,
        )


@connect_on_app_finalize
def add_map_task(app):
    # An item counts its own retries.
    @app.task(name="celery.map", bind=True, max_retries=None, shared=False, lazy=False)
    def xmap(self, task, it):
        return _Batch(self, task, it, lambda item: (item,)).run()

    return xmap


@connect_on_app_finalize
def add_starmap_task(app):
    @app.task(name="celery.starmap", bind=True, max_retries=None, shared=False, lazy=False)
    def xstarmap(self, task, it):
        return _Batch(self, task, it, tuple).run()

    return xstarmap


@connect_on_app_finalize
def add_chunk_task(app):
    from celery.canvas import chunks as _chunks

    @app.task(name="celery.chunks", bind=True, shared=False, lazy=False)
    def chunks(self, task, it, n):
        if self.request.chain or self.request.callbacks:
            # The next task gets the results of the chunks, as a GroupResult cannot be sent to it.
            return self.replace(_chunks(task, it, n, app=self.app).group())
        return _chunks.apply_chunks(task, it, n)

    return chunks


@connect_on_app_finalize
def add_group_task(app):
    """No longer used, but here for backwards compatibility."""
    from celery.canvas import maybe_signature
    from celery.result import result_from_tuple

    @app.task(name="celery.group", bind=True, shared=False, lazy=False)
    def group(self, tasks, result, group_id, partial_args, add_to_parent=True):
        app = self.app
        result = result_from_tuple(result, app)
        # any partial args are added to all tasks in the group
        taskit = (maybe_signature(task, app=app).clone(partial_args) for i, task in enumerate(tasks))
        for stask in taskit:
            stask.apply_async(group_id=group_id, add_to_parent=False)
        parent = app.current_worker_task
        if add_to_parent and parent:
            parent.add_trail(result)
        return result

    return group


@connect_on_app_finalize
def add_chain_task(app):
    """No longer used, but here for backwards compatibility."""

    @app.task(name="celery.chain", shared=False, lazy=False)
    def chain(*args, **kwargs):
        raise NotImplementedError("chain is not a real task")

    return chain


@connect_on_app_finalize
def add_chord_task(app):
    """No longer used, but here for backwards compatibility."""
    from celery import chord as _chord
    from celery import group
    from celery.canvas import maybe_signature

    @app.task(name="celery.chord", bind=True, ignore_result=False, shared=False, lazy=False)
    def chord(self, header, body, partial_args=(), interval=None, countdown=1, max_retries=None, eager=False, **kwargs):
        app = self.app
        # - convert back to group if serialized
        tasks = header.tasks if isinstance(header, group) else header
        header = group([maybe_signature(s, app=app) for s in tasks], app=self.app)
        body = maybe_signature(body, app=app)
        ch = _chord(header, body)
        return ch.run(header, body, partial_args, app, interval, countdown, max_retries, **kwargs)

    return chord
