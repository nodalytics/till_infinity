"""The account kill switch: stop entries at 5% below equity's peak, flatten at 7%, by hand reset.

Driven on a real bus, cache, portfolio, data engine and `RiskEngine`, with execution replaced
by two lists, so an entry is refused or passed by the same endpoint a strategy's submit reaches.
"""

from __future__ import annotations

import pytest
from nautilus_trader.accounting.factory import AccountFactory
from nautilus_trader.backtest.data_client import BacktestMarketDataClient
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import MessageBus, TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.config import DataEngineConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.data.engine import DataEngine
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.model.currencies import BTC, USDT
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, TradingState
from nautilus_trader.model.events import AccountState, OrderDenied, PositionClosed, PositionOpened
from nautilus_trader.model.identifiers import AccountId, ClientId, PositionId, StrategyId, TraderId
from nautilus_trader.model.objects import AccountBalance, Money
from nautilus_trader.model.position import Position
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.risk.engine import RiskEngine
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.node import live
from till_infinity.risk import account as switchmod
from till_infinity.risk.account import (
    AccountConfig,
    AccountGate,
    AccountGuard,
    AccountLimits,
)
from till_infinity.utils import topics

TRADER = TraderId("T-1")
ETH = TestInstrumentProvider.ethusdt_binance()
BTCUSDT = TestInstrumentProvider.btcusdt_binance()
NS = 1_000_000_000
START = 1_000 * NS


class FakeStore:
    """The general-object slot of `SqlCacheStore`, in memory."""

    def __init__(self) -> None:
        self.rows: dict[str, bytes] = {}

    def add(self, key: str, value: bytes, kind: str = "", ts: int = 0) -> None:
        self.rows[key] = value

    def load(self, key: str) -> bytes | None:
        return self.rows.get(key)


def _state(usdt: float, btc: float = 0.0, ts: int = START) -> AccountState:
    balances = [AccountBalance(Money(usdt, USDT), Money(0, USDT), Money(usdt, USDT))]
    if btc:
        balances.append(AccountBalance(Money(btc, BTC), Money(0, BTC), Money(btc, BTC)))
    return AccountState(
        account_id=AccountId("BINANCE-001"),
        account_type=AccountType.CASH,
        base_currency=None,
        reported=True,
        balances=balances,
        margins=[],
        info={},
        event_id=UUID4(),
        ts_event=ts,
        ts_init=ts,
    )


