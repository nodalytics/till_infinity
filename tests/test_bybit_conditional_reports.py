"""Bybit conditional orders read back as reports Nautilus accepts.

A linear history holds stops, take-profits and stop-losses, each with a `triggerPrice`.
Nautilus refuses an `OrderStatusReport` with a trigger price and no trigger type, and one
refused row failed the whole mass status: the node never reconciled and never traded.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import TestClock
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.model.enums import OrderSide, OrderStatus, OrderType, TriggerType
from nautilus_trader.model.identifiers import ClientOrderId, StrategyId, TraderId
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from test_bybit_spot import ACCOUNT, PUMP, _orders_client, _row

from till_infinity.venues.bybit import execution as bybit_execution
from till_infinity.venues.bybit.execution import SpotClosingBybitExecutionClient

#: A linear `/v5/order/history` page in Bybit v5's documented shape, every field the spot
#: recording carries; ids, prices and links are this file's own.
HISTORY = json.loads(
    (Path(__file__).parent / "fixtures" / "bybit_linear_history.json").read_text()
)["result"]["list"]
ROWS = {row["orderLinkId"]: row for row in HISTORY}

_base = CryptoPerpetual.to_dict(TestInstrumentProvider.btcusdt_perp_binance())
SPOT, LINEAR = nautilus_pyo3.BybitProductType.SPOT, nautilus_pyo3.BybitProductType.LINEAR
PERP = CryptoPerpetual.from_dict({**_base, "id": "BTCUSDT-LINEAR.BYBIT", "raw_symbol": "BTCUSDT"})


def _report(link: str):
    return bybit_execution.order_report(ROWS[link], PERP, ACCOUNT, 0)


@pytest.mark.parametrize(
    ("link", "order_type", "trigger_type", "trigger", "status"),
    [
        ("stop-buy-market", OrderType.STOP_MARKET, TriggerType.LAST_PRICE, "88000.0", "ACCEPTED"),
        ("stop-sell-limit", OrderType.STOP_LIMIT, TriggerType.MARK_PRICE, "86000.0", "ACCEPTED"),
        ("tp-market", OrderType.MARKET_IF_TOUCHED, TriggerType.MARK_PRICE, "90000.0", "FILLED"),
        ("sl-market", OrderType.STOP_MARKET, TriggerType.INDEX_PRICE, "85000.0", "CANCELED"),
        ("tp-limit", OrderType.LIMIT_IF_TOUCHED, TriggerType.LAST_PRICE, "91000.0", "ACCEPTED"),
        ("sl-limit", OrderType.STOP_LIMIT, TriggerType.LAST_PRICE, "84000.0", "TRIGGERED"),
        ("dip-buy", OrderType.MARKET_IF_TOUCHED, TriggerType.LAST_PRICE, "86000.0", "CANCELED"),
    ],
)
def test_a_conditional_row_reports_its_kind_and_its_trigger(
    link, order_type, trigger_type, trigger, status
):
    """`dip-buy` is a buy triggering on a fall: an if-touched, not a stop. Read as a stop,
    reconciliation would carry the opposite trigger semantics into the cache."""
    report = _report(link)
    assert report.order_type == order_type
    assert report.trigger_type == trigger_type
    assert report.trigger_price == Price.from_str(trigger)
    assert report.order_status == OrderStatus[status]


def test_a_conditional_limit_keeps_its_limit_price():
    assert _report("stop-sell-limit").price == Price.from_str("85900.0")


def test_a_plain_limit_is_unchanged():
    """The control: no trigger, so the report is the plain limit it always was."""
    report = _report("plain-limit")
    assert (report.order_type, report.trigger_type) == (OrderType.LIMIT, TriggerType.NO_TRIGGER)
    assert report.trigger_price is None
    assert report.price == Price.from_str("86500.0")
    assert report.post_only
    spot = bybit_execution.order_report(_row("a"), PUMP, ACCOUNT, 0)
    assert (spot.order_type, spot.trigger_type) == (OrderType.LIMIT, TriggerType.NO_TRIGGER)


def test_a_spot_conditional_with_no_trigger_by_takes_the_venue_default():
    """Spot rows leave `triggerBy` empty: Bybit triggers spot on its last trade."""
    row = {**_row("a"), "stopOrderType": "tpslOrder", "triggerPrice": "0.0030"}
    row |= {"triggerBy": "", "triggerDirection": 2, "side": "Sell", "orderType": "Market"}
    report = bybit_execution.order_report(row, PUMP, ACCOUNT, 0)
    assert (report.order_type, report.trigger_type) == (OrderType.STOP_MARKET, TriggerType.DEFAULT)


@pytest.mark.parametrize(
    "change",
    [
        {"stopOrderType": "TrailingStop"},
        {"triggerBy": "FundingRate"},
        {"stopOrderType": "Stop", "triggerDirection": 0},
        {"stopOrderType": "StopLoss", "triggerPrice": "0"},
    ],
    ids=["trailing", "unknown-trigger-by", "no-direction", "no-trigger-price"],
)
def test_a_row_it_cannot_state_is_refused_by_name(change):
    with pytest.raises(bybit_execution.UnmappedRowError):
        bybit_execution.order_report({**ROWS["sl-market"], **change}, PERP, ACCOUNT, 0)


def _ours(*links: str):
    cache = Cache(database=None)
    cache.add_instrument(PUMP)
    cache.add_instrument(PERP)
    factory = OrderFactory(TraderId("TESTER-001"), StrategyId("Carry-BTC"), TestClock())
    for link in links:
        order = factory.limit(
            PERP.id,
            OrderSide.BUY,
            Quantity.from_str("0.010"),
            Price.from_str("86500.0"),
            client_order_id=ClientOrderId(link),
        )
        cache.add_order(order)
    return cache


def _mass(history: list[dict]):
    """The order half of a mass status on a spot-and-linear client."""
    cache = _ours(*ROWS)
    client = _orders_client(cache, [], [])
    client._product_types = [SPOT, LINEAR]

    async def rows(path, query, pages=10):
        return list(history) if path.endswith("history") and query["category"] == "linear" else []

    client._rows = rows
    command = SimpleNamespace(instrument_id=None, open_only=False)
    run = SpotClosingBybitExecutionClient.generate_order_status_reports(client, command)
    return asyncio.run(run), client.warned


def test_the_recorded_history_reconciles_and_skips_only_what_it_cannot_state():
    """The incident's shape: the history holds stops. Every mappable row is reported, the
    trailing stop is skipped and named, and nothing raises out of the mass status."""
    reports, warned = _mass(HISTORY)
    assert sorted(r.client_order_id.value for r in reports) == sorted(set(ROWS) - {"trailing"})
    (warning,) = warned
    assert "TrailingStop" in warning
    assert ROWS["trailing"]["orderId"] in warning


def test_a_history_of_plain_orders_warns_of_nothing():
    """The control for the warning: it names a skipped row, not every row."""
    reports, warned = _mass([ROWS["plain-limit"]])
    assert [r.client_order_id.value for r in reports] == ["plain-limit"]
    assert warned == []
