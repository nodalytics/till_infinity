"""Every ETF day seen, with when it was first seen and what it first read.

A day absent from the source stays absent here: weekends and US holidays have no
row, and none is ever written as zero. A changed value keeps its first reading in
`first_usd`, so late reporting can be measured rather than overwritten.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .llama import SOURCE, Fund

UNITS = {
    "flow_usd": "net creations minus redemptions, USD, one US trading day",
    "aum_usd": "net assets at the day's close, USD",
    "volume_usd": "shares traded times price, USD",
}
#: The source shows a fund that has not reported yet as 0, not as missing.
BIAS = (
    "a fund that reports late is counted as 0 at the source, so a day's total is "
    "biased toward zero until it reports; first_usd keeps the first reading"
)
#: The source rounds each fund to 0.1M USD, so a sum of n funds may be off by n * 0.05M.
ROUNDING_USD = 50_000.0


class History:
    def __init__(self, body: dict[str, Any] | None = None) -> None:
        body = body or {}
        self.totals: dict[str, dict[str, dict[str, Any]]] = body.get("totals") or {}
        self.funds: dict[str, dict[str, Any]] = body.get("funds") or {}

    def merge_totals(self, totals: dict[str, dict[str, float]], now: float) -> tuple[int, int]:
        """Add new days and record changed ones; returns (added, revised)."""
        added = revised = 0
        for asset, days in totals.items():
            mine = self.totals.setdefault(asset, {})
            for day, usd in days.items():
                cell = mine.get(day)
                if cell is None:
                    mine[day] = {"usd": usd, "seen": now}
                    added += 1
                elif cell["usd"] != usd:
                    cell.setdefault("first_usd", cell["usd"])
                    cell["usd"], cell["revised"] = usd, now
                    revised += 1
        return added, revised

    def merge_funds(self, funds: list[Fund], now: float) -> None:
        for f in funds:
            if not f.day:
                continue
            entry = self.funds.setdefault(f.ticker, {"asset": f.asset, "issuer": f.issuer})
            entry |= {"asset": f.asset, "issuer": f.issuer}
            cell = entry.setdefault("days", {}).setdefault(f.day, {"seen": now})
            for name in ("flow_usd", "aum_usd", "volume_usd"):
                value = getattr(f, name)
                if value is None:
                    continue
                if name == "flow_usd" and name in cell and cell[name] != value:
                    cell.setdefault("first_usd", cell[name])
                    cell["revised"] = now
                cell[name] = value

    def check(self, asset: str, day: str) -> dict[str, Any]:
        """Whether the funds' flows on `day` add up to the asset's total for it.

        Agreement is what ties the snapshot's flows to `day`; a fund with no flow
        is listed in `missing` and the sum is then not checked.
        """
        rows = {
            t: e["days"][day]
            for t, e in self.funds.items()
            if e["asset"] == asset and day in e.get("days", {})
        }
        held = {t: c["flow_usd"] for t, c in rows.items() if "flow_usd" in c}
        missing = sorted(t for t in rows if t not in held)
        total = (self.totals.get(asset) or {}).get(day, {}).get("usd")
        out: dict[str, Any] = {"day": day, "funds": len(rows), "missing": missing}
        if total is None or not held or missing:
            return out | {"agree": None}
        tolerance = ROUNDING_USD * (len(held) + 1)
        summed = sum(held.values())
        return out | {
            "funds_usd": summed,
            "total_usd": total,
            "agree": abs(summed - total) <= tolerance,
        }

    def summary(self, at: float, days: int = 5) -> dict[str, Any]:
        """Per asset: the last `days` totals, and each fund on the asset's latest fund day."""
        assets: dict[str, Any] = {}
        for asset, cells in sorted(self.totals.items()):
            recent = sorted(cells)[-days:]
            last = [{"day": d} | cells[d] for d in recent]
            fund_days = [
                max(e["days"]) for e in self.funds.values() if e["asset"] == asset and e["days"]
            ]
            latest = max(fund_days) if fund_days else ""
            funds = [
                {"ticker": t, "issuer": e["issuer"]} | e["days"][latest]
                for t, e in sorted(self.funds.items())
                if e["asset"] == asset and latest in e["days"]
            ]
            aum = [f["aum_usd"] for f in funds if "aum_usd" in f]
            assets[asset] = {
                "last": last,
                "funds_day": latest,
                "funds": funds,
                "aum_usd": sum(aum) if aum and len(aum) == len(funds) else None,
                "check": self.check(asset, latest) if latest else {},
            }
        return {"at": at, "source": SOURCE, "units": UNITS, "bias": BIAS, "assets": assets}

    def dump(self) -> dict[str, Any]:
        return {"source": SOURCE, "units": UNITS, "totals": self.totals, "funds": self.funds}


def load(path: Path) -> History:
    try:
        return History(json.loads(path.read_text()))
    except (OSError, ValueError):
        return History()


def save(path: Path, body: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    spare = path.with_suffix(".tmp")
    spare.write_text(json.dumps(body))
    os.replace(spare, path)
