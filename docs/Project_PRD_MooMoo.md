# Project PRD — LLM Paper Trading Bot (US Equities · MooMoo)

**Version:** 1.1 · **Supersedes:** v1.0 · **Archived original:** `Project_PRD_MooMoo.v1.0.md`

> **Historical design, not the current program description.** The
> [v2 probability PRD](PRD_Probability_Order_Placement_v2.md) supersedes this
> document's discretionary entry/sizing and holding-period design. The current
> system keeps the leaderboard as a screen, uses LLM outcome forecasts with
> deterministic policy/sizing, and manages bracket exits. It connects through
> the MooMoo MCP proxy, not local OpenD, with a $100k initial challenge stake.
> See the [current README and pipeline](../README.md) and
> [operator runbook](runbook.md) for shipped defaults and limitations. The
> original requirements below are retained for historical context.

## Project brief

A simple automated paper-trading program for US equities. LLM agents running on **Qoder Cloud Agents** do the research and investment judgment. A thin deterministic application collects data, dispatches agents, validates proposals, enforces basic risk limits, places orders in a **MooMoo paper trading account**, and logs everything.

The application is a skeleton: agents do the work — research, analysis, and decisions. Application code owns only the plumbing and the guardrails. No routine human intervention is needed for individual trading decisions.

Everything is built to be easy to change: plain configuration files, simple schemas, no frozen business contracts, no approval ceremonies. Wherever deterministic logic is efficient and reliable, use it; judgment belongs to the LLM.

Only trading results are shared publicly. Raw feed data, agent research, and internal analysis stay private. (See §17.3 for what "private" actually means once data leaves the host.)

### Edge thesis

> An LLM can combine financial and market evidence into investment decisions that outperform simpler approaches under comparable risk constraints.

This is a hypothesis to test. The system logs the LLM's evidence-backed thesis for every decision so results can be reviewed against simpler approaches (e.g., buy-and-hold of the same universe or an index benchmark). §16 defines the measurement architecture that makes this test meaningful.

## Trading scope

| Setting | Value |
| --- | --- |
| Market | US equities (NYSE, Nasdaq) |
| Execution | MooMoo paper trading account via MooMoo OpenAPI (OpenD gateway). Paper only — no real money, no other venues. |
| Universe | Configurable tickers; default NVDA, AMD, GOOGL, MU, TSLA. Add or remove tickers in config at any time. |
| Capital | Paper account balance (default $10,000 simulated). MooMoo's paper account owns cash, positions, and fills. |
| Direction | Long-only. Cash is the only defensive instrument. |
| Decision frequency | Event-driven: prioritised findings from the interpretation workflow (§6), portfolio threshold moves, plus scheduled position reviews |
| Holding period | The agent's choice per position; no mandated holding clock |
| Market hours | US market state (open, closed, holidays, half-days) read from MooMoo, with a local calendar as verified fallback. All session logic is Eastern Time (§15). |
| Clock / timezone | All session and calendar logic: `America/New_York`. All stored timestamps: UTC (§15). |
| Order types | Market and marketable limit, regular session only by default. Fractional shares only if the broker supports them for paper. |

All values live in plain config and can be edited at any time. Changes take effect on the next decision cycle, and every decision records the exact config it used (§12).

## Pipeline

```mermaid
flowchart TD
    F["Feeds: quotes, filings, earnings, news, macro, X, Reddit"] --> S["Evidence store (append-only, bitemporal)"]
    S --> LA["Stage 1: Laya admission gate + retrieval index"]
    LA -->|admitted| INT["Stage 2: interpretation workers, bounded fan-out"]
    LA -->|not admitted: stored, no LLM| S
    INT --> S
    M["MooMoo OpenD: quotes, orders, positions, fills"] --> PS["Portfolio state - single owner"]
    PS --> FE["Feature engine"]
    PS --> RKS["Risk engine + risk observation store"]
    FE --> S
    S --> SC["Priority score - deterministic"]
    SC -->|fast lane: hard event or high score| Q["Serialized decision queue, per ticker"]
    SC -->|slow lane: settle window| Q
    RKS -->|auto reduce or close| EX
    RKS -->|risk event, advisory| ORC
    Q --> ORC["Orchestrator"]
    ORC --> RD["Research and decision agents"]
    S --> RD
    RD --> CR["Critic + targeted retrieval"]
    CR -->|one revision| RD
    RD --> V["Proposal validation and risk checks"]
    PS --> V
    RKS --> V
    V -->|approved| EX["Execution: intent ledger, then MooMoo paper"]
    V -->|rejected or abstain| LOG["Decision log"]
    EX --> LOG
    LOG --> N["Telegram"]
    LOG --> MS["Measurement: control arm, attribution, cost"]
```

## Components

### 1. Data feeds

Deterministic ingestion connectors collect and timestamp:

- price and volume (MooMoo quotes);
- company filings;
- earnings releases;
- news;
- macroeconomic data;
- social posts from **X** and **Reddit** mentioning configured tickers.

Each item records its timestamp, source, affected ticker(s), raw content, and normalized content. Repeated items are deduplicated. Items land in the evidence store (§3), which agents and the analysis workflow read from.

X and Reddit are configurable, optional inputs. **API details for these feeds are not necessary to run the program** — endpoints, credentials, and rate limits are implementation concerns; the program runs with whichever feeds are enabled, and missing social data never blocks trading.

Feed items carry structured metadata where the source provides it — notably `event_type` (filing, earnings, guidance, macro print, halt, corporate action, news, social) and `is_official` (primary-source vs. commentary). §6 uses this metadata to route items without asking an LLM.

### 2. Two-stage article analysis

#### Stage 1 — Laya is an admission gate and an index, not prompt decoration

