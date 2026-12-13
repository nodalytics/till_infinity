"""The diagnostics service: the broker's record joined to the desk's own.

Written before the module, against
`quant-research/research/prod/specs/2026-12-03-diagnostics-service-design.md`.
The tests are grouped the way the design is: the arithmetic (no number without
its sample and its errors), the per-rule line (grouped on the broker's magic,
because our own record holds only a Nautilus `strategy_id`), the named
invariants, and the actor's plumbing - off the hot path, acting on nothing,
holding no credential.
"""

from __future__ import annotations

import math

import pytest

from till_infinity.node.api import record
from till_infinity.node.diagnostics import (
    DAY,
    INTENDED_REWARD_TO_RISK,
    SHORTFALL,
    UNATTRIBUTED,
    Closed,
    Diagnostics,
    DiagnosticsConfig,
    Reading,
    day_blocked,
    judge,
    payoff_ratio,
    standard_error,
)
from till_infinity.venues.mt5.magic import strategy_for

NOW = 1_764_000_000.0


def trade(
    position: str,
    r: float,
    *,
    risk: float = 100.0,
    opened: float = NOW - DAY,
    strategy: str = "SurpriseEdge-E270",
    feed: str = "EURUSD.DERIV",
) -> record.Trade:
    """One closed trade as `record.trades` would have read it.

    `position_id` is the only key that joins this to the broker's deal rows,
    and it is why the mirror carries the column: the broker holds the reason
    codes, the entry order's tags hold `risk_money`, and neither alone could
    have found the incident.
    """
    return record.Trade(
        strategy=strategy,
        feed=feed,
        side="LONG",
        profit=r * risk,
        risk_money=risk,
        seconds=60.0,
        opened=opened,
        position_id=position,
    )


def closed(
    position: str,
    *,
    reason: str = "SL",
    magic: int = 777_701 + 1 + 25,
    at: float = NOW - DAY,
    profit: float = -10.0,
) -> Closed:
    # **The venue translates, so the fixture does too.** `closed_positions`
    # puts `rule` on the row before it reaches the bus; a row built here
    # without it would test a payload the adapter never publishes.
    return Closed(
        position_id=position,
        closed_at=at,
        profit=profit,
        reason=reason,
        magic=magic,
        rule=strategy_for(777_701, magic),
    )


# --------------------------------------------------------------- the arithmetic


def test_a_sample_of_one_has_no_standard_error_rather_than_a_zero():
    """Zero would read as a measured certainty. The house rule is that no
    number is reported without its sample and its error, and the error of one
    observation is unknown rather than nothing."""
    assert math.isnan(standard_error([0.5]))
    assert math.isnan(standard_error([]))
    assert standard_error([1.0, -1.0, 1.0, -1.0]) == pytest.approx(0.5773502692, rel=1e-6)


def test_the_day_blocked_error_blocks_on_the_day():
    """`-0.129R` was reported with `t -1.79` naively and `-1.33` day-blocked,
    and the difference is the whole reason the blocked figure is carried: the
    trades inside one day are not independent draws."""
    # Two days, each perfectly internally consistent: the naive error sees
    # eight independent trades, the blocked one sees two days.
    values = [1.0] * 4 + [-1.0] * 4
    times = [NOW - DAY] * 4 + [NOW] * 4
    mean, blocked, days = day_blocked(values, times)
    assert days == 2
    assert mean == pytest.approx(0.0)
    assert blocked > standard_error(values), "the day is the block, so the error grows"


def test_one_day_cannot_be_day_blocked_and_says_so():
    """A single day gives one block, and the standard error of one block is
    not a number. It must read as unknown, not as zero."""
    mean, blocked, days = day_blocked([0.4, 0.2, -0.1], [NOW, NOW + 10, NOW + 20])
    assert days == 1
    assert mean == pytest.approx(0.1666666, rel=1e-4)
    assert math.isnan(blocked)


def test_a_payoff_ratio_needs_both_sides():
    """The realised reward-to-risk is the winners' mean R over the losers',
    so a book with no loser has no ratio - it has too little to say."""
    assert payoff_ratio([1.0, 2.0, -1.0]) == pytest.approx(1.5)
    assert math.isnan(payoff_ratio([1.0, 2.0]))
    assert math.isnan(payoff_ratio([-1.0, -2.0]))


