# MT5 adapter

Nautilus ships no MetaTrader 5 integration, and the community ones are
unofficial, Windows-bound and of unknown maintenance, so this is ours. It does
not link `MetaTrader5` directly: it talks to **`nodalytics/metatrader-terminal`**
— MT5 running under Wine behind an HTTP/WS API — which is what lets the terminal
sit on one box while a node runs anywhere.

The venue is named for the terminal, not for a broker. Two accounts on two
brokers are two venues on one kind, which is why `venues/_registry.py` separates
`kind` from `venue`.

## The pipeline

```
  Strategy ─▶ MT5ExecutionClient ─┐
                                  │   no Nautilus types below this line
  Strategy ◀─ MT5DataClient ──────┤
                                  ▼
                        transport: http │ rpyc
                                  │
                   http ─▶ Bridge ─▶ /api/v1 ─▶ FastAPI
                   rpyc ─▶ Proxy  ─▶ RPyC ────▶ Windows python
                                  │
                                  ▼
                       terminal64.exe under Wine
                                  │
                                  ▼
                              the broker
```

Every hop above is a place a fault can hide, and they do not look different
from the top: a dead rule, a dead route and a dead terminal all produce a desk
that places no orders. The modules below each own one hop so a failure can be
attributed to one.

## Transport

Two ways to reach a terminal, and the rest of the system is not allowed to see
which is in use.

| | What it is | Cost |
| --- | --- | --- |
| **`http`** (default) | the bridge's REST/WS API | a process boundary and JSON, but the terminal can be anywhere |
| `rpyc` | a Windows python beside the terminal serving the `MetaTrader5` module; this process gets a **proxy of the module back** | same names and arguments as the real module, but the caller must live beside it |

`http` is the default because it is what every deploy has run.

## Market data

**Of twenty-six subscribe hooks this venue can honestly fill about four.** MT5
has no order book — `market_book_add` fails outright — and its ticks are quote
updates whose `last`, `volume` and `volume_real` read 0 or a constant 5000. Trade
ticks, book deltas and snapshots, funding, mark and index prices therefore raise
`NotImplementedError`, which is the correct answer and not a gap: a client that
silently returns nothing for a subscription a strategy made is worse than one
that refuses it.

Quotes come from one of three sources, by `quote_source`:

| | How | Note |
| --- | --- | --- |
| `poll` (default) | asks each symbol for its latest tick every `poll_seconds` | a **sample**, not a stream — seven symbols at 0.25s is 28 requests a second |
| `push` | one WebSocket for every symbol; the bridge does the polling | one connection instead of N |
| `stream` | the bridge's `/stream` | |

**There is no real volume here.** The `volume` column is a quote count, so no
rule may gate on it as traded size.

## Ordering and reconciliation

Reconciliation is the part most likely to be got wrong, so it is the part to
read first. **The broker's view is authoritative and ours is a record** — judge
the desk on the broker, never on the journal.

`DEFAULT_MAGIC` is **777_701**. The magic number is how an order is attributed
back to the rule that placed it, and being off by one relabels every strategy as
its neighbour, silently and after the fact. `magic.py` owns that convention for
the same reason `utils/topics.py` owns its own: a naming scheme both the writer
and the reader must agree on belongs below both.

Two execution details that are this terminal's and not general:

- **The account is hedging**, so an opposite order opens a second position
  rather than closing the first. Close by ticket.
- **Market execution may keep `sl`/`tp`**, and whether it does differs per
  instrument — a no-op modify can be rejected.

## What the terminal knows that no other venue does

| | |
| --- | --- |
| `symbols.py` | `SymbolSpec` — ten of its fifteen fields are this terminal's: `digits` and `point` are its price encoding, `stops_level` is `SYMBOL_TRADE_STOPS_LEVEL`, and the four `swap_*` fields are its overnight terms |
| `positions.py` | a holding as MT5 reports it — only three of twelve fields are terminal-specific, because a position is a market fact every venue has |
| `clocks.py` | how far the terminal's clock is from UTC, **measured rather than configured** |
| `providers.py` | instruments built from `/symbols/info/{symbol}` |

