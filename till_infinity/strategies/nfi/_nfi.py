"""NostalgiaForInfinity's 5m candle frame and its 1h frame, shared by `nfi_v2`, `nfi_v3`, `nfi_v6`.

Every column reproduces the TA-Lib or qtpylib call its thresholds were set on, as the research
ports in `quant-research` `research/ideas/nfi_v*.py` do; RSI, MFI and CHOP are 0..100, where
Nautilus's RSI is 0..1. A column is NaN until its window fills, and NaN compares false.
"""

from __future__ import annotations

import math
import os
import re
from collections import deque
from dataclasses import dataclass
from typing import Any

from nautilus_trader.indicators.base import Indicator
from nautilus_trader.model.enums import BarAggregation, OrderSide, OrderType, TimeInForce

from ...risk import bookguard
from ...risk.overlap import holder
from ...utils import topics
from .. import _book, _booking
from .. import _signal as sig
from .._exit import out_of_universe
from .._record import closed_by, decision, refusal
from .._spot import close, emulation, exit_quantity, fit_exits
from .._warm import warm
from . import _slow

NAN = math.nan
STEP, HOUR = 300, 3600
STEP_NS = STEP * 1_000_000_000
FEE = 0.001
#: The longest lag any version reads off the 5m rows is 72 bars, on `sma_200_1h`.
ROWS = 80
#: `ema_200_1h` initialises the frame after 200 hours, 2,400 5m bars; read from the
#: venue at start, a desk added or restarted trades in minutes rather than 8.3 days.
WARM_BARS = 2_500


def five_minutes(bar_type: Any) -> bool:
    spec = bar_type.spec
    return spec.aggregation == BarAggregation.MINUTE and spec.step == 5


def net(entry: float, exit_: float) -> float:
    """Return after 0.1% a side, freqtrade's `current_profit`."""
    return exit_ * (1 - FEE) / (entry * (1 + FEE)) - 1


class Ema:
    """TA-Lib: the first value is the mean of the first n, then k = 2 / (n + 1)."""

    def __init__(self, n: int) -> None:
        self.n, self.k = n, 2.0 / (n + 1)
        self.seed: list[float] | None = []
        self.value = NAN

    def update(self, x: float) -> float:
        if self.seed is None:
            self.value += self.k * (x - self.value)
        else:
            self.seed.append(x)
            if len(self.seed) == self.n:
                self.value, self.seed = math.fsum(self.seed) / self.n, None
        return self.value


