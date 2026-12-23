# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Actual App instance implementation."""

import annotationlib
import asyncio
import concurrent.futures
import functools
import importlib
import inspect
import os
import sys
import threading
import typing
import warnings
import weakref
from collections import UserDict, defaultdict, deque
from collections.abc import Callable, Coroutine, Mapping
from contextlib import nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime
from operator import attrgetter
from urllib.parse import urlparse

from click.exceptions import Exit
from dateutil.parser import isoparse
from kombu.clocks import LamportClock
from kombu.common import oid_from


import types as _types
from inspect import isclass as _isclass

from kombu.utils.objects import cached_property
from kombu.utils.url import split_urls
from kombu.utils.uuid import uuid

from celery import platforms, signals
from celery._state import (
    _announce_app_finalized,
    _deregister_app,
    _register_app,
    _set_current_app,
    _task_stack,
    connect_on_app_finalize,
    get_current_app,
    get_current_worker_task,
    set_default_app,
)
from celery.exceptions import AlwaysEagerIgnored, DuplicateTaskNameWarning, ImproperlyConfigured
from celery.loaders import get_loader_cls
from celery.local import PromiseProxy, maybe_evaluate
from celery.utils import abstract
from celery.utils.collections import AttributeDictMixin
from celery.utils.dispatch import Signal
from celery.utils.eventloop import close_with_loop, current_loop, default_loop_runner, drop_closed_loops
from celery.utils.functional import first, head_from_fun, maybe_list
from celery.utils.imports import gen_task_name, instantiate, qualname, symbol_by_name
from celery.utils.log import get_logger
from celery.utils.objects import mro_lookup
from celery.utils.promises import starpromise
from celery.utils.threads import call_in_own_thread
from celery.utils.time import subtract_datetimes, timezone, to_utc


def _get_optional_arg(annotation):
    """Get the argument from an Optional[...] annotation, or None."""
    origin = typing.get_origin(annotation)
    if origin is not typing.Union and origin is not getattr(_types, "UnionType", None):
        return None
    union_args = typing.get_args(annotation)
    if len(union_args) != 2:
        return None

    def _is_none(v):
        return v is _types.NoneType

    if any(_is_none(a) for a in union_args):
        return next(a for a in union_args if not _is_none(a))
    return None


def _annotation_is_class(annotation):
    """Test if a given annotation is a class usable with isinstance/issubclass."""
    if isinstance(annotation, _types.GenericAlias):
        return False
    return _isclass(annotation)


def _annotation_issubclass(annotation, cls):
    """Test if a given annotation is a subclass of cls."""
    return _annotation_is_class(annotation) and issubclass(annotation, cls)


# Load all builtin tasks
from . import backends, builtins  # noqa
from .annotations import prepare as prepare_annotations
from .autoretry import add_autoretry_behaviour
from .defaults import find_deprecated_settings
from .registry import TaskRegistry
from .utils import (
    AppPickler,
    Settings,
    _new_key_to_old,
    _old_key_to_new,
    _unpickle_app,
    _unpickle_app_v2,
    appstr,
    bugreport,
    complete_broker_url,
    detect_settings,
    warn_removed_settings,
)

__all__ = ("Celery",)

logger = get_logger(__name__)

#: Distinguishes "the caller did not pass this" from "the caller passed None".
#: `send_task` needs the difference so that an explicit ``expires=None`` can
#: clear a default merged in from the task's own options (upstream fbd01579c).
_OMITTED = object()

#: Seconds that a synchronous publish may take, which beat sets for what it sends. None for no limit.
publish_timeout: ContextVar[float | None] = ContextVar("publish_timeout", default=None)


class PublishPending(TimeoutError):
    """The broker did not answer within :data:`publish_timeout`, but can still take the message."""

    def __init__(self, reason: str, publish: concurrent.futures.Future, published: Callable[[], None]) -> None:
        super().__init__(reason)
        self.publish = publish
        #: Sends `after_task_publish`, to call once `publish` has succeeded.
        self.published = published


def _resolve_exec_option(explicit, options, key):
    """Take `key` out of `options`, preferring an explicitly passed value."""
    # These arrive twice: as a named argument of `send_task` and, once the
    # registered task's own options have been merged, as a key in `options`.
    # `create_task_message` takes them by name, so leaving the key behind
    # would be "got multiple values for argument".
    merged = options.pop(key, None)
    return merged if explicit is _OMITTED else explicit


def _get_annotations(fun):
    """Read a function's annotations without insisting they resolve.

    Under PEP 649 annotations are lazy, and ``fun.__annotations__`` evaluates
    them on access -- which raises for a type only imported under
    ``TYPE_CHECKING``. Try for the real objects first, since that is what the
    task class carried before, and settle for the strings if they cannot be
    resolved (upstream e49270e35).
    """
    try:
        return inspect.get_annotations(fun)
    except NameError:
        return inspect.get_annotations(fun, format=annotationlib.Format.STRING)


BUILTIN_FIXUPS = {
    "celery.fixups.django:fixup",
}

ERR_ENVVAR_NOT_SET = """
The environment variable {0!r} is not set,
and as such the configuration could not be loaded.

Please set this variable and make sure it points to
a valid configuration module.

Example:
    {0}="proj.celeryconfig"
"""

ERR_NO_BROKER_URL = """\
No broker URL is configured. Set one with `Celery(broker=...)`, the setting \
`broker_url` or the environment variable CELERY_BROKER_URL, \
for example redis://localhost:6379/0.\
"""

W_DUPLICATE_TASK_NAME = """\
Task name {0!r} is already registered to a different callable.

Existing: {1}
New:      {2}

{3}

Every task must have a unique name. Pass an explicit name= to the task \
decorator, or rename one of the callables.\
"""

#: The decorator registers a task at one depth and a proxy at another, so the
#: warning skips Celery's own files to reach the caller (upstream ea1db4a55).
_CELERY_SOURCE_PREFIXES = (os.path.join(os.path.dirname(os.path.dirname(__file__)), ""),)


def _task_callable(task):
    """Return the function a task was decorated from, or else its class."""
    return getattr(task, "_decorated_fun", None) or type(task)


def app_has_custom(app, attr):
    """Return true if app has customized method `attr`.

    Note:
        This is used for optimizations in cases where we know
        how the default behavior works, but need to account
        for someone using inheritance to override a method/property.
    """
    return mro_lookup(app.__class__, attr, stop={Celery, object}, monkey_patched=[__name__])


def _unpickle_appattr(reverse_name, args):
    """Unpickle app."""
    # Given an attribute name and a list of args, gets
    # the attribute from the current app and calls it.
    return get_current_app()._rgetattr(reverse_name)(*args)


