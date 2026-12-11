"""The record of what the desk decided when it placed nothing.

Four mirror tables need an order, a position or an account to hold a row, so a
gate that declines leaves no trace in any of them. This channel is the only
thing that holds a refusal, and what a desk declined is often the thing worth
knowing - so these tests cover the whole path: a rule publishes, the persister
writes, the dashboard reads.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from till_infinity.node.api import record
from till_infinity.node.persistence.actor import note
from till_infinity.node.persistence.store import SqlCacheStore
from till_infinity.strategies._record import refusal
from till_infinity.utils.topics import NOTES


class Bus:
    """Captures what would go on the message bus."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def publish(self, topic: str, msg: dict) -> None:
        self.sent.append((topic, msg))


class Clock:
    def timestamp_ns(self) -> int:
        return 1_700_000_000_000_000_000


class Config:
    instrument_id = "XAUUSD.DERIV"


class Rule:
    """The shape a strategy presents to `refusal`, and nothing more."""

    id = "Bands-GOLD_BND_5m"

    def __init__(self) -> None:
        self.msgbus = Bus()
        self.clock = Clock()
        self.config = Config()


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "desk.db"
    SqlCacheStore(path).close()
    return path


def drain(rule: Rule, path: Path) -> None:
    """What `CachePersister._add_note` does, without an engine to host it."""
    opened = SqlCacheStore(path)
    for _topic, msg in rule.msgbus.sent:
        opened.add_note(
            ts=msg["ts"],
            actor=msg["actor"],
            kind=msg["kind"],
            title=msg["title"],
            rationale=msg["rationale"],
            context=msg["context"],
        )
    opened.close()


def test_a_refusal_is_published_on_the_topic_the_persister_subscribes_to():
    """**The two ends must agree on one string and nothing else.**

    A rule may not import `node`, so the topic is the whole of the contract
    between them. A rule publishing to its own spelling is a refusal nobody
    records, which is the state this desk was in.
    """
    rule = Rule()
    refusal(rule, rule="bands", why="unsized", side=1)
    topic, _ = rule.msgbus.sent[0]
    assert topic == NOTES


def test_a_refusal_carries_its_reason_its_rule_its_side_and_its_feed():
    rule = Rule()
    refusal(rule, rule="bands", why="unsized", side=-1, stop=3.1047)
    _, msg = rule.msgbus.sent[0]
    assert msg["kind"] == "refusal"
    assert msg["context"]["rule"] == "bands"
    assert msg["context"]["why"] == "unsized"
    assert msg["context"]["side"] == "-1"
    assert msg["context"]["feed"] == "XAUUSD.DERIV"
    assert msg["context"]["stop"] == "3.1047"


def test_a_refusal_with_no_bus_does_not_raise():
    """A record that cannot be written must not stop a bar handler."""

    class NoBus:
        id = "Bands-GOLD_BND_5m"

    refusal(NoBus(), rule="bands", why="unsized", side=1)


def test_a_declined_trade_reaches_the_dashboard_with_its_reason(store: Path):
    """The end-to-end claim: a rule declines, and a reader can say why."""
    rule = Rule()
    refusal(rule, rule="bands", why="unsized", side=1)
    refusal(rule, rule="bands", why="unsized", side=-1)
    refusal(rule, rule="zones", why="no_room_to_rest", side=1)
    drain(rule, store)

    assert record.declines(store) == {"unsized": 2, "no_room_to_rest": 1}


def test_the_tally_is_ordered_commonest_first(store: Path):
    """A dashboard shows the top reasons, so the order is part of the answer."""
    rule = Rule()
    for _ in range(3):
        refusal(rule, rule="bands", why="stop_too_wide", side=1)
    refusal(rule, rule="bands", why="unsized", side=1)
    drain(rule, store)

    assert list(record.declines(store)) == ["stop_too_wide", "unsized"]


def test_a_refusal_with_no_reason_is_counted_and_not_dropped(store: Path):
    """**A channel that silently discards a malformed row cannot be trusted
    for a count.** `unsaid` is visible; a missing row is not."""
    opened = SqlCacheStore(store)
    opened.add_note(ts=1, actor="a", kind="refusal", title="t", rationale="r", context={})
    opened.close()

    assert record.declines(store) == {"unsaid": 1}


def test_a_promotion_decision_is_not_counted_as_a_refusal(store: Path):
    """One table holds both, so the kind has to do real work."""
    opened = SqlCacheStore(store)
    opened.add_note(ts=1, actor="Ladder", kind="promotion", title="promote zones", rationale="")
    opened.add_note(ts=2, actor="Bands", kind="refusal", title="declined", context={"why": "x"})
    opened.close()

    assert record.declines(store) == {"x": 1}
    assert [n["title"] for n in record.notes(store, kind="promotion")] == ["promote zones"]


def test_notes_come_back_newest_first(store: Path):
    opened = SqlCacheStore(store)
    for ts, title in ((1, "oldest"), (3, "newest"), (2, "middle")):
        opened.add_note(ts=ts, actor="a", kind="refusal", title=title)
    opened.close()

    assert [n["title"] for n in record.notes(store)] == ["newest", "middle", "oldest"]


def test_the_context_comes_back_as_a_mapping_not_a_string(store: Path):
    """It is stored as JSON so a key can become a column through `json_each`;
    a reader should not have to know that."""
    opened = SqlCacheStore(store)
    opened.add_note(ts=1, actor="a", kind="refusal", context={"why": "x", "n": 3})
    opened.close()

    assert record.notes(store)[0]["context"] == {"why": "x", "n": 3}


