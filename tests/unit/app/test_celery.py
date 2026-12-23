import os
import subprocess
import sys
from pathlib import Path

import pytest

import celery


def test_version():
    assert celery.VERSION
    assert len(celery.VERSION) >= 3
    celery.VERSION = (0, 3, 0)
    assert celery.__version__.count(".") >= 2


@pytest.mark.parametrize(
    "attr",
    [
        "__author__",
        "__contact__",
        "__homepage__",
        "__docformat__",
    ],
)
def test_meta(attr):
    assert getattr(celery, attr, None)


@pytest.mark.parametrize(
    "file,is_reported",
    [("celery/__init__.py", True), ("celery-5.7.0.dist-info/METADATA", False)],
    ids=["celery", "dummy"],
)
def test_celery_in_the_same_folder_is_reported(tmp_path, file, is_reported):
    (tmp_path / "celery").symlink_to(Path(celery.__file__).parent)
    metadata = tmp_path / "celery-5.7.0.dist-info"
    metadata.mkdir()
    (metadata / "RECORD").write_text(f"{file},,\n")

    importing = subprocess.run(
        [sys.executable, "-c", "import celery"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    )

    assert ("celery 5.7.0 and celery-asyncio are installed in the same folder" in importing.stderr) is is_reported
