"""NostalgiaForInfinity V3 (GPL-3, freqtrade): ten entries, eight exit signals and a custom exit.

Ported from `quant-research` `research/ideas/nfi_v3.py`; that repository's `nfi_book_parity.py`
compares the two trade by trade. The trailing exits divide a price difference by 100, not a
ratio, so they fire by the coin's price level - kept as published. The published -99% stop is
not ported; `stop_fraction` sets one, off by default.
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

RULE = "nfi_v3"
#: The sizing distance as a share of price, which makes `risk` the notional; not a stop.
SIZING = 0.99
B = {
    "dip0": 0.03,
    "dip1": 0.12,
    "dip2": 0.3,
    "dip3": 0.4,
    "vol1": 2.0,
    "inc1": 0.029,
    "rsi1h_min1": 45.25,
    "rsi1h_max1": 85.06,
    "rsi1": 36.64,
    "mfi1": 45.25,
    "vol2": 2.96,
    "emarel2": 0.006,
    "rsi1h_min2": 63.91,
    "rsi1h_max2": 89.94,
    "rsi1h_diff2": 38.69,
    "mfi2": 53.89,
    "bb40_bbdelta": 0.057,
    "bb40_closedelta": 0.023,
    "bb40_tail": 0.418,
    "bb20_close": 0.98,
    "bb20_volume": 24,
    "vol5": 4.12,
    "emaopen5": 0.019,
    "vol6": 1.48,
    "emaopen6": 0.033,
    "vol7": 7.04,
    "emaopen7": 0.02,
    "rsi7": 41.09,
    "rsi8": 46.0,
    "vol9": 17.0,
    "bboff9": 0.98,
    "vol10": 9.6,
    "bboff10": 0.994,
    "rsi1h10": 30.2,
}
S = {
    "rsi_bb1": 79.5,
    "rsi_bb2": 81.0,
    "rsi_main3": 82.0,
    "rsi4": 73.4,
    "rsi1h4": 79.6,
    "emarel5": 0.024,
    "rsidiff5": 4.382,
    "rsi_under6": 87.708,
    "rsi1h7": 81.7,
    "bbrel8": 1.1,
}
CUSTOM = [
    (0.45, 50.35, "target_profit_4"),
    (0.25, 51.87, "target_profit_3"),
    (0.05, 43.37, "target_profit_2"),
    (0.01, 38.65, "target_profit_1"),
]
UNDER1, UNDER2 = 0.02, 0.025
TRAILS = [(0.166, 0.38, 0.154, "target_profit_t_1"), (0.035, 0.1, 0.045, "target_profit_t_2")]


class NfiV3Config(StrategyConfig, frozen=True):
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
    #: `_slow.GATES` name, "" for none: no gate beat random rejection on this rule under a
    #: day-clustered error. `TRADING_NFI_TREND_GATE` overrides it.
    trend_gate: str = ""


def signals(f: Frame) -> tuple[dict[str, bool], bool]:
    """V3's ten entries and eight exits on the last closed candle."""
    r, lag, b = f.now, f.lag, B
    c, o, v = r["c"], r["o"], r["v"]
    up200_1h = r["sma_200_1h"] > lag("sma_200_1h", 24)
    gap = r["ema_26"] - r["ema_12"]
    gap_prev = lag("ema_26", 1) - lag("ema_12", 1)
    vm4 = r["volume_mean_4"]
    low36 = r["open_min_36"]
    dips = (
        (o - c) / c < b["dip0"]
        and (r["open_max_2"] - c) / c < b["dip1"]
        and (r["open_max_12"] - c) / c < b["dip2"]
        and (r["open_max_144"] - c) / c < b["dip3"]
    )
    e: dict[str, bool] = {}
    e["c1"] = (
        r["ema_50_1h"] > r["ema_200_1h"]
        and r["sma_200"] > lag("sma_200", 20)
        and up200_1h
        and dips
        and vm4 * b["vol1"] > v
        and (c - low36) / low36 > b["inc1"]
        and b["rsi1h_min1"] < r["rsi_1h"] < b["rsi1h_max1"]
        and r["rsi"] < b["rsi1"]
        and r["mfi"] < b["mfi1"]
        and v > 0
    )
    e["c2"] = (
        c < r["sma_5"]
        and c > r["ema_200"]
        and c > r["ema_200_1h"]
        and r["ema_50"] > r["ema_100"]
        and r["ema_50_1h"] > r["ema_100_1h"]
        and up200_1h
        and dips
        and vm4 * b["vol2"] > v
        and (c - r["ema_200"]) / r["ema_200"] < b["emarel2"]
        and b["rsi1h_min2"] < r["rsi_1h"] < b["rsi1h_max2"]
        and r["rsi"] < r["rsi_1h"] - b["rsi1h_diff2"]
        and r["mfi"] < b["mfi2"]
        and c < r["bb_lowerband"]
        and v > 0
    )
    e["c3"] = (
        c > r["ema_200_1h"]
        and r["ema_100"] > r["ema_200"]
        and r["ema_50_1h"] > r["ema_100_1h"]
        and dips
        and lag("lower", 1) > 0
        and r["bbdelta"] > c * b["bb40_bbdelta"]
        and r["closedelta"] > c * b["bb40_closedelta"]
        and r["tail"] < r["bbdelta"] * b["bb40_tail"]
        and c < lag("lower", 1)
        and c <= lag("c", 1)
        and v > 0
    )
    e["c4"] = (
        c > r["ema_100"]
        and c > r["ema_200_1h"]
        and r["ema_50"] > r["ema_100"]
        and r["ema_15_1h"] > r["ema_50_1h"]
        and r["ema_50_1h"] > r["ema_100_1h"]
        and r["ema_50_1h"] > r["ema_200_1h"]
        and (r["open_max_2"] - c) / c < b["dip1"]
        and (r["open_max_12"] - c) / c < b["dip2"]
        and (r["open_max_144"] - c) / c < b["dip3"]
        and c < r["ema_50"]
        and c < b["bb20_close"] * r["bb_lowerband"]
        and v < lag("volume_mean_30", 1) * b["bb20_volume"]
    )
    rising = r["ema_26"] > r["ema_12"] and gap_prev > o / 100
    e["c5"] = (
        c > r["ema_100_1h"]
        and r["ema_50_1h"] > r["ema_100_1h"]
        and dips
        and vm4 * b["vol5"] > v
        and rising
        and gap > o * b["emaopen5"]
        and c < r["bb_lowerband"]
        and v > 0
    )
    e["c6"] = (
        up200_1h
        and dips
        and vm4 * b["vol6"] > v
        and rising
        and gap > o * b["emaopen6"]
        and c < r["bb_lowerband"]
        and v > 0
    )
    e["c7"] = (
        c > r["ema_200_1h"]
        and r["ema_50_1h"] > r["ema_100_1h"]
        and up200_1h
        and dips
        and vm4 * b["vol7"] > v
        and rising
        and gap > o * b["emaopen7"]
        and r["rsi"] < b["rsi7"]
        and v > 0
    )
    lips, teeth, jaw = r["smma_lips"], r["smma_teeth"], r["smma_jaw"]
    lips1, teeth1, jaw1 = lag("smma_lips", 1), lag("smma_teeth", 1), lag("smma_jaw", 1)
    e["c8"] = (
        c > r["ema_200_1h"]
        and r["ema_50_1h"] > r["ema_100_1h"]
        and up200_1h
        and dips
        and c > o
        and c > lips
        and lips > teeth
        and teeth > jaw
        and lips1 > teeth1
        and teeth1 > jaw1
        and lips > lips1
        and teeth > teeth1
        and jaw > jaw1
        and r["rsi"] < b["rsi8"]
        and v > 0
    )
    e["c9"] = (
        c > r["ema_200"]
        and c > r["ema_200_1h"]
        and r["ema_50_1h"] > r["ema_100_1h"]
        and up200_1h
        and dips
        and vm4 * b["vol9"] > v
        and c < r["ema_50"]
        and c < r["bb_lowerband"] * b["bboff9"]
        and v > 0
    )
    e["c10"] = (
        up200_1h
        and dips
        and vm4 * b["vol10"] > v
        and c < r["ema_50"]
        and c < r["bb_lowerband"] * b["bboff10"]
        and r["rsi_1h"] < b["rsi1h10"]
        and v > 0
    )
    return e, sell_signal(f)


