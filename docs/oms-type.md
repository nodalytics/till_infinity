# `OmsType`: the account hedges, and so does the backtest

`OmsType` is how a venue groups fills into positions. It is not a strategy
setting and it is not a preference - it decides what the word "position"
refers to, and three things in this repository depend on which one is
declared: how an exit is sent, whether a reduce-only stop is accepted, and
what `cache.positions_open()` hands a rule.

| | NETTING | HEDGING |
|---|---|---|
| positions per instrument | one | one per entry |
| a buy, then a sell | reduces or flips the same position | opens a second position facing the other way |
| long and short at once | impossible | both held, each with its own entry price, P&L and lifecycle |
| flattening | fire the offsetting trade | close the specific `position_id` |

## The account is hedging, so both clients declare it

The live terminal answers `margin_mode: 2` -
`ACCOUNT_MARGIN_MODE_RETAIL_HEDGING` - recorded in `tests/test_mt5_live.py`.
`MT5ExecutionClient` declares `OmsType.HEDGING` to match
(`till_infinity/adapters/mt5/execution.py:448`), and the pair is pinned by
`test_the_declared_oms_type_matches_the_account_margin_mode` in
`tests/test_diagnostics.py`.

The backtest venue declares the same thing -
`till_infinity/node/backtest.py:154`, `oms_type="HEDGING"` - deliberately, so
the thing that measures a rule and the thing that trades it model one
account. Its docstring still opens by saying `NETTING` "because the Deriv
account is netting and not hedging": that paragraph is left over from an
earlier account, and the comment beside the field is the current reasoning.

**What it costs to get this wrong is on record.** This client declared
`NETTING` until 2026-11-19 while the account hedged. An exit went out as a
bare opposite-side order, the broker opened a second position as asked, and
the engine netted the fill against the position it believed it held. The desk
logged **8 `PositionOpened` events and 0 `PositionClosed`, ever**, with the
broker holding two positions no rule was watching. See `_close`'s docstring in
that file for the full sequence.

So: on this account **an opposite order opens, it does not close.** Flattening
means closing a named position - `_close_out` routes every reduce-only market
order through `Bridge.close_position` and its ticket, which is the one thing
that makes MT5 reduce rather than open. An orphan is closed by ticket, by
hand; nothing nets it away.

## A reduce-only leg has to name its position

This is the constraint that bites in the backtest. A reduce-only order says
"reduce", and under HEDGING the venue needs to know *which* of several
positions - so the order must carry a `position_id`.

`strategies/_exit.py::protective_legs` builds the entry and a reduce-only
`STOP_MARKET` and submits them as one list. `OrderFactory.create_list` is a
wrapper: it sets no `parent_order_id`, no contingency and no links. So the
stop arrives owning no position and naming none, and Nautilus' simulated
venue rejects it:

```
REDUCE_ONLY STOP_MARKET SELL order would have increased position
```

Under NETTING the same order is accepted, because the engine derives a
position id from the instrument and the strategy - under NETTING there is only
one position it could mean. One rule run under both OMS types, otherwise
identical: **26 rejections under HEDGING, 0 under NETTING.** The rejection
message names the wrong thing, which is why it survived a long time: it reads
as a side or sizing error, not as a missing identifier.

`zones` is the exception, because `order_factory.bracket()` sets an OTO
contingency and the execution engine assigns the children the position the
entry opened. `bracket()` is not available to the rules that name a stop and
no target: it builds its take-profit unconditionally and raises `TypeError`
without a `tp_price`.

The fix is to name the position at submission, which is what
`strategies/_exit.py::submit_protected` does: `submit_order_list(...,
position_id=...)` with an id derived from the entry's own client order id, so
the entry opens that position and the stop reduces it, both named before
either exists. All five rules that submit a stop this way go through it as of
`ef673741`; **every backtest run before that commit ran unstopped.**

## Live this cannot happen, which is the bad part

The MT5 adapter folds an order list into a **single** request with `sl` (and
`tp`) set on the entry, because MT5 has no separate stop order - a stop is a
field on the position. `_place_bracket` picks the entry as the first order
with no `parent_order_id`, reads the `STOP_MARKET` child's trigger into `sl`,
and never reads the command's `position_id`; MT5 identifies a position by
ticket.

So no live stop was ever lost to this, and nothing went to the broker
unprotected. The consequence is the other way round: **the backtest cannot
reproduce the stop the rule specifies.** When the stop is rejected,
`_exit.advance` asks the cache for it, finds it is not open, and drops the
trail rather than retrying - correct for a stop that filled or was pulled, and
silent here. A run in that state still reports a P&L, a win rate and a trade
count, and none of them says the risk per trade was unbounded. Treat any
backtest result from a rule whose stop was rejected as measuring an
**unstopped** version of that rule.

## The one-position guard is keyed on the instrument

HEDGING is how the venue books fills. It is not a licence for a rule to stack,
and the rules do refuse to - but they ask about the instrument, not about
themselves (lines against `ef673741`):

| | |
|---|---|
| `strategies/bands.py:112` | `cache.positions_open(instrument_id=...)` |
| `strategies/origins.py:261` | same |
| `strategies/structure_break.py:352` | same |
| `strategies/identity.py:140` | same |
| `strategies/impulse.py:181` | same |
| `strategies/zones.py:135` | `portfolio.is_net_long` / `is_net_short` |
| `strategies/breakout.py:152` | same |

Nothing there is keyed on the strategy. So under a venue that would hold one
position per rule, several rules on one feed **race for a single slot** and
the first to fire takes it: on GOLD, four rules together took 134 trades
against 348 for the same four run solo, and one of them took none of its own.

Two consequences for anyone reading a book result. A rule can read as
worthless because it was never allowed to enter. And a leave-one-out on one
instrument measures which rule wins the slot when another is removed, not the
removed rule's marginal contribution. Keying the slot per strategy is a
different book with different exposure, not a refinement of this one - it
would have to be measured as its own change.

And holding both sides is not free. A long and a short held side by side each
pay carry; swap does not cancel in a long/short basket. A hedging venue lets
you hold the pair, it does not make the pair carry-neutral.

## Where the numbers are

The counts, the controlled HEDGING/NETTING pair, the per-rule split and what
the instrument-scoped slot costs are in
[oms-type-and-the-rejected-stop.md](../research/docs/oms-type-and-the-rejected-stop.md).
What this broker does that MT5 does not document is in [venue.md](venue.md).
