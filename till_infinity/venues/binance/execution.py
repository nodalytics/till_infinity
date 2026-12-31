"""Nautilus's Binance execution clients: spot reconciling against the wallet, and USDⓈ-M
setting each perp's margin type and leverage before an entry."""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal
from typing import Any

from nautilus_trader.adapters.binance.common.enums import BinanceErrorCode
from nautilus_trader.adapters.binance.common.symbol import BinanceSymbol
from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
from nautilus_trader.adapters.binance.factories import BinanceLiveExecClientFactory
from nautilus_trader.adapters.binance.futures.enums import BinanceFuturesMarginType
from nautilus_trader.adapters.binance.futures.execution import BinanceFuturesExecutionClient
from nautilus_trader.adapters.binance.http.error import get_binance_error_code
from nautilus_trader.adapters.binance.spot.execution import BinanceSpotExecutionClient
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.core.nautilus_pyo3 import HttpMethod
from nautilus_trader.execution.reports import PositionStatusReport

from till_infinity.utils import topics
from till_infinity.venues._wallet import agreeing, held_reports

from .._settings import env_for
from .settings import KIND


def foreign(command: Any, venue: Any) -> bool:
    """A report command naming another venue's instrument: the engine asks every client
    about a discrepancy, and Binance answers `CHIPUSDT-SPOT` with -1121 Invalid symbol."""
    iid = getattr(command, "instrument_id", None)
    return iid is not None and iid.venue != venue


class WalletBinanceSpotExecutionClient(BinanceSpotExecutionClient):
    async def generate_fill_reports(self, command: Any) -> list:
        if foreign(command, self.venue):
            return []
        return await BinanceSpotExecutionClient.generate_fill_reports(self, command)

    async def generate_position_status_reports(self, command: Any) -> list[PositionStatusReport]:
        """On spot, `held_reports` over the wallet. The adapter answers a held instrument
        with a flat report, and reconciliation offsets the owner's long with an EXTERNAL
        short. A failed read reports what the cache holds: raised, it fails the start."""
        if not self._binance_account_type.is_spot:
            return await super().generate_position_status_reports(command)
        held = {p.instrument_id for p in self._cache.positions_open(venue=self.venue)}
        if command.instrument_id is not None:
            held &= {command.instrument_id}
        if not held:
            return []
        ts = self._clock.timestamp_ns()
        try:
            wallet = await self._wallet(held)
        except Exception as e:
            self._log.error(f"wallet read failed, reporting the cache's own positions: {e!r}")
            return agreeing(self._cache, held, self.account_id, ts)
        return held_reports(self._cache, self.venue, self.account_id, wallet, ts)

    async def _wallet(self, held: set) -> dict[Any, Decimal]:
        """Free plus locked of each held pair's base coin; a coin the venue omits holds 0."""
        info = await self._spot_http_account.query_spot_account_info(recv_window=str(5000))
        coins = {b.asset: Decimal(b.free) + Decimal(b.locked) for b in info.balances}
        return {
            i: coins.get(self._cache.instrument(i).base_currency.code, Decimal(0)) for i in held
        }


def tagged(order: Any, name: str) -> str | None:
    """An order's own `<name>=<value>` tag, or None."""
    for tag in getattr(order, "tags", None) or ():
        key, _, value = str(tag).partition("=")
        if key == name:
            return value.strip()
    return None


def tagged_leverage(order: Any) -> int | None:
    """`leverage=<n>`, a whole number of at least 1; None without one or unreadable."""
    said = tagged(order, "leverage")
    try:
        return max(1, int(float(said))) if said else None
    except ValueError:
        return None


#: Binance's per-symbol margin type, by the word an entry's `margin=` tag uses.
MARGIN_TYPES = {
    "isolated": BinanceFuturesMarginType.ISOLATED,
    "cross": BinanceFuturesMarginType.CROSS,
}

#: Seconds a confirmed set is reused before the next entry sets it again: a manual change on
#: the venue is overwritten within this long.
CONFIRMED_S = 300.0

#: Errors meaning the symbol already is what was asked.
ALREADY = (BinanceErrorCode.NO_NEED_TO_CHANGE_MARGIN_TYPE,)


def brackets(rows: list[dict]) -> dict[str, list[float]]:
    """`/fapi/v1/leverageBracket` into `{symbol: [max leverage, maintenance rate]}`: bracket 1."""
    out = {}
    for row in rows:
        first = min(row.get("brackets") or (), key=lambda b: int(b["bracket"]), default=None)
        if first is not None:
            out[row["symbol"]] = [float(first["initialLeverage"]), float(first["maintMarginRatio"])]
    return out


