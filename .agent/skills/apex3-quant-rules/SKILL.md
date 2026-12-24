---
name: apex3-quant-rules
description: >-
  Permanent quantitative trading rules, runtime capital sizing, Zerodha statutory friction constraints,
  structural stop-loss and 2.0R target protocols, and mandatory verification for the APEX-3 algo engine.
  Activate whenever modifying apex3/ codebase or backtest_3months.py.
---

# APEX-3 Quantitative Invariants & Production Trading Rules

These are the invariants of the **APEX-3 Intraday Trend Following System**. Whenever proposing,
generating, modifying or testing code in `@apex3/` or `@backtest_3months.py`, follow every invariant
below.

**The numbers here restate `apex3/config.yaml`, which is the single source of truth.** If this file
and `config.yaml` ever disagree, `config.yaml` wins and this file is the bug. Read the YAML, not the prose.

---

## 1. Capital Base & Exposure Constraint

* **Trading capital is read from the broker at runtime, not configured.**
  * At startup and on every strategy loop the engine calls the broker's equity margin endpoint and
    uses **net available cash** - Kite `margins(segment="equity")["available"]["live_balance"]`.
  * Rs. 21,000 available trades as 21,000. Rs. 15,000 trades as 15,000. Rs. 32,000 as 32,000.
  * Cash, **not** the margin Kite would lend. Sizing off borrowed margin multiplies exposure for the
    same stop distance.
  * Resolved in `apex3/strategy/sizer.py::resolve_trading_capital`; audited in
    `TradingCapital.describe()` and the engine's "Trading capital: ..." log line.
  * **No hardcoded fallback.** A failed or zero read returns `ok=False` and the engine refuses to
    size new positions (`CAPITAL_READ_FAILED` / `CAPITAL_UNAVAILABLE`).
  * `account.capital_source: "config_override"` + a positive `account.capital_override_inr` pins the
    capital to a fixed amount. Opt-in, off by default.
* **Floor and slot thresholds** (`account.*` in `config.yaml`):
  * Below **Rs. 15,000** of capital: no new entries (`min_live_capital_inr`).
  * Rs. 15,000 - 24,999: **1** concurrent slot.
  * Rs. 25,000 and above: **2** concurrent slots (`two_slot_capital_threshold_inr`), never more.
* **Safety reserve**: **5.0%** of available cash stays idle (`safety_reserve_buffer_pct`), so Rs. 21,000
  gives Rs. 19,950 of usable margin, and at 4.0x that is Rs. 79,800 of buying power split across the slots.
* **Risk per trade**: **2.00%** of trading capital (`risk_per_trade_pct`), inclusive of statutory charges.
  On Rs. 21,000 that is Rs. 420 maximum loss per trade.
* **Combined open risk cap**: **4.00%** (`max_combined_open_risk_pct`).
* **Hard daily loss stop**: **4.00%** of trading capital (`daily_loss_limit_pct`) - on Rs. 21,000 that is
  -Rs. 840. Breaching it halts new entries and liquidates open positions.
* **New entries per bar**: **1** on any single 5-minute candle (`max_new_entries_per_bar: 1`), deploying
  only into the highest-conviction qualifying breakout.
* **Entry window**: **09:35 to 13:00 IST** (`entry_start_time` / `entry_cutoff_time`). The 09:35 start
  requires the first completed post-opening-range 5-minute bar; the 13:00 cutoff leaves at least
  1h 55m to reach 2.0R before the 14:55 liquidation.
* **`starting_capital` / `paper_starting_capital` (Rs. 25,000)** only seeds PaperBroker and the
  backtest harnesses. It is **not** live capital.

---

## 2. Friction Rule: Exact Zerodha & Statutory Fee Accounting

Every backtest, simulation, or live sizing change **must** compute exact round-trip Zerodha + NSE
statutory charges:

* **Brokerage**: 0.03% of turnover or Rs. 20.00 per executed order, whichever is lower (both legs).
* **STT**: 0.025% on **sell** turnover only.
* **NSE exchange turnover charge**: 0.00318% on total turnover.
* **SEBI turnover charge**: 0.00010% (Rs. 10 per crore) on total turnover.
* **Stamp duty**: 0.003% on **buy** turnover only.
* **GST**: 18.0% on (brokerage + NSE turnover charge + SEBI fee).

### Friction thresholds

* **Per-trade sizing gate**: reject at sizing when estimated round-trip charges exceed **18.0%** of the
  expected 2.0R gross profit (`max_fee_to_profit_ratio: 0.18`).
* **Spread gate**: bid-ask spread <= **4.0 bps** (`max_spread_bps: 4.0`).
* **Loss bound**: quantity is reduced until stop-loss risk **plus** statutory charges fits inside the
  per-trade risk budget (`bound_loss_with_charges: true`).

---

## 3. Stop & Target Rule: Structural Anchor, Fixed 2.0R & Fee Lock

Continuous trailing stop-loss is **disabled** (`trail_enabled: false`) because it choked momentum
runners. Trades use a structural anchor plus one-time fee-protection steps:

* **Structural stop anchor**:
  * LONG: `Initial Stop = floor_tick(Swing Low_5 - 1.5 x ATR_14)`
  * SHORT: `Initial Stop = ceil_tick(Swing High_5 + 1.5 x ATR_14)`
  * The 1.5x ATR buffer is mandatory (`atr_stop_multiplier: 1.5`).
