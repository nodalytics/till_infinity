# Findings: what this research program has established

A synthesis of every study in [`README.md`](README.md), as of 2026-09-30 (updated after the last study merged). Each claim links to the doc
that measured it. Read this first. The individual docs carry the numbers, methods and caveats.

**For the studies of 2026-10-04 to 2026-10-06, read [desk-summary-2026-10.md](desk-summary-2026-10.md).**

## The one-paragraph answer

**This desk can forecast risk. Direction, with one thin exception (crypto trend-following, [`battery.md`](battery.md)), it cannot.** Everything that survived our
controls predicts *how much* price will move: shocks, volatility, band touches, the calendar's
volatility clock. It survived deflation for the number of trials too
([`lopez-de-prado.md`](lopez-de-prado.md)). Nothing that predicts *which way* has survived.

Across all the entry styles, confirmations, strategies and borrowed methods tested:
- no production strategy beats a random pick of its own signals ([`triage.md`](triage.md));
- the live record is −36.1R over 207 trades.

The infrastructure and the risk tooling are real assets. A return-generating strategy is not yet one
of them.

## How we test, and why it matters

Every result here passed or failed the same discipline. Most of the "discoveries" it killed would
have shipped without it.

- **Walk-forward by time,** with both halves reported, and thresholds pre-registered before the run.
  An operator's *own* pre-registration may overrule this - the five-theories design of 2026-12-10
  said in terms that an out-of-sample failure is a rejection and not an adjustment, and it was
  honoured ([`five-theories.md`](five-theories.md)) - but the house default is the next line.
  **Halves that disagree are information, not a verdict** - the operator's standing instruction of
  2026-11-07: *"the regime check is necessary but not important, given strategies and findings are
  meant to be regime specific sometimes."* A mechanism that works in one regime is still a
  mechanism. When the halves differ, the question is which half we are in now and whether anything
  observable says so - a gate, not a rejection. Deploying across a disagreement without naming it
  is a bet on the regime rather than on the edge, and is sized as one.
- **Controls we generate ourselves:** iid Student-t walks, and GARCH walks where clustering matters.
  **Deriv synthetics are a real market, never a control** (a rule set on 2026-09-29): what we score is
  the feed as served, not the generator Deriv publishes.
- **Costs** are charged at every step, in the production volatility unit.
- **Multiple testing** is controlled with Benjamini-Hochberg within a study, and by deflation across
  the program ([`lopez-de-prado.md`](lopez-de-prado.md)). About 405 effective trials put the
  expected best null t near 3.0, so a single "t = 3.5" is not evidence. **Within a study the same
  arithmetic applies to any best cell**: a best-of-42 surface cell faces a bar of t 2.21 and a
  best-of-84 bucket 2.47, so `|t| > 2` is the wrong threshold for anything a grid chose. Added
  2026-12-11 after five studies printed best cells raw; no verdict moved, because all five were
  null.
- **A shuffled twin and a deflation are different corrections.** The twin prices a *mechanism* and
  the trial count prices the *choosing*, so a swept grid owes both, and a twin's own best cell is
  itself a max-of-N draw - which makes real-best against twin-best the like-for-like pair, not
  real-best against 2.0.
- **The twin's seed is swept, not fixed.** One draw is a null point with its own sampling error, so
  a single shuffled catalogue cannot say whether a gap of +0.014 differs from zero in either
  direction ([`twin-seeds.md`](twin-seeds.md)). Added 2026-12-11.
- **Over-controlling is not the safe direction.** A control that kills a real effect costs what a
  missing control costs and is harder to notice, because the output looks like rigour. Four
  specifics now in AGENTS.md: a dead gradient does not kill a uniform level; cost is never charged
  on an existence test (the 5m floor is 0.062 ATR against 4h's 0.006, so a cost-charged 5m null is
  not a statement about the market); a leak from overlapping windows lives in the standard error,
  not the sample, so weight by uniqueness instead of discarding 92% of it; and a cross-instrument
  gate must be cost-matched or a failure is the floor rather than an absence.
- **The walk comparison caught harness biases more than once:**
  - a triggering path leaking into the "selection" and "timing" split (t 12-25 on memoryless walks,
    [`indicators.md`](indicators.md));
  - future-conditioned trade selection ([`bandrace.md`](bandrace.md));
  - resting limits walked at their level price ([`triage.md`](triage.md));
  - an hour-late confirmation window ([`confirm.md`](confirm.md)).

## What works: risk forecasting