class Window:
    """pandas `rolling(n)`: NaN until n values that are not NaN are in the window."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.xs: deque[float] = deque(maxlen=n)
        self.nans = 0

    def push(self, x: float) -> None:
        if len(self.xs) == self.n and math.isnan(self.xs[0]):
            self.nans -= 1
        self.xs.append(x)
        self.nans += math.isnan(x)

    @property
    def full(self) -> bool:
        return len(self.xs) == self.n and not self.nans

    def mean(self) -> float:
        return math.fsum(self.xs) / self.n if self.full else NAN

    def sum(self) -> float:
        return math.fsum(self.xs) if self.full else NAN

    def max(self) -> float:
        return max(self.xs) if self.full else NAN

    def min(self) -> float:
        return min(self.xs) if self.full else NAN


class Bands:
    """qtpylib `bollinger_bands` at 2 sample deviations, `min_periods=1`: (lower, mid, upper)."""

    def __init__(self, n: int) -> None:
        self.xs: deque[float] = deque(maxlen=n)

    def update(self, x: float) -> tuple[float, float, float]:
        self.xs.append(x)
        k = len(self.xs)
        mid = math.fsum(self.xs) / k
        if k < 2:
            return NAN, mid, NAN
        sd = math.sqrt(math.fsum((y - mid) ** 2 for y in self.xs) / (k - 1))
        return mid - 2 * sd, mid, mid + 2 * sd


class Rsi:
    """TA-Lib RSI on 0..100: Wilder smoothing seeded by the mean of the first n changes."""

    def __init__(self, n: int = 14) -> None:
        self.n = n
        self.prev = NAN
        self.seed: list[tuple[float, float]] | None = []
        self.gain = self.loss = NAN
        self.value = NAN

    def update(self, x: float) -> float:
        d, self.prev = x - self.prev, x
        if math.isnan(d):
            return self.value
        g, lo = max(d, 0.0), max(-d, 0.0)
        if self.seed is not None:
            self.seed.append((g, lo))
            if len(self.seed) < self.n:
                return self.value
            self.gain = math.fsum(s[0] for s in self.seed) / self.n
            self.loss = math.fsum(s[1] for s in self.seed) / self.n
            self.seed = None
        else:
            self.gain = (self.gain * (self.n - 1) + g) / self.n
            self.loss = (self.loss * (self.n - 1) + lo) / self.n
        total = self.gain + self.loss
        self.value = 100 * self.gain / total if total > 0 else 0.0
        return self.value


class Atr:
    """TA-Lib ATR: true range from the second bar, seeded by its mean over n, then Wilder."""

    def __init__(self, n: int = 14) -> None:
        self.n = n
        self.prev = NAN
        self.seed: list[float] | None = []
        self.value = NAN

    def update(self, h: float, lo: float, c: float) -> float:
        prev, self.prev = self.prev, c
        if math.isnan(prev):
            return self.value
        tr = max(h - lo, abs(h - prev), abs(lo - prev))
        if self.seed is None:
            self.value = (self.value * (self.n - 1) + tr) / self.n
        else:
            self.seed.append(tr)
            if len(self.seed) == self.n:
                self.value, self.seed = math.fsum(self.seed) / self.n, None
        return self.value


class Mfi:
    """TA-Lib MFI on 0..100: typical-price flow split by the sign of its change, over n."""

    def __init__(self, n: int = 14) -> None:
        self.n, self.count = n, 0
        self.prev = NAN
        self.pos: deque[float] = deque(maxlen=n)
        self.neg: deque[float] = deque(maxlen=n)

    def update(self, h: float, lo: float, c: float, v: float) -> float:
        tp = (h + lo + c) / 3.0
        flow = tp * v
        self.pos.append(flow if tp > self.prev else 0.0)
        self.neg.append(flow if tp < self.prev else 0.0)
        self.prev = tp
        self.count += 1
        if self.count <= self.n:
            return NAN
        up, down = math.fsum(self.pos), math.fsum(self.neg)
        return 0.0 if up + down < 1.0 else 100.0 * up / (up + down)


class Chop:
    """qtpylib `chopiness` on 0..100; the first bar's true range is its high - low alone."""

    def __init__(self, n: int = 14) -> None:
        self.n = n
        self.prev = NAN
        self.tr, self.hi, self.lo = Window(n), Window(n), Window(n)

    def update(self, h: float, lo: float, c: float) -> float:
        prev, self.prev = self.prev, c
        tr = h - lo if math.isnan(prev) else max(h - lo, abs(h - prev), abs(lo - prev))
        self.tr.push(tr)
        self.hi.push(h)
        self.lo.push(lo)
        total, span = self.tr.sum(), self.hi.max() - self.lo.min()
        if math.isnan(total) or not span > 0:
            return NAN
        if total <= 0:
            return -math.inf
        return 100 * math.log10(total / span) / math.log10(self.n)


