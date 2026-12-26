"""The spot universe scan: which coins pass, in what order, and who keeps a seat.

Each exclusion is shown beside a control coin that differs only in the property the
filter reads, so a filter that refused everything would fail its control.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from till_infinity.risk.universe.markets import (
    DAY_MS,
    Bybit,
    Daily,
    Fetcher,
    Listing,
    ThrottledError,
    Ticker,
)
from till_infinity.risk.universe.membership import Membership
from till_infinity.risk.universe.screen import Coin, Filters, first, rank, second, third
from till_infinity.risk.universe.sweep import context, sweep

F = Filters()


def _listing(base: str = "SOL", **kw) -> Listing:
    fields = {"symbol": f"{base}USDT", "base": base, "quote": "USDT", "trading": True} | kw
    return Listing(**fields)


def _ticker(symbol: str = "SOLUSDT", turnover: float = 5e6, bid=99.99, ask=100.01) -> Ticker:
    return Ticker(symbol=symbol, bid=bid, ask=ask, last=100.0, turnover=turnover)


def _why(listing: Listing, ticker: Ticker | None, also: tuple[Listing, ...] = ()) -> str:
    tickers = [ticker] if ticker else []
    return first([listing, *also], tickers, F)[0].why


CASES = {
    "quote": (_listing(quote="USDC", symbol="SOLUSDC"), _ticker("SOLUSDC")),
    "not_trading": (_listing(trading=False), _ticker()),
    "stock": (_listing("AAPLX", stock=True), _ticker("AAPLXUSDT")),
    "flagged": (_listing(flagged=True), _ticker()),
    "stablecoin": (_listing("FDUSD"), _ticker("FDUSDUSDT")),
    "wrapped": (_listing("WBTC"), _ticker("WBTCUSDT")),
    "turnover_low": (_listing(), _ticker(turnover=299_999)),
    "turnover_high": (_listing(), _ticker(turnover=15_000_000)),
    "spread": (_listing(), _ticker(bid=99.8, ask=100.2)),
}


@pytest.mark.parametrize("reason", sorted(CASES))
def test_each_cheap_filter_names_its_reason(reason):
    """A coin failing one property is refused for that property and no other."""
    listing, ticker = CASES[reason]
    assert _why(listing, ticker) == reason


def test_the_control_coin_passes_every_cheap_filter():
    """The coin the cases are built from: without it, every case could pass by refusing all."""
    assert _why(_listing(), _ticker()) == ""


def test_an_excluded_base_is_refused_and_others_are_not():
    named = Filters(exclude=frozenset({"SNDKB"}))
    assert first([_listing("SNDKB")], [_ticker("SNDKBUSDT")], named)[0].why == "excluded"
    assert first([_listing()], [_ticker()], named)[0].why == ""


def test_the_volume_range_admits_both_ends_it_names():
    """$300k is in and $15M is out: the range is [min, max)."""
    assert _why(_listing(), _ticker(turnover=300_000)) == ""
    assert _why(_listing(), _ticker(turnover=14_999_999)) == ""


def test_a_leveraged_token_is_refused_only_when_its_stem_is_listed():
    """`BTCUP` is BTC with leverage; `JUP` ends in UP and is a coin, because `J` is not listed."""
    btc = _listing("BTC")
    assert _why(_listing("BTCUP"), _ticker("BTCUPUSDT"), (btc,)) == "leveraged"
    assert _why(_listing("ETH3L"), _ticker("ETH3LUSDT"), (_listing("ETH"),)) == "leveraged"
    assert _why(_listing("JUP"), _ticker("JUPUSDT"), (btc,)) == ""


def test_btc_above_the_volume_ceiling_is_not_traded():
    """The operator's call: no exception for BTC or ETH. The control is BTC inside the range."""
    assert _why(_listing("BTC"), _ticker("BTCUSDT", turnover=80e6)) == "turnover_high"
    assert _why(_listing("BTC"), _ticker("BTCUSDT", turnover=8e6)) == ""


