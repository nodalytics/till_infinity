"""A per-rule size multiplier from the instrument's volatility, trend and regime states.

`score = vol * w_vol + trend * w_trend + regime * w_regime`, each state read as -1, 0 or
+1, and `size = 1 + k * score` clipped to [0.5, 1.0]: it only ever shrinks a trade.
Set by `TRADING_STATE_WEIGHTS_FOR_<RULE>=vol=0.5,trend=0,regime=0,k=0.5`; unset is 1x.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .volstate import read, relative

FLOOR, CAP = 0.5, 1.0
VOL = {"calm": -1.0, "medium": 0.0, "high": 1.0}
TREND = {"against": -1.0, "none": 0.0, "with": 1.0}
REGIME = {"reverting": -1.0, "walk": 0.0, "trending": 1.0}


@dataclass(frozen=True, slots=True)
class Weights:
    # Static configuration; a rolling refit is being measured separately and will set these.
    vol: float = 0.0
    trend: float = 0.0
    regime: float = 0.0
    k: float = 0.0


def weights_for(rule: str, environ: Mapping[str, str] | None = None) -> Weights | None:
    """`rule`'s weights, or None when unset. A misspelt name or a missing `k` raises."""
    setting = f"TRADING_STATE_WEIGHTS_FOR_{rule.upper()}"
    raw = (os.environ if environ is None else environ).get(setting, "").strip()
    if not raw:
        return None
    pairs = {}
    for part in filter(None, (p.strip() for p in raw.split(","))):
        name, _, value = part.partition("=")
        pairs[name.strip().lower()] = float(value)
    if unknown := set(pairs) - set(Weights.__dataclass_fields__):
        raise ValueError(f"{setting} names {sorted(unknown)}; the names are vol,trend,regime,k")
    if "k" not in pairs:
        raise ValueError(f"{setting} has no k, so its weights would size nothing")
    return Weights(**pairs)


def score(weights: Weights, entry: Mapping[str, Any], side: int) -> float:
    """The weighted sum for an order on `side`; a label not yet known contributes 0."""
    return (
        weights.vol * VOL.get(entry.get("state") or "", 0.0)
        + weights.trend * TREND.get(relative(entry.get("trend"), side) or "", 0.0)
        + weights.regime * REGIME.get(entry.get("regime") or "", 0.0)
    )


def multiplier(weights: Weights | None, entry: Mapping[str, Any], side: int) -> float:
    if weights is None:
        return 1.0
    return min(CAP, max(FLOOR, 1.0 + weights.k * score(weights, entry, side)))


def size_factor(cache: Any, instrument_id: object, side: int, rule: str) -> float:
    """The multiplier on `rule`'s quantity for this entry: 1.0 when it sets no weights."""
    weights = weights_for(rule)
    return 1.0 if weights is None else multiplier(weights, read(cache, instrument_id), side)


__all__ = ["CAP", "FLOOR", "Weights", "multiplier", "score", "size_factor", "weights_for"]
