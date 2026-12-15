# The venue stream budget

**planned** - the node sizes its book against CPU cores and nothing in it knows what a
venue can serve. This is the second budget, in the unit a venue meters, and the lever
that makes a clock almost free: ask the venue for one fine series per instrument and
aggregate every coarser clock here.

## Why

On 2026-12-15 enabling a third rule on tis took the venue connection down rather than the
rule. 25 of 61 streams were refused with `SubscriptionLimitExceeded`, **candles among
them**, so `zones` and `bands` lost bars on instruments they were already trading: a rule
nobody had touched stopped deciding because a different rule was switched on. The node
reported `healthy`, `armed` and 57 desks throughout.

Two defects behind it are fixed. #563 made the socket pool hear the venue's refusal
instead of discarding it, and made an unplaced stream say so by name. With that, a
79-desk book over four rules placed every stream it asked for across three data sockets,
no refusals.

What is not fixed is the node asking for more than it can hold. `desks.ceiling()` budgets
desks against `cores_seen`, and CPU is not what a websocket venue meters. The pool
stretching to four sockets moved the wall from about 45 streams to about 180; it did not
remove it. Measured on the live node at 09:49, four rules and 79 desks:

| ledger | streams | note |
|---|---|---|
| candles | **39** | 13 symbols x {3m, 5m, 15m}, from 104 `SubscribeBars` commands |
| ticks | ~35 | one per instrument, quote and trade sharing it |
| proposals | ~58 | one per contract |
| **total** | **~132** | of a 180 ceiling: 48 spare |

The candle row is the one that grows badly: 39 is 13 symbols times three clocks, so a
fourth clock costs another 13, and `ema_cross` on 15m was exactly that.

## The lever, and why it is general

Nautilus composes a coarse bar from a finer one.
`EURUSD.DERIV-4-MINUTE-LAST-INTERNAL@1-MINUTE-EXTERNAL` resolves to a standard `4-MINUTE`
bar the rule receives and a composite `1-MINUTE-EXTERNAL` the venue serves.

**This is an engine capability, not an adapter feature**, which is what makes it general.
`DataEngine._subscribe_bar_aggregator` sees `is_composite()`, issues a `SubscribeBars` for
the composite's externally aggregated bar type, and aggregates the rest locally;
`_unsubscribe_bar_aggregator` mirrors it and releases the underlying stream with the last
composite. An adapter is only ever asked for a plain subscription at the fine
granularity - so composition works unchanged for the six crypto rows that resolve to
`nautilus_trader.adapters`, and for any adapter added later. No adapter code changes.

**A composite's source may itself be internal**, so the chain can start at ticks:
ticks to a 1m internal bar, then every coarser clock composed off that. `_setup_bar_aggregator`
subscribes the composite's aggregator to the **message bus topic** for its source bar type
and feeds it `handle_bar`, so it does not care whether an adapter or another aggregator
publishes that topic. The venue cost of the whole chain is then one tick stream per
instrument - often already paid, since the basket subscribes quotes over the deployed book.

**That chain has a silent failure mode and needs a guard.** For a tick-sourced base the
engine issues no venue subscription at all: `_subscribe_bar_aggregator` only subscribes
when `composite_bar_type.is_externally_aggregated()`. The base internal bar type must
therefore be subscribed in its own right, and if it is not, the composite's aggregator
sits on a bus topic nobody publishes - subscribed, running, permanently silent, no error.
This is the `MID`/`LAST` trap generalised, and whoever builds the chain asserts the base
exists rather than trusting it.

| | today | composed from one fine series |
|---|---|---|
| 13 symbols x 3 clocks | 39 streams | **13 streams** |
| a fourth clock | +13 streams | **+0 streams** |

Clock growth becomes free at the venue and is paid in CPU, which the core budget already
prices. The instrument axis still costs a stream each, and should: an instrument is
something the venue must genuinely send.

