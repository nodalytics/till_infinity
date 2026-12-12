# The desk dashboard

A read-only view of what the desk traded, what it refused, and what that came
to. Two halves:

- **`till_infinity/api/`** — a thin FastAPI service that calls `till_infinity`'s own
  functions and returns JSON.
- **everything else** — a Next.js app (App Router, TypeScript) that renders it,
  with candles drawn by `lightweight-charts`.

## Why two halves

The standing rule here is that *the thing that measured it and the thing that
trades it are the same thing*, and nearly every expensive mistake on this desk
has been two implementations drifting apart. So nothing is reimplemented in
TypeScript.

`report.trades()` is the example that earns the rule. It pairs each journal
outcome to the decision it judges, and falls back to the decision's
`risk_money` when the outcome zeroes it — a position adopted across a restart
comes back with no sizing to state, and without that fallback **839 of 1,486
closed trades in the live journal were invisible to every report**. A second
pairing in TypeScript would reintroduce exactly that class of bug. The API
calls the real function; the browser renders the answer.

Two places in `till_infinity/api/data.py` look like duplication and are not, both
marked in the source: `groups` repeats the three lines `report.build` uses to
bucket trades, because `build` takes no time window and the dashboard's whole
point is a selectable one; and `declines` counts the same `context["gate"]`
key when a window is asked for. Both use the production classes, and
`tests/test_web_api.py` pins them against `report.build` and `report.declines`
at the full window.

## Running it

One command, from the repository root.

```sh
bash ui/dev.sh      # or: npm run dev, from ui/
```

It starts both halves, prints the two addresses and the journal it is about to
read, and takes both down together on `^C`.

**Both halves, because one of them is useless.** The page is a shell: every
figure on it is a browser read through the Next proxy to the Python service.
Start `next dev` alone and the app loads, the chrome is right, and every panel
is a 502 — which is a report this repository has had, from somebody who ran
the documented command. `ui/dev.sh` is `entrypoint.sh`'s local twin and works
the same way: `wait -n` returns on whichever half exits first and the trap
takes the other down with it, so there is no state in which half of this is
running.

```sh
npm run dev:api      # the service alone, from ui/ (it cd's to the root)
npm run dev:web      # the app alone
```

Those are the escape hatches, for a debugger or a profiler on one half.

**Which journal it reads is printed, every time.** `TILL_JOURNAL_DB` is left
alone if you set it; unset, the script defaults to this repository's own
`.data/journal/journal.db` and says so, with the file's modification date.
A dashboard rendering a file from three months ago looks exactly like a
dashboard rendering the desk, and the only difference on screen is a date
nobody reads unless it is put in front of them.

The defaults are closed: loopback only, no secrets to set, nothing reachable
from anywhere else. To reach it from another machine, see **Security** below —
it needs a caller secret, and the dashboard refuses to serve a widened host
list without one.

`npm run build` does not need the API running: the page is a shell and every
read happens in the browser. `npm start` does, for the same reason every
panel does.

There is no console script and no process manager. One script and `wait -n` is
the whole deployment, which is the right size for one operator and one
dashboard.

## Security

This renders a live account's positions and P&L, so the defaults are closed.
**Out of the box the dashboard is loopback-only**, and the two secrets below do
different jobs — conflating them is the mistake this section exists to prevent.

### Two credentials, two purposes

| | what it is | who holds it |
| --- | --- | --- |
| `TILL_DASHBOARD_SECRET` | what a **caller** must present to the Next proxy | the person at the browser |
| `TILL_WEB_TOKEN` / `TILL_API_TOKEN` | what the **proxy** presents to the API, one hop | the two server processes |

`TILL_API_TOKEN` is **not** what makes remote access safe. It proves the proxy
may call the API and says nothing about who called the proxy. An earlier
version attached it to every request that arrived and skipped the host check
whenever it was configured, so setting it handed the API's full authority to
anyone who could reach Next — a confused deputy, where configuring a credential
widened access. The caller is now authenticated first, with its own secret,
and only then is the API token used.

