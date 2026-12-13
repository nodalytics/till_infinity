"""`trading_times` as sessions: the market-hours gate refuses a buy only when this says closed."""

from __future__ import annotations

from datetime import UTC, datetime

from till_infinity.venues.deriv.parsing.trading_times import market_hours

EVERY_DAY = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


def _hours(opens, closes, days=EVERY_DAY):
    symbol = {
        "underlying_symbol": "X",
        "times": {"open": opens, "close": closes},
        "trading_days": days,
    }
    return market_hours({"markets": [{"submarkets": [{"symbols": [symbol]}]}]})["X"]


def _at(hh, mm=0, ss=0, day=14):
    return datetime(2026, 12, day, hh, mm, ss, tzinfo=UTC)


def test_open_to_the_end_of_the_day_includes_its_last_second():
    """`23:59:59` means open to the end; read literally, the last second would be closed."""
    hours = _hours(["00:00:00"], ["23:59:59"])
    assert hours.open_at(_at(0))
    assert hours.open_at(_at(23, 59, 59))


def test_a_market_closed_all_day_is_closed_at_every_hour():
    hours = _hours(["--"], ["--"])
    assert not any(hours.open_at(_at(h)) for h in range(24))


def test_a_split_session_is_closed_in_its_gap_and_open_either_side():
    hours = _hours(["01:00:00", "13:00:00"], ["11:00:00", "20:00:00"])
    assert hours.open_at(_at(10, 59))
    assert not hours.open_at(_at(12))
    assert hours.open_at(_at(13))
    assert not hours.open_at(_at(20))


def test_a_day_outside_trading_days_is_closed_whatever_the_times():
    """2026-12-13 is a Sunday; the Monday after is the control."""
    hours = _hours(["00:00:00"], ["23:59:59"], days=["Mon", "Tue", "Wed", "Thu", "Fri"])
    assert not hours.open_at(_at(12, day=13))
    assert hours.open_at(_at(12, day=14))
