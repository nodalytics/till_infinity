"""A Bybit funding row is not a fill, and startup reconciliation must not be shown one.

Bybit adds a `Funding` row per open perpetual each funding hour: the position's side and size,
no `orderLinkId`, and a UUID `orderId` like a trade's, so only `execType` tells them apart.
Replayed as fills, they pinned the venue's position onto an old, closed hedge on 2026-12-27.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from nautilus_trader.accounting.accounts.margin import MarginAccount
from nautilus_trader.adapters.bybit import execution as bybit_execution
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.client import ExecutionClient
from nautilus_trader.execution.engine import ExecutionEngine
from nautilus_trader.execution.reports import (
    ExecutionMassStatus,
    FillReport,
    OrderStatusReport,
    PositionStatusReport,
)
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.live.reconciliation import adjust_fills_for_partial_window
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import (
    AccountType,
    LiquiditySide,
    OmsType,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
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
    VenueOrderId,
)
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import AccountBalance, Money, Price, Quantity
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.test_kit.stubs.events import TestEventStubs

from till_infinity.venues.bybit.execution import (
    FUNDING,
    SpotClosingBybitExecutionClient,
    order_report,
)

ACCOUNT = AccountId("BYBIT-UNIFIED")
_BASE = CryptoPerpetual.to_dict(TestInstrumentProvider.btcusdt_perp_binance())


def _perp(symbol: str, price_precision: int, lot: str) -> CryptoPerpetual:
    return CryptoPerpetual.from_dict(
        {
            **_BASE,
            "id": f"{symbol}-LINEAR.BYBIT",
            "raw_symbol": symbol,
            "price_precision": price_precision,
            "price_increment": f"{Decimal(1).scaleb(-price_precision):f}",
            "size_precision": 0,
            "size_increment": lot,
            "lot_size": lot,
            "min_quantity": lot,
            "max_quantity": "10000000",
        }
    )


RECALL = _perp("RECALLUSDT", 5, "1")
FOGO = _perp("FOGOUSDT", 6, "10")
CARRY = "Carry-HEDGE"
SWEEP = "Sweeper-BOOK"
HEDGE = "8f640ce7-b1d2-4637-967d-97077b7b2fed"
#: A funding row's `orderId` as the private stream carried it at 20:00 the same day.
FUNDING_ID = "c68e1099-df83-4210-8dcb-a0380ec41104"
#: Each perp's 2026-12-27 from the desk's order journal, with the 08:00 and 16:00 funding rows
#: Bybit adds while a hedge is held (strategy `-`): time, orderId, link, strategy, side, qty, px.
_RECORD = {
    "RECALL": f"""
    06:42:28.858 3e030cfd-ac59-4688-8f72-458af99d7be8 8d640242 {CARRY} Sell 2644 0.01656
    06:51:31.786 d3f0a256-6f91-4a33-b89e-9d011df0d21c O-BOOK-79 {SWEEP} Buy 2644 0.01650
    07:11:37.033 {HEDGE} 35902cfe-1336-4e6a-9818-2a25b6ffc767 {CARRY} Sell 2646 0.01645
    08:00:00.000 {FUNDING_ID} - - Sell 2646 0.01650
    08:16:19.527 427fb945-20c6-4695-a19f-77b7aca673ae O-BOOK-111 {SWEEP} Buy 2646 0.01654
    08:26:16.549 2f55fed5-04a9-4571-a1be-5e1a691a44e2 8a091edc {CARRY} Sell 2867 0.01659
    08:32:12.449 3ae68763-7db0-480e-b975-2dc03fd3906a O-BOOK-107 {SWEEP} Buy 2867 0.01663
    14:20:31.432 0afc2693-aa13-4f0c-ba98-8bc83eae5961 afaacec2 {CARRY} Sell 2424 0.01630
    16:00:00.000 0af20b3f-b452-4f40-8c82-bad506eece76 - - Sell 2424 0.01630
    """,
    "FOGO": f"""
    06:33:18.948 4815ec9f-c5d8-4087-adfb-66db78387394 43146149 {CARRY} Sell 34580 0.001270
    06:51:30.611 6e6a95b2-38f8-4200-9ec5-9022e41a2016 O-BOOK-54 {SWEEP} Buy 34580 0.001265
    07:15:47.269 578f1134-993d-4c29-9d96-5666bbd7ad18 f596fd4e {CARRY} Sell 34750 0.001264
    08:00:00.000 1f0d3c55-6f0e-4b8a-9a43-2f4f8f6c1d11 - - Sell 34750 0.001280
    08:16:18.402 219fb91d-1ddf-4012-930b-398a01809e42 O-BOOK-95 {SWEEP} Buy 34750 0.001286
    08:26:46.548 f0e8144d-a5cd-4219-9eef-5f822dbc1c15 2a9fd890 {CARRY} Sell 37210 0.001277
    08:32:11.427 f7eca5ef-e72b-407e-9953-6500e1f02c14 O-BOOK-93 {SWEEP} Buy 37210 0.001274
    14:17:01.443 c96223bb-ee16-4765-9f59-21c2c3de6c62 725c5566 {CARRY} Sell 35360 0.001253
    16:00:00.000 6b2e1d7a-0c44-4e3f-8f0a-5d3b9e2c7a40 - - Sell 35360 0.001250
    """,
}


def _rows(text: str) -> list[tuple]:
    rows = []
    for line in text.strip().splitlines():
        at, order_id, link, strategy, side, qty, px = line.split()
        link, strategy = ("", None) if strategy == "-" else (link, strategy)
        rows.append((at, order_id, link, strategy, side, int(qty), px))
    return rows


DAYS = {RECALL: _rows(_RECORD["RECALL"]), FOGO: _rows(_RECORD["FOGO"])}
#: The venue's position at the 17:52 start: the 14:xx hedge alone.
VENUE = {RECALL: (2424, "0.01630"), FOGO: (35360, "0.001253")}
#: The hedge each day's synthetic report lands on: the first order after the 06:51 flat.
PINNED = {RECALL: "35902cfe-1336-4e6a-9818-2a25b6ffc767", FOGO: "f596fd4e"}
#: 2026-12-27T00:00:00Z.
MIDNIGHT_MS = 1_798_329_600_000


def _ns(clock: str) -> int:
    hours, minutes, seconds = clock.split(":")
    ms = MIDNIGHT_MS + round((int(hours) * 3600 + int(minutes) * 60 + float(seconds)) * 1000)
    return ms * 1_000_000


def _exec_id(row: tuple) -> str:
    """A row's `execId`: its own UUID, distinct from the `orderId` it is built from."""
    return "e" + row[1][1:]


