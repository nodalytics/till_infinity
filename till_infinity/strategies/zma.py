"""Z-momentum with attention: band z and summed log returns, combined across timeframes.

z is taken from Nautilus `BollingerBands`: HLC3 mean and population sd, so it
reads up to 0.5 z apart from a close-based z-score (measured 2026-12-13); the
operator chose HLC3. Unmeasured, and `structures.zma`'s results do not transfer.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field, fields
from datetime import timedelta
from decimal import Decimal
from typing import Any

import numpy as np
from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.momentum import RateOfChange
from nautilus_trader.indicators.trend import LinearRegression
from nautilus_trader.indicators.volatility import AverageTrueRange, BollingerBands
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, OrderStatus, PositionSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId, PositionId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts.timeframes import SECONDS, seconds_of
from till_infinity.indicators.focus import ALARM as FOCUS_ALARM
from till_infinity.indicators.focus import THRESHOLD as FOCUS_THRESHOLD
from till_infinity.indicators.focus import WINDOW as FOCUS_WINDOW
from till_infinity.indicators.focus import Focus

from ._exit import Trailing, advance, submit_protected
from ._record import decision, guarded, refusal
from ._sizing import quantity_for

TIMEFRAMES: tuple[str, ...] = ("15m", "1h", "4h")

#: The slowest frame a config may name.
LONGEST = "4h"

#: The range `z_bars` must fall in, inclusive.
BAND_BARS = (50, 200)

#: Calendar days per trading day on a market closed at weekends, so the warm
#: request still holds `z_bars` closed bars of the slowest frame there.
WEEK = 7 / 5

#: How far below the best frame a weight may fall, in the exponent: the
#: smallest weight is at least `exp(-CAP)` of the largest.
CAP = 6.0

STRETCH = ("wicks", "close")
MOMENTUM = ("off", "on")
REGIME = ("off", "focus")
COMBINE = ("fade", "follow")
TREND = ("off", "damp")
ATTENTION = ("score", "equal")
SCORE_MODE = ("days", "bars")
ENTRY = ("market", "band_limit", "confirm")
STOP = ("atr", "structural")
TARGET = ("turn", "mid", "half_mid_trail")
SIZING = ("stop", "strength", "concentration")
THRESHOLD_MODE = ("fixed", "attention_quantile", "attention_signed_quantile")

#: Relative band width below which a band is flat.
FLAT = 1e-9

#: Decisions kept in `Zma.trace`: 52 days of 15-minute bars.
TRACE = 5_000

COUNTS: tuple[str, ...] = (
    "bars",
    "cold",
    "decisions",
    "signals",
    "entries",
    "exits",
    "unsized",
    "no_room",
    "expired",
    "time_stops",
    "halves",
)


class ZmaConfig(StrategyConfig, frozen=True):
    """One instrument; `bar_type` is the decision clock and the stop's ATR."""

    instrument_id: InstrumentId
    bar_type: BarType
    #: Frames read, as `facts.timeframes.SECONDS` keys, none above `LONGEST`.
    #: Coarser than `bar_type` are aggregated internally from it; finer are dropped.
    timeframes: tuple[str, ...] = TIMEFRAMES
    #: `BollingerBands(z_bars, band_k)`, `z_bars` within `BAND_BARS`; `k`
    #: cancels out of z and is kept only so the bands are the framework's defaults.
    z_bars: int = 50
    band_k: float = 2.0
    #: Bar returns the momentum sums, per frame.
    slope_bars: int = 20
    #: `wicks` reads the upside stretch off the high and the downside off the
    #: low; `close` reads both off the close.
    stretch: str = "wicks"
    #: `on` reads the summed log return (a cumsum) over `slope_bars` closed bars,
    #: per bar, in the last closed bar's `log(high / low)`; `off` removes it. Off
    #: by default: gross, the regression-slope arms read flat to negative where
    #: `off` was +0.081R over 1,236 trades (quant-research `zma-backtest.md`).
    momentum: str = "off"
    #: `fade` a stretch whose momentum turns back; `follow` one whose momentum agrees.
    combine: str = "fade"
    #: Momentum, in bar ranges per bar, at which `tanh` gives 0.76 of full weight.
    slope_unit: float = 0.1
    #: `focus` mixes fade and follow by `p = 1 - exp(-statistic / focus_scale)`
    #: from FOCuS on the slowest frame's closes; `off` reads `combine` alone.
    regime: str = "off"
    #: Nats, the statistic's unit: 12 / ln 2 puts p = 0.5, fade and follow
    #: balanced, at the desk's 12-nat alarm. A null of 1,000 returns ends near
    #: 2.1 nats, p 0.11, and a 3-sigma fade nets `3 (1 - 2p)`, so p shrinks it.
    focus_scale: float = FOCUS_ALARM / math.log(2.0)
    focus_window: int = FOCUS_WINDOW
    focus_threshold: float = FOCUS_THRESHOLD
    #: `damp` scales a side's strength by `1 - tanh(against / trend_unit)`, where
    #: `against` is how far a `trend_bars` close fit on the slowest frame runs
    #: against that side's trade, in that frame's bar ranges per bar.
    trend: str = "off"
    trend_bars: int = 50
    trend_unit: float = 0.1
    #: `score` weights frames by their track record; `equal` is 1/n throughout.
    attention: str = "score"
    #: Softmax temperature on a Spearman correlation, which lies in [-1, 1].
    temperature: float = 0.25
    #: Calendar days of settled bars each frame's score is taken over, the same
    #: span on every clock: about 2,880 rows at 15m, 720 at 1h and 180 at 4h.
    score_days: float = 30.0
    #: `days` keeps `score_days` of rows per frame; `bars` keeps each frame's
    #: own count from `score_bars`, `(interval, bars)` pairs. A no-skill
    #: Spearman over n rows has sd ~1/sqrt(n - 1): 30 days gives the 4h frame
    #: 0.075 against 15m's 0.019 and the softmax favours it; 200 bars give 0.071 each.
    score_mode: str = "days"
    score_bars: tuple[tuple[str, int], ...] = (("15m", 200), ("1h", 200), ("4h", 200))
    #: Rows every frame needs before any weight leaves 1/n. The 4h frame is the
    #: last to reach it, after 20 closes or 3-5 days; a Spearman over 20 rows
    #: has a standard error near 0.23, about one `temperature`.
    min_scored: int = 20
    #: One weight vector for z and momentum, or each scored on its own part.
    shared_weights: bool = True
    #: Net strength, in sigmas, at which a side is signalled.
    threshold: float = 2.0
    #: `fixed` is `threshold`. `attention_quantile` gives each frame the
    #: `threshold_q` quantile of its `|stretch|` over the scored record and blends
    #: them by the z weights; `attention_signed_quantile` does the same for the
    #: signed stretch's `threshold_q_upper` and `threshold_q_lower` quantiles, so
    #: the two sides can differ. Both read `threshold` while attention is cold.
    threshold_mode: str = "fixed"
    threshold_q: float = 0.975
    threshold_q_upper: float = 0.975
    threshold_q_lower: float = 0.15
    #: Sigmas the blended threshold may not fall under, on either side.
    threshold_floor: float = 1.0
    atr_bars: int = 14
    #: ATR units from the entry to the stop the venue holds.
    stop_vol: float = 3.0
    risk: float = 0.005
    trade_size: Decimal = Decimal(0)
    #: Close when the net reading turns against the position, not only on the stop.
    exit_on_turn: bool = True
    #: `market` on the cross; `band_limit` rests a limit where the combined z of
    #: the stretched side equals the threshold; `confirm` waits for that stretch
    #: to stop extending and the momentum to point the trade's way. Both lapse after
    #: `entry_bars` decision bars.
    entry: str = "market"
    entry_bars: int = 4
    #: `atr` is `stop_vol` ATR from the entry; `structural` is `stop_pad` signal
    #: bar ranges beyond that bar's low (long) or high (short).
    stop: str = "atr"
    stop_pad: float = 0.1
    #: `turn` exits when the net turns; `mid` rests a limit at the combined band
    #: middle; `half_mid_trail` closes half at the close of the first bar to reach
    #: it, then trails the rest by the stop distance. Both `mid` modes need `fade`.
    target: str = "turn"
    #: Decision bars after the fill before the position is closed; 0 is off.
    time_stop_bars: int = 0
    #: `stop` sizes from the stop alone; `strength` scales that by
    #: `min(1, strength_c * |net| / threshold)`; `concentration` by
    #: `0.5 + 0.5 * concentration(z weights)`.
    sizing: str = "stop"
    strength_c: float = 0.5
    #: Fold history through `_fold` at start so the first live bar can decide warm.
    warm: bool = True
    #: Seconds to wait for the warm response before subscribing without it.
    warm_timeout: float = 300.0
    allocation: float = 1.0

    def __post_init__(self) -> None:
        longest = SECONDS[LONGEST]
        for interval in self.timeframes:
            if not 0.0 < SECONDS.get(interval, 0.0) <= longest:
                raise ValueError(f"timeframe {interval!r} is not a clock up to {LONGEST}")
        low, high = BAND_BARS
        if not low <= self.z_bars <= high:
            raise ValueError(f"z_bars={self.z_bars} is outside {low}..{high}")
        if self.score_days <= 0.0 or self.min_scored < 3:
            raise ValueError("score_days must be positive and min_scored at least 3")
        self._check_lookback()
        for name, known in (
            ("entry", ENTRY),
            ("stop", STOP),
            ("target", TARGET),
            ("sizing", SIZING),
        ):
            if getattr(self, name) not in known:
                raise ValueError(f"{name}={getattr(self, name)!r}. Known: {', '.join(known)}.")
        if self.target != "turn" and self.combine != "fade":
            raise ValueError(
                f"target={self.target!r} aims at the band middle, which only a fade faces"
            )
        if self.entry_bars < 1 or self.stop_pad < 0.0 or self.time_stop_bars < 0:
            raise ValueError("entry_bars >= 1, stop_pad >= 0 and time_stop_bars >= 0")
        if not self.strength_c > 0.0:
            raise ValueError("strength_c must be positive")
        if self.threshold_mode not in THRESHOLD_MODE:
            raise ValueError(
                f"threshold_mode={self.threshold_mode!r}. Known: {', '.join(THRESHOLD_MODE)}."
            )
        if not 0.0 < self.threshold_q < 1.0:
            raise ValueError("threshold_q must lie in (0, 1)")
        if not 0.0 < self.threshold_q_lower < self.threshold_q_upper < 1.0:
            raise ValueError("0 < threshold_q_lower < threshold_q_upper < 1")
        if self.threshold_floor < 0.0:
            raise ValueError("threshold_floor must be >= 0")
        if self.threshold_mode == "attention_signed_quantile" and not self.threshold_floor > 0.0:
            raise ValueError("a signed threshold needs a positive floor, or a bound can cross zero")

    def _check_lookback(self) -> None:
        if self.score_mode not in SCORE_MODE:
            raise ValueError(f"score_mode={self.score_mode!r}. Known: {', '.join(SCORE_MODE)}.")
        if self.score_mode == "bars":
            counts = dict(self.score_bars)
            for interval in self.timeframes:
                if counts.get(interval, 0) < self.min_scored:
                    raise ValueError(
                        f"score_bars needs {interval!r} at or above min_scored={self.min_scored}"
                    )


