"""Trade signals: rendered for Telegram, switched per shape, and paced by their own hourly guard.

A signal is not an alert. The alert cap is a budget shared with every level call, and a signal
spent there is a signal lost, so signals skip `Filter` and pass this guard instead: at most
`per_hour` an hour, the rest held and posted later as one summary line, never dropped unsaid.
"""

from __future__ import annotations

import html
import os
from dataclasses import dataclass, field
from typing import Any

from till_infinity.utils.topics import Signal

FOOTER = "Not financial advice"
LABEL_WIDTH = 10
DEFAULT_PER_HOUR = 20
SHAPES = (Signal.ENTRY, Signal.CLOSE)
#: `NOTIFY_SIGNALS` words for each shape; any other value, `off` included, switches both off.
WORDS = {"entry": Signal.ENTRY, "close": Signal.CLOSE}


def is_signal(payload: dict[str, Any]) -> bool:
    fields = payload.get("fields") or {}
    return str(fields.get("shape") or "") in SHAPES and isinstance(payload.get("signal"), dict)


def _block(rows: Any) -> list[str]:
    """`(label, value)` rows under a blank line; an empty label continues the row above."""
    pairs = [(str(label), str(value)) for label, value in rows or ()]
    if not pairs:
        return []
    return ["", *(f"{lb.ljust(LABEL_WIDTH)} {v}" if lb else f"  {v}" for lb, v in pairs)]


def lines(signal: dict[str, Any]) -> list[str]:
    """The message as plain lines, unescaped: what both renderings are built from."""
    out = [str(signal.get("head") or "")]
    if signal.get("setup"):
        out.append(str(signal["setup"]))
    out += _block(signal.get("rows"))
    notes = [str(n) for n in signal.get("notes") or ()]
    warn = str(signal.get("warn") or "")
    if notes or warn:
        out.append("")
        out += notes
        if warn:
            out.append(f"⚠️ {warn}")
    out += _block(signal.get("book"))
    strategy = str(signal.get("strategy") or "")
    out += ["", f"{FOOTER} · {strategy}" if strategy else FOOTER]
    return out


def render(signal: dict[str, Any]) -> str:
    """Telegram HTML: every line escaped, the first in bold."""
    text = [html.escape(line, quote=False) for line in lines(signal)]
    text[0] = f"<b>{text[0]}</b>"
    return "\n".join(text)


def plain(signal: dict[str, Any]) -> str:
    return "\n".join(lines(signal))


def shapes_from_env() -> frozenset[str]:
    """The shapes `NOTIFY_SIGNALS` turns on; unset is both."""
    raw = os.environ.get("NOTIFY_SIGNALS")
    if raw is None:
        return frozenset(SHAPES)
    words = {w.strip().lower() for w in raw.split(",") if w.strip()}
    return frozenset(WORDS[w] for w in words if w in WORDS)


def per_hour_from_env() -> int:
    try:
        return max(1, int(os.environ.get("NOTIFY_SIGNALS_PER_HOUR", DEFAULT_PER_HOUR)))
    except ValueError:
        return DEFAULT_PER_HOUR


@dataclass(slots=True)
class Guard:
    """At most `per_hour` messages in any hour; the excess held as heads for one summary."""

    per_hour: int = DEFAULT_PER_HOUR
    _sent: list[float] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    #: Every signal ever held, for the tally.
    coalesced: int = 0

    def _window(self, when: float) -> None:
        self._sent = [at for at in self._sent if when - at < 3_600]

    def accept(self, head: str, when: float) -> bool:
        """True to send now; False holds `head` for the next summary."""
        self._window(when)
        if len(self._sent) < self.per_hour:
            self._sent.append(when)
            return True
        self.held.append(head)
        self.coalesced += 1
        return False

    def summary(self, when: float) -> tuple[str, list[str]] | None:
        """The held signals as one message's head and lines, once the hour has room for it."""
        self._window(when)
        if not self.held or len(self._sent) >= self.per_hour:
            return None
        self._sent.append(when)
        held, self.held = self.held, []
        shown = held[:15]
        more = [f"… and {len(held) - len(shown)} more"] if len(held) > len(shown) else []
        return f"⏳ {len(held)} more signal(s), held by the hourly limit", [*shown, *more]
