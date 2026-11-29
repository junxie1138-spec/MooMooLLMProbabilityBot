# Implementation Plan v2 — Probability-Assignment Order Engine

> **Historical design record (superseded).** This plan describes the retired QCA
> long-bracket entry path. The running application uses the deterministic
> directional strategy; the probability forecaster is unregistered and cannot
> authorize an entry. See the [README](../README.md) and
> [runbook](runbook.md) for current operation.

**Source PRD:** `docs/PRD_Probability_Order_Placement_v2.md` (v2.0)
**Codebase:** `MooMooLLMProbabilityBot/` — existing Python 3.12 asyncio app, SQLite evidence store, MooMoo MCP broker, Qoder Cloud Agents
**Supersedes:** the probability-entry portions of `docs/implementation-plan.md` (v1 plan); the leaderboard, risk, competition, and measurement work from that plan is retained.

**8 stories · 3 phases.** The PRD's serial S18–S25 phases compress to the irreducible chain *contracts → domain logic → integration*. Everything in phase 2 runs in parallel against the frozen schemas from S1. S25 (native protection) is excluded — it is a capability-gated follow-up, not a dependency for completion.

## Implementation reading guide

The story tasks below describe the design and acceptance targets, not a claim
that every live gate has passed. The implemented pipeline is documented in the
[README flowchart](../README.md#pipeline-flowchart); the
[runbook](runbook.md) covers startup, cutover, recovery, and paper verification.

| Story | Current code / evidence | Acceptance distinction |
| --- | --- | --- |
| S1 | `config.py`, `store/schemas.py`, `probability/hashes.py`, bar epochs and leg-aware intents | Both engines are implemented; checked-in settings still select leaderboard |
| S2 | `scripts/probe_gates_v2.py`, [gate findings](gate-findings-v2.md) | Probe exists; the checked-in 14 live capability results remain pending |
| S3 | `probability/geometry.py`, `probability/labels.py`, `scripts/measure_horizon.py` | Session-safe fixtures exist; the [horizon report](horizon-findings-v2.md) has no measured windows |
| S4 | `probability/forecaster.py`, parser and forecast schema, probability-forecaster role | Strict output/evidence checks and bounded dispatch are implemented |
| S5 | `probability/calibration.py` and runner label/refit path | Runtime fits long-bracket outcomes; direction remains a raw-probability gate |
| S6 | `probability/candidates.py`, `probability/policy.py`, `validation.py` | Deterministic gates/sizing are wired; readiness and sizing-input limits are documented in the README |
| S7 | `probability/brackets.py`, `execution.py` | Managed lifecycle/recovery have fake-broker tests; no native stop protection or independent watcher service |
| S8 | `probability/runner.py`, `runtime.py`, measurement and integration/replay tests | Integration exists; operational cutover and a documented full-session broker soak are separate acceptance steps |

Source paths without a prefix in this table are relative to `src/moomoo_bot/`.
For concrete differences from the PRD, including prior-weight operation,
configured costs, watcher latency, and budget accounting, see
[current implementation limits](../README.md#current-limitations-versus-the-prd)
and [competition rules](competition-rules.md). Do not treat offline fixtures as
measured live capabilities or statistical proof of edge.

---

## Phase overview

| Phase | Stories (parallel) | Focus |
| --- | --- | --- |
| 1 | S1, S2 | Contracts/config/schemas + live broker capability probe — no dependencies |
| 2 | S3, S4, S5, S7 (S6 after S5) | Data/geometry/labels, forecaster, calibration, policy/sizing, managed execution |
| 3 | S8 | Integration, cutover, failure injection, paper soak |

### Dependency graph

```
S1 ─┬─> S3 ──────────────┐
    ├─> S4 ──────────────┤
    ├─> S5 ──> S6 ───────┼─> S8
S2 ─┴─> S7 ──────────────┘
```

S2 (capability probe) is independent of all code stories but requires operator credentials and OAuth approval of the moomoo connector first. The checked-in [v2 findings](gate-findings-v2.md) record a pending run; they are not a current authentication check. It never blocks S1.

### PRD phase mapping

| PRD phase | Plan story |
| --- | --- |
| S18 contracts/config/schemas | S1 |
| S18 capability probe | S2 |
| S19 equity state, geometry, base rates, labels | S3 |
| S20 forecaster + parser | S4 |
| S21 calibration + evaluation | S5 |
| S22 policy, sizing, validator (+ §4 candidate selection) | S6 |
| S23 managed bracket execution | S7 |
| S24 integration, cutover, soak | S8 |
| S25 native protection | Deferred — only after S2 confirms support; separate approval |

---

## Phase 1 — Contracts and capability probe (no dependencies)

### S1 · Contracts: engine switch, v2 config, new record schemas, leg-aware identity, adjustment epochs

**Covers:** PRD §3, §5.4, §6.3, §13, §14, §17-S18 · **Blocked by:** —

**Tasks**
1. Add `strategy.engine` (`probability | leaderboard`) and the full §14 probability config block to config loading; enforce mutual exclusion of the two entry modes at config validation. Add an `orchestrator.research_cycle.enabled` flag, defaulting to `false` in probability mode (see S8 — research_decision/critic are disabled for now).
2. Add additive record types `forecast`, `forecast_label`, `base_rate_snapshot`, `calibration_fit`, `trade`, `trade_transition` with all §13.2–13.4 fields to `store/schemas.py` (no renames, no envelope change).
3. Add leg-aware identity: `derive_client_order_id(trade_id, leg, attempt)` alongside the legacy `(decision_id, attempt)` derivation; extend `OrderIntent`/order payloads with `trade_id`, `leg`, `trigger_price`, `trigger_basis`, `protection_mode`, `reduce_only`.
4. Add `adjustment_epoch` to bar identity in `bars.py` and define epoch-change invalidation semantics (no cross-epoch windows).
5. Define `geometry_hash`, `screen_hash`, and fit-scope hash derivations as pure functions with fixture tests.
6. Schema/config tests: frozen-name regression, hash stability, leg client-ID uniqueness, mode-exclusion rejection.

**Demo boundary:** config loads in probability mode, all six new record types round-trip through the store, and a bracket leg's intent validates with a distinct leg-aware client ID.

**Tech guidance:** `store/schemas.py` is explicitly frozen — additive record types only, `SCHEMA_VERSION` and `provenance_key` construction unchanged. `OrderIntent` currently asserts `client_order_id == derive_client_order_id(decision_id, attempt)` (`schemas.py:318`); extend the invariant to accept the leg-aware form without breaking legacy orders. Config uses dotted-path `ConfigSnapshot.get()`. Contracts only — no behavior in this story.

---

### S2 · Broker capability probe: answer all 14 S18 gates against the paper account

**Covers:** PRD §12.1, §15, §10.5, §19.3–4 · **Blocked by:** — (operator prerequisite: moomoo OAuth consent)

**Tasks**
1. Extend the existing probe script pattern to run the 14 §15 questions: stop/conditional support, attached TP/SL, reduce-only, client-ID echo, conditional status representation, trigger basis, gap fill behavior, DAY-at-close/halt/reconnect, cancel/replace atomicity, fees/lot-size/fractional rules, quote depth/rate for a 1s loop, bar paging beyond 370, competition counting of resting legs/replacements, restart leg recovery.
2. Measure managed-watcher feasibility: quote rate and latency under the configured rate limits.
3. Write findings to `docs/gate-findings-v2.md` + `.json` with per-gate fallback decisions (managed mode default, crash-exposure warning).
4. Record actual order-count semantics for brackets (legs + cancels/replacements) to feed S6 caps and S7 budget handling.
5. Clean up: cancel all probe orders, flatten probe positions.

**Demo boundary:** findings doc answers all 14 gates with evidence from the live paper account; managed-mode feasibility and order-budget semantics are explicit.

**Tech guidance:** `docs/gate-findings.md` shows moomoo OAuth consent still pending — the connector must be authorized before this runs. Reuse `broker/moomoo_mcp.py` + `BrokerSession` and the `scripts/` probe pattern from the v1 plan's S1. If a gate is unverifiable, record `pending` with the managed-mode fallback rather than guessing; native protection stays disabled regardless. Read-only probe plus tiny probe orders; independent of all code stories.

---

## Phase 2 — Domain logic (parallel against S1's frozen schemas)

### S3 · Session-safe data: ATR geometry, cost floor, base rates, and the forecast labeler

**Covers:** PRD §5, §6, §8, §19.2 · **Blocked by:** S1

**Tasks**
1. Implement multi-session regular-session ATR and fixed geometry: `sl_bp` clamp, `tp_bp = sl_bp * reward_risk`, `geometry_hash`, cost snapshot; reject stops failing `max_cost_r` and the measured cost floor.
2. Implement session-bounded window selection: completed bars, same ET session, contiguous/gap-free, same adjustment epoch, horizon ends before close, auction-regime exclusion, non-overlapping starts.
3. Build base-rate snapshots: outcome counting with tie-to-stop + `ambiguous`, gap-through-at-open, Laplace smoothing, raw/smoothed counts, independent-window and distinct-day counts, exclusion reasons.
4. Implement the same-session labeler for every forecast: outcome, direction, return, MFE/MAE, realized R under cost snapshot, `unlabelable` + reason for boundary/halt/missing-bar paths.
5. Add `min_independent_windows` / `min_effective_days` gate reporting (entry-blocking flags on the snapshot).
6. Measure 2-bar vs 4-bar horizon availability and cost clearance on the 370-bar history; write the horizon recommendation.
7. Fixture tests: no overnight leakage, no cross-epoch windows, gap/tie labels, half-day close, cost-floor rejection.

**Demo boundary:** fixture bars produce correct base-rate snapshots and labels for gap, tie, halt, cross-close, and split-epoch cases; horizon measurement report exists.

**Tech guidance:** use `calendar.py` `MarketCalendar` for all ET/session/half-day logic — never re-derive sessions. `bars.py` stores completed bars; add epoch semantics there. 370 bars ≈ 14 sessions, so expect base-rate gates to block entries initially — that is correct behavior, not a bug. PRD Appendix A has the exact formulas. Pure data-layer logic, testable entirely on fixtures; the label record format is frozen by S1 so S5 can build against it in parallel.

---

### S4 · probability_forecaster role: minimal questions, strict parser, QCA dispatch reuse

**Covers:** PRD §7, §16 · **Blocked by:** S1

**Tasks**
1. Add `qoder-agents/probability-forecaster/SKILL.md` and `contracts/probability_forecast.schema.json`: `long_bracket` 3-way choice + `direction` binary only; rationale + `cited_evidence_ids`; no action/target_weight/quantity/prices/order-type fields.
2. Build the forecast context assembler: candidate row, quote/bar features, portfolio/risk facts, evidence IDs, fixed geometry, ticker base rates, screen hash, session semantics.
3. Implement the strict parser: reject missing/unknown/non-finite/out-of-range/non-summing/non-argmax answers; one repair then recorded error + no-action; never coerce.
4. Wire dispatch through the existing QCA client with token ledger, timeout, retries, `max_concurrent`, and evidence-citation validation (unknown/foreign IDs reject).
5. Persist forecast records (raw + parsed answers, validation issues, versions) via the S1 schema.
6. Contract tests: invalid answers never produce a tradeable forecast; agent output containing sizing/order fields is rejected.

**Demo boundary:** a fixture agent response parses into a stored forecast; every malformed variant is rejected with a recorded reason and no-action.

**Tech guidance:** follow the existing role pattern (`qoder-agents/research-decision` + `contracts/research_proposal.schema.json`) and reuse the `laya.py`/`interpret.py` dispatch, budget, and one-repair machinery rather than a new client. The `research_decision` and `critic` roles are disabled in probability mode for now (S8); their schemas and SKILL files stay untouched so re-enabling is a config flip. `technical_view` remains descriptive. Symmetrization, ensembling, and extra questions explicitly deferred.

---

### S5 · Calibration and statistical evaluation: scoped Brier fit, bootstrap, drift, objective

**Covers:** PRD §9, §4.4 · **Blocked by:** S1

**Tasks**
1. Implement fit scope (`question`, `forecaster_version`, `horizon`, `geometry_hash`, `screen_hash`) and the blend `p_used = w_model*p_model + (1-w_model)*p_base`, retaining raw/base/calibrated values.
2. Select calibration rows: non-overlapping windows per ticker, no un-ended-horizon leakage, no cross-epoch windows, min independent windows + distinct days.
3. Fit `w_model` by Brier minimization with `prior_w`; implement day-clustered bootstrap CIs (no i.i.d. row bootstrap).
4. Add rolling refit (`refit_seconds`, `min_new_labels`), walk-forward skill, reliability-by-question, per-ticker/basket/regime/session reporting, effective-day counts.
5. Implement Page-Hinkley drift on geometry-stratified residuals with `base`/`pause`/`alert` actions; new scope on screen/geometry/version change.
6. Implement objective policy: `llm_skill` (`min_model_contribution_r`) vs `base_rate`, with explicit reporting when model weight is zero.
7. Synthetic fixtures: no-skill model drives weight to zero; known-skill model recovers expected weight; scope-change resets pooling.

**Demo boundary:** synthetic no-skill and known-skill label sets recover expected weight behavior; drift and scope-change fixtures pass.

**Tech guidance:** the PRD references `/tmp/calibrain-harness/ctb/calibration.py` as a pattern source — check it exists before relying on it; otherwise implement from Appendix A formulas. Cross-sectional rows from the same day are never independent evidence for CIs. Persist fits as `calibration_fit` records; weight history must be auditable. Builds against S1's frozen `forecast_label`/`calibration_fit` schemas using synthetic labels, so it runs parallel with S3; real-label integration verified in S8.

---

### S6 · Deterministic policy: candidate selection, EV, gates, stop-risk sizing, probability-entry validator

**Covers:** PRD §4, §10, §11 · **Blocked by:** S1, S5

**Tasks**
1. Implement candidate selection: top-N per basket + held names, basket-priority/rank/percentile/ticker ordering, `max_forecasts_per_bar` total cap, coverage warning on empty screen, explicit `source: all` override visibility.
2. Implement all-in cost EV (Appendix A) with cost source tracking (configured vs measured) and raw/base/calibrated EV on every proposal.
3. Implement hard gates (§10.2) and quality gates (§10.3: `min_edge_r`, model contribution in `llm_skill` mode, direction margin + consistency); rejected forecasts produce auditable no-action records with all gate reasons.
4. Implement stop-risk sizing: multipliers, raw notional from `sl_bp`, `min()` across cash/single-name/factor/basket/competition headrooms, `actual_risk_usd` recorded, whole-share floor; no rank multiplier, no leverage input.
5. Build the deterministic proposal (action, target_weight, forecast ID, EVs, geometry/cost snapshot, sizing breakdown, stamped quote) and extend `ProposalValidator` with all §11 probability-mode checks; generic agent buys rejected.
6. Add entry caps: `max_entries_per_bar`/`session`, `max_open_brackets`, `max_order_legs_per_session` using S2's order-count semantics; token/broker budgets.
7. Tests: hand-computed EV and Appendix B sizing example reconcile; no gate bypassable by an agent proposal; cap-binding records actual risk.

**Demo boundary:** a fixture forecast flows through selection → EV → gates → sizing → validated proposal; the Appendix B worked example matches to the cent; every hard gate has a bypass-attempt test that fails closed.

**Tech guidance:** reuse `sizing.py` `headrooms()` (`sizing.py:132`) for portfolio/sector/cluster/ETF/cash-floor caps; bypass `rank_multiplier` (`sizing.py:88`) entirely in probability mode. Extend `validation.py` `ProposalValidator` rather than adding a parallel validator. Open-risk cap must read `actual_risk_usd`, never target risk. PRD S22 plus §4 candidate selection — deterministic admission control belongs with the other gates.

---

### S7 · Managed bracket execution: trade aggregate, leg lifecycle, recovery, risk/operator precedence

**Covers:** PRD §12, §16 · **Blocked by:** S1, S2

**Tasks**
1. Implement the trade aggregate and state machine (`opening → open → closing → closed`, error/unknown/cancelled branches); `closed` only after broker position reconciles to zero.
2. Implement managed lifecycle: entry fill → levels from actual fill → 1s watcher → stop/target/time-exit sells capped to remaining long quantity (no reduce-only assumed); partial entry/exit quantity recomputation.
3. Write-ahead per leg: flush leg-specific `OrderIntent` + order aggregate before every broker call; leg-aware client IDs throughout; session-close refusal and pre-close deterministic exit (regular + half-days).
4. Implement restart recovery: recover open trades, match every leg by client ID/broker ID/fallback tuple, block entries until every trade has a known exit posture, alert + flatten unresolved protection.
5. Integrate risk/operator precedence: cancel affected legs, record outcomes, submit deterministic exit through the risk-priority gate, cap quantity on cancel failure + alert; flatten/kill preempt everything.
6. Add rate-aware quote polling/batching per S2 findings; managed-mode crash-exposure warning surfaced in state/logs.
7. FakeBroker tests: entry, partial fill, target, stop, time exit, unknown leg, restart mid-bracket, flatten, risk close, gateway drop during submit (never blind retry).

**Demo boundary:** FakeBroker suite covers the full §17-S23 exit-criterion matrix including restart and double-sell prevention; every leg has a distinct flushed intent.

**Tech guidance:** extend `execution.py`'s existing intent ledger, order state machine, and recovery loop (`execution.py:567–692`) — do not fork a second execution path. `broker/types.py` exposes only market/marketable-limit; every exit sell must query current position and cap quantity since reduce-only is unverified. Use S2 findings for trigger basis, DAY-at-close, and cancel semantics; where a finding is `pending`, implement the conservative fallback and record the capability risk. Managed mode only — native protection (S25) is a separate capability-gated follow-up, not a dependency.

---

## Phase 3 — Integration, cutover, and paper soak

### S8 · Integration, cutover, and paper soak: single entry path end-to-end

**Covers:** PRD §3.3, §17-S24, §18, §19.5 · **Blocked by:** S3, S4, S5, S6, S7

**Tasks**
1. Wire `Runtime.bar_close` → leaderboard refresh → `ProbabilityRunner` (candidates → forecasts → base-rate/calibration lookups → policy proposals → `ExecutionEngine`) behind `strategy.engine: probability`.
2. Disable `EntryPipeline.on_bar_close` rank-driven buys and remove `_anchor_entry` from the probability path. Disable the orchestrator's discretionary research cycle in probability mode via `orchestrator.research_cycle.enabled: false` — this stops `research_decision` (propose/revise/repair) and the `critic` loop for now; keep both roles, schemas, and the legacy code path intact so re-enabling is a config flip. Apply the explicit legacy-position cutover policy (operator decision recorded before cutover).
3. Connect S3 labeler to live bars so traded and untraded forecasts both get labels or unlabelable reasons; connect S5 refit/drift to live labels.
4. Add forecast skill/calibration/drift sections to the weekly digest, separate from P&L/control attribution.
5. Run the §18 acceptance matrix as automated tests where possible (single-entry-path, screen failure, session close, order budget, recovery) plus failure injection (stale quote, unknown leg, watcher failure, token exhaustion, epoch change). Add tests that probability mode dispatches no `research_decision`/`critic` calls and that flipping `orchestrator.research_cycle.enabled` back on restores the legacy cycle in the leaderboard test config.
6. Replay-harness bars-mode dry run, then a full paper-session soak; verify traceable candidates → forecasts → labels → brackets → exits → recovery with no dual-path entries.
7. Full regression: existing risk, competition, store, calendar, execution tests pass unchanged.

**Demo boundary:** one full paper session completes with every forecast labelled, every bracket traceable to a validated forecast, and zero legacy-path buys; acceptance matrix green.

**Tech guidance:** `Runtime.bar_close` is `runtime.py:288`; `EntryPipeline` is `orchestrator.py:755`; `_anchor_entry` is `orchestrator.py:424`. The research cycle is one pipeline — `_run_analysts` → `research_decision` propose → `_critic_loop` (`orchestrator.py:277–293`); gating it off also stops the `news_macro_analyst`/`fundamental_analyst`/`technical_view` dispatches that live inside it. That is acceptable: the forecaster's evidence comes from the feed + `interpretation_worker` path, which keeps running, and the leaderboard's news/momentum scores are deterministic. This is a deliberate, reversible deviation from PRD §3.3 (which permits but does not require advisory cycles) to cut token spend; record it in the effective config. Use the existing replay harness bars mode (`replay.py`/`harness.py`, commit `cfb3a03`) for the dry run before the live soak. Keep `strategy.engine: leaderboard` runnable only in a separate test config — never simultaneously; the research cycle must still work there. Legacy-position policy (adopt at current price vs leave on legacy risk path until flat) is an explicit operator decision required before the cutover task. The only story that touches runtime wiring; all domain logic arrives finished from phase 2.

---

## Open decisions to resolve during execution (PRD §19)

| # | Decision | Owner story |
| --- | --- | --- |
| 1 | LLM-skill vs base-rate objective (v2 default: `llm_skill`) | S5/S6 config |
| 2 | 2-bar vs 4-bar live horizon after cost-floor measurement | S3 measurement |
| 3 | MooMoo stop/conditional/reduce-only/order-count capabilities | S2 findings |
| 4 | Managed watcher acceptable under broker rate limits? | S2 measurement |
| 5 | Legacy-position cutover: adopt vs leave-on-risk-path | Operator, before S8 |
| 6 | Adjustment-epoch detection/persistence in the feed/bars path | S1/S3 |
| 7 | Base rates unconditional vs screen-conditioned (v2: per-ticker, calibration versioned by screen) | S5 reporting |
| 8 | When enough effective days exist for `require_validated_skill` | S5 gates, post-soak |