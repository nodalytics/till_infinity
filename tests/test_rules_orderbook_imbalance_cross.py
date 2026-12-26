"""`orderbook_imbalance` reading the coin's other books: Binance spot and perp, Bybit spot and
linear. Every rule on them is off by default; each test runs the rule on and off over the same
books, so a gate that refuses everything and one that refuses nothing both fail.
"""

from __future__ import annotations

import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import BTC, USDT
from nautilus_trader.model.enums import AccountType, BookType, OmsType, OrderType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.data import TestDataStubs

from till_infinity.strategies.nfi.orderbook_imbalance import (
    OrderBookImbalance,
    OrderBookImbalanceConfig,
    Top,
    agrees,
    chosen,
    counterparts,
    divergence_bps,
    lead_move_bps,
    tuned,
)

PERP = TestInstrumentProvider.btcusdt_perp_binance()
SPOT = TestInstrumentProvider.btcusdt_binance()


def _renamed(inst, new_id: str):
    cls = type(inst)
    return cls.from_dict({**cls.to_dict(inst), "id": new_id, "raw_symbol": "BTCUSDT"})


BYBIT_SPOT = _renamed(SPOT, "BTCUSDT-SPOT.BYBIT")
BYBIT_LINEAR = _renamed(PERP, "BTCUSDT-LINEAR.BYBIT")
ALL = ("BINANCE-SPOT", "BINANCE-PERP", "BYBIT-SPOT", "BYBIT-LINEAR")
T0 = 1_700_000_000
MID = 50_000.0
HEAVY, LIGHT, EVEN = (2.0, 0.1), (0.1, 2.0), (1.0, 1.0)


# ------------------------------------------------------------------ the pure functions


def test_the_four_books_are_named_by_venue_and_product_and_the_traded_one_is_left_out():
    assert counterparts("BTCUSDT-PERP.BINANCE", ALL) == {
        "BINANCE-SPOT": "BTCUSDT.BINANCE",
        "BYBIT-SPOT": "BTCUSDT-SPOT.BYBIT",
        "BYBIT-LINEAR": "BTCUSDT-LINEAR.BYBIT",
    }
    assert counterparts("BTCUSDT-SPOT.BYBIT", ("BYBIT-LINEAR", "NOPE")) == {
        "BYBIT-LINEAR": "BTCUSDT-LINEAR.BYBIT"
    }


def test_a_second_binance_client_is_named_by_its_own_venue(monkeypatch):
    """A node reading Binance spot and futures holds two Binance clients, two venues."""
    monkeypatch.setenv("TRADING_OBI_VENUE_BINANCE_PERP", "binance_perp")
    assert counterparts("BTCUSDT-SPOT.BYBIT", ("BINANCE-PERP",)) == {
        "BINANCE-PERP": "BTCUSDT-PERP.BINANCE_PERP"
    }


def test_agreement_divergence_and_lead_read_only_what_they_are_given():
    """No other book is never a veto - a coin on one venue trades - and each rule reads the
    subset it names. Controls: a book that leans the other way does veto."""
    up, down = Top(99.0, 100.0, 9.0, 1.0), Top(99.0, 100.0, 1.0, 9.0)
    assert agrees({}, 1, 1.0)
    assert agrees({"A": up}, 1, 1.0)
    assert not agrees({"A": up, "B": down}, 1, 1.0)
    assert agrees(chosen({"A": up, "B": down}, ("A",)), 1, 1.0)
    assert chosen({"A": up, "B": down}, ()) == {"A": up, "B": down}
    assert divergence_bps(up, {}) == 0.0
    assert divergence_bps(Top(100.0, 101.0, 1, 1), {"A": Top(99.9, 100.9, 1, 1)}) == pytest.approx(
        10.0, rel=0.01
    )
    history = [(0, 100.0), (400, 100.0), (900, 100.05)]
    assert lead_move_bps(history, 900, 500) == pytest.approx(5.0)
    assert lead_move_bps(history[:1], 900, 500) == 0.0
    assert lead_move_bps([], 900, 500) == 0.0


