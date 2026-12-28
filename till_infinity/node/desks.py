"""Which strategies and actors a node runs, from the environment.

Shared by the live node and the backtest node, so the two cannot drift: a
backtest that built a different set from production would be measuring a desk
that does not exist.

## One strategy per instrument, deliberately

A config names a single `instrument_id`, so the unit is **(rule, instrument,
interval)**. Nautilus puts a framework-assigned `strategy_id` on every order,
fill and position, so per-instrument strategies make "which rule took this, on
what" a fact the engine carries rather than a convention. The previous desk
answered it with a broker magic number, and `DEFAULT_MAGIC` being off by one
relabelled every strategy as its neighbour.

It also multiplies: eight rules over twenty symbols on two clocks is three
hundred and twenty strategies. So the set is **bounded by the machine** rather
than by a number in a config file - `node/sizing.py` derives that for the
pipeline and the same argument applies here.

## The vocabulary is the one the desk already uses

`TRADING_STRATEGIES`, `TRADING_SYMBOLS` and `STATESPACE_FEEDS` keep their
meanings, so a deploy does not learn a new
vocabulary at the same time as a new engine.

`TRADING_ENTRIES` and `TRADING_EXITS` are **refused** - see `retired_knobs`.

## What a desk is, and where that is written down

A desk is a **(rule, instrument, interval)**. `strategies/_leaves.py` says
which rules exist and what config each takes; this file decides which of them
a node runs and on what. A rule whose config needs more than this layer can
supply is named by `unfed` rather than quietly skipped.
"""

from __future__ import annotations

import inspect
import math
import os
import re
import zlib
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.config import ImportableActorConfig, ImportableStrategyConfig
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from till_infinity.facts import books as books_of
from till_infinity.facts.books import BOOKS
from till_infinity.node import streams
from till_infinity.risk.basket import BasketConfig, BasketExit
from till_infinity.strategies import _leaves
from till_infinity.strategies.nfi._upbit import settings as listing_settings
from till_infinity.utils.env import flag, symbol_names, whole
from till_infinity.utils.intervals import SECONDS
from till_infinity.utils.logging import get_logger
from till_infinity.venues import DEFAULT as DEFAULT_VENUE
from till_infinity.venues import kind as venue_kind
from till_infinity.venues import perp_venue as perp_venue_of

from .data import sizing

_LOG = get_logger(__name__)

#: Re-exported so an operator greps one name. The registry lives in
#: `strategies/_leaves.py`, because what a desk *is* is a question about
#: `strategies` and not about a node.
RULES: tuple[str, ...] = _leaves.RULES

__all__ = ["BOOKS", "RULES", "SUPPLIED"]

#: The config fields this layer knows how to fill. A rule requiring anything
#: else cannot be built here, and `unfed` names it rather than letting the set
#: come out quietly smaller.
SUPPLIED: frozenset[str] = frozenset({"instrument_id", "bar_type", "trade_size"})

#: The flat size passed where a config requires one. **Inert wherever `risk` is
#: above zero**, which `_sizing.quantity_for` prefers; it is a required field on
#: six of the eight rules, so it has to be a number.
TRADE_SIZE = Decimal("1")


def unfed() -> dict[str, tuple[str, ...]]:
    """Rules this layer cannot build, and the config fields that is missing.

    `impulse` wants a `slow_bar_type` - a four-hour bar nothing writes - and
    `identity` wants its two legs, which the FX store holds no crosses for.
    Both are real rules with real tests; what is absent is the data, so they
    are named rather than dropped.
    """
    out: dict[str, tuple[str, ...]] = {}
    for leaf in _leaves.LEAVES:
        config = leaf.config
        required = config.__struct_fields__[
            : len(config.__struct_fields__) - len(config.__struct_defaults__)
        ]
        missing = tuple(f for f in required if f not in SUPPLIED)
        if missing:
            out[leaf.rule] = missing
    return out


#: Strategies per core, when nothing says otherwise. Each one holds a window
#: of bars and a handful of indicators, so the cost is memory and a fold per
#: bar rather than a thread - but a node that cannot keep up with its feed is
#: a node whose quotes arrive late, and late quotes are the one input every
#: gate here trusts.
#:
#: **`TRADING_DESKS_PER_CORE` raises it, and the default does not move.** This
#: number was sized for a small VPS and it is the binding constraint on a wider
#: instrument list: two cores give sixteen desks, which at two rules a symbol is
#: **eight symbols**. Twenty-one symbols were configured on the instance on
#: 2026-11-04 and twenty-six desks were clipped - every index among them - while
#: the container sat at **6.8% CPU and 182MiB of 2.6GiB**, with the clipped
#: symbols still paying for their feed and their fold.
#:
#: So the ceiling is worth raising on a box that has been measured, and is not
#: worth raising by guess: the cost it protects against is late quotes, which is
#: per *symbol* (one quote poller each) rather than per desk, and it does not
#: show up in a desk count at all. Measure `cpu` and the `feeds:` line after
#: each step rather than setting this once from arithmetic.
PER_CORE = 8


def _names(value: str | None) -> tuple[str, ...]:
    """`utils.env.symbol_names`, which is where this logic now lives.

    Kept as a name because this module's tests and readers know it. The
    splitting moved out so the **venue reads the same list** - it validates
    the configured symbols against the instruments it loaded, and two
    derivations of this disagreed on exactly the names with a space in them.
    """
    return symbol_names(value)


def books() -> tuple[str, ...]:
    """The books this node runs. `TRADING_BOOKS`, empty by default.

    A book is a named set of rules - see `facts/books.py` for why it is data
    rather than a package. Naming one **narrows** the deploy's own rule list;
    naming none leaves it as it was.

    Unknown names raise, for the same reason `rules` raises: a typo that
    silently runs nothing is a node that reports up and trades nothing, which
    is on record from three deploys that were built, tagged, health-checked
    and ran none of the code they claimed.
    """
    return books_of.named()


def _booked(asked: tuple[str, ...], field: str, key: str) -> tuple[str, ...]:
    """`asked`, narrowed to what the named books run.

    **A book narrows and never widens**, exactly as `rules_for` narrows per
    clock: a book cannot enable a rule the node is not running, only drop one.
    That is what makes books additive, and it is why `BOOKS["default"]` names
    every leaf rather than a subset.

    An empty intersection raises rather than returning nothing. A node that
    starts clean, reports up and trades nothing is the most expensive failure
    this desk has on record, and "the book and the rule list disagree" is
    exactly the shape that produces it.
    """
    allowed = books_of.running(field)
    if allowed is None:
        return asked
    kept = tuple(name for name in asked if name in allowed)
    if not kept:
        raise ValueError(
            f"TRADING_BOOKS={' '.join(books())} and {key}={' '.join(asked)} have "
            f"nothing in common, so this node would build no desks. "
            f"Those books run: {', '.join(allowed)}."
        )
    return kept


#: A rule name this desk used to answer to, and what it became. **A deployment
#: outlives a rename.** `bb959095` folded the variants into an entry axis on
#: 2026-12-11, and on 2026-12-14 production still named four of these: the node
#: refused to build, correctly, and then listed all 33 rules without saying
#: which one had replaced the operator's. Four of six configured rules had
#: stopped existing and the only symptom was a deploy that would not start.
RENAMED: dict[str, str] = {
    "smc-bos-causal": "structure_break",
    "identity-arb": "identity",
    "vol-impulse": "impulse",
    "displacement-zones": "zones",
    "smc-zones": "zones",
}

#: Rules that were retired rather than renamed, so there is nothing to point at.
#: **Saying "retired" is the whole value here**: a reader who is told only that a
#: name is unknown goes looking for what replaced it, and for these the answer is
#: that the service left - `statespace` moved to the research repository on
#: 2026-12-09, and `TRADING_STRATEGIES_1H` and `_4H` still named it five days
#: later. Those two never refused a deploy because no 1h or 4h desk was built.
RETIRED: dict[str, str] = {
    "statespace-surprise": "retired with the statespace service on 2026-12-09",
    "statespace-short": "retired with the statespace service on 2026-12-09",
}


def _what_became_of(unknown: list[str]) -> str:
    """The half of a refusal that tells a reader what to write instead."""
    said = [
        f"{name} is now {RENAMED[name]}"
        + (", which moved to the research repository" if RENAMED[name] in books_of.MOVED else "")
        for name in unknown
        if name in RENAMED
    ]
    said += [f"{name} was {RETIRED[name]}" for name in unknown if name in RETIRED]
    return f"{'; '.join(said)}. " if said else ""


