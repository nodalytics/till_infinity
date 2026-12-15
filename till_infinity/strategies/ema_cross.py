"""Enter when a fast exponential mean crosses a slow one; ATR stop at the venue.

`sma_cross` on a different mean, sharing its `_cross.crossed`.

Unmeasured. Not in the default book; see `research/docs/indicator-rules.md`.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import ExponentialMovingAverage
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ..risk.overlap import signalled
from ._activity import Activity
from ._cross import crossed, sign
from ._exit import Trailing, advance, held_side, submit_protected
from ._record import closed, decision, guarded, refusal
from ._sizing import quantity_for
from ._warm import warm


class EMACrossConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field, so the node can fill it."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    fast_period: int = 50
    slow_period: int = 200
    atr_len: int = 14
    stop_atr: Decimal = Decimal("1.5")
    trail_atr: Decimal = Decimal("1.0")
    #: Favourable move, in ATR, before the trail may come inside the declared stop.
    #: At 1.0 with a 1.0 trail the first tightening lands at breakeven.
    arm_atr: Decimal = Decimal("1.0")
    max_stop_atr: Decimal = Decimal("3.0")

    #: This rule's share of the account, from `node/promotion.Allocation.of`.
    #: **Sizing reads this and not the balance.**
    allocation: float = 1.0
    #: Fraction of the allocation to risk per trade, against the stop. 0 would mean the
    #: flat `trade_size`, which the node sets to one unit of anything ($1 of EURUSD,
    #: $44,000 of R_75), so the default is the same 0.5% as `bands` and `zones`.
    risk: float = 0.005
    #: Bars of history the averages and the ATR are warmed from at start, so a restart
    #: does not leave the rule blind for its slow period; three slow periods, so it has settled.
    warm_bars: int = 600

    #: Activity floors, each a multiple of that reading's own trailing median.
    #: **Either one admits a bar**, so turning both on is a union and not an
    #: intersection. 0.0 is off, which is the default and changes nothing.
    #: What `volume` counts is the venue's business; see `_activity`.
    vol_ratio: float = 0.0
    volume_ratio: float = 0.0
    activity_span: int = 100


class EMACross(Strategy):
    """Fast above slow to go long, below to go short, on the cross.

    The same rule as `sma_cross` on a different mean, and it shares
    `_cross.crossed` with it: see that module for why a cross is a change of
    sign and not a comparison.
    """

    def __init__(self, config: EMACrossConfig) -> None:
        super().__init__(config)
        self.fast = ExponentialMovingAverage(config.fast_period)
        self.slow = ExponentialMovingAverage(config.slow_period)
        self.atr = AverageTrueRange(config.atr_len)
        self.instrument = None
        self._was: int | None = None
        self._side = 0
        self.activity = Activity(
            vol_ratio=config.vol_ratio,
            volume_ratio=config.volume_ratio,
            span=config.activity_span,
        )
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        if self.config.fast_period >= self.config.slow_period:
            self.log.error(
                f"fast period {self.config.fast_period} is not below "
                f"slow period {self.config.slow_period}"
            )
            self.stop()
            return
        for indicator in (self.fast, self.slow, self.atr):
            self.register_indicator_for_bars(self.config.bar_type, indicator)
        self.subscribe_bars(self.config.bar_type)
        warm(self, self.config.bar_type, self.config.warm_bars)
        self.log.info(
            f"ema {self.config.fast_period}/{self.config.slow_period} "
            f"on {self.config.instrument_id}"
        )

    def on_position_closed(self, event) -> None:
        position = self.cache.position(event.position_id)
        if position is not None:
            closed(self, position, rule="ema_cross")

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not (self.fast.initialized and self.slow.initialized and self.atr.initialized):
            return
        # Tightened before the bar is used for anything else.
        advance(self, self._trailing, float(bar.close))
        self._side = held_side(self, self.config.instrument_id, self._side)
        # Fed on every bar, not only on signal bars: the medians must
        # describe the market and not the rule's own entries.
        self.activity.observe(
            high=float(bar.high),
            low=float(bar.low),
            close=float(bar.close),
            volume=float(bar.volume),
        )
        now = sign(float(self.fast.value) - float(self.slow.value))
        signalled(self.cache, self.config.instrument_id, now, self.id, self.clock.timestamp_ns())
        was, self._was = self._was, now
        side = crossed(was, now)
        if side:
            self._enter(bar, side)

    def _enter(self, bar: Bar, side: int) -> None:
        """Size, refuse or submit. Nothing reaches the venue before the size."""
        if self._side == side:
            return
        if self._side:
            # The account is hedging: an opposite order opens a second
            # position beside the first, so the first is closed here.
            self.close_all_positions(self.config.instrument_id)
            self._side = 0
        atr = float(self.atr.value)
        if atr <= 0.0:
            refusal(self, rule="ema_cross", why="no_range", side=side)
            return
        if not self.activity.admits():
            refusal(self, rule="ema_cross", why="too_quiet", side=side)
            return
        if float(self.config.stop_atr) > float(self.config.max_stop_atr):
            refusal(
                self,
                rule="ema_cross",
                why="stop_too_wide",
                side=side,
                atr_multiple=float(self.config.stop_atr),
                limit=float(self.config.max_stop_atr),
            )
            return
        distance = float(self.config.stop_atr) * atr
        close = float(bar.close)
        stop = close - distance if side > 0 else close + distance
        qty = quantity_for(self, distance)
        if qty is None:
            refusal(self, rule="ema_cross", why="unsized", side=side, stop=distance)
            return
        tags = decision(
            self,
            rule="ema_cross",
            side=side,
            stop_distance=distance,
            stop_vol=float(self.config.stop_atr),
            why="mean_cross",
            level=float(self.slow.value),
        )
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=tags,
        )
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        if protect is None:
            return
        self._trailing.hold(
            order_id=protect.client_order_id,
            at=stop,
            offset=float(self.config.trail_atr) * atr,
            side=side,
            entry=close,
            arm=float(self.config.arm_atr) * atr,
        )
        self._side = side
        self.log.info(f"ema {side:+d} at {close:.5f}, stop {stop:.5f}")

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.activity.reset()
        self.fast.reset()
        self.slow.reset()
        self.atr.reset()
        self._was = None
        self._side = 0
