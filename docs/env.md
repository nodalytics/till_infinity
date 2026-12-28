# Settings

Every environment variable `till_infinity` reads, with the prose that used to
live in `.env.example`. That file is values only now, so a reader diffing a
deploy against it sees settings rather than paragraphs.

`tests/test_env_example.py` keeps the two in step **both ways**: a setting the
node reads and the example omits fails, and so does a name the example carries
that nothing reads. That test is the contract; this file is the explanation.

Copy `.env.example` to `.env` and edit. **Real environment variables win over
that file**, so a proper deployment is never overridden by a stray `.env` - and
a setting that looks ignored is usually one the environment is already setting.

Each default here is the one the code resolves when the variable is absent,
blank where that default is empty, and the tail of `.env.example` is generated
from the readers rather than written: the block it replaced had rotted into
`PRICES_SOURCES= chosen = tuple(n.strip(` and named 79 variables nothing reads.

## What trades

### `TRADING_DIR`

Default: `.data/trading`

Where trading keeps the day. The **only** thing this service persists, and
each part of it exists because losing it cost something:

* the high-water mark of every open position - without it a restart reset
  `_best`, break-even never fired on a move already earned, and the trade
  gave it all back. Nine trades reached 1R and lost; six closed at a full
  stop.
* the day's realised total and any halt. A fresh `Guard` has `day = ""`, so
  the first roll after a restart cleared the running loss, lifted the halt,
  and reset `opening_equity` to whatever equity was showing - a lower base,
  from which a further full daily loss was allowed. There were ten deploys
  on 2026-09-04.
* what the strategies have learned about each other, which is the only
  genuinely learned state here. Pressure and trend rebuild from the market
  in minutes; a ranking does not.

### `TRADING_LIVE`

Default: `1`

**`TRADING_LIVE` is the only thing that arms this.** The section used to be
headed "only read when TRADING_ENABLED=1", and nothing reads
`TRADING_ENABLED` - the desk connects, reconciles, subscribes and computes
either way, and `node/live._arm` is what decides whether the risk engine
leaves `HALTED`.

### `TRADING_RPYC_PORT`

Default: `18812`

### `TRADING_ACCOUNT_EQUITY`

Default: `10000`

metatrader-terminal exposes an account endpoint and the client finds it.
The older mt5-api does not, and then risk has nothing to size against unless
this is set. Harmless either way; the client says when it falls back to it.

### `TRADING_MT5_LOGIN`