def _days(n: int, turnover: float = 1e6) -> list[Daily]:
    return [Daily(i * DAY_MS, 100, 110, 90, 100, turnover) for i in range(n)]


def test_history_filters_and_their_control():
    """Too young, and a median outside its band, each fail; 30 ordinary days pass."""
    young, low, high, ok = (Coin("X", "X") for _ in range(4))
    second(young, _days(29), F)
    second(low, _days(30, turnover=299_000), F)
    second(high, _days(30, turnover=4e6), Filters(max_median=3e6))
    second(ok, _days(30), Filters(max_median=3e6))
    assert (young.why, low.why, high.why, ok.why) == ("young", "median_low", "median_high", "")


def test_the_median_ceiling_is_off_by_default():
    coin = Coin("X", "X")
    second(coin, _days(30, turnover=50e6), F)
    assert coin.why == ""


def test_survivors_rank_by_turnover_and_failures_get_no_rank():
    coins = [
        Coin("A", "A", turnover=1e6),
        Coin("B", "B", turnover=9e6),
        Coin("C", "C", turnover=5e6),
    ]
    coins.append(Coin("D", "D", turnover=12e6, why="spread"))
    ranked = rank(coins)
    assert [c.symbol for c in ranked] == ["B", "C", "A"]
    assert [c.rank for c in ranked] == [1, 2, 3]
    assert coins[3].rank == 0


def _ranks(*symbols: str) -> dict[str, int]:
    return {s: i for i, s in enumerate(symbols, start=1)}


HOUR = 3600.0


def test_a_rank_wobble_inside_the_exit_rank_keeps_the_seat():
    """Top 2, exit rank 3: a member drifting to rank 3 for many scans is never churned."""
    m = Membership(top_n=2, misses=1, dwell_s=0)
    m.step(_ranks("A", "B", "C"), {"A", "B", "C"}, 0)
    for t in range(1, 10):
        joined, left = m.step(_ranks("A", "C", "B"), {"A", "B", "C"}, t * HOUR)
        assert (joined, left) == ([], [])
    assert set(m.seats) == {"A", "B"}


def test_a_real_drop_leaves_after_its_misses_and_dwell_and_a_newcomer_takes_the_seat():
    m = Membership(top_n=2, misses=3, dwell_s=24 * HOUR)
    m.step(_ranks("A", "B"), {"A", "B", "C"}, 0)
    fallen = _ranks("A", "C", "X", "Y", "B")
    for t in (25, 26):
        assert m.step(fallen, {"A", "B", "C"}, t * HOUR) == ([], [])
    assert m.step(fallen, {"A", "B", "C"}, 27 * HOUR) == (["C"], ["B"])


def test_a_drop_inside_the_dwell_keeps_the_seat():
    """The control on the dwell: the same three misses inside 24 hours do not evict."""
    m = Membership(top_n=2, misses=3, dwell_s=24 * HOUR)
    m.step(_ranks("A", "B"), {"A", "B"}, 0)
    fallen = _ranks("A", "C", "X", "Y", "B")
    for t in (1, 2, 3, 4):
        assert m.step(fallen, {"A", "B", "C"}, t * HOUR)[1] == []


def test_a_delisted_member_leaves_at_once():
    m = Membership(top_n=2, misses=3, dwell_s=24 * HOUR)
    m.step(_ranks("A", "B"), {"A", "B"}, 0)
    assert m.step(_ranks("A"), {"A"}, HOUR)[1] == ["B"]


def test_a_newcomer_waits_for_a_free_seat_and_never_joins_below_top_n():
    m = Membership(top_n=2, misses=3, dwell_s=0)
    m.step(_ranks("A", "B"), {"A", "B"}, 0)
    assert m.step(_ranks("C", "A", "B"), {"A", "B", "C"}, HOUR)[0] == []
    m2 = Membership(top_n=2)
    m2.step({"A": 1, "Z": 3}, {"A", "Z"}, 0)
    assert set(m2.seats) == {"A"}


