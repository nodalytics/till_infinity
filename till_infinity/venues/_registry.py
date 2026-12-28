"""Which client serves each venue this desk ships, as data rather than code.

**A package that is in no table can never load**, and that is not a tidiness
argument. `news/` is written, parsed, stored and tested, and no node has ever
registered it, so none of it has run; a rule in no roster cannot arm for the
same reason. Registering is what makes support real, and
`tests/test_venues.py::test_every_venue_package_on_disk_is_registered` is what
fails when a directory here is missing from `VENUES`.

**The classes are dotted strings, not imports**, which is the arrangement
`facts/books.py` argues for and has a sharper reason here: `venues/__init__.py`
runs on the way to *every* module beneath it, so importing `mt5` to build this
table would make `venues/mt5/symbols.py` cost a live execution client.
`venues/mt5/magic.py` records what that already cost once, and the dashboard's
import-graph test is what caught it. The strings are joined by a test rather
than by an import, so a path that rots fails there and not at a deploy.

**`node/` reads this and never a venue package.** The direction is
`node -> registry -> one venue`, so adding a venue is an entry here and nothing
above changes. `kind` is the name a deployment writes; `package` is the
directory; the rest are what a caller can actually pull through.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import Any


def _load(path: str) -> Any:
    """`module:attr`, imported now. Empty is `None`, for a half that is absent."""
    if not path:
        return None
    module, _, attr = path.partition(":")
    return getattr(import_module(module), attr)


@dataclass(frozen=True, slots=True)
class Venue:
    """One venue of ours: what a deployment calls it, and what serves it."""

    #: The name `TRADING_VENUE_KIND_<VENUE>` maps onto, lower-cased. Distinct
    #: from `venue` because a venue is a deployment's label and a kind is the
    #: code behind it - two MT5 accounts are two venues on one kind.
    kind: str
    #: The directory under `till_infinity/venues/` that implements it.
    package: str
    #: The venue label this kind answers to when nothing renames it.
    venue: str
    #: `module:Class` for the live data client factory.
    data: str
    #: `module:Class` for the live execution client factory, or "" for a feed
    #: that places no orders.
    execution: str = ""
    #: `module:function(venue) -> (data_config, exec_config)`, built from this
    #: deployment's own environment because these clients are ours.
    configs: str = ""
    #: `module:function(symbol) -> feed name`. A feed name is how `risk/` joins
    #: a holding to a leg, and the derivation is the venue's because the symbol
    #: spelling is - `risk/holdings.py` takes the mapping and never the
    #: function, for the layering reason its docstring records.
    symbols: str = ""

    #: `module:function(instrument) -> contract spec`, where the venue publishes
    #: one. **Most do not.** A perp venue states funding, not a swap table, so an
    #: empty path here means "this venue says nothing about overnight terms" -
    #: which a caller must not read as "nothing is owed".
    specs: str = ""

    #: Simultaneous data streams this venue serves, **0 meaning it does not meter
    #: them** - not that it serves none. The number is the venue's and not ours:
    #: `PER_SOCKET` was this side's guess and the refusal was the fact, so a pool's
    #: `at_capacity` stays the authority and this only stops the node asking.
    streams: int = 0

    #: `module:function(venue) -> str`, why this venue's order half cannot log in
    #: as configured, or "" - asked before any client is built, so the node refuses
    #: the venue by name rather than finding out from a failed connect.
    refuse: str = ""

    #: Venue labels this kind serves by name, with no `TRADING_VENUE_KIND_<VENUE>`.
    aliases: tuple[str, ...] = ()

    #: `module:function(venue, listed) -> (perp venue, perp suffix)`, where a venue's perps
    #: trade on another listed venue; empty means they trade on the venue itself, if anywhere.
    perps: str = ""

    def data_factory(self) -> Any:
        """The live data client factory class."""
        return _load(self.data)

    def exec_factory(self) -> Any:
        """The live execution client factory class, or `None` for a feed."""
        return _load(self.execution)

    def config_builder(self) -> Any:
        """`(venue) -> (data_config, exec_config)`, or `None`."""
        return _load(self.configs)

    def refuser(self) -> Any:
        """`(venue) -> reason`, or `None` where nothing is checked up front."""
        return _load(self.refuse) if self.refuse else None

    def spec_of(self) -> Any:
        """`(instrument) -> contract spec`, or `None` where this venue has none."""
        return _load(self.specs) if self.specs else None

    def perps_of(self) -> Any:
        """`(venue, listed) -> (perp venue, suffix)`, or `None`."""
        return _load(self.perps) if self.perps else None

    def feed_of(self) -> Any:
        """`(symbol) -> feed name`, this venue's own symbol derivation."""
        return _load(self.symbols)


MT5 = "mt5"