def _fill(instrument, row) -> FillReport:
    """One execution row as the adapter's `parse_fill_report` states it, `execId` the trade id."""
    at, order_id, link, _, side, qty, px = row
    return FillReport(
        account_id=ACCOUNT,
        instrument_id=instrument.id,
        venue_order_id=VenueOrderId(order_id),
        trade_id=TradeId(_exec_id(row)),
        order_side=OrderSide.BUY if side == "Buy" else OrderSide.SELL,
        last_qty=Quantity(qty, 0),
        last_px=Price.from_str(px),
        commission=Money(0, USDT),
        liquidity_side=LiquiditySide.TAKER,
        report_id=UUID4(),
        ts_event=_ns(at),
        ts_init=_ns(at),
        client_order_id=ClientOrderId(link) if link else None,
    )


def _fills(instrument, funding: bool = True) -> list[FillReport]:
    return [_fill(instrument, r) for r in DAYS[instrument] if funding or r[3] is not None]


class _Venue:
    """`/v5/execution/list` asked with `execType=Funding`: the day's funding rows, or a failure."""

    def __init__(self, labelled: list[tuple], fails: bool = False) -> None:
        self.rows = [{"execId": _exec_id(r), "execType": FUNDING} for r in labelled]
        self.fails = fails
        self.queries: list[dict] = []

    async def __call__(self, path: str, query: dict, pages: int = 10) -> list[dict]:
        self.queries.append({"path": path, **query})
        if self.fails:
            raise RuntimeError("10006 too many visits")
        return self.rows


