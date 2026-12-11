"""Haircut re-computation of the reproduced 1-year trade list (scratch/_audit_tmp/rerun_1y_result.json)."""
import json, random, math, collections
from auditlib import *

res = json.load(open(os.path.join(OUT, "rerun_1y_result.json")))
trades = res['trades']
syms = sorted(set(t['symbol'] for t in trades))
data = load_preparsed_data(syms)


def find_entry_idx(t):
    c = data[t['symbol']]['candles']
    for i, x in enumerate(c):
        if x.timestamp.strftime('%Y-%m-%d') == t['date'] and x.timestamp.strftime('%H:%M') == t['entry_time']:
            return i
    raise KeyError(t)


rows = []
for t in trades:
    side = Side.BUY if t['side'] == 'BUY' else Side.SELL
    ei = find_entry_idx(t)
    stop, tgt, atr = bt_levels(data, t['symbol'], side, ei, t['signal_price'])
    rows.append(dict(t=t, side=side, ei=ei, stop=stop, tgt=tgt, atr=atr))


def run(label, entry_fn, **kw):
    nets = []
    out = []
    for r in rows:
        t = r['t']
        c = data[t['symbol']]['candles']
        ep = entry_fn(r, c)
        w = walk_trade(data, t['symbol'], r['side'], r['ei'], ep, r['stop'], r['tgt'], t['qty'], **kw)
        nets.append(w['net'])
        out.append((r, ep, w))
    gross = sum(w['gross'] for _, _, w in out)
    ch = sum(w['charges'] for _, _, w in out)
    print(f"{label:58s} gross={gross:+9.2f} charges={ch:7.2f} | " + stats(nets, "net"))
    return out


print("=== sanity: my walker with backtest assumptions must reproduce the backtest ===")
base = run("A. backtest assumptions (replica)", lambda r, c: r['t']['entry_price'])
mism = [(r['t']['date'], r['t']['symbol'], r['t']['net_pnl'], w['net'], r['t']['exit_reason'], w['reason'])
        for r, ep, w in base if abs(r['t']['net_pnl'] - w['net']) > 0.02]
print("mismatches vs backtest trade list:", mism)
print("bars where stop AND target were both inside the same bar (any trade):", sum(w['both'] for _, _, w in base))

print("\n=== per-trade detail (backtest assumptions) ===")
print("date       sym        side qty  sig      entry    nextopen stop     tgt      stop%  notional riskRs exit           net     mfeR  open_vs_sig_bps")
for r, ep, w in base:
    t = r['t']
    c = data[t['symbol']]['candles']
    o = c[r['ei']].open
    sgn = 1 if r['side'] == Side.BUY else -1
    print(f"{t['date']} {t['symbol']:10s} {t['side']:4s} {t['qty']:3d} {t['signal_price']:8.2f} {ep:8.2f} {o:8.2f} {r['stop']:8.2f} {r['tgt']:8.2f} "
          f"{abs(t['signal_price']-r['stop'])/t['signal_price']*100:5.2f} {t['qty']*ep:8.0f} {w['r_rupees']:6.0f} {w['reason']:14s} {w['net']:+7.2f} {w['mfe_r']:5.2f} "
          f"{sgn*(o-t['signal_price'])/t['signal_price']*1e4:+6.1f}")
avg_not = sum(r['t']['qty'] * r['t']['entry_price'] for r in rows) / len(rows)
avg_risk = sum(w['r_rupees'] for _, _, w in base) / len(base)
print(f"avg notional Rs {avg_not:.0f}; avg gross 1R risk Rs {avg_risk:.0f}; avg charges Rs {sum(w['charges'] for _,_,w in base)/len(base):.2f}")

print("\n=== live limit-price fill check (engine.py:2141-2153: limit = signal close +/- 1 tick, capped at 0.15%) ===")
nf = 0
for r in rows:
    t = r['t']
    b = data[t['symbol']]['candles'][r['ei']]
    lim = t['signal_price'] + TICK if r['side'] == Side.BUY else t['signal_price'] - TICK
    ok_open = (b.open <= lim + 1e-9) if r['side'] == Side.BUY else (b.open >= lim - 1e-9)
    touched = (b.low <= lim + 1e-9) if r['side'] == Side.BUY else (b.high >= lim - 1e-9)
    r['live_fill_open'] = ok_open
    r['live_touch'] = touched
    nf += (not ok_open)
print(f"trades whose next-bar OPEN is already beyond the live limit (sig +/- 1 tick): {nf}/{len(rows)}; never touched within the whole next bar: {sum(1 for r in rows if not r['live_touch'])}")
print(stats([w['net'] for r, ep, w in base if r['live_fill_open']], "  bt net of trades that WOULD fill at open under live limit"))
print(stats([w['net'] for r, ep, w in base if not r['live_fill_open']], "  bt net of trades that would NOT fill at open under live limit"))

print("\n=== haircut scenarios ===")


def e_open(bps):
    return lambda r, c: adverse(c[r['ei']].open, r['side'], bps)


