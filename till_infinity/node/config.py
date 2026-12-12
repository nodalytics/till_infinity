"""Which instruments, on which terminal, with how much risk.

Env vars are read with a ``TRADING_`` prefix, matching the other services.

Two decisions in here are worth more than the numbers around them.

**Paper is the default, and arming is explicit.** `TRADING_LIVE=1` is the only
thing that sends an order to a real account. Every other setting can be wrong
and cost a backtest; this one can be wrong and cost money, so it does not
default to on, is not implied by configuring a terminal, and is printed at
start-up whichever way it is set.

**Gold and BTC are the default instruments; the rest are opt-in.** Not because
the others cannot be scalped, but because the broker has to actually quote
them. A retail MT5 account that carries XAUUSD and BTCUSD very often does not
carry SOLUSD or US100 under any name, and a scalper that discovers this at the
moment of firing has already decided to trade. Availability is resolved once,
at start-up, against the terminal - see `symbols.py`.
"""

from __future__ import annotations

import math
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from till_infinity.utils.env import env as _env
from till_infinity.utils.env import flag as _flag
from till_infinity.utils.env import number as _float
from till_infinity.utils.env import whole as _int
from till_infinity.utils.logging import get_logger

from ..facts import books, costs
from ..risk import plans
from ..risk.envelope import Envelope
from ..risk.monitor import Watch
from ..risk.plans import DEFAULT_PLAN, Plan
from ..utils import slugify

#: **Re-exported, not redefined.** This arithmetic started here and now lives
#: in `utils/magic.py`, alongside `utils/topics.py` for the same reason: an
#: identifier convention that whoever writes it and whoever reads it must agree
#: on belongs below every service, so neither has to import the other. Its
#: docstring records the two intermediate homes and why each was wrong. Every
#: caller that reads these from here still works, which is why the names stay
#: visible.
from ..utils.magic import (  # noqa: F401
    DEFAULT_MAGIC,
    MAGIC_BAND,
    MAGIC_ORDER,
    RULE_TAG,
    magic_for,
    ours,
    rule_from_tags,
    strategy_for,
)

log = get_logger(__name__)

#: Broker names for each instrument the price side tracks, best first.
#:
#: MT5 symbol naming is a broker-by-broker affair - spot gold is `XAUUSD` at
#: most, `GOLD` at some, and either of those plus a suffix (`.raw`, `.r`, `m`,
#: `.pro`) on the raw-spread account types. The suffixes are handled separately
#: in `symbols.py` because they cross-multiply with every name here; this table
#: only carries the genuinely different *names*.
#:
#: Keys are the price side's feed names, so an instrument is one word from the
#: signal to the order. Anything absent from this table cannot be traded even
#: if the broker quotes it, which is deliberate: the scalper acts on `LEVEL`
#: signals, and those only exist for feeds `prices` collects.
#: Broker-only instruments, by their exact name on the account.
#:
#: Synthetics have no underlying, so no venue outside the broker quotes them
#: and no alias guessing is possible or wanted: `Volatility 75 Index` is the
#: only name that resolves. The feed slug is derived the same way
#: `prices.broker_feeds` derives it, so one instrument has one name on both
#: sides of the bus.
#:
#: They also never close - measured quoting normally on a Saturday with every
#: real market on the account hours stale - which makes them the only thing
#: here a weekend session gate has nothing to say about.
SYNTHETICS: tuple[str, ...] = (
    "Volatility 10 Index",
    "Volatility 25 Index",
    "Volatility 50 Index",
    "Volatility 75 Index",
    "Volatility 100 Index",
    "Step Index",
    "Boom 500 Index",
    "Boom 1000 Index",
    "Crash 1000 Index",
    # Added 2026-08-30 on the cost screen in research/catalogue.md. Every one
    # of these costs the same or less to cross than the nine above - 0.116v to
    # 0.199v against their 0.075v to 0.244v - measured in volatility units,
    # which is the only currency that compares across instruments. In points
    # the synthetics look ten times dearer than FX and the ordering inverts.
    "Range Break 100 Index",
    "Range Break 200 Index",
    "Jump 10 Index",
    "Jump 25 Index",
    "Crash 300 Index",
    "Crash 500 Index",
    # The one-second variants. Same generated processes, ticking every second
    # rather than every two, so they carry roughly twice the quote rate for the
    # same structure - the cost worth watching here is bus traffic, not spread.
    "Volatility 10 (1s) Index",
    "Volatility 25 (1s) Index",
    "Volatility 50 (1s) Index",
    "Volatility 75 (1s) Index",
    "Volatility 100 (1s) Index",
)


def broker_slug(name: str) -> str:
    """`Volatility 75 Index` -> `volatility_75_index`.

    The one place a broker symbol becomes a feed name. Every table that has to
    agree - instruments, exposure legs, price feeds - derives its key from
    here, so they cannot drift apart the way a second hand-written list does.
    """
    return slugify(name).lower()


def register_broker_instruments(names: Sequence[str]) -> tuple[str, ...]:
    """Make broker symbols tradable. Returns the feed names added.

    See `trading-config.md` in research/docs.
    """
    from ..risk.exposure import register_broker_legs

    added: list[str] = []
    for raw in names:
        name = raw.strip()
        if not name:
            continue
        slug = broker_slug(name)
        if not slug or slug in INSTRUMENTS:
            continue
        INSTRUMENTS[slug] = (name,)
        added.append(slug)
    register_broker_legs(added)
    return tuple(added)


INSTRUMENTS: dict[str, tuple[str, ...]] = {
    "gold": ("XAUUSD", "GOLD", "XAUUSD.spot"),
    "silver": ("XAGUSD", "SILVER"),
    "btc": ("BTCUSD", "BTCUSDT", "BITCOIN"),
    "eth": ("ETHUSD", "ETHUSDT", "ETHEREUM"),
    "sol": ("SOLUSD", "SOLUSDT", "SOLANA"),
    "eurusd": ("EURUSD",),
    "gbpusd": ("GBPUSD",),
    "usdjpy": ("USDJPY",),
    "audusd": ("AUDUSD",),
    "usdcad": ("USDCAD",),
    "usdchf": ("USDCHF",),
    "nzdusd": ("NZDUSD",),
    "usdcnh": ("USDCNH",),
    # The indices are where broker naming diverges most. The compact forms
    # are the CFD convention; the spaced ones are Deriv's, and were found by
    # scanning its 798 symbols after the compact names matched nothing at all.
    # Names are matched upper-cased, so they are written that way.
    "us100": ("US100", "NAS100", "USTEC", "NDX100", "USATECH", "US TECH 100"),
    "spx500": ("US500", "SPX500", "SP500", "USA500", "US SP 500"),
    "ger40": ("GER40", "DE40", "DE30", "DAX40", "GERMANY40", "GERMANY 40"),
    "uk100": ("UK100", "FTSE100", "UKX", "UK 100"),
    "us30": ("US30", "DJ30", "DOW30", "WALL STREET 30", "WALLSTREET30"),
    "us2000": ("US2000", "RUSSELL2000", "RUT", "US SMALL CAP 2000"),
    "jp225": ("JP225", "JPN225", "NIKKEI225", "JAPAN 225"),
    "fra40": ("FRA40", "FR40", "CAC40", "FRANCE 40"),
    "eu50": ("EU50", "EUSTX50", "STOXX50", "EUROPE 50"),
    "aus200": ("AUS200", "AU200", "ASX200", "AUSTRALIA 200"),
    "hk50": ("HK50", "HK33", "HSI", "HONG KONG 50"),
    "wti": ("WTI", "USOIL", "CRUDE", "XTIUSD", "US OIL"),
    "brent": ("BRENT", "UKOIL", "XBRUSD", "UK BRENT OIL"),
    # The crosses. No dollar leg - see `exposure.LEGS`.
    "eurgbp": ("EURGBP",),
    "eurjpy": ("EURJPY",),
    "gbpjpy": ("GBPJPY",),
    "eurchf": ("EURCHF",),
    "audjpy": ("AUDJPY",),
    "chfjpy": ("CHFJPY",),
    "euraud": ("EURAUD",),
}

#: Account-type suffixes, tried against every name above. Empty string first,
#: so a broker with plain symbols never pays for the others, then roughly in
#: order of how often they turn up: Pepperstone razor accounts use `.r`,
#: Eightcap `.raw`, Exness `m`/`c`/`z` for mini, cent and zero, Vantage `+`,
#: spread-betting books `_SB`, and a good number of white labels use `.s` for
#: "standard" or `.i`/`.ecn` for the institutional book.
#:
#: **This list is a fallback, not the mechanism.** It cannot be complete -
#: brokers invent suffixes and nobody publishes the set - so a backend that can
#: enumerate its symbols is asked to instead, and the scan finds whatever this
#: list would have missed. See `Broker.catalogue` and `symbols.resolve`. The
#: list is what remains for backends that can only be asked about one symbol at
#: a time, which is the HTTP bridge as it stands.
SUFFIXES: tuple[str, ...] = (
    "",
    ".raw",
    ".r",
    ".s",
    "m",
    ".pro",
    ".ecn",
    ".i",
    ".a",
    ".c",
    ".z",
    ".std",
    ".stp",
    ".prime",
    ".p",
    ".e",
    "+",
    "#",
    "_SB",
    "_i",
    ".mini",
    ".micro",
    ".cent",
)

#: What is traded unless something else is named. The two the desk asked for.
DEFAULT_SYMBOLS: tuple[str, ...] = ("gold", "btc")

#: Available to name, not traded by default. Kept as its own constant so
#: `trading symbols` can report what could be turned on rather than leaving it
#: to be discovered by reading this file.
OPTIONAL_SYMBOLS: tuple[str, ...] = tuple(k for k in INSTRUMENTS if k not in DEFAULT_SYMBOLS)

#: Backends, in the order `auto` tried them - **vocabulary now, not a
#: selector.** `broker.choose` retired with `venues/` on 2026-11-01 and
#: nothing reads `TRADING_BACKEND` on the Nautilus path: the execution client
#: is the MT5 adapter, registered by `node/live.py`. Kept because a backend
#: name is still written into the journal beside a trade, and renaming one
#: would break reading back a record that used it.
#:
#: `PAPER` in particular no longer selects anything. **It is not the arming
#: switch and never was** - that is `TRADING_LIVE`, enforced by putting
#: Nautilus's `RiskEngine` in `HALTED`; see `node/live._arm`. A deploy that
#: sets `TRADING_BACKEND=paper` and expects not to trade is armed if
#: `TRADING_LIVE=1`, which is why the gate reads one variable and not two.
PAPER = "paper"
NATIVE = "mt5"
RPYC = "mt5-rpyc"
HTTP = "mt5-http"
#: In the order `auto` prefers them: in-process, then the module proxy, then
#: the HTTP wrapper, then no terminal at all. See `broker.choose`.
BACKENDS: tuple[str, ...] = (NATIVE, RPYC, HTTP, PAPER)

#: The `actor` every trade record is journalled under - **not** the strategy's
#: own id, which goes in the context as `strategy`.
#:
#: `report.trades`, `report.declines` and `journal.ledger.outcomes` each filter
#: on `actor = 'trading'` exactly, so a writer that signs its own name is a
#: writer no reader can see. The retired `strategies/service.py` wrote this
#: name; keeping it means the record spans the 2026-10-31 cutover rather than
#: starting a second one beside the first.
#:
#: Here rather than beside either writer because `desk.py` and `exits.py` both
#: write under it and neither imports the other.
WRITER = "trading"

#: Every timeframe `structures` forms levels on. Imported rather than copied:
#: a second list would go stale the first time a timeframe was added, and the
#: symptom would be calls silently ignored.
#: The timeframes a confluence was computed across.
#:
#: **Inlined when `structures/` was retired on 2026-10-31.** It was
#: `confluence.TIMEFRAMES`, and the engine that gave it meaning is in
#: `research/retire/structures/`. Kept because the names are still how a
#: strategy's intervals are spelled, and `topology-restates-volatility` is why
#: the engine went: levels, ranges and shapes were all null once the strata
#: sweep was kept.
TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")

