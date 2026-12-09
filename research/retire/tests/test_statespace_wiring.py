"""The statespace fold's wiring tests, lifted out with the fold.

These pinned how `node/desks.py` and `node/live.py` built `StatespaceActor`
and which feeds it covered. The fold moved to `research/retire/statespace/`
on 2026-12-09 and these came with it rather than being deleted, because
what they pin is the *wiring*, which is the part that has to be rebuilt if
the fold ever comes back.

They do not run: the imports they need are not in prod any more.
"""

def test_the_fold_is_built_when_a_rule_consumes_its_proposals(monkeypatch):
    """**Seven of fourteen live desks were subscribed to a topic nobody published.**

    Measured on the instance on 2026-11-04:
    `TRADING_STRATEGIES=smc-bos-causal,zones` with
    `STATESPACE_BARS` unset. `StatespaceActor` is the only producer of
    `statespace.proposals`, the live node built it only when that variable was
    set, and so the `zones` desks could not trade. Nothing
    raised: each desk logged `proposals on statespace.proposals` and the actor
    simply did not exist, so both halves looked healthy.

    `desks.importable_actors` already defaulted these bars for the backtest
    path, and its docstring records the same failure three times over. The
    asymmetry between the two paths was the cause, which is the thing the port
    exists to prevent: the thing that measures and the thing that trades were
    not the same thing.
    """
    from till_infinity.node import live

    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD,GBPUSD")
    monkeypatch.setenv("TRADING_INTERVALS", "15m")
    monkeypatch.setenv("TRADING_VENUES", "MT5")
    monkeypatch.delenv("STATESPACE_BARS", raising=False)

    monkeypatch.setenv("TRADING_STRATEGIES", "smc-bos-causal,zones")
    built = live._statespace()
    assert built, "a desk consumes statespace.proposals and nothing would publish it"
    assert built[0]._cfg.bar_types == (
        "EURUSD.MT5-15-MINUTE-LAST-EXTERNAL",
        "GBPUSD.MT5-15-MINUTE-LAST-EXTERNAL",
    ), "the fold must cover the bars the desks themselves subscribe to"


def test_a_bar_type_with_a_space_survives_statespace_bars(monkeypatch):
    """`STATESPACE_BARS` split on commas *and* spaces, which cannot express one.

    A Deriv synthetic's bar type is `Volatility 75 Index.MT5-15-MINUTE-...`,
    and the old `.replace(",", " ").split()` tore it into three. The same shape
    produced three desks on instruments no venue lists before `symbol_names`
    was written for it; this was the third place carrying it.
    """
    from till_infinity.node import live

    monkeypatch.setenv("TRADING_VENUES", "MT5")
    monkeypatch.setenv("STATESPACE_BARS", "Volatility 75 Index.MT5-15-MINUTE-LAST-EXTERNAL,")
    built = live._statespace()

    assert built
    assert built[0]._cfg.bar_types == ("Volatility 75 Index.MT5-15-MINUTE-LAST-EXTERNAL",)


def test_the_default_configuration_gets_the_fold_it_consumes(monkeypatch, loop):
    """**The default rule is `zones`, and its producer was absent.**

    `desks.rules()` with nothing configured returns `('zones',)`,
    whose only producer is `StatespaceActor`. The live node built that actor
    only when `STATESPACE_BARS` was set, so the **default** deploy ran a
    consumer with no producer: measured on the instance on 2026-11-04, seven of
    fourteen desks subscribed to `statespace.proposals` and nothing published
    it. Nothing raised, because each desk logged the topic it subscribed to and
    the actor simply did not exist.

    This is the case that was broken in production, so it is asserted with the
    environment production actually has - no `TRADING_STRATEGIES`, no
    `STATESPACE_BARS` - rather than with a rule named explicitly.
    """
    monkeypatch.delenv("STATESPACE_BARS", raising=False)
    monkeypatch.delenv("TRADING_STRATEGIES", raising=False)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    from till_infinity.node import desks, live

    assert any(rule.startswith("statespace") for rule in desks.rules()), (
        "the default rule set no longer consumes proposals, so this test is "
        "asserting something else - check what it should pin now"
    )

    node = live.build()
    try:
        names = {str(a.id) for a in node.trader.actors()}
        assert "StatespaceActor" in names, (
            f"the default rules consume statespace.proposals and nothing would "
            f"publish it: {sorted(names)}"
        )
    finally:
        node.dispose()


