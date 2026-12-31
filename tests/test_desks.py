"""Which desks a node runs, and that the two nodes run the same ones.

The last of those is the point. Nearly every hard lesson on this desk is a
measurement that did not mean what it claimed - an edge with good fills and
-98%, a 0.6365 that was overlapping touches and became 0.5092, a directional
AUC of 0.79 that collapsed to 0.51 - and all of them are the same failure: the
thing that measured and the thing that traded were not the same thing. Two
functions building two sets of desks is that failure waiting to happen, so a
test asserts they name the same ones.
"""

from __future__ import annotations

import os

import pytest

from till_infinity.facts import books
from till_infinity.node import desks, streams
from till_infinity.strategies._leaves import LEAVES


@pytest.fixture
def loop():
    """A fresh event loop, because `TradingNode` asks for one in `__init__`.

    `asyncio.get_event_loop()` raises once something earlier in the session has
    closed the loop, so these three tests passed alone and failed in the suite -
    which is the worse way round: a node that builds under `pytest tests/x.py`
    and not under `pytest` is a node whose buildability depends on what ran
    before it. Supplying one makes the dependency explicit instead.
    """
    import asyncio

    made = asyncio.new_event_loop()
    asyncio.set_event_loop(made)
    try:
        yield made
    finally:
        asyncio.set_event_loop(None)
        made.close()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """A known environment, so a developer's shell cannot change the answer.

    `TRADING_ENTRIES` and `TRADING_EXITS` are cleared because `retired_knobs`
    refuses them: a shell carrying either would make every `build` here raise
    for a reason that has nothing to do with the test.
    """
    for name in (
        "TRADING_SYMBOLS",
        "TRADING_ENTRIES",
        "TRADING_EXITS",
        "TRADING_STRATEGIES",
        "TRADING_BOOKS",
        "TRADING_INTERVALS",
    ):
        monkeypatch.delenv(name, raising=False)
    # Every per-clock scope too, for the same reason: `retired_knobs` refuses
    # them by shape rather than by name, so a shell carrying one raises here.
    for name in [key for key in os.environ if desks._by_clock(key)]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD")


def _on_symbols(monkeypatch, mapping):
    """Put rules on instruments, the way `Leaf.symbols` does.

    `mapping` names a rule's instruments; any rule it omits falls through to
    every symbol the deploy carries, which is what an empty leaf field means.
    """
    monkeypatch.setattr(
        desks,
        "symbols_of",
        lambda rule, venue=None: tuple(mapping.get(rule, ())) or desks.symbols(venue),
    )


def _on_clocks(monkeypatch, mapping=None, *, default=("15m",)):
    """Put rules on clocks, which is what `TRADING_INTERVALS` used to do.

    The rules own their clocks now, so a test that wants a particular clock
    layout declares it here. `mapping` names a rule's clocks; `default` is every
    other rule's, and standing in for the variable is exactly what it is for.
    """
    table = dict(mapping or {})
    monkeypatch.setattr(
        desks, "clocks_of", lambda rule: tuple(dict.fromkeys(table.get(rule, default)))
    )


def _rule_of(strategy) -> str:
    """Which rule a built desk is, read off the registry rather than a config.

    No config carries its rule name - the class is the identity, and
    `strategies/_leaves.py` is where the two are joined - so a test asserting
    which rules a node built has to come back through that table.
    """
    found = [leaf.rule for leaf in LEAVES if leaf.strategy is type(strategy)]
    assert len(found) == 1, f"{type(strategy).__name__} names {found} rules in LEAVES"
    return found[0]


# ------------------------------------------------------------- the vocabulary


def test_the_defaults_are_a_rule_this_layer_can_actually_feed():
    """One rule on one clock, and a rule `SUPPLIED` covers.

    A default that `unfed` names would build nothing at all: `_wanted` drops a
    rule whose config needs a field this layer cannot fill, so the node would
    start, report up and trade nothing - which is the failure three deploys
    already reached by a different route.
    """
    assert desks.rules() == ("room",)
    # The default rule brings its own clocks, so this is what it asks for.
    assert desks.intervals() == desks.clocks_of(desks.rules()[0])
    assert "room" not in desks.unfed(), desks.unfed()


def test_a_retired_knob_refuses_rather_than_selecting_nothing(monkeypatch):
    """`TRADING_ENTRIES` and `TRADING_EXITS` each named an axis of a product
    that no longer exists, and a rule now names its own entry and exit.

    Refused rather than ignored, and refused where the desks are built: a knob
    that is read by nothing looks from the outside exactly like one that works,
    so a deploy still setting `TRADING_EXITS=venue` would believe it had moved
    every stop to the venue while each rule went on trailing its own. That is
    this repository's signature failure - `TRADING_RISK_PLAN` was read, printed
    at start-up and applied by nothing for a fortnight.
    """
    for key in ("TRADING_ENTRIES", "TRADING_EXITS"):
        monkeypatch.setenv(key, "edge")
        with pytest.raises(ValueError, match=f"{key}.*a rule now names its own"):
            desks.retired_knobs()
        with pytest.raises(ValueError, match=f"{key}.*a rule now names its own"):
            desks.build("MT5")
        monkeypatch.delenv(key)

    # The control: with neither set the same call builds desks, so the refusal
    # is the knob and not the build.
    assert desks.build("MT5")[0]


def test_a_list_may_be_commas_or_spaces(monkeypatch):
    """Both spellings are in use - every deploy writes `TRADING_SYMBOLS` with
    spaces and `.env.example` writes its rules with commas - so a parser that
    took only one of them would see a single long name and refuse it."""
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin, nfi_v3")
    assert desks.rules() == ("hurst_vpin", "nfi_v3")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v3")
    assert desks.rules() == ("hurst_vpin", "nfi_v3")


def test_a_refusal_says_what_became_of_the_name(monkeypatch):
    """**The configuration production actually had on 2026-12-14.**

    `bb959095` folded the rule variants into an entry axis on 2026-12-11. Three
    days later till.env still named four of the old spellings, and the refusal
    listed all 33 rules without saying which one replaced any of them - so the
    only way to repair a deploy was to guess. Four of six configured rules had
    stopped existing and the sole symptom was a node that would not build.
    """
    monkeypatch.setenv(
        "TRADING_STRATEGIES",
        "hurst_vpin,displacement-zones,smc-bos-causal,nfi_v3,identity-arb,vol-impulse",
    )
    with pytest.raises(ValueError, match="is not a decision rule") as caught:
        desks.rules()
    said = str(caught.value)
    assert "displacement-zones is now zones, which moved to the research repository" in said
    assert "smc-bos-causal is now structure_break" in said
    assert "identity-arb is now identity" in said
    assert "vol-impulse is now impulse" in said
    # The two that were right are not accused of anything.
    assert "hurst_vpin is now" not in said
    assert "nfi_v3" not in said.split("Known:", maxsplit=1)[0]


def test_a_moved_rule_is_dropped_with_a_warning_and_the_rest_still_run(monkeypatch, caplog):
    """Production's list named `bands` when it moved out: refusing would have stopped every
    live rule over one that no longer trades. A typo beside it still raises (the control)."""
    from till_infinity.facts import books as books_of

    books_of._warn_moved.cache_clear()
    monkeypatch.setenv("TRADING_STRATEGIES", "bands,nfi_v2,room")
    with caplog.at_level("WARNING"):
        assert desks.rules() == ("nfi_v2", "room")
    assert "bands" in caplog.text
    monkeypatch.setenv("TRADING_STRATEGIES", "bands,nfi_v2,not-a-rule")
    with pytest.raises(ValueError, match="not-a-rule"):
        desks.rules()


def test_a_list_naming_only_moved_rules_raises(monkeypatch):
    """Dropping every name would build no desks, which is a node that reports up and trades
    nothing - so this refuses rather than falling back to a rule nobody asked for."""
    monkeypatch.setenv("TRADING_STRATEGIES", "bands,zones")
    with pytest.raises(ValueError, match="moved to the research repository"):
        desks.rules()


def test_a_retired_rule_says_it_was_retired_and_not_what_it_became(monkeypatch):
    """`statespace-surprise` has no replacement - the service left. A reader told
    only that the name is unknown goes looking for one; this says there is none.

    Production named it in `TRADING_STRATEGIES_1H` and `_4H` five days after the
    move, and neither ever refused a deploy because no 1h or 4h desk was built -
    a stale setting nothing read, which is the case for putting a rule's clocks
    beside the rule and deleting those variables.
    """
    monkeypatch.setenv("TRADING_STRATEGIES", "statespace-surprise")
    with pytest.raises(ValueError, match="retired with the statespace service"):
        desks.rules()


def test_an_unknown_interval_raises_with_what_it_knows():
    with pytest.raises(ValueError, match="not an interval"):
        desks.bar_type("EURUSD", "MT5", "7m")


def test_a_bar_type_is_external_because_the_venue_aggregates():
    """An `INTERNAL` type would have Nautilus build bars from ticks, and MT5's
    tick stream is *sampled* - those bars would not match the venue's own."""
    got = desks.bar_type("EURUSD", "MT5", "15m")
    assert str(got) == "EURUSD.MT5-15-MINUTE-LAST-EXTERNAL"
    assert "EXTERNAL" in str(got)


