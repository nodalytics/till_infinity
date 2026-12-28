"""Every rule sizes through one path, and none against the whole balance.

**A grep is not a test.** Wiring seven rules onto `sizing.quantity_for` left
the suite count unchanged, which means the wiring itself was unverified -
the shape of `a registry entry is not reachability`. These assertions are
derived from the package rather than listed, so a rule added tomorrow is
covered without anyone remembering to add it here.
"""

from __future__ import annotations

import ast
import pathlib
import pkgutil

import pytest

import till_infinity.strategies as pkg

#: Rules that do not size through the shared path yet, and why.
#:
#: **Not an exemption list, a dated gap list.** The same shape as `DEBTS` in
#: `test_service_boundaries.py`: a rule here is one the suite knows is
#: unfinished, so CI stays honest instead of either going red on work in
#: progress or going quiet on a real defect.
#:
#: `test_no_pending_rule_is_secretly_finished` fails when an entry is no
#: longer needed, so the list cannot accumulate - the cost of leaving a stale
#: line here is a failing suite, which is the only thing that reliably gets
#: one removed.
PENDING: dict[str, str] = {
    "mm.inventory_skew": (
        "a market maker has no stop, so there is no risk for `quantity_for` to size "
        "from and `realised / risk_money` is not an R for it. It is bounded by a "
        "budget instead: off spot `max_inventory` in coin; on Bybit spot `SpotStock` "
        "sizes each quote so the stock and the resting bid together cost "
        "`mm_share()` of free quote cash, and `Quoter.allowed` refuses a bid past "
        "`SpotStock.bound`. A budget is not an allocation, so the gap stays open."
    ),
    **{
        f"mm.{name}": "a market maker, for the reason `mm.inventory_skew` gives"
        for name in (
            "avellaneda_stoikov",
            "glft",
            "microprice",
            "flow_guard",
            "lifted_shift",
            "spot_perp",
            "grid_mm",
            "level_aware",
            "stacked",
        )
    },
    "nfi.carry": (
        "long spot against a short perp has no stop and no direction to risk, so there is "
        "nothing for `quantity_for` to size from; it holds `equity_share` of the quote "
        "balance as notional on each leg, and its loss is the basis and the fees"
    ),
    "nfi.upbit_listing": (
        "the pre-registration sizes each listing's short at 1/150 of a sleeve's equity, so a "
        "150% loss costs 1% of it; the sleeve is `TRADING_UPBIT_SLEEVE`, not an allocation of "
        "the account, and the +50% stop is a tail bound, not the distance sizing reads"
    ),
    "arb.graph_arb": (
        "a cycle has no stop and closes on its own legs, so there is no risk to size from; "
        "it is bounded by `max_cycle_notional`, the visible depth and the inventory each "
        "leg spends, all checked in `risk/arb/limits.Risk.admit`."
    ),
}

#: Modules in `strategies/` that are not rules.
#:
#: **Shorter than it was.** `sizing` was on this list until it became
#: `_sizing`; a leading underscore says "not a rule" to `iter_modules` already,
#: so the name does the excluding and nobody has to remember the list. What is
#: left is public modules that are genuinely not rules.
NOT_RULES = {"report", "config", "desks"}


def rule_modules() -> list[str]:
    """Rule modules dotted from the package, subpackages included (`mm.inventory_skew`)."""
    prefix = f"{pkg.__name__}."
    names = (
        name.removeprefix(prefix)
        for _, name, ispkg in pkgutil.walk_packages(pkg.__path__, prefix=prefix)
        if not ispkg
    )
    found = [
        name
        for name in names
        if not any(part.startswith("_") for part in name.split(".")) and name not in NOT_RULES
    ]
    assert found, "found no rule modules; these tests would pass vacuously"
    return sorted(found)


def source(name: str) -> str:
    return pathlib.Path(pkg.__path__[0]).joinpath(*name.split(".")).with_suffix(".py").read_text()


