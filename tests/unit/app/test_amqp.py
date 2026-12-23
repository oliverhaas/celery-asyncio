from datetime import UTC, datetime, timedelta
from typing import ClassVar
from unittest.mock import AsyncMock, Mock, patch

import pytest
from kombu import Connection, Exchange, Queue
from kombu.common import Broadcast
from kombu.exceptions import ChannelError
from kombu.transport.native_delayed_delivery import DelayedQueue, calculate_routing_key

from celery import signals, uuid
from celery.app.amqp import _CALLBACK_PUBLISH_MAX_RETRIES, Queues, _callback_publish_retry, utf8dict
from celery.signals import after_task_publish
from celery.utils.time import to_utc
from celery.worker.request import Request

#: (now in America/New_York, seconds, the eta or expires that is that many
#: elapsed seconds later)
ELAPSED_ACROSS_DST = (
    pytest.param(datetime(2026, 3, 8, 1, 30), 90 * 60, "2026-03-08T04:00:00-04:00", id="spring-forward"),
    pytest.param(datetime(2026, 11, 1, 1, 30), 90 * 60, "2026-11-01T02:00:00-05:00", id="fall-back"),
    pytest.param(datetime(2026, 11, 1, 1, 30, fold=1), 15 * 60, "2026-11-01T01:45:00-05:00", id="second-occurrence"),
)


class test_Queues:
    def test_queues_format(self):
        self.app.amqp.queues._consume_from = {}
        assert self.app.amqp.queues.format() == ""

    def test_with_defaults(self):
        assert Queues(None) == {}

    def test_add(self):
        q = Queues()
        q.add("foo", exchange="ex", routing_key="rk")
        assert "foo" in q
        assert isinstance(q["foo"], Queue)
        assert q["foo"].routing_key == "rk"

    def test_add_compat_takes_binding_key_as_the_routing_key(self):
        q = Queues()
        q.add_compat("foo", binding_key="rk")
        assert q["foo"].routing_key == "rk"

    def test_setitem_adds_default_exchange(self):
        q = Queues(default_exchange=Exchange("bar"))
        assert q.default_exchange
        queue = Queue("foo", exchange=None)
        queue.exchange = None
        q["foo"] = queue
        assert q["foo"].exchange == q.default_exchange

    @pytest.mark.parametrize(
        "options, expected",
        [({}, "default-key"), ({"routing_key": "own-key"}, "own-key"), ({"routing_key": "foo"}, "foo")],
    )
    @pytest.mark.parametrize("insert", [Queues.__setitem__, lambda queues, name, queue: queues.add(queue)])
    def test_a_queue_without_a_routing_key_gets_the_default_one(self, insert, options, expected):
        queues = Queues(default_routing_key="default-key")
        insert(queues, "foo", Queue("foo", **options))
        assert queues["foo"].routing_key == expected

    async def test_a_queue_with_the_default_routing_key_is_bound_with_that_alone(self):
        queue = Queues([Queue("foo", Exchange("ex"))], default_routing_key="foo")["foo"]
        channel = AsyncMock()
        await queue.queue_bind(channel)
        assert [bind.kwargs["routing_key"] for bind in channel.queue_bind.await_args_list] == ["foo"]

    def test_a_routing_key_set_after_the_queue_was_made_stays(self):
        queue = Queue("foo")
        queue.routing_key = "own-key"
        assert Queues([queue], default_routing_key="default-key")["foo"].routing_key == "own-key"

    def test_a_queue_that_does_not_know_whether_its_key_was_given_keeps_it(self):
        queue = Queue("foo")
        del queue._routing_key_omitted
        assert Queues([queue], default_routing_key="default-key")["foo"].routing_key == "foo"

    def test_setitem_adds_default_max_priority(self):
        q = Queues(max_priority=10)
        q["foo"] = Queue("foo")
        assert q["foo"].queue_arguments == {"x-max-priority": 10}

    def test_select_add(self):
        q = Queues()
        q.select(["foo", "bar"])
        q.select_add("baz")
        assert sorted(q._consume_from.keys()) == ["bar", "baz", "foo"]

    def test_deselect(self):
        q = Queues()
        q.select(["foo", "bar"])
        q.deselect("bar")
        assert sorted(q._consume_from.keys()) == ["foo"]

    def test_select_keys_by_the_real_name_not_the_alias(self):
        # An alias key does not match the q.name key select_add writes, so the
        # queue ended up in consume_from twice and was consumed twice.
        q = Queues()
        q.add(Queue("real-name", alias="short"))
        q.select(["short"])
        q.select_add(Queue("real-name", alias="short"))
        assert sorted(q.consume_from) == ["real-name"]

    def test_routing_only_queues_are_not_consumed_from(self):
        # __missing__ adds every queue a task is merely routed to. Those must
        # not turn into things the worker consumes on its next reconnect.
        q = Queues(queues=[Queue("declared")])
        assert q["routed-to"]
        assert sorted(q.consume_from) == ["declared"]

    def test_select_add_without_a_selection_reaches_consumers(self):
        q = Queues(queues=[Queue("declared")])
        q.select_add(Queue("worker-direct"))
        assert sorted(q.consume_from) == ["declared", "worker-direct"]

    def test_deselect_without_a_selection_keeps_routing_only_queues_out(self):
        # deselect() used to promote the whole routing table to an explicit
        # selection, which pulled the routing-only queue in with it.
        q = Queues(queues=[Queue("a"), Queue("b")])
        assert q["routed-to"]
        q.deselect(["b"])
        assert sorted(q.consume_from) == ["a"]

    def test_add_default_exchange(self):
        ex = Exchange("fff", "fanout")
        q = Queues(default_exchange=ex)
        q.add(Queue("foo"))
        assert q["foo"].exchange.name == "fff"

    def test_alias(self):
        q = Queues()
        q.add(Queue("foo", alias="barfoo"))
        assert q["barfoo"] is q["foo"]

    @pytest.mark.parametrize(
        "queues_kwargs,qname,q,expected",
        [
            ({"max_priority": 10}, "foo", "foo", {"x-max-priority": 10}),
            ({"max_priority": 10}, "xyz", Queue("xyz", queue_arguments={"x-max-priority": 3}), {"x-max-priority": 3}),
            ({"max_priority": 10}, "moo", Queue("moo", queue_arguments=None), {"x-max-priority": 10}),
            ({"max_priority": None}, "foo2", "foo2", {}),
            (
                {"max_priority": None},
                "xyx3",
                Queue("xyx3", queue_arguments={"x-max-priority": 7}),
                {"x-max-priority": 7},
            ),
        ],
    )
    def test_with_max_priority(self, queues_kwargs, qname, q, expected):
        queues = Queues(**queues_kwargs)
        queues.add(q)
        assert queues[qname].queue_arguments == expected

    def test_missing_queue_quorum(self):
        queues = Queues(create_missing_queue_type="quorum", create_missing_queue_exchange_type="topic")

        q = queues.new_missing("spontaneous")
        assert q.name == "spontaneous"
        assert q.queue_arguments == {"x-queue-type": "quorum"}
        assert q.exchange.type == "topic"