VENUES: tuple[Venue, ...] = (
    Venue(
        kind=MT5,
        package="mt5",
        venue="MT5",
        data="till_infinity.venues.mt5.factories:MT5LiveDataClientFactory",
        execution="till_infinity.venues.mt5.factories:MT5LiveExecClientFactory",
        configs="till_infinity.venues.mt5.settings:client_configs",
        symbols="till_infinity.venues.mt5.symbols:feed_of_symbol",
        specs="till_infinity.venues.mt5.symbols:spec_of",
    ),
    # **A feed and not a trading venue**, which is why it names no execution
    # half: it publishes `CalendarEvent` and `MacroObservation` and places no
    # orders. It is listed because being listed is the only way a node can
    # register it, and it has spent weeks being correct and unreachable.
    # **The only venue here whose client is ours.** Nautilus ships no Deriv
    # adapter, so `venues/deriv/` is a full one - 23 modules - where the six
    # exchanges below are a config and a feed name. It is here because the desk
    # reaches this broker through an MT5 terminal today, and that terminal is a
    # Wine build that stopped starting; see `metatrader-terminal#29`.
    #
    # **This is Deriv's own API, and it is not what `mt5` means.** The MT5
    # adapter is a client for any broker running an MT5 server, and Deriv is one
    # of several; treating `mt5` as Deriv's would make every other MT5 broker a
    # special case of this one. A deployment reaching Deriv through a terminal
    # names that account for the server it is, not for the venue it resembles.
    Venue(
        kind="deriv",
        package="deriv",
        venue="DERIV",
        data="till_infinity.venues.deriv.factories:DerivLiveDataClientFactory",
        execution="till_infinity.venues.deriv.factories:DerivLiveExecClientFactory",
        configs="till_infinity.venues.deriv.settings:client_configs",
        symbols="till_infinity.venues.deriv.symbols:feed_of_symbol",
        # 45 a socket across 4 sockets, refused at the 51st and **per connection**:
        # three data sockets carried 79 desks on 2026-12-15 where one refused 51.
        streams=180,
    ),
    # **Six exchanges, one shape.** Nautilus ships the client for each, so the
    # package beneath only holds what is ours: the environment into a config, and
    # the one spelling of a feed name. `_settings.network` is why all six take the
    # same three words - live, demo, testnet - where the adapters disagree.
    Venue(
        kind="binance",
        package="binance",
        venue="BINANCE",
        data="nautilus_trader.adapters.binance.factories:BinanceLiveDataClientFactory",
        execution="till_infinity.venues.binance.execution:WalletBinanceLiveExecClientFactory",
        configs="till_infinity.venues.binance.settings:client_configs",
        symbols="till_infinity.venues.binance.symbols:feed_of_symbol",
        refuse="till_infinity.venues.binance.settings:refusal",
        aliases=("BINANCEFUT",),
        perps="till_infinity.venues.binance.settings:perps_beside",
    ),
    Venue(
        kind="bybit",
        package="bybit",
        venue="BYBIT",
        data="nautilus_trader.adapters.bybit.factories:BybitLiveDataClientFactory",
        execution="till_infinity.venues.bybit.execution:SpotClosingBybitLiveExecClientFactory",
        configs="till_infinity.venues.bybit.settings:client_configs",
        symbols="till_infinity.venues.bybit.symbols:feed_of_symbol",
    ),
    Venue(
        kind="okx",
        package="okx",
        venue="OKX",
        data="nautilus_trader.adapters.okx.factories:OKXLiveDataClientFactory",
        execution="nautilus_trader.adapters.okx.factories:OKXLiveExecClientFactory",
        configs="till_infinity.venues.okx.settings:client_configs",
        symbols="till_infinity.venues.okx.symbols:feed_of_symbol",
    ),
    Venue(
        kind="kraken",
        package="kraken",
        venue="KRAKEN",
        data="nautilus_trader.adapters.kraken.factories:KrakenLiveDataClientFactory",
        execution="nautilus_trader.adapters.kraken.factories:KrakenLiveExecClientFactory",
        configs="till_infinity.venues.kraken.settings:client_configs",
        symbols="till_infinity.venues.kraken.symbols:feed_of_symbol",
    ),
    Venue(
        kind="hyperliquid",
        package="hyperliquid",
        venue="HYPERLIQUID",
        data="nautilus_trader.adapters.hyperliquid.factories:HyperliquidLiveDataClientFactory",
        execution="nautilus_trader.adapters.hyperliquid.factories:HyperliquidLiveExecClientFactory",
        configs="till_infinity.venues.hyperliquid.settings:client_configs",
        symbols="till_infinity.venues.hyperliquid.symbols:feed_of_symbol",
    ),
    Venue(
        kind="dydx",
        package="dydx",
        venue="DYDX",
        data="nautilus_trader.adapters.dydx.factories:DydxLiveDataClientFactory",
        execution="nautilus_trader.adapters.dydx.factories:DydxLiveExecClientFactory",
        configs="till_infinity.venues.dydx.settings:client_configs",
        symbols="till_infinity.venues.dydx.symbols:feed_of_symbol",
    ),
    Venue(
        kind="news",
        package="news",
        venue="NEWS",
        data="till_infinity.venues.news.factories:NewsLiveDataClientFactory",
        configs="till_infinity.venues.news.factories:client_configs",
    ),
)

#: By kind, for the lookup `_resolve.py` does.
BY_KIND: dict[str, Venue] = {venue.kind: venue for venue in VENUES}

#: Venue label to kind, for the names a row serves with no `TRADING_VENUE_KIND_<VENUE>`.
BY_ALIAS: dict[str, str] = {alias: venue.kind for venue in VENUES for alias in venue.aliases}

#: The kinds, in table order. `available()` names these beside every adapter
#: `nautilus_trader` ships.
KINDS: tuple[str, ...] = tuple(BY_KIND)

#: The venue a deployment gets when `TRADING_VENUES` names none, and **the one
#: home for that name**: a literal here and another in `node/desks.py` is how a
#: client keyed `MT5` comes to be asked for by a desk keyed `mt5`, and a client
#: that is never found is a node that subscribes to nothing.
DEFAULT: str = BY_KIND[MT5].venue

__all__ = ["BY_ALIAS", "BY_KIND", "DEFAULT", "KINDS", "MT5", "VENUES", "Venue"]
