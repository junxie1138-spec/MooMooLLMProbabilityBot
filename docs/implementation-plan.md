# Implementation Plan — LLM Paper Trading Bot (US Equities · MooMoo)

> **Historical foundation plan.** This is not a current setup guide or completion
> report. The [v2 plan](implementation-plan-v2.md) supersedes the entry decision,
> sizing, and bracket work while retaining the data, risk, store, and measurement
> foundation. The current transport uses the MooMoo MCP proxy, not local OpenD;
> the project is no longer greenfield. Use the [README](../README.md) and
> [runbook](runbook.md) for the implemented program and operating procedure.

**Source PRD:** `Project_PRD_MooMoo.md` (v1.1)
**Codebase:** greenfield — new app directory under `MilkTheCow/` (e.g. `moomoo-bot/`)
**Stack:** Python 3.12 · asyncio single process · SQLite evidence store · `moomoo-api` SDK + OpenD gateway · Qoder Cloud Agents · Telegram

**17 stories · 5 phases.** The irreducible dependency chain is store schemas → Laya gate → interpretation → orchestrator → integration. Everything else runs in parallel beside that chain, so phases 3 and 4 each run five stories concurrently.

---

## Phase overview

| Phase | Stories (parallel) | Focus |
| --- | --- | --- |
| 1 | S1, S2, S3 | Verification gates, foundation, evidence store — no dependencies |
| 2 | S4, S5, S6 | Broker state, feeds, Laya |
| 3 | S7, S8, S9, S10, S11 | Features, interpretation, triggers, validation, execution — all independent |
| 4 | S12, S13, S14, S15, S16 | Orchestrator, risk engine, operator controls, measurement, eval harness |
| 5 | S17 | Integration, failure injection, paper soak |

### Dependency graph

```
S1 ─┬─> S4 ─┬─> S7 ──────────────┐
S2 ─┤       ├─> S10 ─┬─> S12 ────┤
S3 ─┼─> S5  │        │           │
    ├─> S6 ─┼─> S8 ──┤           ├─> S17
    │       ├─> S9 ──┘           │
    │       └─> S11 ─┬─> S13 ────┤
    │                ├─> S14 ────┤
    │                └─> S15 ────┘
    └─────────────> S16 (needs S6, S8)
```

---

## Phase 1 — Foundation (no dependencies)

### S1 · Verify MooMoo paper-environment gates + reusable broker client

**Covers:** §17.2, §10.1, §8.1, §15, §16.1 · **Blocked by:** —

**Tasks**
1. Set up `moomoo-api` SDK + OpenD connection probe against the SIMULATE paper environment.
2. Run all 9 §17.2 gates: paper reachability/quote type, client-order-ID persistence + duplicate rejection, fractional shares, fee reporting, quote latency/entitlements, extended hours, modify/cancel APIs, rate limits, market-state/calendar endpoint.
3. Record each answer next to the affected PRD section in a findings file; write the fallback decision for any failed gate (e.g. intent-ledger reconciliation if IDs not echoed).
4. Build a thin reusable MooMoo client wrapper (connect/reconnect, quote subscribe, order submit/cancel/query, account/positions) honoring observed rate limits.
5. Smoke-test: place and cancel a 1-share paper order through the wrapper.

**Demo boundary:** probe produces a gate-findings doc against the live paper account; wrapper places/cancels a paper order.

**Tech guidance:** OpenD is a stateful local daemon needing broker login + quote entitlements on the host — the probe must run there, not in cloud. If duplicate rejection fails, the §10.1 fallback (match on ticker/side/qty/price/time window + operator confirm) becomes mandatory in S11.

---

### S2 · Project skeleton, plain config, and time/calendar semantics

**Covers:** §15, §17, Configuration section · **Blocked by:** —

