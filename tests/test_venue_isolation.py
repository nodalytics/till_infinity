"""One venue that cannot connect must not take the node, or the other venues, with it.

The incident: a Binance spot venue configured with an HMAC key was added to a node
running three others. Its execution client failed `session.logon` - the WebSocket API
takes only Ed25519 - and Nautilus starts the trader only once *every* client reports
connected, so no venue's desks started and the node left at its start deadline.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import time

import pytest
from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.config import (
    InstrumentProviderConfig,
    LiveDataClientConfig,
    LiveExecClientConfig,
    LiveExecEngineConfig,
    LoggingConfig,
    StrategyConfig,
    TradingNodeConfig,
)
from nautilus_trader.live.data_client import LiveMarketDataClient
from nautilus_trader.live.execution_client import LiveExecutionClient
from nautilus_trader.live.factories import LiveDataClientFactory, LiveExecClientFactory
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import ClientId, InstrumentId, Venue
from nautilus_trader.trading.strategy import Strategy

from till_infinity.node import isolation, probe

LOGON = "Request session.logon failed: HMAC-SHA-256 API key is not supported."

#: How each fake venue's execution client behaves on connect, by venue name.
BEHAVIOUR: dict[str, str] = {}


class _Feed(LiveMarketDataClient):
    async def _connect(self) -> None:
        return None

    async def _disconnect(self) -> None:
        return None


class _Orders(LiveExecutionClient):
    async def _connect(self) -> None:
        how = BEHAVIOUR.get(str(self.venue), "ok")
        if how == "logon":
            raise RuntimeError(LOGON)
        if how == "hang":
            await asyncio.sleep(3600)

    async def _disconnect(self) -> None:
        return None


class _FeedFactory(LiveDataClientFactory):
    @staticmethod
    def create(loop, name, config, msgbus, cache, clock):
        return _Feed(
            loop=loop,
            client_id=ClientId(name),
            venue=Venue(name),
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            instrument_provider=InstrumentProvider(InstrumentProviderConfig()),
        )


class _OrdersFactory(LiveExecClientFactory):
    @staticmethod
    def create(loop, name, config, msgbus, cache, clock):
        return _Orders(
            loop=loop,
            client_id=ClientId(name),
            venue=Venue(name),
            oms_type=OmsType.NETTING,
            account_type=AccountType.CASH,
            base_currency=USD,
            instrument_provider=InstrumentProvider(InstrumentProviderConfig()),
            msgbus=msgbus,
            cache=cache,
            clock=clock,
        )


class _DeskConfig(StrategyConfig, frozen=True):
    instrument_id: InstrumentId


class _Desk(Strategy):
    pass


def _run(behaviour: dict[str, str], *, guarded: bool = True, timeout: float = 4.0):
    """Run a two-venue node until its trader starts or `timeout` passes.

    Returns `(started, guard, running desks, actor ids, exec clients, data clients)`.
    """
    BEHAVIOUR.clear()
    BEHAVIOUR.update(behaviour)
    names = ("GOOD", "BAD")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    node = TradingNode(
        config=TradingNodeConfig(
            trader_id="TESTER-001",
            logging=LoggingConfig(log_level="ERROR"),
            exec_engine=LiveExecEngineConfig(reconciliation=False),
            data_clients={name: LiveDataClientConfig() for name in names},
            exec_clients={name: LiveExecClientConfig() for name in names},
            timeout_connection=timeout,
            timeout_disconnection=1.0,
            timeout_post_stop=0.1,
        ),
        loop=loop,
    )
    guard = isolation.Isolation(names, timeout)
    guard.bind(node)
    for name in names:
        feed, orders = _FeedFactory, _OrdersFactory
        if guarded:
            feed, orders = guard.guard(name, feed, "data"), guard.guard(name, orders, "execution")
        node.add_data_client_factory(name, feed)
        node.add_exec_client_factory(name, orders)
    for name in names:
        tag = name.lower()
        node.trader.add_strategy(
            _Desk(_DeskConfig(instrument_id=InstrumentId.from_str(f"X.{name}"), order_id_tag=tag))
        )
        node.trader.add_actor(Actor(ActorConfig(component_id=f"Watch-{name}")))
    node.build()

    async def scenario():
        task = loop.create_task(node.run_async())
        try:
            ends = time.monotonic() + timeout + 1.5
            while time.monotonic() < ends and not node.trader.is_running:  # noqa: ASYNC110
                await asyncio.sleep(0.05)
            return (
                node.trader.is_running,
                {
                    s.config.instrument_id.venue.value
                    for s in node.trader.strategies()
                    if s.is_running
                },
                {str(a.id) for a in node.trader.actors()},
                {str(c) for c in node.kernel.exec_engine.registered_clients},
                {str(c) for c in node.kernel.data_engine.registered_clients},
            )
        finally:
            await node.stop_async()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    try:
        started, desks, actors, orders, feeds = loop.run_until_complete(scenario())
    finally:
        node.dispose()
        if not loop.is_closed():
            loop.close()
        asyncio.set_event_loop(None)
    return started, guard, desks, actors, orders, feeds


def test_every_venue_connecting_drops_nothing():
    """The control: with both venues answering, the guard must change nothing - a
    guard that dropped a healthy venue would turn this fix into a new outage."""
    started, guard, desks, actors, orders, feeds = _run({})
    assert started
    assert guard.down == {}
    assert desks == {"GOOD", "BAD"}
    assert {"Watch-GOOD", "Watch-BAD"} <= actors
    assert orders == feeds == {"GOOD", "BAD"}


def test_a_venue_that_cannot_log_in_is_dropped_and_the_others_trade():
    """The incident's shape. The failed venue's clients leave both engines and its
    desks and actors leave the trader, so the kernel's all-connected wait passes on
    the venue that answered and its desk starts."""
    started, guard, desks, actors, orders, feeds = _run({"BAD": "logon"})
    assert started, "the trader never started: one venue's login still holds the node"
    assert list(guard.down) == ["BAD"]
    assert "HMAC-SHA-256" in guard.down["BAD"]
    assert "execution" in guard.down["BAD"]
    assert desks == {"GOOD"}
    assert "Watch-GOOD" in actors
    assert "Watch-BAD" not in actors
    assert orders == feeds == {"GOOD"}
    assert guard.removed == 1


def test_without_the_guard_one_failed_login_holds_every_venue():
    """Why the guard exists, and the mutation check on it: the same failure with the
    factories unwrapped leaves the trader unstarted for every venue, GOOD included."""
    started, _, desks, *_ = _run({"BAD": "logon"}, guarded=False, timeout=1.5)
    assert not started
    assert desks == set()


def test_a_venue_that_hangs_is_dropped_before_the_kernel_gives_up():
    """A connect that never returns is cut at `DEADLINE_SHARE` of the timeout, inside
    the kernel's own wait, so a hung venue costs a delay and not the node."""
    started, guard, desks, *_ = _run({"BAD": "hang"}, timeout=2.0)
    assert started
    assert "did not connect within" in guard.down["BAD"]
    assert desks == {"GOOD"}


