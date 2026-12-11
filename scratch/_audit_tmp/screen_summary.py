import json
R=['TRENT','HDFCLIFE','ADANIENT','HINDUNILVR','HINDALCO','JSWSTEEL','BHARTIARTL','KOTAKBANK','BAJAJFINSV','AXISBANK','BAJFINANCE','CIPLA','ONGC','M&M','HEROMOTOCO','RELIANCE','NESTLEIND','TATASTEEL','ITC','HDFCBANK']
s=json.load(open('stock_screen_results.json'))
print("stock_screen_results.json: n=",len(s))
inn=[x for x in s if x['symbol'] in R]; out=[x for x in s if x['symbol'] not in R]
for nm,g in (("IN current 20",inn),("NOT in current 20",out)):
    print(nm,len(g),"trades6m",sum(x['trades_6m'] for x in g),"net6m",round(sum(x['net_pnl_6m'] for x in g),2),"net3m",round(sum(x['net_pnl_3m'] for x in g),2),"pass_both",sum(x['passes_both_windows'] for x in g))
for x in sorted(s,key=lambda x:-x['net_pnl_6m']):
    print(f"{x['symbol']:11s} in20={x['symbol'] in R!s:5} core={x['is_core']!s:5} t6={x['trades_6m']:2d} net6={x['net_pnl_6m']:8.2f} t3={x['trades_3m']:2d} net3={x['net_pnl_3m']:8.2f} pass={x['passes_both_windows']}")
print("radar symbols missing from screen:",[r for r in R if r not in [x['symbol'] for x in s]])
for f in ('nifty50_full_1year_audit.json','wide_watchlist_1year_audit.json'):
    j=json.load(open(f)); tr=j['trades']
    a=[t for t in tr if t['symbol'] in R]; b=[t for t in tr if t['symbol'] not in R]
    print(f, "dates",min(t['date'] for t in tr),max(t['date'] for t in tr),"| in20:",len(a),round(sum(t['net_pnl'] for t in a),2),"| not in20:",len(b),round(sum(t['net_pnl'] for t in b),2))
j=json.load(open('six_month_conservative_audit.json'))
print(j['audit']['notes'])
for k,v in j['variants'].items():
    tr=v['trades']; a=[t for t in tr if t['symbol'] in R]; b=[t for t in tr if t['symbol'] not in R]
    print(k,"| n",len(tr),"net",v['summary']['net_pnl'],"| in20:",len(a),round(sum(t['net_pnl'] for t in a),2),"| not in20:",len(b),round(sum(t['net_pnl'] for t in b),2))
