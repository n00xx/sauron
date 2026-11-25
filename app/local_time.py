"""The one timezone sauron shows and reasons in: America/Monterrey.

Storage stays naive UTC — every DateTime column already holds it, and moving
the stored values would mean migrating live accounts for no visible gain. What
changes is everything a person reads or types: the panel, the emails, the
evidence packets, the charts and the calendar-day boundaries (today, this
month) all use this zone instead of UTC or whatever ``TZ`` the host has.

``APP_TIMEZONE`` overrides the zone; it deliberately ignores ``TZ`` so a host
left on UTC cannot quietly bring UTC back.
"""

import logging
import os
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "America/Monterrey"
DEFAULT_FORMAT = "%Y-%m-%d %H:%M"

_logger = logging.getLogger(__name__)


def _resolve_timezone() -> ZoneInfo:
    name = (os.environ.get("APP_TIMEZONE") or "").strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        _logger.warning(
            "APP_TIMEZONE=%r is not a known timezone; using %s",
            name,
            DEFAULT_TIMEZONE,
        )
        return ZoneInfo(DEFAULT_TIMEZONE)


APP_TIMEZONE: ZoneInfo = _resolve_timezone()


def local_tz() -> ZoneInfo:
    """The app timezone, read at call time so tests can patch the module."""
    return APP_TIMEZONE


def timezone_name() -> str:
    """IANA name of the app timezone, for the browser's ``Intl`` formatting."""
    return local_tz().key


def to_local(value: datetime) -> datetime:
    """Return *value* in the app timezone; a naive value is taken as UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(local_tz())


def local_now() -> datetime:
    """Aware 'now' on the Monterrey wall clock."""
    return datetime.now(local_tz())


def parse_local_datetime(raw: str) -> datetime:
    """Parse a form value typed in the app timezone into an aware UTC datetime.

    A ``datetime-local`` input carries no offset: the admin typed their own
    wall clock. Converting before the value reaches the model matters, because
    SQLite's DateTime drops tzinfo without converting — an aware -06:00 value
    would be stored as local time and read back as UTC, six hours off.
    """
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_tz())
    return parsed.astimezone(UTC)


def format_local(
    value: datetime | str | None,
    fmt: str = DEFAULT_FORMAT,
    *,
    with_zone: bool = True,
    empty: str = "-",
) -> str:
    """'2026-11-25 14:30 CST' — a stored timestamp as Monterrey reads it.

    Accepts the ISO strings some settings hold; one that does not parse is
    returned as-is rather than hidden.
    """
    if value is None or value == "":
        return empty
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    local = to_local(value)
    text = local.strftime(fmt)
    return f"{text} {local.tzname()}" if with_zone else text


def local_day_start_utc(now: datetime | None = None) -> datetime:
    """Midnight of today in Monterrey, as aware UTC (for DB comparisons)."""
    local = to_local(now) if now is not None else local_now()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(UTC)


def local_month_start_utc(now: datetime | None = None) -> datetime:
    """The 1st of this month at Monterrey midnight, as aware UTC."""
    local = to_local(now) if now is not None else local_now()
    first = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return first.astimezone(UTC)


def sqlite_offset_modifier(now: datetime | None = None) -> str:
    """SQLite date modifier that shifts a stored UTC value to Monterrey.

    SQLite has no timezone database, so grouping by local day/hour needs the
    offset spelled out ('-360 minutes'). Monterrey has had no DST since 2022,
    so today's offset is right for every row that matters.
    """
    offset = (to_local(now) if now is not None else local_now()).utcoffset()
    minutes = int((offset or timedelta(0)).total_seconds() // 60)
    return f"{minutes:+d} minutes"
