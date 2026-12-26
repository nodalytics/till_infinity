"""`grid_mm`'s two inventory guards on simulated spot: a falling coin stops the buying, and a
loss past the limit sells the coin out and keeps the desk off it.

Prices move in 1% steps every four seconds, which sweep a side of the 0.2%-spaced grid at
once. Trims and restocks go at market so each run settles in a few seconds.
"""

from __future__ import annotations

import pytest
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType
from test_rules_mm import T0, _resting, _sides, _spot_grid, _spot_grid_run, _wiggle

from till_infinity.strategies.mm import _quoting
from till_infinity.strategies.mm.grid_mm import GridMm

NS = 1_000_000_000


@pytest.fixture(autouse=True)
def loss_file(tmp_path, monkeypatch):
    path = tmp_path / "mm-loss-out.json"
    monkeypatch.setenv("TILL_MM_LOSS_OUT", str(path))
    return path


@pytest.fixture(autouse=True)
def _unphased(monkeypatch):
    """These scenarios are timed to the second a snapshot lands, so each desk's timer fires on
    those seconds; `test_mm_amend_rate.py` covers the phase."""
    from till_infinity.strategies.mm import _quoting

    monkeypatch.setattr(_quoting, "phase_ns", lambda strategy, interval_ns: 0)


def _desk(**fields):
    return _spot_grid(rebalance_wait_seconds=None, **fields)


