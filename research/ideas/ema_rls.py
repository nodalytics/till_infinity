"""An EMA crossover that learns online what its own bets are worth.

The stock crossover is **always in the market**, flipping on every crossing. On
EURUSD it pays the spread 27,711 times at 5m and loses 158% over eight years,
and the loss tracks the trade count rather than the market.

Three arms share this one code path, selected by `mode`:

* `raw` - trade every crossing. The control.
* `horizon` - learn `forward return over H bars ~= gain * x` and trade when the
  prediction clears the spread. **Measured and refuted**: at 4h/10-20 it lifted
  the win rate from 0.306 to 0.531 and made the loss four times worse, -8.4% to
  -34.9%, on the same number of positions. Squared error on a fixed-horizon
  return fits the conditional mean, which rewards being right *often*; a
  crossover earns by being right *big*, and flattening whenever the next H bars
  look unpromising banks the small winners and cuts the tail the rule lives on.
* `trade` - learn on **the payoff of the completed trade**, entry to the rule's
  own opposite crossing, measured in R. The tail is then inside the target, so
  least squares no longer optimises against it, and a position is never
  flattened mid-trade: the only decision is whether to take the bet.

## Learning while refusing

A gate that stops trading stops seeing outcomes, and a learner fed only its own
accepted bets is mining a policy it already changed. So the hypothetical
crossover-to-crossover payoff is tracked on **every** crossing, whether or not
the bet was taken, and that is what the learner is fed. This is not lookahead:
the rule is fixed and known, and the payoff is scored only once the exit has
happened. Acting and learning are separate.

## What the gate needs to know

`gain` estimates `E[R | x]`, which is the quantity a bet should be taken on.
Reported alongside it are `P(R > 0)` and the mean winner and loser in R, which
say *which kind* of bet it is - often-and-small, or rare-and-big. Those three
average back to the same expectation, so they are diagnosis, not a second
signal.
"""

from __future__ import annotations

import math

from nautilus_trader.common.enums import LogColor
from nautilus_trader.core.data import Data
from nautilus_trader.indicators.averages import ExponentialMovingAverage
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy, StrategyConfig


class Rls:
    """One scalar gain through the origin, with a forgetting factor."""

    def __init__(self, looking: float) -> None:
        self.looking = looking
        self.xx = 0.0
        self.xy = 0.0
        self.n = 0.0

    def learn(self, x: float, y: float) -> None:
        self.xx = self.xx * self.looking + x * x
        self.xy = self.xy * self.looking + x * y
        self.n = self.n * self.looking + 1.0

    def gain(self, least: float) -> float | None:
        if self.n < least or self.xx <= 0.0:
            return None
        return self.xy / self.xx


class EmaRlsConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    fast_ema_period: int = 10
    slow_ema_period: int = 20
    atr_period: int = 14
    horizon: int = 12
    trade_size: int = 10_000
    looking: float = 0.999
    least_evidence: float = 50.0
    #: Multiples of the round-trip spread a predicted payoff must clear.
    edge_over_cost: float = 1.0
    #: "raw" | "horizon" | "trade"
    mode: str = "trade"