# ------------------------------------------------------------ the per-rule line


def test_a_rule_line_is_grouped_on_the_brokers_magic():
    """Our own record holds `strategy_id`, which is a crc32 tag that names no
    rule, so a per-rule number cannot come from it. The broker's magic does
    name the rule, which is the design's first goal: neither record alone could
    have found the incident."""
    from till_infinity.venues.mt5.magic import DEFAULT_MAGIC, magic_for

    surprise = magic_for(DEFAULT_MAGIC, "statespace-surprise")
    zones = magic_for(DEFAULT_MAGIC, "zones")
    reading = judge(
        closed=[
            closed("1", magic=surprise, profit=-10.0),
            closed("2", magic=surprise, profit=-10.0),
            closed("3", magic=zones, reason="TP", profit=20.0),
        ],
        trades=[trade("1", -0.1), trade("2", -0.1), trade("3", 0.2)],
        opened={"1": NOW - DAY, "2": NOW - DAY, "3": NOW - DAY},
        rules=("statespace-surprise", "zones"),
        trailing=False,
        now=NOW,
    )
    named = {line.rule: line for line in reading.lines}
    assert set(named) == {"statespace-surprise", "zones"}
    assert named["statespace-surprise"].n == 2
    assert named["zones"].n == 1


def test_the_base_magic_is_counted_separately_and_never_pooled():
    """`DEFAULT_MAGIC` means "ours, but we cannot say which rule" - what a
    position opened before per-rule magics carries. The design is explicit
    that those rows are the desk's and not a rule's, and must be counted
    separately rather than dropped or pooled."""
    from till_infinity.venues.mt5.magic import DEFAULT_MAGIC, magic_for

    reading = judge(
        closed=[
            closed("1", magic=DEFAULT_MAGIC),
            closed("2", magic=magic_for(DEFAULT_MAGIC, "zones")),
        ],
        trades=[trade("1", -0.5), trade("2", -0.5)],
        opened={},
        rules=("zones",),
        trailing=False,
        now=NOW,
    )
    named = {line.rule: line.n for line in reading.lines}
    assert named == {UNATTRIBUTED: 1, "zones": 1}


def test_exits_are_split_by_the_brokers_reason():
    """`exit_source = venue` was recorded ninety times and was correct every
    time: a stop fill *is* a venue close. Only the broker's reason code could
    tell "took its target" from "taken by a stop somebody else moved"."""
    reading = judge(
        closed=[
            closed("1", reason="SL"),
            closed("2", reason="SL"),
            closed("3", reason="TP", profit=20.0),
            closed("4", reason="expert"),
        ],
        trades=[trade("1", -1.0), trade("2", -1.0), trade("3", 2.0), trade("4", -0.2)],
        opened={},
        rules=(),
        trailing=False,
        now=NOW,
    )
    assert len(reading.lines) == 1
    assert reading.lines[0].by_reason == {"SL": 2, "TP": 1, "expert": 1}


def test_a_line_names_its_sample_and_both_errors():
    """No number without its sample and SE, and the day-blocked one beside it."""
    reading = judge(
        closed=[closed(str(i), at=NOW - i * DAY) for i in range(6)],
        trades=[trade(str(i), 0.2 if i % 2 else -0.4, opened=NOW - i * DAY) for i in range(6)],
        opened={},
        rules=(),
        trailing=False,
        now=NOW,
    )
    said = str(reading.lines[0])
    assert "n=6" in said
    for part in ("meanR", "se=", "dayse=", "payoff"):
        assert part in said, f"{part} missing from {said!r}"


def test_a_rule_that_traded_nothing_in_the_window_gets_no_line():
    """The anti-goal is adding to the noise: the desk already emits about
    8,000 warning lines a day. A rule with nothing to report says nothing;
    its silence is `rule_receives_nothing`'s business, not a line's."""
    reading = judge(
        closed=[closed("1", at=NOW - 30 * DAY)],
        trades=[trade("1", -1.0, opened=NOW - 30 * DAY)],
        opened={},
        rules=("zones",),
        trailing=False,
        now=NOW,
    )
    assert reading.lines == ()


