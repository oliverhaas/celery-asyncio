import traceback

import pytest

from kombu import Connection
from kombu.transport.valkey_redis import Transport
from kombu.utils.url import as_url, maybe_sanitize_url, sanitize_url, url_to_parts


@pytest.mark.parametrize(
    "urltuple,expected",
    [
        (("https",), "https:///"),
        (("https", "e.com"), "https://e.com/"),
        (("https", "e.com", 80), "https://e.com:80/"),
        (("https", "e.com", 80, "u"), "https://u@e.com:80/"),
        (("https", "e.com", 80, "u", "p"), "https://u:p@e.com:80/"),
        (("https", "e.com", 80, None, "p"), "https://:p@e.com:80/"),
        (("https", "e.com", 80, None, "p", "/foo"), "https://:p@e.com:80//foo"),
        (("https", "e.com", 80, "u", "p", "foo", {"a": "1"}), "https://u:p@e.com:80/foo?a=1"),
        (("https", "e.com", None, None, None, None, "a=1&b=2"), "https://e.com/?a=1&b=2"),
    ],
)
def test_as_url(urltuple, expected):
    assert as_url(*urltuple) == expected


@pytest.mark.parametrize(
    "url",
    [
        "redis://user:pass@host:6379/0?ssl_cert_reqs=CERT_REQUIRED&ssl_ca_certs=/var/ssl/myca.pem",
        "amqp://user:pass@host:5672/vhost",
        "redis://host:6379/0?ssl_cert_reqs=none",
        "postgresql://user:pass@db1,db2:5432/app",
    ],
)
def test_as_url_round_trips_url_to_parts(url):
    assert as_url(*url_to_parts(url)) == url


def test_sanitize_url_keeps_the_query_string():
    assert (
        sanitize_url("redis://user:pass@host:6379/0?ssl_cert_reqs=CERT_REQUIRED")
        == "redis://user:**@host:6379/0?ssl_cert_reqs=CERT_REQUIRED"
    )
    assert sanitize_url("redis://host:6379/0?ssl_cert_reqs=none") == "redis://host:6379/0?ssl_cert_reqs=none"


@pytest.mark.parametrize(
    "url,expected",
    [
        ("foo", "foo"),
        ("http://u:p@e.com//foo", "http://u:**@e.com//foo"),
        ("redis://:p1@a:1/0;redis://u:p;2@b:2/0", "redis://:**@a:1/0;redis://u:**@b:2/0"),
        ("postgresql://u:p@a:1,b:2/db?sslpassword=p", "postgresql://u:**@a:1,b:2/db?sslpassword=**"),
        ("postgresql://u:p@[::1]:1,[fe80::1]:2,c/db", "postgresql://u:**@[::1]:1,[fe80::1]:2,c/db"),
        ("postgresql://a/db?user=u&password=p&sslmode=require", "postgresql://a/db?user=u&password=**&sslmode=require"),
        ("redis://a/0?ssl_password=p", "redis://a/0?ssl_password=**"),
        ("redis://:p/w@a:1/0", "<unparsable url>"),
        ("redis://:p@[fe80::1%25eth0]:6379/0", "redis://:**@[fe80::1%25eth0]:6379/0"),
        ("amqp://u:p@a:5672/%2Fvhost", "amqp://u:**@a:5672/%2Fvhost"),
        ("sentinel://:p@a:1/0;u:p@b:2/0", "sentinel://:**@a:1/0;u:**@b:2/0"),
        ("u:p/w@b:2/0?password=p", "u:**@b:2/0?password=**"),
        ("redis://:12/w@a:1/0", "redis://:**@a:1/0"),
        ("https://a/0?access_token=p&client_secret=p", "https://a/0?access_token=**&client_secret=**"),
        ("host=a password='p \\' w' sslpassword=p user=u", "host=a password=** sslpassword=** user=u"),
    ],
)
def test_maybe_sanitize_url(url, expected):
    assert maybe_sanitize_url(url) == expected
    assert maybe_sanitize_url("http://u:p@e.com//foo") == "http://u:**@e.com//foo"


@pytest.mark.parametrize("read", [url_to_parts, Transport, lambda url: Connection(url).info()])
def test_the_error_for_a_bad_port_does_not_show_it(read):
    url = "redis://:hush/w@a:1/0"
    with pytest.raises(ValueError, match="port") as excinfo:
        read(url)
    assert "hush" not in "".join(traceback.format_exception(excinfo.value))
