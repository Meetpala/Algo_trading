"""Export 5-minute NSE candles for the APEX-3 radar to CSV, using an existing .env.

Read-only: this script calls only Kite Connect's profile, instruments and historical
endpoints. It never places, modifies or cancels an order, and it never touches margin.

Usage (from the repository root, with the same .env the engine uses):

    python scripts/export_5m_data.py

Options:

    --years 4          how far back to request (default 4)
    --out data/5m      where the CSVs go (default data/5m, gitignored)
    --env .env         path to the .env holding KITE_API_KEY / KITE_ACCESS_TOKEN
    --interval 5minute candle interval to request
    --sleep 0.4        seconds between historical requests (Kite allows 3/second)

Output: one CSV per symbol (Datetime,Open,High,Low,Close,Volume - the exact layout
backtest_engine.py and the audit harnesses read from scratch_data/, IST timestamps),
plus _manifest.json with row counts, first/last candle and per-symbol errors.
Nothing secret is written or printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import NoReturn
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# 60-day windows stay inside every documented per-request ceiling for 5-minute data.
CHUNK_DAYS = 60


def _fail(message: str, code: int = 2) -> NoReturn:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(code)


def load_credentials(env_path: Path) -> tuple[str, str]:
    """Read the Kite API key and access token from .env, or fail with a clear message."""
    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=str(env_path), override=False)
    except Exception as exc:  # pragma: no cover - dotenv is a hard dependency
        _fail(f"could not load {env_path}: {exc}")

    api_key = (os.environ.get("KITE_API_KEY") or "").strip()
    access_token = (os.environ.get("KITE_ACCESS_TOKEN") or "").strip()

    if not api_key or api_key.startswith("your_"):
        _fail(f"KITE_API_KEY is missing or still a placeholder in {env_path}")
    if not access_token or access_token.startswith("your_"):
        _fail(
            f"KITE_ACCESS_TOKEN is missing or still a placeholder in {env_path}. "
            "Log in once today (dashboard /login/kite or scripts/login_zerodha.py) so the "
            "token is fresh, then run this again."
        )
    return api_key, access_token


def radar_symbols() -> list[str]:
    """The universe the engine actually trades: core + extended radar, plus the benchmark."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from apex3.config import load_config  # imported here so --help works without deps

    cfg = load_config()
    raw = getattr(cfg, "raw_dict", {}) or {}
    radar = raw.get("radar", {}) if isinstance(raw, dict) else {}
    core = [str(s).upper() for s in radar.get("core_watchlist", [])]
    extended = [str(s).upper() for s in radar.get("extended_radar", [])]
    custom = [str(s).upper() for s in radar.get("custom_user_radar", [])]
    benchmark = str(cfg.regime.benchmark_symbol).upper()

    ordered: list[str] = []
    for sym in [benchmark, *core, *extended, *custom]:
        if sym and sym not in ordered:
            ordered.append(sym)
    return ordered


def instrument_map(kite) -> dict[str, int]:
    """tradingsymbol -> instrument_token for NSE equities and indices."""
    mapping: dict[str, int] = {}
    for row in kite.instruments("NSE"):
        symbol = str(row.get("tradingsymbol", "")).upper()
        segment = str(row.get("segment", "")).upper()
        token = row.get("instrument_token")
        if not symbol or token is None:
            continue
        if segment in ("NSE", "INDICES"):
            mapping.setdefault(symbol, int(token))
    return mapping


def fetch_symbol(kite, token: int, symbol: str, start: datetime, end: datetime, interval: str, sleep_s: float) -> tuple[list[dict], list[str]]:
    """Fetch candles in CHUNK_DAYS windows, newest window last. Returns (rows, errors)."""
    rows: list[dict] = []
    errors: list[str] = []
    cursor = start
    while cursor < end:
        window_end = min(cursor + timedelta(days=CHUNK_DAYS), end)
        for attempt in range(1, 4):
            try:
                batch = kite.historical_data(
                    instrument_token=token,
                    from_date=cursor,
                    to_date=window_end,
                    interval=interval,
                )
                rows.extend(batch or [])
                break
            except Exception as exc:
                text = str(exc).lower()
                if "too many requests" in text or "429" in text:
                    time.sleep(2.0 * attempt)
                    continue
                errors.append(f"{cursor.date()}..{window_end.date()}: {exc}")
                break
        cursor = window_end
        time.sleep(sleep_s)
    return rows, errors


