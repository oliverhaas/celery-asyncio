# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Worker remote control command implementations."""

import asyncio
import io
import tempfile
from collections import UserDict, defaultdict, namedtuple
from typing import Any

from kombu.utils.encoding import safe_repr
from kombu.utils.eventloop import current_loop

TERM_SIGNAME = "SIGTERM"

from celery import states
from celery.backends.base import BaseKeyValueStoreBackend, DisabledBackend
from celery.platforms import EX_OK
from celery.platforms import signals as _signals
from celery.utils.functional import maybe_list
from celery.utils.log import get_logger
from celery.utils.serialization import jsonify, strtobool
from celery.utils.time import rate

from . import state as worker_state
from .background import spawn
from .request import Request

__all__ = ("Panel",)

DEFAULT_TASK_INFO_ITEMS = ("exchange", "routing_key", "rate_limit")
#: The stored states of a task no worker has started, which a revoke may overwrite.
UNSTARTED_STATES = frozenset({states.PENDING, states.RECEIVED, states.RETRY, states.REJECTED})
logger = get_logger(__name__)

controller_info_t = namedtuple(
    "controller_info_t",
    [
        "alias",
        "type",
        "visible",
        "default_timeout",
        "help",
        "signature",
        "args",
        "variadic",
    ],
)


def ok(value):
    return {"ok": value}


def nok(value):
    return {"error": value}


class Panel(UserDict):
    """Global registry of remote control commands."""

    data = {}  # global dict.
    meta: dict[str, Any] = {}  # -"-

    @classmethod
    def register(cls, *args, **kwargs):
        if args:
            return cls._register(**kwargs)(*args)
        return cls._register(**kwargs)

    @classmethod
    def _register(
        cls,
        name=None,
        alias=None,
        type="control",
        visible=True,
        default_timeout=1.0,
        help=None,
        signature=None,
        args=None,
        variadic=None,
    ):

        def _inner(fun):
            control_name = name or fun.__name__
            _help = help or (fun.__doc__ or "").strip().split("\n")[0]
            cls.data[control_name] = fun
            cls.meta[control_name] = controller_info_t(
                alias, type, visible, default_timeout, _help, signature, args, variadic
            )
            if alias:
                cls.data[alias] = fun
            return fun

        return _inner


def control_command(**kwargs):
    return Panel.register(type="control", **kwargs)


def inspect_command(**kwargs):
    return Panel.register(type="inspect", **kwargs)


# -- App


@inspect_command()
def report(state):
    """Information about Celery installation for bug reports."""
    return ok(state.app.bugreport())


@inspect_command(
    alias="dump_conf",  # XXX < backwards compatible
    signature="[include_defaults=False]",
    args=[("with_defaults", strtobool)],
)
def conf(state, with_defaults=False, **kwargs):
    """List configuration."""
    return jsonify(
        state.app.conf.table(with_defaults=with_defaults), keyfilter=_wanted_config_key, unknown_type_filter=safe_repr
    )


def _wanted_config_key(key):
    return isinstance(key, str) and not key.startswith("__")


# -- Task


@inspect_command(
    variadic="ids",
    signature="[id1 [id2 [... [idN]]]]",
)
def query_task(state, ids, **kwargs):
    """Query for task information by id."""
    return {req.id: (_state_of_task(req), req.info()) for req in _find_requests_by_id(maybe_list(ids))}


def _find_requests_by_id(ids):
    with worker_state._lock:
        return [worker_state.requests[task_id] for task_id in ids if task_id in worker_state.requests]


def _state_of_task(request):
    with worker_state._lock:
        if request in worker_state.active_requests:
            return "active"
        elif request in worker_state.reserved_requests or request in worker_state.limited_requests:
            return "reserved"
        elif request in worker_state.scheduled_requests:
            return "scheduled"
    return "ready"


@control_command(
    variadic="task_id",
    signature="[id1 [id2 [... [idN]]]]",
)
def revoke(state, task_id, terminate=False, signal=None, **kwargs):
    """Revoke task by task id (or list of ids).

    Keyword Arguments:
        terminate (bool): Also terminate the process if the task is active.
        signal (str): Name of signal to use for terminate (e.g., ``KILL``).
    """
    # XXX Note that this redefines `terminate`:
    #     Outside of this scope that is a function.
    # supports list argument since 3.1
    task_ids, task_id = set(maybe_list(task_id) or []), None
    task_ids = _revoke(state, task_ids, terminate, signal, **kwargs)
    if isinstance(task_ids, dict) and "ok" in task_ids:
        return task_ids
    return ok(f"tasks {task_ids} flagged as revoked")


