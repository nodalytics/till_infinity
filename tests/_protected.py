"""A rule reduced to its order management: a market entry, the protected stop, the trail.

The spot and exit tests drive `_exit.submit_protected`, `advance` and `_spot.fit_exits`
through this rather than through a rule with a signal, so what they assert is the
plumbing every bracketed rule shares and not one rule's entry conditions.
"""

from __future__ import annotations

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import PositionChanged, PositionOpened
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.strategies._exit import Trailing, abandon, stand_down, submit_protected
from till_infinity.strategies._record import decision, refusal
from till_infinity.strategies._sizing import quantity_for
from till_infinity.strategies._spot import fit_exits


class ProtectedConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    bar_type: BarType
    #: Volatility units from the entry to the stop.
    stop_vol: float = 3.0
    #: Share of equity risked per trade, against the stop distance.
    risk: float = 0.005
    allocation: float = 1.0


class Protected(Strategy):
    """Enters only when a test calls `_enter`; holds the stop in `_trailing`."""

    def __init__(self, config: ProtectedConfig) -> None:
        super().__init__(config)
        self.instrument = None
        self._trailing = Trailing()

    def on_start(self) -> None:
        self.instrument = self.cache.instrument(self.config.instrument_id)

    def _enter(self, side: int, price: float, atr: float) -> None:
        reach = self.config.stop_vol * atr
        qty = quantity_for(self, reach, price=price)
        if qty is None:
            refusal(self, rule="", why="unsized", side=side, stop=reach)
            return
        entry = self.order_factory.market(
            instrument_id=self.config.instrument_id,
            order_side=OrderSide.BUY if side > 0 else OrderSide.SELL,
            quantity=qty,
            tags=decision(self, rule="", side=side, stop_distance=reach),
        )
        stop = price - side * reach
        protect = submit_protected(self, entry=entry, side=side, qty=qty, stop=stop)
        if protect is None:
            return
        self._trailing.hold(order_id=protect.client_order_id, at=stop, offset=reach, side=side)

    def on_order_rejected(self, event) -> None:
        abandon(self, event)

    def on_order_denied(self, event) -> None:
        abandon(self, event)

    def on_position_opened(self, event: PositionOpened) -> None:
        self._fit(event)

    def on_position_changed(self, event: PositionChanged) -> None:
        self._fit(event)

    def _fit(self, event: PositionOpened | PositionChanged) -> None:
        position = self.cache.position(event.position_id)
        if position is not None and position.is_open:
            fit_exits(self, position)

    def on_stop(self) -> None:
        stand_down(self, self.config.instrument_id)