# --------------------------------------------------------------- the invariants


def test_a_profit_taken_by_a_stop_with_no_trail_configured_fires_by_name():
    """The incident: 55 of 57 profitable `statespace-surprise` trades closed
    on a stop over 21 days, net -2,552, while `manage.advance` moves a stop
    only when `break_even_at` or `trail_vol` is set and both were unset."""
    reading = judge(
        closed=[closed("1", reason="SL", profit=40.0)],
        trades=[trade("1", 0.4)],
        opened={},
        rules=(),
        trailing=False,
        now=NOW,
    )
    named = {v.name for v in reading.violations}
    assert "stop_in_profit" in named
    detail = next(v.detail for v in reading.violations if v.name == "stop_in_profit")
    assert "1" in detail


def test_a_profit_taken_on_the_target_is_not_a_violation():
    reading = judge(
        closed=[closed("1", reason="TP", profit=40.0)],
        trades=[trade("1", 0.4)],
        opened={},
        rules=(),
        trailing=False,
        now=NOW,
    )
    assert "stop_in_profit" not in {v.name for v in reading.violations}


def test_a_stop_out_is_not_a_moved_stop():
    """`DEAL_REASON_SO` is a margin call. `_CLOSED_BY` maps it to the stop leg
    because that is the side breached, but nothing moved the stop, so it must
    not fire this invariant."""
    reading = judge(
        closed=[closed("1", reason="SO", profit=40.0)],
        trades=[trade("1", 0.4)],
        opened={},
        rules=(),
        trailing=False,
        now=NOW,
    )
    assert "stop_in_profit" not in {v.name for v in reading.violations}


def test_the_moved_stop_invariant_cannot_judge_while_a_trail_is_configured():
    """With a trail set, a profitable stop is the trail working. A silent
    invariant is worse than one that reports it could not run, so it is
    named in `silent` rather than simply skipped."""
    reading = judge(
        closed=[closed("1", reason="SL", profit=40.0)],
        trades=[trade("1", 0.4)],
        opened={},
        rules=(),
        trailing=True,
        now=NOW,
    )
    assert "stop_in_profit" not in {v.name for v in reading.violations}
    assert "stop_in_profit" in reading.silent


def test_a_payoff_materially_below_intended_fires_with_its_sample():
    """0.52 realised against 2.0 intended. "Materially below" is stated and
    not tuned: under `SHORTFALL` of the intention."""
    rows, trades = [], []
    for i in range(40):
        win = i < 20
        rows.append(closed(str(i), reason="TP" if win else "SL", at=NOW - (i % 8) * DAY))
        trades.append(trade(str(i), 0.25 if win else -1.0, opened=NOW - (i % 8) * DAY))
    reading = judge(
        closed=rows,
        trades=trades,
        opened={},
        rules=(),
        trailing=False,
        now=NOW,
        intended=INTENDED_REWARD_TO_RISK,
    )
    fired = [v for v in reading.violations if v.name == "payoff_below_intended"]
    assert fired, "0.25 against an intended 2.0 is materially below"
    assert "n=40" in fired[0].detail, "the sample travels with the number"
    assert SHORTFALL < 1.0


def test_the_payoff_invariant_refuses_a_sample_under_enough():
    """`record.ENOUGH` is 30, the point below which a ratio misleads more than
    it informs. The honest output there is the count itself."""
    rows = [closed(str(i), reason="SL") for i in range(record.ENOUGH - 1)]
    trades = [trade(str(i), 0.5 if i % 2 else -1.0) for i in range(record.ENOUGH - 1)]
    reading = judge(
        closed=rows, trades=trades, opened={}, rules=(), trailing=False, now=NOW, intended=2.0
    )
    assert "payoff_below_intended" not in {v.name for v in reading.violations}


def test_a_rule_without_a_magic_slot_fires_by_name():
    """Two rules ran for an hour each without a slot; their trades stamped a
    hashed offset with no inverse and are unattributable for good."""
    reading = judge(
        closed=[],
        trades=[],
        opened={},
        rules=("zones", "not-a-registered-rule"),
        trailing=False,
        now=NOW,
    )
    fired = [v for v in reading.violations if v.name == "rule_without_a_magic_slot"]
    assert fired
    assert "not-a-registered-rule" in fired[0].detail
    assert "zones" not in fired[0].detail


