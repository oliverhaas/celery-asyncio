# Partially from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Valkey/Redis result store backend.

Supports both valkey-py and redis-py client libraries. The URL scheme selects
the preferred library (with automatic fallback if only one is installed):
- ``valkey://`` / ``valkeys://`` → prefer valkey-py, fallback redis-py
- ``redis://`` / ``rediss://`` → prefer redis-py, fallback valkey-py
"""

import asyncio
import warnings
import weakref
from collections.abc import Iterable
from functools import partial
from importlib import import_module
from ssl import CERT_NONE, CERT_OPTIONAL, CERT_REQUIRED
from time import monotonic
from types import ModuleType
from urllib.parse import unquote

from kombu.transport._valkey_redis_compat import (
    follow_token_rotation,
    get_all_channel_errors,
    get_all_connection_errors,
    resolve_async_lib,
    resolve_lib,
)
from kombu.utils import symbol_by_name

try:
    from redis import CredentialProvider
except ImportError:
    try:
        from valkey import CredentialProvider  # type: ignore[assignment]
    except ImportError:
        CredentialProvider = None  # type: ignore[assignment,misc]

_SSL_CONNECTION_CLASSES: list[type] = []

try:
    from redis.connection import SSLConnection as _RedisSSLConnection

    _SSL_CONNECTION_CLASSES.append(_RedisSSLConnection)
except ImportError:
    pass

try:
    from valkey.connection import SSLConnection as _ValkeySSLConnection

    _SSL_CONNECTION_CLASSES.append(_ValkeySSLConnection)
except ImportError:
    _ValkeySSLConnection = None  # type: ignore[assignment,misc]

# Apart from the classes above, so that a library that moves this table does
# not lose the check of ssl_cert_reqs as well.
try:
    from redis.connection import URL_QUERY_ARGUMENT_PARSERS as _URL_QUERY_ARGUMENT_PARSERS
except ImportError:
    try:
        from valkey._parsers.url_parser import URL_QUERY_ARGUMENT_PARSERS as _URL_QUERY_ARGUMENT_PARSERS  # type: ignore[assignment]
    except ImportError:
        _URL_QUERY_ARGUMENT_PARSERS = {}

_SSLConnection = tuple(_SSL_CONNECTION_CLASSES) or None
from kombu.utils.encoding import bytes_to_str
from kombu.utils.functional import retry_over_time
from kombu.utils.objects import cached_property
from kombu.utils.url import _parse_url, maybe_sanitize_url
from kombu.utils.uuid import uuid

from celery import states
from celery.backends.base import _store_retry
from celery.canvas import maybe_signature
from celery.exceptions import BackendStoreError, ChordError, ImproperlyConfigured, TimeoutError
from celery.result import GroupResult, result_from_tuple
from celery.utils.eventloop import close_with_loop, drop_closed_loops
from celery.utils.functional import _regen, dictfilter
from celery.utils.log import get_logger
from celery.utils.time import humanize_seconds

from .asynchronous import AsyncBackendMixin
from .base import BaseKeyValueStoreBackend

__all__ = ("RedisBackend", "SentinelBackend")

E_REDIS_MISSING = """
You need to install a Valkey/Redis client library in order to use \
the Valkey/Redis result store backend. Install one with: \
pip install valkey  OR  pip install redis
"""

E_REDIS_SENTINEL_MISSING = """
You need to install a Valkey/Redis client library with sentinel support \
in order to use the Sentinel result store backend. Install one with: \
pip install valkey  OR  pip install redis
"""

W_REDIS_SSL_CERT_OPTIONAL = """
Setting ssl_cert_reqs=CERT_OPTIONAL when connecting to Valkey/Redis means \
that celery might not validate the identity of the broker when connecting. \
This leaves you vulnerable to man in the middle attacks.
"""

W_REDIS_SSL_CERT_NONE = """
Setting ssl_cert_reqs=CERT_NONE when connecting to Valkey/Redis means that \
celery will not validate the identity of the broker when connecting. This \
leaves you vulnerable to man in the middle attacks.
"""

W_REDIS_DECODE_RESPONSES_COMPRESSION = """\
The Valkey/Redis result backend decodes every reply as text (decode_responses),
which a compressed result is not, so the result_compression setting is ignored
and results are stored uncompressed.
"""

E_REDIS_SSL_PARAMS_AND_SCHEME_MISMATCH = """
SSL connection parameters have been provided but the specified URL scheme \
is redis:// or valkey://. An SSL connection URL should use the scheme \
rediss:// or valkeys://.
"""

E_REDIS_SSL_CERT_REQS_MISSING_INVALID = """
The parameter ssl_cert_reqs must be set to CERT_REQUIRED, CERT_OPTIONAL, or \
CERT_NONE. A rediss:// URL must have it, a valkeys:// URL may leave it out.
"""

E_REDIS_NO_ASYNC_CONNECTION_CLASS = """
The async Valkey/Redis client library has no {0}, so this URL cannot be \
used with the async result backend.
"""

E_LOST = "Connection to Valkey/Redis lost: Retry (%s/%s) %s."

logger = get_logger(__name__)

#: Ceilings on the result writes sent in one script run: how many, so a burst
#: of finished tasks cannot make a single run hold the Redis event loop for
#: long, and how much payload, so large results are not bundled into one
#: command that Redis has to buffer whole. A result larger than that goes out
#: on its own, as every result did before they were batched.
MAX_STORE_BATCH = 100
MAX_STORE_BATCH_SIZE = 1 << 20

#: Seconds an event loop that shuts down waits for its connections to close.
#: The loop workers of a worker stop one after another, so the waits add up.
ASYNC_CLOSE_TIMEOUT = 1.0

#: Connections of an async pool without ``redis_max_connections``, as in the transport.
DEFAULT_MAX_CONNECTIONS = 100
#: What redis-py and valkey-py take for no limit.
UNLIMITED_CONNECTIONS = 2**31

#: Seconds to wait for a connection of a full pool when there is no
#: ``redis_socket_timeout``, the default of that setting.
DEFAULT_POOL_TIMEOUT = 120

#: Shortest lease, in seconds, on the dispatch of a chord's body. The lease is
#: twice result_chord_join_timeout.
CHORD_CLAIM_MIN_EXPIRES = 5
#: Shortest time, in seconds, a dispatched chord stays marked done, so a late
#: copy of one of its header tasks cannot dispatch the body again.
CHORD_DONE_MIN_EXPIRES = 300


def _consume_outcome(future):
    """Mark a future's exception as retrieved, whoever else reads it."""
    if not future.cancelled():
        future.exception()


class _StoreBatch:
    """Result writes on their way to Redis in one script call."""

    __slots__ = ("done", "size", "writes")

    def __init__(self, done):
        self.done = done
        self.writes = []
        self.size = 0


