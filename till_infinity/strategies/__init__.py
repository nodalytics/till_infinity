"""Decision rules as plain Nautilus strategies, one file each.

**Nothing here is wired into the node and nothing here trades.** These are the
migration of `till_infinity/strategies/` onto the framework's own order
lifecycle, landed in the production repository so the suite and CI cover them
rather than a research tree.

The shape is the one the framework expects and the vendored reference uses: a
frozen `StrategyConfig` of typed fields, one `Strategy`, read top to bottom,
with no base class of ours in between. `zones.py` is 123 lines against the
5,523 reachable from `ZonesEdge`; `identity.py` is 192 for a rule that watches
a currency triangle.

`origins.py` is 266 against the 515 of `strategies_old/origins.py`, and is the
one rule here with **no target**: `fade-to-value` had 0 of 105 cells with a
positive lower bound, so its protection is a trailing stop alone.

What is deliberately absent, and is the list this migration has to close
before any of it can replace a live rule: position sizing, session awareness,
journalling and refusal accounting.
"""
