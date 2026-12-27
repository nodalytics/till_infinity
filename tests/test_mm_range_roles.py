"""inventory_skew's quote distances and the range roles it can apply, as pure functions.

quant-research `research/mm/range/sim.py` imports `spreads` and `widened` to score them, so
these pin the arithmetic the study measured.
"""

from __future__ import annotations

from decimal import Decimal

from till_infinity.facts.ranges import RangeState, Reading
from till_infinity.strategies.mm.inventory_skew import spreads, widened

HALF = Decimal("0.003")


def reading(inside: bool, broke: int, warm: bool = True) -> Reading:
    return Reading(None, None, warm, inside, broke, None, None, None)


def test_the_side_that_sheds_the_position_is_tightened_and_the_floor_holds():
    """Long sells nearer, short buys nearer; a skew past the floor would quote inside the fee."""
    assert spreads(Decimal(2), Decimal("0.5"), Decimal("0.006"), 0.0) == (HALF, Decimal("0.0015"))
    assert spreads(Decimal(-2), Decimal("0.5"), Decimal("0.006"), 0.0) == (Decimal("0.0015"), HALF)
    bid, ask = spreads(Decimal(2), Decimal("0.5"), Decimal("0.006"), 0.004)
    assert (bid, ask) == (HALF, Decimal("0.002"))


def test_the_default_widening_changes_no_quote():
    """The control: at 1.0 the role is off whatever the reading, which is the shipped default."""
    for state in (reading(False, 1), reading(False, -1), reading(False, 0), reading(True, 0)):
        assert widened(state, HALF, HALF, 1.0) == (HALF, HALF)


def test_a_break_widens_only_the_side_it_runs_into():
    """An up break fills asks into a rising market; a down break fills bids into a falling one."""
    assert widened(reading(False, 1), HALF, HALF, 2.0) == (HALF, 2 * HALF)
    assert widened(reading(False, -1), HALF, HALF, 2.0) == (2 * HALF, HALF)
    assert widened(reading(False, 0), HALF, HALF, 2.0) == (2 * HALF, 2 * HALF)
    assert widened(reading(True, 0), HALF, HALF, 2.0) == (HALF, HALF)
    assert widened(reading(False, 1, warm=False), HALF, HALF, 2.0) == (HALF, HALF)


def test_a_bar_of_mids_is_folded_only_once_a_later_mid_closes_it():
    """Folding the open bar would read a minute's high before the minute is over."""
    state = RangeState(window=2)
    minute = 60_000_000_000
    for i, mid in enumerate((101.0, 103.0, 99.0, 102.0)):
        state.observe(5 * minute + i * 1_000_000_000, mid)
    assert state.fold.bars == 0
    state.observe(6 * minute, 100.0)
    assert state.fold.bars == 1
    assert list(state.fold.window) == [(103.0, 99.0)]


def _climb(minutes: int = 40) -> list[float]:
    """A mid rising 2 bp a minute, one second at a time: efficiency 1.0 once 30 bars close."""
    return [50_000.0 * (1 + 2e-4 / 60) ** s for s in range(60 * minutes)]


def test_a_trending_coin_quotes_only_the_side_that_sheds_the_position():
    """Past the efficiency gate a flat desk rests nothing and a short one only bids. The shipped
    perp default - no gate - is the control: the same climb keeps both sides quoting."""
    from nautilus_trader.model.enums import OrderSide
    from test_rules_mm import T0, _book, _resting, _run, _skew_config

    from till_infinity.strategies.mm.inventory_skew import InventorySkew

    mids = _climb()
    gated = InventorySkew(_skew_config(perp_efficiency_gate=0.3, idle_requote_seconds=None))
    engine = _run(gated, _book(mids))
    assert gated.counts["efficiency_gate"] > 0
    assert gated.range.reading.efficiency == 1.0
    late = [o for o in engine.cache.orders() if o.ts_init >= (T0 + 1900) * 1e9]
    held = gated.portfolio.net_position(gated.instrument_id)
    entering = OrderSide.SELL if held <= 0 else OrderSide.BUY
    assert not [o for o in late if InventorySkew._quote(o) and o.side == entering]

    free = InventorySkew(_skew_config(idle_requote_seconds=None))
    engine = _run(free, _book(mids))
    assert free.counts["efficiency_gate"] == 0
    sides = {o.side for o in _resting(engine, len(mids) - 30)}
    assert sides == {OrderSide.BUY, OrderSide.SELL}


def test_the_spot_desk_gates_by_default():
    """The gate ships on for spot, where it was measured; off spot it needs the perp field."""
    from test_rules_mm import _spot_grid_run
    from test_rules_mm_inventory_skew import _spot

    desk = _spot(idle_requote_seconds=None)
    _spot_grid_run(desk, _climb())
    assert desk.counts["efficiency_gate"] > 0
    off = _spot(idle_requote_seconds=None, efficiency_gate=None)
    _spot_grid_run(off, _climb())
    assert off.counts["efficiency_gate"] == 0
