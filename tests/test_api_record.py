"""Closed trades read back out of the cache mirror.

The dashboard's numbers come from here, so these tests are about the join: an
entry order carries what the rule risked, the position carries what the venue
paid, and an R needs both. Written against the real `SqlCacheStore` schema
rather than a hand-built table, so a column rename fails here.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from till_infinity.node.api import record
from till_infinity.node.persistence.store import SqlCacheStore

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

SECOND = 1_000_000_000


@pytest.fixture
def store(tmp_path: Path) -> Path:
    """An empty database with the schema the node actually writes."""
    path = tmp_path / "desk.db"
    SqlCacheStore(path).close()
    return path


def _trade(
    path: Path,
    *,
    pid: str = "P-1",
    oid: str = "O-1",
    rule: str = "bands",
    feed: str = "GOLD.DERIV",
    strategy: str = "Bands-GOLD_BND",
    tags: list[str] | None = None,
    pnl: float = 125.0,
    opened: int = SECOND,
    closed: int = 61 * SECOND,
    is_open: int = 0,
    opening: str | None = None,
) -> None:
    """One entry order and the position it opened."""
    if tags is None:
        tags = [f"rule={rule}", "side=+1", "risk_money=250.0", "mode=reject"]
    with sqlite3.connect(path) as db:
        db.execute(
            ORDER,
            (
                oid,
                feed,
                strategy,
                "BUY",
                "MARKET",
                1.0,
                1.0,
                4000.0,
                "FILLED",
                json.dumps(tags),
                pid,
                opened,
                opened,
                None,
            ),
        )
        db.execute(
            POSITION,
            (
                pid,
                feed,
                strategy,
                "LONG",
                1.0,
                4000.0,
                4125.0,
                pnl,
                is_open,
                oid if opening is None else opening,
                "O-X",
                opened,
                closed,
                None,
            ),
        )


# ----------------------------------------------------------------- the join


def test_an_r_needs_both_sides_of_the_join(store: Path) -> None:
    """**The whole point of the store carrying `position_id`.**

    `risk_money` is a tag on the entry order and `realized_pnl` is on the
    position. Neither side knows the other's number: the venue knows nothing
    of our sizing, and the rule knows nothing of the fill.
    """
    _trade(store, pnl=125.0)
    found = record.trades(store)
    assert len(found) == 1
    assert found[0].profit == pytest.approx(125.0), "the venue's accounting"
    assert found[0].risk_money == pytest.approx(250.0), "the rule's intent"
    assert found[0].r == pytest.approx(0.5), "125 over 250"


def test_a_trade_carries_what_the_rule_meant_by_it(store: Path) -> None:
    """The decision tags, so a trade can be grouped by rule rather than class."""
    _trade(
        store,
        tags=[
            "rule=origins",
            "side=-1",
            "risk_money=100.0",
            "mode=flip",
            "why=trap",
            "stop_vol=3.0",
            "level=4012.5",
        ],
    )
    got = record.trades(store)[0]
    assert got.rule == "origins"
    assert got.mode == "flip"
    assert got.reason == "trap"
    assert got.stop_vol == pytest.approx(3.0)
    assert got.level == pytest.approx(4012.5)


def test_an_open_position_is_not_a_trade(store: Path) -> None:
    """A trade is closed. An open one has no realised result to report."""
    _trade(store, is_open=1)
    assert record.trades(store) == []


def test_a_position_whose_order_is_missing_still_counts(store: Path) -> None:
    """**A left join, because the profit is real either way.**

    If the mirror never saw the opening order the intent is unknown, but the
    money moved. Dropping the row would understate what the desk did.
    """
    _trade(store, opening="O-NEVER-SEEN")
    found = record.trades(store)
    assert len(found) == 1
    assert found[0].profit == pytest.approx(125.0)
    assert found[0].risk_money == 0.0
    assert found[0].r == 0.0, "no risk recorded is not a zero-risk trade"


def test_a_flat_sized_trade_reports_no_r(store: Path) -> None:
    """Six of the eight rules ship `risk=0.0`, so `quantity_for` uses the flat
    `trade_size` and writes no `risk_money`. That must read as absent."""
    _trade(store, tags=["rule=zones", "side=+1"])
    got = record.trades(store)[0]
    assert got.risk_money == 0.0
    assert got.r == 0.0


# -------------------------------------------------------------------- counts


def test_totals_weight_by_risk_and_not_by_trade(store: Path) -> None:
    """**Total profit over total risk, not the mean of per-trade R.** A trade
    sized at a tenth the risk must not count equally with one at full."""
    _trade(store, pid="P-1", oid="O-1", pnl=100.0, tags=["rule=bands", "risk_money=100.0"])
    _trade(store, pid="P-2", oid="O-2", pnl=-50.0, tags=["rule=bands", "risk_money=1000.0"])
    got = record.totals(record.trades(store))
    assert got.n == 2
    assert got.won == 1
    assert got.win_rate == pytest.approx(0.5)
    assert got.r == pytest.approx(50.0 / 1100.0), "pooled, not the mean of 1.0 and -0.05"


def test_a_book_is_grouped_by_rule(store: Path) -> None:
    """So a rule can be judged marginally rather than inside one total."""
    _trade(store, pid="P-1", oid="O-1", tags=["rule=bands", "risk_money=250.0"])
    _trade(store, pid="P-2", oid="O-2", tags=["rule=zones", "risk_money=250.0"])
    got = record.by_rule(record.trades(store))
    assert sorted(got) == ["bands", "zones"]
    assert all(each.n == 1 for each in got.values())


def test_too_few_trades_is_reported_but_not_comparable(store: Path) -> None:
    """`ENOUGH` is the floor two win rates can be told apart above."""
    _trade(store)
    assert record.totals(record.trades(store)).comparable is False


# ------------------------------------------------------------- what is absent


def test_declines_are_empty_because_a_refusal_writes_no_order(store: Path) -> None:
    """**Empty rather than absent, and never fabricated.**

    A refused trade produces no order and no position, so this store cannot
    hold one. An empty count reads as "not recorded"; a made-up one would read
    as "none happened", which is the opposite of the truth.
    """
    _trade(store)
    assert record.declines(store) == {}


def test_a_summary_says_how_much_is_recorded(store: Path) -> None:
    _trade(store, pid="P-1", oid="O-1")
    _trade(store, pid="P-2", oid="O-2", is_open=1)
    got = record.summary(store)
    assert got["orders"] == 2
    assert got["positions"] == 2
    assert got["closed"] == 1


# -------------------------------------------------------------- reading safely


def test_the_dashboard_cannot_write(store: Path) -> None:
    """**A read-only connection, so a browser cannot corrupt the desk.**"""
    with record.read_only(store) as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM positions")


def test_a_wrong_path_is_an_error_and_not_an_empty_desk(tmp_path: Path) -> None:
    """`mode=ro` refuses to create the file, so a typo cannot read as a desk
    that has done nothing."""
    with pytest.raises(sqlite3.OperationalError):
        record.read_only(tmp_path / "absent.db")


def test_an_unreadable_store_reads_as_no_trades(tmp_path: Path) -> None:
    """The dashboard degrades rather than erroring: a missing database is a
    panel with nothing in it, not a 500."""
    assert record.trades(tmp_path / "absent.db") == []
    assert record.summary(tmp_path / "absent.db")["orders"] == 0


def test_unparseable_tags_do_not_lose_the_trade(store: Path) -> None:
    """Tags are written by this repo, but a hand-edited row must not take a
    real position's profit out of the total."""
    with sqlite3.connect(store) as db:
        db.execute(
            ORDER,
            (
                "O-1",
                "GOLD.DERIV",
                "S",
                "BUY",
                "MARKET",
                1.0,
                1.0,
                4000.0,
                "FILLED",
                "not json",
                "P-1",
                0,
                0,
                None,
            ),
        )
        db.execute(
            POSITION,
            (
                "P-1",
                "GOLD.DERIV",
                "S",
                "LONG",
                1.0,
                4000.0,
                4125.0,
                125.0,
                0,
                "O-1",
                "O-X",
                0,
                SECOND,
                None,
            ),
        )
    found = record.trades(store)
    assert len(found) == 1
    assert found[0].profit == pytest.approx(125.0)
    assert found[0].rule == ""
