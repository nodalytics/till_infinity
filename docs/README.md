# Docs

| | |
|---|---|
| [todo.md](todo.md) | what is outstanding, ordered by what would change the numbers most |
| [idea.md](idea.md) | what the project is for, and the reasoning behind each part - the long version of the README's opening |
| [getting-started.md](getting-started.md) | **retired commands** - how the desk was used when it was a CLI over six services; install, first pull, keeping it current, reading the data back |
| [news.md](news.md) | headlines and the economic calendar - sources, two clocks, storage |
| [news-dedup.md](news-dedup.md) | **measured** - 7.8% of headlines are duplicates, 89% of them our own collection counting one outlet twice; the crowding signal is not there |
| [prices.md](prices.md) | OHLCV candles and realtime bid/ask across brokers - sources, storage, schema, library use. The commands in it retired with the collector |
| [notifications.md](notifications.md) | Telegram and Discord alerts - channels, level routing, chat discovery |
| [bus.md](bus.md) | **retired** - the message bus as it was: topics, publishing, fan-out, Redis. Nautilus's bus replaced it and nothing imports Redis now |
| [structures.md](structures.md) | **retired 2026-10-29** - online models over price: cross-venue anomaly, drift, persistence. `statespace/` is the successor and the measurements still stand |
| [levels.md](levels.md) | key price levels - PIP swings, Kalman tracking, per-side directional inference |
| [behaviours.md](behaviours.md) | **planned** - what price does at a level, which of it we already model under another name, and the three gaps worth building |
| [absorption.md](absorption.md) | **measured** - absorption and compression both fail to separate; three defects found on the way that matter more than the nulls |
| [magnet.md](magnet.md) | **measured** - levels do not attract price; 44 of 45 estimates negative, and the negative is selection rather than repulsion |
| [trading.md](trading.md) | trading the level calls - MT5 on Windows, a Wine bridge on Linux, paper unless armed; scalps and swings, session hours, origins, risk plans and the gates. Written against the retired service; the gates and the reasoning carried over to `strategies/` |
| [journal.md](journal.md) | the decision journal - reasoning, outcomes, exporting for training |
| [edge.md](edge.md) | **measured** - the 0.08 alert gate sits in a flat region and should be 0.11; a rolling quantile is worse than a constant, and why |
| [ledger.md](ledger.md) | what the journal can answer about money - per level, per instrument, per decision |
| [reading.md](reading.md) | how to read a level call: the fields, the push, what the numbers mean next to each other |
| [venue.md](venue.md) | **measured** - what this broker actually does, as distinct from what MT5 documents: a deal discards the stop it was sent, tick values are in the account currency, order ids namespace on the last hyphen, 725 names and 240 quotes |
| [tsmom.md](tsmom.md) | **measured 2026-12-13** - time-series momentum 7/14/30 on BTCUSD and ETHUSD. The broker charges **-20% and -15% a year on both sides**, which over an 8.25-day hold is 3.46 bps a basket-day against a +12.73 gross: financing is **3.4x the spread** and takes 30-38% of the edge, leaving +8.25 at **t +1.54**. BTCUSD alone nets +4.04 at t +0.79, and the last four years net +1.65 at t +0.29 where buy-and-hold nets +7.09. Listed in `LEAVES` so a forward record can be taken, and not promoted into the book |
| [oms-type.md](oms-type.md) | what `HEDGING` decides, and the three things that depend on it - the account hedges, so both clients declare it: every entry opens its own position, an opposite order opens rather than closes, and a reduce-only stop that names no position is rejected by the simulated venue, so the backtest cannot reproduce the stop a rule specifies. The one-position guard is keyed on the instrument rather than the strategy, so rules on one feed race for a slot |
| [deployment.md](deployment.md) | running it - the node, compose, or CI to a server; what it needs from a box |
| [impulse-pullback.md](impulse-pullback.md) | **measured** - the H4 impulse-imbalance rule built both ways: the midpoint limit beats a market entry by +0.135 R on EURUSD and loses to it by 0.003 R on gold, so the published apparatus is essential on one feed and free to delete on the other; registered and unpromoted, because the control that decides it - a distance-matched placebo - is not in this build |
| [backtest-engine-abort.md](backtest-engine-abort.md) | the day `BacktestEngine.run()` aborted with a double free, both wrong guesses, and the bisection that pinned it on `nautilus_trader` |
| [environment.md](environment.md) | every environment variable: default, effect, the research behind it, and whether changing it moves trading |
| [stream-budget.md](stream-budget.md) | **budget built, composition planned** - the node budgeted desks against CPU cores and nothing in it knows what a venue can serve. A stream is one per distinct `(symbol, granularity)`, so 104 bar subscriptions were 39 streams - and 39 is 13 symbols times three clocks, so a fourth clock costs another 13. Composition is a **Nautilus engine** capability rather than an adapter feature, so one fine external series per instrument can serve every coarser clock for free, on adapters we do not own as well as our own. A clock becomes a request with three answers - external, composed, or aggregated from ticks - and each venue declares what it can serve and what it meters |
| [logging.md](logging.md) | project logging: levels, JSON log files, adding a logger to a module |
| [recovering-a-grown-wal.md](recovering-a-grown-wal.md) | the one-off recovery when the prices file has outgrown its box - 29.5 GB with a 13 GB write-ahead log took the desk out for a day; three omissions let it happen and all three are now closed |

The decision records, the designs and the plans are not in this repository:
`adr/`, `specs/` and `plans/` are the three folders of
`quant-research/research/prod/`. An ADR says what was decided at the time and
is not rewritten when a later decision supersedes it, so that set is read
whole.

Notes on what is *not* obvious about the data - which venues are missing from
which endpoint, where Yahoo's history stops, why a bar is or is not stored -
live in [prices.md](prices.md) rather than in the code, so they survive a
refactor.
