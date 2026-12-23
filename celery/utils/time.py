# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""Utilities related to dates, times, intervals, and timezones."""

import logging
import os
import random
import time as _time
from calendar import monthrange
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, tzinfo
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

from dateutil import tz as dateutil_tz
from dateutil.parser import isoparse
from kombu.utils.functional import reprcall
from kombu.utils.objects import cached_property
from tzlocal import get_localzone

from .functional import dictfilter
from .text import pluralize

logger = logging.getLogger(__name__)

__all__ = (
    "LocalTimezone",
    "timezone",
    "maybe_timedelta",
    "delta_resolution",
    "remaining",
    "rate",
    "weekday",
    "humanize_seconds",
    "maybe_iso8601",
    "is_naive",
    "add_seconds_to_datetime",
    "subtract_datetimes",
    "make_aware",
    "localize",
    "to_utc",
    "maybe_make_aware",
    "ffwd",
    "utcoffset",
    "adjust_timestamp",
    "get_exponential_backoff_interval",
)

C_REMDEBUG = os.environ.get("C_REMDEBUG", False)

DAYNAMES = "sun", "mon", "tue", "wed", "thu", "fri", "sat"
WEEKDAYS = dict(zip(DAYNAMES, range(7), strict=False))

MONTHNAMES = "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"
YEARMONTHS = dict(zip(MONTHNAMES, range(1, 13), strict=False))

RATE_MODIFIER_MAP = {
    "s": lambda n: n,
    "m": lambda n: n / 60.0,
    "h": lambda n: n / 60.0 / 60.0,
}

TIME_UNITS = (
    ("day", 60 * 60 * 24.0, lambda n: format(n, ".2f")),
    ("hour", 60 * 60.0, lambda n: format(n, ".2f")),
    ("minute", 60.0, lambda n: format(n, ".2f")),
    ("second", 1.0, lambda n: format(n, ".2f")),
)

ZERO = timedelta(0)

_local_timezone = None


class LocalTimezone(tzinfo):
    """Local time implementation. Provided in _Zone to the app when `enable_utc` is disabled.
    Otherwise, _Zone provides a UTC ZoneInfo instance as the timezone implementation for the application.

    Note:
        Used only when the :setting:`enable_utc` setting is disabled.
    """

    def __init__(self) -> None:
        # This code is moved in __init__ to execute it as late as possible
        # See get_default_timezone().
        self.STDOFFSET = timedelta(seconds=-_time.timezone)
        if _time.daylight:
            self.DSTOFFSET = timedelta(seconds=-_time.altzone)
        else:
            self.DSTOFFSET = self.STDOFFSET
        self.DSTDIFF = self.DSTOFFSET - self.STDOFFSET
        super().__init__()

    def __repr__(self) -> str:
        return f"<LocalTimezone: UTC{int(self.DSTOFFSET.total_seconds() / 3600):+03d}>"

    def utcoffset(self, dt: datetime | None) -> timedelta:
        # Not one of the two offsets above: a zone can change its standard time too.
        wall = (dt or datetime.now()).replace(tzinfo=None)
        return wall.replace(tzinfo=UTC, fold=0) - wall.astimezone(UTC)

    def dst(self, dt: datetime | None) -> timedelta:
        return self.DSTDIFF if self._isdst(dt) else ZERO

    def tzname(self, dt: datetime | None) -> str:
        return _time.tzname[self._isdst(dt)]

    def fromutc(self, dt: datetime) -> datetime:
        # The base tzinfo class no longer implements a DST
        # offset aware .fromutc() in Python 3 (Issue #2306).
        stamp = dt.replace(tzinfo=UTC, microsecond=0).timestamp()
        return datetime.fromtimestamp(stamp).replace(microsecond=dt.microsecond, tzinfo=self)

    def _isdst(self, dt: datetime | None) -> bool:
        if dt is None:
            return _time.localtime().tm_isdst > 0
        # A naive datetime is system local time, and its fold tells two equal
        # local times apart. One that the clock skipped comes back as a time
        # from the other side of the change (PEP 495).
        wall = dt.replace(tzinfo=None)
        stamp = wall.timestamp()
        skipped = datetime.fromtimestamp(stamp) != wall
        return (_time.localtime(stamp).tm_isdst > 0) is not skipped


