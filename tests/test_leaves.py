"""That the table of rules actually lists the rules.

**`crt` and `retest` were committed, tested and unregistered.** Both had their
own test file, both passed, and neither could ever arm: `node/desks.py` builds
from `LEAVES`, so a rule absent from it is code that runs in the suite and
never at the venue. Nothing failed, because nothing compared the table to the
package.

A rule that cannot arm and a rule that is merely unselected read the same way
in a journal, which is why this is a test and not a convention.
"""

from __future__ import annotations

import importlib
import inspect
import pathlib

from nautilus_trader.trading.strategy import Strategy

from till_infinity import strategies
from till_infinity.strategies._leaves import BY_RULE, LEAVES

PACKAGE = pathlib.Path(strategies.__file__).parent


def _modules() -> list[str]:
    """Every public module in the package and its subpackages, dotted from it.

    Recursive because `mm/` holds rules: a flat glob would pass a rule there
    that is missing from the table. A leading underscore is shared machinery.
    """
    return sorted(
        ".".join(path.relative_to(PACKAGE).with_suffix("").parts)
        for path in PACKAGE.rglob("*.py")
        if not any(part.startswith("_") for part in path.relative_to(PACKAGE).parts)
    )


def _rules_in(module: str) -> list[type]:
    """The `Strategy` subclasses `module` itself defines."""
    loaded = importlib.import_module(f"till_infinity.strategies.{module}")
    return [
        obj
        for _, obj in inspect.getmembers(loaded, inspect.isclass)
        if issubclass(obj, Strategy) and obj is not Strategy and obj.__module__ == loaded.__name__
    ]


def test_every_rule_in_the_package_is_in_the_table() -> None:
    registered = {leaf.strategy for leaf in LEAVES}
    missing = [
        f"{module}:{rule.__qualname__}"
        for module in _modules()
        for rule in _rules_in(module)
        if rule not in registered
    ]
    assert not missing, f"committed but unregistered, so they can never arm: {missing}"


def test_the_table_lists_nothing_the_package_does_not_have() -> None:
    # The other direction: a stale entry fails at build time on a node, which
    # is a worse place to find out than here.
    for leaf in LEAVES:
        module = leaf.strategy.__module__.removeprefix(f"{strategies.__name__}.")
        path = PACKAGE.joinpath(*module.split(".")).with_suffix(".py")
        assert path.exists(), f"{leaf.rule} names a module that is gone"
        assert importlib.import_module(leaf.strategy.__module__) is not None


def test_crt_and_retest_are_registered() -> None:
    # Named, because these two are why this file exists.
    for rule, tag in (("crt", "CRT"), ("retest", "RET")):
        assert rule in BY_RULE, f"{rule} is committed and cannot arm"
        assert BY_RULE[rule].tag == tag


def test_a_tag_is_three_letters_and_its_own() -> None:
    # `node/desks.py::_tag` needs it stable and unique across restarts: a
    # collision renumbers desks and orphans whatever the last run left open.
    tags = [leaf.tag for leaf in LEAVES]
    assert len(tags) == len(set(tags)), f"duplicate tags: {sorted(tags)}"
    for leaf in LEAVES:
        assert len(leaf.tag) == 3, f"{leaf.rule} has tag {leaf.tag!r}"
        assert leaf.tag.isupper(), f"{leaf.rule} has tag {leaf.tag!r}"


def test_a_rule_name_is_its_module_name() -> None:
    # The convention every one of them already follows, asserted so a typo in
    # a new entry is caught here rather than by a desk that selects nothing.
    for leaf in LEAVES:
        assert leaf.rule == leaf.strategy.__module__.rsplit(".", 1)[-1]
    names = [leaf.rule for leaf in LEAVES]
    assert len(names) == len(set(names)), f"duplicate rule names: {sorted(names)}"


def test_every_leaf_states_a_config_with_fields() -> None:
    for leaf in LEAVES:
        assert leaf.fields(), f"{leaf.rule} has no config fields, so a caller can pass it nothing"
        assert ":" in leaf.path
        assert ":" in leaf.config_path
