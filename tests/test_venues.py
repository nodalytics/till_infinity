"""Which client a venue gets, and that a node can hold more than one.

`live.py` registered `MT5LiveDataClientFactory` for every venue it built, so
"multi-venue" meant "several MT5 accounts" - a real arrangement, and not the
question anybody is asking when they say multi-venue. These tests pin the
resolver that fixed it and the two-venue node it makes possible.

The resolver finds an adapter's four classes **by the shape of their names**
rather than from a table, so the test that matters most is the one asserting
that shape still holds for adapters nobody here has used: a convention is only
worth relying on while it is true, and `nautilus_trader` is free to change it.
"""

from __future__ import annotations

import asyncio
import pathlib

import pytest

from till_infinity import venues
from till_infinity.node import desks


@pytest.fixture
def loop():
    """A fresh event loop, because `TradingNode` asks for one in `__init__`.

    Without it these pass alone and fail in the suite, which is the worse way
    round: a node whose buildability depends on what ran before it.
    """
    made = asyncio.new_event_loop()
    asyncio.set_event_loop(made)
    try:
        yield made
    finally:
        asyncio.set_event_loop(None)
        made.close()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in (
        "TRADING_VENUES",
        "TRADING_SYMBOLS",
        "TRADING_SYMBOLS_MT5",
        "TRADING_SYMBOLS_MT5_DEMO",
        "TRADING_SYMBOLS_BINANCE",
        "TRADING_VENUE_KIND_MT5_DEMO",
        "TRADING_ENTRIES",
        "TRADING_LIVE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")


# ------------------------------------------------------------- the registry


def _desks(node) -> list:
    """The trading desks: every strategy but the book's sweeper, which trades no feed."""
    return [s for s in node.trader.strategies() if not str(s.id).startswith("Sweeper")]


def _one_clock(monkeypatch):
    """Every rule on one clock, so a desk count counts (rule, symbol, venue).

    The rules declare their own clocks now, and `hurst_vpin` declares two - so a test
    about venues would otherwise count its clocks as well.
    """
    monkeypatch.setattr(desks, "clocks_of", lambda rule: ("15m",))


def test_every_venue_package_on_disk_is_registered():
    """**The check that names a client nobody can turn on.**

    `venues/news/` is written, parsed, stored and tested, and no node has ever
    registered it, so none of it has run - and `strategies/crt.py` and
    `strategies/retest.py` are in no roster today and cannot arm for the same
    reason. A directory here that `VENUES` does not name is that failure
    again, and this is where it surfaces instead of at a deploy that reports
    up and trades nothing.
    """
    root = pathlib.Path(venues.__file__).parent
    on_disk = {
        path.name for path in root.iterdir() if path.is_dir() and (path / "__init__.py").exists()
    }
    assert on_disk, "found no venue packages; this test would pass vacuously"
    registered = {entry.package for entry in venues.VENUES}
    assert on_disk == registered, (
        f"on disk and in no registry: {sorted(on_disk - registered)}; "
        f"registered and not on disk: {sorted(registered - on_disk)}. "
        f"An integration in no table can never load - add it to "
        f"`venues/_registry.py` or delete it."
    )


def test_every_registered_name_resolves():
    """The join the dotted strings cannot make themselves.

    They are strings so that building the table costs no import - this package
    runs on the way to every module beneath it, and a table of classes would
    make `venues/mt5/symbols.py` load a live execution client. The cost of
    that is that a rename breaks them silently, so every one is resolved here.
    """
    for entry in venues.VENUES:
        assert venues.BY_KIND[entry.kind] is entry
        assert entry.kind == entry.kind.lower(), "a kind is matched lower-cased"
        data = entry.data_factory()
        assert data.__name__.endswith("LiveDataClientFactory"), entry.kind
        orders = entry.exec_factory()
        if entry.execution:
            assert orders.__name__.endswith("LiveExecClientFactory"), entry.kind
        else:
            assert orders is None, f"{entry.kind} resolved an execution half it has not got"
        if entry.configs:
            assert callable(entry.config_builder()), entry.kind
        if entry.symbols:
            assert callable(entry.feed_of()), entry.kind
        if entry.refuse:
            assert callable(entry.refuser()), entry.kind


