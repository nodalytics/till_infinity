from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal
from typing import Any

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.enums import LogColor
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import (
    CancelAllOrders,
    CancelOrder,
    GenerateFillReports,
    GenerateOrderStatusReport,
    GenerateOrderStatusReports,
    GeneratePositionStatusReports,
    ModifyOrder,
    QueryAccount,
    SubmitOrder,
)
from nautilus_trader.execution.reports import FillReport, OrderStatusReport, PositionStatusReport
from nautilus_trader.live.execution_client import LiveExecutionClient
from nautilus_trader.model.enums import (
    AccountType,
    OmsType,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    ClientOrderId,
    TradeId,
    VenueOrderId,
)
from nautilus_trader.model.objects import Currency, Money, Price, Quantity
from nautilus_trader.model.orders import Order

from till_infinity.venues.deriv.common.constants import DERIV_CLIENT_ID, DERIV_VENUE
from till_infinity.venues.deriv.common.enums import (
    DERIV_LONG_CONTRACT_TYPES,
    DerivContractCategory,
    DerivContractType,
)
from till_infinity.venues.deriv.common.parsing import contract_type_for, parse_contract_category
from till_infinity.venues.deriv.common.symbol import deriv_instrument_id, deriv_symbol, names
from till_infinity.venues.deriv.config import DerivExecClientConfig
from till_infinity.venues.deriv.instrument_synth import (
    is_binary_contract_type,
    is_continuous_pnl_contract_type,
    synth_binary_option_for,
    synth_cfd_for_contract,
)
from till_infinity.venues.deriv.providers import DerivInstrumentProvider
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient


def _extract_tags(order: Order) -> dict[str, Any]:
    """
    Normalize order.tags (list[str] or dict) into a plain dict so strategies
    can override contract parameters without a typed schema.
    """
    import json as _json

    raw = getattr(order, "tags", None)
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    tags: dict[str, Any] = {}
    for entry in raw:
        if not isinstance(entry, str):
            continue
        if entry.startswith("{"):
            with contextlib.suppress(Exception):
                tags.update(_json.loads(entry))
        elif "=" in entry:
            k, _, v = entry.partition("=")
            tags[k.strip()] = v.strip()
    return tags


def build_proposal_request(
    order: Order,
    *,
    category: DerivContractCategory,
    currency: str,
    default_multiplier: int,
    default_duration: int,
    default_duration_unit: str,
    legacy: bool = False,
) -> dict[str, Any]:
    """
    Build the JSON body for a ``{"proposal": 1, ...}`` call from a Nautilus
    order. Exposed at module level so the shape can be asserted in tests
    without a live execution client.
    """
    tags = _extract_tags(order)
    contract_type = contract_type_for(category, order.side).value
    amount = float(order.quantity.as_double())

    body: dict[str, Any] = {
        "proposal": 1,
        "amount": amount,
        "basis": "stake",
        "contract_type": contract_type,
        "currency": currency,
        **names(deriv_symbol(order.instrument_id), legacy=legacy),
    }

    if category == DerivContractCategory.MULTIPLIER:
        body["multiplier"] = int(tags.get("multiplier", default_multiplier))
        if "cancellation" in tags:
            body["cancellation"] = tags["cancellation"]
        limit_order: dict[str, Any] = {}
        if "stop_loss" in tags:
            limit_order["stop_loss"] = float(tags["stop_loss"])
        if "take_profit" in tags:
            limit_order["take_profit"] = float(tags["take_profit"])
        if limit_order:
            body["limit_order"] = limit_order
    elif category == DerivContractCategory.ACCUMULATOR:
        body["growth_rate"] = float(tags.get("growth_rate", 0.01))
        if "take_profit" in tags:
            body["limit_order"] = {"take_profit": float(tags["take_profit"])}
    else:
        body["duration"] = int(tags.get("duration", default_duration))
        body["duration_unit"] = tags.get("duration_unit", default_duration_unit)

    trigger_price = getattr(order, "trigger_price", None)
    if trigger_price is not None:
        body["barrier"] = str(float(trigger_price))
    for key in ("barrier", "barrier2"):
        if key in tags:
            body[key] = str(tags[key])
    if "selected_tick" in tags:
        body["selected_tick"] = int(tags["selected_tick"])
    if "payout_per_point" in tags:
        body["payout_per_point"] = float(tags["payout_per_point"])

    return body


