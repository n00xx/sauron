"""Monterrey is the zone sauron shows and counts days in; storage stays UTC."""

import datetime
import importlib
from zoneinfo import ZoneInfo

import pytest

from app import local_time

MONTERREY = ZoneInfo("America/Monterrey")
# 02:17 UTC on Oct 3 is 20:17 on Oct 2 in Monterrey (UTC-6, no DST since 2022).
# Naive UTC, as SQLite returns it.
STORED = datetime.datetime(2026, 10, 3, 2, 17, tzinfo=datetime.UTC).replace(tzinfo=None)


@pytest.fixture
def reload_local_time(monkeypatch):
    """Re-resolve the zone under a patched environment, then restore it."""

    def _reload(**env):
        for key, value in env.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        return importlib.reload(local_time)

    yield _reload
    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    importlib.reload(local_time)


def test_default_zone_is_monterrey_even_when_tz_is_utc(reload_local_time):
    module = reload_local_time(APP_TIMEZONE=None, TZ="UTC")
    assert module.local_tz() == MONTERREY
    assert module.timezone_name() == "America/Monterrey"


def test_app_timezone_overrides_the_default(reload_local_time):
    module = reload_local_time(APP_TIMEZONE="America/Mexico_City")
    assert module.timezone_name() == "America/Mexico_City"


def test_unknown_app_timezone_falls_back_to_monterrey(reload_local_time):
    module = reload_local_time(APP_TIMEZONE="Not/AZone")
    assert module.local_tz() == MONTERREY


def test_format_local_converts_naive_utc_and_labels_the_zone():
    assert local_time.format_local(STORED) == "2026-10-02 20:17 CST"


def test_format_local_without_zone_label():
    assert local_time.format_local(STORED, "%Y-%m-%d", with_zone=False) == "2026-10-02"


def test_format_local_accepts_iso_strings_and_empty_values():
    assert (
        local_time.format_local("2026-10-03T02:17:00+00:00") == "2026-10-02 20:17 CST"
    )
    assert local_time.format_local("2026-10-03T02:17:00Z") == "2026-10-02 20:17 CST"
    assert local_time.format_local(None) == "-"
    assert local_time.format_local("", empty="") == ""
    assert local_time.format_local("garbage") == "garbage"


def test_parse_local_datetime_reads_wall_clock_and_returns_utc():
    parsed = local_time.parse_local_datetime("2026-10-02T20:17")
    assert parsed == datetime.datetime(2026, 10, 3, 2, 17, tzinfo=datetime.UTC)


def test_day_and_month_start_are_monterrey_midnight_in_utc():
    # 03:00 UTC on Nov 1 is still Oct 31 in Monterrey.
    now = datetime.datetime(2026, 11, 1, 3, 0, tzinfo=datetime.UTC)
    assert local_time.local_day_start_utc(now) == datetime.datetime(
        2026, 10, 31, 6, 0, tzinfo=datetime.UTC
    )
    assert local_time.local_month_start_utc(now) == datetime.datetime(
        2026, 10, 1, 6, 0, tzinfo=datetime.UTC
    )


def test_sqlite_offset_modifier_is_minus_six_hours():
    assert local_time.sqlite_offset_modifier() == "-360 minutes"


def test_sqlite_modifier_shifts_a_late_evening_session_to_the_local_day(session):
    from sqlalchemy import func, select

    from app.extensions import db

    row = db.session.execute(
        select(
            func.date(func.datetime("2026-10-03 02:17:00", "-360 minutes")),
            func.strftime("%H", func.datetime("2026-10-03 02:17:00", "-360 minutes")),
        )
    ).one()
    assert tuple(row) == ("2026-10-02", "20")
