"""Settings, signals and command line options do what they do in classic Celery."""

import pytest

from . import known, rows

ROWS = [pytest.param(row, id=title) for title, row in rows.load().items()]


@pytest.mark.parametrize("row", ROWS)
def test_behaves_like_classic_celery(row):
    if not row.can_run():
        pytest.skip(f"needs {' or '.join(row.needs)}")
    known.check_row(row.title)


def test_every_row_has_been_recorded():
    missing = rows.load().keys() ^ known.recorded("behaviour").keys()
    assert not missing, "Record again, see docs/development/compatibility.md"
