"""A position kept open through a restart is found again as the rule's own.

A deploy restarts the node and the rules no longer flatten on stop, so the restarted
node must re-attach: same position id, its stop still resting at Deriv and here, and
no phantom order invented for it. That is what a persisted cache and reconciliation are
for (`node/live._cache`), and what failed on MT5 on 2026-11-21 without them.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
import threading
import time

import pytest
from nautilus_trader.model.enums import OrderStatus
from nautilus_trader.model.events import PositionOpened
from nautilus_trader.model.objects import Price

from till_infinity.node import live

from .fake_server import FakeDeriv, until
from .test_multiplier_node import ENTRY, _protected_buy, _ready, multipliers
from .test_node_e2e import UNDERLYING, Probe, Recorder, _deriv, _node, _rest

pytestmark = pytest.mark.skipif(shutil.which("redis-server") is None, reason="needs redis-server")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def redis(monkeypatch):
    """A private, unpersisted Redis, reached the way the live node reaches its own."""
    port = _free_port()
    proc = subprocess.Popen(
        ["redis-server", "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(50):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    monkeypatch.setenv("TRADING_CACHE_REDIS", f"127.0.0.1:{port}")
    monkeypatch.delenv("TRADING_CACHE_REDIS_PASSWORD", raising=False)
    yield
    proc.terminate()
    proc.wait(timeout=10)


class _Venue:
    """The fake Deriv on its own thread, so it outlives each node's event loop."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

        async def start():
            self.server = FakeDeriv()
            await self.server.__aenter__()
            self.rest = _rest(self.server.url)
            self.http_url, _ = await self.rest.__aenter__()
            _deriv(self.server)
            multipliers(self.server)
            # Reconciliation reads closed contracts; none have closed here.
            self.server.on("profit_table", {"profit_table": {"transactions": []}})

        asyncio.run_coroutine_threadsafe(start(), self.loop).result(timeout=10)

    def close(self) -> None:
        async def stop():
            await self.rest.__aexit__(None, None, None)
            await self.server.__aexit__(None, None, None)

        asyncio.run_coroutine_threadsafe(stop(), self.loop).result(timeout=10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)


