"""Always in, long or short, on the mean sign of the 7/14/30-day return.

A daily clock, no stop and no target: the exit is the next weight change.
Fractional weights carry 28% less notional than the sign alone for the same
+12.7 bps a basket-day, which is what decides it where financing is charged
every night on both sides - `docs/tsmom.md` holds the arithmetic.
"""

from __future__ import annotations

from collections import deque
from datetime import timedelta
from decimal import Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.averages import MovingAverageType
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, PositionSide
from nautilus_trader.model.events import OrderDenied, OrderRejected, PositionClosed, PositionOpened
from nautilus_trader.model.identifiers import InstrumentId, PositionId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts import costs
from till_infinity.facts.timeframes import seconds_of

from ._booking import refused
from ._record import decision, guarded, refusal
from ._sizing import quantity_for

#: The published lookbacks, in days. Not swept: three numbers the source names.
LOOKBACKS: tuple[int, ...] = (7, 14, 30)

#: Counters `on_stop` prints. A rule that declined every bar and a rule with no
#: feed read identically on twenty-six of thirty-two desks on 2026-11-07.
COUNTS: tuple[str, ...] = ("bars", "cold", "dear", "unquoted", "unsized", "entries", "exits")


class TsmomConfig(StrategyConfig, frozen=True):
    """Time-series momentum on one feed and one clock."""

    instrument_id: InstrumentId
    #: The signal clock. Every lookback is counted in bars of it, so a desk on
    #: another interval is a different rule wearing this name.
    bar_type: BarType
    lookbacks: tuple[int, ...] = LOOKBACKS
    #: Bars of history requested at start-up. Without it the first weight waits
    #: `max(lookbacks)` bars, which on a daily clock is a month of silence.
    warm_bars: int = 90
    atr_bars: int = 14
    #: Volatility units the size is risked against. **Nothing defends it**: the
    #: rule holds until the weight changes, so this is a sizing distance and
    #: not a stop, and `risk` is not the loss one trade can take.
    size_vol: float = 3.0
    risk: float = 0.005
    #: Flat size, read only where `risk` is zero. `_sizing.quantity_for` picks
    #: between them, and the weight is cut off whichever it returns.
    trade_size: Decimal = Decimal(0)
    #: The share of the sizing distance a round trip may cost, as every rule
    #: here reads it. Separate from `max_cost_bps`, which is the gate the edge
    #: was measured against.
    cost_share: float = costs.MAX_SPREAD_RISK_FRACTION
    #: The most a round trip may cost, in basis points: a tenth of the +105 bps
    #: one realised hold earns. Measured quotes are BTCUSD 4.51 and ETHUSD
    #: 6.70, which clear; BNBUSD 19.18, which does not and stays out.
    max_cost_bps: float = 10.5
    allocation: float = 1.0


