"""Which rule placed an order, as a number a venue will carry unchanged.

**An identifier convention, which is why it is here.** `utils/topics.py` is the
precedent and the same kind of thing: a naming scheme that whoever writes it
and whoever reads it must agree on, living below every service so both can
reach it without either importing the other.

**It took three moves to find that out, and the two wrong ones were wrong in
opposite directions.**

It began in `strategies/config.py`. The MT5 client needed it and `venues` may
not import `strategies` - correctly, the dependency runs the other way - so on
2026-11-20 it moved to `facts/magic.py`, which is `INFRASTRUCTURE` in
`test_service_boundaries` and therefore reachable from everywhere. That bought
the import and said the wrong thing: `facts` is where claims about *markets*
go, and this is not one.

So on 2026-12-11 it moved here, to `venues/mt5/magic.py`, on the reading that a
magic number is MT5's - and went back to `utils/` the same day because it broke
the dashboard: `strategies.config` re-exported these names, the API imported
that, and reaching any module inside `venues/mt5` runs this package's
`__init__`. **A module's address is not its import cost; its package's
`__init__` is.**

**It came back on 2026-12-13, because the reason it left had lapsed.**
`strategies.config` no longer names these at all, `node/api/` reads neither
`magic_for` nor `strategy_for`, and `node/api/data.py` says in its own words
that `node/diagnostics.py` "this service may not import". So nothing a browser
reaches touches this any more. What is left is two MT5 modules and
`node/diagnostics.py`, and `test_service_boundaries` declares that import
legal in the same breath as the rule that sent this here: a node "may read
every layer below it", and "a node importing a venue and an actor is not
coupling to be paid off, it is what a node *is*".

**The contents are the argument, and they are the broker's.** `magic` is an
MT5 field; no other venue on this desk has one, they carry client order ids.
`MAGIC_ORDER` exists to invert that field, `ours` bounds it, and
`venues/mt5/execution.py` is what writes it. The one genuinely venue-neutral
pair, `RULE_TAG` and `rule_from_tags`, reads Nautilus order tags and stays
here only because it is how a rule name reaches this venue at all.

The rest of the system runs without importing this, which is the point: a
venue may import nothing above it, so nothing here can reach back.
"""

from __future__ import annotations

import hashlib

#: Stamped on every position this system opens, so `positions` and the panic
#: close can be filtered to *ours*. Any stable non-zero number would do; what
#: matters is that a hand-placed trade on the same terminal is never touched by
#: something here. Zero would mean "everything on the account", which is the
#: one value that must not be the default.
#:
#: This is the *base* of a band rather than a single number - see `MAGIC_BAND`.
DEFAULT_MAGIC = 777_701

#: How many magics one deployment occupies, starting at `Settings.magic`.
#:
#: The base itself means "ours, but we cannot say which strategy" - what a
#: position opened before per-strategy magics existed carries, and what the
#: panic close and reconciliation still have to recognise. Offsets 1 and above
#: name the strategy that asked for the trade, which is the only way to tell,
#: after a restart or from the terminal itself, which of several strategies
#: running side by side opened a given position. The order comment carries the
#: same name, but comments are advisory: brokers truncate and rewrite them,
#: and MT5 caps them at 31 characters. Magic survives.
MAGIC_BAND = 1_000

