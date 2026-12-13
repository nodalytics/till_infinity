"""
Tests for DerivDataClient subscription plumbing, WebSocket message routing,
and historical-bar requests.

Uses MagicMock(spec=DerivDataClient) + unbound-method invocation so the real
class code runs against a stubbed base (the Cython LiveMarketDataClient base
can't be instantiated in unit tests).
"""

from __future__ import annotations

from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nautilus_trader.model.enums import BarAggregation, PriceType

from till_infinity.venues.deriv.common.symbol import deriv_instrument_id
from till_infinity.venues.deriv.data import DerivDataClient
from till_infinity.venues.deriv.parsing.data import bar_type_from_granularity


def _make_mock_data_client(*, wire_ensure: bool = False) -> MagicMock:
    """
    MagicMock with spec=DerivDataClient. Mocked instance methods are stubs by
    default — set ``wire_ensure=True`` for tests that need the real
    ``_ensure_tick_subscription`` / ``_ensure_bar_subscription`` to execute
    against the mock's own state.
    """
    mock = MagicMock(spec=DerivDataClient)
    mock._quote_subs = set()
    mock._trade_subs = set()
    mock._tick_sub_ids = {}
    mock._bar_sub_ids = {}
    mock._bar_granularities = defaultdict(set)
    mock._last_tick_id = {}
    mock._ws_client = MagicMock()
    mock._ws_client.subscribe = AsyncMock(return_value="sub-123")
    mock._ws_client.forget = AsyncMock()
    mock._ws_client.send = AsyncMock()
    mock._price_precision_for = MagicMock(return_value=4)

    if wire_ensure:

        async def _ensure_tick(iid):
            return await DerivDataClient._ensure_tick_subscription(mock, iid)

        async def _ensure_bar(iid, gran):
            return await DerivDataClient._ensure_bar_subscription(mock, iid, gran)

        async def _teardown_tick(iid):
            return await DerivDataClient._teardown_tick_subscription(mock, iid)

        mock._ensure_tick_subscription = AsyncMock(side_effect=_ensure_tick)
        mock._ensure_bar_subscription = AsyncMock(side_effect=_ensure_bar)
        mock._teardown_tick_subscription = AsyncMock(side_effect=_teardown_tick)
    return mock


# ---------------------------------------------------------------------------
# Subscribe handlers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscribe_quote_ticks_emits_ticks_subscribe() -> None:
    mock = _make_mock_data_client(wire_ensure=True)
    iid = deriv_instrument_id("R_50")
    command = SimpleNamespace(instrument_id=iid)

    await DerivDataClient._subscribe_quote_ticks(mock, command)

    assert iid in mock._quote_subs
    mock._ws_client.subscribe.assert_awaited_once_with({"ticks": "R_50"})
    assert mock._tick_sub_ids[iid] == "sub-123"


@pytest.mark.asyncio
async def test_subscribe_trade_ticks_reuses_tick_stream() -> None:
    """
    Quote and trade subscriptions share one Deriv ``ticks`` stream — calling
    subscribe-trade after subscribe-quote must NOT open a second subscription.
    """
    mock = _make_mock_data_client(wire_ensure=True)
    iid = deriv_instrument_id("R_50")
    await DerivDataClient._subscribe_quote_ticks(mock, SimpleNamespace(instrument_id=iid))
    await DerivDataClient._subscribe_trade_ticks(mock, SimpleNamespace(instrument_id=iid))

    assert iid in mock._quote_subs
    assert iid in mock._trade_subs
    # Still just one upstream subscribe.
    assert mock._ws_client.subscribe.await_count == 1


@pytest.mark.asyncio
async def test_unsubscribe_quote_ticks_keeps_stream_alive_for_trade() -> None:
    mock = _make_mock_data_client(wire_ensure=True)
    iid = deriv_instrument_id("R_50")
    await DerivDataClient._subscribe_quote_ticks(mock, SimpleNamespace(instrument_id=iid))
    await DerivDataClient._subscribe_trade_ticks(mock, SimpleNamespace(instrument_id=iid))

    await DerivDataClient._unsubscribe_quote_ticks(mock, SimpleNamespace(instrument_id=iid))

    assert iid not in mock._quote_subs
    assert iid in mock._trade_subs
    # Trade subs still live → must NOT have forgotten the ticks subscription.
    mock._ws_client.forget.assert_not_awaited()
    assert iid in mock._tick_sub_ids


