"""The MT5 clients' behaviour, driven against a fake bridge.

`test_mt5_venue.py` covers the conversions and says the clients need a
kernel. They do not need a whole node: a `MessageBus`, a `Cache` and a clock
from Nautilus's own test kit are enough to construct the real clients, and the
engines' endpoints can be registered on the bus to capture what a client sends
them. So these tests run the real `MT5DataClient` and `MT5ExecutionClient`,
with `Bridge` replaced by `FakeBridge`.

**Nothing here assigns a method onto a framework class.** The one thing
replaced is `client._bridge`, which is an attribute this venue defines for
itself. `publish_data_dict` is the reason: assigning a name that Nautilus does
not have *creates* it, so the test passes against an API that does not exist.
Where a test is about a name the framework calls, it asserts the name against
the framework's own class.

Most of the cases below began as `xfail(strict=True)` tests for defects found
while writing the first version of this file: the reconciliation hooks were
named `_generate_*` (the framework awaits `generate_*`), a position report
called `OrderSide.to_position_side()`, `generate_order_filled` was called
without `trade_id`, the execution client's provider was never loaded, and
modify/cancel never told the engine what happened. They are ordinary tests now;
the docstrings say which bug put each one here.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.data.messages import (
    RequestBars,
    SubscribeBars,
    SubscribeQuoteTicks,
    UnsubscribeBars,
    UnsubscribeQuoteTicks,
)
from nautilus_trader.execution.messages import (
    CancelOrder,
    GenerateFillReports,
    GenerateOrderStatusReport,
    GenerateOrderStatusReports,
    GeneratePositionStatusReports,
    ModifyOrder,
    QueryOrder,
    SubmitOrder,
)
from nautilus_trader.live.data_client import LiveMarketDataClient
from nautilus_trader.live.execution_client import LiveExecutionClient
from nautilus_trader.model.data import Bar, BarType, QuoteTick
from nautilus_trader.model.enums import OrderSide, OrderStatus, PositionSide
from nautilus_trader.model.events import (
    OrderAccepted,
    OrderCanceled,
    OrderCancelRejected,
    OrderFilled,
    OrderModifyRejected,
    OrderRejected,
    OrderUpdated,
)
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    InstrumentId,
    PositionId,
    Venue,
    VenueOrderId,
)
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.stubs.component import TestComponentStubs
from nautilus_trader.test_kit.stubs.identifiers import TestIdStubs

from till_infinity.utils import topics
from till_infinity.utils.topics import VENUE_TRADING
from till_infinity.venues.mt5.bridge import Bridge, BridgeError
from till_infinity.venues.mt5.config import MT5DataClientConfig, MT5ExecClientConfig
from till_infinity.venues.mt5.data import (
    QUOTE_SOURCES,
    MT5DataClient,
    _milliseconds,
    feed_reading,
)
from till_infinity.venues.mt5.execution import MT5ExecutionClient, ReconciliationError
from till_infinity.venues.mt5.factories import MT5LiveDataClientFactory, MT5LiveExecClientFactory
from till_infinity.venues.mt5.providers import MT5InstrumentProvider
from till_infinity.venues.mt5.redact import redact

VENUE = Venue("MT5")
EURUSD_ID = InstrumentId.from_str("EURUSD.MT5")
MAGIC = 777_701

#: A magic that is **not** this desk's, for the tests that need one.
#:
#: `MAGIC + 1` used to serve and no longer can: since `magic_for` was wired on
#: 2026-11-20, every rule stamps its own offset inside a 1,000-wide band from
#: the base, so `777702` is this desk's `level-scalp` rather than a stranger's.
#: `_ours` tests the band for that reason, and a test that wants a foreign row
#: has to go outside it - which is also what a human's order looks like, since
#: the terminal stamps `0` on anything placed by hand.
FOREIGN_MAGIC = MAGIC + 1_000

#: What the terminal says about EURUSD: `digits`, `volume_step` and the
#: currencies are what the provider builds an instrument from.
EURUSD_INFO: dict[str, Any] = {
    "digits": 5,
    "volume_step": 0.01,
    "volume_min": 0.01,
    "volume_max": 100.0,
    "currency_base": "EUR",
    "currency_profit": "USD",
    "bid": 1.08500,
    "ask": 1.08512,
}

#: What `GET /symbols/ticks/{symbol}` answers: the latest tick, with a time.
#:
#: Separate from `EURUSD_INFO` because they are different objects.
#: `symbol_info` is the symbol's *specification*, and its bid/ask is a snapshot
#: the terminal refreshes on its own terms - measured frozen across eight reads
#: three seconds apart on 2026-11-04, while this route moved on every one.
EURUSD_TICK: dict[str, Any] = {
    "bid": 1.08500,
    "ask": 1.08512,
    "time_msc": 1_700_000_000_000,
}


# ──── the fake bridge ────


#: What the bridge returns when the terminal took a modify or a cancel.
DONE_ENVELOPE = {"success": True, "result": {"retcode": 10009}}


class FakeBridge:
    """The same async surface as `Bridge`, returning canned JSON.

    Every call is recorded as `(method, args, kwargs)` so a test can assert on
    the exact thing sent. A response may be a value, or an exception instance,
    which is raised instead - how a bridge that is down or refusing is made.
    """

    def __init__(self, **responses: Any) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.opened = False
        self.closed = False
        self.responses: dict[str, Any] = {
            "ping": True,
            "account": {"login": 5042, "equity": 10_000.0},
            "symbols": ["EURUSD"],
            "symbol_info": EURUSD_INFO,
            "bars": [],
            "ticks": [],
            #: The latest single tick, which is what the quote poll samples.
            #: `symbol_info`'s bid/ask is a frozen specification snapshot.
            "tick": dict(EURUSD_TICK),
            "positions": [],
            "pending": [],
            "deals": [],
            #: A terminal that will take an order. `trade_allowed` here is the
            #: **terminal's** AutoTrading flag, not the account's permission -
            #: the two share a name and only this one decides a fill.
            "terminal_info": {"connected": True, "trade_allowed": True, "build": 6230},
            "can_trade": True,
            "order": {"success": True, "result": {"retcode": 10009, "order": 55}},
            "modify": DONE_ENVELOPE,
            "modify_order": DONE_ENVELOPE,
            "close_position": {},
            "cancel": DONE_ENVELOPE,
            #: One entry per connection: frames to deliver, then either an
            #: exception (the connection drops) or the end of the list (it
            #: stays open and quiet, as a live socket does).
            "stream": [],
        }
        self.responses.update(responses)

    def _answer(self, name: str, args: tuple, kwargs: dict) -> Any:
        self.calls.append((name, args, kwargs))
        answer = self.responses[name]
        if callable(answer):
            answer = answer(*args, **kwargs)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def called(self, name: str) -> list[tuple[tuple, dict]]:
        return [(a, k) for n, a, k in self.calls if n == name]

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.closed = True

    async def ping(self) -> bool:
        return self._answer("ping", (), {})

    async def account(self) -> dict:
        return self._answer("account", (), {})

    async def terminal_info(self) -> dict:
        return self._answer("terminal_info", (), {})

    async def can_trade(self) -> bool:
        return self._answer("can_trade", (), {})

    async def symbols(self) -> list[str]:
        return self._answer("symbols", (), {})

    async def symbol_info(self, symbol: str) -> dict:
        return self._answer("symbol_info", (symbol,), {})

    async def tick(self, symbol: str) -> dict:
        return self._answer("tick", (symbol,), {})

    async def calc_profit(
        self, action: str, symbol: str, volume: float, price_open: float, price_close: float
    ) -> float:
        return self._answer("calc_profit", (action, symbol, volume, price_open, price_close), {})

    async def bars(self, symbol: str, timeframe: str, count: int, start: int = 0) -> list[dict]:
        return self._answer("bars", (symbol, timeframe), {"count": count, "start": start})

    async def ticks(self, symbol: str, start: int, end: int) -> list[dict]:
        return self._answer("ticks", (symbol, start, end), {})

    async def stream(self, symbols: list[str]):
        self.calls.append(("stream", (list(symbols),), {}))
        connections = self.responses["stream"]
        index = len(self.called("stream")) - 1
        frames = connections[index] if index < len(connections) else []
        for frame in frames:
            if isinstance(frame, BaseException):
                raise frame
            yield frame
        await asyncio.sleep(3600)

    async def positions(self) -> list[dict]:
        return self._answer("positions", (), {})

    async def pending(self) -> list[dict]:
        return self._answer("pending", (), {})

    async def deals(self, start: int, end: int) -> list[dict]:
        return self._answer("deals", (start, end), {})

    async def order(self, body: dict) -> dict:
        return self._answer("order", (body,), {})

    async def modify_order(self, ticket: int, price: float) -> dict:
        return self._answer("modify_order", (ticket, price), {})

    async def modify(self, ticket: int, stop: float, target: float = 0.0) -> dict:
        return self._answer("modify", (ticket, stop, target), {})

    async def close_position(self, ticket: int, volume: float | None = None) -> dict:
        return self._answer("close_position", (ticket, volume), {})

    async def cancel(self, ticket: int) -> dict:
        return self._answer("cancel", (ticket,), {})


#: The transport underneath; the fake replaces the verbs above it.
PLUMBING = {"get", "post", "delete"}

#: Defined on the fake ahead of the transports, for the push path. `stream` is
#: an async generator, which `iscoroutinefunction` does not see, so it is
#: checked by its own test below.
STREAMING = {"stream", "modify_order"}


def _public_coroutines(cls: type) -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(fn)
        for name, fn in inspect.getmembers(cls, inspect.iscoroutinefunction)
        if not name.startswith("_") and name not in PLUMBING
    }


def test_the_fake_bridge_has_the_surface_of_the_real_one():
    """A fake that drifts from `Bridge` passes tests for a client that cannot run.

    The `publish_data_dict` lesson, one level down: a stub proves nothing about
    a name or a signature unless something compares it to the thing it stands
    in for. Both directions, so a new `Bridge` method also fails here until the
    fake learns it.
    """
    # `get`/`post`/`put`/`delete` are the real client's HTTP plumbing, not the
    # transport surface a client calls - a fake answers the named methods
    # instead, so it has no reason to carry them.
    plumbing = {"get", "post", "put", "delete"}
    real, fake = _public_coroutines(Bridge), _public_coroutines(FakeBridge)
    assert set(fake) - STREAMING - plumbing == set(real) - STREAMING - plumbing
    for name, signature in real.items():
        if name in plumbing or name in STREAMING:
            continue
        assert list(fake[name].parameters) == list(signature.parameters), name


# ──── the rig ────


def test_a_transport_that_streams_does_so_with_the_signature_the_client_calls():
    """`stream(symbols)` is the contract between `data.py` and a transport.

    Every push test below runs against `FakeBridge.stream`, so the thing worth
    holding is that a real transport's `stream` takes what the fake takes. The
    emptiness check is the point of the first assertion: this test used to
    skip when no transport defined the method, which meant deleting
    `Bridge.stream` would have turned the whole push contract green by
    reporting itself as not applicable yet.

    Which transports have one is `test_mt5_transport.py`'s question - `Proxy`
    deliberately has none - so this asserts only that somebody does.
    """
    from till_infinity.venues.mt5.proxy import Proxy

    expected = list(inspect.signature(FakeBridge.stream).parameters)
    present = [cls for cls in (Bridge, Proxy) if "stream" in vars(cls)]
    assert present, "no transport defines stream, so the signature check below is vacuous"
    for cls in present:
        assert list(inspect.signature(cls.stream).parameters) == expected, cls.__name__
        assert inspect.isasyncgenfunction(cls.stream), cls.__name__


def test_a_transport_that_moves_a_resting_order_does_so_with_the_signature_the_client_calls():
    """`modify_order(ticket, price)` is the contract `execution.py` calls.

    A resting order is moved by `PUT /orders/{ticket}`, not by the position
    route, and the two routes take different arguments - so a signature that
    drifts from the fake's is a modify that silently sends a stop where a
    price belongs.

    Asserted rather than skipped for the reason given above: a guard that
    tolerates nothing being present cannot fail when something is removed.
    """
    from till_infinity.venues.mt5.proxy import Proxy

    expected = list(inspect.signature(FakeBridge.modify_order).parameters)
    present = [cls for cls in (Bridge, Proxy) if "modify_order" in vars(cls)]
    assert present, "no transport defines modify_order, so there is nothing to hold"
    for cls in present:
        assert list(inspect.signature(cls.modify_order).parameters) == expected, cls.__name__


class Rig:
    """A real client on a real bus, with the engines' endpoints captured."""

    def __init__(self, client: Any, bridge: FakeBridge, bus: Any, clock: Any) -> None:
        self.client, self.bridge, self.bus, self.clock = client, bridge, bus, clock
        self.processed: list[Any] = []
        self.reports: list[Any] = []
        self.responses: list[Any] = []

    def events(self, kind: type) -> list[Any]:
        return [e for e in self.processed if isinstance(e, kind)]

    def published(self, kind: type) -> list[Any]:
        return [e for e in self.processed if isinstance(e, kind)]


def _capture(bus: Any, rig: Rig) -> None:
    bus.register(endpoint="ExecEngine.process", handler=rig.processed.append)
    bus.register(endpoint="DataEngine.process", handler=rig.processed.append)
    bus.register(endpoint="DataEngine.response", handler=rig.responses.append)
    bus.register(endpoint="ExecEngine.reconcile_execution_report", handler=rig.reports.append)


def _eurusd() -> Any:
    """EURUSD as the provider builds it from the terminal's own numbers.

    Not `TestInstrumentProvider.default_fx_ccy`, whose size precision is 0: it
    would round every 0.5 lot to nothing and pass for the wrong reason.
    """
    return MT5InstrumentProvider(FakeBridge(), VENUE)._build(EURUSD_ID, EURUSD_INFO)


class StreamingDataConfig(MT5DataClientConfig, frozen=True):
    """The config the streaming options will live on.

    `config.py` is owned elsewhere, so the three fields `data.py` reads with a
    default are declared here by subclassing - a real pydantic field, not an
    attribute assigned onto a framework object.
    """

    quote_source: str = "poll"
    reconnect_seconds: float = 0.01
    server_offset_seconds: int = 0


def make_data(bridge: FakeBridge | None = None, **config: Any) -> Rig:
    bridge = bridge or FakeBridge()
    config.setdefault("poll_seconds", 0.01)
    clock, bus, cache = (
        TestComponentStubs.clock(),
        TestComponentStubs.msgbus(),
        TestComponentStubs.cache(),
    )
    provider = MT5InstrumentProvider(bridge, VENUE, symbols=("EURUSD",))
    client = MT5DataClient(
        asyncio.get_running_loop(),
        ClientId("MT5"),
        VENUE,
        bus,
        cache,
        clock,
        provider,
        StreamingDataConfig(**config),
    )
    client._bridge = bridge
    rig = Rig(client, bridge, bus, clock)
    _capture(bus, rig)
    return rig


def make_exec(bridge: FakeBridge | None = None, loaded: bool = True, **config: Any) -> Rig:
    bridge = bridge or FakeBridge()
    clock, bus, cache = (
        TestComponentStubs.clock(),
        TestComponentStubs.msgbus(),
        TestComponentStubs.cache(),
    )
    provider = MT5InstrumentProvider(bridge, VENUE)
    if loaded:
        provider.add(_eurusd())
    client = MT5ExecutionClient(
        asyncio.get_running_loop(),
        ClientId("MT5"),
        VENUE,
        bus,
        cache,
        clock,
        provider,
        MT5ExecClientConfig(**config),
    )
    client._bridge = bridge
    client._set_account_id(AccountId("MT5-5042"))
    rig = Rig(client, bridge, bus, clock)
    _capture(bus, rig)
    return rig


async def until(condition, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the condition")
        await asyncio.sleep(0.005)


async def stop(rig: Rig) -> None:
    """Cancel whatever the client left running, as a node's shutdown would."""
    client = rig.client
    for task in list(getattr(client, "_pollers", {}).values()):
        task.cancel()
    await client.cancel_pending_tasks()


def subscribe_quotes() -> SubscribeQuoteTicks:
    return SubscribeQuoteTicks(EURUSD_ID, ClientId("MT5"), VENUE, UUID4(), time.time_ns())


def unsubscribe_quotes() -> UnsubscribeQuoteTicks:
    return UnsubscribeQuoteTicks(EURUSD_ID, ClientId("MT5"), VENUE, UUID4(), time.time_ns())


def minute_bars() -> BarType:
    return BarType.from_str("EURUSD.MT5-1-MINUTE-LAST-EXTERNAL")


def subscribe_bars(bar_type: BarType) -> SubscribeBars:
    return SubscribeBars(bar_type, ClientId("MT5"), VENUE, UUID4(), time.time_ns())


def unsubscribe_bars(bar_type: BarType) -> UnsubscribeBars:
    return UnsubscribeBars(bar_type, ClientId("MT5"), VENUE, UUID4(), time.time_ns())


# ──── the names the framework calls ────


class TestTheVenueOverridesNamesNautilusActuallyCalls:
    """A hook with a plausible name that nothing calls is dead code that passes.

    `test_nautilus_api.py` sweeps `self.x()` calls. This is the other
    direction: the methods the venue *defines* in order to be called. The
    reconciliation reports are the case that put it here - the framework calls
    `generate_position_status_reports`, and the venue defined
    `_generate_position_status_reports`, so on a live node the framework's
    version raised `NotImplementedError` and the desk's open positions were
    never reconciled.
    """

    HOOK_PREFIXES = (
        "_subscribe",
        "_unsubscribe",
        "_request",
        "_submit",
        "_modify",
        "_cancel",
        "_query",
        "_batch",
        "_connect",
        "_disconnect",
        "_generate",
    )

    @pytest.mark.parametrize(
        ("cls", "base"),
        [
            (MT5DataClient, LiveMarketDataClient),
            (MT5ExecutionClient, LiveExecutionClient),
        ],
    )
    def test_every_hook_shaped_method_exists_on_the_framework_base(self, cls, base):
        stray = [
            name
            for name, member in vars(cls).items()
            if name.startswith(self.HOOK_PREFIXES)
            and inspect.isfunction(member)
            and not hasattr(base, name)
        ]
        assert not stray, f"{cls.__name__} defines hooks {base.__name__} never calls: {stray}"

    @pytest.mark.parametrize(
        "name",
        [
            "generate_order_status_report",
            "generate_order_status_reports",
            "generate_fill_reports",
            "generate_position_status_reports",
        ],
    )
    def test_the_reconciliation_reports_are_overridden_under_the_name_nautilus_calls(self, name):
        """These are what `generate_mass_status` awaits, with no underscore."""
        assert hasattr(LiveExecutionClient, name)
        assert name in vars(MT5ExecutionClient), (
            f"{name} falls through to the framework's NotImplementedError"
        )

    # **`test_the_event_generators_the_client_calls_exist_on_the_framework`
    # went as a duplicate.** It was a hand-kept roster of twelve framework
    # names behind bare `hasattr`, and
    # `test_nautilus_api.test_nothing_calls_a_nautilus_method_that_does_not_exist`
    # already resolves `MT5ExecutionClient` and `MT5DataClient` against these
    # same two bases and checks every `self.x()` call in them - so eleven of
    # the twelve were covered automatically, by a check that cannot go stale.
    # The twelfth, `_send_order_status_report`, is called nowhere in the tree,
    # and a list entry for a method we do not use protects nothing. What the
    # roster could not do is check a *signature*, which is the mistake this
    # venue actually made, and the test below does that.

    def test_generate_order_filled_is_called_by_keyword_with_every_required_argument(self):
        """The positional call left out `trade_id` and shifted the rest.

        The signature has `trade_id` between `venue_position_id` and
        `order_side`; the call skipped it, so every later argument landed one
        slot early and every successful fill raised `TypeError`. By keyword,
        the same mistake is a named error - and this binds the call's keywords
        against the real signature, so a renamed parameter fails here first.
        """
        import ast
        import textwrap

        source = textwrap.dedent(inspect.getsource(MT5ExecutionClient._fill))
        call = next(
            n
            for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "generate_order_filled"
        )
        assert call.args == [], "positional arguments are how this shifted"
        signature = inspect.signature(LiveExecutionClient.generate_order_filled)
        signature.bind(None, **{k.arg: None for k in call.keywords})


# ──── refusals ────


class TestWhatThisVenueCannotDoStaysRefused:
    """MT5 has no order book and no trade ticks.

    **It does have brackets, and this list used to say it did not.** That
    sentence was the reason the desk could not trade: `_submit_order_list`
    sat in `EXEC_REFUSALS`, every strategy here submits an entry with a stop
    and a target as an OTO list, and so every order died in the venue with
    `NotImplementedError`. A stop and a target are `sl` and `tp` on an MT5
    order - fields this very client already sends in `_submit_order` and
    already changes in `_modify_order`. The premise was wrong, and a test
    pinned it in place.

    A client that returns quietly from `subscribe_trade_ticks` is worse than one
    that refuses it, because the strategy believes it is subscribed and sees
    nothing. So each of these is asserted twice: the venue has not overridden
    it, and the inherited hook still raises. If someone "implements" one as a
    no-op, the first assertion catches it.
    """

    DATA_REFUSALS = (
        "_subscribe_order_book_deltas",
        "_subscribe_order_book_depth",
        "_subscribe_trade_ticks",
        "_subscribe_mark_prices",
        "_subscribe_index_prices",
        "_subscribe_funding_rates",
        "_request_trade_ticks",
    )
    EXEC_REFUSALS = ("_batch_cancel_orders",)

    @pytest.mark.parametrize("name", DATA_REFUSALS)
    async def test_the_data_client_refuses(self, name):
        rig = make_data()
        assert name not in vars(MT5DataClient)
        with pytest.raises(NotImplementedError):
            await getattr(rig.client, name)(None)

    @pytest.mark.parametrize("name", EXEC_REFUSALS)
    async def test_the_exec_client_refuses(self, name):
        rig = make_exec()
        assert name not in vars(MT5ExecutionClient)
        with pytest.raises(NotImplementedError):
            await getattr(rig.client, name)(None)


class TestTheFeedWatchdog:
    """**The fault this reports was silent for a week.**

    On 2026-11-04 the desk subscribed to seven symbols, logged `Connected` and
    `loaded 725 instruments`, and then printed **nothing at all** for half an
    hour. The bridge's own request counters showed no traffic from it and the
    journal had recorded no decision since 2026-10-28. The poll loops are
    `while True` with `except Exception -> log.warning`, so a *failing* loop
    would have been loud - what is silent is a loop body that never runs, and
    nothing told that apart from a quiet market.

    `feed_reading` is asserted rather than the log call: the Cython `Logger`
    has read-only attributes, and the **wording is the diagnostic** anyway.
    """

    def counts(self, **over: int) -> dict[str, int]:
        base = dict.fromkeys(
            (
                "quote_polls",
                "quote_replies",
                "quotes",
                "quote_failures",
                "bar_polls",
                "bar_replies",
                "bars",
                "bar_failures",
            ),
            0,
        )
        return base | over

    async def test_a_fresh_client_has_counted_nothing(self):
        """`polls=0` and `polls=9000 published=0` are different faults - the
        first a task that is not executing, the second the bridge or the parse
        giving nothing back. One counter could not say which, and that
        ambiguity is why a week of silence read as a quiet market."""
        rig = make_data()
        assert rig.client._counts == self.counts()

    async def test_a_working_poll_increments_attempt_reply_and_publish(self):
        """**The control.** Without it, "the counters catch a dead loop" is
        indistinguishable from "the counters are always zero"."""
        rig = make_data(FakeBridge(tick={**EURUSD_TICK, "bid": 1.1, "ask": 1.1002}))
        await rig.client._connect()
        task = rig.client.create_task(rig.client._poll_quotes(EURUSD_ID))
        for _ in range(50):
            if rig.client._counts["quotes"]:
                break
            await asyncio.sleep(0.02)
        task.cancel()

        counts = rig.client._counts
        assert counts["quote_polls"] > 0, "the loop never attempted a poll"
        assert counts["quote_replies"] > 0, "the bridge never answered"
        assert counts["quotes"] > 0, "nothing was handed to the engine"
        assert counts["quote_failures"] == 0
        await rig.client._disconnect()

    def test_nothing_published_with_no_polls_blames_the_tasks(self):
        """The line must name which of the two it is.

        A reader at 3am gets one line. "Nothing published" sends them to the
        market; "no poll has run at all" sends them to the tasks, which is
        where the fault was.
        """
        line, fault = feed_reading(7, self.counts())

        assert fault is True
        assert "nothing published" in line
        assert "No poll has run at all" in line, f"it must name the tasks: {line!r}"
        assert "quote_polls=0" in line, "the counters belong in the line"

    def test_polls_that_return_nothing_blame_the_bridge(self):
        """The other branch, so the message cannot be a constant."""
        line, fault = feed_reading(7, self.counts(quote_polls=9000, quote_replies=9000))

        assert fault is True
        assert "the bridge or the parse is giving" in line
        assert "No poll has run at all" not in line

    def test_a_publishing_feed_is_not_a_fault(self):
        """**The second control, and the one that keeps this usable.**

        A watchdog that fires on a healthy desk gets muted, which is how
        `status.py`'s own check lost its value three times over.
        """
        line, fault = feed_reading(7, self.counts(quote_polls=10, quote_replies=10, quotes=10))

        assert fault is False
        assert "7 subscribed" in line

    def test_a_bar_only_feed_counts_as_publishing(self):
        """A 15-minute desk can hold no quotes and still be working."""
        _, fault = feed_reading(7, self.counts(bar_polls=3, bar_replies=3, bars=1))

        assert fault is False

    def test_no_subscriptions_is_nothing_to_report(self):
        """A node that subscribed to nothing cannot have a late feed."""
        line, fault = feed_reading(0, self.counts())

        assert line is None
        assert fault is False


# ──── data: lifecycle ────


class TestDataConnect:
    """`connected` has to mean the bridge answered.

    The deploys of 2026-10-09 were reported up while running none of the code
    they claimed, because every check read our own side. So connecting is
    asserted against the failure modes: bridge down, bridge refusing.
    """

    async def test_connecting_pings_and_loads_and_publishes_the_instruments(self):
        rig = make_data()
        await rig.client._connect()
        assert rig.bridge.opened
        assert rig.bridge.called("ping")
        published = [e for e in rig.processed if type(e).__name__ == "CurrencyPair"]
        assert [i.id for i in published] == [EURUSD_ID]
        assert published[0].price_precision == 5
        assert published[0].size_precision == 2

    async def test_a_bridge_that_answers_false_is_not_connected(self):
        rig = make_data(FakeBridge(ping=False))
        with pytest.raises(ConnectionError, match="did not answer"):
            await rig.client._connect()

    async def test_a_bridge_that_is_down_raises_rather_than_connecting(self):
        rig = make_data(FakeBridge(ping=httpx.ConnectError("refused")))
        with pytest.raises(ConnectionError, match="refused"):
            await rig.client._connect()

    async def test_a_failed_connect_leaves_the_client_disconnected(self):
        """Through the framework's `connect()`, which swallows and logs."""
        rig = make_data(FakeBridge(ping=False))
        rig.client.connect()
        await asyncio.sleep(0.1)
        assert not rig.client.is_connected
        await stop(rig)

    async def test_a_good_connect_marks_the_client_connected(self):
        rig = make_data()
        rig.client.connect()
        await until(lambda: rig.client.is_connected)
        await stop(rig)

    async def test_disconnect_stops_the_pollers_and_closes_the_session(self):
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        poller = rig.client._pollers[f"quotes:{EURUSD_ID}"]
        await rig.client._disconnect()
        assert poller.cancelled() or poller.done()
        assert rig.client._pollers == {}
        assert rig.bridge.closed


# ──── data: quotes ────


class TestQuotePolling:
    """The stream is a sample at `poll_seconds`, not a push."""

    async def test_a_quote_is_published_at_the_instruments_precision(self):
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: rig.published(QuoteTick))
        tick = rig.published(QuoteTick)[0]
        assert tick.instrument_id == EURUSD_ID
        assert tick.bid_price == Price(1.08500, 5)
        assert tick.ask_price == Price(1.08512, 5)
        await stop(rig)

    async def test_an_unchanged_quote_is_not_published_again(self):
        """Polling a quiet market would otherwise publish the same tick forever."""
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: len(rig.bridge.called("tick")) >= 5)
        assert len(rig.published(QuoteTick)) == 1
        await stop(rig)

    async def test_a_changed_quote_is_published(self):
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: len(rig.published(QuoteTick)) == 1)
        rig.bridge.responses["tick"] = {
            **EURUSD_TICK,
            "bid": 1.0851,
            "ask": 1.08522,
            "time_msc": EURUSD_TICK["time_msc"] + 1_000,
        }
        await until(lambda: len(rig.published(QuoteTick)) == 2)
        assert rig.published(QuoteTick)[1].bid_price == Price(1.0851, 5)
        await stop(rig)

    @pytest.mark.parametrize("bid", [0.0, None])
    async def test_a_quote_with_no_bid_is_not_published(self, bid):
        """A closed market reads zero, and a zero bid is not a price."""
        rig = make_data(FakeBridge(tick={**EURUSD_TICK, "bid": bid}))
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: len(rig.bridge.called("tick")) >= 3)
        assert not rig.published(QuoteTick)
        await stop(rig)

    async def test_the_poll_reads_the_tick_route_and_never_the_specification(self):
        """**`symbol_info` is frozen, and reading it cost the whole quote feed.**

        Eight reads of `/symbols/info/EURUSD` three seconds apart on
        2026-11-04 returned the same bid, the same ask and the same `time`,
        while `/symbols/ticks/{symbol}` moved on every read: `symbol_info`
        carries the symbol's *specification*, whose bid/ask the terminal
        refreshes on its own terms. The live desk published **7 quotes from
        2,399 polls** - one per symbol, then the dedupe correctly suppressing a
        price that never changed - and nothing raised or warned.

        A route name is not something a type checker can catch, so it is
        asserted: the quote poll must ask for a tick and must not ask for the
        specification.
        """
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: rig.published(QuoteTick))

        assert rig.bridge.called("tick"), "the poll did not ask for a tick"
        assert not rig.bridge.called("symbol_info"), (
            "the quote poll asked for the symbol specification, whose bid/ask "
            "does not move - this is the fault that froze the feed"
        )
        await stop(rig)

    async def test_a_tick_the_terminal_repeats_is_published_once(self):
        """The dedupe is on `(time, bid, ask)`, which is why a frozen feed read
        as a quiet market rather than an error."""
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: len(rig.bridge.called("tick")) >= 6)

        assert len(rig.published(QuoteTick)) == 1, (
            "the same tick was published more than once, so a repeated quote "
            "would reach the engine as new information"
        )
        await stop(rig)

    async def test_a_poll_that_fails_is_survived(self):
        """One dropped request must not end the subscription."""
        answers = iter([httpx.ReadTimeout("slow"), EURUSD_TICK])

        def flaky(*_):
            answer = next(answers, EURUSD_TICK)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        rig = make_data(FakeBridge(tick=flaky))
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: rig.published(QuoteTick))
        await stop(rig)

    async def test_subscribing_twice_starts_one_poller(self):
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        first = rig.client._pollers[f"quotes:{EURUSD_ID}"]
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        assert rig.client._pollers[f"quotes:{EURUSD_ID}"] is first
        assert len(rig.client._pollers) == 1
        await stop(rig)

    async def test_unsubscribing_stops_the_polling(self):
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: rig.bridge.called("tick"))
        await rig.client._unsubscribe_quote_ticks(unsubscribe_quotes())
        assert rig.client._pollers == {}
        await asyncio.sleep(0.05)
        seen = len(rig.bridge.called("tick"))
        await asyncio.sleep(0.1)
        assert len(rig.bridge.called("tick")) == seen

    async def test_unsubscribing_something_never_subscribed_is_harmless(self):
        rig = make_data()
        await rig.client._unsubscribe_quote_ticks(unsubscribe_quotes())

    async def test_the_bridge_is_asked_for_the_raw_symbol(self):
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: rig.bridge.called("tick"))
        assert rig.bridge.called("tick")[0][0] == ("EURUSD",)
        await stop(rig)


