"""A restart on Binance USD-M read every perp fill twice, and reconciliation shadowed the long.

Nautilus's futures client asks `userTrades` once per active symbol, and builds that set from
the cache's `ZKUSDT-PERP` and the venue's `ZKUSDT`, the same pair. Each fill came back twice,
the window summed to twice the venue's position, and the partial-window adjustment added a
synthetic SELL of the excess before the first fill: an EXTERNAL short beside room's long.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

from nautilus_trader.accounting.accounts.margin import MarginAccount
from nautilus_trader.adapters.binance.common.enums import (
    BinanceAccountType,
    BinanceFuturesPositionSide,
)
from nautilus_trader.adapters.binance.common.schemas.account import BinanceUserTrade
from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
from nautilus_trader.adapters.binance.factories import BinanceLiveExecClientFactory
from nautilus_trader.adapters.binance.futures.schemas.account import BinanceFuturesPositionRisk
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.engine import ExecutionEngine
from nautilus_trader.execution.messages import GenerateFillReports, GeneratePositionStatusReports
from nautilus_trader.execution.reports import ExecutionMassStatus, OrderStatusReport
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import (
    AccountType,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from nautilus_trader.model.events import AccountState
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    ClientOrderId,
    PositionId,
    StrategyId,
    TradeId,
    TraderId,
    Venue,
    VenueOrderId,
)
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import AccountBalance, Money, Price, Quantity
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.node import phantoms
from till_infinity.venues.binance.execution import (
    LeveringBinanceFuturesExecutionClient,
    WalletBinanceLiveExecClientFactory,
)

VENUE = Venue("BINANCEFUT")
ACCOUNT = AccountId("BINANCEFUT-futures-master")
ROOM = StrategyId("Room-BTCUSDT_ROM_1h_BINANCE")
_BASE = CryptoPerpetual.to_dict(TestInstrumentProvider.btcusdt_perp_binance())


def _perp(symbol: str) -> CryptoPerpetual:
    return CryptoPerpetual.from_dict(
        {
            **_BASE,
            "id": f"{symbol}-PERP.BINANCEFUT",
            "raw_symbol": symbol,
            "price_precision": 5,
            "price_increment": "0.00001",
            "size_precision": 0,
            "size_increment": "1",
            "lot_size": "1",
            "min_quantity": "1",
            "max_quantity": "10000000",
        }
    )


ZK = _perp("ZKUSDT")
TRB = _perp("TRBUSDT")
#: 2026-12-31T07:05:58Z: room's two ZK entries, 1820 and 1213, as the venue's trade rows.
T0_MS = 1_798_700_758_000
#: `(venue order id, client order id, trade id, qty, price, ms after T0)`.
ZK_ROOM = [
    ("8001", "O-20261231-070557-001-ROOM-1", "5001", 1820, "0.03410", 0),
    ("8002", "O-20261231-070557-001-ROOM-2", "5002", 1213, "0.03412", 40),
]
HELD = sum(row[3] for row in ZK_ROOM)
#: Binance's `entryPrice` for the two, to its own precision.
ENTRY = "0.034108"
BOTH = PositionId(f"{ZK.id}-BOTH")


class _Venue:
    """`/fapi/v1/userTrades` and `/fapi/v3/positionRisk` for one ZK long; records each ask."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def query_user_trades(self, symbol, start_time=None, end_time=None, **_):
        self.asked.append(symbol)
        if symbol.replace("-PERP", "") != "ZKUSDT":
            return []
        return [
            BinanceUserTrade(
                commission="0",
                commissionAsset="USDT",
                price=px,
                qty=str(qty),
                symbol="ZKUSDT",
                id=int(trade),
                orderId=int(order),
                time=T0_MS + ms,
                buyer=True,
                maker=True,
                side="BUY",
                positionSide="BOTH",
            )
            for order, _, trade, qty, px, ms in ZK_ROOM
        ]

    async def query_futures_position_risk(self, symbol=None):
        return [
            BinanceFuturesPositionRisk(
                symbol="ZKUSDT",
                positionSide=BinanceFuturesPositionSide.BOTH,
                positionAmt=str(HELD),
                entryPrice=ENTRY,
                markPrice=ENTRY,
                unRealizedProfit="0",
                liquidationPrice="0",
                isolatedMargin="0",
                updateTime=T0_MS,
            )
        ]


def _order_reports() -> list[OrderStatusReport]:
    return [
        OrderStatusReport(
            account_id=ACCOUNT,
            instrument_id=ZK.id,
            client_order_id=ClientOrderId(client),
            venue_order_id=VenueOrderId(order),
            order_side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            order_status=OrderStatus.FILLED,
            quantity=Quantity(qty, 0),
            filled_qty=Quantity(qty, 0),
            price=Price.from_str(px),
            avg_px=Decimal(px),
            report_id=UUID4(),
            ts_accepted=(T0_MS + ms) * 1_000_000,
            ts_last=(T0_MS + ms) * 1_000_000,
            ts_init=(T0_MS + ms) * 1_000_000,
        )
        for order, client, _, qty, px, ms in ZK_ROOM
    ]


