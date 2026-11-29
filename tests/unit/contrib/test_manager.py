from io import StringIO
from unittest.mock import ANY, Mock

import pytest

from celery.contrib.testing.manager import Manager


@pytest.mark.parametrize("emit_warning", [False, True])
def test_wait_for_retries_with_optional_warning(app, emit_warning):
    stdout, stderr = StringIO(), StringIO()
    manager = Manager(app, stdout=stdout, stderr=stderr)
    callback = Mock(side_effect=[ValueError("not ready"), "ready"])

    result = manager.wait_for(
        callback, ValueError, desc="result", emit_warning=emit_warning, max_retries=1, interval_start=0, interval_step=0
    )

    assert result == "ready"
    assert stdout.getvalue() == ""
    expected = "Still waiting for result.  Trying again now: ValueError('not ready')\n"
    assert stderr.getvalue() == (expected if emit_warning else "")


def test_wait_for_passes_interval_max_on(app):
    manager = Manager(app)
    manager.retry_over_time = Mock(name="retry_over_time")

    manager.wait_for(Mock(), ValueError, interval_max=0.5)

    manager.retry_over_time.assert_called_once_with(
        ANY,
        ValueError,
        args=(),
        kwargs={},
        errback=ANY,
        max_retries=10,
        interval_start=0.1,
        interval_step=0.5,
        interval_max=0.5,
    )
