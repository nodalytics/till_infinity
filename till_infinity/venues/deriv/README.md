# Deriv adapter

Nautilus ships no Deriv adapter; this is one, for Deriv's **options API**
(`api.derivws.com/trading/v1/options`). The legacy `/websockets/v3` host and its
`authorize` call are gone, and so are the lookback, call-spread and snowball
contracts.

## What a node sees

| | Instrument | Price | Quantity |
| --- | --- | --- | --- |
| An index, e.g. `R_75.DERIV` | `Cfd` (`CurrencyPair` for forex) from `active_symbols` | spot | not orderable |
| A fixed-payout contract, e.g. `R_75-CALL-5m.DERIV` | `BinaryOption` | `ask_price / payout`, 0..1 | payout units |
| Any other contract, e.g. `R_75-MULTUP-x100.DERIV` | `Cfd` | 1 at entry, `sold_for / stake` at close | stake units |

Contracts exist because they are configured: `TRADING_DERIV_CONTRACTS` holds
spec strings, and each becomes an instrument quoted from a proposal stream (or a
poll where Deriv will not stream one).

    R_75:CALL:5m                  rise, five minutes
    R_75:ONETOUCH:5m:+1.5         touch a barrier 1.5 above entry
    R_75:EXPIRYRANGE:1h:+2:-2     end between two barriers
    R_75:MULTUP:x100              multiplier, no expiry
    1HZ75V:DIGITOVER:5t:3         five ticks, last digit over 3

## Ordering

Buy a contract with a market order **in quote quantity**: the quantity is the
stake in account currency.

```python
order = self.order_factory.market(contract_id, OrderSide.BUY, Quantity(10, 2), quote_quantity=True)
self.submit_order(order, params={"max_price": 0.47})
```

- The client asks for a fresh proposal at that stake and buys it by proposal id,
  which Deriv de-duplicates. `max_price` (per unit of payout) refuses a quote
  that moved above it; `stop_loss`, `take_profit` and `cancellation` pass
  through for multipliers.
- The fill is the contract: quantity becomes payout units at
  `buy_price / payout`, so the risk engine and the portfolio both see the stake.
- Each contract is its own position (`HEDGING`, position id `DERIV-<contract_id>`).
  Settlement - expiry, early sale, stop-out - is a SELL fill at
  `sold_for / units`, so **realised P&L is `sold_for - buy_price`**.
- A reduce-only SELL on the contract instrument sells this strategy's open
  contracts, oldest first, up to its quantity. Anything else is denied with the
  reason: an order on the index, a limit order, a buy not in quote quantity.
- **A buy with no reply is looked up, not rejected.** Deriv documents no
  idempotency key; a committed buy is in `statement` at once, so the client
  searches it from just before the send. Found, it fills; absent, it rejects;
  the lookup itself failing leaves the order SUBMITTED for reconciliation.

- **A deal cancellation** is a reduce-only SELL with `params={"cancel": True}`,
  on a multiplier bought with `params={"cancellation": ...}`, inside its window.
- **A closed market refuses the buy** with the reason, from `trading_times`
  (`check_trading_times`, on by default). An unreadable calendar does not block.

### Orders on an underlying are multipliers

A rule that trades `R_75.DERIV` or `frxEURUSD.DERIV` in units, as `zones` and
`bands` do, is traded as a `MULTUP` (buy) or `MULTDOWN` (sell) carrying the same
position. This section is the design, and the table below the measurements it
rests on.

- The multiplier is the largest Deriv lists whose stop-out lies beyond the
  rule's stop by `multiplier_buffer` (2%): the smallest stake for the position,
  so the least a gap can take. A stop every multiplier stops out before is
  rejected with each reason.
- The stop and target are sent as money **including Deriv's commission**
  (stop: move + commission; target: move - commission), as Deriv prices them.
- A stop moved to break-even or into profit cannot be held by Deriv (its stop
  loss is a loss of at least $0.10); it is cleared there and held here, selling
  on the first tick through it.
- Fills: the entry at Deriv's entry tick (the one after the purchase), with the
  commission; the close at the price that makes the position's P&L Deriv's.
- The stake is in USD for every pair; a cross such as EURAUD is sized through
  EURUSD's price. `frxAUDCAD` and `frxAUDNZD` list no multipliers.
- Resting entries are denied: a multiplier has none. An order sized as a stake
  (`quote_quantity`) is denied: an underlying is sized in its units.
- The commission rate (commission over `stake x m`) is written to the cache per
  instrument (`utils/commission.py`) for the cost state: the data client prices one
  $`proposal_stake` multiplier at the largest listed `m` on each quoted underlying, only
  when some rule reads the cost state (`commission_probe`, set by the node), and every
  proposal the execution client prices refines it.