class Hourly:
    """The 1h columns, one closed hour at a time; rolling extremes stay raw for a version."""

    EMAS = (12, 15, 35, 50, 100, 200)
    SPANS = (24, 36, 48)

    def __init__(self) -> None:
        self.ema = {n: Ema(n) for n in self.EMAS}
        self.sma200 = Window(200)
        self.sma200_past: deque[float] = deque(maxlen=21)
        self.rsi, self.bb, self.atr = Rsi(14), Bands(20), Atr(14)
        self.hi20, self.lo20 = Window(20), Window(20)
        self.hlv = NAN
        self.flow: deque[float] = deque(maxlen=20)
        self.vol: deque[float] = deque(maxlen=20)
        self.ohlc: dict[str, deque[float]] = {k: deque(maxlen=max(self.SPANS)) for k in "ohlc"}
        self.columns: dict[str, Any] = dict.fromkeys(self._names(), NAN)
        self.columns["sma_200_dec_1h"] = False

    def _names(self) -> list[str]:
        spans = [
            f"{k}_{n}_1h"
            for n in self.SPANS
            for k in ("open_max", "close_min", "high_max", "low_min")
        ]
        fixed = ["sma_200_1h", "sma_200_dec_1h", "rsi_1h", "bb_lowerband_1h", "bb_upperband_1h"]
        fixed += ["cmf_1h", "close_1h", "ssl_down_1h", "ssl_up_1h", "atr_1h"]
        return [f"ema_{n}_1h" for n in self.EMAS] + fixed + spans

    def update(self, o: float, h: float, lo: float, c: float, v: float) -> None:
        out: dict[str, Any] = {f"ema_{n}_1h": ema.update(c) for n, ema in self.ema.items()}
        self.sma200.push(c)
        s200 = self.sma200.mean()
        self.sma200_past.append(s200)
        past = self.sma200_past[0] if len(self.sma200_past) == 21 else NAN
        for k, x in zip("ohlc", (o, h, lo, c), strict=True):
            self.ohlc[k].append(x)
        span = h - lo
        self.flow.append(((c - lo) - (h - c)) / span * v if span != 0 else 0.0)
        self.vol.append(v)
        vol = math.fsum(self.vol)
        lower, _, upper = self.bb.update((h + lo + c) / 3.0)
        down, up = self._ssl(h, lo, c)
        out |= {
            "sma_200_1h": s200,
            "sma_200_dec_1h": s200 < past,
            "rsi_1h": self.rsi.update(c),
            "bb_lowerband_1h": lower,
            "bb_upperband_1h": upper,
            "cmf_1h": math.fsum(self.flow) / vol if vol else NAN,
            "close_1h": c,
            "ssl_down_1h": down,
            "ssl_up_1h": up,
            "atr_1h": self.atr.value,
        }
        for n in self.SPANS:
            have = len(self.ohlc["o"]) >= n
            last = {k: list(self.ohlc[k])[-n:] for k in "ohlc"} if have else {}
            out[f"open_max_{n}_1h"] = max(last["o"]) if have else NAN
            out[f"close_min_{n}_1h"] = min(last["c"]) if have else NAN
            out[f"high_max_{n}_1h"] = max(last["h"]) if have else NAN
            out[f"low_min_{n}_1h"] = min(last["l"]) if have else NAN
        self.columns = out

    def _ssl(self, h: float, lo: float, c: float) -> tuple[float, float]:
        """V2's `SSLChannels`: 20-hour means of high and low widened by ATR(14), latched."""
        self.hi20.push(h)
        self.lo20.push(lo)
        atr = self.atr.update(h, lo, c)
        top, bottom = self.hi20.mean() + atr, self.lo20.mean() - atr
        self.hlv = 1.0 if c > top else (-1.0 if c < bottom else self.hlv)
        return (top, bottom) if self.hlv < 0 else (bottom, top)


class Frame(Indicator):
    """Registered on 5m bars. A missing candle is folded in flat at the previous close with
    zero volume, as freqtrade's backtest fills it; without the fill the gap shifts every rolling
    window. The 1h candle is built from the 5m ones and joins the row of its :55 candle."""

    def __init__(self, *, fill: bool = True) -> None:
        super().__init__([])
        self.fill = fill
        self.rows: deque[dict[str, Any]] = deque(maxlen=ROWS)
        self.now: dict[str, Any] = {}
        self.last_open: int | None = None
        self.fresh = False
        self.filled = 0
        self._build()

    def _build(self) -> None:
        self.hourly = Hourly()
        self.hour: list[float] | None = None
        self.hour_start = -1
        self.ema = {n: Ema(n) for n in (12, 20, 26, 50, 100, 200)}
        self.sma = {n: Window(n) for n in (5, 8, 9, 13, 30, 200)}
        self.smma = {"lips": (5, Window(3)), "teeth": (8, Window(5)), "jaw": (13, Window(8))}
        self.bb40, self.bb20 = Bands(40), Bands(20)
        self.rsi, self.mfi, self.chop = Rsi(14), Mfi(14), Chop(14)
        self.vol30, self.vol4 = Window(30), Window(4)
        self.opens = {n: Window(n) for n in (2, 12, 36, 144)}
        self.slow = _slow.Slow()

    def handle_bar(self, bar: Any) -> None:
        t_open = (bar.ts_event - 1) // STEP_NS * STEP
        self.update_raw(
            t_open,
            float(bar.open),
            float(bar.high),
            float(bar.low),
            float(bar.close),
            float(bar.volume),
        )

    def update_raw(self, t_open: int, o: float, h: float, lo: float, c: float, v: float) -> None:
        """Fold one closed 5m candle in, opened at `t_open` seconds. A repeat is ignored."""
        self.fresh = False
        if self.last_open is not None and t_open <= self.last_open:
            return
        if self.fill and self.last_open is not None:
            last = self.now["c"]
            for t in range(self.last_open + STEP, t_open, STEP):
                self._fold(t, last, last, last, last, 0.0)
                self.filled += 1
        self._fold(t_open, o, h, lo, c, v)
        self.fresh = True
        self._set_has_inputs(True)
        if not math.isnan(self.now["ema_200_1h"]):
            self._set_initialized(True)

    def lag(self, name: str, k: int) -> float:
        return self.rows[-1 - k][name] if len(self.rows) > k else NAN

    def _hour(self, t: int, o: float, h: float, lo: float, c: float, v: float) -> None:
        start = t - t % HOUR
        if self.hour is None or start != self.hour_start:
            self.hour, self.hour_start = [o, h, lo, c, v], start
        else:
            self.hour[1], self.hour[2] = max(self.hour[1], h), min(self.hour[2], lo)
            self.hour[3], self.hour[4] = c, self.hour[4] + v
        if t + STEP == start + HOUR:
            self.hourly.update(*self.hour)

    def _fold(self, t: int, o: float, h: float, lo: float, c: float, v: float) -> None:
        self.last_open = t
        self._hour(t, o, h, lo, c, v)
        self.slow.fold(t, h, c, STEP)
        prev = self.rows[-1] if self.rows else None
        for window in self.sma.values():
            window.push(c)
        for window in self.opens.values():
            window.push(o)
        self.vol30.push(v)
        self.vol4.push(v)
        lower40, mid40, _ = self.bb40.update(c)
        lower20, _, upper20 = self.bb20.update((h + lo + c) / 3.0)
        row: dict[str, Any] = {"t": t, "o": o, "h": h, "l": lo, "c": c, "v": v}
        row |= {f"ema_{n}": ema.update(c) for n, ema in self.ema.items()}
        row |= {f"sma_{n}": self.sma[n].mean() for n in (5, 9, 30, 200)}
        for name, (n, window) in self.smma.items():
            window.push(self.sma[n].mean())
            row[f"smma_{name}"] = window.mean()
        row |= {f"open_max_{n}": self.opens[n].max() for n in (2, 12, 144)}
        row |= {
            "open_min_36": self.opens[36].min(),
            "lower": lower40,
            "bbdelta": abs(mid40 - lower40),
            "closedelta": abs(c - prev["c"]) if prev else NAN,
            "tail": abs(c - lo),
            "bb_lowerband": lower20,
            "bb_upperband": upper20,
            "rsi": self.rsi.update(c),
            "mfi": self.mfi.update(h, lo, c, v),
            "chop": self.chop.update(h, lo, c),
            "volume_mean_30": self.vol30.mean(),
            "volume_mean_4": prev["volume_mean_4_now"] if prev else NAN,
            "volume_mean_4_now": self.vol4.mean(),
            "ewo": (row["ema_50"] - row["ema_200"]) / c * 100,
        }
        row["sma_200_dec"] = row["sma_200"] < self.lag("sma_200", 19)
        row |= self.hourly.columns
        self.rows.append(row)
        self.now = row

    def _reset(self) -> None:
        self.rows.clear()
        self.now = {}
        self.last_open = None
        self.fresh = False
        self.filled = 0
        self._build()