class Desk:
    """One Binance cash account holding 100,000 USDT, and the switch on it at 5% and 7%."""

    def __init__(self, tmp_path, store=None, stop=0.05, flatten=0.07, usdt=100_000.0, btc=0.0):
        self.clock = TestClock()
        self.clock.set_time(START)
        self.msgbus = MessageBus(trader_id=TRADER, clock=self.clock)
        self.cache = Cache()
        for inst in (ETH, BTCUSDT):
            self.cache.add_instrument(inst)
        self.portfolio = Portfolio(msgbus=self.msgbus, cache=self.cache, clock=self.clock)
        self.data = DataEngine(self.msgbus, self.cache, self.clock, DataEngineConfig())
        client = BacktestMarketDataClient(ClientId("BINANCE"), self.msgbus, self.cache, self.clock)
        self.data.register_client(client)
        self.data.start()
        client.start()
        self.account = AccountFactory.create(_state(usdt, btc))
        self.cache.add_account(self.account)
        self.risk = RiskEngine(
            portfolio=self.portfolio, msgbus=self.msgbus, cache=self.cache, clock=self.clock
        )
        self.risk.start()
        self.sent: list = []
        self.denied: list[OrderDenied] = []
        self.msgbus.register("ExecEngine.execute", self.sent.append)
        self.msgbus.register(
            "ExecEngine.process",
            lambda e: self.denied.append(e) if isinstance(e, OrderDenied) else None,
        )
        self.commands: list[dict] = []
        self.msgbus.subscribe(topics.COMMANDS, self.commands.append)
        self.flag = tmp_path / "account-reset"
        self.store = store if store is not None else FakeStore()
        self.guard = self._guard(stop, flatten)
        self.factory = OrderFactory(TRADER, StrategyId("Room-1"), self.clock)
        self._ids = 0

    def _guard(self, stop: float, flatten: float) -> AccountGuard:
        guard = AccountGuard(
            AccountConfig(
                venues=("BINANCE",),
                limits=AccountLimits(stop=stop, flatten=flatten),
                reset_flag=str(self.flag),
                component_id="AccountGuard",
            )
        )
        guard.register_base(self.portfolio, self.msgbus, self.cache, self.clock)
        guard.bind(self.risk, self.store)
        self.gate = AccountGate(guard, self.cache)
        self.gate.install(self.msgbus, self.risk)
        guard.start()
        return guard

    def restart(self) -> AccountGuard:
        """A new process on the same cache store; the old guard's gate leaves the endpoint."""
        self.unhook()
        self.clock.cancel_timer("account")
        lim = self.guard.cfg.limits
        self.guard = self._guard(lim.stop, lim.flatten)
        return self.guard

    def unhook(self) -> None:
        self.msgbus.deregister("RiskEngine.execute", self.gate)
        self.msgbus.register("RiskEngine.execute", self.risk.execute)

    def quote(self, inst, mid: float, at: int | None = None) -> None:
        at = self.clock.timestamp_ns() if at is None else at
        half = 0.5 * 10**-inst.price_precision
        self.data.process(
            QuoteTick(
                inst.id,
                inst.make_price(mid - half),
                inst.make_price(mid + half),
                inst.make_qty(1.0),
                inst.make_qty(1.0),
                at,
                at,
            )
        )

    def hold(self, qty: float = 10.0, entry: float = 1_000.0) -> Position:
        self._ids += 1
        order = self.factory.market(ETH.id, OrderSide.BUY, ETH.make_qty(qty))
        fill = TestEventStubs.order_filled(
            order,
            ETH,
            position_id=PositionId(f"P-{self._ids}"),
            last_px=ETH.make_price(entry),
            commission=Money(0, USDT),
        )
        position = Position(ETH, fill)
        self.cache.add_position(position, OmsType.NETTING)
        self.msgbus.publish(
            "events.position.Room-1", PositionOpened.create(position, fill, UUID4(), 0)
        )
        return position

    def sell(self, position: Position, price: float) -> None:
        order = self.factory.market(ETH.id, OrderSide.SELL, position.quantity)
        fill = TestEventStubs.order_filled(
            order,
            ETH,
            position_id=position.id,
            last_px=ETH.make_price(price),
            commission=Money(0, USDT),
        )
        position.apply(fill)
        self.cache.update_position(position)
        event = PositionClosed.create(position, fill, UUID4(), self.clock.timestamp_ns())
        self.msgbus.publish("events.position.Room-1", event)

    def tick(self, seconds: float = 10.0) -> None:
        self.clock.set_time(self.clock.timestamp_ns() + int(seconds * NS))
        self.guard.look()

    def entry(self, side: OrderSide = OrderSide.BUY, inst=ETH, reduce_only: bool = False):
        order = self.factory.market(inst.id, side, inst.make_qty(1.0), reduce_only=reduce_only)
        self.cache.add_order(order, None)
        self.msgbus.send(
            "RiskEngine.execute",
            SubmitOrder(
                trader_id=TRADER,
                strategy_id=StrategyId("Room-1"),
                order=order,
                command_id=UUID4(),
                ts_init=0,
            ),
        )
        return order

    def passed(self, order) -> bool:
        return any(getattr(c, "order", None) is order for c in self.sent)

    def refused(self, order) -> str:
        return next(
            (d.reason for d in self.denied if d.client_order_id == order.client_order_id), ""
        )


def _armed(desk: Desk, at: float = 1_000.0) -> Position:
    """Anchored at 100,000 with 10 ETH bought at 1,000: equity 100,000 at `at`."""
    desk.tick()
    assert desk.guard.switch.capital == 100_000.0
    position = desk.hold()
    desk.quote(ETH, at)
    desk.tick()
    return position


def test_it_stops_entries_at_five_percent_and_still_lets_an_exit_through(tmp_path):
    """The stop stage: an opening order is denied with the reading, counted and noted, and a
    reduce-only sale passes. ETH at 500 is equity 95,000, exactly 5% below the peak."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.quote(ETH, 500.0)
    desk.tick()
    assert desk.guard.switch.stage == "stop entries"
    order = desk.entry(inst=BTCUSDT)
    assert "account switch, stop entries: equity 95000.00 is 5.00% below its peak" in desk.refused(
        order
    )
    assert desk.guard.counts["refused"] == 1
    assert desk.guard.counts["stop_entries"] == 1
    exit_ = desk.entry(OrderSide.SELL, reduce_only=True)
    assert desk.passed(exit_), "a reduction must pass a stopped account"
    assert desk.commands == [], "the stop stage closes nothing"


def test_an_account_at_four_point_nine_percent_trades_normally(tmp_path):
    """The control: 4.9% down is not 5%, and a healthy account never trips."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.quote(ETH, 510.0)
    desk.tick()
    assert desk.guard.switch.stage == ""
    assert desk.passed(desk.entry(inst=BTCUSDT))
    desk.quote(ETH, 1_200.0)
    desk.tick()
    assert desk.guard.switch.peak == 102_000.0
    assert desk.guard.switch.stage == ""