@dataclass(frozen=True, slots=True)
class Reading:
    """z in sigmas of the frame's HLC3 band; `cumsum` in the last closed bar's ranges per bar."""

    z_close: float
    z_high: float
    z_low: float
    cumsum: float = 0.0

    def mirrored(self) -> Reading:
        """The same reading on the negated chart, high and low swapped."""
        return Reading(
            z_close=-self.z_close, z_high=-self.z_low, z_low=-self.z_high, cumsum=-self.cumsum
        )


Z_FIELDS = ("z_close", "z_high", "z_low")
SLOPE_FIELDS = ("cumsum",)


def combined(
    readings: list[Reading], z_weights: list[float], slope_weights: list[float]
) -> Reading:
    """`sum(w * z)` with the z weights and `sum(w * cumsum)` with the momentum weights."""
    out = {}
    for name in Z_FIELDS:
        out[name] = sum(w * getattr(r, name) for w, r in zip(z_weights, readings, strict=True))
    for name in SLOPE_FIELDS:
        out[name] = sum(w * getattr(r, name) for w, r in zip(slope_weights, readings, strict=True))
    return Reading(**out)


def stretch(reading: Reading, config: ZmaConfig) -> float:
    """Signed stretch in sigmas: positive is stretched up."""
    if config.stretch == "wicks":
        return max(reading.z_high, 0.0) - max(-reading.z_low, 0.0)
    return reading.z_close