def test_top_n_zero_seats_every_passing_coin_and_keeps_it_while_it_passes():
    """0 is all coins past the filters: three join at once and a rank wobble keeps them. With
    `top_n=2` - the control - the third waits. A coin failing the filters still leaves."""
    m = Membership(top_n=0, misses=1, dwell_s=0)
    assert m.step(_ranks("A", "B", "C"), {"A", "B", "C"}, 0) == (["A", "B", "C"], [])
    assert m.step(_ranks("C", "B", "A"), {"A", "B", "C"}, HOUR) == ([], [])
    assert m.step(_ranks("A", "B"), {"A", "B", "C"}, 2 * HOUR) == ([], ["C"])
    capped = Membership(top_n=2, misses=1, dwell_s=0)
    assert capped.step(_ranks("A", "B", "C"), {"A", "B", "C"}, 0) == (["A", "B"], [])


def test_seats_survive_a_dump_and_load():
    m = Membership(top_n=2)
    m.step(_ranks("A"), {"A"}, 5.0)
    again = Membership(top_n=2)
    again.load(json.loads(json.dumps(m.dump())))
    assert again.seats["A"].since == 5.0


def _replies(*answers):
    """An httpx transport that answers in turn: an int is a status, a dict a JSON body."""
    queue = list(answers)

    def handle(request: httpx.Request) -> httpx.Response:
        answer = queue.pop(0)
        if isinstance(answer, int):
            return httpx.Response(answer, headers={"Retry-After": "7"} if answer == 429 else {})
        return httpx.Response(200, json=answer)

    return httpx.MockTransport(handle)


def _fetch(transport, waits: list) -> Fetcher:
    async def sleep(s: float) -> None:
        waits.append(s)

    return Fetcher(httpx.AsyncClient(transport=transport), tries=3, backoff=1.0, sleep=sleep)


def test_a_throttled_request_waits_and_retries():
    """429 with Retry-After waits that long; Bybit's 200 with retCode 10006 waits 1s, doubled."""
    waits: list = []
    fetch = _fetch(_replies(429, {"retCode": 10006}, {"retCode": 0, "ok": 1}), waits)
    body = asyncio.run(fetch.get("https://x/y"))
    assert body["ok"] == 1
    assert (fetch.requests, fetch.throttled, waits) == (3, 2, [7.0, 2.0])


def test_throttling_past_the_tries_raises():
    """The control: a venue that never relents is an error, not an endless wait."""
    fetch = _fetch(_replies(429, 429, 429), [])
    with pytest.raises(ThrottledError):
        asyncio.run(fetch.get("https://x/y"))


def test_an_unthrottled_request_is_sent_once():
    waits: list = []
    fetch = _fetch(_replies({"retCode": 0}), waits)
    asyncio.run(fetch.get("https://x/y"))
    assert (fetch.requests, waits) == (1, [])


def _bybit_ticker(symbol: str, bid: str, ask: str, turnover: str) -> dict:
    return {
        "symbol": symbol,
        "bid1Price": bid,
        "ask1Price": ask,
        "lastPrice": bid,
        "turnover24h": turnover,
    }


def _bybit_book(seen: list[str]) -> httpx.MockTransport:
    """A Bybit spot book of three coins: one passes, one is too thin, one is a stablecoin."""
    now = int(time.time() * 1000)
    listings = [
        {"symbol": f"{b}USDT", "baseCoin": b, "quoteCoin": "USDT", "status": "Trading"}
        for b in ("SOL", "THIN", "USDC", "BTC")
    ]
    tickers = [
        _bybit_ticker("SOLUSDT", "99.99", "100.01", "5e6"),
        _bybit_ticker("THINUSDT", "1", "1.0001", "1e4"),
        _bybit_ticker("USDCUSDT", "1", "1.0001", "9e6"),
        _bybit_ticker("BTCUSDT", "1", "1.0001", "9e8"),
    ]
    days = [[str(now - (i + 1) * DAY_MS), "1", "2", "0.5", "1.5", "1", "1e6"] for i in range(31)]

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path + "?" + request.url.params.get("symbol", ""))
        path = request.url.path
        if path.endswith("instruments-info"):
            return httpx.Response(200, json={"retCode": 0, "result": {"list": listings}})
        if path.endswith("tickers"):
            return httpx.Response(200, json={"retCode": 0, "result": {"list": tickers}})
        return httpx.Response(200, json={"retCode": 0, "result": {"list": days}})

    return httpx.MockTransport(handle)


