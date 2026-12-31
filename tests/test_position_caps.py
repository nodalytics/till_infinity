"""`TRADING_MAX_POSITIONS` and `TRADING_MAX_PER_SYMBOL`, enforced in front of the risk engine.

Both were read only by `Guard.allows`, which nothing on the live path called, so production's
caps refused nothing. These drive a real `RiskEngine` through the bus endpoint a strategy's
`submit_order` uses, and read the outcome off what reaches execution or comes back denied.
"""

from __future__ import annotations

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import SubmitOrder, SubmitOrderList
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.events import OrderDenied
from nautilus_trader.model.identifiers import PositionId, StrategyId, TraderId, Venue
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.risk.engine import RiskEngine
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.trading.strategy import Strategy

from till_infinity.node import live
from till_infinity.risk.caps import Caps, PositionCaps

TRADER = TraderId("TESTER-001")
STRATEGY = StrategyId("S-001")
SIM, OTHER = Venue("SIM"), Venue("OTHER")


class Desk:
    """A bus, a cache and a real risk engine, with execution replaced by two lists."""

    def __init__(
        self,
        caps: Caps,
        hedging: frozenset[str] = frozenset(),
        exempt: frozenset[str] = frozenset(),
    ) -> None:
        self.clock = TestClock()
        self.msgbus = MessageBus(trader_id=TRADER, clock=self.clock)
        self.cache = Cache(database=None)
        self.portfolio = Portfolio(msgbus=self.msgbus, cache=self.cache, clock=self.clock)
        self.risk = RiskEngine(
            portfolio=self.portfolio, msgbus=self.msgbus, cache=self.cache, clock=self.clock
        )
        self.risk.start()
        self.sent: list = []
        self.denied: list[OrderDenied] = []
        self.msgbus.register("ExecEngine.execute", self.sent.append)
        self.msgbus.register(
            "ExecEngine.process",
            lambda e: self.denied.append(e) if isinstance(e, OrderDenied) else None,
        )
        self.factory = OrderFactory(trader_id=TRADER, strategy_id=STRATEGY, clock=self.clock)
        self.instruments = {}
        for venue in (SIM, OTHER):
            for pair in ("AUD/USD", "EUR/USD", "GBP/USD", "USD/JPY"):
                inst = TestInstrumentProvider.default_fx_ccy(pair, venue)
                self.cache.add_instrument(inst)
                self.instruments[(pair, venue)] = inst
        self.gate = PositionCaps(self.cache, caps, hedging, exempt=exempt)
        self.gate.install(self.msgbus, self.risk)
        self._held = 0

    def hold(self, pair: str, venue: Venue = SIM, side: OrderSide = OrderSide.BUY) -> Position:
        """An open position, as a fill would have left it in the cache."""
        inst = self.instruments[(pair, venue)]
        order = self.factory.market(inst.id, side, Quantity.from_int(1000))
        self._held += 1
        fill = TestEventStubs.order_filled(
            order,
            inst,
            position_id=PositionId(f"P-{self._held}"),
            last_px=Price.from_str("1.00000" if "JPY" not in pair else "100.000"),
        )
        position = Position(inst, fill)
        self.cache.add_position(position, OmsType.HEDGING)
        return position

    def submit(
        self,
        pair: str,
        venue: Venue = SIM,
        side: OrderSide = OrderSide.BUY,
        position_id: PositionId | None = None,
        reduce_only: bool = False,
        qty: int = 1000,
    ):
        inst = self.instruments[(pair, venue)]
        order = self.factory.market(inst.id, side, Quantity.from_int(qty), reduce_only=reduce_only)
        self.cache.add_order(order, position_id)
        self.msgbus.send(
            "RiskEngine.execute",
            SubmitOrder(
                trader_id=TRADER,
                strategy_id=STRATEGY,
                order=order,
                command_id=UUID4(),
                ts_init=0,
                position_id=position_id,
            ),
        )
        return order

    def passed(self, order) -> bool:
        return any(getattr(c, "order", None) is order for c in self.sent)

    def refused(self, order) -> str:
        return next(
            (d.reason for d in self.denied if d.client_order_id == order.client_order_id), ""
        )


def test_an_entry_beyond_max_positions_is_denied_and_one_under_it_passes():
    """The production cap. With four of five held the fifth entry is the control that the gate
    admits; with five held the sixth is denied by the engine, not left waiting."""
    desk = Desk(Caps(max_positions=5))
    for pair in ("AUD/USD", "EUR/USD", "GBP/USD", "USD/JPY"):
        desk.hold(pair)
    under = desk.submit("AUD/USD")
    assert desk.passed(under), desk.refused(under)
    desk.hold("AUD/USD")

    over = desk.submit("EUR/USD")
    assert not desk.passed(over)
    assert "TRADING_MAX_POSITIONS is 5" in desk.refused(over)