Laya is a small, fully local, deterministic keyword/entity extractor. It has exactly two jobs, and both are outside the LLM:

**Job A — admission control.** Decide whether an item is worth an LLM call at all. An item is admitted when it clears a deterministic gate: at least one configured entity match, plus either a category keyword hit or a high-reliability source. Items that fail the gate are still stored as raw evidence (§3) and remain retrievable, but never consume an interpretation call. This is the only thing that makes Stage 2 affordable at feed volumes.

**Job B — retrieval index.** Build the deterministic index over stored evidence: entities, keywords, topic signals, source, ticker, time. Targeted evidence retrieval (§7) queries this index. Without it, "agents read evidence from the store" is an undefined capability.

For an admitted item, Laya also emits extraction output that is passed to Stage 2 as **hints**: title, relevant entities, keywords, topic signals, matched sentences, nearby context. Hints are suggestions. Stage 2 may agree with, correct, or ignore them, and the evaluation harness (§4) measures how often it does.

Laya makes no sentiment, relevance, priority, or trading decisions. It is deterministic and replayable: the same input yields the same output, which is what makes the harness comparison meaningful.

Gate failures are monitored: if a configured ticker is admitted zero items for `laya_escalation_hours` (default 8) while its feeds were active, that is logged as a coverage warning, not silently ignored. A mis-tuned gate should be visible, not look like a quiet market.

#### Stage 2 — the LLM interprets the evidence

The LLM receives the bounded article plus Laya's hints and returns a structured interpretation:

| Field | Meaning |
| --- | --- |
| `relevant` | Is this item relevant to this instrument? |
| `sentiment` | Directional read toward the instrument: bullish / bearish / neutral. |
| `category` | earnings, guidance, product, macro, legal, personnel, commentary, other. |
| `thesis_impact` | supports / contradicts / no_effect on the active thesis, if one exists. |
| `importance` | 0–1. How much this changes the outlook for the instrument. Not the same as relevance: a highly relevant but already-known fact is low importance. |
| `supporting_evidence` | Quoted sentences or spans from the article. |
| `uncertainty` | 0–1. |
| `abstain` | The item should not influence any decision. |
| `reasoning_summary` | One short paragraph, logged and shown to later agents. |

`importance` is the LLM's judgment. `novelty`, `source_reliability`, and `category_weight` are computed deterministically (§6) and kept separate, so a miscalibrated LLM cannot inflate its own priority by claiming novelty it cannot observe.

Laya's extraction and the LLM's interpretation are appended to the evidence store (§3), linked to the source item. Social posts from X and Reddit go through the same two-stage workflow, and carry a lower `source_reliability` by config.

**Length handling.** "Bounded article" is enforced, not assumed. Items within `interpret_max_tokens` (default 4,000) are sent whole. Longer items — 10-K/10-Q, long features, transcripts — are split on paragraph boundaries and interpreted per chunk, then merged by a separate deterministic reduce step into one interpretation whose `supporting_evidence` cites chunk offsets. Nothing is silently truncated, because a truncated filing is worse than no filing: it looks like complete evidence.

### 3. Evidence store

A single append-only store that receives:

- raw feed items (§1);
- Laya extractions and LLM interpretations (§2);
- feature snapshots from the deterministic feature engine (§5);
- risk observations from the risk engine (§9);
- decision records and their state transitions (§8, §12).

**Record envelope.** Every record has an ID, a type, `recorded_at` (when we learned it), `effective_at` (when it happened, per the source), producer, schema version, and explicit links: interpretation → extraction → source item; feature snapshot → inputs and timestamp; risk observation → evidence IDs and provenance key. Proposal and decision records cite evidence IDs, so any decision traces back through the interpretation to the original article or data point.

**Two clocks, on purpose.** `recorded_at` vs. `effective_at` is what makes point-in-time reconstruction and the deferred backtest (see Deferred / out of scope) possible later. Retro-fitting this is a migration, so it is specified now. Storage is UTC for both (§15).

**Nothing overwrites history.** Corrections append a new record carrying `supersedes: <id>`, and readers resolve to the latest non-superseded record of a given kind for a given subject. Without that rule, a correction would re-trigger a decision on the same article and double-count the same risk in §9.

**Retrieval contract.** Agents do not scan the store; they query it through tools:

- `search_evidence(ticker, entity?, keyword?, category?, since?, until?, limit)`
- `get_evidence(ids)`
- `evidence_for_thesis(thesis_id)`
- `similar_evidence(id, limit)` — near-duplicate detection via the Laya index

Every retrieval returns records with their IDs and `effective_at`, so citations are verifiable. Proposal validation checks that cited IDs (a) exist, (b) are not superseded, (c) reference the proposal's ticker or a ticker-correlated macro item, and (d) were recorded before the decision started. "Valid ID" is not the same as "relevant evidence," and the validator only claims the former.

### 4. Evaluation harness (evaluation-only)

A small harness evaluates the two-stage workflow against a small human-labeled article set. It evaluates both stages separately and together, and measures whether:

- Laya's gate admits the right items, and its extraction captures the correct keywords, entities, sentences, and context (precision *and* recall — a gate that admits everything scores as badly as one that admits nothing);
- the LLM correctly interprets the article using both the source and Laya's hints;
- the LLM overrides misleading or incomplete Laya output at the expected rate;
- the combined result handles negation, mixed signals, quoted statements, comparisons, and irrelevant keywords;
- the system abstains appropriately when the evidence is ambiguous;
- `importance` is calibrated — items the LLM called important should later look important in price or in the labeled set.

For each article it records: the article, Laya's extraction and gate decision, the LLM's interpretation, the final combined result, human labels, disagreements, and failure reasons.

