"""NostalgiaForInfinity V6 (GPL-3, freqtrade): 24 guarded entries, seven exits, ~60 custom exits.

Ported from `quant-research` `research/ideas/nfi_v6.py`; that repository's `nfi_book_parity.py`
compares the two trade by trade. A lag on a 1h column is in 5m rows, because the source shifts
after the merge. The published -99% stop is not ported; `stop_fraction` sets one, off by default.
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

RULE = "nfi_v6"
#: The sizing distance as a share of price, which makes `risk` the notional; not a stop.
SIZING = 0.99
PUMP = {
    "normal": [(24, 0.6, 1.75), (36, 0.64, 1.75), (48, 0.85, 1.75)],
    "strict": [(24, 0.42, 2.2), (36, 0.58, 2.0), (48, 0.8, 2.0)],
    "loose": [(24, 0.66, 1.7), (36, 0.7, 1.7), (48, 1.6, 1.4)],
}
SELL_PUMP = {48: (0.9, 0.7, 0.5), 36: (0.72, 4.0, 1.0), 24: (0.68, 0.62, 0.3)}
DIPS = {
    "normal": (0.02, 0.14, 0.32, 0.5),
    "strict": (0.015, 0.1, 0.24, 0.42),
    "loose": (0.026, 0.24, 0.42, 0.8),
}
# Per entry: ema_N > ema_200; ema_N_1h > ema_200_1h; close > ema_N; close > ema_N_1h;
# sma_200 rising over N bars; sma_200_1h rising over N bars; dips type; pump "period_type".
GUARDS = {
    1: ("26", "100", "200", None, "36", None, "normal", "36_loose"),
    2: (None, None, None, None, None, "50", "normal", None),
    3: ("100", "100", None, None, None, None, None, "36_loose"),
    4: (None, None, None, None, "50", "20", "normal", "48_normal"),
    5: ("100", None, None, None, None, None, "loose", "36_strict"),
    6: (None, "100", None, None, None, None, "normal", "36_strict"),
    7: ("100", "50", None, None, None, None, "normal", None),
    8: (None, "50", None, None, None, None, "loose", "24_loose"),
    9: ("100", None, None, None, None, None, None, None),
    10: (None, None, None, None, None, "24", "loose", None),
    11: (None, None, None, None, None, None, "loose", "24_normal"),
    12: (None, None, None, None, None, "24", "strict", None),
    13: (None, None, None, None, None, "24", "strict", None),
    14: (None, None, None, None, "30", "50", "strict", "24_normal"),
    15: (None, "50", None, None, None, None, "normal", "36_strict"),
    16: (None, "50", None, None, None, None, "strict", "24_strict"),
    17: (None, None, None, None, None, None, "strict", "24_loose"),
    18: ("100", "50", None, "200", "44", "72", "normal", "24_strict"),
    19: (None, "100", None, None, "36", None, "normal", "24_normal"),
    20: (None, "50", None, None, None, None, None, None),
    21: (None, "50", None, None, None, None, "normal", None),
    22: (None, None, None, None, None, None, None, None),
    23: (None, None, "200", "200", None, None, "loose", None),
    24: ("50", None, None, None, "30", "36", "strict", None),
}
S = {
    "rsi_bb1": 79.5,
    "rsi_bb2": 81.0,
    "rsi_main3": 82.0,
    "rsi4": 73.4,
    "rsi1h4": 79.6,
    "rsi_under6": 79.0,
    "rsi1h7": 81.7,
    "bbrel8": 1.1,
}
PROFIT = [0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 0.1, 0.12, 0.20]
RSI_P = [33.0, 34.0, 38.0, 42.0, 43.0, 44.0, 49.0, 54.0, 54.0, 50.0, 42.0, 34.0]
RSI_U = [33.0, 56.0, 57.0, 58.0, 59.0, 58.0, 56.0, 54.0, 50.0, 44.0, 42.0, 34.0]
PUMP_P = [0.01, 0.02, 0.04, 0.1, 0.2]
PUMP_RSI = {
    1: [34.0, 40.0, 42.0, 42.0, 34.0],
    2: [34.0, 40.0, 40.0, 42.0, 34.0],
    3: [34.0, 40.0, 40.0, 42.0, 34.0],
}
PUMP_SPAN = {1: 48, 2: 36, 3: 24}


class NfiV6Config(StrategyConfig, frozen=True):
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


def safe_pump(r: dict, n: int, kind: str) -> bool:
    """`safe_pump_{n}_{kind}_1h`: no pump over n hours, or price has pulled back from it."""
    _, threshold, pull = next(spec for spec in PUMP[kind] if spec[0] == n)
    hi, lo = r[f"open_max_{n}_1h"], r[f"close_min_{n}_1h"]
    return (hi - lo) / lo < threshold or (hi - lo) / pull > (r["close_1h"] - lo)


def sell_pump(r: dict, n: int, k: int) -> bool:
    """`sell_pump_{n}_{k}_1h`: the n-hour range above the k-th threshold."""
    hi, lo = r[f"high_max_{n}_1h"], r[f"low_min_{n}_1h"]
    return (hi - lo) / lo > SELL_PUMP[n][k - 1]


def safe_dips(r: dict, kind: str) -> bool:
    a, b, c_, d = DIPS[kind]
    c, o = r["c"], r["o"]
    return (
        (o - c) / c < a
        and (r["open_max_2"] - c) / c < b
        and (r["open_max_12"] - c) / c < c_
        and (r["open_max_144"] - c) / c < d
    )


def _guard(f: Frame, n: int) -> bool:
    ef, es, cf, cs, s200, s200h, dips, pump = GUARDS[n]
    r = f.now
    return (
        (not ef or r[f"ema_{ef}"] > r["ema_200"])
        and (not es or r[f"ema_{es}_1h"] > r["ema_200_1h"])
        and (not cf or r["c"] > r[f"ema_{cf}"])
        and (not cs or r["c"] > r[f"ema_{cs}_1h"])
        and (not s200 or r["sma_200"] > f.lag("sma_200", int(s200)))
        and (not s200h or r["sma_200_1h"] > f.lag("sma_200_1h", int(s200h)))
        and (not dips or safe_dips(r, dips))
        and (not pump or safe_pump(r, int(pump.split("_")[0]), pump.split("_")[1]))
    )


def _bodies(f: Frame) -> dict[int, bool]:
    r, lag = f.now, f.lag
    c, o, lo, v = r["c"], r["o"], r["l"], r["v"]
    rsi, r1, mfi, ewo, bbl = r["rsi"], r["rsi_1h"], r["mfi"], r["ewo"], r["bb_lowerband"]
    sma30, ema20, e100h, e200h = r["sma_30"], r["ema_20"], r["ema_100_1h"], r["ema_200_1h"]
    gap, gap_prev = r["ema_26"] - r["ema_12"], lag("ema_26", 1) - lag("ema_12", 1)

    def gap_ok(m: float) -> bool:
        return r["ema_26"] > r["ema_12"] and gap > o * m and gap_prev > o / 100

    def inc(x: float) -> bool:
        return (c - r["open_min_36"]) / r["open_min_36"] > x

    return {
        1: inc(0.022) and 30.0 < r1 < 84.0 and rsi < 36.0 and mfi < 36.0,
        2: rsi < r1 - 39.0 and mfi < 49.0 and c < bbl * 0.983,
        3: (
            c > e200h * 0.986
            and lag("lower", 1) > 0
            and r["bbdelta"] > c * 0.057
            and r["closedelta"] > c * 0.023
            and r["tail"] < r["bbdelta"] * 0.418
            and c < lag("lower", 1)
            and c <= lag("c", 1)
        ),
        4: c < r["ema_50"] and c < 0.979 * bbl and v < lag("volume_mean_30", 1) * 10.0,
        5: c > e200h * 0.982 and gap_ok(0.018) and c < bbl * 0.996,
        6: gap_ok(0.024) and c < bbl * 0.984,
        7: gap_ok(0.03) and rsi < 36.0,
        8: rsi < 20.0 and v > lag("v", 1) * 2.0 and c > o and c - lo > (c - o) * 3.5,
        9: (
            r["ema_50"] > r["ema_200"]
            and c < ema20 * 0.922
            and c < bbl * 0.965
            and 30.0 < r1 < 88.0
            and mfi < 50.0
        ),
        10: r["ema_50_1h"] > e100h and c < sma30 * 0.948 and c < bbl * 0.994 and r1 < 37.0,
        11: (
            r["ema_50_1h"] > e100h
            and safe_pump(r, 36, "normal")
            and safe_pump(r, 48, "loose")
            and inc(0.01)
            and c < sma30 * 0.939
            and 56.0 < r1 < 84.0
            and rsi < 48.0
            and mfi < 36.0
        ),
        12: c < sma30 * 0.922 and ewo > 1.8 and rsi < 30.0,
        13: r["ema_50_1h"] > e100h and c < sma30 * 0.99 and ewo < -11.8,
        14: gap_ok(0.014) and c < bbl * 0.988 and c < ema20 * 0.98,
        15: c > e200h * 0.988 and gap_ok(0.018) and rsi < 28.0 and c < ema20 * 0.954,
        16: c < ema20 * 0.952 and ewo > 2.8 and rsi < 31.0,
        17: c < ema20 * 0.952 and ewo < -12.0,
        18: (
            r["sma_200"] > lag("sma_200", 20)
            and r["sma_200_1h"] > lag("sma_200_1h", 36)
            and rsi < 26.0
            and c < bbl * 0.982
        ),
        19: (
            r["ema_50_1h"] > e200h
            and lag("c", 1) > e100h
            and lo < e100h
            and c > e100h
            and r1 > 50.0
            and r["chop"] < 24.1
        ),
        20: rsi < 27.0 and r1 < 20.0,
        21: rsi < 23.0 and r1 < 24.0,
        22: (
            e100h > lag("ema_100_1h", 12)
            and e200h > lag("ema_200_1h", 36)
            and r["volume_mean_4"] * 3.0 > v
            and c < sma30 * 0.94
            and c < bbl * 0.98
            and ewo > 4.2
            and rsi < 37.0
        ),
        23: c < bbl * 0.987 and ewo > 7.0 and rsi < 30.0 and r1 < 70.0,
        24: (
            lag("ema_12_1h", 12) < lag("ema_35_1h", 12)
            and r["ema_12_1h"] > r["ema_35_1h"]
            and lag("cmf_1h", 12) < 0
            and r["cmf_1h"] > 0
            and rsi < 60.0
            and r1 > 66.9
        ),
    }


def signals(f: Frame) -> tuple[dict[str, bool], bool]:
    """V6's 24 entries, each its guard and its body, and its seven exits."""
    v = f.now["v"]
    arms = {f"c{n}": v > 0 and body and _guard(f, n) for n, body in _bodies(f).items()}
    return arms, sell_signal(f)