DEFAULT_TRADING_DIR = ".data/trading"
DEFAULT_API_PATH = "/api/v1"

#: Stop overshoot that applies with no configuration at all - see the
#: `Settings.stop_overshoot` note for the measurement and for why 2.0 is a floor
#: rather than the answer. Boom spikes up, so its gapped stop is a sell's; Crash
#: spikes down, so it is a buy's.
DEFAULT_STOP_OVERSHOOT: tuple[tuple[str, float], ...] = (
    *(
        (f"{family}_{size}_index.{side}", 2.0)
        for family, side in (("boom", "sell"), ("crash", "buy"))
        for size in (300, 500, 1000)
    ),
    #: **Unsided, where Boom and Crash are sided, and that is the mechanism.**
    #: A Boom index spikes only up, so only a sell's stop can be leapfrogged;
    #: a Crash only down. A Jump index jumps **both ways**, so neither side's
    #: stop is the safe one and a side-keyed entry would protect half the
    #: trades and quietly leave the rest at full size.
    #:
    #: 1.25 is **borrowed, not measured** - Boom 500's -1.25R median stop
    #: delivery from `instruments.md`, taken from the nearest measured member
    #: of the same mechanism because `jump 75 index` has no fills yet. It sits
    #: well below the 2.0 the boom family carries, which is the conservative
    #: direction for a guess: `scaling.by_slippage` turns it into a size of
    #: 1/1.25, and sizing is reduction-only, so being wrong can only have made
    #: the position smaller than it needed to be.
    #:
    #: **It belongs here rather than in `TRADING_STOP_OVERSHOOT`** because the
    #: comment below says measured instrument facts live in the code, and
    #: because `settings` resolves that variable as
    #: `_overshoot(...) or DEFAULT_STOP_OVERSHOOT`: a deployment setting one
    #: feed in the environment would **replace** this whole table and silently
    #: drop the six boom and crash entries.
    ("jump_75_index", 1.25),
)

#: The synthetics carried by default. A list rather than the whole catalogue
#: for the reason `register_broker_instruments` gives, and here rather than in
#: the environment so a deployment that says nothing still gets the instruments
#: this repository has measured.
register_broker_instruments(SYNTHETICS)


def _overshoot(raw: str) -> tuple[tuple[str, float], ...]:
    """`feed=multiple` pairs, optionally keyed by side: `boom_500_index.sell=12`.

    See `trading-config.md` in research/docs.
    """
    if raw.strip().lower() in ("none", "off"):
        return (("", 0.0),)
    out: list[tuple[str, float]] = []
    for part in raw.split(","):
        name, _, value = part.partition("=")
        try:
            out.append((name.strip().lower(), float(value)))
        except ValueError:
            continue
    return tuple(out)


def _booked(asked: tuple[str, ...]) -> tuple[str, ...]:
    """`asked`, narrowed to the rules the books named in `TRADING_BOOKS` run.

    **So that what reports and what trades name the same rules.** `judge` is
    handed this list and checks a magic-number slot and a heard producer for
    every name in it. A book narrows the desks `node/desks.py` builds, so
    without the same narrowing here a book would make the desk report a
    missing producer for a rule it had deliberately dropped - the reporting
    half of the failure this repository keeps paying for, where the thing that
    measured and the thing that traded were not the same thing.

    The narrowing is resolved by `facts.books.running` rather than re-derived,
    because two derivations of one environment list is itself that bug: a
    `TRADING_SYMBOLS` split two ways disagreed on exactly the names with a
    space in them.

    Unlike `desks.rules` this does not raise on an empty result. That refusal
    belongs in one place, and a node whose rule list and book share nothing
    cannot start, so `Diagnostics` never sees the empty case.
    """
    allowed = books.running("rules")
    if allowed is None:
        return asked
    return tuple(name for name in asked if name in allowed)


def _names(raw: str) -> tuple[str, ...]:
    """A comma list from a raw **value**, lower-cased.

    Deliberately not `shared.env.names`, which takes a variable *name* and
    does not lower-case. Symbols and strategy names are matched case-blind
    here and the shared reader is used where the caller has the variable
    rather than its value.
    """
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


#: The bet sizes the z-score e-process mixes over (`Settings.zma_earned`).
ZMA_BETS: tuple[float, ...] = (0.02, 0.05, 0.1, 0.2, 0.4)


#: The fast bands' gentle size brake - see `Settings.interval_weight` for why these numbers.
#: Shared by the dataclass and `from_env`, which disagreed until 2026-09-30. To switch it off, set
#: `TRADING_INTERVAL_WEIGHT=1m=1,3m=1,5m=1,15m=1`.
INTERVAL_WEIGHT: tuple[tuple[str, float], ...] = (
    ("1m", 0.8),
    ("3m", 0.8),
    ("5m", 0.8),
    ("15m", 0.95),
)


def _ny_span(raw: str) -> tuple[int, int] | tuple[()]:
    """`"16-19"` -> (16, 19); empty or malformed -> () (off)."""
    try:
        start, end = (int(v) for v in raw.replace(" ", "").split("-"))
    except ValueError:
        return ()
    return (start, end) if 0 <= start < end <= 24 else ()


