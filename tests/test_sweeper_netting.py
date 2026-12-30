"""The sweeper on a NETTING spot venue, in a backtest: Bybit spot is one, Deriv and MT5 are not.

A NETTING engine accepts an order's position id only as `{instrument}-{own strategy id}`, so a
close naming another desk's position is denied before it reaches the venue. A stopped market
maker's coins were left that way, the close denied and retried every second.
"""

from __future__ import annotations

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderStatus
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy

from till_infinity.strategies._sweep import Sweeper, SweeperConfig

SPOT = TestInstrumentProvider.btcusdt_binance()


class HolderConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId


class Holder(Strategy):
    """Buys one lot on its second quote; the sweeper is not told it runs, so it is stale."""

    def on_start(self) -> None:
        self.seen = 0
        self.subscribe_quote_ticks(self.config.instrument_id)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.seen += 1
        if self.seen == 2:
            self.submit_order(
                self.order_factory.market(
                    self.config.instrument_id, OrderSide.BUY, SPOT.make_qty(0.5)
                )
            )


def _ticks(n: int) -> list[QuoteTick]:
    ns = [(i + 1) * 1_000_000_000 for i in range(n)]
    bid, ask, size = SPOT.make_price(10_000.0), SPOT.make_price(10_001.0), SPOT.make_qty(100)
    return [QuoteTick(SPOT.id, bid, ask, size, size, t, t) for t in ns]


def _swept(tmp_path, ticks: int = 8, **config) -> BacktestEngine:
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    engine.add_venue(
        venue=SPOT.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=[Money(1_000_000, USDT)],
    )
    engine.add_instrument(SPOT)
    engine.add_data(_ticks(ticks))
    engine.add_strategy(Holder(HolderConfig(instrument_id=SPOT.id, order_id_tag="MM")))
    sweeper = Sweeper(
        SweeperConfig(
            order_id_tag="BOOK", every_seconds=1, flag=str(tmp_path / "close-all"), **config
        )
    )
    engine.add_strategy(sweeper)
    engine.run()
    return engine


def _closes(engine: BacktestEngine) -> list:
    return [o for o in engine.cache.orders() if str(o.strategy_id) == "Sweeper-BOOK"]


def test_a_stopped_desk_s_spot_position_is_closed_on_a_netting_venue(tmp_path):
    """The sweeper's sell fills against the holder's position, which the cache then shows
    closed. The control is the engine's own OMS for the sweeper: every close is denied."""
    engine = _swept(tmp_path)
    (position,) = engine.cache.positions()
    assert str(position.strategy_id) == "Holder-MM"
    assert position.is_closed
    assert [o.status for o in _closes(engine)] == [OrderStatus.FILLED]

    control = _swept(tmp_path, oms_type=None)
    assert control.cache.positions()[0].is_open
    denied = [o for o in _closes(control) if o.status == OrderStatus.DENIED]
    assert denied
    assert len(denied) == len(_closes(control))
    assert "NETTING" in str(denied[0].events[-1].reason)


def test_a_structural_denial_rests_the_position_instead_of_retrying_each_second(tmp_path):
    """Found in prod: 1,495 denials in 30 minutes, each requeued a second later. Denied, the
    close is not sent again inside the back-off; with no back-off, the control, it is."""
    rested = _closes(_swept(tmp_path, ticks=30, oms_type=None))
    assert len(rested) == 1
    retried = _closes(_swept(tmp_path, ticks=30, oms_type=None, backoff_minutes=0.0))
    assert len(retried) > 10


def test_a_position_on_a_venue_with_no_client_is_left_and_nothing_is_sent(tmp_path):
    """Found in prod: two Deriv positions of a retired rule were swept after every restart,
    with Deriv no longer connected, and the engine logged `no execution client found`. The
    control names the position's own venue among the connected ones, and the close fills."""
    left = _swept(tmp_path, venues=("BYBIT",))
    assert left.cache.positions()[0].is_open
    assert _closes(left) == []

    control = _swept(tmp_path, venues=("BYBIT", "BINANCE"))
    assert control.cache.positions()[0].is_closed
    assert [o.status for o in _closes(control)] == [OrderStatus.FILLED]