@pytest.mark.asyncio
async def test_unsubscribe_quote_ticks_tears_down_when_no_trade() -> None:
    mock = _make_mock_data_client(wire_ensure=True)
    iid = deriv_instrument_id("R_50")
    await DerivDataClient._subscribe_quote_ticks(mock, SimpleNamespace(instrument_id=iid))

    await DerivDataClient._unsubscribe_quote_ticks(mock, SimpleNamespace(instrument_id=iid))

    mock._ws_client.forget.assert_awaited_once_with("sub-123")
    assert iid not in mock._tick_sub_ids


@pytest.mark.asyncio
async def test_subscribe_bars_sends_ticks_history_subscribe() -> None:
    mock = _make_mock_data_client(wire_ensure=True)
    iid = deriv_instrument_id("R_50")
    bar_type = bar_type_from_granularity(iid, 300)
    command = SimpleNamespace(bar_type=bar_type)

    await DerivDataClient._subscribe_bars(mock, command)

    mock._ws_client.subscribe.assert_awaited_once()
    payload = mock._ws_client.subscribe.await_args.args[0]
    assert payload["ticks_history"] == "R_50"
    assert payload["style"] == "candles"
    assert payload["granularity"] == 300
    assert payload["end"] == "latest"
    assert payload["count"] == 1
    assert (iid, 300) in mock._bar_sub_ids


@pytest.mark.asyncio
async def test_unsubscribe_bars_forgets_subscription() -> None:
    mock = _make_mock_data_client(wire_ensure=True)
    iid = deriv_instrument_id("R_50")
    bar_type = bar_type_from_granularity(iid, 60)
    await DerivDataClient._subscribe_bars(mock, SimpleNamespace(bar_type=bar_type))

    await DerivDataClient._unsubscribe_bars(mock, SimpleNamespace(bar_type=bar_type))

    mock._ws_client.forget.assert_awaited_once_with("sub-123")
    assert (iid, 60) not in mock._bar_sub_ids


@pytest.mark.asyncio
async def test_ensure_tick_subscription_is_idempotent() -> None:
    mock = _make_mock_data_client()
    iid = deriv_instrument_id("R_50")
    await DerivDataClient._ensure_tick_subscription(mock, iid)
    await DerivDataClient._ensure_tick_subscription(mock, iid)
    assert mock._ws_client.subscribe.await_count == 1


# ---------------------------------------------------------------------------
# WS message routing → _handle_data
# ---------------------------------------------------------------------------


def test_handle_ws_message_routes_tick() -> None:
    mock = _make_mock_data_client()
    DerivDataClient._handle_ws_message(
        mock,
        {"msg_type": "tick", "tick": {"symbol": "R_50", "epoch": 1700000000, "quote": 1.5}},
    )
    # Tick path hits _handle_tick which routes to _handle_data.
    mock._handle_tick.assert_called_once()


def test_handle_ws_message_routes_ohlc() -> None:
    mock = _make_mock_data_client()
    DerivDataClient._handle_ws_message(
        mock,
        {
            "msg_type": "ohlc",
            "ohlc": {
                "symbol": "R_50",
                "granularity": 60,
                "epoch": 1700000060,
                "open": "1",
                "high": "2",
                "low": "0.5",
                "close": "1.5",
            },
        },
    )
    mock._handle_ohlc.assert_called_once()


def test_handle_ws_message_ignores_unrelated_frames() -> None:
    mock = _make_mock_data_client()
    DerivDataClient._handle_ws_message(mock, {"msg_type": "ping"})
    DerivDataClient._handle_ws_message(mock, {"msg_type": "authorize"})
    mock._handle_tick.assert_not_called()
    mock._handle_ohlc.assert_not_called()


