"""Deriv candles become one bar per closed candle, stamped at its close, in a spec it serves."""

from __future__ import annotations

import pytest
from nautilus_trader.model.data import BarSpecification, BarType
from nautilus_trader.model.enums import BarAggregation, PriceType

from till_infinity.venues.deriv.parsing.data import (
    NS,
    CandleCloser,
    bar_from_closed,
    closed_candles,
    nautilus_bar_spec_to_granularity,
)

T0 = 1_797_188_220
BAR_TYPE = BarType.from_str("R_75.DERIV-1-MINUTE-LAST-EXTERNAL")


def _frame(open_time, close, epoch=None):
    return {
        "symbol": "R_75",
        "granularity": 60,
        "open_time": open_time,
        "epoch": epoch or open_time + 1,
        "open": "100",
        "high": "110",
        "low": "90",
        "close": close,
    }


def test_a_candle_closes_on_the_first_frame_of_the_next_with_its_last_update():
    closer = CandleCloser()
    assert closer.update(_frame(T0, "101")) is None
    assert closer.update(_frame(T0, "102", epoch=T0 + 59)) is None
    closed = closer.update(_frame(T0 + 60, "103"))
    assert closed is not None
    assert closed.contiguous
    bar = bar_from_closed(closed, BAR_TYPE, 2, 0)
    assert float(bar.close) == 102.0
    assert bar.ts_event == (T0 + 60) * NS


def test_a_late_frame_for_a_closed_candle_does_not_reopen_it():
    """Frames can arrive out of order across a reconnect; a republished bar is a duplicate."""
    closer = CandleCloser()
    closer.update(_frame(T0, "101"))
    closer.update(_frame(T0 + 60, "103"))
    assert closer.update(_frame(T0, "101")) is None
    assert closer.update(_frame(T0 + 120, "104")).opened == T0 + 60


def test_a_gap_in_frames_is_reported_so_the_candle_can_be_refetched():
    """After a disconnect the held candle may be missing its last ticks; the
    contiguous close is the control."""
    closer = CandleCloser()
    closer.update(_frame(T0, "101"))
    assert not closer.update(_frame(T0 + 180, "103")).contiguous


def test_history_drops_the_candle_still_forming():
    candles = [
        {"epoch": T0 + 60 * i, "open": "1", "high": "1", "low": "1", "close": "1"} for i in range(3)
    ]
    now = (T0 + 150) * NS
    bars = closed_candles(candles, BAR_TYPE, 2, now)
    assert [b.ts_event for b in bars] == [(T0 + 60) * NS, (T0 + 120) * NS]


@pytest.mark.parametrize(
    ("step", "aggregation", "seconds"),
    [
        (1, BarAggregation.MINUTE, 60),
        (4, BarAggregation.HOUR, 14_400),
        (1, BarAggregation.DAY, 86_400),
    ],
)
def test_a_served_spec_maps_to_its_granularity(step, aggregation, seconds):
    assert (
        nautilus_bar_spec_to_granularity(BarSpecification(step, aggregation, PriceType.LAST))
        == seconds
    )


def test_an_unserved_spec_is_refused_rather_than_served_as_one_minute():
    """Serving 1-minute bars under a 4-minute name is the failure this guards."""
    with pytest.raises(ValueError, match="no 4-MINUTE-LAST candles"):
        nautilus_bar_spec_to_granularity(BarSpecification(4, BarAggregation.MINUTE, PriceType.LAST))


def test_without_open_time_a_candle_opens_on_its_granularity_boundary():
    """A stream frame's `epoch` is its last tick; read as the open, every tick
    would close a candle. Two ticks inside one minute stay one candle."""
    closer = CandleCloser()
    frame = {k: v for k, v in _frame(T0, "101").items() if k != "open_time"}
    assert closer.update({**frame, "epoch": T0 + 2}) is None
    assert closer.update({**frame, "epoch": T0 + 59}) is None
    closed = closer.update({**frame, "epoch": T0 + 61})
    assert closed.opened == T0
    assert closed.contiguous


def test_a_bar_at_or_before_the_last_published_never_reaches_a_rule_again():
    """Each live bar is a decision, so a repeat or an older one re-sent after a reconnect
    is a second entry. The later bar is the control: a new candle is still published."""
    from types import SimpleNamespace

    from till_infinity.venues.deriv.data import DerivDataClient

    published: list = []
    client = SimpleNamespace(_last_bar_ns={}, _handle_data=published.append)
    candles = [
        {"epoch": T0 + 60 * i, "open": "100", "high": "110", "low": "90", "close": "100"}
        for i in range(4)
    ]
    first, second, third, fourth = closed_candles(candles, BAR_TYPE, 2, (T0 + 600) * NS)
    for bar in (second, second, first, third, second, fourth):
        DerivDataClient._publish_bar(client, bar)
    assert published == [second, third, fourth]