class test_default_queues:
    @pytest.mark.parametrize("default_queue_type", ["classic", "quorum"])
    @pytest.mark.parametrize(
        "name,exchange,rkey",
        [
            ("default", None, None),
            ("default", "exchange", None),
            ("default", "exchange", "routing_key"),
            ("default", None, "routing_key"),
        ],
    )
    def test_setting_default_queue(self, name, exchange, rkey, default_queue_type):
        self.app.conf.task_queues = {}
        self.app.conf.task_default_exchange = exchange
        self.app.conf.task_default_routing_key = rkey
        self.app.conf.task_default_queue = name
        self.app.conf.task_default_queue_type = default_queue_type
        assert self.app.amqp.queues.default_exchange.name == (exchange or name)
        queues = dict(self.app.amqp.queues)
        assert len(queues) == 1
        queue = queues[name]
        assert queue.exchange.name == (exchange or name)
        assert queue.exchange.type == "direct"
        assert queue.routing_key == (rkey or name)

        if default_queue_type == "quorum":
            assert queue.queue_arguments == {"x-queue-type": "quorum"}
        else:
            assert not queue.queue_arguments  # {} or None


class test_default_exchange:
    @pytest.mark.parametrize(
        "name,exchange,rkey",
        [
            ("default", "foo", None),
            ("default", "foo", "routing_key"),
        ],
    )
    def test_setting_default_exchange(self, name, exchange, rkey):
        q = Queue(name, routing_key=rkey)
        self.app.conf.task_queues = {q}
        self.app.conf.task_default_exchange = exchange
        queues = dict(self.app.amqp.queues)
        queue = queues[name]
        assert queue.exchange.name == exchange

    @pytest.mark.parametrize(
        "name,extype,rkey",
        [
            ("default", "direct", None),
            ("default", "direct", "routing_key"),
            ("default", "topic", None),
            ("default", "topic", "routing_key"),
        ],
    )
    def test_setting_default_exchange_type(self, name, extype, rkey):
        q = Queue(name, routing_key=rkey)
        self.app.conf.task_queues = {q}
        self.app.conf.task_default_exchange_type = extype
        queues = dict(self.app.amqp.queues)
        queue = queues[name]
        assert queue.exchange.type == extype


