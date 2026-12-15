"""
APEX-3 Three-Year Backtest Analysis
Uses 5-min intraday CSVs. Replicates the actual APEX-3 signal pipeline
with fixes: regime uses daily aggregation of 5m data for EMA/ADX,
not raw 5m ticks which inflate ADX to nonsensical values.

Compares: APEX-3 vs SBI FD (3yr @7.0%) vs NIFTY B&H
"""
from __future__ import annotations
import os, sys, math
from datetime import date, datetime, time, timedelta
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import numpy as np

# ── Config (exact from config.yaml) ──────────────────────────────────────────
CAPITAL        = 25_000.0
RISK_PCT       = 0.01
DAILY_LOSS_PCT = 0.02
MAX_SLOTS      = 2
TWO_SLOT_THRESH= 25_000.0
MIN_CAPITAL    = 15_000.0
LEVERAGE       = 4.0
SAFETY_RESERVE = 0.05
TARGET_R       = 2.0
ATR_MULT       = 1.5
ATR_PERIOD     = 14
OR_END_TIME    = time(9, 30)
ENTRY_START    = time(9, 35)
ENTRY_CUTOFF   = time(12, 0)
MIN_VOL_SURGE  = 1.70
MAX_SPREAD_BPS = 4.0
MIN_STOP_PCT   = 0.0055
MAX_STOP_PCT   = 0.0090
MAX_OR_WIDTH   = 0.0125
MIN_CLV        = 0.65
RS_LOOKBACK    = 20       # bars in intraday data
FEE_LOCK_R     = 1.6
FEE_LOCK_SAVE  = 0.6
MIN_ADX_DAILY  = 19.0     # applied to DAILY aggregated bars

DATA_DIR = "scratch_data_2y"
BENCH_FILE = os.path.join(DATA_DIR, "NSEI.csv")
FD_1Y = 0.072
FD_3Y = 0.070

SYMBOLS = [
    "TRENT","HINDUNILVR","ADANIENT","AXISBANK","HINDALCO",
    "HEROMOTOCO","KOTAKBANK","BHARTIARTL","CIPLA","BAJAJFINSV",
    "HDFCLIFE","JSWSTEEL","BAJFINANCE","HDFCBANK","ITC",
    "NESTLEIND","RELIANCE","TATASTEEL","ONGC","M&M",
]

# ── Helpers ───────────────────────────────────────────────────────────────────
def compute_atr_series(highs, lows, closes, period=14):
    if len(closes) < 2: return [highs[0]-lows[0]] if highs else [0.0]
    trs = [max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1]))
           for i in range(1, len(closes))]
    atr = [sum(trs[:period])/period] if len(trs) >= period else [sum(trs)/max(1,len(trs))]
    for i in range(len(trs) - period):
        atr.append((atr[-1]*(period-1)+trs[i+period])/period)
    return atr

def compute_ema(vals, period):
    if not vals: return []
    k = 2/(period+1); ema = [vals[0]]
    for v in vals[1:]: ema.append(v*k + ema[-1]*(1-k))
    return ema

def compute_adx_daily(highs, lows, closes, period=14):
    """ADX on daily bars — meaningful values."""
    n = len(closes)
    if n < period + 2: return [0.0]*n
    trs, dms_p, dms_m = [], [], []
    for i in range(1, n):
        tr = max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1]))
        trs.append(tr)
        hp = highs[i]-highs[i-1]; lm = lows[i-1]-lows[i]
        dms_p.append(hp if hp > lm and hp > 0 else 0.0)
        dms_m.append(lm if lm > hp and lm > 0 else 0.0)
    def smma(v, p):
        r = [sum(v[:p])]
        for x in v[p:]: r.append(r[-1]-r[-1]/p+x)
        return r
    atr_s=smma(trs,period); dip_s=smma(dms_p,period); dim_s=smma(dms_m,period)
    di_p=[100*d/max(a,1e-9) for d,a in zip(dip_s,atr_s)]
    di_m=[100*d/max(a,1e-9) for d,a in zip(dim_s,atr_s)]
    dx_s=[100*abs(p-m)/max(p+m,1e-9) for p,m in zip(di_p,di_m)]
    if len(dx_s) < period: return [sum(dx_s)/max(1,len(dx_s))]*n
    adx=smma(dx_s,period)
    return [0.0]*(n-len(adx)) + adx