**Tasks**
1. Scaffold Python 3.12 asyncio package, `pyproject`, single plain config file with all PRD keys/defaults incl. the v1.1 additions; hot-reload effective next cycle.
2. Config hash + effective-config snapshot helper; secrets in a separate file that never enters agent context (§17.3).
3. Clock utilities: UTC ISO-8601 with offset for all storage; `America/New_York` via `zoneinfo` for all session logic.
4. Market calendar: broker endpoint + local fallback table, holidays/half-days (13:00 ET close); mismatch logged, conservative "closed" wins.
5. Trading-day semantics: daily loss window from prior 16:00 ET close, reset 09:30 ET; session windows; ET schedules stored as ET + resolved UTC instant.
6. Tests: DST transition week, half-day, holiday, overnight gap counted in daily loss.

**Demo boundary:** calendar resolves a DST week and a half-day correctly; config edit changes next-cycle behavior; clock tests pass.

**Tech guidance:** never fixed UTC offsets for ET math. Time semantics are a "may not float" interface — every later story imports these utilities rather than re-implementing.

---

### S3 · Append-only bitemporal evidence store, stable schemas, retrieval contract

**Covers:** §3, §8.2, §9.2, §10.2, §11, §12 · **Blocked by:** —

**Tasks**
1. SQLite append-only store with record envelope: `id`, `type`, `recorded_at`, `effective_at`, `producer`, `schema_version`, explicit links; all UTC.
2. `supersedes` append semantics + latest-non-superseded resolution per kind/subject.
3. Define the stable persisted schemas: interpretation (§2), proposal (§8.1), decision states (§8.2), order states (§10.2), risk observation + `provenance_key` (§9.2), thesis (§11), OrderIntent (§10.1).
4. Retrieval tools: `search_evidence`, `get_evidence`, `evidence_for_thesis`, `similar_evidence` (shingle-based default; Laya index plugs in at S6).
5. Decision-log append API: transitions with actor/timestamp/reason, materialized current state, config-snapshot field, evidence-ID links.
6. Citation validator: cited IDs exist, not superseded, match ticker or correlated macro, recorded before decision start.
7. Tests: point-in-time reconstruction, supersede resolution, citation rejection cases.

**Demo boundary:** append/supersede/retrieve round-trip with point-in-time query; validator rejects stale or foreign-ticker citations.

**Tech guidance:** state names and `provenance_key` construction are persisted values — a rename is a data migration, so freeze them here per the Configuration section. Defining schemas here lets S8/S9/S10/S11 all build in parallel in phase 3. The bitemporal envelope now makes deferred backtesting addable, not a rewrite.

---

## Phase 2 — Broker state, feeds, Laya

### S4 · PortfolioState single owner + quote ingestion + gateway resilience

**Covers:** §5.1, §1, §17.1 · **Blocked by:** S1, S2

**Tasks**
1. `PortfolioState` as the only holder of the broker client; immutable snapshots with `as_of`, monotonic `state_version`, freshness flag.
2. Poll/subscribe cash, positions, open orders, equity; all consumers (features, risk, validator, context builder) read the same snapshot per cycle.
3. Quote subscription for the universe → quote records appended to store; per-ticker staleness tracking.
4. `state_stale_seconds` (60) gate: stale snapshot blocks new entries and surfaces a data-staleness condition.
5. Gateway disconnect ⇒ no-new-entries mode + alert; supervised reconnect with backoff; broker reads fail closed while down.
6. Wire broker market-state endpoint into S2 calendar fallback.
7. Tests: snapshot consistency, staleness blocking, OpenD kill/reconnect recovery.

**Demo boundary:** killing OpenD puts the system into no-new-entries and recovers on reconnect; all consumers read identical snapshot numbers.

**Tech guidance:** use S1's verified client wrapper and its rate-limit findings. Snapshots are a cache with a freshness contract, not a ledger — the broker stays authoritative for fills/positions. Order submission lives in S11; this story never places orders.

---

### S5 · Feed connectors (filings, earnings, news, macro, optional X/Reddit)

**Covers:** §1 · **Blocked by:** S2, S3

**Tasks**
1. Connector framework: timestamp, source, affected tickers, raw + normalized content, `event_type` and `is_official` metadata, dedupe.
2. SEC filings (EDGAR) + earnings-release connectors.
3. News + macro connectors with configurable sources.
4. Optional X/Reddit connectors behind config toggles with lower `source_reliability`; missing social data never blocks anything.
5. Append all items to the evidence store; per-feed health/coverage counters (feeds-active signal for S6 warnings).
6. Tests: dedupe, metadata routing fields, disabled-feed behavior.

