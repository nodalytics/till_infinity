"""Deriv market-data frames into Nautilus `QuoteTick`, `TradeTick` and `Bar`.

    tick     {"tick": {"symbol", "epoch", "quote", "ask", "bid", "id"}}
    ohlc     {"ohlc": {"symbol", "open_time", "epoch", "granularity", "open", ... "close"}}
    candles  {"candles": [{"epoch", "open", "high", "low", "close"}]}

`epoch` and `granularity` are seconds. A candle's `epoch` is its **open**; an
`ohlc` frame's `epoch` is its latest tick and `open_time` its open. A `Bar`'s
`ts_event` is its **close**, so every bar here is stamped open + granularity.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nautilus_trader.model.data import Bar, BarSpecification, BarType, QuoteTick, TradeTick
from nautilus_trader.model.enums import AggregationSource, AggressorSide, BarAggregation, PriceType
from nautilus_trader.model.identifiers import InstrumentId, TradeId
from nautilus_trader.model.objects import Price, Quantity

from till_infinity.venues.deriv.parsing.instruments import UNDERLYING_SIZE_PRECISION

NS = 1_000_000_000

#: The granularities `ticks_history` accepts, in seconds, as Nautilus specs.
GRANULARITIES: dict[int, tuple[int, BarAggregation]] = {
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
_SPEC_TO_GRANULARITY = {spec: seconds for seconds, spec in GRANULARITIES.items()}


def symbol_of(frame: dict[str, Any]) -> str:
    """The instrument a frame is about, under either spelling of the field."""
    return frame.get("underlying_symbol") or frame.get("symbol") or ""


def bar_type_from_granularity(
    instrument_id: InstrumentId,
    granularity: int,
    price_type: PriceType = PriceType.LAST,
) -> BarType:
    step, aggregation = GRANULARITIES[granularity]
    spec = BarSpecification(step, aggregation, price_type)
    return BarType(instrument_id, spec, AggregationSource.EXTERNAL)


def nautilus_bar_spec_to_granularity(spec: BarSpecification) -> int:
    """Deriv's granularity for a spec. Raises `ValueError` for one the venue cannot serve."""
    seconds = _SPEC_TO_GRANULARITY.get((spec.step, spec.aggregation))
    if seconds is None:
        raise ValueError(
            f"Deriv has no {spec} candles; it serves {sorted(GRANULARITIES)} seconds",
        )
    return seconds


def parse_tick_to_quote_tick(
    tick: dict[str, Any],
    instrument_id: InstrumentId,
    price_precision: int,
    ts_init: int,
) -> QuoteTick | None:
    """A quote from a tick; bid and ask fall back to `quote` where the feed has no book."""
    quote = tick.get("quote")
    bid = tick.get("bid", quote)
    ask = tick.get("ask", quote)
    if bid is None or ask is None or tick.get("epoch") is None:
        return None
    return QuoteTick(
        instrument_id=instrument_id,
        bid_price=Price(float(bid), price_precision),
        ask_price=Price(float(ask), price_precision),
        bid_size=Quantity(1, UNDERLYING_SIZE_PRECISION),
        ask_size=Quantity(1, UNDERLYING_SIZE_PRECISION),
        ts_event=int(tick["epoch"]) * NS,
        ts_init=ts_init,
    )


def parse_tick_to_trade_tick(
    tick: dict[str, Any],
    instrument_id: InstrumentId,
    price_precision: int,
    ts_init: int,
) -> TradeTick | None:
    """A print at `quote`. Deriv reports no trades, so size is 1 and there is no aggressor.
    Identified by its epoch: a tick's `id` is its subscription's, the same on every tick."""
    quote = tick.get("quote")
    if quote is None or tick.get("epoch") is None:
        return None
    return TradeTick(
        instrument_id=instrument_id,
        price=Price(float(quote), price_precision),
        size=Quantity(1, UNDERLYING_SIZE_PRECISION),
        aggressor_side=AggressorSide.NO_AGGRESSOR,
        trade_id=TradeId(f"{instrument_id.symbol.value}-{int(tick['epoch'])}"),
        ts_event=int(tick["epoch"]) * NS,
        ts_init=ts_init,
    )


def _bar(
    candle: dict[str, Any],
    bar_type: BarType,
    opened: int,
    seconds: int,
    precision: int,
    ts_init: int,
) -> Bar:
    return Bar(
        bar_type=bar_type,
        open=Price(float(candle["open"]), precision),
        high=Price(float(candle["high"]), precision),
        low=Price(float(candle["low"]), precision),
        close=Price(float(candle["close"]), precision),
        volume=Quantity(0, UNDERLYING_SIZE_PRECISION),
        ts_event=(opened + seconds) * NS,
        ts_init=ts_init,
    )


def parse_candle_bar(
    candle: dict[str, Any], bar_type: BarType, price_precision: int, ts_init: int
) -> Bar:
    """A `ticks_history` candle, whose `epoch` is its open, stamped at its close."""
    seconds = nautilus_bar_spec_to_granularity(bar_type.spec)
    return _bar(candle, bar_type, int(candle["epoch"]), seconds, price_precision, ts_init)


def closed_candles(
    candles: list[dict[str, Any]],
    bar_type: BarType,
    price_precision: int,
    now_ns: int,
) -> list[Bar]:
    """History as bars, without the candle still forming at `now_ns`."""
    seconds = nautilus_bar_spec_to_granularity(bar_type.spec)
    bars = []
    for candle in candles:
        opened = int(candle["epoch"])
        if (opened + seconds) * NS > now_ns:
            continue
        bars.append(_bar(candle, bar_type, opened, seconds, price_precision, now_ns))
    return bars


@dataclass(frozen=True)
class Closed:
    """A finished candle. `contiguous` is False when frames were missed before the next."""

    frame: dict[str, Any]
    opened: int
    seconds: int
    next_opened: int

    @property
    def contiguous(self) -> bool:
        return self.next_opened == self.opened + self.seconds


class CandleCloser:
    """Turns Deriv's per-tick `ohlc` updates into one bar per closed candle.

    The stream repeats the forming candle on every tick and never marks one
    closed, so a candle is final when the first frame of the next one arrives.
    A rule fed every update would see a new 'bar' each tick.
    """

    def __init__(self) -> None:
        self._forming: dict[tuple[str, int], tuple[int, dict[str, Any]]] = {}

    def update(self, ohlc: dict[str, Any]) -> Closed | None:
        """The candle this frame closes, or None while the same candle is still forming."""
        seconds = int(ohlc["granularity"])
        # The frame body is undocumented and its `epoch` is the last tick, not the
        # open, so without `open_time` the open is the granularity boundary.
        epoch = int(ohlc["epoch"])
        opened = int(ohlc.get("open_time") or epoch - epoch % seconds)
        key = (symbol_of(ohlc), seconds)
        held = self._forming.get(key)
        if held is not None and opened < held[0]:
            return None
        self._forming[key] = (opened, ohlc)
        if held is None or opened == held[0]:
            return None
        return Closed(held[1], held[0], seconds, opened)

    def forget(self, symbol: str, granularity: int) -> None:
        self._forming.pop((symbol, granularity), None)


def bar_from_closed(closed: Closed, bar_type: BarType, price_precision: int, ts_init: int) -> Bar:
    return _bar(closed.frame, bar_type, closed.opened, closed.seconds, price_precision, ts_init)