def test_the_default_venue_comes_from_the_registry():
    """One home for that name. A literal in `node/desks.py` and another in the
    venue package is how a client keyed `MT5` comes to be asked for by a desk
    keyed `mt5`, and a client that is never found is a node that subscribes to
    nothing."""
    assert venues.DEFAULT == "MT5"
    assert desks.venues() == (venues.DEFAULT,)
    assert venues.kind(venues.DEFAULT) == venues.MT5


def test_a_registered_kind_is_available_without_being_a_nautilus_adapter():
    """`available()` is the list a refusal prints, so ours have to be in it:
    a kind the resolver serves and the refusal does not name reads to a
    deployment as a kind that does not exist."""
    found = venues.available()
    for kind in venues.KINDS:
        assert kind in found, f"{kind} is registered and unavailable: {found}"


# ------------------------------------------------------------- what resolves


def test_the_default_venue_is_the_one_whose_client_is_ours():
    """A single-venue deploy names nothing and gets MT5, which is what every
    existing one does."""
    assert desks.venues() == ("MT5",)
    assert venues.kind("MT5") == "mt5"


def test_every_venue_kind_this_install_ships_is_available():
    """Read off the package rather than listed, so the answer cannot go stale
    against the installed version of `nautilus_trader`."""
    found = venues.available()
    for expected in ("binance", "bybit", "kraken", "interactive_brokers", "mt5"):
        assert expected in found, f"{expected} missing from {found}"


#: How `nautilus_trader.live.node_builder` calls a factory: by keyword, all
#: six, for both the data and the execution side. Read off the framework
#: rather than remembered, which is why the names are here and not inlined.
CREATE_KEYWORDS = ("loop", "name", "config", "msgbus", "cache", "clock")


@pytest.mark.parametrize("name", ["binance", "bybit", "kraken", "okx", "deribit"])
def test_a_shipped_adapter_resolves_by_convention(name):
    """**The convention this whole resolver rests on.** Each adapter exports
    exactly one `*LiveDataClientFactory` and one `*LiveExecClientFactory`, so
    adding a venue is a value in `TRADING_VENUES` rather than a code change.

    If `nautilus_trader` ever breaks that naming, this fails here rather than
    at a deploy - which is the only reason to test somebody else's package.

    The signature is bound rather than asked about, because `node_builder`
    does not raise when a factory will not serve: it logs "No
    `LiveDataClientFactory` registered" and carries on, so the venue ends up
    with no client on a node that started cleanly.
    """
    import inspect

    data, orders = venues.factories(name)
    assert data.__name__.endswith("LiveDataClientFactory")
    assert orders.__name__.endswith("LiveExecClientFactory")
    for factory in (data, orders):
        bound = inspect.signature(factory.create).bind(**dict.fromkeys(CREATE_KEYWORDS, object()))
        assert tuple(bound.arguments) == CREATE_KEYWORDS, factory.__name__


def test_our_own_venue_resolves_too():
    """Named exactly rather than by suffix, because ours is the one venue
    whose naming is a choice we made. The resolver has a single code path, so
    an MT5 factory called something else would be found by nothing and the
    convention test above would still pass."""
    data, orders = venues.factories("mt5")
    assert data.__name__ == "MT5LiveDataClientFactory"
    assert orders.__name__ == "MT5LiveExecClientFactory"


def test_an_unknown_venue_refuses_rather_than_falling_back():
    """Falling back to MT5 would connect to the wrong venue and look like it
    worked, which is strictly worse than not starting."""
    with pytest.raises(ValueError, match="no adapter for venue kind"):
        venues.factories("ftx")


def test_the_refusal_says_what_is_available():
    """A deploy that mistypes a venue should not have to read this file."""
    with pytest.raises(ValueError, match="no adapter for venue kind") as raised:
        venues.factories("coinbase-pro")
    assert "binance" in str(raised.value)


def test_a_venue_can_be_served_by_another_kind(monkeypatch):
    """The case that made this module necessary: two MT5 accounts under two
    venue names - a demo beside a live one - both served by `mt5`."""
    monkeypatch.setenv("TRADING_VENUE_KIND_MT5_DEMO", "mt5")
    assert venues.kind("MT5_DEMO") == "mt5"
    assert venues.kind("BINANCE") == "binance", "and an unmapped venue is its own kind"


# -------------------------------------------------------- per-venue symbols


