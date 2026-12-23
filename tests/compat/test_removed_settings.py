"""Settings of classic Celery that this package does not have are accepted without a word.

That is how it is today, not how it has to be: decision 1 of the compatibility report asks the maintainer whether
to ignore them, to warn, or to refuse to start.
"""

import warnings

import pytest

from . import known, rows, surface
from .rows.worker_settings import create_worker

REMOVED = {
    name: [name, *known.recorded("settings")[name]["old"]]
    for name in sorted(known.recorded("settings").keys() - surface.describe_settings().keys())
}


@pytest.fixture
def words_of_a_worker(caplog):
    """Return a function that creates an app and a worker, and returns their warnings and log messages."""

    def create(**conf):
        caplog.clear()
        with rows.clean_slate(), warnings.catch_warnings(record=True) as heard:
            warnings.simplefilter("always")
            create_worker(rows.make_app(**conf))
        return [str(warning.message) for warning in heard], caplog.messages[:]

    return create


@pytest.mark.parametrize("name", REMOVED)
def test_removed_setting_is_accepted_without_a_word_until_the_maintainer_decides(name, words_of_a_worker):
    for spelling in REMOVED[name]:
        assert words_of_a_worker(**{spelling: "given"}) == words_of_a_worker()