@control_command(
    variadic="headers",
    signature="[key1=value1 [key2=value2 [... [keyN=valueN]]]]",
)
def revoke_by_stamped_headers(state, headers, terminate=False, signal=None, **kwargs):
    """Revoke task by header (or list of headers).

    Keyword Arguments:
        headers(dictionary): Dictionary that contains stamping scheme name as keys and stamps as values.
                             If headers is a list, it will be converted to a dictionary.
        terminate (bool): Also terminate the process if the task is active.
        signal (str): Name of signal to use for terminate (e.g., ``KILL``).
    Sample headers input:
        {'mtask_id': [id1, id2, id3]}
    """
    # XXX Note that this redefines `terminate`:
    #     Outside of this scope that is a function.
    # supports list argument since 3.1
    signum = _signals.signum(signal or TERM_SIGNAME)

    if isinstance(headers, list):
        stamps_by_header = defaultdict(list)
        for header, stamp in (pair.split("=", 1) for pair in headers):
            stamps_by_header[header].append(stamp)
        headers = dict(stamps_by_header)

    for header, stamps in headers.items():
        updated_stamps = maybe_list(worker_state.revoked_stamps.get(header) or []) + list(maybe_list(stamps))
        worker_state.revoked_stamps[header] = updated_stamps

    if not terminate:
        return ok(f"headers {headers} flagged as revoked, but not terminated")

    with worker_state._lock:
        active_requests = list(worker_state.active_requests)

    terminated_scheme_to_stamps_mapping = defaultdict(set)

    # Terminate all running tasks of matching headers
    # Go through all active requests, and check if one of the
    # requests has a stamped header that matches the given headers to revoke

    for req in active_requests:
        # Check stamps exist
        if hasattr(req, "stamps") and req.stamps:
            # if so, check if any stamps match a revoked stamp
            for expected_header_key, expected_header_value in headers.items():
                actual_header = req.stamps.get(expected_header_key)
                if actual_header is not None:
                    expected_header_value = maybe_list(expected_header_value)
                    actual_header = maybe_list(actual_header)
                    matching_stamps_for_request = set(actual_header) & set(expected_header_value)
                    # Check any possible match regardless if the stamps are a sequence or not
                    if matching_stamps_for_request:
                        terminated_scheme_to_stamps_mapping[expected_header_key].update(matching_stamps_for_request)
                        req.terminate(state.consumer.pool, signal=signum)

    if not terminated_scheme_to_stamps_mapping:
        return ok(f"headers {headers} were not terminated")
    return ok(f"headers {terminated_scheme_to_stamps_mapping} revoked")


def _schedule(coro):
    """Run a coroutine from a synchronous control command handler.

    Control commands arrive on the pidbox handler, which already runs on the
    worker's event loop, so the coroutine is scheduled there rather than
    awaited: blocking would stall every other message the loop is serving.
    Outside a loop (tests, direct calls) it is simply run to completion.
    """
    if current_loop() is None:
        asyncio.run(coro)
    else:
        spawn(coro)


async def _amark_revoked(app_backend, task_ids, requests_by_id):
    for task_id in task_ids:
        request = requests_by_id.get(task_id)
        # A task can override its backend.
        backend = app_backend if request is None else request.task.backend
        if isinstance(backend, DisabledBackend):
            continue
        try:
            # Another worker can be running the task, or it has finished.
            # Its state is then not this worker's to change.
            if isinstance(backend, BaseKeyValueStoreBackend):
                # The write checks the stored state itself, so a task another
                # worker starts in the meantime keeps its state.
                await backend.amark_as_revoked(
                    task_id, reason="revoked", store_result=True, overwrite_only=UNSTARTED_STATES
                )
                continue
            if await asyncio.to_thread(backend.get_state, task_id) not in UNSTARTED_STATES:
                continue
            await backend.amark_as_revoked(task_id, reason="revoked", store_result=True)
        except Exception as exc:
            logger.warning("Failed to mark task %s as revoked in backend: %s", task_id, exc)


