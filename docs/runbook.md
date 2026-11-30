# Operator runbook — directional paper runtime

Paper only. Every order goes to the single account pinned in
`broker.paper_acc_id` — currently `5830191` ("Moomoo x Qoder AI Paper Trading
Agent Challenge", the contest book). The live transport refuses any other
account id, including the `5828025` normal paper book, because
`ALLOWED_ACCOUNT_ID` in `broker/moomoo_mcp.py` is hard-coded. It uses Qoder's
MooMoo MCP proxy, not a local OpenD gateway.
Broker positions and fills are the authority. There is no real-money trading path.

The runtime has one entry strategy: the deterministic directional scan. There is
no legacy engine, no strategy selector, and no shadow path. Do not look for a
switch to change that.

See the [README pipeline](../README.md#pipeline-flowchart) and
[current limitations](../README.md#current-limitations-versus-the-design-documents)
before treating a design-document requirement as an operational guarantee.

## Before starting

1. Confirm `strategy.engine: probability` and `probability.enabled: true` in
   [config](../config/config.yaml). `ConfigManager` rejects any other engine and
   retains the previous configuration on a rejected hot reload.
2. **Set the contest cutoff.** The contest documents do not publish one, so the
   operator owns `probability.directional.contest_cutoff_et`; the checked-in
   value is `"16:00"` ET, while an empty value makes every scan fail the
   `contest_cutoff` gate. The cutoff must still leave the four-bar horizon plus
   the five-minute close buffer before the session close. Exits never use it.
3. Run the offline suite: `uv sync`, then `uv run pytest -m 'not slow'` (and
   `uv run pytest` when time allows).
4. On first setup only, copy `config/secrets.example.yaml` to
   `config/secrets.yaml`; never overwrite existing credentials. The MooMoo
   connector needs OAuth consent. `qoder_cloud.api_key` is needed only for the
   advisory interpretation role and the portfolio-manager allocation review.
   **Exits never wait on QCA, news, or an LLM citation.** The portfolio manager
   (`agents.portfolio_manager`, pinned in `config.yaml`) is the single
   allocation authority: `probability.allocator.enabled` routes `allocate` and
   `repair` to it after every deterministic gate has already passed. It may
   decline, downsize, retain, or upsize the deterministic target weight inside
   the hard envelope, and choose a calibrated horizon; it cannot pick the ticker
   or side, change probabilities/EV, set price or quantity, or exceed the
   single-name, basket, 75% total-gross, cash, sector, cluster, or competition
   room. A timeout, error, malformed output, oversized weight or inconsistent
   `size_action` rejects the entry and records why; there is no fallback buy.
   The retired `portfolio_allocator` role must remain disabled; running both
   would create competing allocation authorities. The review handles long and
   short candidates alike. The shipped config has armed shorts since
   2026-11-27 (`shorts_enabled`, an operator-attested
   `short_capability_verified`, and a 5 bp/day borrow assumption), so a
   qualifying short is dispatched; if any of the three facts is later cleared,
   the short is rejected before dispatch. No runtime borrow probe is placed, no
   short entry has filled, and short proceeds are never treated as free cash.
   The estimator's horizon constant is
   authoritative; a mismatched
   `probability.directional.horizon_bars` fails closed instead of mixing a
   four-bar probability with a different exit horizon.
5. Configure Telegram notifications if you want remote pause/flatten. Commands
   are accepted only from the configured operator chat. Without Telegram there is
   no remote command channel, but the config-based entry halt below still works.
6. Review [v2 broker findings](gate-findings-v2.md) and
   [horizon findings](horizon-findings-v2.md). They are dated measurement
   artifacts; all 14 v2 gates remain pending and the horizon report has no
   measured windows. Reviewing them does not re-check today's credentials or
   account state.

**Both probes can place/cancel paper orders and attempt to flatten probe fills.**
Schedule them deliberately, without racing an active bot on the same account:

```powershell
uv run python scripts/probe_gates.py
uv run python scripts/probe_gates_v2.py
```

They rewrite their findings files. Review each measured result, unresolved gate,
and cleanup result; do not infer native protection or broker safety from a
successful process exit alone.

## Configure or clear the cutoff (PowerShell)

Set an HH:MM ET cutoff (example `14:45`) without reformatting the rest of the
file:

```powershell
$p = (Resolve-Path config\config.yaml).Path
$text = [IO.File]::ReadAllText($p)
$text = $text -replace '(?m)^(\s*contest_cutoff_et:\s*).*$', '${1}"14:45"'
[IO.File]::WriteAllText($p, $text, [Text.UTF8Encoding]::new($false))
```

Use `"15:45"` only if the full horizon and close buffer still fit before the
regular or half-day close. The setting hot-reloads on the next decision cycle;
the runtime logs `config reloaded hash=...`. A scan already stored for a
completed bar is replayed, not re-evaluated, so a cutoff or strategy-version
change takes effect at the next new bar boundary (at most one bar of delay on a
restart). Confirm the value took effect by reading the next new
`directional_scan` with `scripts/latest_scan.py`.

To halt new entries without touching existing positions, run the same command
with an empty value:

```powershell
$p = (Resolve-Path config\config.yaml).Path
$text = [IO.File]::ReadAllText($p)
$text = $text -replace '(?m)^(\s*contest_cutoff_et:\s*).*$', '${1}""'
[IO.File]::WriteAllText($p, $text, [Text.UTF8Encoding]::new($false))
```

Every subsequent scan fails `contest_cutoff` and records the first blocking
reason. Managed exits, protective stops, and operator/risk exits do not read the
cutoff and keep running. This is the supported non-Telegram halt; killing the
process is not, because it also stops managed exits.

## Start and runtime order

```powershell
uv run python -m moomoo_bot.runtime --once
uv run python -m moomoo_bot.runtime
```

**`--once` is not a dry run.** It connects, recovers state, runs one full tick,
and can submit orders. It then shuts down, so it must not be used as a sustained
watcher for an open managed bracket.

Startup acquires a single-instance lock, connects to the broker, refreshes the
portfolio, reconciles durable intents, recovers managed brackets, and backfills
bars. Unknown orders and unresolved protection block new entries and raise
alerts; they are not blindly resubmitted.

A directional tick processes:

1. Telegram commands, portfolio refresh, universe synchronization, and daily
   discovery when due; gap checks and completed-bar boundary detection.
2. Feeds, bounded interpretation, and event triggers (advisory; never an entry
   gate).
3. Deterministic risk evaluation and managed exits (ATR stop, four-bar time
   exit, session-close buffer, queued market-on-open exits).
4. On each new completed bar: bar storage, correlation, leaderboard features,
   the directional scan over every eligible `low_vol`/`high_vol` name, the
   strict net-EV gate, deterministic sizing, validation, and at most one paper
   entry per bar.
5. Execution drain/order polling, digest delivery, and liveness checks. The
   research cycle stays disabled and cannot buy.

Full ticks default to 15 seconds. The managed watcher polls between full ticks,
using a one-second requested cadence. **It is one synchronous work loop inside
asyncio, not an independent exit service.** Long feed, agent, and broker calls
can delay the next watcher poll. The watcher makes one batched quote read and one
batched position read per poll — constant regardless of open-bracket count — and
reserves the portfolio refresh's four calls per full tick. Under the 60/30 s
trial budget the manager computes 1.15 seconds; the one-second target needs
about 68 calls/30 s. Risk/managed exits run before the directional scan, but that
ordering is not a continuous-protection guarantee. There is no broker-side stop.

## Inspect the first decision

Run after the first full 15-minute bar closes; the command is read-only and never
connects to the broker:

```powershell
uv run python scripts/latest_scan.py
uv run python scripts/latest_scan.py --json
```

It prints the scan status, session/bar, strategy/model/config identity, the
cutoff (or `MISSING`), counts, the first blocking reason and failed gates, best
long and short with probabilities/support/gross/cost/net bp, the selected intent,
attempts, and the latest decision and trade state.

| Status | Meaning |
| --- | --- |
| `NO_SCAN` | No completed bar yet, or no scan record |
| `INSUFFICIENT_HISTORY` | Fewer than 60 prior-session windows across 10 sessions |
| `NO_EDGE` | Scored, but no side's net EV exceeded the 5 bp buffer |
| `SHORT_UNAVAILABLE` | Best theoretical side was short but a short fact is unset (feature switch, capability, or borrow rate); longs were still evaluated |
| `RISK_BLOCK` | An account/name gate (pause, cutoff, caps, drawdown, stale state) blocked entry |
| `ALLOCATION_NO_TRADE` | The portfolio manager reviewed a gate-passing candidate and chose no trade |
| `ALLOCATION_REJECTED` | The portfolio manager timed out, errored, or returned invalid output; the candidate was not submitted |
| `EXECUTION_REJECTED` | The final validator or broker rejected the submission |
| `ENTRY_SUBMITTED` | A paper order was submitted for the selected intent |

## Stop safely

- Telegram `/pause` or `/pause stop_entries` blocks new buys and leaves the
  process managing existing positions. This is the preferred halt when Telegram
  is configured. **`/pause` lives only in process memory: it is discarded on
  restart and is never persisted.** For a halt that must survive a restart,
  clear the cutoff in the config as shown above (the `contest_cutoff` gate then
  blocks every new entry while managed exits keep running), or re-issue
  `/pause` after each restart. Do not assume a pause issued before a restart is
  still in force.
- Without Telegram, clear the cutoff as shown above. Do not kill the process
  while a managed bracket is open: `Ctrl+C` closes the runtime and does **not**
  flatten the account or install broker-side stops, and `kill -9`, a host sleep,
  or a crash removes managed protection until recovery completes.
- For a planned shutdown with positions, use `/pause flatten` or `/kill`, then
  confirm broker positions are flat, pending sells/buys are resolved, and bracket
  records are terminal. A command acknowledgement is not proof of a fill.
- If the broker is unavailable, an exit is halted, or the market is closed,
  flattening can be deferred. Keep the unresolved exposure visible; do not assume
  that stopping the process makes the position safe.
- There is no command that switches the running process back to a legacy entry
  strategy, because no legacy entry path exists.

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
| `/flatten` | Request exits ahead of in-flight work; cancel entries |
| `/kill` | Flatten and block new activity until resume; deterministic exits remain available |

Use `/pause flatten`, rather than `/flatten` alone, when new entries must remain
blocked. Risk, flatten, and kill preempt affected bracket legs. Outstanding or
uncertain sells are reconciled before another sell can consume the same shares;
every exit is capped to the available long position. Entry budgets and stale
entry data do not cancel the exit obligation. Outside-session deterministic exits
queue as market-on-open when necessary.

Without Telegram, notifications are logged and `OperatorControls` is available
programmatically, but there is no remote command channel. Use the cutoff halt.

## When nothing trades

Start with the stored reason and gate trace, not by lowering a gate or tuning
until a trade appears:

| Observation | Check |
| --- | --- |
| `INSUFFICIENT_HISTORY` | Prior-session bars across at least 10 sessions and 60 non-overlapping windows; one adjustment epoch; SPY fallback behavior |
| `contest_cutoff` failed | Cutoff unset or invalid; set HH:MM ET as above |
| `horizon_fits` failed | Four-bar horizon plus five-minute close buffer does not fit before the regular/half-day close or the contest cutoff; check holiday/half-day calendar data, and do not disable exits |
| `fresh_quote` / `fresh_portfolio` failed | Stale or missing broker facts; refresh and confirm connector health |
| `costs_supported` failed | Missing side cost (borrow for shorts) or invalid configured cost; unknown costs are never zero |
| `ev_buffer` failed | `EV_net_bp` did not strictly exceed 5 bp, or gross did not cover costs; a high win rate with negative mean payoff does not qualify |
| `entry_caps` / `order_budget` failed | Per-bar, per-session, open-bracket, leg-intent, competition, or order-count limits |
| `unknown_orders` failed | Unresolved order state; inspect intents and reconcile before retrying |
| `SHORT_UNAVAILABLE` | A short fact is unset (switch, capability, or borrow rate); a blocked short never suppresses a valid long |
| `EXECUTION_REJECTED` | Final validator mismatch: identity, TTL, price drift, sizing, account, side, or broker rejection; inspect `entry_decision` |
| Fallback cell | Refined basket/rank cell was empty or thin; root/segment fallback is labelled in the scan |

A qualifying trade requires `EV_net_bp > 5.0` after entry and exit costs. The
scan records each required gate as passed, failed, or not evaluated; a missing
field can never pass by comparing equal.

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
- **Partial fill:** the remainder is cancelled and reconciled; protective exits
  cover the actual filled quantity. Do not resubmit the original order.

## Measurement and traceability

Weekly digests are written to `data/digests/digest-YYYY-MM-DD.txt` and delivered
through Telegram when configured, once per digest date. The default is Friday
after close. They separate simulated/replay results from broker fills and
summarize directional scan counts, trade states, and realized P&L. Paper fills
and configured costs are not evidence of achievable live returns.

Offline tools (no broker orders):

```powershell
uv run python scripts/leaderboard.py --summary
uv run python scripts/latest_scan.py
uv run python scripts/replay_directional.py --cutoff 15:45
uv run python scripts/measure_horizon.py
uv run python scripts/audit_trace.py
uv run python scripts/dream.py status
```

`replay_directional.py` reads recorded bars with SQLite `mode=ro`, runs the real
runtime and estimator in memory, and reports simulated (never broker) fills,
gross/net P&L, worst day, cash/market/top-ranked baselines, directional Brier,
and whether a clean holdout was declared. It refuses to run without an explicit
cutoff and is a development check, not a deployment waiting period or evidence
of profitability. `measure_horizon.py` rewrites the horizon findings from stored
bars.

The dream review is a separate, manual post-mortem. Nothing is injected until an
operator approves a staged version **and** `probability.dreaming.live.enabled` is
set true. See [dreaming.md](dreaming.md). It never authorizes an entry.

`audit_trace.py` checks the legacy proposal/citation chain; it does not fully
understand managed bracket legs and can flag them as missing proposals. For the
current path inspect:

```text
order_intent (trade_id, leg, attempt, client_order_id)
  -> entry_decision (scan_id, ticker, side, model/config/exit identity, gates)
  -> directional_scan (probabilities, support, costs, net EV, first blocking)
  -> trade + trade transitions (fills, stop, deadline, realized P&L)
  -> broker order and fill reconciliation
```

A deterministic exit needs no fresh QCA proposal and no directional scan. Still
investigate missing trade, intent, decision, or broker reconciliation links rather
than dismissing all audit failures.

## Supervised directional paper soak

1. Complete the startup checklist, set the cutoff, and document remaining broker
   and horizon-gate limitations, measured quote cadence, and crash exposure.
2. Verify Telegram pause/resume (if configured) and start before the regular open.
3. Monitor the first scan, blocking reasons, submitted/acknowledged/filled states,
   and runtime alerts through the full session. A session with no qualifying trade
   is valid behavior; do not weaken the EV buffer to force one.
4. If brackets open, verify fill-derived stop levels, partial fills, exit
   quantities, session-close behavior, and reconciliation. Exercise restart and
   failure cases offline before a supervised broker test; do not deliberately
   crash an unprotected account just to match a fixture.
5. After close, compare broker holdings/orders with local decision and trade
   states and run the read-only replay for the session. Record coverage actually
   observed; a session with no entries does not verify bracket execution.

The fake-broker/replay tests cover many of these cases, but they do not replace
measured broker behavior or establish that a real full-session soak has completed.

## Where things live

| Artifact | Path |
| --- | --- |
| Program overview and pipeline | [README](../README.md) |
| Effective settings | [config/config.yaml](../config/config.yaml) |
| Credentials (gitignored) | `config/secrets.yaml` |
| Evidence, directional scans, decisions, trades, orders | `data/evidence.sqlite3` |
| OS-held instance lock | `data/evidence.sqlite3.lock` |
| Latest scan report | `scripts/latest_scan.py` output |
| Replay report | `scripts/replay_directional.py` output |
| Weekly digests | `data/digests/` |
| Dream review reports | `data/dreams/` |
| Dream memory versions/proposals/runs | `data/evidence.sqlite3` (`dream_memory`, `dream_proposal`, `dream_run`) |
| Broker findings (v2, dated) | [gate-findings-v2.md](gate-findings-v2.md) and `.json` |
| Horizon comparison (dated) | [horizon-findings-v2.md](horizon-findings-v2.md) and `.json` |
| Competition enforcement and counting limits | [competition-rules.md](competition-rules.md) |