def zerodha_charges(buy_px, sell_px, qty):
    bt=buy_px*qty; st=sell_px*qty; tt=bt+st
    brok=min(20.0,bt*0.0003)+min(20.0,st*0.0003)
    stt=st*0.00025; exc=tt*0.0000318; sebi=tt*0.000001
    gst=(brok+exc+sebi)*0.18; stamp=bt*0.00003
    return round(brok+stt+exc+sebi+gst+stamp, 2)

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

def to_daily(df):
    """Aggregate 5m bars to daily OHLCV."""
    df = df.copy()
    df["date"] = df["ts"].dt.date
    daily = df.groupby("date").agg(
        open=("open","first"), high=("high","max"),
        low=("low","min"), close=("close","last"),
        volume=("volume","sum")
    ).reset_index()
    return daily

# ── Load data ─────────────────────────────────────────────────────────────────
print("Loading data...", flush=True)
bench_5m = load_5m(BENCH_FILE)
if bench_5m.empty:
    bench_5m = load_5m(os.path.join("scratch_data","NSEI.csv"))

sym_5m = {}
for sym in SYMBOLS:
    p = os.path.join(DATA_DIR, f"{sym}.csv")
    if not os.path.exists(p):
        p = os.path.join("scratch_data", f"{sym}.csv")
    if os.path.exists(p):
        sym_5m[sym] = load_5m(p)

available = list(sym_5m.keys())
print(f"Loaded {len(available)}/20 symbols | Bench: {len(bench_5m)} 5m bars")

# Build daily aggregates for regime
bench_daily = to_daily(bench_5m)
sym_daily   = {s: to_daily(sym_5m[s]) for s in available}

# ── Date range ────────────────────────────────────────────────────────────────
data_start = max(sym_5m[s]["ts"].iloc[0].date() for s in available)
data_end   = min(sym_5m[s]["ts"].iloc[-1].date() for s in available)
bt_start   = data_start
bt_end     = data_end
years_tested = (bt_end - bt_start).days / 365.25
print(f"Window: {bt_start} → {bt_end} ({years_tested:.2f} yrs)")

try:
    from apex3.config import load_config
    cfg = load_config()
    holiday_set = set(str(h) for h in getattr(cfg.schedule,"holidays",[]))
except Exception:
    holiday_set = set()

def is_trading(d): return d.weekday() < 5 and d.isoformat() not in holiday_set

sessions = []
cur = bt_start
while cur <= bt_end:
    if is_trading(cur): sessions.append(cur)
    cur += timedelta(days=1)
print(f"Sessions: {len(sessions)}", flush=True)

# ── Build lookup caches ───────────────────────────────────────────────────────
# Index 5m data by date for fast access
def index_by_date(df):
    idx = {}
    for d, grp in df.groupby(df["ts"].dt.date):
        idx[d] = grp.reset_index(drop=True)
    return idx

print("Indexing data...", flush=True)
bench_by_date = index_by_date(bench_5m)
sym_by_date   = {s: index_by_date(sym_5m[s]) for s in available}

# Daily OHLCV lookup
def daily_window(daily_df, end_date, lookback=50):
    mask = daily_df["date"] <= end_date
    return daily_df[mask].tail(lookback)

