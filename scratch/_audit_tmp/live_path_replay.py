"""Replay the 1-year window through the LIVE signal path (apex3.strategy.signal.evaluate_signal + evaluate_market_regime
fed with a 25-calendar-day candle history exactly like engine.py:430/1866/1879/1947 and stop logic of engine.py:2141-2221),
instead of the backtest-only evaluate_candidate_signal path. Offline: synthetic zero-spread fresh quote, circuits = +/-10% of day open.
Output: live_path_candidates.json, live_path_replay.log"""
import json, bisect, math
from datetime import timedelta, date, time
from auditlib import *
from apex3.models import Quote, InstrumentInfo, Decision
from apex3.strategy.regime import evaluate_market_regime, MarketRegime
from apex3.strategy.signal import evaluate_signal, build_opening_range
from apex3.strategy.trail import calculate_initial_stop, round_to_tick
from apex3.strategy.engine import build_active_radar
import backtest_3months as bt

RADAR = build_active_radar(CFG.raw_dict)
CORE = set(CFG.raw_dict["radar"]["core_watchlist"])
CORE_MULT = float(CFG.raw_dict["radar"].get("core_conviction_multiplier", 1.35))
data = load_preparsed_data(['NSEI'] + RADAR)
ts_arr = {s: [c.timestamp for c in data[s]['candles']] for s in data}
W = (date(2025, 12, 4), date(2026, 12, 4))
bt_res = json.load(open(os.path.join(OUT, "rerun_1y_result.json")))
bt_keys = {(t['date'], t['symbol'], t['signal_time']): t for t in bt_res['trades']}


def window(sym, now):
    """Completed candles with ts >= now-25d and bar close <= now (engine.py:430 + _filter_completed_candles)."""
    a = ts_arr[sym]
    lo = bisect.bisect_left(a, now - timedelta(days=25))
    hi = bisect.bisect_right(a, now - timedelta(minutes=5))
    return data[sym]['candles'][lo:hi], hi - 1


def live_candidate(sym, now, bench, regime, or_cache, day):
    cs, last_idx = window(sym, now)
    if not cs or cs[-1].timestamp != now - timedelta(minutes=5):
        return None, "NO_BAR"
    if sym not in or_cache:
        or_cache[sym] = build_opening_range(sym, cs, session_date=day)
    orr = or_cache[sym]
    first_open = next(c.open for c in cs if c.timestamp.date() == day)
    inst = InstrumentInfo(symbol=sym, upper_circuit=round(first_open * 1.10, 2), lower_circuit=round(first_open * 0.90, 2))
    last = cs[-1]
    q = Quote(symbol=sym, exchange="NSE", last_price=last.close, bid=last.close, ask=last.close, volume=0, timestamp=last.timestamp, is_fresh=True)
    sig = evaluate_signal(symbol=sym, stock_candles_5m=cs, benchmark_candles_5m=bench, opening_range=orr, market_regime=regime,
                          instrument=inst, quote=q, config=CFG.signal, is_entry_window=True, is_core_symbol=(sym in CORE))
    if sig.decision not in (Decision.PROPOSED_LONG, Decision.PROPOSED_SHORT):
        return None, ",".join(sig.reason_codes)
    side = sig.side
    sp = sig.signal_price
    slip = 0.0015
    if side == Side.BUY:
        limit = min(round_to_tick(sp + TICK, tick_size=TICK), round_to_tick(sp * (1 + slip), tick_size=TICK))
    else:
        limit = max(round_to_tick(sp - TICK, tick_size=TICK), round_to_tick(sp * (1 - slip), tick_size=TICK))
    atr_s = compute_atr([c.high for c in cs], [c.low for c in cs], [c.close for c in cs], period=CFG.stops.initial_atr_period)
    atr = atr_s[-1] if atr_s else limit * 0.01
    lb = cs[-5:]
    stop = calculate_initial_stop(side=side, entry_price=limit, signal_low=min(c.low for c in lb), signal_high=max(c.high for c in lb),
                                  atr_value=atr, config=CFG.stops, tick_size=TICK)
    width = abs(sp - stop) / sp
    if width < CFG.signal.min_stop_distance_pct or width > CFG.signal.max_stop_distance_pct:
        return None, f"STOP_WIDTH_OUT_OF_BOUNDS({width*100:.2f}%)"
    conv = abs(sig.relative_strength) * 100.0 * sig.relative_volume * (CORE_MULT if sym in CORE else 1.0)
    return dict(symbol=sym, side=side.value, signal_price=sp, limit=limit, stop=stop, atr=atr, conviction=conv, sig_idx=last_idx,
                rvol=sig.relative_volume, rs=sig.relative_strength), "OK"