### What is enforced

- **Both halves bind to loopback.** The API's run command names
  `--host 127.0.0.1`; `package.json` passes `-H 127.0.0.1` to `next dev` and
  `next start`.
- **The API decides locality from the connection, not from `argv`.** `guard()`
  checks `request.client.host` per request. The previous version scanned
  `sys.argv` for `--host`, which is a guess about how uvicorn was started and
  fails open under a programmatic launch, gunicorn, a container entrypoint or
  a Unix socket. A request with no peer address at all is refused rather than
  assumed local, so a UDS deployment has to set a token deliberately.
- **Host allowlists are always enforced, on both tiers, whatever else is set.**
  A hostname that resolves to 127.0.0.1 reaches a loopback socket from whatever
  page the operator's browser has open. The API runs `TrustedHostMiddleware`
  over `TILL_API_HOSTS`; the proxy checks `TILL_WEB_HOSTS`. Both default to
  loopback and neither is skipped as a side effect of another setting.
- **Widening the allowlist without a caller secret fails closed.** If
  `TILL_WEB_HOSTS` names anything off this machine and `TILL_DASHBOARD_SECRET`
  is unset, every proxied request is a 503 that says so. There is no
  configuration in which the proxy lends its API token to an unauthenticated
  caller.
- **Signing in.** With `TILL_DASHBOARD_SECRET` set, the page shows a sign-in;
  `POST /session` compares the secret with `crypto.timingSafeEqual` over
  SHA-256 digests (equal lengths, so the comparison cannot leak one) and sets
  an `httpOnly`, `SameSite=Strict` cookie, `Secure` over https. `DELETE
  /session` signs out. A client bearer works too, for `curl`.
- **The browser only ever talks to Next.** `app/api/[...path]/route.ts`
  exports `GET` and nothing else, so a POST to `/api/anything` is a 405 before
  it leaves the Node process: the read-only promise is in the route table, not
  in a comment.
- **No credential is in the dashboard's half.** The one process that talks to
  a terminal is `till_infinity/api/snapshot.py`, started by hand on the host that
  already has the key.
- **No account identifiers are served.** The snapshot writer reads the login,
  the server and the broker name and writes none of them. Balance, equity,
  margin and currency are written, because the exposure panel is arithmetic on
  them.

### What this is not

One shared secret is not a user system. There are no accounts, no rotation, no
lockout and no rate limiting; a stolen cookie is a stolen secret until it
expires after a day. That is the limit of a shared secret and it is written
down rather than implied. Anything beyond one operator wants a real identity
provider in front of this, not a longer string.

**The `Host` allowlist is not a locality check.** `Host` is whatever the caller
typed, so a request from anywhere carrying `Host: 127.0.0.1` satisfies it. It
is a DNS-rebinding defence and nothing more. What decides whether a caller
secret is required is configuration the operator sets and the caller cannot:
`TILL_WEB_HOSTS`, and `TILL_WEB_BIND`, which `npm run dev`, `npm start` and the
image all set to the address they bind. **Start the server off loopback by some
other route without setting `TILL_WEB_BIND` and nothing here will notice** -
that is the one gap left, and the fix is to set it.

The API behind the proxy does not share this limitation: it reads the peer
address off the socket, which no header can forge.

- **Nothing in `ui/` imports a module that can place an order.** Importing
  `till_infinity.node.api.main` pulls 92 `till_infinity` modules and none is under
  `adapters/` or `node/`. `tests/test_web_api.py` asserts that in a
  subprocess, so it fails before anybody deploys a dashboard that can trade.

## Environment

Every setting is read from the environment. Nothing is read from `.secrets/`.

