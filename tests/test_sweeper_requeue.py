"""A sweeper close that has ended frees its position to be closed again.

`Pacer.sent` maps each close in flight to its position, and `add` refuses a position
found there so one close is never sent twice. Only a denial ever removed an entry, so a
position swept once could never be queued again: a NETTING position reopening under the
same id stayed open, and so did one whose close the venue rejected or expired.
"""

from __future__ import annotations

from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.config import LoggingConfig, StrategyConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, OrderStatus
from nautilus_trader.model.identifiers import InstrumentId, PositionId, TradeId, TraderId
from nautilus_trader.model.objects import Money
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.trading.strategy import Strategy

from till_infinity.strategies._sweep import Sweeper, SweeperConfig

SPOT = TestInstrumentProvider.btcusdt_binance()
WHY = "asked by the basket"
NS = 1_000_000_000


class BuyerConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId
    #: The quote counts on which it buys one lot.
    buys: tuple[int, ...] = (2,)


class Buyer(Strategy):
    """A desk the sweeper is not told runs, so each position it opens is stale."""

    def on_start(self) -> None:
        self.seen = 0
        self.subscribe_quote_ticks(self.config.instrument_id)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.seen += 1
        if self.seen in self.config.buys:
            self.submit_order(
                self.order_factory.market(
                    self.config.instrument_id, OrderSide.BUY, SPOT.make_qty(0.5)
                )
            )


def _swept(tmp_path, buys: tuple[int, ...], ticks: int = 12) -> BacktestEngine:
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
    bid, ask, size = SPOT.make_price(10_000.0), SPOT.make_price(10_001.0), SPOT.make_qty(100)
    engine.add_data(
        [QuoteTick(SPOT.id, bid, ask, size, size, (i + 1) * NS, (i + 1) * NS) for i in range(ticks)]
    )
    engine.add_strategy(Buyer(BuyerConfig(instrument_id=SPOT.id, order_id_tag="MM", buys=buys)))
    engine.add_strategy(
        Sweeper(SweeperConfig(order_id_tag="BOOK", every_seconds=1, flag=str(tmp_path / "f")))
    )
    engine.run()
    return engine


def _filled_closes(engine: BacktestEngine) -> int:
    return sum(
        str(o.strategy_id) == "Sweeper-BOOK" and o.status == OrderStatus.FILLED
        for o in engine.cache.orders()
    )


class TestReopened:
    def test_a_netting_position_reopened_after_a_sweep_is_swept_again(self, tmp_path) -> None:
        """The second open reuses the position id the first close filled against; it was
        left open because that filled close never left `sent`."""
        engine = _swept(tmp_path, buys=(2, 6))
        (position,) = engine.cache.positions()
        assert position.is_closed
        assert _filled_closes(engine) == 2

    def test_the_control_one_open_is_swept_once(self, tmp_path) -> None:
        engine = _swept(tmp_path, buys=(2,))
        assert engine.cache.positions()[0].is_closed
        assert _filled_closes(engine) == 1


class Desk:
    """A running sweeper on a test clock, one close of `P-1` sent and not yet answered."""

    def __init__(self, backoff_minutes: float = 10.0) -> None:
        cache = Cache(database=None)
        cache.add_instrument(SPOT)
        self.clock = TestClock()
        self.clock.set_time(NS)
        msgbus = MessageBus(trader_id=TraderId("TEST-001"), clock=self.clock)
        portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=self.clock)
        self.sweeper = Sweeper(SweeperConfig(order_id_tag="BOOK", backoff_minutes=backoff_minutes))
        self.sweeper.register(TraderId("TEST-001"), portfolio, msgbus, cache, self.clock)
        self.sweeper.start()
        self.position = PositionId("P-1")
        self.order = self.sweeper.order_factory.market(SPOT.id, OrderSide.SELL, SPOT.make_qty(1))
        self.pacer = self.sweeper.pacer
        self.pacer.sent[self.order.client_order_id] = (self.position, WHY)

    def queued(self) -> bool:
        self.pacer.add(self.position, WHY, self.clock.timestamp_ns())
        return self.position in self.pacer.waiting


class TestEnded:
    def test_while_the_close_is_in_flight_the_position_is_not_queued_twice(self) -> None:
        """The control for the three below: an accepted close has not ended."""
        desk = Desk()
        desk.sweeper.on_order_accepted(TestEventStubs.order_accepted(desk.order))
        assert not desk.queued()

    def test_an_expired_close_frees_the_position(self) -> None:
        desk = Desk()
        desk.sweeper.on_order_expired(TestEventStubs.order_expired(desk.order))
        assert desk.queued()

    def test_a_canceled_close_frees_the_position(self) -> None:
        desk = Desk()
        desk.sweeper.on_order_canceled(TestEventStubs.order_canceled(desk.order))
        assert desk.queued()

    def test_a_rejected_close_rests_for_the_back_off_then_queues(self) -> None:
        """A rejection recurs on retry, as a structural denial does, so it rests the same way;
        with no back-off it queues at once."""
        desk = Desk()
        desk.sweeper.on_order_rejected(TestEventStubs.order_rejected(desk.order))
        assert not desk.pacer.sent
        assert not desk.queued()
        desk.clock.set_time(NS + 11 * 60 * NS)
        assert desk.queued()
        at_once = Desk(backoff_minutes=0.0)
        at_once.sweeper.on_order_rejected(TestEventStubs.order_rejected(at_once.order))
        assert at_once.queued()

    def test_a_close_of_another_strategy_s_order_is_ignored(self) -> None:
        """An order the pacer never sent leaves `sent` alone."""
        desk = Desk()
        other = desk.sweeper.order_factory.market(SPOT.id, OrderSide.SELL, SPOT.make_qty(1))
        desk.sweeper.on_order_expired(TestEventStubs.order_expired(other))
        assert desk.order.client_order_id in desk.pacer.sent
        assert not desk.queued()

    def test_a_partial_fill_stays_in_flight_and_the_last_fill_frees_it(self) -> None:
        """Half filled, the close is still working; filled in full, it has ended."""
        desk = Desk()
        desk.sweeper.cache.add_order(desk.order)
        for event in (
            TestEventStubs.order_submitted(desk.order),
            TestEventStubs.order_accepted(desk.order),
        ):
            desk.order.apply(event)
        half = TestEventStubs.order_filled(desk.order, SPOT, last_qty=SPOT.make_qty(0.5))
        desk.order.apply(half)
        desk.sweeper.on_order_filled(half)
        assert not desk.queued()
        rest = TestEventStubs.order_filled(
            desk.order, SPOT, trade_id=TradeId("T-2"), last_qty=SPOT.make_qty(0.5)
        )
        desk.order.apply(rest)
        desk.sweeper.on_order_filled(rest)
        assert desk.queued()
