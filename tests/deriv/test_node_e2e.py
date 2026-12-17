"""A real `TradingNode` with both Deriv clients against a local Deriv: REST and both sockets.

The adapter's earlier tests mocked the clients and the engine, and missed that
it could not connect, that the risk engine would price a $10 stake at the
underlying's spot, and that a won contract booked a loss. These run the
factories, the engines, the cache and the portfolio for real.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from decimal import Decimal

import pytest
from aiohttp import web
from nautilus_trader.config import (
    LiveExecEngineConfig,
    LoggingConfig,
    StrategyConfig,
    TradingNodeConfig,
)
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar, BarType, QuoteTick, TradeTick
from nautilus_trader.model.enums import AccountType, OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderFilled,
    OrderModifyRejected,
    OrderRejected,
    OrderUpdated,
    PositionClosed,
    PositionOpened,
)
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, PositionId, Venue
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.trading.strategy import Strategy

from till_infinity.venues.deriv.config import (
    DerivDataClientConfig,
    DerivExecClientConfig,
    DerivInstrumentProviderConfig,
)
from till_infinity.venues.deriv.factories import (
    DerivLiveDataClientFactory,
    DerivLiveExecClientFactory,
)

from .fake_server import FakeDeriv, until

CONTRACT = "R_75:CALL:5m"
CONTRACT_ID = InstrumentId.from_str("R_75-CALL-5m.DERIV")
UNDERLYING = InstrumentId.from_str("R_75.DERIV")
BAR_TYPE = BarType.from_str("R_75.DERIV-1-MINUTE-LAST-EXTERNAL")
STAKE = Decimal("10.00")
PAYOUT = 19.5
T0 = 1_797_188_220


#: The data client prices quotes at this stake and buys go out at `STAKE`, so the
#: fake can answer each with its own proposal.
QUOTE_STAKE = 5.0

MULT = "R_75:MULTUP:x100"
MULT_ID = InstrumentId.from_str("R_75-MULTUP-x100.DERIV")


class Recorder(StrategyConfig, frozen=True):
    buy: bool = True
    order_on: str = str(CONTRACT_ID)
    quote_quantity: bool = True
    #: Buy a bracket - stop at 0.8 and target at 1.5 of the stake - instead of a plain buy.
    bracket: bool = False


class Probe(Strategy):
    """Buys one stake of the contract on its first quote, and records what the node does with it."""

    def __init__(self, config: Recorder) -> None:
        super().__init__(config)
        self.bars: list[Bar] = []
        self.quotes: list[QuoteTick] = []
        self.events: list[object] = []
        self.closed: list[dict] = []
        self.valued: list[dict] = []
        self.trades: list[TradeTick] = []

    def on_start(self) -> None:
        self.msgbus.subscribe("deriv.closed", self.closed.append)
        self.msgbus.subscribe("deriv.contract", self.valued.append)
        self.subscribe_bars(BAR_TYPE)
        self.subscribe_trade_ticks(UNDERLYING)
        self.subscribe_quote_ticks(CONTRACT_ID)
        self.subscribe_quote_ticks(MULT_ID)

    def on_trade_tick(self, tick: TradeTick) -> None:
        self.trades.append(tick)

    def on_bar(self, bar: Bar) -> None:
        self.bars.append(bar)

    def on_quote_tick(self, tick: QuoteTick) -> None:
        self.quotes.append(tick)
        if self.config.bracket and len(self.quotes) == 1:
            self.submit_order_list(
                self.order_factory.bracket(
                    InstrumentId.from_str(self.config.order_on),
                    OrderSide.BUY,
                    Quantity(STAKE, 2),
                    quote_quantity=True,
                    sl_trigger_price=Price(0.8, 4),
                    tp_price=Price(1.5, 4),
                ),
            )
        elif self.config.buy and len(self.quotes) == 1:
            order = self.order_factory.market(
                InstrumentId.from_str(self.config.order_on),
                OrderSide.BUY,
                Quantity(STAKE, 2),
                quote_quantity=self.config.quote_quantity,
            )
            self.submit_order(order)

    def on_event(self, event: object) -> None:
        self.events.append(event)

    def seen(self, kind: type) -> list:
        return [e for e in self.events if isinstance(e, kind)]

    def leg(self, order_type: OrderType):
        (order,) = [o for o in self.cache.orders(strategy_id=self.id) if o.order_type == order_type]
        return order


def _calendar(opens: str, closes: str) -> dict:
    return {
        "markets": [
            {
                "name": "Derived",
                "submarkets": [
                    {
                        "name": "Continuous Indices",
                        "symbols": [
                            {
                                "name": "Volatility 75 Index",
                                "underlying_symbol": "R_75",
                                "times": {"open": [opens], "close": [closes]},
                                "trading_days": ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
                            },
                        ],
                    },
                ],
            },
        ],
    }


def _deriv(server: FakeDeriv) -> None:
    """The replies a quiet demo account gives."""
    server.on(
        "active_symbols",
        {
            "active_symbols": [
                {
                    "underlying_symbol": "R_75",
                    "underlying_symbol_name": "Volatility 75 Index",
                    "market": "synthetic_index",
                    "pip_size": 0.0001,
                    "exchange_is_open": 1,
                    "is_trading_suspended": 0,
                },
            ],
        },
    )
    server.on(
        "balance",
        {"balance": {"balance": 10_000, "currency": "USD"}, "subscription": {"id": "bal"}},
    )
    server.on("transaction", {"subscription": {"id": "txn"}})
    server.on("portfolio", {"portfolio": {"contracts": []}})
    server.on("forget", {"forget": 1})
    server.on("time", lambda request: {"time": int(time.time())})
    server.on("trading_times", {"trading_times": _calendar("00:00:00", "23:59:59")})
    server.on("ticks_history", {"candles": [], "subscription": {"id": "candles"}})
    server.on(
        "proposal",
        lambda request: (
            {
                "proposal": {"id": "P-QUOTE", "ask_price": 2.565, "payout": 5.0, "spot_time": T0},
                **({"subscription": {"id": "prop"}} if request.get("subscribe") else {}),
            }
            if request["amount"] == QUOTE_STAKE
            else {"proposal": {"id": "P-BUY", "ask_price": 10.0, "payout": PAYOUT, "spot_time": T0}}
        ),
    )
    server.on(
        "buy",
        {"buy": {"contract_id": 555, "buy_price": 10.0, "payout": PAYOUT, "transaction_id": 1}},
    )
    server.on(
        "proposal_open_contract",
        {
            "proposal_open_contract": {"contract_id": 555, "is_sold": 0},
            "subscription": {"id": "poc"},
        },
    )


@contextlib.asynccontextmanager
async def _rest(ws_url: str):
    """The REST host: the one call trading needs is the OTP that opens its socket."""
    issued: list[str] = []

    async def otp(request: web.Request) -> web.Response:
        issued.append(request.headers.get("Authorization", ""))
        return web.json_response({"data": {"url": f"{ws_url}?otp={len(issued)}"}})

    app = web.Application()
    app.router.add_post("/trading/v1/options/accounts/{account}/otp", otp)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", issued
    finally:
        await runner.cleanup()


def _node(
    loop: asyncio.AbstractEventLoop,
    ws_url: str,
    http_url: str,
    *,
    cache=None,
    reconciliation: bool = False,
    engine: dict | None = None,
    **exec_overrides,
) -> TradingNode:
    config = TradingNodeConfig(
        trader_id="TESTER-001",
        logging=LoggingConfig(log_level="ERROR"),
        # `engine` carries any exec-engine option and wins over the named default,
        # so a caller may pass `reconciliation=` or fold it into the dict.
        exec_engine=LiveExecEngineConfig(**({"reconciliation": reconciliation} | (engine or {}))),
        **({"cache": cache} if cache is not None else {}),
        data_clients={
            "DERIV": DerivDataClientConfig(
                base_url_ws=ws_url,
                contracts=(CONTRACT, MULT),
                proposal_stake=QUOTE_STAKE,
                proposal_poll_secs=0.2,
                instrument_provider=DerivInstrumentProviderConfig(load_all=True),
                update_instruments_interval_mins=None,
            ),
        },
        exec_clients={
            "DERIV": DerivExecClientConfig(
                oauth_token="tok",
                account_id="VRTC1",
                base_url_http=http_url,
                instrument_provider=DerivInstrumentProviderConfig(load_all=True),
                **exec_overrides,
            ),
        },
        timeout_connection=10.0,
        timeout_disconnection=2.0,
        timeout_post_stop=0.5,
    )
    node = TradingNode(config=config, loop=loop)
    node.add_data_client_factory("DERIV", DerivLiveDataClientFactory)
    node.add_exec_client_factory("DERIV", DerivLiveExecClientFactory)
    node.build()
    return node


def _drive(
    body,
    *,
    strategy: Recorder | None = None,
    setup=None,
    others=(),
    engine: dict | None = None,
    **exec_overrides,
) -> None:
    """Run `body(node, probe, server, issued)` on a node with its own loop.

    `TradingNode.dispose` stops a running loop and closes a stopped one, so
    the node cannot share pytest's: it gets a loop it owns, disposed after.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    holder: dict[str, TradingNode] = {}

    async def scenario() -> None:
        async with FakeDeriv() as server, _rest(server.url) as (http_url, issued):
            _deriv(server)
            if setup is not None:
                setup(server)
            node = holder["node"] = _node(
                loop, server.url, http_url, engine=engine, **exec_overrides
            )
            probe = Probe(strategy or Recorder())
            node.trader.add_strategy(probe)
            for other in others:
                node.trader.add_strategy(other)
            task = loop.create_task(node.run_async())
            try:
                await body(node, probe, server, issued)
            finally:
                await node.stop_async()
                await asyncio.sleep(0.2)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    try:
        loop.run_until_complete(scenario())
    finally:
        if "node" in holder:
            holder["node"].dispose()
        if not loop.is_closed():
            loop.close()
        asyncio.set_event_loop(None)


