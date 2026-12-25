"""The last universe scan per venue, from the file the node's scanner writes."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from .data import ROOT

#: Two missed hourly scans: older than this, a scan is shown as stale.
STALE = 3 * 3600.0


def pattern() -> Path:
    raw = os.environ.get("TILL_UNIVERSE_SNAPSHOT") or ".data/live/universe-{venue}.json"
    found = Path(raw.replace("{venue}", "*")).expanduser()
    return found if found.is_absolute() else ROOT / found


def scans(now: float | None = None) -> list[dict[str, Any]]:
    """Every venue's last scan, with its age in seconds and whether it is stale."""
    now = time.time() if now is None else now
    where = pattern()
    out = []
    for path in sorted(where.parent.glob(where.name)):
        try:
            body = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        age = now - float(body.get("at") or 0.0)
        out.append(body | {"age_s": round(age, 1), "stale": age > STALE})
    return out