class EmaRls(Strategy):
    def __init__(self, config: EmaRlsConfig) -> None:
        super().__init__(config)
        self.fast = ExponentialMovingAverage(config.fast_ema_period)
        self.slow = ExponentialMovingAverage(config.slow_ema_period)
        self.atr = AverageTrueRange(config.atr_period)
        self.value = Rls(config.looking)
        self.won = Rls(config.looking)
        self.chance = Rls(config.looking)
        self._pending: list[tuple[float, float]] = []
        #: The hypothetical trade in flight: (x, entry log price, atr in log, side).
        self._open: tuple[float, float, float, float] | None = None
        self._side = 0.0
        self.taken = 0
        self.refused = 0
        self._wins: list[float] = []
        self._losses: list[float] = []

    def on_start(self) -> None:
        for ind in (self.fast, self.slow, self.atr):
            self.register_indicator_for_bars(self.config.bar_type, ind)
        self.subscribe_bars(self.config.bar_type)
        self.subscribe_quote_ticks(self.config.instrument_id)

    def _cost(self) -> float:
        quote = self.cache.quote_tick(self.config.instrument_id)
        if quote is None:
            return float("inf")
        bid, ask = float(quote.bid_price), float(quote.ask_price)
        if bid <= 0.0 or ask <= 0.0:
            return float("inf")
        return (ask - bid) / ((ask + bid) / 2.0)

    def on_bar(self, bar: Bar) -> None:
        if not self.indicators_initialized() or bar.is_single_price():
            return
        close = float(bar.close)
        if close <= 0.0 or self.atr.value <= 0.0:
            return
        logged = math.log(close)
        unit = self.atr.value / close
        x = (self.fast.value - self.slow.value) / self.atr.value
        side = 1.0 if x >= 0.0 else -1.0

        if self.config.mode == "horizon":
            self._horizon_arm(x, logged)
            return

        if self._side == 0.0:
            self._side = side
            self._begin(x, logged, unit, side)
            return
        if side == self._side:
            return

        # A crossing: the hypothetical trade just ended, whatever we did.
        self._close_hypothetical(logged)
        self._side = side
        self._begin(x, logged, unit, side)

    def _begin(self, x: float, logged: float, unit: float, side: float) -> None:
        self._open = (x, logged, unit, side)
        if self.config.mode == "raw":
            self.taken += 1
            self._aim(side > 0.0)
            return
        found = self.value.gain(self.config.least_evidence)
        if found is None:
            return
        predicted = found * x
        if unit <= 0.0 or predicted < self.config.edge_over_cost * (self._cost() / unit):
            self.refused += 1
            return
        self.taken += 1
        self._aim(side > 0.0)

    def _close_hypothetical(self, logged: float) -> None:
        """Score the crossover-to-crossover bet in R, taken or not."""
        if self._open is None:
            return
        x, entry, unit, side = self._open
        self._open = None
        if unit <= 0.0:
            return
        r = side * (logged - entry) / unit
        self.value.learn(x, r)
        self.chance.learn(abs(x), 1.0 if r > 0.0 else 0.0)
        self.won.learn(abs(x), abs(r))
        (self._wins if r > 0.0 else self._losses).append(r)

    def _horizon_arm(self, x: float, logged: float) -> None:
        self._pending.append((x, logged))
        if len(self._pending) > self.config.horizon:
            was, then = self._pending.pop(0)
            self.value.learn(was, logged - then)
        found = self.value.gain(self.config.least_evidence)
        if found is None:
            return
        if abs(found * x) < self.config.edge_over_cost * self._cost():
            self.refused += 1
            if not self.portfolio.is_flat(self.config.instrument_id):
                self.close_all_positions(self.config.instrument_id)
            return
        self.taken += 1
        self._aim(found * x > 0.0)

    def _aim(self, long: bool) -> None:
        iid = self.config.instrument_id
        if long and self.portfolio.is_net_long(iid):
            return
        if not long and self.portfolio.is_net_short(iid):
            return
        if not self.portfolio.is_flat(iid):
            self.close_all_positions(iid)
        self._send(OrderSide.BUY if long else OrderSide.SELL)

    def _send(self, side: OrderSide) -> None:
        self.submit_order(
            self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=side,
                quantity=Quantity.from_int(self.config.trade_size),
                time_in_force=TimeInForce.GTC,
            )
        )

    def on_stop(self) -> None:
        found = self.value.gain(self.config.least_evidence)
        hit = self.chance.gain(self.config.least_evidence)
        win = sum(self._wins) / len(self._wins) if self._wins else float("nan")
        loss = sum(self._losses) / len(self._losses) if self._losses else float("nan")
        self.log.info(
            f"mode={self.config.mode} gain={None if found is None else round(found, 4)} "
            f"p={None if hit is None else round(hit, 3)} "
            f"meanR_win={win:.3f} meanR_loss={loss:.3f} "
            f"n_win={len(self._wins)} n_loss={len(self._losses)} "
            f"taken={self.taken} refused={self.refused}",
            LogColor.GREEN,
        )

    def on_data(self, data: Data) -> None:
        pass

    def on_reset(self) -> None:
        for ind in (self.fast, self.slow, self.atr):
            ind.reset()
        self.value = Rls(self.config.looking)
        self.won = Rls(self.config.looking)
        self.chance = Rls(self.config.looking)
        self._pending.clear()
        self._open = None
        self._side = 0.0
        self.taken = self.refused = 0
        self._wins.clear()
        self._losses.clear()
