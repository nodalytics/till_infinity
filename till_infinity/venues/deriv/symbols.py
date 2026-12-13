"""Deriv's own symbol names, as the feed names this desk's rules key on.

**One market must be one feed name across venues**, or a measurement taken
through MT5 cannot be matched to an order placed natively. The MT5 route gets
there by lower-casing the broker's own name - `Volatility 75 Index` becomes
`volatility 75 index`, spaces kept, see `venues/mt5/symbols.feed_of` - so that
is the string this module has to produce from Deriv's API spellings, which are
nothing like it: `R_75`, `1HZ100V`, `BOOM1000`, `frxXAUUSD`.

Hence an explicit table rather than a derivation. There is no rule that turns
`R_75` into `volatility 75 index`, and inventing one would be a second
spelling - which this repository has already paid for twice, in the stop
overshoot book (`tests/test_overshoot_keys.py`) and in `facts/swap.py`.
"""

from __future__ import annotations

#: Deriv's API symbol to the broker name its MT5 listing carries. The feed name
#: is that name lower-cased, so this table is the whole of the mapping.
BROKER_NAMES: dict[str, str] = {
    # Volatility indices, two-second and one-second ticks.
    "R_10": "Volatility 10 Index",
    "R_25": "Volatility 25 Index",
    "R_50": "Volatility 50 Index",
    "R_75": "Volatility 75 Index",
    "R_100": "Volatility 100 Index",
    "1HZ10V": "Volatility 10 (1s) Index",
    "1HZ15V": "Volatility 15 (1s) Index",
    "1HZ25V": "Volatility 25 (1s) Index",
    "1HZ30V": "Volatility 30 (1s) Index",
    "1HZ50V": "Volatility 50 (1s) Index",
    "1HZ75V": "Volatility 75 (1s) Index",
    "1HZ90V": "Volatility 90 (1s) Index",
    "1HZ100V": "Volatility 100 (1s) Index",
    # Boom and crash. The jump instruments that leapfrog a stop rather than
    # fill it - which is why `node/config.DEFAULT_STOP_OVERSHOOT` exists.
    "BOOM300N": "Boom 300 Index",
    "BOOM500": "Boom 500 Index",
    "BOOM1000": "Boom 1000 Index",
    "CRASH300N": "Crash 300 Index",
    "CRASH500": "Crash 500 Index",
    "CRASH1000": "Crash 1000 Index",
    # Step and range break.
    "stpRNG": "Step Index",
    "stpRNG2": "Step Index 200",
    "stpRNG3": "Step Index 300",
    "stpRNG4": "Step Index 400",
    "stpRNG5": "Step Index 500",
    "RDBEAR": "Bear Market Index",
    "RDBULL": "Bull Market Index",
    # Jump indices.
    "JD10": "Jump 10 Index",
    "JD25": "Jump 25 Index",
    "JD50": "Jump 50 Index",
    "JD75": "Jump 75 Index",
    "JD100": "Jump 100 Index",
}

#: The three prefixes Deriv puts on real markets. `frx` covers FX *and* metals -
#: `frxXAUUSD` is gold - so the prefix says nothing about the asset class.
PREFIXES: tuple[str, ...] = ("frx", "cry", "WLD")


def broker_name(symbol: str) -> str:
    """Deriv's API symbol as the broker names the same instrument elsewhere."""
    return BROKER_NAMES.get(symbol, symbol)


def feed_of_symbol(symbol: str) -> str:
    """The feed name this desk's rules key on, from a Deriv API symbol.

    A synthetic goes through `BROKER_NAMES` so that it lands on the same string
    the MT5 route produces. A real market only needs its prefix dropped:
    `frxEURUSD` is `eurusd` and `frxXAUUSD` is `xauusd`, which is what the
    corpus and the cost tables already call them.
    """
    want = symbol.strip()
    named = BROKER_NAMES.get(want)
    if named is not None:
        return named.lower()
    for prefix in PREFIXES:
        if want.startswith(prefix):
            return want[len(prefix) :].lower()
    return want.lower().replace("/", "")
