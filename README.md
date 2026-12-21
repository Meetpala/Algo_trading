# APEX-3: Zerodha Intraday Trading System (NSE Cash Equity)

> [!IMPORTANT]
> **Complete Master Blueprint & 3-Month Performance Statement**:  
> For the comprehensive strategy specification, technical hurdles overcome, and 3-month backtest results across the 22-stock universe, 10 elite trend leaders, and baseline core stocks, see **[APEX3_TRADING_MASTER.md](file:///c:/Users/itsme/OneDrive/Desktop/Algo%20Trading/APEX3_TRADING_MASTER.md)**.

> [!WARNING]
> **NO GUARANTEE OF PROFIT OR FILL**: Intraday equity trading with leverage and stop orders carries substantial financial risk. Stop-loss limit (SL) orders can fail to fill during rapid price movements, circuit limits, or exchange outages. Broker square-off timings can vary and are a backstop only. This system makes **no claim or guarantee of profitable edge, fill execution, or exit pricing**.

---

## 1. System Overview & Architecture

APEX-3 is a conservative, deterministic Python intraday trading system designed for NSE cash equities using **MIS (Margin Intraday Squareoff)** via the Zerodha Kite Connect v3 API.

The system is **simulation-first**: it boots in **Paper Trading Mode** by default and cannot submit live orders unless an explicit 6-stage compliance and safety gate is satisfied.

```
                    ┌────────────────────────────────────────────────────────┐
                    │               Operator Dashboard (Flask)               │
                    │               Bound strictly to 127.0.0.1              │
                    └───────────────────────────┬────────────────────────────┘
                                                │
                                    ┌───────────▼───────────┐
                                    │    Strategy Engine    │
                                    │ (12-Step Determinism) │
                                    └───────────┬───────────┘
                         ┌──────────────────────┼──────────────────────┐
                         ▼                      ▼                      ▼
                  ┌──────────────┐       ┌──────────────┐       ┌──────────────┐
                  │Market Regime │       │Signal Gen &  │       │Position Size │
                  │  (NIFTY 50)  │       │ 8 Entry Gates│       │& Equal Budget│
                  └──────────────┘       └──────────────┘       └──────────────┘
                         │                      │                      │
                         └──────────────────────┼──────────────────────┘
                                                │
                                    ┌───────────▼───────────┐
                                    │    Broker Interface   │
                                    └───────────┬───────────┘
                                                │
                         ┌──────────────────────┴──────────────────────┐
                         ▼                                             ▼
                 ┌───────────────┐                             ┌───────────────┐
                 │  PaperBroker  │                             │  KiteAdapter  │
                 │ (In-memory,   │                             │(Live-gated,   │
                 │ deterministic)│                             │  token rate)  │
                 └───────────────┘                             └───────────────┘
```

---

### Configuration source of truth

`apex3/config.yaml` is the only place strategy numbers live, and `apex3/config.py` is the only
thing that reads them. Every other document - this README, the ops manual, the strategy
specification, the agent rule files - restates these values and must match them. If a doc and
`config.yaml` disagree, `config.yaml` wins and the doc is the bug.

| Setting | Value the code loads (`apex3/config.yaml`) |
|---|---|
| Trading capital | **Read from the broker every loop** - see "Trading capital" below. `starting_capital: 25000` only seeds paper mode and the backtest harnesses |
| Minimum live capital to open new trades | Rs. 15,000 (`min_live_capital_inr`) |
| Second concurrent slot unlocks at | Rs. 25,000 (`two_slot_capital_threshold_inr`) |
| Concurrent positions | 2 (`max_concurrent_positions`), max 1 new entry per 5m bar |
| Risk per trade | 2.00% of trading capital (`risk_per_trade_pct`) |
| Max combined open risk | 4.00% (`max_combined_open_risk_pct`) |
| Hard daily loss stop | 4.00% of trading capital (`daily_loss_limit_pct`) |
| Intraday leverage | 4.0x ceiling, broker-reported actual (`max_intraday_leverage`) |
| Safety reserve | 5% of available cash held idle (`safety_reserve_buffer_pct`) |
| Entry window | 09:35 - 13:00 IST (`entry_start_time` / `entry_cutoff_time`) |
| Opening range | 09:15 - 09:30 IST |
| Late-day fee lock | 14:15 IST (`late_day_protection_time`) |
| Flatten / verify flat | 14:55 / 14:58 IST |
| Regime filter | 15m NIFTY 50, EMA-20 over EMA-50, 3-bar slope, ADX-14 >= 19.0 with a rising-ADX requirement (established trend >= 22.0), VWAP alignment |
| Volume surge gate | >= 1.70x the 20-bar 5m average |
| Max bid-ask spread | 4 basis points |
| Opening range width cap | 1.25% |
| Stop width bounds | 0.55% - 0.85% of price |
| Target | fixed 2.0R limit |
| Trailing stop | `trail_enabled: false` - continuous trailing is off; profit is protected by the two fee-lock steps below |
| Fee lock at +1.60R | locks +0.60R (covers charges plus a 0.15% offset) |
| Fee lock at 14:15 when >= +1.15R | locks +0.35R |
| Watchlist | 10 core + 7 extended radar symbols (`radar.core_watchlist`, `radar.extended_radar`) |

### Trading capital

The trading capital is the money actually in the account, read at runtime - not a number in a
file:

1. At startup and on **every strategy loop**, the engine calls the broker's equity margin
   endpoint and uses **net available cash** - Kite
   `margins(segment="equity")["available"]["live_balance"]`. Rs. 21,000 available trades as
   21,000; Rs. 15,000 as 15,000; Rs. 32,000 as 32,000, with no edit to `config.yaml`.
2. It deliberately uses **cash, not the margin Kite would lend**. Sizing off borrowed margin
   multiplies exposure several times over for the same stop distance.
3. Every read is logged with the amount, the source field and the timestamp, and again whenever
   the figure changes (`apex3.strategy.sizer.TradingCapital.describe()`).
4. If the read fails, or returns zero, the engine **refuses to size new positions** and says why
   (`CAPITAL_READ_FAILED` / `CAPITAL_UNAVAILABLE`). There is no hardcoded fallback on the live
   path: guessing a capital number is how an account gets over-deployed.
5. Precedence: `account.capital_source` defaults to `"broker"`. Setting it to `"config_override"`
   with a positive `account.capital_override_inr` pins the capital to that fixed amount instead;
   that override is opt-in and off by default.

## 2. Verified Broker & Regulatory Facts (As of 20 October 2026)

All parameters adhere to official documentation verified on **20 October 2026**:

| Subject | Current Official Rule | Source Link |
|---|---|---|
| **Static IP Mandate** | **Mandatory since 1 April 2026** for API order placement/modification. | [Zerodha Static IP Policy](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip) |
| **SEBI Algo Rules** | SEBI circular `SEBI/HO/MIRSD/MIRSD-PoD/P/CIR/2025/0000013`: Under 10 OPS retail scripts do not require separate exchange empanelment if authenticated via OAuth/2FA and static IP. | [SEBI Retail Algo Framework](https://www.sebi.gov.in/sebi_data/attachdocs/sep-2025/1759232056254.pdf) |
| **Modification Cap** | **Max 25 modifications per order** per session. APEX-3 enforces headroom (stops modifying after 22). | [Kite Connect Exceptions](https://kite.trade/docs/connect/v3/exceptions/) |
| **Order Rate Limits** | 10 Orders/sec per client account; 200 orders/minute. | [Kite Connect Limits](https://kite.trade/docs/connect/v3/exceptions/) |
| **Quote Rate Limits** | 1 Request/sec for REST quote endpoint. | [Kite Connect Limits](https://kite.trade/docs/connect/v3/exceptions/) |
| **Square-Off Timing** | Zerodha RMS auto square-off begins ~15:15–15:20 IST. APEX-3 begins flattening at **14:55 IST** and verifies flat by **14:58 IST**. | [Zerodha Market Sessions](https://support.zerodha.com/category/trading-and-markets/trading-faqs/market-sessions/articles/intraday-auto-square-off-timings) |

---

## 3. Quickstart & Installation (Windows-Friendly)

### Prerequisites
- Python 3.11+
- Windows PowerShell or Command Prompt

### Step 1: Virtual Environment Setup
```powershell
# Clone or navigate to the repository directory
cd "c:\Users\itsme\OneDrive\Desktop\Algo Trading"

# Create virtual environment
python -m venv .venv

# Activate virtual environment (Windows PowerShell)
.venv\Scripts\Activate.ps1

# Install dependencies
.venv\Scripts\pip install -r requirements.txt
```

### Step 2: Configuration & Secrets
Copy `.env.example` to `.env` (never commit `.env`):
```powershell
Copy-Item .env.example .env
```
Leave `LIVE_TRADING_ENABLED=false` for Paper Trading mode.
In live mode the engine sizes on whatever your Kite equity account actually holds (see "Trading capital"), and refuses to trade below ₹15,000. In paper mode it starts from `paper_starting_capital` (₹25,000).

It runs the audited 3-Tier Radar from `apex3/config.yaml`:
- **Tier 1 core (10):** TRENT, HINDUNILVR, ADANIENT, AXISBANK, HINDALCO, BHARTIARTL, BAJAJFINSV, HEROMOTOCO, CIPLA, HDFCLIFE
- **Tier 2 extended radar (7):** KOTAKBANK, ONGC, RELIANCE, TATASTEEL, ITC, HDFCBANK, M&M
- **Tier 3:** optional custom list, empty by default

### Step 3: Run Paper Trading Dashboard
```powershell
.venv\Scripts\python -m apex3.main
```
Open your browser at `http://127.0.0.1:5000` to monitor:
- Active Watchlist (select up to 3 NSE stocks)
- Broad-market regime (NIFTY 50 EMA-20 slope + ADX)
- Real-time reason codes for `WAIT` / `HALT`
- Broker-reported margin and risk budgets
- Protective stops and monotonic trailing progress

### Step 4: Run Simulation Cycle
```powershell
.venv\Scripts\python -m apex3.main --simulate
```

### Step 5: Run the Costed Walk-Forward Comparison
```powershell
.venv\Scripts\python analyze_trailing_sl.py
```
This writes `strategy_oos_report.json` with the 1.5R, 2R, and 50% partial-at-1R/2R-runner results. The committed copy of that report was produced with a ₹15,000 base and 0.25% risk per trade, which is **not** the current configuration: the engine now sizes on live broker cash at 2.00% risk (see "Trading capital"). Treat the stored report as a historical artifact and re-run this script before quoting a number from it.

### Step 6: Run Automated Test Suite
```powershell
.venv\Scripts\python -m pytest -v
```

### Step 7: Get the 5-Minute Data
```powershell
.venv\Scripts\python scripts\export_5m_data.py
```
Run this from the repository root with the same `.env` the engine uses. It takes the universe from
`config.yaml`, pulls Kite historical candles in 60-day windows with retries on rate limits, and is
read-only throughout: profile, instruments and historical only, never an order and never margin.
It writes:

- `data/5m/<SYMBOL>.csv` - one file per symbol, `Datetime,Open,High,Low,Close,Volume`, IST
  timestamps, the same layout `backtest_engine.py` and the audit harnesses read.
- `data/5m/_manifest.json` - row counts, first and last candle, per-symbol errors.

Options: `--years` (default 4), `--out`, `--env`, `--interval`, `--sleep`, `--symbols`. `/data/` is
gitignored, so exported candles never land in a commit.

The two failures you will hit:

1. `ERROR: ... not found` - you are not in the repository root. `cd` to it, or pass
   `--env /path/to/.env`.
2. `ERROR: Kite rejected the session` - the daily access token has expired. Log in once today
   through the dashboard or `scripts/login_zerodha.py`, then rerun. Kite tokens last one trading
   day.

### Step 8: Prove the Live Connections (Paper Mode)
```powershell
.venv\Scripts\python scripts\paper_boot_smoke.py
```
Run this on the machine that holds the real `.env`. It prints PASS or FAIL for one line each: the
Kite session, the margins read and the capital figure the live engine would size on, the Angel login
and TOTP, the 5-minute feed for the universe, universe and Angel token resolution, the clock-skew
check, the session windows for today, and the engine wiring in paper mode. It exits 0 only when
every line passed.

It cannot place an order. It refuses a live-mode config, the execution side is `PaperBroker`, the
Kite adapter is built with live orders disabled, and every order method on the broker is replaced by
a stub that raises; the last check calls `place_order` on purpose and requires it to raise. It never
invalidates your Kite access token and opens no websocket. A fresh Angel login can replace the token
a running engine holds, and the engine's own self-heal re-authenticates within a minute, so run it
before 09:15 if a position is open.

### Step 9: Rank the Universe Out of Sample
```powershell
.venv\Scripts\python scripts\rank_universe_oos.py
```
Run this after the data export. It splits the exported history at a date (`--train-frac`, default 60%
in-sample, or an explicit `--train-end YYYY-MM-DD`), runs the strategy on each radar symbol over the
later window only, and ranks them by net rupees per trade after brokerage, STT, exchange charges and
slippage. Each row carries its trade count and a sample label: under 10 trades is "very thin", under
30 "thin". The `halves` column compares the two halves of the window, because a sign flip is what
noise looks like. A portfolio line puts the whole universe over the same window against FD, and
`--out rank_oos.json` writes the ranking out for the record.

---

## 4. Strategy Rules & Deterministic Pipeline

### Time Windows (IST = Asia/Kolkata)
- **09:15 – 09:30**: Observe only. Constructs the 15-minute Opening Range High and Low. **Zero entries permitted**.
- **09:35 – 13:00**: Active Entry Window (`entry_start_time` / `entry_cutoff_time`). Evaluates only completed 5-minute candles; the first possible entry is the bar that closes at 09:35.
- **13:00 – 14:55**: Manage Only. Pending entry orders are cancelled. Existing risk is managed.
- **14:15**: Late-day fee-lock step - a trade at or above +1.15R locks +0.35R (`late_day_protection_time`).
- **14:55 – 14:58**: Controlled Flattening Sequence. Closes all strategy MIS positions.
- **14:58 – 15:00**: Verification. Confirms flat book. Reports emergency alert if any position remains open.

### Broad-Market Regime (NIFTY 50)
- Evaluated on the **15-minute** NIFTY 50 series (`regime_timeframe_minutes: 15`), with EMA-20 over EMA-50 and a 3-bar EMA-20 slope.
- **Long Regime**: NIFTY 50 close > EMA-20, EMA-20 slope > 0, ADX-14 rising, and ADX inside the two-zone band: `>= 19.0` while below 22.0 only if ADX is rising, or `>= 22.0` for an established trend (`min_adx` / `strong_adx_threshold`).
- **Short Regime**: the mirror - close < EMA-20, slope < 0, ADX-14 rising, same two-zone band.
- **Neutral/Mixed**: ADX < 19.0, flat slope, or conflicting price. **System returns WAIT**.
- VWAP alignment on the stock is required (`require_vwap_alignment: true`), as is a rising ADX (`require_rising_adx: true`).
- *Note: NIFTY 50 uses OHLC trend and ADX only. No fake cash-index VWAP is computed.*

### Stock Signal (Exact Mirror Conditions for Long / Short)
A candidate stock must satisfy every gate simultaneously on a completed 5-minute bar.
`apex3/strategy/signal.py` evaluates 15 named checks (`ENTRY_WINDOW`, `PRODUCT_ELIGIBILITY`,
`OPENING_RANGE`, `OR_BREAKOUT`, `OR_WIDTH`, `CANDLE_DATA`, `VWAP_ALIGNMENT`, `RELATIVE_STRENGTH`,
`VOLUME_CONFIRMATION`, `SPREAD`, `CIRCUIT_DISTANCE`, `QUOTE_FRESHNESS`, `MIN_VOLATILITY`,
`ADR_EXHAUSTION`, `REGIME_ALIGNMENT`), plus the market regime gate:

1. Completed close beyond the Opening Range, clearing it by at least 0.15 x ATR(14) (`min_breakout_cushion_atr`).
2. Session VWAP alignment (Close > VWAP for Long; Close < VWAP for Short).
3. Benchmark relative strength / weakness over 20 bars (> 0% for Long; < 0% for Short).
4. Relative volume ≥ **1.70×** the prior 20-bar 5m average (`min_volume_surge_ratio`).
5. Bid-ask spread ≤ **4 basis points** (`max_spread_bps`).
6. Safe circuit distance (≥ 2.0% away from the upper/lower circuit).
7. Quote data fresh (≤ 2.0 seconds stale threshold).
8. Market regime aligned (BULLISH for Long, BEARISH for Short).
9. Opening range width ≤ **1.25%** (`max_or_width_pct`).
10. Stop width inside **0.55% - 0.85%** of price (`min_stop_distance_pct` / `max_stop_distance_pct`).
11. Volatility floor: ATR(14)/price ≥ 0.22%, with a baseline ADR ≥ 2.5%.
12. ADR consumption ≤ 60% of the baseline ADR already used (`max_adr_consumed_pct`).
13. Close Location Value ≥ 0.65 (`min_clv_ratio`) - the close sits in the top/bottom 35% of the bar.

### Position Sizing & Equal Allocation
- Trading Capital ($C$): the broker's **net available cash**, re-read every loop (see "Trading capital").
- Usable Margin ($M$): $C \times (1 - 0.05)$ - the 5% safety reserve stays idle.
- Leverage ($L$): the minimum of the 4.0× ceiling and the broker's order-margin estimate. If the broker offers < 3.5×, the symbol is skipped.
- Slots ($N$): 1 concurrent position below ₹25,000 of capital, 2 at or above it, hard-capped at 2.
- Equal Notional Budget: $B = (M \times L) / N$.
- Share Quantity: $\min(Q_{\text{notional}}, Q_{\text{risk}}, Q_{\text{margin}})$.
- Rupee Risk Budget: **2.00%** of $C$ per trade, inclusive of statutory charges. Combined open risk is capped at **4.00%**, which is also the hard daily loss stop.

### Protective Stop & Profit Lock
1. **Initial Stop**: set beyond the 5-bar swing extreme plus a 1.5 x ATR(14) pad, rounded to tick, bounded to 0.55% - 0.85% of price.
2. **Immediate Protection**: placed immediately upon fill for the exact filled quantity (SL order with a 0.25% limit buffer).
3. **Target**: fixed 2.0R limit order (`target_r_multiple: 2.0`).
4. **Fee lock at +1.60R**: the stop steps to a level that preserves +0.60R net of charges (`fee_lock_enabled`, `fee_lock_trigger_r`, `fee_lock_profit_r`, `fee_lock_offset_pct: 0.15%`).
5. **Late-day fee lock at 14:15**: if the trade is at or above +1.15R, the stop steps to lock +0.35R.
6. **Continuous ATR trailing**: implemented in `apex3/strategy/trail.py` but **switched off** (`trail_enabled: false`) because it choked runners. When enabled, it moves monotonically using the highest valid of:
   - Existing stop level (enforcing monotonicity: **Long stop never moves down, Short stop never moves up**)
   - Cost-adjusted profit floor
   - ATR trail from High-Water Mark / Low-Water Mark (normal 2.5×, or tightened 1.5× during exhaustion/late session)
   - Confirmed 1-minute structural swing point
7. **Modification Budget**: tracks Kite's 25-modification cap per order and stops modifying with 3 in reserve (`modification_headroom: 3`).

---

## 5. Live-Mode Safety Gate Requirements

To enable live trading, the user must explicitly satisfy all 6 gates:
1. Change `mode: "live"` in `config.yaml`.
2. Set `LIVE_TRADING_ENABLED=true` in `.env`.
3. Configure and verify your static IPv4 address with Zerodha developer portal (`STATIC_IP_CONFIGURED=true`).
4. Complete regulatory self-declaration for SEBI/NSE algo compliance (`SEBI_COMPLIANCE_ACKNOWLEDGED=true`).
5. Populate valid `KITE_API_KEY` and daily `KITE_ACCESS_TOKEN`.
6. Confirm live session authorization on startup; audit confirms 0 foreign/manual positions.

---

## 6. Audit & SQLite Trade Journal

All decisions, gate evaluations, orders, trade fills, stop updates, and daily summaries are stored in a local SQLite database (`apex3_journal.db`):
- `events`: Every pipeline evaluation, gate pass/fail, and state transition with IST timestamps.
- `orders`: Order state machine tracking (status, filled qty, avg price, mod count).
- `fills`: Confirmed exchange fills with trade IDs.
- `stop_changes`: Monotonic trail history with R-multiples and reason text.
- `warnings`: Actionable reason codes (e.g. `STALE_BENCHMARK_DATA`, `UNKNOWN_MANUAL_POSITIONS`).

---

## 7. Performance Validation Methodology

Before considering live deployment, the user must conduct historical and forward validation:
1. **Walk-Forward Analysis**: Split historical 1-minute and 5-minute NSE equity data into in-sample train (60%) and out-of-sample test (40%) splits.
2. **Friction Inclusion**: Apply estimated Zerodha NSE equity intraday charges (0.03% or ₹20 per executed order, whichever is lower; STT 0.025% on sells; NSE transaction charges 0.00307%; SEBI fee; GST 18%; stamp duty 0.003% on buys) plus the configured 0.10% sizing allowance.
3. **Survivorship & Look-Ahead Controls**: Use point-in-time constituent lists; never evaluate uncompleted candles.
4. **Paper Trading Period**: Execute a minimum 30-day paper trading validation run to verify feed stability, order reconciliation, and stop adherence.
