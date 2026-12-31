"""The market watcher: what it says to the operator, and when it stays quiet.

A watcher that repeats itself every five minutes gets muted, and one that stays quiet
while the desk cannot see the market is the failure it exists to catch.
"""

from _room_kit import BTC

from till_infinity.risk.room import actors
from till_infinity.risk.room.gates import LongBounds, ShortBounds
from till_infinity.risk.room.watch import GRACE_MS, Watch

T0 = 1_800_000_000_000
MIN = 60_000
HOLD = 60 * MIN
LONG = LongBounds(flush_rule=True, btc_filter=True, bounce_size=1.0, mood_min=0.35)
SHORT = ShortBounds(btc_min=-0.20, btc_max=0.0, stale_hours=2.0, margin="isolated")
OK = "ISOLATED_MARGIN"
BTC_ID = BTC.id


def gauges(now: int, mood: float = 0.5, d30: float = 0.05, pump: dict | None = None) -> dict:
    return {
        actors.FLUSH: {"on": False, "at": now},
        actors.BTC: {"d30": d30, "d7": 0.01, "at": now},
        actors.MOOD: {"mood": mood, "at": now},
        actors.PUMP: pump or {"on": False, "at": now},
        actors.PERPS: {"symbols": [], "at": now},
    }


def settled(short: ShortBounds | None = None) -> Watch:
    """A watcher past its start that has already said an open long market."""
    w = Watch("Binance", "BTCUSDT.BINANCE", LONG, short, HOLD, T0 - GRACE_MS)
    first = w.step(gauges(T0), T0, OK)
    assert [a["title"] for a in first][:1] == ["🟢 Binance longs open"]
    return w


def titles(alerts: list[dict]) -> list[str]:
    """The DM's messages; a channel card carries a `signal` block and is read by `cards`."""
    return [a["title"] for a in alerts if "signal" not in a]


def test_a_change_is_announced_after_it_holds_an_hour():
    """First seen at 5 minutes, so said at 65 and not before."""
    w = settled()
    for m in (5, 30, 60, 65):
        said = w.step(gauges(T0 + m * MIN, mood=0.30), T0 + m * MIN, OK)
        if m < 65:
            assert said == []
    assert titles(said) == ["⛔ Binance longs closed: mood 30% (needs 35%)"]
    assert "mood 30%" in said[0]["body"]


def test_a_change_that_flips_back_inside_the_hour_says_nothing():
    """The control for the hold: the same drop, undone at 40 minutes, is never said."""
    w = settled()
    assert w.step(gauges(T0 + 5 * MIN, mood=0.30), T0 + 5 * MIN, OK) == []
    assert w.step(gauges(T0 + 40 * MIN), T0 + 40 * MIN, OK) == []
    assert w.step(gauges(T0 + 70 * MIN, mood=0.30), T0 + 70 * MIN, OK) == []
    assert w.pending["long"][1] == T0 + 70 * MIN


def test_a_missing_reading_is_announced_once_it_holds_and_only_once():
    w = settled()
    gone = gauges(T0)
    gone[actors.BTC] = None
    said = [w.step(gone, T0 + m * MIN, OK) for m in (5, 20, 25)]
    assert said[0] == []
    assert titles(said[1]) == ["⚠️ Binance market reading missing: BTC, longs wait"]
    assert said[2] == []
    back = w.step(gauges(T0 + 30 * MIN), T0 + 30 * MIN, OK)
    assert titles(back) == ["🟢 Binance longs open"]


def test_no_fault_is_said_while_the_gauges_make_their_first_read():
    w = Watch("Binance", "BTCUSDT.BINANCE", LONG, None, HOLD, T0)
    assert w.step({}, T0 + MIN, OK) == []
    assert w.step({}, T0 + GRACE_MS, OK) == []
    assert titles(w.step({}, T0 + GRACE_MS + 15 * MIN, OK)) == [
        "⚠️ Binance market reading missing: flush, longs wait"
    ]


PUMP = {"on": True, "last": "2026-12-30", "until": "2027-01-06", "share": 0.18, "at": T0}


def test_a_pump_day_is_one_message_and_not_a_second_one_an_hour_later():
    """The day alert already says the shorts rest; the resting state it causes is not said
    again when it has held an hour."""
    w = settled(SHORT)
    said = [
        [t for t in titles(w.step(gauges(T0 + m * MIN, d30=-0.05, pump=PUMP), T0 + m * MIN, OK))
         if "shorts" in t]
        for m in (5, 10, 70, 80)
    ]  # fmt: skip
    assert said[0] == [
        "🚀 Pump: 18% of small coins rose 10%+ on 2026-12-30, shorts rest until 2027-01-06"
    ]
    assert said[1:] == [[], [], []]