def test_a_sweep_fetches_history_only_for_coins_still_in_range():
    """Two bulk requests, one kline request per survivor, and one for BTC's context."""
    seen: list[str] = []

    async def go():
        async with httpx.AsyncClient(transport=_bybit_book(seen)) as client:
            return await sweep(Bybit("https://bybit.test"), F, Fetcher(client))

    done = asyncio.run(go())
    klines = sorted(s for s in seen if "kline" in s)
    assert klines == ["/v5/market/kline?BTCUSDT", "/v5/market/kline?SOLUSDT"]
    assert done.requests == 4
    assert [c.symbol for c in done.ranked] == ["SOLUSDT"]
    assert {c.symbol: c.why for c in done.coins}["BTCUSDT"] == "turnover_high"
    assert set(done.btc) == {"range_7d", "range_30d", "change_30d"}


def test_btc_context_reads_position_in_range():
    """Last close at the top of the 7-day range reads 1.0, three quarters up the 30-day 0.75."""
    days = [Daily(i, 100, 200, 0, 100, 1) for i in range(23)]
    days += [Daily(23 + i, 100, 150, 100, 150, 1) for i in range(7)]
    got = context(days)
    assert got["range_7d"] == 1.0
    assert got["range_30d"] == 0.75
    assert got["change_30d"] == 0.5


def _scanner(tmp_path, seen: list):
    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.common.component import MessageBus, TestClock
    from nautilus_trader.model.identifiers import TraderId
    from nautilus_trader.portfolio.portfolio import Portfolio

    from till_infinity.risk.universe.scanner import ScanConfig, UniverseScanner
    from till_infinity.utils import topics

    clock = TestClock()
    bus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
    cache = Cache(database=None)
    bus.subscribe(topic=topics.UNIVERSE, handler=seen.append)
    path = str(tmp_path / "universe-{venue}.json")
    scanner = UniverseScanner(ScanConfig(venue="BYBIT", kind="bybit", top_n=1, snapshot=path))
    scanner.register_base(Portfolio(msgbus=bus, cache=cache, clock=clock), bus, cache, clock)
    return scanner


def _done(*turnovers: float):
    from till_infinity.risk.universe.sweep import Sweep

    coins = [Coin(f"C{i}USDT", f"C{i}", turnover=t) for i, t in enumerate(turnovers)]
    return Sweep(at=1000.0, took_s=1.0, requests=3, throttled=0, coins=coins, ranked=rank(coins))


def test_a_scan_is_published_with_the_desk_symbols_and_written_for_the_api(tmp_path, monkeypatch):
    """The controller reads `instruments` (Nautilus's `-SPOT` names); the API reads the file."""
    from till_infinity.node.api import universe as api

    seen: list = []
    _scanner(tmp_path, seen).publish_scan(_done(2e6, 5e6))
    assert seen[0]["instruments"] == ["C1USDT-SPOT"]
    assert [c["active"] for c in seen[0]["coins"]] == [True, False]
    monkeypatch.setenv("TILL_UNIVERSE_SNAPSHOT", str(tmp_path / "universe-{venue}.json"))
    (got,) = api.scans(now=1000.0 + 4 * 3600)
    assert got["active"] == ["C1USDT"]
    assert got["stale"]


def test_seats_are_restored_from_the_last_snapshot_after_a_restart(tmp_path):
    """Without this a restart resets every dwell clock and a member at rank 2 of a top 1 is lost."""
    _scanner(tmp_path, []).publish_scan(_done(2e6, 5e6))
    again = _scanner(tmp_path, [])
    again._restore()
    out = again.publish_scan(_done(6e6, 5e6))
    assert out["active"] == ["C1USDT"]


