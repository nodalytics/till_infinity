"""
Runtime probes for Deriv contracts whose valid parameter ranges shift with
spot volatility.

Deriv's ``contracts_for`` RPC advertises structural limits (min/max duration,
barrier category, tick-vs-minute bands) but it does **not** tell you which
``(duration, barrier)`` combinations will currently be quoted with a
non-zero premium. For NOTOUCH in particular, a barrier that is too wide
causes the server to round the payout ratio to ~1 and reject with
``ContractBuyValidationError: This contract offers no return``.

These helpers query the live server, find a working combination, and
return it as a tag-dict that strategies can merge into an order before
submission::

    from till_infinity.venues.deriv import probe_notouch_params

    params = await probe_notouch_params(ws_client, "R_10")
    if params is None:
        return  # current vol regime doesn't support NOTOUCH on this symbol

    order = self.order_factory.market(
        instrument_id=deriv_instrument_id("R_10"),
        order_side=OrderSide.SELL,          # SELL on TOUCH → NOTOUCH
        quantity=Quantity.from_int(1),
        tags=[f"contract_category=touch", *[f"{k}={v}" for k, v in params.items()]],
    )
    self.submit_order(order)

The probe is **blocking RPC** — don't call it inside hot paths. Run it once
at strategy start, or when a NOTOUCH proposal has been rejected, not on
every tick.
"""

from __future__ import annotations

from math import isnan
from typing import TYPE_CHECKING, Any

from till_infinity.venues.deriv.common.symbol import INSTRUMENT_FIELD

if TYPE_CHECKING:
    from till_infinity.venues.deriv.websocket.client import DerivWebSocketClient


__all__ = ["probe_notouch_params", "probe_vanilla_barrier"]


# Default barrier sweep: narrow → slightly-wide. Counterintuitive but
# matches Deriv's pricing — past ~+15 the server refuses to quote.
_DEFAULT_BARRIER_OFFSETS: tuple[str, ...] = (
    "+1.00",
    "+2.00",
    "+3.00",
    "+5.00",
    "+7.50",
    "+10.00",
    "+15.00",
)


def _to_seconds(spec: str) -> int:
    """
    Parse a Deriv duration spec (``"5t"`` / ``"30s"`` / ``"2m"`` / ``"1h"`` /
    ``"1d"``) into seconds. Tick-based specs are approximated as 1 second per
    tick for sorting — ticks are not time-convertible so callers should
    filter by unit rather than compare seconds.
    """
    if not spec:
        return 10**9
    unit = spec[-1]
    try:
        n = int(spec[:-1])
    except ValueError:
        return 10**9
    mult = {"t": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}.get(unit, 10**9)
    return n * mult


async def probe_notouch_params(
    ws_client: DerivWebSocketClient,
    symbol: str,
    *,
    stake: float = 1.0,
    currency: str = "USD",
    barrier_offsets: tuple[str, ...] = _DEFAULT_BARRIER_OFFSETS,
    prefer_band: str = "intraday",
) -> dict[str, Any] | None:
    """
    Find a working ``(duration, duration_unit, barrier)`` triple for a
    NOTOUCH contract on ``symbol`` by asking the server directly.

    Parameters
    ----------
    ws_client
        An authenticated, connected ``DerivWebSocketClient``.
    symbol
        The Deriv underlying (e.g. ``"R_10"``, ``"frxEURUSD"``).
    stake
        Probe-proposal amount. Defaults to $1. Most NOTOUCH acceptance
        logic is stake-independent; a tiny stake keeps probing cheap.
    currency
        Account currency. Must match the authorised account.
    barrier_offsets
        Strings in Deriv's barrier format (``"+N.NN"``). Probed in order;
        first accepted offset wins. Overrideable because pip-denominated
        symbols (forex) use a different scale from absolute-offset
        synthetics.
    prefer_band
        ``"intraday"`` (minutes/hours), ``"daily"`` (days), or ``"tick"``
        (ticks). NOTOUCH is exposed in three distinct contract bands on
        Deriv and each uses a different ``duration_unit`` protocol branch.

    Returns
    -------
    dict[str, Any] | None
        Merge-ready order-tag fragment — e.g.
        ``{"duration": 2, "duration_unit": "m", "barrier": "+1.00"}`` —
        or ``None`` if the current vol regime leaves no combo with a
        non-zero quote.

    Notes
    -----
    This issues a ``contracts_for`` call plus up to
    ``3 x len(barrier_offsets)`` probe proposals. Each probe is a real
    proposal (no buy) so it doesn't place any contract; Deriv charges
    nothing for a proposal. Round-trip is usually under 2 seconds.
    """
    try:
        resp = await ws_client.send(
            {"contracts_for": symbol},
            timeout=15.0,
        )
    except Exception:
        return None
    if resp.get("error"):
        return None

    available = (resp.get("contracts_for") or {}).get("available") or []
    notouch = [e for e in available if e.get("contract_type") == "NOTOUCH"]
    if not notouch:
        return None

    band_suffixes = {
        "intraday": ("s", "m", "h"),
        "daily": ("d",),
        "tick": ("t",),
    }.get(prefer_band, ("s", "m", "h"))

    filtered = [
        e for e in notouch if (e.get("min_contract_duration") or "").endswith(band_suffixes)
    ]
    if not filtered:
        # Strict band selection — different bands speak different protocols
        # (``duration_unit="t"`` for ticks vs minutes/hours/days). Don't
        # silently cross-band on the caller; let them re-call with the
        # right ``prefer_band``.
        return None

    entry = min(filtered, key=lambda e: _to_seconds(e.get("min_contract_duration", "")))
    min_d = entry.get("min_contract_duration", "2m")
    max_d = entry.get("max_contract_duration", "1d")

    # Build probe durations at 1x, 2x, and 5x the minimum — capped by max,
    # and **always in the entry's native unit** so tick contracts stay on
    # the tick protocol branch and minute contracts stay on the time
    # branch.
    unit = (min_d or "2m")[-1]
    try:
        min_n = int((min_d or "")[:-1])
    except ValueError:
        min_n = 2
    try:
        max_n = int((max_d or "")[:-1]) if (max_d or "").endswith(unit) else 10**9
    except ValueError:
        max_n = 10**9

    probe_durations: list[str] = []
    for n in (min_n, min_n * 2, min_n * 5):
        if n >= max_n:
            break
        probe_durations.append(f"{n}{unit}")
    if not probe_durations:
        probe_durations = [min_d]

    for dur_str in probe_durations:
        unit = dur_str[-1]
        try:
            duration_int = int(dur_str[:-1])
        except ValueError:
            continue
        for offset in barrier_offsets:
            req: dict[str, Any] = {
                "proposal": 1,
                "amount": stake,
                "basis": "stake",
                "contract_type": "NOTOUCH",
                "currency": currency,
                INSTRUMENT_FIELD: symbol,
                "duration": duration_int,
                "duration_unit": unit,
                "barrier": offset,
            }
            try:
                resp = await ws_client.send(req, timeout=15.0)
            except Exception:
                continue
            if resp.get("error"):
                continue
            ask = float((resp.get("proposal") or {}).get("ask_price") or 0)
            if ask > 0:
                return {
                    "duration": duration_int,
                    "duration_unit": unit,
                    "barrier": offset,
                }

    return None


