"""True Zerodha intraday-equity round-trip cost vs the repo cost model, and per-symbol position-size degeneracy."""
import json
from auditlib import *
from apex3.strategy.engine import build_active_radar
import backtest_3months as bt


def zerodha(buy, sell, qty, txn_pct=0.00297):
    bt_, st = buy * qty, sell * qty
    brok = min(20.0, 0.0003 * bt_) + min(20.0, 0.0003 * st)
    stt = 0.00025 * st
    txn = txn_pct / 100 * (bt_ + st)
    sebi = 10 / 1e7 * (bt_ + st)
    stamp = 0.00003 * bt_
    gst = 0.18 * (brok + txn + sebi)
    return dict(brokerage=brok, stt=stt, txn=txn, sebi=sebi, stamp=stamp, gst=gst, total=brok + stt + txn + sebi + stamp + gst)


print("=== round-trip cost, flat exit (buy=sell price), by notional ===")
for notional in (27000, 33000, 45000, 47500, 66667, 95000):
    px = 1000.0
    q = int(notional / px)
    z = zerodha(px, px, q)
    z2 = zerodha(px, px, q, txn_pct=0.00325)
    repo = calculate_charges(px, px, q, CFG.costs)['total_charges']
    print(f"notional {q*px:7.0f}: Zerodha(txn .00297%)={z['total']:.2f}  (txn .00325%)={z2['total']:.2f}  repo model={repo:.2f}  "
          f"= {z['total']/(q*px)*100:.4f}% of notional = {z['total']/250*100:.1f}% of Rs250 1R  | brok {z['brokerage']:.2f} stt {z['stt']:.2f} txn {z['txn']:.2f} gst {z['gst']:.2f} stamp {z['stamp']:.2f} sebi {z['sebi']:.3f}")
print("\ncost as fraction of 1R when the RISK cap binds (notional = 250/stop%):")
for sp in (0.0055, 0.0065, 0.0075, 0.0090):
    notional = 250 / sp
    z = zerodha(1000, 1000, int(notional / 1000) or 1)
    c = 0.001065 * notional
    print(f"  stop {sp*100:.2f}% -> notional {notional:7.0f} (slot budget 47,500 {'BINDS' if notional>47500 else 'does not bind'}) cost ~Rs {c:.1f} = {c/250*100:.1f}% of 1R; "
          f"net win at 2R ~ {2-c/250:.2f}R, net loss at stop ~ -{1+c/250:.2f}R, breakeven win rate (stop/target only) = {(1+c/250)/(3)*100:.1f}%")

print("\n=== per-symbol sizing at Rs 25,000 / 1% risk (Rs 250), slot budget Rs 47,500, using last close in scratch_data ===")
RADAR = build_active_radar(CFG.raw_dict)
data = load_preparsed_data(RADAR)
print("symbol      last_px  qty@0.55%  notional  qty@0.90%  notional  Rs-risk-per-share@0.75%  1-share-granularity(% of 1R)  flags")
for s in RADAR:
    px = data[s]['candles'][-1].close
    out = []
    for sp in (0.0055, 0.0090):
        stop = px * (1 - sp)
        q = bt.size_backtest_quantity(entry_price=px, stop_price=round(stop, 2), side=Side.BUY, slot_budget=47500.0, risk_cap=250.0,
                                      target_r=2.0, costs=CFG.costs, spread_bps=4.0, tick_size=0.05)
        out.append((q, q * px))
    rps = px * 0.0075
    gran = rps / 250 * 100
    flags = []
    if out[0][0] < 10 or out[1][0] < 10: flags.append("qty<10 (coarse)")
    if out[1][0] <= 3: flags.append("DEGENERATE qty<=3")
    if px < 300: flags.append("low price: 1 tick = %.1f bps" % (0.05 / px * 1e4))
    print(f"{s:11s} {px:8.2f} {out[0][0]:6d}  {out[0][1]:9.0f} {out[1][0]:8d}  {out[1][1]:9.0f}   {rps:8.2f}                 {gran:5.1f}%                {'; '.join(flags)}")

print("\n=== strategy_oos_report.json (old 15-symbol engine, the only explicit in-sample/out-of-sample split in the repo) ===")
j = json.load(open(os.path.join(ROOT, "strategy_oos_report.json")))
print("split:", j['split'])
for v, d in j['variants'].items():
    for seg in ("in_sample", "out_of_sample", "three_month_period"):
        x = d[seg]
        keys = [k for k in x if not isinstance(x[k], (list, dict))]
        pick = {k: x[k] for k in keys if any(w in k for w in ("trades", "net_pnl", "gross_pnl", "win_rate", "charges", "profit_factor"))}
        print(f"  {v:22s} {seg:20s} {pick}")
print("recommendation:", j['recommendation'])
