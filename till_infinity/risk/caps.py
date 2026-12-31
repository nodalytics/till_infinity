"""Refuse an opening order once its venue holds `max_positions` or its instrument `max_per_symbol`.

It sits on the `RiskEngine.execute` endpoint, which every submit reaches - a rule's own, an
exec algorithm's child and an emulated release - so no rule has to remember to ask. A refusal
is the engine's own `OrderDenied`. An order that reduces a position always passes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from nautilus_trader.execution.messages import SubmitOrder, SubmitOrderList
from nautilus_trader.model.enums import OrderSide, OrderType, PositionSide

from ..utils.dust import live

ENDPOINT = "RiskEngine.execute"


@dataclass(frozen=True, slots=True)
class Caps:
    """Per venue: open positions, and open positions on one instrument. Zero is off."""

    max_positions: int = 0
    max_per_symbol: int = 0

    @property
    def on(self) -> bool:
        return self.max_positions > 0 or self.max_per_symbol > 0


@dataclass
class PositionCaps:
    """The gate. `hedging` names the venues where an order opens a ticket of its own."""

    cache: Any
    caps: Caps
    hedging: frozenset[str] = frozenset()
    #: Strategy classes outside the cap, by the name a strategy id starts with: a market
    #: maker's stock is inventory, not a bet, and counting it filled the cap by itself.
    exempt: frozenset[str] = frozenset()
    #: Market orders admitted as opening and not yet filled or closed, so a burst of entries
    #: on one bar cannot all read the same count. A resting limit is not held here.
    _pending: dict[Any, Any] = field(default_factory=dict, init=False)
    _engine: Any = field(default=None, init=False)

    def install(self, msgbus: Any, risk_engine: Any) -> None:
        """Put this in front of the engine's endpoint; the engine still sees every command."""
        msgbus.deregister(ENDPOINT, risk_engine.execute)
        msgbus.register(ENDPOINT, self)
        self._engine = risk_engine

    def __call__(self, command: Any) -> None:
        try:
            why = self.refusal(command)
        except Exception:  # a gate that cannot read the book must not stop the engine
            why = ""
        if why:
            # `_deny_command` is the engine's own path: the order is denied, not left INITIALIZED.
            self._engine._deny_command(command, why)
            return
        self._engine.execute(command)

    def refusal(self, command: Any) -> str:
        """Why this command may not open, or "" to pass it on."""
        if not self.caps.on:
            return ""
        if isinstance(command, SubmitOrder):
            orders = [command.order]
        elif isinstance(command, SubmitOrderList):
            orders = list(command.order_list.orders)
        else:
            return ""
        if _rule(command.strategy_id) in self.exempt:
            return ""
        opening = [o for o in orders if self.opens(o, command.position_id)]
        if not opening:
            return ""
        order = opening[0]
        venue = order.instrument_id.venue
        held = self._held(venue)
        total = len(held)
        same = sum(1 for instrument in held if instrument == order.instrument_id)
        cap = self.caps
        if cap.max_positions and total >= cap.max_positions:
            return f"{total} open on {venue}, TRADING_MAX_POSITIONS is {cap.max_positions}"
        if cap.max_per_symbol and same >= cap.max_per_symbol:
            return (
                f"{same} open on {order.instrument_id}, "
                f"TRADING_MAX_PER_SYMBOL is {cap.max_per_symbol}"
            )
        for o in opening:
            if o.order_type == OrderType.MARKET:
                self._pending[o.client_order_id] = o.instrument_id
        return ""

    def opens(self, order: Any, position_id: Any = None) -> bool:
        return opens(self.cache, order, position_id, self.hedging)

    def _held(self, venue: Any) -> list[Any]:
        """One instrument per open position on the venue, then per admitted market entry."""
        open_ = live(self.cache, self.cache.positions_open(venue=venue))
        found = [p.instrument_id for p in open_ if _rule(p.strategy_id) not in self.exempt]
        for coid, instrument in list(self._pending.items()):
            order = self.cache.order(coid)
            if order is None or order.is_closed or order.filled_qty > 0:
                del self._pending[coid]
            elif instrument.venue == venue:
                found.append(instrument)
        return found


def opens(cache: Any, order: Any, position_id: Any, hedging: frozenset[str]) -> bool:
    """True unless the order only takes size off: against what it closes and no larger. That
    is the named position where the venue hedges, and the instrument's net where it nets,
    since there an excess past the net fills as a position the other way."""
    if order.is_reduce_only:
        return False
    if str(order.instrument_id.venue) in hedging:
        held = cache.position(position_id) if position_id is not None else None
        if held is None or not held.is_open or not _against(order.side, held.side):
            return True
        return float(order.quantity) > float(held.quantity)
    net = sum(p.signed_qty for p in cache.positions_open(instrument_id=order.instrument_id))
    side = 1 if order.side == OrderSide.BUY else -1
    if net * side >= 0:
        return True
    return float(order.quantity) > abs(net)


def _rule(strategy_id: Any) -> str:
    return str(strategy_id).split("-", 1)[0]


def _against(side: OrderSide, held: PositionSide) -> bool:
    return (side == OrderSide.SELL and held == PositionSide.LONG) or (
        side == OrderSide.BUY and held == PositionSide.SHORT
    )


def hedging_venues(exec_engine: Any) -> frozenset[str]:
    """The venues whose execution client declared `OmsType.HEDGING`."""
    from nautilus_trader.model.enums import OmsType

    routes: dict[Any, Any] = getattr(exec_engine, "_routing_map", None) or {}
    return frozenset(str(v) for v, client in routes.items() if client.oms_type == OmsType.HEDGING)