#: Strategy name to offset within the band. **Append-only.** These numbers end
#: up on positions held at a broker and in journal entries that outlive any one
#: release, so reordering this tuple would silently reattribute history: a
#: position opened by one strategy would start reading as another's. Add new
#: names at the end and never move an existing one.
#:
#: Deriving the offset from the *configured* strategy list instead would be the
#: same bug in a worse form - editing TRADING_STRATEGIES would renumber every
#: open position, and a restart mid-trade could not say who owned what.
MAGIC_ORDER: tuple[str, ...] = (
    "level-scalp",
    "confluence-scalp",
    "momentum-scalp",
    "approach-scalp",
    "swing-level",
    "sweep-aware",
    "fade-to-value",
    "council",
    # Appended, never inserted. A strategy added without a slot here still
    # trades - it stamps a hashed magic from the tail of the band - but that
    # hash has no inverse, so every position it opens reads as
    # "unattributed" on close and the strategy cannot be scored at all.
    # Both of these ran live for an hour before the missing entries were
    # noticed, and their two trades are unattributable in the record.
    "snap",
    "thesis-only",
    "runner",
    "inverse",
    # Removed 2026-08-28 as a near-duplicate of `swing-level`, which shares its
    # entries, context and higher-timeframe requirement; its resting entry and
    # horizon-scaled protection moved there. The slot stays reserved because
    # this table is append-only - a magic that has been on live orders has to
    # keep resolving to the name that placed them.
    "high-timeframe",
    "origin-swing",
    # 2026-09-02. The nine above are points in one parameter space and this is
    # the space itself; see `trading/opportunity.py`. Appended like every other
    # slot, because a magic that has been on a live order has to keep resolving
    # to the name that placed it.
    "opportunity",
    # 2026-09-03. `opportunity` with the target moved out of reach so the trail
    # decides - the measured best exit policy of six tested. See `Ride`.
    "ride",
    # 2026-09-14. Unified scalp thesis: trend context from 4h/1h and the
    # fast pullback entry from 15m/1m, with sweep-aware geometry guarding the
    # stop. Appended to preserve the strategy attribution table's append-only
    # contract.
    "cycle-scalp",
    # 2026-09-15. The cycle reading as an entry rather than a veto, gated on
    # that feed's own scored record - see `strategies/turning.py`. Appended,
    # never inserted: a magic that has been on a live order has to keep
    # resolving to the name that placed it.
    #
    # It shipped for one commit without this line, and the test below caught
    # it. Two earlier strategies did not get caught and ran live for an hour
    # each; their trades are unattributable in the record for ever.
    "cycle-turn",
    # 2026-09-16. `cycle-turn` one tier down and one condition looser: a 1h
    # mother cycle over 15m/30m, entries from 1m to 15m, gated on the
    # z-score's *displacement* rather than on displacement-plus-momentum -
    # which fires on 1.5% of calls and is why `cycle-turn` has never traded.
    # Agreement sizes the trade instead of gating it. See
    # `strategies/stretching.py`. Appended, never inserted.
    "cycle-turn-scalp",
    # 2026-10-26. The first strategy on this desk that is not level-based:
    # continuation of a bar the statespace service found surprising, stopped
    # and targeted off its band rather than off a level. See
    # `strategies/dispersing.py`. Appended before it is configured to run, not
    # after - the note above records two strategies that ran live for an hour
    # without a slot and whose trades are unattributable for ever.
    "statespace-surprise",
    # 2026-11-20. **The port's rules, which had no slots at all.** Appended
    # when `magic_for` was finally wired: until then this client stamped
    # `self._cfg.magic` - the bare base - on every order, so all 166 deals of
    # the fortnight to 2026-11-20 read `777701` and not one could be
    # attributed to a rule. A slot was worth nothing while the name never
    # reached `magic_for`, which is why these were missing for so long.
    #
    # All seven are `Profile.name` values, five of them in `TRADING_STRATEGIES`
    # today and two not. The unconfigured ones are registered **ahead** of
    # need on purpose: a rule that trades without a slot stamps a hashed
    # offset with no inverse, and the comment above records two that "ran live
    # for an hour before the missing entries were noticed" whose "trades are
    # unattributable in the record for ever". Pre-registering costs one of a
    # thousand band slots and removes that failure.
    "smc-bos-causal",
    "identity-arb",
    "vol-impulse",
    "zones",
    "smc-zones",
    "displacement-zones",
    "bands",
    # Appended 2026-12-03, before enabling it. `node/desks.RULES` can build
    # `statespace-short` and this table could not name it, so every position it
    # opened would have stamped a hashed magic from the tail of the band and
    # read as unattributed on close - the exact failure the comment above
    # records two rules already suffering. Added before the rule is enabled
    # rather than after, so no trade of its is ever unscoreable.
    "statespace-short",
    # 2026-12-13. **The rule roster, which had two slots between all of it.**
    # These names are `strategies/` rules; the table above holds the older
    # hyphenated strategy names, so 31 of the 33 rules stamped a hashed offset
    # with no inverse and read as unattributed on close, and two of them
    # (`structure_break`, `inventory_skew`) hashed to the same 777957.
    #
    # **The order inside this block is load-bearing.** Appending in roster
    # order would have moved `avellaneda_stoikov` off 777749 and
    # `lifted_shift` off 777756 - numbers they stamp today - onto other
    # rules, so a position already open under either would have started
    # reading as `flow_guard` or `gamma_scalp`. Each sits at the offset it
    # already uses; the rest fill what is left.
    "origins",
    "structure_break",
    "breakout",
    "impulse",
    "identity",
    "inventory_skew",
    "macd_pullback",
    "rsi",
    "sma_cross",
    "acceleration",
    "bb_reversion",
    "conformal_reversion",
    "impulse_pullback",
    "crt",
    "retest",
    "tsmom",
    "glft",
    "microprice",
    "flow_guard",
    "avellaneda_stoikov",
    "spot_perp",
    "grid_mm",
    "hurst_vpin",
    "level_aware",
    "delta_neutral",
    "gamma_scalp",
    "lifted_shift",
    "iron_condor",
    "wheel",
    "calendar",
    "deriv_binary",
    "zma",
    "nfi_v2",
    "nfi_v3",
    "nfi_v6",
    "stacked",
    "conformal_binary",
    "knn_vote",
    "room",
    "orderbook_imbalance",
    "carry",
    "head_shoulders",
    "m15",
    "coinsig",
    "graph_arb",
    "upbit_listing",
)


