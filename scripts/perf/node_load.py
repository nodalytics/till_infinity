"""The production desk set through `BacktestEngine` at production's feed rates.

Builds desks and actors as `node/live.py` does from a KEY=VALUE flags file, and loops
Bybit's public `orderbook.50` frames (one JSON a line) for the market makers. Rates
measured 2026-12-26, per second: Deriv 1 a symbol, MT5 8 in all, Bybit BTC 9.4, Binance
BTC 3.3. HTTP polls, websockets and scanners are live-only and not here.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import resource
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

DERIV = [
    *("frxEURUSD", "frxGBPUSD", "frxAUDUSD", "cryBTCUSD", "cryETHUSD", "R_75", "BOOM1000"),
    *("JD75", "stpRNG", "R_25", "R_100", "stpRNG2", "stpRNG3", "stpRNG4", "stpRNG5"),
]
DERIV_PX = {"cryBTCUSD": 95_000.0, "cryETHUSD": 3_300.0, "frxEURUSD": 1.04, "frxGBPUSD": 1.25}
MM_DEFAULT = ["AERO", "SPX", "NIGHT", "KAS", "LDO", "FF", "BIRB"]
NFI_DEFAULT = ["VIRTUAL", "PUMP", "INJ"]
MT5_QUOTES_PER_S = 8.0
BYBIT_BTC_QUOTES_PER_S = 9.4
BINANCE_BTC_QUOTES_PER_S = 3.3
NS = 1_000_000_000
T0 = 1_766_966_400 * NS  # 2025-12-29T00:00Z, a Monday


def flags(path: str) -> None:
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            os.environ[key] = value


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--flags", required=True)
    p.add_argument("--book", required=True, help="Bybit public orderbook.50 frames, jsonl")
    p.add_argument("--hours", type=float, default=6.0)
    p.add_argument("--warm-hours", type=float, default=0.0, help="bars-only lead-in")
    p.add_argument("--mm", type=int, default=7, help="market-making coins")
    p.add_argument("--nfi", type=int, default=3, help="NFI coins")
    p.add_argument("--no-mt5", action="store_true")
    p.add_argument("--no-basket-extra", action="store_true", help="drop untraded quote feeds")
    p.add_argument("--log-level", default="INFO")
    p.add_argument("--mem", action="store_true", help="tracemalloc snapshot at the end")
    p.add_argument("--out", default="")
    return p.parse_args()


# ----------------------------------------------------------------- instruments


def deriv_instrument(symbol: str):
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
    from nautilus_trader.model.objects import Price, Quantity

    from till_infinity.venues.deriv.parsing.instruments import _make_cfd

    prec = 2 if DERIV_PX.get(symbol, 0) > 100 or not symbol.startswith("frx") else 5
    return _make_cfd(
        InstrumentId(Symbol(symbol), Venue("DERIV")),
        Symbol(symbol),
        None,
        USD,
        prec,
        2,
        Price(10.0**-prec, prec),
        Quantity(0.01, 2),
        Quantity(1, 0),
        Decimal("0.01"),
        Decimal("0.01"),
        0,
        asset_class="CRYPTOCURRENCY" if symbol.startswith("cry") else "FX",
    )


def mt5_instrument(symbol: str):
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
    from nautilus_trader.model.objects import Price, Quantity

    from till_infinity.venues.deriv.parsing.instruments import _make_cfd

    return _make_cfd(
        InstrumentId(Symbol(symbol), Venue("MT5")),
        Symbol(symbol),
        None,
        USD,
        3,
        2,
        Price(0.001, 3),
        Quantity(0.01, 2),
        Quantity(1, 0),
        Decimal("0.01"),
        Decimal("0.01"),
        0,
    )


def spot_pair(coin: str, venue: str, suffix: str, price_prec: int, size_prec: int):
    from nautilus_trader.model.currencies import USDT
    from nautilus_trader.model.enums import CurrencyType
    from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
    from nautilus_trader.model.instruments import CurrencyPair
    from nautilus_trader.model.objects import Currency, Money, Price, Quantity

    try:
        base = Currency.from_str(coin)
    except Exception:
        base = Currency(coin, 8, 0, coin, CurrencyType.CRYPTO)
        Currency.register(base)
    step = 10.0**-size_prec
    return CurrencyPair(
        instrument_id=InstrumentId(Symbol(f"{coin}USDT{suffix}"), Venue(venue)),
        raw_symbol=Symbol(f"{coin}USDT"),
        base_currency=base,
        quote_currency=USDT,
        price_precision=price_prec,
        size_precision=size_prec,
        price_increment=Price(10.0**-price_prec, price_prec),
        size_increment=Quantity(step, size_prec),
        lot_size=None,
        max_quantity=Quantity(1e9, size_prec),
        min_quantity=Quantity(step, size_prec),
        max_notional=None,
        min_notional=Money(5.0, USDT),
        max_price=Price(1e6, price_prec),
        min_price=Price(10.0**-price_prec, price_prec),
        margin_init=Decimal(0),
        margin_maint=Decimal(0),
        maker_fee=Decimal("0.001"),
        taker_fee=Decimal("0.001"),
        ts_event=0,
        ts_init=0,
    )


# ----------------------------------------------------------------- data


def book_frames(path: str) -> dict[str, list[dict]]:
    """Frames per coin from a Bybit capture, snapshot first."""
    by: dict[str, list[dict]] = {}
    for line in Path(path).read_text().splitlines():
        msg = json.loads(line)
        topic = msg.get("topic", "")
        if not topic.startswith("orderbook."):
            continue
        coin = topic.split(".")[-1].removesuffix("USDT")
        by.setdefault(coin, []).append(msg)
    return {c: f for c, f in by.items() if f and f[0]["type"] == "snapshot"}


def _decimals(text: str) -> int:
    return len(text.split(".")[1].rstrip("0")) if "." in text else 0


def precisions(frames: list[dict]) -> tuple[int, int]:
    px = sz = 0
    for f in frames[:50]:
        for side in ("b", "a"):
            for p, q in f["data"][side]:
                px, sz = max(px, _decimals(p)), max(sz, _decimals(q))
    return px, sz


def book_deltas(instrument, frames: list[dict], start: int, end: int) -> list:
    """The capture looped from `start` to `end`, each loop opening on its snapshot."""
    from nautilus_trader.model.data import BookOrder, OrderBookDelta, OrderBookDeltas
    from nautilus_trader.model.enums import BookAction, OrderSide, RecordFlag

    iid = instrument.id
    first = frames[0]["ts"]
    span = (frames[-1]["ts"] - first + 1000) * 1_000_000
    out = []
    loop = 0
    seq = 0
    while True:
        base = start + loop * span
        if base >= end:
            break
        for k, f in enumerate(frames):
            ts = base + (f["ts"] - first) * 1_000_000
            if ts >= end:
                break
            rows = []
            if f["type"] == "snapshot" or k == 0:
                rows.append(OrderBookDelta.clear(iid, seq, ts, ts))
            for key, side in (("b", OrderSide.BUY), ("a", OrderSide.SELL)):
                for p, q in f["data"][key]:
                    size = instrument.make_qty(float(q))
                    price = instrument.make_price(float(p))
                    if f["type"] == "snapshot" or k == 0:
                        action = BookAction.ADD
                    else:
                        action = BookAction.DELETE if size.as_double() == 0 else BookAction.UPDATE
                    order = BookOrder(side, price, size, 0)
                    rows.append(OrderBookDelta(iid, action, order, 0, seq, ts, ts))
            if not rows:
                continue
            seq += 1
            last = rows[-1]
            rows[-1] = OrderBookDelta(iid, last.action, last.order, RecordFlag.F_LAST, seq, ts, ts)
            out.append(OrderBookDeltas(iid, rows))
        loop += 1
    return out


def quotes(instrument, price: float, per_s: float, start: int, end: int, seed: int):
    from nautilus_trader.model.data import QuoteTick

    rng = random.Random(seed)
    step = int(NS / per_s)
    half = max(price * 2e-5, float(instrument.price_increment))
    size = instrument.make_qty(1.0)
    out = []
    t = start + rng.randrange(step)
    while t < end:
        price *= math.exp(rng.gauss(0.0, 2e-4 * math.sqrt(1 / per_s)))
        out.append(
            QuoteTick(
                instrument.id,
                instrument.make_price(price - half),
                instrument.make_price(price + half),
                size,
                size,
                t,
                t,
            )
        )
        t += step
    return out


def bars(instrument, bar_type, price: float, seconds: int, start: int, end: int, seed: int):
    from nautilus_trader.model.data import Bar

    rng = random.Random(seed)
    out = []
    t = start + seconds * NS
    while t <= end:
        o = price
        path = [o * math.exp(rng.gauss(0.0, 0.004)) for _ in range(4)]
        c = path[-1]
        h, lo = max(o, *path), min(o, *path)
        out.append(
            Bar(
                bar_type,
                instrument.make_price(o),
                instrument.make_price(h),
                instrument.make_price(lo),
                instrument.make_price(c),
                instrument.make_qty(1000.0 + rng.random() * 1000),
                t,
                t,
            )
        )
        price = c
        t += seconds * NS
    return out


# ----------------------------------------------------------------- build


def build(args):  # noqa: PLR0915 - one venue after another, read top to bottom
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USD, USDT
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, BookType, OmsType
    from nautilus_trader.model.identifiers import Venue
    from nautilus_trader.model.objects import Money

    from till_infinity.node import desks, live

    log_file = args.out and str(Path(args.out) / "engine.log")
    engine = BacktestEngine(
        BacktestEngineConfig(
            trader_id="TILL-001",
            logging=LoggingConfig(
                log_level="OFF" if log_file else args.log_level,
                log_level_file=args.log_level if log_file else None,
                log_directory=args.out or None,
                log_file_name="engine" if log_file else None,
                bypass_logging=args.log_level == "OFF",
            ),
        )
    )
    start = T0 + int(args.warm_hours * 3600 * NS)
    end = start + int(args.hours * 3600 * NS)
    lead = T0
    data: list = []

    engine.add_venue(
        Venue("DERIV"), OmsType.NETTING, AccountType.MARGIN, [Money(100_000, USD)], USD
    )
    traded_deriv = set(os.environ["TRADING_SYMBOLS_FOR_BANDS"].split(","))
    for k, symbol in enumerate(DERIV):
        inst = deriv_instrument(symbol)
        engine.add_instrument(inst)
        if args.no_basket_extra and symbol not in traded_deriv:
            continue
        data += quotes(inst, DERIV_PX.get(symbol, 1_000.0), 1.0, lead, end, seed=k)

    if not args.no_mt5:
        engine.add_venue(
            Venue("MT5"), OmsType.HEDGING, AccountType.MARGIN, [Money(100_000, USD)], USD
        )
        mt5 = os.environ["TRADING_SYMBOLS_MT5"].split(",")
        for k, symbol in enumerate(mt5):
            inst = mt5_instrument(symbol)
            engine.add_instrument(inst)
            if not args.no_basket_extra:
                data += quotes(inst, 1_000.0, MT5_QUOTES_PER_S / len(mt5), start, end, 100 + k)

    frames = book_frames(args.book)
    have = sorted(frames, key=lambda c: -len(frames[c]))
    mm = [c for c in MM_DEFAULT if c in frames] + [c for c in have if c not in MM_DEFAULT]
    mm = [c for c in mm if c not in NFI_DEFAULT]
    picked = [mm[k % len(mm)] for k in range(args.mm)]
    from nautilus_trader.model.currencies import BTC

    balances = [Money(1_000_000, USDT), Money(10, BTC)]
    pairs = []
    for k, coin in enumerate(picked):
        name = coin if k < len(mm) else f"{coin}{k // len(mm)}"
        px, sz = precisions(frames[coin])
        inst = spot_pair(name, "BYBIT", "-SPOT", px, sz)
        pairs.append((inst, frames[coin]))
        balances.append(Money(1_000_000, inst.base_currency))
    nfi = []
    for k in range(args.nfi):
        coin = NFI_DEFAULT[k % len(NFI_DEFAULT)] + ("" if k < len(NFI_DEFAULT) else str(k))
        inst = spot_pair(coin, "BYBIT", "-SPOT", 5, 1)
        nfi.append(inst)
    btc_bybit = spot_pair("BTC", "BYBIT", "-SPOT", 2, 6)
    engine.add_venue(
        Venue("BYBIT"),
        OmsType.NETTING,
        AccountType.CASH,
        balances,
        None,
        book_type=BookType.L2_MBP,
    )
    for inst, f in pairs:
        engine.add_instrument(inst)
        data += book_deltas(inst, f, start, end)
    for k, inst in enumerate(nfi):
        engine.add_instrument(inst)
        bt = BarType.from_str(f"{inst.id}-5-MINUTE-LAST-EXTERNAL")
        data += bars(inst, bt, 1.0, 300, lead, end, seed=200 + k)
    engine.add_instrument(btc_bybit)
    if not args.no_basket_extra:
        data += quotes(btc_bybit, 95_000.0, BYBIT_BTC_QUOTES_PER_S, start, end, seed=300)

    engine.add_venue(
        Venue("BINANCE"), OmsType.NETTING, AccountType.CASH, [Money(1_000_000, USDT)], None
    )
    btc_binance = spot_pair("BTC", "BINANCE", "", 2, 5)
    engine.add_instrument(btc_binance)
    data += quotes(btc_binance, 95_000.0, BINANCE_BTC_QUOTES_PER_S, start, end, seed=400)
    bt = BarType.from_str(f"{btc_binance.id}-1-HOUR-LAST-EXTERNAL")
    data += bars(btc_binance, bt, 95_000.0, 3600, lead, end, seed=401)

    engine.add_data(data, sort=True)

    strategies, _ = desks.build_all()
    for inst, _ in pairs:
        strategies += desks.for_symbol("BYBIT", inst.id.symbol.value, desks.MM)
    for inst in nfi:
        strategies += desks.for_symbol("BYBIT", inst.id.symbol.value)
    for s in strategies:
        engine.add_strategy(s)
    engine.add_strategy(live._sweeper(strategies))
    actors = [
        a
        for a in live._actors(len(strategies))
        if type(a).__name__ not in ("UniverseScanner", "EtfFlows", "Announcer")
    ]
    for a in actors:
        engine.add_actor(a)
    return engine, len(data), strategies, actors, (start, end)


def main() -> None:
    args = parse_args()
    flags(args.flags)
    work = Path(args.out or tempfile.mkdtemp(prefix="node-load-"))
    work.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("JOURNAL_DB", str(work / "desk.db"))
    os.environ.setdefault("TILL_HEARTBEAT", str(work / "heartbeat"))
    if args.mem:
        import tracemalloc

        tracemalloc.start(25)
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    c0 = time.process_time()
    engine, events, strategies, actors, (_, end) = build(args)
    built = time.process_time() - c0
    rss_built = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    c1 = time.process_time()
    w1 = time.time()
    engine.run()
    cpu = time.process_time() - c1
    wall = time.time() - w1
    rss_run = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    sim_s = (end - T0) / NS
    orders = engine.cache.orders()
    import hashlib

    rows = sorted(
        (
            str(o.strategy_id),
            o.ts_init,
            str(o.side),
            str(o.quantity),
            str(getattr(o, "price", "")),
            str(o.status),
            str(o.filled_qty),
            str(o.avg_px),
        )
        for o in orders
    )
    rows += sorted(
        (str(p.id), str(p.side), str(p.quantity), str(p.realized_pnl), str(p.event_count))
        for p in engine.cache.positions()
    )
    report = {
        "fingerprint": hashlib.sha256(repr(rows).encode()).hexdigest()[:16],
        "mm": args.mm,
        "nfi": args.nfi,
        "hours": args.hours,
        "events": events,
        "strategies": len(strategies),
        "actors": [type(a).__name__ for a in actors],
        "orders": len(orders),
        "fills": sum(1 for o in orders if o.filled_qty.as_double() > 0),
        "positions": len(engine.cache.positions()),
        "build_cpu_s": round(built, 2),
        "run_cpu_s": round(cpu, 2),
        "run_wall_s": round(wall, 2),
        "cpu_per_sim_hour_s": round(cpu / (sim_s / 3600), 3),
        "us_per_event": round(cpu / max(events, 1) * 1e6, 1),
        "maxrss_mb_start": rss0 // 1024,
        "maxrss_mb_built": rss_built // 1024,
        "maxrss_mb_run": rss_run // 1024,
    }
    if args.mem:
        import tracemalloc

        snap = tracemalloc.take_snapshot()
        top = snap.statistics("filename")[:25]
        report["tracemalloc_mb"] = round(
            sum(s.size for s in snap.statistics("filename")) / 2**20, 1
        )
        report["tracemalloc_top"] = [
            (str(s.traceback[0].filename).split("site-packages/")[-1], round(s.size / 2**20, 2))
            for s in top
        ]
    print(json.dumps(report, indent=1))
    if args.out:
        (work / "report.json").write_text(json.dumps(report, indent=1))
    engine.dispose()
    sys.stdout.flush()


if __name__ == "__main__":
    main()
