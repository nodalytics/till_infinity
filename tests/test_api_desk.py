"""`/api/venues`: each venue's account, day, open positions and desks, from the record.

Written with the production `SqlCacheStore` schema. Two venues share one record,
which is how the node runs them, so every per-venue figure here could be read off
the wrong venue's rows if the split were wrong.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import sqlite3

import pytest

from till_infinity.node.api import desk
from till_infinity.node.persistence.persister import record_start
from till_infinity.node.persistence.store import SqlCacheStore

NOW = dt.datetime(2026, 12, 24, 15, 0, tzinfo=dt.UTC).timestamp()
MIDNIGHT = dt.datetime(2026, 12, 24, tzinfo=dt.UTC).timestamp()
NANOS = 1_000_000_000
LOGIN = "DERIV-90817263"

ORDER = (
    "INSERT INTO orders (client_order_id, instrument_id, strategy_id, side, order_type,"
    " quantity, filled_qty, avg_px, status, tags, position_id, ts_init, ts_last, raw)"
    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)
POSITION = (
    "INSERT INTO positions (position_id, instrument_id, strategy_id, side, quantity,"
    " avg_px_open, avg_px_close, realized_pnl, is_open, opening_order_id, closing_order_id,"
    " ts_opened, ts_closed, raw) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)
ACCOUNT = (
    "INSERT INTO accounts (account_id, ts_event, currency, total, free, locked, raw)"
    " VALUES (?,?,?,?,?,?,NULL)"
)

BANDS = "Bands-cryBTCUSD_BND_3m_BYBIT"
DERIV = "Bands-JD75_BND_5m_DERIV"


def _ns(at: float) -> int:
    return int(at * NANOS)


def _stop(db, oid, instrument, strategy, status, trigger, emulation, position=None):
    raw = json.dumps({"trigger_price": str(trigger), "emulation_trigger": emulation})
    db.execute(
        ORDER,
        (oid, instrument, strategy, "SELL", "STOP_MARKET", 1.0, 0.0, None, status, "[]",
         position, _ns(NOW - 60), _ns(NOW - 60), raw),
    )  # fmt: skip


@pytest.fixture
def record(tmp_path):
    path = tmp_path / "desk.db"
    SqlCacheStore(path).close()
    with sqlite3.connect(path) as db:
        # Cash before midnight is the base of today's limit; the later row is the balance now.
        db.execute(ACCOUNT, (LOGIN, _ns(MIDNIGHT - 600), "USD", 10_000.0, 10_000.0, 0.0))
        db.execute(ACCOUNT, (LOGIN, _ns(NOW - 30), "USD", 9_400.0, 9_300.0, 100.0))
        db.execute(ACCOUNT, ("BYBIT-UNIFIED", _ns(MIDNIGHT - 900), "USDT", 1_000.0, 1_000.0, 0.0))
        db.execute(ACCOUNT, ("BYBIT-UNIFIED", _ns(NOW - 20), "USDT", 980.0, 900.0, 80.0))
        db.execute(ACCOUNT, ("BYBIT-UNIFIED", _ns(NOW - 20), "BTC", 0.001, 0.001, 0.0))

        closed = [
            ("P-Y", "JD75.DERIV", DERIV, -900.0, MIDNIGHT - 3600),
            ("P-1", "JD75.DERIV", DERIV, -400.0, NOW - 7200),
            ("P-2", "JD75.DERIV", DERIV, -200.0, NOW - 3600),
            ("P-3", "BTCUSDT.BYBIT", BANDS, 5.0, NOW - 1800),
        ]
        for pid, instrument, strategy, pnl, at in closed:
            db.execute(
                POSITION,
                (pid, instrument, strategy, "LONG", 1.0, 1.0, 1.0, pnl, 0, None, None,
                 _ns(at - 600), _ns(at), None),
            )  # fmt: skip

        db.execute(
            ORDER,
            ("O-B", "BTCUSDT.BYBIT", BANDS, "BUY", "MARKET", 0.001, 0.001, 95_000.0, "FILLED",
             json.dumps(["rule=bands", "side=+1"]), "P-B", _ns(NOW - 300), _ns(NOW - 300), None),
        )  # fmt: skip
        open_rows = [
            ("P-B", "BTCUSDT.BYBIT", BANDS, 0.001, 95_000.0, "O-B"),
            ("P-D", "JD75.DERIV", DERIV, 1.0, 1.0, None),
            ("JD75.DERIV-EXTERNAL", "JD75.DERIV", "EXTERNAL", 1.0, 1.0, None),
        ]
        for pid, instrument, strategy, quantity, entry, opener in open_rows:
            db.execute(
                POSITION,
                (pid, instrument, strategy, "LONG", quantity, entry, None, 0.0, 1, opener, None,
                 _ns(NOW - 300), None, None),
            )  # fmt: skip
        _stop(db, "S-B", "BTCUSDT.BYBIT", BANDS, "EMULATED", 93_500.0, "BID_ASK")
        _stop(db, "S-D", "JD75.DERIV", DERIV, "ACCEPTED", 0.8, "NO_TRIGGER", position="P-D")
        _stop(db, "S-X", "JD75.DERIV", "EXTERNAL", "CANCELED", 0.7, "NO_TRIGGER")

    store = SqlCacheStore(path)
    # The node started an hour ago; every open row above changed after that.
    record_start(store, [], _ns(NOW - 3600), "CachePersister")
    store.add_note(
        ts=_ns(NOW - 100),
        actor=BANDS,
        kind="refusal",
        title="bands declined",
        rationale="spread",
        context={"rule": "bands", "why": "spread", "feed": "ETHUSDT.BYBIT"},
    )
    store.add(
        desk.GUARD_KEY,
        json.dumps({"day": "2026-12-24", "realised": -600.0, "halted": "down 600"}).encode(),
        kind="risk",
    )
    store.close()
    return path


def _venue(found, name):
    return next(v for v in found.venues if v.name == name)


def test_each_venue_reads_only_its_own_accounts_and_closes(record, monkeypatch):
    """Two venues in one record: a split by the wrong key would mix USD and USDT figures."""
    monkeypatch.setenv("TRADING_DAILY_LOSS_FRACTION", "0.05")
    found = desk.venues(record, now=NOW)
    deriv, bybit = _venue(found, "DERIV"), _venue(found, "BYBIT")

    assert [b.currency for b in deriv.balances] == ["USD"]
    assert deriv.balances[0].total == 9_400.0
    assert {b.currency for b in bybit.balances} == {"BTC", "USDT"}
    assert bybit.day.currency == "USDT", "a coin held on spot is not the cash P&L is stated in"
    assert deriv.day.realised == -600.0
    assert deriv.day.closed == 2
    assert bybit.day.realised == 5.0
    assert bybit.day.won == 1


def test_the_limit_is_a_fraction_of_cash_at_the_utc_midnight(record, monkeypatch):
    """-600 against 5% of the 10,000 held at midnight is past the 500 limit; Bybit is not.

    The close before midnight (-900) is the control: counted, the day would read -1,500.
    """
    monkeypatch.setenv("TRADING_DAILY_LOSS_FRACTION", "0.05")
    found = desk.venues(record, now=NOW)
    deriv, bybit = _venue(found, "DERIV").day, _venue(found, "BYBIT").day

    assert deriv.opening == 10_000.0
    assert deriv.limit == pytest.approx(500.0)
    assert deriv.used == pytest.approx(1.2)
    assert deriv.breached
    assert bybit.limit == pytest.approx(50.0)
    assert not bybit.breached


def test_an_unconfigured_limit_is_absent_rather_than_the_desks_default(record, monkeypatch):
    """The dashboard's container is not given the desk's settings, so no number is guessed."""
    monkeypatch.delenv("TRADING_DAILY_LOSS_FRACTION", raising=False)
    day = _venue(desk.venues(record, now=NOW), "DERIV").day
    assert day.fraction is None
    assert day.limit is None
    assert not day.breached


def test_a_stop_is_found_and_says_who_holds_it(record):
    """Emulated stops live in the node, so they must read as protection and be named as such.

    The canceled stop on the external position is the control: it must not count.
    """
    found = desk.venues(record, now=NOW)
    held = {p.position_id: p for v in found.venues for p in v.positions}

    assert held["P-B"].stop == 93_500.0
    assert held["P-B"].stop_held == "emulated"
    assert held["P-B"].rule == "bands"
    assert held["P-D"].stop == 0.8
    assert held["P-D"].stop_held == "venue"
    assert held["JD75.DERIV-EXTERNAL"].stop is None
    assert held["JD75.DERIV-EXTERNAL"].stop_held == ""


def test_a_position_no_strategy_opened_is_marked_external(record):
    """A phantom the engine invented must not read as one of a rule's trades."""
    held = {p.position_id: p for v in desk.venues(record, now=NOW).venues for p in v.positions}
    assert held["JD75.DERIV-EXTERNAL"].external
    assert not held["P-D"].external