def test_a_bought_contract_is_a_position_whose_pnl_is_sold_minus_bought() -> None:
    """Stake 10 buys 19.5 of payout at 10/19.5; settling for 19.5 realises +9.5, in dollars.

    Fails if the fill is priced in dollars against a 0..1 close, if the risk
    engine prices the stake at the underlying's spot, or if the close is priced
    from the transaction's `amount` (1.0 here), which Deriv does not document.
    """

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        (fill,) = probe.seen(OrderFilled)
        assert fill.instrument_id == CONTRACT_ID
        assert float(fill.last_qty) == pytest.approx(PAYOUT)
        assert float(fill.last_px) == pytest.approx(10.0 / PAYOUT, abs=1e-4)
        (buy,) = server.requests("buy")
        assert buy["buy"] == "P-BUY"
        (priced,) = [r for r in server.requests("proposal") if r["amount"] != QUOTE_STAKE]
        assert priced["amount"] == 10.0
        assert priced["underlying_symbol"] == "R_75"

        server.on(
            "proposal_open_contract",
            {
                "proposal_open_contract": {
                    "contract_id": 555,
                    "is_sold": 1,
                    "sell_price": str(PAYOUT),
                }
            },
        )
        await server.push(
            {
                "msg_type": "transaction",
                "transaction": {
                    "action": "sell",
                    "contract_id": 555,
                    "amount": 1.0,
                    "balance": 10_009.5,
                },
                "subscription": {"id": "txn"},
            },
        )
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        (closed,) = probe.seen(PositionClosed)
        assert float(closed.realized_pnl) == pytest.approx(PAYOUT - 10.0, abs=0.01)

    _drive(body)


