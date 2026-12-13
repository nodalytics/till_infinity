"""Deriv payment agents over REST. Scope `payment`.

Deposits and withdrawals carry a `request_id`, generated when not given: a reused
one answers `RequestIDUsed` rather than moving money twice, and it is the only way
to poll the outcome. Neither call is retried here, because a retry that meets
`RequestIDUsed` would read as a failure of a transfer that went through.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from till_infinity.venues.deriv.http.client import DerivHttpClient

TERMINAL = frozenset({"complete", "rejected", "failed", "dry_run_ok"})


def _data(resp: Any) -> Any:
    return (resp or {}).get("data")


class DerivPaymentAgents:
    def __init__(self, http: DerivHttpClient) -> None:
        self._http = http

    async def settings(self) -> dict[str, Any]:
        return _data(await self._http.request("GET", "/payment-agents/v1/clients/me")) or {}

    async def set_show_real_name(self, show: bool) -> dict[str, Any]:
        resp = await self._http.request(
            "PATCH",
            "/payment-agents/v1/clients/me",
            json={"data": {"show_real_name": show}},
            retry=True,
        )
        return _data(resp) or {}

    async def agents(
        self,
        currency: str,
        *,
        country: str | None = None,
        page: int = 1,
        per_page: int = 25,
    ) -> list[dict[str, Any]]:
        """Listed agents for `currency`; `country` is ISO 3166-1 alpha-2, lower case."""
        resp = await self._http.request(
            "GET",
            "/payment-agents/v1/agents",
            query={"currency": currency, "country": country, "page": page, "per_page": per_page},
        )
        return _data(resp) or []

    async def agent(self, agent_id: int | str = "me") -> dict[str, Any]:
        return _data(await self._http.request("GET", f"/payment-agents/v1/agents/{agent_id}")) or {}

    async def statistics(self) -> dict[str, Any]:
        resp = await self._http.request("GET", "/payment-agents/v1/agent-statistics")
        return _data(resp) or {}

    async def transfer(
        self,
        *,
        to_nickname: str,
        amount: Decimal | str,
        currency: str,
        request_id: str | None = None,
        notes: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """An agent's deposit into a client. `dry_run` validates and moves nothing."""
        body: dict[str, Any] = {
            "to_nickname": to_nickname,
            "amount": str(amount),
            "currency": currency,
            "request_id": request_id or uuid.uuid4().hex,
            "dry_run": dry_run,
        }
        if notes:
            body["notes"] = notes
        resp = await self._http.request(
            "POST", "/payment-agents/v1/transfer", json={"data": body}, retry=False
        )
        return {**(_data(resp) or {}), "request_id": body["request_id"]}

    async def transfer_status(self, request_id: str) -> dict[str, Any]:
        return (
            _data(await self._http.request("GET", f"/payment-agents/v1/transfer/{request_id}"))
            or {}
        )

    async def withdrawal_code(
        self, *, agent_id: int, amount: Decimal | str, currency: str
    ) -> dict[str, Any]:
        """Sends the six-digit code a withdrawal needs; `next_request_at` bounds the next one."""
        resp = await self._http.request(
            "POST",
            "/payment-agents/v1/withdraw/verification_code",
            json={"data": {"agent_id": agent_id, "amount": str(amount), "currency": currency}},
            retry=False,
        )
        return _data(resp) or {}

    async def withdraw(
        self,
        *,
        agent_id: int,
        amount: Decimal | str,
        currency: str,
        verification_code: str,
        request_id: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Starts `pending`; poll `withdrawal_status` with the returned `request_id`."""
        if agent_id < 1:
            raise ValueError(f"agent_id must be at least 1, got {agent_id}")
        body: dict[str, Any] = {
            "agent_id": agent_id,
            "amount": str(amount),
            "currency": currency,
            "verification_code": verification_code,
            "request_id": request_id or uuid.uuid4().hex,
        }
        if notes:
            body["notes"] = notes
        resp = await self._http.request(
            "POST", "/payment-agents/v1/withdraw", json={"data": body}, retry=False
        )
        return {**(_data(resp) or {}), "request_id": body["request_id"]}

    async def withdrawal_status(self, request_id: str) -> dict[str, Any]:
        return (
            _data(await self._http.request("GET", f"/payment-agents/v1/withdraw/{request_id}"))
            or {}
        )
