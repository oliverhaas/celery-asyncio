import asyncio
import contextlib
import gc
import itertools
import os
import threading
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit, urlunsplit

import pytest

from celery import Celery, states
from celery.app.task import Context
from celery.backends.base import COMPRESSED_PAYLOAD_MAGIC, _store_retry
from celery.backends.postgres import PostgresBackend
from celery.exceptions import ChordError, TimeoutError
from celery.result import AsyncResult, GroupResult
from celery.worker.control import UNSTARTED_STATES
from tests.proxy import Proxy

psycopg = pytest.importorskip("psycopg")
from psycopg_pool import AsyncConnectionPool, PoolClosed

_TEST_BACKEND = os.environ.get("TEST_BACKEND", "")
POSTGRES_URL = (
    os.environ.get("CELERY_TEST_POSTGRES_URL")
    or os.environ.get("KOMBU_TEST_POSTGRES_URL")
    or (_TEST_BACKEND if _TEST_BACKEND.startswith(("postgres://", "postgresql://")) else "")
    or "postgresql://postgres:postgres@localhost:5432/kombu_test"
)


@pytest.fixture
def prefix():
    value = f"cpg_{uuid.uuid4().hex[:12]}_"
    yield value
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        for table in ("result", "chord", "chord_part"):
            conn.execute(f'DROP TABLE IF EXISTS "{value}{table}"')


@pytest.fixture
def make_app(prefix):
    created = []

    def _make(*, url=POSTGRES_URL, transport_options=None, **conf):
        options = {"table_prefix": prefix, **(transport_options or {})}
        app = Celery("pg-result-integration", backend=url)
        app.conf.update(result_backend_transport_options=options, **conf)
        created.append(app)
        return app

    yield _make
    for app in created:
        backend = app._backend
        if isinstance(backend, PostgresBackend):
            backend.close()


@pytest.fixture
def proxy():
    proxy = Proxy(POSTGRES_URL, 5432)
    yield proxy
    proxy.close()


def _table_count(prefix, table):
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        return conn.execute(f'SELECT count(*) FROM "{prefix}{table}"').fetchone()[0]


def test_sync_store_get_and_forget(make_app):
    app = make_app()
    backend = app.backend
    task_id = str(uuid.uuid4())
    result = AsyncResult(task_id, app=app)

    assert result.state == states.PENDING
    assert backend.task_result_exists(task_id) is False

    backend.mark_as_done(task_id, {"answer": 42})

    assert backend.task_result_exists(task_id) is True
    assert result.get(timeout=5) == {"answer": 42}
    assert result.state == states.SUCCESS

    result.forget()

    assert backend.task_result_exists(task_id) is False
    assert backend.get_state(task_id) == states.PENDING


def test_sync_failure_propagates_exception_and_traceback(make_app):
    app = make_app()
    task_id = str(uuid.uuid4())
    result = AsyncResult(task_id, app=app)

    app.backend.mark_as_failure(task_id, ValueError("boom"), traceback="Traceback: boom")

    with pytest.raises(ValueError, match="boom"):
        result.get(timeout=5, propagate=True)
    assert isinstance(result.get(timeout=5, propagate=False), ValueError)
    assert result.traceback == "Traceback: boom"


@pytest.mark.asyncio(loop_scope="function")
async def test_async_store_aget_and_aforget(make_app):
    app = make_app()
    backend = app.backend
    task_id = str(uuid.uuid4())
    result = AsyncResult(task_id, app=app)

    try:
        assert await backend.atask_result_exists(task_id) is False

        await backend.amark_as_done(task_id, [1, 2, 3])

        assert await backend.atask_result_exists(task_id) is True
        assert await result.aget(timeout=5) == [1, 2, 3]

        await result.aforget()

        assert await backend.atask_result_exists(task_id) is False
        assert (await backend.aget_task_meta(task_id, cache=False))["status"] == states.PENDING
    finally:
        await backend.aclose()


@pytest.mark.parametrize("is_async", [False, True])
async def test_dropped_idle_connections_are_replaced(make_app, prefix, monkeypatch, is_async):
    monkeypatch.setenv("PGAPPNAME", prefix)
    backend = make_app(transport_options={"pool_min_size": 8}).backend
    if is_async:
        await (await backend._get_async_pool()).wait()
    else:
        backend._get_sync_pool().wait()
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        dropped = conn.execute(
            "SELECT count(*) FILTER (WHERE pg_terminate_backend(pid, 5000)) FROM pg_stat_activity "
            "WHERE application_name = %s AND pid <> pg_backend_pid()",
            (prefix,),
        ).fetchone()
    assert dropped == (8,)
    task_id = str(uuid.uuid4())

    async with asyncio.timeout(15):
        if is_async:
            await backend.aforget(task_id)
            await backend.aclose()
        else:
            await asyncio.to_thread(backend.forget, task_id)


def test_threads_share_the_connections_of_one_pool(make_app, prefix, monkeypatch):
    monkeypatch.setenv("PGAPPNAME", prefix)
    app = make_app(transport_options={"pool_max_size": 2})
    read_together = threading.Barrier(8)

    def read_result():
        read_together.wait()
        return AsyncResult(str(uuid.uuid4()), app=app).state

    with ThreadPoolExecutor(8) as threads:
        reads = [threads.submit(read_result) for _ in range(8)]
        assert [read.result() for read in reads] == [states.PENDING] * 8
        with psycopg.connect(POSTGRES_URL) as conn:
            (connections,) = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s AND pid <> pg_backend_pid()",
                (prefix,),
            ).fetchone()

    assert connections <= 2


@pytest.mark.parametrize(("is_group", "is_async"), [(False, True), (True, False)])
async def test_a_wait_for_results_survives_a_restart_of_the_server(make_app, proxy, is_group, is_async):
    waiting, storing = make_app(url=proxy.url), make_app()
    result = AsyncResult(str(uuid.uuid4()), app=waiting)
    if is_group:
        result = GroupResult(str(uuid.uuid4()), [result], app=waiting)
    task_id = result.results[0].id if is_group else result.id
    wait = asyncio.ensure_future(result.aget(timeout=20) if is_async else asyncio.to_thread(result.get, timeout=20))
    await asyncio.sleep(1)

    proxy.go_away()
    await asyncio.to_thread(storing.backend.mark_as_done, task_id, 42)
    await asyncio.sleep(2.5)
    proxy.come_back()

    assert await wait == ([42] if is_group else 42)
    await waiting.backend.aclose()


@pytest.mark.parametrize("is_group", [False, True])
async def test_get_waits_for_a_server_that_is_away(make_app, proxy, is_group):
    waiting, storing = make_app(url=proxy.url), make_app()
    result = task_result = AsyncResult(str(uuid.uuid4()), app=waiting)
    if is_group:
        result = GroupResult(str(uuid.uuid4()), [task_result], app=waiting)
    storing.backend.mark_as_done(task_result.id, 42)

    proxy.go_away()
    wait = asyncio.create_task(asyncio.to_thread(result.get, timeout=20))
    await asyncio.sleep(2)
    proxy.come_back()

    assert await wait == ([42] if is_group else 42)


