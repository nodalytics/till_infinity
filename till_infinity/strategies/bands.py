"""The bands rule: a moving-average turn, its stop, its size and its orders.

Entry, exits, reason and order management in one file, which is the whole
claim. Production reaches the same decision through `BandsEdge` over `Desk`,
a payload dict and a `decide()` that parses it back.

Sizing lives here as a method rather than in a base class: it is four lines of
arithmetic over `portfolio.equity`, and putting it behind `Desk._sized` is what
made it 62 lines and unavailable to anything that is not a Desk.
"""

from __future__ import annotations

from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.indicators.averages import MovingAverageFactory, MovingAverageType
from nautilus_trader.indicators.volatility import AverageTrueRange
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce, TrailingOffsetType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from ._sizing import quantity_for


class BandsConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    fast_span: int = 20
    slow_span: int = 50
    atr_span: int = 14
    #: "cross" takes the side from fast against slow; "break" from the close
    #: against slow.
    mode: str = "cross"
    #: Volatility units from the entry to the stop.
    stop_vol: float = 3.0
    #: Share of equity risked per trade, against the stop distance.
    risk: float = 0.005
    #: Exit when the pair turns the other way, not only on the stop.
    exit_on_turn: bool = True

    #: This rule's share of the account, from `node/promotion.Allocation.of`:
    #: 0.05 at the small rung, 1.0 at full, 0.0 for a rung that may not trade.
    #: **Sizing reads this and not the balance.** Seventeen rules each sizing
    #: against the full account authorise seventeen times the risk any one of
    #: them thinks it is taking.
    allocation: float = 1.0


class Bands(Strategy):
    def __init__(self, config: BandsConfig) -> None:
        super().__init__(config)
        self.fast = MovingAverageFactory.create(config.fast_span, MovingAverageType.EXPONENTIAL)
        self.slow = MovingAverageFactory.create(config.slow_span, MovingAverageType.EXPONENTIAL)
        self.atr = AverageTrueRange(config.atr_span)
        self.instrument = None
        self.standing = 0

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)
        if self.instrument is None:
            self.log.error(f"no instrument {self.config.instrument_id}")
            self.stop()
            return
        for indicator in (self.fast, self.slow, self.atr):
            self.register_indicator_for_bars(self.config.bar_type, indicator)
        self.subscribe_bars(self.config.bar_type)

    def on_bar(self, bar: Bar) -> None:
        if not (self.fast.initialized and self.slow.initialized and self.atr.initialized):
            return
        side = self.side(
            self.config.mode, float(bar.close), float(self.fast.value), float(self.slow.value)
        )
        if side in (0, self.standing):
            return
        turned_against = self.standing != 0 and side == -self.standing
        self.standing = side
        if turned_against and self.config.exit_on_turn:
            self.close_all_positions(self.config.instrument_id)
        if self.cache.positions_open(instrument_id=self.config.instrument_id):
            return
        self._enter(side, float(bar.close), float(self.atr.value))

    @staticmethod
    def side(mode: str, close: float, fast: float, slow: float) -> int:
        """Which way the pair reads: +1, -1, or 0 for neither.

        Pure, so `tests/test_simple_bands.py` can check the two modes against
        each other without a venue: `break` reads the close against the slow
        band and `cross` reads the bands against each other, and they disagree
        on exactly the bars where price is between them.
        """
        if mode == "break":
            if slow <= 0.0:
                return 0
            return 1 if close > slow else (-1 if close < slow else 0)
        if fast <= 0.0 or slow <= 0.0:
            return 0
        return 1 if fast > slow else (-1 if fast < slow else 0)

    def quantity(self, entry: float, stop_distance: float):
        """Risk this rule's share of equity against the stop.

        **Was five lines of arithmetic here and five more in `impulse`.** Both
        computed `risk * equity / stop_distance`, which is the shared path
        without the tick conversion, the venue's volume grid, or the
        allocation - so both sized against the whole account. Measured before
        switching: identical to within one volume step on 18 of 18
        equity/risk/stop combinations, and never larger, because the shared
        path only rounds down.

        The note that was here is still true and now lives where it applies to
        every rule: a quarter-of-equity notional cap binds on every FX trade
        and not as a limit - at a 21-pip stop on 10,000 of equity at 0.5% risk
        the budget asks for 23,810 units and the cap grants 2,273, 9.5% of it -
        so the stop would decide no size at all. A book-level notional limit
        belongs in `risk/`, and `promotion.Allocation` is where it went.
        """
        del entry  # the budget is a function of the stop, not of the level
        return quantity_for(self, stop_distance)

    def _enter(self, side: int, price: float, atr: float) -> None:
        reach = self.config.stop_vol * atr
        qty = self.quantity(price, reach)
        if qty is None:
            self.log.info(f"no size at {price} with a {reach:.5f} stop")
            return
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
        )
        self.submit_order(entry)
        protect = self.order_factory.trailing_stop_market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.SELL if side > 0 else OrderSide.BUY,
            quantity=qty,
            trailing_offset=Decimal(str(reach)),
            trailing_offset_type=TrailingOffsetType.PRICE,
            trigger_price=self.instrument.make_price(price - side * reach),
            time_in_force=TimeInForce.GTC,
            reduce_only=True,
        )
        self.submit_order(protect)
        self.log.info(f"{self.config.mode} turn {side:+d} at {price}, stop {reach:.5f}, qty {qty}")

    def on_stop(self) -> None:
        self.cancel_all_orders(self.config.instrument_id)
        self.close_all_positions(self.config.instrument_id)