| Variable | Default | What it does |
| --- | --- | --- |
| `TILL_JOURNAL_DB` | `journal.store.DEFAULT_DB` (`.data/journal/journal.db`) | The journal to score. Relative paths resolve against the repository root. |
| `TILL_PRICES_DB` | `.data/prices/prices.db` | The sqlite bar store. |
| `CORPUS_DIR` | `~/till-data/catalog` | The 15-minute parquet catalogue. Same variable `node/backtest.catalogue()` reads. |
| `TILL_MT5_CATALOG` | `~/till-data/mt5` | The 5-minute parquet catalogue. |
| `TILL_BOOK_SNAPSHOT` | `.data/live/book.json` | Where `snapshot.py` writes and the API reads. |
| `TILL_MEASURED_JSON` | *(unset)* | Research figures for the live-against-measured panel. |
| `TILL_DASHBOARD_SECRET` | *(unset)* | What a **caller** must present to the proxy. Unset means loopback-only. |
| `TILL_WEB_BIND` | set by the scripts and the image | The address the server bound to. Off loopback makes a caller secret mandatory. |
| `TILL_WEB_HOSTS` | `127.0.0.1,localhost,::1,[::1]` | Host headers the **proxy** answers to. |
| `TILL_API_HOSTS` | `127.0.0.1,localhost,::1` | Host headers the **API** answers to. |
| `TILL_WEB_TOKEN` | *(unset)* | The proxy-to-API hop, as the API reads it. |
| `TILL_API_TOKEN` | *(unset)* | The same hop, as the proxy reads it. Never a caller credential. |
| `TILL_WEB_ORIGINS` | `http://localhost:3000` | CORS origins, only used if a browser talks to the API directly. |
| `TILL_API_URL` | `http://127.0.0.1:8787` | Where the Next proxy forwards. |
| `TRADING_MT5_URL`, `TRADING_MT5_API_KEY`, `TRADING_MT5_API_PATH` | — | Read by `snapshot.py` only, on the desk's host. |

## The broker snapshot

Open positions have to come from the broker — *judge the desk on the broker,
not the journal* — but the dashboard must not hold a credential. So the job is
split:

```sh
# on the host that runs the desk, where the credential already is
uv run python -m till_infinity.node.api.snapshot --every 30
```

It reads two GET routes (`/terminal/account/info` and `/positions/`), writes an
atomic JSON file, and nothing else. A failed read leaves the previous file
alone rather than writing an empty book, because an empty book over a real one
reads as *everything closed*, which is the one wrong answer that panel must
never give. The API reads the file and shows its age; past five minutes the UI
calls it stale rather than rendering it as the book now. With no file at all
the panel is empty and says why — it never falls back to journal positions and
presents them as broker truth.

A `WS /stream` exists on the bridge and is deliberately not used: a polled file
keeps the credential boundary to one process, which is worth more here than
sub-second positions.

## What each panel reads

| Panel | Source |
| --- | --- |
| Alarm strip (above the chart) | `book.py` — unprotected positions, broker-vs-engine disagreements, snapshot age, journal age, any binding cap |
| Chart | `ParquetDataCatalog` over `~/till-data/mt5` and `~/till-data/catalog`, or the `bars` table in `.data/prices/prices.db` |
| Chart markers | `report.trades()`, with entry and exit prices attached from the journal entries by decision time |
| Chart refusal squares | `journal.read(actor="trading", kind="observation")`, the only record of a trade that was never placed |
| Chart level lines | `context["level"]` on the trades and refusals for that feed |
| Watchlist | `report.build().by_feed`, plus every feed the catalogues hold |
| Activity | `journal.read(..., since=)` over decisions, outcomes and gate observations |
| Performance | `report.build()` — overall, per rule, per exit reason, per `exit_source`; equity from `Trade.r` in close order |
| Trades | `report.trades()` |
| Refusals | `report.declines()` |
| Positions | the broker snapshot, reconciled against journal decisions with no outcome; caps from `Settings.from_env()` |
| Levels | `journal.ledger.outcomes/ledger/totals` |

**If a source is missing, the panel says so and shows nothing.** A fabricated
trading figure is worse than a blank panel, and a blank panel that names the
file it could not read is better than both.

## The chart