The harness is evaluation-only: it must not create portfolio changes, trade proposals, or execution actions. It is a development tool, not a runtime gate — the trading loop never waits on harness results.

### 5. Shared state

#### 5.1 Portfolio state (single owner)

One component, `PortfolioState`, is the only thing in the system that queries MooMoo for cash, positions, orders, and equity. Everyone else reads its snapshots.

- Each snapshot carries `as_of`, `state_version` (monotonic), and a freshness flag.
- Consumers receive a snapshot; they never hold a broker client. The feature engine, risk engine, validator, and agent context builder all read the same numbers in the same cycle.
- The broker remains authoritative for fills and positions. Snapshots are a cache with an explicit freshness contract, not a ledger.
- A snapshot older than `state_stale_seconds` (default 60) blocks new entries and is surfaced as a data-staleness condition, not treated as a normal value.

This removes the v1.0 duplication where both the feature engine (§5) and the risk engine (§9) independently tracked cash and positions.

#### 5.2 Feature engine

Deterministic, non-LLM, reading only from `PortfolioState` and the quote feed. It calculates verified values so agents never compute numbers themselves:

- returns, moving averages, volatility, momentum;
- volume changes;
- current positions, available cash, portfolio exposure (from `PortfolioState`).

Two additions that the risk engine depends on:

- **Corporate-action adjustment.** Prices and volumes are split/dividend adjusted before any feature is computed. An unadjusted NVDA split would corrupt every moving average and could trip the drawdown kill switch for no reason. Adjustment data is fetched and cached deterministically; if it is unavailable, affected features are marked degraded rather than computed raw.
- **Session-aware windows.** Returns and volatility are computed over regular-session bars in Eastern Time (§15), not over wall-clock deltas that silently include overnight and weekend gaps.

Feature snapshots are appended to the evidence store (§3) with their timestamp and inputs.

### 6. Decision triggers

Three deterministic inputs drive decision cycles. None of them decide *what* to do.

#### 6.1 Priority score

v1.0 had no score. It had per-item labels — relevance, sentiment, uncertainty — that were never combined, so nothing could rank one incoming item against another or decide "this can wait." That is the gap the fast/slow lane split needs.

For each interpretation, the trigger layer computes a priority score in `[0, 1]`:

```
priority = clamp01(
    w_relevance * relevant
  + w_importance * importance
  + w_category * category_weight[category]
  + w_source   * source_reliability[source]
  + w_novelty  * novelty
  - w_uncertainty * uncertainty
)
```

- `importance` comes from the LLM (§2); everything else is deterministic.
- `category_weight` and `source_reliability` are config tables. A 10-Q and a Reddit post are not the same event.
- `novelty = 1 - max_similarity(this item, existing items in the same story cluster)`. A wire story reprinted by fifteen outlets scores near zero after the first copy.
- Weights, thresholds, and tables are plain config. The score's components are logged with every trigger so a surprising decision can be explained after the fact.

#### 6.2 Two lanes

**Fast lane — immediate cycle.** Reserved for events where waiting is itself a decision:

- deterministic hard events, identified from feed metadata with no LLM: new SEC filing on a relevant ticker, earnings release, guidance revision, trading halt, corporate action, open gap beyond `gap_alert_pct`;
- interpretations with `priority ≥ priority_immediate` (default 0.75).

**Slow lane — buffered cycle.** Everything else enters a per-ticker buffer and fires once at the end of a settle window:

- `news_settle_seconds` default 900 (15 min), extended up to `news_settle_max_seconds` default 3,600 if new linked items keep arriving, so a breaking story cannot starve indefinitely;
- interpretations below `priority_floor` (default 0.25) are stored and never fire a cycle. This is the mechanism that keeps routine noise from costing money and tokens.

The design rule: **new information does not become an order on arrival.** It becomes an order when it is important enough to be worth acting on immediately, or when it has settled enough that acting is informed. Both are deterministic and configurable.

#### 6.3 Story clustering and coalescing

The cooldown in v1.0 assumed "the same event" was identifiable. It is not, by exact dedupe alone — one Reuters story syndicated across fifteen outlets produces fifteen different items and, at v1.0, up to fifteen cycles.

Clustering runs before triggers, deterministically:

- cluster key = ticker set + 5-word-shingle Jaccard similarity of title-plus-lede ≥ `cluster_similarity` (default 0.6), within a rolling `cluster_window_hours` (default 12);
- near-duplicates join an existing cluster and add evidence without creating a new trigger;
- `novelty` (§6.1) is derived from cluster membership, which is why it needs no model.

Coalescing then happens at two levels: within the buffer (all items in a cluster collapse into one pending cycle) and at the queue (§6.4), where a trigger arriving for a ticker with a queued or running cycle merges into that cycle's input set instead of creating a second one.

#### 6.4 Serialized decision queue

- One FIFO queue per ticker. At most one cycle per ticker, ever, in flight. No two cycles can read the same portfolio state and both size off it.
- Global concurrency cap `max_concurrent_cycles` (default 2), so a macro event hitting five tickers cannot fan out into twenty simultaneous LLM pipelines.
- A queued cycle's inputs are re-read at dequeue, not at enqueue: evidence that arrived while waiting is included, and evidence that has been superseded is dropped.
- Evidence written *by* a cycle (critic-driven retrieval, §7) is tagged with its originating `cycle_id` and never fires a trigger. Otherwise a critic's own research can spawn a competing cycle against the position it is reviewing.
- A single global order gate serialises order submission with two priorities: risk-reducing actions (§9.4) preempt entries, and `flatten` / `kill` preempt everything.

### 7. Agents (Qoder Cloud Agents)

