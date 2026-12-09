"""The 50/200 EMA stack, raw and learned, scored on the trade's own payoff.

## Why the naked crossover cannot be learned on its own spread

A first attempt gated the bet on `gain * (fast - slow) / atr`. At a crossing
`fast ~= slow`, so that feature is **zero by construction** and the gate never
opened: one position in eight years. The crossover's information is not in the
size of the gap at the moment it closes.

The standard framing says where it is. On a 4-hour chart 200 periods is roughly
33 trading days and 50 is roughly 8, so the stack carries three separate
readings, and all three are non-zero at a crossing:

* **macro bias** - where price sits relative to the 200 EMA.
* **momentum and dynamic support** - where price sits relative to the 50 EMA,
  which an established trend repeatedly pulls back to.
* **alignment** - the *slopes* of both, which is what distinguishes a golden
  cross inside a rising market from one inside a flat one.

## The arms

* `raw` - trade every 50/200 crossing, always in the market. The control.
* `aligned` - take the crossing only when both EMAs slope with it, and stay
  flat otherwise. This is the textbook rule, and it is a filter, not a learner.
* `learned` - the same candidate bets, gated by a multivariate RLS estimate of
  `E[R | features]` with a forgetting factor.

## Scoring the trade, not the next H bars

The target is the payoff of the completed trade in R, entry to the opposite
crossing, so the long tail a trend rule lives on is *inside* the target and
least squares no longer optimises against it. Learning on a fixed-horizon
forward return is what broke the previous attempt: it lifted the win rate from
0.306 to 0.540 and made the loss four times worse, because it banked small
winners and cut the tail.

Every candidate bet is scored whether or not it was taken, so a gate that
refuses still learns and is never mining a policy it already changed.
"""

from __future__ import annotations

import math
from collections import deque

import numpy as np
from nautilus_trader.common.enums import LogColor
from nautilus_trader.core.data import Data
from nautilus_trader.indicators.averages import ExponentialMovingAverage
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy, StrategyConfig

from till_infinity.indicators.bars import Scale
from till_infinity.indicators.trend import Slope


class Rls:
    """Multivariate least squares, recursive, with a forgetting factor."""

    def __init__(self, width: int, looking: float, ridge: float = 1e-8) -> None:
        self.looking = looking
        self.ridge = ridge
        self.xx = np.zeros((width, width))
        self.xy = np.zeros(width)
        self.n = 0.0

    def learn(self, x: np.ndarray, y: float) -> None:
        self.xx = self.xx * self.looking + np.outer(x, x)
        self.xy = self.xy * self.looking + x * y
        self.n = self.n * self.looking + 1.0

    def predict(self, x: np.ndarray, least: float) -> float | None:
        if self.n < least:
            return None
        try:
            beta = np.linalg.solve(self.xx + self.ridge * np.eye(len(self.xy)), self.xy)
        except np.linalg.LinAlgError:
            return None
        got = float(beta @ x)
        return got if math.isfinite(got) else None


class EmaStackConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    fast_ema_period: int = 50
    slow_ema_period: int = 200
    atr_period: int = 14
    #: Bars over which each EMA's slope is measured.
    slope_span: int = 10
    trade_size: int = 10_000
    looking: float = 0.999
    least_evidence: float = 40.0
    #: Multiples of the round-trip spread, in R, a predicted payoff must clear.
    edge_over_cost: float = 1.0
    #: "raw" | "aligned" | "learned" | "curve"
    #: `curve` is `learned` with the fitted-curve readings added to the
    #: features, so the selector sees the shape of the move it is entering.
    #: `coin` keeps aligned candidates at random with probability `keep`,
    #: which is the control every pause rule on this desk has failed: a
    #: selector that only trades less is indistinguishable from a coin that
    #: trades as little.
    mode: str = "learned"
    keep: float = 0.445
    seed: int = 0
    curve_span: int = 40
    curve_degree: int = 2