def _through_the_client(fills: list[FillReport], venue: _Venue) -> tuple[list, list]:
    """`fills` as the adapter returns them, asked for through this desk's client; and its errors."""

    async def adapter(self, command):
        return list(fills)

    errors: list[str] = []
    client = SimpleNamespace(
        venue=FOGO.id.venue,
        _rows=venue,
        _log=SimpleNamespace(error=errors.append, info=lambda *a: None),
    )
    client._funding = SpotClosingBybitExecutionClient._funding.__get__(client)
    command = SimpleNamespace(instrument_id=None)
    with patch.object(bybit_execution.BybitExecutionClient, "generate_fill_reports", adapter):
        kept = asyncio.run(SpotClosingBybitExecutionClient.generate_fill_reports(client, command))
    return kept, errors


def _venue_for(instrument) -> _Venue:
    return _Venue([r for r in DAYS[instrument] if r[3] is None])


def _status(instrument, fills: list[FillReport]) -> ExecutionMassStatus:
    """The 17:52 start's mass status: `fills`, every order of ours Filled, the venue's position."""
    status = ExecutionMassStatus(ClientId("BYBIT"), ACCOUNT, instrument.id.venue, UUID4(), 0)
    status.add_fill_reports(fills)
    status.add_order_reports(
        [
            OrderStatusReport(
                account_id=ACCOUNT,
                instrument_id=instrument.id,
                client_order_id=ClientOrderId(link),
                venue_order_id=VenueOrderId(order_id),
                order_side=OrderSide.BUY if side == "Buy" else OrderSide.SELL,
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.IOC,
                order_status=OrderStatus.FILLED,
                quantity=Quantity(qty, 0),
                filled_qty=Quantity(qty, 0),
                avg_px=Decimal(px),
                report_id=UUID4(),
                ts_accepted=_ns(at),
                ts_last=_ns(at),
                ts_init=_ns(at),
            )
            for at, order_id, link, strategy, side, qty, px in DAYS[instrument]
            if strategy is not None
        ]
    )
    qty, px = VENUE[instrument]
    status.add_position_reports(
        [
            PositionStatusReport(
                account_id=ACCOUNT,
                instrument_id=instrument.id,
                position_side=PositionSide.SHORT,
                quantity=Quantity(qty, 0),
                report_id=UUID4(),
                ts_last=0,
                ts_init=0,
                avg_px_open=Decimal(px),
            )
        ]
    )
    return status


class _Client(ExecutionClient):
    def submit_order(self, command) -> None:
        raise AssertionError("reconciliation sent an order")