- The account is a margin account with no margin rate: Deriv's balance, which has
  the stakes taken out, is the only record of the money.

Measured on Deriv on 2026-12-14: quotes at every multiplier on 13 symbols, four
$1 demo trades, and a local Nautilus check of the account type.

| | Measured |
| --- | --- |
| P&L | `stake x m x (exit / entry - 1) - commission`, to within $0.007 on four trades; USDJPY paid in USD |
| Commission, as a share of the position, at any multiplier | R_75 0.045%, USDCHF 0.036%, BTC 0.035%, JD75 0.034%, USDJPY 0.029%, EURAUD 0.026%, EURUSD and EURCAD 0.024%, USDCAD 0.021%, Boom 0.015%, gold 0.012%, Step 0.0016% |
| Limits | a $3 stop loss at R_75 x100 sits where the move is worth $2.55 ($3 less the $0.45 commission); a $5 target where it is worth $5.45; held to the cent on EURUSD, USDJPY, JD75 and Boom |
| Stop-out | at `(f x stake - c) / (stake x m) x E` from entry: 77% of `E / m` at R_75 x500. `f` is 1 on forex, crypto, R_75 and Step; Jump and Boom stop out at 90% of the stake at their smallest multiplier, down to 50% at their largest |
| Stop loss | at least `max($0.10, c + $0.01)`; 0, -0.5 and 0.02 were refused with `LimitOrderAmountTooLow` |
| Entry | Deriv's next tick after purchase: 2 s and 7.7 points later on R_75, 1 s on forex |
| Account | Nautilus will not load a currency pair onto a single-currency cash account (`InvalidConfiguration`) |

On the demo account, a protected $200 R_75 buy through a node was bought at x200
for $1, booked at Deriv's entry tick with the $0.09 commission, and closed for
$0.91, a realized P&L of -$0.09: Deriv's, to the cent.

### Brackets and trailing

Deriv holds a stop loss and take profit only on `MULTUP`, `MULTDOWN` and `ACCU`,
as money: the most the contract may lose or make. On the contract instrument,
priced per unit of stake, that is a price, so a Nautilus bracket maps directly:

```python
bracket = self.order_factory.bracket(
    contract_id,
    OrderSide.BUY,
    Quantity(10, 2),
    quote_quantity=True,
    sl_trigger_price=Price(0.8, 4),  # lose $2 of $10
    tp_price=Price(1.5, 4),  # make $5
)
self.submit_order_list(bracket)
```

- The legs rest at the venue as the contract's `limit_order` and fill at
  settlement: the stop on a close below the stake, the target above it; the
  other leg is cancelled.
- **Trailing is `modify_order` on the stop**, which sends `contract_update`
  with both limits (the docs do not say an omitted one is kept). Deriv has no
  trailing stop of its own; each move is one request.
- A sale and a `contract_update` on one contract are serialised, the update
  first. Deriv still refuses a sale "because contract was updated" beside one,
  so that refusal alone is sold again, up to three times, while the contract
  reads open.
- `cancel_order` on a leg clears that limit. Nothing else rests, so cancelling
  or modifying any other order is rejected with the reason.
- A fixed-payout contract has no stop at Deriv - its barrier and expiry are its
  bracket - so a bracket on one is denied. So is a bracket with deal
  cancellation, since the docs do not say limits apply inside its window.
- `limit_history(contract_id)` on the execution client lists every change.

### Why a contract closed

Every close is published on the message bus as `deriv.closed`, a dict with
`contract_id`, `position_id`, `instrument_id`, `strategy_id`, `stake`,
`sold_for` and `reason`:

| `reason` | When |
| --- | --- |
| `sold`, `cancelled` | this node sold it, or used deal cancellation |
| `stop_out` | a multiplier lost its whole stake |
| `stop_loss`, `take_profit` | the loss or gain reached that leg's amount |
| `knocked_out` | any other contract that lost its whole stake |
| `sold_elsewhere` | a multiplier closed short of both legs and not by this node |
| `expired` | everything else, which is a fixed-payout contract settling |

```python
self.msgbus.subscribe("deriv.closed", self.on_contract_closed)
```

A close with no order behind it fills a `DERIV-SETTLE-<contract_id>` order tagged
`close:<reason>`.

**Finished is `is_sold`, or `is_expired` with `is_settleable`.** A contract stopped
out at Deriv can stay listed in `portfolio`, expired and unsold, refusing a sale. It
settles here at `buy_price + profit` - on the stream, on a refused sale, or at start,
where every position the cache holds is looked up - and once closed here it is
neither followed nor reported to reconciliation again.

**The engine's position check never sees a held position as missing.** Each check
looks up every contract `portfolio` leaves out: a finished one settles at Deriv's
price, an open or unreadable one is reported as held. Unreported, the engine nets the
instrument with an invented `<instrument>-EXTERNAL` position it cannot close again,
since its closing fill reuses the rule's filled entry. One already invented is closed
at its own open price, for no P&L, by a `DERIV-VOID-*` order, once the contracts
reported account for every other position on the instrument.