@pytest.mark.parametrize("is_async", [False, True])
async def test_get_without_a_server_fails_within_its_timeout(make_app, is_async):
    parts = urlsplit(POSTGRES_URL)
    app = make_app(url=parts._replace(netloc=f"{parts.username}@127.0.0.1:1").geturl())
    result = AsyncResult(str(uuid.uuid4()), app=app)

    async with asyncio.timeout(4):
        with pytest.raises((psycopg.OperationalError, TimeoutError)):
            await (result.aget(timeout=1) if is_async else asyncio.to_thread(result.get, timeout=1))

    await app.backend.aclose()


@pytest.mark.parametrize("is_async", [False, True])
async def test_group_with_uuid_objects_as_task_ids(make_app, is_async):
    app = make_app()
    ids = [uuid.uuid4(), str(uuid.uuid4()), uuid.uuid4()]
    for value, task_id in enumerate(ids):
        app.backend.mark_as_done(task_id, value)
    result = GroupResult(str(uuid.uuid4()), [AsyncResult(task_id, app=app) for task_id in ids], app=app)

    if is_async:
        assert await result.aget(timeout=5) == [0, 1, 2]
        await app.backend.aclose()
    else:
        assert result.get(timeout=5) == [0, 1, 2]


def test_states_not_to_overwrite_and_overwrite_only(make_app):
    app = make_app()
    backend = app.backend
    done_id = str(uuid.uuid4())
    started_id = str(uuid.uuid4())
    received_id = str(uuid.uuid4())
    missing_id = str(uuid.uuid4())

    backend.store_result(done_id, "first", states.SUCCESS)
    backend.store_result(done_id, RuntimeError("late"), states.FAILURE)
    backend.mark_as_revoked(done_id, "too late")
    assert backend.get_state(done_id) == states.SUCCESS
    assert backend.get_result(done_id) == "first"

    backend.store_result(started_id, None, states.STARTED)
    backend.store_result(received_id, None, states.RECEIVED)
    backend.mark_as_revoked(started_id, "revoked", overwrite_only=UNSTARTED_STATES)
    backend.mark_as_revoked(received_id, "revoked", overwrite_only=UNSTARTED_STATES)
    backend.mark_as_revoked(missing_id, "revoked", overwrite_only={states.RECEIVED})

    assert backend.get_state(started_id) == states.STARTED
    assert backend.get_state(received_id) == states.REVOKED
    assert backend.get_state(missing_id) == states.PENDING


def test_result_extended_stores_request_metadata(make_app):
    app = make_app(result_extended=True)
    task_id = str(uuid.uuid4())
    request = Context(
        id=task_id,
        task="myapp.tasks.add",
        args=[2, 3],
        kwargs={"scale": 10},
        hostname="worker@host",
        retries=1,
        delivery_info={"routing_key": "math"},
    )

    app.backend.mark_as_done(task_id, 50, request=request)
    meta = app.backend.get_task_meta(task_id, cache=False)

    assert meta["result"] == 50
    assert meta["name"] == "myapp.tasks.add"
    assert meta["args"] == [2, 3]
    assert meta["kwargs"] == {"scale": 10}
    assert meta["worker"] == "worker@host"
    assert meta["retries"] == 1
    assert meta["queue"] == "math"


@pytest.mark.parametrize(
    ("serializer", "compression"),
    [
        ("json", "gzip"),
        ("json", "zstd"),
        ("pickle", None),
    ],
)
def test_serializers_and_compression(make_app, serializer, compression):
    app = make_app(
        result_serializer=serializer,
        result_accept_content=[serializer],
        result_compression=compression,
    )
    backend = app.backend
    task_id = str(uuid.uuid4())
    payload = {"items": list(range(50))}

    backend.store_result(task_id, payload, states.SUCCESS)
    raw = backend.get(backend.get_key_for_task(task_id))

    assert isinstance(raw, bytes)
    if compression:
        assert raw.startswith(COMPRESSED_PAYLOAD_MAGIC)
    assert backend.get_result(task_id) == payload


@pytest.mark.asyncio(loop_scope="function")
async def test_group_save_restore_delete_and_native_join(make_app):
    app = make_app()
    backend = app.backend
    ids = [str(uuid.uuid4()) for _ in range(4)]
    group_id = str(uuid.uuid4())
    group_res = GroupResult(group_id, [AsyncResult(tid, app=app) for tid in ids], app=app)

    try:
        group_res.save()
        restored = GroupResult.restore(group_id, app=app)
        assert restored is not None
        assert [r.id for r in restored.results] == ids

        for idx, tid in enumerate(ids):
            backend.mark_as_done(tid, idx * 10)

        assert restored.join_native(timeout=5) == [0, 10, 20, 30]

        async_group_id = str(uuid.uuid4())
        async_group = GroupResult(async_group_id, [AsyncResult(tid, app=app) for tid in ids], app=app)
        await async_group.asave()
        async_restored = await GroupResult.arestore(async_group_id, app=app)
        assert async_restored is not None
        assert await async_restored.ajoin_native(timeout=5) == [0, 10, 20, 30]

        group_res.delete()
        await async_group.adelete()
        assert GroupResult.restore(group_id, app=app) is None
        assert await GroupResult.arestore(async_group_id, app=app) is None
    finally:
        await backend.aclose()


def test_sync_wait_wakes_through_listen_notify(make_app):
    app = make_app(transport_options={"polling_interval": 30})
    writer_app = make_app()
    task_id = str(uuid.uuid4())
    result = AsyncResult(task_id, app=app)
    seen_states = []

    def publish_later():
        time.sleep(0.15)
        writer_app.backend.store_result(task_id, {"step": 1}, "PROGRESS")
        time.sleep(0.1)
        writer_app.backend.mark_as_done(task_id, "ready")

    worker = threading.Thread(target=publish_later)
    started = time.monotonic()
    worker.start()
    value = result.get(timeout=5, on_message=lambda meta: seen_states.append(meta["status"]))
    elapsed = time.monotonic() - started
    worker.join()

    assert value == "ready"
    assert elapsed < 2.0
    assert "PROGRESS" in seen_states
    assert seen_states[-1] == states.SUCCESS


@pytest.mark.asyncio(loop_scope="function")
async def test_async_wait_wakes_through_listen_notify(make_app):
    app = make_app(transport_options={"polling_interval": 30})
    writer_app = make_app()
    task_ids = [str(uuid.uuid4()) for _ in range(3)]
    results = [AsyncResult(tid, app=app) for tid in task_ids]

    async def write_later():
        await asyncio.sleep(0.15)
        for idx, tid in enumerate(task_ids):
            await writer_app.backend.amark_as_done(tid, idx + 1)

    try:
        started = time.monotonic()
        writer = asyncio.create_task(write_later())
        values = await asyncio.gather(*(res.aget(timeout=5) for res in results))
        elapsed = time.monotonic() - started
        await writer

        assert values == [1, 2, 3]
        assert elapsed < 2.0
    finally:
        await app.backend.aclose()
        await writer_app.backend.aclose()


