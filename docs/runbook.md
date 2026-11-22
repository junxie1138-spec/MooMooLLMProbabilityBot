# Operator runbook — MooMoo probability and legacy paper runtime

Paper only. Every order goes to the single account pinned in
`broker.paper_acc_id` — currently `5830191` ("Moomoo x Qoder AI Paper Trading
Agent Challenge", the contest book; switched 2026-11-20). The live transport
refuses any other account id, including the `5828025` normal paper book,
because `ALLOWED_ACCOUNT_ID` in `broker/moomoo_mcp.py` is hard-coded. It uses
Qoder's MooMoo MCP proxy, not a local OpenD gateway.
Broker positions and fills are the authority. There is no real-money trading path.

See the [README pipeline](../README.md#pipeline-flowchart) for the program flow
and [current implementation limits](../README.md#current-limitations-versus-the-prd)
before treating a PRD requirement as an operational guarantee.

## Before starting

1. Confirm the intended engine and account in [config](../config/config.yaml).
   Checked-in defaults are `strategy.engine: leaderboard`,
   `probability.enabled: false`, and
   `orchestrator.research_cycle.enabled: true`.
2. Run the offline suite with `uv sync` and `uv run pytest`.
3. On first setup only, copy `config/secrets.example.yaml` to
   `config/secrets.yaml`; never overwrite existing credentials. Configure
   `qoder_cloud.api_key` (Qoder personal access token for MCP and QCA), authorize
   the MooMoo connector, and
   make the required QCA roles available, including `probability_forecaster`
   before probability operation.
4. Configure Telegram notifications and verify operator access before unattended
   operation. `telegram.bot_token` and `chat_id` are separate secrets. Optional
   `alpaca.api_key_id` / `api_secret_key` are for news, not trading.
5. Review [original broker findings](gate-findings.md),
   [v2 broker findings](gate-findings-v2.md), and
   [horizon findings](horizon-findings-v2.md). Original gates have measured pass/fail
   results; v2 gates remain pending and the horizon report has no measured windows.
   These are historical snapshots, not proof of today's account or OAuth state.

**Both probes can place/cancel paper orders and attempt to flatten probe fills.**
Schedule them deliberately, without racing an active bot on the same account:

```bash
uv run python scripts/probe_gates.py
uv run python scripts/probe_gates_v2.py
```

They rewrite their findings files. Review each measured result, unresolved gate,
and cleanup result; do not infer native protection or broker safety from a
successful process exit alone. Gates requiring a real halt, opening gap, session
close, or competition ruling may remain pending.

## Switching to probability mode

This is an operator action, not part of a documentation update. Review managed
protection and broker-gate limitations before making the change.

1. Pause entries and inspect positions, pending orders, and unresolved intents.
2. Resolve or explicitly account for outstanding orders before restart. Avoid
   stopping a process that still owns managed positions; follow the shutdown
   procedure below.
3. Merge these values into the existing config; do not replace unrelated keys:

   ```yaml
   strategy:
     engine: probability
   probability:
     enabled: true
     cutover:
       legacy_position: leave_until_flat
   orchestrator:
     research_cycle:
       enabled: false
   ```

4. Restart. `ConfigManager` rejects engine changes on hot reload and retains the
   previous configuration. Other per-call settings can reload, but values cached
   by constructed components require restart; do not assume every edit is live.
5. Verify the startup recovery report, effective config, first candidate/forecast
   records, and absence of legacy entry dispatch.

Existing holdings without a probability trade are **not adopted**. Risk/operator
management continues, and new probability entries in those names are blocked
until flat. `leave_until_flat` is the only implemented legacy-position policy.
The three cutover keys matter: leaving the explicit research-cycle flag enabled
still spends tokens on discretionary cycles and generates a startup warning,
even though unlinked agent buys fail probability validation.

Do not switch back to the legacy engine while managed brackets remain open:
that mode does not construct the probability bracket manager. Flatten and confirm
positions/orders first, or remain in probability mode to complete recovery.

## Start and runtime order

```bash
uv run python -m moomoo_bot.runtime --once
uv run python -m moomoo_bot.runtime
```

**`--once` is not a dry run.** It connects, recovers state, runs one full tick,
and can submit orders. It then shuts down, so it must not be used as a sustained
watcher for an open managed bracket.

Startup acquires a single-instance lock, connects to the broker, refreshes the
portfolio, reconciles the intent ledger, recovers probability trades/legs when
enabled, and backfills bars. Unknown orders and unresolved protection block
entries and raise alerts; they are not blindly resubmitted.

The lock is OS-held at `<store>.lock`, normally beside
`data/evidence.sqlite3`. It prevents a second process using that store, not two
processes using different stores on the same broker account. The OS releases the
lock after a crash; do not delete it as a recovery shortcut.

A full probability-mode tick processes:

1. Telegram commands, portfolio refresh, universe synchronization, and daily
   discovery when due; gap checks and completed-bar boundary detection.
2. Feeds, bounded interpretation, and event triggers.
3. Scheduled/horizon reviews if enabled, deterministic risk evaluation, and
   managed exits.
4. Any new completed-bar boundary: bar storage, correlation, leaderboard,
   pending forecast labels/refits, then candidate forecasts, policy, and entries.
5. Enabled advisory cycles, execution drain/order polling, queued market-on-open
   exits, digest delivery, and liveness checks.

Legacy mode runs bar-close work before feed interpretation; probability mode
still defers it until after risk/managed exits. Research cycles and feed
interpretation have per-tick time budgets, and the QCA client checks quote
freshness before agent attempts. These checks do not interrupt an in-flight call.

Full ticks default to 15 seconds. In probability mode the runtime also polls the
managed watcher between full ticks, using a one-second requested cadence.
**This is one synchronous work loop inside asyncio, not an independent exit
service.** Long feed, agent, and broker calls can delay the next watcher poll.
The watcher makes one batched quote read and one batched position read per poll —
constant for one to three open brackets — and reserves the portfolio refresh's
four calls per full tick. Under the 60/30 s trial budget the manager computes
1.15 seconds; the one-second target needs about 68 calls/30 s. Other reads
sharing the quota still add latency. Risk/managed exits run before new bar-close
forecasting, but that ordering is not a continuous-protection guarantee.

## Stop safely

- `/pause` stops new entries but leaves the process managing existing positions.
- For a planned shutdown with positions, use `/pause flatten` or `/kill`, then
  confirm broker positions are flat, pending sells/buys are resolved, and bracket
  records are terminal. A command acknowledgement is not proof of a fill.
- `Ctrl+C` closes the local runtime and connections; it does **not** flatten the
  account or install broker-side stops.
- `kill -9`, a host sleep, or a crash removes managed protection until the runtime
  is running and recovery completes. Durable intents and lock release help
  recovery, not protection during downtime.
- If the broker is unavailable, an exit is halted, or the market is closed,
  flattening can be deferred. Keep the unresolved exposure visible; do not assume
  that stopping the process makes the position safe.

## Operator commands (Telegram)

Enable `notifications.telegram_enabled` and set the Telegram secrets. Commands
are accepted only from the configured chat. Offline commands are discarded at
startup so a stale flatten does not execute after restart.

| Command | Effect |
| --- | --- |
| `/pause` or `/pause stop_entries` | Block new entries; do not liquidate |
| `/pause cancel_orders` | Pause and cancel resting entry orders |
| `/pause flatten` | Pause, cancel entries, and request exits for all holdings |
| `/resume` | Clear operator pause/kill and re-arm the drawdown kill switch |
| `/flatten` | Request exits ahead of in-flight cycles; cancel entries |
| `/kill` | Flatten and block new activity until resume; deterministic exits remain available |

Use `/pause flatten`, rather than `/flatten` alone, when new entries must remain
blocked. Risk, flatten, and kill preempt affected bracket legs. Outstanding or
uncertain sells are reconciled before another sell can consume the same shares;
every exit is capped to the available long position. Entry budgets and stale
entry data do not cancel the exit obligation. Outside-session deterministic exits
queue as market-on-open when necessary.

Without Telegram, notifications are logged and `OperatorControls` is available
programmatically, but there is no remote operator command channel.

## When forecasts do not trade

Start with the stored reason, not by lowering a gate:

| Observation | Check |
| --- | --- |
| No probability records | Engine/enabled pair and restart; a completed 15-minute bar must arrive |
| `coverage_warning` | Scored/eligible leaderboard rows, quote and instrument freshness; no automatic all-universe fallback |
| `forecast_skipped` | Missing multi-session ATR, rejected cost floor, or missing recent evidence |
| `forecast_refused` or validation issues | QCA role, budget, timeout, parser, and supplied evidence IDs |
| Base-rate gate failure | 60 independent windows **and** 20 distinct days; 370-bar backfill alone is insufficient |
| EV/model contribution failure | Raw/base/blended EV, all-in costs, `llm_skill` objective, and weight |
| Direction failure | Raw direction must reach 0.53 and not contradict the bracket choice |
| Session-window failure | Horizon plus five-minute buffer must fit before regular/half-day close |
| Legacy holding/open bracket/unknown order | Existing position ownership and recovery; do not force a second entry |
| Entry-cap failure | Per-bar, per-session, open-bracket, leg-intent, competition, and token budgets |
| Drift pause/base fallback | Current scope and drift record; exits remain independent of forecasting |

The default `require_validated_skill: false` allows a configured prior weight
before a ready fitted model exists, provided base-rate and other entry gates pass.
Do not describe `llm_skill` alone as proof of measured predictive skill. Changing
screen, geometry, or forecaster version changes the calibration scope.

Every eligible stored forecast lineage can be labelled without placing a trade.
Not-yet-available future bars defer labelling; invalid paths produce unlabelable
records. An empty screen still allows pending labels and refits, but the current
runner returns before creating held-only monitoring forecasts on that bar.

## Recovery and connector problems

- **OAuth:** authorize the connector in Qoder. If using a probe to obtain a fresh
  authorization URL, remember it can proceed to paper orders once authorized;
  old authorization URLs in findings can expire.
- **Gateway outage:** broker reads fail closed and reconnect uses backoff. Check
  pending exits and positions after reachability returns; no broker-side stop is
  assumed during the outage.
- **Market-data quota:** quotes, klines, order books, and snapshots share one
  budget. A 2026-11-18 observation measured 30 calls/30 s (live `-11` beyond);
  on 2026-11-19 a sustained 62-call run at 2.0/s returned 0 errors, so the
  wrapper limiter runs a 60/30 s trial. A broker `-11` still halves the joint
  limit and starts a cooldown; read retries are bounded, and the trial reverts
  to 30/30 s if `-11` recurs. Order submissions are never automatically retried.
- **Unknown order/leg:** inspect the write-ahead intent, client ID, broker order ID,
  status, and actual position. Restart recovery matches these before attempting
  further action; ambiguity remains an entry block and may require operator
  confirmation or deterministic flattening.
- **Loss stop:** inspect risk observations and exposure before `/resume`. The
  daily-loss stop uses the prior-session-close baseline and rolls at the next
  regular open; resume does not manufacture a new bankroll.
- **Epoch change:** inspect adjustment-epoch/bar coverage and rebuild consistent
  history. Never combine pre- and post-adjustment windows to clear a data gate.

## Measurement and traceability

Weekly digests are written to `data/digests/digest-YYYY-MM-DD.txt` and delivered
through Telegram when configured, once per digest date. The default is Friday
after close. They separate strategy/control P&L and attribution from probability
forecast counts/actions, label outcomes/unlabelable counts, latest fit statistics,
drift, trade states, and label/trade realized R. The digest summarizes the latest
fit/drift; use stored records for a scope-by-scope review. Paper fills and configured
costs are not evidence of achievable live returns.

Offline tools (no broker orders):

```bash
uv run python scripts/leaderboard.py --summary
uv run python scripts/measure_horizon.py
uv run python scripts/calibrate.py --synthetic
uv run python scripts/audit_trace.py
uv run python scripts/dream.py status
```

The horizon command rewrites its Markdown/JSON findings from stored bars.
`calibrate.py` remains a legacy leaderboard-knob comparison tool; the probability
runner fits Brier weights from matured forecast labels internally.

Offline dream review is a separate, manual post-mortem: `scripts/dream.py run`
reconstructs completed forecasts and their matured labels, stages evidence-check
reminders, and writes a report; nothing is injected until an operator approves a
staged version **and** `probability.dreaming.live.enabled` is set true. See
[dreaming.md](dreaming.md) for the packet inputs, approval/disable/rollback
workflow, and evaluation guidance.

**The legacy trace audit is not a complete v2 acceptance test.** It expects a
stored proposal per decision, whereas managed legs have system-authored decisions
and trade links. A missing-proposal result can therefore identify an unsupported
v2 audit path rather than a lost forecast. Inspect the actual chain:

```text
order / order_intent (trade_id, leg, attempt)
  -> decision + decision transitions
  -> trade + trade transitions
  -> forecast (screen, geometry, base rates, gate trace, sizing)
  -> cited evidence / interpretation / source feed item

forecast -> forecast_label -> scoped calibration_fit
```

A deterministic exit need not have a fresh LLM proposal. Still investigate missing
trade, intent, forecast, or broker reconciliation links rather than dismissing all
audit failures.

## Supervised probability paper soak

1. Complete the startup/cutover checklist and document remaining broker-gate
   limitations, measured quote cadence, and managed crash exposure.
2. Verify Telegram pause/resume and entry mode; start before the regular open.
3. Monitor candidates, forecasts, no-action reasons, labels, and runtime alerts
   through the full session. Cold-start no-action is valid behavior, not a reason
   to weaken gates to force a trade.
4. If brackets open, verify fill-derived levels, partial fills, exit quantities,
   session-close behavior, and reconciliation. Exercise restart/failure cases
   offline before a supervised broker test; do not deliberately crash an
   unprotected account just to match a fixture.
5. After close, compare broker holdings/orders with local trade states, audit the
   v2 chain above, and review the digest when due. Record coverage actually
   observed; a session with no entries does not verify bracket execution.

The existing fake-broker/replay tests cover many of these cases, but they do not
replace measured broker behavior or establish that a real full-session soak has
completed.

## Where things live

| Artifact | Path |
| --- | --- |
| Program overview and pipeline | [README](../README.md) |
| Effective settings and cutover keys | [config/config.yaml](../config/config.yaml) |
| Credentials (gitignored) | `config/secrets.yaml` |
| Evidence, forecast, label, calibration, trade and order records | `data/evidence.sqlite3` |
| OS-held instance lock | `data/evidence.sqlite3.lock` |
| Weekly digests | `data/digests/` |
| Dream review reports | `data/dreams/` |
| Dream memory versions/proposals/runs | `data/evidence.sqlite3` (`dream_memory`, `dream_proposal`, `dream_run`) |
| Legacy replay comparisons | `data/replay-comparisons.jsonl` |
| Original broker findings | [gate-findings.md](gate-findings.md) and `.json` |
| Probability broker findings | [gate-findings-v2.md](gate-findings-v2.md) and `.json` |
| Horizon comparison | [horizon-findings-v2.md](horizon-findings-v2.md) and `.json` |
| Competition enforcement and counting limits | [competition-rules.md](competition-rules.md) |
