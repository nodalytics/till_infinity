"""The open book, read from the cache and judged as one position.

`risk/monitor.py` holds the policy and this holds the reading and the action,
which is the split the rest of the desk follows - `guard.basket` and
`risk/basket.py` are the same pair one level up.

**Here rather than in `node/`, where it was until 2026-12-12.** It was there
because the leg rule needs to know which instrument a position belongs to in
`exposure.LEGS` terms, and that derivation is `adapters/mt5/symbols.feed_of`,
which this package may not import. The resolution is the one `guard` and
`exposure.measure` already use: **take the symbol table as a mapping, not as
the function.** The caller resolves it once and it crosses the config as JSON.

`risk/basket.py` was always the precedent for the cache read - a floating total
needs nothing but a position and a price, and this needs nothing more once the
table is data.

**The units are the reason this is a module and not three lines in the actor.**
A Nautilus `Position` dates itself in nanoseconds and the monitor's patience
qualifier is in seconds; a `PositionSide` is an enumeration with no sign and
the monitor reads a sign. Both conversions happen in `row_of`, once, where a
test can hold them.

## What happens to a close this asks for

It goes on `topics.COMMANDS` addressed to the position's own `strategy_id`,
because an `Actor` has no order factory and should not have one: submitting
here would put the exit under this component's identity and the position's id
would stop naming what opened *and* closed it. That is the same carve-up
`risk/basket.py` documents, and the shape on the wire is deliberately the same
`basket.close` - the payload is the identical ask, "close this position id,
owner named", and a second verb would be a second branch in every reader. The
`gate` field says which rule asked.

**Nothing subscribes to `COMMANDS` in this process today.** The subscriber was
the retired desk's exit mechanism, so both this and the basket currently
publish a request no component acts on, and the close has to be made by the
owning rule or by hand. That is why every decision is also written to the
record through `note()`: the cumulative reading exists and is auditable before
the acting half is rebuilt, rather than being a feature that silently does
nothing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.identifiers import Venue

from ..utils import topics
from ..utils.record import note
from . import monitor

#: Seconds between looks. The aggregates change only when a position opens or
#: closes, but the patience qualifier matures on the clock alone - so a timer
#: is the thing that has to exist, and subscribing to position events as well
#: would only make a close prompter while doubling the paths that can decide.
EVERY = 30

#: Nanoseconds per second. Nautilus dates every event in integer nanoseconds.
NS = 1_000_000_000.0


def _feed(position: Any, feeds: Mapping[str, str] | None) -> str:
    """The feed name for a position: the table, else the derivation.

    **The fallback is `exposure.measure`'s, and it is what makes the table
    optional.** `adapters/mt5/symbols.feed_of` is only
    `symbol.lower().replace("/", "")`, so a miss here returns exactly what the
    import used to, and a caller that passes nothing gets the behaviour this
    module had before the mapping existed. The table is for the symbols whose
    feed name is not their derivation, which is the same job it does in
    `guard`.
    """
    symbol = str(getattr(position.instrument_id, "symbol", position.instrument_id))
    derived = symbol.lower().replace("/", "")
    return feeds.get(symbol, derived) if feeds else derived


def row_of(position: Any, feeds: Mapping[str, str] | None = None) -> monitor.Open | None:
    """One cache position as a `monitor.Open`, or None if it has no direction.

    `PositionSide.FLAT` is dropped rather than mapped: a flat position is not a
    short one, and inventing a side for it would put a close on the wrong half
    of a book. `cache.positions_open()` should never return one, which is the
    reason this is a cheap check and not an exception.

    **`feeds` is the symbol table as data, which is what lets this module live
    in `risk/`.** The derivation is `adapters/mt5/symbols.feed_of` and this
    package may not import that layer, so the caller resolves it and passes a
    mapping - exactly as `exposure.measure` and `guard` already take one. The
    fallback when a symbol is absent is `exposure.py`'s, character for
    character, because two spellings of a feed name is what that comment is a
    record of.
    """
    side = getattr(position, "side", None)
    if side == PositionSide.LONG:
        sign = 1
    elif side == PositionSide.SHORT:
        sign = -1
    else:
        return None
    return monitor.Open(
        handle=str(position.id),
        owner=str(position.strategy_id),
        feed=_feed(position, feeds),
        sign=sign,
        size=abs(float(position.quantity)),
        # Seconds, from Nautilus's nanoseconds. The monitor's patience is in
        # seconds and a raw `ts_opened` would make every position billions of
        # seconds old, which reads as "old enough" on every look.
        opened=float(getattr(position, "ts_opened", 0) or 0) / NS,
    )


class BookConfig(ActorConfig, frozen=True):
    """Whose book to read, against which limits, and how often."""

    #: One venue, because a book is one account's. Two venues are two
    #: accounts and netting a currency leg across them would be a sum of
    #: positions nobody holds together.
    venue: str
    #: The monitor's two numbers. A frozen dataclass of primitives, so it
    #: crosses an `ImportableActorConfig` as JSON the way `BasketConfig`
    #: carries an `Envelope`, and the backtest path configures what the live
    #: one does.
    watch: monitor.Watch
    #: Broker symbol to feed name, resolved by the caller.
    #:
    #: **Data rather than the function, which is what keeps this in `risk/`.**
    #: The derivation lives in `adapters/mt5/symbols.feed_of` and this package
    #: may import no layer; `guard` and `exposure.measure` already take the same
    #: mapping for the same reason. A `dict[str, str]` also crosses an
    #: `ImportableActorConfig` as JSON, which a callable could not.
    #:
    #: Empty is safe: `_feed` falls back to the derivation, which is all
    #: `feed_of` ever was, so an unpopulated table behaves as the import did.
    feeds: dict[str, str] = {}  # noqa: RUF012
    every_seconds: int = EVERY


class BookWatch(Actor):
    """Look at the whole book on a timer, ask for the closes it wants."""

    def __init__(self, config: BookConfig) -> None:
        super().__init__(config)
        self._cfg = config
        self.looks = 0
        #: Closes **asked** for, which is not closes that happened: this can
        #: only publish, so the owning rule's own tally is the other half of
        #: the comparison. `risk/basket.py` keeps the same distinction and for
        #: the same reason.
        self.asked = 0
        self.noted = 0
        #: Positions the review could not read - no instrument mapping, or no
        #: direction. State and not only a log line, because a log line cannot
        #: be asserted on.
        self.unreadable = 0
        #: The last decision written to the record, as a digest. A look every
        #: `EVERY` seconds that noted every time would write thousands of
        #: identical rows a day; the row worth keeping is the one where the
        #: answer changed.
        self._said = ""

    def on_start(self) -> None:
        self.clock.set_timer(
            name=f"book-watch-{self._cfg.venue}",
            interval=timedelta(seconds=max(1, self._cfg.every_seconds)),
            callback=self._look,
        )
        self.log.info(
            f"watching the {self._cfg.venue} book every {self._cfg.every_seconds}s: "
            f"offset after {self._cfg.watch.offset_age_s:.0f}s, "
            f"{self._cfg.watch.max_leg_positions} position(s) per currency leg"
        )

    def _look(self, event: object = None) -> None:  # noqa: ARG002
        """One look at the whole book. `event` is the timer's, and unused."""
        self.judge(self._book())

    def _book(self) -> list[monitor.Open]:
        """The open positions on this venue, as rows the monitor can read."""
        rows: list[monitor.Open] = []
        self.unreadable = 0
        for position in self.cache.positions_open(venue=Venue(self._cfg.venue)):
            row = row_of(position, self._cfg.feeds)
            if row is None or not row.feed:
                self.unreadable += 1
                continue
            rows.append(row)
        if self.unreadable:
            self.log.warning(
                f"{self.unreadable} open position(s) could not be read as a book row - "
                f"judging the book on the rest"
            )
        return rows

    def judge(self, book: Sequence[monitor.Open], now: float | None = None) -> monitor.Review:
        """Decide on a book and act. **Takes the positions, does not read them.**

        `Actor.cache` is read-only, so the decision is a method over a list and
        `_look` is the one line that fetches - which makes this testable
        without a kernel, exactly as `basket.judge` is.
        """
        self.looks += 1
        verdict = monitor.review(book, self._cfg.watch, now=now)
        if verdict.quiet:
            return verdict
        # Named before anything is asked for, because a request that is only
        # half acted on leaves a book that no longer matches the reason it was
        # judged on, and the record is then the only account of what the whole
        # book looked like.
        self._record(verdict)
        for close in verdict.closes:
            self._ask(close)
        return verdict

    def _ask(self, close: monitor.Close) -> None:
        """Ask the position's own rule to close it.

        Repeated on every look while the position is still open, deliberately:
        nothing here can confirm a close, and a request dropped because no
        subscriber was up must not be the reason a book stays crowded.
        """
        self.asked += 1
        self.log.warning(f"the book wants {close.handle} closed - {close.detail}")
        topics.publish(
            self,
            topics.COMMANDS,
            {
                # The action, not the rule that asked: one verb on the wire is
                # one branch in the reader. `gate` names the rule.
                "shape": "basket.close",
                "position_id": close.handle,
                "strategy_id": close.owner,
                "instrument_id": close.feed,
                "gate": close.gate,
                "why": close.detail,
            },
        )

    def _record(self, verdict: monitor.Review) -> None:
        """Write the decision down, holds included, once per distinct answer.

        A hold is a decision and nothing else on this desk records one: the
        rule that opened each position keeps its own trail, and no rule has the
        book in view. Written once per distinct answer because a look every
        `EVERY` seconds writing the same row is a record nobody can read.
        """
        digest = "|".join(
            [*sorted(f"{c.gate}:{c.handle}" for c in verdict.closes), *verdict.spared]
        )
        if digest == self._said:
            return
        self._said = digest
        self.noted += 1
        note(
            self,
            kind="book",
            title=(
                f"{len(verdict.closes)} close(s) wanted, {verdict.held} held"
                if verdict.closes
                else f"{verdict.held} position(s) held"
            ),
            rationale="; ".join([*(c.detail for c in verdict.closes), *verdict.spared]),
            context={
                "venue": self._cfg.venue,
                "book": verdict.book,
                "closes": [f"{c.gate} {c.handle} {c.owner}" for c in verdict.closes],
                "spared": list(verdict.spared),
            },
        )


__all__ = ["EVERY", "NS", "BookConfig", "BookWatch", "row_of"]
