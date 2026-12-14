"""Stop opening for the day once the realised loss passes its limit.

**`TRADING_DAILY_LOSS_FRACTION` has been configured and enforced by nothing.**
Production carried `0.25` while all three halves of the mechanism sat unwired:
`Guard.record` was called by no one, so the day's loss never accumulated;
`Guard.allows`, which is the only thing that reads `halted`, has no caller; and
`Guard.state`/`restore` were never persisted, so a halt would not have survived
a restart even if one had been raised. `tis.sh` records the operator reasoning
that makes this matter - "risk_fraction x max_positions is the concurrent
exposure, and the two multiply" - written while the limit it names did nothing.

## Why the engine and not the rules

A halt has to stop *opening* and leave what is open alone, and Nautilus already
has that: `TradingState.REDUCING` refuses an order that would increase a
position and permits one that reduces it. Setting it needs the `RiskEngine`,
which only the node holds - an `Actor` has no handle on it, and
`TradingStateChanged` is an event the engine emits rather than a command it
takes - so `node/live.py` binds the engine in after `build()`.

The alternative was a check inside `strategies/_exit.submit_protected`, which
19 rules pass through. It does not work: that function returns the protective
*order*, and its callers read `.client_order_id` off it immediately, so a
refusal has no value to return. Raising instead would be worse - a Nautilus
handler logs and then re-raises, so one throw on an entry path stops the engine.
The engine's own gate costs no strategy a single line.

## What a restart must not do

A halt lasts the day, and `Guard.roll` lifts it when the date changes. That
makes the state worth keeping across a restart: without it, a deploy at the
wrong moment is how a halted desk resumes trading. It is written to the general
object slot of the cache store rather than through Nautilus's `save_state`,
which is off everywhere here and whose pickled restore is the crash
`utils/state.py` was written about.
"""

from __future__ import annotations

import json
from typing import Any

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.common.enums import LogColor

from ..utils import topics
from .envelope import Envelope
from .guard import Guard, _day

#: Where the day's running total is kept between restarts.
STATE_KEY = "risk.day"


class DayConfig(ActorConfig, frozen=True):
    """Which venue's account bounds the day, and the limits that bound it."""

    venue: str
    #: The same frozen dataclass `BasketConfig` takes, for the same reason: it
    #: crosses an `ImportableActorConfig` as JSON and the backtest path
    #: configures the numbers the live path does.
    envelope: Envelope


