"""A spot long reconciled against a venue that reports no spot positions gains an EXTERNAL short.

Seen on the Binance spot account: room bought 160.8 HOLO, the fee left 160.6392, and a
restart's reconciliation asked the adapter for HOLO's position. Spot has none at the venue,
so the adapter answered flat, and the engine offset the long with an inferred sell floored
to the 0.1 lot: an EXTERNAL short of 160.6 beside room's long, net 0.0392, while the wallet
held all 160.6392. Every minute after, the position check flagged the 0.0392.
"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace

import msgspec
from nautilus_trader.accounting.accounts.cash import CashAccount
from nautilus_trader.accounting.accounts.margin import MarginAccount
from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
from nautilus_trader.adapters.binance.futures.execution import BinanceFuturesExecutionClient
from nautilus_trader.adapters.binance.spot.execution import BinanceSpotExecutionClient
from nautilus_trader.cache.cache import Cache
from nautilus_trader.cache.config import CacheConfig
from nautilus_trader.cache.database import CacheDatabaseAdapter
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.config import DatabaseConfig
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.client import ExecutionClient
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import AccountType, CurrencyType, OmsType, OrderSide
from nautilus_trader.model.events import AccountState
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    InstrumentId,
    PositionId,
    StrategyId,
    Symbol,
    TradeId,
    TraderId,
    Venue,
)
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.objects import AccountBalance, Currency, Money, Price, Quantity
from nautilus_trader.model.position import Position
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.serialization.serializer import MsgSpecSerializer
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from test_cached_account_type import _server

from till_infinity.node import phantoms
from till_infinity.venues import _registry
from till_infinity.venues.binance.execution import WalletBinanceSpotExecutionClient

HOLO_COIN = Currency("HOLO", 8, 0, "HOLO", CurrencyType.CRYPTO)
#: As Binance's provider builds it: `stepSize` "0.10000000" is precision 8 on a 0.1 lot.
HOLO = CurrencyPair(
    instrument_id=InstrumentId.from_str("HOLOUSDT.BINANCE"),
    raw_symbol=Symbol("HOLOUSDT"),
    base_currency=HOLO_COIN,
    quote_currency=USDT,
    price_precision=8,
    size_precision=8,
    price_increment=Price.from_str("0.00000001"),
    size_increment=Quantity.from_str("0.10000000"),
    lot_size=Quantity.from_str("0.10000000"),
    max_quantity=Quantity.from_str("9000000.00000000"),
    min_quantity=Quantity.from_str("0.10000000"),
    max_notional=None,
    min_notional=None,
    max_price=None,
    min_price=None,
    margin_init=Decimal(0),
    margin_maint=Decimal(0),
    maker_fee=Decimal("0.001"),
    taker_fee=Decimal("0.001"),
    ts_event=0,
    ts_init=0,
)
ACCOUNT = AccountId("BINANCE-SPOT-master")
ROOM = StrategyId("Room-BTCUSDT_ROM_1h_BINANCE")
EXTERNAL = PositionId("HOLOUSDT.BINANCE-EXTERNAL")
HELD = Decimal("160.6392")


class Recording(ExecutionClient):
    """The account's client, recording anything that would reach the venue."""

    sent: list

    def submit_order(self, command) -> None:
        self.sent.append(command)

    def cancel_order(self, command) -> None:
        self.sent.append(command)