class RedisBackend(BaseKeyValueStoreBackend, AsyncBackendMixin):
    """Valkey/Redis task result store.

    Supports both valkey-py and redis-py client libraries.

    It makes use of the following commands:
    GET, MGET, DEL, INCRBY, EXPIRE, SET, SETEX
    """

    #: Valkey/Redis client module (set per-instance from URL).
    redis = None
    connection_class_ssl = None

    #: Maximum number of connections in the pool.
    max_connections = None

    supports_autoexpire = True
    supports_native_join = True
    #: A value is stored and returned as the byte string it was given, unless
    #: the client decodes replies (decode_responses), which turns this off.
    supports_result_compression = True
    supports_failure_expires = True

    #: Maximal length of string value.
    #: 512 MB - https://redis.io/topics/data-types
    _MAX_STR_VALUE_SIZE = 536870912

    #: Check-then-SET for any number of results in one round trip. For each key,
    #: ARGV holds the payload, the TTL in seconds (0 for none), a count n and n
    #: states. With n > 0 the write must not overwrite them; with n < 0 it can
    #: overwrite only them. A missing key is always written. Per key it returns
    #: the stored state that kept the write out, nil after a SET, or the error of
    #: its GET or SET. JSON only (cjson).
    _STORE_RESULTS_LUA = """\
local won = {}
local a = 1
for i = 1, #KEYS do
    local n = tonumber(ARGV[a + 2])
    local only = n < 0
    if only then
        n = -n
    end
    local status = false
    local existing = redis.pcall('GET', KEYS[i])
    if type(existing) == 'table' then
        status = existing
    -- Finding its own payload means this write landed and is now retried.
    elseif existing and existing ~= ARGV[a] then
        local ok, decoded = pcall(cjson.decode, existing)
        if ok and type(decoded) == 'table' then
            local listed = false
            for j = a + 3, a + 2 + n do
                if decoded.status == ARGV[j] then
                    listed = true
                    break
                end
            end
            if listed ~= only and type(decoded.status) == 'string' then
                status = decoded.status
            end
        end
    end
    if not status then
        local expires = tonumber(ARGV[a + 1])
        local reply
        if expires and expires > 0 then
            reply = redis.pcall('SETEX', KEYS[i], expires, ARGV[a])
        else
            reply = redis.pcall('SET', KEYS[i], ARGV[a])
        end
        if reply.err then
            status = reply
        end
    end
    won[i] = status
    a = a + 3 + n
end
return won
"""

    #: Takes the dispatch claim KEYS[1] on a chord's body for ARGV[2] seconds
    #: if nobody holds it and the chord is still open (its size KEYS[2] exists),
    #: or extends it while the token ARGV[1] holds it, so a call whose reply was
    #: lost can be repeated. Returns 1 when the token holds the claim afterwards,
    #: else 0.
    _CHORD_CLAIM_EXTEND_LUA = """\
local owner = redis.call('GET', KEYS[1])
if owner == ARGV[1] then
    redis.call('EXPIRE', KEYS[1], ARGV[2])
    return 1
end
if not owner and redis.call('EXISTS', KEYS[2]) == 1 then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
    return 1
end
return 0
"""

    #: Deletes a finished chord's keys KEYS[2] and on while the token ARGV[1]
    #: still holds its dispatch claim KEYS[1], and leaves "done" in the claim
    #: for ARGV[2] seconds. Without KEYS[2] the chord stays open and only the
    #: claim goes. Returns 0 if another token holds the claim or nobody does,
    #: else 1, also for "done", which a call whose reply was lost leaves.
    _CHORD_RELEASE_LUA = """\
local owner = redis.call('GET', KEYS[1])
if owner == 'done' then
    return 1
end
if owner ~= ARGV[1] then
    return 0
end
if #KEYS == 1 then
    redis.call('DEL', KEYS[1])
    return 1
end
redis.call('DEL', unpack(KEYS, 2))
redis.call('SET', KEYS[1], 'done', 'EX', ARGV[2])
return 1
"""

    #: Deletes a chord's keys KEYS unless its size KEYS[1] is there, which goes when a run ends.
    #: Returns 0 while an open run holds its dispatch claim KEYS[2], so is about to end, else 1.
    _CHORD_RESET_LUA = """\
if redis.call('EXISTS', KEYS[1]) == 1 then
    return 1 - redis.call('EXISTS', KEYS[2])
end
redis.call('DEL', unpack(KEYS))
return 1
"""

    def __init__(
        self,
        host=None,
        port=None,
        db=None,
        password=None,
        max_connections=None,
        url=None,
        connection_pool=None,
        **kwargs,
    ):
        super().__init__(expires_type=int, **kwargs)
        _get = self.app.conf.get
        self._chord_expires = _get("result_chord_expires")
        self._failure_expires = _get("result_failure_expires")
        # Result writes waiting to go to Redis together, a batch per event
        # loop since every loop worker shares this backend, and the tasks
        # sending the batches that are on their way.
        self._store_batches = {}
        self._store_flushes = set()
        # One async client per event loop, with the guard that closes it when
        # the loop shuts down.
        self._async_clients = {}

        # Resolve client library from URL scheme (unless subclass pre-set it)
        _resolve_url = url or ""
        if self.redis is None:
            try:
                self.redis = resolve_lib(_resolve_url)
            except ImportError as exc:
                raise ImproperlyConfigured(E_REDIS_MISSING.strip()) from exc

        if self.connection_class_ssl is None:
            self.connection_class_ssl = getattr(self.redis, "SSLConnection", None)
            if self.connection_class_ssl is None and _SSL_CONNECTION_CLASSES:
                self.connection_class_ssl = _SSL_CONNECTION_CLASSES[0]
        elif self.connection_class_ssl is SentinelManagedSSLConnection and self.redis.__name__ == "valkey":
            # With both libraries installed that is the class of redis-py.
            self.connection_class_ssl = import_module("valkey.sentinel").SentinelManagedSSLConnection
        try:
            self._aiolib = resolve_async_lib(_resolve_url)
        except ImportError:
            self._aiolib = None

        if host and "://" in host:
            url, host = host, None

        self.max_connections = max_connections or _get("redis_max_connections") or self.max_connections
        self._ConnectionPool = connection_pool

        socket_timeout = _get("redis_socket_timeout")
        socket_connect_timeout = _get("redis_socket_connect_timeout")
        retry_on_timeout = _get("redis_retry_on_timeout")
        socket_keepalive = _get("redis_socket_keepalive")
        health_check_interval = _get("redis_backend_health_check_interval")
        credential_provider = _get("redis_backend_credential_provider")

        self.connparams = {
            "host": _get("redis_host") or "localhost",
            "port": _get("redis_port") or 6379,
            "db": _get("redis_db") or 0,
            "password": _get("redis_password"),
            "max_connections": self.max_connections,
            "socket_timeout": socket_timeout and float(socket_timeout),
            "retry_on_timeout": retry_on_timeout or False,
            "socket_connect_timeout": socket_connect_timeout and float(socket_connect_timeout),
            "client_name": _get("redis_client_name"),
        }

        username = _get("redis_username")
        if username:
            # We're extra careful to avoid including this configuration value
            # if it wasn't specified since older versions of py-redis
            # don't support specifying a username.
            # Only Redis>6.0 supports username/password authentication.

            # TODO: Include this in connparams' definition once we drop
            #       support for py-redis<3.4.0.
            self.connparams["username"] = username

        if credential_provider:
            # if credential provider passed as string or query param
            if isinstance(credential_provider, str):
                credential_provider_cls = symbol_by_name(credential_provider)
                credential_provider = credential_provider_cls()

            self._check_credential_provider(credential_provider)
            self.connparams["credential_provider"] = credential_provider

            # drop username and password if credential provider is configured
            self.connparams.pop("username", None)
            self.connparams.pop("password", None)

        if health_check_interval:
            self.connparams["health_check_interval"] = health_check_interval

        # absent in redis.connection.UnixDomainSocketConnection
        if socket_keepalive:
            self.connparams["socket_keepalive"] = socket_keepalive

        # "redis_backend_use_ssl" must be a dict with the keys:
        # 'ssl_cert_reqs', 'ssl_ca_certs', 'ssl_certfile', 'ssl_keyfile'
        # (the same as "broker_use_ssl")
        ssl = _get("redis_backend_use_ssl")
        if ssl:
            self.connparams.update(ssl)
            self.connparams["connection_class"] = self.connection_class_ssl

        if url:
            self.connparams = self._params_from_url(url, self.connparams)

        if self.compression and self.connparams.get("decode_responses"):
            warnings.warn(W_REDIS_DECODE_RESPONSES_COMPRESSION, UserWarning, stacklevel=2)
            self.compression = None

        # If we've received SSL parameters via query string or the
        # redis_backend_use_ssl dict, check ssl_cert_reqs is valid. If set
        # via query string ssl_cert_reqs will be a string so convert it here
        conn_class = self.connparams.get("connection_class")
        if conn_class is not None and _SSLConnection and issubclass(conn_class, _SSLConnection):
            is_valkey = _ValkeySSLConnection is not None and issubclass(conn_class, _ValkeySSLConnection)
            if is_valkey:
                # The default of valkey-py, so a valkeys:// URL may leave it out.
                self.connparams.setdefault("ssl_cert_reqs", "required")
            ssl_cert_reqs_missing = "MISSING"
            ssl_string_to_constant = {
                "CERT_REQUIRED": CERT_REQUIRED,
                "CERT_OPTIONAL": CERT_OPTIONAL,
                "CERT_NONE": CERT_NONE,
                "required": CERT_REQUIRED,
                "optional": CERT_OPTIONAL,
                "none": CERT_NONE,
                # As in redis-py and valkey-py.
                None: CERT_NONE,
            }
            ssl_cert_reqs = self.connparams.get("ssl_cert_reqs", ssl_cert_reqs_missing)
            ssl_cert_reqs = ssl_string_to_constant.get(ssl_cert_reqs, ssl_cert_reqs)
            if ssl_cert_reqs not in ssl_string_to_constant.values():
                raise ValueError(E_REDIS_SSL_CERT_REQS_MISSING_INVALID)

            if ssl_cert_reqs == CERT_OPTIONAL:
                logger.warning(W_REDIS_SSL_CERT_OPTIONAL)
            elif ssl_cert_reqs == CERT_NONE:
                logger.warning(W_REDIS_SSL_CERT_NONE)
            if is_valkey:
                # Its async client fails on the constants, it takes the names only.
                ssl_cert_reqs = {CERT_REQUIRED: "required", CERT_OPTIONAL: "optional", CERT_NONE: "none"}[ssl_cert_reqs]
            self.connparams["ssl_cert_reqs"] = ssl_cert_reqs

        self.url = url

        self._add_driver_info()

        self.connection_errors = get_all_connection_errors() + self._additional_connection_errors()
        self.channel_errors = get_all_channel_errors()

    def _add_driver_info(self):
        """Identify celery to the server via ``CLIENT SETINFO``.

        Makes this backend's connections distinguishable in ``CLIENT LIST``
        and in server-side telemetry (upstream 22a03fa13).

        redis-py >= 7 takes a ``DriverInfo``; valkey-py and older redis-py
        take the deprecated ``lib_name``/``lib_version`` pair instead, so
        which client library was resolved from the URL decides the form.
        """
        from celery import __version__

        try:
            driver_info = self.redis.DriverInfo().add_upstream_driver("celery", __version__)
        except ImportError, AttributeError:
            # The formatted name redis-py itself would produce for an
            # upstream driver, spelled out for clients that cannot build it.
            self.connparams["lib_name"] = f"redis-py(celery_v{__version__})"
            self.connparams["lib_version"] = getattr(self.redis, "__version__", "unknown")
        else:
            self.connparams["driver_info"] = driver_info

    def _additional_connection_errors(self):
        """Resolve the ``additional_connection_errors`` transport option.

        A proxy or a managed Valkey/Redis service sitting in front of the
        server raises its own exception type when it drops a connection, and
        the retry machinery only knows the client library's. Listing those
        types here lets them be retried instead of surfacing as a hard
        failure (upstream 0472aaccb).

        Entries are exception classes or dotted paths to them. An entry that
        is neither is skipped with a warning rather than taking the whole
        backend down at construction time.
        """
        # Read the conf directly rather than through `_transport_options`:
        # that is a cached_property and this runs from `__init__`, so going
        # through it would freeze the options at construction time.
        transport_options = self.app.conf.get("result_backend_transport_options") or {}
        additional = transport_options.get("additional_connection_errors") or ()
        if isinstance(additional, (str, type)) or not isinstance(additional, Iterable):
            additional = (additional,)

        extra = []
        for entry in additional:
            try:
                resolved = symbol_by_name(entry) if isinstance(entry, str) else entry
            except (ImportError, AttributeError) as exc:
                logger.warning("Ignoring unresolvable additional_connection_errors entry %r: %r", entry, exc)
                continue
            if isinstance(resolved, type) and issubclass(resolved, Exception):
                extra.append(resolved)
            else:
                logger.warning(
                    "Ignoring invalid additional_connection_errors entry %r (resolved to %r): "
                    "expected an exception class or a dotted path to one.",
                    entry,
                    resolved,
                )
        return tuple(extra)

    def _params_from_url(self, url, defaults):
        scheme, host, port, username, password, path, query = _parse_url(url)
        connparams = dict(
            defaults,
            **dictfilter(
                {
                    "host": host,
                    "port": port,
                    "username": username,
                    "password": password,
                    "db": query.pop("virtual_host", None),
                }
            ),
        )

        if scheme == "socket":
            # use 'path' as path to the socket… in this case
            # the database number should be given in 'query'
            connparams.update(
                {
                    "connection_class": self.redis.UnixDomainSocketConnection,
                    "path": "/" + path,
                }
            )
            # host+port are invalid options when using this connection type.
            connparams.pop("host", None)
            connparams.pop("port", None)
            connparams.pop("socket_connect_timeout")
        else:
            connparams["db"] = path

        ssl_param_keys = ["ssl_ca_certs", "ssl_certfile", "ssl_keyfile", "ssl_cert_reqs"]

        if scheme in ("redis", "valkey"):
            # Only the query string is checked. SSL params that came from
            # `redis_backend_use_ssl` are already in connparams by this point
            # and are meant to be honoured, which is how `broker_use_ssl`
            # behaves against a redis:// URL (upstream be0e2de23).
            if any(key in query for key in ssl_param_keys):
                raise ValueError(E_REDIS_SSL_PARAMS_AND_SCHEME_MISMATCH)

        if scheme in ("rediss", "valkeys"):
            connparams["connection_class"] = self.connection_class_ssl
            # The following parameters, if present in the URL, are encoded. We
            # must add the decoded values to connparams.
            for ssl_setting in ssl_param_keys:
                ssl_val = query.pop(ssl_setting, None)
                if ssl_val:
                    connparams[ssl_setting] = unquote(ssl_val)

        # db may be string and start with / like in kombu.
        db = connparams.get("db") or 0
        db = db.strip("/") if isinstance(db, str) else db
        connparams["db"] = int(db)

        # credential provider as query string
        credential_provider = query.pop("credential_provider", None)
        if credential_provider:
            if isinstance(credential_provider, str):
                credential_provider_cls = symbol_by_name(credential_provider)
                credential_provider = credential_provider_cls()

            self._check_credential_provider(credential_provider)
            connparams["credential_provider"] = credential_provider
            # drop username and password if credential provider is configured
            connparams.pop("username", None)
            connparams.pop("password", None)

        for key, value in query.items():
            if key in _URL_QUERY_ARGUMENT_PARSERS:
                query[key] = _URL_QUERY_ARGUMENT_PARSERS[key](value)

        # Query parameters override other parameters
        connparams.update(query)
        return connparams

    def _check_credential_provider(self, credential_provider):
        # valkey-py takes a provider of redis-py too. The async client of
        # redis-py needs a method that only its own class has.
        classes = {CredentialProvider, getattr(self.redis, "CredentialProvider", None)} - {None}
        if classes and not isinstance(credential_provider, tuple(classes)):
            raise ValueError("Credential provider is not an instance of a CredentialProvider or a subclass")

    def exception_safe_to_retry(self, exc):
        if isinstance(exc, self.connection_errors):
            return True
        return False

    @cached_property
    def retry_policy(self):
        retry_policy = super().retry_policy
        if "retry_policy" in self._transport_options:
            retry_policy = retry_policy.copy()
            retry_policy.update(self._transport_options["retry_policy"])

        return retry_policy

    def on_task_call(self, producer, task_id):
        # Polling-based, so there is no early subscription to make and no
        # extra message options to contribute.
        return {}

    def get(self, key):
        return self.client.get(key)

    def mget(self, keys):
        return self.client.mget(keys)

    def ensure(self, fun, args, **policy):
        retry_policy = dict(self.retry_policy, **policy)
        max_retries = retry_policy.get("max_retries")
        _, not_after = _store_retry.get() or (None, None)

        def errback(exc, intervals, retries):
            tts = self.on_connection_error(max_retries, exc, intervals, retries)
            if not_after is not None and monotonic() + tts > not_after:
                raise exc
            return tts

        return retry_over_time(fun, self.connection_errors, args, {}, errback, **retry_policy)

    def on_connection_error(self, max_retries, exc, intervals, retries):
        tts = next(intervals)
        logger.error(E_LOST.strip(), retries, max_retries or "Inf", humanize_seconds(tts, "in "))
        return tts

    @property
    def chord_expires(self):
        """Seconds a chord's keys live after its last activity, from result_chord_expires or result_expires."""
        if self._chord_expires is None:
            return self.expires
        return self.prepare_expires(self._chord_expires, type=int)

    @property
    def failure_expires(self):
        """Seconds a failed result lives, from result_failure_expires or result_expires."""
        if self._failure_expires is None:
            return self.expires
        return self.prepare_expires(self._failure_expires, type=int)

    def _set_with_state(self, key, value, state):
        if state == states.FAILURE:
            return self.set(key, value, expires=self.failure_expires)
        return self.set(key, value)

    def set(self, key, value, expires=None, **retry_policy):
        if isinstance(value, str) and len(value) > self._MAX_STR_VALUE_SIZE:
            raise BackendStoreError("value too large for Redis backend")

        return self.ensure(self._set, (key, value, expires), **retry_policy)

    def _set(self, key, value, expires=None):
        if expires is None:
            expires = self.expires
        if expires:
            self.client.setex(key, expires, value)
        else:
            self.client.set(key, value)

    @cached_property
    def _store_result_script(self):
        """Registered Lua script for atomic _store_result (JSON path)."""
        return self.client.register_script(self._STORE_RESULTS_LUA)

    def _store_result(self, task_id, result, state, traceback=None, request=None, overwrite_only=None, **kwargs):
        """Atomic check-then-SET via Lua, the sync twin of :meth:`_astore_result`.

        A sync task stores its result through here from its pool thread, and
        the :class:`BaseKeyValueStoreBackend` default read the stored meta
        back, decoded it and only then wrote: two round trips per task where
        an async task takes one, under the same rule. The write is retried on a
        lost connection as ``set`` retries it, and the same fallback applies to
        what the script cannot read.
        """
        if self.serializer != "json" or self.compression:
            return super()._store_result(
                task_id, result, state, traceback, request=request, overwrite_only=overwrite_only, **kwargs
            )

        meta = self._get_result_meta(result=result, state=state, traceback=traceback, request=request)
        meta["task_id"] = bytes_to_str(task_id)
        encoded = self.encode(meta)
        if isinstance(encoded, str) and len(encoded) > self._MAX_STR_VALUE_SIZE:
            raise BackendStoreError("value too large for Redis backend", state=state, task_id=task_id)
        existing = self.ensure(
            self._run_store_result_script,
            (
                self.get_key_for_task(task_id),
                encoded,
                self._expires_seconds(state),
                self._write_guard(state, overwrite_only),
            ),
        )
        if existing is not None:
            self._log_dropped_write(task_id, existing, state)
        return result

    def _run_store_result_script(self, key, encoded, expires, guard):
        (existing,) = self._store_result_script(keys=[key], args=[encoded, expires, *guard])
        return self._raise_failed_write(existing)

    def _write_guard(self, state, overwrite_only=None):
        """The store script's check for a write of `state`: a signed count, then its states.

        By default the count is positive and the states are the stored ones
        the write must leave alone, see :meth:`states_not_to_overwrite`. With
        `overwrite_only` the count is negative and the states are the only
        stored ones the write may replace.
        """
        if overwrite_only is None:
            protected = sorted(self.states_not_to_overwrite(state))
            return [len(protected), *protected]
        allowed = sorted(overwrite_only)
        return [-len(allowed), *allowed]

    def _expires_seconds(self, state):
        """The TTL the store script takes for a result in `state`, 0 for none."""
        expires = self.failure_expires if state == states.FAILURE else self.expires
        return int(expires) if expires else 0

    @staticmethod
    def _raise_failed_write(outcome):
        """Raise the error the store script returned for one key, else return the outcome.

        The client turns an error reply nested in the script's reply into an exception.
        """
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @staticmethod
    def _log_dropped_write(task_id, existing, state):
        if state == states.REVOKED:
            # Expected: every worker the revoke reaches records it, and it can
            # arrive after the task finished; see states_not_to_overwrite().
            logger.debug(
                "Ignored a revoke of task %s, which is already %s",
                bytes_to_str(task_id),
                bytes_to_str(existing),
            )
            return
        # The stored state won: usually a redelivered task re-executing.
        logger.error(
            "Dropped duplicate result write for task %s: stored state %s, attempted state %s",
            bytes_to_str(task_id),
            bytes_to_str(existing),
            state,
        )

    def forget(self, task_id):
        super().forget(task_id)

    def delete(self, key):
        self.client.delete(key)

    def incr(self, key):
        return self.client.incr(key)

    def expire(self, key, value):
        return self.client.expire(key, value)

    def add_to_chord(self, group_id, result):
        self.client.incr(self.get_key_for_group(group_id, ".t"), 1)

    def set_chord_size(self, group_id, chord_size):
        def store():
            # Reapplying a frozen chord reuses its group id, so the last run's dispatch claim goes.
            self.delete(self.get_key_for_group(group_id, ".c"))
            self.set(self.get_key_for_group(group_id, ".s"), chord_size, expires=self.chord_expires)

        self._with_store_retry(store)

    def apply_chord(self, header_result_args, body, **kwargs):
        # A frozen chord that is sent again reuses its group id, so what the last run left goes.
        # An open run stays: the task that sent it may only have been redelivered.
        keys = [self.get_key_for_group(header_result_args[0], suffix) for suffix in (".s", ".c", ".j", ".t")]
        self._reset_chord(partial(self._chord_reset_script, keys=keys))
        # If any of the child results of this chord are complex (ie. group
        # results themselves), we need to save `header_result` to ensure that
        # the expected structure is retained when we finish the chord and pass
        # the results onward to the body in `on_chord_part_return()`. We don't
        # do this is all cases to retain an optimisation in the common case
        # where a chord header is comprised of simple result objects.
        if not isinstance(header_result_args[1], _regen):
            header_result = self.app.GroupResult(*header_result_args)
            if any(isinstance(nr, GroupResult) for nr in header_result.results):
                self.set(
                    self.get_key_for_group(header_result.id),
                    self.encode({"result": header_result.as_tuple()}),
                    expires=self.chord_expires,
                )

    @cached_property
    def _chord_reset_script(self):
        return self.client.register_script(self._CHORD_RESET_LUA)

    @cached_property
    def _transport_options(self):
        return self.app.conf.get("result_backend_transport_options", {})

    def on_chord_part_return(self, request, state, result, propagate=None, **kwargs):
        # The chord-member counter uses a Redis hash keyed by tid and header
        # index, so a redelivered task (same tid, same index) overwrites its
        # own field instead of double-counting, whether or not its encoded
        # result comes out the same, while a frozen signature that appears
        # twice in the header counts twice.
        app = self.app
        tid, gid, group_index = request.id, request.group, request.group_index
        if not gid or not tid:
            return None
        if group_index is None:
            group_index = -1

        client = self.client
        jkey = self.get_key_for_group(gid, ".j")
        tkey = self.get_key_for_group(gid, ".t")
        skey = self.get_key_for_group(gid, ".s")
        ckey = self.get_key_for_group(gid, ".c")
        result = self.encode_result(result, state)
        encoded = self.encode([1, tid, state, result, group_index])

        def record_part():
            with client.pipeline() as pipe:
                pipeline = pipe.hset(jkey, f"{tid}:{group_index}", encoded).hlen(jkey).get(tkey).get(skey)
                expires = self.chord_expires
                if expires:
                    pipeline = pipeline.expire(jkey, expires).expire(tkey, expires).expire(skey, expires)
                    if self.expires:
                        # The group key can hold a GroupResult the user saved, so it is never shortened.
                        pipeline = pipeline.expire(self.get_key_for_group(gid), max(expires, self.expires))
                return pipeline.execute()[:4]

        _, readycount, totaldiff, chord_size_bytes = self._with_store_retry(record_part)
        totaldiff = int(totaldiff or 0)

        if chord_size_bytes:
            claim = None
            join_failed = False
            try:
                callback = maybe_signature(request.chord, app=app)
                total = int(chord_size_bytes) + totaldiff
                if readycount == total:
                    claim = uuid()
                    hold_claim = partial(
                        self._chord_claim_extend_script, keys=[ckey, skey], args=[claim, self._chord_claim_expires()]
                    )
                    if not self._with_store_retry(hold_claim):
                        # Another worker dispatches the body, or already has.
                        claim = None
                        return None
                    header_result = GroupResult.restore(gid, app=app)
                    parts = self._with_store_retry(partial(client.hvals, jkey))
                    resl = self._unpack_chord_parts(parts, header_result)
                    if not self._with_store_retry(hold_claim):
                        logger.warning(
                            "Chord callback for %r not published: another worker took over its dispatch", gid
                        )
                        claim = None
                        return None
                    try:
                        callback.delay(resl)
                    except Exception as exc:
                        logger.exception("Chord callback for %r raised: %r", request.group, exc)
                        return self.chord_error_from_stack(
                            callback,
                            ChordError(f"Callback error: {exc!r}"),
                        )
            except ChordError as exc:
                join_failed = True
                logger.exception("Chord %r raised: %r", request.group, exc)
                return self.chord_error_from_stack(callback, exc)
            except Exception as exc:
                join_failed = True
                logger.exception("Chord %r raised: %r", request.group, exc)
                return self.chord_error_from_stack(
                    callback,
                    ChordError(f"Join error: {exc!r}"),
                )
            finally:
                # Dispatched or failed, the chord is over: a late copy of a header task must not run it again.
                # A chord whose header failed keeps its saved results; dropping its size is enough.
                if claim is not None:
                    keys = [ckey, skey] if join_failed else [ckey, jkey, tkey, skey]
                    self._release_chord_claim(gid, keys, claim)

    @cached_property
    def _chord_claim_extend_script(self):
        return self.client.register_script(self._CHORD_CLAIM_EXTEND_LUA)

    @cached_property
    def _chord_release_script(self):
        return self.client.register_script(self._CHORD_RELEASE_LUA)

    def _release_chord_claim(self, gid, keys, claim):
        """Delete a finished chord's keys and mark it done, if `claim` still holds its dispatch."""
        try:
            released = self._with_store_retry(
                partial(self._chord_release_script, keys=keys, args=[claim, self._chord_done_expires()])
            )
        except Exception:
            logger.exception("Chord %r keys not cleaned up; they expire on their own", gid)
            return
        if not released:
            logger.warning("Chord %r lost its dispatch claim before cleanup; its keys expire on their own", gid)

    def _chord_claim_expires(self):
        """Seconds the dispatch claim on a chord's body lasts: twice the join timeout."""
        join_timeout = self.app.conf.result_chord_join_timeout or CHORD_CLAIM_MIN_EXPIRES
        return max(CHORD_CLAIM_MIN_EXPIRES, int(join_timeout * 2))

    def _chord_done_expires(self):
        return max(self._chord_claim_expires() * 2, CHORD_DONE_MIN_EXPIRES)

    async def aon_chord_part_return(self, request, state, result, propagate=None, **kwargs):
        """Async version of on_chord_part_return using async Redis client."""
        app = self.app
        tid, gid, group_index = request.id, request.group, request.group_index
        if not gid or not tid:
            return None
        if group_index is None:
            group_index = -1

        client = self.async_client
        jkey = self.get_key_for_group(gid, ".j")
        tkey = self.get_key_for_group(gid, ".t")
        skey = self.get_key_for_group(gid, ".s")
        ckey = self.get_key_for_group(gid, ".c")
        result = self.encode_result(result, state)
        encoded = self.encode([1, tid, state, result, group_index])

        async def record_part():
            async with client.pipeline() as pipe:
                pipe.hset(jkey, f"{tid}:{group_index}", encoded)
                pipe.hlen(jkey)
                pipe.get(tkey)
                pipe.get(skey)
                expires = self.chord_expires
                if expires:
                    pipe.expire(jkey, expires)
                    pipe.expire(tkey, expires)
                    pipe.expire(skey, expires)
                    if self.expires:
                        # The group key can hold a GroupResult the user saved, so it is never shortened.
                        pipe.expire(self.get_key_for_group(gid), max(expires, self.expires))
                return (await pipe.execute())[:4]

        _, readycount, totaldiff, chord_size_bytes = await self._awith_store_retry(record_part)
        totaldiff = int(totaldiff or 0)

        if chord_size_bytes:
            claim = None
            join_failed = interrupted = False
            try:
                callback = maybe_signature(request.chord, app=app)
                total = int(chord_size_bytes) + totaldiff
                if readycount == total:
                    claim = uuid()
                    hold_claim = partial(
                        self._achord_claim_extend_script, keys=[ckey, skey], args=[claim, self._chord_claim_expires()]
                    )
                    if not await self._awith_store_retry(hold_claim):
                        # Another worker dispatches the body, or already has.
                        claim = None
                        return None
                    # Try to restore a saved GroupResult (only exists for
                    # complex nested headers saved by apply_chord()).
                    header_result = await self.arestore_group(gid)
                    parts = await self._awith_store_retry(partial(client.hvals, jkey))
                    resl = self._unpack_chord_parts(parts, header_result)
                    if not await self._awith_store_retry(hold_claim):
                        logger.warning(
                            "Chord callback for %r not published: another worker took over its dispatch", gid
                        )
                        claim = None
                        return None
                    try:
                        await callback.adelay(resl)
                    except Exception as exc:
                        logger.exception("Chord callback for %r raised: %r", request.group, exc)
                        return await self._acall_off_loop(
                            self.chord_error_from_stack,
                            callback,
                            ChordError(f"Callback error: {exc!r}"),
                        )
            except asyncio.CancelledError:
                interrupted = True
                raise
            except ChordError as exc:
                join_failed = True
                logger.exception("Chord %r raised: %r", request.group, exc)
                return await self._acall_off_loop(self.chord_error_from_stack, callback, exc)
            except Exception as exc:
                join_failed = True
                logger.exception("Chord %r raised: %r", request.group, exc)
                return await self._acall_off_loop(
                    self.chord_error_from_stack,
                    callback,
                    ChordError(f"Join error: {exc!r}"),
                )
            finally:
                # Dispatched or failed, the chord is over: a late copy of a header task must not run it again.
                # A chord whose header failed keeps its saved results; dropping its size is enough.
                if claim is not None:
                    keys = [ckey, skey] if join_failed else [ckey, jkey, tkey, skey]
                    if interrupted:
                        # A time limit passed before the body went out: reporting that failure ends the chord.
                        keys = [ckey]
                    await self._arelease_chord_claim(gid, keys, claim)

    # The async scripts are not cached: they belong to the client of one event
    # loop, and registering one only hashes it.

    @property
    def _achord_claim_extend_script(self):
        return self.async_client.register_script(self._CHORD_CLAIM_EXTEND_LUA)

    @property
    def _achord_release_script(self):
        return self.async_client.register_script(self._CHORD_RELEASE_LUA)

    async def _arelease_chord_claim(self, gid, keys, claim):
        """Async version of _release_chord_claim."""
        try:
            released = await self._awith_store_retry(
                partial(self._achord_release_script, keys=keys, args=[claim, self._chord_done_expires()])
            )
        except Exception:
            logger.exception("Chord %r keys not cleaned up; they expire on their own", gid)
            return
        if not released:
            logger.warning("Chord %r lost its dispatch claim before cleanup; its keys expire on their own", gid)

    async def aset_chord_size(self, group_id, chord_size):
        """Async version of set_chord_size."""

        async def store():
            await self.adelete(self.get_key_for_group(group_id, ".c"))
            await self.aset(self.get_key_for_group(group_id, ".s"), chord_size, expires=self.chord_expires)

        await self._awith_store_retry(store)

    def _create_client(self, **params):
        # No more than one per thread that uses the backend, but redis-py 8 sets a limit of 100.
        params["max_connections"] = params.get("max_connections") or UNLIMITED_CONNECTIONS
        pool = self._get_pool(**params)
        follow_token_rotation(params.get("credential_provider"), pool)
        return self._get_client()(
            connection_pool=pool,
        )

    def _get_client(self):
        return self.redis.StrictRedis

    def _get_pool(self, **params):
        return self.ConnectionPool(**params)

    @property
    def ConnectionPool(self):
        if self._ConnectionPool is None:
            self._ConnectionPool = self.redis.ConnectionPool
        return self._ConnectionPool

    @cached_property
    def client(self):
        return self._create_client(**self.connparams)

    # --- Async client and methods ---

    def _get_async_client_class(self):
        return self._aiolib.Redis

    def _get_async_connection_pool_class(self):
        return self._aiolib.BlockingConnectionPool

    def _get_async_pool(self, **params):
        params.update(self._async_pool_limits(params))
        return self._get_async_connection_pool_class()(**params)

    @staticmethod
    def _async_pool_limits(params):
        """The size of an async pool, and how long a command waits for one of its connections.

        Any number of tasks can report at once. A connection is back once its
        command is answered or timed out, so the socket timeout bounds the wait.
        """
        return {
            "max_connections": params.get("max_connections") or DEFAULT_MAX_CONNECTIONS,
            "timeout": params.get("socket_timeout") or DEFAULT_POOL_TIMEOUT,
        }

    def _create_async_client(self, **params):
        pool = self._get_async_pool(**params)
        follow_token_rotation(params.get("credential_provider"), pool)
        return self._get_async_client_class()(connection_pool=pool)

    def _async_connparams(self):
        """``connparams`` with the connection class swapped for its async twin.

        The sync and async client libraries keep separate connection class
        hierarchies. A ``rediss://`` or ``socket://`` URL puts a sync
        ``SSLConnection`` or ``UnixDomainSocketConnection`` in connparams,
        and an async pool holding one connects with blocking socket code and
        then fails on the first command.
        """
        params = dict(self.connparams)
        connection_class = params.get("connection_class")
        if connection_class is None:
            return params
        name = connection_class.__name__
        async_class = getattr(self._aiolib, name, None)
        if async_class is None:
            raise ImproperlyConfigured(E_REDIS_NO_ASYNC_CONNECTION_CLASS.strip().format(name))
        params["connection_class"] = async_class
        return params

    @property
    def async_client(self):
        """The async Redis client of the running event loop; its connections work on no other."""
        loop = asyncio.get_running_loop()
        # No lock: only the thread that runs a loop adds or closes its client.
        cached = self._async_clients.get(loop)
        if cached is not None:
            return cached[0]
        drop_closed_loops(self._async_clients)
        client = self._create_async_client(**self._async_connparams())
        aclose_client = self._aclose_client
        # Weak, so that a dropped backend is freed at once and its client closed
        # before the finalizers of the connections run.
        backend_ref = weakref.ref(self)

        async def close():
            if (backend := backend_ref()) is not None:
                backend._async_clients.pop(loop, None)
            await aclose_client(client)

        self._async_clients[loop] = client, close_with_loop(loop, close)
        return client

    @classmethod
    async def _aclose_client(cls, client):
        """Close an async client, not waiting long for a server that is gone."""
        try:
            async with asyncio.timeout(ASYNC_CLOSE_TIMEOUT):
                await client.aclose(close_connection_pool=True)
        except Exception:
            logger.debug("Async result client not closed cleanly", exc_info=True)

    async def aget(self, key):
        """Async version of get."""
        return await self.async_client.get(key)

    async def amget(self, keys):
        """Async version of mget."""
        return await self.async_client.mget(keys)

    async def aset(self, key, value, expires=None, **retry_policy):
        """Async version of set."""
        if isinstance(value, str) and len(value) > self._MAX_STR_VALUE_SIZE:
            raise BackendStoreError("value too large for Redis backend")
        # For async, we don't use retry_over_time - caller should handle retries
        await self._aset(key, value, expires)

    async def _aset(self, key, value, expires=None):
        """Async version of _set."""
        if expires is None:
            expires = self.expires
        if expires:
            await self.async_client.setex(key, expires, value)
        else:
            await self.async_client.set(key, value)

    @property
    def _astore_result_script(self):
        """Registered Lua script for atomic _astore_result (JSON path)."""
        return self.async_client.register_script(self._STORE_RESULTS_LUA)

    async def _astore_result(self, task_id, result, state, traceback=None, request=None, overwrite_only=None, **kwargs):
        """Atomic check-then-SET via Lua when serializer is JSON.

        One script call instead of the two round trips used by the
        :class:`BaseKeyValueStoreBackend` default (GET + decode + SET), under
        the same rule, :meth:`states_not_to_overwrite`. A revoked task that
        goes on to fail, or a retry that finally succeeds, has to be able to
        record its outcome. The results stored in one pass of the event loop
        share the call, see :meth:`_astore_batched`.

        For non-JSON serializers, and for a compressed payload that cjson
        cannot read either, we can't peek at the status field inside Lua, so
        fall back to the base implementation.
        """
        if self.serializer != "json" or self.compression:
            return await super()._astore_result(
                task_id, result, state, traceback, request=request, overwrite_only=overwrite_only, **kwargs
            )

        meta = self._get_result_meta(result=result, state=state, traceback=traceback, request=request)
        meta["task_id"] = bytes_to_str(task_id)
        encoded = self.encode(meta)
        existing = await self._astore_batched(
            self.get_key_for_task(task_id),
            encoded,
            self._expires_seconds(state),
            self._write_guard(state, overwrite_only),
        )
        if existing is not None:
            self._log_dropped_write(task_id, existing, state)
        return result

    async def _astore_batched(self, key, encoded, expires, guard):
        """Run the store script for one result, together with the others stored alongside it.

        A script call per result was a round trip per task, the largest
        single cost of a loop worker. The first result stored in a pass of
        the event loop opens a batch and starts the task that sends it; every
        result stored before that task runs joins the batch, and the batch
        goes out as one script call. The script handles the writes in the
        order they were made, so two writes to one key behave as they would
        one after the other. Each caller returns once its own write has
        landed, with the stored state that won over it if one did, and sees
        the error if the call or its own write failed.

        Every loop worker shares this backend and runs its own event loop, so
        each loop keeps its own batch.
        """
        loop = asyncio.get_running_loop()
        batch = self._store_batches.get(loop)
        if batch is None or len(batch.writes) >= MAX_STORE_BATCH or batch.size + len(encoded) > MAX_STORE_BATCH_SIZE:
            done = loop.create_future()
            # Every waiter reads the outcome through a shield, and one that
            # was cancelled never does, which asyncio would log as never
            # retrieved.
            done.add_done_callback(_consume_outcome)
            batch = self._store_batches[loop] = _StoreBatch(done)
            # Not loop.create_task: an eager task would send the batch before anybody has joined it.
            flush = asyncio.Task(self._aflush_stores(loop, batch), loop=loop)
            self._store_flushes.add(flush)
            flush.add_done_callback(partial(self._stores_flushed, loop, batch))
        index = len(batch.writes)
        batch.writes.append((key, encoded, expires, guard))
        batch.size += len(encoded)
        # Shielded: a task that is cancelled while waiting must not cancel
        # the writes of everyone else in the batch.
        return self._raise_failed_write((await asyncio.shield(batch.done))[index])

    def _stores_flushed(self, loop, batch, flush):
        """Release a batch however its task ended, cancelled before it ran included."""
        self._store_flushes.discard(flush)
        if self._store_batches.get(loop) is batch:
            del self._store_batches[loop]
        if not batch.done.done():
            batch.done.cancel()

    async def _aflush_stores(self, loop, batch):
        # Results stored from here on open the next batch.
        if self._store_batches.get(loop) is batch:
            del self._store_batches[loop]
        args = []
        for _, encoded, expires, guard in batch.writes:
            args += (encoded, expires, *guard)
        try:
            won = await self._astore_result_script(keys=[key for key, *_ in batch.writes], args=args)
        except asyncio.CancelledError:
            batch.done.cancel()
            raise
        except Exception as exc:
            batch.done.set_exception(exc)
        else:
            batch.done.set_result(won)

    async def adelete(self, key):
        """Async version of delete."""
        await self.async_client.delete(key)

    async def aincr(self, key):
        """Async version of incr."""
        return await self.async_client.incr(key)

    async def aexpire(self, key, value):
        """Async version of expire."""
        return await self.async_client.expire(key, value)

    async def atask_result_exists(self, task_id):
        """Async version of task_result_exists, using the native async client."""
        return bool(await self._awith_retry(partial(self.aget, self.get_key_for_task(task_id))))

    async def _aget_task_meta_for(self, task_id):
        """Async version of _get_task_meta_for."""
        meta = await self.aget(self.get_key_for_task(task_id))
        if not meta:
            return {"status": states.PENDING, "result": None}
        return self.decode_result(meta)

    async def await_for_pending(
        self,
        result,
        timeout=None,
        interval=0.5,
        no_ack=True,
        on_message=None,
        on_interval=None,
        callback=None,
        propagate=True,
    ):
        """Async version of wait_for_pending - wait for task result."""
        self._ensure_not_eager()
        meta = await self.await_for(
            result.id,
            timeout=timeout,
            interval=interval,
            on_interval=on_interval,
            on_message=on_message,
            no_ack=no_ack,
        )
        if meta:
            result._maybe_set_cache(meta)
            return result.maybe_throw(propagate=propagate, callback=callback)

    async def await_for(self, task_id, timeout=None, interval=0.5, no_ack=True, on_interval=None, on_message=None):
        """Async version of wait_for - poll for task result.

        The wait never overshoots ``timeout``: the last sleep is trimmed to
        whatever is left of it, so a 50 ms deadline does not cost a full
        poll interval.
        """
        self._ensure_not_eager()
        deadline = None if timeout is None else monotonic() + timeout

        while True:
            meta = await self._aread_until(deadline, partial(self.aget_task_meta, task_id))
            if on_message is not None:
                on_message(meta)
            if meta["status"] in states.READY_STATES:
                return meta
            if on_interval:
                on_interval()
            sleep_for = interval
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("The operation timed out.")
                sleep_for = min(interval, remaining)
            await asyncio.sleep(sleep_for)

    async def aforget(self, task_id):
        """Async version of forget."""
        self._cache.pop(task_id, None)
        await self._awith_store_retry(partial(self.adelete, self.get_key_for_task(task_id)))

    async def asave_group(self, group_id, result):
        """Async version of save_group."""
        encoded = self.encode({"result": result.as_tuple()})
        await self._awith_store_retry(partial(self.aset, self.get_key_for_group(group_id), encoded))
        return result

    async def adelete_group(self, group_id):
        """Async version of delete_group."""
        self._cache.pop(group_id, None)
        await self._awith_store_retry(partial(self.adelete, self.get_key_for_group(group_id)))

    async def arestore_group(self, group_id, cache=True):
        """Async version of restore_group.

        The cache entry is the group meta dict rather than the result, so
        that entries written here and by the sync path are interchangeable.
        """
        meta = self._cache.get(group_id) if cache else None
        if meta is None:
            raw = await self._awith_store_retry(partial(self.aget, self.get_key_for_group(group_id)))
            if not raw:
                return None
            meta = self.decode(raw)
            meta["result"] = result_from_tuple(meta["result"], self.app)
            if cache:
                self._cache[group_id] = meta
        return meta["result"]

    async def aget_many(
        self,
        task_ids,
        timeout=None,
        interval=0.5,
        no_ack=True,
        on_message=None,
        on_interval=None,
        max_iterations=None,
        READY_STATES=states.READY_STATES,
    ):
        """Async version of get_many - fetch multiple task results."""
        interval = 0.5 if interval is None else interval
        ids = task_ids if isinstance(task_ids, set) else set(task_ids)
        cached_ids = set()
        cache = self._cache
        results = []

        # First yield cached results
        for task_id in ids:
            try:
                cached = cache[task_id]
            except KeyError:
                pass
            else:
                if cached["status"] in READY_STATES:
                    results.append((bytes_to_str(task_id), cached))
                    cached_ids.add(task_id)

        ids.difference_update(cached_ids)
        iterations = 0
        time_elapsed = 0.0

        while ids:
            keys = list(ids)
            started = monotonic()
            deadline = None if timeout is None else started + timeout - time_elapsed
            values = await self._aread_until(deadline, partial(self.amget, [self.get_key_for_task(k) for k in keys]))
            r = self._mget_to_results(values, keys, READY_STATES)
            cache.update(r)
            ids.difference_update({bytes_to_str(v) for v in r})
            # The backend request counts against the deadline, not only the sleep.
            time_elapsed += monotonic() - started
            for key, value in r.items():
                if on_message is not None:
                    on_message(value)
                results.append((bytes_to_str(key), value))
            if not ids:
                # Nothing left to time out on, as in `wait_for`.
                break
            # Not truthiness: a timeout of 0 polls once, it does not wait forever
            # (upstream 1ea3d4f64).
            if timeout is not None and time_elapsed >= timeout:
                raise TimeoutError(f"Operation timed out ({timeout})")
            if on_interval:
                started = monotonic()
                on_interval()
                time_elapsed += monotonic() - started
                if timeout is not None and time_elapsed >= timeout:
                    raise TimeoutError(f"Operation timed out ({timeout})")
            iterations += 1
            if max_iterations and iterations >= max_iterations:
                # No poll follows, so a sleep would only delay the caller.
                break
            # Sleeping a whole interval would round a sub-interval timeout up.
            nap = interval if timeout is None else min(interval, timeout - time_elapsed)
            await asyncio.sleep(nap)
            time_elapsed += nap

        return results

    async def aiter_native(self, result, timeout=None, interval=0.5, no_ack=True, on_message=None, on_interval=None):
        """Async version of iter_native - iterate over task results."""
        self._ensure_not_eager()
        results = result.results
        if not results:
            return []

        all_results = []
        remaining = {}
        for res in results:
            # Check if it's a ResultSet (has .results attribute)
            if hasattr(res, "results") and hasattr(res, "id"):
                all_results.append((res.id, res.results))
            else:
                remaining[res.id] = res

        if remaining:
            many_results = await self.aget_many(
                remaining,
                timeout=timeout,
                interval=interval,
                no_ack=no_ack,
                on_message=on_message,
                on_interval=on_interval,
            )
            for task_id, meta in many_results:
                remaining[task_id]._maybe_set_cache(meta)
                all_results.append((task_id, meta))

        return all_results

    async def _aset_with_state(self, key, value, state):
        """Async version of _set_with_state using native async Redis client."""
        if state == states.FAILURE:
            return await self._aset(key, value, self.failure_expires)
        return await self._aset(key, value)

    def __reduce__(self, args=(), kwargs=None):
        kwargs = {} if not kwargs else kwargs
        return super().__reduce__(args, dict(kwargs, expires=self.expires, url=self.url))