def test_the_fold_covers_only_the_feeds_a_consuming_rule_allows(monkeypatch, loop):
    """**A reading nobody may trade is worse than no reading.**

    With `STATESPACE_BARS` unset the fold was built on every desk symbol,
    while `zones` carries an eight-feed allowlist. On 2026-11-09
    that published a proposal for `australia 200`: every desk declined it,
    the owning one as `zones:unwanted`, so the signal was
    computed, published and discarded. The fold is a Kalman update per feed
    per bar, and an unactionable proposal reads on the bus exactly like one
    refused on its merits.

    Asserted against the allowlist read off the rule rather than a literal
    list, because the allowlist is a trading decision and a copy here is a
    copy that goes stale - which is the defect this change removes, not one
    to reintroduce in a test.
    """
    monkeypatch.delenv("STATESPACE_BARS", raising=False)
    monkeypatch.delenv("TRADING_STRATEGIES", raising=False)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    # **Named here because the default test symbols are all allowed**, so the
    # narrowing would be unobservable and the assertion vacuous - the test's
    # own guard below says so rather than passing quietly. `Australia 200` is
    # the feed whose discarded proposal prompted the change, space and all:
    # its name is exactly the shape that two feed derivations once disagreed
    # about, so it pins the derivation as well as the narrowing.
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD,XAUUSD,Australia 200,AUDNZD")

    from till_infinity.node import desks, live
    from till_infinity.strategies import leaves
    from till_infinity.strategies.sizes import feed_of_symbol

    allowed = live._consumers_allow(tuple(r for r in desks.rules() if r.startswith("statespace")))
    assert allowed, "the consuming rule has no allowlist, so this test pins nothing"

    every = {feed_of_symbol(s) for venue in live._wanted() for s in desks.symbols(venue)}
    outside = every - allowed
    assert outside, (
        "every deployed symbol is already allowed, so a narrowing cannot be "
        "observed here - check what this should pin now"
    )

    node = live.build()
    try:
        actor = next(a for a in node.trader.actors() if str(a.id) == "StatespaceActor")
        folded = {feed_of_symbol(str(b).split(".")[0]) for b in actor._cfg.bar_types}
        assert folded <= allowed, f"folding feeds no rule can trade: {sorted(folded - allowed)}"
        assert folded & allowed, "the fold is empty, which is a consumer with no producer"
        assert not folded & outside, f"these were dropped and are still folded: {sorted(outside)}"
    finally:
        node.dispose()

    # The classes are consulted for every entry, because a deploy may run
    # `resting` or `arrival` and they need not agree with `edge`.
    for entry in ("edge", "resting", "arrival"):
        profile = getattr(leaves.leaf("zones", entry), "profile", None)
        feeds = getattr(profile, "feeds", None)
        assert feeds, f"{entry} names no allowlist, so the union would miss it"
        assert {str(f).lower() for f in feeds} <= allowed