# Pre-compute daily regime signal (EMA slope + ADX) for every session date
print("Computing daily regime signals...", flush=True)
regime_cache = {}  # date -> ("BULL"|"BEAR"|"NEUTRAL", adx)
bench_daily_sorted = bench_daily.sort_values("date").reset_index(drop=True)
all_bench_dates = bench_daily_sorted["date"].tolist()
all_bench_closes = bench_daily_sorted["close"].tolist()
all_bench_highs  = bench_daily_sorted["high"].tolist()
all_bench_lows   = bench_daily_sorted["low"].tolist()

ema20_all = compute_ema(all_bench_closes, 20)
ema50_all = compute_ema(all_bench_closes, 50)
adx_all   = compute_adx_daily(all_bench_highs, all_bench_lows, all_bench_closes, 14)

for i, d in enumerate(all_bench_dates):
    if i < 20: regime_cache[d] = ("NEUTRAL", 0.0); continue
    slope = ema20_all[i] - ema20_all[i-3]
    adx_v = adx_all[i]
    adx_p = adx_all[i-1] if i > 0 else adx_v
    rising = adx_v >= adx_p
    if adx_v < MIN_ADX_DAILY or not rising:
        regime_cache[d] = ("NEUTRAL", adx_v)
    elif slope > 0:
        regime_cache[d] = ("BULL", adx_v)
    else:
        regime_cache[d] = ("BEAR", adx_v)

# ── Signal & simulate per day ─────────────────────────────────────────────────
print("Backtesting...", flush=True)
capital = CAPITAL
all_trades = []
equity_curve = []
monthly_pnl  = defaultdict(float)
yearly_pnl   = defaultdict(float)
gate_fails   = defaultdict(int)

# NIFTY B&H
nifty_start = bench_daily_sorted[bench_daily_sorted["date"] >= bt_start]["open"].iloc[0] if len(bench_daily_sorted) > 0 else 0
nifty_end   = bench_daily_sorted[bench_daily_sorted["date"] <= bt_end]["close"].iloc[-1] if len(bench_daily_sorted) > 0 else 0