class test_AMQP_proto1:
    def test_kwargs_must_be_mapping(self):
        with pytest.raises(TypeError):
            self.app.amqp.as_task_v1(uuid(), "foo", kwargs=[1, 2])

    def test_args_must_be_list(self):
        with pytest.raises(TypeError):
            self.app.amqp.as_task_v1(uuid(), "foo", args="abc")

    def test_countdown_negative(self):
        with pytest.raises(ValueError):
            self.app.amqp.as_task_v1(uuid(), "foo", countdown=-1232132323123)

    def test_as_task_message_without_utc(self):
        self.app.amqp.utc = False
        self.app.amqp.as_task_v1(uuid(), "foo", countdown=30, expires=40)

    @pytest.mark.parametrize("field", ["countdown", "expires"])
    @pytest.mark.parametrize(("now", "seconds", "expected"), ELAPSED_ACROSS_DST)
    def test_seconds_are_elapsed_time_across_dst(self, field, now, seconds, expected):
        self.app.conf.timezone = "America/New_York"
        now = now.replace(tzinfo=self.app.timezone)

        message = self.app.amqp.as_task_v1(uuid(), "foo", now=now, **{field: seconds})

        assert message.body["eta" if field == "countdown" else "expires"] == expected

    def test_accepts_expires_string(self):
        expires = "2026-11-01T06:30:00+00:00"
        message = self.app.amqp.as_task_v1(uuid(), "foo", expires=expires)
        assert message.body["expires"] == expires

    def test_accepts_eta_string(self):
        eta = "2026-11-01T06:30:00+00:00"
        message = self.app.amqp.as_task_v1(uuid(), "foo", eta=eta)
        assert message.body["eta"] == eta


class test_AMQP_Base:
    def setup_method(self):
        self.simple_message = self.app.amqp.as_task_v2(
            uuid(),
            "foo",
            create_sent_event=True,
        )
        self.simple_message_no_sent_event = self.app.amqp.as_task_v2(
            uuid(),
            "foo",
            create_sent_event=False,
        )

    def producer(self):
        """A producer whose publish and channel lookup can be awaited."""
        prod = Mock(name="producer")
        prod.publish = AsyncMock(name="publish")
        prod._ensure_channel = AsyncMock(name="_ensure_channel")
        return prod


