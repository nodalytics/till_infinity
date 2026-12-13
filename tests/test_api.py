"""The dashboard against the reader the desk is judged by.

`till_infinity/node/api/data.py` exists to window and shape, not to score.
Every count, rate, mean and verdict it serves is a property of
`record.Totals`, and these tests are what stop it growing a second opinion -
a page showing per-strategy numbers that disagree with the record's own, both
looking authoritative.

Written against the real `SqlCacheStore` schema, by the production writer's own
DDL, so a column rename fails here rather than on a deploy.
"""

from __future__ import annotations

import json
import pathlib
import sqlite3
import subprocess
import sys

import pytest

from till_infinity.node.api import data, record
from till_infinity.node.persistence.store import SqlCacheStore

#: The repository root, which is what the service is importable from.
ROOT = pathlib.Path(__file__).resolve().parents[1]

#: `(rule, strategy, feed, profit, risk)`. The last row carries no risk at
#: all, which is what six of the eight rules produce: they size flat off
#: `trade_size`, so `_record.decision` writes no `risk_money` tag.
ROWS = [
    ("bands", "Bands-GOLD_BND", "XAUUSD.DERIV", 52.2, 25.2),
    ("bands", "Bands-GOLD_BND", "XAUUSD.DERIV", -24.8, 25.2),
    ("breakout", "Breakout-US100_BRK", "US100.DERIV", 40.1, 25.1),
    ("breakout", "Breakout-GOLD_BRK", "XAUUSD.DERIV", -25.0, 25.0),
    ("zones", "Zones-BTC_ZON", "BTCUSD.DERIV", 13.5, 0.0),
]

#: The reasons the fixture's rules declined, in the order they were written.
REFUSALS = ("unsized", "unsized", "no_room_to_rest")

START = 1_700_000_000.0
NANOS = 1_000_000_000

