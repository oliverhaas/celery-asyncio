"""PostgreSQL result backend on psycopg 3, woken through LISTEN/NOTIFY."""

import asyncio
import builtins
import contextlib
import hashlib
import os
import threading
import time
import weakref
from collections.abc import AsyncGenerator, Callable, Generator
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, LiteralString

from kombu.utils.encoding import bytes_to_str, ensure_bytes
from kombu.utils.uuid import uuid

from celery import states
from celery.canvas import maybe_signature
from celery.exceptions import ChordError, ImproperlyConfigured
from celery.exceptions import TimeoutError as CeleryTimeoutError
from celery.result import GroupResult, ResultSet, result_from_tuple
from celery.utils.eventloop import close_with_loop
from celery.utils.functional import _regen
from celery.utils.log import get_logger

from .asynchronous import AsyncBackendMixin
from .base import BaseKeyValueStoreBackend

if TYPE_CHECKING:
    import psycopg
    from kombu.utils import postgres as pg
    from psycopg import sql
    from psycopg_pool import PoolClosed
else:
    try:
        import psycopg
        from kombu.utils import postgres as pg
        from psycopg import sql
        from psycopg_pool import PoolClosed
    except ImportError:
        psycopg = pg = sql = PoolClosed = None

__all__ = ("PostgresBackend",)

logger = get_logger(__name__)

E_PSYCOPG_MISSING = "The PostgreSQL result backend needs psycopg 3: pip install 'celery-asyncio[postgres]'"
E_URL_MISSING = "The PostgreSQL result backend requires a database URL."

DEFAULT_TABLE_PREFIX = "celery_"
DEFAULT_POLLING_INTERVAL = 2.0
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_POOL_MIN_SIZE = 1
DEFAULT_POOL_MAX_SIZE = 10

#: Seconds a claim on the dispatch of a chord's body lasts after its worker died.
CHORD_CLAIM_EXPIRES = 6
#: Seconds after which a worker renews its claim while it reads the parts and sends the body.
CHORD_CLAIM_RENEW_INTERVAL = 2
#: Seconds a finished chord stays marked done so a late redelivery of a
#: header task cannot dispatch the body again.
CHORD_DONE_EXPIRES = 300
#: Seconds in which adding a task to a chord may be tried again without counting it twice.
CHORD_ADD_EXPIRES = 3600

#: Seconds the async listener waits for a notification before checking liveness.
LISTENER_CHECK_INTERVAL = 30.0
#: Longest wait before the async listener reconnects after a drop.
MAX_RECONNECT_DELAY = 10.0
#: PostgreSQL pg_notify payload ceiling is 8000 bytes; leave headroom for UTF-8.
MAX_NOTIFY_PAYLOAD_BYTES = 7900
#: Longest identifier PostgreSQL keeps: table, index and LISTEN/NOTIFY channel names.
MAX_CHANNEL_LENGTH = 63
#: Seconds a caller that waits for a result goes on while the server is gone, as during a restart.
RESTART_TIMEOUT = 30.0
#: Seconds between its tries to read the result meanwhile.
REREAD_INTERVAL = 0.5

#: Pools inherited across os.fork() are kept alive here so neither GC nor
#: finalizers call PQfinish() on sockets still owned by the parent process.
_ABANDONED_POOLS: list[Any] = []
_LIVE_BACKENDS: weakref.WeakSet[PostgresBackend] = weakref.WeakSet()


def _after_fork_in_child() -> None:
    for backend in list(_LIVE_BACKENDS):
        backend._reset_after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


