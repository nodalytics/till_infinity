"""Bybit spot, as the scanned coins first traded on the demo account.

Each class is one fault from that first session, reproduced through the rule or the
client that produced it, with a control showing the fix lets the ordinary case through.
The coin is PUMP at its quoted 0.000001 tick and 0.1 lot; the account holds USDT only,
so a sell for more coin than was bought cannot be covered by a balance already there.
"""

from __future__ import annotations

import asyncio
import json
import os
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import msgspec
import pytest
from _protected import Protected, ProtectedConfig
from nautilus_trader.accounting.factory import AccountFactory
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.backtest.models import FeeModel
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus, TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.config import LoggingConfig
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.data.engine import DataEngine
from nautilus_trader.execution.client import ExecutionClient
from nautilus_trader.execution.emulator import OrderEmulator
from nautilus_trader.execution.engine import ExecutionEngine
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import BarType, QuoteTick, TradeTick
from nautilus_trader.model.enums import (
    AccountType,
    AggressorSide,
    CurrencyType,
    LiquiditySide,
    OmsType,
    OrderSide,
    OrderStatus,
    OrderType,
)
from nautilus_trader.model.events import AccountState
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    ClientOrderId,
    InstrumentId,
    PositionId,
    StrategyId,
    Symbol,
    TradeId,
    TraderId,
    VenueOrderId,
)
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import AccountBalance, Currency, Money, Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.risk.engine import RiskEngine
from nautilus_trader.test_kit.mocks.exec_clients import (
    MockExecutionClient,
    MockLiveExecutionClient,
)
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.test_kit.stubs.execution import TestExecStubs

from till_infinity.node import desks
from till_infinity.risk.caps import Caps, PositionCaps
from till_infinity.risk.overlap import holder
from till_infinity.strategies._exit import advance
from till_infinity.strategies._sizing import quantity_for
from till_infinity.strategies._spot import close, sellable
from till_infinity.strategies._sweep import Sweeper, SweeperConfig
from till_infinity.strategies.nfi.nfi_v2 import NfiV2, NfiV2Config
from till_infinity.strategies.nfi.nfi_v3 import NfiV3, NfiV3Config
from till_infinity.utils.dust import dust
from till_infinity.venues.bybit import execution as bybit_execution
from till_infinity.venues.bybit.execution import (
    SETTLE_NS,
    SpotClosingBybitExecutionClient,
    held_reports,
)

PUMP_COIN = Currency("PUMP", 8, 0, "PUMP", CurrencyType.CRYPTO)
PUMP = CurrencyPair(
    instrument_id=InstrumentId.from_str("PUMPUSDT-SPOT.BYBIT"),
    raw_symbol=Symbol("PUMPUSDT"),
    base_currency=PUMP_COIN,
    quote_currency=USDT,
    price_precision=6,
    size_precision=1,
    price_increment=Price.from_str("0.000001"),
    size_increment=Quantity.from_str("0.1"),
    lot_size=None,
    max_quantity=Quantity.from_str("100000000.0"),
    min_quantity=Quantity.from_str("1.0"),
    max_notional=None,
    min_notional=None,
    max_price=Price.from_str("1000.000000"),
    min_price=Price.from_str("0.000001"),
    margin_init=Decimal(0),
    margin_maint=Decimal(0),
    maker_fee=Decimal("0.001"),
    taker_fee=Decimal("0.001"),
    ts_event=0,
    ts_init=0,
)
#: The market across the entry, from the venue's own 1m klines: 0.003138 to 0.003141.
MARKET = 0.003139
#: The bid a depth-50 book delta's first changed level reads as, 1.9% under it.
DEEP_BID = 0.003080
#: A 5m ATR at that price; the stop sits 3 of them, 0.000024, under the entry.
ATR = 0.000008
#: The tick the probe enters on.
AT = 3


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in [k for k in os.environ if k.startswith(("TRADING_", "TILL_"))]:
        monkeypatch.delenv(name, raising=False)


class CoinFee(FeeModel):
    """The taker fee taken in what the order receives, as Bybit spot charges a buy."""

    def get_commission(self, order, fill_qty, fill_px, instrument):
        if order.side == OrderSide.BUY:
            return Money(fill_qty.as_decimal() * instrument.taker_fee, instrument.base_currency)
        notional = fill_qty.as_decimal() * fill_px.as_decimal()
        return Money(notional * instrument.taker_fee, instrument.quote_currency)


def _quote(bid: float, ask: float, i: int, size: int = 50_000_000) -> QuoteTick:
    return QuoteTick(
        PUMP.id,
        PUMP.make_price(bid),
        PUMP.make_price(ask),
        PUMP.make_qty(size),
        PUMP.make_qty(size),
        i * 1_000_000_000,
        i * 1_000_000_000,
    )


def _trade(price: float, i: int) -> TradeTick:
    return TradeTick(
        PUMP.id,
        PUMP.make_price(price),
        PUMP.make_qty(1_000),
        AggressorSide.SELLER,
        TradeId(f"T-{i}"),
        i * 1_000_000_000 + 1,
        i * 1_000_000_000 + 1,
    )


class Probe(Protected):
    """A protected long entered on tick `AT`, then trailing per tick."""

    def __init__(self, config: ProtectedConfig, atr: float, close_at: int) -> None:
        super().__init__(config)
        self.seen, self.atr_at_entry, self.close_at = 0, atr, close_at

    def on_start(self) -> None:
        super().on_start()
        self.subscribe_quote_ticks(self.config.instrument_id)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.seen += 1
        if self.seen == AT:
            self._enter(1, MARKET, self.atr_at_entry)
        elif self.seen == self.close_at:
            for position in self.cache.positions_open(strategy_id=self.id):
                close(self, position)
        elif self.seen > AT:
            advance(self, self._trailing, MARKET)


def _run(
    ticks: list,
    *,
    usdt: float = 50_000.0,
    fee: FeeModel | None = None,
    atr: float = ATR,
    close_at: int = 0,
):
    engine = BacktestEngine(
        BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
    )
    engine.add_venue(
        venue=PUMP.id.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=None,
        starting_balances=[Money(usdt, USDT)],
        **({"fee_model": fee} if fee is not None else {}),
    )
    engine.add_instrument(PUMP)
    engine.add_data(ticks)
    bar_type = BarType.from_str(f"{PUMP.id}-5-MINUTE-LAST-EXTERNAL")
    config = ProtectedConfig(instrument_id=PUMP.id, bar_type=bar_type)
    probe = Probe(config, atr, close_at)
    engine.add_strategy(probe)
    engine.run()
    return engine, probe


def _sells(engine) -> list:
    return [o for o in engine.cache.orders() if o.side == OrderSide.SELL]


def _steady(n: int, start: int = 1, size: int = 50_000_000) -> list:
    out: list = []
    for i in range(start, start + n):
        out += [_quote(MARKET - 0.000001, MARKET, i, size), _trade(MARKET, i)]
    return out


class TestTheStopReadsTradesNotTheBookOnBybit:
    """A depth-50 delta's first changed level arrives as the bid, and the stop sold on it."""

    def test_a_deep_level_quoted_as_the_bid_does_not_release_the_stop(self) -> None:
        """The book's bid reads 0.003080 while every trade prints at 0.003139: no sell."""
        ticks = [*_steady(4), _quote(DEEP_BID, MARKET, 5), _trade(MARKET, 5), *_steady(2, 6)]
        engine, probe = _run(ticks)
        stop = engine.cache.order(probe._trailing.order_id)
        assert stop is not None
        assert stop.is_emulated, str(stop)
        assert _sells(engine) == [stop], [str(o) for o in _sells(engine)]

    def test_trades_through_the_stop_release_it(self) -> None:
        """The control: the stop still fires, at market, when trades cross 0.003115."""
        ticks = [*_steady(4), _quote(0.003099, 0.003100, 5), _trade(0.003100, 5), *_steady(1, 6)]
        engine, _ = _run(ticks)
        (sell,) = _sells(engine)
        assert sell.order_type == OrderType.MARKET, str(sell)
        assert sell.status == OrderStatus.FILLED, str(sell)


class TestASpotSellIsWhatTheWalletHolds:
    """The fee came out of the coin, so the stop sized at the bought quantity was refused.

    50,000 USDT buys 1,591,200 PUMP, in whole 100-PUMP lots so the 0.1% fee is whole 0.1
    lots; the fee leaves 1,589,608.8, which is what the stop and the close may sell.
    """

    def _bought(self, engine) -> None:
        (buy,) = [o for o in engine.cache.orders() if o.side == OrderSide.BUY]
        assert buy.quantity == Quantity.from_str("1591200.0")
        wallet = engine.portfolio.account(PUMP.id.venue).balance_total(PUMP_COIN)
        assert wallet.as_decimal() == Decimal("1589608.8")

    def test_the_stop_is_cut_to_the_coin_left_after_the_fee(self) -> None:
        engine, probe = _run(_steady(5), fee=CoinFee())
        self._bought(engine)
        stop = engine.cache.order(probe._trailing.order_id)
        assert stop.quantity == Quantity.from_str("1589608.8")

    def test_an_entry_filled_in_parts_is_protected_in_full(self) -> None:
        """600,000 PUMP shown at the ask: the buy fills in parts, and the stop fitted after
        the first part grows with the rest, to all 1,589,608.8 the wallet holds."""
        engine, probe = _run(_steady(5, size=600_000), fee=CoinFee())
        (buy,) = [o for o in engine.cache.orders() if o.side == OrderSide.BUY]
        fills = [e for e in buy.events if type(e).__name__ == "OrderFilled"]
        assert len(fills) >= 2, [str(f) for f in fills]
        self._bought(engine)
        stop = engine.cache.order(probe._trailing.order_id)
        assert stop.quantity == Quantity.from_str("1589608.8")

    def test_a_close_sells_the_coin_left_after_the_fee_and_leaves_nothing(self) -> None:
        """`_spot.close`, which a turn sends: the wallet's coin, and the position closes."""
        engine, _ = _run(_steady(6), fee=CoinFee(), close_at=5)
        (sold,) = [o for o in _sells(engine) if o.order_type == OrderType.MARKET]
        assert sold.quantity == Quantity.from_str("1589608.8")
        assert engine.cache.positions_open(instrument_id=PUMP.id) == []

    def test_before_the_wallet_shows_the_coin_the_fills_decide(self) -> None:
        """At the fill the account may not list PUMP yet; the rounded-up position is too much.

        The production fill: 9,562,841.5 bought, 9,562.8415 fee, 9,553,278.66 in the wallet.
        """
        _, position = _held("9562841.5", fee=Money(Decimal("9562.8415"), PUMP_COIN))
        assert position.quantity == Quantity.from_str("9553278.7")
        account = SimpleNamespace(type=AccountType.CASH, balance_free=lambda currency: None)
        strategy = SimpleNamespace(
            cache=SimpleNamespace(instrument=lambda _: PUMP),
            portfolio=SimpleNamespace(account=lambda _: account),
        )
        assert sellable(strategy, position) == Quantity.from_str("9553278.6")

    @pytest.mark.parametrize(
        ("wallet", "sold"),
        [("9553278.66", "9553278.6"), ("9000000.05", "9000000.0")],
        ids=["the-fee", "coin-moved-elsewhere"],
    )
    def test_a_close_of_the_production_fill_asks_for_what_the_wallet_holds(
        self, wallet: str, sold: str
    ) -> None:
        """The same fill once the wallet shows its coin: one market sell, floored to the lot."""
        _, position = _held("9562841.5", fee=Money(Decimal("9562.8415"), PUMP_COIN))
        account = SimpleNamespace(
            type=AccountType.CASH,
            balance_free=lambda currency: Money(Decimal(wallet), currency),
        )
        sent: list = []
        strategy = SimpleNamespace(
            cache=SimpleNamespace(instrument=lambda _: PUMP),
            portfolio=SimpleNamespace(account=lambda _: account),
            order_factory=OrderFactory(
                TraderId("TESTER-001"), StrategyId("Bands-PUMP"), TestClock()
            ),
            submit_order=lambda order, position_id: sent.append((order, position_id)),
        )
        assert close(strategy, position)
        ((order, position_id),) = sent
        assert (order.side, order.quantity, position_id) == (
            OrderSide.SELL,
            Quantity.from_str(sold),
            position.id,
        )

    def test_a_fee_in_the_quote_leaves_the_stop_at_the_bought_quantity(self) -> None:
        """The control: with nothing taken from the coin the stop sells all that was bought."""
        engine, probe = _run(_steady(5))
        (buy,) = [o for o in engine.cache.orders() if o.side == OrderSide.BUY]
        assert engine.cache.order(probe._trailing.order_id).quantity == buy.quantity