@pytest.mark.asyncio(loop_scope="function")
async def test_polling_fallback_when_notify_is_missed(make_app, prefix):
    app = make_app(transport_options={"polling_interval": 0.15})
    sync_tid = str(uuid.uuid4())
    async_tid = str(uuid.uuid4())
    app.backend.get(app.backend.get_key_for_task(sync_tid))

    def insert_without_notify(tid, value):
        payload = app.backend.encode(
            {"status": states.SUCCESS, "result": value, "traceback": None, "children": [], "task_id": tid}
        )
        with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
            conn.execute(
                f'INSERT INTO "{prefix}result" (key, status, payload) VALUES (%s, %s, %s)',
                (app.backend.get_key_for_task(tid).decode(), states.SUCCESS, payload.encode()),
            )

    def write_sync():
        time.sleep(0.1)
        insert_without_notify(sync_tid, "sync-ok")

    async def write_async():
        await asyncio.sleep(0.1)
        insert_without_notify(async_tid, "async-ok")

    try:
        thread = threading.Thread(target=write_sync)
        thread.start()
        assert AsyncResult(sync_tid, app=app).get(timeout=3) == "sync-ok"
        thread.join()

        task = asyncio.create_task(write_async())
        assert await AsyncResult(async_tid, app=app).aget(timeout=3) == "async-ok"
        await task
    finally:
        await app.backend.aclose()


def test_chord_runs_body_once_under_concurrent_sync_returns(make_app):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []
    lock = threading.Lock()

    @app.task(name="test.pg.sync_body")
    def body_task(values):
        return sum(values)

    def fake_apply_async(args=(), _kwargs=None, **_options):
        with lock:
            dispatched.append(args[0])

    body_task.apply_async = fake_apply_async
    callback = body_task.s()
    header_size = 12
    backend.set_chord_size(group_id, header_size)

    def finish_part(index):
        req = Context(id=str(uuid.uuid4()), group=group_id, group_index=index, chord=callback)
        backend.on_chord_part_return(req, states.SUCCESS, index * 2)

    with ThreadPoolExecutor(max_workers=header_size) as pool:
        futures = [pool.submit(finish_part, i) for i in range(header_size)]
        for future in futures:
            future.result()

    late_req = Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback)
    backend.on_chord_part_return(late_req, states.SUCCESS, 999)

    assert dispatched == [[i * 2 for i in range(header_size)]]


@pytest.fixture
def chord_body():
    dispatched = []

    def body(app):
        @app.task(name="test.pg.body")
        def body_task(values):
            return values

        def apply_async(args=(), _kwargs=None, **_options):
            dispatched.append(args[0])

        body_task.apply_async = apply_async
        body_task.aapply_async = AsyncMock(side_effect=apply_async)
        return body_task.s()

    body.dispatched = dispatched
    return body


@pytest.mark.parametrize("is_async", [False, True])
async def test_header_returns_wait_for_each_other_under_a_stricter_default_isolation(
    make_app, prefix, chord_body, monkeypatch, is_async
):
    monkeypatch.setenv("PGOPTIONS", "-c default_transaction_isolation=serializable")
    app = make_app()
    group_id = str(uuid.uuid4())
    app.backend.set_chord_size(group_id, 1)
    request = Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=chord_body(app))

    with psycopg.connect(POSTGRES_URL) as other_return:
        other_return.execute(f'UPDATE "{prefix}chord" SET expires_at = expires_at')
        if is_async:
            returning = asyncio.ensure_future(app.backend.aon_chord_part_return(request, states.SUCCESS, 1))
        else:
            returning = asyncio.ensure_future(
                asyncio.to_thread(app.backend.on_chord_part_return, request, states.SUCCESS, 1)
            )
        await asyncio.sleep(0.5)
    await returning

    assert chord_body.dispatched == [[1]]
    await app.backend.aclose()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(("claimer_dies", "dispatched"), [(True, [[1]]), (False, [])])
async def test_the_last_header_task_sent_again_waits_for_the_worker_that_claimed_the_body(
    make_app, prefix, chord_body, is_async, claimer_dies, dispatched
):
    app = make_app()
    group_id = str(uuid.uuid4())
    app.backend.set_chord_size(group_id, 1)
    request = Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=chord_body(app))

    with psycopg.connect(POSTGRES_URL, autocommit=True) as claimer:
        claimer.execute(
            f"UPDATE \"{prefix}chord\" SET claim_token = 'claimer', claim_expires_at = now() + %s * interval '1 second'",
            (0.5 if claimer_dies else 60,),
        )
        if is_async:
            returning = asyncio.ensure_future(app.backend.aon_chord_part_return(request, states.SUCCESS, 1))
        else:
            returning = asyncio.ensure_future(
                asyncio.to_thread(app.backend.on_chord_part_return, request, states.SUCCESS, 1)
            )
        await asyncio.sleep(0.2)
        assert chord_body.dispatched == []
        if not claimer_dies:
            claimer.execute(f'UPDATE "{prefix}chord" SET done = true, claim_expires_at = NULL')
        await asyncio.wait_for(returning, 10)

    assert chord_body.dispatched == dispatched
    await app.backend.aclose()


@pytest.mark.parametrize("is_async", [False, True])
async def test_a_body_that_takes_longer_to_send_than_a_claim_lasts_is_sent_once(make_app, monkeypatch, is_async):
    monkeypatch.setattr("celery.backends.postgres.CHORD_CLAIM_EXPIRES", 2)
    monkeypatch.setattr("celery.backends.postgres.CHORD_CLAIM_RENEW_INTERVAL", 0.5)
    app = make_app()
    sent = []

    @app.task(name="test.pg.slow_body")
    def body_task(values):
        return values

    def send_slowly(args=(), _kwargs=None, **_options):
        sent.append(args[0])
        time.sleep(2.7)

    async def asend_slowly(args=(), _kwargs=None, **_options):
        sent.append(args[0])
        await asyncio.sleep(2.7)

    body_task.apply_async = send_slowly
    body_task.aapply_async = asend_slowly
    group_id = str(uuid.uuid4())
    app.backend.set_chord_size(group_id, 1)
    request = Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=body_task.s())

    async def header_task_returns():
        if is_async:
            await app.backend.aon_chord_part_return(request, states.SUCCESS, 1)
        else:
            await asyncio.to_thread(app.backend.on_chord_part_return, request, states.SUCCESS, 1)

    await asyncio.gather(header_task_returns(), header_task_returns())

    assert sent == [[1]]
    await app.backend.aclose()