def momentum(reading: Reading, config: ZmaConfig) -> float:
    """Signed momentum in bar ranges per bar, 0.0 when the term is off."""
    return 0.0 if config.momentum == "off" else reading.cumsum


def damping(trend: float, config: ZmaConfig) -> float:
    """The long side's factor in (0, 1]: below 1 only while the trend runs down."""
    if config.trend == "off":
        return 1.0
    # `1 - tanh(x)` as `2e / (1 + e)`, `e = exp(-2x)`: the first rounds to 0.0 past x = 19.
    e = math.exp(-2.0 * max(-trend, 0.0) / config.trend_unit)
    return 2.0 * e / (1.0 + e)


def leaning(reading: Reading, config: ZmaConfig, trend: float, combine: str) -> float:
    """The long strength under `combine`, >= 0.

    A long fade buys a dip and a long follow buys a spike; a downtrend runs
    against both, so one damping serves fade and follow alike.
    """
    away = stretch(reading, config)
    lean = max(-away, 0.0) if combine == "fade" else max(away, 0.0)
    lean *= damping(trend, config)
    if config.momentum == "off":
        return lean
    return lean * (1.0 + math.tanh(momentum(reading, config) / config.slope_unit))


def regime_p(statistic: float, config: ZmaConfig) -> float:
    """The follow share in [0, 1): 0 with no changepoint evidence, toward 1 with a lot."""
    if config.regime == "off":
        return 0.0
    return 1.0 - math.exp(-max(statistic, 0.0) / config.focus_scale)


def strength(reading: Reading, config: ZmaConfig, trend: float = 0.0, p: float = 0.0) -> float:
    """How strongly this reading asks for a long, >= 0. The short is the mirror's.

    Under `regime="focus"` it is `(1 - p) * fade + p * follow` and `combine` is
    not read here; `p` is the same on both sides, so the mirror identity holds.
    """
    if config.regime == "off":
        return leaning(reading, config, trend, config.combine)
    fade = leaning(reading, config, trend, "fade")
    return (1.0 - p) * fade + p * leaning(reading, config, trend, "follow")


def net(reading: Reading, config: ZmaConfig, trend: float = 0.0, p: float = 0.0) -> float:
    """Long strength minus short strength, one code path for both sides."""
    return strength(reading, config, trend, p) - strength(reading.mirrored(), config, -trend, p)


def weights(scores: list[float], temperature: float, cap: float = CAP) -> list[float]:
    """Softmax over `scores / temperature`, each exponent floored at `-cap` below the best."""
    if not scores:
        return []
    if not temperature > 0.0 or math.isinf(temperature):
        return [1.0 / len(scores)] * len(scores)
    scaled = [s / temperature for s in scores]
    top = max(scaled)
    raw = [math.exp(max(v - top, -cap)) for v in scaled]
    total = sum(raw)
    return [w / total for w in raw]


def _ranks(values: np.ndarray) -> np.ndarray:
    """Ranks from 0, ties given the mean of the ranks they span."""
    order = np.argsort(values, kind="mergesort")
    ordered = values[order]
    first = np.r_[True, ordered[1:] != ordered[:-1]]
    starts = np.flatnonzero(first)
    ends = np.r_[starts[1:], len(values)] - 1
    ranks = np.empty(len(values))
    ranks[order] = ((starts + ends) / 2.0)[np.cumsum(first) - 1]
    return ranks


def spearman(xs: Any, ys: Any) -> float:
    """Rank correlation with ties averaged; 0.0 where either side has no spread."""
    if len(xs) < 3:
        return 0.0
    rx = _ranks(np.asarray(xs, dtype=float))
    ry = _ranks(np.asarray(ys, dtype=float))
    rx -= rx.mean()
    ry -= ry.mean()
    sxx, syy = float(rx @ rx), float(ry @ ry)
    return float(rx @ ry) / math.sqrt(sxx * syy) if sxx > 0.0 and syy > 0.0 else 0.0


def price_at(
    z: float, middles: list[float], sds: list[float], weights: list[float]
) -> float | None:
    """The price whose weighted band z is `z`; frames with a flat band read 0 and drop out."""
    slope = sum(w / sd for w, sd in zip(weights, sds, strict=True) if sd > 0.0)
    if slope <= 0.0:
        return None
    level = sum(w * m / sd for w, m, sd in zip(weights, middles, sds, strict=True) if sd > 0.0)
    return (z + level) / slope


def concentration(weights: list[float]) -> float:
    """1 minus the weights' entropy over `log n`: 0 at 1/n, 1 on a single frame."""
    if len(weights) < 2:
        return 0.0
    entropy = -sum(w * math.log(w) for w in weights if w > 0.0)
    return max(0.0, 1.0 - entropy / math.log(len(weights)))


