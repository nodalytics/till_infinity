"""What a rule knows about a trade that the cache cannot work out.

**The record is the persisted cache, not a row a rule writes.**
`node/persistence.CachePersister` mirrors every order and position into SQL, so
a `Kind.DECISION` is an `orders` row and a `Kind.OUTCOME` is a closed
`positions` row - with `realized_pnl` coming from the venue's own position
accounting rather than from a number a rule computed, which is
`judge-the-desk-on-the-broker-not-the-journal` by construction instead of by
discipline. No rule imports `journal`, and the layer boundary in
`tests/test_service_boundaries.py` does not have to widen.

**What the cache genuinely cannot supply** is why the order was placed: the
money at risk, the stop distance in volatility units, which level or zone was
crossed, and which arm of the rule decided. Those exist only in the rule, for
the microseconds before the order goes out. `Order.tags` carries them, the
store writes them as a JSON array in `orders.tags`, and SQLite reads them back
with `json_each` - so `risk_money` is recoverable per order without a second
table.

**The record must not depend on one writer.** When the single module that
wrote the trading record retired and nothing took the job on, the report
returned an empty list for a desk that had traded for a fortnight. Tags on the
order are the engine's own transport, so the record survives any rule leaving.

**A refusal does not fit that shape**, because it never becomes an order and so
has no row to mirror and no tags to carry. `refusal` below publishes it on
`utils.topics.NOTES` instead, which `node/persistence` writes to the `notes`
table.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Callable
from typing import Any

from ..utils import topics
from ..utils.pairs import HOME
from ._sizing import allocated, equity_of


def _n(value: float) -> str:
    """A float short enough to read and precise enough to divide by.

    Six places rather than `repr`: `risk_money` is the denominator of every R
    this desk reports, and `12.340000000000001` in a tag would be noise that
    survives into a report.
    """
    return f"{value:.6g}"


def risk_money(strategy: object) -> float:
    """The money this trade is sized to lose, by the same formula sizing used.

    **Recomputed rather than returned by `quantity_for`.** Changing that
    function's return type would touch every rule and every sizing test for a
    field only the record wants. The cost is that two call sites compute one
    number, so this reads `allocated` and `equity_of` from `_sizing` rather
    than restating the arithmetic - `test_the_recorded_risk_is_the_sized_risk`
    pins that they agree.

    Zero when the rule sizes flat off `trade_size`, which is honest: there is
    no risk budget in that mode, and a number here would invent one.

    `max_risk_money` is applied for the same reason `allocated` is read rather
    than restated: this has to be the number sizing used, not the one it started
    from.
    """
    from ._booking import budget

    cfg = strategy.config
    risk, cap = budget(strategy)
    if risk <= 0.0:
        return 0.0
    share = float(getattr(cfg, "allocation", 1) or 0)
    equity = equity_of(strategy, cfg.instrument_id.venue)
    money = allocated(equity, share) * risk
    # **The cash ceiling binds here too, or `r` is wrong by the ratio.**
    # `risk/sizing.py` takes `min(budget, max_risk_money)`; a record that keeps
    # the uncapped figure makes `Trade.r` divide by a risk the trade never
    # carried - a 50 cap on a 100 budget reads every R at half its true size.
    return min(money, cap) if cap > 0 else money


def _usd_per_quote(strategy: object) -> float | None:
    """USD per unit of a non-USDT quote at entry: a BTC pair's P&L is in BTC, `risk_money` USD."""
    from . import _spot

    instrument = getattr(strategy, "instrument", None)
    code = getattr(getattr(instrument, "quote_currency", None), "code", HOME)
    if not isinstance(code, str) or code == HOME:
        return None
    try:
        return _spot.usd_per(strategy, instrument)
    except (AttributeError, TypeError, ValueError):
        return None


def decision(
    strategy: object,
    *,
    rule: str,
    side: int,
    stop_distance: float,
    stop_vol: float | None = None,
    mode: str | None = None,
    reason: str | None = None,
    level: float | None = None,
    **extra: object,
) -> list[str]:
    """The tags for an entry order: why this order exists.

    `key=value` strings, because the store writes them as a JSON array and
    `json_each` then makes any one of them a column in a query. A dict would
    have needed its own table; a prose string would not have been queryable at
    all.

    Keys are omitted when there is nothing to say, rather than written as
    `None` - a tag that is present and empty reads as a measurement of zero.
    """
    out = [f"rule={rule}", f"side={side:+d}", f"stop_price={_n(stop_distance)}"]
    money = risk_money(strategy)
    if money > 0.0:
        out.append(f"risk_money={_n(money)}")
    if stop_vol is not None:
        out.append(f"stop_vol={_n(stop_vol)}")
    if mode:
        out.append(f"mode={mode}")
    if reason:
        out.append(f"why={reason}")
    if level is not None:
        out.append(f"level={_n(level)}")
    entry = getattr(strategy.config, "entry", None)
    if entry:
        out.append(f"entry={entry}")
    rate = _usd_per_quote(strategy)
    if rate is not None:
        out.append(f"usd_per_quote={_n(rate)}")
    for key, value in extra.items():
        if value is None or value == "":
            continue
        out.append(f"{key}={_n(value) if isinstance(value, float) else value}")
    return out


