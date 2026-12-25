# The desk dashboard

A read-only view of what the desk traded, what it refused, and what that came
to. Two halves:

- **`till_infinity/node/api/`** — a thin FastAPI service that calls `till_infinity`'s own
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

Two places in `till_infinity/node/api/data.py` look like duplication and are not, both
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
  a terminal is `till_infinity/node/api/snapshot.py`, started by hand on the host that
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
  `venues/` or `node/`. `tests/test_web_api.py` asserts that in a
  subprocess, so it fails before anybody deploys a dashboard that can trade.

## Environment

Every setting is read from the environment. Nothing is read from `.secrets/`.

| Variable | Default | What it does |
| --- | --- | --- |
| `TILL_JOURNAL_DB` | `utils.db.DEFAULT_DB` (`.data/desk.db`) | The record the desk writes (orders, positions, accounts). Relative paths resolve against the repository root. |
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
| `TRADING_DAILY_LOSS_FRACTION`, `TRADING_VENUES`, `TRADING_MAX_*` | *(unset)* | The desk's own settings, copied out of its env file by `scripts/deploy-web.sh`. Unset, the daily-limit column says the limit was not given rather than assuming the code's default. |
| `TRADING_MT5_URL`, `TRADING_MT5_API_KEY`, `TRADING_MT5_API_PATH` | — | Read by `snapshot.py` only, on the desk's host. |

## On the trading host

`deploy-web.yml` builds `ui/Dockerfile` and runs `scripts/deploy-web.sh` on a
push to `ui/**`: one `till-web` container, published on the host's
`127.0.0.1:3000` only, a quarter of a core at `--cpu-shares 128`, the record
mounted read-only. Reach it with `.secrets/tis.sh web`, which forwards a
local port to that address. No caller secret is needed while the publish is
loopback; `TILL_DASHBOARD_SECRET` in the desk's env file is passed through if
set, and becomes mandatory the moment `BIND` is anything else.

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
| Account tiles (Overview) | `desk.py` (`/api/venues`) — each venue's cash and today's realised P&L in its own currency, never summed across venues |
| Venues (Overview) | `desk.py` — per venue: cash, today against `TRADING_DAILY_LOSS_FRACTION` of the cash held at 00:00 UTC, open positions, and the desks that took, were refused or held anything in 24h |
| State badge (top right) | `desk.py`, `/api/activity` and, where MT5 is a venue, `book.py` — the daily guard's halt, venues past their limit, positions with no working stop or no strategy, journal age |
| Chart | `ParquetDataCatalog` over `~/till-data/mt5` and `~/till-data/catalog`, or the `bars` table in `.data/prices/prices.db` |
| Chart markers | `report.trades()`, with entry and exit prices attached from the journal entries by decision time |
| Chart refusal squares | `journal.read(actor="trading", kind="observation")`, the only record of a trade that was never placed |
| Chart level lines | `context["level"]` on the trades and refusals for that feed |
| Feeds (Overview) | `report.build().by_feed`, plus every feed the catalogues hold |
| Realised curve (Overview) | `report.build()` equity, cumulative `Trade.r` in close order |
| Activity | `journal.read(..., since=)` over decisions, outcomes and gate observations |
| Performance | `report.build()` — overall, per rule, per exit reason, per `exit_source`; equity from `Trade.r` in close order |
| Trades | `report.trades()` |
| Refusals | `report.declines()` |
| Positions | every venue's open positions from the record, with the working stop and whether the venue or the node (emulated) holds it; below them the MT5 snapshot where one is written |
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
- **Measure**: shift-drag for price delta, percent and bar count. The standing
  hint for it is a sentence under the chart, not a label inside it: pinned to
  the bottom-left of the canvas it sat on top of the time axis, which is a row
  of figures somebody is reading.
- **Drawing**: one tool, a horizontal line, persisted per feed in
  `localStorage` with every read and write wrapped. Two tools that work beat
  six that glitch, and the library has no drawing layer to build the others on.

## The look

**Light is sampled rather than chosen.** The design mockup this was built to
was read with a pixel sampler: the app card and the sidebar are both white;
the active nav pill is `#090909`; the three stat tiles are `#fdfad5`,
`#edfbf9` and `#f6f7ff`. Those values are the tokens at the top of
`app/globals.css`.

**The page is one flat colour, not the mockup's wash.** The mockup put a
four-corner gradient behind the card — `#fef7d0` at the top-left through to
`#c6ece2` at the bottom-right — and it is gone at the operator's word. What it
was doing is still done: the card has to read as sitting *on* something, so
`--app` is a measured step off the card and the step is the same size in both
halves. White on `#e9ebe9` is 1.20:1; `#1c201e` on `#0c0f0e` is 1.17:1. Light
keeps the two-layer shadow on top of that. Dark cannot — a black shadow on a
near-black page is invisible — so its `--lift` carries a hairline ring
instead, `rgba(233,236,233,0.14)`, which composites to `#2b2e2d` and reads
1.40:1 against the page. The ring lives in the shadow rather than in a border,
so it costs no layout and lands only on `.shell` and `.pop`, the two surfaces
with no `--rule` border of their own. Nothing but the card sits on the page
colour, and below 820px the card fills the window and the page colour is not
visible at all.

