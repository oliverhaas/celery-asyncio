from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from celery.contrib.testing.mocks import task_message_from_sig


@pytest.mark.parametrize("option", ["countdown", "expires"])
def test_task_message_from_sig_counts_seconds_across_a_dst_change(app, option):
    @app.task(shared=False)
    def add(x, y):
        return x + y

    before_the_clocks_go_back = datetime(2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/Berlin"))
    with patch.object(app, "now", return_value=before_the_clocks_go_back):
        message = task_message_from_sig(app, add.s(1, 2).set(**{option: 7200}))

    eta_or_expires = datetime.fromisoformat(message.headers["eta" if option == "countdown" else "expires"])
    assert eta_or_expires - before_the_clocks_go_back == timedelta(hours=2)