def test_each_venue_can_carry_its_own_symbols(monkeypatch):
    """Two venues rarely list the same things: a Deriv account carries the
    synthetics and an ECN account carries the FX crosses. A shared list would
    have each node asking its venue for instruments it does not have."""
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    monkeypatch.setenv("TRADING_SYMBOLS_MT5_DEMO", "Volatility 75 Index,")
    assert desks.symbols("MT5") == ("EURUSD",), "falls back to the shared list"
    assert desks.symbols("MT5_DEMO") == ("Volatility 75 Index",)


def test_the_shared_list_still_applies_where_nothing_overrides(monkeypatch):
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD,GBPUSD")
    assert desks.symbols("ANYTHING") == ("EURUSD", "GBPUSD")
    assert desks.symbols() == ("EURUSD", "GBPUSD")


# ---------------------------------------------------------- the ceiling, once


def test_the_ceiling_is_shared_across_venues(monkeypatch):
    """**It is a property of the machine, not of a venue.** Built per venue it
    multiplies: two venues at `PER_CORE` x cores each is twice the fold on the
    same cores, and `tis-research-jobs-starve-the-service` is what that
    costs - a node that cannot keep up has late quotes, and a late quote is
    the one input every gate trusts."""
    _one_clock(monkeypatch)
    monkeypatch.setenv("TRADING_VENUES", "MT5,MT5_DEMO")
    monkeypatch.setenv("TRADING_VENUE_KIND_MT5_DEMO", "mt5")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD,GBPUSD,XAUUSD")

    built, clipped = desks.build_all()
    assert len(built) + len(clipped) == 6, "three symbols on each of two venues"
    assert len(built) <= desks.ceiling()


def test_a_clip_says_which_venue_it_happened_on(monkeypatch):
    """A set silently smaller than the one asked for is the shape of bug this
    desk has paid for repeatedly - a min-events guard once dropped 141 of 146
    feeds and made 0.9 sigma look like 4.8 - so the venue travels with the
    name."""
    _one_clock(monkeypatch)
    monkeypatch.setenv("TRADING_VENUES", "MT5,MT5_DEMO")
    monkeypatch.setenv("TRADING_VENUE_KIND_MT5_DEMO", "mt5")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD,GBPUSD")

    budget = _budget(cores=0)
    built, clipped = desks.build_all(budget=budget)
    assert built, "it floors at one: a live node with no strategies trades nothing"
    assert clipped, "and the rest are reported"
    assert all(name.split(":")[0] in ("MT5", "MT5_DEMO") for name in clipped)


def test_the_ceiling_accepts_a_budget_at_all():
    """`ceiling(budget)` read `.cores` off a `Budget` that has no such field,
    so it raised `AttributeError` - and nothing had ever passed one, so the
    branch was dead until `build_all` needed to spend a single budget across
    several venues."""
    assert desks.ceiling(_budget(cores=4)) == 4 * desks.PER_CORE


def _budget(cores: int):
    from till_infinity.node.data import sizing

    measured = sizing.measure()
    return type(measured)(
        workers=measured.workers,
        concurrent=measured.concurrent,
        windows=measured.windows,
        cores_seen=cores,
        memory_mb=measured.memory_mb,
        why="a test",
    )


# ------------------------------------------------------------- the whole node


def test_one_node_holds_two_venues(monkeypatch, loop):
    """**One kernel, not two nodes.** One cache, one portfolio and one message
    bus, so exposure is answerable across venues and an Actor sees both
    feeds. A node per venue would put each one's positions out of the other's
    sight, which is what `risk/exposure.py` exists to answer."""
    monkeypatch.setenv("TRADING_VENUES", "MT5,MT5_DEMO")
    monkeypatch.setenv("TRADING_VENUE_KIND_MT5_DEMO", "mt5")
    monkeypatch.setenv("TRADING_SYMBOLS_MT5", "EURUSD")
    monkeypatch.setenv("TRADING_SYMBOLS_MT5_DEMO", "Volatility 75 Index,")
    # **`hurst_vpin`, because the feed decides which rules may trade it.** The
    # default rule is `hurst_vpin`, whose allowlist carries no
    # synthetic, so the node now declines to register that desk - and this
    # test's subject, one kernel holding two venues, would otherwise be
    # asserted against a desk that could never trade. `hurst_vpin` has no scope.
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")

    from till_infinity.node import live

    node = live.build()
    try:
        data = {str(client) for client in node.kernel.data_engine.registered_clients}
        orders = {str(client) for client in node.kernel.exec_engine.registered_clients}
        assert data == orders == {"MT5", "MT5_DEMO"}
        held = {str(strategy.config.instrument_id) for strategy in _desks(node)}
        assert held == {"EURUSD.MT5", "Volatility 75 Index.MT5_DEMO"}
    finally:
        node.dispose()