ORDER = (
    "INSERT INTO orders (client_order_id, instrument_id, strategy_id, side,"
    " order_type, quantity, filled_qty, avg_px, status, tags, position_id,"
    " ts_init, ts_last, raw) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)
POSITION = (
    "INSERT INTO positions (position_id, instrument_id, strategy_id, side,"
    " quantity, avg_px_open, avg_px_close, realized_pnl, is_open,"
    " opening_order_id, closing_order_id, ts_opened, ts_closed, raw)"
    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


@pytest.fixture
def desk(tmp_path):
    """A record holding five closed trades and three refusals."""
    path = tmp_path / "desk.db"
    SqlCacheStore(path).close()

    with sqlite3.connect(path) as db:
        for index, (rule, strategy, feed, profit, risk) in enumerate(ROWS):
            opened = int((START + index * 3600) * NANOS)
            tags = [f"rule={rule}", "side=+1", "mode=reject", "why=residual", "level=100.5"]
            if risk > 0:
                tags.append(f"risk_money={risk}")
            db.execute(
                ORDER,
                (
                    f"O-{index}",
                    feed,
                    strategy,
                    "BUY",
                    "MARKET",
                    1.0,
                    1.0,
                    100.0 + index,
                    "FILLED",
                    json.dumps(tags),
                    f"P-{index}",
                    opened,
                    opened,
                    None,
                ),
            )
            db.execute(
                POSITION,
                (
                    f"P-{index}",
                    feed,
                    strategy,
                    "LONG",
                    1.0,
                    100.0 + index,
                    101.0 + index,
                    profit,
                    0,
                    f"O-{index}",
                    f"O-{index}-X",
                    opened,
                    opened + 120 * NANOS,
                    None,
                ),
            )

    writer = SqlCacheStore(path)
    for index, why in enumerate(REFUSALS):
        writer.add_note(
            ts=int((START + index * 7200) * NANOS),
            actor="Bands-GOLD_BND",
            kind="refusal",
            title="bands +1 declined",
            rationale=why,
            context={"rule": "bands", "why": why, "side": "+1", "feed": "XAUUSD.DERIV"},
        )
    # A note that is not a refusal. The `notes` table has several producers -
    # the ladder writes `promotion` and `risk/holdings` writes `book` - and a
    # refusal tally that counted them would report declines nobody made.
    writer.add_note(
        ts=int((START + 1) * NANOS),
        actor="node.ladder",
        kind="promotion",
        title="promoted Bands-GOLD_BND",
        rationale="passed its gate",
        context={"candidate": "Bands-GOLD_BND"},
    )
    writer.close()
    return path


# ------------------------------------------------------------------ the scoring


def test_the_page_scores_with_the_records_own_totals_and_nothing_else(desk):
    """Every figure on a row must be the property `record.Totals` computes.

    Fails if `_group_view` starts deriving one - a mean R the page computed
    from a profit column, say - which is how the dashboard and the record come
    to print different numbers for the same trades and both look right.
    """
    found = record.trades(desk)
    overall, by_strategy, by_feed = data.groups(found)
    pooled = record.totals(found)

    assert overall.n == pooled.n == len(ROWS)
    assert overall.mean_r == pytest.approx(pooled.mean_r)
    assert overall.total_r == pytest.approx(pooled.total_r)

    row = data._group_view("overall", overall)
    assert row.count == pooled.n
    assert row.wins == pooled.won
    assert row.win_rate == pytest.approx(pooled.win_rate)
    assert row.mean_r == pytest.approx(pooled.mean_r)
    assert row.total_r == pytest.approx(pooled.total_r)
    assert row.median_seconds == pytest.approx(pooled.median_seconds)
    assert row.enough is pooled.comparable
    assert row.se_r == pytest.approx(pooled.se_r)
    assert row.verdict == pooled.verdict()

    # And the buckets partition the trades rather than filtering them.
    assert sum(group.n for group in by_strategy.values()) == len(ROWS)
    assert sum(group.n for group in by_feed.values()) == len(ROWS)
    assert set(by_strategy) == {strategy for _r, strategy, *_ in ROWS}


def test_a_trade_the_rule_sized_flat_still_appears(desk):
    """**Counted with no R, not dropped.** Six of the eight rules ship
    `risk=0.0`, so they write no `risk_money` tag and there is no denominator
    for an R. A reader that skipped those trades would hide every one of them
    from the page - and a page with nothing on it reads as a desk that has not
    traded, which is a different claim."""
    found = data.overview(desk)
    assert found.overall.count == len(ROWS)
    flat = next(trade for trade in found.trades if trade.feed == "BTCUSD.DERIV")
    assert flat.risk_money == 0.0
    assert flat.r == 0.0
    assert flat.profit == pytest.approx(13.5)


def test_a_trades_prices_come_off_the_same_row_as_its_profit(desk):
    """**There is no second read to go wrong.** The position carries the venue's
    own open and close averages beside its realised profit, so a marker is
    drawn from the row that was scored rather than from a lookup keyed on a
    timestamp - which is what the pairing this replaced had to do."""
    found = data.overview(desk)
    for trade in found.trades:
        assert trade.entry_price is not None
        assert trade.exit_price is not None
        assert trade.closed > trade.opened

    marks = data.markers(found.trades, "xauusd", "5m")
    assert [mark.kind for mark in marks].count("entry") == 3, "three gold trades"
    assert all(mark.time % data.SECONDS["5m"] == 0 for mark in marks)


def test_markers_match_a_feed_by_its_symbol_as_well_as_its_instrument_id(desk):
    """The two records name a feed differently and neither is wrong: the mirror
    holds `SYMBOL.VENUE` and a bar catalogue's directories carry the symbol
    alone. Matching strictly drew no markers at all."""
    found = data.overview(desk)
    assert data.markers(found.trades, "XAUUSD.DERIV", "5m")
    assert data.markers(found.trades, "xauusd", "5m")
    assert data.markers(found.trades, "eurusd", "5m") == []


# ----------------------------------------------------------------- the refusals


def test_the_windowed_tally_agrees_with_the_sql_one_over_the_whole_record(desk):
    """`data.declines` has two paths - delegate to `record.declines`, or count
    the same key in Python over a time filter - and nothing else would notice
    if the hand-written one started reading a different key or missing the last
    note. A window that reaches past both ends has to produce the same tally."""
    assert data.declines(desk) == {"unsized": 2, "no_room_to_rest": 1}
    windowed = data.declines(desk, since=START - 1, until=START + 100_000)
    assert windowed == record.declines(desk)


def test_a_window_that_excludes_a_refusal_drops_exactly_that_one(desk):
    """The control for the test above: the window has to be able to exclude.

    Without this, a `declines` that ignored its window entirely would pass the
    agreement test and look correct.
    """
    assert data.declines(desk, since=START + 7200) == {"unsized": 1, "no_room_to_rest": 1}


def test_only_a_refusal_is_counted_as_one(desk):
    """The `notes` table has several producers - a rule's refusal, the ladder's
    promotions, `risk/holdings`' book decisions - and they are told apart by
    `kind` alone. A tally that counted them all would report declines nobody
    made, on a panel whose whole job is to say what the desk turned down."""
    assert sum(data.declines(desk).values()) == len(REFUSALS)
    assert sum(data.declines(desk, since=0.0).values()) == len(REFUSALS)
    kinds = {note["kind"] for note in record.notes(desk)}
    assert kinds == {"refusal", "promotion"}, "the fixture holds both"


# ----------------------------------------------------------------- the activity


def test_activity_reports_what_was_taken_and_what_was_declined(desk):
    """The question "why did nothing trade" is about both halves.

    The broker knows what filled; only this record knows what a rule wanted
    and was refused, and under which check. A panel showing one without the
    other cannot answer it.
    """
    found = data.activity(desk, hours=24 * 365 * 100)
    assert found.taken == len(ROWS)
    assert found.refused == len(REFUSALS)
    assert found.age is not None
    assert [gate.gate for gate in found.gates] == ["unsized", "no_room_to_rest"]
    assert {event.kind for event in found.recent} == {"taken", "closed", "refused"}
    bands = next(pulse for pulse in found.strategies if pulse.strategy == "Bands-GOLD_BND")
    assert bands.taken == 2
    assert bands.refused == len(REFUSALS)


def test_an_empty_window_still_says_how_stale_the_record_is(desk):
    """**Freshness is a field, not a vibe.** An empty window over a live desk
    and an empty window over a dead one look identical unless the age is
    measured against the newest thing in the whole record rather than against
    the newest thing inside the window."""
    found = data.activity(desk, hours=0.001)
    assert found.taken == 0
    assert found.refused == 0
    assert found.age is not None
    assert found.age > 0.0


# ------------------------------------------------------------- the import graph


def test_the_dashboard_imports_no_adapter_and_no_node():
    """Nothing the API imports is a route to a broker.

    The service reads the cache mirror through `node/api/record.py`;
    `strategies` re-exports the desks, so `Strategy` classes are in memory, but
    an order needs a node with an execution client registered. If an import
    under `adapters/` or `node/` ever appears in this service, this fails
    before anybody deploys a dashboard that can trade.

    In a subprocess because `sys.modules` in the test process holds whatever
    the rest of the suite has already imported, and asserting against that
    would pass or fail on test ordering rather than on this import graph.

    **The API lives at `node/api/` since 2026-12-11, so its own package is
    excluded from the node half of this check.** Matching the prefix alone
    made the test fail on five of its own modules while the thing it protects
    was untouched: `node/__init__.py` is one line, so importing the API brings
    the `node` namespace and no node code, and the adapters list stayed empty.
    Narrowing it to node modules *other than* the API keeps the rule that
    matters - no route to a broker - and drops the one that was only about
    where the files sit.
    """
    probe = (
        "import sys; import till_infinity.node.api.main;"
        " api = 'till_infinity.node.api';"
        " print([m for m in sys.modules if '.adapters' in m"
        "        or ('.node' in m and not m.startswith(api) and m != 'till_infinity.node')])"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    if done.returncode and "fastapi" in done.stderr:
        pytest.skip("fastapi is not installed; `uv sync --extra dashboard`")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]", done.stdout


def _guard():
    """`till_infinity.node.api.main`, or a skip when the optional extra is not installed."""
    pytest.importorskip("fastapi", reason="`uv sync --extra dashboard` installs it")
    from till_infinity.node.api import main

    return main


def _request(peer: str | None, token: str = ""):
    """A request that claims to arrive from `peer`, carrying `token` if given."""
    from starlette.requests import Request

    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/overview",
            "headers": headers,
            "client": (peer, 54321) if peer else None,
        }
    )


