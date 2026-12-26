"""A running book's limits reach the trade: its sizing numbers and its two caps.

`risk/booked.py` resolves a book's limits and checks its caps; `strategies/_booking.py`
is what calls it from the sizing path (`_sizing.quantity_for`, `_record.risk_money`)
and from the entry path (`_exit.submit_protected` and the rules that submit their own
entry). Every test here goes through those production functions with a real Nautilus
`Cache`, so a cap that resolves correctly and is consulted by nothing fails here.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.model.enums import OmsType, OrderSide
from nautilus_trader.model.identifiers import InstrumentId, PositionId, StrategyId, TraderId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.facts import books
from till_infinity.risk import booked, exposure
from till_infinity.strategies import _booking, _exit
from till_infinity.strategies._record import risk_money
from till_infinity.strategies._sizing import quantity_for

EQUITY = 10_000.0
STOP = 0.0020
ZONES = StrategyId("HurstVpin-EURUSD_HVP")
BANDS = StrategyId("Room-GBPUSD_ROM")
RSI = StrategyId("Glft-AUDUSD_GLF")

PAIRS = {
    name: TestInstrumentProvider.default_fx_ccy(name)
    for name in ("EUR/USD", "GBP/USD", "AUD/USD", "USD/JPY")
}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """No book unless a test names one, and no ambient plan moving a volume."""
    for name in ("TRADING_BOOKS", "TRADING_RISK_PLAN", "TRADING_RISK_FRACTION"):
        monkeypatch.delenv(name, raising=False)


def run_book(monkeypatch, **fields: object) -> None:
    """Register and run one book holding `hurst_vpin` and `room`, and not `glft`."""
    book = books.Book(name="capped", leaves=("hurst_vpin", "room"), **fields)  # type: ignore[arg-type]
    monkeypatch.setitem(books.BOOKS, "capped", book)
    monkeypatch.setenv("TRADING_BOOKS", "capped")


def cache_with(*held: tuple[StrategyId, str, OrderSide]) -> Cache:
    """A cache holding one filled position per `(strategy, pair, side)`."""
    cache = Cache()
    for pair in PAIRS.values():
        cache.add_instrument(pair)
    for n, (strategy_id, name, side) in enumerate(held):
        instrument = PAIRS[name]
        factory = OrderFactory(TraderId("T-001"), strategy_id, TestClock())
        order = factory.market(instrument.id, side, Quantity.from_int(1000))
        cache.add_order(order)
        fill = TestEventStubs.order_filled(
            order,
            instrument,
            strategy_id=strategy_id,
            position_id=PositionId(f"P-{n}"),
            last_px=Price.from_str("1.10000"),
        )
        for event in (TestEventStubs.order_submitted(order), TestEventStubs.order_accepted(order)):
            order.apply(event)
        order.apply(fill)
        cache.add_position(Position(instrument, fill), OmsType.HEDGING)
    return cache


def strategy(
    strategy_id: StrategyId = ZONES,
    *,
    cache: Cache | None = None,
    risk: float = 0.005,
    max_risk_money: float = 0.0,
) -> SimpleNamespace:
    """A rule as the sizing and entry paths read one, with a bus that keeps its notes."""
    notes: list[dict] = []
    pair = PAIRS["EUR/USD"]
    return SimpleNamespace(
        id=strategy_id,
        config=SimpleNamespace(
            instrument_id=pair.id,
            risk=risk,
            max_risk_money=max_risk_money,
            allocation=1.0,
            floor_to_min=0.0,
            trade_size=1,
        ),
        instrument=pair,
        cache=cache if cache is not None else cache_with(),
        portfolio=SimpleNamespace(equity=lambda venue: EQUITY),
        log=SimpleNamespace(info=lambda message: None),
        clock=TestClock(),
        msgbus=SimpleNamespace(publish=lambda topic, msg: notes.append(msg)),
        notes=notes,
    )


# ---------------------------------------------------------------------- sizing


def test_an_unbooked_rule_sizes_from_its_own_numbers(monkeypatch):
    """No running book: $10,000 x 0.5% = $50 over a 20-pip stop is 25,000 units, and
    the recorded risk is that same $50. A different book being registered and run
    must not touch a rule it does not name - `glft` here."""
    alone = strategy(RSI)
    assert float(quantity_for(alone, STOP)) == 25_000
    assert risk_money(alone) == pytest.approx(50.0)
    run_book(monkeypatch, plan="conservative")
    assert _booking.limits_for(alone) is None
    assert float(quantity_for(alone, STOP)) == 25_000
    assert risk_money(alone) == pytest.approx(50.0)


def test_a_book_with_no_plan_or_override_sizes_exactly_as_unbooked(monkeypatch):
    """The `default` shape: a book that says nothing about sizing must cost nothing, or
    naming `TRADING_BOOKS=default` would move every live volume."""
    before = float(quantity_for(strategy(), STOP))
    run_book(monkeypatch)
    assert _booking.limits_for(strategy()) is not None
    assert float(quantity_for(strategy(), STOP)) == before


def test_a_booked_rule_sizes_from_its_books_plan_not_its_own_config(monkeypatch):
    """`conservative` is 0.1%: $10 over 20 pips is 5,000 units, where the rule's own
    0.5% would buy 25,000. Book limits beat the deployment's number."""
    run_book(monkeypatch, plan="conservative")
    booked_rule = strategy()
    assert float(quantity_for(booked_rule, STOP)) == 5_000
    assert risk_money(booked_rule) == pytest.approx(10.0)


