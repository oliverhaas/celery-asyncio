"""Tests for kombu.connection - async Connection."""

import asyncio
import subprocess
import sys

import pytest

from kombu import Connection
from kombu.connection import TRANSPORT_REGISTRY
from kombu.exceptions import ConnectionError, OperationalError
from kombu.transport.amqp import Transport as AMQPTransport
from kombu.transport.memory import Transport as MemoryTransport
from kombu.utils.eventloop import default_loop_runner


class test_Connection:
    """Tests for Connection class."""

    def test_init_redis(self):
        conn = Connection("redis://localhost:6379")
        assert conn._url == "redis://localhost:6379"
        assert conn._scheme == "redis"
        assert not conn.is_connected
        assert conn.transport is None

    def test_init_memory(self):
        conn = Connection("memory://")
        assert conn._scheme == "memory"

    def test_a_transport_does_without_the_modules_of_the_others(self):
        code = """
import asyncio, sys

sys.modules.update(dict.fromkeys(["fcntl", "aio_pika", "valkey", "redis", "psycopg"]))
from kombu import Connection

async def main():
    async with Connection("memory://") as conn, conn.SimpleQueue("q") as queue:
        await queue.put("x")

asyncio.run(main())
"""
        subprocess.run([sys.executable, "-c", code], check=True, timeout=60)

    def test_init_unsupported_scheme(self):
        with pytest.raises(ValueError, match="Unsupported transport scheme"):
            Connection("ftp://localhost")

    def test_init_default_url(self):
        conn = Connection()
        assert conn._url == "redis://localhost:6379"

    def test_repr(self):
        conn = Connection("memory://")
        r = repr(conn)
        assert "memory://" in r
        assert "connected=False" in r

    def test_connected_alias(self):
        conn = Connection("memory://")
        assert conn.connected is conn.is_connected

    async def test_connect(self):
        conn = Connection("memory://")
        result = await conn.connect()
        assert result is conn
        assert conn.is_connected
        assert conn.transport is not None
        await conn.close()

    async def test_close(self):
        conn = Connection("memory://")
        await conn.connect()
        assert conn.is_connected
        await conn.close()
        assert not conn.is_connected
        assert conn.transport is None

    async def test_close_idempotent(self):
        conn = Connection("memory://")
        await conn.connect()
        await conn.close()
        await conn.close()  # Should not raise

    async def test_channel(self):
        conn = Connection("memory://")
        channel = await conn.channel()
        assert channel is not None
        assert conn.is_connected  # Auto-connected
        await conn.close()

    async def test_default_channel(self):
        conn = Connection("memory://")
        ch1 = await conn.default_channel()
        ch2 = await conn.default_channel()
        assert ch1 is ch2  # Same instance
        await conn.close()

    async def test_context_manager(self):
        async with Connection("memory://") as conn:
            assert conn.is_connected
        assert not conn.is_connected

    async def test_release_alias(self):
        conn = Connection("memory://")
        await conn.connect()
        await conn.release()
        assert not conn.is_connected

    def test_clone(self):
        conn = Connection("memory://", transport_options={"foo": "bar"})
        cloned = conn.clone()
        assert cloned._url == conn._url
        assert cloned._transport_options == conn._transport_options
        assert cloned is not conn

    def test_a_broker_setting_that_belongs_in_the_url_is_rejected(self):
        with pytest.raises(TypeError, match="userid"):
            Connection("memory://", userid="guest")

    @pytest.mark.parametrize(
        ("url", "options", "expected"),
        [
            pytest.param(
                "amqps://me:p%40ss@broker:5673/my%2Fvhost",
                {"heartbeat": 30},
                {
                    "hostname": "broker",
                    "port": 5673,
                    "host": "broker:5673",
                    "userid": "me",
                    "password": "p@ss",
                    "virtual_host": "my/vhost",
                    "ssl": True,
                    "heartbeat": 30,
                    "transport_options": {"heartbeat": 30},
                },
                id="amqps",
            ),
            pytest.param(
                "redis://",
                {},
                {
                    "hostname": "localhost",
                    "port": 6379,
                    "userid": None,
                    "password": None,
                    "virtual_host": "/",
                    "ssl": False,
                    "heartbeat": 0,
                },
                id="redis",
            ),
            pytest.param("memory://", {}, {"port": None, "transport_cls": MemoryTransport}, id="memory"),
        ],
    )
    def test_the_attributes_say_what_the_url_and_the_options_say(self, url, options, expected):
        conn = Connection(url, transport_options=options)
        assert {name: getattr(conn, name) for name in expected} == expected

    def test_clone_override(self):
        conn = Connection("memory://")
        cloned = conn.clone(hostname="redis://localhost")
        assert cloned._url == "redis://localhost"

    async def test_ensure_connection(self):
        conn = Connection("memory://")
        result = await conn.ensure_connection(max_retries=3)
        assert result is conn
        assert conn.is_connected
        await conn.close()

    async def test_ensure_connection_retry_callbacks(self, monkeypatch):
        conn = Connection("memory://")
        calls = []

        async def refuse_once(transport):
            if not calls:
                calls.append("boom")
                raise OSError("broker down")

        monkeypatch.setattr(MemoryTransport, "connect", refuse_once)
        # celery passes `maybe_shutdown` here, which takes no arguments.
        result = await conn.ensure_connection(
            errback=lambda exc, interval: calls.append(("errback", interval)),
            max_retries=3,
            interval_start=0,
            interval_step=0,
            callback=lambda: calls.append("callback"),
        )
        assert result is conn
        assert calls == ["boom", ("errback", 0), "callback"]

    async def test_ensure_connection_caps_the_first_wait_at_interval_max(self, monkeypatch):
        conn = Connection("memory://")
        intervals = []

        async def refuse_once(transport):
            if not intervals:
                raise OSError("broker down")

        monkeypatch.setattr(MemoryTransport, "connect", refuse_once)
        await conn.ensure_connection(lambda exc, interval: intervals.append(interval), interval_max=0.01)

        assert intervals == [0.01]

    async def test_ensure_connection_does_not_retry_a_bad_argument(self, monkeypatch):
        conn = Connection("memory://")
        attempts = []

        async def connect_badly(transport):
            attempts.append(1)
            raise TypeError("unexpected keyword argument 'nope'")

        monkeypatch.setattr(MemoryTransport, "connect", connect_badly)

        with pytest.raises(TypeError):
            await conn.ensure_connection(max_retries=None, interval_start=0, interval_step=0)

        assert attempts == [1]

    async def test_drain_events_timeout(self):
        async with Connection("memory://") as conn:
            # With no consumers and a timeout, should raise TimeoutError
            with pytest.raises(TimeoutError):
                await conn.drain_events(timeout=0.01)

    def test_producer_factory(self):
        conn = Connection("memory://")
        producer = conn.Producer()
        assert producer is not None
        assert producer._connection is conn

    def test_consumer_factory(self):
        from kombu import Queue

        conn = Connection("memory://")
        queue = Queue("test_q")
        consumer = conn.Consumer([queue])
        assert consumer is not None
        assert consumer._connection is conn

    def test_simple_queue_factory(self):
        conn = Connection("memory://")
        sq = conn.SimpleQueue("test")
        assert sq is not None

    def test_connection_errors(self):
        conn = Connection("memory://")
        errors = conn.connection_errors
        assert isinstance(errors, tuple)
        assert all(issubclass(e, Exception) for e in errors)

    async def test_connection_errors_from_transport(self):
        async with Connection("memory://") as conn:
            errors = conn.connection_errors
            assert isinstance(errors, tuple)

    def test_channel_errors(self):
        conn = Connection("memory://")
        errors = conn.channel_errors
        assert isinstance(errors, tuple)
        assert all(issubclass(e, Exception) for e in errors)

    def test_error_tuples_are_the_transports_before_connecting(self):
        from kombu.transport.valkey_redis import Transport

        conn = Connection("redis://localhost:6379")
        assert conn.transport is None
        assert conn.connection_errors == Transport.connection_errors
        assert conn.channel_errors == Transport.channel_errors
        assert conn.resource_locked_errors == Transport.resource_locked_errors

    def test_as_uri(self):
        conn = Connection("redis://user:secret@localhost:6379/0")
        uri = conn.as_uri()
        assert "secret" not in uri
        assert "**" in uri
        assert "localhost" in uri

    def test_as_uri_include_password(self):
        conn = Connection("redis://user:secret@localhost:6379/0")
        uri = conn.as_uri(include_password=True)
        assert "secret" in uri

    async def test_the_password_is_not_in_the_repr_the_info_or_the_log(self, caplog):
        with caplog.at_level("DEBUG", logger="kombu"):
            async with Connection("memory://user:secret@localhost/?password=secret") as conn:
                shown = [repr(conn), str(conn.info()), caplog.text]

        assert ["secret" in text for text in shown] == [False, False, False]
        assert "user:**@localhost" in caplog.text

    def test_as_uri_no_password(self):
        conn = Connection("memory://")
        uri = conn.as_uri()
        assert "memory://" in uri

    def test_info(self):
        conn = Connection("memory://")
        info = conn.info()
        assert isinstance(info, dict)
        assert "transport" in info
        assert info["transport"] == "memory"
        assert "is_connected" in info

    async def test_info_connected(self):
        async with Connection("memory://") as conn:
            info = conn.info()
            assert info["is_connected"] is True
            assert info["driver_type"] == "memory"

    @pytest.mark.parametrize(("transport", "driver_type"), [(MemoryTransport, "memory"), (object, "custom")])
    def test_driver_type_is_known_before_connecting(self, monkeypatch, transport, driver_type):
        monkeypatch.setitem(TRANSPORT_REGISTRY, "custom", transport)

        assert Connection("custom://").driver_type == driver_type