# ---------------------------------------------------------------- the desks


def test_one_desk_per_rule_and_instrument(monkeypatch):
    """The unit is (rule, instrument, interval), so a second rule doubles the
    set rather than sharing a desk with the first. Nautilus puts a
    `strategy_id` on every order, fill and position, which is what makes
    "which rule took this, on what" a fact the engine carries - the previous
    desk answered it with a broker magic number and `DEFAULT_MAGIC` being off
    by one relabelled every strategy as its neighbour."""
    _on_clocks(monkeypatch)
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v3")
    built, clipped = desks.build("MT5")
    assert len(built) == 4, "two symbols x two rules"
    assert not clipped
    assert {type(s).__name__ for s in built} == {"HurstVpin", "NfiV3"}
    assert {_rule_of(s) for s in built} == {"hurst_vpin", "nfi_v3"}


#: Rules fed by a REST poll on a clock timer rather than by a subscription, and why.
TIMED = {"UpbitListing": "reads Upbit's market board and the venues' REST klines every minute"}


def test_what_is_built_can_actually_decide(monkeypatch):
    """**A desk that overrides no handler is registered, subscribed and inert.**

    `_leaves.LEAVES` holds classes and `build` instantiates whichever the rule
    names, so a class inheriting every handler from `Strategy` would be
    registered, subscribed and silent - and a node full of them looks exactly
    like a quiet market. The precursor of this bug built the bare entry
    mechanism with no decision in front of it, and every desk raised on the
    first proposal it was handed with nothing saying so.

    Each rule therefore has to override the handler its own data arrives on:
    `on_bar` for the seven bar rules, `on_order_book_deltas` for the maker.
    """
    from nautilus_trader.trading.strategy import Strategy

    monkeypatch.setenv("TRADING_STRATEGIES", " ".join(desks.RULES))
    built, _ = desks.build("MT5")
    assert built, "nothing was built, so nothing was asserted"
    handlers = ("on_bar", "on_quote_tick", "on_trade_tick", "on_order_book_deltas")

    def overridden(cls: type) -> list[str]:
        return [h for h in handlers if getattr(cls, h) is not getattr(Strategy, h)]

    for strategy in built:
        name = type(strategy).__name__
        if name in TIMED:
            # Its data is REST read on its own timer, so no handler is the honest shape.
            assert type(strategy).on_start is not Strategy.on_start, f"{name} starts no timer"
            continue
        assert overridden(type(strategy)), f"{name} takes every handler from Strategy"

    # The control, because an identity comparison that was never equal would
    # pass for anything: a subclass that overrides nothing has to read as
    # overriding nothing.
    class Inert(Strategy):
        pass

    assert overridden(Inert) == []


def test_a_rule_this_layer_cannot_feed_is_named_rather_than_dropped(monkeypatch):
    """**A set silently smaller than the one asked for is the shape of bug this
    desk has paid for repeatedly** - a min-events guard once dropped 141 of 146
    feeds and made 0.9 sigma look like 4.8.

    `_wanted` skips a rule whose config requires a field beyond `SUPPLIED`, so
    a deploy can name one, pass every check and never run it. Today that is
    `impulse`, which wants a four-hour bar nothing writes, and `identity`,
    which wants two legs the FX store holds no crosses for: both are real rules
    with real tests and what is absent is the data. `unfed` is what makes the
    absence readable, so it has to name exactly what `build` leaves out - the
    two derived separately is how the explanation and the omission come apart.
    """
    # One clock and the deploy's own instruments for every rule, because the
    # ceiling scales with the core count: a rule naming its own eighteen
    # indices overflowed CI's smaller ceiling while passing on a bigger box.
    # The assertion here is about naming, not budget.
    _on_clocks(monkeypatch)
    _on_symbols(monkeypatch, {})
    # Room for every rule whatever the runner's cores, or each new rule clips the last.
    monkeypatch.setenv("TRADING_DESKS_PER_CORE", "64")
    cannot = desks.unfed()
    assert cannot, "nothing was named, so nothing was asserted"
    assert set(cannot) < set(desks.RULES), "every rule unfeedable would build no desks at all"
    assert all(missing for missing in cannot.values()), cannot

    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    monkeypatch.setenv("TRADING_STRATEGIES", " ".join(desks.RULES))
    built, clipped = desks.build("MT5")
    assert not clipped
    assert {_rule_of(s) for s in built} == set(desks.RULES) - set(cannot)


def test_an_unknown_rule_raises_rather_than_running_nothing(monkeypatch):
    """A typo that silently runs nothing is a node that reports up and trades
    nothing, which is on record from three deploys that were built, tagged,
    health-checked and ran none of the code they claimed."""
    monkeypatch.setenv("TRADING_STRATEGIES", "statespace-surprize")
    with pytest.raises(ValueError, match=r"not a\s+decision rule"):
        desks.rules()


# `test_the_exit_override_replaces_the_rule_s_own_everywhere` was here. It was
# fed by `TRADING_EXITS`, which swapped one of two exit mechanism classes into
# every leaf; a rule now holds its own exit through `strategies/_exit.py` and
# there is no second mechanism to select. The knob's refusal is asserted by
# `test_a_retired_knob_refuses_rather_than_selecting_nothing`.


def test_every_desk_gets_a_distinct_tag(monkeypatch):
    """Left unset the desks share one `order_id_tag`, so Nautilus generates
    colliding client order ids and the `strategy_id` that was the whole
    argument for the carve-up names several desks at once."""
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v3")
    built, _ = desks.build("MT5")
    tags = [s.order_id_tag for s in built]
    ids = [str(s.id) for s in built]
    assert len(set(tags)) == len(tags), tags
    assert len(set(ids)) == len(ids), ids
    assert "None" not in " ".join(ids)


def test_a_tag_is_stable_across_processes():
    """**`crc32`, not `hash`.** Python randomises `hash` of a `str` per
    process unless `PYTHONHASHSEED` is fixed - three runs gave 619, 480 and
    849 for the same rule. A tag derived from it changes on every restart,
    which orphans every open order - not because Nautilus reads the tag
    (`get_tag()` is used only to build order ids) but because the tag composes
    the `strategy_id` the cache indexes every order, fill and position by.
    """
    import subprocess
    import sys

    script = (
        "import os;"
        "os.environ['TRADING_SYMBOLS']='EURUSD';"
        "from till_infinity.node import desks;"
        "print(desks.build('MT5')[0][0].order_id_tag)"
    )
    seen = {
        subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=True
        ).stdout.strip()
        for _ in range(3)
    }
    assert len(seen) == 1, f"the tag moved between processes: {seen}"


def test_the_set_is_bounded_by_the_machine(monkeypatch):
    _on_clocks(monkeypatch)
    monkeypatch.setenv("TRADING_SYMBOLS", " ".join(f"SYM{i}" for i in range(20)))
    built, clipped = desks.build("MT5", limit=5)
    assert len(built) == 5
    assert len(clipped) == 15


def test_what_was_clipped_is_returned_and_not_swallowed(monkeypatch):
    """A set silently smaller than the one asked for is the shape of bug this
    desk has paid for repeatedly: a min-events guard once dropped 141 of 146
    feeds and made 0.9 sigma look like 4.8."""
    _on_clocks(monkeypatch)
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    built, clipped = desks.build("MT5", limit=1)
    assert len(built) == 1
    assert clipped == ["room/GBPUSD", "room/USDJPY"]


def test_the_ceiling_never_reaches_zero():
    """A live node with no strategies connects, reconciles, reports healthy and
    trades nothing."""
    assert desks.ceiling() >= 1


def test_no_symbols_builds_nothing_rather_than_guessing(monkeypatch):
    monkeypatch.delenv("TRADING_SYMBOLS", raising=False)
    built, clipped = desks.build("MT5")
    assert built == []
    assert clipped == []


# ------------------------------------------------- live and backtest agree


def test_the_live_and_backtest_sets_name_the_same_desks(monkeypatch):
    """The test this module exists for.

    `BacktestRunConfig` is serialisable and holds a path and a config dict,
    where a live node takes an instance - two shapes, and building them from
    two pieces of code is how a backtest comes to measure a desk that is not
    the one deployed.
    """
    _on_clocks(monkeypatch)
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v3 nfi_v6")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    live, live_clipped = desks.build("MT5")
    back, back_clipped = desks.importable("MT5")

    assert len(live) == len(back) == 9
    assert live_clipped == back_clipped
    assert [s.order_id_tag for s in live] == [c.config["order_id_tag"] for c in back]
    assert [type(s).__name__ for s in live] == [c.strategy_path.rsplit(":", 1)[1] for c in back]
    assert [str(s.config.instrument_id) for s in live] == [c.config["instrument_id"] for c in back]
    assert [str(s.config.bar_type) for s in live] == [c.config["bar_type"] for c in back]


