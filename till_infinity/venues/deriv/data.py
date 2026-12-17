from __future__ import annotations

import asyncio
import contextlib
import time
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
from nautilus_trader.model.data import Bar, BarType, QuoteTick
from nautilus_trader.model.enums import AggregationSource
from nautilus_trader.model.identifiers import ClientId, InstrumentId
from nautilus_trader.model.objects import Currency, Price, Quantity

from till_infinity.utils import commission
from till_infinity.venues.deriv.common.constants import DERIV_RATE_TRADING
from till_infinity.venues.deriv.common.errors import DerivNoReplyError, DerivNotSentError
from till_infinity.venues.deriv.common.symbol import deriv_instrument_id, deriv_symbol, frame_symbol
from till_infinity.venues.deriv.config import DerivDataClientConfig
from till_infinity.venues.deriv.contracts import (
    PRICE_PRECISION,
    ContractSpec,
    contract_instrument,
    spec_of,
)
from till_infinity.venues.deriv.multiplier import multipliers_listed, proposal_request
from till_infinity.venues.deriv.parsing.data import (
    NS,
    CandleCloser,
    Closed,
    bar_from_closed,
    closed_candles,
    nautilus_bar_spec_to_granularity,
    parse_tick_to_quote_tick,
    parse_tick_to_trade_tick,
)
from till_infinity.venues.deriv.providers import DerivInstrumentProvider
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

PROPOSALS_PER_MINUTE = DERIV_RATE_TRADING[1]
#: Polled quotes may use this share of Deriv's trading bucket; buys, sales and limit
#: updates draw on the same 80 a minute and must not queue behind quotes.
POLL_SHARE = 0.5


def poll_interval(polled: int, floor: float) -> float:
    """Seconds between polls of each contract, so `polled` of them stay inside their share."""
    return max(floor, polled * 60.0 / (PROPOSALS_PER_MINUTE * POLL_SHARE))


#: Candles per `ticks_history` request. The docs state no maximum; 2,000 is the cap observed.
MAX_CANDLES = 2000
#: History requests in flight at once. A node starting 55 desks asked for ~110 at once;
#: Deriv dropped the socket and every one was lost, so no desk warmed.
HISTORY_IN_FLIGHT = 4
#: A request lost to a dropped socket is asked again, after the reconnect, this many times.
HISTORY_ATTEMPTS = 3
HISTORY_TIMEOUT_SECS = 30.0
#: A candle stream sending no frame for this many of its own bars while the socket is up
#: is resubscribed; each further silent trip doubles the wait, up to `SILENT_MAX_DOUBLINGS`.
SILENT_BARS = 2
SILENT_MAX_DOUBLINGS = 5
WATCHDOG_POLL_SECS = 15.0