class test_sync_context_manager:
    """The sync `with Connection(...)` path, used by Flower and `worker --purge`."""

    @staticmethod
    def _recording(conn, loops):
        """Wrap connect/close so each records the loop it was awaited on."""
        connect, close = conn.connect, conn.close

        async def recording_connect():
            loops.append(asyncio.get_running_loop())
            return await connect()

        async def recording_close():
            loops.append(asyncio.get_running_loop())
            await close()

        conn.connect, conn.close = recording_connect, recording_close

    def test_enter_and_exit_run_on_one_loop(self):
        conn = Connection("memory://")
        loops = []
        self._recording(conn, loops)

        with conn as entered:
            assert entered is conn
            assert conn.is_connected

        assert not conn.is_connected
        assert len(loops) == 2
        assert loops[0] is loops[1]

    def test_body_reaches_the_same_loop_as_enter(self):
        conn = Connection("memory://")
        loops = []
        self._recording(conn, loops)

        async def body():
            return asyncio.get_running_loop(), await conn.default_channel()

        with conn:
            body_loop, channel = default_loop_runner().run(body())

        assert channel is not None
        assert body_loop is loops[0]

    def test_consecutive_blocks_share_one_loop(self):
        conn = Connection("memory://")
        loops = []
        self._recording(conn, loops)

        with conn:
            pass
        with conn:
            pass

        assert len(loops) == 4
        assert len(set(map(id, loops))) == 1

    async def test_works_from_inside_a_running_loop(self):
        conn = Connection("memory://")
        loops = []
        self._recording(conn, loops)
        caller_loop = asyncio.get_running_loop()

        with conn:
            assert conn.is_connected

        assert not conn.is_connected
        assert loops[0] is loops[1]
        assert loops[0] is not caller_loop


