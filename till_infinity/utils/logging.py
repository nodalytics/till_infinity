"""The logger a module asks for, and nothing else.

`logging.getLogger` with one default: a module that passes no name gets
`till_infinity` rather than the root logger, so a library consumer can silence
this project without silencing itself.

**There used to be configuration here** - a rich console, a JSON formatter, a
rotating file handler, a noisy-logger muter and a `TILL_LOG_LEVEL` that chose
between them. None of it had a caller: the CLI that configured logging left,
and the desk runs under Nautilus, which builds its own logger from
`LoggingConfig` and hands each strategy a `self.log`. Seventeen modules import
`get_logger`; nothing imported the rest, and `docs/logging.md` had said so for
long enough that `TILL_LOG_LEVEL` was a documented variable configuring
nothing.
"""

from __future__ import annotations

import logging


def get_logger(name: str | None = None) -> logging.Logger:
    """The logger for a module - ``get_logger(__name__)``."""
    return logging.getLogger(name if name else "till_infinity")


__all__ = ["get_logger"]