class TestASpotEntryIsATenthOfTheFreeQuote:
    """A 0.5% risk at a 0.76% stop asked for 66% of 50,000 USDT on one coin."""

    def test_the_stop_sized_entry_is_cut_to_a_tenth_of_free_usdt(self) -> None:
        """250 risked over 0.000024 is 10.4M PUMP, 32,700 USDT; the cap is 5,000 with the fee."""
        engine, _ = _run(_steady(5))
        (buy,) = [o for o in engine.cache.orders() if o.side == OrderSide.BUY]
        assert 4_990 < float(buy.quantity) * MARKET <= 5_000 / 1.001

    def test_a_small_stop_sized_entry_is_left_alone(self) -> None:
        """The control: 1,000,000 USDT, 5,000 risked over 0.0003 is 52,300 USDT, under the cap."""
        engine, _ = _run(_steady(5), usdt=1_000_000.0, atr=0.0001)
        (buy,) = [o for o in engine.cache.orders() if o.side == OrderSide.BUY]
        # 16,666,666.7 floored to the 100-PUMP lot whose fee is whole.
        assert buy.quantity == Quantity.from_str("16666600.0")

    def test_the_risk_budget_is_read_off_free_usdt_not_equity(self) -> None:
        """75,000 of USDT equity of which 50,000 is free: 0.5% of 50,000 over a 0.0003 stop.

        Equity counts the coins already bought at their mark, which buy nothing more.
        """
        account = SimpleNamespace(
            type=AccountType.CASH, balance_free=lambda currency: Money(50_000, USDT)
        )
        strategy = SimpleNamespace(
            config=SimpleNamespace(instrument_id=PUMP.id, risk=0.005, allocation=1.0),
            instrument=PUMP,
            cache=SimpleNamespace(instrument=lambda _: PUMP),
            portfolio=SimpleNamespace(
                account=lambda _: account, equity=lambda _: {USDT: Money(75_000, USDT)}
            ),
            log=SimpleNamespace(info=lambda _: None),
        )
        # 833,333.3 floored to the 100-PUMP lot; 75,000 would have given 1,250,000.
        assert quantity_for(strategy, 0.0003, price=MARKET) == Quantity.from_str("833300.0")


class TestOneCoinsDesksDoNotShareOrderIds:
    """`PUMPUSDT-SPOT` and `VIRTUALUSDT-SPOT` both tagged `SPOT_NV2_5m_BYBIT`."""

    def _built(self, monkeypatch, *symbols: str) -> list:
        monkeypatch.setenv("TRADING_VENUES", "MT5,BYBIT")
        monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v2 nfi_v3 nfi_v6 grid_mm")
        monkeypatch.setenv("TRADING_SCAN_BYBIT", "1")
        return [s for symbol in symbols for s in desks.for_symbol("BYBIT", symbol)]

    def test_two_coins_on_one_rule_and_clock_get_distinct_order_list_ids(self, monkeypatch):
        """Same rule, clock and second: the second coin's list was denied as a duplicate."""
        built = self._built(monkeypatch, "PUMPUSDT-SPOT", "VIRTUALUSDT-SPOT")
        clock, cache = TestClock(), Cache(database=None)
        msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
        portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=clock)
        lists = []
        for strategy in built:
            strategy.register(TraderId("TESTER-001"), portfolio, msgbus, cache, clock)
            order = strategy.order_factory.market(
                strategy.config.instrument_id, OrderSide.BUY, Quantity.from_int(1)
            )
            lists.append(str(strategy.order_factory.create_list([order]).id))
        assert len(built) == 6
        assert len(set(lists)) == len(lists), lists

    def test_a_symbol_without_a_hyphen_keeps_its_tag(self, monkeypatch):
        """The control: an MT5 desk's id, and so every order it left open, is unchanged."""
        monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
        self._built(monkeypatch)
        built, _ = desks.build("MT5", qualify=True)
        tags = {s.order_id_tag for s in built if type(s).__name__ == "GridMm"}
        assert tags == {"EURUSD_GRD_MT5"}


ACCOUNT = AccountId("BYBIT-001")


def _held(qty: str, fee: Money | None = None) -> tuple[Cache, Position]:
    cache = Cache(database=None)
    cache.add_instrument(PUMP)
    factory = OrderFactory(TraderId("TESTER-001"), StrategyId("Bands-PUMP"), TestClock())
    order = factory.market(PUMP.id, OrderSide.BUY, Quantity.from_str(qty))
    fill = TestEventStubs.order_filled(
        order,
        PUMP,
        account_id=ACCOUNT,
        position_id=PositionId("P-1"),
        last_px=Price.from_str("0.003127"),
        trade_id=TradeId("T-1"),
        commission=fee,
    )
    position = Position(PUMP, fill)
    cache.add_position(position, OmsType.NETTING)
    return cache, position


def _discrepant(cache: Cache, position: Position, report) -> bool:
    """Nautilus's own check: True is what makes it close the position by inference."""
    clock = TestClock()
    loop = asyncio.new_event_loop()
    try:
        engine = LiveExecutionEngine(
            loop=loop,
            msgbus=MessageBus(trader_id=TraderId("TESTER-001"), clock=clock),
            cache=cache,
            clock=clock,
        )
        return engine._check_position_discrepancy([position], report, PUMP.id)
    finally:
        loop.close()


def _reconciled(cache: Cache, reports: list) -> dict:
    """Nautilus's start-up reconciliation of `reports`, which compares exactly, not within the
    lot `_check_position_discrepancy` allows; the open positions it leaves."""

    async def run() -> dict:
        clock = TestClock()
        msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
        Portfolio(msgbus=msgbus, cache=cache, clock=clock)
        engine = LiveExecutionEngine(
            loop=asyncio.get_running_loop(), msgbus=msgbus, cache=cache, clock=clock
        )
        client = ExecutionClient(
            ClientId("BYBIT"), PUMP.id.venue, OmsType.NETTING, AccountType.CASH, None, msgbus,
            cache, clock,
        )  # fmt: skip
        client._set_account_id(ACCOUNT)
        engine.register_client(client)
        cache.add_account(TestExecStubs.cash_account(account_id=ACCOUNT))
        for report in reports:
            engine._reconcile_position_report(report)
        engine.stop()
        return {p.id.value: p.signed_decimal_qty() for p in cache.positions_open()}

    return asyncio.run(run())


class TestASpotHoldingReconcilesAgainstTheWallet:
    """The adapter reports no spot positions, and none reads as flat: a held long was closed."""

    def test_the_adapter_s_empty_report_is_a_discrepancy(self) -> None:
        """What happened: the check saw `None` and generated a fill to zero the long."""
        cache, position = _held("9553278.7")
        assert _discrepant(cache, position, None)

    def test_a_wallet_covering_the_long_reports_it_as_held(self) -> None:
        """9,553,278.66 in the wallet against 9,553,278.7 held: one report, no discrepancy."""
        cache, position = _held("9553278.7")
        wallet = {PUMP.id: Decimal("9553278.66")}
        (report,) = held_reports(cache, PUMP.id.venue, ACCOUNT, wallet, 0)
        assert not _discrepant(cache, position, report)

    def test_a_wallet_a_fraction_of_a_lot_short_reconciles_to_nothing(self) -> None:
        """Floored to 9,553,278.6, the report made the engine sell 0.1 for EXTERNAL at start,
        an EXTERNAL short beside the long that the wallet never held."""
        cache, _ = _held("9553278.7")
        wallet = {PUMP.id: Decimal("9553278.66")}
        reports = held_reports(cache, PUMP.id.venue, ACCOUNT, wallet, 0)
        assert _reconciled(cache, reports) == {"P-1": Decimal("9553278.7")}

    def test_a_wallet_short_of_the_long_reports_the_wallet(self) -> None:
        """The control: coins sold elsewhere are taken off, so the check still bites."""
        cache, position = _held("9553278.7")
        wallet = {PUMP.id: Decimal("1000000")}
        (report,) = held_reports(cache, PUMP.id.venue, ACCOUNT, wallet, 0)
        assert report.quantity == Quantity.from_str("1000000.0")
        assert _discrepant(cache, position, report)

    def test_coins_beyond_the_long_or_without_one_are_not_adopted(self) -> None:
        """1 BTC and extra PUMP in the wallet: only the held long, at what this node holds."""
        cache, _ = _held("100.0")
        btc = InstrumentId.from_str("BTCUSDT-SPOT.BYBIT")
        wallet = {PUMP.id: Decimal("5000"), btc: Decimal("1")}
        reports = held_reports(cache, PUMP.id.venue, ACCOUNT, wallet, 0)
        assert [(r.instrument_id, r.quantity) for r in reports] == [
            (PUMP.id, Quantity.from_str("100.0"))
        ]


class Wallet:
    """The adapter's HTTP client, answering the wallet read as Bybit does, or failing it."""

    def __init__(self, coins: str | None) -> None:
        self.coins, self.asked = coins, 0

    async def request_account_state(self, account_type, account_id):
        self.asked += 1
        if self.coins is None:
            raise RuntimeError("wallet read failed")
        coin = Money(self.coins, PUMP_COIN)
        balance = AccountBalance(coin, Money(0, PUMP_COIN), coin)
        state = AccountState(
            ACCOUNT, AccountType.CASH, None, True, [balance], [], {}, UUID4(), 0, 0
        )
        return SimpleNamespace(to_dict=lambda: AccountState.to_dict(state))


def _client(cache: Cache, coins: str | None) -> SimpleNamespace:
    """The client's own state over `cache`, with a real execution client's event methods."""
    clock = TestClock()
    msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
    Portfolio(msgbus=msgbus, cache=cache, clock=clock)
    engine = ExecutionEngine(msgbus=msgbus, cache=cache, clock=clock)
    real = ExecutionClient(
        ClientId("BYBIT"), PUMP.id.venue, OmsType.NETTING, AccountType.CASH, None, msgbus,
        cache, clock,
    )  # fmt: skip
    real._set_account_id(ACCOUNT)
    engine.register_client(real)
    engine.start()
    if cache.account(ACCOUNT) is None:
        cache.add_account(TestExecStubs.cash_account(account_id=ACCOUNT))
    clock.set_time(SETTLE_NS)
    client = SimpleNamespace(
        _product_types=[nautilus_pyo3.BybitProductType.SPOT],
        _http_client=Wallet(coins),
        _cache=cache,
        _clock=clock,
        _log=SimpleNamespace(warning=lambda msg: None, error=lambda msg: None),
        _written_off=set(),
        venue=PUMP.id.venue,
        account_id=ACCOUNT,
        pyo3_account_id=nautilus_pyo3.AccountId(ACCOUNT.value),
        trader_id=TraderId("TESTER-001"),
        id=real.id,
        generate_order_submitted=real.generate_order_submitted,
        generate_order_accepted=real.generate_order_accepted,
        generate_order_filled=real.generate_order_filled,
        generate_order_canceled=real.generate_order_canceled,
        sent=engine,
    )
    client._wallet = lambda held: SpotClosingBybitExecutionClient._wallet(client, held)
    for name in ("_reads_back", "_category", "_raw", "_gone", "_query", "_other_positions"):
        setattr(client, name, getattr(SpotClosingBybitExecutionClient, name).__get__(client))
    return client


def _reports(
    cache: Cache, coins: str | None, client: SimpleNamespace | None = None, instrument_id=None
):
    client = client or _client(cache, coins)
    command = SimpleNamespace(instrument_id=instrument_id)
    run = SpotClosingBybitExecutionClient.generate_position_status_reports(client, command)
    return asyncio.run(run), client._http_client


