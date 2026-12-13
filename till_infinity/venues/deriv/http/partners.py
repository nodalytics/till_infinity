"""Deriv partner and application reporting over REST. Scope `application_read`.

These endpoints answer without the `data` envelope the others use, except
markup statistics; each method returns the body as the venue sends it.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from till_infinity.venues.deriv.http.client import DerivHttpClient


class DerivPartners:
    def __init__(self, http: DerivHttpClient) -> None:
        self._http = http

    async def markup_statistics(self, start: date, end: date) -> dict[str, Any]:
        """App markup, volume and payout in USD over UTC dates, both inclusive."""
        resp = await self._http.request(
            "GET",
            "/applications/v1/markup-statistics",
            query={"date_from": start.isoformat(), "date_to": end.isoformat()},
        )
        return (resp or {}).get("data") or {}

    async def overview(self, start: date, end: date) -> dict[str, Any]:
        """Signups, earnings and activity over at most 730 days."""
        if end < start or (end - start).days > 730:
            raise ValueError(
                f"the period {start}..{end} must run forward and span at most 730 days"
            )
        return (
            await self._http.request(
                "GET",
                "/partners/analytics/v1/overview",
                query={"start_date": start.isoformat(), "end_date": end.isoformat()},
            )
            or {}
        )

    async def tagged_clients(self, client_ids: list[str]) -> dict[str, Any]:
        if not 1 <= len(client_ids) <= 100:
            raise ValueError(f"check 1 to 100 clients at once, not {len(client_ids)}")
        return (
            await self._http.request(
                "POST", "/partners/client-tags/check", json={"client_ids": client_ids}, retry=True
            )
            or {}
        )