**Composition is exact; tick aggregation is not.** A 3m bar from three 1m bars is the
venue's own 3m bar - first open, max high, min low, last close, summed volume - when the
coarse period is an integer multiple of the fine one, the boundaries align, and no fine
bar is missing. Aggregating from ticks instead samples whatever the tick stream carried,
which on a polled feed is not the venue's candle at all.

**The missing-bar precondition is already met on Deriv.** `_handle_ohlc` publishes a
closed candle only `if closed.contiguous`, and otherwise refetches the venue's own candles
for that window through `_backfill`. A composed clock inherits that repair. Whether
another adapter offers an equivalent is a per-venue fact this design makes each venue
declare rather than assume.

## Choosing the base

A base `b` serves a clock `c` exactly only when `b` divides `c`, so the clocks on a symbol
are partitioned into groups and each group takes `base = gcd(group)`, which must be a
granularity the venue serves. Three costs follow:

```
cost = alpha*streams + beta*warm_rows + gamma*cpu
  base(group) = gcd(group), and must be a granularity the venue serves
  streams     = SUM one per group, per symbol      <- the venue's scarce unit
  warm_rows   = SUM W * max(clock in group) / base(group)
  cpu         ~ SUM 1 / base(group)
  subject to: total streams <= what the venue declares
```

The weights are what the deployment is short of: `alpha` dominates while the stream
ceiling binds, and `beta` and `gamma` decide the grouping once it does not. The constraint is hard and
the terms are soft, which is why the rule below is budget-driven rather than a
minimisation.

Every exact grouping of the live book's clocks, warming 200 bars over 13 symbols:

| grouping | bases | streams | warm rows | base bars/min |
|---|---|---|---|---|
| 3m+5m+15m | 1m | **13** | 39,000 | 13.0 |
| 3m \| 5m+15m | 3m, 5m | 26 | **10,400** | **6.9** |
| 3m+5m \| 15m | 1m, 15m | 26 | 15,600 | 13.9 |
| 3m \| 5m \| 15m | 3m, 5m, 15m | 39 | 7,800 | 7.8 |

**1m is the worst base on every axis but stream count.** Moving from a single 1m base to a
3m/5m pair costs 13 streams and cuts the warm-up rows by 73% and the aggregation work by
47%, because 15m composed from 5m is only x3.

**The base is set by the finest clock in its group; the penalty is paid by the coarsest.**
So a base is never chosen for a coarse clock's sake: a 1h clock alone is best served
externally at x1, and reaches x60 only if a 1m clock is dragged into its group. 30m serves
1h at x2, 15m at x4, 5m at x12.

**Coprime clocks are expensive.** `gcd(3m, 5m)` is 1m - two clocks close in scale but
coprime in minutes force a base three to five times finer than either. On 3m and 15m the
base would be 3m and the 15m would ride free, so clock selection and this budget are one
decision rather than two.

**The rule that falls out: start from all-external and merge only while the budget demands
it, cheapest merge first**, where cheapest is the merge whose `gcd` stays coarsest.
Streams are the hard constraint and warm-up is a soft cost, so warm-up is spent only when
forced. At 132 of 180 the current book merges nothing - its 39 external streams fit, and
the budget begins composing only when a further clock would cross the ceiling.

## The three ways to serve a clock

The generalisation the budget rests on: a clock is a request, not a subscription, and
there is more than one way to answer it.

| way | costs | exact? | needs |
|---|---|---|---|
| **external** | one stream per `(symbol, granularity)` | the venue's own bar | the venue serves that granularity |
| **composite** | the fine stream, shared by every clock above it | yes, under the preconditions | an integer multiple of a served finer granularity |
| **internal from ticks** | one tick stream per symbol, shared | no - sampled | a tick stream, and the right price type |

**Combining them is the point.** One external fine series per instrument, every coarser
clock composed from it, and tick aggregation reserved for what neither can serve: a clock
below the venue's finest candle, or a feed that publishes ticks and no candles. A rule
that must have the venue's own bar at its own clock can still say so and pay a stream for
it. The budget decides between these; it does not silently change what a rule measures.