`lightweight-charts` 5.x, the Apache-2.0 library, not the hosted widget — the
data is local and never leaves the machine.

- **Overlays**: trade entries and exits, gate refusals, and the levels the desk
  traded or was refused at. Everything derived is labelled: a desk level is a
  dotted line titled `desk`, a line you placed is solid and titled `drawn`.
- **Indicators**, computed in the browser from the candles already loaded:
  means over 20 and 50 bars, a 20-bar mean with a 2× ATR cushion, and realised
  volatility in bps a bar on its own scale. All three are bar-count measures,
  so the same number means different things at 5m and 4h.
- **Crosshair readout** — OHLC, the bar's time in UTC, and whatever the desk
  did on that candle, named in full. Markers carry no text of their own:
  twenty-four of them in one pane overlap into a smear.
- **Measure**: shift-drag for price delta, percent and bar count.
- **Drawing**: one tool, a horizontal line, persisted per feed in
  `localStorage` with every read and write wrapped. Two tools that work beat
  six that glitch, and the library has no drawing layer to build the others on.

## Themes

Light and dark, both designed rather than inverted. The colours are measured
from the charting site's own custom properties — `#089981` up, `#f23645` down,
`#2962ff` accent, identical in both themes — with the chart product's
`#131722 / #1e222d / #2a2e39 / #d1d4dc` family for dark and
`#ebebeb / #ffffff / #f9f9f9 / #e0e3eb` for light, and the library's own
defaults for the grid, scale border and crosshair.

The candle green is **not** used for text: `#089981` is 3.2:1 on white and
`#f23645` is 3.9:1, both under the 4.5:1 a figure in a table needs, so each
theme carries a separate `--up-ink` / `--down-ink`. The candles keep the
measured values, which is where they belong.

**That rule was right and the measurement behind it was short.** Each ink was
compared with the *page* colour, and no panel is the page colour: a figure in
a table sits on `--panel`, a hovered row on `--hover`, and a pressed button's
label on `--accent-wash` composited over `--panel`. Against those three,
**eight tokens were under 4.5:1** — dark `--up-ink` at 4.45 on a panel and
**3.80 on a hovered row**, dark `--down-ink` at 4.08 and 3.48, dark `--ink-3`
at 3.76, light `--ink-3` at 4.22 on white, light `--ink-2` at 4.42 on hover,
light `--signal` at 4.35, and `--accent` at 4.27 on its own wash. All eight
are ordinary dashboard text: a column head, a mean R, a refusal count.

Each was raised at constant hue to the smallest value clearing 4.5:1 on all
three surfaces, so the palette is still the measured one and the type on it is
legible. `--accent` keeps `#2962ff` for lines, fills and the chart, and a new
`--accent-ink` carries the type — the same split `--up-ink` already was.

The choice is stored in `localStorage` and applied by a small script in
`<head>` before first paint, so there is no flash of the wrong theme. Every
storage call is wrapped: in a private window the accessor throws, and the page
has to render anyway. With no stored choice the page follows
`prefers-color-scheme` and keeps following it while the viewer has not chosen.
The charts re-read the tokens on a theme change rather than keeping the
library's defaults.

## Layout

Chart-dominant, framed by chrome: a 38px toolbar, a thin left rail of layer
toggles, a watchlist on the right and a tabbed panel below, both draggable and
both collapsible from the rail. Hairline borders, no elevation, radius only on
buttons and inputs, tabular figures everywhere. Readable from about 820px
wide, below which the rail and the watchlist fold away.

## The mark

`docs/logo.svg` and its two theme variants, copied into `ui/public/` rather
than linked — three files of 344 bytes each, so a copy costs less than the
build configuration a symlink would need.

- **In the top bar**, as a CSS `background-image` on a 20px span, not an
  `<img>`. The variant follows `data-theme`, which the boot script sets before
  first paint, so the right mark is the first one painted; an `<img>` whose
  `src` an effect corrects paints the wrong one and swaps it. `logo-light` is
  the one with the *dark* ink — it is named for the theme it belongs to, and
  the two readings invert.
