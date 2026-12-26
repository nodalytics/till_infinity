"""Decision rules as plain Nautilus strategies, one file each.

**These are what the node runs.** `node/desks.build` returns them, one desk per
rule per instrument per clock, and `_leaves.RULES` is the only list of rule
names a deployment can name.

The shape is the one the framework expects and the vendored reference uses: a
frozen `StrategyConfig` of typed fields, one `Strategy`, read top to bottom,
with no base class of ours in between - `tests/test_nautilus_api.py` holds that
line, because a base of ours is a parallel hierarchy the framework's own
dispatch does not know about.

A rule imports `facts`, `indicators`, `risk` and `utils`, and `strategies` is
not importable from any of them - `tests/test_service_boundaries.py` enforces
it. So a detector two rules share *moves out of both* into `facts/` or
`indicators/` rather than being retyped: a retyped detector drifts from the
one that was measured without ever failing a test.

Three families live here: market making in `mm/`, crypto rules in `nfi/`, and
`room/`. Rules this desk no longer runs are in the research repository.
"""