Each role is a configured Qoder Cloud Agent with an editable prompt, a selected model, and permitted tools. The application dispatches a task with context (evidence, interpretations, features, portfolio state, prior thesis, current risk level), collects the structured result, and validates it before use.

Roles:

- **Orchestrator** — coordinates each decision cycle: which research steps run, in what order. It cannot place orders.
- **News and macro analyst** — interprets news, filings, and macro events; cites evidence IDs.
- **Fundamental analyst** — reviews earnings, valuation, guidance, and financial health.
- **Technical view (optional)** — deterministic features plus optional LLM interpretation of price/volume conditions.
- **Portfolio manager** — receives portfolio snapshots from the portfolio and risk engine whenever the portfolio crosses a configured threshold (up or down). It judges whether an investigation is needed (drawdown cause, concentration, thesis drift, rebalancing opportunity) and, if so, requests a research-and-decision cycle. It cannot place orders; anything it proposes goes through the normal proposal and risk path. Its decision *not* to investigate is logged with a reason, so quiet periods are inspectable.
- **Research-and-decision agent** — synthesizes analyst output into an evidence-backed thesis and a structured trade proposal. It also performs the single revision after critic review.
- **Critic** — challenges exposure-changing proposals (configurable: all, or only large ones). It identifies specific failure modes, contradictory evidence, missing assumptions, and evidence that would materially change the decision. Gaps it identifies are filled by **targeted evidence retrieval** from the evidence store and feeds, after which the research-and-decision agent revises the proposal **once**. The revision may proceed, change, or become hold/no-action. One critic pass and one revision — no loops.

Agents read evidence and portfolio facts through application-provided context and tools. They cannot place orders directly, change risk settings, or edit configuration.

**Bounded delegation.** The interpretation stage (§2) is where volume lands, so it is the one stage allowed to fan out: when the enrichment queue exceeds `enrich_backlog_threshold` (default 20 items) or a macro item affects three or more tickers, the interpretation agent may spawn subagents to divide the batch.

Bounds are non-negotiable and enforced by the application, not by the prompt:

- max `enrich_fanout` children (default 4), depth 1 — children cannot spawn;
- each child gets a fixed evidence budget and a hard timeout;
- a per-batch token budget, debited from the same daily budget as everything else (§12);
- children may interpret only. They cannot propose, act, write config, or trigger cycles; their outputs are interpretation records tagged to the parent batch.

Decisions are never parallelised. Interpretation scales with news volume; the portfolio does not.

### 8. Structured trade proposal and decision lifecycle

#### 8.1 Proposal

Every decision produces a simple structured proposal:

| Field | Meaning |
| --- | --- |
| `action` | buy / sell / hold / no-action |
| `ticker` | The instrument. |
| `target_weight` | Desired **target** weight of the position as a fraction of portfolio equity, `0.0`–`max_position_pct`. |
| `thesis` | Evidence-backed reasoning with supporting evidence IDs. |
| `invalidation` | What would change the view. |
| `horizon` | Intended holding period, chosen freely by the agent. |
| `confidence` | 0–1, logged for calibration analysis. |

**Target weight, not delta.** v1.0 said "target size (shares or % of portfolio)," which is ambiguous, and the ambiguity is a correctness bug: as a delta it double-buys if the same proposal is applied twice (retries, restarts, revised cycles), and as a target it disagrees with the field's own name. Target weight makes every proposal idempotent, lets a partial fill be completed or abandoned knowingly, and lets the deterministic layer compute the order — including a sell when the target is below the current position — without asking the LLM to do arithmetic it cannot verify.

The schema is defined in one editable place. Deterministic validation checks the schema, evidence references, and that `target_weight` is reachable given position, cash, and minimum trade size. Invalid output gets one repair attempt, then the cycle abstains.

#### 8.2 Decision record and state machine

A decision is an object with a lifecycle, not a stream of log lines that must be reinterpreted on restart:

```
proposed → criticized → revised → validated → risk_checked
        → approved → submitted → accepted → partially_filled → filled
        → rejected | expired | abandoned | unknown
```

- Each transition appends a log entry with the actor, timestamp, and reason; the current state is materialised from those transitions.
- `approved` is the only state from which an order may be created, and approval expires (§10.3).
- A decision that ends in `hold`, `no-action`, or abstain terminates as `abandoned` with a recorded reason — logged alongside trades, not omitted.
- The one-revision rule, the one-repair rule, and retry budgets (§14) are enforced as legal transitions, not by prompt instruction.

### 9. Portfolio and risk engine

Deterministic and the only component that can both block *and* act. All values are plain config, editable at any time.

#### 9.1 Pre-trade checks

Before any order:

- maximum position size (% of portfolio);
- **factor concentration**: combined weight per configured sector/factor group (default: semis & AI hardware; mega-cap tech) capped at `max_factor_pct` (default 40%). The default universe is four semis/AI names plus a capex-sentiment proxy, so per-name caps alone describe a portfolio that is effectively one bet;
- long-only enforcement (no short orders);
- sufficient buying power for buys, including sells that must fill first to fund them (such a sequence is either submitted as a funded pair or rejected with a reason — never silently dropped);
- daily loss stop — pause new entries beyond a configured daily loss (measured from previous session close, §15);
- max drawdown kill switch — halt new entries on breach; operator resumes;
- stale or missing market data blocks the affected order;
- minimum trade size, so rounding to whole shares cannot generate a stream of meaningless 1-share orders.

#### 9.2 Risk observation store

The risk engine records what it sees, not just what it did. Every risk condition becomes an appended observation:

| Field | Meaning |
| --- | --- |
| `id`, `as_of` | Identity and time. |
| `ticker`, `scope` | Instrument, or `portfolio`. |
| `risk_type` | price_drawdown, volume_anomaly, news_severity, thesis_contradiction, concentration, data_staleness, execution_deviation, cost_overrun. |
| `provenance_key` | Identity of *what caused it* — e.g. `(NVDA, news_severity, cluster:abc123)`, `(portfolio, concentration, factor:semis)`. |
| `severity` | 0–1, deterministic from the triggering fact. |
| `evidence_ids` | What it is based on. |
| `trend_state` | Computed at evaluation time (§9.3). |

The store is append-only and part of the same physical store as the evidence (§3), separate record type. It is readable by the orchestrator and the portfolio manager, so "why did the system cut this position" is answered by records, not by inference.

**Same-provenance warnings do not accumulate.** Observations sharing a `provenance_key` are deduplicated for scoring: the second and subsequent observations of the same provenance update `last_seen` and do not add score. This is the direct fix for the failure mode where one bearish article, re-read by five agents over an hour, looks like five independent warnings and forces an early exit.

#### 9.3 Risk level, decay, and trend

Per provenance, a decaying score: `s_p = max(severity) * 0.5 ^ (age / half_life)`, with `half_life` per risk type (default 6 h for news-driven, 24 h for structural like concentration or thesis drift). Observations past `risk_retention_half_lives` (default 4) age out entirely. A resolved condition can also be explicitly closed by appending a resolution record.

Aggregate per ticker: `R = 1 − Π(1 − s_p)` — a saturating combination, so many small risks stack sublinearly and `R` never exceeds 1. Per-provenance scores are capped at `risk_single_cap` (default 0.6), so no single source can unilaterally force an action.

**Trend validation.** A level is not a trend, and a single spike must not close a position. Before any automatic action, the engine requires one of:

- **sustained** — `R` above the action threshold continuously for `risk_persist_minutes` (default 30), evaluated on each monitoring tick;
- **escalating** — `R` rose across at least `risk_escalation_windows` (default 3) consecutive evaluation windows with a net increase of at least `risk_escalation_delta` (default 0.2);
- **confirmed hard event** — a single deterministic event of `severity ≥ 0.9` (halt, fraud disclosure, guidance withdrawal).

A spike that crosses a threshold and falls back is recorded as `trend_state: spike_unconfirmed` and produces an alert, not an action. This is what stops a single article, or a single noisy quote, from liquidating a position.

#### 9.4 Automatic actions

Three tiers, hysteresis, and a hard cap:

| Tier | Condition | Action |
| --- | --- | --- |
| observe | `R ≥ 0.35` | Alert and log. No order. Inform the orchestrator. |
| reduce | `R ≥ 0.60` **and** trend confirmed (sustained ≥ `risk_persist_minutes` or escalating) | Sell `risk_reduce_fraction` (default 50%) of the position. |
| close | `R ≥ 0.80` **and** (sustained ≥ `risk_persist_minutes_close`, default 60, **or** escalating, **or** confirmed hard event) | Exit the position. |

- **Hysteresis**: de-escalation requires `R` to fall below 0.30 before the tier drops a level; automatic actions are rate-limited to `risk_action_cooldown_minutes` (default 30) per ticker, `max_auto_actions_per_day` (default 6) for reduces, and `max_auto_closes_per_day` (default 3). A confirmed hard event (severity ≥ 0.9) and the kill-switch exit bypass these caps and alert the operator instead of being suppressed.
- **Freshness gate**: an automatic action requires a fresh quote and a fresh portfolio snapshot. If data is stale, the engine stays at alert (or queues an exit for the next session open) rather than acting on numbers it cannot trust.
- **Market state**: outside regular session, `close` becomes a queued market-on-open exit, logged with that intent.
- **Authorship**: automatic actions bypass the agent path entirely and are recorded as authored by the risk engine, with the provenance keys and trend evidence that justified them.
- **Notification**: every automatic action informs the orchestrator, the portfolio manager, and the operator (Telegram). The orchestrator may run an advisory cycle — thesis review, counter-evidence — but **cannot cancel or reverse** a risk action. Adjudication of the risk engine is not a role an LLM can play; that asymmetry is the point.
- **Risk-reducing exits are never blocked** by pause, kill switch, or loss stop — halting new entries and refusing to exit are different postures. Stale data does not cancel an exit either: the decision is recorded, and the order queues until a fresh quote exists (or submits at the next session open).

#### 9.5 Portfolio monitoring

Tracks equity, positions, and P&L from `PortfolioState`. Whenever the portfolio moves past a configured threshold — up or down — it sends a snapshot to the portfolio manager agent (§7), which decides whether to investigate.

Thresholds are defined against a reference, with hysteresis, or they will fire on noise: drawdown-from-peak (default 2%, 5%, 10% bands) and day-P&L-from-prior-close (default ±1.5%, ±3%), each requiring a re-arm margin before firing again. `R` is attached to every snapshot, so the portfolio manager sees what the risk engine already thinks.

Monitoring continues during halts; risk-reducing exits are never blocked.

### 10. Execution (MooMoo paper)

- Orders are placed through MooMoo OpenAPI against the paper account (market or marketable limit orders).
- MooMoo's paper system handles fills, positions, cash, and fees. The program does not simulate fills and keeps no *authoritative* fill ledger — the broker is the ledger.
- The program does record what it *attempted* (§10.1), and records fills in the decision log by querying the broker.

#### 10.1 Intent ledger and duplicate prevention

v1.0 said "use client order IDs to avoid duplicates" and "keeps no separate execution ledger." Those two cannot both hold: if the broker is the only record and a request times out, there is nothing on this side to reconcile against.

