"""Metrics table for a trade list, measured against an FD and a buy-and-hold index.

Reads trade-level JSON (either {"trades": [...]} or a bare list), the format the APEX-3
backtest harnesses write: date, symbol, side, qty, entry_time, exit_time, entry_price,
exit_price, gross_pnl, total_charges, net_pnl.

Reports, for the full period, the last 1 year, and each walk-forward window:
total return, CAGR, the FD return for the same period, excess over FD, max drawdown,
Sharpe, Sortino, trades, trades per month, win rate, profit factor, exposure, and the
index buy-and-hold return when an index CSV is supplied.

    python scripts/backtest_metrics.py --trades full_1year_trades.json --capital 15000 \
        --index-csv data/5m/NIFTY_50.csv --windows 3

Nothing here touches a broker or the network. Every assumption is printed with the table.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

TRADING_MINUTES_PER_SESSION = 375  # 09:15-15:30 IST
TRADING_DAYS_PER_YEAR = 252


# --------------------------------------------------------------------------- io
def load_trades(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    trades = raw.get("trades") if isinstance(raw, dict) else raw
    if not isinstance(trades, list):
        raise SystemExit(f"{path}: expected a list of trades or an object with a 'trades' list")

    out: list[dict[str, Any]] = []
    for t in trades:
        if not isinstance(t, dict) or "date" not in t:
            continue
        net = t.get("net_pnl")
        if net is None:
            gross = float(t.get("gross_pnl") or 0.0)
            charges = t.get("total_charges")
            if charges is None and isinstance(t.get("charges"), dict):
                charges = t["charges"].get("total_charges", 0.0)
            net = gross - float(charges or 0.0)
        out.append(
            {
                "date": _as_date(t["date"]),
                "net_pnl": float(net),
                "gross_pnl": float(t.get("gross_pnl") or 0.0),
                "charges": float(t.get("total_charges") or (t.get("charges") or {}).get("total_charges") or 0.0),
                "entry_time": str(t.get("entry_time") or ""),
                "exit_time": str(t.get("exit_time") or ""),
                "symbol": str(t.get("symbol") or ""),
            }
        )
    out.sort(key=lambda r: r["date"])
    return out


def _as_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value)[:10]
    return datetime.strptime(text, "%Y-%m-%d").date()


def load_index_closes(path: Path) -> list[tuple[date, float]]:
    """Read a daily index CSV (Datetime,Close) or any CSV with a date-ish and close column."""
    import csv

    rows: list[tuple[date, float]] = []
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        fields = {f.lower(): f for f in (reader.fieldnames or [])}
        date_key = next((fields[k] for k in ("datetime", "timestamp", "date") if k in fields), None)
        close_key = next((fields[k] for k in ("close", "adj close", "adj_close") if k in fields), None)
        if not date_key or not close_key:
            raise SystemExit(f"{path}: need a date column and a close column")
        for row in reader:
            try:
                rows.append((_as_date(str(row[date_key])[:10]), float(row[close_key])))
            except (TypeError, ValueError):
                continue
    rows.sort(key=lambda r: r[0])
    return rows


# ---------------------------------------------------------------------- metrics
@dataclass
class WindowMetrics:
    label: str
    start: date
    end: date
    days: int
    starting_capital: float
    ending_capital: float
    trades: int
    wins: int
    losses: int
    gross_pnl: float
    charges: float
    net_pnl: float
    max_drawdown_pct: float
    sharpe: float
    sortino: float
    exposure_pct: float
    fd_return_pct: float
    index_return_pct: float | None
    extras: dict[str, Any] = field(default_factory=dict)

    @property
    def total_return_pct(self) -> float:
        return (self.ending_capital / self.starting_capital - 1.0) * 100.0

    @property
    def cagr_pct(self) -> float:
        if self.days <= 0 or self.starting_capital <= 0:
            return 0.0
        years = self.days / 365.25
        if years <= 0:
            return 0.0
        ratio = self.ending_capital / self.starting_capital
        if ratio <= 0:
            return -100.0
        return ((ratio ** (1.0 / years)) - 1.0) * 100.0

    @property
    def excess_over_fd_pp(self) -> float:
        return self.total_return_pct - self.fd_return_pct

    @property
    def trades_per_month(self) -> float:
        if self.days <= 0:
            return 0.0
        return self.trades / (self.days / 30.44)

    @property
    def win_rate_pct(self) -> float:
        return (self.wins / self.trades * 100.0) if self.trades else 0.0

    @property
    def profit_factor(self) -> float:
        gross_win = sum(w for w in self.extras.get("net_by_trade", []) if w > 0)
        gross_loss = -sum(w for w in self.extras.get("net_by_trade", []) if w < 0)
        if gross_loss <= 0:
            return float("inf") if gross_win > 0 else 0.0
        return gross_win / gross_loss


def _weekdays(start: date, end: date) -> list[date]:
    days = []
    d = start
    while d <= end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _minutes_between(entry: str, exit: str) -> float:
    try:
        eh, em = (int(x) for x in entry.split(":")[:2])
        xh, xm = (int(x) for x in exit.split(":")[:2])
    except (ValueError, AttributeError):
        return 0.0
    return max(0.0, (xh * 60 + xm) - (eh * 60 + em))


def compute_window(
    label: str,
    trades: list[dict[str, Any]],
    start: date,
    end: date,
    starting_capital: float,
    fd_rate_pct: float,
    index_closes: list[tuple[date, float]] | None,
) -> WindowMetrics:
    in_window = [t for t in trades if start <= t["date"] <= end]
    days = max(1, (end - start).days + 1)

    net_by_trade = [t["net_pnl"] for t in in_window]
    net_pnl = sum(net_by_trade)
    ending = starting_capital + net_pnl

    # Daily equity: carry the balance forward, add each day's realised P&L.
    by_day: dict[date, float] = {}
    for t in in_window:
        by_day[t["date"]] = by_day.get(t["date"], 0.0) + t["net_pnl"]
    equity = starting_capital
    peak = equity
    max_dd = 0.0
    daily_returns: list[float] = []
    for d in _weekdays(start, end):
        before = equity
        equity += by_day.get(d, 0.0)
        if before > 0:
            daily_returns.append((equity - before) / before)
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100.0)

    mean_r = statistics.fmean(daily_returns) if daily_returns else 0.0
    sd = statistics.pstdev(daily_returns) if len(daily_returns) > 1 else 0.0
    sharpe = (mean_r / sd * math.sqrt(TRADING_DAYS_PER_YEAR)) if sd > 0 else 0.0
    downside = [r for r in daily_returns if r < 0]
    dsd = statistics.pstdev(downside) if len(downside) > 1 else 0.0
    sortino = (mean_r / dsd * math.sqrt(TRADING_DAYS_PER_YEAR)) if dsd > 0 else 0.0

    held_minutes = sum(_minutes_between(t["entry_time"], t["exit_time"]) for t in in_window)
    sessions = max(1, len(_weekdays(start, end)))
    exposure = held_minutes / (sessions * TRADING_MINUTES_PER_SESSION) * 100.0

    fd_return = ((1.0 + fd_rate_pct / 100.0) ** (days / 365.25) - 1.0) * 100.0

    index_return: float | None = None
    if index_closes:
        # Buy at the last close on/before the window opens (or the first one after it),
        # sell at the last close on/before the window closes.
        start_close = next((c for d, c in reversed(index_closes) if d <= start), None)
        if start_close is None:
            start_close = next((c for d, c in index_closes if d >= start), None)
        end_close = next((c for d, c in reversed(index_closes) if d <= end), None)
        if start_close and end_close and start_close > 0:
            index_return = (end_close / start_close - 1.0) * 100.0

    wins = sum(1 for x in net_by_trade if x > 0)
    losses = sum(1 for x in net_by_trade if x < 0)

    return WindowMetrics(
        label=label,
        start=start,
        end=end,
        days=days,
        starting_capital=starting_capital,
        ending_capital=ending,
        trades=len(in_window),
        wins=wins,
        losses=losses,
        gross_pnl=sum(t["gross_pnl"] for t in in_window),
        charges=sum(t["charges"] for t in in_window),
        net_pnl=net_pnl,
        max_drawdown_pct=max_dd,
        sharpe=sharpe,
        sortino=sortino,
        exposure_pct=exposure,
        fd_return_pct=fd_return,
        index_return_pct=index_return,
        extras={"net_by_trade": net_by_trade},
    )


def build_windows(trades: list[dict[str, Any]], capital: float, fd_rate: float, n_windows: int,
                  index_closes: list[tuple[date, float]] | None) -> list[WindowMetrics]:
    if not trades:
        return []
    first, last = trades[0]["date"], trades[-1]["date"]
    windows: list[WindowMetrics] = []

    windows.append(compute_window("Full period", trades, first, last, capital, fd_rate, index_closes))

    one_year_start = max(first, last - timedelta(days=365))
    windows.append(
        compute_window("Last 1 year", trades, one_year_start, last, capital, fd_rate, index_closes)
    )

    if n_windows >= 2:
        span = (last - first).days + 1
        step = max(1, span // n_windows)
        for i in range(n_windows):
            w_start = first + timedelta(days=i * step)
            w_end = last if i == n_windows - 1 else first + timedelta(days=(i + 1) * step - 1)
            if w_start > last:
                break
            # Capital compounds: each window starts with what the previous one ended with.
            prior_net = sum(t["net_pnl"] for t in trades if t["date"] < w_start)
            windows.append(
                compute_window(
                    f"Window {i + 1} ({w_start.isoformat()} to {w_end.isoformat()})",
                    trades,
                    w_start,
                    w_end,
                    capital + prior_net,
                    fd_rate,
                    index_closes,
                )
            )
    return windows


# ----------------------------------------------------------------------- report
def _fmt_pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:+.2f}%"


def to_markdown(windows: list[WindowMetrics], assumptions: dict[str, Any]) -> str:
    rows: list[tuple[str, list[str]]] = [
        ("Period", [f"{w.start.isoformat()} to {w.end.isoformat()}" for w in windows]),
        ("Calendar days", [f"{w.days}" for w in windows]),
        ("Starting capital", [f"{w.starting_capital:,.2f}" for w in windows]),
        ("Ending capital", [f"{w.ending_capital:,.2f}" for w in windows]),
        ("Total return", [_fmt_pct(w.total_return_pct) for w in windows]),
        ("CAGR", [_fmt_pct(w.cagr_pct) for w in windows]),
        ("FD return, same period", [_fmt_pct(w.fd_return_pct) for w in windows]),
        ("Excess over FD", [_fmt_pct(w.excess_over_fd_pp) for w in windows]),
        ("Index buy and hold", [_fmt_pct(w.index_return_pct) for w in windows]),
        ("Max drawdown", [f"{w.max_drawdown_pct:.2f}%" for w in windows]),
        ("Sharpe", [f"{w.sharpe:.2f}" for w in windows]),
        ("Sortino", [f"{w.sortino:.2f}" for w in windows]),
        ("Trades", [f"{w.trades}" for w in windows]),
        ("Trades per month", [f"{w.trades_per_month:.2f}" for w in windows]),
        ("Win rate", [f"{w.win_rate_pct:.1f}%" for w in windows]),
        ("Profit factor", [("inf" if w.profit_factor == float("inf") else f"{w.profit_factor:.2f}") for w in windows]),
        ("Exposure", [f"{w.exposure_pct:.2f}%" for w in windows]),
        ("Gross P&L", [f"{w.gross_pnl:,.2f}" for w in windows]),
        ("Charges", [f"{w.charges:,.2f}" for w in windows]),
        ("Net P&L", [f"{w.net_pnl:,.2f}" for w in windows]),
    ]

    header = "| Metric | " + " | ".join(w.label for w in windows) + " |"
    divider = "|---" * (len(windows) + 1) + "|"
    lines = [header, divider]
    for name, values in rows:
        lines.append("| " + name + " | " + " | ".join(values) + " |")

    assumptions_block = "\n".join(f"- {k}: {v}" for k, v in assumptions.items())
    return "\n".join(lines) + "\n\nAssumptions\n" + assumptions_block + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Metrics table vs FD and index, from a trade list.")
    parser.add_argument("--trades", required=True, help="trade-level JSON file")
    parser.add_argument("--capital", type=float, default=None, help="starting capital (default: config starting_capital)")
    parser.add_argument("--fd-rate", type=float, default=None, help="FD rate %% p.a. (default: config benchmarks.fd_rate_pct)")
    parser.add_argument("--index-csv", default="", help="daily index CSV for buy-and-hold comparison")
    parser.add_argument("--windows", type=int, default=3, help="walk-forward windows to slice (default 3, 0 disables)")
    parser.add_argument("--slippage-pct", type=float, default=None, help="slippage per side %% already included in the trades")
    parser.add_argument("--label", default="", help="free-text label for the report")
    parser.add_argument("--out", default="", help="write the markdown table here as well as printing it")
    args = parser.parse_args()

    trades_path = Path(args.trades)
    if not trades_path.is_file():
        raise SystemExit(f"{trades_path} not found")

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from apex3.config import load_config

    cfg = load_config()
    capital = args.capital if args.capital is not None else float(cfg.paper_starting_capital)
    fd_rate = args.fd_rate if args.fd_rate is not None else float(cfg.benchmarks.fd_rate_pct)
    slippage = args.slippage_pct if args.slippage_pct is not None else float(cfg.costs.slippage_per_side_pct)

    trades = load_trades(trades_path)
    if not trades:
        raise SystemExit(f"{trades_path}: no usable trades")

    index_closes = None
    if args.index_csv:
        index_path = Path(args.index_csv)
        if not index_path.is_file():
            raise SystemExit(f"{args.index_csv} not found")
        index_closes = load_index_closes(index_path)

    windows = build_windows(trades, capital, fd_rate, args.windows, index_closes)
    assumptions = {
        "source": str(trades_path) + (f" ({args.label})" if args.label else ""),
        "starting capital": f"{capital:,.2f}",
        "FD rate": f"{fd_rate:.2f}% p.a., compounded over the window",
        "charges": "as recorded per trade (Zerodha brokerage, STT, exchange, SEBI, GST, stamp duty)",
        "slippage": f"{slippage:.2f}% per side (must already be inside the trade prices)",
        "index": (args.index_csv or "not supplied - index column shows n/a"),
        "drawdown/Sharpe": "computed on weekday daily equity, realised P&L only",
        "exposure": f"sum of holding time / (weekdays x {TRADING_MINUTES_PER_SESSION} minutes)",
    }
    markdown = to_markdown(windows, assumptions)
    print(markdown)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")
        sidecar = out_path.with_suffix(".json")
        sidecar.write_text(
            json.dumps(
                {
                    "assumptions": assumptions,
                    "windows": [
                        {
                            "label": w.label,
                            "start": w.start.isoformat(),
                            "end": w.end.isoformat(),
                            "days": w.days,
                            "starting_capital": w.starting_capital,
                            "ending_capital": w.ending_capital,
                            "total_return_pct": w.total_return_pct,
                            "cagr_pct": w.cagr_pct,
                            "fd_return_pct": w.fd_return_pct,
                            "excess_over_fd_pp": w.excess_over_fd_pp,
                            "index_return_pct": w.index_return_pct,
                            "max_drawdown_pct": w.max_drawdown_pct,
                            "sharpe": w.sharpe,
                            "sortino": w.sortino,
                            "trades": w.trades,
                            "trades_per_month": w.trades_per_month,
                            "win_rate_pct": w.win_rate_pct,
                            "profit_factor": w.profit_factor,
                            "exposure_pct": w.exposure_pct,
                            "gross_pnl": w.gross_pnl,
                            "charges": w.charges,
                            "net_pnl": w.net_pnl,
                        }
                        for w in windows
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"Wrote {out_path} and {sidecar}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