def test_a_header_task_that_fails_when_it_is_sent_again_keeps_its_result_in_the_chord(make_app, chord_body):
    app = make_app()
    group_id = str(uuid.uuid4())
    app.backend.set_chord_size(group_id, 2)
    body = chord_body(app)
    first, last = (Context(id=str(uuid.uuid4()), group=group_id, group_index=index, chord=body) for index in range(2))

    app.backend.on_chord_part_return(first, states.SUCCESS, "a")
    app.backend.on_chord_part_return(first, states.FAILURE, RuntimeError("too late"))
    app.backend.on_chord_part_return(last, states.SUCCESS, "b")

    assert chord_body.dispatched == [["a", "b"]]


@pytest.mark.asyncio(loop_scope="function")
async def test_chord_runs_body_once_under_concurrent_async_returns(make_app):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.async_body")
    def body_task(values):
        return values

    async def fake_aapply_async(args=(), _kwargs=None, **_options):
        dispatched.append(args[0])

    body_task.aapply_async = fake_aapply_async
    callback = body_task.s()
    header_size = 12

    try:
        await backend.aset_chord_size(group_id, header_size)

        async def finish_part(index):
            req = Context(id=str(uuid.uuid4()), group=group_id, group_index=index, chord=callback)
            await backend.aon_chord_part_return(req, states.SUCCESS, index + 1)

        await asyncio.gather(*(finish_part(i) for i in range(header_size)))

        assert dispatched == [[i + 1 for i in range(header_size)]]
    finally:
        await backend.aclose()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("variant", ["sync", "async"])
@pytest.mark.parametrize("nth_use", range(5), ids=["size", "record and claim", "restore", "extend", "release"])
async def test_chord_body_is_sent_once_when_one_reply_of_the_server_is_lost(
    make_app, monkeypatch, caplog, variant, nth_use
):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []
    uses = itertools.count()

    @app.task(name="test.pg.lossy_body")
    def body_task(values):
        return values

    async def fake_aapply_async(args=(), _kwargs=None, **_options):
        dispatched.append(args[0])

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    body_task.aapply_async = fake_aapply_async

    def lose_reply():
        if next(uses) == nth_use:
            raise psycopg.OperationalError("connection lost")

    @contextlib.contextmanager
    def lossy_connection(pool):
        with pool.connection() as conn:
            yield conn
        lose_reply()

    @contextlib.asynccontextmanager
    async def lossy_async_connection(pool):
        async with pool.connection() as conn:
            yield conn
        lose_reply()

    request = Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=body_task.s())
    token = _store_retry.set((10.0, None))
    try:
        if variant == "sync":
            pool = Mock(connection=partial(lossy_connection, backend._get_sync_pool()))
            monkeypatch.setattr(backend, "_get_sync_pool", lambda: pool)
            backend.set_chord_size(group_id, 1)
            backend.on_chord_part_return(request, states.SUCCESS, 1)
        else:
            pool = Mock(connection=partial(lossy_async_connection, await backend._get_async_pool()))
            monkeypatch.setattr(backend, "_get_async_pool", AsyncMock(return_value=pool))
            await backend.aset_chord_size(group_id, 1)
            await backend.aon_chord_part_return(request, states.SUCCESS, 1)
    finally:
        _store_retry.reset(token)
        monkeypatch.undo()
        await backend.aclose()

    assert dispatched == [[1]]
    assert "lost its dispatch claim" not in caplog.text


def test_chord_redelivery_does_not_double_count_and_duplicate_frozen_sig_counts_twice(make_app):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.dup_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()
    shared_tid = str(uuid.uuid4())

    backend.set_chord_size(group_id, 2)
    req_first = Context(id=shared_tid, group=group_id, group_index=0, chord=callback)
    backend.on_chord_part_return(req_first, states.SUCCESS, "a")
    backend.on_chord_part_return(req_first, states.SUCCESS, "a")
    assert dispatched == []

    req_second = Context(id=shared_tid, group=group_id, group_index=1, chord=callback)
    backend.on_chord_part_return(req_second, states.SUCCESS, "b")
    assert dispatched == [["a", "b"]]


def test_chord_add_to_chord_waits_for_added_task(make_app):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.add_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()

    backend.set_chord_size(group_id, 1)
    backend.add_to_chord(group_id, AsyncResult(str(uuid.uuid4()), app=app))

    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback),
        states.SUCCESS,
        "first",
    )
    assert dispatched == []

    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=1, chord=callback),
        states.SUCCESS,
        "added",
    )
    assert dispatched == [["first", "added"]]


def test_chord_header_failure_fails_callback_without_dispatching(make_app):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    body_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.fail_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s().set(task_id=body_id)

    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback),
        states.FAILURE,
        RuntimeError("header broke"),
    )
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=1, chord=callback),
        states.SUCCESS,
        "ok",
    )

    assert dispatched == []
    assert backend.get_state(body_id) == states.FAILURE
    with pytest.raises(ChordError, match=r"raised RuntimeError\('header broke'\)") as failure:
        AsyncResult(body_id, app=app).get(timeout=5)
    assert isinstance(failure.value.__cause__, RuntimeError)


@pytest.mark.parametrize("applied_twice", [False, True])
def test_chord_reapply_frozen_chord_runs_again(make_app, applied_twice):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.reapply_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()

    def part_return(group_index, value):
        request = Context(id=f"{group_id}-{group_index}", group=group_id, group_index=group_index, chord=callback)
        backend.on_chord_part_return(request, states.SUCCESS, value)

    for run_value in ("run-1", "run-2"):
        backend.apply_chord((group_id, []), callback)
        part_return(0, f"{run_value}-early")
        if applied_twice:
            backend.apply_chord((group_id, []), callback)
        backend.set_chord_size(group_id, 2)
        part_return(1, run_value)

    assert dispatched == [["run-1-early", "run-1"], ["run-2-early", "run-2"]]


def test_cleanup_deletes_expired_rows_and_keeps_fresh_and_permanent(make_app, prefix):
    short_app = make_app(result_expires=0.15, result_failure_expires=60, result_chord_expires=0.15)
    long_app = make_app(result_expires=60)
    permanent_app = make_app(result_expires=0)

    expiring_id = str(uuid.uuid4())
    failure_id = str(uuid.uuid4())
    fresh_id = str(uuid.uuid4())
    permanent_id = str(uuid.uuid4())
    chord_gid = str(uuid.uuid4())

    short_app.backend.mark_as_done(expiring_id, "old")
    short_app.backend.mark_as_failure(failure_id, RuntimeError("keep me"))
    short_app.backend.set_chord_size(chord_gid, 2)
    short_app.backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=chord_gid, group_index=0, chord=None),
        states.SUCCESS,
        1,
    )
    long_app.backend.mark_as_done(fresh_id, "fresh")
    permanent_app.backend.mark_as_done(permanent_id, "forever")

    time.sleep(0.5)

    assert short_app.backend.get_state(expiring_id) == states.PENDING
    assert _table_count(prefix, "result") == 4
    assert _table_count(prefix, "chord") == 1
    assert _table_count(prefix, "chord_part") == 1

    short_app.backend.cleanup()

    assert _table_count(prefix, "result") == 3
    assert _table_count(prefix, "chord") == 0
    assert _table_count(prefix, "chord_part") == 0
    assert long_app.backend.get_result(fresh_id) == "fresh"
    assert permanent_app.backend.get_result(permanent_id) == "forever"
    assert short_app.backend.get_state(failure_id) == states.FAILURE


