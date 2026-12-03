"""Scoring what the trader actually did, from the journal.

Every trade writes two entries: a `decision` carrying the numbers it was sized
from, and an `outcome` pointing back at it with what happened. Pairing them is
the whole evaluation, and this module does only that - reads the pairs, groups
them, and reports.

**It computes no claim the data cannot carry.** Three disciplines, all of them
taken from how the rest of the project measures itself:

*Report R, not money.* A win of 40 on a trade risking 20 and a win of 40 on one
risking 200 are not the same result, and averaging currency hides it. R is
profit over the risk the trade was sized for, which is the only unit in which
trades of different sizes are comparable.

*Say the count, always, next to the number.* A 70% win rate over ten trades is
a coin that came up heads seven times. `verdict` refuses to characterise a
sample under `ENOUGH`, and the CLI prints that refusal rather than hiding it in
a footnote.

*Compare against the base rate.* A strategy's win rate means nothing without
what the account did overall, so every row carries the pooled figure beside it.
This is the same discipline `structures` applies when it quotes P(up) against
the unconditional rate, for the same reason: a number with nothing to be
compared against reads as a finding when it is a summary.

The declines are counted too, per gate. A gate that never fires is doing
nothing and a gate that fires constantly is mis-set, and neither is visible
without the tally - which is why `Refusal` carries a machine-readable `gate` in
the first place.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..journal import DEFAULT_DB, Entry, Kind, read

#: Closed trades below which no rate is characterised. Not a significance
#: threshold - it is the point below which quoting a percentage misleads more
#: than it informs, and the honest output is the count itself.
ENOUGH = 30


@dataclass(frozen=True, slots=True)
class Trade:
    """One closed trade, rebuilt from its decision and its outcome."""

    strategy: str
    feed: str
    side: str
    mode: str
    profit: float
    risk_money: float
    seconds: float
    reason: str
    exit_source: str
    reward_to_risk: float
    opened: float
    #: What the turn model's exit would have made on this same path, and what
    #: the trade actually made, both in R. Zero-and-zero means there was no
    #: comparison - the head was silent, which is most closes. See
    #: `trading/turning.py`.
    turn_suggested_r: float = 0.0
    turn_took_r: float = 0.0
    turn_scored: bool = False
    #: The broker's position id, carried so a second record can be joined to
    #: this one. **It is the only key that joins the two sides**: the broker
    #: holds the deal reason codes and nothing else does, the journal holds
    #: `risk_money` and the broker knows nothing of our sizing, and
    #: `strategies/diagnostics.py` exists because neither alone could have
    #: found a desk taking its own stops in profit for twenty-one days.
    #:
    #: Never an order id: order ids namespace on the last hyphen and distinct
    #: strategies have collided on them.
    position_id: str = ""

    @property
    def turn_gained(self) -> float:
        """What riding the model's exit instead would have added, in R."""
        return self.turn_suggested_r - self.turn_took_r

    @property
    def r(self) -> float:
        """Profit in units of the risk it was sized for."""
        return self.profit / self.risk_money if self.risk_money > 0 else 0.0

    @property
    def won(self) -> bool:
        return self.profit > 0


@dataclass(slots=True)
class Group:
    """What a set of trades did. Named rather than a tuple, because six
    numbers positionally is how a win rate ends up printed as a mean R."""

    name: str
    trades: list[Trade] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.trades)

    @property
    def wins(self) -> int:
        return sum(1 for trade in self.trades if trade.won)

    @property
    def win_rate(self) -> float:
        return self.wins / self.count if self.count else 0.0

    @property
    def mean_r(self) -> float:
        return statistics.fmean(t.r for t in self.trades) if self.trades else 0.0

    @property
    def total_r(self) -> float:
        return sum(t.r for t in self.trades)

    @property
    def profit(self) -> float:
        return sum(t.profit for t in self.trades)

    @property
    def median_seconds(self) -> float:
        return statistics.median(t.seconds for t in self.trades) if self.trades else 0.0

    @property
    def enough(self) -> bool:
        return self.count >= ENOUGH

    def verdict(self, against: float | None = None) -> str:
        """A sentence, or a refusal to give one.

        The refusal is the point. Everything here is being collected precisely
        because the question cannot be answered yet, and a report that produced
        a confident line anyway would be the thing this project keeps finding
        in its own history.
        """
        if not self.count:
            return "no closed trades"
        if not self.enough:
            return f"{self.count} trades - too few to characterise (need {ENOUGH})"
        edge = ""
        if against is not None:
            edge = f", {self.win_rate - against:+.1%} against the pooled rate"
        return (
            f"{self.count} trades, {self.win_rate:.0%} won{edge}, "
            f"{self.mean_r:+.2f}R mean, {self.total_r:+.1f}R total"
        )


