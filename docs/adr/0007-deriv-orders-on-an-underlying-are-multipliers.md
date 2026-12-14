# 0007. A Deriv order on an underlying is a multiplier contract

- **Status:** Accepted (2026-12-14), with the margin account and the crosses'
  conversion approved. Every venue claim below was measured on Deriv the same
  day: free quotes at every multiplier on 13 symbols, four $1 demo trades, and a
  local Nautilus check of the account type.
- **Date:** 2026-12-14
- **Depends on:** 0006 (a strategy is entry, exits, reason and orders)

## Context

`tis` trades Deriv alone (`TRADING_VENUES=DERIV`) with `zones` and `bands`. Both
size a position in **units of the underlying** from their stop, enter at
market, protect it with a reduce-only `STOP_MARKET` (zones adds a `LIMIT`
target) in one order list naming its position, trail the stop with
`modify_order` each bar, and exit with a reduce-only market order. The Deriv
execution client denies every one of these: it takes orders only on contract
instruments such as `R_75-MULTUP-x100`.

Deriv's options API has no plain position in an underlying. It has
**multipliers**, which are one: a `MULTUP` or `MULTDOWN` pays
`stake x multiplier x (exit / entry - 1)` less commission, so a stake of
`units x entry / multiplier` carries the P&L of `units`. Measured on four demo
trades (R_75 at x100 and x500, USDJPY x100, EURUSD x800), Deriv's `sold_for`
matched that formula to within $0.007, the rounding of a two-decimal price,
and the JPY-quoted pair paid in USD with no conversion.

Every symbol on `tis` lists multipliers (100-800 on forex, gold and crypto;
50-500 on R_75; 15-150 on JD75; 750-7500 on Step; 100-500 on Boom) **except
`frxAUDCAD` and `frxAUDNZD`, which list none.**

## Decision

**The Deriv execution client translates an order on an underlying into a
multiplier contract, and reports it back as a position in that underlying.**
The rules do not change: the code that was measured is the code that trades.
A new module, `venues/deriv/multiplier.py`, holds the arithmetic as pure
functions; `execution.py` routes to it when the order's instrument is not a
contract.

| The rule sends | Deriv receives |
| --- | --- |
| market BUY `q` units, stop `S`, target `T` | `MULTUP`, stake `q x E / m`, `stop_loss = q x (E - S) + c`, `take_profit = q x (T - E) - c` |
| market SELL `q` units | `MULTDOWN`, the same with the signs reversed |
| `modify_order` on the stop | `contract_update` (one a second, already enforced) |
| cancel the target | `contract_update` with `take_profit: null` |
| reduce-only market exit, or `close_all_positions` | `sell` of that contract |
| a resting `LIMIT` entry | **denied**: multipliers have no resting entry |

`E` is the latest spot in the cache when the order arrives; `c` is the
commission in money.

**Deriv's stop-loss and take-profit amounts include the commission.** On R_75
x100 a $3 stop loss sits where the price move is worth $2.55 ($3 less the $0.45
commission) and a $5 target where it is worth $5.45. The same held to the cent
on EURUSD, USDJPY, JD75 and Boom. Mapping the rule's prices without `c` would
put every stop and target `c` too close.

**The commission is a fixed share of the position's size**, the same at every
multiplier, charged at purchase: R_75 0.045%, USDCHF 0.036%, BTC 0.035%, JD75
0.034%, USDJPY 0.029%, EURAUD 0.026%, EURUSD and EURCAD 0.024%, USDCAD 0.021%,
Boom 0.015%, gold 0.012%, Step 0.0016%. It depends on the units the rule asked
for, not on the multiplier chosen.

