# PRD: Phase 2 — Selection Coverage and Scope Integrity

**Status:** Draft for review. Not approved for enablement.
**Owner:** Trading bot operator
**Date:** 2026-11-22
**Depends on:** Phase 1 instrumentation (`docs/handoff-phase1-instrumentation.md`)
**Related:** `docs/PRD_Probability_Order_Placement_v2.md`, `docs/runbook.md`

---

## 1. Summary

Phase 1 measures the forecast loop. Phase 2 changes **which names get forecast**, without changing how a trade is approved or sized.

Two flags, both default off:

1. **Exclusion** — do not spend forecast slots on names the bot cannot enter (already held or already in a live bracket).
2. **Coverage rotation** — guarantee that candidates which lost the global five-slot allocation eventually get a forecast.

A third mechanism, the **dispatch-policy marker**, makes the resulting population change visible in the calibration scope so a weight learned on one population is never applied to another.

Phase 2 is not a profitability fix. The current book is negative-EV (−0.036 to −0.205R against a +0.15R threshold); rotating names cannot close that gap. Phase 2 exists to test whether coverage and fresh evidence improve the forecast population, and it must run in shadow mode until the new population demonstrates positive EV.

## 2. Problem

Measured on the live paper book:

- 139 forecast lineages, 0 buys.
- 10 of 41 tickers have ever been forecast.
- 243 skips: 163 no evidence, 73 outside the window, 7 no ATR.
- `min_edge` fails 139/139; `model_contribution` fails 133/139.
- All 21 calibration fits are pinned at `w_model = prior_w = 0.5`; the best fit has 24 windows against a 60-window minimum.

The loop is real:

- The same top-ranked names keep winning the five global slots.
- Rank 6+ is never a candidate: `valid` requires `rank <= top_n`, and `top_n` is 5.
- Refusals consume slots, so a refused name can occupy the bar while an unforecast name waits.
- The forecaster's evidence query is store-wide and dominated by the same names; without fresh evidence, the same consensus is re-fed.

The loop is not the reason there are no trades. The model's expected value is below the entry threshold. Phase 2 must therefore be judged on **coverage and measured shadow EV**, not on producing trades.

## 3. Goals

- Increase distinct tickers forecast per session, without exceeding the per-bar or per-hour budget.
- Ensure deferred candidates receive a forecast within a bounded number of bars.
- Prevent forecast slots from being spent on names that cannot be entered.
- Expose the selection population in the calibration scope so no cross-population weight is applied.
- Measure the new population in shadow before any live entry is authorized.

## 4. Non-goals

- No change to `min_edge_r`, `model_contribution`, direction gates, cost floor, drift action, or any entry gate.
- No change to sizing, risk caps, correlation caps, or `max_entries_per_bar` / `max_entries_per_session`.
- No overlay allocation. Rotation is legacy-allocation only.
- No correlation-linkage or cap redesign.
- No geometry, horizon, or stop changes.
- No drift-pause redesign beyond the cold-start requirement in P2-4.
- No rank-based authorization or sizing. Rank still only bounds `valid`.
- No `source: all` widening. That changes the eligible screen and is a separate scope change.

## 5. Users and stories

**Operator**
- As the operator, I want to see which names were skipped and why, so I can tell a coverage problem from an evidence problem.
- As the operator, I want a one-line summary each bar: fresh vs rotation slots, excluded names, deferred ages, and whether entries are blocked.

**Reviewer**
- As a reviewer, I want the selection policy version attached to every forecast and calibration fit, so I can compare populations without mixing them.
- As a reviewer, I want the bot to refuse a hot flag flip, so the scope cannot silently revert.

**Risk owner**
- As the risk owner, I want rotation to be unable to increase per-bar entries or bypass any gate.
- As the risk owner, I want a hard shadow period before the first live entry from the new population.

## 6. Requirements

### 6.1 Flag and rollout model

