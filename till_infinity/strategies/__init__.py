"""Decision rules as plain Nautilus strategies, one file each.

**Nothing here is wired into the node and nothing here trades.** These are the
migration of `strategies_old/` onto the framework's own order lifecycle, landed
in the production repository so the suite and CI cover them rather than a
research tree.

The shape is the one the framework expects and the vendored reference uses: a
frozen `StrategyConfig` of typed fields, one `Strategy`, read top to bottom,
with no base class of ours in between. 1,321 lines against the 14,129 of the
package they replace, and the ratio is the point rather than the count:
`zones.py` is 124 against the 5,523 reachable from `ZonesEdge`.

A rule here imports `facts`, `indicators` and `utils`, and **never
`strategies_old`** - `tests/test_service_boundaries.py` enforces it. So a
detector shared with a retiring rule *moves out of it* rather than being
retyped: `facts/crossing.py`, `facts/triangles.py` and `facts/structure.py`
are the three that have. A retyped detector drifts from the one that was
measured without ever failing a test, which is exactly what the HAR
coefficients did until the two copies were proved identical and one deleted.

Two rules are worth singling out. `origins.py` is the only one with **no
target**: `fade-to-value` had 0 of 105 cells with a positive lower bound, so
its protection is a trailing stop alone. And `structure.py` is the largest,
because `smc-bos-causal` warms its detector from history and holds a bar clock
of its own - the two things the other ports leave out.

`breakout.py` is not a port. It is the rule `indicators/turns.py` implies, and
the only one whose stop distance is calibrated rather than chosen.

What is deliberately absent, and is the list this migration has to close
before any of it can replace a live rule: **position sizing** - every rule
here takes a flat `trade_size`, so the stop decides no size and
`realised / risk_money` is not an R - the warm pass, two of the three entry
styles, session awareness, journalling and refusal accounting.
"""
