"""`room`'s entry and close as signals, read off the orders placed and the trade's record."""

from __future__ import annotations

from typing import Any

from ...risk.room import actors, gates
from ...utils import topics
from .. import _signal as sig
from ._calls import Call, Rules, Trade, ceil_to, floor_to, legs_of, stop_of

STRATEGY = "ROOM"
SETUPS = {"A": "sleeping coin wakes up", "A2": "back at the floor after a pump"}
#: A close reason as the trade records it, and as a reader is told it.
REASONS = {
    "STOP": "stop hit",
    "TRAILING STOP": "trailing stop hit",
    "BREAK-EVEN STOP": "break-even stop hit",
    "halt": "rule halted at its drawdown",
}


def tags(source: str) -> tuple[str, set[str]]:
    """`scanner A loud bounce` as the shape and its tags."""
    words = source.split()
    shape = words[1] if len(words) > 1 and words[0] == "scanner" else ""
    return shape, set(words[2:])


def entry(
    instrument: Any,
    trade: Trade,
    legs: list[tuple[float, float]],
    rules: Rules,
    *,
    btc: dict | None = None,
    volx: float | None = None,
    refused: str = "",
    book: dict | None = None,
    margin: str = "",
) -> dict[str, Any]:
    """`legs` are the placed buys' `(price, quantity)`, top first. Targets are taken from their
    average as the rule's own exits will be from the average fill. `refused` marks it not taken.
    `book` is the snapshot's readings, shown and never read by the rule. On a perp the market,
    side and the trade's leverage lead, at `margin`."""
    tick = float(instrument.price_increment)
    shape, marks = tags(trade.source)
    px = lambda value: sig.price(instrument, value)  # noqa: E731
    avg = sum(p * q for p, q in legs) / sum(q for _, q in legs)
    rows = [] if sig.spot(instrument) else perp_rows(instrument, trade, margin, 1)
    if len(legs) > 1:
        total = sum(q for _, q in legs)
        rows.append(("Buy zone", f"{px(trade.lo)} {sig.DASH} {px(trade.hi)}"))
        rows.append(("", " · ".join(f"{q / total:.0%} at {px(p)}" for p, q in legs)))
        under, below = trade.lo, "below the zone"
    else:
        rows.append(("Buy at", px(legs[0][0])))
        under, below = legs[0][0], "below the buy"
    rows.append(("Stop", f"{px(trade.stop)}   ({sig.pct(trade.stop / under - 1, 1)} {below})"))
    if rules.partial > 0:
        label = "Take half" if rules.partial == 0.5 else f"Take {rules.partial:.0%}"
        at = ceil_to(avg * (1 + rules.partial_at), tick)
        rows.append((label, f"{px(at)}   ({sig.pct(rules.partial_at)})"))
    target = ceil_to(avg * (1 + trade.target_pct), tick)
    rows.append(("Target", f"{px(target)}   ({sig.pct(trade.target_pct)})"))
    why = [w for tag, w in (("loud", "loud-volume test"), ("bounce", "BTC bounce")) if tag in marks]
    if trade.size < 1 or why or trade.book_cap:
        size = "full" if trade.size >= 1 else f"{trade.size:.0%} of normal"
        cap = [f"capped to book depth ({trade.book_cap:.0%})"] if trade.book_cap else []
        rows.append(("Size", " · ".join([size, *why, *cap])))
    notes = [f"Not taken: {plain(refused)}"] if refused else []
    if rules.trail > 0:
        trail, after = f"{rules.trail:.0%}", f"+{rules.trail_after:.0%}"
        notes.append(f"Trailing stop {trail} below the high after {after}")
    days, hours = f"{rules.max_hold_days:g}", f"{rules.fill_hours:g}"
    notes.append(f"Exit after {days} days · unfilled buys cancel after {hours} h")
    if btc:
        notes.append(f"BTC {sig.pct(float(btc['d30']))} (30d) · {sig.pct(float(btc['d7']))} (7d)")
    warn = f"Volume {volx:.1f}{sig.TIMES} normal" if "loud" in marks and volx is not None else ""
    setup = f"Rule {shape} · {SETUPS[shape]}" if shape in SETUPS else trade.source
    return topics.signal(
        strategy=STRATEGY,
        head=sig.head("⚪", "NOT TAKEN", instrument)
        if refused
        else sig.head("🟢", "BUY", instrument),
        instrument=str(instrument.id),
        setup=setup,
        rows=rows,
        notes=notes,
        warn=warn,
        book=sig.book_rows(book),
    )


