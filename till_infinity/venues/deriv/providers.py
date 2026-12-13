from __future__ import annotations

from typing import Any

from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.model.identifiers import InstrumentId, Venue

from till_infinity.venues.deriv.common.symbol import deriv_symbol, frame_symbol
from till_infinity.venues.deriv.config import DerivInstrumentProviderConfig
from till_infinity.venues.deriv.parsing.instruments import parse_deriv_symbol
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient


class DerivInstrumentProvider(InstrumentProvider):
    """`active_symbols` as `CurrencyPair` (forex, crypto) and `Cfd` (everything else) on `venue`."""

    def __init__(
        self,
        ws_client: DerivWebSocketClient,
        venue: Venue,
        config: DerivInstrumentProviderConfig | None = None,
    ) -> None:
        config = config or DerivInstrumentProviderConfig()
        super().__init__(config=config)
        self._ws_client = ws_client
        self._venue = venue
        self._symbol_filter = set(config.symbol_filter)
        self._symbol_info: dict[str, dict[str, Any]] = {}

    async def load_all_async(self, filters: dict[str, Any] | None = None) -> None:
        resp = await self._ws_client.send({"active_symbols": "brief"})
        if resp.get("error"):
            raise RuntimeError(f"Deriv active_symbols refused: {resp['error']}")
        loaded = 0
        for info in resp.get("active_symbols", []):
            symbol = frame_symbol(info)
            if not symbol:
                continue
            self._symbol_info[symbol] = info
            if self._symbol_filter and symbol not in self._symbol_filter:
                continue
            instrument = parse_deriv_symbol(info, self._venue)
            if instrument is not None:
                self.add(instrument)
                loaded += 1
        missing = self._symbol_filter - set(self._symbol_info)
        if missing:
            self._log.warning(f"Deriv lists none of {sorted(missing)}")
        self._log.info(f"Loaded {loaded} Deriv instruments")

    async def load_ids_async(
        self,
        instrument_ids: list[InstrumentId],
        filters: dict[str, Any] | None = None,
    ) -> None:
        for iid in instrument_ids:
            if iid.venue != self._venue:
                raise ValueError(f"{iid} is not on venue {self._venue}")
        if not self._symbol_info:
            await self.load_all_async(filters)
        for iid in instrument_ids:
            info = self._symbol_info.get(deriv_symbol(iid))
            if info is None:
                self._log.warning(f"Deriv symbol not found: {iid}")
                continue
            instrument = parse_deriv_symbol(info, self._venue)
            if instrument is not None:
                self.add(instrument)

    async def load_async(
        self, instrument_id: InstrumentId, filters: dict[str, Any] | None = None
    ) -> None:
        await self.load_ids_async([instrument_id], filters)

    def get_symbol_info(self, symbol: str) -> dict[str, Any] | None:
        return self._symbol_info.get(symbol)

    async def get_contracts_for(self, symbol: str) -> dict[str, Any]:
        resp = await self._ws_client.send({"contracts_for": symbol})
        if resp.get("error"):
            self._log.error(f"contracts_for error: {resp['error']}")
            return {}
        return resp.get("contracts_for", {})

    async def get_trading_times(self, date: str = "today") -> dict[str, Any]:
        resp = await self._ws_client.send({"trading_times": date})
        if resp.get("error"):
            self._log.error(f"trading_times error: {resp['error']}")
            return {}
        return resp.get("trading_times", {})