- **As the favicon**, the brand-green `logo.svg`, which is the one variant
  that works against both a light and a dark tab strip, plus a 1.6KB
  `favicon.ico` because a browser asks for `/favicon.ico` whether a page
  declares one or not and a 404 on every load is noise in the console somebody
  is reading to debug something else.
- **As the apple-touch icon**, 180px on the dark ground, because iOS
  composites a transparent icon onto black.

Both the stylesheet and `layout.tsx`'s `metadata.icons` reference `public/`,
which is what makes it reach the standalone output. **A `public/` nothing
references is a `public/` that quietly fails to ship**, and the production
build is the place that bites rather than `next dev`, which serves the
directory either way. `Dockerfile` copies it explicitly for the same reason:
measured against the standalone server, the logo is a 200 with that directory
in place and a **500** with it moved aside.

## Motion

The page should feel alive and must never move while somebody is reading a
number. Those are not in tension if the moving parts are chosen carefully.

- **Entrances**, once, staggered 45ms apart down the chrome, on `opacity` and
  `transform` only. Both are composited, so an arriving panel never reflows
  the one beside it. The chart is sized by a `ResizeObserver` and a transform
  does not change the box it observes.
- **Figures travel to their new values** in the stats row, over 420ms. Safe
  only because `Ticker` reserves the *destination's* width in `ch` before the
  first frame: `font-variant-numeric: tabular-nums` is already on `body`, so a
  digit is one `ch` wide and the box is the size of the final string
  throughout. Counting 0 → 1,486 without that would shove the five figures
  beside it along the row as the digits arrived.
- **Everything else that changes is marked, not moved** — a background wash
  that fades out, which costs no geometry. That is what a figure inside a
  table row gets, where reserving a width in `ch` would unalign the column.
- **Theme changes crossfade** by turning a colour transition on for 200ms and
  off again. Not a view transition: that snapshots the page *before* the
  chart's own recolour effect runs, so the "new" snapshot holds the old canvas
  pixels and the chart pops a frame after the crossfade ends.
- **Skeletons, not blank panels.** The first read is not instant — the journal
  read behind `/api/overview` cannot use a composite index, and `series()`
  groups a 300MB bar table — and for those seconds an empty panel is
  indistinguishable from a panel whose source is missing. A skeleton has the
  shape of the table it stands for and a caption naming what is being read.
  Nothing here is a spinner: a spinner says "wait" and not what for.
- **Every animation is behind `@media (prefers-reduced-motion: reduce)`.**
  Each keyframe set is declared with `both`, so collapsing the duration lands
  on the final frame rather than leaving an element at `opacity: 0`. The two
  that loop — a skeleton's sheen and the live dot's halo — are switched off
  outright, because an indefinite animation never reaches a final frame.

## Nothing to show

Three states, each designed, because they are the ones an operator meets first
and the ones that were least finished.

- **A failed read.** Start `next dev` without the service and *every* panel is
  this. It names what failed, gives both ways to start the missing half as
  something you can copy, and retries in place rather than making you reload
  and lose the window you had selected.
- **An empty journal.** Names what the journal does hold, because an empty
  dashboard over a journal full of `structures` rows is a different problem
  from an empty dashboard over a missing file.
- **A window with nothing in it**, which is neither of the above and says so.

## Tests and lint

`tests/test_web_api.py` runs in the repository's own suite. It writes its own
journal with the production `Journal` writer, so it needs no live data, no
server, no network and no catalogue.

```sh
uv run pytest -q tests/test_web_api.py
uv run ruff check                 # no path argument
uv run ruff format --check        # no path argument, and not implied by the above
npm run typecheck                 # from ui/
```

`pyproject.toml` gains one optional group, `dashboard`
(`fastapi`, `uvicorn`), and `pythonpath = ["."]` under pytest so the suite can
import `till_infinity.api` — `ui/` is a folder, not a distribution.