#: A refusal as `Calls.place` words it, by its opening, and as a reader is told it.
PLAIN = (
    ("below the venue minimum", "below the exchange minimum at this budget"),
    ("unsellable after the fee", "too small to sell back after the exchange's fee"),
    ("not enough free", "not enough free cash"),
    ("halted", "the rule is halted at its drawdown"),
    ("already managing it", "already in a trade on this coin"),
)


def refused_order(why: str) -> str:
    """An order the desk's risk check denied or the exchange rejected, or "" for another why."""
    if why.startswith("denied:") and "TRADING_MAX_POSITIONS" in why:
        return "the desk's position limit is full"
    # The raw reason stays in the log: the signals channel is public.
    if why.startswith("denied:"):
        return "refused by the desk's risk check"
    if why.startswith("rejected:"):
        return "the exchange refused the order"
    return ""


def plain(why: str) -> str:
    """A refusal in plain words; one not listed is shown as the rule logged it."""
    for start, words in PLAIN:
        if why.startswith(start):
            return words
    if said := refused_order(why):
        return said
    if why.endswith("already live"):
        return f"no room: {why.replace('live', 'open')}"
    if why.endswith(("already holds or is buying it", "already holds this coin")):
        return "another rule already holds or is buying this coin"
    if why.startswith("price") and "stop" in why:
        return "the price is already at or below the stop"
    if why.startswith("price") and "target" in why:
        return "the price is already past the target"
    return why


def not_taken(
    instrument: Any,
    call: Call,
    rules: Rules,
    why: str,
    *,
    btc: dict | None = None,
    volx: float | None = None,
    book: dict | None = None,
) -> dict[str, Any]:
    """The call as it would have been bought - its zone split by weight - and why it was not."""
    tick = float(instrument.price_increment)
    stop = stop_of(call, rules, tick)
    planned = Trade(
        id=0, instrument=str(instrument.id), source=call.source, lo=call.lo, hi=call.hi,
        stop=stop, first_stop=stop, target_pct=call.target, added_ms=0, size=call.size,
    )  # fmt: skip
    legs = legs_of(call, rules, tick)
    return entry(instrument, planned, legs, rules, btc=btc, volx=volx, refused=why, book=book)


def took_part(
    instrument: Any,
    trade: Trade,
    px: float,
    rules: Any,
    margin: str = "",
    side: int = 1,
    book: dict | None = None,
) -> dict[str, Any]:
    """The partial taken at its level: what was sold, its gain on the average entry, and the
    stop and target the rest keeps. `side` -1 is a short, whose gain is the fall."""
    price = lambda value: sig.price(instrument, value)  # noqa: E731
    gain = side * (px / trade.entry - 1) if trade.entry else 0.0
    share = f"{rules.partial:.0%}"
    rows = [] if sig.spot(instrument) else perp_rows(instrument, trade, margin, side)
    verb, did = ("Bought", "Sold") if side > 0 else ("Sold", "Bought back")
    rows.append((verb, f"{price(trade.entry)} average"))
    rows.append((did, f"{share} at {price(px)}   ({sig.pct(gain, 1)})"))
    target = trade.entry * (1 + side * trade.target_pct)
    rows.append(("Rest", f"stop {price(trade.stop)} · target {price(target)}"))
    shape, _ = tags(trade.source)
    word = "Take half" if rules.partial == 0.5 else f"Take {share}"
    setup = f"{word} at {sig.pct(rules.partial_at)}"
    return topics.signal(
        close=True,
        strategy=STRATEGY,
        head=sig.head("💰", "TOOK HALF" if rules.partial == 0.5 else f"TOOK {share}", instrument),
        instrument=str(instrument.id),
        setup=f"Rule {shape} · {setup}" if shape else setup,
        rows=rows,
        book=sig.book_rows(book),
    )


