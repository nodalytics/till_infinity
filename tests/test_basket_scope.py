"""The basket judges only the rules whose positions carry a stop, on its own venue, and
writes every trip to the journal.

On 2026-12-27 it closed the whole crypto book at least 13 times in a day: its sigma
came from two stale Deriv positions with stops while its net summed the floating P&L
of carry pairs and market-maker inventory, which have none.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import OmsType, OrderSide, TriggerType
from nautilus_trader.model.events import OrderEmulated
from nautilus_trader.model.identifiers import PositionId, StrategyId, TraderId
from nautilus_trader.model.objects import Price
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.node.config import BASKET_RULES
from till_infinity.node.desks import basket_families
from till_infinity.risk.basket import STOPPED_FAMILIES, BasketExit, opening_risk
from till_infinity.utils import topics

BTC = TestInstrumentProvider.btcusdt_binance()
ETH = TestInstrumentProvider.ethusdt_binance()
EURUSD = TestInstrumentProvider.default_fx_ccy("EUR/USD")
_IDS = itertools.count(0, 10)


def _hold(cache, inst, owner: str, pid: str, *, side=OrderSide.BUY, qty=1.0, entry, stop=None,
          emulated=False, linked=True):  # fmt: skip
    """Open a position for `owner` at `entry`, with a reduce-only stop at `stop` if given."""
    f = OrderFactory(TraderId("T-1"), StrategyId(owner), TestClock())
    f.set_client_order_id_count(next(_IDS))
    pos = PositionId(pid)
    order = f.market(inst.id, side, inst.make_qty(qty))
    cache.add_order(order, pos)
    order.apply(TestEventStubs.order_submitted(order))
    order.apply(TestEventStubs.order_accepted(order))
    fill = TestEventStubs.order_filled(order, inst, position_id=pos, last_px=inst.make_price(entry))
    order.apply(fill)
    cache.update_order(order)
    cache.add_position(Position(inst, fill), OmsType.HEDGING)
    if stop is None:
        return
    exit_side = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY
    extra = {"emulation_trigger": TriggerType.BID_ASK} if emulated else {}
    leg = f.stop_market(inst.id, exit_side, inst.make_qty(qty), inst.make_price(stop),
                        reduce_only=True, **extra)  # fmt: skip
    cache.add_order(leg, pos if linked else None)
    if emulated:
        leg.apply(OrderEmulated(f.trader_id, leg.strategy_id, inst.id, leg.client_order_id,
                                UUID4(), 0))  # fmt: skip
    else:
        leg.apply(TestEventStubs.order_submitted(leg))
        leg.apply(TestEventStubs.order_accepted(leg))
    cache.update_order(leg)


def _price(prices: dict, iid) -> Price | None:
    return Price.from_str(str(prices[str(iid)])) if str(iid) in prices else None


def _basket(cache, prices: dict, *, venue="BINANCE", families=STOPPED_FAMILIES, stop=1.5):
    """A `BasketExit` reduced to what `_look` and `judge` read, over a real cache."""
    from dataclasses import replace

    from till_infinity.node.config import Settings
    from till_infinity.risk.basket import Momentum
    from till_infinity.risk.guard import Guard

    published: list[tuple[str, dict]] = []
    stub = SimpleNamespace(
        cache=cache,
        looks=0, unpriced=0, closed=0, failed=0, peak_sigma=0.0, stopless=0, trips=0,
        guard=Guard(replace(Settings.from_env().envelope(), basket_momentum=0.0)),
        momentum=Momentum(),
        _cfg=SimpleNamespace(venue=venue, families=families, take_sigma=0.0, stop_sigma=stop,
                             cap_spreads=2.0, momentum_arm_sigma=1.0),
        _equity=lambda: 10_000.0,
        _last_price=lambda iid: _price(prices, iid),
        log=SimpleNamespace(warning=lambda m: None, info=lambda m: None),
        msgbus=SimpleNamespace(publish=lambda topic, msg: published.append((topic, msg))),
        clock=TestClock(),
        id="BasketExit-" + venue,
        published=published,
    )  # fmt: skip
    stub.judge = lambda *a, **k: BasketExit.judge(stub, *a, **k)
    stub._close = lambda p, why="": BasketExit._close(stub, p, why)
    return stub


def _asked(stub) -> list[str]:
    return [m["position_id"] for t, m in stub.published if t == topics.COMMANDS]


def _notes(stub) -> list[dict]:
    return [m for t, m in stub.published if t == topics.NOTES]


def _day(cache, *, room_px: float):
    """The 2026-12-27 shape: one room position with a $10 stop, a carry pair, two market
    makers' inventory down $45, and a stopped position on another venue."""
    _hold(cache, BTC, "Room-1", "R-1", qty=0.01, entry=50_000.0, stop=49_000.0,
          emulated=True, linked=False)  # fmt: skip
    _hold(cache, ETH, "Carry-ETH", "C-SPOT", qty=1.0, entry=2_000.0)
    _hold(cache, ETH, "Carry-ETH", "C-PERP", side=OrderSide.SELL, qty=1.0, entry=2_001.0)
    _hold(cache, ETH, "InventorySkew-ETH", "M-1", qty=1.0, entry=2_030.0)
    _hold(cache, ETH, "GridMm-ETH", "M-2", qty=1.0, entry=2_015.0)
    _hold(cache, EURUSD, "Bands-EUR", "D-1", qty=1000.0, entry=1.10, stop=1.098)
    return {str(BTC.id): room_px, str(ETH.id): 2_000.0, str(EURUSD.id): 1.10}