* **Stop-width bounds** (`min_stop_distance_pct` 0.0055 / `max_stop_distance_pct` 0.0085):
  * R% < **0.55%** rejected: stops too narrow, charges eat the payout.
  * R% > **0.85%** rejected: stops too wide, 2.0R needs an intraday move that does not arrive before 14:55.
* **Volatility and exhaustion filters**:
  * ATR_14 / price >= **0.22%** (`min_atr_pct`), baseline ADR >= 2.5% (`min_adr_baseline`).
  * Reject when the stock has already consumed > **60%** of its baseline ADR (`max_adr_consumed_pct`).
  * Close Location Value >= **0.65** (`min_clv_ratio`).
  * Opening range width <= **1.25%** (`max_or_width_pct`); breakout must clear the range by >= 0.15 x ATR
    (`min_breakout_cushion_atr`).
* **Target**: fixed **2.0R** limit order (`target_r_multiple: 2.0`), placed with the entry.
* **Fee-lock steps** (one-time, never loosened):
  1. At **>= +1.60R** favourable excursion, step the stop to preserve **+0.60R** net of charges
     (`fee_lock_trigger_r`, `fee_lock_profit_r`, `fee_lock_offset_pct: 0.15%`).
  2. At **14:15 IST**, if the trade is at **>= +1.15R**, step the stop to preserve **+0.35R**
     (`late_day_lock_trigger_r`, `late_day_lock_profit_r`).
* **EOD liquidation**: square off at **14:55 IST**, verify flat by **14:58 IST**, well before Zerodha's
  15:15 RMS window.
* **Modification budget**: Kite allows 25 modifications per order; stop modifying with 3 in reserve
  (`modification_headroom: 3`).

---

## 4. Live Execution Safety & Broker Reconciliation Invariants

* **Partial fill protection**:
  * On any partial fill the unfilled remainder is immediately cancelled and confirmed with the broker
    before protection is placed.
  * The protective stop is placed for **strictly the filled quantity**.
  * The position stays `OPEN_UNPROTECTED` until the broker confirms the stop as `TRIGGER_PENDING`.
    Only `TRIGGER_PENDING` counts as valid resting protection; `OPEN` and `COMPLETE` do not.
  * If protection is unconfirmed within the timeout, the position is liquidated.
* **Managed `EXITING` state**: at the 2.0R target the resting stop is cancelled and verified before the
  take-profit exit is submitted; the exit order id is tracked and polled, never duplicated.
* **Tracked one-shot EOD and emergency flatten**: cancel resting orders, submit market exits, poll the
  broker until net quantity is 0, then return `FLATTEN_COMPLETED` without re-submitting.
* **Feed freshness**: quotes must carry source timestamps; older than 15s (`stale_threshold_sec`) or
  missing depth fails closed. No synthetic spreads, no LTP substitution, no fabricated circuit limits.
* **Restart recovery**: open positions reconcile against broker orders by session tag; resting
  `TRIGGER_PENDING` stops reconnect without a false `UNKNOWN_MANUAL_POSITIONS` halt.
* **Hard daily stop liquidation**: breaching the daily limit halts entries **and** runs the flatten
  sequence, so the loss ceiling is enforced, not merely logged.
* **Decoupled risk management**: compliance gates (live enabled, static IP, SEBI acknowledgement) gate
  **new entries only**. Managing open positions, fee locks and EOD flatten stay active regardless.
* **2026 NSE calendar**: 15 weekday holidays plus special sessions (e.g. Muhurat 2026-11-08) that block
  new MIS entries (`SPECIAL_SESSION_NO_MIS`).

---

## 5. Mandatory Verification Protocol

Before declaring changes complete on `@apex3/` or `@backtest_3months.py`:

1. **Unit and integration suite** - must be green, no exceptions:
   ```powershell
   python -m pytest -q
   ```
   Currently 260 tests across 28 modules (`apex3/tests/`). Do not lower the count to make a change pass.
2. **Paper-mode smoke run** - boots, builds an opening range, and returns decisions without a broker
   login:
   ```powershell
   python -m apex3.main --simulate
   ```
3. **Capital path check** - `apex3/tests/test_dynamic_capital.py` must cover the broker read at
   21k / 15k / 32k, a failed read, a partial fill and the config override. Any change to sizing that
   leaves those cases untested is incomplete.
4. **Historical benchmarks are artifacts, not invariants.** The committed reports
   (`strategy_oos_report.json`, `backtest_summary.json`, the `*_audit.json` family) were produced with a
   **Rs. 15,000 base and 0.25% risk**, which is not the current configuration. Quote them only with that
   caveat, and re-run the script before claiming a fresh number.

---

## 6. Core Logic Change Gate: Beat 1-Year FD Benchmark

* **No core trading logic change without beating the 1-year FD return.**
  * Before modifying any core signal, regime, stop/target, sizing, or entry/exit parameter in
    `apex3/config.yaml` or `apex3/strategy/`, run the execution-realistic 1-year replay (`backtest_1year.py` /
    `run_fast_backtest` with exact Zerodha + statutory charges, spread, and slippage) on the active
    configuration.
  * **Hard acceptance threshold**: the proposed change **must** deliver **net realized 1-year ROI strictly
    greater than a standard 1-year Indian Bank Fixed Deposit (~7.0% p.a.)** AND beat (or improve
    risk-adjusted return/drawdown over) the current baseline without inflating drawdown or friction
    above the 18% / 26% caps.
  * If a proposed tweak fails to beat 1-year FD returns net of all charges, **reject the change and
    keep the existing core logic**.
