import pytest

pytest.importorskip("psycopg")

from kombu.utils.postgres import connection_options, normalize_url


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("psycopg2://u:secret@db/app", "Use postgresql://"),
        ("postgresql+asyncpg://u:secret@db/app", "Use postgresql://"),
        ("postgresql://u:100%secret@db/app", "percent-encoded"),
    ],
)
def test_a_url_that_does_not_work_is_refused_without_its_password(url, message):
    with pytest.raises(ValueError, match=message) as error:
        normalize_url(url)

    assert "secret" not in str(error.value)


def test_the_parameters_of_the_url_win_over_the_defaults():
    options = connection_options("postgresql://db/app?connect_timeout=3&keepalives_idle=5", connect_timeout=10)

    assert options.keys().isdisjoint({"connect_timeout", "keepalives_idle"})
    assert options["tcp_user_timeout"] > 0