class Desk:
    """A live engine over the USD-M account with room's ZK long as the stream filled it."""

    def __init__(self, factory, room: bool = True) -> None:
        self.cache = Cache()
        for instrument in (ZK, TRB):
            self.cache.add_instrument(instrument)
        clock = LiveClock()
        msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
        Portfolio(msgbus=msgbus, cache=self.cache, clock=clock)
        loop = asyncio.get_running_loop()
        self.engine = LiveExecutionEngine(loop=loop, msgbus=msgbus, cache=self.cache, clock=clock)
        config = BinanceExecClientConfig(
            venue=VENUE,
            account_type=BinanceAccountType.USDT_FUTURES,
            api_key="placeholder-not-a-real-key",
            api_secret="placeholder-not-a-real-secret",
        )
        self.client = factory.create(loop, "BINANCEFUT", config, msgbus, self.cache, clock)
        self.client._set_account_id(ACCOUNT)
        self.venue = _Venue()
        self.client._http_account.query_user_trades = self.venue.query_user_trades
        self.client._futures_http_account.query_futures_position_risk = (
            self.venue.query_futures_position_risk
        )
        self.engine.register_client(self.client)
        self.engine.start()
        balance = AccountBalance(Money(10_000, USDT), Money(0, USDT), Money(10_000, USDT))
        state = AccountState(
            ACCOUNT, AccountType.MARGIN, None, True, [balance], [], {}, UUID4(), 0, 0
        )
        self.cache.add_account(MarginAccount(state, calculate_account_state=False))
        for order_id, client_id, trade, qty, px, ms in ZK_ROOM if room else ():
            order = OrderFactory(TraderId("TESTER-001"), ROOM, clock).limit(
                ZK.id, OrderSide.BUY, Quantity(qty, 0), Price.from_str(px),
                client_order_id=ClientOrderId(client_id),
            )  # fmt: skip
            self.cache.add_order(order)
            venue_id = VenueOrderId(order_id)
            for event in (
                TestEventStubs.order_submitted(order, account_id=ACCOUNT),
                TestEventStubs.order_accepted(order, account_id=ACCOUNT, venue_order_id=venue_id),
                TestEventStubs.order_filled(
                    order,
                    ZK,
                    account_id=ACCOUNT,
                    venue_order_id=venue_id,
                    position_id=BOTH,
                    last_px=Price.from_str(px),
                    trade_id=TradeId(trade),
                    ts_event=(T0_MS + ms) * 1_000_000,
                ),
            ):
                ExecutionEngine.process(self.engine, event)

    async def fills(self) -> list:
        command = GenerateFillReports(
            instrument_id=None, venue_order_id=None, start=None, end=None,
            command_id=UUID4(), ts_init=0,
        )  # fmt: skip
        return await self.client.generate_fill_reports(command)

    async def restart(self) -> bool:
        """The start's mass status, read through the client, then reconciled."""
        status = ExecutionMassStatus(ClientId("BINANCEFUT"), ACCOUNT, VENUE, UUID4(), 0)
        status.add_order_reports(_order_reports())
        status.add_fill_reports(await self.fills())
        command = GeneratePositionStatusReports(
            instrument_id=None, start=None, end=None, command_id=UUID4(), ts_init=0
        )
        status.add_position_reports(await self.client.generate_position_status_reports(command))
        return self.engine._reconcile_execution_mass_status(status)

    def held(self) -> dict[str, tuple[str, Decimal]]:
        return {
            p.id.value: (p.strategy_id.value, p.signed_decimal_qty())
            for p in self.cache.positions_open()
        }


def _restarted(factory) -> tuple[bool, dict]:
    async def body():
        desk = Desk(factory)
        assert desk.held() == {BOTH.value: (ROOM.value, Decimal(HELD))}, "the fixture's long"
        ok = await desk.restart()
        return ok, desk.held()

    return asyncio.run(body())


def test_the_stock_client_shadows_room_s_long_with_an_external_pair():
    """The prod record for ZK to the unit: room's LONG 3033 under `-BOTH`, an EXTERNAL SHORT
    3033 opened at the first fill's time, and an EXTERNAL LONG 3033 under `-EXTERNAL`. Fails
    if Nautilus's futures client stops reading a perp's trades twice."""
    ok, held = _restarted(BinanceLiveExecClientFactory)
    assert ok
    shadows = {k: v for k, v in held.items() if v[0] == "EXTERNAL"}
    assert held[BOTH.value] == (ROOM.value, Decimal(HELD))
    assert sorted(v[1] for v in shadows.values()) == [Decimal(-HELD), Decimal(HELD)]
    assert f"{ZK.id}-EXTERNAL" in shadows
    assert sum(v[1] for v in held.values()) == HELD