## Goals

- The node computes its stream demand **before it subscribes**, against what the venue
  declares it can serve.
- Each venue declares its own capacity and what it can serve, **including adapters we do
  not own**, since the declaration lives on our registry row rather than in their code.
- A clock is served the cheapest exact way available, with **external and internal both
  available deliberately** - per rule where the rule cares, by budget where it does not.
- Where demand still exceeds capacity, the node clips the book, **warns, and names what
  went** - the contract `_dropped` already keeps for the core budget.

## Non-goals

- Changing the core budget, its ceiling, or `cost_of`. Two capacities, two budgets.
- Re-budgeting at runtime. Nothing grows the book after start-up today.
- Writing stream metering into Nautilus's own adapters. What those venues meter is
  declared on our row and enforced by our budget.
- Moving a rule onto **tick** aggregation automatically. That changes the series a rule
  was measured on, so it stays a declared, per-leaf choice.

## Anti-goals

- **A clip that drops whole timeframes instead of whole instruments.** `_wanted` nests
  interval innermost to stop exactly that: a timeframe missing from every symbol looks
  like the `intervals()[0]` bug it was written to fix, and would be found the same way,
  by nobody.
- **A quiet clip.** A book silently traded down to fit is this incident again with a
  tidier cause.
- **A composed series wearing an external series' name.** Exact only under the
  preconditions above; a 3m composed from 2m, or from a series with holes, is a different
  series under the same label.
- **A capability table that is a guess.** A declared capacity nobody measured is the
  `PER_SOCKET` mistake again - a number this side made up, trusted over the venue's own
  refusal. Anything undeclared means unmetered, and the pool's refusal handling stays the
  backstop.
- **A core ceiling that stops meaning what it says.**

## Constraints

What a stream is, measured from our adapter:

- **One per distinct `(symbol, granularity)`** for external bars. `_bar_handles` is keyed
  `(instrument_id, seconds)` and `_subscribe_bars` returns early when the key is present,
  so any number of rules and actors on one pair cost one stream: 104 commands were 39
  streams, and two rules on EURUSD 3m are one stream. Price type and aggregation source
  are not in the key, so they collapse too.
- **One per symbol for anything tick-driven**, shared between quote and trade
  subscribers, because `_ensure_tick_stream` returns early when the instrument has a
  handle. This is why the basket's quote subscriptions over `deriv_binary`'s underlyings
  cost nothing.
- **One per contract** for proposals.
- A composite bar type costs its **composite's** stream, not its own.

Per-venue facts the model needs, which differ between the rows we have:

- **Capacity.** Deriv refuses the 51st subscription on a connection; the pool runs
  `PER_SOCKET = 45` under `MAX_SOCKETS = 4`, and the cap is **per connection, not per
  account** - confirmed 2026-12-15, three data sockets carrying 79 desks with no refusals
  against one socket and 51 refusals an hour before. MT5 is poller-bound rather than
  stream-capped: each name costs a task the core budget already prices, so it is
  unmetered here. The crypto rows are unmeasured and therefore unmetered until someone
  measures them.
- **The finest external granularity bounds composition.** Deriv serves 60, 120, 180, 300,
  600, 900 seconds and up, so 1m composes exactly into 3m, 5m, 15m and 1h - and nothing
  sub-minute can be composed at all, only aggregated from ticks.
- **An internal bar type's price type decides which tick stream Nautilus subscribes.**
  `LAST` takes trade ticks, anything else quote ticks. That is why the current internal
  shape is `MID`: MT5 publishes no `TradeTick`, so `LAST-INTERNAL` there is a desk that is
  subscribed and inert. A composite sidesteps this, since its source is a bar, but the
  rule holds for every tick-aggregated clock and belongs in what a venue declares.
