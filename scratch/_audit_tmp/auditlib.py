"""Shared helpers for the profitability-evidence audit. Read-only w.r.t. the repo."""
import os, sys, math, json
from datetime import time, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
OUT = os.path.join(ROOT, "scratch", "_audit_tmp")

from apex3.config import load_config
from apex3.models import Side
from apex3.strategy.trail import compute_initial_stop_and_target, calculate_target_price
from apex3.indicators.atr import compute_atr
from backtest_engine import calculate_charges
from backtest_3months import load_preparsed_data, apply_adverse_spread

CFG = load_config()
TICK = 0.05


def adverse(price, exit_or_entry_side, bps):
    """Move price adversely by bps for an order on `side` (BUY pays more, SELL gets less); tick-rounded adversely."""
    raw = price * (1 + bps / 1e4) if exit_or_entry_side == Side.BUY else price * (1 - bps / 1e4)
    t = raw / TICK
    t = math.ceil(t - 1e-10) if exit_or_entry_side == Side.BUY else math.floor(t + 1e-10)
    return round(t * TICK, 2)


def bt_levels(data, sym, side, entry_idx, sig_px):
    """Re-derive the backtest's stop/target for a trade whose entry bar index is entry_idx (signal bar = entry_idx-1)."""
    c = data[sym]['candles']
    s_idx = entry_idx - 1
    hist = c[max(0, s_idx - 60): s_idx + 1]
    atr = compute_atr([x.high for x in hist], [x.low for x in hist], [x.close for x in hist], period=14)[-1]
    sw = hist[-5:]
    lv = compute_initial_stop_and_target(side=side, entry_price=sig_px, swing_low_5=min(x.low for x in sw),
                                         swing_high_5=max(x.high for x in sw), atr14=atr, cfg=CFG.raw_dict)
    tgt = calculate_target_price(side=side, entry_price=sig_px, initial_stop=lv.initial_stop, target_r=2.0, tick_size=0.05)
    return lv.initial_stop, tgt, atr


def walk_trade(data, sym, side, entry_idx, entry_price, stop, target, qty, *,
               stop_slip_bps=2.0, gap_slip_bps=3.0, eod_slip_bps=2.0, eod_at="close",
               target_through_ticks=0, sl_limit_buf=0.0025, target_first=False):
    """Walk 5m bars from the entry bar. Mirrors backtest_3months.py:742-852 when called with defaults.
    Returns dict(exit_idx, exit_price, reason, gross, charges, net, both_in_bar_count, mfe_r)."""
    c = data[sym]['candles']
    day = c[entry_idx].timestamp.date()
    cur_stop = stop
    r = abs(entry_price - stop)
    fee_lock = False
    both = 0
    exit_side = Side.SELL if side == Side.BUY else Side.BUY
    i = entry_idx
    mfe = 0.0
    while i < len(c) and c[i].timestamp.date() == day:
        b = c[i]
        bt = b.timestamp.time()
        px = None; reason = None
        if eod_at == "open" and bt >= time(14, 55):
            px = adverse(b.open, exit_side, eod_slip_bps); reason = "EOD_1455_OPEN"
        else:
            if side == Side.BUY:
                stop_hit = b.low <= cur_stop
                tgt_hit = b.high >= target + target_through_ticks * TICK
                gap = b.open < cur_stop * (1 - sl_limit_buf)
                raw = min(cur_stop, b.open)
            else:
                stop_hit = b.high >= cur_stop
                tgt_hit = b.low <= target - target_through_ticks * TICK
                gap = b.open > cur_stop * (1 + sl_limit_buf)
                raw = max(cur_stop, b.open)
            if stop_hit and tgt_hit:
                both += 1
            if stop_hit and not (target_first and tgt_hit):
                if gap:
                    px = adverse(b.open, exit_side, gap_slip_bps); reason = "GAP_STOP" + ("_LOCK" if fee_lock else "")
                else:
                    px = adverse(raw, exit_side, stop_slip_bps); reason = "FEE_LOCK_STOP" if fee_lock else "STOP_LOSS"
            elif tgt_hit:
                px = target; reason = "TARGET_HIT"
            if px is None and bt >= time(14, 55):
                px = adverse(b.close, exit_side, eod_slip_bps); reason = "EOD_1455_CLOSE"
        if px is not None:
            buy_p = entry_price if side == Side.BUY else px
            sell_p = px if side == Side.BUY else entry_price
            gross = (sell_p - buy_p) * qty
            ch = calculate_charges(buy_p, sell_p, qty, CFG.costs)['total_charges']
            return dict(exit_idx=i, exit_time=b.timestamp, exit_price=px, reason=reason, gross=round(gross, 2),
                        charges=ch, net=round(gross - ch, 2), both=both, r_rupees=r * qty, mfe_r=mfe)
        if side == Side.BUY:
            ur = (b.close - entry_price) / r; fr = (b.high - entry_price) / r
        else:
            ur = (entry_price - b.close) / r; fr = (entry_price - b.low) / r
        mfe = max(mfe, fr)
        if not fee_lock:
            lock = None
            if fr >= 1.60: lock = 0.60
            elif bt >= time(14, 15) and ur >= 1.15: lock = 0.35
            if lock is not None:
                fee_lock = True
                if side == Side.BUY:
                    cand = round(math.ceil(max(entry_price * 1.0015, entry_price + lock * r) / 0.05) * 0.05, 2)
                    if cand > cur_stop: cur_stop = cand
                else:
                    cand = round(math.floor(min(entry_price * 0.9985, entry_price - lock * r) / 0.05) * 0.05, 2)
                    if cand < cur_stop: cur_stop = cand
        i += 1
    # ran out of bars (session without a 14:55 bar): exit at last close
    b = c[i - 1]
    px = adverse(b.close, exit_side, eod_slip_bps)
    buy_p = entry_price if side == Side.BUY else px
    sell_p = px if side == Side.BUY else entry_price
    gross = (sell_p - buy_p) * qty
    ch = calculate_charges(buy_p, sell_p, qty, CFG.costs)['total_charges']
    return dict(exit_idx=i - 1, exit_time=b.timestamp, exit_price=px, reason="EOD_LAST_BAR", gross=round(gross, 2),
                charges=ch, net=round(gross - ch, 2), both=both, r_rupees=r * qty, mfe_r=mfe)


def stats(nets, label=""):
    n = len(nets)
    if n == 0:
        return f"{label}: n=0"
    mu = sum(nets) / n
    sd = math.sqrt(sum((x - mu) ** 2 for x in nets) / (n - 1)) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n else 0.0
    w = sum(1 for x in nets if x > 0)
    return f"{label}: n={n} wins={w} ({w/n*100:.0f}%) net={sum(nets):+.2f} exp/trade={mu:+.2f} sd={sd:.1f} se={se:.1f}"