| ID | Requirement | Priority |
|---|---|---|
| P2-0.1 | Two runtime flags, both default `false`: `runtime_flags.exclude_unenterable`, `runtime_flags.rotation_enabled`. | P0 |
| P2-0.2 | The two keys are excluded from `config.hash` by stripping only those keys and pruning the empty `runtime_flags` parent, so a flags-off deployment keeps today's config hash and prompt bytes. | P0 |
| P2-0.3 | Flags are validated as booleans at the config boundary and read with `is True`; a non-boolean value fails closed. | P0 |
| P2-0.4 | Flag changes are restart-only. A hot change is refused with a diagnostic and an mtime burn so the config manager does not re-log every call. | P0 |
| P2-0.5 | Phase 2 has a shadow mode: selection flags may be on while live entries are hard-disabled. Shadow mode exists to measure the new population before authorization. | P0 |

Flags-off invariant: with no dispatch marker ever written, `config.hash`, `screen_hash`, selection order, sizing, caps, calibration weight, and every gate are identical to the Phase 1 baseline.

### 6.2 Exclusion: do not forecast unenterable names

| ID | Requirement | Priority |
|---|---|---|
| P2-1.1 | `unenterable` is the union of portfolio positions with `quantity > 0` (from the portfolio snapshot) and tickers whose live trade state is in `LIVE_TRADE_STATES` (resolved through the authoritative bracket state, not the stale payload state). | P0 |
| P2-1.2 | Apply the filter to `valid` only, and to the `deferred` comprehension. Do not filter `rows` or `scored`; coverage and `entries_allowed` are computed before the filter. | P0 |
| P2-1.3 | Build `unenterable` only when the flag is true. Flags-off pays no extra store reads. | P0 |
| P2-1.4 | If the filter empties an otherwise non-empty selected set, do not fall back to the unfiltered set. Record a diagnostic and proceed with the remaining set (possibly empty). The bot may have a no-trade bar; it must not forecast names it cannot enter. | P0 |
| P2-1.5 | Never add unenterable names to `held_tickers` and never alter the held-first priority. Pass the set as a separate optional keyword argument so existing positional callers remain valid. | P0 |
| P2-1.6 | Document that `include_held` is superseded for held positions when the flag is on, and that excluded held names also leave `deferred_rows`, so their forecast and label stream stops. | P1 |
| P2-1.7 | Emit a per-bar report line: excluded tickers, retained held names, and whether the filter emptied the set. | P1 |

Behavior notes:

- A name that is held but has no live bracket may still be enterable; resolve trade state through `_current_state()`.
- A bracket in `error`/`unknown` is not automatically unenterable; it is parked. The parked report from Phase 1 covers that case. Only live trade states are excluded.
- Exclusion does not close or flatten anything. It only removes the name from the candidate forecast stream.

### 6.3 Coverage rotation

| ID | Requirement | Priority |
|---|---|---|
| P2-2.1 | Rotation pool = `candidates + deferred_rows`, legacy allocation only. Overlay + rotation is out of scope; if both are requested, disable rotation with a diagnostic. | P0 |
| P2-2.2 | Never change `valid`'s `rank <= top_n` rule and never promote rank 6+. The pool is basket-top-5 names that lost the global per-bar slot, not rank 6–15. | P0 |
| P2-2.3 | Reserve a fresh floor of `ceil(limit / 2)` slots. Unfilled fresh slots flow to rotation so the bar still targets `limit`. A skipped fresh name's slot refills from the next fresh name first. Rotation fills the remainder. If `rotation_slots == 0`, do not rotate and do not divide. | P0 |
| P2-2.4 | Order rotation by `last_dispatched_at`, falling back to the existing queue order when absent. Deadline is measured from `first_deferred_at`; if absent, default to now. | P0 |
| P2-2.5 | "No slot this bar" is a non-advancing deferral: write a `deferred:no_slot` attempt row, preserve `first_deferred_at`, and do not consume the skip cap. Only actual skip decisions write `skipped:*`. | P0 |
| P2-2.6 | Deadline = `max(horizon_bars, ceil(len(rotation_names) / rotation_slots))` bars from `first_deferred_at`, converted with `bar_minutes`. At the deadline, drop the name from the rotation pool only and write `skipped:deadline`. Never drop from fresh order. Never force a request. Re-entry on a later bar resets `first_deferred_at`. | P0 |
| P2-2.7 | Dedupe against all evaluated names this bar, including fresh skips. Enforce a skip cap of `2 × limit` with its own per-bar counter; skips do not increment `attempted`. | P0 |
| P2-2.8 | Evidence-first ordering is gated behind `rotation_enabled`. Flags-off output and order are unchanged. | P1 |
| P2-2.9 | Budget break: under rotation, `RequestBudgetExhausted` writes exactly one `refused:budget` row, breaks the dispatch loop, and advances `last_attempt_at` for the refused candidate only. Do not "sort refusals to the back"; resolve the refusal at the head and move the next bar's order forward. | P0 |
| P2-2.10 | Use a per-bar dispatch-signal attribute (reset next to `_bar_entries`) rather than changing `_run_candidate`'s signature or its bool return. | P0 |
| P2-2.11 | Rotation state is per-bar instance state and resets every bar. It does not leak across bars. | P0 |
| P2-2.12 | With rotation on, the first dispatched forecast that clears the gates takes the bar's single entry. Evidence-first ordering can change that winner. Document this operator-visible behavior. | P0 |
| P2-2.13 | Rotation cannot increase per-bar exposure: `max_entries_per_bar` stays 1, and `entry_caps_report` remains the only per-bar gate. | P0 |

