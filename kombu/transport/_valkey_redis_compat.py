"""Valkey/Redis client library compatibility layer.

Supports both valkey-py and redis-py with identical APIs.
URL scheme selects the preferred library with fallback:
  - valkey:// / valkeys:// → prefer valkey-py, fallback redis-py
  - redis:// / rediss:// → prefer redis-py, fallback valkey-py
  - No scheme / unknown → prefer valkey-py (OSI-licensed)
"""

import asyncio
import inspect
import logging
import re
import threading
import types
import weakref
from collections.abc import Iterator
from ssl import CERT_NONE, CERT_OPTIONAL, CERT_REQUIRED
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

logger = logging.getLogger("kombu.transport.valkey_redis")

_VALKEY_AVAILABLE = False
_REDIS_AVAILABLE = False

# The _AVAILABLE flags are the runtime gate; type checkers see the unguarded
# imports so the module attributes below resolve without a None in every union.
# From the submodule: a package re-imported after an interrupted first import lacks it as an attribute.
if TYPE_CHECKING:
    import redis
    import valkey
    from redis import credentials as redis_credentials
    from redis import exceptions as redis_exceptions
    from valkey import exceptions as valkey_exceptions

    _VALKEY_AVAILABLE = True
    _REDIS_AVAILABLE = True
else:
    try:
        import valkey
        from valkey import exceptions as valkey_exceptions

        _VALKEY_AVAILABLE = True
    except ImportError:
        valkey = valkey_exceptions = None

    try:
        import redis
        from redis import credentials as redis_credentials
        from redis import exceptions as redis_exceptions

        _REDIS_AVAILABLE = True
    except ImportError:
        redis = redis_credentials = redis_exceptions = None


def resolve_lib(url: str = "") -> types.ModuleType:
    """Return the valkey or redis module based on URL scheme + availability.

    Raises ImportError if neither library is installed.
    """
    scheme = urlparse(url).scheme.lower().removesuffix("+socket") if url else ""

    if scheme in ("valkey", "valkeys"):
        if _VALKEY_AVAILABLE:
            return valkey
        if _REDIS_AVAILABLE:
            return redis
    elif scheme in ("redis", "rediss"):
        if _REDIS_AVAILABLE:
            return redis
        if _VALKEY_AVAILABLE:
            return valkey
    else:
        # No scheme or unknown → prefer valkey (OSI-licensed)
        if _VALKEY_AVAILABLE:
            return valkey
        if _REDIS_AVAILABLE:
            return redis

    raise ImportError(
        "A Valkey/Redis client library is required. Install one with: pip install valkey  OR  pip install redis",
    )


def resolve_async_lib(url: str = "") -> types.ModuleType:
    """Return the async sub-module (valkey.asyncio or redis.asyncio)."""
    lib = resolve_lib(url)
    return lib.asyncio


#: `ssl_cert_reqs` as the ``ssl`` module has it → as the libraries call it. The async
#: client of valkey-py does not take the constants.
_CERT_REQS: dict[Any, str] = {
    "CERT_REQUIRED": "required",
    "CERT_OPTIONAL": "optional",
    "CERT_NONE": "none",
    CERT_REQUIRED: "required",
    CERT_OPTIONAL: "optional",
    CERT_NONE: "none",
}


def client_cert_reqs(value: Any) -> Any:
    """Translate `ssl_cert_reqs` for the libraries, which refuse a name they do not know."""
    return _CERT_REQS.get(value, value)


def normalize_url(url: str, lib: types.ModuleType) -> str:
    """Rewrite a broker URL for `lib`: valkey:// → redis:// or vice versa, sockets, and `ssl_cert_reqs`.

    Each library only accepts its own URL scheme, and ``unix://`` for a socket.
    """
    url, sockets = re.subn(r"^(redis|valkey)\+socket://", "unix://", url, flags=re.IGNORECASE)
    if sockets:
        return re.sub(r"(?<=[?&])virtual_host=", "db=", url)
    url = re.sub(r"(?<=[?&]ssl_cert_reqs=)\w+", lambda match: client_cert_reqs(match[0]), url)
    lib_name = lib.__name__  # "redis" or "valkey"
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()

    if lib_name == "redis" and scheme in ("valkey", "valkeys"):
        new_scheme = "rediss" if scheme == "valkeys" else "redis"
        return parsed._replace(scheme=new_scheme).geturl()
    if lib_name == "valkey" and scheme in ("redis", "rediss"):
        new_scheme = "valkeys" if scheme == "rediss" else "valkey"
        return parsed._replace(scheme=new_scheme).geturl()
    return url


