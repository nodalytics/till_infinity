"""
Verifies ``DerivExecClientConfig.dry_run=True`` short-circuits network calls
in ``_submit_order`` / ``_cancel_order`` / ``_modify_order`` and emits
synthetic order events instead.

Uses ``MagicMock(spec=DerivExecutionClient)`` to auto-stub every attribute
the method touches (including Cython-backed ``_log``), and invokes the real
class methods as unbound functions against the mock — so a regression in the
dry-run branch shows up here.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce
from nautilus_trader.model.identifiers import ClientOrderId, StrategyId, VenueOrderId

from till_infinity.venues.deriv.common.enums import DerivContractCategory
from till_infinity.venues.deriv.common.symbol import deriv_instrument_id
from till_infinity.venues.deriv.execution import DerivExecutionClient

_DEFAULT_CURRENCY = USD


def _make_mock_client(*, dry_run: bool) -> MagicMock:
    mock = MagicMock(spec=DerivExecutionClient)
    mock._config = SimpleNamespace(
        dry_run=dry_run,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
        emit_per_contract_instruments=False,
    )
    mock._default_category = DerivContractCategory.RISE_FALL
    mock._currency = _DEFAULT_CURRENCY
    mock._clock = SimpleNamespace(timestamp_ns=lambda: 1_700_000_000_000_000_000)
    mock._cache = MagicMock()
    mock._cache.instrument.return_value = None  # Fall back to default precision.
    mock._client_to_venue_order = {}
    mock._venue_to_client_order = {}
    mock._open_contracts = {}

    mock._ws_client = MagicMock()
    mock._ws_client.send = AsyncMock(
        return_value={
            "proposal": {"id": "prop-abc", "ask_price": 1.0},
            "buy": {"contract_id": 987654, "buy_price": 1.0, "transaction_id": "tx-1"},
        },
    )
    return mock


def _make_submit_command(symbol: str = "R_50") -> SimpleNamespace:
    order = SimpleNamespace(
        instrument_id=deriv_instrument_id(symbol),
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=SimpleNamespace(as_double=lambda: 10.0),
        client_order_id=ClientOrderId("cid-dry-1"),
        strategy_id=StrategyId("S-DRY-1"),
        time_in_force=TimeInForce.GTC,
        tags=[],
        trigger_price=None,
    )
    return SimpleNamespace(order=order, strategy_id=StrategyId("S-DRY-1"))


@pytest.mark.asyncio
async def test_dry_run_submit_skips_ws_and_emits_accepted() -> None:
    mock = _make_mock_client(dry_run=True)
    command = _make_submit_command()

    await DerivExecutionClient._submit_order(mock, command)

    mock._ws_client.send.assert_not_called()
    mock.generate_order_submitted.assert_called_once()
    mock.generate_order_accepted.assert_called_once()
    # The dry-run branch links a DRY-* venue id and delegates the fill to
    # ``_synthetic_fill`` (which in turn calls generate_order_filled — that
    # delegation is tested elsewhere).
    mock._link_order.assert_called_once()
    mock._synthetic_fill.assert_called_once()
    mock.generate_order_rejected.assert_not_called()

    accepted_kwargs = mock.generate_order_accepted.call_args.kwargs
    assert accepted_kwargs["venue_order_id"].value.startswith("DRY-")


@pytest.mark.asyncio
async def test_non_dry_run_submit_hits_ws_twice() -> None:
    """Live path: one proposal send, one buy send."""
    mock = _make_mock_client(dry_run=False)

    async def _send(req, *_args, **_kwargs):
        # Emulate Deriv's sequential proposal → buy responses.
        if req.get("proposal"):
            return {"proposal": {"id": "prop-abc", "ask_price": 1.0}}
        if req.get("buy"):
            return {"buy": {"contract_id": 987654, "buy_price": 1.0, "transaction_id": "tx-1"}}
        return {}

    mock._ws_client.send = AsyncMock(side_effect=_send)
    command = _make_submit_command()

    await DerivExecutionClient._submit_order(mock, command)

    assert mock._ws_client.send.call_count == 2
    mock.generate_order_accepted.assert_called_once()
    mock.generate_order_filled.assert_called_once()


@pytest.mark.asyncio
async def test_dry_run_cancel_skips_ws_and_emits_canceled() -> None:
    mock = _make_mock_client(dry_run=True)
    cid = ClientOrderId("cid-dry-1")
    vid = VenueOrderId("123456")  # Must coerce to int for contract_id.
    mock._client_to_venue_order[cid.value] = vid
    mock._venue_to_client_order[vid] = cid.value

    command = SimpleNamespace(
        client_order_id=cid,
        venue_order_id=vid,
        instrument_id=deriv_instrument_id("R_50"),
        strategy_id=StrategyId("S-DRY-1"),
    )
    await DerivExecutionClient._cancel_order(mock, command)

    mock._ws_client.send.assert_not_called()
    mock.generate_order_canceled.assert_called_once()


@pytest.mark.asyncio
async def test_dry_run_modify_skips_ws_and_emits_updated() -> None:
    mock = _make_mock_client(dry_run=True)
    cid = ClientOrderId("cid-dry-1")
    vid = VenueOrderId("123456")
    mock._client_to_venue_order[cid.value] = vid
    mock._venue_to_client_order[vid] = cid.value

    command = SimpleNamespace(
        client_order_id=cid,
        venue_order_id=vid,
        instrument_id=deriv_instrument_id("R_50"),
        strategy_id=StrategyId("S-DRY-1"),
        quantity=None,
        price=Decimal("2.5"),
        trigger_price=Decimal("1.0"),
    )
    await DerivExecutionClient._modify_order(mock, command)

    mock._ws_client.send.assert_not_called()
    mock.generate_order_updated.assert_called_once()


@pytest.mark.asyncio
async def test_non_dry_run_cancel_hits_ws() -> None:
    mock = _make_mock_client(dry_run=False)
    mock._ws_client.send = AsyncMock(return_value={})
    cid = ClientOrderId("cid-real-1")
    vid = VenueOrderId("654321")
    mock._client_to_venue_order[cid.value] = vid

    command = SimpleNamespace(
        client_order_id=cid,
        venue_order_id=vid,
        instrument_id=deriv_instrument_id("R_50"),
        strategy_id=StrategyId("S-REAL"),
    )
    await DerivExecutionClient._cancel_order(mock, command)

    # cancel first → sell fallback when cancel returns empty dict (no error key,
    # so the call itself counts as successful; only one send expected).
    assert mock._ws_client.send.call_count >= 1
    mock.generate_order_canceled.assert_called_once()