def test_desks_are_listed_under_the_venue_they_trade(record):
    """A refusal on Bybit puts its desk under Bybit; a holder with no activity still appears."""
    found = desk.venues(record, now=NOW)
    bybit = {d.strategy: d for d in _venue(found, "BYBIT").desks}
    deriv = {d.strategy: d for d in _venue(found, "DERIV").desks}
    assert bybit[BANDS].refused == 1
    assert bybit[BANDS].open == 1
    assert BANDS not in deriv
    assert deriv["EXTERNAL"].open == 1


def test_the_guard_state_is_read_and_a_stale_day_carries_no_halt(record):
    """Yesterday's halt is lifted by `Guard.roll`, so it must not show as in force today."""
    today = desk.venues(record, now=NOW).guard
    assert today.present
    assert today.current
    assert today.halted == "down 600"
    tomorrow = desk.venues(record, now=NOW + 86_400).guard
    assert tomorrow.present
    assert not tomorrow.current
    assert tomorrow.halted == ""


def test_no_account_identifier_is_served(record):
    """An account id carries the login on some venues; only the venue name leaves."""
    found = desk.venues(record, now=NOW)
    text = json.dumps(dataclasses.asdict(found))
    assert "90817263" not in text
    assert "UNIFIED" not in text
    assert "DERIV" in text, "control: the venue itself is served"


