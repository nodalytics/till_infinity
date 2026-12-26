"""A restart keeps a spot market maker's stock: the node stopping cancels the quotes and
leaves the coin, and the desk that starts next on it quotes from the coin it holds.

Selling at every stop and buying back at every start cost the spread and two fees on each
coin per restart. A desk leaving the universe, a loss limit and a desk stopped alone still
sell; each of those is the control beside the test that keeps the coin.
"""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from nautilus_trader.model.enums import OrderSide, OrderType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from test_rules_mm import SIZE, _book, _wiggle

from till_infinity.risk.universe import roster
from till_infinity.strategies.mm._quoting import LossLimit
from till_infinity.strategies.mm.grid_mm import GridMm, GridMmConfig
from till_infinity.utils.shutdown import Shutdown

INST = TestInstrumentProvider.btcusdt_binance()


def _grid() -> GridMm:
    return GridMm(
        GridMmConfig(
            instrument_id=InstrumentId.from_str("BTCUSDT.BINANCE"),
            trade_size=SIZE,
            max_inventory=Decimal("1"),
            num_levels=3,
            vol_window=5,
            step_vol_multiplier=0.0,
            close_positions_on_stop=True,
        )
    )


def _run(
    strategy,
    *,
    node_stops: bool,
    btc: Decimal = Decimal(0),
    usdt: Decimal = Decimal(1_000_000),
    kept=(),
    leaving=False,
    ghosts=(),
):
    """`strategy` on BTCUSDT spot for 30 s. The engine's end is `Trader.stop`; with
    `node_stops` the `Shutdown` actor is registered, as `live._actors` registers it."""
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import BTC, USDT
    from nautilus_trader.model.enums import AccountType, BookType, OmsType
    from nautilus_trader.model.objects import Money

    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(log_level="ERROR"))
    )
    balances = [Money(usdt, USDT)] + ([Money(btc, BTC)] if btc else [])
    engine.add_venue(
        venue=INST.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=balances,
        book_type=BookType.L2_MBP,
    )
    engine.add_instrument(INST)
    engine.add_data(_book(_wiggle(30), inst=INST))
    if node_stops:
        engine.add_actor(Shutdown())
    engine.add_strategy(strategy)
    for position in kept:
        engine.cache.add_position(position, OmsType.NETTING)
    for order in ghosts:
        engine.cache.add_order(order)
        engine.cache.update_order(order)
    if leaving:
        roster.mark_leaving(engine.cache, [str(strategy.id)])
    engine.run()
    return engine


def _market(engine, side: OrderSide) -> list:
    return [o for o in engine.cache.orders() if o.order_type == OrderType.MARKET and o.side == side]


def _stocked() -> tuple[list, dict, Decimal]:
    """A first run that stocked and was stopped with the node: its position, the wallet it
    left - as `_run` keywords - and its quote size."""
    from nautilus_trader.model.currencies import USDT

    first = _grid()
    engine = _run(first, node_stops=True)
    kept = engine.cache.positions_open()
    assert len(kept) == 1, "the first run never bought its stock"
    cash = engine.portfolio.account(INST.id.venue).balance_total(USDT).as_decimal()
    return kept, {"btc": kept[0].quantity.as_decimal(), "usdt": cash}, first.stock.size


@pytest.mark.parametrize("node_stops", [True, False], ids=["node-stops", "desk-stopped-alone"])
def test_a_node_stopping_cancels_the_quotes_and_keeps_the_coin(node_stops):
    """The node stopping: every quote is cancelled and no sell is sent. A desk stopped alone -
    removed by the controller, or by the operator - still sells what it holds."""
    engine = _run(_grid(), node_stops=node_stops)
    assert engine.cache.orders_open() == []
    assert any(o.side == OrderSide.SELL for o in engine.cache.orders()), "no ask ever rested"
    sold = _market(engine, OrderSide.SELL)
    assert (sold == []) is node_stops
    held = engine.cache.positions_open()
    assert bool(held) is node_stops


def test_a_desk_starting_on_coin_it_kept_quotes_from_it_without_buying():
    """The next start takes the kept position as its stock: no stock order of either kind and
    no market order, the grid on both sides, and the loss limit counting the kept coin. The
    quote size is the first run's: sized from the free cash alone, which the stock lowered,
    it came out 1% smaller here; on demo it lost the third bid beside the kept coin."""
    kept, wallet, size = _stocked()
    held = wallet["btc"]
    strategy = _grid()
    engine = _run(strategy, node_stops=True, **wallet, kept=kept)
    tagged = [o for o in engine.cache.orders() if any(t.startswith("MM_") for t in o.tags or [])]
    assert tagged == []
    assert _market(engine, OrderSide.BUY) == []
    assert _market(engine, OrderSide.SELL) == []
    assert abs(strategy.stock.size / size - 1) < Decimal("0.001"), "fees and the touch, not 1%"
    rungs = [o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT]
    assert {o.side for o in rungs} == {OrderSide.BUY, OrderSide.SELL}
    assert sum(o.side == OrderSide.SELL for o in rungs) == 3
    assert strategy.loss is not None
    assert Decimal(str(strategy.loss.coin)) == held


def _ghost(strategy_id) -> object:
    """An ask the cache holds as working and the venue does not: its cancel was sent as the
    node stopped and the disconnect cut off the confirmation."""
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.model.identifiers import AccountId, ClientOrderId, TraderId
    from nautilus_trader.test_kit.stubs.events import TestEventStubs

    factory = OrderFactory(TraderId("TEST-001"), strategy_id, TestClock())
    order = factory.limit(
        INST.id,
        OrderSide.SELL,
        INST.make_qty(Decimal("0.05")),
        INST.make_price(60_000.0),
        client_order_id=ClientOrderId("GHOST-1"),
    )
    account = AccountId("BINANCE-001")
    order.apply(TestEventStubs.order_submitted(order, account_id=account))
    order.apply(TestEventStubs.order_accepted(order, account_id=account))
    return order


