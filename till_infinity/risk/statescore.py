"""A per-rule size multiplier from the instrument's market states.

`score` is the weighted sum of each state read as -1, 0 or +1, and `size = 1 + k * score`
clipped to [0.5, 1.0]: it only ever shrinks a trade. Set by
`TRADING_STATE_WEIGHTS_FOR_<RULE>=vol=0.5,session=0.5,k=0.5`; unset is 1x.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .volstate import (
    calendars_for,
    costs_for,
    decision,
    max_cost_share_for,
    read,
    relative,
)

FLOOR, CAP = 0.5, 1.0
VOL = {"calm": -1.0, "medium": 0.0, "high": 1.0}
TREND = {"against": -1.0, "none": 0.0, "with": 1.0}
REGIME = {"reverting": -1.0, "walk": 0.0, "trending": 1.0}
# Only the worse side is scored: a normal session, spread or calendar is the baseline and
# must not buy back a penalty from another state under the 1x cap.
SESSION = {"late": -1.0}
COST = {"wide": -1.0, "normal": 0.0}
CALENDAR = {"near": -1.0, "clear": 0.0}


@dataclass(frozen=True, slots=True)
class Weights:
    # Static configuration; a rolling refit is being measured separately and will set these.
    vol: float = 0.0
    trend: float = 0.0
    regime: float = 0.0
    session: float = 0.0
    cost: float = 0.0
    calendar: float = 0.0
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
        names = ",".join(Weights.__dataclass_fields__)
        raise ValueError(f"{setting} names {sorted(unknown)}; the names are {names}")
    if "k" not in pairs:
        raise ValueError(f"{setting} has no k, so its weights would size nothing")
    return Weights(**pairs)


def score(weights: Weights, entry: Mapping[str, Any], side: int) -> float:
    """The weighted sum for an order on `side`; a label not known or absent contributes 0.

    `entry` is the cache entry with `volstate.decision`'s labels merged in.
    """
    return (
        weights.vol * VOL.get(entry.get("state") or "", 0.0)
        + weights.trend * TREND.get(relative(entry.get("trend"), side) or "", 0.0)
        + weights.regime * REGIME.get(entry.get("regime") or "", 0.0)
        + weights.session * SESSION.get(entry.get("session") or "", 0.0)
        + weights.cost * COST.get(entry.get("cost") or "", 0.0)
        + weights.calendar * CALENDAR.get(entry.get("calendar") or "", 0.0)
    )


def multiplier(weights: Weights | None, entry: Mapping[str, Any], side: int) -> float:
    if weights is None:
        return 1.0
    return min(CAP, max(FLOOR, 1.0 + weights.k * score(weights, entry, side)))


def size_factor(
    cache: Any,
    instrument_id: object,
    side: int,
    rule: str,
    *,
    at_ns: int | None = None,
    stop: float | None = None,
) -> float:
    """The multiplier on `rule`'s quantity for this entry: 1.0 when it sets no weights."""
    weights = weights_for(rule)
    if weights is None:
        return 1.0
    now = decision(cache, instrument_id, at_ns=at_ns, stop=stop)
    return multiplier(weights, {**read(cache, instrument_id), **now}, side)


def reads_quotes(rule: str) -> bool:
    """Whether `rule` reads the cost state, so the state actor must subscribe quotes."""
    weights = weights_for(rule)
    asked = costs_for(rule) is not None or max_cost_share_for(rule) is not None
    return asked or bool(weights and weights.cost)


def reads_calendar(rule: str) -> bool:
    """Whether `rule` reads the calendar state, so the calendar must be published."""
    weights = weights_for(rule)
    return calendars_for(rule) is not None or bool(weights and weights.calendar)


__all__ = [
    "CALENDAR",
    "CAP",
    "COST",
    "FLOOR",
    "SESSION",
    "Weights",
    "multiplier",
    "reads_calendar",
    "reads_quotes",
    "score",
    "size_factor",
    "weights_for",
]