# The sentinel classes are imported from their submodule rather than reached
# through the parent package: an interrupted first `import redis` evicts the
# parent, and the one a retry builds never gets its `sentinel` attribute back
# (upstream kombu 9799a6d6).
try:
    from redis import SSLConnection as _RedisSSLConnectionBase
    from redis.sentinel import SentinelManagedConnection as _RedisSentinelManagedConnection

    class SentinelManagedSSLConnection(_RedisSentinelManagedConnection, _RedisSSLConnectionBase):
        """Connect to a Valkey/Redis server using Sentinel + TLS."""

except ImportError:
    try:
        from valkey import SSLConnection as _ValkeySSLConnectionBase
        from valkey.sentinel import SentinelManagedConnection as _ValkeySentinelManagedConnection

        class SentinelManagedSSLConnection(  # type: ignore[no-redef]
            _ValkeySentinelManagedConnection, _ValkeySSLConnectionBase
        ):
            """Connect to a Valkey/Redis server using Sentinel + TLS."""

    except ImportError:
        SentinelManagedSSLConnection = None  # type: ignore[assignment,misc]


class SentinelBackend(RedisBackend):
    """Valkey/Redis sentinel task result store."""

    # URL looks like `sentinel://0.0.0.0:26347/3;sentinel://0.0.0.0:26348/3`
    _SERVER_URI_SEPARATOR = ";"

    sentinel = None
    connection_class_ssl = SentinelManagedSSLConnection  # type: ignore[assignment]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Resolve sentinel module: check class attribute first (tests), then library
        if self.sentinel is None:
            self.sentinel = getattr(self.redis, "sentinel", None)
        if self.sentinel is None and isinstance(self.redis, ModuleType):
            try:
                self.sentinel = import_module(f"{self.redis.__name__}.sentinel")
            except ImportError:
                pass
        if self.sentinel is None:
            raise ImproperlyConfigured(E_REDIS_SENTINEL_MISSING.strip())

    def as_uri(self, include_password=False):
        """Return the server addresses as URIs, sanitizing the password or not."""
        # Allow superclass to do work if we don't need to force sanitization
        if include_password:
            return super().as_uri(
                include_password=include_password,
            )
        # Otherwise we need to ensure that all components get sanitized rather
        # by passing them one by one to the `kombu` helper
        uri_chunks = (maybe_sanitize_url(chunk) for chunk in (self.url or "").split(self._SERVER_URI_SEPARATOR))
        # Similar to the superclass, strip the trailing slash from URIs with
        # all components empty other than the scheme
        return self._SERVER_URI_SEPARATOR.join(uri[:-1] if uri.endswith(":///") else uri for uri in uri_chunks)

    def _params_from_url(self, url, defaults):
        chunks = url.split(self._SERVER_URI_SEPARATOR)
        connparams = dict(defaults, hosts=[])
        for chunk in chunks:
            data = super()._params_from_url(url=chunk, defaults=defaults)
            connparams["hosts"].append(data)
        for param in ("host", "port", "db", "password"):
            # No password is there when a credential provider is.
            connparams.pop(param, None)

        # Adding db/password/username in connparams to connect to the correct
        # instance. Without the username an ACL-protected master rejects the
        # connection (upstream 9f0a61c61).
        for param in ("db", "password", "username"):
            if connparams["hosts"] and param in connparams["hosts"][0]:
                connparams[param] = connparams["hosts"][0].get(param)
        return connparams

    def _get_sentinel_instance(self, **params):
        connparams = params.copy()

        hosts = connparams.pop("hosts")
        min_other_sentinels = self._transport_options.get("min_other_sentinels", 0)
        sentinel_kwargs = self._transport_options.get("sentinel_kwargs", {})

        sentinel_instance = self.sentinel.Sentinel(
            [(cp["host"], cp["port"]) for cp in hosts],
            min_other_sentinels=min_other_sentinels,
            sentinel_kwargs=sentinel_kwargs,
            **connparams,
        )

        return sentinel_instance

    def _get_pool(self, **params):
        return self._master_for(self._get_sentinel_instance(**params), self._get_client(), params)

    def _get_async_sentinel_instance(self, **params):
        connparams = params.copy()
        hosts = connparams.pop("hosts")
        return self._aiolib.sentinel.Sentinel(
            [(cp["host"], cp["port"]) for cp in hosts],
            min_other_sentinels=self._transport_options.get("min_other_sentinels", 0),
            sentinel_kwargs=self._transport_options.get("sentinel_kwargs", {}),
            **connparams,
        )

    def _get_async_pool(self, **params):
        class Pool(self._aiolib.SentinelConnectionPool, self._get_async_connection_pool_class()):
            """A pool that follows the master and makes a command wait while it is full."""

        return self._master_for(
            self._get_async_sentinel_instance(**params),
            self._get_async_client_class(),
            params,
            connection_pool_class=Pool,
            **self._async_pool_limits(params),
        )

    @classmethod
    async def _aclose_client(cls, client):
        # The pool asks the sentinels for the master through clients of its own.
        aclose = super()._aclose_client
        await asyncio.gather(*map(aclose, [client, *client.connection_pool.sentinel_manager.sentinels]))

    def _master_for(self, sentinel_instance, client_class, params, **pool_params):
        # The sentinel's own credentials do not carry over to the master, so
        # they have to be handed to master_for() as well (upstream 9f0a61c61).
        credentials = {k: params[k] for k in ("username", "password") if k in params}
        # Positional, because each library names the class after itself.
        return sentinel_instance.master_for(
            self._transport_options.get("master_name", None),
            client_class,
            **credentials,
            **pool_params,
        ).connection_pool
