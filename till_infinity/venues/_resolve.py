"""Which client factory a venue gets, so a node is not one broker's node.

`live.py` used to register `MT5LiveDataClientFactory` for every venue it
built, which made "multi-venue" mean "several MT5 accounts". It is a real
arrangement - a demo beside a live one, two brokers both on MT5 - but it is
not the question somebody asks when they say multi-venue.

**Nautilus ships an adapter per venue** and they all follow one naming
convention: a module under `nautilus_trader.adapters.<kind>` exporting
`<Name>LiveDataClientFactory`, `<Name>LiveExecClientFactory`,
`<Name>DataClientConfig` and `<Name>ExecClientConfig`. So this resolves them
**by shape rather than by a table of names**: the four classes are found by
what they are called, not by a mapping somebody has to extend. Adding Binance
is then a value in `TRADING_VENUES`, not a code change, and the ones shipped
include `binance`, `bybit`, `kraken`, `okx`, `deribit`, `hyperliquid`,
`polymarket`, `interactive_brokers`, `databento` and `sandbox`. No count is
written down here on purpose: `available()` reads the list off the installed
package, and a number in prose would go stale on the next version bump.

    TRADING_VENUES="MT5,BINANCE"
    TRADING_SYMBOLS_MT5="EURUSD,XAUUSD"
    TRADING_SYMBOLS_BINANCE="ETHUSDT-PERP,BTCUSDT-PERP"

## What this does and does not buy

**It buys one kernel over several venues**, which is the part that matters:
one cache, one portfolio and one message bus, so exposure is answerable across
venues and an Actor sees every venue's data in one place. A node per venue
would put each one's positions out of the other's sight, and
`risk/exposure.py` exists because what is at risk is a question about an
account rather than about a ticket.

**It does not make this desk's rules venue-agnostic**, and that is worth
saying plainly rather than discovering later:

* `strategies/config.py`'s `INSTRUMENTS` is a broker-symbol table built for
  MT5 feeds, and a slug that resolves on one venue resolves to nothing on
  another.
* **The spread column is in points, not price**, which is an MT5 convention -
  reading it as price once made EURUSD look like a 476% round trip. A venue
  that reports spread differently needs its own conversion or costs come out
  wrong by orders of magnitude, and cost is what ends most ideas here.
* The magic number is an MT5 concept. It survives as one number the bridge
  stamps to tell this desk's orders from a human's, and means nothing
  elsewhere; attribution is `strategy_id`, which is the framework's.
* Credentials come from each kind's **own** environment variables, because
  that is how Nautilus's adapters read them - `BINANCE_API_KEY` and
  `BINANCE_API_SECRET` for Binance, and so on. Only MT5's config is built
  from this desk's variables, since the MT5 client is ours.

So the plumbing is venue-agnostic and some of the policy above it is not.
A second venue trades correctly once its symbols, its costs and its sizing
have been checked on that venue - not merely once it connects.
"""

from __future__ import annotations

import importlib
from typing import Any

from ._registry import BY_KIND, KINDS

#: Paper execution against another venue's real data. Execution-only: it ships
#: no data client, so it is never a venue's `kind` - it is its `exec_kind`,
#: and the feed stays whichever kind actually serves that venue.
SANDBOX = "sandbox"


def kind(venue: str) -> str:
    """Which client serves a venue. `TRADING_VENUE_KIND_<VENUE>`, else the
    venue's own name.

    The two are usually the same - a venue called `BINANCE` is served by the
    `binance` kind - and the override exists for the case that made this whole
    module necessary: **two accounts of one broker as two venues**, a demo beside
    a live one. `TRADING_VENUE_KIND_MT5_DEMO=mt5` says the second is served by
    the same client. It names an account, never a broker: `mt5` is a client for
    any MT5 server, so no broker's name belongs on either side of it.
    """
    import os

    from ._registry import BY_ALIAS

    override = os.environ.get(f"TRADING_VENUE_KIND_{venue.upper()}")
    return (override or BY_ALIAS.get(venue.strip().upper()) or venue).strip().lower()