def test_the_control_a_btc_rest_is_still_said_after_its_hour():
    """The same short side resting for a reason no day alert covered is said as before."""
    w = settled(SHORT)
    for m in (5, 65):
        opened = w.step(gauges(T0 + m * MIN, d30=-0.05), T0 + m * MIN, OK)
    assert "🟢 Binance shorts open" in titles(opened)
    for m in (70, 130):
        late = w.step(gauges(T0 + m * MIN), T0 + m * MIN, OK)
    assert any(t.startswith("⏸ Binance shorts resting: BTC 30d") for t in titles(late))


def test_both_rooms_send_the_same_pump_so_the_repeat_check_keeps_one():
    """Flush and pump are read on Binance for both rooms; the alert names neither venue nor
    instrument, so Bybit's is the repeat of Binance's."""
    sent = []
    for venue in ("Binance", "Bybit"):
        w = Watch(venue, f"BTCUSDT.{venue.upper()}", LONG, SHORT, HOLD, T0 - GRACE_MS)
        w.step(gauges(T0), T0, OK)
        sent += [a for a in w.step(gauges(T0 + 5 * MIN, pump=PUMP), T0 + 5 * MIN, OK)
                 if "Pump" in a["title"]]  # fmt: skip
    assert len(sent) == 2
    assert sent[0] == sent[1]


def test_shorts_off_sends_no_short_alerts():
    w = settled(None)
    said = w.step(gauges(T0 + 5 * MIN), T0 + 5 * MIN, "unread")
    assert said == []
    assert "short" not in w.said


def test_a_restart_with_the_same_state_is_silent():
    w = settled(SHORT)
    w.step(gauges(T0 + 5 * MIN), T0 + 5 * MIN, OK)
    back = Watch("Binance", "BTCUSDT.BINANCE", LONG, SHORT, HOLD, T0 + 6 * MIN - GRACE_MS)
    back.restore(w.state())
    assert back.step(gauges(T0 + 6 * MIN), T0 + 6 * MIN, OK) == []


def test_alerts_go_to_the_dm_and_each_is_its_own_finding():
    """`trade` is the DM's shape; a `ref` per alert keeps the repeat check from eating
    the second state change inside its window."""
    w = Watch("Binance", "BTCUSDT.BINANCE", LONG, SHORT, HOLD, T0 - GRACE_MS)
    said = [a for a in w.step(gauges(T0), T0, "unread") if "signal" not in a] + [
        a for a in w.step(gauges(T0 + 15 * MIN), T0 + 15 * MIN, "unread") if "signal" not in a
    ]
    assert len(said) == 2
    assert {a["fields"]["shape"] for a in said} == {"trade"}
    assert len({a["fields"]["ref"] for a in said}) == 2


def test_each_room_hosts_a_watcher_that_hears_only_its_own_gauges(monkeypatch):
    """Two rooms on one bus: Binance's mood falling closes Binance's longs and says so,
    and Bybit's watcher, which heard none of it, says nothing about Binance."""
    from test_room_restart import CLOSE
    from test_room_two_venues import BYBIT_BTC, Node, binance, bybit, publish, screen

    from till_infinity.utils import topics

    node = Node(monkeypatch)
    spot = node.start(BTC_ID, "ROM_1h_BINANCE", binance())
    other = node.start(BYBIT_BTC, "ROM_1h_BYBIT", bybit())
    sent: list[dict] = []
    node.msgbus.subscribe(topic=topics.ALERTS, handler=sent.append)
    at = CLOSE + GRACE_MS + MIN
    screen(spot, [], at)
    screen(other, [], at)
    for room in (spot, other):
        assert room.market_watch is not None
        room.market_watch.clock.set_time(at * 1_000_000)
        room.market_watch.check()
    assert {a["title"] for a in sent} >= {"🟢 Binance longs open", "🟢 Bybit longs open"}
    sent.clear()
    mood = {g.topic: g for g in spot._hosted}[actors.MOOD]
    for m in (5, 70):
        now = at + m * MIN
        screen(spot, [], now)
        screen(other, [], now)
        publish(mood, {"mood": 0.2}, now)
        for room in (spot, other):
            room.market_watch.clock.set_time(now * 1_000_000)
            room.market_watch.check()
    longs = [a["title"] for a in sent if "longs" in a["title"] and "signal" not in a]
    assert longs == ["⛔ Binance longs closed: mood 20% (needs 35%)"]


