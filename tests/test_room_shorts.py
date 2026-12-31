"""room's short side: the mirrored signal, its stand-asides, its leverage, its switch and its
alerts. Each gate is shown refusing its case beside a control it lets through."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from _room_kit import quiet_base
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from till_infinity.risk.room import actors
from till_infinity.risk.room.halt import ShortLimits, ShortSwitch
from till_infinity.risk.room.market import Btc, Contract, btc_short, flush
from till_infinity.strategies.room import _signal
from till_infinity.strategies.room._calls import Call
from till_infinity.strategies.room._perps import (
    ShortRules,
    Shorts,
    ShortTrade,
    base_settle,
    instrument_for,
    leverage_for,
    short_zone,
    worst_rise,
)
from till_infinity.strategies.room.room import (
    Bounds,
    Room,
    RoomConfig,
    Taste,
    a2_fails,
    a2_floor,
    mirror,
    shapes,
    short_misses,
    short_shapes,
    zone,
)
from till_infinity.venues.bybit.execution import SpotClosingBybitExecutionClient, tagged_leverage

DAY_MS = 86_400_000
NOW = 1_767_225_600_000


def _columns(rows):
    return [[r[k] for r in rows] for k in (1, 2, 3, 4)]


# ---- the signal ----


def test_a_breakdown_is_a_short_and_a_breakout_is_not():
    """A quiet base broken upward is A and no short; the same chart upside down, a quiet base
    broken downward, is A-short and no A. Without the mirror the short side reads nothing."""
    high, low, close, qv = _columns(quiet_base())
    assert shapes(high, low, close, qv) == ["A"]
    assert short_shapes(high, low, close, qv) == []
    down_high, down_low, down_close = (
        [1 / x for x in low],
        [1 / x for x in high],
        [1 / x for x in close],
    )
    assert short_shapes(down_high, down_low, down_close, qv) == ["A-short"]
    assert shapes(down_high, down_low, down_close, qv) == []


def test_the_mirror_is_its_own_inverse_and_swaps_high_and_low():
    """`room-futures.md` measured `shapes(1/low, 1/high, 1/close, qv)`; a mirror that kept high
    as high would put every bar's high under its low."""
    high, low, close = [2.0, 4.0], [1.0, 2.0], [1.5, 3.0]
    up_high, up_low, up_close = mirror(high, low, close)
    assert all(h >= lo for h, lo in zip(up_high, up_low, strict=True))
    assert up_high == [1.0, 0.5]
    back = mirror(up_high, up_low, up_close)
    assert back == ([2.0, 4.0], [1.0, 2.0], [1.5, 3.0])


def test_the_short_zone_is_the_long_zone_on_the_mirrored_price():
    """The long zone is `price / 1.036 .. price`; mirrored it is `price .. price x 1.036`."""
    lo, hi = short_zone(0.5)
    mlo, mhi = zone(1 / 0.5)
    assert lo == pytest.approx(1 / mhi, rel=1e-4)
    assert hi == pytest.approx(1 / mlo, rel=1e-4)


def test_a2_fail_is_a_close_under_the_floor_inside_72_hours():
    """Armed at hour 100 on a floor of 1.0: the first close under 0.97 within 72 hours fires;
    a close already under it the hour before, one at hour 173, and one at 0.975 do not."""
    armed = [(100, 1.0)]
    assert a2_fails(armed, 130, 0.99, 0.96)
    assert not a2_fails(armed, 130, 0.965, 0.96)
    assert not a2_fails(armed, 173, 0.99, 0.96)
    assert not a2_fails(armed, 130, 0.99, 0.975)
    assert not a2_fails(armed, 100, 0.99, 0.96)


def test_the_a2_floor_is_the_one_shapes_reads():
    """The low of the hours 527..48 back: a lower low 47 hours back is not the floor."""
    low = [2.0] * 800
    low[-300] = 1.0
    low[-48] = 0.5
    assert a2_floor(low) == 1.0


