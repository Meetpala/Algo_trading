# The 14:55 flatten: why it moved to 14:25

**Status:** proposed change, one variable, measured on a replay. Not a claim of profit.

## What changed

`apex3/config.yaml` only:

| key | was | now |
| --- | --- | --- |
| `session_schedule.square_off_time` | 14:55 | 14:25 |
| `session_schedule.flat_verification_time` | 14:58 | 14:28 |
| `schedule.flatten_start` | 14:55 | 14:25 |
| `schedule.flat_target` | 14:58 | 14:28 |

Nothing else moves. The entry cutoff stays 13:00, the late-day lock stays 14:15, the 2R target,
the stop rules and the fee lock are untouched. Flat is still verified 47 minutes before Zerodha's
15:15 RMS square-off, against 17 minutes before.

## How it was measured

Two replays, both using the production gate chain unchanged (`apex3.strategy.regime`,
`apex3.strategy.signal.evaluate_signal`, the stop-width bounds from Gate 9, `calculate_initial_stop`),
Zerodha charges from actual turnover, 0.05% slippage per side, Rs 25,000, two slots, 2% risk.
Sessions are scored in six contiguous folds of ten.

**Replay A — the radar as configured (17 symbols), 60 sessions 2026-09-23 to 2026-12-21, 14 trades.**

| flatten | net | per trade | folds won | worst fold delta |
| --- | --- | --- | --- | --- |
| 14:55 (old) | +Rs 1,326 | Rs 94.68 | — | — |
| **14:25** | **+Rs 1,731** | **Rs 123.65** | **3/6** | **-Rs 30** |
| 14:30 | +Rs 2,066 | Rs 147.59 | 4/6 | Rs 0 |

**Replay B — 66 NSE symbols through the same gates, same window, 42 trades.**

| flatten | net | per trade | folds won | worst fold delta |
| --- | --- | --- | --- | --- |
| 14:00 | +Rs 561 | Rs 13.30 | 4/6 | -Rs 725 |
| 14:10 | +Rs 949 | Rs 22.60 | 3/6 | -Rs 546 |
| 14:20 | +Rs 577 | Rs 13.70 | 2/6 | -Rs 179 |
| **14:25** | **+Rs 1,018** | **Rs 24.24** | **4/6** | **-Rs 226** |
| 14:30 | +Rs 1,608 | Rs 38.30 | 5/6 | -Rs 26 |
| 14:35 | +Rs 944 | Rs 22.50 | 4/6 | -Rs 135 |
| 14:40 | +Rs 1,040 | Rs 24.80 | 3/6 | -Rs 91 |
| 14:45 | +Rs 621 | Rs 14.80 | 1/6 | -Rs 159 |
| 14:55 (old) | +Rs 897 | Rs 21.36 | — | — |

Every time from 14:00 to 14:40 beats 14:55 on total net, so the sign of the effect is the same
across the whole band. The size is not: 14:25 captures about a sixth of what 14:30 captures in
replay B (+Rs 121 against +Rs 711) and about half in replay A (+Rs 405 against +Rs 740).

**The exact minute is not knowable from this sample.** 14:25 and 14:30 differ by Rs 590 on 42
trades, which is well inside the per-trade dispersion `docs/evidence-floor.md` describes, and 14:30
is the maximum of a nine-point sweep that was run to find it. 14:25 is used because it sits inside
the band that beats 14:55 at every point and off the peak, not because the data can distinguish the
two minutes.

## What drives it

In replay B, 33 of 42 trades change and 20 improve against 13 that worsen. Four trades carry most of
the gain: HINDALCO 2026-10-16, DABUR 2026-10-05 (a stop the earlier flat avoids), ITC 2026-11-11 and
HINDALCO 2026-12-18. One trade loses because it would have reached its 2R target after the earlier
flat (NTPC 2026-10-08).

## What this does not establish

42 trades is not enough to show anything. At the per-trade standard deviation measured in
`docs/evidence-floor.md`, a +Rs 100 per-trade change needs about 264 trades per arm. This change
moves net per trade by Rs 2.88 in replay B and Rs 28.97 in replay A. The honest reading is
"consistent with an afternoon fade, not proven", and the mechanism is weakly supported at best:
14:45 sits inside the same closing window and is the worst point in the sweep.

## What would settle it

Six to twelve months of the broker's own 5-minute bars, scored with the same fold protocol, and a
sweep at five-minute resolution around the chosen time to see whether the band is flat or peaked.
Until then this change is a config default backed by 42 trades, not a result.