def test_a_contract_quote_is_ask_over_payout() -> None:
    """The contract instrument quotes the proposal's price per unit of payout: 2.565 / 5."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: any(q.instrument_id == CONTRACT_ID for q in probe.quotes), 15.0)
        quote = next(q for q in probe.quotes if q.instrument_id == CONTRACT_ID)
        assert float(quote.ask_price) == pytest.approx(0.513)
        assert quote.ts_event == T0 * 1_000_000_000

    _drive(body, strategy=Recorder(buy=False))


def test_an_order_on_the_underlying_sized_as_a_stake_is_denied_with_the_reason() -> None:
    """An order on R_75 itself is traded as a multiplier, sized in R_75's units. Sized as a
    stake, the contract convention, it means nothing there, so it is denied, not sent.
    The control for the fill above."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(OrderDenied)), timeout=15.0)
        assert "in its units, not as a stake" in probe.seen(OrderDenied)[0].reason
        assert server.requests("buy") == []

    _drive(body, strategy=Recorder(order_on=str(UNDERLYING)))


def _silent_buy_with_statement(rows: list[dict]):
    def setup(server: FakeDeriv) -> None:
        server.on("buy", lambda request: None)
        server.on("statement", {"statement": {"transactions": rows}})
        server.on(
            "proposal_open_contract",
            lambda request: {
                "proposal_open_contract": {
                    "contract_id": request["contract_id"],
                    "buy_price": "10.00",
                    "payout": str(PAYOUT),
                    "is_sold": 0,
                },
                **({"subscription": {"id": "poc"}} if request.get("subscribe") else {}),
            },
        )

    return setup


