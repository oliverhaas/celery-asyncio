# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Configuration introspection and defaults."""

from collections import deque, namedtuple
from datetime import timedelta

from celery.utils.functional import memoize
from celery.utils.serialization import strtobool

__all__ = ("Option", "NAMESPACES", "flatten", "find")


DEFAULT_POOL = "asyncio"

DEFAULT_ACCEPT_CONTENT = ("json",)
DEFAULT_PROCESS_LOG_FMT = """
    [%(asctime)s: %(levelname)s/%(processName)s] %(message)s
""".strip()
DEFAULT_TASK_LOG_FMT = """[%(asctime)s: %(levelname)s/%(processName)s] \
%(task_name)s[%(task_id)s]: %(message)s"""


OLD_NS = {"celery_{0}"}
OLD_NS_BEAT = {"celerybeat_{0}"}
OLD_NS_WORKER = {"celeryd_{0}"}

searchresult = namedtuple("searchresult", ("namespace", "key", "type"))


def Namespace(__old__=None, **options):
    if __old__ is not None:
        for key, opt in options.items():
            if not opt.old:
                opt.old = {o.format(key) for o in __old__}
    return options


def old_ns(ns):
    return {f"{ns}_{{0}}"}


class Option:
    """Describes a Celery configuration option."""

    alt = None
    deprecate_by = None
    remove_by = None
    old: set[str] = set()
    typemap = {
        "string": str,
        "int": int,
        "float": float,
        "any": lambda v: v,
        "bool": strtobool,
        "dict": dict,
        "tuple": tuple,
    }

    def __init__(self, default=None, *args, **kwargs):
        self.default = default
        self.type = kwargs.get("type") or "string"
        for attr, value in kwargs.items():
            setattr(self, attr, value)

    def to_python(self, value):
        return self.typemap[self.type](value)

    def __repr__(self):
        return f"<Option: type->{self.type} default->{self.default!r}>"


