"""
Simple Market Making Strategy with Linear Inventory Skewing
=============================================================

A beginner-friendly market maker that automatically manages inventory risk
using a simple linear skewing formula.

"""

from collections import Counter
from datetime import timedelta
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.data import OrderBookDeltas
from nautilus_trader.model.enums import BookType, OrderSide
from nautilus_trader.model.events import OrderCanceled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.trading.strategy import Strategy

from .._record import guarded
from ._quoting import Quote, Quoter, close_all, fee_spread, on_grid, top

# ==============================================================================
# CONFIGURATION
# ==============================================================================


#: The most either side may be tightened, as a fraction of the half-spread.
#: At 0.5 the reducing side quotes at half its usual distance from the mid.
MAX_SKEW = Decimal("0.5")


class InventorySkewConfig(StrategyConfig, frozen=True):
    """
    Configuration for the Maker strategy.

    Parameters
    ----------
    instrument_id : InstrumentId
        The instrument to trade (e.g., "BTC-USD.COINBASE")
    trade_size : Decimal
        Size of each order (e.g., Decimal("0.1") for 0.1 BTC)
    spread_pct : Decimal, default Decimal("0.01")
        Total bid-ask spread as decimal (0.01 = 1% total, 0.5% each side)
    inventory_threshold : Decimal, default Decimal("5.0")
        Position, in quantity units, at which skewing reaches its maximum
        (50% tightening). A scale, not a limit.
    max_inventory : Decimal | None, default None
        Quantity units. A side is not quoted if a full fill would take
        |position| past it. None means `inventory_threshold + trade_size`.
    quote_interval_seconds : int, default 30
        How often to refresh quotes in seconds
    close_positions_on_stop : bool, default True
        Whether to close all positions when strategy stops

    Examples
    --------
    >>> config = InventorySkewConfig(
    ...     instrument_id=InstrumentId.from_str("BTC-USD.COINBASE"),
    ...     trade_size=Decimal("0.1"),
    ...     spread_pct=Decimal("0.01"),  # 1% total spread
    ...     inventory_threshold=Decimal("5.0"),  # Max 5 BTC position
    ... )
    """

    instrument_id: InstrumentId
    trade_size: Decimal
    spread_pct: Decimal = Decimal("0.01")
    inventory_threshold: Decimal = Decimal("5.0")
    max_inventory: Decimal | None = None
    quote_interval_seconds: int = 30
    #: Maker fee per side, a fraction of price. 0.0002 is Bybit's VIP 0 perpetual
    #: rate ("Bybit Trading Fee Structure", updated 2026-12-07); spot is 0.001.
    maker_fee: float = 0.0002
    #: Added to `2 * maker_fee` to give the narrowest bid-to-ask distance, a fraction.
    fee_margin: float = 0.0
    #: Seconds without a book update before quotes are withdrawn: a break, not a widening.
    stale_book_seconds: float = 30.0
    close_positions_on_stop: bool = True


# ==============================================================================
# STRATEGY
# ==============================================================================