def rules() -> tuple[str, ...]:
    """The decision rules to run. `TRADING_STRATEGIES`, narrowed by any book.

    Unknown names raise, for the same reason `entries` does: a typo that
    silently runs nothing is a node that reports up and trades nothing, which
    is on record from three deploys that were built, tagged, health-checked and
    ran none of the code they claimed.
    """
    asked = books_of.without_moved(
        _names(os.environ.get("TRADING_STRATEGIES")) or books_of.DEFAULT_RULES
    )
    unknown = [name for name in asked if name not in _leaves.RULES]
    if unknown:
        raise ValueError(
            f"TRADING_STRATEGIES names {', '.join(unknown)}, which is not a "
            f"decision rule. " + _what_became_of(unknown) + f"Known: {', '.join(_leaves.RULES)}."
        )
    return _booked(asked, "rules", "TRADING_STRATEGIES")


#: Knobs that no longer select, and what each one used to. **A table rather
#: than a literal read**, because a literal here reads as a setting the node
#: still takes and `tests/test_env_example.py` then wants it documented.
#: Named apart from `RETIRED` above, which is retired *rules*.
RETIRED_KNOBS: dict[str, str] = {
    "TRADING_ENTRIES": "selects an entry mechanism",
    "TRADING_EXITS": "selects an exit mechanism",
    "TRADING_INTERVALS": "sets the clocks",
}


def retired_knobs() -> None:
    """Refuse the knobs that no longer select, rather than ignoring them.

    Each named an axis of a product that no longer exists: a rule now names its
    own entry, exit, clocks and instruments. **Raising, because a knob that is
    read and applied by nothing looks from the outside like one that works** -
    `TRADING_STRATEGIES_1H` sat naming a retired rule for five days.
    """
    for key, selected in RETIRED_KNOBS.items():
        if os.environ.get(key):
            raise ValueError(
                f"{key}={os.environ[key]!r} {selected}, and a rule now names its own "
                f"on its leaf in strategies/_leaves.py. Remove it, and name the rules "
                f"themselves with TRADING_STRATEGIES."
            )
    scoped = sorted(key for key in os.environ if _by_clock(key) and os.environ[key])
    if scoped:
        raise ValueError(
            f"{', '.join(scoped)}: a clock no longer scopes rules or instruments. "
            f"A rule declares its clocks as Leaf.clocks and its instruments as "
            f"Leaf.symbols, in strategies/_leaves.py. Remove them."
        )


def _by_clock(key: str) -> bool:
    """Is this `TRADING_SYMBOLS_5M` or `TRADING_STRATEGIES_4H`, rather than `_DERIV`?

    The suffix has to be a clock this desk knows, so a venue override - which is
    still read, and shares the prefix exactly - is not swept up with the dead.
    """
    head, _, tail = key.rpartition("_")
    return head in ("TRADING_SYMBOLS", "TRADING_STRATEGIES") and tail.lower() in SECONDS


def venues() -> tuple[str, ...]:
    """The venues this node trades. `TRADING_VENUES`, default one.

    **Several venues is one node, not several.** Nautilus keys its data and
    execution clients by name and runs them side by side in one kernel, with
    one cache and one portfolio - which is what makes exposure across venues
    answerable at all. Running a node per venue would put each one's positions
    out of the other's sight, and `risk/exposure.py` exists precisely because
    what is at risk is a question about an account rather than about a ticket.

    Only `MT5` has a client of ours today, so more than one venue currently means
    more than one MT5 account - a demo beside a live one, or two brokers both
    on MT5, which is an ordinary arrangement rather than a hypothetical.
    """
    # From the registry, so the default venue name has one home. A literal
    # here and another there is how a client keyed `MT5` comes to be asked for
    # by a desk keyed `mt5`, and a client that is never found is a node that
    # subscribes to nothing.
    return _names(os.environ.get("TRADING_VENUES")) or (DEFAULT_VENUE,)


def symbols(venue: str | None = None) -> tuple[str, ...]:
    """The instruments to trade. `TRADING_SYMBOLS`, or per venue.

    `TRADING_SYMBOLS_<VENUE>` overrides the shared list for one venue, because
    two venues rarely list the same things: a Deriv account carries the
    synthetics and an ECN account carries the FX crosses, and a shared list
    would have each node asking its venue for instruments it does not have.
    Absent, the shared list applies - which is what a single-venue deploy
    wants and what every existing one already sets.
    """
    if venue:
        private = _names(os.environ.get(f"TRADING_SYMBOLS_{venue.upper()}"))
        if private:
            return private
        if perps_for(venue):
            # A venue holding another's perps carries no book of its own unless named.
            return ()
    return _names(os.environ.get("TRADING_SYMBOLS"))


def perp_home(venue: str) -> tuple[str, str] | None:
    """`(venue, suffix)` where `venue`'s perps trade on another listed venue, else None."""
    return perp_venue_of(venue, venues())


def perps_for(venue: str) -> tuple[str, ...]:
    """The listed venues whose perps trade on `venue`."""
    return tuple(v for v in venues() if v != venue and (perp_home(v) or ("",))[0] == venue)


def feeds_for(venue: str | None = None) -> dict[str, str]:
    """Broker symbol to feed name, for every symbol this venue deploys.

    **The symbol table as data, built here because `risk/` may not import the
    venue that derives it.** `guard`, `exposure.measure` and
    `risk/holdings.BookConfig` all take the mapping rather than the function,
    and the venue's own `feed_of` is the single derivation all three resolve
    against - a second spelling of a feed name is what
    `venues/mt5/symbols.py` is a record of.

    **Resolved through the registry rather than imported**, so a second venue
    brings its own spelling and this function does not change. A kind that
    registers none refuses here: guessing would be that second spelling.
    """
    from till_infinity import venues as registry

    served = registry.BY_KIND.get(registry.kind(venue or DEFAULT_VENUE))
    feed_of = served.feed_of() if served else None
    if feed_of is None:
        raise ValueError(
            f"venue {venue or DEFAULT_VENUE!r} has no symbol derivation: its kind "
            f"{registry.kind(venue or DEFAULT_VENUE)!r} registers none. A feed name "
            f"guessed here would be a second spelling, which is what "
            f"`venues/mt5/symbols.py` is a record of."
        )
    return {symbol: feed_of(symbol) for symbol in deployed(venue)}


def symbols_of(rule: str, venue: str | None = None) -> tuple[str, ...]:
    """The instruments this rule trades, which the rule itself declares.

    `Leaf.symbols`, or everything the deploy carries where the leaf is silent.
    Was `TRADING_SYMBOLS_<INTERVAL>`, which scoped instruments by clock - so a
    rule needing its own book had to take a clock nothing else used to get one.

    **One book per rule, not one per clock.** A rule that wants a fast clock on
    fewer instruments than its slow one is two rules, which is what a clock
    change makes it anyway: `five-minute-surprise-is-a-different-rule`.

    **`TRADING_SYMBOLS_FOR_<RULE>_<VENUE>` overrides the shared list for one
    venue**, the way `TRADING_SYMBOLS_<VENUE>` does for the book. Without it a
    second venue is configured and trades nothing: the book is per venue and the
    narrowing was not, so an MT5 book met a list of Deriv names and kept none of
    them - 28 strategies built, every one `_DERIV`, on 2026-12-19.
    """
    if venue and rule in scanned_any(venue):
        # The universe scanner owns this rule's coins here; `node/universe.py` adds them.
        return ()
    leaf = _leaves.BY_RULE.get(rule)
    book = leaf.symbols if leaf and leaf.symbols else symbols(venue)
    key = f"TRADING_SYMBOLS_FOR_{rule.upper()}"
    narrowed = os.environ.get(f"{key}_{venue.upper()}", "") if venue else ""
    if not narrowed.strip():
        narrowed = os.environ.get(key, "")
    if not narrowed.strip():
        return book
    # Narrows and never adds: a name the venue does not carry is dropped, not opened.
    # `_names`, not a bare `split(",")`, because commas win over spaces and a second
    # derivation of that rule is exactly what `utils.env.symbol_names` is a record of -
    # `EURUSD GBPUSD` read as one name here, matched nothing, and the rule ran on no
    # instruments without raising.
    keep = set(_names(narrowed))
    return tuple(name for name in book if name in keep)


#: The rules a venue's universe scan trades when `TRADING_SCAN_RULES` names none.
SCANNED: tuple[str, ...] = ("nfi_v2", "nfi_v3", "nfi_v6")


def scanning(venue: str) -> bool:
    """`TRADING_SCAN_<VENUE>`: off unless set, so a deploy without it builds what it did."""
    return flag(f"TRADING_SCAN_{venue.upper()}")


#: The market makers' own scan set, apart from the one above: its own coins, filters and top-N.
MM = "mm"


def market_maker(rule: str) -> bool:
    leaf = _leaves.BY_RULE.get(rule)
    return leaf is not None and ".strategies.mm." in leaf.strategy.__module__


