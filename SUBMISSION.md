# 3HornedBull — competition submission package

**Moomoo x Qoder AI Paper Trading Agent Challenge** · submitted 2026-11-30
**Code commit:** `main` at submission time (see `git log -1`). The packaged zips
under the local, gitignored `dist/` were built from `557bcf2` plus the
`submission/` folder.
**Package:** this repository plus `submission/` (evidence log, deck slot) and the
demo-site zip (source in `page/`).

3HornedBull is a paper-only US equity trading agent. Entry decisions are
deterministic: every 15-minute bar it scores every eligible name in four
directional baskets from pooled prior-session bar distributions, requires a
cost-adjusted positive expected value, and sizes a managed stop-risk position.
The portfolio manager (Qoder Cloud Agent) is the single in-loop allocation
authority and may only downsize, retain, upsize inside a hard envelope, or
decline a candidate that already passed every deterministic gate. LLM roles are
not allowed to pick tickers, sides, prices, or probabilities, and cannot
authorize an order that failed a gate. There is no real-money path.

Repository: `https://github.com/junxie1138-spec/MooMooLLMProbabilityBot` (private;
judges are granted access separately).

## Where each required item lives

| Required item | Artifact |
| --- | --- |
| Strategy explanation | This file, `README.md` ("Directional probability and entry decisions"), `docs/probability-model-and-leaderboard.md`, demo site |
| Risk limits | `config/config.yaml` (`risk`, `competition`, `probability`), `docs/competition-rules.md`, `docs/runbook.md` |
| Qoder / Cloud Agent usage | `qoder-agents/` (role skills, contracts, config templates) and `qoder-agents/dist/qca-agent-skills.zip` (ten packaged skills) |
| Log of trading decisions, trade fills and results | `submission/evidence/digests/` (five weekly digests), summarized in `submission/evidence/summary.md` |
| Demo: what worked, what failed, and why | Presentation deck (pending; slot in `submission/deck/`), demo site (source in `page/`; packaged as `3HornedBull-demo-site-2026-11-30.zip`), screenshots in `submission/evidence/screenshots/` |
| Runnable trading-agent package | This repository; see quickstart below |

## Judge quickstart (no broker credentials needed)

