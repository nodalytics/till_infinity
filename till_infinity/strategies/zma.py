"""Z-momentum with attention: band z and regression slope, combined across timeframes.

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
from nautilus_trader.indicators.trend import LinearRegression
from nautilus_trader.indicators.volatility import AverageTrueRange, BollingerBands
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, PositionSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts.timeframes import SECONDS, seconds_of
from till_infinity.indicators.channel import HighRegression, LowRegression

from ._exit import submit_protected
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
MOMENTUM = ("channel", "close", "off")
EXPANSION = ("log", "damp")
COMBINE = ("fade", "follow")
ATTENTION = ("score", "equal")

#: Relative band width below which a band is flat.
FLAT = 1e-9

#: Decisions kept in `Zma.trace`: 52 days of 15-minute bars.
TRACE = 5_000

COUNTS: tuple[str, ...] = ("bars", "cold", "decisions", "signals", "entries", "exits", "unsized")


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
    slope_bars: int = 20
    #: `wicks` reads the upside stretch off the high and the downside off the
    #: low; `close` reads both off the close.
    stretch: str = "wicks"
    #: `channel` is the mean of the high and low slopes, `close` the close
    #: slope, `off` removes the slope term.
    momentum: str = "channel"
    #: `damp` discounts the slope term by `exp(-widening)`; `log` records it only.
    expansion: str = "log"
    #: `fade` a stretch whose slope turns back; `follow` one whose slope agrees.
    combine: str = "fade"
    #: Slope, in bar ranges per bar, at which `tanh` gives 0.76 of full weight.
    slope_unit: float = 0.1
    #: `score` weights frames by their track record; `equal` is 1/n throughout.
    attention: str = "score"
    #: Softmax temperature on a Spearman correlation, which lies in [-1, 1].
    temperature: float = 0.25
    #: Calendar days of settled bars each frame's score is taken over, the same
    #: span on every clock: about 2,880 rows at 15m, 720 at 1h and 180 at 4h.
    score_days: float = 30.0
    #: Rows every frame needs before any weight leaves 1/n. The 4h frame is the
    #: last to reach it, after 20 closes or 3-5 days; a Spearman over 20 rows
    #: has a standard error near 0.23, about one `temperature`.
    min_scored: int = 20
    #: One weight vector for z and slope, or each scored on its own part.
    shared_weights: bool = True
    #: Net strength, in sigmas, at which a side is signalled.
    threshold: float = 2.0
    atr_bars: int = 14
    #: ATR units from the entry to the stop the venue holds.
    stop_vol: float = 3.0
    risk: float = 0.005
    trade_size: Decimal = Decimal(0)
    #: Close when the net reading turns against the position, not only on the stop.
    exit_on_turn: bool = True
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


@dataclass(frozen=True, slots=True)
class Reading:
    """z in sigmas of the frame's HLC3 band; slopes in the last closed bar's ranges per bar."""

    z_close: float
    z_high: float
    z_low: float
    slope_close: float
    slope_high: float
    slope_low: float

    def mirrored(self) -> Reading:
        """The same reading on the negated chart, high and low swapped."""
        return Reading(
            z_close=-self.z_close,
            z_high=-self.z_low,
            z_low=-self.z_high,
            slope_close=-self.slope_close,
            slope_high=-self.slope_low,
            slope_low=-self.slope_high,
        )

    @property
    def expansion(self) -> float:
        """High slope minus low slope: positive is a widening channel."""
        return self.slope_high - self.slope_low


Z_FIELDS = ("z_close", "z_high", "z_low")
SLOPE_FIELDS = ("slope_close", "slope_high", "slope_low")


def combined(
    readings: list[Reading], z_weights: list[float], slope_weights: list[float]
) -> Reading:
    """`sum(w * z)` and `sum(w * slope)` field by field."""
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
    """Signed slope in bar ranges per bar, 0.0 when the term is off."""
    if config.momentum == "off":
        return 0.0
    if config.momentum == "channel":
        return (reading.slope_high + reading.slope_low) / 2.0
    return reading.slope_close


def strength(reading: Reading, config: ZmaConfig) -> float:
    """How strongly this reading asks for a long, >= 0. The short is the mirror's."""
    away = stretch(reading, config)
    leaning = max(-away, 0.0) if config.combine == "fade" else max(away, 0.0)
    if config.momentum == "off":
        return leaning
    turn = math.tanh(momentum(reading, config) / config.slope_unit)
    if config.expansion == "damp":
        turn *= math.exp(-max(reading.expansion, 0.0))
    return leaning * (1.0 + turn)


