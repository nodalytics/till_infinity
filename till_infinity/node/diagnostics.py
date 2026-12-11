"""The broker's record joined to the journal, and the invariants that earned it.

An `Actor`, because no strategy owns it - the one precedent is `basket.py`, and
the reason is the same: its whole subject is *other rules'* trades, so it
cannot be any one rule's.

## Why, and it is one incident

For twenty-one days the desk moved its own stops into profit and took them
there, and nothing said so. `statespace-surprise` closed 99 round trips, 97 on
a stop and 2 on a target; **55 of the 57 profitable trades closed on a stop**
while `manage.advance` moves a stop only when `break_even_at` or `trail_vol` is
set and both were unset. Net -2,552, a realised reward-to-risk of **0.52**
against a bracket intending **2.0**.

**Every internal signal was true and useless.** The journal recorded
`exit_source = venue` ninety times, which is correct - a stop fill *is* a venue
close. The only thing that could tell "took its target" from "was taken by a
stop somebody else moved" was the broker's own deal **reason code**, which
exists nowhere else in this process.

`node/status.py` holds the founding constraint, from three deploys that were
"built, tagged, deployed, health-checked and reported up while running none of
the code they claimed":

> *"a probe that answers from inside the process is worthless - it proves a
> process is alive, which Docker already knew ... because every check read our
> own side of the wire."*

So this reads what we cannot otherwise see. The broker holds the reason codes;
the journal holds `risk_money`, the denominator of R. `position_id` joins them,
and neither alone could have found the defect.

## What it does, and the five things it must never do

One compact line per rule per period - n, mean R, its standard error, a
day-blocked standard error and t, realised reward-to-risk against intended, and
exits split by the broker's reason - plus any invariant violation, by name.

**Never per trade.** The desk already emits about 8,000 warning lines a day,
and that volume is part of why three weeks passed. A diagnostic that logs per
trade makes the problem it was built for worse. One line per rule per period,
and a violation is restated only when it changes.

**Never on the hot path.** ADR 0005, and a measurement: `_recorded()`'s two
sqlite reads were **94.9 ms** on the event loop that also submits orders. The
timer callback does two cheap things - queue one unit of work to the executor
and publish one dict - and the join itself runs on the executor, where Nautilus
puts blocking work.

**Never acts.** It does not refuse, close, size or pause anything.
`strategy-rotation-is-not-timeable` measured every pause rule tried as no
better than random pausing at the same duty cycle, so a diagnostic acting on
recent performance would be the rule this desk has already refuted.

**Never holds the broker's credential.** ADR 0002 forbids an adapter importing
the journal and the same boundary applies in reverse: the venue read lives with
the venue. This asks on `venue.recover` and the execution client answers on
`venue.closed` - the seam outcome recovery established - so the key stays in
the adapter and the record stays here.

**Never raises into a caller.** Nautilus's bus and clock call handlers inline,
so a diagnostic that raised would take a live component with it.
`exits._say_stop_moved` states the precedent: "a diagnostic must not take the
position with it."

## What is deliberately not here

The **book-level** reads - pairwise correlation between rules and
`N_eff = N^2 / sum(rho)` - are an offline question with a different clock. "Is
something moving my stops" has to be answered within the day by the running
desk; "does this leg add to the book's Sharpe" is monthly and belongs where the
compute is. And `N_eff` is **not computable on the current book at all**: a
year of deals holds 4,441 closed positions across twenty magics, but the rules
ran in different periods - the legacy ones weeks 36-44, `statespace-surprise`
only 47-49, `zones` only 47 - so there is no overlap to correlate. This says so
rather than returning a number from two weeks.

It is also **not a health probe**. `node/status.py` is that, and answers a
different question: is this process running the code it claims.

## Choices the design left to the builder

* **The period is an hour** and the **window is seven days**. An hour is slow
  enough to be nowhere near the hot path and fast enough that a violation is
  seen the same day; seven days is the operator's own horizon for acting.
* **There is no persisted watermark.** The window *is* the watermark: it is
  derived from the clock on every look, so it survives a restart by
  construction and assumes nothing about the engine's replay progress.
* **The rollup is a log line and a journal entry.** A line cannot be read
  later, so `Reading` is also written as one `observation` per period - 24 rows
  a day, carrying no `gate`, so `report.declines` never counts them.
"""

from __future__ import annotations

import math
import os
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig

from ..facts.magic import DEFAULT_MAGIC, magic_for, strategy_for
from ..journal import DEFAULT_DB, Entry, Kind
from ..journal import read as read_entries
from ..journal.actor import publish as publish_entry
from ..strategies_old import report
from ..strategies_old.config import WRITER, Settings
from ..utils import topics

