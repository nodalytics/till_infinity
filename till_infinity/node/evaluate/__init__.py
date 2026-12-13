"""Judging a rule: the statistics, and what they are allowed to conclude.

**`metrics` is the hub and the rest hang off it** - `multiple`, `selection`,
`stability`, `statistics` and `windows` all read it, and `promotion` reads four
of them to decide whether a rule moves up. Flat in `node/` that shape was
invisible; a reader met eight files and no indication that seven of them answer
to one.

Nothing here talks to a venue or holds a position. It takes results and returns
a verdict, which is why it can be tested without a kernel.
"""

from __future__ import annotations
