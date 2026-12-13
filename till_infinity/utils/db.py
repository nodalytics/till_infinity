"""Opening a SQLite file the way every store here already opens it.

`prices`, `news` and `journal` each carried these four lines, identical to the
character. Two of those stores survive the port - `journal/store.py` and
`adapters/news/store.py` - and both go through `connect`:

    sqlite3.connect(path, check_same_thread=False, timeout=30.0)
    PRAGMA journal_mode=WAL
    PRAGMA synchronous=NORMAL
    PRAGMA busy_timeout=10000

Identical is the argument for moving them. Three copies that agree today are
three copies that can disagree tomorrow, and the way that failure shows up -
one collector locking under load while its neighbour does not - is expensive
to trace back to a missing PRAGMA.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

#: The one SQLite file this desk's own stores share.
#:
#: **Two files were two write-ahead logs on a two-core box.** The journal and
#: the Nautilus cache each had their own database, their own WAL and their own
#: checkpointer, competing for the same two cores with the live desk. One file
#: is one log to drain and one `journal_size_limit` to honour.
#:
#: The fold is safe because the writes do not overlap: the journal owns
#: `entries`, the cache owns `orders`, `positions`, `accounts` and `objects`,
#: and SQLite serialises writers within a file. What it did break, and what had
#: to be fixed with it, is the API's read cache - see `node/api/main._stamp`.
DEFAULT_DB = ".data/desk.db"

#: Cap on the write-ahead log **file**, in bytes. 64 MiB.
#:
#: **Added 2026-09-23 after this cost the desk a day.** `prices.db-wal` reached **13.07 GB** beside
#: a 29.5 GB database, on a box with 3 GB of memory, and the prices service then died in a loop -
#: `OperationalError: database is locked`, a failing health check 157 times over - while
#: `structures` went 2.5 hours without a decision and `trading` over a day.
#:
#: **This limit is necessary and it is not sufficient. Corrected 2026-09-23, same day, after
#: measuring it on production rather than reasoning about it.** An earlier version of this comment
#: claimed the mechanism was purely cosmetic - that `wal_autocheckpoint` was doing its job and only
#: the *file* failed to shrink. That is wrong. After the reclaim took the database from 27.75 GiB to
#: 5.52 GiB, with this limit live in the deployed image, the log grew 83 -> 164 MB in fifteen
#: minutes and a hand checkpoint reported:
#:
#:     pragma wal_checkpoint(PASSIVE) -> (0, 41764, 11085)
#:
#: Read that as: not blocked (0), 41,764 frames in the log, **11,085 reclaimed**. Checkpoints are
#: completing only partially, so frames accumulate. And `journal_size_limit` truncates only after a
#: checkpoint reclaims the whole log - so while that is happening, the limit is inert. It cannot
#: cap a log that the checkpointer cannot drain.
#:
#: The cause of the partial drain is continuous read pressure: a passive checkpoint stops at the
#: oldest frame any live reader still needs, and the structures service read this database without
#: pause, so a new snapshot opened before the last was done with. That much is mechanism.
#: **What is not established** was whether it is a backfill-only condition.
#: **It is - measured the same evening.**
#: Sampling every two minutes for 45 minutes, the log climbed 173 -> 294 MB with the reclaim point
#: pinned at frame 11,085 the whole way, and then in a single sample:
#:
#:     21:32  wal=294MB  ckpt=0/74821/11085  journal 189.4 min stale
#:     21:34  wal= 64MB  ckpt=0/18/18        journal   0.2 min stale
#:
#: One cause, both symptoms. The service finished warming, the read pressure fell, the pinned
#: snapshot released, a checkpoint drained the whole log, and this limit truncated it to exactly
#: 64 MiB - where it stayed. So the limit is the fix; it cannot act until a checkpoint completes,
#: and during a cold backfill that can be three hours. **Expect a large log while anything is
#: backfilling against this file, and judge it only once that reader has caught up.**
#:
#: 64 MiB is large enough for a burst across thirty-odd symbols and several intervals, and small
#: enough that opening it costs nothing on a 3 GB box. It takes effect on the next checkpoint
#: rather than immediately, so an existing oversized WAL still has to be truncated once by hand.
WAL_LIMIT = 64 * 1024 * 1024

#: WAL so a reader never blocks the writer, NORMAL because a lost transaction
#: on a crash costs one bar and fsync-per-write costs every bar, a busy
#: timeout because several services share a disk and a lock held for a moment
#: should be waited on rather than raised over, and a size limit because
#: without one the log file only ever grows - see `WAL_LIMIT`.
PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA busy_timeout=10000",
    f"PRAGMA journal_size_limit={WAL_LIMIT}",
)


def connect(path: Path | str, *, timeout: float = 30.0) -> sqlite3.Connection:
    """A writable connection with the settled PRAGMAs applied.

    `check_same_thread=False` because every store here hands its connection
    between the loop and whatever thread it was given - Nautilus's executor, in
    the journal actor's case - and the alternative is a connection per call on a
    box with one disk.
    """
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=timeout)
    for pragma in PRAGMAS:
        conn.execute(pragma)
    return conn


def read_only(path: Path | str, *, timeout: float = 10.0) -> sqlite3.Connection:
    """A connection that cannot write, for anything analysing rather than collecting.

    Enforced at the driver rather than by remembering: a reader that can write
    is one stray statement away from being a writer, and these files are the
    evidence every measurement in `research/` is computed from.
    """
    return sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=timeout)
