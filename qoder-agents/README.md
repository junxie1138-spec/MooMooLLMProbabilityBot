# Qoder Cloud Agent package

This folder contains role skills, agent-output contracts, configuration templates, and offline fixtures aligned with the Python implementation. It is not a live-ready deployment; the live agent transport remains unconfigured.

## Runtime roles and skill names

Runtime dispatch uses the keys below, not the hyphenated skill names:

- `interpretation` → `interpretation-worker`: `interpret`, `repair`; bounded article/chunk interpretation only.
- `news_macro_analyst` → `news-macro-analyst`: `analyze`; supplied news and macro evidence.
- `fundamental_analyst` → `fundamental-analyst`: `analyze`; supplied fundamentals/filing text only.
- `portfolio_manager` → `portfolio-manager-v2`: `assess_threshold`, `risk_action`, `allocate`, `repair`; investigation judgment, risk-action acknowledgement, and the single in-loop allocation review. For `allocate`/`repair` it receives a candidate that already passed every deterministic gate and may only choose `no_trade`, or downsize/retain/upsize the deterministic target weight inside the hard envelope, and pick a calibrated horizon from the supplied allowed set.
- `portfolio_allocator` → `portfolio-allocator`: retired and disabled. The portfolio manager owns allocation; do not deploy or dispatch this role.
- `research_decision` → `research-decision`: `propose`, `revise`, `repair`; thesis and target-weight proposal.
- `critic` → `critic`: `critique`; one bounded challenge of applicable proposals.
- `technical_view` → `technical-view`: `analyze`; optional, disabled by default.

The QCA probability forecaster is retired. Directional probabilities are
computed deterministically from pooled prior-session bar distributions
(`src/moomoo_bot/probability/estimator.py` and `directional.py`). The portfolio
manager cannot pick a ticker or side, compute or change a probability, change a
price or quantity, override a failed gate, or add exposure beyond the
deterministic envelope. Invalid or failed allocation output rejects the entry;
it never falls back to an unreviewed buy. Historical `forecast`/`forecast_label`
records remain readable for offline review, but the forecaster role is not
registered and cannot be dispatched by the runtime.

## Runtime ownership and validation

The Python application owns evidence retrieval, context construction, fan-out, timeouts, retries, token budgets, repair/revision allowances, risk, persistence, and execution. Workers return structured JSON and must not receive broker credentials or unrestricted shell/file tools.

Analyst outputs are validated in the application against their role schema, cycle ticker, and IDs actually supplied in context before use. The critic and research revision receive `analyst_outputs` alongside the proposal/evidence context. Interpretation and proposals continue through their native Python validators; do not assume every packaged JSON Schema is strictly applied to every runtime result. These contracts describe agent output, not application-stamped persisted records.

Portfolio-manager allocation output is validated strictly before it can affect an entry: schema shape, `size_action` consistency with `target_weight` against the deterministic `requested_weight`, ticker/side echo when supplied, cited evidence IDs restricted to records actually supplied, target weight inside the hard envelope, and horizon membership in the calibrated allowed set with a deadline that still fits the session close and contest cutoff. One repair is allowed; timeout, transport error, malformed JSON or a failed repair rejects the candidate and records the reason. The allocation contract handles both long and short candidates, but a short is dispatched only when shorts are enabled with a positive borrow rate and verified capability; otherwise it is rejected before dispatch. The entry decision links the accepted allocation record by `allocation_id`, so a changed weight without an accepted allocation is invalid. An allocation record describes the review-time quote; the superseding entry decision is authoritative for the final status, authorized quantity and horizon.

Prefer interpretation `relevant` as a continuous number in `[0,1]`; both the schema and native validator also accept legacy boolean shorthand. `event_time` is optional string/null: emit a supported ISO-8601 UTC event/published timestamp, otherwise omit or use null. The native `parse_utc` rejects naive/date-only values, accepts timezone-aware offsets, and normalizes parsed times to UTC. Never substitute receipt/decision time. The application supplies ticker/source links; omit them from interpretation output.