class _Done:
    """Can be awaited or ignored: a provider calls its callback either way."""

    def __await__(self) -> Iterator[None]:
        return iter(())


class _TokenRelay:
    """Passes the new tokens of one streaming credential provider to all pools that use it.

    A provider may keep a single callback, as the one of ``redis-entraid``
    does, so the pools cannot each register their own.
    """

    def __init__(self) -> None:
        # The loop of an async pool, which only that loop may use, else None.
        self.pools: weakref.WeakKeyDictionary[Any, asyncio.AbstractEventLoop | None] = weakref.WeakKeyDictionary()
        self._tasks: set[asyncio.Task[None]] = set()

    def __call__(self, token: Any) -> Any:
        with _token_relays_lock:
            pools = list(self.pools.items())
        sync_pools = []
        for pool, loop in pools:
            if loop is None:
                sync_pools.append(pool)
                continue
            try:
                loop.call_soon_threadsafe(self._start, loop, pool, token)
            except RuntimeError:
                # The loop is closed, and the connections of the pool with it.
                continue
        if sync_pools:
            # In a thread, because the provider may call from an event loop.
            threading.Thread(target=self._re_auth, args=(sync_pools, token), daemon=True).start()
        return _Done()

    def _start(self, loop: asyncio.AbstractEventLoop, pool: Any, token: Any) -> None:
        task = loop.create_task(self._re_auth_async(pool, token))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _re_auth_async(pool: Any, token: Any) -> None:
        try:
            await pool.re_auth_callback(token)
        except Exception:
            logger.warning("Could not send the new token on every Redis connection.", exc_info=True)

    @staticmethod
    def _re_auth(pools: list[Any], token: Any) -> None:
        for pool in pools:
            try:
                pool.re_auth_callback(token)
            except Exception:
                logger.warning("Could not send the new token on every Redis connection.", exc_info=True)


_token_relays: dict[int, _TokenRelay] = {}
# Reentrant, as a provider may pass its current token on while it registers the callback.
_token_relays_lock = threading.RLock()


def follow_token_rotation(provider: Any, pool: Any) -> None:
    """Send each new token of a streaming ``provider`` on the open connections of ``pool``.

    Does nothing for any other provider. An async pool belongs to the running loop.
    """
    if not _REDIS_AVAILABLE or not isinstance(provider, redis_credentials.StreamingCredentialProvider):
        return
    if not hasattr(pool, "re_auth_callback"):
        # valkey-py cannot replace the credentials of an open connection.
        return
    loop = asyncio.get_running_loop() if inspect.iscoroutinefunction(pool.re_auth_callback) else None
    with _token_relays_lock:
        relay = _token_relays.get(id(provider))
        if relay is None:
            relay = _token_relays[id(provider)] = _TokenRelay()
            weakref.finalize(provider, _token_relays.pop, id(provider), None)
            provider.on_next(relay)
        relay.pools[pool] = loop


def get_all_connection_errors() -> tuple[type[Exception], ...]:
    """Return connection error classes from ALL installed libraries."""
    errors: list[type[Exception]] = []
    if _REDIS_AVAILABLE:
        errors.extend(
            [
                redis_exceptions.ConnectionError,
                redis_exceptions.BusyLoadingError,
                redis_exceptions.TimeoutError,
                # The node became a replica: no write works on this connection any more.
                redis_exceptions.ReadOnlyError,
            ],
        )
    if _VALKEY_AVAILABLE:
        errors.extend(
            [
                valkey_exceptions.ConnectionError,
                valkey_exceptions.BusyLoadingError,
                valkey_exceptions.TimeoutError,
                valkey_exceptions.ReadOnlyError,
            ],
        )
    return tuple(errors)


def get_all_channel_errors() -> tuple[type[Exception], ...]:
    """Return channel error classes from ALL installed libraries."""
    errors: list[type[Exception]] = []
    if _REDIS_AVAILABLE:
        errors.extend(
            [
                redis_exceptions.DataError,
                redis_exceptions.ResponseError,
            ],
        )
    if _VALKEY_AVAILABLE:
        errors.extend(
            [
                valkey_exceptions.DataError,
                valkey_exceptions.ResponseError,
            ],
        )
    return tuple(errors)