MM = Filters(min_spread_bps=10.0, max_tick_bps=5.0, min_top_quote=100.0)
#: 12 bps wide, a 1 bps tick, 500 USDT a side: a coin a market maker can quote.
MM_OK = (_listing(tick=0.01), Ticker("SOLUSDT", 99.94, 100.06, 100.0, 5e6, 5.0, 5.0))


@pytest.mark.parametrize(
    ("reason", "listing", "ticker"),
    [
        ("spread_narrow", MM_OK[0], Ticker("SOLUSDT", 99.99, 100.01, 100.0, 5e6, 5.0, 5.0)),
        ("tick_coarse", _listing(tick=0.1), MM_OK[1]),
        ("top_thin", MM_OK[0], Ticker("SOLUSDT", 99.94, 100.06, 100.0, 5e6, 5.0, 0.5)),
    ],
)
def test_each_market_maker_filter_names_its_reason(reason, listing, ticker):
    """A 2 bps book leaves a fee-floor quote outside the touch; a 10 bps tick leaves one price
    in the spread; 50 USDT on the ask is thinner than 100. `MM_OK` passes all three."""
    assert first([listing], [ticker], MM)[0].why == reason
    assert first([MM_OK[0]], [MM_OK[1]], MM)[0].why == ""


def test_the_market_maker_filters_are_off_for_the_main_scan():
    """The same narrow, coarse, thin coin passes `Filters()`: the main scan is unchanged."""
    thin = Ticker("SOLUSDT", 99.99, 100.01, 100.0, 5e6, 0.0, 0.0)
    assert first([_listing(tick=0.1)], [thin], F)[0].why == ""


def _mm_scanner(tmp_path, seen: list, held=()):
    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.common.component import MessageBus, TestClock
    from nautilus_trader.model.identifiers import TraderId
    from nautilus_trader.portfolio.portfolio import Portfolio

    from till_infinity.risk.universe.scanner import ScanConfig, UniverseScanner
    from till_infinity.utils import topics

    clock = TestClock()
    bus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
    cache = Cache(database=None)
    bus.subscribe(topic=topics.UNIVERSE, handler=seen.append)
    path = str(tmp_path / "universe-{venue}.json")
    config = ScanConfig(
        venue="BYBIT", kind="bybit", set="mm", top_n=1, snapshot=path, held=tuple(held),
        component_id="UniverseScanner-BYBIT-MM",
    )  # fmt: skip
    scanner = UniverseScanner(config)
    scanner.register_base(Portfolio(msgbus=bus, cache=cache, clock=clock), bus, cache, clock)
    return scanner


@pytest.mark.parametrize(
    ("main", "held", "seated"),
    [
        (["C1USDT-SPOT"], (), ["C0USDT-SPOT"]),
        ([], ("C1USDT-SPOT",), ["C0USDT-SPOT"]),
        ([], (), ["C1USDT-SPOT"]),
    ],
    ids=["main_set_holds_it", "a_desk_trades_it", "control"],
)
def test_the_market_makers_never_seat_a_coin_another_desk_has(tmp_path, main, held, seated):
    """One bet per coin: C1 out-trades C0, but if the main scan holds it, or a deployed desk
    trades it, the market makers seat C0. With neither - the control - C1 wins."""
    seen: list = []
    scanner = _mm_scanner(tmp_path, seen, held)
    scanner._main({"venue": "BYBIT", "set": "", "instruments": main})
    out = scanner.publish_scan(_done(2e6, 5e6))
    assert out["instruments"] == seated
    assert out["set"] == "mm"