def _path(falls: int, rises: tuple[float, ...] = (), tail: int = 40) -> list[float]:
    """Still for 20 s, `falls` 1% steps four seconds apart, 20 s flat, then each of `rises`."""
    mids = _wiggle(20)
    for s in range(4 * falls):
        mids.append(mids[-1] * 0.99 if s % 4 == 0 else mids[-1])
    mids += [mids[-1]] * 20
    for s in range(4 * len(rises)):
        mids.append(mids[-1] * (1 + rises[s // 4]) if s % 4 == 0 else mids[-1])
    return mids + [mids[-1]] * tail


def _quotes_at(engine, second: int):
    return _sides([o for o in _resting(engine, second) if GridMm._quote(o)])


def _tagged(engine, tag: str):
    return [o for o in engine.cache.orders() if tag in (o.tags or [])]


def _creep() -> list[float]:
    """Three 1% steps, then 0.1% steps from 32 s: the first passes the 3% trip and is too
    small to reach a bid, so bids are resting when it trips. 3.9% down in all."""
    mids = _path(3, tail=0)[:32]
    for s in range(40):
        mids.append(mids[-1] * 0.999 if s % 4 == 0 else mids[-1])
    return mids + [mids[-1]] * 30


def test_a_four_percent_fall_pulls_the_bids_and_keeps_the_asks():
    """At 32 s the mid passes 3% under its hour's high: the three bids resting at 30 s are
    cancelled unfilled and none goes up again down to 3.9%, while three asks keep resting to
    drain the stock. With the guard off - the control - the same path rests bids to the end,
    so their absence is the guard and not the inventory bound."""
    mids = _creep()
    guarded = _desk()
    engine = _spot_grid_run(guarded, mids, btc=0)
    assert guarded.counts["fall_guard"] == 1
    bids, asks = _quotes_at(engine, 30)
    assert len(bids) == 3, "no bid rested before the trip, so none could be pulled"
    pulled = [o for o in _resting(engine, 30) if GridMm._quote(o) and o.side == OrderSide.BUY]
    assert all(o.status == OrderStatus.CANCELED and o.filled_qty == 0 for o in pulled)
    for second in range(34, len(mids) - 2):
        bids, asks = _quotes_at(engine, second)
        assert (len(bids), len(asks)) == (0, 3), second

    off = _desk(guard_drop=None)
    engine = _spot_grid_run(off, mids, btc=0)
    assert off.counts["fall_guard"] == 0
    assert _quotes_at(engine, len(mids) - 3)[0], "with no guard the bids rest after the fall"


def test_a_two_percent_fall_changes_nothing():
    """2% is under the 3% trip: every order the guarded desk sends - side, price, time and
    fill - is the order an unguarded desk sends on the same path. The 4% fall above is the
    control that the guard was live."""

    def orders(strategy):
        engine = _spot_grid_run(strategy, _path(2), btc=0)
        return [
            (o.side, o.order_type, getattr(o, "price", None), o.ts_init, o.status, o.filled_qty)
            for o in engine.cache.orders()
        ]

    guarded = _desk()
    assert orders(guarded) == orders(_desk(guard_drop=None))
    assert guarded.counts["fall_guard"] == 0


@pytest.mark.parametrize(("rises", "released"), [(3, True), (2, False)], ids=["3pct", "2pct"])
def test_the_guard_releases_once_the_price_recovers(rises, released):
    """After a 3.9% fall, three 1% rises bring the mid 1.0% under its high, inside the 2%
    release, and the bids rest again. Two rises - the control - leave it 2.01% under: past
    the release, so the bids stay off. A guard that released at its 3% trip would not tell
    these apart."""
    mids = _path(4, (0.01,) * rises)
    strategy = _desk()
    engine = _spot_grid_run(strategy, mids, btc=0)
    assert strategy.counts["fall_guard"] == 1
    assert strategy.counts["fall_guard_released"] == int(released)
    bids, _ = _quotes_at(engine, len(mids) - 3)
    assert bool(bids) == released


def test_a_desk_sold_out_while_the_guard_is_on_does_not_restock():
    """After a 4.9% fall a 2.7% bounce in 0.3% steps fills every ask while the mid stays
    2.3% under its high. The stock is gone and the guard is on, so no restock buys. With the
    guard off - the control - the same bounce restocks with a rebalance buy."""
    mids = _path(5, (0.003,) * 9)
    guarded = _desk()
    engine = _spot_grid_run(guarded, mids, btc=0)
    assert guarded.fall.on
    assert guarded.stock.ask_qty(mids[-1]) == 0, "the asks never sold the stock out"
    assert _tagged(engine, "MM_REBALANCE_BUY") == []
    late = (T0 + 34) * NS
    assert not [o for o in engine.cache.orders() if o.side == OrderSide.BUY and o.ts_init > late]

    off = _desk(guard_drop=None)
    engine = _spot_grid_run(off, mids, btc=0)
    assert _tagged(engine, "MM_REBALANCE_BUY"), "the bounce left nothing to restock"


def _sold_out(engine):
    """Market sells with no `MM_` tag: `close_all`'s, which is how the limit sells out."""
    return [
        o
        for o in engine.cache.orders()
        if o.side == OrderSide.SELL and o.order_type == OrderType.MARKET and not o.tags
    ]


@pytest.mark.parametrize(
    ("fraction", "trips"), [(1e-4, True), (1e-3, False)], ids=["over", "under"]
)
def test_past_the_loss_limit_the_desk_sells_out_and_stops_quoting(fraction, trips):
    """A 2% fall costs the desk about $300 on its stock and filled bids. At 1e-4 of the
    1,000,000 USDT it sized from, a $100 limit, it cancels every quote, sells the coin at
    market and quotes nothing more. At 1e-3, $1,000 - the control - it keeps quoting."""
    mids = _path(2)
    strategy = _desk(guard_drop=None, loss_limit_fraction=fraction)
    engine = _spot_grid_run(strategy, mids, btc=0)
    assert strategy.loss.base == 1_000_000.0
    if not trips:
        assert strategy.counts["loss_limit"] == 0
        assert _sold_out(engine) == []
        assert any(_quotes_at(engine, len(mids) - 3))
        return
    assert strategy.counts["loss_limit"] == 1
    sells = _sold_out(engine)
    assert sells
    assert all(o.status == OrderStatus.FILLED for o in sells)
    assert strategy.stock.held() == 0
    tripped = min(o.ts_init for o in sells)
    assert not [o for o in engine.cache.orders() if o.ts_init > tripped and o not in sells]
    assert all(o.ts_last <= tripped for o in engine.cache.orders() if GridMm._quote(o))


@pytest.mark.parametrize(("cooloff", "back"), [(86400.0, False), (60.0, True)], ids=["day", "60s"])
def test_no_re_entry_during_the_cooloff(cooloff, back):
    """Sold out by the limit, the desk sits 300 still seconds out: no stock bought, nothing
    quoted. With a 60 s cool-off - the control - it buys its stock again and quotes, so the
    quiet is the cool-off and not a desk that could not quote."""
    mids = _path(2, tail=300)
    strategy = _desk(guard_drop=None, loss_limit_fraction=1e-4, loss_cooloff_seconds=cooloff)
    engine = _spot_grid_run(strategy, mids, btc=0)
    assert strategy.counts["loss_limit"] == 1
    tripped = min(o.ts_init for o in _sold_out(engine))
    after = [o for o in engine.cache.orders() if o.ts_init > tripped and o not in _sold_out(engine)]
    assert bool([o for o in after if o.side == OrderSide.BUY]) == back
    assert any(_quotes_at(engine, len(mids) - 3)) == back


def test_a_restarted_desk_sits_out_the_cooloff(loss_file):
    """The trip is kept in `TILL_MM_LOSS_OUT`, so a fresh desk on the coin - a restart, or the
    scan adding it again - quotes nothing. With that record gone - the control - the same
    fresh desk buys its stock and quotes."""
    first = _desk(guard_drop=None, loss_limit_fraction=1e-4)
    _spot_grid_run(first, _path(2), btc=0)
    assert first.counts["loss_limit"] == 1
    assert "BTCUSDT.BINANCE" in _quoting.loss_outs()

    engine = _spot_grid_run(_desk(guard_drop=None, loss_limit_fraction=1e-4), _wiggle(60), btc=0)
    assert engine.cache.orders() == []

    loss_file.unlink()
    engine = _spot_grid_run(_desk(guard_drop=None, loss_limit_fraction=1e-4), _wiggle(60), btc=0)
    assert _tagged(engine, "MM_STOCK")
    assert any(_quotes_at(engine, 55))


@pytest.mark.parametrize("guard", [0.03, None], ids=["guarded", "unguarded"])
def test_a_cooloff_ending_on_a_falling_coin_does_not_restock(guard):
    """The limit trips on the first 1% step and the coin goes on to 3.9% down inside the
    60 s cool-off. The guard was not read while the desk sat out, so it is read again on
    the tick the cool-off ends, before any restock: no buy follows the sell-out. Unguarded
    - the control - the same desk restocks once the cool-off ends."""
    mids = _path(4, tail=100)
    strategy = _desk(guard_drop=guard, loss_limit_fraction=1e-4, loss_cooloff_seconds=60.0)
    engine = _spot_grid_run(strategy, mids, btc=0)
    assert strategy.counts["loss_limit"] == 1
    tripped = min(o.ts_init for o in _sold_out(engine))
    assert tripped < (T0 + 30) * NS, "the limit tripped after the fall, so it ended outside it"
    buys = [o for o in engine.cache.orders() if o.side == OrderSide.BUY and o.ts_init > tripped]
    assert bool(buys) == (guard is None)


@pytest.mark.parametrize("falls", [2, 0], ids=["fall", "still"])
def test_a_paused_desk_still_trips_the_loss_limit(falls):
    """An idle pause keeps the stock and rests no quote. A 2% fall during the pause loses
    past the $100 limit, and the desk sells out though paused. Still - the control - it
    stays paused, holding its stock."""
    mids = _wiggle(40) + _path(falls)[20:]
    strategy = _desk(
        guard_drop=None,
        loss_limit_fraction=1e-4,
        idle_requote_seconds=10.0,
        idle_requotes_before_pause=1,
        idle_pause_seconds=1000.0,
    )
    engine = _spot_grid_run(strategy, mids, btc=0)
    assert strategy.counts["idle_pauses"] == 1
    paused = (T0 + 30) * NS
    assert not [o for o in engine.cache.orders() if GridMm._quote(o) and o.ts_last > paused]
    assert strategy.counts["loss_limit"] == int(falls > 0)
    assert bool(_sold_out(engine)) == (falls > 0)
    assert (strategy.stock.held() == 0) == (falls > 0)