class Desk:
    """A cache, portfolio and live execution engine over the spot account, on a running loop."""

    def __init__(self, coins: str | None, database=None, kind=AccountType.CASH) -> None:
        self.cache = Cache(database=database)
        self.cache.add_instrument(HOLO)
        clock = LiveClock()
        self.msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
        Portfolio(msgbus=self.msgbus, cache=self.cache, clock=clock)
        self.engine = LiveExecutionEngine(
            loop=asyncio.get_running_loop(), msgbus=self.msgbus, cache=self.cache, clock=clock
        )
        self.client = Recording(
            ClientId("BINANCE"), HOLO.id.venue, OmsType.NETTING, kind, None,
            self.msgbus, self.cache, clock,
        )  # fmt: skip
        self.client.sent = []
        self.client._set_account_id(ACCOUNT)
        self.engine.register_client(self.client)
        self.engine.start()
        balances = [AccountBalance(Money(1000, USDT), Money(0, USDT), Money(1000, USDT))]
        if coins is not None:
            coin = Money(coins, HOLO_COIN)
            balances.append(AccountBalance(coin, Money(0, HOLO_COIN), coin))
        state = AccountState(ACCOUNT, kind, None, True, balances, [], {}, UUID4(), 0, 0)
        # Not `AccountFactory`: a backtest earlier in the suite registers BINANCE as an issuer
        # whose balances follow fills, and the venue reports this account's.
        made = CashAccount if kind == AccountType.CASH else MarginAccount
        self.cache.add_account(made(state, calculate_account_state=False))

    def buy(self, strategy: StrategyId, qty: str, fee: str | None = None, side=OrderSide.BUY):
        """`strategy`'s fill straight into the cache, its fee taken in HOLO as Binance does."""
        factory = OrderFactory(TraderId("TESTER-001"), strategy, LiveClock())
        order = factory.market(HOLO.id, side, Quantity.from_str(qty))
        self.cache.add_order(order)
        fill = TestEventStubs.order_filled(
            order,
            HOLO,
            account_id=ACCOUNT,
            position_id=PositionId(f"{HOLO.id}-{strategy}"),
            last_px=Price.from_str("0.03470000"),
            trade_id=TradeId(f"T-{strategy}-{qty}"),
            commission=Money(fee, HOLO_COIN) if fee else None,
        )
        position = Position(HOLO, fill)
        self.cache.add_position(position, OmsType.NETTING)
        return position

    def reconcile(self, reports) -> None:
        for report in reports:
            self.engine._reconcile_position_report(report)

    def held(self) -> dict[str, Decimal]:
        return {p.id.value: p.signed_decimal_qty() for p in self.cache.positions_open()}

    def net(self) -> Decimal:
        return sum(self.held().values(), Decimal(0))


def _room() -> str:
    return f"{HOLO.id}-{ROOM}"


async def _stock_reports() -> list:
    """What Nautilus's own Binance spot client answers for a held instrument."""
    client = SimpleNamespace(
        _clock=LiveClock(),
        account_id=ACCOUNT,
        _log=SimpleNamespace(info=lambda *a: None, debug=lambda *a: None),
        _log_report_receipt=lambda *a: None,
    )
    client._get_binance_position_status_reports = (
        BinanceSpotExecutionClient._get_binance_position_status_reports.__get__(client)
    )
    command = SimpleNamespace(instrument_id=HOLO.id, log_receipt_level=None)
    return await BinanceSpotExecutionClient.generate_position_status_reports(client, command)


class _Http:
    """Binance's `/api/v3/account`, answering with `coins` HOLO, or failing."""

    def __init__(self, coins: str | None, locked: str = "0") -> None:
        self.coins, self.locked = coins, locked

    async def query_spot_account_info(self, recv_window: str):
        if self.coins is None:
            raise RuntimeError("account read failed")
        rows = [SimpleNamespace(asset="HOLO", free=self.coins, locked=self.locked)]
        return SimpleNamespace(
            balances=[*rows, SimpleNamespace(asset="USDT", free="5", locked="0")]
        )


async def _wallet_reports(desk: Desk, coins: str | None, locked: str = "0") -> list:
    """The client this node builds for Binance spot, over its account read."""
    client = SimpleNamespace(
        _binance_account_type=BinanceAccountType.SPOT,
        _spot_http_account=_Http(coins, locked),
        _cache=desk.cache,
        _clock=LiveClock(),
        _log=SimpleNamespace(error=lambda msg: None),
        venue=HOLO.id.venue,
        account_id=ACCOUNT,
    )
    client._wallet = WalletBinanceSpotExecutionClient._wallet.__get__(client)
    command = SimpleNamespace(instrument_id=HOLO.id)
    return await WalletBinanceSpotExecutionClient.generate_position_status_reports(client, command)


