"""Tests for time conversion."""

# Test names state what is checked, so per-test docstrings are omitted (ruff D103 too).
# pylint: disable=missing-function-docstring

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from droneradar import timeutil


def test_from_epoch_ms_is_utc():
    moment = timeutil.from_epoch_ms(1768342816147)
    assert moment.tzinfo is UTC
    assert moment == datetime(2026, 1, 13, 22, 20, 16, 147000, tzinfo=UTC)


def test_parse_naive_utc_is_identity():
    moment = timeutil.parse_naive("2026-01-13T22:20:00.000", "UTC")
    assert moment == datetime(2026, 1, 13, 22, 20, tzinfo=UTC)


def test_parse_naive_central_standard_time():
    moment = timeutil.parse_naive("2026-01-13T16:20:00", "America/Chicago")
    assert moment == datetime(2026, 1, 13, 22, 20, tzinfo=UTC)


def test_parse_naive_central_daylight_time():
    moment = timeutil.parse_naive("2026-07-04T22:25:00", "America/Chicago")
    assert moment == datetime(2026, 7, 5, 3, 25, tzinfo=UTC)


def test_parse_naive_either_side_of_spring_forward():
    before = timeutil.parse_naive("2026-03-08T01:30:00", "America/Chicago")
    after = timeutil.parse_naive("2026-03-08T03:30:00", "America/Chicago")
    assert before == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)
    assert after == datetime(2026, 3, 8, 8, 30, tzinfo=UTC)
    assert after - before == timedelta(hours=1)


def test_parse_naive_rejects_offset():
    with pytest.raises(ValueError, match="naive"):
        timeutil.parse_naive("2026-01-13T22:20:00+00:00", "UTC")


def test_iso_utc_converts_other_offsets():
    central = timezone(timedelta(hours=-6))
    assert timeutil.iso_utc(datetime(2026, 1, 13, 16, 20, 16, tzinfo=central)) == (
        "2026-01-13T22:20:16Z"
    )


def test_iso_utc_rejects_naive():
    with pytest.raises(ValueError, match="naive"):
        timeutil.iso_utc(datetime(2026, 1, 13, 16, 20))


def test_local_date_rolls_back_across_utc_midnight():
    assert timeutil.local_date(datetime(2026, 2, 14, 0, 43, tzinfo=UTC)) == date(2026, 2, 13)


def test_shift_local_days_is_24h_away_from_dst():
    moment = datetime(2026, 6, 10, 20, 0, tzinfo=UTC)
    assert timeutil.shift_local_days(moment, 2) == moment + timedelta(hours=48)


def test_shift_local_days_keeps_wall_clock_across_fall_back():
    # 12:00 CDT on 31 October is 17:00Z; 12:00 CST on 1 November is 18:00Z.
    moment = datetime(2026, 10, 31, 17, 0, tzinfo=UTC)
    assert timeutil.shift_local_days(moment, 1) == datetime(2026, 11, 1, 18, 0, tzinfo=UTC)


def test_shift_local_days_keeps_wall_clock_across_spring_forward():
    # 12:00 CST on 7 March is 18:00Z; 12:00 CDT on 8 March is 17:00Z.
    moment = datetime(2026, 3, 7, 18, 0, tzinfo=UTC)
    assert timeutil.shift_local_days(moment, 1) == datetime(2026, 3, 8, 17, 0, tzinfo=UTC)


def test_shift_local_days_round_trip():
    moment = datetime(2026, 10, 30, 23, 18, 41, tzinfo=UTC)
    assert timeutil.shift_local_days(timeutil.shift_local_days(moment, 5), -5) == moment


def test_nexrad_key_time():
    key = "2026/10/20/TMSY/TMSY20261020_115713_V08"
    assert timeutil.nexrad_key_time(key) == datetime(2026, 10, 20, 11, 57, 13, tzinfo=UTC)
    assert timeutil.nexrad_key_time("KHDC20260113_001008_V06") == datetime(
        2026, 1, 13, 0, 10, 8, tzinfo=UTC
    )


def test_nexrad_key_time_rejects_other_names():
    with pytest.raises(ValueError, match="NEXRAD"):
        timeutil.nexrad_key_time("plan.csv")