Expected-value gate: a rotation name can only win the bar when the fresh floor produced no gate-clearing forecast. With the measured EV at −0.036 to −0.205R against +0.15R, that marginal trade is expected-negative today. Rotation must not be enabled live until shadow EV clears the threshold (Section 10).

### 6.4 Dispatch-policy marker and scope integrity

| ID | Requirement | Priority |
|---|---|---|
| P2-3.1 | New append-only record `dispatch_policy_state`, subject = policy version, payload = policy version, active flags, rotation constants, and the config hash that activated it. | P0 |
| P2-3.2 | Policy version is a deterministic function of the effective flag set and the rotation constants (reserved ratio, deadline formula, skip cap, ordering key). Code-level constant changes must change the version. | P0 |
| P2-3.3 | Write the marker at startup, before the first `_screen_hash()`. Live and replay must converge. | P0 |
| P2-3.4 | Compute transitions against the **last stored marker**, not the process's current flags. Append a bumped marker on every transition, including on→off, so a disabled population never reuses a pre-flag or flag-era scope. | P0 |
| P2-3.5 | Startup marker write is idempotent: two consecutive startups with unchanged flags produce the same `screen_hash`. A random or per-startup version would create a new `FitScope` every restart and pin calibration to the prior forever. | P0 |
| P2-3.6 | `allocation_fingerprint` returns, in order: the overlay payload if `allocation_mode == "overlay"`; otherwise the policy-version payload if the resolved policy differs from the baseline; otherwise `None`. Flags off with no marker ever written returns `None`. | P0 |
| P2-3.7 | Rewrite both inference sites (`candidates.py` and `runner.py`) to branch on `allocation_mode(cfg) == "overlay"`, not on fingerprint non-`None`. Unknown mode fails closed to legacy with a one-time warning. | P0 |
| P2-3.8 | Pass the marker into `allocation_fingerprint` from the runner. Do not write the marker with `subject="portfolio"`. | P0 |
| P2-3.9 | The marker is audit-only and unread by gates. Its only effect is the fingerprint and scope. | P0 |
| P2-3.10 | Replay seeds the newest `dispatch_policy_state` record from the source store into the in-memory replay store before the first screen hash. Without this, a replay after an on→off bump computes the baseline version and diverges from live. | P0 |
| P2-3.11 | A pre-enable guard refuses to enable a flag when the guard predicate fails. The guard is log-only and runs at startup or in the config manager, never inside `on_bar_close`. A raise inside the bar would replace the payload and could stop the process and the managed-exit watcher. | P0 |

Scope consequences, stated explicitly:

- Turning a flag on creates a new `screen_hash`, a new `FitScope`, and therefore a cold calibration scope.
- A cold scope has no drift report, so `drift_not_paused` passes on a newly created scope. This must be addressed by P2-4, not ignored.
- A cold scope discards any `w_model = 0.0` drift clamp from the previous scope. That is correct for cross-population integrity, but it means the new population starts unpaused.
- No stored fit may be applied across populations. A stale fit must fail `scope_mismatch` and fall back to the prior.

### 6.5 Drift cold-start

