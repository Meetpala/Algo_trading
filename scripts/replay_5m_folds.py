"""Costed replay of the APEX-3 production gate chain over 5-minute CSV bars.

Tooling for docs/evidence-floor.md. It is not a strategy change and it is not imported by the
engine: it replays the live decision path so a candidate config change can be scored against the
current one, fold by fold.

Mirrors apex3.config (the single source of truth) and the live path: market regime -> signal
gates -> sizing -> 2R target / fee lock / late-day lock / 14:55 flatten. Fills are honest: a
signal on a completed bar fills at the NEXT bar's open, with costs.slippage_per_side_pct adverse
slippage on both legs, and charges computed from the actual turnover of every order.

The gates are fed the same history live feeds them: 25 days of 5-minute bars (`--history-days`).
Feeding them today's bars only is not the production path - relative strength returns 0.0 below 20
bars and the ADR gate falls back to the 2.5% floor, so entries start late and the exhaustion gate
silently loosens. See docs/evidence-floor.md.

Data layout matches scripts/export_5m_data.py: one CSV per symbol in data/5m with
Datetime,Open,High,Low,Close,Volume and IST timestamps, plus NSEI.csv for the benchmark.

Usage, scoring one candidate over one fold:

    python scripts/replay_5m_folds.py --data-dir data/5m --start-idx 0 --end-idx 15 \
        --overrides '{"signal_gates.min_volume_surge_ratio": 1.4}' --out fold.json

Scoring the same candidate over four contiguous folds and comparing to the baseline:

    for i in 0 1 2 3; do
      s=$((i*15)); e=$((s+15))
      python scripts/replay_5m_folds.py --data-dir data/5m --start-idx $s --end-idx $e \
          --label base_$i --out base_$i.json
      python scripts/replay_5m_folds.py --data-dir data/5m --start-idx $s --end-idx $e \
          --overrides '{"signal_gates.min_volume_surge_ratio": 1.4}' --label cand_$i --out cand_$i.json
    done

--overrides takes dotted config.yaml paths, so a candidate is one line and the repository's
config.yaml is never edited by a test run. --rank volume and --nifty-vwap switch the two
structural candidates described in the document.
"""
from __future__ import annotations
import argparse, bisect, json, math, sys
from collections import Counter, defaultdict
from datetime import date, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from apex3.config import load_config
from apex3.models import Candle, Quote, InstrumentInfo, OpeningRange, Side, Decision
from apex3.strategy.regime import evaluate_market_regime, MarketRegime
from apex3.strategy.signal import evaluate_signal
from apex3.strategy.trail import calculate_initial_stop
from apex3.indicators.atr import compute_atr
from backtest_engine import calculate_order_charges, df_to_candles

IST = ZoneInfo("Asia/Kolkata")


def load_cfg(overrides: dict | None):
    raw = yaml.safe_load((REPO / "apex3/config.yaml").read_text())
    if overrides:
        for dotted, val in overrides.items():
            node = raw
            parts = dotted.split(".")
            for p in parts[:-1]:
                node = node[p]
            node[parts[-1]] = val
    tmp = Path("/tmp/cfg_replay.yaml")
    tmp.write_text(yaml.safe_dump(raw))
    return load_config(str(tmp))


