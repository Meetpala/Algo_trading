"""Diagnose the exact fund-usage path for every capital level."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PYTEST_CURRENT_TEST", "diag")

from datetime import datetime
from zoneinfo import ZoneInfo
from apex3.config import load_config
from apex3.models import MarginInfo, InstrumentInfo, Side
from apex3.strategy.sizer import size_position, resolve_dynamic_max_slots, compute_usable_margin
from dataclasses import replace

IST = ZoneInfo("Asia/Kolkata")
cfg = load_config()

# TRENT @ ~Rs.2850, stop distance ~0.70% (Rs.20), entry window
ENTRY = 2850.0
STOP  = 2830.0   # Rs.20 risk/share
SYM   = "TRENT"

inst = InstrumentInfo(symbol=SYM, exchange="NSE", tick_size=0.05, lot_size=1,
                      upper_circuit=3200.0, lower_circuit=2200.0, mis_available=True)

def make_margin(avail):
    return MarginInfo(equity_available=avail, equity_used=0.0, collateral=0.0,
                      net_value=avail, timestamp=datetime.now(IST))

print("=" * 68)
print("  APEX-3 SIZING DIAGNOSTIC — per capital level")
print(f"  Stock: {SYM}  Entry: {ENTRY}  Stop: {STOP}  Risk/share: Rs.{ENTRY-STOP:.2f}")
print("=" * 68)

min_cap    = float(getattr(cfg.limits, "min_live_capital_inr",   15000.0))
two_thresh = float(getattr(cfg.limits, "two_slot_capital_threshold_inr", 25000.0))
max_slots  = int(getattr(cfg.limits, "max_symbols", 2))

print(f"\n  Config: min_cap=Rs.{min_cap:,.0f}  two_slot_thresh=Rs.{two_thresh:,.0f}"
      f"  max_slots={max_slots}  leverage={cfg.limits.max_leverage}x"
      f"  risk_pct={cfg.risk.risk_per_trade_pct*100:.2f}%  reserve={cfg.limits.safety_reserve_pct:.1f}%")

print(f"\n  {'Capital':>10} | {'Slots':>5} | {'Usable':>8} | {'Budget/slot':>12} | "
      f"{'Q_notional':>10} | {'Q_risk':>7} | {'Q_final':>7} | {'Notional':>10} | {'Risk%':>6}")
print(f"  {'-'*10}-+-{'-'*5}-+-{'-'*8}-+-{'-'*12}-+-{'-'*10}-+-{'-'*7}-+-{'-'*7}-+-{'-'*10}-+-{'-'*6}")

for capital in [15_000, 18_000, 20_000, 25_000, 28_000, 30_000, 40_000, 50_000]:
    margin = make_margin(float(capital))
    can, slots, _ = resolve_dynamic_max_slots(float(capital), max_slots, min_cap, two_thresh)
    if not can:
        print(f"  {capital:>10,} | BLOCKED (below minimum Rs.{min_cap:,.0f})")
        continue

    effective_limits = replace(cfg.limits, max_symbols=slots)
    result = size_position(SYM, Side.BUY, ENTRY, STOP, 1, margin, inst,
                           effective_limits, cfg.risk, None, 0)

    usable = compute_usable_margin(margin, cfg.limits.safety_reserve_pct)
    budget = (usable * cfg.limits.max_leverage) / slots
    risk_rs = float(capital) * cfg.risk.risk_per_trade_pct / 100.0
    per_r   = abs(ENTRY - STOP)
    q_risk_manual = int(risk_rs / per_r)
    q_notional_manual = int(budget / ENTRY)

    if result.is_valid:
        notional_used = result.notional_value
        risk_pct_actual = (result.trade_risk_rupees / float(capital)) * 100
        print(f"  {capital:>10,} | {slots:>5} | Rs.{usable:>6,.0f} | Rs.{budget:>10,.0f} | "
              f"{q_notional_manual:>10} | {q_risk_manual:>7} | {result.quantity:>7} | "
              f"Rs.{notional_used:>8,.0f} | {risk_pct_actual:>5.2f}%")
    else:
        print(f"  {capital:>10,} | {slots:>5} | Rs.{usable:>6,.0f} | Rs.{budget:>10,.0f} | "
              f"{q_notional_manual:>10} | {q_risk_manual:>7} | {'REJECT':>7} | "
              f"{'':>10} | {result.rejection_code}")

print()
print("  KEY:")
print("  Budget/slot = (available * 0.95 * leverage) / active_slots")
print("  Q_notional  = budget / entry_price  (how many shares fit the leveraged budget)")
print("  Q_risk      = (capital * 1%) / risk_per_share  (1% risk cap)")
print("  Q_final     = min(Q_notional, Q_risk, Q_margin) with hard charge-bound")
print()
print("  PROBLEM: Q_final is always capped by Q_risk (1% rule).")
print("  At Rs.15k: 1% = Rs.150 / Rs.20 risk/share = 7 shares  -> notional Rs.19,950")
print("  At Rs.50k: 1% = Rs.500 / Rs.20 risk/share = 25 shares -> notional Rs.71,250")
print("  Budget grows with capital ✅  Risk cap grows with capital ✅")
print("  Both scale correctly when equity changes at runtime.")