def test_only_the_first_connect_can_drop_a_venue():
    """A reconnect failing mid-session is the client's to retry. Dropping the venue
    then would remove desks that hold open positions."""

    class Client:
        calls = 0

        async def _connect(self):
            Client.calls += 1
            if Client.calls > 1:
                raise RuntimeError("socket closed")

    guard = isolation.Isolation(("A",), 10.0)
    client = Client()
    guard.watch("A", client, "execution")
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(client._connect())
        with pytest.raises(RuntimeError):
            loop.run_until_complete(client._connect())
    finally:
        loop.close()
    assert guard.down == {}


# -- the healthcheck -------------------------------------------------------------------


def _status(tmp_path, down, venues=("DERIV", "MT5", "BYBIT", "BINANCE")):
    path = tmp_path / "status.json"
    path.write_text(
        json.dumps(
            {
                "at": time.time(),
                "running": True,
                "venue_connected": True,
                "strategies": 4,
                "armed": True,
                "venues": list(venues),
                "primary": venues[0],
                "down": down,
            }
        )
    )
    return path


def test_a_secondary_venue_down_is_healthy_and_says_so(tmp_path):
    ok, reason = probe.healthy(_status(tmp_path, {"BINANCE": "needs Ed25519"}))
    assert ok
    assert "BINANCE (needs Ed25519)" in reason