class TestTheRestartThatMadeThePhantom:
    def test_the_adapter_answers_a_held_spot_long_with_flat_and_the_engine_offsets_it(self):
        """The prod log, to the digit: EXTERNAL SHORT 160.6 beside room's 160.6392 LONG.
        Fails if Nautilus's Binance spot client starts reporting holdings."""

        async def body():
            desk = Desk("160.6392")
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.reconcile(await _stock_reports())
            return desk.held()

        held = asyncio.run(body())
        assert held == {_room(): HELD, EXTERNAL.value: Decimal("-160.6")}

    def test_the_wallet_client_reports_the_long_and_nothing_is_inferred(self):
        """The fix: the report states the fee-cut 160.6392, not the lot-floored 160.6."""

        async def body():
            desk = Desk("160.6392")
            desk.buy(ROOM, "160.8", fee="0.1608")
            (report,) = await _wallet_reports(desk, "160.6392")
            desk.reconcile([report])
            return report, desk.held()

        report, held = asyncio.run(body())
        assert report.signed_decimal_qty == HELD
        assert held == {_room(): HELD}

    def test_coins_locked_under_a_resting_sell_are_still_held(self):
        """A venue-side take-profit locks the coins; they are the long's all the same."""

        async def body():
            desk = Desk("160.6392")
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.reconcile(await _wallet_reports(desk, "60", locked="100.6392"))
            return desk.held()

        assert asyncio.run(body()) == {_room(): HELD}

    def test_coins_sold_elsewhere_are_still_reconciled_away(self):
        """The control: a wallet short of the long by more than a lot still offsets it."""

        async def body():
            desk = Desk("100")
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.reconcile(await _wallet_reports(desk, "100"))
            return desk.held()

        held = asyncio.run(body())
        assert held == {_room(): HELD, EXTERNAL.value: Decimal("-60.6")}

    def test_a_failed_account_read_reports_what_the_cache_holds(self):
        """Empty, it reads as flat and makes the phantom; raised, it fails the start."""

        async def body():
            desk = Desk("160.6392")
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.reconcile(await _wallet_reports(desk, None))
            return desk.held()

        assert asyncio.run(body()) == {_room(): HELD}

    def test_the_wallet_backs_only_this_nodes_long(self):
        """Coins beyond the long, held before it, are not adopted as an EXTERNAL long."""

        async def body():
            desk = Desk("5000")
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.reconcile(await _wallet_reports(desk, "5000"))
            return desk.held()

        assert asyncio.run(body()) == {_room(): HELD}


class TestTheNodeBuildsTheWalletClient:
    def _built(self, account_type):
        loop = asyncio.new_event_loop()
        try:
            clock = LiveClock()
            config = BinanceExecClientConfig(
                venue=Venue("BINANCE"),
                account_type=account_type,
                api_key="placeholder-not-a-real-key",
                api_secret="placeholder-not-a-real-secret",
            )
            factory = _registry.BY_KIND["binance"].exec_factory()
            return factory.create(
                loop, "BINANCE", config, MessageBus(TraderId("TESTER-001"), clock),
                Cache(database=None), clock,
            )  # fmt: skip
        finally:
            loop.close()

    def test_a_spot_account_gets_the_wallet_client(self):
        assert type(self._built(BinanceAccountType.SPOT)) is WalletBinanceSpotExecutionClient

    def test_a_futures_account_keeps_the_adapters_client(self):
        """The control: futures reports its positions itself. It is the levering subclass,
        which sets margin and leverage before an entry and leaves the reports to the adapter."""
        from till_infinity.venues.binance.execution import LeveringBinanceFuturesExecutionClient

        built = self._built(BinanceAccountType.USDT_FUTURES)
        assert type(built) is LeveringBinanceFuturesExecutionClient
        assert isinstance(built, BinanceFuturesExecutionClient)
        own = LeveringBinanceFuturesExecutionClient.__dict__
        assert "generate_position_status_reports" not in own


async def _phantom(coins: str | None, database=None) -> Desk:
    """The prod state: room's long and the EXTERNAL short the stock adapter's flat answer made."""
    desk = Desk(coins, database)
    desk.buy(ROOM, "160.8", fee="0.1608")
    desk.reconcile(await _stock_reports())
    return desk


async def _dropped(desk: Desk) -> tuple[list, list]:
    said: list = []
    dropped = await phantoms.drop(desk.cache, [desk.client], said.append)
    return dropped, said