# ──── data: bars ────


def _bar_row(opened: int, close: float = 1.1) -> dict:
    return {
        "time": opened,
        "open": 1.0,
        "high": 1.2,
        "low": 0.9,
        "close": close,
        "tick_volume": 120,
    }


class TestBarPolling:
    """A closed bar is published once, stamped at its close; a forming one never."""

    async def test_the_closed_bar_is_published_and_the_forming_one_is_not(self):
        now = int(time.time())
        forming = now - now % 60
        closed = forming - 60
        rig = make_data(FakeBridge(bars=[_bar_row(closed, 1.11), _bar_row(forming, 1.99)]))
        rig.client._instrument_provider.add(_eurusd())
        bar_type = minute_bars()
        await rig.client._subscribe_bars(subscribe_bars(bar_type))
        await until(lambda: rig.published(Bar))
        bars = rig.published(Bar)
        assert len(bars) == 1
        assert bars[0].close == Price(1.11, 5)
        assert bars[0].ts_event == (closed + 60) * 1_000_000_000
        await stop(rig)

    async def test_the_bridge_is_asked_for_two_bars_from_the_forming_position(self):
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_bars(subscribe_bars(minute_bars()))
        await until(lambda: rig.bridge.called("bars"))
        args, kwargs = rig.bridge.called("bars")[0]
        assert args == ("EURUSD", "M1")
        assert kwargs == {"count": 2, "start": 0}
        await stop(rig)

    async def test_a_bar_at_or_before_the_last_published_is_not_published_again(self):
        """The reason `_last_bar` exists: a bar seen twice doubled the count.

        `prices` learned it first - a notice per *touched* bar meant the bar in
        progress arrived on every sweep. The guard is seeded rather than waited
        for, because a sweep sleeps `seconds / 10`, six seconds for a minute bar.
        """
        now = int(time.time())
        closed = now - now % 60 - 60
        rig = make_data(FakeBridge(bars=[_bar_row(closed - 60), _bar_row(closed)]))
        rig.client._instrument_provider.add(_eurusd())
        bar_type = minute_bars()
        rig.client._last_bar[str(bar_type)] = closed
        await rig.client._subscribe_bars(subscribe_bars(bar_type))
        await until(lambda: rig.bridge.called("bars"))
        await asyncio.sleep(0.05)
        assert not rig.published(Bar)
        await stop(rig)

    async def test_bars_are_remembered_per_bar_type(self):
        now = int(time.time())
        closed = now - now % 300 - 300
        rig = make_data(FakeBridge(bars=[_bar_row(closed)]))
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_bars(subscribe_bars(minute_bars()))
        await rig.client._subscribe_bars(
            subscribe_bars(BarType.from_str("EURUSD.MT5-5-MINUTE-LAST-EXTERNAL"))
        )
        await until(lambda: len(rig.published(Bar)) == 2)
        assert {str(b.bar_type) for b in rig.published(Bar)} == {
            "EURUSD.MT5-1-MINUTE-LAST-EXTERNAL",
            "EURUSD.MT5-5-MINUTE-LAST-EXTERNAL",
        }
        await stop(rig)

    async def test_unsubscribing_bars_stops_the_poller(self):
        rig = make_data()
        rig.client._instrument_provider.add(_eurusd())
        bar_type = minute_bars()
        await rig.client._subscribe_bars(subscribe_bars(bar_type))
        assert f"bars:{bar_type}" in rig.client._pollers
        await rig.client._unsubscribe_bars(unsubscribe_bars(bar_type))
        assert rig.client._pollers == {}

    async def test_a_bridge_error_on_a_sweep_publishes_nothing_and_does_not_raise(self):
        rig = make_data(FakeBridge(bars=BridgeError("GET /symbols/rates/pos -> 500")))
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_bars(subscribe_bars(minute_bars()))
        await until(lambda: rig.bridge.called("bars"))
        assert not rig.published(Bar)
        task = rig.client._pollers[f"bars:{minute_bars()}"]
        assert not task.done()
        await stop(rig)


class TestRequestBars:
    """History is the complete side, and was taken from position 1.

    Position 0 is the forming bar, so a history request starts one back.
    """

    def _request(self, limit: int = 3) -> RequestBars:
        return RequestBars(
            minute_bars(),
            None,
            None,
            limit,
            ClientId("MT5"),
            VENUE,
            None,
            UUID4(),
            time.time_ns(),
            None,
        )

    async def test_a_history_request_answers_with_bars_oldest_first(self):
        rows = [_bar_row(1_700_000_120), _bar_row(1_700_000_000), _bar_row(1_700_000_060)]
        rig = make_data(FakeBridge(bars=rows))
        rig.client._instrument_provider.add(_eurusd())
        request = self._request()
        await rig.client._request_bars(request)
        assert rig.bridge.called("bars")[0][1] == {"count": 3, "start": 1}
        assert len(rig.responses) == 1
        times = [b.ts_event for b in rig.responses[0].data]
        assert times == sorted(times)
        assert len(times) == 3


# ──── data: every tick ────


def _now_ms() -> int:
    return int(time.time() * 1000)


def _tick(msc: int, bid: float = 1.0850, ask: float = 1.0851, **extra: Any) -> dict:
    """A tick as the terminal records it: a quote update with dead trade fields."""
    return {
        "time": msc // 1000,
        "time_msc": msc,
        "bid": bid,
        "ask": ask,
        "last": 0.0,
        "volume": 0,
        "volume_real": 0.0,
        "flags": 134,
        **extra,
    }


class TestMillisecondsAcceptEveryShapeATransportSpellsATickIn:
    """The same tick arrives as an int over rpyc and an ISO string over HTTP.

    The HTTP bridge runs `copy_ticks_*` rows through `pandas.to_datetime`
    before serialising, so a watermark compared as a number would never match
    a tick compared as a string and every backfill would republish.
    """

    def test_an_integer_is_milliseconds(self):
        assert _milliseconds({"time_msc": 1_700_000_000_123}) == 1_700_000_000_123

    def test_an_iso_string_without_a_zone_is_utc(self):
        row = {"time_msc": "2023-11-14T22:13:20.123000"}
        assert _milliseconds(row) == 1_700_000_000_123

    def test_an_iso_string_with_a_zone_is_converted(self):
        assert _milliseconds({"time_msc": "2023-11-14T22:13:20.123+00:00"}) == 1_700_000_000_123

    def test_seconds_are_the_fallback_when_there_is_no_millisecond_field(self):
        assert _milliseconds({"time": 1_700_000_000}) == 1_700_000_000_000

    def test_no_time_at_all_is_none_rather_than_zero(self):
        assert _milliseconds({"bid": 1.0}) is None
        assert _milliseconds({"time_msc": "garbage"}) is None


class TestAQuoteSourceThisTransportCannotHonourIsRefused:
    """A `push` that quietly became a poll would report completeness it lacks."""

    def test_the_sources_are_exactly_these_three(self):
        assert QUOTE_SOURCES == ("poll", "ticks", "push")

    async def test_an_unknown_source_is_refused_at_connect(self):
        rig = make_data(quote_source="websocket")
        with pytest.raises(ValueError, match="unknown quote_source"):
            await rig.client._connect()

    async def test_push_on_a_transport_with_no_stream_is_refused_at_connect(self):
        class NoStream(FakeBridge):
            stream = None

        rig = make_data(NoStream(), quote_source="push")
        with pytest.raises(ConnectionError, match="needs a transport with a tick stream"):
            await rig.client._connect()

    async def test_poll_and_ticks_need_no_stream(self):
        """Power for the refusal above, which would otherwise be satisfied by a
        client that refused every stream-less transport outright.

        The rpyc proxy has no stream and is a perfectly good transport for the
        two sampling sources, so the refusal has to be specific to `push`.
        There is nothing to assert beyond the connect completing: the failure
        this is written against is an exception.
        """

        class NoStream(FakeBridge):
            stream = None

        for source in ("poll", "ticks"):
            rig = make_data(NoStream(), quote_source=source)
            await rig.client._connect()

    async def test_poll_is_the_default(self):
        assert make_data().client.quote_source == "poll"


class TestPullingEveryTick:
    """`quote_source='ticks'`: complete, and up to one interval late."""

    async def _run(self, rows: list[dict], **config: Any) -> Rig:
        rig = make_data(FakeBridge(ticks=rows), quote_source="ticks", **config)
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: rig.bridge.called("ticks"))
        await asyncio.sleep(0.05)
        return rig

    async def test_every_tick_in_the_range_is_published_not_just_the_last(self):
        """The whole point: a poll would have shown only the final quote."""
        base = _now_ms() + 5_000
        rows = [_tick(base + i, bid=1.0850 + i * 1e-5, ask=1.0851 + i * 1e-5) for i in range(5)]
        rig = await self._run(rows)
        assert len(rig.published(QuoteTick)) == 5
        await stop(rig)

    async def test_ticks_are_published_in_time_order_even_if_returned_out_of_order(self):
        base = _now_ms() + 5_000
        rows = [_tick(base + 2, bid=1.0852), _tick(base, bid=1.0850), _tick(base + 1, bid=1.0851)]
        rig = await self._run(rows)
        assert [t.bid_price for t in rig.published(QuoteTick)] == [
            Price(1.0850, 5),
            Price(1.0851, 5),
            Price(1.0852, 5),
        ]
        await stop(rig)

    async def test_the_event_time_is_the_ticks_own_not_the_clocks(self):
        base = _now_ms() + 5_000
        rig = await self._run([_tick(base)])
        (tick,) = rig.published(QuoteTick)
        assert tick.ts_event == base * 1_000_000
        assert tick.ts_init >= tick.ts_event
        await stop(rig)

    async def test_the_server_offset_is_taken_off_the_event_time(self):
        """MT5 stamps server time as if it were UTC; the offset is the broker's."""
        base = _now_ms() + 5_000
        rig = await self._run([_tick(base)], server_offset_seconds=7200)
        assert rig.published(QuoteTick)[0].ts_event == base * 1_000_000 - 7200 * 1_000_000_000
        await stop(rig)

    async def test_re_reading_the_same_second_does_not_republish(self):
        """`copy_ticks_range` takes whole seconds, so every pull overlaps the last."""
        base = _now_ms() + 5_000
        rig = make_data(FakeBridge(ticks=[_tick(base)]), quote_source="ticks")
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: len(rig.bridge.called("ticks")) >= 4)
        assert len(rig.published(QuoteTick)) == 1
        await stop(rig)

    async def test_two_different_quotes_in_one_millisecond_are_both_published(self):
        base = _now_ms() + 5_000
        rig = await self._run([_tick(base, bid=1.0850), _tick(base, bid=1.0851)])
        assert len(rig.published(QuoteTick)) == 2
        await stop(rig)

    async def test_the_same_quote_in_the_same_millisecond_is_one_tick(self):
        base = _now_ms() + 5_000
        rig = await self._run([_tick(base), _tick(base)])
        assert len(rig.published(QuoteTick)) == 1
        await stop(rig)

    async def test_a_tick_older_than_the_watermark_is_counted_not_published(self):
        """Before the subscription: history is `request_*`, not a subscription's job."""
        rig = await self._run([_tick(_now_ms() - 3_600_000)])
        assert not rig.published(QuoteTick)
        assert rig.client.stale_ticks >= 1
        await stop(rig)

    @pytest.mark.parametrize("flags", [2, 4, 6, 130, 134, 0])
    async def test_no_flag_value_filters_a_tick(self, flags):
        """`flags` has an undocumented bit 128; a one-sided revision is `(4, 130)`.

        Reading it as `(2, 4)` under-reports one-sidedness as 10.0% where the
        truth is 22.8%. The client has no business interpreting it: a quote
        carries both sides, so every flag value publishes.
        """
        rig = await self._run([_tick(_now_ms() + 5_000, flags=flags)])
        assert len(rig.published(QuoteTick)) == 1
        await stop(rig)

    async def test_the_trade_fields_are_ignored(self):
        """`last`, `volume` and `volume_real` read 0 or a constant 5000."""
        row = _tick(_now_ms() + 5_000, last=0.0, volume=5000, volume_real=5000.0)
        rig = await self._run([row])
        (tick,) = rig.published(QuoteTick)
        assert (tick.bid_size, tick.ask_size) == (Quantity(1, 0), Quantity(1, 0))
        await stop(rig)

    async def test_a_tick_with_no_bid_is_not_published(self):
        rig = await self._run([_tick(_now_ms() + 5_000, bid=0.0)])
        assert not rig.published(QuoteTick)
        await stop(rig)

    async def test_http_shaped_rows_with_iso_times_are_understood(self):
        stamp = datetime.fromtimestamp((_now_ms() + 5_000) / 1000, tz=UTC)
        row = _tick(0) | {"time": stamp.isoformat(), "time_msc": stamp.isoformat()}
        rig = await self._run([row])
        assert len(rig.published(QuoteTick)) == 1
        await stop(rig)

    async def test_the_range_is_asked_for_in_whole_seconds_ending_after_now(self):
        rig = await self._run([])
        (symbol, start, end), _ = rig.bridge.called("ticks")[0]
        assert symbol == "EURUSD"
        assert isinstance(start, int)
        assert end > start
        await stop(rig)

    async def test_a_failed_pull_is_survived(self):
        answers = iter([httpx.ReadTimeout("slow")])

        def flaky(*_):
            answer = next(answers, [_tick(_now_ms() + 5_000)])
            if isinstance(answer, BaseException):
                raise answer
            return answer

        rig = make_data(FakeBridge(ticks=flaky), quote_source="ticks")
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(lambda: rig.published(QuoteTick))
        await stop(rig)

    async def test_it_never_asks_for_the_current_tick(self):
        rig = await self._run([])
        assert not rig.bridge.called("symbol_info")
        await stop(rig)


class TestPushedTicks:
    """`quote_source='push'`: what the transport's `stream` delivers."""

    def _frame(self, msc: int, seq: int | None = None, **extra: Any) -> dict:
        frame = {"type": "tick", "symbol": "EURUSD", **_tick(msc)} | extra
        if seq is not None:
            frame["seq"] = seq
        return frame

    async def _run(self, connections: list[list], tick_rows=(), wait=None, **config: Any) -> Rig:
        asked: list[int] = []

        def history(*_):
            """Nothing on the first ask, which is the catch-up before the stream
            opens; the missing ticks afterwards, which is the refill."""
            asked.append(1)
            return list(tick_rows) if len(asked) > 1 else []

        rig = make_data(
            FakeBridge(stream=connections, ticks=history), quote_source="push", **config
        )
        rig.client._instrument_provider.add(_eurusd())
        await rig.client._subscribe_quote_ticks(subscribe_quotes())
        await until(wait or (lambda: rig.published(QuoteTick)))
        return rig

    async def test_each_frame_is_one_quote(self):
        base = _now_ms() + 5_000
        frames = [self._frame(base + i, seq=i, bid=1.085 + i * 1e-4) for i in range(4)]
        rig = await self._run([frames], wait=lambda: True)
        await until(lambda: len(rig.published(QuoteTick)) == 4)
        await stop(rig)

    async def test_the_stream_is_asked_for_this_symbol_only(self):
        rig = await self._run([[self._frame(_now_ms() + 5_000)]])
        assert rig.bridge.called("stream")[0][0] == (["EURUSD"],)
        await stop(rig)

    async def test_it_never_falls_back_to_polling_the_current_tick(self):
        """The failure the option exists to end: claiming to push while sampling."""
        rig = await self._run([[self._frame(_now_ms() + 5_000)]])
        await asyncio.sleep(0.05)
        assert not rig.bridge.called("symbol_info")
        await stop(rig)

    async def test_frames_that_are_not_ticks_for_this_symbol_are_ignored(self):
        base = _now_ms() + 5_000
        frames = [
            {"type": "ready", "symbols": ["EURUSD"]},
            {"type": "positions", "positions": []},
            {"type": "error", "symbol": "EURUSD", "message": "no such symbol"},
            self._frame(base, symbol="GBPUSD"),
            self._frame(base + 1),
        ]
        rig = await self._run([frames])
        await asyncio.sleep(0.05)
        assert len(rig.published(QuoteTick)) == 1
        await stop(rig)

    @pytest.mark.parametrize("flags", [2, 4, 130, 134])
    async def test_flags_do_not_filter_a_pushed_tick(self, flags):
        """The four values are the observed ones, and the reason not to read
        them: 2 and 4 are a bid-only and an ask-only revision, 130 and 134 are
        the same two with the **undocumented bit 128** set.

        `venues/mt5/__init__.py` records what that cost - a filter written
        as `flags in (2, 4)` under-reports, because the one-sided revision
        actually arrives as 130. A pushed frame already carries both sides, so
        the fix is to stop consulting the bitfield rather than to enumerate
        it, and this holds the client to that for every value seen in the wild.
        """
        rig = await self._run([[self._frame(_now_ms() + 5_000, flags=flags)]])
        assert len(rig.published(QuoteTick)) == 1
        await stop(rig)

    async def test_a_replayed_frame_is_published_once(self):
        base = _now_ms() + 5_000
        rig = await self._run([[self._frame(base), self._frame(base)]])
        await asyncio.sleep(0.05)
        assert len(rig.published(QuoteTick)) == 1
        await stop(rig)

    async def test_a_gap_in_seq_is_refilled_from_the_tick_history(self):
        """seq 1 then 4 means 2 and 3 were lost between the terminal and here."""
        base = _now_ms() + 5_000
        missing = [
            _tick(base + 1, bid=1.0861, ask=1.0862),
            _tick(base + 2, bid=1.0871, ask=1.0872),
        ]
        frames = [self._frame(base, seq=1), self._frame(base + 3, seq=4, bid=1.0881, ask=1.0882)]
        rig = await self._run([frames], tick_rows=missing, wait=lambda: True)
        await until(lambda: len(rig.published(QuoteTick)) == 4)
        times = sorted(t.ts_event for t in rig.published(QuoteTick))
        assert times == [(base + i) * 1_000_000 for i in range(4)]
        await stop(rig)

    async def test_a_dropped_stream_is_reopened_and_refilled(self):
        base = _now_ms() + 5_000
        first = [self._frame(base, seq=1), ConnectionError("socket closed")]
        second = [self._frame(base + 2, seq=3, bid=1.0891, ask=1.0892)]
        lost = [_tick(base + 1, bid=1.0871, ask=1.0872)]
        rig = await self._run([first, second], tick_rows=lost, wait=lambda: True)
        await until(lambda: len(rig.published(QuoteTick)) == 3)
        assert len(rig.bridge.called("stream")) == 2
        await stop(rig)

    async def test_unsubscribing_ends_the_stream(self):
        rig = await self._run([[self._frame(_now_ms() + 5_000)]])
        await rig.client._unsubscribe_quote_ticks(unsubscribe_quotes())
        assert rig.client._pollers == {}
        await stop(rig)

    async def test_disconnect_ends_the_stream(self):
        rig = await self._run([[self._frame(_now_ms() + 5_000)]])
        await rig.client._disconnect()
        assert rig.client._pollers == {}


