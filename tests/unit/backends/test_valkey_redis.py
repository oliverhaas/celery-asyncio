import asyncio
import inspect
import itertools
import json
import logging
import random
import socket
import ssl
import threading
import time
import types
from contextlib import contextmanager
from datetime import timedelta
from pickle import dumps, loads
from unittest.mock import ANY, AsyncMock, Mock, call, patch
from uuid import UUID

import pytest
from kombu.utils.encoding import ensure_bytes

try:
    from redis import CredentialProvider, exceptions
except ImportError:
    exceptions = None
    CredentialProvider = None

from celery import signature, states, uuid
from celery.backends import valkey_redis
from celery.backends.base import COMPRESSED_PAYLOAD_MAGIC, _store_retry
from celery.canvas import Signature
from celery.exceptions import (
    BackendStoreError,
    ChordError,
    ImproperlyConfigured,
    TaskRevokedError,
    TimeoutError,
)
from celery.result import AsyncResult, GroupResult
from celery.utils.collections import AttributeDict
from celery.worker import background, control
from celery.worker import state as worker_state
from celery.worker.control import UNSTARTED_STATES
from tests.unit import conftest


class ConnectionError(Exception):
    pass


class Connection:
    connected = True

    def disconnect(self):
        self.connected = False


class Pipeline:
    def __init__(self, client):
        self.client = client
        self.steps = []

    def __getattr__(self, attr):
        def add_step(*args, **kwargs):
            self.steps.append((getattr(self.client, attr), args, kwargs))
            return self

        return add_step

    def __enter__(self):
        return self

    def __exit__(self, type, value, traceback):
        pass

    def execute(self, raise_on_error=True):
        return [step(*a, **kw) for step, a, kw in self.steps]


class Redis(conftest.MockCallbacks):
    Connection = Connection
    Pipeline = Pipeline

    def __init__(self, host=None, port=None, db=None, password=None, **kw):
        self.host = host
        self.port = port
        self.db = db
        self.password = password
        self.keyspace = {}
        self.expiry = {}
        self.connection = self.Connection()

    def get(self, key):
        return self.keyspace.get(key)

    def mget(self, keys):
        return [self.get(key) for key in keys]

    def publish(self, channel, message):
        return 0

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keyspace:
            return None
        self.keyspace[key] = value
        if ex:
            self.expiry[key] = ex
        return True

    def expire(self, key, expires):
        self.expiry[key] = expires
        return expires

    def delete(self, key):
        return bool(self.keyspace.pop(key, None))

    def register_script(self, script):
        from celery.backends.valkey_redis import RedisBackend

        if script == RedisBackend._CHORD_CLAIM_EXTEND_LUA:
            return self.extend_chord_claim
        if script == RedisBackend._CHORD_RELEASE_LUA:
            return self.release_chord_claim
        if script == RedisBackend._CHORD_RESET_LUA:
            return self.reset_finished_chord
        if script == RedisBackend._CHORD_ADD_LUA:
            return self.count_added_task

        # The other script the backend registers on this client stores results:
        # for each key, SET unless the status stored there is one of the
        # states that write protects, which it returns instead.
        def store_results(keys, args):
            won = []
            args = list(args)
            for key in keys:
                payload, expires, count, *args = args
                only = count < 0
                listed, args = args[: abs(count)], args[abs(count) :]
                # Off the keyspace, not self.get(): the script runs on the
                # server, and a test counting the client's GETs must not see it.
                stored = self.keyspace.get(key)
                status = None
                if stored is not None and stored != payload:
                    try:
                        status = json.loads(stored)["status"]
                    except (ValueError, TypeError, KeyError):  # fmt: skip
                        status = None
                if status is not None and (status in listed) != only:
                    won.append(status.encode())
                    continue
                self.set(key, payload, ex=expires or None)
                won.append(None)
            return won

        return store_results

    def extend_chord_claim(self, keys, args):
        claim_key, size_key = keys
        token, expires = args
        owner = self.keyspace.get(claim_key)
        if owner == token:
            self.expiry[claim_key] = expires
            return 1
        if owner == "done" or size_key not in self.keyspace:
            return 0
        if owner is not None:
            return -1
        self.keyspace[claim_key] = token
        self.expiry[claim_key] = expires
        return 1

    def reset_finished_chord(self, keys):
        if keys[0] in self.keyspace:
            return int(keys[1] not in self.keyspace)
        for key in keys:
            self.keyspace.pop(key, None)
        return 1

    def count_added_task(self, keys, args):
        added_key, call_key = keys
        if self.set(call_key, 1, nx=True, ex=args[0]):
            self.keyspace[added_key] = self.keyspace.get(added_key, 0) + 1

    def release_chord_claim(self, keys, args):
        claim_key, *chord_keys = keys
        token, done_expires = args
        owner = self.keyspace.get(claim_key)
        if owner == "done":
            return 1
        if owner != token:
            return 0
        if not chord_keys:
            del self.keyspace[claim_key]
            return 1
        for key in chord_keys:
            self.keyspace.pop(key, None)
        self.keyspace[claim_key] = "done"
        self.expiry[claim_key] = done_expires
        return 1

    def pipeline(self, transaction=True):
        return self.Pipeline(self)

    def _get_unsorted_list(self, key):
        # We simply store the values in append (rpush) order
        return self.keyspace.setdefault(key, [])

    def rpush(self, key, value):
        self._get_unsorted_list(key).append(value)

    def lrange(self, key, start, stop):
        return self._get_unsorted_list(key)[start:stop]

    def llen(self, key):
        return len(self._get_unsorted_list(key))

    def _get_sorted_set(self, key):
        # We store 2-tuples of (score, value) and sort after each append (zadd)
        return self.keyspace.setdefault(key, [])

    def zadd(self, key, mapping):
        # Store elements as 2-tuples with the score first so we can sort it
        # once the new items have been inserted
        fake_sorted_set = self._get_sorted_set(key)
        fake_sorted_set.extend((score, value) for value, score in mapping.items())
        fake_sorted_set.sort()

    def zrange(self, key, start, stop):
        # `stop` is inclusive in Redis so we use `stop + 1` unless that would
        # cause us to move from negative (right-most) indices to positive
        stop = stop + 1 if stop != -1 else None
        return [e[1] for e in self._get_sorted_set(key)[start:stop]]

    def zrangebyscore(self, key, min_, max_):
        return [
            e[1]
            for e in self._get_sorted_set(key)
            if (min_ == "-inf" or e[0] >= min_) and (max_ == "+inf" or e[1] <= max_)
        ]

    def zcount(self, key, min_, max_):
        return len(self.zrangebyscore(key, min_, max_))

    def _get_hash(self, key):
        return self.keyspace.setdefault(key, {})

    def hset(self, key, field, value):
        h = self._get_hash(key)
        is_new = field not in h
        h[field] = value
        return int(is_new)

    def hlen(self, key):
        return len(self._get_hash(key))

    def hvals(self, key):
        return list(self._get_hash(key).values())

    def hgetall(self, key):
        return dict(self._get_hash(key))

    def hdel(self, key, *fields):
        h = self._get_hash(key)
        return sum(1 for f in fields if h.pop(f, None) is not None)


class Sentinel(conftest.MockCallbacks):
    def __init__(self, sentinels, min_other_sentinels=0, sentinel_kwargs=None, **connection_kwargs):
        self.sentinel_kwargs = sentinel_kwargs
        self.sentinels = [Redis(hostname, port, **self.sentinel_kwargs) for hostname, port in sentinels]
        self.min_other_sentinels = min_other_sentinels
        self.connection_kwargs = connection_kwargs

    def master_for(self, service_name, redis_class, **kwargs):
        self.master_for_kwargs = kwargs
        return random.choice(self.sentinels)


class redis:
    StrictRedis = Redis

    class ConnectionPool:
        connection_class = Connection

        def __init__(self, **kwargs):
            pass

    class UnixDomainSocketConnection:
        def __init__(self, **kwargs):
            pass


class sentinel:
    Sentinel = Sentinel


class basetest_RedisBackend:
    def get_backend(self):
        from celery.backends.valkey_redis import RedisBackend

        class _RedisBackend(RedisBackend):
            redis = redis

        return _RedisBackend

    def get_E_LOST(self):
        from celery.backends.valkey_redis import E_LOST

        return E_LOST

    def create_task(self, i, group_id="group_id"):
        tid = uuid()
        task = Mock(name=f"task-{tid}")
        task.name = "foobarbaz"
        self.app.tasks["foobarbaz"] = task
        task.request.chord = signature(task)
        task.request.id = tid
        self.b.set_chord_size(group_id, 10)
        task.request.group = group_id
        task.request.group_index = i
        return task

    @contextmanager
    def chord_context(self, size=1):
        with patch("celery.backends.valkey_redis.maybe_signature") as ms:
            request = Mock(name="request")
            request.id = "id1"
            group_id = "gid1"
            request.group = group_id
            request.group_index = None
            tasks = [self.create_task(i, group_id=request.group) for i in range(size)]
            callback = ms.return_value = Signature("add")
            callback.id = "id1"
            self.b.set_chord_size(group_id, size)
            callback.delay = Mock(name="callback.delay")
            yield tasks, request, callback

    def assert_chord_cleaned_up(self, group_id):
        keyspace = self.b.client.keyspace
        for suffix in (".j", ".t", ".s"):
            assert self.b.get_key_for_group(group_id, suffix) not in keyspace
        assert keyspace[self.b.get_key_for_group(group_id, ".c")] == "done"

    def setup_method(self):
        self.Backend = self.get_backend()
        self.E_LOST = self.get_E_LOST()
        self.b = self.Backend(app=self.app)


if CredentialProvider is not None:

    class MyCredentialProvider(CredentialProvider):
        pass
else:
    MyCredentialProvider = None


class NonCredentialProvider:
    pass