@dataclass(slots=True)
class Settings:
    """Everything tunable, resolved once and threaded through the service."""

    # ------------------------------------------------------------- the venue
    #: "auto", or one of BACKENDS. Auto is resolved in `broker.choose`.
    backend: str = "auto"
    #: The HTTP bridge, for hosts where the MetaTrader5 package cannot run.
    url: str = ""
    api_key: str = ""
    api_path: str = DEFAULT_API_PATH
    timeout: float = 15.0
    retries: int = 3

    #: An RPyC server exposing the MetaTrader5 module from inside a Wine
    #: prefix - the `mt5linux` arrangement. Faster than the bridge and with the
    #: whole API surface rather than the wrapped subset.
    #:
    #: An RPyC server with `allow_all_attrs` runs whatever it is asked to, so
    #: this must never point at one listening on a public interface. Localhost,
    #: a private network, or an SSH tunnel.
    rpyc_host: str = ""
    rpyc_port: int = 18812

    #: Native terminal credentials. Blank means "whatever terminal is already
    #: logged in", which is the normal case on a desktop.
    login: int = 0
    password: str = ""
    server: str = ""
    terminal: str = ""
    #: Equity to size from when the venue cannot be asked. Required by the
    #: bridge backend, which exposes no account endpoint - see `mt5_http`. A
    #: wrong number here sizes every trade wrongly, so it is never guessed
    #: from a default that looks plausible; the fallback is logged when used.
    account_equity: float = 0.0

    # ------------------------------------------------------------ the switch
    #: The only setting that sends a real order. See the module docstring.
    live: bool = False
    magic: int = DEFAULT_MAGIC
    deviation: int = 20
    filling: str = "IOC"

    # ------------------------------------------------------- what to scalp
    #: Strategies to run, by registered name. Several may run together; the
    #: per-instrument position limit is what stops two of them doubling a
    #: position rather than any coordination between them.
    #:
    #: **Matches what the live path already defaults to.** `desks.rules()`
    #: reads `TRADING_STRATEGIES` and falls back to `("zones",)`; this setting
    #: feeds the diagnostics judge, so a different default here would have the
    #: health check scoring a rule the node never ran.
    #:
    #: It read `("statespace-surprise",)` until 2026-12-12. That name is in no
    #: registry - `_leaves.RULES` holds eight and none of them is it - so the
    #: judge was scoring a rule that cannot be built. The comment justifying it
    #: cited `statespace-signals.md` for "+0.1436R +/- 0.0485 over 905 trades,
    #: t 2.96". That figure is not in that document. It is the `hold` baseline
    #: row of `exit-urgency.md`, gross of costs and pooled across fifteen feeds
    #: including synthetics, in a table whose `random matched` control scored
    #: +0.1462 - above the row being quoted. There was no edge to cite.
    strategies: tuple[str, ...] = ("zones",)
    #: The named risk plan. Individual limits set in the environment win over
    #: it - see `plans`.
    risk_plan: str = "standard"
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS
    #: Timeframes the service will *accept*. Every one a level forms on, by
    #: default - the restriction belongs to the strategy, not to the module.
    #: Measured; see `research/docs/settings.md`.
    intervals: tuple[str, ...] = TIMEFRAMES

    # ------------------------------------------------------------ the gates
    #: Fraction of equity risked per trade. 0.25% is a scalping number: the
    #: strategy's edge per trade is small and its trade count is large, so the
    #: per-trade risk that survives a losing streak is well under the 1-2% a
    #: swing book would use.
    risk_fraction: float = 0.0025
    #: Never risk more than this, whatever the equity says. A safety rail for
    #: the case where the account query returns something absurd.
    max_risk_money: float = 0.0
    #: The most a **minimum lot** may risk when the budget cannot cover it, in
    #: account currency. 0 refuses instead, which is the behaviour every caller
    #: had before this existed and the reason the default is 0: the alternative
    #: - taking the minimum lot whenever the budget falls short - has no bound.
    #: Measured 2026-11-19: a $5,999 account at 0.25% has a $15.00 budget, and
    #: japan 225, volatility 75 and us tech 100 refused 55 of 55 signals in one
    #: cycle because one minimum lot over their stops costs more than that.
    min_lot_ceiling: float = 0.0
    #: Open positions across everything, and per instrument. One per instrument
    #: is not conservatism - the same level firing three times is one idea, and
    #: stacking it turns a single wrong read into three losses.
    max_positions: int = 4
    max_per_symbol: int = 1
    #: Stop for the day after losing this fraction of the day's opening equity.
    daily_loss_fraction: float = 0.03
    #: Minimum reward-to-risk from the *quoted* entry, spread included.
    #: Measured; see `research/docs/settings.md`.
    min_reward_to_risk: float = 0.0
    #: A scalp whose spread eats this much of its own target is not a trade.
    max_spread_fraction: float = 0.25
    #: And the same question against the **risk**, which is the denominator the
    #: damage was measured in.
    #: Measured; see `research/docs/settings.md`.
    max_spread_risk_fraction: float = costs.MAX_SPREAD_RISK_FRACTION
    #: The signal's own confidence, and its separation from the base rate.
    #: `structures` already gates on `actionable`, but that threshold exists to
    #: decide whether to *tell someone*. Deciding whether to put money on it is
    #: a different question and gets its own number.
    min_probability: float = 0.58
    #: How often the level must hold in the claimed direction, unconditionally.
    #: Measured; see `research/docs/settings.md`.
    min_base_rate: float = 0.0
    #: Where to sit in each direction's *own* distribution of claimed
    #: probability, in [0, 1]. Zero uses `min_probability` alone.
    #: Measured; see `research/docs/settings.md`.
    probability_percentile: float = 0.0
    #: Ask every strategy about every signal, and record what each would have
    #: done. One of them still trades.
    #:
    #: The running order decides who trades and also who is ever *asked*, so
    #: the strategies never see the same signals and their records are not
    #: comparable - one scored +1.01R over two trades and another -0.75R over
    #: ten, on two different streams. Trading them in parallel would fix the
    #: comparison and multiply the risk, since two strategies on one signal is
    #: one idea found twice. Evaluating in parallel fixes it for free.
    evaluate_all: bool = False
    #: Let **every** strategy that wants a signal take it, rather than the
    #: first one in the running order.
    #: Measured; see `research/docs/settings.md`.
    parallel: bool = False
    #: How many strategies must want the same side before the trade is rebuilt
    #: from what they collectively asked for. Zero or one disables it.
    #: Measured; see `research/docs/settings.md`.
    consensus_min: int = 2
    #: Where `thesis-only` puts its stop, in volatility units.
    #: Measured; see `research/docs/settings.md`.
    thesis_stop_vol: float = 4.0

    #: The floor on |edge|, and it has to sit **above** `reactions.MIN_EDGE`
    #: or it is configuration that can never fire - every signal reaching the
    #: bus has already cleared that gate. The first version of this module set
    #: it to 0.08, which is below the 0.10 upstream and therefore did nothing.
    #: Measured; see `research/docs/settings.md`.
    min_edge: float = 0.15
    #: Seconds before the same instrument may be traded again after a loss.
    #: A level that just took money is the level most likely to take it again.
    loss_cooldown: float = 900.0
    #: Seconds a scalp may stay open before it is closed regardless. A scalp
    #: that has been open an hour has become a swing trade nobody planned.
    #: A strategy may ask for longer - see `Strategy.hold_seconds` - because
    #: this default is a property of the trade being taken, not of the module.
    #: The longest a **scalp** may be held, in seconds.
    #: Measured; see `research/docs/settings.md`.
    max_hold: float = 1_800.0

    #: The longest a **swing** may be held, in seconds. Six hours.
    #: Measured; see `research/docs/settings.md`.
    max_hold_swing: float = 21_600.0

    #: The longest a **position** may be held, in seconds. Four days.
    #:
    #: A third ceiling, because two did not cover the thesis `cycle-turn`
    #: trades. Its entry is 15m to 1h and its context is 4h and 1d, so the move
    #: it is betting on takes days rather than hours - and capped by the swing
    #: ceiling it would have been closed by the clock at six hours, which
    #: `research/spending.md` already measured as how `snap` loses: ended by
    #: the timer rather than by being right or wrong, which teaches the journal
    #: nothing.
    #:
    #: Four days rather than three so a Friday entry can survive a weekend gap
    #: on instruments that have one; the strategy asks for 72 hours and this is
    #: the ceiling over it.
    max_hold_position: float = 4 * 24 * 3_600.0

    min_hold: float = 0.0

    #: How much of its size a position keeps for each open position sharing a
    #: currency leg the same way round. Zero is off, 0.5 halves the second on a
    #: leg and quarters the third.
    #: Measured; see `research/docs/settings.md`.
    crowding_share: float = 0.0

    #: The instrument volatility this book is sized for, in basis points. Zero
    #: is off. Above it a trade is scaled by the ratio, so twice the volatility
    #: is half the size.
    #:
    #: **Only ever reduces.** A quiet instrument does not get a larger
    #: position: the stop already widens with volatility so the money at risk
    #: is constant either way, and what this adds is a cap on how much of the
    #: portfolio one violent instrument can represent. Sizing *up* into calm is
    #: how a book discovers that the calm was the beginning of something.
    volatility_target_bps: float = 0.0
    #: Give every accepted intent a target at this multiple of its own risk,
    #: where its rule shipped none. `TRADING_TARGET_R`, off at 0.
    #:
    #: **Three live rules ship no target on purpose and say why.**
    #: `structure.py`, `zones.py` and `origins.py` all set `target=0.0` with
    #: the same comment - "a target invented here would be a different rule
    #: with better arithmetic" - and `smc_bos_c_L50|M15|N20|time` names its
    #: exit in the rule: the `time` is a 16-bar clock, not a price.
    #:
    #: So this is a **policy floor and not a correction**: every one of those
    #: rules was measured on a stop-or-clock exit, and a target changes the
    #: exit and therefore the expectancy. `a-martingale-cannot-pay` is this
    #: desk's record of a target making a losing geometry read positive through
    #: better arithmetic rather than better selection. Off by default so the
    #: measured baseline is still reachable, and expressed in **R against the
    #: rule's own stop** rather than as a price, so it scales with whatever
    #: risk each rule chose instead of imposing a distance on all of them.
    #:
    #: Every floored intent carries `target_floored` in its features, so a
    #: later study can split on it rather than pooling two different exits.
    target_r: float = 0.0
    #: How much of its size a trade keeps for each **other rule** already
    #: making the same bet. `TRADING_AGREEMENT_SHARE`, off at 0.
    #:
    #: Different from `crowding_share`, which prices how many *positions* sit
    #: on a shared currency leg. This prices how many *rules* point the same
    #: way: a book of five rules that all agree is closer to one rule's risk
    #: than to five. `ideas.md` logs it as E6, "collapse look-alike strategies
    #: before counting trials", and `agenda.md` item 13 asks it as "when do
    #: independent strategies become dangerously synchronised";
    #: `node/selection.effective_trials` already deflates a Sharpe by exactly
    #: this quantity and had never reached a sizing decision.
    #:
    #: Geometric like `crowding_share`: at 0.9 three agreeing rules leave the
    #: next trade at 0.729, and a hedge keeps 1.0.
    agreement_share: float = 0.0
    #: Floor every stop at the one-bar volatility-forecast band.
    #: `TRADING_FORECAST_BAND`, off.
    #:
    #: The forecast is a decaying average of **true range**, which `profile.py`
    #: records beating `vol_bps`, `garch_bps`, `ensemble_bps`, `forecast_bps`
    #: and `range_bps` in every cell over 11,797 recorded calls - and beating
    #: GARCH at one bar ahead on GARCH's own quantity. The band is
    #: `quantiles.student_stop`, which held on 64 of 64 out of sample at dof
    #: 3 to 5.
    #:
    #: **A floor, never a replacement.** A rule's stop distance is part of what
    #: was measured about that rule, so this only widens a stop the forecast
    #: says is too tight and leaves a wider one alone. On a steady 20-pip 15m
    #: bar the band is 30 pips against a rule's own 60, so it binds on a stop
    #: under about 1.5 units and not otherwise.
    #:
    #: `target_r` then measures R against the **floored** stop, so switching
    #: this on moves the target with the stop rather than leaving the two on
    #: different bases.
    forecast_band: bool = False
    #: Trade only the instruments the volatility screen currently admits.
    #: `TRADING_VOLATILE_ONLY`, off.
    #:
    #: **On, a desk with no ranking refuses rather than admits.** A scalp whose
    #: premise is "only the volatile ones" has no fallback instrument set, so
    #: admitting everything until `VolatileScreen` warms would trade the quiet
    #: book under a rule written for the loud one. Off is a true no-op, because
    #: a gate that silently admits everything reads the same as one that works.
    volatile_only: bool = False
    #: Which rules the volatility screen gates. `TRADING_VOLATILE_RULES`,
    #: empty.
    #:
    #: **Empty means every rule, and that is rarely what is wanted.** The
    #: screen exists for scalping - "only the volatile ones" - and a rule whose
    #: hold is 96 bars is not scalping: `structure.HOLD_MINUTES // 15` is a
    #: **24-hour** hold against `volimpulse.HOLD_BARS`' 16. Gating the long
    #: rule restricts it to a universe its own numbers were never measured on,
    #: which is what `reproduce-the-baseline-before-an-increment` is a warning
    #: about.
    #:
    #: Named rather than derived from the hold, because a hold threshold is a
    #: constant nobody measured and this is a deployment's own statement about
    #: which of its rules are scalps.
    volatile_rules: tuple[str, ...] = ()
    #: Widen the stop band by the measured release multiple when a scheduled
    #: print is within reach. `TRADING_RELEASE_BAND`, off.
    #:
    #: **The calendar is one of two things measured forecastable here**, and
    #: the only one needing no model of the future - release times are
    #: published days ahead. `news-volatility.md`: realised volatility runs
    #: **0.789x** in the two hours before a print, **2.424x** on the print's
    #: own bar, 1.762x at +30m, and **0.920x** four hours later, *below*
    #: normal. Every interval excludes 1.0 and both halves of the sample agree
    #: in sign at every horizon.
    #:
    #: **It drives Q and never R.** `break-features.md` measured that the
    #: calendar moves volatility and does **not** move the probability a level
    #: breaks, and `seasonality-belongs-on-q` is the standing rule.
    #:
    #: Needs `TRADING_FORECAST_BAND`, since it scales that band rather than
    #: setting a stop of its own. A multiple below 1.0 cannot tighten anything:
    #: the band is a floor, so the quiet windows simply stop it binding.
    release_band: bool = False
    #: **Aggressive sizing.** The most the measured scalers may size *up* to,
    #: as a multiple of `risk_fraction`. `TRADING_SIZE_CEILING`, 1.0 - which is
    #: reduction-only and is exactly what every deployment ran before this
    #: existed, so off is a true no-op.
    #:
    #: Only `by_volatility` is written to return above 1.0, and the reason is
    #: that it is the only lever whose upper half is the *same measurement* as
    #: its lower one: `target / vol` is one formula, and clamping it at 1.0
    #: keeps the cut when an instrument is loud and discards the increase when
    #: it is quiet. `q-multipliers-need-mean-one` is the standing note - a
    #: multiplier whose mean is not one changes the average too - so a desk
    #: that halves at twice the target and never doubles at half of it runs a
    #: lower average risk than `TRADING_RISK_FRACTION` claims, by an amount no
    #: setting records.
    #:
    #: Every other scaler's upper half would be a new claim nothing measured:
    #: more edge earns more size, and above the high-water mark earns more
    #: size - the second of which is a martingale.
    #:
    #: **It does not loosen the money cap.** `TRADING_MAX_RISK_MONEY` still
    #: binds after this in `sizing.lots`, so a ceiling can raise the fraction
    #: and cannot raise the per-trade loss past the stated ceiling in cash.
    #:
    #: Needs `SIZING_MULTIPLIERS` to include `volatility` and
    #: `TRADING_VOLATILITY_TARGET_BPS` to be set; with neither it is inert,
    #: because there is no reading to size up on.
    size_ceiling: float = 1.0

    #: The net edge, in volatility units, that earns full size. Zero is off.
    #: Measured; see `research/docs/settings.md`.
    regime_band: float = 0.0
    #: The most `by_regime` may reduce by. A scaler that can reach zero is a
    #: gate wearing a multiplier's clothes, and seven points of held rate does
    #: not justify a veto.
    regime_floor: float = 0.5

    #: **The risk switch.** Size is cut to `spike_floor` when this instrument's
    #: 14-bar true-range average sits at or above this percentile of its own last
    #: 1,500 bars (`tr_percentile`). Zero is off, and **off is the measured
    #: setting.** The top fifth does carry 2.2-2.5x the chance of a bar beyond 4x
    #: the trailing mean |return|, and on *fixed-size* positions halving there cut
    #: the 1% tail 10-14% (`research/docs/crash-timing.md`). But this desk's stops
    #: are set in multiples of `ewma_tr_bps`, so a position opened into high
    #: volatility is already small. Measured in that R, halving on the switch
    #: beats halving a random fifth of positions in 1 of 18 cells unstopped and 0
    #: of 18 with a stop, and a uniform cut in risk per trade beats it everywhere.
    #: At 3m it is also mostly the session clock: the hour explains 17-40% of when
    #: it fires. See `research/docs/session-switch.md`.
    spike_above: float = 0.0
    #: What the switch sizes to. Half is what was measured.
    spike_floor: float = 0.5

    edge_full_at: float = 0.0

    #: What a stop actually costs on an instrument, in R, as `feed=multiple`
    #: pairs. Anything unlisted is 1.0 and unscaled.
    #: Measured; see `research/docs/settings.md`.
    stop_overshoot: tuple[tuple[str, float], ...] = DEFAULT_STOP_OVERSHOOT

    #: Risk multiplier per entry timeframe, as `interval=weight` pairs.
    #: Anything unlisted sizes at full. See `scaling.by_interval` for the
    #: measured table this comes from - sub-15m is -821.75 over 129 closes
    #: against +35.03 over 21 at 15m and above.
    #:
    #: **A default was added 2026-09-22, and the reason is a widening.** Every
    #: strategy's `entries` now reaches down to 1m, because the break-rate
    #: figure that justified a 15m floor turned out to be a selection effect -
    #: 57.9% was measured on resolutions lasting five minutes or more, and
    #: unconditionally it is 13.4% (research/break-trade.md).
    #:
    #: **That correction does not touch the live loss.** The per-close record
    #: below is realised money, not a backtest, and it stands:
    #:
    #: | interval | closes | per close | t |
    #: | --- | ---: | ---: | ---: |
    #: | 1m | 47 | -7.75 | **-2.29** |
    #: | 3m | 34 | -4.80 | -1.53 |
    #: | 5m | 48 | -6.13 | **-2.55** |
    #: | 15m | 15 | -2.46 | -0.49 |
    #: | 30m | 2 | +3.71 | |
    #: | 1h | 3 | +18.67 | +1.83 |
    #:
    #: So the fast band is entered at reduced size rather than refused.
    #:
    #: **These are a brake, not an estimate.** No fitted weight is honest on 47
    #: closes, and the three fast bands' t-statistics do not separate them
    #: enough to justify three different numbers - so they get one.
    #:
    #: **Why the brake is gentle, which is the part worth reading.** The first
    #: version of this used 0.4 on the fast bands, and it did not make those
    #: trades smaller: it made 5 of the suite's sizing cases **refuse
    #: outright**, because 0.4 of the risk budget no longer covers the broker's
    #: minimum 0.01 lot - "10.00 does not cover the minimum 0.01 lot, which
    #: risks 13.70". A weight that refuses is not a smaller position, it is a
    #: different policy, and it is a **biased** one: the refusals land on
    #: exactly the marginal trades, so the sample left behind is skewed toward
    #: the large-risk setups and the re-measurement this brake exists to
    #: protect is corrupted at the source.
    #:
    #: So the weight is the gentlest one that is still a real reduction and
    #: still clears the lot floor. The figure to re-read it against is the same
    #: per-close record, once the widened band has produced a comparable sample
    #: of its own - which is the only thing that can settle the multiplier.
    interval_weight: tuple[tuple[str, float], ...] = field(default_factory=lambda: INTERVAL_WEIGHT)

    #: Drawdown from the equity peak at which size reaches its floor. Zero is
    #: off.
    #:
    #: `daily_loss_limit` is a cliff - full size until it fires, then nothing.
    #: This is the ramp to it. Square-root rather than linear so the first
    #: losses barely register: a book that tapers hard on a 2% dip cannot
    #: recover, because it is trading a quarter size exactly when the edge it
    #: was sized for is still there.
    drawdown_halt_at: float = 0.0

    #: R in front at which the hold stops applying. Zero keeps the old rule:
    #: the clock closes everything, whatever it is doing.
    #: Measured; see `research/docs/settings.md`.
    hold_extends_at: float = 0.0
    #: Total age cap, as a multiple of the strategy's own hold. Extending has
    #: to end somewhere: a position held indefinitely accrues swap, crosses
    #: sessions it was never measured in, and eventually sits over a weekend.
    max_hold_multiple: float = 4.0

    # ------------------------------------------------- standing aside
    #: **Seconds** either side of a high-impact release to stop entering, like
    #: every other duration here. The first version of this said "minutes" and
    #: held seconds, which made the blackout two minutes wide instead of ten.
    #:
    #: Asymmetric, and wider *after* the print. Before it the only job is to
    #: not be holding when the number lands, which needs about as long as a
    #: scalp takes to reach its target. After it the spread is at its widest,
    #: the first move frequently reverses, and a stop is least likely to fill
    #: where it says - so the reason to stay out outlasts the release itself.
    news_before: float = 600.0
    news_after: float = 900.0
    #: Basis points our broker may sit from the venue median before its quote
    #: is treated as unusable, and the multiple of the group's spread it may
    #: charge. Both fail open when fewer than three venues have reported.
    max_dislocation_bps: float = 8.0
    max_spread_ratio: float = 2.5
    #: Seconds to stop entering an instrument after a drift signal. Every level
    #: on it learned its behaviour in the regime that just ended.
    drift_pause: float = 900.0

    # ----------------------------------------------------- net exposure
    #: Money at risk on any one currency, as a fraction of equity, counting
    #: both legs of every open position. `max_positions` counts tickets; this
    #: counts the trade they add up to. Zero switches it off.
    #:
    #: 2x the per-trade risk, so three same-direction dollar trades are refused
    #: at the third - which is the case the limit exists for.
    max_currency_exposure: float = 0.005

    #: How far past the level a fill may land before the trade is refused.
    #: Measured; see `research/docs/settings.md`.
    max_chase_vol: float = 1.0

    #: How far toward the stop's price the entry is moved, as a fraction.
    #: Measured; see `research/docs/settings.md`.
    pullback_fraction: float = 0.0
    #: **Measured against touch lifetimes 2026-09-23 and it looks long.** A touch lives a median
    #: of 1.33 of its own bars over 310,434 resolutions, p90 7.00 - so a signal that waits the
    #: full ten is usually waiting on a touch that has already resolved. See the note on
    #: `age_break_risk`, which is the setting this now collides with.
    #:
    #: Bars of the **entry interval** a parked signal may wait. Replaces the
    #: fraction above wherever the interval is known: a fraction of the hold
    #: makes the wait a property of the strategy rather than of the market, so
    #: a 1m call and a 1h call would wait the same wall clock for retracements
    #: that happen on completely different clocks.
    pullback_bars: float = 10.0
    #: How much of the wick's own spread to add to its mean when choosing where
    #: to wait. Half of all wicks are deeper than the mean by definition, so
    #: waiting at the mean is waiting at a depth exceeded as often as not.
    pullback_sigmas: float = 0.5
    #: Wicks a level must have behind it before waiting for one is worth doing.
    #: Parking asks price to return somewhere it has been; a level with no such
    #: place offers nothing to wait for, and the signal expires unfilled - which
    #: is not a trade avoided but a trade the strategy wanted and did not get.
    pullback_min_wicks: float = 2.0
    #: The least a parked fill must improve on the one in hand, in volatility
    #: units, before the trade is put at risk of not happening. Parking trades
    #: a fill you have for one you may not get; when the offer is already near
    #: the level there is little to win and the whole spread of outcomes is
    #: downside.
    #: The deepest a parked entry may wait, in volatility units past the level.
    #:
    #: A bound in the level's own units rather than at the sweep edge. Clamping
    #: at the edge discarded exactly the fills worth waiting for - a pullback
    #: deeper than the zone *is* the sweep - and the edge was never a safe
    #: stopping point anyway: the stop sits beyond it, and the fill floor keeps
    #: the stop clear of wherever the entry lands.
    pullback_max_vol: float = 4.0
    pullback_min_gain: float = 0.25
    #: How often the level must have been swept before waiting for a sweep is
    #: worth doing. `sweep_rate` is the level's own record of being run through
    #: and recovering - the thing the wait is betting on. An unmeasured rate
    #: passes, because unknown is not the same as low.
    pullback_min_sweep_rate: float = 0.10

    #: How long a stopped trade is watched to see if its target arrived, as a
    #: multiple of the hold it would have had. Zero switches the watch off.
    #:
    #: The one question the account cannot answer on its own: a stop hit at
    #: full size looks identical whether the level failed or the stop sat
    #: inside the noise. Recorded, never traded.
    shadow_window: float = 1.0

    #: How much of the square-root-of-time scaling to apply to the stop floor.
    #: Measured; see `research/docs/settings.md`.
    stop_hold_scaling: float = 0.0
    #: Ceiling on that multiplier. Uncapped, a thirty-bar hold asks for a stop
    #: 5.5 times wider and a position 5.5 times smaller, and `reward_to_risk`
    #: then refuses nearly everything - which may be the honest answer but is
    #: not one to arrive at by accident.
    max_stop_scale: float = 3.0

    #: The least a stop may sit from the level, in volatility units.
    #: Measured; see `research/docs/settings.md`.
    min_stop_vol: float = 1.0

    # ------------------------------------------- standing in front of a sweep
    #: A level run this often, from this side, is refused by `sweep-aware`.
    #: `TRAP` is the recorded outcome: through and back.
    sweep_max_rate: float = 0.35
    #: Decisive interactions before that rate is believed at all. Below it the
    #: level has not said anything about itself yet.
    sweep_min_history: float = 6.0
    #: How far a stop may reach toward the liquidity resting beyond, as a share
    #: of the distance to it. At 1.0 the stop sits exactly on the pool; the
    #: default keeps it well short of one.
    sweep_max_exposure: float = 0.8

    # ------------------------------------------------ the z-score's directional veto
    #: Whether `cycle-scalp` may refuse a call the attention-weighted z-score is
    #: leaning against. On by default, which is safe because the gate asks each
    #: feed's own scored record before it acts: under `zma_min_calls` settled
    #: calls, or at or under `zma_min_accuracy`, it passes everything. So it
    #: stays silent where the reading is a coin (this desk's FX) or an
    #: anti-signal (Boom and Crash), and vetoes only on feeds that have earned
    #: it. `TRADING_ZMA_GATE=0` turns it off. It is the trading-side twin of
    #: `STRUCTURES_ZMA_ACTS` and deliberately a separate switch: `structures`
    #: recording a signal and `trading` obeying one are different decisions, and
    #: the package boundary here is that `trading` reads signals off the bus and
    #: never touches the level engine.
    zma_gate: bool = True
    #: Scored continuous calls a feed needs before the gate believes its record
    #: at all. `structures.zma.WARM` is 200 and this matches it: the agreement
    #: condition is strict enough that a series makes one call every forty-odd
    #: bars, so 200 is months on a slow timeframe and hours on a fast one.
    zma_min_calls: float = 200.0
    #: A floor on how far above a coin a record's hit rate has to be. It is not
    #: the bar on its own - see `zma_earned`.
    zma_min_accuracy: float = 0.52
    #: The number of feeds whose records are judged at once, and the chance of any
    #: false pass across all of them, for `zma_earned`'s evidence threshold
    #: (feeds / alpha = 2,000).
    zma_feeds: float = 100.0
    zma_alpha: float = 0.05

    # ------------------------------------------------ pricing the distance
    #: Decisive interactions a level needs before `fade-to-value` will treat it
    #: as an estimate of fair value rather than a place price once went.
    fade_min_touches: float = 4.0
    #: How far out to look for fair value. Beyond this the level is not what
    #: the current move is priced against.
    fade_max_distance_vol: float = 8.0
    #: How far from fair value a price has to be before the distance is a
    #: statement rather than the noise of the estimate itself. Fair value is a
    #: distribution and volatility is its width; inside one unit there is
    #: nothing to say.
    fade_min_distance_vol: float = 1.5
    #: Stop this far short of fair value, for the reason `approach-scalp` does:
    #: price is not drawn to a level, so the last stretch into the zone is the
    #: part that was measured and did not survive.
    fade_buffer_vol: float = 0.25

    # -------------------------------------------- managing an open trade
    #: R multiple at which the stop moves to break even. Zero is off, which is
    #: the default - see `manage` for why this is an experiment rather than a
    #: setting somebody should assume.
    break_even_at: float = 0.0
    #: Ticks past the entry the break-even stop sits, to cover the spread.
    break_even_ticks: int = 2
    #: Volatility units to trail behind the best price seen. Zero is off.
    trail_vol: float = 0.0
    #: How much of the level's own wick spread the trail must clear, on top of
    #: its mean. A trail inside the retracement this level routinely makes is
    #: taken by ordinary movement while the trade is still working, which is
    #: being stopped by noise in profit. `trail_vol` acts as the floor.
    trail_sigmas: float = 0.5
    #: How much further than the placed stop a stopped trade actually costs,
    #: as a fraction of the risk distance. Zero sizes as before.
    #: Measured; see `research/docs/settings.md`.
    stop_slippage: float = 0.0

    #: How much of normal size a trade takes when momentum is not confirming
    #: it. One is off - every trade takes full size regardless.
    #: Measured; see `research/docs/settings.md`.
    unconfirmed_size: float = 1.0

    #: Seconds without a quote before a feed is treated as a shut market
    #: rather than a refusing broker. Zero is off.
    #: Measured; see `research/docs/settings.md`.
    stale_quote_after: float = 300.0

    #: How many 15-minute bars to read per instrument when learning session
    #: hours at start-up. 1,400 covers about three weeks for an index, which is
    #: enough to see every weekday several times and let a holiday be outvoted.
    #: Zero disables the learning, and with it the closing gate.
    session_bars: int = 1400

    #: Pull the target this many volatility units short of where it was aimed.
    #: Measured; see `research/docs/settings.md`.
    target_buffer_vol: float = 0.0

    #: Rest the entry this many volatility units better than the quote.
    #: Measured; see `research/docs/settings.md`.
    entry_pending: bool = False

    #: Distinct from `pullback_fraction`, which waits for the **sweep edge** -
    #: a retracement that measured 189 signals of 813 reaching the wait and
    #: none of them parking, because by then the fill was already past it. This
    #: rests at a measured depth instead of at a computed edge.
    #: Measured; see `research/docs/settings.md`.
    entry_edge_vol: float = 0.0

    #: Extra terminals that copy every decision, as
    #: `name=url[|api_key]` entries. Empty means one terminal, as before.
    #:
    #: **Copy mode.** The strategy decides once and each account re-sizes the
    #: trade against its own equity - risk is replicated, lots never are. See
    #: `replicate.py`, and `docs/todo.md` 6i for why the other mode inverts
    #: several of these answers.
    followers: tuple[str, ...] = ()

    #: Broker-only instruments to carry, by their exact names.
    #:
    #: The **same** variable `prices` reads, deliberately. An instrument needs
    #: a price feed and a tradable entry and an exposure leg, and two lists
    #: would let a deployment have one without the others - a feed that quotes
    #: and cannot be traded, or an instrument that resolves and has no prices.
    broker_symbols: tuple[str, ...] = ()

    #: Which kind of trading to run: `scalp`, `swing`, `both` or `none`.
    #: Measured; see `research/docs/settings.md`.
    style: str = "both"

    #: Refuse a trade whose hold does not fit before its market closes, plus
    #: this much margin, in seconds.
    #: Measured; see `research/docs/settings.md`.
    session_margin: float = 60.0

    #: Flatten an open position this many seconds before its market shuts.
    #: `TRADING_WEEKEND_FLAT_S`, off at 0.
    #:
    #: **The weekend is the case worth paying for.** A Friday close is two days
    #: during which a position's stop cannot be touched, so the only thing
    #: bounding the gap is a price nobody can move. `sessions.py` was written
    #: for it - "a position opened at 20:52 on a Friday cannot be closed until
    #: Sunday night, and `max_hold_multiple` does not save it because the hold
    #: clock keeps running while the market does not" - and had no caller until
    #: `calendar.SessionCalendar` became its producer.
    #:
    #: It applies to **any** close the calendar knows about, not only Fridays,
    #: because the index book also has a daily 21:00-22:00 break and the same
    #: argument holds over an hour as over a weekend. 1,800 is thirty minutes.
    #:
    #: Off by default, and off is a no-op: an unknown schedule publishes `None`
    #: and `_closing_soon` answers `None`, so a desk with no producer does
    #: nothing rather than flattening on a failed fetch.
    weekend_flat: float = 0.0

    #: The largest expected push a call may claim, in volatility units. Beyond
    #: this the number is not a forecast, it is a fault.
    #: Measured; see `research/docs/settings.md`.
    max_push_vol: float = 25.0

    #: Defer the hold-clock close while the spread is this multiple of the
    #: trade's own risk distance or wider. Zero closes on the clock regardless.
    #: Measured; see `research/docs/settings.md`.
    hold_max_spread: float = 0.0

    #: Stop distance, in volatility units, for an entry that waited for the
    #: level. Zero keeps the ordinary stop. Only ever tightens, never widens.
    #:
    #: **The replay's best cell and this repository's own counter-argument are
    #: both right, and they reconcile here.** Scored over resolved touches, a
    #: 0.5v stop with a 1.5v target returns +1.785R against +0.630R for the
    #: 1.05v/2.53v pair production actually places. But `min_stop_vol` exists
    #: because a stop inside one volatility unit sits inside the width of the
    #: estimate it protects and is taken by ordinary movement - with two live
    #: trades cited for it.
    #:
    #: They measure from different places. **The replay measures from the
    #: level, and a market entry is not at the level.** A 0.5v stop from the
    #: level is a real stop; the same stop from a fill already 0.3v past it is
    #: 0.2v of room and dies to noise. So the tighter stop is worth exactly
    #: what the entry is worth.
    #:
    #: A parked entry is the case where the fill *is* at the level - that is
    #: what waiting for it buys - so the grid's number applies there and
    #: nowhere else. Applied to any other entry it would be the mistake
    #: `min_stop_vol` was written to prevent.
    #:
    #: **What it does, measured rather than argued** (gold at 4400, one unit
    #: $4.40, `snap`, entry parked below its support):
    #:
    #:     fill past the level    off      at 0.5v
    #:     0.0v                   1.11v    0.61v risk, R:R 1.26 -> 2.28
    #:     0.3v                   1.00v    0.50v risk, R:R 1.40 -> 2.80
    #:     0.6v                   1.00v    0.50v risk, R:R 1.40 -> 2.80
    #:     1.0v                   1.00v    refused, "through"
    #:
    #: Half the risk for the same target doubles the ratio and doubles the
    #: size for the same money at stake - 0.05 lots to 0.11.
    #:
    #: **The refusal at 1.0v is the cost and it is not a bug.** A long filling
    #: a full volatility unit below its support has a fill past the price the
    #: stop is anchored to; with the wide stop that trade is taken and with the
    #: tight one it is not. That is what a tight stop means. It matters because
    #: `entry_edge_vol` parked 1.5v better than the market against a median
    #: entry 0.91v from its level, so a typical rest filled ~0.6v past it -
    #: safe - while the quartile already close to its level filled past 1.0v
    #: and was refused: roughly a quarter of resting fills, declined rather
    #: than taken with a stop already behind price. At the 0.5v it was lowered
    #: to on 2026-09-01 that arithmetic reverses - a typical rest now fills
    #: ~0.4v *short* of the level rather than past it - so this refusal should
    #: become rare. Predicted, not measured; the parked sample is 13 trades.
    #:
    #: Bounded to holds under `Scalper.PARKED_STOP_HOLD` (300s) whatever this
    #: says, which is what keeps a short-hold grid's number off a swing.
    #:
    #: **Turned off in production on 2026-08-31, and the reason is worth
    #: keeping.** Gold is nearly half the account's loss, its median hold is 95
    #: seconds - so it qualifies for this - and 62% of its stopped trades
    #: reached target *after* being stopped, against 26% across the book. Its
    #: stops are already too tight, and this halves them again. The arithmetic
    #: above is correct and was measured on the pooled record; gold is the
    #: instrument it is wrong for. See research/stops.md.
    #: Refuse a level call whose chance of giving way is above this. Zero is
    #: off.
    #:
    #: `structures/breaking.py` publishes `break_probability` from the arrival
    #: speed and the depth of the touch - a different question from the
    #: direction every other gate reads, and demonstrably so: `up_rate`, which
    #: carries almost all of direction, predicts a break at AUC 0.4928.
    #:
    #: **0.42 is the measured top fifth.** Over 10,977 resolved touches at five
    #: to thirty minutes, the highest fifth by this estimate breaks 43.2% of
    #: the time against the lowest fifth's 16.9% - so the level's call is right
    #: 56.8% there against 83.1% at the other end.
    #:
    #: **Refusing, not inverting.** Flipping the trade in that fifth was
    #: measured and loses: the call is still right more often than not even
    #: where it is weakest, so an inversion turns 56.8% into 43.2%. That was
    #: worth testing and the answer was no.
    #:
    #: Off by default because a gate that refuses trades should be turned on
    #: deliberately, and because the numbers behind it were wrong once already
    #: - `trap` was grouped with `break`, which put the break rate at 55.6%
    #: instead of 32.3%. See research/force.md.
    max_break_risk: float = 0.0

    #: Bring `break_probability` up to date before `max_break_risk` reads it, on a signal that
    #: waited. **On by default, because a stale number in a live gate is the defect** - see
    #: `Trader._age_break_risk`.
    #:
    #: `structures/breaking.py` scores a touch when it *opens* and `Features` is never mutated, so
    #: a parked signal is gated on a probability about a moment that has passed. Measured over
    #: 312,420 resolutions, `P(break | the touch is still open at t)` runs 14.4% to 77.8% and
    #: crosses even money at four to seven bars of the level's own timeframe.
    #:
    #: **The effect is large and worth knowing before this is trusted.** `pullback_bars` is 10.0,
    #: and against a 0.35 ceiling a 20% reading at open is refused once the wait passes about
    #: **three** bars - so this will refuse most parked entries until the ceiling is re-tuned
    #: against the corrected input. That is the point rather than a side effect: the ceiling was
    #: chosen while the input was stale.
    #:
    #: It only bites where `max_break_risk` is already set, since nothing else gates on the
    #: number. Off restores the old behaviour exactly.
    #:
    #: **The two settings are now measurably inconsistent, and one of them has to move.**
    #: Measured over 310,434 resolved touches, a touch lives a median of **1.33** of its own bars,
    #: p75 3.33, p90 7.00, p99 12.80. Against that, the clock floor reads:
    #:
    #: | wait, in bars | clock floor | passes a 0.35 ceiling |
    #: | ---: | ---: | --- |
    #: | 0 | 0.120 | yes |
    #: | 2 | 0.279 | yes |
    #: | 3 | 0.385 | **no** |
    #: | 5 | 0.560 | no |
    #: | 10 | 0.787 | no |
    #:
    #: So 0.35 refuses a parked entry past about **three** bars - which is p75 of touch age, the
    #: slowest quarter. Keeping the whole 10-bar `pullback_bars` window passable would need a
    #: ceiling of **0.787**, at which point the gate is not gating.
    #:
    #: Two coherent choices, and the second is the better-founded one:
    #:
    #: * **raise the ceiling** to whatever wait is worth tolerating - 0.56 for five bars, 0.72 for
    #:   eight - accepting that a break-risk gate set above one half is mostly decoration;
    #: * **shorten `pullback_bars`** toward the age distribution. Three to five bars covers 75-85%
    #:   of touch lifetimes, and a signal parked for ten bars is waiting for a retracement on a
    #:   touch that has usually already resolved - which is a deeper problem than a stale
    #:   probability and is not fixed by adjusting either number.
    #:
    #: Left as it is deliberately: this is a trade-off between refusing slow entries and taking
    #: them on aged information, and the measurement narrows it rather than settling it. See
    #: research/docs/break-features.md.
    age_break_risk: bool = True

    #: Refuse an entry when a high-importance release lands inside the trade's
    #: **planned hold**, rather than only inside a window around the print.
    #:
    #: `news_before`/`news_after` already refuse entries from 10 minutes before a
    #: release to 15 after. They cannot see the gap this closes: a 15m signal
    #: meant to be held two hours can open 11 minutes ahead of a print - outside
    #: the blackout by a minute - and hold straight through it. Research found
    #: those held-through trades were the ones that did worse, consistently:
    #: **32 of 36 ensemble rows, by a median 0.19R.**
    #:
    #: **Off by default**, like every gate here. The reason is what that figure
    #: is and is not: 32 of 36 rows agreeing in *direction* is the strong part,
    #: and 0.19R is a **median across rows**, not a calibrated per-trade cost.
    #: So it refuses rather than shrinks - a multiplier derived from a median of
    #: medians would dress a summary statistic up as a calibration, and a gate
    #: you can switch off is the honest shape for evidence like this.
    #:
    #: The finding is in research/docs/directional-questions.md, where it is the
    #: **only** input in that study that changed outcomes at all.
    release_in_hold: bool = False

    #: How far ahead `release_in_hold` will look, in seconds. Four hours.
    #:
    #: The cap is what stops the gate being absurd on long holds: a daily swing
    #: with a 5-day ceiling would otherwise be refused for a print two days out,
    #: and at that range the release is not what decides the trade. Four hours is
    #: the window news-volatility.md measured the release effect over, so beyond
    #: it there is no measurement to act on.
    release_hold_cap_s: float = 14400.0

    parked_stop_vol: float = 0.0

    #: Refuse a trade when the market around this level is choppier than this.
    #: Zero is off. See `structures.trend`.
    #:
    #: Measured 2026-08-27: levels in the most trending decile break 1.4% of
    #: the time and return 1.149R, against 11.3% and 0.807R in the chop. A
    #: trend does *not* run levels over - it makes them hold harder and pay
    #: more, so this is a pullback-in-trend effect and the obvious reading of
    #: "trade the trend" has the sign backwards.
    min_efficiency: float = 0.0

    #: How far either side of 1 the trend context may move position size.
    #: Zero is off. 0.3 gives 0.7x in flat chop and 1.3x in a clean trend.
    #:
    #: Preferred to the floor above, and shipped alongside it so the two can be
    #: compared. The relationship is continuous and monotonic across the top
    #: deciles, so a threshold throws away the middle; and a gate that turns
    #: out to be wrong shows up as nothing happening, which is the failure this
    #: repository keeps finding late. Bounded because 0.34R between extreme
    #: deciles justifies leaning, not doubling.
    trend_sizing: float = 0.0

    #: Volatility units the move must have turned back **in the trade's
    #: favour**, after a pullback, before the entry is taken. Zero is off.
    #: Measured; see `research/docs/settings.md`.
    max_against_vol: float = 0.0

    #: The stricter half of the momentum filter. `max_against_vol` refuses an
    #: entry while a run is still going against it; this requires the turn to
    #: have actually started. One removes the worst entries, the other insists
    #: on the better ones.
    #: Measured; see `research/docs/settings.md`.
    require_turn_vol: float = 0.0

    #: Require a candlestick rejection at the level before entering. Off by
    #: default.
    #: Measured; see `research/docs/settings.md`.
    require_candle: bool = False
    #: Record the five confirmation gates `research/docs/confirm.md` left standing, on every
    #: matching level signal, without acting on any of them - see `trading/shadow.py`. On by
    #: default because it only writes journal observations.
    shadow_gates: bool = True
    #: How close to the level the bar must come, in volatility units, to count
    #: as having tested it.
    candle_tolerance_vol: float = 0.25

    #: Multiple of the broker's own `stops_level` a stop must clear.
    #: Measured; see `research/docs/settings.md`.
    stops_level_margin: float = 1.25
    #: R multiple at which part of the position comes off. Zero is off.
    #:
    #: The push distribution is wide - median 2.24v, p90 4.93v - and a single
    #: exit has to choose which half of it to serve. Taking part off at the
    #: modelled push and letting the rest run serves both: the common case is
    #: banked before it can be given back, and the tail is still owned. It is
    #: the honest version of `runner`, which bets the whole position on the
    #: tail and will pay for that in win rate.
    scale_out_at: float = 0.0
    #: How much of the position comes off there. Half by default.
    #:
    #: Bounded to (0, 1): at 1.0 this is a target, not a scale-out, and the
    #: remainder that makes the idea work would not exist.
    scale_out_fraction: float = 0.5
    #: Seconds after which a trade that has gone nowhere is closed flat. Zero
    #: is off.
    #: Measured; see `research/docs/settings.md`.
    #: Close the whole open book when its net floating profit hands back this
    #: share of the best it showed today. Zero is off.
    #:
    #: **The gap it fills.** `daily_loss_fraction` halts *opening* on realised
    #: loss and leaves open positions alone, so nothing acted on the floating
    #: total across them. With `parallel` on, seventeen strategies can hold the
    #: same direction on the same instrument, which the account experiences as one
    #: position seventeen times over.
    #:
    #: It buys a bounded tail, not an edge: with direction absent every exit rule
    #: has the same expectation before costs, and closing a book pays the spread
    #: on every leg. See `research/docs/exits.md`.
    basket_give_back: float = 0.0
    #: Close the whole book at this net loss, as a share of the day's opening
    #: equity. Zero is off. Independent of `daily_loss_fraction`, which counts
    #: realised loss and stops new trades rather than closing open ones.
    basket_stop_fraction: float = 0.0
    #: Close the whole book at this net profit, as a share of opening equity.
    #: Zero is off.
    basket_take_fraction: float = 0.0
    #: Spare a book whose positions are this far toward their targets, in the
    #: median, from the give-back rule. Zero spares nothing.
    #:
    #: Closing on a net dip is blunt when half the book is nearly home: the dip may
    #: be the last pullback before the targets, and a basket close pays the spread
    #: on every leg to avoid it. This is the "have they gotten to some good targets"
    #: half - progress measured as how far price has travelled from entry toward
    #: target, so 0.8 means the median position is four fifths of the way.
    #:
    #: It spares only the give-back. The stop is a loss limit and answers to
    #: nothing else.
    basket_spare_progress: float = 0.0
    #: Close the book when accumulated momentum against it reaches this many
    #: volatility units. Zero is off.
    #:
    #: The give-back rule is backward-looking - it waits for profit to be handed
    #: back before acting. `structures.cusum` measures net directional progress
    #: without a window, so momentum running against the book is the same reversal
    #: seen earlier. Averaged across the open positions and signed against the
    #: direction they hold, so a hedged book reads near zero rather than alarming.
    basket_momentum: float = 0.0
    #: Close both legs of an offsetting pair on one instrument once the younger
    #: leg is this many seconds old. Zero is off.
    #:
    #: **A different gap from the basket's.** Under `OmsType.HEDGING` a long and
    #: a short on one instrument are two positions, each with its own rule and
    #: its own stop, and neither can see the other. The pair has a settled
    #: outcome and goes on paying financing on both legs, because swap does not
    #: cancel in a long/short basket. The seconds are patience rather than a
    #: measured threshold: two rules that disagree within a bar often resolve it
    #: themselves, and closing instantly would have the monitor fighting them.
    offset_age_s: float = 0.0
    #: The most positions the **open book** may hold one way on a single
    #: currency leg. Zero is off.
    #:
    #: `max_currency_exposure` refuses a new trade that would crowd a leg;
    #: nothing reduces a book already over one. Several rules firing on the same
    #: bar open the breach with no trade left to refuse, and a restart loses the
    #: per-ticket money-at-risk register the pre-trade check reads. Counted in
    #: positions rather than money for that reason - it is the unit the cache
    #: alone can answer, so it survives a restart. `risk/booked.py` carries the
    #: same number per book, applied before a trade instead of after one.
    max_leg_positions: int = 0
    #: UTC hours in which no new position may be opened. Empty opens at any hour.
    #:
    #: **Measured, and predicted before it was measured.** The broker widens its
    #: quotes around the daily rollover: median spread at 21:00 UTC is 15.4x the
    #: day's median, 10.7x at 22:00 and 2.5x at 23:00. Bid-based bars record that
    #: as a 1.4bp dip at 21:00 and a 1.4bp recovery at 22:00 - a round trip that
    #: nets to nothing and that nobody can trade.
    #:
    #: The window was identified from the spread alone, and only then checked
    #: against outcomes: 142 of 989 closed trades were opened between 20:00 and
    #: 23:00, 14% of them, and they account for **-661 of the -1,470 total loss**,
    #: which is 45%. 20:00 has the worst mean R of any hour at -0.343.
    #:
    #: `max_spread_fraction` does not catch this, and cannot: it compares the
    #: spread to the *reward*, so a distant target passes however wide the quote
    #: has become. This is the gate that does.
    #:
    #: See `research/docs/intraday.md`.
    #: The most of a trade's target its expected overnight swap may take, over the strategy's
    #: planned hold. `research/docs/carry.md`: the broker charges about the interbank
    #: differential plus a markup on FX, and an annual rate on both sides of the synthetics (Boom
    #: 1000 36%, about 10 bps a night). Only holds crossing the 17:00 New York rollover are
    #: looked at. 0 turns it off. See `trading/swap.py`.
    max_swap_fraction: float = 0.25
    quiet_hours: tuple[int, ...] = ()
    #: **FX only, and in New York's clock.** `research/docs/vetoes.md`: on about 52k zone
    #: touches, FX entries between 20:00 and 22:59 UTC in summer - 16:00-18:59 New York, the close
    #: and the rollover - did -0.43 / -0.45 vol worse than the rest of the day, in both halves and
    #: at both horizons. Deriv did *better* in the same hours and metals and our walks were flat,
    #: which is why `quiet_hours`, global and in UTC, is the wrong tool: it would cost Deriv, and it
    #: drifts an hour at every daylight-saving change. `(start, end)` New York hours, end exclusive;
    #: empty turns it off.
    fx_quiet_ny: tuple[int, int] | tuple[()] = (16, 19)
    #: FX entries in the first minutes after the Sunday open (17:00 New York) - `vetoes.md`: -1.2 /
    #: -1.5 vol against the rest of the week, worse gross too, both halves. The book reopens on the
    #: weekend's gap with the widest spread of the week. 0 turns it off.
    fx_sunday_open_min: float = 60.0

    stale_after: float = 0.0
    #: How far the trade must have travelled by `stale_after` to count as
    #: having started, in R. Deliberately generous - this is meant to catch
    #: trades that did nothing at all, not trades that are merely behind.
    stale_move: float = 0.25
    #: How many times one stopped-out setup may be taken again. Zero is off.
    #: Measured; see `research/docs/settings.md`.
    reentry_max: int = 0

    # ------------------------------------------- trading toward a level
    #: Nearest and furthest a target level may be, in volatility units. Closer
    #: than the minimum and it is the same structure we are standing on;
    #: further than the maximum and first-passage time makes it unreachable
    #: inside any hold a scalper would accept.
    approach_min_vol: float = 0.8
    approach_max_vol: float = 6.0
    #: Stop this far short of the target level, in volatility units. See
    #: `ApproachScalp` - this is what keeps the strategy off the one claim the
    #: repository has already measured and rejected.
    approach_buffer_vol: float = 0.25
    #: Least acceptable chance of covering the distance within the hold, from
    #: the first-passage model in `structures.timing`.
    #: Measured; see `research/docs/settings.md`.
    approach_min_reach: float = 0.20

    # ------------------------------------------------------------- plumbing
    #: Refuse to keep trading if the terminal stops answering.
    #: Where the open positions' high-water marks are kept between restarts.
    #: The only thing this service needs to survive one - see `Trader._marks`.
    state_dir: Path = field(default_factory=lambda: Path(DEFAULT_TRADING_DIR))
    heartbeat: float = 60.0
    # ------------------------------------------------------- announcements
    #: The master gate. Off means this service publishes nothing to `alerts`,
    #: whatever the three below say.
    #:
    #: Gated three ways on purpose, because the three messages have completely
    #: different volumes. A fill is rare and always worth seeing. A decline is
    #: the most informative and the easiest to drown in - every gate doing its
    #: job produces one, and a halted day produces one per signal until the
    #: clock rolls over - so it is off unless asked for.
    #:
    #: All of this is still subject to the notification layer's own filter: if
    #: `NOTIFY_SHAPES` has been narrowed, `trade` has to be in it or none of
    #: these arrive however they are set here.
    notify: bool = True
    notify_fills: bool = True
    notify_closes: bool = True
    notify_declines: bool = False
    #: Whether a resting entry is announced when it is placed and when it is
    #: taken back.
    #:
    #: On by default, unlike declines, because an order left with the broker is
    #: money committed while nobody is looking: it can fill on the terminal's
    #: own tick with this process asleep, so the one thing a person needs is to
    #: know it is out there and to know when it is not.
    notify_rests: bool = True
    journal_context: bool = True
    #: Starting balance for the paper book, when there is no account to ask.
    paper_equity: float = 10_000.0
    #: Spread assumed by the paper book when no quote has arrived yet, in bps.
    paper_spread_bps: float = 2.0

    #: Filled in by `symbols.resolve`: feed name -> broker symbol.
    resolved: dict[str, str] = field(default_factory=dict)

    def zma_earned(self, calls: float, right: float) -> bool:
        """Whether a feed's z-score record has earned a say, however often it is checked.

        The record is re-read on every bar, and a single-look significance line
        tested that often lets a coin through: research/docs/zma-conformal.md
        measured one earning in 50% of 100-feed books within 180 days at 15m.
        This is an anytime-valid **e-process** instead - a mixture of betting
        martingales against a coin, `(1 + lam/2)^right * (1 - lam/2)^wrong`
        averaged over `ZMA_BETS` - which by Ville's inequality exceeds
        `zma_feeds / zma_alpha` with probability at most `alpha / feeds` on a
        coin however long it is watched, so across the book at most `alpha`.
        It needs only the cumulative `calls` and `right`, which must stay
        undecayed. A skilled feed earns about twice as slowly as under the old
        line (a 55% feed: 155 days against 76 at 15m); no walk and no Deriv
        index earned under it.
        """
        if calls < self.zma_min_calls or calls <= 0:
            return False
        if right / calls <= self.zma_min_accuracy:
            return False
        wrong = calls - right
        logs = [right * math.log1p(bet / 2) + wrong * math.log1p(-bet / 2) for bet in ZMA_BETS]
        top = max(logs)
        evidence = top + math.log(sum(math.exp(v - top) for v in logs) / len(logs))
        return evidence >= math.log(self.zma_feeds / self.zma_alpha)

    @property
    def configured(self) -> bool:
        """Whether a real terminal has been pointed at, by any route."""
        return (
            bool(self.url)
            or bool(self.rpyc_host)
            or self.backend in (NATIVE, RPYC)
            or bool(self.login)
        )

    @property
    def mode(self) -> str:
        return "live" if self.live else "paper"

    def base_url(self) -> str:
        return f"{self.url.rstrip('/')}{self.api_path}" if self.url else ""

    def envelope(self) -> Envelope:
        """The risk-shaped subset of this, for `risk/` to be handed.

        **This method is what let `guard.py` and `plans.py` move.** Both are
        risk by subject - "may this account, right now, take another trade"
        and "how much may be lost, per trade and per day" are two rows of the
        division in
        `quant-research/research/prod/specs/2026-10-31-service-becomes-nautilus-strategies.md`
        - and both were stuck here because the numbers they need are twenty-two
        fields of this object, out of a file that is mostly about what to trade
        and on which terminal. `risk` may not import `strategies`, so the
        projection has to be written on this side of the line.

        One place, and a method rather than a function, because there must be
        exactly one way to ask: an `Envelope` built field-by-field at a call
        site is an `Envelope` that can be built differently at the next one.
        `risk.envelope.Envelope` declares no defaults, so a field added there
        is a `TypeError` here until this names it - which is the only
        mechanical guard there can be against the two drifting apart.

        **Call it after the plan**, not before. The plan and the environment
        resolve into this object; the `Envelope` is frozen, so it is a
        snapshot of the result and not a live view of it.
        """
        return Envelope(
            risk_plan=self.risk_plan,
            risk_fraction=self.risk_fraction,
            min_probability=self.min_probability,
            max_positions=self.max_positions,
            max_per_symbol=self.max_per_symbol,
            daily_loss_fraction=self.daily_loss_fraction,
            max_currency_exposure=self.max_currency_exposure,
            min_reward_to_risk=self.min_reward_to_risk,
            max_spread_fraction=self.max_spread_fraction,
            max_spread_risk_fraction=self.max_spread_risk_fraction,
            max_swap_fraction=self.max_swap_fraction,
            loss_cooldown=self.loss_cooldown,
            quiet_hours=self.quiet_hours,
            fx_quiet_ny=self.fx_quiet_ny,
            fx_sunday_open_min=self.fx_sunday_open_min,
            release_in_hold=self.release_in_hold,
            release_hold_cap_s=self.release_hold_cap_s,
            basket_stop_fraction=self.basket_stop_fraction,
            basket_momentum=self.basket_momentum,
            basket_give_back=self.basket_give_back,
            basket_spare_progress=self.basket_spare_progress,
            basket_take_fraction=self.basket_take_fraction,
        )

    def watch(self) -> Watch:
        """The two numbers the cumulative position monitor reads.

        Separate from `envelope()` and not two more fields on it, because the
        `Envelope` is what the gates in `guard.py` and the readout in `plans.py`
        read: adding a number no gate reads would make "everything here is read
        by a gate or the readout" stop being true of it. One place to ask, for
        `envelope()`'s reason - a `Watch` built field-by-field at a call site is
        one that can be built differently at the next.
        """
        return Watch(
            offset_age_s=self.offset_age_s,
            max_leg_positions=self.max_leg_positions,
        )

    @classmethod
    def from_env(cls) -> Settings:
        # Registered before the settings exist, so the instrument, its exposure
        # leg and its price feed are all in place before anything resolves it.
        # One list drives all three; two would let a deployment have a feed
        # that quotes and cannot be traded.
        # Split but not lowered: a broker symbol is `Volatility 75 Index` and
        # that exact string is what the terminal answers to. The slug derived
        # from it is what everything here keys on.
        carried = tuple(
            n.strip() for n in (_env("PRICES_BROKER_SYMBOLS") or "").split(",") if n.strip()
        )
        if carried:
            register_broker_instruments(carried)
        found = cls(
            backend=(_env("TRADING_BACKEND") or "auto").lower(),
            url=_env("TRADING_MT5_URL"),
            api_key=_env("TRADING_MT5_API_KEY"),
            api_path=_env("TRADING_MT5_API_PATH") or DEFAULT_API_PATH,
            rpyc_host=_env("TRADING_RPYC_HOST"),
            rpyc_port=_int("TRADING_RPYC_PORT", 18812),
            timeout=_float("TRADING_TIMEOUT", 15.0),
            retries=_int("TRADING_RETRIES", 3),
            login=_int("TRADING_MT5_LOGIN", 0),
            password=_env("TRADING_MT5_PASSWORD"),
            server=_env("TRADING_MT5_SERVER"),
            terminal=_env("TRADING_MT5_TERMINAL"),
            account_equity=_float("TRADING_ACCOUNT_EQUITY", 0.0),
            live=_flag("TRADING_LIVE"),
            magic=_int("TRADING_MAGIC", DEFAULT_MAGIC),
            deviation=_int("TRADING_DEVIATION", 20),
            filling=(_env("TRADING_FILLING") or "IOC").upper(),
            strategies=_booked(_names(_env("TRADING_STRATEGIES")) or ("level-scalp",)),
            risk_plan=(_env("TRADING_RISK_PLAN") or "standard").lower(),
            symbols=_names(_env("TRADING_SYMBOLS")) or DEFAULT_SYMBOLS,
            intervals=_names(_env("TRADING_INTERVALS")) or TIMEFRAMES,
            risk_fraction=_float("TRADING_RISK_FRACTION", 0.0025),
            max_risk_money=_float("TRADING_MAX_RISK_MONEY", 0.0),
            min_lot_ceiling=_float("TRADING_MIN_LOT_CEILING", 0.0),
            max_positions=_int("TRADING_MAX_POSITIONS", 4),
            max_per_symbol=_int("TRADING_MAX_PER_SYMBOL", 1),
            daily_loss_fraction=_float("TRADING_DAILY_LOSS_FRACTION", 0.03),
            min_reward_to_risk=_float("TRADING_MIN_RR", 0.0),
            max_spread_fraction=_float("TRADING_MAX_SPREAD_FRACTION", 0.25),
            max_spread_risk_fraction=_float(
                "TRADING_MAX_SPREAD_RISK_FRACTION", costs.MAX_SPREAD_RISK_FRACTION
            ),
            min_probability=_float("TRADING_MIN_PROBABILITY", 0.58),
            min_base_rate=_float("TRADING_MIN_BASE_RATE", 0.0),
            probability_percentile=_float("TRADING_PROBABILITY_PERCENTILE", 0.0),
            evaluate_all=_flag("TRADING_EVALUATE_ALL", False),
            parallel=_flag("TRADING_PARALLEL", False),
            consensus_min=_int("TRADING_CONSENSUS_MIN", 2),
            thesis_stop_vol=_float("TRADING_THESIS_STOP_VOL", 4.0),
            min_edge=_float("TRADING_MIN_EDGE", 0.15),
            loss_cooldown=_float("TRADING_LOSS_COOLDOWN_S", 900.0),
            max_hold=_float("TRADING_MAX_HOLD_S", 1_800.0),
            min_hold=_float("TRADING_MIN_HOLD_S", 0.0),
            max_hold_swing=_float("TRADING_MAX_HOLD_SWING_S", 21_600.0),
            max_hold_position=_float("TRADING_MAX_HOLD_POSITION_S", 4 * 24 * 3_600.0),
            crowding_share=_float("TRADING_CROWDING_SHARE", 0.0),
            volatility_target_bps=_float("TRADING_VOLATILITY_TARGET_BPS", 0.0),
            target_r=_float("TRADING_TARGET_R", 0.0),
            agreement_share=_float("TRADING_AGREEMENT_SHARE", 0.0),
            forecast_band=_flag("TRADING_FORECAST_BAND", False),
            volatile_only=_flag("TRADING_VOLATILE_ONLY", False),
            volatile_rules=_names(_env("TRADING_VOLATILE_RULES")),
            release_band=_flag("TRADING_RELEASE_BAND", False),
            size_ceiling=_float("TRADING_SIZE_CEILING", 1.0),
            regime_band=_float("TRADING_REGIME_BAND", 0.0),
            regime_floor=_float("TRADING_REGIME_FLOOR", 0.5),
            spike_above=_float("TRADING_SPIKE_ABOVE", 0.0),
            spike_floor=_float("TRADING_SPIKE_FLOOR", 0.5),
            edge_full_at=_float("TRADING_EDGE_FULL_AT", 0.0),
            drawdown_halt_at=_float("TRADING_DRAWDOWN_HALT_AT", 0.0),
            # `or` the default, like `formation` above: an unset variable means
            # "whatever was measured", not "no correction". `none` is how a
            # deployment says no correction and get an empty table.
            stop_overshoot=_overshoot(_env("TRADING_STOP_OVERSHOOT")) or DEFAULT_STOP_OVERSHOOT,
            # Unset means the measured brake, as the dataclass says; production read it as no
            # weights at all until 2026-09-30 (docs/environment.md found the two disagreeing).
            interval_weight=_overshoot(_env("TRADING_INTERVAL_WEIGHT")) or INTERVAL_WEIGHT,
            hold_extends_at=_float("TRADING_HOLD_EXTENDS_AT", 0.0),
            max_hold_multiple=_float("TRADING_MAX_HOLD_MULTIPLE", 4.0),
            news_before=_float("TRADING_NEWS_BEFORE_S", 600.0),
            news_after=_float("TRADING_NEWS_AFTER_S", 900.0),
            max_dislocation_bps=_float("TRADING_MAX_DISLOCATION_BPS", 8.0),
            max_spread_ratio=_float("TRADING_MAX_SPREAD_RATIO", 2.5),
            drift_pause=_float("TRADING_DRIFT_PAUSE_S", 900.0),
            max_currency_exposure=_float("TRADING_MAX_CURRENCY_EXPOSURE", 0.005),
            min_stop_vol=_float("TRADING_MIN_STOP_VOL", 1.0),
            max_chase_vol=_float("TRADING_MAX_CHASE_VOL", 1.0),
            shadow_window=_float("TRADING_SHADOW_WINDOW", 1.0),
            stop_hold_scaling=_float("TRADING_STOP_HOLD_SCALING", 0.0),
            max_stop_scale=_float("TRADING_MAX_STOP_SCALE", 3.0),
            pullback_fraction=_float("TRADING_PULLBACK_FRACTION", 0.0),
            pullback_bars=_float("TRADING_PULLBACK_BARS", 10.0),
            pullback_sigmas=_float("TRADING_PULLBACK_SIGMAS", 0.5),
            pullback_min_wicks=_float("TRADING_PULLBACK_MIN_WICKS", 2.0),
            pullback_max_vol=_float("TRADING_PULLBACK_MAX_VOL", 4.0),
            pullback_min_gain=_float("TRADING_PULLBACK_MIN_GAIN", 0.25),
            pullback_min_sweep_rate=_float("TRADING_PULLBACK_MIN_SWEEP_RATE", 0.10),
            sweep_max_rate=_float("TRADING_SWEEP_MAX_RATE", 0.35),
            sweep_min_history=_float("TRADING_SWEEP_MIN_HISTORY", 6.0),
            sweep_max_exposure=_float("TRADING_SWEEP_MAX_EXPOSURE", 0.8),
            zma_gate=_flag("TRADING_ZMA_GATE", True),
            zma_min_calls=_float("TRADING_ZMA_MIN_CALLS", 200.0),
            zma_min_accuracy=_float("TRADING_ZMA_MIN_ACCURACY", 0.52),
            zma_feeds=_float("TRADING_ZMA_FEEDS", 100.0),
            zma_alpha=_float("TRADING_ZMA_ALPHA", 0.05),
            fade_min_touches=_float("TRADING_FADE_MIN_TOUCHES", 4.0),
            fade_max_distance_vol=_float("TRADING_FADE_MAX_DISTANCE_VOL", 8.0),
            fade_min_distance_vol=_float("TRADING_FADE_MIN_DISTANCE_VOL", 1.5),
            fade_buffer_vol=_float("TRADING_FADE_BUFFER_VOL", 0.25),
            break_even_at=_float("TRADING_BREAK_EVEN_AT", 0.0),
            break_even_ticks=_int("TRADING_BREAK_EVEN_TICKS", 2),
            trail_vol=_float("TRADING_TRAIL_VOL", 0.0),
            trail_sigmas=_float("TRADING_TRAIL_SIGMAS", 0.5),
            stop_slippage=_float("TRADING_STOP_SLIPPAGE", 0.0),
            unconfirmed_size=_float("TRADING_UNCONFIRMED_SIZE", 1.0),
            stale_quote_after=_float("TRADING_STALE_QUOTE_AFTER_S", 300.0),
            session_bars=_int("TRADING_SESSION_BARS", 1400),
            broker_symbols=carried,
            target_buffer_vol=_float("TRADING_TARGET_BUFFER_VOL", 0.0),
            entry_edge_vol=_float("TRADING_ENTRY_EDGE_VOL", 0.0),
            entry_pending=_flag("TRADING_ENTRY_PENDING"),
            followers=_names(_env("TRADING_FOLLOWERS")),
            style=_env("TRADING_STYLE") or "both",
            session_margin=_float("TRADING_SESSION_MARGIN_S", 60.0),
            weekend_flat=_float("TRADING_WEEKEND_FLAT_S", 0.0),
            max_push_vol=_float("TRADING_MAX_PUSH_VOL", 25.0),
            hold_max_spread=_float("TRADING_HOLD_MAX_SPREAD", 0.0),
            parked_stop_vol=_float("TRADING_PARKED_STOP_VOL", 0.0),
            max_break_risk=_float("TRADING_MAX_BREAK_RISK", 0.0),
            age_break_risk=_flag("TRADING_AGE_BREAK_RISK", True),
            release_in_hold=_flag("TRADING_RELEASE_IN_HOLD"),
            release_hold_cap_s=_float("TRADING_RELEASE_HOLD_CAP_S", 14400.0),
            min_efficiency=_float("TRADING_MIN_EFFICIENCY", 0.0),
            trend_sizing=_float("TRADING_TREND_SIZING", 0.0),
            max_against_vol=_float("TRADING_MAX_AGAINST_VOL", 0.0),
            require_turn_vol=_float("TRADING_REQUIRE_TURN_VOL", 0.0),
            require_candle=_flag("TRADING_REQUIRE_CANDLE", False),
            shadow_gates=_flag("TRADING_SHADOW_GATES", True),
            candle_tolerance_vol=_float("TRADING_CANDLE_TOLERANCE_VOL", 0.25),
            stops_level_margin=_float("TRADING_STOPS_LEVEL_MARGIN", 1.25),
            scale_out_at=_float("TRADING_SCALE_OUT_AT", 0.0),
            scale_out_fraction=_float("TRADING_SCALE_OUT_FRACTION", 0.5),
            basket_give_back=_float("TRADING_BASKET_GIVE_BACK", 0.0),
            basket_stop_fraction=_float("TRADING_BASKET_STOP_FRACTION", 0.0),
            offset_age_s=_float("TRADING_OFFSET_AGE_S", 0.0),
            max_leg_positions=_int("TRADING_MAX_LEG_POSITIONS", 0),
            basket_take_fraction=_float("TRADING_BASKET_TAKE_FRACTION", 0.0),
            basket_spare_progress=_float("TRADING_BASKET_SPARE_PROGRESS", 0.0),
            basket_momentum=_float("TRADING_BASKET_MOMENTUM", 0.0),
            quiet_hours=tuple(
                int(h)
                for h in (os.environ.get("TRADING_QUIET_HOURS") or "").replace(" ", "").split(",")
                if h.strip().isdigit() and 0 <= int(h) <= 23
            ),
            max_swap_fraction=_float("TRADING_MAX_SWAP_FRACTION", 0.25),
            fx_quiet_ny=_ny_span(os.environ.get("TRADING_FX_QUIET_NY", "16-19")),
            fx_sunday_open_min=_float("TRADING_FX_SUNDAY_OPEN_MIN", 60.0),
            stale_after=_float("TRADING_STALE_AFTER_S", 0.0),
            stale_move=_float("TRADING_STALE_MOVE", 0.25),
            reentry_max=_int("TRADING_REENTRY_MAX", 0),
            approach_min_vol=_float("TRADING_APPROACH_MIN_VOL", 0.8),
            approach_max_vol=_float("TRADING_APPROACH_MAX_VOL", 6.0),
            approach_buffer_vol=_float("TRADING_APPROACH_BUFFER_VOL", 0.25),
            approach_min_reach=_float("TRADING_APPROACH_MIN_REACH", 0.20),
            state_dir=Path(os.environ.get("TRADING_DIR") or DEFAULT_TRADING_DIR),
            heartbeat=_float("TRADING_HEARTBEAT_S", 60.0),
            notify=_flag("TRADING_NOTIFY", True),
            notify_fills=_flag("TRADING_NOTIFY_FILLS", True),
            notify_closes=_flag("TRADING_NOTIFY_CLOSES", True),
            notify_rests=_flag("TRADING_NOTIFY_RESTS", True),
            notify_declines=_flag("TRADING_NOTIFY_DECLINES", False),
            paper_equity=_float("TRADING_PAPER_EQUITY", 10_000.0),
            paper_spread_bps=_float("TRADING_PAPER_SPREAD_BPS", 2.0),
        )
        # **The plan is applied here and not by a caller**, because there is
        # no single instance for a caller to apply it to: `Settings.from_env()`
        # is called independently in six live places - the desk, the basket
        # exit, the news client, the notifier and its delivery - so mutating
        # one of them would leave the other five on the defaults.
        #
        # That is strictly worse than not applying it at all: a desk gated by
        # `conservative` and sized by `standard` looks configured and is not,
        # and nothing in a log would distinguish the two. `TRADING_RISK_PLAN`
        # had been read, printed at start-up and never applied since the CLI
        # retired, which went unnoticed because this dataclass's defaults are
        # `standard`'s twelve numbers exactly.
        apply_plan(found)
        return found