- **Write-ahead intent.** Before every order call, append an `OrderIntent` record — `intent_id`, `decision_id`, ticker, side, quantity, order type, limit price, `client_order_id`, `portfolio_state_version`, `reference_price`, `expires_at`, `attempt` — and flush it. Only then call the broker.
- **Deterministic client order ID.** `client_order_id` is derived from `(decision_id, attempt)`, never random, so a retry after a crash is recognisably the same order.
- **Build-time gate.** Whether MooMoo's paper environment persists and echoes client order IDs, and whether it rejects duplicates, is **verified before the execution section is frozen** (§17.2). If it does not, duplicate prevention falls back to intent-ledger reconciliation: query open orders and positions, match on `(ticker, side, qty, price, time window)`, and require operator confirmation before resubmitting anything ambiguous.
- **Unknown is a state, not a retry.** An order whose status cannot be determined is marked `unknown` and blocks new entries for that ticker until reconciled. It is never blindly resubmitted.

#### 10.2 Order lifecycle

Every order moves through an explicit state machine: `created → submitted → accepted → partially_filled → filled | cancelled | rejected | expired | unknown`.

- **Partial fills** are recorded with `filled_qty` and `remaining_qty`. The remainder is either left as a tracked open order with an expiry or cancelled and logged; which one is config (`partial_fill_policy`, default `cancel_remainder` after `partial_fill_grace_seconds`, 60). The position is always reconciled from the broker, never from `requested_qty`.
- **Order expiry.** `time_in_force` default DAY. Marketable-limit orders that do not fill within `order_timeout_seconds` (default 300) are cancelled and logged as `expired`. No order is allowed to sit indefinitely with unknown intent.
- **Adjustment to target.** Deviation between filled and target weight is recorded on the decision. It is not silently re-traded within the same cycle; a later cycle may close the gap.

#### 10.3 Decision TTL and revalidation at submission

A decision made at 03:00 on pre-market news is not valid at 09:30 if the price has moved through it. v1.0 checked data staleness but never decision staleness.

- Each approved decision carries `expires_at` = approval time + `decision_ttl_seconds` (default 1,800; overnight-approved decisions carry the next session open plus a short grace).
- At submission, the order is revalidated: still within TTL, still approved, `portfolio_state_version` unchanged (or the target re-derived from the new state), and the current quote within `max_adverse_move_pct` (default 1.5%) of the decision's `reference_price`.
- Failing revalidation abandons the order, logs the reason, and — if the thesis still appears valid — requeues a fresh cycle rather than force-fitting the stale decision.

#### 10.4 Recovery

On restart: query open orders and positions first, reconcile the intent ledger against both, mark orphans, and only then accept new work. Startup is not "ready" until reconciliation completes; the serialized queue does not dequeue until it does. Check market state before expecting fills; queued orders outside market hours are recorded as such.

### 11. Thesis history and position monitoring

- Each entry records a thesis (ID, supporting evidence, assumptions, invalidation conditions) in an append-only log. Updates append; they never rewrite history.
- Scheduled or event-triggered agent reviews re-check open positions against new evidence (article interpretations, social posts, price moves) and may propose exit, reduce, or hold. Interpretations that contradict an active thesis trigger a review through the decision triggers (§6).
- A thesis has an explicit lifecycle — `active`, `invalidated`, `superseded` — and invalidating it records which condition fired and against which evidence. An "invalidated" thesis whose position remains open is a flag in the decision log, not a silent inconsistency.

### 12. Decision log, configuration snapshot, and cost

An append-only log records:

- each decision opportunity and its trigger, **including the priority score and its components** (§6.1), so "why now" and "why not sooner" are both answerable;
- evidence supplied and agent outputs (role, model, prompt version, latency);
- proposals, critic findings, targeted retrieval, revisions, risk observations and risk actions, orders, fills, and state transitions;
- realized and unrealized P&L (from MooMoo);
- token usage and cost per decision;
- holds, no-actions, abstentions, and failures — logged alongside executed trades.

**Config snapshot.** Every decision record embeds the effective config (a hash plus the values that matter: limits, thresholds, weights, model IDs, prompt versions). Config is editable at any time with no versioning ceremony — but a decision that cannot be reconstructed is not auditable, and an in-flight cycle must validate against the config it started with, not against a limit somebody edited mid-cycle.

**Cost governor.** v1.0 measured cost but never acted on it, which is a runaway failure mode: a CPI print can trigger five tickers × several agents × retries with nothing in the way.

- `daily_token_budget`, `monthly_token_budget`, `per_cycle_token_budget` (defaults suggested: 2M / 30M / 150k).
- At 80% of budget: fast lane demoted to slow lane, critic restricted to large proposals, interpretation fan-out reduced to 1.
- At 100%: no new cycles; risk actions and exits continue unaffected. Entries stop, exits do not — the same asymmetry as §9.4.
- Cost per decision is reported alongside P&L in the weekly digest (§16.5), because an edge that is smaller than the cost of finding it is not an edge.

Every entry links to evidence-store IDs, so a decision traces back to its source interpretation and article. This log is the basis for reviewing the edge thesis against simpler approaches.

### 13. Notifications and operator controls

- Telegram notifications for trades, critical errors, risk stops, **automatic risk actions** (with provenance and trend state), and cost-budget breaches.
- Simple operator commands: **pause**, **resume**, **flatten** (exit all positions), **kill**.
- Pause distinguishes: stop new entries / cancel open orders / flatten positions. Pausing never silently implies liquidation.
- `flatten` and `kill` take priority over any in-flight decision: they cancel queued cycles, mark pending decisions abandoned, and gate order submission ahead of entries.
- Heartbeat: if no cycle, no heartbeat ping, or no risk evaluation completes within `liveness_alert_minutes` (default 60) during a session, an alert fires. An unattended system needs a way to say it is still alive, not only a way to report what it did.

