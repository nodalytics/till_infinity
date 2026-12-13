from __future__ import annotations

from typing import Any

from nautilus_trader.common.component import LiveClock
from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.config import InstrumentProviderConfig
from nautilus_trader.core.correctness import PyCondition
from nautilus_trader.model.identifiers import InstrumentId

from till_infinity.venues.deriv.common.constants import DERIV, DERIV_VENUE
from till_infinity.venues.deriv.common.symbol import deriv_symbol
from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient


class DerivInstrumentProvider(InstrumentProvider):
    """
    Loads Deriv ``active_symbols`` into Nautilus ``CurrencyPair`` / ``Cfd``
    instruments.
    """

    def __init__(
        self,
        ws_client: DerivWebSocketClient,
        clock: LiveClock,
        config: InstrumentProviderConfig | None = None,
        *,
        product_type: str = "basic",
        symbol_filter: tuple[str, ...] = (),
    ) -> None:
        super().__init__(config=config)
        self._clock = clock
        self._ws_client = ws_client
        self._product_type = product_type
        self._symbol_filter = set(symbol_filter)
        self._symbol_info: dict[str, dict[str, Any]] = {}

    async def load_all_async(self, filters: dict[str, Any] | None = None) -> None:
        if not self._ws_client.is_connected():
            await self._ws_client.connect()

        resp = await self._ws_client.send(
            {"active_symbols": "brief", "product_type": self._product_type},
        )
        if resp.get("error"):
            self._log.error(f"active_symbols error: {resp['error']}")
            return

        loaded = 0
        for sym_info in resp.get("active_symbols", []):
            symbol = sym_info.get("underlying_symbol") or sym_info.get("symbol", "")
            if not symbol:
                continue
            self._symbol_info[symbol] = sym_info
            if self._symbol_filter and symbol not in self._symbol_filter:
                continue
            instrument = parse_deriv_symbol(sym_info, DERIV_VENUE)
            if instrument is not None:
                self.add(instrument)
                loaded += 1

        self._log.info(f"Loaded {loaded} Deriv instruments")

    async def load_ids_async(
        self,
        instrument_ids: list[InstrumentId],
        filters: dict[str, Any] | None = None,
    ) -> None:
        if not instrument_ids:
            return
        for instrument_id in instrument_ids:
            PyCondition.equal(
                instrument_id.venue,
                DERIV_VENUE,
                "instrument_id.venue",
                DERIV,
            )
        if not self._symbol_info:
            await self.load_all_async(filters)
        for iid in instrument_ids:
            info = self._symbol_info.get(deriv_symbol(iid))
            if info is None:
                self._log.warning(f"Deriv symbol not found: {iid}")
                continue
            instrument = parse_deriv_symbol(info, DERIV_VENUE)
            if instrument is not None:
                self.add(instrument)

    async def load_async(
        self,
        instrument_id: InstrumentId,
        filters: dict[str, Any] | None = None,
    ) -> None:
        PyCondition.not_none(instrument_id, "instrument_id")
        PyCondition.equal(instrument_id.venue, DERIV_VENUE, "instrument_id.venue", DERIV)
        await self.load_ids_async([instrument_id], filters)

    def get_symbol_info(self, symbol: str) -> dict[str, Any] | None:
        return self._symbol_info.get(symbol)

    async def get_contracts_for(self, symbol: str) -> dict[str, Any]:
        resp = await self._ws_client.send(
            {"contracts_for": symbol, "product_type": self._product_type},
        )
        if resp.get("error"):
            self._log.error(f"contracts_for error: {resp['error']}")
            return {}
        return resp.get("contracts_for", {})

    async def get_contracts_list(self) -> list[dict[str, Any]]:
        """
        Kept for backwards-compat. Deriv no longer accepts ``contracts_list``
        — the endpoint returns ``UnrecognisedRequest``. Prefer
        ``get_contracts_for(symbol)`` which enumerates available contracts
        per underlying.
        """
        resp = await self._ws_client.send({"contracts_list": 1})
        if resp.get("error"):
            self._log.warning(
                f"contracts_list deprecated ({resp['error']}); use get_contracts_for instead",
            )
            return []
        return resp.get("contracts_list", [])

    async def get_trading_times(self, date: str = "today") -> dict[str, Any]:
        resp = await self._ws_client.send({"trading_times": date})
        if resp.get("error"):
            self._log.error(f"trading_times error: {resp['error']}")
            return {}
        return resp.get("trading_times", {})
