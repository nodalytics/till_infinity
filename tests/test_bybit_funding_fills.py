"""A Bybit funding row is not a fill, and startup reconciliation must not be shown one.

`/v5/execution/list` returns an hourly `Funding` row per open perpetual: `side` is the
position's, `execQty` its size, `orderId` `<ms>-<SYMBOL>-<n>-<Side>`. The adapter parses
every row as a trade, so Nautilus's partial-window adjustment never saw the book land flat
and pinned the venue position onto an old order, which halted every start on 2026-12-27.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from nautilus_trader.adapters.bybit import execution as bybit_execution
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import (
    ExecutionMassStatus,
    FillReport,
    PositionStatusReport,
)
from nautilus_trader.live.reconciliation import adjust_fills_for_partial_window
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import LiquiditySide, OrderSide, PositionSide
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    ClientOrderId,
    TradeId,
    VenueOrderId,
)
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.venues.bybit.execution import (
    SpotClosingBybitExecutionClient,
    funding,
    order_report,
)

ACCOUNT = AccountId("BYBIT-UNIFIED")
_BASE = CryptoPerpetual.to_dict(TestInstrumentProvider.btcusdt_perp_binance())
RECALL = CryptoPerpetual.from_dict(
    {
        **_BASE,
        "id": "RECALLUSDT-LINEAR.BYBIT",
        "raw_symbol": "RECALLUSDT",
        "price_precision": 5,
        "price_increment": "0.00001",
        "size_precision": 0,
        "size_increment": "1",
        "lot_size": "1",
        "min_quantity": "1",
        "max_quantity": "10000000",
    }
)
HEDGE = "8f640ce7-b1d2-4637-967d-97077b7b2fed"
#: RECALLUSDT linear on 2026-12-27 as the desk's cache recorded it, with the 08:00 funding
#: row Bybit adds while the 07:11 hedge was held. (time, orderId, orderLinkId, side, qty, px)
ROWS = [
    ("06:42:28.858", "3e030cfd-ac5b-4b0e-9f43-0d2f6c3c1a01", "8d640242", "Sell", 2644, "0.01656"),
    ("06:51:31.786", "d3f0a256-6f9e-4f6c-8a3e-7a7bd2f4c5e2", "O-BOOK-1", "Buy", 2644, "0.01650"),
    ("07:11:37.033", HEDGE, "35902cfe-1336-4e6a-9818-2a25b6ffc767", "Sell", 2646, "0.01645"),
    ("08:00:00.000", "1798358400000-RECALLUSDT-592334-Sell", "", "Sell", 2646, "0.01650"),
    ("08:16:19.527", "427fb945-20c6-4695-a19f-77b7aca673ae", "O-BOOK-2", "Buy", 2646, "0.01654"),
    ("08:26:16.549", "2f55fed5-04a9-4571-a1be-5e1a691a44e2", "8a091edc", "Sell", 2867, "0.01659"),
    ("08:32:12.449", "3ae68763-7db0-480e-b975-2dc03fd3906a", "O-BOOK-3", "Buy", 2867, "0.01663"),
    ("14:20:31.432", "0afc2693-aa13-4f0c-ba98-8bc83eae5961", "afaacec2", "Sell", 2424, "0.01630"),
]
#: 2026-12-27T00:00:00Z.
MIDNIGHT_MS = 1_798_329_600_000


def _ms(clock: str) -> int:
    hours, minutes, seconds = clock.split(":")
    return MIDNIGHT_MS + round((int(hours) * 3600 + int(minutes) * 60 + float(seconds)) * 1000)


def _fill(at: str, order_id: str, link: str, side: str, qty: int, px: str) -> FillReport:
    """One execution row as the adapter's `parse_fill_report` states it."""
    ts = _ms(at) * 1_000_000
    return FillReport(
        account_id=ACCOUNT,
        instrument_id=RECALL.id,
        venue_order_id=VenueOrderId(order_id),
        trade_id=TradeId(str(UUID4())),
        order_side=OrderSide.BUY if side == "Buy" else OrderSide.SELL,
        last_qty=Quantity(qty, 0),
        last_px=Price.from_str(px),
        commission=Money(0, USDT),
        liquidity_side=LiquiditySide.TAKER,
        report_id=UUID4(),
        ts_event=ts,
        ts_init=ts,
        client_order_id=ClientOrderId(link) if link else None,
    )