class test_AMQP(test_AMQP_Base):
    def test_kwargs_must_be_mapping(self):
        with pytest.raises(TypeError):
            self.app.amqp.as_task_v2(uuid(), "foo", kwargs=[1, 2])

    def test_args_must_be_list(self):
        with pytest.raises(TypeError):
            self.app.amqp.as_task_v2(uuid(), "foo", args="abc")

    def test_countdown_negative(self):
        with pytest.raises(ValueError):
            self.app.amqp.as_task_v2(uuid(), "foo", countdown=-1232132323123)

    def test_Queues__with_max_priority(self):
        x = self.app.amqp.Queues({}, max_priority=23)
        assert x.max_priority == 23

    async def test_send_task_message__no_kwargs(self):
        await self.app.amqp.asend_task_message(self.producer(), "foo", self.simple_message)

    async def test_send_task_message__properties(self):
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            foo=1,
            retry=False,
        )
        assert prod.publish.call_args[1]["foo"] == 1

    async def test_send_task_message__publish_options_are_not_properties(self):
        # Anything the sender does not name lands in the message properties,
        # and these two steer the publish rather than describe the message.
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            retry=True,
            retry_policy={"max_retries": 5},
        )
        kwargs = prod.publish.call_args[1]
        assert kwargs["retry"] is True
        assert kwargs["retry_policy"]["max_retries"] == 5
        assert "retry" not in self.simple_message_no_sent_event[1]

    async def test_send_task_message__headers(self):
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            headers={"x1x": "y2x"},
            retry=False,
        )
        assert prod.publish.call_args[1]["headers"]["x1x"] == "y2x"

    async def test_send_task_message__queue_string(self):
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            queue="foo",
            retry=False,
        )
        kwargs = prod.publish.call_args[1]
        assert kwargs["routing_key"] == "foo"
        assert kwargs["exchange"] == ""

    async def test_send_task_message__declares_the_queue(self):
        # A task sent before the worker ever ran went to a queue that did not
        # exist yet, and the broker dropped it.
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            queue="foo",
        )
        assert [entity.name for entity in prod.publish.await_args.kwargs["declare"]] == ["foo"]

    async def test_send_task_message__declares_the_queue_once_per_channel(self):
        # Declaring before every send cost two broker round trips per task on
        # Redis, and a queue.declare plus a queue.bind on AMQP.
        async with Connection("memory://") as conn:
            channel = await conn.default_channel()
            channel.declare_queue = AsyncMock(wraps=channel.declare_queue)
            producer = conn.Producer(auto_declare=False)
            for _ in range(3):
                await self.app.amqp.asend_task_message(
                    producer,
                    "foo",
                    self.simple_message_no_sent_event,
                    queue="foo",
                )
            assert channel.declare_queue.await_count == 1
            assert [await channel.get("foo", no_ack=True) is not None for _ in range(3)] == [True] * 3

    async def test_a_task_for_a_broadcast_queue_by_name_reaches_every_worker(self):
        self.app.amqp.queues = self.app.amqp.Queues([Broadcast("everyone")])
        async with Connection("memory://") as conn:
            channel = await conn.default_channel()
            workers = [Broadcast("everyone"), Broadcast("everyone")]
            for queue in workers:
                await queue.declare(channel)
            await self.app.amqp.asend_task_message(
                conn.Producer(auto_declare=False),
                "foo",
                self.simple_message_no_sent_event,
                queue="everyone",
            )
            assert [await queue.get(channel) is not None for queue in workers] == [True, True]

    @pytest.mark.parametrize(("driver_type", "declared"), [("redis", ["media"]), ("amqp", [])])
    async def test_an_exchange_by_name_is_declared_only_where_no_server_knows_it(self, driver_type, declared):
        self.app.amqp.queues = self.app.amqp.Queues([Queue("videos", Exchange("media", type="topic"), "video.#")])
        prod = self.producer()
        prod.connection.driver_type = driver_type
        await self.app.amqp.asend_task_message(
            prod, "foo", self.simple_message_no_sent_event, exchange="media", routing_key="video.new"
        )
        assert [entity.name for entity in prod.publish.await_args.kwargs["declare"]] == declared

    async def test_an_exchange_type_with_a_queue_that_has_no_exchange(self):
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod, "foo", self.simple_message_no_sent_event, queue=Queue("bar"), exchange_type="topic"
        )
        pub = prod.publish.call_args[1]
        assert (pub["exchange"], pub["routing_key"]) == ("", "bar")

    async def test_send_task_message__broadcast_without_exchange(self):
        evd = Mock(name="evd")
        await self.app.amqp.asend_task_message(
            self.producer(),
            "foo",
            self.simple_message,
            retry=False,
            routing_key="xyz",
            queue=Broadcast("abc"),
            event_dispatcher=evd,
        )
        evd.publish.assert_called()
        event = evd.publish.call_args[0][1]
        assert event["routing_key"] == "xyz"
        assert event["exchange"] == "abc"

    async def test_send_event_exchange_direct_with_exchange(self):
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            queue="bar",
            retry=False,
            exchange_type="direct",
            exchange="xyz",
        )
        prod.publish.assert_called()
        pub = prod.publish.call_args[1]
        assert pub["routing_key"] == "bar"
        assert pub["exchange"] == ""

    async def test_send_event_exchange_direct_with_routing_key(self):
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            queue="bar",
            retry=False,
            exchange_type="direct",
            routing_key="xyb",
        )
        prod.publish.assert_called()
        pub = prod.publish.call_args[1]
        assert pub["routing_key"] == "bar"
        assert pub["exchange"] == ""

    async def test_send_event_exchange_string(self):
        evd = Mock(name="evd")
        await self.app.amqp.asend_task_message(
            self.producer(),
            "foo",
            self.simple_message,
            retry=False,
            exchange="xyz",
            routing_key="xyb",
            event_dispatcher=evd,
        )
        evd.publish.assert_called()
        event = evd.publish.call_args[0][1]
        assert event["routing_key"] == "xyb"
        assert event["exchange"] == "xyz"

    async def test_send_task_message__no_default_queue(self):
        # Reading amqp.default_queue creates it. Capturing it when the sender
        # was built therefore raised KeyError for a setup that routes every
        # task explicitly and has missing-queue creation turned off.
        conf = self.app.conf
        conf.task_create_missing_queues = False
        conf.task_queues = {Queue("my_queue")}

        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            queue="my_queue",
            retry=False,
        )
        kwargs = prod.publish.call_args[1]
        assert kwargs["routing_key"] == "my_queue"
        assert kwargs["exchange"] == ""

    async def test_send_task_message__with_delivery_mode(self):
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.simple_message_no_sent_event,
            delivery_mode=33,
            retry=False,
        )
        assert prod.publish.call_args[1]["delivery_mode"] == 33

    @pytest.mark.parametrize(
        "retry_policy,expected",
        [
            (None, {"max_retries": 3, "interval_start": 0}),
            ({"interval_start": 1}, {"max_retries": 3, "interval_start": 1}),
        ],
    )
    async def test_before_task_publish_and_task_sent_get_the_merged_retry_policy(self, retry_policy, expected):
        self.app.conf.task_publish_retry_policy = {"max_retries": 3, "interval_start": 0}
        receiver = Mock(name="receiver")
        evd = Mock(name="evd")
        signals.before_task_publish.connect(receiver)
        try:
            await self.app.amqp.asend_task_message(
                self.producer(), "foo", self.simple_message, retry_policy=retry_policy, event_dispatcher=evd
            )
        finally:
            signals.before_task_publish.disconnect(receiver)

        assert receiver.call_args.kwargs["retry_policy"] == expected
        assert evd.publish.call_args.kwargs["retry_policy"] == expected

    async def test_a_receiver_changes_the_retry_policy_of_this_publish_only(self):
        self.app.conf.task_publish_retry_policy = {"max_retries": 3, "interval_start": 0}

        def receiver(retry_policy, **kwargs):
            retry_policy["max_retries"] = 7

        prod = self.producer()
        signals.before_task_publish.connect(receiver)
        try:
            await self.app.amqp.asend_task_message(prod, "foo", self.simple_message_no_sent_event)
        finally:
            signals.before_task_publish.disconnect(receiver)

        assert prod.publish.call_args.kwargs["retry_policy"] == {"max_retries": 7, "interval_start": 0}
        assert self.app.conf.task_publish_retry_policy == {"max_retries": 3, "interval_start": 0}

    @pytest.mark.parametrize(
        ("from_worker", "default_policy", "retry_policy", "expected"),
        [
            (True, {"max_retries": None}, None, _CALLBACK_PUBLISH_MAX_RETRIES),
            (True, {"max_retries": 5}, {"max_retries": None}, 5),
            (False, {"max_retries": None}, None, None),
        ],
    )
    async def test_a_worker_callback_publish_does_not_retry_forever(
        self, from_worker, default_policy, retry_policy, expected
    ):
        self.app.conf.task_publish_retry_policy = default_policy
        prod = self.producer()

        token = _callback_publish_retry.set(from_worker)
        try:
            await self.app.amqp.asend_task_message(
                prod, "foo", self.simple_message_no_sent_event, retry=True, retry_policy=retry_policy
            )
        finally:
            _callback_publish_retry.reset(token)

        assert prod.publish.call_args.kwargs["retry_policy"]["max_retries"] == expected

    async def test_a_capped_callback_publish_warns_once_and_keeps_its_errback(self):
        self.app.conf.task_publish_retry_policy = {"max_retries": None}
        errback = Mock(name="errback")
        prod = self.producer()

        token = _callback_publish_retry.set(True)
        try:
            await self.app.amqp.asend_task_message(
                prod, "foo", self.simple_message_no_sent_event, retry=True, retry_policy={"errback": errback}
            )
        finally:
            _callback_publish_retry.reset(token)
        policy_errback = prod.publish.call_args.kwargs["retry_policy"]["errback"]
        with patch("celery.app.amqp.logger") as logger:
            policy_errback(ConnectionError(), 0)
            policy_errback(ConnectionError(), 0.2)

        logger.warning.assert_called_once()
        assert errback.call_count == 2

    def test_routes(self):
        r1 = self.app.amqp.routes
        r2 = self.app.amqp.routes
        assert r1 is r2

    @pytest.mark.parametrize(
        "namespace,update",
        [
            (None, lambda conf, routes: conf.update(task_routes=routes)),
            (None, lambda conf, routes: conf.update({"task_routes": routes})),
            (None, lambda conf, routes: conf.update([("task_routes", routes)])),
            (None, lambda conf, routes: conf.update(pair for pair in [("task_routes", routes)])),
            (None, lambda conf, routes: conf.update(CELERY_ROUTES=routes)),
            ("CELERY", lambda conf, routes: conf.update({"CELERY_TASK_ROUTES": routes})),
            (None, lambda conf, routes: setattr(conf, "task_routes", routes)),
            ("CELERY", lambda conf, routes: conf.__setitem__("CELERY_TASK_ROUTES", routes)),
        ],
        ids=["keyword", "mapping", "pairs", "generator", "old-name", "namespaced", "attribute", "item"],
    )
    def test_updating_task_routes_reroutes_a_task_routed_before(self, namespace, update):
        with self.Celery(namespace=namespace, set_as_current=False) as app:
            app.amqp.router.route({}, "t.x")

            update(app.conf, {"t.x": {"queue": "q2"}})

            assert app.amqp.router.route({}, "t.x")["queue"].name == "q2"

    def test_create_missing_queue_type_from_conf(self):
        self.app.conf.task_create_missing_queue_type = "quorum"
        self.app.conf.task_create_missing_queue_exchange_type = "topic"
        self.app.amqp.__dict__.pop("queues", None)
        q = self.app.amqp.queues["auto"]
        assert q.queue_arguments == {"x-queue-type": "quorum"}
        assert q.exchange.type == "topic"

    def test_create_missing_queue_type_explicit_param(self):
        qmap = self.app.amqp.Queues(
            {}, create_missing=True, create_missing_queue_type="quorum", create_missing_queue_exchange_type="topic"
        )
        q = qmap["auto"]
        assert q.queue_arguments == {"x-queue-type": "quorum"}
        assert q.exchange.type == "topic"


