from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from nautilus_trader.cache.cache import Cache
from nautilus_trader.common.component import LiveClock, MessageBus
from nautilus_trader.common.enums import LogColor
from nautilus_trader.data.messages import (
    RequestBars,
    RequestInstrument,
    RequestInstruments,
    SubscribeBars,
    SubscribeQuoteTicks,
    SubscribeTradeTicks,
    UnsubscribeBars,
    UnsubscribeQuoteTicks,
    UnsubscribeTradeTicks,
)
from nautilus_trader.live.data_client import LiveMarketDataClient
from nautilus_trader.model.identifiers import ClientId, InstrumentId

from till_infinity.venues.deriv.common.constants import DERIV_CLIENT_ID, DERIV_VENUE
from till_infinity.venues.deriv.common.symbol import deriv_instrument_id, deriv_symbol
from till_infinity.venues.deriv.config import DerivDataClientConfig
from till_infinity.venues.deriv.parsing.data import (
    bar_type_from_granularity,
    nautilus_bar_spec_to_granularity,
    parse_candle_bar,
    parse_ohlc_stream,
    parse_tick_to_quote_tick,
    parse_tick_to_trade_tick,
)
from till_infinity.venues.deriv.providers import DerivInstrumentProvider
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient


class DerivDataClient(LiveMarketDataClient):
    """
    Live market-data client for Deriv.

    Subscribes to:
      * ``ticks`` — produces ``QuoteTick`` and ``TradeTick``.
      * ``ticks_history`` with ``style=candles`` — produces ``Bar``.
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
        config: DerivDataClientConfig,
        name: str | None,
    ) -> None:
        super().__init__(
            loop=loop,
            client_id=ClientId(name) if name else DERIV_CLIENT_ID,
            venue=DERIV_VENUE,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            instrument_provider=instrument_provider,
        )
        self._config = config
        self._ws_client = ws_client
        self._ws_client.set_handler(self._handle_ws_message)

        self._quote_subs: set[InstrumentId] = set()
        self._trade_subs: set[InstrumentId] = set()
        self._tick_sub_ids: dict[InstrumentId, str] = {}
        self._bar_sub_ids: dict[tuple[InstrumentId, int], str] = {}
        self._bar_granularities: dict[InstrumentId, set[int]] = defaultdict(set)
        self._last_tick_id: dict[InstrumentId, str] = {}
        self._update_instruments_task: asyncio.Task | None = None

        self._log.info(f"demo={config.demo}", LogColor.BLUE)
        self._log.info(f"base_url_ws={ws_client.safe_url}", LogColor.BLUE)

    async def _connect(self) -> None:
        self._log.info("Initializing Deriv instruments...")
        await self._ws_client.connect()
        await self._instrument_provider.initialize()
        self._send_all_instruments_to_data_engine()

        if self._config.update_instruments_interval_mins:
            self._update_instruments_task = self.create_task(
                self._update_instruments_loop(self._config.update_instruments_interval_mins),
            )

    async def _disconnect(self) -> None:
        if self._update_instruments_task:
            self._update_instruments_task.cancel()
            self._update_instruments_task = None
        try:
            await self._ws_client.forget_all("ticks")
            await self._ws_client.forget_all("candles")
        except Exception as e:
            self._log.debug(f"forget_all during disconnect: {e}")
        await self._ws_client.disconnect()

    def _send_all_instruments_to_data_engine(self) -> None:
        for instrument in self._instrument_provider.get_all().values():
            self._handle_data(instrument)
        for currency in self._instrument_provider.currencies().values():
            self._cache.add_currency(currency)

    async def _update_instruments_loop(self, interval_mins: int) -> None:
        try:
            while True:
                await asyncio.sleep(interval_mins * 60)
                await self._instrument_provider.initialize(reload=True)
                self._send_all_instruments_to_data_engine()
        except asyncio.CancelledError:
            pass

    # -- WebSocket dispatch ------------------------------------------------

    def _handle_ws_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("msg_type")
        try:
            if msg_type == "tick":
                self._handle_tick(msg.get("tick") or {})
            elif msg_type == "ohlc":
                self._handle_ohlc(msg.get("ohlc") or {})
        except Exception as e:
            self._log.exception(f"Error handling Deriv {msg_type}: {msg}", e)

    def _price_precision_for(self, instrument_id: InstrumentId) -> int:
        instrument = self._cache.instrument(instrument_id)
        return instrument.price_precision if instrument else 4

    def _handle_tick(self, tick: dict[str, Any]) -> None:
        symbol = tick.get("symbol")
        if not symbol:
            return
        instrument_id = deriv_instrument_id(symbol)
        precision = self._price_precision_for(instrument_id)

        if instrument_id in self._quote_subs:
            quote = parse_tick_to_quote_tick(tick, instrument_id, precision)
            if quote is not None:
                self._handle_data(quote)

        if instrument_id in self._trade_subs:
            tick_id = str(tick.get("id") or "")
            if tick_id and tick_id != self._last_tick_id.get(instrument_id):
                trade = parse_tick_to_trade_tick(tick, instrument_id, precision)
                if trade is not None:
                    self._handle_data(trade)
                self._last_tick_id[instrument_id] = tick_id

    def _handle_ohlc(self, ohlc: dict[str, Any]) -> None:
        symbol = ohlc.get("symbol")
        if not symbol:
            return
        instrument_id = deriv_instrument_id(symbol)
        precision = self._price_precision_for(instrument_id)
        bar = parse_ohlc_stream(ohlc, instrument_id, precision)
        if bar is not None:
            self._handle_data(bar)

    # -- Subscription handlers --------------------------------------------

    async def _subscribe_quote_ticks(self, command: SubscribeQuoteTicks) -> None:
        self._quote_subs.add(command.instrument_id)
        await self._ensure_tick_subscription(command.instrument_id)

    async def _unsubscribe_quote_ticks(self, command: UnsubscribeQuoteTicks) -> None:
        self._quote_subs.discard(command.instrument_id)
        if command.instrument_id not in self._trade_subs:
            await self._teardown_tick_subscription(command.instrument_id)

    async def _subscribe_trade_ticks(self, command: SubscribeTradeTicks) -> None:
        self._trade_subs.add(command.instrument_id)
        await self._ensure_tick_subscription(command.instrument_id)

    async def _unsubscribe_trade_ticks(self, command: UnsubscribeTradeTicks) -> None:
        self._trade_subs.discard(command.instrument_id)
        if command.instrument_id not in self._quote_subs:
            await self._teardown_tick_subscription(command.instrument_id)

    async def _subscribe_bars(self, command: SubscribeBars) -> None:
        instrument_id = command.bar_type.instrument_id
        granularity = nautilus_bar_spec_to_granularity(command.bar_type.spec)
        self._bar_granularities[instrument_id].add(granularity)
        await self._ensure_bar_subscription(instrument_id, granularity)

    async def _unsubscribe_bars(self, command: UnsubscribeBars) -> None:
        instrument_id = command.bar_type.instrument_id
        granularity = nautilus_bar_spec_to_granularity(command.bar_type.spec)
        self._bar_granularities[instrument_id].discard(granularity)
        sub_id = self._bar_sub_ids.pop((instrument_id, granularity), None)
        if sub_id:
            await self._ws_client.forget(sub_id)

    async def _ensure_tick_subscription(self, instrument_id: InstrumentId) -> None:
        if instrument_id in self._tick_sub_ids:
            return
        sub_id = await self._ws_client.subscribe({"ticks": deriv_symbol(instrument_id)})
        if sub_id:
            self._tick_sub_ids[instrument_id] = sub_id

    async def _teardown_tick_subscription(self, instrument_id: InstrumentId) -> None:
        sub_id = self._tick_sub_ids.pop(instrument_id, None)
        if sub_id:
            await self._ws_client.forget(sub_id)

    async def _ensure_bar_subscription(
        self,
        instrument_id: InstrumentId,
        granularity: int,
    ) -> None:
        key = (instrument_id, granularity)
        if key in self._bar_sub_ids:
            return
        sub_id = await self._ws_client.subscribe(
            {
                "ticks_history": deriv_symbol(instrument_id),
                "style": "candles",
                "granularity": granularity,
                "end": "latest",
                "count": 1,
            },
        )
        if sub_id:
            self._bar_sub_ids[key] = sub_id

    # -- Request handlers -------------------------------------------------

    async def _request_instrument(self, request: RequestInstrument) -> None:
        instrument = self._instrument_provider.find(request.instrument_id)
        if instrument is None:
            self._log.error(f"Cannot find instrument for {request.instrument_id}")
            return
        self._handle_instrument(instrument, request.id, request.start, request.end, request.params)

    async def _request_instruments(self, request: RequestInstruments) -> None:
        targets = [
            i for i in self._instrument_provider.get_all().values() if i.venue == request.venue
        ]
        self._handle_instruments(
            request.venue,
            targets,
            request.id,
            request.start,
            request.end,
            request.params,
        )

    async def _request_bars(self, request: RequestBars) -> None:
        instrument_id = request.bar_type.instrument_id
        granularity = nautilus_bar_spec_to_granularity(request.bar_type.spec)
        precision = self._price_precision_for(instrument_id)

        req: dict[str, Any] = {
            "ticks_history": deriv_symbol(instrument_id),
            "style": "candles",
            "granularity": granularity,
            "end": "latest",
            "count": request.limit or 500,
            "adjust_start_time": 1,
        }
        if request.start:
            req["start"] = int(request.start.timestamp())

        resp = await self._ws_client.send(req, timeout=15.0)
        if resp.get("error"):
            self._log.error(f"ticks_history error: {resp['error']}")
            return

        bar_type = bar_type_from_granularity(instrument_id, granularity)
        bars = [parse_candle_bar(c, bar_type, precision) for c in resp.get("candles", [])]
        self._handle_bars(
            bar_type=bar_type,
            bars=bars,
            correlation_id=request.id,
            start=request.start,
            end=request.end,
            params=request.params,
        )

    # -- Extended helpers -------------------------------------------------

    async def get_exchange_rates(self, base_currency: str = "USD") -> dict[str, Any]:
        resp = await self._ws_client.send(
            {"exchange_rates": 1, "base_currency": base_currency},
        )
        if resp.get("error"):
            self._log.error(f"exchange_rates error: {resp['error']}")
            return {}
        return resp.get("exchange_rates", {})

    async def get_asset_index(self) -> list[Any]:
        resp = await self._ws_client.send({"asset_index": 1})
        if resp.get("error"):
            self._log.error(f"asset_index error: {resp['error']}")
            return []
        return resp.get("asset_index", [])

    async def get_server_time(self) -> int:
        resp = await self._ws_client.send({"time": 1})
        return int(resp.get("time") or 0)