# ──── exec: lifecycle ────


class TestExecConnect:
    """The account query is the broker's answer; nothing else is."""

    async def test_connecting_takes_the_account_id_from_the_login(self):
        rig = make_exec(FakeBridge(account={"login": 77, "equity": 1.0}))
        await rig.client._connect()
        assert rig.client.account_id == AccountId("MT5-77")

    async def test_the_account_key_is_accepted_when_login_is_absent(self):
        rig = make_exec(FakeBridge(account={"account": 88}))
        await rig.client._connect()
        assert rig.client.account_id == AccountId("MT5-88")

    async def test_an_empty_account_is_refused(self):
        rig = make_exec(FakeBridge(account={}))
        with pytest.raises(ConnectionError, match="no account"):
            await rig.client._connect()

    async def test_a_bridge_that_refuses_the_account_query_propagates(self):
        rig = make_exec(FakeBridge(account=BridgeError("GET -> 401: unauthorised")))
        with pytest.raises(ConnectionError, match="401"):
            await rig.client._connect()

    async def test_a_failed_connect_leaves_the_client_disconnected(self):
        rig = make_exec(FakeBridge(account={}))
        rig.client.connect()
        await asyncio.sleep(0.1)
        assert not rig.client.is_connected
        await stop(rig)

    async def test_disconnect_closes_the_session(self):
        rig = make_exec()
        await rig.client._disconnect()
        assert rig.bridge.closed

    async def test_an_instrument_is_loaded_from_the_terminal_the_first_time_it_is_needed(self):
        """The exec client's provider starts empty and nothing else fills it.

        `find` returned `None`, so the first order raised `AttributeError` and
        every reconciliation row was skipped as an unknown instrument - an
        empty report that looked like a flat account. Loaded on demand because
        `load_all_async` is one round trip per symbol, seven hundred here.
        """
        rig = make_exec(loaded=False)
        assert rig.client._instrument_provider.find(EURUSD_ID) is None
        instrument = await rig.client._instrument(EURUSD_ID)
        assert instrument is not None
        assert rig.bridge.called("symbol_info") == [(("EURUSD",), {})]
        assert rig.client._instrument_provider.find(EURUSD_ID) is instrument

    async def test_a_loaded_instrument_is_added_to_the_cache(self):
        """The execution engine sizes fills against the cache, not the provider."""
        rig = make_exec(loaded=False)
        assert rig.client._cache.instrument(EURUSD_ID) is None
        await rig.client._instrument(EURUSD_ID)
        assert rig.client._cache.instrument(EURUSD_ID) is not None

    async def test_an_instrument_is_loaded_once(self):
        rig = make_exec(loaded=False)
        await rig.client._instrument(EURUSD_ID)
        await rig.client._instrument(EURUSD_ID)
        assert len(rig.bridge.called("symbol_info")) == 1

    async def test_a_symbol_the_terminal_does_not_know_is_none(self):
        rig = make_exec(FakeBridge(symbol_info={}), loaded=False)
        assert await rig.client._instrument(EURUSD_ID) is None


# ──── exec: orders ────


def _submit(rig: Rig, order: Any) -> SubmitOrder:
    return SubmitOrder(
        TestIdStubs.trader_id(),
        TestIdStubs.strategy_id(),
        order,
        UUID4(),
        time.time_ns(),
        None,
        ClientId("MT5"),
    )


def _factory() -> Any:
    return TestComponentStubs.order_factory()


def _market(side: OrderSide = OrderSide.BUY, qty: str = "0.50") -> Any:
    return _factory().market(EURUSD_ID, side, Quantity.from_str(qty))


def _limit(side: OrderSide = OrderSide.BUY, price: str = "1.08000") -> Any:
    return _factory().limit(EURUSD_ID, side, Quantity.from_str("0.50"), Price.from_str(price))


def _open_stop(rig: Any, factory: Any, price: str, side: Any = None) -> Any:
    """A stop order the cache reports as **open**, which is the state that matters.

    `Cache.orders_open` is what `_cached_stop` reads, and an order merely added
    is `INITIALIZED` rather than open - so a test that only added one would
    assert the sweep finds nothing and pass for the wrong reason. The events
    are applied in the order Nautilus requires: submitted, then accepted.
    """
    from nautilus_trader.test_kit.stubs.events import TestEventStubs

    order = factory.stop_market(
        EURUSD_ID,
        side if side is not None else OrderSide.SELL,
        Quantity.from_str("0.50"),
        Price.from_str(price),
    )
    order.apply(TestEventStubs.order_submitted(order))
    rig.client._cache.add_order(order, None)
    order.apply(TestEventStubs.order_accepted(order))
    # **`add_order` does not index an order as open; `update_order` does.** With
    # only the add, `order.is_open` reads True while
    # `Cache.orders_open(instrument_id=...)` returns nothing - so a test that
    # skipped this would assert the sweep finds no stop and pass for the wrong
    # reason.
    rig.client._cache.update_order(order)
    return order


def _open_limit(rig: Any, factory: Any, price: str, side: Any = None) -> Any:
    """A limit order the cache reports as **open** - a bracket's target leg.

    The same `update_order` step as `_open_stop` and for the same reason: with
    only the add, `Cache.orders_open` returns nothing and a test would assert
    the sweep finds no target and pass for the wrong reason.
    """
    from nautilus_trader.test_kit.stubs.events import TestEventStubs

    order = factory.limit(
        EURUSD_ID,
        side if side is not None else OrderSide.SELL,
        Quantity.from_str("0.50"),
        Price.from_str(price),
    )
    order.apply(TestEventStubs.order_submitted(order))
    rig.client._cache.add_order(order, None)
    order.apply(TestEventStubs.order_accepted(order))
    rig.client._cache.update_order(order)
    return order


def _bracket(side: OrderSide = OrderSide.BUY, sl: str = "1.07000", tp: str = "1.09000") -> Any:
    """An entry with a stop and a target, as every strategy here submits."""
    return _factory().bracket(
        instrument_id=EURUSD_ID,
        order_side=side,
        quantity=Quantity.from_str("0.50"),
        sl_trigger_price=Price.from_str(sl),
        tp_price=Price.from_str(tp),
    )


def _submit_list(rig: Rig, order_list: Any) -> Any:
    from nautilus_trader.execution.messages import SubmitOrderList

    return SubmitOrderList(
        TestIdStubs.trader_id(),
        TestIdStubs.strategy_id(),
        order_list,
        UUID4(),
        time.time_ns(),
        None,
        ClientId("MT5"),
    )


def _cancel_leg(order: Any, venue_order_id: str) -> Any:
    """A cancel of one order, addressed by the venue id the client gave it."""
    from nautilus_trader.execution.messages import CancelOrder

    return CancelOrder(
        TestIdStubs.trader_id(),
        TestIdStubs.strategy_id(),
        EURUSD_ID,
        order.client_order_id,
        VenueOrderId(venue_order_id),
        UUID4(),
        time.time_ns(),
        ClientId("MT5"),
    )


REJECTION = {"success": False, "result": {"retcode": 10006, "comment": "Request rejected"}}
#: What the live terminal actually returned on 2026-11-04, retcode and wording.
AUTOTRADING_REJECTION = {
    "success": False,
    "result": {"retcode": 10027, "comment": "Autotrading disabled by client terminal"},
}


class TestSubmittingABracket:
    """**Nothing could trade until this existed.**

    Every strategy on this desk submits an entry with a stop and a target as
    an OTO list. `_submit_order_list` was not implemented, so the base class
    raised `NotImplementedError` and every order died in the venue - while
    quotes flowed, the terminal reported it would accept orders, and the
    healthcheck stayed green. The twelve-test venue suite passes because it
    drives `Bridge` directly and never reaches this path: a route that never
    works and a rule that never fires read identically.
    """

    async def test_a_bracket_is_one_order_carrying_sl_and_tp(self):
        """MT5 has no separate orders for a stop and a target - they are
        fields on the entry, which is why `_modify_order` changes them through
        `/positions/modify` by the position's own ticket."""
        rig = make_exec(FakeBridge(order=REJECTION))
        orders = _bracket(OrderSide.BUY, sl="1.07000", tp="1.09000")

        await rig.client._submit_order_list(_submit_list(rig, orders))

        ((args, _),) = rig.bridge.called("order")
        assert args[0]["order_type"] == "BUY"
        assert args[0]["volume"] == 0.5
        assert args[0]["sl"] == 1.07
        assert args[0]["tp"] == 1.09
        assert len(rig.bridge.called("order")) == 1, "three orders, one request"

    async def test_every_leg_is_accepted_and_the_legs_are_not_the_entry(self):
        """A leg left `INITIALIZED` is the engine waiting forever for a venue
        that has nothing to say about it. But the legs must not carry the
        entry's bare ticket either.

        **Giving all three the same id fabricates a fill on cancel.** The
        cancel route would be called with the entry's ticket, which is a
        position and not a resting order, so the cancel comes back
        unconfirmed; the ticket is absent from the pending listing; and
        `_withdraw` falls through to its deal fallback, finds the entry's own
        opening deal, and reports *the target* as filled at the entry's price.
        """
        rig = make_exec(
            FakeBridge(order={"success": True, "result": {"retcode": 10009, "order": 77}})
        )

        await rig.client._submit_order_list(_submit_list(rig, _bracket()))

        from nautilus_trader.model.events import OrderAccepted

        accepted = rig.events(OrderAccepted)
        assert len(accepted) == 3, "entry, stop and target"
        assert {str(e.venue_order_id) for e in accepted} == {"77", "77-SL", "77-TP"}

    async def test_a_market_bracket_sets_the_stop_on_a_position_it_cannot_see(self):
        """A position that cannot be read is not a protected one.

        The bridge lists no positions here, so there is nothing to check the
        deal against. The stop goes on with `/positions/modify` - the route
        every exit on this desk already uses - rather than being assumed from
        `retcode 10009`.

        That retcode is why this exists: on 2026-11-06 ticket 5828118661 sat
        open 90 minutes, EURUSD SELL 0.43 at 1.11532 with `sl 0.0 tp 0.0`,
        `magic 777701`, comment `O-20261106-135228-001-E270-37` - ours,
        unprotected, -25.8 when found - while this client reported both legs
        accepted. A retcode means the deal happened.

        Where the position *can* be read and already holds what was asked,
        nothing is sent: see
        `test_a_deal_that_already_carries_the_stop_is_not_modified`.
        """
        rig = make_exec(
            FakeBridge(order={"success": True, "result": {"retcode": 10009, "order": 77}})
        )

        await rig.client._submit_order_list(_submit_list(rig, _bracket()))

        ((args, _),) = rig.bridge.called("modify")
        assert int(args[0]) == 77, "addressed by the entry's ticket"
        assert float(args[1]) == pytest.approx(1.07)
        assert float(args[2]) == pytest.approx(1.09)

    async def test_a_deal_that_already_carries_the_stop_is_not_modified(self):
        """**The deal does carry the stop here, and #317 assumed it could not.**

        Measured against the live venue on 2026-11-06: EURUSD 0.01 BUY at ask
        1.11382 sent with `sl 1.10882 tp 1.11882` in the deal body read back
        holding both. `trade_exemode: 2` does not imply the protection is
        discarded - all 17 non-FX instruments on this book report mode 2.

        So the stop must be **read before it is written**. Asking
        `/positions/modify` for prices the position already holds gives MT5
        nothing to change; it refuses, this bridge answers `HTTP 400`, and the
        legs of a protected position were rejected for it.
        """
        from nautilus_trader.model.events import OrderAccepted, OrderRejected

        rig = make_exec(
            FakeBridge(
                order={"success": True, "result": {"retcode": 10009, "order": 77}},
                positions=[
                    {"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}
                ],
            )
        )

        await rig.client._submit_order_list(_submit_list(rig, _bracket()))

        assert rig.bridge.called("modify") == [], "nothing to change, so nothing is sent"
        accepted = {str(e.venue_order_id) for e in rig.events(OrderAccepted)}
        assert accepted == {"77", "77-SL", "77-TP"}, "the venue holds both legs"
        assert rig.events(OrderRejected) == []

    async def test_a_refused_modify_over_a_protected_position_is_not_a_rejection(self):
        """A refusal is not evidence of a naked position - the position is.

        The first read misses the row, so the modify is sent and fails. The
        verdict comes from reading the position afterwards, which holds what
        was asked, so the legs stand. Deciding on the refusal instead rejected
        the stop and target of a position the broker was protecting.
        """
        from nautilus_trader.model.events import OrderAccepted, OrderRejected

        protected = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}]
        reads = iter(([], protected, protected, protected))

        rig = make_exec(
            FakeBridge(
                order={"success": True, "result": {"retcode": 10009, "order": 77}},
                positions=lambda: next(reads, protected),
                modify=RuntimeError("Client error '400 Bad Request' for /positions/modify"),
            )
        )

        await rig.client._submit_order_list(_submit_list(rig, _bracket()))

        assert len(rig.bridge.called("modify")) == 1, "the first read saw nothing, so it tried"
        assert rig.events(OrderRejected) == [], "the venue holds the stop; the refusal is noise"
        accepted = {str(e.venue_order_id) for e in rig.events(OrderAccepted)}
        assert accepted == {"77", "77-SL", "77-TP"}

    async def test_a_venue_that_keeps_no_stop_does_not_get_reported_as_holding_one(self):
        """Positive evidence beats a retcode: the modify was confirmed and the
        position still reads `sl 0.0`, so the stop leg is rejected rather than
        accepted. The entry is not - the position is real and saying otherwise
        would leave the engine's book disagreeing with the broker's."""
        from nautilus_trader.model.events import OrderAccepted, OrderRejected

        rig = make_exec(
            FakeBridge(
                order={"success": True, "result": {"retcode": 10009, "order": 77}},
                positions=[
                    {"ticket": 77, "symbol": "EURUSD", "sl": 0.0, "tp": 1.09, "magic": MAGIC}
                ],
            )
        )

        await rig.client._submit_order_list(_submit_list(rig, _bracket()))

        rejected = rig.events(OrderRejected)
        assert len(rejected) == 1, "the stop only - the target did land"
        assert "unprotected" in str(rejected[0].reason).lower(), rejected[0].reason
        accepted = {str(e.venue_order_id) for e in rig.events(OrderAccepted)}
        assert accepted == {"77", "77-TP"}, "the entry and the target, not the stop"

    async def test_a_refused_modify_is_not_a_stop(self):
        """The terminal declining the modify leaves the position naked, and
        both legs go with it."""
        from nautilus_trader.model.events import OrderRejected

        rig = make_exec(
            FakeBridge(
                order={"success": True, "result": {"retcode": 10009, "order": 77}},
                modify={"success": True, "result": {"retcode": 10016, "comment": "Invalid stops"}},
            )
        )

        await rig.client._submit_order_list(_submit_list(rig, _bracket()))

        rejected = rig.events(OrderRejected)
        assert len(rejected) == 2, "the stop and the target"
        assert "Invalid stops" in str(rejected[0].reason), rejected[0].reason

    async def test_a_resting_entry_has_no_position_to_protect(self):
        """**A limit that has not filled has no position**, and
        `/positions/modify` addresses a position. Sending one there posted the
        limit price as a target once; this must not call it at all. The stop
        goes on when the fill arrives."""
        orders = _bracket()
        rig = make_exec(
            FakeBridge(order={"success": True, "result": {"retcode": 10008, "order": 77}})
        )

        await rig.client._submit_order_list(_submit_list(rig, orders))

        assert rig.bridge.called("modify") == [], "nothing to modify before the fill"

    async def test_an_order_with_no_stop_asks_for_nothing(self):
        """A plain market order carries no stop, so there is nothing to put on
        the position and no call to make."""
        rig = make_exec(FakeBridge())

        await rig.client._submit_order(_submit(rig, _market()))

        assert rig.bridge.called("modify") == []

    async def test_cancelling_a_target_clears_it_on_the_position(self):
        """On MT5 a target is a field, so withdrawing it is a modify that
        zeroes `tp` - and must send the stop back unchanged, because
        `/positions/modify` sets both and an omitted one is a cleared one."""
        rig = make_exec(
            FakeBridge(
                order={"success": True, "result": {"retcode": 10009, "order": 77}},
                positions=[{"ticket": 77, "magic": 777_701, "sl": 1.07, "tp": 1.09}],
            )
        )
        from nautilus_trader.model.enums import OrderType

        orders = _bracket()
        await rig.client._submit_order_list(_submit_list(rig, orders))
        target = next(o for o in orders.orders if o.order_type == OrderType.LIMIT)
        rig.client._cache.add_order(target)

        await rig.client._cancel_order(_cancel_leg(target, "77-TP"))

        assert rig.bridge.called("cancel") == [], "a leg is never withdrawn by the cancel route"
        # **One modify, and it is the withdrawal.** The position already holds
        # `sl 1.07 tp 1.09` - the deal carried them - so submitting the bracket
        # sends nothing. Asking for prices the venue already has is refused with
        # a 400 and used to reject the legs; see
        # `test_a_deal_that_already_carries_the_stop_is_not_modified`.
        calls = rig.bridge.called("modify")
        assert len(calls) == 1, [a for a, _ in calls]
        assert calls[-1][0] == (77, 1.07, 0.0), "the stop is kept, the target is zeroed"

        from nautilus_trader.model.events import OrderCanceled, OrderFilled

        assert len(rig.events(OrderCanceled)) == 1
        assert rig.events(OrderFilled) == [], "withdrawing a leg is not a fill"

    async def test_cancelling_a_leg_of_a_closed_position_is_a_cancel(self):
        """The other side filled, or the desk closed it. Refusing would leave
        the engine holding an order the broker has no record of."""
        rig = make_exec(
            FakeBridge(order={"success": True, "result": {"retcode": 10009, "order": 77}})
        )
        from nautilus_trader.model.enums import OrderType

        orders = _bracket()
        await rig.client._submit_order_list(_submit_list(rig, orders))
        target = next(o for o in orders.orders if o.order_type == OrderType.LIMIT)
        rig.client._cache.add_order(target)

        await rig.client._cancel_order(_cancel_leg(target, "77-TP"))

        from nautilus_trader.model.events import OrderCanceled, OrderFilled

        assert len(rig.events(OrderCanceled)) == 1
        assert rig.events(OrderFilled) == []

    async def test_a_refused_bracket_refuses_every_leg(self):
        """Rejecting only the entry leaves the stop and the target
        `INITIALIZED` - orders the engine believes are on their way to a venue
        that was never told about them."""
        rig = make_exec(FakeBridge(order=REJECTION))

        await rig.client._submit_order_list(_submit_list(rig, _bracket()))

        from nautilus_trader.model.events import OrderRejected

        assert len(rig.events(OrderRejected)) == 3

    async def test_a_leg_this_venue_cannot_express_refuses_the_whole_bracket(self):
        """Not just the leg. A bracket with one side silently dropped is a
        position whose risk is not what the strategy sized it for."""
        from nautilus_trader.model.enums import OrderType, TrailingOffsetType

        rig = make_exec(FakeBridge(order=REJECTION))
        orders = _factory().bracket(
            instrument_id=EURUSD_ID,
            order_side=OrderSide.BUY,
            quantity=Quantity.from_str("0.50"),
            sl_order_type=OrderType.TRAILING_STOP_MARKET,
            sl_trigger_price=Price.from_str("1.07000"),
            sl_trailing_offset=Decimal("0.00100"),
            sl_trailing_offset_type=TrailingOffsetType.PRICE,
            tp_price=Price.from_str("1.09000"),
        )

        await rig.client._submit_order_list(_submit_list(rig, orders))

        from nautilus_trader.model.events import OrderRejected

        assert rig.bridge.called("order") == [], "nothing was sent"
        rejected = rig.events(OrderRejected)
        assert len(rejected) == 3
        assert "cannot be a bracket leg" in rejected[0].reason


