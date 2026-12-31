# Risk: what is planned and not built

## Book protection and consistent profit taking

The operator's position: strategies manage exits one position at a time, so the
book can make a lot and give most of it back. On 2026-12-15 the open book on Deriv
reached about +$375 and fell to +$265 with every rule's exit working as designed.
All the signals are not wrong at once; the book-level view is the risk module's job.

### Built

- `basket.take_sigma` and `basket.stop_sigma` (`TRADING_BASKET_TAKE_SIGMA`,
  `TRADING_BASKET_STOP_SIGMA`, 0 is off): close everything when the floating total
  reaches k book sigmas up, or k down. `book_sigma` is the root sum of each
  position's opening risk, so it assumes independence and fires early on a
  correlated book.
- `strategies/_sweep.py`: the desk that carries out a `basket.close`, sweeps
  positions whose desk is not running, and closes all on the `close-all` flag file.
- **Re-entry after a basket close waits for the signal to turn.** On the first close
  (12:16 UTC, +$370.07 realised) the desks re-bought 10 of 13 positions at the next
  3m bar. The sweeper records each closed bet (instrument and side). A rule that
  reports its signal (`overlap.signalled`: `bands`, `acceleration`, `macd_pullback`, `conformal_reversion`) may re-enter only
  after that signal has read anything else. Every rule also waits a floor of
  `SweeperConfig.cooldown_minutes` (10). A record lapses after 24h.
- **Momentum against the book** (`TRADING_BASKET_MOMENTUM`, in volatility units, 0 is
  off): each held instrument's CUSUM over its shortest bars, signed against the
  position and weighted by opening risk; past the limit the whole book closes. It arms
  only once the open book has been 1 book sigma up (`momentum_arm_sigma`) and fires
  only while it is still in profit, so a book that has not won, or has given it back,
  is left to its stops. It is checked beside
  the sigma bands, before them.
- **The sigma bands read a capped net.** Each position's R is held to the book's
  median ± 2 robust sigmas (1.4826 MAD), never narrower than ±1R. So one spike or
  one collapse cannot cross a band alone.

### Planned

1. **Give-back in sigma units, both ways.** Once the book has been up at least `a`
   sigmas, close all if it falls `b` sigmas from its peak; and once it has been down,
   the mirror: close if a recovery stalls and it slides `b` sigmas from its best. `basket_give_back` exists as a share of
   the peak; the sigma form scales with how much is at risk.
2. **Selective, by momentum, instead of all or nothing.** When the book trips, read
   each position's momentum: let winners that have run deep keep running under their
   trail, cut the losers and the stalled. This replaces closing everything at +k sigma.
3. **Measure before trusting either.** Under a driftless walk every book exit has
   the same expectation (the 1/(1+N) arithmetic); what one buys is a smoother curve
   and a shallower drawdown. Replay each rule on the desk's own Deriv history
   (`profit_table`) against a random close at the same duty cycle, and report the
   book's Sharpe and drawdown beside the realised P&L, not P&L alone.
4. **Correlation in `book_sigma`.** Use the positions' return correlation, so ten
   longs on USD pairs count as nearer one bet than ten.

## Kill switches, one per book

Each book - `room`, NFI, the market makers, `carry`, `orderbook_imbalance`, `graph_arb` - needs
a kill switch that counts only its own positions, says whether it stops entries or flattens,
and resets by hand when the condition is persistent. Only `room` has a book-wide one today, and
it has no reset path. The audit and the 19 follow-ups awaiting approval are
`quant-research/research/docs/rest-and-kill-switch-audit.md`; the first is that the day halt
sees no Binance or Bybit close.

**The account switch is built** (`risk/account.py`, off until `TRADING_ACCOUNT_STOP_DRAWDOWN`
and `TRADING_ACCOUNT_FLATTEN_DRAWDOWN` are set): account equity across every venue, from its own
peak, stops entries at the first and flattens at the second, by hand reset only. It is the
first book rule that sees realised loss beside floating, which `TRADING_MAX_POSITIONS` and
`TRADING_DAILY_LOSS_FRACTION` were waiting on before they become dynamic. Still open:

- its cost against a random halt at the same duty cycle (`book-growth.md`), unmeasured;
- orders resting before a trip are not cancelled, and a fill on one opens a position;
- a funding payment, or a commission in a currency other than the settlement one, is not
  in position P&L and so not in its equity;
- the day halt's `REDUCING` admits an entry on an instrument held flat, so it stops adding
  to positions and not opening them; the account switch has its own gate for that reason.

## Re-entry after a basket close: two other readings of "the regime changed"

The signal reset is what is built. These two were considered alongside it and kept.
Each answers "is the situation that produced the closed bet over?" with a different
observable. Neither is measured; replay both against the signal reset, the 10-minute
floor alone, and no hold at all, on the desk's Deriv history.

1. **Volatility regime.** Hold the bet until the instrument's realised volatility
   moves into a different tercile of its own trailing distribution (quiet, normal,
   wild). Log volatility is the most persistent state measured on this desk: rho
   0.9963 to 0.9995, half-lives of 185 to 1,253 hours. So it is readable, and
   slow: expect a hold of hours, close to "no re-entry today". It is the one
   reading that conditions on a state rather than on P&L, which is the form an
   adaptive rule here can be measured in.
2. **A new price swing.** Hold the bet until price has pulled back at least 1 ATR
   against it from where the basket closed, so the next entry starts from a fresh
   setup rather than chasing the move just banked. It lives entirely in `risk/` and
   needs no rule to report anything. It is a price proxy, not a regime, and its
   ATR multiple is one more parameter to count as a trial.