async def probe_vanilla_barrier(  # noqa: PLR0911 - one early return per venue refusal, which is the shape of a probe
    ws_client: DerivWebSocketClient,
    symbol: str,
    *,
    duration: int = 1,
    duration_unit: str = "h",
    contract_type: str = "VANILLALONGCALL",
    direction: str = "atm_otm",
    stake: float = 1.0,
    currency: str = "USD",
) -> str | None:
    """
    Discover a valid vanilla-option strike for ``symbol`` at the requested
    ``(duration, duration_unit)``.

    Vanilla contracts only accept barrier strings drawn from a discrete set
    of strikes the server publishes per-quote — and the strike list drifts
    with spot. Hard-coding a strike like ``"+3.590"`` works once and breaks
    when spot moves enough to reshape the ladder.

    The probe sends a deliberately-invalid proposal so the server's error
    response surfaces the current ``barrier_choices`` list, then picks one
    according to ``direction``:

        - ``"atm"`` → the ``"+0.000"`` strike (ATM)
        - ``"atm_otm"`` (default) → the smallest strictly-OTM strike for
          the requested call/put leg (positive for CALLs, negative for PUTs)
        - ``"otm_far"`` → the most distant OTM strike

    Parameters
    ----------
    ws_client
        Authenticated, connected ``DerivWebSocketClient``.
    symbol
        Deriv underlying.
    duration, duration_unit
        Contract horizon — the strike list depends on horizon.
    contract_type
        ``"VANILLALONGCALL"`` or ``"VANILLALONGPUT"``. Determines whether
        OTM means above or below spot.
    direction
        Strike-picker policy — see above.
    stake, currency
        Probe-proposal parameters; harmless, the probe never books a buy.

    Returns
    -------
    str | None
        A barrier string ready to drop into an order tag (e.g.
        ``"+3.570"``), or ``None`` if the server didn't offer any choices.

    Notes
    -----
    Strategies usually want to call this once per contract horizon and
    cache the result for ~30s — the strike ladder shifts slowly. Re-probe
    when a vanilla proposal returns ``ContractBuyValidationError``.
    """
    # Provoke the choice list with a clearly-invalid barrier.
    req: dict[str, Any] = {
        "proposal": 1,
        "amount": stake,
        "basis": "stake",
        "contract_type": contract_type,
        "currency": currency,
        INSTRUMENT_FIELD: symbol,
        "duration": duration,
        "duration_unit": duration_unit,
        "barrier": "+999999",
    }
    try:
        resp = await ws_client.send(req, timeout=15.0)
    except Exception:
        return None

    err = resp.get("error") or {}
    choices = (err.get("details") or {}).get("barrier_choices") or []
    if not choices:
        # The server might have accepted +999999 (unlikely but harmless).
        proposal = resp.get("proposal") or {}
        ask = float(proposal.get("ask_price") or 0)
        if ask > 0:
            return "+999999"
        return None

    def _to_offset(s: str) -> float:
        try:
            return float(s)
        except ValueError:
            return float("nan")

    parsed = [(s, _to_offset(s)) for s in choices]
    # `_to_offset` returns NaN for a strike this venue did not quote.
    parsed = [(s, off) for s, off in parsed if not isnan(off)]

    is_call = "CALL" in contract_type
    otm_side = [(s, off) for s, off in parsed if (off > 0 if is_call else off < 0)]

    if direction == "atm":
        for s, off in parsed:
            if off == 0.0:
                return s
        # Fall back to the nearest-to-zero strike.
        return min(parsed, key=lambda p: abs(p[1]))[0] if parsed else None

    if direction == "otm_far":
        if not otm_side:
            return None
        return max(otm_side, key=lambda p: abs(p[1]))[0]

    # default: smallest strictly-OTM strike — closest to ATM but with edge.
    if otm_side:
        return min(otm_side, key=lambda p: abs(p[1]))[0]
    # No strict-OTM choice — fall back to non-zero strike on either side.
    nonzero = [(s, off) for s, off in parsed if off != 0.0]
    if nonzero:
        return min(nonzero, key=lambda p: abs(p[1]))[0]
    return choices[0]
