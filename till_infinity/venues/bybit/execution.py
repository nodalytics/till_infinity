"""Nautilus's Bybit execution client, able to close a spot holding and to reconcile one."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
import urllib.request
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from nautilus_trader.adapters.bybit.config import BybitExecClientConfig, _resolve_environment
from nautilus_trader.adapters.bybit.constants import BYBIT_ALL_PRODUCTS
from nautilus_trader.adapters.bybit.execution import BybitExecutionClient
from nautilus_trader.adapters.bybit.factories import (
    BybitLiveExecClientFactory,
    get_cached_bybit_http_client,
    get_cached_bybit_instrument_provider,
)
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.core import nautilus_pyo3
from nautilus_trader.core.nautilus_pyo3 import BybitAccountType, BybitProductType
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import OrderStatusReport, PositionStatusReport
from nautilus_trader.model.enums import (
    LiquiditySide,
    OrderSide,
    OrderStatus,
    OrderType,
    PriceType,
    TimeInForce,
    TriggerType,
)
from nautilus_trader.model.events import AccountState
from nautilus_trader.model.identifiers import (
    ClientOrderId,
    InstrumentId,
    Symbol,
    TradeId,
    VenueOrderId,
)
from nautilus_trader.model.objects import Money
from nautilus_trader.model.orders import MarketOrder

from till_infinity.utils import topics
from till_infinity.venues import _wallet
from till_infinity.venues._wallet import agreeing

from .settings import leverage, margin_word


class _Unreduced:
    """An order read through, with `is_reduce_only` False."""

    is_reduce_only = False

    def __init__(self, order: Any) -> None:
        self._order = order

    def __getattr__(self, name: str) -> Any:
        return getattr(self._order, name)


def spot(order: Any) -> bool:
    return spot_id(order.instrument_id)


def spot_id(instrument_id: Any) -> bool:
    return (
        nautilus_pyo3.bybit_product_type_from_symbol(instrument_id.symbol.value)
        == BybitProductType.SPOT
    )


SETTLE_NS = 60_000_000_000


def _holding(cache: Any, venue: Any, wallet: dict[Any, Decimal]) -> dict[Any, tuple]:
    return _wallet.holding(cache, venue, wallet, spot_id)


def held_reports(
    cache: Any,
    venue: Any,
    account_id: Any,
    wallet: dict[Any, Decimal],
    ts: int,
    only: Any = None,
) -> list[PositionStatusReport]:
    """`_wallet.held_reports` over the spot pairs. Where the wallet is dust, `stranded`
    writes the long off."""
    return _wallet.held_reports(cache, venue, account_id, wallet, ts, only, spot_id)


def stranded(cache: Any, venue: Any, wallet: dict[Any, Decimal], now: int) -> list:
    """The longs whose wallet holding is dust, which no sell can close. One changed in the
    last `SETTLE_NS` is left, since a fill can be read before the wallet shows it."""
    out = []
    for positions, _, is_dust in _holding(cache, venue, wallet).values():
        if is_dust and all(now - p.ts_last >= SETTLE_NS for p in positions):
            out.extend(positions)
    return out


def write_off(client: Any, position: Any, ts: int) -> None:
    """Close `position` in the cache with a fill the venue never saw, at the last price.

    A trade id holds at most 36 characters, and a spot position id runs past 57. A DUST order
    left accepted by an attempt that failed before its fill is cancelled first."""
    instrument = client._cache.instrument(position.instrument_id)
    price = client._cache.price(position.instrument_id, PriceType.LAST)
    price = price or instrument.make_price(position.avg_px_open)
    for left in client._cache.orders_open(
        instrument_id=position.instrument_id, strategy_id=position.strategy_id
    ):
        if left.tags and "DUST" in left.tags:
            ids = (left.strategy_id, left.instrument_id, left.client_order_id)
            client.generate_order_canceled(*ids, left.venue_order_id, ts)
    tag = "DUST-" + hashlib.sha1(f"{position.id}-{ts}".encode()).hexdigest()[:16]
    order = MarketOrder(
        trader_id=client.trader_id,
        strategy_id=position.strategy_id,
        instrument_id=position.instrument_id,
        client_order_id=ClientOrderId(tag),
        order_side=OrderSide.SELL,
        quantity=position.quantity,
        init_id=UUID4(),
        ts_init=ts,
        reduce_only=True,
        tags=["DUST"],
    )
    client._cache.add_order(order, position_id=position.id, client_id=client.id)
    ids = (position.strategy_id, position.instrument_id, order.client_order_id)
    client.generate_order_submitted(*ids, ts)
    client.generate_order_accepted(*ids, VenueOrderId(tag), ts)
    client.generate_order_filled(
        *ids,
        VenueOrderId(tag),
        None,
        TradeId(tag),
        OrderSide.SELL,
        OrderType.MARKET,
        position.quantity,
        price,
        instrument.quote_currency,
        Money(0, instrument.quote_currency),
        LiquiditySide.NO_LIQUIDITY_SIDE,
        ts,
    )


#: Bybit's spot `orderStatus` to Nautilus's.
STATUS: dict[str, OrderStatus] = {
    "New": OrderStatus.ACCEPTED,
    "Untriggered": OrderStatus.ACCEPTED,
    "Triggered": OrderStatus.TRIGGERED,
    "PartiallyFilled": OrderStatus.PARTIALLY_FILLED,
    "Filled": OrderStatus.FILLED,
    "Cancelled": OrderStatus.CANCELED,
    "PartiallyFilledCanceled": OrderStatus.CANCELED,
    "Deactivated": OrderStatus.CANCELED,
    "Rejected": OrderStatus.REJECTED,
}
TIF: dict[str, TimeInForce] = {
    "GTC": TimeInForce.GTC,
    "PostOnly": TimeInForce.GTC,
    "IOC": TimeInForce.IOC,
    "FOK": TimeInForce.FOK,
}
#: The products whose orders are read back here rather than by the adapter: spot or linear
#: alone, or both on one client, each order in its own category.
READ_BACK = (
    [BybitProductType.SPOT],
    [BybitProductType.LINEAR],
    [BybitProductType.SPOT, BybitProductType.LINEAR],
)
#: Most pages of order history one report request reads, 50 orders a page.
PAGES = 10


#: Bybit's `triggerBy`; empty on a spot conditional, which triggers on the venue's default.
TRIGGER_BY: dict[str, TriggerType] = {
    "": TriggerType.DEFAULT,
    "LastPrice": TriggerType.LAST_PRICE,
    "MarkPrice": TriggerType.MARK_PRICE,
    "IndexPrice": TriggerType.INDEX_PRICE,
}
#: `stopOrderType`s whose kind the name settles: a take-profit is touched, a stop-loss stops.
STOP_KIND: dict[str, bool] = {
    "TakeProfit": False,
    "PartialTakeProfit": False,
    "StopLoss": True,
    "PartialStopLoss": True,
}
#: `stopOrderType`s that are a trigger plus a direction; anything else is not mapped.
BY_DIRECTION = frozenset({"", "Stop", "tpslOrder", "OcoOrder", "BidirectionalTpslOrder"})
#: Nautilus's conditional types, by (stops, limit).
CONDITIONAL: dict[tuple[bool, bool], OrderType] = {
    (True, False): OrderType.STOP_MARKET,
    (True, True): OrderType.STOP_LIMIT,
    (False, False): OrderType.MARKET_IF_TOUCHED,
    (False, True): OrderType.LIMIT_IF_TOUCHED,
}


class UnmappedRowError(ValueError):
    """A Bybit order row this client cannot state as a Nautilus report."""


def _kind(row: dict, trigger: Decimal) -> tuple[OrderType, TriggerType]:
    """The order type and trigger of one row. A stop is a buy that triggers on a rise or a
    sell on a fall (`triggerDirection` 1 and 2); the other pairing is an if-touched."""
    limit = row["orderType"] == "Limit"
    stop_type = row.get("stopOrderType") or ""
    if trigger <= 0 and not stop_type:
        return (OrderType.LIMIT if limit else OrderType.MARKET), TriggerType.NO_TRIGGER
    if trigger <= 0:
        raise UnmappedRowError(f"stopOrderType {stop_type!r} with no triggerPrice")
    by = row.get("triggerBy") or ""
    if by not in TRIGGER_BY:
        raise UnmappedRowError(f"triggerBy {by!r}")
    if stop_type in STOP_KIND:
        stops = STOP_KIND[stop_type]
    elif stop_type in BY_DIRECTION and int(row.get("triggerDirection") or 0) in (1, 2):
        stops = (int(row["triggerDirection"]) == 1) == (row["side"] == "Buy")
    else:
        raise UnmappedRowError(
            f"stopOrderType {stop_type!r}, triggerDirection {row.get('triggerDirection')!r}"
        )
    return CONDITIONAL[(stops, limit)], TRIGGER_BY[by]


def order_report(row: dict, instrument: Any, account_id: Any, ts: int) -> OrderStatusReport:
    """One order from `/v5/order/realtime` or `/history`, read with `smpGroup` left alone.
    Raises `UnmappedRowError` for a conditional row whose kind or trigger it cannot state."""
    qty = instrument.make_qty(Decimal(row["qty"]))
    filled = instrument.make_qty(Decimal(row.get("cumExecQty") or "0"))
    price = Decimal(row.get("price") or "0")
    trigger = Decimal(row.get("triggerPrice") or "0")
    avg = Decimal(row.get("avgPrice") or "0")
    link = row.get("orderLinkId") or ""
    order_type, trigger_type = _kind(row, trigger)
    return OrderStatusReport(
        account_id=account_id,
        instrument_id=instrument.id,
        client_order_id=ClientOrderId(link) if link else None,
        venue_order_id=VenueOrderId(row["orderId"]),
        order_side=OrderSide.BUY if row["side"] == "Buy" else OrderSide.SELL,
        order_type=order_type,
        time_in_force=TIF.get(row.get("timeInForce", ""), TimeInForce.GTC),
        order_status=STATUS[row["orderStatus"]],
        quantity=qty,
        filled_qty=filled,
        price=instrument.make_price(price) if price > 0 else None,
        trigger_price=instrument.make_price(trigger) if trigger > 0 else None,
        trigger_type=trigger_type,
        avg_px=avg if avg > 0 else None,
        post_only=row.get("timeInForce") == "PostOnly",
        report_id=UUID4(),
        ts_accepted=int(row.get("createdTime") or 0) * 1_000_000,
        ts_last=int(row.get("updatedTime") or 0) * 1_000_000,
        ts_init=ts,
    )


#: Amend refusals the spot client reads back rather than reports.
AMENDED = "lookup failed after amendment"
#: The tag of a sell that waits for a cancel-all in flight on its instrument.
AFTER_CANCEL = "MM_STOP_LOCKED"
#: Spot order statuses after which nothing more fills.
ENDED = frozenset({"Cancelled", "Rejected", "Deactivated", "PartiallyFilledCanceled"})
#: A signed read or cancel is harmless replayed, so it is given 15 s of link and clock. Bybit
#: refuses one stamped over ~1 s ahead of its clock whatever the window (10002); `_skew_ms`
#: corrects that from `/v5/market/time`.
RECV_WINDOW_MS = 15_000
#: An amend replayed late moves a quote to a stale price, so it gets Nautilus's own 5 s.
AMEND_WINDOW_MS = 5_000
#: Bybit's "Order does not exist" to a spot cancel by `orderLinkId`.
NO_ORDER = 170213
#: "Order does not exist", by category: spot and linear answer with different codes.
NO_ORDER_BY: dict[str, int] = {"spot": NO_ORDER, "linear": 110001}
#: Read-back of an unconfirmed submit: reads alone for `READS_S`, then a cancel by
#: `orderLinkId` too; given up after `SETTLE_S`. The live engine resolves an order still
#: in flight as REJECTED about 30 s after it was sent, so a cancel starts well before that.
READS_S, SETTLE_S = 10.0, 600.0
#: Pauses before each read of a cancel whose own read failed: Bybit lists a cancel late.
UNREAD_CANCEL_WAITS_S = (0.5, 1.0, 2.0)


#: The adapter's error when Bybit took a create, `retCode` 0 with an `orderId`, and only the
#: read after it failed: the order was made, whatever a read then finds.
PLACED = "Order lookup failed after submission"
#: The adapter's error when Bybit took a cancel and only the read after it failed or found
#: nothing; Nautilus would report the cancel refused and keep the order open.
UNREAD_CANCEL = "Order lookup failed after cancellation"
#: A create Bybit answered with a non-zero `retCode`, as the adapter words it: nothing was made.
REFUSED = re.compile(r"^Bybit error (-?\d+): ")
#: Codes that say no order was made: 10001 parameter error, 170131 insufficient balance. Any
#: other is read back - a duplicate `orderLinkId` (170141, 110072) means the order exists.
DEFINITE = frozenset({10001, 170131})


def refused(said: str) -> bool:
    """Whether the adapter's error on a create is Bybit refusing it outright."""
    found = REFUSED.match(said)
    return found is not None and int(found.group(1)) in DEFINITE