class _Zone:
    """Timezone class that provides the timezone for the application.
    If `enable_utc` is disabled, local system timezone is provided as the timezone provider through local().
    Otherwise, this class provides a UTC ZoneInfo instance as the timezone provider for the application.

    Additionally this class provides a few utility methods for converting datetimes.
    """

    def tz_or_local(self, tzinfo: tzinfo | None = None) -> tzinfo:
        """Return either our local timezone or the provided timezone."""

        if tzinfo is None:
            return self.local
        return self.get_timezone(tzinfo)

    def to_local(self, dt: datetime, local=None, orig=None):
        """Converts a datetime to the local timezone."""

        if is_naive(dt):
            dt = make_aware(dt, orig or self.utc)
        return localize(dt, self.tz_or_local(local))

    def to_system(self, dt: datetime) -> datetime:
        """Converts a datetime to the system timezone."""

        # tz=None is a special case since Python 3.3, and will
        # convert to the current local timezone (Issue #2306).
        return dt.astimezone(tz=None)

    def to_local_fallback(self, dt: datetime) -> datetime:
        """Converts a datetime to the local timezone, or the system timezone."""
        if is_naive(dt):
            return make_aware(dt, self.local)
        return localize(dt, self.local)

    def get_timezone(self, zone: str | tzinfo) -> tzinfo:
        """Returns ZoneInfo timezone if the provided zone is a string, otherwise return the zone."""
        if isinstance(zone, str):
            return ZoneInfo(zone)
        return zone

    @cached_property
    def local(self) -> tzinfo:
        """Return the local system timezone for the application."""
        try:
            timezone = get_localzone()
        except Exception as ex:
            timezone = None
            logger.warning("Failed to retrieve local timezone (%s): %s", type(ex).__name__, ex)
        if timezone is None:
            return LocalTimezone()
        return timezone

    @cached_property
    def utc(self) -> tzinfo:
        """Return UTC timezone created with ZoneInfo."""
        return self.get_timezone("UTC")


timezone = _Zone()


def maybe_timedelta(delta: float | timedelta) -> timedelta:
    """Convert integer to timedelta, if argument is an integer."""
    if isinstance(delta, (int, float)):
        return timedelta(seconds=delta)
    return delta


def delta_resolution(dt: datetime, delta: timedelta) -> datetime:
    """Round a :class:`~datetime.datetime` to the resolution of timedelta.

    If the :class:`~datetime.timedelta` is in days, the
    :class:`~datetime.datetime` will be rounded to the nearest days,
    if the :class:`~datetime.timedelta` is in hours the
    :class:`~datetime.datetime` will be rounded to the nearest hour,
    and so on until seconds, which will just return the original
    :class:`~datetime.datetime`.
    """
    secs = max(delta.total_seconds(), 0)

    resolutions = ((3, lambda x: x / 86400), (4, lambda x: x / 3600), (5, lambda x: x / 60))

    args = dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second
    for res, predicate in resolutions:
        if predicate(secs) >= 1.0:
            # Keep the same occurrence when rounding a repeated local time.
            return datetime(*args[:res], tzinfo=dt.tzinfo, fold=dt.fold)  # type: ignore[arg-type,misc]
    return dt


def _relative_end_dates(dt: datetime, delta: timedelta) -> list[datetime]:
    """Return the UTC occurrences of a rounded local deadline."""
    rounded = delta_resolution(dt, delta).replace(microsecond=0)
    dates = []
    for fold in (0, 1):
        candidate = rounded.replace(fold=fold)
        if candidate.tzinfo is not None and _is_imaginary(candidate, candidate.tzinfo):
            resolved = dateutil_tz.resolve_imaginary(candidate)
            # Some tz implementations take a rollback for a gap. A real gap
            # resolves forwards, never backwards.
            candidate = max(candidate, resolved)
        dates.append(candidate.astimezone(timezone.utc))
    return dates


