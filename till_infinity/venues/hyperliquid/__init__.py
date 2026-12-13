"""Hyperliquid, for its perpetuals - including the HIP-3 markets.

**`PERP_HIP3` is the interesting half.** Builder-deployed markets are where non-crypto
perpetuals live on this venue, so it is the one DEX on the list that could quote an
equity or an FX pair rather than only coins. What is actually listed has to be read
from the venue, not assumed, so nothing here names an instrument.
"""

from __future__ import annotations

from .settings import client_configs, data_config, exec_config
from .symbols import feed_of_symbol

HYPERLIQUID = "HYPERLIQUID"

__all__ = ["HYPERLIQUID", "client_configs", "data_config", "exec_config", "feed_of_symbol"]