def test_the_importable_paths_build_what_a_backtest_would_build(monkeypatch):
    """A path that does not resolve is a backtest that fails at run time,
    which is the one place a typo is most expensive.

    Resolved through Nautilus's own factories rather than by hand. **These are
    the functions `BacktestNode` calls**, so they settle the whole question
    and not the importable half of it: the config dict has to satisfy the
    config class, and the strategy has to accept that config. A path can
    import and still not build - a required field left out of the dict is the
    common way - and `hasattr` on the resolved module, which is what used to
    stand here, cannot see any of it.
    """
    from nautilus_trader.common.actor import Actor
    from nautilus_trader.common.config import ActorFactory
    from nautilus_trader.trading.config import StrategyFactory
    from nautilus_trader.trading.strategy import Strategy

    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v3 nfi_v6")
    back, _ = desks.importable("MT5")
    assert back, "nothing to resolve, so nothing was asserted"
    for config in back:
        made = StrategyFactory.create(config)
        assert isinstance(made, Strategy), config.strategy_path
        assert type(made).__name__ == config.strategy_path.rsplit(":", 1)[1]
        assert type(made.config).__name__ == config.config_path.rsplit(":", 1)[1]

    for actor in desks.importable_actors("MT5"):
        assert isinstance(ActorFactory.create(actor), Actor), actor.actor_path


def test_the_derived_name_is_the_id_nautilus_assigns(monkeypatch):
    """**The join between a measurement and a promotion.** `LadderActor`
    counts a candidate's episodes with `positions_closed(strategy_id=...)`, so
    a discovery run delivering under any other name delivers one the loop can
    never find a sample for - held for want of episodes while the strategy it
    names trades beside it.

    Asserted against each strategy's own `id`, built through the factory
    `BacktestNode` uses, rather than against the formula. The formula is
    Nautilus's and could change under us; a test that restated it would agree
    with `strategy_name` and with nothing else.
    """
    from nautilus_trader.trading.config import StrategyFactory

    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v3 nfi_v6")
    back, _ = desks.importable("MT5")
    assert back, "nothing to name, so nothing was asserted"
    for config in back:
        assert desks.strategy_name(config) == str(StrategyFactory.create(config).id)


def test_a_name_without_a_tag_is_still_a_name():
    """A config carrying no `order_id_tag` would otherwise be named with a
    trailing dash, which is not an id Nautilus would ever assign and so could
    not be matched to anything."""
    from nautilus_trader.trading.config import ImportableStrategyConfig

    bare = ImportableStrategyConfig(
        strategy_path="till_infinity.strategies.nfi.hurst_vpin:HurstVpin",
        config_path="till_infinity.strategies.nfi.hurst_vpin:HurstVpinConfig",
        config={},
    )
    assert desks.strategy_name(bare) == "HurstVpin"


def test_the_basket_is_an_actor_rather_than_a_desk():
    """Its whole subject is other strategies' positions."""
    found = desks.actors("MT5")
    # `DayGuard` is here too because `.env.example` sets a daily loss limit
    # and the guard registers wherever one is. Both are actors for the same
    # reason: their subject is the account, not any one rule.
    assert [type(a).__name__ for a in found] == ["BasketExit", "DayGuard"]


# ----------------------------------------------------------- the nodes build


def test_the_live_node_builds_with_its_desks_on_it(monkeypatch, loop):
    """**This could never have been built before.**

    `live.settings` used `RiskEngineConfig`, and the kernel raises
    `Cannot use RiskEngineConfig in a 'live' environment` from its
    constructor - so the node was unbuildable and nothing caught it, because
    nothing constructed one. The same shape as the three deploys that were
    built, tagged, health-checked and ran none of the code they claimed: every
    check read our own side of the wire.
    """
    _on_clocks(monkeypatch)
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin nfi_v3")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    from till_infinity.node import live

    node = live.build()
    try:
        ids = [str(s.id) for s in node.trader.strategies()]
        assert len(ids) == 5, "two symbols x two rules, and the book's sweeper"
        assert "Sweeper-BOOK" in ids
        # `BasketExit-MT5` and not `BasketExit`: the id carries the venue
        # because Nautilus requires actor ids to be unique in a trader, and
        # two venues both adding a bare `BasketExit` is refused.
        #
        # The other four are **on by default**, and each existed for a while
        # without ever being registered: so every alert went nowhere, the
        # container's probe had no source, and the only durable record of a
        # trade was whatever a strategy chose to write about it.
        assert {str(a.id) for a in node.trader.actors()} == {
            "BasketExit-MT5",
            "DayGuard-MT5",
            "CachePersister",
            "Diagnostics",
            "Heartbeat",
            "Announcer",
            "TradeAlerts",
            "Retention",
            "Shutdown",
        }
    finally:
        node.dispose()


def test_a_live_node_with_no_desks_refuses_to_build(monkeypatch, loop):
    """It would connect, reconcile, report healthy and trade nothing."""
    monkeypatch.delenv("TRADING_SYMBOLS", raising=False)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    from till_infinity.node import live

    with pytest.raises(ValueError, match="no desks to run"):
        live.build()


def test_the_cpu_quota_is_read_from_the_cgroup(tmp_path):
    """**`sched_getaffinity` does not see `--cpus`.**

    It reflects `--cpuset-cpus`, which pins *which* CPUs a container may use,
    not `--cpus`, which caps *how much*. tis gives the container `cpu.max` of
    `150000 100000` - 1.5 cores - and `os.cpu_count()`, `sched_getaffinity`
    and therefore `cores()` all report 2. Measured on 2026-11-06 the desk was
    throttled 55 times in fourteen minutes while believing it had a third more
    CPU than it did.
    """
    from till_infinity.node.data import sizing

    (tmp_path / "cpu.max").write_text("150000 100000\n")
    assert sizing.cpu_quota(tmp_path) == pytest.approx(1.5)

    (tmp_path / "cpu.max").write_text("max 100000\n")
    assert sizing.cpu_quota(tmp_path) is None, "an unlimited quota is not a limit"

    (tmp_path / "cpu.max").unlink()
    cpu = tmp_path / "cpu"
    cpu.mkdir()
    (cpu / "cpu.cfs_quota_us").write_text("180000\n")
    (cpu / "cpu.cfs_period_us").write_text("100000\n")
    assert sizing.cpu_quota(tmp_path) == pytest.approx(1.8), "cgroup v1"

    (cpu / "cpu.cfs_quota_us").write_text("-1\n")
    assert sizing.cpu_quota(tmp_path) is None, "v1 says -1 for unlimited"


def test_a_box_with_no_quota_is_unchanged(monkeypatch):
    """The budget is the core count where nothing caps it, and **exactly** an
    integer - `test_the_desk_ceiling_can_be_raised_on_a_measured_box` asserts
    the ceiling triples when the multiplier does, which only holds without a
    rounding step in between."""
    from till_infinity.node.data import sizing

    monkeypatch.setattr(sizing, "cpu_quota", lambda *_: None)
    assert sizing.cpu_budget() == float(sizing.cores())
    assert sizing.cpu_budget().is_integer()


def test_the_ceiling_scales_with_the_quota_not_the_core_count(monkeypatch):
    """A fractional budget gives a fractional ceiling, floored.

    1.5 cores at 24 desks a core is 36, not the 48 the desk believed it had
    while 46 of them already took the fold to 95% of the quota.
    """
    from till_infinity.node import desks

    monkeypatch.delenv("TRADING_DESKS_PER_CORE", raising=False)
    monkeypatch.setattr(desks.sizing, "cpu_budget", lambda: 1.5)
    monkeypatch.setattr(desks.sizing, "cpu_quota", lambda *_: 1.5)
    assert desks.ceiling() == int(1.5 * desks.PER_CORE)

    monkeypatch.setenv("TRADING_DESKS_PER_CORE", "24")
    assert desks.ceiling() == 36, "1.5 cores x 24 is 36 desks, not 48"


def test_the_desk_ceiling_can_be_raised_on_a_measured_box(monkeypatch):
    """**It was the binding constraint on a wider instrument list.**

    `PER_CORE` is 8 and the instance has two cores, so sixteen desks - which at
    two rules a symbol is **eight symbols**. Twenty-one were configured on
    2026-11-04 and twenty-six desks were clipped, every index among them, while
    the container sat at 6.8% CPU and 182MiB of 2.6GiB and the clipped symbols
    still paid for their feed and their fold.

    The default does not move: this number protects against late quotes, and
    late quotes are the one input every gate trusts. What changes is that a box
    which has been *measured* can say so.

    **And the measurement above was the wrong one.** "6.8% CPU" was an
    average, and the average is not what runs out. Sampled properly on
    2026-11-06 - one second at a time, across a bar boundary - the desk sits
    at 0.195 cores and the fold spikes to **1.429**, 95% of the 1.5 the
    container is given, for about five seconds while every feed folds on the
    same boundary. The cgroup had already recorded `nr_throttled 55`. So 24 a
    core was set from a number that could not see the constraint, and a
    *measured* box means a burst measured at a boundary, not an idle reading.
    """
    from till_infinity.node import desks

    monkeypatch.delenv("TRADING_DESKS_PER_CORE", raising=False)
    base = desks.ceiling()
    assert base == max(1, desks.sizing.cores() * desks.PER_CORE)

    monkeypatch.setenv("TRADING_DESKS_PER_CORE", str(desks.PER_CORE * 3))
    assert desks.ceiling() == base * 3

    # Never zero, whatever is asked: a live node with no strategies is a node
    # that reports up and trades nothing.
    monkeypatch.setenv("TRADING_DESKS_PER_CORE", "0")
    assert desks.ceiling() >= 1

    # And junk falls back to the default rather than to zero.
    monkeypatch.setenv("TRADING_DESKS_PER_CORE", "lots")
    assert desks.ceiling() == base