@dataclass
class Held:
    """The open trade as freqtrade's `custom_sell` reads it; `peak` is its `max_rate`."""

    entry_id: Any = None
    position_id: Any = None
    entry: float = NAN
    peak: float = NAN
    stop_id: Any = None
    #: The stop's trigger price; NaN when the desk places none.
    stop: float = NAN
    leaving: str = ""
    #: An exit whose close failed, sent again on the next candle.
    retry: str = ""
    #: An entry waiting for its book snapshot, so no second follows it.
    asking: bool = False

    def profit(self, price: float) -> float:
        return round(net(self.entry, price), 8)


COUNTS = (
    "bars",
    "cold",
    "entries",
    "unsized",
    "gated",
    "refused",
    "exits",
    "stopped",
    "closed_by_book",
    "closed_outside",
)


def start(strategy: Any, rule: str) -> None:
    """Find the instrument, refuse a bar that is not 5-minute, register the frame."""
    cfg = strategy.config
    strategy.instrument = strategy.cache.instrument(cfg.instrument_id)
    if strategy.instrument is None:
        strategy.log.error(f"no instrument {cfg.instrument_id}")
        strategy.stop()
        return
    if not five_minutes(cfg.bar_type):
        strategy.log.error(f"{rule} is set on 5-minute bars, got {cfg.bar_type}")
        refusal(strategy, rule=rule, why="not_5m", bar_type=str(cfg.bar_type))
        strategy.stop()
        return
    adopt(strategy)
    strategy.register_indicator_for_bars(cfg.bar_type, strategy.frame)
    strategy.subscribe_bars(cfg.bar_type)
    if strategy.frame.initialized:
        _seeded(strategy)
        return
    warm(strategy, cfg.bar_type, getattr(cfg, "warm_bars", 0))


def _seeded(strategy: Any) -> None:
    """A frame handed over warm, by the screener, reads no history, and its last candle is
    decided now: the screener's signal on that bar, by the same code. The controller seeds
    only inside the step after that candle closed."""
    frame = strategy.frame
    if frame.fresh:
        strategy.counts["bars"] += 1
        strategy.decide(float(frame.now["c"]))


