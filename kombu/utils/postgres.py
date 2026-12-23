"""Connection handling shared by the PostgreSQL transport and the PostgreSQL result backend."""

import asyncio
import contextlib
import copy
import math
import selectors
import socket
import time
from collections.abc import AsyncGenerator, Generator, Iterable
from typing import Any, LiteralString

import psycopg
from psycopg import errors
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import AsyncConnectionPool, ConnectionPool, PoolTimeout

from kombu.log import get_logger

__all__ = (
    "CHANNEL_ERRORS",
    "CONNECTION_ERRORS",
    "AsyncConnection",
    "AsyncPool",
    "SyncConnection",
    "SyncPool",
    "connection_options",
    "normalize_url",
)

logger = get_logger(__name__)

#: The server is gone, or was demoted and only reads. The last one also ends the connection.
CONNECTION_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    psycopg.OperationalError,
    psycopg.InterfaceError,
    PoolTimeout,
    errors.ReadOnlySqlTransaction,
    errors.IdleInTransactionSessionTimeout,
)
CHANNEL_ERRORS: tuple[type[Exception], ...] = (
    psycopg.ProgrammingError,
    psycopg.DataError,
    psycopg.IntegrityError,
)

#: Seconds the server may take to answer before its connection counts as dead.
ANSWER_TIMEOUT = 60.0
#: Seconds to wait for one of the connections of a pool that are all in use.
POOL_TIMEOUT = 30.0

_SET_CONFIG: LiteralString = (
    "SELECT set_config(name, value, false) FROM unnest(%s::text[], %s::text[]) AS setting(name, value)"
)
# Never part of a transaction that writes: PostgreSQL commits those that notify one
# after the other, so each would wait for the disk writes of all others.
_NOTIFY: LiteralString = "SELECT pg_notify(channel, payload) FROM unnest(%s::text[], %s::text[]) AS n(channel, payload)"


def normalize_url(url: str) -> str:
    """Turn the SQLAlchemy-style ``postgresql+psycopg://`` into a libpq URI."""
    scheme, sep, rest = url.partition("://")
    # Celery's backend lookup cuts off what is before the plus sign.
    driver = scheme.removeprefix("postgresql+")
    if sep and driver not in ("postgresql", "postgres"):
        if driver != "psycopg":
            raise ValueError(
                f"The driver {driver!r} in the PostgreSQL URL is not supported. Use postgresql:// instead."
            )
        url = f"postgresql://{rest}"
    try:
        conninfo_to_dict(url)
    except psycopg.ProgrammingError as exc:
        if "query parameter" in str(exc):
            raise
        # The message of libpq quotes what it could not read, such as the password.
        raise ValueError(
            "Cannot read the PostgreSQL URL. Special characters in the password must be percent-encoded, % as %25."
        ) from None
    return url


def connection_options(url: str, connect_timeout: float) -> dict[str, Any]:
    """The arguments to connect to ``url`` with, whose own parameters win."""
    defaults = {
        # libpq takes whole seconds.
        "connect_timeout": math.ceil(connect_timeout),
        # A host that vanishes closes no connection. With these an idle one ends
        # after 40 seconds, and one that waits for the host to confirm data after 30.
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        "tcp_user_timeout": 30_000,
    }
    given = conninfo_to_dict(url)
    return {"autocommit": True, **{name: value for name, value in defaults.items() if name not in given}}


class _Connecting:
    """Tells a pool why its last connection attempt failed."""

    error: Exception | None = None


class AsyncConnection(psycopg.AsyncConnection):
    """A connection that can hang up on a server that does not answer."""

    @classmethod
    async def connect(cls, conninfo: str = "", **kwargs: Any) -> AsyncConnection:
        connecting: _Connecting | None = kwargs.pop("connecting", None)
        settings: dict[str, str] = kwargs.pop("settings", {})
        conn = None
        try:
            conn = await super().connect(conninfo, **kwargs)
            if settings:
                with conn.answer_within(ANSWER_TIMEOUT):
                    await conn.execute(_SET_CONFIG, (list(settings), list(settings.values())))
        except BaseException as exc:
            if conn is not None:
                await conn.close()
            if connecting is not None and isinstance(exc, Exception):
                connecting.error = exc
            raise
        return conn

    @contextlib.contextmanager
    def answer_within(self, seconds: float) -> Generator[None]:
        """Close the connection when the block takes longer, so that its statement fails."""
        # Cancelling the statement is no way out: psycopg asks the server to cancel it, and waits.
        timer = asyncio.get_running_loop().call_later(seconds, self._no_answer, seconds)
        try:
            yield
        finally:
            timer.cancel()

    async def cancel_safe(self, *, timeout: float = 30.0) -> None:
        """Stop the statement in progress, which psycopg does when its caller is cancelled."""
        if psycopg.capabilities.has_cancel_safe():
            await super().cancel_safe(timeout=timeout)
        else:
            # Asking the server has no time limit before libpq 17, and one that is gone never answers.
            self.hang_up()

    def _no_answer(self, seconds: float) -> None:
        logger.warning("The PostgreSQL server did not answer for %g seconds; closing the connection.", seconds)
        self.hang_up()

    def hang_up(self) -> None:
        """End the connection under the statement in progress, which fails."""
        # The descriptor stays open, as the event loop still watches it.
        with contextlib.suppress(OSError, psycopg.Error), socket.fromfd(self.fileno(), -1, -1) as sock:
            sock.shutdown(socket.SHUT_RDWR)


