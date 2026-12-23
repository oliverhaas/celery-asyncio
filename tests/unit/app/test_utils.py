import ssl
import warnings
from collections.abc import Mapping, MutableMapping
from copy import copy
from operator import delitem, methodcaller
from unittest.mock import Mock

import pytest

from celery.app.utils import Settings, bugreport, filter_hidden_settings
from celery.exceptions import CeleryWarning, ImproperlyConfigured


class test_Settings:
    def test_is_mapping(self):
        """Settings should be a collections.Mapping"""
        assert issubclass(Settings, Mapping)

    def test_is_mutable_mapping(self):
        """Settings should be a collections.MutableMapping"""
        assert issubclass(Settings, MutableMapping)

    def test_find(self):
        assert self.app.conf.find_option("always_eager")

    def test_find_option_finds_the_same_option_by_qualified_name(self):
        assert self.app.conf.find_option("task_always_eager").type is self.app.conf.find_option("always_eager").type

    def test_get_by_parts(self):
        self.app.conf.task_do_this_and_that = 303
        assert self.app.conf.get_by_parts("task", "do", "this", "and", "that") == 303

    def test_find_value_for_key(self):
        assert self.app.conf.find_value_for_key("always_eager") is False

    def test_table(self):
        assert self.app.conf.table(with_defaults=True)
        assert self.app.conf.table(with_defaults=False)
        assert self.app.conf.table(censored=False)
        assert self.app.conf.table(censored=True)

    @pytest.mark.parametrize(
        "config,name",
        [
            ({"task_always_eager": True}, "CELERY_ALWAYS_EAGER"),
            ({"CELERY_ALWAYS_EAGER": True}, "task_always_eager"),
        ],
        ids=["old-name", "new-name"],
    )
    def test_contains_a_setting_under_its_other_name(self, config, name):
        self.app.config_from_object(config, force=True)

        assert name in self.app.conf

    @pytest.mark.parametrize("configured", [False, True], ids=["pending", "configured"])
    @pytest.mark.parametrize(
        "namespace,config",
        [
            (None, {"task_always_eager": True}),
            ("CELERY", {"CELERY_TASK_ALWAYS_EAGER": True}),
            (None, {"CELERY_ALWAYS_EAGER": True}),
        ],
        ids=["new-name", "namespaced", "old-name"],
    )
    def test_value_set_for_finds_a_setting_under_any_of_its_names(self, configured, namespace, config):
        with self.Celery(set_as_current=False) as app:
            app.config_from_object(config, namespace=namespace, force=configured)

            assert app.conf.value_set_for("task_always_eager")
            assert not app.conf.value_set_for("task_eager_propagates")

    def test_a_setting_with_a_namespace_is_not_deprecated(self):
        with self.Celery(set_as_current=False) as app:
            app.config_from_object({"CELERY_RESULT_BACKEND": "cache+memory://"}, namespace="CELERY")

            assert app.conf.result_backend == "cache+memory://"
            assert not app.conf.deprecated_settings

    @pytest.mark.parametrize("copy_settings", [copy, methodcaller("copy")], ids=["copy", "method"])
    @pytest.mark.parametrize("configured", [False, True], ids=["pending", "configured"])
    @pytest.mark.parametrize(
        "namespace,config",
        [("CELERY", {"CELERY_TASK_ALWAYS_EAGER": True}), (None, {"CELERY_ALWAYS_EAGER": True})],
        ids=["namespaced", "old-name"],
    )
    def test_copy_reads_the_same_settings_and_takes_its_own_changes(self, copy_settings, configured, namespace, config):
        with self.Celery(set_as_current=False) as app:
            app.config_from_object(config, namespace=namespace, force=configured)

            copied = copy_settings(app.conf)

            assert dict(copied) == dict(app.conf)
            copied.task_always_eager = False
            assert copied.task_always_eager is False
            assert app.conf.task_always_eager is True

    @pytest.mark.parametrize(
        "remove",
        [
            methodcaller("clear"),
            methodcaller("pop", "task_always_eager"),
            lambda conf: delitem(conf, "task_always_eager"),
        ],
        ids=["clear", "pop", "del"],
    )
    def test_removing_a_constructor_setting_brings_back_its_default(self, remove):
        with self.Celery(task_always_eager=True, set_as_current=False) as app:
            assert app.conf.task_always_eager is True

            remove(app.conf)

            assert app.conf.task_always_eager is False