def test_it_flattens_at_seven_percent_and_asks_each_close_once(tmp_path):
    """The flatten stage asks the sweeper's `basket.close` once a position, not every look."""
    desk = Desk(tmp_path)
    position = _armed(desk)
    desk.quote(ETH, 300.0)
    desk.tick()
    desk.tick()
    desk.tick()
    assert desk.guard.switch.stage == "flatten"
    closes = [c for c in desk.commands if c.get("shape") == "basket.close"]
    assert [c["position_id"] for c in closes] == [str(position.id)]
    assert closes[0]["gate"] == "account"
    desk.tick(seconds=601)
    assert len(desk.commands) == 2, "a position still open is asked again after reask_seconds"


def test_a_trip_survives_a_restart_and_a_recovery_does_not_lift_it(tmp_path):
    """The stage, the peak and the reading live in the store; a new process refuses entries
    before its first look, and equity back at the peak lifts nothing."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.quote(ETH, 500.0)
    desk.tick()
    reading = desk.guard.switch.reading
    guard = desk.restart()
    assert guard.switch.stage == "stop entries"
    assert guard.switch.reading == reading
    assert guard.switch.peak == 100_000.0
    assert desk.refused(desk.entry(inst=BTCUSDT))
    desk.quote(ETH, 1_000.0)
    desk.tick()
    assert guard.switch.stage == "stop entries"


def test_the_hand_reset_lifts_it_and_restarts_the_peak_at_current_equity(tmp_path):
    desk = Desk(tmp_path)
    _armed(desk)
    desk.quote(ETH, 500.0)
    desk.tick()
    desk.quote(ETH, 490.0)
    desk.flag.touch()
    desk.tick()
    assert desk.guard.switch.stage == ""
    assert desk.guard.switch.peak == 94_900.0, "the peak restarts at today's equity"
    assert not desk.flag.exists()
    assert desk.guard.counts["reset"] == 1
    assert desk.passed(desk.entry(inst=BTCUSDT))


def test_a_deposit_or_withdrawal_neither_moves_the_peak_nor_trips_it(tmp_path):
    """Balances are read at the anchor only, so a transfer is not P&L. The anchor reset is how
    one is taken in, and it re-reads the balances."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.account.apply(_state(150_000.0, ts=desk.clock.timestamp_ns()))
    desk.tick()
    assert desk.guard.switch.peak == 100_000.0
    desk.account.apply(_state(40_000.0, ts=desk.clock.timestamp_ns()))
    desk.tick()
    assert desk.guard.switch.stage == ""
    assert desk.guard.switch.peak == 100_000.0
    desk.flag.write_text("anchor\n")
    desk.tick()
    assert desk.guard.switch.capital == 50_000.0, "40,000 USDT and 10 ETH at their cost"
    assert desk.guard.switch.peak == 50_000.0


def test_a_hand_anchor_refuses_an_account_reading_older_than_the_stale_age(tmp_path):
    """A wallet read at connect and not since cannot set the capital hours later; the flag
    stays for the next start, when the reading is fresh."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.flag.write_text("anchor")
    desk.clock.set_time(desk.clock.timestamp_ns() + 3_600 * NS)
    desk.quote(ETH, 1_000.0)
    desk.tick(seconds=0)
    assert desk.guard.switch.capital == 100_000.0
    assert desk.flag.exists()
    assert "account was read" in desk.guard._said


def test_a_stale_price_is_a_fault_and_never_a_trip(tmp_path):
    """ETH priced at 300 six minutes ago is a fault reading; the same price fresh flattens."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.quote(ETH, 300.0)
    desk.tick(seconds=360)
    assert desk.guard.switch.stage == ""
    assert "priced 360s ago" in desk.guard.fault
    assert desk.guard.counts["fault"] == 1
    desk.quote(ETH, 300.0)
    desk.tick()
    assert desk.guard.switch.stage == "flatten"
    assert desk.guard.fault == ""


