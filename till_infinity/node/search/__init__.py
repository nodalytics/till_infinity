"""Finding a rule worth running, and refusing to rediscover a refuted one.

    discovery -> backtest -> small capital -> full capital

**Grouped because it is one subsystem and read as three strays.** Nothing
imports `discovery`, `closed` or `surrogates`; flat among the runtime modules
they looked abandoned, and the audit that found them counted 1,542 unreachable
lines. They are not abandoned - each carries its own tests - they are unwired,
and a package says that about all three at once rather than leaving a reader to
infer it per file.

`discovery` is the node, `closed` is the register of questions already answered
that it checks a proposal against, and `surrogates` is the null battery it holds
a survivor to. `probe.py` stayed outside: it looks equally unreferenced and is
the container's HEALTHCHECK.
"""

from __future__ import annotations
