"""Corporate-action detection from the broker's daily instruments dump.

A split or a bonus changes a symbol's price scale overnight. Nothing else in the engine
notices: the recorded average price, the protective stop and the target stay on the old
scale, and the opening-range and ATR history become discontinuous across the ex-date, so
every R multiple computed afterwards is wrong.

The check compares the scale of each symbol in the broker's instruments dump against the
scale this engine last recorded for it:

- a price that moved by more than SCALE_CHANGE_TOLERANCE between two sessions is not an
  ordinary move (NSE cash equities are banded well inside it, so a single session cannot
  get there without a corporate action), and
- a changed lot size is a contract change whatever the price did.

Both are reported as a scale change: the symbol is skipped for the session and any open
position in it is flattened. This is a guard, never an adjustment - it does not rewrite a
price, a quantity or a history.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger("apex3.corporate_actions")

# A one-session move larger than this cannot be ordinary trading on a banded NSE cash
# equity; a split or a bonus is the only thing that moves a price scale like that.
SCALE_CHANGE_TOLERANCE = 0.25

BASELINE_FILENAME = "corporate_actions_baseline.json"


@dataclass(frozen=True)
class ScaleChange:
    """One symbol whose price or lot scale changed between two snapshots."""

    symbol: str
    kind: str  # "PRICE_SCALE" | "LOT_SCALE"
    previous: float
    current: float
    ratio: float

    def describe(self) -> str:
        if self.kind == "LOT_SCALE":
            return f"lot size changed from {self.previous:g} to {self.current:g}"
        return f"price scale changed from {self.previous:g} to {self.current:g} (ratio {self.ratio:.4f})"


def snapshot_from_dump(dump: dict, symbols: Optional[Iterable[str]] = None) -> dict[str, dict]:
    """Reduce a Kite instruments dump to {symbol: {last_price, lot_size}} for the given symbols."""
    wanted = {str(s).upper() for s in symbols} if symbols is not None else None
    snapshot: dict[str, dict] = {}
    for symbol, row in (dump or {}).items():
        if not isinstance(row, dict):
            continue
        key = str(symbol).upper()
        if wanted is not None and key not in wanted:
            continue
        try:
            last_price = float(row.get("last_price", 0.0) or 0.0)
        except (TypeError, ValueError):
            last_price = 0.0
        try:
            lot_size = int(row.get("lot_size", 0) or 0)
        except (TypeError, ValueError):
            lot_size = 0
        if last_price <= 0.0 and lot_size <= 0:
            continue
        snapshot[key] = {"last_price": last_price, "lot_size": lot_size}
    return snapshot


def detect_scale_changes(baseline: dict, current: dict) -> list[ScaleChange]:
    """Compare two snapshots and return every symbol whose scale changed."""
    changes: list[ScaleChange] = []
    for symbol, now_row in (current or {}).items():
        before = (baseline or {}).get(symbol)
        if not before:
            # No previous session to compare against: nothing can be claimed about it.
            continue
        prev_px = float(before.get("last_price", 0.0) or 0.0)
        cur_px = float(now_row.get("last_price", 0.0) or 0.0)
        prev_lot = int(before.get("lot_size", 0) or 0)
        cur_lot = int(now_row.get("lot_size", 0) or 0)
        if prev_lot > 0 and cur_lot > 0 and prev_lot != cur_lot:
            changes.append(ScaleChange(symbol, "LOT_SCALE", float(prev_lot), float(cur_lot), 1.0))
            continue
        if prev_px > 0.0 and cur_px > 0.0:
            ratio = cur_px / prev_px
            if abs(ratio - 1.0) > SCALE_CHANGE_TOLERANCE:
                changes.append(ScaleChange(symbol, "PRICE_SCALE", prev_px, cur_px, ratio))
    return changes


def load_baseline(path: str | Path) -> dict:
    """Read the last recorded snapshot. A missing or unreadable file means no baseline."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.warning("Could not read the corporate-action baseline %s: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def write_baseline(path: str | Path, snapshot: dict) -> None:
    """Record today's snapshot so the next session can be compared against it."""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(snapshot, indent=2, sort_keys=True), encoding="utf-8")
    except Exception as exc:
        logger.warning("Could not write the corporate-action baseline %s: %s", target, exc)


def default_baseline_path(journal_path: Optional[str] = None) -> Path:
    """Baseline beside the journal, so every working directory sees the same file."""
    override = os.environ.get("APEX3_CORPORATE_ACTIONS_PATH", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    base = Path(journal_path or os.environ.get("APEX3_JOURNAL_PATH", "apex3_journal.db"))
    return base.expanduser().resolve().parent / BASELINE_FILENAME