class test_RedisBackend(basetest_RedisBackend):
    def test_a_compressed_result_survives_a_round_trip(self):
        self.app.conf.result_compression = "gzip"
        b = self.Backend(app=self.app)
        task_id = uuid()

        b.mark_as_done(task_id, 42)

        assert b.get(b.get_key_for_task(task_id)).startswith(COMPRESSED_PAYLOAD_MAGIC)
        assert b.get_result(task_id) == 42

    def test_decode_responses_in_the_url_stores_results_uncompressed(self):
        self.app.conf.result_compression = "gzip"
        with pytest.warns(UserWarning, match="decode_responses"):
            b = self.Backend(app=self.app, url="redis://localhost/10?decode_responses=true")
        task_id = uuid()

        b.mark_as_done(task_id, 42)

        assert not ensure_bytes(b.get(b.get_key_for_task(task_id))).startswith(COMPRESSED_PAYLOAD_MAGIC)
        assert b.get_result(task_id) == 42

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_reduce(self):
        pytest.importorskip("redis")

        from celery.backends.valkey_redis import RedisBackend

        x = RedisBackend(app=self.app)
        assert loads(dumps(x))

    def test_no_redis(self):
        with patch("celery.backends.valkey_redis.resolve_lib", side_effect=ImportError):
            self.Backend.redis = None
            with pytest.raises(ImproperlyConfigured):
                self.Backend(app=self.app)

    def test_on_task_call_returns_a_mapping(self):
        assert self.b.on_task_call(Mock(name="producer"), uuid()) == {}

    def test_username_password_from_redis_conf(self):
        self.app.conf.redis_password = "password"
        x = self.Backend(app=self.app)

        assert x.connparams
        assert "username" not in x.connparams
        assert x.connparams["password"] == "password"
        self.app.conf.redis_username = "username"
        x = self.Backend(app=self.app)

        assert x.connparams
        assert x.connparams["username"] == "username"
        assert x.connparams["password"] == "password"

    def test_credential_provider_from_redis_conf(self):
        pytest.importorskip("redis")
        self.app.conf.redis_backend_credential_provider = "redis.CredentialProvider"
        x = self.Backend(app=self.app)

        assert x.connparams
        assert "credential_provider" in x.connparams
        assert "username" not in x.connparams
        assert "password" not in x.connparams

        # with local credential provider
        self.app.conf.redis_backend_credential_provider = MyCredentialProvider()
        x = self.Backend(app=self.app)
        assert x.connparams
        assert "credential_provider" in x.connparams
        assert "username" not in x.connparams
        assert "password" not in x.connparams

        # raise ImportError
        self.app.conf.redis_backend_credential_provider = "not_exist.CredentialProvider"
        with pytest.raises(ImportError):
            self.Backend(app=self.app)

        # raise value Error
        self.app.conf.redis_backend_credential_provider = NonCredentialProvider()
        with pytest.raises(ValueError):
            self.Backend(app=self.app)

    @pytest.mark.parametrize("library", ["redis", "valkey"])
    def test_valkey_py_takes_a_credential_provider_of_either_library(self, library):
        pytest.importorskip("valkey")
        provider = pytest.importorskip(library).UsernamePasswordCredentialProvider("user", "secret")
        self.app.conf.redis_backend_credential_provider = provider
        self.app.conf.result_backend = "valkey://localhost/1"

        connection = self.app._get_backend().client.connection_pool.make_connection()

        assert connection.credential_provider is provider

    def test_url(self):
        self.app.conf.redis_socket_timeout = 30.0
        self.app.conf.redis_socket_connect_timeout = 100.0
        x = self.Backend(
            "redis://:bosco@vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["password"] == "bosco"
        assert x.connparams["socket_timeout"] == 30.0
        assert x.connparams["socket_connect_timeout"] == 100.0
        assert "username" not in x.connparams

        x = self.Backend(
            "redis://username:bosco@vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["username"] == "username"
        assert x.connparams["password"] == "bosco"
        assert x.connparams["socket_timeout"] == 30.0
        assert x.connparams["socket_connect_timeout"] == 100.0

    def test_url_with_credential_provider(self):
        pytest.importorskip("redis")
        self.app.conf.redis_socket_timeout = 30.0
        self.app.conf.redis_socket_connect_timeout = 100.0
        x = self.Backend(
            "redis://:bosco@vandelay.com:123/1?credential_provider=redis.CredentialProvider",
            app=self.app,
        )

        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["socket_timeout"] == 30.0
        assert x.connparams["socket_connect_timeout"] == 100.0
        assert isinstance(x.connparams["credential_provider"], CredentialProvider)
        assert "username" not in x.connparams
        assert "password" not in x.connparams

        # without username and password
        x = self.Backend(
            "redis://@vandelay.com:123/1?credential_provider=redis.UsernamePasswordCredentialProvider",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert isinstance(x.connparams["credential_provider"], CredentialProvider)

        # raise importError
        with pytest.raises(ImportError):
            self.Backend(
                "redis://@vandelay.com:123/1?credential_provider=not_exist.CredentialProvider",
                app=self.app,
            )

        # raise valueError
        with pytest.raises(ValueError):
            # some non-credential provider class
            # not ideal but serve purpose
            self.Backend(
                "redis://@vandelay.com:123/1?credential_provider=abc.ABC",
                app=self.app,
            )

    def test_timeouts_in_url_coerced(self):
        pytest.importorskip("redis")

        x = self.Backend(
            ("redis://:bosco@vandelay.com:123//1?socket_timeout=30&socket_connect_timeout=100"),
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["password"] == "bosco"
        assert x.connparams["socket_timeout"] == 30
        assert x.connparams["socket_connect_timeout"] == 100

    def test_socket_url(self):
        pytest.importorskip("redis")

        self.app.conf.redis_socket_timeout = 30.0
        self.app.conf.redis_socket_connect_timeout = 100.0
        x = self.Backend(
            "socket:///tmp/redis.sock?virtual_host=/3",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["path"] == "/tmp/redis.sock"
        assert x.connparams["connection_class"] is redis.UnixDomainSocketConnection
        assert "host" not in x.connparams
        assert "port" not in x.connparams
        assert x.connparams["socket_timeout"] == 30.0
        assert "socket_connect_timeout" not in x.connparams
        assert "socket_keepalive" not in x.connparams
        assert x.connparams["db"] == 3

    def test_backend_ssl(self):
        pytest.importorskip("redis")

        self.app.conf.redis_backend_use_ssl = {
            "ssl_cert_reqs": ssl.CERT_REQUIRED,
            "ssl_ca_certs": "/path/to/ca.crt",
            "ssl_certfile": "/path/to/client.crt",
            "ssl_keyfile": "/path/to/client.key",
        }
        self.app.conf.redis_socket_timeout = 30.0
        self.app.conf.redis_socket_connect_timeout = 100.0
        x = self.Backend(
            "rediss://:bosco@vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["password"] == "bosco"
        assert x.connparams["socket_timeout"] == 30.0
        assert x.connparams["socket_connect_timeout"] == 100.0
        assert x.connparams["ssl_cert_reqs"] == ssl.CERT_REQUIRED
        assert x.connparams["ssl_ca_certs"] == "/path/to/ca.crt"
        assert x.connparams["ssl_certfile"] == "/path/to/client.crt"
        assert x.connparams["ssl_keyfile"] == "/path/to/client.key"

        from redis.connection import SSLConnection

        assert x.connparams["connection_class"] is SSLConnection

    def test_backend_health_check_interval_ssl(self):
        pytest.importorskip("redis")

        self.app.conf.redis_backend_use_ssl = {
            "ssl_cert_reqs": ssl.CERT_REQUIRED,
            "ssl_ca_certs": "/path/to/ca.crt",
            "ssl_certfile": "/path/to/client.crt",
            "ssl_keyfile": "/path/to/client.key",
        }
        self.app.conf.redis_backend_health_check_interval = 10
        x = self.Backend(
            "rediss://:bosco@vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["password"] == "bosco"
        assert x.connparams["health_check_interval"] == 10

        from redis.connection import SSLConnection

        assert x.connparams["connection_class"] is SSLConnection

    def test_backend_health_check_interval(self):
        pytest.importorskip("redis")

        self.app.conf.redis_backend_health_check_interval = 10
        x = self.Backend(
            "redis://vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["health_check_interval"] == 10

    def test_backend_health_check_interval_not_set(self):
        pytest.importorskip("redis")

        x = self.Backend(
            "redis://vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert "health_check_interval" not in x.connparams

    def test_backend_redis_client_name(self):
        pytest.importorskip("redis")

        self.app.conf.redis_client_name = "celery-worker"
        x = self.Backend(
            "redis://vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["client_name"] == "celery-worker"

    def test_backend_redis_client_name_not_set(self):
        pytest.importorskip("redis")

        x = self.Backend(
            "redis://vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["client_name"] is None

    @pytest.mark.parametrize(
        "cert_str",
        [
            "required",
            "CERT_REQUIRED",
        ],
    )
    def test_backend_ssl_certreq_str(self, cert_str):
        pytest.importorskip("redis")

        self.app.conf.redis_backend_use_ssl = {
            "ssl_cert_reqs": cert_str,
            "ssl_ca_certs": "/path/to/ca.crt",
            "ssl_certfile": "/path/to/client.crt",
            "ssl_keyfile": "/path/to/client.key",
        }
        self.app.conf.redis_socket_timeout = 30.0
        self.app.conf.redis_socket_connect_timeout = 100.0
        x = self.Backend(
            "rediss://:bosco@vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["password"] == "bosco"
        assert x.connparams["socket_timeout"] == 30.0
        assert x.connparams["socket_connect_timeout"] == 100.0
        assert x.connparams["ssl_cert_reqs"] == ssl.CERT_REQUIRED
        assert x.connparams["ssl_ca_certs"] == "/path/to/ca.crt"
        assert x.connparams["ssl_certfile"] == "/path/to/client.crt"
        assert x.connparams["ssl_keyfile"] == "/path/to/client.key"

        from redis.connection import SSLConnection

        assert x.connparams["connection_class"] is SSLConnection

    @pytest.mark.parametrize(
        "cert_str",
        [
            "required",
            "CERT_REQUIRED",
        ],
    )
    def test_backend_ssl_url(self, cert_str):
        pytest.importorskip("redis")

        self.app.conf.redis_socket_timeout = 30.0
        self.app.conf.redis_socket_connect_timeout = 100.0
        x = self.Backend(
            "rediss://:bosco@vandelay.com:123//1?ssl_cert_reqs=%s" % cert_str,
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["password"] == "bosco"
        assert x.connparams["socket_timeout"] == 30.0
        assert x.connparams["socket_connect_timeout"] == 100.0
        assert x.connparams["ssl_cert_reqs"] == ssl.CERT_REQUIRED

        from redis.connection import SSLConnection

        assert x.connparams["connection_class"] is SSLConnection

    @pytest.mark.parametrize(
        "cert_str",
        [
            "none",
            "CERT_NONE",
        ],
    )
    def test_backend_ssl_url_options(self, cert_str):
        pytest.importorskip("redis")

        x = self.Backend(
            (
                "rediss://:bosco@vandelay.com:123//1"
                f"?ssl_cert_reqs={cert_str}"
                "&ssl_ca_certs=%2Fvar%2Fssl%2Fmyca.pem"
                "&ssl_certfile=%2Fvar%2Fssl%2Fredis-server-cert.pem"
                "&ssl_keyfile=%2Fvar%2Fssl%2Fprivate%2Fworker-key.pem"
            ),
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["password"] == "bosco"
        assert x.connparams["ssl_cert_reqs"] == ssl.CERT_NONE
        assert x.connparams["ssl_ca_certs"] == "/var/ssl/myca.pem"
        assert x.connparams["ssl_certfile"] == "/var/ssl/redis-server-cert.pem"
        assert x.connparams["ssl_keyfile"] == "/var/ssl/private/worker-key.pem"

    @pytest.mark.parametrize(
        "cert_str",
        [
            "optional",
            "CERT_OPTIONAL",
        ],
    )
    def test_backend_ssl_url_cert_none(self, cert_str):
        pytest.importorskip("redis")

        x = self.Backend(
            "rediss://:bosco@vandelay.com:123//1?ssl_cert_reqs=%s" % cert_str,
            app=self.app,
        )
        assert x.connparams
        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["ssl_cert_reqs"] == ssl.CERT_OPTIONAL

        from redis.connection import SSLConnection

        assert x.connparams["connection_class"] is SSLConnection

    @pytest.mark.parametrize(
        "uri",
        ["rediss://:bosco@vandelay.com:123//1?ssl_cert_reqs=CERT_KITTY_CATS", "rediss://:bosco@vandelay.com:123//1"],
    )
    def test_backend_ssl_url_invalid(self, uri):
        pytest.importorskip("redis")

        with pytest.raises(ValueError):
            self.Backend(
                uri,
                app=self.app,
            )

    def test_backend_ssl_with_redis_scheme(self):
        # SSL configured through `redis_backend_use_ssl` is honoured even
        # against a `redis://` URL -- that is how `broker_use_ssl` behaves, and
        # the two settings are documented as taking the same dict. Only ssl
        # params in the *query string* are a scheme mismatch (upstream
        # be0e2de23).
        pytest.importorskip("redis")

        self.app.conf.redis_backend_use_ssl = {
            "ssl_cert_reqs": ssl.CERT_REQUIRED,
            "ssl_ca_certs": "/path/to/ca.crt",
            "ssl_certfile": "/path/to/client.crt",
            "ssl_keyfile": "/path/to/client.key",
        }
        x = self.Backend("redis://:bosco@vandelay.com:123//1", app=self.app)

        assert x.connparams["host"] == "vandelay.com"
        assert x.connparams["db"] == 1
        assert x.connparams["port"] == 123
        assert x.connparams["password"] == "bosco"
        assert x.connparams["ssl_cert_reqs"] == ssl.CERT_REQUIRED
        assert x.connparams["ssl_ca_certs"] == "/path/to/ca.crt"
        assert x.connparams["ssl_certfile"] == "/path/to/client.crt"
        assert x.connparams["ssl_keyfile"] == "/path/to/client.key"

        from redis.connection import SSLConnection

        assert x.connparams["connection_class"] is SSLConnection

    def test_backend_ssl_url_redis_scheme_invalid(self):
        # The other half of the same rule: ssl params spelled out in the query
        # string of a non-ssl scheme still contradict it.
        pytest.importorskip("redis")

        with pytest.raises(ValueError):
            self.Backend("redis://:bosco@vandelay.com:123//1?ssl_cert_reqs=required", app=self.app)

    def test_a_conf_holding_only_the_result_keys_still_builds_a_backend(self):
        self.app.conf = AttributeDict(
            {
                "result_serializer": "json",
                "result_cache_max": 1,
                "result_expires": None,
                "accept_content": ["json"],
                "result_accept_content": ["json"],
            }
        )

        b = self.Backend(app=self.app)

        assert b.serializer == "json"
        assert b.expires is None
        assert b._cache.limit == 1

    @patch("celery.backends.valkey_redis.logger")
    def test_on_connection_error(self, logger):
        intervals = iter([10, 20, 30])
        exc = KeyError()
        assert self.b.on_connection_error(None, exc, intervals, 1) == 10
        logger.error.assert_called_with(self.E_LOST, 1, "Inf", "in 10.00 seconds")
        assert self.b.on_connection_error(10, exc, intervals, 2) == 20
        logger.error.assert_called_with(self.E_LOST, 2, 10, "in 20.00 seconds")
        assert self.b.on_connection_error(10, exc, intervals, 3) == 30
        logger.error.assert_called_with(self.E_LOST, 3, 10, "in 30.00 seconds")

    def test_a_store_starts_no_try_after_the_task_time_limit(self):
        waits = []

        class Backend(self.Backend):
            def on_connection_error(self, max_retries, exc, intervals, retries):
                waits.append(super().on_connection_error(max_retries, exc, intervals, retries))
                return waits[-1]

        b = Backend(app=self.app)
        store = Mock(side_effect=b.connection_errors[0]("backend down"))

        token = _store_retry.set((10.0, time.monotonic() + 0.5))
        try:
            with pytest.raises(b.connection_errors[0]):
                b.ensure(store, (), max_retries=3)
        finally:
            _store_retry.reset(token)

        assert store.call_count == 2
        assert len(waits) == 2

    @patch("celery.backends.valkey_redis.retry_over_time")
    def test_retry_policy_conf(self, retry_over_time):
        self.app.conf.result_backend_transport_options = {
            "retry_policy": {
                "max_retries": 2,
                "interval_start": 0,
                "interval_step": 0.01,
            },
        }
        b = self.Backend(app=self.app)

        def fn():
            return 1

        # We don't want to re-test retry_over_time, just check we called it
        # with the expected args
        b.ensure(fn, ())

        retry_over_time.assert_called_with(
            fn, b.connection_errors, (), {}, ANY, max_retries=2, interval_start=0, interval_step=0.01, interval_max=1
        )

    def test_exception_safe_to_retry(self):
        pytest.importorskip("redis")
        b = self.Backend(app=self.app)
        assert not b.exception_safe_to_retry(Exception("failed"))
        assert not b.exception_safe_to_retry(BaseException("failed"))
        assert not b.exception_safe_to_retry(exceptions.RedisError("redis error"))
        assert b.exception_safe_to_retry(exceptions.ConnectionError("service unavailable"))
        assert b.exception_safe_to_retry(exceptions.TimeoutError("timeout"))

    @pytest.mark.parametrize(
        "additional",
        [
            (ConnectionError,),
            ConnectionError,
            ("tests.unit.backends.test_valkey_redis.ConnectionError",),
            "tests.unit.backends.test_valkey_redis.ConnectionError",
        ],
        ids=["tuple-of-classes", "bare-class", "tuple-of-paths", "bare-path"],
    )
    def test_additional_connection_errors(self, additional):
        # A proxy in front of the server raises its own exception type on a
        # dropped connection, which the retry machinery does not know about
        # (upstream 0472aaccb). Both a bare entry and a sequence are accepted,
        # and both a class and a dotted path to one.
        pytest.importorskip("redis")
        self.app.conf.result_backend_transport_options = {"additional_connection_errors": additional}

        b = self.Backend(app=self.app)

        assert ConnectionError in b.connection_errors
        assert b.exception_safe_to_retry(ConnectionError("proxy dropped the connection"))

    @pytest.mark.parametrize(
        "additional",
        [None, (), {}, {"additional_connection_errors": ()}],
        ids=["none", "empty-tuple", "no-options", "empty-option"],
    )
    def test_additional_connection_errors_absent(self, additional):
        pytest.importorskip("redis")
        self.app.conf.result_backend_transport_options = (
            additional if isinstance(additional, dict) else {"additional_connection_errors": additional}
        )

        b = self.Backend(app=self.app)

        assert ConnectionError not in b.connection_errors

    @pytest.mark.parametrize("bad", [int, 42, "no.such.module.Error"], ids=["non-exception", "non-type", "bad-import"])
    def test_additional_connection_errors_bad_entry_is_skipped(self, bad):
        # A typo in the setting must not stop the backend from being built --
        # it is only ever additive, so a bad entry costs that one retry rule
        # and nothing else.
        pytest.importorskip("redis")
        self.app.conf.result_backend_transport_options = {"additional_connection_errors": (ConnectionError, bad)}

        b = self.Backend(app=self.app)

        assert ConnectionError in b.connection_errors
        assert bad not in b.connection_errors

    def test_transport_options_are_not_frozen_at_construction(self):
        # Resolving the option above happens in __init__, so it must read the
        # conf directly. Going through the `_transport_options` cached_property
        # would materialise it there and freeze every other transport option at
        # whatever the conf held at construction time.
        pytest.importorskip("redis")
        b = self.Backend(app=self.app)

        self.app.conf.result_backend_transport_options = {"result_chord_ordered": False}

        assert b._transport_options == {"result_chord_ordered": False}

    def test_driver_info_uses_DriverInfo_when_the_client_supports_it(self):
        # Identifies celery to the server through CLIENT SETINFO, so this
        # backend's connections are visible as such in CLIENT LIST (upstream
        # 22a03fa13).
        from celery import __version__

        DriverInfo = Mock(name="DriverInfo")
        with patch.object(redis, "DriverInfo", DriverInfo, create=True):
            x = self.Backend(app=self.app)

        DriverInfo.return_value.add_upstream_driver.assert_called_once_with("celery", __version__)
        assert x.connparams["driver_info"] is DriverInfo.return_value.add_upstream_driver.return_value
        assert "lib_name" not in x.connparams

    def test_driver_info_falls_back_to_lib_name(self):
        # valkey-py and redis-py before 7 have no DriverInfo, only the
        # deprecated lib_name/lib_version pair. Which client library the URL
        # resolved to therefore decides the form.
        from celery import __version__

        assert not hasattr(redis, "DriverInfo")
        with patch.object(redis, "__version__", "6.1.1", create=True):
            x = self.Backend(app=self.app)

        assert x.connparams["lib_name"] == f"redis-py(celery_v{__version__})"
        assert x.connparams["lib_version"] == "6.1.1"
        assert "driver_info" not in x.connparams

    def test_driver_info_fallback_without_a_client_version(self):
        x = self.Backend(app=self.app)

        assert x.connparams["lib_version"] == "unknown"

    def test_incr(self):
        self.b.client = Mock(name="client")
        self.b.incr("foo")
        self.b.client.incr.assert_called_with("foo")

    def test_expire(self):
        self.b.client = Mock(name="client")
        self.b.expire("foo", 300)
        self.b.client.expire.assert_called_with("foo", 300)

    @pytest.mark.parametrize("stored,exists", [(b"result", True), (None, False)])
    async def test_atask_result_exists(self, stored, exists):
        # Redis has a native async client, so this must not fall back to the
        # base backend's sync_to_async wrapper around the sync half.
        async_client = AsyncMock(name="async_client")
        async_client.get.return_value = stored
        self.b._create_async_client = Mock(return_value=async_client)

        assert await self.b.atask_result_exists("task-id") is exists
        async_client.get.assert_awaited_once_with(self.b.get_key_for_task("task-id"))

    def test_apply_chord(self, unlock="celery.chord_unlock"):
        self.app.tasks[unlock] = Mock()
        header_result_args = (
            uuid(),
            [self.app.AsyncResult(x) for x in range(3)],
        )
        self.b.apply_chord(header_result_args, None)
        assert self.app.tasks[unlock].apply_async.call_count == 0

    def test_unpack_chord_result(self):
        self.b.exception_to_python = Mock(name="etp")
        exc = KeyError()
        with pytest.raises(ChordError):
            self.b._unpack_chord_result((1, "id1", states.FAILURE, exc, 0))
        self.b.exception_to_python.assert_called_with(exc)

        exc = ValueError()
        ret = self.b._unpack_chord_result((1, "id2", states.RETRY, exc, 1))
        self.b.exception_to_python.assert_called_with(exc)
        assert ret is self.b.exception_to_python()

    def test_on_chord_part_return_no_gid_or_tid(self):
        request = Mock(name="request")
        request.id = request.group = request.group_index = None
        assert self.b.on_chord_part_return(request, "SUCCESS", 10) is None

    def test_ConnectionPool(self):
        self.b.redis = Mock(name="redis")
        assert self.b._ConnectionPool is None
        assert self.b.ConnectionPool is self.b.redis.ConnectionPool
        assert self.b.ConnectionPool is self.b.redis.ConnectionPool

    def test_expires_defaults_to_config(self):
        self.app.conf.result_expires = 10
        b = self.Backend(expires=None, app=self.app)
        assert b.expires == 10

    def test_expires_is_int(self):
        b = self.Backend(expires=48, app=self.app)
        assert b.expires == 48

    def test_add_to_chord(self):
        b = self.Backend("redis://", app=self.app)
        gid = uuid()
        b.add_to_chord(gid, "sig")
        b.add_to_chord(gid, "sig")
        assert b.client.keyspace[b.get_key_for_group(gid, ".t")] == 2

    def test_set_chord_size(self):
        b = self.Backend("redis://", app=self.app)
        gid = uuid()
        b.set_chord_size(gid, 10)
        b.client.set.assert_called_with(b.get_key_for_group(gid, ".s"), 10, ex=b.expires)

    def test_expires_is_None(self):
        b = self.Backend(expires=None, app=self.app)
        assert b.expires == self.app.conf.result_expires.total_seconds()

    def test_expires_is_timedelta(self):
        b = self.Backend(expires=timedelta(minutes=1), app=self.app)
        assert b.expires == 60

    def test_mget(self):
        assert self.b.mget(["a", "b", "c"])
        self.b.client.mget.assert_called_with(["a", "b", "c"])

    def test_set_no_expire(self):
        self.b.expires = None
        self.b._set_with_state("foo", "bar", states.SUCCESS)

    def test_process_cleanup(self):
        self.b.process_cleanup()

    def test_get_set_forget(self):
        tid = uuid()
        self.b.store_result(tid, 42, states.SUCCESS)
        assert self.b.get_state(tid) == states.SUCCESS
        assert self.b.get_result(tid) == 42
        self.b.forget(tid)
        assert self.b.get_state(tid) == states.PENDING

    @pytest.mark.parametrize(("expires", "ttl"), [(512, 512), (0.4, 1), (timedelta(milliseconds=400), 1)])
    def test_set_expires(self, expires, ttl):
        self.b = self.Backend(expires=expires, app=self.app)
        self.b.store_result("t", 42, states.SUCCESS)
        assert self.b.client.expiry[self.b.get_key_for_task("t")] == ttl

    def test_set_raises_error_on_large_value(self):
        with pytest.raises(BackendStoreError):
            self.b.set("key", "x" * (self.b._MAX_STR_VALUE_SIZE + 1))


@pytest.mark.parametrize("library", ["redis", "valkey"])
def test_get_times_out_on_a_server_that_never_answers(app, library, monkeypatch):
    pytest.importorskip(library)
    monkeypatch.setattr(valkey_redis, "_LAST_READ_TIMEOUT", 0.05)
    app.conf.redis_socket_timeout = 5
    with socket.create_server(("127.0.0.1", 0)) as server:
        url = f"{library}://127.0.0.1:{server.getsockname()[1]}/0"
        result = AsyncResult("task", backend=valkey_redis.RedisBackend(app=app, url=url))
        started = time.monotonic()

        with pytest.raises(TimeoutError):
            result.get(timeout=0.05)

    assert time.monotonic() - started < 3


class test_RedisBackend_chords_simple(basetest_RedisBackend):
    @pytest.fixture(scope="class", autouse=True)
    def simple_header_result(self):
        with patch(
            "celery.result.GroupResult.restore",
            return_value=None,
        ) as p:
            yield p

    def test_on_chord_part_return(self):
        tasks = [self.create_task(i) for i in range(10)]
        random.shuffle(tasks)

        for i in range(10):
            self.b.on_chord_part_return(tasks[i].request, states.SUCCESS, i)
            assert self.b.client.hset.call_count
            self.b.client.hset.reset_mock()
        assert self.b.client.hvals.call_count
        jkey = self.b.get_key_for_group("group_id", ".j")
        tkey = self.b.get_key_for_group("group_id", ".t")
        skey = self.b.get_key_for_group("group_id", ".s")
        self.assert_chord_cleaned_up("group_id")
        self.b.client.expire.assert_has_calls(
            [
                call(jkey, 86400),
                call(tkey, 86400),
                call(skey, 86400),
            ]
        )

    def test_on_chord_part_return_no_expiry(self):
        old_expires = self.b.expires
        self.b.expires = None
        tasks = [self.create_task(i) for i in range(10)]
        self.b.set_chord_size("group_id", 10)

        for i in range(10):
            self.b.on_chord_part_return(tasks[i].request, states.SUCCESS, i)
            assert self.b.client.hset.call_count
            self.b.client.hset.reset_mock()
        assert self.b.client.hvals.call_count
        self.assert_chord_cleaned_up("group_id")
        self.b.client.expire.assert_not_called()

        self.b.expires = old_expires

    def test_on_chord_part_return_expire_set_to_zero(self):
        old_expires = self.b.expires
        self.b.expires = 0
        tasks = [self.create_task(i) for i in range(10)]

        for i in range(10):
            self.b.on_chord_part_return(tasks[i].request, states.SUCCESS, i)
            assert self.b.client.hset.call_count
            self.b.client.hset.reset_mock()
        assert self.b.client.hvals.call_count
        self.assert_chord_cleaned_up("group_id")
        self.b.client.expire.assert_not_called()

        self.b.expires = old_expires

    def test_on_chord_part_return__success(self):
        with self.chord_context(2) as (tasks, _request, callback):
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            callback.delay.assert_not_called()
            self.b.on_chord_part_return(tasks[1].request, states.SUCCESS, 20)
            callback.delay.assert_called_with([10, 20])

    def test_on_chord_part_return__redelivery_idempotent(self):
        # A redelivered task carries the same tid but may produce a different
        # encoded result on its second run (non-deterministic tasks). HSET
        # keyed by tid must dedup so the chord doesn't overshoot total.
        with self.chord_context(2) as (tasks, _request, callback):
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 11)
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 12)
            callback.delay.assert_not_called()
            self.b.on_chord_part_return(tasks[1].request, states.SUCCESS, 20)
            # Last write of tid[0] wins; ordering is by group_index.
            callback.delay.assert_called_once_with([12, 20])

    def test_on_chord_part_return__callback_raises(self):
        with self.chord_context(1) as (tasks, _request, callback):
            callback.delay.side_effect = KeyError(10)
            task = self.app._tasks["add"] = Mock(name="add_task")
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            task.backend.fail_from_current_stack.assert_called_with(callback.id, exc=ANY, callback=callback)

    def test_on_chord_part_return__ChordError(self):
        with self.chord_context(1) as (tasks, _request, callback):
            task = self.app._tasks["add"] = Mock(name="add_task")
            self.b.on_chord_part_return(tasks[0].request, states.FAILURE, KeyError(10))
            task.backend.fail_from_current_stack.assert_called_with(callback.id, exc=ANY, callback=callback)
            callback.delay.assert_not_called()

    def test_on_chord_part_return__other_error(self):
        with self.chord_context(1) as (tasks, _request, callback):
            self.b.client.hvals.side_effect = RuntimeError()
            task = self.app._tasks["add"] = Mock(name="add_task")
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            task.backend.fail_from_current_stack.assert_called_with(callback.id, exc=ANY, callback=callback)
            callback.delay.assert_not_called()

    def test_on_chord_part_return__same_task_at_two_header_indexes(self):
        # A frozen signature used twice in a header runs twice under one task id.
        with self.chord_context(2) as (tasks, _request, callback):
            request = tasks[0].request
            self.b.on_chord_part_return(request, states.SUCCESS, 10)
            request.group_index = 1
            self.b.on_chord_part_return(request, states.SUCCESS, 10)
            callback.delay.assert_called_once_with([10, 10])

    def test_on_chord_part_return__copy_of_the_last_task_during_dispatch(self):
        with self.chord_context(2) as (tasks, _request, callback):
            last = tasks[1].request

            copy = threading.Thread(target=self.b.on_chord_part_return, args=(last, states.SUCCESS, 20))

            def redeliver_last(resl):
                if callback.delay.call_count == 1:
                    copy.start()
                    copy.join(0.02)

            callback.delay.side_effect = redeliver_last
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            self.b.on_chord_part_return(last, states.SUCCESS, 20)
            copy.join(10)
            callback.delay.assert_called_once_with([10, 20])
            self.assert_chord_cleaned_up("gid1")

    def test_on_chord_part_return__claim_lost_during_the_join(self):
        with self.chord_context(1) as (tasks, _request, callback):
            ckey = self.b.get_key_for_group("gid1", ".c")
            hvals = self.b.client.hvals.side_effect

            def take_over(key):
                self.b.client.keyspace[ckey] = "other-worker"
                return hvals(key)

            self.b.client.hvals.side_effect = take_over
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            callback.delay.assert_not_called()
            assert self.b.client.keyspace[ckey] == "other-worker"

    def test_on_chord_part_return__claim_lost_during_publish(self):
        with self.chord_context(1) as (tasks, _request, callback):
            ckey = self.b.get_key_for_group("gid1", ".c")
            callback.delay.side_effect = lambda resl: self.b.client.keyspace.__setitem__(ckey, "other-worker")
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            callback.delay.assert_called_once_with([10])
            assert self.b.client.keyspace[ckey] == "other-worker"
            assert self.b.get_key_for_group("gid1", ".j") in self.b.client.keyspace

    def test_on_chord_part_return__copy_of_a_task_after_the_chord_failed(self):
        with (
            self.chord_context(2) as (tasks, _request, callback),
            patch.object(self.b, "chord_error_from_stack") as fail,
        ):
            self.b.on_chord_part_return(tasks[0].request, states.FAILURE, KeyError(10))
            self.b.on_chord_part_return(tasks[1].request, states.SUCCESS, 20)
            fail.assert_called_once()
            keyspace = self.b.client.keyspace
            assert self.b.get_key_for_group("gid1", ".j") in keyspace
            self.b.on_chord_part_return(tasks[1].request, states.SUCCESS, 20)
            fail.assert_called_once()
            callback.delay.assert_not_called()
            assert self.b.get_key_for_group("gid1", ".s") not in keyspace
            assert keyspace.pop(self.b.get_key_for_group("gid1", ".c")) == "done"

            self.b.apply_chord(("gid1", []), callback)
            self.b.set_chord_size("gid1", 2)
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 11)
            callback.delay.assert_not_called()
            self.b.on_chord_part_return(tasks[1].request, states.SUCCESS, 21)
            callback.delay.assert_called_once_with([11, 21])

    def test_on_chord_part_return__chord_applied_again_while_it_runs(self):
        with self.chord_context(2) as (tasks, _request, callback):
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            self.b.apply_chord(("gid1", []), callback)
            self.b.on_chord_part_return(tasks[1].request, states.SUCCESS, 20)
            callback.delay.assert_called_once_with([10, 20])

    def test_on_chord_part_return__chord_applied_again(self):
        # Reapplying a frozen chord reuses its group id.
        with self.chord_context(1) as (tasks, _request, callback):
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
            self.b.set_chord_size("gid1", 1)
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 11)
            assert callback.delay.call_args_list == [call([10]), call([11])]

    def test_on_chord_part_return__keys_expire_after_result_chord_expires(self):
        self.app.conf.result_chord_expires = 60
        self.b = self.Backend(app=self.app)
        with self.chord_context(2) as (tasks, _request, _callback):
            self.b.on_chord_part_return(tasks[0].request, states.SUCCESS, 10)
        expiry = self.b.client.expiry
        for suffix in (".j", ".t", ".s"):
            assert expiry[self.b.get_key_for_group("gid1", suffix)] == 60
        # The group key keeps result_expires: it can hold a GroupResult the user saved.
        assert expiry[self.b.get_key_for_group("gid1")] == 86400


class test_RedisBackend_chords_complex(basetest_RedisBackend):
    @pytest.mark.parametrize(
        ["results", "assert_save_called"],
        [
            # No results in the header at all - won't call `save()`
            ((), False),
            # Simple results in the header - won't call `save()`
            ((AsyncResult("foo"),), False),
            # Many simple results in the header - won't call `save()`
            ((AsyncResult("foo"),) * 42, False),
            # A single complex result in the header - will call `save()`
            ((GroupResult("foo", []),), True),
            # Many complex results in the header - will call `save()`
            ((GroupResult("foo"),) * 42, True),
            # Mixed simple and complex results in the header - will call `save()`
            (
                itertools.islice(
                    itertools.cycle(
                        (
                            AsyncResult("foo"),
                            GroupResult("foo"),
                        )
                    ),
                    42,
                ),
                True,
            ),
        ],
    )
    def test_apply_chord_complex_header(self, results, assert_save_called):
        mock_group_result = Mock()
        mock_group_result.return_value.results = results
        self.app.GroupResult = mock_group_result
        mock_group_result.return_value.id = "gid11"
        mock_group_result.return_value.as_tuple.return_value = (("gid11", None), [])
        header_result_args = ("gid11", results)
        self.b.apply_chord(header_result_args, None)
        gkey = self.b.get_key_for_group("gid11")
        if assert_save_called:
            assert self.b.decode(self.b.client.keyspace[gkey]) == {"result": [["gid11", None], []]}
        else:
            assert gkey not in self.b.client.keyspace


class _AsyncPipeline:
    """Minimal async-pipeline mock that records ops into an underlying mock client."""

    def __init__(self, client):
        self.client = client
        self.steps = []

    def __getattr__(self, attr):
        def add_step(*args, **kwargs):
            self.steps.append((getattr(self.client, attr), args, kwargs))
            return self

        return add_step

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def execute(self, raise_on_error=True):
        results = []
        for step, a, kw in self.steps:
            r = step(*a, **kw)
            if inspect.iscoroutine(r):
                r = await r
            results.append(r)
        return results


class _AsyncRedis:
    """Async Redis mock that shares its keyspace with a paired sync mock."""

    closed = False

    def __init__(self, sync_client):
        self.sync_client = sync_client

    async def aclose(self, close_connection_pool=None):
        self.closed = True

    @property
    def keyspace(self):
        return self.sync_client.keyspace

    async def get(self, key):
        return self.keyspace.get(key)

    async def mget(self, keys):
        return [self.keyspace.get(key) for key in keys]

    async def set(self, key, value, nx=False, ex=None):
        return self.sync_client.set(key, value, nx=nx, ex=ex)

    async def publish(self, channel, message):
        return 0

    async def expire(self, key, value):
        self.sync_client.expiry[key] = value
        return True

    async def delete(self, key):
        self.keyspace.pop(key, None)
        return 1

    async def hset(self, key, field, value):
        h = self.keyspace.setdefault(key, {})
        is_new = field not in h
        h[field] = value
        return int(is_new)

    async def hlen(self, key):
        return len(self.keyspace.setdefault(key, {}))

    async def hvals(self, key):
        return list(self.keyspace.setdefault(key, {}).values())

    def register_script(self, script):
        run = self.sync_client.register_script(script)

        async def run_async(keys, args):
            return run(keys, args)

        return run_async

    def pipeline(self, transaction=True):
        return _AsyncPipeline(self)


class test_RedisBackend_async_client:
    """The async client has to be built with the async connection classes."""

    def get_backend(self, url):
        pytest.importorskip("redis")
        from celery.backends.valkey_redis import RedisBackend

        return RedisBackend(app=self.app, url=url)

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("", ssl.CERT_REQUIRED),
            ("?ssl_cert_reqs=CERT_REQUIRED", ssl.CERT_REQUIRED),
            ("?ssl_check_hostname=false", ssl.CERT_REQUIRED),
            ("?ssl_cert_reqs=CERT_NONE", ssl.CERT_NONE),
            ("?ssl_cert_reqs=none", ssl.CERT_NONE),
        ],
    )
    async def test_valkeys_url_sets_the_certificate_check_of_both_clients(self, query, expected, caplog):
        pytest.importorskip("valkey")
        b = self.get_backend(f"valkeys://localhost:6379/1{query}")
        connection = b.client.connection_pool.make_connection()
        context = b.async_client.connection_pool.make_connection().ssl_context.get()
        assert (connection.cert_reqs, context.verify_mode) == (expected, expected)
        check_hostname = expected != ssl.CERT_NONE and not query.endswith("=false")
        assert (connection.check_hostname, context.check_hostname) == (check_hostname, check_hostname)
        assert ("man in the middle" in caplog.text) == (expected == ssl.CERT_NONE)

    @pytest.mark.parametrize("scheme", ["rediss", "valkeys"])
    async def test_ssl_cert_reqs_of_none_turns_the_certificate_check_off(self, scheme, caplog):
        pytest.importorskip("valkey")
        self.app.conf.redis_backend_use_ssl = {"ssl_cert_reqs": None}
        b = self.get_backend(f"{scheme}://localhost:6379/1")
        assert b.client.connection_pool.make_connection().cert_reqs == ssl.CERT_NONE
        assert b.async_client.connection_pool.make_connection().ssl_context.get().verify_mode == ssl.CERT_NONE
        assert "man in the middle" in caplog.text

    def test_plain_url_leaves_the_pool_default(self):
        b = self.get_backend("redis://localhost:6379/1")
        assert "connection_class" not in b._async_connparams()

    async def test_ssl_url_uses_the_async_ssl_connection(self):
        b = self.get_backend("rediss://localhost:6379/1?ssl_cert_reqs=CERT_NONE")
        assert b.connparams["connection_class"] is b.connection_class_ssl
        assert b.async_client.connection_pool.connection_class is b._aiolib.SSLConnection

    async def test_unix_socket_url_uses_the_async_socket_connection(self):
        b = self.get_backend("socket:///tmp/does-not-need-to-exist.sock")
        assert b.connparams["connection_class"] is b.redis.UnixDomainSocketConnection
        assert b.async_client.connection_pool.connection_class is b._aiolib.UnixDomainSocketConnection

    def test_unknown_connection_class_is_reported(self):
        b = self.get_backend("redis://localhost:6379/1")

        class NotInTheAsyncLibrary:
            pass

        b.connparams["connection_class"] = NotInTheAsyncLibrary
        with pytest.raises(ImproperlyConfigured, match="NotInTheAsyncLibrary"):
            b._async_connparams()

    @pytest.mark.parametrize(
        ("scheme", "library"),
        [("redis", "redis"), ("valkey", "valkey"), ("sentinel", "redis"), ("sentinel", "valkey")],
    )
    async def test_a_command_waits_a_limited_time_for_a_connection_of_a_full_pool(self, scheme, library):
        pytest.importorskip(library)
        self.app.conf.redis_max_connections = 1
        self.app.conf.redis_socket_timeout = 0.05
        self.app.conf.result_backend_transport_options = {"master_name": "mymaster"}
        self.app.conf.result_backend = f"{scheme}://localhost:6379/1"
        with patch("kombu.transport._valkey_redis_compat._VALKEY_AVAILABLE", library == "valkey"):
            b = self.app._get_backend()
        pool = b.async_client.connection_pool
        assert type(pool.make_connection()).__module__.startswith(library)

        with patch.object(pool, "ensure_connection", AsyncMock()):
            used = await pool.get_connection("_")
            waiting = asyncio.create_task(pool.get_connection("_"))
            await asyncio.sleep(0.01)
            await pool.release(used)
            assert await waiting is used

            with pytest.raises(b.connection_errors, match="No connection available"):
                await pool.get_connection("_")

    @pytest.mark.parametrize("scheme", ["redis", "valkey"])
    async def test_the_number_of_connections_without_a_setting(self, scheme):
        pytest.importorskip(scheme)
        b = self.get_backend(f"{scheme}://localhost:6379/1")
        assert b.client.connection_pool.max_connections == 2**31
        assert b.async_client.connection_pool.max_connections == 100

    @pytest.mark.parametrize("library", ["redis", "valkey"])
    async def test_sentinel_connects_with_the_ssl_class_of_the_library_in_use(self, library):
        lib = pytest.importorskip(library)
        from celery.backends.valkey_redis import SentinelBackend

        self.app.conf.redis_backend_use_ssl = {"ssl_cert_reqs": "required"}
        self.app.conf.result_backend_transport_options = {"master_name": "mymaster"}
        with patch("kombu.transport._valkey_redis_compat._VALKEY_AVAILABLE", library == "valkey"):
            b = SentinelBackend(app=self.app, url="sentinel://localhost:26379/1")

        for client, module in [(b.client, lib), (b.async_client, lib.asyncio)]:
            connection = client.connection_pool.make_connection()
            assert connection.cert_reqs == ssl.CERT_REQUIRED
            assert isinstance(connection, module.SSLConnection)
            assert isinstance(connection, module.sentinel.SentinelManagedConnection)

    async def test_sentinel_async_client_talks_to_the_master(self):
        pytest.importorskip("redis")
        from celery.backends.valkey_redis import SentinelBackend

        self.app.conf.result_backend_transport_options = {"master_name": "mymaster"}
        b = SentinelBackend(app=self.app, url="sentinel://localhost:26379/1")
        assert "hosts" in b.connparams

        pool = b.async_client.connection_pool

        assert isinstance(pool, b._aiolib.SentinelConnectionPool)
        assert pool.service_name == "mymaster"

    def test_a_loop_that_shuts_down_closes_the_clients_of_the_sentinels_too(self):
        pytest.importorskip("redis")
        from celery.backends.valkey_redis import SentinelBackend

        self.app.conf.result_backend_transport_options = {"master_name": "mymaster"}
        b = SentinelBackend(app=self.app, url="sentinel://localhost:26379/1;sentinel://localhost:26380/1")

        with patch.object(b._aiolib.Redis, "aclose", autospec=True) as aclose:
            client = asyncio.run(_async_client_of(b))

        sentinels = client.connection_pool.sentinel_manager.sentinels
        assert len(sentinels) == 2
        assert {id(c.args[0]) for c in aclose.await_args_list} == {id(c) for c in (client, *sentinels)}

    @pytest.mark.parametrize(
        "backend_url, from_a_thread",
        [("redis://localhost:6379/1", False), ("sentinel://localhost:26379/1", True)],
    )
    async def test_a_rotated_token_reaches_every_pool_of_a_provider(self, backend_url, from_a_thread):
        redis = pytest.importorskip("redis")
        from kombu.transport.valkey_redis import Transport

        class Provider(redis.credentials.StreamingCredentialProvider):
            def get_credentials(self):
                return "user", "old"

            def on_next(self, callback):
                self.send = callback

            def on_error(self, callback):
                raise NotImplementedError

            def is_streaming(self):
                return True

        served = []

        async def re_auth_async(pool, token):
            served.append((pool, token, asyncio.get_running_loop()))

        def re_auth_sync(pool, token):
            served.append((pool, token, None))

        provider = Provider()
        self.app.conf.redis_backend_credential_provider = provider
        self.app.conf.result_backend = backend_url
        self.app.conf.result_backend_transport_options = {"master_name": "mymaster"}
        with patch("kombu.transport._valkey_redis_compat._VALKEY_AVAILABLE", False):
            backend = self.app._get_backend()
        broker = Transport(url="redis://localhost:6379", credential_provider=provider)
        with (
            patch.object(redis.asyncio.Redis, "ping", AsyncMock()),
            patch.object(redis.asyncio.ConnectionPool, "re_auth_callback", re_auth_async),
            patch.object(redis.ConnectionPool, "re_auth_callback", re_auth_sync),
        ):
            pools = [backend.client.connection_pool, backend.async_client.connection_pool]
            await broker.connect()
            pools += [broker._client.connection_pool, broker._subclient.connection_pool]
            if from_a_thread:
                await asyncio.to_thread(provider.send, "new")
            else:
                await provider.send("new")
            await asyncio.sleep(0.05)

        assert {pool.connection_kwargs["credential_provider"] for pool in pools} == {provider}
        loop = asyncio.get_running_loop()
        assert len(served) == 4
        assert set(served) == {(pool, "new", None if pool is pools[0] else loop) for pool in pools}
        await broker.close()


async def _async_client_of(backend):
    return backend.async_client


class test_RedisBackend_async_client_lifetime(basetest_RedisBackend):
    """A client belongs to one event loop: its connections neither work on another nor outlive it."""

    def setup_method(self):
        self.b = self.get_backend()(app=self.app)
        self.b._create_async_client = lambda **params: _AsyncRedis(self.b.client)

    def test_each_loop_has_a_client_of_its_own_until_it_shuts_down(self):
        with asyncio.Runner() as one, asyncio.Runner() as other:
            first = one.run(_async_client_of(self.b))
            second = other.run(_async_client_of(self.b))

            assert second is not first
            assert one.run(_async_client_of(self.b)) is first
            assert not first.closed

        assert first.closed
        assert second.closed
        assert not self.b._async_clients

    def test_the_client_of_a_loop_closed_by_hand_is_dropped(self):
        for _ in range(3):
            loop = asyncio.new_event_loop()
            loop.run_until_complete(_async_client_of(self.b))
            loop.close()

        assert list(self.b._async_clients) == [loop]

    def test_a_loop_shuts_down_though_the_server_does_not_let_go(self):
        with (
            patch("celery.backends.valkey_redis.ASYNC_CLOSE_TIMEOUT", 0.01),
            patch.object(_AsyncRedis, "aclose", lambda *args, **kwargs: asyncio.Event().wait()),
        ):
            asyncio.run(_async_client_of(self.b))

        assert not self.b._async_clients


class test_RedisBackend_store_result(basetest_RedisBackend):
    """A sync task's result store: one round trip, and the rule the async one keeps."""

    def setup_method(self):
        self.Backend = self.get_backend()
        self.b = self.Backend(app=self.app)

    @pytest.mark.parametrize("serializer", ["json", "pickle"])
    def test_a_failed_result_expires_after_result_failure_expires(self, serializer):
        self.app.conf.result_failure_expires = 60
        b = self.Backend(app=self.app, serializer=serializer)
        b.mark_as_failure("tid-failed", KeyError("x"))
        b.mark_as_done("tid-done", 1)
        assert b.client.expiry[b.get_key_for_task("tid-failed")] == 60
        assert b.client.expiry[b.get_key_for_task("tid-done")] == 86400

    def test_result_failure_expires_does_not_warn(self, recwarn):
        self.app.conf.result_failure_expires = 60
        self.Backend(app=self.app)
        assert not [w for w in recwarn if "result_failure_expires" in str(w.message)]

    def test_stores_without_reading_the_stored_result_first(self):
        # Reading the stored meta back before writing cost a sync task a
        # second round trip that the async path never paid.
        task_id = uuid()
        self.b.store_result(task_id, 42, states.SUCCESS)
        self.b.client.get.assert_not_called()
        assert self.b.get_result(task_id) == 42

    def test_the_write_is_retried_as_set_retries_it(self):
        with patch.object(self.b, "ensure", wraps=self.b.ensure) as ensure:
            self.b.store_result(uuid(), 42, states.SUCCESS)
        assert ensure.call_args.args[0] == self.b._run_store_result_script

    def test_stored_success_survives_a_later_state(self):
        task_id = uuid()
        self.b.store_result(task_id, "done", states.SUCCESS)
        self.b.store_result(task_id, "late", states.STARTED)
        assert self.b.get_task_meta(task_id, cache=False)["result"] == "done"

    def test_stored_failure_is_replaced_by_a_later_state(self):
        task_id = uuid()
        self.b.store_result(task_id, KeyError("boom"), states.FAILURE)
        self.b.store_result(task_id, "done", states.SUCCESS)
        meta = self.b.get_task_meta(task_id, cache=False)
        assert meta["status"] == states.SUCCESS
        assert meta["result"] == "done"

    def test_a_late_revoke_leaves_a_stored_failure_alone(self):
        task_id = uuid()
        self.b.store_result(task_id, KeyError("boom"), states.FAILURE)
        self.b.store_result(task_id, TaskRevokedError("gone"), states.REVOKED)
        assert self.b.get_task_meta(task_id, cache=False)["status"] == states.FAILURE

    @pytest.mark.parametrize("serializer", ["json", "pickle"])
    @pytest.mark.parametrize(
        ("stored", "expected"),
        [(None, states.REVOKED), (states.RECEIVED, states.REVOKED), (states.STARTED, states.STARTED)],
    )
    def test_a_revoke_limited_to_unstarted_states(self, serializer, stored, expected):
        b = self.Backend(app=self.app, serializer=serializer)
        task_id = uuid()
        if stored is not None:
            b.store_result(task_id, None, stored)

        b.mark_as_revoked(task_id, "revoked", overwrite_only=UNSTARTED_STATES)

        assert b.get_task_meta(task_id, cache=False)["status"] == expected

    def test_write_dropped_by_the_script_is_logged(self, caplog):
        task_id = uuid()
        self.b.store_result(task_id, "done", states.SUCCESS)
        with caplog.at_level(logging.ERROR, logger="celery.backends.valkey_redis"):
            self.b.store_result(task_id, KeyError("boom"), states.FAILURE)
        assert f"Dropped duplicate result write for task {task_id}" in caplog.text

    @pytest.mark.parametrize(
        ("state", "result", "late", "late_state"),
        [
            (states.SUCCESS, "done", TaskRevokedError("late"), states.REVOKED),
            (states.REVOKED, TaskRevokedError("first revoke"), TaskRevokedError("late"), states.REVOKED),
            (states.SUCCESS, "second run", KeyError("first run"), states.RETRY),
        ],
    )
    def test_an_expected_write_dropped_by_the_script_is_not_an_error(self, state, result, late, late_state, caplog):
        task_id = uuid()
        self.b.store_result(task_id, result, state)
        with caplog.at_level(logging.DEBUG, logger="celery.backends.valkey_redis"):
            self.b.store_result(task_id, late, late_state)

        assert [r.levelno for r in caplog.records] == [logging.DEBUG]
        assert f"Ignored the state {late_state} of task {task_id}, which is already {state}" in caplog.text
        assert self.b.get_task_meta(task_id, cache=False)["status"] == state

    @pytest.mark.parametrize(
        ("state", "result"), [(states.SUCCESS, "done"), (states.REVOKED, TaskRevokedError("gone"))]
    )
    def test_a_retry_of_a_write_that_landed_is_not_logged_as_dropped(self, state, result, caplog):
        script = self.b._store_result_script
        replies = []

        def reply_lost_once(**kwargs):
            replies.append(script(**kwargs))
            if len(replies) == 1:
                raise self.b.connection_errors[0]("reply lost")
            return replies[-1]

        self.b.__dict__["_store_result_script"] = reply_lost_once
        task_id = uuid()
        with caplog.at_level(logging.ERROR, logger="celery.backends.valkey_redis"):
            self.b.store_result(task_id, result, state)

        assert replies == [[None], [None]]
        assert "Dropped duplicate result write" not in caplog.text
        assert self.b.get_task_meta(task_id, cache=False)["status"] == state

    def test_a_write_the_script_failed_raises(self, caplog):
        pytest.importorskip("redis")
        error = exceptions.ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
        self.b.__dict__["_store_result_script"] = Mock(return_value=[error])

        with pytest.raises(exceptions.ResponseError, match="WRONGTYPE"):
            self.b.store_result(uuid(), 42, states.SUCCESS)
        assert "Dropped duplicate result write" not in caplog.text

    def test_a_value_too_large_is_refused_with_the_task_named(self):
        task_id = uuid()
        with patch.object(self.Backend, "_MAX_STR_VALUE_SIZE", 10), pytest.raises(BackendStoreError) as exc_info:
            self.b.store_result(task_id, "x" * 100, states.SUCCESS)
        assert exc_info.value.task_id == task_id
        assert exc_info.value.state == states.SUCCESS

    def test_a_serializer_the_script_cannot_read_reads_first(self):
        b = self.Backend(app=self.app, serializer="pickle")
        task_id = uuid()
        b.store_result(task_id, "done", states.SUCCESS)
        b.store_result(task_id, "late", states.STARTED)
        b.client.register_script.assert_not_called()
        assert b.get_task_meta(task_id, cache=False)["result"] == "done"


class test_RedisBackend_astore_result:
    """Which stored state a later async write is allowed to replace."""

    def setup_method(self):
        from celery.backends.valkey_redis import RedisBackend

        class _RedisBackend(RedisBackend):
            redis = redis

            def _create_async_client(self_inner, **params):
                return _AsyncRedis(self_inner.client)

        self.Backend = _RedisBackend
        self.b = _RedisBackend(app=self.app)

    def _stub_script(self, return_value):
        script = AsyncMock(return_value=[return_value])
        self.Backend._astore_result_script = script
        return script

    async def test_success_is_the_only_state_the_lua_guards(self):
        script = self._stub_script(None)

        await self.b._astore_result(uuid(), 1, states.FAILURE)

        assert script.await_args.kwargs["args"][2:] == [1, states.SUCCESS]

    async def test_write_dropped_by_the_lua_is_logged(self, caplog):
        self._stub_script(b"SUCCESS")
        task_id = uuid()

        with caplog.at_level(logging.ERROR, logger="celery.backends.valkey_redis"):
            await self.b._astore_result(task_id, 1, states.FAILURE)

        assert "Dropped duplicate result write for task %s" % task_id in caplog.text

    async def test_stored_success_survives_a_later_state(self):
        b = self.Backend(app=self.app, serializer="pickle")
        task_id = uuid()

        await b.astore_result(task_id, "done", states.SUCCESS)
        await b.astore_result(task_id, "late", states.STARTED)

        assert (await b.aget_task_meta(task_id, cache=False))["result"] == "done"

    async def test_stored_failure_is_replaced_by_a_later_state(self):
        b = self.Backend(app=self.app, serializer="pickle")
        task_id = uuid()

        await b.astore_result(task_id, KeyError("boom"), states.FAILURE)
        await b.astore_result(task_id, "done", states.SUCCESS)

        meta = await b.aget_task_meta(task_id, cache=False)
        assert meta["status"] == states.SUCCESS
        assert meta["result"] == "done"

    async def test_stored_revoked_is_replaced_by_a_later_state(self):
        b = self.Backend(app=self.app, serializer="pickle")
        task_id = uuid()

        await b.astore_result(task_id, TaskRevokedError("gone"), states.REVOKED)
        await b.astore_result(task_id, KeyError("boom"), states.FAILURE)

        assert (await b.aget_task_meta(task_id, cache=False))["status"] == states.FAILURE

    @pytest.mark.parametrize("serializer", ["json", "pickle"])
    async def test_a_failed_result_expires_after_result_failure_expires(self, serializer):
        self.app.conf.result_failure_expires = 60
        b = self.Backend(app=self.app, serializer=serializer)

        await b.astore_result("tid-failed", KeyError("boom"), states.FAILURE)
        await b.astore_result("tid-done", "done", states.SUCCESS)

        assert b.client.expiry[b.get_key_for_task("tid-failed")] == 60
        assert b.client.expiry[b.get_key_for_task("tid-done")] == 86400

    async def test_a_revoke_guards_against_every_finished_state(self):
        script = self._stub_script(None)

        await self.b._astore_result(uuid(), "revoked", states.REVOKED)

        assert script.await_args.kwargs["args"][2:] == [len(states.READY_STATES), *sorted(states.READY_STATES)]

    async def test_a_worker_revoke_leaves_a_task_started_after_its_check(self):
        task_id = uuid()
        await self.b.astore_result(task_id, None, states.STARTED)
        state = Mock()
        state.app.backend = self.b
        stale_read = AsyncMock(return_value={"status": states.PENDING, "result": None})
        try:
            with patch.object(self.b, "_aget_task_meta_for", stale_read):
                control.revoke(state, task_id)
                await asyncio.gather(*tuple(background._running))
        finally:
            worker_state.revoked.discard(task_id)

        assert self.b.get_task_meta(task_id, cache=False)["status"] == states.STARTED

    async def test_a_stored_success_survives_a_later_state_when_compressed(self):
        self.app.conf.result_compression = "gzip"
        b = self.Backend(app=self.app)
        task_id = uuid()

        await b.astore_result(task_id, "done", states.SUCCESS)
        await b.astore_result(task_id, "late", states.STARTED)

        assert (await b.aget_task_meta(task_id, cache=False))["result"] == "done"

    async def test_a_late_revoke_leaves_a_stored_failure_alone(self):
        b = self.Backend(app=self.app, serializer="pickle")
        task_id = uuid()

        await b.astore_result(task_id, KeyError("boom"), states.FAILURE)
        await b.astore_result(task_id, TaskRevokedError("gone"), states.REVOKED)

        assert (await b.aget_task_meta(task_id, cache=False))["status"] == states.FAILURE


class test_RedisBackend_astore_batched:
    """The results stored in one pass of the event loop share one script call."""

    def setup_method(self):
        from celery.backends.valkey_redis import RedisBackend

        class _RedisBackend(RedisBackend):
            redis = redis

            def _create_async_client(self_inner, **params):
                return _AsyncRedis(self_inner.client)

        self.b = _RedisBackend(app=self.app)

    def _spy_script(self, **kwargs):
        script = AsyncMock(wraps=self.b._astore_result_script, **kwargs)
        type(self.b)._astore_result_script = script
        return script

    async def _result(self, task_id):
        return (await self.b.aget_task_meta(task_id, cache=False))["result"]

    @pytest.mark.parametrize("task_factory", [None, asyncio.eager_task_factory])
    async def test_results_stored_together_share_one_script_call(self, task_factory):
        # A script call per result was a round trip per task, the largest
        # single cost of a loop worker.
        asyncio.get_running_loop().set_task_factory(task_factory)
        script = self._spy_script()
        task_ids = [uuid() for _ in range(3)]

        await asyncio.gather(*(self.b.astore_result(t, i, states.SUCCESS) for i, t in enumerate(task_ids)))

        assert script.await_count == 1
        assert [await self._result(t) for t in task_ids] == [0, 1, 2]

    async def test_a_result_stored_after_a_batch_went_out_opens_the_next(self):
        script = self._spy_script()

        await self.b.astore_result(uuid(), 1, states.SUCCESS)
        await self.b.astore_result(uuid(), 2, states.SUCCESS)

        assert script.await_count == 2
        assert self.b._store_batches == {}
        assert not self.b._store_flushes

    async def test_each_write_is_judged_on_its_own(self, caplog):
        done, other = uuid(), uuid()
        await self.b.astore_result(done, "done", states.SUCCESS)

        with caplog.at_level(logging.ERROR, logger="celery.backends.valkey_redis"):
            await asyncio.gather(
                self.b.astore_result(done, KeyError("boom"), states.FAILURE),
                self.b.astore_result(other, "fine", states.SUCCESS),
            )

        assert await self._result(done) == "done"
        assert await self._result(other) == "fine"
        assert f"Dropped duplicate result write for task {done}" in caplog.text
        assert other not in caplog.text

    @pytest.mark.parametrize(
        ("first", "second", "stored"),
        [
            ((states.SUCCESS, "done"), (states.STARTED, "late"), "done"),
            ((states.STARTED, "early"), (states.SUCCESS, "done"), "done"),
        ],
    )
    async def test_writes_to_one_key_in_a_batch_keep_their_order(self, first, second, stored):
        task_id = uuid()

        await asyncio.gather(
            self.b.astore_result(task_id, first[1], first[0]),
            self.b.astore_result(task_id, second[1], second[0]),
        )

        assert await self._result(task_id) == stored

    async def test_every_write_in_a_failed_batch_sees_the_error(self):
        self._spy_script(side_effect=ConnectionError("gone"))

        results = await asyncio.gather(
            self.b._astore_result(uuid(), 1, states.SUCCESS),
            self.b._astore_result(uuid(), 2, states.SUCCESS),
            return_exceptions=True,
        )

        assert [type(r) for r in results] == [ConnectionError, ConnectionError]
        assert self.b._store_batches == {}

    async def test_a_write_the_script_failed_fails_only_its_own_task(self):
        pytest.importorskip("redis")
        error = exceptions.ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
        self._spy_script(return_value=[None, error])

        results = await asyncio.gather(
            self.b.astore_result(uuid(), 1, states.SUCCESS),
            self.b.astore_result(uuid(), 2, states.SUCCESS),
            return_exceptions=True,
        )

        assert results == [1, error]

    async def test_a_batch_holds_at_most_max_store_batch_writes(self):
        from celery.backends.valkey_redis import MAX_STORE_BATCH

        script = self._spy_script()

        await asyncio.gather(*(self.b.astore_result(uuid(), i, states.SUCCESS) for i in range(MAX_STORE_BATCH + 1)))

        assert [len(c.kwargs["keys"]) for c in script.await_args_list] == [MAX_STORE_BATCH, 1]

    async def test_a_large_result_is_not_bundled_with_others(self):
        # One command carrying many large results is one Redis has to buffer
        # whole, so a write that would take the batch past the size ceiling
        # opens a batch of its own.
        from celery.backends import valkey_redis

        script = self._spy_script()
        with patch.object(valkey_redis, "MAX_STORE_BATCH_SIZE", 1000):
            await asyncio.gather(
                self.b.astore_result(uuid(), 1, states.SUCCESS),
                self.b.astore_result(uuid(), 2, states.SUCCESS),
                self.b.astore_result(uuid(), "x" * 2000, states.SUCCESS),
            )

        assert [len(c.kwargs["keys"]) for c in script.await_args_list] == [2, 1]

    async def test_a_cancelled_write_leaves_the_rest_of_its_batch_alone(self):
        first_id, second_id = uuid(), uuid()
        first = asyncio.create_task(self.b.astore_result(first_id, 1, states.SUCCESS))
        second = asyncio.create_task(self.b.astore_result(second_id, 2, states.SUCCESS))
        await asyncio.sleep(0)  # both have joined the batch
        first.cancel()
        await second

        with pytest.raises(asyncio.CancelledError):
            await first
        # The write was on its way with the batch, so it lands all the same.
        assert await self._result(first_id) == 1
        assert await self._result(second_id) == 2


class test_RedisBackend_await_for:
    """Polling for a single result over the native async client."""

    def setup_method(self):
        from celery.backends.valkey_redis import RedisBackend

        class _RedisBackend(RedisBackend):
            redis = redis

            def _create_async_client(self_inner, **params):
                return _AsyncRedis(self_inner.client)

        self.b = _RedisBackend(app=self.app)

    async def test_ready_result_is_returned(self):
        tid = uuid()
        self.b.store_result(tid, 7, states.SUCCESS)

        assert (await self.b.await_for(tid, timeout=1))["result"] == 7

    async def test_timeout_is_not_rounded_up_to_a_poll_interval(self):
        started = time.monotonic()

        with pytest.raises(TimeoutError):
            await self.b.await_for(uuid(), timeout=0.05, interval=10)

        assert time.monotonic() - started < 5

    async def test_await_for_pending_forwards_on_message(self):
        seen = []

        with pytest.raises(TimeoutError):
            await self.b.await_for_pending(
                self.app.AsyncResult(uuid()), timeout=0.05, interval=0.01, on_message=seen.append
            )

        assert seen
        assert {meta["status"] for meta in seen} == {states.PENDING}


class test_RedisBackend_aget_many:
    """Polling for several results at once over the native async client."""

    def setup_method(self):
        from celery.backends.valkey_redis import RedisBackend

        class _RedisBackend(RedisBackend):
            redis = redis

            def _create_async_client(self_inner, **params):
                return _AsyncRedis(self_inner.client)

        self.b = _RedisBackend(app=self.app)

    async def test_a_group_result_calls_its_callback(self):
        ids = [uuid(), UUID(uuid())]
        result = self.app.GroupResult(uuid(), [self.app.AsyncResult(tid, backend=self.b) for tid in ids])
        for child in result:
            self.b.store_result(child.id, "x", states.SUCCESS)
        callback = Mock()
        result.then(callback)

        await self.b.aiter_native(result, timeout=1)

        callback.assert_called_once_with(result)

    @pytest.mark.timeout(30)
    async def test_raises_at_once_on_a_timeout_of_zero(self):
        started = time.monotonic()

        with pytest.raises(TimeoutError):
            await self.b.aget_many([uuid()], timeout=0, interval=10)

        assert time.monotonic() - started < 5

    @pytest.mark.timeout(30)
    async def test_does_not_sleep_past_the_deadline(self):
        started = time.monotonic()

        with pytest.raises(TimeoutError):
            await self.b.aget_many([uuid()], timeout=0.05, interval=10)

        assert time.monotonic() - started < 5

    @pytest.mark.timeout(30)
    async def test_returns_every_ready_result_on_a_spent_budget(self):
        ids = [uuid() for _ in range(3)]

        def results_arrive():
            for i, tid in enumerate(ids):
                self.b.store_result(tid, i, states.SUCCESS)

        with patch("celery.backends.base.time", Mock(monotonic=lambda: 0.0)):
            results = await self.b.aget_many(ids, timeout=0.01, interval=0.01, on_interval=results_arrive)

        assert len(results) == 3

    async def test_counts_the_backend_request_against_the_timeout(self):
        clock = [0.0]
        amget = self.b.amget

        async def slow_amget(keys):
            clock[0] += 1.0
            return await amget(keys)

        with (
            patch("celery.backends.base.time", Mock(monotonic=lambda: clock[0])),
            patch("celery.backends.base.asyncio.sleep", AsyncMock()),
            patch.object(self.b, "amget", side_effect=slow_amget) as polls,
            pytest.raises(TimeoutError),
        ):
            await self.b.aget_many([uuid()], timeout=2, interval=0.5)

        assert polls.call_count == 2

    async def test_counts_a_slow_on_interval_against_the_timeout(self):
        clock = [0.0]

        def slow_callback():
            clock[0] += 5.0

        with (
            patch("celery.backends.base.time", Mock(monotonic=lambda: clock[0])),
            patch("celery.backends.base.asyncio.sleep", AsyncMock()) as sleep,
            pytest.raises(TimeoutError),
        ):
            await self.b.aget_many([uuid()], timeout=2, interval=0.5, on_interval=slow_callback)

        sleep.assert_not_called()

    async def test_does_not_sleep_after_the_last_iteration(self):
        with patch("celery.backends.base.asyncio.sleep", AsyncMock()) as sleep:
            assert await self.b.aget_many([uuid()], interval=10, max_iterations=1) == []

        sleep.assert_not_called()


class test_RedisBackend_async_groups:
    """Group save/restore over the native async client."""

    def setup_method(self):
        from celery.backends.valkey_redis import RedisBackend

        class _RedisBackend(RedisBackend):
            redis = redis

            def _create_async_client(self_inner, **params):
                return _AsyncRedis(self_inner.client)

        self.b = _RedisBackend(app=self.app)

    def _group(self, gid, size=2):
        return self.app.GroupResult(gid, [self.app.AsyncResult(uuid()) for _ in range(size)])

    async def test_asave_group_then_arestore_group(self):
        gid = uuid()
        saved = self._group(gid, size=3)

        assert await self.b.asave_group(gid, saved) is saved

        restored = await self.b.arestore_group(gid, cache=False)
        assert isinstance(restored, GroupResult)
        assert restored.id == gid
        assert [r.id for r in restored.results] == [r.id for r in saved.results]

    async def test_arestore_group_missing_group(self):
        assert await self.b.arestore_group(uuid()) is None

    async def test_adelete_group_removes_the_group(self):
        gid = uuid()
        await self.b.asave_group(gid, self._group(gid))

        await self.b.adelete_group(gid)

        assert await self.b.arestore_group(gid) is None

    async def test_arestore_group_reads_what_the_sync_path_saved(self):
        gid = uuid()
        saved = self._group(gid)
        self.b.save_group(gid, saved)

        restored = await self.b.arestore_group(gid, cache=False)

        assert [r.id for r in restored.results] == [r.id for r in saved.results]

    async def test_restore_group_reads_what_the_async_path_saved(self):
        gid = uuid()
        saved = self._group(gid)
        await self.b.asave_group(gid, saved)

        restored = self.b.restore_group(gid)

        assert [r.id for r in restored.results] == [r.id for r in saved.results]

    async def test_arestore_group_caches_the_meta_the_sync_path_expects(self):
        gid = uuid()
        saved = self._group(gid)
        await self.b.asave_group(gid, saved)

        await self.b.arestore_group(gid)
        assert self.b.restore_group(gid).id == gid


class test_RedisBackend_aon_chord_part_return:
    """Coverage for the async chord-part-return path."""

    def setup_method(self):
        from celery.backends.valkey_redis import RedisBackend

        class _RedisBackend(RedisBackend):
            redis = redis

            def _create_async_client(self_inner, **params):
                return _AsyncRedis(self_inner.client)

        self.b = _RedisBackend(app=self.app)

    def _make_request(self, tid, group_id, group_index, chord_callback):
        request = Mock(name=f"request-{tid}")
        request.id = tid
        request.group = group_id
        request.group_index = group_index
        request.chord = chord_callback
        return request

    async def test_redelivery_idempotent(self):
        callback_sig = Mock(name="callback")
        callback_sig.adelay = AsyncMock()
        gid = "gid-async"
        self.b.set_chord_size(gid, 2)

        with patch("celery.backends.valkey_redis.maybe_signature", return_value=callback_sig):
            with patch("celery.result.GroupResult.restore", return_value=None):
                req0 = self._make_request("tid0", gid, 0, callback_sig)
                req1 = self._make_request("tid1", gid, 1, callback_sig)

                await self.b.aon_chord_part_return(req0, states.SUCCESS, 10)
                callback_sig.adelay.assert_not_called()

                await self.b.aon_chord_part_return(req0, states.SUCCESS, 11)
                await self.b.aon_chord_part_return(req0, states.SUCCESS, 12)
                callback_sig.adelay.assert_not_called()

                await self.b.aon_chord_part_return(req1, states.SUCCESS, 20)
                callback_sig.adelay.assert_called_once_with([12, 20])

    async def test_results_ordered_by_group_index(self):
        # Tasks complete out of order; final list must be ordered by group_index.
        callback_sig = Mock(name="callback")
        callback_sig.adelay = AsyncMock()
        gid = "gid-async-order"
        self.b.set_chord_size(gid, 3)

        with patch("celery.backends.valkey_redis.maybe_signature", return_value=callback_sig):
            with patch("celery.result.GroupResult.restore", return_value=None):
                reqs = [self._make_request(f"tid{i}", gid, i, callback_sig) for i in range(3)]
                # Complete in the order 2, 0, 1.
                await self.b.aon_chord_part_return(reqs[2], states.SUCCESS, "two")
                await self.b.aon_chord_part_return(reqs[0], states.SUCCESS, "zero")
                await self.b.aon_chord_part_return(reqs[1], states.SUCCESS, "one")
                callback_sig.adelay.assert_called_once_with(["zero", "one", "two"])

    async def test_no_gid_or_tid_returns_none(self):
        request = Mock(name="request")
        request.id = request.group = request.group_index = None
        assert await self.b.aon_chord_part_return(request, states.SUCCESS, 10) is None

    @pytest.mark.parametrize("is_async", [False, True])
    async def test_header_with_a_group_completes_after_its_stored_results_expired(self, is_async):
        self.app._backend_cache = self.b
        gid = uuid()
        callback_sig = Mock(name="callback", adelay=AsyncMock())
        nested = self.app.GroupResult(uuid(), [self.app.AsyncResult("tid0"), self.app.AsyncResult("tid1")])
        self.b.apply_chord((gid, [nested, self.app.AsyncResult("tid2")]), callback_sig)
        self.b.set_chord_size(gid, 3)

        with patch("celery.backends.valkey_redis.maybe_signature", return_value=callback_sig):
            for index in (2, 0, 1):
                request = self._make_request(f"tid{index}", gid, index, callback_sig)
                if is_async:
                    await self.b.aon_chord_part_return(request, states.SUCCESS, index)
                else:
                    self.b.on_chord_part_return(request, states.SUCCESS, index)

        publish = callback_sig.adelay if is_async else callback_sig.delay
        publish.assert_called_once_with([[0, 1], 2])

    async def test_tasks_added_to_a_header_with_groups_come_after_them(self):
        self.app._backend_cache = self.b
        gid = uuid()
        callback_sig = Mock(name="callback", adelay=AsyncMock())
        nested = self.app.GroupResult(uuid(), [self.app.AsyncResult("tid0"), self.app.AsyncResult("tid0")])
        empty = self.app.GroupResult(uuid(), [], parent=self.app.AsyncResult("tid1"))
        self.b.apply_chord((gid, [nested, empty]), callback_sig)
        self.b.set_chord_size(gid, 3)

        with patch("celery.backends.valkey_redis.maybe_signature", return_value=callback_sig):
            for index in (2, 1, 0):
                request = self._make_request(f"tid{index}", gid, index, callback_sig)
                await self.b.aon_chord_part_return(request, states.SUCCESS, index)

        callback_sig.adelay.assert_called_once_with([[0, 0], [], 2])

    @contextmanager
    def _chord(self, gid, size):
        callback_sig = Mock(name="callback")
        callback_sig.adelay = AsyncMock()
        self.b.set_chord_size(gid, size)
        requests = [self._make_request(f"tid{i}", gid, i, callback_sig) for i in range(size)]
        with (
            patch("celery.backends.valkey_redis.maybe_signature", return_value=callback_sig),
            patch("celery.result.GroupResult.restore", return_value=None),
        ):
            yield requests, callback_sig

    async def test_same_task_at_two_header_indexes(self):
        with self._chord("gid-twice", 2) as ((request, _), callback_sig):
            await self.b.aon_chord_part_return(request, states.SUCCESS, 10)
            request.group_index = 1
            await self.b.aon_chord_part_return(request, states.SUCCESS, 10)
        callback_sig.adelay.assert_called_once_with([10, 10])

    async def test_copy_of_the_last_task_during_dispatch(self):
        copies = []
        with self._chord("gid-copy", 2) as ((first, last), callback_sig):

            async def redeliver_last(resl):
                if callback_sig.adelay.await_count == 1:
                    copies.append(asyncio.create_task(self.b.aon_chord_part_return(last, states.SUCCESS, 20)))
                    await asyncio.sleep(0.02)

            callback_sig.adelay.side_effect = redeliver_last
            await self.b.aon_chord_part_return(first, states.SUCCESS, 10)
            await self.b.aon_chord_part_return(last, states.SUCCESS, 20)
            await asyncio.gather(*copies)
        callback_sig.adelay.assert_awaited_once_with([10, 20])
        keyspace = self.b.client.keyspace
        assert self.b.get_key_for_group("gid-copy", ".j") not in keyspace
        assert keyspace[self.b.get_key_for_group("gid-copy", ".c")] == "done"

    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize("other_worker", ["finished", "still at it", "died"])
    async def test_a_chord_claimed_by_another_worker_is_sent_only_if_that_worker_died(
        self, is_async, other_worker, monkeypatch
    ):
        self.app.conf.result_chord_join_timeout = 60
        if other_worker == "still at it":
            monkeypatch.setattr(valkey_redis, "CHORD_CLAIM_WAIT", 0.01)
        ckey = self.b.get_key_for_group("gid-claimed", ".c")
        keyspace = self.b.client.keyspace
        with self._chord("gid-claimed", 1) as ((last,), callback_sig):
            keyspace[ckey] = "other-worker"
            if is_async:
                copy = asyncio.ensure_future(self.b.aon_chord_part_return(last, states.SUCCESS, 20))
            else:
                copy = asyncio.ensure_future(asyncio.to_thread(self.b.on_chord_part_return, last, states.SUCCESS, 20))
            await asyncio.sleep(0.02)
            if other_worker == "finished":
                keyspace[ckey] = "done"
            elif other_worker == "died":
                del keyspace[ckey]
            try:
                await asyncio.wait_for(copy, 5)
            finally:
                keyspace[ckey] = "done"
        publish = callback_sig.adelay if is_async else callback_sig.delay
        assert publish.call_count == (1 if other_worker == "died" else 0)

    @pytest.mark.parametrize(("is_async", "cancelled"), [(False, False), (True, False), (True, True)])
    async def test_a_short_claim_is_renewed_until_the_body_is_sent(self, is_async, cancelled, monkeypatch):
        monkeypatch.setattr(valkey_redis, "CHORD_CLAIM_RENEWAL", 0.001)
        self.app.conf.result_chord_join_timeout = 60
        ckey = self.b.get_key_for_group("gid-slow", ".c")
        client = self.b.client
        extend, leases = client.extend_chord_claim, []
        publishing, renewed = threading.Event(), threading.Event()
        outages = iter([True])

        def extend_chord_claim(keys, args):
            if publishing.is_set() and next(outages, False):
                raise self.b.connection_errors[0]("connection lost")
            leases.append((args[1], publishing.is_set()))
            if leases.count((args[1], True)) == 3:
                renewed.set()
            return extend(keys, args)

        def publish(results):
            publishing.set()
            renewed.wait(5)

        async def apublish(results):
            await asyncio.to_thread(publish, results)
            if cancelled:
                raise asyncio.CancelledError

        client.extend_chord_claim = extend_chord_claim
        with self._chord("gid-slow", 1) as ((request,), callback_sig):
            callback_sig.delay.side_effect = publish
            callback_sig.adelay.side_effect = apublish
            if is_async:
                sent = self.b.aon_chord_part_return(request, states.SUCCESS, 10)
            else:
                sent = asyncio.to_thread(self.b.on_chord_part_return, request, states.SUCCESS, 10)
            await asyncio.gather(sent, return_exceptions=True)

        assert renewed.is_set()
        assert max(lease for lease, _ in leases) < 10
        await asyncio.sleep(0.02)
        assert client.keyspace.get(ckey) == (None if cancelled else "done")

    async def test_claim_lost_during_the_join(self):
        ckey = self.b.get_key_for_group("gid-lost", ".c")
        client = self.b.async_client
        hvals = client.hvals

        async def take_over(key):
            self.b.client.keyspace[ckey] = "other-worker"
            return await hvals(key)

        with self._chord("gid-lost", 1) as ((request,), callback_sig), patch.object(client, "hvals", take_over):
            await self.b.aon_chord_part_return(request, states.SUCCESS, 10)
        callback_sig.adelay.assert_not_called()
        assert self.b.client.keyspace[ckey] == "other-worker"

    async def test_copy_of_a_task_after_the_chord_failed(self):
        with (
            self._chord("gid-failed", 2) as ((first, last), callback_sig),
            patch.object(self.b, "chord_error_from_stack") as fail,
        ):
            await self.b.aon_chord_part_return(first, states.FAILURE, KeyError(10))
            await self.b.aon_chord_part_return(last, states.SUCCESS, 20)
            fail.assert_called_once()
            keyspace = self.b.client.keyspace
            assert self.b.get_key_for_group("gid-failed", ".j") in keyspace
            await self.b.aon_chord_part_return(last, states.SUCCESS, 20)
        fail.assert_called_once()
        callback_sig.adelay.assert_not_called()
        assert self.b.get_key_for_group("gid-failed", ".s") not in keyspace
        assert keyspace[self.b.get_key_for_group("gid-failed", ".c")] == "done"

    async def test_a_chord_is_failed_off_the_loop(self):
        loops = []

        def fail(callback, exc):
            loops.append(asyncio._get_running_loop())

        with (
            self._chord("gid-off-loop", 1) as ((request,), _),
            patch.object(self.b, "chord_error_from_stack", side_effect=fail),
        ):
            await self.b.aon_chord_part_return(request, states.FAILURE, KeyError(10))
        assert loops == [None]

    async def test_a_chord_cancelled_before_its_body_is_sent_can_still_be_failed(self):
        with (
            self._chord("gid-cancelled", 1) as ((request,), callback_sig),
            patch.object(self.b, "chord_error_from_stack") as fail,
        ):
            callback_sig.adelay.side_effect = asyncio.CancelledError
            with pytest.raises(asyncio.CancelledError):
                await self.b.aon_chord_part_return(request, states.SUCCESS, 10)
            self.b.on_chord_part_return(request, states.FAILURE, KeyError(10))
        fail.assert_called_once()

    def _lose_connection_at(self, nth_call, lost):
        client, async_client = self.b.client, self.b.async_client
        calls = itertools.count()

        def lossy(call):
            def run(*args, **kwargs):
                hit = next(calls) == nth_call
                reply = None if hit and lost == "request" else call(*args, **kwargs)
                if hit:
                    raise self.b.connection_errors[0]("connection lost")
                return reply

            return run

        register_script = client.register_script
        client.register_script = lambda script: lossy(register_script(script))
        for name in ("delete", "set", "hset", "hvals"):
            setattr(client, name, lossy(getattr(client, name)))
            setattr(async_client, name, AsyncMock(side_effect=getattr(client, name)))

    @pytest.mark.parametrize("variant", ["sync", "async"])
    @pytest.mark.parametrize("lost", ["request", "reply"])
    @pytest.mark.parametrize("nth_call", range(4), ids=["reset", "reopen", "size", "add"])
    async def test_a_chord_is_sent_and_extended_when_one_call_loses_its_connection(self, variant, lost, nth_call):
        self._lose_connection_at(nth_call, lost)

        self.b.apply_chord(("gid", [self.app.AsyncResult("header-task")]), self.app.signature("body"))
        if variant == "sync":
            self.b.set_chord_size("gid", 1)
        else:
            await self.b.aset_chord_size("gid", 1)
        self.b.add_to_chord("gid", self.app.AsyncResult("added-task"))

        keyspace = self.b.client.keyspace
        assert keyspace[self.b.get_key_for_group("gid", ".s")] == 1
        assert keyspace[self.b.get_key_for_group("gid", ".t")] == 1

    @pytest.mark.parametrize("variant", ["sync", "async"])
    @pytest.mark.parametrize("lost", ["request", "reply"])
    @pytest.mark.parametrize(
        "nth_call", range(7), ids=["reopen", "size", "record", "claim", "read", "extend", "release"]
    )
    async def test_a_chord_body_is_sent_once_when_one_call_loses_its_connection(self, caplog, variant, lost, nth_call):
        client = self.b.client
        with self._chord("gid-lossy", 1) as ((request,), callback_sig):
            self._lose_connection_at(nth_call, lost)
            token = _store_retry.set((10.0, None))
            try:
                if variant == "sync":
                    self.b.set_chord_size("gid-lossy", 1)
                    self.b.on_chord_part_return(request, states.SUCCESS, 10)
                else:
                    await self.b.aset_chord_size("gid-lossy", 1)
                    await self.b.aon_chord_part_return(request, states.SUCCESS, 10)
            finally:
                _store_retry.reset(token)

        publish = callback_sig.delay if variant == "sync" else callback_sig.adelay
        publish.assert_called_once_with([10])
        assert client.keyspace[self.b.get_key_for_group("gid-lossy", ".c")] == "done"
        assert self.b.get_key_for_group("gid-lossy", ".j") not in client.keyspace
        assert "lost its dispatch claim" not in caplog.text

    async def test_chord_applied_again(self):
        with self._chord("gid-again", 1) as ((request,), callback_sig):
            await self.b.aon_chord_part_return(request, states.SUCCESS, 10)
            await self.b.aset_chord_size("gid-again", 1)
            await self.b.aon_chord_part_return(request, states.SUCCESS, 11)
        assert callback_sig.adelay.await_args_list == [call([10]), call([11])]

    async def test_keys_expire_after_result_chord_expires(self):
        self.app.conf.result_chord_expires = 60
        self.setup_method()
        with self._chord("gid-ttl", 2) as ((first, _), _callback_sig):
            await self.b.aset_chord_size("gid-ttl", 2)
            await self.b.aon_chord_part_return(first, states.SUCCESS, 10)
        expiry = self.b.client.expiry
        for suffix in (".j", ".t", ".s"):
            assert expiry[self.b.get_key_for_group("gid-ttl", suffix)] == 60
        assert expiry[self.b.get_key_for_group("gid-ttl")] == 86400


class test_SentinelBackend:
    def get_backend(self):
        from celery.backends.valkey_redis import SentinelBackend

        class _SentinelBackend(SentinelBackend):
            redis = redis
            sentinel = sentinel

        return _SentinelBackend

    def get_E_LOST(self):
        from celery.backends.valkey_redis import E_LOST

        return E_LOST

    def setup_method(self):
        self.Backend = self.get_backend()
        self.E_LOST = self.get_E_LOST()
        self.b = self.Backend(app=self.app)

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_reduce(self):
        pytest.importorskip("redis")

        from celery.backends.valkey_redis import SentinelBackend

        x = SentinelBackend(app=self.app)
        assert loads(dumps(x))

    def test_finds_sentinel_when_the_parent_package_lost_the_attribute(self):
        redis_module = pytest.importorskip("redis")
        import redis.sentinel as redis_sentinel

        from celery.backends.valkey_redis import SentinelBackend

        # What a retried `import redis` leaves after an interrupted first one:
        # the submodule is cached, the new parent package has no attribute for it.
        reimported = types.ModuleType("redis")
        reimported.__dict__.update({k: v for k, v in vars(redis_module).items() if k not in {"sentinel", "__name__"}})

        class _SentinelBackend(SentinelBackend):
            redis = reimported

        assert _SentinelBackend(app=self.app).sentinel is redis_sentinel

    def test_no_redis(self):
        with patch("celery.backends.valkey_redis.resolve_lib", side_effect=ImportError):
            self.Backend.redis = None
            with pytest.raises(ImproperlyConfigured):
                self.Backend(app=self.app)

    def test_url(self):
        self.app.conf.redis_socket_timeout = 30.0
        self.app.conf.redis_socket_connect_timeout = 100.0
        x = self.Backend(
            "sentinel://:test@github.com:123/1;sentinel://:test@github.com:124/1",
            app=self.app,
        )
        assert x.connparams
        assert "host" not in x.connparams
        assert x.connparams["db"] == 1
        assert "port" not in x.connparams
        assert x.connparams["password"] == "test"
        assert len(x.connparams["hosts"]) == 2
        expected_hosts = ["github.com", "github.com"]
        found_hosts = [cp["host"] for cp in x.connparams["hosts"]]
        assert found_hosts == expected_hosts

        expected_ports = [123, 124]
        found_ports = [cp["port"] for cp in x.connparams["hosts"]]
        assert found_ports == expected_ports

        expected_passwords = ["test", "test"]
        found_passwords = [cp["password"] for cp in x.connparams["hosts"]]
        assert found_passwords == expected_passwords

        expected_dbs = [1, 1]
        found_dbs = [cp["db"] for cp in x.connparams["hosts"]]
        assert found_dbs == expected_dbs

        # By default passwords should be sanitized
        display_url = x.as_uri()
        assert "test" not in display_url
        # We can choose not to sanitize with the `include_password` argument
        unsanitized_display_url = x.as_uri(include_password=True)
        assert unsanitized_display_url == x.url
        # or to explicitly sanitize
        forcibly_sanitized_display_url = x.as_uri(include_password=False)
        assert forcibly_sanitized_display_url == display_url

    def test_get_sentinel_instance(self):
        x = self.Backend(
            "sentinel://:test@github.com:123/1;sentinel://:test@github.com:124/1",
            app=self.app,
        )
        sentinel_instance = x._get_sentinel_instance(**x.connparams)
        assert sentinel_instance.sentinel_kwargs == {}
        assert sentinel_instance.connection_kwargs["db"] == 1
        assert sentinel_instance.connection_kwargs["password"] == "test"
        assert len(sentinel_instance.sentinels) == 2

    def test_get_pool(self):
        x = self.Backend(
            "sentinel://:test@github.com:123/1;sentinel://:test@github.com:124/1",
            app=self.app,
        )
        pool = x._get_pool(**x.connparams)
        assert pool

    def test_url_with_acl_credentials(self):
        # An ACL-protected setup authenticates with a username as well, and it
        # has to reach connparams alongside the password (upstream 9f0a61c61).
        x = self.Backend(
            "sentinel://myuser:mypass@github.com:123/1;sentinel://myuser:mypass@github.com:124/1",
            app=self.app,
        )
        assert x.connparams["username"] == "myuser"
        assert x.connparams["password"] == "mypass"
        assert [cp["username"] for cp in x.connparams["hosts"]] == ["myuser", "myuser"]

    @pytest.mark.parametrize(
        "url,expected",
        [
            ("sentinel://myuser:mypass@github.com:123/1", {"username": "myuser", "password": "mypass"}),
            ("sentinel://:mypass@github.com:123/1", {"password": "mypass"}),
            # `redis_password` defaults to None and reaches the per-host params
            # through `defaults`, so the key is always there -- an explicit
            # password=None is what redis-py defaults to anyway.
            ("sentinel://github.com:123/1", {"password": None}),
        ],
        ids=["acl", "password-only", "anonymous"],
    )
    def test_get_pool_passes_credentials_to_the_master(self, url, expected):
        # `master_for()` opens a *new* connection to the master, so the
        # credentials the sentinel itself was given do not carry over -- they
        # have to be handed over explicitly (upstream 9f0a61c61).
        x = self.Backend(url, app=self.app)
        x._get_sentinel_instance = Mock(name="_get_sentinel_instance")

        x._get_pool(**x.connparams)

        assert x._get_sentinel_instance.return_value.master_for.call_args.kwargs == expected

    def test_backend_ssl(self):
        pytest.importorskip("redis")

        from celery.backends.valkey_redis import SentinelBackend

        self.app.conf.redis_backend_use_ssl = {
            "ssl_cert_reqs": "CERT_REQUIRED",
            "ssl_ca_certs": "/path/to/ca.crt",
            "ssl_certfile": "/path/to/client.crt",
            "ssl_keyfile": "/path/to/client.key",
        }
        self.app.conf.redis_socket_timeout = 30.0
        self.app.conf.redis_socket_connect_timeout = 100.0
        x = SentinelBackend(
            "sentinel://:bosco@vandelay.com:123//1",
            app=self.app,
        )
        assert x.connparams
        assert len(x.connparams["hosts"]) == 1
        assert x.connparams["hosts"][0]["host"] == "vandelay.com"
        assert x.connparams["hosts"][0]["db"] == 1
        assert x.connparams["hosts"][0]["port"] == 123
        assert x.connparams["hosts"][0]["password"] == "bosco"
        assert x.connparams["socket_timeout"] == 30.0
        assert x.connparams["socket_connect_timeout"] == 100.0
        assert x.connparams["ssl_ca_certs"] == "/path/to/ca.crt"
        assert x.connparams["ssl_certfile"] == "/path/to/client.crt"
        assert x.connparams["ssl_keyfile"] == "/path/to/client.key"