def enters(arms: dict[str, bool], sell: bool) -> bool:
    """A flat desk's entry, and the screener's: an arm fires and the exit signal does not."""
    return any(arms.values()) and not sell


def ready(strategy: Any, bar: Any) -> bool:
    """True when `bar` folded a new candle into a warm frame; raises the held trade's peak."""
    if bar.bar_type != strategy.config.bar_type or not strategy.frame.fresh:
        return False
    strategy.counts["bars"] += 1
    if not strategy.frame.initialized:
        strategy.counts["cold"] += 1
        return False
    held = strategy.held
    if held.position_id is not None:
        held.peak = max(held.peak, float(bar.high))
        if held.retry and not held.leaving:
            leave(strategy, held.retry)
    return True


def entering(strategy: Any) -> bool:
    """An entry is out and has not filled, so a second must not follow it."""
    held = strategy.held
    order = strategy.cache.order(held.entry_id) if held.entry_id is not None else None
    return held.asking or (order is not None and order.is_open)


def trend_gate(strategy: Any, rule: str) -> str:
    """The rule's `trend_gate`, unless `TRADING_NFI_TREND_GATE` names it: `nfi_v2=h4,nfi_v3=off`.
    A name outside `_slow.GATES` is off."""
    gate = str(getattr(strategy.config, "trend_gate", ""))
    for pair in os.environ.get("TRADING_NFI_TREND_GATE", "").split(","):
        name, _, value = pair.strip().partition("=")
        if name == rule:
            gate = value.strip()
    return gate if gate in _slow.GATES else ""


def trend(strategy: Any, rule: str) -> dict[str, Any] | None:
    """The 4h and 1d readings for an entry now, or None when the rule's trend gate refuses it."""
    readings = strategy.frame.slow.readings()
    if strategy.instrument is not None:
        venue = strategy.instrument.id.venue.value
        readings |= _slow.read_leader(strategy.cache, venue, strategy.clock.timestamp())
    gate = trend_gate(strategy, rule)
    if _slow.admits(readings, gate):
        return readings
    strategy.counts["gated"] += 1
    refusal(strategy, rule=rule, why="trend_gate", side=1, gate=gate, **readings)
    return None


def taken(strategy: Any, rule: str) -> bool:
    """Another desk holds or is entering a long on this coin: one bet per instrument and
    side, which `submit_protected` applies to the rules that bracket and an NFI entry skips."""
    owner = holder(strategy.cache, strategy.config.instrument_id, 1)
    if owner is None:
        return False
    strategy.log.info(f"declined +1 {strategy.config.instrument_id}: {owner} holds the same bet")
    refusal(strategy, rule=rule, why="held_elsewhere", side=1, holder=owner)
    return True


def leave(strategy: Any, why: str) -> None:
    """Close the held trade at market. Its stop keeps working until the position closes: it is
    reduce-only and, on spot, held by this node, so it locks no coin. A close that cannot be
    sent, or ends unfilled, is tried again on the next candle."""
    held = strategy.held
    held.leaving, held.retry = why, ""
    strategy.counts["exits"] += 1
    position = _open(strategy)
    if position is not None and not close(strategy, position, tags=[f"why={why}"]):
        _failed(held)


def _failed(held: Held) -> None:
    held.leaving, held.retry = "", held.leaving


def _open(strategy: Any) -> Any:
    pid = strategy.held.position_id
    position = strategy.cache.position(pid) if pid is not None else None
    return position if position is not None and position.is_open else None


def _closing(strategy: Any, event: Any) -> bool:
    order = strategy.cache.order(event.client_order_id)
    return (
        order is not None
        and order.order_type == OrderType.MARKET
        and order.side == OrderSide.SELL
        and order.is_reduce_only
    )


def _stops(strategy: Any) -> list[Any]:
    """This desk's stops not yet closed, oldest first."""
    orders = strategy.cache.orders(
        instrument_id=strategy.config.instrument_id, strategy_id=strategy.id
    )
    live = [o for o in orders if o.is_reduce_only and o.order_type == OrderType.STOP_MARKET]
    return sorted((o for o in live if not o.is_closed), key=lambda o: o.ts_init)


def _setting(raw: str | None, configured: float, below: float) -> float:
    """`raw` as a number in [0, `below`), else `configured`."""
    raw = (raw or "").strip()
    try:
        value = float(raw) if raw else configured
    except ValueError:
        return configured
    return value if 0.0 <= value < below else configured