class DayGuard(Actor):
    """Accumulate the day's realised loss, and halt opening when it is spent."""

    def __init__(self, config: DayConfig) -> None:
        super().__init__(config)
        self.guard = Guard(config.envelope)
        self._risk: Any = None
        self._state: Any = None
        self._halted_at = ""
        #: True when the day is spent and nothing is bound to act on it. **A log
        #: line is not enough for this one.** A component that decides and cannot
        #: act is the failure this desk keeps producing, and a reader - a test, a
        #: diagnostic, a person - should be able to ask rather than grep.
        self.unenforced = False
        #: Position ids already folded in, because the topic republishes a window.
        self._seen: set[str] = set()

    def bind(self, risk_engine: Any, store: Any = None) -> None:
        """Give this what it cannot reach on its own: the engine, and a store.

        Called by `node/live.py` after `build()`, because the kernel is what
        holds the `RiskEngine` and neither object crosses an `ActorConfig` as
        JSON.

        **Both are passed rather than constructed here.** The first attempt had
        this open its own `SqlCacheStore` from `JOURNAL_DB`, which
        `test_risk_imports_no_layer_above_it` refused on sight: `risk/` may not
        import `node/`, and risk applies across a deployment rather than
        belonging to one. Passing it keeps the arrow pointing the one way.
        """
        self._risk = risk_engine
        self._state = store

    def on_start(self) -> None:
        self._restore()
        topics.subscribe(self, topics.CLOSED_DEALS, self.on_closed)
        self.log.info(
            f"day: halting above {self.guard.envelope.daily_loss_fraction:.0%} of the day's "
            f"opening equity" + (f", carried halt: {self._halted_at}" if self._halted_at else ""),
            LogColor.BLUE,
        )
        self._apply()

    def on_closed(self, payload: object = None) -> None:
        """Fold every closed position in, then act on what the day now says."""
        try:
            rows = (payload or {}).get("closed")  # type: ignore[union-attr]
            if not isinstance(rows, list):
                return
            equity = self._equity()
            # **Equity of zero is not a limit of zero.** `daily_loss_limit` is a
            # fraction of opening equity, so folding a loss in against nothing
            # would set the limit to nothing and the day could never halt. Keep
            # the deals and wait for an account the portfolio can answer for.
            if equity <= 0.0:
                self.log.warning("day: no account equity yet, holding these closes back")
                return
            # **`CLOSED_DEALS` is a window, not a stream.** The execution client
            # publishes `deals(since - 60, now + 60)` on a timer, so one close
            # arrives in several payloads and folding each time would multiply the
            # day's loss by however often the timer ran. Ordered by close, because
            # `record` rolls the day and a row out of order would roll it back.
            # **A row from yesterday must not roll the day backwards.** `roll` starts
            # a new day whenever the date differs, in either direction, so a close
            # dated yesterday arriving just after midnight - which this same
            # 120-second window makes routine - would zero today's realised loss and
            # lift today's halt.
            fresh = [
                row
                for row in rows
                if isinstance(row, dict)
                and str(row.get("position_id") or "") not in self._seen
                and not self._before_today(row)
            ]
            for row in sorted(fresh, key=lambda r: float(r.get("closed_at") or 0.0)):
                at = float(row.get("closed_at") or 0.0) or None
                self.guard.record(
                    str(row.get("rule") or row.get("feed") or ""),
                    float(row.get("profit") or 0.0),
                    equity,
                    at,
                )
                self._seen.add(str(row.get("position_id") or ""))
        except Exception as exc:  # a handler that throws stops the engine
            self.log.warning(f"day: could not read the venue's closed deals: {exc}")
            return
        self._apply()
        self._save()

    def _before_today(self, row: dict) -> bool:
        """True for a close dated earlier than the day the guard is counting."""
        at = float(row.get("closed_at") or 0.0)
        return bool(at and self.guard.day and _day(at) < self.guard.day)

    def _apply(self) -> None:
        """Make the engine agree with the day, and say so once rather than per bar."""
        if self._risk is None:
            self.unenforced = bool(self.guard.halted)
            if self.guard.halted and not self._halted_at:
                self._halted_at = self.guard.halted
                self.log.error(
                    f"day: halted ({self.guard.halted}) and nothing is bound to act on it - "
                    f"the node did not call bind(), so opening is NOT stopped"
                )
            return
        self.unenforced = False
        from nautilus_trader.model.enums import TradingState

        # **This must never arm a node that was deliberately disarmed.**
        # `node/live.py` sets `HALTED` when `TRADING_LIVE` is unset, and says why:
        # "a node that is up, connected, reconciled and refusing every order looks
        # healthy from our own side of the wire". Setting `ACTIVE` here because
        # the day happens to be fine would turn a dry run into a live desk - so
        # `HALTED` is left alone, and `ACTIVE` is only ever restored from a
        # `REDUCING` this component set itself.
        now = getattr(self._risk, "trading_state", None)
        if now == TradingState.HALTED:
            return
        if self.guard.halted:
            want = TradingState.REDUCING
        elif self._halted_at:
            want = TradingState.ACTIVE
        else:
            self._halted_at = ""
            return
        if self.guard.halted and self.guard.halted != self._halted_at:
            self.log.error(f"day: halted - {self.guard.halted}")
        elif self._halted_at and not self.guard.halted:
            self.log.info("day: a new day, opening is allowed again", color=LogColor.GREEN)
        self._halted_at = self.guard.halted
        self._risk.set_trading_state(want)

    def _equity(self) -> float:
        """The account's own figure, because the limit is a fraction of it."""
        try:
            from nautilus_trader.model.identifiers import Venue

            account = self.portfolio.account(Venue(self.config.venue))
            balance = account.balance_total() if account is not None else None
            return float(balance.as_double()) if balance is not None else 0.0
        except Exception:
            return 0.0

    def _save(self) -> None:
        if self._state is None:
            return
        try:
            # `seen` rides along with the guard's own state: `restore` reads by key
            # and ignores it, and without it a restart folds in every close the
            # window republishes, counting each one a second time.
            blob = {**self.guard.state(), "seen": sorted(self._seen)}
            self._state.add(STATE_KEY, json.dumps(blob).encode(), kind="risk")
        except Exception as exc:
            self.log.warning(f"day: could not persist the day's total: {exc}")

    def _restore(self) -> None:
        """**A halt that a deploy lifts is not a halt.**"""
        if self._state is None:
            return
        try:
            raw = self._state.load(STATE_KEY)
            if raw:
                kept = json.loads(raw)
                if self.guard.restore(kept):
                    self._halted_at = self.guard.halted
                self._seen = {str(x) for x in kept.get("seen") or ()}
        except Exception as exc:
            self.log.warning(f"day: could not read the day's total back: {exc}")
