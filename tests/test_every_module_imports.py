"""Every module imports, which the rest of the suite does not check.

**The defect this exists for.** `strategies/breakout.py` was written with
`from nautilus_trader.indicators.average_true_range import AverageTrueRange`.
That module does not exist - the class is in `.volatility` - and the mistake
survived `ruff check`, `ruff format --check` and 2,520 passing tests, because
an import path is only wrong when it runs and **no test imported the file**.
A rule nothing imports is a rule nothing can prove starts.

`test_service_boundaries.py` reads the tree with `ast`, so it sees the import
statement without executing it, which is why it is blind to this. The two
tests are complementary: that one says a layer may not import another, this
one says what a layer does import is really there.

Deliberately not parametrised over a hand-written list. The list is the
directory, so a new file is covered by existing here rather than by anyone
remembering to add it.
"""

from __future__ import annotations

import importlib
import pkgutil

import pytest

import till_infinity

#: Walked rather than listed. A package added tomorrow is covered today.
MODULES = sorted(
    m.name
    for m in pkgutil.walk_packages(till_infinity.__path__, prefix="till_infinity.")
    if not any(part.startswith("_") for part in m.name.split("."))
)


def test_the_walk_found_the_packages_it_should_have():
    """A guard on the guard: if the walk returns nothing the parametrised test
    below passes by vacuum, which is `LAYERS["statespace"]` all over again -
    a dead table entry no test ever visits."""
    assert len(MODULES) > 50, f"only {len(MODULES)} modules found; the walk is broken"
    for expected in ("till_infinity.strategies.nfi.nfi_v2", "till_infinity.indicators.vpin"):
        assert expected in MODULES, f"{expected} is not in the walk"


@pytest.mark.parametrize("name", MODULES)
def test_a_module_imports(name: str) -> None:
    """Import it. A module that cannot be imported cannot be started, and a
    strategy that cannot be started is a rule that silently never trades."""
    try:
        importlib.import_module(name)
    except ImportError as exc:
        # An optional dependency is a different fact from a wrong path, so
        # say which. `redis` and `arch` are genuinely optional here.
        missing = getattr(exc, "name", "") or str(exc)
        if any(opt in missing for opt in ("redis", "arch", "MetaTrader5")):
            pytest.skip(f"{name} needs the optional {missing}")
        raise