### A held contract's value, and selling one by name

While a contract is open, each update Deriv sends is published as
`deriv.contract`: `bid` (Deriv's sell-back price, per unit, the units of the
position), `barrier`, `high_barrier`, `low_barrier`, `spot`, `spot_time`,
`expiry` and `sellable`, with the same identifiers as `deriv.closed`. A rule
prices the sale from it with no import of this package.

A SELL carrying a `position_id` sells that contract only; without one it sells
the rule's oldest contracts on the instrument up to its quantity. A position the
node does not hold is denied.

### What the demo account answered

Three $1 `R_75:MULTUP:x100` contracts, bought, updated and sold through these
clients on 2026-12-14.

- **Limits are money.** `stop_loss: 0.5` on a $1 stake came back as
  `order_amount: -0.5`, with the barrier it implies in `value`. A stop price of
  0.5 here is therefore a $0.50 loss, as `limit_amount` computes.
- **The venue bounds each leg, per contract.** The proposal's
  `validation_params` gave a stop loss of $0.10 to $1.00 (the stake) and a take
  profit of $0.10 to $50.00. A bracket outside them is refused at the proposal,
  before anything is bought, and comes back as a rejection with the reason.
- **Every contract also carries a `stop_out`** at the whole stake, which no
  order represents; a stop price of 0 is the same loss.
- **Moving the stop works, but at most once a second, and the purchase counts
  as the first change.** Deriv answers a faster update with
  `ContractUpdateTooFrequent`, so a strategy that trails faster would get "too
  frequent" rejections. The client therefore spaces each contract's updates a
  second apart, the buy included, and retries once if Deriv still refuses: a
  stop moved on the fill is sent a second later, not rejected. Moves queue in
  order, so a strategy trailing faster than that falls behind; trail on bars.
- **A contract cannot be sold before its entry tick**: `InvalidtoSell: Waiting
  for entry tick`, about a second in. A refused sale comes back to the strategy
  as an `OrderRejected` with Deriv's reason, and the contract stays open; send
  the sale again.
- **`take_profit: null` clears the target**, as `cancel_order` assumes; its
  history row then reads `order_amount: "0"`. History amounts are strings.
- **A sale's transaction carries `amount` equal to `sold_for`.** Settlement
  still reads `sell_price` from the contract, which agreed.
- Open-contract prices are strings and `is_sold` an integer, as parsed.
- **Opposite sides can be held at once.** A `MULTUP` and a `MULTDOWN` on R_75
  were open together, each its own position; a SELL only closes, so the other
  side is a BUY of the other contract.
- **Deriv closes a contract without saying why**: `status` is null once sold.
  Seen: a $0.10 stop closing for $0.89, a stop-out for $0.00, a $0.10 target
  for $1.13. The reason is read from the proceeds and published, below.
- Not settled: whether an update naming one leg keeps the other. Both are
  always sent, so nothing depends on it.

## Market data