def remaining(
    start: datetime, ends_in: timedelta | ffwd, now: datetime | None = None, relative: bool = False
) -> timedelta:
    """Calculate the real remaining time for a start date and a timedelta.

    For example, "how many seconds left for 30 seconds after start?"

    A :class:`~datetime.timedelta` counts elapsed time, so across a DST change
    a day is 24 hours, not the same wall clock time the next day. For relative
    schedules the deadline is the last rounded local boundary at or before
    ``start + ends_in`` in real time, never at or before ``start``; intervals
    of a day or more count calendar days.

    Arguments:
        start (~datetime.datetime): Starting date.
        ends_in (~datetime.timedelta, ~celery.utils.time.ffwd): The end delta.
        relative (bool): If enabled the end time will be calculated
            using :func:`delta_resolution` (i.e., rounded to the
            resolution of `ends_in`).
        now (~datetime.datetime): Current time and date.
            Defaults to :func:`datetime.now(timezone.utc)`.

    Returns:
        ~datetime.timedelta: Remaining time.
    """
    now = now or datetime.now(UTC)
    if isinstance(ends_in, timedelta) and not (relative and ends_in >= timedelta(days=1)):
        end_date = add_seconds_to_datetime(start, ends_in.total_seconds())
    else:
        # Day-resolution relative schedules advance by local calendar days:
        # elapsed-time addition can land on the wrong date across DST.
        end_date = start + ends_in
    if relative:
        if not isinstance(ends_in, timedelta):
            raise TypeError(f"a relative deadline needs a timedelta, not {type(ends_in).__name__}")
        candidates = _relative_end_dates(end_date, ends_in)
        start_utc = start.astimezone(timezone.utc)
        if ends_in >= timedelta(days=1):
            # The first midnight after start, including a repeated midnight
            # whose first occurrence has already passed.
            future = [dt for dt in candidates if dt > start_utc]
            end_date = min(future, default=end_date.astimezone(timezone.utc))
        else:
            end_utc = start_utc + ends_in
            # Rounding can enter a repeated period even when the unrounded
            # time is outside it, so choose by the UTC occurrence.
            before_end = [dt for dt in candidates if dt <= end_utc]
            rounded = max(before_end) if before_end else min(candidates)
            if ends_in >= timedelta(minutes=1) and rounded <= start_utc:
                # A partial-hour rollback can put the rounded boundary before
                # start. Consider the next clock boundary and the calendar
                # boundary too, both occurrences of each.
                unit = timedelta(hours=1) if ends_in >= timedelta(hours=1) else timedelta(minutes=1)
                candidates += _relative_end_dates(end_date + unit, ends_in)
                candidates += _relative_end_dates(start + ends_in, ends_in)
                future = [dt for dt in candidates if dt > start_utc]
                before_end = [dt for dt in future if dt <= end_utc]
                rounded = max(before_end) if before_end else min(future, default=end_utc)
            end_date = rounded

    # Using UTC to calculate real time difference.
    # Python by default uses wall time in arithmetic between datetimes with
    # equal non-UTC timezones.
    now_utc = now.astimezone(timezone.utc)
    end_date_utc = end_date.astimezone(timezone.utc)
    ret = end_date_utc - now_utc
    if C_REMDEBUG:  # pragma: no cover
        print(
            f"rem: NOW:{now!r} NOW_UTC:{now_utc!r} START:{start!r} ENDS_IN:{ends_in!r} "
            f"END_DATE:{end_date} END_DATE_UTC:{end_date_utc!r} REM:{ret}"
        )
    return ret


def rate(r: str) -> float:
    """Convert rate string (`"100/m"`, `"2/h"` or `"0.5/s"`) to seconds."""
    if r:
        if isinstance(r, str):
            ops, _, modifier = r.partition("/")
            return RATE_MODIFIER_MAP[modifier or "s"](float(ops)) or 0
        return r or 0
    return 0


