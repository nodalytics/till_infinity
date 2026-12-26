"""US spot crypto ETF flows, AUM and volume, published for the operator.

Read-only: nothing gates or sizes on these readings, because no gate on them is
measured. `llama` fetches and parses, `history` keeps every day seen with the
time it was first seen, and `actor` polls on a timer and publishes.
"""
