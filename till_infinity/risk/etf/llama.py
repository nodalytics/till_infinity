"""DefiLlama's public ETF feed: per-asset daily net flow history and a per-fund snapshot.

No key. Every money column is USD. `/flows` is one row per asset and US trading day;
`/overview` is each fund on its latest day only, so per-fund history exists only from
the snapshots this desk keeps. Neither carries holdings in coins.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import httpx

BASE = "https://etfs.llama.fi"
SOURCE = "defillama"


@dataclass(frozen=True)
class Fund:
    """One fund on `day`. A None column is one the source left out, never a zero."""

    ticker: str
    asset: str
    issuer: str
    day: str
    flow_usd: float | None
    aum_usd: float | None
    volume_usd: float | None


def number(value: Any) -> float | None:
    """A reported number, or None for a missing, blank, "-" or non-finite cell."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", "")
        if value in ("", "-"):
            return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def parse_flows(body: Any) -> dict[str, dict[str, float]]:
    """`/flows` as {asset: {day: net flow in USD}}. A row with no number is left out."""
    out: dict[str, dict[str, float]] = {}
    for row in body if isinstance(body, list) else []:
        if not isinstance(row, dict):
            continue
        asset, day = str(row.get("gecko_id") or ""), str(row.get("day") or "")[:10]
        usd = number(row.get("total_flow_usd"))
        if asset and len(day) == 10 and usd is not None:
            out.setdefault(asset, {})[day] = usd
    return out


def parse_overview(body: Any) -> list[Fund]:
    """`/overview` as funds. Flow and volume are for `aum_as_of`, the fund's latest day."""
    out = []
    for row in body if isinstance(body, list) else []:
        if not isinstance(row, dict) or not row.get("ticker") or not row.get("asset"):
            continue
        out.append(
            Fund(
                ticker=str(row["ticker"]),
                asset=str(row["asset"]),
                issuer=str(row.get("issuer") or ""),
                day=str(row.get("aum_as_of") or "")[:10],
                flow_usd=number(row.get("flows")),
                aum_usd=number(row.get("aum")),
                volume_usd=number(row.get("volume")),
            )
        )
    return out


def fetch(base: str = BASE, timeout: float = 20.0) -> tuple[Any, Any]:
    """The raw `/flows` and `/overview` bodies. Raises on any HTTP error."""
    with httpx.Client(base_url=base or BASE, timeout=timeout) as client:
        bodies = []
        for path in ("/flows", "/overview"):
            response = client.get(path)
            response.raise_for_status()
            bodies.append(response.json())
    return bodies[0], bodies[1]
