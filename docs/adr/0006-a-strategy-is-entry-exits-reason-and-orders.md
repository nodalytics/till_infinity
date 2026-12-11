# 0006. A strategy is entry, exits, reason and order management, in one file

- **Status:** Accepted (2026-12-11). Five rules ported; none wired into the
  node and none trading.
- **Date:** 2026-12-11
- **Depends on:** 0002 (services are self-contained), 0004 (risk rules have
  one owner)

## Context

`till_infinity/strategies/` is 16,684 lines. One rule looks like this:

```python
class ZonesEdge(Zones, ManagedExit, EdgeEntry):   # -> Desk -> Strategy
```

Four-way inheritance over a 1,557-line `Desk`, with two sibling classes that
differ only in how they enter. Reaching a single decision touches 5,523 lines
across `zones.py`, `desk.py`, `exits.py` and `config.py`.

An audit against `nautilus_trader` 1.231 found the drift is **not** general.
The base classes are right - `Desk(NautilusStrategy)`,
`DeskConfig(StrategyConfig, frozen=True)` - our indicators subclass
`nautilus_trader.indicators.base.Indicator`, `bands.py` imports
`AverageTrueRange` and the moving averages rather than reimplementing them,
and the framework is used heavily: `cache` 164 call sites, `clock` 311,
`msgbus` 33, `portfolio` 27, `register_indicator_for_bars` 26.

The drift is the **order lifecycle**, and it is six facilities at zero:

| facility | call sites |
| --- | ---: |
| `trailing_offset` / `TrailingStopMarketOrder` | 0 |
| `manage_contingent_orders` | 0 |
| `ContingencyType` (OCO / OUO) | 0 |
| `manage_gtd_expiry` | 0 |
| `emulation_trigger` | 0 |
| `order_factory.bracket` | 2 |

Against that, `exits.py` spends 1,533 lines on
`observe(tick) -> _ride() -> stop_for() -> modify_order(trigger_price=...)`:
a trailing stop, moved by our own quote-tick handler, pushed to the venue one
modify at a time. **That gap has a loss attached** - `statespace-surprise` lost
$2,552 traced to the bridge's trailing-stop handler, and a no-op modify
returned 400 on EURUSD. A venue-side trailing stop has no gap: the broker moves
it whether or not our process is running.

And `Desk` itself is mostly not doing work. Of 1,557 lines, 555 are comment or
blank, and the largest method is `consider(payload)` at 111 lines - it parses
a dict that a rule **in the same object** just built, re-validating every field
with `_number()` and emitting a `Refusal` if the dict is malformed. The dict
cannot be malformed: the method that built it is three classes up the same MRO.
`_bets_on_this_feed` is 49 more lines of `cache.positions_open()`.

## Decision

**A strategy is one file: entry, exits, reason and order management.** It
subclasses `nautilus_trader` `Strategy` directly, with no base class of ours
between, and its configuration is typed fields on a frozen `StrategyConfig`.

- **Entry** is a *transition*, not a state. A signal is a pure function of
  indicator values returning `+1 / -1 / 0`; the entry is that value changing.
  Holding `+1` for fifty bars is one entry, not fifty.
- **Exits** come from two places and only one is a signal: the signal turning
  against the position, and **the stop, which the venue holds**.
- **Reason** is the strategy's own - it logs why it entered or declined,
  rather than returning a `Refusal` for a base class to journal.
- **Order management is the strategy's.** It builds and submits its own
  orders, and the protective leg is `order_factory.bracket(...)` with
  `sl_trailing_offset`, or `trailing_stop_market()` where the rule has no
  target.

**Indicators are registered, never driven.** `register_indicator_for_bars`
and Nautilus updates them. Note that an indicator may serve the signal, the
stop distance or the size, and these are different consumers: in `bands`, ATR
sets the stop and the size and never appears in the signal.

**`risk/` becomes an `ExecAlgorithm`, not a base class.** An order carries
`exec_algorithm_id`, and the algorithm sees it before the venue with
`submit_order`, `spawn_market`, `modify_order_in_place`, `cancel_order`,
`cache` and `portfolio` available. Book-level concerns belong there because
they are book-level: `Desk._one_bet` (108 lines) and `_bets_on_this_feed` (49)
apply to every strategy and need no inheritance to do so.

**Read-only concerns become `Actor`s.** An `Actor` has no `submit_order` at
all, so journalling, the session calendar and the volatility ranking cannot
accidentally trade.

## Evidence

Six of the seven rules in `RULES`, ported to `till_infinity/strategies/` and
chosen to differ:

| rule | ported | production |
| --- | ---: | --- |
| `zones` | **124** | 5,523 reachable from `ZonesEdge` |
| `identity-arb` | **193** | `IdentityEdge` over `WarmFromHistory` + `Desk` |
| `bands` | **142** | `bands.py` 774 |
| `vol-impulse` | **358** | `volimpulse.py` 894 |
| `displacement-zones` | **266** | `origins.py` 515 |
| `smc-bos-causal` | **410** | `structure.py` 842, over 5,733 more |
| | **1,321** | **14,129** |

`smc-zones` is the seventh and is not ported. `breakout.py` is in the same
directory and is **not** a port: it is the rule `indicators/turns.py` implies,
and the only one here whose stop distance is calibrated rather than chosen.

**The ratio is not the result.** Six rules at a tenth of the lines would mean
nothing if the tenth that is missing is the part that makes a rule tradeable,
and some of it is: no port sizes a position, so the stop decides no size and
`realised / risk_money` is not an R. The honest reading of this table is that
the *decision* fits in a tenth of the lines, and the capabilities around it -
sizing, warming, session awareness, accounting - are what the other nine
tenths were, of which this migration has replaced none.

`identity-arb` was picked because it should not have fitted: a currency
triangle, three instruments, a staleness guard, and the traded leg is not the
one most bars arrive on. Nautilus dispatches every subscribed bar type to one
`on_bar`, so the multi-instrument part cost a dict and a branch.

`bands` carries its own sizing - four lines of arithmetic over
`portfolio.equity` - which is what `Desk._sized` spends 62 lines on and makes
unavailable to anything that is not a `Desk`.

`smc-bos-causal` is the first port whose **detector had to move**. The causal
`Fold` sat inside `strategies_old/structure.py`, which `strategies/` may not
import, and retyping it would have put the rule's whole claim - that nothing
reads a bar which has not closed - in a second copy that drifts. It is in
`facts/structure.py` now and the production rule, `origins.py`'s `smc-zones`
gate and the port all read one object; `tests/test_rules_structure.py` asserts
they are the same object rather than equal ones. It is also the first port with
a **warm path** (`request_bars` into `on_historical_data`, because the fold
needs 508-939 bars before its first break) and a **bar clock** exit, which is
a third exit source the decision above does not name: step 7 of this rule is a
1,440-minute hold and no venue facility holds one.

## Consequences

- **The signal becomes a pure function, and that is what makes it testable.**
  `Identity.residual` began as a method reading `self.config`, and
  `Actor.config` is not writable from Python, so it could not be tested at
  all. Taking its inputs explicitly is what let eleven tests pin it, including
  the orientation bug that silently cost production half its triangles.
- **Nothing in `simple/` is wired into the node and nothing trades.** The list
  that has to close before any of it replaces a live rule is journalling and
  refusal accounting; sizing and exits are done.
- **Not established: that a Nautilus trailing stop survives the MT5 bridge.**
  The bridge has its own trailing handler and `market-execution-ignores-sl-tp`
  records execution semantics differing per instrument. That is a measurement
  against the bridge, and it gates the whole migration.
