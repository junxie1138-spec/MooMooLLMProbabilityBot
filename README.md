# MooMoo directional probability bot

A **paper-only US equity trading system** whose entry decisions are
deterministic. A leaderboard still classifies candidates, but each 15-minute bar
the bot scores every eligible name in the enabled directional baskets —
low-volatility and high-volatility stocks, broad-market ETFs and leveraged ETFs —
from pooled prior-session bar outcomes, requires a cost-adjusted positive expected
value, and sizes a managed stop-risk position. Both sides are implemented:
shorts were armed by operator direction on 2026-11-27, with `shorts_enabled`, an
operator-attested `short_capability_verified` and a 5 bp/day borrow assumption
all set in the checked-in config. A qualifying short can therefore be submitted,
but none has filled and no runtime borrow probe has ever been placed. LLM roles
remain for news interpretation and advisory portfolio review. The
`portfolio_manager` is the single in-loop allocation
authority: it can downsize, retain, upsize inside a hard envelope, or decline a
gate-passing candidate, but it cannot authorize an entry that failed a
deterministic gate, pick a ticker or side, or compute the probability.

The experiment is whether a deterministic four-bar distribution with a strict
after-cost buffer produces measurable, auditable paper results under the
competition's costs and risk limits. Profitability is not assumed.

Python 3.12+ · single-process asyncio runtime · SQLite evidence store · Qoder
Cloud Agents for interpretation · MooMoo paper account · optional Telegram controls.

## Competition submission package

[SUBMISSION.md](SUBMISSION.md) is the judge-facing index. The evidence log —
five weekly digests, the decision/trade summary and demo screenshots — lives in
[submission/](submission/), and the demo-site source is [page/](page/). The ten
Qoder Cloud Agent skills are bundled for upload as
[qca-agent-skills.zip](qoder-agents/dist/qca-agent-skills.zip). The presentation
deck slot in `submission/deck/` is still to be filled. Packaged zips are built
locally into the gitignored `dist/` and are not part of the repository.

## Current implementation and operating mode

The runtime has one entry strategy: the deterministic directional scan in
`probability/directional.py`. There is no strategy selector, no legacy entry path,
and no shadow period. `ConfigManager` refuses any `strategy.engine` other than
`probability`.

**Entries fail closed when `probability.directional.contest_cutoff_et` is empty.**
The contest documents do not publish a cutoff, so the operator must set one; the
checked-in value is `"16:00"` ET. A scan whose horizon does not fit before the
session close or that cutoff records a failed gate. Exits never depend on the
cutoff.

The checked-in account pin is `5830191`, the "Moomoo x Qoder AI Paper Trading
Agent Challenge" contest book on the current login. The live transport refuses
any other account id (hard-coded `ALLOWED_ACCOUNT_ID`), so a config edit alone
cannot move trading to another book. Sizing uses actual broker equity, not the
configured $100k initial challenge stake.

| Setting | Checked-in value | Notes |
| --- | --- | --- |
| `strategy.engine` | `probability` | only accepted value; hot reload cannot change it |
| `probability.enabled` | `true` | |
| `probability.directional.contest_cutoff_et` | `"16:00"` | operator-owned HH:MM ET; empty blocks every entry |
| `probability.directional.baskets` | `[low_vol, high_vol, broad_etf, leveraged]` | candidates come only from these `config/baskets.yaml` baskets; unknown names are reported as ignored |
| `probability.directional.instrument_types` | `[stock, etf]` | explicit admission allowlist; options, warrants and unknown types fail |
| `probability.directional.distribution_families` | `stock: [low_vol, high_vol]`, `broad_etf: [broad_etf]`, `leveraged: [leveraged]` | each family pools only its own windows; ETF history is never mixed with stock or the other ETF family |
| `probability.directional.ev_buffer_bp` | `5.0` | net EV must strictly exceed it |
| `probability.directional.shorts_enabled` | `true` | master switch; `false` evaluates longs only and never submits a sell-to-open (armed 2026-11-27) |
| `probability.directional.short_capability_verified` | `true` | operator attestation that the paper account can borrow/short; no runtime probe is ever placed |
| `probability.directional.short_borrow_bp_per_day` | `5.0` | conservative daily borrow assumption, prorated by held minutes / 390; a missing rate is never treated as zero |
| `probability.allocator.enabled` | `true` | routes the in-loop allocation review to `portfolio_manager`; a failed or invalid review rejects the entry |
| `orchestrator.research_cycle.enabled` | `false` | advisory only; cannot buy |

