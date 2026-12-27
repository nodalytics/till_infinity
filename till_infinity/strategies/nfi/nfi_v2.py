"""NostalgiaForInfinity V2 (GPL-3, freqtrade): three dip entries on 5m with a 1h trend, long only.

Ported from `quant-research` `research/ideas/nfi_v2.py`, which matches freqtrade 50 of 50; that
repository's `nfi_book_parity.py` compares the two trade by trade. Exits only on its own signal:
the published +1,000% ROI and -100% stop never fired there and are not ported.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderRejected,
    PositionChanged,
    PositionClosed,
    PositionOpened,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from .._book import BookPost
from .._booking import refused
from .._exit import out_of_universe
from .._record import decision, guarded, refusal
from .._sizing import quantity_for
from . import _nfi
from ._nfi import Frame, Held

RULE = "nfi_v2"
BUY = {
    "bb40_bbdelta_close": 0.017,
    "bb40_closedelta_close": 0.013,
    "bb40_tail_bbdelta": 0.445,
    "bb20_close_bblowerband": 0.992,
    "bb20_volume": 27,
    "rsi_diff": 52.438,
}
SELL = {
    "rsi_bb": 79.706,
    "rsi_main": 85.023,
    "rsi_2": 87.545,
    "rsi_diff": 0.873,
    "ema_relative": 0.03,
}


class NfiV2Config(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    #: Must be 5-minute: every threshold and the 1h frame are set on it.
    bar_type: BarType
    trade_size: Decimal = Decimal(0)
    allocation: float = 1.0
    #: Sized as if the whole price were at risk, whatever the stop, so this is the notional
    #: as a share of equity: 0.10 is a tenth of the account per entry.
    risk: float = 0.10
    #: 5m bars of history read at start; `_nfi.WARM_BARS` fills the 200-hour EMA.
    warm_bars: int = _nfi.WARM_BARS
    #: The stop as a fraction below the fill, node-held on spot; 0 places none.
    #: `TRADING_NFI_STOP_FRACTION` overrides it on a deployed desk.
    stop_fraction: float = 0.0
    #: Above 0, the stop is this many 1h ATR(14) below the fill instead; `TRADING_NFI_STOP_ATR`.
    stop_atr: float = 0.0
    #: Refuse a long unless the coin's 4h trend is up: the one gate of 30 that beat random
    #: rejection at its rate, by +0.11% a trade. `TRADING_NFI_TREND_GATE` overrides it.
    trend_gate: str = "h4"


def signals(f: Frame) -> tuple[dict[str, bool], bool]:
    """V2's three entries and its exit on the last closed candle."""
    r, lag, b, s = f.now, f.lag, BUY, SELL
    c, v = r["c"], r["v"]
    e1 = (
        c < r["sma_9"]
        and c > r["ema_200_1h"]
        and r["ema_50"] > r["ema_200"]
        and r["ema_50_1h"] > r["ema_200_1h"]
        and lag("lower", 1) > 0
        and r["bbdelta"] > c * b["bb40_bbdelta_close"]
        and r["closedelta"] > c * b["bb40_closedelta_close"]
        and r["tail"] < r["bbdelta"] * b["bb40_tail_bbdelta"]
        and c < lag("lower", 1)
        and c <= lag("c", 1)
        and v > 0
    )
    e2 = (
        c < r["sma_9"]
        and c > r["ema_200"]
        and c > r["ema_200_1h"]
        and c < r["ema_50"]
        and c < b["bb20_close_bblowerband"] * r["bb_lowerband"]
        and v < lag("volume_mean_30", 1) * b["bb20_volume"]
    )
    e3 = (
        c < r["sma_5"]
        and c > r["ema_200"]
        and c > r["ema_200_1h"]
        and r["ssl_up_1h"] > r["ssl_down_1h"]
        and r["ema_50"] > r["ema_200"]
        and r["ema_50_1h"] > r["ema_200_1h"]
        and r["rsi"] < r["rsi_1h"] - b["rsi_diff"]
        and v > 0
    )
    up = "bb_upperband"
    sell = v > 0 and (
        (
            r["rsi"] > s["rsi_bb"]
            and c > r[up]
            and lag("c", 1) > lag(up, 1)
            and lag("c", 2) > lag(up, 2)
        )
        or r["rsi"] > s["rsi_main"]
        or (c < r["ema_200"] and c > r["ema_50"] and r["rsi"] > s["rsi_2"])
        or (
            c < r["ema_200"]
            and (r["ema_200"] - c) / c < s["ema_relative"]
            and r["rsi"] > r["rsi_1h"] + s["rsi_diff"]
        )
    )
    return {"e1": e1, "e2": e2, "e3": e3}, sell


#: The exits as the signal states them, from this rule's own tables.
EXITS = "sell signal only · no target"


class NfiV2(Strategy):
    def __init__(self, config: NfiV2Config) -> None:
        super().__init__(config)
        self.frame = Frame()
        self.instrument = None
        self.held = Held()
        self.counts = dict.fromkeys(_nfi.COUNTS, 0)
        self.book = BookPost(self, RULE)

    def on_start(self) -> None:
        _nfi.start(self, RULE)

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if _nfi.ready(self, bar):
            self.decide(float(bar.close))

    def decide(self, close: float) -> None:
        arms, sell = signals(self.frame)
        if self.held.position_id is not None:
            if not self.held.leaving and sell and not any(arms.values()):
                _nfi.leave(self, "signal")
            return
        if _nfi.enters(arms, sell) and not _nfi.entering(self):
            self._enter(close, arms)

    def _enter(self, close: float, arms: dict[str, bool]) -> None:
        """Sized on the whole price, whatever the stop: the notional is what is at risk."""
        if out_of_universe(self, RULE, 1) or _nfi.taken(self, RULE):
            return
        readings = _nfi.trend(self, RULE)
        if readings is None:
            return
        qty = quantity_for(self, close, price=close)
        if qty is None:
            self.counts["unsized"] += 1
            refusal(self, rule=RULE, why="unsized", side=1, stop=close)
            return
        if refused(self, self.config.instrument_id, 1):
            return
        why = "+".join(k for k, hit in arms.items() if hit)
        tags = decision(self, rule=RULE, side=1, stop_distance=close, reason=why, **readings)
        order = self.order_factory.market(self.config.instrument_id, OrderSide.BUY, qty, tags=tags)
        self.held.entry_id = order.client_order_id
        self.counts["entries"] += 1
        self.submit_order(order)
        _nfi.announce(self, RULE, close, why, EXITS, readings)

    def on_position_opened(self, event: PositionOpened) -> None:
        _nfi.opened(self, event)

    def on_position_changed(self, event: PositionChanged) -> None:
        _nfi.changed(self, event)

    def on_order_canceled(self, event: OrderCanceled) -> None:
        _nfi.canceled(self, event)

    def on_order_denied(self, event: OrderDenied) -> None:
        _nfi.refused(self, RULE, event)

    def on_order_rejected(self, event: OrderRejected) -> None:
        _nfi.refused(self, RULE, event)

    def on_position_closed(self, event: PositionClosed) -> None:
        _nfi.closed(self, event, RULE)

    def on_historical_data(self, data: Any) -> None:
        self.book.take(data)

    def on_stop(self) -> None:
        _nfi.flatten(self)

    def on_reset(self) -> None:
        self.frame.reset()
        self.held = Held()
        self.counts = dict.fromkeys(_nfi.COUNTS, 0)