def refusal(
    strategy: object,
    *,
    rule: str,
    why: str,
    side: int = 0,
    **extra: object,
) -> None:
    """Record a trade this rule declined. Returns nothing and raises nothing.

    **The one thing an order table cannot hold.** A gate that declines produces
    no order and no position, so `node/persistence`'s four mirror tables have
    no row for it - and what a desk declined is often the thing worth knowing.
    This publishes on `utils.topics.NOTES`, which `CachePersister` writes to
    the `notes` table.

    Published rather than written, because this package may not import `node`.
    The topic string is the only thing the two ends share.

    Swallowed on failure: a record that cannot be written must not stop a bar
    handler. The caller logs its own refusal either way.
    """
    try:
        bus = strategy.msgbus  # type: ignore[attr-defined]
        stamp = int(strategy.clock.timestamp_ns())  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        return
    if bus is None:
        return
    context: dict[str, object] = {"rule": rule, "why": why}
    if side:
        context["side"] = f"{side:+d}"
    with contextlib.suppress(AttributeError):
        context["feed"] = str(strategy.config.instrument_id)  # type: ignore[attr-defined]
    for key, value in extra.items():
        if value is None or value == "":
            continue
        context[key] = _n(value) if isinstance(value, float) else value
    try:
        bus.publish(
            topic=topics.NOTES,
            msg={
                "ts": stamp,
                "actor": str(getattr(strategy, "id", "") or ""),
                "kind": "refusal",
                "title": f"{rule} {side:+d} declined" if side else f"{rule} declined",
                "rationale": why,
                "context": context,
            },
        )
    except Exception:
        return


#: The note kind of an open trade's book readings: not a decline, so `record.declines` skips it.
READINGS = "trade_book"


def readings(
    strategy: object, *, rule: str, side: int, symbol: str, trade: str, rows: list[dict | None]
) -> None:
    """One note of a trade's book readings, oldest first: `cols`, and `rows` in that order with
    `null` for a missed reading. Swallowed on failure, like `refusal`."""
    cols = list(dict.fromkeys(k for row in rows if row for k in row))
    table = [[row.get(c) for c in cols] if row else None for row in rows]
    with contextlib.suppress(Exception):
        strategy.msgbus.publish(  # type: ignore[attr-defined]
            topic=topics.NOTES,
            msg={
                "ts": int(strategy.clock.timestamp_ns()),  # type: ignore[attr-defined]
                "actor": str(getattr(strategy, "id", "") or ""),
                "kind": READINGS,
                "title": f"{rule} {side:+d} {symbol} {len(rows)} book readings",
                "rationale": READINGS,
                "context": {"rule": rule, "side": f"{side:+d}", "symbol": symbol,
                            "trade": trade, "n": len(rows), "cols": cols, "rows": table},
            },
        )  # fmt: skip


#: The tag key on a close the book's sweeper submits for another rule; its value is why.
BOOK_TAG = "book"


def _tag(order: object, key: str) -> str | None:
    for tag in getattr(order, "tags", None) or ():
        name, _, value = str(tag).partition("=" if "=" in str(tag) else ":")
        if name == key:
            return value
    return None


def how_it_closed(closing: object) -> str:
    """Why a position closed, from the order that closed it: the venue's own reason when it
    settled one (`close:<reason>`), else the leg that filled."""
    venue = _tag(closing, "close")
    if venue:
        return venue
    book = _tag(closing, BOOK_TAG)
    if book:
        return f"closed by book: {book}"
    kind = getattr(getattr(closing, "order_type", None), "name", "")
    if kind == "STOP_MARKET":
        first = (getattr(closing.init_event, "options", None) or {}).get("trigger_price")
        moved = first is not None and str(first) != str(closing.trigger_price)
        return "trailed stop" if moved else "stop"
    if kind == "LIMIT":
        return "target"
    return "rule exit" if getattr(closing, "is_reduce_only", False) else "closed"


def closed_by(strategy: object, closing_order_id: object) -> str:
    """Why another component's order closed this rule's position, as `closed by book: <why>`;
    empty for the rule's own exit or an order the cache no longer holds."""
    cache = getattr(strategy, "cache", None)
    order = cache.order(closing_order_id) if cache is not None and closing_order_id else None
    if order is None or order.strategy_id == getattr(strategy, "id", None):
        return ""
    return f"closed by book: {_tag(order, BOOK_TAG) or f'an order of {order.strategy_id}'}"