#: A trade's news as `(emoji, verb, what happened)`.
NEWS = {
    "added": ("📥", "BOUGHT MORE", "lower buy filled"),
    "break_even": ("🛡️", "STOP RAISED", "stop to break-even: BTC turned"),
    "trailing": ("🛡️", "STOP RAISED", "trailing stop on"),
    "expired": ("⌛", "NOT FILLED", "no order filled in time, orders cancelled"),
    "refused": ("⚪", "NOT TAKEN", ""),
}


def news(
    instrument: Any,
    trade: Trade,
    kind: str,
    rules: Any,
    margin: str = "",
    side: int = 1,
    book: dict | None = None,
) -> dict[str, Any]:
    """A held trade's levels after `kind` moved them, or a call that never filled or was
    refused. On a perp the market, side and leverage lead; `side` -1 is a short."""
    emoji, verb, words = NEWS[kind]
    if kind == "refused":
        words = f"not taken: {plain(trade.reason)}"
    price = lambda value: sig.price(instrument, value)  # noqa: E731
    tick = float(instrument.price_increment)
    up = ceil_to if side > 0 else floor_to
    shape, _ = tags(trade.source)
    rows = [] if sig.spot(instrument) else perp_rows(instrument, trade, margin, side)
    if kind in ("expired", "refused"):
        rows.append(("Zone", f"{price(trade.lo)} {sig.DASH} {price(trade.hi)}"))
    else:
        rows.append(("Bought" if side > 0 else "Sold", f"{price(trade.entry)} average"))
        rows.append(("Stop", f"{price(trade.stop)}   ({sig.pct(trade.stop / trade.entry - 1, 1)})"))
        if rules.partial > 0 and not trade.partial_done and kind == "added":
            at = up(trade.entry * (1 + side * rules.partial_at), tick)
            rows.append(("Take half", f"{price(at)}   ({sig.pct(side * rules.partial_at)})"))
        target = up(trade.entry * (1 + side * trade.target_pct), tick)
        rows.append(("Target", f"{price(target)}   ({sig.pct(side * trade.target_pct)})"))
    return topics.signal(
        close=kind != "added",
        strategy=STRATEGY,
        head=sig.head(emoji, verb, instrument),
        instrument=str(instrument.id),
        setup=f"Rule {shape} · {words}" if shape else words,
        rows=rows,
        book=sig.book_rows(book),
    )


#: A closed long market in the daily line, by `gates.long_gate`'s reason.
LONG_SHUT = {
    "flush": "flush stay-away", "flush_unmeasured": "flush unread",
    "btc": "BTC down over 30 days", "btc_unmeasured": "BTC unread", "mood": "mood too low",
}  # fmt: skip


def market_line(gauges: dict, now_ms: int, long_reason: str, short: tuple[str, str] | None) -> str:
    """The market as room read it at the report: BTC, mood, and whether each side may trade.
    `short` is `gates.short_gate`'s answer, None while the short side is off."""
    parts = []
    btc = gates.fresh(gauges.get(actors.BTC), now_ms, 1)
    if btc is not None:
        parts.append(f"BTC {sig.pct(float(btc['d7']), 1)} 7d · {sig.pct(float(btc['d30']), 1)} 30d")
    mood = gates.fresh(gauges.get(actors.MOOD), now_ms, 1)
    if mood is not None and mood.get("mood") is not None:
        parts.append(f"mood {float(mood['mood']):.0%}")
    shut = LONG_SHUT.get(long_reason, long_reason)
    parts.append(f"longs closed ({shut})" if long_reason else "longs open")
    if short is not None:
        parts.append(f"shorts resting ({short[1] or short[0]})" if short[0] else "shorts open")
    return "Market: " + " · ".join(parts)