class TestAnotherVenuesFillsAreNotAskedOfBybit:
    """The position check asks every client for an instrument's fills; on a node with Binance
    too, Bybit was asked for `HOLOUSDT.BINANCE` each minute and logged an invalid symbol."""

    def _asked(self, instrument_id: InstrumentId) -> list:
        asked: list = []

        async def adapter(self, command):
            asked.append(command.instrument_id)
            return []

        client = SimpleNamespace(venue=PUMP.id.venue)
        command = SimpleNamespace(instrument_id=instrument_id)
        with patch.object(bybit_execution.BybitExecutionClient, "generate_fill_reports", adapter):
            run = SpotClosingBybitExecutionClient.generate_fill_reports(client, command)
            asyncio.run(run)
        return asked

    def test_a_binance_instrument_is_answered_with_nothing(self) -> None:
        assert self._asked(InstrumentId.from_str("HOLOUSDT.BINANCE")) == []

    def test_a_bybit_instrument_still_reaches_the_adapter(self) -> None:
        """The control: Bybit's own instrument is asked as before."""
        assert self._asked(PUMP.id) == [PUMP.id]


class TestTheSpotClientReadsTheWallet:
    """The client the node builds, over the wallet read it makes."""

    def test_a_held_long_is_reported_from_the_wallet(self) -> None:
        cache, position = _held("9553278.7")
        (report,), wallet = _reports(cache, "9553278.7")
        assert wallet.asked == 1
        assert not _discrepant(cache, position, report)

    def test_a_failed_wallet_read_reports_what_the_cache_holds(self) -> None:
        """Raised, it failed the node's start; empty, it reads as flat and closes the long."""
        cache, position = _held("9553278.7")
        (report,), _ = _reports(cache, None)
        assert not _discrepant(cache, position, report)
        assert cache.positions_open() == [position]

    def test_a_borrowed_coin_is_no_holding(self) -> None:
        """A negative balance is borrowed coin: nothing backs the long, so it is written off."""
        cache, _ = _held("9553278.7")
        _reports(cache, "-9553278.7")
        assert cache.positions_open() == []

    def test_the_wallet_is_floored_to_the_lot_not_rounded(self) -> None:
        """1.06 PUMP sells as 1.0; rounded it reads 1.1, a lot the wallet does not have."""
        cache, _ = _held("5.0")
        (report,), _ = _reports(cache, "1.06")
        assert report.quantity == Quantity.from_str("1.0")

    def test_nothing_held_asks_nothing(self) -> None:
        """The control: the wallet's coins are never read, so never adopted, when none is held."""
        cache = Cache(database=None)
        cache.add_instrument(PUMP)
        reports, wallet = _reports(cache, "1")
        assert (reports, wallet.asked) == ([], 0)


class TestDustIsNoBet:
    """0.0585 PUMP was left after a hand sale: under the 1.0 minimum no order can sell it, yet
    it was adopted as a long, rounded up to 0.1, and held the coin's one bet for good."""

    def test_dust_in_the_wallet_is_closed_in_the_cache_and_nothing_is_sent(self) -> None:
        """The client holds no order path here: the close is a fill the venue never saw."""
        cache, _ = _held("0.1")
        reports, _ = _reports(cache, "0.0585")
        assert (reports, cache.positions_open()) == ([], [])
        (write_off,) = [o for o in cache.orders() if o.side == OrderSide.SELL]
        assert write_off.venue_order_id.value.startswith("DUST-")

    def test_until_the_write_off_lands_the_report_agrees_with_the_cache(self) -> None:
        """Live, the fill is queued: a flat report meanwhile infers an EXTERNAL short."""
        cache, position = _held("0.5")
        wallet = {PUMP.id: Decimal("0.0585")}
        (report,) = held_reports(cache, PUMP.id.venue, ACCOUNT, wallet, 0)
        assert not _discrepant(cache, position, report)

    def test_a_holding_the_wallet_sold_down_to_dust_is_written_off_whole(self) -> None:
        """53,930.21 held, the rest sold by hand: the long is closed, not left at 53,930.21."""
        cache, _ = _held("53930.2")
        _reports(cache, "0.0585")
        assert cache.positions_open() == []

    def test_a_holding_above_the_minimum_is_adopted(self) -> None:
        """The control: 5 PUMP is sellable, so it stays a long at what the wallet holds."""
        cache, position = _held("5.0")
        (report,), _ = _reports(cache, "5.0")
        assert report.quantity == Quantity.from_str("5.0")
        assert cache.positions_open() == [position]

    def test_a_write_off_still_queued_is_not_sent_twice(self) -> None:
        """Live, the fill waits in the engine's queue while the next check runs."""
        cache, _ = _held("0.1")
        client = _client(cache, "0.0585")
        queued: list = []
        client.generate_order_filled = lambda *args: queued.append(args)
        _reports(cache, "0.0585", client)
        _reports(cache, "0.0585", client)
        assert len(queued) == 1

    def test_a_fill_the_wallet_does_not_show_yet_is_left(self) -> None:
        """Read within a minute of the fill, an empty wallet is the venue still catching up."""
        cache, position = _held("5.0")
        client = _client(cache, "0")
        client._clock.set_time(SETTLE_NS - 1)
        (report,), _ = _reports(cache, "0", client)
        assert cache.positions_open() == [position]
        assert report.quantity == Quantity.from_str("5.0")

    @pytest.mark.parametrize(("qty", "is_dust"), [("1000.0", True), ("2000.0", False)])
    def test_under_the_minimum_notional_is_dust(self, qty: str, is_dust: bool) -> None:
        """At 5 USDT least, 1,000 PUMP at 0.003139 is 3.14 USDT; 2,000 is the control."""
        floored = CurrencyPair.from_dict({**CurrencyPair.to_dict(PUMP), "min_notional": "5 USDT"})
        assert dust(floored, Quantity.from_str(qty), MARKET) is is_dust

    def test_dust_does_not_hold_the_coin_s_bet(self) -> None:
        cache, _ = _held("0.1")
        assert holder(cache, PUMP.id, 1) is None

    def test_a_sellable_holding_holds_the_bet(self) -> None:
        """The control: a second desk on a coin someone holds 5 of is declined."""
        cache, _ = _held("5.0")
        assert holder(cache, PUMP.id, 1) == "Bands-PUMP"

    @pytest.mark.parametrize(("qty", "counted"), [("0.1", 0), ("5.0", 1)])
    def test_dust_is_not_counted_against_the_position_cap(self, qty: str, counted: int) -> None:
        cache, _ = _held(qty)
        gate = PositionCaps(cache, Caps(max_positions=1))
        assert len(gate._held(PUMP.id.venue)) == counted

    @pytest.mark.parametrize(("qty", "closes"), [("0.1", 0), ("5.0", 1)])
    def test_the_sweeper_leaves_orphaned_dust_and_closes_the_rest(
        self, qty: str, closes: int
    ) -> None:
        """Dust it could never sell; a sellable orphan it still closes."""
        cache, _ = _held(qty)
        clock = TestClock()
        msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
        sent: list = []
        msgbus.register("RiskEngine.execute", sent.append)
        sweeper = Sweeper(SweeperConfig(order_id_tag="BOOK", owners=()))
        portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=clock)
        sweeper.register(
            trader_id=TraderId("TESTER-001"),
            portfolio=portfolio,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
        )
        sweeper.sweep()
        sweeper.sweep()
        assert len(sent) == closes
        assert len(sweeper.dust) == 1 - closes


class NfiProbe(NfiV2):
    def on_start(self) -> None:
        super().on_start()
        self.subscribe_quote_ticks(self.config.instrument_id)
        self.seen = 0

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.seen += 1
        if self.seen == AT:
            self._enter(float(tick.ask_price), {"e1": True})


class TestNfiTakesOneBetPerCoin:
    """An NFI entry skipped the one-bet check the bracketed rules apply, so NFI desks and
    a bracketed rule on one coin could each buy it: one bet taken several times."""

    def _run(self, desks_: int) -> BacktestEngine:
        engine = BacktestEngine(
            BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
        )
        engine.add_venue(
            venue=PUMP.id.venue,
            oms_type=OmsType.NETTING,
            account_type=AccountType.CASH,
            base_currency=None,
            starting_balances=[Money(50_000.0, USDT)],
        )
        engine.add_instrument(PUMP)
        engine.add_data(_steady(5))
        bar_type = BarType.from_str(f"{PUMP.id}-5-MINUTE-LAST-EXTERNAL")
        for i in range(desks_):
            engine.add_strategy(
                NfiProbe(
                    NfiV2Config(instrument_id=PUMP.id, bar_type=bar_type, order_id_tag=f"N{i}")
                )
            )
        engine.run()
        return engine

    def test_a_second_desk_on_a_held_coin_does_not_buy(self) -> None:
        engine = self._run(2)
        assert len([o for o in engine.cache.orders() if o.side == OrderSide.BUY]) == 1

    def test_one_desk_alone_buys(self) -> None:
        """The control: the refusal is about the other holder, not about entering at all."""
        engine = self._run(1)
        assert len([o for o in engine.cache.orders() if o.side == OrderSide.BUY]) == 1


class NfiV3Probe(NfiV3):
    def on_start(self) -> None:
        super().on_start()
        self.subscribe_quote_ticks(self.config.instrument_id)
        self.seen = 0

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.seen += 1
        if self.seen == AT:
            self._enter(float(tick.ask_price), {"dip": True})


class TestAnNfiStopFollowsAPartlyFilledEntry:
    """NFI places its stop on the first fill, so a later part would be left without one.
    The stop is off by default; this desk sets a far one so there is a stop to follow."""

    def _stop(self, size: int):
        engine = BacktestEngine(
            BacktestEngineConfig(trader_id="TEST-001", logging=LoggingConfig(bypass_logging=True))
        )
        engine.add_venue(
            venue=PUMP.id.venue,
            oms_type=OmsType.NETTING,
            account_type=AccountType.CASH,
            base_currency=None,
            starting_balances=[Money(50_000.0, USDT)],
            fee_model=CoinFee(),
        )
        engine.add_instrument(PUMP)
        engine.add_data(_steady(5, size=size))
        bar_type = BarType.from_str(f"{PUMP.id}-5-MINUTE-LAST-EXTERNAL")
        config = NfiV3Config(instrument_id=PUMP.id, bar_type=bar_type, stop_fraction=0.99)
        probe = NfiV3Probe(config)
        engine.add_strategy(probe)
        engine.run()
        (buy,) = [o for o in engine.cache.orders() if o.side == OrderSide.BUY]
        fills = [e for e in buy.events if type(e).__name__ == "OrderFilled"]
        (stop,) = [o for o in engine.cache.orders() if o.order_type == OrderType.STOP_MARKET]
        return len(fills), stop

    def test_the_stop_grows_with_each_part(self) -> None:
        parts, stop = self._stop(600_000)
        assert parts >= 2
        assert stop.quantity == Quantity.from_str("1589608.8")

    def test_one_fill_gives_the_same_stop(self) -> None:
        """The control: the buy fills whole and the stop is the wallet's from the start."""
        parts, stop = self._stop(50_000_000)
        assert parts == 1
        assert stop.quantity == Quantity.from_str("1589608.8")


#: The longest spot names the scanner has seated, and one longer than any listed.
LONG_SYMBOLS = (
    "STRKUSDT-SPOT",
    "VIRTUALUSDT-SPOT",
    "FARTCOINUSDT-SPOT",
    "1000000BABYDOGEUSDT-SPOT",
)


