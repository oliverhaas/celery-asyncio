"""How settings get into ``app.conf``."""

import os
import sys
from types import SimpleNamespace

import pytest
from celery import Celery

from ..surface import class_name
from . import clean_slate, row

MODULE = SimpleNamespace(
    broker_url="redis://module", worker_concurrency=3, Inner=SimpleNamespace(broker_url="redis://inner")
)


def read(app, *names):
    return {name: getattr(app.conf, name) for name in names}


def fresh_app(**conf):
    return Celery("compat", set_as_current=False, **conf)


def outcomes_of(cases):
    """Run each case with the module ``compat_config`` and the variable COMPAT_CONFIG that names it."""
    outcomes = {}
    for case, probe in cases.items():
        with clean_slate(), pytest.MonkeyPatch.context() as patch:
            patch.setitem(sys.modules, "compat_config", MODULE)
            os.environ["COMPAT_CONFIG"] = "compat_config"
            try:
                outcomes[case] = probe(fresh_app())
            except Exception as exc:
                outcomes[case] = f"raises {class_name(type(exc))}"
    return outcomes


def from_object(source, *names, **options):
    def probe(app):
        app.config_from_object(source, **options)
        return read(app, *names)

    return probe


@row("configuration, app.config_from_object", about=["celery.app.base.Celery"])
def config_from_object():
    class Settings:
        broker_url = "redis://class"
        worker_concurrency = 4

    names = ("broker_url", "worker_concurrency")
    sources = outcomes_of(
        {
            "dict": from_object({"broker_url": "redis://dict"}, *names),
            "class": from_object(Settings, *names),
            "module": from_object(MODULE, *names),
            "name of a module": from_object("compat_config", *names),
            "name of something in a module": from_object("compat_config:Inner", *names),
            "name of a module that does not exist": from_object("compat_no_config", *names),
            "name of a module that does not exist, silent": from_object("compat_no_config", *names, silent=True),
        }
    )
    return {"config_from_object": sources}


@row("configuration, old names", about=["celery.app.base.Celery"])
def old_names():
    old = {
        "BROKER_URL": "redis://old",
        "CELERYD_CONCURRENCY": 3,
        "CELERY_ALWAYS_EAGER": True,
        "CELERY_RESULT_BACKEND": "redis://results",
        "CELERY_TASK_SERIALIZER": "pickle",
        "CELERYBEAT_SCHEDULE": {"name": {}},
    }
    names = ("broker_url", "worker_concurrency", "task_always_eager", "result_backend", "task_serializer")
    one_new = {**old, "worker_prefetch_multiplier": 2}
    mostly_new = {"CELERY_ALWAYS_EAGER": True, "worker_concurrency": 3, "task_serializer": "pickle", "timezone": "UTC"}
    return outcomes_of(
        {
            "only old names": from_object(old, *names, "beat_schedule", "CELERY_ALWAYS_EAGER"),
            "one new name among them": from_object(one_new, *names),
            "one old name among new ones": from_object(mostly_new, "task_always_eager"),
            "update": lambda app: app.conf.update(CELERY_ALWAYS_EAGER=True) or read(app, "task_always_eager"),
        }
    )


@row("configuration, namespace", about=["celery.app.base.Celery"])
def namespace():
    """As in a Django project."""
    settings = {
        "CELERY_BROKER_URL": "redis://django",
        "CELERY_RESULT_BACKEND": "redis://results",
        "CELERY_TASK_ALWAYS_EAGER": True,
        "CELERY_TASK_ROUTES": {"proj.*": "queue"},
        "CELERY_WORKER_CONCURRENCY": 2,
        "CELERY_OWN_SETTING": "own",
        "DEBUG": True,
    }
    names = ("broker_url", "result_backend", "task_always_eager", "task_routes", "worker_concurrency", "own_setting")
    lower = {name.lower(): value for name, value in settings.items()}
    return outcomes_of(
        {
            "CELERY": from_object(SimpleNamespace(**settings), *names, namespace="CELERY"),
            "celery": from_object(SimpleNamespace(**lower), *names, namespace="celery"),
            "none": from_object(SimpleNamespace(**settings), *names),
            "what is outside": from_object(SimpleNamespace(**settings), "DEBUG", namespace="CELERY"),
        }
    )


@row("configuration, other ways", about=["celery.app.base.Celery"])
def other_ways():
    def envvar(name, **options):
        return lambda app: [app.config_from_envvar(name, **options), app.conf.broker_url]

    def add_defaults(app):
        app.config_from_object({"broker_url": "redis://dict"})
        app.add_defaults({"broker_url": "redis://default", "own_setting": 1})
        return read(app, "broker_url", "own_setting")

    def variables(app):
        os.environ.update(CELERY_BROKER_URL="redis://variable", CELERY_RESULT_BACKEND="redis://results")
        app.config_from_object({"broker_url": "redis://dict"})
        return read(app, "broker_url", "broker_read_url", "broker_write_url", "result_backend")

    def constructor(_):
        app = fresh_app(
            broker="redis://argument", backend="redis://results", task_serializer="pickle", timezone="Asia/Tokyo"
        )
        app.config_from_object({"broker_url": "redis://dict", "task_serializer": "json"})
        return read(app, "broker_url", "result_backend", "task_serializer", "timezone")

    def attribute(app):
        app.conf.task_acks_late = app.conf.own_setting = 1
        return [app.conf["task_acks_late"], app.conf.get("own_setting"), "own_setting" in app.conf]

    return outcomes_of(
        {
            "config_from_envvar": envvar("COMPAT_CONFIG"),
            "config_from_envvar, not set": envvar("COMPAT_NO_CONFIG"),
            "config_from_envvar, not set, silent": envvar("COMPAT_NO_CONFIG", silent=True),
            "config_from_cmdline": lambda app: (
                app.config_from_cmdline([".prefetch_multiplier=5"], "worker") or read(app, "worker_prefetch_multiplier")
            ),
            "add_defaults": add_defaults,
            "CELERY_BROKER_URL and CELERY_RESULT_BACKEND": variables,
            "arguments of Celery()": constructor,
            "attributes": attribute,
            "a name that does not exist": lambda app: app.conf.no_such_setting,
            "nothing": lambda app: read(app, "broker_url", "result_backend"),
            "setup_security, without keys": lambda app: app.setup_security(),
        }
    )
