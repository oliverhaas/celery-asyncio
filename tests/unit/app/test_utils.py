from collections.abc import Mapping, MutableMapping
from copy import copy
from operator import delitem, methodcaller

import pytest

from celery.app.utils import Settings, bugreport, filter_hidden_settings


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