class TestSubmittingAnOrder:
    """The body sent to the bridge is the whole contract with the broker.

    `magic` is how the desk later tells its fills from anyone else's, and
    `DEFAULT_MAGIC` is 777_701: off by one relabels every strategy as its
    neighbour. So the payload is asserted whole, not by key.
    """

    async def test_a_market_buy_sends_exactly_this_body(self):
        rig = make_exec(FakeBridge(order=REJECTION))
        order = _market(OrderSide.BUY, "0.50")
        await rig.client._submit_order(_submit(rig, order))
        ((args, _),) = rig.bridge.called("order")
        assert args[0] == {
            "symbol": "EURUSD",
            "order_type": "BUY",
            "volume": 0.5,
            "deviation": 20,
            "magic": 777_701,
            "comment": str(order.client_order_id)[:31],
            # **FOK, from the symbol.** `_filling_for` reads the symbol's
            # `filling_mode` bitmask and the config only names a preference.
            # This asserted `IOC`, which was the old hardcoded default and is
            # refused by every symbol on this account - `10030, Unsupported
            # filling mode` on every market order, while this test passed
            # because a `FakeBridge` accepts whatever body it is handed.
            "type_filling": "FOK",
        }

    async def test_the_filling_mode_comes_from_the_symbol_not_the_config(self):
        """**The symbol has the final say, and a mismatch is the whole bug.**

        Measured on the live terminal: EURUSD, GBPUSD, USDJPY and XAUUSD all
        report `filling_mode=1` - FOK only - and this client sent `IOC`, so
        every market order returned `10030` and filled nothing. FOK on the
        same symbol filled at 10009 a second later.

        Both directions, because a resolver that always answers FOK is not
        reading anything: a symbol advertising IOC only must get IOC.
        """
        for mask, configured, expected in (
            (1, "IOC", "FOK"),  # FOK-only symbol overrides a bad preference
            (2, "IOC", "IOC"),  # IOC-only symbol keeps a good one
            (2, "FOK", "IOC"),  # and overrides a preference it cannot fill
            (3, "IOC", "IOC"),  # both offered: the preference is honoured
        ):
            info = {**EURUSD_INFO, "filling_mode": mask}
            rig = make_exec(FakeBridge(order=REJECTION, symbol_info=info), filling=configured)
            await rig.client._submit_order(_submit(rig, _market()))
            sent = rig.bridge.called("order")[-1][0][0]["type_filling"]
            assert sent == expected, (
                f"filling_mode={mask} with {configured} configured sent {sent}, "
                f"and a mode the symbol does not list returns 10030 on every order"
            )

    async def test_an_unreadable_filling_mode_falls_back_to_the_configured_one(self):
        """**Absent is not a refusal.** The field is missing on some bridge
        versions, and declining to trade over a missing hint would be worse
        than sending the mode that was asked for."""
        info = {k: v for k, v in EURUSD_INFO.items() if k != "filling_mode"}
        rig = make_exec(FakeBridge(order=REJECTION, symbol_info=info), filling="IOC")
        await rig.client._submit_order(_submit(rig, _market()))
        assert rig.bridge.called("order")[-1][0][0]["type_filling"] == "IOC"

    async def test_autotrading_off_is_reported_as_a_venue_fault_not_an_order_one(self):
        """**10027 is the terminal, not the order**, so it goes on the bus.

        On 2026-11-04 the terminal's AutoTrading was off and every order came
        back `10027, Autotrading disabled by client terminal` while
        `/account/health`, `/terminal/ping` and the **account's own**
        `trade_allowed` all read green. A desk reading only per-order
        rejections sees twelve unrelated refusals rather than one cause, and
        the heartbeat had nothing to report because nothing published it.

        The order is still rejected: the engine has to be told this order did
        not happen, and the venue flag is a separate claim about the terminal.
        """
        seen: list[dict] = []
        rig = make_exec(FakeBridge(order=AUTOTRADING_REJECTION))
        rig.bus.subscribe(VENUE_TRADING, seen.append)

        await rig.client._submit_order(_submit(rig, _market()))

        assert seen, "a 10027 was seen and nothing said the venue cannot trade"
        assert seen[-1]["can_trade"] is False
        assert "10027" in seen[-1]["cause"]
        assert len(rig.events(OrderRejected)) == 1, "the order itself must still be rejected"

    async def test_an_ordinary_rejection_says_nothing_about_the_venue(self):
        """**The control.** Without it, "it publishes on 10027" is
        indistinguishable from "it publishes on every refusal" - and a desk
        marked unable to trade by one rejected order is worse than no flag."""
        seen: list[dict] = []
        rig = make_exec(FakeBridge(order=REJECTION))
        rig.bus.subscribe(VENUE_TRADING, seen.append)

        await rig.client._submit_order(_submit(rig, _market()))

        assert rig.events(OrderRejected), "the order was rejected"
        assert seen == [], f"retcode 10006 is one order's refusal, not the venue's: {seen}"

    async def test_connecting_puts_the_account_in_the_cache(self):
        """**The healthcheck reads the cache, and nothing ever filled it.**

        `node/status.py` derives `venue_connected` from `cache.accounts()`
        having a `balance_total`, on the argument that an account in the cache
        is the venue's own word. No `AccountState` was ever generated, so the
        cache held no account, `venue_connected` was permanently false, and on
        2026-11-04 the container reported **unhealthy** with "the venue has not
        answered" while its own log said `Connected` and reconciliation had
        succeeded.

        That is the third spelling of one bug - first `cache.exec_clients()`,
        which does not exist; then `cache.accounts()`, empty for this reason -
        and each time the argument for the new source was sound and unverified.
        So this asserts the cache, not the call.
        """
        states: list = []
        rig = make_exec(
            FakeBridge(
                account={
                    "login": 5042,
                    "currency": "USD",
                    "equity": 10_000.0,
                    "margin": 250.0,
                    "margin_free": 9_750.0,
                }
            )
        )
        # **`Portfolio.update_account` is the endpoint**, and the portfolio is
        # what calls `cache.add_account` (`portfolio.pyx`). Asserting the cache
        # here would assert a component this rig does not wire, and would fail
        # on correct code - which is how the previous two versions of this
        # check came to be written against the wrong source.
        rig.bus.register(endpoint="Portfolio.update_account", handler=states.append)

        await rig.client._connect()

        assert states, "connected and generated no AccountState: the cache stays empty"
        found = states[-1]
        assert found.account_id == rig.client.account_id
        assert found.is_reported is True, "a balance the broker reported, not one we inferred"
        (balance,) = found.balances
        assert float(balance.total.as_double()) == 10_000.0
        assert float(balance.locked.as_double()) == 250.0
        assert str(balance.currency) == "USD"
        await rig.client._disconnect()

    async def test_a_balance_whose_parts_do_not_sum_is_still_published(self):
        """`total` must equal `locked + free` or Nautilus refuses the balance.

        MT5 defines `margin_free = equity - margin`, so `free` is computed from
        the identity rather than trusted. A broker that breaks the identity is
        worth a warning and is **not** worth failing over - refusing would put
        the healthcheck back where it started.
        """
        states: list = []
        rig = make_exec(
            FakeBridge(
                account={
                    "login": 5042,
                    "currency": "USD",
                    "equity": 1_000.0,
                    "margin": 100.0,
                    "margin_free": 777.0,  # not 900, which is the identity
                }
            )
        )
        rig.bus.register(endpoint="Portfolio.update_account", handler=states.append)

        await rig.client._connect()

        assert states, "a broker that breaks the identity must not cost us the account"
        (balance,) = states[-1].balances
        assert float(balance.total.as_double()) == 1_000.0
        assert float(balance.free.as_double()) == 900.0, (
            "free must come from equity - margin, or the balance is refused outright"
        )
        await rig.client._disconnect()

    async def test_the_autotrading_flag_is_republished_not_only_sent_on_connect(self):
        """**Actors start after clients connect**, so a one-shot publish is missed.

        The heartbeat subscribes to `VENUE_TRADING` when it starts, which
        Nautilus does *after* connecting the execution client - so on
        2026-11-04 it read `can_trade: None` on a node whose log said "the
        terminal will accept orders (terminal_info on connect)". The flag is
        therefore re-read on a timer, and this pins that the refresh exists and
        publishes, rather than pinning the interval.
        """
        seen: list[dict] = []
        rig = make_exec(FakeBridge())
        rig.bus.subscribe(VENUE_TRADING, seen.append)
        await rig.client._connect()
        first = len(seen)
        assert first, "connect published nothing"

        # Drive one refresh directly rather than waiting a minute for the timer.
        await rig.client._check_trading()

        assert len(seen) > first, (
            "the flag is published once and never again, so a subscriber that "
            "starts later never learns it"
        )
        assert seen[-1]["can_trade"] is True
        await rig.client._disconnect()

    async def test_disconnecting_cancels_the_refresh(self):
        """A loop that outlives its client keeps reading a closed bridge."""
        rig = make_exec(FakeBridge())
        await rig.client._connect()
        task = rig.client._refresh
        assert task is not None, "connect started no refresh loop"
        assert not task.done()

        await rig.client._disconnect()

        assert rig.client._refresh is None, "the handle is still held after disconnect"
        # `cancel()` requests; the task reaches cancelled on the next loop pass,
        # so this waits for it rather than asserting on the same tick.
        for _ in range(20):
            if task.done():
                break
            await asyncio.sleep(0.01)
        assert task.done(), "the refresh loop outlived its client and polls a closed bridge"

    async def test_connecting_reads_and_reports_the_terminals_autotrading_flag(self):
        """`account()` cannot answer this, which is why the read exists.

        Both directions, because a reporter that only ever says "off" is not a
        reporter.
        """
        for allowed in (True, False):
            seen: list[dict] = []
            rig = make_exec(FakeBridge(can_trade=allowed))
            rig.bus.subscribe(VENUE_TRADING, seen.append)

            await rig.client._check_trading()

            assert rig.bridge.called("can_trade"), "the flag was never read"
            assert seen, f"allowed={allowed} and nothing was published"
            assert seen[-1]["can_trade"] is allowed, f"allowed={allowed}: {seen}"

    async def test_an_unreadable_flag_publishes_nothing_rather_than_false(self):
        """**Unreadable is not shut.** Publishing `False` when the read failed
        would report a working desk as unable to trade on one dropped request,
        and a flag nobody can trust is a flag nobody reads."""
        seen: list[dict] = []
        rig = make_exec(FakeBridge(can_trade=RuntimeError("the bridge is down")))
        rig.bus.subscribe(VENUE_TRADING, seen.append)

        await rig.client._check_trading()

        assert seen == [], f"a failed read claimed something about the venue: {seen}"

    async def test_a_market_sell_is_a_sell(self):
        rig = make_exec(FakeBridge(order=REJECTION))
        await rig.client._submit_order(_submit(rig, _market(OrderSide.SELL)))
        assert rig.bridge.called("order")[0][0][0]["order_type"] == "SELL"

    async def test_the_config_decides_magic_deviation_and_filling(self):
        rig = make_exec(FakeBridge(order=REJECTION), magic=424_242, deviation=7, filling="FOK")
        await rig.client._submit_order(_submit(rig, _market()))
        body = rig.bridge.called("order")[0][0][0]
        assert (body["magic"], body["deviation"], body["type_filling"]) == (424_242, 7, "FOK")

    async def test_a_rule_tag_stamps_that_rule_s_own_magic(self):
        """**The channel that makes a fill attributable to a rule.**

        `Desk._rule_tag` puts `rule:<name>` on every order it places, Nautilus
        carries tags into the cache, and this client turns that into the rule's
        magic - so the venue never has to know what a strategy profile
        is. It holds only `order.strategy_id`, which is
        `ZonesEdge-BTCUSD_E637`, where `magic_for` wants `zones`.

        Until 2026-11-20 it stamped the bare base on everything, so **all 166
        deals of the preceding fortnight read 777701** and not one could be
        attributed. `magic_for` and `MAGIC_ORDER` existed the whole time with no
        caller in the live path.

        The comment is not a substitute: MT5 caps it at 31 characters and a
        live USDJPY order that day had already lost the date off the front.
        """
        from till_infinity.node.config import DEFAULT_MAGIC, magic_for

        for rule in ("zones", "statespace-surprise", "smc-bos-causal", "identity-arb"):
            rig = make_exec(FakeBridge(order=REJECTION))
            order = _factory().market(
                EURUSD_ID, OrderSide.BUY, Quantity.from_str("0.50"), tags=["ENTRY", f"rule:{rule}"]
            )
            await rig.client._submit_order(_submit(rig, order))
            body = rig.bridge.called("order")[0][0][0]
            assert body["magic"] == magic_for(DEFAULT_MAGIC, rule), rule
            assert body["magic"] != DEFAULT_MAGIC, f"{rule} stamped the base"

    async def test_an_order_with_no_rule_tag_stamps_the_base(self):
        """Which means "ours, but we cannot say which rule" - the honest answer.

        A manual order, a test double, or a leg built before this channel
        existed has no rule tag, and `magic_for("")` answers the base. That is
        what every order did before the wiring, so nothing that was attributed
        becomes less attributed by it.
        """
        rig = make_exec(FakeBridge(order=REJECTION))
        await rig.client._submit_order(_submit(rig, _market()))
        assert rig.bridge.called("order")[0][0][0]["magic"] == MAGIC

    def test_the_default_magic_is_the_one_the_desk_attributes_by(self):
        """**The magic is the only thing that says a fill was ours**, so the
        two places that spell it have to agree.

        `venues/mt5/config.py` declares `magic: int = 777_701` as a literal
        and `strategies/config.py` declares `DEFAULT_MAGIC = 777_701`
        separately - the venue's docstring names `DEFAULT_MAGIC` without
        importing it. Nothing else holds the copies together, and the recorded
        cost of them drifting is `judge-the-desk-on-the-broker-not-the-journal`:
        off by one relabels every strategy as its neighbour, so the fills come
        back attributed to a desk that did not place them.

        Asserted against the constant rather than only against the literal,
        because a test that repeats the number cannot notice the number moving.
        """
        from till_infinity.node.config import DEFAULT_MAGIC

        assert MT5ExecClientConfig().magic == MAGIC
        assert MT5ExecClientConfig().magic == DEFAULT_MAGIC, (
            "the venue stamps orders with a magic the strategies no longer use"
        )

    async def test_the_comment_fits_the_mt5_limit(self):
        """MT5 truncates or rejects a comment past 31 characters."""
        rig = make_exec(FakeBridge(order=REJECTION))
        await rig.client._submit_order(_submit(rig, _market()))
        assert len(rig.bridge.called("order")[0][0][0]["comment"]) <= 31

    def test_a_long_id_keeps_the_end_and_not_the_start(self):
        """**The tail is the part that names the desk.**

        A client order id is `O-<date>-<time>-<trader>-<desk>-<counter>`, so
        the head is a timestamp the terminal already records against the deal
        and the tail is what distinguishes one order from another. Taking the
        first 31 characters was harmless while a desk tag was four characters
        wide; once the tag carries the symbol - which is what stopped two
        desks generating the same ids at all - every comment truncated to the
        same `O-20261105-230145-001-EURUSD_E2` for a desk and for its
        neighbours on other symbols.

        Only ever read by a person looking at the terminal: orders are found
        by `magic` and fills correlated by ticket.
        """
        from till_infinity.venues.mt5.execution import _comment

        long_id = "O-20261105-230145-001-Volatility 75 Index_E270-3"
        got = _comment(long_id)
        assert len(got) <= 31
        assert got.endswith("_E270-3"), got
        assert _comment("O-20261105-230145-001-E270-3") == "O-20261105-230145-001-E270-3"

    async def test_a_limit_order_carries_its_price(self):
        rig = make_exec(FakeBridge(order=REJECTION))
        await rig.client._submit_order(_submit(rig, _limit(price="1.08000")))
        body = rig.bridge.called("order")[0][0][0]
        assert body["price"] == 1.08

    async def test_a_market_order_carries_no_price(self):
        rig = make_exec(FakeBridge(order=REJECTION))
        await rig.client._submit_order(_submit(rig, _market()))
        assert "price" not in rig.bridge.called("order")[0][0][0]

    async def test_submitted_is_announced_before_the_bridge_is_asked(self):
        """The engine must see the order as in flight before it can be filled."""
        rig = make_exec(FakeBridge(order=lambda body: rig.processed.append("bridge") or REJECTION))
        await rig.client._submit_order(_submit(rig, _market()))
        assert [e if isinstance(e, str) else type(e).__name__ for e in rig.processed[:2]] == [
            "OrderSubmitted",
            "bridge",
        ]

    @pytest.mark.parametrize(
        "raw",
        [
            REJECTION,
            {"success": True, "result": {"retcode": 10013, "comment": "Invalid request"}},
            {},
        ],
    )
    async def test_a_refusal_is_a_rejection_with_the_brokers_reason(self, raw):
        rig = make_exec(FakeBridge(order=raw))
        await rig.client._submit_order(_submit(rig, _market()))
        rejected = rig.events(OrderRejected)
        assert len(rejected) == 1
        assert rejected[0].reason
        assert not rig.events(OrderFilled)
        assert not rig.events(OrderAccepted)

    async def test_a_bridge_error_on_the_submit_is_a_rejection_that_names_the_status(self):
        """13 orders died as `reason='UNKNOWN'` because this exception escaped.

        `_send` raises `BridgeError` with the status code and the body. Letting
        it propagate left Nautilus's own wrapper, which logs the *command* and
        not the exception, so the only trace was `Error on 'submit_order:
        SubmitOrder(...)'`. The engine then polled five times for an
        `OrderStatusReport`, got none, and invented
        `OrderRejected(reason='UNKNOWN')` itself. On 2026-11-08/09 that is
        every order this desk had ever sent: 13 submitted, 0 accepted, 0
        filled, three rule classes, nine instruments, one venue fault.

        The status code is asserted because it is the whole diagnostic value: a
        422 is the body's shape, a 500 is the terminal, and without it the
        alert cannot tell them apart.
        """
        rig = make_exec(FakeBridge(order=BridgeError("POST /trading/order -> 422: sl required")))
        await rig.client._submit_order(_submit(rig, _market()))
        rejected = rig.events(OrderRejected)
        assert len(rejected) == 1
        assert "422" in rejected[0].reason
        assert not rig.events(OrderAccepted)
        assert not rig.events(OrderFilled)

    async def test_a_bracket_refused_by_the_bridge_rejects_every_leg(self):
        """A bracket is one request, so its stop and target share the entry's fate.

        The control for the test above: a leg left `INITIALIZED` is the engine
        waiting forever on a venue that was never told about it.
        """
        rig = make_exec(FakeBridge(order=BridgeError("POST /trading/order -> 500: terminal")))
        await rig.client._submit_order_list(_submit_list(rig, _bracket()))
        assert len(rig.events(OrderRejected)) == 3
        assert all("500" in event.reason for event in rig.events(OrderRejected))

    async def test_the_rejection_names_the_brokers_comment(self):
        rig = make_exec(FakeBridge(order=REJECTION))
        await rig.client._submit_order(_submit(rig, _market()))
        assert rig.events(OrderRejected)[0].reason == "Request rejected"

    @pytest.mark.parametrize(
        "raw",
        [
            {"success": True, "result": {"order": 9, "volume": 0.5, "price": 1.1}},
            {"success": True, "result": {"retcode": 0, "order": 9}},
            {"success": True},
            {"result": {"retcode": 10009, "order": 9, "volume": 0.5, "price": 1.1}},
        ],
    )
    async def test_an_answer_without_a_positive_signal_is_a_rejection_not_a_fill(self, raw):
        """`retcode` 0 used to be OK, and a 404 reads as `{}`, so silence was 'done'.

        A real `order_send` never returns 0. The bridge not answering must not
        be distinguishable from the broker agreeing, so the absence of a
        failure is not a success: it needs `success: true` *and* 10008/10009.
        """
        rig = make_exec(FakeBridge(order=raw))
        await rig.client._submit_order(_submit(rig, _market()))
        assert len(rig.events(OrderRejected)) == 1
        assert not rig.events(OrderAccepted)
        assert not rig.events(OrderFilled)

    async def test_nothing_on_the_submit_path_reaches_the_framework_unnamed(self):
        """**Replaces a test that asserted the opposite**, deliberately.

        `test_a_bridge_that_raises_propagates_to_the_framework` pinned the old
        behaviour with the words "asserted so nobody mistakes the silence for
        handling... nothing here ever generates a rejection for a transport
        failure". It was recording the gap, not defending it, and on
        2026-11-09 that gap was every order the desk had sent.

        The reason is the exception's type and message, because `UNKNOWN` is
        the engine's word for "the client said nothing" and an exception can
        always say something. Three raisers are swept rather than one: a
        failure resolving the instrument and a failure reading the symbol's
        filling mode both happen *before* the submitted event, where the order
        would otherwise sit `INITIALIZED` with nothing said at all.
        """
        rig = make_exec(FakeBridge(order=BridgeError("POST -> 500")))
        await rig.client._submit_order(_submit(rig, _market()))
        rejected = rig.events(OrderRejected)
        assert len(rejected) == 1
        assert "500" in rejected[0].reason

        # **Any exception, not only the transport's.** The narrow catch around
        # the send would leave a failure in the instrument lookup or the
        # filling-mode read sitting `INITIALIZED` with nothing said, which is
        # worse than a rejection: the engine has no event to resolve at all.
        async def boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("the instrument could not be resolved")

        rig = make_exec()
        rig.client._place = boom
        await rig.client._submit_order(_submit(rig, _market()))
        rejected = rig.events(OrderRejected)
        assert len(rejected) == 1, "an unexpected exception told the engine nothing"
        assert rejected[0].reason not in ("", "UNKNOWN"), "the last resort is still a reason"
        assert "RuntimeError" in rejected[0].reason
        assert "could not be resolved" in rejected[0].reason

    async def test_a_filled_market_order_is_accepted_then_filled(self):
        raw = {
            "success": True,
            "result": {"retcode": 10009, "order": 55, "volume": 0.5, "price": 1.0851},
        }
        rig = make_exec(FakeBridge(order=raw))
        await rig.client._submit_order(_submit(rig, _market()))
        assert [type(e).__name__ for e in rig.processed] == [
            "OrderSubmitted",
            "OrderAccepted",
            "OrderFilled",
        ]
        fill = rig.events(OrderFilled)[0]
        assert fill.last_qty == Quantity(0.5, 2)
        assert fill.last_px == Price(1.0851, 5)
        assert fill.venue_order_id == VenueOrderId("55")
        assert fill.position_id == PositionId("55")

    async def test_placed_is_accepted_and_never_filled(self):
        """10008 is PLACED: a working order, not a position.

        The first version emitted `OrderAccepted` and `OrderFilled` for it, so
        a resting order gave the desk a position it did not have.
        """
        raw = {"success": True, "result": {"retcode": 10008, "order": 55, "price": 1.0851}}
        rig = make_exec(FakeBridge(order=raw))
        await rig.client._submit_order(_submit(rig, _market()))
        assert len(rig.events(OrderAccepted)) == 1
        assert not rig.events(OrderFilled)

    async def test_a_limit_order_is_accepted_when_placed_even_if_the_code_is_done(self):
        """For a pending order DONE means placed, not filled."""
        raw = {"success": True, "result": {"retcode": 10009, "order": 77, "price": 1.08}}
        rig = make_exec(FakeBridge(order=raw))
        await rig.client._submit_order(_submit(rig, _limit()))
        assert len(rig.events(OrderAccepted)) == 1
        assert not rig.events(OrderFilled)

    async def test_a_done_with_no_price_is_priced_from_the_deals(self):
        raw = {"success": True, "result": {"retcode": 10009, "order": 55}}
        deal = _deal(ticket=9001, order=55, volume=0.5, price=1.0853)
        rig = make_exec(FakeBridge(order=raw, deals=[deal]))
        await rig.client._submit_order(_submit(rig, _market()))
        (fill,) = rig.events(OrderFilled)
        assert fill.last_px == Price(1.0853, 5)
        assert str(fill.trade_id) == "9001"

    async def test_a_done_with_no_price_and_no_deal_is_never_a_fill_at_zero(self):
        """Not rejected either: the broker may hold the position.

        Rejecting would tell the engine there is no position when there is one,
        which is how a desk opens a second. It stays accepted and the next
        position report finds it.
        """
        raw = {"success": True, "result": {"retcode": 10009, "order": 55}}
        rig = make_exec(FakeBridge(order=raw, deals=[]))
        await rig.client._submit_order(_submit(rig, _market()))
        assert len(rig.events(OrderAccepted)) == 1
        assert not rig.events(OrderFilled)
        assert not rig.events(OrderRejected)

    async def test_a_done_with_no_ticket_is_rejected_not_tracked_as_order_zero(self):
        raw = {"success": True, "result": {"retcode": 10009, "volume": 0.5, "price": 1.1}}
        rig = make_exec(FakeBridge(order=raw))
        await rig.client._submit_order(_submit(rig, _market()))
        assert len(rig.events(OrderRejected)) == 1
        assert not rig.events(OrderAccepted)

    async def test_a_stop_order_is_refused_rather_than_sent_as_a_market_order(self):
        """A stop has no `price`, so `has_price` was False and it went out as a market order."""
        order = _factory().stop_market(
            EURUSD_ID, OrderSide.BUY, Quantity.from_str("0.50"), Price.from_str("1.09")
        )
        rig = make_exec()
        await rig.client._submit_order(_submit(rig, order))
        assert not rig.bridge.called("order")
        assert "not supported" in rig.events(OrderRejected)[0].reason

    async def test_a_rejection_reason_is_redacted_before_it_is_shortened(self):
        """**Cutting the text first can split the key and defeat the redaction.**

        `_scrub` removes the API key by matching it, so a reason truncated
        before scrubbing can leave the pattern unmatchable and put the first
        half of a credential into an event that is logged and published. The
        key is placed so that the 200-character bound falls *inside* it, which
        is the only arrangement that tells the two orderings apart.
        """
        key = "sk-" + "K" * 40
        # The 200-character bound must fall **inside** the key, which is the
        # only arrangement that tells the two orderings apart. The first
        # version of this test padded too far, so the cut landed before the
        # key began and both orderings passed - a test that could not fail
        # for its own reason. The padding is computed and the straddle is
        # asserted, so a change to the prefix cannot quietly undo it.
        prefix = "cannot read the terminal's book: "
        starts_at = 190
        padding = "x" * (starts_at - len(prefix))
        assert len(prefix + padding) == starts_at
        assert starts_at < 200 < starts_at + len(key), "the bound no longer splits the key"

        rig = make_exec(FakeBridge(positions=BridgeError(padding + key + "trailing")), api_key=key)
        order = _factory().stop_market(
            EURUSD_ID,
            OrderSide.SELL,
            Quantity.from_str("0.50"),
            Price.from_str("1.07000"),
            reduce_only=True,
        )
        assert rig.client._cfg.api_key == key, "the rig must use the key under test"
        await rig.client._submit_order(_submit(rig, order))

        reason = rig.events(OrderRejected)[0].reason
        assert len(reason) <= 200, f"the bound was lost: {len(reason)}"
        # Not just the whole key: any run of it long enough to be useful.
        assert key not in reason
        assert key[:8] not in reason, f"a fragment of the key survived: {reason!r}"

    async def test_a_reduce_only_stop_becomes_the_positions_stop(self):
        """**The fallback that could never land, and it left a position naked.**

        `EdgeEntry` brackets where it can and otherwise sends a bare market
        order, attaching the stop on the fill as a reduce-only `STOP_MARKET` -
        the path whose own docstring says a poll "has a window in which a
        filled position has no stop, and that window is exactly when a fast
        move would find it". This client refused that order as an unsupported
        type, so `protective_stop = True` was a claim the venue path could not
        honour.

        Measured on 2026-11-09: BTCUSD short 0.1 from a bare entry sat at
        `sl 0.0 tp 0.0` carrying this desk's magic. MT5 has no separate stop
        order - a stop is a field on the position - which is the translation
        `_place` already performs for a bracket's legs.
        """
        terminal = Terminal(positions=[_held(sl=0.0, tp=1.0900)])
        rig = make_exec(terminal.bridge)
        order = _factory().stop_market(
            EURUSD_ID,
            OrderSide.SELL,
            Quantity.from_str("0.50"),
            Price.from_str("1.07000"),
            reduce_only=True,
        )
        await rig.client._submit_order(_submit(rig, order))

        assert not rig.bridge.called("order"), "a stop must not be sent as an order"
        assert terminal.positions[0]["sl"] == pytest.approx(1.07000), "the stop did not land"
        # **The target is carried through, not cleared.** `/positions/modify`
        # sets both fields at once, so passing 0 would drop a target the
        # position is already holding.
        assert terminal.positions[0]["tp"] == pytest.approx(1.0900)
        accepted = rig.events(OrderAccepted)
        assert len(accepted) == 1, f"{rig.events(OrderRejected)}"
        # `<ticket>-SL`, the same id a bracket leg gets, so a later trail
        # resolves to the position rather than to a non-existent order.
        assert str(accepted[0].venue_order_id) == "55-SL"
        assert rig.client._ticket(accepted[0].venue_order_id) == 55

    async def test_an_unverified_stop_is_still_written_to_the_record(self, tmp_path, monkeypatch):
        """**The hole that left two positions naked for six hours.**

        `_protect` writes the record only where it could read the position back
        and confirm the legs. On the third path - the modify was not refused and
        the position cannot be read - it returns "nothing missing", so the order
        is accepted and the stop is claimed as landed, and `_remember` never
        runs.

        That claim then has nothing behind it. The sweep's cache is empty after
        any restart (reconciliation rebuilds a position without its bracket
        legs), so the record is the only durable source, and the sweep says
        exactly what it finds: "none on record to copy". On 2026-11-11 EURUSD
        and Germany 40 sat stopless from 13:52 and 18:29 on that path.

        **The optimistic verdict is kept**, because a missing row is not
        evidence a position is naked and rejecting on one rejected the legs of
        positions the broker was protecting. What changes is that the stop the
        desk asked for is written down, so the next sweep has something to
        repair a genuinely naked position with.
        """
        from till_infinity.venues.mt5 import execution as mod

        monkeypatch.setattr(mod, "PROTECTION_PATH", tmp_path / "protection.json")
        # A terminal that takes the modify and then cannot show the position.
        rig = make_exec(FakeBridge(positions=[], modify=DONE_ENVELOPE))
        missing, why = await rig.client._protect(77, sl=1.07000, tp=1.09000, instrument=_eurusd())
        assert missing == frozenset(), f"an unreadable position was called naked: {why}"

        recorded = rig.client._protections()
        assert "77" in recorded, "the stop was claimed as landed and written nowhere"
        assert recorded["77"]["sl"] == pytest.approx(1.07000)
        assert recorded["77"]["tp"] == pytest.approx(1.09000)
        # Flagged, because a reader has to be able to tell a leg the broker
        # confirmed from one this process only asked for.
        assert recorded["77"].get("confirmed") is False

    async def test_a_confirmed_stop_is_recorded_as_confirmed(self, tmp_path, monkeypatch):
        """The control. Without it, "unverified legs are recorded" cannot be
        told from "every leg is recorded as unverified", and the distinction is
        the only thing the flag is for."""
        from till_infinity.venues.mt5 import execution as mod

        monkeypatch.setattr(mod, "PROTECTION_PATH", tmp_path / "protection.json")
        terminal = Terminal(positions=[_held(sl=0.0, tp=0.0)])
        rig = make_exec(terminal.bridge)
        missing, _ = await rig.client._protect(55, sl=1.07000, tp=1.09000, instrument=_eurusd())
        assert missing == frozenset()
        assert rig.client._protections()["55"].get("confirmed") is True

    async def test_a_refused_modify_with_no_position_records_nothing(self, tmp_path, monkeypatch):
        """A refusal with nothing to look at is already reported as
        unprotected, and must not also leave a record implying a stop was
        asked for and taken - the sweep would then copy a leg the terminal has
        already said it would not take."""
        from till_infinity.venues.mt5 import execution as mod

        monkeypatch.setattr(mod, "PROTECTION_PATH", tmp_path / "protection.json")
        rig = make_exec(FakeBridge(positions=[], modify=BridgeError("Invalid stops")))
        missing, why = await rig.client._protect(88, sl=1.07000, tp=0.0, instrument=_eurusd())
        assert "sl" in missing, "a refused stop over an unreadable position read as landed"
        assert "Invalid stops" in why, f"the refusal was not carried back: {why}"
        assert "88" not in rig.client._protections()

    async def test_the_sweep_repairs_from_an_unverified_record(self, tmp_path, monkeypatch):
        """**End to end, and the whole point.** A naked position with nothing
        in the cache is repaired from the record on the next pass, which is the
        pass that did not happen for EURUSD and Germany 40."""
        from till_infinity.venues.mt5 import execution as mod

        monkeypatch.setattr(mod, "PROTECTION_PATH", tmp_path / "protection.json")
        # The attach happens against a terminal that cannot show the position.
        rig = make_exec(FakeBridge(positions=[], modify=DONE_ENVELOPE))
        await rig.client._protect(55, sl=1.07000, tp=0.0, instrument=_eurusd())

        # The next sweep sees the position, naked, with an empty cache.
        terminal = Terminal(positions=[_held(sl=0.0, tp=0.0)])
        rig.client._bridge = terminal.bridge
        repaired = await rig.client._repair_unprotected()

        assert repaired == 1, "the sweep repaired nothing"
        assert terminal.positions[0]["sl"] == pytest.approx(1.07000), "the record was not used"

    async def test_an_attached_stop_goes_on_the_position_it_would_close(self):
        """**Hedging holds a stack, and `next()` takes whichever comes first.**

        A reduce-only SELL stop protects a *long*. With a short open on the
        same symbol - which is normal on this account, and is exactly what the
        close bug used to leave behind - the first matching row can be the
        short, and the stop then lands on a position it would not close while
        the one it was sized for stays bare.

        Newest-first among the unprotected, because the stop arrives on the
        fill of the entry that just opened.
        """
        terminal = Terminal(
            positions=[
                _held(ticket=30, type=1, sl=0.0, tp=0.0, time=100),  # a short
                _held(ticket=31, type=0, sl=0.0, tp=0.0, time=200),  # the long
            ]
        )
        rig = make_exec(terminal.bridge)
        order = _factory().stop_market(
            EURUSD_ID,
            OrderSide.SELL,
            Quantity.from_str("0.50"),
            Price.from_str("1.07000"),
            reduce_only=True,
        )
        await rig.client._submit_order(_submit(rig, order))

        by = {r["ticket"]: r for r in terminal.positions}
        assert by[31]["sl"] == pytest.approx(1.07000), "the long was left bare"
        assert by[30]["sl"] == pytest.approx(0.0), "the stop landed on the short"
        accepted = rig.events(OrderAccepted)
        assert len(accepted) == 1, f"{rig.events(OrderRejected)}"
        assert str(accepted[0].venue_order_id) == "31-SL"

    async def test_an_attached_stop_prefers_a_position_that_has_none(self):
        """Among several on the closing side, the bare one is the one that
        needs it. Protecting an already-protected position would overwrite a
        stop the desk is trailing and leave the new one naked."""
        terminal = Terminal(
            positions=[
                _held(ticket=40, type=0, sl=1.0500, tp=0.0, time=100),
                _held(ticket=41, type=0, sl=0.0, tp=0.0, time=200),
            ]
        )
        rig = make_exec(terminal.bridge)
        order = _factory().stop_market(
            EURUSD_ID,
            OrderSide.SELL,
            Quantity.from_str("0.50"),
            Price.from_str("1.07000"),
            reduce_only=True,
        )
        await rig.client._submit_order(_submit(rig, order))

        by = {r["ticket"]: r for r in terminal.positions}
        assert by[41]["sl"] == pytest.approx(1.07000), "the bare position was skipped"
        assert by[40]["sl"] == pytest.approx(1.0500), "a trailed stop was overwritten"

    async def test_a_reduce_only_stop_with_no_position_is_rejected_not_ignored(self):
        """This process believes it holds something the broker does not.

        The one thing worse than an unprotected position is an unprotected
        position reported as protected, so this is a rejection the strategy
        sees rather than a quiet no-op.
        """
        rig = make_exec(Terminal(positions=[]).bridge)
        order = _factory().stop_market(
            EURUSD_ID,
            OrderSide.SELL,
            Quantity.from_str("0.50"),
            Price.from_str("1.07000"),
            reduce_only=True,
        )
        await rig.client._submit_order(_submit(rig, order))
        assert not rig.events(OrderAccepted)
        assert "no open EURUSD position" in rig.events(OrderRejected)[0].reason

    async def test_a_reduce_only_market_order_closes_by_ticket_rather_than_opening(self):
        """**The one that cost money.** This account is a hedging account -
        `test_mt5_live.py` records the live terminal answering `margin_mode: 2`
        - and on a hedging account an opposite-side market order opens a second
        position rather than closing the first.

        So every exit this desk sent went out as a bare `SELL` and the terminal
        did what it was asked: on 2026-11-11 a `ZonesEdge-BTCUSD` long reported
        closed at -3.01 while the broker was left holding a short, with no stop,
        no target and no rule watching it.

        `Bridge.close_position` sends the opposite deal **with `position` set**,
        which is the one thing that makes MT5 reduce. It had existed and been
        tested the whole time and this client had never called it.
        """
        terminal = Terminal(positions=[_held()])
        rig = make_exec(terminal.bridge)
        order = _factory().market(
            EURUSD_ID, OrderSide.SELL, Quantity.from_str("0.50"), reduce_only=True
        )
        await rig.client._submit_order(_submit(rig, order))

        assert not rig.bridge.called("order"), "a close must not be sent as a new order"
        assert rig.bridge.called("close_position"), "the close route was not used"
        assert terminal.positions == [], "the position is still open at the broker"
        filled = rig.events(OrderFilled)
        assert len(filled) == 1, f"{rig.events(OrderRejected)}"
        assert float(filled[0].last_qty) == pytest.approx(0.50)
        assert float(filled[0].last_px) == pytest.approx(1.08500)

    async def test_a_close_names_the_ticket_and_the_volume(self):
        """A close that did not carry both would be a close of something else.

        MT5 reduces the position the request names, so the ticket is the whole
        instruction; the volume is what makes a partial close partial rather
        than a flatten.
        """
        terminal = Terminal(positions=[_held(ticket=77, volume=1.0)])
        rig = make_exec(terminal.bridge)
        order = _factory().market(
            EURUSD_ID, OrderSide.SELL, Quantity.from_str("0.40"), reduce_only=True
        )
        await rig.client._submit_order(_submit(rig, order))

        sent = [call for call in rig.bridge.calls if call[0] == "close_position"]
        assert sent, "the close route was not used"
        assert sent[0][1] == (77, 0.40), f"sent {sent}"
        assert terminal.positions[0]["volume"] == pytest.approx(0.6), "it flattened a partial"

    async def test_a_close_reports_one_order_ticket_and_the_position_s_own(self):
        """**The accept and the fill must name the same order, or neither counts.**

        A close is a new order against an existing position, so MT5 hands back
        a fresh order ticket while the position keeps its own. The accept named
        the *position* ticket and the fill named the *order* ticket, and
        `Order.apply` compares them:

            ValueError('self.venue_order_id' ... of 5841773518 was not equal
            to 'event.venue_order_id' ... of 5841785650)

        So the fill never applied. On 2026-11-20 the live desk logged 32 fills,
        12 `PositionOpened` and **zero** `PositionClosed` in a day - every exit
        on USDCAD, UK Brent Oil and BNBUSD raised this and was then papered
        over by reconciliation inferring a fill under a random client order id.

        The position id matters for the same reason in the other direction: a
        fill that names the closing order as its position tells the engine an
        unknown position closed and leaves the real one open forever.
        """
        terminal = Terminal(positions=[_held(ticket=77, volume=0.40)])
        rig = make_exec(terminal.bridge)
        order = _factory().market(
            EURUSD_ID, OrderSide.SELL, Quantity.from_str("0.40"), reduce_only=True
        )
        await rig.client._submit_order(_submit(rig, order))

        accepted = rig.events(OrderAccepted)
        filled = rig.events(OrderFilled)
        assert len(accepted) == 1, f"{rig.events(OrderRejected)}"
        assert len(filled) == 1, f"{rig.events(OrderRejected)}"
        assert accepted[0].venue_order_id == filled[0].venue_order_id, (
            "the accept and the fill named different orders, which Order.apply rejects"
        )
        # The fake answers a close with `order: 900 + ticket`, as the terminal
        # does with a ticket of its own.
        assert str(filled[0].venue_order_id) == "977", "not the closing order's ticket"
        assert str(filled[0].position_id) == "77", "not the position's own ticket"

    async def test_a_close_walks_a_hedged_stack_until_the_volume_is_met(self):
        """**Hedging holds a stack, and the engine holds one position.**

        A rule that adds to a winner leaves several tickets on one symbol while
        Nautilus carries one aggregate, so a close for the aggregate quantity
        is not one ticket's close. Oldest first, which is what a reader means
        by closing a position.
        """
        terminal = Terminal(
            positions=[
                _held(ticket=10, volume=0.30, time=100),
                _held(ticket=11, volume=0.30, time=200),
            ]
        )
        rig = make_exec(terminal.bridge)
        order = _factory().market(
            EURUSD_ID, OrderSide.SELL, Quantity.from_str("0.50"), reduce_only=True
        )
        await rig.client._submit_order(_submit(rig, order))

        closed = [call[1] for call in rig.bridge.calls if call[0] == "close_position"]
        assert closed == [(10, 0.30), (11, 0.20)], f"closed {closed}"
        assert [r["ticket"] for r in terminal.positions] == [11]
        assert terminal.positions[0]["volume"] == pytest.approx(0.10)
        assert float(rig.events(OrderFilled)[0].last_qty) == pytest.approx(0.50)

    async def test_a_close_prefers_the_ticket_the_engine_named(self):
        """**Which of a stack the engine actually meant.** Oldest-first is the
        fallback, not the rule: `Strategy.close_position` submits with
        `position_id=position.id`, and this client's own fills set
        `venue_position_id` to the MT5 ticket - so the id resolves straight
        back to the position being closed even when it is not the oldest.
        """
        terminal = Terminal(
            positions=[
                _held(ticket=20, volume=0.50, time=100),
                _held(ticket=21, volume=0.50, time=200),
            ]
        )
        rig = make_exec(terminal.bridge)
        order = _factory().market(
            EURUSD_ID, OrderSide.SELL, Quantity.from_str("0.50"), reduce_only=True
        )
        # The engine's position for this order points at the newer ticket.
        rig.client._named_ticket = lambda _order: 21

        await rig.client._submit_order(_submit(rig, order))

        closed = [call[1] for call in rig.bridge.calls if call[0] == "close_position"]
        assert closed == [(21, 0.50)], f"closed {closed}"
        assert [r["ticket"] for r in terminal.positions] == [20], "it closed the wrong leg"

    async def test_a_close_will_not_touch_a_position_on_its_own_side(self):
        """**The check whose absence let a close open a position.**

        A `SELL` closes a long. A short on the same symbol is not something a
        reduce-only sell may touch, and under hedging both can be open at once
        - which is exactly the state the bug leaves behind.
        """
        terminal = Terminal(positions=[_held(ticket=12, type=1)])
        rig = make_exec(terminal.bridge)
        order = _factory().market(
            EURUSD_ID, OrderSide.SELL, Quantity.from_str("0.50"), reduce_only=True
        )
        await rig.client._submit_order(_submit(rig, order))

        assert not rig.bridge.called("close_position"), "it closed a position facing the same way"
        assert not rig.bridge.called("order"), "it fell back to opening one"
        assert "no open EURUSD position" in rig.events(OrderRejected)[0].reason
        assert len(terminal.positions) == 1

    async def test_a_close_with_nothing_to_close_is_rejected_not_sent(self):
        """Believing this process holds what the broker does not is the state
        to surface. Falling back to a plain market order is the behaviour being
        fixed, so it must not be the failure path either."""
        rig = make_exec(Terminal(positions=[]).bridge)
        order = _factory().market(
            EURUSD_ID, OrderSide.SELL, Quantity.from_str("0.50"), reduce_only=True
        )
        await rig.client._submit_order(_submit(rig, order))

        assert not rig.bridge.called("order")
        assert not rig.events(OrderFilled)
        assert "no open EURUSD position" in rig.events(OrderRejected)[0].reason

    async def test_a_close_only_claims_what_the_terminal_confirmed(self):
        """A refused close must not report a fill. The engine believing it is
        flat while the broker is not is the whole failure - a fabricated fill
        reproduces it through a different door."""
        rig = make_exec(Terminal(positions=[_held()], close_position={}).bridge)
        order = _factory().market(
            EURUSD_ID, OrderSide.SELL, Quantity.from_str("0.50"), reduce_only=True
        )
        await rig.client._submit_order(_submit(rig, order))

        assert not rig.events(OrderFilled), "an unconfirmed close reported a fill"
        assert rig.events(OrderRejected)

    async def test_a_market_order_that_is_not_reduce_only_still_opens(self):
        """**The control, and it is what keeps the change scoped.**

        Without it, "a reduce-only market order closes" cannot be told from
        "every market order is quietly turned into a close" - which would make
        the desk unable to open anything at all.
        """
        terminal = Terminal(positions=[_held()])
        rig = make_exec(terminal.bridge)
        await rig.client._submit_order(_submit(rig, _market(OrderSide.SELL)))

        assert rig.bridge.called("order"), "an entry was not sent"
        assert not rig.bridge.called("close_position")
        assert len(terminal.positions) == 1

    async def test_a_stop_that_is_not_reduce_only_is_still_refused(self):
        """**The control, and it is what keeps the change scoped.**

        A stop that is not `reduce_only` is somebody asking for an entry this
        client cannot express, not protection for a position it holds. Without
        this, "a reduce-only stop is handled" cannot be told from "every stop
        is quietly turned into a position modify" - which would set a stop on
        an unrelated position on the same symbol.
        """
        terminal = Terminal(positions=[_held(sl=0.0)])
        rig = make_exec(terminal.bridge)
        order = _factory().stop_market(
            EURUSD_ID, OrderSide.BUY, Quantity.from_str("0.50"), Price.from_str("1.09")
        )
        await rig.client._submit_order(_submit(rig, order))
        assert "not supported" in rig.events(OrderRejected)[0].reason
        assert terminal.positions[0]["sl"] == pytest.approx(0.0), "it modified a position anyway"

    async def test_a_stop_and_target_the_strategy_attached_are_passed_through(self):
        rig = make_exec(FakeBridge(order=REJECTION))
        command = SubmitOrder(
            TestIdStubs.trader_id(),
            TestIdStubs.strategy_id(),
            _market(),
            UUID4(),
            time.time_ns(),
            None,
            ClientId("MT5"),
            {"sl": 1.08, "tp": 1.09},
        )
        await rig.client._submit_order(command)
        body = rig.bridge.called("order")[0][0][0]
        assert (body["sl"], body["tp"]) == (1.08, 1.09)

    async def test_no_stop_is_invented_when_none_is_attached(self):
        rig = make_exec(FakeBridge(order=REJECTION))
        await rig.client._submit_order(_submit(rig, _market()))
        assert "sl" not in rig.bridge.called("order")[0][0][0]

    async def test_an_order_for_a_symbol_the_terminal_does_not_list_is_rejected(self):
        """It used to raise `AttributeError` on `None.size_precision`."""
        rig = make_exec(FakeBridge(symbol_info={}), loaded=False)
        await rig.client._submit_order(_submit(rig, _market()))
        (rejected,) = rig.events(OrderRejected)
        assert "not a symbol" in rejected.reason
        assert not rig.bridge.called("order")

    async def test_an_order_for_an_instrument_not_yet_loaded_loads_it_and_goes_through(self):
        """One of the defects this file was written for: the execution client's
        provider was never loaded.

        The data client loads instruments on connect and the execution client
        did not, so its provider was empty and the first order of a session
        looked exactly like the refusal above - a rejection reading "not a
        symbol" for a symbol the terminal lists perfectly well. The pair of
        tests has to stay a pair for that reason: either one alone passes for
        the wrong provider.
        """
        rig = make_exec(FakeBridge(order=REJECTION), loaded=False)
        await rig.client._submit_order(_submit(rig, _market()))
        assert rig.bridge.called("order")