def perp_venue(venue: str, listed: tuple[str, ...]) -> tuple[str, str] | None:
    """`(venue, symbol suffix)` where `venue`'s perps trade on another of `listed`, else None."""
    found = BY_KIND.get(kind(venue))
    hook = found.perps_of() if found is not None else None
    return hook(venue, listed) if hook is not None else None


def feed_of_for(venue: str) -> Any | None:
    """How to spell a feed name at whichever venue priced this instrument.

    **Every venue implements this one**, which is what makes the set pluggable:
    a package that registers and derives a feed name from its own symbols works
    everywhere this is asked, and nothing above has to know which broker it is.
    """
    from ._registry import BY_KIND

    found = BY_KIND.get(kind(venue))
    return None if found is None or not found.symbols else found.feed_of()


def spec_of_for(venue: str) -> Any | None:
    """How to read a contract spec at whichever venue priced this instrument.

    **Which venue, asked rather than assumed.** A caller that reaches straight
    into one adapter gets that adapter's contract terms whatever venue actually
    priced the bars, so a run on one broker's feed would be costed with
    another's. `None` where the venue is unregistered or publishes no terms, and
    `None` is not zero: a venue that states nothing has not stated that nothing
    is owed.
    """
    from ._registry import BY_KIND

    found = BY_KIND.get(kind(venue))
    return None if found is None else found.spec_of()


def exec_kind(venue: str) -> str:
    """Which client fills a venue's orders, when it is not the one feeding it.
    `TRADING_VENUE_EXEC_<VENUE>`, else the venue's data kind.

    `TRADING_VENUE_EXEC_BINANCE=sandbox` is what this exists for: Binance's
    real book and real bars, orders filled by `SandboxExecutionClient` against
    them. That is a different test from a backtest - the data arrives live, at
    its real latency and in its real order - and a different test from trading,
    because no order leaves the process.
    """
    import os

    override = os.environ.get(f"TRADING_VENUE_EXEC_{venue.upper()}")
    return (override or kind(venue)).strip().lower()


def factories(name: str) -> tuple[Any, Any]:
    """The data and execution client factories for one venue kind.

    Ours come from the registry; every other kind is found by the shape of
    the names, so every adapter Nautilus ships works and a new one needs
    nothing here. A kind that does
    not resolve raises with the list of what does - rather than falling back
    to MT5, which would connect to the wrong venue and look like it worked.
    """
    ours = BY_KIND.get(name)
    if ours is not None:
        return ours.data_factory(), ours.exec_factory()

    if name == SANDBOX:
        from nautilus_trader.adapters.sandbox.factory import SandboxLiveExecClientFactory

        return None, SandboxLiveExecClientFactory

    module = _adapter(name)
    data = _one(module, "LiveDataClientFactory", name)
    orders = _one(module, "LiveExecClientFactory", name)
    return data, orders


def configs(name: str, venue: str) -> tuple[Any, Any]:
    """The data and execution client configs for one venue.

    Ours are built from this desk's own variables, because our clients are.
    Every other kind's config is **default-constructed**, which is
    not laziness: Nautilus's adapters read their own credentials from their
    own environment variables at connect time, so a default config is the
    documented way to use them and inventing our own variable names for them
    would be a second place for a credential to be wrong.
    """
    ours = BY_KIND.get(name)
    if ours is not None:
        builder = ours.config_builder()
        return builder(venue) if builder else (None, None)

    if name == SANDBOX:
        return None, _sandbox(venue)

    module = _adapter(name)
    data = _one(module, "DataClientConfig", name, exclude="Live")
    orders = _one(module, "ExecClientConfig", name, exclude="Live")
    return (
        data(**_account(data, venue), **_venue_field(data, venue)),
        orders(**_account(orders, venue), **_venue_field(orders, venue)),
    )