def test_a_reducing_order_passes_at_the_cap():
    """A cap that refused a close would hold a position the desk wants out of. Reduce-only, a
    close aimed at the held position, and the protective stop all pass with the venue full."""
    desk = Desk(Caps(max_positions=1, max_per_symbol=1), hedging=frozenset({"SIM"}))
    held = desk.hold("AUD/USD")
    flat = desk.submit("AUD/USD", side=OrderSide.SELL, position_id=held.id, reduce_only=True)
    aimed = desk.submit("AUD/USD", side=OrderSide.SELL, position_id=held.id)
    assert desk.passed(flat), desk.refused(flat)
    assert desk.passed(aimed), desk.refused(aimed)

    adding = desk.submit("AUD/USD", side=OrderSide.BUY, position_id=held.id)
    assert not desk.passed(adding), "the same position id on the same side adds, and is capped"

    # With no position named, on a hedging venue, only the flag says it reduces.
    unnamed = desk.submit("AUD/USD", side=OrderSide.SELL, reduce_only=True)
    assert desk.passed(unnamed), desk.refused(unnamed)


def test_positions_on_another_venue_do_not_count():
    """Caps are per venue: a full OTHER must not stop SIM opening, nor SIM's book stop OTHER."""
    desk = Desk(Caps(max_positions=2))
    desk.hold("AUD/USD", OTHER)
    desk.hold("EUR/USD", OTHER)
    here = desk.submit("AUD/USD", SIM)
    assert desk.passed(here), desk.refused(here)

    there = desk.submit("GBP/USD", OTHER)
    assert "2 open on OTHER" in desk.refused(there)


def test_max_per_symbol_refuses_only_the_crowded_instrument():
    """A second position on AUD/USD is refused at a cap of one; EUR/USD is the control."""
    desk = Desk(Caps(max_per_symbol=1))
    desk.hold("AUD/USD")
    crowded = desk.submit("AUD/USD")
    elsewhere = desk.submit("EUR/USD")
    assert "TRADING_MAX_PER_SYMBOL is 1" in desk.refused(crowded)
    assert desk.passed(elsewhere), desk.refused(elsewhere)


def test_entries_on_the_same_bar_cannot_all_read_the_same_count():
    """Several rules close the same bar together; before any fills, each would see the venue
    one short of the cap. The first unfilled market entry takes the last slot."""
    desk = Desk(Caps(max_positions=2))
    desk.hold("AUD/USD")
    first = desk.submit("EUR/USD")
    second = desk.submit("GBP/USD")
    assert desk.passed(first), desk.refused(first)
    assert "2 open on SIM" in desk.refused(second)


def test_an_opposite_order_reduces_on_a_netting_venue_and_opens_on_a_hedging_one():
    """A SELL against a net long takes it off where the venue nets, which is how the engine's
    own REDUCING reads it; where the venue hedges, the same order opens its own ticket."""
    netting = Desk(Caps(max_positions=1))
    netting.hold("AUD/USD")
    closing = netting.submit("AUD/USD", side=OrderSide.SELL)
    assert netting.passed(closing), netting.refused(closing)

    hedging = Desk(Caps(max_positions=1), hedging=frozenset({"SIM"}))
    hedging.hold("AUD/USD")
    ticket = hedging.submit("AUD/USD", side=OrderSide.SELL)
    assert "TRADING_MAX_POSITIONS is 1" in hedging.refused(ticket)


def test_an_opposite_order_larger_than_the_net_opens_the_excess():
    """A SELL of 3,000 against a net long of 1,000 leaves a short of 2,000 where the venue
    nets, so it is an opening order at the cap; the 1,000 that only closes is the control."""
    desk = Desk(Caps(max_positions=1))
    desk.hold("AUD/USD")
    flip = desk.submit("AUD/USD", side=OrderSide.SELL, qty=3000)
    assert "TRADING_MAX_POSITIONS is 1" in desk.refused(flip)
    assert desk.passed(desk.submit("AUD/USD", side=OrderSide.SELL))


def test_a_bracket_is_denied_whole_when_its_entry_would_open():
    """`submit_order_list` is how bracketed rules enter; its legs must not reach the venue
    without the entry."""
    desk = Desk(Caps(max_positions=1))
    desk.hold("AUD/USD")
    inst = desk.instruments[("EUR/USD", SIM)]
    bracket = desk.factory.bracket(
        inst.id,
        OrderSide.BUY,
        Quantity.from_int(1000),
        sl_trigger_price=Price.from_str("0.99000"),
        tp_price=Price.from_str("1.01000"),
    )
    for order in bracket.orders:
        desk.cache.add_order(order)
    desk.msgbus.send(
        "RiskEngine.execute",
        SubmitOrderList(
            trader_id=TRADER,
            strategy_id=STRATEGY,
            order_list=bracket,
            command_id=UUID4(),
            ts_init=0,
        ),
    )
    assert not desk.sent
    assert {d.client_order_id for d in desk.denied} == {o.client_order_id for o in bracket.orders}


