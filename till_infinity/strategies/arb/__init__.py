"""The graph arbitrage family: cycles through books on one or more accounts, taken as a taker.

The cycle search and sizing in `_graph.py` are pure over a snapshot of books; `_execute.py`
plans the legs and the unwind of a leg that failed. Its own risk is `risk/arb/`.
"""
