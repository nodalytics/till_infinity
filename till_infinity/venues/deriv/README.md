# Deriv Adapter

Nautilus Trader adapter for [Deriv](https://deriv.com/) — forex, synthetics,
crypto, commodities, stock indices, and Deriv's proprietary contract types
(options, multipliers, turbos, accumulators, lookbacks, digits, barriers).

Built on `nautilus_pyo3.HttpClient` / `WebSocketClient` so rate limiting,
reconnect, and telemetry share the engine's machinery. Supports 20+ contract
categories via a single tag-driven order API.

## Quick start

```python
from adapters.deriv import (
    DerivDataClientConfig,
    DerivExecClientConfig,
    DerivInstrumentProviderConfig,
    DerivLiveDataClientFactory,
    DerivLiveExecClientFactory,
    DERIV,
)

data_config = DerivDataClientConfig(
    app_id="1089",  # or $DERIV_APP_ID
    api_token="…",  # or $DERIV_API_TOKEN
    demo=True,  # demo account (virtual money)
    instrument_provider=DerivInstrumentProviderConfig(
        symbol_filter=("R_10", "R_100", "frxEURUSD"),
    ),
)

exec_config = DerivExecClientConfig(
    app_id="1089",
    api_token="…",
    demo=True,
    currency="USD",
    default_contract_category="rise_fall",  # strategies can override via tags
    default_duration=5,
    default_duration_unit="m",
    reconcile_on_connect=True,
    dry_run=False,  # True → synthetic events, no network
)

# TradingNode wires factories into the engine:
node.add_data_client_factory(DERIV, DerivLiveDataClientFactory)
node.add_exec_client_factory(DERIV, DerivLiveExecClientFactory)
```

## Strategy API

Orders carry **tags** that the execution client reads before building the
`proposal` RPC body. Every contract category exposes the same flow:

1. Build an order with `OrderSide.BUY` or `OrderSide.SELL`.
2. Add `contract_category=<key>` + category-specific fields as tags.
3. `submit_order()` — the client does `proposal → buy` and emits
   `SUBMITTED → ACCEPTED → FILLED`.

Tags can be a list of `"key=value"` strings or a dict. Unknown keys are
ignored. Defaults come from `DerivExecClientConfig`.

### Side mapping

For **directional** categories, `OrderSide.BUY` maps to the long leg and
`OrderSide.SELL` to the short leg:

| Category | Config key | BUY | SELL |
|---|---|---|---|
| Rise / Fall | `rise_fall` | `CALL` | `PUT` |
| Rise / Fall (European) | `rise_fall_eu` | `CALLE` | `PUTE` |
| Higher / Lower | `higher_lower` | `HIGHER` | `LOWER` |
| Touch / No-touch | `touch` | `ONETOUCH` | `NOTOUCH` |
| Multiplier | `multiplier` | `MULTUP` | `MULTDOWN` |
| Turbo | `turbo` | `TURBOSLONG` | `TURBOSSHORT` |
| Vanilla | `vanilla` | `VANILLALONGCALL` | `VANILLALONGPUT` |
| Reset | `reset` | `RESETCALL` | `RESETPUT` |
| Asian | `asian` | `ASIANU` | `ASIAND` |

For **non-directional** categories (digits, expiry, accumulator, lookback,
run/tick) the contract type is fixed regardless of side:

| Category | Config key | Contract type |
|---|---|---|
| Accumulator | `accumulator` | `ACCU` |
| Digit Match / Diff | `digit_match` / `digit_diff` | `DIGITMATCH` / `DIGITDIFF` |
| Digit Even / Odd | `digit_even` / `digit_odd` | `DIGITEVEN` / `DIGITODD` |
| Digit Over / Under | `digit_over` / `digit_under` | `DIGITOVER` / `DIGITUNDER` |
| Ends Between / Outside | `ends_between` / `ends_outside` | `EXPIRYRANGE` / `EXPIRYMISS` |
| Stays / Goes Outside | `stays_between` / `goes_outside` | `RANGE` / `UPORDOWN` |
| Lookback Hi-Lo / Put / Call | `lookback_high` / `_low` / `_close` | `LBHIGHLOW` / `LBFLOATPUT` / `LBFLOATCALL` |
| Run High / Low | `run_high` / `run_low` | `RUNHIGH` / `RUNLOW` |
| Tick High / Low | `tick_high` / `tick_low` | `TICKHIGH` / `TICKLOW` |

### Tag reference

| Tag | Applies to | Notes |
|---|---|---|
| `contract_category` | all | Overrides `default_contract_category`. Value must be one of the keys above. |
| `duration` | duration-based (call/put, digits, touch, tick_*, etc.) | Integer. |
| `duration_unit` | duration-based | `t` (ticks), `s`, `m`, `h`, `d`. |
| `multiplier` | `multiplier` | Valid multiplier set per symbol — query `contracts_for` if unsure. On R_10 demo: 400/1000/2000/3000/4000. |
| `growth_rate` | `accumulator` | 0.01-0.05 typically. |
| `barrier` | touch, higher_lower, vanilla, digit_over, digit_under, expiry_*, range | Format depends on symbol. Synthetics accept absolute offsets like `"+1.00"`; forex uses pip-denominated strings. For digits, a single digit 0-9. |
| `barrier2` | expiry_*, range | Second barrier for two-barrier contracts. |
| `stop_loss` | `multiplier` | USD distance from entry. Capped at stake for demo. |
| `take_profit` | `multiplier`, `accumulator` | USD distance from entry. |
| `cancellation` | `multiplier` | Cancellation window spec — Deriv-defined (`"5m"`, `"15m"`, …). |
| `selected_tick` | `tick_high`, `tick_low` | Tick index (1-N) within the contract window. |
| `payout_per_point` | `turbo` | USD payout per 1 point of underlying movement. |

`order.trigger_price` is honoured as `barrier` if set and no explicit
`barrier` tag is provided. String `barrier` tags are passed through
verbatim — the server is strict about exact string matching for vanilla
strikes (include trailing decimals e.g. `"+3.590"`).

### Examples

**Rise/Fall (CALL)** — 5-minute binary on R_10:

```python
order = self.order_factory.market(
    instrument_id=deriv_instrument_id("R_10"),
    order_side=OrderSide.BUY,
    quantity=Quantity.from_int(1),  # $1 stake
    tags=["contract_category=rise_fall", "duration=5", "duration_unit=m"],
)
self.submit_order(order)
```

**Multiplier (MULTUP)** — 400× leverage with SL/TP:

```python
order = self.order_factory.market(
    instrument_id=deriv_instrument_id("R_10"),
    order_side=OrderSide.BUY,
    quantity=Quantity.from_int(1),
    tags=[
        "contract_category=multiplier",
        "multiplier=400",
        "stop_loss=0.5",
        "take_profit=0.8",
    ],
)
```

**Accumulator** — 2% per-tick growth with take-profit:

```python
tags = [
    "contract_category=accumulator",
    "growth_rate=0.02",
    "take_profit=5.0",
]
```

**Digit Over** — 5-tick contract, last digit > 3:

```python
tags = [
    "contract_category=digit_over",
    "duration=5",
    "duration_unit=t",
    "barrier=3",
]
```

**NOTOUCH** — `OrderSide.SELL` on the touch category. Use the runtime probe
(see next section) to find a working barrier for the current vol regime.

### Runtime probing — `probe_notouch_params`

Deriv's NOTOUCH contract has a tight pricing window: if the barrier is too
wide the server rounds the payout multiplier to ~1 and refuses to quote
(`ContractBuyValidationError: This contract offers no return`). The valid
`(duration, barrier)` combination drifts with spot volatility.

`probe_notouch_params` queries `contracts_for` and sweeps candidate
parameters against the live server, returning the first combo that yields
a non-zero premium:

```python
from adapters.deriv import probe_notouch_params


class NotouchStrategy(Strategy):
    async def on_start(self):
        # Cache-probe once at start; re-probe on every rejection if vol shifts.
        self._notouch_params = await probe_notouch_params(
            self._exec_client._ws_client,
            symbol="R_10",
        )

    def on_tick(self, tick):
        if not self._should_enter(tick) or self._notouch_params is None:
            return
        tags = [
            "contract_category=touch",
            *[f"{k}={v}" for k, v in self._notouch_params.items()],
        ]
        order = self.order_factory.market(
            instrument_id=tick.instrument_id,
            order_side=OrderSide.SELL,  # SELL touch → NOTOUCH
            quantity=Quantity.from_int(1),
            tags=tags,
        )
        self.submit_order(order)
```

On R_10 demo the probe typically converges to `duration=2m barrier=+1.00`.
The probe is **blocking RPC** — call it at strategy start (or in an error
handler when a NOTOUCH proposal is rejected), not on every tick.

### Runtime probing — `probe_vanilla_barrier`

Vanilla options accept barrier strings only from a discrete strike ladder
the server publishes per-quote, and the ladder drifts with spot. A
hard-coded strike like `"+3.590"` works on Monday and breaks on Tuesday.

`probe_vanilla_barrier` triggers the server to surface its current
choices and picks one according to a policy (`atm`, `atm_otm`, `otm_far`):

```python
from adapters.deriv import probe_vanilla_barrier

barrier = await probe_vanilla_barrier(
    ws_client,
    symbol="R_10",
    duration=1,
    duration_unit="h",
    contract_type="VANILLALONGCALL",  # or "VANILLALONGPUT"
    direction="atm_otm",  # nearest strictly-OTM strike
)
# → "+3.570" (drift with spot)

tags = ["contract_category=vanilla", "duration=1", "duration_unit=h", f"barrier={barrier}"]
```

Strike ladders shift slowly — caching the result for ~30s is usually
fine. Re-probe whenever a vanilla proposal is rejected with
`ContractBuyValidationError`.

### Dry-run mode

`DerivExecClientConfig(dry_run=True)` short-circuits every WebSocket call
in `_submit_order` / `_cancel_order` / `_modify_order` and emits synthetic
`ACCEPTED` + `FILLED` events instead. Venue-order IDs are `DRY-<client_id>`.
Use this for local development, CI, and strategy backtesting drift tests.

### Per-contract instrument synthesis

By default the adapter emits `OrderFilled` against the **underlying** —
e.g. an order on `R_10.DERIV` produces a fill referencing `R_10.DERIV`.
That works fine for strategies that hold one contract at a time but
collapses multi-contract positions: the cache can't tell a 5-min CALL
apart from a 10-min CALL on the same underlying, the risk engine sees
"long R_10" with unbounded delta, and PnL attribution by contract type
needs manual tag parsing.

Set `DerivExecClientConfig(emit_per_contract_instruments=True)` and the
adapter will:

1. After every successful binary-contract buy, synthesize a
   `BinaryOption` instrument with id `{UNDERLYING}-{CONTRACT_TYPE}-{CONTRACT_ID}.DERIV`
   (e.g. `R_10-CALL-312646687248.DERIV`) and register it in the cache.
2. Emit the `OrderFilled` against the synthesized instrument — Nautilus
   tracks one position per contract instance with bounded payout.
3. Stream mark-price updates on the `data.quotes.{instrument_id}` topic
   from each `proposal_open_contract` frame, normalizing the live
   bid_price to 0-1 (`mark = bid_price / payout`).
4. Restore synthesized instruments for any open contracts on
   reconnect via `_reconcile_state`.

**Routing matrix:**

| Contract types | Routed to | Margin model |
|---|---|---|
| CALL · PUT · CALLE · PUTE · HIGHER · LOWER · ONETOUCH · NOTOUCH · all DIGIT* · EXPIRY* · RANGE · UPORDOWN · ASIAN* · TICK* · RUN* · RESET* | `BinaryOption` | bounded payout — price space normalized to [0, 1] (`bid / payout`) |
| MULTUP · MULTDOWN | `Cfd` | `margin_init = 1/multiplier` (400× → 0.0025) |
| TURBOSLONG · TURBOSSHORT | `Cfd` | `margin_init = 1.0` (full stake), `payout_per_point` in info |
| VANILLALONGCALL · VANILLALONGPUT | `Cfd` | `margin_init = 1.0` (premium-style), strike in info |
| ACCU | `Cfd` | `margin_init = 1.0`, `growth_rate` + `take_profit` in info |
| LBHIGHLOW · LBFLOATCALL · LBFLOATPUT | `Cfd` | `margin_init = 1.0`, lookback variant in info |
| anything else | underlying | defensive fallback — no crash on unknown contract types |

Continuous-PnL contracts publish mark-price updates as QuoteTicks on the
synthesized Cfd's instrument id, in **absolute dollars** (no 0-1
normalization — the Cfd price space matches the underlying's). Strategies
read live PnL directly via `cache.position_for_id(...).unrealized_pnl`.

**Reading per-contract PnL from a strategy:**

```python
from adapters.deriv.instrument_synth import binary_option_id_for


def on_order_filled(self, event: OrderFilled) -> None:
    iid = event.instrument_id
    if iid == self._underlying_id:
        return  # underlying-routed contract
    instrument = self.cache.instrument(iid)
    info = instrument.info  # underlying, contract_type,
    # buy_price, payout, …
    position = self.cache.position_for_id(event.position_id)
    self.log.info(
        f"opened {info['contract_type']} #{info['contract_id']} "
        f"on {info['underlying']} — payout=${info['payout']}",
    )


def on_quote_tick(self, tick: QuoteTick) -> None:
    # Mark-price updates for binary contracts arrive as QuoteTicks on
    # the synthesized instrument — bid == ask == implied probability.
    if tick.instrument_id.symbol.value.startswith(self._underlying.value):
        mark = float(tick.bid_price)
        self.log.info(f"{tick.instrument_id} mark={mark:.3f}")
```

**Auto-close on settlement:** when a `transaction.action="sell"` arrives
for a contract that has a synthesized instrument, the execution client
mints a synthetic MARKET SELL via `OrderFactory`, registers it in the
cache, and emits the standard `submitted → accepted → filled` events.
The Nautilus netting OMS then closes the position cleanly:

- For `BinaryOption`: closing price = `sell_dollars / payout`, clamped
  to [0, 1]. PnL = `(close - entry) × stake`. At settlement the close
  converges to 0 (lost) or 1 (won).
- For `Cfd`: closing price = `sell_dollars` (absolute). PnL realized
  is the dollar profit minus stake.

Synthetic close orders use client-order-id `AUTO-CLOSE-<contract_id>`
and venue-order-id of the same form; they're tagged `reduce_only=True`
so they only ever flatten an existing position. If the cache has no
open position for the synth instrument when the sell arrives (rare —
e.g. a reconcile race), the close is silently skipped.

**Other notes:**

- Each contract becomes a unique cache entry. For high-volume strategies,
  budget for ~1-2 KB cache memory per open contract. The instrument is
  not removed from the cache after settlement — historical PnL queries
  by id still resolve.

## Market data

`DerivDataClient` subscribes to Deriv's WebSocket streams and publishes:

- `QuoteTick` — from the `ticks` stream (bid, ask, quote).
- `TradeTick` — one per distinct tick id from the `ticks` stream.
- `Bar` — from the `ticks_history`/`style=candles` subscription.

Requesting history via `RequestBars` → `_request_bars` calls
`ticks_history` with `style=candles` + `count`. Supported granularities:
60 / 120 / 180 / 300 / 600 / 900 / 1800 / 3600 / 7200 / 14400 / 28800 /
86400 seconds.

Strategies can also use the low-level helpers on `DerivDataClient`:

```python
rates = await data_client.get_exchange_rates(base_currency="USD")
index = await data_client.get_asset_index()
t = await data_client.get_server_time()
```

## Instrument provider

`DerivInstrumentProvider.load_all_async()` fetches `active_symbols` and
produces Nautilus instruments:

- `CurrencyPair` — forex (`frx*`) and cryptocurrency (`cry*`) symbols.
- `Cfd` — everything else (synthetics, commodities, indices, baskets).

Extended queries:

```python
contracts = await provider.get_contracts_for("R_10")
# → {"available": [...], "open": ..., "close": ..., ...}

times = await provider.get_trading_times("today")
# → {"markets": [{"name": "Forex", "submarkets": [...]}, ...]}

info = provider.get_symbol_info("R_10")  # raw active_symbols entry
```

`get_contracts_list()` is deprecated — Deriv now rejects the endpoint. Use
`get_contracts_for(symbol)` instead.

## Account and history

All exposed as RPC calls on the WebSocket client:

```python
await ws.send({"balance": 1})
await ws.send({"portfolio": 1})
await ws.send({"statement": 1, "limit": 50})
await ws.send({"profit_table": 1, "date_from": ..., "date_to": ...})
await ws.send({"get_limits": 1})
await ws.send({"get_account_status": 1})
```

Live transaction stream (subscribe-once):

```python
sub_id = await ws.subscribe({"transaction": 1})
# … frames arrive on the handler set via ws.set_handler(...)
await ws.forget(sub_id)
```

Contract lifecycle (SL/TP updates on open contracts):

```python
await ws.send({
    "contract_update": 1,
    "contract_id": <int>,
    "limit_order": {"stop_loss": 0.5, "take_profit": 0.8},
})
await ws.send({"contract_update_history": 1, "contract_id": <int>, "limit": 10})
```

These paths are also wrapped by `DerivExecutionClient._modify_order` and
surfaced via the standard Nautilus `ModifyOrder` command.

## Authentication

Two supported modes. Set one, not both.

**Legacy API token** (simplest — most documentation shows this path):

```bash
export DERIV_APP_ID="1089"
export DERIV_API_TOKEN="…"           # read + trade + trading_information scopes
```

**OAuth 2.0 with PKCE** (recommended for redistributable apps — takes
precedence over legacy when both are set):

```python
from adapters.deriv import generate_pkce_pair, build_oauth_url, exchange_oauth_code

verifier, challenge = generate_pkce_pair()
url = build_oauth_url(
    app_id="1089",
    redirect_uri="https://your-app.example.com/cb",
    code_challenge=challenge,
    scope="trade read",
)
# Redirect the user; capture `code` from the callback.
token = await exchange_oauth_code(
    code=code,
    code_verifier=verifier,
    app_id="1089",
    redirect_uri="https://your-app.example.com/cb",
)
# Pass token["access_token"] as oauth_token= in the client configs.
```

**OTP-based WebSocket auth** (new Options API): `DerivHttpClient.get_otp()`
issues a pre-authenticated WS URL. Pass it via `otp_url=` on
`DerivWebSocketClient`. No `authorize` frame required.

## Architecture

```
deriv/
├── __init__.py              public exports
├── config.py                DerivDataClientConfig / DerivExecClientConfig /
│                            DerivInstrumentProviderConfig (frozen, validated)
├── common/
│   ├── constants.py         DERIV_VENUE, URLs, env-var names, rate quotas
│   ├── credentials.py       DerivCredentials, env resolution, PKCE pair
│   ├── enums.py             DerivContractCategory / DerivContractType / LONG set
│   ├── parsing.py           contract_type_for(category, side), TIF helpers
│   └── symbol.py            deriv_instrument_id / deriv_symbol
├── http/
│   ├── client.py            DerivHttpClient (nautilus_pyo3.HttpClient + Quota)
│   └── errors.py            DerivHttpError / AuthError / RateLimitError
├── websocket/
│   └── client.py            DerivWebSocketClient (nautilus_pyo3.WebSocketClient,
│                            RPC via req_id futures + resubscribe on reconnect)
├── parsing/
│   ├── data.py              tick / ohlc / candle → QuoteTick / TradeTick / Bar
│   └── instruments.py       active_symbols → CurrencyPair / Cfd
├── oauth.py                 build_oauth_url / exchange_oauth_code / PKCE
├── contract_probe.py        probe_notouch_params, probe_vanilla_barrier
│                            (runtime param discovery)
├── instrument_synth.py      BinaryOption synthesis for per-contract risk +
│                            PnL tracking (opt-in via config flag)
├── providers.py             DerivInstrumentProvider
├── data.py                  DerivDataClient (LiveMarketDataClient)
├── execution.py             DerivExecutionClient (LiveExecutionClient)
└── factories.py             DerivLiveDataClientFactory / *ExecClientFactory,
                             dispose_cached_clients()
```

Every order flows through the standard two-step Deriv model:

```
Strategy.submit_order(order[, tags])
    DerivExecutionClient._submit_order(command)
        build_proposal_request(order, category, …) → proposal body
        ws.send({proposal: 1, …})    ← pricing
        ws.send({buy: id, price: …}) ← execution
    generate_order_submitted / accepted / filled
    ws.subscribe({proposal_open_contract: 1, contract_id: …})
                                     ← live P&L stream
```

Closing a position:

```
Strategy.cancel_order(…)
    DerivExecutionClient._cancel_order(command)
        ws.send({cancel: contract_id})           # try native cancel first
        ws.send({sell: contract_id, price: 0})   # fall back to market sell
    generate_order_canceled
```

## Rate limits and reliability

- 100 requests/sec per WebSocket (enforced by Deriv).
- 100 active subscriptions per WebSocket.
- 5 concurrent WebSockets per user — the factory opens a separate socket
  for data and exec so handler dispatch never cross-contaminates.
- 60 REST requests/min per token (enforced by Deriv).
- `ws_heartbeat_secs=30` keeps the connection alive (Deriv idles out at
  120s). Reconnect replays every subscribe + re-authorizes automatically.
- `@lru_cache` on the factory helpers caches HTTP clients across
  data/exec; call `dispose_cached_clients()` before tearing down an
  in-process `TradingNode` you intend to rebuild.

## Testing

Offline (141 tests, no network):

```bash
pytest
```

Live demo-server battery (places real virtual-money trades across all
contract categories, streams ticks on 14 instruments, runs the full
historical-data + SL/TP + transaction-stream pipeline — takes ~25 min):

```bash
DERIV_APP_ID=1089 DERIV_API_TOKEN=<demo-token> pytest -m live
```

Or run the battery directly with phase-by-phase console output:

```bash
DERIV_APP_ID=1089 DERIV_API_TOKEN=<demo-token> \
  python -m tests.integration.run_live
```

`demo=True` is hard-wired in the live script — it cannot accidentally
place production orders.

## API reference

- [Deriv API Explorer](https://api.deriv.com/api-explorer)
- [WebSocket API docs](https://developers.deriv.com/)
- [LLM API reference](https://developers.deriv.com/llms.txt)
- [Active symbols](https://api.deriv.com/api-explorer#active_symbols)
- [Ticks history](https://api.deriv.com/api-explorer#ticks_history)
- [Proposal](https://api.deriv.com/api-explorer#proposal)
- [Buy](https://api.deriv.com/api-explorer#buy)
- [Contracts for](https://api.deriv.com/api-explorer#contracts_for)
- [Contract update](https://api.deriv.com/api-explorer#contract_update)