def test_each_venue_gets_its_own_basket_actor(monkeypatch, loop):
    """Nautilus requires actor ids to be unique in a trader, so two venues
    both adding a `BasketExit` raised `Already registered an actor with ID
    BasketExit`. Found by building a two-venue node rather than by reading,
    which is the argument for building one."""
    monkeypatch.setenv("TRADING_VENUES", "MT5,MT5_DEMO")
    monkeypatch.setenv("TRADING_VENUE_KIND_MT5_DEMO", "mt5")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")

    from till_infinity.node import live

    node = live.build()
    try:
        actors = {str(actor.id) for actor in node.trader.actors()}
        # The basket watcher is per venue; the journal and the notifier are
        # one each for the node, because a record is not a venue's concern.
        assert {name for name in actors if name.startswith("BasketExit")} == {
            "BasketExit-MT5",
            "BasketExit-MT5_DEMO",
        }
        assert {"CachePersister", "Announcer"} <= actors
    finally:
        node.dispose()


def test_the_clients_and_the_factories_name_the_same_venues(monkeypatch, loop):
    """`settings()` registers the clients and `build()` registers the
    factories. Named from two places they could disagree, and the failure
    reads as a missing factory rather than as a mismatched list."""
    monkeypatch.setenv("TRADING_VENUES", "MT5,MT5_DEMO")
    monkeypatch.setenv("TRADING_VENUE_KIND_MT5_DEMO", "mt5")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")

    from till_infinity.node import live

    configured = set(live.settings().data_clients)
    node = live.build()
    try:
        registered = {str(client) for client in node.kernel.data_engine.registered_clients}
        assert configured == registered
    finally:
        node.dispose()


# ------------------------------------------- a venue that is not another MT5


@pytest.mark.parametrize(
    ("venue", "kind", "symbol", "keys"),
    [
        ("BINANCE", "binance", "ETHUSDT-PERP", "BINANCE"),
        ("BYBIT", "bybit", "ETHUSDT-LINEAR", "BYBIT"),
    ],
)
def test_a_real_second_broker_builds_beside_mt5(monkeypatch, loop, venue, kind, symbol, keys):
    """**The question this module exists to answer.** Before it, every venue
    got `MT5LiveDataClientFactory`, so a venue called BINANCE would have been
    served by the MT5 venue and connected to an MT5 bridge - which looks
    like a configuration that works right up to the first order.

    Parametrised over two brokers rather than one, because one would prove the
    name `binance` had been wired rather than that the convention holds.

    The credentials are obvious placeholders: each adapter reads its own
    environment variables at **build** time, so a config needs them present to
    construct, and nothing here connects. The node is built and disposed.
    """
    monkeypatch.setenv("TRADING_VENUES", f"MT5,{venue}")
    monkeypatch.setenv("TRADING_SYMBOLS_MT5", "EURUSD")
    monkeypatch.setenv(f"TRADING_SYMBOLS_{venue}", symbol)
    # **`hurst_vpin`, because the feed decides which rules may trade it.** The
    # default rule is `hurst_vpin`, whose allowlist carries no
    # synthetic, so the node now declines to register that desk - and this
    # test's subject, one kernel holding two venues, would otherwise be
    # asserted against a desk that could never trade. `hurst_vpin` has no scope.
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    for name in (f"{keys}_API_KEY", f"{keys}_TESTNET_API_KEY"):
        monkeypatch.setenv(name, "placeholder-not-a-real-key")
    for name in (f"{keys}_API_SECRET", f"{keys}_TESTNET_API_SECRET"):
        monkeypatch.setenv(name, "placeholder-not-a-real-secret")

    from till_infinity.node import live

    node = live.build()
    try:
        data = {str(client) for client in node.kernel.data_engine.registered_clients}
        orders = {str(client) for client in node.kernel.exec_engine.registered_clients}
        assert data == orders == {"MT5", venue}
        # One kernel, so both venues' desks are in one trader with one cache -
        # which is what makes exposure across venues answerable at all.
        held = {str(strategy.config.instrument_id) for strategy in _desks(node)}
        assert held == {"EURUSD.MT5", f"{symbol}.{venue}"}
    finally:
        node.dispose()