### 14. Failure behavior (minimal)

- **Agent timeout or error:** bounded retries (default 2), then record the failure and abstain.
- **Invalid structured output:** one repair attempt, then abstain.
- **Stale or missing data:** block dependent orders; monitoring and logging continue.
- **Restart:** recover through reconciliation (§10.4).
- **Every failure is logged; nothing fails silently.**

**Budgets are independent and explicitly scoped.** Two agent retries, one schema repair, and one critic revision are three separate allowances: a repair does not consume the revision, and a retried cycle does not inherit the previous attempt's budget. A failed cycle never re-enters the queue automatically — it can be re-triggered only by new evidence or a scheduled review.

**Failure never traps an exit.** Because every exit could otherwise depend on an LLM that just failed, §9.4 provides a deterministic exit path that requires no agent at all: hard per-position drawdown, risk-level close, flatten, and the loss/kill controls. No position may become unexitable because a model was unavailable.

### 15. Time and clock semantics

We trade US equities from Singapore, so this is a source of real bugs, not pedantry.

- **Storage:** every timestamp is UTC, ISO-8601, with explicit offset (`2026-11-17T14:30:00Z`). No naive local timestamps anywhere in the store or the log.
- **Session logic:** all market-calendar reasoning uses `America/New_York` via the tz database (`zoneinfo`), never a fixed UTC offset — the US observes DST, so UTC-4 and UTC-5 both apply within a year.
- **Trading day:** the ET calendar date. The "daily" loss stop measures from the previous regular session close (16:00 ET) through the current session, which means overnight gaps count against it. It resets at 09:30 ET. Measuring "daily" from local midnight would silently ignore the gap that matters most.
- **Sessions:** regular 09:30–16:00 ET. Pre-market 04:00–09:30, after-hours 16:00–20:00. Extended-hours trading is **off by default**: decisions may be made around the clock, orders are submitted in the regular session unless `allow_extended_hours` is set.
- **Half-days and holidays:** early close 13:00 ET. The calendar is read from the broker with a local fallback table; a mismatch between the two is logged and the conservative reading (closed) wins.
- **Feature windows:** computed over regular-session bars. Overnight and weekend gaps are excluded from return and volatility math or explicitly flagged, never silently included.
- **Scheduled reviews:** defined in ET (suggested defaults: 08:00 pre-open, 12:30 midday, 15:30 pre-close), stored as ET plus the resolved UTC instant so a DST change cannot shift a schedule by an hour unnoticed.
- **Notifications:** show ET with an explicit `ET` suffix and the operator's local time. Never a bare clock time — with two zones in play, a bare "09:30" is ambiguous and will eventually be misread.

### 16. Measurement

The project exists to test the edge thesis, so the measurement architecture is a first-class component, not a reporting afterthought. Everything below is deterministic and lives outside the decision path.

#### 16.1 Control arm

A `VirtualBook`: buy-and-hold of the same universe, same starting capital, same start date, same fee model, computed from MooMoo quotes by the same code path that prices the live book — and it places no orders. Optionally a second arm holding SPY, to separate stock-picking from beta.

The point is that `strategy − control` is measured on identical days with identical fill assumptions. Comparing a paper account's return to a benchmark somebody looked up later on a different date invites a conclusion that is mostly calendar effect.

#### 16.2 Attribution

For each decision, measure the counterfactual "keep what we had" over the holding interval, and attribute the P&L difference to that decision. Aggregate per decision, per role, and per trigger lane (fast vs. slow, event vs. scheduled, agent-initiated vs. risk-initiated). This is what distinguishes "the LLM has judgment" from "the LLM happened to be long NVDA in a bull quarter," and it is the only analysis that can falsify the thesis rather than merely describe a return.

#### 16.3 Exposure accounting

Report time-in-cash, average position count, average holding period, turnover, and gross exposure. A long-only system that is in cash during drawdowns can beat buy-and-hold without any stock-selection skill, and the report should make that visible rather than flatter it.

#### 16.4 Statistical discipline

- No conclusion before `min_decisions` (default 100) and `min_trading_days` (default 60).
- Report the difference versus control with a confidence interval, and state the interval width plainly.
- Record the analysis plan before the results: which metric decides the thesis, which does not. With five correlated names and one quarter of data, most differences will be inside noise. That is a power problem, not a code problem, and it should be stated up front rather than discovered at the end.

#### 16.5 Reporting

A weekly digest (Telegram plus a file in the repo) covering: return versus control and versus SPY, decisions by lane and outcome, attribution leaders and laggards, token cost per decision, risk actions with their triggers, and the three worst and three best decisions with the evidence they cited.

### 17. Runtime and deployment assumptions

#### 17.1 Two halves with different availability

The system spans a cloud agent plane (Qoder) and a local execution plane (the application plus the OpenD gateway). These have different failure modes and must be described separately:

- **OpenD is a stateful local daemon**, requiring a broker login and quote entitlements on the host, not a stateless cloud API. It can drop, and it can require interactive re-authentication.
- Consequences the architecture must handle: the execution plane is a supervised local process with restart/reconnect logic; gateway disconnection puts the system into "no new entries" and raises an alert; a decision cycle that needs a broker fact while the gateway is down fails closed and logs it.
- This also means "the app" cannot be treated as a single deployable that scales horizontally. One order-submitting instance, enforced by a lock, or duplicate submission becomes possible by construction.

#### 17.2 Verification gates before build freeze

Each of these is an assumption the PRD currently depends on. Verify against the paper environment, and record the answer next to the affected section:

1. Paper (`SIMULATE`) trading environment reachable through OpenD — and whether paper quotes are real-time, delayed, or synthetic.
2. Client order IDs persisted and echoed; duplicate submission rejected or detectable (§10.1).
3. Fractional share support in paper (§8.1, target weights, and lot rounding).
4. Fee reporting in paper trades (zero fees flatter small trades and distort §16.1).
5. Quote latency and entitlement tier — this decides whether the staleness rule blocks every order or none.
6. Extended-hours order support.
7. Order modify/cancel APIs (§10.2 needs cancel for expiry).
8. Rate limits on order and quote calls.
9. Market-state / calendar endpoint reliability, for the §15 fallback rule.

If a gate fails, the affected section changes — that is what makes these gates rather than diligence.

#### 17.3 Privacy, precisely

"Raw feed data, agent research, and internal analysis stay private" is currently ambiguous. The interpretation and research stages send raw feed content and portfolio facts to a **third-party agent cloud**. "Private" therefore means *not published*, not *never transmitted*. That is a deliberate trade for capability, and the PRD should say so rather than imply otherwise. What stays on the host: credentials, broker session state, the order path, and the authoritative local copy of the evidence store. No credential or account identifier is ever included in agent context.

## Configuration

One plain config file (or a small set): tickers, capital, risk limits, decision-trigger and portfolio-move thresholds, priority-score weights, critic trigger, agent prompts and models, feed toggles, review schedule, budgets. Editable at any time; no versioning or approval requirements — but every decision snapshots the effective config (§12).

**What may float, and what may not.** Prompts, categories, thesis fields, model choice, thresholds, and weights are all freely editable. A small set of interfaces must stay stable, because everything else — audit, reconciliation, reproduction — is built on them:

- the record envelope and ID semantics (`recorded_at` / `effective_at`, `supersedes`);
- decision and order state names (they are persisted values, not display strings);
- time semantics (§15);
- `provenance_key` construction, since risk dedupe and decay depend on it.

These are not "frozen contracts" in the process sense — no approval ceremony, no versioning board. They are simply the parts where a rename is a data migration.

**New config keys introduced in v1.1:** `priority_immediate`, `priority_floor`, score weights, `news_settle_seconds`, `news_settle_max_seconds`, `cluster_similarity`, `cluster_window_hours`, `max_concurrent_cycles`, `enrich_backlog_threshold`, `enrich_fanout`, `risk_*` (decay half-lives, thresholds, persistence, escalation, caps, cooldowns, auto-action limits), `max_factor_pct`, `min_trade_notional`, `decision_ttl_seconds`, `max_adverse_move_pct`, `order_timeout_seconds`, `partial_fill_policy`, `partial_fill_grace_seconds`, `allow_extended_hours`, budgets, `liveness_alert_minutes`, `min_decisions`, `min_trading_days`.

## Deferred / out of scope

- **Historical replay and backtesting** (simulated clock, point-in-time reconstruction) — deferred to a later release. Forward paper trading is the primary evaluation; note that an LLM's training knowledge can contaminate historical results. The bitemporal store (§3) and control arm (§16.1) are built now so this is addable rather than a rewrite.
- **Live trading** — out of scope; paper only.
- No custom fill simulation, no classification platform beyond the Laya extractor, no learning/playbook system, no multi-strategy evaluation framework, no performance SLAs, no acceptance gates, no short-selling support.

**Known limitation, stated rather than hidden:** with no fill simulation, paper fills are optimistic — market orders fill at the last price with no queue position and no slippage, and paper fees are often zero. Measured P&L is therefore gross of real-market friction, and any conclusion from §16 is an upper bound on the edge, not an estimate of it. This is an accepted trade for simplicity, not an oversight.

## Appendix A — change log v1.0 → v1.1

| Change | Sections |
| --- | --- |
| Priority score added; new information no longer trades on arrival; fast lane reserved for hard events and high importance; noise floor | 6.1, 6.2 |
| Story clustering and queue-level coalescing replace the bare cooldown | 6.3 |
| Serialized per-ticker decision queue; cycle-scoped evidence cannot trigger cycles; global order gate with priority | 6.4 |
| Bounded interpretation fan-out; the one stage allowed to delegate | 7 |
| Laya specified as admission gate + retrieval index; hints explicitly non-authoritative; coverage warnings | 2, 3 |
| `importance` added to the interpretation; `novelty` computed deterministically | 2, 6.1 |
| Bitemporal records, `supersedes` resolution, retrieval contract with citation validation | 3 |
| `PortfolioState` as single owner of broker facts | 5.1 |
| Corporate-action adjustment; session-aware feature windows | 5.2 |
| Target-weight semantics replace ambiguous "target size"; decision state machine | 8 |
| Risk observation store with provenance keys, recency decay, ageing out, saturating aggregate, single-source cap | 9.2, 9.3 |
| Trend validation before automatic action; three action tiers with hysteresis; deterministic exits that bypass agents; risk actions cannot be overridden by an LLM | 9.3, 9.4 |
| Factor concentration cap; minimum trade size | 9.1 |
| Portfolio thresholds given references and hysteresis | 9.5 |
| Write-ahead intent ledger; deterministic client order IDs; idempotency as a verification gate; unknown as a state | 10.1 |
| Order lifecycle, partial-fill policy, order expiry | 10.2 |
| Decision TTL and revalidation at submission | 10.3 |
| Config snapshot per decision; cost governor with a hard budget | 12 |
| Independent retry budgets; exits never trapped behind a failed agent | 14 |
| Time and clock semantics: UTC storage, ET logic, trading-day definition, half-days, DST | 15 |
| Measurement: control arm, attribution, exposure accounting, statistical discipline, reporting | 16 |
| Deployment assumptions, verification gates, precise privacy statement | 17 |
