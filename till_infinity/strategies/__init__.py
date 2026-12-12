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
it. So a detector two rules share *moves out of both* rather than being
retyped: `facts/crossing.py`, `facts/triangles.py` and `facts/structure.py` are
three that have. A retyped detector drifts from the one that was measured
without ever failing a test, which is what two copies of the HAR coefficients
did until they were proved identical and one deleted.

Two rules are worth singling out. `origins.py` is the only one with **no
target**: `fade-to-value` had 0 of 105 cells with a positive lower bound, so
its protection is a trailing stop alone. And `structure_break.py` is the
largest, because it warms its detector from history and holds a bar clock of
its own.

`breakout.py` is the rule `indicators/turns.py` implies, and the only one whose
stop distance is calibrated rather than chosen.

**Six of the eight still take a flat `trade_size`**, so the stop decides no
size and `realised / risk_money` is not an R for them.
`tests/test_rules_are_sized.py` carries the list and the dates. That is the
one thing in this list that has not closed: refusals reach the `notes` table
through `_record.refusal`, a contained exception reaches it through
`_record.guarded`, and `_exit.submit_protected` brackets an entry for the six
rules that do not bracket their own.
"""
