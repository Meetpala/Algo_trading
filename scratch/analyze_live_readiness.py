import os
import sys
from datetime import time
import pandas as pd

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from apex3.config import load_config
from apex3.models import Candle
from backtest_3months import build_active_radar, run_fast_backtest

def load_2y(symbols):
    data = {}
    for s in symbols:
        path = os.path.join(REPO_ROOT, "scratch_data_2y", f"{s}.csv")
        df = pd.read_csv(path)
        df["Datetime"] = pd.to_datetime(df["Datetime"])
        df = df.sort_values("Datetime").reset_index(drop=True)
        dts = df["Datetime"].dt.to_pydatetime()
        opens = df["Open"].to_numpy(dtype=float)
        highs = df["High"].to_numpy(dtype=float)
        lows = df["Low"].to_numpy(dtype=float)
        closes = df["Close"].to_numpy(dtype=float)
        vols = df["Volume"].to_numpy(dtype=int)
        candles = [
            Candle(timestamp=dts[i], open=float(opens[i]), high=float(highs[i]), low=float(lows[i]), close=float(closes[i]), volume=int(vols[i]), is_complete=True)
            for i in range(len(df))
        ]
        data[s] = {"df": df, "candles": candles, "dt_to_idx": {c.timestamp: i for i, c in enumerate(candles)}}
    return data

cfg = load_config()
wl = build_active_radar(cfg.raw_dict)
data = load_2y(["NSEI"] + wl)
dates = sorted(set(data["NSEI"]["df"]["Datetime"].dt.date))

print(f"Dataset: {len(dates)} sessions ({dates[0]} to {dates[-1]}), {len(wl)} stocks")

# 1. Compare Entry Cutoffs & Slot configs across full history at Rs 25,000 and Rs 20,000
for cap, slots in [(20000.0, 1), (25000.0, 2)]:
    for cutoff in [time(11, 30), time(12, 0), time(12, 30), time(13, 30)]:
        r = run_fast_backtest(
            data=data, watchlist_symbols=wl, target_r=2.0, use_fixed_target=True, trail_enabled=False,
            max_slots=slots, session_dates=dates, starting_capital=cap, entry_cutoff_time=cutoff
        )
        print(f"Cap={cap:,.0f} Slots={slots} Cutoff={cutoff.strftime('%H:%M')} -> Trades={r['total_trades']:2d} WR={r['win_rate']:5.1f}% PF={r['profit_factor']:5.2f} Net=Rs {r['net_pnl']:+8.2f} ({r['profit_pct']:+5.2f}%) Friction={r['friction_ratio_pct']:5.2f}%")

# 2. Detailed breakdown for current production config (Rs 25,000, 2 slots, 12:00 cutoff)
res = run_fast_backtest(
    data=data, watchlist_symbols=wl, target_r=2.0, use_fixed_target=True, trail_enabled=False,
    max_slots=2, session_dates=dates, starting_capital=25000.0, entry_cutoff_time=time(12, 0)
)
df_t = pd.DataFrame(res["trades"])
print("\n=== BULL (LONG) vs BEAR (SHORT) REGIME PERFORMANCE ===")
for side, grp in df_t.groupby("side"):
    w = len(grp[grp["net_pnl"] > 0])
    tot = len(grp)
    net = grp["net_pnl"].sum()
    gross = grp["gross_pnl"].sum()
    chg = grp["total_charges"].sum()
    print(f"  {side:5s}: Trades={tot:2d} | Wins={w:2d} | WR={w/tot*100:5.1f}% | Gross=Rs {gross:+8.2f} | Charges=Rs {chg:6.2f} | Net=Rs {net:+8.2f}")

print("\n=== PER-STOCK PERFORMANCE (SORTED BY NET P&L) ===")
rows = []
for sym, grp in df_t.groupby("symbol"):
    w = len(grp[grp["net_pnl"] > 0])
    tot = len(grp)
    rows.append((sym, tot, w, w/tot*100, grp["gross_pnl"].sum(), grp["total_charges"].sum(), grp["net_pnl"].sum()))
for sym, tot, w, wr, g, c, n in sorted(rows, key=lambda x: -x[6]):
    print(f"  {sym:11s}: Trades={tot:2d} | Wins={w:2d} | WR={wr:5.1f}% | Gross=Rs {g:+7.2f} | Charges=Rs {c:6.2f} | Net=Rs {n:+7.2f}")
no_trade_syms = [s for s in wl if s not in set(df_t["symbol"])]
print(f"  Stocks with 0 qualifying trades in sample: {no_trade_syms}")

print("\n=== EXIT REASON BREAKDOWN ===")
for reason, grp in df_t.groupby("exit_reason"):
    w = len(grp[grp["net_pnl"] > 0])
    tot = len(grp)
    print(f"  {reason:18s}: Trades={tot:2d} | Wins={w:2d} | Net=Rs {grp['net_pnl'].sum():+8.2f}")