**Demo boundary:** enabled feeds land deduped items with `event_type`/`is_official` in the store; toggling social off changes nothing else.

**Tech guidance:** per §1, X/Reddit API details are implementation concerns — pick the simplest reliable access and keep it optional; no feed choice may become a trading dependency. `event_type`/`is_official` must be populated where the source provides them because §6 routes on them without an LLM. Quote ingestion is S4's job.

---

### S6 · Laya: deterministic admission gate + retrieval index

**Covers:** §2 (Stage 1), §3 · **Blocked by:** S2, S3

**Tasks**
1. Deterministic keyword/entity extractor: configured entities, category keywords, matched sentences + nearby context; replayable (same input ⇒ same output).
2. Admission gate: ≥1 entity match AND (category keyword hit OR high-reliability source); failures stored as raw evidence but never interpreted.
3. Hints payload for admitted items: title, entities, keywords, topic signals, matched sentences, context — explicitly non-authoritative.
4. Build the retrieval index (entities, keywords, topics, source, ticker, time) over the store; plug into S3 `similar_evidence`.
5. Coverage warning: ticker with zero admissions for `laya_escalation_hours` (8) while its feeds were active.
6. Tests: gate precision AND recall on fixtures, determinism/replay, coverage-warning trigger.

**Demo boundary:** replaying a fixture corpus yields identical gate decisions and hints; a mis-tuned gate raises a coverage warning instead of looking like a quiet market.

**Tech guidance:** no sentiment/relevance/priority/trading decisions here — those belong to Stage 2 and §6. Fully local, no LLM calls. Determinism is what makes the S16 harness comparison meaningful. Gate tuning lives in plain config.

---

## Phase 3 — Five independent tracks

### S7 · Deterministic feature engine (adjusted, session-aware)

**Covers:** §5.2 · **Blocked by:** S4, S3

**Tasks**
1. Corporate-action adjustment data fetch + deterministic cache; unavailable ⇒ affected features marked degraded, never computed raw.
2. Session-aware windows: regular-session bars in ET; overnight/weekend gaps excluded or explicitly flagged.
3. Returns, moving averages, volatility, momentum, volume changes from the quote feed.
4. Position/cash/exposure features read only from `PortfolioState` snapshots.
5. Append feature snapshots to the store with timestamp + inputs.
6. Tests: split fixture (NVDA-like) leaves MAs intact, gap exclusion, degraded path.

**Demo boundary:** features computed on adjusted session bars; an unadjusted-split fixture shows degraded flags instead of corrupt values that could trip the kill switch.

**Tech guidance:** use S2 session utilities for bar windows. Degraded-marking is a hard requirement — raw computation on missing adjustment data is the failure mode this prevents. Non-LLM; agents never compute numbers themselves.

---

### S8 · Qoder Cloud Agents client + Stage-2 interpretation with bounded fan-out

**Covers:** §2 (Stage 2), §7, §14, §12 · **Blocked by:** S6, S3

**Tasks**
1. QCA dispatch client: task + context in, structured result out, hard timeout, 2 retries then abstain; token usage debited to a shared budget ledger; no credentials/account identifiers ever in context.
2. Interpretation worker: bounded article + Laya hints → §2 schema (`relevant`, `sentiment`, `category`, `thesis_impact`, `importance`, `supporting_evidence`, `uncertainty`, `abstain`, `reasoning_summary`); one repair attempt on invalid output.
3. Length handling: ≤`interpret_max_tokens` (4k) whole; longer items split on paragraph boundaries, per-chunk interpretation, deterministic reduce merging to one record with chunk-offset citations — never silent truncation.
4. Bounded fan-out enforced by application: backlog > `enrich_backlog_threshold` (20) or macro item ≥3 tickers ⇒ ≤`enrich_fanout` (4) children, depth 1, fixed evidence budget + hard timeout each, per-batch token budget; children interpret-only, outputs tagged to parent batch.
5. Append extraction + interpretation records linked to source item; social items carry lower `source_reliability` per config.
6. Tests: long-filing chunk/reduce, fan-out bounds, independent retry/repair budgets.

