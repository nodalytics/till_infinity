"""Which rule each name means, and the config class it takes.

**One axis.** A rule here is one file and one class, naming its own entry -
`origins.py` rests a limit, `bands.py` takes the edge - and its own exit,
through `_exit.submit_protected` and `advance`. So there is nothing to
multiply and this table has one key: the rule name.

**Nothing is registered here.** The table says what exists; `node/desks.py`
decides which of them a node runs, on which instruments, and whether the
budget allows them. That split is the layer boundary -
`tests/test_service_boundaries.py` forbids this package from importing `node` -
and it is why the entries are classes rather than built objects: a desk needs
one instance per instrument and interval, which is the caller's business.

**The dotted paths are here because two callers need the same answer.**
`node/desks.py::build` instantiates a strategy in this process;
`node/desks.py::importable` emits an `ImportableStrategyConfig` for a node that
builds it in another. Assembled separately in each place they are two spellings
of one fact, free to drift.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .bands import Bands, BandsConfig
from .bb_reversion import BBReversion, BBReversionConfig
from .breakout import Breakout, BreakoutConfig
from .conformal_reversion import ConformalReversion, ConformalReversionConfig
from .ema_cross import EMACross, EMACrossConfig
from .identity import Identity, IdentityConfig
from .impulse import Impulse, ImpulseConfig
from .inventory_skew import InventorySkew, InventorySkewConfig
from .macd import MACD, MACDConfig
from .origins import Origins, OriginsConfig
from .rsi import RSI, RSIConfig
from .sma_cross import SMACross, SMACrossConfig
from .structure_break import StructureBreak, StructureBreakConfig
from .zones import Zones, ZonesConfig


@dataclass(frozen=True, slots=True)
class Leaf:
    """One rule: the class, its config class, and the tag it trades under."""

    #: The name `TRADING_RULES` selects on, and the name a decision tag
    #: carries. Distinct from the class name because the class is an
    #: implementation and this is the identity a result is recorded under.
    rule: str
    strategy: type[Any]
    config: type[Any]
    #: Three letters for `order_id_tag`. **Fixed per rule rather than derived
    #: from the class name**, so renaming a class cannot renumber the desks and
    #: orphan what the previous run left open - `node/desks.py::_tag` has the
    #: argument for why a tag must be stable across restarts.
    tag: str

    @property
    def path(self) -> str:
        """`module:Class`, as `ImportableStrategyConfig` wants it."""
        return f"{self.strategy.__module__}:{self.strategy.__qualname__}"

    @property
    def config_path(self) -> str:
        return f"{self.config.__module__}:{self.config.__qualname__}"

    def fields(self) -> frozenset[str]:
        """Which config fields this rule accepts.

        The configs share no shape past the `StrategyConfig` base - 22 fields
        on `inventory_skew` to 37 on `origins`, and only the framework's own
        are common to every rule. A caller assembling one passes what it knows
        and filters by this rather than by a count: a count here goes stale the
        next time a rule lands, and a stale one reads as a measurement.
        """
        return frozenset(getattr(self.config, "__struct_fields__", ()))


#: **Order is deployment order, not alphabetical.** Named rather than numbered
#: below, because the positions move every time a rule is added.
#:
#: `desks.unfed()` derives what this layer cannot build from the config fields
#: it cannot fill, and reports `identity` - which needs an FX cross the store
#: holds none of - and `impulse`, which needs a four-hour bar nobody writes.
#: `inventory_skew` is buildable but cannot earn: it quotes both sides of an
#: order book, and `no-order-flow-and-no-real-volume` records that this desk
#: has no DOM and a `real_volume` of 0, so it is the one rule `PENDING` in
#: `tests/test_rules_are_sized.py`.
#:
#: All of them are listed because they exist; `node/desks.py` drops a rule it
#: cannot feed and says so, rather than quietly running a smaller book.
LEAVES: tuple[Leaf, ...] = (
    Leaf(rule="bands", strategy=Bands, config=BandsConfig, tag="BND"),
    Leaf(rule="zones", strategy=Zones, config=ZonesConfig, tag="ZON"),
    Leaf(rule="origins", strategy=Origins, config=OriginsConfig, tag="ORG"),
    Leaf(
        rule="structure_break",
        strategy=StructureBreak,
        config=StructureBreakConfig,
        tag="SBR",
    ),
    Leaf(rule="breakout", strategy=Breakout, config=BreakoutConfig, tag="BRK"),
    Leaf(rule="impulse", strategy=Impulse, config=ImpulseConfig, tag="IMP"),
    Leaf(rule="identity", strategy=Identity, config=IdentityConfig, tag="IDY"),
    Leaf(
        rule="inventory_skew",
        strategy=InventorySkew,
        config=InventorySkewConfig,
        tag="INV",
    ),
    # **Feedable, correct, and unmeasured.** These three are indicator
    # crossovers, the family the desk's standing reading closes: a detector of
    # this shape recovers a planted drift and then earns about 2% of a spread
    # on real bars. Being listed here makes them nameable in
    # `TRADING_STRATEGIES`, which is what a measurement needs; it does not put
    # them in the book, because `desks.rules()` defaults to `("zones",)` and
    # only an env var widens it. Promote one on a measurement against its own
    # controls, not on a backtest curve.
    Leaf(rule="macd", strategy=MACD, config=MACDConfig, tag="MCD"),
    Leaf(rule="rsi", strategy=RSI, config=RSIConfig, tag="RSI"),
    Leaf(rule="sma_cross", strategy=SMACross, config=SMACrossConfig, tag="SMA"),
    Leaf(rule="ema_cross", strategy=EMACross, config=EMACrossConfig, tag="EMA"),
    Leaf(
        rule="bb_reversion",
        strategy=BBReversion,
        config=BBReversionConfig,
        tag="BBR",
    ),
    Leaf(
        rule="conformal_reversion",
        strategy=ConformalReversion,
        config=ConformalReversionConfig,
        tag="CNR",
    ),
)

#: By name, for the lookup every caller does.
BY_RULE: dict[str, Leaf] = {leaf.rule: leaf for leaf in LEAVES}

#: The names, in table order. `node/desks.py` validates `TRADING_RULES`
#: against this and names the whole set in its refusal.
RULES: tuple[str, ...] = tuple(BY_RULE)

__all__ = ["BY_RULE", "LEAVES", "RULES", "Leaf"]