def scanned(venue: str, kind: str = "") -> tuple[str, ...]:
    """The running rules whose coins on `venue` come from scan set `kind`; () when off.

    `kind` "" is `TRADING_SCAN_<VENUE>` over `TRADING_SCAN_RULES`; `MM` is
    `TRADING_SCAN_MM_<VENUE>` over `TRADING_SCAN_MM_RULES`, else every running market maker.
    """
    if kind == MM:
        if not flag(f"TRADING_SCAN_MM_{venue.upper()}"):
            return ()
        asked = _names(os.environ.get("TRADING_SCAN_MM_RULES"))
        return tuple(r for r in rules() if (r in asked if asked else market_maker(r)))
    if not scanning(venue):
        return ()
    asked = _names(os.environ.get("TRADING_SCAN_RULES")) or SCANNED
    mm = scanned(venue, MM)
    return tuple(rule for rule in rules() if rule in asked and rule not in mm)


def screening() -> bool:
    """`TRADING_SCAN_SCREEN`: the main scan's NFI rules take a desk on a coin only when the
    screener reads an entry there, rather than one per seated coin. Off unless set."""
    from till_infinity.utils import env

    return env.flag("TRADING_SCAN_SCREEN")


def screened(venue: str) -> tuple[str, ...]:
    """The main scan's rules that wait for the screener on `venue`; () unless screening."""
    if not screening():
        return ()
    from till_infinity.strategies.nfi._screener import SIGNALS

    return tuple(rule for rule in scanned(venue) if rule in SIGNALS)


def seated(venue: str, kind: str = "") -> tuple[str, ...]:
    """The rules of scan set `kind` that take a desk on every coin holding a seat."""
    waiting = screened(venue) if kind != MM else ()
    return tuple(rule for rule in scanned(venue, kind) if rule not in waiting)


def scan_sets(venue: str) -> tuple[str, ...]:
    """The scan sets that run on `venue`: "" for the main one, `MM` for the market makers'."""
    return tuple(kind for kind in ("", MM) if scanned(venue, kind))


def scanned_any(venue: str) -> tuple[str, ...]:
    return tuple(rule for kind in scan_sets(venue) for rule in scanned(venue, kind))


def one_maker(symbol: str, makers: tuple[str, ...]) -> tuple[str, ...]:
    """The one market maker that quotes `symbol`: two on a spot coin share its wallet and can
    fill against each other. A hash of the name, so a restart picks the same one."""
    if len(makers) < 2:
        return makers
    ordered = sorted(makers)
    return (ordered[zlib.crc32(symbol.encode()) % len(ordered)],)


def for_symbol(
    venue: str,
    symbol: str,
    kind: str = "",
    only: tuple[str, ...] | None = None,
    every: bool = False,
) -> list[Strategy]:
    """Every rule of scan set `kind` on one coin, or those in `only`, one per clock,
    configured as `build` would. For the market makers only `one_maker`'s, unless `every`."""
    qualify = len(venues()) > 1
    cannot = unfed()
    built: list[Strategy] = []
    chosen = scanned(venue, kind)
    if kind == MM and not every:
        chosen = one_maker(symbol, chosen)
    for rule in chosen:
        if rule in cannot or (only is not None and rule not in only):
            continue
        leaf = _leaves.BY_RULE[rule]
        for interval in clocks_of(rule):
            config = _config_for(leaf, venue, symbol, interval, qualify)
            built.append(leaf.strategy(leaf.config(**config)))
    return built


def owned(venue: str, symbol: str, owner: str) -> list[Strategy]:
    """The desk whose strategy id is `owner` on `symbol`, from any known rule, run or not:
    what a restart rebuilds to close a position that desk still holds. [] when none is."""
    name = owner.split("-", 1)[0]
    for leaf in _leaves.LEAVES:
        if leaf.strategy.__name__ != name:
            continue
        for interval in clocks_of(leaf.rule):
            for qualify in (False, True):
                config = _config_for(leaf, venue, symbol, interval, qualify)
                if f"{name}-{config['order_id_tag']}" == owner:
                    return [leaf.strategy(leaf.config(**config))]
    return []


def deployed(venue: str | None = None) -> tuple[str, ...]:
    """Every instrument this node carries: the deploy's list, plus what a rule asks for.

    Deduped and order-preserving, because `_wanted` spends its budget in order
    and two spellings of one instrument would build two desks on one feed.
    """
    asked = (name for rule in rules() for name in symbols_of(rule, venue))
    return tuple(dict.fromkeys((*symbols(venue), *asked)))


def legs(venue: str) -> frozenset[InstrumentId]:
    """The instruments desks on `venue` trade beside their own, which must load with them."""
    out: set[InstrumentId] = set()
    for rule in rules():
        leaf = _leaves.BY_RULE[rule]
        if leaf.legs is None:
            continue
        for name in symbols_of(rule, venue):
            out.update(leaf.legs(InstrumentId.from_str(f"{name}.{venue}")))
    return frozenset(out)


def clocks_of(rule: str) -> tuple[str, ...]:
    """The clocks this rule runs on, which the rule itself declares.

    **Replaces `TRADING_STRATEGIES_<INTERVAL>`.** A rule's clock is a measurement
    about the rule - `five-minute-surprise-is-a-different-rule`, where 5m doubled
    the cost and the coin twin was identical - so it belongs beside the rule and
    not in an environment variable, where it could not be reviewed with the code it
    describes and where two stale entries named a retired rule for five days.

    An unknown rule has no clocks rather than every clock: a name that is not a
    rule should trade nothing.
    """
    leaf = _leaves.BY_RULE.get(rule)
    if not leaf:
        return ()
    # Deduped and order-preserving: a clock named twice is one desk, not a
    # collision between two desks with the same strategy id.
    return tuple(dict.fromkeys(leaf.clocks))


def intervals() -> tuple[str, ...]:
    """Every clock some enabled rule runs on, coarsest-stable order.

    **Derived now, not configured.** This read `TRADING_INTERVALS`, which was a
    second place to say what the rules already know and could disagree with them:
    a clock in the variable that no rule ran built nothing, and a rule whose clock
    was missing from it silently did not trade. The rules are the single source,
    so the two cannot drift apart.

    Still a function and still ordered, because `_wanted` spends a budget in order
    and three call sites ask only whether more than one clock is in play.
    """
    seen = {clock for rule in rules() for clock in clocks_of(rule)}
    return tuple(sorted(seen, key=lambda name: SECONDS.get(name, 0)))


#: The clock every cost here is quoted against. 46 desks at this interval took
#: the fold to 1.429 of tis's 1.5-core quota, which is the measurement
#: `PER_CORE` is set from, so it is the natural unit for one desk's cost.
BASE_INTERVAL = "15m"


def cost_of(interval: str) -> float:
    """What one desk on `interval` costs against `ceiling`, a 15m desk being 1.

    **A desk's recurring cost is a bar close.** `on_bar` runs the detectors,
    the gates and the proposal; between closes a desk is idle. So a 4h desk
    does that work **once for every sixteen** a 15m desk does, and charging the
    two the same is what made the ceiling the wrong meter for a multi-interval
    deploy: counting desks would clip cheap ones to protect against a cost they
    do not impose.

    What this does **not** model: per-desk memory, and the quote poller, which
    is one per *symbol* rather than per desk and is bounded by
    `TRADING_SYMBOLS` instead of by this. See `PER_CORE`, which says the same
    thing about where the late-quote cost actually lives.

    An activity clock - `500tick` - has no span, so it is charged **full
    freight** rather than guessed at: a tick clock can close faster than any
    time bar, and the conservative reading is the one that cannot quietly
    overcommit the box.
    """
    span = SECONDS.get(interval.strip().lower(), 0.0)
    if span <= 0.0:
        return 1.0
    return SECONDS[BASE_INTERVAL] / span


#: How an interval is written as a Nautilus bar specification.
SPECS: dict[str, str] = {
    "1m": "1-MINUTE",
    "3m": "3-MINUTE",
    "5m": "5-MINUTE",
    "15m": "15-MINUTE",
    "30m": "30-MINUTE",
    "1h": "1-HOUR",
    "4h": "4-HOUR",
    "1d": "1-DAY",
}


#: The units in `SPECS`, which are the ones a venue can publish.
TIME_UNITS: frozenset[str] = frozenset(spec.split("-")[1] for spec in SPECS.values())

#: Activity clocks Nautilus will build, by the suffix a rule writes:
#: `clocks=("500tick",)` is a bar every 500 ticks.
CLOCKS: dict[str, str] = {"tick": "TICK"}

#: Activity clocks Nautilus will build and **this venue cannot feed**.
#:
#: Nautilus aggregates `VOLUME` and `VALUE` bars, and they are the clocks this
#: desk's own measurements favour - volume time absorbs 76% of what the Q clock
#: does, and still pays on top of it. They are refused anyway, because the
#: measurement was made on the lab's cached data and the live feed has no sizes
#: to build them from: `venues/mt5/data.py` records that an MT5 tick's trade
#: fields read **0 or a constant 5000**, which is why it publishes a `QuoteTick`
#: with a placeholder size and never a `TradeTick`.
#:
#: So a `VOLUME` bar of 500 here would be a 500-tick bar with a scale factor,
#: carrying the name of a clock that was measured somewhere else. That is worse
#: than not having it: the bars would arrive, the fold would run, and the result
#: would be read as the measured clock.
UNFED: dict[str, str] = {"vol": "VOLUME", "value": "VALUE"}

