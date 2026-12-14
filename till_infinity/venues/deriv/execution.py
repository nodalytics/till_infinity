"""Deriv execution: a bought contract is a filled order, and its settlement closes the position.

Orders go on a contract instrument (`contracts.py`) as a market BUY in quote
quantity, the stake. The venue answers with a contract, which becomes a fill of
payout units (or stake units) at `buy_price / units`, so the risk engine and the
portfolio both see the stake. Settlement, early sale or expiry, is a SELL fill
of the same units at `sold_for / units`, so a position's P&L is `sold - bought`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.enums import LogColor
from nautilus_trader.common.factories import OrderFactory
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
    SubmitOrderList,
)
from nautilus_trader.execution.reports import FillReport, OrderStatusReport, PositionStatusReport
from nautilus_trader.live.execution_client import LiveExecutionClient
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
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    ClientOrderId,
    InstrumentId,
    PositionId,
    StrategyId,
    TradeId,
    VenueOrderId,
)
from nautilus_trader.model.objects import AccountBalance, Currency, Money, Price, Quantity

from till_infinity.venues.deriv.common.errors import (
    DerivNoReplyError,
    DerivNotSentError,
    DerivRequestError,
)
from till_infinity.venues.deriv.common.symbol import frame_symbol
from till_infinity.venues.deriv.config import DerivExecClientConfig
from till_infinity.venues.deriv.contracts import (
    PRICE_PRECISION,
    SIZE_PRECISION,
    ContractSpec,
    close_price,
    spec_of,
    units_and_price,
)
from till_infinity.venues.deriv.parsing.trading_times import Hours, market_hours
from till_infinity.venues.deriv.providers import DerivInstrumentProvider
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

#: How far before the send a recovered buy may be stamped, for clock skew.
RECOVERY_SKEW_SECS = 5
LIMIT_ORDER_TYPES = frozenset({"MULTUP", "MULTDOWN", "ACCU"})
CANCELLATION_TYPES = frozenset({"MULTUP", "MULTDOWN"})


def buy_trade_id(contract_id: int) -> TradeId:
    return TradeId(f"{contract_id}-B")


def sell_trade_id(contract_id: int) -> TradeId:
    return TradeId(f"{contract_id}-S")


def position_id(contract_id: int) -> PositionId:
    return PositionId(f"DERIV-{contract_id}")


def _number(value: Any) -> float:
    """Deriv sends money as numbers on some endpoints and strings on others."""
    return float(value) if value not in (None, "") else 0.0


@dataclass
class OpenContract:
    contract_id: int
    instrument_id: InstrumentId
    spec: ContractSpec
    units: float
    strategy_id: StrategyId
    handle: str | None = None
    stake: float = 0.0
    #: The bracket's legs held by the venue as `limit_order`: "stop_loss", "take_profit".
    legs: dict[str, Any] = field(default_factory=dict)
    #: Each leg's price in stake units, which `contract_update` must resend whole.
    leg_prices: dict[str, float] = field(default_factory=dict)
    #: Loop time of the last change, the buy included: Deriv takes one a second.
    changed_at: float = 0.0
    changing: asyncio.Lock = field(default_factory=asyncio.Lock)


UPDATE_SPACING_SECS = 1.0
#: The message bus topic a closed contract is published on, with why it closed.
CLOSED_TOPIC = "deriv.closed"
#: The topic each update of a held contract is published on: its sell-back price,
#: barrier, expiry and the spot Deriv valued it at.
CONTRACT_TOPIC = "deriv.contract"
_CENT = 0.005


def close_reason(spec: ContractSpec, stake: float, sold_for: float, limits: dict) -> str:
    """Why the venue closed a contract, from its proceeds: Deriv's `status` is null once sold.
    A multiplier never expires, so one closed short of both legs was sold outside this node.

    `limits` holds each leg's money amount. A stop or target only slips past its own level,
    so a loss of at least the stop is the stop and a gain of at least the target the target.
    """
    profit = sold_for - stake
    if spec.contract_type in CANCELLATION_TYPES and sold_for <= _CENT:
        return "stop_out"
    if "stop_loss" in limits and profit <= -abs(limits["stop_loss"]) + _CENT:
        return "stop_loss"
    if "take_profit" in limits and profit >= abs(limits["take_profit"]) - _CENT:
        return "take_profit"
    if not spec.fixed_payout and sold_for <= _CENT:
        return "knocked_out"
    if spec.contract_type in CANCELLATION_TYPES:
        return "sold_elsewhere"
    return "expired"


def _venue_limits(state: dict[str, Any] | None) -> dict[str, float]:
    """The money amount of each leg the venue held, from an open-contract record."""
    held = (state or {}).get("limit_order") or {}
    return {
        leg: _number(held[leg]["order_amount"])
        for leg in ("stop_loss", "take_profit")
        if isinstance(held.get(leg), dict) and held[leg].get("order_amount") is not None
    }


def limit_amount(leg: str, price: float, stake: float) -> float:
    """A leg's price in stake units as the money `limit_order` takes: 0.8 is a 20% loss."""
    return round((1.0 - price if leg == "stop_loss" else price - 1.0) * stake, 2)


def leg_suffix(leg: str) -> str:
    return "SL" if leg == "stop_loss" else "TP"


def _leg_price(leg: str, child: Any) -> float:
    return float(child.trigger_price if leg == "stop_loss" else child.price)