# `test_statespace_is_only_added_when_it_is_configured` was here. It was fed by
# the statespace fold, which published the proposals three rules consumed and
# was the one actor `live._actors` added conditionally; the fold and those rules
# retired, so no actor is conditional on a bar list any more and there is
# nothing for the claim to be about. The default set is asserted by
# `test_the_live_node_builds_with_its_desks_on_it`.


def test_the_alerts_can_be_switched_off_without_the_record(monkeypatch, loop):
    """Off by name rather than on by name, and one name per actor.

    A node that trades without a record is a node whose every refusal went to a
    debug log and whose every alert went nowhere, and the failure is silent
    either way - so these are registered by default and a deploy that
    genuinely wants one of them gone says so, where the cost of forgetting is a
    loud duplicate rather than a silent absence.

    One switch per actor, because they record different things from different
    sources: `ALERTS_OFF` silences what a person is told, and the ledger that
    carries the venue's own accounting stays.
    """
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setenv("ALERTS_OFF", "1")

    from till_infinity.node import live

    node = live.build()
    try:
        # `Heartbeat` is not switched off here: the status file is what a
        # container's probe reads, and a deploy that silenced the alerts should
        # not also silence the thing that says the node is alive. `Diagnostics`
        # is not either, and for the same reason: it reads the broker and says
        # one line a period, and the defect it was built for was silent in
        # every internal signal for twenty-one days. Each has its own name.
        assert sorted(str(a.id) for a in node.trader.actors()) == [
            "BasketExit-MT5",
            "CachePersister",
            "DayGuard-MT5",
            "Diagnostics",
            "Heartbeat",
            "Retention",
            "Shutdown",
        ]
    finally:
        node.dispose()


def test_the_cache_store_can_be_switched_off_by_its_own_name(monkeypatch, loop):
    """**A sweep is the reason it has a switch.** The file is per-box rather
    than per-run, so a few thousand backtests each writing every order they
    place accumulate in one place - and a measurement run has no use for the
    rows. `CACHE_STORE_OFF` takes only the record, which is the opposite
    pairing to `ALERTS_OFF` leaving the record alone.
    """
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setenv("CACHE_STORE_OFF", "1")

    from till_infinity.node import live

    node = live.build()
    try:
        names = {str(a.id) for a in node.trader.actors()}
        assert "CachePersister" not in names
        assert "Announcer" in names, "its own switch, and it takes only itself"
    finally:
        node.dispose()


def test_the_backtest_record_is_not_the_live_file(monkeypatch):
    """**No column distinguishes a backtest order from a traded one.**
    `orders` and `positions` carry no `trader_id`, so a run writing into the
    desk's own file would leave rows there that read as real trades - and
    `judge-the-desk-on-the-broker-not-the-journal` is what that costs. It also
    keeps the live desk's write-ahead log single.
    """
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    monkeypatch.delenv("CACHE_STORE_OFF", raising=False)
    monkeypatch.delenv("BACKTEST_CACHE_DB", raising=False)

    from till_infinity.node import desks
    from till_infinity.utils import db as shared_db

    found = [a for a in desks.importable_actors("MT5") if a.actor_path.endswith("CachePersister")]
    assert len(found) == 1, "the backtest path keeps the same record the live one does"
    where = found[0].config["path"]
    assert where != shared_db.DEFAULT_DB, "a backtest must not write into the desk's file"
    assert "backtest" in where, where


def test_the_backtest_venue_is_the_instruments_own(monkeypatch):
    """It was fixed at MT5 while the desks were built from the instrument's
    venue, so a backtest on `EURUSD.SIM` got a venue called MT5 and the
    instrument would never have resolved."""
    from till_infinity.node.data import backtest

    for instrument in ("EURUSD.SIM", "EURUSD.MT5"):
        monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
        config = backtest.desk_config(instrument)
        assert config.venues[0].name == instrument.rsplit(".", 1)[-1]
        assert config.engine.strategies[0].config["instrument_id"] == instrument


def test_a_backtest_with_no_desks_refuses_rather_than_reporting_nothing(monkeypatch):
    """A result computed from no trades is still a result, which is the
    problem."""
    monkeypatch.delenv("TRADING_SYMBOLS", raising=False)

    from till_infinity.node.data import backtest

    with pytest.raises(ValueError, match="no desks"):
        backtest.desk_config("EURUSD.SIM")


# --------------------------------------------------- the one gate that costs money


@pytest.mark.parametrize("unset", ["", "0", "false", "no"])
def test_a_node_that_is_not_armed_denies_every_order(monkeypatch, loop, unset):
    """**`TRADING_LIVE` or no orders**, and the regression that put it here.

    `TRADING_LIVE` has always been the desk's arming switch: the retired
    `service.py` chose a paper book without it. When that path retired on
    2026-11-01 the switch went with it, and this node registered the MT5
    execution client unconditionally - so a host with `TRADING_SYMBOLS` set
    and `TRADING_LIVE` unset would have sent **real orders** where the same
    environment used to paper-trade. Nothing failed; a control was simply
    gone, which is why the test is per state rather than per line.

    Driven through `_execute_command` rather than `execute` on purpose:
    `LiveRiskEngine.execute` enqueues onto a loop that is not running here,
    and `_execute_command` is the handler that queue drains into - the same
    path, minus the wait.
    """
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.factories import OrderFactory
    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.execution.messages import SubmitOrderList
    from nautilus_trader.model.enums import OrderSide, TradingState
    from nautilus_trader.model.identifiers import StrategyId, TraderId
    from nautilus_trader.model.objects import Price, Quantity
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    if unset:
        monkeypatch.setenv("TRADING_LIVE", unset)
    else:
        monkeypatch.delenv("TRADING_LIVE", raising=False)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    from till_infinity.node import live

    node = live.build()
    try:
        assert node.kernel.risk_engine.trading_state == TradingState.HALTED

        venue = node.trader.strategies()[0].config.instrument_id.venue
        eurusd = TestInstrumentProvider.default_fx_ccy("EUR/USD", venue)
        node.kernel.cache.add_instrument(eurusd)
        factory = OrderFactory(
            trader_id=TraderId("TILL-001"),
            strategy_id=StrategyId("S-1"),
            clock=TestClock(),
        )
        bracket = factory.bracket(
            instrument_id=eurusd.id,
            order_side=OrderSide.BUY,
            quantity=Quantity.from_int(1_000),
            sl_trigger_price=Price.from_str("1.0900"),
            tp_price=Price.from_str("1.1100"),
        )

        # The denial is an `OrderDenied` sent to `ExecEngine.process`, so the
        # assertion reads the events rather than the orders: the live exec
        # engine queues them, and a status still `INITIALIZED` means the
        # event has not been applied yet, not that nothing was denied.
        seen: list[object] = []
        bus = node.kernel.msgbus
        bus.deregister(endpoint="ExecEngine.process", handler=node.kernel.exec_engine.process)
        bus.register(endpoint="ExecEngine.process", handler=seen.append)

        node.kernel.risk_engine._execute_command(
            SubmitOrderList(
                trader_id=TraderId("TILL-001"),
                strategy_id=StrategyId("S-1"),
                order_list=bracket,
                command_id=UUID4(),
                ts_init=0,
            )
        )

        # Every leg, not just the entry: a bracket whose stop was denied and
        # whose entry was not is worse than no order at all.
        assert len(seen) == len(bracket.orders) == 3
        assert {type(event).__name__ for event in seen} == {"OrderDenied"}
        assert {event.reason for event in seen} == {"TradingState.HALTED"}
    finally:
        node.dispose()


def test_trading_live_arms_the_node(monkeypatch, loop):
    """The other half, because a gate that is always closed is not a gate."""
    from nautilus_trader.model.enums import TradingState

    monkeypatch.setenv("TRADING_LIVE", "1")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    from till_infinity.node import live

    node = live.build()
    try:
        assert node.kernel.risk_engine.trading_state == TradingState.ACTIVE
    finally:
        node.dispose()


# --------------------------------------------- symbols whose names have spaces


def test_a_synthetic_name_is_one_symbol_and_not_three(monkeypatch):
    """**Deriv's synthetics all have spaces in their names**, and the splitter
    used to treat a space and a comma alike - so `Volatility 75 Index` became
    the three symbols `Volatility`, `75` and `Index`.

    Nothing raised: `Symbol("75")` is valid and the instrument simply never
    resolves, so the node came up, registered three desks and traded none of
    them. That is the same failure shape as the three deploys on 2026-10-09
    which were health-checked and ran none of the code they claimed.
    """
    monkeypatch.setenv("TRADING_SYMBOLS", "Volatility 75 Index,Boom 1000 Index")
    assert desks.symbols() == ("Volatility 75 Index", "Boom 1000 Index")


def test_one_spaced_name_needs_a_trailing_comma(monkeypatch):
    """Which is what a hand-edited env file tends to look like anyway, and the
    only unambiguous way to say "this is one name"."""
    monkeypatch.setenv("TRADING_SYMBOLS", "Volatility 75 Index,")
    assert desks.symbols() == ("Volatility 75 Index",)


