"""Deriv's server-side automation (`auto_*`): a strategy Deriv runs, buying contracts itself.

Contracts an automation run buys are not Nautilus orders. The execution client
does not follow them and the portfolio does not hold them; read a run's own
`total_stake`, `total_payout` and `contracts` instead.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from till_infinity.venues.deriv.contracts import ContractSpec
from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient

RUN_STATUSES = frozenset({"running", "paused", "stopped"})
STOP_REASONS = frozenset({"error", "user_stopped", "condition_triggered"})


class DerivAutomation:
    def __init__(self, ws_client: DerivWebSocketClient) -> None:
        self._ws = ws_client
        self._followers: dict[str, Callable[[dict[str, Any]], None]] = {}

    async def strategies(self) -> list[dict[str, Any]]:
        """Each with `strategy_id`, `parameters` (its schema) and `supported_contract_types`."""
        return (await self._ws.call({"auto_list_strategies": 1}) or {}).get("strategies", [])

    async def start(
        self,
        strategy_id: str,
        spec: ContractSpec,
        *,
        stake: float,
        currency: str,
        parameters: dict[str, Any],
        limit_order: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Start a run buying `spec`; `parameters` follow the strategy's own schema."""
        template = spec.template(stake=stake, currency=currency)
        if limit_order:
            template["limit_order"] = limit_order
        return await self._ws.call(
            {
                "auto_start": 1,
                "strategy_id": strategy_id,
                "contract_template": template,
                "strategy_parameters": parameters,
            },
        )

    async def stop(self, run_id: str) -> dict[str, Any]:
        """No further buys; contracts already open run to settlement."""
        return await self._ws.call({"auto_stop": 1, "run_id": run_id})

    async def pause(self, run_id: str) -> dict[str, Any]:
        return await self._ws.call({"auto_pause": 1, "run_id": run_id})

    async def resume(self, run_id: str) -> dict[str, Any]:
        return await self._ws.call({"auto_resume": 1, "run_id": run_id})

    async def runs(self) -> list[dict[str, Any]]:
        """Every run on the account, without its contracts; `run` has those."""
        return (await self._ws.call({"auto_list": 1}) or {}).get("runs", [])

    async def run(self, run_id: str) -> dict[str, Any]:
        return await self._ws.call({"auto_get": 1, "run_id": run_id})

    async def follow(self, run_id: str, on_update: Callable[[dict[str, Any]], None]) -> str | None:
        """Stream a run's updates to `on_update` until `unfollow`; returns the stream handle."""

        def deliver(frame: dict[str, Any]) -> None:
            run = frame.get("auto_get") or {}
            if run.get("run_id") == run_id:
                on_update(run)

        self._ws.add_listener("auto_get", deliver)
        handle = await self._ws.subscribe({"auto_get": 1, "run_id": run_id})
        if handle is None:
            self._ws.remove_listener("auto_get", deliver)
            return None
        self._followers[handle] = deliver
        return handle

    async def unfollow(self, handle: str) -> None:
        deliver = self._followers.pop(handle, None)
        if deliver is not None:
            self._ws.remove_listener("auto_get", deliver)
        await self._ws.forget(handle)
