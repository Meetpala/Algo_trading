#!/usr/bin/env python3
"""Rank the radar universe on data it was not chosen on.

Usage (from the repository root, after exporting the 5-minute data):

    python scripts/rank_universe_oos.py
    python scripts/rank_universe_oos.py --train-end 2025-06-30
    python scripts/rank_universe_oos.py --data-dir data/5m --out rank_oos.json

Why this exists: the radar list in config.yaml was curated on older history. Any
ranking measured on that same history is a memory test, not a forecast. This
script splits the available data at a date, then runs the strategy on each symbol
over the later window only, and reports what each symbol actually earned there
net of brokerage, STT, exchange charges and slippage, with the number of trades
behind it.

It is deliberately blunt about thin samples. A symbol with four trades is not a
"best stock", it is four trades; the sample-size column says so, and the ranking
is a hypothesis to test forward, not a promise.

Read-only: it reads CSVs and config, runs the same backtest engine the audits use,
and prints or writes a report. It never talks to a broker.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEFAULT_DATA_DIR = "data/5m"
# Trades needed before an expectancy figure is worth anything. Below "thin" the
# number is noise with a decimal point.
USABLE_TRADES = 30
THIN_TRADES = 10


@dataclass
class SymbolResult:
    symbol: str
    trades: int = 0
    wins: int = 0
    gross: float = 0.0
    charges: float = 0.0
    net: float = 0.0
    first_half_expectancy: Optional[float] = None
    second_half_expectancy: Optional[float] = None

    @property
    def expectancy(self) -> float:
        return self.net / self.trades if self.trades else 0.0

    @property
    def win_rate(self) -> float:
        return (100.0 * self.wins / self.trades) if self.trades else 0.0

    @property
    def sample_label(self) -> str:
        if self.trades >= USABLE_TRADES:
            return "usable"
        if self.trades >= THIN_TRADES:
            return "thin"
        return "very thin"

    @property
    def consistent(self) -> Optional[bool]:
        """Do both halves of the out-of-sample window agree on the sign?"""
        if self.first_half_expectancy is None or self.second_half_expectancy is None:
            return None
        return (self.first_half_expectancy > 0) == (self.second_half_expectancy > 0)


@dataclass
class PortfolioResult:
    trades: int = 0
    gross: float = 0.0
    charges: float = 0.0
    net: float = 0.0
    starting_capital: float = 0.0
    ending_capital: float = 0.0
    sessions: int = 0


def _load_benchmark_frame(data_dir: Path, benchmark_symbol: str):
    import pandas as pd

    candidates = [data_dir / "NSEI.csv", data_dir / f"{benchmark_symbol.upper()}.csv"]
    for path in candidates:
        if path.exists():
            frame = pd.read_csv(path)
            frame["Datetime"] = pd.to_datetime(frame["Datetime"])
            return frame.sort_values("Datetime").reset_index(drop=True), path.name
    raise SystemExit(
        f"ERROR: no benchmark file in {data_dir}. Looked for "
        + " and ".join(str(c.name) for c in candidates)
        + ". Run scripts/export_5m_data.py first."
    )


def _trade_metrics(trades: list[dict]) -> tuple[int, int, float, float, float]:
    wins = sum(1 for t in trades if float(t.get("net_pnl", 0.0)) > 0)
    gross = sum(float(t.get("gross_pnl", 0.0)) for t in trades)
    charges = sum(float(t.get("charges", {}).get("total_charges", 0.0)) for t in trades)
    net = sum(float(t.get("net_pnl", 0.0)) for t in trades)
    return len(trades), wins, gross, charges, net


def _expectancy(trades: list[dict]) -> Optional[float]:
    if not trades:
        return None
    return sum(float(t.get("net_pnl", 0.0)) for t in trades) / len(trades)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Out-of-sample ranking of the radar universe.")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help=f"5-minute CSVs (default {DEFAULT_DATA_DIR})")
    parser.add_argument(
        "--train-frac",
        type=float,
        default=0.6,
        help="fraction of the data treated as the period the symbols were chosen on (default 0.6); "
        "the rest is the out-of-sample window",
    )
    parser.add_argument("--train-end", default=None, help="explicit end date of the in-sample period, YYYY-MM-DD")
    parser.add_argument("--capital", type=float, default=None, help="starting capital (default: config paper capital)")
    parser.add_argument("--risk-mode", default="capital_allocated", choices=["capital_allocated", "strict_config", "one_pct_risk"])
    parser.add_argument("--entry-fill", default="next_open", choices=["next_open", "signal_close"])
    parser.add_argument("--slippage-pct", type=float, default=None, help="per-side slippage %%; default from config costs")
    parser.add_argument("--out", default=None, help="write the ranking as JSON to this path")
    args = parser.parse_args(argv)

    from apex3.config import load_config

    config = load_config()
    data_dir = Path(args.data_dir)
    if not data_dir.exists():
        print(f"ERROR: {data_dir} does not exist. Run scripts/export_5m_data.py first.", file=sys.stderr)
        return 1

    universe = list(getattr(config.watchlist, "symbols", []) or [])
    benchmark = str(getattr(config.regime, "benchmark_symbol", "NIFTY 50"))
    capital = float(args.capital if args.capital is not None else getattr(config, "paper_starting_capital", 15000.0))
    fd_rate = float(getattr(config.benchmarks, "fd_rate_pct", 7.0))

    benchmark_frame, benchmark_name = _load_benchmark_frame(data_dir, benchmark)
    all_dates = sorted({d.date() for d in benchmark_frame["Datetime"]})
    if len(all_dates) < 20:
        print(f"ERROR: only {len(all_dates)} sessions in {benchmark_name}; not enough to split.", file=sys.stderr)
        return 1

    if args.train_end:
        train_end = date.fromisoformat(args.train_end)
    else:
        index = max(0, min(len(all_dates) - 1, int(len(all_dates) * args.train_frac)))
        train_end = all_dates[index - 1]
    oos_dates = [d for d in all_dates if d > train_end]
    if len(oos_dates) < 5:
        print(f"ERROR: out-of-sample window is {len(oos_dates)} sessions. Move --train-end earlier.", file=sys.stderr)
        return 1
    oos_start, oos_end = oos_dates[0], oos_dates[-1]
    half_split = oos_dates[len(oos_dates) // 2]

    print("Out-of-sample universe ranking")
    print(f"data: {data_dir} | benchmark: {benchmark_name} | capital: Rs. {capital:,.2f}")
    print(
        f"in-sample (where the radar was chosen): {all_dates[0]} to {train_end} "
        f"({sum(1 for d in all_dates if d <= train_end)} sessions)"
    )
    print(f"out-of-sample (what this ranks): {oos_start} to {oos_end} ({len(oos_dates)} sessions)")
    print("")

    from backtest_engine import run_backtest

    results: list[SymbolResult] = []
    skipped: list[str] = []
    for symbol in universe:
        if not (data_dir / f"{symbol}.csv").exists():
            skipped.append(symbol)
            continue
        try:
            run = run_backtest(
                [symbol],
                risk_mode=args.risk_mode,
                entry_fill=args.entry_fill,
                slippage_pct=args.slippage_pct,
                start_date=oos_start,
                end_date=oos_end,
                data_dir=str(data_dir),
                starting_capital=capital,
                benchmark_symbol=Path(benchmark_name).stem,
                quiet=True,
            )
        except Exception as exc:
            skipped.append(f"{symbol} ({type(exc).__name__})")
            continue
        trades = run.get("trades", [])
        result = SymbolResult(symbol=symbol)
        result.trades, result.wins, result.gross, result.charges, result.net = _trade_metrics(trades)
        first_half = [t for t in trades if date.fromisoformat(str(t["date"])) <= half_split]
        second_half = [t for t in trades if date.fromisoformat(str(t["date"])) > half_split]
        result.first_half_expectancy = _expectancy(first_half)
        result.second_half_expectancy = _expectancy(second_half)
        results.append(result)

    if not results:
        print("ERROR: no symbol had data in the out-of-sample window.", file=sys.stderr)
        return 1

    results.sort(key=lambda r: (r.expectancy, r.net), reverse=True)

    header = f"{'#':>2}  {'symbol':<12}{'trades':>6}{'win%':>7}{'gross':>11}{'charges':>10}{'net':>11}{'net/trade':>11}  {'sample':<10}{'halves':<12}"
    print(header)
    print("-" * len(header))
    for rank, r in enumerate(results, start=1):
        halves = "n/a" if r.consistent is None else ("agree" if r.consistent else "DISAGREE")
        print(
            f"{rank:>2}  {r.symbol:<12}{r.trades:>6}{r.win_rate:>6.1f}%{r.gross:>11,.0f}{r.charges:>10,.0f}"
            f"{r.net:>11,.0f}{r.expectancy:>11,.0f}  {r.sample_label:<10}{halves:<12}"
        )

    print("")
    print("Portfolio over the same window (all symbols, one account, config slot and risk limits):")
    portfolio = PortfolioResult(starting_capital=capital)
    try:
        combined = run_backtest(
            [r.symbol for r in results],
            risk_mode=args.risk_mode,
            entry_fill=args.entry_fill,
            slippage_pct=args.slippage_pct,
            start_date=oos_start,
            end_date=oos_end,
            data_dir=str(data_dir),
            starting_capital=capital,
            benchmark_symbol=Path(benchmark_name).stem,
            quiet=True,
        )
        portfolio.trades, _, portfolio.gross, portfolio.charges, portfolio.net = _trade_metrics(combined.get("trades", []))
        portfolio.ending_capital = float(combined.get("ending_capital", capital))
        portfolio.sessions = len(oos_dates)
    except Exception as exc:
        print(f"  portfolio run failed: {type(exc).__name__}: {exc}")
        portfolio = None

    if portfolio is not None:
        days = max(1, (oos_end - oos_start).days)
        return_pct = (portfolio.net / capital) * 100.0 if capital else 0.0
        fd_pct = ((1.0 + fd_rate / 100.0) ** (days / 365.25) - 1.0) * 100.0
        print(
            f"  trades {portfolio.trades} | gross Rs. {portfolio.gross:,.0f} | charges Rs. {portfolio.charges:,.0f} | "
            f"net Rs. {portfolio.net:,.0f} | return {return_pct:+.2f}% on Rs. {capital:,.0f}"
        )
        print(f"  FD over the same {days} days at {fd_rate:.1f}%: {fd_pct:+.2f}% | excess {return_pct - fd_pct:+.2f} pp")

    print("")
    print("How to read this")
    print(
        f"- Ranking is by net rupees per trade inside the out-of-sample window only. "
        f"Symbols were chosen on data up to {train_end}, so this window is forward for them."
    )
    print(
        f"- A per-symbol sample below {USABLE_TRADES} trades cannot separate skill from noise. "
        f"'thin' is {THIN_TRADES}-{USABLE_TRADES - 1} trades, 'very thin' is under {THIN_TRADES}."
    )
    print("- 'halves' compares the first and second half of the window. DISAGREE means the sign flipped, which is what noise looks like.")
    print("- Costs already include brokerage, STT, exchange charges, GST, stamp duty and per-side slippage from config.")
    if skipped:
        print(f"- Skipped for missing data: {', '.join(skipped)}")

    if args.out:
        payload = {
            "generated_for": str(data_dir),
            "in_sample": {"start": str(all_dates[0]), "end": str(train_end)},
            "out_of_sample": {"start": str(oos_start), "end": str(oos_end), "sessions": len(oos_dates)},
            "capital": capital,
            "costs": {
                "slippage_per_side_pct": float(args.slippage_pct if args.slippage_pct is not None else config.costs.slippage_per_side_pct),
                "entry_fill": args.entry_fill,
            },
            "ranking": [
                {
                    "rank": rank,
                    "symbol": r.symbol,
                    "trades": r.trades,
                    "win_rate_pct": round(r.win_rate, 1),
                    "gross": round(r.gross, 2),
                    "charges": round(r.charges, 2),
                    "net": round(r.net, 2),
                    "expectancy_per_trade": round(r.expectancy, 2),
                    "sample": r.sample_label,
                    "halves_agree": r.consistent,
                }
                for rank, r in enumerate(results, start=1)
            ],
            "portfolio": None
            if portfolio is None
            else {
                "trades": portfolio.trades,
                "gross": round(portfolio.gross, 2),
                "charges": round(portfolio.charges, 2),
                "net": round(portfolio.net, 2),
                "starting_capital": portfolio.starting_capital,
                "ending_capital": round(portfolio.ending_capital, 2),
            },
            "skipped": skipped,
        }
        Path(args.out).write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"- Ranking written to {args.out}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