def test_a_buy_with_no_reply_is_found_in_the_statement_and_filled() -> None:
    """A buy that times out may have happened; the statement says it did, so it fills."""
    row = {
        "action_type": "buy",
        "amount": -10.0,
        "contract_id": 777,
        "shortcode": f"CALL_R_75_{PAYOUT}_{T0}_{T0 + 300}_S0P_0",
        "transaction_time": T0,
    }

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(OrderFilled)), timeout=15.0)
        (fill,) = probe.seen(OrderFilled)
        assert fill.venue_order_id.value == "777"
        assert probe.seen(OrderRejected) == []

    _drive(body, setup=_silent_buy_with_statement([row]), request_timeout_secs=0.5)


def test_a_buy_with_no_reply_and_no_statement_row_is_rejected() -> None:
    """The control: with nothing in the statement the buy did not happen, and the order says so."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(OrderRejected)), timeout=15.0)
        assert "absent from the statement" in probe.seen(OrderRejected)[0].reason
        assert probe.seen(OrderFilled) == []

    _drive(body, setup=_silent_buy_with_statement([]), request_timeout_secs=0.5)


def test_a_bar_is_published_once_per_candle_and_stamped_at_its_close() -> None:
    """Deriv repeats the forming candle on every tick. Three updates of one minute and the
    first of the next must yield one bar, the first minute's last update, at its close."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(server.requests("ticks_history")), timeout=15.0)
        await asyncio.sleep(0.2)
        for epoch, open_time, close in [
            (T0 + 2, T0, "100.0"),
            (T0 + 30, T0, "101.0"),
            (T0 + 58, T0, "102.5"),
            (T0 + 61, T0 + 60, "103.0"),
        ]:
            frame = {
                "symbol": "R_75",
                "granularity": 60,
                "epoch": epoch,
                "open_time": open_time,
                "open": "100.0",
                "high": "103.0",
                "low": "99.0",
                "close": close,
            }
            await server.push(
                {"msg_type": "ohlc", "ohlc": frame, "subscription": {"id": "candles"}}
            )
        await until(lambda: bool(probe.bars), timeout=10.0)
        await asyncio.sleep(0.3)
        (bar,) = probe.bars
        assert bar.bar_type == BAR_TYPE
        assert float(bar.close) == 102.5
        assert bar.ts_event == (T0 + 60) * 1_000_000_000

    _drive(body, strategy=Recorder(buy=False))


def _candle_frame(open_time: int, close: str) -> dict:
    ohlc = {
        "symbol": "R_75",
        "granularity": 60,
        "epoch": open_time + 1,
        "open_time": open_time,
        "open": "100.0",
        "high": "110.0",
        "low": "90.0",
        "close": close,
    }
    return {"msg_type": "ohlc", "ohlc": ohlc, "subscription": {"id": "candles"}}


