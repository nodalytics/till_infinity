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

#: Modules in `strategies/` that are not rules.
#:
#: **Shorter than it was.** `sizing` was on this list until it became
#: `_sizing`; a leading underscore says "not a rule" to `iter_modules` already,
#: so the name does the excluding and nobody has to remember the list. What is
#: left is public modules that are genuinely not rules.
NOT_RULES = {"report", "config", "desks"}


def rule_modules() -> list[str]:
    found = [
        name
        for _, name, _ in pkgutil.iter_modules(pkg.__path__)
        if not name.startswith("_") and name not in NOT_RULES
    ]
    assert found, "found no rule modules; these tests would pass vacuously"
    return sorted(found)


def source(name: str) -> str:
    return (pathlib.Path(pkg.__path__[0]) / f"{name}.py").read_text()


@pytest.mark.parametrize("name", rule_modules())
def test_every_rule_has_an_allocation_to_size_against(name):
    """Without it a rule sizes against the account, which is the defect this
    whole path exists to remove: seventeen rules each sizing against the full
    balance authorise seventeen times the risk any one of them thinks it is
    taking."""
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
    text = source(name)
    assert "quantity_for(self" in text, f"{name} does not call sizing.quantity_for"


@pytest.mark.parametrize("name", rule_modules())
def test_no_rule_reads_the_balance_itself(name):
    """`sizing.equity_of` is the one reader. Three copies of these five lines
    existed; a fourth in a rule would be a rule that can size against the
    account whatever its allocation says."""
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
