"""Time conversion helpers.

Every time that moves through the pipeline is a timezone-aware UTC
``datetime``. Local (US Central) time is used only to decide what "the same
hour on another day" means for the no-flight-day control.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("America/Chicago")

_NEXRAD_KEY = re.compile(r"(?P<site>[A-Z]{4})(?P<stamp>\d{8}_\d{6})")


def from_epoch_ms(milliseconds: float) -> datetime:
    """Convert a Unix epoch in milliseconds to an aware UTC datetime.

    Args:
        milliseconds: Milliseconds since 1970-01-01T00:00:00Z.

    Returns:
        The same instant as a timezone-aware UTC datetime.
    """
    return datetime.fromtimestamp(milliseconds / 1000.0, UTC)


def parse_naive(text: str, source_tz: str) -> datetime:
    """Parse a timestamp with no offset and convert it to UTC.

    Args:
        text: ISO 8601 timestamp without an offset, for example
            ``2026-01-13T22:20:00.000``.
        source_tz: IANA zone the wall-clock value is expressed in.

    Returns:
        The instant as a timezone-aware UTC datetime.

    Raises:
        ValueError: If ``text`` already carries a UTC offset, because silently
            re-labelling it would shift the instant.
    """
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is not None:
        raise ValueError(f"expected a naive timestamp, got {text!r}")
    return parsed.replace(tzinfo=ZoneInfo(source_tz)).astimezone(UTC)


def iso_utc(moment: datetime) -> str:
    """Format an aware datetime as second-resolution UTC ISO 8601.

    Args:
        moment: Any timezone-aware datetime.

    Returns:
        A string such as ``2026-01-13T22:20:16Z``.

    Raises:
        ValueError: If ``moment`` is naive.
    """
    if moment.tzinfo is None:
        raise ValueError("naive datetime has no defined UTC instant")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_date(moment: datetime) -> date:
    """Return the US Central calendar date of an instant.

    Args:
        moment: Any timezone-aware datetime.

    Returns:
        The calendar date in America/Chicago.
    """
    return moment.astimezone(LOCAL_TZ).date()


def shift_local_days(moment: datetime, days: int) -> datetime:
    """Move an instant to the same local wall-clock time on another day.

    Shifting by wall clock, not by a fixed 24 hours, keeps the control window
    at the same local hour across a daylight-saving change.

    Args:
        moment: Any timezone-aware datetime.
        days: Whole local days to add (may be negative).

    Returns:
        The shifted instant as a timezone-aware UTC datetime.
    """
    wall = moment.astimezone(LOCAL_TZ).replace(tzinfo=None) + timedelta(days=days)
    return wall.replace(tzinfo=LOCAL_TZ).astimezone(UTC)


def nexrad_key_time(key: str) -> datetime:
    """Read the volume start time out of a NEXRAD Level II object key.

    Args:
        key: Object key or file name such as
            ``2026/10/20/TMSY/TMSY20261020_115713_V08``.

    Returns:
        The volume start time as a timezone-aware UTC datetime.

    Raises:
        ValueError: If the key does not contain a site and timestamp.
    """
    match = _NEXRAD_KEY.search(key.rsplit("/", 1)[-1])
    if match is None:
        raise ValueError(f"not a NEXRAD Level II key: {key!r}")
    return datetime.strptime(match["stamp"], "%Y%m%d_%H%M%S").replace(tzinfo=UTC)