class test_Connection_default_channel:
    async def test_concurrent_first_callers_share_one_channel(self):
        conn = Connection("memory://")
        await conn.connect()
        create_channel = conn.transport.create_channel
        opened = 0

        async def slow_create_channel():
            nonlocal opened
            opened += 1
            await asyncio.sleep(0)
            return await create_channel()

        conn.transport.create_channel = slow_create_channel
        try:
            first, second = await asyncio.gather(conn.default_channel(), conn.default_channel())
            assert first is second
            assert opened == 1
        finally:
            await conn.close()

    async def test_a_channel_asked_for_during_a_close_is_on_the_new_connection(self, network_transports):
        conn = Connection("network://")
        await conn.connect()

        _, channel = await asyncio.gather(conn.close(), conn.default_channel())

        assert channel._transport is conn.transport
        await conn.Producer().publish("a", routing_key="q")
        old, _new = network_transports
        assert [name for name, *_ in old.calls] == ["connect", "close"]
        await conn.close()

    @pytest.mark.parametrize("operation", ["connect", "channel", "default_channel"])
    async def test_callers_that_wait_for_a_failing_connect_share_its_error(self, monkeypatch, operation):
        dials = []

        async def refuse(transport):
            dials.append(transport)
            await asyncio.sleep(0)
            raise ConnectionError(f"refused {len(dials)}")

        monkeypatch.setattr(MemoryTransport, "connect", refuse)
        conn = Connection("memory://")

        for refused in ("refused 1", "refused 2"):
            errors = await asyncio.gather(*(getattr(conn, operation)() for _ in range(5)), return_exceptions=True)
            assert [str(error) for error in errors] == [refused] * 5