def test_a_main_set_that_claims_no_coin_leaves_the_market_makers_their_pick(tmp_path):
    """Screened, a main-set seat is no desk, so it bars nothing: C1 out-trades C0 and the
    market makers seat it. The same set claiming its seats - the control - bars C1."""
    scanner = _mm_scanner(tmp_path, [])
    scanner._main({"venue": "BYBIT", "set": "", "claims": False, "instruments": ["C1USDT-SPOT"]})
    assert scanner.publish_scan(_done(2e6, 5e6))["instruments"] == ["C1USDT-SPOT"]
    control = _mm_scanner(tmp_path, [])
    control._main({"venue": "BYBIT", "set": "", "claims": True, "instruments": ["C1USDT-SPOT"]})
    assert control.publish_scan(_done(2e6, 5e6))["instruments"] == ["C0USDT-SPOT"]


def _linear_book(seen: list[dict]) -> httpx.MockTransport:
    """A Bybit linear listing: a perpetual and a dated future on the same coin."""
    now = int(time.time() * 1000)
    listings = [
        {"symbol": "SOLUSDT", "baseCoin": "SOL", "quoteCoin": "USDT", "status": "Trading"}
        | {"contractType": "LinearPerpetual"},
        {"symbol": "SOLUSDT-27MAR26", "baseCoin": "SOL", "quoteCoin": "USDT"}
        | {"status": "Trading", "contractType": "LinearFutures"},
    ]
    tickers = [
        _bybit_ticker("SOLUSDT", "99.99", "100.01", "5e6"),
        _bybit_ticker("SOLUSDT-27MAR26", "99.99", "100.01", "5e6"),
    ]
    days = [[str(now - (i + 1) * DAY_MS), "1", "2", "0.5", "1.5", "1", "1e6"] for i in range(31)]

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params) | {"path": request.url.path})
        path = request.url.path
        if path.endswith("instruments-info"):
            return httpx.Response(200, json={"retCode": 0, "result": {"list": listings}})
        if path.endswith("tickers"):
            return httpx.Response(200, json={"retCode": 0, "result": {"list": tickers}})
        return httpx.Response(200, json={"retCode": 0, "result": {"list": days}})

    return httpx.MockTransport(handle)


@pytest.mark.parametrize("category", ["linear", "spot"])
def test_a_linear_scan_asks_for_perpetuals_and_names_them_as_a_desk_does(category):
    """On `linear` every request carries that category, the dated future is not trading, and
    the perpetual is named `-LINEAR`, the instrument a perp venue loads. On `spot` - the
    control - the same book is asked for as spot, both pass and the desk name is `-SPOT`."""
    seen: list[dict] = []
    market = Bybit("https://bybit.test", category=category)

    async def go():
        async with httpx.AsyncClient(transport=_linear_book(seen)) as client:
            return await sweep(market, F, Fetcher(client))

    done = asyncio.run(go())
    assert {s["category"] for s in seen} == {category}
    why = {c.symbol: c.why for c in done.coins}
    assert why["SOLUSDT"] == ""
    assert why["SOLUSDT-27MAR26"] == ("not_trading" if category == "linear" else "")
    assert market.instrument("SOLUSDT") == f"SOLUSDT-{category.upper()}"


def _minutes(step_bps: float, n: int = 200) -> list:
    """Closes alternating up and down by `step_bps`, so each 1-minute move is that size."""
    out, price = [], 100.0
    for i in range(n):
        price *= 1 + (step_bps if i % 2 else -step_bps) / 1e4
        out.append((i * 60, price, price, price, price, 1.0))
    return out


@pytest.mark.parametrize(("step", "why"), [(20.0, "spread_vol"), (10.0, "")], ids=["fast", "calm"])
def test_the_spread_vol_filter_refuses_a_spread_narrow_for_its_minute_moves(step, why):
    """A 12 bps spread on a coin moving 20 bps a minute is 0.6 of its volatility, under a
    0.65 floor, and is refused; the same spread on one moving 10 bps - the control - is 1.2
    and passes."""
    coin = Coin(symbol="SOLUSDT", base="SOL", spread_bps=12.0)
    third(coin, _minutes(step), Filters(min_spread_vol=0.65))
    assert coin.vol_bps == pytest.approx(step, rel=0.01)
    assert coin.why == why
