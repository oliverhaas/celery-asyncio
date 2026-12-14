import pickle
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from celery import Celery, states
from celery.app import backends
from celery.backends import postgres as pg_backend
from celery.backends.postgres import MAX_CHANNEL_LENGTH, PostgresBackend
from celery.exceptions import ImproperlyConfigured, TimeoutError

psycopg = pytest.importorskip("psycopg")
from psycopg_pool import PoolClosed, PoolTimeout


def _make_app(**conf):
    app = Celery("pg-unit-test")
    app.conf.update(conf)
    return app


@pytest.mark.parametrize(
    ("raw_url", "expected_url"),
    [
        ("postgresql://user:secret@localhost:5432/app", "postgresql://user:secret@localhost:5432/app"),
        ("postgres://user:secret@localhost:5432/app", "postgres://user:secret@localhost:5432/app"),
        (
            "postgresql+psycopg://user:secret@localhost:5432/app?sslmode=require",
            "postgresql://user:secret@localhost:5432/app?sslmode=require",
        ),
    ],
)
def test_backend_aliases_resolve_postgres_urls(raw_url, expected_url):
    app = _make_app()
    cls, parsed_url = backends.by_url(raw_url, loader=app.loader)
    assert cls is PostgresBackend

    backend = cls(app=app, url=parsed_url)
    assert backend.url == expected_url


def test_missing_psycopg_raises_improperly_configured(monkeypatch):
    monkeypatch.setattr(pg_backend, "psycopg", None)
    with pytest.raises(ImproperlyConfigured, match="psycopg 3"):
        PostgresBackend(app=_make_app(), url="postgresql://localhost/test")


def test_missing_url_raises_improperly_configured():
    with pytest.raises(ImproperlyConfigured, match="database URL"):
        PostgresBackend(app=_make_app(), url=None)


def test_as_uri_sanitizes_password():
    backend = PostgresBackend(app=_make_app(), url="postgresql://user:topsecret@db.internal:5432/app")
    assert "topsecret" not in backend.as_uri()
    assert backend.as_uri(include_password=True) == "postgresql://user:topsecret@db.internal:5432/app"


@pytest.mark.parametrize(
    ("options", "exc_type"),
    [
        ({"polling_interval": 0}, ValueError),
        ({"polling_interval": -1}, ValueError),
        ({"polling_interval": True}, TypeError),
        ({"connect_timeout": "fast"}, TypeError),
        ({"pool_min_size": -1}, ValueError),
        ({"pool_min_size": True}, TypeError),
        ({"pool_min_size": 5, "pool_max_size": 2}, ValueError),
    ],
)
def test_invalid_transport_options_raise(options, exc_type):
    app = _make_app(result_backend_transport_options=options)
    with pytest.raises(exc_type):
        PostgresBackend(app=app, url="postgresql://localhost/test")


def test_long_schema_and_prefix_stay_within_postgres_channel_limit():
    app_a = _make_app(result_backend_transport_options={"schema": "a" * 40, "table_prefix": "prefix_one_"})
    app_b = _make_app(result_backend_transport_options={"schema": "a" * 40, "table_prefix": "prefix_two_"})

    backend_a = PostgresBackend(app=app_a, url="postgresql://localhost/test")
    backend_b = PostgresBackend(app=app_b, url="postgresql://localhost/test")

    assert len(backend_a.result_channel.encode("utf-8")) <= MAX_CHANNEL_LENGTH
    assert len(backend_b.result_channel.encode("utf-8")) <= MAX_CHANNEL_LENGTH
    assert backend_a.result_channel != backend_b.result_channel


def test_pickle_round_trip(depends_on_current_app):
    app = _make_app(result_expires=3600)
    app.set_current()
    backend = PostgresBackend(app=app, url="postgresql://localhost/test")

    restored = pickle.loads(pickle.dumps(backend))
    assert isinstance(restored, PostgresBackend)
    assert restored.url == backend.url
    assert restored.expires == 3600