class TestABybitOrderIdFitsOrderLinkId:
    """`O-20261225-122101-001-STRKUSDT_SPOT_BND_3m_BYBIT-2` is 51 characters; Bybit's
    `orderLinkId` takes 45 and refused every entry with 170003 "An unknown parameter"."""

    def _ids(self, monkeypatch, symbol: str, *, uuid: bool = True) -> list[str]:
        monkeypatch.setenv("TRADING_VENUES", "MT5,BYBIT")
        monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v2 nfi_v3 nfi_v6")
        monkeypatch.setenv("TRADING_SCAN_BYBIT", "1")
        ids = []
        for built in desks.for_symbol("BYBIT", symbol):
            config = built.config
            if not uuid:
                config = type(config)(
                    **{**msgspec.structs.asdict(config), "use_uuid_client_order_ids": False}
                )
            strategy = type(built)(config)
            clock, cache = TestClock(), Cache(database=None)
            msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
            portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=clock)
            strategy.register(TraderId("TESTER-001"), portfolio, msgbus, cache, clock)
            strategy.order_factory.set_client_order_id_count(99_998)
            order = strategy.order_factory.market(
                strategy.config.instrument_id, OrderSide.BUY, Quantity.from_int(1)
            )
            ids.append(order.client_order_id.value)
        assert ids
        return ids

    @pytest.mark.parametrize("symbol", LONG_SYMBOLS)
    def test_every_desk_s_order_id_fits_the_venue(self, monkeypatch, symbol: str) -> None:
        """At the 99,999th order of the desk: a count makes a tagged id longer with time."""
        ids = self._ids(monkeypatch, symbol)
        assert max(map(len, ids)) <= desks.ORDER_ID_LIMIT["bybit"], ids
        assert len(set(ids)) == len(ids)

    def test_the_tagged_id_the_venue_refused_does_not_fit(self, monkeypatch) -> None:
        """The control: the ids that were refused fail the same assertion."""
        ids = self._ids(monkeypatch, "STRKUSDT-SPOT", uuid=False)
        assert min(map(len, ids)) > desks.ORDER_ID_LIMIT["bybit"], ids

    def test_another_venue_keeps_its_tagged_ids(self, monkeypatch) -> None:
        """An MT5 desk's ids, and so every order it left open, are unchanged."""
        monkeypatch.setenv("TRADING_VENUES", "MT5,BYBIT")
        monkeypatch.setenv("TRADING_STRATEGIES", "grid_mm")
        monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
        built, _ = desks.build("MT5", qualify=True)
        assert built
        assert not any(s.config.use_uuid_client_order_ids for s in built)


class Quiet(Probe):
    """A rule with no rejection handler: what the 21 other bracketed rules are."""

    def on_order_rejected(self, event) -> None:
        pass


def _live(probe_type: type = Probe):
    """A strategy over the engines a node runs, with a venue that answers as told."""
    trader, clock = TraderId("TESTER-001"), TestClock()
    msgbus = MessageBus(trader_id=trader, clock=clock)
    cache = Cache(database=None)
    cache.add_instrument(PUMP)
    usdt = Money(50_000, USDT)
    balance = AccountBalance(usdt, Money(0, USDT), usdt)
    state = AccountState(ACCOUNT, AccountType.CASH, None, True, [balance], [], {}, UUID4(), 0, 0)
    cache.add_account(AccountFactory.create(state))
    portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=clock)
    engines = [
        DataEngine(msgbus=msgbus, cache=cache, clock=clock),
        RiskEngine(portfolio=portfolio, msgbus=msgbus, cache=cache, clock=clock),
        ExecutionEngine(msgbus=msgbus, cache=cache, clock=clock),
        OrderEmulator(portfolio=portfolio, msgbus=msgbus, cache=cache, clock=clock),
    ]
    venue = MockExecutionClient(
        ClientId("BYBIT"), PUMP.id.venue, AccountType.CASH, None, msgbus, cache, clock,
        oms_type=OmsType.NETTING,
    )  # fmt: skip
    venue._set_account_id(ACCOUNT)
    engines[2].register_client(venue)
    bar_type = BarType.from_str(f"{PUMP.id}-5-MINUTE-LAST-EXTERNAL")
    config = ProtectedConfig(instrument_id=PUMP.id, bar_type=bar_type)
    probe = probe_type(config, ATR, 0)
    probe.register(trader_id=trader, portfolio=portfolio, msgbus=msgbus, cache=cache, clock=clock)
    for engine in engines:
        engine.start()
    probe.start()
    cache.add_quote_tick(_quote(MARKET - 0.000001, MARKET, 1))
    probe._enter(1, MARKET, ATR)
    entry = next(o for o in cache.orders() if o.side == OrderSide.BUY)
    venue.generate_order_submitted(entry.strategy_id, PUMP.id, entry.client_order_id, 0)
    return probe, venue, entry


def _reject(venue, entry) -> None:
    reason = "170003 An unknown parameter was sent."
    venue.generate_order_rejected(
        entry.strategy_id, PUMP.id, entry.client_order_id, reason, 0, False
    )


class TestARejectedEntryLeavesNoStop:
    """The legs carry no contingency, so a rejected entry left its emulated stop armed: a
    sell of coin never bought, live until it triggered."""

    def test_the_stop_goes_with_the_rejected_entry(self) -> None:
        probe, venue, entry = _live()
        _reject(venue, entry)
        assert probe.cache.orders_emulated() == []

    def test_a_rule_without_the_handler_drops_it_on_the_next_bar(self) -> None:
        probe, venue, entry = _live(Quiet)
        _reject(venue, entry)
        assert probe.cache.orders_emulated() != []
        advance(probe, probe._trailing, MARKET)
        assert probe.cache.orders_emulated() == []

    def test_an_accepted_entry_keeps_its_stop(self) -> None:
        """The control: the entry is working, so the stop stays armed through the bar."""
        probe, venue, entry = _live()
        coid = entry.client_order_id
        venue.generate_order_accepted(entry.strategy_id, PUMP.id, coid, VenueOrderId("V-1"), 0)
        advance(probe, probe._trailing, MARKET)
        (stop,) = probe.cache.orders_emulated()
        assert stop.order_type == OrderType.STOP_MARKET


VIRTUAL_COIN = Currency("VIRTUAL", 8, 0, "VIRTUAL", CurrencyType.CRYPTO)
Currency.register(VIRTUAL_COIN)
for _coin in (PUMP_COIN, VIRTUAL_COIN):
    nautilus_pyo3.Currency.register(
        nautilus_pyo3.Currency(_coin.code, 8, 0, _coin.code, nautilus_pyo3.CurrencyType.CRYPTO),
        overwrite=False,
    )
VIRTUAL = CurrencyPair.from_dict(
    {
        **CurrencyPair.to_dict(PUMP),
        "id": "VIRTUALUSDT-SPOT.BYBIT",
        "raw_symbol": "VIRTUALUSDT",
        "base_currency": "VIRTUAL",
        "size_precision": 2,
        "size_increment": "0.01",
        "min_quantity": "0.1",
    }
)
#: Owners from the production cache: the naming before #617, and after it.
OWNERS = {
    VIRTUAL: "Bands-VIRTUALUSDT-SPOT_BND_3m_BYBIT",
    PUMP: "Bands-PUMPUSDT_SPOT_BND_5m_BYBIT",
}


class Coins:
    """The wallet read, per coin, or failing."""

    def __init__(self, coins: dict[Currency, str] | None) -> None:
        self.coins = coins

    async def request_account_state(self, account_type, account_id):
        if self.coins is None:
            raise RuntimeError("wallet read failed")
        balances = [
            AccountBalance(Money(qty, coin), Money(0, coin), Money(qty, coin))
            for coin, qty in self.coins.items()
        ]
        state = AccountState(ACCOUNT, AccountType.CASH, None, True, balances, [], {}, UUID4(), 0, 0)
        return SimpleNamespace(to_dict=lambda: AccountState.to_dict(state))


class SpotClient(MockLiveExecutionClient):
    """A live client with the Bybit spot client's own position reports."""

    generate_position_status_reports = (
        SpotClosingBybitExecutionClient.generate_position_status_reports
    )
    _wallet = SpotClosingBybitExecutionClient._wallet


def _restored(cache: Cache, instrument, qty: str) -> Position:
    """A long as the Redis cache restores it: the netting id of its production owner."""
    owner = StrategyId(OWNERS[instrument])
    factory = OrderFactory(TraderId("TESTER-001"), owner, TestClock())
    order = factory.market(instrument.id, OrderSide.BUY, Quantity.from_str(qty))
    fill = TestEventStubs.order_filled(
        order,
        instrument,
        account_id=ACCOUNT,
        position_id=PositionId(f"{instrument.id}-{owner}"),
        last_px=Price.from_str("0.003127"),
        trade_id=TradeId(f"T-{instrument.id.symbol}"),
    )
    position = Position(instrument, fill)
    cache.add_position(position, OmsType.NETTING)
    return position


def _started(holdings: dict, coins: dict[Currency, str] | None) -> tuple[bool, Cache]:
    """Nautilus's start-up reconciliation, mass status and all, over the restored cache."""
    cache = Cache(database=None)
    for instrument, qty in holdings.items():
        cache.add_instrument(instrument)
        _restored(cache, instrument, qty)
    cache.add_account(TestExecStubs.cash_account(account_id=ACCOUNT))
    loop = asyncio.new_event_loop()
    clock = LiveClock()
    msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
    Portfolio(msgbus=msgbus, cache=cache, clock=clock)
    engine = LiveExecutionEngine(loop=loop, msgbus=msgbus, cache=cache, clock=clock)
    client = SpotClient(
        loop, ClientId("BYBIT"), PUMP.id.venue, AccountType.CASH, None,
        InstrumentProvider(), msgbus, cache, clock, oms_type=OmsType.NETTING,
    )  # fmt: skip
    client._product_types = [nautilus_pyo3.BybitProductType.SPOT]
    client._http_client = Coins(coins)
    client._written_off = set()
    client.pyo3_account_id = nautilus_pyo3.AccountId(ACCOUNT.value)
    engine.register_client(client)
    try:
        engine.start()
        reconciled = loop.run_until_complete(engine.reconcile_execution_state())
        loop.run_until_complete(asyncio.sleep(0.2))
        engine.stop()
        loop.run_until_complete(asyncio.sleep(0.05))
    finally:
        loop.close()
    return reconciled, cache


class TestStartUpReconcilesOverDust:
    """The write-off's trade id ran to 83 characters against Nautilus's 36: the report raised
    and the node could not reconcile, so it never started."""

    def test_the_production_dust_is_written_off_and_the_node_starts(self) -> None:
        holdings = {VIRTUAL: "0.01", PUMP: "0.1"}
        reconciled, cache = _started(holdings, {VIRTUAL_COIN: "0.00979", PUMP_COIN: "0.0585"})
        assert reconciled
        assert cache.positions_open() == []

    def test_a_sellable_holding_is_kept(self) -> None:
        """The control: 5 PUMP in the wallet stays the long it was."""
        reconciled, cache = _started({PUMP: "5.0"}, {PUMP_COIN: "5.0"})
        assert reconciled
        assert [p.quantity for p in cache.positions_open()] == [Quantity.from_str("5.0")]

    def test_a_failed_wallet_read_does_not_stop_the_start(self) -> None:
        reconciled, cache = _started({PUMP: "5.0"}, None)
        assert reconciled
        assert len(cache.positions_open()) == 1

    def test_a_write_off_that_fails_leaves_the_rest_reconciled(self, monkeypatch) -> None:
        def broken(client, position, ts):
            raise ValueError("'value' out of range [1, 36], was 83")

        monkeypatch.setattr(bybit_execution, "write_off", broken)
        reconciled, cache = _started({PUMP: "0.1"}, {PUMP_COIN: "0.0585"})
        assert reconciled
        assert len(cache.positions_open()) == 1

    def test_a_report_that_fails_gives_the_cache_s_own(self, monkeypatch) -> None:
        def broken(*args):
            raise ValueError("'value' out of range [1, 36], was 77")

        monkeypatch.setattr(bybit_execution, "held_reports", broken)
        reconciled, cache = _started({PUMP: "5.0"}, {PUMP_COIN: "1.0"})
        assert reconciled
        assert [p.quantity for p in cache.positions_open()] == [Quantity.from_str("5.0")]

    def test_a_dust_order_left_accepted_is_cancelled_first(self) -> None:
        """The failed attempt left its order accepted; the next one clears it, then closes."""
        cache = Cache(database=None)
        cache.add_instrument(PUMP)
        position = _restored(cache, PUMP, "0.1")
        client = _client(cache, "0.0585")
        factory = OrderFactory(TraderId("TESTER-001"), position.strategy_id, TestClock())
        factory.set_client_order_id_count(1)
        left = factory.market(PUMP.id, OrderSide.SELL, position.quantity, tags=["DUST"])
        cache.add_order(left, position_id=position.id)
        ids = (left.strategy_id, PUMP.id, left.client_order_id)
        client.generate_order_submitted(*ids, 0)
        client.generate_order_accepted(*ids, VenueOrderId("DUST-x"), 0)
        _reports(cache, "0.0585", client)
        assert cache.orders_open() == []
        assert cache.positions_open() == []


