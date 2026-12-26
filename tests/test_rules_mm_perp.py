"""`grid_mm` and `inventory_skew` on a perpetual: a rise pulls the asks as a fall pulls the bids,
the loss limit closes the position with a reduce-only order, and `TRADING_MM_PERP_SHARE`
sizes the quotes from the free balance instead of `trade_size`.

The venue is simulated BTCUSDT-PERP on a margin account holding 10,000,000 USDT.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.model.enums import OrderSide, OrderType
from test_rules_mm import (
    SIZE,
    _book,
    _grid,
    _grid_config,
    _resting,
    _run,
    _sides,
    _skew_config,
    _wiggle,
)

from till_infinity.strategies.mm.inventory_skew import InventorySkew

#: Far past anything these paths fill, so the inventory bound never hides a guard.
ROOMY = Decimal("1")


@pytest.fixture(autouse=True)
def loss_file(tmp_path, monkeypatch):
    monkeypatch.setenv("TILL_MM_LOSS_OUT", str(tmp_path / "mm-loss-out.json"))
    monkeypatch.delenv("TRADING_MM_PERP_SHARE", raising=False)


def _desk(rule: str, **fields):
    if rule == "grid_mm":
        return _grid(
            _grid_config(
                step_vol_multiplier=0.0,
                max_inventory=ROOMY,
                loss_limit_fraction=None,
                idle_requote_seconds=None,
                **fields,
            )
        )
    return InventorySkew(
        _skew_config(
            max_inventory=ROOMY,
            loss_limit_fraction=None,
            idle_requote_seconds=None,
            **fields,
        )
    )


def _climb() -> list[float]:
    """Three 1% rises four seconds apart, then 0.1% rises from 32 s: 3.9% over the low in all,
    the trip at 3% falling inside the slow part, then 30 still seconds."""
    mids = _wiggle(20)
    for s in range(12):
        mids.append(mids[-1] * 1.01 if s % 4 == 0 else mids[-1])
    for s in range(40):
        mids.append(mids[-1] * 1.001 if s % 4 == 0 else mids[-1])
    return mids + [mids[-1]] * 30


def _quotes(engine, second: int):
    return _sides([o for o in _resting(engine, second) if o.order_type == OrderType.LIMIT])


@pytest.mark.parametrize("rule", ["grid_mm", "inventory_skew"])
def test_a_rise_past_the_trip_pulls_the_asks_and_keeps_the_bids(rule):
    """Off spot a desk can be short, so the fall guard's mirror reads a rise over the hour's
    low: past 3% no ask rests while bids keep quoting. With the guard off - the control - the
    same path rests asks to the end, so their absence is the guard and not the bound."""
    mids = _climb()
    guarded = _desk(rule)
    engine = _run(guarded, _book(mids))
    assert guarded.counts["rise_guard"] == 1
    assert guarded.counts["fall_guard"] == 0
    for second in range(len(mids) - 25, len(mids) - 2):
        bids, asks = _quotes(engine, second)
        assert bids, second
        assert not asks, second

    off = _desk(rule, guard_drop=None)
    engine = _run(off, _book(mids))
    assert off.counts["rise_guard"] == 0
    assert _quotes(engine, len(mids) - 3)[1], "with no guard the asks rest after the rise"


def _fall() -> list[float]:
    """Twenty still seconds, then 1% falls every four seconds for 24 s, then still."""
    mids = _wiggle(20)
    for s in range(24):
        mids.append(mids[-1] * 0.99 if s % 4 == 0 else mids[-1])
    return mids + [mids[-1]] * 40


def _closes(engine):
    return [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET]


@pytest.mark.parametrize("rule", ["grid_mm", "inventory_skew"])
@pytest.mark.parametrize(("fraction", "trips"), [(1e-4, True), (0.5, False)], ids=["over", "under"])
def test_past_the_loss_limit_a_perp_desk_closes_reduce_only_and_stops_quoting(
    rule, fraction, trips
):
    """A 6% fall fills the bids into a long. Past a limit of 1e-4 of `max_inventory` at the
    mid the desk closes it with a reduce-only market sell, is flat, and quotes nothing after.
    At half - the control - it sends no market order and keeps quoting."""
    mids = _fall()
    fields = {"guard_drop": None, "loss_limit_fraction": fraction}
    desk = (
        _grid(_grid_config(step_vol_multiplier=0.0, max_inventory=ROOMY, **fields))
        if rule == "grid_mm"
        else InventorySkew(_skew_config(max_inventory=ROOMY, **fields))
    )
    engine = _run(desk, _book(mids))
    closes = _closes(engine)
    if not trips:
        assert desk.counts["loss_limit"] == 0
        assert closes == []
        assert any(_quotes(engine, len(mids) - 3))
        return
    assert desk.counts["loss_limit"] == 1
    assert closes
    assert all(o.side == OrderSide.SELL and o.is_reduce_only for o in closes)
    assert not engine.cache.positions_open(strategy_id=desk.id)
    tripped = min(o.ts_init for o in closes)
    assert not [
        o for o in engine.cache.orders() if o.ts_init > tripped and o.order_type == OrderType.LIMIT
    ]


@pytest.mark.parametrize("rule", ["grid_mm", "inventory_skew"])
@pytest.mark.parametrize("share", ["0.03", None], ids=["budget", "trade_size"])
def test_a_perp_share_sizes_the_quotes_from_the_free_balance(rule, share, monkeypatch):
    """With `TRADING_MM_PERP_SHARE` at 3%, the quotes that make up the bound spend 3% of the
    10,000,000 USDT at 50,000 less the 0.02% fee: three of them, 1.999 BTC each. Unset - the
    control - every quote is `trade_size`."""
    if share:
        monkeypatch.setenv("TRADING_MM_PERP_SHARE", share)
    desk = _desk(rule) if rule == "grid_mm" else _desk(rule, stock_levels=2)
    engine = _run(desk, _book(_wiggle(20)))
    sizes = {o.quantity.as_decimal() for o in engine.cache.orders()}
    expected = Decimal("1.999") if share else SIZE
    assert sizes == {expected}
    if share and rule == "grid_mm":
        assert desk.bound == 3 * expected
    if share and rule == "inventory_skew":
        assert desk.max_inventory == 3 * expected