def test_a_missing_record_says_so(tmp_path):
    found = desk.venues(tmp_path / "absent.db", now=NOW)
    assert found.venues == []
    assert "No record" in found.message


def test_a_deriv_only_account_is_served_with_its_own_balance(tmp_path):
    """The cash tile showed the MT5 terminal's account as the desk's; Deriv reads its own."""
    path = tmp_path / "deriv.db"
    SqlCacheStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute(ACCOUNT, ("DERIV-001", _ns(NOW - 10), "USD", 2_530.0, 2_480.0, 50.0))
    found = desk.venues(path, now=NOW)
    assert [v.name for v in found.venues] == ["DERIV"]
    assert found.venues[0].balances[0].total == 2_530.0


def test_an_mt5_account_beside_deriv_stays_a_separate_venue(record):
    """Control for the test above: with MT5 present, neither balance absorbs the other."""
    with sqlite3.connect(record) as db:
        db.execute(ACCOUNT, ("MT5-5550001", _ns(NOW - 10), "USD", 100_000.0, 100_000.0, 0.0))
    found = desk.venues(record, now=NOW)
    assert _venue(found, "MT5").balances[0].total == 100_000.0
    assert _venue(found, "DERIV").balances[0].total == 9_400.0


class _Held:
    """A position the way `record_start` reads it: an id, and what `add_position` writes."""

    def __init__(self, pid, opened):
        self.id = pid
        self.instrument_id = "R_100.DERIV"
        self.strategy_id = "Bands-R_100_BND_3m_DERIV"
        self.side = "LONG"
        self.quantity = 1.0
        self.avg_px_open = 1.0
        self.avg_px_close = None
        self.realized_pnl = 0.0
        self.is_open = True
        self.opening_order_id = None
        self.closing_order_id = None
        self.ts_opened = opened
        self.ts_closed = None


def _restarted(tmp_path, held):
    """A record with two rows opened before a restart and one after, none closed."""
    path = tmp_path / "restart.db"
    SqlCacheStore(path).close()
    with sqlite3.connect(path) as db:
        for pid, at in (("P-OLD", NOW - 7200), ("P-KEPT", NOW - 7200), ("P-NEW", NOW - 60)):
            db.execute(
                POSITION,
                (pid, "R_100.DERIV", "Bands-R_100_BND_3m", "LONG", 1.0, 1.0, None, 0.0, 1,
                 None, None, _ns(at), None, json.dumps({"ts_last": _ns(at)})),
            )  # fmt: skip
    store = SqlCacheStore(path)
    record_start(store, held, _ns(NOW - 3600), "CachePersister")
    store.close()
    return path


def test_a_position_from_before_the_last_start_with_no_close_reads_stale(tmp_path):
    """The 64 phantom Deriv rows: open in the record, untouched since a restart, not held.

    P-NEW, opened after the start, is the control and reads open.
    """
    found = desk.venues(_restarted(tmp_path, []), now=NOW)
    deriv = _venue(found, "DERIV")
    assert [p.position_id for p in deriv.positions] == ["P-NEW"]
    assert sorted(p.position_id for p in deriv.stale) == ["P-KEPT", "P-OLD"]
    assert found.started == pytest.approx(NOW - 3600)


def test_a_position_the_cache_held_at_start_reads_open(tmp_path):
    """Reconciliation runs before the persister starts, so the start note is what vouches for it."""
    kept = _Held("P-KEPT", _ns(NOW - 7200))
    deriv = _venue(desk.venues(_restarted(tmp_path, [kept]), now=NOW), "DERIV")
    assert sorted(p.position_id for p in deriv.positions) == ["P-KEPT", "P-NEW"]
    assert [p.position_id for p in deriv.stale] == ["P-OLD"]


def test_with_no_start_recorded_nothing_is_counted_open(tmp_path):
    """Before the first start note the record cannot vouch for any row, so none is open."""
    path = _restarted(tmp_path, [])
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM notes WHERE kind = 'start'")
    found = desk.venues(path, now=NOW)
    deriv = _venue(found, "DERIV")
    assert deriv.positions == []
    assert len(deriv.stale) == 3
    assert found.started is None