async def _restart(instrument, fills: list[FillReport]) -> tuple[bool, LiveExecutionEngine]:
    """A live engine whose cache holds the day as traded, then the 17:52 start's reconciliation."""
    cache = Cache()
    cache.add_instrument(instrument)
    clock = LiveClock()
    msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
    Portfolio(msgbus=msgbus, cache=cache, clock=clock)
    engine = LiveExecutionEngine(
        loop=asyncio.get_running_loop(), msgbus=msgbus, cache=cache, clock=clock
    )
    client = _Client(
        ClientId("BYBIT"), instrument.id.venue, OmsType.NETTING, AccountType.MARGIN, None,
        msgbus, cache, clock,
    )  # fmt: skip
    client._set_account_id(ACCOUNT)
    engine.register_client(client)
    balance = AccountBalance(Money(10_000, USDT), Money(0, USDT), Money(10_000, USDT))
    state = AccountState(ACCOUNT, AccountType.MARGIN, None, True, [balance], [], {}, UUID4(), 0, 0)
    cache.add_account(MarginAccount(state, calculate_account_state=False))
    position_id = PositionId(f"{instrument.id}-{CARRY}")  # the sweeper closes carry's position
    for row in DAYS[instrument]:
        at, order_id, link, strategy, side, qty, px = row
        if strategy is None:
            continue
        order = OrderFactory(TraderId("TESTER-001"), StrategyId(strategy), clock).market(
            instrument.id, OrderSide.BUY if side == "Buy" else OrderSide.SELL, Quantity(qty, 0),
            client_order_id=ClientOrderId(link),
        )  # fmt: skip
        cache.add_order(order, position_id=position_id)
        venue_id = VenueOrderId(order_id)
        for event in (
            TestEventStubs.order_submitted(order, account_id=ACCOUNT),
            TestEventStubs.order_accepted(order, account_id=ACCOUNT, venue_order_id=venue_id),
            TestEventStubs.order_filled(
                order,
                instrument,
                account_id=ACCOUNT,
                venue_order_id=venue_id,
                last_px=Price.from_str(px),
                trade_id=TradeId(_exec_id(row)),
                ts_event=_ns(at),
            ),
        ):
            ExecutionEngine.process(engine, event)
    return engine._reconcile_execution_mass_status(_status(instrument, fills)), engine


def _replayed(instrument, fills: list[FillReport]) -> tuple[bool, object, Decimal]:
    """Reconciled, the pinned hedge as the cache holds it after, and the cached net position."""

    async def run():
        ok, engine = await _restart(instrument, fills)
        held = sum((p.signed_decimal_qty() for p in engine._cache.positions_open()), Decimal(0))
        return ok, engine._cache.order(ClientOrderId(PINNED[instrument])), held

    return asyncio.run(run())


def test_the_recorded_starts_go_wrong_with_the_funding_rows_in():
    """The incident, reproduced through Nautilus's own engine. RECALL: a synthetic Filled 2424
    lands on the 07:11 hedge, filled 2646, and reconciliation fails, so #669 exits the node.
    FOGO: 35360 lands on the 07:15 hedge, filled 34750; it passes, its quantity rewritten."""
    ok, hedge, _ = _replayed(RECALL, _fills(RECALL))
    assert not ok
    assert hedge.filled_qty == Quantity(2646, 0)
    ok, hedge, held = _replayed(FOGO, _fills(FOGO))
    assert ok
    assert (hedge.quantity, hedge.filled_qty) == (Quantity(35360, 0), Quantity(34750, 0))
    assert held == -35360


@pytest.mark.parametrize("instrument", [RECALL, FOGO], ids=["RECALL", "FOGO"])
def test_through_the_client_the_funding_rows_go_and_the_start_reconciles(instrument):
    """The fix: the rows Bybit labels `Funding` are dropped, the book lands flat at 08:16 and
    08:32, and no report reaches the old hedge, which keeps what it filled."""
    fills, errors = _through_the_client(_fills(instrument), _venue_for(instrument))
    assert len(fills) == len(DAYS[instrument]) - 2
    assert errors == []
    ok, hedge, held = _replayed(instrument, fills)
    assert ok
    _, _, _, _, _, qty, _ = next(r for r in DAYS[instrument] if r[2] == PINNED[instrument])
    assert (hedge.quantity, hedge.filled_qty) == (Quantity(qty, 0), Quantity(qty, 0))
    assert held == -VENUE[instrument][0]


@pytest.mark.parametrize("instrument", [RECALL, FOGO], ids=["RECALL", "FOGO"])
def test_without_a_funding_hour_the_adjustment_keeps_the_open_hedge_alone(instrument):
    """The control: with no funding row the adjustment keeps only the 14:xx hedge's own report,
    nothing synthetic, so the reproduction above is the funding rows and not the fixture."""
    status = _status(instrument, _fills(instrument, funding=False))
    orders = adjust_fills_for_partial_window(status, [instrument])[instrument.id][0]
    _, order_id, link, *_ = DAYS[instrument][-2]
    assert {k.value: v.client_order_id for k, v in orders.items()} == {
        order_id: ClientOrderId(link)
    }