class TestAWriteOffReadsWhatItWritesOff:
    """A report asked for one coin read only that coin's balance, then wrote off every other
    long as holding nothing; and a write-off that raised was never tried again."""

    def _two(self, virtual: str) -> Cache:
        cache = Cache(database=None)
        for instrument in (PUMP, VIRTUAL):
            cache.add_instrument(instrument)
        _restored(cache, PUMP, "5.0")
        _restored(cache, VIRTUAL, virtual)
        return cache

    def test_a_report_for_one_coin_writes_off_no_other(self) -> None:
        cache = self._two("5.0")
        client = _client(cache, None)
        client._http_client = Coins({PUMP_COIN: "5.0", VIRTUAL_COIN: "5.0"})
        (report,), _ = _reports(cache, None, client, instrument_id=PUMP.id)
        assert report.instrument_id == PUMP.id
        assert len(cache.positions_open()) == 2

    def test_a_coin_the_wallet_read_did_not_cover_is_not_reported(self) -> None:
        """An unread balance is not an empty one: no flat report for it."""
        cache = self._two("5.0")
        wallet = {PUMP.id: Decimal("5.0")}
        reports = held_reports(cache, PUMP.id.venue, ACCOUNT, wallet, 0)
        assert [r.instrument_id for r in reports] == [PUMP.id]

    def test_dust_beside_a_sellable_holding_at_start(self) -> None:
        """The dust goes; the sellable holding beside it is kept."""
        reconciled, cache = _started(
            {PUMP: "5.0", VIRTUAL: "0.01"}, {PUMP_COIN: "5.0", VIRTUAL_COIN: "0.00979"}
        )
        assert reconciled
        assert [p.instrument_id for p in cache.positions_open()] == [PUMP.id]

    def test_a_write_off_that_failed_is_tried_again(self, monkeypatch) -> None:
        cache = Cache(database=None)
        cache.add_instrument(PUMP)
        _restored(cache, PUMP, "0.1")
        client = _client(cache, "0.0585")
        real = bybit_execution.write_off

        def broken(client, position, ts):
            raise ValueError("'value' out of range [1, 36], was 83")

        monkeypatch.setattr(bybit_execution, "write_off", broken)
        _reports(cache, "0.0585", client)
        assert len(cache.positions_open()) == 1
        monkeypatch.setattr(bybit_execution, "write_off", real)
        _reports(cache, "0.0585", client)
        assert cache.positions_open() == []


def _row(link: str, status: str = "New", order_id: str = "2377999431900597504") -> dict:
    """An order as Bybit's demo returns it on spot, `smpGroup` a string and all."""
    return {
        "symbol": "PUMPUSDT",
        "orderId": order_id,
        "orderLinkId": link,
        "side": "Buy",
        "orderType": "Limit",
        "timeInForce": "PostOnly",
        "orderStatus": status,
        "price": "0.003100",
        "qty": "1000.0",
        "cumExecQty": "0",
        "avgPrice": "",
        "triggerPrice": "0.000000",
        "smpGroup": "0",
        "smpType": "None",
        "createdTime": "1798215601000",
        "updatedTime": "1798215602000",
    }


def _ordered(link: str) -> Cache:
    cache = Cache(database=None)
    cache.add_instrument(PUMP)
    factory = OrderFactory(TraderId("TESTER-001"), StrategyId("GridMm-PUMP"), TestClock())
    order = factory.limit(
        PUMP.id,
        OrderSide.BUY,
        Quantity.from_str("1000.0"),
        Price.from_str("0.003100"),
        post_only=True,
        client_order_id=ClientOrderId(link),
    )
    cache.add_order(order)
    return cache


def _orders_client(cache: Cache, realtime: list, history: list) -> SimpleNamespace:
    warned: list[str] = []
    client = SimpleNamespace(
        _product_types=[nautilus_pyo3.BybitProductType.SPOT],
        _cache=cache,
        _clock=TestClock(),
        _log=SimpleNamespace(warning=warned.append, error=warned.append),
        venue=PUMP.id.venue,
        account_id=ACCOUNT,
        warned=warned,
    )

    async def rows(path, query, pages=10):
        return list(realtime if path.endswith("realtime") else history)

    client._reads_back = lambda: True
    for name in ("_category", "_raw", "_gone", "_query"):
        setattr(client, name, getattr(SpotClosingBybitExecutionClient, name).__get__(client))
    client._rows = rows
    client._report = lambda row, ts, category=None: SpotClosingBybitExecutionClient._report(
        client, row, ts, category
    )
    return client


class TestSpotOrdersAreReadDespiteTheStringSmpGroup:
    """Nautilus 1.231 fails every Bybit order report on `smpGroup: "0"`, so a resting order
    was never accepted or cancelled from the venue, and the inflight check rejected it live."""

    def test_a_resting_post_only_bid_reads_as_accepted(self) -> None:
        report = bybit_execution.order_report(_row("a"), PUMP, ACCOUNT, 0)
        assert report.order_status == OrderStatus.ACCEPTED
        assert report.client_order_id == ClientOrderId("a")
        assert report.post_only
        assert report.price == Price.from_str("0.003100")
        assert report.avg_px is None

    def test_a_cancelled_one_reads_as_cancelled(self) -> None:
        """The control: the status is read, not defaulted."""
        report = bybit_execution.order_report(_row("a", "Cancelled"), PUMP, ACCOUNT, 0)
        assert report.order_status == OrderStatus.CANCELED

    def test_the_node_s_orders_are_reported_and_another_s_are_counted_not_adopted(self) -> None:
        """An order this node never placed would become an EXTERNAL order on reconciliation;
        the failing parse adopted none, and neither does this - it warns instead."""
        cache = _ordered("ours")
        client = _orders_client(cache, [_row("ours"), _row("theirs", order_id="9")], [])
        command = SimpleNamespace(instrument_id=PUMP.id, open_only=True)
        run = SpotClosingBybitExecutionClient.generate_order_status_reports(client, command)
        reports = asyncio.run(run)
        assert [r.client_order_id for r in reports] == [ClientOrderId("ours")]
        assert any("did not place" in line for line in client.warned)

    def test_an_order_gone_from_the_open_list_is_found_in_the_history(self) -> None:
        """A cancel the venue confirmed leaves `/realtime`: the inflight check must still read
        CANCELED rather than nothing, which it resolves as a rejection after five tries."""
        cache = _ordered("ours")
        client = _orders_client(cache, [], [_row("ours", "Cancelled")])
        command = SimpleNamespace(
            instrument_id=PUMP.id, client_order_id=ClientOrderId("ours"), venue_order_id=None
        )
        run = SpotClosingBybitExecutionClient.generate_order_status_report(client, command)
        assert asyncio.run(run).order_status == OrderStatus.CANCELED


class TestASpotAmendIsReadBackFromTheVenue:
    """The adapter amends a demo order over HTTP, then reads it back and fails on `smpGroup`,
    and reports the amend refused while the order rests at the new price."""

    LOST = "Order lookup failed after amendment: JSON error: invalid type: string"

    def _run(self, rows: list, reason: str, cache: Cache | None = None) -> SimpleNamespace:
        client = _orders_client(cache or _ordered("ours"), rows, [])
        client.cancelled = []
        client.generate_order_canceled = lambda *a: client.cancelled.append(a[2])
        client.updated, client.rejected = [], []
        client.generate_order_updated = lambda *a: client.updated.append(a)
        client.create_task = asyncio.run
        client._amended = lambda *a: SpotClosingBybitExecutionClient._amended(client, *a)
        sid, cid = StrategyId("GridMm-PUMP"), ClientOrderId("ours")
        with patch.object(
            bybit_execution.BybitExecutionClient,
            "generate_order_modify_rejected",
            lambda self, *a: client.rejected.append(a),
        ):
            SpotClosingBybitExecutionClient.generate_order_modify_rejected(
                client, sid, PUMP.id, cid, None, reason, 0
            )
        return client

    def test_an_amend_the_venue_made_is_reported_as_an_update_at_its_price(self) -> None:
        moved = _row("ours") | {"price": "0.003200"}
        client = self._run([moved], self.LOST)
        assert client.rejected == []
        (update,) = client.updated
        assert update[5] == Price.from_str("0.003200")

    def test_with_no_live_order_at_the_venue_the_refusal_stands(self) -> None:
        """The control: a read-back finding nothing does not invent an update."""
        client = self._run([], self.LOST)
        assert client.updated == []
        assert len(client.rejected) == 1

    def test_any_other_refusal_passes_through(self) -> None:
        client = self._run([_row("ours")], "170131 insufficient balance")
        assert client.updated == []
        assert len(client.rejected) == 1


def _open_orders(*links: str) -> Cache:
    """Accepted bids in a cache, as the node holds its resting quotes."""
    from nautilus_trader.test_kit.stubs.events import TestEventStubs

    cache = Cache(database=None)
    cache.add_instrument(PUMP)
    factory = OrderFactory(TraderId("TESTER-001"), StrategyId("GridMm-PUMP"), TestClock())
    for link in links:
        order = factory.limit(
            PUMP.id, OrderSide.BUY, Quantity.from_str("1000.0"),
            Price.from_str("0.003100"), client_order_id=ClientOrderId(link),
        )  # fmt: skip
        cache.add_order(order)
        for event in (TestEventStubs.order_submitted, TestEventStubs.order_accepted):
            order.apply(event(order))
            cache.update_order(order)
    return cache


class TestASpotCancelAllIsReadBackFromTheVenue:
    """Bybit cancels on a spot cancel-all and its reply fails on `smpGroup`, so the orders
    stayed open in the cache: a market maker waiting for them to clear waited for good."""

    def test_only_the_orders_gone_from_the_venue_are_reported_cancelled(self) -> None:
        """`kept` still rests at the venue - the control - and stays open."""
        client = _orders_client(_open_orders("gone", "kept"), [_row("kept")], [])
        cancelled: list = []
        client.generate_order_canceled = lambda *a: cancelled.append(a[2])
        asyncio.run(
            SpotClosingBybitExecutionClient._cancelled_since(
                client, PUMP.id, StrategyId("GridMm-PUMP")
            )
        )
        assert cancelled == [ClientOrderId("gone")]


