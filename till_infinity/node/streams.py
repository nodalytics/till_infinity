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


def reserve(deployed: tuple[str, ...]) -> int:
    """Streams no desk owns, so they are taken before a desk is allowed one.

    One tick stream per deployed instrument: `BasketExit` subscribes the book it
    judges rather than the desks that survived a clip, and `_ensure_tick_stream`
    shares that one handle between quote and trade subscribers.

    **Proposals are not streams on this book.** `_subscribe_proposals` subscribes only
    `if not spec.fixed_payout` and `deriv_binary` selects fixed-payout alone, so every
    contract is polled - 54 of them at 81s on 2026-12-15. They spend the trading rate
    bucket that `poll_interval` splits, which nothing budgets, and not a slot here.
    """
    return len(deployed)


def capacity(venue: str) -> int:
    """What `venue` says it can serve at once, 0 where it does not meter streams.

    Keyed on the venue's kind, but asked per venue: two accounts of one broker are two
    venues on one kind, and each holds its own connection and so its own capacity.
    """
    row = venues.BY_KIND.get(venues.kind(venue))
    return row.streams if row is not None else 0