- **Gap repair is per-venue.** Deriv's `_handle_ohlc`/`_backfill` pair makes the fine
  series contiguous. Another adapter may not, and a composed clock is only as sound as
  the series under it.

Other constraints:

- `bar_type()` today emits only `{spec}-MID-INTERNAL` or `{spec}-LAST-EXTERNAL`. The
  composite spelling does not exist and is the one new shape this needs.
- `node/` may import `venues/`; it already does, for `DEFAULT`.
- An activity clock is forced internal whatever the setting says, because no venue
  publishes one.

## Approaches

**A - one pass, with a reserve (chosen).** Track the set of `(symbol, granularity)` pairs
inside `_wanted`'s existing loop: a desk costs one stream when its pair is new, nothing
when a rule already opened it, and nothing when it composes from a pair already taken.
Stop when either budget runs out. Streams no desk owns - the basket's quotes over
`deployed(venue)`, a proposal per contract, the calendar's coarsest-clock pairs - are
reserved before the loop, from the rule set. One loop, one clip rule, one warning, and
`_dropped` carries over unchanged.

**B - two passes.** Take desks by the core budget, compute the exact total that will be
subscribed, then drop from the tail and recompute until it fits. Counts precisely what
the venue will see, at the cost of a loop around a loop and a clip order kept in step
with `_wanted`'s by hand.

**C - charge streams through `cost_of`.** Rejected: it cannot express sharing, since two
rules on one clock are one stream and not two, and it makes the core ceiling stand for
something it does not measure.

A was chosen for the single clip rule: both budgets then drop the same desks in the same
order, with one line saying what went.

## Decided

- Each venue declares, on its registry row: stream capacity (**0 meaning unmetered**, the
  shape that package already uses for "this venue says nothing about X"), its finest
  external granularity, the price type its tick-aggregated bars must use, and whether it
  repairs gaps in a fine series.
- A second cap inside `_wanted`, beside the core cap.
- **Composition is automatic.** A clock is served the cheapest exact way the venue and the
  budget allow, without a leaf asking for it.
- The base is chosen by budget-driven merging, cheapest merge first, starting from
  all-external - not by a fixed granularity.
- A composite's source may be a finer external bar or a tick-aggregated base; the
  tick-sourced chain carries the guard above.
- A leaf may still pin its source where the rule was measured on the venue's own candle,
  since a tick-sourced base samples and an externally composed one does not.
- Clip order unchanged: symbol outermost, interval innermost. A clip warns and names the
  desks that went.
- Nothing is written into Nautilus's own adapters.

## Left to the builder

- **The weights `alpha`, `beta`, `gamma`, and the history depth `W`.** The budget-driven rule needs
  only the ordering - streams hard, warm-up and CPU soft - so a first build can carry the
  rule without fitting weights at all. `W` should come from the longest warm-up any rule
  in the group actually needs rather than a constant.
- **Whether the partition is per symbol or per book.** Per symbol is correct, since the
  clocks differ by rule and the rules differ by symbol; per book is simpler and would
  over-merge the symbols that carry fewer clocks.
- **Whether the reserve is exact or conservative.** Exact means deriving the calendar's
  coarsest-clock pairs before the surviving desks are known, which is circular. An
  over-count is acceptable; an under-count is not.
- **Whether the warning is one line or one per dropped desk.** `_dropped`'s existing shape
  should settle it rather than a new convention.
- **Where Deriv's capacity number comes from**: importing the pool's constants, which
  cannot drift, or stating the product on the registry row, which keeps `node/` out of a
  venue's internals.
- **How a venue with no declared capacity is treated** - unmetered is the proposal, with
  the pool's refusal handling as the backstop, since the alternative is inventing numbers
  for six adapters nobody has measured.

## Afterwards

Once this is implemented and measured, the document belongs in the quant research
repository rather than here: the measurements generalise past this desk, and what stays
behind is the code and whatever a reader needs to change it.