class InventorySkew(Strategy):
    """
    A time-based market making strategy with simple linear inventory skewing.

    Overview
    --------
    This strategy:
    1. Places buy and sell orders around the market mid price
    2. Refreshes quotes on a timer (not on every market update)
    3. Tightens one side when inventory builds up (risk management)
    4. Uses a simple linear formula for easy-to-understand skewing

    Skewing Logic (SIMPLIFIED)
    ---------------------------
    skew = (current_position / threshold) * 50%

    - Position at 0% → No skewing (balanced spreads)
    - Position at 50% → 25% skewing (gentle tightening)
    - Position at 100% → 50% skewing (maximum tightening)

    When LONG: Tightens the ASK (sell) side to encourage selling
    When SHORT: Tightens the BID (buy) side to encourage buying

    Example
    -------
    Normal (no position):
      Buy: $99.50 (-0.5%) | Mid: $100 | Sell: $100.50 (+0.5%)

    Long 2.5 BTC (50% of inventory_threshold = 5):
      Buy: $99.50 (-0.5%) | Mid: $100 | Sell: $100.38 (+0.38%)
                                                   ↑ Tightened by 25%
    """

    def __init__(self, config: InventorySkewConfig) -> None:
        super().__init__(config)

        # Store configuration
        self.instrument_id = config.instrument_id
        self.trade_size = config.trade_size
        self.spread_pct = config.spread_pct
        self.inventory_threshold = config.inventory_threshold
        self.quote_interval_seconds = config.quote_interval_seconds
        self.close_positions_on_stop = config.close_positions_on_stop

        self.max_inventory = (
            config.max_inventory
            if config.max_inventory is not None
            else config.inventory_threshold + config.trade_size
        )

        # Initialize state
        self.instrument: Instrument | None = None
        self._book: OrderBook | None = None
        self._quoter: Quoter | None = None
        self._current_mid: Decimal | None = None
        self.counts: Counter[str] = Counter()

    # ==========================================================================
    # LIFECYCLE METHODS
    # ==========================================================================

    def on_start(self) -> None:
        """Initialize strategy when it starts."""
        # Get instrument details
        self.instrument = self.cache.instrument(self.instrument_id)
        if self.instrument is None:
            self.log.error(f"Could not find instrument {self.instrument_id}")
            self.stop()
            return

        # Create order book to track market prices
        self._book = OrderBook(
            instrument_id=self.instrument.id,
            book_type=BookType.L2_MBP,
        )
        self._quoter = Quoter(self, self.instrument, self.trade_size, self.max_inventory)

        # Subscribe to order book updates
        self.subscribe_order_book_deltas(
            instrument_id=self.instrument.id,
            book_type=BookType.L2_MBP,
            depth=50,
        )

        # Set up timer for periodic quote refresh
        self.clock.set_timer(
            name="quote_timer",
            interval=timedelta(seconds=self.quote_interval_seconds),
            callback=self._on_quote_timer,
        )

        self.log.info(
            f"Market Maker started | "
            f"Spread: {self.spread_pct * 100:.2f}% | "
            f"Full skew at: {self.inventory_threshold} | "
            f"Limit: {self.max_inventory} | "
            f"Refresh: {self.quote_interval_seconds}s"
        )

    @guarded
    def on_order_book_deltas(self, deltas: OrderBookDeltas) -> None:
        """
        Process order book updates.

        Note: We only use this to track the mid price.
        We don't requote here - that happens on the timer.
        """
        if not self._book:
            return

        # Update our local order book
        self._book.apply_deltas(deltas)
        if self._quoter is not None:
            self._quoter.saw_book(deltas.ts_init)

        # Calculate current mid price
        bid = self._book.best_bid_price()
        ask = self._book.best_ask_price()

        if bid and ask:
            self._current_mid = Decimal((bid + ask) / 2)

    @guarded
    def on_order_canceled(self, event: OrderCanceled) -> None:
        order = self.cache.order(event.client_order_id)
        if self._quoter is not None and order is not None:
            self._quoter.on_canceled(order.side)

    def on_stop(self) -> None:
        """Clean up when strategy stops."""
        if "quote_timer" in self.clock.timer_names:
            self.clock.cancel_timer("quote_timer")
        self.cancel_all_orders(self.instrument_id)

        if self.close_positions_on_stop:
            close_all(self, self.instrument_id)

        self.log.info("Market Maker stopped")

    # ==========================================================================
    # TIMER CALLBACK
    # ==========================================================================

    @guarded
    def _on_quote_timer(self, event) -> None:  # noqa: ARG002
        """Refresh quotes. The Quoter replaces a side only once its cancel is confirmed."""
        if not self._current_mid or not self.instrument:
            self.counts["no_book"] += 1
            self.log.warning("Cannot quote - no mid price available")
            return
        stale = self.config.stale_book_seconds
        if self._quoter is not None and self._quoter.stale(self.clock.timestamp_ns(), stale):
            self.counts["stale_book"] += 1
            self.log.warning(f"withdrawing: no book update in {stale}s")
            self._quoter.withdraw()
            return

        self._place_orders()

    # ==========================================================================
    # CORE LOGIC
    # ==========================================================================

    def _place_orders(self) -> None:
        """
        Place buy and sell orders with simple linear skewing.

        Algorithm:
        1. Get current position
        2. Calculate skew percentage (0% to 50%)
        3. Apply skew to tighten one side
        4. Place orders on the tick grid, within `max_inventory`
        """
        # Step 1: Get current position
        position = self._get_position()

        # Step 2: Calculate skew amount (as fraction of half-spread)
        skew_fraction = self._calculate_skew(position)

        # Step 3: Start with symmetric spreads
        half_spread = self.spread_pct / Decimal(2)
        bid_spread = half_spread
        ask_spread = half_spread

        # Apply skew by reducing one side
        if position > 0:  # Long position → tighten ask to sell
            reduction = half_spread * skew_fraction
            ask_spread -= reduction
        elif position < 0:  # Short position → tighten bid to buy
            reduction = half_spread * skew_fraction
            bid_spread -= reduction

        # Safety check: spreads can't be negative
        bid_spread = max(bid_spread, Decimal("0"))
        ask_spread = max(ask_spread, Decimal("0"))

        # Step 4: Calculate final prices
        buy_price = self._current_mid * (Decimal(1) - bid_spread)
        sell_price = self._current_mid * (Decimal(1) + ask_spread)

        # Step 5: Snap to the grid and hand to the Quoter, which enforces the limit
        if self._quoter is None or self._book is None or self.instrument is None:
            return
        at = top(self._book)
        if at is None:
            self.counts["no_book"] += 1
            self.log.info("not quoting: the book is one-sided or crossed")
            self._quoter.withdraw()
            return
        quote = on_grid(
            Quote(float(buy_price), float(sell_price)),
            float(self.instrument.price_increment),
            at,
            fee_spread(self._quoter.fee(self.config.maker_fee), self.config.fee_margin),
        )
        bid_ok = self._quoter.allowed(OrderSide.BUY)
        ask_ok = self._quoter.allowed(OrderSide.SELL)
        if not bid_ok:
            self.counts["bid_at_limit"] += 1
        if not ask_ok:
            self.counts["ask_at_limit"] += 1
        self.counts["quoted"] += 1
        self.log.info(
            f"quote {quote.bid if bid_ok else None} / {quote.ask if ask_ok else None} | "
            f"mid {self._current_mid} position {position} skew {skew_fraction:.3f} | "
            f"spreads {bid_spread:.5f} / {ask_spread:.5f} | limit {self.max_inventory}"
        )
        self._quoter.place(quote)

    # ==========================================================================
    # SKEW CALCULATION (SIMPLIFIED!)
    # ==========================================================================

    def _calculate_skew(self, position: Decimal) -> Decimal:
        """
        Calculate how much to tighten spreads based on position.

        Simple linear formula:
        - At 0% of max → 0% tightening
        - At 50% of max → 25% tightening
        - At 100% of max → 50% tightening (maximum)

        Parameters
        ----------
        position : Decimal
            Current signed position (positive=long, negative=short)

        Returns
        -------
        Decimal
            Fraction to tighten one side (0.0 to 0.5)

        Examples
        --------
        If position is 2.5 BTC and inventory_threshold is 5 BTC:
        - ratio = 2.5 / 5 = 0.5 (50% of max)
        - skew = 0.5 * 0.5 = 0.25 (tighten by 25%)

        If position is 5.0 BTC and inventory_threshold is 5 BTC:
        - ratio = 5.0 / 5 = 1.0 (100% of max)
        - skew = 1.0 * 0.5 = 0.5 (tighten by 50% - maximum!)
        """
        if self.inventory_threshold == 0:
            return Decimal(0)

        # How close are we to our max position?
        position_ratio = abs(position) / self.inventory_threshold

        # Linear scaling: the closer to max position, the more we skew
        skew_amount = position_ratio * MAX_SKEW

        # Cap at maximum (in case position exceeds our limit)
        return min(skew_amount, MAX_SKEW)

    # ==========================================================================
    # HELPER METHODS
    # ==========================================================================

    def _get_position(self) -> Decimal:
        """This rule's own signed position. `Position.signed_qty` is a float, so
        the sign is taken from the side."""
        held = self.cache.positions_open(instrument_id=self.instrument_id, strategy_id=self.id)
        return sum((p.quantity.as_decimal() * (1 if p.is_long else -1) for p in held), Decimal(0))