class Tsmom(Strategy):
    """Hold the mean sign of three trailing returns, and re-size when it moves."""

    def __init__(self, config: TsmomConfig) -> None:
        super().__init__(config)
        if not config.lookbacks or min(config.lookbacks) < 1:
            raise ValueError(f"every lookback must be at least one bar, got {config.lookbacks}")
        if config.size_vol <= 0.0:
            raise ValueError(f"size_vol must be positive, got {config.size_vol}")
        self.atr = AverageTrueRange(config.atr_bars, ma_type=MovingAverageType.WILDER)
        self.instrument = None
        self.closes: deque[float] = deque(maxlen=max(config.lookbacks) + 1)
        self.counts: dict[str, int] = dict.fromkeys(COUNTS, 0)
        self.newest = 0
        self.weight = 0.0
        #: The weight the open position was sized to, and its id. Zero when
        #: flat; the side is re-read off the position rather than trusted here.
        self.carried = 0.0
        self.held: PositionId | None = None
        #: The weight waiting on a confirmed exit. Cleared at the top of every
        #: bar: a signal that outlives its bar is a trade on a reading the
        #: market has already moved past.
        self.wanted: float | None = None

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        self.subscribe_bars(self.config.bar_type)
        # For the cost gate and nothing else. There is deliberately no quote
        # handler: an order moved off a tick is what the Nautilus port deleted.
        self.subscribe_quote_ticks(self.config.instrument_id)
        self._warm()

    def _warm(self) -> None:
        """Ask for history, so the first weight does not wait a month."""
        span = seconds_of(self.config.bar_type)
        if self.config.warm_bars <= 0 or span <= 0.0:
            return
        start = self.clock.utc_now() - timedelta(seconds=span * self.config.warm_bars)

        def done(request: Any) -> None:
            self.log.info(f"{request} warmed {len(self.closes)} closes, weight {self.weight:+.3f}")

        if self.config.bar_type.is_composite():
            self.request_aggregated_bars(
                [self.config.bar_type],
                start,
                limit=self.config.warm_bars,
                callback=done,
                include_external_data=False,
            )
            return
        self.request_bars(self.config.bar_type, start, limit=self.config.warm_bars, callback=done)

    def on_historical_data(self, data: Any) -> None:
        """Fold the warm response and trade none of it."""
        rows = data if isinstance(data, (list, tuple)) else [data]
        for row in rows:
            if isinstance(row, Bar):
                self._fold(row)

    # --------------------------------------------------------------- the signal

    @staticmethod
    def read(closes: list[float], lookbacks: tuple[int, ...] = LOOKBACKS) -> float:
        """The mean of the trailing return signs: one of -1, -1/3, +1/3, +1.

        **Pure, and `docs/tsmom.py` imports this one.** A second copy there
        would be a second rule, and the backtest that measured this would stop
        being a measurement of what trades.
        """
        if len(closes) <= max(lookbacks):
            return 0.0
        now = closes[-1]
        signs = [
            (1.0 if now > closes[-1 - lag] else (-1.0 if now < closes[-1 - lag] else 0.0))
            for lag in lookbacks
        ]
        return sum(signs) / len(signs)

    def _fold(self, bar: Bar) -> bool:
        """One closed bar into the window; False when it is not this rule's.

        A desk is delivered history it never asked for - responses arrive per
        bar type, not per requester - and the same bar arrives as history and
        then live, because the request window ends at `utc_now()`.
        """
        if bar.bar_type != self.config.bar_type or bar.ts_event <= self.newest:
            return False
        self.newest = bar.ts_event
        self.closes.append(float(bar.close))
        self.weight = self.read(list(self.closes), tuple(self.config.lookbacks))
        return True

    @guarded
    def on_bar(self, bar: Bar) -> None:
        """Read the weight, and move the position to it."""
        self.wanted = None
        if not self._fold(bar):
            return
        self.counts["bars"] += 1
        if len(self.closes) <= max(self.config.lookbacks) or not self.atr.initialized:
            self.counts["cold"] += 1
            return
        position = self._open_position()
        current = self._carried(position)
        if current == self.weight:
            return
        if position is None:
            self._enter(self.weight)
            return
        self.wanted = self.weight
        self._exit(position, f"weight {current:+.3f} to {self.weight:+.3f}")

    def _open_position(self) -> Any:
        """The position this rule holds, or None once the cache says it is gone."""
        position = self.cache.position(self.held) if self.held is not None else None
        if position is None or position.is_closed:
            self.held, self.carried = None, 0.0
            return None
        return position

    def _carried(self, position: Any) -> float:
        """The weight the open position stands for, signed by the position itself.

        The magnitude is remembered and the side is read back, so a remembered
        weight cannot contradict the side actually held.
        """
        if position is None:
            return 0.0
        side = 1.0 if position.side == PositionSide.LONG else -1.0
        return side * (abs(self.carried) or 1.0)

    # ---------------------------------------------------------- orders and size

    def _exit(self, position: Any, why: str) -> None:
        """Close the held position by name, which is the only close that reduces.

        An opposite order **opens** on this account, so flattening means naming
        the position; `docs/oms-type.md` carries the eight opens and zero
        closes that cost before the OMS type was declared.
        """
        self.counts["exits"] += 1
        self.close_position(position)
        self.log.info(f"tsmom closing {position.id} on {why}")

    def _enter(self, weight: float) -> None:
        """A market order sized to `weight` of the rule's own risk budget."""
        if weight == 0.0:
            return
        side = 1 if weight > 0 else -1
        distance = self.config.size_vol * float(self.atr.value)
        if distance <= 0.0:
            self.counts["unsized"] += 1
            self.log.info(f"tsmom {side:+d} declined: a dead ATR sizes nothing")
            return
        if why := self._too_dear(distance):
            self.counts["dear"] += 1
            self.log.info(f"tsmom {side:+d} declined: {why}")
            refusal(self, rule="tsmom", why=why, side=side)
            return
        qty = self._scaled(weight, distance)
        if qty is None:
            self.counts["unsized"] += 1
            self.log.info(f"tsmom {side:+d} declined: no size at weight {weight:+.3f}")
            refusal(self, rule="tsmom", why="unsized", side=side, stop=distance)
            return
        if refused(self, self.config.instrument_id, side):
            return
        self.counts["entries"] += 1
        self.carried = weight
        self.submit_order(
            self.order_factory.market(
                instrument_id=self.config.instrument_id,
                order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
                quantity=qty,
                tags=decision(
                    self,
                    rule="tsmom",
                    side=side,
                    stop_distance=0.0,
                    why="momentum",
                    weight=weight,
                ),
            )
        )
        self.log.info(f"tsmom {side:+d} at weight {weight:+.3f}, qty {qty}, no stop and no target")

    def _scaled(self, weight: float, distance: float) -> Any:
        """The full size cut to `|weight|`, or None where nothing is left.

        Cut after sizing rather than by dividing the distance, because
        `quantity_for` ignores the distance entirely in `trade_size` mode and
        the weight would silently vanish there. `|weight| <= 1`, so this only
        ever reduces, which is the rule every scaler on this desk follows.
        """
        full = quantity_for(self, distance)
        if full is None:
            return None
        cut = self.instrument.make_qty(full.as_double() * min(1.0, abs(weight)))
        return cut if cut.as_double() > 0.0 else None

    def _too_dear(self, distance: float) -> str:
        """Why this round trip is refused, or empty where it is not.

        Two gates on one quote: the desk's measured share of the sizing
        distance, and this rule's own limit in basis points - the units the
        edge was measured in, and the gate that keeps BNBUSD's 19.18 bps out.
        """
        quote = self.cache.quote_tick(self.config.instrument_id)
        if quote is None:
            self.counts["unquoted"] += 1
            return "no quote, so the round trip cannot be priced"
        spread = float(quote.ask_price) - float(quote.bid_price)
        mid = (float(quote.ask_price) + float(quote.bid_price)) / 2.0
        if dear := costs.too_expensive(spread, distance, self.config.cost_share):
            return dear
        if mid <= 0.0 or self.config.max_cost_bps <= 0.0:
            return ""
        bps = spread / mid * 1e4
        if bps > self.config.max_cost_bps:
            return f"the round trip is {bps:.2f} bps, limit is {self.config.max_cost_bps:.2f}"
        return ""

    # --------------------------------------------------------------- the events

    def on_position_opened(self, event: PositionOpened) -> None:
        self.held = event.position_id

    def on_position_closed(self, event: PositionClosed) -> None:
        """The exit is confirmed, so the waiting weight may now be entered.

        Entered here and not beside the close: a hand-built exit was refused on
        217 of 302 positions once, and an entry that did not wait for the
        confirmation would have doubled the book on every one of them.
        """
        if event.position_id != self.held:
            return
        self.held, self.carried = None, 0.0
        weight, self.wanted = self.wanted, None
        if weight is not None:
            self._enter(weight)

    def on_order_denied(self, event: OrderDenied) -> None:
        """A refused order opens nothing, so the rule stands down for this bar."""
        self.wanted = None
        self.log.warning(f"tsmom order refused, standing down: {event.reason}")

    def on_order_rejected(self, event: OrderRejected) -> None:
        self.on_order_denied(event)

    def on_stop(self) -> None:
        self.log.info(f"tsmom counts {self.counts}")
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.closes.clear()
        self.counts = dict.fromkeys(COUNTS, 0)
        self.newest = 0
        self.weight = 0.0
        self.carried = 0.0
        self.held = None
        self.wanted = None