class PostgresBackend(BaseKeyValueStoreBackend, AsyncBackendMixin):
    """PostgreSQL task result backend on psycopg 3."""

    supports_autoexpire = False
    #: Finished chords and failed results have an expiry of their own.
    always_needs_cleanup = True
    supports_native_join = True
    supports_result_compression = True
    supports_failure_expires = True

    connection_errors: tuple[type[BaseException], ...] = (OSError,) if pg is None else pg.CONNECTION_ERRORS
    channel_errors: tuple[type[BaseException], ...] = () if pg is None else pg.CHANNEL_ERRORS

    def __init__(self, url: str | None = None, **kwargs: Any) -> None:
        if psycopg is None:
            raise ImproperlyConfigured(E_PSYCOPG_MISSING)
        if not url:
            raise ImproperlyConfigured(E_URL_MISSING)

        normalized_url = pg.normalize_url(url)
        super().__init__(url=normalized_url, **kwargs)
        self.url: str = normalized_url

        conf = self.app.conf
        # The pools are, so all threads can share the connections of one backend.
        self.thread_safe = conf.get("result_backend_thread_safe", True)
        self._chord_expires = conf.get("result_chord_expires")
        self._failure_expires = conf.get("result_failure_expires")

        options = conf.get("result_backend_transport_options") or {}
        self._schema: str | None = options.get("schema")
        self._prefix: str = options.get("table_prefix", DEFAULT_TABLE_PREFIX)
        # PostgreSQL cuts longer names short, and two tables could end up with the same one.
        if len(f"{self._prefix}chord_part_expires".encode()) > MAX_CHANNEL_LENGTH:
            raise ValueError(f"table_prefix {self._prefix!r} makes table names longer than {MAX_CHANNEL_LENGTH} bytes")
        self._unlogged = bool(options.get("unlogged", False))
        self._create_tables = bool(options.get("create_tables", True))
        self._synchronous_commit: str | None = options.get("synchronous_commit")
        self._polling_interval = _option_seconds(options, "polling_interval", DEFAULT_POLLING_INTERVAL)
        self._connect_timeout = _option_seconds(options, "connect_timeout", DEFAULT_CONNECT_TIMEOUT)
        self._pool_min_size = _option_int(options, "pool_min_size", DEFAULT_POOL_MIN_SIZE, minimum=0)
        self._pool_max_size = _option_int(
            options,
            "pool_max_size",
            max(DEFAULT_POOL_MAX_SIZE, self._pool_min_size),
            minimum=max(1, self._pool_min_size),
        )

        self.result_channel = _channel_name(self._schema, self._prefix, "result")
        self._sql = _Statements(self._schema, self._prefix, self._unlogged)
        self._task_keyprefix_str = _id_to_str(self.task_keyprefix)

        self._tables_created = False
        self._tables_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._sync_pool: Any = None
        self._sync_pool_pid: int | None = None
        self._sync_finalizer: weakref.finalize | None = None

        self._async_states_lock = threading.Lock()
        self._async_states: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopState] = (
            weakref.WeakKeyDictionary()
        )
        _LIVE_BACKENDS.add(self)

    @property
    def chord_expires(self) -> float | None:
        """Seconds a chord's state lives after its last activity, from result_chord_expires or result_expires."""
        if self._chord_expires is None:
            return self.expires
        return self.prepare_expires(self._chord_expires)

    @property
    def failure_expires(self) -> float | None:
        """Seconds a failed result lives, from result_failure_expires or result_expires."""
        if self._failure_expires is None:
            return self.expires
        return self.prepare_expires(self._failure_expires)

    def exception_safe_to_retry(self, exc: BaseException) -> bool:
        # PoolClosed is an OperationalError, but a retry would open a new pool after close().
        if PoolClosed is not None and isinstance(exc, PoolClosed):
            return False
        return isinstance(exc, self.connection_errors)

    def on_task_call(self, producer: Any, task_id: Any) -> dict[str, Any]:
        return {}

    def __reduce__(self, args: tuple[Any, ...] = (), kwargs: dict[str, Any] | None = None) -> tuple[Any, ...]:
        kwargs = {} if not kwargs else kwargs
        return super().__reduce__(args, dict(kwargs, expires=self.expires, url=self.url))

    # ---- connection lifecycle ---------------------------------------------

    def _reset_after_fork(self) -> None:
        finalizer = self._sync_finalizer
        self._sync_finalizer = None
        if finalizer is not None:
            finalizer.detach()
        if self._sync_pool is not None:
            _ABANDONED_POOLS.append(self._sync_pool)
            self._sync_pool = None
            self._sync_pool_pid = None
        for state in list(self._async_states.values()):
            _ABANDONED_POOLS.append(state)
        self._async_states = weakref.WeakKeyDictionary()
        self._tables_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._async_states_lock = threading.Lock()

    def _abandon_inherited_sync_pool_locked(self) -> None:
        if self._sync_pool is not None and self._sync_pool_pid != os.getpid():
            finalizer = self._sync_finalizer
            self._sync_finalizer = None
            if finalizer is not None:
                finalizer.detach()
            _ABANDONED_POOLS.append(self._sync_pool)
            self._sync_pool = None
            self._sync_pool_pid = None

    def _ensure_tables(self, conn: Any) -> None:
        ready = conn.execute(self._sql.tables_ready, self._sql.tables_ready_params).fetchone()
        if ready and ready[0]:
            return
        with conn.transaction():
            # Several workers starting at once would race on CREATE TABLE IF NOT EXISTS.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (self.result_channel,))
            if self._schema:
                # CREATE SCHEMA IF NOT EXISTS requires database CREATE even when the schema exists.
                exists = conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)",
                    (self._schema,),
                ).fetchone()
                if not (exists and exists[0]):
                    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self._schema)))
            for statement in self._sql.schema:
                conn.execute(statement)

    async def _aensure_tables(self, conn: Any) -> None:
        cursor = await conn.execute(self._sql.tables_ready, self._sql.tables_ready_params)
        ready = await cursor.fetchone()
        if ready and ready[0]:
            return
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (self.result_channel,))
            if self._schema:
                cursor = await conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)",
                    (self._schema,),
                )
                exists = await cursor.fetchone()
                if not (exists and exists[0]):
                    await conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self._schema)))
            for statement in self._sql.schema:
                await conn.execute(statement)

    def _pool_options(self) -> dict[str, Any]:
        return {
            "connect_timeout": self._connect_timeout,
            "synchronous_commit": self._synchronous_commit,
            "min_size": self._pool_min_size,
            "max_size": self._pool_max_size,
            "name": "celery-result",
        }

    def _get_sync_pool(self) -> Any:
        pid = os.getpid()
        pool = self._sync_pool
        if pool is None or self._sync_pool_pid != pid:
            with self._sync_lock:
                self._abandon_inherited_sync_pool_locked()
                pool = self._sync_pool
                if pool is None:
                    pool = pg.SyncPool(self.url, **self._pool_options())
                    pool.open()
                    self._sync_pool = pool
                    self._sync_pool_pid = pid
                    self._sync_finalizer = weakref.finalize(self, _close_sync_pool, pool, pid)
        if self._create_tables and not self._tables_created:
            # Connecting comes first, so that all callers learn at once that it failed.
            with pool.connection() as conn, self._tables_lock:
                if not self._tables_created:
                    self._ensure_tables(conn)
                    self._tables_created = True
        return pool

    def _get_async_state(self) -> _LoopState:
        loop = asyncio.get_running_loop()
        pid = os.getpid()
        with self._async_states_lock:
            for existing in list(self._async_states):
                existing_state = self._async_states.get(existing)
                if existing_state is None:
                    continue
                if existing_state._pid != pid:
                    self._async_states.pop(existing, None)
                    _ABANDONED_POOLS.append(existing_state)
                elif existing.is_closed():
                    self._async_states.pop(existing, None)
            state = self._async_states.get(loop)
            if state is None:
                state = _LoopState(self)
                self._async_states[loop] = state
            return state

    def _drop_async_state(self, loop: asyncio.AbstractEventLoop, state: _LoopState) -> None:
        with self._async_states_lock:
            if self._async_states.get(loop) is state:
                self._async_states.pop(loop, None)

    async def _get_async_pool(self) -> Any:
        state = self._get_async_state()
        pool = await state.get_pool()
        if self._create_tables and not self._tables_created:
            async with pool.connection() as conn, state.tables_lock:
                if not self._tables_created:
                    await self._aensure_tables(conn)
                    self._tables_created = True
        return pool

    def close(self) -> None:
        """Close the synchronous connection pool."""
        with self._sync_lock:
            self._abandon_inherited_sync_pool_locked()
            pool = self._sync_pool
            self._sync_pool = None
            self._sync_pool_pid = None
            finalizer = self._sync_finalizer
            self._sync_finalizer = None
        if finalizer is not None:
            finalizer.detach()
        if pool is not None:
            pool.close()

    async def aclose(self) -> None:
        """Close the async connection pool and listener for the current event loop."""
        loop = asyncio.get_running_loop()
        pid = os.getpid()
        with self._async_states_lock:
            state = self._async_states.pop(loop, None)
        if state is None:
            return
        if state._pid != pid:
            _ABANDONED_POOLS.append(state)
            return
        await state.close()

    # ---- key/value storage (sync) -----------------------------------------

    def _expires_seconds(self, state: str | None = None, expires: float | timedelta | None = None) -> float:
        if expires is None:
            expires = self.failure_expires if state == states.FAILURE else self.expires
        elif isinstance(expires, timedelta):
            expires = expires.total_seconds()
        if not expires or expires <= 0:
            return 0.0
        return float(expires)

    def _notify_payload_for_task(self, task_id: Any) -> str | None:
        payload = _id_to_str(task_id)
        if len(payload.encode("utf-8")) > MAX_NOTIFY_PAYLOAD_BYTES:
            return None
        return payload

    def _notify_payload_for_key(self, key_str: str) -> str | None:
        if not key_str.startswith(self._task_keyprefix_str):
            return None
        return self._notify_payload_for_task(key_str.removeprefix(self._task_keyprefix_str))

    def _build_store_query(
        self,
        task_id: Any,
        result: Any,
        state: str,
        traceback: str | None,
        request: Any,
        overwrite_only: Any,
    ) -> tuple[Any, dict[str, Any]]:
        meta = self._get_result_meta(result=result, state=state, traceback=traceback, request=request)
        meta["task_id"] = _id_to_str(task_id)
        encoded = ensure_bytes(self.encode(meta))
        params: dict[str, Any] = {
            "key": _id_to_str(self.get_key_for_task(task_id)),
            "status": state,
            "payload": encoded,
            "expires": self._expires_seconds(state=state),
        }
        if overwrite_only is None:
            params["states"] = sorted(self.states_not_to_overwrite(state))
            return self._sql.store_protected, params
        params["states"] = sorted(overwrite_only)
        if states.PENDING in overwrite_only:
            return self._sql.store_allowed_insert, params
        return self._sql.store_allowed_update, params

    def get(self, key: Any) -> bytes | None:
        with self._get_sync_pool().connection() as conn:
            row = conn.execute(self._sql.get, (_id_to_str(key),)).fetchone()
        return bytes(row[0]) if row else None

    def mget(self, keys: Any) -> list[bytes | None]:
        str_keys = [_id_to_str(k) for k in keys]
        if not str_keys:
            return []
        with self._get_sync_pool().connection() as conn:
            rows = conn.execute(self._sql.mget, (str_keys,)).fetchall()
        by_key = {row[0]: bytes(row[1]) for row in rows}
        return [by_key.get(k) for k in str_keys]

    def set(self, key: Any, value: Any, expires: float | timedelta | None = None) -> None:
        key_str = _id_to_str(key)
        params = {"key": key_str, "payload": ensure_bytes(value), "expires": self._expires_seconds(expires=expires)}
        pool = self._get_sync_pool()
        with pool.connection() as conn:
            conn.execute(self._sql.set, params)
        notify_payload = self._notify_payload_for_key(key_str)
        if notify_payload is not None:
            pool.notify(self.result_channel, notify_payload)

    def _set_with_state(self, key: Any, value: Any, state: str) -> None:
        if state == states.FAILURE:
            self.set(key, value, expires=self.failure_expires)
            return
        self.set(key, value)

    def _store_result(
        self,
        task_id: Any,
        result: Any,
        state: str,
        traceback: str | None = None,
        request: Any = None,
        overwrite_only: Any = None,
        **kwargs: Any,
    ) -> Any:
        query, params = self._build_store_query(task_id, result, state, traceback, request, overwrite_only)
        pool = self._get_sync_pool()
        with pool.connection() as conn:
            written = conn.execute(query, params).fetchone()
        notify_payload = self._notify_payload_for_task(task_id)
        if written and notify_payload is not None:
            pool.notify(self.result_channel, notify_payload)
        return result

    def delete(self, key: Any) -> None:
        with self._get_sync_pool().connection() as conn:
            conn.execute(self._sql.delete, (_id_to_str(key),))

    def expire(self, key: Any, value: float | timedelta | None) -> None:
        key_str = _id_to_str(key)
        seconds = _expire_value_seconds(value)
        with self._get_sync_pool().connection() as conn:
            if seconds is not None and seconds <= 0:
                conn.execute(self._sql.delete, (key_str,))
            else:
                conn.execute(self._sql.expire, {"key": key_str, "expires": seconds or 0.0})

    def task_result_exists(self, task_id: Any) -> bool:
        return self._with_retry(partial(self._task_result_exists, task_id))

    def _task_result_exists(self, task_id: Any) -> bool:
        with self._get_sync_pool().connection() as conn:
            row = conn.execute(self._sql.exists, (_id_to_str(self.get_key_for_task(task_id)),)).fetchone()
        return bool(row and row[0])

    def cleanup(self) -> None:
        """Delete expired result and chord rows."""
        with self._get_sync_pool().connection() as conn:
            conn.execute(self._sql.cleanup_results)
            conn.execute(self._sql.cleanup_chords)
            conn.execute(self._sql.cleanup_chord_parts)

    # ---- key/value storage (async) ----------------------------------------

    async def aget(self, key: Any) -> bytes | None:
        pool = await self._get_async_pool()
        async with pool.connection() as conn:
            cursor = await conn.execute(self._sql.get, (_id_to_str(key),))
            row = await cursor.fetchone()
        return bytes(row[0]) if row else None

    async def amget(self, keys: Any) -> list[bytes | None]:
        str_keys = [_id_to_str(k) for k in keys]
        if not str_keys:
            return []
        pool = await self._get_async_pool()
        async with pool.connection() as conn:
            cursor = await conn.execute(self._sql.mget, (str_keys,))
            rows = await cursor.fetchall()
        by_key = {row[0]: bytes(row[1]) for row in rows}
        return [by_key.get(k) for k in str_keys]

    async def aset(self, key: Any, value: Any, expires: float | timedelta | None = None) -> None:
        key_str = _id_to_str(key)
        params = {"key": key_str, "payload": ensure_bytes(value), "expires": self._expires_seconds(expires=expires)}
        pool = await self._get_async_pool()
        async with pool.connection() as conn:
            await conn.execute(self._sql.set, params)
        notify_payload = self._notify_payload_for_key(key_str)
        if notify_payload is not None:
            await pool.notify(self.result_channel, [notify_payload])

    async def _aset_with_state(self, key: Any, value: Any, state: str) -> None:
        if state == states.FAILURE:
            await self.aset(key, value, expires=self.failure_expires)
            return
        await self.aset(key, value)

    async def _astore_result(
        self,
        task_id: Any,
        result: Any,
        state: str,
        traceback: str | None = None,
        request: Any = None,
        overwrite_only: Any = None,
        **kwargs: Any,
    ) -> Any:
        query, params = self._build_store_query(task_id, result, state, traceback, request, overwrite_only)
        pool = await self._get_async_pool()
        async with pool.connection() as conn:
            cursor = await conn.execute(query, params)
            written = await cursor.fetchone()
        notify_payload = self._notify_payload_for_task(task_id)
        if written and notify_payload is not None:
            await pool.notify(self.result_channel, [notify_payload])
        return result

    async def adelete(self, key: Any) -> None:
        pool = await self._get_async_pool()
        async with pool.connection() as conn:
            await conn.execute(self._sql.delete, (_id_to_str(key),))

    async def aexpire(self, key: Any, value: float | timedelta | None) -> None:
        key_str = _id_to_str(key)
        seconds = _expire_value_seconds(value)
        pool = await self._get_async_pool()
        async with pool.connection() as conn:
            if seconds is not None and seconds <= 0:
                await conn.execute(self._sql.delete, (key_str,))
            else:
                await conn.execute(self._sql.expire, {"key": key_str, "expires": seconds or 0.0})

    async def _aget_task_meta_for(self, task_id: Any) -> dict[str, Any]:
        meta = await self.aget(self.get_key_for_task(task_id))
        if not meta:
            return {"status": states.PENDING, "result": None}
        return self.decode_result(meta)

    async def atask_result_exists(self, task_id: Any) -> bool:
        return await self._awith_retry(partial(self._atask_result_exists, task_id))

    async def _atask_result_exists(self, task_id: Any) -> bool:
        pool = await self._get_async_pool()
        async with pool.connection() as conn:
            cursor = await conn.execute(self._sql.exists, (_id_to_str(self.get_key_for_task(task_id)),))
            row = await cursor.fetchone()
        return bool(row and row[0])

    async def aforget(self, task_id: Any) -> None:
        self._cache.pop(task_id, None)
        await self._awith_store_retry(partial(self.adelete, self.get_key_for_task(task_id)))

    async def asave_group(self, group_id: Any, result: Any) -> Any:
        encoded = self.encode({"result": result.as_tuple()})
        await self._awith_store_retry(partial(self.aset, self.get_key_for_group(group_id), encoded))
        return result

    async def adelete_group(self, group_id: Any) -> None:
        self._cache.pop(group_id, None)
        await self._awith_store_retry(partial(self.adelete, self.get_key_for_group(group_id)))

    async def arestore_group(self, group_id: Any, cache: bool = True) -> Any:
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

    async def acleanup(self) -> None:
        """Async version of cleanup."""
        pool = await self._get_async_pool()
        # Deleting many rows takes long.
        async with pool.connection(answer_timeout=None) as conn:
            await conn.execute(self._sql.cleanup_results)
            await conn.execute(self._sql.cleanup_chords)
            await conn.execute(self._sql.cleanup_chord_parts)

    # ---- waiting via LISTEN/NOTIFY with polling fallback (sync) -----------

    def _reread(self, deadline: float | None, read: Callable[[], Any]) -> Any:
        """Return ``read()`` in the middle of a wait, which goes on when the server restarts."""
        give_up = time.monotonic() + RESTART_TIMEOUT
        while True:
            try:
                return read()
            except Exception as exc:
                delay = self._reread_delay(exc, deadline, give_up)
            time.sleep(delay)

    async def _areread(self, deadline: float | None, read: Callable[[], Any]) -> Any:
        """Async version of _reread."""
        give_up = time.monotonic() + RESTART_TIMEOUT
        while True:
            try:
                return await self._aread_until(deadline, read)
            except Exception as exc:
                delay = self._reread_delay(exc, deadline, give_up)
            await asyncio.sleep(delay)

    def _reread_delay(self, exc: Exception, deadline: float | None, give_up: float) -> float:
        """Seconds until the next try to read after ``exc``, which is raised when there is none."""
        now = time.monotonic()
        if now >= give_up or not self.exception_safe_to_retry(exc):
            raise exc
        if deadline is None:
            return REREAD_INTERVAL
        if now >= deadline:
            raise CeleryTimeoutError("The operation timed out.") from exc
        return min(REREAD_INTERVAL, deadline - now)

    def _open_sync_listener(self) -> Any:
        conn = None
        try:
            conn = pg.SyncConnection.connect(self.url, **pg.connection_options(self.url, self._connect_timeout))
            conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(self.result_channel)))
            return conn
        except BaseException as exc:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            if not isinstance(exc, self.connection_errors):
                raise
            logger.warning("Could not open PostgreSQL result listener; falling back to polling.", exc_info=True)
            return None

    def wait_for_pending(
        self,
        result: Any,
        timeout: float | None = None,
        interval: float | None = None,
        callback: Any = None,
        propagate: bool = True,
        on_interval: Any = None,
        on_message: Any = None,
        no_ack: bool = True,
        **kwargs: Any,
    ) -> Any:
        self._ensure_not_eager()
        meta = self.wait_for(
            result.id,
            timeout=timeout,
            interval=interval,
            on_interval=on_interval,
            on_message=on_message,
            no_ack=no_ack,
        )
        if meta:
            result._maybe_set_cache(meta)
            return result.maybe_throw(callback=callback, propagate=propagate)
        return None

    def wait_for(
        self,
        task_id: Any,
        timeout: float | None = None,
        interval: float | None = None,
        no_ack: bool = True,
        on_interval: Any = None,
        on_message: Any = None,
    ) -> dict[str, Any]:
        """Wait for a task result via LISTEN/NOTIFY, falling back to polling."""
        self._ensure_not_eager()
        task_id_str = _id_to_str(task_id)
        deadline = None if timeout is None else time.monotonic() + timeout
        poll = self._poll_interval(timeout, interval)

        read = partial(self.get_task_meta, task_id_str)
        meta = read()
        if on_message is not None:
            on_message(meta)
        if meta["status"] in states.READY_STATES:
            return meta
        if on_interval:
            on_interval()
        if deadline is not None and time.monotonic() >= deadline:
            raise CeleryTimeoutError("The operation timed out.")

        listener = self._open_sync_listener()
        try:
            if listener is not None:
                # Re-check after LISTEN so a result written before LISTEN is never missed.
                post_meta = self._reread(deadline, read)
                if post_meta != meta:
                    meta = post_meta
                    if on_message is not None:
                        on_message(meta)
                    if meta["status"] in states.READY_STATES:
                        return meta

            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise CeleryTimeoutError("The operation timed out.")

                if listener is not None:
                    wait = self._polling_interval if remaining is None else min(self._polling_interval, remaining)
                    try:
                        for notify in listener.notifies(timeout=wait):
                            if notify.channel == self.result_channel and notify.payload == task_id_str:
                                break
                    except self.connection_errors:
                        logger.warning(
                            "PostgreSQL result listener lost its connection; falling back to polling.",
                            exc_info=True,
                        )
                        with contextlib.suppress(Exception):
                            listener.close()
                        listener = None
                else:
                    sleep_for = poll if remaining is None else min(poll, remaining)
                    time.sleep(sleep_for)

                meta = self._reread(deadline, read)
                if on_message is not None:
                    on_message(meta)
                if meta["status"] in states.READY_STATES:
                    return meta
                if on_interval:
                    on_interval()
        finally:
            if listener is not None:
                with contextlib.suppress(Exception):
                    listener.close()

    def get_many(
        self,
        task_ids: Any,
        timeout: float | None = None,
        interval: float | None = None,
        no_ack: bool = True,
        on_message: Any = None,
        on_interval: Any = None,
        max_iterations: int | None = None,
        READY_STATES: Any = states.READY_STATES,
    ) -> Any:
        poll = self._poll_interval(timeout, interval)
        ids = {_id_to_str(tid) for tid in task_ids}
        cached_ids = set()
        cache = self._cache
        for task_id in ids:
            try:
                cached = cache[task_id]
            except KeyError:
                pass
            else:
                if cached["status"] in READY_STATES:
                    yield task_id, cached
                    cached_ids.add(task_id)

        ids.difference_update(cached_ids)
        if not ids:
            return

        deadline = None if timeout is None else time.monotonic() + timeout
        keys = list(ids)
        ready = self._mget_to_results(self.mget([self.get_key_for_task(k) for k in keys]), keys, READY_STATES)
        cache.update(ready)
        ids.difference_update({_id_to_str(v) for v in ready})
        for key, value in ready.items():
            if on_message is not None:
                on_message(value)
            yield _id_to_str(key), value
        if not ids:
            return
        if deadline is not None and time.monotonic() >= deadline:
            raise CeleryTimeoutError(f"Operation timed out ({timeout})")
        if on_interval:
            on_interval()
            if deadline is not None and time.monotonic() >= deadline:
                raise CeleryTimeoutError(f"Operation timed out ({timeout})")
        iterations = 1
        if max_iterations and iterations >= max_iterations:
            return

        listener = self._open_sync_listener()
        try:
            if listener is not None:
                # Re-check after LISTEN without counting as an extra iteration.
                keys = list(ids)
                values = self._reread(deadline, partial(self.mget, [self.get_key_for_task(k) for k in keys]))
                ready = self._mget_to_results(values, keys, READY_STATES)
                cache.update(ready)
                ids.difference_update({_id_to_str(v) for v in ready})
                for key, value in ready.items():
                    if on_message is not None:
                        on_message(value)
                    yield _id_to_str(key), value
                if not ids:
                    return

            while ids:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise CeleryTimeoutError(f"Operation timed out ({timeout})")

                if listener is not None:
                    wait = self._polling_interval if remaining is None else min(self._polling_interval, remaining)
                    try:
                        for notify in listener.notifies(timeout=wait):
                            if notify.channel == self.result_channel and notify.payload in ids:
                                break
                    except self.connection_errors:
                        logger.warning(
                            "PostgreSQL result listener lost its connection; falling back to polling.",
                            exc_info=True,
                        )
                        with contextlib.suppress(Exception):
                            listener.close()
                        listener = None
                else:
                    sleep_for = poll if remaining is None else min(poll, remaining)
                    time.sleep(sleep_for)

                keys = list(ids)
                values = self._reread(deadline, partial(self.mget, [self.get_key_for_task(k) for k in keys]))
                ready = self._mget_to_results(values, keys, READY_STATES)
                cache.update(ready)
                ids.difference_update({_id_to_str(v) for v in ready})
                for key, value in ready.items():
                    if on_message is not None:
                        on_message(value)
                    yield _id_to_str(key), value
                if not ids:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    raise CeleryTimeoutError(f"Operation timed out ({timeout})")
                if on_interval:
                    on_interval()
                    if deadline is not None and time.monotonic() >= deadline:
                        raise CeleryTimeoutError(f"Operation timed out ({timeout})")
                iterations += 1
                if max_iterations and iterations >= max_iterations:
                    break
        finally:
            if listener is not None:
                with contextlib.suppress(Exception):
                    listener.close()

    def iter_native(
        self,
        result: Any,
        timeout: float | None = None,
        interval: float | None = None,
        no_ack: bool = True,
        on_message: Any = None,
        on_interval: Any = None,
        **kwargs: Any,
    ) -> Any:
        self._ensure_not_eager()
        results = result.results
        if not results:
            return

        remaining: dict[str, Any] = {}
        for res in results:
            if isinstance(res, ResultSet):
                yield getattr(res, "id", None), res.results
            elif hasattr(res, "_cache") and res._cache:
                yield res.id, res._cache
            else:
                remaining[_id_to_str(res.id)] = res

        if not remaining:
            return

        for task_id, meta in self.get_many(
            remaining.keys(),
            timeout=timeout,
            interval=interval,
            no_ack=no_ack,
            on_message=on_message,
            on_interval=on_interval,
        ):
            res = remaining.pop(task_id)
            res._maybe_set_cache(meta)
            # The id as the caller gave it, which can be a uuid.UUID.
            yield res.id, meta

    # ---- waiting via LISTEN/NOTIFY with polling fallback (async) ----------

    async def await_for_pending(
        self,
        result: Any,
        timeout: float | None = None,
        interval: float | None = None,
        no_ack: bool = True,
        on_message: Any = None,
        on_interval: Any = None,
        callback: Any = None,
        propagate: bool = True,
    ) -> Any:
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
        return None

    async def await_for(
        self,
        task_id: Any,
        timeout: float | None = None,
        interval: float | None = None,
        no_ack: bool = True,
        on_interval: Any = None,
        on_message: Any = None,
    ) -> dict[str, Any]:
        """Wait asynchronously for a task result via shared LISTEN/NOTIFY with polling fallback."""
        self._ensure_not_eager()
        task_id_str = _id_to_str(task_id)
        deadline = None if timeout is None else time.monotonic() + timeout
        poll = self._poll_interval(timeout, interval)

        read = partial(self.aget_task_meta, task_id_str)
        meta = await self._aread_until(deadline, read)
        if on_message is not None:
            on_message(meta)
        if meta["status"] in states.READY_STATES:
            return meta
        if on_interval:
            on_interval()
        if deadline is not None and time.monotonic() >= deadline:
            raise CeleryTimeoutError("The operation timed out.")

        state = self._get_async_state()
        waiter = _Waiter()
        state.add_waiter(task_id_str, waiter)
        try:
            state.ensure_listener()
            if state.listening:
                waiter.reset()
                post_meta = await self._areread(deadline, read)
                if post_meta != meta:
                    meta = post_meta
                    if on_message is not None:
                        on_message(meta)
                    if meta["status"] in states.READY_STATES:
                        return meta
            while True:
                if state.closing:
                    raise PoolClosed("The PostgreSQL result backend has been closed.")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise CeleryTimeoutError("The operation timed out.")
                base_wait = self._polling_interval if state.listening else poll
                wait = base_wait if remaining is None else min(base_wait, remaining)
                timed_out = False
                try:
                    async with asyncio.timeout(wait):
                        await waiter.event.wait()
                except builtins.TimeoutError:
                    timed_out = True
                if state.closing:
                    raise PoolClosed("The PostgreSQL result backend has been closed.")
                notified = waiter.task_notified
                catchup = waiter.catchup
                waiter.reset()
                if not timed_out and not notified:
                    if catchup:
                        post_meta = await self._areread(deadline, read)
                        if post_meta != meta:
                            meta = post_meta
                            if on_message is not None:
                                on_message(meta)
                            if meta["status"] in states.READY_STATES:
                                return meta
                    continue
                meta = await self._areread(deadline, read)
                if on_message is not None:
                    on_message(meta)
                if meta["status"] in states.READY_STATES:
                    return meta
                if on_interval:
                    on_interval()
        finally:
            state.remove_waiter(task_id_str, waiter)

    async def aget_many(
        self,
        task_ids: Any,
        timeout: float | None = None,
        interval: float | None = None,
        no_ack: bool = True,
        on_message: Any = None,
        on_interval: Any = None,
        max_iterations: int | None = None,
        READY_STATES: Any = states.READY_STATES,
    ) -> list[tuple[str, dict[str, Any]]]:
        poll = self._poll_interval(timeout, interval)
        ids = {_id_to_str(tid) for tid in task_ids}
        cached_ids = set()
        cache = self._cache
        results: list[tuple[str, dict[str, Any]]] = []

        for task_id in ids:
            try:
                cached = cache[task_id]
            except KeyError:
                pass
            else:
                if cached["status"] in READY_STATES:
                    results.append((task_id, cached))
                    cached_ids.add(task_id)

        ids.difference_update(cached_ids)
        if not ids:
            return results

        deadline = None if timeout is None else time.monotonic() + timeout
        keys = list(ids)
        values = await self._aread_until(deadline, partial(self.amget, [self.get_key_for_task(k) for k in keys]))
        ready = self._mget_to_results(values, keys, READY_STATES)
        cache.update(ready)
        ids.difference_update({_id_to_str(v) for v in ready})
        for key, value in ready.items():
            if on_message is not None:
                on_message(value)
            results.append((_id_to_str(key), value))
        if not ids:
            return results
        if deadline is not None and time.monotonic() >= deadline:
            raise CeleryTimeoutError(f"Operation timed out ({timeout})")
        if on_interval:
            on_interval()
            if deadline is not None and time.monotonic() >= deadline:
                raise CeleryTimeoutError(f"Operation timed out ({timeout})")
        iterations = 1
        if max_iterations and iterations >= max_iterations:
            return results

        state = self._get_async_state()
        waiter = _Waiter()
        registered = set(ids)
        for task_id in registered:
            state.add_waiter(task_id, waiter)

        async def _collect_ready() -> None:
            poll_keys = list(ids)
            values = await self._areread(deadline, partial(self.amget, [self.get_key_for_task(k) for k in poll_keys]))
            found = self._mget_to_results(values, poll_keys, READY_STATES)
            cache.update(found)
            for key, value in found.items():
                key_str = _id_to_str(key)
                ids.discard(key_str)
                if key_str in registered:
                    registered.discard(key_str)
                    state.remove_waiter(key_str, waiter)
                if on_message is not None:
                    on_message(value)
                results.append((key_str, value))

        try:
            state.ensure_listener()
            if state.listening:
                waiter.reset()
                await _collect_ready()
                if not ids:
                    return results
            while ids:
                if state.closing:
                    raise PoolClosed("The PostgreSQL result backend has been closed.")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise CeleryTimeoutError(f"Operation timed out ({timeout})")
                base_wait = self._polling_interval if state.listening else poll
                wait = base_wait if remaining is None else min(base_wait, remaining)
                timed_out = False
                try:
                    async with asyncio.timeout(wait):
                        await waiter.event.wait()
                except builtins.TimeoutError:
                    timed_out = True
                if state.closing:
                    raise PoolClosed("The PostgreSQL result backend has been closed.")
                notified = waiter.task_notified
                catchup = waiter.catchup
                waiter.reset()
                if not timed_out and not notified:
                    if catchup:
                        await _collect_ready()
                        if not ids:
                            break
                    continue
                await _collect_ready()
                if not ids:
                    break
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise CeleryTimeoutError(f"Operation timed out ({timeout})")
                if on_interval:
                    on_interval()
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        raise CeleryTimeoutError(f"Operation timed out ({timeout})")
                iterations += 1
                if max_iterations and iterations >= max_iterations:
                    break
        finally:
            for task_id in registered:
                state.remove_waiter(task_id, waiter)

        return results

    async def aiter_native(
        self,
        result: Any,
        timeout: float | None = None,
        interval: float | None = None,
        no_ack: bool = True,
        on_message: Any = None,
        on_interval: Any = None,
    ) -> list[tuple[Any, Any]]:
        self._ensure_not_eager()
        results = result.results
        if not results:
            return []

        all_results: list[tuple[Any, Any]] = []
        remaining: dict[str, Any] = {}
        for res in results:
            if isinstance(res, ResultSet):
                all_results.append((getattr(res, "id", None), res.results))
            elif hasattr(res, "results") and hasattr(res, "id"):
                all_results.append((res.id, res.results))
            else:
                remaining[_id_to_str(res.id)] = res

        if remaining:
            many_results = await self.aget_many(
                remaining.keys(),
                timeout=timeout,
                interval=interval,
                no_ack=no_ack,
                on_message=on_message,
                on_interval=on_interval,
            )
            for task_id, meta in many_results:
                res = remaining.pop(task_id)
                res._maybe_set_cache(meta)
                all_results.append((res.id, meta))

        return all_results

    # ---- chords -----------------------------------------------------------

    def _chord_expires_seconds(self) -> float:
        expires = self.chord_expires
        return float(expires) if expires else 0.0

    def apply_chord(self, header_result_args: Any, body: Any, **kwargs: Any) -> None:
        # A frozen chord that is sent again reuses its group id, and a chord that is done drops the parts
        # of its header. An open run stays: the task that sent it may only have been redelivered.
        self._reset_chord(partial(self._reset_finished_chord, header_result_args[0]))
        if not isinstance(header_result_args[1], _regen):
            header_result = self.app.GroupResult(*header_result_args)
            if any(isinstance(nr, GroupResult) for nr in header_result.results):
                self.set(
                    self.get_key_for_group(header_result.id),
                    self.encode({"result": header_result.as_tuple()}),
                    expires=self.chord_expires,
                )

    def _reset_finished_chord(self, group_id: Any) -> bool:
        """Drop what an ended run left, and return False while an open one holds its dispatch claim."""
        with self._get_sync_pool().connection() as conn:
            return conn.execute(self._sql.chord_reset, {"gid": _id_to_str(group_id)}).fetchone() is None

    def set_chord_size(self, group_id: Any, chord_size: int) -> None:
        self._with_store_retry(partial(self._set_chord_size_sync, group_id, chord_size))

    def _set_chord_size_sync(self, group_id: Any, chord_size: int) -> None:
        gid = _id_to_str(group_id)
        params = {"gid": gid, "size": int(chord_size), "expires": self._chord_expires_seconds()}
        with self._get_sync_pool().connection() as conn, conn.transaction():
            while True:
                inserted = conn.execute(self._sql.set_chord_size_insert, params).fetchone()
                if inserted is not None:
                    conn.execute(self._sql.chord_delete_parts, {"gid": gid})
                    return
                row = conn.execute(self._sql.chord_lock_state, {"gid": gid}).fetchone()
                if row is None:
                    continue
                done, expired = row
                reset = bool(done or expired)
                if reset:
                    conn.execute(self._sql.chord_delete_parts, {"gid": gid})
                conn.execute(self._sql.set_chord_size_update, {**params, "reset": reset})
                return

    async def aset_chord_size(self, group_id: Any, chord_size: int) -> None:
        await self._awith_store_retry(partial(self._set_chord_size_async, group_id, chord_size))

    async def _set_chord_size_async(self, group_id: Any, chord_size: int) -> None:
        gid = _id_to_str(group_id)
        params = {"gid": gid, "size": int(chord_size), "expires": self._chord_expires_seconds()}
        pool = await self._get_async_pool()
        async with pool.connection() as conn, conn.transaction():
            while True:
                cursor = await conn.execute(self._sql.set_chord_size_insert, params)
                inserted = await cursor.fetchone()
                if inserted is not None:
                    await conn.execute(self._sql.chord_delete_parts, {"gid": gid})
                    return
                cursor = await conn.execute(self._sql.chord_lock_state, {"gid": gid})
                row = await cursor.fetchone()
                if row is None:
                    continue
                done, expired = row
                reset = bool(done or expired)
                if reset:
                    await conn.execute(self._sql.chord_delete_parts, {"gid": gid})
                await conn.execute(self._sql.set_chord_size_update, {**params, "reset": reset})
                return

    def add_to_chord(self, chord_id: Any, result: Any) -> None:
        # One mark for all tries, so that a commit whose reply was lost counts once.
        params = {
            "gid": _id_to_str(chord_id),
            "expires": self._chord_expires_seconds(),
            "mark": _id_to_str(self.get_key_for_group(chord_id, f".t.{uuid()}")),
            "mark_ttl": CHORD_ADD_EXPIRES,
        }

        def add() -> None:
            with self._get_sync_pool().connection() as conn:
                conn.execute(self._sql.add_to_chord, params)

        self._with_store_retry(add)

    def _chord_record_and_claim_sync(
        self,
        gid: str,
        part_key: str,
        group_index: int,
        encoded: bytes,
        state: str,
        claim: str,
    ) -> tuple[bool, list[bytes] | None]:
        """Return whether another worker holds the dispatch claim, and the parts if this one got it."""
        chord_ttl = self._chord_expires_seconds()
        group_key = _id_to_str(self.get_key_for_group(gid))
        group_ttl = max(chord_ttl, float(self.expires or 0)) if chord_ttl else 0.0
        with self._get_sync_pool().connection() as conn, _flushed_after_locks(conn):
            # Locking the chord row serializes concurrent header returns for this group.
            size, total_diff, done = conn.execute(
                self._sql.chord_lock_and_touch,
                {"gid": gid, "expires": chord_ttl},
            ).fetchone()
            if done:
                return False, None
            conn.execute(
                self._sql.chord_put_part,
                {
                    "gid": gid,
                    "part_key": part_key,
                    "group_index": group_index,
                    "payload": encoded,
                    "expires": chord_ttl,
                    "succeeded": state == states.SUCCESS,
                },
            )
            if group_ttl:
                conn.execute(self._sql.chord_extend_group, {"key": group_key, "expires": group_ttl})
            if size is None:
                return False, None
            (parts,) = conn.execute(self._sql.chord_count_parts, {"gid": gid}).fetchone()
            if parts != size + total_diff:
                return False, None
            claimed = conn.execute(
                self._sql.chord_claim,
                {"gid": gid, "claim": claim, "claim_ttl": CHORD_CLAIM_EXPIRES},
            ).fetchone()
            if not claimed:
                return True, None
            rows = conn.execute(self._sql.chord_get_parts, {"gid": gid}).fetchall()
            return False, [bytes(row[0]) for row in rows]

    async def _chord_record_and_claim_async(
        self,
        gid: str,
        part_key: str,
        group_index: int,
        encoded: bytes,
        state: str,
        claim: str,
    ) -> tuple[bool, list[bytes] | None]:
        chord_ttl = self._chord_expires_seconds()
        group_key = _id_to_str(self.get_key_for_group(gid))
        group_ttl = max(chord_ttl, float(self.expires or 0)) if chord_ttl else 0.0
        pool = await self._get_async_pool()
        async with pool.connection() as conn, _aflushed_after_locks(conn):
            cursor = await conn.execute(
                self._sql.chord_lock_and_touch,
                {"gid": gid, "expires": chord_ttl},
            )
            size, total_diff, done = await cursor.fetchone()
            if done:
                return False, None
            await conn.execute(
                self._sql.chord_put_part,
                {
                    "gid": gid,
                    "part_key": part_key,
                    "group_index": group_index,
                    "payload": encoded,
                    "expires": chord_ttl,
                    "succeeded": state == states.SUCCESS,
                },
            )
            if group_ttl:
                await conn.execute(self._sql.chord_extend_group, {"key": group_key, "expires": group_ttl})
            if size is None:
                return False, None
            cursor = await conn.execute(self._sql.chord_count_parts, {"gid": gid})
            (parts,) = await cursor.fetchone()
            if parts != size + total_diff:
                return False, None
            cursor = await conn.execute(
                self._sql.chord_claim,
                {"gid": gid, "claim": claim, "claim_ttl": CHORD_CLAIM_EXPIRES},
            )
            claimed = await cursor.fetchone()
            if not claimed:
                return True, None
            cursor = await conn.execute(self._sql.chord_get_parts, {"gid": gid})
            rows = await cursor.fetchall()
            return False, [bytes(row[0]) for row in rows]

    def _await_chord_parts_sync(self, gid: str, record_and_claim: Callable[[], Any]) -> list[bytes] | None:
        """Return the parts once this worker has the dispatch claim, None if it has no body to send."""
        for nap in _chord_claim_naps(gid):
            held, parts = self._with_store_retry(record_and_claim)
            if not held:
                return parts
            time.sleep(nap)
        return None

    async def _await_chord_parts_async(self, gid: str, record_and_claim: Callable[[], Any]) -> list[bytes] | None:
        """Async version of _await_chord_parts_sync."""
        for nap in _chord_claim_naps(gid):
            held, parts = await self._awith_store_retry(record_and_claim)
            if not held:
                return parts
            await asyncio.sleep(nap)
        return None

    def _renew_chord_claim_sync(self, gid: str, claim: str) -> Callable[[], Any]:
        """Renew the dispatch claim in the background until the returned function is called."""
        stopped = threading.Event()

        def renew() -> None:
            while not stopped.wait(CHORD_CLAIM_RENEW_INTERVAL):
                # Another try comes before the claim runs out.
                with contextlib.suppress(Exception):
                    self._extend_chord_claim_sync(gid, claim)

        threading.Thread(target=renew, name="celery-chord-claim", daemon=True).start()
        return stopped.set

    def _renew_chord_claim_async(self, gid: str, claim: str) -> Callable[[], Any]:
        """Async version of _renew_chord_claim_sync."""

        async def renew() -> None:
            while True:
                await asyncio.sleep(CHORD_CLAIM_RENEW_INTERVAL)
                with contextlib.suppress(Exception):
                    await self._extend_chord_claim_async(gid, claim)

        return asyncio.create_task(renew()).cancel

    def _extend_chord_claim_sync(self, gid: str, claim: str) -> Any:
        with self._get_sync_pool().connection() as conn:
            return conn.execute(
                self._sql.chord_extend_claim,
                {"gid": gid, "claim": claim, "claim_ttl": CHORD_CLAIM_EXPIRES},
            ).fetchone()

    async def _extend_chord_claim_async(self, gid: str, claim: str) -> Any:
        pool = await self._get_async_pool()
        async with pool.connection() as conn:
            cursor = await conn.execute(
                self._sql.chord_extend_claim,
                {"gid": gid, "claim": claim, "claim_ttl": CHORD_CLAIM_EXPIRES},
            )
            return await cursor.fetchone()

    def _release_chord_claim_sync(self, gid: str, claim: str, *, finished: bool, clear_parts: bool) -> None:
        """Give up the dispatch claim; ``finished`` also ends the chord, so a late header copy cannot run it."""

        def release() -> bool:
            with self._get_sync_pool().connection() as conn, conn.transaction():
                if not finished:
                    # Interrupted before the body went out: a redelivered header task can dispatch it.
                    conn.execute(self._sql.chord_drop_claim, {"gid": gid, "claim": claim})
                    return True
                released = conn.execute(
                    self._sql.chord_release,
                    {
                        "gid": gid,
                        "claim": claim,
                        "clear_parts": clear_parts,
                        "done_ttl": CHORD_DONE_EXPIRES,
                    },
                ).fetchone()
                if released:
                    if clear_parts:
                        conn.execute(self._sql.chord_delete_parts, {"gid": gid})
                    else:
                        conn.execute(self._sql.chord_expire_parts, {"gid": gid, "done_ttl": CHORD_DONE_EXPIRES})
                return released is not None

        try:
            released = self._with_store_retry(release)
        except Exception:
            logger.exception("Chord %r state not cleaned up; it will expire on cleanup", gid)
            return
        if not released:
            logger.warning("Chord %r lost its dispatch claim before cleanup", gid)

    async def _release_chord_claim_async(self, gid: str, claim: str, *, finished: bool, clear_parts: bool) -> None:
        """Give up the dispatch claim; ``finished`` also ends the chord, so a late header copy cannot run it."""

        async def release() -> bool:
            pool = await self._get_async_pool()
            async with pool.connection() as conn, conn.transaction():
                if not finished:
                    # Interrupted before the body went out: a redelivered header task can dispatch it.
                    await conn.execute(self._sql.chord_drop_claim, {"gid": gid, "claim": claim})
                    return True
                cursor = await conn.execute(
                    self._sql.chord_release,
                    {
                        "gid": gid,
                        "claim": claim,
                        "clear_parts": clear_parts,
                        "done_ttl": CHORD_DONE_EXPIRES,
                    },
                )
                released = await cursor.fetchone()
                if released:
                    if clear_parts:
                        await conn.execute(self._sql.chord_delete_parts, {"gid": gid})
                    else:
                        await conn.execute(self._sql.chord_expire_parts, {"gid": gid, "done_ttl": CHORD_DONE_EXPIRES})
                return released is not None

        try:
            released = await self._awith_store_retry(release)
        except Exception:
            logger.exception("Chord %r state not cleaned up; it will expire on cleanup", gid)
            return
        if not released:
            logger.warning("Chord %r lost its dispatch claim before cleanup", gid)

    def on_chord_part_return(
        self,
        request: Any,
        state: str,
        result: Any,
        propagate: Any = None,
        **kwargs: Any,
    ) -> Any:
        app = self.app
        tid, gid, group_index = request.id, request.group, request.group_index
        if not gid or not tid:
            return None
        if group_index is None:
            group_index = -1
        gid_str = _id_to_str(gid)
        tid_str = _id_to_str(tid)

        encoded_result = self.encode_result(result, state)
        encoded = ensure_bytes(self.encode([1, tid_str, state, encoded_result, group_index]))
        part_key = f"{tid_str}:{group_index}"
        # One token for all tries: a commit whose reply was lost may have taken the claim.
        claim = uuid()
        raw_parts = self._await_chord_parts_sync(
            gid_str, partial(self._chord_record_and_claim_sync, gid_str, part_key, group_index, encoded, state, claim)
        )
        if raw_parts is None:
            return None
        stop_renewing = self._renew_chord_claim_sync(gid_str, claim)

        join_failed = finished = taken_over = False
        callback = maybe_signature(request.chord, app=app)
        try:
            header_result = GroupResult.restore(gid_str, app=app)
            resl = self._unpack_chord_parts(raw_parts, header_result)

            if not self._with_store_retry(partial(self._extend_chord_claim_sync, gid_str, claim)):
                logger.warning("Chord callback for %r not published: another worker took over its dispatch", gid_str)
                taken_over = True
                return None

            try:
                callback.delay(resl)
            except Exception as exc:
                logger.exception("Chord callback for %r raised: %r", request.group, exc)
                failed = self.chord_error_from_stack(callback, ChordError(f"Callback error: {exc!r}"))
                finished = True
                return failed
            finished = True
        except ChordError as exc:
            join_failed = True
            logger.exception("Chord %r raised: %r", request.group, exc)
            failed = self.chord_error_from_stack(callback, exc)
            finished = True
            return failed
        except Exception as exc:
            join_failed = True
            logger.exception("Chord %r raised: %r", request.group, exc)
            failed = self.chord_error_from_stack(callback, ChordError(f"Join error: {exc!r}"))
            finished = True
            return failed
        finally:
            stop_renewing()
            if not taken_over:
                self._release_chord_claim_sync(gid_str, claim, finished=finished, clear_parts=not join_failed)
        return None

    async def aon_chord_part_return(
        self,
        request: Any,
        state: str,
        result: Any,
        propagate: Any = None,
        **kwargs: Any,
    ) -> Any:
        app = self.app
        tid, gid, group_index = request.id, request.group, request.group_index
        if not gid or not tid:
            return None
        if group_index is None:
            group_index = -1
        gid_str = _id_to_str(gid)
        tid_str = _id_to_str(tid)

        encoded_result = self.encode_result(result, state)
        encoded = ensure_bytes(self.encode([1, tid_str, state, encoded_result, group_index]))
        part_key = f"{tid_str}:{group_index}"
        # One token for all tries: a commit whose reply was lost may have taken the claim.
        claim = uuid()
        raw_parts = await self._await_chord_parts_async(
            gid_str, partial(self._chord_record_and_claim_async, gid_str, part_key, group_index, encoded, state, claim)
        )
        if raw_parts is None:
            return None
        stop_renewing = self._renew_chord_claim_async(gid_str, claim)

        join_failed = finished = taken_over = False
        callback = maybe_signature(request.chord, app=app)
        try:
            header_result = await self.arestore_group(gid_str)
            resl = self._unpack_chord_parts(raw_parts, header_result)

            if not await self._awith_store_retry(partial(self._extend_chord_claim_async, gid_str, claim)):
                logger.warning("Chord callback for %r not published: another worker took over its dispatch", gid_str)
                taken_over = True
                return None

            try:
                await callback.adelay(resl)
            except Exception as exc:
                logger.exception("Chord callback for %r raised: %r", request.group, exc)
                failed = await self._acall_off_loop(
                    self.chord_error_from_stack, callback, ChordError(f"Callback error: {exc!r}")
                )
                finished = True
                return failed
            finished = True
        except ChordError as exc:
            join_failed = True
            logger.exception("Chord %r raised: %r", request.group, exc)
            failed = await self._acall_off_loop(self.chord_error_from_stack, callback, exc)
            finished = True
            return failed
        except Exception as exc:
            join_failed = True
            logger.exception("Chord %r raised: %r", request.group, exc)
            failed = await self._acall_off_loop(
                self.chord_error_from_stack, callback, ChordError(f"Join error: {exc!r}")
            )
            finished = True
            return failed
        finally:
            stop_renewing()
            if not taken_over:
                await self._release_chord_claim_async(gid_str, claim, finished=finished, clear_parts=not join_failed)
        return None