def _leg_range_problem(leg: str, price: float) -> str | None:
    """A stop sits between 0 and the entry's 1; a target above it."""
    if leg == "stop_loss" and not 0.0 < price < 1.0:
        return f"a stop_loss is a price in stake units between 0 and 1, not {price}"
    if leg == "take_profit" and price <= 1.0:
        return f"a take_profit is a price in stake units above 1, not {price}"
    return None


def _bracket_problem(
    entry: Any, children: list[Any], spec: ContractSpec | None, params: dict
) -> str | None:
    """Why an order list is not a bracket this venue can hold, or None."""
    if entry is None or spec is None:
        return "a bracket's entry must be on a Deriv contract instrument"
    if spec.contract_type not in LIMIT_ORDER_TYPES:
        return f"Deriv holds a stop loss and take profit only on {sorted(LIMIT_ORDER_TYPES)}"
    if (
        entry.side != OrderSide.BUY
        or entry.order_type != OrderType.MARKET
        or not entry.is_quote_quantity
    ):
        return "a bracket's entry is a market BUY with quote_quantity=True"
    if "cancellation" in params:
        return "a bracket cannot take deal cancellation; limits inside its window are undocumented"
    kinds = [c.order_type for c in children]
    if (
        not children
        or len(set(kinds)) != len(kinds)
        or not set(kinds) <= {OrderType.STOP_MARKET, OrderType.LIMIT}
    ):
        return "a bracket's legs are at most one STOP_MARKET stop and one LIMIT target"
    for child in children:
        if child.side != OrderSide.SELL or child.instrument_id != entry.instrument_id:
            return "a bracket's legs SELL the entry's contract"
        leg = "stop_loss" if child.order_type == OrderType.STOP_MARKET else "take_profit"
        problem = _leg_range_problem(leg, _leg_price(leg, child))
        if problem:
            return problem
    return None