def test_handle_tick_emits_quote_when_subscribed() -> None:
    mock = _make_mock_data_client()
    iid = deriv_instrument_id("R_50")
    mock._quote_subs.add(iid)

    DerivDataClient._handle_tick(
        mock,
        {"symbol": "R_50", "epoch": 1700000000, "bid": 1.1, "ask": 1.3, "quote": 1.2},
    )
    mock._handle_data.assert_called_once()
    quote = mock._handle_data.call_args.args[0]
    assert float(quote.bid_price) == pytest.approx(1.1)
    assert float(quote.ask_price) == pytest.approx(1.3)


def test_handle_tick_emits_trade_only_on_new_id() -> None:
    mock = _make_mock_data_client()
    iid = deriv_instrument_id("R_50")
    mock._trade_subs.add(iid)

    # First call emits a trade.
    DerivDataClient._handle_tick(
        mock,
        {"symbol": "R_50", "epoch": 1700000000, "quote": 1.2, "id": "tick-1"},
    )
    # Same tick id again — must NOT emit a duplicate trade.
    DerivDataClient._handle_tick(
        mock,
        {"symbol": "R_50", "epoch": 1700000000, "quote": 1.2, "id": "tick-1"},
    )
    assert mock._handle_data.call_count == 1


def test_handle_tick_skips_when_not_subscribed() -> None:
    mock = _make_mock_data_client()
    DerivDataClient._handle_tick(
        mock,
        {"symbol": "R_50", "epoch": 1700000000, "quote": 1.2},
    )
    mock._handle_data.assert_not_called()


def test_handle_ohlc_emits_bar() -> None:
    mock = _make_mock_data_client()
    DerivDataClient._handle_ohlc(
        mock,
        {
            "symbol": "R_50",
            "granularity": 60,
            "epoch": 1700000060,
            "open": "1.0",
            "high": "1.5",
            "low": "0.9",
            "close": "1.3",
        },
    )
    mock._handle_data.assert_called_once()
    bar = mock._handle_data.call_args.args[0]
    assert bar.bar_type.spec.step == 1
    assert bar.bar_type.spec.aggregation == BarAggregation.MINUTE
    assert bar.bar_type.spec.price_type == PriceType.LAST


def test_handle_tick_ignores_missing_symbol() -> None:
    mock = _make_mock_data_client()
    DerivDataClient._handle_tick(mock, {"epoch": 1700000000, "quote": 1.2})
    mock._handle_data.assert_not_called()


# ---------------------------------------------------------------------------
# _request_bars
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_bars_sends_ticks_history_and_publishes_bars() -> None:
    mock = _make_mock_data_client()
    iid = deriv_instrument_id("R_50")
    bar_type = bar_type_from_granularity(iid, 60)

    mock._ws_client.send = AsyncMock(
        return_value={
            "candles": [
                {"epoch": 1700000000, "open": "1", "high": "2", "low": "0.5", "close": "1.5"},
                {"epoch": 1700000060, "open": "1.5", "high": "2", "low": "1", "close": "1.8"},
            ],
        },
    )

    request = SimpleNamespace(
        bar_type=bar_type,
        limit=2,
        start=None,
        end=None,
        id="req-1",
        params={},
    )
    await DerivDataClient._request_bars(mock, request)

    # One send to /ticks_history.
    payload = mock._ws_client.send.await_args.args[0]
    assert payload["ticks_history"] == "R_50"
    assert payload["style"] == "candles"
    assert payload["granularity"] == 60
    assert payload["count"] == 2

    # Two bars published upstream.
    mock._handle_bars.assert_called_once()
    kwargs = mock._handle_bars.call_args.kwargs
    assert len(kwargs["bars"]) == 2
    assert kwargs["correlation_id"] == "req-1"


@pytest.mark.asyncio
async def test_request_bars_forwards_error_silently() -> None:
    mock = _make_mock_data_client()
    iid = deriv_instrument_id("R_50")
    bar_type = bar_type_from_granularity(iid, 60)
    mock._ws_client.send = AsyncMock(return_value={"error": {"message": "bad"}})

    await DerivDataClient._request_bars(
        mock,
        SimpleNamespace(bar_type=bar_type, limit=10, start=None, end=None, id="r", params={}),
    )
    mock._handle_bars.assert_not_called()