def _chord_claim_naps(gid: str) -> Generator[float]:
    """Seconds between the tries to take a dispatch claim that another worker holds.

    That worker may have died, and the header task that waits here may be the one that the
    broker sent again for it, the last that can send the body. So the tries outlast a claim.
    """
    deadline = time.monotonic() + CHORD_CLAIM_EXPIRES + CHORD_CLAIM_RENEW_INTERVAL
    nap = 0.05
    while time.monotonic() < deadline:
        yield nap
        nap = min(nap * 2, 0.5)
    logger.warning("Chord %r is left to another worker, which has been sending its body for long", gid)


class _Waiter:
    """Wakeup handle for one async wait_for/aget_many call."""

    __slots__ = ("catchup", "event", "task_notified")

    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.task_notified = False
        self.catchup = False

    def reset(self) -> None:
        self.event.clear()
        self.task_notified = False
        self.catchup = False


class _LoopState:
    """Async connection pool and shared LISTEN/NOTIFY listener bound to one event loop."""

    def __init__(self, backend: PostgresBackend) -> None:
        self._backend = backend
        self._pid = os.getpid()
        self._pool: Any = None
        self._lock = asyncio.Lock()
        self.tables_lock = asyncio.Lock()
        self._waiters: dict[str, set[_Waiter]] = {}
        self._listener_task: asyncio.Task[None] | None = None
        self._guard: AsyncGenerator[None] | None = None
        self.listening = False
        self.closing = False

    async def get_pool(self) -> Any:
        if self.closing:
            raise PoolClosed("The PostgreSQL result backend has been closed.")
        if self._pool is not None:
            return self._pool
        async with self._lock:
            if self.closing:
                raise PoolClosed("The PostgreSQL result backend has been closed.")
            if self._pool is not None:
                return self._pool
            pool = pg.AsyncPool(self._backend.url, **self._backend._pool_options())
            try:
                await pool.open()
                if self.closing:
                    raise PoolClosed("The PostgreSQL result backend has been closed.")
            except BaseException:
                await pool.close()
                raise
            self._pool = pool
            self._guard = close_with_loop(asyncio.get_running_loop(), self._close_at_shutdown)
            return pool

    async def _close_at_shutdown(self) -> None:
        self._backend._drop_async_state(asyncio.get_running_loop(), self)
        await self.close()

    def add_waiter(self, task_id: str, waiter: _Waiter) -> None:
        self._waiters.setdefault(task_id, set()).add(waiter)

    def remove_waiter(self, task_id: str, waiter: _Waiter) -> None:
        waiters = self._waiters.get(task_id)
        if waiters is None:
            return
        waiters.discard(waiter)
        if not waiters:
            del self._waiters[task_id]

    def ensure_listener(self) -> None:
        if self.closing:
            return
        if self._listener_task is None or self._listener_task.done():
            self._listener_task = asyncio.get_running_loop().create_task(self._listen())

    def _wake_all(self, *, catchup: bool) -> None:
        for waiters in list(self._waiters.values()):
            for waiter in list(waiters):
                if catchup:
                    waiter.catchup = True
                waiter.event.set()

    def _wake_task(self, task_id: str) -> None:
        waiters = self._waiters.get(task_id)
        if waiters:
            for waiter in list(waiters):
                waiter.task_notified = True
                waiter.event.set()

    async def _listen(self) -> None:
        delay = 0.5
        channel = self._backend.result_channel
        url, connect_timeout = self._backend.url, self._backend._connect_timeout
        while not self.closing:
            conn = None
            try:
                conn = await pg.AsyncConnection.connect(url, **pg.connection_options(url, connect_timeout))
                with conn.answer_within(connect_timeout):
                    await conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(channel)))
                self.listening = True
                delay = 0.5
                # Wake waiters registered before LISTEN finished so they re-check for missed results.
                self._wake_all(catchup=True)
                while not self.closing:
                    async for notify in conn.notifies(timeout=LISTENER_CHECK_INTERVAL):
                        if notify.channel == channel:
                            self._wake_task(notify.payload)
                    with conn.answer_within(connect_timeout):
                        await conn.execute("SELECT 1")
            except asyncio.CancelledError:
                raise
            except Exception:
                if not self.closing:
                    logger.warning(
                        "PostgreSQL result listener lost its connection; reconnecting in %.1fs.",
                        delay,
                        exc_info=True,
                    )
            finally:
                was_listening = self.listening
                self.listening = False
                if conn is not None:
                    with contextlib.suppress(Exception):
                        await conn.close()
                if was_listening and not self.closing:
                    self._wake_all(catchup=False)
            if not self.closing:
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def close(self) -> None:
        self.closing = True
        self._wake_all(catchup=False)
        listener_task = self._listener_task
        self._listener_task = None
        if listener_task is not None:
            listener_task.cancel()
            await asyncio.gather(listener_task, return_exceptions=True)
        self.listening = False
        async with self._lock:
            pool = self._pool
            self._pool = None
        if pool is not None:
            pool.hang_up()
            await pool.close()
        # Last, so that a close that is cancelled is made up for when the loop shuts down.
        self._guard = None