#: Seconds in a day, and the block the day-blocked error blocks on.
DAY = 86_400.0

#: What a rule's trades are filed under when the magic names no rule.
#:
#: **Counted separately, never dropped and never pooled into a rule.** The base
#: magic means "ours, but we cannot say which rule" - what a position opened
#: before per-rule magics carries - and a hashed offset has no inverse at all,
#: which is what two rules that ran for an hour without a slot left behind.
#: Both are attributable to the desk and to no rule, which is one bucket.
UNATTRIBUTED = "unattributed"

#: The reward-to-risk the desk's brackets intend.
#:
#: **Stated, not derived.** A decision records `risk_price` and no target, so
#: the intention is not in the journal, and `Settings.target_r` is a floor that
#: is off by default rather than the geometry a rule chose. 2.0 is the figure
#: the incident was measured against - "a realised reward-to-risk of 0.52
#: against a bracket intending 2.0" - and `research/docs/statespace-signals.md`
#: records the rule as a 2R hold. Overridable per deployment.
INTENDED_REWARD_TO_RISK = 2.0

#: How far below the intention counts as **materially** below.
#:
#: Stated once here rather than tuned until it fires, which is the design's
#: instruction. Half: the incident ran at 0.26 of its intention, and a rule
#: paying under half the reward it was sized for is not a rule having a bad
#: fortnight - its geometry is not the one that was measured.
SHORTFALL = 0.5

#: Rules whose names start with this consume the statespace fold's output.
#:
#: The same predicate `node/live._statespace` uses to decide whether to build
#: the producer at all. Repeated rather than imported because `strategies` may
#: not import `node` - the dependency runs the other way - and a predicate that
#: disagreed with that one would be the consumer-with-no-producer shape a third
#: time, in the thing built to detect it.
PROPOSAL_CONSUMER = "statespace"

#: Looks before the producer-silence check will fire. A day, at the default
#: period.
#:
#: **Because silence has two causes and only one is a defect.** The fold
#: publishes a reading per folded bar, so nothing arriving means either that
#: the producer does not exist - the defect - or that no bar closed, which is
#: every weekend. The count is cumulative from start-up rather than per
#: window, so a desk that has ever heard the fold never trips this again; the
#: patience covers the remaining case, a deploy into a closed market, and the
#: violation says so in its own words because no signal in this process can
#: separate the two.
PATIENCE = 24

#: The name this writes its rollup under. **Not `WRITER`**, which is
#: `trading`: `report.trades` reads outcomes for that actor, so a rollup filed
#: there would be a row every report had to learn to skip.
ACTOR = "diagnostics"

#: Why `N_eff` is not a number. Carried as text so a reader cannot mistake a
#: refusal for a reading.
N_EFF = (
    "not computable: the rules ran in different periods, so the overlapping "
    "weeks a pairwise correlation needs do not exist on this book"
)

# ──── the invariants, by name. Each one is a defect that has happened here ────

#: A position must not close in profit by its stop while no trail is
#: configured. 55 of 57 winners, 21 days, -2,552.
STOP_IN_PROFIT = "stop_in_profit"
#: Realised reward-to-risk must not sit materially below intended. 0.52 / 2.0.
PAYOFF_BELOW_INTENDED = "payoff_below_intended"
#: A rule must not trade without a magic slot. Two rules ran an hour; their
#: trades are unattributable for good.
NO_MAGIC_SLOT = "rule_without_a_magic_slot"
#: A registered rule must not receive nothing. The consumer-with-no-producer
#: shape has hidden one topic four times.
RECEIVES_NOTHING = "rule_receives_nothing"
#: A decision must acquire an outcome. 9 of 9 on 2026-11-22; 839 of 1,486
#: historically.
NO_OUTCOME = "decision_without_an_outcome"


# ------------------------------------------------------------------ arithmetic


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _figure(value: float, places: int = 3) -> str:
    """A number, or the word for not having one.

    `nan` is printed as `unknown` rather than as `nan` or as `0`. A zero
    standard error reads as a measured certainty, which is the opposite of
    what one observation means.
    """
    return "unknown" if math.isnan(value) else f"{value:.{places}f}"


def standard_error(values: Sequence[float]) -> float:
    """The standard error of the mean, or `nan` under two observations.

    **Not zero.** One trade has an unknown error, and the house rule is that
    no number is reported without its sample and its error - a zero there
    would be the number reported as a verdict.
    """
    rows = [float(value) for value in values]
    if len(rows) < 2:
        return float("nan")
    return statistics.stdev(rows) / math.sqrt(len(rows))


