# Wide-universe replay: what it is, what it fixed, what it measured

`scripts/replay_5m_universe.py` is a second costed replay of the production gate chain. It exists
because the fold harness (`scripts/replay_5m_folds.py`) measures a chain the engine does not run.

## What it does the same

Same production functions: `evaluate_market_regime`, `evaluate_signal`, `calculate_initial_stop`,
`calculate_order_charges`. Same fills (signal on a completed bar, fill at the next bar's open), same
0.05% slippage per side, same charges, same fee lock, late-day lock, flatten time from config, daily
loss halt, and the same two-slot sizing.

## What it does differently, and why

1. **Universe.** Any number of symbols in the data dir, not the 17-name radar. The evidence floor
   (`docs/evidence-floor.md`) says the binding limit is trade count, and breadth is the cheapest way
   to raise it.
2. **Stock history passed to the signal.** Live calls `evaluate_signal` with 25 days of 5-minute bars
   (`engine.py`: `hist_from_5m = now - timedelta(days=25)`). The fold harness passed only today's
   bars. Two gates read that history:
   - `compute_relative_strength` returns 0.0 when it has fewer than 20 bars, and a long needs
     `rel_perf > 0` while a short needs `rel_perf < 0`. With today-only bars the fold harness could
     not take any entry of either side before the 20th bar of the session (~10:55 IST). Measured:
     earliest entry 11:00 with today-only bars, 09:40 with 25 days.
   - The 14-day ADR falls back to the 2.5% config floor when there are no prior dates, which makes
     the ADR gate "today's range under 1.5%" for every symbol. Live computes each symbol's own ADR.
   `--stock-history today` reproduces the old behaviour for comparison.
3. **ATR warmup.** `compute_atr` is Wilder, so the warmup length changes the value. The engine
   computes ATR over the same 25-day history; `--atr-source live` matches it, `--atr-source ref60`
   reproduces the fold harness's 60-bar slice.
4. **Sessions.** Sessions come from the benchmark, not the intersection of every symbol's sessions,
   so one suspended symbol no longer deletes a session for the whole universe.
5. **Clock.** A session that is still running cannot be scored: `evaluate_signal` compares the quote
   timestamp against the wall clock when the dates match, so every bar of today's session fails
   `STALE_QUOTE`. The harness scores completed sessions only.

## Equivalence proof

With `--stock-history today --atr-source ref60`, on the same 17-name / 39-session data, this harness
reproduces `scripts/replay_5m_folds.py` exactly: same 6 trades, same entries, exits and nets to the
paisa. The replay logic is therefore not in question; only the input-fidelity switches differ.

## Data

Yahoo refuses 5-minute data older than 60 days ("The requested range must be within the last 60
days"), so it cannot support a 12-month 5m sample. The public Upstox v3 historical endpoint needs no
login and serves NSE 5m bars back past January 2025:

    https://api.upstox.com/v3/historical-candle/{instrument_key}/minutes/5/{to_date}/{from_date}

It is limited to one month per request and rate-limits bursts hard (Cloudflare 1015), so the fetch is
one request per second with backoff and is resumable. Daily bars come from the same endpoint with
`days/1` in one request per symbol.

## What it measured (Upstox 5m, Rs 25,000, 2025-12-01..2026-12-19)

Full Nifty 200, train 2025-12-01..2026-06-30, holdout 2026-07-01..2026-12-19:

| window | trades | net | per trade | win rate | return | max DD |
|---|---|---|---|---|---|---|
| train | 74 | -Rs 10,198 | -Rs 138 | 36.5% | -40.79% | Rs 10,227 |
| holdout | 99 | -Rs 10,302 | -Rs 104 | 39.4% | -41.21% | Rs 10,302 |

Compounded through both windows: -65.2%. Same 382 days: NIFTY -1.71%, FD at 7% +7.34%.

Universe-size curve, 12 months compounded: 15 names -47%, 31 names -59%, 63 names -50%,
121 names -62%, 200 names -65%. Adding names makes it worse; the curated radar was not hiding an
edge, it was hiding losses.

Trade count does not scale with the universe (74 train / 99 holdout on 200 names), because two
slots, one new entry per bar and hold-to-flatten cap the entries per day. The slot count, not the
universe, is the binding constraint on sample size.

Raw pre-cost edge (net + charges + slippage): -Rs 40.7 a trade in train, +Rs 49.5 in holdout, about
zero over the year. Friction is Rs 107-123 a trade on a mean notional near Rs 60,000, i.e. 0.18-0.20%
round trip.

Stability across universe size, train window: 31 names -38.5% (-Rs 168.7/trade), 58 names -40.4%
(-Rs 157.8), 63 names -40.1% (-Rs 147).

## Caveats

- Vendor-sensitive: the same 10 radar names over the same 39 sessions give 4 trades / -Rs 143 on
  Upstox and 6 trades / -Rs 1,330 on Yahoo. Both negative, different trade sets.
- The replay still assumes a fresh quote and a fixed 5-paise spread, so names under about Rs 250 are
  rejected by `max_spread_bps = 4` on an artifact rather than on real depth.
- Three live gates remain unmodelled: missing-bar shortfall, clock skew, quote freshness.