#: How the bars are built. Each rule declares its own; `external` by default.
SOURCES: tuple[str, ...] = ("external", "internal")


def spec_for(interval: str) -> str:
    """Nautilus's bar specification for the name a deploy writes.

    Either one of `SPECS`' seven time clocks, or `<count><clock>` for an
    activity clock - `500tick`. A count is accepted rather than tabulated, for
    the reason `statespace._seconds` gives about `3-MINUTE`: a step nobody has
    used yet should not need an edit here.
    """
    name = interval.strip().lower()
    found = SPECS.get(name)
    if found is not None:
        return found

    match = re.fullmatch(r"(\d+)(tick|vol|value)", name)
    if match is None:
        raise ValueError(
            f"{interval!r} is not an interval this node can subscribe to. "
            f"Known: {', '.join(SPECS)}, or a count and a clock - "
            f"{', '.join(f'500{clock}' for clock in CLOCKS)}."
        )
    count, clock = match.groups()
    if clock in UNFED:
        raise ValueError(
            f"{interval!r} asks for {UNFED[clock]} bars, which Nautilus will "
            f"build and this venue cannot feed: an MT5 tick's trade fields read "
            f"0 or a constant 5000, so there is no size to aggregate and a "
            f"{UNFED[clock]} bar would be a {count}-tick bar with a scale "
            f"factor. Use {count}tick, or a venue that publishes trade ticks."
        )
    return f"{count}-{CLOCKS[clock]}"


def source(rule: str | None = None) -> str:
    """Who builds the bars, which the rule demands.

    **Was `TRADING_BAR_SOURCE`: one setting for every rule on the node.** That
    could not express the thing it existed for - the feed is pushed for the
    symbols an EA is attached to and a 0.25s poll everywhere else - because it
    applied to the whole book at once. A rule that needs a complete tick stream
    now says so itself, and a rule that does not is unaffected by its saying it.

    No rule named, no declaration to read: `external`, the old default.
    """
    if rule is None:
        return "external"
    leaf = _leaves.BY_RULE.get(rule)
    asked = (leaf.source if leaf else "external").strip().lower()
    if asked not in SOURCES:
        raise ValueError(f"{rule} asks for bar source {asked!r}. One of: {', '.join(SOURCES)}.")
    return asked


def bar_type(symbol: str, venue: str, interval: str, *, aggregate: str | None = None) -> BarType:
    """The bar type a desk subscribes to, and who aggregates it.

    **`EXTERNAL` is still the default, and its old reason is now only half
    true.** It used to read: the venue aggregates, and an `INTERNAL` bar type
    would have Nautilus build bars from a *sampled* tick stream, which MT5's
    is. The EA changed that for part of the book - `MT5/ea/TillTickFeed.mq5`
    pushes from `OnTick`, which fires for every tick the terminal sees - but
    `OnTick` only fires for the symbol its chart is on, so the stream is
    complete where an EA is attached and still a 0.25s poll everywhere else.
    That is a per-feed property, so it is a switch and not a new default: a
    rule that knows its feed is pushed declares `source="internal"` on its leaf.

    **An internal bar type is `MID`, never `LAST`, and this is the detail that
    would make the whole thing silently inert.** Checked in Nautilus's
    `data/engine.pyx`: `_subscribe_bar_aggregator` subscribes to **trade
    ticks** when an internally aggregated bar type's price type is `LAST`, and
    to quote ticks for anything else. The MT5 venue publishes `QuoteTick`
    and never a `TradeTick`, so `LAST-INTERNAL` would subscribe to a stream
    nothing produces: no bars, no error, a desk that is subscribed and inert.
    `MID` is therefore chosen here rather than left to configuration. A venue
    that does publish trade ticks would want `LAST`, and that belongs with
    that venue's kind in `venues/_resolve.py` when one has a client.

    An activity clock forces internal whatever the setting says, because no
    venue publishes one. That cannot surprise a deploy: nothing but this
    function can produce an activity clock in the first place.
    """
    spec = spec_for(interval)
    chosen = aggregate or source()
    if chosen not in SOURCES:
        raise ValueError(f"{chosen!r} is not a bar source. One of: {', '.join(SOURCES)}.")
    if spec.split("-")[1] not in TIME_UNITS:
        chosen = "internal"
    if chosen == "internal":
        return BarType.from_str(f"{symbol}.{venue}-{spec}-MID-INTERNAL")
    return BarType.from_str(f"{symbol}.{venue}-{spec}-LAST-EXTERNAL")


def ceiling(budget: sizing.Budget | None = None) -> int:
    """How many strategies this machine will carry.

    Zero on the trading host for a *backtest*, and never zero here: a live node
    with no strategies is a node that reports up and trades nothing. So this
    floors at one and says so in the log when it has had to clip.
    """
    # **`cores_seen`, because `Budget` has no `cores`.** The old expression
    # read `.cores` off the budget when one was passed, so `ceiling(budget)`
    # raised `AttributeError` - and nothing had ever passed one, so the branch
    # was dead until `build_all` needed to spend one budget across venues.
    #
    # `cores_seen` and not `workers`: `workers` reserves a core for the
    # service and is the more conservative number - 7 against 8 on this box,
    # 56 desks against 64 - but it is a different ceiling from the one every
    # existing deploy runs, and changing that silently is not a bug fix. Worth
    # revisiting against `tis-research-jobs-starve-the-service`, where tis has
    # two cores and a research job starving the desk is a measured outcome.
    #: **The quota, not the core count.** `cores_seen` and `cores()` both come
    #: from `sched_getaffinity`, which reflects `--cpuset-cpus` and not
    #: `--cpus`: tis reports 2 cores against a 1.5-core quota, so this read 48
    #: where the box allows 36. Measured 2026-11-06, 46 desks took the
    #: fifteen-minute fold to **1.429 of 1.5 cores** and the container was
    #: throttled 55 times in fourteen minutes - so the overstatement was not
    #: theoretical, it was already costing CPU at every bar close.
    seen = float(budget.cores_seen) if budget else sizing.cpu_budget()
    quota = sizing.cpu_quota()
    cores = min(seen, quota) if quota and quota > 0 else seen
    # Read here rather than at import, so a test can move it and a deploy does
    # not depend on import order.
    return max(1, int(cores * max(1, whole("TRADING_DESKS_PER_CORE", PER_CORE))))


#: Longest client order id each venue kind accepts. Bybit's `orderLinkId` takes 45 (170003
#: past it) and Binance's `newClientOrderId` 36 (-1100 "Illegal characters"); a tagged id
#: runs to 51, so desks on these venues use 36-character uuids instead.
ORDER_ID_LIMIT: dict[str, int] = {"bybit": 45, "binance": 36}


def _config_for(
    leaf: _leaves.Leaf,
    venue: str,
    symbol: str,
    interval: str,
    qualify: bool,
) -> dict[str, object]:
    """The fields this layer fills, filtered to the ones this rule declares.

    Shared by `build` and `importable` so a backtest and a live node cannot
    configure the same desk differently. Only the tag is set of the two
    identity fields: Nautilus derives `strategy_id` as `ClassName-tag`.
    """
    fields = leaf.fields()
    out: dict[str, object] = {
        "order_id_tag": _tag(
            leaf.tag,
            symbol,
            venue if qualify else None,
            interval if interval != BASE_INTERVAL else None,
        ),
        "instrument_id": InstrumentId.from_str(f"{symbol}.{venue}"),
    }
    if venue_kind(venue) in ORDER_ID_LIMIT:
        out["use_uuid_client_order_ids"] = True
    if "bar_type" in fields:
        out["bar_type"] = bar_type(symbol, venue, interval, aggregate=leaf.source)
    if "trade_size" in fields:
        out["trade_size"] = TRADE_SIZE
    if "perp_instrument_id" in fields and (home := perp_home(venue)):
        out["perp_instrument_id"] = InstrumentId.from_str(f"{symbol}{home[1]}.{home[0]}")
    if leaf.rule == ARB:
        out.update({k: v for k, v in arb_fields().items() if k in fields})
    if leaf.rule == LISTING:
        found = listing_settings()
        out.update({"sleeve": found.sleeve, "venues": found.venues})
    return out


def listing_venues() -> tuple[str, ...]:
    """The venues `upbit_listing` may trade, which load every perp: its coins are not known
    until Upbit lists them."""
    return listing_settings().venues if LISTING in rules() else ()


ARB = "graph_arb"
LISTING = "upbit_listing"

