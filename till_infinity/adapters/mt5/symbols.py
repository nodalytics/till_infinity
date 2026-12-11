"""What MT5 says it will let us do with one instrument.

**This is `SymbolInfo`, which is why it is here.** Ten of the fifteen fields
are that terminal's and no other venue's: `digits` and `point` are its price
encoding, `stops_level` is `SYMBOL_TRADE_STOPS_LEVEL`, and the four `swap_*`
carry `SYMBOL_SWAP_MODE` with the two unit conventions this broker uses. A
desk that dropped MT5 would delete this file.

It was in `facts/models.py`, where every field a broker can reject an order
over sat in the layer that holds claims about *markets*. The move waited on one
thing: `risk/sizing.lots` took this class, so the whole of MT5's field list was
load-bearing for the arithmetic every rule sizes with. `risk.sizing.Sizable`
replaced that with the five members sizing actually reads - all of them
questions any venue answers - so nothing below the adapter depends on this
shape any more.

Every field here is a reason an order can be rejected after it has already
been decided, which is why they are fetched once at start-up rather than
discovered at the moment of firing. `volume_step` in particular: a size of
0.037 lots is a perfectly good answer from the sizing arithmetic and an
instant rejection from the terminal.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SymbolSpec:
    """What the broker will let us do with one instrument.

    Every field here is a reason an order can be rejected after it has already
    been decided, which is why they are fetched once at start-up rather than
    discovered at the moment of firing. `volume_step` in particular: a size of
    0.037 lots is a perfectly good answer from the sizing arithmetic and an
    instant rejection from the terminal.
    """

    symbol: str
    digits: int = 5
    point: float = 0.00001
    tick_size: float = 0.00001
    #: Money made by one lot moving one tick, in the account currency. The
    #: bridge between "how far is my stop" and "how much does it cost".
    tick_value: float = 1.0
    volume_min: float = 0.01
    volume_max: float = 100.0
    volume_step: float = 0.01
    contract_size: float = 0.0
    #: Minimum distance from price for a stop or target, in points. Zero means
    #: the broker did not say, not that anything goes.
    stops_level: float = 0.0
    tradable: bool = True
    #: The overnight financing the broker charges, as its symbol info states it: `swap_long` and
    #: `swap_short` in the unit `swap_mode` names (1 points, 5 annual interest % of the current
    #: price - the two this broker uses), and `swap_triple_day` the weekday the rollover is
    #: charged three times (MetaTrader's 0 Sunday .. 6 Saturday; 7, on the 24/7 synthetics, none).
    #: `swap_mode` -1 means the broker did not say. See `swap.py`, beside this file.
    swap_long: float = 0.0
    swap_short: float = 0.0
    swap_mode: int = -1
    swap_triple_day: int = 3

    @property
    def min_stop_distance(self) -> float:
        """`stops_level` as a price distance, which is how it gets compared."""
        return self.stops_level * self.point

    def round_volume(self, volume: float) -> float:
        """Snap to the broker's lot grid, **downwards**.

        Down rather than nearest, because rounding up is the one direction that
        can take a sized-to-the-limit position over the risk it was sized for.
        A trade one step smaller than intended is a rounding error; one step
        larger is a breached limit.
        """
        if self.volume_step <= 0:
            return volume
        steps = int(volume / self.volume_step + 1e-9)
        snapped = steps * self.volume_step
        # The step is a decimal like 0.01 that binary floats cannot hold, so
        # multiplying it back out leaves 0.30000000000000004. Terminals reject
        # that; the decimal places of the step itself are the right precision.
        places = max(0, len(f"{self.volume_step:.8f}".rstrip("0").partition(".")[2]))
        return round(min(max(snapped, 0.0), self.volume_max), places)

    def round_price(self, price: float) -> float:
        return round(price, self.digits)