def _held(**row: Any) -> dict:
    """An open position of this desk's, with a stop and a target."""
    return {
        "ticket": 55,
        "symbol": "EURUSD",
        "type": 0,
        "volume": 0.5,
        "magic": MAGIC,
        "sl": 1.0800,
        "tp": 1.0900,
        **row,
    }


class Terminal:
    """A bridge with a book: modifies change the rows the listings return.

    The fix for 'false success' needs a fake that can *disagree* with an
    envelope, so state lives here and the envelope is independent of it.
    """

    def __init__(self, positions=(), pending=(), deals=(), **responses: Any) -> None:
        self.positions = (
            [] if isinstance(positions, BaseException) else [dict(r) for r in positions]
        )
        self.pending = [] if isinstance(pending, BaseException) else [dict(r) for r in pending]
        self.applies = True
        wiring: dict[str, Any] = {
            "positions": positions
            if isinstance(positions, BaseException)
            else lambda: [dict(r) for r in self.positions],
            "pending": pending
            if isinstance(pending, BaseException)
            else lambda: [dict(r) for r in self.pending],
            "deals": deals if isinstance(deals, BaseException) else list(deals),
            "modify": self._modify,
            "modify_order": self._move,
            "cancel": self._cancel,
            "close_position": self._close,
        }
        wiring.update(responses)
        self.bridge = FakeBridge(**wiring)

    def _modify(self, ticket, sl, tp):
        if self.applies:
            for row in self.positions:
                if row["ticket"] == ticket:
                    row["sl"], row["tp"] = sl, tp
        return DONE_ENVELOPE

    def _move(self, ticket, price):
        if self.applies:
            for row in self.pending:
                if row["ticket"] == ticket:
                    row["price_open"] = price
        return DONE_ENVELOPE

    def _cancel(self, ticket):
        self.pending = [r for r in self.pending if r["ticket"] != ticket]
        return DONE_ENVELOPE

    def _close(self, ticket, volume=None):
        """Reduce or remove a position, **by ticket**, as MT5 does.

        The whole point of the route: a close names the position it reduces.
        A fake that ignored the ticket could not tell a close from a new
        order, which is the bug this models.
        """
        for row in self.positions:
            if row["ticket"] != ticket:
                continue
            left = float(row["volume"]) - float(volume if volume is not None else row["volume"])
            if left > 1e-12:
                row["volume"] = left
            else:
                self.positions = [r for r in self.positions if r["ticket"] != ticket]
            return {
                "success": True,
                "result": {
                    "retcode": 10009,
                    "order": 900 + ticket,
                    "deal": 800 + ticket,
                    "price": 1.08500,
                },
            }
        return {"success": False, "result": {"retcode": 10013, "comment": "no such position"}}