@pytest.fixture
def cache():
    c = Cache()
    for inst in (BTC, ETH, EURUSD):
        c.add_instrument(inst)
    return c


def test_carry_and_market_maker_losses_do_not_close_the_book(cache):
    """Room at -0.2 sigma beside $45 of maker inventory loss: before the fix the net
    read -46 against a sigma of 10.2 (room's and the Deriv stop), and all six were asked."""
    stub = _basket(cache, _day(cache, room_px=49_800.0))
    BasketExit._look(stub)
    assert _asked(stub) == []
    assert stub.stopless == 0, "carry and the makers are out of scope, not stopless"


def test_the_control_a_room_position_two_sigmas_down_closes_only_room(cache):
    stub = _basket(cache, _day(cache, room_px=48_000.0))
    BasketExit._look(stub)
    assert _asked(stub) == ["R-1"]


def test_with_only_carry_and_makers_open_the_basket_never_trips(cache):
    """Even with every family allowed and a maker carrying a stop, the stopless legs stay
    out of the net: here the only stopped position is flat, so nothing trips."""
    _hold(cache, ETH, "Carry-ETH", "C-SPOT", qty=1.0, entry=2_100.0)
    _hold(cache, ETH, "InventorySkew-ETH", "M-1", qty=1.0, entry=2_100.0)
    _hold(cache, ETH, "GridMm-ETH", "M-2", qty=1.0, entry=2_000.0, stop=1_990.0)
    families = ("Carry", "InventorySkew", "GridMm")
    stub = _basket(cache, {str(ETH.id): 2_000.0}, families=families)
    BasketExit._look(stub)
    assert _asked(stub) == []
    assert stub.stopless == 2


def test_a_family_outside_the_scope_is_not_judged_even_with_a_stop(cache):
    """A maker with a stop, $100 down on a $10 stop, is left to its own limit."""
    _hold(cache, ETH, "GridMm-ETH", "M-2", qty=1.0, entry=2_100.0, stop=2_090.0)
    BasketExit._look(stub := _basket(cache, {str(ETH.id): 2_000.0}))
    assert _asked(stub) == []
    widened = _basket(cache, {str(ETH.id): 2_000.0}, families=("GridMm",))
    BasketExit._look(widened)
    assert _asked(widened) == ["M-2"], "the control: in scope, it trips"


def test_another_venues_positions_are_not_this_baskets(cache):
    """The Deriv book is judged by the Deriv basket: here it is -3 sigma down and the
    BINANCE basket leaves it."""
    _hold(cache, EURUSD, "Bands-EUR", "D-1", qty=1000.0, entry=1.10, stop=1.098)
    prices = {str(EURUSD.id): 1.094}
    BasketExit._look(own := _basket(cache, prices, venue="BINANCE", families=("Bands",)))
    assert _asked(own) == []
    BasketExit._look(sim := _basket(cache, prices, venue="SIM", families=("Bands",)))
    assert _asked(sim) == ["D-1"]


def test_an_emulated_stop_with_no_position_id_is_still_the_positions_stop(cache):
    """Spot stops are held on the node as EMULATED, which `orders_open` leaves out, and
    room submits its stop without a position id. Both read None before the fix."""
    _hold(cache, BTC, "Room-1", "R-1", qty=0.01, entry=50_000.0, stop=49_000.0,
          emulated=True, linked=False)  # fmt: skip
    assert opening_risk(cache, cache.position(PositionId("R-1"))) == pytest.approx(10.0)
    _hold(cache, ETH, "Room-1", "R-2", qty=1.0, entry=2_000.0)
    assert opening_risk(cache, cache.position(PositionId("R-2"))) is None, "the control"


def test_a_trip_is_written_to_the_journal_once_with_its_numbers(cache):
    stub = _basket(cache, _day(cache, room_px=48_000.0))
    BasketExit._look(stub)
    (note,) = _notes(stub)
    assert note["kind"] == "book"
    assert "book sigmas" in note["rationale"]
    context = note["context"]
    assert context["net"] == pytest.approx(-20.0)
    assert context["sigma"] == pytest.approx(10.0)
    assert context["positions"] == ["R-1"]
    assert context["owners"] == ["Room-1"]
    assert stub.trips == 1
    (ask,) = [m for t, m in stub.published if t == topics.COMMANDS]
    assert ask["gate"] == "basket"
    assert ask["why"] == note["rationale"]


def test_no_trip_writes_no_note(cache):
    stub = _basket(cache, _day(cache, room_px=49_800.0))
    BasketExit._look(stub)
    assert _notes(stub) == []
    assert stub.trips == 0


def test_the_default_scope_is_the_rules_that_carry_a_stop():
    assert basket_families(BASKET_RULES) == STOPPED_FAMILIES


@pytest.mark.parametrize("rule", ["carry", "inventory_skew", "grid_mm", "spot_perp", "nope"])
def test_a_hedged_or_market_making_rule_is_refused_at_start(rule):
    with pytest.raises(ValueError, match=rule):
        basket_families(("room", rule))
