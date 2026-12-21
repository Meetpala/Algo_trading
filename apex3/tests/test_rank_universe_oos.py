"""Tests for scripts/rank_universe_oos.py - the out-of-sample ranking harness.

These cover the parts that decide what the report claims: how the window is split,
how a per-symbol sample is labelled, and whether the two halves of the window
agree. The strategy run itself is the existing backtest engine, already tested.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "rank_universe_oos.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("rank_universe_oos", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["rank_universe_oos"] = module
    spec.loader.exec_module(module)
    return module


def _trade(net: float, when: str) -> dict:
    return {"date": when, "net_pnl": net, "gross_pnl": net + 10.0, "charges": {"total_charges": 10.0}}


def test_trade_metrics_sums_net_gross_and_charges():
    module = _load_module()
    trades = [_trade(100.0, "2026-01-05"), _trade(-40.0, "2026-01-06"), _trade(10.0, "2026-01-07")]

    count, wins, gross, charges, net = module._trade_metrics(trades)

    assert count == 3
    assert wins == 2
    assert net == pytest.approx(70.0)
    assert charges == pytest.approx(30.0)
    assert gross == pytest.approx(100.0)


def test_expectancy_is_net_per_trade_and_empty_is_none():
    module = _load_module()
    assert module._expectancy([]) is None
    assert module._expectancy([_trade(90.0, "2026-01-05"), _trade(-30.0, "2026-01-06")]) == pytest.approx(30.0)


@pytest.mark.parametrize(
    "trades,label",
    [(0, "very thin"), (4, "very thin"), (10, "thin"), (29, "thin"), (30, "usable"), (75, "usable")],
)
def test_sample_label_never_calls_a_thin_sample_usable(trades, label):
    module = _load_module()
    result = module.SymbolResult(symbol="TRENT", trades=trades)
    assert result.sample_label == label


def test_halves_disagree_when_the_sign_flips():
    module = _load_module()
    flipped = module.SymbolResult(symbol="A", trades=20, net=100.0, first_half_expectancy=25.0, second_half_expectancy=-5.0)
    agreed = module.SymbolResult(symbol="B", trades=20, net=100.0, first_half_expectancy=5.0, second_half_expectancy=25.0)
    unknown = module.SymbolResult(symbol="C", trades=20, net=100.0)

    assert flipped.consistent is False
    assert agreed.consistent is True
    assert unknown.consistent is None


def test_missing_data_dir_is_an_error_not_a_traceback(tmp_path):
    module = _load_module()
    exit_code = module.main(["--data-dir", str(tmp_path / "nope")])
    assert exit_code == 1


def test_benchmark_frame_is_found_by_either_name(tmp_path):
    pandas = pytest.importorskip("pandas")
    module = _load_module()
    frame = pandas.DataFrame(
        {"Datetime": ["2026-01-05 09:15:00", "2026-01-05 09:20:00"], "Open": [1, 2], "High": [2, 3], "Low": [0.5, 1.5], "Close": [1.5, 2.5], "Volume": [10, 20]}
    )
    frame.to_csv(tmp_path / "NIFTY 50.csv", index=False)

    loaded, name = module._load_benchmark_frame(tmp_path, "NIFTY 50")

    assert name == "NIFTY 50.csv"
    assert len(loaded) == 2