@dataclass(slots=True)
class TurnComparison:
    """What riding the turn model's exit instead would have done, from the journal.

    See `trading-report.md` in research/docs.
    """

    scored: int = 0
    reached: int = 0
    took_r: float = 0.0
    suggested_r: float = 0.0

    @property
    def gained_r(self) -> float:
        """R a trade the model's exit would have added. Negative means worse."""
        if not self.scored:
            return float("nan")
        return (self.suggested_r - self.took_r) / self.scored

    def summary(self) -> str:
        if self.scored < ENOUGH:
            return f"turn exit: {self.scored} scored - too few to read (need {ENOUGH})"
        return (
            f"turn exit: {self.scored} scored, {self.reached / self.scored:.0%} reached, "
            f"{self.gained_r:+.3f}R a trade against what the trades took "
            f"(upper bound)"
        )


def compare_turn_exits(found: Sequence[Trade]) -> TurnComparison:
    """Aggregate the per-close comparison the service wrote."""
    out = TurnComparison()
    for trade in found:
        if not trade.turn_scored:
            continue
        out.scored += 1
        out.took_r += trade.turn_took_r
        out.suggested_r += trade.turn_suggested_r
        out.reached += int(trade.turn_gained > 0 or trade.turn_suggested_r != trade.turn_took_r)
    return out


@dataclass(slots=True)
class Report:
    """Everything the journal can say about the trader so far."""

    overall: Group
    by_strategy: dict[str, Group] = field(default_factory=dict)
    by_feed: dict[str, Group] = field(default_factory=dict)
    #: gate -> how many trades it refused. Strategy-level refusals are not
    #: journalled (there are hundreds a day and they are the filter working),
    #: so this is the account saying no to something a strategy wanted.
    declines: dict[str, int] = field(default_factory=dict)
    #: Resolutions seen for instruments we trade, whether or not we traded them.
    open_trades: int = 0
    #: The turn model's exit against the one each trade actually took, over the
    #: closes where the model had anything to say. **The whole question is
    #: `gained_r`**, and it is `nan` until something has been scored - which it
    #: will be for a while, because the depth head stays silent until it has
    #: settled two hundred turns on a feed.
    turn_exit: TurnComparison | None = None

    @property
    def enough(self) -> bool:
        return self.overall.enough

    def __str__(self) -> str:
        return self.overall.verdict()


def _number(context: dict[str, Any], name: str, default: float = 0.0) -> float:
    value = context.get(name, default)
    return float(value) if isinstance(value, int | float) else default


def _text(context: dict[str, Any], name: str) -> str:
    value = context.get(name)
    return str(value) if value is not None else ""


