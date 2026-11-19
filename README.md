# moomoo-bot

LLM paper trading bot for US equities via the MooMoo OpenAPI MCP connector — **paper only**.
Implements PRD v1.1 (`Project_PRD_MooMoo.md`) per `IMPLEMENTATION_PLAN.md`.

Deterministic application plumbing + guardrails; Qoder Cloud Agents do the
research and judgment. Python 3.12, asyncio single process, SQLite evidence store.

Built for the **Moomoo x Qoder AI Paper Trading Agent Challenge**: $100k virtual
funds, 200 executed orders/day, 100 positions, ≤40% single-stock exposure,
US stocks/ETFs only (no sub-$1 stocks, no companies below $500m). These ceilings
are enforced in code on every entry and never block an exit — see
[docs/competition-rules.md](docs/competition-rules.md).

## Status — Phase 1 (S1, S2, S3)

| Story | Deliverable | State |
| --- | --- | --- |
| S1 | Broker wrapper (`broker/`), 9-gate probe (`scripts/probe_gates.py`), findings (`docs/gate-findings.md`) | Wrapper + probe done; **live gates pending** — the moomoo MCP connector must be authorized in Qoder |
| S2 | Plain config + hot reload + hash/snapshot, secrets separation, clock/calendar/trading-day semantics | Done, tested |
| S3 | Append-only bitemporal SQLite store, frozen schemas, retrieval contract, decision log, citation validator | Done, tested |

## Status — intraday leaderboard (P1–P8)

The leaderboard plan (`IMPLEMENTATION_PLAN.md`) adds a ranked,
volatility-sized entry pipeline on top of the S-series plumbing. All eight phases
are implemented and tested (1008 tests across the whole suite).

| Phase | Deliverable | State |
| --- | --- | --- |
| P1 | `bars.py` (completed 15-min bars only, deterministic ids, backfill), `baskets.py` + `config/baskets.yaml` classification surface | Done, tested |
| P2 | `features.py` intraday features (ATR, VWAP, RVOL, ROC, vol profile) on completed bars, per-session regimes | Done, tested |
| P3 | `scoring/` — eligibility gates, conformity profiles, news velocity, momentum, composite + percentile normalization | Done, tested |
| P4 | `ranking.py` Leaderboard (rank, persistence, smoothing, blocks), `scripts/leaderboard.py` read-only view | Done, tested |
| P5 | `correlation.py` — rolling rho, clusters, sector fallback, ETF look-through, dynamic factor groups | Done, tested |
| P6 | `sizing.py` — ATR-stop risk sizing, rank multipliers, expected-edge vs cost, every bot cap as headroom | Done, tested |
| P7 | `EntryPipeline` + `EventBudget` in `orchestrator.py`, deterministic entry anchoring, validator entry gate | Done, tested |
| P8 | `runtime.py` asyncio entrypoint, `replay.py` bar-replay harness, `scripts/calibrate.py` logged comparisons | Done, tested; **supervised paper run pending S1 live gates** |

Open items: basket seed lists and ETF holdings are manual snapshots (refresh
weekly); `execution.cost_model.fee_per_order` stays 0.0 until S1 gate 4 reports
paper fees; sentiment confidence is uncalibrated; knob calibration needs recorded
sessions (see below).

## Status — Phase 5 (S17: integration, hardening, paper soak)

| Deliverable | State |
| --- | --- |
| Single-instance lock (`<store>.lock`, OS-held, crash-safe); startup gated on intent-ledger reconciliation | Done, tested |
| End-to-end wiring incl. weekly digest delivery (repo file + Telegram, exactly-once per date) and live Telegram notifications | Done, tested |
| Operator commands over Telegram (`/pause` variants, `/resume`, `/flatten`, `/kill`; operator-chat-only; stale offline commands discarded on restart) | Done, tested |
| Agent output contracts (`src/moomoo_bot/contracts/`): schema + supplied-evidence validation before research is used; application-owned reference prices; PM investigations restricted to candidate tickers | Done, tested |
| Failure injection: agent timeout/invalid output, gateway drop, crash mid-order, stale data, budget exhaustion — all logged, nothing silent | Done, tested |
| Exits never trapped: with every agent disabled, hard-event risk close, flatten, kill and risk exits under kill all function | Done, tested |
| Operator runbook (`docs/runbook.md`): start/stop, connector re-auth, resume after kill, digest location, soak procedure; gate-fallback audit; `scripts/audit_trace.py` read-only traceability audit | Done, tested |
| Unattended paper soak through a full session | **Pending** — needs `config/secrets.yaml` + passed S1 gates; procedure in the runbook |

