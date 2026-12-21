"""Local clock sanity for APEX-3.

Every session boundary (09:15 / 09:35 / 13:00 / 14:55) and Angel One's TOTP login depend on
the machine clock being right. Exchange feed timestamps are the only trustworthy reference
available to a live engine, so this module compares them against local time and reports the
skew. It never adjusts the clock - it only refuses to trade on a wrong one.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional


@dataclass(frozen=True)
class ClockStatus:
    """Result of comparing exchange timestamps with the local clock."""
    ok: bool
    skew_seconds: float
    samples: int
    reason: str = ""
    totp_at_risk: bool = False

    def describe(self) -> str:
        if self.samples == 0:
            return "clock skew unknown (no exchange timestamps yet)"
        return (
            f"clock skew {self.skew_seconds:+.2f}s from {self.samples} exchange timestamp(s)"
            + (f" - {self.reason}" if self.reason else "")
        )


class ClockGuard:
    """Judges whether the local clock is close enough to the exchange's clock to trade."""

    def __init__(self, max_skew_seconds: float = 5.0, totp_warn_seconds: float = 25.0,
                 min_samples: int = 2) -> None:
        self.max_skew_seconds = float(max_skew_seconds)
        self.totp_warn_seconds = float(totp_warn_seconds)
        self.min_samples = max(1, int(min_samples))

    def observe(self, exchange_timestamps: Iterable[Optional[datetime]], now: datetime) -> ClockStatus:
        """Compare exchange feed timestamps with local time.

        Positive skew means the local clock is ahead of the exchange. With fewer than
        ``min_samples`` usable timestamps the guard does not judge: the quote-freshness
        gate already fails closed when the feed itself is unusable.
        """
        skews: list[float] = []
        for ts in exchange_timestamps:
            if ts is None:
                continue
            try:
                skews.append((now - ts).total_seconds())
            except TypeError:
                # Naive timestamp: treat as local wall clock, which yields no useful skew.
                continue

        if len(skews) < self.min_samples:
            return ClockStatus(
                ok=True,
                skew_seconds=0.0,
                samples=len(skews),
                reason=f"needs {self.min_samples} exchange timestamps to judge",
            )

        skew = float(statistics.median(skews))
        totp_at_risk = abs(skew) >= self.totp_warn_seconds
        if abs(skew) > self.max_skew_seconds:
            reason = (
                f"local clock is {skew:+.2f}s from the exchange (limit {self.max_skew_seconds:.1f}s); "
                "fix NTP before trading"
            )
            if totp_at_risk:
                reason += f" - Angel One TOTP will fail at this skew ({self.totp_warn_seconds:.0f}s)"
            return ClockStatus(ok=False, skew_seconds=skew, samples=len(skews), reason=reason,
                               totp_at_risk=totp_at_risk)

        return ClockStatus(
            ok=True,
            skew_seconds=skew,
            samples=len(skews),
            reason=("Angel One TOTP is at risk" if totp_at_risk else ""),
            totp_at_risk=totp_at_risk,
        )
