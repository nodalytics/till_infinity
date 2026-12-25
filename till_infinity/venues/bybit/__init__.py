"""Bybit linear perpetuals, for the FX majors and metals it lists beside the coins.

**Two Bybit products exist and only this one is reachable from code.** "Bybit CFD"
(was TradFi/Bybit MT5) carries more instruments - 60+ FX, 20+ indices, 150+ US stocks -
but it is MetaTrader 5 on a separate account and automates through Expert Advisors only,
which is the terminal this repo is already trying to get off. TradFi Perpetuals sit on
the Unified Trading Account and answer the same REST/WS API as the coins.

`TRADING_<VENUE>_PRODUCT=spot` makes a venue spot-only (`BTCUSDT-SPOT.BYBIT`), long only;
`execution.py` is the one change to Nautilus's client, so a spot holding can be sold.
"""

from __future__ import annotations

from .settings import client_configs, data_config, exec_config
from .symbols import feed_of_symbol

BYBIT = "BYBIT"

__all__ = ["BYBIT", "client_configs", "data_config", "exec_config", "feed_of_symbol"]