def test_one_symbol_on_two_venues_is_two_strategy_ids(monkeypatch, loop):
    """`EURUSD` on two venues is two desks, and the tag named only the symbol -
    so Nautilus refused the second with `Already registered a strategy with ID
    EdgeEntry-EURUSD-E270`. The venue is appended **only** when there is more
    than one, because changing every existing single-venue tag would stop
    Nautilus recognising its own open orders on the next restart."""
    _one_clock(monkeypatch)
    monkeypatch.setenv("TRADING_VENUES", "MT5,MT5_DEMO")
    monkeypatch.setenv("TRADING_VENUE_KIND_MT5_DEMO", "mt5")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")

    built, _ = desks.build_all()
    assert {str(strategy.id) for strategy in built} == {
        "HurstVpin-EURUSD_HVP_MT5",
        "HurstVpin-EURUSD_HVP_MT5_DEMO",
    }


def test_a_single_venue_tag_is_unchanged(monkeypatch):
    """The other half of that asymmetry, and the reason for it: a tag that
    changed between runs would orphan every open order, which is the failure
    `_tag`'s own docstring was written to prevent.

    **This test has fired once, on 2026-11-01, and the expected value was
    changed rather than the code.** That is the opposite of what it is for, so
    the argument is written down here. The class name is half the tag, and
    `node/desks.py` used to build a bare `EdgeEntry` - a strategy with no
    decision mixin in front of it, whose `decide` raised `NotImplementedError`
    on every proposal it was sent. Building the composed leaf instead renamed
    every single-venue desk, and that was safe **exactly once**: nothing had
    ever been placed under a Nautilus `strategy_id` on this desk, because three
    independent things stopped it - no decision on the built class, no size on
    any intent, and for eleven days no console script to start the process at
    all. There was nothing open to orphan.

    It will not be safe a second time. If this test fails again it is reporting
    a migration: every resting order has to be drained before the deploy that
    carries the rename, and the expected value is the last thing to change.

    **It fired a second time on 2026-11-06.** The separators inside the tag
    went from `-` to `_`. The reason is `_tag`'s own docstring:
    `StrategyId.get_tag()` returns only the text after the last hyphen, and the
    order-id generators namespace on that alone, so eighteen desks shared two
    namespaces and all eighteen shared `MT5` when venue-qualified. Two desks
    proposing on the same bar close emitted byte-identical order ids and the
    second was denied `duplicate OrderListId`.

    **It fired a third time on 2026-12-11**, on the move to a one-axis rule
    registry: a rule is one name now, so the entry class left the class name
    and the tag, and `ZonesEdge-EURUSD_E637` became `HurstVpin-EURUSD_HVP`. The
    property this test exists for was measured before the value was changed -
    72 desks over five rules, three symbols, two venues and three clocks give
    72 distinct ids and **72 distinct tags**, so no two desks share an order-id
    namespace. The asymmetry is untouched: a single-venue deploy still gets no
    venue suffix, and `15m` is the base clock and carries none either.

    **This rename relabels history at the broker.** Every id here is what the
    desk's past trades are attributed to, so a deploy across it reads as a rule
    that stopped trading beside a new one that started. Drain first.
    """
    _one_clock(monkeypatch)
    monkeypatch.setenv("TRADING_VENUES", "MT5")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")

    built, _ = desks.build_all()
    assert [str(strategy.id) for strategy in built] == ["HurstVpin-EURUSD_HVP"]


# ------------------------------------------------ two accounts on one broker


