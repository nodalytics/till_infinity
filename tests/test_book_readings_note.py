"""An open trade's minute book readings are kept as one note an hour, not one row a minute.

At 60 s each open trade wrote a `refusal` row a minute: 33,455 a day on two room desks, all
counted by `record.declines` as trades turned down. A decline the watch reports - an exit
rule firing - is still its own `refusal`.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from till_infinity.node.api import record
from till_infinity.node.persistence.store import SqlCacheStore
from till_infinity.risk import bookguard
from till_infinity.strategies import _book
from till_infinity.strategies._record import READINGS

KEY = "ZKPUSDT.BYBIT"
READING = {"book_at": 0.0, "book_mid": 1.0, "imb1": 0.5, "spread_bps": 3.0}


@pytest.fixture(autouse=True)
def every_minute(monkeypatch):
    monkeypatch.setenv("TRADING_BOOK_EXIT_EVERY_S", "60")
    bookguard.exits.cache_clear()
    yield
    bookguard.exits.cache_clear()


class Desk:
    """A strategy as `Watch` and `_record` see it: a bus that keeps what is published."""

    def __init__(self) -> None:
        self.notes: list[dict] = []
        self.msgbus = SimpleNamespace(publish=lambda topic, msg: self.notes.append(msg))
        self.now = 0
        self.clock = SimpleNamespace(timestamp_ns=lambda: self.now, timestamp=lambda: 0.0)
        self.id = "Room-BYBIT"
        self.counts: dict[str, int] = {}
        self.log = SimpleNamespace(info=lambda _line: None)

    def kinds(self) -> list[str]:
        return [n["kind"] for n in self.notes]


def watching(desk: Desk, held: dict, answer=lambda: READING) -> _book.Watch:
    snapshots = SimpleNamespace(ask=lambda _iid, then: then(answer()))
    return _book.Watch(desk, "room", snapshots, lambda: held, lambda *_: None)


def test_an_hour_of_readings_is_one_note_that_is_not_a_decline(tmp_path) -> None:
    desk = Desk()
    w = watching(desk, {KEY: (None, "7")})
    for _ in range(60):
        w.tick()

    assert desk.kinds() == [READINGS], "one note for the hour, and not a refusal"
    (note,) = desk.notes
    ctx = note["context"]
    assert (ctx["symbol"], ctx["trade"], ctx["side"], ctx["n"]) == (KEY, "7", "+1", 60)
    assert [dict(zip(ctx["cols"], row, strict=True)) for row in ctx["rows"]] == [READING] * 60

    _book.exit_rule(desk, "room", "take_half", "bids walled")
    store = SqlCacheStore(path := tmp_path / "desk.db")
    fields = ("ts", "actor", "kind", "title", "rationale", "context")
    for n in desk.notes:
        store.add_note(**{k: n[k] for k in fields})
    store.close()
    assert record.declines(path) == {"book_exit_take_half": 1}
    (back,) = record.notes(path, kind=READINGS)
    assert back["context"]["rows"] == ctx["rows"]


def test_control_an_exit_rule_firing_is_still_its_own_refusal() -> None:
    desk = Desk()
    w = watching(desk, {KEY: (None, "7")})
    w.tick()
    _book.exit_rule(desk, "room", "take_half", "bids walled")
    assert desk.kinds() == ["refusal"], "the decline is noted at once; the reading waits"
    assert desk.notes[0]["context"]["why"] == "book_exit_take_half"


def test_a_closed_trade_and_a_stop_each_note_what_they_hold() -> None:
    desk = Desk()
    held = {KEY: (None, "7"), "ABCUSDT.BYBIT": (None, "8")}
    misses = iter([None, READING] * 6)
    w = watching(desk, held, answer=lambda: next(misses))
    for _ in range(5):
        w.tick()
    assert desk.notes == [], "under an hour, nothing is written yet"

    del held[KEY]
    w.tick()
    (closed,) = desk.notes
    assert (closed["context"]["symbol"], closed["context"]["n"]) == (KEY, 5)
    assert None in closed["context"]["rows"], "a missed reading is kept as a null row"

    w.flush()
    assert [n["context"]["symbol"] for n in desk.notes] == [KEY, "ABCUSDT.BYBIT"]
    assert desk.notes[1]["context"]["n"] == 6
    assert desk.notes[0]["kind"] == desk.notes[1]["kind"] == READINGS