def daily(
    anchor: Any,
    opened: int,
    closed: list[Trade],
    held: list[tuple[str, float, int, Trade]],
    market: str = "",
) -> dict[str, Any]:
    """The day for the operator's DM, not the signals channel: counts, the closed result, each
    rule's share of it, and each open trade's move and distance to its stop and target.
    `held` is `(symbol, price now, side, trade)`; distances are signed moves from the price."""
    money = lambda v: f"{'+' if v >= 0 else sig.MINUS}${abs(v):.2f}"  # noqa: E731
    lines = [market] if market else []
    lines.append(f"Opened {opened} · closed {len(closed)}")
    if closed:
        wins = sum(t.pnl >= 0 for t in closed)
        pnl = sum(t.pnl for t in closed)
        lines.append(f"Result {money(pnl)} ({wins} won · {len(closed) - wins} lost)")
    rules = sorted(
        {tags(t.source)[0] or t.source for t in closed}
        | {tags(t.source)[0] or t.source for *_, t in held}
    )
    for rule in rules:
        done = [t for t in closed if (tags(t.source)[0] or t.source) == rule]
        open_ = [
            (px, side, t) for _, px, side, t in held if (tags(t.source)[0] or t.source) == rule
        ]
        moves = [side * (px / t.entry - 1) for px, side, t in open_]
        part = [f"{len(done)} closed {money(sum(t.pnl for t in done))}"] if done else []
        if open_:
            part.append(f"{len(open_)} open, average {sig.pct(sum(moves) / len(moves), 1)}")
        lines.append(f"Rule {rule}: " + " · ".join(part))
    for name, px, side, t in held:
        target = t.entry * (1 + side * t.target_pct)
        now = sig.pct(side * (px / t.entry - 1), 1)
        stop, aim = sig.pct(t.stop / px - 1, 1), sig.pct(target / px - 1, 1)
        lines.append(f"{name} {now} (stop {stop} · target {aim})")
    return topics.alert(
        shape="trade",
        title=f"📊 Room's day · {sig.where(anchor)}",
        body="\n".join(lines),
        source="room",
        instrument=str(anchor.id),
        event="daily",
    )


def book_exit(instrument: Any, verb: str, words: str) -> dict[str, Any]:
    """A book-driven exit acted on, in fixed words: `closed: sell wall ahead`."""
    return topics.signal(
        strategy=STRATEGY,
        head=sig.head("🟡", verb, instrument),
        instrument=str(instrument.id),
        setup=words,
    )


def reason(why: str) -> str:
    if why.startswith("TARGET"):
        return "target hit"
    if why.startswith("closed by book"):
        return "closed by the book"
    if why.startswith("max hold"):
        return f"time exit ({why.removeprefix('max hold ')})"
    return REASONS.get(why, why)


def closed(
    instrument: Any, trade: Trade, margin: str = "", book: dict | None = None
) -> dict[str, Any]:
    """A closed trade's result, after fees: % of what it cost, and R of what it risked. On a
    perp, of what it bought, after funding too, under its market, side and leverage."""
    if sig.spot(instrument):
        result = trade.pnl / trade.cost if trade.cost else 0.0
        rows = [("Bought", f"{sig.price(instrument, trade.entry)} average")]
    else:
        result = trade.pnl / trade.spent if trade.spent else 0.0
        rows = [
            *perp_rows(instrument, trade, margin, 1),
            ("Bought", f"{sig.price(instrument, trade.entry)} average"),
        ]
    r_mult = f" · {trade.pnl / trade.risk:+.2f}R".replace("-", sig.MINUS) if trade.risk else ""
    rows.append(("Result", f"{sig.pct(result, 1)}{r_mult}"))
    shape, _ = tags(trade.source)
    return topics.signal(
        close=True,
        strategy=STRATEGY,
        head=sig.head("✅" if trade.pnl >= 0 else "🔻", "CLOSED", instrument),
        instrument=str(instrument.id),
        setup=f"Rule {shape} · {reason(trade.reason)}" if shape else reason(trade.reason),
        rows=rows,
        book=sig.book_rows(book),
    )


#: What each short variant is, as a reader is told it.
SHORT_SETUPS = {"A2-fail": "lost the floor A2 bought", "A-short": "quiet base breaks down"}


def short_rule(trade: Trade) -> str:
    """`scanner A2-fail` as `A2-fail`."""
    return trade.source.removeprefix("scanner ")