def _revoke(state, task_ids, terminate=False, signal=None, **kwargs):
    size = len(task_ids)
    terminated = set()

    with worker_state._lock:
        worker_state.revoked.update(task_ids)

    requests_by_id = {request.id: request for request in _find_requests_by_id(task_ids)}
    # A running task reports its own result when it finishes (upstream a6bc479c5).
    unstarted_ids = [task_id for task_id in task_ids if requests_by_id.get(task_id) not in worker_state.active_requests]

    # A revoked task that was never delivered has no worker to fail it, so
    # without this its result sits at PENDING and anything waiting on it waits
    # forever (upstream 333a82f74). The async backend call is used rather than
    # the sync one because this runs on the event loop, where a blocking Redis
    # round trip per id would stall the worker.
    _schedule(_amark_revoked(state.app.backend, unstarted_ids, requests_by_id))

    if terminate:
        signum = _signals.signum(signal or TERM_SIGNAME)
        for request in _find_requests_by_id(task_ids):
            if request.id not in terminated:
                terminated.add(request.id)
                logger.info("Terminating %s (%s)", request.id, signum)
                request.terminate(state.consumer.pool, signal=signum)
                if len(terminated) >= size:
                    break

        if not terminated:
            return ok("terminate: tasks unknown")
        return ok("terminate: {}".format(", ".join(terminated)))

    idstr = ", ".join(task_ids)
    logger.info("Tasks flagged as revoked: %s", idstr)
    return task_ids


@control_command(variadic="task_id", args=[("signal", str)], signature="<signal> [id1 [id2 [... [idN]]]]")
def terminate(state, signal, task_id, **kwargs):
    """Terminate task by task id (or list of ids)."""
    return revoke(state, task_id, terminate=True, signal=signal)


@control_command(
    args=[("task_name", str), ("rate_limit", str)],
    signature="<task_name> <rate_limit (e.g., 5/s | 5/m | 5/h)>",
)
def rate_limit(state, task_name, rate_limit, **kwargs):
    """Tell worker(s) to modify the rate limit for a task by type.

    See Also:
        :attr:`celery.app.task.Task.rate_limit`.

    Arguments:
        task_name (str): Type of task to set rate limit for.
        rate_limit (int, str): New rate limit.
    """
    # XXX Note that this redefines `terminate`:
    #     Outside of this scope that is a function.
    try:
        rate(rate_limit)
    except ValueError as exc:
        return nok(f"Invalid rate limit string: {exc!r}")

    try:
        state.app.tasks[task_name].rate_limit = rate_limit
    except KeyError:
        logger.error("Rate limit attempt for unknown task %s", task_name, exc_info=True)
        return nok("unknown task")

    state.consumer.reset_rate_limits()

    if not rate_limit:
        logger.info("Rate limits disabled for tasks of type %s", task_name)
        return ok("rate limit disabled successfully")

    logger.info("New rate limit for tasks of type %s: %s.", task_name, rate_limit)
    return ok("new rate limit set successfully")


@control_command(
    args=[("task_name", str), ("soft", float), ("hard", float)],
    signature="<task_name> <soft_secs> [hard_secs]",
)
def time_limit(state, task_name=None, hard=None, soft=None, **kwargs):
    """Tell worker(s) to modify the time limit for task by type.

    Arguments:
        task_name (str): Name of task to change.
        hard (float): Hard time limit.
        soft (float): Soft time limit.
    """
    try:
        task = state.app.tasks[task_name]
    except KeyError:
        logger.error("Change time limit attempt for unknown task %s", task_name, exc_info=True)
        return nok("unknown task")

    if task._sent_time_limits is None:
        task._sent_time_limits = (task.time_limit, task.soft_time_limit)
    task.soft_time_limit = soft
    task.time_limit = hard

    logger.info("New time limits for tasks of type %s: soft=%s hard=%s", task_name, soft, hard)
    return ok("time limits set successfully")


# -- Events


@inspect_command()
def clock(state, **kwargs):
    """Get current logical clock value."""
    return {"clock": state.app.clock.value}