class _Statements:
    """SQL statements for one PostgreSQL result backend with table names filled in."""

    def __init__(self, schema: str | None, prefix: str, unlogged: bool) -> None:
        def table(name: str) -> Any:
            return sql.Identifier(schema, f"{prefix}{name}") if schema else sql.Identifier(f"{prefix}{name}")

        def index(name: str) -> Any:
            return sql.Identifier(f"{prefix}{name}")

        names = {
            "result": table("result"),
            "chord": table("chord"),
            "chord_part": table("chord_part"),
            "result_expires": index("result_expires"),
            "chord_expires": index("chord_expires"),
            "chord_part_expires": index("chord_part_expires"),
            "persistence": sql.SQL("UNLOGGED " if unlogged else ""),
        }

        def q(text: LiteralString) -> Any:
            return sql.SQL(text).format(**{key: value for key, value in names.items() if "{" + key + "}" in text})

        self.tables_ready = "SELECT bool_and(to_regclass(name) IS NOT NULL) FROM unnest(%s::text[]) AS name"
        tables = [names[name].as_string() for name in ("result", "chord", "chord_part")]
        self.tables_ready_params = (tables,)
        self.schema = [
            q(
                "CREATE {persistence}TABLE IF NOT EXISTS {result} ("
                " key text PRIMARY KEY,"
                " status text,"
                " payload bytea NOT NULL,"
                " expires_at timestamptz)"
            ),
            q("CREATE INDEX IF NOT EXISTS {result_expires} ON {result} (expires_at) WHERE expires_at IS NOT NULL"),
            q(
                "CREATE {persistence}TABLE IF NOT EXISTS {chord} ("
                " group_id text PRIMARY KEY,"
                " size integer,"
                " total_diff integer NOT NULL DEFAULT 0,"
                " claim_token text,"
                " claim_expires_at timestamptz,"
                " done boolean NOT NULL DEFAULT false,"
                " expires_at timestamptz)"
            ),
            q("CREATE INDEX IF NOT EXISTS {chord_expires} ON {chord} (expires_at) WHERE expires_at IS NOT NULL"),
            q(
                "CREATE {persistence}TABLE IF NOT EXISTS {chord_part} ("
                " group_id text NOT NULL,"
                " part_key text NOT NULL,"
                " group_index integer NOT NULL,"
                " payload bytea NOT NULL,"
                " expires_at timestamptz,"
                " PRIMARY KEY (group_id, part_key))"
            ),
            q(
                "CREATE INDEX IF NOT EXISTS {chord_part_expires} ON {chord_part} (expires_at)"
                " WHERE expires_at IS NOT NULL"
            ),
        ]

        self.get = q("SELECT payload FROM {result} WHERE key = %s AND (expires_at IS NULL OR expires_at > now())")
        self.exists = q(
            "SELECT EXISTS (SELECT 1 FROM {result} WHERE key = %s AND (expires_at IS NULL OR expires_at > now()))"
        )
        self.mget = q(
            "SELECT key, payload FROM {result}"
            " WHERE key = ANY(%s::text[]) AND (expires_at IS NULL OR expires_at > now())"
        )
        self.set = q(
            "INSERT INTO {result} (key, status, payload, expires_at)"
            " VALUES (%(key)s, NULL, %(payload)s,"
            "  CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + %(expires)s * interval '1 second' END)"
            " ON CONFLICT (key) DO UPDATE"
            " SET status = NULL, payload = EXCLUDED.payload, expires_at = EXCLUDED.expires_at"
        )
        self.store_protected = q(
            "INSERT INTO {result} (key, status, payload, expires_at)"
            " VALUES (%(key)s, %(status)s, %(payload)s,"
            "  CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + %(expires)s * interval '1 second' END)"
            " ON CONFLICT (key) DO UPDATE"
            " SET status = EXCLUDED.status, payload = EXCLUDED.payload, expires_at = EXCLUDED.expires_at"
            " WHERE ({result}.expires_at IS NOT NULL AND {result}.expires_at <= now())"
            "  OR {result}.status IS NULL"
            "  OR NOT ({result}.status = ANY(%(states)s::text[]))"
            " RETURNING key"
        )
        self.store_allowed_insert = q(
            "INSERT INTO {result} (key, status, payload, expires_at)"
            " VALUES (%(key)s, %(status)s, %(payload)s,"
            "  CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + %(expires)s * interval '1 second' END)"
            " ON CONFLICT (key) DO UPDATE"
            " SET status = EXCLUDED.status, payload = EXCLUDED.payload, expires_at = EXCLUDED.expires_at"
            " WHERE ({result}.expires_at IS NOT NULL AND {result}.expires_at <= now())"
            "  OR {result}.status IS NULL"
            "  OR {result}.status = ANY(%(states)s::text[])"
            " RETURNING key"
        )
        self.store_allowed_update = q(
            "UPDATE {result}"
            " SET status = %(status)s, payload = %(payload)s,"
            "  expires_at = CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + %(expires)s * interval '1 second' END"
            " WHERE key = %(key)s"
            "  AND (expires_at IS NULL OR expires_at > now())"
            "  AND status = ANY(%(states)s::text[])"
            " RETURNING key"
        )
        self.delete = q("DELETE FROM {result} WHERE key = %s")
        self.expire = q(
            "UPDATE {result}"
            " SET expires_at = CASE WHEN %(expires)s::double precision > 0"
            "  THEN now() + %(expires)s * interval '1 second' END"
            " WHERE key = %(key)s AND (expires_at IS NULL OR expires_at > now())"
        )
        self.cleanup_results = q("DELETE FROM {result} WHERE expires_at IS NOT NULL AND expires_at <= now()")
        # Parts live as long as their chord, whose expiry each header return renews.
        # Their own expiry is for those that have no chord any more.
        self.cleanup_chords = q(
            "WITH over AS (DELETE FROM {chord} WHERE expires_at IS NOT NULL AND expires_at <= now() RETURNING group_id)"
            " DELETE FROM {chord_part} USING over WHERE {chord_part}.group_id = over.group_id"
        )
        self.cleanup_chord_parts = q(
            "DELETE FROM {chord_part} p WHERE p.expires_at IS NOT NULL AND p.expires_at <= now()"
            " AND NOT EXISTS (SELECT 1 FROM {chord} c WHERE c.group_id = p.group_id"
            "  AND (c.expires_at IS NULL OR c.expires_at > now()))"
        )

        self.set_chord_size_insert = q(
            "INSERT INTO {chord} (group_id, size, claim_token, claim_expires_at, done, expires_at)"
            " VALUES (%(gid)s, %(size)s, NULL, NULL, false,"
            "  CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + %(expires)s * interval '1 second' END)"
            " ON CONFLICT (group_id) DO NOTHING"
            " RETURNING group_id"
        )
        self.chord_lock_state = q(
            "SELECT done, (expires_at IS NOT NULL AND expires_at <= now())"
            " FROM {chord} WHERE group_id = %(gid)s FOR UPDATE"
        )
        self.set_chord_size_update = q(
            "UPDATE {chord}"
            " SET size = %(size)s,"
            "  total_diff = CASE WHEN %(reset)s THEN 0 ELSE total_diff END,"
            "  claim_token = NULL,"
            "  claim_expires_at = NULL,"
            "  done = false,"
            "  expires_at = CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + %(expires)s * interval '1 second' END"
            " WHERE group_id = %(gid)s"
        )
        self.add_to_chord = q(
            "WITH mark AS ("
            " INSERT INTO {result} (key, payload, expires_at)"
            " VALUES (%(mark)s, '', now() + %(mark_ttl)s * interval '1 second')"
            " ON CONFLICT (key) DO NOTHING RETURNING key)"
            " INSERT INTO {chord} (group_id, total_diff, expires_at)"
            " SELECT %(gid)s, 1,"
            "  CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + %(expires)s * interval '1 second' END"
            " FROM mark"
            " ON CONFLICT (group_id) DO UPDATE"
            " SET size = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN NULL ELSE {chord}.size END,"
            "  total_diff = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN 1 ELSE {chord}.total_diff + 1 END,"
            "  claim_token = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN NULL ELSE {chord}.claim_token END,"
            "  claim_expires_at = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN NULL ELSE {chord}.claim_expires_at END,"
            "  done = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN false ELSE {chord}.done END,"
            "  expires_at = CASE"
            "   WHEN {chord}.done AND ({chord}.expires_at IS NULL OR {chord}.expires_at > now())"
            "   THEN {chord}.expires_at ELSE EXCLUDED.expires_at END"
        )
        self.chord_lock_and_touch = q(
            "INSERT INTO {chord} (group_id, expires_at)"
            " VALUES (%(gid)s,"
            "  CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + %(expires)s * interval '1 second' END)"
            " ON CONFLICT (group_id) DO UPDATE"
            " SET size = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN NULL ELSE {chord}.size END,"
            "  total_diff = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN 0 ELSE {chord}.total_diff END,"
            "  claim_token = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN NULL ELSE {chord}.claim_token END,"
            "  claim_expires_at = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN NULL ELSE {chord}.claim_expires_at END,"
            "  done = CASE"
            "   WHEN {chord}.expires_at IS NOT NULL AND {chord}.expires_at <= now()"
            "   THEN false ELSE {chord}.done END,"
            "  expires_at = CASE"
            "   WHEN {chord}.done AND ({chord}.expires_at IS NULL OR {chord}.expires_at > now())"
            "   THEN {chord}.expires_at ELSE EXCLUDED.expires_at END"
            " RETURNING size, total_diff, done"
        )
        self.chord_put_part = q(
            "INSERT INTO {chord_part} (group_id, part_key, group_index, payload, expires_at)"
            " VALUES (%(gid)s, %(part_key)s, %(group_index)s, %(payload)s,"
            "  CASE WHEN %(expires)s::double precision > 0"
            "   THEN now() + 2 * %(expires)s * interval '1 second' END)"
            " ON CONFLICT (group_id, part_key) DO UPDATE"
            " SET group_index = EXCLUDED.group_index,"
            "  payload = EXCLUDED.payload,"
            "  expires_at = EXCLUDED.expires_at"
            # A header task that succeeded and was only sent again cannot fail the chord any more.
            " WHERE %(succeeded)s"
        )
        self.chord_count_parts = q("SELECT count(*) FROM {chord_part} WHERE group_id = %(gid)s")
        self.chord_expire_parts = q(
            "UPDATE {chord_part} SET expires_at = now() + %(done_ttl)s * interval '1 second' WHERE group_id = %(gid)s"
        )
        self.chord_claim = q(
            "UPDATE {chord}"
            " SET claim_token = %(claim)s,"
            "  claim_expires_at = now() + %(claim_ttl)s * interval '1 second'"
            " WHERE group_id = %(gid)s"
            "  AND NOT done"
            "  AND (claim_token IS NULL OR claim_token = %(claim)s OR claim_expires_at <= now())"
            " RETURNING group_id"
        )
        self.chord_get_parts = q("SELECT payload FROM {chord_part} WHERE group_id = %(gid)s ORDER BY group_index")
        self.chord_extend_claim = q(
            "UPDATE {chord}"
            " SET claim_token = %(claim)s,"
            "  claim_expires_at = now() + %(claim_ttl)s * interval '1 second'"
            " WHERE group_id = %(gid)s"
            "  AND NOT done"
            "  AND size IS NOT NULL"
            # A lapsed claim keeps its token until another worker takes over.
            # A NULL token means set_chord_size started a new run of a reused group id.
            "  AND claim_token = %(claim)s"
            " RETURNING group_id"
        )
        self.chord_drop_claim = q(
            "UPDATE {chord} SET claim_token = NULL, claim_expires_at = NULL"
            " WHERE group_id = %(gid)s AND claim_token = %(claim)s"
        )
        # Keeps a complex chord's GroupResult as long as its chord, and never
        # shortens a row or gives an expiry to a permanent one.
        self.chord_extend_group = q(
            "UPDATE {result}"
            " SET expires_at = GREATEST(expires_at, now() + %(expires)s * interval '1 second')"
            " WHERE key = %(key)s AND expires_at > now()"
        )
        self.chord_release = q(
            "UPDATE {chord}"
            " SET done = true,"
            "  size = NULL,"
            "  total_diff = CASE WHEN %(clear_parts)s THEN 0 ELSE total_diff END,"
            # The token stays: a release whose reply was lost is repeated.
            "  claim_expires_at = NULL,"
            "  expires_at = now() + %(done_ttl)s * interval '1 second'"
            " WHERE group_id = %(gid)s AND claim_token = %(claim)s"
            " RETURNING group_id"
        )
        self.chord_delete_parts = q("DELETE FROM {chord_part} WHERE group_id = %(gid)s")
        self.chord_reset = q(
            "WITH over AS ("
            " DELETE FROM {chord} WHERE group_id = %(gid)s AND (done OR expires_at <= now())"
            " RETURNING group_id), parts AS ("
            " DELETE FROM {chord_part} USING over WHERE {chord_part}.group_id = over.group_id)"
            " SELECT group_id FROM {chord}"
            " WHERE group_id = %(gid)s AND NOT done AND claim_token IS NOT NULL AND claim_expires_at > now()"
        )