def size_factor(config: ZmaConfig, value: float, z_weights: list[float], at: float) -> float:
    """`at` is the threshold the entry crossed, on its own side."""
    if config.sizing == "strength":
        return min(1.0, config.strength_c * abs(value) / at)
    if config.sizing == "concentration":
        return 0.5 + 0.5 * concentration(z_weights)
    return 1.0


def confirmed(side: int, now: Reading, prev: Reading, config: ZmaConfig) -> bool:
    """The stretch behind a `side` entry has stopped extending, and the momentum points `side`."""
    if side < 0:
        now, prev = now.mirrored(), prev.mirrored()
    fade = config.combine == "fade"
    easing = now.z_low > prev.z_low if fade else now.z_high < prev.z_high
    return easing and (config.momentum == "off" or momentum(now, config) > 0.0)


def band_z(x: float, middle: float, upper: float, k: float) -> float:
    """`(x - middle) / sd` with `sd = (upper - middle) / k`; 0.0 on a band with no width.

    A width under `FLAT` of the price is float residue from a window of equal
    prices, and dividing by it reads 1e11 sigmas.
    """
    sd = (upper - middle) / k if k > 0.0 else 0.0
    return (x - middle) / sd if sd > FLAT * abs(middle) else 0.0


def signal(value: float, threshold: float, short_at: float | None = None) -> int:
    """+1 at or over `threshold`, -1 at or under `-short_at`, which defaults to `threshold`."""
    if value >= threshold:
        return 1
    if value <= -(threshold if short_at is None else short_at):
        return -1
    return 0


def blend(values: list[float], weights: list[float]) -> float:
    return sum(w * v for w, v in zip(weights, values, strict=True))


def net_bounds(up: float, down: float, config: ZmaConfig) -> tuple[float, float]:
    """`(long_at, short_at)` on the net from bounds on the signed stretch.

    The short side reads the mirrored chart, whose lower quantile is minus the
    original's upper: so a fade's short crosses `up` and its long `down`, and
    only `threshold_q_lower = 1 - threshold_q_upper` keeps the rule antisymmetric.
    """
    return (-down, up) if config.combine == "fade" else (up, -down)


@dataclass(slots=True)
class Ticket:
    """One entry under a non-default option, from submission to flat."""

    entry_id: object
    stop_id: object
    target_id: object | None
    side: int
    qty: object
    at: float
    reach: float
    placed: int
    mid: float | None = None
    filled_at: int | None = None
    halved: bool = False
    reattached: bool = False


@dataclass(slots=True)
class Frame:
    """One timeframe's indicators and the track record its weight reads."""

    interval: str
    bar_type: BarType
    bands: BollingerBands
    #: `RateOfChange(slope_bars + 1, use_log=True)`: period `N + 1` sums N log returns.
    roc: RateOfChange | None
    #: `(net, oriented stretch, momentum, next move, ts_event)` per settled
    #: closed bar, the settling bar's stamp last; `_fold` keeps `score_days` of it.
    record: deque[tuple[float, float, float, float, int]]
    reading: Reading | None = None
    called_at: float = 0.0
    #: The last closed bar's `high - low`, and `log(high / low)`, held across a zero-range bar.
    span: float = 0.0
    log_span: float = 0.0
    #: The regime's follow share when `reading` was taken.
    p: float = 0.0
    scores: dict[int, float] = field(default_factory=dict)
    tails: dict[tuple, tuple[float, ...]] = field(default_factory=dict)

    @property
    def indicators(self) -> tuple:
        return (self.bands,) if self.roc is None else (self.bands, self.roc)

    @property
    def warm(self) -> bool:
        return self.span > 0.0 and all(i.initialized for i in self.indicators)

    def read(self, high: float, low: float, close: float) -> Reading:
        """This closed bar against the bands and fits that have just folded it."""
        middle, upper, k = self.bands.middle, self.bands.upper, self.bands.k
        cumsum = 0.0
        if self.roc is not None and self.log_span > 0.0:
            cumsum = self.roc.value / (self.roc.period - 1) / self.log_span
        return Reading(
            z_close=band_z(close, middle, upper, k),
            z_high=band_z(high, middle, upper, k),
            z_low=band_z(low, middle, upper, k),
            cumsum=cumsum,
        )

    def score(self, part: int) -> float:
        """Spearman of `record[part]` against the next closed bar's move, cached per append."""
        if part not in self.scores:
            n = len(self.record)
            xs = np.fromiter((row[part] for row in self.record), float, n)
            moves = np.fromiter((row[3] for row in self.record), float, n)
            self.scores[part] = spearman(xs, moves)
        return self.scores[part]

    def quantiles(self, qs: tuple[float, ...], sign: float) -> tuple[float, ...]:
        """Quantiles of `sign * stretch` over the record, or of `|stretch|` at `sign` 0.

        Cached per append like `score`. The record holds settled rows only, so
        the latest closed bar enters one bar later and no forming bar ever does.
        """
        key = (qs, sign)
        if key not in self.tails:
            x = np.fromiter((row[1] for row in self.record), float, len(self.record))
            x = np.abs(x) if sign == 0.0 else sign * x
            self.tails[key] = tuple(float(v) for v in np.quantile(x, qs))
        return self.tails[key]


def frame_bar_type(base: BarType, interval: str) -> BarType | None:
    """`interval` on the same instrument: `base` itself, a composite of it, or None if finer."""
    want, have = SECONDS.get(interval, 0.0), seconds_of(base)
    if want <= 0.0 or have <= 0.0 or want < have:
        return None
    if want == have:
        return base
    instrument, step, aggregation, price, source = str(base).split("@")[0].rsplit("-", 4)
    for size, name in ((86_400, "DAY"), (3_600, "HOUR"), (60, "MINUTE")):
        if want % size == 0:
            spec = f"{int(want // size)}-{name}"
            break
    return BarType.from_str(f"{instrument}-{spec}-{price}-INTERNAL@{step}-{aggregation}-{source}")


