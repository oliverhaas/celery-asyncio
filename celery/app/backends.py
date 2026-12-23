# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Backend selection."""

import sys
import types

from celery._state import current_app
from celery.exceptions import ImproperlyConfigured, reraise
from celery.utils.imports import load_extension_class_names, symbol_by_name

__all__ = ("by_name", "by_url")

UNKNOWN_BACKEND = """
Unknown result backend: {0!r}.  Did you spell that correctly? ({1!r})
"""

REMOVED_BACKEND = """
celery-asyncio has no {0!r} result backend. Use redis://, valkey://, sentinel:// or postgresql://,
or file:// or cache+memory:// for tests. Without result_backend, tasks run and their results are dropped.
"""

BACKEND_ALIASES = {
    "cache": "celery.backends.cache:CacheBackend",
    "valkey": "celery.backends.valkey_redis:RedisBackend",
    "valkeys": "celery.backends.valkey_redis:RedisBackend",
    "redis": "celery.backends.valkey_redis:RedisBackend",
    "rediss": "celery.backends.valkey_redis:RedisBackend",
    "sentinel": "celery.backends.valkey_redis:SentinelBackend",
    "postgres": "celery.backends.postgres:PostgresBackend",
    "postgresql": "celery.backends.postgres:PostgresBackend",
    "file": "celery.backends.filesystem:FilesystemBackend",
    "disabled": "celery.backends.base:DisabledBackend",
}

#: Backends of classic Celery that this package does not have.
REMOVED_BACKENDS = frozenset(
    {
        "arangodb",
        "azureblockblob",
        "cassandra",
        "consul",
        "cosmosdbsql",
        "couchbase",
        "couchdb",
        "database",
        "db",
        "dynamodb",
        "elasticsearch",
        "gs",
        "mongodb",
        "riak",
        "rpc",
        "s3",
    }
)


def by_name(backend=None, loader=None, extension_namespace="celery.result_backends"):
    """Get backend class by name/alias."""
    backend = backend or "disabled"
    loader = loader or current_app.loader
    aliases = dict(BACKEND_ALIASES, **loader.override_backends)
    aliases.update(load_extension_class_names(extension_namespace))
    if isinstance(backend, str) and backend in REMOVED_BACKENDS and backend not in aliases:
        raise ImproperlyConfigured(REMOVED_BACKEND.strip().format(backend))
    try:
        cls = symbol_by_name(backend, aliases)
    except ValueError as exc:
        reraise(
            ImproperlyConfigured, ImproperlyConfigured(UNKNOWN_BACKEND.strip().format(backend, exc)), sys.exc_info()[2]
        )
    if isinstance(cls, types.ModuleType):
        raise ImproperlyConfigured(UNKNOWN_BACKEND.strip().format(backend, "is a Python module, not a backend class."))
    return cls


def by_url(backend=None, loader=None):
    """Get backend class by URL."""
    url = None
    # `backend` may also be a Backend class, which has no URL (upstream c1fd34ebc).
    if isinstance(backend, str) and "://" in backend:
        url = backend
        scheme, _, _ = url.partition("://")
        if "+" in scheme:
            backend, url = url.split("+", 1)
        else:
            backend = scheme
    return by_name(backend, loader), url