Default: *(the code's own)*

The native terminal. Blank credentials mean "whatever is already logged in",
which is the normal case on a desktop.

### `TRADING_SYMBOLS`

Default: `EURUSD,GBPUSD`

What to trade, in the broker's own spelling. **Case matters**: `EURUSD`
works and `eurusd` 404s on every quote poll, leaving the desk up and
trading nothing. List them with:
  curl -H "X-API-Key: $TRADING_MT5_API_KEY" localhost:8000/api/v1/symbols/

Live only. Discovery and backtests take `--feeds` and read the store
directly, so they are not limited by this.

Commas are the only separator once one is present, because a broker symbol
may contain a space and Deriv's synthetics all do. Whitespace still works
when there is no comma. A single spaced name needs a trailing comma:
  TRADING_SYMBOLS="Volatility 75 Index,"
Without one, "Volatility 75 Index" used to become the three symbols
Volatility, 75 and Index - three desks on instruments no venue lists, with
nothing raised. That shape now raises instead.

The spelling is the broker's and is case-sensitive: EURUSD works where
eurusd is a 404. The venue logs any configured symbol the terminal does
not list, and says when it lists the same name under a different case.

### `TRADING_STRATEGIES`

Default: `zones`

Which decision rules run. `strategies/_leaves.RULES` is the authority:

    bands  zones  origins  structure_break  breakout  impulse  identity
    inventory_skew  macd_pullback  rsi  sma_cross  acceleration  bb_reversion
    conformal_reversion

The last six are indicator rules, **registered so they can be measured and not
because they are ready**. The default stays `zones`; naming one of them runs an
unmeasured rule, and `research/docs/indicator-rules.md` says what would have to
be true first.

**An unknown name raises on start** rather than running nothing, so a retired
name - `smc-bos-causal`, `statespace-surprise`, `cycle-turn`, `level-scalp` and
the rest - will crash-loop the node rather than quietly book nothing. Three
deploys were built, tagged, health-checked and ran none of the code they
claimed before this raised.

**Every name here gets its own desk per rule per symbol per clock.** A faster
clock is not free and the cost is arithmetic, not taste: a desk's recurring
work is a bar close, so a 5m desk closes three times as often as a 15m one and
`node/desks.cost_of` charges it three units against `TRADING_DESKS_PER_CORE`.
Measured on a 1.8-core instance, 150 weighted units is about 0.53 cores - so 5m
on 30 symbols across five rules is 600 units, 2.12 cores, and would throttle. A
throttled desk has late quotes, and a late quote is the one input every gate
trusts.

Neither the clocks nor the instruments are set here. A rule declares both on
its leaf in `strategies/_leaves.py`, as `clocks` and `symbols`, because both are
measurements about the rule: a 5m rule whose coin twin is identical and whose
cost has doubled belongs off that clock, and `deriv_binary` can only price
underlyings its venue lists contracts on. `TRADING_SYMBOLS_<INTERVAL>` and
`TRADING_STRATEGIES_<INTERVAL>` are **refused**, not ignored - see
`desks.retired_knobs`, and `TRADING_SYMBOLS_<VENUE>` is unaffected.

A rule that names no instruments trades everything the deploy carries, so
`TRADING_SYMBOLS` stays the answer to "what does this account trade".

### `TRADING_SYMBOLS_FOR_<RULE>` and `TRADING_SYMBOLS_FOR_<RULE>_<VENUE>`

Takes one rule off some instruments and leaves the others alone:
`TRADING_SYMBOLS_FOR_BANDS="cryBTCUSD,R_75"` runs `bands` on those two while
every other rule keeps the whole book. It **narrows and never adds** - a name
the venue does not carry is dropped, not opened.

The `_<VENUE>` form overrides it for one venue, the way `TRADING_SYMBOLS_<VENUE>`
does for the book, and falls back to the shared key when unset. **Multi-venue
deploys need it.** Two brokers name the same instrument differently - Deriv's
API says `R_75` where its own MT5 server says `Volatility 75 Index` - so a
shared rule list meets the second venue's book, keeps nothing, and that venue
builds no strategies while looking healthy: subscribed, quoting, execution
connected, and silent. That is what `TRADING_VENUES=DERIV,MT5` did on
2026-12-19, and `docs/specs/2026-12-19-per-venue-rule-symbols.md` is the record.

Both forms split the way every symbol list splits - **commas win over spaces**,
so a single spaced name needs a trailing comma (`"Volatility 75 Index,"`).

**The order is a decision, not a set.** Several rules run together and the
first taker wins, so a rule that is another one plus extra refusals can only
ever see what the permissive one declined - and it declined those for reasons
the stricter one would decline too. Listed second it never trades, and nothing
looks wrong: it loads, it reports as enabled, it books nothing for ever.
Start-up warns where it can see this. Most selective first, permissive last.

What makes them compete for one slot is the one-position-per-instrument guard,
which is scoped to the instrument rather than to the rule - see
`docs/oms-type.md`.

### `TRADING_ARB_*`

The `graph_arb` desk, which runs only when `TRADING_STRATEGIES` names it. It is one desk:
`TRADING_SYMBOLS_FOR_GRAPH_ARB_<VENUE>=BTCUSDT` (or `BTCUSDT-SPOT` on Bybit) on the venue it
should live on, and it trades the books listed here on any venue the node carries.

| key | field | default |
| --- | --- | --- |
| `TRADING_ARB_MARKETS` | instrument ids of the spot books in the graph, e.g. `ETHBTC.BINANCE,BTCUSDT-SPOT.BYBIT`; the node loads them | none, which stops the desk |
| `TRADING_ARB_FIRE` | `true` sends orders; anything else records each cycle it would have sent | off |
| `TRADING_ARB_HOMES` | assets a cycle starts in and residuals return to | `USDT` |
| `TRADING_ARB_MAX_LEGS` | most legs a cycle may have; `0` is no cap | 3 |
| `TRADING_ARB_MIN_EDGE` | net edge after taker fees, as a fraction | 0.0005 |
| `TRADING_ARB_FEES` | `VENUE=fraction` taker fees; unnamed venues use the instrument's | instrument |
| `TRADING_ARB_MAX_NOTIONAL` | per-cycle cap in the home asset | 50 |
| `TRADING_ARB_DAILY_LOSS` | the family's UTC-day loss that halts it | 10 |
| `TRADING_ARB_STALE_MS` | a book older than this is absent | 500 |
| `TRADING_ARB_LATENCY_BUDGET_MS` | refuses while the order round trip is slower | 300 |
| `TRADING_ARB_LINK_VENUES` | `true` joins one asset held on two venues, so a cycle may cross them; off keeps each cycle on one venue | off |
| `TRADING_ARB_UNLINK` | assets never joined across venues: a ticker two tokens share, or a coin whose transfers are closed | none |
| `TRADING_ARB_BANDS` | `NODE=low:high` holdings per asset and venue, e.g. `USDT@BINANCE=20:200` | none |

Its legs spend inventory already on each account, so every asset a cycle passes through has
to be held there first; a leg that ends short is traded back to a home asset at market. It
is exempt from `TRADING_MAX_POSITIONS` (its legs hedge each other) and carries its own caps
in `risk/arb/limits.py`.

### `TRADING_UPBIT_*`

The `upbit_listing` book, which runs only when `TRADING_STRATEGIES` names it: short a coin's
USDT perp at the close of the sixth hour after Upbit opens a KRW market for it, long beta x BTC
on the same venue, for 168 hours or a +50% stop. The rule and every number in it are
quant-research `research/specs/2026-12-28-upbit-listing-short.md`; none is a setting.

| key | field | default |
| --- | --- | --- |
| `TRADING_UPBIT_SLEEVE` | USDT the book trades from; each listing's coin notional is 1/150 of its equity (sleeve, realised and marked) | 0, which refuses to start |
| `TRADING_UPBIT_VENUES` | Binance USD-M and Bybit linear venues it may trade, in tie-break order | `BINANCEFUT,BYBIT` |

One desk: name `TRADING_SYMBOLS_FOR_UPBIT_LISTING_<VENUE>=BTCUSDT-PERP` (`BTCUSDT-LINEAR` on
Bybit) for the first venue listed; a desk anywhere else stops at start. Every listed venue loads
all its instruments, since the coin is not known until Upbit lists it, and a venue the node
does not carry is left out of the choice and logged.

The smallest useful sleeve is set by the hedge: BTCUSDT's minimum is about 100 USDT on
Binance and 0.001 BTC on Bybit, so a beta-1 hedge needs a 100 USDT short, a 15,000 sleeve; a
smaller one rests most listings as `hedge_below_minimum`. The book's kill switch is
`risk/upbit_listing.py`: the 90-day loss halt stops entries until `upbit_listing:halt` is
deleted from the node's cache and the node restarted, which also restarts the 90-day window.

### `TRADING_MAX_HOLD_POSITION_S`

Default: `345600`

The longest a position-style trade may be held. Four days, so `cycle-turn`'s
72-hour thesis is not cut short by a ceiling written for a scalp - which is
how `snap` lost: closed by the timer rather than by being right or wrong.

### `TRADING_RISK_FRACTION`

Default: `0.0025`

### `TRADING_SPIKE_ABOVE`

Default: `0.8`

The risk switch: size to TRADING_SPIKE_FLOOR when the instrument's 14-bar
true-range average is at or above this percentile of its own last 1,500 bars.
Leave it off. It helps fixed-size positions (crash-timing.md), but stops here
scale with ewma_tr_bps, and in that R it beats halving a random fifth of
positions in 1 of 18 cells unstopped and 0 of 18 with a stop; lowering
TRADING_RISK_FRACTION cuts the tail more. At 3m it mostly tracks the session
clock. See research/docs/session-switch.md. Off at 0.

### `TRADING_SPIKE_FLOOR`

Default: `0.5`

### `TRADING_DAILY_LOSS_FRACTION`

Default: `0.03`

### `TRADING_MAX_POSITIONS`

Default: `4`

### `TRADING_MAX_PER_SYMBOL`

Default: `1`

### `TRADING_MIN_RR`

Default: `0.0`

Off. Re-verified 2026-08-27 over 47,676 production touches joined to the
signals that produced them: 0.908R ungated against 0.868R at the 1.2 floor
that was live, and monotonically worse as the floor rises. The quality
difference is 0.047R; the volume difference is everything - it refused 40,421
of 47,676 calls to gain nothing.

The ratio is |net_push| / risk_vol, so a high value is substantially a small
risk_vol - a tight stop. `Level.stop_for` states the principle it violates:
"a stop inside it is a stop inside the noise - it gets hit by the level
working." The structures-side gate was removed on 2026-08-17 for the same
reason; this is the trading side catching up.

### `TRADING_MIN_PROBABILITY`

Default: `0.58`

### `TRADING_MIN_EDGE`

Default: `0.15`

Must stay above reactions.MIN_EDGE (0.10) or it can never fire - every call
on the bus has already cleared that. See docs/edge.md for where 0.15 is from.

### `TRADING_MAX_SPREAD_FRACTION`

Default: `0.25`

### `TRADING_LOSS_COOLDOWN_S`

Default: `900`

### `TRADING_MAX_HOLD_S`

Default: `1800`

### `TRADING_FX_QUIET_NY`

Default: `16-19`

FX-only vetoes in New York's clock (research/docs/vetoes.md): no FX entries in
the close-and-rollover hours or the first hour after the Sunday open. Deriv
and metals are unaffected. Empty / 0 turns each off.

### `TRADING_FX_SUNDAY_OPEN_MIN`

Default: `60`

### `TRADING_MAX_SWAP_FRACTION`

Default: `0.25`

The most of a trade's target its expected overnight swap may take, over the
strategy's planned hold (research/docs/carry.md). Only holds crossing the 17:00
New York rollover are priced, from the broker's own swap terms (triple on its
triple day); Deriv's annual rate hits both sides. 0 turns it off.