**Demo boundary:** a mixed-length batch produces linked interpretation records within budget; fan-out can never exceed bounds even if the prompt asks.

**Tech guidance:** interpretation schema comes from S3, so this builds against a fixed contract. Budgets are independent allowances (§14): 2 retries, 1 repair, 1 critic revision never consume each other. Decision agents reuse this client in S12/S13. `importance` stays LLM judgment; novelty/reliability/category_weight are computed in §6.

---

### S9 · Decision triggers: clustering, priority score, fast/slow lanes, serialized queue

**Covers:** §6 · **Blocked by:** S3, S6

**Tasks**
1. Story clustering: ticker set + 5-word-shingle Jaccard of title+lede ≥ `cluster_similarity` (0.6) within `cluster_window_hours` (12); near-duplicates join clusters without new triggers.
2. Priority score per §6.1: deterministic novelty = 1 − max cluster similarity; config `category_weight`/`source_reliability` tables; log all components with every trigger.
3. Fast lane: metadata hard events (new filing, earnings, guidance, halt, corporate action, gap > `gap_alert_pct`) or priority ≥ `priority_immediate` (0.75); slow lane: settle window 900s extendable to 3600s; below `priority_floor` (0.25) stored, never fires.
4. Per-ticker FIFO queue, ≤1 cycle in flight per ticker, global `max_concurrent_cycles` (2); triggers merge into queued/running cycle input sets.
5. Re-read inputs at dequeue (include new evidence, drop superseded); cycle-authored evidence tagged `cycle_id` never fires triggers.
6. Define `CycleRunner` protocol + lane-demote hook (for S12 cost governor); tests: 15 syndicated copies ⇒ 1 cycle, settle extension cap, concurrency cap.

**Demo boundary:** a syndicated-story burst produces exactly one queued cycle with merged inputs; a hard event bypasses the settle window; noise below floor costs nothing.

**Tech guidance:** fully deterministic, testable without any LLM. Reads interpretation records via the S3 schema, so it runs in parallel with S8. Dispatches through the `CycleRunner` protocol that S12 implements. The global order gate (§6.4) lives in S11, not here.

---

### S10 · Proposal validation + pre-trade risk checks

**Covers:** §8.1, §9.1, §3 · **Blocked by:** S4, S3

**Tasks**
1. Schema validation + citation checks via S3 validator (exists, not superseded, ticker/correlated-macro, recorded before decision start).
2. `target_weight` semantics: deterministic order sizing from current position/cash/`min_trade_notional`, including sells when target < current; idempotent under re-apply.
3. Pre-trade checks: max position %, factor concentration cap (`max_factor_pct` 40%, default groups semis/AI + mega-cap tech), long-only, buying power incl. sell-first funding (funded pair or explicit rejection, never silent drop).
4. Daily loss stop (prior-session-close basis from S2), drawdown kill switch (operator resumes), stale/missing data blocks affected order.
5. One repair attempt then abstain; every rejection logged with reason.
6. Tests: double-apply idempotence, factor cap on the default 5-name universe, funded pair, kill-switch block.

**Demo boundary:** invalid/unreachable/over-concentrated proposals are rejected with reasons; a valid target weight yields a deterministic order quantity without LLM arithmetic.

**Tech guidance:** target weight, not delta — the correctness fix from v1.0; test re-application explicitly. Validator claims "valid IDs", not "relevant evidence". This is the block-only half of risk (§9.1); the observe/decay/auto-action half (§9.2–9.5) is S13 — splitting them lets the orchestrator build in phase 4 without waiting on risk monitoring.

---

### S11 · Execution: intent ledger, order lifecycle, TTL revalidation, recovery

**Covers:** §10, §6.4 · **Blocked by:** S1, S4, S3

