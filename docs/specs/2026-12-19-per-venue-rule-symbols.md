# Per-venue rule symbol lists

**Status:** implemented, 2026-12-19.

## What this fixes

`TRADING_VENUES=DERIV,MT5` brings up a second venue that **trades nothing**,
and says nothing about it. Measured on the live desk on 2026-12-19: 28
strategies registered, every one suffixed `_DERIV`, `bar_polls=0` on MT5,
while MT5 itself was healthy - 15 feeds subscribed, quotes arriving,
`ExecClient-MT5` reporting the terminal would accept orders.

The cause is one asymmetry in `desks.symbols_of`:

```python
book = leaf.symbols if leaf and leaf.symbols else symbols(venue)  # per venue
narrowed = os.environ.get(f"TRADING_SYMBOLS_FOR_{rule.upper()}")  # shared
return tuple(name for name in book if name in keep)  # book AND keep
```

`book` is venue-aware; the narrowing key is not. A rule list naming Deriv's
API symbols (`cryBTCUSD`, `R_75`, `stpRNG2`) intersected with an MT5 book
(`EURUSD`, `Volatility 75 Index`, `Step Index 200`) is **empty**, so no rule
ever claims an MT5 instrument. The two venues name the same underlying
instruments differently, which is a property of the brokers, not a
misconfiguration.

## Approaches considered

1. **A canonical instrument with per-venue aliases.** One logical `R_75` that
   each venue resolves to its own spelling, so a rule list is written once.
   Correct model of reality, and far the largest change: it touches the
   registry, `feeds_for`, `risk/exposure`, the book config and every place a
   broker symbol is currently the identity. Not justified by one venue pair.
2. **Intersect the rule list with the book and fall back to the whole book
   when the intersection is empty.** Two lines, no new key. Rejected: it turns
   a deliberate narrowing into a silent widening, so a rule deliberately kept
   off an instrument would start trading it the moment a venue was added. That
   is the opposite of what `TRADING_SYMBOLS_FOR_<RULE>` exists to guarantee.
3. **A per-venue override of the rule list** - `TRADING_SYMBOLS_FOR_<RULE>_<VENUE>`,
   falling back to the shared key. **Chosen.** It is the convention
   `TRADING_SYMBOLS_<VENUE>` already sets for the book, so there is one rule to
   learn rather than two; absent the key, behaviour is byte-for-byte what it is
   today; and it keeps narrowing as narrowing.

## The design

`symbols_of(rule, venue)` reads `TRADING_SYMBOLS_FOR_<RULE>_<VENUE>` first and
`TRADING_SYMBOLS_FOR_<RULE>` second. Unset or blank falls through, so a
single-venue deploy is unaffected by the key existing.

Narrowing still never adds: the result stays `book AND keep`, so a name the
venue does not carry is dropped rather than opened.

### A second derivation of the splitting, fixed here too

The key was parsed with a bare `narrowed.split(",")` while every other symbol
list goes through `utils.env.symbol_names`, whose own docstring records that
"two derivations of this disagreed on exactly the names that have a space in
them". Under the bare split, `TRADING_SYMBOLS_FOR_BANDS="EURUSD GBPUSD"` - the
whitespace form every existing deploy and test uses - is one name, matches
nothing, and the rule runs on **no instruments without raising**. It now uses
`_names`, so commas-win-over-spaces holds on both sides of the intersection.

## Out of scope

Choosing *which* MT5 instruments each rule should trade. That is a trading
decision and a cost-gate question per
`cost-screens-need-the-rule-own-stop`; this change only makes it expressible.
Until the new keys are set, MT5 stays subscribed and quoting but builds no
strategies, which is the current state and is deliberate.

## Verification

Three tests in `tests/test_rule_symbols.py`, two of which were watched failing
first (both returned `()` - the real symptom):

- a rule narrowed per venue returns that venue's names
- the shared list still applies where a venue names none (the fallback)
- a whitespace-separated rule list splits like every other list
