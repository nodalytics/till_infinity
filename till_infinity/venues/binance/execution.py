"""Nautilus's Binance execution client, reconciling a spot holding against the wallet."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
from nautilus_trader.adapters.binance.factories import BinanceLiveExecClientFactory
from nautilus_trader.adapters.binance.spot.execution import BinanceSpotExecutionClient
from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.execution.reports import PositionStatusReport

from till_infinity.venues._wallet import agreeing, held_reports


class WalletBinanceSpotExecutionClient(BinanceSpotExecutionClient):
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


class WalletBinanceLiveExecClientFactory(BinanceLiveExecClientFactory):
    """`BinanceLiveExecClientFactory.create`, with the spot client's class swapped for the
    one above: it adds a method and no state, so the adapter's construction is kept whole."""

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
        return client