def stop_below(strategy: Any, price: float) -> float:
    """The stop's distance under `price` as a fraction of it; 0 places none. `stop_atr` times
    the frame's 1h ATR(14) when both are set, else `stop_fraction`; each read through its env."""
    cfg = strategy.config
    k = _setting(os.environ.get("TRADING_NFI_STOP_ATR"), float(cfg.stop_atr), math.inf)
    atr = float(strategy.frame.now.get("atr_1h", NAN))
    if k > 0 and atr > 0 and price > 0:
        return min(k * atr / price, 0.99)
    return _setting(os.environ.get("TRADING_NFI_STOP_FRACTION"), float(cfg.stop_fraction), 1.0)


def protect(strategy: Any, position: Any) -> None:
    """Rest a sell at `held.stop`, node-held on spot; nothing when the desk places no stop."""
    held = strategy.held
    if not held.stop > 0:
        return
    qty = exit_quantity(strategy, position)
    if qty is None:
        strategy.log.warning(f"no stop for {position.id}: nothing sellable")
        return
    order = strategy.order_factory.stop_market(
        instrument_id=position.instrument_id,
        order_side=OrderSide.SELL,
        quantity=qty,
        trigger_price=strategy.instrument.make_price(held.stop),
        time_in_force=TimeInForce.GTC,
        reduce_only=True,
        **emulation(strategy, position.instrument_id),
    )
    held.stop_id = order.client_order_id
    strategy.submit_order(order, position_id=position.id)


def adopt(strategy: Any) -> None:
    """Take back a position a restart left open, with its working stop, or a new one from its
    average entry. The peak starts again at the entry."""
    iid = strategy.config.instrument_id
    for position in strategy.cache.positions_open(instrument_id=iid, strategy_id=strategy.id):
        entry = float(position.avg_px_open)
        held = strategy.held = Held(position_id=position.id, entry=entry, peak=entry)
        stops = _stops(strategy)
        if stops:
            held.stop_id, held.stop = stops[-1].client_order_id, float(stops[-1].trigger_price)
            for extra in stops[:-1]:
                strategy.cancel_order(extra)
        else:
            below = stop_below(strategy, entry)
            held.stop = entry * (1 - below) if below > 0 else NAN
            protect(strategy, position)
        strategy.log.info(f"adopted {position.id}, stop {held.stop_id}")
        return


def flatten(strategy: Any) -> None:
    """`on_stop`: cancel this desk's orders and close its positions, each sized to sell."""
    instrument_id = strategy.config.instrument_id
    strategy.cancel_all_orders(instrument_id)
    for position in strategy.cache.positions_open(
        instrument_id=instrument_id, strategy_id=strategy.id
    ):
        close(strategy, position)


def canceled(strategy: Any, event: Any) -> None:
    """A close that ended unfilled is tried again on the next candle; a stop that ended while
    the trade is held is placed again."""
    held = strategy.held
    position = _open(strategy)
    if position is None:
        return
    if event.client_order_id == held.stop_id:
        protect(strategy, position)
    elif held.leaving and _closing(strategy, event):
        _failed(held)


def opened(strategy: Any, event: Any) -> None:
    """Hold the trade and rest its stop `stop_below` under the fill. Placed on the fill rather
    than in a list with the entry, which only a HEDGING OMS accepts."""
    held = strategy.held
    held.position_id = event.position_id
    held.entry = held.peak = float(event.avg_px_open)
    below = stop_below(strategy, held.entry)
    held.stop = held.entry * (1 - below) if below > 0 else NAN
    position = strategy.cache.position(event.position_id)
    if position is not None:
        protect(strategy, position)


def changed(strategy: Any, event: Any) -> None:
    """Fit the position's exits to what it holds after this fill; see `_spot.fit_exits`."""
    position = strategy.cache.position(event.position_id)
    if position is not None and position.is_open:
        fit_exits(strategy, position)


def refused(strategy: Any, rule: str, event: Any) -> None:
    """An order the venue or the risk engine turned down, recorded. A refused stop leaves the
    trade bare, so it is closed; a refused close is tried again on the next candle."""
    strategy.counts["refused"] += 1
    refusal(strategy, rule=rule, why=f"order refused: {event.reason}")
    held = strategy.held
    if _open(strategy) is None:
        return
    if event.client_order_id == held.stop_id:
        if not held.leaving:
            leave(strategy, "stop refused")
    elif held.leaving and _closing(strategy, event):
        _failed(held)


def name(rule: str) -> str:
    return rule.replace("nfi_", "NFI ")