### `TRADING_ZMA_GATE`

Default: `1`

cycle-scalp's z-score veto: refuse a call the attention-weighted z-score leans
against. On by default, and it acts only on a feed whose own record has at
least TRADING_ZMA_MIN_CALLS settled calls and clears the e-process below, so it is silent where the reading is a coin or worse. 0 turns it off.

### `TRADING_WEEKEND_FLAT_S`

Default: `0.0`

Flatten an open position this many seconds before its market shuts, and
refuse a new one inside the same window. A Friday close is two days during
which the stop cannot be touched, so the only thing bounding the gap is a
price nobody can move. Needs SessionCalendar, which the node registers only
when this is set; an instrument that never closes - crypto, the synthetics -
and one whose week is not yet learned both read as "do nothing". 1800 is
thirty minutes. 0 is off.

### `TRADING_CACHE_REDIS`

Default: *(the code's own)*

Keep the engine's cache in a Redis so a restart does not forget the orders and
positions this process knows about. `host` or `host:port`; 172.17.0.1 is the
docker bridge gateway, the same address the MT5 tunnel binds. Empty is off and
off is an in-memory cache, which is what this desk has always run.

What it fixes: on 2026-11-21 a position opened at 10:35, the container
restarted at 11:24, the engine re-discovered the position by reconciliation
and attached it to a synthetic order - so when its stop fired at 11:32 the
closing fill matched nothing and the position became a phantom.

What it does not fix: `exits.Held` lives on the strategy, so a restarted
position is known but still unmanaged - no trail, no break-even, no clock.

### `TRADING_CACHE_ACCOUNT_EVENTS`

Default: `0`

`1` writes every account state event to the cache's Redis. Off, none is
written: Nautilus keeps the whole list and cannot delete from it, and the Bybit
account alone sent about 21,000 a day, ~25 MB of Redis and of memory at each
restart. Nothing is lost that is read - every venue sends its balances on
connect, before reconciliation, and nothing here reads an account's past events.
In memory, events older than an hour are purged every 15 minutes either way.

### `TRADING_CACHE_REDIS_PASSWORD`

Default: *(the code's own)*

The cache's password. Set one. The cache runs on a private docker network with
no published port, so reachability is the first control and this is the
second - but this keyspace is the desk's own view of its open orders and
positions, and writing it is writing what the desk believes it holds. An
unauthenticated writer could make the desk carry a position that does not
exist, or forget one that does.

### `TRADING_SHADOW_GATES`

Default: `1`

The five confirmation gates research/docs/confirm.md left standing, shadowed:
each matching level signal gets the gate's verdict and the hypothetical trade
written to the journal, and nothing is traded, refused or resized on it. Settle
them with research/harness/shadowreport.py. 0 turns the recording off.

### `TRADING_ZMA_MIN_CALLS`

Default: `200`

### `TRADING_ZMA_MIN_ACCURACY`

Default: `0.52`

### `TRADING_ZMA_FEEDS`

Default: `100`

A feed earns when an anytime-valid betting e-process against a coin reaches
FEEDS / ALPHA - valid however often the record is re-read
(research/docs/zma-conformal.md).

### `TRADING_ZMA_ALPHA`

Default: `0.05`

### `TRADING_NEWS_BEFORE_S`

Default: `600`

Standing aside. All three fail open: no calendar means no blackout, fewer
than three venues reporting means no dislocation check, no drift signal means
no pause. A collector restarting must not stop the system trading.

Seconds, not minutes, and wider after the print than before it - before, the
job is only to not be holding when the number lands; after, the spread is at
its widest and the first move often reverses.

### `TRADING_NEWS_AFTER_S`

Default: `900`

### `TRADING_RELEASE_IN_HOLD`

Default: `0`

A US release blacks out gold, BTC and all seven majors, because the dollar is
on one side of every one of them.

The gap those two leave, and a gate for it. They are windows around the
*entry*; a trade has a duration. A 15m signal meant to be held two hours can
open 11 minutes before a print - one minute outside the blackout - and hold
straight through it, and those held-through trades are the ones that did
worse: 32 of 36 ensemble rows, by a median 0.19R. This refuses an entry when a
high-importance release lands inside the strategy's own planned hold.

Off by default, and refusing rather than shrinking, for the same reason: the
strong part of that figure is 32 of 36 rows agreeing in *direction*, while
0.19R is a median across rows rather than a calibrated per-trade cost. Switch
it on and watch what it refuses. See research/docs/directional-questions.md,
where this is the only input in the study that changed outcomes.

### `TRADING_RELEASE_HOLD_CAP_S`

Default: `14400`

How far ahead it will look, in seconds. Four hours, the window the release
effect was measured over - a daily swing should not be refused for a print two
days out, and beyond this there is no measurement to act on.

### `TRADING_MAX_DISLOCATION_BPS`

Default: `8`

Our broker against the six venues `prices` already collects.

### `TRADING_MAX_SPREAD_RATIO`

Default: `2.5`

### `TRADING_DRIFT_PAUSE_S`

Default: `900`

### `TRADING_MAX_CURRENCY_EXPOSURE`

Default: `0.005`

Net exposure per currency, as a fraction of equity. max_positions counts
tickets; this counts the trade they add up to - long EURUSD + GBPUSD + AUDUSD
is one short-dollar position at three times the risk. Harmless on gold and
BTC alone; load-bearing the day the majors are switched on. 0 disables.

### `TRADING_MIN_STOP_VOL`

Default: `1.0`

The least a stop may sit from the level, in volatility units. Fair value is a
distribution and volatility is its width, so a stop inside one unit is inside
the estimate's own noise and is taken by ordinary movement rather than by the
thesis failing. Applied from BOTH anchors - the level and the fill - because
entry is a market order and can land most of the way to a level-anchored
stop, and sizing measures from the fill.

### `TRADING_MAX_HOLD_SWING_S`

Default: `21600`

### `TRADING_HOLD_EXTENDS_AT`

Default: `1.0`

### `TRADING_MAX_HOLD_MULTIPLE`

Default: `4.0`

### `TRADING_BREAK_EVEN_AT`

Default: `1.0`

Moving a stop once the trade is on. Both OFF by default and deliberately so:
each cuts the loss tail and each cuts winners, and nothing here has measured
which dominates. Turn them on to run the experiment, not because they sound
prudent. If you use these, switch the mt5-api trailing handler off - two
things moving one stop on different clocks will race.

### `TRADING_BREAK_EVEN_TICKS`

Default: `2`

### `TRADING_TRAIL_VOL`

Default: `1.0`

### `TRADING_TRAIL_SIGMAS`

Default: `0.5`

### `TRADING_HOLD_MAX_SPREAD`

Default: `0.5`

Scaling out. The push distribution is wide - median 2.24v, p90 4.93v - so one
exit has to pick which half of it to serve. Banking part at the modelled push
and running the rest serves both. A position that cannot be split into two
tradeable halves runs whole rather than being closed entirely.
The broker's own minimum stop distance is not checked when the order is
built - it is checked against the price when the order lands. A eurgbp buy
was refused with a stop of 0.00022 against a 0.00020 minimum: the old
hard-coded 10% margin was two points, which a quiet cross covers between
deciding and sending. The spread is added on top, because a buy fills at the
ask and its stop is measured against the bid.
Momentum, as a filter rather than a strategy. `max_against_vol` lives on the
strategies that asked for it and refuses an entry while a run is still going
against it. This is the stricter half: after a pullback, the move must have
turned back in the trade's favour before the entry is taken.

Only applied after a pullback, and that is not a detail: momentum at a level
is adverse by construction - price arriving at support is falling, which is
what arriving means - so requiring favourable momentum on arrival would
refuse every support buy. After the pullback the same reading means the fall
has not finished.
Trend context (structures/trend.py). Measured 2026-08-27 over 54,143
resolutions and the strongest separation found here: levels in the most
trending decile break 1.4% of the time and return 1.149R, against 11.3% and
0.807R in the chop. It holds inside every interval and strengthens as the
timeframe slows (+0.081 on 1m, +0.245 on 15m).

A trend does NOT run levels over - breaks are rarest where the trend is
cleanest. It makes levels hold harder and pay more, so this is a
pullback-in-trend effect and "trade the trend" would have the sign backwards.

Two shapes, both here so they can be compared. The floor refuses chop; the
sizing leans with the whole curve instead of a cliff edge, is bounded because
0.34R justifies leaning rather than doubling, and is applied to
`risk_fraction` so every cap downstream still binds.
Sizing for the stop we get rather than the stop we place. Measured across the
stopped trades in the journal: realised loss is 1.09R against the 1.00R they
were sized for, and the decomposition puts most of it on the way out - entry
slippage +0.025R, exit slippage +0.062R. A broker stop is a market order once
triggered, so it fills through the spread; that half is a property of stops.

What this corrects is the risk budget, not the returns. Positions get ~8%
smaller and losses land where they were meant to. Without it every stop
breaches the budget by the same constant.
A tighter stop, only for an entry that waited for its level.

Scored over resolved touches, a 0.5v stop with a 1.5v target returns +1.785R
against +0.630R for the 1.05v/2.53v pair production actually places. But
`min_stop_vol` exists because a stop inside one volatility unit is taken by
ordinary movement, with two live trades cited for it.

Both are right, and they measure from different places: the replay measures
from the LEVEL, and a market entry is not at the level. A 0.5v stop from the
level is a real stop; the same from a fill already 0.3v past it is 0.2v of
room. So the tighter stop is worth exactly what the entry is worth, and a
parked entry is the only kind that is actually at the level.

Needs TRADING_PULLBACK_FRACTION above zero to do anything at all. Only ever
tightens - a larger value than the ordinary floor is capped, not applied.
Do not pay the spread to leave on the clock.

Found live: an aus200 position was quoted bid 8998 / ask 9051 out of ASX
hours - 53 points against a normal 1 to 2, and against the trade's own 8.89
of risk. A long marks at the bid, so it showed -61 on a 19 budget while its
true mid had not reached the stop, and the hold clock was minutes from
turning that arithmetic into a realised loss.

TRADING_MAX_SPREAD_FRACTION already refuses to ENTER on a wide spread. That
is the easy half - an entry can always wait. This is the other half.

Measured against the trade's own risk rather than a baseline spread, which
is self-calibrating and needs no history. Bounded by MAX_HOLD_MULTIPLE, so a
permanently wide instrument cannot hold a position open forever.

### `TRADING_PARKED_STOP_VOL`

Default: `0.5`

Stop distance, in volatility units, for an entry that WAITED for its level.
Zero keeps the ordinary stop; this only ever tightens, never widens.

The replay's best cell is a 0.5v stop with a 1.5v target, +1.785R against the
+0.630R of the pair production places - and TRADING_MIN_STOP_VOL exists
because a stop inside one unit dies to ordinary movement. Both are right:
the replay measures from the LEVEL, and a market entry is not at the level.
A parked entry is, which is what waiting buys, so the number applies there
and nowhere else.

Measured on gold at 4400 (one unit $4.40), entry parked below its support:

  fill past the level    off       at 0.5v
  0.0v                   1.11v     0.61v risk, R:R 1.26 -> 2.28
  0.3v / 0.6v            1.00v     0.50v risk, R:R 1.40 -> 2.80
  1.0v                   1.00v     refused, "through"

The refusal is the cost, not a bug: a long filling a full unit below its
support has a fill past the price the stop is anchored to. With
TRADING_ENTRY_EDGE_VOL at 1.5 and a median entry 0.91v from its level, a
typical rest fills ~0.6v past and is safe; the quartile already close to its
level fills past 1.0v and is declined rather than taken with a stop already
behind price.

Bounded to holds under 300s whatever this says, which keeps a short-hold
grid's number off a swing.

### `TRADING_STOP_SLIPPAGE`

Default: `0.09`

### `TRADING_MIN_EFFICIENCY`

Default: `0.3`

### `TRADING_TREND_SIZING`

Default: `0.3`

### `TRADING_REQUIRE_TURN_VOL`

Default: `0.5`

### `TRADING_PROBABILITY_PERCENTILE`

Default: `0.0`

### `TRADING_MIN_BASE_RATE`

Default: `0.0`

### `TRADING_REQUIRE_CANDLE`

Default: `1`

Candlestick confirmation at the level - hammer, shooting star, engulfing. The
bar must touch the level and close on the trade's side. Costs the entries
that never get confirmed.

### `TRADING_CANDLE_TOLERANCE_VOL`

Default: `0.25`

### `TRADING_STOPS_LEVEL_MARGIN`

Default: `1.25`

### `TRADING_SCALE_OUT_AT`

Default: `1.0`

### `TRADING_SCALE_OUT_FRACTION`

Default: `0.5`

### `TRADING_STALE_AFTER_S`

Default: `300`

Closing a trade that never started. The median touch resolves in eighteen
seconds and 84% inside five minutes, against holds measured in half hours. A
position still at its entry long past that is giving noise time to reach the
stop, which is a losing trade arrived at slowly.

### `TRADING_STALE_MOVE`

Default: `0.25`

### `TRADING_REENTRY_MAX`

Default: `1`

Re-taking a setup a sweep interrupted. Six of twelve stopped trades later
reached their target, by 3.7R to 25.7R. What re-arms is the signal, back
through every gate - not the intent, which the stop already contradicted.
Needs TRADING_PULLBACK_FRACTION above zero: at a stop, price is at the worst
point the trade has seen, so re-entering at market buys the extreme.

### `TRADING_APPROACH_MIN_VOL`

Default: `0.8`

Trading toward a level (approach-scalp).

### `TRADING_APPROACH_MAX_VOL`

Default: `6.0`

### `TRADING_APPROACH_BUFFER_VOL`

Default: `0.25`

### `TRADING_APPROACH_MIN_REACH`

Default: `0.20`

### `TRADING_NOTIFY`

Default: `1`

Announcements. Gated three ways because the three messages have very
different volumes, and all of them still pass through the notification
filter - if NOTIFY_SHAPES has been narrowed, `trade` has to be in it.

### `TRADING_NOTIFY_FILLS`

Default: `1`

### `TRADING_NOTIFY_CLOSES`

Default: `1`

### `TRADING_NOTIFY_DECLINES`

Default: `0`

### `TRADING_MAGIC`

Default: `777701`

The BASE of a magic band, not a single number. The base itself means
"ours, strategy unknown"; each strategy stamps base+n so a position at the
broker says which one opened it, and ownership is the band base..base+999.
Positions outside it are never touched. Copying to a second ACCOUNT? Keep the
same base. Running a second PROCESS against one account? It needs a different
one, or the two will reconcile each other's trades.

### `TRADING_TARGET_R`

Default: `0.0`

Give every accepted intent a target at this multiple of its own risk, where
its rule shipped none. Off at 0.

Three live rules set `target=0.0` on purpose and say why in the same words -
"a target invented here would be a different rule with better arithmetic" -
and `smc_bos_c_L50|M15|N20|time` names its exit in the rule, where the
`time` is a 16-bar clock rather than a price. So this is a policy floor
applied after the decision, in `Desk._sized`, and every rule's own code path
is identical when it is off.

Each of those rules was measured on a stop-or-clock exit, so a target
changes the exit and therefore the expectancy. Floored intents carry
`target_floored` in their features so a later study can split on it rather
than averaging two different rules.

### `TRADING_FORECAST_BAND`

Default: `0`

Floor every stop at the one-bar volatility-forecast band. Off.

The forecast is a decaying average of **true range**, which `profile.py`
records beating `vol_bps`, `garch_bps`, `ensemble_bps`, `forecast_bps` and
`range_bps` in every cell over 11,797 recorded calls. The band is
`quantiles.student_stop` at dof 3 to 5, which held on 64 of 64 out of
sample where no Gaussian band did.

**A floor, never a replacement.** A rule's stop distance is part of what was
measured about that rule, so this widens a stop the forecast says is too
tight and leaves a wider one alone: on a steady 20-pip 15m bar the band is
30 pips against a rule's own 60, so it binds under about 1.5 units. Widened
intents carry `stop_floored_from` in their features, and `TRADING_TARGET_R`
then measures R against the floored stop rather than the rule's.

Only the **one-bar** band is measured. The same band over a 96-bar hold is
295 pips, five times the rule's own, so `forecast.band` defaults to one bar
and multi-bar scaling is flagged unmeasured in the module.

### `TRADING_RELEASE_BAND`

Default: `0`

Scale that band by the scheduled-release calendar. Needs
TRADING_FORECAST_BAND; off alone it does nothing.

`news-volatility.md` measured realised volatility against a matched control
over 191 instrument-events: 0.789x in the two hours before a print, 2.424x on
the print's own bar, 1.762x at +30m, 1.349x at +1h, 1.120x at +2h and 0.920x
at +4h - below normal. Every interval excludes 1.0 and both halves of the
sample agree in sign at every horizon.

The multiple scales **Q and never R**: it widens the stop a volatile window
deserves and never touches a side. `break-features.md` measured that the
calendar moves volatility and does *not* move the probability a level breaks.

A multiple below 1.0 cannot tighten a stop - this is a floor, so the quiet
windows simply stop it binding. The multiple is recorded as
`release_vol_multiple` whenever a print is in reach, including when it did
not bind, so a later study can split on proximity instead of averaging two
regimes.

Needs the news collector's store. ReleaseWatch opens it read-only at
TILL_NEWS_DB, or /app/.data/news/news.db, and publishes every half hour; with
no store a desk sizes exactly as it did without a calendar.

### `TRADING_SIZE_CEILING`

Default: `1.0`

The most the measured scalers may size *up* to, as a multiple of
TRADING_RISK_FRACTION. 1.0 is reduction-only, which is what every deployment
ran before this existed, so off is a true no-op.

Only by_volatility is written to return above 1.0, and the reason is that it
is the only lever whose upper half is the *same measurement* as its lower
one: target / vol is one formula, and clamping it at 1.0 keeps the cut when
an instrument is loud and discards the increase when it is quiet. A desk that
halves at twice the target and never doubles at half of it runs a lower
average risk than TRADING_RISK_FRACTION claims, by an amount no setting
records.

Every other scaler's upper half would be a new claim nothing measured: more
edge earns more size, above the high-water mark earns more size - and the
second of those is a martingale.

Inert without SIZING_MULTIPLIERS naming `volatility` and
TRADING_VOLATILITY_TARGET_BPS set, because there is then no reading to size
up on. TRADING_MAX_RISK_MONEY still binds after it, so this raises the
fraction and never the stated per-trade loss in cash.

### `TRADING_MT5_TRANSPORT`

Default: `http`

`http` polls; `push` is one WebSocket per symbol and the bridge polls
centrally for any symbol with no EA attached, so the request count stops
scaling with the universe. It stays `http` by default because that is what
every existing deploy runs, and a default that changes the transport under a
working desk is not a default.

### `TRADING_BACKEND`

Default: `auto`

# everything runs - sizing, stops, journal - and
                           # fills are simulated against the live quote.

Which terminal. Left alone it picks what the host can reach: the native
MetaTrader5 package if it imports (Windows, or a Wine prefix with a Windows
Python), the bridge if a URL is set, paper otherwise. `trading doctor` prints
the table and says which was chosen and why.

### `TRADING_FILLING`

Default: `IOC`

### `TRADING_FOLLOWERS`

Default: `second=http://host:8000|key`

Extra terminals that copy every filled decision, as name=url[|api_key].
Risk is replicated and lots are not - each account re-sizes against its own
equity, because 0.05 lots on a 2,000-unit account is five times the risk it
is on a 10,000-unit one.

### `TRADING_INTERVAL_WEIGHT`

Default: *(the code's own)*

### `TRADING_MT5_API_KEY`

Default: *(the code's own)*

### `TRADING_MT5_API_PATH`

Default: `/api/v1`

### `TRADING_MT5_PASSWORD`

Default: *(the code's own)*

### `TRADING_MT5_QUOTE_SOURCE`

Default: `poll`

Where quotes come from: poll, ticks or push. Default poll.
  poll  - ask each symbol for its latest tick every MT5_POLL_SECONDS. A
          *sample*: a quote that moved and moved back between two polls never
          happened. Seven symbols at 0.25s is 28 requests a second, and the
          count scales with the universe - sixty-six would be 264.
  ticks - complete, up to one interval late.
  push  - one WebSocket for every symbol. The bridge polls centrally for any
          symbol with no EA attached, so the request count stops scaling.
          Needs a bridge with /api/v1/stream.

### `TRADING_MT5_SERVER`

Default: *(the code's own)*

### `TRADING_MT5_TERMINAL`

Default: *(the code's own)*

### `TRADING_MT5_URL`

Default: `http://localhost:8000`

The bridge - github.com/nodalytics/metatrader-terminal - MT5 under Wine behind
FastAPI. This is the Linux path.
Host and port only - the venue adds `/api/v1` itself, so including it
gives `/api/v1/api/v1` and every route 404s.

### `TRADING_RISK_PLAN`

Default: `standard`

level-scalp        the call as published - stop beyond the level, target the push
  confluence-scalp   only levels another timeframe agrees on, wider stop
  momentum-scalp     only calls agreeing with three speeds of recent edge
  approach-scalp     buy up to the level above, sell down to the level below
  sweep-aware        level-scalp, unless the stop sits in front of liquidity
  fade-to-value      the distance from spot to the best-evidenced level
  swing-level        a 4h/1d/1w level, triggered as low as 15m
  snap               the same call, held for seconds rather than half an hour
  thesis-only        the stop moved out to a circuit breaker; exits on target
  runner             the target moved out past the push; the trail exits it
  inverse            the same calls, traded the other way - a control
  council            four agents, different reasoning modes, discuss once

The council needs a model credential like `agents` does, and costs eight
model calls per signal considered (four voices, two rounds). Any failure
reads as an abstention.

Risk. The plan sets every limit consistently; any variable below that is
actually set wins over it. `trading plans` prints what each commits to.

### `TRADING_RPYC_HOST`

Default: `127.0.0.1`

Auto prefers whichever is closest to the terminal: in-process, then the
module proxied over RPyC, then the HTTP bridge, then paper.

RPyC - a Windows Python inside the Wine prefix serving the MetaTrader5
module, which this process gets a proxy of. Faster than the bridge and with
the whole API rather than the wrapped subset. The `mt5linux` package packages
it; `wine python -m rpyc.utils.server --port 18812 ThreadedServer` is the
server. Needs `uv sync --extra rpyc`.

NEVER point this at a server on a public interface: allow_all_attrs makes it
a remote-code-execution service by design. Localhost, a private network, or
an SSH tunnel.

### `TRADING_STOP_OVERSHOOT`

Default: *(the code's own)*

### `TRADING_STYLE`

Default: `both`

Scalps, swings, both or neither - a coarser switch that filters whatever the
list above selected. 'none' runs the service and takes no trades, which is a
state worth having and is announced loudly because it looks like a fault.
Swings are swing-level, runner, approach-scalp and fade-to-value: the names
lie, and the last two hold for four hours.

### `TRADING_AGE_BREAK_RISK`

Default: `1`

### `TRADING_AGREEMENT_SHARE`

Default: `0.0`

### `TRADING_BASKET_GIVE_BACK`

Default: `0.0`

### `TRADING_BASKET_MOMENTUM`

Default: `0.0`

### `TRADING_BASKET_SPARE_PROGRESS`

Default: `0.0`

### `TRADING_BASKET_STOP_FRACTION`

Default: `0.0`

### `TRADING_BASKET_TAKE_FRACTION`

Default: `0.0`

### `TRADING_CONSENSUS_MIN`

Default: `2`

### `TRADING_CROWDING_SHARE`

Default: `0.0`

### `TRADING_DEVIATION`

Default: `20`

### `TRADING_DRAWDOWN_HALT_AT`

Default: `0.0`

### `TRADING_DSR_REQUIRED`

Default: *(the code's own)*

### `TRADING_EDGE_FULL_AT`

Default: `0.0`

### `TRADING_ENTRY_EDGE_VOL`

Default: `0.0`

### `TRADING_ENTRY_PENDING`

Default: *(the code's own)*

### `TRADING_EVALUATE_ALL`

Default: `0`

### `TRADING_FADE_BUFFER_VOL`

Default: `0.25`

### `TRADING_FADE_MAX_DISTANCE_VOL`

Default: `8.0`

### `TRADING_FADE_MIN_DISTANCE_VOL`

Default: `1.5`

### `TRADING_FADE_MIN_TOUCHES`

Default: `4.0`

### `TRADING_HEARTBEAT_S`

Default: `60.0`

### `TRADING_LADDER_PATH`

Default: *(the code's own)*

### `TRADING_LADDER_SECONDS`

Default: `900.0`

### `TRADING_LIVE_EPISODES`

Default: *(the code's own)*

### `TRADING_MAX_AGAINST_VOL`

Default: `0.0`

### `TRADING_MAX_BREAK_RISK`

Default: `0.0`

### `TRADING_MAX_CHASE_VOL`

Default: `1.0`

### `TRADING_MAX_PUSH_VOL`

Default: `25.0`

### `TRADING_MAX_RISK_MONEY`

Default: `0.0`

### `TRADING_MAX_SPREAD_RISK_FRACTION`

Default: `0.16`

### `TRADING_MAX_STOP_SCALE`

Default: `3.0`

### `TRADING_MIN_LOT_CEILING`

Default: `0.0`

### `TRADING_MIN_HOLD_S`

Default: `0.0`

### `TRADING_NOTIFY_RESTS`

Default: `1`

### `TRADING_PAPER_EQUITY`

Default: `10000.0`

### `TRADING_PAPER_SPREAD_BPS`

Default: `2.0`

### `TRADING_PARALLEL`

Default: `0`

### `TRADING_PSR_REQUIRED`

Default: *(the code's own)*

### `TRADING_PULLBACK_BARS`

Default: `10.0`

### `TRADING_PULLBACK_FRACTION`

Default: `0.0`

### `TRADING_PULLBACK_MAX_VOL`

Default: `4.0`

### `TRADING_PULLBACK_MIN_GAIN`

Default: `0.25`

### `TRADING_PULLBACK_MIN_SWEEP_RATE`

Default: `0.1`

### `TRADING_PULLBACK_MIN_WICKS`

Default: `2.0`

### `TRADING_PULLBACK_SIGMAS`

Default: `0.5`

### `TRADING_QUIET_HOURS`

Default: *(the code's own)*

### `TRADING_REGIME_BAND`

Default: `0.0`

### `TRADING_REGIME_FLOOR`

Default: `0.5`

### `TRADING_ROOM_BTC_TURN_BREAKEVEN`

Default: `0`

When room's BTC filter turns from on to off, an open long in profit, spot or
perp, has its unfilled buys cancelled and its stop moved to break-even. Off,
nothing moves and each long it would have moved is logged and counted as
`btc_turn_kept`. The partial, trail, target, the shorts' own turn and every
other exit are unchanged. The operator's exit choice: dropping it read +0.020R a
trade over 2,848 paired trades, deflated 0.67, so not significant
(`quant-research` `research/docs/room-brainstorm-results.md`, H8).

### `TRADING_ROOM_WEEKEND_REST`

Default: `0`

`room` opens no new long on a signal whose hour closes on a UTC Saturday or
Sunday, and declines it as `weekend_rest`. Shorts are untouched. Off, those
longs are bought and counted as `weekend_would_rest`, the forward control.
Measured on Binance spot 1h, 2023-01 to 2026-12: weekend longs -0.015R over
668 trades against +0.223R on weekdays; pre-registered in `quant-research`
`research/specs/2026-12-28-room-weekend-rest.md` before it is turned on.

### `TRADING_RETRIES`

Default: `3`

### `TRADING_SESSION_BARS`

Default: `1400`

### `TRADING_SESSION_MARGIN_S`

Default: `60.0`

### `TRADING_SHADOW_WINDOW`

Default: `1.0`

### `TRADING_STALE_QUOTE_AFTER_S`

Default: `300.0`

### `TRADING_STOP_HOLD_SCALING`

Default: `0.0`

### `TRADING_SWEEP_MAX_EXPOSURE`

Default: `0.8`

### `TRADING_SWEEP_MAX_RATE`

Default: `0.35`

### `TRADING_SWEEP_MIN_HISTORY`

Default: `6.0`

### `TRADING_TARGET_BUFFER_VOL`

Default: `0.0`

### `TRADING_THESIS_STOP_VOL`

Default: `4.0`

### `TRADING_TIMEOUT`

Default: `15.0`

### `TRADING_UNCONFIRMED_SIZE`

Default: `1.0`

### `TRADING_VENUES`

Default: *(the code's own)*

### `TRADING_<VENUE>_LEVERAGE`

Default: 1

Bybit, and Binance USD-M: the leverage set on each perpetual before this node's first order
on it; an opening order waits until the venue confirms it. An entry's own `leverage=<n>` tag
wins over it. `carry` reads its own `leverage` setting for its margin limit, so the two should
agree.

### `TRADING_<VENUE>_PRODUCT`

Default: `futures` on Binance, `linear` on Bybit

Which of the exchange's accounts a Binance or Bybit venue trades. `spot` makes it
the spot account: `BTCUSDT.BINANCE` rather than `BTCUSDT-PERP.BINANCE`, and
`BTCUSDT-SPOT.BYBIT` rather than `BTCUSDT-LINEAR.BYBIT`. Read like the key and
the network: `TRADING_BINANCE_SPOT_PRODUCT` for the venue `BINANCE_SPOT`, then
`TRADING_BINANCE_PRODUCT`. **An unknown word is refused at start**, naming the
variable: `spot,linear` on Binance once silently became USD-M futures. On Bybit
`spot,linear` serves both books to one client, which `carry` needs (Nautilus allows one
execution client per venue); the account is then MARGIN and a `-SPOT` pair is still read
as spot.

Binance cannot serve both books to one client, so its perps are a second venue,
**`BINANCEFUT`**: list it beside a spot `BINANCE` and it is the `binance` kind on USD-M
futures, whatever `TRADING_BINANCE_PRODUCT` says, on `TRADING_BINANCE_ENV` and the
`TRADING_BINANCE_API_KEY`/`_SECRET` pair unless `TRADING_BINANCEFUT_*` overrides them.
It carries no desk of its own unless `TRADING_SYMBOLS_BINANCEFUT` names one, and loads
every perp while `room` runs on the spot venue. Room's perp side - A2-fail shorts, the
`TRADING_ROOM_LONG_VENUE=auto` chooser, the perp books it reads before an entry - then
trades `<COIN>USDT-PERP.BINANCEFUT`. The client sets each perp to isolated margin and the
entry's leverage before the order goes, and denies the entry if Binance does not confirm
either; it publishes `ISOLATED_MARGIN` only when the account is not in Multi-Assets mode,
and each perp's first-bracket leverage cap, which the public screen cannot read. The account
needs futures enabled, one-way position mode and single-asset margin.

  TRADING_VENUES=BYBIT,BINANCE,BINANCEFUT
  TRADING_BINANCE_PRODUCT=spot

`carry` does not use it yet: Nautilus 1.231's Binance adapter neither subscribes nor
requests funding rates, which its decision reads.

On spot the rules are **long only**: a short is declined and recorded as
`spot_long_only` in `strategies/_spot.py`, never sent. The stop is held by the
node (Nautilus's order emulator) and goes out as a market sell when the bid
crosses it, and a size is cut to what the free quote balance buys. The emulator
lives in the process, so without `TRADING_CACHE_REDIS` a restart drops the stop
of a long it leaves open.

  TRADING_VENUES=BINANCE_SPOT
  TRADING_VENUE_KIND_BINANCE_SPOT=binance
  TRADING_BINANCE_SPOT_ENV=demo
  TRADING_BINANCE_SPOT_PRODUCT=spot

### `TRADING_VOLATILE_ONLY`

Default: `0`

### `TRADING_VOLATILE_RULES`

Default: *(the code's own)*

Which rules the screen gates. Empty is **every** rule, which is rarely what
is wanted: the screen is a scalping filter and `smc-bos-causal` holds 96 bars
- `structure.HOLD_MINUTES // 15`, a full day - against `vol-impulse`'s 16.
Gating the long rule restricts it to a universe its own measurements were
never taken on.
  TRADING_VOLATILE_RULES=vol-impulse,zones

### `TRADING_VOLATILITY_TARGET_BPS`

Default: `0.0`

The screen admits the **union** of two sets: the loudest `share` by median
bar range and the cheapest `cost_share` by round-trip spread, both in basis
points of the close. An instrument gets in by moving a lot *or* by being
cheap, and the per-trade cost gate still refuses anything that cannot pay -
so the screen is the coarse filter and the gate does the fine work with the
actual numbers.

**The two criteria pull against each other here**, which is why the cost half
exists: ranking by range selects for cost too, because the spread on this
book scales with the range. The first live ranking, on 2026-11-10, admitted
oil, crypto and exotic metals - including `BNBUSD`, which cannot clear its
own cost gate at 18% of target against a 10% ceiling. Exotic round trips run
0.40 to 0.97 of a **whole bar range**.

So the union can be close to no filter at all when the sets are disjoint, and
the screen logs its realised size every pass - `union N of M` - rather than
leaving it to be inferred. The shares are code constants
(`screening.SHARE` 0.3 and `screening.COST_SHARE` 0.2), not variables.

**The screen warms from history, and it has to.** `_rank` will not rank an
instrument until it has 20 bars of that instrument's own, and
`Desk._volatile_enough` refuses every signal until a ranking exists - so
without a history request this flag is a **five-hour trading halt after
every deploy** at a 15-minute base. Measured on 2026-11-10: the screen came
up at 19:04 and at 19:19 reported "no instrument with 20 bars yet, of 38
subscribed" while four signals were refused as `no-ranking`.

## Journal

### `JOURNAL_DB`

Default: `.data/journal/journal.db`

## Node and service

### `STRUCTURES_ROLLOVER_MASK`

Default: `1`

FX touches are neither opened nor resolved in 16:55-17:10 New York, the daily
rollover, whose spread spike prints wicks through levels (research/docs/rollover.md).
0 turns the mask off.

### `NOTIFY_SHAPES`

Default: `level,drift,agent,trade`

What reaches a channel. Everything is allowed unless narrowed, and a level's
own severity is not enough on its own: a stale feed and a level call can both
be `warning` while being different things to a reader, and a stale feed
re-fires every few seconds for as long as it stays stale. All of that belongs
in the journal, little of it on a phone.

A shape missing from this list is dropped **silently** at the filter, which is
how every `statespace` card was discarded while the path itself worked.

### `TILL_NEWS_DB`

Default: `/app/.data/news/news.db`

Where ReleaseWatch finds the news collector's store, read-only. The container
sees the volume at /app/.data, which is the default; set this only to point a
host-side run at a copy. An absent store is empty rather than an error.

### `ALLOW_BACKTEST_HERE`

Default: *(the code's own)*

### `CORPUS_DIR`

Default: *(the code's own)*

### `CORPUS_FEEDS`

Default: *(the code's own)*

### `CORPUS_INTERVAL`

Default: `15m`

### `CORPUS_VENUE`

Default: *(the code's own)*

### `DIAGNOSTICS_EVERY_SECONDS`

Default: `3600`

### `NODE_CONNECT_TIMEOUT`

Default: `240`

### `NODE_DISCONNECT_TIMEOUT`

Default: `30`

### `NODE_PORTFOLIO_TIMEOUT`

Default: `30`

### `NODE_POST_STOP_TIMEOUT`

Default: `10`

### `NODE_RECONCILE_TIMEOUT`

Default: `30`

### `NODE_STALL_EXIT`

Default: `900`

### `NODE_START_DEADLINE`

Default: `420`

### `NOTIFY_MIN_INTERVAL`

Default: *(the code's own)*

### `STATESPACE_BARS`

Default: *(the code's own)*

### `STATESPACE_INDICATORS`

Default: *(the code's own)*

### `TILL_STATUS_PATH`

Default: *(the code's own)*

### `TILL_PROTECTION_PATH`

Default: *(the code's own)*

Where the execution client writes down the stop and target the **broker
confirmed**, so a position that goes naked across a restart can still be
repaired. Defaults beside the status file, on the image's volume.

The sweep copies the cache's own stop order, and reconciliation rebuilds a
position *without* the bracket legs that protected it - so on 2026-11-10 a
live XAUUSD short reported "no stop at the broker and no stop order in the
cache to copy" every sixty seconds and had to be given a stop by hand. The
cache is still consulted first, because a trailing stop moves there.

### `TRADER_ID`

Default: `TILL-001`

## Backtest

### `BACKTEST_SWAP`

Default: `1`

Report the overnight financing a backtest's positions owed. On.

The catalogue's only cost is in its quotes - one per bar at the close,
straddled by the feed's measured median spread - which is the round-trip
cost and was the whole cost a run had ever paid. So a rule holding for a
week was measured as though holding were free, while the live desk pays
domain/swap.py's rates and Guard already refuses a trade whose expected swap
would take a quarter of its target.

On top of the spread, never instead of it: a 15m rule crosses no rollover
and owes nothing, and swap alone would make every intraday rule read free.

The catalogue carries no broker swap, so every rate comes from the Deriv
fallback table measured on 2026-09-30, which covers the synthetic indices
and not FX. Positions held overnight with no rate are counted separately,
so a missing number cannot be read as a free hold. Set 0 to reproduce a
result measured before this existed.

### `BACKTEST_BALANCE`

Default: `10000.0`

### `BACKTEST_CURRENCY`

Default: *(the code's own)*

### `BACKTEST_LEVERAGE`

Default: `30.0`

## MT5 terminal and bridge

**Every `TRADING_MT5_*` setting below takes a venue suffix**, and that is how
a second terminal is added: `TRADING_MT5_URL_DERIV` beats `TRADING_MT5_URL`,
so a second account is named by what differs rather than by restating
everything. `node/live._env` upper-cases the venue into the variable name,
because a mixed-case one would be missed in silence - which, for a
credential, means connecting to the wrong account.

### `MT5_POLL_SECONDS`

Default: `0.25`

How often the data client asks the bridge for a quote, per symbol, when
`TRADING_MT5_QUOTE_SOURCE=poll`. **Seven symbols at 0.25s is 28 requests a
second and sixty-four would be 256**, on a two-core instance through a
tunnel.

## Alerts

### `DISCORD_WEBHOOK_URLS`

Default: `alerts=https://discord.com/api/webhooks/...`

These are read by the node and were deleted from this file earlier the same
day as "documented but read by nothing". They were not: the check that said
so walked for `_flag("X")`-shaped reads and missed `_names(_env("X"))`, which
is how `strategies/config.py` and the venues read most settings - and the
test written to catch exactly this shared the same blind spot, so it passed.
`tests/test_env_example.py` now knows the wrapper and pins a wrapper-only key.

The prose is the original, recovered from before the deletion.

### `TELEGRAM_AUTO_CHATS`

Default: `0`

### `TELEGRAM_BOT_TOKEN`

Default: *(the code's own)*

### `TELEGRAM_CHAT_IDS`

Default: `signals=@till_infinity_signals`

A public channel can be addressed by its @username - no numeric id needed,
and the bot must be an administrator of it with "post messages" allowed.

### `TELEGRAM_DM_CHAT_IDS`

Default: *(empty)*

The operator's private chat, in the same `[label=]address[|min-level]` form.
When set, Telegram splits in two: trade signals (`signal` and `signal_close`,
room's and NFI's BUY, CLOSED and NOT TAKEN) go to `TELEGRAM_CHAT_IDS` only, and
every other notification goes here only. The alert filters and caps apply to
this route; signals keep their own `NOTIFY_SIGNALS` guard. Empty sends
everything to `TELEGRAM_CHAT_IDS`. A private chat's id is the user's own
numeric id: message the bot once, then see "Finding Telegram chat ids" in
`docs/notifications.md`.

### `ALERTS_MINIMUM_LEVEL`

Default: *(the code's own)*

## News sources

### `FRED_API_KEY`

Default: *(the code's own)*

Monetary policy from the St. Louis Fed: balance sheets, the curve, and the
daily breakevens that price inflation between monthly CPI prints. Required
for the `fred` source - the keyless endpoint answers 400.

### `FRED_SERIES`

Default: `DGS10,DGS2,T10YIE`

### `NEWS_DB`

Default: `.data/news/news.db`

### `NEWS_DIR`

Default: *(the code's own)*

### `NEWS_SOURCES`

Default: `rss,forexfactory,tradingview,headlines,imf,fred`

Which providers to poll. Empty takes the default set; `fred` is not in it
because it refuses to start without a key rather than collecting nothing.

### `NEWS_USER_AGENT`

Default: *(the code's own)*

## Price store

### `PRICES_BROKER_SYMBOLS`

Default: `Volatility 75 Index,Step Index,Boom 1000 Index`

Positioning from the CFTC's Commitments of Traders - who is actually holding
the contracts, reported weekly rather than inferred from price. No key. It is
the only *observed* supply-and-demand data reachable from this broker feed,
which has a spread and no book behind it. Add `cot` to NEWS_SOURCES.

Tuesday's positions, published Friday, so the freshest reading is three days
old. See research/positioning.md for what that is likely to be worth.

Instruments only the broker carries, read from the terminal over the MT5
bridge. Synthetics have no underlying, so no venue quotes them and this is
the only way to reach them - and they are the only thing here that trades at
a weekend.

This list and `SYNTHETICS` in trading/config.py have to agree. Trading
registers what is in the code; prices collects what is named here. Set one
without the other and you get an instrument that resolves and has no prices,
or a feed that quotes and cannot be traded.

Which ones is a measured question, not a taste: see research/catalogue.md.
In volatility units - what `charge_spread` actually deducts - the synthetics
cost 0.170v to cross against FX's 2.267v, which is the opposite of what the
raw point spreads say. A scalp whose expected push is one or two units cannot
pay two units to get in and out.

## Logging and health

### `LOG_LEVEL`

Default: `WARNING`

## Risk and sizing

### `RISK_ORDER_RATE`

Default: `10/00:00:01`