def net(reading: Reading, config: ZmaConfig) -> float:
    """Long strength minus short strength, one code path for both sides."""
    return strength(reading, config) - strength(reading.mirrored(), config)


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


def band_z(x: float, middle: float, upper: float, k: float) -> float:
    """`(x - middle) / sd` with `sd = (upper - middle) / k`; 0.0 on a band with no width.

    A width under `FLAT` of the price is float residue from a window of equal
    prices, and dividing by it reads 1e11 sigmas.
    """
    sd = (upper - middle) / k if k > 0.0 else 0.0
    return (x - middle) / sd if sd > FLAT * abs(middle) else 0.0


def signal(value: float, threshold: float) -> int:
    if value >= threshold:
        return 1
    if value <= -threshold:
        return -1
    return 0


@dataclass(slots=True)
class Frame:
    """One timeframe's indicators and the track record its weight reads."""

    interval: str
    bar_type: BarType
    bands: BollingerBands
    close_fit: LinearRegression
    high_fit: HighRegression
    low_fit: LowRegression
    #: `(net, oriented stretch, momentum, next move, ts_event)` per settled
    #: closed bar, the settling bar's stamp last; `_fold` keeps `score_days` of it.
    record: deque[tuple[float, float, float, float, int]]
    reading: Reading | None = None
    called_at: float = 0.0
    #: The last closed bar's `high - low`, held across a zero-range bar.
    span: float = 0.0
    scores: dict[int, float] = field(default_factory=dict)

    @property
    def indicators(self) -> tuple:
        return (self.bands, self.close_fit, self.high_fit, self.low_fit)

    @property
    def warm(self) -> bool:
        return self.span > 0.0 and all(i.initialized for i in self.indicators)

    def read(self, high: float, low: float, close: float) -> Reading:
        """This closed bar against the bands and fits that have just folded it."""
        middle, upper, k = self.bands.middle, self.bands.upper, self.bands.k
        unit = self.span
        return Reading(
            z_close=band_z(close, middle, upper, k),
            z_high=band_z(high, middle, upper, k),
            z_low=band_z(low, middle, upper, k),
            slope_close=self.close_fit.slope / unit,
            slope_high=self.high_fit.slope / unit,
            slope_low=self.low_fit.slope / unit,
        )

    def score(self, part: int) -> float:
        """Spearman of `record[part]` against the next closed bar's move, cached per append."""
        if part not in self.scores:
            n = len(self.record)
            xs = np.fromiter((row[part] for row in self.record), float, n)
            moves = np.fromiter((row[3] for row in self.record), float, n)
            self.scores[part] = spearman(xs, moves)
        return self.scores[part]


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
    """Fade (or follow) the attention-combined stretch, confirmed by the combined slope."""

    def __init__(self, config: ZmaConfig) -> None:
        super().__init__(config)
        for name, value, known in (
            ("stretch", config.stretch, STRETCH),
            ("momentum", config.momentum, MOMENTUM),
            ("expansion", config.expansion, EXPANSION),
            ("combine", config.combine, COMBINE),
            ("attention", config.attention, ATTENTION),
        ):
            if value not in known:
                raise ValueError(f"{name}={value!r}. Known: {', '.join(known)}.")
        if config.slope_unit <= 0.0 or config.threshold <= 0.0:
            raise ValueError("slope_unit and threshold must be positive")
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
                close_fit=LinearRegression(config.slope_bars),
                high_fit=HighRegression(config.slope_bars),
                low_fit=LowRegression(config.slope_bars),
                record=deque(),
            )
        if not self.frames:
            raise ValueError(
                f"no timeframe in {config.timeframes} is at or above {config.bar_type}"
            )
        self.instrument = None
        self.live = False
        self.warmed: dict[str, int] = dict.fromkeys((f.interval for f in self.frames.values()), 0)
        self.late = 0
        self.standing = 0
        self.counts: dict[str, int] = dict.fromkeys(COUNTS, 0)
        #: `(ts_event, net, z weights, slope weights)` per decision.
        self.trace: deque[tuple[int, float, dict[str, float], dict[str, float]]] = deque(
            maxlen=TRACE
        )

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        for frame in self.frames.values():
            for indicator in frame.indicators:
                self.register_indicator_for_bars(frame.bar_type, indicator)
        if self.config.warm:
            self._warm()
        else:
            self._go_live("warm pass off")

    def warm_seconds(self) -> float:
        """History each frame needs: its bands or fits, one reading, then `score_days`."""
        need = max(self.config.z_bars, self.config.slope_bars) + 2
        slowest = max(seconds_of(f.bar_type) for f in self.frames.values())
        return self.config.score_days * 86_400.0 + need * slowest * WEEK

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
        if not frame.warm:
            return
        if frame.reading is not None:
            past = frame.reading
            away = stretch(past, self.config)
            oriented = -away if self.config.combine == "fade" else away
            now = int(bar.ts_event)
            frame.record.append(
                (
                    net(past, self.config),
                    oriented,
                    momentum(past, self.config),
                    close - frame.called_at,
                    now,
                )
            )
            oldest = now - int(self.config.score_days * 86_400e9)
            while frame.record[0][4] <= oldest:
                frame.record.popleft()
            frame.scores.clear()
        frame.reading = frame.read(high, low, close)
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

    def _decide(self, bar: Bar, ready: list[Frame]) -> None:
        self.counts["decisions"] += 1
        z_w, slope_w = self.attention(ready)
        joined = combined([f.reading for f in ready], z_w, slope_w)
        value = net(joined, self.config)
        z_by = {f.interval: w for f, w in zip(ready, z_w, strict=True)}
        slope_by = {f.interval: w for f, w in zip(ready, slope_w, strict=True)}
        self.trace.append((int(bar.ts_event), value, z_by, slope_by))
        self.log.info(f"zma net {value:+.3f} {self._describe(ready, z_w, slope_w, joined)}")
        wanted = signal(value, self.config.threshold)

        held = self._held_side()
        if held and self.config.exit_on_turn and value * held < 0.0:
            self.counts["exits"] += 1
            self.log.info(f"zma closing {held:+d}: net {value:+.3f} turned against it")
            self.close_all_positions(self.config.instrument_id)
            held = 0
        if wanted == self.standing:
            return
        self.standing = wanted
        if wanted == 0:
            return
        self.counts["signals"] += 1
        if held:
            return
        self._enter(wanted, float(bar.close), value, z_by)

    def _describe(
        self, ready: list[Frame], z_w: list[float], slope_w: list[float], joined: Reading
    ) -> str:
        parts = []
        for frame, wz, ws in zip(ready, z_w, slope_w, strict=True):
            r = frame.reading
            parts.append(
                f"{frame.interval} wz={wz:.3f} ws={ws:.3f} "
                f"z={r.z_close:+.2f}/{r.z_high:+.2f}/{r.z_low:+.2f} "
                f"slope={r.slope_close:+.3f}/{r.slope_high:+.3f}/{r.slope_low:+.3f}"
            )
        values = " ".join(f"{f.name}={getattr(joined, f.name):+.3f}" for f in fields(joined))
        return f"[{values} widening={joined.expansion:+.3f}] " + "; ".join(parts)

    def _held_side(self) -> int:
        for position in self.cache.positions_open(
            instrument_id=self.config.instrument_id, strategy_id=self.id
        ):
            return 1 if position.side == PositionSide.LONG else -1
        return 0

    def _enter(self, side: int, price: float, value: float, z_by: dict[str, float]) -> None:
        reach = self.config.stop_vol * float(self.atr.value)
        qty = quantity_for(self, reach) if reach > 0.0 else None
        if qty is None:
            self.counts["unsized"] += 1
            refusal(self, rule="zma", why="unsized", side=side, stop=reach)
            return
        self.counts["entries"] += 1
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=decision(
                self,
                rule="zma",
                side=side,
                stop_distance=reach,
                stop_vol=float(self.config.stop_vol),
                mode=self.config.combine,
                price=price,
                net=value,
                **{f"w_{k}": v for k, v in z_by.items()},
            ),
        )
        stop = price - side * reach
        submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        self.log.info(f"zma {side:+d} at {price}, stop {stop:.5f}, qty {qty}")

    def on_stop(self) -> None:
        self.log.info(f"zma counts {self.counts}")
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        for frame in self.frames.values():
            frame.record.clear()
            frame.scores.clear()
            frame.reading, frame.called_at, frame.span = None, 0.0, 0.0
        self.live = False
        self.warmed = dict.fromkeys(self.warmed, 0)
        self.late = 0
        self.standing = 0
        self.counts = dict.fromkeys(COUNTS, 0)
        self.trace.clear()
