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

from .acceleration import Acceleration, AccelerationConfig
from .bands import Bands, BandsConfig
from .bb_reversion import BBReversion, BBReversionConfig
from .breakout import Breakout, BreakoutConfig
from .conformal_reversion import ConformalReversion, ConformalReversionConfig
from .crt import Crt, CrtConfig
from .identity import Identity, IdentityConfig
from .impulse import Impulse, ImpulseConfig
from .impulse_pullback import ImpulsePullback, ImpulsePullbackConfig
from .knn_vote import KNNVote, KNNVoteConfig
from .macd_pullback import MACDPullback, MACDPullbackConfig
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
from .options.calendar import Calendar, CalendarConfig
from .options.conformal_binary import ConformalBinary, ConformalBinaryConfig
from .options.delta_neutral import DeltaNeutral, DeltaNeutralConfig
from .options.deriv_binary import DerivBinary, DerivBinaryConfig
from .options.gamma_scalp import GammaScalp, GammaScalpConfig
from .options.iron_condor import IronCondor, IronCondorConfig
from .options.wheel import Wheel, WheelConfig
from .origins import Origins, OriginsConfig
from .retest import Retest, RetestConfig
from .room.room import Room, RoomConfig
from .rsi import RSI, RSIConfig
from .sma_cross import SMACross, SMACrossConfig
from .structure_break import StructureBreak, StructureBreakConfig
from .tsmom import Tsmom, TsmomConfig
from .zma import Zma, ZmaConfig
from .zones import Zones, ZonesConfig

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

        The configs share no shape past the `StrategyConfig` base - 22 fields
        on `inventory_skew` to 37 on `origins`, and only the framework's own
        are common to every rule. A caller assembling one passes what it knows
        and filters by this rather than by a count: a count here goes stale the
        next time a rule lands, and a stale one reads as a measurement.
        """
        return frozenset(getattr(self.config, "__struct_fields__", ()))


#: **Order is deployment order, not alphabetical.** Named rather than numbered
#: below, because positions move every time a rule is added.
#:
#: All rules are listed because they exist. `desks.unfed()` derives which
#: cannot be built, and `node/desks.py` drops one it cannot feed and says so
#: rather than quietly running a smaller book.
LEAVES: tuple[Leaf, ...] = (
    # 3m and 5m by the operator's choice, as `zones`. Its 3 ATR stop keeps Deriv's
    # commission near a third of `zones`' share of the risk.
    Leaf(rule="bands", strategy=Bands, config=BandsConfig, tag="BND", clocks=("3m", "5m")),
    # 3m only, by the operator's choice; FX there pays about 1R of Deriv commission a
    # trade, which the exit lines show per trade.
    Leaf(
        rule="zones",
        strategy=Zones,
        config=ZonesConfig,
        tag="ZON",
        clocks=("3m",),
    ),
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
    # **Feedable, correct, and unmeasured.** Listing makes a rule nameable in
    # `TRADING_STRATEGIES`, which a measurement needs; it does not put it in
    # the book - `desks.rules()` defaults to `("zones",)`. Promote on a
    # measurement against its own controls, not a backtest curve.
    Leaf(
        rule="macd_pullback",
        strategy=MACDPullback,
        config=MACDPullbackConfig,
        tag="MCD",
        clocks=("1m", "3m"),
    ),
    Leaf(rule="rsi", strategy=RSI, config=RSIConfig, tag="RSI"),
    Leaf(rule="sma_cross", strategy=SMACross, config=SMACrossConfig, tag="SMA"),
    Leaf(rule="acceleration", strategy=Acceleration, config=AccelerationConfig, tag="ACC"),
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
        clocks=("3m",),
    ),
    Leaf(
        rule="conformal_binary",
        strategy=ConformalBinary,
        config=ConformalBinaryConfig,
        tag="CNB",
        clocks=("1m", "3m", "5m"),
    ),
    Leaf(
        rule="impulse_pullback",
        strategy=ImpulsePullback,
        config=ImpulsePullbackConfig,
        tag="IPB",
    ),
    Leaf(rule="crt", strategy=Crt, config=CrtConfig, tag="CRT"),
    Leaf(rule="retest", strategy=Retest, config=RetestConfig, tag="RET"),
    # **Listed and not promoted, on its own measurement.** `docs/tsmom.md`:
    # +12.73 bps a basket-day gross becomes **+8.25 net of the broker's own
    # -20%/-15% a year**, t +1.54, and +1.65 at t +0.29 over the last four
    # years, where buy-and-hold beats it 0.48 to 0.14. It also needs a clock
    # no desk runs. Nameable so a forward record can be taken; not in the book.
    Leaf(rule="tsmom", strategy=Tsmom, config=TsmomConfig, tag="TSM"),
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
    # **Options, which no venue here is configured to carry yet** - the Bybit
    # venue lists LINEAR only. Nameable so a venue with OPTION can run it; no
    # edge has been measured.
    Leaf(
        rule="delta_neutral",
        strategy=DeltaNeutral,
        config=DeltaNeutralConfig,
        tag="DNV",
    ),
    Leaf(rule="gamma_scalp", strategy=GammaScalp, config=GammaScalpConfig, tag="GSC"),
    Leaf(rule="iron_condor", strategy=IronCondor, config=IronCondorConfig, tag="ICN"),
    Leaf(rule="wheel", strategy=Wheel, config=WheelConfig, tag="WHL"),
    Leaf(rule="calendar", strategy=Calendar, config=CalendarConfig, tag="CAL"),
    # It reads quotes, not bars, so 1h is the cheapest clock that carries it.
    # **Real markets only: the FX pairs and the metals Deriv lists intraday fixed-payout
    # contracts on.** On the synthetic indices every contract is quoted 1.2 to 3.1 points
    # over its exact fair value (quant-research `research/docs/deriv-synthetic-options.md`),
    # so the rule could never buy there; here fair value rests on an estimated volatility.
    # BTC and ETH list multipliers only, and platinum and palladium daily contracts only.
    Leaf(
        rule="deriv_binary",
        strategy=DerivBinary,
        config=DerivBinaryConfig,
        tag="DVB",
        clocks=("1h",),
        symbols=(
            "frxAUDCAD",
            "frxAUDCHF",
            "frxAUDJPY",
            "frxAUDNZD",
            "frxAUDUSD",
            "frxEURAUD",
            "frxEURCAD",
            "frxEURCHF",
            "frxEURGBP",
            "frxEURJPY",
            "frxEURNZD",
            "frxEURUSD",
            "frxGBPAUD",
            "frxGBPCAD",
            "frxGBPCHF",
            "frxGBPJPY",
            "frxGBPNZD",
            "frxGBPUSD",
            "frxNZDJPY",
            "frxNZDUSD",
            "frxUSDCAD",
            "frxUSDCHF",
            "frxUSDJPY",
            "frxUSDMXN",
            "frxUSDPLN",
            "frxXAUUSD",
            "frxXAGUSD",
        ),
    ),
    # Unmeasured; `quant-research` `research/docs/zma-strategy-prereg.md` promotes it.
    Leaf(rule="zma", strategy=Zma, config=ZmaConfig, tag="ZMA"),
    # **The forward crypto book's NFI legs**, `quant-research`
    # `research/docs/crypto-book-fwd-prereg.md`: Binance spot 5m, long only. On any
    # other clock `_nfi.start` refuses the bar and stops the desk.
    # Long spot, short perp on a Bybit `-SPOT` symbol; reads no bars, so one desk a coin.
    # `quant-research` `research/docs/funding-carry-prereg.md` is what promotes it.
    Leaf(rule="carry", strategy=Carry, config=CarryConfig, tag="CRY", legs=carry_legs),
    Leaf(rule="nfi_v2", strategy=NfiV2, config=NfiV2Config, tag="NV2", clocks=("5m",)),
    Leaf(rule="nfi_v3", strategy=NfiV3, config=NfiV3Config, tag="NV3", clocks=("5m",)),
    Leaf(rule="nfi_v6", strategy=NfiV6, config=NfiV6Config, tag="NV6", clocks=("5m",)),
    # One desk per spot venue, on BTCUSDT, which scans the screened small coins itself:
    # narrow it with `TRADING_SYMBOLS_FOR_ROOM_<VENUE>`. A desk on another symbol stops.
    Leaf(rule="room", strategy=Room, config=RoomConfig, tag="ROM", clocks=("1h",)),
    # Unmeasured, and not in the book `desks.rules()` runs by default.
    Leaf(rule="knn_vote", strategy=KNNVote, config=KNNVoteConfig, tag="KNN", clocks=("5m",)),
)

#: By name, for the lookup every caller does.
BY_RULE: dict[str, Leaf] = {leaf.rule: leaf for leaf in LEAVES}

#: The names, in table order. `node/desks.py` validates `TRADING_STRATEGIES`
#: against this and names the whole set in its refusal.
RULES: tuple[str, ...] = tuple(BY_RULE)

__all__ = ["BY_RULE", "LEAVES", "RULES", "Leaf"]