NAMESPACES = Namespace(
    accept_content=Option(DEFAULT_ACCEPT_CONTENT, type="list", old=OLD_NS),
    result_accept_content=Option(None, type="list"),
    enable_utc=Option(True, type="bool"),
    imports=Option((), type="tuple", old=OLD_NS),
    include=Option((), type="tuple", old=OLD_NS),
    timezone=Option(type="string", old=OLD_NS),
    beat=Namespace(
        __old__=OLD_NS_BEAT,
        enable_remote_control=Option(False, type="bool"),
        remote_control_max_tick_age=Option(None, type="float"),
        max_loop_interval=Option(0, type="float"),
        schedule=Option({}, type="dict"),
        scheduler=Option("celery.beat:PersistentScheduler"),
        schedule_filename=Option("celerybeat-schedule"),
        sync_every=Option(0, type="int"),
        cron_starting_deadline=Option(None, type="int"),
    ),
    broker=Namespace(
        url=Option(None, type="string"),
        read_url=Option(None, type="string"),
        write_url=Option(None, type="string"),
        transport=Option(type="string"),
        transport_options=Option({}, type="dict"),
        connection_timeout=Option(4, type="float"),
        connection_retry=Option(True, type="bool"),
        connection_retry_on_startup=Option(None, type="bool"),
        connection_max_retries=Option(100, type="int"),
        channel_error_retry=Option(False, type="bool"),
        heartbeat=Option(120, type="int"),
        heartbeat_checkrate=Option(3.0, type="int"),
        # Parts of the connection that are not in the URL, see `complete_broker_url`.
        use_ssl=Option(False, type="bool"),
        login_method=Option(None, type="string"),
        host=Option(type="string"),
        port=Option(type="int"),
        user=Option(type="string"),
        password=Option(type="string"),
        vhost=Option(type="string"),
    ),
    cache=Namespace(
        __old__=old_ns("celery_cache"),
        backend=Option(),
        backend_options=Option({}, type="dict"),
    ),
    control=Namespace(
        queue_ttl=Option(300.0, type="float"),
        queue_expires=Option(10.0, type="float"),
        # Unset means "exclusive unless durability was asked for". RabbitMQ
        # 4.3.0 refuses transient non-exclusive queues, so the effective
        # default is now True (upstream celery 323f21d3f); the sentinel keeps
        # control_queue_durable=True on its own from tripping the check in
        # Control.__init__.
        queue_exclusive=Option(None, type="bool"),
        queue_durable=Option(False, type="bool"),
        exchange=Option("celery", type="string"),
    ),
    event=Namespace(
        __old__=old_ns("celery_event"),
        queue_expires=Option(60.0, type="float"),
        queue_ttl=Option(5.0, type="float"),
        queue_prefix=Option("celeryev"),
        # See control_queue_exclusive above.
        queue_exclusive=Option(None, type="bool"),
        queue_durable=Option(False, type="bool"),
        serializer=Option("json"),
        exchange=Option("celeryev", type="string"),
    ),
    redis=Namespace(
        __old__=old_ns("celery_redis"),
        backend_credential_provider=Option(type="any"),
        backend_use_ssl=Option(type="dict"),
        client_name=Option(type="string"),
        db=Option(type="int"),
        host=Option(type="string"),
        max_connections=Option(type="int"),
        username=Option(type="string"),
        password=Option(type="string"),
        port=Option(type="int"),
        socket_timeout=Option(120.0, type="float"),
        socket_connect_timeout=Option(None, type="float"),
        retry_on_timeout=Option(False, type="bool"),
        socket_keepalive=Option(False, type="bool"),
    ),
    result=Namespace(
        __old__=old_ns("celery_result"),
        backend=Option(type="string"),
        compression=Option(type="string"),
        cache_max=Option(
            -1,
            type="int",
            old={"celery_max_cached_results"},
        ),
        expires=Option(
            timedelta(days=1),
            type="float",
            old={"celery_task_result_expires"},
        ),
        chord_expires=Option(None, type="float"),
        failure_expires=Option(None, type="float"),
        persistent=Option(None, type="bool"),
        extended=Option(False, type="bool"),
        serializer=Option("json"),
        backend_transport_options=Option({}, type="dict"),
        chord_retry_interval=Option(1.0, type="float"),
        chord_join_timeout=Option(3.0, type="float"),
        backend_max_sleep_between_retries_ms=Option(10000, type="int"),
        backend_max_retries=Option(float("inf"), type="float"),
        backend_base_sleep_between_retries_ms=Option(10, type="int"),
        backend_always_retry=Option(False, type="bool"),
    ),
    task=Namespace(
        __old__=OLD_NS,
        acks_late=Option(False, type="bool"),
        acks_on_failure_or_timeout=Option(
            True,
            type="bool",
            deprecate_by="6.0",
            remove_by="7.0",
            alt="task_acks_on_failure and task_acks_on_timeout",
        ),
        acks_on_failure=Option(None, type="bool"),
        acks_on_timeout=Option(None, type="bool"),
        always_eager=Option(False, type="bool"),
        annotations=Option(type="any"),
        compression=Option(type="string", old={"celery_message_compression"}),
        create_missing_queues=Option(True, type="bool"),
        create_missing_queue_type=Option("classic", type="string"),
        create_missing_queue_exchange_type=Option(None, type="string"),
        inherit_parent_priority=Option(False, type="bool"),
        default_delivery_mode=Option(2, type="string"),
        default_queue=Option("celery"),
        default_queue_type=Option("classic", type="string"),
        default_exchange=Option(None, type="string"),  # taken from queue
        default_exchange_type=Option("direct"),
        default_routing_key=Option(None, type="string"),  # taken from queue
        default_rate_limit=Option(type="string"),
        default_priority=Option(None, type="string"),
        eager_propagates=Option(
            False,
            type="bool",
            old={"celery_eager_propagates_exceptions"},
        ),
        ignore_result=Option(False, type="bool"),
        store_eager_result=Option(False, type="bool"),
        protocol=Option(2, type="int", old={"celery_task_protocol"}),
        publish_retry=Option(
            True,
            type="bool",
            old={"celery_task_publish_retry"},
        ),
        publish_retry_policy=Option(
            {"max_retries": 3, "interval_start": 0, "interval_max": 1, "interval_step": 0.2},
            type="dict",
            old={"celery_task_publish_retry_policy"},
        ),
        queues=Option(type="dict"),
        queue_max_priority=Option(None, type="int"),
        reject_on_worker_lost=Option(type="bool"),
        retry_on_worker_lost=Option(False, type="bool"),
        remote_tracebacks=Option(False, type="bool"),
        repr_maxlevels=Option(3, type="int"),
        routes=Option(type="any"),
        send_sent_event=Option(
            False,
            type="bool",
            old={"celery_send_task_sent_event"},
        ),
        serializer=Option("json", old={"celery_task_serializer"}),
        soft_time_limit=Option(
            type="float",
            old={"celeryd_task_soft_time_limit"},
        ),
        time_limit=Option(
            type="float",
            old={"celeryd_task_time_limit"},
        ),
        store_errors_even_if_ignored=Option(False, type="bool"),
        track_started=Option(False, type="bool"),
        allow_error_cb_on_chord_header=Option(False, type="bool"),
    ),
    worker=Namespace(
        __old__=OLD_NS_WORKER,
        cancel_long_running_tasks_on_connection_loss=Option(False, type="bool"),
        soft_shutdown_timeout=Option(0.0, type="float"),
        enable_soft_shutdown_on_idle=Option(False, type="bool"),
        concurrency=Option(None, type="int"),
        consumer=Option("celery.worker.consumer:Consumer", type="string"),
        direct=Option(False, type="bool", old={"celery_worker_direct"}),
        disable_rate_limits=Option(
            False,
            type="bool",
            old={"celery_disable_rate_limits"},
        ),
        deduplicate_successful_tasks=Option(False, type="bool"),
        enable_remote_control=Option(
            True,
            type="bool",
            old={"celery_enable_remote_control"},
        ),
        hijack_root_logger=Option(True, type="bool"),
        log_color=Option(type="bool"),
        log_datefmt=Option(None, type="string"),
        log_format=Option(DEFAULT_PROCESS_LOG_FMT),
        max_memory_per_child=Option(type="int"),
        max_tasks_per_child=Option(type="int"),
        pool=Option(DEFAULT_POOL),
        pool_restarts=Option(False, type="bool"),
        prefetch_multiplier=Option(4, type="int"),
        enable_prefetch_count_reduction=Option(True, type="bool"),
        redirect_stdouts=Option(
            True,
            type="bool",
            old={"celery_redirect_stdouts"},
        ),
        redirect_stdouts_level=Option(
            "WARNING",
            old={"celery_redirect_stdouts_level"},
        ),
        send_task_events=Option(
            False,
            type="bool",
            old={"celery_send_events"},
        ),
        state_db=Option(),
        task_log_datefmt=Option(None, type="string"),
        task_log_format=Option(DEFAULT_TASK_LOG_FMT),
        loop_workers=Option(1, type="int"),
        loop_concurrency=Option(10, type="int"),
        sync_workers=Option(1, type="int"),
    ),
)