#: Per-venue settings that may be pushed onto a third-party adapter's config,
#: by the field name that adapter uses.
#:
#: **This is what makes two accounts on one broker possible.** Nautilus's
#: adapters read their credentials from one global pair per broker -
#: `BINANCE_API_KEY` and `BINANCE_API_SECRET` - so two venues both served by
#: `binance` would share one account however they were named, and the second
#: would quietly trade the first's book. `TRADING_BINANCE_A_API_KEY` names one
#: of them instead.
#:
#: Only fields the adapter actually declares are set, so this is safe across
#: adapters that spell their credentials differently or do not have them: a
#: venue on `databento` has no `api_secret` and nothing is passed.
ACCOUNT: tuple[str, ...] = ("api_key", "api_secret", "api_passphrase", "account_type")


def _feeds(venue: str, half: Any) -> Any:
    """The data half, refused when the venue's kind cannot provide one.

    The mistake this names is `TRADING_VENUE_KIND_X=sandbox`, which reads as
    "venue X is paper" and actually says "venue X has no data". Both call sites
    need the same refusal, and neither is where it would otherwise surface:
    `TradingNodeConfig` rejects a `None` data client with `Expected
    LiveDataClientConfig or ImportableConfig, was NoneType`, and
    `add_data_client_factory` does not reject it at all - Nautilus logs a
    missing factory and the node starts with no feed.
    """
    if half is not None:
        return half
    raise ValueError(
        f"venue {venue!r} has no data client: its kind {kind(venue)!r} is "
        f"execution-only. Set TRADING_VENUE_KIND_{venue.upper()} to the kind "
        f"that feeds it and TRADING_VENUE_EXEC_{venue.upper()} to the one that "
        f"fills it."
    )


def for_venue(venue: str) -> tuple[Any, Any]:
    """The data and execution **configs** for one venue, from its two kinds."""
    return (
        _feeds(venue, configs(kind(venue), venue)[0]),
        configs(exec_kind(venue), venue)[1],
    )


def factories_for(venue: str) -> tuple[Any, Any]:
    """The data and execution **factories** for one venue, from its two kinds."""
    return (
        _feeds(venue, factories(kind(venue))[0]),
        factories(exec_kind(venue))[1],
    )


def refusal(venue: str) -> str:
    """Why `venue` cannot trade as configured, or "". Asked of the kind that fills it."""
    ours = BY_KIND.get(exec_kind(venue))
    check = ours.refuser() if ours is not None else None
    return check(venue) if check is not None else ""


def _sandbox(venue: str) -> Any:
    """`SandboxExecutionClientConfig` for one venue, from this desk's variables.

    `starting_balances` has no default and is not given one here.
    `TRADING_SANDBOX_BALANCES_<VENUE>` is required, comma-separated in
    Nautilus's `"<amount> <CURRENCY>"` form:

        TRADING_SANDBOX_BALANCES_BINANCE="10_000 USDT,1 BTC"

    An invented balance would decide what a paper run concludes - position
    sizing is a fraction of equity here, so the balance sets every size and
    therefore every R - and a number nobody chose is worse than a refusal.

    `bar_execution` is left at Nautilus's default of `True`: a bar-only feed
    fills nothing without it. **A fill at the bar that decided the trade is
    this desk's recorded defect**, so a paper result here is read the same way
    a backtest's is, not as evidence the fill was real.
    """
    import os

    from nautilus_trader.adapters.sandbox.config import SandboxExecutionClientConfig

    raw = os.environ.get(f"TRADING_SANDBOX_BALANCES_{venue.upper()}", "").strip()
    if not raw:
        raise ValueError(
            f"venue {venue!r} executes on the sandbox but "
            f"TRADING_SANDBOX_BALANCES_{venue.upper()} is unset. A paper "
            f'balance decides every size, so it is required: "10_000 USDT".'
        )
    balances = [part.strip() for part in raw.split(",") if part.strip()]
    base = os.environ.get(f"TRADING_SANDBOX_BASE_CURRENCY_{venue.upper()}", "").strip()
    return SandboxExecutionClientConfig(
        venue=venue.upper(),
        starting_balances=balances,
        base_currency=base or None,
    )