class TestTheStartupGuard:
    """After connect, before reconciliation: an EXTERNAL position the wallet contradicts goes."""

    def test_the_phantom_short_is_dropped_and_room_s_long_is_untouched(self):
        async def body():
            desk = await _phantom("160.6392")
            room = desk.cache.position(PositionId(_room()))
            dropped, said = await _dropped(desk)
            return desk, room, dropped, said

        desk, room, dropped, said = asyncio.run(body())
        assert dropped == [EXTERNAL], said
        assert desk.cache.position(EXTERNAL) is None
        assert desk.held() == {_room(): HELD}
        assert desk.cache.position(PositionId(_room())) is room
        assert desk.client.sent == []
        (line,) = said
        assert "net for HOLOUSDT.BINANCE was 0.03920000 against 160.6392" in line
        assert "and 160.63920000 without it" in line

    def test_a_spot_phantom_on_a_unified_margin_account_is_dropped(self):
        """Spot beside perps on one account reports MARGIN; a CASH-only guard left a phantom
        short that failed every startup reconciliation."""

        async def body():
            desk = Desk("0", kind=AccountType.MARGIN)
            desk.buy(StrategyId("EXTERNAL"), "0.1", side=OrderSide.SELL)
            return desk, *(await _dropped(desk))

        desk, dropped, said = asyncio.run(body())
        assert dropped == [EXTERNAL], said
        assert desk.client.sent == []

    def test_a_dust_sized_spot_short_is_dropped_though_the_net_looks_settled(self, monkeypatch):
        """A 0.1 short against 0.0109 in the wallet is under the venue's minimum notional
        either way, yet the engine awaits a position report for it and fails startup."""
        monkeypatch.setattr(phantoms, "dust", lambda *_: True)

        async def body():
            desk = Desk("0.0109", kind=AccountType.MARGIN)
            desk.buy(StrategyId("EXTERNAL"), "0.1", side=OrderSide.SELL)
            return desk, *(await _dropped(desk))

        desk, dropped, said = asyncio.run(body())
        assert dropped == [EXTERNAL], said
        assert desk.client.sent == []

    def test_a_real_external_holding_the_wallet_shows_is_kept(self):
        """The control: coins bought outside this node and adopted as EXTERNAL, in the wallet."""

        async def body():
            desk = Desk("210.6392")
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.buy(StrategyId("EXTERNAL"), "50.0")
            return desk, *(await _dropped(desk))

        desk, dropped, said = asyncio.run(body())
        assert (dropped, said) == ([], [])
        assert desk.net() == Decimal("210.6392")

    def test_an_external_holding_the_net_already_matches_within_a_lot_is_kept(self):
        """The wallet agrees with the net to within the lot, so there is nothing to explain,
        though without the EXTERNAL 0.05 it would agree too."""

        async def body():
            desk = Desk("160.6892")
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.buy(StrategyId("EXTERNAL"), "0.05")
            return await _dropped(desk)

        assert asyncio.run(body()) == ([], [])

    def test_a_strategy_s_short_is_never_dropped(self):
        """The same numbers with the short owned by a rule rather than EXTERNAL."""

        async def body():
            desk = Desk("160.6392")
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.buy(StrategyId("Bands-HOLO"), "160.6", side=OrderSide.SELL)
            return desk, *(await _dropped(desk))

        desk, dropped, _ = asyncio.run(body())
        assert dropped == []
        assert len(desk.held()) == 2

    def test_a_spot_short_left_by_a_rule_no_longer_run_is_dropped(self):
        """`InventorySkew`'s -6.9 CHIP on Bybit spot outlived the rule. No venue holds a spot
        short and no running rule owns it, so it goes whatever the wallet holds; room's long
        beside it is untouched and nothing is sent."""

        async def body():
            desk = Desk("160.6392", kind=AccountType.MARGIN)
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.buy(StrategyId("InventorySkew-HOLO"), "6.9", side=OrderSide.SELL)
            said: list = []
            running = {ROOM.value}
            dropped = await phantoms.drop(desk.cache, [desk.client], said.append, running=running)
            return desk, dropped, said

        desk, dropped, said = asyncio.run(body())
        assert [d.value for d in dropped] == ["HOLOUSDT.BINANCE-InventorySkew-HOLO"], said
        assert desk.held() == {_room(): HELD}
        assert desk.client.sent == []

    def test_the_control_the_same_short_owned_by_a_running_rule_is_kept(self):
        async def body():
            desk = Desk("160.6392", kind=AccountType.MARGIN)
            desk.buy(ROOM, "160.8", fee="0.1608")
            desk.buy(StrategyId("InventorySkew-HOLO"), "6.9", side=OrderSide.SELL)
            running = {ROOM.value, "InventorySkew-HOLO"}
            return await phantoms.drop(desk.cache, [desk.client], [].append, running=running)

        assert asyncio.run(body()) == []

    def test_a_phantom_the_wallet_does_not_explain_is_kept(self):
        """The wallet holds none: removing the short leaves 160.6392 against 0, no better."""

        async def body():
            desk = await _phantom("0")
            return desk, *(await _dropped(desk))

        desk, dropped, _ = asyncio.run(body())
        assert dropped == []
        assert EXTERNAL.value in desk.held()

    def test_an_unread_coin_drops_nothing(self):
        """No HOLO balance is an account that has not said, not an empty wallet: read as 0,
        an adopted EXTERNAL long would be the one thing standing between net and wallet."""

        async def body():
            desk = Desk(None)
            desk.buy(StrategyId("EXTERNAL"), "160.6")
            return await _dropped(desk)

        assert asyncio.run(body()) == ([], [])

    def test_the_guard_runs_once_the_clients_connect(self):
        """`install` puts `drop` after the kernel's connect wait and before its return."""

        async def body():
            desk = await _phantom("160.6392")

            async def connected() -> bool:
                return True

            kernel = SimpleNamespace(
                _await_engines_connected=connected,
                exec_engine=SimpleNamespace(_clients={ClientId("BINANCE"): desk.client}),
            )
            said: list = []
            trader = SimpleNamespace(strategy_ids=lambda: [ROOM])
            node = SimpleNamespace(kernel=kernel, cache=desk.cache, trader=trader)
            phantoms.install(node, said.append)
            ok = await kernel._await_engines_connected()
            return ok, desk

        ok, desk = asyncio.run(body())
        assert ok
        assert desk.cache.position(EXTERNAL) is None


