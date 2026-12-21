"""Offline tests for the FD/benchmark layer: config block, sizing helper, metrics table.

No network, no price data, no broker. These cover the arithmetic that decides whether a
backtest result is reported honestly: FD comparison, drawdown, profit factor, exposure,
walk-forward slicing, and the next-bar sizing helper the backtest now uses.
"""
import importlib.util
import json
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations through sys.modules, so register before executing
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


metrics = _load("backtest_metrics", "scripts/backtest_metrics.py")
engine_mod = _load("backtest_engine_mod", "backtest_engine.py")


# --------------------------------------------------------------------- config
def test_benchmark_config_defaults_are_loaded():
    from apex3.config import load_config

    cfg = load_config()
    assert cfg.benchmarks.fd_rate_pct == 7.0
    assert cfg.benchmarks.index_symbol == "NIFTY 50"
    assert cfg.benchmarks.min_trades_per_month > 0
    assert cfg.costs.slippage_per_side_pct > 0  # slippage is a first-class cost now


# --------------------------------------------------------------------- sizing
def test_size_qty_uses_risk_and_notional_budget():
    from apex3.config import load_config

    cfg = load_config()
    # 21,000 capital, 4x, 5% reserve, 2 slots, 1% per-share risk
    qty = engine_mod._size_qty(
        entry_price=400.0,
        per_share_risk=4.0,
        current_capital=21000.0,
        config=cfg,
        risk_mode="strict_config",
        slots_free=2,
        leverage=4.0,
        safety_reserve_pct=5.0,
    )
    # notional budget = 21000*0.95*4/2 = 39,900 -> 99 shares; risk budget = 21000*2% = 420 -> 105 shares
    assert qty == 99


def test_size_qty_returns_zero_on_bad_inputs():
    from apex3.config import load_config

    cfg = load_config()
    assert engine_mod._size_qty(0.0, 4.0, 21000.0, cfg, "strict_config", 2, 4.0, 5.0) == 0
    assert engine_mod._size_qty(400.0, 0.0, 21000.0, cfg, "strict_config", 2, 4.0, 5.0) == 0


def test_hhmm_parses_configured_times():
    assert engine_mod._hhmm("09:35") == engine_mod.time(9, 35)
    assert engine_mod._hhmm("13:00") == engine_mod.time(13, 0)


# -------------------------------------------------------------------- metrics
def _trade(day, net, entry="10:00", exit="11:00", gross=None, charges=None):
    return {
        "date": day,
        "symbol": "TEST",
        "side": "BUY",
        "net_pnl": net,
        "gross_pnl": net if gross is None else gross,
        "total_charges": 0.0 if charges is None else charges,
        "entry_time": entry,
        "exit_time": exit,
    }


def _trades_file(tmp_path, trades):
    path = tmp_path / "trades.json"
    path.write_text(json.dumps({"trades": trades}))
    return path


def test_metrics_fd_comparison_and_totals(tmp_path):
    trades = metrics.load_trades(
        _trades_file(tmp_path, [_trade("2026-01-05", 500.0), _trade("2026-07-06", -200.0)])
    )
    windows = metrics.build_windows(trades, capital=10000.0, fd_rate=7.0, n_windows=0, index_closes=None)
    full = windows[0]

    assert full.trades == 2
    assert full.net_pnl == pytest.approx(300.0)
    assert full.total_return_pct == pytest.approx(3.0)
    # FD over ~183 days at 7% compounds to roughly 3.4%
    assert 3.0 < full.fd_return_pct < 3.8
    assert full.excess_over_fd_pp == pytest.approx(full.total_return_pct - full.fd_return_pct)


def test_metrics_drawdown_profit_factor_and_exposure(tmp_path):
    trades = metrics.load_trades(
        _trades_file(
            tmp_path,
            [
                _trade("2026-01-05", 1000.0, "10:00", "10:30"),
                _trade("2026-01-06", -600.0, "10:00", "10:30"),
            ],
        )
    )
    full = metrics.build_windows(trades, 10000.0, 7.0, 0, None)[0]

    # Equity 10,000 -> 11,000 -> 10,400: peak-to-trough drawdown is 600/11,000
    assert full.max_drawdown_pct == pytest.approx(600 / 11000 * 100, rel=1e-6)
    assert full.profit_factor == pytest.approx(1000 / 600)
    assert full.win_rate_pct == pytest.approx(50.0)
    # Two 30-minute holds over a handful of weekdays is a tiny fraction of the session time
    assert 0 < full.exposure_pct < 15  # two 30-minute holds across two weekdays


def test_metrics_derives_net_pnl_when_only_gross_and_charges_present(tmp_path):
    path = tmp_path / "gross.json"
    path.write_text(
        json.dumps(
            [
                {
                    "date": "2026-02-02",
                    "symbol": "X",
                    "gross_pnl": 100.0,
                    "charges": {"total_charges": 12.5},
                }
            ]
        )
    )
    trades = metrics.load_trades(path)
    assert trades[0]["net_pnl"] == pytest.approx(87.5)


def test_walk_forward_windows_split_the_period_and_compound_capital(tmp_path):
    trades = metrics.load_trades(
        _trades_file(
            tmp_path,
            [
                _trade("2026-01-01", 100.0),
                _trade("2026-02-01", 100.0),
                _trade("2026-03-01", 100.0),
                _trade("2026-04-01", 100.0),
            ],
        )
    )
    windows = metrics.build_windows(trades, 1000.0, 7.0, 2, None)
    labels = [w.label for w in windows]
    assert labels[0] == "Full period" and labels[1] == "Last 1 year"
    assert len(windows) == 4  # full + last 1 year + 2 walk-forward windows
    assert windows[-1].starting_capital > windows[2].starting_capital


def test_markdown_table_contains_the_required_rows(tmp_path):
    trades = metrics.load_trades(_trades_file(tmp_path, [_trade("2026-01-05", 250.0)]))
    windows = metrics.build_windows(trades, 10000.0, 7.0, 0, None)
    md = metrics.to_markdown(windows, {"source": "synthetic"})

    for row in ("Total return", "CAGR", "FD return", "Excess over FD", "Max drawdown",
                "Sharpe", "Trades per month", "Win rate", "Profit factor", "Exposure"):
        assert row in md
    assert "Assumptions" in md


def test_index_return_from_daily_closes(tmp_path):
    idx = tmp_path / "NIFTY_50.csv"
    idx.write_text(
        "Datetime,Open,High,Low,Close,Volume\n"
        "2026-01-02T09:15:00+05:30,100,100,100,100,0\n"
        "2026-06-30T15:25:00+05:30,110,110,110,110,0\n"
    )
    closes = metrics.load_index_closes(idx)
    # Window spans both index closes: buy at 100, sell at 110.
    trades = metrics.load_trades(
        _trades_file(tmp_path, [_trade("2026-01-02", 100.0), _trade("2026-06-30", 100.0)])
    )
    full = metrics.build_windows(trades, 10000.0, 7.0, 0, closes)[0]
    assert full.index_return_pct == pytest.approx(10.0)
