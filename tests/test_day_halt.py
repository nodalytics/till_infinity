"""The daily loss limit, which was configured and enforced by nothing.

Production carried `TRADING_DAILY_LOSS_FRACTION=0.25` while all three halves of
the mechanism sat unwired: `Guard.record` had no caller so the day's loss never
accumulated, `Guard.allows` - the only reader of `halted` - had no caller, and
`state`/`restore` were never persisted. These tests hold each half to its job.
"""

from __future__ import annotations

import json
import time

import pytest

from till_infinity.node import desks
from till_infinity.risk.day import STATE_KEY, DayConfig, DayGuard


class FakeRisk:
    """Enough of `RiskEngine` to record what the day asked of it.

    It carries `trading_state` because the real one does, and because an
    unarmed node sits in `HALTED` - which this must never lift.
    """

    def __init__(self, state=None) -> None:
        from nautilus_trader.model.enums import TradingState

        self.states: list[str] = []
        self.trading_state = state if state is not None else TradingState.ACTIVE

    def set_trading_state(self, state) -> None:
        self.states.append(str(getattr(state, "name", state)))
        self.trading_state = state


class FakeStore:
    """The general-object slot of `SqlCacheStore`, in memory."""

    def __init__(self) -> None:
        self.rows: dict[str, bytes] = {}

    def add(self, key: str, value: bytes, kind: str = "", ts: int = 0) -> None:
        self.rows[key] = value

    def load(self, key: str) -> bytes | None:
        return self.rows.get(key)


def _envelope(fraction: float):
    # `replace`, because `Envelope` is a slots dataclass and has no `__dict__` -
    # which is the same property `utils/state.py` exists to warn about.
    from dataclasses import replace

    from till_infinity.node.config import Settings

    return replace(Settings.from_env().envelope(), daily_loss_fraction=fraction)


def _guard(fraction: float = 0.03) -> DayGuard:
    return DayGuard(DayConfig(venue="MT5", envelope=_envelope(fraction), component_id="DayGuard-T"))


def _closed(profit: float, rule: str = "zones", position: str = "") -> dict:
    # A distinct `position_id` per close, because the guard folds each one once.
    return {
        "closed": [
            {
                "position_id": position or f"P-{abs(profit)}-{rule}",
                "rule": rule,
                "profit": profit,
                "closed_at": time.time(),
            }
        ]
    }


def test_a_loss_past_the_limit_halts_opening(monkeypatch):
    """**The whole point, and the half that never ran.** `REDUCING` refuses an
    order that would increase a position and permits one that reduces it, which
    is what "stop opening and leave what is open alone" means in the engine."""
    guard = _guard(0.03)
    risk = FakeRisk()
    guard.bind(risk, FakeStore())
    monkeypatch.setattr(guard, "_equity", lambda: 10_000.0)

    guard.guard.roll(10_000.0, time.time())
    guard.on_closed(_closed(-50.0))
    # Not "it set ACTIVE" - it touched the state at all. Setting ACTIVE because
    # the day is fine is how this would have armed a deliberately unarmed node.
    assert risk.states == [], "a small loss changes nothing"

    guard.on_closed(_closed(-400.0, position="P-2"))
    assert risk.states[-1] == "REDUCING"
    assert "past the 3.0% limit" in guard.guard.halted


def test_a_halt_survives_a_restart(monkeypatch):
    """**A halt that a deploy lifts is not a halt.** `Guard.roll` lifts it when
    the date changes and nothing else should, so the day's total is written to
    the store and read back by the next process."""
    store = FakeStore()
    first = _guard(0.03)
    first.bind(FakeRisk(), store)
    monkeypatch.setattr(first, "_equity", lambda: 10_000.0)
    first.guard.roll(10_000.0, time.time())
    first.on_closed(_closed(-500.0))
    assert first.guard.halted

    kept = json.loads(store.rows[STATE_KEY])
    assert kept["halted"], "the reason itself is persisted, not just the total"

    second = _guard(0.03)
    risk = FakeRisk()
    second.bind(risk, store)
    second._restore()
    assert second.guard.halted == first.guard.halted
    second._apply()
    assert risk.states[-1] == "REDUCING", "the new process halts without waiting for a loss"