def test_the_live_node_installs_the_guard(monkeypatch):
    """`live.build` wires it: without this the guard is code that never runs."""
    from till_infinity.node import live

    installed: list = []
    monkeypatch.setattr(phantoms, "install", lambda node, warn: installed.append(node))
    monkeypatch.setenv("TRADING_VENUES", "BINANCE")
    monkeypatch.setenv("TRADING_BINANCE_API_KEY", "placeholder-not-a-real-key")
    monkeypatch.setenv("TRADING_BINANCE_API_SECRET", "placeholder-not-a-real-secret")
    monkeypatch.setenv("TRADING_SYMBOLS_BINANCE", "ETHUSDT-PERP")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.delenv("TRADING_CACHE_REDIS", raising=False)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    node = live.build()
    try:
        assert installed == [node]
    finally:
        node.dispose()
        loop.close()


def _redis(where: str, trader: str):
    host, _, port = where.partition(":")
    config = CacheConfig(
        database=DatabaseConfig(type="redis", host=host, port=int(port)),
        flush_on_start=False,
        use_instance_id=False,
    )
    serializer = MsgSpecSerializer(encoding=msgspec.msgpack, timestamps_as_str=True)
    return CacheDatabaseAdapter(TraderId(trader), UUID4(), serializer, config)


def _stored(where: str, trader: str) -> set[str]:
    """The positions a restart would load from this Redis."""
    return {p.value for p in _redis(where, trader).load_positions()}


def test_a_dropped_phantom_is_gone_from_redis_so_the_next_restart_does_not_load_it():
    """Prod persists the cache, so a phantom kept there comes back on every restart."""
    with _server() as where:
        trader = f"PHANTOM-{uuid.uuid4().hex[:8]}"

        async def body():
            desk = await _phantom("160.6392", database=_redis(where, trader))
            await asyncio.sleep(0.5)
            before = _stored(where, trader)
            await _dropped(desk)
            await asyncio.sleep(0.5)
            return before, _stored(where, trader)

        before, after = asyncio.run(body())
    assert before == {_room(), EXTERNAL.value}, "persisted, or this test proves nothing"
    assert after == {_room()}