nifty = data['NSEI']['candles']
days = [d for d in sorted(set(c.timestamp.date() for c in nifty)) if W[0] <= d <= W[1] and d.weekday() < 5
        and not CFG.schedule.is_holiday(d) and not CFG.schedule.is_special_session(d)[0]]
cands_by_bar = {}
regime_counts = {"BULLISH": 0, "BEARISH": 0, "NEUTRAL": 0}
regime_bt_disagree = 0
regime_total = 0
bt_trade_diag = {}
for day in days:
    or_cache = {}
    idxs = [i for i, c in enumerate(nifty) if c.timestamp.date() == day]
    for n_idx in idxs:
        now = nifty[n_idx].timestamp + timedelta(minutes=5)
        if not (time(9, 35) <= now.time() < time(12, 0)):
            continue
        bench, _ = window('NSEI', now)
        reg = evaluate_market_regime(bench, CFG.regime).regime
        reg_bt = evaluate_market_regime(nifty[max(0, n_idx - 100): n_idx + 1], CFG.regime).regime  # backtest_3months.py:871
        regime_counts[reg.value] += 1
        regime_total += 1
        regime_bt_disagree += (reg != reg_bt)
        hhmm = now.strftime('%H:%M')
        # diagnostics for bars where the BACKTEST took a trade
        for sym in RADAR:
            k = (day.strftime('%Y-%m-%d'), sym, hhmm)
            if k in bt_keys:
                if reg == MarketRegime.NEUTRAL:
                    bt_trade_diag[k] = f"LIVE_REGIME_NEUTRAL (bt regime {reg_bt.value})"
                else:
                    c, why = live_candidate(sym, now, bench, reg, or_cache, day)
                    bt_trade_diag[k] = "LIVE_SIGNAL_OK" if c else f"LIVE_REJECT:{why}"
                    if c and c['side'] != bt_keys[k]['side']:
                        bt_trade_diag[k] += "_BUT_OPPOSITE_SIDE"
        if reg == MarketRegime.NEUTRAL:
            continue
        lst = []
        for sym in RADAR:
            c, why = live_candidate(sym, now, bench, reg, or_cache, day)
            if c:
                c['date'] = day.strftime('%Y-%m-%d'); c['signal_time'] = hhmm
                lst.append(c)
        if lst:
            lst.sort(key=lambda x: -x['conviction'])
            cands_by_bar[now] = lst
    print(day, "cands so far", sum(len(v) for v in cands_by_bar.values()), flush=True)

print("\nregime bars evaluated:", regime_total, regime_counts, "| live(25d history) vs backtest(101 bars) regime disagreement:", regime_bt_disagree,
      f"({regime_bt_disagree/regime_total*100:.1f}%)")
print("\n=== would the live signal path have fired on the 24 backtest trades? ===")
for k in sorted(bt_trade_diag):
    print(k, bt_keys[k]['side'], f"bt_net={bt_keys[k]['net_pnl']:+.2f}", "->", bt_trade_diag[k])
ok = [k for k, v in bt_trade_diag.items() if v == "LIVE_SIGNAL_OK"]
print(f"live path agrees on {len(ok)}/{len(bt_keys)} backtest trades; bt net of agreed = {sum(bt_keys[k]['net_pnl'] for k in ok):+.2f}, "
      f"bt net of NOT agreed = {sum(t['net_pnl'] for k, t in bt_keys.items() if k not in ok):+.2f}")
allc = [c for v in cands_by_bar.values() for c in v]
print("live-path raw candidate signals (symbol-bars):", len(allc), "| distinct symbol-days:", len({(c['date'], c['symbol']) for c in allc}),
      "| not on a backtest trade bar:", len([c for c in allc if (c['date'], c['symbol'], c['signal_time']) not in bt_keys]))
json.dump({str(k): v for k, v in cands_by_bar.items()}, open(os.path.join(OUT, "live_path_candidates.json"), "w"), indent=1)


TARGET_ANCHOR = 'signal'


