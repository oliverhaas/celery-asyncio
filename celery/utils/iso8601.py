"""Parse ISO 8601 dates, an old name for :meth:`datetime.datetime.fromisoformat`."""

from datetime import datetime

__all__ = ("parse_iso8601",)


def parse_iso8601(datestring: str) -> datetime:
    """Parse and convert ISO-8601 string to datetime."""
    return datetime.fromisoformat(datestring)
