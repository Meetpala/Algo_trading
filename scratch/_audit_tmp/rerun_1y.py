"""Re-run of backtest_1year.py logic WITHOUT writing tracked files. Output -> scratch/_audit_tmp/rerun_1y_result.json"""
import sys, os, json, time as _t
from datetime import date, time
ROOT=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT); sys.path.insert(0, ROOT)
from apex3.config import load_config
from apex3.strategy.engine import build_active_radar
from backtest_3months import load_preparsed_data, run_fast_backtest
cfg=load_config(); wl=build_active_radar(cfg.raw_dict)
print("watchlist",len(wl),wl)
mode=sys.argv[1] if len(sys.argv)>1 else "1y"
t0=_t.time()
data=load_preparsed_data(['NSEI']+wl)
alld=sorted(set(data['NSEI']['df']['Datetime'].dt.date)); end=alld[-1]
if mode=="1y":
    dates=[d for d in alld if d>=date(end.year-1,end.month,end.day)]
else:
    dates=alld
print("sessions",len(dates),dates[0],dates[-1])
res=run_fast_backtest(data=data,watchlist_symbols=wl,target_r=2.0,use_fixed_target=True,trail_enabled=False,max_slots=2,starting_capital=25000.0,entry_cutoff_time=time(12,0),session_dates=dates)
print({k:v for k,v in res.items() if k not in('trades','daily_stats')})
json.dump(res,open(os.path.join(ROOT,"scratch/_audit_tmp",f"rerun_{mode}_result.json"),"w"),indent=1,default=str)
print("elapsed",round(_t.time()-t0,1))
