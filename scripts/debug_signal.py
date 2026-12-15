"""Debug why the 3-year backtest produces zero trades — trace every gate."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
from datetime import date, datetime, time, timedelta
from collections import defaultdict

DATA_DIR = "scratch_data_2y"
BENCH_FILE = os.path.join(DATA_DIR, "NSEI.csv")

def load_5m(path):
    if not os.path.exists(path): return pd.DataFrame()
    df = pd.read_csv(path, header=0,
                     names=["ts","open","high","low","close","volume"],
                     parse_dates=["ts"])
    df["ts"] = pd.to_datetime(df["ts"], utc=False)
    if df["ts"].dt.tz is not None:
        df["ts"] = df["ts"].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    df = df.dropna(subset=["close"]).sort_values("ts").reset_index(drop=True)
    for c in ["open","high","low","close","volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df

bench = load_5m(BENCH_FILE)
trent = load_5m(os.path.join(DATA_DIR, "TRENT.csv"))

print(f"Benchmark rows: {len(bench)}")
print(f"Benchmark first: {bench['ts'].iloc[0]} last: {bench['ts'].iloc[-1]}")
print(f"TRENT rows: {len(trent)}")
print(f"TRENT first: {trent['ts'].iloc[0]} last: {trent['ts'].iloc[-1]}")

# Pick a known good day: 2026-09-07 (TRENT TARGET_HIT from one_year audit)
test_day = date(2026, 9, 7)
day_start = datetime(test_day.year, test_day.month, test_day.day, 9, 0)
day_end   = datetime(test_day.year, test_day.month, test_day.day, 15, 31)

bench_today = bench[(bench["ts"] >= day_start) & (bench["ts"] <= day_end)]
trent_today = trent[(trent["ts"] >= day_start) & (trent["ts"] <= day_end)]

print(f"\nTest day {test_day}:")
print(f"  Benchmark bars: {len(bench_today)}")
print(f"  TRENT bars: {len(trent_today)}")

if len(trent_today) > 0:
    print(f"  TRENT open={trent_today['open'].iloc[0]:.2f} close={trent_today['close'].iloc[-1]:.2f}")

# Show volume on that day
if len(trent_today) > 0:
    entry_bars = trent_today[(trent_today["ts"].dt.time >= time(9,35)) &
                              (trent_today["ts"].dt.time <= time(12,0))]
    if len(entry_bars) > 0:
        # 20-bar avg volume (prior days)
        cutoff = datetime(test_day.year, test_day.month, test_day.day, 15, 31)
        since  = cutoff - timedelta(days=30)
        hist = trent[(trent["ts"] >= since) & (trent["ts"] < day_start)]
        pre_today = hist[hist["ts"].dt.date < test_day].tail(20)
        avg_vol = pre_today["volume"].mean()
        print(f"\n  avg_vol (20-bar prior): {avg_vol:.0f}")
        print("  Entry window bars:")
        for _, b in entry_bars.head(10).iterrows():
            rvol = b["volume"]/avg_vol if avg_vol > 0 else 0
            print(f"    {b['ts'].time()} O={b['open']:.2f} H={b['high']:.2f} L={b['low']:.2f} C={b['close']:.2f} V={int(b['volume'])} RVOL={rvol:.2f}x")

# Now check the OR
if len(trent_today) > 0:
    or_bars = trent_today[trent_today["ts"].dt.time < time(9, 30)].head(3)
    print(f"\n  OR bars ({len(or_bars)}):")
    for _, b in or_bars.iterrows():
        print(f"    {b['ts'].time()} H={b['high']:.2f} L={b['low']:.2f} C={b['close']:.2f}")
    if len(or_bars) >= 2:
        or_high = or_bars["high"].max()
        or_low  = or_bars["low"].min()
        or_width = (or_high - or_low)/or_low
        print(f"  OR: H={or_high:.2f} L={or_low:.2f} width={or_width*100:.3f}% (max 1.25%)")

# Check benchmark ADX on that day
def compute_ema(vals, period):
    if not vals: return []
    k = 2/(period+1); ema = [vals[0]]
    for v in vals[1:]: ema.append(v*k + ema[-1]*(1-k))
    return ema

def compute_adx(highs, lows, closes, period=14):
    if len(closes) < period+2: return [0.0]*len(closes)
    dms_p, dms_m, trs = [], [], []
    for i in range(1, len(closes)):
        h_diff = highs[i]-highs[i-1]; l_diff = lows[i-1]-lows[i]
        dms_p.append(h_diff if h_diff > l_diff and h_diff > 0 else 0.0)
        dms_m.append(l_diff if l_diff > h_diff and l_diff > 0 else 0.0)
        trs.append(max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1])))
    def smma(vals, p):
        result = [sum(vals[:p])]
        for v in vals[p:]: result.append(result[-1]-result[-1]/p+v)
        return result
    atr_s = smma(trs, period); dip_s = smma(dms_p, period); dim_s = smma(dms_m, period)
    di_p = [100*d/max(a,1e-9) for d,a in zip(dip_s, atr_s)]
    di_m = [100*d/max(a,1e-9) for d,a in zip(dim_s, atr_s)]
    dx_s = [100*abs(p-m)/max(p+m,1e-9) for p,m in zip(di_p, di_m)]
    adx = smma(dx_s, period) if len(dx_s) >= period else [sum(dx_s)/max(1,len(dx_s))]
    return adx

# Bench hist up to test day
bench_hist = bench[(bench["ts"] <= day_end) & (bench["ts"] >= day_start - timedelta(days=30))]
bench_closes = bench_hist["close"].tolist()
bench_highs  = bench_hist["high"].tolist()
bench_lows   = bench_hist["low"].tolist()
bench_ema20 = compute_ema(bench_closes, 20)
bench_adx = compute_adx(bench_highs, bench_lows, bench_closes, 14)
print(f"\n  Bench ADX on {test_day}: {bench_adx[-1]:.2f} (prev: {bench_adx[-2] if len(bench_adx)>1 else 0:.2f})")
print(f"  EMA20 slope (3-bar): {bench_ema20[-1]-bench_ema20[-4] if len(bench_ema20)>3 else 0:.4f}")
print(f"  Regime: {'BULL' if bench_ema20[-1] > bench_ema20[-4] else 'BEAR' if len(bench_ema20)>3 else 'UNK'}")

# Check TRENT RS
trent_hist = trent[(trent["ts"] <= day_end) & (trent["ts"] >= day_start - timedelta(days=30))]
trent_closes = trent_hist["close"].tolist()
RS_LOOKBACK = 20
if len(trent_closes) >= RS_LOOKBACK and len(bench_closes) >= RS_LOOKBACK:
    rs = ((trent_closes[-1]-trent_closes[-RS_LOOKBACK])/trent_closes[-RS_LOOKBACK] -
          (bench_closes[-1]-bench_closes[-RS_LOOKBACK])/bench_closes[-RS_LOOKBACK]) * 100
    print(f"  TRENT RS vs NIFTY (20-bar): {rs:+.3f}%")

print("\n--- Gate-by-gate trace on best bar ---")
# Find the bar closest to 10:15 on that test day
if len(trent_today) > 0:
    target_time = time(10, 15)
    cand_bars = trent_today[trent_today["ts"].dt.time >= time(9, 35)]
    if len(cand_bars) > 0:
        bar = cand_bars.iloc[0]
        print(f"Testing bar at {bar['ts'].time()}: C={bar['close']:.2f} H={bar['high']:.2f} L={bar['low']:.2f} V={int(bar['volume'])}")
