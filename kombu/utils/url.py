# Originally from Kombu by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/kombu
"""URL Utilities."""

import re
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import ParseResult, parse_qsl, quote, unquote, urlencode, urlparse

if TYPE_CHECKING:
    from collections.abc import Iterable

safequote = partial(quote, safe="")

#: Splits ``;``-joined URLs. A ``;`` that is not in front of a scheme can be
#: part of a password (upstream d977c27e7).
_NEXT_URL = re.compile(r";\s*(?=[A-Za-z][A-Za-z0-9+.-]*://)")

#: Several servers in one URL, as in ``cache+memcached://h1:11211;h2:11211/``
#: and ``postgresql://h1:5432,h2:5433/db``.
_SERVER = r"(?:\[[\w:.%]+\]|[^:;,@]+)(?::\d+)?"
_SERVERS = re.compile(f"{_SERVER}(?:[;,]{_SERVER})*")

#: What ends the part of a URL with the user and the servers.
_AUTHORITY_END = re.compile("[/?#]")

#: The password of a server without a scheme, as in ``sentinel://h1:1/0;:pw@h2:2/0``.
_SERVER_PASSWORD = re.compile(r"((?:^|;)[^:;/@]*:)(?!//).*@")

#: ``password`` and ``sslpassword`` of PostgreSQL, ``ssl_password`` of Redis, and
#: what other services call it.
_QUERY_PASSWORD = re.compile(
    r"([?&][^=&#]*(?:password|passwd|secret|token|api_?key)[^=&#]*=)[^&#]*",
    re.IGNORECASE,
)

#: The passwords of a libpq connection string, ``host=h password='a b' user=u``.
_DSN_PASSWORD = re.compile(r"((?:^|\s)\w*password\s*=\s*)(?:'(?:\\.|[^'\\])*'|(?:\\.|\S)+)", re.IGNORECASE)

#: ``redis://:1234/x@h``: digits in front of a raw ``/``, which parse as a port without a host.
_PORT_PASSWORD = re.compile(r"(?<=://:)\d+[/?#].*@")


class urlparts(NamedTuple):
    """Named tuple representing parts of the URL."""

    scheme: str
    hostname: str | None
    port: int | None
    username: str | None
    password: str | None
    path: str | None
    query: dict[str, Any]


def parsed_port(url: ParseResult) -> int | None:
    """Return the port of a parsed URL. An error does not show it, as it can be the start of a password."""
    try:
        return url.port
    except ValueError:
        raise ValueError("The port of the URL is not valid. In a password, quote `/`, `#` and `?`.") from None


def only_first_server(url: str) -> str:
    """Drop the other servers of a URL such as ``postgresql://h1:5432,h2:5433/db``."""
    scheme, separator, rest = url.partition("://")
    authority = _AUTHORITY_END.split(rest, maxsplit=1)[0]
    userinfo, at, servers = authority.rpartition("@")
    return "".join([scheme, separator, userinfo, at, servers.partition(",")[0], rest[len(authority) :]])


def url_to_parts(url: str) -> urlparts:
    """Parse URL into :class:`urlparts` tuple of components."""
    scheme = urlparse(url).scheme
    schemeless = url[len(scheme) + 3 :]
    # parse with HTTP URL semantics
    parts = urlparse("http://" + schemeless)
    path = parts.path or ""
    path = path[1:] if path and path[0] == "/" else path
    return urlparts(
        scheme,
        unquote(parts.hostname or "") or None,
        parsed_port(parts),
        unquote(parts.username or "") or None,
        unquote(parts.password or "") or None,
        unquote(path or "") or None,
        dict(parse_qsl(parts.query)),
    )


_parse_url = url_to_parts


def as_url(
    scheme: str,
    host: str | None = None,
    port: int | None = None,
    user: str | None = None,
    password: str | None = None,
    path: str | None = None,
    query: Any = None,
    sanitize: bool = False,
    mask: str = "**",
) -> str:
    """Generate URL from component parts."""
    parts: list[Any] = [f"{scheme}://"]
    if user or password:
        if user:
            parts.append(safequote(user))
        if password:
            if sanitize:
                parts.extend([":", mask] if mask else [":"])
            else:
                parts.extend([":", safequote(password)])
        parts.append("@")
    if host:
        parts.append(f"[{quote(host, safe=':')}]" if ":" in host else quote(host, safe=","))
    if port:
        parts.extend([":", port])
    parts.extend(["/", path])
    if query:
        # safe="/" keeps file paths in values such as ssl_ca_certs readable.
        parts.extend(["?", query if isinstance(query, str) else urlencode(query, safe="/", quote_via=quote)])
    return "".join(str(part) for part in parts if part)


def sanitize_url(url: str, mask: str = "**") -> str:
    """Return copy of URL with its passwords removed."""
    url = _PORT_PASSWORD.sub(lambda _: f"{mask}@", url)
    try:
        # The path as it was written: unquoted, ``%2Fa`` cannot be told from ``/a``.
        path = urlparse("http://" + url.partition("://")[2]).path.removeprefix("/")
        masked = as_url(*_parse_url(url)._replace(path=path), sanitize=True, mask=mask)
    except ValueError:
        masked = _sanitize_servers(url, mask)
    return _mask_query(masked, mask)


def _mask_query(url: str, mask: str) -> str:
    return _QUERY_PASSWORD.sub(lambda match: match[1] + mask, url)


def _sanitize_servers(url: str, mask: str) -> str:
    """Mask a URL that lists several servers, which is one bad port to ``urlparse``."""
    scheme, _, rest = url.partition("://")
    authority = _AUTHORITY_END.split(rest, maxsplit=1)[0]
    # Up to the last `@`, as for one host: `;` and `@` can be in a password.
    userinfo, at, servers = authority.rpartition("@")
    if not _SERVERS.fullmatch(servers):
        return "<unparsable url>"
    if at:
        servers = f"{userinfo.partition(':')[0]}:{mask}@{servers}"
    return f"{scheme}://{servers}{rest[len(authority) :]}"


def split_urls(urls: str | Iterable[str] | None) -> list[str]:
    """Return the URLs of a list, or of a text that joins them with ``;``."""
    if urls is None:
        return []
    if isinstance(urls, str):
        urls = _NEXT_URL.split(urls)
    else:
        urls = [part for url in urls for part in split_urls(url)]
    return [url for url in (url.strip().removesuffix(";") for url in urls) if url]


def maybe_sanitize_url(url: Any, mask: str = "**") -> Any:
    """Sanitize a url, ``;``-joined urls or a list of urls, or do nothing if url undefined."""
    if isinstance(url, (list, tuple)):
        return type(url)(maybe_sanitize_url(part, mask) for part in url)
    if not isinstance(url, str):
        return url
    if "://" in url:
        url = ";".join(sanitize_url(part, mask) for part in _NEXT_URL.split(url))
    else:
        url = _DSN_PASSWORD.sub(lambda match: match[1] + mask, _mask_query(url, mask))
    return _SERVER_PASSWORD.sub(lambda match: f"{match[1]}{mask}@", url)