class TestModifyAndCancel:
    """What the client sends to move or cancel, and that the engine hears the truth.

    The first version sent the request and returned, so an order stayed
    `PENDING_UPDATE` for good. The second announced success on the absence of
    a failure: an empty reply, a failed listing and a retcode of 0 all read as
    'done'. These tests give the fake a book that can disagree with the reply.
    """

    def _modify(self, rig, venue_order_id: VenueOrderId | None, price=None, trigger=None):
        order = _limit()
        rig.client._cache.add_order(order)
        return ModifyOrder(
            TestIdStubs.trader_id(),
            TestIdStubs.strategy_id(),
            EURUSD_ID,
            order.client_order_id,
            venue_order_id,
            None,
            price,
            trigger,
            UUID4(),
            time.time_ns(),
            ClientId("MT5"),
        )

    def _cancel(self, rig, venue_order_id: VenueOrderId | None) -> CancelOrder:
        order = _limit()
        rig.client._cache.add_order(order)
        return CancelOrder(
            TestIdStubs.trader_id(),
            TestIdStubs.strategy_id(),
            EURUSD_ID,
            order.client_order_id,
            venue_order_id,
            UUID4(),
            time.time_ns(),
            ClientId("MT5"),
        )

    # ── a position's stop and target ──

    async def test_a_target_only_modify_keeps_the_stop_the_position_has(self):
        """The worst of the fail-open paths: `sl=0` removes the stop in MT5.

        The first version sent `float(trigger_price or 0.0)`, so a modify that
        moved only the target came back with no stop at all.
        """
        terminal = Terminal(positions=[_held()])
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        )
        assert rig.bridge.called("modify") == [((55, 1.08, 1.095), {})]
        assert rig.events(OrderUpdated)

    async def test_a_stop_only_modify_keeps_the_target(self):
        terminal = Terminal(positions=[_held()])
        rig = make_exec(terminal.bridge)
        command = self._modify(rig, VenueOrderId("55"), None, Price.from_str("1.0820"))
        await rig.client._modify_order(command)
        assert rig.bridge.called("modify") == [((55, 1.082, 1.09), {})]

    async def test_both_sides_are_sent_as_given(self):
        terminal = Terminal(positions=[_held()])
        rig = make_exec(terminal.bridge)
        command = self._modify(
            rig, VenueOrderId("55"), Price.from_str("1.09500"), Price.from_str("1.07")
        )
        await rig.client._modify_order(command)
        assert rig.bridge.called("modify") == [((55, 1.07, 1.095), {})]

    async def test_a_modify_that_changes_nothing_is_refused_before_the_bridge(self):
        terminal = Terminal(positions=[_held()])
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(self._modify(rig, VenueOrderId("55")))
        assert not rig.bridge.called("modify")
        assert "neither a stop nor a target" in rig.events(OrderModifyRejected)[0].reason

    async def test_no_modify_ever_sends_a_zero_stop_to_a_position_that_has_one(self):
        terminal = Terminal(positions=[_held()])
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(self._modify(rig, VenueOrderId("55"), Price.from_str("1.1")))
        assert all(args[1] != 0.0 for args, _ in rig.bridge.called("modify"))

    async def test_an_updated_event_carries_the_new_price_and_cached_quantity(self):
        terminal = Terminal(positions=[_held()])
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        )
        (updated,) = rig.events(OrderUpdated)
        assert updated.price == Price.from_str("1.095")
        assert updated.quantity == Quantity.from_str("0.50")

    # ── a modify that must not read as a success ──

    @pytest.mark.parametrize(
        "reply",
        [
            {},
            {"success": True},
            {"success": True, "result": {"retcode": 0}},
            {"success": True, "result": {"retcode": 10013, "comment": "Invalid request"}},
            {"success": False, "result": {"retcode": 10009}},
        ],
    )
    async def test_a_reply_without_a_positive_signal_is_a_rejection(self, reply):
        """An empty body used to parse to retcode 0, and 0 was OK."""
        terminal = Terminal(positions=[_held()], modify=reply)
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        )
        assert len(rig.events(OrderModifyRejected)) == 1
        assert not rig.events(OrderUpdated)

    async def test_the_brokers_comment_is_the_reason(self):
        reply = {"success": True, "result": {"retcode": 10016, "comment": "Invalid stops"}}
        terminal = Terminal(positions=[_held()], modify=reply)
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        )
        assert rig.events(OrderModifyRejected)[0].reason == "Invalid stops"

    async def test_a_done_reply_the_book_does_not_bear_out_is_rejected(self):
        """DONE is the reply to the request; the listing is what the terminal holds."""
        terminal = Terminal(positions=[_held()])
        terminal.applies = False
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        )
        assert "unconfirmed" in rig.events(OrderModifyRejected)[0].reason
        assert not rig.events(OrderUpdated)

    async def test_an_unreadable_book_after_a_done_reply_is_rejected_as_unconfirmed(self):
        terminal = Terminal(positions=[_held()])
        calls = {"n": 0}

        def positions():
            calls["n"] += 1
            if calls["n"] > 1:
                raise BridgeError("GET /positions/ -> 500")
            return [dict(r) for r in terminal.positions]

        terminal.bridge.responses["positions"] = positions
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        )
        assert "unconfirmed" in rig.events(OrderModifyRejected)[0].reason

    async def test_an_unreadable_book_before_the_modify_sends_nothing(self):
        terminal = Terminal(positions=[_held()])
        terminal.bridge.responses["positions"] = BridgeError("GET /positions/ -> 500")
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        )
        assert not rig.bridge.called("modify")
        assert len(rig.events(OrderModifyRejected)) == 1

    async def test_a_bridge_error_on_the_modify_is_a_rejection_not_a_raise(self):
        terminal = Terminal(positions=[_held()], modify=BridgeError("POST -> 500"))
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        )
        assert "500" in rig.events(OrderModifyRejected)[0].reason

    async def test_a_modify_with_no_venue_id_is_rejected_rather_than_dropped(self):
        rig = make_exec()
        await rig.client._modify_order(self._modify(rig, None, Price.from_str("1.09000")))
        assert not rig.bridge.called("modify")
        assert "no venue id" in rig.events(OrderModifyRejected)[0].reason

    async def test_a_ticket_that_is_neither_resting_nor_open_is_rejected(self):
        rig = make_exec(Terminal().bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.09"))
        )
        assert "neither a resting order nor an open position" in (
            rig.events(OrderModifyRejected)[0].reason
        )

    async def test_another_desks_position_is_never_modified(self):
        terminal = Terminal(positions=[_held(magic=FOREIGN_MAGIC)])
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.09"))
        )
        assert not rig.bridge.called("modify")
        assert len(rig.events(OrderModifyRejected)) == 1

    async def test_a_modify_for_an_order_the_cache_lacks_is_rejected_before_the_bridge(self):
        """Its quantity is unknown, and `OrderUpdated` cannot be built without one."""
        rig = make_exec(Terminal(positions=[_held()]).bridge)
        command = self._modify(rig, VenueOrderId("55"), Price.from_str("1.09"))
        rig.client._cache.reset()
        await rig.client._modify_order(command)
        assert not rig.bridge.called("modify")
        assert len(rig.events(OrderModifyRejected)) == 1

    # ── a resting order ──

    async def test_a_resting_order_is_moved_through_the_pending_order_route(self):
        """It was posted to `/positions/modify` as a `tp`, which addresses a position."""
        terminal = Terminal(pending=[_pending(ticket=55)])
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.0790"))
        )
        assert rig.bridge.called("modify_order") == [((55, 1.079), {})]
        assert not rig.bridge.called("modify")
        assert rig.events(OrderUpdated)

    async def test_a_resting_order_move_the_book_does_not_bear_out_is_rejected(self):
        terminal = Terminal(pending=[_pending(ticket=55)])
        terminal.applies = False
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.0790"))
        )
        assert not rig.events(OrderUpdated)
        assert len(rig.events(OrderModifyRejected)) == 1

    async def test_a_resting_order_needs_a_price_to_move(self):
        terminal = Terminal(pending=[_pending(ticket=55)])
        rig = make_exec(terminal.bridge)
        command = self._modify(rig, VenueOrderId("55"), None, Price.from_str("1.07"))
        await rig.client._modify_order(command)
        assert not rig.bridge.called("modify_order")
        assert len(rig.events(OrderModifyRejected)) == 1

    async def test_a_transport_that_cannot_move_a_resting_order_says_so(self):
        class NoMove(FakeBridge):
            modify_order = None

        terminal = Terminal(pending=[_pending(ticket=55)])
        terminal.bridge.__class__ = NoMove
        rig = make_exec(terminal.bridge)
        await rig.client._modify_order(
            self._modify(rig, VenueOrderId("55"), Price.from_str("1.079"))
        )
        assert "cannot modify a resting order" in rig.events(OrderModifyRejected)[0].reason
        assert not rig.bridge.called("modify")

    # ── cancel ──

    async def test_a_confirmed_cancel_is_announced(self):
        terminal = Terminal(pending=[_pending(ticket=55)])
        rig = make_exec(terminal.bridge)
        await rig.client._cancel_order(self._cancel(rig, VenueOrderId("55")))
        assert rig.bridge.called("cancel") == [((55,), {})]
        (canceled,) = rig.events(OrderCanceled)
        assert canceled.venue_order_id == VenueOrderId("55")
        assert not rig.events(OrderCancelRejected)

    async def test_an_empty_reply_is_not_a_cancel(self):
        """`{}` is what the bridge returns for a 404, and for a transport that said nothing."""
        terminal = Terminal(pending=[], cancel={})
        rig = make_exec(terminal.bridge)
        await rig.client._cancel_order(self._cancel(rig, VenueOrderId("55")))
        assert not rig.events(OrderCanceled)
        assert "unconfirmed" in rig.events(OrderCancelRejected)[0].reason

    async def test_an_unreadable_listing_after_an_empty_reply_is_not_a_cancel(self):
        """The false confirmation: a failed listing read as 'the order is gone'."""
        terminal = Terminal(cancel={}, pending=BridgeError("GET /orders/pending -> 500"))
        rig = make_exec(terminal.bridge)
        await rig.client._cancel_order(self._cancel(rig, VenueOrderId("55")))
        assert not rig.events(OrderCanceled)
        assert "listing failed" in rig.events(OrderCancelRejected)[0].reason

    async def test_a_confirmed_cancel_stands_even_if_the_listing_cannot_be_read(self):
        """The terminal's own DONE outweighs an unreadable corroboration."""
        terminal = Terminal(pending=BridgeError("GET /orders/pending -> 500"))
        rig = make_exec(terminal.bridge)
        await rig.client._cancel_order(self._cancel(rig, VenueOrderId("55")))
        assert len(rig.events(OrderCanceled)) == 1

    async def test_a_cancel_after_which_the_order_still_rests_is_rejected(self):
        terminal = Terminal(pending=[_pending(ticket=55)])
        terminal.bridge.responses["cancel"] = DONE_ENVELOPE
        terminal.bridge.responses["cancel"] = lambda ticket: DONE_ENVELOPE  # leaves it resting
        rig = make_exec(terminal.bridge)
        await rig.client._cancel_order(self._cancel(rig, VenueOrderId("55")))
        assert "still resting" in rig.events(OrderCancelRejected)[0].reason
        assert not rig.events(OrderCanceled)

    async def test_an_unconfirmed_cancel_of_an_order_that_has_a_deal_is_a_fill(self):
        """If the order filled, say so; do not say it was cancelled."""
        terminal = Terminal(
            cancel={}, deals=[_deal(ticket=9001, order=55, volume=0.5, price=1.0852)]
        )
        rig = make_exec(terminal.bridge)
        await rig.client._cancel_order(self._cancel(rig, VenueOrderId("55")))
        (fill,) = rig.events(OrderFilled)
        assert fill.last_px == Price(1.0852, 5)
        assert not rig.events(OrderCanceled)

    async def test_an_unreadable_history_is_not_evidence_of_a_cancel(self):
        terminal = Terminal(cancel={}, deals=BridgeError("GET /history/deals -> 500"))
        rig = make_exec(terminal.bridge)
        await rig.client._cancel_order(self._cancel(rig, VenueOrderId("55")))
        assert not rig.events(OrderCanceled)
        assert "deals failed" in rig.events(OrderCancelRejected)[0].reason

    async def test_a_cancel_with_no_venue_id_is_rejected_rather_than_dropped(self):
        rig = make_exec()
        await rig.client._cancel_order(self._cancel(rig, None))
        assert not rig.bridge.called("cancel")
        assert "no venue id" in rig.events(OrderCancelRejected)[0].reason

    async def test_a_cancel_the_bridge_fails_is_rejected_not_raised(self):
        rig = make_exec(FakeBridge(cancel=BridgeError("DELETE -> 500")))
        await rig.client._cancel_order(self._cancel(rig, VenueOrderId("55")))
        assert len(rig.events(OrderCancelRejected)) == 1
        assert not rig.events(OrderCanceled)

    # ── cancel all ──

    def _resting(self, *rows: dict) -> FakeBridge:
        return Terminal(pending=rows).bridge

    async def test_cancel_all_cancels_only_this_desks_resting_orders(self):
        rig = make_exec(
            self._resting(
                {"ticket": 1, "magic": MAGIC, "symbol": "EURUSD", "type": 2},
                {"ticket": 2, "magic": MAGIC - 1, "symbol": "EURUSD", "type": 2},
                {"ticket": 3, "magic": 0, "symbol": "EURUSD", "type": 2},
                {"ticket": 4, "magic": MAGIC, "symbol": "EURUSD", "type": 3},
            )
        )
        await rig.client._cancel_all_orders(None)
        assert [args for args, _ in rig.bridge.called("cancel")] == [(1,), (4,)]

    async def test_cancel_all_announces_the_orders_the_cache_knows(self):
        order = _limit()
        rig = make_exec(self._resting({"ticket": 7, "magic": MAGIC, "symbol": "EURUSD", "type": 2}))
        rig.client._cache.add_order(order)
        rig.client._cache.add_venue_order_id(order.client_order_id, VenueOrderId("7"))
        await rig.client._cancel_all_orders(None)
        (canceled,) = rig.events(OrderCanceled)
        assert canceled.client_order_id == order.client_order_id

    async def test_cancel_all_cancels_an_unknown_order_at_the_terminal_and_stays_quiet(self):
        rig = make_exec(self._resting({"ticket": 8, "magic": MAGIC, "symbol": "EURUSD", "type": 2}))
        await rig.client._cancel_all_orders(None)
        assert rig.bridge.called("cancel") == [((8,), {})]
        assert not rig.events(OrderCanceled)

    async def test_cancel_all_with_an_unreadable_listing_raises_and_cancels_nothing(self):
        rig = make_exec(FakeBridge(pending=BridgeError("GET -> 500")))
        with pytest.raises(BridgeError):
            await rig.client._cancel_all_orders(None)
        assert not rig.bridge.called("cancel")

    async def test_cancel_all_respects_the_side_it_was_asked_for(self):
        from nautilus_trader.execution.messages import CancelAllOrders

        rig = make_exec(
            self._resting(
                {"ticket": 1, "magic": MAGIC, "symbol": "EURUSD", "type": 2},
                {"ticket": 2, "magic": MAGIC, "symbol": "EURUSD", "type": 3},
            )
        )
        command = CancelAllOrders(
            TestIdStubs.trader_id(),
            TestIdStubs.strategy_id(),
            EURUSD_ID,
            OrderSide.SELL,
            UUID4(),
            time.time_ns(),
            ClientId("MT5"),
        )
        await rig.client._cancel_all_orders(command)
        assert [args for args, _ in rig.bridge.called("cancel")] == [(2,)]


# ──── exec: reconciliation ────


def _position(**row: Any) -> dict:
    return {"ticket": 900, "symbol": "EURUSD", "type": 0, "volume": 0.5, "magic": MAGIC, **row}


def _pending(**row: Any) -> dict:
    return {
        "ticket": 71,
        "symbol": "EURUSD",
        "type": 2,
        "volume_current": 0.25,
        "price_open": 1.08,
        "magic": MAGIC,
        **row,
    }


def _deal(**row: Any) -> dict:
    return {
        "ticket": 5001,
        "order": 71,
        "symbol": "EURUSD",
        "type": 1,
        "volume": 0.5,
        "price": 1.0851,
        "commission": -0.35,
        "magic": MAGIC,
        **row,
    }


class TestPositionReports:
    """`judge-the-desk-on-the-broker-not-the-journal`: this is the broker's view."""

    async def test_a_buy_is_a_long_and_a_sell_is_a_short(self):
        rig = make_exec(
            FakeBridge(positions=[_position(type=0, ticket=1), _position(type=1, ticket=2)])
        )
        reports = await rig.client.generate_position_status_reports()
        assert [r.position_side for r in reports] == [PositionSide.LONG, PositionSide.SHORT]
        assert [str(r.venue_position_id) for r in reports] == ["1", "2"]

    async def test_the_quantity_is_at_the_instruments_precision(self):
        rig = make_exec(FakeBridge(positions=[_position(volume=0.5)]))
        (report,) = await rig.client.generate_position_status_reports()
        assert report.quantity == Quantity(0.5, 2)
        assert report.instrument_id == EURUSD_ID
        assert report.account_id == AccountId("MT5-5042")

    @pytest.mark.parametrize("magic", [MAGIC - 1, FOREIGN_MAGIC, 0, 123])
    async def test_a_position_outside_the_band_is_not_ours(self, magic):
        """Below the base, past the band, or zero - which is a human's."""
        rig = make_exec(FakeBridge(positions=[_position(magic=magic)]))
        assert await rig.client.generate_position_status_reports() == []

    @pytest.mark.parametrize("magic", [MAGIC, MAGIC + 1, MAGIC + 24, MAGIC + 999])
    async def test_a_position_anywhere_in_the_band_is_ours(self, magic):
        """**Off by one is this desk's next rule, not a stranger's.**

        This test replaces one asserting the opposite - "off by one is the
        neighbouring strategy" and therefore not ours - which was inverted
        relative to `strategies.config.ours` from the day that function was
        written: *"a comparison against the base alone would make every
        position opened by a named strategy look like somebody else's, so the
        trader would neither manage nor close its own trades."*

        It read correctly for as long as nothing stamped a per-strategy magic,
        and `magic_for` had no caller in the live path until 2026-11-20 - which
        is why the inversion survived. Now every rule stamps its own offset:
        `zones` is base + 24.

        **The base itself stays ours**, which is what makes the change safe to
        deploy over an open book: every position the broker held at the time
        carried the bare base.
        """
        rig = make_exec(FakeBridge(positions=[_position(magic=magic)]))
        (report,) = await rig.client.generate_position_status_reports()
        assert report.instrument_id == EURUSD_ID

    async def test_a_configured_magic_replaces_the_default(self):
        rig = make_exec(
            FakeBridge(positions=[_position(magic=MAGIC), _position(magic=5, ticket=2)]),
            magic=5,
        )
        reports = await rig.client.generate_position_status_reports()
        assert [str(r.venue_position_id) for r in reports] == ["2"]

    async def test_a_row_that_is_neither_a_buy_nor_a_sell_raises(self):
        """Skipping it would report a book smaller than the account's."""
        rig = make_exec(FakeBridge(positions=[_position(type=7)]))
        with pytest.raises(ReconciliationError, match="neither a buy nor a sell"):
            await rig.client.generate_position_status_reports()

    async def test_a_position_in_a_symbol_the_terminal_will_not_describe_raises(self):
        """A report that omits it says the account is flat in that name.

        A desk that believes it is flat re-opens the position it already holds,
        which is the failure `judge-the-desk-on-the-broker-not-the-journal`
        records. The row is this desk's (its magic), so it is not noise.
        """
        rig = make_exec(
            FakeBridge(
                positions=[_position(ticket=1), _position(ticket=2, symbol="NOSUCH")],
                symbol_info=lambda symbol: {} if symbol == "NOSUCH" else EURUSD_INFO,
            )
        )
        with pytest.raises(ReconciliationError, match="NOSUCH"):
            await rig.client.generate_position_status_reports()

    async def test_another_desks_unresolvable_position_does_not_stop_reconciliation(self):
        """Raising is for this desk's book; a stranger's position is none of its business."""
        rig = make_exec(
            FakeBridge(
                positions=[_position(ticket=1), _position(ticket=2, symbol="NOSUCH", magic=0)],
                symbol_info=lambda symbol: {} if symbol == "NOSUCH" else EURUSD_INFO,
            )
        )
        reports = await rig.client.generate_position_status_reports()
        assert [str(r.venue_position_id) for r in reports] == ["1"]

    async def test_a_position_in_an_instrument_not_yet_loaded_is_still_reported(self):
        """Before the on-demand load this read as flat, which is the dangerous answer."""
        rig = make_exec(FakeBridge(positions=[_position()]), loaded=False)
        (report,) = await rig.client.generate_position_status_reports()
        assert report.instrument_id == EURUSD_ID

    async def test_a_command_narrows_the_positions_to_its_instrument(self):
        rows = [_position(ticket=1), _position(ticket=2, symbol="GBPUSD")]
        rig = make_exec(FakeBridge(positions=rows))
        command = GeneratePositionStatusReports(EURUSD_ID, None, None, UUID4(), time.time_ns())
        reports = await rig.client.generate_position_status_reports(command)
        assert [str(r.venue_position_id) for r in reports] == ["1"]

    async def test_a_bridge_failure_propagates_rather_than_reading_as_flat(self):
        """An error must not be mistaken for 'no positions' - that would close them."""
        rig = make_exec(FakeBridge(positions=BridgeError("GET /positions/ -> 500")))
        with pytest.raises(BridgeError):
            await rig.client.generate_position_status_reports()

    async def test_no_positions_is_an_empty_report_list(self):
        rig = make_exec(FakeBridge(positions=[]))
        assert await rig.client.generate_position_status_reports() == []


class TestOrderStatusReports:
    """Resting orders only; a filled order is a position."""

    async def test_a_resting_order_is_reported_accepted_with_its_price_and_remainder(self):
        rig = make_exec(FakeBridge(pending=[_pending()]))
        (report,) = await rig.client.generate_order_status_reports()
        assert report.venue_order_id == VenueOrderId("71")
        assert report.order_status == OrderStatus.ACCEPTED
        assert report.quantity == Quantity(0.25, 2)
        assert report.price == Price(1.08, 5)
        assert report.filled_qty == Quantity(0, 2)

    @pytest.mark.parametrize(
        ("mt5_type", "side"),
        [
            (2, OrderSide.BUY),
            (3, OrderSide.SELL),
            (4, OrderSide.BUY),
            (5, OrderSide.SELL),
        ],
    )
    async def test_the_side_follows_the_mt5_pending_order_type(self, mt5_type, side):
        """2/4 are buy limit/stop and 3/5 are sell limit/stop; parity is the side."""
        rig = make_exec(FakeBridge(pending=[_pending(type=mt5_type)]))
        (report,) = await rig.client.generate_order_status_reports()
        assert report.order_side == side

    async def test_another_desks_orders_are_not_reported(self):
        rig = make_exec(FakeBridge(pending=[_pending(magic=FOREIGN_MAGIC), _pending(magic=0)]))
        assert await rig.client.generate_order_status_reports() == []

    async def test_query_order_sends_the_matching_report_only(self):
        rig = make_exec(FakeBridge(pending=[_pending(ticket=71), _pending(ticket=72)]))
        command = QueryOrder(
            TestIdStubs.trader_id(),
            TestIdStubs.strategy_id(),
            EURUSD_ID,
            _limit().client_order_id,
            VenueOrderId("72"),
            UUID4(),
            time.time_ns(),
            ClientId("MT5"),
        )
        await rig.client._query_order(command)
        assert [str(r.venue_order_id) for r in rig.reports] == ["72"]

    async def test_query_order_for_a_ticket_that_is_gone_sends_nothing(self):
        rig = make_exec(FakeBridge(pending=[_pending(ticket=71)]))
        command = QueryOrder(
            TestIdStubs.trader_id(),
            TestIdStubs.strategy_id(),
            EURUSD_ID,
            _limit().client_order_id,
            VenueOrderId("999"),
            UUID4(),
            time.time_ns(),
            ClientId("MT5"),
        )
        await rig.client._query_order(command)
        assert rig.reports == []


class TestAnUnreadableBookIsNotAnEmptyOne:
    """Reconciliation that skips what it cannot read reports a smaller account.

    The judgement call: raise for state the desk acts on (positions, resting
    orders), degrade loudly for history (deals). A fill report that is short
    by one day-old deal is repaired by the position report that carries the
    same fact; a position report that is short by one position tells the desk
    it is flat in a name it holds.
    """

    async def test_an_order_in_a_symbol_the_terminal_will_not_describe_raises(self):
        rig = make_exec(
            FakeBridge(
                pending=[_pending(symbol="NOSUCH")],
                symbol_info=lambda symbol: {} if symbol == "NOSUCH" else EURUSD_INFO,
            )
        )
        with pytest.raises(ReconciliationError, match="NOSUCH"):
            await rig.client.generate_order_status_reports()

    async def test_an_unreadable_order_listing_raises(self):
        rig = make_exec(FakeBridge(pending=BridgeError("GET -> 500")))
        with pytest.raises(BridgeError):
            await rig.client.generate_order_status_reports()

    async def test_an_unreadable_symbol_lookup_raises_rather_than_skipping(self):
        rig = make_exec(
            FakeBridge(positions=[_position()], symbol_info=BridgeError("GET -> 500")),
            loaded=False,
        )
        with pytest.raises(BridgeError):
            await rig.client.generate_position_status_reports()

    async def test_a_deal_in_an_unknown_symbol_is_skipped_counted_and_the_rest_reported(self):
        rig = make_exec(
            FakeBridge(
                deals=[_deal(ticket=1), _deal(ticket=2, symbol="NOSUCH")],
                symbol_info=lambda symbol: {} if symbol == "NOSUCH" else EURUSD_INFO,
            )
        )
        reports = await rig.client.generate_fill_reports()
        assert [str(r.trade_id) for r in reports] == ["1"]
        assert rig.client.skipped_deals == 1

    async def test_an_unreadable_history_raises(self):
        rig = make_exec(FakeBridge(deals=BridgeError("GET -> 500")))
        with pytest.raises(BridgeError):
            await rig.client.generate_fill_reports()


class TestCredentialsStayOutOfLoggedText:
    """The stream URL carried `api_key=` and exception text carries URLs.

    The repo is public and logs get pasted into issues. The transport is being
    changed to send the key as a header, but a URL can reach a log from more
    than one place, so the text is scrubbed where it is written.
    """

    KEY = "s3cr3t-key-123"

    @pytest.mark.parametrize(
        "text",
        [
            f"ws://bridge:8000/api/v1/stream?api_key={KEY}&symbols=EURUSD",
            f"GET https://bridge/x?API_KEY={KEY}",
            f"headers {{'X-API-Key': '{KEY}'}}",
            f"X-API-Key: {KEY}",
            f"connect to http://user:{KEY}@bridge:8000 failed",
            f"the key {KEY} was rejected",
        ],
    )
    def test_redact_removes_the_key_from_every_shape_it_arrives_in(self, text):
        assert self.KEY not in redact(text, (self.KEY,))

    def test_redact_keeps_the_rest_of_the_message_readable(self):
        out = redact(f"ws://bridge/stream?api_key={self.KEY}&symbols=EURUSD", (self.KEY,))
        assert out == "ws://bridge/stream?api_key=***&symbols=EURUSD"

    def test_a_short_secret_is_not_replaced_everywhere(self):
        """A 2-character 'secret' would mangle every word that contains it."""
        assert redact("a key", ("ke",)) == "a key"

    async def test_a_connect_failure_does_not_carry_the_key(self):
        """**Scrubbing the message is not enough if the original is chained.**

        `raise ConnectionError(scrubbed) from error` produces a clean message
        and a traceback that prints "The above exception was the direct cause"
        followed by the unscrubbed original - so the key reaches the log by the
        one route nobody thinks to check. The cause has to be dropped and the
        implicit context suppressed, which is what the last two assertions are
        for; the first alone passes on a chained raise.
        """
        error = httpx.ConnectError(f"All connection attempts failed: ?api_key={self.KEY}")
        rig = make_data(FakeBridge(ping=error), api_key=self.KEY)
        with pytest.raises(ConnectionError) as caught:
            await rig.client._connect()
        assert self.KEY not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__

    async def test_an_exec_connect_failure_does_not_carry_the_key(self):
        error = BridgeError(f"GET http://bridge?api_key={self.KEY} -> 401")
        rig = make_exec(FakeBridge(account=error), api_key=self.KEY)
        with pytest.raises(ConnectionError) as caught:
            await rig.client._connect()
        assert self.KEY not in str(caught.value)

    async def test_a_rejection_reason_does_not_carry_the_key(self):
        """Reasons are stored in events, and events go to the journal."""
        error = BridgeError(f"POST http://bridge?api_key={self.KEY} -> 500")
        terminal = Terminal(positions=[_held()], modify=error)
        rig = make_exec(terminal.bridge, api_key=self.KEY)
        command = TestModifyAndCancel()._modify(rig, VenueOrderId("55"), Price.from_str("1.095"))
        await rig.client._modify_order(command)
        assert self.KEY not in rig.events(OrderModifyRejected)[0].reason

    def test_the_clients_scrub_with_their_configured_key(self):
        async def build():
            return make_data(api_key=self.KEY), make_exec(api_key=self.KEY)

        data, execution = asyncio.run(build())
        for rig in (data, execution):
            assert self.KEY not in rig.client._scrub(f"boom {self.KEY}")