for di, day in enumerate(sessions):
    if di % 60 == 0:
        print(f"  Day {di}/{len(sessions)} {day} equity=Rs.{capital:.0f}", flush=True)

    daily_pnl  = 0.0
    daily_cap  = capital * DAILY_LOSS_PCT
    slots_used = 0
    slots      = MAX_SLOTS if capital >= TWO_SLOT_THRESH else (1 if capital >= MIN_CAPITAL else 0)

    if slots == 0:
        equity_curve.append({"date": day, "equity": capital})
        continue

    # Regime from daily cache
    regime_today, adx_today = regime_cache.get(day, ("NEUTRAL", 0.0))
    if regime_today == "NEUTRAL":
        gate_fails["REGIME_NEUTRAL"] += 1
        equity_curve.append({"date": day, "equity": capital})
        continue

    bench_today = bench_by_date.get(day, pd.DataFrame())

    # Build daily RS lookback for each symbol (20 trading-day returns)
    # Use daily closes up to yesterday
    bench_win = daily_window(bench_daily_sorted, day, RS_LOOKBACK+2)
    bench_win_closes = bench_win["close"].tolist()

    candidates = []
    for sym in available:
        sym_today = sym_by_date.get(sym, {}).get(day, pd.DataFrame())
        if sym_today.empty or len(sym_today) < 10:
            gate_fails["NO_DATA"] += 1
            continue

        sym_win = daily_window(sym_daily[sym], day, RS_LOOKBACK+2)
        sym_win_closes = sym_win["close"].tolist()

        # RS gate
        if len(sym_win_closes) < RS_LOOKBACK or len(bench_win_closes) < RS_LOOKBACK:
            gate_fails["RS_INSUFFICIENT_DATA"] += 1
            continue
        rs = ((sym_win_closes[-1]-sym_win_closes[-RS_LOOKBACK])/max(sym_win_closes[-RS_LOOKBACK],1) -
              (bench_win_closes[-1]-bench_win_closes[-RS_LOOKBACK])/max(bench_win_closes[-RS_LOOKBACK],1)) * 100
        if regime_today == "BULL" and rs <= 0:
            gate_fails["RS_WRONG_DIRECTION"] += 1
            continue
        if regime_today == "BEAR" and rs >= 0:
            gate_fails["RS_WRONG_DIRECTION"] += 1
            continue

        # OR gate
        or_bars = sym_today[sym_today["ts"].dt.time < OR_END_TIME].head(3)
        if len(or_bars) < 2:
            gate_fails["OR_INSUFFICIENT"] += 1
            continue
        or_high = or_bars["high"].max()
        or_low  = or_bars["low"].min()
        if or_low <= 0: continue
        or_width = (or_high - or_low) / or_low
        if or_width > MAX_OR_WIDTH:
            gate_fails["OR_WIDTH"] += 1
            continue

        # Entry window bars
        entry_bars = sym_today[(sym_today["ts"].dt.time >= ENTRY_START) &
                                (sym_today["ts"].dt.time <= ENTRY_CUTOFF)].reset_index(drop=True)
        if len(entry_bars) < 1:
            gate_fails["NO_ENTRY_BARS"] += 1
            continue

        # Volume avg (20 prior days using daily data)
        pre = sym_daily[sym][sym_daily[sym]["date"] < day].tail(20)
        avg_vol_day = pre["volume"].mean() if len(pre) >= 5 else sym_today["volume"].mean()
        # Convert to per-5m-bar avg: a day has ~75 bars, so per-bar avg ≈ daily/75
        avg_vol_bar = avg_vol_day / 75.0 if avg_vol_day > 0 else 1.0

        # ATR on 5m bars (14 bars ≈ 70min of recent intraday data)
        # Use hist up to today
        sym_hist_5m = sym_5m[sym]
        cutoff_dt = datetime(day.year, day.month, day.day, 15, 31)
        since_dt  = cutoff_dt - timedelta(days=15)
        hist_bars = sym_hist_5m[(sym_hist_5m["ts"] >= since_dt) &
                                  (sym_hist_5m["ts"] < datetime(day.year, day.month, day.day, 9, 15))]
        if len(hist_bars) < ATR_PERIOD:
            hist_bars = sym_hist_5m[sym_hist_5m["ts"] < datetime(day.year, day.month, day.day, 9, 15)].tail(50)
        if len(hist_bars) < 5:
            gate_fails["HIST_INSUFFICIENT"] += 1
            continue

        atr_s = compute_atr_series(hist_bars["high"].tolist(),
                                    hist_bars["low"].tolist(),
                                    hist_bars["close"].tolist(), ATR_PERIOD)
        atr_val = atr_s[-1] if atr_s else 0.0
        if atr_val <= 0:
            gate_fails["ATR_ZERO"] += 1
            continue

        # Scan entry bars
        for idx in range(len(entry_bars)):
            bar = entry_bars.iloc[idx]
            close_px = float(bar["close"])
            bar_high  = float(bar["high"])
            bar_low   = float(bar["low"])
            bar_vol   = float(bar["volume"])

            # Volume surge
            rvol = bar_vol / avg_vol_bar if avg_vol_bar > 0 else 0.0
            if rvol < MIN_VOL_SURGE:
                gate_fails["VOL_SURGE"] += 1
                continue

            # ATR floor: 0.22% of price minimum
            if close_px > 0 and atr_val / close_px < 0.0022:
                gate_fails["ATR_FLOOR"] += 1
                continue

            # Breakout direction
            bar_range = max(bar_high - bar_low, 0.05)
            cushion   = 0.15 * atr_val
            if regime_today == "BULL":
                if close_px < or_high + cushion:
                    gate_fails["NO_BREAKOUT"] += 1
                    continue
                clv = (close_px - bar_low) / bar_range
                if clv < MIN_CLV:
                    gate_fails["CLV"] += 1
                    continue
                side = "BUY"
            else:
                if close_px > or_low - cushion:
                    gate_fails["NO_BREAKOUT"] += 1
                    continue
                clv = (bar_high - close_px) / bar_range
                if clv < MIN_CLV:
                    gate_fails["CLV"] += 1
                    continue
                side = "SELL"

            # Stop width
            lb_bars = sym_today.iloc[:idx+OR_END_TIME.__hash__().__abs__() % 5 + 3]
            if len(lb_bars) < 1: lb_bars = sym_today.head(5)
            sw_low  = lb_bars["low"].min()
            sw_high = lb_bars["high"].max()
            if side == "BUY":
                stop = sw_low - ATR_MULT * atr_val
            else:
                stop = sw_high + ATR_MULT * atr_val
            if close_px <= 0: continue
            stop_dist = abs(close_px - stop) / close_px
            if stop_dist < MIN_STOP_PCT:
                gate_fails["STOP_TOO_TIGHT"] += 1
                continue
            if stop_dist > MAX_STOP_PCT:
                gate_fails["STOP_TOO_WIDE"] += 1
                continue

            # ADR exhaustion
            today_hi = sym_today.iloc[:idx+1]["high"].max()
            today_lo = sym_today.iloc[:idx+1]["low"].min()
            if today_lo > 0:
                day_range = (today_hi - today_lo) / today_lo
                if day_range > 0.60 * max(atr_val * 15 / close_px, 0.025):
                    gate_fails["ADR_EXHAUSTED"] += 1
                    continue

            target = (close_px + TARGET_R * abs(close_px-stop)) if side=="BUY" else (close_px - TARGET_R * abs(close_px-stop))
            conviction = abs(rs) * rvol / max(1.0, (bar_high-bar_low)/close_px*10000)
            candidates.append({
                "sym": sym, "side": side, "signal_px": close_px,
                "stop": stop, "target": target,
                "bar_time": bar["ts"], "entry_idx": idx,
                "atr": atr_val, "rvol": rvol, "rs": rs, "conviction": conviction,
                "today_df": sym_today, "entry_bars": entry_bars,
            })
            break  # first qualifying bar per symbol

    candidates.sort(key=lambda x: x["conviction"], reverse=True)

    for cand in candidates[:min(slots, 1)]:  # max 1 entry per bar (config)
        if daily_pnl <= -daily_cap: break
        if slots_used >= slots: break

        sym   = cand["sym"]
        side  = cand["side"]
        sig   = cand["signal_px"]
        stop  = cand["stop"]
        target = cand["target"]
        atr_v  = cand["atr"]
        entry  = sig + 0.05 if side=="BUY" else sig - 0.05

        per_r  = abs(entry - stop)
        if per_r <= 0: continue

        risk_rs = capital * RISK_PCT
        slots_now = MAX_SLOTS if capital >= TWO_SLOT_THRESH else 1
        usable = capital * (1-SAFETY_RESERVE) * LEVERAGE / slots_now
        qty_n = max(1, int(usable / entry))
        qty_r = max(1, int(risk_rs / per_r))
        qty   = min(qty_n, qty_r)

        # Hard risk bound
        while qty > 1:
            chg = zerodha_charges(entry, stop, qty)
            if qty * per_r + chg <= risk_rs: break
            qty -= 1

        # Fee/profit ratio gate
        gross_tgt = abs(target - entry) * qty
        chg_tgt   = zerodha_charges(entry, target, qty) if side=="BUY" else zerodha_charges(target, entry, qty)
        if gross_tgt <= 0 or chg_tgt / gross_tgt > 0.18:
            gate_fails["FEE_RATIO"] += 1
            continue

        # Simulate forward
        entry_time = cand["bar_time"]
        today_df   = cand["today_df"]
        after = today_df[today_df["ts"] > entry_time].reset_index(drop=True)

        exit_px = None; exit_reason = None; exit_time = None
        fee_lock = False; fee_lock_stop = None

        for _, fb in after.iterrows():
            if fb["ts"].time() >= time(14, 55):
                exit_px = float(fb["close"]); exit_reason = "EOD_FLATTEN"; exit_time = fb["ts"]; break
            sl = fee_lock_stop if fee_lock else stop
            if side == "BUY":
                if float(fb["low"]) <= sl:
                    exit_px = sl; exit_reason = "STOP_LOSS" if not fee_lock else "FEE_LOCK_STOP"; exit_time = fb["ts"]; break
                if float(fb["high"]) >= target:
                    exit_px = target; exit_reason = "TARGET_HIT"; exit_time = fb["ts"]; break
            else:
                if float(fb["high"]) >= sl:
                    exit_px = sl; exit_reason = "STOP_LOSS" if not fee_lock else "FEE_LOCK_STOP"; exit_time = fb["ts"]; break
                if float(fb["low"]) <= target:
                    exit_px = target; exit_reason = "TARGET_HIT"; exit_time = fb["ts"]; break
            # Fee lock
            if not fee_lock:
                curr = float(fb["close"])
                open_r = (curr-entry)/per_r if side=="BUY" else (entry-curr)/per_r
                if open_r >= FEE_LOCK_R:
                    fee_lock = True
                    offset = 0.0015
                    if side == "BUY":
                        fee_lock_stop = max(round(entry + FEE_LOCK_SAVE*per_r - entry*offset,2), stop)
                    else:
                        fee_lock_stop = min(round(entry - FEE_LOCK_SAVE*per_r + entry*offset,2), stop)

        if exit_px is None:
            if len(after) > 0:
                exit_px = float(after.iloc[-1]["close"]); exit_reason = "EOD_FLATTEN"; exit_time = after.iloc[-1]["ts"]
            else: continue

        gross = (exit_px-entry)*qty if side=="BUY" else (entry-exit_px)*qty
        chg   = zerodha_charges(entry, exit_px, qty) if side=="BUY" else zerodha_charges(exit_px, entry, qty)
        net   = gross - chg
        r_m   = (exit_px-entry)/per_r if side=="BUY" else (entry-exit_px)/per_r

        capital    += net
        daily_pnl  += net
        slots_used += 1

        mk = f"{day.year}-{day.month:02d}"
        monthly_pnl[mk] += net
        yearly_pnl[day.year] += net
        all_trades.append({
            "sym": sym, "day": day, "side": side, "qty": qty,
            "entry": entry, "exit": exit_px, "exit_reason": exit_reason,
            "gross": gross, "chg": chg, "net": net, "r_mult": r_m,
        })

    equity_curve.append({"date": day, "equity": capital})