def test_an_unbound_guard_says_it_cannot_act(monkeypatch):
    """**The failure this desk keeps producing.** A component that decides and
    cannot act is worse than one plainly down, so an unenforced halt is a flag a
    reader can ask about rather than a log line somebody has to grep."""
    guard = _guard(0.03)
    monkeypatch.setattr(guard, "_equity", lambda: 10_000.0)
    guard.guard.roll(10_000.0, time.time())
    guard.on_closed(_closed(-500.0))

    assert guard.guard.halted, "it still knows the day is spent"
    assert guard.unenforced, "and it says that nothing is acting on that"

    # `Actor.log` is not writable - it is a Cython attribute - so this asserts a
    # flag rather than a message. That is the better answer anyway: a diagnostic
    # can read a flag, and this is exactly the state worth asking about.
    guard.bind(FakeRisk(), FakeStore())
    guard._apply()
    assert not guard.unenforced


def test_a_payload_that_cannot_be_read_does_not_stop_the_engine(monkeypatch):
    """A Nautilus handler logs and then re-raises, so one throw on this path
    stops the node. Every shape the bus can carry has to leave it running."""
    guard = _guard(0.03)
    guard.bind(FakeRisk(), FakeStore())
    for payload in (None, {}, {"closed": "not a list"}, {"closed": [None, 7]}, "nonsense"):
        guard.on_closed(payload)


def test_the_guard_is_registered_only_where_a_limit_is_set(monkeypatch):
    """At zero `daily_loss_limit` is zero and the halt can never raise, so an
    unconfigured node would subscribe and persist for nothing."""
    monkeypatch.setenv("TRADING_DAILY_LOSS_FRACTION", "0.03")
    assert "DayGuard" in [type(a).__name__ for a in desks.actors("MT5")]
    monkeypatch.setenv("TRADING_DAILY_LOSS_FRACTION", "0")
    assert "DayGuard" not in [type(a).__name__ for a in desks.actors("MT5")]


@pytest.mark.parametrize("fraction", [0.03, 0.25])
def test_the_limit_is_a_fraction_of_the_day_s_opening_equity(monkeypatch, fraction):
    """Production ran 0.25 and the docs say 0.03; both are a fraction of opening
    equity rather than a cash figure, so both are tested the same way."""
    guard = _guard(fraction)
    guard.bind(FakeRisk(), FakeStore())
    monkeypatch.setattr(guard, "_equity", lambda: 10_000.0)
    guard.guard.roll(10_000.0, time.time())
    assert guard.guard.daily_loss_limit == pytest.approx(10_000.0 * fraction)


def test_it_never_arms_a_node_that_was_deliberately_disarmed(monkeypatch):
    """**The worst thing this could have done.** `node/live.py` sets `HALTED`
    when `TRADING_LIVE` is unset, so an unarmed node is up, connected and
    refusing every order on purpose. Setting `ACTIVE` because the day happens to
    be fine would turn a dry run into a live desk.
    """
    from nautilus_trader.model.enums import TradingState

    guard = _guard(0.03)
    risk = FakeRisk(TradingState.HALTED)
    guard.bind(risk, FakeStore())
    monkeypatch.setattr(guard, "_equity", lambda: 10_000.0)

    guard.guard.roll(10_000.0, time.time())
    guard.on_closed(_closed(-10.0))
    assert risk.trading_state == TradingState.HALTED
    assert risk.states == [], "it did not touch the state at all"