@control_command()
def election(state, id, topic, action=None, **kwargs):
    """Hold election.

    Arguments:
        id (str): Unique election id.
        topic (str): Election topic.
        action (str): Action to take for elected actor.
    """
    if state.consumer.gossip:
        state.consumer.gossip.election(id, topic, action)


@control_command()
def enable_events(state):
    """Tell worker(s) to send task-related events."""
    dispatcher = state.consumer.event_dispatcher
    # None between a connection loss and the next Events bootstep start, and
    # for the whole run under --without-heartbeat (upstream 03c79ac14).
    if dispatcher is None:
        return nok("event dispatcher unavailable")
    if dispatcher.groups and "task" not in dispatcher.groups:
        dispatcher.groups.add("task")
        logger.info("Events of group {task} enabled by remote.")
        return ok("task events enabled")
    return ok("task events already enabled")


@control_command()
def disable_events(state):
    """Tell worker(s) to stop sending task-related events."""
    dispatcher = state.consumer.event_dispatcher
    if dispatcher is None:
        return nok("event dispatcher unavailable")
    if not dispatcher.groups or "task" in dispatcher.groups:
        # No groups stand for all of them, which is how a worker with -E starts.
        dispatcher.groups = dispatcher.groups - {"task"} or {"worker"}
        logger.info("Events of group {task} disabled by remote.")
        return ok("task events disabled")
    return ok("task events already disabled")


@control_command()
def heartbeat(state):
    """Tell worker(s) to send event heartbeat immediately."""
    logger.debug("Heartbeat requested by remote.")
    dispatcher = state.consumer.event_dispatcher
    if dispatcher:
        dispatcher.send("worker-heartbeat", freq=5, **worker_state.SOFTWARE_INFO)


# -- Worker


@inspect_command(visible=False)
def hello(state, from_node, revoked=None, **kwargs):
    """Request mingle sync-data."""
    # XXX Note that this redefines `revoked`:
    #     Outside of this scope that is a function.
    if from_node != state.hostname:
        logger.info("sync with %s", from_node)
        if revoked:
            worker_state.merge_revoked(revoked)
        # Do not send expired items to the other worker.
        with worker_state._lock:
            worker_state.revoked.purge()
        return {
            # The ids only, oldest first, see merge_revoked().
            "revoked": list(worker_state.revoked),
            "clock": state.app.clock.forward(),
        }


@inspect_command(default_timeout=0.2)
def ping(state, **kwargs):
    """Ping worker(s)."""
    return ok("pong")


@inspect_command()
def stats(state, **kwargs):
    """Request worker statistics/information."""
    return state.consumer.controller.stats()


@inspect_command(alias="dump_schedule")
def scheduled(state, safe=False, **kwargs):
    """List of currently scheduled ETA/countdown tasks."""
    return list(_iter_schedule_requests(state.consumer.timer, safe=safe))


def _iter_schedule_requests(timer, safe=False):
    for entry in timer.queue:
        try:
            arg0 = entry.args[0]
        except IndexError, TypeError:
            continue
        else:
            if isinstance(arg0, Request):
                yield {
                    "eta": arg0.eta.isoformat() if arg0.eta else None,
                    "priority": entry.priority,
                    "request": arg0.info(safe=safe),
                }


@inspect_command(alias="dump_reserved")
def reserved(state, safe=False, **kwargs):
    """List of currently reserved tasks, not including scheduled/active."""
    with worker_state._lock:
        waiting = state.tset(worker_state.reserved_requests) | state.tset(worker_state.limited_requests)
        reserved_tasks = waiting - state.tset(worker_state.active_requests)
    if not reserved_tasks:
        return []
    return [request.info(safe=safe) for request in reserved_tasks]


@inspect_command(alias="dump_active")
def active(state, safe=False, **kwargs):
    """List of tasks currently being executed."""
    with worker_state._lock:
        reqs = list(worker_state.active_requests)
    return [request.info(safe=safe) for request in reqs]


@inspect_command(alias="dump_revoked")
def revoked(state, **kwargs):
    """List of revoked task-ids."""
    return list(worker_state.revoked)


