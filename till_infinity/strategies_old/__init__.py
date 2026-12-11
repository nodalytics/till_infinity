"""Trading: turning a published reading into a position, through Nautilus.

    prices ──▶ the engine's own feed ──▶ a rule ──▶ its Desk ──┬──▶ ExecutionEngine ──▶ MT5
                                                               ├──▶ alerts
                                                               └──▶ journal

    desks.proposals ──▶ every Desk

**A rule hands its reading to its own Desk, not to the bus.** The diagram used
to run `statespace ──▶ statespace.proposals ──▶ a Desk`, and both halves of
that are now wrong: the fold is retired to the research repository, and
`desks.proposals` has had no publisher since 2026-12-11. Every desk still
subscribes to it. `structure.py` and `volimpulse.py` say why they do not use
it - a reading on the shared bus reaches every other desk, each of which
counts it as `unwanted` - so the bus is kept for a producer that genuinely
serves more than one desk, and the rules that serve one call `on_data`.

The only part of this project that can lose money. Each leaf here **is** a
`nautilus_trader` `Strategy`, so the framework assigns it a `strategy_id` and
carries it on every order, fill and position - which is what retired the magic
number as an identifier, after off-by-one relabelled every strategy as its
neighbour.

Nothing here builds a node, and that is a boundary the suite enforces: a
docstring that so much as *writes* the import is a failing test, because
`strategies` sits below `node` and a cycle would make either one unusable
alone. The desks named by `TRADING_SYMBOLS` x `TRADING_ENTRIES` are started
from above:

```sh
python -m till_infinity.node.live
```

**Arming is not here any more, and this is the one thing to know when reading
this package.** It used to be: `service.py` picked `PaperBroker` unless
`TRADING_LIVE=1`, and that sentence sat in this docstring. `service.py` retired
on 2026-11-01 and the switch went with it, which left a node that registered
the execution client unconditionally - real orders from an environment that
used to paper-trade. The gate is now `node/live._arm`, which puts Nautilus's
`RiskEngine` in `HALTED` without `TRADING_LIVE=1`: it denies every trading
command except cancels, below the strategies and above the client, so nothing
a decision, an exit or a managed stop does can route around it. **A strategy
in this package may therefore assume it is allowed to try, and must not
assume its order went anywhere.**

**`sizing` and `affordable` left for `risk/` on 2026-11-01**, which is part of
why the table below is four rows shorter than the directory. Both answer account
questions - how many lots a risk budget buys, and whether the account survives
the smallest position an instrument permits - and neither reads a signal, so
neither was a strategy's business. They are not re-exported here either: a name
re-exported from two packages is a name whose owner nobody can tell.

**`guard` and `plans` followed them the same day**, which is the move
`risk/__init__.py` had written down as blocked. What unblocked it is
`Settings.envelope()` in `config.py`: the twenty-two numbers those two need,
projected into a frozen `risk.envelope.Envelope` and handed down as an
argument. `guard` also needed five methods of `context`, and takes a
structural protocol instead - so the context still answers the questions and
the import still points downhill. `Guard`, `Plan` and `PLANS` are gone from
the names below on the same rule as `sizing`.

What stayed, and why, is worth knowing before offering `risk/` anything else:
`sessions` and `spreads` are not risk at all. Tradable hours and what a round
trip costs are *inputs* to a decision, and neither can refuse anything on its
own.

The pieces, in dependency order:

| | |
|---|---|
| `config` | what to trade, on which terminal, and the magic the bridge stamps |
| `profile` | the numbers a decision runs on, and the helpers measured on them |
| `surprise` | the one registered decision: is this reading worth trading |
| `entries` | the three mechanisms that place it - at market, resting, on arrival |
| `exits` | the two mechanisms that hold it - the venue's bracket, or ours |
| `basket` | the one exit that is portfolio-wide, so an Actor rather than a strategy |
| `desk` | the gate sequence, in the order it is applied, and the journal reasons |
| `counterfactual` | what would have happened to the ones it refused |
| `floors` | pushing a target out until it pays for its own risk |
| `context` | what the rest of the system knows: the calendar, the venues, the regime |
| `book` | the levels seen so far, for the ones that trade toward a level |
| `sessions` | which hours a feed is worth trading in |
| `spreads` | what a round trip costs, in the units the decision uses |
| `manage` | moving a stop after the trade is on. Off by default |
| `turning` | the cycle reading as an entry, gated on its own record |
| `valuation` | asking what a thing is worth, rather than which way it goes |
| `report` | scoring the closed trades, and refusing to when there are too few |

`leaves` is not in the table and is not re-exported here, deliberately: it is
the one module that names every **(decision, exit, entry)** this node builds,
and it reaches into `statespace` for the two side decisions. Importing it from
here would put the whole statespace fold behind `import till_infinity.strategies_old`
for every caller, including the ones that only want `Settings`. `node/desks.py`
imports it directly, which is the only thing that needs it.
"""

from __future__ import annotations

from . import report