def closed(strategy: object, position: object, *, rule: str) -> str | None:
    """Log and record one closed position: how it closed, its P&L and its R against the
    stop it was opened with. Returns the line, or None when the position is not this
    rule's. Swallowed on failure, like `refusal`: it must not stop an event handler."""
    try:
        cache = strategy.cache  # type: ignore[attr-defined]
        opening = cache.order(position.opening_order_id)
        closing = cache.order(position.closing_order_id) if position.closing_order_id else None
        pnl = float(position.realized_pnl)
        distance = float(_tag(opening, "stop_price") or 0.0) if opening else 0.0
        units = float(position.peak_qty)
        risk = units * distance
        how = how_it_closed(closing) if closing is not None else "closed"
        r = f"{pnl / risk:+.2f}R" if risk > 0 else "R unknown"
        fees = sum(float(m) for m in position.commissions())
        held = (int(position.ts_closed) - int(position.ts_opened)) // 60_000_000_000
        line = (
            f"{rule} {position.instrument_id} {position.entry.name.lower()} closed by {how}:"
            f" {pnl:+.2f} ({r}, commission {fees:.2f}), {position.avg_px_open} ->"
            f" {position.avg_px_close}, held {held}m"
        )
        strategy.log.info(line)  # type: ignore[attr-defined]
        bus = strategy.msgbus  # type: ignore[attr-defined]
        if bus is not None:
            bus.publish(
                topic=topics.NOTES,
                msg={
                    "ts": int(strategy.clock.timestamp_ns()),  # type: ignore[attr-defined]
                    "actor": str(getattr(strategy, "id", "") or ""),
                    "kind": "exit",
                    "title": line,
                    "rationale": how,
                    "context": {"rule": rule, "feed": str(position.instrument_id),
                                "how": how, "pnl": _n(pnl), "r": _n(pnl / risk) if risk > 0 else "",
                                "commission": _n(fees), "held_min": held},
                },
            )  # fmt: skip
        return line
    except Exception:
        return None


def bug(strategy: object, exc: BaseException, *, where: str) -> None:
    """Record a contained exception where a container recreate cannot delete it.

    **The defect this closes.** On 2026-11-19 a live desk reported
    `(bug):on_data` on 2 of 4 fires. The guard counted every occurrence and
    logged the first with its traceback - to the container log, which the
    recreate that shipped the OMS fix destroyed. A bug had been seen, counted,
    and made undiagnosable by a routine deploy.

    The framework is not the containment. `Actor.handle_bar` logs the exception
    and **re-raises** it, so an uncaught error in one rule's handler stops the
    engine: measured on a backtest, a rule that raises on its first bar sees one
    bar of five and `run()` propagates. One rule's bug takes the node with it.

    The traceback goes in `rationale` because that is the field a person reads
    back, and the whole note is suppressed on failure - a record of a bug must
    not be able to cause one.
    """
    import traceback

    try:
        bus = strategy.msgbus  # type: ignore[attr-defined]
        stamp = int(strategy.clock.timestamp_ns())  # type: ignore[attr-defined]
    except Exception:
        # Broader than `refusal`'s catch on purpose: this runs on a path that is
        # already failing, so anything raised while reaching for the bus would
        # otherwise replace the original exception with a worse one.
        return
    if bus is None:
        return
    with contextlib.suppress(Exception):
        bus.publish(
            topic=topics.NOTES,
            msg={
                "ts": stamp,
                "actor": str(getattr(strategy, "id", "") or ""),
                "kind": "bug",
                "title": f"{type(exc).__name__} in {where}",
                "rationale": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                "context": {
                    "where": where,
                    "error": type(exc).__name__,
                    "message": str(exc)[:500],
                },
            },
        )


def guarded(handler: Callable[[Any, Any], None]) -> Callable[[Any, Any], None]:
    """Wrap a rule's data handler so one bug does not stop the desk.

    Applied per handler rather than by a shared base class, because the rules
    subclass the framework's `Strategy` directly and a base of ours in between
    is the parallel hierarchy `tests/test_nautilus_api.py` exists to forbid.

    The exception is swallowed after `bug` records it. That is a deliberate
    trade: a rule that raises every bar is a rule that trades nothing, and the
    `notes` table says so with a traceback, whereas the alternative is a dead
    node. `node/api/record.notes(kind="bug")` is where it reads back.
    """

    @functools.wraps(handler)
    def guard(self: Any, data: Any) -> None:
        try:
            handler(self, data)
        except Exception as exc:  # the containment is the point
            # Both calls are suppressed independently. A failure to record must
            # not re-raise the exception the guard exists to swallow, and a
            # failure to log must not lose the record.
            with contextlib.suppress(Exception):
                bug(self, exc, where=handler.__name__)
            with contextlib.suppress(Exception):
                self.log.exception(f"contained in {handler.__name__}", exc)

    return guard