| Finding | Evidence | In production |
|---|---|---|
| Shocks are visible before they happen, on real markets | AUC 0.73-0.76 held out; Deriv and walks about 0.5 ([`anomalies.md`](anomalies.md)). Bar range and tick volume add +0.014 more (year-long hold-out, both halves, every real family; walks' volume adds nothing) ([`shockvolume.md`](shockvolume.md)) | Frozen boosted model, retrained fortnightly, on the cards |
| Adaptive conformal percentiles hold their coverage | AgACI keeps P90 at 89.1-89.6% at 50 bars where one-step ACI slips to about 88% ([`conformal.md`](conformal.md)) | The envelope's corrector, taught from stored history |
| A boosted quantile envelope beats the history one on FX | Pinball −3.8/−4.2/−5.9% (5/20/50 bars), regime-flat coverage; most of the gain corrects a noisy volatility unit ([`gbm-envelope.md`](gbm-envelope.md)) | FX 15m, retrained fortnightly |
| Deriv's Volatility, Jump and Step follow their published laws | Realise 0.99-1.01 of the named sigma; the law beats the empirical envelope ([`deriv-variants.md`](deriv-variants.md)) | Envelope quoted from the law |
| Volatility has a weekday × hour clock | FX out-of-sample profile corr +0.96; cuts next-hour error 5-6% ([`calendar-returns.md`](calendar-returns.md)) | Vol clock (FX, crypto) and a card line |
| Volatility expansion out of compression can be called; the calendar is the only other precursor that adds | AUC 0.798 held out (both halves), walks 0.55-0.58; 3.7x the base rate in the top decile. Of 15 candidate sensors only the calendar ahead added (+0.017); its duration is predictable at the onset (rank corr 0.70) ([`expansion.md`](expansion.md)) | Card line and fortnightly retrain contest (2026-10-01) |
| Whether a band is touched is forecastable; which band comes first is not | FX touch skill +0.056 to +0.087 over geometry ([`bandrace.md`](bandrace.md)) | Superseded by the boosted bands: a stated 20% touch rate |

## What does not work: direction

| Idea | Verdict | Doc |
|---|---|---|
| Lagging indicators (RSI, stochastics, Bollinger, MAs, MACD, Fibonacci) as entry timing | 0 of ~170 cells; waiting for a reclaim *costs* 0.07-0.13 vol on FX 15m | [`indicators.md`](indicators.md) |
| Entries that avoid "stopped, then it went our way" | Real (about 40% of stops) and identical on walks: stop geometry, not stop-hunting | [`stophunt.md`](stophunt.md) |
| A TA confirmation layer (45 gates, 9 timeframe pairs) | 17 of 8,366 cells, and 4 of the 5 survivors fail deflation | [`confirm.md`](confirm.md), [`lopez-de-prado.md`](lopez-de-prado.md) |
| Meta-labeling under purged CPCV | AUC 0.541 on markets and 0.541 on walks | [`lopez-de-prado.md`](lopez-de-prado.md) |
| Wider stops at constant risk | A smaller trade, nothing more | [`widestop.md`](widestop.md) |
| Limit or pullback entries | The winner's curse is exactly the size of the better price | [`limitfills.md`](limitfills.md) |
| Weekend gaps | Big gaps are predictable (AUC 0.60) but two-sided; the Friday reversal is real (+2 bps) and the Sunday spread eats it | [`fridayflag.md`](fridayflag.md), [`gaptrade.md`](gaptrade.md) |
| FX time of day, carry, safe havens | Ranaldo fails; the broker keeps the carry; havens move with the shock, not after it | [`fxtod.md`](fxtod.md), [`carry.md`](carry.md) |
| Calendar drift | None beyond the rollover's quote artefact | [`calendar-returns.md`](calendar-returns.md) |
| Chan: stationarity filter, FX cointegration, time-series momentum | All null; the EURGBP triangle is quote arbitrage that nets −18.5 Sharpe | [`chan.md`](chan.md) |
| Game-theoretic edges (focal points, crowding, stop-runs) | Real traces, already priced | [`game-theory.md`](game-theory.md) |
| LLM specialist agents forecasting direction | AUC 0.48-0.50; they behave like fixed priors | [`agents.md`](agents.md) |
| An LLM deciding trades from the card | A fade rule with a thin skip; +0.035R over random at best (t 0.8) | [`agent-trading.md`](agent-trading.md) |
| VPIN (order-flow toxicity) | Null on real Binance taker flow and on tick volume: it adds nothing plain volume does not | [`vpin.md`](vpin.md), [`lopez-de-prado.md`](lopez-de-prado.md) |
| A breakout straddle armed by the expansion alert (B1), or by unrecovered stress (F2) | B1 halves the unarmed loss, but gross it is the same (-0.024 vs -0.030R): the gain is spread, not move. F2 is worse than its null | [`expansion.md`](expansion.md) |
| Trading the expansion alert without direction (brackets, hedged pairs) | Real markets mixed to negative; the Deriv positives were bar-fill optimism on Boom, Crash and Range Break. Breakouts from compression commit no more than on random walks ([`expansion.md`](expansion.md)) | [`expansion.md`](expansion.md) |
| Order-book depth, trade composition, taker flow and open interest (crypto) | Add nothing to the expansion alert; flow calls no side on rows known in advance (an apparent 0.558 was selection bias) | [`expansion.md`](expansion.md) |
| Crypto perps in freqtrade: funding fade, funding stamp, compression breakout | None beats its coin twin in both halves; fading extreme funding does worse than a coin | [`../freqtrade/README.md`](../freqtrade/README.md) |
| TA indicators traded as strategies (21 rules, every family, 15m-1d) | 15 of 323 cells survived; on fresh instruments only crypto trend rules hold up (10 of 12 beat their coin; one passes everything, crypto 4h CCI at +0.06R a trade). FX, metals and stocks: nothing ([`battery.md`](battery.md)) | [`battery.md`](battery.md) |
| ML choosing which indicator trades to take | Lifts markets +0.07R but walks +0.28R: fails its control ([`battery.md`](battery.md)) | [`battery.md`](battery.md) |
| 1R attainment and pre-expansion physics (fatigue, rheology, foreshocks) | No setup reaches 1R more often than on walks; no physics sensor predicts expansion or clean escape ([`expansion.md`](expansion.md)) | [`expansion.md`](expansion.md) |
| Indicator strategies on real ticks (1m-15m, with timeframe alignment), and the Deriv candidates on ticks | Drift Switch trend-following beats a coin on all three Drift Switch indices but nets negative on its sisters; the Deriv brackets were fill optimism; alignment helps in only 45% of cells ([`battery.md`](battery.md)) | [`battery.md`](battery.md) |
| The production strategies themselves | Gross −0.10 to +0.03R, none beats random selection | [`triage.md`](triage.md) |

## Could we build a mutual fund from this?

Not as an active trading fund. And our risk forecasts do not make a better volatility-managed fund
than the standard recipe ([`fund.md`](fund.md)).

**The empirical test:** 8 ETFs (stocks, bonds, gold, commodities, real estate), 2006-2026.

- **Our forecasts add nothing here.** Volatility targeting, risk parity and HRP driven by our
  volatility and envelope forecasts tie the textbook EWMA version in all 20 comparisons. Our tools are
  built for intraday bars and do not carry over to daily portfolio risk.
- **The shock overlay made it worse** (Sharpe 1.25 -> 0.95). Shocks go both ways, so de-risking on
  them cuts exposure to good moves too.
- **Standard volatility management does work:**
  - SPY's worst drawdown falls from -55% to -26%, and 2008 from -46% to -15%;
  - HRP at 10% volatility draws down -19.5% against 60/40's -29.9%, and was roughly flat through
    2008.

  But 60/40 still has the best Sharpe (+0.77 against HRP's +0.66). The benefit is smaller drawdowns,
  not better risk-adjusted returns.

**What a fund would need** (sourced in [`fund.md`](fund.md), not legal advice; Nigeria is assumed
from the desk's time zone):

- investable assets on an exchange. CFDs and Deriv synthetics do not qualify;
- a licensed fund manager: Nigeria SEC Circular 26-1 (January 2026) requires N5bn of capital
  full-scope, or N2bn limited-scope, by June 2027;
- a custodian, trustee and auditor;
- typically 2-3 years of audited track record.

**The honest recommendation:**

- **The infrastructure is the asset,** as a research and risk platform or a risk-signal service.
- **If a fund is the goal:** run a transparent HRP or risk-parity ETF portfolio on paper, then with
  small proprietary capital, for 12-24 months with an audited record. Only then look at a private or
  regulated vehicle.

## What we found wrong, and fixed

- **The FX rollover spread spike was teaching the levels** ([`rollover.md`](rollover.md)).
  - 14.7% of FX outcomes resolved at 21:00 UTC, and 41-46% of FX 15m/30m outcomes fell in two hours.
  - Now masked: New York-anchored, with the wick trimmed and old records discounted.
  - FX entries are vetoed in the close-and-rollover hours and at the Sunday open
    ([`vetoes.md`](vetoes.md)).
- **"Earned it" gates acted on noise** ([`zeroskill.md`](zeroskill.md), [`zma-conformal.md`](zma-conformal.md)).
  - **ZMA gate:** a coin passed on one feed in five. It now uses an anytime-valid e-process, with 0-2%
    false passes under continuous checking.
  - **Policy:** it left its default in 100% of contexts on noise. It now needs a significant margin
    over a scored default.
  - **Cycles:** it scored +0.29 on walks. It is now judged against the walk baseline.
- **Configuration that disagreed with itself** ([`../../docs/environment.md`](../../docs/environment.md)).
  - Production dropped the fast bands' size brake. Fixed.
  - `TRADING_STRATEGIES` still resolves differently in the dataclass and `from_env`. Documented, and
    pending the strategy decision.
- **Four control defects in the levels and fuzzy line, 2026-12-10/11** - all self-caught, all
  disclosed in place rather than rewritten:
  - **a level study keyed on rounded price** collided distinct extremes, so a level's "first test"
    could be the fifth test of a different level; re-keying on the bar index of the extreme
    *reversed* the published conclusion ([`levels-papers.md`](levels-papers.md)).
  - **a block shuffle that wrapped circularly** made one artificial 148-sd join and a kurtosis of
    721 against the real series' 30.70; the conclusions already committed against it were disclosed
    ([`deep-4h-rerun.md`](deep-4h-rerun.md)).
  - **a twin without volatility clustering** cannot control for a rival explanation that *is*
    clustering: `|return|` autocorrelation +0.0008 against the real +0.0426, and with a twin that
    keeps it the whole gradient reproduces ([`deep-15m-rerun.md`](deep-15m-rerun.md)).
  - **one twin seed read as the null's value** across every study in the line
    ([`twin-seeds.md`](twin-seeds.md)).
- **Research bugs:**
  - a late-binding generator that labelled every bar with the last series;
  - crypto spreads read 1,000× too wide in the research layer. Production was unaffected.

## Open decisions and follow-ups

1. **Strategies** ([`triage.md`](triage.md)): whether to stop live trading on the 9 strategies with no
   edge, and judge the `cycle-*` strategies on a fresh journal. Left as is for now, by decision.
2. **Mondrian envelope:** built and off by default. Switching it on is one setting once memory
   headroom is confirmed ([`../../docs/deployment.md`](../../docs/deployment.md)).
3. **Shadowed confirmation gates:** recording live. Judge each at about 200 signals with
   `shadowreport.py`. Expect four of the five to be noise ([`lopez-de-prado.md`](lopez-de-prado.md)).
4. **Rollover re-check:** re-run `rollover.py` on a fresh journal a week or two after the mask
   deployed. The 21:00 share should fall from 14.7% to about 3-4%.
5. **Retraining workflow:** needs the `TRADING_MT5_API_KEY` secret and the `MODELS_SYMBOLS` variable.
6. **Stop-side gate** ([`verification.md`](verification.md)): no gate refuses a stop on the wrong
   side of the entry; it holds today only because every stop comes from `stop_for`. A one-line gate
   would make it a guarantee. Not yet decided.
7. **Deriv pivot shadow gate:** pivot signals publish (about 262 actionable a day), so this gate
   should reach 200 trades in about 8 days, the first of the five.
8. **Paper trade crypto 4h CCI** ([`battery.md`](battery.md)): the one indicator strategy that passed every test on fresh coins (+0.06R a trade). It goes to a freqtrade dry-run on Bybit perps, with a coin-flip twin and pre-registered kill checkpoints at 300, 600 and 1,200 trades. Confirming it needs about 2,200 trades, about two years. Not production.

## The cross-disciplinary programs

Every program on the [agenda](agenda.md) has now run. Each borrowed lens (topology, grammar,
information flow, ecology, causal inference, rituals, Chan, López de Prado, VPIN, stocks, LLM
agents) either rediscovered volatility clustering, which the shock forecaster already reads, or
found nothing. One did better: three independent studies ([`vpin.md`](vpin.md),
[`causal.md`](causal.md), [`infoflow.md`](infoflow.md)) converged on **volume** as information the
desk lacked. It is now in the shock forecaster ([`shockvolume.md`](shockvolume.md)). New
*information*, not a new transform of the same bars, is what moved the needle.

## What this means for the desk

- **Keep building on risk.** The forecasts that work support position sizing, stop placement,
  exposure limits and honest cards. That is also the only defensible basis for managing outside
  money: a volatility-managed portfolio, not a return-forecasting one. Even there, our forecasts tie
  the textbook EWMA recipe on daily ETFs ([`fund.md`](fund.md)).
- **Stop searching the same space.** Indicators, confirmations, entry timing and borrowed textbook
  strategies on these markets, bars and costs have been tested broadly and deflated. A new
  directional idea needs either new information (data the market does not already price) or
  cheaper execution. It should be registered, counted as a trial and deflated like the rest.
- **Trade less until something earns it.** Every strategy's loss is its spread. Fewer trades lose less.
  A strategy should go live only with a deflated, both-halves, beats-random record.