#: `TRADING_ARB_<FIELD>` to the `GraphArbConfig` field it fills, and how it is read.
ARB_ENV: dict[str, tuple[str, Any]] = {
    "MARKETS": ("markets", _names),
    "HOMES": ("homes", _names),
    "FIRE": ("fire", lambda v: v.strip().lower() in ("1", "true", "yes", "on")),
    "MAX_LEGS": ("max_legs", int),
    "MIN_EDGE": ("min_edge", float),
    "FEES": ("fees", _names),
    "MAX_NOTIONAL": ("max_cycle_notional", float),
    "DAILY_LOSS": ("daily_loss", float),
    "STALE_MS": ("stale_ms", int),
    "LATENCY_BUDGET_MS": ("latency_budget_ms", int),
    "BANDS": ("bands", str),
    "UNLINK": ("unlinked", _names),
    "LINK_VENUES": ("link_venues", lambda v: v.strip().lower() in ("1", "true", "yes", "on")),
}


def arb_fields() -> dict[str, object]:
    """The `graph_arb` desk's settings from `TRADING_ARB_*`; unset keeps the config default."""
    out: dict[str, object] = {}
    for suffix, (name, read) in ARB_ENV.items():
        raw = os.environ.get(f"TRADING_ARB_{suffix}")
        if raw is not None and raw.strip():
            out[name] = read(raw)
    return out


def arb_markets(venue: str) -> frozenset[InstrumentId]:
    """The `graph_arb` books on `venue`, which its client must load though no desk names them."""
    if ARB not in rules():
        return frozenset()
    markets = arb_fields().get("markets") or ()
    ids = (InstrumentId.from_str(str(m)) for m in markets)  # type: ignore[union-attr]
    return frozenset(i for i in ids if i.venue.value == venue)


def build(
    venue: str,
    *,
    budget: sizing.Budget | None = None,
    limit: float | None = None,
    qualify: bool = False,
) -> tuple[list[Strategy], list[str]]:
    """Every (rule, instrument, interval) this node runs, and what it clipped.

    Returns the strategies and the names of anything dropped for the ceiling,
    so the caller can say it out loud. **A set silently smaller than the one
    asked for is the shape of bug this desk has paid for repeatedly** - a
    min-events guard once dropped 141 of 146 feeds and made 0.9 sigma look like
    4.8 - so the drop is returned rather than logged here.
    """
    taken, clipped = _wanted(venue=venue, budget=budget, limit=limit)
    spread = len(intervals()) > 1
    built: list[Strategy] = []
    for rule, symbol, interval in taken:
        leaf = _leaves.BY_RULE[rule]
        config = _config_for(leaf, venue, symbol, interval, qualify)
        built.append(leaf.strategy(leaf.config(**config)))
    return built, [_dropped(desk, spread=spread) for desk in clipped]