def test_a_rule_whose_allowlist_misses_every_symbol_still_gets_a_fold(monkeypatch, loop):
    """**The control, and it is the more expensive failure.**

    If an allowlist that overlaps nothing produced an empty fold, the node
    would come up healthy with a consumer and no producer - which is exactly
    the state `test_the_default_configuration_gets_the_fold_it_consumes` was
    written for, reached by a different route. A misconfiguration should be
    visible, not silent, so no overlap falls back to every symbol.
    """
    monkeypatch.delenv("STATESPACE_BARS", raising=False)
    monkeypatch.delenv("TRADING_STRATEGIES", raising=False)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    from till_infinity.node import live

    monkeypatch.setattr(live, "_consumers_allow", lambda rules: frozenset({"nothing-trades-this"}))

    node = live.build()
    try:
        actor = next(a for a in node.trader.actors() if str(a.id) == "StatespaceActor")
        assert actor._cfg.bar_types, "an empty fold is a consumer with no producer"
    finally:
        node.dispose()


def test_statespace_long_cannot_be_enabled_because_it_adds_nothing_to_its_own_side():
    """**A rule whose selection does not beat taking every one of its own
    dates on that side has no selection.**

    Measured 2026-11-08 over 521 days at 15m on BTCUSD and ETHUSD, driving
    the production fold and `proposal_for`. `always` is each proposal's date
    taken long regardless of what the signal said:

                     signal   always   signal adds
        BTC          -0.127   -0.099      -0.028
        ETH          -0.208   -0.223      +0.015

    Its only live record agrees: -145.89, improved to -58.90 by a trail
    setting and still negative.

    Removed from `LEAVES` rather than deleted, so `desks.build` refuses it by
    name instead of a deploy silently getting a smaller desk set - which is
    the failure that table's own docstring exists for. `statespace-short` is
    kept: it beat the same baseline on 2 of 2.
    """
    assert "statespace-long" not in desks.RULES
    assert "statespace-short" in desks.RULES, "the short side was not refuted and stays enableable"
    assert "zones" in desks.RULES


def test_the_fold_covers_every_interval_the_desks_trade(monkeypatch, loop):
    """**A consumer with no producer, per interval instead of per rule.**

    The fold is keyed by feed *and* interval, so a 4h desk reading a 15m
    proposal is not a slower view of the same state - it is a different
    estimate. Built on `intervals()[0]` the slower desks would be subscribed to
    a topic nothing published for their clock, which is the shape whose own
    docstring in this module says it has hidden this one topic three times.
    """
    monkeypatch.delenv("STATESPACE_BARS", raising=False)
    monkeypatch.delenv("TRADING_STRATEGIES", raising=False)
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setenv("TRADING_SYMBOLS", "EURUSD")
    monkeypatch.setenv("TRADING_INTERVALS", "15m,4h")

    from till_infinity.node import live

    node = live.build()
    try:
        actor = next(a for a in node.trader.actors() if str(a.id) == "StatespaceActor")
        folded = {str(b) for b in actor._cfg.bar_types}
    finally:
        node.dispose()

    assert folded == {
        "EURUSD.MT5-15-MINUTE-LAST-EXTERNAL",
        "EURUSD.MT5-4-HOUR-LAST-EXTERNAL",
    }


def test_the_statespace_fold_imports_nothing_above_it():
    """The property that survived every move this package has made.

    It has been `till_infinity/statespace`, then `till_infinity/structures/
    statespace`, then `services/statespace` with its own manifest, and now
    `services/statespace`, and now `till_infinity/statespace`. What has to stay true through all of
    that is the direction: the fold reads nothing from the desk around it, so
    it can be tested without a node and lifted again if Nautilus stops being
    the answer.

    `actor.py` is the exception and the whole point - it is the only file in
    the package allowed to know about Nautilus, and it imports the fold rather
    than the reverse.
    """
    fold = ROOT / "statespace"
    assert fold.is_dir(), f"the fold is not at {fold}"

    offenders = {}
    for path in sorted(fold.rglob("*.py")):
        if path.name == "actor.py":
            continue
        for module, files in third_party_imports(path.parent).items():
            if path.name not in files:
                continue
            if module in {"nautilus_trader", "till_infinity"}:
                offenders.setdefault(path.name, []).append(module)
    assert not offenders, (
        f"the fold reaches upwards: {offenders} - only actor.py may know about the node it runs in"
    )
