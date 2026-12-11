"""Does per-symbol performance persist? Select symbols on the first part of the window, test on the rest (solo trade lists)."""
import json, os
D = os.path.dirname(os.path.abspath(__file__))
solo = json.load(open(os.path.join(D, "exp_solo.json")))
for split in ("2026-04-01", "2026-05-16", "2026-07-01"):
    first = {s: [t for t in v['trades'] if t['date'] < split] for s, v in solo.items()}
    second = {s: [t for t in v['trades'] if t['date'] >= split] for s, v in solo.items()}
    win = [s for s in solo if sum(t['net'] for t in first[s]) > 0]
    lose = [s for s in solo if sum(t['net'] for t in first[s]) < 0]
    none = [s for s in solo if not first[s]]
    def agg(group):
        tr = [t for s in group for t in second[s]]
        return f"{len(group):2d} symbols -> later period: trades={len(tr):2d} wins={sum(1 for t in tr if t['net']>0):2d} net={sum(t['net'] for t in tr):+9.2f}"
    print(f"split {split}: selected (net>0 before split) {agg(win)} | losers before split {agg(lose)} | no trades before split {agg(none)}")
allt = [t for v in solo.values() for t in v['trades']]
print("all solo trades 52 symbols:", len(allt), "wins", sum(1 for t in allt if t['net'] > 0), "net", round(sum(t['net'] for t in allt), 2), "per trade", round(sum(t['net'] for t in allt) / len(allt), 2))
import math
nets = [t['net'] for t in allt]; n = len(nets); mu = sum(nets)/n; sd = math.sqrt(sum((x-mu)**2 for x in nets)/(n-1))
print(f"universe expectancy/trade {mu:+.2f} sd {sd:.1f} se {sd/math.sqrt(n):.1f} 95% CI [{mu-1.997*sd/math.sqrt(n):+.1f}, {mu+1.997*sd/math.sqrt(n):+.1f}]")
for side in ("BUY", "SELL"):
    x = [t['net'] for t in allt if t['side'] == side]; print(side, len(x), "wins", sum(1 for v in x if v > 0), "net", round(sum(x), 2))
import collections
rs = collections.Counter(t['reason'] for t in allt); print(dict(rs))
