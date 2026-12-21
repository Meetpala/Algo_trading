"""Small diagnostics helpers shared by the engine, the brokers and the scripts."""
from __future__ import annotations

import logging

logger = logging.getLogger("apex3.diagnostics")


def swallow(exc: BaseException, where: str) -> None:
    """Log an exception that was deliberately swallowed, with where it happened.

    Every `except Exception: pass` in this codebase was a silent hole: the failure happened,
    the trading path continued, and nothing was written down. This keeps the same behaviour
    (the caller still continues) while leaving a trace that can be read at 09:20.
    """
    logger.warning("SWALLOWED_EXCEPTION at %s: %s: %s", where, type(exc).__name__, exc)
