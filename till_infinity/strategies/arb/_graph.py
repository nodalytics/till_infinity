"""Assets as nodes, books as edges, and the cycles through them that pay after taker fees.

A node is `ASSET@ACCOUNT`; a market gives a buy edge at the asks and a sell edge at the
bids, each net of its taker fee. A `Link` joins one asset held on two accounts, so a
cross-venue cycle closes on inventory. All of it is pure over a snapshot of books.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Market:
    """One book. `fee` is the taker fee as a fraction of what the leg receives."""

    id: str
    base: str
    quote: str
    fee: float
    #: Base quantity increment; 0 is continuous.
    step: float = 0.0
    min_qty: float = 0.0
    #: In the quote asset.
    min_notional: float = 0.0


@dataclass(frozen=True, slots=True)
class Book:
    """Best level first on both sides, `(price, size)` with size in the base asset."""

    bids: tuple[tuple[float, float], ...]
    asks: tuple[tuple[float, float], ...]
    at_ms: int = 0


@dataclass(frozen=True, slots=True)
class Link:
    """One asset held on two accounts; crossing it moves no coin, it spends inventory."""

    a: str
    b: str
    #: The rebalancing cost charged per use, as a fraction.
    cost: float = 0.0


@dataclass(frozen=True, slots=True)
class Step:
    """One directed hop: a market bought or sold, or a link crossed."""

    src: str
    dst: str
    market: Market | None = None
    buy: bool = False
    link: Link | None = None

    @property
    def name(self) -> str:
        if self.market is None:
            return f"{self.src}~{self.dst}"
        return f"{'buy' if self.buy else 'sell'} {self.market.id}"


@dataclass(frozen=True, slots=True)
class Cycle:
    """Steps that start and end on the same node; `log_return` is at the touch, net of fees."""

    steps: tuple[Step, ...]
    log_return: float

    @property
    def edge(self) -> float:
        return math.expm1(self.log_return)

    @property
    def legs(self) -> int:
        return sum(1 for s in self.steps if s.market is not None)

    @property
    def start(self) -> str:
        return self.steps[0].src

    def key(self) -> tuple[str, ...]:
        """The same cycle from any starting node has one key."""
        names = [s.name for s in self.steps]
        k = min(range(len(names)), key=lambda i: names[i:] + names[:i])
        return tuple(names[k:] + names[:k])


def node(asset: str, account: str) -> str:
    return f"{asset}@{account}"


def asset_of(name: str) -> str:
    return name.split("@", 1)[0]


def links_between(nodes: Iterable[str], cost: float = 0.0) -> tuple[Link, ...]:
    """A link for every asset held on more than one account, each pair once."""
    by_asset: dict[str, list[str]] = {}
    for n in sorted(set(nodes)):
        by_asset.setdefault(asset_of(n), []).append(n)
    return tuple(
        Link(a, b, cost)
        for held in by_asset.values()
        for i, a in enumerate(held)
        for b in held[i + 1 :]
    )


def venue_links(nodes: Iterable[str], on: bool, unlinked: Iterable[str] = ()) -> tuple[Link, ...]:
    """The links a desk joins: none while `on` is off, so every cycle stays on one venue."""
    if not on:
        return ()
    skip = set(unlinked)
    return tuple(k for k in links_between(nodes) if asset_of(k.a) not in skip)


@dataclass(slots=True)
class Graph:
    markets: tuple[Market, ...]
    links: tuple[Link, ...] = ()
    steps: tuple[Step, ...] = field(init=False)

    def __post_init__(self) -> None:
        out: list[Step] = []
        for m in self.markets:
            out.append(Step(m.quote, m.base, m, True))
            out.append(Step(m.base, m.quote, m, False))
        for k in self.links:
            out.append(Step(k.a, k.b, link=k))
            out.append(Step(k.b, k.a, link=k))
        self.steps = tuple(out)

    def nodes(self) -> tuple[str, ...]:
        return tuple(sorted({s.src for s in self.steps} | {s.dst for s in self.steps}))


def usable(book: Book | None, now_ms: int, stale_ms: int) -> bool:
    """A book older than `stale_ms` is absent, never its last good quote. 0 never ages."""
    if book is None or not book.bids or not book.asks:
        return False
    return not (stale_ms and now_ms - book.at_ms > stale_ms)


def touch_rate(step: Step, book: Book | None) -> float:
    """What one unit of `step.src` becomes at the touch, net of fee; 0 when unpriceable."""
    if step.link is not None:
        return 1.0 - step.link.cost
    if book is None or step.market is None:
        return 0.0
    fee = 1.0 - step.market.fee
    if step.buy:
        ask = book.asks[0][0] if book.asks else 0.0
        return fee / ask if ask > 0 else 0.0
    bid = book.bids[0][0] if book.bids else 0.0
    return bid * fee if bid > 0 else 0.0


def log_rates(
    graph: Graph, books: Mapping[str, Book], now_ms: int = 0, stale_ms: int = 0
) -> list[tuple[Step, float]]:
    """Every step with a live book and its log rate; a stale or empty book drops both edges."""
    out = []
    for s in graph.steps:
        book = None
        if s.market is not None:
            book = books.get(s.market.id)
            if not usable(book, now_ms, stale_ms):
                continue
        r = touch_rate(s, book)
        if r > 0:
            out.append((s, math.log(r)))
    return out


def _simple_cycles(walk: Sequence[Step]) -> list[tuple[Step, ...]]:
    """Split a closed walk into the simple cycles it is made of."""
    out: list[tuple[Step, ...]] = []
    stack: list[Step] = []
    where: dict[str, int] = {}
    for s in walk:
        if not stack:
            where = {s.src: 0}
        stack.append(s)
        if s.dst in where:
            i = where[s.dst]
            out.append(tuple(stack[i:]))
            for t in stack[i:]:
                where.pop(t.dst, None)
            del stack[i:]
            where[s.dst] = i
        else:
            where[s.dst] = len(stack)
    return out


def _close_links(
    best: dict[str, float], par: dict[str, tuple[str, Step, int]], links: Sequence[Step], k: int
) -> None:
    """Carry each node's value across its links inside one layer: a link is not a leg."""
    changed = True
    while changed:
        changed = False
        for s in links:
            d = best.get(s.src)
            if d is None:
                continue
            v = d + math.log(1.0 - s.link.cost) if s.link and s.link.cost < 1 else -math.inf
            if v > best.get(s.dst, -math.inf):
                best[s.dst] = v
                par[s.dst] = (s.src, s, k)
                changed = True


