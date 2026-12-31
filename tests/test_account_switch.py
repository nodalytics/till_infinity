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
from nautilus_trader.execution.messages import SubmitOrder, SubmitOrderList
from nautilus_trader.model.currencies import BTC, USDT
from nautilus_trader.model.data import QuoteTick, TradeTick
from nautilus_trader.model.enums import AccountType, AggressorSide, OmsType, OrderSide, TradingState
from nautilus_trader.model.events import AccountState, OrderDenied, PositionClosed, PositionOpened
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    PositionId,
    StrategyId,
    TradeId,
    TraderId,
)
from nautilus_trader.model.objects import AccountBalance, Money
from nautilus_trader.model.position import Position
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.risk.engine import RiskEngine
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.node import live
from till_infinity.risk import account as switchmod
from till_infinity.risk.account import (
    STATE_KEY,
    AccountConfig,
    AccountGate,
    AccountGuard,
    AccountLimits,
)
from till_infinity.utils import topics

TRADER = TraderId("T-1")
ETH = TestInstrumentProvider.ethusdt_binance()
BTCUSDT = TestInstrumentProvider.btcusdt_binance()
PERP = TestInstrumentProvider.ethusdt_perp_binance()
ADABTC = TestInstrumentProvider.adabtc_binance()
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

    def __init__(
        self,
        tmp_path,
        store=None,
        stop=0.05,
        flatten=0.07,
        usdt=100_000.0,
        btc=0.0,
        venues=("BINANCE",),
    ):
        self.venues = venues
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.clock = TestClock()
        self.clock.set_time(START)
        self.msgbus = MessageBus(trader_id=TRADER, clock=self.clock)
        self.cache = Cache()
        for inst in (ETH, BTCUSDT, PERP, ADABTC):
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
        self.anchor = tmp_path / "account-anchor"
        self.store = store if store is not None else FakeStore()
        self.guard = self._guard(stop, flatten)
        self.factory = OrderFactory(TRADER, StrategyId("Room-1"), self.clock)
        self._ids = 0

    def _guard(self, stop: float, flatten: float) -> AccountGuard:
        guard = AccountGuard(
            AccountConfig(
                venues=self.venues,
                limits=AccountLimits(stop=stop, flatten=flatten),
                reset_flag=str(self.flag),
                anchor_flag=str(self.anchor),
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
        self.down()
        return self.up()

    def down(self) -> None:
        """The node stops: its guard hears nothing more."""
        self.unhook()
        self.clock.cancel_timer("account")
        self.msgbus.unsubscribe("events.position.*", self.guard.on_position)

    def up(self) -> AccountGuard:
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

    def hold(
        self, qty: float = 10.0, entry: float = 1_000.0, inst=ETH, side=OrderSide.BUY
    ) -> Position:
        self._ids += 1
        order = self.factory.market(inst.id, side, inst.make_qty(qty))
        fill = TestEventStubs.order_filled(
            order,
            inst,
            position_id=PositionId(f"P-{self._ids}"),
            last_px=inst.make_price(entry),
            commission=Money(0, USDT),
            ts_event=self.clock.timestamp_ns(),
        )
        position = Position(inst, fill)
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
            ts_event=self.clock.timestamp_ns(),
        )
        position.apply(fill)
        self.cache.update_position(position)
        event = PositionClosed.create(position, fill, UUID4(), self.clock.timestamp_ns())
        self.msgbus.publish("events.position.Room-1", event)

    def read(self, mid: float, inst=ETH) -> None:
        """Two consecutive readings at `mid`, which is what a trip and a new peak need."""
        for _ in range(2):
            self.quote(inst, mid)
            self.tick()

    def tick(self, seconds: float = 10.0) -> None:
        self.clock.set_time(self.clock.timestamp_ns() + int(seconds * NS))
        self.guard.look()

    def entry(self, side: OrderSide = OrderSide.BUY, inst=ETH, reduce_only: bool = False, qty=1.0):
        order = self.factory.market(inst.id, side, inst.make_qty(qty), reduce_only=reduce_only)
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
    desk.read(500.0)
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
    desk.read(510.0)
    assert desk.guard.switch.stage == ""
    assert desk.passed(desk.entry(inst=BTCUSDT))
    desk.read(1_200.0)
    assert desk.guard.switch.peak == 102_000.0
    assert desk.guard.switch.stage == ""


def test_it_flattens_at_seven_percent_and_asks_each_close_once(tmp_path):
    """The flatten stage asks the sweeper's `basket.close` once a position, not every look."""
    desk = Desk(tmp_path)
    position = _armed(desk)
    desk.read(300.0)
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
    desk.read(500.0)
    reading = desk.guard.switch.reading
    guard = desk.restart()
    assert guard.switch.stage == "stop entries"
    assert guard.switch.reading == reading
    assert guard.switch.peak == 100_000.0
    assert desk.refused(desk.entry(inst=BTCUSDT))
    desk.read(1_000.0)
    assert guard.switch.stage == "stop entries"


def test_the_hand_reset_lifts_it_and_the_next_two_readings_set_the_peak(tmp_path):
    desk = Desk(tmp_path)
    _armed(desk)
    desk.read(500.0)
    desk.quote(ETH, 490.0)
    desk.flag.touch()
    desk.tick()
    assert desk.guard.switch.stage == ""
    assert desk.guard.switch.peak == 0.0, "one reading does not set a peak"
    desk.quote(ETH, 495.0)
    desk.tick()
    assert desk.guard.switch.peak == 94_900.0, "the lower of the two readings after the reset"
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
    desk.anchor.touch()
    desk.tick()
    assert not desk.anchor.exists()
    assert desk.guard.switch.capital == 50_000.0, "40,000 USDT and 10 ETH at their cost"
    desk.quote(ETH, 1_000.0)
    desk.tick()
    assert desk.guard.switch.peak == 50_000.0


def test_a_hand_anchor_refuses_an_account_reading_older_than_the_stale_age(tmp_path):
    """A wallet read at connect and not since cannot set the capital hours later; the flag
    stays for the next start, when the reading is fresh."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.anchor.touch()
    desk.clock.set_time(desk.clock.timestamp_ns() + 3_600 * NS)
    desk.quote(ETH, 1_000.0)
    desk.tick(seconds=0)
    assert desk.guard.switch.capital == 100_000.0
    assert desk.anchor.exists()
    assert "anchor" in desk.guard._nagged


def test_a_stale_price_is_valued_at_the_last_fresh_mark_and_never_trips(tmp_path):
    """ETH printed at 300 six minutes ago is stale, so ETH is held at its last fresh mark of
    1,000 and named; the same price fresh flattens."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.quote(ETH, 300.0)
    desk.tick(seconds=360)
    desk.tick()
    assert desk.guard.switch.stage == ""
    assert desk.guard.fault == "ETHUSDT.BINANCE at its last mark"
    assert desk.guard.counts["fault"] == 2
    desk.read(300.0)
    assert desk.guard.switch.stage == "flatten"
    assert desk.guard.fault == ""


def test_a_close_is_counted_once_and_held_coins_are_valued_by_their_position(tmp_path):
    """Realised P&L from a close event moves equity once if the event repeats; at the anchor a
    coin an open spot position holds is its cost, not its balance, so it is not counted twice."""
    desk = Desk(tmp_path, usdt=90_000.0)
    position = desk.hold()
    desk.read(1_000.0)
    assert desk.guard.switch.capital == 100_000.0
    desk.quote(ETH, 1_100.0)
    desk.sell(position, 1_100.0)
    event = PositionClosed.create(position, position.last_event, UUID4(), desk.clock.timestamp_ns())
    desk.msgbus.publish("events.position.Room-1", event)
    assert desk.guard.switch.realised == 1_000.0
    desk.tick()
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
    desk.read(500.0)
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
    desk.read(500.0)
    assert desk.refused(desk.entry(inst=BTCUSDT))


def test_an_unpriced_position_is_valued_at_cost_and_the_rest_still_trips(tmp_path):
    """One never-quoted position - a dropped venue's, a delisted coin's - used to make every
    reading a fault, so nothing could trip. It is valued at cost and named, and ETH at -70%
    flattens the account."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.hold(qty=0.01, entry=50_000.0, inst=BTCUSDT)
    desk.read(300.0)
    assert desk.guard.switch.stage == "flatten"
    assert "BTCUSDT.BINANCE at cost" in desk.guard.fault


def test_a_large_unpriced_share_held_past_fifteen_minutes_stops_entries_until_reset(tmp_path):
    """Fail closed when the switch cannot see the account: 5% of capital unpriced for 15
    minutes stops entries, kept across a restart, lifted by hand. The control: a 0.5% dust
    position unpriced as long never holds."""
    dust = Desk(tmp_path / "dust")
    _armed(dust)
    dust.hold(qty=0.01, entry=50_000.0, inst=BTCUSDT)
    for _ in range(100):
        dust.quote(ETH, 1_000.0)
        dust.tick()
    assert dust.guard.switch.stage == ""

    desk = Desk(tmp_path / "big")
    _armed(desk)
    desk.hold(qty=0.1, entry=50_000.0, inst=BTCUSDT)
    for _ in range(90):
        desk.quote(ETH, 1_000.0)
        desk.tick()
    assert desk.guard.switch.stage == "", "not before fault_hold_s"
    desk.quote(ETH, 1_000.0)
    desk.tick()
    assert desk.guard.switch.stage == "stop entries"
    assert "5.0% of capital unpriced" in desk.guard.switch.reading
    assert desk.guard.counts["fault_hold"] == 1
    assert desk.refused(desk.entry(inst=ETH))
    assert desk.restart().switch.stage == "stop entries"
    desk.flag.touch()
    desk.quote(ETH, 1_000.0)
    desk.tick()
    assert desk.guard.switch.stage == ""


def test_an_order_larger_than_the_net_it_reduces_opens_the_excess(tmp_path):
    """Long 10 ETH and stopped: a SELL of 30 would leave a short of 20 where the venue nets,
    so it is refused; the SELL of 10 that only closes is the control."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.read(500.0)
    flip = desk.entry(OrderSide.SELL, qty=30.0)
    assert "account switch" in desk.refused(flip)
    assert desk.passed(desk.entry(OrderSide.SELL, qty=10.0))


def test_an_unreadable_state_stops_entries_and_is_never_saved_over(tmp_path):
    """A failed read used to start a fresh switch: no trip, then a new anchor saved over the
    stored one. It holds entries, writes nothing, reads again each look, and a later good read
    restores the stored trip."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.read(500.0)
    kept = desk.store.rows[STATE_KEY]
    load = desk.store.load
    desk.store.load = lambda key: (_ for _ in ()).throw(OSError("disk"))  # type: ignore[method-assign]
    guard = desk.restart()
    assert guard.switch.stage == "stop entries"
    assert "could not be read: disk" in guard.switch.reading
    for _ in range(3):
        desk.quote(ETH, 1_200.0)
        desk.tick()
    assert desk.store.rows[STATE_KEY] == kept
    assert desk.refused(desk.entry(inst=BTCUSDT))
    desk.store.load = load  # type: ignore[method-assign]
    desk.tick()
    assert guard.switch.reading.startswith("equity 95000.00")
    assert guard.switch.capital == 100_000.0


def test_a_close_while_the_node_was_down_is_counted_once(tmp_path):
    """Reconciliation's close events fire before the guard subscribes; the guard finds the
    close in the cache at start, and the same close arriving as an event is not counted again."""
    desk = Desk(tmp_path)
    position = _armed(desk)
    desk.down()
    desk.clock.set_time(desk.clock.timestamp_ns() + 60 * NS)
    desk.sell(position, 900.0)
    guard = desk.up()
    assert guard.switch.realised == -1_000.0
    event = PositionClosed.create(position, position.last_event, UUID4(), 0)
    desk.msgbus.publish("events.position.Room-1", event)
    assert guard.switch.realised == -1_000.0


def test_a_venue_with_no_account_is_left_out_after_the_grace_and_named_again(tmp_path):
    """A venue that failed its first connect used to keep the switch unarmed for good. It
    waits `arm_grace_s`, arms on the venues that report, and repeats the error every `nag_s`."""
    desk = Desk(tmp_path, venues=("BINANCE", "BYBIT"))
    desk.tick()
    assert desk.guard.switch.capital == 0.0
    desk.tick(seconds=300)
    assert desk.guard.switch.capital == 100_000.0
    assert desk.guard.missing == ("BYBIT",)
    first = desk.guard._nagged["missing"]
    desk.tick(seconds=300)
    assert desk.guard._nagged["missing"] == first
    desk.tick(seconds=300)
    assert desk.guard._nagged["missing"] > first


def test_one_bad_print_neither_trips_nor_lifts_the_peak(tmp_path):
    """A trip needs two consecutive readings past it, and the peak rises only to what two
    consecutive readings both reached."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.quote(ETH, 300.0)
    desk.tick()
    desk.quote(ETH, 1_000.0)
    desk.tick()
    assert desk.guard.switch.stage == ""
    desk.quote(ETH, 5_000.0)
    desk.tick()
    desk.quote(ETH, 1_000.0)
    desk.tick()
    assert desk.guard.switch.peak == 100_000.0


def test_a_wide_quote_is_not_a_price_and_a_trade_is(tmp_path):
    """Bybit quotes the first changed level of a book, so a mid is a price only when the
    spread is sane; a trade always is."""
    desk = Desk(tmp_path)
    desk.tick()
    at = desk.clock.timestamp_ns()
    desk.data.process(
        QuoteTick(
            ETH.id,
            ETH.make_price(100.0),
            ETH.make_price(900.0),
            ETH.make_qty(1),
            ETH.make_qty(1),
            at,
            at,
        )
    )
    assert switchmod.account_mark(desk.cache, ETH.id) is None, "a 160% spread is not a price"
    desk.data.process(
        TradeTick(
            ETH.id,
            ETH.make_price(450.0),
            ETH.make_qty(1),
            AggressorSide.SELLER,
            TradeId("T-1"),
            at,
            at,
        )
    )
    assert switchmod.account_mark(desk.cache, ETH.id)[0] == ETH.make_price(450.0)


def test_a_spot_cost_with_no_usd_price_is_named_not_added_as_zero(tmp_path):
    """ADA bought in BTC with no BTCUSDT price: its cost is listed as not counted, and the ADA
    balance it holds is not counted either."""
    desk = Desk(tmp_path)
    desk.hold(qty=1_000.0, entry=0.00001, inst=ADABTC)
    desk.tick()
    assert desk.guard.switch.capital == 100_000.0
    assert desk.guard._anchor_skipped == ["cost of P-1 in BTC"]


def test_a_short_perp_trips_as_its_price_rises(tmp_path):
    desk = Desk(tmp_path)
    desk.tick()
    desk.hold(qty=10.0, entry=1_000.0, inst=PERP, side=OrderSide.SELL)
    desk.read(1_000.0, inst=PERP)
    desk.read(1_500.0, inst=PERP)
    assert desk.guard.switch.stage == "stop entries"
    assert desk.passed(desk.entry(OrderSide.BUY, inst=PERP, qty=10.0)), "the buy-back reduces"
    assert desk.refused(desk.entry(OrderSide.BUY, inst=PERP, qty=11.0))


def test_the_account_gate_chains_in_front_of_the_position_caps(tmp_path):
    """Both gates hold the one endpoint: caps refuse a second position while the account is
    healthy, the account refuses once tripped, and a reduction passes both."""
    from till_infinity.risk.caps import Caps, PositionCaps

    desk = Desk(tmp_path)
    desk.unhook()
    caps = PositionCaps(desk.cache, Caps(max_positions=1))
    caps.install(desk.msgbus, desk.risk)
    desk.gate = AccountGate(desk.guard, desk.cache)
    desk.gate.install(desk.msgbus, desk.risk, caps)
    _armed(desk)
    assert "TRADING_MAX_POSITIONS is 1" in desk.refused(desk.entry(inst=BTCUSDT))
    desk.read(500.0)
    assert "account switch" in desk.refused(desk.entry(inst=BTCUSDT))
    assert desk.passed(desk.entry(OrderSide.SELL, reduce_only=True))


def test_a_quote_with_no_usd_rate_is_never_counted_at_par(tmp_path):
    """ADA bought in BTC with no BTC price ever: its cost in BTC once counted as dollars, 0.01,
    so the unpriced share read 0% and the hold could not fire. Unknown is fully unpriced."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.hold(qty=1_000.0, entry=0.00001, inst=ADABTC)
    for _ in range(91):
        desk.quote(ETH, 1_000.0)
        desk.tick()
    assert "has no USD rate for BTC" in desk.guard.fault
    assert desk.guard.switch.stage == "stop entries"


def test_a_close_dropped_from_the_kept_keys_is_not_counted_again_on_restart(tmp_path, monkeypatch):
    """Closed positions stay in the cache, so a close whose key aged out of `closes` was folded
    again on every restart. The floor of dropped keys' close times stops it."""
    monkeypatch.setattr(switchmod, "KEPT_CLOSES", 2)
    desk = Desk(tmp_path)
    _armed(desk)
    held = []
    for _ in range(3):
        desk.clock.set_time(desk.clock.timestamp_ns() + NS)
        held.append(desk.hold(qty=1.0, entry=1_000.0))
    for position in held:
        desk.clock.set_time(desk.clock.timestamp_ns() + NS)
        desk.sell(position, 900.0)
    assert desk.guard.switch.realised == -300.0
    assert desk.restart().switch.realised == -300.0
    assert desk.restart().switch.realised == -300.0


def test_a_kept_state_with_no_anchor_time_is_not_back_filled_and_stops_entries(tmp_path):
    """Without `anchored_at` the back-fill would fold every close the cache holds; it is
    skipped, entries stop, and touching the anchor flag lifts it."""
    import json

    desk = Desk(tmp_path)
    position = _armed(desk)
    desk.sell(position, 900.0)
    kept = json.loads(desk.store.rows[STATE_KEY])
    kept.update(anchored_at=0, realised=0.0, closes=[])
    desk.store.rows[STATE_KEY] = json.dumps(kept).encode()
    guard = desk.restart()
    assert guard.switch.realised == 0.0
    assert "no anchor time" in guard.switch.reading
    desk.anchor.touch()
    desk.tick()
    assert guard.switch.stage == ""
    assert guard.switch.anchored_at > 0


def _submitted(desk: Desk, order) -> None:
    order.apply(TestEventStubs.order_submitted(order))
    desk.cache.update_order(order)


def test_sells_in_flight_count_against_the_long_they_reduce(tmp_path):
    """Long 10 and stopped: a SELL of 7 in flight leaves 3 to take off, so a second SELL of 7
    opens 4 and is refused; a SELL of 3 is the control."""
    desk = Desk(tmp_path)
    _armed(desk)
    desk.read(500.0)
    first = desk.entry(OrderSide.SELL, qty=7.0)
    assert desk.passed(first)
    _submitted(desk, first)
    assert "account switch" in desk.refused(desk.entry(OrderSide.SELL, qty=7.0))
    assert desk.passed(desk.entry(OrderSide.SELL, qty=3.0))


def test_order_list_legs_accumulate_and_oco_siblings_count_once(tmp_path):
    """Two plain SELLs of 7 in one list against a long of 10 flip it; an OCO pair of SELLs of
    10, of which one fills, does not."""
    from nautilus_trader.model.enums import ContingencyType
    from nautilus_trader.model.identifiers import ClientOrderId
    from nautilus_trader.model.orders import LimitOrder

    desk = Desk(tmp_path)
    _armed(desk)
    desk.read(500.0)

    def send(orders):
        listed = desk.factory.create_list(orders)
        for order in orders:
            desk.cache.add_order(order, None)
        desk.msgbus.send(
            "RiskEngine.execute",
            SubmitOrderList(
                trader_id=TRADER,
                strategy_id=StrategyId("Room-1"),
                order_list=listed,
                command_id=UUID4(),
                ts_init=0,
            ),
        )
        return orders

    plain = send([desk.factory.market(ETH.id, OrderSide.SELL, ETH.make_qty(7.0)) for _ in "ab"])
    assert "account switch" in desk.refused(plain[0])
    ids = [ClientOrderId(f"OCO-{i}") for i in (1, 2)]
    pair = send(
        [
            LimitOrder(
                TRADER,
                StrategyId("Room-1"),
                ETH.id,
                ids[i],
                OrderSide.SELL,
                ETH.make_qty(10.0),
                ETH.make_price(price),
                UUID4(),
                0,
                contingency_type=ContingencyType.OCO,
                linked_order_ids=[ids[1 - i]],
            )
            for i, price in enumerate((600.0, 400.0))
        ]
    )
    assert not desk.refused(pair[0])
    sent = [c.order_list.orders for c in desk.sent if isinstance(c, SubmitOrderList)]
    assert sent == [pair], "the OCO pair reaches execution whole"