class test_eta_property(test_AMQP_Base):
    """The eta a transport can act on without knowing celery's headers."""

    async def _publish(self, **options):
        prod = self.producer()
        await self.app.amqp.asend_task_message(
            prod,
            "foo",
            self.app.amqp.as_task_v2(uuid(), "foo", **options),
            retry=False,
        )
        return prod.publish.await_args.kwargs

    async def test_a_countdown_becomes_a_timestamp(self):
        eta = datetime.now(UTC) + timedelta(seconds=30)

        published = await self._publish(eta=eta)

        assert published["eta"] == eta.timestamp()

    @pytest.mark.parametrize("zone", ["UTC", "Europe/Berlin", "America/New_York"])
    async def test_the_broker_and_the_worker_read_a_naive_eta_as_utc(self, zone):
        self.app.conf.timezone = zone

        @self.app.task(name="foo", shared=False)
        def foo():
            pass

        eta = datetime(2031, 1, 2, 3, 4)

        published = await self._publish(eta=eta)

        request = Request(self.TaskMessage("foo", eta=published["headers"]["eta"]), app=self.app)
        assert published["eta"] == request.eta.timestamp() == eta.replace(tzinfo=UTC).timestamp()

    async def test_a_message_without_an_eta_has_no_eta_property(self):
        published = await self._publish()

        assert "eta" not in published

    async def test_an_eta_that_is_not_a_time_is_not_published_as_now(self):
        prod = self.producer()
        message = self.app.amqp.as_task_v2(uuid(), "foo")
        message.headers["eta"] = "the day after tomorrow"

        with pytest.raises(ValueError):
            await self.app.amqp.asend_task_message(prod, "foo", message, retry=False)

        prod.publish.assert_not_awaited()


