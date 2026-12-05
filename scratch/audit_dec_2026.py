import os
import sys
from datetime import date, time
import pandas as pd
import requests

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from apex3.config import load_config
from backtest_3months import load_preparsed_data, build_active_radar, run_fast_backtest

cfg = load_config()
watchlist = build_active_radar(cfg.raw_dict)
all_symbols = ["NSEI"] + watchlist

data = load_preparsed_data(all_symbols)
dates = sorted(set(data["NSEI"]["df"]["Datetime"].dt.date))
recent_dates = [d for d in dates if d >= date(2026, 11, 27)]
print(f"Auditing sessions: {recent_dates}")

df_nifty = data["NSEI"]["df"]
for d in recent_dates:
    sub = df_nifty[df_nifty["Datetime"].dt.date == d]
    o = sub.iloc[0]["Open"]
    h = sub["High"].max()
    l = sub["Low"].min()
    c = sub.iloc[-1]["Close"]
    chg = ((c - o) / o) * 100.0
    rng = ((h - l) / l) * 100.0
    print(f"\n=== {d} ({d.strftime('%A')}) ===")
    print(f"  NIFTY: Open={o:.2f} High={h:.2f} Low={l:.2f} Close={c:.2f} | Chg={chg:+.2f}% Range={rng:.2f}%")

    # Also check how many radar stocks exceeded 1.25% OR width (first 3 5m candles: 09:15, 09:20, 09:25)
    or_blown = 0
    for sym in watchlist:
        sdf = data[sym]["df"]
        ssub = sdf[sdf["Datetime"].dt.date == d]
        if len(ssub) >= 3:
            or_bars = ssub.iloc[:3]
            or_h = or_bars["High"].max()
            or_l = or_bars["Low"].min()
            if or_l > 0 and ((or_h - or_l) / or_l) > 0.0125:
                or_blown += 1
    print(f"  OR width > 1.25%: {or_blown}/{len(watchlist)} stocks")

    res = run_fast_backtest(
        data=data,
        watchlist_symbols=watchlist,
        target_r=2.0,
        use_fixed_target=True,
        trail_enabled=False,
        max_slots=2,
        session_dates=[d],
        starting_capital=25000.0,
        entry_cutoff_time=time(12, 0),
    )
    print(f"  Trades: {len(res['trades'])}")
    for t in res["trades"]:
        print("  TRADE:", t)

# Also run continuous cumulative from 2026-10-29 to today to verify cumulative equity
all_since_oct29 = [d for d in dates if d >= date(2026, 10, 29)]
res_full = run_fast_backtest(
    data=data,
    watchlist_symbols=watchlist,
    target_r=2.0,
    use_fixed_target=True,
    trail_enabled=False,
    max_slots=2,
    session_dates=all_since_oct29,
    starting_capital=25000.0,
    entry_cutoff_time=time(12, 0),
)
print("\n=== CUMULATIVE SINCE 2026-10-29 ===")
print(f"Total trades: {res_full['total_trades']} | Wins: {res_full['winning_trades']} | Losses: {res_full['losing_trades']}")
print(f"Gross: {res_full['gross_pnl']:+.2f} | Charges: {res_full['total_charges']:.2f} | Net: {res_full['net_pnl']:+.2f} | Ending: {res_full['ending_capital']:.2f}")
for t in res_full["trades"]:
    print(" ", t)

try:
    resp = requests.get("https://34-14-147-10.sslip.io/health", timeout=8)
    print("\nCloud VM Health:", resp.status_code, resp.text)
except Exception as exc:
    print("\nCloud VM Health Error:", exc)