def _removed(alt, *keys, __old__=None, **renamed):
    """Describe settings by what a user can do without them. The old name of the `renamed` ones is no pattern."""
    options = Namespace(__old__, **{key: Option(alt=alt) for key in keys})
    return options | {key: Option(alt=alt, old={old}) for key, old in renamed.items()}


_NO_BACKEND = "there is no such result backend; use one for Redis, Valkey or PostgreSQL"
_NO_SQL_BACKEND = "there is no SQLAlchemy result backend; use `result_backend = 'postgresql://...'`"
_NO_CHILDREN = "the worker has no child processes; remove it"
_NO_SIGNING = "messages are not signed; use TLS and a password for the broker"
_NO_OTHER_TIMER = "the worker uses the timers of asyncio; remove it"

#: Settings of Celery that do not exist here. ``alt`` is what the user reads about them.
_REMOVED_NAMESPACES = Namespace(
    arangodb=_removed(_NO_BACKEND, "backend_settings", __old__=old_ns("celery_arangodb")),
    azureblockblob=_removed(
        _NO_BACKEND,
        "base_path",
        "connection_timeout",
        "container_name",
        "read_timeout",
        "retry_increment_base",
        "retry_initial_backoff_sec",
        "retry_max_attempts",
    ),
    cassandra=_removed(
        _NO_BACKEND,
        "auth_kwargs",
        "auth_provider",
        "bundle_path",
        "entry_ttl",
        "keyspace",
        "options",
        "port",
        "read_consistency",
        "servers",
        "table",
        "write_consistency",
    ),
    cosmosdbsql=_removed(
        _NO_BACKEND,
        "collection_name",
        "consistency_level",
        "database_name",
        "max_retry_attempts",
        "max_retry_wait_time",
    ),
    couchbase=_removed(_NO_BACKEND, "backend_settings", __old__=old_ns("celery_couchbase")),
    database=_removed(
        _NO_SQL_BACKEND,
        "create_tables_at_setup",
        "engine_callback",
        "table_schemas",
        url="celery_result_dburi",
        engine_options="celery_result_engine_options",
        short_lived_sessions="celery_result_db_short_lived_sessions",
        table_names="celery_result_db_tablenames",
    ),
    elasticsearch=_removed(
        _NO_BACKEND,
        "max_retries",
        "retry_on_timeout",
        "save_meta_as_text",
        "timeout",
        __old__=old_ns("celery_elasticsearch"),
    ),
    gcs=_removed(_NO_BACKEND, "base_path", "bucket", "project", "ttl"),
    mongodb=_removed(_NO_BACKEND, "backend_settings", __old__=old_ns("celery_mongodb")),
    s3=_removed(_NO_BACKEND, "access_key_id", "base_path", "bucket", "endpoint_url", "region", "secret_access_key"),
    result=_removed(
        "there is no AMQP or RPC result backend; remove it",
        "exchange",
        "exchange_type",
        __old__=old_ns("celery_result"),
    ),
    security=_removed(
        _NO_SIGNING, "cert_store", "certificate", "digest", "key", "key_password", __old__=old_ns("celery_security")
    ),
    broker={
        **_removed("the servers in `broker_url` are tried in their order; remove it", "failover_strategy"),
        **_removed("each event loop has one connection to publish on; remove it", "pool_limit", "pool_acquire_timeout"),
        **_removed(
            "the worker holds a task with an ETA itself; remove it",
            "native_delayed_delivery_queue_type",
        ),
    },
    worker={
        **_removed("nothing can be put in its place; remove it", "agent", __old__=OLD_NS_WORKER),
        **_removed(
            "the size of the pool is fixed; see `worker_loop_concurrency` and `worker_sync_workers`",
            "autoscaler",
            __old__=OLD_NS_WORKER,
        ),
        **_removed("quorum queues need no setting; remove it", "detect_quorum_queues", __old__=OLD_NS_WORKER),
        **_removed(
            "use `worker_prefetch_multiplier = 1` with `task_acks_late`", "disable_prefetch", __old__=OLD_NS_WORKER
        ),
        **_removed(
            "the worker holds tasks with an ETA without a limit; remove it", "eta_task_limit", __old__=OLD_NS_WORKER
        ),
        **_removed(
            _NO_CHILDREN,
            "pool_putlocks",
            "pool_start_method",
            "proc_alive_timeout",
            __old__=OLD_NS_WORKER,
            lost_wait="celeryd_worker_lost_wait",
        ),
        **_removed(_NO_OTHER_TIMER, "timer", "timer_precision", __old__=OLD_NS_WORKER),
    },
)