class test_Connection_close:
    async def test_a_failing_close_leaves_the_connection_retryable(self):
        conn = Connection("memory://")
        await conn.connect()
        transport = conn.transport
        attempts = []

        async def flaky_close():
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError("broker went away")
            transport._connected = False

        transport.close = flaky_close

        with pytest.raises(OSError, match="broker went away"):
            await conn.close()

        assert conn.transport is transport
        assert conn.is_connected

        await conn.close()
        assert conn.transport is None
        assert not conn.is_connected


@pytest.fixture
def brokers_down(monkeypatch):
    down = set()
    connect = MemoryTransport.connect

    async def connect_unless_down(transport):
        if transport._url in down:
            raise ConnectionError(f"{transport._url} is down")
        await connect(transport)

    monkeypatch.setattr(MemoryTransport, "connect", connect_unless_down)
    return down


class test_failover:
    @pytest.mark.parametrize(
        "urls",
        [
            ["memory://a/", "memory://b/", "memory://c/"],
            "memory://a/;memory://b/; memory://c/",
            ["memory://a/;memory://b/", "memory://c/"],
        ],
    )
    async def test_connects_to_the_first_broker_that_answers(self, brokers_down, urls):
        brokers_down.update(["memory://a/", "memory://b/"])
        async with Connection(urls) as conn:
            assert conn.as_uri() == "memory://c/"

    async def test_a_publish_moves_on_when_the_broker_in_use_is_gone(self, brokers_down):
        async with Connection("memory://a/;memory://b/") as conn:
            producer = conn.Producer()
            await producer.publish("first", routing_key="q")
            brokers_down.add("memory://a/")
            attempts = []

            async def attempt():
                attempts.append(conn.as_uri())
                if conn.as_uri() in brokers_down:
                    raise ConnectionError("gone")

            await producer.ensure(attempt, max_retries=1, interval_start=0)

        assert attempts == ["memory://a/", "memory://b/"]

    async def test_each_try_goes_over_all_brokers(self, brokers_down):
        brokers_down.update(["memory://a/", "memory://b/"])
        failures = []

        with pytest.raises(OperationalError, match="is down"):
            await Connection(["memory://a/", "memory://b/"]).ensure_connection(
                errback=lambda exc, interval: failures.append((str(exc), interval)),
                max_retries=1,
                interval_start=0.01,
            )

        assert failures == [
            ("memory://a/ is down", 0),
            ("memory://b/ is down", 0.01),
            ("memory://b/ is down", 0),
        ]

    @pytest.mark.parametrize(
        ("strategy", "expected"),
        [
            ("round-robin", ["memory://b/", "memory://c/", "memory://a/"]),
            (lambda urls: iter([urls[0], *reversed(urls)]), ["memory://c/", "memory://b/", "memory://a/"]),
        ],
    )
    def test_the_strategy_decides_the_order(self, strategy, expected):
        conn = Connection("memory://a/;memory://b/;memory://c/", failover_strategy=strategy)
        order = []
        for _ in range(3):
            conn.maybe_switch_next()
            order.append(conn.as_uri())
        assert order == expected

    def test_shuffle_goes_over_all_brokers(self):
        urls = ["memory://a/", "memory://b/", "memory://c/"]
        conn = Connection(urls, failover_strategy="shuffle")
        order = []
        for _ in range(3):
            conn.maybe_switch_next()
            order.append(conn.as_uri())
        assert sorted(order) == urls

    @pytest.mark.parametrize(
        ("options", "message"),
        [
            ({"hostname": ["memory://a/", "redis://b"]}, "need the same transport, got memory, redis"),
            ({"hostname": []}, "No broker URL"),
            ({"failover_strategy": "random"}, "Unknown failover strategy 'random'"),
        ],
    )
    def test_refuses_what_cannot_work(self, options, message):
        with pytest.raises(ValueError, match=message):
            Connection(**options)

    def test_a_clone_starts_with_the_broker_in_use(self):
        conn = Connection("memory://a/;memory://b/;memory://c/")
        conn.maybe_switch_next()
        clone = conn.clone()
        assert clone.as_uri() == "memory://b/"
        assert clone.alt == ["memory://b/", "memory://c/", "memory://a/"]