def _candles_with_history(server: FakeDeriv) -> None:
    """A backfill (`start` given) gets every candle in its window; a subscribe the stream."""

    def reply(request: dict) -> dict:
        if "start" not in request:
            return {"candles": [], "subscription": {"id": "candles"}}
        opens = range(int(request["start"]), int(request["end"]) + 1, 60)
        bounds = {"open": "100", "high": "110", "low": "90"}
        candles = [{"epoch": t, **bounds, "close": str(100 + (t - T0) // 60)} for t in opens]
        return {"candles": candles}

    server.on("ticks_history", reply)


def test_a_reconnect_that_redelivers_candles_reaches_on_bar_once() -> None:
    """Production: a candle stream dead across a reconnect came back with a backfill of
    every missed candle, all published live, and each desk entered once per bar in the
    same second. Only the newest backfilled candle may reach `on_bar`; the rest fill the
    cache. A re-sent older frame publishes nothing. The control: a new candle still trades."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(server.requests("ticks_history")), timeout=15.0)
        await asyncio.sleep(0.2)
        await server.push(_candle_frame(T0, "101"))
        await server.push(_candle_frame(T0 + 60, "102"))
        await until(lambda: len(probe.bars) == 1, timeout=10.0)

        await server.drop_connections()
        await until(lambda: len(server.requests("ticks_history")) >= 2, timeout=15.0)
        await asyncio.sleep(0.3)
        await server.push(_candle_frame(T0, "101"))
        await server.push(_candle_frame(T0 + 360, "107"))
        await until(lambda: len(server.requests("ticks_history")) >= 3, timeout=10.0)
        await asyncio.sleep(0.5)
        assert [b.ts_event // 1_000_000_000 - T0 for b in probe.bars] == [60, 360]
        cached = sorted(b.ts_event // 1_000_000_000 - T0 for b in node.cache.bars(BAR_TYPE))
        assert cached == [60, 120, 180, 240, 300, 360], "the gap is filled in the cache"

        await server.push(_candle_frame(T0 + 420, "108"))
        await until(lambda: len(probe.bars) == 3, timeout=10.0)
        assert probe.bars[-1].ts_event == (T0 + 420) * 1_000_000_000

    _drive(body, strategy=Recorder(buy=False), setup=_candles_with_history)


def test_the_trading_socket_opens_with_a_fresh_otp_and_the_balance_is_the_venues() -> None:
    """Trading connects through the OTP URL with the bearer token; the balance is Deriv's."""

    async def body(node, probe, server, issued) -> None:
        await until(
            lambda: node.cache.account_for_venue(UNDERLYING.venue) is not None, timeout=15.0
        )
        account = node.cache.account_for_venue(UNDERLYING.venue)
        assert float(account.balance_total().as_decimal()) == 10_000
        assert issued == ["Bearer tok"]
        assert any("otp=1" in q for q in server.query)

    _drive(body, strategy=Recorder(buy=False))


def _sold(server: FakeDeriv, sell_price: float) -> None:
    server.on(
        "proposal_open_contract",
        {
            "proposal_open_contract": {
                "contract_id": 555,
                "is_sold": 1,
                "sell_price": str(sell_price),
            }
        },
    )


async def _push_sale(server: FakeDeriv) -> None:
    await server.push(
        {
            "msg_type": "transaction",
            "transaction": {"action": "sell", "contract_id": 555, "amount": 1.0},
            "subscription": {"id": "txn"},
        },
    )


def test_a_bracket_holds_its_legs_at_the_venue_as_money_and_the_stop_fills_on_a_loss() -> None:
    """Stop 0.8 and target 1.5 of a $10 stake are a $2 stop loss and a $5 take profit.
    Settling for $7 fills the stop at 0.7 and cancels the target; P&L is -$3."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        (priced,) = [r for r in server.requests("proposal") if r["amount"] != QUOTE_STAKE]
        assert priced["limit_order"] == {"stop_loss": 2.0, "take_profit": 5.0}
        await until(lambda: probe.leg(OrderType.STOP_MARKET).status == OrderStatus.ACCEPTED, 5.0)
        assert probe.leg(OrderType.LIMIT).status == OrderStatus.ACCEPTED

        _sold(server, 7.0)
        await _push_sale(server)
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        stop = probe.leg(OrderType.STOP_MARKET)
        assert stop.status == OrderStatus.FILLED
        assert float(stop.avg_px) == pytest.approx(0.7)
        await until(lambda: bool(probe.seen(OrderCanceled)), timeout=5.0)
        assert probe.leg(OrderType.LIMIT).status == OrderStatus.CANCELED
        assert float(probe.seen(PositionClosed)[0].realized_pnl) == pytest.approx(-3.0, abs=0.01)
        assert [c["reason"] for c in probe.closed] == ["stop_loss"]

    _drive(body, strategy=Recorder(order_on=str(MULT_ID), bracket=True))


def test_moving_the_stop_resends_both_limits_and_a_refusal_comes_back_as_a_modify_rejection() -> (
    None
):
    """Trailing is `modify_order` on the stop: 0.9 is a $1 stop loss, sent with the
    unchanged $5 take profit. The venue refusing the next move is the control."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        await until(lambda: probe.leg(OrderType.STOP_MARKET).status == OrderStatus.ACCEPTED, 5.0)
        stop = probe.leg(OrderType.STOP_MARKET)
        server.on("contract_update", {"contract_update": {}})
        probe.modify_order(stop, trigger_price=Price(0.9, 4))
        await until(lambda: float(stop.trigger_price) == 0.9, 5.0)
        (update,) = server.requests("contract_update")
        assert update["contract_id"] == 555
        assert update["limit_order"] == {"stop_loss": 1.0, "take_profit": 5.0}

        server.on("contract_update", {"error": {"code": "InvalidStopLoss", "message": "too close"}})
        probe.modify_order(stop, trigger_price=Price(0.95, 4))
        await until(lambda: bool(probe.seen(OrderModifyRejected)), timeout=5.0)
        assert "InvalidStopLoss" in probe.seen(OrderModifyRejected)[0].reason
        assert float(stop.trigger_price) == 0.9
        assert probe.seen(OrderUpdated)

    _drive(body, strategy=Recorder(order_on=str(MULT_ID), bracket=True))


def test_cancelling_the_target_clears_only_the_take_profit() -> None:
    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        await until(lambda: probe.leg(OrderType.LIMIT).status == OrderStatus.ACCEPTED, 5.0)
        server.on("contract_update", {"contract_update": {}})
        probe.cancel_order(probe.leg(OrderType.LIMIT))
        await until(lambda: probe.leg(OrderType.LIMIT).status == OrderStatus.CANCELED, 5.0)
        (update,) = server.requests("contract_update")
        assert update["limit_order"] == {"stop_loss": 2.0, "take_profit": None}
        assert probe.leg(OrderType.STOP_MARKET).status == OrderStatus.ACCEPTED

    _drive(body, strategy=Recorder(order_on=str(MULT_ID), bracket=True))


def test_a_bracket_on_a_fixed_payout_contract_is_denied() -> None:
    """A CALL has no stop loss at Deriv; its expiry is its bracket. The multiplier
    bracket above is the control."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: len(probe.seen(OrderDenied)) == 3, timeout=15.0)
        assert "stop loss and take profit only on" in probe.seen(OrderDenied)[0].reason
        assert server.requests("buy") == []

    _drive(body, strategy=Recorder(bracket=True))


def test_a_buy_while_the_market_is_closed_is_rejected_with_the_reason() -> None:
    """The other tests run on an open calendar and fill; this one is closed all day."""

    def closed(server: FakeDeriv) -> None:
        server.on("trading_times", {"trading_times": _calendar("--", "--")})

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(OrderRejected)), timeout=15.0)
        assert "R_75 is closed" in probe.seen(OrderRejected)[0].reason
        assert server.requests("buy") == []

    _drive(body, setup=closed)


def test_deal_cancellation_sends_cancel_and_settles_at_its_refund() -> None:
    """A SELL with `cancel` uses deal cancellation, not a sale: $9.50 back on $10."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        server.on("cancel", {"cancel": {"contract_id": 555, "sold_for": 9.5}})
        sell = probe.order_factory.market(
            MULT_ID, OrderSide.SELL, Quantity(STAKE, 2), reduce_only=True
        )
        probe.submit_order(sell, position_id=PositionId("DERIV-555"), params={"cancel": True})
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        assert [r["cancel"] for r in server.requests("cancel")] == [555]
        assert server.requests("sell") == []
        assert float(probe.seen(PositionClosed)[0].realized_pnl) == pytest.approx(-0.5, abs=0.01)
        assert [c["reason"] for c in probe.closed] == ["cancelled"]

    _drive(body, strategy=Recorder(order_on=str(MULT_ID)))


def _timed(server: FakeDeriv, msg_type: str, replies: list[dict], at: list[float]) -> None:
    """Answer `msg_type` from `replies` in turn, the last repeating, noting when each arrived."""

    def reply(request: dict) -> dict:
        at.append(time.monotonic())
        return replies[min(len(at), len(replies)) - 1]

    server.on(msg_type, reply)


def test_a_refused_sale_comes_back_to_the_strategy_and_the_contract_stays_open() -> None:
    """Deriv refuses a sale before the contract's entry tick. The strategy must hear it,
    not wait on an order that never answers. Deal cancellation filling is the control."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        server.on(
            "sell", {"error": {"code": "InvalidtoSell", "message": "Waiting for entry tick."}}
        )
        sell = probe.order_factory.market(
            MULT_ID, OrderSide.SELL, Quantity(STAKE, 2), reduce_only=True
        )
        probe.submit_order(sell, position_id=PositionId("DERIV-555"))
        await until(lambda: bool(probe.seen(OrderRejected)), timeout=10.0)
        assert "entry tick" in probe.seen(OrderRejected)[0].reason
        assert len(server.requests("sell")) == 1
        assert probe.seen(PositionClosed) == []
        assert probe.cache.positions_open()

    _drive(body, strategy=Recorder(order_on=str(MULT_ID)))


def test_a_stop_moved_on_the_fill_is_sent_a_second_after_the_buy_and_moves_stay_in_order() -> None:
    """Deriv takes one change a second, the buy included. Two moves sent at once arrive
    a second apart, and the later one is what the venue holds."""

    buys: list[float] = []
    updates: list[float] = []

    def timed(server: FakeDeriv) -> None:
        bought = {"buy": {"contract_id": 555, "buy_price": 10.0, "payout": PAYOUT}}
        _timed(server, "buy", [bought], buys)
        _timed(server, "contract_update", [{"contract_update": {}}], updates)

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        await until(lambda: probe.leg(OrderType.STOP_MARKET).status == OrderStatus.ACCEPTED, 5.0)
        stop = probe.leg(OrderType.STOP_MARKET)
        probe.modify_order(stop, trigger_price=Price(0.85, 4))
        probe.modify_order(stop, trigger_price=Price(0.9, 4))
        await until(
            lambda: len(probe.seen(OrderUpdated)) >= 2 and float(stop.trigger_price) == 0.9, 8.0
        )
        assert updates[0] - buys[0] >= 0.95
        assert updates[1] - updates[0] >= 0.95
        sent = [r["limit_order"]["stop_loss"] for r in server.requests("contract_update")]
        assert sent == [1.5, 1.0]

    _drive(body, strategy=Recorder(order_on=str(MULT_ID), bracket=True), setup=timed)


def test_a_too_frequent_refusal_is_sent_again_once_and_then_holds() -> None:
    """The control is the `InvalidStopLoss` refusal above, which is not retried."""

    async def body(node, probe, server, issued) -> None:
        updates: list[float] = []
        too_fast = {"error": {"code": "ContractUpdateTooFrequent", "message": "one per second"}}
        _timed(server, "contract_update", [too_fast, {"contract_update": {}}], updates)
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        await until(lambda: probe.leg(OrderType.STOP_MARKET).status == OrderStatus.ACCEPTED, 5.0)
        stop = probe.leg(OrderType.STOP_MARKET)
        probe.modify_order(stop, trigger_price=Price(0.9, 4))
        await until(lambda: float(stop.trigger_price) == 0.9, 8.0)
        assert len(updates) == 2
        assert updates[1] - updates[0] >= 0.95
        assert probe.seen(OrderModifyRejected) == []

    _drive(body, strategy=Recorder(order_on=str(MULT_ID), bracket=True))


def test_a_stop_out_reaches_the_strategy_with_its_reason_and_the_order_carries_it() -> None:
    """Deriv closes a multiplier at its whole stake with no order behind it, and reports
    no reason. The strategy hears `stop_out` on the bus; the order is tagged with it."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        _sold(server, 0.0)
        await _push_sale(server)
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        (closed,) = probe.closed
        assert closed["reason"] == "stop_out"
        assert closed["position_id"] == PositionId("DERIV-555")
        assert closed["sold_for"] == 0.0
        settle = probe.cache.order(ClientOrderId("DERIV-SETTLE-555"))
        assert settle.tags == ["close:stop_out"]
        assert float(probe.seen(PositionClosed)[0].realized_pnl) == pytest.approx(-STAKE, abs=0.01)

    _drive(body, strategy=Recorder(order_on=str(MULT_ID)))


def test_a_fixed_payout_quote_keeps_arriving_because_it_is_polled_not_streamed() -> None:
    """Deriv answers a fixed-payout proposal subscription once and then goes quiet, so
    a stream would give a strategy one quote per contract, ever. The multiplier,
    whose stream does re-price, is the control: it is subscribed, not polled."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: sum(q.instrument_id == CONTRACT_ID for q in probe.quotes) >= 3, 10.0)
        call = [r for r in server.requests("proposal") if r.get("contract_type") == "CALL"]
        assert len(call) >= 3
        assert not any(r.get("subscribe") for r in call)
        mult = [r for r in server.requests("proposal") if r.get("contract_type") == "MULTUP"]
        assert [r.get("subscribe") for r in mult] == [1]

    _drive(body, strategy=Recorder(buy=False))


def test_every_tick_reaches_the_strategy_though_deriv_gives_each_the_same_id() -> None:
    """A tick's `id` is its subscription's, identical on every frame (seen on the real
    feed), so keying on it delivered the first tick and dropped the rest. The resent
    tick is the control: a repeat after a reconnect is still not delivered twice."""

    def frame(epoch: int, quote: float) -> dict:
        tick = {"symbol": "R_75", "epoch": epoch, "quote": quote, "bid": quote, "ask": quote}
        return {
            "msg_type": "tick",
            "tick": {**tick, "id": "sub-1"},
            "subscription": {"id": "sub-1"},
        }

    def ticking(server: FakeDeriv) -> None:
        server.on("ticks", frame(T0, 100.0))

    async def body(node, probe, server, issued) -> None:
        await until(lambda: len(probe.trades) == 1, timeout=15.0)
        for epoch, quote in ((T0 + 2, 101.0), (T0 + 4, 102.0), (T0 + 2, 101.0)):
            await server.push(frame(epoch, quote))
        await until(lambda: len(probe.trades) >= 3, timeout=5.0)
        await asyncio.sleep(0.3)
        assert [float(t.price) for t in probe.trades] == [100.0, 101.0, 102.0]
        assert len({t.trade_id for t in probe.trades}) == 3

    _drive(body, strategy=Recorder(buy=False), setup=ticking)


def test_a_held_contracts_value_is_published_and_a_sale_can_name_the_contract() -> None:
    """Deriv streams a held contract's bid; the node publishes it per unit of payout so a
    rule can price the sale. A SELL naming DERIV-555 sells that contract; one naming a
    contract the node does not hold (the control) is denied and sells nothing."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        await server.push(
            {
                "msg_type": "proposal_open_contract",
                "proposal_open_contract": {
                    "contract_id": 555,
                    "is_sold": 0,
                    "bid_price": "11.70",
                    "barrier": "42500.00",
                    "current_spot": "42510.00",
                    "current_spot_time": T0 + 60,
                    "date_expiry": T0 + 300,
                    "is_valid_to_sell": 1,
                },
                "subscription": {"id": "poc"},
            },
        )
        await until(lambda: bool(probe.valued), timeout=5.0)
        (update,) = probe.valued
        assert update["position_id"] == PositionId("DERIV-555")
        assert update["bid"] == pytest.approx(11.70 / PAYOUT)
        assert (update["barrier"], update["spot"], update["expiry"]) == (
            "42500.00",
            42510.0,
            T0 + 300,
        )
        assert update["sellable"] is True

        elsewhere = probe.order_factory.market(
            CONTRACT_ID, OrderSide.SELL, Quantity(PAYOUT, 2), reduce_only=True
        )
        probe.submit_order(elsewhere, position_id=PositionId("DERIV-999"))
        await until(lambda: bool(probe.seen(OrderDenied)), timeout=5.0)
        assert server.requests("sell") == []

        server.on("sell", {"sell": {"contract_id": 555, "sold_for": 11.7}})
        named = probe.order_factory.market(
            CONTRACT_ID, OrderSide.SELL, Quantity(PAYOUT, 2), reduce_only=True
        )
        probe.submit_order(named, position_id=PositionId("DERIV-555"))
        await until(lambda: bool(probe.seen(PositionClosed)), timeout=10.0)
        assert [r["sell"] for r in server.requests("sell")] == [555]

    _drive(body)


def test_the_account_is_a_margin_account_that_locks_nothing_on_top_of_derivs_balance() -> None:
    """A cash account cannot hold a currency pair or a short, so Deriv is a margin
    account. Deriv takes the stake out of the balance it streams; a Nautilus margin on
    top would count it twice, so after a buy the account locks nothing and its balance
    is Deriv's."""

    async def body(node, probe, server, issued) -> None:
        await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
        account = probe.portfolio.account(Venue("DERIV"))
        assert account.type == AccountType.MARGIN
        assert float(account.balance_locked(USD)) == 0.0
        await server.push(
            {
                "msg_type": "balance",
                "balance": {"balance": 9990.0, "currency": "USD"},
                "subscription": {"id": "bal"},
            }
        )
        await until(lambda: float(account.balance_total(USD)) == 9990.0, timeout=5.0)
        assert float(account.balance_free(USD)) == 9990.0

    _drive(body)


def test_an_unconfigured_contract_opens_no_tick_stream_on_its_name() -> None:
    """Found on tis: quoting a contract no longer configured opened a tick stream named
    after the contract, which Deriv refuses and which still took one of its 50 slots.
    The configured contract (the control) is quoted by proposal as before."""
    from till_infinity.venues.deriv.contracts import ContractSpec, contract_instrument

    async def body(node, probe, server, issued) -> None:
        await until(lambda: probe.is_running, timeout=15.0)
        stale = contract_instrument(ContractSpec.parse("R_75:CALL:15m"), Venue("DERIV"), USD, T0)
        probe.cache.add_instrument(stale)
        probe.subscribe_quote_ticks(stale.id)
        await asyncio.sleep(1.0)
        names = [r["ticks"] for r in server.requests("ticks")]
        assert stale.id.symbol.value not in names
        assert not any("-" in name for name in names)

    _drive(body, strategy=Recorder(buy=False))
