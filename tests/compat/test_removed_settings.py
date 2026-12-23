"""Settings of classic Celery that this package does not have are named in one warning."""

import warnings

import pytest

from celery.app.defaults import REMOVED_SETTINGS

from . import known, rows, surface

REMOVED = {
    name: known.recorded("settings")[name]["old"]
    for name in sorted(known.recorded("settings").keys() - surface.describe_settings().keys())
}
# Names that a Django project can have for something else, such as S3_BUCKET.
AMBIGUOUS = [old for spellings in REMOVED.values() for old in spellings if not old.startswith(("CELERY", "BROKER"))]
AMBIGUOUS_UNLESS_IN_USE = [name for name in REMOVED if not name.startswith(("broker_", "result_", "worker_"))]


def that_uses(name):
    """The setting that makes Celery read the removed setting `name`."""
    namespace = name.partition("_")[0]
    if name not in AMBIGUOUS_UNLESS_IN_USE:
        return {}
    if namespace == "security":
        return {"task_serializer": "auth"}
    return {"result_backend": {"database": "db+sqlite", "gcs": "gs"}.get(namespace, namespace) + "://"}


def warnings_about(**conf):
    with rows.clean_slate(), warnings.catch_warnings(record=True) as heard:
        warnings.simplefilter("always")
        rows.make_app(**conf).conf.finalize()
    return [str(warning.message) for warning in heard]


def test_every_removed_setting_is_known_by_its_names():
    assert {name: [old] for name, (old, _) in REMOVED_SETTINGS.items()} == REMOVED


@pytest.mark.parametrize("name", REMOVED)
def test_removed_setting_is_named_with_what_replaces_it(name):
    for spelling in {name, *REMOVED[name]}.difference(AMBIGUOUS):
        [warning] = warnings_about(**{spelling: "given"}, **(that_uses(name) if spelling == name else {}))
        assert f"{spelling}: {REMOVED_SETTINGS[name][1]}" in warning


def test_a_name_that_can_belong_to_something_else_is_not_reported():
    assert "S3_BUCKET" in AMBIGUOUS
    assert "s3_bucket" in AMBIGUOUS_UNLESS_IN_USE
    assert warnings_about(**dict.fromkeys(AMBIGUOUS + AMBIGUOUS_UNLESS_IN_USE, "given")) == []