def test_a_fold_consumer_that_heard_nothing_fires_by_name():
    """The consumer-with-no-producer shape has hidden the statespace topic four
    times: seven of fourteen desks subscribed and the actor did not exist, both
    halves looking healthy."""
    reading = judge(
        closed=[],
        trades=[],
        opened={},
        rules=("statespace-surprise",),
        trailing=False,
        now=NOW,
        heard=0,
    )
    assert "rule_receives_nothing" in {v.name for v in reading.violations}
    quiet = judge(
        closed=[],
        trades=[],
        opened={},
        rules=("statespace-surprise",),
        trailing=False,
        now=NOW,
        heard=12,
    )
    assert "rule_receives_nothing" not in {v.name for v in quiet.violations}


def test_the_producer_check_counts_the_fold_and_not_its_proposals():
    """**A proposal is conditional.** `cycle-turn` fires on 1.5% of calls, so
    zero proposals is the ordinary state of a healthy desk and a check on them
    would fire nearly every period. The fold publishes a reading for every
    folded bar, so its silence says something about the producer."""
    import inspect

    from till_infinity.node import diagnostics as module

    source = inspect.getsource(module.Diagnostics.on_start)
    assert "topics.DISPERSION" in source
    assert "topics.PROPOSALS" not in source, "proposals are conditional; counting them cries wolf"


def test_silence_too_soon_after_start_is_not_a_verdict():
    """A deploy into a closed market publishes no bar, so the fold publishes no
    reading, and that reads exactly like a producer that does not exist. The
    count is cumulative from start-up, so a desk that has ever heard the fold
    never trips again; `PATIENCE` covers the rest."""
    from till_infinity.node.diagnostics import PATIENCE

    early = judge(
        closed=[],
        trades=[],
        opened={},
        rules=("statespace-surprise",),
        trailing=False,
        now=NOW,
        heard=0,
        patient=False,
    )
    assert "rule_receives_nothing" not in {v.name for v in early.violations}
    assert PATIENCE >= 1


def test_no_fold_consumer_configured_means_the_topic_check_does_not_apply():
    reading = judge(
        closed=[], trades=[], opened={}, rules=("zones",), trailing=False, now=NOW, heard=0
    )
    assert "rule_receives_nothing" not in {v.name for v in reading.violations}


def test_a_broker_close_with_no_scored_outcome_fires_and_is_reported_as_a_share():
    """Nine positions on 2026-11-22 the broker closed and our record did not.
    The mirror is written as the engine learns a position's state, so a close
    it never saw is a close that happened while the process was down - and the
    service reports the share it loses rather than averaging over what
    survived."""
    reading = judge(
        closed=[closed("1"), closed("2")],
        trades=[trade("1", -1.0)],
        opened={"1": NOW - DAY, "2": NOW - DAY},
        rules=(),
        trailing=False,
        now=NOW,
    )
    fired = [v for v in reading.violations if v.name == "decision_without_an_outcome"]
    assert fired
    assert "2" in fired[0].detail
    assert reading.joined == 1
    assert reading.unjoined == 1


def test_a_close_for_a_position_we_never_opened_is_not_a_missing_outcome():
    """A position opened before the read window is absent, not lost. Flagging
    it would make every restart look like a fault in our own record."""
    reading = judge(
        closed=[closed("1")],
        trades=[],
        opened={},
        rules=(),
        trailing=False,
        now=NOW,
    )
    assert "decision_without_an_outcome" not in {v.name for v in reading.violations}
    assert reading.unknown == 1


def test_without_a_venue_answer_the_venue_invariants_say_they_could_not_run():
    """`node/status.py`'s founding constraint: a probe that answers from
    inside the process is worthless. With no answer there are no lines and no
    verdict - and the three invariants that need the broker are named."""
    reading = judge(
        closed=None,
        trades=[trade("1", 0.4)],
        opened={"1": NOW - DAY},
        rules=("zones",),
        trailing=False,
        now=NOW,
    )
    assert reading.lines == ()
    assert set(reading.silent) >= {
        "stop_in_profit",
        "payoff_below_intended",
        "decision_without_an_outcome",
    }
    assert "rule_without_a_magic_slot" not in reading.silent, "that one needs no venue"