#: Plans already announced, so a six-times-constructed `Settings` says each
#: one once. A set rather than a last-seen name, because a process that
#: switches plans - a test, or a tool comparing two - should hear about both.
_TOLD: set[str] = set()


def apply_plan(settings: Settings, name: str | None = None) -> Plan:
    """Resolve the named risk plan and write it into `settings`.

    **The write lives here and the numbers live in `risk/plans.py`**, which is
    the split that let that file move. A plan is a coherent bundle of limits -
    this package's `risk_plan` names one - and `Plan.values` hands back what it
    would set, with every field the environment has set directly left out. The
    `setattr` is this layer's because this layer owns the object: `risk` may
    not import `strategies`, and a writer into a configuration object has to be
    able to see one.

    Mutating is deliberate, and the reason is unchanged from when `Plan.apply`
    did it: `Settings` is what the rest of the desk already holds a reference
    to by the time a plan is chosen, so returning a second, differently
    configured one would leave the first in service with nothing to say so.

    **Called by `from_env`, and not by a node.** The caller used to be the
    CLI; when that retired, `TRADING_RISK_PLAN` was read, printed at start-up
    and never applied, and the desk traded this dataclass's defaults - which
    are `standard`'s twelve numbers exactly, which is why it went unnoticed.

    The obvious repair was a call in `node/live.py`, and it would have been
    worse than the gap. `Settings.from_env()` runs independently in six live
    places - the desk, the basket exit, the news client, the notifier and its
    delivery - so applying a plan to the node's instance would leave the other
    five on the defaults: a desk gated by `conservative` and sized by
    `standard`, looking configured and not being, with nothing in a log to
    tell the two apart. So it is applied where the object is built.
    """
    plan = plans.get(name or settings.risk_plan or DEFAULT_PLAN)
    for tunable, value in plan.values().items():
        setattr(settings, tunable, value)
    settings.risk_plan = plan.name
    # **Said once per plan, not once per `Settings`.** `from_env` runs in six
    # live places, so logging unconditionally would put six identical lines in
    # every start-up - and a line repeated six times is one a reader stops
    # reading, which is how the next real one gets missed.
    if plan.name not in _TOLD:
        _TOLD.add(plan.name)
        kept = plans.overridden()
        if kept:
            log.info("trading: risk plan %s, overridden for %s", plan.name, ", ".join(kept))
        else:
            log.info("trading: risk plan %s", plan)
    return plan


def feed_for(symbol: str) -> str:
    """Which instrument a broker symbol belongs to, by its name alone.

    See `trading-config.md` in research/docs.
    """
    upper = symbol.upper()
    for feed, names in INSTRUMENTS.items():
        if any(upper == name for name in names):
            return feed
    best, found = 0, ""
    for feed, names in INSTRUMENTS.items():
        for name in names:
            if upper.startswith(name) and len(name) > best:
                best, found = len(name), feed
    return found


def resolve_symbols(
    names: Sequence[str] | None, settings: Settings | None = None
) -> tuple[str, ...]:
    """Turn what the caller typed into feed names this module can trade.

    Unknown names raise rather than being skipped. A typo in `TRADING_SYMBOLS`
    that silently trades two instruments instead of three is the kind of
    failure that is only noticed when the missing one would have made money.
    """
    wanted = tuple(n.strip().lower() for n in names if n.strip()) if names else ()
    if not wanted:
        return settings.symbols if settings else DEFAULT_SYMBOLS
    unknown = [n for n in wanted if n not in INSTRUMENTS]
    if unknown:
        raise ValueError(f"cannot trade: {', '.join(unknown)} (have: {', '.join(INSTRUMENTS)})")
    return wanted