def entry_signal(
    instrument: Any,
    rule: str,
    close: float,
    why: str,
    stop: float,
    exits: str,
    book: dict | None = None,
    trend: str = "",
    btc: str = "",
    capped: float = 0.0,
) -> dict[str, Any]:
    """A market buy at the 5m close; `stop` is the stop's distance below it as a fraction,
    0 for none. `book` is the snapshot's readings; `capped` the share the depth cap left, 0 when
    it did not bind; `trend` is `_slow.line`'s."""
    rows = [("Entry", f"{sig.price(instrument, close)}   (market, at the 5m close)")]
    if trend:
        rows.append(("Trend", trend))
    if btc:
        rows.append(("BTC", btc))
    if stop > 0:
        at = sig.price(instrument, close * (1 - stop))
        rows.append(("Stop", f"{at}   ({sig.pct(-stop, 1)} below entry)"))
    else:
        rows.append(("Stop", "none · exits by rule"))
    rows.append(("Exits", priced(instrument, close, exits)))
    if capped:
        rows.append(("Size", f"capped to book depth ({capped:.0%})"))
    return topics.signal(
        strategy=name(rule),
        head=sig.head("🟢", "BUY", instrument),
        instrument=str(instrument.id),
        setup=f"5m · signal {why}" if why else "5m",
        rows=rows,
        book=sig.book_rows(book),
    )


def priced(instrument: Any, close: float, exits: str) -> str:
    """Each `from +X%` in the exits gets the price it means from this entry."""

    def one(m: re.Match) -> str:
        at = sig.price(instrument, close * (1 + float(m.group(1)) / 100))
        return f"from {at} (+{m.group(1)}%)"

    return re.sub(r"from \+(\d+(?:\.\d+)?)%", one, exits)


OUTSIDE = "closed outside the rule"
#: The book's reason in public words, by its prefix; the full reason goes to the log only.
BOOK_REASONS = (
    ("asked by", "book-level exit"),
    ("stale:", "desk retired"),
    ("the operator's close-all", "operator close"),
)
#: A book-driven exit's tag, and its fixed words in the alert.
SELLERS = "book: sellers pressing"


def exit_reason(why: str) -> str:
    """An exit tag in words, the tag kept beside it so a reader can match it to the rule."""
    if why == "signal":
        return "sell signal"
    if why == "stop":
        return "stop hit"
    if why.startswith("closed by book"):
        detail = why.removeprefix("closed by book").lstrip(": ")
        public = next((words for prefix, words in BOOK_REASONS if detail.startswith(prefix)), "")
        return f"closed by the book ({public})" if public else "closed by the book"
    if why == SELLERS:
        return "closed: sellers pressing"
    if why.startswith(OUTSIDE):
        return OUTSIDE
    if "stoploss" in why:
        return f"protective exit ({why})"
    if "profit" in why:
        return f"take profit ({why})"
    return why


def close_signal(instrument: Any, rule: str, entry: float, exit_: float, why: str) -> dict:
    """The price move from the average buy to the average sale, before fees."""
    move = exit_ / entry - 1 if entry > 0 else 0.0
    return topics.signal(
        close=True,
        strategy=name(rule),
        head=sig.head("✅" if move >= 0 else "🔻", "CLOSED", instrument),
        instrument=str(instrument.id),
        setup=f"5m · {exit_reason(why)}",
        rows=[
            ("Bought", sig.price(instrument, entry)),
            ("Sold", sig.price(instrument, exit_)),
            ("Result", f"{sig.pct(move, 1)} before fees"),
        ],
    )


def send(
    strategy: Any,
    rule: str,
    close: float,
    qty: Any,
    why: str,
    exits: str,
    readings: dict,
    distance: float,
) -> None:
    """Read the book, then send the market buy `book_guard` allows: capped to the depth,
    refused on a wide spread or a stale book. The order waits for the snapshot."""
    strategy.held.asking = True
    strategy.book.ask(
        strategy.config.instrument_id,
        lambda book: _send(strategy, rule, close, qty, why, exits, readings, distance, book),
    )