| ID | Requirement | Priority |
|---|---|---|
| P2-4.1 | Phase 2 must not silently bypass the drift gate. Before enabling live entries, one of these must be true: (a) the new scope has accumulated a drift report from shadow forecasts; (b) the drift gate falls back to the newest cross-scope report; or (c) the operator explicitly accepts cold-start in writing. | P0 |
| P2-4.2 | Recommended: shadow mode (P2-0.5) accumulates at least the calibration minimum (60 independent windows, 16 effective days) before a live-entry decision. | P0 |
| P2-4.3 | The drift decision is recorded with the marker version, so the enablement decision is auditable. | P1 |

### 6.6 Observability

| ID | Requirement | Priority |
|---|---|---|
| P2-5.1 | Every forecast attempt row includes `reserved_slot` / `rotation_slot`, `first_deferred_at`, `last_dispatched_at`, and `selection_policy_version`. | P0 |
| P2-5.2 | Per-bar report line: selection mode (legacy/overlay), fresh/rotation slot counts, excluded tickers, deferred count, oldest `first_deferred_at`, skip-cap usage, and whether entries are blocked. | P0 |
| P2-5.3 | A daily coverage summary: distinct tickers forecast / eligible, forecast counts per ticker, skip reasons, and median evidence age. | P0 |
| P2-5.4 | Shadow EV summary by policy version: `ev_calibrated_r`, gate-failure counts, buy count (must be 0 in shadow), and `w_model` / `n_windows` / `effective_days`. | P0 |
| P2-5.5 | No new row may use `subject="portfolio"`. | P0 |

### 6.7 Guardrails

| ID | Requirement | Priority |
|---|---|---|
| P2-6.1 | All Phase 2 additions are default-off. A flags-off run must remain byte-identical in config hash, prompt, screen hash, selection order, and gate behavior to the Phase 1 baseline. | P0 |
| P2-6.2 | No Phase 2 path may submit an order that does not pass the unchanged `ProposalValidator` and `entry_caps_report`. | P0 |
| P2-6.3 | A flags-on run must still respect the 40-requests/hour forecast budget and the 5-per-bar dispatch limit. Rotation changes who is evaluated, not how many are dispatched. | P0 |
| P2-6.4 | Any exception in selection, marker, or reporting code must not lose the bar or bypass an alert. Record then re-raise for non-forecast exceptions. | P0 |
| P2-6.5 | Phase 2 requires a fresh adversarial review of the enable path before any flag is turned on. The Phase 1 CLEAN verdict does not carry over. | P0 |

## 7. Behavior details and edge cases

**Exclusion**
- A held name with no live bracket: not excluded.
- A bracket in `opening`/`pending`/`error`/`unknown`: excluded only if it is in `LIVE_TRADE_STATES`.
- The filter empties the set: no fallback; record and run a no-trade bar.
- `include_held`: inert for held positions when the flag is on; document the overlap.
- Excluded held names leave `deferred_rows`; their forecast/label stream stops, which reduces calibration input. This is intended but must be visible in the coverage summary.

**Rotation**
- Overlay + rotation: rotation disabled with a diagnostic.
- `rotation_slots == 0`: no rotation, no division.
- No candidates and no deferred rows: no rotation.
- All names skipped: skip cap applies; the bar may dispatch fewer than `limit`.
- Budget exhausted at the head: one refusal row, break, advance the refused name, next bar starts elsewhere.
- Deadline hit: drop from rotation only; the name can re-enter later with a fresh anchor.
- A no-slot row must not reset `first_deferred_at`; otherwise the deadline never fires.
- Evidence-first ordering can change which name wins the single entry; this is visible and must be documented.

**Marker**
- Flags off, no marker: fingerprint `None`, today's bytes.
- Flags on, no marker: computed version in the fingerprint; marker written before the first screen hash.
- On→off: bumped marker; hash does not revert.
- Two startups with unchanged flags: same hash.
- Hot change: refused; restart required.
- Replay: seed the newest marker before the first screen hash.
- Marker subject: policy version, never `portfolio`.

## 8. Data model

New record types (append-only):

| Type | Subject | Key payload |
|---|---|---|
| `forecast_attempt` | ticker | outcome, bar_end, evidence digest, last_attempt_at, last_dispatched_at, first_deferred_at, reserved_slot, rotation_slot |
| `dispatch_policy_state` | policy version | policy version, active flags, rotation constants, config hash |

New or extended fields:

- `Forecast.selection_policy_version: str = ""`
- `ForecastRequest.selection_policy_version: str = ""`
- `CalibrationFit.selection_policy_versions: list[str] = field(default_factory=list)`
- `ForecastOutcome.agent_failed: bool = False`
- `ForecastOutcome.repair_refused: bool = False`

All new fields are defaulted. They must land in the same commit as both `Forecast(**payload)` sites (`forecaster.py` and `policy.record_policy`). None may enter `FitScope`, `FIT_SCOPE_KEYS`, `fit_scope_hash`, the `by_scope` key, `build_context`, or measurement's digest whitelist.

## 9. Metrics and success criteria

Baseline (Phase 1, flags off): 10/41 tickers ever forecast, 139 forecasts, 0 buys, EV −0.036 to −0.205R, all fits at `w_model = 0.5`.

**Coverage**
- Distinct tickers forecast per 20-session window: target ≥ 25/41, or a documented reason why the eligible set is smaller.
- No ticker with a deferred age above its deadline.
- No bar with more than 5 dispatches; no hour above 40 requests.

**Freshness**
- Median evidence age at forecast time must not increase versus the Phase 1 baseline.
- Every forecast in the ledger must carry an evidence digest; zero-evidence skips remain explicit.

**Latency**
- Median decision latency must not exceed the Phase 1 baseline by more than 10%. Rotation adds evaluations, not dispatches; if latency rises, stop and profile.

**Probability integrity**
- All entries pass the unchanged gates.
- Zero buys from a forecast with `min_edge` failure.
- No cross-scope fit is applied; every fit used by policy matches the current `FitScope`.

**Shadow EV (gate for live enablement)**
- `ev_calibrated_r` on the shadow sample must be at least `min_edge_r` with a defensible sample size.
- If shadow EV remains negative, do not enable live entries; stop Phase 2 or revise the model, not the gates.
- Do not lower `min_edge_r` to force the result.

## 10. Rollout plan

| Stage | Selection flags | Live entries | Purpose | Exit criteria |
|---|---|---|---|---|
| 2a Shadow | On | Hard-disabled | Accumulate labels, drift, and EV for the new population | ≥60 independent windows and ≥16 effective days, or a documented decision to stop |
| 2b Canary | On | Enabled, `max_entries_per_bar = 1` | First live entries from the new population | Shadow EV clears `min_edge_r`; no gate or sizing regressions; no backlog |
| 2c Steady | On | Enabled | Normal operation | Coverage target met; drawdown/backlog within limits |
| Stop | Off or marker bumped | Off | Revert to the Phase 1 population | Any integrity failure, scope reversion, or negative shadow EV |

Rules:
- Each stage requires a fresh adversarial review of that stage's enable path.
- The marker is bumped at every transition, including canary→stop.
- Shadow mode is not a license to bypass gates; it exists to collect labels and drift without risking capital.
- Do not run overlay allocation and rotation together.

## 11. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Scope reversion on flag off | A weight learned on one population is applied to another | Persisted one-way marker, bump on every transition, restart-only latch, replay seeding |
| Drift cold-start | `drift_not_paused` passes on a new scope | Shadow mode; cross-scope drift fallback; explicit written acceptance |
| Negative marginal EV | Rotation produces a first losing trade | Shadow EV gate; do not enable live until EV clears `min_edge_r` |
| Budget starvation | A refused head-of-line name blocks the hour | One refusal row, break, advance the refused name, 2×limit skip cap |
| Backlog | More evaluations slow the bar | Dispatch limit 5, 40/hour budget, latency metric, stop on regression |
| Stacking | Rotation adds correlated names | Correlation caps and sizing unchanged; one entry per bar; dedupe |
| Stale evidence | Rotation recycles the same consensus | Evidence-first ordering; median evidence age metric |
| Replay divergence | Replay identity differs from live | Seed the newest marker before the first screen hash |
| Empty-set exclusion | A bar has no forecasts | No fallback; record and no-trade; visible diagnostic |
| Overlay + rotation | Pool semantics differ and scope is wrong | Out of scope; disable rotation with a diagnostic |

## 12. Test plan and acceptance criteria

**Flags off**
- `config.hash` and prompt bytes equal the Phase 1 baseline.
- `screen_hash` equals the Phase 1 baseline when no marker exists.
- Selection order and `_run_candidate` bool/backfill order are unchanged.
- No extra store reads from exclusion construction.