def simulate(fill_model, label, **walk_kw):
    cap = 25000.0
    capital = cap
    trades = []
    open_pos = []  # (symbol, exit_time)
    cur_day = None
    for now in sorted(cands_by_bar):
        day = now.date()
        if day != cur_day:
            cur_day = day
            day_real = 0.0
            eq = max(cap * 0.5, capital)
            slot_budget = eq * 0.95 * 4.0 / 2
            risk_cap = eq * 0.01
            daily_stop = -eq * 0.02
        realized_now = sum(t['net'] for t in trades if t['date'] == day.strftime('%Y-%m-%d') and t['exit_time'] <= now - timedelta(minutes=5))
        if realized_now <= daily_stop:
            continue
        open_now = [p for p in open_pos if p[1] > now - timedelta(minutes=5)]
        if len(open_now) >= 2:
            continue
        for c in cands_by_bar[now]:
            sym = c['symbol']
            if any(p[0] == sym for p in open_now):
                continue
            cs = data[sym]['candles']
            ei = c['sig_idx'] + 1
            if ei >= len(cs) or cs[ei].timestamp != now:
                break
            side = Side.BUY if c['side'] == 'BUY' else Side.SELL
            b = cs[ei]
            sp = c['signal_price']
            if fill_model == "bt":
                capx = round(math.floor(sp * 1.0015 / 0.05 + 1e-10) * 0.05, 2) if side == Side.BUY else round(math.ceil(sp * 0.9985 / 0.05 - 1e-10) * 0.05, 2)
                if side == Side.BUY:
                    if b.open > capx and b.low > capx: break
                    ep = capx if b.open > capx else min(capx, apply_adverse_spread(b.open, Side.BUY, 6.0, 0.05))
                else:
                    if b.open < capx and b.high < capx: break
                    ep = capx if b.open < capx else max(capx, apply_adverse_spread(b.open, Side.SELL, 6.0, 0.05))
            else:  # live-literal: limit at signal +/- 1 tick; fills only if the next bar opens at/inside the limit
                lim = c['limit']
                if side == Side.BUY:
                    if b.open > lim + 1e-9: break
                    ep = min(lim, adverse(b.open, Side.BUY, 5.0))
                else:
                    if b.open < lim - 1e-9: break
                    ep = max(lim, adverse(b.open, Side.SELL, 5.0))
            stop = c['stop']
            if (side == Side.BUY and ep <= stop) or (side == Side.SELL and ep >= stop):
                break
            qty = bt.size_backtest_quantity(entry_price=ep, stop_price=stop, side=side, slot_budget=slot_budget, risk_cap=risk_cap,
                                            target_r=2.0, costs=CFG.costs, spread_bps=4.0, tick_size=0.05)
            if qty <= 0:
                break
            tgt = calculate_target_price(side=side, entry_price=(sp if TARGET_ANCHOR == 'signal' else ep), initial_stop=stop, target_r=2.0, tick_size=0.05)  # engine.py:2414-2416 anchors on signal price
            w = walk_trade(data, sym, side, ei, ep, stop, tgt, qty, **walk_kw)
            trades.append(dict(date=c['date'], symbol=sym, side=c['side'], signal_time=c['signal_time'], qty=qty, entry=ep, exit=w['exit_price'],
                               reason=w['reason'], net=w['net'], gross=w['gross'], charges=w['charges'], exit_time=w['exit_time'],
                               in_bt=(c['date'], sym, c['signal_time']) in bt_keys))
            open_pos.append((sym, w['exit_time']))
            capital += w['net']
            break  # max 1 new entry per bar
    nets = [t['net'] for t in trades]
    print(f"\n--- live-path portfolio sim [{label}] ---")
    print(stats(nets, "all"), f"gross={sum(t['gross'] for t in trades):+.2f} charges={sum(t['charges'] for t in trades):.2f}")
    print(stats([t['net'] for t in trades if t['in_bt']], "  also in backtest list"))
    print(stats([t['net'] for t in trades if not t['in_bt']], "  NOT in backtest list"))
    eq = pk = cap; dd = 0; streak = mx = 0
    for t in trades:
        eq += t['net']; pk = max(pk, eq); dd = max(dd, pk - eq)
        streak = streak + 1 if t['net'] <= 0 else 0; mx = max(mx, streak)
    print(f"  maxDD Rs {dd:.2f}, longest losing streak {mx}")
    for t in trades:
        print(f"   {t['date']} {t['signal_time']} {t['symbol']:10s} {t['side']:4s} q={t['qty']:3d} {t['entry']:8.2f}->{t['exit']:8.2f} {t['reason']:15s} {t['net']:+8.2f} {'BT' if t['in_bt'] else ''}")
    return trades


t1 = simulate("bt", "backtest fill model (next open +3bps, 0.15% cap), bt exits")
t2 = simulate("live", "live-literal limit (signal +/-1 tick, fill only if next bar opens inside), 5bps slippage on stop/EOD exits",
              stop_slip_bps=5.0, gap_slip_bps=5.0, eod_slip_bps=5.0)
TARGET_ANCHOR = "fill"
t3 = simulate("bt", "FRAGILITY: same as first sim but 2R target measured from the actual fill instead of the signal close")
json.dump(dict(bt_fill=t1, live_fill=t2, bt_trade_diag={"|".join(k): v for k, v in bt_trade_diag.items()}), open(os.path.join(OUT, "live_path_result.json"), "w"), indent=1, default=str)
print("FINISHED")