def test_space_separated_names_still_work(monkeypatch):
    """Every existing deploy and test writes `EURUSD GBPUSD`, so commas only
    take over when there is a comma."""
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD")
    assert desks.symbols() == ("EURUSD", "GBPUSD")


def test_a_torn_name_refuses_rather_than_quoting_a_number(monkeypatch):
    """No broker lists a symbol called `75`, so a bare number among the parts
    is evidence a name was torn apart. A clear error costs a deploy a restart;
    the silent version cost three desks on instruments that do not exist."""
    monkeypatch.setenv("TRADING_SYMBOLS", "Volatility 75 Index")
    with pytest.raises(ValueError, match="torn apart"):
        desks.symbols()


def test_a_desk_builds_for_a_synthetic(monkeypatch, loop):
    """End to end, because the name survives `Symbol`, `InstrumentId` and
    `BarType` individually and the question is whether it survives all three
    plus the strategy id."""
    _on_clocks(monkeypatch)
    monkeypatch.setenv("TRADING_SYMBOLS", "Volatility 75 Index,")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    built, clipped = desks.build("MT5")
    assert not clipped
    assert len(built) == 1
    config = built[0].config
    assert config.instrument_id.symbol.value == "Volatility 75 Index"
    # The bar type is the one the data client subscribes with, and a name that
    # round-trips through `BarType.from_str` is the whole requirement.
    assert str(config.bar_type).startswith("Volatility 75 Index.MT5-")


def test_two_synthetics_get_different_strategy_ids(monkeypatch, loop):
    """`strategy_id` is what Nautilus carries on every order, fill and
    position, so a collision would relabel one synthetic as the other - the
    magic-number bug the whole carve-up was done to make impossible.

    Read off `strategy.id` and not `config.strategy_id`, which is `None`:
    the id is assigned by the framework from the class and the
    `order_id_tag`, and asserting on the config field would pass for any two
    desks at all.
    """
    _on_clocks(monkeypatch)
    monkeypatch.setenv("TRADING_SYMBOLS", "Volatility 75 Index,Volatility 100 Index")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    built, _ = desks.build("MT5")
    assert len(built) == 2
    ids = {str(strategy.id) for strategy in built}
    assert ids == {
        "Room-Volatility 75 Index_ROM",
        "Room-Volatility 100 Index_ROM",
    }
    # The three letters are the rule's and are the same on both, so the symbol
    # is what distinguishes these. Both halves matter: a tag-only id would
    # collide across symbols, and a symbol-only id would collide across the
    # rules running on one symbol.
    #
    # **Joined with `_` and not `-`, and these two desks are why.** They were
    # `...-Volatility 75 Index-E270` and `...-Volatility 100 Index-E270`, two
    # distinct `strategy_id`s - and `StrategyId.get_tag()` returns only what
    # follows the last hyphen, so both named their orders `E270` and collided
    # the moment they proposed on the same bar close. This assertion passing
    # is what made that look impossible; see
    # `test_two_desks_never_generate_the_same_order_id`.
    tags = {strategy.config.order_id_tag for strategy in built}
    assert len(tags) == 2


def test_two_desks_never_generate_the_same_order_id(monkeypatch):
    """**Distinct `strategy_id`s are not enough.**

    Nautilus namespaces order ids on `StrategyId.get_tag()`, which returns
    only the text after the **last** hyphen - and `_tag` put the symbol first
    and the rule hash last, so `EdgeEntry-EURUSD-E287` and
    `EdgeEntry-GBPUSD-E287` are two desks whose ids share one namespace.
    Each carries its own `OrderFactory` with its own counter starting from
    its own cached count, so both call their first bracket `-1`; the datetime
    tag has one-second resolution, so two desks proposing on the same bar
    close produce byte-identical ids and the second is denied `duplicate
    OrderListId`. `_deny_order_list` denies every leg, so each collision is
    three denials.

    That is what happened on the night of 2026-11-05: three brackets refused
    with retcode 10018 on index feeds whose session had ended, and nine
    denials behind them - three collided brackets, not a retry. Nothing in
    this repository retries a refused order.

    With a venue qualifier it is worse: `EURUSD-E287-MT5` tags on `MT5`, so
    every desk on the venue shares one namespace.

    `test_every_desk_gets_a_distinct_tag` passed throughout, because distinct
    tags and distinct `strategy_id`s were never the property that mattered.
    """
    from nautilus_trader.common.component import TestClock
    from nautilus_trader.common.generators import ClientOrderIdGenerator, OrderListIdGenerator
    from nautilus_trader.model.identifiers import TraderId

    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD US500")
    built, _ = desks.build("MT5")
    assert len(built) >= 2, "need at least two desks to collide"

    seats = [s.id.get_tag() for s in built]
    assert len(set(seats)) == len(seats), (
        f"desks share an order-id namespace: {sorted(seats)} from {[str(s.id) for s in built]}"
    )

    # The consequence, measured the way production meets it: one clock, so
    # every desk is proposing in the same second.
    trader, clock = TraderId("TRADER-001"), TestClock()
    lists = [OrderListIdGenerator(trader, s.id, clock, 0).generate() for s in built]
    orders = [ClientOrderIdGenerator(trader, s.id, clock, 0).generate() for s in built]
    assert len(set(lists)) == len(lists), f"colliding order list ids: {sorted(map(str, lists))}"
    assert len(set(orders)) == len(orders), (
        f"colliding client order ids: {sorted(map(str, orders))}"
    )


def test_a_venue_qualified_tag_is_also_unique(monkeypatch):
    """The multi-venue shape, which collided hardest: tagging on the venue put
    every desk on the venue into one namespace."""
    from nautilus_trader.model.identifiers import StrategyId

    from till_infinity.node.desks import _tag

    seats = {
        StrategyId(f"HurstVpin-{_tag('HVP', symbol, 'MT5')}").get_tag()
        for symbol in ("EURUSD", "GBPUSD", "US500")
    }
    assert len(seats) == 3, f"venue-qualified desks share a namespace: {sorted(seats)}"


# ------------------------------------------------- one desk per timeframe


def test_every_configured_interval_gets_its_own_desk(monkeypatch):
    """**`TRADING_INTERVALS` was plural in its name and singular at the point of
    use.** Three call sites read `intervals()[0]` and dropped the rest, so a
    deploy asking for `15m,1h,4h` got 15m desks and said nothing - the "set
    silently smaller than the one asked for" failure this module raises on
    everywhere else, in the one place it was this module's own doing.
    """
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    _on_clocks(monkeypatch, default=("15m", "1h", "4h"))
    built, clipped = desks.build("MT5")
    assert not clipped
    assert len(built) == 3, "one symbol x one rule x three clocks"
    assert {str(s.config.bar_type) for s in built} == {
        "EURUSD.MT5-15-MINUTE-LAST-EXTERNAL",
        "EURUSD.MT5-1-HOUR-LAST-EXTERNAL",
        "EURUSD.MT5-4-HOUR-LAST-EXTERNAL",
    }

    # The control: one clock still builds exactly one desk, so the three above
    # are the configuration being read and not a fan-out that always happens.
    _on_clocks(monkeypatch, default=("15m",))
    alone, _ = desks.build("MT5")
    assert [str(s.config.bar_type) for s in alone] == ["EURUSD.MT5-15-MINUTE-LAST-EXTERNAL"]


def test_a_repeated_interval_is_one_desk_rather_than_a_collision(monkeypatch):
    """Two desks on one bar type share a tag, and Nautilus refuses the second
    with `Already registered a strategy with ID` - so a doubled name in the
    environment would take the node down rather than build a duplicate."""
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    _on_clocks(monkeypatch, default=("15m", "4h", "15m"))
    assert desks.intervals() == ("15m", "4h")
    built, _ = desks.build("MT5")
    assert len(built) == 2


def test_the_base_clock_keeps_the_tag_its_open_orders_are_indexed_by(monkeypatch):
    """**Adding a timeframe must not rename the desks already running.**

    A tag composes the `strategy_id` that the cache indexes every order, fill
    and position by, so a desk whose tag moves orphans whatever the previous
    run left open. Suffixing whenever the list has more than one name would
    have renamed the 15m desk the moment `4h` was added beside it; keyed on the
    clock itself, the 15m desk's tag does not depend on what else is deployed.
    """
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    _on_clocks(monkeypatch, default=("15m",))
    (alone,), _ = desks.build("MT5")
    assert "15m" not in alone.order_id_tag

    _on_clocks(monkeypatch, default=("15m", "1h", "4h"))
    built, _ = desks.build("MT5")
    tags = [s.order_id_tag for s in built]
    assert len(set(tags)) == len(tags), f"two desks on one namespace: {tags}"
    assert alone.order_id_tag in tags, "the 15m desk was renamed by adding a slower one"
    assert sorted(t for t in tags if t != alone.order_id_tag) == [
        f"{alone.order_id_tag}_1h",
        f"{alone.order_id_tag}_4h",
    ]


