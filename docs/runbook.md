# Operator runbook — moomoo-bot paper runtime (S17)

Paper only. Every order goes to the single account pinned in
`broker.paper_acc_id` — currently `5827152` ("US Margin Account [Paper
Trading]", the generic test book; switched 2026-11-18). The competition book on
the current login is `5829978` ("Moomoo x Qoder AI Paper Trading Agent
Challenge") — restore that pin before the contest. The transport fails closed on
any other account. There is no live-trading path.

## Start

```bash
uv sync
cp config/secrets.example.yaml config/secrets.yaml   # fill in; gitignored
uv run python scripts/probe_gates.py                 # once per environment (see below)
uv run python -m moomoo_bot.runtime --once           # sanity: start, one tick, report
uv run python -m moomoo_bot.runtime                  # supervised loop
```

Startup order is a safety gate, not a formality: connect → portfolio refresh →
**intent-ledger reconciliation** (`execution.recover()`) → kline backfill. The
order gate stays locked until reconciliation completes, so a restart can never
double-submit an order that was in flight during a crash.

**One instance per store.** The runtime holds an OS-level lock on
`<store>.lock` (next to `data/evidence.sqlite3`). A second start against the same
store exits with an error before connecting. The lock is released by the OS even
on `kill -9` — there is no stale lock to clean up.

Secrets (`config/secrets.yaml`): `qoder_cloud.api_key` (Qoder personal access
token) for the moomoo MCP proxy and QCA agents; `telegram.bot_token` + `chat_id` for
notifications and commands; `alpaca.api_key_id` + `api_secret_key` for the
Alpaca News feed (read-only market data; no Alpaca trading). Secrets never enter
agent context, config snapshots, or logs.

## Stop

- `Ctrl+C` — clean shutdown; the loop closes the broker session and the store.
- `kill -9` — safe by design: the lock releases, and the next start reconciles
  intents against broker open orders/positions before anything may submit.
  Ambiguous matches block that ticker's entries and raise a safety-critical
  cycle + alert; they are never blindly resubmitted.
- `/kill` over Telegram — cancels queued cycles, abandons pending decisions,
  cancels resting entry orders, exits all positions, blocks new entries.

## Operator commands (Telegram)

Set `notifications.telegram_enabled: true` and fill `telegram.bot_token` /
`telegram.chat_id` in secrets. Commands are accepted **only from the configured
chat**; anything else is ignored. Commands queued while the bot was offline are
discarded at startup — a stale `/flatten` never fires on restart.

| Command | Effect |
| --- | --- |
| `/pause` or `/pause stop_entries` | Blocks new entries. Does **not** liquidate. |
| `/pause cancel_orders` | Pause + cancel resting **entry** orders (risk exits untouched). |
| `/pause flatten` | Pause + cancel entries + exit all positions. |
| `/resume` | Clears pause and kill, re-arms the drawdown kill switch. |
| `/flatten` | Exits all positions ahead of in-flight cycles; entries cancelled. |
| `/kill` | Flatten + block everything until `/resume`. |

Risk-reducing exits bypass pause, kill, the daily-loss stop and stale-data
blocks (§9.4) — they queue instead of being trapped. Outside-session exits are
recorded as queued market-on-open.

Without Telegram configured, notifications are logged (`[control]`, `[alert]`,
`[digest]` lines) and controls are still available programmatically via
`OperatorControls` — but there is no remote command path, so configure Telegram
before any unattended session.

## Connector re-auth (moomoo MCP)

There is no local OpenD gateway; the broker talks to the moomoo MCP server
through Qoder's proxy. If the connector's OAuth consent lapses:

1. Run `uv run python scripts/probe_gates.py` — it prints the authorization URL
   (also recorded in `docs/gate-findings.md`).
2. Approve the moomoo connector in Qoder, or open the printed URL.
3. Re-run the probe. All 9 §17.2 gates must pass (or their documented fallback
   applies) before a supervised session.

An unapproved consent is a **stop condition**, not a gateway fault: the runtime
does not treat it as a reconnectable outage. While the gateway is genuinely
down, the system is in no-new-entries mode, broker reads fail closed, and
reconnect is supervised with backoff. Exits already queued still drain when
reachability returns; outside-session exits queue as MOO.

### Gate fallbacks applied (audited 2026-11-18, all gates still pending)

| Gate | Fallback | Where applied |
| --- | --- | --- |
| 2 client IDs | Intent-ledger reconciliation mandatory; ambiguous matches need operator confirm, block that ticker | `execution.recover()` (:622), `operator_confirm` (:670) |
| 3 fractional | Whole-share rounding unless fractional verified; min notional guards dust | `validation.py:148–154` |
| 4 fees | Explicit fee model; `fee_per_order: 0.0` placeholder, results gross of fees | `config.yaml` execution.cost_model, measurement.fee_model |
| 5 latency | `state_stale_seconds: 60` blocks entries on stale snapshots | `config.yaml` state block |
| 6 extended hours | `allow_extended_hours: false`; outside-session exits queue MOO | `config.yaml:12`, `execution.submit_moo_exits` |
| 7 cancel | Expiry + partial-fill policy use cancel; DAY TIF | `execution.poll_orders` |
| 8 rate limits | One shared market-data quota covers quotes, klines, order books and snapshots. Measured 2026-11-18 at 30/30s (live `-11` beyond); raised to a 60/30s trial on 2026-11-19 after a sustained 62-call run at 2.0/s returned 0 errors. Any `-11` ⇒ joint bucket halves + cooldown, bounded read retry, orders never retried; revert to 30/30s if `-11` recurs | `config.yaml` broker.rate_limits, `rate_limit.py` |
| 9 calendar | Local table authoritative; mismatch logged, conservative closed wins | `calendar.py:159–170` |

Re-audit after the probe passes: a passed gate may relax its fallback (e.g.
fractional shares, real fees), and the change goes through a logged replay
comparison like any other knob.

## Resume after a kill switch / loss stop

- Drawdown kill switch (`risk.max_drawdown_pct`, 10% from peak equity) and the
  daily-loss stop (3% from prior 16:00 ET close) block **entries only**.
- Investigate first: `uv run python scripts/leaderboard.py --summary`, the
  decision log in `data/evidence.sqlite3`, and the alert history.
- `/resume` clears operator pause/kill and re-arms the validator kill switch.
  The daily-loss window resets at the next 09:30 ET open on its own.
- Risk-engine auto actions (reduce/close) are never cancelled or reversed by an
  orchestrator cycle — an advisory review may follow, not a veto.

## Digest and measurement

- Weekly digest: after the close on `measurement.digest_weekday` (5 = Friday,
  ISO weekday), written to `data/digests/digest-YYYY-MM-DD.txt`
  (`measurement.digest_dir`) and sent as a `[digest]` Telegram message.
  Exactly once per date — the stored `digest` record survives restarts.
- Contents: strategy vs buy-and-hold control (and optional SPY arm) with a
  confidence interval, decisions by lane/outcome, attribution leaders/laggards,
  token cost per decision, risk actions, best/worst 3 decisions with cited
  evidence. No conclusion before 100 decisions / 60 trading days; paper fills
  are optimistic, so results are framed as an **upper bound on edge**.
- Replay comparisons (calibration evidence): `data/replay-comparisons.jsonl`.

## Liveness and failure behavior

- Liveness alert if no cycle, ping, or risk evaluation completes within
  `notifications.liveness_alert_minutes` (60) during a session.
- A tick that raises is alerted and the loop continues — one bad tick never
  ends the supervised run.

| Failure | Behavior |
| --- | --- |
| Cloud agent timeout/invalid output | Retries, then one repair, then abstain; logged. Never blocks an exit. |
| Gateway drop mid-cycle | No-new-entries; stale snapshot blocks entries; supervised reconnect. |
| Crash mid-order | Restart reconciles the intent ledger before any submission. |
| Stale/missing data | Affected entries blocked; risk exits queue (MOO outside session). |
| Token budget exhausted | Cost governor demotes fast lane at 80%, stops new cycles at 100%; exits continue. |
| Telegram outage | Send/poll failures logged; trading unaffected. |

## Unattended paper soak (S17 task 5)

1. `scripts/probe_gates.py` passes; confirm `docs/gate-findings.md` fallbacks
   are reflected in config (notably `fee_per_order` from gate 4,
   `allow_extended_hours` from gate 6, rate limits from gate 8).
2. Telegram configured; `/pause` and `/resume` verified against the running bot.
3. Start before 09:30 ET; let it run the full regular session unattended.
4. During the session: watch `[alert]` traffic; check
   `scripts/leaderboard.py --summary` at a scheduled review.
5. After the close: verify the digest landed (Friday), then audit traceability —
   every executed order must chain order → decision (with config snapshot and
   transitions) → proposal → cited evidence → interpretation → source feed item:

   ```bash
   uv run python scripts/audit_trace.py            # exit 1 on any broken link
   ```

6. Review the decision log for abstains/rejections with reasons — nothing
   should be silent. Record findings next to the gate-findings doc.

## Where things live

| Artifact | Path |
| --- | --- |
| Evidence store (append-only, bitemporal) | `data/evidence.sqlite3` |
| Instance lock | `data/evidence.sqlite3.lock` |
| Weekly digests | `data/digests/` |
| Replay comparisons | `data/replay-comparisons.jsonl` |
| Gate findings | `docs/gate-findings.md` / `.json` |
| Competition rules + enforcement map | `docs/competition-rules.md` |
| Effective config | `config/config.yaml` (hot-reloaded; next cycle/bar) |
| Credentials | `config/secrets.yaml` (gitignored, never in agent context) |