def test_n_eff_is_not_computable_rather_than_a_number():
    """The rules ran in different periods - the legacy ones weeks 36-44,
    `statespace-surprise` 47-49, `zones` 47 - so the overlap `N_eff` needs
    does not exist on this book. It must say so."""
    reading = judge(closed=[], trades=[], opened={}, rules=(), trailing=False, now=NOW)
    assert isinstance(reading.n_eff, str)
    assert "not computable" in reading.n_eff.lower()


def test_the_reading_says_the_share_it_lost():
    reading = judge(
        closed=[closed("1"), closed("2"), closed("3")],
        trades=[trade("1", -1.0)],
        opened={"2": NOW - DAY},
        rules=(),
        trailing=False,
        now=NOW,
    )
    said = str(reading)
    assert "joined" in said
    assert "not computable" in said.lower()


# ------------------------------------------------------------------- the actor


def test_diagnostics_is_an_actor_and_not_a_strategy():
    """The one precedent for an Actor that no strategy owns is `basket.py`,
    and the reason is the same: its whole subject is other rules' trades."""
    from nautilus_trader.common.actor import Actor
    from nautilus_trader.trading.strategy import Strategy

    actor = Diagnostics(DiagnosticsConfig())
    assert isinstance(actor, Actor)
    assert not isinstance(actor, Strategy)


def test_it_never_acts():
    """Not a trading decision: it never refuses, closes, sizes or pauses.
    `strategy-rotation-is-not-timeable` measured every pause rule tried as no
    better than random pausing at the same duty cycle."""
    import inspect

    import till_infinity.node.diagnostics as module

    actor = Diagnostics(DiagnosticsConfig())
    assert not hasattr(actor, "order_factory"), "an actor has no order factory"
    source = inspect.getsource(module)
    for forbidden in ("submit_order", "close_position", "basket.close", "COMMANDS"):
        assert forbidden not in source, f"{forbidden} would make this act"


def test_it_asks_the_venue_over_the_bus_and_holds_no_credential():
    """ADR 0002 forbids a venue reading the desk's record, and the boundary
    applies in reverse: the venue read lives with the venue. So the record side
    asks on `venue.recover` and the execution client answers on `venue.closed`
    - the pattern outcome recovery established."""
    import till_infinity.node.diagnostics as module
    from till_infinity.utils import topics

    actor = Diagnostics(DiagnosticsConfig())
    sent: list[tuple[str, object]] = []
    original = module.topics.publish
    module.topics.publish = lambda component, topic, payload: sent.append((topic, payload))
    try:
        actor.ask(NOW)
    finally:
        module.topics.publish = original

    assert sent == [(topics.RECOVER_REQUEST, {"since": NOW - actor.window})]
    assert topics.RECOVER_REQUEST in topics.DECLARED
    assert topics.CLOSED_DEALS in topics.DECLARED
    source = module.__doc__ or ""
    assert "credential" in source.lower() or "key" in source.lower()
    assert not hasattr(actor, "_bridge")


def test_the_join_leaves_the_event_loop():
    """ADR 0005, and a measurement: `_recorded()`'s two sqlite reads were
    94.9 ms on the event loop that also submits orders. The timer callback
    queues the work and returns."""
    actor = Diagnostics(DiagnosticsConfig())
    queued: list[tuple] = []
    actor.queue_for_executor = lambda fn, args: queued.append((fn, args))
    actor.read = lambda now: pytest.fail("the record must not be read on the loop")
    sent: list = []
    import till_infinity.node.diagnostics as module

    original = module.topics.publish
    module.topics.publish = lambda component, topic, payload: sent.append(topic)
    try:
        actor.look(NOW)
    finally:
        module.topics.publish = original

    assert len(queued) == 1, "exactly one unit of work, and it is not run here"
    assert queued[0][0].__name__ == "rollup"
    assert sent, "and the ask goes out on the loop, which is one dict"