def test_a_day_with_no_trades_still_sends_the_report_with_the_market(monkeypatch):
    """A quiet day used to send nothing, which read the same as a dead desk."""
    from test_room_restart import CLOSE
    from test_room_two_venues import Node, binance, screen

    from till_infinity.strategies import _signal as sig

    node = Node(monkeypatch)
    spot = node.start(BTC_ID, "ROM_1h_BINANCE", binance())
    screen(spot, [], CLOSE + MIN)
    node.clock.set_time((CLOSE + 2 * MIN) * 1_000_000)
    sent: list[dict] = []
    monkeypatch.setattr(sig, "publish", lambda _s, p: sent.append(p))
    spot._daily(None)
    (report,) = sent
    assert report["body"].splitlines()[0].startswith("Market: BTC +1.0% 7d · +5.0% 30d · mood 50%")


def test_one_missed_read_says_nothing_and_a_lasting_one_is_said_at_15_minutes():
    """BTC is read every 30 minutes and trusted for 60, so one failed read leaves a gap of
    a few minutes; saying it, then the recovery, would be two alerts about nothing."""
    w = settled()
    gone = gauges(T0)
    gone[actors.BTC] = None
    assert w.step(gone, T0 + 5 * MIN, OK) == []
    assert w.step(gauges(T0 + 10 * MIN), T0 + 10 * MIN, OK) == []
    for m in (15, 25):
        assert w.step(gone, T0 + m * MIN, OK) == []
    assert titles(w.step(gone, T0 + 30 * MIN, OK)) == [
        "⚠️ Binance market reading missing: BTC, longs wait"
    ]


def test_a_mood_not_yet_read_is_a_missing_reading_not_a_closed_market():
    w = Watch("Binance", "BTCUSDT.BINANCE", LONG, None, HOLD, T0 - GRACE_MS)
    unread = gauges(T0)
    unread[actors.MOOD] = None
    assert w.step(unread, T0, OK) == []
    assert titles(w.step(unread, T0 + 15 * MIN, OK)) == [
        "⚠️ Binance market reading missing: mood, longs wait"
    ]


def test_a_rejects_trip_says_the_count_and_never_the_exchanges_text():
    """The exchange's reply can carry account detail; it stays in the log. The control:
    every other trip's reading is room's own arithmetic and goes through as it is."""
    from till_infinity.risk.room.watch import trip_reading

    raw = "3 rejects, last: rejected: insufficient balance 1234.5 USDT on acct 99"
    assert trip_reading("rejects", raw, 3) == "3 rejects in a row"
    assert trip_reading("squeeze", "open shorts at -4.10R together", 0) == (
        "open shorts at -4.10R together"
    )


def cards(alerts: list[dict]) -> list[dict]:
    """The channel cards among a step's alerts: the ones carrying a `signal` block."""
    return [a for a in alerts if "signal" in a]


def test_a_market_change_also_goes_to_the_channel_without_the_rules_thresholds():
    """The operator wants subscribers told why it is quiet; the DM keeps the numbers the
    rule gates on, the channel card says the market's state in words."""
    w = settled()
    for m in (5, 65):
        said = w.step(gauges(T0 + m * MIN, mood=0.30), T0 + m * MIN, OK)
    (card,) = cards(said)
    assert card["fields"]["shape"] == "signal_close"
    assert card["signal"]["head"] == "⛔ Binance longs paused"
    assert card["signal"]["setup"] == "market mood weak"
    shown = repr(card["signal"])
    assert "35%" not in shown
    assert "30%" not in shown
    assert [a["title"] for a in said if "signal" not in a] == [
        "⛔ Binance longs closed: mood 30% (needs 35%)"
    ]


def test_the_control_a_missing_reading_stays_in_the_dm():
    w = settled()
    gone = gauges(T0)
    gone[actors.BTC] = None
    said = [w.step(gone, T0 + m * MIN, OK) for m in (5, 20)]
    assert titles(said[1]) == ["⚠️ Binance market reading missing: BTC, longs wait"]
    assert cards(said[1]) == []


def test_a_pump_card_is_claimed_once_for_both_rooms():
    """Signal cards skip the repeat check, so the first room to post a market-wide card
    claims it in the shared cache and the other posts nothing."""
    from till_infinity.risk.room.watch import claimed

    held: dict[str, bytes] = {}
    cache = type(
        "C", (), {"get": lambda _s, k: held.get(k), "add": lambda _s, k, v: held.update({k: v})}
    )()
    posted = []
    for venue in ("Binance", "Bybit"):
        w = Watch(venue, f"BTCUSDT.{venue.upper()}", LONG, SHORT, HOLD, T0 - GRACE_MS)
        w.step(gauges(T0), T0, OK)
        step = cards(w.step(gauges(T0 + 5 * MIN, pump=PUMP), T0 + 5 * MIN, OK))
        posted += [a["signal"]["head"] for a in step if not claimed(cache, a)]
    assert posted == ["🚀 Market-wide pump on 2026-12-30: shorts rest until 2027-01-06"]