Requirements: Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest                        # 1577 passed on 2026-11-30 (Python 3.12.13)
uv run python -m moomoo_bot.runtime --help
```

The suite is offline and deterministic; the replay harness runs inside it (no
test currently carries the `slow` marker, so `-m 'not slow'` selects the same
set). It covers the deterministic scan and
estimator, the portfolio-manager allocation contract, validator and execution
gates, managed brackets, competition caps, restart recovery, the replay
harness, the evidence store, and the operator controls.

Read-only inspection tools (require a recorded local evidence store, which is
operator-local and not shipped because it is gitignored):

```bash
uv run python scripts/latest_scan.py --json
uv run python scripts/replay_directional.py --cutoff 15:45
```

## Live paper run (operator credentials required)

The agent trades the pinned contest book only. The run path is:

```bash
cp config/secrets.example.yaml config/secrets.yaml   # first setup only
# fill qoder_cloud.api_key (Qoder personal access token) and complete
# Moomoo OAuth consent in Qoder; Telegram is optional
uv run python -m moomoo_bot.runtime --once           # one supervised tick
uv run python -m moomoo_bot.runtime                  # supervised loop
```

Operator prerequisites, by design:

- `qoder_cloud.api_key` is the bearer token for both the Moomoo MCP proxy
  (`broker.mcp_url`) and the Qoder Cloud Agents. Without it `build_live`
  refuses to start; it never trades unauthenticated.
- The account is pinned: `ALLOWED_ACCOUNT_ID = 5830191` in
  `src/moomoo_bot/broker/moomoo_mcp.py` and `broker.paper_acc_id` in config.
  Any other account id is refused, including other paper books.
- `probability.allocator.enabled: true` routes each gate-passing candidate to
  the `portfolio_manager` agent pinned in `config.yaml`. On a Qoder account
  where that agent id does not exist, allocation fails and the entry is
  rejected (no fallback buy). The role definitions and contracts are in
  `qoder-agents/` for recreation.
- All 14 v2 broker capability gates in `docs/gate-findings-v2.md` remain
  pending, and there is no completed full-session live soak. Offline tests do
  not establish live broker behavior or trading edge.

The runtime fails closed: missing credentials, stale market state, missing
history, a failed allocation review, or a failed exit precondition blocks the
affected action and records why. Exits never depend on an LLM, news, or the
contest cutoff.

## What worked, what failed, and why (evidence summary)

Full detail: `submission/evidence/summary.md`.

- **Worked:** the deterministic gate plus managed bracket executed end to end
  on the contest book on 2026-11-27: one NVDA long entry, a protective ATR
  stop, and a four-bar time exit (`time_exit`). The ledger recorded both
  decisions, the fill and exit, and the reason for each. Net paper attribution
  was **+10.79 USD** (buy +23.72, sell −12.93), closed-trade mean realized R
  **+0.091**.
- **Mostly did nothing — by design.** The cost-adjusted EV gate rarely clears:
  the four weeks ending 2026-11-20 recorded zero trade openings, and 2026-11-27
  recorded a single closed trade. The digest flags `sample_size_met=False` and
  `thesis_supported=False`; paper fills are optimistic, so results are an upper
  bound. No profitability is claimed.
- **Known limitations:** the estimate is a pooled historical distribution, not
  a fitted model; thin ETF history fails closed as `INSUFFICIENT_HISTORY`;
  protection is managed by the process, not a broker-side stop; the watcher is
  not independent of the main process; costs are configured estimates; the
  contest cutoff is operator-set because the competition does not publish one;
  native protection, measured order-count semantics, and a full-session paper
  soak remain operational follow-ups.

## Repository map

| Location | Responsibility |
| --- | --- |
| `src/moomoo_bot/runtime.py` | Startup/recovery, bar scheduling, scan and exits, watcher |
| `src/moomoo_bot/probability/` | Directional scan/estimator, geometry, sizing, managed brackets, allocator |
| `src/moomoo_bot/validation.py`, `execution.py`, `broker/` | Entry checks, durable intents, reconciliation, paper-only transport |
| `src/moomoo_bot/risk.py`, `operator.py` | Risk observations, pause/flatten/kill |
| `src/moomoo_bot/store/`, `measurement.py` | Append-only evidence, scans, decisions, trades, P&L |
| `qoder-agents/` | Qoder Cloud Agent skills, contracts, prompt templates; upload bundle in `qoder-agents/dist/qca-agent-skills.zip` |
| `scripts/` | Replay, scan inspection, probes, research, digest |
| `config/` | Operating settings, baskets, secrets template |
| `docs/` | Runbook, competition rules, design records, findings |
| `page/`, `submission/` | Demo-site source; evidence digests, trade summary, screenshots, deck slot |
| `tests/` | 1577 offline tests, replay harness included |

## Package contents

- `submission/evidence/digests/` — five weekly digests (decisions, fills, P&L,
  attribution, risk actions).
- `submission/evidence/summary.md` — digest-by-digest reading and trade detail.
- `submission/evidence/screenshots/` — desktop screenshots of the demo report.
- `submission/deck/` — presentation deck slot (still empty at repository time).
- `page/` — demo-site source. The packaged `3HornedBull-demo-site-2026-11-30.zip`
  is built locally into the gitignored `dist/` and delivered with the submission.
- `qoder-agents/dist/qca-agent-skills.zip` — the ten QCA role skills packaged for
  upload (the retired `portfolio_allocator` is included only as an archive).

## Honest scope statement

This is a paper-trading experiment with one closed trade. The deterministic
process, the audit trail, the risk gates, and the fail-closed behavior are the
submission's substance. The strategy's edge is unproven, and the package does
not claim otherwise.
