"""The zones rule as one Nautilus strategy, to see what the scaffolding was for.

`till_infinity`'s version is `class ZonesEdge(Zones, ManagedExit, EdgeEntry)` -
four-way inheritance over a 1,557-line `Desk`, with two sibling classes that
differ only in how they enter, and a `ManagedExit` that moves the stop itself
off every quote tick across 1,533 lines of `exits.py`.

This is the same rule in the shape of
`research/refs/nautilus_market_making/strategy.py`: a frozen config, one
`Strategy`, read top to bottom.

**The signal is imported, not rewritten.** `BjorgumLevels` nominates the zones
and `side_of` scores the crossing, both from the production package, because
the question here is what the *scaffolding* was for - not whether the alpha
survives being retyped.

**The exit is the whole point.** `order_factory.bracket()` takes
`sl_trigger_price`, `sl_trailing_offset` and `tp_price` and the venue holds all
three. That is the replacement for moving a stop by hand: the broker trails it
whether or not this process is running, whether or not a tick arrived, and
whether or not a `modify_order` was accepted - and that gap is where
`statespace-surprise` lost $2,552.

Not a port. The production rule also does sizing, session awareness,
journalling and refusal accounting, none of which is here, and the point of
writing it this way is to find out which of those actually needs a base class.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce, TrailingOffsetType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts.crossing import side_of
from till_infinity.indicators.levels import BjorgumLevels

from ._sizing import quantity_for


class ZonesConfig(StrategyConfig, frozen=True):
    """Every parameter, as a typed field. The production equivalent is a
    1,814-line `config.py` plus a `Tuning` class that reads the environment."""

    instrument_id: InstrumentId
    bar_type: BarType
    trade_size: Decimal
    mode: str = "touch"
    #: Stop distance and trail, both in ATR of the zone that fired.
    stop_atr: Decimal = Decimal("1.0")
    trail_atr: Decimal = Decimal("1.0")
    target_atr: Decimal = Decimal("2.0")
    left: int = 10
    right: int = 10
    atr_len: int = 14

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0

    #: Fraction of this rule's allocation to risk per trade. **0 means use the
    #: flat `trade_size`**, which is what every port shipped with, so this
    #: changes nothing until a number is set.
    risk: float = 0.0


class Zones(Strategy):
    """Enter when price crosses a Bjorgum zone; let the venue hold the exit."""

    def __init__(self, config: ZonesConfig) -> None:
        super().__init__(config)
        self.levels = BjorgumLevels(left=config.left, right=config.right, atr_len=config.atr_len)
        self.instrument = None
        self._inside: dict[float, bool] = {}

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        # Nautilus feeds the indicator; nothing here calls `update` by hand.
        self.register_indicator_for_bars(self.config.bar_type, self.levels)
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar: Bar) -> None:
        if (
            not self.levels.initialized
            or self.portfolio.is_net_long(self.config.instrument_id)
            or self.portfolio.is_net_short(self.config.instrument_id)
        ):
            return  # one position at a time; the cache is the state

        close = float(bar.close)
        for zone in self.levels.zones:
            was = self._inside.get(zone.at, False)
            now = float(zone.bottom) <= close <= float(zone.top)
            self._inside[zone.at] = now
            side = side_of(zone, self.config.mode, was=was, now=now, close=close, seen=False)
            if side:
                self._enter(side, float(zone.atr), bar)
                return

    def _enter(self, side: int, atr: float, bar: Bar) -> None:
        """One bracket: entry, stop that trails itself, and a target.

        The three legs are contingent by construction - Nautilus cancels the
        survivor when one fills, which is what `manage_contingent_orders` is
        for and what the production desk does by hand.
        """
        price = float(bar.close)
        stop = price - side * float(self.config.stop_atr) * atr
        target = price + side * float(self.config.target_atr) * atr
        qty = quantity_for(self, abs(price - stop))
        if qty is None:
            return
        bracket = self.order_factory.bracket(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            sl_trigger_price=self.instrument.make_price(stop),
            # **The stop trails at the venue.** This one argument is the
            # replacement for exits.py.
            sl_trailing_offset=Decimal(str(float(self.config.trail_atr) * atr)),
            sl_trailing_offset_type=TrailingOffsetType.PRICE,
            tp_price=self.instrument.make_price(target),
            time_in_force=TimeInForce.GTC,
        )
        self.submit_order_list(bracket)
        self.log.info(f"zone {side:+d} at {price}, stop {stop:.5f} trailing {atr:.5f}")

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