class EmaStack(Strategy):
    #: Six stack readings, plus five curve readings in `curve` mode.
    WIDTH = 6
    CURVE_WIDTH = 11

    def __init__(self, config: EmaStackConfig) -> None:
        super().__init__(config)
        self.fast = ExponentialMovingAverage(config.fast_ema_period)
        self.slow = ExponentialMovingAverage(config.slow_ema_period)
        self.atr = AverageTrueRange(config.atr_period)
        self.curve = Slope(
            span=config.curve_span, degree=config.curve_degree, axis=Scale.LOG
        )
        width = self.CURVE_WIDTH if config.mode == "curve" else self.WIDTH
        self.value = Rls(width, config.looking)
        self._fast_seen: deque[float] = deque(maxlen=config.slope_span + 1)
        self._slow_seen: deque[float] = deque(maxlen=config.slope_span + 1)
        self._side = 0.0
        self._open: tuple[np.ndarray, float, float, float] | None = None
        self.taken = 0
        self.refused = 0
        self.unaligned = 0
        self._wins: list[float] = []
        self._losses: list[float] = []
        self._coin = np.random.default_rng(config.seed)

    def on_start(self) -> None:
        for ind in (self.fast, self.slow, self.atr, self.curve):
            self.register_indicator_for_bars(self.config.bar_type, ind)
        self.subscribe_bars(self.config.bar_type)
        self.subscribe_quote_ticks(self.config.instrument_id)

    def _curve_readings(self) -> list[float]:
        """Slope, bend, fit quality and the turn, all scale-free.

        `turning` is None when the degree cannot turn or the vertex is too far
        out to mean anything, so it travels with a flag rather than a filled-in
        number: a substituted zero would read as "turning right here".
        """
        fit = self.curve.fitted
        if fit is None:
            return [0.0, 0.0, 0.0, 0.0, 0.0]
        turn = self.curve.turning
        return [
            self.curve.value,
            self.curve.bend,
            fit.r2,
            0.0 if turn is None else max(-50.0, min(50.0, turn)),
            0.0 if turn is None else 1.0,
        ]

    def _cost_in_r(self, unit: float) -> float:
        quote = self.cache.quote_tick(self.config.instrument_id)
        if quote is None or unit <= 0.0:
            return float("inf")
        bid, ask = float(quote.bid_price), float(quote.ask_price)
        if bid <= 0.0 or ask <= 0.0:
            return float("inf")
        return ((ask - bid) / ((ask + bid) / 2.0)) / unit

    def _slopes(self) -> tuple[float, float] | None:
        """Per-bar change in each EMA, in price terms."""
        if len(self._fast_seen) <= self.config.slope_span:
            return None
        span = self.config.slope_span
        return (
            (self._fast_seen[-1] - self._fast_seen[0]) / span,
            (self._slow_seen[-1] - self._slow_seen[0]) / span,
        )

    def on_bar(self, bar: Bar) -> None:
        if not self.indicators_initialized() or bar.is_single_price():
            return
        close = float(bar.close)
        if close <= 0.0 or self.atr.value <= 0.0:
            return
        self._fast_seen.append(self.fast.value)
        self._slow_seen.append(self.slow.value)
        slopes = self._slopes()
        if slopes is None:
            return
        quick, steady = slopes
        atr = self.atr.value
        unit = atr / close
        logged = math.log(close)
        side = 1.0 if self.fast.value >= self.slow.value else -1.0

        # Non-zero at a crossing, unlike the gap itself.
        features = np.array([
            1.0,
            (close - self.slow.value) / atr,   # macro bias
            (close - self.fast.value) / atr,   # pullback to dynamic support
            quick / atr,                       # 50 EMA slope
            steady / atr,                      # 200 EMA slope
            side * (1.0 if quick * side > 0.0 and steady * side > 0.0 else 0.0),
        ])
        if self.config.mode == "curve":
            features = np.concatenate([features, np.array(self._curve_readings())])

        if self._side == 0.0:
            self._side = side
            self._consider(features, logged, unit, side, quick, steady)
            return
        if side == self._side:
            return
        self._settle(logged)
        self._side = side
        self._consider(features, logged, unit, side, quick, steady)

    def _consider(
        self, x: np.ndarray, logged: float, unit: float, side: float,
        quick: float, steady: float,
    ) -> None:
        # Recorded whatever we decide, so a refusal still learns.
        self._open = (x, logged, unit, side)

        if self.config.mode == "raw":
            self.taken += 1
            self._aim(side > 0.0)
            return

        aligned = quick * side > 0.0 and steady * side > 0.0
        if not aligned:
            self.unaligned += 1
            self._flatten()
            return

        if self.config.mode == "aligned":
            self.taken += 1
            self._aim(side > 0.0)
            return

        if self.config.mode == "coin":
            if self._coin.random() > self.config.keep:
                self.refused += 1
                self._flatten()
                return
            self.taken += 1
            self._aim(side > 0.0)
            return


        predicted = self.value.predict(x, self.config.least_evidence)
        if predicted is None:
            self._flatten()
            return
        if predicted < self.config.edge_over_cost * self._cost_in_r(unit):
            self.refused += 1
            self._flatten()
            return
        self.taken += 1
        self._aim(side > 0.0)

    def _settle(self, logged: float) -> None:
        if self._open is None:
            return
        x, entry, unit, side = self._open
        self._open = None
        if unit <= 0.0:
            return
        r = side * (logged - entry) / unit
        self.value.learn(x, r)
        (self._wins if r > 0.0 else self._losses).append(r)

    def _aim(self, long: bool) -> None:
        iid = self.config.instrument_id
        if long and self.portfolio.is_net_long(iid):
            return
        if not long and self.portfolio.is_net_short(iid):
            return
        if not self.portfolio.is_flat(iid):
            self.close_all_positions(iid)
        self.submit_order(
            self.order_factory.market(
                instrument_id=iid,
                order_side=OrderSide.BUY if long else OrderSide.SELL,
                quantity=Quantity.from_int(self.config.trade_size),
                time_in_force=TimeInForce.GTC,
            )
        )

    def _flatten(self) -> None:
        if not self.portfolio.is_flat(self.config.instrument_id):
            self.close_all_positions(self.config.instrument_id)

    def on_stop(self) -> None:
        win = sum(self._wins) / len(self._wins) if self._wins else float("nan")
        loss = sum(self._losses) / len(self._losses) if self._losses else float("nan")
        total = len(self._wins) + len(self._losses)
        self.log.info(
            f"mode={self.config.mode} candidates={total} "
            f"p_win={len(self._wins) / total if total else float('nan'):.3f} "
            f"meanR_win={win:.3f} meanR_loss={loss:.3f} "
            f"taken={self.taken} refused={self.refused} unaligned={self.unaligned}",
            LogColor.GREEN,
        )

    def on_data(self, data: Data) -> None:
        pass

    def on_reset(self) -> None:
        for ind in (self.fast, self.slow, self.atr):
            ind.reset()
        self.curve.reset()
        width = self.CURVE_WIDTH if self.config.mode == "curve" else self.WIDTH
        self.value = Rls(width, self.config.looking)
        self._fast_seen.clear()
        self._slow_seen.clear()
        self._side = 0.0
        self._open = None
        self.taken = self.refused = self.unaligned = 0
        self._wins.clear()
        self._losses.clear()
        self._coin = np.random.default_rng(self.config.seed)