def test_capabilities_and_expiry_properties():
    app = _make_app(
        result_expires=timedelta(hours=2),
        result_failure_expires=timedelta(days=3),
        result_chord_expires=timedelta(minutes=30),
    )
    backend = PostgresBackend(app=app, url="postgresql://localhost/test")

    assert backend.supports_autoexpire is False
    assert backend.supports_native_join is True
    assert backend.supports_result_compression is True
    assert backend.supports_failure_expires is True
    assert backend.expires == 7200.0
    assert backend.failure_expires == 259200.0
    assert backend.chord_expires == 1800.0


def test_exception_safe_to_retry_matches_connection_errors():
    backend = PostgresBackend(app=_make_app(), url="postgresql://localhost/test")

    assert backend.exception_safe_to_retry(psycopg.OperationalError("lost")) is True
    assert backend.exception_safe_to_retry(psycopg.InterfaceError("closed")) is True
    assert backend.exception_safe_to_retry(PoolTimeout("busy")) is True
    assert backend.exception_safe_to_retry(PoolClosed("closed")) is False
    assert backend.exception_safe_to_retry(OSError("reset")) is True
    assert backend.exception_safe_to_retry(psycopg.ProgrammingError("syntax")) is False
    assert backend.exception_safe_to_retry(ValueError("bad")) is False


def test_wait_for_falls_back_to_polling_when_listener_unavailable(monkeypatch):
    backend = PostgresBackend(app=_make_app(), url="postgresql://localhost/test")
    metas = iter([{"status": states.PENDING, "result": None}, {"status": states.SUCCESS, "result": 7}])
    monkeypatch.setattr(backend, "get_task_meta", lambda _tid: next(metas))
    monkeypatch.setattr(backend, "_open_sync_listener", lambda: None)
    monkeypatch.setattr(pg_backend.time, "sleep", lambda _s: None)

    assert backend.wait_for("task-1", timeout=5, interval=0.05) == {"status": states.SUCCESS, "result": 7}


def test_wait_for_falls_back_to_polling_when_listener_drops(monkeypatch):
    backend = PostgresBackend(app=_make_app(), url="postgresql://localhost/test")
    metas = iter(
        [
            {"status": states.PENDING, "result": None},
            {"status": states.PENDING, "result": None},
            {"status": states.SUCCESS, "result": 9},
        ]
    )
    listener = MagicMock()
    listener.notifies.side_effect = psycopg.OperationalError("connection lost")
    monkeypatch.setattr(backend, "get_task_meta", lambda _tid: next(metas))
    monkeypatch.setattr(backend, "_open_sync_listener", lambda: listener)

    assert backend.wait_for("task-2", timeout=5, interval=0.05) == {"status": states.SUCCESS, "result": 9}
    listener.close.assert_called_once()


def test_wait_for_zero_timeout_checks_once_without_opening_listener(monkeypatch):
    backend = PostgresBackend(app=_make_app(), url="postgresql://localhost/test")
    open_listener = MagicMock()
    monkeypatch.setattr(backend, "get_task_meta", lambda _tid: {"status": states.PENDING, "result": None})
    monkeypatch.setattr(backend, "_open_sync_listener", open_listener)

    with pytest.raises(TimeoutError):
        backend.wait_for("task-3", timeout=0)

    open_listener.assert_not_called()


def test_listener_closes_its_connection_when_listen_fails(monkeypatch):
    backend = PostgresBackend(app=_make_app(), url="postgresql://localhost/test")
    conn = MagicMock()
    conn.execute.side_effect = psycopg.errors.FeatureNotSupported("LISTEN is not supported")
    monkeypatch.setattr(pg_backend.psycopg.Connection, "connect", lambda *_args, **_kwargs: conn)
    monkeypatch.setattr(backend, "get_task_meta", lambda _tid: {"status": states.PENDING, "result": None})

    with pytest.raises(psycopg.errors.FeatureNotSupported):
        backend.wait_for("task-4", timeout=5, interval=0.05)
    conn.close.assert_called_once()