**Tasks**
1. Write-ahead OrderIntent (all §10.1 fields) flushed before any broker call; `client_order_id` derived from `(decision_id, attempt)`; apply S1 gate findings — duplicate rejection or reconciliation fallback with operator confirm for ambiguous matches.
2. Global order gate: risk-reducing actions preempt entries; flatten/kill preempt everything.
3. Order state machine `created→…→filled|cancelled|rejected|expired|unknown`; partial fills recorded with filled/remaining qty; `partial_fill_policy` (`cancel_remainder` after 60s grace); positions reconciled from broker only.
4. Expiry: DAY TIF; marketable limits unfilled after `order_timeout_seconds` (300) cancelled + logged `expired`; `unknown` blocks that ticker's entries until reconciled, never blindly resubmitted.
5. Decision TTL (1800s; overnight ⇒ next open + grace) + revalidation at submission: TTL, still approved, `state_version` unchanged or target re-derived, quote within `max_adverse_move_pct` (1.5%) of `reference_price`; fail ⇒ abandon + log + optional fresh cycle.
6. Startup recovery: reconcile intents vs open orders + positions, mark orphans, queue stays locked until done; outside-session exits recorded as queued market-on-open.
7. Tests: crash-between-intent-and-submit replay, timeout⇒unknown, partial-fill policy, TTL abandonment.

**Demo boundary:** `kill -9` mid-order then restart reconciles with zero duplicate submissions; a stale decision is abandoned, not force-fit.

**Tech guidance:** broker is the authoritative fill ledger; the intent ledger records attempts only. "Unknown is a state, not a retry" — encode it in the state machine, not in retry logic. Consumes approved decisions and risk-action records (schemas from S3); builds in parallel with the orchestrator. Only `approved` state may create an order.

---

## Phase 4 — Decision plane, risk, operator, measurement

### S12 · Orchestrator, decision agents, critic loop, decision lifecycle, cost governor

**Covers:** §7, §8, §11, §12, §14 · **Blocked by:** S8, S9, S10

**Tasks**
1. Context builder: evidence, interpretations, features, portfolio snapshot, prior thesis, current risk level (read from store); embed effective-config hash + values; in-flight cycle validates against its start config.
2. `CycleRunner` implementation: orchestrator sequences news/macro + fundamental analysts (optional technical view) → research-and-decision agent → structured proposal; agents cannot place orders or edit config.
3. Critic on exposure-changing proposals (config scope): specific failure modes + contradictory evidence; targeted retrieval fills gaps; exactly one revision (proceed/change/hold); one-revision/one-repair/retry budgets enforced as legal state transitions.
4. Decision state machine persisted via S3: `proposed→criticized→revised→validated→risk_checked→approved→…`; hold/no-action/abstain terminate `abandoned` with reason; only `approved` hands off to S11.
5. Thesis log: append-only, `active`/`invalidated`/`superseded` lifecycle, invalidation records firing condition + evidence; invalidated-but-open flag; contradicting interpretations trigger review via S9.
6. Scheduled reviews (08:00/12:30/15:30 ET defaults) enqueue review cycles; cost governor: at 80% demote fast lane (S9 hook), restrict critic to large proposals, fan-out→1; at 100% no new cycles, exits continue.
7. Tests: full cycle with stub agents, critic-revision-once, budget transitions, decision reconstruction from config snapshot.

**Demo boundary:** a triggered cycle runs end-to-end to an approved decision or logged abstain, with full evidence trace, critic findings, and config snapshot.

**Tech guidance:** risk level is read as a store record (S3 schema), so this runs in parallel with S13 which writes it. Reuse S8's agent client; every role is a configured QCA agent with editable prompt/model. Portfolio-manager agent dispatch lives in S13 (it owns the threshold monitoring). Failed cycles never auto-requeue.

---

### S13 · Risk monitoring: observations, decay, trend validation, auto actions, portfolio manager

**Covers:** §9.2–9.5, §7 · **Blocked by:** S7, S10, S11, S8