**The multiplier is the largest one Deriv lists for the symbol whose stop-out
sits beyond the rule's stop by a margin.** The stop-out is not at `E / m`:
the commission counts as a loss from purchase, so it sits at
`(f x stake - c) / (stake x m) x E` from entry, where `f` is the share of the
stake it stops out at (R_75 x500's is 77% of `E / m`). `f` is 1 on forex,
crypto, R_75 and Step, but **Jump and Boom stop out early**: at 90% of the stake
at their smallest multiplier, down to 50% at their largest. So the choice uses
Deriv's own numbers, not a formula: each proposal's `validation_params` gives
the largest stop loss allowed, which is the stop-out, and a multiplier fits when
`stop_loss x (1 + buffer)` is within it, with `buffer = 0.25`. The largest that
fits needs the smallest stake for the same exposure, so the most a gap can take
is as small as it can be, while the loss at the stop is the rule's own. If even
the smallest multiplier stops out first, the order is denied with the numbers.

**The stake is in USD whatever the pair is quoted in.** For a USD-quoted pair
or a synthetic it is `q x E / m`. For a USD-based pair (USDJPY, USDCAD, USDCHF)
the position's USD size is `q` itself, so the stake is `q / m`. A cross (EURAUD,
EURCAD) needs EURUSD's price for it.

**Fills.** The entry fills at Deriv's `entry_spot` for `q` units. The close
fills at the price that makes Nautilus's P&L equal Deriv's:
`entry +/- (sold_for - stake + c) / q`, with `c` reported as the fill's
commission. So the portfolio, the journal and the broker agree to the cent.

**A stop that trails into profit is held by the client.** Deriv's `stop_loss`
is an amount *lost*, at least `max($0.10, c + $0.01)`: on a demo contract a stop
loss of 0, -0.5 and 0.02 were each refused with `LimitOrderAmountTooLow`. So a
stop at break-even, where the loss would be the commission alone, cannot be held
there either. Once a trailed stop is that close to the entry or past it, the
client clears Deriv's stop loss, keeps the stop itself, and sells the contract
on the first tick through it, logging that the protection is now local. Deriv's
stop-out remains underneath it.

**The Deriv account becomes a margin account, and Deriv's balance stays the
only record of the money.** Nautilus will not load a currency pair onto a
single-currency cash account at all (checked: `InvalidConfiguration`). A margin
account opened a long and a short on underlyings and still bought a
fixed-payout contract. But it does not lock the stake: it locks
`value / leverage x margin rate`, and the Deriv instruments carry rates of 0.01
to 0.05. Deriv already takes the stake out of the balance it streams, which the
client reports as the account state, so a Nautilus margin on top would count it
twice. The underlyings' margin rates are set to zero, and the balance comes
from Deriv alone.

## Limits, stated where they bite

- **`frxAUDCAD` and `frxAUDNZD` cannot trade this way**: they list no
  multipliers.
- **The fill is Deriv's next tick after purchase**, not the quoted spot or the
  bar that decided it: 2 s and 7.7 points later on R_75, 1 s on forex.
- **A jump past the stop costs up to the stop-out**, not the stop: the whole
  stake on most symbols, 50 to 90% of it on Jump and Boom, which gap by design
  (`jump-fills-need-ticks`).
- **Commission is charged on every contract** at the rates above. A rule
  measured gross on MT5 spreads has to be re-costed at them.
- **Deriv refuses a sale in a contract's first second.** A rule that exits on
  its entry bar gets an `OrderRejected` and must ask again.

## Consequences

- `zones` and `bands` trade on Deriv with no change, and so can any later rule
  that enters at market.
- The execution client grows a second kind of open contract. Restart recovery
  (`_track_open_contracts`) has to rebuild it, including a stop held locally.
- Tests run a real node against the local Deriv fake: entry and stop mapping
  with the commission, multiplier choice and its refusal, a trail past entry
  going local, exit, and P&L equal to Deriv's to the cent. Then an hour of
  `bands` on the demo account before `tis` trades it.

## Settled with the operator

1. The margin account, with Deriv's balance as the only record of the money:
   yes.
2. The crosses EURAUD and EURCAD convert their stake through EURUSD's price in
   the first version: yes.
3. The stop-out margin is `multiplier_buffer` on the execution client's config,
   0.25 by default; no answer was given, so it is a setting rather than a
   constant.