class DerivExecutionClient(LiveExecutionClient):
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
            client_id=ClientId(name or config.venue.value),
            venue=config.venue,
            oms_type=OmsType.HEDGING,
            account_type=AccountType.CASH,
            base_currency=currency,
            instrument_provider=instrument_provider,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
        )
        self._config = config
        self._currency = currency
        self._timeout = config.request_timeout_secs
        self._ws_client = ws_client
        self._ws_client.set_handler(self._handle_ws_message)
        self._ws_client.set_reconnect_handler(self._on_reconnect)
        self._set_account_id(AccountId(f"{config.venue.value}-001"))
        self._contracts: dict[int, OpenContract] = {}
        self._settled: set[int] = set()
        self._clock_offset = 0
        self._hours: dict[date, dict[str, Hours]] = {}
        # Live engine events are queued, so an order's own fields lag the events
        # sent for it; which closing orders were accepted is kept here instead.
        self._selling: dict[int, Any] = {}
        self._accepted: set[ClientOrderId] = set()
        self._log.info(f"demo={config.demo} dry_run={config.dry_run}", LogColor.BLUE)

    # -- Lifecycle ---------------------------------------------------------

    async def _connect(self) -> None:
        if self._config.dry_run:
            self._generate_balance(Decimal(10_000))
            return
        await self._ws_client.connect()
        await self._instrument_provider.initialize()
        try:
            self._clock_offset = await self._ws_client.server_time() - self._now_secs(raw=True)
        except Exception as e:
            self._log.warning(f"Cannot read Deriv's clock ({e}); assuming it agrees with ours")
        if abs(self._clock_offset) > 2:
            self._log.warning(f"Deriv's clock is {self._clock_offset:+d}s from ours")
        await self._ws_client.subscribe({"balance": 1})
        await self._ws_client.subscribe({"transaction": 1})
        if self._config.reconcile_on_connect:
            await self._track_open_contracts()

    async def _disconnect(self) -> None:
        if not self._config.dry_run:
            await self._ws_client.disconnect()

    async def _on_reconnect(self) -> None:
        """Contracts may have settled while the socket was down: look each one up."""
        for contract_id in list(self._contracts):
            await self._settle_from_venue(contract_id)
        await self._track_open_contracts()

    async def _track_open_contracts(self) -> None:
        resp = await self._ws_client.send({"portfolio": 1}, timeout=self._timeout)
        if resp.get("error"):
            self._log.error(f"portfolio refused: {resp['error']}")
            return
        for contract in (resp.get("portfolio") or {}).get("contracts", []):
            contract_id = int(contract["contract_id"])
            if contract_id in self._contracts or contract_id in self._settled:
                continue
            client_order_id = self._cache.client_order_id(VenueOrderId(str(contract_id)))
            order = self._cache.order(client_order_id) if client_order_id else None
            if order is None:
                self._log.warning(f"Deriv contract {contract_id} was not placed by this node")
                continue
            instrument = self._cache.instrument(order.instrument_id)
            spec = spec_of(instrument)
            if spec is None:
                continue
            units, _ = units_and_price(
                spec, _number(contract.get("buy_price")), _number(contract.get("payout"))
            )
            tracked = OpenContract(
                contract_id,
                order.instrument_id,
                spec,
                units,
                order.strategy_id,
                stake=float(order.init_event.quantity),
            )
            for leg in ("stop_loss", "take_profit"):
                leg_id = self._cache.client_order_id(
                    VenueOrderId(f"{contract_id}-{leg_suffix(leg)}")
                )
                child = self._cache.order(leg_id) if leg_id else None
                if child is not None and child.is_open:
                    tracked.legs[leg] = child
                    tracked.leg_prices[leg] = _leg_price(leg, child)
            await self._track(tracked)

    async def _track(self, contract: OpenContract) -> None:
        self._contracts[contract.contract_id] = contract
        try:
            contract.handle = await self._ws_client.subscribe(
                {"proposal_open_contract": 1, "contract_id": contract.contract_id},
                timeout=self._timeout,
            )
        except Exception as e:
            self._log.warning(f"Cannot follow contract {contract.contract_id}: {e}")

    # -- Account -----------------------------------------------------------

    def _generate_balance(self, amount: Decimal, currency: Currency | None = None) -> None:
        total = Money(amount, currency or self._currency)
        self.generate_account_state(
            balances=[AccountBalance(total=total, locked=Money(0, total.currency), free=total)],
            margins=[],
            reported=True,
            ts_event=self._clock.timestamp_ns(),
        )

    async def _query_account(self, command: QueryAccount) -> None:
        resp = await self._ws_client.send({"balance": 1}, timeout=self._timeout)
        self._on_balance(resp.get("balance") or {})

    def _on_balance(self, balance: dict[str, Any]) -> None:
        if "balance" not in balance:
            return
        currency = Currency.from_str(balance.get("currency") or self._config.currency)
        self._generate_balance(Decimal(str(balance["balance"])), currency)

    # -- Submit ------------------------------------------------------------

    async def _submit_order(self, command: SubmitOrder) -> None:
        order = command.order
        instrument = self._cache.instrument(order.instrument_id)
        spec = spec_of(instrument)
        if spec is None:
            self._deny(
                order, "order a Deriv contract instrument, such as R_75-CALL-5m, not an underlying"
            )
            return
        if order.order_type != OrderType.MARKET:
            self._deny(order, "Deriv contracts are bought and sold at market only")
            return
        if order.side == OrderSide.SELL:
            await self._sell_contracts(order, spec, command.params or {}, command.position_id)
            return
        if not order.is_quote_quantity:
            self._deny(
                order, "buy a Deriv contract with quote_quantity=True: the quantity is the stake"
            )
            return

        await self._buy(order, spec, command.params or {})

    async def _buy(  # noqa: PLR0911 - one early return per refusal, each with its reason
        self,
        order: Any,
        spec: ContractSpec,
        params: dict[str, Any],
        legs: dict[str, Any] | None = None,
    ) -> None:
        stake = float(order.quantity)
        self.generate_order_submitted(
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            ts_event=self._clock.timestamp_ns(),
        )
        if self._config.dry_run:
            await self._dry_fill(order, spec, stake)
            return
        closed = await self._market_closed(spec.underlying)
        if closed:
            self._reject(order, closed)
            return

        body = spec.proposal(stake=stake, currency=self._config.currency)
        limit_order = {k: float(params[k]) for k in ("stop_loss", "take_profit") if k in params}
        for leg, child in (legs or {}).items():
            limit_order[leg] = limit_amount(leg, _leg_price(leg, child), stake)
        if limit_order and spec.contract_type not in LIMIT_ORDER_TYPES:
            self._reject(
                order, f"stop_loss and take_profit apply only to {sorted(LIMIT_ORDER_TYPES)}"
            )
            return
        if limit_order:
            body["limit_order"] = limit_order
        if "cancellation" in params:
            if spec.contract_type not in CANCELLATION_TYPES:
                self._reject(
                    order, f"deal cancellation applies only to {sorted(CANCELLATION_TYPES)}"
                )
                return
            body["cancellation"] = params["cancellation"]
        try:
            resp = await self._ws_client.send(body, timeout=self._timeout)
        except (DerivNotSentError, DerivNoReplyError) as e:
            self._reject(order, f"no proposal: {e}")
            return
        if resp.get("error"):
            self._reject(order, f"proposal refused: {resp['error'].get('message', resp['error'])}")
            return
        proposal = resp.get("proposal") or {}
        ask, payout = _number(proposal.get("ask_price")), _number(proposal.get("payout"))
        max_price = params.get("max_price")
        if (
            max_price is not None
            and spec.fixed_payout
            and payout > 0
            and ask / payout > float(max_price)
        ):
            self._reject(
                order, f"quote {ask / payout:.4f} is above max_price {float(max_price):.4f}"
            )
            return

        sent_at = self._now_secs()
        try:
            resp = await self._ws_client.send(
                {"buy": proposal["id"], "price": ask}, timeout=self._timeout
            )
        except DerivNotSentError as e:
            self._reject(order, f"buy not sent: {e}")
            return
        except DerivNoReplyError:
            self._log.error(f"No reply to the buy for {order.client_order_id}; looking it up")
            await self._recover_buy(order, spec, stake, sent_at, legs)
            return
        if resp.get("error"):
            self._reject(order, f"buy refused: {resp['error'].get('message', resp['error'])}")
            return
        buy = resp.get("buy") or {}
        await self._on_bought(
            order,
            spec,
            int(buy["contract_id"]),
            _number(buy["buy_price"]),
            _number(buy.get("payout")),
            legs,
        )

    async def _recover_buy(
        self,
        order: Any,
        spec: ContractSpec,
        stake: float,
        sent_at: int,
        legs: dict[str, Any] | None,
    ) -> None:
        """Deriv's documented recovery: a committed buy is in `statement` at once."""
        try:
            resp = await self._ws_client.send(
                {
                    "statement": 1,
                    "action_type": "buy",
                    "description": 1,
                    "date_from": sent_at - RECOVERY_SKEW_SECS,
                    "limit": 50,
                },
                timeout=self._timeout,
            )
        except (DerivNotSentError, DerivNoReplyError) as e:
            self._log.error(
                f"Cannot look up the buy for {order.client_order_id} ({e}); left SUBMITTED"
            )
            return
        if resp.get("error"):
            self._log.error(
                f"statement refused ({resp['error']}); {order.client_order_id} left SUBMITTED"
            )
            return
        prefix = f"{spec.contract_type}_{spec.underlying}_"
        for row in (resp.get("statement") or {}).get("transactions", []):
            contract_id = row.get("contract_id")
            if (
                contract_id is None
                or int(contract_id) in self._contracts
                or int(contract_id) in self._settled
            ):
                continue
            if not str(row.get("shortcode", "")).startswith(prefix):
                continue
            if abs(abs(_number(row.get("amount"))) - stake) > 0.005:
                continue
            if self._cache.client_order_id(VenueOrderId(str(contract_id))) is not None:
                continue
            contract = await self._contract_state(int(contract_id))
            if contract is None:
                self._log.error(f"Found contract {contract_id} but cannot read it; left SUBMITTED")
                return
            await self._on_bought(
                order,
                spec,
                int(contract_id),
                _number(contract.get("buy_price")),
                _number(contract.get("payout")),
                legs,
            )
            return
        self._reject(order, "buy unanswered and absent from the statement: not placed")

    async def _on_bought(
        self,
        order: Any,
        spec: ContractSpec,
        contract_id: int,
        buy_price: float,
        payout: float,
        legs: dict[str, Any] | None = None,
    ) -> None:
        units, price = units_and_price(spec, buy_price, payout)
        venue_order_id = VenueOrderId(str(contract_id))
        ts = self._clock.timestamp_ns()
        self._accepted.add(order.client_order_id)
        self.generate_order_accepted(
            order.strategy_id, order.instrument_id, order.client_order_id, venue_order_id, ts
        )
        quantity = Quantity(units, SIZE_PRECISION)
        self.generate_order_updated(
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=venue_order_id,
            quantity=quantity,
            price=None,
            trigger_price=None,
            ts_event=ts,
            is_quote_quantity=False,
        )
        self.generate_order_filled(
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=venue_order_id,
            venue_position_id=position_id(contract_id),
            trade_id=buy_trade_id(contract_id),
            order_side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            last_qty=quantity,
            last_px=Price(price, PRICE_PRECISION),
            quote_currency=self._currency,
            commission=Money(0, self._currency),
            liquidity_side=LiquiditySide.TAKER,
            ts_event=ts,
        )
        self._log.info(
            f"Bought {spec} contract {contract_id}: {buy_price} for {units} units", LogColor.GREEN
        )
        contract = OpenContract(
            contract_id,
            order.instrument_id,
            spec,
            units,
            order.strategy_id,
            stake=float(order.quantity) if order.is_quote_quantity else buy_price,
            changed_at=asyncio.get_running_loop().time(),
        )
        for leg, child in (legs or {}).items():
            self._rest_leg(contract, leg, child, ts)
        if not self._config.dry_run:
            await self._track(contract)

    async def _dry_fill(self, order: Any, spec: ContractSpec, stake: float) -> None:
        """A simulated buy at the contract's last quote. Dry-run contracts never settle."""
        quote = self._cache.quote_tick(order.instrument_id)
        if spec.fixed_payout and quote is None:
            self._reject(order, "dry run needs a quote for the contract to price it")
            return
        price = float(quote.ask_price) if spec.fixed_payout else 1.0
        await self._on_bought(order, spec, -len(self._accepted) - 1, stake, stake / price)

    # -- Brackets: the venue holds stop_loss and take_profit as `limit_order` --

    async def _submit_order_list(self, command: SubmitOrderList) -> None:
        orders = list(command.order_list.orders)
        entry = next((o for o in orders if o.parent_order_id is None), None)
        children = [o for o in orders if o is not entry]
        spec = spec_of(self._cache.instrument(entry.instrument_id)) if entry else None
        problem = _bracket_problem(entry, children, spec, command.params or {})
        if problem:
            for order in orders:
                self._deny(order, problem)
            return
        legs = {
            ("stop_loss" if c.order_type == OrderType.STOP_MARKET else "take_profit"): c
            for c in children
        }
        ts = self._clock.timestamp_ns()
        for child in children:
            self.generate_order_submitted(
                child.strategy_id, child.instrument_id, child.client_order_id, ts
            )
        await self._buy(entry, spec, command.params or {}, legs=legs)
        if not any(
            c.legs for c in self._contracts.values() if c.instrument_id == entry.instrument_id
        ):
            for child in children:
                if child.client_order_id not in self._accepted:
                    self._reject(child, "its entry was not filled")

    def _rest_leg(self, contract: OpenContract, leg: str, child: Any, ts: int) -> None:
        venue_order_id = VenueOrderId(f"{contract.contract_id}-{leg_suffix(leg)}")
        contract.legs[leg] = child
        contract.leg_prices[leg] = _leg_price(leg, child)
        self._accepted.add(child.client_order_id)
        self.generate_order_accepted(
            child.strategy_id, child.instrument_id, child.client_order_id, venue_order_id, ts
        )
        self.generate_order_updated(
            strategy_id=child.strategy_id,
            instrument_id=child.instrument_id,
            client_order_id=child.client_order_id,
            venue_order_id=venue_order_id,
            quantity=Quantity(contract.units, SIZE_PRECISION),
            price=child.price if leg == "take_profit" else None,
            trigger_price=child.trigger_price if leg == "stop_loss" else None,
            ts_event=ts,
            is_quote_quantity=False,
        )

    def _leg_of(self, client_order_id: ClientOrderId) -> tuple[OpenContract, str] | None:
        for contract in self._contracts.values():
            for leg, child in contract.legs.items():
                if child.client_order_id == client_order_id:
                    return contract, leg
        return None

    async def _update_limits(
        self, contract: OpenContract, leg: str, price: float | None
    ) -> str | None:
        """Set one leg (None clears it) and resend both, since the docs do not say an absent
        one is kept. Spaced a second from the last change; None on success."""
        async with contract.changing:
            prices = {k: v for k, v in contract.leg_prices.items() if k != leg}
            if price is not None:
                prices[leg] = price
            request = {
                "contract_update": 1,
                "contract_id": contract.contract_id,
                "limit_order": {
                    k: (limit_amount(k, prices[k], contract.stake) if k in prices else None)
                    for k in ("stop_loss", "take_profit")
                },
            }
            loop = asyncio.get_running_loop()
            for attempt in range(2):
                due = contract.changed_at + UPDATE_SPACING_SECS
                await asyncio.sleep(max(0.0, due - loop.time()))
                try:
                    await self._ws_client.call(request, timeout=self._timeout)
                except DerivRequestError as e:
                    contract.changed_at = loop.time()
                    if e.code == "ContractUpdateTooFrequent" and attempt == 0:
                        continue
                    return str(e)
                except (DerivNotSentError, DerivNoReplyError) as e:
                    return str(e)
                contract.changed_at = loop.time()
                contract.leg_prices = prices
                return None
        return None

    async def limit_history(self, contract_id: int, limit: int = 500) -> list[dict[str, Any]]:
        """Every change to a contract's stop loss and take profit, from the venue."""
        return (
            await self._ws_client.call(
                {"contract_update_history": 1, "contract_id": contract_id, "limit": limit},
                timeout=self._timeout,
            )
            or []
        )

    # -- Market hours ------------------------------------------------------

    def _now_secs(self, *, raw: bool = False) -> int:
        local = int(self._clock.timestamp_ns() // 1_000_000_000)
        return local if raw else local + self._clock_offset

    async def _market_closed(self, underlying: str) -> str | None:
        """Why `underlying` cannot be bought now, or None. An unreadable calendar does not block."""
        if not self._config.check_trading_times:
            return None
        now = datetime.fromtimestamp(self._now_secs(), tz=UTC)
        today = now.date()
        if today not in self._hours:
            try:
                times = await self._ws_client.call(
                    {"trading_times": today.isoformat()}, timeout=self._timeout
                )
            except Exception as e:
                self._log.warning(f"Cannot read trading times ({e}); not gating on them")
                return None
            self._hours = {today: market_hours(times or {})}
        hours = self._hours[today].get(underlying)
        if hours is None or hours.open_at(now):
            return None
        return f"{underlying} is closed at {now:%a %H:%M:%S} UTC"

    # -- Selling and settlement -------------------------------------------

    async def _sell_contracts(
        self,
        order: Any,
        spec: ContractSpec,
        params: dict[str, Any],
        position: PositionId | None = None,
    ) -> None:
        """A SELL closes this strategy's open contracts here, oldest first, up to its quantity;
        with a `position_id`, only that contract. `params={"cancel": True}` uses deal
        cancellation instead, inside its window."""
        cancel = bool(params.get("cancel"))
        if cancel and spec.contract_type not in CANCELLATION_TYPES:
            self._deny(order, f"deal cancellation applies only to {sorted(CANCELLATION_TYPES)}")
            return
        mine = sorted(
            (
                c
                for c in self._contracts.values()
                if c.instrument_id == order.instrument_id
                and c.strategy_id == order.strategy_id
                and (position is None or position_id(c.contract_id) == position)
            ),
            key=lambda c: c.contract_id,
        )
        wanted = float(order.quantity)
        chosen, covered = [], 0.0
        for contract in mine:
            if covered + contract.units > wanted + 1e-9:
                break
            chosen.append(contract)
            covered += contract.units
        if not chosen:
            self._deny(order, f"no open contract of {spec} fits a sale of {wanted} units")
            return
        self.generate_order_submitted(
            order.strategy_id,
            order.instrument_id,
            order.client_order_id,
            self._clock.timestamp_ns(),
        )
        for contract in chosen:
            self._selling[contract.contract_id] = order
        refusals = []
        for contract in chosen:
            request = (
                {"cancel": contract.contract_id}
                if cancel
                else {"sell": contract.contract_id, "price": 0}
            )
            try:
                resp = await self._ws_client.send(request, timeout=self._timeout)
            except (DerivNotSentError, DerivNoReplyError) as e:
                self._log.error(
                    f"Sale of contract {contract.contract_id} unconfirmed ({e}); "
                    "settlement will close it"
                )
                continue
            if resp.get("error"):
                self._selling.pop(contract.contract_id, None)
                error = resp["error"]
                refusals.append(f"{contract.contract_id}: {error.get('message', error)}")
                continue
            sold = resp.get("cancel" if cancel else "sell") or {}
            self._settle(
                contract.contract_id,
                _number(sold.get("sold_for")),
                reason="cancelled" if cancel else "sold",
            )
        if len(refusals) == len(chosen):
            # Deriv refuses a sale before the contract's entry tick, about a second in.
            self._reject(order, f"sale refused: {'; '.join(refusals)}")
        elif refusals:
            self._log.error(f"{order.client_order_id} partly sold; refused {'; '.join(refusals)}")

    def _settle(
        self,
        contract_id: int,
        sold_for: float,
        *,
        reason: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> None:
        """Close the contract's position at `sold_for`, once, whichever message says it first.
        `reason` is ours when we sold; otherwise it is read from the proceeds."""
        contract = self._contracts.pop(contract_id, None)
        if contract is None or contract_id in self._settled:
            return
        self._settled.add(contract_id)
        if reason is None and contract_id in self._selling:
            reason = "sold"
        if reason is None:
            limits = _venue_limits(state) or {
                leg: limit_amount(leg, price, contract.stake)
                for leg, price in contract.leg_prices.items()
            }
            reason = close_reason(contract.spec, contract.stake, sold_for, limits)
        if contract.handle:
            self.create_task(self._ws_client.forget(contract.handle))
        ts = self._clock.timestamp_ns()
        order = self._selling.pop(contract_id, None)
        triggered = None
        if order is None and contract.legs:
            triggered = "stop_loss" if sold_for < contract.stake else "take_profit"
            order = contract.legs.get(triggered)
        for leg, child in contract.legs.items():
            if leg != triggered or order is not child:
                self.generate_order_canceled(
                    child.strategy_id,
                    child.instrument_id,
                    child.client_order_id,
                    VenueOrderId(f"{contract_id}-{leg_suffix(leg)}"),
                    ts,
                )
        if order is None:
            order = self._settlement_order(contract, reason)
            self.generate_order_submitted(
                contract.strategy_id, contract.instrument_id, order.client_order_id, ts
            )
        venue_order_id = VenueOrderId(
            f"{contract_id}-{leg_suffix(triggered)}"
            if order in contract.legs.values()
            else f"{contract_id}-S"
        )
        if order.client_order_id not in self._accepted:
            self._accepted.add(order.client_order_id)
            self.generate_order_accepted(
                contract.strategy_id,
                contract.instrument_id,
                order.client_order_id,
                venue_order_id,
                ts,
            )
        self.generate_order_filled(
            strategy_id=contract.strategy_id,
            instrument_id=contract.instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=venue_order_id,
            venue_position_id=position_id(contract_id),
            trade_id=sell_trade_id(contract_id),
            order_side=OrderSide.SELL,
            order_type=order.order_type,
            last_qty=Quantity(contract.units, SIZE_PRECISION),
            last_px=Price(close_price(sold_for, contract.units), PRICE_PRECISION),
            quote_currency=self._currency,
            commission=Money(0, self._currency),
            liquidity_side=LiquiditySide.TAKER,
            ts_event=ts,
        )
        self._log.info(f"Contract {contract_id} closed by {reason} for {sold_for}", LogColor.BLUE)
        self._msgbus.publish(
            topic=CLOSED_TOPIC,
            msg={
                "contract_id": contract_id,
                "position_id": position_id(contract_id),
                "instrument_id": contract.instrument_id,
                "strategy_id": contract.strategy_id,
                "reason": reason,
                "stake": contract.stake,
                "sold_for": sold_for,
            },
        )

    def _settlement_order(self, contract: OpenContract, reason: str) -> Any:
        """A reduce-only SELL in the cache for the venue's own settlement to fill."""
        client_order_id = ClientOrderId(f"DERIV-SETTLE-{contract.contract_id}")
        factory = OrderFactory(
            trader_id=self.trader_id, strategy_id=contract.strategy_id, clock=self._clock
        )
        order = factory.market(
            instrument_id=contract.instrument_id,
            order_side=OrderSide.SELL,
            quantity=Quantity(contract.units, SIZE_PRECISION),
            time_in_force=TimeInForce.IOC,
            reduce_only=True,
            client_order_id=client_order_id,
            tags=[f"close:{reason}"],
        )
        self._cache.add_order(
            order, position_id=position_id(contract.contract_id), client_id=self.id
        )
        return order

    async def _contract_state(self, contract_id: int) -> dict[str, Any] | None:
        try:
            resp = await self._ws_client.send(
                {"proposal_open_contract": 1, "contract_id": contract_id},
                timeout=self._timeout,
            )
        except (DerivNotSentError, DerivNoReplyError) as e:
            self._log.warning(f"Cannot read contract {contract_id}: {e}")
            return None
        if resp.get("error"):
            self._log.warning(f"Contract {contract_id} lookup refused: {resp['error']}")
            return None
        return resp.get("proposal_open_contract") or None

    async def _settle_from_venue(self, contract_id: int) -> None:
        state = await self._contract_state(contract_id)
        if state is not None and state.get("is_sold"):
            self._settle(contract_id, _number(state.get("sell_price")), state=state)

    # -- Stream ------------------------------------------------------------

    def _handle_ws_message(self, msg: dict[str, Any]) -> None:
        if msg.get("error"):
            return
        msg_type = msg.get("msg_type")
        if msg_type == "balance":
            self._on_balance(msg.get("balance") or {})
        elif msg_type == "transaction":
            txn = msg.get("transaction") or {}
            # A sale's `amount` is not documented as its proceeds, so it only
            # triggers a lookup; the price is the contract's own `sell_price`.
            contract_id = txn.get("contract_id")
            if (
                txn.get("action") == "sell"
                and contract_id is not None
                and int(contract_id) in self._contracts
            ):
                self.create_task(self._settle_from_venue(int(contract_id)))
        elif msg_type == "proposal_open_contract":
            state = msg.get("proposal_open_contract") or {}
            if state.get("is_sold") and state.get("contract_id") is not None:
                self._settle(
                    int(state["contract_id"]), _number(state.get("sell_price")), state=state
                )
            elif state.get("contract_id") is not None:
                self._publish_contract(state)

    def _publish_contract(self, state: dict[str, Any]) -> None:
        """A held contract's live value, for a strategy deciding whether to sell it back."""
        contract = self._contracts.get(int(state["contract_id"]))
        if contract is None or state.get("bid_price") is None:
            return
        self._msgbus.publish(
            topic=CONTRACT_TOPIC,
            msg={
                "contract_id": contract.contract_id,
                "position_id": position_id(contract.contract_id),
                "instrument_id": contract.instrument_id,
                "strategy_id": contract.strategy_id,
                "units": contract.units,
                "stake": contract.stake,
                "bid": close_price(_number(state["bid_price"]), contract.units),
                "barrier": state.get("barrier"),
                "high_barrier": state.get("high_barrier"),
                "low_barrier": state.get("low_barrier"),
                "spot": _number(state.get("current_spot")),
                "spot_time": int(_number(state.get("current_spot_time"))),
                "expiry": int(_number(state.get("date_expiry"))),
                "sellable": bool(state.get("is_valid_to_sell")),
            },
        )

    # -- Commands a contract cannot take ----------------------------------

    def _deny(self, order: Any, reason: str) -> None:
        self._log.error(f"{order.client_order_id} denied: {reason}")
        self.generate_order_denied(
            order.strategy_id,
            order.instrument_id,
            order.client_order_id,
            reason,
            self._clock.timestamp_ns(),
        )

    def _reject(self, order: Any, reason: str) -> None:
        self._log.error(f"{order.client_order_id} rejected: {reason}")
        self.generate_order_rejected(
            order.strategy_id,
            order.instrument_id,
            order.client_order_id,
            reason,
            self._clock.timestamp_ns(),
        )

    async def _cancel_order(self, command: CancelOrder) -> None:
        """Only a bracket leg rests; cancelling one clears that limit on the contract."""
        found = self._leg_of(command.client_order_id)
        ts = self._clock.timestamp_ns()
        if found is None:
            self.generate_order_cancel_rejected(
                command.strategy_id,
                command.instrument_id,
                command.client_order_id,
                command.venue_order_id,
                "only a bracket leg rests at Deriv; nothing else can be cancelled",
                ts,
            )
            return
        contract, leg = found
        venue_order_id = VenueOrderId(f"{contract.contract_id}-{leg_suffix(leg)}")
        refused = await self._update_limits(contract, leg, None)
        if refused:
            self.generate_order_cancel_rejected(
                command.strategy_id,
                command.instrument_id,
                command.client_order_id,
                venue_order_id,
                refused,
                ts,
            )
            return
        contract.legs.pop(leg)
        self.generate_order_canceled(
            command.strategy_id, command.instrument_id, command.client_order_id, venue_order_id, ts
        )

    async def _cancel_all_orders(self, command: CancelAllOrders) -> None:
        self._log.debug("Deriv orders do not rest; cancel-all is a no-op")

    async def _modify_order(self, command: ModifyOrder) -> None:
        """Moving a bracket leg is `contract_update`: how a strategy trails its stop."""
        found = self._leg_of(command.client_order_id)
        ts = self._clock.timestamp_ns()
        if found is None:
            self.generate_order_modify_rejected(
                command.strategy_id,
                command.instrument_id,
                command.client_order_id,
                command.venue_order_id,
                "only a bracket leg rests at Deriv; nothing else can be modified",
                ts,
            )
            return
        contract, leg = found
        venue_order_id = VenueOrderId(f"{contract.contract_id}-{leg_suffix(leg)}")
        new = command.trigger_price if leg == "stop_loss" else command.price
        problem = None if new is None else _leg_range_problem(leg, float(new))
        if new is None or problem:
            reason = (
                problem
                or f"a {leg} is moved by its {'trigger_price' if leg == 'stop_loss' else 'price'}"
            )
            self.generate_order_modify_rejected(
                command.strategy_id,
                command.instrument_id,
                command.client_order_id,
                venue_order_id,
                reason,
                ts,
            )
            return
        refused = await self._update_limits(contract, leg, float(new))
        if refused:
            self.generate_order_modify_rejected(
                command.strategy_id,
                command.instrument_id,
                command.client_order_id,
                venue_order_id,
                refused,
                ts,
            )
            return
        self.generate_order_updated(
            strategy_id=command.strategy_id,
            instrument_id=command.instrument_id,
            client_order_id=command.client_order_id,
            venue_order_id=venue_order_id,
            quantity=Quantity(contract.units, SIZE_PRECISION),
            price=new if leg == "take_profit" else None,
            trigger_price=new if leg == "stop_loss" else None,
            ts_event=ts,
        )

    # -- Reports -----------------------------------------------------------

    def _ours(self, contract_id: int) -> Any:
        client_order_id = self._cache.client_order_id(VenueOrderId(str(contract_id)))
        return self._cache.order(client_order_id) if client_order_id else None

    def _order_report(self, order: Any, contract: dict[str, Any]) -> OrderStatusReport | None:
        spec = spec_of(self._cache.instrument(order.instrument_id))
        if spec is None:
            return None
        contract_id = int(contract["contract_id"])
        units, price = units_and_price(
            spec, _number(contract.get("buy_price")), _number(contract.get("payout"))
        )
        ts = self._clock.timestamp_ns()
        quantity = Quantity(units, SIZE_PRECISION)
        return OrderStatusReport(
            account_id=self.account_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=VenueOrderId(str(contract_id)),
            order_side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            time_in_force=TimeInForce.IOC,
            order_status=OrderStatus.FILLED,
            quantity=quantity,
            filled_qty=quantity,
            avg_px=Decimal(str(round(price, PRICE_PRECISION))),
            report_id=UUID4(),
            ts_accepted=ts,
            ts_last=ts,
            ts_init=ts,
        )

    async def generate_order_status_report(
        self, command: GenerateOrderStatusReport
    ) -> OrderStatusReport | None:
        if command.venue_order_id is None:
            return None
        try:
            contract_id = int(command.venue_order_id.value)
        except ValueError:
            return None
        order = self._ours(contract_id)
        state = await self._contract_state(contract_id)
        if order is None or state is None:
            return None
        return self._order_report(order, state)

    async def generate_order_status_reports(
        self, command: GenerateOrderStatusReports
    ) -> list[OrderStatusReport]:
        resp = await self._ws_client.send({"portfolio": 1}, timeout=self._timeout)
        reports = []
        for contract in (resp.get("portfolio") or {}).get("contracts", []):
            order = self._ours(int(contract["contract_id"]))
            report = self._order_report(order, contract) if order is not None else None
            if report is not None:
                reports.append(report)
        return reports

    async def generate_fill_reports(self, command: GenerateFillReports) -> list[FillReport]:
        req: dict[str, Any] = {"profit_table": 1, "description": 1, "limit": 500}
        # The schema types both dates as strings: an epoch or YYYY-MM-DD.
        if command.start is not None:
            req["date_from"] = str(int(command.start.timestamp()))
        if command.end is not None:
            req["date_to"] = str(int(command.end.timestamp()))
        resp = await self._ws_client.send(req, timeout=self._timeout)
        if resp.get("error"):
            self._log.error(f"profit_table refused: {resp['error']}")
            return []
        reports = []
        for row in (resp.get("profit_table") or {}).get("transactions", []):
            contract_id = int(row["contract_id"])
            order = self._ours(contract_id)
            spec = spec_of(self._cache.instrument(order.instrument_id)) if order else None
            if spec is None:
                continue
            units, price = units_and_price(
                spec, _number(row.get("buy_price")), _number(row.get("payout"))
            )
            legs = [
                (
                    OrderSide.BUY,
                    buy_trade_id(contract_id),
                    price,
                    int(row.get("purchase_time") or 0),
                )
            ]
            if row.get("sell_time"):
                sold = close_price(_number(row.get("sell_price")), units)
                legs.append(
                    (OrderSide.SELL, sell_trade_id(contract_id), sold, int(row["sell_time"]))
                )
            for side, trade_id, px, when in legs:
                reports.append(
                    FillReport(
                        account_id=self.account_id,
                        instrument_id=order.instrument_id,
                        venue_order_id=VenueOrderId(
                            str(contract_id) if side == OrderSide.BUY else f"{contract_id}-S"
                        ),
                        venue_position_id=position_id(contract_id),
                        trade_id=trade_id,
                        client_order_id=order.client_order_id if side == OrderSide.BUY else None,
                        order_side=side,
                        last_qty=Quantity(units, SIZE_PRECISION),
                        last_px=Price(px, PRICE_PRECISION),
                        commission=Money(0, self._currency),
                        liquidity_side=LiquiditySide.TAKER,
                        report_id=UUID4(),
                        ts_event=when * 1_000_000_000,
                        ts_init=self._clock.timestamp_ns(),
                    ),
                )
        return reports

    async def generate_position_status_reports(
        self, command: GeneratePositionStatusReports
    ) -> list[PositionStatusReport]:
        resp = await self._ws_client.send({"portfolio": 1}, timeout=self._timeout)
        reports = []
        for contract in (resp.get("portfolio") or {}).get("contracts", []):
            contract_id = int(contract["contract_id"])
            order = self._ours(contract_id)
            spec = spec_of(self._cache.instrument(order.instrument_id)) if order else None
            if spec is None:
                self._log.warning(
                    f"Contract {contract_id} on {frame_symbol(contract)} is not this node's"
                )
                continue
            units, _ = units_and_price(
                spec, _number(contract.get("buy_price")), _number(contract.get("payout"))
            )
            ts = self._clock.timestamp_ns()
            reports.append(
                PositionStatusReport(
                    account_id=self.account_id,
                    instrument_id=order.instrument_id,
                    position_side=PositionSide.LONG,
                    quantity=Quantity(units, SIZE_PRECISION),
                    venue_position_id=position_id(contract_id),
                    report_id=UUID4(),
                    ts_last=ts,
                    ts_init=ts,
                ),
            )
        return reports