**Tasks**
1. Risk observations appended with `provenance_key`; same-provenance repeats update `last_seen` only — never accumulate score.
2. Decay `s_p = max(severity)·0.5^(age/half_life)` (6h news / 24h structural), age-out after 4 half-lives, explicit resolution records; saturating aggregate `R = 1−Π(1−s_p)`, single-source cap 0.6.
3. Trend validation before any action: sustained ≥`risk_persist_minutes`, escalating across ≥3 windows with Δ≥0.2, or confirmed hard event ≥0.9; `spike_unconfirmed` ⇒ alert only.
4. Tiers observe (0.35) / reduce (0.60, sell 50%) / close (0.80) with hysteresis (<0.30 to de-escalate), 30-min cooldown, 6 reduces/3 closes per day; hard events + kill bypass caps with operator alert; freshness gate; outside-session close ⇒ queued MOO exit.
5. Auto actions authored by risk engine with provenance + trend evidence, submitted through S11's risk-priority gate; never blocked by pause/kill/loss-stop/stale data (queue instead); notify orchestrator/PM/operator; orchestrator advisory cycle cannot cancel or reverse.
6. Portfolio monitoring: drawdown-from-peak (2/5/10%) and day-P&L (±1.5/±3%) bands with re-arm hysteresis; snapshot + R to portfolio-manager agent (S8 client) which requests a cycle via S9 or logs a no-investigate reason; monitoring continues during halts.
7. Tests: one article re-read 5× ⇒ one provenance score, spike no-action, sustained reduce, exit never trapped behind a failed agent.

**Demo boundary:** simulated sustained news severity produces a 50% reduce with full provenance/trend trail; a single spike only alerts; deterministic exits work with all agents disabled.

**Tech guidance:** `provenance_key` construction follows the S3 frozen schema. The LLM-cannot-adjudicate-risk asymmetry is structural: orchestrator gets advisory cycles only, never a veto. This is the only component besides execution that can act without an LLM.

---

### S14 · Telegram notifications + operator controls + liveness

**Covers:** §13, §15 · **Blocked by:** S9, S11, S3

**Tasks**
1. Telegram notifications: trades, critical errors, risk stops, automatic risk actions (with provenance + trend state), cost-budget breaches; times shown as ET with suffix + operator local time.
2. Operator commands: pause (explicit variants: stop entries / cancel open orders / flatten), resume, flatten, kill; pause never silently implies liquidation.
3. flatten/kill cancel queued cycles (S9), mark pending decisions abandoned, and preempt the S11 order gate ahead of entries.
4. Heartbeat: alert if no cycle, ping, or risk evaluation completes within `liveness_alert_minutes` (60) during a session.
5. Event subscription from the store/decision log; tests for command semantics and priority preemption.

**Demo boundary:** operator flatten from Telegram exits all positions ahead of in-flight cycles; pause stops entries without liquidating; silence triggers a liveness alert.

**Tech guidance:** control state (paused/killed) is read by S9 dequeue and S11 order gate; risk-reducing exits must bypass pause per §9.4 — test that interaction explicitly. Operator surface only — no decision logic.

---

### S15 · Measurement: control arm, attribution, exposure, statistical discipline, digest

**Covers:** §16 · **Blocked by:** S4, S11, S3

**Tasks**
1. VirtualBook: buy-and-hold of same universe/capital/start date/fee model, priced from MooMoo quotes via the same code path as the live book, places no orders; optional SPY arm.
2. Per-decision counterfactual "keep what we had" attribution over the holding interval; aggregate per decision, role, and trigger lane.
3. Exposure accounting: time-in-cash, average position count, holding period, turnover, gross exposure.
4. Statistical discipline: no conclusion before `min_decisions` (100) / `min_trading_days` (60); strategy−control with confidence interval and plain width statement; pre-registered analysis-plan file written before results.
5. Weekly digest (Telegram + repo file): return vs control/SPY, decisions by lane/outcome, attribution leaders/laggards, token cost per decision, risk actions with triggers, best/worst 3 decisions with cited evidence.
6. Tests: identical-day control comparison, attribution on fixture decisions, digest generation.

**Demo boundary:** digest generated from fixture history shows strategy−control with CI and cost per decision; control arm never places an order.

**Tech guidance:** same quote code path as the live book is the point — it removes calendar/fill-assumption effects from the comparison. Cost per decision comes from S8's budget ledger via the decision log. Deterministic, entirely outside the decision path. Paper fills are optimistic (stated PRD limitation) — report frames results as an upper bound on edge.

---