def pydantic_wrapper(
    app: Celery,
    task_fun: typing.Callable[..., typing.Any],
    task_name: str,
    strict: bool = True,
    context: dict[str, typing.Any] | None = None,
    dump_kwargs: dict[str, typing.Any] | None = None,
):
    """Wrapper to validate arguments and serialize return values using Pydantic."""
    try:
        pydantic = importlib.import_module("pydantic")
    except ModuleNotFoundError as ex:
        raise ImproperlyConfigured("You need to install pydantic to use pydantic model serialization.") from ex

    BaseModel = pydantic.BaseModel

    if context is None:
        context = {}
    # A copy: the caller's dict may be shared by several tasks.
    dump_kwargs = {"mode": "json", **(dump_kwargs or {})}

    # If a file uses `from __future__ import annotations`, all annotations will
    # be strings. `typing.get_type_hints()` can turn these back into real
    # types, but can also sometimes fail due to circular imports. Try that
    # first, and fall back to annotations from `inspect.signature()`.
    # A name that is unknown now, for example because it is imported under
    # TYPE_CHECKING, becomes a ForwardRef and leaves the other hints usable.
    task_signature = inspect.signature(task_fun, annotation_format=annotationlib.Format.FORWARDREF)

    try:
        type_hints = typing.get_type_hints(task_fun, format=annotationlib.Format.FORWARDREF)
    except NameError, AttributeError, TypeError:
        # Fall back to raw annotations from inspect if get_type_hints fails
        type_hints = None

    def resolve(annotation):
        """Look an unknown name up again: a model defined after the task is known by now."""
        if isinstance(annotation, annotationlib.ForwardRef):
            # A name from a string knows no module, so say where to look.
            return annotation.evaluate(owner=inspect.unwrap(task_fun), format=annotationlib.Format.FORWARDREF)
        return annotation

    def argument_model(arg_name, arg_value):
        """Return the model the wrapper validates this argument with, or ``None``."""
        if type_hints and arg_name in type_hints:
            arg_annotation = type_hints[arg_name]
        else:
            arg_annotation = task_signature.parameters[arg_name].annotation

        arg_annotation = resolve(arg_annotation)
        optional_arg = _get_optional_arg(arg_annotation)
        if optional_arg is not None and arg_value is not None:
            arg_annotation = optional_arg

        if _annotation_issubclass(arg_annotation, BaseModel):
            return arg_annotation
        return None

    def validate_argument(arg_model, arg_value):
        return arg_model.model_validate(
            arg_value,
            strict=strict,
            context={**context, "celery_app": app, "celery_task_name": task_name},
        )

    def validate(task_args, task_kwargs):
        """Convert the arguments type hinted as a BaseModel into one."""
        bound_args = task_signature.bind(*task_args, **task_kwargs)
        for arg_name, arg_value in bound_args.arguments.items():
            arg_model = argument_model(arg_name, arg_value)
            if arg_model is not None:
                bound_args.arguments[arg_name] = validate_argument(arg_model, arg_value)
        return bound_args

    def dump(returned_value):
        """Dump the returned model if its class matches the type hint."""
        if type_hints and "return" in type_hints:
            return_annotation = type_hints["return"]
        else:
            return_annotation = task_signature.return_annotation

        return_annotation = resolve(return_annotation)
        optional_return_annotation = _get_optional_arg(return_annotation)
        if optional_return_annotation is not None:
            return_annotation = optional_return_annotation

        if (
            _annotation_is_class(return_annotation)
            and isinstance(returned_value, BaseModel)
            and isinstance(returned_value, return_annotation)
        ):
            return returned_value.model_dump(**dump_kwargs)

        return returned_value

    if inspect.iscoroutinefunction(task_fun):
        # A sync wrapper would store the un-awaited coroutine as the result.
        @functools.wraps(task_fun)
        async def wrapper(*task_args, **task_kwargs):
            bound_args = validate(task_args, task_kwargs)
            return dump(await task_fun(*bound_args.args, **bound_args.kwargs))

    else:

        @functools.wraps(task_fun)
        def wrapper(*task_args, **task_kwargs):
            bound_args = validate(task_args, task_kwargs)
            return dump(task_fun(*bound_args.args, **bound_args.kwargs))

    # The parameters that positional and keyword arguments bind to. The rest go
    # to *args or **kwargs, which the wrapper doesn't validate.
    positional_names = [
        name
        for name, param in task_signature.parameters.items()
        if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
    ]
    keyword_names = {
        name
        for name, param in task_signature.parameters.items()
        if param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
    }

    def dump_argument(arg_name, arg_value):
        # Only a model the wrapper rebuilds as an equal model is dumped. The serializer
        # gets the others as they are, and usually raises EncodeError, as without pydantic=True.
        if (
            arg_name is None
            or not isinstance(arg_value, BaseModel)
            # A model with kombu's __json__ hook serializes itself.
            or hasattr(type(arg_value), "__json__")
        ):
            return arg_value
        arg_model = argument_model(arg_name, arg_value)
        if arg_model is None:
            return arg_value
        try:
            dumped = arg_value.model_dump(**dump_kwargs)
            # Equality includes the class, so a subclass passed for its base class stays a model.
            if validate_argument(arg_model, dumped) == arg_value:
                return dumped
        except Exception:
            # A serializer or validator can need something that only a worker sets up.
            pass
        return arg_value

    def dump_arguments(args, kwargs, bound=False):
        """Dump the models passed by a caller that the wrapper rebuilds as equal models.

        ``args`` and ``kwargs`` come back as they are when no model is dumped.
        """
        task_args = () if args is None else args
        task_kwargs = {} if kwargs is None else kwargs
        if not isinstance(task_args, (list, tuple)) or not isinstance(task_kwargs, Mapping):
            # send_task() rejects these, as for other tasks.
            return args, kwargs
        if not any(isinstance(value, BaseModel) for value in (*task_args, *task_kwargs.values())):
            return args, kwargs
        try:
            # A bound task gets the task itself as its first argument.
            task_signature.bind(*([None] if bound else []), *task_args, **task_kwargs)
        except TypeError:
            # The wrapper can't bind these arguments either.
            return args, kwargs

        names = positional_names[1:] if bound else positional_names
        dumped_args = [
            dump_argument(names[index] if index < len(names) else None, value) for index, value in enumerate(task_args)
        ]
        dumped_kwargs = {
            key: dump_argument(key if key in keyword_names else None, value) for key, value in task_kwargs.items()
        }
        if any(new is not old for new, old in zip(dumped_args, task_args, strict=True)):
            args = dumped_args if isinstance(task_args, list) else tuple(dumped_args)
        if any(dumped_kwargs[key] is not value for key, value in task_kwargs.items()):
            kwargs = dumped_kwargs
        return args, kwargs

    wrapper.dump_arguments = dump_arguments  # type: ignore[attr-defined]
    return wrapper


#: Set in a `send_task` that runs in a thread for `asend_task`: the loop that waits for it.
_asend_task_loop: ContextVar[asyncio.AbstractEventLoop | None] = ContextVar("asend_task_loop", default=None)


async def _asend_task_with_send_task(app, *args, **kwargs):
    """:meth:`Celery.asend_task` of an app class that only overrides :meth:`Celery.send_task`."""
    token = _asend_task_loop.set(asyncio.get_running_loop())
    try:
        return await call_in_own_thread(functools.partial(app.send_task, *args, **kwargs))
    finally:
        _asend_task_loop.reset(token)


class PendingConfiguration(UserDict, AttributeDictMixin):
    # `app.conf` will be of this type before being explicitly configured,
    # meaning the app can keep any configuration set directly
    # on `app.conf` before the `app.config_from_object` call.
    #
    # accessing any key will finalize the configuration,
    # replacing `app.conf` with a concrete settings object.

    callback = None
    _data = None

    def __init__(self, conf, callback):
        object.__setattr__(self, "_data", conf)
        object.__setattr__(self, "callback", callback)

    def __setitem__(self, key, value):
        self._data[key] = value

    def clear(self):
        self._data.clear()

    def update(self, *args, **kwargs):
        self._data.update(*args, **kwargs)

    def setdefault(self, *args, **kwargs):
        return self._data.setdefault(*args, **kwargs)

    def __contains__(self, key):
        # XXX will not show finalized configuration
        # setdefault will cause `key in d` to happen,
        # so for setdefault to be lazy, so does contains.
        return key in self._data

    def __len__(self):
        return len(self.data)

    def __repr__(self):
        return repr(self.data)

    @cached_property
    def data(self):
        return self.callback()