def short_setup(trade: Trade) -> str:
    rule = short_rule(trade)
    return f"Rule {rule} · {SHORT_SETUPS[rule]}" if rule in SHORT_SETUPS else trade.source


def leverage(trade: Trade, margin: str) -> str:
    return f"{trade.leverage}x {margin}"  # type: ignore[attr-defined]


def perp_rows(instrument: Any, trade: Trade, margin: str, side: int = -1) -> list[tuple[str, str]]:
    """The market, the side and the leverage, read off the instrument traded and the trade."""
    return [
        ("Market", sig.market_label(instrument)),
        ("Side", sig.side_label(instrument, side)),
        ("Leverage", leverage(trade, margin)),
    ]


def short_entry(
    instrument: Any,
    trade: Trade,
    legs: list[tuple[float, float]],
    rules: Any,
    *,
    btc: dict | None = None,
    book: dict | None = None,
) -> dict[str, Any]:
    """A short's sells as placed, bottom first: the mirror of `entry`, with the contract and
    the leverage set for this trade. `rules` is a `_perps.ShortRules`."""
    tick = float(instrument.price_increment)
    px = lambda value: sig.price(instrument, value)  # noqa: E731
    avg = sum(p * q for p, q in legs) / sum(q for _, q in legs)
    rows = perp_rows(instrument, trade, rules.margin)
    if len(legs) > 1:
        total = sum(q for _, q in legs)
        rows.append(("Sell zone", f"{px(trade.lo)} {sig.DASH} {px(trade.hi)}"))
        rows.append(("", " · ".join(f"{q / total:.0%} at {px(p)}" for p, q in legs)))
        over, above = trade.hi, "above the zone"
    else:
        rows.append(("Sell at", px(legs[0][0])))
        over, above = legs[0][0], "above the sell"
    rows.append(("Stop", f"{px(trade.stop)}   ({sig.pct(trade.stop / over - 1, 1)} {above})"))
    if rules.partial > 0:
        at = floor_to(avg * (1 - rules.partial_at), tick)
        rows.append(("Take half", f"{px(at)}   ({sig.pct(-rules.partial_at)})"))
    target = floor_to(avg * (1 - trade.target_pct), tick)
    rows.append(("Target", f"{px(target)}   ({sig.pct(-trade.target_pct)})"))
    cap = [f"capped to book depth ({trade.book_cap:.0%})"] if trade.book_cap else []
    rows.append(("Size", " · ".join([f"{trade.size:.0%} of normal", *cap])))
    notes = [
        f"Trailing stop {rules.trail:.0%} above the low after {sig.pct(-rules.trail_after)}",
        f"Exit after {rules.max_hold_days:g} days · unfilled sells cancel after "
        f"{rules.fill_hours:g} h",
    ]
    if btc:
        notes.append(f"BTC {sig.pct(float(btc['d30']))} (30d) · {sig.pct(float(btc['d7']))} (7d)")
    return topics.signal(
        strategy=STRATEGY,
        head=sig.head("🔴", "SHORT", instrument),
        instrument=str(instrument.id),
        setup=short_setup(trade),
        rows=rows,
        notes=notes,
        book=sig.book_rows(book),
    )


def short_closed(
    instrument: Any, trade: Trade, margin: str, book: dict | None = None
) -> dict[str, Any]:
    """A closed short's result after fees and funding: % of what it sold, and R of its risk."""
    result = trade.pnl / trade.spent if trade.spent else 0.0
    rows = [
        *perp_rows(instrument, trade, margin),
        ("Sold", f"{sig.price(instrument, trade.entry)} average"),
    ]
    r_mult = f" · {trade.pnl / trade.risk:+.2f}R".replace("-", sig.MINUS) if trade.risk else ""
    rows.append(("Result", f"{sig.pct(result, 1)}{r_mult}"))
    return topics.signal(
        close=True,
        strategy=STRATEGY,
        head=sig.head("✅" if trade.pnl >= 0 else "🔻", "CLOSED", instrument),
        instrument=str(instrument.id),
        setup=f"Rule {short_rule(trade)} · {reason(trade.reason)}",
        rows=rows,
        book=sig.book_rows(book),
    )