def _through_the_client(fills: list[FillReport]) -> list[FillReport]:
    """`fills` as the adapter returns them, asked for through this desk's client."""

    async def adapter(self, command):
        return list(fills)

    client = SimpleNamespace(venue=RECALL.id.venue)
    command = SimpleNamespace(instrument_id=None)
    with patch.object(bybit_execution.BybitExecutionClient, "generate_fill_reports", adapter):
        return asyncio.run(SpotClosingBybitExecutionClient.generate_fill_reports(client, command))


def _adjusted(fills: list[FillReport]) -> dict:
    """The order reports the engine's startup adjustment leaves for RECALL, short 2424."""
    status = ExecutionMassStatus(ClientId("BYBIT"), ACCOUNT, RECALL.id.venue, UUID4(), 0)
    status.add_fill_reports(fills)
    status.add_position_reports(
        [
            PositionStatusReport(
                account_id=ACCOUNT,
                instrument_id=RECALL.id,
                position_side=PositionSide.SHORT,
                quantity=Quantity(2424, 0),
                report_id=UUID4(),
                ts_last=0,
                ts_init=0,
                avg_px_open=Decimal("0.01630"),
            )
        ]
    )
    orders, _ = adjust_fills_for_partial_window(status, [RECALL])[RECALL.id]
    return orders


def test_the_recorded_day_pins_the_venue_position_on_the_old_hedge_without_the_filter():
    """The incident, reproduced: a synthetic Filled report for 2424 under the 07:11 hedge's
    venue id, which the engine maps to that cached order (filled 2646) and fails on."""
    orders = _adjusted([_fill(*row) for row in ROWS])
    assert list(orders) == [VenueOrderId(HEDGE)]
    synthetic = orders[VenueOrderId(HEDGE)]
    assert synthetic.client_order_id is None
    assert synthetic.filled_qty == Quantity(2424, 0)


def test_the_client_leaves_out_the_funding_row_so_the_day_reconciles():
    """Through the client the 08:00 row is gone, the book lands flat at 08:16 and 08:32,
    and the adjustment keeps the 14:20 hedge alone: no report reaches the 07:11 order."""
    fills = _through_the_client([_fill(*row) for row in ROWS])
    assert len(fills) == len(ROWS) - 1
    assert _adjusted(fills) == {}


def test_without_a_funding_row_the_day_reconciles_either_way():
    """The control: the same day with no funding hour adjusts nothing, so the reproduction
    above is the funding row and not the fixture."""
    rows = [row for row in ROWS if row[3:] != ("Sell", 2646, "0.01650")]
    assert len(rows) == len(ROWS) - 1
    assert _adjusted([_fill(*row) for row in rows]) == {}


@pytest.mark.parametrize(
    ("order_id", "link", "dropped"),
    [
        ("1798358400000-RECALLUSDT-592334-Sell", "", True),
        ("1682553600-BTCUSDT-592334-Buy", "", True),
        ("1798358400000-BTC-27DEC26-7-Sell", "", True),
        # Ordinary trades: a linear UUID, a spot number, and either with its link.
        (HEDGE, "", False),
        (HEDGE, "35902cfe", False),
        ("2379171984950168832", "", False),
        # A funding-shaped id that carries one of our order links is an order of ours.
        ("1798358400000-RECALLUSDT-592334-Sell", "35902cfe", False),
    ],
)
def test_only_a_funding_row_is_told_apart(order_id, link, dropped):
    """Liquidation and ADL rows also have no link but do move the position, so the order
    id's shape decides, not the missing link alone."""
    report = _fill("08:00:00.000", order_id, link, "Sell", 2646, "0.01650")
    assert funding(report) is dropped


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
