"""A position that closes while the desk is down must still leave an outcome."""

from till_infinity.journal.models import Entry, Kind
from till_infinity.journal.recovering import Closed, missing_outcomes

OPENED = 1_000_000.0


def _decision(position_id: str = "5843769078", at: float = OPENED) -> Entry:
    return Entry(
        title="EURUSD opened",
        kind=Kind.DECISION,
        actor="trading",
        time=at,
        context={
            "strategy": "s-1",
            "feed": "EURUSD",
            "side": "long",
            "mode": "live",
            "interval": "15m",
            "level_id": "L7",
            "level": 1.0834,
            "risk_money": 10.0,
            "position_id": position_id,
        },
    )


def _closed(position_id: str = "5843769078") -> Closed:
    return Closed(position_id=position_id, closed_at=OPENED + 3600.0, profit=12.07, volume=0.1)


def test_writes_an_outcome_for_a_decision_whose_position_closed_unrecorded():
    assert len(missing_outcomes([_decision()], [], [_closed()])) == 1


def test_the_written_outcome_names_its_parent_decision():
    decision = _decision()
    (written,) = missing_outcomes([decision], [], [_closed()])
    assert written.parent == decision.id
    assert written.kind is Kind.OUTCOME


def test_carries_the_fields_report_divides_by():
    (written,) = missing_outcomes([_decision()], [], [_closed()])
    assert written.context["profit"] == 12.07
    assert written.context["seconds"] == 3600.0


def test_stands_alone_without_its_parent():
    """`ledger.outcomes` never looks up a parent, so identity must travel."""
    (written,) = missing_outcomes([_decision()], [], [_closed()])
    assert written.context["feed"] == "EURUSD"
    assert written.context["level_id"] == "L7"
    assert written.context["side"] == "long"
    assert written.context["reward_to_risk"] == 1.207
    assert written.context["recovered"] is True
    assert "risk_money" not in written.context


def test_writes_nothing_when_the_outcome_already_exists():
    decision = _decision()
    existing = Entry(title="EURUSD closed", kind=Kind.OUTCOME, parent=decision.id)
    assert missing_outcomes([decision], [existing], [_closed()]) == ()


def test_writes_nothing_twice_across_two_runs():
    """Two restarts in a day must not double-count a trade."""
    decision = _decision()
    first = missing_outcomes([decision], [], [_closed()])
    assert len(first) == 1
    assert missing_outcomes([decision], list(first), [_closed()]) == ()


def test_one_run_writes_one_outcome_per_position_even_if_reported_twice():
    assert len(missing_outcomes([_decision()], [], [_closed(), _closed()])) == 1


def test_ignores_a_deal_with_no_decision_of_ours():
    assert missing_outcomes([], [], [_closed()]) == ()


def test_matches_on_position_id_not_on_order_id():
    decision = _decision()
    assert missing_outcomes([decision], [], [_closed("999")]) == ()


# ------------------------------------------------ the broker's deals, as Closed


def _deal(position: str, *, entry: int = 1, at: float = OPENED + 3600.0, profit: float = 12.07):
    return {
        "ticket": 1,
        "position_id": position,
        "entry": entry,
        "time": at,
        "profit": profit,
        "swap": 0.0,
        "commission": 0.0,
        "volume": 0.1,
    }


def test_a_closing_deal_becomes_a_closed_position_in_epoch_seconds():
    from till_infinity.journal.recovering import closed_positions

    (found,) = closed_positions([_deal("77")])
    assert found == Closed(position_id="77", closed_at=OPENED + 3600.0, profit=12.07, volume=0.1)


def test_an_opening_deal_is_not_a_close():
    from till_infinity.journal.recovering import closed_positions

    assert closed_positions([_deal("77", entry=0)]) == ()


def test_partial_closes_of_one_position_are_summed_and_dated_at_the_last():
    from till_infinity.journal.recovering import closed_positions

    (found,) = closed_positions(
        [_deal("77", at=100.0, profit=5.0), _deal("77", at=200.0, profit=7.0)]
    )
    assert (found.closed_at, found.profit, found.volume) == (200.0, 12.0, 0.2)


def test_an_undatable_deal_is_dropped_rather_than_dated_at_zero():
    from till_infinity.journal.recovering import closed_positions

    assert closed_positions([{**_deal("77"), "time": None}]) == ()


def test_the_window_starts_at_the_oldest_decision_with_no_outcome():
    from till_infinity.journal.recovering import oldest_unrecorded

    old, new, done = _decision("1", at=100.0), _decision("2", at=200.0), _decision("3", at=50.0)
    outcome = Entry(title="x", kind=Kind.OUTCOME, parent=done.id)
    assert oldest_unrecorded([old, new, done], [outcome]) == 100.0
    assert oldest_unrecorded([done], [outcome]) is None


def test_the_writer_is_the_one_the_strategies_and_the_ledger_read():
    """`ledger.outcomes` hardcodes the literal, so a drift here vanishes silently."""
    from till_infinity.journal import ledger, recovering
    from till_infinity.strategies.config import WRITER

    assert recovering.WRITER == WRITER == "trading"
    assert "'trading'" in __import__("inspect").getsource(ledger.outcomes)