class Celery:
    """Celery application.

    Arguments:
        main (str): Name of the main module if running as `__main__`.
            This is used as the prefix for auto-generated task names.

    Keyword Arguments:
        broker (str): URL of the default broker used.
        backend (Union[str, Type[celery.backends.base.Backend]]):
            The result store backend class, or the name of the backend
            class to use.

            Default is the value of the :setting:`result_backend` setting.
        autofinalize (bool): If set to False a :exc:`RuntimeError`
            will be raised if the task registry or tasks are used before
            the app is finalized.
        set_as_current (bool):  Make this the global current app.
        include (List[str]): List of modules every worker should import.

        amqp (Union[str, Type[AMQP]]): AMQP object or class name.
        events (Union[str, Type[celery.app.events.Events]]): Events object or
            class name.
        log (Union[str, Type[Logging]]): Log object or class name.
        control (Union[str, Type[celery.app.control.Control]]): Control object
            or class name.
        tasks (Union[str, Type[TaskRegistry]]): A task registry, or the name of
            a registry class.
        fixups (List[str]): List of fix-up plug-ins (e.g., see
            :mod:`celery.fixups.django`).
        config_source (Union[str, class]): Take configuration from a class,
            or object.  Attributes may include any settings described in
            the documentation.
        task_cls (Union[str, Type[celery.app.task.Task]]): base task class to
            use. See :ref:`this section <custom-task-cls-app-wide>` for usage.
    """

    #: This is deprecated, use :meth:`reduce_keys` instead
    Pickler = AppPickler

    SYSTEM = platforms.SYSTEM
    IS_macOS, IS_WINDOWS = platforms.IS_macOS, platforms.IS_WINDOWS

    #: Name of the `__main__` module.  Required for standalone scripts.
    #:
    #: If set this will be used instead of `__main__` when automatically
    #: generating task names.
    main = None

    #: Custom options for command-line programs.
    #: See :ref:`extending-commandoptions`
    user_options = None

    #: Custom bootsteps to extend and modify the worker.
    #: See :ref:`extending-bootsteps`.
    steps = None

    builtin_fixups = BUILTIN_FIXUPS

    amqp_cls = "celery.app.amqp:AMQP"
    backend_cls = None
    events_cls = "celery.app.events:Events"
    loader_cls = None
    log_cls = "celery.app.log:Logging"
    control_cls = "celery.app.control:Control"
    task_cls = "celery.app.task:Task"
    registry_cls = "celery.app.registry:TaskRegistry"

    #: Thread local storage.
    _local = None
    _fixups = None
    _conf = None

    #: Set by a fixup to run each async task of the worker as ``wrapper(run, *args)``.
    _async_task_wrapper: typing.Callable[..., Coroutine[typing.Any, typing.Any, None]] | None = None

    #: Signal sent when app is loading configuration.
    on_configure = None

    #: Signal sent after app has prepared the configuration.
    on_after_configure = None

    #: Signal sent after app has been finalized.
    on_after_finalize = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

        def depth(method):
            return next(depth for depth, base in enumerate(cls.__mro__) if method in vars(base))

        if depth("send_task") < depth("asend_task"):
            # The override counts for a task that an async caller sends, too.
            cls.asend_task = functools.wraps(cls.asend_task)(_asend_task_with_send_task)

    def __init__(
        self,
        main=None,
        loader=None,
        backend=None,
        amqp=None,
        events=None,
        log=None,
        control=None,
        set_as_current=True,
        tasks=None,
        broker=None,
        include=None,
        changes=None,
        config_source=None,
        fixups=None,
        task_cls=None,
        autofinalize=True,
        namespace=None,
        strict_typing=True,
        config_source_silent=False,
        **kwargs,
    ):

        self._local = threading.local()
        self._backend_cache = None
        # One broker connection per event loop, since a connection's transport
        # belongs to the loop that opened it.
        self._async_connections = weakref.WeakKeyDictionary()
        self._async_connection_guards = weakref.WeakKeyDictionary()
        self._async_connections_lock = threading.Lock()
        #: Publishes of beat that go on on the background loop, see :class:`PublishPending`.
        self._pending_publishes = set()

        self.clock = LamportClock()
        self.main = main
        self.amqp_cls = amqp or self.amqp_cls
        self.events_cls = events or self.events_cls
        self.loader_cls = loader or self._get_default_loader()
        self.log_cls = log or self.log_cls
        self.control_cls = control or self.control_cls
        self._custom_task_cls_used = (
            # Custom task class provided as argument
            bool(task_cls)
            # Not `hasattr`: it sees the one Celery defines (upstream 8ea291fb4).
            or bool(app_has_custom(self, "task_cls"))
        )
        self.task_cls = task_cls or self.task_cls
        self.set_as_current = set_as_current
        self.registry_cls = symbol_by_name(self.registry_cls)
        self.user_options = defaultdict(set)
        self.steps = defaultdict(set)
        self.autofinalize = autofinalize
        self.namespace = namespace
        self.strict_typing = strict_typing

        self.configured = False
        self._conf_loaded = False
        self._conf_lock = threading.RLock()
        self._config_source = config_source
        # `silent` outlives `config_from_object`: the import happens later, in
        # `_load_config`, and after a reduction (upstream 2c4d47da0).
        self._config_source_silent = config_source_silent
        self._pending_defaults = deque()
        self._pending_periodic_tasks = deque()

        self.finalized = False
        self._finalize_mutex = threading.RLock()
        self._pending = deque()
        self._duplicate_task_names_warned = set()
        self._tasks = tasks
        if not isinstance(self._tasks, TaskRegistry):
            self._tasks = self.registry_cls(self._tasks or {})

        # If the class defines a custom __reduce_args__ we need to use
        # the old way of pickling apps: pickling a list of
        # args instead of the new way that pickles a dict of keywords.
        self._using_v1_reduce = app_has_custom(self, "__reduce_args__")

        # these options are moved to the config to
        # simplify pickling of the app object.
        self._preconf = changes or {}
        self._preconf_set_by_auto = set()
        self.__autoset("broker_url", broker)
        self.__autoset("result_backend", backend)
        self.__autoset("include", include)

        for key, value in kwargs.items():
            self.__autoset(key, value)

        self._conf = Settings(
            PendingConfiguration(self._preconf, self._finalize_pending_conf),
            prefix=self.namespace,
            keys=(_old_key_to_new, _new_key_to_old),
        )

        # - Apply fix-ups.
        self.fixups = set(self.builtin_fixups) if fixups is None else fixups
        # ...store fixup instances in _fixups to keep weakrefs alive.
        self._fixups = [symbol_by_name(fixup)(self) for fixup in self.fixups]

        if self.set_as_current:
            self.set_current()

        # Signals
        if self.on_configure is None:
            # used to be a method pre 4.0
            self.on_configure = Signal(name="app.on_configure")
        self.on_after_configure = Signal(
            name="app.on_after_configure",
            providing_args={"source"},
        )
        self.on_after_finalize = Signal(name="app.on_after_finalize")

        # Boolean signalling, whether fast_trace_task are enabled.
        # this attribute is set in celery.worker.trace and checked by celery.worker.request
        self.use_fast_trace_task = False

        self.on_init()
        _register_app(self)

    def _get_default_loader(self):
        # the --loader command-line argument sets the environment variable.
        return os.environ.get("CELERY_LOADER") or self.loader_cls or "celery.loaders.app:AppLoader"

    def on_init(self):
        """Optional callback called at init."""

    def __autoset(self, key, value):
        if value is not None:
            self._preconf[key] = value
            self._preconf_set_by_auto.add(key)

    def set_current(self):
        """Make this the current app for this thread."""
        _set_current_app(self)

    def set_default(self):
        """Make this the default app for all threads."""
        set_default_app(self)

    def close(self):
        """Clean up after the application.

        Only necessary for dynamically created apps, and you should
        probably use the :keyword:`with` statement instead.

        Example:
            >>> with Celery(set_as_current=False) as app:
            ...     with app.connection_for_write() as conn:
            ...         pass
        """
        self._close_async_connections()
        self._close_backend()
        _deregister_app(self)

    def _close_async_connections(self):
        # Closing is a coroutine and has to run on the loop that owns the
        # transport, which is rarely the one `close()` was called from. An
        # unconnected connection has nothing to hand back and is left to the
        # garbage collector.
        running = current_loop()
        for loop, connection in list(self._async_connections.items()):
            if not connection.is_connected or loop.is_closed():
                continue
            closing = connection.close()
            if not inspect.isawaitable(closing):
                # A stand-in transport whose `close()` is synchronous, which
                # calling it has already done.
                continue
            try:
                if loop is running:
                    # Cannot wait for the loop we are standing on.
                    asyncio.ensure_future(closing)
                else:
                    # Waited for rather than fired off: a `close()` still in
                    # flight when the interpreter exits leaves the socket open
                    # and prints "Task was destroyed but it is pending".
                    asyncio.run_coroutine_threadsafe(closing, loop).result(timeout=self.conf.broker_connection_timeout)
            except RuntimeError, TimeoutError:
                # The loop stopped, or the close did not finish in time. There
                # is nothing else this side can do about the socket.
                pass
        self._async_connections.clear()

    def _close_backend(self):
        # Dropped as well: that closes the clients of the Redis backend, and the next use makes a new one.
        backend, self._backend = self._backend, None
        if hasattr(backend, "close"):
            backend.close()

    def start(self, argv=None):
        """Run :program:`celery` using `argv`.

        Uses :data:`sys.argv` if `argv` is not specified.
        """
        from celery.bin.celery import celery

        celery.params[0].default = self

        if argv is None:
            argv = sys.argv

        try:
            celery.main(args=argv, standalone_mode=False)
        except Exit as e:
            return e.exit_code
        finally:
            celery.params[0].default = None

    def worker_main(self, argv=None):
        """Run :program:`celery worker` using `argv`.

        Uses :data:`sys.argv` if `argv` is not specified.
        """
        if argv is None:
            argv = sys.argv

        if "worker" not in argv:
            raise ValueError(
                "The worker sub-command must be specified in argv.\n"
                "Use app.start() to programmatically start other commands."
            )

        self.start(argv=argv)

    def task(self, *args, **opts):
        """Decorator to create a task class out of any callable.

        See :ref:`Task options<task-options>` for a list of the
        arguments that can be passed to this decorator.

        Examples:
            .. code-block:: python

                @app.task
                def refresh_feed(url):
                    store_feed(feedparser.parse(url))

            with setting extra options:

            .. code-block:: python

                @app.task(exchange='feeds')
                def refresh_feed(url):
                    return store_feed(feedparser.parse(url))

        Note:
            App Binding: For custom apps the task decorator will return
            a proxy object, so that the act of creating the task is not
            performed until the task is used or the task registry is accessed.

            If you're depending on binding to be deferred, then you must
            not access any attributes on the returned object until the
            application is fully set up (finalized).
        """

        def inner_create_task_cls(shared=True, filter=None, lazy=True, **opts):
            _filt = filter

            def _create_task_cls(fun):
                if shared:

                    def cons(app):
                        return app._task_from_fun(fun, **opts)

                    cons.__name__ = fun.__name__
                    connect_on_app_finalize(cons)
                if not lazy or self.finalized:
                    ret = self._task_from_fun(fun, **opts)
                else:
                    # return a proxy object that evaluates on first use
                    ret = PromiseProxy(self._task_from_fun, (fun,), opts, __doc__=fun.__doc__)
                    self._pending.append(ret)
                if _filt:
                    return _filt(ret)
                return ret

            return _create_task_cls

        if len(args) == 1:
            if callable(args[0]):
                return inner_create_task_cls(**opts)(*args)
            raise TypeError("argument 1 to @task() must be a callable")
        if args:
            raise TypeError(f"@task() takes exactly 1 argument ({sum([len(args), len(opts)])} given)")
        return inner_create_task_cls(**opts)

    def type_checker(self, fun, bound=False):
        return staticmethod(head_from_fun(fun, bound=bound))

    def _task_from_fun(
        self,
        fun,
        name=None,
        base=None,
        bind=False,
        pydantic: bool = False,
        pydantic_strict: bool = False,
        pydantic_context: dict[str, typing.Any] | None = None,
        pydantic_dump_kwargs: dict[str, typing.Any] | None = None,
        **options,
    ):
        if not self.finalized and not self.autofinalize:
            raise RuntimeError("Contract breach: app not finalized")
        name = name or self.gen_task_name(fun.__name__, fun.__module__)
        base = base or self.Task

        # Kept as passed for the duplicate check: `__wrapped__` reads back
        # as a bound method under `bind` and as the pydantic wrapper.
        decorated_fun = fun
        task = None
        if name not in self._tasks:
            dump_pydantic_arguments = None
            if pydantic is True:
                fun = pydantic_wrapper(self, fun, name, pydantic_strict, pydantic_context, pydantic_dump_kwargs)
                dump_pydantic_arguments = staticmethod(functools.partial(fun.dump_arguments, bound=bind))

            run = fun if bind else staticmethod(fun)
            task = type(
                fun.__name__,
                (base,),
                dict(
                    {
                        "app": self,
                        "name": name,
                        "run": run,
                        "_decorated": True,
                        "_dump_pydantic_arguments": dump_pydantic_arguments,
                        "__doc__": fun.__doc__,
                        "__module__": fun.__module__,
                        "__annotations__": _get_annotations(fun),
                        "__header__": self.type_checker(fun, bound=bind),
                        "__wrapped__": run,
                        "_decorated_fun": staticmethod(decorated_fun),
                    },
                    **options,
                ),
            )()
            # for some reason __qualname__ cannot be set in type()
            # so we have to set it here.
            try:
                task.__qualname__ = fun.__qualname__
            except AttributeError:
                pass
            task.bind(self)  # connects task to this app
            add_autoretry_behaviour(task, **options)
            # Last, as another thread may use it from here on, or be about to
            # register the same function: the first one counts for both.
            self._tasks.setdefault(name, task)
        registered = self._tasks[name]
        if registered is not task:
            # A task registered by class has no function to compare against.
            existing_fun = getattr(registered, "_decorated_fun", None)
            if existing_fun is not None and existing_fun is not decorated_fun:
                self._warn_duplicate_task_name(
                    name,
                    registered,
                    decorated_fun,
                    "The new callable was not registered; calls under this name reach the callable registered first.",
                )
        return registered

    def register_task(self, task, **options):
        """Utility for registering a task-based class.

        Note:
            This is here for compatibility with old Celery 1.0
            style task classes, you should not need to use this for
            new projects.
        """
        task = (inspect.isclass(task) and task()) or task
        if not task.name:
            task_cls = type(task)
            task.name = self.gen_task_name(task_cls.__name__, task_cls.__module__)
        existing = self.tasks.get(task.name)
        # Registering the same class again makes a new instance, not a clash.
        if existing is not None and _task_callable(existing) is not _task_callable(task):
            self._warn_duplicate_task_name(
                task.name,
                existing,
                _task_callable(task),
                "The new callable replaced the existing one; calls under this name now reach the new callable.",
            )
        add_autoretry_behaviour(task, **options)
        self.tasks[task.name] = task
        task._app = self
        task.bind(self)
        return task

    def _warn_duplicate_task_name(self, name, existing, new, consequence):
        # Apps sharing a registry through `Celery(tasks=...)` each make the
        # built-in tasks afresh, so only this app's own tasks count (unlike upstream).
        if existing._app is not self:
            return
        # One warning per name, however often the clash recurs; two threads
        # racing on the check can at worst both warn.
        if name in self._duplicate_task_names_warned:
            return
        self._duplicate_task_names_warned.add(name)
        warnings.warn(
            DuplicateTaskNameWarning(
                W_DUPLICATE_TASK_NAME.format(name, qualname(_task_callable(existing)), qualname(new), consequence)
            ),
            skip_file_prefixes=_CELERY_SOURCE_PREFIXES,
        )

    def gen_task_name(self, name, module):
        return gen_task_name(self, name, module)

    def finalize(self, auto=False):
        """Finalize the app.

        This loads built-in tasks, evaluates pending task decorators,
        reads configuration, etc.
        """
        if not self.finalized:
            # Load the configuration outside the mutex: its receivers may finalize the app too.
            self.conf.get("timezone")
        with self._finalize_mutex:
            if not self.finalized:
                if auto and not self.autofinalize:
                    raise RuntimeError("Contract breach: app not finalized")
                self.finalized = True
                _announce_app_finalized(self)

                pending = self._pending
                while pending:
                    maybe_evaluate(pending.popleft())

                for task in list(self._tasks.values()):
                    task.bind(self)

                self.on_after_finalize.send(sender=self)

    def add_defaults(self, fun):
        """Add default configuration from dict ``d``.

        If the argument is a callable function then it will be regarded
        as a promise, and it won't be loaded until the configuration is
        actually needed.

        This method can be compared to:

        .. code-block:: pycon

            >>> celery.conf.update(d)

        with a difference that 1) no copy will be made and 2) the dict will
        not be transferred when the worker spawns child processes, so
        it's important that the same configuration happens at import time
        when pickle restores the object on the other side.
        """
        if not callable(fun):
            d, fun = fun, lambda: d
        if self.configured:
            return self._conf.add_defaults(fun())
        self._pending_defaults.append(fun)

    def config_from_object(self, obj, silent=False, force=False, namespace=None):
        """Read configuration from object.

        Object is either an actual object or the name of a module to import.

        Example:
            >>> celery.config_from_object('myapp.celeryconfig')

            >>> from myapp import celeryconfig
            >>> celery.config_from_object(celeryconfig)

        Arguments:
            silent (bool): If true then import errors will be ignored.
            force (bool): Force reading configuration immediately.
                By default the configuration will be read only when required.
        """
        self._config_source = obj
        self._config_source_silent = silent
        self.namespace = namespace or self.namespace
        if force or self.configured:
            if self.loader.config_from_object(obj, silent=silent):
                # Not before the load: a silent failure leaves `configured` set,
                # and `add_defaults` and the rest read `_conf` (upstream 1a3ea2eb8).
                self._conf_loaded = False
                self._conf = None
                return self.conf

    def config_from_envvar(self, variable_name, silent=False, force=False):
        """Read configuration from environment variable.

        The value of the environment variable must be the name
        of a module to import.

        Example:
            >>> os.environ['CELERY_CONFIG_MODULE'] = 'myapp.celeryconfig'
            >>> celery.config_from_envvar('CELERY_CONFIG_MODULE')
        """
        module_name = os.environ.get(variable_name)
        if not module_name:
            if silent:
                return False
            raise ImproperlyConfigured(ERR_ENVVAR_NOT_SET.strip().format(variable_name))
        return self.config_from_object(module_name, silent=silent, force=force)

    def config_from_cmdline(self, argv, namespace="celery"):
        self._conf.update(self.loader.cmdline_config_parser(argv, namespace))

    def setup_security(self, **kwargs):
        """Setup the message-signing serializer (not available in celery-asyncio)."""
        raise NotImplementedError("Message signing security is not available in celery-asyncio.")

    def autodiscover_tasks(self, packages=None, related_name="tasks", force=False):
        """Auto-discover task modules.

        Searches a list of packages for a "tasks.py" module (or use
        related_name argument).

        If the name is empty, this will be delegated to fix-ups (e.g., Django).

        For example if you have a directory layout like this:

        .. code-block:: text

            foo/__init__.py
               tasks.py
               models.py

            bar/__init__.py
                tasks.py
                models.py

            baz/__init__.py
                models.py

        Then calling ``app.autodiscover_tasks(['foo', 'bar', 'baz'])`` will
        result in the modules ``foo.tasks`` and ``bar.tasks`` being imported.

        Arguments:
            packages (List[str]): List of packages to search.
                This argument may also be a callable, in which case the
                value returned is used (for lazy evaluation).
            related_name (Optional[str]): The name of the module to find.  Defaults
                to "tasks": meaning "look for 'module.tasks' for every
                module in ``packages``.".  If ``None`` will only try to import
                the package, i.e. "look for 'module'".
            force (bool): By default this call is lazy so that the actual
                auto-discovery won't happen until an application imports
                the default modules.  Forcing will cause the auto-discovery
                to happen immediately.
        """
        if force:
            return self._autodiscover_tasks(packages, related_name)
        signals.import_modules.connect(
            starpromise(
                self._autodiscover_tasks,
                packages,
                related_name,
            ),
            weak=False,
            sender=self,
        )

    def _autodiscover_tasks(self, packages, related_name, **kwargs):
        if packages:
            return self._autodiscover_tasks_from_names(packages, related_name)
        return self._autodiscover_tasks_from_fixups(related_name)

    def _autodiscover_tasks_from_names(self, packages, related_name):
        # packages argument can be lazy
        return self.loader.autodiscover_tasks(
            packages() if callable(packages) else packages,
            related_name,
        )

    def _autodiscover_tasks_from_fixups(self, related_name):
        return self._autodiscover_tasks_from_names(
            [
                pkg
                for fixup in self._fixups
                if hasattr(fixup, "autodiscover_tasks")
                for pkg in fixup.autodiscover_tasks()
            ],
            related_name=related_name,
        )

    def _prepare_task_message(
        self,
        name,
        args=None,
        kwargs=None,
        countdown=None,
        eta=None,
        task_id=None,
        producer=None,
        connection=None,
        router=None,
        result_cls=None,
        expires=_OMITTED,
        publisher=None,
        link=None,
        link_error=None,
        add_to_parent=True,
        group_id=None,
        group_index=None,
        retries=0,
        chord=None,
        reply_to=None,
        time_limit=_OMITTED,
        soft_time_limit=_OMITTED,
        root_id=None,
        parent_id=None,
        route_name=None,
        shadow=None,
        chain=None,
        task_type=None,
        replaced_task_nesting=0,
        **options,
    ):
        """Prepare task message for sending.

        This method handles all message preparation logic without performing
        any I/O. It is shared by both sync and async send_task implementations.

        Returns:
            tuple: (message, options, task_id, ignore_result, producer, result_cls)
                   containing all prepared data needed for sending.
        """
        amqp = self.amqp
        task_id = task_id or uuid()
        producer = producer or publisher  # XXX compat
        router = router or amqp.router
        conf = self.conf
        if conf.task_always_eager:  # pragma: no cover
            warnings.warn(
                AlwaysEagerIgnored(
                    "task_always_eager has no effect on send_task",
                ),
                stacklevel=2,
            )

        # A plain `send_task("name")` used to ignore the task's own serializer,
        # queue and compression, which only took effect through `apply_async`
        # (upstream fbd01579c). `self._tasks` rather than `self.tasks`, so that
        # sending to an unknown name does not finalize the app.
        if task_type is None:
            task_type = self._tasks.get(name)
            if task_type is not None:
                # A bound method, so an unbound one from a class left in the
                # registry is left alone rather than called and crashed on.
                get_exec_options = getattr(task_type, "_get_exec_options", None)
                if inspect.ismethod(get_exec_options):
                    # `is not None`, so that a task-level option that happens
                    # to be unset does not downgrade an app-level default.
                    defaults = {k: v for k, v in get_exec_options().items() if v is not None}
                    options = dict(defaults, **options)

        time_limit = _resolve_exec_option(time_limit, options, "time_limit")
        soft_time_limit = _resolve_exec_option(soft_time_limit, options, "soft_time_limit")
        expires = _resolve_exec_option(expires, options, "expires")

        ignore_result = options.pop("ignore_result", None)
        options = router.route(options, route_name or name, args, kwargs, task_type)

        if expires is not None:
            if isinstance(expires, datetime):
                expires_s = subtract_datetimes(expires, self.now()).total_seconds()
            elif isinstance(expires, str):
                expires_s = subtract_datetimes(isoparse(expires), self.now()).total_seconds()
            else:
                expires_s = expires

            if expires_s < 0:
                logger.warning(
                    f"{task_id} has an expiration date in the past ({-expires_s}s ago).\n"
                    "We assume this is intended and so we have set the "
                    "expiration date to 0 instead.\n"
                    "According to RabbitMQ's documentation:\n"
                    '"Setting the TTL to 0 causes messages to be expired upon '
                    "reaching a queue unless they can be delivered to a "
                    'consumer immediately."\n'
                    "If this was unintended, please check the code which "
                    "published this task."
                )
                expires_s = 0

            options["expiration"] = expires_s

        if not root_id or not parent_id:
            parent = self.current_worker_task
            if parent:
                if not root_id:
                    root_id = parent.request.root_id or parent.request.id
                if not parent_id:
                    parent_id = parent.request.id

                if conf.task_inherit_parent_priority:
                    options.setdefault("priority", parent.request.delivery_info.get("priority"))

        # A registered task brings the default with it, see `Task.from_config`.
        if task_type is None and options.get("priority") is None and conf.task_default_priority is not None:
            options["priority"] = conf.task_default_priority

        # alias for 'task_as_v2'
        message = amqp.create_task_message(
            task_id,
            name,
            args,
            kwargs,
            countdown,
            eta,
            group_id,
            group_index,
            expires,
            retries,
            chord,
            maybe_list(link),
            maybe_list(link_error),
            reply_to or self.thread_oid,
            time_limit,
            soft_time_limit,
            self.conf.task_send_sent_event,
            root_id,
            parent_id,
            shadow,
            chain,
            ignore_result=ignore_result,
            replaced_task_nesting=replaced_task_nesting,
            **options,
        )

        stamped_headers = options.pop("stamped_headers", [])
        for stamp in stamped_headers:
            options.pop(stamp)

        if connection:
            producer = amqp.Producer(connection, auto_declare=False)

        return message, options, task_id, ignore_result, producer, result_cls, add_to_parent

    async def _asend_task_message(
        self, name, message, task_id, ignore_result, producer=None, connection=None, **options
    ):
        """Send the prepared task message to the broker.

        Arguments:
            name: Task name.
            message: Prepared message from _prepare_task_message.
            task_id: Task ID.
            ignore_result: Whether to ignore the result.
            producer: Producer to publish with, one of this loop's own if None.
            connection: Connection to publish on, when there is no producer.
            **options: Additional options for asend_task_message.
        """

        async def publish(producer):
            await self.amqp.asend_task_message(producer, name, message, **options)

        await self._publish_with(publish, task_id, ignore_result, producer, connection)

    async def _publish_with(self, publish, task_id, ignore_result, producer, connection):
        """Call `publish` with `producer`, or else with one on `connection` or on this loop's own."""
        if producer is not None:
            # Entered by whoever opened it, and theirs to close.
            context = nullcontext(producer)
        else:
            # Connected by the publish, so the task's retry policy covers the connect.
            context = (connection or self.async_connection).Producer()

        async with context as producer:
            with producer.connection._reraise_as_library_errors():
                if not ignore_result:
                    self.backend.on_task_call(producer, task_id)
                await publish(producer)

    def _send_task_message(self, producer, name, message, task_id, ignore_result, connection=None, **options):
        """Send the prepared task message to the broker (sync wrapper).

        Arguments:
            producer: Producer to publish with, one of this loop's own if None.
            name: Task name.
            message: Prepared message from _prepare_task_message.
            task_id: Task ID.
            ignore_result: Whether to ignore the result.
            connection: Connection to publish on, when there is no producer.
            **options: Additional options for asend_task_message.
        """
        # On the process-wide background loop rather than `async_to_sync`,
        # which would build a throwaway loop per call and so a throwaway
        # broker connection with it. See `celery.utils.eventloop`.
        runner = default_loop_runner()
        # Before the first signal: its receivers may already act on a task that is never sent.
        runner.refuse_in_running_loop()
        # The receivers of both signals run here, in the caller's thread, where
        # its database transaction, its thread locals and a nested delay() work.
        publish, published = self.amqp.prepare_publish(name, message, **options)
        coro = self._publish_with(publish, task_id, ignore_result, producer, connection)
        loop = _asend_task_loop.get()
        if loop is not None and loop.is_running():
            # The producer or the connection given to asend_task() only works on its loop.
            asyncio.run_coroutine_threadsafe(coro, loop).result()
        elif (timeout := publish_timeout.get()) is None:
            runner.run(coro)
        else:
            self._run_publish(coro, runner.loop, timeout, published)
        published()

    def _run_publish(self, publish, loop, timeout, published):
        """Run `publish` on `loop`, waiting for its end for at most `timeout` seconds."""
        future = asyncio.run_coroutine_threadsafe(publish, loop)
        concurrent.futures.wait([future], timeout)
        if future.done():
            return future.result()
        reason = f"no answer within {timeout} seconds"
        connection = self._async_connections.get(loop)
        if connection is not None and getattr(connection.transport, "has_heartbeat", False):
            # During a memory or disk alarm RabbitMQ reads nothing, and delivers all that was sent when
            # the alarm ends. So sending it again would run the task once per attempt.
            self._pending_publishes.add(future)
            future.add_done_callback(self._pending_publishes.discard)
            raise PublishPending(f"{reason}, the message is still on its way", future, published)
        future.cancel()
        self._abandon_async_connection(loop)
        raise TimeoutError(reason)

    def send_task(
        self,
        name,
        args=None,
        kwargs=None,
        countdown=None,
        eta=None,
        task_id=None,
        producer=None,
        connection=None,
        router=None,
        result_cls=None,
        expires=_OMITTED,
        publisher=None,
        link=None,
        link_error=None,
        add_to_parent=True,
        group_id=None,
        group_index=None,
        retries=0,
        chord=None,
        reply_to=None,
        time_limit=_OMITTED,
        soft_time_limit=_OMITTED,
        root_id=None,
        parent_id=None,
        route_name=None,
        shadow=None,
        chain=None,
        task_type=None,
        replaced_task_nesting=0,
        **options,
    ):
        """Send task by name.

        Supports the same arguments as :meth:`@-Task.apply_async`.

        Arguments:
            name (str): Name of task to call (e.g., `"tasks.add"`).
            result_cls (AsyncResult): Specify custom result class.
        """
        message, options, task_id, ignore_result, producer, result_cls, add_to_parent = self._prepare_task_message(
            name,
            args=args,
            kwargs=kwargs,
            countdown=countdown,
            eta=eta,
            task_id=task_id,
            producer=producer,
            connection=connection,
            router=router,
            result_cls=result_cls,
            expires=expires,
            publisher=publisher,
            link=link,
            link_error=link_error,
            add_to_parent=add_to_parent,
            group_id=group_id,
            group_index=group_index,
            retries=retries,
            chord=chord,
            reply_to=reply_to,
            time_limit=time_limit,
            soft_time_limit=soft_time_limit,
            root_id=root_id,
            parent_id=parent_id,
            route_name=route_name,
            shadow=shadow,
            chain=chain,
            task_type=task_type,
            replaced_task_nesting=replaced_task_nesting,
            **options,
        )

        # Send message (I/O)
        self._send_task_message(producer, name, message, task_id, ignore_result, connection=connection, **options)

        result = (result_cls or self.AsyncResult)(task_id)
        result.ignored = ignore_result

        if add_to_parent:
            parent = self.current_worker_task
            if parent:
                parent.add_trail(result)
        return result

    async def asend_task(
        self,
        name,
        args=None,
        kwargs=None,
        countdown=None,
        eta=None,
        task_id=None,
        producer=None,
        connection=None,
        router=None,
        result_cls=None,
        expires=_OMITTED,
        publisher=None,
        link=None,
        link_error=None,
        add_to_parent=True,
        group_id=None,
        group_index=None,
        retries=0,
        chord=None,
        reply_to=None,
        time_limit=_OMITTED,
        soft_time_limit=_OMITTED,
        root_id=None,
        parent_id=None,
        route_name=None,
        shadow=None,
        chain=None,
        task_type=None,
        replaced_task_nesting=0,
        **options,
    ):
        """Async version of :meth:`send_task`.

        Send task by name using native asyncio.

        This method shares message preparation logic with :meth:`send_task`,
        but uses native kombu async methods for I/O operations.

        Arguments and return value are the same as :meth:`send_task`.
        """
        message, options, task_id, ignore_result, producer, result_cls, add_to_parent = self._prepare_task_message(
            name,
            args=args,
            kwargs=kwargs,
            countdown=countdown,
            eta=eta,
            task_id=task_id,
            producer=producer,
            connection=connection,
            router=router,
            result_cls=result_cls,
            expires=expires,
            publisher=publisher,
            link=link,
            link_error=link_error,
            add_to_parent=add_to_parent,
            group_id=group_id,
            group_index=group_index,
            retries=retries,
            chord=chord,
            reply_to=reply_to,
            time_limit=time_limit,
            soft_time_limit=soft_time_limit,
            root_id=root_id,
            parent_id=parent_id,
            route_name=route_name,
            shadow=shadow,
            chain=chain,
            task_type=task_type,
            replaced_task_nesting=replaced_task_nesting,
            **options,
        )

        # Send message (I/O) - native async
        await self._asend_task_message(
            name, message, task_id, ignore_result, producer=producer, connection=connection, **options
        )

        result = (result_cls or self.AsyncResult)(task_id)
        result.ignored = ignore_result

        if add_to_parent:
            parent = self.current_worker_task
            if parent:
                parent.add_trail(result)
        return result

    def connection_for_read(self, url=None, transport_options=None, heartbeat=None):
        """Establish connection used for consuming.

        See Also:
            :meth:`connection` for the arguments.
        """
        return self._connection(url or self.conf.broker_read_url, transport_options, heartbeat)

    def connection_for_write(self, url=None, transport_options=None, heartbeat=None):
        """Establish connection used for producing.

        See Also:
            :meth:`connection` for the arguments.
        """
        return self._connection(url or self.conf.broker_write_url, transport_options, heartbeat)

    def connection(self, hostname=None, transport_options=None, heartbeat=None):
        """Establish a connection to the message broker.

        Please use :meth:`connection_for_read` and
        :meth:`connection_for_write` instead, to convey the intent
        of use for this connection.

        Arguments:
            hostname (str | List[str]): Broker URL, defaults to :setting:`broker_write_url`.
                Credentials, virtual host and port are part of it. Several URLs
                are for failover, see :setting:`broker_failover_strategy`.
            transport_options (Dict): Transport specific options, merged over
                :setting:`broker_transport_options`.
            heartbeat (int): Heartbeat interval in seconds (AMQP only), 0 for
                none, defaults to :setting:`broker_heartbeat`. One in the URL
                (`?heartbeat=20`) counts instead.

        Returns:
            kombu.Connection: the connection, not yet connected. To check the
                broker, use it in a `with` statement, or await its
                `ensure_connection(max_retries=...)`: both raise
                :exc:`kombu.exceptions.OperationalError` if there is no answer.
        """
        return self.connection_for_write(
            hostname or self.conf.broker_write_url,
            transport_options=transport_options,
            heartbeat=heartbeat,
        )

    def _connection(self, url, transport_options=None, heartbeat=None):
        conf = self.conf
        urls = split_urls(url)
        if not urls:
            raise ImproperlyConfigured(ERR_NO_BROKER_URL)
        completed = [complete_broker_url(url, conf) for url in urls]
        urls = [url for url, _ in completed]
        # The TLS options are the same for each: the URLs share a transport.
        options = {**completed[0][1], **(conf.broker_transport_options or {}), **(transport_options or {})}
        if heartbeat is None:
            heartbeat = conf.broker_heartbeat
        if heartbeat is not None and urlparse(urls[0]).scheme in ("amqp", "amqps"):
            # AMQP only. Redis passes unknown options to its client.
            options.setdefault("heartbeat", heartbeat)
        return self.amqp.Connection(
            hostname=urls,
            transport_options=options,
            connect_timeout=conf.broker_connection_timeout,
            failover_strategy=conf.broker_failover_strategy or "round-robin",
        )

    broker_connection = connection

    def prepare_config(self, c):
        """Prepare configuration before it is merged with the defaults."""
        return find_deprecated_settings(c)

    def now(self):
        """Return the current time and date as a datetime."""
        now_in_utc = to_utc(datetime.now(UTC))
        return now_in_utc.astimezone(self.timezone)

    def select_queues(self, queues=None):
        """Select subset of queues.

        Arguments:
            queues (Sequence[str]): a list of queue names to keep.
        """
        return self.amqp.queues.select(queues)

    def either(self, default_key, *defaults):
        """Get key from configuration or use default values.

        Fallback to the value of a configuration key if none of the
        `*values` are true.
        """
        return first(
            None,
            [
                first(None, defaults),
                starpromise(self.conf.get, default_key),
            ],
        )

    def bugreport(self):
        """Return information useful in bug reports."""
        return bugreport(self)

    def _get_backend(self):
        # From conf, which knows the namespace and later changes; the loader does not.
        overrides = self.conf.get("override_backends")
        if overrides is not None:
            self.loader.override_backends = overrides
        backend, url = backends.by_url(self.backend_cls or self.conf.result_backend, self.loader)
        return backend(app=self, url=url)

    def _finalize_pending_conf(self):
        """Get config value by key and finalize loading the configuration.

        Note:
            This is used by PendingConfiguration:
                as soon as you access a key the configuration is read.
        """
        try:
            return self._load_config()
        except AttributeError as err:
            # AttributeError is not propagated, it is "handled" by
            # PendingConfiguration parent class. This causes
            # confusing RecursionError.
            raise ModuleNotFoundError(*err.args) from err

    def _load_config(self):
        """Load the configuration, unless it is loaded, and return it."""
        if not self._conf_loaded:
            with self._conf_lock:
                loaded_by_another_thread = self._conf_loaded
                if not loaded_by_another_thread:
                    self._load_config_once()
                    self._conf_loaded = True
            # Not under the lock: a receiver that sends a task waits for the event
            # loop's thread, which reads the configuration too.
            if not loaded_by_another_thread:
                self.on_after_configure.send(sender=self, source=self._conf)
                # Last, as a warning can be an error.
                warn_removed_settings(self._conf)
        return self._conf

    def _load_config_once(self):
        if isinstance(self.on_configure, Signal):
            self.on_configure.send(sender=self)
        else:
            # used to be a method pre 4.0
            self.on_configure()
        if self._config_source:
            self.loader.config_from_object(self._config_source, silent=self._config_source_silent)
        self.configured = True
        settings = detect_settings(
            self.prepare_config(self.loader.conf),
            self._preconf,
            ignore_keys=self._preconf_set_by_auto,
            prefix=self.namespace,
        )
        if self._conf is not None:
            # replace in place, as someone may have referenced app.conf,
            # done some changes, accessed a key, and then try to make more
            # changes to the reference and not the finalized value.
            self._conf.swap_with(settings)
        else:
            self._conf = settings

        # load lazy config dict initializers.
        pending_def = self._pending_defaults
        while pending_def:
            self._conf.add_defaults(maybe_evaluate(pending_def.popleft()()))

        # load lazy periodic tasks
        pending_beat = self._pending_periodic_tasks
        while pending_beat:
            periodic_task_args, periodic_task_kwargs = pending_beat.popleft()
            self._add_periodic_task(*periodic_task_args, **periodic_task_kwargs)

    def signature(self, *args, **kwargs):
        """Return a new :class:`~celery.Signature` bound to this app."""
        kwargs["app"] = self
        return self._canvas.signature(*args, **kwargs)

    def add_periodic_task(self, schedule, sig, args=(), kwargs=(), name=None, **opts):
        """
        Add a periodic task to beat schedule.

        Celery beat store tasks based on `sig` or `name` if provided. Adding the
        same signature twice make the second task override the first one. To
        avoid the override, use distinct `name` for them.
        """
        key, entry = self._sig_to_periodic_task_entry(schedule, sig, args, kwargs, name, **opts)
        if self.configured:
            self._add_periodic_task(key, entry, name=name)
        else:
            self._pending_periodic_tasks.append([(key, entry), {"name": name}])
        return key

    def _sig_to_periodic_task_entry(self, schedule, sig, args=(), kwargs=None, name=None, **opts):
        kwargs = {} if not kwargs else kwargs
        sig = (
            sig.clone(args, kwargs)
            if isinstance(sig, abstract.CallableSignature)
            else self.signature(sig.name, args, kwargs)
        )
        return name or repr(sig), {
            "schedule": schedule,
            "task": sig.name,
            "args": sig.args,
            "kwargs": sig.kwargs,
            "options": dict(sig.options, **opts),
        }

    def _add_periodic_task(self, key, entry, name=None):
        if name is None and key in self._conf.beat_schedule:
            logger.warning(
                f"Periodic task key='{key}' shadowed a previous unnamed periodic task."
                " Pass a name kwarg to add_periodic_task to silence this warning."
            )

        self._conf.beat_schedule[key] = entry

    def create_task_cls(self):
        """Create a base task class bound to this app."""
        return self.subclass_with_self(
            self.task_cls,
            name="Task",
            attribute="_app",
            keep_reduce=True,
            abstract=True,
        )

    def subclass_with_self(self, Class, name=None, attribute="app", reverse=None, keep_reduce=False, **kw):
        """Subclass an app-compatible class.

        App-compatible means that the class has a class attribute that
        provides the default app it should use, for example:
        ``class Foo: app = None``.

        Arguments:
            Class (type): The app-compatible class to subclass.
            name (str): Custom name for the target class.
            attribute (str): Name of the attribute holding the app,
                Default is 'app'.
            reverse (str): Reverse path to this object used for pickling
                purposes. For example, to get ``app.AsyncResult``,
                use ``"AsyncResult"``.
            keep_reduce (bool): If enabled a custom ``__reduce__``
                implementation won't be provided.
        """
        Class = symbol_by_name(Class)
        reverse = reverse or Class.__name__

        def __reduce__(self):
            return _unpickle_appattr, (reverse, self.__reduce_args__())

        attrs = dict({attribute: self}, __module__=Class.__module__, __doc__=Class.__doc__, **kw)
        if not keep_reduce:
            attrs["__reduce__"] = __reduce__

        return type(name or Class.__name__, (Class,), attrs)

    __class_getitem__ = classmethod(_types.GenericAlias)  # type: ignore[var-annotated]

    def _rgetattr(self, path):
        return attrgetter(path)(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def __repr__(self):
        return f"<{type(self).__name__} {appstr(self)}>"

    def __reduce__(self):
        if self._using_v1_reduce:
            return self.__reduce_v1__()
        return (_unpickle_app_v2, (self.__class__, self.__reduce_keys__()))

    def __reduce_v1__(self):
        # Reduce only pickles the configuration changes,
        # so the default configuration doesn't have to be passed
        # between processes.
        return (
            _unpickle_app,
            (self.__class__, self.Pickler) + self.__reduce_args__(),
        )

    def __reduce_keys__(self):
        """Keyword arguments used to reconstruct the object when unpickling."""
        return {
            "main": self.main,
            "changes": self._conf.changes if self.configured else self._preconf,
            "loader": self.loader_cls,
            "backend": self.backend_cls,
            "amqp": self.amqp_cls,
            "events": self.events_cls,
            "log": self.log_cls,
            "control": self.control_cls,
            "fixups": self.fixups,
            "config_source": self._config_source,
            "config_source_silent": self._config_source_silent,
            "task_cls": self.task_cls,
            "namespace": self.namespace,
        }

    def __reduce_args__(self):
        """Deprecated method, please use :meth:`__reduce_keys__` instead."""
        return (
            self.main,
            self._conf.changes if self.configured else {},
            self.loader_cls,
            self.backend_cls,
            self.amqp_cls,
            self.events_cls,
            self.log_cls,
            self.control_cls,
            False,
            self._config_source,
            self._config_source_silent,
        )

    @cached_property
    def Worker(self):
        """Worker application.

        See Also:
            :class:`~@Worker`.
        """
        return self.subclass_with_self("celery.apps.worker:Worker")

    @cached_property
    def WorkController(self, **kwargs):
        """Embeddable worker.

        See Also:
            :class:`~@WorkController`.
        """
        return self.subclass_with_self("celery.worker:WorkController")

    @cached_property
    def Beat(self, **kwargs):
        """:program:`celery beat` scheduler application.

        See Also:
            :class:`~@Beat`.
        """
        return self.subclass_with_self("celery.apps.beat:Beat")

    @cached_property
    def Task(self):
        """Base task class for this app."""
        return self.create_task_cls()

    @cached_property
    def annotations(self):
        return prepare_annotations(self.conf.task_annotations)

    @cached_property
    def AsyncResult(self):
        """Create new result instance.

        See Also:
            :class:`celery.result.AsyncResult`.
        """
        return self.subclass_with_self("celery.result:AsyncResult")

    @cached_property
    def ResultSet(self):
        return self.subclass_with_self("celery.result:ResultSet")

    @cached_property
    def GroupResult(self):
        """Create new group result instance.

        See Also:
            :class:`celery.result.GroupResult`.
        """
        return self.subclass_with_self("celery.result:GroupResult")

    @property
    def async_connection(self):
        """The app's broker connection for the loop this runs on."""
        # A connection's transport is bound to the loop that opened it, so
        # "shared" can only ever mean shared per loop. Off a loop entirely,
        # the answer is the one belonging to the loop sync sends run on:
        # `send_task` reads this and then publishes there.
        loop = current_loop() or default_loop_runner().loop
        connection = self._async_connections.get(loop)
        if connection is None:
            with self._async_connections_lock:
                connection = self._async_connections.get(loop)
                if connection is None:
                    drop_closed_loops(self._async_connections)
                    drop_closed_loops(self._async_connection_guards)
                    connection = self._async_connections[loop] = self.connection_for_write()
                    if loop is current_loop():
                        # The background loop is closed by its own runner.
                        self._close_with_loop(loop, connection)
        return connection

    def _close_with_loop(self, loop, connection):
        """Close `connection` when `loop` shuts down."""

        async def close():
            if self._async_connections.get(loop) is connection:
                del self._async_connections[loop]
                del self._async_connection_guards[loop]
            await connection.close()

        self._async_connection_guards[loop] = close_with_loop(loop, close)

    def _abandon_async_connection(self, loop):
        """Give up the connection of `loop`, whose broker does not answer.

        It may still deliver what was sent over it, so sending more there would
        send the same message once per attempt.
        """
        connection = self._async_connections.pop(loop, None)
        if connection is not None:
            # Not waited for: over AMQP it ends when the broker answers again or the heartbeat fails.
            asyncio.run_coroutine_threadsafe(connection.close(), loop)
        for future in list(self._pending_publishes):
            # Its retry would open the connection again.
            future.cancel()

    async def ensure_async_connection(self):
        """Return this loop's broker connection, connected."""
        conn = self.async_connection
        if not conn.is_connected:
            await conn.connect()
        return conn

    @property
    def current_task(self):
        """Instance of task being executed, or :const:`None`."""
        return _task_stack.top

    @property
    def current_worker_task(self):
        """The task currently being executed by a worker or :const:`None`.

        Differs from :data:`current_task` in that it's not affected
        by tasks calling other tasks directly, or eagerly.
        """
        return get_current_worker_task()

    @cached_property
    def oid(self):
        """Universally unique identifier for this app."""
        # since 4.0: thread.get_ident() is not included when
        # generating the process id.  This is due to how the RPC
        # backend now dedicates a single thread to receive results,
        # which would not work if each thread has a separate id.
        return oid_from(self, threads=False)

    @property
    def thread_oid(self):
        """Per-thread unique identifier for this app."""
        try:
            return self._local.oid
        except AttributeError:
            self._local.oid = new_oid = oid_from(self, threads=True)
            return new_oid

    @cached_property
    def amqp(self):
        """AMQP related functionality: :class:`~@amqp`."""
        return instantiate(self.amqp_cls, app=self)

    @property
    def _backend(self):
        """A reference to the backend object

        Uses self._backend_cache if it is thread safe.
        Otherwise, use self._local
        """
        if self._backend_cache is not None:
            return self._backend_cache
        return getattr(self._local, "backend", None)

    @_backend.setter
    def _backend(self, backend):
        """Set the backend object on the app"""
        if backend is None:
            # Forget it, so that the next use builds a new one.
            self._backend_cache = self._local.backend = None
        elif backend.thread_safe:
            self._backend_cache = backend
        else:
            self._local.backend = backend

    @property
    def backend(self):
        """Current backend instance."""
        if self._backend is None:
            backend = self._get_backend()
            with self._conf_lock:
                if self._backend is None:
                    self._backend = backend
        return self._backend

    @property
    def conf(self):
        """Current configuration."""
        if not self._conf_loaded:
            with self._conf_lock:  # another thread may be in the middle of loading it
                missing = self._conf is None
            if missing:
                self._load_config()
        return self._conf

    @conf.setter
    def conf(self, d):
        self._conf = d
        self._conf_loaded = True

    @cached_property
    def control(self):
        """Remote control: :class:`~@control`."""
        return instantiate(self.control_cls, app=self)

    @cached_property
    def events(self):
        """Consuming and sending events: :class:`~@events`."""
        return instantiate(self.events_cls, app=self)

    @cached_property
    def loader(self):
        """Current loader instance."""
        return get_loader_cls(self.loader_cls)(app=self)

    @cached_property
    def log(self):
        """Logging: :class:`~@log`."""
        return instantiate(self.log_cls, app=self)

    @cached_property
    def _canvas(self):
        from celery import canvas

        return canvas

    @cached_property
    def tasks(self):
        """Task registry.

        Warning:
            Accessing this attribute will also auto-finalize the app.
        """
        self.finalize(auto=True)
        return self._tasks

    def uses_utc_timezone(self):
        """Check if the application uses the UTC timezone."""
        return self.timezone == timezone.utc

    @cached_property
    def timezone(self):
        """Current timezone for this app.

        This is a cached property taking the time zone from the
        :setting:`timezone` setting.
        """
        conf = self.conf
        if not conf.timezone:
            if conf.enable_utc:
                return timezone.utc
            return timezone.local
        return timezone.get_timezone(conf.timezone)


App = Celery  # XXX compat