def test_two_accounts_on_one_broker_are_two_venues(monkeypatch, loop):
    """**Nautilus allows one execution client per `Venue`**, and refuses a
    second with `Execution client for venue Venue('BINANCE') already
    registered`. That is principled rather than an oversight: a venue decides
    where an instrument trades, so two clients on one venue would make routing
    `ETHUSDT-PERP.BINANCE` ambiguous.

    The way through is for the two accounts to be two venues, which works
    because `BinanceDataClientConfig` and `BinanceExecClientConfig` both
    declare a `venue` field. Each then carries its own key, because the
    adapters otherwise read one global `BINANCE_API_KEY` per broker and the
    second account would quietly trade the first's book.
    """
    monkeypatch.setenv("TRADING_VENUES", "BINANCE_A,BINANCE_B")
    for suffix in ("A", "B"):
        monkeypatch.setenv(f"TRADING_VENUE_KIND_BINANCE_{suffix}", "binance")
        monkeypatch.setenv(f"TRADING_BINANCE_{suffix}_API_KEY", f"placeholder-key-{suffix}")
        monkeypatch.setenv(f"TRADING_BINANCE_{suffix}_API_SECRET", f"placeholder-secret-{suffix}")
    monkeypatch.setenv("TRADING_SYMBOLS_BINANCE_A", "ETHUSDT-PERP")
    monkeypatch.setenv("TRADING_SYMBOLS_BINANCE_B", "BTCUSDT-PERP")
    # **`hurst_vpin`, because the feed decides which rules may trade it.** The
    # default rule is `hurst_vpin`, whose allowlist carries no
    # synthetic, so the node now declines to register that desk - and this
    # test's subject, one kernel holding two venues, would otherwise be
    # asserted against a desk that could never trade. `hurst_vpin` has no scope.
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")

    first = venues.configs("binance", "BINANCE_A")[1]
    second = venues.configs("binance", "BINANCE_B")[1]
    assert first.api_key != second.api_key, "two accounts, two keys"
    assert str(first.venue) == "BINANCE_A"
    assert str(second.venue) == "BINANCE_B"

    from till_infinity.node import live

    node = live.build()
    try:
        clients = {str(client) for client in node.kernel.exec_engine.registered_clients}
        assert clients == {"BINANCE_A", "BINANCE_B"}
        held = {str(strategy.config.instrument_id) for strategy in _desks(node)}
        assert held == {"ETHUSDT-PERP.BINANCE_A", "BTCUSDT-PERP.BINANCE_B"}
    finally:
        node.dispose()


def test_two_mt5_accounts_are_two_venues(monkeypatch, loop):
    """The same thing for our own venue, which is the case that comes up
    first: a demo account beside a live one, or two brokers both on MT5."""
    monkeypatch.setenv("TRADING_VENUES", "MT5,MT5_DEMO")
    monkeypatch.setenv("TRADING_VENUE_KIND_MT5_DEMO", "mt5")
    monkeypatch.setenv("TRADING_MT5_URL", "http://localhost:8000")
    monkeypatch.setenv("TRADING_MT5_URL_MT5_DEMO", "http://localhost:8100")
    monkeypatch.setenv("TRADING_SYMBOLS_MT5", "EURUSD")
    monkeypatch.setenv("TRADING_SYMBOLS_MT5_DEMO", "Volatility 75 Index,")

    from till_infinity.node import live
    from till_infinity.venues.mt5 import settings

    # Each account is a different bridge, which is the point: one terminal is
    # one account, and two accounts are two terminals.
    assert settings.data_config("MT5").base_url.endswith(":8000")
    assert settings.data_config("MT5_DEMO").base_url.endswith(":8100")

    node = live.build()
    try:
        clients = {str(client) for client in node.kernel.exec_engine.registered_clients}
        assert clients == {"MT5", "MT5_DEMO"}
    finally:
        node.dispose()


def test_the_quote_source_reaches_the_client(monkeypatch):
    """**It did not, and that is why this test exists.**

    `data.py` implements three sources - `poll`, `ticks`, `push` - validates
    the name on connect and is covered by tests, and `data_config` never
    passed one. So every deploy ran `poll` whatever it asked for, and the
    other two were unreachable from configuration: built, documented, tested
    and dead. The news client and `statespace.proposals` hid the same way,
    both for weeks.

    The cost is not tidiness. `poll` asks each symbol for its latest tick every
    `poll_seconds`, so seven symbols at 0.25s is **28 requests a second** and
    sixty-four is 256 - on two cores, through an SSH tunnel. `push` is one
    socket for every symbol.
    """
    from till_infinity.venues.mt5 import settings

    monkeypatch.delenv("TRADING_MT5_QUOTE_SOURCE", raising=False)
    monkeypatch.delenv("TRADING_MT5_QUOTE_SOURCE_MT5", raising=False)
    assert settings.data_config("MT5").quote_source == "poll", (
        "the default must stay what every existing deploy is running"
    )

    monkeypatch.setenv("TRADING_MT5_QUOTE_SOURCE", "push")
    assert settings.data_config("MT5").quote_source == "push"

    # Per venue, like every other variable here: two venues are two feeds and
    # only one of them may have an EA attached.
    monkeypatch.setenv("TRADING_MT5_QUOTE_SOURCE_MT5", "ticks")
    assert settings.data_config("MT5").quote_source == "ticks"
    assert settings.data_config("MT5_DEMO").quote_source == "push"