def sell_signal(f: Frame) -> bool:
    r, lag, s = f.now, f.lag, S
    c, rsi = r["c"], r["rsi"]
    above = [lag("c", k) > lag("bb_upperband", k) if k else c > r["bb_upperband"] for k in range(6)]
    crossed = r["ema_12"] < r["ema_26"] and lag("ema_12", 1) >= lag("ema_26", 1)
    return r["v"] > 0 and (
        (rsi > s["rsi_bb1"] and all(above))
        or (rsi > s["rsi_bb2"] and all(above[:3]))
        or rsi > s["rsi_main3"]
        or (rsi > s["rsi4"] and r["rsi_1h"] > s["rsi1h4"])
        or (
            c < r["ema_200"]
            and (r["ema_200"] - c) / c < s["emarel5"]
            and rsi > r["rsi_1h"] + s["rsidiff5"]
        )
        or (c < r["ema_200"] and c > r["ema_50"] and rsi > s["rsi_under6"])
        or (r["rsi_1h"] > s["rsi1h7"] and crossed)
        or c > r["bb_upperband_1h"] * s["bbrel8"]
    )


def custom_exit(profit: float, peak: float, entry: float, r: dict) -> str | None:
    """V3's `custom_sell`, first match wins."""
    for p, limit, why in CUSTOM:
        if profit > p and r["rsi"] < limit:
            return why
    if profit > UNDER1 and r["c"] < r["ema_200"]:
        return "target_profit_u_1"
    if profit > UNDER2 and r["sma_200_dec"]:
        return "target_profit_u_2"
    for lo, hi, down, why in TRAILS:
        if lo < profit < hi and (peak - entry) / 100 > profit + down:
            return why
    return None


