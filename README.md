# MooMoo LLM Probability Bot

A **paper-only, long-only US equity trading system** that uses LLMs to estimate
outcome probabilities, not to choose orders. A deterministic leaderboard screens
candidates; application code combines forecasts with historical base rates,
checks expected return after costs, sizes positions from stop risk, and manages
entry, stop, target, and time exits through the MooMoo MCP connector.

The experiment is whether evidence-backed LLM forecasts improve on a base-rate
strategy under the same costs and risk limits. Profitability and forecast skill
are measured separately; neither is assumed.

Python 3.12+ · single-process asyncio runtime · SQLite evidence store · Qoder
Cloud Agents · MooMoo paper account · optional Telegram controls.

## Current implementation and operating mode

The v2 probability pipeline is wired into the runtime and covered by offline
unit, integration, failure-injection, and replay tests. It replaces the **entry
decision path**, not the existing data, leaderboard, risk, or execution foundation.

**The checked-in configuration still starts the legacy leaderboard engine.**
Probability operation requires a deliberate configuration change and restart;
this repository does not silently enable it.

The checked-in account pin is `5830191`, the "Moomoo x Qoder AI Paper Trading
Agent Challenge" contest book on the current login. The live transport refuses
any other account id (hard-coded `ALLOWED_ACCOUNT_ID`), so a config edit alone
cannot move trading to another book. Sizing uses actual broker equity, not the
configured $100k initial challenge stake.

| Setting | Checked-in value | Probability cutover value |
| --- | --- | --- |
| `strategy.engine` | `leaderboard` | `probability` |
| `probability.enabled` | `false` | `true` |
| `orchestrator.research_cycle.enabled` | `true` | `false` |
| `probability.cutover.legacy_position` | `leave_until_flat` | Unchanged |

The engine and enabled flag must agree. Engine changes are rejected on hot reload.
Existing non-bracket holdings remain on the legacy risk path until flat; they are
not adopted into new brackets. The discretionary research/critic cycle can remain
available for legacy or advisory use, but cannot authorize probability-mode buys.

The checked-in [broker capability findings](docs/gate-findings-v2.md) still mark
all 14 v2 gates pending, and the [horizon report](docs/horizon-findings-v2.md)
contains no measured windows. These are dated artifacts, not a fresh check of
credentials or account state. Offline tests do **not** establish live broker
capabilities, a completed full-session paper soak, or trading edge.

> **Managed protection is not a broker-side stop.** A stopped or blocked process,
> connector outage, or delayed quote can leave a position unprotected. Native
> attached stop/target orders are not implemented. Read the
> [operator runbook](docs/runbook.md) before starting or switching engines.

## What changed in v2

| Responsibility | Legacy entry path | Probability entry path |
| --- | --- | --- |
| Candidate selection | Leaderboard ranking and persistence | Same leaderboard, with a deterministic forecast cap |
| LLM output | Research proposals reviewed by a critic | Target-first / stop-first / neither probabilities, direction, rationale, citations |
| Entry authorization | Rank-driven pipeline and validated research proposal | Application-owned expected-value policy and recorded gate trace |
| Position size | ATR sizing with rank multipliers | Stop-risk sizing with cash, name, factor, sector, cluster, basket, and competition headroom |
| Exit lifecycle | Risk/operator reductions and closes | Managed stop, target, horizon, and session exits, with risk/operator precedence |
| Evaluation | Trading attribution and control portfolio | Forecast labels, calibration, and drift as well as trading attribution |

The forecaster cannot supply an action, target weight, share quantity, order type,
entry price, stop, or target. Strict schema and supplied-evidence checks reject
invalid output; bounded retries and one repair do not turn invalid output into
an order.

## Pipeline flowchart

This is the **probability-mode** path. The legacy `EntryPipeline` is not run
alongside it. Node prefixes identify who does the work even without color:

| Label / color | Meaning |
| --- | --- |
| **QCA / purple** | LLM role dispatched through `QcaClient`; consumes agent budget |
| **CALC / green** | Deterministic probability-engine calculation, labelling, or policy; no LLM call |
| **APP / gray** | Other application code: screening, validation, persistence, risk, execution, reporting |
| **DATA / gray** | External feeds or broker data; not a QCA agent |