def test_a_failure_inside_the_look_is_swallowed():
    """`exits.py` states the precedent: a diagnostic must not take the
    position with it. Nautilus's bus and clock call handlers inline."""
    actor = Diagnostics(DiagnosticsConfig())

    def boom(*_args, **_kwargs):
        raise RuntimeError("no record here")

    actor.queue_for_executor = boom
    actor.look(NOW)  # must not raise
    actor.read = boom
    assert actor.rollup(NOW) is None
    actor.on_closed({"closed": "not a list"})  # must not raise
    actor.on_closed(None)


def test_it_says_one_line_per_rule_and_not_one_per_trade():
    """A diagnostic that logs per trade makes the problem it was built for
    worse: the volume is part of why three weeks passed."""
    from till_infinity.venues.mt5.magic import DEFAULT_MAGIC, magic_for, strategy_for

    actor = Diagnostics(DiagnosticsConfig())
    said: list[str] = []
    actor.on_closed(
        {
            "closed": [
                {
                    "position_id": str(i),
                    "closed_at": NOW - DAY,
                    "profit": -10.0,
                    "reason": "SL",
                    "magic": magic_for(DEFAULT_MAGIC, "zones"),
                    # The venue puts this on the row; a hand-written payload
                    # without it tests a message the adapter never sends.
                    "rule": strategy_for(DEFAULT_MAGIC, magic_for(DEFAULT_MAGIC, "zones")),
                }
                for i in range(40)
            ]
        }
    )
    reading = judge(
        closed=actor.deals,
        trades=[trade(str(i), -0.1) for i in range(40)],
        opened={},
        rules=("zones",),
        trailing=False,
        now=NOW,
    )
    actor.say(reading, log=said.append)
    assert len(reading.lines) == 1
    assert sum(1 for line in said if line.startswith("zones ")) == 1
    assert len(said) == 2, f"40 trades: one reading line and one rule line - got {said}"


def test_a_violation_is_not_repeated_until_it_changes():
    """Named invariants fire by name rather than requiring somebody to look -
    and a violation that has not changed re-stating itself every period is
    the noise anti-goal wearing the invariant's hat."""
    actor = Diagnostics(DiagnosticsConfig())
    reading = judge(
        closed=[closed("1", reason="SL", profit=40.0)],
        trades=[trade("1", 0.4)],
        opened={},
        rules=(),
        trailing=False,
        now=NOW,
    )
    first: list[str] = []
    actor.say(reading, log=first.append)
    again: list[str] = []
    actor.say(reading, log=again.append)
    assert any("stop_in_profit" in line for line in first)
    assert not any("stop_in_profit" in line for line in again)


def test_the_period_is_slow_and_the_window_is_the_watermark():
    """Slow enough to stay off the hot path, fast enough that a violation is
    seen the same day. And no persisted watermark: the lookback is derived
    from the clock, so it survives a restart by construction."""
    config = DiagnosticsConfig()
    assert config.every_seconds >= 600, "a diagnostic on a fast timer is a hot path"
    assert config.every_seconds <= 86_400 / 2, "a violation has to be seen the same day"
    assert config.window_days >= 1


def test_a_reading_with_no_lines_and_no_violations_says_nothing_at_all():
    actor = Diagnostics(DiagnosticsConfig())
    said: list[str] = []
    actor.say(Reading(), log=said.append)
    assert said == []


# ------------------------------------------------------- the venue's half


def test_the_venue_reduces_deals_to_one_row_per_position_with_its_reason():
    """`ENUM_DEAL_REASON` is `CLIENT=0, MOBILE=1, WEB=2, EXPERT=3, SL=4,
    TP=5, SO=6`, settled against 184 live positions. A partial close is one
    row, dated at the last and summed."""
    from till_infinity.venues.mt5.execution import closed_positions

    rows = closed_positions(
        [
            {"position_id": 1, "entry": 0, "reason": 3, "time": 100, "magic": 777702},
            {"position_id": 1, "entry": 1, "reason": 4, "time": 200, "profit": -5.0},
            {"position_id": 1, "entry": 1, "reason": 4, "time": 300, "profit": -5.0},
            {"position_id": 2, "entry": 1, "reason": 5, "time": 400, "profit": 9.0},
            {"position_id": 3, "entry": 1, "reason": 6, "time": 500, "profit": -1.0},
        ]
    )
    found = {row["position_id"]: row for row in rows}
    assert found["1"]["reason"] == "SL"
    assert found["1"]["closed_at"] == 300
    assert found["1"]["profit"] == pytest.approx(-10.0)
    assert found["1"]["magic"] == 777702
    assert found["2"]["reason"] == "TP"
    assert found["3"]["reason"] == "SO", "a stop-out is a margin call, not a stop"