class TestASpotAmendThatFoundTheOrderGone(TestASpotAmendIsReadBackFromTheVenue):
    """Bybit cancels a post-only order an amend would cross and says only 170213 to the next
    amend; the cancel was never reported, so the ask stayed open in the cache for good."""

    GONE = "Bybit error 170213: Order does not exist."

    def test_a_vanished_unfilled_order_is_reported_cancelled(self) -> None:
        cache = _open_orders("ours")
        client = self._run([], self.GONE, cache)
        assert client.cancelled == [ClientOrderId("ours")]
        assert client.rejected == []

    def test_one_still_resting_is_an_update_not_a_cancel(self) -> None:
        """The control: 170213 with the order found live reports where it rests."""
        cache = _open_orders("ours")
        client = self._run([_row("ours")], self.GONE, cache)
        assert client.cancelled == []
        assert len(client.updated) == 1

    def test_a_failed_read_back_is_not_taken_for_a_gone_order(self) -> None:
        """A REST blip on the read-back, twice, is not an empty read: no cancel, the refusal
        stands, so a possibly resting order stays tracked. The empty read is the control."""
        cache = _open_orders("ours")
        client = self._run([], self.GONE, cache)

        async def down(path, query, pages=10):
            raise OSError("network down")

        client._rows = down
        client.cancelled, client.rejected = [], []
        with patch.object(
            bybit_execution.BybitExecutionClient,
            "generate_order_modify_rejected",
            lambda self, *a: client.rejected.append(a),
        ):
            SpotClosingBybitExecutionClient.generate_order_modify_rejected(
                client, StrategyId("GridMm-PUMP"), PUMP.id, ClientOrderId("ours"), None,
                self.GONE, 0,
            )  # fmt: skip
        assert client.cancelled == []
        assert len(client.rejected) == 1

    def test_an_order_the_venue_rejected_on_the_amend_is_reported_cancelled(self) -> None:
        """Realtime still lists it, Rejected for taking liquidity: ended, so cancelled. On demo
        microprice's bid sat open in the cache for four minutes with none at the venue."""
        cache = _open_orders("ours")
        rejected = _row("ours", "Rejected") | {"rejectReason": "EC_PostOnlyWillTakeLiquidity"}
        client = self._run([rejected], self.GONE, cache)
        assert client.cancelled == [ClientOrderId("ours")]

    def test_an_ended_order_with_a_fill_not_yet_seen_is_left_to_its_fill(self) -> None:
        """The control: 5 filled at the venue and none in the cache - the fill is on its way,
        and a cancel ahead of it would close the order under it."""
        cache = _open_orders("ours")
        part = _row("ours", "PartiallyFilledCanceled") | {"cumExecQty": "5"}
        client = self._run([part], self.GONE, cache)
        assert client.cancelled == []
        assert len(client.rejected) == 1


#: `/v5/order/amend` bodies in Bybit v5's documented shape, not recorded: recording one means
#: amending a live order. The symbol and ids are this file's PUMP order.
AMEND = json.loads((Path(__file__).parent / "fixtures" / "bybit_amend.json").read_text())


class _Amending(SpotClosingBybitExecutionClient):
    """The client with the framework's read-only fields shadowed, so a test can set them."""

    _cache = _clock = _log = venue = account_id = None


def _resting(post_only: bool) -> Cache:
    cache = Cache(database=None)
    cache.add_instrument(PUMP)
    factory = OrderFactory(TraderId("TESTER-001"), StrategyId("GridMm-PUMP"), TestClock())
    order = factory.limit(
        PUMP.id, OrderSide.BUY, Quantity.from_str("1000.0"), Price.from_str("0.003100"),
        post_only=post_only, client_order_id=ClientOrderId("ours"),
    )  # fmt: skip
    cache.add_order(order)
    for event in (TestEventStubs.order_submitted, TestEventStubs.order_accepted):
        order.apply(event(order))
        cache.update_order(order)
    return cache


class TestADemoAmendIsOurOwnPost:
    """Nautilus amends a demo order, then reads it back through the `smpGroup` parse that
    fails: an ERROR line and two extra GETs per amend, 888 in the first 40 minutes of
    2026-12-27. The amend is now our own POST, and its `retCode` is the answer."""

    def _run(self, answer, *, post_only=False, realtime=(), reads_back=True, trigger=None):
        client = _Amending.__new__(_Amending)
        client._cache, client._clock = _resting(post_only), TestClock()
        client._log = SimpleNamespace(warning=lambda m: None, error=lambda m: None)
        client.venue, client.account_id = PUMP.id.venue, ACCOUNT
        client._product_types = [nautilus_pyo3.BybitProductType.SPOT]
        client._is_demo = True
        client._reads_back = lambda: reads_back
        client.posts, client.reads, client.nautilus = [], [], []
        client.updated, client.rejected, client.cancelled = [], [], []

        def post(path, params, window_ms):
            client.posts.append((path, params, window_ms))
            if isinstance(answer, Exception):
                raise answer
            return answer

        async def rows(path, query, pages=10):
            client.reads.append(path)
            return list(realtime)

        async def nautilus(self, command):
            client.nautilus.append(command)

        client._post, client._rows = post, rows
        client.generate_order_updated = lambda *a: client.updated.append(a)
        client.generate_order_canceled = lambda *a: client.cancelled.append(a[2])
        command = SimpleNamespace(
            client_order_id=ClientOrderId("ours"), instrument_id=PUMP.id, quantity=None,
            price=Price.from_str("0.003200"), trigger_price=trigger, params=None,
        )  # fmt: skip
        base = bybit_execution.BybitExecutionClient
        with (
            patch.object(base, "_modify_order", nautilus),
            patch.object(
                base, "generate_order_modify_rejected", lambda s, *a: client.rejected.append(a)
            ),
        ):
            asyncio.run(client._modify_order(command))
        return client

    def test_an_accepted_amend_is_an_update_at_the_new_price_with_no_read(self) -> None:
        client = self._run(AMEND["made"])
        ((path, params, window),) = client.posts
        assert path == "/v5/order/amend"
        assert params == {
            "category": "spot", "symbol": "PUMPUSDT", "orderLinkId": "ours", "price": "0.003200"
        }  # fmt: skip
        assert window == bybit_execution.AMEND_WINDOW_MS < bybit_execution.RECV_WINDOW_MS
        (update,) = client.updated
        assert (update[4], update[5]) == (Quantity.from_str("1000.0"), Price.from_str("0.003200"))
        assert client.reads == []
        assert client.rejected == []

    def test_an_accepted_post_only_amend_the_venue_then_rejected_is_a_cancel(self) -> None:
        """Bybit accepts an amend that would cross, then rejects the order; only a read sees
        it, as the order topic fails to parse. 8 of 888 demo amends on 2026-12-27."""
        rejected = _row("ours", "Rejected") | {"rejectReason": "EC_PostOnlyWillTakeLiquidity"}
        client = self._run(AMEND["made"], post_only=True, realtime=[rejected])
        assert client.cancelled == [ClientOrderId("ours")]
        assert client.updated == []

    def test_an_accepted_post_only_amend_found_resting_is_an_update(self) -> None:
        """The control: the read finds it live at the new price."""
        moved = _row("ours") | {"price": "0.003200"}
        client = self._run(AMEND["made"], post_only=True, realtime=[moved])
        (update,) = client.updated
        assert update[5] == Price.from_str("0.003200")
        assert client.cancelled == []

    def test_a_refused_amend_is_a_modify_rejected_with_bybits_reason(self) -> None:
        client = self._run(AMEND["refused"], realtime=[_row("ours")])
        ((*_, reason, _ts),) = client.rejected
        assert "10001" in reason
        assert client.reads == []
        assert client.updated == []

    def test_an_amend_finding_the_order_gone_is_read_back(self) -> None:
        """170213: the read finds nothing at the venue and the order is reported cancelled,
        rather than left open in the cache as a refused amend."""
        client = self._run(AMEND["gone"])
        assert client.reads == ["/v5/order/realtime"]
        assert client.cancelled == [ClientOrderId("ours")]
        assert client.rejected == []

    def test_a_timed_out_amend_is_read_back_and_reported_where_it_rests(self) -> None:
        """A timeout says nothing about whether Bybit made the amend; the read does."""
        moved = _row("ours") | {"price": "0.003200"}
        client = self._run(TimeoutError("timed out"), realtime=[moved])
        assert client.reads == ["/v5/order/realtime"]
        (update,) = client.updated
        assert update[5] == Price.from_str("0.003200")

    @pytest.mark.parametrize(
        ("reads_back", "trigger"), [(False, None), (True, Price.from_str("0.003000"))]
    )
    def test_any_other_amend_still_goes_to_nautilus(self, reads_back, trigger) -> None:
        """The control: a client that does not read back, and a trigger-price amend, which
        this POST does not carry, go to Nautilus and never to our POST."""
        client = self._run(AMEND["made"], reads_back=reads_back, trigger=trigger)
        assert len(client.nautilus) == 1
        assert client.posts == []
        assert client.updated == []


class TestASpotCancelThatFoundTheOrderGone:
    """Bybit had already cancelled the order, the cancel came back 170213, and the order
    stayed open in the cache: the desk re-sent its cancel every second and quoted nothing."""

    GONE = "Bybit error 170213: Order does not exist."

    def _run(self, rows: list | None, reason: str = GONE) -> SimpleNamespace:
        client = _orders_client(_open_orders("ours"), [], [])
        client.cancelled, client.rejected = [], []
        client.generate_order_canceled = lambda *a: client.cancelled.append(a[2])
        client.create_task = asyncio.run

        async def read(query):
            return rows

        client._read = read
        client._cancel_gone = lambda *a: SpotClosingBybitExecutionClient._cancel_gone(client, *a)
        with patch.object(
            bybit_execution.BybitExecutionClient,
            "generate_order_cancel_rejected",
            lambda self, *a: client.rejected.append(a),
        ):
            SpotClosingBybitExecutionClient.generate_order_cancel_rejected(
                client, StrategyId("GridMm-PUMP"), PUMP.id, ClientOrderId("ours"), None,
                reason, 0,
            )  # fmt: skip
        return client

    def test_an_order_the_venue_cancelled_is_reported_cancelled(self) -> None:
        client = self._run([_row("ours", "Cancelled")])
        assert client.cancelled == [ClientOrderId("ours")]
        assert client.rejected == []

    def test_an_order_the_venue_has_no_record_of_is_reported_cancelled(self) -> None:
        client = self._run([])
        assert client.cancelled == [ClientOrderId("ours")]

    def test_one_still_resting_keeps_the_refusal(self) -> None:
        """The control: 170213 with the order found live is not taken for a cancel."""
        client = self._run([_row("ours")])
        assert client.cancelled == []
        assert len(client.rejected) == 1

    def test_a_failed_read_is_not_taken_for_a_gone_order(self) -> None:
        client = self._run(None)
        assert client.cancelled == []
        assert len(client.rejected) == 1

    def test_an_ended_order_with_a_fill_not_yet_seen_is_left_to_its_fill(self) -> None:
        client = self._run([_row("ours", "PartiallyFilledCanceled") | {"cumExecQty": "5"}])
        assert client.cancelled == []
        assert len(client.rejected) == 1

    def test_any_other_refusal_passes_through(self) -> None:
        client = self._run([_row("ours", "Cancelled")], "170131 insufficient balance")
        assert client.cancelled == []
        assert len(client.rejected) == 1


class TestAStopSellWaitsForTheCancelThatFreesItsCoin:
    """Stopping, a desk cancels its asks and sells the coin they lock. Sent together, the sell
    reached Bybit first and was refused for coin still locked, leaving 233.5 CAP on demo."""

    def _sent(self, tags: list[str]) -> list[str]:
        sent: list[str] = []

        async def cancel_all(self, command):
            await asyncio.sleep(0.05)
            sent.append("cancel-all")

        async def submit(self, command):
            sent.append("sell")

        async def scenario():
            client = SpotClosingBybitExecutionClient.__new__(SpotClosingBybitExecutionClient)
            client._loop = asyncio.get_running_loop()
            client._cancelling = {}
            client._reads_back = lambda: False
            sell = SimpleNamespace(
                instrument_id=PUMP.id, tags=tags, is_reduce_only=False
            )  # fmt: skip
            await asyncio.gather(
                client._cancel_all_orders(SimpleNamespace(instrument_id=PUMP.id)),
                client._submit_order(SimpleNamespace(order=sell, params=None)),
            )

        base = bybit_execution.BybitExecutionClient
        with (
            patch.object(base, "_cancel_all_orders", cancel_all),
            patch.object(base, "_submit_order", submit),
        ):
            asyncio.run(scenario())
        return sent

    def test_the_locked_coin_sell_goes_after_the_cancel_all(self) -> None:
        assert self._sent(["MM_STOP_LOCKED"]) == ["cancel-all", "sell"]

    def test_any_other_order_is_not_held(self) -> None:
        """The control: an untagged order does not wait on a cancel-all."""
        assert self._sent([]) == ["sell", "cancel-all"]


def _submitted(link: str = "ours") -> Cache:
    """A post-only bid the node has sent and heard nothing back about."""
    cache = _ordered(link)
    order = cache.order(ClientOrderId(link))
    order.apply(TestEventStubs.order_submitted(order))
    cache.update_order(order)
    return cache