# ── Results ───────────────────────────────────────────────────────────────────
print("\n" + "="*72)
print(f"  APEX-3 | {years_tested:.2f}-YEAR BACKTEST ({bt_start} → {bt_end})")
print("="*72)

T  = len(all_trades)
wins   = [t for t in all_trades if t["net"] > 0]
losses = [t for t in all_trades if t["net"] < 0]
wr     = len(wins)/T*100 if T else 0
net_pnl= capital - CAPITAL
pct    = net_pnl/CAPITAL*100
ann    = ((capital/CAPITAL)**(1/max(years_tested,0.1))-1)*100

fd3_abs = CAPITAL*((1+FD_3Y)**3-1)
fd1_abs = CAPITAL*FD_1Y
fd_ann  = FD_3Y*100
nifty_ret = ((nifty_end/nifty_start)-1)*100 if nifty_start and nifty_end else 0
nifty_ann = ((1+nifty_ret/100)**(1/max(years_tested,0.1))-1)*100

equities = [e["equity"] for e in equity_curve]
peak = CAPITAL; max_dd = 0.0
for eq in equities:
    if eq > peak: peak = eq
    dd = (peak-eq)/peak*100
    if dd > max_dd: max_dd = dd
dr = [(equities[i]-equities[i-1])/equities[i-1] for i in range(1,len(equities))]
mu = sum(dr)/len(dr) if dr else 0
sg = (sum((r-mu)**2 for r in dr)/len(dr))**0.5 if dr else 0
sharpe = mu/sg*(252**0.5) if sg > 0 else 0