class TestASingleOrderStatusReport:
    """`generate_order_status_report` is what the base `_query_order` awaits."""

    def _command(self, venue_order_id=None, client_order_id=None):
        return GenerateOrderStatusReport(
            EURUSD_ID, client_order_id, venue_order_id, UUID4(), time.time_ns()
        )

    async def test_a_resting_order_is_found_by_its_venue_id(self):
        rig = make_exec(FakeBridge(pending=[_pending(ticket=71), _pending(ticket=72)]))
        report = await rig.client.generate_order_status_report(self._command(VenueOrderId("72")))
        assert report.venue_order_id == VenueOrderId("72")

    async def test_it_is_found_by_the_client_id_the_cache_remembers(self):
        order = _limit()
        rig = make_exec(FakeBridge(pending=[_pending(ticket=72)]))
        rig.client._cache.add_order(order)
        rig.client._cache.add_venue_order_id(order.client_order_id, VenueOrderId("72"))
        report = await rig.client.generate_order_status_report(
            self._command(client_order_id=order.client_order_id)
        )
        assert report.venue_order_id == VenueOrderId("72")

    async def test_an_order_that_is_not_resting_is_none(self):
        rig = make_exec(FakeBridge(pending=[_pending(ticket=71)]))
        assert (
            await rig.client.generate_order_status_report(self._command(VenueOrderId("9"))) is None
        )

    async def test_another_desks_order_is_none_even_with_its_ticket(self):
        rig = make_exec(FakeBridge(pending=[_pending(ticket=71, magic=FOREIGN_MAGIC)]))
        assert (
            await rig.client.generate_order_status_report(self._command(VenueOrderId("71"))) is None
        )

    async def test_no_id_at_all_is_none(self):
        rig = make_exec(FakeBridge(pending=[_pending()]))
        assert await rig.client.generate_order_status_report(self._command()) is None

    async def test_a_command_narrows_the_order_reports_to_its_instrument(self):
        rows = [_pending(ticket=1), _pending(ticket=2, symbol="GBPUSD")]
        rig = make_exec(FakeBridge(pending=rows))
        command = GenerateOrderStatusReports(EURUSD_ID, None, None, False, UUID4(), time.time_ns())
        reports = await rig.client.generate_order_status_reports(command)
        assert [str(r.venue_order_id) for r in reports] == ["1"]


class TestFillReports:
    """History deals, over the last day, for this desk's magic."""

    async def test_a_deal_becomes_a_fill_with_its_price_quantity_and_commission(self):
        rig = make_exec(FakeBridge(deals=[_deal()]))
        (report,) = await rig.client.generate_fill_reports()
        assert report.last_px == Price(1.0851, 5)
        assert report.last_qty == Quantity(0.5, 2)
        assert report.order_side == OrderSide.SELL
        assert str(report.trade_id) == "5001"
        assert str(report.venue_order_id) == "71"
        assert float(report.commission) == pytest.approx(-0.35)
        assert str(report.commission.currency) == "USD"

    async def test_a_stop_or_target_fill_names_the_leg_the_engine_holds(self):
        """**The phantom, at its cause.**

        A stop and a target are *fields on an MT5 position*, not orders, so
        `_leg_id` registers them as `<position>-SL` and `<position>-TP` - ids
        the venue never issued. When one fires the venue issues a **fresh**
        order ticket for the close, and a fill reported under that ticket
        matches no order this engine holds:

            Found 2 missing fill(s) for BTCUSD.MT5
            Failed to reconcile fill 5713012477 for BTCUSD.MT5: order not yet
            cached or other prerequisite missing.

        So reconciliation found the right deal inside its window and could not
        attach it, the engine kept a position the broker had closed, and new
        entries on that instrument were refused as `already held by EXTERNAL`.

        The three rows here are the live deals of 2026-11-20, `reason` 4 with a
        closing order ticket that differs from the position's.
        """
        rows = [
            # reason 4 is SL, 5 is TP, 6 is a stop-out - `ENUM_DEAL_REASON` is
            # `CLIENT=0, MOBILE=1, WEB=2, EXPERT=3, SL=4, TP=5, SO=6`, and the
            # live record agrees without exception: every `reason=4` deal in 14
            # days carried an `[sl ...]` comment and every `reason=5` a `[tp ...]`.
            _deal(ticket=5713012477, order=5842450268, position_id=5842441839, entry=1, reason=4),
            _deal(ticket=5713063660, order=5842502378, position_id=5842499522, entry=1, reason=5),
            _deal(ticket=5713099365, order=5842539214, position_id=5842535369, entry=1, reason=6),
        ]
        rig = make_exec(FakeBridge(deals=rows))
        reports = await rig.client.generate_fill_reports()
        assert [str(r.venue_order_id) for r in reports] == [
            "5842441839-SL",
            "5842499522-TP",
            "5842535369-SL",
        ], "a leg fill must be reported under the id the engine registered the leg with"

    async def test_an_opening_deal_keeps_the_venue_s_own_order_ticket(self):
        """The remap is for bracket legs only, and this is the half that must not move.

        An opening deal's order ticket **is** the position ticket on a hedging
        account, which is why `_fill` uses one value for both there. A close the
        desk sent itself carries `reason` 3 - `DEAL_REASON_EXPERT` - and keeps
        its real ticket, because `_close_out` reports that ticket; remapping it
        to a leg id would hide a real order behind a synthetic one.

        Both rows here are `reason` 3, which is what the live record shows for
        every deal this desk opened (184 of them) and for the 51 it closed
        itself.
        """
        rows = [
            _deal(ticket=6001, order=900, position_id=900, entry=0, reason=3),
            _deal(ticket=6002, order=911, position_id=900, entry=1, reason=3),
        ]
        rig = make_exec(FakeBridge(deals=rows))
        reports = await rig.client.generate_fill_reports()
        assert [str(r.venue_order_id) for r in reports] == ["900", "911"]

    async def test_a_fill_carries_the_position_it_belongs_to(self):
        """**Without this the position check cannot do its job.**

        `LiveExecEngineConfig.position_check_interval_secs` works by spotting a
        position the cache holds and the venue does not, then querying for the
        fills that were lost. A fill report with no `venue_position_id` cannot
        be attributed to a position on a hedging account, where one symbol can
        carry several - so the query comes back and reconciles nothing.

        That is the phantom: on 2026-11-11 ETHUSD, US Oil, XAUUSD and UK Brent
        Oil all closed on their own stops before 11:00 UTC, and the desk was
        still refusing entries on them as "already held by EXTERNAL" at 19:30,
        because the engine never learned the broker had closed them. Five
        instruments silently out of the book for most of a session.
        """
        rig = make_exec(FakeBridge(deals=[_deal(position_id=4242)]))
        (report,) = await rig.client.generate_fill_reports()
        assert report.venue_position_id is not None, "the fill named no position"
        assert str(report.venue_position_id) == "4242"

    async def test_a_deal_with_no_position_field_still_reports(self):
        """A deal that names no position is still a fill. Dropping it to be
        tidy would lose history the reconciliation reads."""
        rig = make_exec(FakeBridge(deals=[_deal()]))
        (report,) = await rig.client.generate_fill_reports()
        assert report.venue_position_id is None
        assert str(report.trade_id) == "5001"

    async def test_a_fill_is_stamped_with_the_deals_own_time(self):
        """**Not the clock.** `ts_event` is what orders fills and what the
        lookback window is measured against, so stamping a day-old deal "now"
        tells the engine a fill just happened - and on a reconciliation that
        decides what state the desk is reported to be in."""
        when = 1_762_866_000  # a real second, not this process's
        rig = make_exec(FakeBridge(deals=[_deal(time=when)]))
        (report,) = await rig.client.generate_fill_reports()
        assert report.ts_event == when * 1_000_000_000, "the deal's own time was discarded"
        assert report.ts_init >= report.ts_event

    async def test_a_deal_with_no_time_falls_back_to_the_clock(self):
        """A fill that cannot be dated is still a fill - the same argument the
        bridge's own window applies - so it is stamped rather than dropped."""
        rig = make_exec(FakeBridge(deals=[_deal()]))
        (report,) = await rig.client.generate_fill_reports()
        assert report.ts_event > 0

    async def test_the_window_is_the_last_day_plus_a_minute_of_slack(self):
        """The minute is on the *end* of the window, and it is for the
        terminal's clock rather than for the network.

        `clocks.py` measures the gap between a tick's stamp and its arrival
        and deliberately never applies it, so the broker's clock is free to
        sit ahead of ours - usually by a whole timezone. A window ending at
        `now` would then miss a deal the server stamped in our future, and a
        missed fill reconciles as an order that never filled.

        Both numbers are the shipped ones in `execution.py`; a day is the
        reconciliation horizon and the minute is slack, not a measurement.
        """
        rig = make_exec()
        before = int(rig.clock.timestamp_ns() / 1e9)
        await rig.client.generate_fill_reports()
        (start, end), _ = rig.bridge.called("deals")[0]
        assert end - start == 86_400 + 60
        assert abs(end - 60 - before) <= 2

    async def test_a_command_names_its_own_window_and_order(self):
        start = datetime(2026, 10, 1, tzinfo=UTC)
        end = datetime(2026, 10, 2, tzinfo=UTC)
        rig = make_exec(FakeBridge(deals=[_deal(order=71), _deal(ticket=2, order=72)]))
        command = GenerateFillReports(None, VenueOrderId("72"), start, end, UUID4(), time.time_ns())
        reports = await rig.client.generate_fill_reports(command)
        assert rig.bridge.called("deals") == [((int(start.timestamp()), int(end.timestamp())), {})]
        assert [str(r.trade_id) for r in reports] == ["2"]

    async def test_deals_with_other_magics_and_balance_rows_are_excluded(self):
        """A balance operation has magic 0, as does anything a human did."""
        deals = [_deal(), _deal(ticket=2, magic=FOREIGN_MAGIC), _deal(ticket=3, magic=0)]
        rig = make_exec(FakeBridge(deals=deals))
        reports = await rig.client.generate_fill_reports()
        assert [str(r.trade_id) for r in reports] == ["5001"]

    async def test_a_deal_without_an_order_falls_back_to_its_ticket(self):
        rig = make_exec(FakeBridge(deals=[_deal(order=None)]))
        (report,) = await rig.client.generate_fill_reports()
        assert str(report.venue_order_id) == "5001"

    async def test_a_bridge_failure_propagates(self):
        rig = make_exec(FakeBridge(deals=BridgeError("GET /history/deals -> 500")))
        with pytest.raises(BridgeError):
            await rig.client.generate_fill_reports()


# ──── the factories ────


class TestTheFactoriesWireTheClientsUp:
    """The factory builds the client before the loop is running; `_connect` does I/O."""

    async def _build(self, factory: Any, config: Any) -> Any:
        return factory.create(
            asyncio.get_running_loop(),
            "MT5",
            config,
            TestComponentStubs.msgbus(),
            TestComponentStubs.cache(),
            TestComponentStubs.clock(),
        )

    async def test_the_data_factory_builds_a_data_client(self):
        client = await self._build(MT5LiveDataClientFactory, MT5DataClientConfig())
        assert isinstance(client, MT5DataClient)
        assert client.id == ClientId("MT5")

    async def test_the_exec_factory_builds_a_hedging_exec_client(self):
        """**This account hedges**, and telling Nautilus otherwise made its
        position book disagree with the terminal's for eight days.

        The previous version of this test asserted `NETTING` and argued it from
        "MT5 nets". MT5 does both, and this account answers `margin_mode: 2`,
        `ACCOUNT_MARGIN_MODE_RETAIL_HEDGING` - recorded in
        `tests/test_mt5_live.py` beside `trade_mode: 0`. Its reasoning was
        sound for a netting account and false for this one: under netting a buy
        against an open short reduces it, so carrying both legs would double the
        exposure; under hedging **the broker keeps both legs**, so carrying them
        separately is what matches the terminal.

        What the wrong declaration cost, measured on the live desk 2026-11-19:
        the closing route works - it sends the opposite deal with the ticket -
        but the engine netted the resulting fill and never emitted
        `PositionClosed`. **8 `PositionOpened` events and 0 `PositionClosed`,
        ever.** The broker was flat while the engine believed it held eight
        positions, and `_already_held` blocked seven instruments on positions
        shut nine days earlier.
        """
        from nautilus_trader.model.enums import OmsType

        client = await self._build(MT5LiveExecClientFactory, MT5ExecClientConfig())
        assert isinstance(client, MT5ExecutionClient)
        assert client.oms_type == OmsType.HEDGING


# ──── the bridge on the wire ────


def _wired(handler) -> Bridge:
    bridge = Bridge("http://bridge:8000", "secret")
    bridge._client = httpx.AsyncClient(
        base_url="http://bridge:8000/api/v1",
        headers={"X-API-Key": "secret"},
        transport=httpx.MockTransport(handler),
    )
    return bridge


