"""Deriv's server-side automation over a real socket: what a run starts with, and who hears it."""

from __future__ import annotations

import asyncio

import pytest

from till_infinity.venues.deriv.common.errors import DerivRequestError
from till_infinity.venues.deriv.contracts import ContractSpec
from till_infinity.venues.deriv.websocket.automation import DerivAutomation
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

from .fake_server import FakeDeriv, until


async def _connected(server: FakeDeriv) -> DerivWebSocketClient:
    ws = DerivWebSocketClient(loop=asyncio.get_running_loop(), url=server.url, poll_secs=0.05)
    ws.set_handler(lambda msg: None)
    await ws.connect()
    return ws


async def test_a_run_buys_the_contract_its_spec_names() -> None:
    """The template is the proposal body without its key: a run and a node buy one contract."""
    async with FakeDeriv() as server:
        server.on("auto_start", {"auto_start": {"run_id": "r1", "status": "running"}})
        ws = await _connected(server)
        try:
            run = await DerivAutomation(ws).start(
                "martingale",
                ContractSpec.parse("R_75:MULTUP:x100"),
                stake=10,
                currency="USD",
                parameters={"initial_stake": "10"},
                limit_order={"take_profit": 5.0},
            )
            assert run["run_id"] == "r1"
            (sent,) = server.requests("auto_start")
            assert sent["contract_template"] == {
                "amount": 10,
                "basis": "stake",
                "contract_type": "MULTUP",
                "currency": "USD",
                "underlying_symbol": "R_75",
                "multiplier": 100,
                "limit_order": {"take_profit": 5.0},
            }
        finally:
            await ws.disconnect()


async def test_a_refusal_raises_with_the_venues_code() -> None:
    async with FakeDeriv() as server:
        server.on("auto_stop", {"error": {"code": "RunNotFound", "message": "no such run"}})
        ws = await _connected(server)
        try:
            with pytest.raises(DerivRequestError) as err:
                await DerivAutomation(ws).stop("r9")
            assert err.value.code == "RunNotFound"
        finally:
            await ws.disconnect()


async def test_following_a_run_delivers_its_updates_and_not_another_runs() -> None:
    """Both runs stream on one socket; each follower sees only its own. After
    `unfollow` nothing more arrives."""
    async with FakeDeriv() as server:
        server.on(
            "auto_get",
            lambda r: {"auto_get": {"run_id": r["run_id"]}, "subscription": {"id": "s1"}},
        )
        server.on("forget", {"forget": 1})
        ws = await _connected(server)
        updates: list[dict] = []
        try:
            automation = DerivAutomation(ws)
            handle = await automation.follow("r1", updates.append)
            await until(lambda: len(updates) == 1)
            for run_id in ("r2", "r1"):
                await server.push(
                    {
                        "msg_type": "auto_get",
                        "auto_get": {"run_id": run_id, "total_stake": 20},
                        "subscription": {"id": "s1"},
                    },
                )
            await until(lambda: len(updates) == 2)
            assert [u["run_id"] for u in updates] == ["r1", "r1"]
            await automation.unfollow(handle)
            await server.push(
                {"msg_type": "auto_get", "auto_get": {"run_id": "r1"}, "subscription": {"id": "s1"}}
            )
            await asyncio.sleep(0.3)
            assert len(updates) == 2
        finally:
            await ws.disconnect()