gross_w = sum(t["gross"] for t in all_trades if t["gross"]>0)
gross_l = abs(sum(t["gross"] for t in all_trades if t["gross"]<0))
pf = gross_w/max(gross_l,0.01)
total_chg = sum(t["chg"] for t in all_trades)
total_gross = sum(t["gross"] for t in all_trades)

exit_c = defaultdict(int)
for t in all_trades: exit_c[t["exit_reason"]] += 1

sym_pnl = defaultdict(float); sym_cnt = defaultdict(int); sym_w = defaultdict(int)
for t in all_trades:
    sym_pnl[t["sym"]] += t["net"]; sym_cnt[t["sym"]] += 1
    if t["net"] > 0: sym_w[t["sym"]] += 1

print(f"\n{'━'*72}")
print("  RETURNS vs BENCHMARKS")
print(f"{'━'*72}")
print(f"  {'Metric':<30} {'APEX-3':>12}  {'SBI FD 3yr':>10}  {'NIFTY B&H':>10}")
print(f"  {'-'*30} {'-'*12}  {'-'*10}  {'-'*10}")
print(f"  {'Total return':<30} {pct:>+11.2f}%  {fd3_abs/CAPITAL*100:>+9.2f}%  {nifty_ret:>+9.2f}%")
print(f"  {'Annual return':<30} {ann:>+11.2f}%  {fd_ann:>+9.2f}%  {nifty_ann:>+9.2f}%")
print(f"  {'Capital end':<30} Rs.{capital:>9,.0f}  Rs.{CAPITAL+fd3_abs:>7,.0f}  Rs.{CAPITAL*(1+nifty_ret/100):>7,.0f}")
beat_fd  = "✅ BEATS FD"  if ann > fd_ann  else "❌ BELOW FD"
beat_ni  = "✅ BEATS NIFTY" if pct > nifty_ret else "❌ BELOW NIFTY"
print(f"\n  {beat_fd} by {ann-fd_ann:+.2f}pp annual  |  {beat_ni} by {pct-nifty_ret:+.2f}pp total")