class test_filter_hidden_settings:
    def test_handles_non_string_keys(self):
        """filter_hidden_settings shouldn't raise an exception when handling
        mappings with non-string keys"""
        conf = {
            "STRING_KEY": "VALUE1",
            ("NON", "STRING", "KEY"): "VALUE2",
            "STRING_KEY2": {"STRING_KEY3": 1, ("NON", "STRING", "KEY", "2"): 2},
        }
        filter_hidden_settings(conf)

    def test_masks_the_password_in_a_broker_url(self):
        censored = filter_hidden_settings({"broker_url": "amqp://user:s3cret@host:5672//"})

        assert censored["broker_url"] == "amqp://user:********@host:5672//"

    def test_masks_the_password_in_a_split_broker_url(self):
        censored = filter_hidden_settings(
            {
                "broker_read_url": "amqp://user:s3cret@read-host:5672//",
                "broker_write_url": "amqp://user:s3cret@write-host:5672//",
            }
        )

        assert censored["broker_read_url"] == "amqp://user:********@read-host:5672//"
        assert censored["broker_write_url"] == "amqp://user:********@write-host:5672//"

    def test_masks_a_url_of_a_transport_it_does_not_know(self):
        # Censoring through kombu.Connection made `celery report` raise on
        # the very configuration someone would be reporting.
        censored = filter_hidden_settings({"broker_url": "nosuchtransport://user:s3cret@host"})

        assert censored["broker_url"] == "nosuchtransport://user:********@host/"


class test_bugreport:
    def test_names_the_transport_without_connecting(self):
        self.app.conf.broker_url = "redis://localhost:6379/0"

        assert "transport:redis" in bugreport(self.app)

    def test_reports_a_broker_url_no_transport_can_serve(self):
        self.app.conf.broker_url = "nosuchtransport://localhost"

        assert "transport:unusable" in bugreport(self.app)

    def test_reports_a_login_that_the_broker_does_not_take(self):
        self.app.conf.update(broker_url="amqp://localhost", broker_login_method="AMQPLAIN")

        assert "transport:unusable (`broker_login_method`" in bugreport(self.app)

    @pytest.mark.parametrize(
        "url,shown",
        [
            (
                "sentinel://:s3cret@192.0.2.1:26379/0;sentinel://:s3cret@192.0.2.2:26379/0",
                ["192.0.2.1:26379", "192.0.2.2:26379"],
            ),
            ("sentinel://192.0.2.1:26379;sentinel://192.0.2.2:26379", ["192.0.2.1:26379", "192.0.2.2:26379"]),
            ("redis://:s3cret;x@192.0.2.2:26379/0", ["192.0.2.2:26379"]),
            ("cache+memcached://192.0.2.1:11211;192.0.2.2:11211/", ["192.0.2.1:11211", "192.0.2.2:11211"]),
            ("cache+memcached://user:s3cret@192.0.2.1:11211;user:s3cret@192.0.2.2:11211/", ["192.0.2.2:11211"]),
            ("sentinel://:s3cret@192.0.2.1:26379;192.0.2.2:26379/0", [":**@192.0.2.1:26379", "192.0.2.2:26379"]),
            ("sentinel://:s3cret/x@192.0.2.1:26379/0;sentinel://:s3cret@192.0.2.2:26379/0", ["192.0.2.2:26379"]),
        ],
        ids=[
            "passwords",
            "no-path",
            "semicolon-in-password",
            "memcached-servers",
            "memcached-passwords",
            "sentinel-servers",
            "unparsable",
        ],
    )
    def test_masks_each_url_of_a_multi_url_result_backend(self, url, shown):
        self.app.conf.result_backend = url

        report = bugreport(self.app)

        assert "s3cret" not in report
        assert [part for part in shown if part not in report] == []


class test_removed_settings:
    @pytest.mark.parametrize(
        "namespace,config,used",
        [
            (None, {"broker_pool_limit": 1, "s3_bucket": "b"}, {"result_backend": "s3"}),
            (None, {"database_url": "u", "security_key": "k"}, {"result_backend": "db+u", "task_serializer": "auth"}),
            ("CELERY", {"CELERY_BROKER_POOL_LIMIT": 1, "CELERY_S3_BUCKET": "b"}, {}),
        ],
    )
    def test_one_warning_names_all_of_them(self, namespace, config, used):
        with self.Celery(set_as_current=False) as app:
            app.config_from_object(config, namespace=namespace)
            app.conf.update(used, worker_lost_wait=3)

            with pytest.warns(CeleryWarning) as heard:
                app.conf.finalize()
                app.conf.finalize()

        [warning] = heard
        assert all(f"{name}: " in str(warning.message) for name in [*config, "worker_lost_wait"])
        assert warning.filename.endswith("base.py")

    @pytest.mark.parametrize(
        "namespace,config",
        [
            (None, {"own_setting": 1, "broker_pool_limit": None, "broker_transport_options": {}}),
            (None, {"database_url": "u", "s3_bucket": "b", "security_key": "k"}),
            ("CELERY", {"S3_BUCKET": "b", "BROKER_POOL_LIMIT": 1, "CELERY_OWN_SETTING": 1}),
        ],
    )
    def test_other_settings_are_not_named(self, namespace, config):
        with self.Celery(set_as_current=False) as app, warnings.catch_warnings():
            warnings.simplefilter("error")
            app.config_from_object(config, namespace=namespace)
            app.conf.finalize()

    def test_the_app_is_ready_when_the_warning_is_an_error(self):
        configured = Mock()
        with self.Celery(set_as_current=False) as app, warnings.catch_warnings():
            warnings.simplefilter("error")
            app.on_after_configure.connect(configured)
            app.add_periodic_task(5.0, app.signature("t"), name="often")
            app.conf.broker_pool_limit = 1

            with pytest.raises(CeleryWarning):
                app.conf.finalize()

            assert "often" in app.conf.beat_schedule
        configured.assert_called_once()