Existing holdings without a directional `entry_decision` are managed (protective
exits and operator/risk actions) but cannot authorize a new entry. They are never
adopted into the new strategy.

The checked-in [broker capability findings](docs/gate-findings-v2.md) still mark
all 14 v2 gates pending, and the [horizon report](docs/horizon-findings-v2.md)
contains no measured windows. These are dated artifacts, not a fresh check of
credentials or account state. Offline tests do **not** establish live broker
capabilities, a completed full-session paper soak, or trading edge.

> **Managed protection is not a broker-side stop.** A stopped or blocked process,
> connector outage, or delayed quote can leave a position unprotected. Native
> attached stop orders are not implemented. Read the
> [operator runbook](docs/runbook.md) before starting.

## What changed in the directional cutover

| Responsibility | Retired long-bracket path | Current directional path |
| --- | --- | --- |
| Candidate selection | Leaderboard ranking plus a forecast cap | Every eligible, unblocked name in an enabled directional basket (low_vol/high_vol stocks, broad_etf and leveraged ETFs) is scored; rank is a feature, not a gate |
| Probability source | QCA `probability_forecaster` long-bracket answer | Pooled prior-session four-bar distribution computed in Python |
| Entry authorization | LLM probability blended with base rates through `min_edge_r`, model contribution, direction margin | `entry_decision` whose net EV strictly exceeds a 5 bp buffer; no win-rate threshold |
| Position size | Rank multipliers | Deterministic stop-risk sizing with existing caps and headroom; the portfolio manager may downsize, retain or upsize inside the hard envelope |
| Exit lifecycle | Managed stop, target, horizon, session exits | Managed ATR stop and four-bar time stop only; no take-profit; the portfolio manager may pick a calibrated horizon from the allowed set |
| Evaluation | Forecast labels, calibration, drift | Scan probabilities vs. realized four-bar direction; replay baselines; no LLM calibration |

Historical `forecast`, `forecast_label`, and `calibration_fit` records remain
readable. They cannot authorize an order: the validator only accepts a stored
pending `entry_decision` produced by the directional scan.

## Pipeline flowchart

One path. No legacy entry pipeline, shadow path, or strategy selector runs
beside it. Node prefixes identify who does the work even without color:

| Label / color | Meaning |
| --- | --- |
| **QCA / purple** | LLM role dispatched through `QcaClient`; consumes agent budget |
| **CALC / green** | Deterministic calculation; no LLM call |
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
    S --> D["CALC: directional scan on every completed bar<br/>every eligible name in the enabled baskets<br/>low_vol/high_vol stocks, broad_etf and leveraged ETFs"]
    D --> B["CALC: pooled prior-session four-bar distribution<br/>per instrument family; stock, broad_etf and leveraged<br/>never share windows<br/>root = segment x SPY trailing-4 sign<br/>refined = basket x rank tercile; shrink d/(d+10)"]
    B --> Q{"CALC: supported side's net EV<br/>strictly above the 5 bp buffer?"}
    Q -->|No| N["APP: store directional_scan<br/>status + first blocking reason"]
    Q -->|Yes| Z["CALC: deterministic stop-risk sizing<br/>and existing headroom caps"]
    Z --> A["QCA: portfolio_manager allocation review<br/>downsize / retain / upsize inside the hard envelope, or no_trade"]
    A -->|no_trade or invalid| N
    A -->|accepted allocation| DEC["APP: pending entry_decision<br/>required gates persisted"]
    DEC --> PV{"APP: validator rechecks account, ticker, side,<br/>model/config/exit identity, TTL, price, sizing"}
    PV -->|Rejected| N
    PV -->|Approved| X["APP: managed bracket + write-ahead intent"]
    X --> O["APP: submit paper order and reconcile fills"]
    O --> W["APP: managed ATR stop and four-bar time exit"]
    W --> X
    R["APP: risk engine and operator controls"] --> H["APP: preempt legs and reconcile remaining quantity"]
    H --> X
    P --> R
    R -.->|Threshold assessment or post-action notice| PM["QCA: portfolio_manager<br/>same role as the allocation review; never authorizes an exit"]
    O --> U["APP: trade records, scan probabilities and P&L"]
    N --> L["APP: latest_scan.py and replay_directional.py"]
    U --> REPORT["APP: digest and replay report<br/>simulated and broker fills kept separate"]

    classDef qca fill:#ede9fe,stroke:#7c3aed,color:#3b0764,stroke-width:2px
    classDef calc fill:#dcfce7,stroke:#15803d,color:#14532d,stroke-width:2px
    classDef app fill:#f1f5f9,stroke:#64748b,color:#0f172a
    class I,PM,A qca
    class D,B,Q,Z calc
    class M,P,F,ING,E,S,N,DEC,PV,X,O,W,R,H,U,REPORT,L app
