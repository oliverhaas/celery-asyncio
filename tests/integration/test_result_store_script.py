"""Checks the result store script on a real Valkey or Redis, which the unit tests only emulate."""

import asyncio
import logging
import time

import pytest

from celery import states, uuid
from celery.backends.valkey_redis import RedisBackend
from celery.exceptions import TimeoutError
from celery.result import AsyncResult
from celery.worker.control import UNSTARTED_STATES
from kombu.transport._valkey_redis_compat import get_all_channel_errors


@pytest.fixture
def backend(app):
    if not isinstance(app.backend, RedisBackend):
        pytest.skip("the store script is the Valkey and Redis backend's")
    return app.backend


@pytest.fixture
def task_ids(backend):
    task_ids = [uuid(), uuid(), uuid()]
    yield task_ids
    for task_id in task_ids:
        backend.delete(backend.get_key_for_task(task_id))


class test_store_result_script:
    def test_a_write_retried_after_it_landed_is_not_logged_as_dropped(self, backend, task_ids, caplog):
        task_id = task_ids[0]
        script = backend._store_result_script
        replies = []

        def reply_lost_once(**kwargs):
            replies.append(script(**kwargs))
            if len(replies) == 1:
                raise backend.connection_errors[0]("reply lost")
            return replies[-1]

        backend.__dict__["_store_result_script"] = reply_lost_once
        with caplog.at_level(logging.ERROR, logger="celery.backends.valkey_redis"):
            backend.store_result(task_id, 1, states.SUCCESS)
            assert "Dropped duplicate result write" not in caplog.text
            backend.store_result(task_id, 2, states.SUCCESS)

        assert replies == [[None], [None], [b"SUCCESS"]]
        assert "Dropped duplicate result write" in caplog.text
        assert backend.get_result(task_id) == 1

    def test_every_asyncio_run_in_a_thread_stores_and_reads(self, backend, task_ids):
        async def store_and_read(task_id):
            await backend.astore_result(task_id, 1, states.SUCCESS)
            return await AsyncResult(task_id, backend=backend).aget(timeout=5)

        assert [asyncio.run(store_and_read(task_id)) for task_id in task_ids] == [1, 1, 1]

    async def test_a_key_of_another_type_fails_only_its_own_write(self, backend, task_ids):
        wrong, right, _ = task_ids
        backend.client.rpush(backend.get_key_for_task(wrong), "x")

        failed, stored = await asyncio.gather(
            backend.astore_result(wrong, 1, states.SUCCESS),
            backend.astore_result(right, 2, states.SUCCESS),
            return_exceptions=True,
        )
        await backend.async_client.aclose(close_connection_pool=True)

        assert isinstance(failed, get_all_channel_errors())
        assert "WRONGTYPE" in str(failed)
        assert stored == 2
        assert backend.get_result(right) == 2
        with pytest.raises(get_all_channel_errors(), match="WRONGTYPE"):
            backend.store_result(wrong, 1, states.SUCCESS)

    async def test_a_revoke_limited_to_unstarted_states_leaves_a_started_task(self, backend, task_ids):
        started, unstarted, done = task_ids
        backend.store_result(started, None, states.STARTED)
        backend.store_result(unstarted, None, states.RECEIVED)

        await asyncio.gather(
            backend.amark_as_revoked(started, "revoked", overwrite_only=UNSTARTED_STATES),
            backend.amark_as_revoked(unstarted, "revoked", overwrite_only=UNSTARTED_STATES),
            backend.astore_result(done, 1, states.SUCCESS),
        )
        await backend.async_client.aclose(close_connection_pool=True)

        assert backend.get_state(started) == states.STARTED
        assert backend.get_state(unstarted) == states.REVOKED
        assert backend.get_result(done) == 1

    @pytest.mark.parametrize("serializer", ["json", "pickle"])
    async def test_a_stored_result_is_published_for_clients_of_classic_celery(self, backend, task_ids, serializer):
        b = type(backend)(app=backend.app, url=backend.url, serializer=serializer)
        keys = [b.get_key_for_task(task_id) for task_id in task_ids[:2]]
        published = {}
        with b.client.pubsub(ignore_subscribe_messages=True) as listener:
            listener.subscribe(*keys)
            b.store_result(task_ids[0], 1, states.SUCCESS)
            await b.astore_result(task_ids[1], 2, states.SUCCESS)
            await b.async_client.aclose(close_connection_pool=True)
            deadline = time.monotonic() + 10
            while len(published) < len(keys) and time.monotonic() < deadline:
                message = listener.get_message(timeout=1)
                if message:
                    published[message["channel"]] = message["data"]

        assert published == {key: b.get(key) for key in keys}


def test_the_dispatch_of_a_chord_waits_for_the_claim_of_a_dead_worker(backend):
    group_id = uuid()
    claim, size = keys = [backend.get_key_for_group(group_id, suffix) for suffix in (".c", ".s")]
    backend.set_chord_size(group_id, 1)
    backend.client.set(claim, "dead worker", px=200)
    try:
        assert backend._take_chord_claim(lambda: backend._chord_claim_extend_script(keys=keys, args=["own", 5]))
        assert backend.client.get(claim) == b"own"
        backend.delete(size)
        assert not backend._take_chord_claim(lambda: backend._chord_claim_extend_script(keys=keys, args=["late", 5]))
    finally:
        backend.client.delete(*keys)


def test_a_wait_with_a_timeout_leaves_the_timeout_of_the_connection(backend):
    with pytest.raises(TimeoutError):
        AsyncResult(uuid(), backend=backend).get(timeout=0.05)

    pool = backend.client.connection_pool
    connection = pool.get_connection()
    try:
        assert connection._sock.gettimeout() == backend.app.conf.redis_socket_timeout
    finally:
        pool.release(connection)
