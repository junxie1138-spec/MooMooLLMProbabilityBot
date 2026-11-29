# Shadow measurement v1

Read-only post-decision replay of stored probability decisions. It answers two
questions without touching the trading path: what would a candidate have earned
at a price actually available **after** the decision, and why did the bot not
act? Every return here is hypothetical; the store has no fills for this window.

- Code: `src/moomoo_bot/probability/shadow.py` (`SHADOW_VERSION = "shadow-v1"`)
- CLI: `scripts/shadow_report.py`
- Tests: `tests/test_shadow.py`
- Output: `data/shadow/shadow-v1-<start>_<end>.{json,md}` (gitignored derived data)
- Store access: `sqlite3 ...?mode=ro` + `PRAGMA query_only=ON`; no writes, no
  orders, no config changes, no historical evidence rewritten.

## Rerun

```bash
uv run pytest tests/test_shadow.py -q
uv run python scripts/shadow_report.py --store data/evidence.sqlite3 \
    --start 2026-11-19 --end 2026-11-24
# optional: pin the worked example and the timeout sample floor
uv run python scripts/shadow_report.py --start 2026-11-19 --end 2026-11-24 \
    --example JNJ --min-timeout-samples 10
```

## Timestamp reconstruction

| Point | Stored evidence | Precision |
| --- | --- | --- |
| Ranking bar end | `policy.leaderboard_row.bar_end` | exact |
| Bar-close sweep start | `policy.recorded_at` | exact instant the sweep began |
| Forecast dispatch start | not recorded | unavailable |
| Forecast completion / decision ready | `forecast.as_of` (set after the LLM returns) | exact persist time, **lower bound** for when policy evaluation finished |
| Legacy label time | `forecast_label.recorded_at` | when the old labeler ran, not the decision |

`decision_ready_at = max(forecast.as_of, policy.recorded_at)`. The superseding
policy record is appended with the sweep's `now`, so its `recorded_at`
(19:45:37Z in the worked example) precedes the forecast's completion
(19:52:37Z). That inversion is recorded in every decision's timeline notes
(`policy_record_recorded_at_precedes_forecast_completion`) and the sweep time
is never presented as the decision time. No record captures the dispatch start
or the exact order-send instant; `forecast_dispatch_start_not_recorded` says so.

## Entry

1. **Preferred:** the first `quote` record with `effective_at > decision_ready_at`,
   price > 0, inside the same ET session and regular hours, within
   `max_quote_delay_seconds` (120 s). Stored quotes are last-price snapshots
   (`quote_type = "unknown"`, ~15 s cadence) — a proxy, never a fill.
2. **Fallback:** the first full bar whose `start > decision_ready_at`, entered
   at that bar's **open** (`bar_open_after_decision`). Delay can be up to one
   bar (15 min); it is a proxy and is labeled as one.
3. No usable observation → `no_entry_observation`; there is no entry from a
   pre-decision close.

A quote lands inside a partially elapsed bar. That bar's high/low mix
pre-entry and post-entry price action, so the outcome path starts at the next
full bar boundary. The containing bar is still inspected for informational
pre-entry barrier touches (`pre_entry_barrier`) and is always marked
`excluded_from_outcome: true`. This is why a quote-entry holding period is
60–75 minutes, not an exact 60.

## Labels

- Fixed bracket taken from the decision payload: `sl_bp`, `tp_bp`,
  `horizon_bars`, `adjustment_epoch`, `cost_snapshot`.
- The path is the first `horizon_bars` completed bars starting at the modeled
  entry; every bar must be contiguous, same ET session, and share the forecast
  adjustment epoch. The horizon must fit before the scheduled close.
- Rejections carry explicit reasons: `insufficient_pre_close_time`,
  `no_post_decision_bars`, `path_gap_at_entry`, `insufficient_path_bars`,
  `non_contiguous_path`, `cross_epoch`, `session_closed`, `decision_after_close`,
  `decision_timestamp_missing`, `no_entry_observation`.
- **Tie:** a same-bar target and stop touch is stop-first and marked
  `ambiguous: true`.
- **Gap:** a bar opening through a level fills at the bar open and is marked
  `gap_through: true`.