@pytest.mark.parametrize("ghost", [True, False], ids=["stale-order", "none"])
def test_a_desk_cancels_what_the_cache_kept_working_before_it_quotes(ghost):
    """On demo the restarted desk read six such quotes as working: it amended them, counted
    their asks against its coin and rested no ask for two minutes. It cancels them on start,
    before its first quote; with none kept - the control - it sends no cancel then."""
    kept, wallet, _ = _stocked()
    strategy = _grid()
    sent: list[int] = []
    cancel_all = strategy.cancel_all_orders

    def recorded(instrument_id, *args, **kwargs):
        sent.append(strategy.clock.timestamp_ns())
        cancel_all(instrument_id, *args, **kwargs)

    # The backtest venue never saw the ghost, so the order cannot show it was asked to go.
    strategy.cancel_all_orders = recorded
    stale = [_ghost(kept[0].strategy_id)] if ghost else []
    engine = _run(strategy, node_stops=True, **wallet, kept=kept, ghosts=stale)
    first = min(o.ts_init for o in engine.cache.orders() if o not in stale)
    assert any(at <= first for at in sent) is ghost


def test_a_kept_coin_whose_desk_is_leaving_is_sold_at_start():
    """A coin the mm scan dropped while the node was down is rebuilt leaving, and its desk
    sells the whole holding at market; it quotes nothing."""
    kept, wallet, _ = _stocked()
    held = wallet["btc"]
    engine = _run(_grid(), node_stops=True, **wallet, kept=kept, leaving=True)
    sold = _market(engine, OrderSide.SELL)
    assert sum(o.filled_qty.as_decimal() for o in sold) == held
    assert [o for o in engine.cache.orders() if o.order_type == OrderType.LIMIT] == []


def _fill(side: OrderSide, qty: str, px: float):
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.objects import Money

    return SimpleNamespace(
        order_side=side,
        last_qty=INST.make_qty(Decimal(qty)),
        last_px=INST.make_price(px),
        commission=Money(0, USDT),
    )


@pytest.mark.parametrize(
    ("events", "pnl"),
    [
        ([(OrderSide.BUY, "0.2", 50_000.0)], -200.0),
        ([(OrderSide.BUY, "0.2", 50_000.0), (OrderSide.SELL, "0.1", 49_000.0)], -200.0),
        ([(OrderSide.BUY, "0.2", 50_000.0), (OrderSide.SELL, "0.2", 40_000.0)], 0.0),
    ],
    ids=["held", "half-sold", "sold-out"],
)
def test_the_loss_limit_replays_the_kept_fills_until_a_sell_out(events, pnl):
    """0.2 BTC bought at 50,000 marks -200 at a 49,000 bid, whether held or half sold there.
    Sold out at 40,000 the count starts again: that loss was taken before the restart."""
    loss = LossLimit(INST, 0.01, 60.0)
    loss.replay([SimpleNamespace(events=[_fill(*e) for e in events])], 0)
    assert loss.pnl(49_000.0) == pytest.approx(pnl)


def test_the_node_registers_the_shutdown_marker(monkeypatch):
    """Without it on the node every stop reads as a desk stopped alone, and sells."""
    from till_infinity.node import live

    for name in ("CACHE_STORE_OFF", "CACHE_RETENTION_OFF", "STATUS_OFF", "ALERTS_OFF"):
        monkeypatch.setenv(name, "1")
    assert any(isinstance(a, Shutdown) for a in live._actors())


def test_a_restarted_node_clears_a_persisted_mark():
    """Redis keeps the cache across a restart, so a mark from the last stop must not survive
    the next start: every desk would then keep its coin on a removal."""
    from nautilus_trader.cache.cache import Cache

    from till_infinity.utils.shutdown import KEY, stopping

    cache = Cache(database=None)
    cache.add(KEY, b"1")
    assert stopping(cache)
    Shutdown.on_start(SimpleNamespace(cache=cache))
    assert not stopping(cache)


@pytest.mark.parametrize("ended", [True, False], ids=["cool-off-ended", "cool-off-running"])
def test_a_cool_off_that_ended_while_down_does_not_blind_the_kept_count(
    monkeypatch, tmp_path, ended
):
    """The coin's cool-off ran out while the node was down. Its entry is still in the file, and
    `out` clearing it on the first refresh zeroed the replayed count: the limit then read a held
    stock as flat and could not trip. Still running - the control - the desk stays out and
    sells the kept coin."""
    kept, wallet, _ = _stocked()
    path = tmp_path / "mm-loss-out.json"
    until = 1 if ended else 2**62
    path.write_text(json.dumps({str(INST.id): until}))
    monkeypatch.setenv("TILL_MM_LOSS_OUT", str(path))
    strategy = _grid()
    engine = _run(strategy, node_stops=True, **wallet, kept=kept)
    loss = strategy.loss
    assert loss is not None
    if ended:
        assert loss.until is None
        assert Decimal(str(loss.coin)) == wallet["btc"]
        loss.base = 100.0
        assert loss.tripped(strategy.clock.timestamp_ns(), 0.5 * float(kept[0].avg_px_open))
    else:
        assert loss.until == until
        assert _market(engine, OrderSide.SELL)