class DerivDataClient(LiveMarketDataClient):
    """Ticks, closed candles, and contract quotes from Deriv's public socket."""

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
            client_id=ClientId(name or config.venue.value),
            venue=config.venue,
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            instrument_provider=instrument_provider,
        )
        self._config = config
        self._venue = config.venue
        self._ws_client = ws_client
        self._ws_client.set_handler(self._handle_ws_message)
        self._ws_client.set_reconnect_handler(self._on_reconnect)

        self._quote_subs: set[InstrumentId] = set()
        self._trade_subs: set[InstrumentId] = set()
        self._tick_handles: dict[InstrumentId, str] = {}
        self._last_tick_epoch: dict[InstrumentId, int] = {}

        self._bar_handles: dict[tuple[InstrumentId, int], str] = {}
        self._bar_types: dict[tuple[InstrumentId, int], set[BarType]] = defaultdict(set)
        self._closer = CandleCloser()
        self._last_bar_ns: dict[BarType, int] = {}
        self._bar_seen: dict[tuple[InstrumentId, int], float] = {}
        self._bar_silent_trips: dict[tuple[InstrumentId, int], int] = {}
        self._watchdog_task: asyncio.Task | None = None

        self._specs: dict[InstrumentId, ContractSpec] = {}
        self._proposal_handles: dict[InstrumentId, str] = {}
        self._proposal_polls: dict[InstrumentId, asyncio.Task] = {}
        self._commission_probes: dict[InstrumentId, asyncio.Task] = {}
        self._update_instruments_task: asyncio.Task | None = None
        self._history_gate = asyncio.Semaphore(HISTORY_IN_FLIGHT)

    # -- Lifecycle ---------------------------------------------------------

    async def _connect(self) -> None:
        await self._ws_client.connect()
        await self._instrument_provider.initialize()
        self._send_all_instruments_to_data_engine()
        self._register_contracts()
        self._watchdog_task = self.create_task(self._watch_candle_streams())
        if self._config.update_instruments_interval_mins:
            self._update_instruments_task = self.create_task(
                self._update_instruments_loop(self._config.update_instruments_interval_mins),
            )

    async def _disconnect(self) -> None:
        if self._update_instruments_task:
            self._update_instruments_task.cancel()
            self._update_instruments_task = None
        if self._watchdog_task:
            self._watchdog_task.cancel()
            self._watchdog_task = None
        for task in (*self._proposal_polls.values(), *self._commission_probes.values()):
            task.cancel()
        self._proposal_polls.clear()
        self._commission_probes.clear()
        await self._ws_client.disconnect()

    async def _on_reconnect(self) -> None:
        self._log.warning("Deriv data socket reconnected; candles across the gap are backfilled")
        for instrument_id in self._quote_subs:
            self._probe_commission(instrument_id)

    def _send_all_instruments_to_data_engine(self) -> None:
        for currency in self._instrument_provider.currencies().values():
            self._cache.add_currency(currency)
        for instrument in self._instrument_provider.get_all().values():
            self._handle_data(instrument)

    async def _update_instruments_loop(self, interval_mins: int) -> None:
        while True:
            await asyncio.sleep(interval_mins * 60)
            try:
                await self._instrument_provider.initialize(reload=True)
                self._send_all_instruments_to_data_engine()
            except Exception as e:
                self._log.error(f"Instrument reload failed: {e}")

    def _register_contracts(self) -> None:
        currency = Currency.from_str(self._config.currency)
        for text in self._config.contracts:
            spec = ContractSpec.parse(text)
            instrument = contract_instrument(
                spec, self._venue, currency, self._clock.timestamp_ns()
            )
            self._specs[instrument.id] = spec
            self._handle_data(instrument)

    # -- Dispatch ----------------------------------------------------------

    def _handle_ws_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("msg_type")
        if msg.get("error"):
            return
        if msg_type == "tick":
            self._handle_tick(msg.get("tick") or {})
        elif msg_type == "ohlc":
            self._handle_ohlc(msg.get("ohlc") or {})
        elif msg_type == "proposal" and msg.get("subscription"):
            self._handle_proposal(msg)

    def _precision(self, instrument_id: InstrumentId) -> int:
        instrument = self._cache.instrument(instrument_id)
        if instrument is None:
            raise KeyError(f"no instrument {instrument_id} in the cache")
        return instrument.price_precision

    def _handle_tick(self, tick: dict[str, Any]) -> None:
        symbol = frame_symbol(tick)
        if not symbol:
            return
        instrument_id = deriv_instrument_id(symbol, self._venue)
        if instrument_id not in self._quote_subs and instrument_id not in self._trade_subs:
            return
        precision = self._precision(instrument_id)
        now = self._clock.timestamp_ns()
        if instrument_id in self._quote_subs:
            quote = parse_tick_to_quote_tick(tick, instrument_id, precision, now)
            if quote is not None:
                self._handle_data(quote)
        if instrument_id in self._trade_subs:
            epoch = int(tick.get("epoch") or 0)
            if epoch > self._last_tick_epoch.get(instrument_id, 0):
                trade = parse_tick_to_trade_tick(tick, instrument_id, precision, now)
                if trade is not None:
                    self._handle_data(trade)
                self._last_tick_epoch[instrument_id] = epoch

    def _handle_ohlc(self, ohlc: dict[str, Any]) -> None:
        with contextlib.suppress(KeyError, TypeError, ValueError):
            seen = (deriv_instrument_id(frame_symbol(ohlc), self._venue), int(ohlc["granularity"]))
            self._bar_seen[seen] = time.monotonic()
            self._bar_silent_trips.pop(seen, None)
        closed = self._closer.update(ohlc)
        if closed is None:
            return
        instrument_id = deriv_instrument_id(frame_symbol(ohlc), self._venue)
        key = (instrument_id, closed.seconds)
        if not self._bar_types.get(key):
            return
        if closed.contiguous:
            self._publish_closed(key, closed)
        else:
            self.create_task(self._backfill(key, closed))

    def _publish_closed(self, key: tuple[InstrumentId, int], closed: Closed) -> None:
        precision = self._precision(key[0])
        now = self._clock.timestamp_ns()
        for bar_type in self._bar_types[key]:
            self._publish_bar(bar_from_closed(closed, bar_type, precision, now))

    def _publish_bar(self, bar: Bar) -> None:
        """Every live bar goes through here: one at or before the last one published for
        its type was already decided on, and a rule fed it again enters again."""
        if bar.ts_event <= self._last_bar_ns.get(bar.bar_type, 0):
            return
        self._last_bar_ns[bar.bar_type] = bar.ts_event
        self._handle_data(bar)

    async def _backfill(self, key: tuple[InstrumentId, int], closed: Closed) -> None:
        """Frames were missed, so take the venue's own candles; only the newest goes live.
        The older ones fill the cache and decide nothing: a stream dead for hours returns
        hours of candles at once, each a fresh signal to a rule whose entry is in flight."""
        instrument_id, seconds = key
        resp = await self._ws_client.send(
            {
                "ticks_history": deriv_symbol(instrument_id),
                "style": "candles",
                "granularity": seconds,
                "start": closed.opened,
                "end": str(closed.next_opened - 1),
            },
            timeout=15.0,
        )
        if resp.get("error"):
            self._log.error(f"Backfill of {instrument_id} {seconds}s failed: {resp['error']}")
            return
        precision = self._precision(instrument_id)
        for bar_type in self._bar_types[key]:
            last = self._last_bar_ns.get(bar_type, 0)
            bars = closed_candles(
                resp.get("candles", []), bar_type, precision, closed.next_opened * NS
            )
            fresh = [bar for bar in bars if bar.ts_event > last]
            if not fresh:
                continue
            for bar in fresh[:-1]:
                self._cache.add_bar(bar)
            if len(fresh) > 1:
                self._log.warning(f"{len(fresh) - 1} {bar_type} bars backfilled to the cache only")
            self._publish_bar(fresh[-1])

    def _handle_proposal(self, msg: dict[str, Any]) -> None:
        handle = self._ws_client.handle_of(msg)
        for instrument_id, mine in self._proposal_handles.items():
            if mine == handle:
                self._publish_proposal(instrument_id, msg.get("proposal") or {})
                return

    def _publish_proposal(self, instrument_id: InstrumentId, proposal: dict[str, Any]) -> None:
        try:
            ask = float(proposal["ask_price"])
            payout = float(proposal["payout"])
        except (KeyError, TypeError, ValueError):
            return
        spec = self._specs[instrument_id]
        price = ask / payout if spec.fixed_payout and payout > 0 else 1.0
        stamp = int(proposal.get("spot_time") or 0) * NS or self._clock.timestamp_ns()
        px = Price(price, PRICE_PRECISION)
        size = Quantity(payout if spec.fixed_payout else ask, 2)
        self._handle_data(
            QuoteTick(
                instrument_id=instrument_id,
                bid_price=px,
                ask_price=px,
                bid_size=size,
                ask_size=size,
                ts_event=stamp,
                ts_init=self._clock.timestamp_ns(),
            ),
        )

    # -- Subscriptions -----------------------------------------------------

    async def _subscribe_quote_ticks(self, command: SubscribeQuoteTicks) -> None:
        if command.instrument_id in self._specs:
            await self._subscribe_proposals(command.instrument_id)
            return
        if spec_of(self._cache.instrument(command.instrument_id)) is not None:
            # A contract no longer configured: quoting it would open a tick stream on a
            # contract name, which Deriv refuses and which still costs one of 50 slots.
            self._log.warning(f"No quotes for {command.instrument_id}: not a configured contract")
            return
        self._quote_subs.add(command.instrument_id)
        await self._ensure_tick_stream(command.instrument_id)
        self._probe_commission(command.instrument_id)

    async def _unsubscribe_quote_ticks(self, command: UnsubscribeQuoteTicks) -> None:
        instrument_id = command.instrument_id
        if instrument_id in self._specs:
            handle = self._proposal_handles.pop(instrument_id, None)
            if handle:
                await self._ws_client.forget(handle)
            poll = self._proposal_polls.pop(instrument_id, None)
            if poll:
                poll.cancel()
            return
        self._quote_subs.discard(instrument_id)
        if instrument_id not in self._trade_subs:
            await self._drop_tick_stream(instrument_id)

    async def _subscribe_trade_ticks(self, command: SubscribeTradeTicks) -> None:
        self._trade_subs.add(command.instrument_id)
        await self._ensure_tick_stream(command.instrument_id)

    async def _unsubscribe_trade_ticks(self, command: UnsubscribeTradeTicks) -> None:
        self._trade_subs.discard(command.instrument_id)
        if command.instrument_id not in self._quote_subs:
            await self._drop_tick_stream(command.instrument_id)

    async def _ensure_tick_stream(self, instrument_id: InstrumentId) -> None:
        if instrument_id in self._tick_handles:
            return
        handle = await self._ws_client.subscribe({"ticks": deriv_symbol(instrument_id)})
        if handle:
            self._tick_handles[instrument_id] = handle
        else:
            # **Said, because a feed that was never placed reads as a quiet market.**
            # Seven hours on 2026-12-15 were spent on desks whose streams had been
            # dropped here in silence: `venue-faults-hide-below-the-strategy`.
            self._log.error(f"No tick stream for {instrument_id}: the venue placed none")

    async def _drop_tick_stream(self, instrument_id: InstrumentId) -> None:
        handle = self._tick_handles.pop(instrument_id, None)
        if handle:
            await self._ws_client.forget(handle)

    async def _subscribe_bars(self, command: SubscribeBars) -> None:
        bar_type = command.bar_type
        if bar_type.aggregation_source != AggregationSource.EXTERNAL:
            self._log.error(f"Deriv serves only EXTERNAL bars, not {bar_type}")
            return
        try:
            seconds = nautilus_bar_spec_to_granularity(bar_type.spec)
        except ValueError as e:
            self._log.error(f"Cannot subscribe {bar_type}: {e}")
            return
        key = (bar_type.instrument_id, seconds)
        self._bar_types[key].add(bar_type)
        if key in self._bar_handles:
            return
        handle = await self._ws_client.subscribe(
            {
                "ticks_history": deriv_symbol(bar_type.instrument_id),
                "style": "candles",
                "granularity": seconds,
                "end": "latest",
                "count": 1,
            },
        )
        if handle:
            self._bar_handles[key] = handle
            self._bar_seen[key] = time.monotonic()
        else:
            self._log.error(f"No candles for {bar_type}: the venue placed no stream")

    async def _watch_candle_streams(self) -> None:
        while True:
            await asyncio.sleep(WATCHDOG_POLL_SECS)
            try:
                await self._check_candle_streams(time.monotonic())
            except Exception as e:
                self._log.exception("Candle watchdog failed", e)

    async def _check_candle_streams(self, now: float) -> None:
        """Resubscribe each candle stream silent past its limit. With the socket down
        every clock restarts: the reconnect replays those streams itself."""
        connected = self._ws_client.is_connected()
        for key, handle in list(self._bar_handles.items()):
            seen = self._bar_seen.setdefault(key, now)
            if not connected:
                self._bar_seen[key] = now
                continue
            trips = self._bar_silent_trips.get(key, 0)
            limit = SILENT_BARS * key[1] * 2 ** min(trips, SILENT_MAX_DOUBLINGS)
            if now - seen <= limit:
                continue
            if trips == 0:
                self._log.warning(
                    f"Candles for {key[0]} {key[1]}s silent for {now - seen:.0f}s; resubscribing"
                )
            self._bar_silent_trips[key] = trips + 1
            self._bar_seen[key] = now
            await self._ws_client.resubscribe(handle)

    async def _unsubscribe_bars(self, command: UnsubscribeBars) -> None:
        bar_type = command.bar_type
        try:
            seconds = nautilus_bar_spec_to_granularity(bar_type.spec)
        except ValueError:
            return
        key = (bar_type.instrument_id, seconds)
        self._bar_types[key].discard(bar_type)
        if self._bar_types[key]:
            return
        self._closer.forget(deriv_symbol(bar_type.instrument_id), seconds)
        self._bar_seen.pop(key, None)
        self._bar_silent_trips.pop(key, None)
        handle = self._bar_handles.pop(key, None)
        if handle:
            await self._ws_client.forget(handle)

    def _probe_commission(self, instrument_id: InstrumentId) -> None:
        if self._config.commission_probe and instrument_id not in self._commission_probes:
            self._commission_probes[instrument_id] = self.create_task(
                self._learn_commission(instrument_id)
            )

    async def _learn_commission(self, instrument_id: InstrumentId) -> None:
        """Price one multiplier at the largest listed, so `risk` reads the commission as cost
        before any order: two requests per symbol a session, none per decision."""
        symbol = deriv_symbol(instrument_id)
        try:
            offered = await self._ws_client.send({"contracts_for": symbol})
            listed = multipliers_listed(offered.get("contracts_for") or {})
            if not listed:
                return
            m, stake = max(listed), self._config.proposal_stake
            body = proposal_request(symbol, "MULTUP", self._config.currency)
            resp = await self._ws_client.send({**body, "amount": stake, "multiplier": m})
        except (DerivNotSentError, DerivNoReplyError) as e:
            # Lost to the socket, not refused: the reconnect asks again.
            self._commission_probes.pop(instrument_id, None)
            self._log.warning(f"No commission for {instrument_id}: {e}")
            return
        if resp.get("error"):
            self._log.warning(f"No commission for {instrument_id}: {resp['error']}")
            return
        paid = float((resp.get("proposal") or {}).get("commission") or 0.0)
        commission.note(self._cache, instrument_id, commission=paid, size=stake * m)

    async def _subscribe_proposals(self, instrument_id: InstrumentId) -> None:
        if instrument_id in self._proposal_handles or instrument_id in self._proposal_polls:
            return
        spec = self._specs[instrument_id]
        body = spec.proposal(stake=self._config.proposal_stake, currency=self._config.currency)
        # A fixed-payout proposal confirms its subscription and then sends nothing
        # more; a multiplier's re-prices every tick. Measured on both sockets.
        if not spec.fixed_payout:
            handle = await self._ws_client.subscribe(body)
            if handle:
                self._proposal_handles[instrument_id] = handle
                return
        self._log.info(f"Polling {spec} every {self._poll_secs():.0f}s")
        self._proposal_polls[instrument_id] = self.create_task(
            self._poll_proposals(instrument_id, body)
        )

    async def _poll_proposals(self, instrument_id: InstrumentId, body: dict[str, Any]) -> None:
        while True:
            try:
                resp = await self._ws_client.send(body)
            except Exception as e:
                self._log.warning(f"Proposal poll for {instrument_id} failed: {e}")
            else:
                if resp.get("error"):
                    self._log.error(f"Proposal for {instrument_id} refused: {resp['error']}")
                    return
                self._publish_proposal(instrument_id, resp.get("proposal") or {})
            await asyncio.sleep(self._poll_secs())

    def _poll_secs(self) -> float:
        polled = sum(1 for spec in self._specs.values() if spec.fixed_payout) or 1
        return poll_interval(polled, self._config.proposal_poll_secs)

    # -- Requests ----------------------------------------------------------

    async def _request_instrument(self, request: RequestInstrument) -> None:
        instrument = self._cache.instrument(
            request.instrument_id
        ) or self._instrument_provider.find(
            request.instrument_id,
        )
        if instrument is None:
            self._log.error(f"Cannot find instrument for {request.instrument_id}")
            return
        self._handle_instrument(instrument, request.id, request.start, request.end, request.params)

    async def _request_instruments(self, request: RequestInstruments) -> None:
        self._handle_instruments(
            request.venue,
            list(self._instrument_provider.get_all().values()),
            request.id,
            request.start,
            request.end,
            request.params,
        )

    async def _history(self, req: dict[str, Any], what: object) -> dict[str, Any] | None:
        """A `ticks_history` call, a few in flight at a time, asked again if the socket
        dropped under it; None, logged, once every attempt is spent."""
        for attempt in range(1, HISTORY_ATTEMPTS + 1):
            async with self._history_gate:
                try:
                    return await self._ws_client.send(req, timeout=HISTORY_TIMEOUT_SECS)
                except (DerivNoReplyError, DerivNotSentError) as e:
                    lost = e
            self._log.warning(
                f"History for {what} lost ({lost}); attempt {attempt} of {HISTORY_ATTEMPTS}"
            )
            await asyncio.sleep(attempt)
        self._log.error(f"No history for {what} after {HISTORY_ATTEMPTS} attempts")
        return None

    async def _request_bars(self, request: RequestBars) -> None:
        bar_type = request.bar_type
        try:
            seconds = nautilus_bar_spec_to_granularity(bar_type.spec)
        except ValueError as e:
            self._log.error(f"Cannot request {bar_type}: {e}")
            return
        req: dict[str, Any] = {
            "ticks_history": deriv_symbol(bar_type.instrument_id),
            "style": "candles",
            "granularity": seconds,
            "end": str(int(request.end.timestamp())) if request.end else "latest",
            "count": min(request.limit or MAX_CANDLES, MAX_CANDLES),
        }
        if request.start:
            req["start"] = int(request.start.timestamp())
        resp = await self._history(req, bar_type)
        if resp is None:
            return
        if resp.get("error"):
            self._log.error(f"ticks_history error for {bar_type}: {resp['error']}")
            return
        bars = closed_candles(
            resp.get("candles", []),
            bar_type,
            self._precision(bar_type.instrument_id),
            self._clock.timestamp_ns(),
        )
        self._log.info(f"Received {len(bars)} closed {bar_type} bars", LogColor.BLUE)
        self._handle_bars(bar_type, bars, request.id, request.start, request.end, request.params)