## Volatility state: forecast it, label it, let a rule choose it

The operator wants to take trades in high volatility, or to select per rule whether it
trades in calm, medium or high volatility, with the risk module forecasting the state
and listing it. None of that is wired today:

- `forecast.RangeForecast` (a decaying true-range average) is read only by market-making
  quotes through `floored`. `TRADING_FORECAST_BAND` is defined and read by nothing.
- `screening.VolatileScreen` publishes `topics.VOLATILE` (the loudest share of the
  instruments, ranked against each other), and nothing subscribes. `Desk._volatile_enough`
  is named in comments and does not exist, so `TRADING_VOLATILE_ONLY=1`, set on the live
  Deriv desk, gates nothing.
- `scaling.by_regime` and `by_spike` are defined and never called.

### Planned

1. **A per-instrument state actor in `risk/`.** On each closed bar, forecast the next
   hours' volatility (the `RangeForecast` unit, or log realised vol, which reads rho
   0.9963 to 0.9995) and label it calm, medium or high by its terciles over the
   instrument's own trailing window, never across instruments. Publish the label and
   the forecast on a topic, and list the current state per instrument on the
   dashboard.
2. **A rule-side setting, not a veto in `risk/`.** Each rule names the states it
   trades in (`TRADING_VOL_STATES_FOR_<RULE>=high`, default all); the entry checks the
   published label and logs a refusal with the state. An instrument with no label yet
   is refused only for a rule that asked for a state.
3. **Measure before switching it on.** Per rule and instrument, gross R by state on
   the lab, against a random state of the same duty cycle; report the trials and the
   deflated bar. A state that only trades less will look better on a losing rule.
4. **Retire what this replaces:** the unread `VolatileScreen` path,
   `TRADING_VOLATILE_ONLY`, `TRADING_FORECAST_BAND` and the uncalled scalers, once the
   state actor carries their job.

## A state score that sizes each trade

Combine the volatility, trend and regime states into one number per trade, and let it set
the size. The record and the measurements behind it are in `quant-research`,
`research/docs/state-score.md`.

    score = w1 * vol + w2 * trend + w3 * regime

- vol: calm -1, medium 0, high +1
- trend: with the trade +1, against -1, none 0
- regime: reverting -1, walk 0, trending +1

Then `size = 1 + k * score`, clipped to between 0.5x and 1x. With all weights at 0, every
trade is 1x, which is today's behaviour.

**The weights are per rule.** A trend follower and a reversion rule want opposite signs on
trend and regime; one shared `w2` would help one and hurt the other.

**Size, not a gate.** A score that decides take-or-skip is a conjunction of states, which
starves itself, and on a losing rule any gate that trades less looks like an improvement.
Sizing keeps every trade.

**The weights roll.** They are re-fitted on a trailing window (about 3 months, or a minimum
trade count per state, shrunk towards 0 when thin), each period's weights fitted only on
trades before it and used only after it. That procedure is what gets judged, walk-forward,
against random sizing at the same mean size; if it does not beat that, the weights stay at 0.

**Fitted weights are trials.** Fit on the first half of a window, read on the second, count
every combination tried, and compare the sized book with random sizing at the same mean size
(Sharpe and drawdown beside P&L). A weight stays non-zero only where its state survives the
second half.

## More market states for the detector

The operator's plan: add seven more states beside volatility, trend and regime, starting with
the first three. Each is published by the state component, selectable per rule like the vol
state, and enters the score with a weight that starts at 0 and earns a value only by beating
random sizing walk-forward.

**First: 1 to 3.** Their sign is the same for every rule (a late-session or a dear trade is
worse whatever the rule), unlike trend and regime.

**Built** in `risk/volstate.py`, read at the decision by `volstate.decision`, chosen by
`TRADING_{SESSIONS,COST,CALENDAR}_FOR_<RULE>` and weighted `session`, `cost`, `calendar` in
`TRADING_STATE_WEIGHTS_FOR_<RULE>` (late, wide and near score -1; every other label 0).
Every weight is 0 until it beats random sizing walk-forward.

1. **Session** (built): asia 0-7, london 7-13, overlap 13-17, new_york 17-21, late 21-24
   UTC, from the decision's clock. The RSI one-minute study put 37-85% of the 1m ridge's
   gross in the late hours, at -3.0 to -5.0R net there. FX and metals only; absent for
   synthetics, indices and crypto.
2. **Cost state** (built): the current spread over the instrument's own 7-day median
   (sampled once a minute from its quotes, 20 samples to warm), `wide` at 2x; and the
   round trip over the stop distance as `cost_share`, capped by
   `TRADING_MAX_COST_SHARE_FOR_<RULE>`. Absent on a feed with no book: Deriv quotes
   bid == ask, so it has no cost state.
3. **Calendar** (built): `near` from 2h before an important release to 4h after it
   (`releases.PROFILE`'s reach), from `ReleaseWatch`'s rows. FX and metals with mapped
   legs only; absent before a calendar is read.

**Then: 4 to 7.**

4. **Volatility direction**: short over long volatility, expanding or contracting.
   `scaling.by_regime` computes the ratio and is never called.
5. **Spike risk**: how likely a large bar is now. `scaling.by_spike` exists, uncalled.
   Boom/Crash, Jump indices, and FX at releases.
6. **Location in the range**: where price sits between the recent swing high and low, and how
   far it travelled to get there.
7. **Momentum against a position**: `basket.Momentum`'s CUSUM. Per position, not per
   instrument, so it suits an exit more than an entry.
