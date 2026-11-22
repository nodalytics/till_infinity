"""Outcomes for positions that closed while the desk was not running.

The desk writes a `decision` when it opens a position and an `outcome` when it
closes one, and every report joins the two. A position that closes while the
desk is down gets no outcome, so it forms no trade and is invisible to every
number a report shows - and the loss is not random: it selects for trades held
across a deploy.

This is the pure core of the repair: decisions, outcomes already written and
what the broker says closed go in; the outcomes never written come out. It
holds no bus, venue or clock, so the call site stays a thin seam.

**`seconds` is an approximation.** It is decision-to-close, because a recovered
outcome has no fill time to start from; the watched path measures fill-to-close.
The two differ by however long the entry took to fill.

**Times are float seconds since the epoch**, like `Entry.time`. The deal rows
carry that already (the bridge's `/history/deals` is read in integer seconds),
and the venue side drops a row it cannot date rather than invent a zero.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .models import Entry, Kind

#: The actor `strategies.config.WRITER` names. Repeated rather than imported
#: because the journal package must not depend on the strategies above it.
WRITER = "trading"


@dataclass(frozen=True, slots=True)
class Closed:
    """One position the broker reports closed."""

    position_id: str
    closed_at: float
    profit: float
    volume: float


def oldest_unrecorded(decisions: Sequence[Entry], outcomes: Sequence[Entry]) -> float | None:
    """When the oldest decision with no outcome was made: where the deal window starts.

    A fixed window is wrong both ways - a position can straddle a weekend, and
    a long one reads a month of deals to recover nothing.
    """
    done = {o.parent for o in outcomes if o.kind is Kind.OUTCOME and o.parent}
    pending = [
        d.time
        for d in decisions
        if d.kind is Kind.DECISION and d.context.get("position_id") and d.id not in done
    ]
    return min(pending) if pending else None


def missing_outcomes(
    decisions: Sequence[Entry],
    outcomes: Sequence[Entry],
    closed: Sequence[Closed],
) -> tuple[Entry, ...]:
    """The outcome entries that were never written for positions that closed.

    **Idempotent by construction**: a decision that already has an outcome - by
    `parent`, including one this function returned on an earlier run - gets no
    second one, because two restarts in a day must not double-count a trade.

    Matched on `context["position_id"]`, never an order id: order ids namespace
    on the last hyphen and distinct strategies have collided on them.

    **The outcome stands alone**: it repeats the identity `exits._concluded`
    writes, because `journal.ledger.outcomes` never looks up a parent. It does
    not repeat `risk_money`, which `report.trades` takes from the decision.
    """
    done = {o.parent for o in outcomes if o.kind is Kind.OUTCOME and o.parent}
    by_position: dict[str, Entry] = {}
    for decision in decisions:
        if decision.kind is not Kind.DECISION:
            continue
        key = str(decision.context.get("position_id", ""))
        if key:
            by_position.setdefault(key, decision)

    written: list[Entry] = []
    for deal in closed:
        decision = by_position.get(str(deal.position_id))
        if decision is None or decision.id in done:
            continue
        done.add(decision.id)
        context = decision.context
        feed = str(context.get("feed", ""))
        risk = float(context.get("risk_money") or 0.0)
        profit = round(float(deal.profit), 2)
        written.append(
            Entry(
                # The position id is in the title because `Entry.id` is a digest
                # of time, actor and title: two positions on one feed closed in
                # the same second would otherwise share an id and the store
                # would keep one of them.
                title=f"{feed} closed {deal.position_id}",
                kind=Kind.OUTCOME,
                actor=WRITER,
                parent=decision.id,
                rationale="closed while the desk was down; recovered from the broker",
                time=deal.closed_at,
                context={
                    "strategy": str(context.get("strategy", "")),
                    "feed": feed,
                    "side": str(context.get("side", "")),
                    "mode": str(context.get("mode", "")),
                    "interval": str(context.get("interval", "")),
                    "level_id": str(context.get("level_id", "")),
                    "level": context.get("level", 0.0),
                    "profit": profit,
                    "seconds": round(max(deal.closed_at - decision.time, 0.0), 3),
                    "exit_source": "venue",
                    "reward_to_risk": round(profit / risk, 4) if risk > 0 else 0.0,
                    "recovered": True,
                    "turn_reason": "not scored: this process did not hold the position",
                },
            )
        )
    return tuple(written)
