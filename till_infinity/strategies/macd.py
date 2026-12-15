"""Enter when the MACD line crosses its **signal line**; ATR stop at the venue.

Not the zero line - that test is `ema_cross` exactly, since MACD is EMA(12) -
EMA(26). Loses on real daily bars, and its shuffled twin loses as much, so the
exit is the problem rather than the entry. See `research/docs/indicator-rules.md`.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators import ExponentialMovingAverage
from nautilus_trader.indicators.trend import MovingAverageConvergenceDivergence
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ._activity import Activity
from ._cross import crossed, sign
from ._exit import Trailing, advance, held_side, submit_protected
from ._record import decision, guarded, refusal
from ._sizing import quantity_for


class MACDConfig(StrategyConfig, frozen=True):
    """Every parameter as a typed field.

    `instrument_id` and `bar_type` carry no default on purpose: `unfed()` can
    only report a rule it cannot feed for a field that has none.
    """

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    fast_period: int = 12
    slow_period: int = 26
    signal_period: int = 9
    atr_len: int = 14
    #: The chosen stop, in mean true range. See the module docstring: there is
    #: no level behind a crossover to put it behind.
    stop_atr: Decimal = Decimal("1.5")
    trail_atr: Decimal = Decimal("1.0")
    #: Favourable move, in ATR, before the trail may come inside the declared stop.
    #: At 1.0 with a 1.0 trail the first tightening lands at breakeven.
    arm_atr: Decimal = Decimal("1.0")
    #: Decline rather than tighten beyond this.
    max_stop_atr: Decimal = Decimal("3.0")

    #: Require the MACD to be on the trade's own side of zero. Without it
    #: **65.8% of longs fire while MACD is still below zero** - buying
    #: acceleration against a negative 12/26 spread, which is not the bet the
    #: name implies. Off by default: it nearly triples edge over the shuffled
    #: twin and the rule still loses. See `research/docs/indicator-rules.md`.
    require_zero_side: bool = False

    #: This rule's share of the account, from `node/promotion.Allocation.of`.
    #: **Sizing reads this and not the balance.**
    allocation: float = 1.0
    #: Fraction of the allocation to risk per trade, against the stop. 0 would mean the
    #: flat `trade_size`, which the node sets to one unit of anything ($1 of EURUSD,
    #: $44,000 of R_75), so the default is the same 0.5% as `bands` and `zones`.
    risk: float = 0.005

    #: Activity floors, each a multiple of that reading's own trailing median.
    #: **Either one admits a bar**, so turning both on is a union and not an
    #: intersection. 0.0 is off, which is the default and changes nothing.
    #: What `volume` counts is the venue's business; see `_activity`.
    vol_ratio: float = 0.0
    volume_ratio: float = 0.0
    activity_span: int = 100


class MACD(Strategy):
    """Cross above the signal line to go long, below it to go short."""

    def __init__(self, config: MACDConfig) -> None:
        super().__init__(config)
        # Third argument is a `MovingAverageType`, not a signal period: pass
        # one there and the indicator never initialises. It carries no signal
        # line of its own - `value` is the difference of the two means.
        self.macd = MovingAverageConvergenceDivergence(
            config.fast_period,
            config.slow_period,
        )
        # An EMA of the MACD value, so it is fed from `on_bar`. Registering
        # it for bars would feed it price instead.
        self.signal = ExponentialMovingAverage(config.signal_period)
        self.atr = AverageTrueRange(config.atr_len)
        self.instrument = None
        #: The previous bar's side of the signal line, so a crossover is a
        #: change and not a level. `None` until the first initialised bar.
        self._was: int | None = None
        #: The side held, so an exit does not need the portfolio's view of a
        #: position that may not have filled yet.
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
        self.register_indicator_for_bars(self.config.bar_type, self.macd)
        self.register_indicator_for_bars(self.config.bar_type, self.atr)
        self.subscribe_bars(self.config.bar_type)
        self.log.info(
            f"macd {self.config.fast_period}/{self.config.slow_period}/"
            f"{self.config.signal_period} on {self.config.instrument_id}"
        )

    @guarded
    def on_bar(self, bar: Bar) -> None:
        if not (self.macd.initialized and self.atr.initialized):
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
        self.signal.update_raw(float(self.macd.value))
        if not self.signal.initialized:
            return
        reading = float(self.macd.value)
        now = sign(reading - float(self.signal.value))
        was, self._was = self._was, now
        side = crossed(was, now)
        if side and self.config.require_zero_side and sign(reading) not in (side, 0):
            refusal(self, rule="macd", why="wrong_side_of_zero", side=side, macd=reading)
            return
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
            refusal(self, rule="macd", why="no_range", side=side)
            return
        if not self.activity.admits():
            refusal(self, rule="macd", why="too_quiet", side=side)
            return
        distance = float(self.config.stop_atr) * atr
        if float(self.config.stop_atr) > float(self.config.max_stop_atr):
            refusal(
                self,
                rule="macd",
                why="stop_too_wide",
                side=side,
                atr_multiple=float(self.config.stop_atr),
                limit=float(self.config.max_stop_atr),
            )
            return
        close = float(bar.close)
        stop = close - distance if side > 0 else close + distance
        qty = quantity_for(self, distance)
        if qty is None:
            refusal(self, rule="macd", why="unsized", side=side, stop=distance)
            return
        tags = decision(
            self,
            rule="macd",
            side=side,
            stop_distance=distance,
            stop_vol=float(self.config.stop_atr),
            why="crossover",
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
        self.log.info(
            f"macd {side:+d} at {close:.5f}, stop {stop:.5f} ({self.config.stop_atr} ATR)"
        )

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)

    def on_reset(self) -> None:
        self.activity.reset()
        self.macd.reset()
        self.signal.reset()
        self.atr.reset()
        self._was = None
        self._side = 0