def _run(venue: _Venue, body) -> None:
    """One node's life: the production cache, reconciliation on, as `tis` runs."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    node = _node(loop, venue.server.url, venue.http_url, cache=live._cache(), reconciliation=True)
    probe = Probe(Recorder(buy=False))
    node.trader.add_strategy(probe)

    async def scenario():
        task = loop.create_task(node.run_async())
        try:
            await body(node, probe)
        finally:
            await node.stop_async()
            await asyncio.sleep(0.5)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    try:
        loop.run_until_complete(scenario())
    finally:
        node.dispose()
        if not loop.is_closed():
            loop.close()


def _open_and_restart(after_down, after) -> None:
    """Open a protected R_75 buy, stop the node, let `after_down` change Deriv, restart."""
    venue = _Venue()
    first: dict = {}
    try:

        async def before(node, probe) -> None:
            await _ready(probe)
            _, protect = _protected_buy(probe, stop=19_920.0, target=20_100.0)
            await until(lambda: bool(probe.seen(PositionOpened)), timeout=15.0)
            stop = probe.cache.order(protect.client_order_id)
            await until(lambda: stop.status == OrderStatus.ACCEPTED, timeout=5.0)
            first["position"] = probe.cache.positions_open()[0].id
            first["orders"] = {o.client_order_id for o in probe.cache.orders()}
            first["stop"] = protect.client_order_id

        _run(venue, before)
        after_down(venue.server)
        first["updates"] = len(venue.server.requests("contract_update"))

        async def restarted(node, probe) -> None:
            await _ready(probe)
            await after(probe, venue.server, first)

        _run(venue, restarted)
    finally:
        venue.close()


_SOLD_FIELDS = {"contract_type": "MULTUP", "multiplier": 200, "buy_price": "5.00",
                "entry_spot": str(ENTRY), "commission": "0.45"}  # fmt: skip


def test_a_restarted_node_finds_its_position_its_stop_and_no_phantom(redis) -> None:
    """Deriv still holds the contract. The restarted node has the same position, its stop
    resting, exactly the orders it had and none invented; moving the stop reaches Deriv,
    so the client re-attached to the contract."""

    def still_open(server) -> None:
        server.on(
            "portfolio",
            {
                "portfolio": {
                    "contracts": [{"contract_id": 555, "underlying_symbol": "R_75", **_SOLD_FIELDS}]
                }
            },
        )
        server.on(
            "proposal_open_contract",
            {"proposal_open_contract": {"contract_id": 555, "is_sold": 0, **_SOLD_FIELDS},
             "subscription": {"id": "poc"}},
        )  # fmt: skip

    async def after(probe, server, first) -> None:
        await until(lambda: bool(probe.cache.positions_open()), timeout=15.0)
        (held,) = probe.cache.positions_open()
        assert held.id == first["position"]
        stop = probe.cache.order(first["stop"])
        assert stop is not None
        assert stop.status == OrderStatus.ACCEPTED
        assert {o.client_order_id for o in probe.cache.orders()} == first["orders"]
        probe.modify_order(stop, trigger_price=Price(19_950.0, 4))
        await until(lambda: len(server.requests("contract_update")) > first["updates"], timeout=5.0)

    _open_and_restart(still_open, after)


def test_a_contract_closed_while_the_node_was_down_is_settled_on_restart(redis) -> None:
    """Deriv took the profit during the deploy: the contract is gone from the portfolio and
    sold for $6.20 on the $5 stake. The restarted node closes the position on the target
    leg, cancels the stop, and books Deriv's +$1.20. Left alone, the books would hold a
    position with nothing behind it."""

    def sold(server) -> None:
        server.on("portfolio", {"portfolio": {"contracts": []}})
        server.on(
            "proposal_open_contract",
            {
                "proposal_open_contract": {
                    "contract_id": 555,
                    "is_sold": 1,
                    "sell_price": "6.20",
                    **_SOLD_FIELDS,
                }
            },
        )

    async def after(probe, server, first) -> None:
        await until(lambda: not probe.cache.positions_open(), timeout=15.0)
        (closed,) = probe.cache.positions_closed()
        assert closed.id == first["position"]
        assert float(closed.realized_pnl) == pytest.approx(1.20, abs=0.01)
        assert probe.cache.order(first["stop"]).status == OrderStatus.CANCELED
        target = next(o for o in probe.cache.orders() if o.order_type.name == "LIMIT")
        assert target.status == OrderStatus.FILLED

    _open_and_restart(sold, after)


def _trail_after_restart(redis, monkeypatch, reattach: bool) -> int:
    """Open a protected buy (entry 20,010, stop 19,920), restart, and offer the restarted
    rule a bar closing at 20,060: the trail should move the stop to 19,970."""
    from types import SimpleNamespace

    from till_infinity.strategies import _exit

    if not reattach:
        monkeypatch.setattr(_exit, "reattach", lambda strategy, held: False)

    def still_open(server) -> None:
        server.on(
            "portfolio",
            {
                "portfolio": {
                    "contracts": [{"contract_id": 555, "underlying_symbol": "R_75", **_SOLD_FIELDS}]
                }
            },
        )
        server.on(
            "proposal_open_contract",
            {"proposal_open_contract": {"contract_id": 555, "is_sold": 0, **_SOLD_FIELDS},
             "subscription": {"id": "poc"}},
        )  # fmt: skip

    moved: dict = {}

    async def after(probe, server, first) -> None:
        await until(lambda: bool(probe.cache.positions_open()), timeout=15.0)
        rule = SimpleNamespace(
            cache=probe.cache,
            id=probe.id,
            log=probe.log,
            config=SimpleNamespace(instrument_id=UNDERLYING),
            instrument=probe.cache.instrument(UNDERLYING),
            modify_order=probe.modify_order,
        )
        fresh = _exit.Trailing()  # what a restarted rule holds: nothing
        moved["to"] = _exit.advance(rule, fresh, 20_060.0)
        await asyncio.sleep(2.5)
        moved["updates"] = len(server.requests("contract_update")) - first["updates"]

    _open_and_restart(still_open, after)
    return moved


def test_a_restarted_rule_trails_the_stop_of_a_position_it_did_not_open(redis, monkeypatch):
    """Found on tis: positions sat hours in profit (BTC +$173) behind their opening stop,
    because the trail lived in memory and every restart dropped it. The restarted rule now
    re-attaches to the resting stop and moves it to 19,970; with re-attachment off (the
    control) nothing moves."""
    trailed = _trail_after_restart(redis, monkeypatch, reattach=True)
    assert trailed["to"] == pytest.approx(19_970.0)
    assert trailed["updates"] >= 1


def test_without_reattachment_a_restarted_rule_leaves_the_stop_where_it_was(redis, monkeypatch):
    still = _trail_after_restart(redis, monkeypatch, reattach=False)
    assert still["to"] is None
    assert still["updates"] == 0


def _account_keys() -> list[str]:
    port = os.environ["TRADING_CACHE_REDIS"].rpartition(":")[2]
    out = subprocess.run(
        ["redis-cli", "-p", port, "--scan", "--pattern", "*accounts*"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.split()


@pytest.mark.parametrize(("asked", "kept"), [("", False), ("1", True)])
def test_account_events_stay_out_of_redis_and_a_restart_has_derivs_balance(
    redis, monkeypatch, asked, kept
) -> None:
    """Redis kept every account state for good, ~21,000 a day on Bybit, and Nautilus
    cannot delete one there. Off by default, none is written - and a restarted node
    still has its account, because Deriv sends the balance on connect. Asked for, the
    control, they are written."""
    monkeypatch.setenv("TRADING_CACHE_ACCOUNT_EVENTS", asked)
    venue = _Venue()
    balances: list[float] = []

    async def life(node, probe) -> None:
        await _ready(probe)
        account = probe.portfolio.account(UNDERLYING.venue)
        balances.append(float(account.balance_total().as_double()))

    try:
        _run(venue, life)
        keys = _account_keys()
        _run(venue, life)
    finally:
        venue.close()
    assert bool(keys) is kept, keys
    assert balances == [10_000.0, 10_000.0]