def _wanted(
    *,
    venue: str | None = None,
    budget: sizing.Budget | None = None,
    limit: float | None = None,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """The (rule, instrument, interval) triples this machine will carry, and
    the ones it clipped.

    Shared by `build` and `importable` so the live node and a backtest cannot
    name different desks - see `importable` for why that matters more than it
    looks.
    """
    # **Instruments per rule, not one list for every rule.** `symbols_of` says
    # why: a rule whose premise *is* the instrument had no way to say so, and
    # took a clock of its own to be scoped by `TRADING_SYMBOLS_<INTERVAL>` -
    # which made a cost measurement carry a tradability fact.
    retired_knobs()
    cannot = unfed()
    wanted = [
        (rule, symbol, interval)
        for symbol in deployed(venue)
        for rule in rules()
        for interval in clocks_of(rule)
        if symbol in symbols_of(rule, venue) and rule not in cannot
    ]
    # **Interval innermost, so a clip drops whole symbols and never whole
    # timeframes.** The budget is spent in order, so whatever nesting this
    # uses decides what a full box loses. A symbol that is not traded is
    # visible in the returned list and in the log line; a timeframe missing
    # from every symbol would look exactly like the `intervals()[0]` bug this
    # change exists to fix, and would be found the same way - by nobody.
    cap = float(ceiling(budget)) if limit is None else float(limit)
    # **A venue meters subscriptions and the ceiling meters cores**, so the second
    # budget is in the second unit: see `docs/stream-budget.md`. 0 is a venue that
    # does not meter them, and `streams.capacity` says which. The reserve comes off
    # first because `BasketExit` subscribes the deployed book whatever survives here.
    room = streams.capacity(venue or DEFAULT_VENUE)
    held = streams.reserve(deployed(venue), subscribed=streams.proposals(venue or DEFAULT_VENUE))
    left = max(0, room - held) if room else None
    taken: list[tuple[str, str, str]] = []
    opened: set[tuple[str, int]] = set()
    spent = 0.0
    for index, desk in enumerate(wanted):
        # **Whole symbols, because the cost is per `(symbol, clock)` pair.** Stopping
        # at the first desk that will not fit would take a timeframe out of every
        # symbol, which is the shape the nesting above exists to prevent - so a
        # symbol whose clocks do not all fit is not started at all.
        fresh = index == 0 or desk[1] != wanted[index - 1][1]
        if left is not None and fresh:
            mine = [d for d in wanted if d[1] == desk[1]]
            asked = streams.pairs(mine) - opened
            # **A position is a stream too, and it is taken at fill time.** Charging
            # the pairs alone admits a book the venue refuses later, which is how 13
            # open multipliers came to hold subscriptions no budget had reserved.
            held_open = streams.positions(venue or DEFAULT_VENUE, mine)
            if len(asked) + held_open > left:
                _LOG.warning(
                    f"{venue or DEFAULT_VENUE}: {len(wanted) - index} desk(s) clipped for "
                    f"the venue's stream capacity of {room}, not the machine's ceiling - "
                    f"{held} of it is held for the {len(deployed(venue))} deployed "
                    f"instrument(s), and {desk[1]} needs {len(asked) + held_open} more "
                    f"({len(asked)} candle, {held_open} position) than the {left} left"
                )
                return taken, list(wanted[index:])
            opened |= asked
            left -= len(asked) + held_open
        cost = cost_of(desk[2])
        if spent + cost > cap:
            return taken, list(wanted[index:])
        spent += cost
        taken.append(desk)
    return taken, []


def _dropped(desk: tuple[str, str, str], *, spread: bool) -> str:
    """One clipped desk, as a name an operator can match against their config.

    **The interval appears only where there is more than one**, exactly as
    `_tag` appends the venue only on a multi-venue deploy. A single-interval
    deploy's clip list is therefore byte-identical to what it printed before
    intervals fanned out, which is the property that makes this change
    reviewable: a log line that moved would have to be read to find out
    whether anything else did.
    """
    rule, symbol, interval = desk
    name = f"{rule}/{symbol}"
    return f"{name}/{interval}" if spread else name


def _tag(
    tag: str,
    symbol: str,
    venue: str | None = None,
    interval: str | None = None,
) -> str:
    """A short, stable, unique tag for one desk.

    Stable so that a restart reclaims its own orders. The tag is not itself
    what Nautilus matches an external order on - `get_tag()` is read in four
    places and all of them are in `generators.pyx` - but it composes the
    `strategy_id`, and the cache indexes every order, fill and position by
    that, so a tag that changed between runs would orphan what the previous
    run left open just the same. Hence derived from the three names rather
    than from a counter or a uuid - a counter renumbers when the config
    changes, which is the same positional bug `DEFAULT_MAGIC` had.

    **No hyphen inside the tag, and that is the whole reason for the `_`.**
    `StrategyId.get_tag()` returns only the text after the **last** hyphen,
    and the order-id generators namespace on that alone. With `-` separators
    `EdgeEntry-EURUSD-E270` and `EdgeEntry-GBPUSD-E270` are two desks whose
    ids share one namespace: each holds its own `OrderFactory` whose counter
    starts from its own cached count, so both call their first bracket `-1`,
    the datetime tag resolves only to the second, and two desks proposing on
    one bar close emit byte-identical ids. The second is denied `duplicate
    OrderListId` and `_deny_order_list` denies every leg, which is the three
    refusals and nine denials seen on 2026-11-05. Venue-qualified it was
    worse: the tag ended in the venue, so every desk on it shared one
    namespace. A distinct `strategy_id` was never the property that mattered.

    **`crc32` and not `hash`.** The first version used `abs(hash(rule))`, and
    Python randomises `hash` of a `str` per process unless `PYTHONHASHSEED` is
    fixed - three runs gave 619, 480 and 849 for the same rule. A tag derived
    from it changes on every restart, which orphans every open order: the exact
    failure the paragraph above says must not happen, written two lines under
    it. `crc32` is a checksum rather than a hash and is stable by definition.

    **`venue` is appended only when it is needed**, and that asymmetry is
    deliberate. One symbol on two venues is two desks, and they collided:
    Nautilus refused the second with `Already registered a strategy with ID
    EdgeEntry-EURUSD-E270`, because the tag named the symbol and not where it
    traded. Appending the venue unconditionally would be tidier and would
    change every existing desk's `strategy_id` once - which is precisely what
    the paragraph above says must not happen, since on the next restart
    Nautilus would no longer recognise its own open orders.

    So a single-venue deploy keeps byte-identical tags and a multi-venue one
    qualifies them. The condition is the deploy's own config rather than
    anything that varies at runtime, so it is stable across restarts, which is
    the property that actually matters.

    **`interval` is appended for the same reason and on a stricter rule.** One
    symbol on four timeframes is four desks, and without it they are four desks
    with one tag: Nautilus refuses the second with `Already registered a
    strategy with ID`, and the ones it did register share an order-id
    namespace, which is the duplicate-`OrderListId` denial above with a clock
    instead of a venue.

    The caller passes `None` for `BASE_INTERVAL` and the name for every other
    clock, so **a 15m desk keeps the bare tag whatever else is deployed
    alongside it**. Suffixing by "is there more than one interval" would have
    been the obvious rule and is the wrong one: moving from `15m` to
    `15m,1h,4h` would then rename the 15m desk, and the paragraph above is
    about what renaming a desk with an open book costs. Keyed on the clock
    itself the decision does not depend on what else is in the list, so adding
    or removing a timeframe never disturbs the desks already running.

    No hyphen is introduced by either suffix - `get_tag()` reads only the text
    after the **last** hyphen - because no interval name or venue name contains
    one. `15m` and `4h` are safe; a name that was not would have to be joined
    with `_` here just as these are.

    **A symbol's own hyphen is joined with `_` for the same reason:** with it,
    `PUMPUSDT-SPOT` leaves `SPOT_BND_5m_BYBIT`, one id space for every coin's 5m
    `bands`. Symbols with no hyphen keep their tag byte for byte.
    """
    short = f"{symbol.replace('-', '_')}_{tag}"
    if interval:
        short = f"{short}_{interval}"
    return f"{short}_{venue}" if venue else short


def build_all(
    names: tuple[str, ...] | None = None,
    *,
    budget: sizing.Budget | None = None,
    qualify: bool | None = None,
) -> tuple[list[Strategy], list[str]]:
    """Every desk on every venue, sharing one ceiling.

    `qualify` defaults to more than one venue in `names`; a caller leaving a refused
    venue out passes the configured count, or the survivors' desk ids would change.

    **The ceiling is a property of the machine, not of a venue.** Built per
    venue it would multiply: two venues at `PER_CORE` x cores each is twice
    the fold on the same two cores, and `tis-research-jobs-starve-the-service`
    is what that costs - a node that cannot keep up with its feed has late
    quotes, and a late quote is the one input every gate trusts. So the budget
    is computed once and spent down across venues in order.

    The venues are taken in the order they are named, so a deploy that cares
    which one survives a clip says so by ordering `TRADING_VENUES` - and the
    clipped names are returned carrying their venue, because a set silently
    smaller than the one asked for is the shape of bug this desk has paid for
    repeatedly.
    """
    budget = budget or sizing.measure()
    wanted = names or venues()
    left = float(ceiling(budget))
    built: list[Strategy] = []
    dropped: list[str] = []
    for venue in wanted:
        # Qualified by venue only where there is more than one - see `_tag`.
        some, clipped = build(
            venue,
            budget=budget,
            limit=max(0.0, left),
            qualify=len(wanted) > 1 if qualify is None else qualify,
        )
        built.extend(some)
        dropped.extend(f"{venue}:{name}" for name in clipped)
        # **The weight spent, not the number of desks.** A 4h desk costs
        # `cost_of` 0.0625, so subtracting a count here would charge the second
        # venue sixteen times what the first one actually used and clip it for
        # a load nothing is carrying.
        left -= _spend(some)
    return built, dropped


def _spend(built: Sequence[Strategy]) -> float:
    """What these desks cost against the ceiling, in 15m-desk equivalents.

    Read off each desk's own `bar_type` through `timeframes.seconds_of` rather
    than recomputed from the interval names: that parser is the one the desks
    themselves order their clocks with, and it already handles the two shapes a
    second derivation gets wrong - a composite bar type naming its aggregation
    source after an `@`, and a symbol containing a hyphen. A bar type it cannot
    place reads 0.0 and is charged full freight, the same way `cost_of` treats
    an activity clock.
    """
    from till_infinity.facts.timeframes import seconds_of

    total = 0.0
    for strategy in built:
        found = getattr(getattr(strategy, "config", None), "bar_type", None)
        span = seconds_of(found) if found is not None else 0.0
        total += SECONDS[BASE_INTERVAL] / span if span > 0.0 else 1.0
    return total


def basket_families(rules: Sequence[str]) -> tuple[str, ...]:
    """The strategy class names `BasketExit` judges, from rule names; raises on a rule that
    is unknown, hedged or a market maker, since none of those carries a stop."""
    found = []
    for rule in rules:
        leaf = _leaves.BY_RULE.get(rule)
        if leaf is None:
            raise ValueError(f"TRADING_BASKET_RULES names {rule!r}, not a rule")
        cls = leaf.strategy
        if getattr(cls, "HEDGED", False) or cls.__module__.startswith(_MM_PACKAGE):
            raise ValueError(f"TRADING_BASKET_RULES names {rule!r}, which holds no stop")
        found.append(cls.__name__)
    return tuple(found)


_MM_PACKAGE = "till_infinity.strategies.mm."


def actors_all(names: tuple[str, ...] | None = None) -> list[Actor]:
    """The per-venue actors, for every venue.

    `BasketExit` is per venue because a basket is judged against one venue's
    quotes, and `judge(positions, price_of)` needs a pricer that can price
    every position it is given.
    """
    found: list[Actor] = []
    for venue in names or venues():
        found.extend(actors(venue))
    return found


def actors(venue: str) -> list[Actor]:
    """The actors a node runs beside its strategies.

    `BasketExit` is here rather than among the strategies because its whole
    subject is *other strategies'* positions - see `strategies/basket.py`.
    `StatespaceActor` is added by the caller where it is configured, because it
    needs its own bar types and a node may run it without trading.
    """
    # **`component_id` per venue, or the second one is refused.** Nautilus
    # requires actor ids to be unique in a trader, so two venues both adding
    # a `BasketExit` raise `Already registered an actor with ID BasketExit`.
    # Found by building a two-venue node rather than by reading, which is the
    # argument for building one.
    # The envelope is projected here, where `Settings` already is, because
    # `risk` may not import a strategy package to fetch it for itself. The
    # import is above the use and not below it: the function already had a
    # lazy one further down, and reading `Settings` before that line binds it
    # is a NameError at runtime that no lint sees.
    from till_infinity.node.config import Settings

    settings = Settings.from_env()
    envelope = settings.envelope()
    families = basket_families(settings.basket_rules)
    carried = {symbol for _, symbol, _ in _wanted(venue=venue)[0]}
    traded = [symbol for symbol in deployed(venue) if symbol in carried]
    idle = [symbol for symbol in deployed(venue) if symbol not in carried]
    found: list[Actor] = [
        BasketExit(
            BasketConfig(
                venue=venue,
                envelope=envelope,
                # The book it judges, so `_last_price` has a quote to read: what a
                # desk trades from the start, the rest of `deployed` once held.
                instruments=tuple(f"{symbol}.{venue}" for symbol in traded),
                watched=tuple(f"{symbol}.{venue}" for symbol in idle),
                take_sigma=float(os.environ.get("TRADING_BASKET_TAKE_SIGMA", "0") or 0),
                stop_sigma=float(os.environ.get("TRADING_BASKET_STOP_SIGMA", "0") or 0),
                cap_spreads=float(os.environ.get("TRADING_BASKET_CAP_SPREADS", "2") or 2),
                families=families,
                component_id=f"BasketExit-{venue}",
            )
        )
    ]
    # **Only where the limit is set**, like the screen and the calendar: at
    # zero `Guard.daily_loss_limit` is zero and the halt can never raise, so
    # an unconfigured node would subscribe and persist for nothing. With it
    # set, this is the only thing that reads `daily_loss_fraction` at all.
    if envelope.daily_loss_fraction > 0:
        from till_infinity.risk.day import DayConfig, DayGuard

        found.append(
            DayGuard(DayConfig(venue=venue, envelope=envelope, component_id=f"DayGuard-{venue}"))
        )
    # **Only where a limit is set**, for the same reason the screen and the
    # calendar are conditional: both of the monitor's rules are off at zero, so
    # an unconfigured node would be scanning the book every half minute to
    # decide nothing. The reverse case is safe and unlike the screen's - with a
    # limit set and no breach it closes nothing and records what it saw.
    watch = Settings.from_env().watch()
    if watch.watching:
        from till_infinity.risk.holdings import BookConfig, BookWatch

        found.append(
            BookWatch(
                BookConfig(
                    venue=venue,
                    watch=watch,
                    feeds=feeds_for(venue),
                    component_id=f"BookWatch-{venue}",
                )
            )
        )
    # **Only where a desk would read it.** `Desk._volatile_enough` is off
    # unless `TRADING_VOLATILE_ONLY` is set, and an unread ranking is a timer
    # and a bar subscription per instrument for nothing. The reverse case -
    # the gate on with no screener - refuses every trade, which is why the
    # gate treats a missing ranking as a refusal and says so rather than
    # admitting the quiet book.
    from till_infinity.node.config import Settings

    if Settings.from_env().volatile_only:
        from till_infinity.risk.screening import ScreenConfig, VolatileScreen

        # **Exactly the bars some desk reads, and nothing else.** This was a
        # product of every clock and every symbol, so it subscribed the screen
        # to bars no rule had asked for. The desks are the demand.
        bars = tuple(
            sorted(
                {
                    str(bar_type(symbol, venue, interval, aggregate=source(rule)))
                    for rule, symbol, interval in _wanted(venue=venue)[0]
                    if _reads_bars(rule)
                }
            )
        )
        found.append(
            VolatileScreen(ScreenConfig(bar_types=bars, component_id=f"VolatileScreen-{venue}"))
        )
    if bars := _vol_state_bars(venue):
        from till_infinity.risk.volstate import VolatilityState, VolStateConfig

        found.append(
            VolatilityState(
                VolStateConfig(
                    bar_types=bars, component_id=f"VolatilityState-{venue}", **_state_reads()
                )
            )
        )
    # **Only where a desk would read it.** `TRADING_WEEKEND_FLAT_S` is off by
    # default and an unpublished calendar costs a timer and a bar subscription
    # per instrument. The reverse case is safe here and is *not* symmetric with
    # the screen's: a missing calendar leaves `_closing_soon` answering `None`,
    # which the whole feature reads as "do nothing", so the gate is off rather
    # than refusing everything. `calendar.py` says why `None` must never mean
    # "closing now".
    if Settings.from_env().weekend_flat > 0:
        from till_infinity.risk.calendar import CalendarConfig, SessionCalendar

        # **One interval per symbol, the coarsest.** A trading week is the
        # same week whichever bar size observes it, and the coarsest covers
        # three weeks in the fewest bars: 2,016 at 15m against 6,048 at 5m.
        # Subscribing to every configured interval would have sent 62
        # three-week history requests at the terminal that is also serving the
        # live desk, for no extra information.
        # `utils.intervals.SECONDS` and **not** `timeframes.seconds_of`, which
        # takes a `BarType` and answers 0.0 for a bare name - so it ranked
        # every interval equally and picked the first.
        from till_infinity.utils.intervals import SECONDS

        readers = [(r, s, i) for r, s, i in _wanted(venue=venue)[0] if _reads_bars(r)]
        clocks = {i for _, _, i in readers} or set(intervals())
        coarsest = max(clocks, key=lambda name: SECONDS.get(name, 0.0))
        learn = tuple(sorted({str(bar_type(symbol, venue, coarsest)) for _, symbol, _ in readers}))
        found.append(
            SessionCalendar(
                CalendarConfig(bar_types=learn, component_id=f"SessionCalendar-{venue}")
            )
        )
    # **Only where a desk would read it**, for the same reason: `_floor_stop`
    # consults the calendar only under `TRADING_RELEASE_BAND`, and an unread
    # publisher is a sqlite open every half hour for nothing.
    #
    # The reverse case is **not** symmetric with the screen's. A missing
    # ranking makes `_volatile_enough` refuse, because a rule whose premise is
    # "only the loud ones" has no fallback book; a missing calendar makes the
    # band size exactly as it did without one. Widening on a print is an
    # improvement on a stop, never a precondition for taking the trade.
    if Settings.from_env().release_band or _state_reads()["calendar"]:
        from till_infinity.risk.releasing import ReleaseConfig, ReleaseWatch

        found.append(ReleaseWatch(ReleaseConfig(component_id=f"ReleaseWatch-{venue}")))
    if scan_sets(venue):
        from till_infinity.node.universe import scan_config
        from till_infinity.risk.universe.scanner import UniverseScanner

        found.extend(UniverseScanner(scan_config(venue, kind)) for kind in scan_sets(venue))
    if waiting := screened(venue):
        found.append(screener(venue, waiting))
    return found


def screener(venue: str, rules: tuple[str, ...]) -> Actor:
    """The main scan's screener, on the bar type `for_symbol` gives these rules' desks."""
    from till_infinity.strategies.nfi._screener import Screener, ScreenerConfig

    probe = {
        bar_type("PROBE", venue, interval, aggregate=_leaves.BY_RULE[rule].source)
        for rule in rules
        for interval in clocks_of(rule)
    }
    if len(probe) != 1:
        raise ValueError(f"screened rules {rules} read {len(probe)} bar types; one frame needs one")
    (one,) = probe
    from till_infinity.node.universe import scan_config

    scan = scan_config(venue)
    return Screener(
        ScreenerConfig(
            venue=venue,
            rules=rules,
            bar_spec=str(one.spec),
            source=one.aggregation_source.name,
            kind=scan.kind,
            base_url=scan.base_url,
            component_id=f"NfiScreener-{venue}",
        )
    )


def strategy_name(config: ImportableStrategyConfig) -> str:
    """The `StrategyId` Nautilus will assign this config, as a string.

    **The join between a measurement and a promotion.** `LadderActor` counts
    a candidate's episodes with `Cache.positions_closed(strategy_id=...)`, so
    a candidate delivered under any other name is one the loop can never find
    a sample for: held for want of episodes while the strategy it names
    trades beside it.

    Derived from the importable config, not from `(rule, symbol)`, so
    the name cannot disagree with the one the kernel assigns. Nautilus
    composes it from the class name and the order id tag; a test holds that
    against a real strategy's own `id` rather than against this docstring.
    """
    leaf_class = config.strategy_path.rsplit(":", 1)[-1]
    tag = (config.config or {}).get("order_id_tag", "")
    return f"{leaf_class}-{tag}" if tag else leaf_class


def importable(
    venue: str,
    *,
    budget: sizing.Budget | None = None,
    limit: float | None = None,
    qualify: bool = False,
) -> tuple[list[ImportableStrategyConfig], list[str]]:
    """The same desks, as the importable configs a `BacktestNode` takes.

    **The same function would have been two, and they would have drifted.**
    `BacktestRunConfig` is serialisable, so it holds `strategy_path` and a
    config dict rather than an instance - a different shape from what
    `TradingNode.trader.add_strategy` wants. Building the two sets from two
    pieces of code is how a backtest comes to measure a desk that is not the
    one deployed, which is the single failure this whole move is for: an edge
    with good fills and -98%, a 0.6365 that was overlapping touches, a
    directional AUC of 0.79 that collapsed to 0.51 - every one of them the
    thing that measured and the thing that traded not being the same thing.

    So `build` and this share `_wanted`, and a test asserts the two sets name
    the same desks.
    """
    taken, clipped = _wanted(venue=venue, budget=budget, limit=limit)
    spread = len(intervals()) > 1
    out: list[ImportableStrategyConfig] = []
    for rule, symbol, interval in taken:
        leaf = _leaves.BY_RULE[rule]
        config = _config_for(leaf, venue, symbol, interval, qualify)
        out.append(
            ImportableStrategyConfig(
                strategy_path=leaf.path,
                config_path=leaf.config_path,
                config={
                    key: str(value) if key != "trade_size" else value
                    for key, value in config.items()
                },
            )
        )
    return out, [_dropped(desk, spread=spread) for desk in clipped]


def _reads_bars(rule: str) -> bool:
    """A rule with a `bar_type`. One without (`deriv_binary` prices quotes) must not make
    the screen or the calendar subscribe bars for it: each is a stream against a venue's
    cap (Deriv: 50 a connection), and nothing reads them."""
    return "bar_type" in _leaves.BY_RULE[rule].fields()


def _state_reads() -> dict[str, bool]:
    """Whether some rule reads the cost or the calendar state, so the state actor
    subscribes quotes or holds the calendar, and `ReleaseWatch` publishes it."""
    from till_infinity.risk.statescore import reads_calendar, reads_quotes

    return {
        "quotes": any(reads_quotes(rule) for rule in rules()),
        "calendar": any(reads_calendar(rule) for rule in rules()),
    }


def data_client(venue: str) -> Any:
    """The venue's data config; one that can price its commission does so only when some
    rule reads the cost state, the same test that has the state actor subscribe quotes."""
    from till_infinity import venues

    config = _loading_all(venue, venues.for_venue(venue)[0])
    fields = getattr(config, "__struct_fields__", ())
    if "commission_probe" not in fields:
        return config
    given = {name: getattr(config, name) for name in fields}
    return type(config)(**{**given, "commission_probe": _state_reads()["quotes"]})


def exec_client(venue: str) -> Any:
    """The venue's execution config, loading every instrument where the universe scans."""
    from till_infinity import venues

    return _loading_all(venue, venues.for_venue(venue)[1])


def _loading_all(venue: str, config: Any) -> Any:
    """`config` with every instrument loaded at connect, where `venue` scans its universe.

    A desk added at runtime needs its instrument already in the cache, and the
    exchange adapters load at connect (and reload hourly) what this names; adding
    instruments later would mean reaching into the client. One request on Bybit spot.
    """
    fields = getattr(config, "__struct_fields__", ())
    if "instrument_provider" not in fields:
        return config
    from nautilus_trader.config import InstrumentProviderConfig

    given = {name: getattr(config, name) for name in fields}
    arb = arb_markets(venue)
    if scan_sets(venue) or _screens_its_own(venue) or venue.upper() in listing_venues():
        provider = InstrumentProviderConfig(load_all=True)
    elif _loads_nothing(config) or (arb and _adapter(config) and not _loads_everything(config)):
        # Nautilus's exchange adapters load nothing unless told: a desk would find no instrument.
        ids = frozenset(InstrumentId.from_str(f"{name}.{venue}") for name in deployed(venue))
        ids |= legs(venue)
        ids |= arb
        if config.instrument_provider.load_ids:
            ids |= frozenset(config.instrument_provider.load_ids)
        if not ids:
            return config
        provider = InstrumentProviderConfig(load_ids=ids)
    else:
        return config
    return type(config)(**{**given, "instrument_provider": provider})


#: Rules that buy coins off their own screen, which no deploy list names.
OWN_SCREEN = ("room",)


def _screens_its_own(venue: str) -> bool:
    """A rule here, or on a venue whose perps trade here, buys coins no desk names: without
    every instrument its buys never leave."""
    return any(
        rule in OWN_SCREEN and any(s.startswith("BTCUSDT") for s in symbols_of(rule, v))
        for rule in rules()
        for v in (venue, *perps_for(venue))
    )


def _adapter(config: Any) -> bool:
    return type(config).__module__.startswith("nautilus_trader.adapters")


def _loads_everything(config: Any) -> bool:
    return bool(config.instrument_provider.load_all)


def _loads_nothing(config: Any) -> bool:
    """A Nautilus adapter config whose provider names no instrument; ours load their own."""
    if not type(config).__module__.startswith("nautilus_trader.adapters"):
        return False
    provider = config.instrument_provider
    return not provider.load_all and not provider.load_ids


def _vol_state_bars(venue: str) -> tuple[str, ...]:
    """The finest bar type per instrument some desk reads, or () when no rule names a
    state or sets state weights - then nothing reads one and the actor is not built."""
    from till_infinity.risk.statescore import weights_for
    from till_infinity.risk.volstate import selects

    asking = [rule for rule in rules() if selects(rule) or weights_for(rule)]
    if not asking:
        return ()
    for rule in asking:
        # Read in `submit_protected`; a rule entering another way ignores them.
        if "submit_protected" not in inspect.getsource(
            inspect.getmodule(_leaves.BY_RULE[rule].strategy)
        ):
            _LOG.warning(f"{rule} does not enter through submit_protected: its states are unread")
    finest: dict[str, tuple[float, str]] = {}
    for rule, symbol, interval in _wanted(venue=venue)[0]:
        span = SECONDS.get(interval, 0.0)
        if _reads_bars(rule) and span > 0 and span < finest.get(symbol, (math.inf, ""))[0]:
            finest[symbol] = (span, str(bar_type(symbol, venue, interval, aggregate=source(rule))))
    return tuple(sorted(spec for _, spec in finest.values()))


def importable_actors(venue: str) -> list[ImportableActorConfig]:
    """The actors, as importable configs.

    It was `BasketExit` alone, and that made the backtest path incapable of
    running three of the four decision rules. `statespace-surprise`, `-long`
    and `-short` all consume `statespace.proposals`, `StatespaceActor` is the
    only producer of it, and nothing registered that actor for a backtest. So
    a sweep over those rules completed, reported no orders and raised nothing:
    a consumer with no producer, where both sides look healthy. That exact
    shape has now hidden this topic three times.

    It is the failure the whole port argues against - the thing that measures
    and the thing that trades not being the same thing - so the condition is
    `STATESPACE_BARS`, read the same way `live._actors` reads it, and the
    bar types default to the desks' own interval on this venue's symbols
    rather than being left unset. An actor subscribed to nothing is a fold
    that never runs pretending to be a model that does, which is why the live
    node omits it when the variable is empty; here the symbols are known, so
    the sensible default is the bars the desks already subscribe to.
    """
    from till_infinity.node.config import Settings

    out = [
        ImportableActorConfig(
            actor_path=f"{BasketExit.__module__}:{BasketExit.__name__}",
            config_path=f"{BasketConfig.__module__}:{BasketConfig.__name__}",
            # The backtest path gets the same twenty-two numbers as the live
            # one, projected here because `risk` cannot reach `Settings`.
            config={"venue": venue, "envelope": Settings.from_env().envelope()},
        )
    ]

    if not flag("CACHE_STORE_OFF"):
        # **The same record the live node keeps, for the path that measures.**
        # Without it a backtest's orders and positions exist only inside the
        # run, so the counts `dispose_on_completion` zeroes are the only trace
        # a sweep leaves - and `dispose-zeroes-backtest-counts` is what happens
        # when that is all there is.
        #
        # **A separate file, and this is the part worth reading twice.**
        # `orders` and `positions` carry no `trader_id`, so a backtest writing
        # into the live file would put rows there that no column distinguishes
        # from traded ones - only `raw` would tell them apart.
        # `judge-the-desk-on-the-broker-not-the-journal` is about exactly this
        # class of mistake, where a magic off by one relabelled every strategy.
        # It also keeps the live desk's single write-ahead log single, which
        # `tests/test_one_database.py` defends on a two-core box.
        #
        # **A sweep should turn this off.** `CACHE_STORE_OFF=1` is the switch,
        # and a few thousand runs each writing every order they place is a
        # reason to use it: the file is per-box, not per-run.
        from pathlib import Path as _Path

        from till_infinity.node.persistence import CachePersister, PersisterConfig
        from till_infinity.utils import db as shared_db

        default = str(_Path(shared_db.DEFAULT_DB).with_suffix(".backtest.db"))
        out.append(
            ImportableActorConfig(
                actor_path=f"{CachePersister.__module__}:{CachePersister.__name__}",
                config_path=f"{PersisterConfig.__module__}:{PersisterConfig.__name__}",
                config={"path": os.environ.get("BACKTEST_CACHE_DB") or default},
            )
        )

    # The same condition as the live path's, and that is the whole point: a
    # monitor that can close a position in one and not the other would make the
    # thing that measures and the thing that trades two different books.
    if Settings.from_env().watch().watching:
        from till_infinity.risk.holdings import BookConfig, BookWatch

        out.append(
            ImportableActorConfig(
                actor_path=f"{BookWatch.__module__}:{BookWatch.__name__}",
                config_path=f"{BookConfig.__module__}:{BookConfig.__name__}",
                config={
                    "venue": venue,
                    "watch": Settings.from_env().watch(),
                    "feeds": feeds_for(venue),
                    "component_id": f"BookWatch-{venue}",
                },
            )
        )

    if bars := _vol_state_bars(venue):
        from till_infinity.risk.volstate import VolatilityState, VolStateConfig

        out.append(
            ImportableActorConfig(
                actor_path=f"{VolatilityState.__module__}:{VolatilityState.__name__}",
                config_path=f"{VolStateConfig.__module__}:{VolStateConfig.__name__}",
                config={
                    "bar_types": bars,
                    "component_id": f"VolatilityState-{venue}",
                    **_state_reads(),
                },
            )
        )

    if Settings.from_env().release_band or _state_reads()["calendar"]:
        from till_infinity.risk.releasing import ReleaseConfig, ReleaseWatch

        out.append(
            ImportableActorConfig(
                actor_path=f"{ReleaseWatch.__module__}:{ReleaseWatch.__name__}",
                config_path=f"{ReleaseConfig.__module__}:{ReleaseConfig.__name__}",
                config={"component_id": f"ReleaseWatch-{venue}"},
            )
        )
    # **The fold is retired**, and the branch that built its actor went with it
    # on 2026-12-11, taking `STATESPACE_BARS` and the bar list it fed with it.
    # The branch could only ever be skipped - no rule starts with "statespace"
    # since those rules were retired - and the module it imported,
    # `till_infinity.statespace.actor`, no longer exists, so the one path that
    # reached the import would have raised rather than built anything.
    return out
