"""Where a backtest's bars come from, and what they cost to trade.

`corpus` fills the catalogue from the price store, `history` from a venue's own
history, `backtest` runs over what either wrote, and `sizing` is the risk budget
it sizes against.

**Grouped because the catalogue is a different concern from the desk.** These
modules answer "what happened" and never "what to do next" - `corpus` is
republished vendor quotes, stamped `TV` precisely so nothing mistakes it for a
route - and keeping them beside `live.py` invited exactly that confusion.
"""

from __future__ import annotations