**Dark is a selected palette, not light inverted.** Pure white on pure black
is harsher than either end, so the card is a near-black leaning very slightly
green — the mark is `#2E8B72` — and the type is `#e9ece9`, the off-white the
dark logo variant already uses. Every surface in the stack sits *above* the
card rather than below it, which is the direction a raised surface reads in on
a dark ground: `#222624` for a hovered row, `#282d2b` for a hovered control,
and the three tiles as the same warm / mint / lilac hues lifted off the card
rather than dropped into it.

**Three states, and system is the default.** `lib/theme.ts` holds light, dark
and system, and "system" is spelled by writing no `data-theme` attribute at
all: `globals.css` declares dark under both
`@media (prefers-color-scheme: dark) :root:not([data-theme="light"])` and
`:root[data-theme="dark"]`, so the stylesheet answers the machine on its own,
including while the tab is in the background. A choice is kept in this browser
and picking "follow my system" forgets it rather than recording the word.

A `<head>` script in `app/layout.tsx` sets the attribute before first paint,
because resolving the choice in an effect paints the wrong theme and then
corrects it — a whole page of white flashing to near-black on every load. It
is built from a literal key with nothing interpolated into it. The control's
own glyph is switched by the stylesheet for the same reason, so the right one
is the first one painted.

**Both halves are read against 4.5:1 for text and 3:1 for marks, on every
surface type actually sits on** — the card, a sunk strip, a hovered row and
each of the three tiles — not against the page colour, which nothing is read
on. Measured on the rendered DOM in both halves across all nine panels:

- **Dark**'s floor is `--ink-3` `#8f9693` at 5.45:1 on the card and 4.63:1 on
  a hovered row. Nothing in the dark half is under the threshold.
- **Light**'s floor is `--ink-3` `#767676` at 4.54:1 on the card, and
  **4.17:1 on `--hover`, which is under it** — that surface is an inline
  `<code>` chip and a hovered table row. `#6e6e6e` is the one-token fix; it is
  left as found rather than changing a light palette nobody asked to change.

The mockup's own small greys are far worse and were corrected when it was
built: its column heads measure `#b9b9b9` (1.9:1 on white), its axis labels
`#b1b1b1` (2.1:1) and its inactive nav items `#909090` (3.1:1), all of them
ordinary dashboard text.

Red and green mean a loss and a gain, as they do in the mockup, and they are
kept at mark strength for marks and lifted for type, in both halves. Light:
`#0f9f7a` reads 3.35:1 on white and `#e8453c` 3.93:1, both under what a figure
in a table needs, so `--up-ink` `#0b7a5e` (5.30:1) and `--down-ink` `#c0392b`
(5.44:1) carry every number. Dark lifts all four at constant hue — `#13bb94`
and `#f2564b` for marks, 6.72:1 and 4.87:1 on the card, with `--up-ink`
`#2fd6a9` and `--down-ink` `#ff8a80` for type — so a gain and a loss are told
apart at the same strength either way.

**Type on a filled pill wears `--on-ink`, never a literal white.** The active
nav item, a pressed button, the selected tab and both tooltips fill with
`--ink`, which is near-black in one half and off-white in the other; a white
label on it is invisible in one of the two. `--on-ink` is the card colour in
each half.

**No webfont.** The host serving this has no outbound route to a font CDN, and
a webfont that fails leaves the page in a fallback nobody designed, so the
stack names the geometric-leaning faces already on an operator's machine and
ends at the platform's own.

## Layout

A floating card on a flat page, with a 200px sidebar and everything else in
one scrolling column: a search field ruled only underneath, then the desk's
state, the appearance control, what this page is reading and the session on
the right, then the page title with the window control opposite it.

**Three places, not one page per panel.** The desk has six panels and a nav of
six is a list of tables.

- **Overview** — the three account tiles, the per-feed table, and the realised
  curve. Each is a card, and Customize panels at the foot of the sidebar turns
  one off; the choice is kept in this browser.
- **Charts** — the candles, with the feed, the interval and the layers in the
  card's own head.
- **Journal** — Activity, Trades, Performance, Refusals, Positions and Levels,
  one at a time, behind tabs.

The search field filters the table in front of you — feeds, trades, gates,
levels, open positions and journal entries — rather than each panel carrying
its own box. Counts beside a table stay the window's, because a share of the
rows you happened to type for is a different number wearing the same label.

Cards are 16px radius on a 20px shell, both under a shadow of two layers at
under 8% ink. Rows are 44px. Figures are tabular in a column and proportional
on a tile, where a large standalone number set in equal-width digits reads
loose. A table with more columns than the card is wide scrolls sideways rather
than being cut off at its edge. Readable from about 820px wide, below which
the sidebar becomes a bar across the top and the tiles stack.

## The mark

`docs/logo.svg` and its two theme variants, copied into `ui/public/` rather
than linked — three files of 344 bytes each, so a copy costs less than the
build configuration a symlink would need.

- **In the sidebar**, as a CSS `background-image` on a 20px span, not an
  `<img>`: a `url()` in the stylesheet is a reference the build can see, which
  is what makes `public/` arrive in the standalone output — and it is also why
  the variant can follow `data-theme` with no React involved, so the right
  mark is the first one painted. `logo-light` is the one with the *dark* ink —
  it is named for the theme it belongs to, and the two readings invert.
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

- **Entrances**, once, staggered 40ms apart down the page, on `opacity` and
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