def test_every_quote_source_the_client_accepts_is_reachable():
    """A name the config can carry that the client refuses is a deploy that
    fails at connect, and one the client accepts that the config cannot carry
    is a feature nobody can turn on."""
    from till_infinity.venues.mt5.config import MT5DataClientConfig
    from till_infinity.venues.mt5.data import QUOTE_SOURCES

    for name in QUOTE_SOURCES:
        assert MT5DataClientConfig(quote_source=name).quote_source == name


def test_an_adapter_without_a_venue_field_is_one_account_per_node():
    """**A limit worth asserting rather than working around.**
    `BybitExecClientConfig` declares no `venue`, so two Bybit accounts cannot
    be two venues in one node - and the alternative, a second node, puts each
    account's positions out of the other's sight, which is the thing one
    kernel exists to avoid.

    This fails if Nautilus adds the field, which is the point: the limitation
    should stop being reported the moment it stops being true.
    """
    from nautilus_trader.adapters.bybit import BybitExecClientConfig

    fields = set(BybitExecClientConfig.__struct_fields__)
    assert "venue" not in fields, "Bybit gained a venue field - multi-account now works"
    assert "api_key" in fields, "and its credentials are still per-config"


def test_a_desk_whose_rule_cannot_trade_the_feed_is_not_registered(monkeypatch, loop):
    """**106 of 192 live desks could never produce a trade.**

    Measured on the node on 2026-11-15. Three rules carry a hard scope -
    `hurst_vpin` an allowlist, `impulse` a frozen HAR per feed, `identity` a
    currency triangle - and each one said so from its own
    `on_start` while being registered anyway. A desk that cannot fire and a
    desk with no setups write the same report line, so the silence read as a
    quiet market either way, and the dead desks spent budget against the
    machine's ceiling.

    Both halves are asserted here, because a filter with no control is
    indistinguishable from a filter that refuses everything.
    """
    from till_infinity.node import live

    monkeypatch.setenv("TRADING_VENUES", "MT5")
    # **`XAGUSD`, because it is excluded on a measurement rather than by
    # omission.** This test read `Volatility 75 Index` until 2026-11-21, when
    # that feed was admitted to `hurst_vpin` - so the premise went
    # false and the test failed for the right reason. Silver is the durable
    # choice: it was *measured* and deliberately held back, clearing the
    # trigger at the highest rate of any feed tried while sitting inside the
    # cost gate on only **71%** of bars against an admitted band of 90% to
    # 100%. A feed excluded because the spread eats the signal does not get
    # admitted by accident.
    monkeypatch.setenv("TRADING_SYMBOLS", "XAGUSD,")

    # The control first: a rule that can trade this feed is registered.
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    node = live.build()
    try:
        held = {str(strategy.id) for strategy in _desks(node)}
        assert held, "a rule that can trade this feed was dropped"
        assert all("HurstVpin" in name for name in held)
    finally:
        node.dispose()

    # And the rule whose allowlist excludes this feed reaches no node. With
    # nothing left to register, `build` refuses rather than starting empty -
    # which is the louder half of the same failure.
    monkeypatch.setenv("TRADING_STRATEGIES", "identity")
    with pytest.raises(ValueError, match="no desks"):
        live.build().dispose()


def test_the_refusal_names_the_desk_and_the_reason():
    """The list is returned rather than printed, so the caller can say it.

    A set silently smaller than the one asked for is the shape of bug this
    repository has paid for repeatedly; `desks.build`'s clip list carries the
    same contract for the same reason.
    """
    from till_infinity.node import live

    class _Desk:
        def __init__(self, name, why):
            self.id = name
            self._why = why

        def inert_reason(self):
            return self._why

    alive, refused = live._registrable(
        [_Desk("HurstVpin-X", ""), _Desk("HurstVpin-Y", "not allowed on y")]
    )

    assert [desk.id for desk in alive] == ["HurstVpin-X"]
    assert refused == ["HurstVpin-Y (not allowed on y)"]