def test_a_books_override_beats_its_plan_in_both_size_and_record(monkeypatch):
    """A $4 cash ceiling over the plan's $10 budget: 2,000 units, and the recorded risk
    is $4 so an R is divided by the risk the trade carried."""
    run_book(monkeypatch, plan="conservative", limits=(("max_risk_money", 4.0),))
    booked_rule = strategy()
    assert float(quantity_for(booked_rule, STOP)) == 2_000
    assert risk_money(booked_rule) == pytest.approx(4.0)


# ------------------------------------------------------------------------ caps


def test_the_position_cap_admits_the_first_entry_and_refuses_the_second(monkeypatch):
    """`max_positions = 1`: an empty book admits, a book holding one refuses, and the
    refusal is published under the gate string the journal groups on."""
    run_book(monkeypatch, limits=(("max_positions", 1),))
    empty = strategy()
    assert not _booking.refused(empty, PAIRS["EUR/USD"].id, 1)
    assert empty.notes == []

    full = strategy(cache=cache_with((BANDS, "GBP/USD", OrderSide.BUY)))
    assert _booking.refused(full, PAIRS["EUR/USD"].id, 1)
    (note,) = full.notes
    assert note["rationale"] == booked.POSITIONS_GATE
    assert note["context"]["book"] == "capped"


def test_a_position_held_by_a_rule_outside_the_book_does_not_count(monkeypatch):
    """`glft` is in no running book, so its open position leaves the book's one slot
    free. Counting it would make one book's cap a node-wide cap."""
    run_book(monkeypatch, limits=(("max_positions", 1),))
    other = strategy(cache=cache_with((RSI, "AUD/USD", OrderSide.BUY)))
    assert _booking.held(other.cache, "capped") == ()
    assert not _booking.refused(other, PAIRS["EUR/USD"].id, 1)


def test_the_leg_cap_refuses_a_third_position_one_way_on_a_currency(monkeypatch):
    """Long EURUSD and GBPUSD are two short-dollar positions; a long AUDUSD makes three
    against a cap of two. A long USDJPY offsets the dollar instead and is admitted."""
    run_book(monkeypatch, limits=(("max_leg_positions", 2),))
    held = cache_with((ZONES, "EUR/USD", OrderSide.BUY), (BANDS, "GBP/USD", OrderSide.BUY))
    rule = strategy(cache=held)
    assert _booking.refused(rule, PAIRS["AUD/USD"].id, 1)
    assert rule.notes[0]["rationale"] == booked.LEG_GATE
    assert not _booking.refused(strategy(cache=held), PAIRS["USD/JPY"].id, 1)


