"""Which rule each name means, and the config class it takes.

**One axis.** A rule here is one file and one class, naming its own entry and
its own exit. So there is nothing to multiply and this table has one key: the
rule name.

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

from .arb.graph_arb import GraphArb, GraphArbConfig
from .coinsig.coinsig import Coinsig, CoinsigConfig
from .head_shoulders import HeadShoulders, HeadShouldersConfig
from .m15.m15 import M15, M15Config
from .mm.avellaneda_stoikov import AvellanedaStoikov, AvellanedaStoikovConfig
from .mm.flow_guard import FlowGuard, FlowGuardConfig
from .mm.glft import Glft, GlftConfig
from .mm.grid_mm import GridMm, GridMmConfig
from .mm.inventory_skew import InventorySkew, InventorySkewConfig
from .mm.level_aware import LevelAware, LevelAwareConfig
from .mm.lifted_shift import LiftedShift, LiftedShiftConfig
from .mm.microprice import Microprice, MicropriceConfig
from .mm.spot_perp import SpotPerp, SpotPerpConfig
from .mm.stacked import Stacked, StackedConfig
from .nfi.carry import Carry, CarryConfig, carry_legs
from .nfi.hurst_vpin import HurstVpin, HurstVpinConfig
from .nfi.nfi_v2 import NfiV2, NfiV2Config
from .nfi.nfi_v3 import NfiV3, NfiV3Config
from .nfi.nfi_v6 import NfiV6, NfiV6Config
from .nfi.orderbook_imbalance import OrderBookImbalance, OrderBookImbalanceConfig
from .nfi.upbit_listing import UpbitListing, UpbitListingConfig
from .room.room import Room, RoomConfig

#: What a rule runs on when it says nothing, which is what a bare deploy traded
#: before a rule could say anything: `TRADING_INTERVALS` defaulted to `15m`.
DEFAULT_CLOCKS: tuple[str, ...] = ("15m",)


@dataclass(frozen=True, slots=True)
class Leaf:
    """One rule: the class, its config class, and the tag it trades under."""

    #: The name `TRADING_STRATEGIES` selects on, and the name a decision tag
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
    #: The clocks this rule runs on, and the whole of what decides that.
    #:
    #: **A rule's clock is a property of the rule, not of a deployment.**
    #: `five-minute-surprise-is-a-different-rule` is the case: at 5m that rule
    #: doubles its cost and its coin twin is identical, so it was measured at 15m
    #: and declined at 5m. That is a measurement about the rule, and it used to
    #: live in `TRADING_STRATEGIES_5M` - an environment variable, where it could
    #: not be reviewed with the code it describes and where a stale entry sat for
    #: five days naming a rule that had been retired.
    clocks: tuple[str, ...] = DEFAULT_CLOCKS
    #: Who builds this rule's bars: `external` (the venue) or `internal`
    #: (Nautilus, from the tick stream). A rule that needs a clock no venue
    #: publishes gets `internal` whatever this says, because nothing else can
    #: serve it. Was `TRADING_BAR_SOURCE`, one setting for every rule at once.
    source: str = "external"
    #: The instruments this rule asks for, empty meaning every one the deploy
    #: carries. **Narrow here only where the instrument is the rule's premise**,
    #: as `deriv_binary` needs underlyings the venue lists contracts on; which of
    #: an account's symbols are worth trading is the deploy's call. Nothing
    #: checks a name against the venue, so a typo here is a desk that never ticks.
    symbols: tuple[str, ...] = ()
    #: `(instrument_id) -> other instruments` a desk trades beside its own, which the
    #: venue must load too: `carry` shorts the perp of the spot it is configured on.
    legs: Any = None

    @property
    def path(self) -> str:
        """`module:Class`, as `ImportableStrategyConfig` wants it."""
        return f"{self.strategy.__module__}:{self.strategy.__qualname__}"

    @property
    def config_path(self) -> str:
        return f"{self.config.__module__}:{self.config.__qualname__}"

    def fields(self) -> frozenset[str]:
        """Which config fields this rule accepts.

        The configs share no shape past the `StrategyConfig` base, and only the
        framework's own fields are common to every rule. A caller assembling one
        passes what it knows and filters by this rather than by a count: a count
        here goes stale the next time a rule lands, and a stale one reads as a
        measurement.
        """
        return frozenset(getattr(self.config, "__struct_fields__", ()))


#: **Order is deployment order, not alphabetical.** Named rather than numbered
#: below, because positions move every time a rule is added.
#:
#: All rules are listed because they exist. `desks.unfed()` derives which
#: cannot be built, and `node/desks.py` drops one it cannot feed and says so
#: rather than quietly running a smaller book.
LEAVES: tuple[Leaf, ...] = (
    Leaf(
        rule="inventory_skew",
        strategy=InventorySkew,
        config=InventorySkewConfig,
        tag="INV",
    ),
    # **Quote off an L2 book, which no venue here serves yet** - see
    # `inventory_skew` in `tests/test_rules_are_sized.py::PENDING`. Nameable so
    # a venue with a book can measure them; no edge has been measured.
    Leaf(
        rule="avellaneda_stoikov",
        strategy=AvellanedaStoikov,
        config=AvellanedaStoikovConfig,
        tag="AVS",
    ),
    Leaf(rule="glft", strategy=Glft, config=GlftConfig, tag="GLF"),
    Leaf(rule="microprice", strategy=Microprice, config=MicropriceConfig, tag="MPX"),
    Leaf(rule="flow_guard", strategy=FlowGuard, config=FlowGuardConfig, tag="FLG"),
    Leaf(rule="lifted_shift", strategy=LiftedShift, config=LiftedShiftConfig, tag="LGT"),
    # Two legs, `spot_id` and `perp_id`, so `desks.unfed()` names it until a
    # venue layer supplies both.
    Leaf(rule="spot_perp", strategy=SpotPerp, config=SpotPerpConfig, tag="SPP"),
    Leaf(rule="grid_mm", strategy=GridMm, config=GridMmConfig, tag="GRD"),
    # Unmeasured. Needs trades with an aggressor side, which no MT5 feed has;
    # `quant-research` `research/docs/hurst-vpin-prereg.md` is what promotes it.
    Leaf(rule="hurst_vpin", strategy=HurstVpin, config=HurstVpinConfig, tag="HVP"),
    # Reads the book, not bars, so the clock is nominal. `quant-research`
    # `research/docs/book-imbalance.md` is the measurement it ships on.
    Leaf(
        rule="orderbook_imbalance",
        strategy=OrderBookImbalance,
        config=OrderBookImbalanceConfig,
        tag="OBI",
    ),
    Leaf(rule="level_aware", strategy=LevelAware, config=LevelAwareConfig, tag="LVA"),
    # Unmeasured; `quant-research` `research/docs/mm-stacked-prereg.md` promotes it.
    Leaf(rule="stacked", strategy=Stacked, config=StackedConfig, tag="STK"),
    # Long spot, short perp on a Bybit `-SPOT` symbol; reads no bars, so one desk a coin.
    # `quant-research` `research/docs/funding-carry-prereg.md` is what promotes it.
    Leaf(rule="carry", strategy=Carry, config=CarryConfig, tag="CRY", legs=carry_legs),
    # **The forward crypto book's NFI legs**, `quant-research`
    # `research/docs/crypto-book-fwd-prereg.md`: Binance spot 5m, long only. On any
    # other clock `_nfi.start` refuses the bar and stops the desk.
    Leaf(rule="nfi_v2", strategy=NfiV2, config=NfiV2Config, tag="NV2", clocks=("5m",)),
    Leaf(rule="nfi_v3", strategy=NfiV3, config=NfiV3Config, tag="NV3", clocks=("5m",)),
    Leaf(rule="nfi_v6", strategy=NfiV6, config=NfiV6Config, tag="NV6", clocks=("5m",)),
    # One desk per spot venue, on BTCUSDT, which scans the screened small coins itself:
    # narrow it with `TRADING_SYMBOLS_FOR_ROOM_<VENUE>`. A desk on another symbol stops.
    Leaf(rule="room", strategy=Room, config=RoomConfig, tag="ROM", clocks=("1h",)),
    # Any perp or pair, both sides where it may short. `quant-research`
    # `research/docs/head-shoulders.md`: it did not survive deflation, so name it to paper it.
    # No 1d clock: a year of daily bars gave 0 to 14 breaks a class.
    Leaf(
        rule="head_shoulders",
        strategy=HeadShoulders,
        config=HeadShouldersConfig,
        tag="HNS",
        clocks=("15m", "1h", "4h"),
    ),
    # Unproven: parity-screened against the M15 Signals channel, no edge measured.
    # `quant-research` `research/docs/m15-parity.md`. Not in `DEFAULT_RULES`.
    Leaf(rule="m15", strategy=M15, config=M15Config, tag="MFT", clocks=("1h",)),
    # Unproven: timing parity with the Coin Signals channel only. `quant-research`
    # `research/docs/coinsig-parity.md`. Not in `DEFAULT_RULES`.
    Leaf(rule="coinsig", strategy=Coinsig, config=CoinsigConfig, tag="CSG", clocks=("1h",)),
    # One desk, on the anchor `TRADING_SYMBOLS_FOR_GRAPH_ARB_<VENUE>` names; it trades the
    # books in `TRADING_ARB_MARKETS` on any venue. Records and sends nothing until
    # `TRADING_ARB_FIRE`. quant-research `research/docs/graph-arb.md` is its measurement.
    Leaf(rule="graph_arb", strategy=GraphArb, config=GraphArbConfig, tag="GAR"),
    # One desk, on BTCUSDT's perp on the first of `TRADING_UPBIT_VENUES`; it trades either venue.
    # quant-research `research/specs/2026-12-28-upbit-listing-short.md`, pre-registered and
    # unproven forward, so it is not in `DEFAULT_RULES`.
    Leaf(rule="upbit_listing", strategy=UpbitListing, config=UpbitListingConfig, tag="UPL"),
)

#: By name, for the lookup every caller does.
BY_RULE: dict[str, Leaf] = {leaf.rule: leaf for leaf in LEAVES}

#: The names, in table order. `node/desks.py` validates `TRADING_STRATEGIES`
#: against this and names the whole set in its refusal.
RULES: tuple[str, ...] = tuple(BY_RULE)

__all__ = ["BY_RULE", "LEAVES", "RULES", "Leaf"]