def trades(path: Path | str = DEFAULT_DB, *, limit: int = 100_000) -> list[Trade]:
    """Every closed trade in the journal, oldest first.

    Built by pairing outcomes to their parents rather than by reading outcomes
    alone, because the outcome carries what happened and the decision carries
    what was intended - the strategy that opened it, and the risk it was sized
    for, which is the denominator of every number worth reporting.
    """
    outcomes = read(path, actor="trading", kind=Kind.OUTCOME, limit=limit)
    if not outcomes:
        return []
    decisions: dict[str, Entry] = {
        entry.id: entry for entry in read(path, actor="trading", kind=Kind.DECISION, limit=limit)
    }

    found: list[Trade] = []
    for outcome in outcomes:
        parent = decisions.get(outcome.parent)
        if parent is None:
            # An outcome whose decision has aged out of the window, or a
            # position adopted on start-up that nothing here decided. Skipped
            # rather than counted with a zero risk, which would land as an
            # infinite R or a silent zero.
            continue
        # **The outcome spreads last, so its blanks would land on top.** A close
        # built from a position this process did not open carries empty strings
        # where the decision carried the truth, and the merge would let them
        # win: 2 of 28 trades in the live journal read `strategy: "unknown"`
        # with a named opening decision sitting right beside them.
        #
        # The `risk_money` fallback below was written for the same cause - "the
        # close record spreads that intent last, so the zero lands on top of the
        # figure the decision recorded" - and the cause was never specific to
        # one field. A value the outcome does not state is not a value it
        # disagrees about. Zero is left to that fallback, because `0.0` is a
        # number an outcome can legitimately mean.
        stated = {key: value for key, value in outcome.context.items() if value not in ("", None)}
        context = {**parent.context, **stated}
        risk = _number(context, "risk_money")
        if risk <= 0:
            # **The one field an outcome can zero over a decision that knew it.**
            # A position this process did not open comes back through
            # `_intent_from`, which has a broker position and no sizing to state,
            # so its `risk_money` is the dataclass default. The close record
            # spreads that intent last, so the zero lands on top of the figure
            # the decision recorded - and the skip below then drops the trade.
            #
            # That is every trade open across a restart, and this desk deploys
            # often: 839 of 1,486 closed trades in the live journal carry a zero
            # here, so **56% of the record was invisible to every report** - not
            # scored badly, absent. Measured 2026-10-04.
            #
            # Falling back to the decision's own figure rather than recomputing
            # one: `risk_price` is a price distance and turning it into money
            # needs the tick value, which is not in either record.
            risk = _number(parent.context, "risk_money")
        if risk <= 0:
            continue
        # Present only when the depth head was warm enough to suggest one, so
        # its absence is the common case rather than a fault.
        scored = "turn_suggested_r" in context and not _text(context, "turn_reason")
        found.append(
            Trade(
                turn_suggested_r=_number(context, "turn_suggested_r"),
                turn_took_r=_number(context, "turn_took_r"),
                turn_scored=scored,
                strategy=_text(context, "strategy") or "unknown",
                feed=_text(context, "feed"),
                side=_text(context, "side"),
                mode=_text(context, "mode") or "paper",
                profit=_number(context, "profit"),
                risk_money=risk,
                seconds=_number(context, "seconds"),
                reason=_text(context, "reason"),
                exit_source=_text(context, "exit_source"),
                reward_to_risk=_number(context, "reward_to_risk"),
                opened=parent.time,
                # From the **parent**, because only the opening decision writes
                # it: `_concluded` repeats the identity fields and not this
                # one. The merge above would carry it anyway, and reading the
                # parent says where it comes from.
                position_id=_text(parent.context, "position_id"),
            )
        )
    found.sort(key=lambda t: t.opened)
    return found


def declines(path: Path | str = DEFAULT_DB, *, limit: int = 100_000) -> dict[str, int]:
    """How many trades each gate refused, by gate name."""
    counted: dict[str, int] = defaultdict(int)
    for entry in read(path, actor="trading", kind=Kind.OBSERVATION, limit=limit):
        gate = _text(entry.context, "gate")
        if gate:
            counted[gate] += 1
    return dict(counted)


def build(
    path: Path | str = DEFAULT_DB,
    *,
    mode: str = "",
    strategy: str = "",
    limit: int = 100_000,
) -> Report:
    """Read the journal and score it.

    `mode` filters to paper or live, and defaults to **both together**, which
    is wrong for judging a strategy and right for seeing everything. The CLI
    defaults to splitting them, because paper fills are simulated and live ones
    are not, and averaging the two produces a number describing neither.
    """
    found = trades(path, limit=limit)
    if mode:
        found = [t for t in found if t.mode == mode]
    if strategy:
        found = [t for t in found if t.strategy == strategy]

    report = Report(overall=Group("overall", found), turn_exit=compare_turn_exits(found))
    for trade in found:
        report.by_strategy.setdefault(trade.strategy, Group(trade.strategy)).trades.append(trade)
        report.by_feed.setdefault(trade.feed, Group(trade.feed)).trades.append(trade)
    report.declines = declines(path, limit=limit)
    return report