- **Timeout:** exits at the **close of the last horizon bar** and earns the
  actual price move from entry to that close (positive or negative), not zero
  gross return.
- **Costs:** configured all-in costs are charged once per outcome:
  target = entry 5.5 + target exit 2.0 = 7.5 bp; stop = entry 5.5 + stop exit
  10.0 = 15.5 bp; timeout = entry 5.5 + time exit 4.0 = 9.5 bp. The quote or bar
  open is treated as the executable entry price, so no extra spread is added.
  `realized_r = (gross_bp - cost_bp) / sl_bp`.
- Barrier exits are stamped at the end of the bar that contains the touch; the
  exact touch instant inside that bar is unknowable from stored bars.

## Shadow EV

Shadow EV uses the same three payoffs as the realized label:

- target: `tp_bp - target_cost`
- stop: `-(sl_bp + stop_cost)`
- timeout: `mean_timeout_gross_bp - time_cost` (the old policy used
  `-time_cost`, i.e. zero gross)

EV uses the nominal bracket payoffs: a target/stop gap-through fill can land
better or worse than those levels, and that is shown in the label
(`gap_through`) but not assumed in EV.

`mean_timeout_gross_bp` is the conditional mean gross return of historical
`neither` windows over the same ticker and horizon, restricted to windows whose
last bar **ended strictly before** the decision was ready. Windows are selected
once on the full stored history; `select_windows` is prefix-deterministic, so
this equals recomputing on pre-decision bars only. At least
`min_timeout_samples` (10) own-ticker samples are required; otherwise the
estimator pools `neither` windows across tickers (`pooled_pre_decision`) and
labels the sample count; below the floor it abstains
(`insufficient_pre_decision_timeout_sample`). The case's own eventual return
is never used. Probabilities come from the stored forecast payload; the blend
weight `w_model` comes from the stored calibration weights, falling back to
`probability.calibration.prior_w` (0.5).

The old stored EV, action, gates, and legacy label remain in the report for
side-by-side comparison. The policy path itself is unchanged.

## Deduplication and coverage

A decision is one lineage: the initial `forecast` record plus the superseding
`forecast` record written by `probability_policy`. Records are counted once;
initial forecasts without a policy record are reported as pending, and policy
records without a parent as orphans. Daily rows show selected tickers, skipped
candidates (with reasons), refusals, final decisions, scored/unscorable counts,
and quote vs bar-open entries. Gate failures are reported per gate, by overlap
count, and as top pairs, because one decision routinely fails several gates.

Coverage lost to stricter post-decision timing is explicit:
`old_scored_but_shadow_unscorable` (label existed before, not now) and
`shadow_scored_but_old_unscorable_or_missing`.

## First run (2026-11-25) — Nov 19–24, 2026

293 decisions from 293 initial + 293 policy records in range; 273 scored,
20 unscorable (15 `insufficient_pre_close_time`, 5 `decision_after_close`;
2 were scored by the legacy labeler). 18 legacy labels were already
`cross_close`. All 273 scored decisions used a post-decision quote; none needed
the bar-open fallback. All actions were `no-action`; `min_edge` failed on all
293 decisions, `model_contribution` on 264, `direction_margin` on 196.
Matched on 273 labels, mean realized R moved from −0.284 (legacy, pre-decision
close) to −0.328 (shadow); on the 217 with both EVs, mean calibrated EV moved
from −0.117 R to −0.108 R. 27 outcomes changed. `trade` records in the store: 0,
so every figure is hypothetical. The worked decision is JNJ 2026-11-24 (rank bar
19:45:00Z → ready 19:52:37.7Z → quote entry 275.449 at 19:52:43.6Z → path
20:00–21:00Z → timeout exit 276.48 = +0.279 R shadow vs +0.192 R legacy).

## Known limitations

- No dispatch-start timestamp; readiness is a lower bound.
- Policy record timestamps reflect the sweep, not the decision.
- Stored quotes are last-price snapshots, not executable bid/ask.
- Quote entries skip the containing bar, extending the holding window to
  60–75 minutes.
- Bar-open fallback entries can be up to 15 minutes later than readiness.
- Pooled timeout samples overlap in calendar time across tickers; sample counts
  overstate independence.
- No fills exist in the window; nothing here is an execution or P&L record.
