import json,sys,collections,math
def load(f):
    j=json.load(open(f))
    if isinstance(j,dict): j=j.get('trades',j)
    return j
def summ(tr,name,cap=25000.0):
    print("=====",name,"n=",len(tr))
    if not tr: return
    ds=sorted(t['date'] for t in tr); print("dates",ds[0],ds[-1])
    net=[t['net_pnl'] for t in tr]; gross=[t['gross_pnl'] for t in tr]; ch=[t['total_charges'] for t in tr]
    w=[t for t in tr if t['net_pnl']>0]; l=[t for t in tr if t['net_pnl']<=0]
    print(f"wins {len(w)} losses {len(l)} WR {len(w)/len(tr)*100:.1f}%  gross {sum(gross):.2f} charges {sum(ch):.2f} net {sum(net):.2f}")
    gw=sum(g for g in gross if g>0); gl=-sum(g for g in gross if g<0)
    nw=sum(n for n in net if n>0); nl=-sum(n for n in net if n<0)
    print(f"PF gross {gw/gl if gl else 0:.2f}  PF net {nw/nl if nl else 0:.2f}")
    if w: print(f"avg win Rs {sum(t['net_pnl'] for t in w)/len(w):.2f} ({sum(t['r_multiple'] for t in w)/len(w):.2f}R gross)")
    if l: print(f"avg loss Rs {sum(t['net_pnl'] for t in l)/len(l):.2f} ({sum(t['r_multiple'] for t in l)/len(l):.2f}R gross)")
    eq=cap;pk=cap;dd=0;streak=0;mx=0
    for t in sorted(tr,key=lambda t:(t['date'],t['exit_time'])):
        eq+=t['net_pnl'];pk=max(pk,eq);dd=max(dd,pk-eq)
        if t['net_pnl']<=0: streak+=1;mx=max(mx,streak)
        else: streak=0
    print(f"maxDD Rs {dd:.2f}  longest losing streak {mx}")
    m=collections.OrderedDict()
    for t in sorted(tr,key=lambda t:t['date']):
        k=t['date'][:7]; a=m.setdefault(k,[0,0,0.0]); a[0]+=1; a[1]+=t['net_pnl']>0; a[2]+=t['net_pnl']
    print("monthly:", "  ".join(f"{k}:{v[0]}t/{v[1]}w/{v[2]:+.0f}" for k,v in m.items()))
    s={}
    for t in tr:
        a=s.setdefault(t['symbol'],[0,0,0.0]); a[0]+=1; a[1]+=t['net_pnl']>0; a[2]+=t['net_pnl']
    print("symbol:", "  ".join(f"{k}:{v[0]}t/{v[1]}w/{v[2]:+.0f}" for k,v in sorted(s.items(),key=lambda x:-x[1][2])))
    for sd in ('BUY','SELL'):
        x=[t for t in tr if t['side']==sd]
        if x: print(sd,len(x),"wins",sum(t['net_pnl']>0 for t in x),"net",round(sum(t['net_pnl'] for t in x),2))
    r=collections.Counter(t['exit_reason'] for t in tr); print("exit reasons",dict(r))
    for k in r:
        x=[t['net_pnl'] for t in tr if t['exit_reason']==k]; print("   ",k,len(x),round(sum(x),2))
    n=len(net);mu=sum(net)/n;sd=math.sqrt(sum((x-mu)**2 for x in net)/(n-1)) if n>1 else 0
    print(f"expectancy Rs {mu:.2f} sd {sd:.2f} se {sd/math.sqrt(n):.2f} t={mu/(sd/math.sqrt(n)) if sd else 0:.2f}")
    print("notional avg", round(sum(t['qty']*t['entry_price'] for t in tr)/n), "avg charges", round(sum(ch)/n,2))
if __name__=="__main__":
    for f in sys.argv[1:]:
        summ(load(f),f)