def day_blocked(values: Sequence[float], times: Sequence[float]) -> tuple[float, float, int]:
    """`(mean of the daily means, its standard error, how many days)`.

    **The day is the block because trades inside one day are not independent
    draws.** The incident's -0.129R was reported with a naive t of -1.79 and a
    day-blocked -1.33, and the gap between those two is the whole reason the
    blocked figure is carried beside the naive one rather than instead of it.

    Equal weight per day, not per trade: a day that happened to fire twelve
    times is one day's worth of evidence about the rule, and weighting by count
    is how a single busy session comes to carry a verdict.
    """
    buckets: dict[int, list[float]] = defaultdict(list)
    for value, when in zip(values, times, strict=False):
        buckets[int(float(when) // DAY)].append(float(value))
    if not buckets:
        return float("nan"), float("nan"), 0
    means = [statistics.fmean(day) for day in buckets.values()]
    return statistics.fmean(means), standard_error(means), len(means)


def payoff_ratio(values: Sequence[float]) -> float:
    """Realised reward-to-risk: the winners' mean R over the losers'.

    `nan` when either side is empty. A book with no loser has no ratio - it has
    too little to say - and inventing one by dividing by a zero loss is how a
    sample of four wins reads as an infinite edge.
    """
    wins = [float(v) for v in values if float(v) > 0]
    losses = [-float(v) for v in values if float(v) < 0]
    if not wins or not losses:
        return float("nan")
    return statistics.fmean(wins) / statistics.fmean(losses)


# ----------------------------------------------------------------- the records


@dataclass(frozen=True, slots=True)
class Closed:
    """One position the broker reports closed, and **why** it closed.

    The payload `utils.topics.CLOSED_DEALS` declares, parsed. `reason` is the
    deal's `ENUM_DEAL_REASON` as a word; `magic` is what the position was
    stamped with, which is the only thing that names the rule that opened it.
    """

    position_id: str
    closed_at: float
    #: The broker's own figure, **carried and not read here**. R is the
    #: journal's `profit` over its `risk_money`, because that is the pair
    #: `report.trades` already reconciles and the broker knows nothing of our
    #: sizing; mixing a broker profit into that denominator would put two
    #: populations in one column. It travels because the payload declares it
    #: and outcome recovery writes it.
    profit: float
    reason: str = ""
    magic: int = 0

    @classmethod
    def from_row(cls, row: Any) -> Closed | None:
        """One row, or `None` where it cannot be read.

        `None` and not a default: a row with no position id joins to nothing
        and a row with no time cannot be windowed, and either one counted at
        zero would be a trade this service invented.
        """
        if not isinstance(row, Mapping):
            return None
        position = str(row.get("position_id") or "")
        when = _number(row.get("closed_at"))
        if not position or when <= 0:
            return None
        return cls(
            position_id=position,
            closed_at=when,
            profit=_number(row.get("profit")),
            reason=str(row.get("reason") or ""),
            magic=int(_number(row.get("magic"))),
        )


@dataclass(frozen=True, slots=True)
class Line:
    """What one rule did over the window. One of these is one log line."""

    rule: str
    n: int
    mean_r: float
    se: float
    day_mean_r: float
    day_se: float
    days: int
    payoff: float
    intended: float
    by_reason: dict[str, int] = field(default_factory=dict)

    @property
    def day_t(self) -> float:
        """The day-blocked t, or `nan` while one day cannot give an error."""
        if math.isnan(self.day_se) or self.day_se <= 0:
            return float("nan")
        return self.day_mean_r / self.day_se

    def __str__(self) -> str:
        exits = " ".join(f"{name}={count}" for name, count in sorted(self.by_reason.items()))
        return (
            f"{self.rule} n={self.n} meanR={self.mean_r:+.3f} se={_figure(self.se)} "
            f"dayse={_figure(self.day_se)} dayt={_figure(self.day_t, 2)} days={self.days} "
            f"payoff={_figure(self.payoff, 2)}/{self.intended:.2f} exits {exits or 'none'}"
        )


@dataclass(frozen=True, slots=True)
class Violation:
    """One named invariant, broken, with what broke it."""

    name: str
    detail: str

    def __str__(self) -> str:
        return f"INVARIANT {self.name}: {self.detail}"


@dataclass(frozen=True, slots=True)
class Reading:
    """One period's reading. Everything a line says, as data.

    State and not only a log line, for the reason `basket.unpriced` is a field:
    `Logger.warning` is read-only, so a log line cannot be asserted on.
    """

    lines: tuple[Line, ...] = ()
    violations: tuple[Violation, ...] = ()
    #: Invariants that **could not run** this period, by name. A silent
    #: invariant is worse than one that reports it could not run.
    silent: tuple[str, ...] = ()
    #: Broker closes joined to a scored trade, and those not joined. The join
    #: loses trades selectively - 839 of 1,486 closed trades carried a zeroed
    #: `risk_money` and were invisible to every report - so the share lost is
    #: reported rather than quietly averaged over.
    joined: int = 0
    unjoined: int = 0
    #: Of the unjoined, those with no decision on record at all: closed before
    #: the window, or opened by something that wrote none. Not a fault.
    unknown: int = 0
    n_eff: str = N_EFF
    window_days: float = 7.0

    @property
    def anything(self) -> bool:
        return bool(self.lines or self.violations or self.silent)

    def __str__(self) -> str:
        closed = self.joined + self.unjoined
        share = f"{self.joined / closed:.0%}" if closed else "n/a"
        silent = ", ".join(self.silent) or "none"
        return (
            f"diagnostics over {self.window_days:.0f}d: {len(self.lines)} rule(s), "
            f"{closed} closed at the broker, {self.joined} joined ({share}), "
            f"{self.unjoined} unjoined of which {self.unknown} never decided here; "
            f"could not run: {silent}; N_eff {self.n_eff}"
        )


# ------------------------------------------------------- the invariant checks
#
# One function per invariant, each returning `(violations, could-not-run)`.
# Uniform on purpose: `judge` then composes them rather than branching through
# them, and an invariant that cannot run says so in the same breath as one that
# passes - a silent invariant is worse than one that reports it could not run.

Checked = tuple[tuple["Violation", ...], tuple[str, ...]]


def _check_slots(rules: Sequence[str], base: int) -> Checked:
    """A rule must not trade without a magic slot.

    The one defect here that cannot be repaired after the fact: a rule with no
    entry in `MAGIC_ORDER` stamps a hashed offset, the hash has no inverse, and
    every position it opened reads as unattributed for ever. Two rules ran an
    hour each that way.
    """
    missing = sorted(
        name for name in rules if name and strategy_for(base, magic_for(base, name)) != name
    )
    if not missing:
        return (), ()
    return (
        Violation(
            NO_MAGIC_SLOT,
            f"{len(missing)} configured rule(s) stamp a magic with no inverse "
            f"({', '.join(missing)}): every position they open reads as unattributed "
            f"on close and cannot be scored, ever. Append the name to "
            f"facts.magic.MAGIC_ORDER before the rule trades.",
        ),
    ), ()


def _check_producer(rules: Sequence[str], heard: int | None, *, patient: bool = True) -> Checked:
    """A registered rule must not receive nothing.

    **Counted on the fold's reading topic, not on its proposals.** A proposal
    is conditional - `cycle-turn` "fires on 1.5% of calls" - so zero proposals
    is the ordinary state of a healthy desk and a check on them would fire
    nearly every period. `statespace.dispersion` carries a reading for **every
    folded bar**, so its silence is a statement about the producer rather than
    about the market's behaviour.

    `heard` is `None` where nothing counted, which is not zero: the check is
    then marked as unable to run rather than passed or failed. `patient` is
    false while too little time has passed for silence to mean anything - see
    `PATIENCE`.
    """
    consumers = tuple(name for name in rules if name.startswith(PROPOSAL_CONSUMER))
    if not consumers:
        return (), ()
    if heard is None:
        return (), (RECEIVES_NOTHING,)
    if heard > 0 or not patient:
        return (), ()
    return (
        Violation(
            RECEIVES_NOTHING,
            f"{len(consumers)} configured rule(s) consume the statespace fold "
            f"({', '.join(consumers)}) and nothing has arrived on {topics.DISPERSION} "
            f"since this started. A consumer with no producer leaves both halves "
            f"looking healthy; it has hidden this one topic four times. A market that "
            f"has been closed the whole time reads identically, so check the clock "
            f"before the configuration.",
        ),
    ), ()


def _check_stops(members: Mapping[str, list[tuple[Closed, float]]], trailing: bool) -> Checked:
    """A position must not close in profit by its stop with no trail configured.

    The incident, by its symptom. With `break_even_at` and `trail_vol` both
    unset `manage.advance` moves nothing, so the only legitimate profitable
    exits are the target and a close the desk sent - and the broker's reason
    code is the only thing that can tell those from a stop somebody else moved.

    Silent where a trail is configured, which is the guard
    `exits._say_stop_moved` applies for the same reason.
    """
    if trailing:
        return (), (STOP_IN_PROFIT,)
    moved = sorted(
        row.position_id
        for found in members.values()
        for row, value in found
        if row.reason == "SL" and value > 0
    )
    if not moved:
        return (), ()
    return (
        Violation(
            STOP_IN_PROFIT,
            f"{len(moved)} position(s) closed in profit on the broker's stop with no "
            f"break-even or trail configured: {_some(moved)}. Nothing in this process "
            f"moves a stop with both unset, so something outside it did - the suspect "
            f"is the bridge's own server-side trailing-stop handler.",
        ),
    ), ()


def _check_payoff(lines: Sequence[Line], intended: float, enough: int) -> Checked:
    """Realised reward-to-risk must not sit materially below intended.

    **Per rule, not pooled.** The incident was one rule running at 0.52 against
    2.0 while the book around it was something else, and a pooled ratio would
    have averaged it away. Under `report.ENOUGH` a ratio misleads more than it
    informs, so a rule with too few closes is not judged - and if no rule could
    be judged, the invariant says it could not run.
    """
    found: list[Violation] = []
    judged = 0
    for line in lines:
        if line.n < enough or math.isnan(line.payoff):
            continue
        judged += 1
        if line.payoff < SHORTFALL * intended:
            found.append(
                Violation(
                    PAYOFF_BELOW_INTENDED,
                    f"{line.rule}: realised reward-to-risk {line.payoff:.2f} against an "
                    f"intended {intended:.2f}, n={line.n}, meanR {line.mean_r:+.3f} "
                    f"se {_figure(line.se)}, day-blocked t {_figure(line.day_t, 2)} over "
                    f"{line.days} day(s).",
                )
            )
    return tuple(found), () if judged else (PAYOFF_BELOW_INTENDED,)


def _check_outcomes(orphans: Sequence[str]) -> Checked:
    """A decision must acquire an outcome.

    Only for positions the **broker** says are closed and that this journal
    decided: a decision with no outcome might simply still be open, and a
    decision older than the read window is absent rather than lost. Flagging
    either would make every restart look like a journal fault.
    """
    if not orphans:
        return (), ()
    return (
        Violation(
            NO_OUTCOME,
            f"{len(orphans)} position(s) the broker closed have a decision here and no "
            f"scored outcome: {_some(sorted(orphans))}. Either no outcome was written - "
            f"nine of nine on 2026-11-22, when the desk was not running at the close - "
            f"or its risk_money zeroed across a restart, which hid 839 of 1,486 closed "
            f"trades from every report.",
        ),
    ), ()


def _some(names: Sequence[str], most: int = 10) -> str:
    """The first few names, said as the first few. A violation line names what
    broke it without becoming the per-trade log this must never be."""
    return ", ".join(names[:most]) + (" ..." if len(names) > most else "")


# -------------------------------------------------------------------- the join


@dataclass(frozen=True, slots=True)
class Joined:
    """The two records, joined on `position_id`, and what the join lost."""

    #: rule -> [(the broker's close, the trade's R)]
    members: dict[str, list[tuple[Closed, float]]] = field(default_factory=dict)
    joined: int = 0
    unjoined: int = 0
    unknown: int = 0
    #: Closed at the broker, decided here, and never scored.
    orphans: tuple[str, ...] = ()


def join(
    closed: Sequence[Closed],
    trades: Sequence[report.Trade],
    opened: Mapping[str, float],
    *,
    since: float,
    base: int = DEFAULT_MAGIC,
) -> Joined:
    """Join the broker's closes to the journal's scored trades.

    **The join loses trades, selectively**, and the loss is counted rather than
    averaged over: `risk_money` zeroing across restarts made 839 of 1,486
    closed trades - 56% of the record - invisible to every report, and on
    2026-11-22 nine positions opened with no outcome written at all.

    A row with no decision on record is `unknown` and **not** a fault: its
    decision may be older than the window read.
    """
    scored = {trade.position_id: trade for trade in trades if trade.position_id}
    members: dict[str, list[tuple[Closed, float]]] = defaultdict(list)
    found = unjoined = unknown = 0
    orphans: list[str] = []
    for row in closed:
        if row.closed_at < since:
            continue
        trade = scored.get(row.position_id)
        if trade is None:
            unjoined += 1
            if row.position_id in opened:
                orphans.append(row.position_id)
            else:
                unknown += 1
            continue
        found += 1
        members[strategy_for(base, row.magic) or UNATTRIBUTED].append((row, trade.r))
    return Joined(dict(members), found, unjoined, unknown, tuple(orphans))


def lines_for(
    members: Mapping[str, list[tuple[Closed, float]]], intended: float
) -> tuple[Line, ...]:
    """One `Line` per rule, sorted by name. **No number without its sample.**"""
    found: list[Line] = []
    for rule, rows in sorted(members.items()):
        values = [value for _row, value in rows]
        when = [row.closed_at for row, _value in rows]
        day_mean, day_se, days = day_blocked(values, when)
        found.append(
            Line(
                rule=rule,
                n=len(values),
                mean_r=statistics.fmean(values),
                se=standard_error(values),
                day_mean_r=day_mean,
                day_se=day_se,
                days=days,
                payoff=payoff_ratio(values),
                intended=intended,
                by_reason=dict(
                    sorted(Counter(row.reason or "unknown" for row, _v in rows).items())
                ),
            )
        )
    return tuple(found)


# ------------------------------------------------------------------- the judge


def judge(
    *,
    closed: Sequence[Closed] | None,
    trades: Sequence[report.Trade],
    opened: Mapping[str, float],
    rules: Sequence[str],
    trailing: bool,
    now: float,
    intended: float = INTENDED_REWARD_TO_RISK,
    base: int = DEFAULT_MAGIC,
    window: float = 7 * DAY,
    heard: int | None = None,
    patient: bool = True,
    enough: int = report.ENOUGH,
) -> Reading:
    """Join the two records and assert the invariants. **Decides nothing else.**

    Takes the data rather than reading it, which is the shape `basket.judge`
    uses and for the same reason: it makes the whole reading testable without a
    kernel, a bus or a journal, and leaves the fetching to two lines.

    `closed` is the venue's answer. **`None` means it never answered**, which is
    not the same as an empty list: three of the five invariants need the broker,
    and with no answer they are named as unable to run rather than passing
    quietly. An empty list means the broker closed nothing, which they pass.

    `opened` maps a position id to the time its decision was written, for every
    decision in the window. `heard` is how many fold readings arrived, or
    `None` where nothing counted them.
    """
    checked: list[Checked] = [
        _check_slots(rules, base),
        _check_producer(rules, heard, patient=patient),
    ]
    if closed is None:
        # **The founding constraint, stated as an outcome.** Every check that
        # needs the broker's own word is named rather than skipped: a probe
        # that answers from inside the process is worthless, and one that
        # reported a pass on an answer it never got would be worse.
        checked.append(((), (STOP_IN_PROFIT, PAYOFF_BELOW_INTENDED, NO_OUTCOME)))
        return Reading(
            violations=tuple(v for found, _ in checked for v in found),
            silent=tuple(name for _, quiet in checked for name in quiet),
            window_days=window / DAY,
        )

    found = join(closed, trades, opened, since=now - window, base=base)
    lines = lines_for(found.members, intended)
    checked += [
        _check_stops(found.members, trailing),
        _check_payoff(lines, intended, enough),
        _check_outcomes(found.orphans),
    ]
    return Reading(
        lines=lines,
        violations=tuple(v for violations, _ in checked for v in violations),
        silent=tuple(name for _, quiet in checked for name in quiet),
        joined=found.joined,
        unjoined=found.unjoined,
        unknown=found.unknown,
        window_days=window / DAY,
    )


# -------------------------------------------------------------------- the actor


class DiagnosticsConfig(ActorConfig, frozen=True):
    """How often to look, how far back, and what the brackets intend."""

    #: Seconds between looks. An hour: nowhere near the hot path, and a
    #: violation is seen the same day.
    every_seconds: int = 3_600
    #: How far back each reading reads. Seven days is the operator's own
    #: horizon for acting, and it is also the watermark - derived from the
    #: clock, so nothing has to survive a restart.
    window_days: float = 7.0
    #: How many journal rows of each kind to read. Bounded because the live
    #: journal is 3.87GB and a reading is not worth a long scan.
    entries: int = 5_000
    intended_reward_to_risk: float = INTENDED_REWARD_TO_RISK
    #: The journal to read. Empty takes `JOURNAL_DB`, then the default.
    path: str = ""
    #: Write the rollup to the journal as well as to the log. A line cannot be
    #: read later.
    journal: bool = True


class Diagnostics(Actor):
    """The desk judged on the broker, once a period. Reports, never acts."""

    def __init__(self, config: DiagnosticsConfig) -> None:
        super().__init__(config)
        self._cfg = config
        #: Read once, like `basket.BasketExit` reads its envelope: the rule
        #: list, the magic base and whether a trail is configured are all
        #: deployment facts, and a diagnostic re-reading the environment per
        #: period would report on a configuration the desk is not running.
        self.settings = Settings.from_env()
        #: The venue's last answer, or `None` while it has never answered.
        #: **The distinction is load-bearing**: an empty tuple is "the broker
        #: closed nothing" and `None` is "we could not ask", and a reader that
        #: scored the second as the first would call silence a clean book.
        self.deals: tuple[Closed, ...] | None = None
        self.answers = 0
        #: Proposals seen. One integer, incremented by a handler that does
        #: Fold readings seen. One integer, incremented by a handler that does
        #: nothing else - see `on_reading`.
        self.heard = 0
        self.looks = 0
        self.readings = 0
        #: Invariant name to the detail last said about it, so a violation that
        #: has not changed is not restated. The anti-goal is adding to the
        #: noise, and an invariant repeating itself hourly is that anti-goal
        #: wearing the invariant's hat.
        self._said: dict[str, str] = {}

    @property
    def window(self) -> float:
        """The lookback, in seconds. Also the watermark - see the config."""
        return float(self._cfg.window_days) * DAY

    # ──── the clock and the bus ────

    def on_start(self) -> None:
        topics.subscribe(self, topics.CLOSED_DEALS, self.on_closed)
        topics.subscribe(self, topics.DISPERSION, self.on_reading)
        self.clock.set_timer(
            name="diagnostics",
            interval=timedelta(seconds=int(self._cfg.every_seconds)),
            callback=self._tick,
        )
        # **Asked at start, so the first look has an answer to read.** Nautilus
        # connects its execution clients before it starts actors, which is why
        # the heartbeat's one-shot `venue.trading` publish arrived before
        # anything had subscribed - here the ordering works in our favour: the
        # answerer is already up.
        #
        # Guarded on its own, because it is the one line here that is a
        # convenience: the timer would ask an hour later anyway, and a node
        # that refused to start over a diagnostic's first message would be a
        # far worse trade than a reading arriving late.
        try:
            self.ask(self.clock.timestamp())
        except Exception as exc:
            self.log.debug(f"could not ask the venue on start: {exc}")
        self.log.info(
            f"judging the desk on the broker every {self._cfg.every_seconds}s "
            f"over {self._cfg.window_days:.0f}d"
        )

    def _tick(self, event: object = None) -> None:  # noqa: ARG002
        """The timer's callback. `event` is the timer's and unused."""
        self.look(self.clock.timestamp())

    def look(self, now: float) -> None:
        """One period. **Two cheap things and nothing else.**

        Queue the join to the executor, and put one dict on the bus. ADR 0005
        is the rule this keeps: `_recorded()`'s two sqlite reads were measured
        at 94.9 ms on the event loop that also submits orders, and this runs on
        that same loop.

        Failures are swallowed for the reason `exits._say_stop_moved` gives:
        the clock calls this inline on a component that is also trading.
        """
        try:
            self.looks += 1
            self.queue_for_executor(self.rollup, (now,))
            self.ask(now)
        except Exception as exc:
            self.log.debug(f"the diagnostics look failed: {exc}")

    def ask(self, now: float) -> None:
        """Ask the venue what closed since the window opened.

        **Over the bus, because the credential is not ours.** The execution
        client holds the bridge and answers on `venue.closed`; this holds the
        journal's record and knows nothing about deal rows. ADR 0002 draws that
        boundary for the adapter and it applies in reverse.
        """
        topics.publish(self, topics.RECOVER_REQUEST, {"since": now - self.window})

    def on_closed(self, payload: Any) -> None:
        """Take the venue's answer. **The body is a parse and a store.**

        Nautilus's bus calls handlers inline, so this runs on the answerer's
        stack. Nothing is joined here and nothing is logged here.
        """
        try:
            rows = (payload or {}).get("closed")
            if not isinstance(rows, list):
                return
            found = tuple(row for row in (Closed.from_row(raw) for raw in rows) if row is not None)
        except Exception as exc:
            self.log.debug(f"could not read the venue's closed deals: {exc}")
            return
        self.deals = found
        self.answers += 1

    def on_reading(self, payload: object = None) -> None:  # noqa: ARG002
        """One increment, and that is the whole handler.

        **This is the only thing here that touches a live topic**, and it is
        deliberately the cheapest possible body: it does not read the payload,
        store it or log it. `statespace.dispersion` carries one reading per feed
        per bar close - tens an hour, not per tick - and nothing on the order
        path publishes it.

        It exists because the alternative cannot be checked from here. A
        registered rule receiving nothing is the consumer-with-no-producer
        shape, which has hidden this exact topic four times with both halves
        looking healthy, and an `Actor` cannot see which actors a `Trader`
        registered. It can count what arrives.
        """
        self.heard += 1

    # ──── the reading ────

    def rollup(self, now: float) -> Reading | None:
        """One reading, **on the executor**. Never raises.

        In live the kernel registers a `ThreadPoolExecutor` and this leaves the
        event loop; in a backtest `queue_for_executor` runs it inline, which is
        the right behaviour - a measurement should not depend on when a flush
        landed. Same mechanism, same argument, as `JournalActor._write`.
        """
        try:
            reading = self.read(now)
        except Exception as exc:
            self.log.debug(f"the diagnostics read failed: {exc}")
            return None
        try:
            self.readings += 1
            self.say(reading)
            self.record(reading)
        except Exception as exc:
            self.log.debug(f"the diagnostics reading could not be said: {exc}")
        return reading

    def read(self, now: float) -> Reading:
        """Read the journal, join the broker's answer to it, and judge.

        **`report.trades` is the join and is not reimplemented here.** It pairs
        an outcome to its decision, applies the `risk_money` fallback that 839
        of 1,486 closed trades once needed, and is the one place that knows
        which of the two records wins on a field.

        The decisions are read again for `position_id` alone, because a
        decision whose outcome was never written forms no trade and is exactly
        the row the fifth invariant is about. **`kind` and `since`, never
        `actor`**: with an actor in the predicate sqlite picks `entries_actor`
        and tests `kind` per row, measured at 28.7 seconds on the live journal.
        """
        path = self._cfg.path or os.environ.get("JOURNAL_DB") or DEFAULT_DB
        found = report.trades(path, limit=int(self._cfg.entries))
        opened = {
            str(entry.context.get("position_id", "")): entry.time
            for entry in read_entries(
                path,
                kind=Kind.DECISION,
                hours=float(self._cfg.window_days) * 24.0,
                limit=int(self._cfg.entries),
            )
            if entry.actor == WRITER and entry.context.get("position_id")
        }
        return judge(
            closed=self.deals,
            trades=found,
            opened=opened,
            rules=tuple(self.settings.strategies),
            trailing=self.trailing,
            now=now,
            intended=float(self._cfg.intended_reward_to_risk),
            base=int(self.settings.magic),
            window=self.window,
            heard=self.heard,
            patient=self.looks >= PATIENCE,
        )

    @property
    def trailing(self) -> bool:
        """Whether anything here is configured to move a stop.

        The desk-level settings `exits._say_stop_moved` guards on. Per-trade
        intents can also carry them and this cannot see one, so a deployment
        with a trail switched on anywhere reports the stop invariant as unable
        to run rather than judging on a partial view.
        """
        return bool(self.settings.break_even_at or self.settings.trail_vol)

    def say(
        self,
        reading: Reading,
        *,
        log: Callable[[str], None] | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> int:
        """Say the reading. **One line per rule, and nothing per trade.**

        Returns how many lines were said, so the volume can be asserted on.
        A violation whose detail has not changed since the last period is not
        restated: the desk already emits about 8,000 warning lines a day and
        that volume is part of why a defect survived three weeks.
        """
        note = log or self.log.info
        loud = warn or log or self.log.warning
        if not reading.anything:
            return 0
        said = 1
        note(str(reading))
        for line in reading.lines:
            note(str(line))
            said += 1
        for violation in reading.violations:
            if self._said.get(violation.name) == violation.detail:
                continue
            self._said[violation.name] = violation.detail
            loud(str(violation))
            said += 1
        # A violation that has cleared stops being remembered, so its return
        # is said again rather than suppressed by a stale detail.
        live = {violation.name for violation in reading.violations}
        for name in [name for name in self._said if name not in live]:
            del self._said[name]
        return said

    def record(self, reading: Reading) -> None:
        """Write the rollup to the journal, so it can be read later.

        One `observation` a period - 24 rows a day - carrying no `gate`, so
        `report.declines` never counts them, and under this actor's own name,
        so `report.trades` never sees them either.

        Failures are swallowed for the reason `exits._decided` gives: a record
        that cannot be written is not a halt.
        """
        if not self._cfg.journal or not reading.anything:
            return
        try:
            publish_entry(
                self,
                Entry(
                    title="diagnostics",
                    kind=Kind.OBSERVATION,
                    actor=ACTOR,
                    rationale=str(reading),
                    context={
                        "lines": [str(line) for line in reading.lines],
                        "violations": {v.name: v.detail for v in reading.violations},
                        "silent": list(reading.silent),
                        "joined": reading.joined,
                        "unjoined": reading.unjoined,
                        "unknown": reading.unknown,
                        "n_eff": reading.n_eff,
                    },
                ),
            )
        except Exception as exc:
            self.log.debug(f"journal refused the diagnostics rollup: {exc}")
