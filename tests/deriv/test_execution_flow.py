"""
Non-dry-run flow tests for DerivExecutionClient — covers the proposal→buy
path, reject branches, cancel with sell-fallback, contract_update, the three
report generators, reconcile_state, account refresh, and WS message routing.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import OrderSide, OrderType, TimeInForce
from nautilus_trader.model.identifiers import AccountId, ClientOrderId, StrategyId, VenueOrderId

from till_infinity.venues.deriv.common.enums import DerivContractCategory
from till_infinity.venues.deriv.common.symbol import deriv_instrument_id
from till_infinity.venues.deriv.execution import DerivExecutionClient


def _make_exec_mock() -> MagicMock:
    """
    MagicMock(spec=DerivExecutionClient) with the pure-helper methods wired
    to the real implementations. The dict-mutating helpers (_link_order,
    _on_contract_update, _on_transaction) and the report builders need the
    real code paths for the flow tests to observe real state changes.
    """
    mock = MagicMock(spec=DerivExecutionClient)
    mock._config = SimpleNamespace(
        dry_run=False,
        currency="USD",
        default_multiplier=100,
        default_duration=5,
        default_duration_unit="m",
        reconcile_on_connect=True,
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
    mock._log = MagicMock()

    # Wire the real implementations of the helper methods so dict mutations
    # and parsing actually happen.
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
    mock._coerce_contract_id.side_effect = lambda vid: DerivExecutionClient._coerce_contract_id(
        mock, vid
    )
    mock._build_order_status_report.side_effect = lambda c: (
        DerivExecutionClient._build_order_status_report(mock, c)
    )
    mock._build_fill_report.side_effect = lambda c: DerivExecutionClient._build_fill_report(mock, c)
    mock._build_position_report.side_effect = lambda c: DerivExecutionClient._build_position_report(
        mock, c
    )
    mock._on_contract_update.side_effect = lambda c: DerivExecutionClient._on_contract_update(
        mock, c
    )
    mock._on_transaction.side_effect = lambda t: DerivExecutionClient._on_transaction(mock, t)
    mock._order_side_for_contract_type.side_effect = (
        DerivExecutionClient._order_side_for_contract_type
    )
    mock._build_synth_instrument.side_effect = lambda **kwargs: (
        DerivExecutionClient._build_synth_instrument(mock, **kwargs)
    )
    return mock


def _make_submit_command(
    symbol: str = "R_50",
    side: OrderSide = OrderSide.BUY,
) -> SimpleNamespace:
    order = SimpleNamespace(
        instrument_id=deriv_instrument_id(symbol),
        side=side,
        order_type=OrderType.MARKET,
        quantity=SimpleNamespace(as_double=lambda: 10.0),
        client_order_id=ClientOrderId("cid-1"),
        strategy_id=StrategyId("S-1"),
        time_in_force=TimeInForce.GTC,
        tags=[],
        trigger_price=None,
    )
    return SimpleNamespace(order=order, strategy_id=StrategyId("S-1"))


# ---------------------------------------------------------------------------
# Submit-order flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_with_per_contract_synth_emits_against_binary_option() -> None:
    """
    With ``emit_per_contract_instruments=True`` and a binary contract type,
    the resulting OrderFilled must reference the synthesized BinaryOption,
    not the underlying.
    """
    mock = _make_exec_mock()
    mock._config.emit_per_contract_instruments = True

    async def _send(req, *_, **__):
        if req.get("proposal"):
            return {
                "proposal": {
                    "id": "p-1",
                    "ask_price": 1.0,
                    "payout": 1.95,
                    "duration": 5,
                    "duration_unit": "m",
                },
            }
        if req.get("buy"):
            return {
                "buy": {
                    "contract_id": 999_001,
                    "buy_price": 1.0,
                    "payout": 1.95,
                    "start_time": 1_700_000_000,
                    "date_expiry": 1_700_000_300,
                    "transaction_id": "tx-9",
                    "shortcode": "CALL_R_10_…",
                    "longcode": "Win 1.95 if R_10 strictly higher in 5m",
                },
            }
        return {}

    mock._ws_client.send.side_effect = _send
    await DerivExecutionClient._submit_order(mock, _make_submit_command())

    mock.generate_order_filled.assert_called_once()
    fill_kwargs = mock.generate_order_filled.call_args.kwargs
    iid_str = str(fill_kwargs["instrument_id"])
    assert iid_str == "R_50-CALL-999001.DERIV"
    # Cache must have been updated with the synthesized BinaryOption.
    mock._cache.add_instrument.assert_called_once()
    # Map maintained for later mark-price updates.
    assert mock._contract_instrument_id[999_001] == "R_50-CALL-999001.DERIV"


@pytest.mark.asyncio
async def test_submit_with_per_contract_synth_routes_continuous_pnl_to_cfd() -> None:
    """
    Continuous-PnL contracts (multipliers, turbos, vanillas, accumulators,
    lookbacks) get synthesized as ``Cfd`` instruments — not BinaryOption.
    The fill references the Cfd, the cache is populated, and the synth's
    margin reflects the contract's leverage.
    """
    from nautilus_trader.model.instruments import Cfd

    mock = _make_exec_mock()
    mock._config.emit_per_contract_instruments = True
    mock._default_category = DerivContractCategory.MULTIPLIER

    async def _send(req, *_, **__):
        if req.get("proposal"):
            return {"proposal": {"id": "p-1", "ask_price": 1.0}}
        if req.get("buy"):
            return {
                "buy": {"contract_id": 999_002, "buy_price": 1.0, "transaction_id": "tx-m"},
            }
        return {}

    mock._ws_client.send.side_effect = _send

    cmd = _make_submit_command()
    cmd.order.tags = ["contract_category=multiplier", "multiplier=400"]
    await DerivExecutionClient._submit_order(mock, cmd)

    mock.generate_order_filled.assert_called_once()
    fill_kwargs = mock.generate_order_filled.call_args.kwargs
    assert str(fill_kwargs["instrument_id"]) == "R_50-MULTUP-999002.DERIV"
    # Cache holds a synthesized Cfd, not a BinaryOption.
    mock._cache.add_instrument.assert_called_once()
    synth = mock._cache.add_instrument.call_args.args[0]
    assert isinstance(synth, Cfd)
    # 400x multiplier → margin_init = 1/400 = 0.0025.
    assert float(synth.margin_init) == pytest.approx(0.0025)
    assert mock._contract_instrument_id[999_002] == "R_50-MULTUP-999002.DERIV"


def test_auto_close_synth_emits_closing_fill() -> None:
    """
    On a sell transaction for a contract with a synth instrument, a
    synthetic MARKET SELL must be added to the cache and a closing fill
    emitted so the netting OMS can close the position.
    """
    from nautilus_trader.common.component import LiveClock
    from nautilus_trader.model.identifiers import TraderId
    from nautilus_trader.model.objects import Quantity

    from till_infinity.venues.deriv.instrument_synth import synth_binary_option_for

    instrument = synth_binary_option_for(
        buy={
            "contract_id": 999,
            "buy_price": 1.0,
            "payout": 1.95,
            "start_time": 1_700_000_000,
            "date_expiry": 1_700_000_300,
            "transaction_id": "tx",
            "shortcode": "s",
            "longcode": "l",
        },
        proposal={"duration": 5, "duration_unit": "m"},
        underlying="R_10",
        contract_type="CALL",
        ts_init=1_700_000_000_000_000_000,
    )

    mock = MagicMock(spec=DerivExecutionClient)
    mock._config = SimpleNamespace(
        emit_per_contract_instruments=True,
        currency="USD",
    )
    mock._currency = USD
    mock._clock = LiveClock()
    mock._cache = MagicMock()
    mock._cache.instrument.return_value = instrument
    position = SimpleNamespace(
        instrument_id=instrument.id,
        quantity=Quantity.from_int(1),
        strategy_id=StrategyId("S-1"),
        id="POS-1",
    )
    mock._cache.positions_open.return_value = [position]
    mock.trader_id = TraderId("TRADER-001")

    DerivExecutionClient._auto_close_synth(
        mock,
        999,
        str(instrument.id),
        {"amount": 1.95, "contract_id": 999, "action": "sell"},
    )

    # MARKET SELL must have been registered + filled.
    mock._cache.add_order.assert_called_once()
    mock.generate_order_submitted.assert_called_once()
    mock.generate_order_accepted.assert_called_once()
    mock.generate_order_filled.assert_called_once()

    fill = mock.generate_order_filled.call_args.kwargs
    assert fill["order_side"] == OrderSide.SELL
    assert fill["client_order_id"].value == "AUTO-CLOSE-999"
    assert fill["venue_order_id"].value == "AUTO-CLOSE-999"
    # Settlement at full payout → mark = 1.95/1.95 = 1.0.
    assert float(fill["last_px"]) == pytest.approx(1.0)


def test_auto_close_synth_no_op_without_open_position() -> None:
    """If the cache has no open position for the synth, the close is skipped."""
    from nautilus_trader.common.component import LiveClock

    mock = MagicMock(spec=DerivExecutionClient)
    mock._config = SimpleNamespace(emit_per_contract_instruments=True)
    mock._cache = MagicMock()
    instrument = MagicMock()
    mock._cache.instrument.return_value = instrument
    mock._cache.positions_open.return_value = []  # no position
    mock._currency = USD
    mock._clock = LiveClock()

    DerivExecutionClient._auto_close_synth(
        mock,
        999,
        "R_10-CALL-999.DERIV",
        {"amount": 1.0, "contract_id": 999, "action": "sell"},
    )

    mock._cache.add_order.assert_not_called()
    mock.generate_order_filled.assert_not_called()


def test_auto_close_synth_for_cfd_uses_dollar_close_price() -> None:
    """Cfd-routed contracts close in absolute dollars (no 0-1 normalization)."""
    from nautilus_trader.common.component import LiveClock
    from nautilus_trader.model.identifiers import TraderId
    from nautilus_trader.model.objects import Quantity

    from till_infinity.venues.deriv.instrument_synth import synth_cfd_for_contract

    instrument = synth_cfd_for_contract(
        buy={
            "contract_id": 1234,
            "buy_price": 1.0,
            "start_time": 1_700_000_000,
            "date_expiry": 0,
            "transaction_id": "tx",
        },
        proposal={"multiplier": 400, "stop_loss": 0.5},
        underlying="R_10",
        contract_type="MULTUP",
        ts_init=1_700_000_000_000_000_000,
    )

    mock = MagicMock(spec=DerivExecutionClient)
    mock._config = SimpleNamespace(emit_per_contract_instruments=True)
    mock._currency = USD
    mock._clock = LiveClock()
    mock._cache = MagicMock()
    mock._cache.instrument.return_value = instrument
    position = SimpleNamespace(
        instrument_id=instrument.id,
        quantity=Quantity.from_int(1),
        strategy_id=StrategyId("S-1"),
        id="POS-1",
    )
    mock._cache.positions_open.return_value = [position]
    mock.trader_id = TraderId("TRADER-001")

    DerivExecutionClient._auto_close_synth(
        mock,
        1234,
        str(instrument.id),
        {"amount": 1.42, "contract_id": 1234, "action": "sell"},
    )

    fill = mock.generate_order_filled.call_args.kwargs
    # Cfd close = absolute dollars (no normalization).
    assert float(fill["last_px"]) == pytest.approx(1.42, abs=1e-3)


@pytest.mark.asyncio
async def test_submit_unknown_contract_type_falls_back_to_underlying() -> None:
    """
    Defensive: if the contract type is neither binary nor continuous-PnL
    (e.g. a hypothetical new Deriv type the adapter doesn't yet classify),
    the synth is skipped and the fill goes against the underlying — no
    silent crashes.
    """
    mock = _make_exec_mock()
    mock._config.emit_per_contract_instruments = True

    async def _send(req, *_, **__):
        if req.get("proposal"):
            # Override contract_type to an unknown value the body builder
            # would never normally produce — simulates a future enum.
            return {"proposal": {"id": "p-1", "ask_price": 1.0}}
        if req.get("buy"):
            return {"buy": {"contract_id": 999_003, "buy_price": 1.0, "transaction_id": "tx-x"}}
        return {}

    mock._ws_client.send.side_effect = _send

    # Inject an unrecognized contract_type by patching build_proposal_request.
    import till_infinity.venues.deriv.execution as execution_mod

    original = execution_mod.build_proposal_request
    execution_mod.build_proposal_request = lambda *a, **kw: {
        **original(*a, **kw),
        "contract_type": "FUTURE_CONTRACT_TYPE",
    }
    try:
        await DerivExecutionClient._submit_order(mock, _make_submit_command())
    finally:
        execution_mod.build_proposal_request = original

    fill_kwargs = mock.generate_order_filled.call_args.kwargs
    assert str(fill_kwargs["instrument_id"]) == "R_50.DERIV"
    mock._cache.add_instrument.assert_not_called()
    assert mock._contract_instrument_id == {}


@pytest.mark.asyncio
async def test_submit_full_success_emits_submitted_accepted_filled() -> None:
    mock = _make_exec_mock()

    async def _send(req, *_, **__):
        if req.get("proposal"):
            return {"proposal": {"id": "p-1", "ask_price": 9.5}}
        if req.get("buy"):
            return {
                "buy": {"contract_id": 42_000_001, "buy_price": 9.5, "transaction_id": "tx-9"},
            }
        return {}

    mock._ws_client.send.side_effect = _send
    await DerivExecutionClient._submit_order(mock, _make_submit_command())

    assert mock._ws_client.send.await_count == 2
    mock.generate_order_submitted.assert_called_once()
    mock.generate_order_accepted.assert_called_once()
    mock.generate_order_filled.assert_called_once()
    mock.generate_order_rejected.assert_not_called()

    accepted = mock.generate_order_accepted.call_args.kwargs
    assert accepted["venue_order_id"].value == "42000001"
    assert str(mock._client_to_venue_order["cid-1"]) == "42000001"


@pytest.mark.asyncio
async def test_submit_rejects_on_proposal_error() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send = AsyncMock(
        return_value={"error": {"code": "InvalidSymbol", "message": "bad symbol"}},
    )

    await DerivExecutionClient._submit_order(mock, _make_submit_command())

    mock.generate_order_submitted.assert_called_once()
    mock.generate_order_accepted.assert_not_called()
    mock.generate_order_rejected.assert_called_once()
    reason = mock.generate_order_rejected.call_args.kwargs["reason"]
    assert "bad symbol" in reason


@pytest.mark.asyncio
async def test_submit_rejects_on_missing_proposal_id() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send = AsyncMock(return_value={"proposal": {"ask_price": 1.0}})
    await DerivExecutionClient._submit_order(mock, _make_submit_command())
    mock.generate_order_rejected.assert_called_once()
    assert "No proposal ID" in mock.generate_order_rejected.call_args.kwargs["reason"]


@pytest.mark.asyncio
async def test_submit_rejects_on_buy_error() -> None:
    mock = _make_exec_mock()

    async def _send(req, *_, **__):
        if req.get("proposal"):
            return {"proposal": {"id": "p-1", "ask_price": 1.0}}
        return {"error": {"code": "InsufficientBalance", "message": "low balance"}}

    mock._ws_client.send.side_effect = _send
    await DerivExecutionClient._submit_order(mock, _make_submit_command())
    mock.generate_order_accepted.assert_not_called()
    mock.generate_order_rejected.assert_called_once()
    assert "low balance" in mock.generate_order_rejected.call_args.kwargs["reason"]


@pytest.mark.asyncio
async def test_submit_rejects_on_unknown_category_tag() -> None:
    mock = _make_exec_mock()
    cmd = _make_submit_command()
    cmd.order.tags = ["contract_category=bogus"]
    await DerivExecutionClient._submit_order(mock, cmd)
    mock.generate_order_rejected.assert_called_once()
    reason = mock.generate_order_rejected.call_args.kwargs["reason"]
    assert "Unknown Deriv contract category" in reason


# ---------------------------------------------------------------------------
# Cancel flow w/ sell fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_success_uses_native_cancel() -> None:
    mock = _make_exec_mock()
    cid = ClientOrderId("cid-1")
    vid = VenueOrderId("42000001")
    mock._client_to_venue_order[cid.value] = vid

    mock._ws_client.send = AsyncMock(return_value={"cancel": {"success": 1}})

    command = SimpleNamespace(
        client_order_id=cid,
        venue_order_id=vid,
        instrument_id=deriv_instrument_id("R_50"),
        strategy_id=StrategyId("S-1"),
    )
    await DerivExecutionClient._cancel_order(mock, command)

    # Only the cancel call, no sell fallback.
    assert mock._ws_client.send.await_count == 1
    payload = mock._ws_client.send.await_args_list[0].args[0]
    assert payload == {"cancel": 42_000_001}
    mock.generate_order_canceled.assert_called_once()


@pytest.mark.asyncio
async def test_cancel_falls_back_to_sell_when_cancel_rejected() -> None:
    mock = _make_exec_mock()
    cid = ClientOrderId("cid-1")
    vid = VenueOrderId("42000001")
    mock._client_to_venue_order[cid.value] = vid

    calls = []

    async def _send(req, *_, **__):
        calls.append(req)
        if "cancel" in req:
            return {"error": {"code": "CancelNotAvailable", "message": "no"}}
        if "sell" in req:
            return {"sell": {"sold_for": 5.0}}
        return {}

    mock._ws_client.send.side_effect = _send
    command = SimpleNamespace(
        client_order_id=cid,
        venue_order_id=vid,
        instrument_id=deriv_instrument_id("R_50"),
        strategy_id=StrategyId("S-1"),
    )
    await DerivExecutionClient._cancel_order(mock, command)

    assert calls[0] == {"cancel": 42_000_001}
    assert calls[1] == {"sell": 42_000_001, "price": 0}
    mock.generate_order_canceled.assert_called_once()


@pytest.mark.asyncio
async def test_cancel_with_no_mapping_short_circuits() -> None:
    mock = _make_exec_mock()
    command = SimpleNamespace(
        client_order_id=ClientOrderId("cid-nope"),
        venue_order_id=None,
        instrument_id=deriv_instrument_id("R_50"),
        strategy_id=StrategyId("S-1"),
    )
    await DerivExecutionClient._cancel_order(mock, command)
    mock._ws_client.send.assert_not_awaited()
    mock.generate_order_canceled.assert_not_called()


# ---------------------------------------------------------------------------
# Modify flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_modify_sends_contract_update_and_emits_updated() -> None:
    mock = _make_exec_mock()
    cid = ClientOrderId("cid-1")
    vid = VenueOrderId("42000001")
    mock._client_to_venue_order[cid.value] = vid

    mock._ws_client.send = AsyncMock(return_value={"contract_update": {"success": 1}})
    command = SimpleNamespace(
        client_order_id=cid,
        venue_order_id=vid,
        instrument_id=deriv_instrument_id("R_50"),
        strategy_id=StrategyId("S-1"),
        quantity=None,
        price=Decimal("120.0"),
        trigger_price=Decimal("80.0"),
    )
    await DerivExecutionClient._modify_order(mock, command)

    payload = mock._ws_client.send.await_args.args[0]
    assert payload["contract_update"] == 1
    assert payload["contract_id"] == 42_000_001
    assert payload["limit_order"] == {"take_profit": 120.0, "stop_loss": 80.0}
    mock.generate_order_updated.assert_called_once()


@pytest.mark.asyncio
async def test_modify_error_leaves_no_update_emitted() -> None:
    mock = _make_exec_mock()
    cid = ClientOrderId("cid-1")
    vid = VenueOrderId("42000001")
    mock._client_to_venue_order[cid.value] = vid
    mock._ws_client.send = AsyncMock(return_value={"error": {"message": "cannot modify"}})

    command = SimpleNamespace(
        client_order_id=cid,
        venue_order_id=vid,
        instrument_id=deriv_instrument_id("R_50"),
        strategy_id=StrategyId("S-1"),
        quantity=None,
        price=Decimal("120.0"),
        trigger_price=None,
    )
    await DerivExecutionClient._modify_order(mock, command)
    mock.generate_order_updated.assert_not_called()


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_order_status_reports_from_portfolio() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send = AsyncMock(
        return_value={
            "portfolio": {
                "contracts": [
                    {
                        "contract_id": 1,
                        "symbol": "R_50",
                        "contract_type": "CALL",
                        "buy_price": 9.5,
                    },
                    {
                        "contract_id": 2,
                        "symbol": "R_100",
                        "contract_type": "PUT",
                        "buy_price": 5.0,
                    },
                ],
            },
        },
    )
    reports = await DerivExecutionClient.generate_order_status_reports(
        mock,
        SimpleNamespace(),
    )
    assert len(reports) == 2
    assert {r.venue_order_id.value for r in reports} == {"1", "2"}
    assert reports[0].order_side == OrderSide.BUY
    assert reports[1].order_side == OrderSide.SELL


@pytest.mark.asyncio
async def test_generate_fill_reports_parses_profit_table() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send = AsyncMock(
        return_value={
            "profit_table": {
                "transactions": [
                    {
                        "contract_id": 1,
                        "symbol": "R_50",
                        "shortcode": "CALL_R_50_...",
                        "buy_price": 10.0,
                        "sell_price": 12.5,
                        "sell_time": 1_700_000_000,
                    },
                ],
            },
        },
    )
    reports = await DerivExecutionClient.generate_fill_reports(
        mock,
        SimpleNamespace(start=None, end=None),
    )
    assert len(reports) == 1
    assert reports[0].venue_order_id.value == "1"
    assert float(reports[0].last_px) == pytest.approx(12.5)
    assert reports[0].ts_event == 1_700_000_000 * 1_000_000_000


@pytest.mark.asyncio
async def test_generate_position_status_reports_filters_zero_size() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send = AsyncMock(
        return_value={
            "portfolio": {
                "contracts": [
                    {
                        "contract_id": 10,
                        "symbol": "R_50",
                        "contract_type": "MULTUP",
                        "buy_price": 5.0,
                    },
                    {
                        "contract_id": 11,
                        "symbol": "R_100",
                        "contract_type": "MULTDOWN",
                        "buy_price": 0,
                    },  # filtered
                ],
            },
        },
    )
    reports = await DerivExecutionClient.generate_position_status_reports(
        mock,
        SimpleNamespace(),
    )
    assert len(reports) == 1
    assert reports[0].instrument_id.symbol.value == "R_50"


# ---------------------------------------------------------------------------
# Reconcile + account refresh
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_state_subscribes_to_each_open_contract() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send = AsyncMock(
        return_value={
            "portfolio": {
                "contracts": [
                    {"contract_id": 111},
                    {"contract_id": 222},
                ],
            },
        },
    )
    await DerivExecutionClient._reconcile_state(mock)
    assert 111 in mock._open_contracts
    assert 222 in mock._open_contracts
    # One subscribe per contract for live P&L streaming.
    assert mock._ws_client.subscribe.await_count == 2


@pytest.mark.asyncio
async def test_refresh_account_generates_balance_state() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send = AsyncMock(
        return_value={"balance": {"balance": 1234.56, "currency": "USD"}},
    )
    await DerivExecutionClient._refresh_account(mock)
    mock.generate_account_state.assert_called_once()
    kwargs = mock.generate_account_state.call_args.kwargs
    assert kwargs["reported"] is True
    balances = kwargs["balances"]
    assert len(balances) == 1
    assert str(balances[0].total) == "1234.56 USD"


@pytest.mark.asyncio
async def test_refresh_account_silent_on_error() -> None:
    mock = _make_exec_mock()
    mock._ws_client.send = AsyncMock(return_value={"error": {"message": "nope"}})
    await DerivExecutionClient._refresh_account(mock)
    mock.generate_account_state.assert_not_called()


# ---------------------------------------------------------------------------
# WS message routing
# ---------------------------------------------------------------------------


def test_ws_routing_stores_open_contract() -> None:
    mock = _make_exec_mock()
    DerivExecutionClient._handle_ws_message(
        mock,
        {
            "msg_type": "proposal_open_contract",
            "proposal_open_contract": {"contract_id": 500, "profit": 1.0},
        },
    )
    assert 500 in mock._open_contracts


def test_ws_routing_sell_transaction_removes_open_contract() -> None:
    mock = _make_exec_mock()
    mock._open_contracts[700] = {"contract_id": 700}
    DerivExecutionClient._handle_ws_message(
        mock,
        {
            "msg_type": "transaction",
            "transaction": {"action": "sell", "contract_id": 700},
        },
    )
    assert 700 not in mock._open_contracts


def test_ws_routing_non_sell_transaction_keeps_contract() -> None:
    mock = _make_exec_mock()
    mock._open_contracts[800] = {"contract_id": 800}
    DerivExecutionClient._handle_ws_message(
        mock,
        {
            "msg_type": "transaction",
            "transaction": {"action": "buy", "contract_id": 800},
        },
    )
    assert 800 in mock._open_contracts