```

### Exact QCA roles on this path

| QCA role | When called | What it does |
| --- | --- | --- |
| `interpretation` | Admitted feed items; repair only when needed | Extracts structured evidence from news, filings, and macro text; [dispatch code](src/moomoo_bot/interpret.py) |
| `portfolio_manager` | After every deterministic entry gate has passed, plus portfolio threshold events and risk-action notices | Single allocation authority for entries: `allocate` with `size_action` downsize/retain/upsize inside the hard envelope, or `no_trade`; cannot pick the ticker/side, change the probability/EV, set a price or quantity, or exceed a cap room. For threshold events it only assesses whether to investigate; [allocation code](src/moomoo_bot/probability/allocator.py), [threshold code](src/moomoo_bot/risk.py) |

The QCA probability forecaster is **retired**: no skill, registration, or runtime
dispatch exists. `news_macro_analyst`, `fundamental_analyst`,
`technical_view`, `research_decision`, and `critic` remain packaged for the
advisory research cycle, which is disabled and cannot buy. Scanner, estimator,
sizing, validation, brackets, and reporting are application code, not agents.
The retired `portfolio_allocator` role must remain disabled; the
`portfolio_manager` owns allocation so there is no competing authority. Unlike
the advisory roles the manager sits inside the entry path, after the
deterministic gates, and can only change the size within the hard envelope or
refuse the already-approved candidate.

### Directional probability and entry decisions

- **Universe:** every eligible, unblocked name in the baskets enabled by
  `probability.directional.baskets` and present in `config/baskets.yaml` is
  scored each bar (shipped: `low_vol`, `high_vol`, `broad_etf`, `leveraged`).
  Admission is an explicit instrument allowlist: stock and ETF by default, while
  options, warrants and unknown types fail `instrument_eligible` even when the
  competition allows them. Inverse ETFs are never opened by the long sleeve.
  Configured basket names absent from the basket file are reported as ignored and
  never guessed. `rank` is a feature, not a top-five filter, and bottom-ranked
  names are not presumed shorts.
- **Horizon:** E is the first full bar open strictly after the scan snapshot;
  C4 is the close of the fourth bar counting the entry bar;
  `r = 10,000 x (C4/E - 1)` bp. Outcomes are positive, negative, or unchanged.
- **Distribution:** only completed prior sessions contribute, in one adjustment
  epoch, with non-overlapping four-bar windows per ticker/session. Pools are
  family-specific: `low_vol`+`high_vol` share the `stock` family, while
  `broad_etf` and `leveraged` each pool only their own windows, so ETF history is
  never mixed into stock history or into the other ETF family. The root cell
  is session segment x sign of SPY's trailing four completed same-session bars,
  falling back to segment alone. The refined cell is the candidate's as-of basket
  and rank tercile; older bars never receive today's ranks. Session means are
  averaged equally; `w = d/(d+10)` shrinks the refined cell toward the root.
  Fewer than 60 windows across 10 sessions — including thin ETF history — yields
  `INSUFFICIENT_HISTORY` and null probabilities; the minimum is never relaxed.
- **Probabilities:** `P(up)`, `P(down)`, and `P(flat)` come from the pooled
  distribution. Each cost-supported side also reports `P(net profit)` and
  `EV_net_bp` after entry and exit costs. Unknown costs are never treated as zero,
  and missing short costs do not invalidate a long estimate.
- **Gate:** the chosen side's `EV_net_bp` must strictly exceed the configured
  5 bp buffer. There is no separate minimum win probability: a 65% win rate with
  a negative mean payoff does not qualify, while `+14 gross - 7 cost` does.
- **Exit policy:** a protective ATR stop (100-300 bp from pre-entry information)
  anchored to the fill, a four-bar time exit, and a session-close buffer. There is
  no take-profit for new positions. A gap through the stop exits at the adverse
  open. Timed exits can win or lose.
- **Short execution is armed, not proven.** The code path is complete —
  sell-to-open entry, a protective stop above the actual fill, no take-profit,
  the same four-bar time exit and session-close buffer, buy-to-cover exits capped
  to the reconciled negative position, short EV net of entry, exit and prorated
  borrow cost over the holding minutes, and negative-position
  recovery/reconciliation. It runs only when all three operator facts are set:
  `shorts_enabled: true`, an operator-attested
  `short_capability_verified: true`, and a positive `short_borrow_bp_per_day`.
  All three are set in the shipped config (2026-11-27); the borrow rate is a
  conservative assumption prorated by held minutes, and no capability probe or
  probe order has ever been placed. Missing borrow leaves the short estimate
  unsupported rather than zero-cost. If an operator clears any one fact, a
  qualifying theoretical short is reported as `SHORT_UNAVAILABLE` and never
  suppresses a valid long. Each ticker still gets at most one side:
  the higher qualifying net EV wins (ties stay long), so a long and a short can
  never share a ticker. Short exposure counts at absolute value against the same
  single-name, sector, cluster, basket and competition caps, and short proceeds are
  not counted as free cash. The in-loop portfolio-manager review handles both
  sides: a short candidate is dispatched only when all three short facts are set,
  and its request carries the positive borrow rate already deducted from net EV;
  otherwise the short is rejected at the allocation gate before any request.
- **One submission per scan:** the scan id and decision id are deterministic per
  bar, so replaying a completed bar cannot submit a second order. Each required
  gate is persisted as passed, failed, or not evaluated, with the first blocking
  reason.

### Execution and safety

Each bracket uses a `trade_id`, and each entry/exit attempt gets a distinct
client order ID and a flushed write-ahead intent. The protective stop is derived
from the actual entry fill — below it for a long, above it for a short; there is
no take-profit. Partial fills, unknown
orders, and restart recovery are tracked explicitly. Exits are capped against the
reconciled broker position (long sells, short covers); the system does not assume
broker-side reduce-only support and never flips through zero.

Risk and operator exits do not need a directional scan or decision. They preempt
affected bracket legs and reconcile outstanding sells before selling more. Entry
caps, pause, kill, stale-state checks, and missing history do not erase an
existing exit obligation, although missing broker facts or failed cancellations
can delay safe submission. Outside-session deterministic exits can queue for the
next open.

Defaults limit new risk to one entry per bar, ten entries per session, and 40
bracket-leg intents per session. `probability.sizing.max_open_brackets` is null
(uncapped); an integer restores an explicit concurrent-bracket count. Total
invested equity is capped at 75% (25% cash floor), with basket ceilings of 35%
broad ETF, 25% low-vol, 10% high-vol and 5% leveraged, 8% single-name, and 40%
single-stock exposure from the competition. The challenge's outer limits remain
$100k initial virtual funds, 200 broker-accepted orders per session and 100
positions.
See [competition rules and counting limitations](docs/competition-rules.md).

## Current limitations versus the design documents

The [v2 PRD](docs/PRD_Probability_Order_Placement_v2.md) and
[probability model document](docs/probability-model-and-leaderboard.md) describe
the retired LLM long-bracket path; they remain as historical design records.
These are the important current limitations:

- **The estimate is a pooled historical distribution, not a fitted model.** The
  refined basket/rank cell may be empty or thin, in which case the root cell (or
  segment alone) is used and labelled as a fallback. Historical symbol pools and
  selection bias are recorded, but they are not corrected.
- **ETF and leveraged-ETF candidates need their own stored history.** They use
  the same 15-minute bar, quote, ATR-stop and whole-share sizing pipeline as
  stocks, and leveraged names stay bound by the 5% leveraged-basket ceiling and
  volatility sizing. A thick-enough ETF record is required for scoring: thin
  history fails closed as `INSUFFICIENT_HISTORY`. Offline tests and replays do
  not prove the live connector returns the same bar coverage for every configured
  ETF; check recorded bars before expecting an ETF entry.
- **The watcher is not independent of the main process.** It polls between full
  ticks, but synchronous feed/agent/broker work can delay it. The manager batches
  one quote read and one position read per poll, so the cost is constant for one
  brackets and reserves the portfolio-refresh draw; under the 60/30 s
  trial budget it computes 1.15 seconds, and the one-second setting remains a
  target (~68 calls/30 s would reach it).
- **Costs are configured estimates**, not an automatically fitted broker-cost
  model. Spread, slippage, fees, and borrow are disclosed in the scan; unknown
  costs are not treated as zero. Sizing modifiers (high volatility, drawdown,
  correlation) still apply from the existing risk code.
- **Outcomes and replay fills are bar-close proxies.** The four-bar label uses
  completed bars, and the replay broker has no intrabar path, queue position, or
  partial-fill timing. Simulated fills are reported separately from broker fills.
  A replay is a development check, not a deployment waiting period or evidence of
  profitability.
- **The contest cutoff is not documented.** The operator must set
  `probability.directional.contest_cutoff_et`; the checked-in value is `"16:00"`
  ET and an empty value blocks every entry with a failed horizon gate. Exits
  remain independent of the cutoff.
- **The portfolio manager is the single allocation authority, not a second
  strategy.** It can only downsize, retain, upsize inside the hard envelope, or
  decline a candidate that already passed every deterministic gate. The envelope
  reports the requested weight (pre-room risk ask) and the maximum weight (after
  single-name, basket, 75% total-gross, cash, sector, cluster and competition
  rooms); upsizing may restore only the volatility-throttled part of the base
  risk budget, never confidence/drawdown/correlation throttles or a cap room. It
  may choose only a horizon the estimator has a calibrated distribution for;
  today that set is the configured four-bar horizon. Timeout, transport error,
  malformed output, invented evidence, a wrong ticker/side, an oversized weight,
  an inconsistent `size_action` or an uncalibrated horizon rejects the entry;
  there is no fallback buy. The contract reviews long and short candidates; a
  short is dispatched only when shorts are enabled with a positive borrow rate and
  verified capability. The shipped config satisfies all three since 2026-11-27,
  so a qualifying short now reaches the review, though no short entry has filled.
  An accepted allocation record describes the review-time
  quote; the superseding
  `entry_decision` is authoritative for the final status, authorized quantity
  and horizon.
- Native protection, measured broker order-count semantics, a documented
  full-session paper soak, and any short-fill evidence remain operational
  follow-ups; short execution is enabled by operator direction but still
  unproven.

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
uv run python scripts/latest_scan.py
uv run python scripts/latest_scan.py --json
uv run python scripts/replay_directional.py --cutoff 15:45
uv run python scripts/measure_horizon.py
uv run python scripts/audit_trace.py
```