Paper account reachability re-verified 2026-11-18 via the moomoo MCP connector
on the current login: 5827152 = "US Margin Account [Paper Trading]" (test book),
$1,000,000 cash, no positions; 5829978 = the challenge account. The runtime is
pinned to 5827152 while testing; restore 5829978 before the contest.

## Setup

```bash
uv sync                     # Python 3.12 + deps
cp config/secrets.example.yaml config/secrets.yaml   # fill in; gitignored
uv run pytest               # test suite
uv run pytest -m 'not slow'  # same suite minus the replay harness (~10s vs ~25s)
```

No local gateway is needed: the broker talks to the moomoo MCP server through
Qoder's MCP proxy, authenticated with `qoder_cloud.api_key` from
`config/secrets.yaml`. The moomoo connector also needs a one-time OAuth consent;
approve it in Qoder (or open the authorization URL the probe prints).

## Live gate verification (S1)

Authorize the moomoo connector in Qoder, then:

```bash
uv run python scripts/probe_gates.py
```

The probe runs all 9 §17.2 gates against the pinned paper account, cleans up its
probe orders, and rewrites `docs/gate-findings.md` + `.json`. Until it passes,
every gate's fallback decision in that doc applies (notably: if client-order-ID
duplicate rejection fails, §10.1 intent-ledger reconciliation is mandatory in S11).

## Layout

```
config/config.yaml        all PRD keys incl. v1.1; edit anytime, effective next cycle
config/secrets.yaml       credentials — never in agent context or config snapshots
src/moomoo_bot/
  clock.py                UTC storage / ET session logic (frozen interface, §15)
  config.py               hot reload, hash + effective snapshot, secrets separation
  feeds.py                feed connectors: EDGAR filings, SEC/Fed/BLS + news RSS,
                          Alpaca News API, optional X/Reddit; dedupe + health
  calendar.py             broker + local fallback calendar, conservative-closed,
                          daily-loss window from prior session close
  store/                  append-only bitemporal evidence store (§3)
    schemas.py            FROZEN persisted schemas + state names + provenance_key
    store.py              envelope, supersedes, point-in-time queries
    retrieval.py          search/get/for_thesis/similar (shingle default, Laya plugs in)
    decision_log.py       transitions, materialized state, config snapshot
    citations.py          exists / not-superseded / ticker-or-macro / before-start
  broker/                 reusable client wrapper (§17.1)
    session.py            rate limits, supervised reconnect, fail-closed reads
    mcp.py                MCP JSON-RPC client (Qoder proxy, auth/consent errors)
    moomoo_mcp.py         moomoo MCP transport (sim_trade_* only, pinned account)
    fake.py               in-memory broker for tests + failure injection
  competition.py        challenge guardrails: order budget, position cap, 40%
                          ceiling, universe eligibility, simulator cost reserve
  bars.py               completed-bar recorder: deterministic ids, regular session
                          only, idempotent re-fetch, startup backfill
  baskets.py            classification surface (assignments, labels, ETF holdings)
                          with hot reload + last-good retention
  features.py           daily features AND intraday bar features (ATR/VWAP/RVOL/ROC)
  eligibility.py        gates before scoring: a failed gate means NO score, with
                          the reason; the competition wall is checked first
  scoring/              conformity, news velocity, momentum, composite score,
                          within-group percentile normalization
  ranking.py            Leaderboard: rank, persistence, smoothing, entry blocks,
                          persisted leaderboard_snapshot rows
  correlation.py        rolling rho, clusters, sector fallback, ETF look-through,
                          cluster/sector factor groups for the existing cap path
  sizing.py             pure ATR-stop sizing: rank multiplier, edge-vs-cost, every
                          bot cap expressed as headroom + the binding cap
  orchestrator.py       cycles, critic loop, thesis log, cost governor,
                          EntryPipeline (bar-close entries) + EventBudget
  runtime.py            asyncio entrypoint: tick ordering, bar-grid scheduler,
                          restart recovery, live wiring, `python -m moomoo_bot.runtime`
  replay.py             bar-replay harness (virtual clock, spread+slippage fills),
                          compare_configs + the durable comparison log
scripts/probe_gates.py    §17.2 verification gates
scripts/leaderboard.py    read-only leaderboard table/summary/JSON (cannot trade)
scripts/audit_trace.py    read-only order→decision→evidence trace audit (S17 soak)
scripts/calibrate.py      logged replay comparisons of the spec's unvalidated knobs
docs/competition-rules.md challenge rules, where each is enforced, interpretations
tests/                    broker wrapper, DST week, half-day, holiday, overnight gap,
                          store invariants, competition guardrails, the probe,
                          scoring/ranking/correlation/sizing, runtime + replay
```

