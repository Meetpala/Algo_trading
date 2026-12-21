# The evidence floor: how much data a strategy change needs before it can be judged

This document exists because the same question keeps coming back: **is the strategy good enough
for live?** The honest answer is not a yes or a no. It is a statement about sample size, and this
page states it once, with the numbers, so it can be read without anyone re-deriving it.

## 1. What we can measure today

The most recent measurement (2026-09-23 to 2026-12-21, 60 sessions, 17 radar symbols, 5-minute
bars from Yahoo Finance `.NS`, current `config.yaml`, charges computed from actual turnover plus
0.05% slippage per side):

| Measure | Value |
|---|---|
| Trades | 14 (4.8 per month) |
| Win rate | 50% |
| Gross | +Rs 2,116 |
| Charges | Rs 1,004 (Rs 71.68 per trade) |
| Slippage | Rs 877 (Rs 62.67 per trade) |
| Net | +Rs 1,113 |
| **Net per trade** | **+Rs 79.5** |
| Mean notional per trade | Rs 70,274 a side |
| Max drawdown | Rs 1,754 (7.0% of Rs 25,000) |

Round-trip friction is **Rs 134 per trade, 0.19% of notional**. That is 0.27R against the Rs 500
risk budget (2% of Rs 25,000). The edge that survives is Rs 79.5 a trade. Any claim of a
round-trip cost near Rs 40 is understated by about Rs 32 and should be corrected wherever it
appears.

## 2. Why 14 trades cannot settle anything

The spread of a single trade's net result on this window is large: standard deviation **Rs 586**.
The standard error of the mean over 14 trades is therefore `586 / sqrt(14) = Rs 157`, which is
twice the mean it is trying to measure. The same 14 trades are consistent with a true edge of
zero, and consistent with Rs 400 a trade. Neither the sign nor the size of the edge is established.

The number of trades needed for a claim follows from the same arithmetic, at 95% confidence:

| Claim | Trades needed | Time at 4.8 trades/month |
|---|---|---|
| Mean net per trade is above zero | ~209 | ~43 months |
| A change adds +Rs 50 per trade (two arms) | ~1,054 per arm | ~18 years |
| A change adds +Rs 100 per trade (two arms) | ~264 per arm | ~4.5 years |
| A change adds +Rs 160 per trade (two arms) | ~103 per arm | ~1.8 years |

Two consequences. First, the current configuration is **unproven**, not "good enough": the data
cannot distinguish it from a losing system. Second, only large changes can be judged at all on
data of this size. A tweak worth Rs 20 a trade is not measurable here, whatever the backtest says.

## 3. Fold scoring, and why one split is not enough

Choosing on one half and scoring on the other is better than nothing, but a single 20-session
holdout of 4 trades is a coin flip. The instrument for a small sample is **rolling folds**: cut
the data into contiguous blocks, score the candidate and the baseline in every block, and count
blocks won rather than the size of one win.

Measured on this window, four folds of 15 sessions, baseline net by fold: +Rs 972, -Rs 613,
+Rs 61, +Rs 693. Note that the baseline itself has a losing fold, and each fold holds 2-5 trades,
so one trade moves a fold by more than most changes are worth.

Candidate results (net per fold against baseline; W/L/T = folds won / lost / tied):

| Candidate change | W/L/T | Fold nets (Rs) | Total net | Net/trade |
|---|---|---|---|---|
| Baseline (no change) | - | 972, -613, 61, 693 | 1,113 | 79.5 |
| Volume surge 1.70x -> 1.40x | 1/1/2 | 972, 326, 61, 606 | 1,965 | 109.1 |
| Volume surge 1.70x -> 1.50x | 1/1/2 | 972, -583, 61, 595 | 1,044 | 61.4 |
| Volume surge 1.70x -> 2.00x | 2/2/0 | 1,619, -601, -227, 291 | 1,082 | 108.2 |
| Volatility floor 0.22% -> 0.18% | 3/1/0 | 1,758, -1,694, 573, 985 | 1,623 | 73.8 |
| Target 2.0R -> 1.5R | 1/2/1 | 492, -613, 433, 449 | 761 | 54.4 |
| Opening-range width 1.25% -> 1.60% | 0/0/4 | no change | 1,113 | 79.5 |
| ADR exhaustion 60% -> 75% | 0/0/4 | no change | 1,113 | 79.5 |
| Rank candidates by volume instead of relative strength | 0/0/4 | no change | 1,113 | 79.5 |
| NIFTY + symbol VWAP alignment | 0/0/4 | no change | 1,113 | 79.5 |

**Eligibility rule.** A change is eligible only if it wins a majority of folds (at least 3 of 4,
ties counting as not won) **and** no fold loses more than Rs 250 against the baseline. On the
table above, nothing is eligible. The volatility-floor change wins 3 of 4 folds but its losing
fold is -Rs 1,081 against baseline, which is exactly the kind of blow-up the rule exists to catch.
The volume-gate changes that looked good on one split do not win a majority of folds.

The three no-change rows are informative: opening-range width and ADR exhaustion never bind
because those setups die on later gates anyway, ranking has nothing to do because no bar in the
window produced two qualifying signals, and the NIFTY VWAP alignment is already enforced inside
the regime filter (`apex3/strategy/regime.py`).

## 4. What data would be enough

The binding limit is trades per month, not years of history. Two levers:

1. **Longer history.** `scripts/export_5m_data.py --years 4` pulls four years of 5-minute bars
   from Kite for the same universe. At 4.8 trades a month that is roughly 230 trades: enough to
   show whether the mean is above zero, and enough to judge a change worth about Rs 100 a trade.
   It is not enough for Rs 50.
2. **More symbols.** Frequency scales roughly with the number of instruments that pass the same
   selectivity. Doubling the radar to ~34 names roughly doubles trades per month, which halves
   the time every row in the table above needs.

Both together (four years, ~34 symbols) put ~460 trades behind a judgement, which is the first
sample size on which a Rs 100-per-trade change can be attributed rather than guessed.

## 5. What to say when asked "is it good enough for live"

> Not yet demonstrated. Over the last 60 sessions it took 14 trades and made Rs 79 net per trade
> after Rs 134 of friction, with a 7% drawdown. Fourteen trades cannot distinguish that from
> break-even: proving the edge needs about 200 trades, which is roughly three and a half years at
> this frequency. Paper trading is the right place for it until the sample is larger or the
> universe is wider.

That is a statement about evidence, not about the code. The engine's execution, risk gates and
cost model are separately tested; this page is only about what the trade record can prove.

---
Method note: every figure above comes from a replay of the production gate chain
(`apex3.strategy.signal.evaluate_signal`, `apex3.strategy.regime`, `apex3.config`) with next-bar
open fills, 0.05% slippage per side and the full charge schedule, driven by
`scripts/replay_5m_folds.py`. The 5-minute bars came from Yahoo Finance because the Kite export
needs his daily login; the window rolls forward, so a later run's out-of-sample half is new data.