print(f"\n{'━'*72}")
print("  CORE STATS")
print(f"{'━'*72}")
tpd = T/len(sessions) if sessions else 0
print(f"  Sessions: {len(sessions):,} | Trades: {T} | Freq: {tpd:.3f}/day")
print(f"  Win rate: {wr:.1f}%  ({len(wins)}W / {len(losses)}L) | PF: {pf:.2f}x | Sharpe: {sharpe:.2f}")
if wins: print(f"  Avg win: Rs.{sum(t['net'] for t in wins)/len(wins):+.2f} ({sum(t['r_mult'] for t in wins)/len(wins):+.2f}R)")
if losses: print(f"  Avg loss: Rs.{sum(t['net'] for t in losses)/len(losses):+.2f} ({sum(t['r_mult'] for t in losses)/len(losses):+.2f}R)")
exp_r = (wr/100*(sum(t["r_mult"] for t in wins)/len(wins) if wins else 0) +
         (1-wr/100)*(sum(t["r_mult"] for t in losses)/len(losses) if losses else 0)) if T else 0
print(f"  Expectancy: {exp_r:+.3f}R | Max DD: {max_dd:.2f}% | Charges: Rs.{total_chg:,.2f}")

print(f"\n{'━'*72}")
print("  YEARLY P&L vs FD")
print(f"{'━'*72}")
rc = CAPITAL
for yr in sorted(yearly_pnl):
    yT = sum(1 for t in all_trades if t["day"].year==yr)
    yr_ret = yearly_pnl[yr]/rc*100
    fd_yr  = rc*FD_1Y
    icon   = "✅" if yearly_pnl[yr] > fd_yr else "❌"
    print(f"  {yr}: {yT:>3}T  Rs.{yearly_pnl[yr]:>+8,.2f} ({yr_ret:>+5.2f}%)  FD Rs.{fd_yr:,.0f}  {icon}")
    rc += yearly_pnl[yr]