def _venue_field(config: Any, venue: str) -> dict[str, Any]:
    """`venue=...` where the adapter declares it, which is what makes **two
    accounts on one broker** possible.

    Nautilus allows exactly one execution client per `Venue` - a second is
    refused with `Execution client for venue Venue('BINANCE') already
    registered` - and that is a principled constraint rather than an
    oversight: a venue is what decides where an instrument trades, so two
    clients on one venue would make the routing of
    `ETHUSDT-PERP.BINANCE` ambiguous.

    The way through is to make the two accounts two *venues*, and some
    adapters allow exactly that: `BinanceDataClientConfig` and
    `BinanceExecClientConfig` both declare `venue`, so `BINANCE_A` and
    `BINANCE_B` are two venues served by one adapter with two keys.
    **`BybitExecClientConfig` does not**, so Bybit is one account per node
    until it does - and that is a limit to state rather than to work around,
    because the alternative is a second node and a second cache, which puts
    each account's positions out of the other's sight.
    """
    fields = set(getattr(config, "__struct_fields__", ()) or getattr(config, "model_fields", {}))
    if "venue" not in fields:
        return {}
    from nautilus_trader.model.identifiers import Venue

    return {"venue": Venue(venue.upper())}


def _account(config: Any, venue: str) -> dict[str, Any]:
    """Per-venue overrides for one adapter config class.

    Read from `TRADING_<VENUE>_<FIELD>`, upper-cased - so
    `TRADING_BINANCE_A_API_KEY` configures the venue named `BINANCE_A`. Absent,
    nothing is passed and the adapter reads its own global environment
    variable, which is the documented single-account arrangement and what
    every existing deploy does.
    """
    import os

    fields = set(getattr(config, "__struct_fields__", ()) or getattr(config, "model_fields", {}))
    found: dict[str, Any] = {}
    for field in ACCOUNT:
        if field not in fields:
            continue
        value = os.environ.get(f"TRADING_{venue.upper()}_{field.upper()}")
        if value:
            found[field] = value
    return found


def _adapter(name: str) -> Any:
    try:
        return importlib.import_module(f"nautilus_trader.adapters.{name}")
    except ImportError as exc:
        raise ValueError(
            f"no adapter for venue kind {name!r}: {exc}. Available: "
            f"{', '.join(available())}. A venue kind that does not resolve is "
            f"a client that connects to nothing, so this refuses rather than "
            f"falling back to MT5 and trading on the wrong venue."
        ) from exc


def _one(module: Any, suffix: str, name: str, exclude: str | None = None) -> Any:
    """The single class in a module whose name ends in `suffix`.

    Ambiguity is an error rather than a first match: an adapter exporting two
    candidates means the convention this resolver relies on does not hold
    there, and picking one silently is how a node ends up with a spot client
    where a futures one was wanted.
    """
    found = [
        getattr(module, attr)
        for attr in dir(module)
        if attr.endswith(suffix) and not (exclude and exclude in attr)
    ]
    if len(found) != 1:
        raise ValueError(
            f"the {name!r} adapter exports {len(found)} names ending in "
            f"{suffix!r}, so it cannot be resolved by convention. Wire it "
            f"explicitly in `venues/_resolve.py` instead of guessing."
        )
    return found[0]


def available() -> tuple[str, ...]:
    """Every venue kind this install can serve, ours included.

    Read off the package rather than listed, so it cannot go stale against the
    version of `nautilus_trader` actually installed. Ours come from
    `_registry.KINDS` for the same reason: one table, joined by a test.
    """
    import pkgutil

    from nautilus_trader import adapters

    found = {
        module.name
        for module in pkgutil.iter_modules(adapters.__path__)
        if not module.name.startswith("_")
    }
    found.update(KINDS)
    return tuple(sorted(found))
