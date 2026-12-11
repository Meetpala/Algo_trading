import json, os, random, math
D = os.path.dirname(os.path.abspath(__file__))
L = lambda n: json.load(open(os.path.join(D, n)))
solo = L("exp_solo.json")
print("=== SOLO per-symbol runs, common window 2025-12-04..2026-10-26, current config, Rs 25k ===")
inn = {s: v for s, v in solo.items() if v['in_radar']}
out = {s: v for s, v in solo.items() if not v['in_radar']}
for nm, g in (("radar-20", inn), ("other-32", out)):
    n = sum(v['n'] for v in g.values()); w = sum(v['wins'] for v in g.values()); net = sum(v['net'] for v in g.values())
    pos = sum(1 for v in g.values() if v['net'] > 0); neg = sum(1 for v in g.values() if v['net'] < 0); zero = sum(1 for v in g.values() if v['n'] == 0)
    print(f"{nm}: symbols={len(g)} trades={n} wins={w} ({w/max(n,1)*100:.0f}%) sum net={net:+.2f}  net/trade={net/max(n,1):+.1f} | symbols net>0: {pos}, net<0: {neg}, zero trades: {zero}")
print("\nper symbol (sorted by net):")
for s, v in sorted(solo.items(), key=lambda kv: -kv[1]['net']):
    print(f"  {s:11s} {'RADAR' if v['in_radar'] else '     '} trades={v['n']:2d} wins={v['wins']:2d} net={v['net']:+9.2f}")
nets = {s: v['net'] for s, v in solo.items()}
rng = random.Random(1)
syms = list(nets)
draws = sorted(sum(nets[s] for s in rng.sample(syms, 20)) for _ in range(100000))
chosen = sum(nets[s] for s in inn)
rank = sum(1 for d in draws if d >= chosen) / len(draws)
print(f"\nMonte-Carlo of 100,000 random 20-symbol baskets (sum of solo nets): mean={sum(draws)/len(draws):+.0f} median={draws[50000]:+.0f} 5%={draws[5000]:+.0f} 95%={draws[95000]:+.0f} max={draws[-1]:+.0f}")
print(f"chosen radar-20 sum of solo nets = {chosen:+.0f}; fraction of random baskets doing at least as well = {rank*100:.3f}%")
# best possible hindsight basket
best20 = sorted(nets.values(), reverse=True)[:20]
print(f"hindsight-optimal 20 (top-20 solo nets) = {sum(best20):+.0f}; radar-20 captures {chosen/sum(best20)*100:.0f}% of it; number of the 14 symbols with solo net>0 that are in radar: {sum(1 for s in inn if nets[s]>0)} of {sum(1 for v in nets.values() if v>0)}")

print("\n=== COMBINED portfolio runs (same engine, 2 slots, 1 entry/bar), common window ===")
for k, v in L("exp_combined.json").items():
    print(f"  {k:12s} trades={v['n']:3d} wins={v['wins']:3d} gross={v['gross']:+9.2f} charges={v['charges']:8.2f} net={v['net']:+9.2f} PF={v['pf']} maxDD={v['dd']}")
r = L("exp_random.json")
xs = sorted(x['net'] for x in r)
print(f"\n=== {len(r)} actual combined runs of RANDOM 20-symbol baskets from the 52-symbol universe (seeded) ===")
print("  nets:", [round(x) for x in xs])
print(f"  mean={sum(xs)/len(xs):+.0f} median={xs[len(xs)//2]:+.0f} best={xs[-1]:+.0f} worst={xs[0]:+.0f}; baskets with net>0: {sum(1 for x in xs if x>0)}/{len(xs)}; baskets beating Rs 1,750: {sum(1 for x in xs if x>1750)}/{len(xs)}")
print("  trades per basket:", sorted(x['n'] for x in r))
print("\n=== parameter sensitivity, radar-20, 1-year window 2025-12-04..2026-12-04 ===")
for k, v in L("exp_sens.json").items():
    if 'error' in v: print(f"  {k:62s} ERROR {v['error']}")
    else: print(f"  {k:62s} trades={v['n']:3d} wins={v['wins']:3d} net={v['net']:+9.2f} PF={v['pf']} maxDD={v['dd']}")