def test_a_slower_desk_is_charged_less_than_a_faster_one():
    """**A desk's recurring cost is a bar close**, and a 4h desk does that work
    once for every sixteen a 15m desk does. Charging them the same made the
    ceiling the wrong meter for a multi-interval deploy: it would clip cheap
    desks to protect against a cost they do not impose."""
    assert desks.cost_of("15m") == 1.0
    assert desks.cost_of("1h") == 0.25
    assert desks.cost_of("4h") == 0.0625
    # An activity clock has no span, so it is charged full freight rather than
    # guessed at - a tick clock can close faster than any time bar.
    assert desks.cost_of("500tick") == 1.0


def test_the_ceiling_admits_more_slow_desks_than_fast_ones(monkeypatch):
    """The ceiling is a budget in 15m-desk equivalents, so the same box carries
    four 1h desks for the price of one 15m desk. Measured on tis: 46 desks at
    15m took the fold to 1.429 of a 1.5-core quota, which is where both the
    number and its unit come from."""
    monkeypatch.setenv("TRADING_SYMBOLS", " ".join(f"SYM{i}" for i in range(40)))

    _on_clocks(monkeypatch, default=("15m",))
    fast, _ = desks.build("MT5", limit=4)
    assert len(fast) == 4, "four 15m desks spend the whole budget"

    _on_clocks(monkeypatch, default=("1h",))
    slow, _ = desks.build("MT5", limit=4)
    assert len(slow) == 16, "a 1h desk costs a quarter, so the same budget buys four times as many"


def test_a_full_box_drops_whole_symbols_and_never_a_whole_timeframe(monkeypatch):
    """**Whatever order the fan-out is spent in decides what a full box loses.**

    A symbol that is not traded is visible in the clipped list and in the log
    line. A timeframe missing from every symbol would look exactly like the
    `intervals()[0]` bug this change removes, and would be found the same way -
    by nobody. So the interval is innermost and the clip is a suffix.
    """
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD,GBPUSD,USDJPY")
    _on_clocks(monkeypatch, default=("15m", "1h"))
    built, clipped = desks.build("MT5", limit=1.25)

    traded = {str(s.config.instrument_id.symbol) for s in built}
    assert traded == {"EURUSD"}, "the budget bought one symbol's whole ladder"
    assert len(built) == 2, "and both of its clocks, not one of them"
    assert clipped == [
        "room/GBPUSD/15m",
        "room/GBPUSD/1h",
        "room/USDJPY/15m",
        "room/USDJPY/1h",
    ]


def test_a_single_interval_clip_list_is_unchanged(monkeypatch):
    """The interval appears in a dropped name only where there is more than one,
    exactly as `_tag` appends the venue only on a multi-venue deploy. A log line
    that moved would have to be read to find out whether anything else did."""
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    _on_clocks(monkeypatch, default=("15m",))
    _, clipped = desks.build("MT5", limit=1)
    assert clipped == ["room/GBPUSD", "room/USDJPY"]


# `test_a_desk_reports_the_clock_it_trades_not_the_one_it_was_measured_on` was
# here. It was fed by a desk holding two clocks - the one it traded and the one
# its profile said it was measured on - and a profile reaching the rule through
# a base class. A rule now takes its clock from `config.bar_type` and from
# nowhere else, so there is no second value to disagree with it;
# `test_every_configured_interval_gets_its_own_desk` asserts the one there is.


def test_a_rule_trades_only_the_instruments_it_asks_for(monkeypatch):
    """**An instrument can be the rule's premise rather than the deploy's choice.**

    `deriv_binary` prices fixed-payout contracts, which Deriv lists on some
    underlyings and not others, so a desk elsewhere finds nothing to price.
    Before this it took a clock no other rule used and was scoped by that clock's
    `TRADING_SYMBOLS_<INTERVAL>` - a cost measurement carrying a tradability fact.
    """
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD,GBPUSD,AUDNZD,EURCAD")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin,nfi_v3")
    _on_clocks(monkeypatch, default=("15m",))
    _on_symbols(monkeypatch, {"hurst_vpin": ("EURUSD", "GBPUSD")})

    built, clipped = desks.build("MT5")
    assert not clipped
    on = {(_rule_of(s), str(s.config.instrument_id.symbol)) for s in built}
    assert {sym for rule, sym in on if rule == "hurst_vpin"} == {"EURUSD", "GBPUSD"}
    # The control: the rule that asked for nothing still reaches the whole
    # deploy, so the declaration narrowed one rule and not the node.
    assert {sym for rule, sym in on if rule == "nfi_v3"} == {
        "EURUSD",
        "GBPUSD",
        "AUDNZD",
        "EURCAD",
    }


def test_a_rule_can_ask_for_an_instrument_the_deploy_did_not_list(monkeypatch):
    """**What the node carries is what some rule asked for**, which is the whole
    point of moving this onto the leaf: production assembled the union of two
    books by hand in `TRADING_SYMBOLS_DERIV` so that both the bar rules and the
    contract rule found their instruments in one list."""
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    _on_symbols(monkeypatch, {"hurst_vpin": ("XAUUSD",)})

    assert desks.deployed("MT5") == ("EURUSD", "XAUUSD")


def test_a_retired_clock_scope_is_refused_rather_than_ignored(monkeypatch):
    """**A knob read by nothing looks from the outside like one that works.**

    `TRADING_STRATEGIES_1H` sat in production naming a retired rule for five
    days. These are refused by shape, so a clock nobody has used yet is covered
    too, and the venue override that shares the prefix is not swept up with them.
    """
    monkeypatch.setenv("TRADING_SYMBOLS_5M", "EURUSD")
    with pytest.raises(ValueError, match="TRADING_SYMBOLS_5M"):
        desks.retired_knobs()
    monkeypatch.delenv("TRADING_SYMBOLS_5M")

    monkeypatch.setenv("TRADING_INTERVALS", "15m")
    with pytest.raises(ValueError, match="TRADING_INTERVALS"):
        desks.retired_knobs()
    monkeypatch.delenv("TRADING_INTERVALS")

    # The control: `TRADING_SYMBOLS_<VENUE>` is read, and its suffix is not a clock.
    monkeypatch.setenv("TRADING_SYMBOLS_DERIV", "R_75")
    desks.retired_knobs()


def test_a_rule_can_be_kept_off_a_clock_it_was_refuted_on(monkeypatch):
    """**A rule can be measured on one clock and refuted on another.**

    `five-minute-surprise-is-a-different-rule` is the case this exists for: on
    the clock it was measured on the rule paid, and at 5m its cost doubled and
    its coin twin was identical - so it was measured at 15m and declined at 5m.
    Without a per-rule clock list, adding 5m to a deploy puts every rule on it,
    including one whose 5m behaviour is already a published null.
    """
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD,AUDNZD")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin,nfi_v3")
    # The declaration moved onto the rule, which is the point: this is a
    # measurement about `nfi_v3`, not about any one deploy.
    _on_clocks(monkeypatch, {"hurst_vpin": ("5m", "15m"), "nfi_v3": ("15m",)})

    built, clipped = desks.build("MT5")
    assert not clipped
    on = {
        (
            _rule_of(s),
            str(s.config.instrument_id.symbol),
            str(s.config.bar_type).split(".MT5-")[1].split("-")[0],
        )
        for s in built
    }
    assert ("hurst_vpin", "EURUSD", "5") in on, "the scoped rule did not reach the fast clock"
    assert not [row for row in on if row[0] == "nfi_v3" and row[2] == "5"], (
        "the rule kept off the fast clock got a 5m desk"
    )
    # The control: both rules still run on the clock neither was scoped off.
    assert {(r, s) for r, s, step in on if step == "15"} == {
        ("hurst_vpin", "EURUSD"),
        ("hurst_vpin", "AUDNZD"),
        ("nfi_v3", "EURUSD"),
        ("nfi_v3", "AUDNZD"),
    }


def test_the_default_book_names_exactly_the_leaves_that_exist():
    """**The join `facts` cannot make for itself.**

    `facts/books.py` holds rule names as strings, because `facts` must not
    import `strategies/`. Nothing in the module can therefore notice that a
    leaf it names has been retired, or that a leaf added to `LEAVES` is missing
    from the book - and `default` exists precisely to name every leaf, so an
    incomplete one would silently stop running a shipped rule the first time
    anyone set `TRADING_BOOKS=default`.

    This is the same join `.env.example` gets against `RULES`, for the same
    recorded reason: a name that rots in configuration cost 27 container
    restarts.
    """
    registry = {leaf.rule for leaf in LEAVES}
    assert registry, "an empty registry would make every assertion here vacuous"
    assert set(books.DEFAULT.leaves) == registry, (
        "the default book and the leaf registry disagree - "
        f"book only: {sorted(set(books.DEFAULT.leaves) - registry)}, "
        f"registry only: {sorted(registry - set(books.DEFAULT.leaves))}"
    )
    assert books.DEFAULT.rules == desks.RULES