```mermaid
flowchart TD
    M["DATA: MooMoo MCP quotes, bars, positions and fills"] --> P["APP: portfolio state and bar store"]
    F["DATA: news, filings and macro feeds"] --> ING["APP: feed ingestion and admission"]
    ING -->|Admitted items| I["QCA: interpretation<br/>Extract evidence from feed items"]
    ING -->|Raw items and admission records| E["APP: evidence store"]
    I -->|Store interpretation| E
    P --> S["APP: features, eligibility, correlation and leaderboard"]
    E --> S
    S --> C["APP: bounded candidate selection"]
    C --> G["CALC: ATR stop/target geometry"]
    G --> BR["CALC: session-safe historical base rates"]
    BR --> L["QCA: probability_forecaster<br/>Long-bracket probabilities and direction"]
    E --> L
    P --> L
    L --> V["APP: strict parser and citation validation"]
    V --> A["APP: store forecast and validation issues"]
    A --> B["CALC: blend model and base-rate probabilities"]
    K["CALC: scoped Brier-fit weights or configured prior"] -.->|From prior forecasts| B
    B --> Q{"CALC: after-cost EV and deterministic entry gates pass?"}
    Q -->|No| N["APP: record no-action and reasons"]
    Q -->|Yes| Z["CALC: stop-risk sizing and headroom caps"]
    Z --> PV{"APP: forecast-linked proposal validation"}
    PV -->|Rejected| N
    PV -->|Approved| X["APP: managed bracket and write-ahead leg intent"]
    X --> O["APP: submit MooMoo paper order and reconcile fills"]
    O --> W["APP: managed stop, target, time and session exits"]
    W --> X
    R["APP: deterministic risk engine and operator controls"] --> H["APP: preempt legs and reconcile remaining quantity"]
    H --> X
    P --> R
    R -.->|Threshold assessment or post-action notice| PM["QCA: portfolio_manager<br/>Event-driven advisory role, not exit authorization"]
    A -.->|After the horizon| T["CALC: label traded and untraded forecasts"]
    P --> T
    T --> K
    K --> D["CALC: drift checks"]
    D -.->|Entry gate input| Q
    K --> REPORT["APP: weekly digest, forecast skill separate from P&L"]
    O --> U["APP: trade records, P&L and control comparison"]
    U --> REPORT

    classDef qca fill:#ede9fe,stroke:#7c3aed,color:#3b0764,stroke-width:2px
    classDef calc fill:#dcfce7,stroke:#15803d,color:#14532d,stroke-width:2px
    classDef app fill:#f1f5f9,stroke:#64748b,color:#0f172a
    class I,L,PM qca
    class G,BR,B,K,Q,Z,T,D calc
    class M,P,F,ING,E,S,C,V,A,N,PV,X,O,W,R,H,REPORT,U app
```

### Exact QCA roles on this path

| QCA role | When called | What it does |
| --- | --- | --- |
| `interpretation` | Admitted feed items; repair only when needed | Extracts structured evidence from news, filings, and macro text; [dispatch code](src/moomoo_bot/interpret.py) |
| `probability_forecaster` | Selected candidates with usable geometry and evidence | Returns `long_bracket`, `direction`, rationale, and citations—not orders or sizes; [dispatch code](src/moomoo_bot/probability/forecaster.py) |
| `portfolio_manager` | Portfolio threshold events and automatic risk-action notices | Assesses whether to investigate and receives action notices; does not authorize deterministic exits; [dispatch code](src/moomoo_bot/risk.py) |

The probability calculations are the **eight green nodes**: ATR geometry, base
rates, probability blending, Brier-weight fitting, EV/entry gates, stop-risk
sizing, outcome labelling, and drift checks. These are Python calculations,
not additional agents. Screening, validation, bracket watching, and the weekly
digest are also application code, not QCA roles.

`portfolio_manager` calls from the risk engine can still occur with
`orchestrator.research_cycle.enabled: false`; any requested discretionary review
cycle is then drained without dispatch. The separate `news_macro_analyst`,
`fundamental_analyst`, optional `technical_view`, `research_decision`, and `critic`
roles belong to that disabled research cycle, so they are not shown as active
nodes here. `Orchestrator`, `ProbabilityRunner`, and `BracketManager` are Python
coordinators, not QCA agents.

Missing geometry or evidence is recorded as a skip before an LLM call. An empty
screen emits a coverage warning and prevents new forecasts/entries for that
bar; pending labels and calibration still run. There is no silent all-universe
fallback. At each bar close the runner processes pending labels and refits
**before** making new forecasts, so future labels cannot inform the current call.

### Forecasts, base rates, and decisions

- **Screen:** rank conformity and momentum within configured baskets. News
  gates momentum and entries but is not a weighted rank component. Daily
  discovery refreshes the low/high-volatility baskets while retaining held names;
  broad ETFs and leveraged baskets stay manually maintained. Overlay allocation
  gives every basket with candidates one forecast slot, then fills the remaining
  slots by candidate score (rank, spread, liquidity, base-rate readiness) under a
  per-basket cap, and caps the total at five forecasts per bar. Correlated names
  in the same sector/theme count as one bet. Rank selects research candidates; it
  does not enter the probability sizing formula.