@pytest.mark.parametrize("peer", ["127.0.0.1", "127.1.2.3", "::1", "::ffff:127.0.0.1"])
def test_a_local_connection_is_served_without_a_token(peer):
    """The ordinary case: one operator, one laptop, no secret to manage.

    Fails if the loopback set stops covering an address a local connection
    actually arrives as - `::ffff:127.0.0.1` on a dual-stack listener, or
    anything in 127/8 - which would lock the operator out of their own
    dashboard with a 403 that reads like a bug in the browser.
    """
    main = _guard()
    main.guard(_request(peer))


@pytest.mark.parametrize("peer", ["10.0.0.4", "192.168.1.9", "203.0.113.7", None])
def test_a_connection_from_elsewhere_is_refused_without_a_token(peer):
    """Including `None`, which is the one that was wrong.

    `LOOPBACK` contained `""` and `"localhost"`, and a request with no peer
    address - a Unix socket, or a transport that reports none - produced `""`
    and read as local. A UDS deployment with no token would have served a live
    account's positions to anyone who could reach the socket. A peer address is
    never a hostname and never empty, so neither belongs in that set.
    """
    main = _guard()
    with pytest.raises(main.HTTPException) as raised:
        main.guard(_request(peer))
    assert raised.value.status_code == 403


def test_a_token_is_required_from_every_caller_once_it_is_set(monkeypatch):
    """With a token, locality stops being the question.

    A local caller with the wrong token is refused and a remote caller with the
    right one is served: the token is the check, not a second opinion on top of
    the address. Fails if either half starts short-circuiting on `_local`.
    """
    main = _guard()
    monkeypatch.setattr(main, "TOKEN", "a-shared-secret")

    with pytest.raises(main.HTTPException) as raised:
        main.guard(_request("127.0.0.1"))
    assert raised.value.status_code == 401

    with pytest.raises(main.HTTPException) as raised:
        main.guard(_request("127.0.0.1", token="wrong"))
    assert raised.value.status_code == 401

    main.guard(_request("203.0.113.7", token="a-shared-secret"))