class test_unreachable_broker:
    @pytest.mark.parametrize("url", ["redis://:secret@127.0.0.1:1/0", "amqp://me:secret@127.0.0.1:1//"])
    @pytest.mark.parametrize("use", ["publish", "ensure_connection", "with"])
    def test_raises_the_error_of_kombu(self, url, use):
        async def publish():
            await Connection(url).Producer().publish("x", retry=True, retry_policy={"max_retries": 0})

        with pytest.raises(OperationalError, match="127.0.0.1:1") as raised:
            if use == "publish":
                asyncio.run(publish())
            elif use == "with":
                with Connection(url):
                    pass
            else:
                asyncio.run(Connection(url).ensure_connection(max_retries=0))

        assert isinstance(raised.value.__cause__, Connection(url).connection_errors)
        assert "secret" not in str(raised.value)

    @pytest.mark.parametrize(
        ("url", "option"),
        [
            ("redis://h", "socket_connect_timeout"),
            ("amqp://h", "connection_timeout"),
            ("postgresql://h", "connect_timeout"),
        ],
    )
    def test_the_connect_timeout_reaches_the_transport_unless_an_option_says_more(self, url, option):
        if url.startswith("postgresql"):
            pytest.importorskip("psycopg")
        assert Connection(url, connect_timeout=3)._options_with_timeout() == {option: 3}
        options = Connection(url, {option: 9}, connect_timeout=3)._options_with_timeout()
        assert options == {option: 9}

    def test_a_timeout_in_an_amqp_url_wins_over_the_connect_timeout(self):
        connection = Connection("amqp://h/?timeout=9", connect_timeout=3)
        transport = AMQPTransport(connection._url, **connection._options_with_timeout())
        assert transport._connect_arguments() == ("amqp://h/?timeout=9", {"timeout": 9.0})
