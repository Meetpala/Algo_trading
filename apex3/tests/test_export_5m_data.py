"""Offline tests for scripts/export_5m_data.py - no network, no broker, no credentials.

Covers the parts that can be wrong silently: credential validation, the symbol list the
engine actually uses, and the CSV writer's ordering and de-duplication.
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("export_5m_data", ROOT / "scripts" / "export_5m_data.py")
export = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(export)  # type: ignore[union-attr]


def test_write_csv_sorts_and_dedupes(tmp_path):
    rows = [
        {"date": "2026-12-21 09:25:00+05:30", "open": 101, "high": 102, "low": 100, "close": 101.5, "volume": 20},
        {"date": "2026-12-21 09:15:00+05:30", "open": 100, "high": 101, "low": 99, "close": 100.5, "volume": 10},
        {"date": "2026-12-21 09:25:00+05:30", "open": 101, "high": 102, "low": 100, "close": 101.5, "volume": 20},
    ]
    path = tmp_path / "ITC.csv"
    count, first, last = export.write_csv(path, rows)

    assert count == 2  # the duplicate bar is dropped
    lines = path.read_text().strip().splitlines()
    assert lines[0] == "Datetime,Open,High,Low,Close,Volume"
    assert lines[1].startswith("2026-12-21T09:15:00+05:30")
    assert lines[2].startswith("2026-12-21T09:25:00+05:30")
    assert first.startswith("2026-12-21T09:15:00")
    assert last.startswith("2026-12-21T09:25:00")


def test_write_csv_handles_empty_result(tmp_path):
    path = tmp_path / "EMPTY.csv"
    count, first, last = export.write_csv(path, [])
    assert count == 0
    assert first == "" and last == ""
    assert path.read_text().strip() == "Datetime,Open,High,Low,Close,Volume"


def test_radar_symbols_matches_config_and_leads_with_benchmark():
    symbols = export.radar_symbols()

    assert symbols[0] == "NIFTY 50"
    # The radar the engine loads must be covered, not a hardcoded list in the script.
    for expected in ("TRENT", "HINDALCO", "RELIANCE", "M&M"):
        assert expected in symbols
    assert len(symbols) == len(set(symbols))


def test_load_credentials_rejects_placeholders(tmp_path, monkeypatch):
    monkeypatch.delenv("KITE_API_KEY", raising=False)
    monkeypatch.delenv("KITE_ACCESS_TOKEN", raising=False)
    env = tmp_path / ".env"
    env.write_text("KITE_API_KEY=your_api_key_here\nKITE_ACCESS_TOKEN=your_daily_access_token_here\n")

    with pytest.raises(SystemExit):
        export.load_credentials(env)


def test_load_credentials_rejects_missing_token(tmp_path, monkeypatch):
    monkeypatch.delenv("KITE_API_KEY", raising=False)
    monkeypatch.delenv("KITE_ACCESS_TOKEN", raising=False)
    env = tmp_path / ".env"
    env.write_text("KITE_API_KEY=abcdefgh12345678\nKITE_ACCESS_TOKEN=\n")

    with pytest.raises(SystemExit):
        export.load_credentials(env)


def test_load_credentials_returns_values(tmp_path, monkeypatch):
    monkeypatch.delenv("KITE_API_KEY", raising=False)
    monkeypatch.delenv("KITE_ACCESS_TOKEN", raising=False)
    env = tmp_path / ".env"
    env.write_text("KITE_API_KEY=abcdefgh12345678\nKITE_ACCESS_TOKEN=tokentokentoken\n")

    assert export.load_credentials(env) == ("abcdefgh12345678", "tokentokentoken")