def test_table_options_unlogged_schema_synchronous_commit_and_concurrent_creation(make_app):
    schema = f"cpg_schema_{uuid.uuid4().hex[:8]}"
    prefix = f"opt_{uuid.uuid4().hex[:8]}_"
    options = {
        "schema": schema,
        "table_prefix": prefix,
        "unlogged": True,
        "synchronous_commit": "off",
    }
    apps = [make_app(transport_options=options) for _ in range(5)]

    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(a.backend.mark_as_done, str(uuid.uuid4()), i) for i, a in enumerate(apps)]
            for future in futures:
                future.result()

        with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
            persistence = conn.execute(
                "SELECT c.relname, c.relpersistence FROM pg_class c"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = %s AND c.relkind = 'r' ORDER BY c.relname",
                (schema,),
            ).fetchall()

        assert persistence == [
            (f"{prefix}chord", "u"),
            (f"{prefix}chord_part", "u"),
            (f"{prefix}result", "u"),
        ]

        with apps[0].backend._get_sync_pool().connection() as pooled:
            setting = pooled.execute("SHOW synchronous_commit").fetchone()[0]
        assert setting == "off"
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_sync_wait_timeout_raises_celery_timeout(make_app):
    app = make_app(transport_options={"polling_interval": 30})
    result = AsyncResult(str(uuid.uuid4()), app=app)

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        result.get(timeout=0.15)
    assert time.monotonic() - started < 2.0


def test_chord_staggered_header_tasks_refresh_sibling_part_expiry(make_app):
    app = make_app(result_chord_expires=1)
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.staggered_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()

    backend.set_chord_size(group_id, 3)
    for idx, val in enumerate(("a", "b", "c")):
        if idx > 0:
            time.sleep(0.6)
        backend.on_chord_part_return(
            Context(id=str(uuid.uuid4()), group=group_id, group_index=idx, chord=callback),
            states.SUCCESS,
            val,
        )

    assert dispatched == [["a", "b", "c"]]


def test_cleanup_keeps_the_parts_of_an_open_chord(make_app, prefix, chord_body):
    app = make_app(result_chord_expires=60)
    group_id = str(uuid.uuid4())
    body = chord_body(app)

    def part_return(group_index):
        request = Context(id=str(uuid.uuid4()), group=group_id, group_index=group_index, chord=body)
        app.backend.on_chord_part_return(request, states.SUCCESS, group_index)

    app.backend.set_chord_size(group_id, 2)
    part_return(0)
    with psycopg.connect(POSTGRES_URL) as conn:
        conn.execute(f"UPDATE \"{prefix}chord_part\" SET expires_at = now() - interval '1 second'")

    app.backend.cleanup()
    part_return(1)

    assert chord_body.dispatched == [[0, 1]]


def test_chord_claim_reads_parts_atomically_before_expiry(make_app, monkeypatch):
    app = make_app(result_chord_expires=1)
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.atomic_read_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()

    orig_restore = backend.restore_group

    def slow_restore(gid, cache=True):
        time.sleep(1.1)
        return orig_restore(gid, cache=cache)

    monkeypatch.setattr(backend, "restore_group", slow_restore)

    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback),
        states.SUCCESS,
        "first",
    )
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=1, chord=callback),
        states.SUCCESS,
        "second",
    )

    assert dispatched == [["first", "second"]]


def test_chord_reapply_after_header_failure_dispatches_with_new_task_ids(make_app):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.reapply_fail_new")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])

    callback1 = body_task.s().set(task_id=str(uuid.uuid4()))
    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback1),
        states.FAILURE,
        RuntimeError("fail run 1"),
    )
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=1, chord=callback1),
        states.SUCCESS,
        "ok1",
    )
    assert dispatched == []

    callback2 = body_task.s().set(task_id=str(uuid.uuid4()))
    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback2),
        states.SUCCESS,
        "run2-a",
    )
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=1, chord=callback2),
        states.SUCCESS,
        "run2-b",
    )

    assert dispatched == [["run2-a", "run2-b"]]


def test_chord_reapply_after_header_failure_does_not_fire_early_with_reused_task_ids(make_app):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    t0 = str(uuid.uuid4())
    t1 = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.reapply_fail_same")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])

    callback1 = body_task.s().set(task_id=str(uuid.uuid4()))
    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(
        Context(id=t0, group=group_id, group_index=0, chord=callback1), states.FAILURE, RuntimeError("boom")
    )
    backend.on_chord_part_return(
        Context(id=t1, group=group_id, group_index=1, chord=callback1), states.SUCCESS, "stale"
    )

    callback2 = body_task.s().set(task_id=str(uuid.uuid4()))
    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(
        Context(id=t0, group=group_id, group_index=0, chord=callback2), states.SUCCESS, "fresh-0"
    )
    assert dispatched == []

    backend.on_chord_part_return(
        Context(id=t1, group=group_id, group_index=1, chord=callback2), states.SUCCESS, "fresh-1"
    )
    assert dispatched == [["fresh-0", "fresh-1"]]


def test_chord_late_redelivery_after_done_inserts_nothing_and_keeps_tombstone_ttl(make_app, prefix):
    app = make_app(result_chord_expires=10)
    backend = app.backend
    group_id = str(uuid.uuid4())
    t0 = str(uuid.uuid4())
    t1 = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.late_done_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()

    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(Context(id=t0, group=group_id, group_index=0, chord=callback), states.SUCCESS, "a")
    backend.on_chord_part_return(Context(id=t1, group=group_id, group_index=1, chord=callback), states.SUCCESS, "b")
    assert dispatched == [["a", "b"]]

    backend.on_chord_part_return(Context(id=t0, group=group_id, group_index=0, chord=callback), states.SUCCESS, "late")

    assert _table_count(prefix, "chord_part") == 0
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        remaining = conn.execute(
            f'SELECT extract(epoch FROM expires_at - now()) FROM "{prefix}chord" WHERE group_id = %s',
            (group_id,),
        ).fetchone()[0]
    assert remaining > 200


def test_chord_set_size_keeps_parts_from_current_run_that_finished_early(make_app):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.early_part_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()

    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback),
        states.SUCCESS,
        "early",
    )
    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=1, chord=callback),
        states.SUCCESS,
        "late",
    )

    assert dispatched == [["early", "late"]]


