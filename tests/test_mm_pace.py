"""Every spot market maker starting at once must stay under the risk engine's submit rate.

Past `RISK_ORDER_RATE` Nautilus's throttler drops a SubmitOrder outright ("Dropped
SubmitOrder"), and a restart starts every desk on the same tick: ten grids of six rungs
plus their stock orders is seventy submits in one second against ten allowed.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from nautilus_trader.model.enums import OrderSide, OrderStatus
from nautilus_trader.model.identifiers import InstrumentId
from test_rules_mm import SIZE, _book, _wiggle

from till_infinity.strategies.mm import _quoting
from till_infinity.strategies.mm._quoting import Pace
from till_infinity.strategies.mm.grid_mm import GridMm, GridMmConfig

RATE = "10/00:00:01"
NS = 1_000_000_000


@pytest.fixture(autouse=True)
def _rate(monkeypatch):
    monkeypatch.setenv("RISK_ORDER_RATE", RATE)
    monkeypatch.setattr(_quoting, "_PACES", {})


def _desks(n: int) -> list[GridMm]:
    return [
        GridMm(
            GridMmConfig(
                instrument_id=InstrumentId.from_str("BTCUSDT.BINANCE"),
                trade_size=SIZE,
                max_inventory=Decimal("1"),
                num_levels=3,
                vol_window=5,
                step_vol_multiplier=0.0,
                close_positions_on_stop=False,
                order_id_tag=f"P{i}",
            )
        )
        for i in range(n)
    ]


def _start(desks: list[GridMm], seconds: int = 60):
    """`desks` started together on BTCUSDT spot, the engine's throttler at `RATE`."""
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig, RiskEngineConfig
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import AccountType, BookType, OmsType
    from nautilus_trader.model.objects import Money
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    inst = TestInstrumentProvider.btcusdt_binance()
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id="TEST-001",
            logging=LoggingConfig(log_level="ERROR"),
            risk_engine=RiskEngineConfig(max_order_submit_rate=RATE),
        )
    )
    engine.add_venue(
        venue=inst.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=[Money(100_000_000, USDT)],
        book_type=BookType.L2_MBP,
    )
    engine.add_instrument(inst)
    engine.add_data(_book(_wiggle(seconds), inst=inst))
    for desk in desks:
        engine.add_strategy(desk)
    engine.run()
    return engine


def _busiest_second(engine) -> int:
    """The most orders submitted in any one-second window."""
    at = sorted(o.ts_init for o in engine.cache.orders())
    return max((sum(1 for t in at[i:] if t - s < NS) for i, s in enumerate(at)), default=0)


@pytest.mark.parametrize("n", [10, 25])
def test_a_start_with_many_desks_stays_under_the_submit_rate(n):
    """Ten and twenty-five desks start on one tick: no second carries more than the pace's
    six submits, none is denied, and every desk ends with its six rungs resting."""
    desks = _desks(n)
    engine = _start(desks)
    denied = [o for o in engine.cache.orders() if o.status == OrderStatus.DENIED]
    assert denied == []
    assert _busiest_second(engine) <= 6
    assert all(desk.counts["requoted"] > 0 for desk in desks)
    at = (_book(_wiggle(60))[-1].ts_init) - 2 * NS
    for desk in desks:
        rungs = [
            o for o in engine.cache.orders(strategy_id=desk.id)
            if o.is_post_only and not o.tags and o.ts_init <= at < o.ts_last
        ]  # fmt: skip
        assert len(rungs) == 6, f"{desk.id} rests {len(rungs)} rungs"


def test_one_order_a_side_makers_share_the_same_pace():
    """`Quoter` desks - inventory_skew here, twenty of them - draw on the same window, so a
    start sends no more than six a second and the engine denies none."""
    from test_rules_mm import _skew_config

    from till_infinity.strategies.mm.inventory_skew import InventorySkew

    desks = [
        InventorySkew(
            _skew_config(
                instrument_id=InstrumentId.from_str("BTCUSDT.BINANCE"),
                order_id_tag=f"S{i}",
                quote_interval_seconds=1,
            )
        )
        for i in range(20)
    ]
    engine = _start(desks)
    assert [o for o in engine.cache.orders() if o.status == OrderStatus.DENIED] == []
    assert _busiest_second(engine) <= 6
    assert all(d._quoter.submitted[OrderSide.SELL] > 0 for d in desks)


def test_without_the_pace_a_start_is_throttled(monkeypatch):
    """The control: with every submit granted, ten desks starting together pass the
    engine's ten a second and it denies the excess - the production log's dropped orders."""
    monkeypatch.setattr(Pace, "take", lambda self, n, now, keep=0: n)
    engine = _start(_desks(10))
    denied = [o for o in engine.cache.orders() if o.status == OrderStatus.DENIED]
    assert denied
    assert _busiest_second(engine) > 10


@pytest.mark.parametrize(
    ("taken", "n", "granted"),
    [(0, 6, 6), (1, 6, 0), (0, 9, 6), (4, 9, 2), (6, 1, 0)],
    ids=["free", "whole-grid-waits", "over-limit-gets-all-free", "over-limit-partial", "full"],
)
def test_a_grid_goes_up_whole_or_waits(taken, n, granted):
    """A batch that fits the window goes whole or not at all, so a grid is not left with one
    side; a batch larger than the window takes what is free rather than waiting forever."""
    pace = Pace(6, NS)
    assert pace.take(taken, 0) == taken
    assert pace.take(n, 1) == granted


def test_the_window_frees_a_second_later():
    """A full window refuses at once and grants again an interval after its first submit."""
    pace = Pace(6, NS)
    assert pace.take(6, 0) == 6
    assert pace.take(1, NS - 1) == 0
    assert pace.take(1, NS) == 1


def test_the_pace_is_a_share_of_the_engine_s_rate(monkeypatch):
    """Read from the variable the risk engine is configured from; 60% of 10 a second is 6."""
    from types import SimpleNamespace

    assert _quoting.pace(SimpleNamespace(trader_id="A")).limit == 6
    monkeypatch.setenv("RISK_ORDER_RATE", "50/00:00:02")
    monkeypatch.setattr(_quoting, "_PACES", {})
    found = _quoting.pace(SimpleNamespace(trader_id="A"))
    assert (found.limit, found.interval_ns) == (30, 2 * NS)


def test_each_node_has_its_own_window():
    """Desks on one node share a window; a second node under the same trader id - another
    backtest in this process, at the same simulated times - must not inherit a full one."""
    from types import SimpleNamespace

    one, other = object(), object()
    first = _quoting.pace(SimpleNamespace(trader_id="T", cache=one))
    assert first.take(6, 0) == 6
    assert _quoting.pace(SimpleNamespace(trader_id="T", cache=one)) is first
    assert _quoting.pace(SimpleNamespace(trader_id="T", cache=other)).take(6, 0) == 6