def test_held_is_read_from_the_cache_so_a_fresh_instance_still_sees_it(monkeypatch):
    """A restarted node is a new strategy object over a restored cache. It has seen no
    fill, so a cap kept in process would admit; the same instance over an empty cache
    is the control that it admits when the book is genuinely empty."""
    run_book(monkeypatch, limits=(("max_positions", 1),))
    restored = cache_with((ZONES, "EUR/USD", OrderSide.BUY))
    assert _booking.refused(strategy(cache=restored), PAIRS["GBP/USD"].id, 1)
    assert not _booking.refused(strategy(cache=cache_with()), PAIRS["GBP/USD"].id, 1)


def test_an_unfilled_entry_holds_its_slot(monkeypatch):
    """Two of the book's rules on one bar: the first entry is submitted and not yet
    filled, and the second must still see the slot taken."""
    run_book(monkeypatch, limits=(("max_positions", 1),))
    cache = cache_with()
    factory = OrderFactory(TraderId("T-001"), BANDS, TestClock())
    cache.add_order(factory.market(PAIRS["GBP/USD"].id, OrderSide.BUY, Quantity.from_int(1000)))
    assert _booking.refused(strategy(cache=cache), PAIRS["EUR/USD"].id, 1)


def test_submit_protected_declines_a_capped_entry_before_anything_is_sent(monkeypatch):
    """The common entry path consults the cap: a full book submits nothing."""
    run_book(monkeypatch, limits=(("max_positions", 1),))
    rule = strategy(cache=cache_with((BANDS, "GBP/USD", OrderSide.BUY)))
    sent: list[object] = []
    rule.submit_order_list = lambda *a, **k: sent.append(a)
    rule.order_factory = OrderFactory(TraderId("T-001"), ZONES, TestClock())
    entry = rule.order_factory.market(PAIRS["EUR/USD"].id, OrderSide.BUY, Quantity.from_int(1000))
    assert _exit.submit_protected(rule, entry=entry, side=1, qty=entry.quantity, stop=1.0) is None
    assert sent == []
    assert rule.notes[0]["rationale"] == booked.POSITIONS_GATE


def test_submit_protected_still_sends_an_entry_the_book_has_room_for(monkeypatch):
    """The control for the test above: same path, empty book, one list submitted."""
    run_book(monkeypatch, limits=(("max_positions", 1),))
    rule = strategy()
    sent: list[object] = []
    rule.submit_order_list = lambda *a, **k: sent.append(a)
    rule.order_factory = OrderFactory(TraderId("T-001"), ZONES, TestClock())
    entry = rule.order_factory.market(PAIRS["EUR/USD"].id, OrderSide.BUY, Quantity.from_int(1000))
    assert _exit.submit_protected(rule, entry=entry, side=1, qty=entry.quantity, stop=1.0)
    assert len(sent) == 1


# ---------------------------------------------------------------- crypto legs


def test_a_usdt_crypto_pair_loads_its_coin_and_the_dollar():
    """`BTCUSDT-PERP.BINANCE` keys as `btcusdt`, long BTC and short USD, so with a
    long BTCUSDT held a long EURUSD is two short dollars against a cap of one,
    while a long USDJPY offsets it. Unmapped, the BTC position would count nowhere."""
    held = ((exposure.feed_of_id(InstrumentId.from_str("BTCUSDT-PERP.BINANCE")), 1),)
    assert held == (("btcusdt", 1),)
    cap = booked.Limits(
        book="crypto", risk_fraction=0.0, max_risk_money=0.0, max_positions=0, max_leg_positions=1
    )
    assert booked.breach(cap, held, feed="eurusd", sign=1)[0] == booked.LEG_GATE
    assert booked.breach(cap, held, feed="usdjpy", sign=1) == ("", "")


def test_every_crypto_venue_the_desk_trades_keys_the_same_coin():
    """Deriv's `cryBTCUSD`, Bybit's `-SPOT` and Binance's bare symbol are one BTC
    bet against the dollar. A venue whose id kept its prefix or suffix would map
    to no leg, and a leg cap would never see its positions."""
    for raw in ("cryBTCUSD.DERIV", "BTCUSDT-SPOT.BYBIT", "BTCUSDT.BINANCE"):
        feed = exposure.feed_of_id(InstrumentId.from_str(raw))
        assert exposure.legs(feed) == ("BTC", "USD"), raw