class TestTheBridgeSpeaksTheWireProtocol:
    """What actually crosses the network, for the writes that move money."""

    async def test_a_refused_order_is_read_out_of_the_400_it_arrives_as(self):
        """**The fault that rejected every order this desk ever sent.**

        Measured against the live terminal on 2026-11-09: a refusal is HTTP
        400 with the retcode in the body, not a 200 carrying one. `_send`
        raises at or above 400, so the refusal reached `_place` as a
        `BridgeError` and the broker's own words were thrown away.

        Asserting the comment and not just the code, because the comment is
        what reaches a person in the alert.
        """
        bridge = _wired(
            lambda request: httpx.Response(
                400,
                json={
                    "error": "Order failed: Invalid volume",
                    "code": 10014,
                    "mt5_code": 1,
                    "mt5_msg": "Success",
                },
            )
        )
        raw = await bridge.order({"symbol": "EURUSD", "order_type": "BUY", "volume": 0.0})
        assert raw["success"] is False
        assert raw["result"]["retcode"] == 10014
        assert raw["result"]["comment"] == "Order failed: Invalid volume"

    async def test_autotrading_off_arrives_as_a_400_and_is_still_a_retcode(self):
        """10027 is the one refusal that means *the desk cannot trade at all*.

        `_place` publishes the venue-down flag on `AUTOTRADING_OFF` so the
        heartbeat stops reporting a desk that is fine. With refusals arriving
        as exceptions that branch could never run, which is exactly the
        failure `two trade_allowed flags` was written for: four health signals
        green over a terminal that would accept nothing.
        """
        bridge = _wired(
            lambda request: httpx.Response(
                400, json={"error": "Autotrading disabled by client terminal", "code": 10027}
            )
        )
        raw = await bridge.order({"symbol": "EURUSD", "order_type": "BUY", "volume": 0.1})
        assert raw["result"]["retcode"] == 10027

    async def test_a_4xx_with_no_retcode_still_raises(self):
        """The control, and it is the point of the whole change.

        Without it, "a 400 is a rejection" would turn a bad key or a missing
        route into "the broker refused this trade" - a broken deployment
        reported as an ordinary bad trade, which is the fail-open this
        transport removed from `_send` once already.
        """
        for response in (
            httpx.Response(401, json={"detail": "Not authenticated"}),
            httpx.Response(404, text="no such route"),
            httpx.Response(500, text="traceback"),
        ):
            bridge = _wired(lambda request, r=response: r)
            with pytest.raises(BridgeError):
                await bridge.order({"symbol": "EURUSD", "order_type": "BUY", "volume": 0.1})

    async def test_an_accepted_order_still_comes_back_whole(self):
        """The other control: the success path is untouched by the 400 reading."""
        bridge = _wired(
            lambda request: httpx.Response(
                200, json={"success": True, "result": {"retcode": 10009, "order": 55}}
            )
        )
        raw = await bridge.order({"symbol": "EURUSD", "order_type": "BUY", "volume": 0.1})
        assert raw["success"] is True
        assert raw["result"]["order"] == 55

    async def test_calc_profit_names_the_parameters_the_route_declares(self):
        """**The reading that settles what a tick is worth, without a trade.**

        `order_calc_profit` is the function the terminal computes P&L with, and
        it answers in the account currency - so it says whether
        `trade_tick_value` was already converted, which two readings of the
        field disagreed about and `spec_of` would not guess between.

        The parameter names are checked for the same reason `num_bars` is
        above: FastAPI drops a query parameter the endpoint does not declare,
        so a misspelling here would not raise, it would hand back the route's
        own defaults with a 200 - and a tick value sized off another
        instrument's price is the error nobody sees.
        """
        seen: dict[str, str] = {}

        def handler(request):
            seen.update(dict(request.url.params))
            seen["path"] = request.url.path
            return httpx.Response(200, json={"profit": 1234.5})

        got = await _wired(handler).calc_profit("BUY", "Japan 225", 1.0, 50000.0, 51000.0)

        assert got == pytest.approx(1234.5)
        assert seen["path"].endswith("/orders/calc/profit")
        assert seen.get("action") == "BUY"
        assert seen.get("symbol") == "Japan 225"
        assert seen.get("volume") == "1.0"
        assert seen.get("price_open") == "50000.0"
        assert seen.get("price_close") == "51000.0"

    async def test_bars_counts_with_the_parameter_the_route_declares(self):
        """**The route counts with `num_bars`, and this client sent `count`.**

        FastAPI drops a query parameter the endpoint does not declare, so
        `count` and `start_pos` were discarded and every request returned the
        route's default of 100 bars from position 0 - whatever was asked for,
        with a 200. A backfill asking for 1,000 bars got 100 and nothing said
        so. The same defect as `/history/deals` taking `from_date` where this
        client sent `date_from`.
        """
        seen: dict[str, str] = {}

        def handler(request):
            seen.update(dict(request.url.params))
            return httpx.Response(200, json=[{"time": 1, "close": 1.0}])

        await _wired(handler).bars("EURUSD", "M15", count=500, start=0)

        assert seen.get("num_bars") == "500"
        assert "count" not in seen, "the route does not declare `count` and drops it"
        assert "start_pos" not in seen, "nor `start_pos`"

    async def test_bars_drops_the_forming_bar_when_asked_past_it(self):
        """`start=1` means "skip the bar that is still forming".

        The route takes no start position and its own docstring says the last
        element is the forming bar, whose close is simply the current price. A
        caller that asked to skip it and silently got it was reading a pattern
        from a bar the next tick can withdraw.
        """
        seen: dict[str, str] = {}
        rows = [{"time": i, "close": float(i)} for i in range(5)]

        def handler(request):
            seen.update(dict(request.url.params))
            return httpx.Response(200, json=rows)

        got = await _wired(handler).bars("EURUSD", "M15", count=4, start=1)

        assert seen.get("num_bars") == "5", "one extra is asked for, then dropped"
        assert [r["time"] for r in got] == [0, 1, 2, 3], "the newest row is the forming one"

    async def test_bars_keeps_the_forming_bar_when_start_is_zero(self):
        """The control: a caller that wants the forming bar still gets it."""
        rows = [{"time": i, "close": float(i)} for i in range(3)]
        got = await _wired(lambda r: httpx.Response(200, json=rows)).bars(
            "EURUSD", "M15", count=3, start=0
        )

        assert [r["time"] for r in got] == [0, 1, 2]

    async def test_the_subscribe_frame_is_sent_as_bytes(self):
        """**`send_text` wants bytes, and a `str` raised on every symbol.**

        It is named `send_text`, its docstring says "sends the given text
        `data`", and the pyo3 binding types `data` as a `Vec<u8>`. A `str`
        gives `TypeError: Can't extract 'str' to 'Vec' while processing
        'data'`.

        Measured against the live bridge on 2026-11-04: every symbol logged
        that once and the feed delivered nothing, so `quote_source='push'`
        could never have worked - which also made it the thing standing
        between a seven-symbol desk and a sixty-six-symbol one, because `poll`
        costs four requests a second per symbol and the stream costs one
        socket.

        A type a binding will not accept is not something a type checker here
        can see, so it is asserted on the call.
        """
        import nautilus_trader.core.nautilus_pyo3 as pyo3

        sent: list[object] = []

        class FakeClient:
            @staticmethod
            async def connect(loop_=None, config=None, handler=None, **_):
                return FakeClient()

            async def send_text(self, data, keys=None):
                sent.append(data)

            async def disconnect(self):
                return None

        monkey = pyo3.WebSocketClient
        try:
            pyo3.WebSocketClient = FakeClient
            bridge = Bridge("http://localhost:8000", "key")
            frames = bridge.stream(["EURUSD", "XAUUSD"])
            with contextlib.suppress(Exception):
                await asyncio.wait_for(frames.__anext__(), timeout=0.2)
            with contextlib.suppress(Exception):
                await frames.aclose()
        finally:
            pyo3.WebSocketClient = monkey

        assert sent, "no subscribe frame was sent"
        assert isinstance(sent[0], bytes), (
            f"the subscribe frame went as {type(sent[0]).__name__}; the binding "
            f"types `data` as a Vec<u8> and a str raises"
        )
        assert json.loads(sent[0]) == {
            "action": "subscribe",
            "symbols": ["EURUSD", "XAUUSD"],
        }

    async def test_the_deal_history_is_asked_with_the_names_that_route_declares(self):
        """**`from_date`/`to_date`, not `date_from`/`date_to`.**

        The bridge spells the same concept two ways: `/symbols/ticks/{s}/range`
        and `/symbols/rates/from` declare `date_from`, while `/history/deals`
        and `/history/orders` declare `from_date`. This venue sent the
        symbols spelling everywhere, so FastAPI saw no range at all and
        `HistoryService` fell back to `datetime.now() - timedelta(days=30)`.

        Measured against the live terminal asking for one hour: the declared
        names gave **0 rows** (a correctly quiet hour) and `date_from` gave
        **4,013** - a month, reported as an hour. `generate_fill_reports` was
        handed that month on every call.

        A name is not something a type checker can catch, so it is asserted on
        the wire.
        """
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=[])

        await _wired(handler).deals(1_700_000_000, 1_700_003_600)
        (request,) = seen
        assert request.url.path == "/api/v1/history/deals"
        params = dict(request.url.params)
        assert set(params) == {"from_date", "to_date"}, (
            f"the route declares from_date/to_date and was sent {sorted(params)}; "
            f"an unrecognised name is silently dropped and the service then "
            f"answers with its own 30-day default"
        )
        # ISO, because the route types both as `datetime`. A naive string would
        # be read in the bridge's own timezone, which is the terminal's.
        assert params["from_date"].startswith("2023-11-14T"), params["from_date"]
        assert "+00:00" in params["from_date"], (
            f"explicitly UTC, or a range lands hours out: {params['from_date']}"
        )

    async def test_a_deal_outside_the_window_is_dropped_and_an_undateable_one_kept(self):
        """The window is applied in Python too, and the fallback is why.

        A route that silently answers with its own default is one typo from
        happening again, so the stated window is enforced on this side as
        well. An undateable row is **kept**: both callers filter again by
        magic and by ticket, so dropping one would lose a fill to be safe from
        a timestamp.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=[
                    {"ticket": 1, "time": 1_700_001_000},
                    {"ticket": 2, "time": 1_600_000_000},
                    {"ticket": 3, "time": None},
                    {"ticket": 4},
                ],
            )

        found = await _wired(handler).deals(1_700_000_000, 1_700_003_600)

        assert [row["ticket"] for row in found] == [1, 3, 4], (
            "ticket 2 is a year outside the window and must go; 3 and 4 cannot "
            "be dated and must stay"
        )

    async def test_an_order_is_posted_as_json_to_the_trading_route(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"success": True})

        await _wired(handler).order(
            {"symbol": "EURUSD", "order_type": "BUY", "volume": 0.1, "magic": MAGIC}
        )
        (request,) = seen
        assert (request.method, request.url.path) == ("POST", "/api/v1/trading/order")
        # **`sl` is present because the route requires it.**
        # `MarketOrderRequest` declares it as a bare `float` with no default,
        # so a body without it is a 422 - meaning no market order this venue
        # sent could ever have been placed. Checked against the bridge repo's
        # `models/trading.py` rather than inferred.
        body = json.loads(request.read())
        assert body["sl"] == 0.0
        assert body["order_type"] == "BUY"
        assert body["magic"] == MAGIC
        assert "price" not in body, "a market order names no price"
        assert request.headers["X-API-Key"] == "secret"

    async def test_a_limit_order_is_posted_to_the_pending_route(self):
        """`/trading/order` validates `order_type` against `^(BUY|SELL)$` and
        calls `send_market_order`, which takes no price - so a limit sent
        there was accepted and **filled at the market**."""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"success": True})

        await _wired(handler).order(
            {"symbol": "EURUSD", "order_type": "SELL", "volume": 0.1, "price": 1.2}
        )
        (request,) = seen
        assert request.url.path == "/api/v1/orders/pending"
        body = json.loads(request.read())
        assert body["order_type"] == "SELL_LIMIT"
        assert body["price"] == 1.2

    async def test_modify_sends_sl_and_only_sends_tp_when_there_is_one(self):
        bodies: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(request.read())
            return httpx.Response(200, json={})

        bridge = _wired(handler)
        await bridge.modify(55, 1.07, 1.09)
        await bridge.modify(55, 1.07)
        assert bodies == [b'{"ticket":55,"sl":1.07,"tp":1.09}', b'{"ticket":55,"sl":1.07}']

    async def test_cancel_is_a_delete_on_the_ticket(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={})

        await _wired(handler).cancel(55)
        assert (seen[0].method, seen[0].url.path) == ("DELETE", "/api/v1/orders/55")

    async def test_close_sends_a_volume_only_when_partial(self):
        bodies: list[bytes] = []
        urls: list[httpx.URL] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(request.read())
            urls.append(request.url)
            return httpx.Response(200, json={})

        bridge = _wired(handler)
        await bridge.close_position(9)
        await bridge.close_position(9, 0.25)

        # **Query parameters, not a body.** `POST /positions/close` declares
        # `ticket`, `volume` and `type_filling` as plain function arguments
        # with no request model, so FastAPI reads them from the query string.
        # Sent as JSON, every call came back **422 `field required` for
        # `query.ticket`** - so the route every exit goes through had never
        # worked, and this test passed while asserting the wrong wire.
        assert bodies == [b"", b""], f"a body was sent to a query route: {bodies}"
        assert [dict(u.params) for u in urls] == [
            {"ticket": "9"},
            {"ticket": "9", "volume": "0.25"},
        ]

    async def test_a_refusal_is_a_bridge_error_naming_the_route_and_status(self):
        bridge = _wired(lambda r: httpx.Response(400, text="invalid volume"))
        with pytest.raises(BridgeError, match=r"POST /trading/order -> 400: invalid volume"):
            await bridge.order({})

    async def test_a_404_reads_as_nothing_only_for_history(self):
        """**It used to mean "nothing" everywhere, and that was a fail-open on
        the money path.** A 404 from `/positions/` became an empty list, which
        is indistinguishable from a flat account - and reconciliation believing
        the desk is flat when it is not is how it opens a position it already
        holds.

        History keeps the old reading, because an empty range genuinely is the
        normal answer for a quiet market or a closed session.
        """
        bridge = _wired(lambda r: httpx.Response(404))
        assert await bridge.ticks("EURUSD", 0, 1) == []
        assert await bridge.bars("EURUSD", "M1", count=1) == []
        for call in (bridge.positions(), bridge.pending(), bridge.account()):
            with pytest.raises(BridgeError):
                await call

    async def test_bars_are_requested_with_the_parameters_the_route_declares(self):
        """The exact query string, against the endpoint's own signature.

        This test used to assert `start_pos` and `count` and called them "the
        documented parameters" - documented by *this client's* docstring, not
        by the route, which declares `fetch_data_pos(symbol, timeframe,
        num_bars)`. FastAPI drops what it does not declare, so the request was
        well formed, answered 200, and returned the route's default of 100
        bars from position 0 every time.

        **A test written from the caller's own convention cannot catch that.**
        It passes for as long as the client is self-consistent, which is
        exactly how long the bug survives.
        """
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=[{"time": 1}, {"time": 2}])

        rows = await _wired(handler).bars("EURUSD", "M1", count=1, start=1)

        assert rows == [{"time": 1}], "the forming bar is the newest and is dropped"
        assert seen[0].url.path == "/api/v1/symbols/rates/pos"
        assert dict(seen[0].url.params) == {
            "symbol": "EURUSD",
            "timeframe": "M1",
            "num_bars": "2",
        }

    async def test_close_releases_the_session_and_may_be_called_twice(self):
        bridge = _wired(lambda r: httpx.Response(200, json={}))
        await bridge.close()
        await bridge.close()
        with pytest.raises(BridgeError, match="not open"):
            _ = bridge.session

    # **`test_open_is_idempotent` went as a duplicate.** Session handling does
    # not cross the network, which is this class's subject, and
    # `test_mt5_venue.TestTheSessionIsOpenedDeliberately` holds the same
    # property plus two things this copy did not: that the API key reaches the
    # session's headers, and that `session` raises again after a close. The
    # double-close case above is the one part that was only here, so it stays.


class TestTheUnprotectedSweep:
    """A position the broker holds with no stop, whatever the engine believes.

    **The failure this exists for was silent on both sides.** On 2026-11-10 two
    live positions ran with `sl 0.0 tp 0.0` while every desk-side check passed:
    `ManagedExit._protects()` was True and `_guards()` reported that the entry
    had already bracketed them. Nautilus held the legs; MT5 did not. The
    container's log carried **zero** `closing` lines, so nothing had failed
    loudly - the two sides simply disagreed, which is the one shape a check
    reading our own view cannot see.

    `judge-the-desk-on-the-broker-not-the-journal` is the standing rule for
    which side to believe, and these tests are that rule made executable.
    """

    async def test_a_bare_position_is_given_the_stop_the_cache_intended(self):
        """The repair is a copy, never an invention. An open stop order on the
        instrument is what the rule asked for; putting it on the venue restores
        the engine's own intention rather than this venue choosing a price."""
        # **The second read is the verdict, not the modify's reply.**
        # `_protect` re-reads the position and compares it against what it
        # asked for, so a fake that returned the bare row for ever would make
        # a correct repair look like a failed one.
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 0.0, "tp": 0.0, "magic": MAGIC}]
        fixed = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 0.0, "magic": MAGIC}]
        reads = iter((bare, bare, fixed, fixed))
        rig = make_exec(FakeBridge(positions=lambda: next(reads, fixed)))

        _open_stop(rig, _factory(), "1.07000")

        repaired = await rig.client._repair_unprotected()

        assert repaired == 1
        sent = rig.bridge.called("modify")
        assert sent, "a bare position was left bare"
        assert float(sent[-1][1].get("sl") or sent[-1][0][1]) == pytest.approx(1.07)

    async def test_a_position_the_broker_already_protects_is_left_alone(self):
        """**The control, and it is the expensive one to get wrong.** `_protect`
        reads before it writes, so a position already carrying the right prices
        must not be sent a no-op modify: MT5 refuses one, this bridge answers
        400, and reading that as a failed stop once rejected the legs of a
        position the broker was protecting."""
        held = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}]
        rig = make_exec(FakeBridge(positions=lambda: held))

        assert await rig.client._repair_unprotected() == 0
        assert rig.bridge.called("modify") == [], "a protected position was modified"

    async def test_another_magic_is_not_touched(self):
        """`DEFAULT_MAGIC` is what separates this desk's positions from a
        hand-placed trade on the same terminal. A sweep that repaired everything
        would put a stop on somebody else's position."""
        theirs = [{"ticket": 88, "symbol": "EURUSD", "sl": 0.0, "tp": 0.0, "magic": 0}]
        rig = make_exec(FakeBridge(positions=lambda: theirs))

        assert await rig.client._repair_unprotected() == 0
        assert rig.bridge.called("modify") == []

    async def test_a_bare_position_with_nothing_to_copy_is_reported_and_not_guessed(self):
        """A naked position with no cached stop is a **different** fault from a
        dropped leg, and naming it is what lets an operator tell them apart.
        Inventing a distance here would be this venue taking a trading
        decision, which is not its job."""
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 0.0, "tp": 0.0, "magic": MAGIC}]
        rig = make_exec(FakeBridge(positions=lambda: bare))

        assert await rig.client._repair_unprotected() == 0
        assert rig.bridge.called("modify") == [], "a price was invented"

    async def test_a_position_holding_a_stop_and_no_target_is_given_the_cached_target(self):
        """**The target is swept for the same reason as the stop.** A position
        whose target leg the venue never received runs to its stop or to a
        manual close with nothing in front of it, and the engine shows a
        bracket that is not there."""
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 0.0, "magic": MAGIC}]
        fixed = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}]
        reads = iter((bare, bare, fixed, fixed))
        rig = make_exec(FakeBridge(positions=lambda: next(reads, fixed)))

        _open_limit(rig, _factory(), "1.09000")

        assert await rig.client._repair_unprotected() == 1
        sent = rig.bridge.called("modify")
        assert sent, "a position with no target was left without one"
        assert float(sent[-1][0][2]) == pytest.approx(1.09)

    async def test_repairing_one_leg_does_not_wipe_the_other(self):
        """**A modify carries the pair.** Attaching a missing target with
        `sl 0.0` would take the stop off a position that had one - turning a
        repair into the exact fault it exists to fix, and doing it to a
        position that was only half wrong."""
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 0.0, "magic": MAGIC}]
        fixed = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}]
        reads = iter((bare, bare, fixed, fixed))
        rig = make_exec(FakeBridge(positions=lambda: next(reads, fixed)))

        _open_limit(rig, _factory(), "1.09000")
        await rig.client._repair_unprotected()

        sent = rig.bridge.called("modify")
        assert float(sent[-1][0][1]) == pytest.approx(1.07), "the broker's own stop was wiped"

    async def test_a_bare_position_is_given_both_legs_in_one_modify(self):
        """One write, not two. Two modifies would make the first a position
        with a stop and no target, which is a state `_protect` would then read
        back as a shortfall against the second ask."""
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 0.0, "tp": 0.0, "magic": MAGIC}]
        fixed = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}]
        reads = iter((bare, bare, fixed, fixed))
        rig = make_exec(FakeBridge(positions=lambda: next(reads, fixed)))

        factory = _factory()
        _open_stop(rig, factory, "1.07000")
        _open_limit(rig, factory, "1.09000")

        assert await rig.client._repair_unprotected() == 1
        sent = rig.bridge.called("modify")
        assert len(sent) == 1, "the legs went in separate writes"
        assert float(sent[-1][0][1]) == pytest.approx(1.07)
        assert float(sent[-1][0][2]) == pytest.approx(1.09)

    async def test_an_unfilled_limit_entry_is_not_installed_as_a_target(self):
        """**The price a rule wanted in at is the one price that must never
        become a target.** A limit entry rests on the same side as the position
        it is building, so the side is what tells the two apart; without that
        test a desk that enters on a limit would have its own entry price
        copied onto the position as a profit target the moment a target leg
        went missing."""
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 0.0, "magic": MAGIC}]
        rig = make_exec(FakeBridge(positions=lambda: bare))

        # Same side as the position: an entry adding to it, not a target.
        _open_limit(rig, _factory(), "1.06000", side=OrderSide.BUY)

        assert await rig.client._repair_unprotected() == 0
        assert rig.bridge.called("modify") == [], "an entry price was installed as a target"

    async def test_two_cached_stops_refuse_to_be_chosen_between(self):
        """Two stop orders on one instrument is the state `manage.py` says
        cannot exist - three things can move a stop and exactly one may - so it
        is a fault in its own right. Picking one would repair a position by
        guessing which rule owns it, and selecting the "tightest" is not even
        defined without the position's side."""
        rig = make_exec()
        # One factory, because a fresh one restarts its counter and the second
        # order would collide on `client_order_id`.
        factory = _factory()
        for price in ("1.07000", "1.08000"):
            _open_stop(rig, factory, price)

        found = rig.client._cached_stop(EURUSD_ID, closing=OrderSide.SELL)
        assert found is None, "it chose between them"

    async def test_the_sweeper_is_cancelled_on_disconnect(self):
        """A sweeper left running against a closed bridge logs a failed read
        every minute for the life of the process - and a sweep that is only
        failing is indistinguishable from one that is finding nothing, which is
        the state this mechanism exists to make visible."""
        rig = make_exec()
        await rig.client._connect()
        assert getattr(rig.client, "_sweeper", None) is not None

        await rig.client._disconnect()
        assert rig.client._sweeper is None
        assert rig.client._refresh is None


class TestProtectionSurvivesARestart:
    """A position that goes naked across a restart, which the sweep could not fix.

    **The failure, on 2026-11-10.** A live XAUUSD short ran with `sl 0.0 tp
    0.0` and the sweep reported "no stop at the broker and no stop order in the
    cache to copy" every sixty seconds until it was given a stop by hand. The
    sweep copies the cache's own stop order, and reconciliation rebuilds a
    position **without** the bracket legs that protected it - so after a
    restart there is nothing to copy, by construction, and the one repair that
    cannot be made is the one for a position nobody is watching.

    So the client writes down what the broker confirmed, and the sweep reads it
    when the cache is empty. The cache stays first: a trailing stop moves
    there, and a file that overrode it would undo a move the desk had made.
    """

    @staticmethod
    def _store(tmp_path, monkeypatch, rows: dict | None = None):
        import json

        from till_infinity.venues.mt5 import execution as mod

        path = tmp_path / "protection.json"
        if rows is not None:
            path.write_text(json.dumps(rows))
        monkeypatch.setattr(mod, "PROTECTION_PATH", path)
        return path

    async def test_a_recorded_stop_repairs_a_position_the_cache_has_forgotten(
        self, tmp_path, monkeypatch
    ):
        """**The case that had to be fixed by hand.** No stop order in the
        cache, because the process restarted - but the legs are on record."""
        self._store(tmp_path, monkeypatch, {"77": {"sl": 1.07, "tp": 1.09}})
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 0.0, "tp": 0.0, "magic": MAGIC}]
        fixed = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}]
        reads = iter((bare, bare, fixed, fixed))
        rig = make_exec(FakeBridge(positions=lambda: next(reads, fixed)))

        assert await rig.client._repair_unprotected() == 1
        sent = rig.bridge.called("modify")
        assert sent, "a position with a recorded stop was left bare"
        assert float(sent[-1][0][1]) == pytest.approx(1.07)
        assert float(sent[-1][0][2]) == pytest.approx(1.09)

    async def test_the_cache_wins_over_the_record(self, tmp_path, monkeypatch):
        """**The control, and the expensive one to get wrong.** A trailing stop
        moves in the cache; a record written at entry is stale by then, and
        preferring it would undo a move the desk had decided on."""
        self._store(tmp_path, monkeypatch, {"77": {"sl": 1.05, "tp": 1.09}})
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 0.0, "tp": 0.0, "magic": MAGIC}]
        fixed = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 0.0, "magic": MAGIC}]
        reads = iter((bare, bare, fixed, fixed))
        rig = make_exec(FakeBridge(positions=lambda: next(reads, fixed)))
        _open_stop(rig, _factory(), "1.07000")  # the cache's own, moved since entry

        await rig.client._repair_unprotected()
        sent = rig.bridge.called("modify")
        assert float(sent[-1][0][1]) == pytest.approx(1.07), "the stale record won"

    async def test_what_is_recorded_is_what_the_broker_confirmed(self, tmp_path, monkeypatch):
        """Written from `_protect`'s own re-read, not from the request. A
        retcode of 10009 over a naked position has happened here, so the
        request is not evidence."""
        path = self._store(tmp_path, monkeypatch)
        held = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}]
        rig = make_exec(FakeBridge(positions=lambda: held))

        instrument = await rig.client._instrument(EURUSD_ID)
        missing, _why = await rig.client._protect(77, sl=1.07, tp=1.09, instrument=instrument)
        assert missing == frozenset()
        import json

        recorded = json.loads(path.read_text())["77"]
        assert recorded["sl"] == pytest.approx(1.07)
        assert recorded["tp"] == pytest.approx(1.09)
        # **And flagged as confirmed**, which is the claim in this test's name.
        # The flag exists because `_protect` has a third path - the modify was
        # taken and the position cannot be read - that now records the stop it
        # asked for, so the sweep has something to repair a naked position
        # with. A reader has to be able to tell the two apart.
        assert recorded["confirmed"] is True

    async def test_a_closed_ticket_is_forgotten(self, tmp_path, monkeypatch):
        """Pruned against the broker's open tickets rather than on a timer, so
        the file cannot grow without bound and cannot carry a closed position's
        stop into anything."""
        import json

        path = self._store(
            tmp_path, monkeypatch, {"77": {"sl": 1.07, "tp": 0.0}, "88": {"sl": 2.0}}
        )
        held = [{"ticket": 77, "symbol": "EURUSD", "sl": 1.07, "tp": 1.09, "magic": MAGIC}]
        rig = make_exec(FakeBridge(positions=lambda: held))

        await rig.client._repair_unprotected()
        assert set(json.loads(path.read_text())) == {"77"}, "a closed ticket was kept"

    async def test_no_file_is_an_empty_record_and_not_an_error(self, tmp_path, monkeypatch):
        """The sweep must degrade to what it did before this existed, so an
        absent file reports the naked position rather than failing the pass."""
        self._store(tmp_path, monkeypatch)
        bare = [{"ticket": 77, "symbol": "EURUSD", "sl": 0.0, "tp": 0.0, "magic": MAGIC}]
        rig = make_exec(FakeBridge(positions=lambda: bare))

        assert await rig.client._repair_unprotected() == 0
        assert rig.bridge.called("modify") == [], "a price was invented"


class TestOutcomeRecovery:
    """The venue half of recovering a trade that closed while the desk was down.

    **No event ever arrives for it**: the engine was not running, so neither
    `_concluded` nor `_concluded_elsewhere` can fire. The broker's deal history
    is the only place the close exists. The journal asks by topic and this
    answers by topic; it knows nothing of the journal's records.
    """

    def closing(self, position: str, **row: Any) -> dict:
        return _deal(
            ticket=int(position) + 1,
            position_id=int(position),
            entry=1,
            **{"time": time.time() - 3600.0, "profit": 12.5, "commission": 0.0, **row},
        )

    def listen(self, rig: Rig) -> list[dict]:
        got: list[dict] = []
        rig.bus.subscribe(topic=topics.CLOSED_DEALS, handler=got.append)
        return got

    async def test_each_closed_position_is_published_in_epoch_seconds(self):
        rig = make_exec(FakeBridge(deals=[self.closing("11", time=1_795_337_167)]))
        got = self.listen(rig)

        await rig.client._recover_closed(1_795_000_000.0)

        (payload,) = got
        # `reason` and `magic` joined the payload with the diagnostics actor,
        # which needs the deal's own reason: nothing else in this process
        # carries one, and `exit_source = venue` cannot tell a target from a
        # stop somebody else moved. Pinned rather than loosened, so a reader
        # that drops a field is still caught. See `topics.CLOSED_DEALS`.
        assert payload["closed"] == [
            {
                "position_id": "11",
                "closed_at": 1_795_337_167.0,
                "profit": 12.5,
                "reason": "client",
                "magic": 777_701,
                # The base means "ours, but we cannot say which rule", so the venue
                # translates it to no name rather than guessing one.
                "rule": "",
            }
        ]

    async def test_the_deal_window_starts_where_the_journal_asked(self):
        rig = make_exec(FakeBridge(deals=[]))
        self.listen(rig)
        since = time.time() - 100 * 3600

        await rig.client._recover_closed(since)

        ((_, (begin, finish), _),) = [c for c in rig.bridge.calls if c[0] == "deals"]
        assert begin <= since, "the default last day would miss a weekend"
        assert finish > time.time()

    async def test_a_position_still_open_is_not_reported_closed(self):
        """A partial close leaves a closing deal and an open position."""
        rig = make_exec(FakeBridge(deals=[self.closing("11")], positions=[_position(ticket=11)]))
        got = self.listen(rig)

        await rig.client._recover_closed(0.0)

        assert got[0]["closed"] == []

    async def test_a_deal_that_is_not_ours_is_ignored(self):
        rig = make_exec(FakeBridge(deals=[self.closing("11", magic=FOREIGN_MAGIC)]))
        got = self.listen(rig)

        await rig.client._recover_closed(0.0)

        assert got[0]["closed"] == []

    async def test_a_failing_deal_read_publishes_nothing_and_does_not_raise(self):
        """Could not ask is not "nothing closed"."""
        rig = make_exec(FakeBridge(deals=BridgeError("GET /history/deals -> 500")))
        got = self.listen(rig)

        await rig.client._recover_closed(0.0)

        assert got == []

    async def test_an_unusable_request_is_refused_without_raising(self):
        rig = make_exec(FakeBridge())
        got = self.listen(rig)

        rig.client._on_recover_request({"since": "soon"})
        rig.client._on_recover_request(None)

        assert got == []
        assert [c for c in rig.bridge.calls if c[0] == "deals"] == []

    async def test_a_request_on_the_bus_is_answered_once_connected(self):
        rig = make_exec(FakeBridge(deals=[self.closing("11")]))
        got = self.listen(rig)

        await rig.client._connect()
        rig.bus.publish(topic=topics.RECOVER_REQUEST, msg={"since": time.time() - 7200})
        await until(lambda: bool(got))
        await rig.client._disconnect()
        await stop(rig)

        assert [c["position_id"] for c in got[0]["closed"]] == ["11"]

    async def test_a_disconnected_client_stops_answering(self):
        rig = make_exec(FakeBridge(deals=[self.closing("11")]))
        got = self.listen(rig)
        await rig.client._connect()
        await rig.client._disconnect()

        rig.bus.publish(topic=topics.RECOVER_REQUEST, msg={"since": 0.0})
        await asyncio.sleep(0.05)

        assert got == []


class TestRecoveredProfit:
    """`profit` must be the figure `_concluded` writes, or one report mixes two populations.

    Those writers take Nautilus's `realized_pnl`: gross profit less commission,
    with no swap, because a `FillReport` carries none.
    """

    def test_profit_is_realized_pnl_shaped_commission_in_and_swap_out(self):
        from till_infinity.venues.mt5.execution import closed_positions

        opening = {"position_id": 7, "entry": 0, "time": 100.0, "commission": -0.35}
        closing = {
            "position_id": 7,
            "entry": 1,
            "time": 200.0,
            "profit": 10.0,
            "swap": -3.0,
            "commission": -0.35,
            "volume": 0.5,
        }
        (found,) = closed_positions([opening, closing])
        assert found["profit"] == pytest.approx(10.0 - 0.35 - 0.35)

    def test_partial_closes_are_summed_and_dated_at_the_last(self):
        from till_infinity.venues.mt5.execution import closed_positions

        rows = [
            {"position_id": 7, "entry": 1, "time": 100.0, "profit": 5.0, "volume": 0.1},
            {"position_id": 7, "entry": 1, "time": 200.0, "profit": 7.0, "volume": 0.1},
        ]
        (found,) = closed_positions(rows)
        assert (found["closed_at"], found["profit"]) == (200.0, 12.0)

    def test_a_deal_dated_as_an_iso_string_is_still_dated(self):
        from till_infinity.venues.mt5.execution import closed_positions

        row = {"position_id": 7, "entry": 1, "time": "2026-11-20T10:00:00+00:00", "profit": 1.0}
        (found,) = closed_positions([row])
        assert found["closed_at"] == 1_795_168_800.0

    def test_an_opening_deal_alone_is_not_a_close(self):
        from till_infinity.venues.mt5.execution import closed_positions

        assert closed_positions([{"position_id": 7, "entry": 0, "time": 100.0}]) == []

    def test_an_undatable_closing_deal_is_dropped_rather_than_dated_at_zero(self):
        from till_infinity.venues.mt5.execution import closed_positions

        assert closed_positions([{"position_id": 7, "entry": 1, "time": None}]) == []


class TestTheSeamBetweenTheVenueAndItsReader:
    """The payload the venue publishes against the only thing that parses it.

    Each side used to assert a hand-written dict, so a key drift left both
    green. The reader changed - it was the journal actor, it is
    `node/diagnostics.Closed` now - and the reason for testing them together
    did not.
    """

    async def test_what_the_venue_publishes_is_what_the_reader_parses(self):
        from till_infinity.node.diagnostics import Closed

        closed_at = time.time() - 60
        rig = make_exec(
            FakeBridge(deals=[_deal(ticket=12, position_id=11, entry=1, time=closed_at)])
        )
        got: list[dict] = []
        rig.bus.subscribe(topic=topics.CLOSED_DEALS, handler=got.append)
        await rig.client._recover_closed(time.time() - 7200)

        assert len(got) == 1, "the venue published nothing, so the seam is untested"
        rows = got[0]["closed"]
        assert rows, "an empty payload would parse to nothing and pass vacuously"

        parsed = [Closed.from_row(row) for row in rows]
        assert None not in parsed, (
            f"the reader cannot parse what the venue publishes: {rows[0]!r}. "
            "`Closed.from_row` returns None on a missing position id or time."
        )
        one = parsed[0]
        assert one is not None
        assert one.position_id == "11"
        assert one.closed_at == pytest.approx(closed_at)

    async def test_the_reader_refuses_a_row_the_venue_could_not_produce(self):
        """The negative half, or `from_row` returning None would be unobservable."""
        from till_infinity.node.diagnostics import Closed

        assert Closed.from_row({"position_id": 11}) is None
        assert Closed.from_row({"time": 1.0}) is None
        assert Closed.from_row("not a row") is None