def test_the_funding_rows_are_asked_for_by_label_over_the_unlinked_rows_span():
    """One read, `execType=Funding` on linear, spanning 08:00 to 16:00 inclusive. Bybit refuses
    a span over 7 days, which the adapter's own window already keeps to."""
    venue = _venue_for(FOGO)
    _through_the_client(_fills(FOGO), venue)
    assert venue.queries == [
        {
            "path": "/v5/execution/list",
            "category": "linear",
            "execType": FUNDING,
            "limit": "100",
            "startTime": str(_ns("08:00:00.000") // 1_000_000),
            "endTime": str(_ns("16:00:00.000") // 1_000_000 + 1),
        }
    ]


def test_an_unlinked_row_bybit_does_not_label_funding_is_kept():
    """A liquidation or ADL row also has no link and a UUID, and it does move the position, so
    the shape cannot decide: only rows the venue labels `Funding` go."""
    liquidation = (
        "09:00:00.000",
        "9d1e1b9a-2f61-4c55-9a0e-3e0f8f7a6b12",
        "",
        None,
        "Buy",
        610,
        "0.001290",
    )
    fills = [*_fills(FOGO), _fill(FOGO, liquidation)]
    kept, _ = _through_the_client(fills, _venue_for(FOGO))
    assert _exec_id(liquidation) in {f.trade_id.value for f in kept}
    assert len(kept) == len(fills) - 2


def test_a_row_the_read_returns_without_the_funding_label_is_kept():
    """The label is checked on each row, not trusted to the query: a venue ignoring `execType`
    would otherwise hand back every trade's `execId`, and every fill would be dropped."""
    venue = _venue_for(FOGO)
    hedge = DAYS[FOGO][-2]
    venue.rows.append({"execId": _exec_id(hedge), "execType": "Trade"})
    kept, _ = _through_the_client(_fills(FOGO), venue)
    assert _exec_id(hedge) in {f.trade_id.value for f in kept}


def test_without_an_unlinked_row_nothing_extra_is_read():
    """Every order of ours carries its link, so on an ordinary start no funding read is made."""
    venue = _venue_for(FOGO)
    fills = _fills(FOGO, funding=False)
    kept, _ = _through_the_client(fills, venue)
    assert kept == fills
    assert venue.queries == []


def test_a_failed_funding_read_keeps_every_row_and_says_so():
    """Unread, the rows are kept as before and the error names how many: the start can then
    pin as above, and the log says why rather than failing silently."""
    fills = _fills(FOGO)
    kept, errors = _through_the_client(fills, _Venue([], fails=True))
    assert kept == fills
    assert len(errors) == 1
    assert "2 unlinked perp fill(s) kept" in errors[0]


@pytest.mark.parametrize(
    ("status", "qty", "done"),
    [
        ("Cancelled", "2646", "2424"),
        ("PartiallyFilled", "2646", "2424"),
        ("Filled", "2424", "2424"),
    ],
)
def test_a_read_back_states_what_the_venue_filled_not_what_was_asked(status, qty, done):
    """The read-back reports `cumExecQty`, and the engine infers only the difference from
    what the cache holds. A part-filled, cancelled, or amended-down order reads as filled
    2424 whatever it asked; reporting `qty` there would be the overfill this incident was not."""
    fixture = Path(__file__).parent / "fixtures" / "bybit_linear_history.json"
    row = json.loads(fixture.read_text())["result"]["list"][0]
    row |= {
        "symbol": "RECALLUSDT",
        "orderId": HEDGE,
        "orderType": "Market",
        "stopOrderType": "",
        "triggerPrice": "0",
        "orderStatus": status,
        "qty": qty,
        "cumExecQty": done,
        "avgPrice": "0.01645",
    }
    report = order_report(row, RECALL, ACCOUNT, 0)
    assert report.filled_qty == Quantity(2424, 0)
    assert report.quantity == Quantity(int(qty), 0)