def test_a_deployment_turns_the_cross_rules_on_through_the_environment(monkeypatch):
    base = OrderBookImbalanceConfig(instrument_id=PERP.id)
    assert tuned(base) is base
    monkeypatch.setenv("TRADING_OBI_CROSS_VENUES", "binance-spot, bybit-linear")
    monkeypatch.setenv("TRADING_OBI_REQUIRE_AGREEMENT", "1")
    monkeypatch.setenv("TRADING_OBI_DIVERGENCE_VENUES", "bybit-linear")
    monkeypatch.setenv("TRADING_OBI_LEAD_BPS", "not a number")
    cfg = tuned(base)
    assert cfg.cross_venues == ("BINANCE-SPOT", "BYBIT-LINEAR")
    assert cfg.require_agreement is True
    assert cfg.divergence_venues == ("BYBIT-LINEAR",)
    assert cfg.lead_bps == 0.0


# ------------------------------------------------------------------ the engine


def _book(inst, ts_ns: int, sizes, mid: float = MID):
    tick = float(inst.price_increment)
    return TestDataStubs.order_book_snapshot(
        inst,
        bid_price=mid - tick,
        ask_price=mid + tick,
        bid_size=sizes[0],
        ask_size=sizes[1],
        bid_levels=1,
        ask_levels=1,
        ts_event=ts_ns,
        ts_init=ts_ns,
    )


def _run(rule, own: list, others: dict | None = None, instruments=(SPOT, BYBIT_SPOT, BYBIT_LINEAR)):
    """`own` is the traded perp's sizes a second; `others` maps an instrument to a list of
    (sizes, mid) a second, or None for a second it does not update. Others land 1 ms first."""
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    for venue in ("BINANCE", "BYBIT"):
        engine.add_venue(
            venue=Venue(venue),
            oms_type=OmsType.NETTING,
            account_type=AccountType.MARGIN,
            base_currency=None,
            starting_balances=[Money(1_000_000, USDT), Money(10, BTC)],
            book_type=BookType.L2_MBP,
        )
    engine.add_instrument(PERP)
    for inst in instruments:
        engine.add_instrument(inst)
    data = []
    for s, sizes in enumerate(own):
        data.append(_book(PERP, (T0 + s) * 1_000_000_000 + 1_000_000, sizes))
    for inst, steps in (others or {}).items():
        for s, step in enumerate(steps):
            if step is not None:
                data.append(_book(inst, (T0 + s) * 1_000_000_000, step[0], step[1]))
    engine.add_data(data)
    engine.add_strategy(rule)
    engine.run()
    return engine


def _rule(**fields):
    base = {
        "instrument_id": PERP.id,
        "hold_seconds": 60.0,
        "exit_on_opposite": False,
        "min_seconds_between_triggers": 1.0,
        "cross_venues": ALL,
    }
    return OrderBookImbalance(OrderBookImbalanceConfig(**{**base, **fields}))


def _entries(engine):
    return [o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT]


OWN = [EVEN, EVEN, EVEN, HEAVY, HEAVY, HEAVY]


def _steady(sizes, mid=MID):
    return [(sizes, mid)] * len(OWN)


def test_a_disagreeing_binance_book_blocks_the_entry_only_when_agreement_is_required():
    others = {SPOT: _steady(LIGHT), BYBIT_SPOT: _steady(HEAVY), BYBIT_LINEAR: _steady(HEAVY)}
    blocked = _rule(require_agreement=True)
    assert _entries(_run(blocked, OWN, others)) == []
    assert blocked.counts["disagreed"] == 1
    assert len(_entries(_run(_rule(), OWN, others))) == 1
    # The rule reads only the books it names: Binance is not among them here.
    narrowed = _rule(require_agreement=True, agreement_venues=("BYBIT-SPOT", "BYBIT-LINEAR"))
    assert len(_entries(_run(narrowed, OWN, others))) == 1