def test_a_republished_window_is_not_counted_twice(monkeypatch):
    """**`CLOSED_DEALS` is a window, not a stream.** The execution client
    publishes `deals(since - 60, now + 60)` on a timer, so one close arrives in
    several payloads. Folding each time multiplies the day's loss by however
    often the timer ran, which would halt a desk that lost a tenth of the limit.
    """
    guard = _guard(0.03)
    guard.bind(FakeRisk(), FakeStore())
    monkeypatch.setattr(guard, "_equity", lambda: 10_000.0)
    guard.guard.roll(10_000.0, time.time())

    one = {
        "closed": [
            {"position_id": "P-1", "rule": "zones", "profit": -100.0, "closed_at": time.time()}
        ]
    }
    for _ in range(5):
        guard.on_closed(one)

    assert guard.guard.realised == pytest.approx(-100.0), "five payloads, one close"
    assert guard.guard.trades == 1
    assert not guard.guard.halted, "a tenth of the limit is not a halt"


def test_no_equity_holds_the_closes_back_rather_than_zeroing_the_limit(monkeypatch):
    """**Equity of zero is not a limit of zero.** `daily_loss_limit` is a
    fraction of opening equity, so recording against nothing would set the limit
    to nothing and the day could never halt - the quiet direction of this bug.
    """
    guard = _guard(0.03)
    guard.bind(FakeRisk(), FakeStore())
    monkeypatch.setattr(guard, "_equity", lambda: 0.0)

    guard.on_closed(_closed(-5_000.0))
    assert guard.guard.realised == 0.0, "nothing was folded in"
    assert guard.guard.daily_loss_limit == 0.0

    # And once the account answers, the same close still counts.
    monkeypatch.setattr(guard, "_equity", lambda: 10_000.0)
    guard.guard.roll(10_000.0, time.time())
    guard.on_closed(_closed(-5_000.0))
    assert guard.guard.halted


def test_a_close_from_yesterday_does_not_lift_today_s_halt(monkeypatch):
    """**`roll` starts a new day whenever the date differs, in either direction.**
    The topic republishes `deals(since - 60, now + 60)`, so just after midnight a
    close dated yesterday is routine - and folding it in would zero today's
    realised loss and lift today's halt, which is the whole mechanism undone.
    """
    guard = _guard(0.03)
    risk = FakeRisk()
    guard.bind(risk, FakeStore())
    monkeypatch.setattr(guard, "_equity", lambda: 10_000.0)

    now = time.time()
    guard.guard.roll(10_000.0, now)
    guard.on_closed({"closed": [{"position_id": "P-1", "profit": -500.0, "closed_at": now}]})
    assert guard.guard.halted
    day = guard.guard.day

    stale = now - 24 * 3600
    guard.on_closed({"closed": [{"position_id": "P-old", "profit": -1.0, "closed_at": stale}]})
    assert guard.guard.day == day, "the day did not move"
    assert guard.guard.halted, "and the halt is still up"
    assert guard.guard.realised == pytest.approx(-500.0)


def test_a_restart_does_not_count_the_republished_window_again(monkeypatch):
    """The window is republished on a timer, so the ids already folded in have to
    outlive the process. Without them a restart counts every close in the window
    a second time, and the day's loss doubles for free."""
    store = FakeStore()
    now = time.time()

    first = _guard(0.03)
    first.bind(FakeRisk(), store)
    monkeypatch.setattr(first, "_equity", lambda: 10_000.0)
    first.guard.roll(10_000.0, now)
    window = {"closed": [{"position_id": "P-1", "profit": -200.0, "closed_at": now}]}
    first.on_closed(window)
    assert first.guard.realised == pytest.approx(-200.0)

    second = _guard(0.03)
    second.bind(FakeRisk(), store)
    monkeypatch.setattr(second, "_equity", lambda: 10_000.0)
    second._restore()
    assert second._seen, "the ids came back with the total"

    second.on_closed(window)
    assert second.guard.realised == pytest.approx(-200.0), "the same close, once"
    assert second.guard.trades == 1