@pytest.mark.parametrize("name", rule_modules())
def test_every_rule_has_an_allocation_to_size_against(name):
    """Without it a rule sizes against the account, which is the defect this
    whole path exists to remove: seventeen rules each sizing against the full
    balance authorise seventeen times the risk any one of them thinks it is
    taking."""
    if name in PENDING:
        pytest.skip(f"{name} is a known gap: {PENDING[name]}")
    tree = ast.parse(source(name))
    configs = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name.endswith("Config")
    ]
    assert configs, f"{name} has no Config class"
    for config in configs:
        fields = {
            node.target.id
            for node in config.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
        }
        assert "allocation" in fields, f"{name}.{config.name} cannot be allocated to"


@pytest.mark.parametrize("name", rule_modules())
def test_every_rule_sizes_through_the_shared_path(name):
    """One call, so the policy has one home. A rule that computed its own size
    would be the fourth implementation - `bands` and `impulse` were the second
    and third, each with its own copy of the equity read, and both sizing
    against the full balance."""
    if name in PENDING:
        pytest.skip(f"{name} is a known gap: {PENDING[name]}")
    text = source(name)
    assert "quantity_for(self" in text, f"{name} does not call sizing.quantity_for"


@pytest.mark.parametrize("name", rule_modules())
def test_no_rule_reads_the_balance_itself(name):
    """`sizing.equity_of` is the one reader. Three copies of these five lines
    existed; a fourth in a rule would be a rule that can size against the
    account whatever its allocation says."""
    if name in PENDING:
        pytest.skip(f"{name} is a known gap: {PENDING[name]}")
    tree = ast.parse(source(name))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "equity":
            inner = node.value
            if isinstance(inner, ast.Attribute) and inner.attr == "portfolio":
                pytest.fail(
                    f"{name} reads portfolio.equity directly; use sizing.equity_of "
                    "so the allocation cannot be bypassed"
                )


@pytest.mark.parametrize("name", rule_modules())
def test_no_rule_still_passes_a_flat_trade_size_as_its_quantity(name):
    """`trade_size` survives as the default when `risk` is 0 - that is what
    keeps this opt-in - but it must reach an order through `quantity_for`,
    which applies the venue's grid and minimum, not straight from config."""
    if name in PENDING:
        pytest.skip(f"{name} is a known gap: {PENDING[name]}")
    text = source(name)
    assert "quantity=self.instrument.make_qty(self.config.trade_size)" not in text, (
        f"{name} passes trade_size to an order without going through sizing"
    )


def test_the_refusal_happens_before_anything_is_submitted():
    """**Why this is not an `ExecAlgorithm`.** Each rule's size is computed and
    its `None` handled before the order is built, so a budget that cannot
    cover the minimum size costs nothing. An exec algo sees an order that
    already has a quantity and can only cancel, which would make the same
    refusal a round trip to the venue and a book entry.
    """
    for name in rule_modules():
        tree = ast.parse(source(name))
        calls = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "quantity_for"
        ]
        orders = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"bracket", "market", "trailing_stop_market"}
        ]
        if not calls or not orders:
            continue
        assert min(calls) < max(orders), (
            f"{name} sizes at line {min(calls)} but builds an order at {max(orders)}; "
            "the refusal has to come first"
        )


def test_no_pending_rule_is_secretly_finished():
    """A gap that has been closed must leave `PENDING`.

    **This is what stops the list becoming an exemption list.** A rule that
    now carries an `allocation` and calls `quantity_for` is finished, and
    leaving it listed would mean the next rule to regress in the same way
    passes silently. The cost of a stale line is a failing suite, which is the
    only thing that reliably gets one removed.
    """
    finished = []
    for name in PENDING:
        text = source(name)
        tree = ast.parse(text)
        fields: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name.endswith("Config"):
                fields |= {
                    x.target.id
                    for x in node.body
                    if isinstance(x, ast.AnnAssign) and isinstance(x.target, ast.Name)
                }
        if "allocation" in fields and "quantity_for(self" in text:
            finished.append(name)
    assert not finished, (
        "these rules size correctly now and should come out of PENDING: " + ", ".join(finished)
    )


def test_every_pending_rule_still_exists():
    """A `PENDING` entry for a module that is gone is a line nobody will
    remove, because nothing fails while it sits there."""
    known = set(rule_modules())
    missing = sorted(set(PENDING) - known)
    assert not missing, f"PENDING names modules that are not in strategies/: {missing}"
