"""Decision rules as plain Nautilus strategies, one file each.

**Nothing here is wired into the node and nothing here trades.** These are the
migration of `till_infinity/strategies/` onto the framework's own order
lifecycle, landed in the production repository so the suite and CI cover them
rather than a research tree.

The shape is the one the framework expects and the vendored reference uses: a
frozen `StrategyConfig` of typed fields, one `Strategy`, read top to bottom,
with no base class of ours in between. `zones.py` is 123 lines against the
5,523 reachable from `ZonesEdge`; `identity.py` is 192 for a rule that watches
a currency triangle; `structure.py` is 410 for `smc-bos-causal`, which also
warms its detector from history and holds a bar clock of its own.

A rule here imports `facts`, `indicators` and `utils`, and **never
`strategies_old`** - `tests/test_service_boundaries.py` enforces it. So a
detector shared with a retiring rule moves out of it rather than being retyped:
`facts/crossing.py`, `facts/triangles.py` and `facts/structure.py` are the
three that have, and a retyped detector drifts from the one that was measured
without ever failing a test.

What is deliberately absent, and is the list this migration has to close
before any of it can replace a live rule: position sizing, session awareness,
journalling and refusal accounting.
"""