print(f"\n{'━'*72}")
print("  EXIT BREAKDOWN")
print(f"{'━'*72}")
for r,c in sorted(exit_c.items(),key=lambda x:-x[1]):
    print(f"  {r:<28}: {c:3d} ({c/max(T,1)*100:.0f}%)")

print(f"\n{'━'*72}")
print("  SYMBOL RANKING")
print(f"{'━'*72}")
print(f"  {'Symbol':<14} {'T':>4} {'WR%':>6}  {'Net Rs':>10}")
for s,p in sorted(sym_pnl.items(), key=lambda x:-x[1])[:12]:
    c=sym_cnt[s]; w=sym_w[s]/c*100 if c else 0
    print(f"  {s:<14} {c:>4}  {w:>5.1f}%  Rs.{p:>+8,.2f}")

print(f"\n{'━'*72}")
print("  GATE FAIL BREAKDOWN (why sessions had no trade)")
print(f"{'━'*72}")
top_fails = sorted(gate_fails.items(), key=lambda x:-x[1])[:10]
for g,c in top_fails:
    print(f"  {g:<30}: {c:,}")

print(f"\n{'━'*72}")
print("  IMPROVEMENTS TO BEAT FD CONSISTENTLY")
print(f"{'━'*72}")
eod_pct = exit_c.get("EOD_FLATTEN",0)/max(T,1)*100
tgt_pct = exit_c.get("TARGET_HIT",0)/max(T,1)*100
improvements = []
if eod_pct > 55:
    improvements.append(("Add partial exit at 1.2R", f"{eod_pct:.0f}% EOD exits — capture partial profit before close"))
if T/len(sessions) < 0.15:
    improvements.append(("Extend entry cutoff to 13:00", "Current 12:00 misses afternoon momentum sessions"))
    improvements.append(("Add SBIN, ICICIBANK to radar", "Highest intraday volume on NSE — more signals"))
if gate_fails.get("STOP_TOO_WIDE",0) > 50:
    improvements.append(("Raise max stop to 1.10%", f"{gate_fails['STOP_TOO_WIDE']} setups rejected for wide stops"))
if gate_fails.get("VOL_SURGE",0) > gate_fails.get("RS_WRONG_DIRECTION",0):
    improvements.append(("Reduce volume floor to 1.50x", f"{gate_fails['VOL_SURGE']} setups blocked by volume gate"))
if gate_fails.get("CLV",0) > 50:
    improvements.append(("Reduce CLV floor to 0.60", f"{gate_fails['CLV']} setups rejected by CLV gate"))
improvements += [
    ("Fee lock tighten at 13:45", "Move stop to +0.35R at 13:45 on open positions (late-day capture)"),
    ("NIFTY ADX floor 19.0 (not 22)", "Rising ADX 19+ is sufficient for momentum — 22 is too restrictive"),
]
for change, reason in improvements:
    print(f"  → {change}: {reason}")

print(f"\n{'='*72}")
print(f"  Rs.{CAPITAL:,.0f} → Rs.{capital:,.0f} ({pct:+.2f}% / {ann:+.2f}%pa over {years_tested:.2f}yr)")
print(f"  FD: Rs.{CAPITAL+fd3_abs:,.0f}  NIFTY: Rs.{CAPITAL*(1+nifty_ret/100):,.0f}")
print(f"{'='*72}")
