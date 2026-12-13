"""
Cross-layer e2e tests — drive DerivDataClient and DerivExecutionClient
through full user-facing flows without mocking any internal methods:

1. Data flow: subscribe → simulate an incoming tick frame via
   ``_handle_ws_message`` → assert a ``QuoteTick`` lands in ``_handle_data``.

2. Execution flow: submit order → proposal → buy → fill-event emitted →
   simulate a ``proposal_open_contract`` push → assert the open-contracts
   map is populated → simulate a ``sell`` transaction → assert it is cleared.

The only stubs are: the pyo3 base (Cython can't be instantiated) and the
underlying WebSocket transport (``_ws_client.send`` / ``subscribe``).
Everything else is the real method bodies.
"""

from __future__ import annotations

from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce
from nautilus_trader.model.identifiers import AccountId, ClientOrderId, StrategyId

from till_infinity.venues.deriv.common.enums import DerivContractCategory
from till_infinity.venues.deriv.common.symbol import deriv_instrument_id
from till_infinity.venues.deriv.data import DerivDataClient
from till_infinity.venues.deriv.execution import DerivExecutionClient


def _make_data_mock() -> MagicMock:
    mock = MagicMock(spec=DerivDataClient)
    mock._quote_subs = set()
    mock._trade_subs = set()
    mock._tick_sub_ids = {}
    mock._bar_sub_ids = {}
    mock._bar_granularities = defaultdict(set)
    mock._last_tick_id = {}
    mock._ws_client = MagicMock()
    mock._ws_client.subscribe = AsyncMock(return_value="sub-1")
    mock._ws_client.forget = AsyncMock()
    mock._price_precision_for = MagicMock(return_value=4)

    # Wire every internal helper to the real method. Async methods need an
    # explicit AsyncMock; sync methods can share a side_effect on the default
    # MagicMock auto-stub.
    async def _ensure_tick(iid):
        return await DerivDataClient._ensure_tick_subscription(mock, iid)

    async def _teardown_tick(iid):
        return await DerivDataClient._teardown_tick_subscription(mock, iid)

    mock._ensure_tick_subscription = AsyncMock(side_effect=_ensure_tick)
    mock._teardown_tick_subscription = AsyncMock(side_effect=_teardown_tick)
    mock._handle_tick.side_effect = lambda t: DerivDataClient._handle_tick(mock, t)
    mock._handle_ohlc.side_effect = lambda o: DerivDataClient._handle_ohlc(mock, o)
    return mock


def _make_exec_mock() -> MagicMock:
    mock = MagicMock(spec=DerivExecutionClient)
    mock._config = SimpleNamespace(
        dry_run=False,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
        reconcile_on_connect=False,
        emit_per_contract_instruments=False,
    )
    mock._default_category = DerivContractCategory.RISE_FALL
    mock._currency = USD
    mock._clock = SimpleNamespace(timestamp_ns=lambda: 1_700_000_000_000_000_000)
    mock._cache = MagicMock()
    mock._cache.instrument.return_value = None
    mock._client_to_venue_order = {}
    mock._venue_to_client_order = {}
    mock._open_contracts = {}
    mock._contract_instrument_id = {}
    mock.account_id = AccountId("DERIV-001")
    mock._ws_client = MagicMock()
    mock._ws_client.send = AsyncMock()
    mock._ws_client.subscribe = AsyncMock()

    mock._link_order.side_effect = lambda cid, vid: DerivExecutionClient._link_order(
        mock,
        cid,
        vid,
    )
    mock._reject.side_effect = lambda cmd, order, reason: DerivExecutionClient._reject(
        mock,
        cmd,
        order,
        reason,
    )
    mock._on_contract_update.side_effect = lambda c: DerivExecutionClient._on_contract_update(
        mock, c
    )
    mock._on_transaction.side_effect = lambda t: DerivExecutionClient._on_transaction(mock, t)
    mock._build_synth_instrument.side_effect = lambda **kwargs: (
        DerivExecutionClient._build_synth_instrument(mock, **kwargs)
    )
    return mock