def test_the_default_book_leaves_every_tag_and_id_byte_identical(monkeypatch):
    """**The gate that makes every later books change safe.**

    A book is a narrowing, and `default` narrows nothing - so naming it must
    produce the same desks, in the same order, with the same `order_id_tag`
    and the same `strategy_id`. Those ids are what open orders and journalled
    fills are indexed by, and `risk/sizes.rule_of` joins on them, so a tag
    that shifted here would relabel every rule's history at once. That is the
    magic-number bug this repository already has on record.

    Both sets are checked, because `build` and `importable` are what the live
    node and a backtest respectively run, and the whole point of them sharing
    `_wanted` is that they cannot name different desks.
    """
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v3 hurst_vpin nfi_v6")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD")

    bare_live, bare_clipped = desks.build("MT5")
    bare_back, bare_back_clipped = desks.importable("MT5")
    monkeypatch.setenv("TRADING_BOOKS", "default")
    book_live, book_clipped = desks.build("MT5")
    book_back, book_back_clipped = desks.importable("MT5")

    assert len(bare_live) > 1, "a vacuous identity test proves nothing"
    assert [s.order_id_tag for s in bare_live] == [s.order_id_tag for s in book_live]
    assert [str(s.id) for s in bare_live] == [str(s.id) for s in book_live]
    assert [type(s).__name__ for s in bare_live] == [type(s).__name__ for s in book_live]
    assert bare_clipped == book_clipped
    assert [c.config["order_id_tag"] for c in bare_back] == [
        c.config["order_id_tag"] for c in book_back
    ]
    assert [c.strategy_path for c in bare_back] == [c.strategy_path for c in book_back]
    assert bare_back_clipped == book_back_clipped


def test_a_book_naming_a_subset_builds_strictly_fewer_desks(monkeypatch):
    """The control: the narrowing has to bite, and has to let something through.

    "It refuses 40%" is indistinguishable from "it refuses everything" without
    this, which is why `AGENTS.md` requires a gate to be shown passing
    something. The desks that survive must also all belong to the book - a
    narrowing that dropped the wrong ones would still count fewer.
    """
    monkeypatch.setitem(
        books.BOOKS,
        "one-rule",
        books.Book(name="one-rule", leaves=("hurst_vpin",)),
    )
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v3 hurst_vpin nfi_v6")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD")

    every, _ = desks.build("MT5")
    monkeypatch.setenv("TRADING_BOOKS", "one-rule")
    booked, _ = desks.build("MT5")

    assert 0 < len(booked) < len(every)
    assert desks.rules() == ("hurst_vpin",)
    assert {_rule_of(s) for s in booked} == {"hurst_vpin"}


def test_an_unknown_book_raises_rather_than_running_nothing(monkeypatch):
    """Same reason `rules` raises. A book name is one more place for a typo to
    hide, and it is read on every start."""
    monkeypatch.setenv("TRADING_BOOKS", "momentum")
    with pytest.raises(ValueError, match=r"not a book.*Known: default"):
        desks.books()


def test_a_book_that_shares_no_rule_with_the_deploy_raises(monkeypatch):
    """**The failure an empty intersection would otherwise be.**

    A book and a rule list that disagree would leave `rules()` returning an
    empty tuple, `_wanted` building nothing, and a node that starts clean,
    passes its health check and trades nothing. That is this desk's most
    expensive failure mode - three deploys reached production in exactly that
    state - so the disagreement is refused at the point it is readable.
    """
    monkeypatch.setitem(
        books.BOOKS,
        "hurst_vpin-only",
        books.Book(name="hurst_vpin-only", leaves=("hurst_vpin",)),
    )
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v3")
    monkeypatch.setenv("TRADING_BOOKS", "hurst_vpin-only")
    with pytest.raises(ValueError, match=r"nothing in common"):
        desks.rules()


def test_a_book_narrows_what_reports_as_well_as_what_trades(monkeypatch):
    """**The divergence a book would otherwise open between the two.**

    `Settings.strategies` is read by `Diagnostics`, which hands it to `judge`
    to check a magic-number slot and a heard producer for every rule in it. A
    book narrows the desks `desks.build` makes, so if it did not narrow this
    too, a booked deploy would report a missing producer for a rule it had
    deliberately dropped - and an alarm that fires for a rule nobody is
    running is how real alarms stop being read.

    The two are resolved from one function in `facts/books.py` rather than
    derived twice, because two derivations of one environment list is the bug
    itself: `TRADING_SYMBOLS` was split two ways here and the two disagreed on
    exactly the names containing a space.
    """
    from till_infinity.node.config import Settings

    monkeypatch.setitem(
        books.BOOKS,
        "hurst_vpin-only",
        books.Book(name="hurst_vpin-only", leaves=("hurst_vpin",)),
    )
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v3,hurst_vpin")

    assert desks.rules() == Settings.from_env().strategies == ("nfi_v3", "hurst_vpin")
    monkeypatch.setenv("TRADING_BOOKS", "hurst_vpin-only")
    assert desks.rules() == Settings.from_env().strategies == ("hurst_vpin",)


def test_two_books_run_the_union_of_their_leaves(monkeypatch):
    """Books compose. Running two is running both their edges, not their
    intersection - otherwise a second book could only ever subtract, and a
    book combining edges is the thing books are for."""
    monkeypatch.setitem(books.BOOKS, "a", books.Book(name="a", leaves=("hurst_vpin",)))
    monkeypatch.setitem(books.BOOKS, "b", books.Book(name="b", leaves=("nfi_v3",)))
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v3 hurst_vpin nfi_v6")
    monkeypatch.setenv("TRADING_BOOKS", "a b")

    assert desks.rules() == ("nfi_v3", "hurst_vpin")
    # The control: the union narrows, so the rule neither book names is gone.
    assert {_rule_of(s) for s in desks.build("MT5")[0]} == {"nfi_v3", "hurst_vpin"}


def test_a_rule_runs_only_on_the_clocks_it_declares():
    """**The rule owns its clock.** `TRADING_STRATEGIES_<INTERVAL>` used to say
    this, where it could not be reviewed with the code it described."""
    from till_infinity.strategies._leaves import BY_RULE

    assert desks.clocks_of("room") == BY_RULE["room"].clocks
    assert desks.clocks_of("room") == ("1h",)
    assert desks.clocks_of("nfi_v3") == ("5m",)


def test_a_name_that_is_not_a_rule_has_no_clocks():
    """No clocks rather than every clock: a name that is not a rule trades
    nothing, which is the same argument `rules()` makes for raising on a typo."""
    assert desks.clocks_of("not-a-rule") == ()


def test_the_clock_set_is_the_union_of_what_the_rules_ask_for(monkeypatch):
    """`intervals()` is derived, so it cannot disagree with the rules. A clock in
    the old variable that no rule ran built nothing, and a rule whose clock the
    variable omitted silently did not trade."""
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v2,room")
    assert set(desks.intervals()) == {"5m", "1h"}
    monkeypatch.setenv("TRADING_STRATEGIES", "nfi_v2")
    assert desks.intervals() == ("5m",)


def test_a_rule_declares_who_builds_its_bars():
    """**Was `TRADING_BAR_SOURCE`, one setting for the whole node.** The feed is
    pushed where an EA is attached and a poll everywhere else, which is a per-rule
    property that one node-wide setting could not express."""
    assert desks.source("hurst_vpin") == "external"
    assert desks.source(None) == "external"
    assert desks.source("not-a-rule") == "external"


def test_a_rule_that_reads_no_bars_adds_no_bar_streams(monkeypatch):
    """Found on tis: a rule that prices quotes and reads no bars still made the volatility
    screen and the session calendar subscribe its 1h candles - 15 of Deriv's 50 streams a
    connection. `grid_mm` on a 1h clock of its own stands in for it; with it listed, the
    screen and calendar ask for exactly what they ask for without it (the control)."""
    _on_clocks(monkeypatch, {"grid_mm": ("1h",)})
    monkeypatch.setenv("TRADING_VOLATILE_ONLY", "1")
    monkeypatch.setenv("TRADING_WEEKEND_FLAT_S", "60")
    monkeypatch.setenv("TRADING_SYMBOLS", "R_75,frxEURUSD")

    def streams(rules):
        monkeypatch.setenv("TRADING_STRATEGIES", rules)
        found = {type(a).__name__: a for a in desks.actors("DERIV")}
        return {name: set(found[name]._cfg.bar_types) for name in ("SessionCalendar",)}

    with_binary = streams("hurst_vpin,nfi_v3,grid_mm")
    without = streams("hurst_vpin,nfi_v3")
    assert with_binary == without
    assert not any("HOUR" in b for bars in with_binary.values() for b in bars)


def test_the_volatility_screen_is_not_built_while_nothing_reads_it(monkeypatch):
    """Its only reader left with the retired desk, so with `TRADING_VOLATILE_ONLY` set the
    screen ranked and subscribed for no one on every venue. The session calendar, which
    rules still read, is built from the same settings (the control)."""
    _on_clocks(monkeypatch, {"grid_mm": ("1h",)})
    monkeypatch.setenv("TRADING_VOLATILE_ONLY", "1")
    monkeypatch.setenv("TRADING_WEEKEND_FLAT_S", "60")
    monkeypatch.setenv("TRADING_SYMBOLS", "R_75,frxEURUSD")
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin,nfi_v3")
    built = {type(a).__name__ for a in desks.actors("DERIV")}
    assert "SessionCalendar" in built
    assert "VolatileScreen" not in built


# ------------------------------------------------- the venue's own budget


