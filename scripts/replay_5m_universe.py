"""Costed replay of the APEX-3 production gate chain over 5-minute CSV bars, wide universe.

Same decision path as scripts/replay_5m_folds.py (regime -> signal gates -> sizing -> 2R target /
fee lock / late-day lock / flatten, next-bar open fills, slippage, full charges), with three
differences that exist to make the replay describe the engine that trades:

  1. Universe: any number of symbols present in the data dir (the live radar is 17 names; the
     evidence floor says a wider sample is what the question needs).
  2. Stock history: live calls evaluate_signal with 25 days of 5-minute bars
     (engine.py: hist_from_5m = now - timedelta(days=25)). The fold harness passed only today's
     bars, which turns the 20-bar relative-strength lookback into "no RS until 20 bars after the
     open" and the 14-day ADR into a flat 2.5% default. --stock-history live matches the engine;
     --stock-history today reproduces the old harness for comparison.
  3. Sessions come from the benchmark, not from the intersection of every symbol's session list,
     so one suspended symbol no longer deletes a session for the whole universe.

Usage:

    python scripts/replay_5m_universe.py --data-dir data/5m --out wide.json
    python scripts/replay_5m_universe.py --data-dir data/5m --start 2026-01-01 --end 2026-06-30 \
        --overrides '{"signal_gates.min_volume_surge_ratio": 1.4}' --label cand --out cand.json
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from apex3.config import load_config  # noqa: E402
from apex3.models import Candle, Quote, InstrumentInfo, OpeningRange, Side, Decision  # noqa: E402
from apex3.strategy.regime import evaluate_market_regime, MarketRegime  # noqa: E402
from apex3.strategy.signal import evaluate_signal  # noqa: E402
from apex3.strategy.trail import calculate_initial_stop  # noqa: E402
from apex3.indicators.atr import compute_atr  # noqa: E402
from backtest_engine import calculate_order_charges  # noqa: E402


def load_cfg(overrides: dict | None):
    raw = yaml.safe_load((REPO / "apex3/config.yaml").read_text())
    if overrides:
        for dotted, val in overrides.items():
            node = raw
            parts = dotted.split(".")
            for p in parts[:-1]:
                node = node[p]
            node[parts[-1]] = val
    tmp = Path("/tmp/cfg_replay_wide.yaml")
    tmp.write_text(yaml.safe_dump(raw))
    return load_config(str(tmp))


class SymData:
    __slots__ = ("name", "dt", "o", "h", "l", "c", "v", "sess")

    def __init__(self, name: str, df: pd.DataFrame):
        self.name = name
        df = df.copy()
        df["Datetime"] = pd.to_datetime(df["Datetime"])
        self.dt = [d.to_pydatetime() for d in df["Datetime"]]
        self.o = df["Open"].tolist()
        self.h = df["High"].tolist()
        self.l = df["Low"].tolist()
        self.c = df["Close"].tolist()
        self.v = df["Volume"].tolist()
        sess: dict[date, list[int]] = {}
        for i, d in enumerate(self.dt):
            sess.setdefault(d.date(), [i, i])[1] = i
        self.sess = sess

    def candles(self, i0: int, i1: int) -> list[Candle]:
        dt, o, h, l, c, v = self.dt, self.o, self.h, self.l, self.c, self.v
        return [Candle(dt[i], o[i], h[i], l[i], c[i], int(v[i]), True) for i in range(i0, i1 + 1)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data/5m")
    ap.add_argument("--benchmark", default="NSEI")
    ap.add_argument("--symbols", default="", help="comma list; default = every CSV except benchmark")
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--capital", type=float, default=25000.0)
    ap.add_argument("--out", default="replay_wide.json")
    ap.add_argument("--overrides", default="")
    ap.add_argument("--label", default="baseline")
    ap.add_argument("--diagnostics", action="store_true")
    ap.add_argument("--stock-history", default="live", choices=["live", "today"])
    ap.add_argument("--prefilter", default="on", choices=["on", "off"])
    ap.add_argument("--rank", default="rs", choices=["rs", "volume"])
    ap.add_argument("--atr-source", default="live", choices=["live", "ref60"])
    ap.add_argument("--trail-after-r", type=float, default=0.0,
                    help="when >0, drop the hard target and trail the stop 1R behind the best price "
                         "once the trade has moved this many R in its favour")
    args = ap.parse_args()

    overrides = json.loads(args.overrides) if args.overrides else None
    cfg = load_cfg(overrides)
    ddir = Path(args.data_dir)
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    else:
        symbols = sorted(p.stem for p in ddir.glob("*.csv") if p.stem != args.benchmark)
    bench = SymData(args.benchmark, pd.read_csv(ddir / f"{args.benchmark}.csv").sort_values("Datetime"))
    data: dict[str, SymData] = {}
    for s in symbols:
        p = ddir / f"{s}.csv"
        if not p.exists():
            continue
        data[s] = SymData(s, pd.read_csv(p).sort_values("Datetime"))
    symbols = [s for s in symbols if s in data]

    sessions = sorted(bench.sess)
    # A session that is still running cannot be scored: evaluate_signal compares the quote
    # timestamp against the wall clock whenever the dates match, so every bar of today's
    # session fails the freshness gate. Score completed sessions only.
    today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    sessions = [d for d in sessions if d < today_ist]
    if args.start:
        sessions = [d for d in sessions if d >= date.fromisoformat(args.start)]
    if args.end:
        sessions = [d for d in sessions if d <= date.fromisoformat(args.end)]

    slip = cfg.costs.slippage_per_side_pct / 100.0
    entry_start = cfg.schedule.get_time("entry_start")
    entry_cutoff = cfg.schedule.get_time("entry_cutoff")
    flatten_start = cfg.schedule.get_time("flatten_start")
    fee_lock_t, fee_lock_r = cfg.stops.fee_lock_trigger_r, cfg.stops.fee_lock_profit_r
    ld_t, ld_trig, ld_lock = (cfg.stops.late_day_protection_time, cfg.stops.late_day_lock_trigger_r,
                              cfg.stops.late_day_lock_profit_r)
    ld_h, ld_m = (int(x) for x in ld_t.split(":"))
    ld_time = time(ld_h, ld_m)
    offset = cfg.stops.fee_lock_offset_pct
    target_r = cfg.stops.target_r
    hist_days = 25 if args.stock_history == "live" else 0

    bench_all = bench.candles(0, len(bench.dt) - 1)

    capital = args.capital
    peak = capital
    max_dd = 0.0
    trades: list[dict] = []
    gate_fail = Counter()
    regime_neutral_bars = 0
    candidate_bars = 0
    prefiltered = 0
    sessions_out: list[dict] = []
    multi_bars = 0
    equity_curve: list[dict] = []
    sessions_with_data = 0

    for sd in sessions:
        b = bench.sess.get(sd)
        if b is None:
            continue
        bi0, bi1 = b
        if bi1 - bi0 < 6:
            continue
        sessions_with_data += 1
        day_start = capital
        session_realized = 0.0
        session_charges = 0.0
        halted = False
        day_trades: list[dict] = []
        max_slots = int(getattr(cfg.risk, "max_concurrent_positions", 2) or 2)
        slots = max_slots if capital >= cfg.limits.two_slot_capital_threshold_inr else min(1, max_slots)
        if capital < cfg.limits.min_live_capital_inr:
            slots = 0

        # per-symbol session state
        sess: dict[str, dict] = {}
        for s, d in data.items():
            rng = d.sess.get(sd)
            if rng is None:
                continue
            i0, i1 = rng
            today = d.candles(i0, i1)
            ob = [c for c in today if c.timestamp.time() < time(9, 30)]
            orr = OpeningRange(symbol=s, high=max((c.high for c in ob), default=0.0),
                               low=min((c.low for c in ob), default=0.0),
                               is_complete=len(ob) >= 3, candle_count=len(ob))
            # bar start time -> local index
            tmap = {c.timestamp: k for k, c in enumerate(today)}
            hist: list[Candle] = []
            if hist_days:
                hstart = max(0, bisect.bisect_left(d.dt, d.dt[i0] - timedelta(days=hist_days)))
                if hstart < i0:
                    hist = d.candles(hstart, i0 - 1)
            sess[s] = {"i0": i0, "i1": i1, "today": today, "or": orr, "tmap": tmap, "hist": hist}

        open_pos: dict[str, dict] = {}
        pending: dict[str, dict] = {}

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
                trades.append(rec)
                day_trades.append(rec)
                del open_pos[sym]

        for k in range(bi0, bi1 + 1):
            cur = bench.dt[k]
            bar_end = cur + timedelta(minutes=5)
            btime = bar_end.time()

            # 0. fill entries queued at the previous bar's close
            for sym in list(pending):
                st = sess.get(sym)
                if st is None:
                    continue
                te = st["tmap"].get(cur)
                if te is None:
                    continue
                p = pending.pop(sym)
                if sym in open_pos or len(open_pos) >= slots or slots == 0:
                    continue
                sb = st["today"][te]
                raw = sb.open
                if raw <= 0:
                    continue
                side = p["side"]
                entry = raw * (1 + slip) if side == Side.BUY else raw * (1 - slip)
                stop = p["stop"]
                r_ps = abs(entry - stop)
                if r_ps <= 0:
                    continue
                equity = capital
                for s2, q in open_pos.items():
                    st2 = sess.get(s2)
                    if st2 is None:
                        continue
                    t2 = st2["tmap"].get(cur)
                    if t2 is None:
                        continue
                    equity += (st2["today"][t2].close - q["entry"]) * q["remaining"] * (1 if q["side"] == Side.BUY else -1)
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
                capital -= fee["total_charges"]
                session_charges += fee["total_charges"]
                slip_cost = abs(entry - raw) * qty
                open_pos[sym] = {"side": side, "qty": qty, "remaining": qty, "entry": entry, "entry_time": bar_end,
                                 "stop": stop, "r_ps": r_ps,
                                 "target": entry + target_r * r_ps * (1 if side == Side.BUY else -1),
                                 "gross": 0.0, "charges": fee["total_charges"], "slip": slip_cost,
                                 "fee_locked": False, "ld_locked": False}

            # 1. manage open positions
            for sym in list(open_pos):
                pos = open_pos[sym]
                st = sess.get(sym)
                if st is None:
                    continue
                te = st["tmap"].get(cur)
                if te is None:
                    continue
                sb = st["today"][te]
                hi, lo, op, cl = sb.high, sb.low, sb.open, sb.close
                side = pos["side"]
                stop = pos["stop"]
                if (side == Side.BUY and lo <= stop) or (side == Side.SELL and hi >= stop):
                    fill = min(stop, op) if side == Side.BUY else max(stop, op)
                    exitp = fill * (1 - slip) if side == Side.BUY else fill * (1 + slip)
                    reason = "FEE_LOCK_STOP" if pos["fee_locked"] else ("LATE_DAY_LOCK_STOP" if pos["ld_locked"] else "STRUCTURAL_STOP")
                    close_pos(sym, pos, pos["remaining"], exitp, reason, bar_end, abs(exitp - fill) * pos["remaining"])
                    continue
                tgt = pos["target"]
                if args.trail_after_r > 0:
                    tgt = None
                if tgt is not None and ((side == Side.BUY and hi >= tgt) or (side == Side.SELL and lo <= tgt)):
                    close_pos(sym, pos, pos["remaining"], tgt, "TARGET_2R", bar_end, 0.0)
                    continue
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
                if args.trail_after_r > 0 and r_mult >= args.trail_after_r:
                    trail = (hi - (r_mult - 1.0) * pos["r_ps"]) if side == Side.BUY else (lo + (r_mult - 1.0) * pos["r_ps"])
                    if (side == Side.BUY and trail > pos["stop"]) or (side == Side.SELL and trail < pos["stop"]):
                        pos["stop"] = trail
                if btime >= flatten_start:
                    exitp = cl * (1 - slip) if side == Side.BUY else cl * (1 + slip)
                    close_pos(sym, pos, pos["remaining"], exitp, f"EOD_FLATTEN_{flatten_start.strftime('%H%M')}",
                              bar_end, abs(exitp - cl) * pos["remaining"])

            # daily loss halt
            unreal = 0.0
            for sym, pos in open_pos.items():
                st = sess.get(sym)
                if st is None:
                    continue
                te = st["tmap"].get(cur)
                if te is None:
                    continue
                unreal += (st["today"][te].close - pos["entry"]) * pos["remaining"] * (1 if pos["side"] == Side.BUY else -1)
            if session_realized + unreal - session_charges <= -(day_start * cfg.risk.daily_loss_limit_pct / 100.0):
                halted = True

            # 2. new entries
            if not (entry_start <= btime <= entry_cutoff) or halted or len(open_pos) >= slots or slots == 0:
                continue
            bench_from = bisect.bisect_left(bench.dt, cur - timedelta(days=25))
            bench_candles = bench_all[bench_from:k + 1]
            reg = evaluate_market_regime(bench_candles, cfg.regime)
            if reg.regime == MarketRegime.NEUTRAL:
                regime_neutral_bars += 1
                if args.diagnostics:
                    gate_fail["REGIME_NEUTRAL_BAR"] += 1
                continue
            cands = []
            for sym in symbols:
                if sym in open_pos or sym in pending:
                    continue
                st = sess.get(sym)
                if st is None or not st["or"].is_complete:
                    continue
                te = st["tmap"].get(cur)
                if te is None or te < 3:
                    continue
                sb = st["today"][te]
                orr = st["or"]
                if args.prefilter == "on":
                    # necessary condition of the breakout gate (cushion >= 0): a close inside the
                    # opening range can never produce a signal, so skip the full gate chain.
                    if reg.regime == MarketRegime.BULLISH and sb.close < orr.high:
                        prefiltered += 1
                        continue
                    if reg.regime == MarketRegime.BEARISH and sb.close > orr.low:
                        prefiltered += 1
                        continue
                tc = (st["hist"] + st["today"][:te + 1]) if hist_days else st["today"][:te + 1]
                day_open = st["today"][0].open
                inst = InstrumentInfo(symbol=sym, upper_circuit=day_open * 1.10, lower_circuit=day_open * 0.90, tick_size=0.05)
                cp = sb.close
                q = Quote(symbol=sym, exchange="NSE", last_price=cp, bid=cp - 0.05, ask=cp + 0.05,
                          volume=int(sb.volume), timestamp=cur, is_fresh=True)
                sig = evaluate_signal(symbol=sym, stock_candles_5m=tc, benchmark_candles_5m=bench_candles,
                                      opening_range=orr, market_regime=reg.regime, instrument=inst,
                                      quote=q, config=cfg.signal, is_entry_window=True)
                candidate_bars += 1
                if args.diagnostics and sig.decision not in (Decision.PROPOSED_LONG, Decision.PROPOSED_SHORT):
                    gate_fail[sig.reason_codes[0] if sig.reason_codes else "UNKNOWN"] += 1
                if sig.decision in (Decision.PROPOSED_LONG, Decision.PROPOSED_SHORT):
                    cands.append((sig, inst, sb, te, st))
            if not cands:
                continue
            if len(cands) > 1:
                multi_bars += 1
            if args.rank == "volume":
                cands.sort(key=lambda it: it[0].relative_volume, reverse=True)
            else:
                cands.sort(key=lambda it: (it[0].relative_strength if it[0].side == Side.BUY else -it[0].relative_strength,
                                           it[0].relative_volume), reverse=True)
            qualified = min(slots - len(open_pos), len(cands))
            taken = 0
            for sig, inst, sb, te, st in cands:
                if taken >= cfg.risk.max_new_entries_per_bar:
                    break
                entry_ref = sb.close
                if args.atr_source == "ref60":
                    g = st["i0"] + te
                    atr_bars = data[sig.symbol].candles(max(0, g - 59), g)
                else:
                    atr_bars = (st["hist"] + st["today"][:te + 1])
                atr_series = compute_atr([c.high for c in atr_bars], [c.low for c in atr_bars],
                                         [c.close for c in atr_bars], period=cfg.stops.initial_atr_period)
                atr = atr_series[-1] if atr_series else entry_ref * 0.01
                stop = calculate_initial_stop(side=sig.side, entry_price=entry_ref, signal_low=sb.low,
                                              signal_high=sb.high, atr_value=atr, config=cfg.stops,
                                              tick_size=inst.tick_size)
                if (sig.side == Side.BUY and stop >= entry_ref) or (sig.side == Side.SELL and stop <= entry_ref):
                    continue
                r_pct = abs(entry_ref - stop) / entry_ref
                if r_pct < cfg.signal.min_stop_distance_pct or r_pct > cfg.signal.max_stop_distance_pct:
                    if args.diagnostics:
                        gate_fail["STOP_WIDTH"] += 1
                    continue
                pending[sig.symbol] = {"side": sig.side, "stop": stop, "qualified": qualified}
                taken += 1

        for sym, pos in list(open_pos.items()):
            st = sess.get(sym)
            last = st["today"][-1]
            exitp = last.close * (1 - slip) if pos["side"] == Side.BUY else last.close * (1 + slip)
            close_pos(sym, pos, pos["remaining"], exitp, "DATA_END", last.timestamp + timedelta(minutes=5), 0.0)
        day_net = round(sum(t["net"] for t in day_trades), 2)
        capital = round(day_start + day_net, 2)
        peak = max(peak, capital)
        max_dd = max(max_dd, peak - capital)
        sessions_out.append({"date": sd.isoformat(), "trades": len(day_trades), "net": day_net,
                             "equity": round(capital, 2), "halt": halted})
        equity_curve.append({"date": sd.isoformat(), "equity": capital})

    months = max(1e-9, (sessions_out[-1]["date"] and (date.fromisoformat(sessions_out[-1]["date"]) - date.fromisoformat(sessions_out[0]["date"])).days) / 30.44) if sessions_out else 1.0
    gross = round(sum(t["gross"] for t in trades), 2)
    charges = round(sum(t["charges"] for t in trades), 2)
    slipt = round(sum(t["slippage"] for t in trades), 2)
    net = round(sum(t["net"] for t in trades), 2)
    wins = [t for t in trades if t["net"] > 0]
    days = (date.fromisoformat(sessions_out[-1]["date"]) - date.fromisoformat(sessions_out[0]["date"])).days if sessions_out else 0
    ret_pct = 100.0 * (capital - args.capital) / args.capital
    ann_pct = (100.0 * ((capital / args.capital) ** (365.0 / days) - 1.0)) if days > 0 and capital > 0 else 0.0
    res = {
        "label": args.label, "overrides": overrides or {}, "stock_history": args.stock_history,
        "prefilter": args.prefilter, "universe": len(symbols), "symbols": symbols,
        "window": {"start": sessions_out[0]["date"] if sessions_out else None,
                   "end": sessions_out[-1]["date"] if sessions_out else None,
                   "sessions": len(sessions_out), "days": days},
        "capital_start": args.capital, "capital_end": round(capital, 2),
        "return_pct": round(ret_pct, 2), "annualised_pct": round(ann_pct, 2),
        "trades": len(trades), "wins": len(wins),
        "win_rate_pct": round(100 * len(wins) / len(trades), 1) if trades else 0.0,
        "gross": gross, "charges": charges, "slippage": slipt, "net": net,
        "net_per_trade": round(net / len(trades), 2) if trades else 0.0,
        "trades_per_month": round(len(trades) / months, 1),
        "max_drawdown_rs": round(max_dd, 2), "max_drawdown_pct_of_start": round(100 * max_dd / args.capital, 2),
        "no_trade_sessions": sum(1 for s in sessions_out if s["trades"] == 0),
        "candidate_evaluations": candidate_bars, "prefiltered_skips": prefiltered,
        "regime_neutral_bars": regime_neutral_bars,
        "gate_failures": dict(gate_fail.most_common(25)),
        "bars_with_multiple_qualifying_signals": multi_bars,
        "sessions": sessions_out, "trades_detail": trades, "equity_curve": equity_curve,
    }
    Path(args.out).write_text(json.dumps(res, indent=1))
    print(json.dumps({k: v for k, v in res.items() if k not in ("sessions", "trades_detail", "equity_curve")}, indent=1))


if __name__ == "__main__":
    main()
