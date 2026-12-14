"""`zones` says how each position closed, what it made and in R, on its log and in the journal.

It logged one line at entry and nothing after: a stop that cost a full R, a target, a trail,
all silent. Run on a real backtest so the record is checked against the engine's own
positions rather than a stand-in.
"""

from __future__ import annotations

import math
import random
from decimal import Decimal

import pytest
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money, Price, Quantity

from till_infinity.strategies._record import closed
from till_infinity.strategies.zones import Zones, ZonesConfig
from till_infinity.utils import topics
from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol

VENUE = Venue("DERIV")
R75 = parse_deriv_symbol(
    {"underlying_symbol": "R_75", "market": "synthetic_index", "pip_size": 0.0001}, VENUE
)
BAR = BarType.from_str("R_75.DERIV-1-MINUTE-LAST-EXTERNAL")


def _bars(n: int = 4000, seed: int = 11) -> list[Bar]:
    rng = random.Random(seed)
    price, drift, out = 40_000.0, 0.0, []
    for i in range(n):
        if i % 300 == 0:
            drift = rng.choice([-1, 0, 1]) * 0.0002
        o = price
        c = o * math.exp(drift + 0.0008 * rng.gauss(0, 1))
        h = max(o, c) * math.exp(abs(0.0005 * rng.gauss(0, 1)))
        lo = min(o, c) * math.exp(-abs(0.0005 * rng.gauss(0, 1)))
        ts = (1_700_000_000 + 60 * (i + 1)) * 10**9
        out.append(
            Bar(BAR, Price(o, 4), Price(h, 4), Price(lo, 4), Price(c, 4), Quantity(1, 6), ts, ts)
        )
        price = c
    return out


def _run():
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="T-001", logging=LoggingConfig(log_level="ERROR"))
    )
    engine.add_venue(
        venue=VENUE, oms_type=OmsType.HEDGING, account_type=AccountType.MARGIN, base_currency=USD,
        starting_balances=[Money(10_000, USD)], default_leverage=Decimal(1),
    )  # fmt: skip
    engine.add_instrument(R75)
    engine.add_data(_bars())
    zones = Zones(
        ZonesConfig(instrument_id=R75.id, bar_type=BAR, trade_size=Decimal("1"), warm_bars=0)
    )
    engine.add_strategy(zones)
    notes: list[dict] = []
    engine.kernel.msgbus.subscribe(topics.NOTES, notes.append)
    engine.run()
    return engine, zones, [n for n in notes if n["kind"] == "exit"]


def test_every_closed_position_is_recorded_once_with_how_and_its_r():
    """One exit note per closed position, P&L equal to the engine's, R against the stop the
    entry was sized on, and a reason from the leg that filled. Without the handler (the
    control, `closed` never called) there would be none: the count is the check."""
    engine, _, exits = _run()
    positions = engine.cache.positions_closed()
    assert positions, "the fixture never closed a position, so the check below proves nothing"
    assert len(exits) == len(positions)
    by_feed = {n["context"]["pnl"] for n in exits}
    for position in positions:
        assert f"{float(position.realized_pnl):.6g}" in {f"{float(p):.6g}" for p in by_feed}
    hows = {n["context"]["how"] for n in exits}
    assert hows <= {"stop", "trailed stop", "target", "rule exit", "closed"}
    assert hows & {"stop", "trailed stop", "target"}
    for n in exits:
        r, pnl = n["context"]["r"], float(n["context"]["pnl"])
        assert r != ""
        assert math.copysign(1, float(r)) == math.copysign(1, pnl) or pnl == 0
    engine.dispose()


def test_a_full_stop_reads_about_minus_one_r():
    """R is measured against the stop the entry was sized on, so a position closed by its
    untrailed stop reads close to -1R (the gap is the fill past the stop)."""
    engine, _, exits = _run()
    stops = [float(n["context"]["r"]) for n in exits if n["context"]["how"] == "stop"]
    if not stops:
        pytest.skip("no untrailed stop in this fixture")
    assert sum(stops) / len(stops) == pytest.approx(-1.0, abs=0.25)
    engine.dispose()


def test_a_position_that_is_not_closed_records_nothing_and_never_raises():
    """`closed` runs inside an event handler, so a broken input must not raise."""

    class _Broken:
        cache = None

    assert closed(_Broken(), object(), rule="zones") is None