- **Geometry:** multi-session regular-hours ATR sets the stop, clamped to
  100–300 basis points, with a 1.5 reward/risk target. The current horizon is
  four 15-minute bars (one hour), still provisional pending measured comparison
  with two bars. Geometry hashes include the actual stop and target distances.
- **Base rates:** count non-overlapping, same-session, contiguous windows in a
  common adjustment epoch, then Laplace-smooth the outcomes. The default gate
  needs at least 60 independent windows and 20 distinct trading days.
- **Forecast:** `long_bracket` estimates target-first, stop-first, and neither;
  `direction` estimates whether the horizon close is higher. Evidence-backed
  rationale and valid citations are required.
- **Calibration:** fit the bracket model weight by Brier score within question,
  forecaster-version, horizon, geometry, and screen scopes. Use day-clustered
  bootstrap, overlap thinning, walk-forward evaluation, and drift checks.
- **Policy:** require after-cost EV of at least `0.15R`, a direction probability
  of at least `0.53`, and no direction/bracket contradiction. The default
  `llm_skill` objective also requires at least `0.02R` improvement over base-rate
  EV. The alternative `base_rate` objective permits a zero model weight.
- **Sizing:** begin with a `0.35%` equity stop-risk budget, apply the wired risk
  multipliers and headroom caps, and floor to whole shares. Record target risk,
  capped notional, actual-risk estimate, quantity, and the binding cap separately.

`R` is the planned stop-risk unit; `bp` means basis points. Outcome costs include
both entry and the relevant exit:

```text
p_used = w_model * p_model + (1 - w_model) * p_base
EV_R = p_target * (reward_risk - target_cost_bp / stop_bp)
     - p_stop   * (1 + stop_cost_bp / stop_bp)
     - p_neither * (time_cost_bp / stop_bp)
```

Cold starts are expected: 370 bars is only about 14 regular sessions. Backfill is
capped, but base-rate analysis reads accumulated stored history. A new forecast
does not need its own future label before execution; labels train subsequent
fits, including when the original forecast did not trade.

### Execution and safety

Each bracket uses a `trade_id`, and each entry/stop/target/time-exit attempt gets
a distinct client order ID and a flushed write-ahead intent. Stops and targets
are derived from actual entry fills; partial fills, unknown orders, and restart
recovery are tracked explicitly. Exits are capped against broker long positions;
the system does not assume broker-side reduce-only support.

Risk and operator exits do not need a forecast. They preempt affected bracket
legs and reconcile outstanding sells before selling more. Entry caps, pause,
kill, stale-state checks, and missing calibration inputs do not erase an existing
exit obligation, although missing broker facts or failed cancellations can delay
safe submission. Outside-session deterministic exits can queue for the next open.

Defaults limit new risk to one entry per bar, ten entries per session, three open
brackets, and 40 bracket-leg intents per session. The challenge's outer limits
remain $100k initial virtual funds, 200 broker-accepted orders per session,
100 positions, and 40% single-stock exposure. The bot's own caps are tighter.
See [competition rules and counting limitations](docs/competition-rules.md).

## Current limitations versus the PRD

The [v2 PRD](docs/PRD_Probability_Order_Placement_v2.md) is the design baseline;
these are important distinctions in the current implementation:

- **Calibration readiness is not a universal hard gate.** With valid base rates
  but no ready fit, policy can use `prior_w: 0.5`.
  `require_validated_skill` is off by default; `llm_skill` measures modeled EV
  contribution, not proof of statistically validated outperformance. Runtime
  fitting covers `long_bracket`; the direction gate uses the raw model answer.
- **The watcher is not independent of the main process.** It polls between full
  ticks and before forecasting, but synchronous feed/agent/broker work can delay
  it. The manager batches one quote read and one position read per poll, so the
  cost is constant for one to three open brackets and reserves the portfolio
  refresh draw; under the 60/30 s trial budget it computes 1.15 seconds, and the
  one-second setting remains a target (~68 calls/30 s would reach it).
- **Costs are configured estimates**, not an automatically fitted broker-cost
  model. Volatility and drawdown sizing modifiers are wired: measured 15-minute
  ATR at or above the high-vol band floor, and equity at least 1% below the
  persisted peak, each halve new-entry size. The correlation modifier treats
  same-sector/theme names as one bet until learned clusters exist. Other
  portfolio risk gates remain separate.
- **Labels are 15-minute OHLC outcomes**, not tick-level execution. Same-bar
  ambiguity is conservatively stop-first; opening gaps use the bar open.
  Missing/invalid paths are unlabelable, and unavailable future bars defer labels.
- Native protection, measured broker order-count semantics, the horizon choice,
  and a documented full-session paper soak remain operational follow-ups.
  Replay fixtures are not a production backtesting product or evidence of edge.

## Setup and verification

Run from the repository root:

```bash
uv sync
# Only on first setup; do not overwrite existing credentials.
cp config/secrets.example.yaml config/secrets.yaml
uv run pytest
uv run pytest -m 'not slow'
```

Fill the local, gitignored secrets file. Qoder's MCP proxy and cloud agents use
`qoder_cloud.api_key` (a Qoder personal access token); the MooMoo connector needs
OAuth consent.
Telegram and Alpaca News have separate optional credentials. No local OpenD
server is used by the current transport; Alpaca is a news source, not a trading
venue. Secrets are excluded from agent context and config snapshots.

**The following commands can place paper orders, including `--once` and both
capability probes.** Run them only in an approved, supervised paper session,
after following the [startup and cutover checklist](docs/runbook.md):

```bash
uv run python scripts/probe_gates.py
uv run python scripts/probe_gates_v2.py
uv run python -m moomoo_bot.runtime --once
uv run python -m moomoo_bot.runtime
```

Offline inspection and evaluation:

```bash
uv run python scripts/leaderboard.py --summary
uv run python scripts/measure_horizon.py
uv run python scripts/calibrate.py --synthetic
uv run python scripts/audit_trace.py
```

`measure_horizon.py` reads stored bars and rewrites the horizon findings.
`calibrate.py` compares legacy leaderboard knobs with a deterministic agent
stand-in; it is **not** the probability Brier fitter and does not measure LLM
skill. It logs comparisons to `data/replay-comparisons.jsonl` without broker
calls. `audit_trace.py` checks the legacy proposal/citation chain; it does not yet
understand the full v2 trade/forecast chain and can flag system-authored bracket
legs as missing proposals. See the runbook for the v2 audit procedure.

## Code and documentation map

| Location | Responsibility |
| --- | --- |
| [runtime.py](src/moomoo_bot/runtime.py) | Startup/recovery, engine selection, bar-close scheduling, risk-first probability ticks, watcher polling |
| [probability/](src/moomoo_bot/probability/) | Candidates, ATR geometry, base rates, forecaster/parser, calibration, EV/sizing policy, runner, managed brackets |
| [ranking.py](src/moomoo_bot/ranking.py), [scoring/](src/moomoo_bot/scoring/), [features.py](src/moomoo_bot/features.py) | Deterministic candidate screen and market features |
| [bars.py](src/moomoo_bot/bars.py), [calendar.py](src/moomoo_bot/calendar.py) | Completed bars, adjustment epochs, UTC storage and Eastern Time sessions |
| [feeds.py](src/moomoo_bot/feeds.py), [interpret.py](src/moomoo_bot/interpret.py) | News/filings/macro ingestion and bounded evidence interpretation |
| [discovery.py](src/moomoo_bot/discovery.py) | Daily stock screening and low/high-volatility basket refresh |
| [qca_transport.py](src/moomoo_bot/qca_transport.py), [qoder-agents/](qoder-agents/), [contracts/](src/moomoo_bot/contracts/) | QCA session transport, agent roles, and strict output contracts, including the probability forecaster |
| [validation.py](src/moomoo_bot/validation.py), [execution.py](src/moomoo_bot/execution.py), [broker/](src/moomoo_bot/broker/) | Entry checks, durable intents, order reconciliation, paper-only broker transport |
| [risk.py](src/moomoo_bot/risk.py), [operator.py](src/moomoo_bot/operator.py) | Risk observations, deterministic reductions/closes, pause/resume/flatten/kill |
| [store/](src/moomoo_bot/store/), [measurement.py](src/moomoo_bot/measurement.py) | Append-only evidence, forecast/trade histories, calibration and P&L reporting |
| [replay.py](src/moomoo_bot/replay.py), [tests/](tests/) | Isolated simulated runtime, regression and failure-injection coverage |
| [config/config.yaml](config/config.yaml), [config/baskets.yaml](config/baskets.yaml) | Operating settings, universe classification, screen and risk caps |
| [Operator runbook](docs/runbook.md) | Start/stop, engine cutover, recovery, diagnostics, and supervised paper soak |
| [v2 PRD](docs/PRD_Probability_Order_Placement_v2.md), [v2 implementation plan](docs/implementation-plan-v2.md) | Design requirements and story mapping; not a live acceptance certificate |
| [Broker findings](docs/gate-findings-v2.md), [horizon findings](docs/horizon-findings-v2.md) | Dated measurement artifacts and unresolved operational gates |
| [Original PRD](docs/Project_PRD_MooMoo.md), [original plan](docs/implementation-plan.md) | Historical architecture; superseded for probability entries |

The store adds `forecast`, `forecast_label`, `base_rate_snapshot`,
`calibration_fit`, `trade`, and `trade_transition` records. Existing record
envelopes, decision/order state names, time semantics, and `provenance_key`
construction remain compatibility boundaries; changing them requires a data
migration rather than a documentation rename.