class _Creates:
    """The HTTP client, read through, keeping what Bybit said to each create by its link id."""

    def __init__(self, client: Any, said: dict[str, str]) -> None:
        self._client, self._said = client, said

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    async def submit_order(self, **kwargs: Any) -> Any:
        """A create Bybit took is not raised for its failed read: the read-back settles it."""
        link = kwargs["client_order_id"].value
        try:
            report = await self._client.submit_order(**kwargs)
        except Exception as e:
            self._said[link] = str(e)
            if str(e).startswith(PLACED):
                return None
            raise
        self._said[link] = PLACED
        return report

    async def cancel_order(self, **kwargs: Any) -> Any:
        link = kwargs["client_order_id"].value
        try:
            return await self._client.cancel_order(**kwargs)
        except Exception as e:
            if not str(e).startswith(UNREAD_CANCEL):
                raise
            self._said[link] = str(e)
            return None


#: Bybit's `execType` for a funding settlement in `/v5/execution/list`. Its `orderId` is a UUID
#: like a trade's and it carries no `orderLinkId`, so only this label tells the two apart.
FUNDING = "Funding"


def _named(row: dict, category: str) -> str:
    keys = ("orderId", "orderLinkId", "symbol", "orderType", "stopOrderType", "triggerBy")
    return f"{category} " + " ".join(f"{k}={row.get(k)!r}" for k in keys)


