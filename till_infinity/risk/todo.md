# Risk: what is planned and not built

## Book protection and consistent profit taking

The operator's position: strategies manage exits one position at a time, so the
book can make a lot and give most of it back. On 2026-12-15 the open book on Deriv
reached about +$375 and fell to +$265 with every rule's exit working as designed.
All the signals are not wrong at once; the book-level view is the risk module's job.

### Built

- `basket.take_sigma` and `basket.stop_sigma` (`TRADING_BASKET_TAKE_SIGMA`,
  `TRADING_BASKET_STOP_SIGMA`, 0 is off): close everything when the floating total
  reaches k book sigmas up, or k down. `book_sigma` is the root sum of each
  position's opening risk, so it assumes independence and fires early on a
  correlated book.
- `strategies/_sweep.py`: the desk that carries out a `basket.close`, sweeps
  positions whose desk is not running, and closes all on the `close-all` flag file.

### Planned

1. **Give-back in sigma units, both ways.** Once the book has been up at least `a`
   sigmas, close all if it falls `b` sigmas from its peak; and once it has been down,
   the mirror: close if a recovery stalls and it slides `b` sigmas from its best. `basket_give_back` exists as a share of
   the peak; the sigma form scales with how much is at risk.
2. **Selective, by momentum, instead of all or nothing.** When the book trips, read
   each position's momentum: let winners that have run deep keep running under their
   trail, cut the losers and the stalled. This replaces closing everything at +k sigma.
3. **Measure before trusting either.** Under a driftless walk every book exit has
   the same expectation (the 1/(1+N) arithmetic); what one buys is a smoother curve
   and a shallower drawdown. Replay each rule on the desk's own Deriv history
   (`profit_table`) against a random close at the same duty cycle, and report the
   book's Sharpe and drawdown beside the realised P&L, not P&L alone.
4. **Correlation in `book_sigma`.** Use the positions' return correlation, so ten
   longs on USD pairs count as nearer one bet than ten.