__all__ = [
    "BACKENDS",
    "DEFAULT_MAGIC",
    "DEFAULT_SYMBOLS",
    "HTTP",
    "INSTRUMENTS",
    "MAGIC_BAND",
    "MAGIC_ORDER",
    "NATIVE",
    "OPTIONAL_SYMBOLS",
    "PAPER",
    "RPYC",
    "SUFFIXES",
    "Account",
    "ArrivalEntry",
    "Book",
    "Context",
    "Desk",
    "DeskConfig",
    "EdgeEntry",
    "ExitMechanism",
    "Exits",
    "Fold",
    "Intent",
    "ManagedExit",
    "Move",
    "Order",
    "OrderResult",
    "Plan",
    "Position",
    "Priced",
    "Profile",
    "Protection",
    "Refusal",
    "Release",
    "Report",
    "RestingEntry",
    "Seen",
    "Settings",
    "Side",
    "Speeds",
    "Structure",
    "StructureEdge",
    "SymbolSpec",
    "Tick",
    "Trade",
    "TurnExit",
    "TurnOutcome",
    "TurnTally",
    "Valuation",
    "VenueExit",
    "Verdict",
    "advance",
    "feed_for",
    "magic_for",
    "ours",
    "price_it",
    "protection_for",
    "report",
    "resolve_symbols",
    "strategy_for",
]


#: Every name this package re-exports, and the module it comes from.
#:
#: **Nothing here is imported until it is asked for.** `node/api/data.py`
#: imports `strategies_old.report`, which runs this `__init__`, which used to
#: pull in the lot - so the dashboard loaded a trading desk, its sizing, its
#: exits and a venue adapter in order to render a report.
#:
#: The chain was not obvious. This file imported `structure`, which imports
#: `desk` for `guarded`, which imports `sizes`, which reaches
#: `adapters/mt5/symbols.py`. Deferring the modules that *looked* heavy left it
#: intact, because the weight arrived through a module that looked light. So
#: the rule is not "defer the heavy ones" - that needs a transitive closure
#: nobody will recompute when an edge is added - but **defer everything**,
#: which needs no such judgement and cannot be invalidated by a later edit.
#:
#: The weight was here before `SymbolSpec` moved to the adapter; what the move
#: added was an edge that `test_the_dashboard_imports_no_adapter_and_no_node`
#: checks, so a cost that had been invisible became a failure. PEP 562 keeps
#: the deferral invisible to callers: `__getattr__` fires on first attribute
#: access and caches into `globals()`.
#:
#: A name added to a submodule and re-exported here has to be added to this map
#: too, or it becomes an `AttributeError` at the moment of use.
#: `test_every_name_strategies_old_exports_can_be_reached` asks for every name
#: in `__all__`, so an omission fails in the suite rather than in production.
_DEFERRED: dict[str, str] = {
    "Account": "..facts.models",
    "ArrivalEntry": "entries",
    "BACKENDS": "config",
    "Book": "book",
    "Context": "context",
    "DEFAULT_MAGIC": "config",
    "DEFAULT_SYMBOLS": "config",
    "Desk": "desk",
    "DeskConfig": "desk",
    "EdgeEntry": "entries",
    "ExitMechanism": "exits",
    "Exits": "exits",
    "Fold": "structure",
    "HTTP": "config",
    "INSTRUMENTS": "config",
    "Intent": "..facts.models",
    "MAGIC_BAND": "config",
    "MAGIC_ORDER": "config",
    "ManagedExit": "exits",
    "Move": "manage",
    "NATIVE": "config",
    "OPTIONAL_SYMBOLS": "config",
    "Order": "..facts.models",
    "OrderResult": "..facts.models",
    "PAPER": "config",
    "Plan": "exits",
    "Position": "..facts.models",
    "Priced": "valuation",
    "Profile": "profile",
    "Protection": "exits",
    "RPYC": "config",
    "Refusal": "..facts.models",
    "Release": "context",
    "Report": "report",
    "RestingEntry": "entries",
    "SUFFIXES": "config",
    "Seen": "book",
    "Settings": "config",
    "Side": "..facts.models",
    "Speeds": "..indicators.momentum",
    "Structure": "structure",
    "StructureEdge": "structure",
    "SymbolSpec": "..adapters.mt5.symbols",
    "Tick": "..facts.models",
    "Trade": "report",
    "TurnExit": "turning",
    "TurnOutcome": "turning",
    "TurnTally": "turning",
    "Valuation": "valuation",
    "VenueExit": "exits",
    "Verdict": "..facts.models",
    "advance": "manage",
    "feed_for": "config",
    "magic_for": "config",
    "ours": "config",
    "price_it": "valuation",
    "protection_for": "exits",
    "resolve_symbols": "config",
    "strategy_for": "config",
}


def __getattr__(name: str):
    """Import a re-exported name on first use. See `_DEFERRED`."""
    where = _DEFERRED.get(name)
    if where is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module = import_module(where if where.startswith(".") else f".{where}", __package__)
    value = getattr(module, name)
    globals()[name] = value  # the next access is a plain lookup
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_DEFERRED))