## Running the paper bot

```bash
uv run python -m moomoo_bot.runtime --once        # start, one tick, print the report
uv run python -m moomoo_bot.runtime               # supervised loop (runtime.tick_seconds)
uv run python scripts/leaderboard.py --summary    # read-only rank check
```

The loop refuses to start without `broker.paper_acc_id` (currently 5827152), holds a
single-instance lock on the store, and reconciles the intent ledger before it
may submit anything. One tick, in order: operator commands → portfolio refresh →
feed poll → triggers → bar close (sweep, correlation, ranking, entry pipeline) →
scheduled reviews → risk → decision cycles → execution drain → order poll → MOO
exits → weekly digest (Friday after close) → liveness. A tick that raises is
alerted and the loop continues; stale state blocks entries but never a risk exit.
Operator procedures live in [docs/runbook.md](docs/runbook.md).

## Replay and calibration

```bash
uv run python scripts/calibrate.py                    # recorded bars from the store
uv run python scripts/calibrate.py --synthetic        # labelled demo path, no live data
uv run python scripts/calibrate.py --knob threshold --json
```

`replay.BarReplay` drives the SAME runtime steps over recorded bars and news with
a virtual clock and a pessimistic fill model (buy crosses ask + slippage, sell
hits bid − slippage, a limit that does not reach the book rests). Every run gets
its own in-memory store, so a replay can never touch live evidence or the paper
account. `compare_configs` runs baseline and candidate on one identical path and
appends both config hashes, the exact changed keys and the metrics to
`data/replay-comparisons.jsonl` — **no parameter change ships without a logged
comparison**. A replay result is an upper bound on edge: one historical path,
whole shares, no queue position.

Knob calibration (60-bar window, 0.70 threshold, basket weights, rank
multipliers, ROC-vs-VWAP redundancy) needs recorded sessions; until the first
supervised paper run there is nothing to calibrate against, and `--synthetic`
only exercises the machinery.

## Frozen interfaces (rename = data migration)

- Record envelope + ID semantics (`recorded_at`/`effective_at`, `supersedes`)
- Decision/order state names (`store/schemas.py`)
- Time semantics (`clock.py`, `calendar.py`)
- `provenance_key` = `<scope>:<risk_type>:<origin>`

The leaderboard work is **additive only**: new record types (`bar`,
`leaderboard_snapshot`, `correlation_snapshot`, and S17's `digest`), one new
extraction kind (`entry_anchor`), and new `leaderboard:` / `runtime:` / `replay:`
config blocks.
No existing type, state name, envelope field or reader changed, so old rows and
old readers keep working. New decision states were not added — entries reuse the
existing lifecycle, and a refused entry is an `abandoned` decision with a reason.