class test_broker_settings:
    def connection(self, url, **conf):
        with self.Celery(set_as_current=False, broker=url) as app:
            app.conf.update(conf)
            return app.connection_for_write()

    @pytest.mark.parametrize(
        "url,conf,completed",
        [
            (
                "amqp://h",
                {"broker_user": "u", "broker_password": "p/w", "broker_port": 1, "broker_vhost": "/a"},
                "amqp://u:p%2Fw@h:1/%2Fa",
            ),
            (
                "amqp://u:p@h:2/%2Fa",
                {"broker_user": "x", "broker_password": "x", "broker_port": 1, "broker_vhost": "x"},
                "amqp://u:p@h:2/%2Fa",
            ),
            ("amqp://h//?name=n", {"broker_login_method": "external"}, "amqp://h//?name=n&auth=EXTERNAL"),
            ("amqp://h//", {"broker_use_ssl": True}, "amqps://h//"),
            ("valkey://h/1", {"broker_use_ssl": "true"}, "valkeys://h/1"),
            ("postgresql://u:p@h1:5,h2:5/d", {"broker_user": "x"}, "postgresql://u:p@h1:5,h2:5/d"),
            ("memory://", {"broker_use_ssl": True, "broker_user": "u"}, "memory://"),
        ],
    )
    def test_the_url_gets_what_only_the_settings_say(self, url, conf, completed):
        assert self.connection(url, **conf).as_uri(include_password=True) == completed

    @pytest.mark.parametrize(
        "url,given,expected",
        [
            (
                "amqp://h//",
                {"ca_certs": "/ca", "server_hostname": None},
                {"ssl": {"ca_certs": "/ca", "server_hostname": None}},
            ),
            ("amqp://h//", 1, {}),
            ("redis://h/1", {"ssl_ca_certs": "/ca"}, {"ssl_ca_certs": "/ca"}),
            ("redis://h/1", 1, {}),
        ],
    )
    def test_the_options_for_tls_reach_the_transport(self, url, given, expected):
        assert self.connection(url, broker_use_ssl=given, broker_heartbeat=None)._transport_options == expected

    @pytest.mark.parametrize(
        "scheme,conf,message",
        [
            ("amqp", {"broker_use_ssl": {"ca_certs": "/ca", "ciphers": "x"}}, "cannot use: ciphers"),
            ("amqp", {"broker_use_ssl": {"server_hostname": "n"}}, "name in the certificate as the host"),
            ("redis", {"broker_use_ssl": ssl.create_default_context()}, "only for RabbitMQ"),
            ("amqp", {"broker_login_method": "AMQPLAIN"}, "not AMQPLAIN"),
            ("postgresql", {"broker_use_ssl": True}, "not for postgresql"),
        ],
    )
    def test_what_would_be_dropped_is_refused_without_showing_the_password(self, scheme, conf, message):
        with pytest.raises(ImproperlyConfigured, match=message) as refused:
            self.connection(f"{scheme}://u:s3cret@h/v", **conf)

        assert "s3cret" not in str(refused.value)

    @pytest.mark.parametrize("urls", ["redis://a/1;rediss://x:y@b/2", ["redis://a/1", "rediss://x:y@b/2"]])
    def test_each_of_several_brokers_gets_the_login_and_the_tls(self, urls):
        connection = self.connection(
            urls, broker_user="u", broker_password="pw", broker_use_ssl={"ssl_ca_certs": "/ca"}
        )

        assert connection.alt == ["rediss://u:pw@a/1", "rediss://x:y@b/2"]
        assert connection._transport_options == {"ssl_ca_certs": "/ca"}