class SyncConnection(psycopg.Connection):
    @classmethod
    def connect(cls, conninfo: str = "", **kwargs: Any) -> SyncConnection:
        connecting: _Connecting | None = kwargs.pop("connecting", None)
        settings: dict[str, str] = kwargs.pop("settings", {})
        conn = None
        try:
            conn = super().connect(conninfo, **kwargs)
            if settings:
                conn.execute(_SET_CONFIG, (list(settings), list(settings.values())))
        except BaseException as exc:
            if conn is not None:
                conn.close()
            if connecting is not None and isinstance(exc, Exception):
                connecting.error = exc
            raise
        return conn


def _pool_options(
    url: str, connecting: _Connecting, connect_timeout: float, synchronous_commit: str | None
) -> dict[str, Any]:
    # The statements rely on seeing what others commit, whatever the server's default is.
    settings = {"default_transaction_isolation": "read committed"}
    if synchronous_commit is not None:
        settings["synchronous_commit"] = str(synchronous_commit)
    # Each host of the URL gets the whole connect timeout.
    hosts = str(conninfo_to_dict(url).get("host") or "").count(",") + 1
    return {
        "kwargs": {**connection_options(url, connect_timeout), "connecting": connecting, "settings": settings},
        "timeout": max(POOL_TIMEOUT, connect_timeout * hosts),
        # Connecting that failed is tried again when somebody asks for a connection, not before.
        "reconnect_timeout": 0,
        # Raised once there is a connection. A pool that connects when it is opened
        # connects once more for the first caller, who comes before that is done.
        "min_size": 0,
        "open": False,
    }


def _has_input(conn: AsyncConnection | SyncConnection) -> bool:
    """Whether an idle connection has something to read, as when the server closed it."""
    with selectors.DefaultSelector() as selector:
        selector.register(conn.fileno(), selectors.EVENT_READ)
        return bool(selector.select(0))