# ------------------------------------------------------------------- the health


def test_health_reads_counts_and_never_the_trades(desk, monkeypatch):
    """**The healthcheck polls this every 60 seconds, so nothing it asks may
    scan.** A `GROUP BY` over an unindexed table ran on that loop beside the
    desk, on the desk's own disk, and each probe timed out at 15s while the
    query it had abandoned kept reading. Four counts off primary keys is the
    whole of what this endpoint asks the record."""
    monkeypatch.setenv("TILL_JOURNAL_DB", str(desk))

    def refuse(*_args, **_kwargs):
        raise AssertionError("health read every trade")

    monkeypatch.setattr(record, "trades", refuse)
    monkeypatch.setattr(record, "taken", refuse)
    found = data.health()

    assert found.trades == len(ROWS)
    assert found.counts["orders"] == len(ROWS)
    assert found.counts["closed"] == len(ROWS)
    assert found.message == ""
    assert found.sources[0].name == "record"


def test_health_says_what_is_recorded_when_nothing_has_closed(tmp_path, monkeypatch):
    """A record holding orders and no closed position is a different problem
    from a missing file, and saying which is the whole job of this field. An
    empty page over a desk that has placed two hundred orders and closed none
    is a desk whose positions are all still open; an empty page over a record
    with nothing in it is a path pointed at the wrong file."""
    path = tmp_path / "desk.db"
    SqlCacheStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute(
            POSITION,
            (
                "P-open",
                "XAUUSD.DERIV",
                "Bands-GOLD_BND",
                "LONG",
                1.0,
                100.0,
                None,
                0.0,
                1,
                "O-open",
                None,
                int(START * NANOS),
                0,
                None,
            ),
        )
    monkeypatch.setenv("TILL_JOURNAL_DB", str(path))

    found = data.health()

    assert found.trades == 0
    assert found.counts["positions"] == 1
    assert "none of them closed" in found.message


def test_a_missing_record_is_named_rather_than_read_as_an_idle_desk(tmp_path, monkeypatch):
    """A wrong path must not read as a desk that has done nothing."""
    monkeypatch.setenv("TILL_JOURNAL_DB", str(tmp_path / "absent.db"))

    found = data.health()

    assert found.counts == {}
    assert "No record at" in found.message
    assert not found.sources[0].present
