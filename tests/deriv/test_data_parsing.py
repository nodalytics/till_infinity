from __future__ import annotations

import pytest
from nautilus_trader.model.enums import AggressorSide, BarAggregation, PriceType

from till_infinity.venues.deriv.common.symbol import deriv_instrument_id
from till_infinity.venues.deriv.parsing.data import (
    bar_type_from_granularity,
    nautilus_bar_spec_to_granularity,
    parse_candle_bar,
    parse_ohlc_stream,
    parse_tick_to_quote_tick,
    parse_tick_to_trade_tick,
)

_INSTRUMENT_ID = deriv_instrument_id("R_50")


def test_parse_tick_to_quote_tick_bid_ask() -> None:
    tick = {"symbol": "R_50", "epoch": 1_700_000_000, "bid": 123.4, "ask": 123.6, "quote": 123.5}
    quote = parse_tick_to_quote_tick(tick, _INSTRUMENT_ID, price_precision=4)
    assert quote is not None
    assert float(quote.bid_price) == pytest.approx(123.4)
    assert float(quote.ask_price) == pytest.approx(123.6)
    assert quote.ts_event == 1_700_000_000_000_000_000


def test_parse_tick_to_quote_tick_fallback_to_quote() -> None:
    tick = {"symbol": "R_50", "epoch": 1_700_000_000, "quote": 100.0}
    quote = parse_tick_to_quote_tick(tick, _INSTRUMENT_ID, price_precision=4)
    assert quote is not None
    assert float(quote.bid_price) == pytest.approx(100.0)
    assert float(quote.ask_price) == pytest.approx(100.0)


def test_parse_tick_to_quote_tick_returns_none_when_no_quote() -> None:
    assert parse_tick_to_quote_tick({"symbol": "R_50"}, _INSTRUMENT_ID, 4) is None


def test_parse_tick_to_trade_tick_no_aggressor() -> None:
    tick = {"symbol": "R_50", "epoch": 1_700_000_000, "quote": 111.5, "id": "tick-id-1"}
    trade = parse_tick_to_trade_tick(tick, _INSTRUMENT_ID, price_precision=4)
    assert trade is not None
    assert float(trade.price) == pytest.approx(111.5)
    assert trade.aggressor_side == AggressorSide.NO_AGGRESSOR
    assert str(trade.trade_id) == "tick-id-1"


def test_parse_tick_to_trade_tick_returns_none_without_quote() -> None:
    assert parse_tick_to_trade_tick({"symbol": "R_50"}, _INSTRUMENT_ID, 4) is None


def test_parse_candle_bar_values() -> None:
    bar_type = bar_type_from_granularity(_INSTRUMENT_ID, 60)
    bar = parse_candle_bar(
        {"epoch": 1_700_000_060, "open": "1.1", "high": "1.5", "low": "1.0", "close": "1.4"},
        bar_type,
        price_precision=4,
    )
    assert float(bar.open) == pytest.approx(1.1)
    assert float(bar.high) == pytest.approx(1.5)
    assert float(bar.low) == pytest.approx(1.0)
    assert float(bar.close) == pytest.approx(1.4)
    assert bar.ts_event == 1_700_000_060_000_000_000


def test_parse_ohlc_stream_builds_bar_type_from_granularity() -> None:
    bar = parse_ohlc_stream(
        {
            "symbol": "R_50",
            "granularity": 300,
            "epoch": 1_700_000_300,
            "open": "2.0",
            "high": "2.2",
            "low": "1.9",
            "close": "2.1",
        },
        _INSTRUMENT_ID,
        price_precision=4,
    )
    assert bar is not None
    assert bar.bar_type.spec.step == 5
    assert bar.bar_type.spec.aggregation == BarAggregation.MINUTE
    assert bar.bar_type.spec.price_type == PriceType.LAST


@pytest.mark.parametrize(
    ("granularity", "step", "aggregation"),
    [
        (60, 1, BarAggregation.MINUTE),
        (300, 5, BarAggregation.MINUTE),
        (1800, 30, BarAggregation.MINUTE),
        (3600, 1, BarAggregation.HOUR),
        (14400, 4, BarAggregation.HOUR),
        (86400, 1, BarAggregation.DAY),
    ],
)
def test_bar_type_and_granularity_roundtrip(
    granularity: int,
    step: int,
    aggregation: BarAggregation,
) -> None:
    bar_type = bar_type_from_granularity(_INSTRUMENT_ID, granularity)
    assert bar_type.spec.step == step
    assert bar_type.spec.aggregation == aggregation
    # Round-trip: spec → granularity → same granularity.
    assert nautilus_bar_spec_to_granularity(bar_type.spec) == granularity