### S16 · Evaluation harness for the two-stage workflow (evaluation-only)

**Covers:** §4 · **Blocked by:** S6, S8

**Tasks**
1. Human-labeled article set format + seed set covering negation, mixed signals, quoted statements, comparisons, irrelevant keywords, ambiguity.
2. Harness runs Laya alone, LLM alone, and combined; records article, gate decision, extraction, interpretation, labels, disagreements, failure reasons per item.
3. Metrics: gate precision AND recall, extraction keyword/entity/sentence quality, LLM override rate of misleading hints, abstention appropriateness, importance calibration vs later price/labeled outcomes.
4. Hard evaluation-only guard: no portfolio changes, proposals, or execution actions; trading loop never waits on harness results.
5. Report output + tests proving zero trading side effects.

**Demo boundary:** harness scores the seed set and reports gate precision/recall and override rate without touching any trading state.

**Tech guidance:** Laya determinism (S6) is what makes the with/without-hints comparison meaningful. A gate that admits everything must score as badly as one that admits nothing — measure both sides. Development tool, not a runtime gate; intentionally not a blocker for S17.

---

## Phase 5 — Convergence

### S17 · End-to-end integration, supervised runtime, failure injection, paper soak

**Covers:** §17.1, §14, §10.4 · **Blocked by:** S12, S13, S14, S15

**Tasks**
1. Single-instance lock (one order-submitting process); supervised local process with restart/reconnect; startup not "ready" until S11 reconciliation completes.
2. Wire all planes end-to-end: feeds → Laya → interpretation → triggers → cycle → validation → execution → decision log → Telegram → measurement.
3. Failure-injection suite: agent timeout, gateway drop mid-cycle, crash mid-order, stale data, budget exhaustion, invalid structured output — every failure logged, nothing silent.
4. Verify exits never trapped: disable all agents ⇒ hard drawdown exit, risk close, flatten, kill still function.
5. Unattended paper soak on the default universe through a full session; audit decision-log traceability (evidence → interpretation → article) and confirm S1 gate findings are applied.
6. Operator runbook: start/stop, OpenD re-auth, resume after kill switch, digest location.

**Demo boundary:** an unattended paper session completes with traceable decisions, survives injected failures, and alerts on liveness loss.

**Tech guidance:** the two planes have different availability (§17.1): cloud agent failures must degrade to abstain, gateway failures to no-new-entries — neither may trap an exit. Integration + hardening only — no new features.

---

## Coverage check

| PRD section | Story |
| --- | --- |
| §1 Data feeds | S4 (quotes), S5 (rest) |
| §2 Two-stage analysis | S6 (Stage 1), S8 (Stage 2) |
| §3 Evidence store | S3 |
| §4 Evaluation harness | S16 |
| §5 Shared state | S4 (PortfolioState), S7 (features) |
| §6 Decision triggers | S9 (score/lanes/queue), S11 (order gate) |
| §7 Agents | S8 (client + fan-out), S12 (decision roles), S13 (PM) |
| §8 Proposal + lifecycle | S3 (schemas), S10 (validation), S12 (lifecycle) |
| §9 Risk engine | S10 (§9.1), S13 (§9.2–9.5) |
| §10 Execution | S11 |
| §11 Thesis history | S12 |
| §12 Log, config snapshot, cost | S3 (log), S2 (snapshot), S8 (ledger), S12 (governor) |
| §13 Notifications + controls | S14 |
| §14 Failure behavior | S8/S12 (budgets), S13 (deterministic exits), S17 (injection) |
| §15 Time semantics | S2 |
| §16 Measurement | S15 |
| §17 Runtime/deployment | S1 (gates), S4 (gateway), S17 (supervision) |
| Configuration | S2 |
| Deferred (backtest, live) | out of scope; S3 bitemporal store keeps backtest addable |

## Assumptions to confirm

1. New app built as a subdirectory of `MilkTheCow/` (e.g. `moomoo-bot/`) in Python 3.12.
2. S1's OpenD verification can run on a host with the MooMoo desktop gateway installed and a paper account enabled.
3. `calibrain-harness/` is a separate project (Bybit perps) and is not reused.