#: The prefix that marks an order tag as naming the rule that placed it.
#:
#: **An order tag is how a rule name reaches the venue.** `magic_for`
#: below wants a `Profile.name` like `zones`; the venue holds only
#: `order.strategy_id`, which is `ZonesEdge-BTCUSD_E637`, and a venue client
#: must not know how to parse a strategy id or what a profile is. Nautilus
#: carries `tags` on every order into the cache, so the name travels with the
#: order.
#:
#: Prefixed because the tag list is shared: `OrderFactory.bracket` already puts
#: `ENTRY`, `STOP_LOSS` and `TAKE_PROFIT` on the legs, and a venue that took
#: "the first tag" or "any tag that is a known rule" would be guessing.
RULE_TAG = "rule:"


def rule_from_tags(tags: object) -> str:
    """The rule a set of order tags names, or `""`.

    `""` rather than a guess or a raise: an order with no rule tag is one this
    desk did not place through a `Desk` - a manual order, a test double, or a
    leg built before this channel existed - and `magic_for("")` answers the
    base magic, which means "ours, but we cannot say which rule". That is the
    honest answer and it is the behaviour every order had before this was
    wired.
    """
    if not tags:
        return ""
    if isinstance(tags, str):
        tags = [tags]
    for tag in tags:
        text = str(tag)
        if text.startswith(RULE_TAG):
            return text[len(RULE_TAG) :]
    return ""


def magic_for(base: int, strategy: str) -> int:
    """The magic one strategy stamps on its orders.

    See `trading-config.md` in research/docs.
    """
    if not strategy:
        return base
    if strategy in MAGIC_ORDER:
        return base + 1 + MAGIC_ORDER.index(strategy)
    fixed = len(MAGIC_ORDER)
    digest = hashlib.blake2s(strategy.encode(), digest_size=4).digest()
    span = MAGIC_BAND - 1 - fixed
    return base + 1 + fixed + int.from_bytes(digest, "big") % span


def strategy_for(base: int, magic: int) -> str:
    """The strategy a magic names, or "" when it does not name one.

    The inverse of `magic_for` for the fixed table only. A hashed offset has no
    inverse, so a plugin strategy's positions read as ours-but-unattributed,
    which is the honest answer rather than a guessed one.
    """
    offset = magic - base
    if 1 <= offset <= len(MAGIC_ORDER):
        return MAGIC_ORDER[offset - 1]
    return ""


def ours(base: int, magic: int) -> bool:
    """Whether a position at the broker belongs to this system.

    The band, not the base, because every strategy now stamps its own number.
    A comparison against the base alone - which is what this replaced - would
    make every position opened by a named strategy look like somebody else's,
    so the trader would neither manage nor close its own trades.
    """
    return base <= magic < base + MAGIC_BAND


def unattributable(base: int, rules: tuple[str, ...]) -> tuple[str, ...]:
    """Which of these rules stamp a magic that does not name them back.

    **Asked here rather than computed by the caller.** A rule with no slot
    stamps a hashed offset with no inverse, so its positions cannot be scored -
    but whether a given name has one is a fact about this venue's table, and a
    reader above it should not be doing integer arithmetic to find out.
    """
    return tuple(
        sorted(name for name in rules if name and strategy_for(base, magic_for(base, name)) != name)
    )