def _flatten_keys(ns, key, opt):
    return [(ns + key, opt)]


def _to_compat(ns, key, opt):
    if opt.old:
        return [(oldkey.format(key).upper(), ns + key, opt) for oldkey in opt.old]
    return [((ns + key).upper(), ns + key, opt)]


def flatten(d, root="", keyfilter=_flatten_keys):
    """Flatten settings."""
    stack = deque([(root, d)])
    while stack:
        ns, options = stack.popleft()
        for key, opt in options.items():
            if isinstance(opt, dict):
                stack.append((ns + key + "_", opt))
            else:
                yield from keyfilter(ns, key, opt)


_OPTIONS = dict(flatten(NAMESPACES))
DEFAULTS = {key: opt.default for key, opt in _OPTIONS.items()}
__compat = list(flatten(NAMESPACES, keyfilter=_to_compat))
_OLD_DEFAULTS = {old_key: opt.default for old_key, _, opt in __compat}
_TO_OLD_KEY = {new_key: old_key for old_key, new_key, _ in __compat}
_TO_NEW_KEY = {old_key: new_key for old_key, new_key, _ in __compat}
del __compat

SETTING_KEYS = set(DEFAULTS.keys())
_OLD_SETTING_KEYS = set(_TO_NEW_KEY.keys())

#: ``{name: (old name, what to do without it)}``
REMOVED_SETTINGS = {
    new_key: (old_key, opt.alt) for old_key, new_key, opt in flatten(_REMOVED_NAMESPACES, keyfilter=_to_compat)
}


def find_deprecated_settings(source):  # pragma: no cover
    from celery.utils import deprecated

    for name, opt in flatten(NAMESPACES):
        # `is not None`, not truthiness: a deprecated bool explicitly set to
        # False is still a use of the deprecated setting (upstream 40c234919).
        if (opt.deprecate_by or opt.remove_by) and getattr(source, name, None) is not None:
            deprecated.warn(
                description=f"The {name!r} setting",
                deprecation=opt.deprecate_by,
                removal=opt.remove_by,
                alternative=f"Use the {opt.alt} instead",
            )
    return source


@memoize(maxsize=None)
def find(name, namespace="celery"):
    """Find setting by name."""
    # - Try specified name-space first.
    namespace = namespace.lower()
    try:
        return searchresult(
            namespace,
            name.lower(),
            NAMESPACES[namespace][name.lower()],
        )
    except KeyError:
        # - Try all the other namespaces.
        for ns, opts in NAMESPACES.items():
            if ns.lower() == name.lower():
                return searchresult(None, ns, opts)
            elif isinstance(opts, dict):
                try:
                    return searchresult(ns, name.lower(), opts[name.lower()])
                except KeyError:
                    pass
    # - See if name is a qualname last.
    return searchresult(None, name.lower(), _OPTIONS[name.lower()])
