"""
Parse Deriv WebSocket data responses -> Nautilus data objects (Bar, QuoteTick, TradeTick).

Deriv wire shapes, each under its own key:

    tick     {"tick": {"symbol", "epoch", "quote", "ask", "bid"}}
    ohlc     {"ohlc": {"symbol", "epoch", "open", "high", "low", "close",
                       "granularity"}}
    candles  {"candles": [{"epoch", "open", "high", "low", "close"}], "pip_size"}

`epoch` and `granularity` are seconds, and the OHLC values arrive as strings.
**A tick's price field is `quote`, not `price`.**
"""

from __future__ import annotations

import time as _time

from nautilus_trader.model.data import Bar, BarSpecification, BarType, QuoteTick, TradeTick
from nautilus_trader.model.enums import AggregationSource, AggressorSide, BarAggregation, PriceType
from nautilus_trader.model.identifiers import InstrumentId, TradeId
from nautilus_trader.model.objects import Price, Quantity

# Deriv granularity (seconds) -> (step, BarAggregation)
_GRANULARITY_MAP: dict[int, tuple[int, BarAggregation]] = {
    60: (1, BarAggregation.MINUTE),
    120: (2, BarAggregation.MINUTE),
    180: (3, BarAggregation.MINUTE),
    300: (5, BarAggregation.MINUTE),
    600: (10, BarAggregation.MINUTE),
    900: (15, BarAggregation.MINUTE),
    1800: (30, BarAggregation.MINUTE),
    3600: (1, BarAggregation.HOUR),
    7200: (2, BarAggregation.HOUR),
    14400: (4, BarAggregation.HOUR),
    28800: (8, BarAggregation.HOUR),
    86400: (1, BarAggregation.DAY),
}

# Nautilus BarAggregation -> Deriv granularity seconds
_AGG_TO_GRANULARITY: dict[BarAggregation, dict[int, int]] = {
    BarAggregation.MINUTE: {1: 60, 2: 120, 3: 180, 5: 300, 10: 600, 15: 900, 30: 1800},
    BarAggregation.HOUR: {1: 3600, 2: 7200, 4: 14400, 8: 28800},
    BarAggregation.DAY: {1: 86400},
}


def bar_type_from_granularity(instrument_id: InstrumentId, granularity: int) -> BarType:
    """Build a Nautilus BarType from a Deriv granularity (seconds)."""
    step, agg = _GRANULARITY_MAP.get(granularity, (1, BarAggregation.MINUTE))
    spec = BarSpecification(step, agg, PriceType.LAST)
    return BarType(instrument_id, spec, AggregationSource.EXTERNAL)


def nautilus_bar_spec_to_granularity(spec: BarSpecification) -> int:
    """Convert a Nautilus BarSpecification to Deriv granularity (seconds)."""
    step_map = _AGG_TO_GRANULARITY.get(spec.aggregation, {})
    return step_map.get(spec.step, 60)


def parse_tick_to_quote_tick(
    tick: dict,
    instrument_id: InstrumentId,
    price_precision: int,
) -> QuoteTick | None:
    """
    Parse a Deriv tick message -> Nautilus QuoteTick.

    Parameters
    ----------
    tick : dict
        The ``tick`` object from a Deriv tick stream message.
        Keys: symbol, epoch, quote, ask, bid, id
    instrument_id : InstrumentId
        The instrument to assign.
    price_precision : int
        Decimal precision for prices.

    Returns
    -------
    QuoteTick | None
        None if bid/ask are missing.
    """
    bid = tick.get("bid")
    ask = tick.get("ask")

    if bid is None or ask is None:
        quote = tick.get("quote")
        if quote is None:
            return None
        bid = bid or quote
        ask = ask or quote

    epoch = tick.get("epoch")
    ts_ns = int(epoch) * 1000000000 if epoch else _time.time_ns()

    return QuoteTick(
        instrument_id=instrument_id,
        bid_price=Price(float(bid), price_precision),
        ask_price=Price(float(ask), price_precision),
        bid_size=Quantity(1, 0),
        ask_size=Quantity(1, 0),
        ts_event=ts_ns,
        ts_init=ts_ns,
    )


def parse_tick_to_trade_tick(
    tick: dict,
    instrument_id: InstrumentId,
    price_precision: int,
) -> TradeTick | None:
    """
    Parse a Deriv tick message -> Nautilus TradeTick.

    Deriv ticks don't have a trade side — we report NO_AGGRESSOR.
    """
    quote = tick.get("quote")
    if quote is None:
        return None

    epoch = tick.get("epoch")
    ts_ns = int(epoch) * 1000000000 if epoch else _time.time_ns()

    tick_id = str(tick.get("id", _time.time_ns()))

    return TradeTick(
        instrument_id=instrument_id,
        price=Price(float(quote), price_precision),
        size=Quantity(1, 0),
        aggressor_side=AggressorSide.NO_AGGRESSOR,
        trade_id=TradeId(tick_id),
        ts_event=ts_ns,
        ts_init=ts_ns,
    )


def parse_candle_bar(
    candle: dict,
    bar_type: BarType,
    price_precision: int,
) -> Bar:
    """
    Parse a single Deriv candle -> Nautilus Bar.

    Parameters
    ----------
    candle : dict
        Keys: epoch, open, high, low, close (all strings or floats).
    bar_type : BarType
        The bar type to assign.
    price_precision : int
        Decimal precision for OHLC prices.
    """
    epoch = int(candle.get("epoch", 0))
    ts_ns = epoch * 1_000_000_000

    return Bar(
        bar_type=bar_type,
        open=Price(float(candle["open"]), price_precision),
        high=Price(float(candle["high"]), price_precision),
        low=Price(float(candle["low"]), price_precision),
        close=Price(float(candle["close"]), price_precision),
        volume=Quantity(0, 0),  # Deriv doesn't provide volume on candles
        ts_event=ts_ns,
        ts_init=ts_ns,
    )


def parse_ohlc_stream(
    ohlc: dict,
    instrument_id: InstrumentId,
    price_precision: int,
) -> Bar | None:
    """
    Parse a Deriv OHLC stream message -> Nautilus Bar.

    Parameters
    ----------
    ohlc : dict
        The ``ohlc`` object from a Deriv candle subscription.
        Keys: symbol, epoch, granularity, open, high, low, close, open_time, id
    """
    granularity = int(ohlc.get("granularity", 60))
    bar_type = bar_type_from_granularity(instrument_id, granularity)

    epoch = int(ohlc.get("epoch", 0))
    ts_ns = epoch * 1_000_000_000

    return Bar(
        bar_type=bar_type,
        open=Price(float(ohlc["open"]), price_precision),
        high=Price(float(ohlc["high"]), price_precision),
        low=Price(float(ohlc["low"]), price_precision),
        close=Price(float(ohlc["close"]), price_precision),
        volume=Quantity(0, 0),
        ts_event=ts_ns,
        ts_init=ts_ns,
    )