class AsyncPool(AsyncConnectionPool[AsyncConnection]):
    """A connection pool that raises why it cannot connect, where psycopg's logs it and keeps trying."""

    def __init__(
        self, url: str, *, connect_timeout: float, min_size: int, synchronous_commit: str | None = None, **kwargs: Any
    ) -> None:
        self._connecting = connecting = _Connecting()
        self._waits: set[asyncio.Timeout] = set()
        #: The connections in use, with the time since when.
        self._used: dict[AsyncConnection, float] = {}
        self._last_answer = 0.0
        self._connect_timeout = connect_timeout
        self._keep = min_size
        self._notify_lock = asyncio.Lock()
        self._notifications: set[tuple[str, str]] = set()
        super().__init__(
            url,
            connection_class=AsyncConnection,
            check=self._check_idle,
            reconnect_failed=self._connecting_failed,
            **_pool_options(url, connecting, connect_timeout, synchronous_commit),
            **kwargs,
        )

    async def _check_idle(self, conn: AsyncConnection) -> None:
        if not _has_input(conn):
            return
        try:
            with conn.answer_within(self._connect_timeout):
                await self.check_connection(conn)
        except Exception:
            await self.drain()
            raise

    def _connecting_failed(self, _pool: Any) -> None:
        # A connection that is left goes to those who wait when it is returned.
        if not self.get_stats()["pool_size"]:
            while self._waits:
                self._waits.pop().reschedule(0)

    async def getconn(self, timeout: float | None = None) -> AsyncConnection:
        wait = asyncio.timeout(None)
        try:
            async with wait:
                self._waits.add(wait)
                conn = await super().getconn(timeout)
                self._used[conn] = time.monotonic()
                return conn
        except TimeoutError:
            if self._connecting.error is None or not wait.expired():
                raise
            raise copy.copy(self._connecting.error) from None
        finally:
            self._waits.discard(wait)

    async def putconn(self, conn: AsyncConnection) -> None:
        try:
            await super().putconn(conn)
        finally:
            self._used.pop(conn, None)
        if self.min_size < self._keep:
            await self.resize(self._keep, self.max_size)

    @contextlib.asynccontextmanager
    async def connection(
        self, timeout: float | None = None, *, answer_timeout: float | None = ANSWER_TIMEOUT
    ) -> AsyncGenerator[AsyncConnection]:
        """A pooled connection, whose statements fail once the block took ``answer_timeout`` seconds."""
        async with super().connection(timeout) as conn:
            try:
                if answer_timeout is None:
                    yield conn
                else:
                    with conn.answer_within(answer_timeout):
                        yield conn
            except Exception as exc:
                if _is_lost(conn, exc):
                    await self.drain()
                raise
            self._last_answer = time.monotonic()

    def silent_for(self) -> float:
        """Seconds for which the server has not answered anything that waits for it."""
        now = time.monotonic()
        return now - max(min(self._used.values(), default=now), self._last_answer)

    async def notify(self, channel: str, payloads: Iterable[str]) -> None:
        """Send notifications, in one statement with those of others that wait for the same."""
        notifications = {(channel, payload) for payload in payloads}
        if not notifications:
            return
        self._notifications |= notifications
        async with self._notify_lock:
            batch, self._notifications = self._notifications, set()
            if not batch:
                # Another caller sent them while this one waited.
                return
            channels, batch_payloads = zip(*batch, strict=True)
            try:
                async with self.connection(answer_timeout=self._connect_timeout) as conn:
                    await conn.execute(_NOTIFY, (list(channels), list(batch_payloads)))
            except Exception as exc:
                _log_lost_notification(exc)
            except BaseException:
                self._notifications |= batch
                raise

    async def close(self, timeout: float = 1.0) -> None:
        """Close the pool, and the connections in use under their statements, which fail."""
        for conn in list(self._used):
            conn.hang_up()
        await super().close(timeout)


class SyncPool(ConnectionPool[SyncConnection]):
    """:class:`AsyncPool` for threads. Here only TCP notices a server that stopped answering."""

    def __init__(
        self, url: str, *, connect_timeout: float, min_size: int, synchronous_commit: str | None = None, **kwargs: Any
    ) -> None:
        self._connecting = connecting = _Connecting()
        self._keep = min_size
        super().__init__(
            url,
            connection_class=SyncConnection,
            check=self._check_idle,
            reconnect_failed=self._connecting_failed,
            **_pool_options(url, connecting, connect_timeout, synchronous_commit),
            **kwargs,
        )

    def _check_idle(self, conn: SyncConnection) -> None:
        if not _has_input(conn):
            return
        try:
            self.check_connection(conn)
        except Exception:
            self.drain()
            raise

    def _connecting_failed(self, _pool: Any) -> None:
        error = self._connecting.error
        if error is None or self.get_stats()["pool_size"]:
            return
        # psycopg_pool has no call for this. In a version without these names the threads wait out their timeout.
        if hasattr(self, "_lock") and hasattr(self, "_waiting"):
            with self._lock:
                waiting = list(self._waiting)
                self._waiting.clear()
            for client in waiting:
                client.fail(copy.copy(error))

    def putconn(self, conn: SyncConnection) -> None:
        super().putconn(conn)
        if self.min_size < self._keep:
            self.resize(self._keep, self.max_size)

    @contextlib.contextmanager
    def connection(self, timeout: float | None = None) -> Generator[SyncConnection]:
        with super().connection(timeout) as conn:
            try:
                yield conn
            except Exception as exc:
                if _is_lost(conn, exc):
                    self.drain()
                raise

    def notify(self, channel: str, payload: str) -> None:
        try:
            with self.connection() as conn:
                conn.execute(_NOTIFY, ([channel], [payload]))
        except Exception as exc:
            _log_lost_notification(exc)


def _is_lost(conn: AsyncConnection | SyncConnection, exc: Exception) -> bool:
    """Whether the pool's other connections are probably of no use either."""
    return conn.closed or isinstance(exc, errors.ReadOnlySqlTransaction)


def _log_lost_notification(exc: Exception) -> None:
    # What it was about is committed, so the caller must not do that again.
    logger.warning("Could not send a PostgreSQL notification, the listeners notice when they next look: %r", exc)