def test_a_close_is_counted_once_and_held_coins_are_valued_by_their_position(tmp_path):
    """Realised P&L from a close event moves equity once if the event repeats; at the anchor a
    coin an open spot position holds is its cost, not its balance, so it is not counted twice."""
    desk = Desk(tmp_path, usdt=90_000.0)
    position = desk.hold()
    desk.quote(ETH, 1_000.0)
    desk.tick()
    assert desk.guard.switch.capital == 100_000.0
    desk.quote(ETH, 1_100.0)
    desk.sell(position, 1_100.0)
    event = PositionClosed.create(position, position.last_event, UUID4(), desk.clock.timestamp_ns())
    desk.msgbus.publish("events.position.Room-1", event)
    assert desk.guard.switch.realised == 1_000.0
    desk.tick()
    assert desk.guard.switch.peak == 101_000.0


def test_a_btc_balance_is_counted_at_the_btcusdt_price(tmp_path):
    desk = Desk(tmp_path, usdt=50_000.0, btc=1.0)
    desk.quote(BTCUSDT, 50_000.0)
    desk.tick()
    assert desk.guard.switch.capital == 100_000.0


def test_the_day_halt_and_the_account_switch_do_not_lift_each_other(tmp_path):
    """`DayGuard` moves the engine between `REDUCING` and `ACTIVE`; the account switch holds its
    own gate. A new day's `ACTIVE` lets no entry past a tripped account, and an account reset
    leaves the day's `REDUCING` in force. `REDUCING` alone admits an entry from flat."""
    desk = Desk(tmp_path)
    desk.risk.set_trading_state(TradingState.REDUCING)
    assert desk.passed(desk.entry(inst=BTCUSDT)), "why the switch has its own gate"
    desk.risk.set_trading_state(TradingState.ACTIVE)
    _armed(desk)
    desk.quote(ETH, 500.0)
    desk.tick()
    assert desk.refused(desk.entry(inst=BTCUSDT)), "ACTIVE from the day does not lift the account"
    desk.risk.set_trading_state(TradingState.REDUCING)
    desk.flag.touch()
    desk.tick()
    assert desk.guard.switch.stage == ""
    assert desk.risk.trading_state == TradingState.REDUCING, "the reset leaves the day's halt"


def test_off_by_default_builds_no_switch(monkeypatch):
    monkeypatch.delenv("TRADING_ACCOUNT_STOP_DRAWDOWN", raising=False)
    monkeypatch.delenv("TRADING_ACCOUNT_FLATTEN_DRAWDOWN", raising=False)
    assert not switchmod.limits().on
    assert not any(isinstance(a, AccountGuard) for a in live._actors())
    monkeypatch.setenv("TRADING_ACCOUNT_STOP_DRAWDOWN", "0.05")
    monkeypatch.setenv("TRADING_ACCOUNT_FLATTEN_DRAWDOWN", "0.07")
    assert sum(isinstance(a, AccountGuard) for a in live._actors()) == 1


@pytest.mark.parametrize(
    ("stop", "flatten"),
    [("0.07", "0.05"), ("0.05", "0.05"), ("1.5", "0"), ("-0.1", "0"), ("x", "0")],
)
def test_bad_config_is_refused_at_start(monkeypatch, stop, flatten):
    monkeypatch.setenv("TRADING_ACCOUNT_STOP_DRAWDOWN", stop)
    monkeypatch.setenv("TRADING_ACCOUNT_FLATTEN_DRAWDOWN", flatten)
    with pytest.raises(ValueError, match="TRADING_ACCOUNT_"):
        switchmod.limits()


def test_a_switch_with_nowhere_to_keep_its_trip_is_refused_at_start(tmp_path):
    """A restart would lift a trip held only in memory. The control: with a store, the node
    puts the gate on the engine's endpoint and an entry from flat is denied once tripped."""
    from types import SimpleNamespace

    assert AccountLimits(stop=0.05, flatten=0.07).on
    desk = Desk(tmp_path)
    kernel = SimpleNamespace(msgbus=desk.msgbus, risk_engine=desk.risk, exec_engine=None)
    node = SimpleNamespace(
        trader=SimpleNamespace(actors=lambda: [desk.guard]), cache=desk.cache, kernel=kernel
    )
    desk.guard._store = None
    with pytest.raises(ValueError, match="JOURNAL_DB"):
        live._account_gate(node)  # type: ignore[arg-type]
    desk.guard._store = desk.store
    desk.unhook()
    assert live._account_gate(node) is not None  # type: ignore[arg-type]
    _armed(desk)
    desk.quote(ETH, 500.0)
    desk.tick()
    assert desk.refused(desk.entry(inst=BTCUSDT))