run("B. entry = next open + 5bps (no 0.15% cap), rest as bt", e_open(5.0))
run("C. B + stop/fee-lock-stop fills 5bps worse, gap 5bps", e_open(5.0), stop_slip_bps=5.0, gap_slip_bps=5.0)
h = run("D. C + EOD exit also 5bps (marketable order) [HEADLINE]", e_open(5.0), stop_slip_bps=5.0, gap_slip_bps=5.0, eod_slip_bps=5.0)
run("E. D + EOD at 14:55 bar OPEN (live squares off 14:55)", e_open(5.0), stop_slip_bps=5.0, gap_slip_bps=5.0, eod_slip_bps=5.0, eod_at="open")
run("F. D + target needs 1-tick trade-through", e_open(5.0), stop_slip_bps=5.0, gap_slip_bps=5.0, eod_slip_bps=5.0, target_through_ticks=1)
run("G. E + F combined", e_open(5.0), stop_slip_bps=5.0, gap_slip_bps=5.0, eod_slip_bps=5.0, eod_at="open", target_through_ticks=1)
run("H. 10bps entry/stop/EOD, EOD at open, 1-tick through", e_open(10.0), stop_slip_bps=10.0, gap_slip_bps=10.0, eod_slip_bps=10.0, eod_at="open", target_through_ticks=1)
run("I. best-case ordering (target first) + bt assumptions", lambda r, c: r['t']['entry_price'], target_first=True)

print("\n=== fragility: how close were the target hits? (target moved farther by x bps of price) ===")
for r, ep, w in base:
    if w['reason'] == 'TARGET_HIT':
        t = r['t']
        c = data[t['symbol']]['candles']
        day = c[r['ei']].timestamp.date()
        bars = [x for x in c[r['ei']:r['ei'] + 80] if x.timestamp.date() == day and x.timestamp.time() < time(14, 55)]
        best = max(x.high for x in bars) if r['side'] == Side.BUY else min(x.low for x in bars)
        over = (best - r['tgt']) if r['side'] == Side.BUY else (r['tgt'] - best)
        print(f"  {t['date']} {t['symbol']:10s} target {r['tgt']:.2f}; session extreme after entry (to 14:55) {best:.2f} -> cleared target by {over:.2f} ({over/r['tgt']*1e4:.1f} bps)")
_orig = [r['tgt'] for r in rows]
for bps in (3, 5, 10):
    for r, o in zip(rows, _orig):
        r['tgt'] = round(o * (1 + bps / 1e4), 2) if r['side'] == Side.BUY else round(o * (1 - bps / 1e4), 2)
    run(f"J{bps}. bt assumptions, target {bps}bps farther", lambda r, c: r['t']['entry_price'])
    run(f"K{bps}. scenario D, target {bps}bps farther", e_open(5.0), stop_slip_bps=5.0, gap_slip_bps=5.0, eod_slip_bps=5.0)
for r, o in zip(rows, _orig):
    r['tgt'] = o

print("\n=== headline (D) monthly / drawdown / significance ===")
nets = [w['net'] for _, _, w in h]
m = collections.OrderedDict()
for r, ep, w in h:
    m.setdefault(r['t']['date'][:7], []).append(w['net'])
print("  ".join(f"{k}:{len(v)}t/{sum(v):+.0f}" for k, v in m.items()))
eq = pk = 25000.0
dd = 0.0
for x in nets:
    eq += x
    pk = max(pk, eq)
    dd = max(dd, pk - eq)
print(f"max DD Rs {dd:.2f}; end equity {eq:.2f}")
n = len(nets)
mu = sum(nets) / n
sd = math.sqrt(sum((x - mu) ** 2 for x in nets) / (n - 1))
tcrit = 2.069
print(f"expectancy/trade Rs {mu:.2f}, sd {sd:.2f}, se {sd/math.sqrt(n):.2f}, 95% t-CI [{mu-tcrit*sd/math.sqrt(n):.2f}, {mu+tcrit*sd/math.sqrt(n):.2f}] per trade "
      f"-> x{n} trades/yr = [{n*(mu-tcrit*sd/math.sqrt(n)):.0f}, {n*(mu+tcrit*sd/math.sqrt(n)):.0f}] Rs/yr")
random.seed(7)
bs = sorted(sum(random.choice(nets) for _ in range(n)) for _ in range(20000))
print(f"bootstrap annual net (resample {n} trades): 2.5%={bs[500]:.0f} 5%={bs[1000]:.0f} 25%={bs[5000]:.0f} median={bs[10000]:.0f} 75%={bs[15000]:.0f} 97.5%={bs[19500]:.0f}; "
      f"P(net<0)={sum(1 for x in bs if x<0)/200:.1f}%  P(net<1750)={sum(1 for x in bs if x<1750)/200:.1f}%")
top = sorted(nets, reverse=True)
print(f"concentration: top 3 trades = {sum(top[:3]):.0f} of {sum(nets):.0f}; top 6 = {sum(top[:6]):.0f}; without top 3 net = {sum(top[3:]):.0f}")
bnets = [t['net_pnl'] for t in trades]
bsb = sorted(sum(random.choice(bnets) for _ in range(n)) for _ in range(20000))
print(f"(unhaircut backtest bootstrap: 2.5%={bsb[500]:.0f} median={bsb[10000]:.0f} 97.5%={bsb[19500]:.0f} P(<0)={sum(1 for x in bsb if x<0)/200:.1f}% P(<1750)={sum(1 for x in bsb if x<1750)/200:.1f}%)")
half = len(trades) // 2
print("first 12 trades net (bt):", round(sum(bnets[:half]), 2), "| last 12:", round(sum(bnets[half:]), 2))
print("trades on/after 2026-11-19 (after last parameter change + data refresh):", [(t['date'], t['symbol'], t['net_pnl']) for t in trades if t['date'] >= '2026-11-19'])
json.dump([dict(date=r['t']['date'], symbol=r['t']['symbol'], side=r['t']['side'], qty=r['t']['qty'], bt_net=r['t']['net_pnl'],
                haircut_entry=ep, haircut_exit=w['exit_price'], haircut_reason=w['reason'], haircut_net=w['net']) for r, ep, w in h],
          open(os.path.join(OUT, "haircut_trades.json"), "w"), indent=1)