_NO_FLUSH: LiteralString = "SET LOCAL synchronous_commit = off"
# Commits, and with that writes everything to disk that came before in the log.
_FLUSH: LiteralString = "SELECT pg_logical_emit_message(true, 'celery', '')"


@contextlib.contextmanager
def _flushed_after_locks(conn: Any) -> Generator[None]:
    """A transaction that waits for the disk only once others can have its locks."""
    with conn.transaction():
        conn.execute(_NO_FLUSH)
        yield
    conn.execute(_FLUSH)


@contextlib.asynccontextmanager
async def _aflushed_after_locks(conn: Any) -> AsyncGenerator[None]:
    """Async version of _flushed_after_locks."""
    async with conn.transaction():
        await conn.execute(_NO_FLUSH)
        yield
    await conn.execute(_FLUSH)


def _id_to_str(value: Any) -> str:
    if isinstance(value, bytes):
        return bytes_to_str(value)
    return value if isinstance(value, str) else str(value)


def _expire_value_seconds(value: float | timedelta | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, timedelta):
        return value.total_seconds()
    return float(value)


def _channel_name(schema: str | None, prefix: str, suffix: str) -> str:
    namespace = f"{schema}.{prefix}" if schema else prefix
    name = f"{namespace}{suffix}"
    if len(name.encode("utf-8")) <= MAX_CHANNEL_LENGTH:
        return name
    digest = hashlib.blake2b(name.encode("utf-8"), digest_size=8).hexdigest()
    return f"celery_{suffix}_{digest}"


def _option_seconds(options: dict[str, Any], name: str, default: float) -> float:
    value = options.get(name, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(f"{name} must be a number of seconds, got {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0 seconds, got {value!r}")
    return float(value)


def _option_int(options: dict[str, Any], name: str, default: int, *, minimum: int) -> int:
    value = options.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an integer, got {value!r}")
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}, got {value!r}")
    return value


def _close_sync_pool(pool: Any, owner_pid: int) -> None:
    if os.getpid() != owner_pid:
        _ABANDONED_POOLS.append(pool)
        return
    with contextlib.suppress(Exception):
        pool.close()