def tagged_leverage(order: Any) -> int | None:
    """An order's own `leverage=<n>` tag, a whole number of at least 1; None without one."""
    for tag in getattr(order, "tags", None) or ():
        name, _, value = str(tag).partition("=")
        if name == "leverage":
            try:
                return max(1, int(float(value)))
            except ValueError:
                return None
    return None


#: Bybit's `marginMode` in `/v5/account/info`, by the word an entry's `margin=` tag uses.
MARGIN_WORDS = {
    "isolated": "ISOLATED_MARGIN",
    "regular": "REGULAR_MARGIN",
    "portfolio": "PORTFOLIO_MARGIN",
}


def tagged_margin(order: Any) -> str | None:
    for tag in getattr(order, "tags", None) or ():
        name, _, value = str(tag).partition("=")
        if name == "margin":
            return value.strip().lower()
    return None


def settle_coins(cache: Any) -> tuple[str, ...]:
    """USDT, and USDC once this node has placed an order on a USDC-settled instrument."""
    for order in cache.orders():
        settles = getattr(cache.instrument(order.instrument_id), "settlement_currency", None)
        if getattr(settles, "code", "") == "USDC":
            return ("USDT", "USDC")
    return ("USDT",)


class SpotClosingBybitExecutionClient(BybitExecutionClient):
    """Sends a reduce-only spot order as a plain one, and reports spot positions from the wallet.

    The adapter denies `UNSUPPORTED_REDUCE_ONLY_SPOT`, which refuses every stop and
    every `close_position` on spot. The cached order keeps the flag, so the risk
    engine still refuses one that would sell more than is held.
    """

    async def _submit_order(self, command: Any) -> None:
        order = command.order
        cancelling = getattr(self, "_cancelling", {}).get(order.instrument_id)
        if cancelling is not None and AFTER_CANCEL in (order.tags or []):
            # The coin it sells is locked by the asks this cancel-all is clearing.
            await asyncio.wait({cancelling}, timeout=10.0)
        if order.is_reduce_only and spot(order):
            command = SimpleNamespace(order=_Unreduced(order), params=command.params)
        if not order.is_reduce_only:
            why = await self._margin_refusal(order)
            if not why and not await self._levered(order.instrument_id, tagged_leverage(order)):
                why = "leverage not confirmed by Bybit"
            if why:
                if getattr(self, "_log", None) is not None:
                    self._log.warning(f"{order.client_order_id} denied: {why}")
                self.generate_order_denied(
                    order.strategy_id, order.instrument_id, order.client_order_id, why, self._now()
                )
                return
        await super()._submit_order(command)
        if not self._reads_back() or order.is_closed:
            return
        if order.client_order_id in self._answered:
            self._answered.discard(order.client_order_id)
            return
        said = getattr(self, "_said", {}).pop(order.client_order_id.value, "")
        ids = (order.strategy_id, order.instrument_id, order.client_order_id)
        if refused(said):
            self._refuse(ids, said)
            return
        await self._settle(*ids, placed=said.startswith(PLACED))

    async def _submit_order_list(self, command: Any) -> None:
        """As `_submit_order`: a list holding an opening order goes only once every perpetual
        in it has its leverage confirmed; otherwise the whole list is denied, its legs too."""
        orders = list(command.order_list.orders)
        why = ""
        for instrument_id in dict.fromkeys(o.instrument_id for o in orders):
            opening = [
                o for o in orders if o.instrument_id == instrument_id and not o.is_reduce_only
            ]
            if not opening or why:
                continue
            why = await self._margin_refusal(opening[0])
            if not why and not await self._levered(instrument_id, tagged_leverage(opening[0])):
                why = "leverage not confirmed by Bybit"
        if why:
            for order in orders:
                self.generate_order_denied(
                    order.strategy_id,
                    order.instrument_id,
                    order.client_order_id,
                    why,
                    self._now(),
                )
            return
        await super()._submit_order_list(command)

    def generate_order_denied(self, strategy_id, instrument_id, client_order_id, reason, ts_event):  # type: ignore[override]
        self._answered.add(client_order_id)
        super().generate_order_denied(strategy_id, instrument_id, client_order_id, reason, ts_event)

    def generate_order_rejected(self, *args, **kwargs) -> None:  # type: ignore[override]
        cid = kwargs.get("client_order_id", args[2] if len(args) > 2 else None)
        self._answered.add(cid)
        super().generate_order_rejected(*args, **kwargs)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._written_off: set = set()
        #: Orders the submit itself denied or rejected, so none is read back.
        self._answered: set = set()
        #: Link id -> what Bybit said to its create: `PLACED`, or the adapter's error.
        self._said: dict[str, str] = {}
        self._http_client = _Creates(self._http_client, self._said)
        #: Bybit's clock less this host's, in ms, learnt on a 10002.
        self._skew_ms = 0
        #: Instrument -> the cancel-all in flight on it, for a sell waiting on its coin.
        self._cancelling: dict[Any, asyncio.Future] = {}
        #: Perpetuals whose leverage Bybit has confirmed, at what, and the lock each attempt holds.
        self._leveraged: set[str] = set()
        self._levels: dict[str, int] = {}
        self._leverage_locks: dict[str, asyncio.Lock] = {}

    async def _levered(self, instrument_id: InstrumentId, wanted: int | None = None) -> bool:
        """Set a perpetual's leverage before an opening order, never an exit: `wanted`, an
        entry's `leverage=<n>` tag, else `TRADING_<VENUE>_LEVERAGE`, whenever the last level
        set differs. Concurrent submits on one symbol wait on one attempt; False until Bybit
        has confirmed it (110043, already set, counts), and the next submit tries again."""
        symbol = instrument_id.symbol.value
        if not symbol.endswith("-LINEAR"):
            return True
        if getattr(self, "_leverage_locks", None) is None:  # a client built without __init__
            self._leveraged, self._leverage_locks = set(), {}
        levels = getattr(self, "_levels", None)
        if levels is None:
            levels = self._levels = {}

        level = wanted if wanted is not None else leverage(self._name())
        if levels.get(symbol) == level:
            return True
        async with self._leverage_locks.setdefault(symbol, asyncio.Lock()):
            if levels.get(symbol) == level:
                return True
            try:
                await self.set_leverage(symbol, level)
            except Exception as exc:
                if getattr(self, "_log", None) is not None:
                    self._log.warning(f"leverage {level}x on {symbol} not confirmed: {exc!r}")
                return False
            self._leveraged.add(symbol)
            levels[symbol] = level
            return True

    async def _margin_refusal(self, order: Any) -> str:
        """Why an opening order tagged `margin=<mode>` may not go: the account's mode, read
        from Bybit each time and kept in the cache for the rules, differs or cannot be read.
        Empty for a match or an order naming no mode."""
        wanted = tagged_margin(order)
        if wanted is None:
            return ""
        expected = MARGIN_WORDS.get(wanted)
        if expected is None:
            return f"margin mode {wanted!r} is not one Bybit has"
        found = await self._read_margin_mode()
        if found is None:
            return "account margin mode could not be read"
        return "" if found == expected else f"account margin mode {found}, not {expected}"

    async def _read_margin_mode(self) -> str | None:
        """Not `_margin_mode`: Nautilus's own `__init__` sets that name to a config value,
        which shadowed this method and failed `_connect` with "'NoneType' is not callable".
        The account's `marginMode`, published to the cache under `margin_key`; None unread."""
        try:
            info = await asyncio.to_thread(self._get, "/v5/account/info", {})
        except Exception as exc:
            if getattr(self, "_log", None) is not None:
                self._log.warning(f"Bybit account margin mode not read: {exc!r}")
            return None
        found = str(info.get("marginMode") or "") or None
        if found is not None:
            self._keep_margin(found)
        return found

    def _keep_margin(self, found: str) -> None:
        self._cache.add(topics.margin_key(self._name()), found.encode())

    async def _connect(self) -> None:
        await super()._connect()
        await self._ensure_margin(await self._read_margin_mode())

    async def _ensure_margin(self, found: str | None) -> None:
        """`TRADING_<VENUE>_MARGIN_MODE` set on the account once, at connect, when it reads
        otherwise. Account-wide on a unified account. A venue serving spot gets it here, not
        through Nautilus's config. A refusal is logged and the account left as it was."""
        word = margin_word(self._name())
        wanted = MARGIN_WORDS.get(word) if word else None
        if wanted is None or found is None or found == wanted:
            return
        if BybitProductType.LINEAR not in (getattr(self, "_product_types", None) or ()):
            return
        path, ask = "/v5/account/set-margin-mode", {"setMarginMode": wanted}
        try:
            body = await asyncio.to_thread(self._signed, "POST", path, ask)
        except Exception as exc:
            self._log.error(f"Bybit margin mode {found} -> {wanted} not sent: {exc!r}")
            return
        if body.get("retCode") != 0:
            why = f"{body.get('retCode')} {body.get('retMsg')} {body.get('result') or ''}"
            self._log.error(f"Bybit refused margin mode {found} -> {wanted}: {why}")
            return
        self._log.warning(f"Bybit account margin mode set {found} -> {wanted}")
        await self._read_margin_mode()

    # Nautilus 1.231 parses `smpGroup` as an i32 and Bybit sends the string "0", so on spot
    # every order report and every order-topic update fails: an order is never accepted or
    # cancelled from the venue, and the inflight check rejects a live one after 5 retries.
    # So spot reports are read here; fills arrive on the execution topic, which parses.

    def _reads_back(self) -> bool:
        """One product, spot or linear: Nautilus 1.231 fails the `smpGroup` parse on both, so
        both have their orders read back here."""
        return getattr(self, "_product_types", None) in READ_BACK

    def _category(self, instrument_id: InstrumentId | None = None) -> str:
        """The instrument's category on a client serving both, else the client's one."""
        if instrument_id is not None and len(self._product_types) > 1:
            return "spot" if spot_id(instrument_id) else "linear"
        return "linear" if self._product_types == [BybitProductType.LINEAR] else "spot"

    def _name(self) -> str:
        """The venue label this client was built for, which its settings are read under."""
        return self.id.value

    def _now(self) -> int:
        return self._clock.timestamp_ns()

    def _gone(self, instrument_id: InstrumentId | None = None) -> str:
        """This category's "order does not exist" code, as it appears in a refusal's text."""
        return str(NO_ORDER_BY[self._category(instrument_id)])

    def _raw(self, instrument_id: InstrumentId) -> str:
        return instrument_id.symbol.value.removesuffix(f"-{self._category(instrument_id).upper()}")

    def _query(self, instrument_id: InstrumentId) -> dict:
        """The symbol and its category, which `_rows` and `_post` take over the client's."""
        return {"category": self._category(instrument_id), "symbol": self._raw(instrument_id)}

    async def generate_fill_reports(self, command: Any) -> list:
        """None for another venue's instrument, and never a funding settlement. The engine's
        position check asks every client, and the adapter sends a Binance symbol to Bybit,
        logging an error each minute."""
        if command.instrument_id is not None and command.instrument_id.venue != self.venue:
            return []
        reports = await BybitExecutionClient.generate_fill_reports(self, command)
        unlinked = [
            r for r in reports if r.client_order_id is None and not spot_id(r.instrument_id)
        ]
        if not unlinked:
            return reports
        try:
            funded = await self._funding(unlinked)
        except Exception as e:
            self._log.error(
                f"funding rows unread, {len(unlinked)} unlinked perp fill(s) kept: {e!r}"
            )
            return reports
        kept = [r for r in reports if r.trade_id.value not in funded]
        if len(kept) < len(reports):
            self._log.info(f"{len(reports) - len(kept)} Bybit funding row(s) left out of the fills")
        return kept

    async def _funding(self, unlinked: list) -> set[str]:
        """The `execId`s Bybit labels `Funding` over `unlinked`'s span. A funding row moves no
        position; replayed at startup it hides the flat that ends a lifecycle, and the engine
        pins the venue's position onto an older, closed order."""
        query = {
            "category": "linear",
            "execType": FUNDING,
            "limit": "100",
            "startTime": str(min(r.ts_event for r in unlinked) // 1_000_000),
            "endTime": str(max(r.ts_event for r in unlinked) // 1_000_000 + 1),
        }
        rows = await self._rows("/v5/execution/list", query)
        return {row["execId"] for row in rows if row.get("execType") == FUNDING}

    async def generate_order_status_reports(self, command: Any) -> list[OrderStatusReport]:
        """This node's own orders as the venue holds them, spot or linear. An order it never
        placed is counted and left out, which is what the failing parse left: never adopted."""
        if not self._reads_back():
            return await super().generate_order_status_reports(command)
        if command.instrument_id is not None:
            queries = [self._query(command.instrument_id)]
        else:
            categories = [
                "spot" if p == BybitProductType.SPOT else "linear" for p in self._product_types
            ]
            # Linear lists nothing without a symbol or a settle coin, so one query each.
            queries = [
                {"category": c} | ({"settleCoin": coin} if c == "linear" else {})
                for c in categories
                for coin in (settle_coins(self._cache) if c == "linear" else ("",))
            ]
        rows = []
        try:
            for query in queries:
                got = await self._rows("/v5/order/realtime", query)
                if not command.open_only:
                    got += await self._rows("/v5/order/history", query)
                rows += [(query["category"], row) for row in got]
        except Exception as e:
            self._log.error(f"{self._category()} order reports failed: {e!r}")
            return []
        ts = self._clock.timestamp_ns()
        reports, seen, unknown = [], set(), 0
        for category, row in rows:
            if row.get("orderId") in seen or row.get("orderStatus") not in STATUS:
                continue
            seen.add(row.get("orderId"))
            report = self._report(row, ts, category)
            if report is None:
                continue
            if report.client_order_id is None or self._cache.order(report.client_order_id) is None:
                if report.order_status == OrderStatus.ACCEPTED:
                    unknown += 1
                continue
            reports.append(report)
        if unknown:
            self._log.warning(f"{unknown} open Bybit order(s) at the venue this node did not place")
        return reports

    async def generate_order_status_report(self, command: Any) -> OrderStatusReport | None:
        if not self._reads_back():
            return await super().generate_order_status_report(command)
        query = self._query(command.instrument_id)
        if command.venue_order_id is not None:
            query["orderId"] = command.venue_order_id.value
        elif command.client_order_id is not None:
            query["orderLinkId"] = command.client_order_id.value
        try:
            rows = await self._rows("/v5/order/realtime", query, pages=1)
            rows = rows or await self._rows("/v5/order/history", query, pages=1)
        except Exception as e:
            self._log.error(f"spot order report for {command.client_order_id!r} failed: {e!r}")
            return None
        ts = self._clock.timestamp_ns()
        found = [r for r in rows if r.get("orderStatus") in STATUS]
        return self._report(found[0], ts, query["category"]) if found else None

    async def _cancel_all_orders(self, command: Any) -> None:
        """Read-back products cancel through `_cancel_all`: Nautilus's reads its history back
        through the `smpGroup` parse, fails, and reports no order cancelled."""
        done = self._loop.create_future()
        if not hasattr(self, "_cancelling"):
            self._cancelling = {}
        self._cancelling[command.instrument_id] = done
        try:
            if self._reads_back():
                await self._cancel_all(command.instrument_id, command.strategy_id)
            else:
                await super()._cancel_all_orders(command)
        finally:
            done.set_result(None)
            if self._cancelling.get(command.instrument_id) is done:
                del self._cancelling[command.instrument_id]

    async def _cancel_all(self, instrument_id: InstrumentId, strategy_id: Any) -> None:
        """Our own signed cancel-all. What Bybit lists as cancelled is reported so, whichever
        rule placed it; a refused one reports nothing, since every order still rests."""
        try:
            body = await asyncio.to_thread(
                self._post, "/v5/order/cancel-all", self._query(instrument_id)
            )
        except Exception as e:
            self._log.warning(f"cancel-all on {instrument_id} unconfirmed: {e!r}")
            await self._cancelled_since(instrument_id, strategy_id)
            return
        result = body.get("result") or {}
        if body.get("retCode") != 0 or str(result.get("success", "1")) == "0":
            self._log.error(
                f"cancel-all on {instrument_id} refused: {body.get('retCode')} {body.get('retMsg')}"
            )
            return
        listed = {row.get("orderLinkId") for row in result.get("list") or []}
        for order in self._cache.orders_open(instrument_id=instrument_id):
            if order.client_order_id.value in listed:
                self.generate_order_canceled(
                    order.strategy_id,
                    order.instrument_id,
                    order.client_order_id,
                    order.venue_order_id,
                    self._clock.timestamp_ns(),
                )
        await self._cancelled_since(instrument_id, strategy_id)

    async def _cancelled_since(self, instrument_id: InstrumentId, strategy_id: Any) -> None:
        query = self._query(instrument_id)
        try:
            rows = await self._rows("/v5/order/realtime", query)
        except Exception as e:
            self._log.error(f"spot open orders for {instrument_id} failed: {e!r}")
            return
        resting = {row.get("orderLinkId") for row in rows}
        for order in self._cache.orders_open(instrument_id=instrument_id, strategy_id=strategy_id):
            if order.client_order_id.value not in resting:
                self.generate_order_canceled(
                    order.strategy_id,
                    order.instrument_id,
                    order.client_order_id,
                    order.venue_order_id,
                    self._clock.timestamp_ns(),
                )

    def generate_order_modify_rejected(  # type: ignore[override]
        self, strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts_event
    ) -> None:
        """Read the venue's order back. An amend whose read-back failed on `smpGroup` was made;
        one refused as no such order (`NO_ORDER_BY`) found it gone, as Bybit cancels a post-only
        order an amend would cross, and no cancel was ever reported. Either was left open."""
        gone = self._gone(instrument_id)
        if self._reads_back() and any(m in str(reason) for m in (AMENDED, gone)):
            args = (strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts_event)
            self.create_task(self._amended(*args))
            return
        refuse = BybitExecutionClient.generate_order_modify_rejected
        refuse(self, strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts_event)

    def generate_order_cancel_rejected(  # type: ignore[override]
        self, strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts_event
    ) -> None:
        """A cancel refused as no such order (`NO_ORDER_BY`) is read back. An order already ended
        stayed open in the cache, and the desk re-sent its cancel every second for good."""
        if self._reads_back() and self._gone(instrument_id) in str(reason):
            args = (strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts_event)
            self.create_task(self._cancel_gone(*args))
            return
        refuse = BybitExecutionClient.generate_order_cancel_rejected
        refuse(self, strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts_event)

    async def _cancel_order(self, command: Any) -> None:
        await super()._cancel_order(command)
        said = getattr(self, "_said", {}).pop(command.client_order_id.value, "")
        order = self._cache.order(command.client_order_id)
        if said.startswith(UNREAD_CANCEL) and order is not None:
            ids = (order.strategy_id, order.instrument_id, order.client_order_id)
            await self._cancel_unread(*ids, order.venue_order_id, said)

    async def _cancel_unread(
        self, strategy_id, instrument_id, client_order_id, venue_order_id, reason
    ) -> None:
        """A cancel Bybit took whose read failed: cancelled once Bybit lists it ended with no
        fill the cache lacks. Unlisted is not ended - Bybit lists late - so live, unlisted or
        unreadable after the reads, it is refused as before and the order stays open."""
        query = self._query(instrument_id)
        query["orderLinkId"] = client_order_id.value
        for delay in UNREAD_CANCEL_WAITS_S:
            await asyncio.sleep(delay)
            rows = await self._read(query)
            order = self._cache.order(client_order_id)
            if not rows or order is None or not order.is_open:
                continue
            done = Decimal(rows[0].get("cumExecQty") or "0")
            if rows[0].get("orderStatus") in ENDED and done == order.filled_qty.as_decimal():
                self.generate_order_canceled(
                    strategy_id, instrument_id, client_order_id, venue_order_id, self._now()
                )
                return
        refuse = BybitExecutionClient.generate_order_cancel_rejected
        ids = (strategy_id, instrument_id, client_order_id, venue_order_id)
        refuse(self, *ids, reason, self._now())

    async def _cancel_gone(
        self, strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts
    ):
        query = self._query(instrument_id)
        query["orderLinkId"] = client_order_id.value
        rows = await self._read(query)
        order = self._cache.order(client_order_id)
        if rows is not None and order is not None and order.is_open:
            row = rows[0] if rows else {}
            done = Decimal(row.get("cumExecQty") or "0")
            ended = not rows or row.get("orderStatus") in ENDED
            if ended and done == order.filled_qty.as_decimal():
                now = self._clock.timestamp_ns()
                self.generate_order_canceled(
                    strategy_id, instrument_id, client_order_id, venue_order_id, now
                )
                return
        refuse = BybitExecutionClient.generate_order_cancel_rejected
        refuse(self, strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts)

    async def _amended(
        self, strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts, made=None
    ):
        """`made` is the (quantity, price) of an amend Bybit accepted: reported if the read
        finds the order neither live nor ended, where a refusal would leave the old price."""
        query = self._query(instrument_id)
        query["orderLinkId"] = client_order_id.value
        gone = self._gone(instrument_id) in str(reason)
        rows, read_ok = [], False
        for _ in range(2):  # one retry: a failed read is not an empty one
            try:
                rows = await self._rows("/v5/order/realtime", query, pages=1)
                read_ok = True
                break
            except Exception as e:
                failed = e
        if not read_ok:
            reason = f"{reason}; read-back failed: {failed!r}"
        live = [r for r in rows if r.get("orderStatus") in ("New", "PartiallyFilled")]
        report = self._report(live[0], ts, query["category"]) if live else None
        # Realtime also lists a recently closed order: a post-only one an amend would cross
        # comes back Rejected (EC_PostOnlyWillTakeLiquidity), and later not at all.
        ended = [r for r in rows if r.get("orderStatus") in ENDED]
        if report is None and read_ok and (ended or (gone and not rows)):
            # Ended with no fill the cache has not seen: fills reach the execution topic.
            order = self._cache.order(client_order_id)
            done = float(ended[0].get("cumExecQty") or 0) if ended else 0.0
            if order is not None and order.is_open and order.filled_qty.as_double() == done:
                now = self._clock.timestamp_ns()
                self.generate_order_canceled(
                    strategy_id, instrument_id, client_order_id, venue_order_id, now
                )
                return
        if report is None and made is not None:
            self.generate_order_updated(
                strategy_id,
                instrument_id,
                client_order_id,
                venue_order_id,
                *made,
                None,
                self._now(),
            )
            return
        if report is None:
            refuse = BybitExecutionClient.generate_order_modify_rejected
            refuse(self, strategy_id, instrument_id, client_order_id, venue_order_id, reason, ts)
            return
        self.generate_order_updated(
            strategy_id,
            instrument_id,
            client_order_id,
            report.venue_order_id,
            report.quantity,
            report.price,
            None,
            self._clock.timestamp_ns(),
        )

    async def _modify_order(self, command: Any) -> None:
        """A demo amend on a read-back client is our own signed POST. Nautilus's reads the
        order back through the `smpGroup` parse, which fails and logs an error every amend.
        A trigger-price or `order_iv` amend still goes to Nautilus."""
        order = self._cache.order(command.client_order_id)
        if (
            not self._reads_back()
            or not getattr(self, "_is_demo", False)
            or order is None
            or order.is_closed
            or command.trigger_price is not None
            or (command.params or {}).get("order_iv") is not None
        ):
            await super()._modify_order(command)
            return
        ids = (order.strategy_id, order.instrument_id, order.client_order_id, order.venue_order_id)
        query = self._query(order.instrument_id)
        query["orderLinkId"] = order.client_order_id.value
        if command.quantity is not None:
            query["qty"] = str(command.quantity)
        if command.price is not None:
            query["price"] = str(command.price)
        try:
            body = await asyncio.to_thread(self._post, "/v5/order/amend", query, AMEND_WINDOW_MS)
        except Exception as e:  # a timed-out amend may still have been made: read it back
            await self._amended(*ids, f"amend unconfirmed: {e!r}", self._now())
            return
        code = body.get("retCode")
        reason = f"Bybit error {code}: {body.get('retMsg')}"
        if code == 0:
            made = (command.quantity or order.quantity, command.price or order.price)
            if order.is_post_only:
                # Bybit accepts an amend that would cross and then rejects the order: 8 of 888
                # demo amends on 2026-12-27. Only the read sees it; the order topic fails to parse.
                await self._amended(*ids, reason, self._now(), made=made)
                return
            self.generate_order_updated(*ids, *made, None, self._now())
            return
        if code == NO_ORDER_BY[query["category"]]:
            await self._amended(*ids, reason, self._now())
            return
        BybitExecutionClient.generate_order_modify_rejected(self, *ids, reason, self._now())

    async def _settle(self, strategy_id, instrument_id, client_order_id, placed=False) -> None:
        """What the venue holds for a submit it neither confirmed nor refused; `placed` when
        Bybit took the create. A read, failed or empty, never refuses: Bybit lists an order
        it took a second or more late. After `READS_S` the cancel in `_unread` settles it."""
        query = self._query(instrument_id)
        query["orderLinkId"] = client_order_id.value
        ids = (strategy_id, instrument_id, client_order_id)
        began, delay, waited, cancel = self._clock.timestamp(), 0.5, False, True
        while self._clock.timestamp() - began < SETTLE_S:
            rows = await self._read(query)
            if rows:
                order = self._cache.order(client_order_id)
                fills = Decimal(rows[0].get("cumExecQty") or "0")
                if not waited and order is not None and fills > order.filled_qty.as_decimal():
                    waited = True  # the fill is on the execution topic: let it land first
                elif await self._found(ids, rows[0], query):
                    return
            elif cancel and self._clock.timestamp() - began >= READS_S:
                answer = await self._unread(ids, query, placed)
                if answer:
                    return
                cancel = answer is not None
            await asyncio.sleep(delay)
            delay = min(delay * 2, 8.0)
        self._log.error(f"{client_order_id!r}: its state at Bybit is unknown after {SETTLE_S}s")

    async def _read(self, query: dict) -> list[dict] | None:
        """The order by `orderLinkId`, open or ended; None when either read fails."""
        try:
            rows = await self._rows("/v5/order/realtime", query, pages=1)
            rows = rows or await self._rows("/v5/order/history", query, pages=1)
        except Exception as e:
            self._log.warning(f"read-back of {query['orderLinkId']} failed: {e!r}")
            return None
        return [r for r in rows if r.get("orderStatus") in STATUS]

    async def _found(self, ids: tuple, row: dict, query: dict) -> bool:
        """Report what the venue holds; False to read again."""
        client_order_id = ids[2]
        order = self._cache.order(client_order_id)
        if order is None:
            return True
        if order.is_closed:
            if row["orderStatus"] in ("New", "PartiallyFilled"):
                self._log.error(f"{client_order_id!r} rests at Bybit, closed here: cancelling")
                return await self._unread(ids, query)
            return True
        if row["orderStatus"] == "Rejected":
            reason = row.get("rejectReason") or "Rejected"
            self._refuse(ids, reason, due_post_only="EC_PostOnlyWillTakeLiquidity" in reason)
            return True
        report = self._report(row, self._clock.timestamp_ns(), query.get("category"))
        if report is None:
            return False
        self._send_order_status_report(report)
        return True

    async def _unread(self, ids: tuple, query: dict, placed: bool = False) -> bool | None:
        """Fail closed: cancel by `orderLinkId`. Done once Bybit answers either way; then the
        order is reported cancelled, or refused if no fill moved it from SUBMITTED. None for a
        `placed` order with nothing open, which ended there: read on, and cancel no more."""
        strategy_id, instrument_id, client_order_id = ids
        try:
            body = await asyncio.to_thread(self._post, "/v5/order/cancel", query)
        except Exception as e:
            self._log.warning(f"cancel of unread {client_order_id!r} failed: {e!r}")
            return False
        order = self._cache.order(client_order_id)
        now = self._clock.timestamp_ns()
        if body.get("retCode") == 0:
            venue_id = VenueOrderId((body.get("result") or {}).get("orderId") or "")
            self._log.warning(f"{client_order_id!r} unread, cancelled at Bybit")
            if order is not None and order.status == OrderStatus.SUBMITTED:
                self.generate_order_accepted(
                    strategy_id, instrument_id, client_order_id, venue_id, now
                )
            if order is not None and not order.is_closed:
                self.generate_order_canceled(
                    strategy_id,
                    instrument_id,
                    client_order_id,
                    order.venue_order_id or venue_id,
                    now,
                )
            return True
        if body.get("retCode") == NO_ORDER_BY[query.get("category") or self._category()]:
            if placed:
                self._log.warning(f"{client_order_id!r} placed, not open at Bybit: reading on")
                return None
            if order is not None and order.status == OrderStatus.SUBMITTED:
                self._refuse(ids, "unread, and Bybit has no open order to cancel")
            return True
        self._log.warning(
            f"cancel of unread {client_order_id!r}: {body.get('retCode')} {body.get('retMsg')}"
        )
        return False

    def _refuse(self, ids: tuple, reason: str, due_post_only: bool = False) -> None:
        order = self._cache.order(ids[2])
        if order is None or order.status != OrderStatus.SUBMITTED:
            return
        refuse = BybitExecutionClient.generate_order_rejected
        refuse(self, *ids, reason, self._clock.timestamp_ns(), due_post_only=due_post_only)

    def _report(self, row: dict, ts: int, category: str | None = None) -> OrderStatusReport | None:
        category = category or self._category()
        try:
            instrument_id = InstrumentId(Symbol(f"{row['symbol']}-{category.upper()}"), self.venue)
            instrument = self._cache.instrument(instrument_id)
            if instrument is None:
                return None
            return order_report(row, instrument, self.account_id, ts)
        except Exception as e:
            # One row must not fail the mass status, which leaves the node unreconciled.
            self._log.warning(f"Bybit order row skipped, {_named(row, category)}: {e!r}")
            return None

    async def _rows(self, path: str, query: dict, pages: int = PAGES) -> list[dict]:
        rows: list[dict] = []
        cursor = ""
        for _ in range(pages):
            params = {"category": self._category(), "limit": "50", **query}
            if cursor:
                params["cursor"] = cursor
            result = await asyncio.to_thread(self._get, path, params)
            rows += result.get("list") or []
            cursor = result.get("nextPageCursor") or ""
            if not cursor:
                break
        return rows

    def _get(self, path: str, params: dict) -> dict:
        """A signed GET, Bybit v5, raising on any `retCode` but 0."""
        body = self._signed("GET", path, params)
        if body.get("retCode") != 0:
            raise RuntimeError(f"{path}: {body.get('retCode')} {body.get('retMsg')}")
        return body.get("result") or {}

    def _post(self, path: str, params: dict, window_ms: int = RECV_WINDOW_MS) -> dict:
        """A signed POST, Bybit v5; the whole body, `retCode` and all."""
        return self._signed("POST", path, {"category": self._category(), **params}, window_ms)

    def _signed(
        self, method: str, path: str, params: dict, window_ms: int = RECV_WINDOW_MS
    ) -> dict:
        """The key and secret are the client's own, never logged. A 10002 is retried once
        with the clock taken from Bybit."""
        for attempt in range(2):
            body = self._send(method, path, params, window_ms)
            if body.get("retCode") != 10002 or attempt:
                return body
            self._skew_ms = self._server_skew()
        return body

    def _send(self, method: str, path: str, params: dict, window_ms: int = RECV_WINDOW_MS) -> dict:
        key, secret = self._credentials()
        payload = urllib.parse.urlencode(params) if method == "GET" else json.dumps(params)
        ts = str(int(time.time() * 1000) + getattr(self, "_skew_ms", 0))
        window = str(window_ms)
        sign = hmac.new(
            secret.encode(), (ts + key + window + payload).encode(), hashlib.sha256
        ).hexdigest()
        get = method == "GET"
        request = urllib.request.Request(
            f"{self._http_client.base_url}{path}" + (f"?{payload}" if get else ""),
            data=None if get else payload.encode(),
            method=method,
            headers={
                "X-BAPI-API-KEY": key,
                "X-BAPI-TIMESTAMP": ts,
                "X-BAPI-RECV-WINDOW": window,
                "X-BAPI-SIGN": sign,
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())

    def _server_skew(self) -> int:
        """Bybit's clock less this host's, in ms, at the midpoint of the request."""
        sent = time.time()
        url = f"{self._http_client.base_url}/v5/market/time"
        with urllib.request.urlopen(url, timeout=10) as response:
            nano = int(json.loads(response.read())["result"]["timeNano"])
        return int(nano / 1e6 - (sent + time.time()) * 500)

    def _credentials(self) -> tuple[str, str]:
        """The config's, else the variables Nautilus itself reads for this network."""
        environment = _resolve_environment(self._config.environment)
        prefix = {
            nautilus_pyo3.BybitEnvironment.DEMO: "BYBIT_DEMO_",
            nautilus_pyo3.BybitEnvironment.TESTNET: "BYBIT_TESTNET_",
        }.get(environment, "BYBIT_")
        config = self._config
        key = config.api_key or os.environ.get(f"{prefix}API_KEY") or ""
        secret = config.api_secret or os.environ.get(f"{prefix}API_SECRET") or ""
        return key, secret

    async def generate_position_status_reports(self, command: Any) -> list[PositionStatusReport]:
        """On spot, `held_reports` over the wallet. The adapter reports nothing there, which
        reconciliation reads as flat, closing a held long by inference with the coins still in
        the wallet. A failure reports what the cache holds: raised, it fails the node's start.
        """
        if BybitProductType.SPOT not in self._product_types:
            return await super().generate_position_status_reports(command)
        if command.instrument_id is not None and not spot_id(command.instrument_id):
            adapter = BybitExecutionClient.generate_position_status_reports
            return await adapter(self, command)
        others = []
        if command.instrument_id is None and self._product_types != [BybitProductType.SPOT]:
            others = await self._other_positions()
        held = {
            p.instrument_id
            for p in self._cache.positions_open(venue=self.venue)
            if spot_id(p.instrument_id)
        }
        if not held:
            return others
        ts = self._clock.timestamp_ns()
        try:
            wallet = await self._wallet(held)
        except Exception as e:
            self._log.error(f"wallet read failed, reporting the cache's own positions: {e!r}")
            return agreeing(self._cache, held, self.account_id, ts) + others
        for position in stranded(self._cache, self.venue, wallet, ts):
            if (position.id, position.ts_opened) in self._written_off:
                continue
            try:
                write_off(self, position, ts)
            except Exception as e:
                self._log.error(f"{position.id}: write-off failed, left open: {e!r}")
                continue
            self._written_off.add((position.id, position.ts_opened))
            self._log.warning(
                f"{position.id}: {wallet.get(position.instrument_id)} in the wallet is dust, "
                "below what the venue will sell; closed in the cache, nothing sent"
            )
        # A write-off in flight closes the cache while the engine compares: unreported, the
        # instrument is left alone; reported either way, a fill is inferred against it.
        pending = {
            p.instrument_id
            for p in self._cache.positions_open(venue=self.venue)
            if (p.id, p.ts_opened) in self._written_off and spot_id(p.instrument_id)
        }
        reports = []
        if command.instrument_id is not None:
            held &= {command.instrument_id}
        for instrument_id in held - pending:
            try:
                reports += held_reports(
                    self._cache, self.venue, self.account_id, wallet, ts, instrument_id
                )
            except Exception as e:
                self._log.error(f"{instrument_id}: report failed, the cache's own given: {e!r}")
                reports += agreeing(self._cache, [instrument_id], self.account_id, ts)
        return reports + others

    async def _other_positions(self) -> list[PositionStatusReport]:
        """The adapter's position reports for this client's books other than spot. A failed
        read reports what the cache holds, never a partial list: an omitted perp reads as
        flat, and reconciliation would close a carry's hedge by inference."""
        reports = []
        try:
            for product_type in self._product_types:
                if product_type == BybitProductType.SPOT:
                    continue
                rows = await self._http_client.request_position_status_reports(
                    account_id=self.pyo3_account_id, product_type=product_type, instrument_id=None
                )
                reports.extend(PositionStatusReport.from_pyo3(row) for row in rows)
        except Exception as e:
            self._log.error(f"position reports beside spot failed, the cache's own given: {e!r}")
            held = {
                p.instrument_id
                for p in self._cache.positions_open(venue=self.venue)
                if not spot_id(p.instrument_id)
            }
            return agreeing(self._cache, held, self.account_id, self._clock.timestamp_ns())
        return reports

    async def _wallet(self, held: set) -> dict[Any, Decimal]:
        state = await self._http_client.request_account_state(
            account_type=BybitAccountType.UNIFIED, account_id=self.pyo3_account_id
        )
        coins = {
            b.total.currency.code: b.total.as_decimal()
            for b in AccountState.from_dict(state.to_dict()).balances
        }
        return {
            i: coins.get(self._cache.instrument(i).base_currency.code, Decimal(0)) for i in held
        }


class SpotClosingBybitLiveExecClientFactory(BybitLiveExecClientFactory):
    """`BybitLiveExecClientFactory.create`, building the client above."""

    @staticmethod
    def create(  # type: ignore[override]
        loop: asyncio.AbstractEventLoop,
        name: str,
        config: BybitExecClientConfig,
        msgbus: MessageBus,
        cache: Cache,
        clock: LiveClock,
    ) -> SpotClosingBybitExecutionClient:
        product_types = config.product_types or BYBIT_ALL_PRODUCTS
        client = get_cached_bybit_http_client(
            environment=_resolve_environment(config.environment),
            api_key=config.api_key,
            api_secret=config.api_secret,
            base_url=config.base_url_http,
            timeout_secs=None,
            max_retries=config.max_retries,
            retry_delay_ms=config.retry_delay_initial_ms,
            retry_delay_max_ms=config.retry_delay_max_ms,
            recv_window_ms=config.recv_window_ms,
            proxy_url=config.proxy_url,
        )
        provider = get_cached_bybit_instrument_provider(
            client=client,
            product_types=tuple(product_types),
            config=config.instrument_provider,
        )
        return SpotClosingBybitExecutionClient(
            loop=loop,
            client=client,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            instrument_provider=provider,
            config=config,
            name=name,
        )