class Venue:
    """Bybit as the read-back meets it: scripted reads, then cancels, each a list of answers
    taken in turn, the last repeated. An exception in a script is raised, as a failed request."""

    def __init__(self, reads: list, cancels: list | None = None) -> None:
        self.reads, self.cancels = reads, cancels or [{"retCode": 0, "result": {"orderId": "9"}}]
        self.read, self.cancelled = 0, 0

    @staticmethod
    def _next(script: list, n: int):
        answer = script[min(n, len(script) - 1)]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def rows(self, path, query, pages=10):
        if path.endswith("realtime"):
            self.read += 1
            return list(self._next(self.reads, self.read - 1))
        return []

    def cancel(self, path, params):
        self.cancelled += 1
        return self._next(self.cancels, self.cancelled - 1)


def _settled(venue: Venue, cache: Cache | None = None, placed: bool = False) -> SimpleNamespace:
    """`_settle` run to its end on a client over `venue`, its sleeps advancing a test clock."""
    cache = cache or _submitted()
    client = _orders_client(cache, [], [])
    client._rows = venue.rows
    client._post = venue.cancel
    client.reported, client.accepted, client.cancelled, client.rejected = [], [], [], []
    client._send_order_status_report = client.reported.append
    client.generate_order_accepted = lambda *a: client.accepted.append(a[2])
    client.generate_order_canceled = lambda *a: client.cancelled.append(a[2])
    for name in ("_read", "_found", "_unread", "_refuse"):
        method = getattr(SpotClosingBybitExecutionClient, name)
        setattr(client, name, method.__get__(client))

    async def sleep(seconds):
        client._clock.advance_time(client._clock.timestamp_ns() + int(seconds * 1e9))

    def rejected(self, *a, due_post_only=False):
        client.rejected.append((a[2], a[3], due_post_only))

    with (
        patch.object(bybit_execution.asyncio, "sleep", sleep),
        patch.object(bybit_execution.BybitExecutionClient, "generate_order_rejected", rejected),
    ):
        asyncio.run(
            SpotClosingBybitExecutionClient._settle(
                client, StrategyId("GridMm-PUMP"), PUMP.id, ClientOrderId("ours"), placed
            )
        )
    return client


class TestASpotSubmitIsReadBackBeforeItIsRefused:
    """Every spot submit's own read-back fails on `smpGroup`, so the engine's inflight check
    decided each order, and a failed read there resolved it REJECTED: 47 of 91 such orders
    were live at Bybit, and a rule placing a replacement filled twice."""

    def test_an_order_found_resting_is_reported_as_bybit_holds_it(self) -> None:
        client = _settled(Venue([[_row("ours")]]))
        (report,) = client.reported
        assert report.order_status == OrderStatus.ACCEPTED
        assert client.rejected == []
        assert client.cancelled == []

    def test_an_order_absent_on_every_read_is_refused_on_bybits_cancel_answer(self) -> None:
        """The control for the one above: an empty read is no answer, but a cancel by its id
        that Bybit answers 170213 is, and the order is refused."""
        venue = Venue([[]], [{"retCode": 170213, "retMsg": "Order does not exist."}])
        client = _settled(venue)
        assert [r[0] for r in client.rejected] == [ClientOrderId("ours")]
        assert venue.read >= 3
        assert venue.cancelled == 1

    def test_an_order_bybit_placed_is_never_refused_on_empty_reads(self) -> None:
        """CHIPUSDT, 2026-12-28 08:00: Bybit took the create, two reads found nothing, it was
        refused, and it filled at the venue 150 s later. Placed and unread, it is cancelled;
        Bybit's 170213 then says it ended there, so reads go on and nothing is refused."""
        venue = Venue([[]], [{"retCode": 170213, "retMsg": "Order does not exist."}])
        client = _settled(venue, placed=True)
        assert client.rejected == []
        assert venue.cancelled == 1
        assert venue.read > 10

    def test_one_empty_read_is_not_absence(self) -> None:
        """Bybit may list the order a moment after the create returns; the second read finds
        it here, and nothing is refused."""
        client = _settled(Venue([[], [_row("ours")]]))
        assert client.rejected == []
        assert len(client.reported) == 1

    def test_a_post_only_refusal_is_reported_at_once_as_one(self) -> None:
        """A post-only bid that would take comes back Rejected on the first read; a rule that
        steps out a tick on it hears so in one read, not after the engine's thirty seconds."""
        refused = _row("ours", "Rejected") | {"rejectReason": "EC_PostOnlyWillTakeLiquidity"}
        venue = Venue([[refused]])
        client = _settled(venue)
        assert client.rejected == [(ClientOrderId("ours"), "EC_PostOnlyWillTakeLiquidity", True)]
        assert venue.read == 1

    def test_another_refusal_is_not_called_post_only(self) -> None:
        """The control: `due_post_only` is read from the reason, not assumed."""
        refused = _row("ours", "Rejected") | {"rejectReason": "EC_NoImmediateQtyToFill"}
        client = _settled(Venue([[refused]]))
        assert client.rejected == [(ClientOrderId("ours"), "EC_NoImmediateQtyToFill", False)]

    def test_an_unreadable_order_is_cancelled_not_refused(self) -> None:
        """Every read failing (10002 on a slow link) is not absence: the order is cancelled by
        its id, and reported accepted then cancelled, never rejected while it may rest."""
        venue = Venue([OSError("10002 recv_window")])
        client = _settled(venue)
        assert client.rejected == []
        assert client.accepted == client.cancelled == [ClientOrderId("ours")]
        assert venue.read >= 3

    def test_an_unreadable_order_bybit_has_no_open_order_for_is_refused(self) -> None:
        """The cancel is the confirmation: 170213 says nothing rests, so the refusal stands."""
        venue = Venue([OSError("10002")], [{"retCode": 170213, "retMsg": "Order does not exist."}])
        client = _settled(venue)
        assert [r[0] for r in client.rejected] == [ClientOrderId("ours")]
        assert client.cancelled == []

    def test_with_reads_and_cancels_all_failing_nothing_is_reported(self) -> None:
        """Fail closed: no answer from Bybit at all reports nothing, and says so."""
        venue = Venue([OSError("10002")], [OSError("10002")])
        client = _settled(venue)
        assert client.rejected == client.cancelled == client.reported == []
        assert any("unknown" in line for line in client.warned)

    def test_a_fill_the_cache_has_not_seen_waits_one_read_for_its_own_event(self) -> None:
        """Reported at once, a fill on its way over the execution topic would be inferred and
        then applied again. The control is the first test, reported on its first read."""
        part = _row("ours", "PartiallyFilled") | {"cumExecQty": "5"}
        venue = Venue([[part]])
        client = _settled(venue)
        assert venue.read == 2
        assert len(client.reported) == 1

    def test_an_order_closed_here_and_resting_there_is_cancelled(self) -> None:
        """Once the engine has resolved it REJECTED, a resting order is one the node will
        never manage: it is cancelled."""
        cache = _submitted()
        order = cache.order(ClientOrderId("ours"))
        order.apply(TestEventStubs.order_rejected(order))
        cache.update_order(order)
        venue = Venue([[_row("ours")]])
        _settled(venue, cache)
        assert venue.cancelled == 1

    def test_an_order_closed_here_and_ended_there_is_left(self) -> None:
        """The control: nothing rests, nothing is cancelled."""
        cache = _submitted()
        order = cache.order(ClientOrderId("ours"))
        order.apply(TestEventStubs.order_rejected(order))
        cache.update_order(order)
        venue = Venue([[_row("ours", "Cancelled")]])
        _settled(venue, cache)
        assert venue.cancelled == 0


class TestOnlyAnUnansweredSubmitIsReadBack:
    """A submit Bybit refused outright is already answered; reading it back would only cost a
    request per refusal."""

    def _read_back(self, refused: bool) -> list:
        settled: list = []

        async def submit(self, command):
            if refused:
                cid = command.order.client_order_id
                self.generate_order_rejected(
                    strategy_id=None, instrument_id=PUMP.id, client_order_id=cid,
                    reason="Order rejected: 170131", ts_event=0, due_post_only=False,
                )  # fmt: skip

        async def settle(*a, **k):
            settled.append(a[2])

        client = SpotClosingBybitExecutionClient.__new__(SpotClosingBybitExecutionClient)
        client._cancelling, client._answered = {}, set()
        client._reads_back = lambda: True
        client._settle = settle
        order = _submitted().order(ClientOrderId("ours"))
        base = bybit_execution.BybitExecutionClient
        with (
            patch.object(base, "_submit_order", submit),
            patch.object(base, "generate_order_rejected", lambda self, *a, **k: None),
        ):
            asyncio.run(client._submit_order(SimpleNamespace(order=order, params=None)))
        return settled

    def test_a_confirmed_refusal_is_not_read_back(self) -> None:
        assert self._read_back(refused=True) == []

    def test_an_unanswered_submit_is(self) -> None:
        """The control."""
        assert self._read_back(refused=False) == [ClientOrderId("ours")]


#: The adapter's words on a create Bybit took and then could not list, and on one it refused:
#: both recorded in production on 2026-12-28.
PLACED_UNLISTED = "Order lookup failed after submission: No order returned after submission"
NO_BALANCE = "Bybit error 170131: Insufficient balance."


class Demo:
    """Bybit's demo for the whole client: each create answered as `said`, then the order's
    reads by link id taken in turn, the last repeated, and each signed POST as scripted."""

    def __init__(self, said: str | None, reads: list, posts: dict | None = None) -> None:
        self.said, self.reads, self.posts = said, reads, posts or {}
        self.read, self.created, self.posted = 0, [], []
        #: The adapter's error on a cancel; None is a cancel it confirmed.
        self.cancel_said: str | None = None

    async def cancel_order(self, **kwargs):
        if self.cancel_said is not None:
            raise ValueError(self.cancel_said)

    async def submit_order(self, **kwargs):
        self.created.append(kwargs["client_order_id"].value)
        await asyncio.sleep(0.01)  # the round trip, in which the engine takes OrderSubmitted
        if self.said is not None:
            raise ValueError(self.said)

    async def rows(self, path, query, pages=10):
        if "orderLinkId" not in query:
            return []  # nothing rests on the symbol
        if not path.endswith("realtime"):
            return []
        self.read += 1
        return list(self.reads[min(self.read, len(self.reads)) - 1])

    def post(self, path, params, window_ms=None):
        self.posted.append(path)
        answer = self.posts[path]
        if isinstance(answer, Exception):
            raise answer
        return answer


class _Fast:
    """`asyncio` for the client module with its sleeps cut to a yield. The clock does not
    move, so a read-back that never settles fails here rather than running ten minutes."""

    def __init__(self) -> None:
        self.slept = 0

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, seconds):
        self.slept += 1
        assert self.slept < 50, "the read-back did not settle"
        await asyncio.sleep(0)


def _desk(demo: Demo):
    """The real spot client, under Nautilus's live execution engine, over `demo`."""
    from nautilus_trader.adapters.bybit.config import BybitExecClientConfig

    from till_infinity.venues.bybit.execution import SpotClosingBybitLiveExecClientFactory

    loop = asyncio.new_event_loop()
    clock = LiveClock()
    msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
    cache = Cache(database=None)
    cache.add_instrument(PUMP)
    engine = LiveExecutionEngine(loop=loop, msgbus=msgbus, cache=cache, clock=clock)
    Portfolio(msgbus=msgbus, cache=cache, clock=clock)
    config = BybitExecClientConfig(
        api_key="key", api_secret="secret",
        product_types=(nautilus_pyo3.BybitProductType.SPOT,),
        environment=nautilus_pyo3.BybitEnvironment.DEMO,
    )  # fmt: skip
    AccountFactory.deregister_cash_borrowing("BYBIT")  # the adapter registers it once a process
    factory = SpotClosingBybitLiveExecClientFactory
    client = factory.create(loop, "BYBIT", config, msgbus, cache, clock)
    cache.add_account(TestExecStubs.cash_account(account_id=client.account_id))
    client._http_client._client = demo  # under the client's own record of each create
    client._rows, client._post = demo.rows, demo.post
    engine.register_client(client)
    engine.start()
    return loop, engine, client, cache


def _drain(loop) -> None:
    loop.run_until_complete(asyncio.sleep(0.05))


