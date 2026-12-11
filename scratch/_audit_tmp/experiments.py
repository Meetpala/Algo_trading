"""Selection-bias and parameter-sensitivity experiments using the repo's own run_fast_backtest (unmodified).
Usage: experiments.py solo|combined|random|sens      -> writes exp_<mode>.json in this directory."""
import sys, os, json, copy, random, dataclasses, glob, time as _t
from datetime import date, time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
OUT = os.path.join(ROOT, "scratch", "_audit_tmp")
import backtest_3months as bt
from apex3.config import load_config
from apex3.strategy.engine import build_active_radar

mode = sys.argv[1]
cfg = load_config()
RADAR = build_active_radar(cfg.raw_dict)
EXCL = {"NSEI", "BANKBARODA", "DLF", "HAL", "PNB", "GRASIM", "JIOFIN"}  # <247 sessions or sparse bars
ALL = sorted(os.path.basename(p)[:-4] for p in glob.glob("scratch_data/*.csv"))
UNIV = [s for s in ALL if s not in EXCL]
OTHERS = [s for s in UNIV if s not in RADAR]
W1 = (date(2025, 12, 4), date(2026, 12, 4))   # reported 1-year window (radar symbols only have data this far)
W2 = (date(2025, 12, 4), date(2026, 10, 26))  # common window for the 52-symbol universe


def dates_in(data, w):
    return [d for d in sorted(set(data['NSEI']['df']['Datetime'].dt.date)) if w[0] <= d <= w[1]]


def run(data, syms, w, **kw):
    t0 = _t.time()
    r = bt.run_fast_backtest(data=data, watchlist_symbols=syms, target_r=kw.pop('target_r', 2.0), use_fixed_target=True,
                             trail_enabled=False, max_slots=2, starting_capital=25000.0,
                             entry_cutoff_time=kw.pop('cutoff', time(12, 0)), session_dates=dates_in(data, w), **kw)
    return dict(n=r['total_trades'], wins=r['winning_trades'], net=r['net_pnl'], gross=r['gross_pnl'], charges=r['total_charges'],
                pf=r['profit_factor'], dd=r['max_drawdown_inr'], secs=round(_t.time() - t0, 1),
                trades=[dict(date=t['date'], symbol=t['symbol'], side=t['side'], net=t['net_pnl'], reason=t['exit_reason']) for t in r['trades']])


def save(obj):
    json.dump(obj, open(os.path.join(OUT, f"exp_{mode}.json"), "w"), indent=1, default=str)


if mode == "solo":
    data = bt.load_preparsed_data(['NSEI'] + UNIV)
    out = {}
    for s in UNIV:
        out[s] = run(data, [s], W2)
        out[s]['in_radar'] = s in RADAR
        print(s, out[s]['in_radar'], out[s]['n'], out[s]['net'], flush=True)
        save(out)
elif mode == "combined":
    data = bt.load_preparsed_data(['NSEI'] + UNIV)
    out = {}
    for name, syms in (("radar20_W2", RADAR), ("others32_W2", OTHERS), ("all52_W2", UNIV)):
        out[name] = run(data, syms, W2)
        print(name, len(syms), out[name]['n'], out[name]['net'], flush=True)
        save(out)
elif mode == "random":
    data = bt.load_preparsed_data(['NSEI'] + UNIV)
    rng = random.Random(20261211)
    out = []
    for k in range(16):
        syms = rng.sample(UNIV, 20)
        r = run(data, syms, W2)
        r['symbols'] = syms
        r['overlap_with_radar'] = len(set(syms) & set(RADAR))
        out.append(r)
        print(k, r['n'], r['net'], r['overlap_with_radar'], flush=True)
        save(out)
elif mode == "sens":
    data = bt.load_preparsed_data(['NSEI'] + RADAR)
    orig_load = bt.load_config

    def patched(over):
        def _f(*a, **k):
            c = orig_load(*a, **k)
            raw = copy.deepcopy(c.raw_dict)
            reg = c.regime
            for key, val in over.items():
                sec, name = key.split(".")
                raw.setdefault(sec, {})[name] = val
                if sec == "regime_filter":
                    reg = dataclasses.replace(reg, **{name: val})
            return dataclasses.replace(c, raw_dict=raw, regime=reg)
        return _f

    variants = [
        ("current", {}, {}),
        ("pre-Nov18 gates (adx22, vol2.0, clv.70, probation 2.2/.72)", {"regime_filter.min_adx": 22.0, "signal_gates.min_volume_surge_ratio": 2.0, "signal_gates.min_clv_ratio": 0.70, "radar.probation_volume_surge_ratio": 2.2, "radar.probation_min_clv_ratio": 0.72}, {}),
        ("vol surge 1.50", {"signal_gates.min_volume_surge_ratio": 1.5, "radar.probation_volume_surge_ratio": 1.5}, {}),
        ("vol surge 1.90", {"signal_gates.min_volume_surge_ratio": 1.9, "radar.probation_volume_surge_ratio": 1.9}, {}),
        ("vol surge 2.00", {"signal_gates.min_volume_surge_ratio": 2.0, "radar.probation_volume_surge_ratio": 2.0}, {}),
        ("min_adx 17", {"regime_filter.min_adx": 17.0}, {}),
        ("min_adx 21", {"regime_filter.min_adx": 21.0}, {}),
        ("min_adx 22", {"regime_filter.min_adx": 22.0}, {}),
        ("clv 0.60", {"signal_gates.min_clv_ratio": 0.60, "radar.probation_min_clv_ratio": 0.60}, {}),
        ("clv 0.70", {"signal_gates.min_clv_ratio": 0.70, "radar.probation_min_clv_ratio": 0.70}, {}),
        ("stop floor 0.45%", {"signal_gates.min_stop_distance_pct": 0.0045}, {"min_stop_distance_pct": 0.0045}),
        ("stop band 0.50-1.00%", {"signal_gates.min_stop_distance_pct": 0.0050, "signal_gates.max_stop_distance_pct": 0.0100}, {"min_stop_distance_pct": 0.0050}),
        ("OR width cap 1.05%", {"signal_gates.max_or_width_pct": 0.0105}, {}),
        ("ADR consumed 0.50", {"signal_gates.max_adr_consumed_pct": 0.50}, {}),
        ("cutoff 12:30", {"session_schedule.entry_cutoff_time": "12:30"}, {"cutoff": time(12, 30)}),
        ("cutoff 11:30", {"session_schedule.entry_cutoff_time": "11:30"}, {"cutoff": time(11, 30)}),
        ("core-only 10 symbols", {"radar.enable_extended_radar": False}, {"_syms": "core"}),
        ("extended-only 10 symbols", {}, {"_syms": "ext"}),
    ]
    out = {}
    for name, over, kw in variants:
        bt.load_config = patched(over)
        kw = dict(kw)
        which = kw.pop("_syms", None)
        syms = RADAR if which is None else (RADAR[:10] if which == "core" else RADAR[10:])
        try:
            out[name] = run(data, syms, W1, **kw)
            print(name, out[name]['n'], out[name]['wins'], out[name]['net'], flush=True)
        except Exception as e:
            out[name] = dict(error=repr(e))
            print(name, "ERROR", repr(e), flush=True)
        save(out)
    bt.load_config = orig_load
print("FINISHED", flush=True)