class test_native_delayed_delivery(test_AMQP_Base):
    """RabbitMQ holds a delayed task for a quorum queue, so that no worker has to."""

    QUORUM: ClassVar = {"x-queue-type": "quorum"}

    async def _publish(self, driver_type="amqp", countdown=60, producer=None, **options):
        prod = producer or self.producer()
        prod.connection.driver_type = driver_type
        prod.connection.refused_errors = (ChannelError,)
        message = self.app.amqp.as_task_v2(uuid(), "foo", countdown=countdown, create_sent_event=True)
        options.setdefault("event_dispatcher", Mock())
        await self.app.amqp.asend_task_message(prod, "foo", message, retry=False, **options)
        return prod.publish.await_args.kwargs

    def _queues(self, exchange_type="topic", arguments=QUORUM, routing_key="tasks.*"):
        exchange = Exchange("tasks", exchange_type)
        self.app.conf.task_queues = [
            Queue("other", exchange, routing_key="other"),
            Queue("q", exchange, routing_key=routing_key, queue_arguments=arguments),
        ]

    @pytest.mark.parametrize(
        "options",
        [{"queue": "q", "routing_key": "tasks.low"}, {"exchange": "tasks", "routing_key": "tasks.low"}],
    )
    @pytest.mark.parametrize("exchange_type", ["topic", "fanout"])
    async def test_a_delayed_task_goes_to_the_queues_that_hold_it(self, options, exchange_type):
        self._queues(exchange_type, routing_key="tasks.low")

        published = await self._publish(**options)

        assert published["exchange"] == "celery_delayed_27"
        assert published["routing_key"] == calculate_routing_key(59, "tasks.low", exchange="tasks")
        held_for = [entity.queue.name for entity in published["declare"] if isinstance(entity, DelayedQueue)]
        assert held_for == (["other", "q"] if exchange_type == "fanout" else ["q"])

    async def test_the_signals_and_the_event_name_the_queue_of_the_task(self):
        self._queues()
        on_sent, dispatcher = Mock(), Mock()
        after_task_publish.connect(on_sent)
        try:
            await self._publish(queue="q", routing_key="tasks.low", event_dispatcher=dispatcher)
        finally:
            after_task_publish.disconnect(on_sent)

        assert on_sent.call_args.kwargs["exchange"] == "tasks"
        event = dispatcher.publish.call_args.args[1]
        assert (event["exchange"], event["routing_key"], event["queue"]) == ("tasks", "tasks.low", "q")

    @pytest.mark.parametrize(
        "queues, options",
        [
            ({}, {"countdown": None}),
            ({}, {"countdown": 0.5}),
            ({}, {"countdown": -5}),
            ({}, {"driver_type": "redis"}),
            ({}, {"routing_key": "matches.nothing"}),
            ({}, {"routing_key": "tasks." + "x" * 190}),
            ({"arguments": None}, {}),
            ({"exchange_type": "direct", "routing_key": "tasks.low"}, {}),
            ({"exchange_type": "headers"}, {}),
            ({"exchange_type": "fanout"}, {"routing_key": "", "exchange_type": "fanout"}),
        ],
    )
    async def test_any_other_task_goes_to_its_exchange(self, queues, options):
        self._queues(**queues)

        published = await self._publish(**{"exchange": "tasks", "routing_key": "tasks.low", **options})

        assert published["exchange"] == "tasks"
        assert published["routing_key"] == options.get("routing_key", "tasks.low")

    async def test_a_delayed_broadcast_goes_to_its_exchange(self):
        self._queues()
        self.app.amqp.queues.add(Broadcast("everyone"))

        published = await self._publish(exchange="everyone", routing_key="x")

        assert published["exchange"] == "everyone"

    async def test_the_workers_hold_what_the_broker_refuses_to(self, caplog):
        self._queues()
        prod = self.producer()
        prod.publish.side_effect = [ChannelError("no permission"), None, None]

        for _ in range(2):
            await self._publish(producer=prod, exchange="tasks", routing_key="tasks.low")

        sent_to = [call.kwargs["exchange"] for call in prod.publish.await_args_list]
        assert sent_to == ["celery_delayed_27", "tasks", "tasks"]
        assert [record.args[-1].args for record in caplog.records] == [("no permission",)]

    async def test_a_task_that_may_have_been_sent_is_not_sent_a_second_way(self):
        self._queues()
        prod = self.producer()
        prod.publish.side_effect = ConnectionResetError

        with pytest.raises(ConnectionResetError):
            await self._publish(producer=prod, exchange="tasks", routing_key="tasks.low")

        assert prod.publish.await_count == 1


