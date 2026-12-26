"""The ETF flows the node's `EtfFlows` actor writes: its summary and its full history."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from .data import ROOT

#: Three missed hourly polls: older than this, the summary is shown as stale.
STALE = 3 * 3600.0


def _path(name: str, default: str) -> Path:
    found = Path(os.environ.get(name) or default).expanduser()
    return found if found.is_absolute() else ROOT / found


def _read(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def summary(now: float | None = None) -> dict[str, Any] | None:
    """The last poll's summary with its age, or None when the actor has never written one."""
    body = _read(_path("TILL_ETF_SNAPSHOT", ".data/live/etf.json"))
    if body is None:
        return None
    age = (time.time() if now is None else now) - float(body.get("at") or 0.0)
    return body | {"age_s": round(age, 1), "stale": age > STALE}


def history(asset: str = "", days: int = 0) -> dict[str, Any] | None:
    """Daily totals per asset and the per-fund days kept, the last `days` of each if set."""
    body = _read(_path("TILL_ETF_HISTORY", ".data/live/etf-history.json"))
    if body is None:
        return None
    totals = {a: t for a, t in (body.get("totals") or {}).items() if not asset or a == asset}
    funds = {
        k: f for k, f in (body.get("funds") or {}).items() if not asset or f.get("asset") == asset
    }
    if days > 0:
        totals = {a: dict(sorted(t.items())[-days:]) for a, t in totals.items()}
        funds = {k: f | {"days": dict(sorted(f["days"].items())[-days:])} for k, f in funds.items()}
    return body | {"totals": totals, "funds": funds}