**Exclusion**
- A held position is excluded from `valid`.
- A live trade state is excluded; a parked/unknown state is not.
- Order among the remaining names is unchanged.
- `scored` and `entries_allowed` are computed before the filter.
- The filter can empty the set; the bar records the diagnostic and does not fall back.

**Rotation**
- The pool never contains rank > `top_n`.
- Legacy + rotation does not take `_overlay_order`.
- Reserved floor, overflow, refill, and `rotation_slots == 0` are covered.
- A never-dispatched name is dropped at its deadline and writes `skipped:deadline`.
- A no-slot row preserves `first_deferred_at` and does not consume the skip cap.
- A budget refusal writes one row, breaks, and advances only the refused name.
- Dispatch count never exceeds `limit`; the 40/hour budget is unchanged.
- `max_entries_per_bar` remains 1.

**Marker**
- No marker + flags off: fingerprint `None`; hash equals the pin.
- Flags on + no marker: computed version; marker written before the first screen hash.
- On→off: bumped marker; hash does not revert.
- Two startups unchanged: same hash.
- Hot change: refused; mtime burned.
- Replay with a marker: same screen hash as live.
- Marker subject is never `portfolio`.

**Regression**
- The Phase 1 suite remains green, including the four fixed stale pins.
- A body `RuntimeError` still yields the bar-close error and alert.
- The kill switch is unaffected.

## 13. Open questions

1. **Drift cold-start:** shadow mode, cross-scope fallback, or written cold-start acceptance? Recommendation: shadow mode plus a cross-scope fallback for the drift gate.
2. **Exclusion empty-set behavior:** no-trade (recommended) or fall back to the unfiltered set? The no-trade option preserves the "do not forecast unenterable names" invariant.
3. **Rotation deadline units:** bars or wall-clock? Recommendation: bars, converted with `bar_minutes`, to match the horizon and avoid overnight gaps.
4. **Shadow mode control:** a dedicated `phase2.shadow` flag or reuse the execution kill switch? A dedicated flag is clearer but adds a config key; either way it must be excluded from `config.hash`.
5. **`source: all`:** out of scope. If requested later, it widens the eligible screen and requires a new fingerprint and a separate review.
6. **Overlay allocation:** out of scope. Rotation is legacy-only.

## 14. Out of scope

- Correlation-linkage and cap redesign.
- Overlay allocation.
- Drift-pause redesign beyond P2-4.
- Geometry, horizon, and stop changes.
- Any change to `min_edge_r`, `model_contribution`, direction gates, or the cost floor.
- Rank-based authorization or sizing.
- `source: all`.
- Live enablement without a shadow period and a fresh review.

## 15. Dependencies

- Phase 1 instrumentation landed and green.
- `forecast_attempt` ledger with `first_deferred_at` / `last_dispatched_at`.
- `selection_policy_version` on forecasts and fits.
- Parked-trade report.
- A clean config baseline with the live account/basket changes committed, so `config.hash` and `screen_hash` are well-defined.
- A fresh adversarial review of the Phase 2 enable path.

## Appendix A — Measured baseline

| Metric | Value |
|---|---|
| Forecast lineages | 139 |
| Buys | 0 |
| Tickers ever forecast | 10 of 41 |
| Skips | 243 (163 evidence, 73 window, 7 ATR) |
| `EV_calibrated_r` | −0.036 to −0.205R |
| `min_edge_r` | 0.15 |
| `min_edge` failures | 139/139 |
| `model_contribution` failures | 133/139 |
| Calibration fits | 21, all `w_model = 0.5` |
| Max `n_windows` | 24 (minimum 60) |
| Peak forecasts/day | 393 (limit 2000) |
| Median decision latency | 299 s (max 557 s) |

## Appendix B — Glossary

- **Fresh slot:** a dispatch slot filled from the current `candidates` list.
- **Rotation slot:** a dispatch slot filled from the deferred pool.
- **Deferred:** a candidate that lost the global per-bar allocation.
- **Dispatch marker:** the persisted policy-version record that keys the calibration scope.
- **Shadow mode:** selection flags on, live entries hard-disabled, used to accumulate labels and drift.
- **Fit scope:** the five-field key that decides which calibration fit applies to a forecast.
