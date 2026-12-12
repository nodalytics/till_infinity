"""Five lines of comment at a time, and a list of where it is not yet true.

**The rule, set 2026-12-12: a contiguous run of comment lines in
`till_infinity/` is at most five.** Not a style preference - a budget. A long
block stops being read, and an unread comment is worse than none because it is
trusted. `comments-carry-the-why-not-the-history` is the companion rule and
this is how it is enforced: state the live constraint in five lines and put the
measurement in `quant-research`, which is the repository built to hold it.

The audit that set the budget found the failure mode immediately. A **56-line**
block documenting `parked_stop_vol` sat a hundred lines above that field, with
`max_break_risk`'s own comment directly after it - so both a reader and any
`#:` tooling attributed fifty-six lines about stop distances to a break-risk
gate. Nothing could have caught that except counting.

`ALLOWANCE` is the `DEBTS` pattern from `test_service_boundaries`: every entry
is a debt rather than a permission, and `test_an_allowance_that_is_paid_is_
deleted` fails on a stale one, so the list can only shrink. New files get the
budget with no argument.
"""

from __future__ import annotations

import pathlib

import pytest

#: Longest comment run in `till_infinity/`, in lines.
BUDGET = 5

#: Files still over budget, as path -> their longest run on 2026-12-12.
#:
#: 77 files and 715 lines of overshoot, down from 80 and 794. Trimming one means
#: deciding what the live constraint is and moving the rest to the research
#: repository, which is per-file judgement rather than a sweep - so the list is
#: paid down and not deleted in one commit.
ALLOWANCE: dict[str, int] = {
    "node/config.py": 46,
    "utils/db.py": 41,
    "node/live.py": 33,
    "node/metrics.py": 28,
    "indicators/trend.py": 27,
    "strategies/origins.py": 27,
    "facts/barriers.py": 26,
    "node/promotion.py": 26,
    "notifications/filters.py": 25,
    "adapters/mt5/execution.py": 24,
    "indicators/momentum.py": 24,
    "facts/har.py": 23,
    "adapters/news/sources/cot.py": 21,
    "risk/exposure.py": 21,
    "risk/scaling.py": 21,
    "adapters/mt5/symbols.py": 20,
    "utils/topics.py": 20,
    "node/desks.py": 19,
    "indicators/__init__.py": 17,
    "node/backtest.py": 17,
    "risk/releases.py": 17,
    "adapters/mt5/config.py": 16,
    "adapters/mt5/data.py": 16,
    "adapters/news/sources/fred.py": 16,
    "node/statistics.py": 16,
    "risk/screening.py": 16,
    "node/status.py": 15,
    "notifications/models.py": 15,
    "indicators/levels.py": 14,
    "indicators/pivots.py": 14,
    "node/corpus.py": 14,
    "risk/sizing.py": 14,
    "utils/magic.py": 14,
    "adapters/mt5/bridge.py": 13,
    "facts/timeframes.py": 13,
    "node/surrogates.py": 13,
    "node/venues.py": 13,
    "notifications/actor.py": 13,
    "facts/crossing.py": 12,
    "facts/models.py": 12,
    "facts/structure.py": 12,
    "risk/guard.py": 12,
    "adapters/news/client.py": 11,
    "indicators/turns.py": 11,
    "node/diagnostics.py": 11,
    "node/history.py": 11,
    "node/persistence/store.py": 11,
    "risk/envelope.py": 11,
    "risk/basket.py": 10,
    "risk/plans.py": 10,
    "strategies/breakout.py": 10,
    "utils/state.py": 10,
    "adapters/mt5/providers.py": 9,
    "indicators/grouping.py": 9,
    "indicators/har.py": 9,
    "node/api/main.py": 9,
    "adapters/mt5/proxy.py": 8,
    "adapters/news/sources/config.py": 8,
    "node/api/data.py": 8,
    "utils/env.py": 8,
    "adapters/mt5/factories.py": 7,
    "facts/costs.py": 7,
    "indicators/fuzzy.py": 7,
    "node/closed.py": 7,
    "node/ladder.py": 7,
    "node/pipeline.py": 7,
    "strategies/_sizing.py": 7,
    "strategies/impulse.py": 7,
    "adapters/mt5/clocks.py": 6,
    "adapters/news/sources/__init__.py": 6,
    "facts/books.py": 6,
    "node/api/book.py": 6,
    "node/api/record.py": 6,
    "risk/__init__.py": 6,
    "risk/booked.py": 6,
    "strategies/_leaves.py": 6,
    "utils/replay.py": 6,
}

ROOT = pathlib.Path(__file__).resolve().parent.parent / "till_infinity"


def longest_run(text: str) -> tuple[int, int]:
    """The longest contiguous comment run, and the line it starts on."""
    run = start = best = best_at = 0
    for i, line in enumerate(text.splitlines(), 1):
        if line.strip().startswith("#"):
            if run == 0:
                start = i
            run += 1
            if run > best:
                best, best_at = run, start
        else:
            run = 0
    return best, best_at


def prod_files() -> list[pathlib.Path]:
    return [p for p in sorted(ROOT.rglob("*.py")) if "__pycache__" not in str(p)]


def test_the_root_is_where_this_thinks_it_is() -> None:
    """Without this, an empty sweep passes every assertion below it."""
    files = prod_files()
    assert len(files) > 100, f"found {len(files)} modules under {ROOT}, which is not the package"


@pytest.mark.parametrize("path", prod_files(), ids=lambda p: p.name)
def test_a_comment_run_is_at_most_five_lines(path: pathlib.Path) -> None:
    """The budget, or the allowance this file has not yet paid off."""
    name = str(path.relative_to(ROOT))
    run, at = longest_run(path.read_text())
    ceiling = ALLOWANCE.get(name, BUDGET)
    assert run <= ceiling, (
        f"{name}:{at} runs {run} comment lines against a ceiling of {ceiling}. "
        "Say the live constraint in five and move the measurement to "
        "quant-research; do not raise the allowance"
    )


def test_an_allowance_that_is_paid_is_deleted() -> None:
    """A stale entry is a permission nobody granted.

    `DEBTS` in `test_service_boundaries` carries the same check for the same
    reason: a list that can only shrink has to be checked for shrinkage, or it
    becomes a list of exemptions.
    """
    stale = []
    for name, ceiling in sorted(ALLOWANCE.items()):
        path = ROOT / name
        if not path.exists():
            stale.append(f"{name} (gone)")
            continue
        run, _ = longest_run(path.read_text())
        if run <= BUDGET:
            stale.append(f"{name} (now {run}, within budget)")
        elif run < ceiling:
            stale.append(f"{name} (now {run}, allowed {ceiling})")
    assert not stale, "these allowances are stale - lower or delete them:\n  " + "\n  ".join(stale)