def _close(loop, engine) -> None:
    engine.stop()
    _drain(loop)
    for task in asyncio.all_tasks(loop):
        task.cancel()
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()
    AccountFactory.deregister_cash_borrowing("BYBIT")


def _sent(demo: Demo):
    """A post-only bid sent through the client; the desk, and the order as it then stands."""
    from nautilus_trader.execution.messages import SubmitOrder

    loop, engine, client, cache = _desk(demo)
    factory = OrderFactory(TraderId("TESTER-001"), StrategyId("GridMm-PUMP"), TestClock())
    order = factory.limit(
        PUMP.id, OrderSide.BUY, Quantity.from_str("1000.0"), Price.from_str("0.003100"),
        post_only=True, client_order_id=ClientOrderId("ours"),
    )  # fmt: skip
    cache.add_order(order)
    command = SubmitOrder(order.trader_id, order.strategy_id, order, UUID4(), 0)
    with patch.object(bybit_execution, "asyncio", _Fast()):
        loop.run_until_complete(client._submit_order(command))
    _drain(loop)
    return loop, engine, client, cache.order(order.client_order_id)


def _fill(loop, client, order) -> None:
    """The fill as the execution topic delivers it: it parses, unlike the order topic."""
    client.generate_order_filled(
        order.strategy_id, order.instrument_id, order.client_order_id,
        VenueOrderId("2377999431900597504"), None, TradeId("1797322760693250386"),
        order.side, order.order_type, order.quantity, order.price, USDT,
        Money(0, USDT), LiquiditySide.MAKER, client._clock.timestamp_ns(),
    )  # fmt: skip
    _drain(loop)


class TestAnOrderBybitTookIsNeverRefused:
    """CHIPUSDT, 2026-12-28 08:00:00: Bybit took a sell, could not list it for over a second,
    and the read-back refused it on two empty reads. It filled at 08:02:31 and the engine
    would not apply the fill to a REJECTED order. Run through Nautilus's live engine."""

    def test_the_engine_refuses_a_fill_on_an_order_it_holds_rejected(self) -> None:
        """The incident's second half, and why a wrong refusal cannot be undone: the fill is
        not applied, and the order stays REJECTED with nothing filled, as prod holds it."""
        loop, engine, client, order = _sent(Demo(NO_BALANCE, [[]]))
        assert order.status == OrderStatus.REJECTED
        _fill(loop, client, order)
        assert order.status == OrderStatus.REJECTED
        assert order.filled_qty == Quantity.from_str("0.0")
        _close(loop, engine)

    def test_a_create_bybit_took_and_lists_late_is_accepted_then_filled(self) -> None:
        demo = Demo(PLACED_UNLISTED, [[], [], [_row("ours")]])
        loop, engine, client, order = _sent(demo)
        assert order.status == OrderStatus.ACCEPTED
        assert order.venue_order_id == VenueOrderId("2377999431900597504")
        assert demo.read == 3
        _fill(loop, client, order)
        assert order.status == OrderStatus.FILLED
        _close(loop, engine)

    def test_a_create_bybit_refused_is_rejected_on_its_answer(self) -> None:
        """The control: a non-zero `retCode` on the create is Bybit's refusal, read no further."""
        demo = Demo(NO_BALANCE, [[_row("ours")]])
        loop, engine, _, order = _sent(demo)
        assert order.status == OrderStatus.REJECTED
        assert order.last_event.reason == NO_BALANCE
        assert demo.read == 0
        _close(loop, engine)

    @pytest.mark.parametrize(
        "said",
        [
            "Bybit error 10016: Server error.",
            "Bybit error 170141: Duplicate clientOrderId.",
            "Bybit error 110072: OrderLinkedID is duplicate.",
        ],
    )
    def test_a_code_not_known_to_refuse_is_read_back(self, said) -> None:
        """A server error may follow a made order, and a duplicate link id means one exists:
        refused, either would drift as the incident did. Only `DEFINITE` codes refuse."""
        loop, engine, _, order = _sent(Demo(said, [[_row("ours")]]))
        assert order.status == OrderStatus.ACCEPTED
        _close(loop, engine)


def _accepted(cache: Cache, link: str, strategy: str) -> None:
    from nautilus_trader.test_kit.stubs.events import TestEventStubs as Stubs

    factory = OrderFactory(TraderId("TESTER-001"), StrategyId(strategy), TestClock())
    order = factory.limit(
        PUMP.id, OrderSide.BUY, Quantity.from_str("1000.0"), Price.from_str("0.003100"),
        client_order_id=ClientOrderId(link),
    )  # fmt: skip
    cache.add_order(order)
    for event in (Stubs.order_submitted(order, account_id=ACCOUNT), Stubs.order_accepted(order)):
        order.apply(event)
        cache.update_order(order)


class TestASpotCancelAllIsOurOwnPost:
    """Nautilus's cancel-all reads its history back through the `smpGroup` parse and fails:
    19 ERROR lines in the 36 minutes after 07:41 on 2026-12-28, and no order reported cancelled
    by it. Bybit's own list is the answer, and it covers every rule's orders on the symbol."""

    def _cancelled(self, answer) -> tuple[Cache, Demo]:
        from nautilus_trader.execution.messages import CancelAllOrders

        demo = Demo(None, [[]], {"/v5/order/cancel-all": answer})
        loop, engine, client, cache = _desk(demo)
        _accepted(cache, "ours", "GridMm-PUMP")
        _accepted(cache, "theirs", "InventorySkew-PUMP")
        command = CancelAllOrders(
            TraderId("TESTER-001"), StrategyId("GridMm-PUMP"), PUMP.id, OrderSide.NO_ORDER_SIDE,
            UUID4(), 0,
        )  # fmt: skip
        loop.run_until_complete(client._cancel_all_orders(command))
        _drain(loop)
        _close(loop, engine)
        return cache, demo

    def test_what_bybit_lists_as_cancelled_is_cancelled_whoever_placed_it(self) -> None:
        listed = [{"orderLinkId": "ours"}, {"orderLinkId": "theirs"}]
        answer = {"retCode": 0, "result": {"list": listed, "success": "1"}}
        cache, demo = self._cancelled(answer)
        assert demo.posted == ["/v5/order/cancel-all"]
        statuses = {o.client_order_id.value: o.status for o in cache.orders()}
        assert statuses == {"ours": OrderStatus.CANCELED, "theirs": OrderStatus.CANCELED}

    def test_a_refused_cancel_all_cancels_nothing(self) -> None:
        """The control: every order still rests, so none is reported cancelled."""
        cache, _ = self._cancelled({"retCode": 10001, "retMsg": "params error", "result": {}})
        assert {o.status for o in cache.orders()} == {OrderStatus.ACCEPTED}


class TestASignedRequestTakesBybitsClockOnA10002:
    """Bybit refuses a request stamped over about a second ahead of its clock whatever the
    recv window; on a slow link every order read failed so."""

    def _signed(self, first: int) -> tuple[dict, list]:
        client = SpotClosingBybitExecutionClient.__new__(SpotClosingBybitExecutionClient)
        client._skew_ms = 0
        stamps: list = []

        def send(method, path, params, window_ms=None):
            stamps.append(client._skew_ms)
            return {"retCode": first if len(stamps) == 1 else 0}

        client._send = send
        client._server_skew = lambda: -1500
        return client._signed("GET", "/v5/order/realtime", {}), stamps

    def test_a_10002_is_sent_again_on_bybits_clock(self) -> None:
        body, stamps = self._signed(10002)
        assert body["retCode"] == 0
        assert stamps == [0, -1500]

    def test_any_other_refusal_is_not_retried(self) -> None:
        """The control."""
        body, stamps = self._signed(170213)
        assert body["retCode"] == 170213
        assert stamps == [0]


#: Bybit demo's `/v5/order/realtime` for a resting post-only bid, recorded whole; the symbol,
#: id, price and quantity are set to this file's PUMP order. `smpGroup` is the string "0".
RECORDED_REALTIME = (Path(__file__).parent / "fixtures" / "bybit_spot_realtime.json").read_text()


class TestTheReadBackParsesWhatNautilusCannot:
    """Nautilus 1.231 reads `smpGroup` as an i32, so its own lookup after every spot submit
    fails on this body. The read-back takes it through the client's own JSON path."""

    def test_the_recorded_body_is_read_as_the_resting_order(self) -> None:
        assert json.loads(RECORDED_REALTIME)["result"]["list"][0]["smpGroup"] == "0"
        client = _orders_client(_submitted(), [], [])
        client._send = lambda method, path, params, window_ms=None: json.loads(RECORDED_REALTIME)
        client._get = SpotClosingBybitExecutionClient._get.__get__(client)
        client._signed = SpotClosingBybitExecutionClient._signed.__get__(client)
        client._rows = SpotClosingBybitExecutionClient._rows.__get__(client)
        rows = asyncio.run(SpotClosingBybitExecutionClient._read(client, {"orderLinkId": "ours"}))
        (report,) = [SpotClosingBybitExecutionClient._report(client, r, 0) for r in rows]
        assert report.order_status == OrderStatus.ACCEPTED
        assert report.client_order_id == ClientOrderId("ours")
        assert report.quantity == Quantity.from_str("1000.0")


def test_no_method_of_the_bybit_client_is_shadowed_by_an_attribute_nautilus_sets():
    """Nautilus's `__init__` sets `self._margin_mode` to a config value, and a method of ours by
    that name was shadowed on every instance: `_connect` called None and the whole Bybit venue
    dropped on start. Every method our client defines must still be callable on a client built
    by the real factory; control: the client's methods are found, and Nautilus's attribute is
    the config value it always was."""
    from till_infinity.venues.bybit.execution import SpotClosingBybitExecutionClient

    loop, engine, client, _cache = _desk(Demo(None, [[]]))
    try:
        ours = [
            name
            for name, value in vars(SpotClosingBybitExecutionClient).items()
            if callable(value) and not name.startswith("__")
        ]
        assert "_read_margin_mode" in ours
        assert "_connect" in ours
        shadowed = [n for n in ours if n in vars(client) and not callable(vars(client)[n])]
        assert shadowed == []
        assert client._margin_mode is None
    finally:
        _close(loop, engine)


UNREAD_CANCEL = "Order lookup failed after cancellation: No order returned after cancellation"


def _cancelled(after: list) -> OrderStatus:
    """An accepted order cancelled with the adapter's read after the cancel failing, then read
    back as `after` lists it; the order's status once that settles."""
    from nautilus_trader.execution.messages import CancelOrder

    demo = Demo(None, [[_row("ours")]])
    loop, engine, client, order = _sent(demo)
    assert order.status == OrderStatus.ACCEPTED
    demo.reads, demo.read, demo.cancel_said = after, 0, UNREAD_CANCEL
    command = CancelOrder(
        order.trader_id, order.strategy_id, order.instrument_id, order.client_order_id,
        order.venue_order_id, UUID4(), 0,
    )  # fmt: skip
    with patch.object(bybit_execution, "asyncio", _Fast()):
        loop.run_until_complete(client._cancel_order(command))
    _drain(loop)
    status = order.status
    _close(loop, engine)
    return status


class TestACancelBybitTookIsNotRefusedForItsFailedRead:
    """SAFEUSDT, 2026-12-31 03:00: Bybit took a stop's cancel, the adapter's read after it found
    nothing, and the cancel was reported refused, so the stop stayed open in the cache."""

    def test_a_cancel_read_back_as_cancelled_closes_the_order(self) -> None:
        """Listed late: the first read still finds nothing, the next finds it cancelled."""
        assert _cancelled([[], [_row("ours", "Cancelled")]]) == OrderStatus.CANCELED

    def test_an_order_bybit_never_lists_stays_open(self) -> None:
        """Unlisted is not ended: Bybit lists late, so no read finding it leaves it open."""
        assert _cancelled([[]]) == OrderStatus.ACCEPTED

    def test_an_order_still_resting_after_the_reads_stays_open(self) -> None:
        """The control: the read finds it live, so the cancel did not happen and is refused."""
        assert _cancelled([[_row("ours")]]) == OrderStatus.ACCEPTED