def load_data(sym: str, d: Path) -> pd.DataFrame:
    df = pd.read_csv(d / f"{sym}.csv")
    df["Datetime"] = pd.to_datetime(df["Datetime"])
    return df.sort_values("Datetime").reset_index(drop=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data/5m")
    ap.add_argument("--capital", type=float, default=25000.0)
    ap.add_argument("--out", default="replay_result.json")
    ap.add_argument("--overrides", default="")  # json string, dotted keys
    ap.add_argument("--label", default="baseline")
    ap.add_argument("--diagnostics", action="store_true")
    ap.add_argument("--start-idx", type=int, default=0)
    ap.add_argument("--rank", default="rs", choices=["rs","volume"])
    ap.add_argument("--history-days", type=int, default=25,
                    help="days of 5-minute history fed to evaluate_signal; live uses 25 (engine.py hist_from_5m)")
    ap.add_argument("--nifty-vwap", action="store_true")
    ap.add_argument("--end-idx", type=int, default=10**6)
    args = ap.parse_args()

    overrides = json.loads(args.overrides) if args.overrides else None
    cfg = load_cfg(overrides)
    ddir = Path(args.data_dir)
    symbols = list(cfg.watchlist.scanner_universe)
    data = {"NSEI": load_data("NSEI", ddir)}
    for s in symbols:
        data[s] = load_data(s, ddir)

    candles = {s: df_to_candles(f) for s, f in data.items()}
    dtnp = {s: list(f["Datetime"]) for s, f in data.items()}
    day_span = {}
    for s, f in data.items():
        spans = {}
        dates = f["Datetime"].dt.date.values
        for i, d in enumerate(dates):
            if d not in spans:
                spans[d] = [i, i]
            spans[d][1] = i
        day_span[s] = spans
    sess_sets = [set(f["Datetime"].dt.date) for f in data.values()]
    sessions = sorted(set.intersection(*sess_sets))
    slip = cfg.costs.slippage_per_side_pct / 100.0
    entry_start, entry_cutoff = cfg.schedule.get_time("entry_start"), cfg.schedule.get_time("entry_cutoff")
    flatten_start = cfg.schedule.get_time("flatten_start")
    fee_lock_t, fee_lock_r = cfg.stops.fee_lock_trigger_r, cfg.stops.fee_lock_profit_r
    ld_t, ld_trig, ld_lock = cfg.stops.late_day_protection_time, cfg.stops.late_day_lock_trigger_r, cfg.stops.late_day_lock_profit_r
    ld_h, ld_m = (int(x) for x in ld_t.split(":"))
    ld_time = time(ld_h, ld_m)
    offset = cfg.stops.fee_lock_offset_pct
    target_r = cfg.stops.target_r

    capital = args.capital
    peak = capital
    max_dd = 0.0
    trades: list[dict] = []
    gate_fail = Counter()
    gate_pass_counts = Counter()
    regime_neutral_bars = 0
    candidate_bars = 0
    sessions_out = []

    sessions = sessions[args.start_idx:args.end_idx]
    gate_fail_bk = Counter()
    multi_bars = 0
    total_bk = 0
    for sd in sessions:
        day_start = capital
        session_realized = 0.0
        session_charges = 0.0
        halted = False
        day_trades: list[dict] = []
        nifty = data["NSEI"][data["NSEI"]["Datetime"].dt.date == sd].reset_index(drop=True)
        if len(nifty) < 6:
            continue
        slots = 2 if capital >= cfg.limits.two_slot_capital_threshold_inr else 1
        if capital < cfg.limits.min_live_capital_inr:
            slots = 0
        stock_sessions, bar_map, tmap, ors = {}, {}, {}, {}
        for s in symbols:
            fr = data[s][data[s]["Datetime"].dt.date == sd].reset_index(drop=True)
            stock_sessions[s] = fr
            bar_map[s] = {r["Datetime"]: r for _, r in fr.iterrows()}
            tmap[s] = {t: i for i, t in enumerate(fr["Datetime"])}
            ob = fr[fr["Datetime"].dt.time < time(9, 30)]
            ors[s] = OpeningRange(symbol=s, high=float(ob["High"].max()) if len(ob) >= 3 else 0.0,
                                  low=float(ob["Low"].min()) if len(ob) >= 3 else 0.0,
                                  is_complete=len(ob) >= 3, candle_count=len(ob))
        open_pos: dict[str, dict] = {}
        pending: dict[str, dict] = {}
        bench_list = dtnp["NSEI"]

        def close_pos(sym, pos, qty, price, reason, ts, slip_cost):
            nonlocal capital, session_realized, session_charges
            qty = min(qty, pos["remaining"])
            if qty <= 0:
                return
            gross = (price - pos["entry"]) * qty * (1 if pos["side"] == Side.BUY else -1)
            fee = calculate_order_charges(Side.SELL if pos["side"] == Side.BUY else Side.BUY, price, qty, cfg.costs)
            pos["gross"] += gross
            pos["charges"] += fee["total_charges"]
            pos["slip"] += slip_cost
            pos["remaining"] -= qty
            session_realized += gross
            session_charges += fee["total_charges"]
            capital += gross - fee["total_charges"]
            if pos["remaining"] == 0:
                net = pos["gross"] - pos["charges"]
                rec = {"date": sd.isoformat(), "symbol": sym, "side": pos["side"].value, "qty": pos["qty"],
                       "entry_time": pos["entry_time"].isoformat(), "entry": round(pos["entry"], 2),
                       "exit_time": ts.isoformat(), "exit": round(price, 2), "exit_reason": reason,
                       "gross": round(pos["gross"], 2), "charges": round(pos["charges"], 2),
                       "slippage": round(pos["slip"], 2), "net": round(net, 2),
                       "r": round(net / (pos["r_ps"] * pos["qty"]), 2) if pos["r_ps"] * pos["qty"] else 0.0}
                trades.append(rec); day_trades.append(rec)
                del open_pos[sym]

        for _, bbar in nifty.iterrows():
            cur = bbar["Datetime"]
            bar_end = cur + pd.Timedelta(minutes=5)
            btime = bar_end.time()

            # 0. fill entries queued at previous bar's close
            for sym in list(pending):
                sb = bar_map[sym].get(cur)
                if sb is None:
                    continue
                p = pending.pop(sym)
                if sym in open_pos or len(open_pos) >= slots or slots == 0:
                    continue
                raw = float(sb["Open"])
                if raw <= 0:
                    continue
                side = p["side"]
                entry = raw * (1 + slip) if side == Side.BUY else raw * (1 - slip)
                stop = p["stop"]
                r_ps = abs(entry - stop)
                if r_ps <= 0:
                    continue
                equity = capital + sum((float(bar_map[s].get(cur, sb)["Close"]) - q["entry"]) * q["remaining"] * (1 if q["side"] == Side.BUY else -1)
                                       for s, q in open_pos.items() if s in bar_map and bar_map[s].get(cur) is not None)
                usable = max(0.0, equity * (1 - cfg.limits.safety_reserve_pct / 100.0))
                alloc = max(1, min(slots, p["qualified"]))
                q_notional = math.floor((usable * cfg.limits.max_leverage / alloc) / entry)
                q_risk = math.floor((equity * cfg.risk.risk_per_trade_pct / 100.0) / r_ps)
                qty = min(q_notional, q_risk)
                combined = sum(q["remaining"] * abs(q["entry"] - q["stop"]) for q in open_pos.values())
                qty = min(qty, math.floor(max(0.0, equity * cfg.risk.max_combined_open_risk_pct / 100.0 - combined) / r_ps))
                if qty <= 0:
                    continue
                fee = calculate_order_charges(side, entry, qty, cfg.costs)
                capital -= fee["total_charges"]; session_charges += fee["total_charges"]
                slip_cost = abs(entry - raw) * qty
                open_pos[sym] = {"side": side, "qty": qty, "remaining": qty, "entry": entry, "entry_time": bar_end,
                                 "stop": stop, "r_ps": r_ps, "target": entry + target_r * r_ps * (1 if side == Side.BUY else -1),
                                 "gross": 0.0, "charges": fee["total_charges"], "slip": slip_cost,
                                 "fee_locked": False, "ld_locked": False}

            # 1. manage open positions
            for sym in list(open_pos):
                pos = open_pos[sym]
                sb = bar_map[sym].get(cur)
                if sb is None:
                    continue
                hi, lo, op, cl = float(sb["High"]), float(sb["Low"]), float(sb["Open"]), float(sb["Close"])
                side = pos["side"]
                stop = pos["stop"]
                if (side == Side.BUY and lo <= stop) or (side == Side.SELL and hi >= stop):
                    fill = min(stop, op) if side == Side.BUY else max(stop, op)
                    exitp = fill * (1 - slip) if side == Side.BUY else fill * (1 + slip)
                    close_pos(sym, pos, pos["remaining"], exitp, "FEE_LOCK_STOP" if pos["fee_locked"] else ("LATE_DAY_LOCK_STOP" if pos["ld_locked"] else "STRUCTURAL_STOP"),
                              bar_end, abs(exitp - fill) * pos["remaining"])
                    continue
                tgt = pos["target"]
                if (side == Side.BUY and hi >= tgt) or (side == Side.SELL and lo <= tgt):
                    close_pos(sym, pos, pos["remaining"], tgt, "TARGET_2R", bar_end, 0.0)
                    continue
                # locks use this bar's favourable extreme; they take effect on later bars
                fav = (hi - pos["entry"]) if side == Side.BUY else (pos["entry"] - lo)
                r_mult = fav / pos["r_ps"] if pos["r_ps"] > 0 else 0.0
                if not pos["fee_locked"] and r_mult >= fee_lock_t:
                    new = pos["entry"] + (fee_lock_r * pos["r_ps"] + pos["entry"] * offset) * (1 if side == Side.BUY else -1)
                    if (side == Side.BUY and new > pos["stop"]) or (side == Side.SELL and new < pos["stop"]):
                        pos["stop"] = new
                    pos["fee_locked"] = True
                if not pos["ld_locked"] and btime >= ld_time and r_mult >= ld_trig:
                    new = pos["entry"] + ld_lock * pos["r_ps"] * (1 if side == Side.BUY else -1)
                    if (side == Side.BUY and new > pos["stop"]) or (side == Side.SELL and new < pos["stop"]):
                        pos["stop"] = new
                    pos["ld_locked"] = True
                if btime >= flatten_start:
                    exitp = cl * (1 - slip) if side == Side.BUY else cl * (1 + slip)
                    close_pos(sym, pos, pos["remaining"], exitp, f"EOD_FLATTEN_{flatten_start.strftime('%H%M')}", bar_end, abs(exitp - cl) * pos["remaining"])

            # daily loss halt
            unreal = 0.0
            for sym, pos in open_pos.items():
                cb = bar_map[sym].get(cur)
                if cb is not None:
                    unreal += (float(cb["Close"]) - pos["entry"]) * pos["remaining"] * (1 if pos["side"] == Side.BUY else -1)
            if session_realized + unreal - session_charges <= -(day_start * cfg.risk.daily_loss_limit_pct / 100.0):
                halted = True

            # 2. new entries
            if not (entry_start <= btime <= entry_cutoff) or halted or len(open_pos) >= slots or slots == 0:
                continue
            bend = bisect.bisect_right(bench_list, cur)
            if bend <= 0:
                continue
            # Live fetches 25 days of benchmark bars and passes all of them
            # (engine.py: hist_from_5m = now - timedelta(days=25)); a fixed 100-bar slice gives
            # the regime a ~1.5-day EMA-50 instead of a 25-day one and is far too permissive.
            bench_from = bisect.bisect_left(bench_list, cur - timedelta(days=25))
            bench = candles["NSEI"][max(0, bench_from):bend]
            reg = evaluate_market_regime(bench, cfg.regime)
            if reg.regime == MarketRegime.NEUTRAL:
                regime_neutral_bars += 1
                if args.diagnostics:
                    gate_fail["REGIME_NEUTRAL_BAR"] += 1
                continue
            cands = []
            for sym in symbols:
                if sym in open_pos or sym in pending:
                    continue
                sb = bar_map[sym].get(cur)
                if sb is None or not ors[sym].is_complete:
                    continue
                te = tmap[sym].get(cur)
                if te is None:
                    continue
                today = stock_sessions[sym].iloc[:te + 1]
                if len(today) < 4:
                    continue
                se = bisect.bisect_right(dtnp[sym], cur)
                h0 = bisect.bisect_left(dtnp[sym], cur - pd.Timedelta(days=args.history_days))
                sc = candles[sym][h0:se]
                tc = candles[sym][h0:se]
                inst = InstrumentInfo(symbol=sym, upper_circuit=float(today.iloc[0]["Open"]) * 1.10,
                                      lower_circuit=float(today.iloc[0]["Open"]) * 0.90, tick_size=0.05)
                cp = float(sb["Close"])
                q = Quote(symbol=sym, exchange="NSE", last_price=cp, bid=cp - 0.05, ask=cp + 0.05,
                          volume=int(sb["Volume"]), timestamp=cur.to_pydatetime(), is_fresh=True)
                sig = evaluate_signal(symbol=sym, stock_candles_5m=tc, benchmark_candles_5m=bench,
                                      opening_range=ors[sym], market_regime=reg.regime, instrument=inst,
                                      quote=q, config=cfg.signal, is_entry_window=True)
                candidate_bars += 1
                if args.diagnostics:
                    if sig.decision in (Decision.PROPOSED_LONG, Decision.PROPOSED_SHORT):
                        gate_pass_counts[sym] += 1
                        total_bk += 1
                    else:
                        rc = sig.reason_codes[0] if sig.reason_codes else "UNKNOWN"
                        gate_fail[rc] += 1
                        bk = (reg.regime == MarketRegime.BULLISH and cp > ors[sym].high) or (reg.regime == MarketRegime.BEARISH and cp < ors[sym].low)
                        if bk:
                            gate_fail_bk[rc] += 1
                            total_bk += 1
                if sig.decision in (Decision.PROPOSED_LONG, Decision.PROPOSED_SHORT):
                    cands.append((sig, inst, sc, sb))
            if not cands:
                continue
            if len(cands) > 1:
                multi_bars += 1
            if args.nifty_vwap:
                nrow = nifty[nifty["Datetime"] <= cur]
                # The NIFTY index carries no traded volume, so a true VWAP is undefined.
                # Proxy: cumulative equal-weighted mean of the session's typical price.
                nv = float(((nrow["High"] + nrow["Low"] + nrow["Close"]) / 3.0).mean())
                cands = [c for c in cands if (c[0].side == Side.BUY and float(nrow.iloc[-1]["Close"]) > nv)
                         or (c[0].side == Side.SELL and float(nrow.iloc[-1]["Close"]) < nv)]
                if not cands:
                    continue
            if args.rank == "volume":
                cands.sort(key=lambda it: it[0].relative_volume, reverse=True)
            else:
                cands.sort(key=lambda it: (it[0].relative_strength if it[0].side == Side.BUY else -it[0].relative_strength, it[0].relative_volume), reverse=True)
            qualified = min(slots - len(open_pos), len(cands))
            taken = 0
            for sig, inst, sc, sb in cands:
                if taken >= cfg.risk.max_new_entries_per_bar:
                    break
                entry_ref = float(sb["Close"])
                atr_series = compute_atr([c.high for c in sc], [c.low for c in sc], [c.close for c in sc], period=cfg.stops.initial_atr_period)
                atr = atr_series[-1] if atr_series else entry_ref * 0.01
                stop = calculate_initial_stop(side=sig.side, entry_price=entry_ref, signal_low=float(sb["Low"]),
                                             signal_high=float(sb["High"]), atr_value=atr, config=cfg.stops, tick_size=inst.tick_size)
                if (sig.side == Side.BUY and stop >= entry_ref) or (sig.side == Side.SELL and stop <= entry_ref):
                    continue
                r_ps = abs(entry_ref - stop)
                r_pct = r_ps / entry_ref
                if r_pct < cfg.signal.min_stop_distance_pct or r_pct > cfg.signal.max_stop_distance_pct:
                    if args.diagnostics:
                        gate_fail["STOP_WIDTH"] += 1
                    continue
                pending[sig.symbol] = {"side": sig.side, "stop": stop, "qualified": qualified}
                taken += 1

        for sym, pos in list(open_pos.items()):
            last = stock_sessions[sym].iloc[-1]
            exitp = float(last["Close"]) * (1 - slip) if pos["side"] == Side.BUY else float(last["Close"]) * (1 + slip)
            close_pos(sym, pos, pos["remaining"], exitp, "DATA_END", last["Datetime"] + pd.Timedelta(minutes=5), 0.0)
        day_net = round(sum(t["net"] for t in day_trades), 2)
        capital = round(day_start + day_net, 2)
        peak = max(peak, capital); max_dd = max(max_dd, peak - capital)
        sessions_out.append({"date": sd.isoformat(), "trades": len(day_trades), "net": day_net, "equity": round(capital, 2), "halt": halted})

    months = max(1e-9, (sessions[-1] - sessions[0]).days / 30.44)
    gross = round(sum(t["gross"] for t in trades), 2)
    charges = round(sum(t["charges"] for t in trades), 2)
    slipt = round(sum(t["slippage"] for t in trades), 2)
    net = round(sum(t["net"] for t in trades), 2)
    wins = [t for t in trades if t["net"] > 0]
    res = {
        "label": args.label, "overrides": overrides or {},
        "window": {"start": str(sessions[0]), "end": str(sessions[-1]), "sessions": len(sessions),
                   "bars_per_symbol": int(len(data["NSEI"]))},
        "capital_start": args.capital, "capital_end": round(capital, 2),
        "trades": len(trades), "wins": len(wins), "win_rate_pct": round(100 * len(wins) / len(trades), 1) if trades else 0.0,
        "gross": gross, "charges": charges, "slippage": slipt, "net": net,
        "net_per_trade": round(net / len(trades), 2) if trades else 0.0,
        "trades_per_month": round(len(trades) / months, 1),
        "max_drawdown_rs": round(max_dd, 2), "max_drawdown_pct_of_start": round(100 * max_dd / args.capital, 2),
        "no_trade_sessions": sum(1 for s in sessions_out if s["trades"] == 0),
        "candidate_evaluations": candidate_bars, "regime_neutral_bars": regime_neutral_bars,
        "gate_failures": dict(gate_fail.most_common(20)), "gate_passes_by_symbol": dict(gate_pass_counts),
        "bars_with_multiple_qualifying_signals": multi_bars,
        "breakout_bars_total": total_bk, "gate_failures_on_breakout_bars": dict(gate_fail_bk.most_common(20)),
        "sessions": sessions_out, "trades_detail": trades,
    }
    Path(args.out).write_text(json.dumps(res, indent=1))
    print(json.dumps({k: v for k, v in res.items() if k not in ("sessions", "trades_detail")}, indent=1))


if __name__ == "__main__":
    main()