class test_as_task_v2(test_AMQP_Base):
    def test_raises_if_args_is_not_tuple(self):
        with pytest.raises(TypeError):
            self.app.amqp.as_task_v2(uuid(), "foo", args="123")

    def test_raises_if_kwargs_is_not_mapping(self):
        with pytest.raises(TypeError):
            self.app.amqp.as_task_v2(uuid(), "foo", kwargs=(1, 2, 3))

    @pytest.mark.parametrize("maxlevels, argsrepr", [(1, "[[...]]"), (3, "[[[[...]]]]"), (0, "[[[[[1]]]]]")])
    def test_repr_maxlevels(self, maxlevels, argsrepr):
        self.app.conf.task_repr_maxlevels = maxlevels
        m = self.app.amqp.as_task_v2(uuid(), "foo", args=[[[[[1]]]]], kwargs={"a": [[[[1]]]]})
        assert m.headers["argsrepr"] == argsrepr
        assert m.headers["kwargsrepr"] == "{'a': %s}" % argsrepr[1:-1]

    def test_countdown_to_eta(self):
        now = to_utc(datetime.now(UTC)).astimezone(self.app.timezone)
        m = self.app.amqp.as_task_v2(
            uuid(),
            "foo",
            countdown=10,
            now=now,
        )
        assert m.headers["eta"] == (now + timedelta(seconds=10)).isoformat()

    def test_expires_to_datetime(self):
        now = to_utc(datetime.now(UTC)).astimezone(self.app.timezone)
        m = self.app.amqp.as_task_v2(
            uuid(),
            "foo",
            expires=30,
            now=now,
        )
        assert m.headers["expires"] == (now + timedelta(seconds=30)).isoformat()

    def test_eta_to_datetime(self):
        eta = datetime.now(UTC)
        m = self.app.amqp.as_task_v2(
            uuid(),
            "foo",
            eta=eta,
        )
        assert m.headers["eta"] == eta.isoformat()

    @pytest.mark.parametrize("field", ["countdown", "expires"])
    @pytest.mark.parametrize(("now", "seconds", "expected"), ELAPSED_ACROSS_DST)
    def test_seconds_are_elapsed_time_across_dst(self, field, now, seconds, expected):
        self.app.conf.timezone = "America/New_York"
        now = now.replace(tzinfo=self.app.timezone)

        message = self.app.amqp.as_task_v2(uuid(), "foo", now=now, **{field: seconds})

        assert message.headers["eta" if field == "countdown" else "expires"] == expected

    async def test_compression(self):
        self.app.conf.task_compression = "gzip"

        prod = self.producer()
        await self.app.amqp.asend_task_message(prod, "foo", self.simple_message_no_sent_event, compression=None)
        assert prod.publish.call_args[1]["compression"] == "gzip"

    async def test_compression_override(self):
        self.app.conf.task_compression = "gzip"

        prod = self.producer()
        await self.app.amqp.asend_task_message(prod, "foo", self.simple_message_no_sent_event, compression="bz2")
        assert prod.publish.call_args[1]["compression"] == "bz2"

    def test_callbacks_errbacks_chord(self):
        @self.app.task
        def t(i):
            pass

        m = self.app.amqp.as_task_v2(
            uuid(),
            "foo",
            callbacks=[t.s(1), t.s(2)],
            errbacks=[t.s(3), t.s(4)],
            chord=t.s(5),
        )
        _, _, embed = m.body
        assert embed["callbacks"] == [utf8dict(t.s(1)), utf8dict(t.s(2))]
        assert embed["errbacks"] == [utf8dict(t.s(3)), utf8dict(t.s(4))]
        assert embed["chord"] == utf8dict(t.s(5))