`latest_scan.py` is read-only and prints the newest directional scan with the
status (`NO_SCAN`, `INSUFFICIENT_HISTORY`, `NO_EDGE`, `SHORT_UNAVAILABLE`,
`RISK_BLOCK`, `ALLOCATION_NO_TRADE`, `ALLOCATION_REJECTED`,
`EXECUTION_REJECTED`, or `ENTRY_SUBMITTED`), counts, best long and
short, probabilities, support, gross/cost/net bp, first blocking reason, selected
intent, and latest decision/trade state. `replay_directional.py` reads recorded
bars with SQLite `mode=ro`, runs the real runtime in memory, and reports
simulated (never broker) fills, gross/net P&L, worst day, cash/market/top-ranked
baselines, directional Brier, and whether a clean holdout was declared. `--cutoff`
defaults to `probability.directional.contest_cutoff_et`; if both are empty the
replay refuses rather than invent one. It is not evidence of profitability.
`measure_horizon.py` rewrites the horizon findings from stored bars.
`audit_trace.py` checks the legacy proposal/citation chain; it does not fully
understand managed bracket legs and can flag them as missing proposals.

## Code and documentation map

| Location | Responsibility |
| --- | --- |
| [runtime.py](src/moomoo_bot/runtime.py) | Startup/recovery, bar-close scheduling, directional scan and managed exits, watcher polling |
| [probability/](src/moomoo_bot/probability/) | Directional scan/estimator, geometry, sizing helpers, managed brackets, and the optional portfolio allocator; legacy forecaster/calibration modules remain only for reading historical records and offline research |
| [ranking.py](src/moomoo_bot/ranking.py), [scoring/](src/moomoo_bot/scoring/), [features.py](src/moomoo_bot/features.py) | Deterministic candidate screen and market features |
| [bars.py](src/moomoo_bot/bars.py), [calendar.py](src/moomoo_bot/calendar.py) | Completed bars, adjustment epochs, UTC storage and Eastern Time sessions |
| [feeds.py](src/moomoo_bot/feeds.py), [interpret.py](src/moomoo_bot/interpret.py) | News/filings/macro ingestion and bounded evidence interpretation |
| [discovery.py](src/moomoo_bot/discovery.py) | Daily stock screening and low/high-volatility basket refresh |
| [qca_transport.py](src/moomoo_bot/qca_transport.py), [qoder-agents/](qoder-agents/), [contracts/](src/moomoo_bot/contracts/) | QCA session transport, active agent roles, and output contracts; the probability forecaster is retired. The upload bundle is [qca-agent-skills.zip](qoder-agents/dist/qca-agent-skills.zip) |
| [validation.py](src/moomoo_bot/validation.py), [execution.py](src/moomoo_bot/execution.py), [broker/](src/moomoo_bot/broker/) | Directional entry checks, durable intents, order reconciliation, paper-only broker transport |
| [risk.py](src/moomoo_bot/risk.py), [operator.py](src/moomoo_bot/operator.py) | Risk observations, deterministic reductions/closes, pause/resume/flatten/kill |
| [store/](src/moomoo_bot/store/), [measurement.py](src/moomoo_bot/measurement.py) | Append-only evidence, directional scans/decisions, allocator reviews, historical forecasts, trade histories and P&L reporting |
| [replay.py](src/moomoo_bot/replay.py), [probability/replay_directional.py](src/moomoo_bot/probability/replay_directional.py), [tests/](tests/) | Isolated simulated runtime, directional replay report and regression coverage |
| [scripts/latest_scan.py](scripts/latest_scan.py), [scripts/replay_directional.py](scripts/replay_directional.py) | Read-only handoff: latest scan and chronological replay |
| [config/config.yaml](config/config.yaml), [config/baskets.yaml](config/baskets.yaml) | Operating settings, universe classification, screen and risk caps |
| [Operator runbook](docs/runbook.md) | Startup, cutoff, first-decision inspection, halt/exit, recovery, diagnostics |
| [v2 PRD](docs/PRD_Probability_Order_Placement_v2.md), [v2 implementation plan](docs/implementation-plan-v2.md) | Historical design records for the retired LLM long-bracket path; not a live acceptance certificate |
| [Broker findings](docs/gate-findings-v2.md), [horizon findings](docs/horizon-findings-v2.md) | Dated measurement artifacts and unresolved operational gates |
| [SUBMISSION.md](SUBMISSION.md), [submission/](submission/) | Judge-facing submission index; weekly digests, trade summary, demo screenshots and the deck slot |
| [page/](page/) | Demo-site source (static site with local assets); packaged zips are built into the gitignored `dist/` |
| [Original PRD](docs/Project_PRD_MooMoo.md), [original plan](docs/implementation-plan.md) | Historical architecture; superseded |

The store adds `directional_scan`, `entry_decision`, and optional
`portfolio_allocation` records for the current path; historical `forecast`,
`forecast_label`, `base_rate_snapshot`, `calibration_fit`, `trade`, and
`trade_transition` records remain readable.
Existing record envelopes, decision/order state names, time semantics, and
`provenance_key` construction remain compatibility boundaries; changing them
requires a data migration rather than a documentation rename.