def test_a_predicate_that_raises_does_not_stop_the_node():
    """A desk is registered when its own answer cannot be had.

    The node starting is worth more than the filter: a rule that raises here
    gets its desk built and says so, rather than taking the node down for a
    question about tidiness.
    """
    from till_infinity.node import live

    class _Angry:
        id = "AngryEdge-Z"

        def inert_reason(self):
            raise RuntimeError("no")

    alive, refused = live._registrable([_Angry()])

    assert len(alive) == 1, "a desk was dropped over an unanswerable question"
    assert refused == []


def test_a_rule_that_declares_no_predicate_is_registered_without_a_warning(caplog):
    """`nfi_v3` and every rule ported to a plain `Strategy` have no `inert_reason`. Asking
    anyway raised, and the node warned "could not ask ... whether it can trade" once per
    desk on every start, burying a real refusal among them. A rule that does declare one
    (the control) is still asked, and refused when it says so."""
    import logging

    from till_infinity.node import live

    class _Plain:
        id = "NfiV3-R_75"

    class _Declares:
        id = "HurstVpin-Y"

        def inert_reason(self):
            return "not allowed on y"

    with caplog.at_level(logging.WARNING, logger=live.log.name):
        alive, refused = live._registrable([_Plain(), _Declares()])

    assert [desk.id for desk in alive] == ["NfiV3-R_75"]
    assert refused == ["HurstVpin-Y (not allowed on y)"]
    assert "could not ask" not in caplog.text


class TestPaperExecutionBehindRealData:
    """The sandbox fills orders against another venue's live feed.

    It ships no data client, so it cannot be a venue's `kind`. It is the
    venue's `exec_kind`, and the feed stays whichever kind actually serves
    that venue - which is what makes this a third thing, distinct from both a
    backtest and trading: the data arrives at its real latency and in its real
    order, and no order leaves the process.
    """

    def test_the_two_halves_resolve_to_two_different_kinds(self, monkeypatch):
        monkeypatch.setenv("TRADING_VENUE_EXEC_BINANCE", "sandbox")

        assert venues.kind("BINANCE") == "binance"
        assert venues.exec_kind("BINANCE") == "sandbox"

        data, _ = venues.factories(venues.kind("BINANCE"))
        _, orders = venues.factories(venues.exec_kind("BINANCE"))

        assert data.__name__ == "BinanceLiveDataClientFactory"
        assert orders.__name__ == "SandboxLiveExecClientFactory"

    def test_the_execution_only_kind_has_no_data_half(self):
        """`None` rather than a raise, because the caller asks for one half.

        `live.py` refuses when the *data* kind resolves to `None`, naming both
        variables - a venue whose feed is execution-only would otherwise reach
        `add_data_client_factory(venue, None)`, and Nautilus logs a missing
        factory and carries on, which is a node that starts with no feed.
        """
        data, orders = venues.factories("sandbox")

        assert data is None
        assert orders.__name__ == "SandboxLiveExecClientFactory"

    def test_a_paper_balance_is_required_rather_than_invented(self, monkeypatch):
        """Sizing here is a fraction of equity, so the balance sets every size
        and therefore every R. A number nobody chose would decide what the run
        concluded, which is worse than a refusal."""
        monkeypatch.delenv("TRADING_SANDBOX_BALANCES_BINANCE", raising=False)

        with pytest.raises(ValueError, match="TRADING_SANDBOX_BALANCES_BINANCE"):
            venues.configs("sandbox", "BINANCE")

    def test_the_balances_are_read_as_a_list(self, monkeypatch):
        monkeypatch.setenv("TRADING_SANDBOX_BALANCES_BINANCE", "10_000 USDT, 1 BTC")

        _, config = venues.configs("sandbox", "BINANCE")

        assert config.venue == "BINANCE"
        assert config.starting_balances == ["10_000 USDT", "1 BTC"]
        assert config.base_currency is None, "unset means a multi-currency account"

    def test_the_node_refuses_a_venue_whose_feed_is_execution_only(self, monkeypatch):
        """The mistake this catches is `TRADING_VENUE_KIND_X=sandbox`, which
        reads as "venue X is paper" and actually says "venue X has no data"."""
        from till_infinity.node import live

        monkeypatch.setenv("TRADING_VENUES", "PAPER")
        monkeypatch.setenv("TRADING_VENUE_KIND_PAPER", "sandbox")
        monkeypatch.setenv("TRADING_SANDBOX_BALANCES_PAPER", "10_000 USDT")

        with pytest.raises(ValueError, match="execution-only"):
            live.build()