class Zma(Strategy):
    """Fade (or follow) the attention-combined stretch, confirmed by the combined momentum."""

    def __init__(self, config: ZmaConfig) -> None:
        super().__init__(config)
        for name, value, known in (
            ("stretch", config.stretch, STRETCH),
            ("momentum", config.momentum, MOMENTUM),
            ("regime", config.regime, REGIME),
            ("combine", config.combine, COMBINE),
            ("attention", config.attention, ATTENTION),
            ("trend", config.trend, TREND),
        ):
            if value not in known:
                raise ValueError(f"{name}={value!r}. Known: {', '.join(known)}.")
        if config.slope_unit <= 0.0 or config.threshold <= 0.0:
            raise ValueError("slope_unit and threshold must be positive")
        if config.trend_unit <= 0.0 or config.trend_bars < 2:
            raise ValueError("trend_unit must be positive and trend_bars at least 2")
        if config.focus_scale <= 0.0 or config.slope_bars < 1:
            raise ValueError("focus_scale must be positive and slope_bars at least 1")
        self.atr = AverageTrueRange(config.atr_bars)
        self.frames: dict[BarType, Frame] = {}
        for interval in dict.fromkeys(config.timeframes):
            bar_type = frame_bar_type(config.bar_type, interval)
            if bar_type is None:
                continue
            # Keyed standard: a composite type's bars arrive without the `@` source.
            self.frames[bar_type.standard()] = Frame(
                interval=interval,
                bar_type=bar_type,
                bands=BollingerBands(config.z_bars, config.band_k),
                roc=(
                    RateOfChange(config.slope_bars + 1, use_log=True)
                    if config.momentum == "on"
                    else None
                ),
                record=deque(),
            )
        if not self.frames:
            raise ValueError(
                f"no timeframe in {config.timeframes} is at or above {config.bar_type}"
            )
        self.keep = dict(config.score_bars)
        self.slowest = max(self.frames.values(), key=lambda f: seconds_of(f.bar_type))
        self.trend_fit = LinearRegression(config.trend_bars)
        self.focus = Focus(config.focus_window, config.focus_threshold)
        self.instrument = None
        self.live = False
        self.warmed: dict[str, int] = dict.fromkeys((f.interval for f in self.frames.values()), 0)
        self.late = 0
        self.standing = 0
        #: Whether any entry, stop, target or sizing option is off its default.
        self.managed = (config.entry, config.stop, config.target, config.sizing) != (
            "market",
            "atr",
            "turn",
            "stop",
        ) or bool(config.time_stop_bars)
        self.ticket: Ticket | None = None
        self.trailing = Trailing()
        self.armed, self.armed_at = 0, 0
        self.prev_joined: Reading | None = None
        self._bar: Bar | None = None
        self._ready: list[Frame] = []
        self._z_w: list[float] = []
        #: `(long_at, short_at)` on the net at the latest decision, both positive.
        self._at: tuple[float, float] = (config.threshold, config.threshold)
        self.counts: dict[str, int] = dict.fromkeys(COUNTS, 0)
        self._p = 0.0
        #: `(ts_event, net, z weights, slope weights, (long_at, short_at), trend,
        #: (focus statistic, p))` per decision.
        self.trace: deque[
            tuple[
                int,
                float,
                dict[str, float],
                dict[str, float],
                tuple[float, float],
                float,
                tuple[float, float],
            ]
        ] = deque(maxlen=TRACE)

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        if self.config.trend == "damp":
            self.register_indicator_for_bars(self.slowest.bar_type, self.trend_fit)
        if self.config.regime == "focus":
            self.register_indicator_for_bars(self.slowest.bar_type, self.focus)
        for frame in self.frames.values():
            for indicator in frame.indicators:
                self.register_indicator_for_bars(frame.bar_type, indicator)
        if self.config.warm:
            self._warm()
        else:
            self._go_live("warm pass off")

    def warm_seconds(self) -> float:
        """History each frame needs: its bands or fits, one reading, then its scored rows."""
        cfg = self.config
        need = 2 + max(
            cfg.z_bars,
            cfg.slope_bars + 1,
            cfg.trend_bars if cfg.trend == "damp" else 0,
            cfg.focus_window + 1 if cfg.regime == "focus" else 0,
        )
        slowest = max(seconds_of(f.bar_type) for f in self.frames.values())
        if cfg.score_mode == "bars":
            return max(
                (self.keep[f.interval] + need) * seconds_of(f.bar_type) * WEEK
                for f in self.frames.values()
            )
        return cfg.score_days * 86_400.0 + need * slowest * WEEK

    def _warm(self) -> None:
        """Request base bars and let the engine aggregate every composite frame from them.

        The broker's own 1h and 4h bars are cut on its server clock, not the
        aggregator's, so requesting them would warm a different series.
        Subscribing waits for the response, so history cannot interleave live bars.
        """
        base = self.config.bar_type
        span = self.warm_seconds()
        now = self.clock.utc_now()
        start, end = now - timedelta(seconds=span), now - timedelta(microseconds=1)
        limit = math.ceil(span / seconds_of(base))
        composites = [f.bar_type for f in self.frames.values() if f.bar_type != base]
        self.clock.set_time_alert(
            "zma-warm",
            now + timedelta(seconds=self.config.warm_timeout),
            lambda _: self._go_live("warm response timed out"),
        )

        def done(_: Any) -> None:
            self._go_live("warm pass done")

        self.log.info(f"zma warm requesting {limit} bars of {base} from {start}")
        if base.is_composite():
            self.request_aggregated_bars(
                [base, *composites], start, end, limit, callback=done, update_subscriptions=True
            )
        elif composites:
            self.request_aggregated_bars(
                composites,
                start,
                end,
                limit,
                callback=done,
                include_external_data=True,
                update_subscriptions=True,
            )
        else:
            self.request_bars(base, start, end, limit, callback=done)

    def _go_live(self, why: str) -> None:
        """Subscribe once; every bar from here on is live and may trade."""
        if self.live:
            return
        self.live = True
        if "zma-warm" in self.clock.timer_names:
            self.clock.cancel_timer("zma-warm")
        self.subscribe_bars(self.config.bar_type)
        for frame in self.frames.values():
            if frame.bar_type != self.config.bar_type:
                self.subscribe_bars(frame.bar_type)
        rows = {f.interval: len(f.record) for f in self.frames.values()}
        self.log.info(
            f"zma live, {why}: folded {self.warmed}, scored rows {rows}, "
            f"attention {'warm' if self.attention_warm() else 'cold'}"
        )

    def on_historical_data(self, data: Any) -> None:
        """Fold the warm response and decide nothing."""
        for bar in data if isinstance(data, (list, tuple)) else [data]:
            frame = self.frames.get(bar.bar_type) if isinstance(bar, Bar) else None
            if frame is None:
                continue
            if self.live:
                # Registered indicators have already taken this bar, out of order.
                self.late += 1
                if self.late == 1:
                    self.log.error("zma history arrived after going live: warm state is off")
                continue
            self._fold(frame, bar)
            self.warmed[frame.interval] += 1

    @guarded
    def on_bar(self, bar: Bar) -> None:
        frame = self.frames.get(bar.bar_type)
        if frame is not None:
            self._fold(frame, bar)
        if bar.bar_type != self.config.bar_type:
            return
        self.counts["bars"] += 1
        ready = [f for f in self.frames.values() if f.reading is not None]
        if not ready or not self.atr.initialized:
            self.counts["cold"] += 1
            return
        self._decide(bar, ready)

    def _fold(self, frame: Frame, bar: Bar) -> None:
        """Settle the previous closed bar's reading against this close, then read again."""
        high, low, close = float(bar.high), float(bar.low), float(bar.close)
        if high > low:
            frame.span = high - low
            if low > 0.0:
                frame.log_span = math.log(high / low)
        if not frame.warm:
            return
        if frame.reading is not None:
            past = frame.reading
            away = stretch(past, self.config)
            oriented = -away if self.config.combine == "fade" else away
            now = int(bar.ts_event)
            frame.record.append(
                (
                    net(past, self.config, p=frame.p),
                    oriented,
                    momentum(past, self.config),
                    close - frame.called_at,
                    now,
                )
            )
            if self.config.score_mode == "bars":
                while len(frame.record) > self.keep[frame.interval]:
                    frame.record.popleft()
            else:
                oldest = now - int(self.config.score_days * 86_400e9)
                while frame.record[0][4] <= oldest:
                    frame.record.popleft()
            frame.scores.clear()
            frame.tails.clear()
        frame.reading = frame.read(high, low, close)
        frame.p = self.regime()
        frame.called_at = close

    def attention_warm(self) -> bool:
        """Every frame reads and holds `min_scored` settled rows."""
        return all(
            f.reading is not None and len(f.record) >= self.config.min_scored
            for f in self.frames.values()
        )

    def attention(self, ready: list[Frame]) -> tuple[list[float], list[float]]:
        """`(z weights, slope weights)`: 1/n until every frame holds `min_scored` rows."""
        equal = [1.0 / len(ready)] * len(ready)
        cold = any(len(f.record) < self.config.min_scored for f in ready)
        if self.config.attention == "equal" or cold:
            return equal, equal
        if self.config.shared_weights:
            shared = weights([f.score(0) for f in ready], self.config.temperature)
            return shared, shared
        z = weights([f.score(1) for f in ready], self.config.temperature)
        slope = weights([f.score(2) for f in ready], self.config.temperature)
        return z, slope

    def bounds(self, ready: list[Frame], z_w: list[float]) -> tuple[float, float, str]:
        """`(long_at, short_at, log)`: the thresholds on the net this decision reads."""
        cfg = self.config
        if cfg.threshold_mode == "fixed" or not self.attention_warm():
            return cfg.threshold, cfg.threshold, f"thr {cfg.threshold:.3f}"
        if cfg.threshold_mode == "attention_quantile":
            per = [f.quantiles((cfg.threshold_q,), 0.0)[0] for f in ready]
            thr = max(cfg.threshold_floor, blend(per, z_w))
            each = " ".join(f"{f.interval}={t:.3f}" for f, t in zip(ready, per, strict=True))
            return thr, thr, f"thr {thr:.3f} [{each}]"
        sign = -1.0 if cfg.combine == "fade" else 1.0
        qs = (cfg.threshold_q_lower, cfg.threshold_q_upper)
        per = [f.quantiles(qs, sign) for f in ready]
        down = min(-cfg.threshold_floor, blend([p[0] for p in per], z_w))
        up = max(cfg.threshold_floor, blend([p[1] for p in per], z_w))
        long_at, short_at = net_bounds(up, down, cfg)
        each = " ".join(
            f"{f.interval}={p[1]:+.3f}/{p[0]:+.3f}" for f, p in zip(ready, per, strict=True)
        )
        return long_at, short_at, f"up {up:+.3f} down {down:+.3f} [{each}]"

    def trend(self) -> float:
        """The slowest frame's close fit in its last closed bar's ranges per bar; 0.0 until warm."""
        if self.config.trend == "off" or not self.trend_fit.initialized:
            return 0.0
        span = self.slowest.span
        return self.trend_fit.slope / span if span > 0.0 else 0.0

    def regime(self) -> float:
        """The follow share from the slowest frame's last closed bar; 0.0 while off or cold."""
        return regime_p(self.focus.statistic, self.config)

    def _decide(self, bar: Bar, ready: list[Frame]) -> None:
        self.counts["decisions"] += 1
        z_w, slope_w = self.attention(ready)
        joined = combined([f.reading for f in ready], z_w, slope_w)
        prev, self.prev_joined = self.prev_joined, joined
        self._bar, self._ready, self._z_w = bar, ready, z_w
        trend = self.trend()
        p = self.regime()
        value = net(joined, self.config, trend, p)
        long_at, short_at, said = self.bounds(ready, z_w)
        if self.config.trend == "damp":
            damp = (damping(trend, self.config), damping(-trend, self.config))
            said += f" trend {trend:+.4f} damp {damp[0]:.3f}/{damp[1]:.3f}"
        if self.config.regime == "focus":
            said += f" focus {self.focus.statistic:.3f} p {p:.3f}"
        self._at = (long_at, short_at)
        self._p = p
        z_by = {f.interval: w for f, w in zip(ready, z_w, strict=True)}
        slope_by = {f.interval: w for f, w in zip(ready, slope_w, strict=True)}
        regime = (self.focus.statistic, p)
        self.trace.append((int(bar.ts_event), value, z_by, slope_by, self._at, trend, regime))
        self.log.info(f"zma net {value:+.3f} {said} {self._describe(ready, z_w, slope_w, joined)}")
        wanted = signal(value, long_at, short_at)

        closed = self.managed and self._manage(bar)
        held = 0 if closed else self._held_side()
        turn = self.config.exit_on_turn and self.config.target == "turn"
        if held and turn and value * held < 0.0:
            self.counts["exits"] += 1
            self.log.info(f"zma closing {held:+d}: net {value:+.3f} turned against it")
            self.close_all_positions(self.config.instrument_id)
            held = 0
        if self.armed and (
            held or self.counts["decisions"] - self.armed_at > self.config.entry_bars
        ):
            self.armed = 0
        elif self.armed and prev is not None and confirmed(self.armed, joined, prev, self.config):
            side, self.armed = self.armed, 0
            self._enter(side, float(bar.close), value, z_by)
            held = side
        if wanted == self.standing:
            return
        self.standing = wanted
        if wanted == 0:
            return
        self.counts["signals"] += 1
        if held or self.ticket is not None:
            return
        if self.config.entry == "confirm":
            self.armed, self.armed_at = wanted, self.counts["decisions"]
            return
        self._enter(wanted, float(bar.close), value, z_by)

    def _price_at(self, z: float) -> float | None:
        bands = [f.bands for f in self._ready]
        sds = [(b.upper - b.middle) / b.k if b.k > 0.0 else 0.0 for b in bands]
        sds = [sd if sd > FLAT * abs(b.middle) else 0.0 for sd, b in zip(sds, bands, strict=True)]
        return price_at(z, [b.middle for b in bands], sds, self._z_w)

    def _tradable(self, qty) -> bool:
        floor = self.instrument.min_quantity
        return qty.as_double() > 0.0 and (floor is None or qty >= floor)

    def _manage(self, bar: Bar) -> bool:
        """Lapse an unfilled entry, run the time stop, the half and the trail; True if it closed."""
        t = self.ticket
        if t is None:
            return False
        now = self.counts["decisions"]
        if t.filled_at is None:
            if now - t.placed >= self.config.entry_bars:
                self.counts["expired"] += 1
                self.cancel_all_orders(self.config.instrument_id)
                self.ticket = None
            return False
        if not self._held_side():
            self.cancel_all_orders(self.config.instrument_id)
            self.trailing.forget()
            self.ticket = None
            return False
        if self.config.time_stop_bars and now - t.filled_at >= self.config.time_stop_bars:
            self.counts["time_stops"] += 1
            self.close_all_positions(self.config.instrument_id)
            self.cancel_all_orders(self.config.instrument_id)
            self.trailing.forget()
            self.ticket = None
            return True
        if t.mid is None:
            return False
        if t.halved:
            advance(self, self.trailing, float(bar.close))
            return False
        reached = float(bar.high) >= t.mid if t.side > 0 else float(bar.low) <= t.mid
        half = self.instrument.make_qty(float(t.qty) / 2.0)
        if not reached or not self._tradable(half):
            return False
        self.counts["halves"] += 1
        self.submit_order(
            self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.SELL if t.side > 0 else OrderSide.BUY,
                quantity=half,
                reduce_only=True,
            ),
            position_id=self._position_of(t),
        )
        t.halved = True
        stop = self.cache.order(t.stop_id)
        at = float(stop.trigger_price) if stop is not None else t.at - t.side * t.reach
        self.trailing.hold(order_id=t.stop_id, at=at, offset=t.reach, side=t.side, entry=t.at)
        return False

    def on_position_opened(self, event) -> None:
        t = self.ticket
        if t is not None and t.filled_at is None and event.position_id == self._position_of(t):
            self._filled(t)

    def _position_of(self, t: Ticket) -> PositionId:
        return PositionId(f"P-{t.entry_id.value}")

    def on_order_rejected(self, event) -> None:
        t = self.ticket
        if t is not None and t.filled_at is not None and event.client_order_id != t.entry_id:
            self._reattach(t)

    def _filled(self, t: Ticket) -> None:
        t.filled_at = self.counts["decisions"]
        self._reattach(t)

    def _reattach(self, t: Ticket) -> None:
        """Resubmit, once, a leg refused because the resting entry's position did not exist yet.

        A second refusal means price is already through the stop, so the position closes.
        """
        stop = self.cache.order(t.stop_id)
        if stop is not None and stop.status == OrderStatus.REJECTED and t.reattached:
            self.log.error(f"zma stop refused twice for {t.entry_id}: closing at market")
            self.close_all_positions(self.config.instrument_id)
            self.cancel_all_orders(self.config.instrument_id)
            self.ticket = None
            return
        position = self.cache.position(self._position_of(t))
        held = position.quantity if position is not None else t.qty
        if stop is not None and stop.status == OrderStatus.REJECTED:
            t.reattached = True
            again = self.order_factory.stop_market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.SELL if t.side > 0 else OrderSide.BUY,
                quantity=held,
                trigger_price=stop.trigger_price,
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
            )
            self.submit_order(again, position_id=self._position_of(t))
            t.stop_id = again.client_order_id
        target = self.cache.order(t.target_id) if t.target_id is not None else None
        if target is not None and target.status == OrderStatus.REJECTED:
            again = self.order_factory.limit(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.SELL if t.side > 0 else OrderSide.BUY,
                quantity=held,
                price=target.price,
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
            )
            self.submit_order(again, position_id=self._position_of(t))
            t.target_id = again.client_order_id

    def _describe(
        self, ready: list[Frame], z_w: list[float], slope_w: list[float], joined: Reading
    ) -> str:
        parts = []
        for frame, wz, ws in zip(ready, z_w, slope_w, strict=True):
            r = frame.reading
            parts.append(
                f"{frame.interval} wz={wz:.3f} ws={ws:.3f} "
                f"z={r.z_close:+.2f}/{r.z_high:+.2f}/{r.z_low:+.2f} cumsum={r.cumsum:+.3f}"
            )
        values = " ".join(f"{f.name}={getattr(joined, f.name):+.3f}" for f in fields(joined))
        return f"[{values}] " + "; ".join(parts)

    def _held_side(self) -> int:
        for position in self.cache.positions_open(
            instrument_id=self.config.instrument_id, strategy_id=self.id
        ):
            return 1 if position.side == PositionSide.LONG else -1
        return 0

    def _options(self, factor: float, at: float) -> dict[str, Any]:
        """Tags recording the options off their defaults, for the decision journal."""
        cfg, extra = self.config, {}
        if self.managed:
            extra = {"entry_style": cfg.entry, "stop_style": cfg.stop, "target_style": cfg.target}
            extra |= {"size_factor": factor, "at": at}
        if cfg.regime == "focus":
            extra |= {"focus": self.focus.statistic, "focus_p": self._p}
        return extra

    def _enter(self, side: int, price: float, value: float, z_by: dict[str, float]) -> None:
        cfg = self.config
        at, resting = price, False
        crossed = self._at[0] if side > 0 else self._at[1]
        if cfg.entry == "band_limit":
            z = -side * crossed if cfg.combine == "fade" else side * crossed
            edge = self._price_at(z)
            if edge is None:
                self.counts["no_room"] += 1
                refusal(self, rule="zma", why="flat_band", side=side)
                return
            # An edge price is already through fills at the close, so it is a market order.
            resting = side * (price - edge) > 0.0
            at = edge if resting else price
        if cfg.stop == "structural":
            bar = self._bar
            edge = float(bar.low) if side > 0 else float(bar.high)
            pad = cfg.stop_pad * (float(bar.high) - float(bar.low))
            reach = side * (at - (edge - side * pad))
        else:
            reach = cfg.stop_vol * float(self.atr.value)
        qty = quantity_for(self, reach) if reach > 0.0 else None
        factor = size_factor(cfg, value, self._z_w, crossed)
        if qty is not None and factor < 1.0:
            qty = self.instrument.make_qty(float(qty) * factor)
            qty = qty if self._tradable(qty) else None
        if qty is None:
            self.counts["unsized"] += 1
            refusal(self, rule="zma", why="unsized", side=side, stop=reach)
            return
        mid = self._price_at(0.0) if cfg.target != "turn" else None
        if cfg.target != "turn" and (mid is None or side * (mid - at) <= 0.0):
            self.counts["no_room"] += 1
            refusal(self, rule="zma", why="no_room", side=side, mid=mid, price=at)
            return
        extra = self._options(factor, at)
        self.counts["entries"] += 1
        order_side = OrderSide.BUY if side > 0 else OrderSide.SELL
        tags = decision(
            self,
            rule="zma",
            side=side,
            stop_distance=reach,
            stop_vol=float(cfg.stop_vol),
            mode=cfg.combine,
            price=price,
            net=value,
            **{f"w_{k}": v for k, v in z_by.items()},
            **extra,
        )
        if resting:
            entry = self.order_factory.limit(
                instrument_id=cfg.instrument_id,
                order_side=order_side,
                quantity=qty,
                price=self.instrument.make_price(at),
                time_in_force=TimeInForce.GTC,
                tags=tags,
            )
        else:
            entry = self.order_factory.market(
                instrument_id=cfg.instrument_id, order_side=order_side, quantity=qty, tags=tags
            )
        stop = at - side * reach
        target = mid if cfg.target == "mid" else None
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop, target=target)
        if protect is None:
            return
        self.log.info(f"zma {side:+d} at {at}, stop {stop:.5f}, qty {qty}")
        if not self.managed:
            return
        target_id = next(
            (
                o.client_order_id
                for o in self.cache.orders(strategy_id=self.id)
                if target is not None
                and o.ts_init == entry.ts_init
                and o.order_type.name == "LIMIT"
                and o.is_reduce_only
            ),
            None,
        )
        self.ticket = Ticket(
            entry_id=entry.client_order_id,
            stop_id=protect.client_order_id,
            target_id=target_id,
            side=side,
            qty=qty,
            at=at,
            reach=reach,
            placed=self.counts["decisions"],
            mid=mid if cfg.target == "half_mid_trail" else None,
        )
        if self.cache.position(self._position_of(self.ticket)) is not None:
            self._filled(self.ticket)

    def on_stop(self) -> None:
        self.log.info(f"zma counts {self.counts}")
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        for frame in self.frames.values():
            frame.record.clear()
            frame.scores.clear()
            frame.tails.clear()
            frame.reading, frame.called_at, frame.span, frame.log_span = None, 0.0, 0.0, 0.0
            frame.p = 0.0
        self.live = False
        self.ticket = None
        self.trailing.forget()
        self.armed, self.armed_at, self.prev_joined = 0, 0, None
        self._at = (self.config.threshold, self.config.threshold)
        self._p = 0.0
        self.warmed = dict.fromkeys(self.warmed, 0)
        self.late = 0
        self.standing = 0
        self.counts = dict.fromkeys(COUNTS, 0)
        self.trace.clear()