def test_the_primary_venue_down_is_unhealthy(tmp_path):
    ok, reason = probe.healthy(_status(tmp_path, {"DERIV": "logon failed"}))
    assert not ok
    assert "primary venue DERIV" in reason


def test_every_venue_down_is_unhealthy(tmp_path):
    ok, reason = probe.healthy(_status(tmp_path, {"A": "x", "B": "y"}, venues=("A", "B")))
    assert not ok
    assert "every venue is down" in reason


def test_nothing_down_reads_as_before(tmp_path):
    """The control: a status with no venue down keeps the old healthy wording."""
    ok, reason = probe.healthy(_status(tmp_path, {}))
    assert ok
    assert "down" not in reason


# -- the key type, refused before a client is built -------------------------------------

#: A PKCS#8 Ed25519 private key around 32 zero bytes: the shape Binance issues.
ED25519 = base64.b64encode(bytes.fromhex("302e020100300506032b657004220420") + bytes(32)).decode()
HMAC = "hmacsecretAbCdEf0123456789hmacsecretAbCdEf0123456789"


def _binance(monkeypatch, product, secret, venue="BINANCE"):
    from till_infinity.venues.binance import settings

    monkeypatch.setenv(f"TRADING_{venue}_PRODUCT", product)
    monkeypatch.setenv(f"TRADING_{venue}_API_KEY", "key-that-must-not-be-logged")
    monkeypatch.setenv(f"TRADING_{venue}_API_SECRET", secret)
    return settings.refusal(venue)


def test_binance_spot_with_an_hmac_secret_is_refused_without_quoting_it(monkeypatch):
    reason = _binance(monkeypatch, "spot", HMAC)
    assert "Ed25519" in reason
    assert "TRADING_BINANCE_API_SECRET" in reason
    assert HMAC not in reason
    assert "key-that-must-not-be-logged" not in reason


def test_binance_spot_with_an_ed25519_key_is_accepted(monkeypatch):
    """The control: the adapter's own detector reads the key as Ed25519."""
    assert _binance(monkeypatch, "spot", ED25519) == ""
    pem = f"-----BEGIN PRIVATE KEY-----\n{ED25519}\n-----END PRIVATE KEY-----"
    assert _binance(monkeypatch, "spot", pem) == ""


def test_binance_futures_with_an_hmac_secret_is_accepted(monkeypatch):
    """Futures logs in with HMAC through a REST listen key, so refusing it would drop
    a venue that works."""
    assert _binance(monkeypatch, "futures", HMAC) == ""


def test_a_refused_venue_is_not_built_and_the_others_keep_their_desk_ids(monkeypatch):
    """Through `live.build`: no BINANCE client and no BINANCE desk, and the MT5 desks
    keep their venue-qualified ids, which a refused venue must not change."""
    from till_infinity.node import live

    monkeypatch.setenv("TRADING_VENUES", "MT5,BINANCE")
    monkeypatch.setenv("TRADING_SYMBOLS_MT5", "EURUSD")
    monkeypatch.setenv("TRADING_SYMBOLS_BINANCE", "BTCUSDT")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.delenv("STATESPACE_BARS", raising=False)

    def built(secret):
        _binance(monkeypatch, "spot", secret)
        made = asyncio.new_event_loop()
        asyncio.set_event_loop(made)
        try:
            node = live.build()
            try:
                return (
                    {str(c) for c in node.kernel.exec_engine.registered_clients},
                    {str(s.id) for s in node.trader.strategies()},
                )
            finally:
                node.dispose()
        finally:
            asyncio.set_event_loop(None)
            made.close()

    clients, desks = built(HMAC)
    assert clients == {"MT5"}
    assert desks
    assert not any("BINANCE" in desk for desk in desks if desk != "Sweeper-BOOK")
    assert all(desk.endswith("_MT5") for desk in desks if desk != "Sweeper-BOOK")

    clients, desks = built(ED25519)
    assert clients == {"MT5", "BINANCE"}
    assert any(desk.endswith("_BINANCE") for desk in desks)