def test_a_note_whose_context_is_not_json_still_reads(store: Path):
    """Written by hand, by an older build, or truncated: the row still counts."""
    opened = SqlCacheStore(store)
    opened.add_note(ts=1, actor="a", kind="refusal")
    opened.close()
    with sqlite3.connect(store) as db:
        db.execute("UPDATE notes SET context = 'not json'")

    assert record.notes(store)[0]["context"] == {}


def test_the_watermark_moves_on_a_refusal_and_not_on_an_open_position(store: Path):
    """**The cache key has to change when an answer does, and not otherwise.**

    The mtime fails both halves: an account tick bumps it without changing any
    view, so a dashboard left open re-read everything per tick.
    """
    opened = SqlCacheStore(store)
    before = record.watermark(store)

    opened.db.execute(
        "INSERT INTO positions (position_id, instrument_id, is_open) VALUES ('P-1','X.SIM',1)"
    )
    opened.db.commit()
    assert record.watermark(store) == before, "an open position is not something a view shows"

    opened.add_note(ts=1, actor="a", kind="refusal", context={"why": "x"})
    opened.close()
    assert record.watermark(store) == before + 1


def test_the_watermark_of_an_absent_file_is_zero(tmp_path: Path):
    assert record.watermark(tmp_path / "nothing.db") == 0


def test_declines_of_an_absent_file_is_empty(tmp_path: Path):
    assert record.declines(tmp_path / "nothing.db") == {}


def test_the_publisher_is_reachable_from_the_node_as_well(store: Path):
    """`note()` is the same channel for an actor, which may import `node`.

    The ladder records a promotion through it; a rule records a refusal through
    `strategies/_record.refusal`. One table, one topic, two callers.
    """

    class Actor:
        id = "LadderActor-001"

        def __init__(self) -> None:
            self.msgbus = Bus()
            self.clock = Clock()

    actor = Actor()
    note(actor, kind="promotion", title="promote zones", rationale="won 14 of 20")
    topic, msg = actor.msgbus.sent[0]
    assert topic == NOTES
    assert msg["kind"] == "promotion"
    assert json.loads(json.dumps(msg["context"])) == {}


class TestAContainedBugSurvivesTheContainer:
    """`_record.guarded` and `_record.bug`, which close the 2026-11-19 defect.

    A bug was seen, counted and logged to the container log, which the next
    recreate destroyed. These assert the two halves that stop that: the handler
    keeps running, and the traceback lands somewhere a deploy cannot delete.
    """

    def test_the_guard_contains_the_exception_rather_than_propagating_it(self) -> None:
        """**The framework re-raises.** `Actor.handle_bar` logs and re-raises, so
        an unguarded handler stops the engine on the first bad bar. Measured: a
        rule raising on bar one saw 1 of 5 bars and `run()` propagated."""
        from till_infinity.strategies._record import guarded

        seen: list[int] = []

        class Rule:
            msgbus = None
            id = "Boom-001"

            @guarded
            def on_bar(self, bar: int) -> None:
                seen.append(bar)
                raise RuntimeError(f"boom on {bar}")

        rule = Rule()
        for bar in range(5):
            rule.on_bar(bar)
        assert seen == [0, 1, 2, 3, 4], "the guard stopped the handler being called again"

    def test_the_traceback_reaches_the_table_and_not_only_the_log(self, tmp_path) -> None:
        """The whole point: a person reads the traceback back after a recreate."""
        from till_infinity.node.api import record
        from till_infinity.node.persistence.store import SqlCacheStore
        from till_infinity.strategies._record import guarded

        path = tmp_path / "record.sqlite"
        store = SqlCacheStore(str(path))
        published: list[dict] = []

        class Bus:
            def publish(self, *, topic: str, msg: dict) -> None:
                published.append(msg)

        class Clock:
            def timestamp_ns(self) -> int:
                return 1_700_000_000_000_000_000

        class Rule:
            msgbus = Bus()
            clock = Clock()
            id = "Zones-EURUSD_ZON"

            @guarded
            def on_bar(self, bar: int) -> None:
                raise ZeroDivisionError("a stop of zero width")

        Rule().on_bar(1)
        assert len(published) == 1
        note = published[0]
        assert note["kind"] == "bug"
        assert note["title"] == "ZeroDivisionError in on_bar"
        assert note["actor"] == "Zones-EURUSD_ZON"
        assert note["context"] == {
            "where": "on_bar",
            "error": "ZeroDivisionError",
            "message": "a stop of zero width",
        }
        assert "Traceback (most recent call last)" in note["rationale"]
        assert "ZeroDivisionError: a stop of zero width" in note["rationale"]

        store.add_note(
            ts=note["ts"],
            actor=note["actor"],
            kind=note["kind"],
            title=note["title"],
            rationale=note["rationale"],
            context=note["context"],
        )
        read = record.notes(str(path), kind="bug")
        assert len(read) == 1
        assert "ZeroDivisionError" in read[0]["rationale"]
        # And a bug is not a refusal: the decline tally must not count it.
        assert record.declines(str(path)) == {}

    def test_a_bug_record_cannot_itself_raise(self) -> None:
        """A rule with no bus must still not die, or the guard is a second bug."""
        from till_infinity.strategies._record import bug, guarded

        class Broken:
            @property
            def msgbus(self):
                raise RuntimeError("no bus here")

            @guarded
            def on_bar(self, bar: int) -> None:
                raise ValueError("the original")

        Broken().on_bar(1)  # neither exception escapes

        class NoClock:
            msgbus = object()

        bug(NoClock(), ValueError("x"), where="on_bar")