@inspect_command(
    alias="dump_tasks",
    variadic="taskinfoitems",
    signature="[attr1 [attr2 [... [attrN]]]]",
)
def registered(state, taskinfoitems=None, builtins=False, **kwargs):
    """List of registered tasks.

    Arguments:
        taskinfoitems (Sequence[str]): List of task attributes to include.
            Defaults to ``exchange,routing_key,rate_limit``. Names that
            start with an underscore are ignored.
        builtins (bool): Also include built-in tasks.
    """
    reg = state.app.tasks
    taskinfoitems = taskinfoitems or DEFAULT_TASK_INFO_ITEMS
    taskinfoitems = [item for item in taskinfoitems if isinstance(item, str) and not item.startswith("_")]

    tasks = reg if builtins else (task for task in reg if not task.startswith("celery."))

    def _extract_info(task):
        fields = {
            field: str(getattr(task, field, None)) for field in taskinfoitems if getattr(task, field, None) is not None
        }
        if fields:
            info = ["=".join(f) for f in fields.items()]
            return "{} [{}]".format(task.name, " ".join(info))
        return task.name

    return [_extract_info(reg[task]) for task in sorted(tasks)]


# -- Debugging


@inspect_command(
    default_timeout=60.0,
    args=[("type", str), ("num", int), ("max_depth", int)],
    signature="[object_type=Request] [num=200 [max_depth=10]]",
)
def objgraph(state, num=200, max_depth=10, type="Request"):  # pragma: no cover
    """Create graph of uncollected objects (memory-leak debugging).

    Arguments:
        num (int): Max number of objects to graph.
        max_depth (int): Traverse at most n levels deep.
        type (str): Name of object to graph.  Default is ``"Request"``.
    """
    try:
        import objgraph as _objgraph
    except ImportError as exc:
        raise ImportError("Requires the objgraph library") from exc
    logger.info("Dumping graph for type %r", type)
    with tempfile.NamedTemporaryFile(prefix="cobjg", suffix=".png", delete=False) as fh:
        objects = _objgraph.by_type(type)[:num]
        _objgraph.show_backrefs(
            objects,
            max_depth=max_depth,
            highlight=lambda v: v in objects,
            filename=fh.name,
        )
        return {"filename": fh.name}


@inspect_command()
def memsample(state, **kwargs):
    """Sample current RSS memory usage."""
    from celery.utils.debug import sample_mem

    return sample_mem()


@inspect_command(
    args=[("samples", int)],
    signature="[n_samples=10]",
)
def memdump(state, samples=10, **kwargs):  # pragma: no cover
    """Dump statistics of previous memsample requests."""
    from celery.utils import debug

    out = io.StringIO()
    debug.memdump(file=out)
    return out.getvalue()


# -- Pool


@control_command()
def pool_restart(state, modules=None, reload=False, reloader=None, **kwargs):
    """Restart execution pool."""
    if state.app.conf.worker_pool_restarts:
        state.consumer.controller.reload(modules, reload, reloader=reloader)
        return ok("reload started")
    else:
        raise ValueError("Pool restarts not enabled")


@control_command()
def shutdown(state, msg="Got shutdown from remote", **kwargs):
    """Shutdown worker(s)."""
    logger.warning(msg)
    # The flag a raised WorkerShutdown sets as well, but without a reply.
    worker_state.should_stop = EX_OK
    return ok("shutdown started")


# -- Queues


@control_command(
    args=[
        ("queue", str),
        ("exchange", str),
        ("exchange_type", str),
        ("routing_key", str),
    ],
    signature="<queue> [exchange [type [routing_key]]]",
)
async def add_consumer(state, queue, exchange=None, exchange_type=None, routing_key=None, **options):
    """Tell worker(s) to consume from task queue by name."""
    # Awaited, so that a queue the broker refuses is not reported as added.
    await state.consumer.add_task_queue(queue, exchange, exchange_type or "direct", routing_key, **options)
    return ok(f"add consumer {queue}")


@control_command(
    args=[("queue", str)],
    signature="<queue>",
)
async def cancel_consumer(state, queue, **_):
    """Tell worker(s) to stop consuming from task queue by name."""
    await state.consumer.cancel_task_queue(queue)
    return ok(f"no longer consuming from {queue}")


@inspect_command()
def active_queues(state):
    """List the task queues a worker is currently consuming from."""
    if state.consumer.task_consumer:
        return [dict(queue.as_dict(recurse=True)) for queue in state.consumer.task_consumer.queues]
    return []
