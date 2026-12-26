"""`grid_mm`'s idle timer on simulated spot: a grid nobody fills is re-centred, then paused.

The rungs are pinned 0.1% out with a 0.2% requote threshold, so a 0.1% drift or a 0.12%
dip never re-centres the grid on its own: every requote these tests count is the timer's.
"""

from __future__ import annotations

import functools

from nautilus_trader.model.enums import OrderSide, OrderType
from test_rules_mm import MID, T0, _resting, _sides, _spot_grid, _spot_grid_run, _wiggle

from till_infinity.strategies.mm.grid_mm import GridMm

NS = 1_000_000_000
#: A one-second dip whose ask passes the inner bid 0.1% under the mid, and fills it.
DIP = MID * 0.9988


def _idle_grid(**fields):
    return _spot_grid(rebalance_wait_seconds=None, min_step=0.001, fee_margin=0.0, **fields)


def _quotes(engine):
    return [o for o in engine.cache.orders() if GridMm._quote(o)]


def _filled_quotes(engine):
    return [o for o in _quotes(engine) if o.filled_qty > 0]


def _centre(engine, second: int) -> float:
    buys, sells = _sides([o for o in _resting(engine, second) if GridMm._quote(o)])
    return (max(buys) + min(sells)) / 2


def _drift(seconds: int, dip_at: int | None = None) -> list[float]:
    """Still at the mid for 100 s, then 0.1% higher: inside the requote threshold."""
    mids = [MID if s < 100 else MID * 1.001 for s in range(seconds)]
    if dip_at is not None:
        mids[dip_at] = DIP
    return mids


def test_a_grid_nobody_fills_for_300_seconds_is_requoted_around_the_new_mid():
    """The mid drifts 0.1%, too little to move the grid, and nothing fills: at 300 s the grid
    is re-centred on the drifted mid. A quote filled at 200 s - the control - restarts the
    clock, so at 350 s the grid is still where it was set."""
    idle = _idle_grid()
    engine = _spot_grid_run(idle, _drift(350), btc=0)
    assert not _filled_quotes(engine)
    assert idle.counts["idle_requotes"] == 1
    assert _centre(engine, 340) > MID * 1.0008, "the requote did not move to the new mid"

    filled = _idle_grid()
    engine = _spot_grid_run(filled, _drift(350, dip_at=200), btc=0)
    assert _filled_quotes(engine), "the dip filled no quote, so the control tested nothing"
    assert filled.counts["idle_requotes"] == 0
    assert _centre(engine, 340) < MID * 1.0002


def test_a_stock_order_filling_is_not_a_quote_filling():
    """A stock or rebalance fill says the desk traded, not that its quotes are live, so only
    the untagged rungs reset the clock. The stock buy rests post-only, a limit order like
    the rungs, and fills; it reads as no quote and the six rungs - the control - as quotes."""
    engine = _spot_grid_run(_spot_grid(min_step=0.001, fee_margin=0.0), _wiggle(30), btc=0)
    stock = [o for o in engine.cache.orders() if "MM_STOCK" in (o.tags or [])]
    assert len(stock) == 1
    assert stock[0].filled_qty > 0
    assert stock[0].order_type == OrderType.LIMIT
    assert not GridMm._quote(stock[0])
    assert len(_quotes(engine)) == 6


def test_switching_the_timer_off_leaves_a_drifting_grid_alone():
    """`idle_requote_seconds=None` is today's grid: the same drift is never re-centred."""
    off = _idle_grid(idle_requote_seconds=None)
    engine = _spot_grid_run(off, _drift(350), btc=0)
    assert off.counts["idle_requotes"] == 0
    assert _centre(engine, 340) < MID * 1.0002


def _non_quote_sells(engine):
    return [o for o in engine.cache.orders() if o.side == OrderSide.SELL and not GridMm._quote(o)]


@functools.cache
def _paused_run():
    """Defaults, 3,100 s of a still book: requotes at about 300, 600 and 900 s, a pause at
    1,200 s and a fresh grid at 3,000 s."""
    strategy = _idle_grid()
    engine = _spot_grid_run(strategy, _wiggle(3100), btc=0)
    return strategy, engine


def test_three_idle_requotes_pause_the_desk_and_keep_the_stock():
    """After three idle requotes with no fill the quotes come out, and the coin the asks
    were selling is kept: no sell at market, no rebalance. A quote filled at 700 s - the
    control - resets the count, so by 1,290 s the desk has not paused."""
    strategy, engine = _paused_run()
    assert strategy.counts["idle_requotes"] == 3
    assert strategy.counts["idle_pauses"] == 1
    assert not _filled_quotes(engine)
    assert [o for o in _resting(engine, 1300) if GridMm._quote(o)] == []
    assert _non_quote_sells(engine) == []
    assert strategy._quoter.position() == 3 * strategy.stock.size

    mids = _wiggle(1290)
    mids[700] = DIP
    reset = _idle_grid()
    engine = _spot_grid_run(reset, mids, btc=0)
    assert _filled_quotes(engine), "the dip filled no quote, so the control tested nothing"
    assert reset.counts["idle_pauses"] == 0
    assert reset.counts["idle_requotes"] >= 3, "too few requotes for the count to have mattered"


def test_a_paused_desk_sends_no_grid_order():
    """Between the pause at 1,200 s and the resume at 3,000 s no rung is submitted or
    amended, only cancelled; rungs are submitted on both sides of it - the control - so the
    quiet window is the pause and not a desk that stopped quoting."""
    strategy, engine = _paused_run()
    pause, resume = (T0 + 1210) * NS, (T0 + 2990) * NS
    quotes = _quotes(engine)
    assert any(o.ts_init < pause for o in quotes)
    assert not [o for o in quotes if pause <= o.ts_init <= resume]
    touched = [e for o in quotes for e in o.events if pause <= e.ts_event <= resume]
    assert all(type(e).__name__ in {"OrderCanceled", "OrderPendingCancel"} for e in touched)
    assert any(o.ts_init > resume for o in quotes)
    assert strategy.counts["idle_pauses"] == 1


def test_after_the_pause_a_fresh_grid_goes_up():
    """1,800 s after the pause three bids and three asks rest again; at 2,900 s, still inside
    it - the control - none do."""
    _, engine = _paused_run()
    assert [o for o in _resting(engine, 2900) if GridMm._quote(o)] == []
    buys, sells = _sides([o for o in _resting(engine, 3050) if GridMm._quote(o)])
    assert (len(buys), len(sells)) == (3, 3)
    assert all(o.order_type == OrderType.LIMIT for o in _quotes(engine))
