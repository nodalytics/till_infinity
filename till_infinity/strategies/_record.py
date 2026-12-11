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

`strategies_old/exits.py:884` put the same fields in a `Kind.DECISION`
context dict. The difference is the transport, not the content, and the
transport matters: that file was the **only** writer of the trading record, so
retiring it would have taken every DECISION and OUTCOME row with it. It had
happened once already - when `strategies/service.py` retired on 2026-10-31 and
nothing took the job on, `report.trades()` returned an empty list on a desk
that had traded for a fortnight.

**One thing does not fit here.** A refusal never becomes an order, so a gate
that declined a trade has no cache row to mirror and no tags to carry. The
`passed_over` tally `strategies_old/desk.py:1423` kept needs its own channel,
whatever happens to the rest.
"""

from __future__ import annotations

import contextlib

from ..utils import topics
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
    """
    cfg = strategy.config
    risk = float(getattr(cfg, "risk", 0) or 0)
    if risk <= 0.0:
        return 0.0
    share = float(getattr(cfg, "allocation", 1) or 0)
    equity = equity_of(strategy, cfg.instrument_id.venue)
    return allocated(equity, share) * risk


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