# ---- the stand-asides ----


@pytest.mark.parametrize(
    ("d30", "sells"),
    [(-0.10, True), (-0.199, True), (-0.20, False), (-0.35, False), (0.0, False), (0.12, False)],
)
def test_the_btc_window_rests_shorts_in_a_crash_and_in_a_rise(d30, sells):
    """Inside -20%..0 the short sells; a crash past -20% (-0.37R on 22 trades) and a rising
    BTC (-0.15 to -0.21R above +10%) rest it. The bounds are open."""
    assert btc_short(Btc(d30, 0.0), -0.20, 0.0) is sells


def _taste() -> Taste:
    return Taste(volx=1.0, size=1e6, bigpump=0.5)


def test_funding_against_the_short_rests_it_and_funding_for_it_does_not():
    """A short pays negative funding: past 0.1% per 8 hours it rests; the control receives it."""
    pays = short_misses(0.5, _taste(), -0.002, Bounds(), 0.65, 0.001)
    receives = short_misses(0.5, _taste(), 0.002, Bounds(), 0.65, 0.001)
    assert pays == ["funding"]
    assert receives == []


def test_mood_is_mirrored_for_shorts():
    """The long side wants mood at least 0.35; the short side at most 0.65."""
    assert short_misses(0.80, _taste(), 0.0, Bounds(), 0.65, 0.001) == ["mood"]
    assert short_misses(None, _taste(), 0.0, Bounds(), 0.65, 0.001) == ["mood"]
    assert short_misses(0.20, _taste(), 0.0, Bounds(), 0.65, 0.001) == []


def test_a_pump_day_sets_the_stay_away_and_a_flush_day_does_not():
    """Sixty coins whose highs rose 12% over yesterday's close is a pump; the same coins
    falling 12% is a flush and, read for a pump, the control that leaves shorts on."""
    today = NOW // DAY_MS * DAY_MS
    up = [[[today - 2 * DAY_MS, 1, 1, 1, 1.0], [today - DAY_MS, 1, 1.12, 1, 1.05]]] * 60
    down = [[[today - 2 * DAY_MS, 1, 1, 1, 1.0], [today - DAY_MS, 1, 1, 0.88, 0.9]]] * 60
    assert flush(up, NOW, 7, rise=True).on
    assert not flush(down, NOW, 7, rise=True).on
    assert flush(down, NOW, 7).on


def _room(**gauges) -> Room:
    room = Room(RoomConfig(instrument_id=InstrumentId.from_str("BTCUSDT-SPOT.BYBIT")))
    room.gauges = {k: {**v, "at": NOW} for k, v in gauges.items()}
    room._margin_held = lambda: "ISOLATED_MARGIN"
    return room


def _healthy(**over) -> dict:
    out = {
        actors.BTC: {"d30": -0.08, "d7": -0.02},
        actors.MOOD: {"mood": 0.4},
        actors.PERPS: {"contracts": []},
        actors.PUMP: {"on": False},
    }
    out.update(over)
    return out


def test_the_short_side_rests_on_each_market_state_and_sells_in_a_healthy_one(monkeypatch):
    """Missing gauges are `stale`, BTC up is `btc`, a pump is `pump`, each with the reading
    that bound; all four fresh and inside their windows - the control - rest on nothing."""
    monkeypatch.delenv("TRADING_ROOM_SHORTS", raising=False)
    assert _room().short_rest(NOW)[0] == "stale"
    stale = _healthy()
    stale.pop(actors.PUMP)
    assert _room(**stale).short_rest(NOW) == ("stale", actors.PUMP)
    rest, reading = _room(**_healthy(**{actors.BTC: {"d30": 0.04, "d7": 0.0}})).short_rest(NOW)
    assert rest == "btc"
    assert "+4.0%" in reading
    assert _room(**_healthy(**{actors.PUMP: {"on": True}})).short_rest(NOW)[0] == "pump"
    assert _room(**_healthy()).short_rest(NOW) == ("", "")