def test_a_strategy_s_own_submit_order_reaches_the_gate():
    """The seam is the bus endpoint, not a helper a rule must call: an NFI rule submitting
    straight from `Strategy.submit_order` is capped like any other."""
    desk = Desk(Caps(max_positions=1))
    desk.hold("AUD/USD")
    strategy = Strategy()
    strategy.register(
        trader_id=TRADER,
        portfolio=desk.portfolio,
        msgbus=desk.msgbus,
        cache=desk.cache,
        clock=desk.clock,
    )
    inst = desk.instruments[("EUR/USD", SIM)]
    order = strategy.order_factory.market(inst.id, OrderSide.BUY, Quantity.from_int(1000))
    strategy.submit_order(order)
    assert "TRADING_MAX_POSITIONS is 1" in desk.refused(order)


def test_caps_left_unset_refuse_nothing():
    """Unset is off: `Settings`' defaults of four and one were never chosen by a deployment."""
    desk = Desk(Caps())
    for pair in ("AUD/USD", "EUR/USD", "GBP/USD", "USD/JPY"):
        desk.hold(pair)
    order = desk.submit("AUD/USD")
    assert desk.passed(order)


def test_set_but_unenforced_settings_are_named_at_start():
    """A setting only `Guard.allows` reads is warned about when set; an empty one and an
    enforced cap are the controls that it does not warn about everything."""
    said: list[str] = []
    env = {"TRADING_QUIET_HOURS": "20,21", "TRADING_MAX_POSITIONS": "5", "TRADING_MIN_RR": ""}
    assert live._warn_unenforced(said.append, env) == ["TRADING_QUIET_HOURS"]
    assert said == ["TRADING_QUIET_HOURS=20,21 is set and NOT enforced: only Guard.allows reads it"]


def test_the_node_reads_the_caps_from_the_production_variables(monkeypatch):
    """`_cap_positions` is what a deploy runs: set variables install the gate on the node's own
    endpoint, and unset ones leave the engine's endpoint as it was."""
    from types import SimpleNamespace

    desk = Desk(Caps())
    desk.msgbus.deregister("RiskEngine.execute", desk.gate)
    desk.msgbus.register("RiskEngine.execute", desk.risk.execute)
    said: list[str] = []
    logger = SimpleNamespace(info=said.append, warning=said.append, error=said.append)
    kernel = SimpleNamespace(
        msgbus=desk.msgbus, risk_engine=desk.risk, exec_engine=None, logger=logger
    )
    node = SimpleNamespace(kernel=kernel, cache=desk.cache)

    monkeypatch.delenv("TRADING_MAX_POSITIONS", raising=False)
    monkeypatch.delenv("TRADING_MAX_PER_SYMBOL", raising=False)
    assert live._cap_positions(node) is None
    assert "no position cap" in said[-1]

    monkeypatch.setenv("TRADING_MAX_POSITIONS", "5")
    monkeypatch.setenv("TRADING_MAX_PER_SYMBOL", "16")
    gate = live._cap_positions(node)
    assert gate.caps == Caps(max_positions=5, max_per_symbol=16)
    desk.hold("AUD/USD")
    for pair in ("EUR/USD", "GBP/USD", "USD/JPY"):
        desk.hold(pair)
    under = desk.submit("AUD/USD")
    over = desk.submit("EUR/USD")
    assert desk.passed(under), desk.refused(under)
    assert "TRADING_MAX_POSITIONS is 5" in desk.refused(over)


def test_a_market_maker_s_stock_neither_fills_the_cap_nor_is_capped():
    """Seven market-making coins held on Bybit filled a cap of 5 by themselves, and every NFI
    entry was then denied. Positions and orders of an exempt rule are outside the count; the
    same positions under an ordinary rule are the control and still deny."""
    exempt = frozenset({STRATEGY.value.split("-")[0]})
    desk = Desk(Caps(max_positions=2), exempt=exempt)
    for pair in ("AUD/USD", "EUR/USD", "GBP/USD"):
        desk.hold(pair)
    maker = desk.submit("USD/JPY")
    assert desk.passed(maker), desk.refused(maker)
    assert desk.gate._held(SIM) == []

    control = Desk(Caps(max_positions=2))
    for pair in ("AUD/USD", "EUR/USD", "GBP/USD"):
        control.hold(pair)
    assert not control.passed(control.submit("USD/JPY"))


def test_the_market_makers_are_found_by_their_package():
    from till_infinity.node.live import market_makers

    found = market_makers()
    assert {"GridMm", "InventorySkew"} <= found
    assert "NfiV2" not in found
    assert "Room" not in found


def test_the_arbitrageurs_are_found_by_their_package_and_no_directional_rule_is():
    """A cycle's legs are hedged against each other, so `graph_arb` is exempt as the market
    makers are; a directional rule beside it is not."""
    from till_infinity.node.live import arbitrageurs

    found = arbitrageurs()
    assert found == {"GraphArb"}
    assert not found & {"NfiV2", "Room", "GridMm"}