def _send(
    strategy: Any,
    rule: str,
    close: float,
    qty: Any,
    why: str,
    exits: str,
    readings: dict,
    distance: float,
    book: dict | None,
) -> None:
    held, instrument = strategy.held, strategy.instrument
    held.asking = False
    if held.position_id is not None or entering(strategy) or _taken_since(strategy, rule):
        return
    notional = float(qty) * close
    verdict = _book.guard(
        strategy, rule, book, instrument, side=1, notional=notional,
        stop_fraction=stop_below(strategy, close), style="market",
    )  # fmt: skip
    if verdict.refused:
        return
    share = _book.capped(verdict, notional)
    if share:
        step = float(instrument.size_increment)
        qty = instrument.make_qty(math.floor(float(qty) * share / step + 1e-9) * step)
        if not float(qty) > 0:
            _book.count(strategy, "book_thin")
            refusal(strategy, rule=rule, why="book_thin", side=1, detail="capped to nothing")
            return
    capped = {"book_cap": round(share, 3)} if share else {}
    tags = decision(
        strategy, rule=rule, side=1, stop_distance=distance, reason=why, **readings, **capped
    )
    order = strategy.order_factory.market(
        strategy.config.instrument_id, OrderSide.BUY, qty, tags=tags
    )
    held.entry_id = order.client_order_id
    strategy.counts["entries"] += 1
    strategy.submit_order(order)
    announce(strategy, rule, close, why, exits, readings, book, share)


def _taken_since(strategy: Any, rule: str) -> bool:
    """The slot checks again at the send: another desk may have taken the coin, or the book's
    caps filled, while this entry waited for its snapshot. Each records its own refusal."""
    iid = strategy.config.instrument_id
    if (
        out_of_universe(strategy, rule, 1)
        or taken(strategy, rule)
        or _booking.refused(strategy, iid, 1)
    ):
        _book.count(strategy, "taken_while_reading")
        return True
    return False


def announce(
    strategy: Any,
    rule: str,
    close: float,
    why: str,
    exits: str,
    readings: dict | None = None,
    book: dict | None = None,
    capped: float = 0.0,
) -> None:
    """The entry's post, with the book it was sent on, and that book noted as `entry_book`."""
    instrument = strategy.instrument
    stop = stop_below(strategy, close)
    line = _slow.line(readings or {})
    btc = _slow.line(readings or {}, "btc_")
    entry = str(strategy.held.entry_id)
    refusal(strategy, rule=rule, why="entry_book", side=1, entry=entry,
            **(book or {"book": "absent"}))  # fmt: skip
    if instrument is not None and sig.spot(instrument):
        post = entry_signal(instrument, rule, close, why, stop, exits, book, line, btc, capped)
        sig.publish(strategy, post)


def watch(strategy: Any, rule: str) -> _book.Watch:
    """In-trade readings; with no stop, asks pressing on `readings` in a row cut a loser."""

    def held() -> dict:
        h = strategy.held
        if h.position_id is None:
            return {}
        return {
            str(strategy.config.instrument_id): (strategy.config.instrument_id, str(h.position_id))
        }

    def then(_key: str, reading: dict | None, history: Any) -> None:
        h = strategy.held
        if h.leaving or h.stop > 0 or not _book.fresh(strategy, reading) or reading is None:
            return
        if not h.profit(reading["book_mid"]) < 0 or not bookguard.pressing(
            history, bookguard.exits()
        ):
            return
        detail = f"asks {1 - reading['imb1']:.0%} within 1%, under water"
        if _book.exit_rule(strategy, rule, "cut", detail):
            leave(strategy, SELLERS)

    return _book.Watch(strategy, rule, strategy.book, held, then)


def outside(strategy: Any, closing_order_id: Any) -> str:
    """Why a close that was neither this desk's stop, its exit nor the book's: what is known."""
    order = strategy.cache.order(closing_order_id) if closing_order_id else None
    if order is None:
        return f"{OUTSIDE} (closing order {closing_order_id or 'unknown'} not in the cache)"
    kind = f"{order.order_type.name.lower()} {order.side.name.lower()}"
    return f"{OUTSIDE} ({kind} of {order.strategy_id})"


def closed(strategy: Any, event: Any, rule: str = "") -> None:
    held = strategy.held
    if event.position_id != held.position_id:
        return
    instrument = strategy.instrument
    elsewhere = closed_by(strategy, event.closing_order_id)
    stopped = held.stop_id is not None and event.closing_order_id == held.stop_id
    why = elsewhere or held.leaving or ("stop" if stopped else "")
    why = why or outside(strategy, event.closing_order_id)
    if rule and instrument is not None and sig.spot(instrument):
        entry, exit_ = float(event.avg_px_open), float(event.avg_px_close)
        sig.publish(strategy, close_signal(instrument, rule, entry, exit_, why))
    if elsewhere:
        strategy.counts["closed_by_book"] += 1
    elif why == "stop":
        strategy.counts["stopped"] += 1
    elif not held.leaving:
        strategy.counts["closed_outside"] += 1
    for stop in _stops(strategy):
        if not stop.is_pending_cancel:
            strategy.cancel_order(stop)
    strategy.log.info(f"closed {event.position_id}: {why}")
    strategy.held = Held()