`clocks.py` exists because `server_offset_seconds` defaults to `0.0`, which is
the honest default and not the right one: **MT5 stamps ticks in broker server
time**, typically UTC+2 or UTC+3, moving with the broker's own daylight saving.
Left at zero every tick is published hours from when it happened — and within one
venue nothing notices, because everything is shifted together.

## Configuration

| Variable | What it sets |
| --- | --- |
| `TRADING_MT5_URL` | the bridge's base URL |
| `TRADING_MT5_URL_DERIV` | the bridge for the Deriv-backed MT5 account |
| `TRADING_MT5_API_KEY` | the bridge's key — never logged, see `redact.py` |
| `TRADING_MT5_TRANSPORT` | `http` or `rpyc` |
| `TRADING_MT5_QUOTE_SOURCE` | `poll`, `push` or `stream` |
| `MT5_POLL_SECONDS` | the `poll` interval |

These live here rather than in `node/live.py` because `venues/_resolve.py` must
build a client without importing `node` — a venue that knows what trades on it is
the direction `tests/test_service_boundaries.py` refuses.

`redact.py` exists because **exception text is not safe to log**: `httpx` puts
the URL in its errors, and the push stream's URL once carried `api_key=` in its
query string into a log that gets pasted into public issues.

## Bringing your own terminal

`DockerizedMT5Terminal` manages a `ghcr.io/nodalytics/mt5-terminal` container the
way `nautilus_trader`'s `DockerizedIBGateway` manages TWS, so a node can start
its own venue. It publishes the API and a VNC web interface on **6901** — for the
one thing no API can do, which is look at the screen when the terminal is wedged.

## An IPC timeout means no broker connection

`initialize()` returning `(-10005, 'IPC timeout')` is a connection fault, not a
version fault. Measured 2026-12-16: terminal build **6411** with
`MetaTrader5==5.0.6231` returns `initialize: True (1, 'Success')`, `connected
True`, `trade_allowed True`. The same pair timed out for three days while the
terminal had no broker, which is what an earlier version of this section
misread as a build ceiling.

What breaks it is a wineprefix that does not know the broker's server. A generic
MetaQuotes installer registers only `MetaQuotes Ltd.`, so the `Server=` name
resolves to nothing and the terminal attempts no connection and logs nothing —
no connect line, no failure, a journal that stops after startup. It still looks
healthy: logged in by title bar, rendered, serving VNC, charts drawn from cached
history. No readiness marker is written, so the API never starts and the
published port answers nothing.

Only the GUI can register a server; the terminal's own MCP tools cover orders,
positions, account and history but include no login or broker call. Over VNC:
*File -> Open an Account*, find the company, pick the entity that owns the
server. Deleting the wineprefix volume destroys that registration. Run
`terminal_state.sh` inside the container first — it reports whether the journal
ever logged a broker sync.

## Tests

```
tests/test_mt5_clients.py       the data and execution clients
tests/test_mt5_contract.py      the bridge's wire contract
tests/test_mt5_instruments.py   instruments from symbol info
tests/test_mt5_live.py          against a live bridge
tests/test_mt5_transport.py     http and rpyc behind one interface
tests/test_mt5_venue.py         the venue end to end
```

## The modules

| | |
| --- | --- |
| `bridge.py` | the HTTP client. **No Nautilus types cross this boundary** — it speaks the bridge's JSON and returns plain Python, so it can be tested against a fake and a rewrite above it need not redo the wire protocol |
| `proxy.py` | the RPyC transport |
| `transport.py` | the choice between them |
| `data.py` | quotes and bars |
| `execution.py` | orders, positions, reconciliation |
| `providers.py` | instruments |
| `factories.py` | how a node builds the clients — `create` is synchronous and the client's `_connect` does the I/O, which is why `Bridge.open()` is separate from its constructor |
| `config.py` / `settings.py` | the configs, and this deployment's environment |
| `symbols.py` / `positions.py` / `clocks.py` / `magic.py` | the terminal's own facts and conventions |
| `terminal.py` | the container |
| `redact.py` | keeping the key out of logs |