def test_a_book_over_capacity_is_clipped_to_fit(monkeypatch):
    """Nine pairs against room for six: the venue meters subscriptions, not cores."""
    _on_clocks(monkeypatch, default=("3m", "5m", "15m"))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 9)
    taken, clipped = desks._wanted(venue="MT5", limit=99.0)
    assert len(streams.pairs(taken)) == 6
    assert clipped


def test_a_stream_clip_drops_whole_symbols_not_whole_timeframes(monkeypatch):
    """Charged per pair, a clip that stops mid-symbol takes a timeframe out of the
    whole book - the shape `_wanted`'s own nesting exists to prevent, and which
    would be found by nobody."""
    _on_clocks(monkeypatch, default=("3m", "5m", "15m"))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 9)
    taken, _ = desks._wanted(venue="MT5", limit=99.0)
    assert {i for _, _, i in taken} == {"3m", "5m", "15m"}
    assert len({s for _, s, _ in taken}) == 2


def test_an_unmetered_venue_clips_nothing(monkeypatch):
    """0 means the venue does not meter streams, not that it serves none - MT5."""
    _on_clocks(monkeypatch, default=("3m", "5m", "15m"))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    assert desks._wanted(venue="MT5", limit=99.0)[1] == []


def test_a_reserve_over_capacity_clips_to_zero_without_going_negative(monkeypatch):
    """More instruments than the venue serves: no desks, and no negative budget."""
    _on_clocks(monkeypatch, default=("3m",))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 2)
    taken, clipped = desks._wanted(venue="MT5", limit=99.0)
    assert taken == []
    assert clipped


def test_build_and_importable_clip_identically_under_a_stream_cap(monkeypatch):
    """`_wanted` is shared so a backtest cannot measure a desk the node will not carry."""
    _on_clocks(monkeypatch, default=("3m", "5m", "15m"))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 9)
    built, dropped = desks.build("MT5", limit=99.0)
    out, also = desks.importable("MT5", limit=99.0)
    assert dropped == also
    assert len(built) == len(out)


def test_the_stream_budget_does_not_carry_between_venues(monkeypatch):
    """The ceiling is the machine's and spends down across venues; a stream capacity
    is one venue's connection, so the second venue gets its own room and not the
    first one's remainder."""
    _on_clocks(monkeypatch, default=("3m", "5m", "15m"))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 9)
    alone, _ = desks._wanted(venue="DERIV", limit=99.0)
    assert len(streams.pairs(desks._wanted(venue="MT5", limit=99.0)[0])) == 6
    after_mt5, _ = desks._wanted(venue="DERIV", limit=99.0)
    assert after_mt5 == alone, "DERIV got MT5's remainder instead of its own capacity"


def test_a_stream_clip_says_which_budget_bound(monkeypatch, caplog):
    """A clip blamed on the machine's ceiling when a venue's capacity bound sends an
    operator to the wrong knob - and `till.env` is where they would turn it."""
    _on_clocks(monkeypatch, default=("3m", "5m", "15m"))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 9)
    with caplog.at_level("WARNING"):
        desks._wanted(venue="MT5", limit=99.0)
    assert "stream" in caplog.text.lower()
    assert "MT5" in caplog.text


def test_a_deployed_symbol_no_rule_trades_still_costs_its_tick_stream(monkeypatch):
    """`BasketExit` subscribes the deployed book, so a symbol no desk survives on is
    still a stream. The reserve must come from `deployed`, never from what was taken -
    an under-count here is the overrun this whole budget exists to prevent."""
    _on_clocks(monkeypatch, default=("3m",))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 6)
    before, _ = desks._wanted(venue="MT5", limit=99.0)

    real = desks.deployed
    monkeypatch.setattr(desks, "deployed", lambda venue=None: (*real(venue), "AUDUSD"))
    after, _ = desks._wanted(venue="MT5", limit=99.0)
    assert len(after) == len(before) - 1, "a dead symbol did not take a slot from the book"


def test_an_empty_book_says_nothing(monkeypatch, caplog):
    """A warning on a book nobody asked for is noise in the one log an operator reads."""
    monkeypatch.delenv("TRADING_SYMBOLS", raising=False)
    monkeypatch.setattr(streams, "capacity", lambda venue: 1)
    with caplog.at_level("WARNING"):
        taken, clipped = desks._wanted(venue="MT5", limit=99.0)
    assert (taken, clipped) == ([], [])
    assert not caplog.text


def test_a_capacity_clip_names_the_reserve_that_caused_it(monkeypatch, caplog):
    """The reserve is the whole explanation when the deployed book eats the capacity:
    a line naming only the total sends an operator to look for desks to cut when the
    instrument list is what spent it."""
    _on_clocks(monkeypatch, default=("3m",))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 3)
    with caplog.at_level("WARNING"):
        desks._wanted(venue="MT5", limit=99.0)
    assert "3 of it" in caplog.text or "reserve" in caplog.text.lower()


def test_a_subscribed_contract_takes_a_slot_from_the_book(monkeypatch):
    """A multiplier is quoted by subscription, not by polling, so it competes with the
    candle book for the same capacity - and the budget must know before it hands slots
    out, not after the venue refuses."""
    _on_clocks(monkeypatch, default=("3m",))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setattr(streams, "capacity", lambda venue: 6)
    monkeypatch.delenv("TRADING_DERIV_CONTRACTS", raising=False)
    before, _ = desks._wanted(venue="DERIV", limit=99.0)

    monkeypatch.setenv("TRADING_DERIV_CONTRACTS", "R_75:MULTUP:x100,R_100:MULTUP:x100")
    after, _ = desks._wanted(venue="DERIV", limit=99.0)
    # Two slots is one symbol here, not two desks: a desk on this venue costs its
    # candle pair and the position it can hold.
    assert {s for _, s, _ in after} < {s for _, s, _ in before}, "contracts cost nothing"
    assert len({s for _, s, _ in before}) - len({s for _, s, _ in after}) == 1


def test_a_capacity_wipe_does_not_blame_the_symbol_list(monkeypatch, loop):
    """The refusal is right - a node with no desks must not start - but naming
    TRADING_SYMBOLS when a venue's capacity emptied the book sends an operator to the
    one variable that is not the problem, during the outage it is causing."""
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD GBPUSD USDJPY")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setattr(streams, "capacity", lambda venue: 1)

    from till_infinity.node import live

    with pytest.raises(ValueError, match="were clipped"):
        live.build()


def test_a_position_stream_is_charged_beside_the_pair(monkeypatch):
    """One symbol on three clocks is three pairs, and the three desks that ride them
    can hold three positions - six streams, not three. Charging the pairs alone let a
    book in that the venue then refused at fill time: on 2026-12-15 thirteen open
    multipliers each held a `proposal_open_contract` subscription that no budget had
    reserved, and the venue rate-limited the lookups that would have reconciled them."""
    _on_clocks(monkeypatch, default=("3m", "5m", "15m"))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "frxEURUSD")
    monkeypatch.setattr(streams, "capacity", lambda venue: 3)
    monkeypatch.setattr(streams, "reserve", lambda deployed, subscribed=0: 0)
    taken, clipped = desks._wanted(venue="DERIV", limit=99.0)
    assert taken == []
    assert len(clipped) == 3


def test_a_venue_that_does_not_follow_contracts_pays_for_pairs_alone(monkeypatch):
    """MT5 opens no subscription per position, so its budget is unchanged by this."""
    _on_clocks(monkeypatch, default=("3m", "5m", "15m"))
    monkeypatch.setenv("TRADING_STRATEGIES", "hurst_vpin")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    monkeypatch.setattr(streams, "capacity", lambda venue: 3)
    monkeypatch.setattr(streams, "reserve", lambda deployed, subscribed=0: 0)
    assert desks._wanted(venue="MT5", limit=99.0)[1] == []


def test_graph_arb_takes_its_settings_and_its_books_from_the_environment(monkeypatch):
    """`TRADING_ARB_*` fills the desk's config and adds its books to the venue's load list;
    with the rule not running (control) nothing is loaded for it."""
    from till_infinity.node import desks

    monkeypatch.setenv("TRADING_STRATEGIES", "graph_arb")
    monkeypatch.setenv("TRADING_ARB_MARKETS", "ADAUSDT.BINANCE,ADABTC.BINANCE,BTCUSDT-SPOT.BYBIT")
    monkeypatch.setenv("TRADING_ARB_FIRE", "true")
    monkeypatch.setenv("TRADING_ARB_MAX_LEGS", "4")
    fields = desks.arb_fields()
    assert fields["markets"] == ("ADAUSDT.BINANCE", "ADABTC.BINANCE", "BTCUSDT-SPOT.BYBIT")
    assert fields["fire"] is True
    assert fields["max_legs"] == 4
    assert "link_venues" not in fields
    monkeypatch.setenv("TRADING_ARB_LINK_VENUES", "true")
    assert desks.arb_fields()["link_venues"] is True
    assert {str(i) for i in desks.arb_markets("BINANCE")} == {"ADAUSDT.BINANCE", "ADABTC.BINANCE"}
    monkeypatch.setenv("TRADING_STRATEGIES", "room")
    assert desks.arb_markets("BINANCE") == frozenset()