@pytest.mark.asyncio
async def test_data_e2e_subscribe_then_receive_tick() -> None:
    mock = _make_data_mock()
    iid = deriv_instrument_id("R_50")

    # 1. Subscribe via the real handler.
    await DerivDataClient._subscribe_quote_ticks(mock, SimpleNamespace(instrument_id=iid))
    assert iid in mock._quote_subs
    mock._ws_client.subscribe.assert_awaited_once_with({"ticks": "R_50"})

    # 2. Simulate an incoming tick frame through the real WS dispatcher.
    DerivDataClient._handle_ws_message(
        mock,
        {
            "msg_type": "tick",
            "tick": {
                "symbol": "R_50",
                "epoch": 1_700_000_000,
                "bid": 123.4,
                "ask": 123.6,
                "quote": 123.5,
            },
        },
    )

    # 3. A QuoteTick must have been handed off to the data engine.
    mock._handle_data.assert_called_once()
    published = mock._handle_data.call_args.args[0]
    assert isinstance(published, QuoteTick)
    assert published.instrument_id == iid
    assert float(published.bid_price) == pytest.approx(123.4)
    assert float(published.ask_price) == pytest.approx(123.6)


@pytest.mark.asyncio
async def test_data_e2e_unsub_tears_down_when_both_streams_gone() -> None:
    mock = _make_data_mock()
    iid = deriv_instrument_id("R_50")

    await DerivDataClient._subscribe_quote_ticks(mock, SimpleNamespace(instrument_id=iid))
    await DerivDataClient._subscribe_trade_ticks(mock, SimpleNamespace(instrument_id=iid))
    await DerivDataClient._unsubscribe_quote_ticks(mock, SimpleNamespace(instrument_id=iid))
    # Trade subs still live — do NOT forget yet.
    mock._ws_client.forget.assert_not_awaited()

    await DerivDataClient._unsubscribe_trade_ticks(mock, SimpleNamespace(instrument_id=iid))
    mock._ws_client.forget.assert_awaited_once_with("sub-1")


@pytest.mark.asyncio
async def test_exec_e2e_submit_to_fill_to_stream_update() -> None:
    mock = _make_exec_mock()

    async def _send(req, *_, **__):
        if req.get("proposal"):
            return {"proposal": {"id": "p-1", "ask_price": 10.0}}
        if req.get("buy"):
            return {"buy": {"contract_id": 111, "buy_price": 10.0, "transaction_id": "tx-1"}}
        return {}

    mock._ws_client.send.side_effect = _send

    order = SimpleNamespace(
        instrument_id=deriv_instrument_id("R_50"),
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=SimpleNamespace(as_double=lambda: 10.0),
        client_order_id=ClientOrderId("cid-e2e-1"),
        strategy_id=StrategyId("S-E2E"),
        time_in_force=TimeInForce.GTC,
        tags=[],
        trigger_price=None,
    )
    command = SimpleNamespace(order=order, strategy_id=StrategyId("S-E2E"))

    # 1. Submit — proposal → buy → accept + fill
    await DerivExecutionClient._submit_order(mock, command)

    mock.generate_order_submitted.assert_called_once()
    mock.generate_order_accepted.assert_called_once()
    mock.generate_order_filled.assert_called_once()
    assert "cid-e2e-1" in mock._client_to_venue_order
    assert mock._client_to_venue_order["cid-e2e-1"].value == "111"

    # 2. Simulate a streaming proposal_open_contract update
    DerivExecutionClient._handle_ws_message(
        mock,
        {
            "msg_type": "proposal_open_contract",
            "proposal_open_contract": {"contract_id": 111, "profit": 2.5, "bid_price": 12.5},
        },
    )
    assert 111 in mock._open_contracts
    assert mock._open_contracts[111]["profit"] == 2.5

    # 3. Simulate the sell-transaction notification
    DerivExecutionClient._handle_ws_message(
        mock,
        {
            "msg_type": "transaction",
            "transaction": {"action": "sell", "contract_id": 111},
        },
    )
    assert 111 not in mock._open_contracts


@pytest.mark.asyncio
async def test_exec_e2e_reject_on_proposal_error_never_calls_buy() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send.return_value = {
        "error": {"code": "InvalidSymbol", "message": "nope"},
    }

    order = SimpleNamespace(
        instrument_id=deriv_instrument_id("R_50"),
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=SimpleNamespace(as_double=lambda: 5.0),
        client_order_id=ClientOrderId("cid-rej"),
        strategy_id=StrategyId("S-REJ"),
        time_in_force=TimeInForce.GTC,
        tags=[],
        trigger_price=None,
    )
    command = SimpleNamespace(order=order, strategy_id=StrategyId("S-REJ"))
    await DerivExecutionClient._submit_order(mock, command)

    # Only one send — the proposal. No buy follow-up.
    assert mock._ws_client.send.await_count == 1
    mock.generate_order_rejected.assert_called_once()
    mock.generate_order_accepted.assert_not_called()
    mock.generate_order_filled.assert_not_called()
