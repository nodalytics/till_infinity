"""A running book's limits, applied where a rule sizes and where it enters.

A rule in no running book resolves to `None` here and takes its old path to the
cent. `held` is read from the cache, never from a register in this process, so
a restarted node still sees what its book holds.
"""

from __future__ import annotations

from nautilus_trader.model.enums import OrderSide, PositionSide

from ..facts.books import partition
from ..risk.booked import Limits, breach, limits_of
from ..risk.exposure import feed_of_id


def rule_of_id(strategy_id: object) -> str:
    """The rule a strategy id runs, from its tag `SYMBOL_TAG[_clock][_venue]`; "" if none."""
    from ._leaves import LEAVES

    try:
        tag = strategy_id.get_tag()  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        return ""
    by_tag = {leaf.tag: leaf.rule for leaf in LEAVES}
    # From the right: a symbol may hold underscores (`R_75`), a clock or venue never a tag.
    return next((by_tag[part] for part in reversed(tag.split("_")) if part in by_tag), "")


def limits_for(strategy: object) -> Limits | None:
    """The owning book's resolved limits, or `None` when the rule is in no running book."""
    book = partition().get(rule_of_id(getattr(strategy, "id", None)), "")
    if not book:
        return None
    cfg = strategy.config  # type: ignore[attr-defined]
    return limits_of(
        book,
        risk_fraction=float(getattr(cfg, "risk", 0) or 0),
        max_risk_money=float(getattr(cfg, "max_risk_money", 0) or 0),
    )


def budget(strategy: object) -> tuple[float, float]:
    """`(risk_fraction, max_risk_money)` a rule sizes with: its book's, else its own config's."""
    limits = limits_for(strategy)
    if limits is not None:
        return limits.risk_fraction, limits.max_risk_money
    cfg = strategy.config  # type: ignore[attr-defined]
    return float(getattr(cfg, "risk", 0) or 0), float(getattr(cfg, "max_risk_money", 0) or 0)


def held(cache: object, book: str) -> tuple[tuple[str, int], ...]:
    """The book's own bets as `(feed, sign)`: open positions, and entries not yet filled.

    An unfilled entry counts, as in `risk.overlap.holder`, or two of the book's
    rules entering on one bar would each see the other's slot as free.
    """
    owner = partition()
    out: list[tuple[str, int]] = []
    for position in cache.positions_open():  # type: ignore[attr-defined]
        if owner.get(rule_of_id(position.strategy_id)) == book:
            sign = 1 if position.side == PositionSide.LONG else -1
            out.append((feed_of_id(position.instrument_id), sign))
    for order in cache.orders():  # type: ignore[attr-defined]
        if order.is_closed or order.is_reduce_only or float(order.filled_qty) > 0:
            continue
        if owner.get(rule_of_id(order.strategy_id)) == book:
            sign = 1 if order.side == OrderSide.BUY else -1
            out.append((feed_of_id(order.instrument_id), sign))
    return tuple(out)


def refused(strategy: object, instrument_id: object, side: int) -> bool:
    """Decline and record an entry its book's caps refuse. False for a rule in no book."""
    limits = limits_for(strategy)
    if limits is None or (limits.max_positions <= 0 and limits.max_leg_positions <= 0):
        return False
    gate, detail = breach(
        limits,
        held(strategy.cache, limits.book),  # type: ignore[attr-defined]
        feed=feed_of_id(instrument_id),
        sign=side,
    )
    if not gate:
        return False
    from ._record import refusal

    rule = rule_of_id(strategy.id)  # type: ignore[attr-defined]
    strategy.log.info(f"declined {side:+d} {instrument_id} for {rule}: {detail}")  # type: ignore[attr-defined]
    refusal(strategy, rule=rule, why=gate, side=side, book=limits.book, detail=detail)
    return True