class DerivExecutionClient(LiveExecutionClient):
    """
    Execution client for Deriv.

    Follows the proposal → buy flow: every order fetches a price quote and
    then executes at the quoted ``ask_price``. Open contracts are tracked via
    the ``proposal_open_contract`` stream for live P&L.
    """

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        ws_client: DerivWebSocketClient,
        msgbus: MessageBus,
        cache: Cache,
        clock: LiveClock,
        instrument_provider: DerivInstrumentProvider,
        config: DerivExecClientConfig,
        name: str | None,
    ) -> None:
        currency = Currency.from_str(config.currency)
        super().__init__(
            loop=loop,
            client_id=ClientId(name) if name else DERIV_CLIENT_ID,
            venue=DERIV_VENUE,
            oms_type=OmsType.NETTING,
            account_type=AccountType.CASH,
            base_currency=currency,
            instrument_provider=instrument_provider,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
        )
        self._config = config
        self._ws_client = ws_client
        self._ws_client.set_handler(self._handle_ws_message)

        account_id = AccountId(f"{name or DERIV_VENUE.value}-001")
        self._set_account_id(account_id)

        self._currency = currency
        self._default_category = parse_contract_category(config.default_contract_category)

        self._client_to_venue_order: dict[str, VenueOrderId] = {}
        self._venue_to_client_order: dict[VenueOrderId, str] = {}
        self._open_contracts: dict[int, dict[str, Any]] = {}
        # Per-contract instrument synthesis — tracks which contract_id we
        # have a BinaryOption synthesized for, so _on_contract_update can
        # publish mark-price events and _on_transaction can clean up.
        self._contract_instrument_id: dict[int, str] = {}

        self._log.info(f"demo={config.demo}", LogColor.BLUE)
        self._log.info(f"account_id={account_id.value}", LogColor.BLUE)
        if config.emit_per_contract_instruments:
            self._log.info("per-contract BinaryOption synthesis ENABLED", LogColor.BLUE)
        self._log.info(f"default_category={self._default_category.value}", LogColor.BLUE)

    async def _connect(self) -> None:
        await self._ws_client.connect()
        await self._instrument_provider.initialize()

        try:
            await self._refresh_account()
        except Exception as e:
            self._log.error(f"Failed to prime Deriv account: {e}")

        if self._config.reconcile_on_connect:
            try:
                await self._reconcile_state()
            except Exception as e:
                self._log.error(f"Reconciliation failed: {e}")

        try:
            await self._ws_client.subscribe({"transaction": 1})
        except Exception as e:
            self._log.error(f"transaction subscribe failed: {e}")

    async def _reconcile_state(self) -> None:
        resp = await self._ws_client.send({"portfolio": 1})
        contracts = (resp.get("portfolio") or {}).get("contracts", []) if resp else []
        for contract in contracts:
            contract_id = contract.get("contract_id")
            if contract_id is None:
                continue
            self._open_contracts[int(contract_id)] = contract
            # Re-synthesize per-contract instruments so reconnects don't lose
            # the binding from contract_id → BinaryOption position. Skipped
            # silently when the flag is off or the contract type isn't binary.
            self._maybe_resynth_for(contract)
            # Re-subscribe for live P&L on every resting contract.
            try:
                await self._ws_client.subscribe(
                    {"proposal_open_contract": 1, "contract_id": int(contract_id)},
                )
            except Exception as e:
                self._log.warning(f"resubscribe proposal_open_contract {contract_id}: {e}")
        self._log.info(f"Reconciled {len(contracts)} open contracts", LogColor.BLUE)

    def _build_synth_instrument(
        self,
        *,
        ct_str: str,
        buy: dict[str, Any],
        proposal: dict[str, Any] | None,
        underlying: str,
    ):
        """
        Pick the right synthesizer for ``ct_str`` (BinaryOption or Cfd) and
        return the constructed instrument, or ``None`` when the contract
        type doesn't fit either bucket. Errors are logged and swallowed —
        the caller falls back to the underlying-as-instrument path.
        """
        try:
            if is_binary_contract_type(ct_str):
                return synth_binary_option_for(
                    buy=buy,
                    proposal=proposal,
                    underlying=underlying,
                    contract_type=ct_str,
                    currency=self._currency,
                    ts_init=self._clock.timestamp_ns(),
                )
            if is_continuous_pnl_contract_type(ct_str):
                return synth_cfd_for_contract(
                    buy=buy,
                    proposal=proposal,
                    underlying=underlying,
                    contract_type=ct_str,
                    currency=self._currency,
                    ts_init=self._clock.timestamp_ns(),
                )
        except Exception as e:
            self._log.warning(
                f"per-contract synthesis failed for {ct_str} on {underlying}: {e}",
            )
        return None

    def _maybe_resynth_for(self, contract: dict[str, Any]) -> None:
        """
        Restore a per-contract instrument from a portfolio entry seen on
        reconnect. Routes to BinaryOption or Cfd via _build_synth_instrument
        so the resync logic mirrors the buy-time path.
        """
        if not self._config.emit_per_contract_instruments:
            return
        contract_id = contract.get("contract_id")
        if contract_id is None:
            return
        if int(contract_id) in self._contract_instrument_id:
            return
        contract_type = contract.get("contract_type") or ""
        underlying = contract.get("underlying") or contract.get("symbol")
        if not underlying:
            return
        synth = self._build_synth_instrument(
            ct_str=contract_type,
            buy=contract,
            proposal=None,
            underlying=underlying,
        )
        if synth is None:
            return
        self._cache.add_instrument(synth)
        self._contract_instrument_id[int(contract_id)] = synth.id.value

    async def _disconnect(self) -> None:
        await self._ws_client.disconnect()

    # -- Account ----------------------------------------------------------

    async def _refresh_account(self) -> None:
        resp = await self._ws_client.send({"balance": 1})
        if resp.get("error"):
            self._log.warning(f"balance error: {resp['error']}")
            return
        info = resp.get("balance") or {}
        amount = Decimal(str(info.get("balance", 0)))
        ccy = Currency.from_str(info.get("currency") or self._config.currency)
        total = Money(amount, ccy)
        from nautilus_trader.model.objects import AccountBalance

        self.generate_account_state(
            balances=[AccountBalance(total=total, locked=Money(Decimal(0), ccy), free=total)],
            margins=[],
            reported=True,
            ts_event=self._clock.timestamp_ns(),
        )

    async def query_account(self, command: QueryAccount) -> None:
        await self._refresh_account()

    # -- Submit -----------------------------------------------------------

    async def _submit_order(self, command: SubmitOrder) -> None:  # noqa: PLR0915 - one branch per contract category; splitting it is a port-risk refactor
        order = command.order

        tags = _extract_tags(order)
        try:
            category = (
                parse_contract_category(tags["contract_category"])
                if "contract_category" in tags
                else self._default_category
            )
        except ValueError as e:
            self._reject(command, order, str(e))
            return

        proposal_req = build_proposal_request(
            order,
            category=category,
            currency=self._config.currency,
            default_multiplier=self._config.default_multiplier,
            default_duration=self._config.default_duration,
            default_duration_unit=self._config.default_duration_unit,
        )

        self.generate_order_submitted(
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            ts_event=self._clock.timestamp_ns(),
        )

        if self._config.dry_run:
            venue_order_id = VenueOrderId(f"DRY-{order.client_order_id.value}")
            self._link_order(order.client_order_id.value, venue_order_id)
            self._log.info(f"[DRY-RUN] proposal={proposal_req}", LogColor.MAGENTA)
            self.generate_order_accepted(
                strategy_id=order.strategy_id,
                instrument_id=order.instrument_id,
                client_order_id=order.client_order_id,
                venue_order_id=venue_order_id,
                ts_event=self._clock.timestamp_ns(),
            )
            self._synthetic_fill(command, order, price=float(proposal_req["amount"]))
            return

        try:
            proposal_resp = await self._ws_client.send(proposal_req, timeout=10.0)
        except Exception as e:
            self._reject(command, order, str(e)[:200])
            return
        if proposal_resp.get("error"):
            err = proposal_resp["error"]
            self._reject(command, order, str(err.get("message", err))[:200])
            return

        proposal = proposal_resp.get("proposal") or {}
        proposal_id = proposal.get("id")
        if not proposal_id:
            self._reject(command, order, "No proposal ID returned")
            return

        try:
            buy_resp = await self._ws_client.send(
                {
                    "buy": proposal_id,
                    "price": float(proposal.get("ask_price", proposal_req["amount"])),
                    "subscribe": 1,
                },
                timeout=10.0,
            )
        except Exception as e:
            self._reject(command, order, str(e)[:200])
            return
        if buy_resp.get("error"):
            err = buy_resp["error"]
            self._reject(command, order, str(err.get("message", err))[:200])
            return

        buy = buy_resp.get("buy") or {}
        contract_id = buy.get("contract_id")
        buy_price = float(buy.get("buy_price", proposal_req["amount"]))
        transaction_id = str(buy.get("transaction_id") or UUID4())

        venue_order_id = VenueOrderId(str(contract_id))
        self._link_order(order.client_order_id.value, venue_order_id)

        self.generate_order_accepted(
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=venue_order_id,
            ts_event=self._clock.timestamp_ns(),
        )

        # Pick the instrument the OrderFilled will reference.
        #   binary contracts             → synthesized BinaryOption
        #   continuous-PnL contracts     → synthesized Cfd
        #   anything else (or flag off)  → underlying
        # Synthesizing per-contract gives the cache + risk engine + position
        # tracker correct one-position-per-contract semantics.
        fill_instrument_id = order.instrument_id
        if self._config.emit_per_contract_instruments and contract_id is not None:
            ct_str = proposal_req.get("contract_type", "")
            # Merge the request body (carries user inputs like multiplier,
            # duration, barrier) with the response (server-side fields like
            # payout, longcode, ask_price). Response wins on conflicts.
            merged_proposal = {**proposal_req, **proposal}
            synth = self._build_synth_instrument(
                ct_str=ct_str,
                buy=buy,
                proposal=merged_proposal,
                underlying=deriv_symbol(order.instrument_id),
            )
            if synth is not None:
                # cache.add_instrument is the canonical publish path —
                # strategies reading via ``cache.instrument(id)`` and the
                # data engine's instrument lookups both see it.
                self._cache.add_instrument(synth)
                fill_instrument_id = synth.id
                self._contract_instrument_id[int(contract_id)] = synth.id.value

        instrument = self._cache.instrument(fill_instrument_id) or self._cache.instrument(
            order.instrument_id,
        )
        price_prec = instrument.price_precision if instrument else 2
        size_prec = instrument.size_precision if instrument else 2

        self.generate_order_filled(
            strategy_id=order.strategy_id,
            instrument_id=fill_instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=venue_order_id,
            venue_position_id=None,
            trade_id=TradeId(transaction_id),
            order_side=order.side,
            order_type=order.order_type,
            last_qty=Quantity(float(order.quantity.as_double()), size_prec),
            last_px=Price(buy_price, price_prec),
            quote_currency=self._currency,
            commission=Money(Decimal(0), self._currency),
            liquidity_side=None,
            ts_event=self._clock.timestamp_ns(),
        )

    def _synthetic_fill(self, command: SubmitOrder, order: Order, *, price: float) -> None:
        instrument = self._cache.instrument(order.instrument_id)
        price_prec = instrument.price_precision if instrument else 2
        size_prec = instrument.size_precision if instrument else 2
        self.generate_order_filled(
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=self._client_to_venue_order[order.client_order_id.value],
            venue_position_id=None,
            trade_id=TradeId(f"DRY-{order.client_order_id.value}"),
            order_side=order.side,
            order_type=order.order_type,
            last_qty=Quantity(float(order.quantity.as_double()), size_prec),
            last_px=Price(price, price_prec),
            quote_currency=self._currency,
            commission=Money(Decimal(0), self._currency),
            liquidity_side=None,
            ts_event=self._clock.timestamp_ns(),
        )

    def _reject(self, command: SubmitOrder, order: Order, reason: str) -> None:
        self.generate_order_rejected(
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            reason=reason,
            ts_event=self._clock.timestamp_ns(),
        )

    def _link_order(self, client_order_id: str, venue_order_id: VenueOrderId) -> None:
        self._client_to_venue_order[client_order_id] = venue_order_id
        self._venue_to_client_order[venue_order_id] = client_order_id

    # -- Cancel / modify --------------------------------------------------

    async def _cancel_order(self, command: CancelOrder) -> None:
        venue_order_id = command.venue_order_id or self._client_to_venue_order.get(
            command.client_order_id.value,
        )
        if venue_order_id is None:
            self._log.error(f"Cannot cancel {command.client_order_id}: no venue_order_id mapping")
            return

        contract_id = self._coerce_contract_id(venue_order_id)
        if contract_id is None:
            return

        if self._config.dry_run:
            self._log.info(f"[DRY-RUN] cancel contract={contract_id}", LogColor.MAGENTA)
        else:
            # Try native cancel first; fall back to market sell.
            try:
                resp = await self._ws_client.send({"cancel": contract_id}, timeout=10.0)
            except Exception as e:
                self._log.debug(f"cancel failed; falling back to sell: {e}")
                resp = {"error": True}
            if resp.get("error"):
                try:
                    await self._ws_client.send({"sell": contract_id, "price": 0}, timeout=10.0)
                except Exception as e:
                    self._log.error(f"sell fallback failed {contract_id}: {e}")
                    return

        self._open_contracts.pop(contract_id, None)
        self.generate_order_canceled(
            strategy_id=command.strategy_id,
            instrument_id=command.instrument_id,
            client_order_id=command.client_order_id,
            venue_order_id=venue_order_id,
            ts_event=self._clock.timestamp_ns(),
        )

    async def _cancel_all_orders(self, command: CancelAllOrders) -> None:
        try:
            await self._ws_client.send({"sell_expired": 1}, timeout=10.0)
        except Exception as e:
            self._log.error(f"sell_expired failed: {e}")

    async def _modify_order(self, command: ModifyOrder) -> None:
        venue_order_id = command.venue_order_id or self._client_to_venue_order.get(
            command.client_order_id.value,
        )
        if venue_order_id is None:
            self._log.error(f"Cannot modify {command.client_order_id}: no venue_order_id mapping")
            return
        contract_id = self._coerce_contract_id(venue_order_id)
        if contract_id is None:
            return

        limit_order: dict[str, Any] = {}
        if command.price is not None:
            limit_order["take_profit"] = float(command.price)
        if command.trigger_price is not None:
            limit_order["stop_loss"] = float(command.trigger_price)
        update_req: dict[str, Any] = {"contract_update": 1, "contract_id": contract_id}
        if limit_order:
            update_req["limit_order"] = limit_order

        if self._config.dry_run:
            self._log.info(f"[DRY-RUN] contract_update={update_req}", LogColor.MAGENTA)
        else:
            try:
                resp = await self._ws_client.send(update_req, timeout=10.0)
            except Exception as e:
                self._log.error(f"contract_update failed {contract_id}: {e}")
                return
            if resp.get("error"):
                self._log.error(f"contract_update error: {resp['error']}")
                return

        self.generate_order_updated(
            strategy_id=command.strategy_id,
            instrument_id=command.instrument_id,
            client_order_id=command.client_order_id,
            venue_order_id=venue_order_id,
            quantity=command.quantity,
            price=command.price,
            trigger_price=command.trigger_price,
            ts_event=self._clock.timestamp_ns(),
            venue_order_id_modified=False,
        )

    def _coerce_contract_id(self, venue_order_id: VenueOrderId) -> int | None:
        raw = venue_order_id.value
        try:
            return int(raw)
        except ValueError:
            self._log.warning(f"Non-numeric venue_order_id (dry-run?): {raw}")
            return None

    # -- Reports ----------------------------------------------------------

    async def generate_order_status_report(
        self,
        command: GenerateOrderStatusReport,
    ) -> OrderStatusReport | None:
        venue_order_id = command.venue_order_id or self._client_to_venue_order.get(
            command.client_order_id.value,
        )
        if venue_order_id is None:
            return None
        contract_id = self._coerce_contract_id(venue_order_id)
        if contract_id is None:
            return None
        try:
            resp = await self._ws_client.send(
                {"proposal_open_contract": 1, "contract_id": contract_id},
                timeout=10.0,
            )
        except Exception as e:
            self._log.error(f"proposal_open_contract failed: {e}")
            return None
        contract = resp.get("proposal_open_contract") or {}
        if not contract:
            return None
        return self._build_order_status_report(contract)

    async def generate_order_status_reports(
        self,
        command: GenerateOrderStatusReports,
    ) -> list[OrderStatusReport]:
        resp = await self._ws_client.send({"portfolio": 1}, timeout=10.0)
        contracts = (resp.get("portfolio") or {}).get("contracts", [])
        return [self._build_order_status_report(c) for c in contracts if c]

    async def generate_fill_reports(
        self,
        command: GenerateFillReports,
    ) -> list[FillReport]:
        req: dict[str, Any] = {"profit_table": 1, "description": 1, "limit": 100}
        if command.start is not None:
            req["date_from"] = int(command.start.timestamp())
        if command.end is not None:
            req["date_to"] = int(command.end.timestamp())
        resp = await self._ws_client.send(req, timeout=15.0)
        if resp.get("error"):
            self._log.error(f"profit_table error: {resp['error']}")
            return []
        transactions = (resp.get("profit_table") or {}).get("transactions", [])
        return [r for r in (self._build_fill_report(t) for t in transactions) if r]

    async def generate_position_status_reports(
        self,
        command: GeneratePositionStatusReports,
    ) -> list[PositionStatusReport]:
        resp = await self._ws_client.send({"portfolio": 1}, timeout=10.0)
        contracts = (resp.get("portfolio") or {}).get("contracts", [])
        return [r for r in (self._build_position_report(c) for c in contracts) if r]

    def _build_order_status_report(self, contract: dict[str, Any]) -> OrderStatusReport:
        contract_id = contract.get("contract_id")
        symbol = contract.get("symbol") or contract.get("underlying") or ""
        instrument_id = deriv_instrument_id(symbol)
        instrument = self._cache.instrument(instrument_id)
        price_prec = instrument.price_precision if instrument else 2
        size_prec = instrument.size_precision if instrument else 2
        buy_price = float(contract.get("buy_price") or 0)
        side = self._order_side_for_contract_type(contract.get("contract_type", ""))
        venue_order_id = VenueOrderId(str(contract_id))
        ts = self._clock.timestamp_ns()
        return OrderStatusReport(
            account_id=self.account_id,
            instrument_id=instrument_id,
            client_order_id=self._venue_to_client_order.get(venue_order_id),  # type: ignore[arg-type]
            venue_order_id=venue_order_id,
            order_side=side,
            order_type=OrderType.MARKET,
            time_in_force=TimeInForce.GTC,
            order_status=OrderStatus.FILLED,
            price=Price(buy_price, price_prec),
            quantity=Quantity(buy_price, size_prec),
            filled_qty=Quantity(buy_price, size_prec),
            report_id=UUID4(),
            ts_accepted=ts,
            ts_last=ts,
            ts_init=ts,
        )

    def _build_fill_report(self, txn: dict[str, Any]) -> FillReport | None:
        try:
            contract_id = str(txn.get("contract_id") or "")
            shortcode = txn.get("shortcode") or ""
            symbol = txn.get("symbol") or (shortcode.split("_", 1)[0] if shortcode else "")
            if not symbol:
                return None
            instrument_id = deriv_instrument_id(symbol)
            instrument = self._cache.instrument(instrument_id)
            price_prec = instrument.price_precision if instrument else 2
            size_prec = instrument.size_precision if instrument else 2
            buy_price = float(txn.get("buy_price") or 0)
            sell_price = float(txn.get("sell_price") or 0)
            sell_time = int(txn.get("sell_time") or 0)
            ts = sell_time * 1_000_000_000 if sell_time else self._clock.timestamp_ns()
            return FillReport(
                account_id=self.account_id,
                instrument_id=instrument_id,
                venue_order_id=VenueOrderId(contract_id),
                trade_id=TradeId(contract_id),
                client_order_id=self._venue_to_client_order.get(VenueOrderId(contract_id)),
                order_side=OrderSide.BUY,
                last_qty=Quantity(buy_price, size_prec),
                last_px=Price(sell_price if sell_price > 0 else buy_price, price_prec),
                commission=Money(Decimal(0), self._currency),
                liquidity_side=None,
                report_id=UUID4(),
                ts_event=ts,
                ts_init=self._clock.timestamp_ns(),
            )
        except Exception as e:
            self._log.warning(f"Could not parse Deriv fill: {e}")
            return None

    def _build_position_report(self, contract: dict[str, Any]) -> PositionStatusReport | None:
        try:
            contract_id = contract.get("contract_id")
            symbol = contract.get("symbol") or ""
            if contract_id is None or not symbol:
                return None
            buy_price = float(contract.get("buy_price") or 0)
            if buy_price == 0:
                return None
            instrument_id = deriv_instrument_id(symbol)
            instrument = self._cache.instrument(instrument_id)
            size_prec = instrument.size_precision if instrument else 2
            side = self._order_side_for_contract_type(contract.get("contract_type", ""))
            pos_side = PositionSide.LONG if side == OrderSide.BUY else PositionSide.SHORT
            ts = self._clock.timestamp_ns()
            return PositionStatusReport(
                account_id=self.account_id,
                instrument_id=instrument_id,
                position_side=pos_side,
                quantity=Quantity(buy_price, size_prec),
                report_id=UUID4(),
                ts_last=ts,
                ts_init=ts,
            )
        except Exception as e:
            self._log.warning(f"Could not parse Deriv position: {e}")
            return None

    @staticmethod
    def _order_side_for_contract_type(raw: str) -> OrderSide:
        try:
            ct = DerivContractType(raw)
        except ValueError:
            return OrderSide.BUY
        return OrderSide.BUY if ct in DERIV_LONG_CONTRACT_TYPES else OrderSide.SELL

    # -- WebSocket dispatch ----------------------------------------------

    def _handle_ws_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("msg_type")
        try:
            if msg_type == "proposal_open_contract":
                self._on_contract_update(msg.get("proposal_open_contract") or {})
            elif msg_type == "transaction":
                self._on_transaction(msg.get("transaction") or {})
        except Exception as e:
            self._log.exception(f"Error handling Deriv {msg_type}: {msg}", e)

    def _on_contract_update(self, contract: dict[str, Any]) -> None:
        contract_id = contract.get("contract_id")
        if contract_id is None:
            return
        cid = int(contract_id)
        self._open_contracts[cid] = contract
        self._publish_mark_price(cid, contract)

    def _publish_mark_price(self, contract_id: int, contract: dict[str, Any]) -> None:
        """
        Project a Deriv ``proposal_open_contract`` frame onto the
        synthesized instrument's price space and publish a QuoteTick on
        ``data.quotes.{instrument_id}`` so Nautilus's PnL engine can value
        the position. Routing:

          * BinaryOption  → mark = bid_price / payout, clamped to [0, 1]
          * Cfd           → mark = bid_price (absolute dollars)

        Skipped silently when synthesis is off, the contract has no
        synth, or the frame doesn't carry a bid_price.
        """
        synth_id_str = self._contract_instrument_id.get(contract_id)
        if synth_id_str is None:
            return
        from nautilus_trader.model.identifiers import InstrumentId

        instrument_id = InstrumentId.from_str(synth_id_str)
        instrument = self._cache.instrument(instrument_id)
        if instrument is None:
            return

        bid_dollars = contract.get("bid_price")
        if bid_dollars is None:
            return

        ct_str = (instrument.info or {}).get("contract_type", "")
        if is_binary_contract_type(ct_str):
            payout_dollars = (instrument.info or {}).get("payout") or contract.get("payout")
            if not payout_dollars:
                return
            try:
                mark = max(0.0, min(1.0, float(bid_dollars) / float(payout_dollars)))
            except (TypeError, ValueError, ZeroDivisionError):
                return
        else:
            # Continuous-PnL contracts price in absolute dollars — the Cfd's
            # price space matches.
            try:
                mark = float(bid_dollars)
            except (TypeError, ValueError):
                return

        # Publish via msgbus — execution clients don't expose ``_handle_data``
        # (that's the data-client side), but every component shares the
        # bus and the PnL engine subscribes to the standard quotes topic.
        from nautilus_trader.model.data import QuoteTick

        try:
            px = instrument.make_price(mark)
            qty = instrument.make_qty(1)
            tick = QuoteTick(
                instrument_id=instrument_id,
                bid_price=px,
                ask_price=px,
                bid_size=qty,
                ask_size=qty,
                ts_event=self._clock.timestamp_ns(),
                ts_init=self._clock.timestamp_ns(),
            )
            self._msgbus.publish(
                f"data.quotes.{instrument_id}",
                tick,
            )
        except Exception as e:
            self._log.debug(f"mark-price publish failed for {contract_id}: {e}")

    def _on_transaction(self, txn: dict[str, Any]) -> None:
        if txn.get("action") != "sell":
            return
        contract_id = txn.get("contract_id")
        if contract_id is None:
            return
        cid = int(contract_id)

        # Auto-close the synth position BEFORE clearing the map — the close
        # helper looks up the instrument via _contract_instrument_id.
        synth_id_str = self._contract_instrument_id.get(cid)
        if synth_id_str and self._config.emit_per_contract_instruments:
            try:
                self._auto_close_synth(cid, synth_id_str, txn)
            except Exception as e:
                self._log.warning(f"auto-close failed for contract {cid}: {e}")

        self._open_contracts.pop(cid, None)
        # Drop the contract → instrument mapping so we don't keep publishing
        # mark prices on a settled contract. The BinaryOption stays in the
        # cache so historical PnL queries can still resolve the id.
        self._contract_instrument_id.pop(cid, None)

    def _auto_close_synth(
        self,
        contract_id: int,
        synth_id_str: str,
        txn: dict[str, Any],
    ) -> None:
        """
        Emit a synthetic SELL fill against the synthesized per-contract
        instrument so the Nautilus netting OMS closes the position.

        For binary contracts the closing price is normalized into the
        BinaryOption's 0-1 space (``sell_dollars / payout``). For
        continuous-PnL contracts the closing price is just ``sell_dollars``
        in the Cfd's price space.

        Without this, every per-contract position would linger "open" in
        the cache forever, making ``positions_open()`` reports unusable.
        """
        from nautilus_trader.common.factories import OrderFactory
        from nautilus_trader.model.identifiers import InstrumentId

        instrument_id = InstrumentId.from_str(synth_id_str)
        instrument = self._cache.instrument(instrument_id)
        if instrument is None:
            return

        # Locate the open position for this synth instrument.
        positions = [p for p in self._cache.positions_open() if p.instrument_id == instrument_id]
        if not positions:
            return
        position = positions[0]

        sell_dollars = float(txn.get("amount") or 0)
        info = instrument.info or {}
        ct_str = info.get("contract_type", "")
        payout = float(info.get("payout") or 0)

        if is_binary_contract_type(ct_str) and payout > 0:
            # BinaryOption price space is normalized [0, 1].
            close_px_value = max(0.0, min(1.0, sell_dollars / payout))
        else:
            # Cfd / fallback — price space is absolute dollars.
            close_px_value = sell_dollars

        # Mint a synthetic MARKET SELL order via OrderFactory and run it
        # through the standard order-lifecycle events.
        factory = OrderFactory(
            trader_id=self.trader_id,
            strategy_id=position.strategy_id,
            clock=self._clock,
        )
        auto_cid = ClientOrderId(f"AUTO-CLOSE-{contract_id}")
        auto_vid = VenueOrderId(f"AUTO-CLOSE-{contract_id}")

        order = factory.market(
            instrument_id=instrument_id,
            order_side=OrderSide.SELL,
            quantity=position.quantity,
            time_in_force=TimeInForce.IOC,
            reduce_only=True,
            client_order_id=auto_cid,
        )
        self._cache.add_order(order, position_id=position.id)

        ts = self._clock.timestamp_ns()
        self.generate_order_submitted(
            strategy_id=position.strategy_id,
            instrument_id=instrument_id,
            client_order_id=auto_cid,
            ts_event=ts,
        )
        self.generate_order_accepted(
            strategy_id=position.strategy_id,
            instrument_id=instrument_id,
            client_order_id=auto_cid,
            venue_order_id=auto_vid,
            ts_event=ts,
        )
        self.generate_order_filled(
            strategy_id=position.strategy_id,
            instrument_id=instrument_id,
            client_order_id=auto_cid,
            venue_order_id=auto_vid,
            venue_position_id=None,
            trade_id=TradeId(f"close-{contract_id}"),
            order_side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            last_qty=position.quantity,
            last_px=instrument.make_price(close_px_value),
            quote_currency=self._currency,
            commission=Money(Decimal(0), self._currency),
            liquidity_side=None,
            ts_event=ts,
        )