def test_this_node_s_client_reads_each_fill_once_and_room_s_long_stands_alone():
    """The fix: the cache's symbols are asked as Binance names them, one read per perp."""

    async def body():
        desk = Desk(WalletBinanceLiveExecClientFactory)
        fills = await desk.fills()
        return desk.venue.asked, [f.trade_id.value for f in fills]

    asked, trades = asyncio.run(body())
    assert asked == ["ZKUSDT"]
    assert trades == ["5001", "5002"]
    ok, held = _restarted(WalletBinanceLiveExecClientFactory)
    assert ok
    assert held == {BOTH.value: (ROOM.value, Decimal(HELD))}


def test_a_symbol_only_the_cache_names_is_still_asked():
    """The control: a working TRB entry the venue holds no position for is still read, so a
    fill landing during the restart is not lost by the renaming."""

    async def body():
        desk = Desk(WalletBinanceLiveExecClientFactory)
        order = OrderFactory(TraderId("TESTER-001"), ROOM, LiveClock()).limit(
            TRB.id, OrderSide.BUY, Quantity(1, 0), Price.from_str("20.00000")
        )
        desk.cache.add_order(order)
        for event in (
            TestEventStubs.order_submitted(order, account_id=ACCOUNT),
            TestEventStubs.order_accepted(order, account_id=ACCOUNT),
        ):
            ExecutionEngine.process(desk.engine, event)
        await desk.fills()
        return desk.venue.asked

    assert sorted(asyncio.run(body())) == ["TRBUSDT", "ZKUSDT"]


async def _shadowed() -> Desk:
    """Production's cache today: the stock client's restart, then this node's client."""
    desk = Desk(BinanceLiveExecClientFactory)
    await desk.restart()
    desk.client.__class__ = LeveringBinanceFuturesExecutionClient
    desk.sent = []

    async def submit(command) -> None:
        desk.sent.append(command)

    desk.client._submit_order = submit
    desk.client._cancel_order = submit
    return desk


def test_the_fix_alone_keeps_the_shadow_pair_a_restart_already_made():
    """The net agrees with the venue, so reconciliation has nothing to correct and the
    EXTERNAL short and long beside room's long survive every later start."""

    async def body():
        desk = await _shadowed()
        ok = await desk.restart()
        return ok, desk.held()

    ok, held = asyncio.run(body())
    assert ok
    assert len(held) == 3


def test_the_startup_guard_drops_the_shadows_and_the_restart_rebuilds_nothing():
    """Each EXTERNAL beside room's long is closed in the cache and purged, one log line
    each; the restart's reconciliation then finds room's long equal to the venue's."""

    async def body():
        desk = await _shadowed()
        said: list[str] = []
        dropped = await phantoms.drop(desk.cache, [desk.client], said.append)
        ok = await desk.restart()
        return desk, dropped, said, ok

    desk, dropped, said, ok = asyncio.run(body())
    assert len(dropped) == 2
    assert {d.value for d in dropped} >= {f"{ZK.id}-EXTERNAL"}
    assert len(said) == 2
    assert all("nothing sent" in line for line in said)
    assert all(f"beside {ROOM.value} on {ZK.id}" in line for line in said)
    assert ok
    assert desk.held() == {BOTH.value: (ROOM.value, Decimal(HELD))}
    assert desk.sent == []


def test_an_external_perp_no_rule_holds_is_kept():
    """The control: a ZK long adopted as EXTERNAL with no rule's position beside it is the
    venue's own exposure, not a shadow, and stays."""

    async def body():
        desk = Desk(WalletBinanceLiveExecClientFactory, room=False)
        order = OrderFactory(TraderId("TESTER-001"), StrategyId("EXTERNAL"), LiveClock()).market(
            ZK.id, OrderSide.BUY, Quantity(HELD, 0)
        )
        desk.cache.add_order(order)
        fill = TestEventStubs.order_filled(
            order, ZK, account_id=ACCOUNT, position_id=PositionId(f"{ZK.id}-EXTERNAL"),
            last_px=Price.from_str("0.03411"), trade_id=TradeId("6001"),
        )  # fmt: skip
        for event in (
            TestEventStubs.order_submitted(order, account_id=ACCOUNT),
            TestEventStubs.order_accepted(order, account_id=ACCOUNT),
            fill,
        ):
            ExecutionEngine.process(desk.engine, event)
        dropped = await phantoms.drop(desk.cache, [desk.client], [].append)
        return dropped, desk.held()

    dropped, held = asyncio.run(body())
    assert dropped == []
    assert held == {f"{ZK.id}-EXTERNAL": ("EXTERNAL", Decimal(HELD))}