def weekday(name: str) -> int:
    """Return the position of a weekday: 0 - 7, where 0 is Sunday.

    Example:
        >>> weekday('sunday'), weekday('sun'), weekday('mon')
        (0, 0, 1)
    """
    abbreviation = name[0:3].lower()
    try:
        return WEEKDAYS[abbreviation]
    except KeyError:
        # Show original day name in exception, instead of abbr.
        raise KeyError(name) from None


def yearmonth(name: str) -> int:
    """Return the position of a month: 1 - 12, where 1 is January.

    Example:
        >>> yearmonth('january'), yearmonth('jan'), yearmonth('may')
        (1, 1, 5)
    """
    abbreviation = name[0:3].lower()
    try:
        return YEARMONTHS[abbreviation]
    except KeyError:
        # Show original day name in exception, instead of abbr.
        raise KeyError(name) from None


def humanize_seconds(secs: float, prefix: str = "", sep: str = "", now: str = "now", microseconds: bool = False) -> str:
    """Show seconds in human form.

    For example, 60 becomes "1 minute", and 7200 becomes "2 hours".

    Arguments:
        prefix (str): can be used to add a preposition to the output
            (e.g., 'in' will give 'in 1 second', but add nothing to 'now').
        now (str): Literal 'now'.
        microseconds (bool): Include microseconds.
    """
    scaled = float(format(float(secs), ".2f"))
    for unit, divider, formatter in TIME_UNITS:
        if scaled >= divider:
            w = scaled / float(divider)
            return f"{prefix}{sep}{formatter(w)} {pluralize(w, unit)}"
    if microseconds and scaled > 0.0:
        return f"{prefix}{sep}{scaled:.2f} seconds"
    return now


def maybe_iso8601(dt: datetime | str | None) -> datetime | None:
    """Either ``datetime | str -> datetime`` or ``None -> None``."""
    if not dt:
        return None
    if isinstance(dt, datetime):
        return dt
    return isoparse(dt)


def is_naive(dt: datetime) -> bool:
    """Return True if :class:`~datetime.datetime` is naive, meaning it doesn't have timezone info set."""
    return dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None


def add_seconds_to_datetime(dt: datetime, seconds: float) -> datetime:
    """Add elapsed seconds, so that a DST change in between does not shift the result."""
    delta = timedelta(seconds=seconds)
    if is_naive(dt):
        return dt + delta
    return (dt.astimezone(UTC) + delta).astimezone(dt.tzinfo)


def subtract_datetimes(end: datetime, start: datetime) -> timedelta:
    """Return the elapsed time between two datetimes, taking a naive one as UTC."""
    return maybe_make_aware(end).astimezone(UTC) - maybe_make_aware(start).astimezone(UTC)


def _can_detect_ambiguous(tz: tzinfo) -> bool:
    """Helper function to determine if a timezone can detect ambiguous times using dateutil."""

    return isinstance(tz, ZoneInfo) or hasattr(tz, "is_ambiguous")


def _is_ambiguous(dt: datetime, tz: tzinfo) -> bool:
    """Helper function to determine if a timezone is ambiguous using python's dateutil module.

    Returns False if the timezone cannot detect ambiguity, or if there is no ambiguity, otherwise True.

    In order to detect ambiguous datetimes, the timezone must be built using ZoneInfo, or have an is_ambiguous
    method. Previously, pytz timezones would throw an AmbiguousTimeError if the localized dt was ambiguous,
    but now we need to specifically check for ambiguity with dateutil, as pytz is deprecated.
    """

    return _can_detect_ambiguous(tz) and dateutil_tz.datetime_ambiguous(dt)


def _is_imaginary(dt: datetime, tz: tzinfo) -> bool:
    """Return True if `dt` names a wall clock time that a DST gap skipped over."""

    if not _can_detect_ambiguous(tz):
        return False

    try:
        return not dateutil_tz.datetime_exists(dt, tz)
    except ValueError:
        # A tz that answers `is_ambiguous` but cannot do transition arithmetic.
        return False