Proposal workers should omit `reference_price` or return null. The schema also permits a positive advisory value, but the application discards the worker value and stamps its trusted pinned price. `target_weight` is final equity weight, capped by `context.config.values.risk.max_position_pct` (`ConfigSnapshot.as_dict()` embeds `hash` and `values`). A buy must increase current weight; a sell must decrease it. Leaderboard-entry buy weights are overridden by deterministic application sizing.

Threshold context contains `portfolio`, `risk_level`, `threshold_event`, and `candidate_tickers`. Investigations must choose a candidate; unknown tickers are rejected, never replaced by an arbitrary fallback. With no investigation, `ticker: "portfolio"` is allowed. Threshold `trigger_type` is `drawdown`, `day_pnl_up`, or `day_pnl_down`. Risk-action notices use nested `context.risk_action`; their acknowledgement is ignored and has no validated output schema, so it is not a threshold assessment. Threshold contexts supply no evidence IDs; use empty citation lists.

News, fundamental, and technical contracts have no `abstain` field: explain insufficient evidence in their existing text fields and use confidence `0` when no conclusion is supported. News uses `material_events` with `event`, `direction`, and `evidence_ids`, plus `macro_backdrop`. Fundamentals use `financial_health.assessment` and positive/negative `factor` objects. Technical output uses `trend`, `vwap_read`, `momentum_read`, and `evidence_ids`; when features are insufficient, `sideways` is a required-field placeholder, not a signal. Cite `features_id` when present; the inline quote has no persistent ID. Filing-content claims require actual supplied filing text; no separate XBRL/companyfacts feed is implemented. Critic contradictions are objects with `description` and `evidence_ids`.

## Package contents and configuration

- `*/SKILL.md`: separate role skills, with hyphenated skill names.
- `contracts/*.schema.json`: nine agent-output reference contracts.
- `agent-configs/worker-agent.template.json`: read-only worker template with numeric skill version `1` and model `default`.
- `agent-configs/environment.json`: shared minimal Cloud Environment template.
- `agent-configs/role-agent-matrix.yaml`: runtime role-to-skill/task reference.
- `agent-configs/registry.yaml`: pasteable `agents` mapping for `config/config.yaml`, not a separate registry consumed at runtime. Merge it into the existing mapping rather than adding a duplicate YAML key.
- `dist/qca-agent-skills.zip`: upload bundle holding one `.zip` per skill (the ten role folders, including the retired `portfolio-allocator` archive that must stay undeployed). `dist/qoder-agents-package.zip` is the full tree package; `dist/*.zip` also carry the earlier individual skill archives.
- `fixtures/*.json`: synthetic output-shape and adversarial examples, not factual market claims. Supply matching evidence for `e1` and a feature record `f1` when testing. The interpretation example requires the exact article sentence: "Datacenter revenue beat consensus; guidance raised on the same call." Threshold examples have no evidence citations.

Before any later manual integration, replace template skill IDs, null agent IDs, and `default` model with tested IDs/model, and pin the tested numeric skill/agent versions. Agent IDs and versions belong in ordinary configuration metadata, not secrets. Credentials remain in separate secrets and must not enter worker context; do not upload credentials, account identifiers, `config/secrets.yaml`, or the database.

No upload or deployment is performed by this package update. If packaging later, preserve each skill's top-level directory; retain the original archive unchanged.

## Required application integration

`AgentTransport.dispatch(role, task, context, timeout)` must return `(structured_result_dict, integer_tokens_used)`, not JSON alone, and raise `AgentError` on failure. `QcaClient` debits token usage and returns the structured result to callers. The default `UnconfiguredTransport` raises `AgentError`; a live adapter still needs to resolve configured agent IDs/versions, use the shared Environment and Session, send the task, collect/parse the result, and report integer token usage. Qoder is not the source of truth for evidence or state. Offline fixtures do not demonstrate live readiness.