def cycles(
    graph: Graph,
    books: Mapping[str, Book],
    sources: Sequence[str],
    max_legs: int = 4,
    now_ms: int = 0,
    stale_ms: int = 0,
    min_log: float = 0.0,
) -> list[Cycle]:
    """Profitable cycles at the touch, best first, found from each source node.

    A layered Bellman-Ford keeps the best walk of exactly k legs back to each source for k
    up to `max_legs` (0: the node count, unbounded); links ride free inside a layer. Walks
    split into simple cycles, so a profitable loop away from the source is reported too.
    """
    rated = log_rates(graph, books, now_ms, stale_ms)
    rate = {id(s): w for s, w in rated}
    trades = [(s, w) for s, w in rated if s.market is not None]
    links = [s for s, _ in rated if s.link is not None]
    out: dict[tuple[str, ...], Cycle] = {}
    layers = max_legs if max_legs > 0 else max(2, len(graph.nodes()))
    for source in sources:
        best: dict[str, float] = {source: 0.0}
        par0: dict[str, tuple[str, Step, int]] = {}
        _close_links(best, par0, links, 0)
        back = [par0]
        for k in range(1, layers + 1):
            nxt: dict[str, float] = {}
            par: dict[str, tuple[str, Step, int]] = {}
            for s, w in trades:
                d = best.get(s.src)
                if d is None:
                    continue
                v = d + w
                if v > nxt.get(s.dst, -math.inf):
                    nxt[s.dst] = v
                    par[s.dst] = (s.src, s, k - 1)
            _close_links(nxt, par, links, k)
            back.append(par)
            best = nxt
            if best.get(source, -math.inf) > min_log:
                walk: list[Step] = []
                at, layer = source, k
                while not (layer == 0 and at == source):
                    prev, step, layer_before = back[layer][at]
                    walk.append(step)
                    at, layer = prev, layer_before
                walk.reverse()
                for steps in _simple_cycles(walk):
                    total = sum(rate[id(s)] for s in steps)
                    if total > min_log:
                        c = Cycle(steps, total)
                        key = c.key()
                        if key not in out or out[key].log_return < total:
                            out[key] = c
            if not best:
                break
    return sorted(out.values(), key=lambda c: -c.log_return)


def rotate_to(cycle: Cycle, starts: Iterable[str]) -> Cycle:
    """The same cycle begun at the first of `starts` it passes through, if any."""
    wanted = list(starts)
    for want in wanted:
        for i, s in enumerate(cycle.steps):
            if s.src == want:
                return Cycle(cycle.steps[i:] + cycle.steps[:i], cycle.log_return)
    return cycle