- Ticks as `QuoteTick` and `TradeTick` (`price` is Deriv's `quote`). A tick's
  `id` is its subscription's, the same on every tick, so a trade is identified
  by its epoch, and a tick resent after a reconnect is not delivered twice.
- Contract quotes: a multiplier's proposal stream re-prices every tick and is
  subscribed. A fixed-payout proposal answers its subscription once and then
  sends nothing, on the public and the trading socket alike, so those are
  polled every `proposal_poll_secs` (5 s); a warning says when the polls would
  pass Deriv's 80 a minute.
- Candles as `EXTERNAL` bars at 1, 2, 3, 5, 10, 15, 30 minutes, 1, 2, 4, 8
  hours and 1 day; any other spec is refused, not approximated. The stream
  repeats the forming candle every tick, so a bar is published once, when the
  next candle's first frame arrives, stamped at its close. A gap in frames
  refetches the candle from `ticks_history`.
- `request_bars` returns closed candles only.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `TRADING_DERIV_ENV` | **live** | `demo` or `testnet` for the demo account; an unknown word refuses to start |
| `TRADING_DERIV_OAUTH_TOKEN` or `TRADING_DERIV_API_TOKEN` | - | trading only |
| `TRADING_DERIV_APP_ID` | - | required with an API token |
| `TRADING_DERIV_ACCOUNT_ID` | the only account of the network's type | |
| `TRADING_DERIV_CONTRACTS` | none | comma-separated specs |
| `TRADING_DERIV_WS_URL`, `TRADING_DERIV_HTTP_URL` | the options API | |

Every variable is read as `TRADING_<VENUE>_<WHAT>` first, then
`TRADING_<KIND>_<WHAT>`, so two Deriv accounts on one node carry two keys. Market
data needs no credentials.

`TRADING_DERIV_ENV` is one word, case and spaces ignored:

| Value | Account |
| --- | --- |
| `demo` | the demo account, play money |
| `testnet` | the demo account too: Deriv has no testnet, and the word is kept so the setting reads as it does for other venues |
| `live`, or unset | **the real account, real money** |
| anything else, such as a typo like `dmeo` | **refused**: the node does not start, and the error names the accepted words |

Other venues fall back to their default on a word they do not know. Deriv's
default is the real account, so a misspelling here would trade real money
silently; it stops the node instead.

A node trading the demo account with a personal access token:

```sh
TRADING_DERIV_ENV=demo                      # unset is live
TRADING_DERIV_API_TOKEN=pat_...             # from the dashboard's API tokens page
TRADING_DERIV_APP_ID=...                    # from registering an app; a token alone is refused
TRADING_DERIV_CONTRACTS=R_75:CALL:5m,R_75:MULTUP:x100
```

The token and app id are the two values the dashboard gives; the variable names
are the adapter's, whatever a key file calls them. With `ENV=demo` and no
`ACCOUNT_ID`, the adapter picks the token's only demo account and refuses to
guess between two.

Trading opens its socket through a single-use URL from
`POST /trading/v1/options/accounts/{id}/otp`, fetched again on every reconnect.
`generate_pkce_pair`, `build_oauth_url` and `exchange_oauth_code` obtain an
OAuth token.

### The app id

A personal access token is refused on every REST call without
`Deriv-App-ID`, before the token itself is read. There is no way around
registering an app:

- **It comes only from the dashboard.** Register an application at
  developers.deriv.com; the app id is shown there. Creating a token does not
  create one. No documented endpoint lists, returns or registers an app id.
- **A public or legacy id does not work.** With a valid token, `1089` (the old
  API's test id) answers `401 Invalid application`; the docs list a legacy id
  as a cause of "Invalid App ID".
- **Market data does not need one.** The public socket answers without an app
  id or a token, so a node with no credentials still gets bars and quotes.

What each failure answers, measured against `GET /trading/v1/options/accounts`:

| Sent | Reply |
| --- | --- |
| a token, no app id | `401` `Deriv-App-ID header is required for PAT tokens` |
| a token, a legacy app id | `401` `Invalid application` |
| an invalid token, any app id | `401` `Invalid or expired token` |

## Transport

`DerivWebSocketClient` wraps Nautilus's Rust `WebSocketClient`:

- keepalive `{"ping":1}` every 30 s;
- Deriv's per-minute limits as keyed quotas: 80 shared by proposal,
  proposal_open_contract, buy and sell; 30 by portfolio, profit_table and
  statement; 220 for the rest; ping and forget exempt;
- on a drop, pending requests fail with `DerivNoReplyError`, a fresh URL is fetched,
  every live stream is replayed under its stable handle, and the execution
  client looks up every open contract in case it settled meanwhile.

`DerivNotSentError` means the request never left; `DerivNoReplyError` means it may have
been acted on. Only the second needs a lookup.

## Beyond the node

These act on the account directly; nothing in a running node calls them.

| | Module | Notes |
| --- | --- | --- |
| Server-side automation (`auto_*`) | `websocket/automation.py` | contracts a run buys are not Nautilus orders and not in the portfolio |
| Bulk purchase, up to 100 accounts | `DerivHttpClient.bulk_purchase` | each account's own token, never the bearer; no request id, so never retried |
| Wallets: balances, history, rates, transfers | `http/wallets.py` | transfers carry a `request_id` the venue de-duplicates, so a retry reuses it |
| Payment agents: listing, deposits, withdrawals | `http/payment_agents.py` | never retried: a retry answers `RequestIDUsed` for a transfer that went through |
| Partner and markup reports, nickname, health | `http/partners.py`, `DerivHttpClient` | read only |

REST retries GETs only, unless the venue de-duplicates the POST. Errors carry
the venue's `code` and `message` from its documented `errors` list; the
authentication refusals above are plain text instead, so they arrive as a
message with no code.

## Probes

`probe_notouch_params` finds a `(duration, barrier)` that NOTOUCH will quote
on, since the server refuses one whose payout rounds to the stake.
`probe_vanilla_barrier` picks from the strike ladder a vanilla proposal
publishes, which moves with spot. Both are blocking requests: call them at
start or after a refusal, not per tick.

## Tests

`tests/deriv/` runs against a local Deriv (`fake_server.py`): real sockets for
the transport, real HTTP for REST, and a real `TradingNode` for the order flow
in `test_node_e2e.py`. Nothing reaches the network. `tests/test_venue_deriv.py`
pins the environment settings and the symbol mapping to the MT5 route.