def test_an_opening_deal_alone_is_not_a_close():
    from till_infinity.venues.mt5.execution import closed_positions

    assert closed_positions([{"position_id": 9, "entry": 0, "reason": 3, "time": 100}]) == []


def test_the_execution_client_answers_the_recover_request():
    """The venue half. It holds the credential and the desk's own record never
    reaches it - the boundary ADR 0002 draws, applied in reverse."""
    import inspect

    from till_infinity.venues.mt5 import execution

    source = inspect.getsource(execution)
    assert "RECOVER_REQUEST" in source
    assert "CLOSED_DEALS" in source
    # The boundary itself, and not the word: `test_service_boundaries` forbids
    # `venues` importing anything above it, so the check here is that no
    # import line reaches for the record this seam exists to avoid importing.
    imports = [
        line
        for line in source.splitlines()
        if line.startswith(("import ", "from "))
        and any(word in line for word in ("journal", "persistence", "api.record"))
    ]
    assert imports == [], f"the venue must not read the desk's own record: {imports}"
    assert hasattr(execution.MT5ExecutionClient, "_on_recover_request")


def test_the_node_registers_the_diagnostics_actor_by_default():
    """On by default and switched off by name, like the persister and the
    heartbeat: a check nobody turns on is a check nobody has."""
    import inspect

    from till_infinity.node import live

    source = inspect.getsource(live._actors)
    assert "DIAGNOSTICS_OFF" in source
    assert "Diagnostics" in source


def test_the_rollup_reaches_the_record_and_is_not_counted_as_a_refusal(tmp_path, monkeypatch):
    """A line cannot be read later, so the reading is written as a note too.

    **The `kind` carries the whole separation.** `record.declines` tallies
    `kind = 'refusal'` and `record.trades` reads positions, so a rollup under
    this module's own kind is in the record and in neither view - where one
    filed as a refusal would be counted as a trade the desk turned down, 24
    times a day.

    Written through the real `SqlCacheStore` and read back through
    `record.notes`, so a context that does not survive the JSON column fails
    here rather than on a desk nobody is watching.
    """
    from till_infinity.node import diagnostics as module
    from till_infinity.node.persistence.store import SqlCacheStore

    said: list[dict] = []
    monkeypatch.setattr(module, "note", lambda _actor, **kwargs: said.append(kwargs))
    actor = Diagnostics(DiagnosticsConfig())
    actor.record(
        judge(
            closed=[closed("1", reason="SL", profit=40.0)],
            trades=[trade("1", 0.4)],
            opened={},
            rules=(),
            trailing=False,
            now=NOW,
        )
    )

    assert len(said) == 1, "one note a period, not one per rule and not one per trade"
    assert said[0]["kind"] == module.KIND
    assert said[0]["kind"] != "refusal", "`record.declines` tallies that kind"

    store = SqlCacheStore(path := tmp_path / "desk.db")
    store.add_note(ts=int(NOW * 1_000_000_000), actor="diagnostics", **said[0])
    store.close()

    written = record.notes(path, kind=module.KIND)
    assert len(written) == 1
    assert "stop_in_profit" in written[0]["context"]["violations"]
    assert record.declines(path) == {}, "a rollup is not a refusal"
    assert record.trades(path) == [], "and it is not a trade"


def test_a_venue_row_that_cannot_be_read_is_dropped_rather_than_zeroed():
    """A row with no position id joins to nothing and a row with no time
    cannot be windowed. Either counted at zero would be a trade this service
    invented."""
    assert Closed.from_row({"position_id": "", "closed_at": 10.0}) is None
    assert Closed.from_row({"position_id": "1", "closed_at": 0}) is None
    assert Closed.from_row("not a row") is None
    row = Closed.from_row({"position_id": 7, "closed_at": 10.0, "reason": "SL"})
    assert row is not None
    assert row.position_id == "7", "an id is a string, whatever the wire said"
    assert row.magic == 0