def test_chord_failed_header_aligns_part_expiry_with_chord_done_ttl(make_app, prefix):
    app = make_app(result_chord_expires=86400)
    backend = app.backend
    group_id = str(uuid.uuid4())

    @app.task(name="test.pg.fail_expiry_body")
    def body_task(values):
        return values

    callback = body_task.s().set(task_id=str(uuid.uuid4()))

    backend.set_chord_size(group_id, 2)
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback),
        states.FAILURE,
        RuntimeError("header failed"),
    )
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=1, chord=callback),
        states.SUCCESS,
        "ok",
    )

    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        chord_exp = conn.execute(
            f'SELECT expires_at FROM "{prefix}chord" WHERE group_id = %s',
            (group_id,),
        ).fetchone()[0]
        part_exps = [
            row[0]
            for row in conn.execute(
                f'SELECT expires_at FROM "{prefix}chord_part" WHERE group_id = %s',
                (group_id,),
            ).fetchall()
        ]
    assert len(part_exps) == 2
    assert all(exp == chord_exp for exp in part_exps)


def test_sync_pool_closes_on_garbage_collection_without_explicit_close(prefix):
    app = Celery("pg-gc-test", backend=POSTGRES_URL)
    app.conf.update(result_backend_transport_options={"table_prefix": prefix, "synchronous_commit": "off"})
    backend = PostgresBackend(app=app, url=POSTGRES_URL)
    with backend._get_sync_pool().connection() as conn:
        pg_pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
    backend_ref = weakref.ref(backend)
    pool_ref = weakref.ref(backend._sync_pool)

    del backend
    del app
    gc.collect()
    gc.collect()

    assert backend_ref() is None
    assert pool_ref() is None
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        active = conn.execute("SELECT count(*) FROM pg_stat_activity WHERE pid = %s", (pg_pid,)).fetchone()[0]
    assert active == 0


def test_async_closed_event_loop_is_not_retained_and_pool_is_released(make_app):
    app = make_app()
    backend = app.backend
    refs = []

    async def first_run():
        await backend.amark_as_done(str(uuid.uuid4()), "v1")
        state = backend._get_async_state()
        refs.append((weakref.ref(asyncio.get_running_loop()), weakref.ref(state._pool)))

    asyncio.run(first_run())
    loop_ref, pool_ref = refs.pop()
    gc.collect()
    gc.collect()

    assert len(backend._async_states) == 0
    assert loop_ref() is None
    assert pool_ref() is None


def test_async_pool_closes_with_a_loop_that_cancels_no_tasks(make_app):
    backend = make_app().backend
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(backend.amark_as_done(str(uuid.uuid4()), "v1"))
        loop.run_until_complete(loop.shutdown_asyncgens())

        assert len(backend._async_states) == 0
        assert not asyncio.all_tasks(loop)
    finally:
        loop.close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")
@pytest.mark.filterwarnings("ignore:This process.*is multi-threaded:DeprecationWarning")
def test_forked_child_uses_fresh_pool_without_breaking_parent_connections(make_app):
    app = make_app(transport_options={"pool_min_size": 1, "pool_max_size": 4, "connect_timeout": 2})
    backend = app.backend
    backend.mark_as_done("before-fork", "ok")

    r_fd, w_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r_fd)
        try:
            assert backend.get_result("before-fork") == "ok"
            pool = backend._get_sync_pool()
            with pool.connection(timeout=2.0), pool.connection(timeout=2.0):
                pass
            backend.mark_as_done("from-child", "child-ok")
            backend.close()
            os.write(w_fd, b"OK")
        except BaseException as exc:
            os.write(w_fd, f"ERR:{type(exc).__name__}:{exc}".encode())
        finally:
            os.close(w_fd)
            os._exit(0)

    os.close(w_fd)
    for i in range(5):
        backend.mark_as_done(f"parent-{i}", i)
        time.sleep(0.01)
    child_status = os.read(r_fd, 4096).decode()
    os.close(r_fd)
    os.waitpid(pid, 0)

    assert child_status == "OK"
    assert backend.get_result("from-child") == "child-ok"
    assert backend.get_result("before-fork") == "ok"


def test_ensure_tables_in_existing_schema_without_database_create_privilege():
    schema = f"cpg_priv_{uuid.uuid4().hex[:8]}"
    role = f"cpg_role_{uuid.uuid4().hex[:8]}"
    parsed = urlsplit(POSTGRES_URL)
    host_port = parsed.hostname or "localhost"
    if parsed.port:
        host_port = f"{host_port}:{parsed.port}"
    role_url = urlunsplit((parsed.scheme, f"{role}:pw@{host_port}", parsed.path, parsed.query, parsed.fragment))

    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        conn.execute(f"CREATE ROLE \"{role}\" LOGIN PASSWORD 'pw'")
        conn.execute(f'CREATE SCHEMA "{schema}" AUTHORIZATION "{role}"')

    app = Celery("pg-priv-test", backend=role_url)
    app.conf.update(result_backend_transport_options={"schema": schema, "table_prefix": "p_"})
    try:
        tid = str(uuid.uuid4())
        app.backend.mark_as_done(tid, "created")
        assert app.backend.get_result(tid) == "created"
    finally:
        app.backend.close()
        with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')


@pytest.mark.asyncio(loop_scope="function")
async def test_aclose_during_pool_open_does_not_leak_async_pool(make_app, monkeypatch):
    app = make_app()
    backend = app.backend
    opened_pools = []
    started = asyncio.Event()
    proceed = asyncio.Event()
    orig_open = AsyncConnectionPool.open

    async def slow_open(self, *args, **kwargs):
        opened_pools.append(self)
        started.set()
        await proceed.wait()
        return await orig_open(self, *args, **kwargs)

    monkeypatch.setattr(AsyncConnectionPool, "open", slow_open)

    get_task = asyncio.create_task(backend.aget(backend.get_key_for_task(str(uuid.uuid4()))))
    await started.wait()
    close_task = asyncio.create_task(backend.aclose())
    await asyncio.sleep(0.02)
    proceed.set()

    with pytest.raises(PoolClosed):
        await get_task
    await close_task

    assert len(backend._async_states) == 0
    assert len(opened_pools) == 1
    assert opened_pools[0].closed is True


@pytest.mark.asyncio(loop_scope="function")
async def test_await_for_switches_to_polling_when_listener_drops(make_app, monkeypatch):
    app = make_app(transport_options={"polling_interval": 10.0})
    writer_app = make_app()
    backend = app.backend
    tid = str(uuid.uuid4())

    try:
        wait_task = asyncio.create_task(backend.await_for(tid, timeout=3.0, interval=0.05))
        deadline = time.monotonic() + 2.0
        while not backend._get_async_state().listening and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert backend._get_async_state().listening is True

        async def fail_reconnect(*_args, **_kwargs):
            raise psycopg.OperationalError("listener cannot reconnect")

        monkeypatch.setattr(psycopg.AsyncConnection, "connect", fail_reconnect)
        with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE pid <> pg_backend_pid() AND query LIKE %s",
                (f"LISTEN%{backend.result_channel}%",),
            )

        await asyncio.sleep(0.05)
        started = time.monotonic()
        writer_app.backend.mark_as_done(tid, "polled-ok")
        meta = await wait_task
        elapsed = time.monotonic() - started

        assert meta["result"] == "polled-ok"
        assert elapsed < 1.0
    finally:
        await backend.aclose()