def test_four_books_agreeing_enter_and_any_one_dissenting_stops_it():
    agreeing = {SPOT: _steady(HEAVY), BYBIT_SPOT: _steady(HEAVY), BYBIT_LINEAR: _steady(HEAVY)}
    rule = _rule(require_agreement=True)
    assert len(_entries(_run(rule, OWN, agreeing))) == 1
    assert len(rule.others) == 3
    one_off = {**agreeing, BYBIT_LINEAR: _steady(LIGHT)}
    assert _entries(_run(_rule(require_agreement=True), OWN, one_off)) == []


def test_a_stale_binance_book_is_absent_and_gates_nothing():
    """Binance's last word was at 0 s and leaned against us; the trigger comes at 3 s, past
    the 2 s limit, so the coin trades on the books that are fresh. Control: the same book
    restated every second is fresh, and blocks."""
    stale = {SPOT: [(LIGHT, MID)] + [None] * 5}
    assert len(_entries(_run(_rule(require_agreement=True), OWN, stale))) == 1
    fresh = {SPOT: _steady(LIGHT)}
    assert _entries(_run(_rule(require_agreement=True), OWN, fresh)) == []


def test_a_coin_with_no_other_book_on_the_node_trades_on_its_own():
    """All four keys asked for, none loaded: the desk names each missing book and trades.
    Control: with the books loaded and leaning against it, the same desk does not."""
    rule = _rule(require_agreement=True, lead_venue="BINANCE-SPOT", lead_bps=5.0)
    engine = _run(rule, OWN, instruments=())
    assert len(_entries(engine)) == 1
    assert rule.counts["missing"] == 3
    assert rule.others == {}


def test_a_wide_gap_to_another_book_rests_the_entry():
    """Bybit linear 20 bp above us: with a 10 bp limit the desk stands aside. Control: the
    limit off, or a 30 bp limit, enters."""
    others = {BYBIT_LINEAR: _steady(EVEN, MID * 1.002)}
    rule = _rule(rest_on_divergence_bps=10.0)
    assert _entries(_run(rule, OWN, others)) == []
    assert rule.counts["diverged"] == 1
    assert len(_entries(_run(_rule(), OWN, others))) == 1
    assert len(_entries(_run(_rule(rest_on_divergence_bps=30.0), OWN, others))) == 1


def test_a_gap_that_opens_while_held_closes_the_position():
    """Long from 3 s; at 6 s Binance spot jumps 20 bp away and the desk leaves on that book,
    long before its 60 s timer. Control: with the exit off the position is still open."""
    own = OWN + [HEAVY] * 4
    gap = [(EVEN, MID)] * 6 + [(EVEN, MID * 1.002)] * 4
    rule = _rule(exit_on_divergence_bps=10.0)
    engine = _run(rule, own, {SPOT: gap})
    assert rule.counts["divergence_exits"] == 1
    assert engine.cache.positions_open() == []
    kept = _run(_rule(), own, {SPOT: gap})
    assert len(kept.cache.positions_open()) == 1


def test_the_lead_book_confirms_or_makes_an_entry():
    """Binance spot rises 10 bp into the trigger: `confirm` enters, and refuses when the lead
    stood still. `trigger` enters on the lead's rise alone, our own book even."""
    rising = {SPOT: [(EVEN, MID)] * 3 + [(EVEN, MID * 1.001)] * 3}
    still = {SPOT: _steady(EVEN)}
    led = {"lead_venue": "BINANCE-SPOT", "lead_bps": 5.0, "lead_window_ms": 1500.0}
    assert len(_entries(_run(_rule(**led), OWN, rising))) == 1
    unled = _rule(**led)
    assert _entries(_run(unled, OWN, still)) == []
    assert unled.counts["unled"] == 1
    trigger = _rule(**led, lead_mode="trigger")
    entries = _entries(_run(trigger, [EVEN] * 6, rising))
    assert len(entries) == 1
    assert "why=lead_binance-spot" in entries[0].tags
    assert _entries(_run(_rule(**led, lead_mode="trigger"), [EVEN] * 6, still)) == []
