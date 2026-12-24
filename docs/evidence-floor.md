# The evidence floor: what the trade record can and cannot settle

This document exists because the same question keeps coming back: **is the strategy good enough
for live?** It states the measurement, what that measurement can support, and the two gate defects
found while measuring it, so none of it has to be re-derived.

## 1. The current measurement

Window 2026-09-24 to 2026-12-22, 60 sessions, 17 radar symbols, 5-minute bars from Yahoo Finance
(`.NS`), `config.yaml` as it stands on main (including the 14:25 flatten), live gate inputs - 25
days of 5-minute bars for both the symbol and the benchmark, as `apex3/strategy/engine.py` supplies
them - charges computed from actual turnover, 0.05% slippage a side, next-bar-open fills, Rs 25,000
capital, two slots.

| Measure | Value |
|---|---|
| Trades | 21 (7.2 a month) |
| Win rate | 38.1% |
| Gross | -Rs 844 |
| Charges | Rs 1,417 (Rs 67.47 a trade) |
| Slippage | Rs 1,300 (Rs 61.90 a trade) |
| Net | **-Rs 2,261** |
| **Net per trade** | **-Rs 108** |
| Mean notional a side | Rs 65,085 |
| Max drawdown | Rs 3,298 (**13.2%** of capital) |

Round-trip friction is **Rs 129 a trade, 0.20% of notional**, which is 0.26R against the Rs 500
risk budget (2% of Rs 25,000). The raw edge before friction is negative on this window, so there is
nothing left after it. The drawdown also breaches `benchmarks.max_drawdown_pct: 10.0`, the repo's
own ceiling for a deployable result.

Exit mix: 9 structural stops, 9 flat at 14:25, 2 targets at 2R, 1 fee-lock stop.

### Correction: the earlier figures in this document were wrong

An earlier version of this page reported 14 trades, +Rs 1,113 net and Rs 79.5 net a trade for
2026-09-23 to 2026-12-21, and an intermediate correction reported 29 trades at -Rs 152. Both were
wrong, for the same class of reason: the replay fed the gates less history than live does.

- The first figure fed `evaluate_signal` **today's bars only**, while live feeds it **25 days**
  (`engine.py:752`, `hist_from_5m = now - timedelta(days=25)`, used at 2535 and 2546). Two gates
  read that history: relative strength returns 0.0 below `lookback` bars and then rejects both
  directions, so no entry could fire before about 10:55; and with no prior dates the ADR gate fell
  back to the `min_adr_baseline` 2.5% floor instead of each symbol's own ADR, which made it
  permissive rather than strict.
- The intermediate figure fixed the symbol history but still gave the **regime** only 100 benchmark
  bars, which is a ~1.5-day EMA-50 rather than the 25-day one live computes, and that is far more
  permissive.

With both inputs matching live, the same window produces 21 trades and a loss, not 13 trades and a
profit. The figures above are the ones to quote. Two other measurements agree with them: a
wide-universe replay over 12 months (-Rs 104 to -Rs 138 a trade, -65% compounded) and a
daily-horizon test (-12%).

The lesson is worth keeping: in a gate chain this selective, the inputs decide the answer. A replay
that is wrong by one history window can turn a losing system into a profitable one, which is why
every figure here names its inputs.

## 2. What this sample can and cannot support

The standard deviation of a single trade's net on this window is **Rs 498**. Over 21 trades the
standard error of the mean is `498 / sqrt(21) = Rs 109`, so the measured -Rs 108 a trade is about
one standard error from zero: this window cannot establish even the sign of the edge on its own.
What it does establish is the cost line, which is measured directly rather than inferred: Rs 129 of
friction against a gross edge of about Rs 21 a trade.

For any future claim, the same arithmetic sets the requirement:

| Claim | Trades needed | Time at 7.2 trades/month |
|---|---|---|
| Mean net per trade differs from zero at this effect size | ~82 | ~11 months |
| A change adds +Rs 100 per trade (two arms) | ~190 per arm | ~2 years |
| A change adds +Rs 50 per trade (two arms) | ~762 per arm | ~9 years |

The practical reading: at this frequency a large change (Rs 100 a trade) needs about two years of
sessions to measure; a subtle one is not measurable at all. Any change smaller than that has to be
justified by reasoning, not by a backtest.

## 3. Why the candidate search is closed

Ten single-variable candidates were scored on contiguous folds of this window (volume-surge
threshold at 1.40x, 1.50x and 2.00x, volatility floor 0.18%, target 1.5R, opening-range width
1.60%, ADR exhaustion 75%, ranking by volume ratio, and NIFTY VWAP alignment). None won a majority
of folds without one fold losing badly, and three of them changed nothing at all because the gates
they touch never bind. Those runs used the defective inputs described above, so they are superseded
rather than refuted; the family is closed regardless, for the reason in the next paragraph.

The family is closed for a simpler reason than sample size: three independent replays now agree
that the raw edge before friction is about zero and friction is 0.25R, so the question is no longer
"which gate should move". A change that loses less money is not an improvement worth shipping.

## 4. Two gate defects found while replaying

Both are latent in live trading because live supplies 25 days of history. Both become live the
moment that history is short, which is exactly what a broker history outage produces, and neither
fails closed.

1. **Relative strength fails shut on short history.** `compute_relative_strength`
   (`apex3/strategy/signal.py`) returns `0.0` when either series has fewer than `lookback` bars.
   The gate then rejects a long (`rel_perf > 0` required) and a short (`rel_perf < 0` required), so
   every entry is blocked and reported as `WEAKER_THAN_BENCHMARK` or `STRONGER_THAN_BENCHMARK`.
   The reason code points at the stock, not at the missing history, which is what makes it
   expensive to diagnose.
2. **ADR fails open on short history.** When the supplied candles cover fewer than two prior dates,
   `adr14_pct` falls back to `min_adr_baseline` (2.5%), so the exhaustion gate becomes "today's
   range under 1.5%" for every symbol, regardless of that symbol's real daily range. A truncated
   history therefore *loosens* the gate instead of blocking entries.

The fix in both cases is the same shape: treat insufficient history as an explicit fail-closed
condition with its own reason code, rather than letting a gate silently change meaning.

## 5. What to say when asked "is it good enough for live"

> No. Over the last 60 sessions the current configuration took 21 trades and lost about Rs 108 on
> each after Rs 129 of charges and slippage, with a 13.2% drawdown - past the 10% ceiling the repo
> sets for a deployable result. Three independent replays agree there is no edge before costs. It
> belongs in paper until the design changes, not until the sample grows.

That is a statement about the strategy, not the code. The engine's execution, risk gates and cost
model are separately tested; this page is only about what the trade record shows.

---
Method note: every figure comes from `scripts/replay_5m_folds.py`, which replays
`apex3.strategy.regime`, `apex3.strategy.signal.evaluate_signal` and the sizing rules in
`apex3.config` with next-bar-open fills, 0.05% slippage a side and the full charge schedule, and
takes a candidate change as dotted `config.yaml` overrides so a test never edits `config.yaml`.
The 5-minute bars came from Yahoo Finance, which only serves 60 days at that interval; the window
rolls forward, so each run's out-of-sample half is new data.
