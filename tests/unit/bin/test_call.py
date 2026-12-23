from click.testing import CliRunner

from celery.bin.celery import celery


def test_an_unknown_serializer_is_a_usage_error(cli_runner: CliRunner, monkeypatch):
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")

    res = cli_runner.invoke(celery, ["-A", "tests.unit.bin.proj.app", "call", "t.add", "--serializer", "xml"])

    assert res.exit_code == 2, (res, res.output)
    assert "No encoder installed for xml" in res.output
