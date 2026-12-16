"""What a book costs in the unit a venue meters, as distinct from what it costs a CPU.

**`desks.ceiling` budgets cores and a websocket venue meters subscriptions**, which is
how a third rule took the connection down on 2026-12-15 while the node read healthy:
25 of 61 streams were refused, candles among them, so rules nobody had touched lost
bars on instruments they were already trading. `docs/stream-budget.md` is the design.

Nothing here imports `node.desks`, which imports this - the caller passes what it knows.
"""

from collections.abc import Iterable

from till_infinity import venues
from till_infinity.strategies import _leaves
from till_infinity.utils.intervals import SECONDS


def pairs(desks: Iterable[tuple[str, str, str]]) -> set[tuple[str, int]]:
    """The distinct `(symbol, seconds)` candle streams these desks subscribe.

    **One per pair, however many desks share it.** Deriv's `_bar_handles` is keyed
    `(instrument_id, seconds)` and `_subscribe_bars` returns early when the key is
    present, so two rules on one clock are one stream - 104 subscriptions were 39.

    A rule with no `bar_type` contributes nothing, because it subscribes no candles;
    nor does an activity clock, which no venue publishes and Nautilus aggregates from
    ticks, so it is charged to the tick ledger and not this one.
    """
    out: set[tuple[str, int]] = set()
    for rule, symbol, interval in desks:
        if "bar_type" not in _leaves.BY_RULE[rule].fields():
            continue
        seconds = int(SECONDS.get(interval, 0.0))
        if seconds > 0:
            out.add((symbol, seconds))
    return out


def reserve(deployed: tuple[str, ...], *, subscribed: int = 0) -> int:
    """Streams no desk owns, so they are taken before a desk is allowed one.

    One tick stream per deployed instrument, plus any contract quote the venue
    subscribes rather than polls: `BasketExit` subscribes the book it judges rather
    than the desks that survived a clip, and `_ensure_tick_stream` shares that one
    handle between quote and trade subscribers.

    **Proposals are not streams on this book.** `_subscribe_proposals` subscribes only
    `if not spec.fixed_payout` and `deriv_binary` selects fixed-payout alone, so every
    contract is polled - 54 of them at 81s on 2026-12-15. They spend the trading rate
    bucket that `poll_interval` splits, which nothing budgets, and not a slot here.
    """
    return len(deployed) + subscribed


def proposals(venue: str) -> int:
    """Contract quotes this venue will subscribe rather than poll.

    **Not every contract costs a slot, and not none of them.** `_subscribe_proposals`
    subscribes only `if not spec.fixed_payout`, so today's book of 54 fixed-payout
    binaries is polled and free - counting them would over-reserve by a third of the
    ceiling. A multiplier is not fixed-payout and is subscribed, so the day one is
    deployed it costs a slot, and missing it is the under-count that overruns a venue.

    Deriv is the only kind that lists contracts, so it is the only one asked. A venue
    declaring its own meters is the general form, and belongs with MT5's number.
    """
    if venues.kind(venue) != "deriv":
        return 0
    from till_infinity.venues._settings import env_for
    from till_infinity.venues.deriv.contracts import ContractSpec

    listed = env_for(venue, "deriv", "CONTRACTS", "") or ""
    specs = [ContractSpec.parse(text) for text in listed.split(",") if text.strip()]
    return sum(1 for spec in specs if not spec.fixed_payout)


def positions(venue: str, desks: Iterable[tuple[str, str, str]]) -> int:
    """Streams the open positions of `desks` can hold at once on `venue`.

    **A position is a subscription here, and it is taken after the budget is spent.**
    Every directional order on Deriv becomes a multiplier - `execution.py` picks
    `MULTUP` or `MULTDOWN` from the side - and `_follow_contract` then subscribes
    `proposal_open_contract` for it, holding that stream until the contract is sold.

    One per desk, which is a floor and not a bound: on a hedging account a rule that
    remembers only its side stacks positions, so a stacking rule can still outrun this.
    What it stops is the book being admitted as though positions were free.

    `proposals` reads the configured contract list and is a different population: on
    2026-12-15 that list was 27 fixed-payout binaries reserving nothing while 13
    multipliers from `bands` and `zones` each held a subscription, and the venue
    rate-limited the lookups that would have reconciled them.
    """
    if venues.kind(venue) != "deriv":
        return 0
    return sum(1 for _ in desks)


def capacity(venue: str) -> int:
    """What `venue` says it can serve at once, 0 where it does not meter streams.

    Keyed on the venue's kind, but asked per venue: two accounts of one broker are two
    venues on one kind, and each holds its own connection and so its own capacity.
    """
    row = venues.BY_KIND.get(venues.kind(venue))
    return row.streams if row is not None else 0