def write_csv(path: Path, rows: list[dict]) -> tuple[int, str, str]:
    """Write candles oldest-first. Returns (rows written, first ts, last ts)."""
    seen: set[str] = set()
    clean: list[dict] = []
    for row in rows:
        ts = row.get("date")
        if ts is None:
            continue
        if isinstance(ts, str):
            try:
                ts = datetime.fromisoformat(ts)
            except ValueError:
                continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=IST)
        else:
            ts = ts.astimezone(IST)
        key = ts.isoformat()
        if key in seen:
            continue
        seen.add(key)
        clean.append(
            {
                "timestamp": key,
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("volume"),
            }
        )
    clean.sort(key=lambda r: r["timestamp"])

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        fh.write("Datetime,Open,High,Low,Close,Volume\n")
        for r in clean:
            fh.write(
                f"{r['timestamp']},{r['open']},{r['high']},{r['low']},{r['close']},{r['volume']}\n"
            )
    first = clean[0]["timestamp"] if clean else ""
    last = clean[-1]["timestamp"] if clean else ""
    return len(clean), first, last


def main() -> int:
    parser = argparse.ArgumentParser(description="Export 5-minute NSE candles to CSV (read-only).")
    parser.add_argument("--years", type=float, default=4.0, help="how far back to request (default 4)")
    parser.add_argument("--out", default="data/5m", help="output directory (default data/5m)")
    parser.add_argument("--env", default=".env", help="path to .env (default .env)")
    parser.add_argument("--interval", default="5minute", help="candle interval (default 5minute)")
    parser.add_argument("--sleep", type=float, default=0.4, help="seconds between requests (default 0.4)")
    parser.add_argument("--symbols", default="", help="comma-separated override for the symbol list")
    args = parser.parse_args()

    env_path = Path(args.env)
    if not env_path.is_file():
        _fail(f"{env_path} not found. Run this from the repository root, or pass --env /path/to/.env")

    api_key, access_token = load_credentials(env_path)

    try:
        from kiteconnect import KiteConnect
    except Exception as exc:
        _fail(f"kiteconnect is not installed in this Python ({exc}). Run: pip install -r requirements.txt")

    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)

    try:
        kite.profile()
    except Exception as exc:
        _fail(
            "Kite rejected the session (the daily access token has probably expired). "
            "Log in once today through the dashboard or scripts/login_zerodha.py, then rerun. "
            f"Kite said: {exc}"
        )

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or radar_symbols()
    if not symbols:
        _fail("no symbols to export")

    print(f"Kite session OK. Exporting {len(symbols)} symbols at {args.interval}, {args.years} years back.")
    print(f"Universe: {', '.join(symbols)}")

    try:
        tokens = instrument_map(kite)
    except Exception as exc:
        _fail(f"could not download the NSE instrument list: {exc}")

    now = datetime.now(IST)
    start = now - timedelta(days=int(args.years * 365.25))
    out_dir = Path(args.out)

    manifest: dict[str, dict] = {}
    ok = 0
    empty = 0
    failed = 0

    for symbol in symbols:
        token = tokens.get(symbol)
        if token is None:
            manifest[symbol] = {"status": "no_token", "rows": 0, "note": "not found in the NSE instrument list"}
            failed += 1
            print(f"  {symbol:<12} SKIP  not in the NSE instrument list")
            continue

        rows, errors = fetch_symbol(kite, token, symbol, start, now, args.interval, args.sleep)
        path = out_dir / f"{symbol.replace(' ', '_')}.csv"
        count, first, last = write_csv(path, rows)

        if count == 0:
            status = "empty"
            empty += 1
            print(f"  {symbol:<12} EMPTY no candles returned ({'; '.join(errors) if errors else 'no data for this window'})")
        else:
            status = "ok"
            ok += 1
            print(f"  {symbol:<12} {count:>7} rows  {first}  ->  {last}")

        manifest[symbol] = {
            "status": status,
            "rows": count,
            "first": first,
            "last": last,
            "file": str(path),
            "errors": errors,
        }

    manifest_path = out_dir / "_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "generated_at": now.isoformat(),
                "interval": args.interval,
                "requested_years": args.years,
                "symbols": manifest,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    print()
    print(f"Done: {ok} exported, {empty} empty, {failed} skipped. Files in {out_dir}/")
    print(f"Manifest: {manifest_path}")
    print("No orders were placed and no account state was changed.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