#: The exits as the signal states them, from this rule's own tables.
EXITS = (
    f"sell signal · take profit from +{min(p for p, _, _ in CUSTOM):.0%} as RSI cools"
    f" · trailing from +{min(t[0] for t in TRAILS):.1%}"
)


class NfiV3(Strategy):
    def __init__(self, config: NfiV3Config) -> None:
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
        held = self.held
        if held.position_id is not None:
            if held.leaving:
                return
            why = "signal" if sell and not any(arms.values()) else None
            why = why or custom_exit(held.profit(close), held.peak, held.entry, self.frame.now)
            if why:
                _nfi.leave(self, why)
            return
        if _nfi.enters(arms, sell) and not _nfi.entering(self):
            self._enter(close, arms)

    def _enter(self, close: float, arms: dict[str, bool]) -> None:
        if out_of_universe(self, RULE, 1) or _nfi.taken(self, RULE):
            return
        readings = _nfi.trend(self, RULE)
        if readings is None:
            return
        distance = close * SIZING
        qty = quantity_for(self, distance, price=close)
        if qty is None:
            self.counts["unsized"] += 1
            refusal(self, rule=RULE, why="unsized", side=1, stop=distance)
            return
        if refused(self, self.config.instrument_id, 1):
            return
        why = "+".join(k for k, hit in arms.items() if hit)
        tags = decision(self, rule=RULE, side=1, stop_distance=distance, reason=why, **readings)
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