@pytest.mark.asyncio(loop_scope="function")
async def test_await_for_aborts_when_aclose_called_without_reopening_pool(make_app):
    app = make_app(transport_options={"polling_interval": 10.0})
    backend = app.backend
    tid = str(uuid.uuid4())

    wait_task = asyncio.create_task(backend.await_for(tid, timeout=5.0, interval=0.05))
    deadline = time.monotonic() + 2.0
    while not backend._get_async_state().listening and time.monotonic() < deadline:
        await asyncio.sleep(0.01)

    started = time.monotonic()
    await backend.aclose()
    with pytest.raises(PoolClosed):
        await wait_task
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert len(backend._async_states) == 0


def test_uuid_task_and_group_ids_work_across_store_wait_and_chord(make_app):
    app = make_app()
    backend = app.backend
    tid = uuid.uuid4()
    gid = uuid.uuid4()
    dispatched = []

    @app.task(name="test.pg.uuid_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()

    backend.store_result(tid, "uuid-val", states.SUCCESS)
    assert backend.get_result(tid) == "uuid-val"
    assert backend.wait_for(tid, timeout=2)["result"] == "uuid-val"
    assert dict(backend.get_many([tid], timeout=2))[str(tid)]["result"] == "uuid-val"

    backend.set_chord_size(gid, 1)
    backend.on_chord_part_return(
        Context(id=tid, group=gid, group_index=0, chord=callback),
        states.SUCCESS,
        "uuid-part",
    )
    assert dispatched == [["uuid-part"]]


@pytest.mark.asyncio(loop_scope="function")
async def test_get_many_and_aget_many_respect_max_iterations_and_wait_between_polls(make_app):
    app = make_app(transport_options={"polling_interval": 0.12})
    backend = app.backend
    tid_sync = str(uuid.uuid4())
    tid_async = str(uuid.uuid4())

    sync_intervals = []
    started = time.monotonic()
    sync_results = list(
        backend.get_many(
            [tid_sync],
            timeout=5,
            interval=0.12,
            max_iterations=2,
            on_interval=lambda: sync_intervals.append(time.monotonic() - started),
        )
    )
    sync_elapsed = time.monotonic() - started

    assert sync_results == []
    assert len(sync_intervals) == 2
    assert sync_elapsed >= 0.1

    try:
        async_intervals = []
        started_a = time.monotonic()
        async_results = await backend.aget_many(
            [tid_async],
            timeout=5,
            interval=0.12,
            max_iterations=2,
            on_interval=lambda: async_intervals.append(time.monotonic() - started_a),
        )
        async_elapsed = time.monotonic() - started_a

        assert async_results == []
        assert len(async_intervals) == 2
        assert async_elapsed >= 0.1
    finally:
        await backend.aclose()


@pytest.mark.asyncio(loop_scope="function")
async def test_wait_for_and_await_for_do_not_duplicate_initial_callbacks(make_app):
    app = make_app(transport_options={"polling_interval": 5.0})
    writer_app = make_app()
    backend = app.backend

    sync_tid = str(uuid.uuid4())
    sync_messages = []
    sync_intervals = []

    def write_sync():
        time.sleep(0.15)
        writer_app.backend.mark_as_done(sync_tid, "sync-done")

    worker = threading.Thread(target=write_sync)
    worker.start()
    backend.wait_for(
        sync_tid,
        timeout=5,
        on_message=lambda meta: sync_messages.append(meta["status"]),
        on_interval=lambda: sync_intervals.append(1),
    )
    worker.join()

    assert sync_messages == [states.PENDING, states.SUCCESS]
    assert len(sync_intervals) == 1

    async_tid = str(uuid.uuid4())
    async_messages = []
    async_intervals = []

    async def write_async():
        await asyncio.sleep(0.15)
        await writer_app.backend.amark_as_done(async_tid, "async-done")

    try:
        writer = asyncio.create_task(write_async())
        await backend.await_for(
            async_tid,
            timeout=5,
            on_message=lambda meta: async_messages.append(meta["status"]),
            on_interval=lambda: async_intervals.append(1),
        )
        await writer

        assert async_messages == [states.PENDING, states.SUCCESS]
        assert len(async_intervals) == 1
    finally:
        await backend.aclose()
        await writer_app.backend.aclose()


@pytest.mark.asyncio(loop_scope="function")
async def test_expire_and_set_accept_timedelta_and_non_positive_expire_deletes(make_app, prefix):
    app = make_app(result_expires=60)
    backend = app.backend
    key_sync = backend.get_key_for_task(str(uuid.uuid4()))
    key_async = backend.get_key_for_task(str(uuid.uuid4()))
    key_perm = backend.get_key_for_task(str(uuid.uuid4()))

    try:
        backend.set(key_sync, b"v1", expires=timedelta(seconds=30))
        assert backend.get(key_sync) == b"v1"

        backend.expire(key_sync, timedelta(seconds=30))
        assert backend.get(key_sync) == b"v1"

        backend.expire(key_sync, -5)
        assert backend.get(key_sync) is None

        backend.set(key_sync, b"v2")
        backend.expire(key_sync, 0)
        assert backend.get(key_sync) is None

        await backend.aset(key_async, b"av1", expires=timedelta(seconds=30))
        await backend.aexpire(key_async, timedelta(seconds=30))
        assert await backend.aget(key_async) == b"av1"

        await backend.aexpire(key_async, timedelta(seconds=-1))
        assert await backend.aget(key_async) is None

        backend.set(key_perm, b"forever", expires=timedelta(0))
        with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
            exp_at = conn.execute(
                f'SELECT expires_at FROM "{prefix}result" WHERE key = %s',
                (key_perm.decode(),),
            ).fetchone()[0]
        assert exp_at is None
    finally:
        await backend.aclose()


def test_add_to_chord_resets_expired_done_chord_row(make_app, prefix):
    app = make_app(result_chord_expires=60)
    backend = app.backend
    group_id = str(uuid.uuid4())

    backend.set_chord_size(group_id, 1)
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        conn.execute(
            f'UPDATE "{prefix}chord"'
            " SET done = true, size = 1, claim_token = 'old', claim_expires_at = now(),"
            "  expires_at = now() - interval '10 seconds'"
            " WHERE group_id = %s",
            (group_id,),
        )

    backend.add_to_chord(group_id, AsyncResult(str(uuid.uuid4()), app=app))

    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        size, total_diff, claim_token, claim_expires_at, done, unexpired = conn.execute(
            f"SELECT size, total_diff, claim_token, claim_expires_at, done, expires_at > now()"
            f' FROM "{prefix}chord" WHERE group_id = %s',
            (group_id,),
        ).fetchone()
    assert size is None
    assert total_diff == 1
    assert claim_token is None
    assert claim_expires_at is None
    assert done is False
    assert unexpired is True


def test_a_task_is_added_to_a_chord_once_when_the_reply_is_lost(make_app, prefix, monkeypatch):
    backend = make_app().backend
    group_id = str(uuid.uuid4())
    backend.set_chord_size(group_id, 1)
    pool = backend._get_sync_pool()
    lost_replies = [psycopg.OperationalError("connection lost")]

    @contextlib.contextmanager
    def lossy_connection():
        with pool.connection() as conn:
            yield conn
        if lost_replies:
            raise lost_replies.pop()

    monkeypatch.setattr(backend, "_get_sync_pool", lambda: Mock(connection=lossy_connection))
    token = _store_retry.set((10.0, None))
    try:
        backend.add_to_chord(group_id, None)
    finally:
        _store_retry.reset(token)
        monkeypatch.undo()

    assert lost_replies == []
    with psycopg.connect(POSTGRES_URL) as conn:
        assert conn.execute(f'SELECT total_diff FROM "{prefix}chord"').fetchall() == [(1,)]


@pytest.mark.asyncio(loop_scope="function")
async def test_aon_chord_part_return_failure_does_not_block_event_loop(make_app, monkeypatch):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    body_id = str(uuid.uuid4())

    @app.task(name="test.pg.async_fail_nonblock")
    def body_task(values):
        return values

    callback = body_task.s().set(task_id=body_id)

    orig_chord_error = backend.chord_error_from_stack

    def slow_chord_error(cb, exc=None):
        time.sleep(0.15)
        return orig_chord_error(cb, exc=exc)

    monkeypatch.setattr(backend, "chord_error_from_stack", slow_chord_error)

    ticks = 0
    stop = False

    async def ticker():
        nonlocal ticks
        while not stop:
            ticks += 1
            await asyncio.sleep(0.01)

    try:
        await backend.aset_chord_size(group_id, 1)
        tick_task = asyncio.create_task(ticker())
        await backend.aon_chord_part_return(
            Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback),
            states.FAILURE,
            RuntimeError("async header broke"),
        )
        stop = True
        await tick_task

        assert ticks >= 5
        assert await backend.aget_task_meta(body_id, cache=False) is not None
        assert (await backend.aget_task_meta(body_id, cache=False))["status"] == states.FAILURE
    finally:
        await backend.aclose()


