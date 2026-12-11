"""The journal and the Nautilus cache share one SQLite file.

Two stores meant two write-ahead logs and two checkpointers competing for two
cores with the live desk. One file is one log to drain and one
`journal_size_limit` to honour - the cap `utils/db.py` documents as the fix
after a 13.07 GB log beside a 29.5 GB database took the desk out for a day.

The fold is safe on the write side because the writes do not overlap - the
journal owns `entries`, the cache owns `orders`, `positions`, `accounts` and
`objects`, and SQLite serialises writers within a file. **What it broke is the
read side**, and that is most of what this file tests: the API cached its
reads against the journal file's mtime, on the argument that an append-only
file which has not changed cannot have a different answer in it. Sharing the
file made every order event bump that mtime, so a dashboard left open would
have re-read the whole journal on each one.
"""

from __future__ import annotations

import sqlite3

import pytest

from till_infinity.journal import Kind, watermark
from till_infinity.journal.models import Entry
from till_infinity.journal.store import Journal
from till_infinity.node.persistence.store import SqlCacheStore
from till_infinity.utils import db as shared_db


@pytest.fixture
def shared(tmp_path):
    """One file, both stores, in the order the desk opens them."""
    path = tmp_path / "desk.db"
    cache = SqlCacheStore(path)
    book = Journal(path)
    book.connect()
    yield path, cache, book
    book.shut()
    cache.close()


def entry(**kw):
    fields = {"title": "a row", "kind": Kind.DECISION, "actor": "test"}
    fields.update(kw)
    return Entry(**fields)


def test_both_schemas_live_in_one_file(shared):
    path, _cache, _book = shared
    with sqlite3.connect(path) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    for table in ("entries", "orders", "positions", "accounts", "objects"):
        assert table in tables, f"{table} is missing from the shared file"


def test_there_is_one_write_ahead_log(shared):
    """The point of the fold. Two files meant two logs and two checkpointers."""
    path, _cache, book = shared
    book.append([entry()])
    logs = list(path.parent.glob("*-wal"))
    assert len(logs) == 1, f"expected one write-ahead log, found {[p.name for p in logs]}"
    assert logs[0].name.startswith(path.name)


def test_the_cache_store_gets_the_wal_cap(shared):
    """**The defect the fold exposed.** This store opened its own connection
    with `journal_mode=WAL` and nothing else, leaving it the one SQLite file
    here without a `journal_size_limit`. Going through `utils.db.connect` is
    what fixes it, so the test is that the limit is actually set rather than
    that the call looks right."""
    _path, cache, _book = shared
    limit = cache.db.execute("PRAGMA journal_size_limit").fetchone()[0]
    assert limit == shared_db.WAL_LIMIT, (
        f"journal_size_limit is {limit}, not the documented cap {shared_db.WAL_LIMIT}"
    )
    mode = cache.db.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_the_stamp_moves_when_the_journal_grows(shared):
    path, _cache, book = shared
    before = watermark(path)
    book.append([entry()])
    after = watermark(path)
    assert after > before, "an appended entry must change the stamp"


def test_the_stamp_does_not_move_when_only_the_cache_writes(shared):
    """**The whole reason the stamp is not the mtime.** An order event touches
    the shared file; it does not add a journal entry, so a reader's cached
    answer is still correct and must not be thrown away. On a two-core box
    re-reading a hundred thousand rows per order event is the opposite of the
    win the fold was for."""
    path, cache, book = shared
    book.append([entry()])
    before = watermark(path)

    cache.add("some-key", b"{}")
    cache.db.commit()

    assert watermark(path) == before, (
        "a cache write changed the journal's stamp; the read cache would be "
        "thrown away on every order event"
    )


def test_a_checkpoint_moves_the_mtime_so_the_old_stamp_would_have_broken(shared):
    """The positive control for the test above, and it corrected the claim it
    was written to prove.

    The first version asserted that fifty cache writes move the file's mtime.
    They do not, and the control failing is what found it: **in WAL mode a
    write lands in the `-wal` file and only a checkpoint touches the main
    database.** Measured, the mtime first moves at around 2,000 writes of this
    size, when the autocheckpoint at 1,000 pages drains the log.

    So the regression the fold would have caused is periodic rather than
    per-event - the journal's read cache thrown away on every cache
    checkpoint, which under a live desk's order flow is often, and never
    because the journal gained a row. Still wrong, and `watermark` still the
    fix, but the mechanism is the checkpoint.

    The checkpoint is forced here rather than reached by volume, because a
    threshold in pages is not a number a test should depend on.
    """
    path, cache, book = shared
    book.append([entry()])
    stamp, was = watermark(path), path.stat().st_mtime_ns

    for i in range(200):
        cache.add(f"key-{i}", b'{"filler":' + b"0" * 256 + b"}")
    cache.db.commit()
    cache.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    assert path.stat().st_mtime_ns != was, (
        "a checkpoint of cache writes left the main file's mtime alone, so the "
        "premise of this change is wrong and `watermark` is unnecessary "
        "complexity - check before keeping it"
    )
    assert watermark(path) == stamp, (
        "the checkpoint changed the journal's stamp; `watermark` is not doing "
        "the job the mtime could not"
    )


def test_the_stamp_is_zero_before_anything_is_recorded(tmp_path):
    """A caller asking "has this changed" before the first write wants "no",
    not a `FileNotFoundError`."""
    assert watermark(tmp_path / "absent.db") == 0


def test_the_stamp_is_zero_when_only_the_cache_has_opened_the_file(tmp_path):
    """The file exists and has no `entries` table yet, because the cache store
    created it first. Not an error - nothing has been recorded."""
    path = tmp_path / "desk.db"
    cache = SqlCacheStore(path)
    try:
        assert watermark(path) == 0
    finally:
        cache.close()


def test_the_journal_and_the_cache_default_to_the_same_file():
    """The fold, as a claim about configuration rather than about a tmp_path."""
    from till_infinity.journal.store import DEFAULT_DB
    from till_infinity.node.persistence.actor import PersisterConfig

    assert DEFAULT_DB == shared_db.DEFAULT_DB
    assert PersisterConfig().path == shared_db.DEFAULT_DB
