# MT5 venue: what is still to do

## Start the terminal from Nautilus, the way the IB adapter does

Nautilus ships `DockerizedIBGateway` in
`nautilus_trader/adapters/interactive_brokers/gateway.py`. The adapter starts
the broker's gateway container itself: the user configures an image and
credentials, and the adapter ensures a container is running and logged in
before it connects. Nobody deploys anything by hand.

We should have the same thing for MT5, and we are most of the way there — the
terminal image already exists. What is missing is the lifecycle class.

### What IB's version does

- `DockerizedIBGateway` takes a config with `container_image` and builds a
  deterministic `container_name` from a base name plus the trading mode, so a
  paper and a live gateway cannot collide.
- `container_status` returns a `ContainerStatus` enum: no container, running
  and logged in, running but not logged in, stopped or exited.
- `start()` reconciles: no container means start one; a broken status means
  **remove the existing container and start again**.
- `is_logged_in()` decides readiness by **reading the container's logs** and
  string-matching for `"Login has completed"`, `"Configuration tasks
  completed"`, `"Logged in to"` or `"Login successful"`.
- `docker` is an optional dependency, imported lazily, with a clear error when
  it is missing.

### What ours should do differently

**Do not copy the log scraping.** Matching strings in container logs is the
same class of readiness check as the marker file that failed us on
2026-12-16 — it reports that something was *printed*, not that the venue
*works*. A terminal can log a successful login and still be unable to trade.

Ask the terminal instead. Two honest signals exist:

- the MCP account payload's `connection.state == "synchronized"`, and
- `experts_trade_allowed` / `mcp_trade_allowed` beside it.

Both are facts about the terminal rather than about its logging. The bridge's
own `/health` should surface the same thing, so the lifecycle class has one
endpoint to poll and the answer means something.

**Carry the broker registration.** A fresh wineprefix does not know the
broker's server, and a terminal that cannot resolve its server attempts no
connection and logs nothing — the failure that cost 2026-12-16. A container
started from a clean image therefore cannot trade, however healthy it looks.
Whatever we build must either bake a known-good `Config/servers.dat` into the
image or mount one, otherwise `DockerizedMT5Terminal` will reproduce that
outage on every fresh host.

**Do not fight a hand-run container.** The deterministic name is worth keeping,
and the class should refuse to remove a container it did not create unless it
is told to. Development hosts run one by hand.

### Rough shape

```
DockerizedMT5Terminal(config)
    .start()    -> ensure a container exists, is running, and reports
                   connection.state == "synchronized" within a timeout
    .status()   -> no container | running, not connected | ready | broken
    .stop()     -> stop, and remove only if we created it
```

Config carries the image, container name, published port, the account
credentials, and the path to the `servers.dat` to mount.

## Also outstanding

- **Quote source.** `quote_source` defaults to `poll`, which is a *sample*;
  `ticks` (`copy_ticks_range`) is complete one interval late, and `push`
  consumes the bridge's WebSocket. The default should be revisited and measured
  rather than inherited.
- **History depth, measured 2026-12-16.** `copy_rates_from_pos` refuses
  `count=1000000` with `Invalid params` and accepts `200000`, so a probe that
  asks for too much reads as a venue failure when it is a request error.

  | Symbol | D1 bars | Claimed start | Flat bars | Usable from |
  |---|---:|---|---:|---|
  | EURUSD | 15,880 | 1971-01-03 | 1,010 | **2007-01-01** |
  | XAUUSD | 4,926 | 2011-01-02 | 5 | **2011-01-02** |
  | Volatility 75 Index | 2,907 | 2019-01-01 | 0 | **2019-01-01** |

  M1 and M15 returned exactly the 200,000 asked for on all three symbols, so
  they are **not exhausted** and go deeper than measured. H1 and D1 returned
  less than asked, so those are real floors: EURUSD H1 180,730 bars, XAUUSD H1
  93,543, Volatility 75 H1 69,749.

  **EURUSD's 1971 start is not data.** All 200 of the oldest D1 bars have
  `high == low`, opening at 0.53690 — a close-only reconstruction, the same
  artifact seen on six other clocks. Bars from 2001 show 0 flat bars out of 200.
  Anything backtested before 2007 on this feed is running on invented ranges, so
  stops and gaps measured there are meaningless. XAUUSD's 5 flat bars are
  isolated holidays, not a synthetic era.
- **No order book on this venue.** `market_book_add` returns
  `Invalid params` for EURUSD, XAUUSD and `Volatility 75 Index`, and the one
  symbol that accepts a subscription delivers zero entries. Refuse the
  subscription rather than return nothing.