@pytest.mark.parametrize("held", ["REGULAR_MARGIN", "unread"])
def test_the_short_side_rests_until_the_account_reads_isolated(held, monkeypatch):
    """A cross-margin account, or one the venue client has not read, rests every short hour;
    the healthy test above, read as isolated, is the control."""
    monkeypatch.delenv("TRADING_ROOM_SHORTS", raising=False)
    room = _room(**_healthy())
    room._margin_held = lambda: held
    assert room.short_rest(NOW) == ("margin", f"account margin mode {held}, not ISOLATED_MARGIN")


def test_an_old_gauge_is_stale_not_the_last_good_one(monkeypatch):
    """A BTC read three hours old is no reading at a two-hour limit."""
    monkeypatch.delenv("TRADING_ROOM_SHORTS", raising=False)
    room = _room(**_healthy())
    room.gauges[actors.BTC]["at"] = NOW - 3 * 3_600_000
    assert room.short_rest(NOW) == ("stale", actors.BTC)


# ---- on, and the single switch that turns it off ----


@pytest.mark.parametrize(
    ("env", "rules"),
    [
        ({}, ("A2-fail",)),
        ({"TRADING_ROOM_SHORT_A": "1"}, ("A2-fail", "A-short")),
        ({"TRADING_ROOM_SHORT_A2FAIL": "0"}, ()),
        ({"TRADING_ROOM_SHORTS": "0", "TRADING_ROOM_SHORT_A": "1"}, ()),
    ],
    ids=["default", "a-on", "a2fail-off", "all-off"],
)
def test_a2_fail_sells_by_default_and_a_short_only_when_turned_on(env, rules, monkeypatch):
    """Unset, A2-fail is armed and A-short is not; `TRADING_ROOM_SHORTS=0` turns every
    variant off whatever its own flag says."""
    for key in ("TRADING_ROOM_SHORTS", "TRADING_ROOM_SHORT_A", "TRADING_ROOM_SHORT_A2FAIL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    room = _room()
    assert room.short_rules == rules
    assert room.shorts_on is bool(rules)


def test_a_leverage_ceiling_under_one_is_refused_at_start(monkeypatch):
    monkeypatch.setenv("TRADING_ROOM_PERP_MAX_LEVERAGE", "0")
    with pytest.raises(ValueError, match="at least 1"):
        _room()
    monkeypatch.setenv("TRADING_ROOM_PERP_MAX_LEVERAGE", "2")
    assert _room().max_leverage == 2


# ---- the contract and the leverage ----


def _contract(symbol: str, settle: str, volume: float) -> Contract:
    return Contract(symbol, "ZKP", settle, True, volume, 0.0, 25.0)


def test_one_bet_per_coin_takes_the_more_liquid_contract():
    """USDT and USDC perps of one coin are one bet; the deeper one is traded, whichever."""
    usdt, usdc = _contract("ZKPUSDT", "USDT", 2e6), _contract("ZKPPERP", "USDC", 5e6)
    assert instrument_for(-1, "ZKP", [usdt, usdc]) is usdc
    assert instrument_for(-1, "ZKP", [usdt]) is usdt
    assert instrument_for(1, "ZKP", [usdt, usdc]) is None


def _lev(stop: float, worst: float, venue: float = 25.0) -> int:
    return leverage_for(stop, worst, venue, k=3.0, cap=3, maintenance=0.005)


def test_a_quiet_coin_gets_the_ceiling_and_a_wild_one_less():
    """Room's widest stop is about 10.9% from the lower leg: liquidation 3 stops away allows
    3x on a quiet coin (the control). A coin that rose 45% in one hour gets 2x, one that rose
    90% gets 1x, since liquidation must clear the worst hour too."""
    assert _lev(0.109, 0.02) == 3
    assert _lev(0.109, 0.45) == 2
    assert _lev(0.109, 0.90) == 1


def test_leverage_stays_inside_its_bounds():
    """Never over the cap, the venue's max or the tier's; never under 1."""
    assert _lev(0.001, 0.0) == 3
    assert _lev(0.001, 0.0, venue=2.0) == 2
    assert leverage_for(0.001, 0.0, 25.0, 1.5, k=3.0, cap=3, maintenance=0.005) == 1
    assert _lev(5.0, 5.0) == 1


def test_the_worst_rise_reads_the_hour_against_a_short():
    high = [1.0, 1.1, 1.5, 1.0]
    close = [1.0, 1.0, 1.0, 1.0]
    assert worst_rise(high, close, 3) == pytest.approx(0.5)
    assert worst_rise(high, close, 1) == pytest.approx(0.0)


# ---- the venue sets each trade's leverage ----


def _client():
    calls: list[tuple[str, int]] = []

    async def set_leverage(symbol: str, leverage: int) -> None:
        calls.append((symbol, leverage))

    client = SimpleNamespace(
        _name=lambda: "BYBIT",
        _leveraged=set(),
        set_leverage=set_leverage,
        _log=SimpleNamespace(warning=lambda msg: None),
    )
    return client, calls


def test_each_entry_sets_its_own_leverage_and_an_untagged_one_the_default(monkeypatch):
    """2x then 3x on one perp sets both; 3x again sets nothing. Untagged, the control, takes
    `TRADING_BYBIT_LEVERAGE` once, as the market makers always have."""
    monkeypatch.delenv("TRADING_BYBIT_LEVERAGE", raising=False)
    client, calls = _client()
    iid = InstrumentId.from_str("ZKPUSDT-LINEAR.BYBIT")
    for wanted in (2, 3, 3):
        assert asyncio.run(SpotClosingBybitExecutionClient._levered(client, iid, wanted))
    assert calls == [("ZKPUSDT-LINEAR", 2), ("ZKPUSDT-LINEAR", 3)]
    other, plain = _client()
    for _ in range(2):
        asyncio.run(SpotClosingBybitExecutionClient._levered(other, iid))
    assert plain == [("ZKPUSDT-LINEAR", 1)]


def test_the_leverage_tag_is_read_off_the_order():
    assert tagged_leverage(SimpleNamespace(tags=["rule=room", "leverage=2"])) == 2
    assert tagged_leverage(SimpleNamespace(tags=["rule=room"])) is None


# ---- the switch ----


def _switch() -> ShortSwitch:
    return ShortSwitch(
        ShortLimits(capital=500, day_loss=0.05, drawdown=0.25, losers=3, squeeze_r=4, rejects=2)
    )


def test_a_day_loss_stops_entries_and_lifts_at_the_day_turn():
    s = _switch()
    assert s.on_mark(0.0, 0.0, NOW) == []
    assert s.on_mark(-30.0, -1.0, NOW + 1000) == ["day_loss"]
    assert s.blocks_entry().startswith("day_loss")
    assert not s.must_flatten
    assert s.on_mark(-30.0, -1.0, NOW + DAY_MS) == []
    assert s.blocks_entry() == ""


def test_a_drawdown_flattens_and_survives_the_day_turn_and_a_restart():
    s = _switch()
    s.on_mark(0.0, 0.0, NOW)
    s.on_close(-130.0)
    assert s.on_mark(0.0, 0.0, NOW + DAY_MS) == ["drawdown"]
    assert s.must_flatten
    again = _switch()
    again.restore(s.state())
    again.on_mark(0.0, 0.0, NOW + 2 * DAY_MS)
    assert again.must_flatten
    assert again.resume() == ["drawdown"]
    assert not again.must_flatten


def test_a_squeeze_flattens_and_a_smaller_loss_does_not():
    s = _switch()
    assert s.on_mark(-10.0, -3.9, NOW) == []
    assert s.on_mark(-12.0, -4.0, NOW) == ["squeeze"]
    assert s.must_flatten


def test_losers_and_rejects_stop_entries_until_a_hand_reset():
    s = _switch()
    assert s.on_close(-1.0) == []
    assert s.on_close(5.0) == []
    assert [s.on_close(-1.0) for _ in range(3)][-1] == ["losers"]
    assert s.on_reject("leverage not confirmed by Bybit") == []
    assert s.on_reject("leverage not confirmed by Bybit") == ["rejects"]
    assert set(s.resume()) == {"losers", "rejects"}
    assert s.blocks_entry() == ""


# ---- the alerts ----


def _short(settle: str = "USDT", leverage: int = 2, reason: str = "TARGET -15%") -> ShortTrade:
    return ShortTrade(
        id=1, instrument="ETHUSDT-PERP.BINANCE", source="scanner A2-fail", lo=100.0, hi=103.6,
        stop=110.85, first_stop=110.85, target_pct=0.15, added_ms=0, entry=101.0,
        spent=101.0, risk=10.0, pnl=12.0, size=0.5, leverage=leverage, settle=settle,
        reason=reason,
    )  # fmt: skip


ETH_PERP = TestInstrumentProvider.ethusdt_perp_binance()
ETH_SPOT = TestInstrumentProvider.ethusdt_binance()
REASONS = ("TARGET -15%", "STOP", "TRAILING STOP", "BREAK-EVEN STOP", "closed by book: sigma")


def _texts(payload: dict) -> str:
    sent = payload["signal"]
    return " | ".join([sent["head"], sent["setup"], *(f"{a}={b}" for a, b in sent["rows"])])


@pytest.mark.parametrize("why", REASONS)
def test_a_perp_short_reads_as_a_perp_in_every_alert_kind(why):
    """Entry and every close - target, stop, trail, break-even, the book's - name the perp,
    the side and the leverage, and never `Spot`."""
    trade = _short("USDT", 2, why)
    opened = _signal.short_entry(ETH_PERP, trade, [(100.0, 0.6), (101.8, 0.4)], ShortRules())
    closed = _signal.short_closed(ETH_PERP, trade, "isolated")
    for payload in (opened, closed):
        rows = dict(payload["signal"]["rows"])
        assert rows["Market"] == "Perp USDT"
        assert rows["Side"] == "Short"
        assert rows["Leverage"] == "2x isolated"
        assert "(Binance Perp USDT)" in payload["signal"]["head"]
        assert "Spot" not in _texts(payload)


@pytest.mark.parametrize("kind", ["added", "trailing", "expired", "refused"])
def test_a_perp_short_s_news_names_the_perp_and_mirrors_its_levels(kind):
    """The futures news cards read as the short they are: perp, side, leverage, and a
    target and take-half below the entry, never above it as on a long."""
    trade = _short("USDT", 2, "denied: 8 open on BINANCE, TRADING_MAX_POSITIONS is 8")
    payload = _signal.news(ETH_PERP, trade, kind, ShortRules(), "isolated", side=-1)
    rows = dict(payload["signal"]["rows"])
    assert rows["Side"] == "Short"
    assert rows["Leverage"] == "2x isolated"
    assert "Spot" not in _texts(payload)
    if kind in ("added", "trailing"):
        assert rows["Sold"] == "101.00 average"
        assert rows["Target"] == f"85.85   ({_signal.sig.MINUS}15%)"
    if kind == "refused":
        assert payload["signal"]["setup"].endswith("not taken: the desk's position limit is full")


def test_a_spot_short_cannot_be_rendered():
    """`Spot Short` is a bug: asking for it raises; a perp short and a spot long are labels."""
    with pytest.raises(ValueError, match="cannot be short"):
        _signal.sig.side_label(ETH_SPOT, -1)
    assert _signal.sig.side_label(ETH_PERP, -1) == "Short"
    assert _signal.sig.side_label(ETH_SPOT, 1) == "Long"
    with pytest.raises(ValueError, match="cannot be short"):
        _signal.short_entry(ETH_SPOT, _short(), [(100.0, 1.0)], ShortRules())


@pytest.mark.parametrize(("settle", "lev"), [("USDT", 2), ("USDC", 3)])
def test_a_perp_alert_shows_the_trade_s_leverage_and_setup(settle, lev):
    """Leverage is read from the trade, so a 2x short and a 3x one read differently."""
    trade = _short(settle, lev)
    opened = _signal.short_entry(ETH_PERP, trade, [(100.0, 0.6), (101.8, 0.4)], ShortRules())
    assert dict(opened["signal"]["rows"])["Leverage"] == f"{lev}x isolated"
    assert opened["signal"]["setup"] == "Rule A2-fail · lost the floor A2 bought"


def test_the_market_label_reads_the_settle_coin():
    usdc = SimpleNamespace(
        id=ETH_PERP.id, settlement_currency=SimpleNamespace(code="USDC"), quote_currency=None
    )
    assert _signal.sig.market_label(usdc) == "Perp USDC"
    assert _signal.sig.market_label(ETH_SPOT) == "Spot"


# ---- adopted positions keep their coin ----

CONTRACT_ABC = Contract("ABCUSDT", "ABC", "USDT", True, 2e6, 0.0, 25.0)


def test_a_perp_s_coin_is_read_from_the_instrument_or_else_its_symbol():
    """`ZKPUSDT-LINEAR` is ZKP on USDT and `ZKPPERP-LINEAR` ZKP on USDC; the instrument's own
    currencies win; a symbol neither names reads empty."""
    assert base_settle("ZKPUSDT-LINEAR.BYBIT") == ("ZKP", "USDT")
    assert base_settle("ZKPPERP-LINEAR.BYBIT") == ("ZKP", "USDC")
    assert base_settle("ETHUSDT-PERP.BINANCE", ETH_PERP) == ("ETH", "USDT")
    assert base_settle("ODD-LINEAR.BYBIT") == ("", "")


def _record(base: str) -> bytes:
    row = asdict(_short())
    row.update(instrument="ZKPUSDT-LINEAR.BYBIT", base=base, status="open")
    return json.dumps({"trades": [row], "next_id": 2}).encode()


def _shorts() -> Shorts:
    s = SimpleNamespace(
        cache=SimpleNamespace(
            instrument=lambda _iid: None, order=lambda _oid: None, add=lambda *_: None
        ),
        id="room-1",
        clock=SimpleNamespace(timestamp_ns=lambda: NOW * 1_000_000),
    )  # fmt: skip
    return Shorts(s, ShortRules(), ShortLimits(), "room")


def test_a_short_saved_without_its_coin_gets_it_back_on_restore():
    """A row adopted before the coin was recorded is ZKP again after a restart, so the
    one-bet check sees it; a row that had it - the control - keeps it."""
    shorts = _shorts()
    shorts.restore(_record(""))
    assert shorts.holds("ZKP")
    shorts = _shorts()
    shorts.restore(_record("ZKP"))
    assert shorts.holds("ZKP")


def test_no_short_is_sold_while_a_held_one_s_coin_is_unknown():
    """With a live short whose coin cannot be read, every entry is refused, since its
    other contract could be sold too; with the coin known - the control - the entry goes on
    to its next check."""
    call = Call(
        InstrumentId.from_str("ABCUSDT-LINEAR.BYBIT"), 1.0, 1.036, 0.15, "scanner A2-fail", 0.5
    )
    shorts = _shorts()
    shorts.restore(_record("ZKP"))
    next(iter(shorts.trades.values())).base = ""
    assert "unknown" in shorts.place(call, 1.0, CONTRACT_ABC, 2)
    next(iter(shorts.trades.values())).base = "ZKP"
    assert shorts.place(call, 1.0, CONTRACT_ABC, 2) == "no instrument"


def _filled_after(closing: str, elsewhere: str = "") -> list[str]:
    """What a waiting short does when its leg fills with `closing` set: `cover` or `protect`."""
    shorts = _shorts()
    shorts.restore(_record("ZKP"))
    trade = next(iter(shorts.trades.values()))
    trade.status, trade.closing, trade.legs = "waiting", closing, ["O-1"]
    shorts._owner["O-1"] = trade.instrument
    shorts.halted_elsewhere = lambda: elsewhere
    did: list[str] = []
    shorts.cover_all = lambda _t, why: did.append(f"cover {why}")
    shorts.protect = lambda _t: did.append("protect")
    event = SimpleNamespace(client_order_id="O-1", last_qty=10, last_px=1.0, commission=None)
    shorts.on_filled(event)
    return did


def test_a_leg_filling_after_a_halt_is_covered_at_once():
    """`flatten("halt")` cancels the waiting legs, but one can fill in the race: it is bought
    back, never left without a stop. So is a fill while another book's halt holds. A fill
    with no halt - the control - is protected by a stop and a target."""
    assert _filled_after("halt") == ["cover halt"]
    assert _filled_after("", elsewhere="long book halted") == ["cover halt"]
    assert _filled_after("") == ["protect"]


class _Probe:
    """Counts how often the short side's own body asks whether shorts are on."""

    def __init__(self) -> None:
        self.reads = 0

    def __bool__(self) -> bool:
        self.reads += 1
        return False


def test_a_perp_gauge_reaches_the_short_side_through_its_guarded_handler():
    """`@guarded` wraps a handler as `(self, data)`; a catch-up taking no argument raised a
    TypeError in the wrapper before its body ran, so live shorts never scanned. A gauge
    arriving with the perp sweep up must run the body; with no perp sweep - the control - not."""
    room = _room()
    probe = _Probe()
    room.shorts_on = probe  # type: ignore[assignment]
    room._gauge(actors.BTC)({})
    assert probe.reads == 0
    room.perp_sweep = object()  # type: ignore[assignment]
    room._gauge(actors.BTC)({})
    assert probe.reads == 1


def test_the_short_book_is_sized_from_1000_and_the_long_book_from_its_own():
    """The operator set the short side's budget to 1,000: each short risks
    `risk_fraction` of it, and its day-loss and drawdown limits count from it. The long
    side keeps its own `capital` (the control), so the two budgets never merge."""
    from till_infinity.strategies.room.room import RoomConfig

    cfg = RoomConfig(instrument_id=InstrumentId.from_str("BTCUSDT.BINANCE"))
    assert cfg.short_capital == 1_000.0
    assert ShortLimits().capital == cfg.short_capital
    assert cfg.capital == 2_000.0


def test_a_raised_capital_does_not_blind_the_day_loss_after_a_restart():
    """State saved at 500 and restored into a switch at 1,000 on the same day read the new
    capital as a 500 gain, so no loss that day could trip `day_loss`. A 50 loss, 5% of
    1,000, must still trip; 40 must not (the control)."""
    limits = {"day_loss": 0.05, "drawdown": 0.25, "losers": 3, "squeeze_r": 4, "rejects": 2}
    for saved_with_capital in (True, False):
        old = ShortSwitch(ShortLimits(capital=500, **limits))
        assert old.on_mark(0.0, 0.0, NOW) == []
        raw = json.loads(old.state())
        if not saved_with_capital:
            raw.pop("capital")
        for loss, trips in ((-40.0, []), (-50.0, ["day_loss"])):
            new = ShortSwitch(ShortLimits(capital=1000, **limits))
            new.restore(json.dumps(raw).encode())
            new.on_mark(0.0, 0.0, NOW + 500)
            assert new.on_mark(loss, -1.0, NOW + 1000) == trips, (saved_with_capital, loss)
            assert not new.tripped.get("drawdown")