@dataclass(frozen=True, slots=True)
class Fill:
    """One leg walked through its book: what goes in, what comes out, and the order."""

    step: Step
    amount_in: float
    amount_out: float
    #: Base quantity of the order; 0 on a link.
    qty: float = 0.0
    #: The furthest level the leg reaches: the limit of an IOC that takes exactly this.
    worst: float = 0.0


def _floor(x: float, step: float) -> float:
    if step <= 0:
        return x
    return math.floor(x / step + 1e-9) * step


def fill_leg(  # noqa: PLR0911 - each refusal is its own minimum, said where it applies
    step: Step, book: Book | None, amount_in: float
) -> Fill | None:
    """Spend `amount_in` of `step.src` through the visible depth; None past it or below a floor."""
    if step.link is not None:
        return Fill(step, amount_in, amount_in * (1.0 - step.link.cost))
    m = step.market
    if m is None or book is None or amount_in <= 0:
        return None
    if step.buy:
        left, base, worst = amount_in, 0.0, 0.0
        for price, size in book.asks:
            take = min(size, left / price)
            base += take
            left -= take * price
            worst = price
            if left <= price * 1e-12:
                break
        else:
            if left > amount_in * 1e-9:
                return None
        qty = _floor(base, m.step)
        if qty <= 0:
            return None
        spent, need = 0.0, qty
        for price, size in book.asks:
            take = min(size, need)
            spent += take * price
            need -= take
            if need <= 1e-15:
                break
        if qty < m.min_qty or spent < m.min_notional:
            return None
        return Fill(step, spent, qty * (1.0 - m.fee), qty, worst)
    qty = _floor(amount_in, m.step)
    if qty <= 0 or qty < m.min_qty:
        return None
    need, got, worst = qty, 0.0, 0.0
    for price, size in book.bids:
        take = min(size, need)
        got += take * price
        need -= take
        worst = price
        if need <= 1e-15:
            break
    if need > qty * 1e-9 or got < m.min_notional:
        return None
    return Fill(step, qty, got * (1.0 - m.fee), qty, worst)


@dataclass(frozen=True, slots=True)
class Sized:
    """A cycle walked at one starting amount: every leg, and the start asset gained."""

    cycle: Cycle
    fills: tuple[Fill, ...]
    #: What the step rounding leaves unspent mid-cycle, valued along the rest of the cycle.
    #: It stays in inventory, so it is not lost.
    dust: float = 0.0

    @property
    def amount(self) -> float:
        return self.fills[0].amount_in

    @property
    def profit(self) -> float:
        """Start asset back, plus the dust, less start asset spent."""
        return self.fills[-1].amount_out - self.fills[0].amount_in + self.dust

    @property
    def edge(self) -> float:
        return self.profit / self.amount if self.amount > 0 else 0.0


def walk(cycle: Cycle, books: Mapping[str, Book], amount: float) -> Sized | None:
    """The cycle at `amount` of its start asset, each leg spending what the last one gave."""
    fills: list[Fill] = []
    left: list[float] = []
    have = amount
    for s in cycle.steps:
        f = fill_leg(s, books.get(s.market.id) if s.market else None, have)
        if f is None:
            return None
        fills.append(f)
        left.append(have - f.amount_in)
        have = f.amount_out
    dust, onward = 0.0, 1.0
    for i in range(len(fills) - 1, 0, -1):
        f = fills[i]
        onward *= f.amount_out / f.amount_in if f.amount_in > 0 else 0.0
        dust += left[i] * onward
    return Sized(cycle, tuple(fills), dust)


def size(
    cycle: Cycle,
    books: Mapping[str, Book],
    cap: float,
    min_edge: float = 0.0,
    floor: float = 0.0,
    points: int = 24,
) -> Sized | None:
    """The amount in `[floor, cap]` with the largest profit whose edge clears `min_edge`.

    Depth makes the edge fall with size, so the largest profit is interior; a geometric
    grid finds it without assuming the curve is smooth across the step rounding.
    """
    if cap <= 0:
        return None
    lo = floor if floor > 0 else cap / 1e4
    if lo > cap:
        return None
    best: Sized | None = None
    for i in range(points):
        amount = lo * (cap / lo) ** (i / max(1, points - 1))
        got = walk(cycle, books, amount)
        if got is None or got.edge < min_edge:
            continue
        if best is None or got.profit > best.profit:
            best = got
    return best


def deltas(fills: Iterable[Fill]) -> dict[str, float]:
    """Each node's change in holdings from these fills."""
    out: dict[str, float] = {}
    for f in fills:
        out[f.step.src] = out.get(f.step.src, 0.0) - f.amount_in
        out[f.step.dst] = out.get(f.step.dst, 0.0) + f.amount_out
    return out