@pytest.mark.asyncio(loop_scope="function")
async def test_chord_cancelled_before_dispatch_runs_when_the_header_task_comes_back(make_app, prefix):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []

    @app.task(name="test.pg.cancelled_body")
    def body_task(values):
        return values

    async def cancelled(args=(), _kwargs=None, **_options):
        raise asyncio.CancelledError

    async def delivered(args=(), _kwargs=None, **_options):
        dispatched.append(args[0])

    task_id = str(uuid.uuid4())
    try:
        await backend.aset_chord_size(group_id, 1)
        body_task.aapply_async = cancelled
        with pytest.raises(asyncio.CancelledError):
            await backend.aon_chord_part_return(
                Context(id=task_id, group=group_id, group_index=0, chord=body_task.s()), states.SUCCESS, "a"
            )
        body_task.aapply_async = delivered
        await backend.aon_chord_part_return(
            Context(id=task_id, group=group_id, group_index=0, chord=body_task.s()), states.SUCCESS, "a"
        )

        assert dispatched == [["a"]]
    finally:
        await backend.aclose()


def test_chord_stalled_worker_does_not_take_over_the_next_run_of_a_reused_group(make_app, prefix, monkeypatch):
    app = make_app()
    backend = app.backend
    group_id = str(uuid.uuid4())
    dispatched = []
    claimed, resume = threading.Event(), threading.Event()
    restore = GroupResult.restore

    def stall_in_worker_a(*args, **kwargs):
        if threading.current_thread().name == "worker-a":
            claimed.set()
            resume.wait(5)
        return restore(*args, **kwargs)

    monkeypatch.setattr(GroupResult, "restore", staticmethod(stall_in_worker_a))

    @app.task(name="test.pg.stalled_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: dispatched.append(args[0])
    callback = body_task.s()
    first_part = Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback)

    backend.set_chord_size(group_id, 1)
    worker_a = threading.Thread(
        target=backend.on_chord_part_return, args=(first_part, states.SUCCESS, "run-1"), name="worker-a"
    )
    worker_a.start()
    assert claimed.wait(5)
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        conn.execute(
            f"UPDATE \"{prefix}chord\" SET claim_expires_at = now() - interval '1 second' WHERE group_id = %s",
            (group_id,),
        )
    backend.on_chord_part_return(first_part, states.SUCCESS, "run-1")
    backend.set_chord_size(group_id, 1)
    resume.set()
    worker_a.join(5)
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=callback), states.SUCCESS, "run-2"
    )

    assert dispatched == [["run-1"], ["run-2"]]


def test_chord_part_keeps_a_complex_header_alive_with_permanent_results(make_app, prefix):
    app = make_app(result_expires=None, result_chord_expires=60)
    backend = app.backend
    group_id = str(uuid.uuid4())
    t0, t1, t2 = (str(uuid.uuid4()) for _ in range(3))
    inner = GroupResult(str(uuid.uuid4()), [AsyncResult(t0, app=app), AsyncResult(t1, app=app)], app=app)

    @app.task(name="test.pg.complex_body")
    def body_task(values):
        return values

    backend.apply_chord((group_id, [inner, AsyncResult(t2, app=app)]), body_task.s())
    backend.set_chord_size(group_id, 3)
    group_key = backend.get_key_for_group(group_id).decode()
    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        conn.execute(
            f"UPDATE \"{prefix}result\" SET expires_at = now() + interval '1 second' WHERE key = %s", (group_key,)
        )

    backend.on_chord_part_return(
        Context(id=t2, group=group_id, group_index=1, chord=body_task.s()), states.SUCCESS, "c"
    )

    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        remaining = conn.execute(
            f'SELECT extract(epoch FROM expires_at - now()) FROM "{prefix}result" WHERE key = %s', (group_key,)
        ).fetchone()[0]
    assert remaining > 50


def test_add_to_chord_keeps_the_expiry_of_a_finished_chord(make_app, prefix):
    app = make_app(result_chord_expires=10)
    backend = app.backend
    group_id = str(uuid.uuid4())

    @app.task(name="test.pg.add_after_done_body")
    def body_task(values):
        return values

    body_task.apply_async = lambda args=(), _kwargs=None, **_options: None
    backend.set_chord_size(group_id, 1)
    backend.on_chord_part_return(
        Context(id=str(uuid.uuid4()), group=group_id, group_index=0, chord=body_task.s()), states.SUCCESS, "a"
    )

    backend.add_to_chord(group_id, AsyncResult(str(uuid.uuid4()), app=app))

    with psycopg.connect(POSTGRES_URL, autocommit=True) as conn:
        remaining = conn.execute(
            f'SELECT extract(epoch FROM expires_at - now()) FROM "{prefix}chord" WHERE group_id = %s', (group_id,)
        ).fetchone()[0]
    assert remaining > 200