def sell_signal(f: Frame) -> bool:
    r, lag, s = f.now, f.lag, S
    c, rsi, r1 = r["c"], r["rsi"], r["rsi_1h"]
    above = [lag("c", k) > lag("bb_upperband", k) if k else c > r["bb_upperband"] for k in range(6)]
    crossed = r["ema_12"] < r["ema_26"] and lag("ema_12", 1) >= lag("ema_26", 1)
    return r["v"] > 0 and (
        (rsi > s["rsi_bb1"] and all(above))
        or (rsi > s["rsi_bb2"] and all(above[:3]))
        or rsi > s["rsi_main3"]
        or (rsi > s["rsi4"] and r1 > s["rsi1h4"])
        or (c < r["ema_200"] and c > r["ema_50"] and rsi > s["rsi_under6"])
        or (r1 > s["rsi1h7"] and crossed)
        or c > r["bb_upperband_1h"] * s["bbrel8"]
    )


def custom_exit(  # noqa: PLR0911, PLR0912 - the source's cases, one return each, in its order
    profit: float, peak: float, entry: float, r: dict
) -> str | None:
    """V6's `custom_sell`, first match wins."""
    rsi, r1, c, e200 = r["rsi"], r["rsi_1h"], r["c"], r["ema_200"]
    dec, dec1h = bool(r["sma_200_dec"]), bool(r["sma_200_dec_1h"])
    below = c < e200
    top = len(PROFIT) - 1
    for rsis, under, tag in ((RSI_P, False, ""), (RSI_U, True, "u_")):
        for i in range(top, -1, -1):
            band = profit > PROFIT[i] if i == top else PROFIT[i + 1] > profit > PROFIT[i]
            if band and rsi < rsis[i] and (below or not under):
                return f"signal_profit_{tag}{i}"
    for g in (1, 2, 3):
        if not sell_pump(r, PUMP_SPAN[g], 1):
            continue
        for i in range(4, -1, -1):
            band = profit > PUMP_P[i] if i == 4 else PUMP_P[i + 1] > profit > PUMP_P[i]
            if band and rsi < PUMP_RSI[g][i]:
                return f"signal_profit_p_{g}_{i + 1}"
    max_profit = (peak - entry) / entry
    if 0.12 > profit > 0.05 and dec:
        return "signal_profit_d_1"
    if 0.16 > profit > 0.07 and c < r["ema_100"]:
        return "signal_profit_d_2"
    if 0.6 > profit > 0.16 and 20.0 < rsi < 50.0 and max_profit > profit + 0.03:
        return "signal_profit_t_1"
    if 0.4 > profit > 0.1 and 20.0 < rsi < 50.0 and max_profit > profit + 0.03:
        return "signal_profit_t_2"
    if 0.2 > profit > 0.06 and max_profit > profit + 0.05 and dec1h:
        return "signal_profit_t_3"
    if below and 0.06 < profit < 0.2 and max_profit > profit + 0.05:
        return "signal_profit_u_t_1"
    if profit > 0.0 and below and (e200 - c) / c < 0.024 and rsi > r1 + 4.4:
        return "signal_profit_u_e_1"
    if profit < -0.0 and below and (e200 - c) / c < 0.004 and rsi > r1 + 8.0:
        return "signal_stoploss_u_1"
    p48 = [sell_pump(r, 48, k) for k in (1, 2, 3)]
    if 0.05 > profit > 0.005 and p48[0] and dec and below:
        return "signal_profit_p_d_1"
    if 0.06 > profit > 0.04 and p48[1] and dec and below:
        return "signal_profit_p_d_2"
    if 0.09 > profit > 0.06 and p48[2] and dec and below:
        return "signal_profit_p_d_3"
    if 0.04 > profit > 0.02 and dec and sell_pump(r, 24, 2):
        return "signal_profit_p_d_4"
    if 0.09 > profit > 0.04 and p48[0] and below:
        return "signal_profit_p_u_1"
    if (
        sell_pump(r, 36, 2)
        and 0.07 > profit > 0.05
        and 20.0 < rsi < 70.0
        and max_profit > profit + 0.05
    ):
        return "signal_profit_p_t_1"
    if max_profit < 0.025 and -0.02 < profit < -0.01 and p48[0] and dec and c < e200 * 0.94:
        return "signal_stoploss_p_1"
    if max_profit < 0.025 and profit < -0.05 and p48[0] and dec1h and c < e200 * 0.92:
        return "signal_stoploss_p_2"
    if max_profit < 0.008 and profit < -0.12 and sell_pump(r, 36, 3) and c < e200 * 0.88:
        return "signal_stoploss_p_3"
    return None


#: The exits as the signal states them, from this rule's own tables.
EXITS = f"sell signal · take profit from +{PROFIT[0]:.0%} as RSI cools · pump and trend exits"


class NfiV6(Strategy):
    def __init__(self, config: NfiV6Config) -> None:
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