class LeveringBinanceFuturesExecutionClient(BinanceFuturesExecutionClient):
    """Before an opening order, sets its symbol's margin type (`margin=` tag) and leverage
    (`leverage=` tag, else `TRADING_<VENUE>_LEVERAGE`); denies the order unless Binance confirms
    both. Publishes the margin mode entries get under `topics.margin_key`, and each perp's
    first-bracket leverage cap under `topics.brackets_key`, for the rules that read them."""

    async def generate_fill_reports(self, command: Any) -> list:
        if foreign(command, self.venue):
            return []
        return await BinanceFuturesExecutionClient.generate_fill_reports(self, command)

    def _get_cache_active_symbols(self) -> set[str]:
        """Binance's `ZKUSDT`, not the cache's `ZKUSDT-PERP`: the adapter adds the venue's
        symbols to these and asks `userTrades` once per entry, so a held perp's fills come
        back twice and reconciliation shadows the long with an EXTERNAL pair."""
        return {str(BinanceSymbol(s)) for s in super()._get_cache_active_symbols()}

    async def _submit_order(self, command: Any) -> None:
        order = command.order
        why = "" if order.is_reduce_only else await self._readied(order)
        if why:
            self._log.warning(f"{order.client_order_id} denied: {why}")
            self._deny_order_pre_submit(order, why)
            return
        await super()._submit_order(command)

    async def _submit_order_list(self, command: Any) -> None:
        orders = list(command.order_list.orders)
        why = ""
        for order in orders:
            if not order.is_reduce_only and not why:
                why = await self._readied(order)
        if why:
            for order in orders:
                self._deny_order_pre_submit(order, why)
            return
        await super()._submit_order_list(command)

    def _ready(self) -> dict[str, tuple[tuple[str, int], float]]:
        ready = getattr(self, "_set", None)
        if ready is None:
            ready = self._set = {}
            self._locks: dict[str, asyncio.Lock] = {}
        return ready

    async def _readied(self, order: Any) -> str:
        """Why an opening order may not go: its margin type or leverage unconfirmed; else ""."""
        word = (tagged(order, "margin") or "").lower()
        margin = MARGIN_TYPES.get(word) if word else None
        if word and margin is None:
            return f"margin mode {word!r} is not one Binance has"
        level = tagged_leverage(order) or self._leverage()
        symbol = BinanceSymbol(order.instrument_id.symbol.value)
        want = (margin.value if margin else "", level)
        ready = self._ready()
        if self._confirmed(symbol, want):
            return ""
        async with self._locks.setdefault(symbol, asyncio.Lock()):
            if self._confirmed(symbol, want):
                return ""
            # Forgotten before any change, so a set that fails half way is redone whole.
            ready.pop(symbol, None)
            if margin is not None:
                try:
                    await self._futures_http_account.set_margin_type(symbol, margin)
                except Exception as exc:
                    if get_binance_error_code(exc) not in ALREADY:
                        return f"margin type {margin.value} on {symbol} not confirmed: {exc}"
            try:
                await self._futures_http_account.set_leverage(symbol, level)
            except Exception as exc:
                return f"leverage {level}x on {symbol} not confirmed: {exc}"
            ready[symbol] = (want, time.monotonic())
        return ""

    def _confirmed(self, symbol: str, want: tuple[str, int]) -> bool:
        held = self._ready().get(symbol)
        return held is not None and held[0] == want and time.monotonic() - held[1] < CONFIRMED_S

    def _leverage(self) -> int:
        try:
            return max(1, int(env_for(self.id.value, KIND, "LEVERAGE", "1") or "1"))
        except ValueError:
            return 1

    async def _connect(self) -> None:
        self._ready().clear()
        await super()._connect()
        await self._publish_account()

    async def _publish_account(self) -> None:
        """Isolated is per symbol here, set before each entry; Multi-Assets mode refuses it."""
        try:
            multi = await self._signed("/fapi/v1/multiAssetsMargin")
            mode = "MULTI_ASSETS_MARGIN" if multi.get("multiAssetsMargin") else "ISOLATED_MARGIN"
            self._cache.add(topics.margin_key(self.id.value), mode.encode())
        except Exception as exc:
            self._log.warning(f"Binance multi-assets mode not read; perp entries rest: {exc!r}")
        try:
            caps = brackets(await self._signed("/fapi/v1/leverageBracket"))
            self._cache.add(topics.brackets_key(self.id.value), json.dumps(caps).encode())
        except Exception as exc:
            self._log.warning(f"Binance leverage brackets not read: {exc!r}")

    async def _signed(self, path: str) -> Any:
        payload = {"timestamp": str(self._clock.timestamp_ms()), "recvWindow": "5000"}
        return json.loads(await self._http_client.sign_request(HttpMethod.GET, path, payload))


class WalletBinanceLiveExecClientFactory(BinanceLiveExecClientFactory):
    """`BinanceLiveExecClientFactory.create`, with each client's class swapped for one above:
    they add methods and lazily built state, so the adapter's construction is kept whole."""

    @staticmethod
    def create(  # type: ignore[override]
        loop: asyncio.AbstractEventLoop,
        name: str,
        config: BinanceExecClientConfig,
        msgbus: MessageBus,
        cache: Cache,
        clock: LiveClock,
    ) -> Any:
        client = BinanceLiveExecClientFactory.create(loop, name, config, msgbus, cache, clock)
        if type(client) is BinanceSpotExecutionClient:
            client.__class__ = WalletBinanceSpotExecutionClient
        elif type(client) is BinanceFuturesExecutionClient:
            client.__class__ = LeveringBinanceFuturesExecutionClient
        return client