def make_aware(dt: datetime, tz: tzinfo) -> datetime:
    """Set timezone for a :class:`~datetime.datetime` object."""

    dt = dt.replace(tzinfo=tz)
    if _is_imaginary(dt, tz):
        # Spring forward: nothing ever happened at this wall clock time, so name
        # the instant it would have been rather than an hour that does not exist
        # (upstream c30f42ad2). Checked before ambiguity rather than nested
        # inside it as upstream does: dateutil reports a gap as "ambiguous" too,
        # but that is an accident of how it compares the two folds, not
        # something to build on.
        return dateutil_tz.resolve_imaginary(dt)
    if _is_ambiguous(dt, tz):
        dt = min(dt.replace(fold=0), dt.replace(fold=1))
    return dt


def localize(dt: datetime, tz: tzinfo) -> datetime:
    """Convert aware :class:`~datetime.datetime` to another timezone.

    Using a ZoneInfo timezone will give the most flexibility in terms of ambiguous DST handling.
    """
    if is_naive(dt):  # Ensure timezone aware datetime
        dt = make_aware(dt, tz)
    if dt.tzinfo == ZoneInfo("UTC"):
        dt = dt.astimezone(tz)  # Always safe to call astimezone on utc zones
    return dt


def to_utc(dt: datetime) -> datetime:
    """Convert naive :class:`~datetime.datetime` to UTC."""
    return make_aware(dt, timezone.utc)


def maybe_make_aware(dt: datetime, tz: tzinfo | None = None, naive_as_utc: bool = True) -> datetime:
    """Convert dt to aware datetime, do nothing if dt is already aware."""
    if is_naive(dt):
        if naive_as_utc:
            dt = to_utc(dt)
        return localize(
            dt,
            timezone.utc if tz is None else timezone.tz_or_local(tz),
        )
    return dt


class ffwd:
    """Version of ``dateutil.relativedelta`` that only supports addition."""

    def __init__(
        self,
        year=None,
        month=None,
        weeks=0,
        weekday=None,
        day=None,
        hour=None,
        minute=None,
        second=None,
        microsecond=None,
    ):
        # weekday is also a function in outer scope.
        self.year = year
        self.month = month
        self.weeks = weeks
        self.weekday = weekday
        self.day = day
        self.hour = hour
        self.minute = minute
        self.second = second
        self.microsecond = microsecond
        self.days = weeks * 7

    def __repr__(self) -> str:
        return reprcall("ffwd", (), self._fields(weeks=self.weeks, weekday=self.weekday))

    def __radd__(self, other: Any) -> Any:
        if not isinstance(other, date):
            return NotImplemented
        year = self.year or other.year
        month = self.month or other.month
        day = min(monthrange(year, month)[1], self.day or other.day)
        ret = other.replace(**dict(dictfilter(self._fields()), year=year, month=month, day=day))
        if self.weekday is not None:
            ret += timedelta(days=(7 - ret.weekday() + self.weekday) % 7)
        return ret + timedelta(days=self.days)

    def _fields(self, **extra: Any) -> dict[str, Any]:
        return dictfilter(
            {
                "year": self.year,
                "month": self.month,
                "day": self.day,
                "hour": self.hour,
                "minute": self.minute,
                "second": self.second,
                "microsecond": self.microsecond,
            },
            **extra,
        )


def utcoffset(time: ModuleType = _time, localtime: Callable[..., _time.struct_time] = _time.localtime) -> float:
    """Return the current offset to UTC in hours."""
    # Not floor division: India is 5.5 hours east and Nepal 5.75 (upstream 208a80365).
    if localtime().tm_isdst:
        return time.altzone / 3600
    return time.timezone / 3600


def adjust_timestamp(ts: float, offset: float, here: Callable[..., float] = utcoffset) -> float:
    """Adjust timestamp based on provided utcoffset."""
    return ts - (offset - here()) * 3600


def get_exponential_backoff_interval(factor: int, retries: int, maximum: int, full_jitter: bool = False) -> int:
    """Calculate the exponential backoff wait time."""
    # Will be zero if factor equals 0
    countdown = min(maximum, factor * (2**retries))
    # Full jitter according to
    # https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/
    if full_jitter:
        countdown = random.randrange(countdown + 1)
    # Adjust according to maximum wait time and account for negative values.
    return max(0, countdown)
