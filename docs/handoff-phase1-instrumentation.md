# Handoff: Phase 1 probability instrumentation

**Status:** Review-cleared. 21 adversarial review rounds; final verdict CLEAN for this instrumentation-only set.
**Scope:** Measure the forecast/selection loop. Do not change any trading decision.
**Not in scope:** the Phase 2 selection features (unenterable/exclusion filter, coverage rotation, dispatch-policy scope marker). Do not implement or enable them here.

---

## Role

You are implementing a small, review-cleared instrumentation change in a live paper-trading bot. The bot trades a moomoo contest paper account. The probability engine selects up to five names per bar close, asks an LLM for a forecast, runs deterministic policy gates, and only then may open a bracketed trade.

The owner's concern is that the same names are forecast forever while new tickers never get a chance. The measurements below confirm that loop is real, but Phase 1 is **instrumentation only** — it records why each candidate was or was not forecast and why a parked trade is parked. It must not alter selection, sizing, gates, calibration weight, or the probability decision.

## Repository and environment

- Root: `C:\Users\aiden\OneDrive\Documents\Work\MooMooLLMProbabilityBot`
- Shell: Windows Git Bash
- Python: `.venv/Scripts/python.exe`
- Run tests with: `.venv/Scripts/python.exe -m pytest`
- Read-only evidence store:
  `file:data/evidence.sqlite3?mode=ro&immutable=1&uri=true`
  (`mode=ro` alone fails because the live WAL is open; `immutable=1` ignores the WAL, so it can miss the newest ~100 records. For a study, copy `.sqlite3`, `.sqlite3-wal`, `.sqlite3-shm` to scratch and open the copy.)

Pipeline per bar close:

```
Leaderboard.refresh (row set only; rank never authorizes or sizes)
  -> probability.candidates selects up to 5
  -> evidence -> geometry -> base rates
  -> probability_forecaster (LLM)
  -> deterministic policy gates
  -> ProposalValidator
  -> BracketManager.open_trade
```

Key files:

- `src/moomoo_bot/probability/candidates.py` — selection and allocation.
- `src/moomoo_bot/probability/runner.py` — per-bar orchestration, `_run_candidate`, `_decide_and_enter`.
- `src/moomoo_bot/probability/forecaster.py` — evidence query, prompt, budget/concurrency, outcome.
- `src/moomoo_bot/probability/policy.py` — gates, sizing, `record_policy`, `entry_caps_report`.
- `src/moomoo_bot/probability/brackets.py` — bracket state, `poll`, `state`, `entries_blocked`.
- `src/moomoo_bot/probability/calibration.py` — `FitScope`, fitting, drift.
- `src/moomoo_bot/runtime.py` — tick, `bar_close`, `poll_feeds`, execution drain.
- `src/moomoo_bot/store/schemas.py` — `RECORD_TYPES`, `Forecast`, `CalibrationFit`.
- `src/moomoo_bot/store/hashes.py` — `screen_hash`, geometry hash, fit-scope hash.
- `config/config.yaml` — configuration; **do not add keys in Phase 1**.

## Measured context (do not re-litigate)

- 139 forecast lineages, 0 buys, 0 `trade` / 0 `order_intent` rows.
- 10 of 41 tickers have ever been forecast.
- 243 skips: 163 no evidence, 73 window, 7 no ATR.
- `EV_calibrated_r` is −0.036 to −0.205R against `min_edge_r = 0.15`; `min_edge` fails 139/139, `model_contribution` fails 133/139.
- All 21 stored calibration fits have `w_model == prior_w == 0.5`; max `n_windows` 24 (< 60, so calibration is still pinned to the prior).
- Baseline suite has known stale cutover pins (memory records 1490 pass / 27 known stale failures as of 2026-11-20). Re-run and record the current baseline; do not treat unrelated pre-existing failures as regressions. Fix the four stale assertions listed in S3.

**Conclusion:** the loop is real, but it is not why the bot does not trade. The model is negative-EV versus base rates. No selection change can close that gap. Do not lower `min_edge_r`.

## Hard constraints

1. **No config key/value changes.** `config.hash` must be byte-identical to the committed baseline. `probability.policy.require_base_rates` at `config.yaml:79` stays; mark it dead with a YAML comment only.
2. **No selection/order/sizing/risk/gate/calibration-weight changes.** Do not touch `candidates.py`, `sizing.py`, `risk.py`, `geometry.py`, `min_edge_r`, `entry_caps_report`, or `evaluate_policy`.
3. **Never write a row with `subject="portfolio"`.** The kill-switch scan reads that subject with no type filter and `limit=10000`; new rows would push the kill rows out of the window and fail the switch open.
4. **Do not change `_run_candidate`'s signature.** Tests monkeypatch `_run_candidate(row, *, screen, now, out)`. Do not change its `bool` return or the `attempted`/backfill order.
5. **All new bookkeeping is non-raising.** A report or ledger failure must not propagate into the tick or replace the bar-close payload.
6. **New `Forecast` payload keys must be defaulted in the same commit as both `Forecast(**payload)` sites** (`forecaster.py` and `policy.record_policy`). An undeclared key raises `TypeError`, escapes the forecast error handling, and loses the whole bar.
7. **Register new record types in one edit** across `schemas.RECORD_TYPES`, `tests/test_bars.py` (it asserts the exact set), and the replay trace only if specified.
8. **Do not import `bar_boundary` from `runtime` at module scope.** `runtime` imports the runner, so that import is circular. Derive the bar-end value locally or use a function-local import.
9. **No Phase 2 names in Phase 1:** no `exclude_unenterable`, no `rotation_enabled`, no `dispatch_policy_state`, no policy marker, no new config section.

## Before you start

The working tree already changes live config (`paper_acc_id` and the basket list). Those changes move `config.hash` and `screen_hash`. Do not revert them and do not mix them into the Phase 1 commit.

1. Run `git status` and inspect the existing config diff. Create a separate commit (or a checkpoint the owner approves) for the live-config changes first.
2. Use that commit as the Phase 1 baseline so `config.hash` equality is well-defined.
3. Run the suite once and record the baseline pass/fail counts.

## S0 — Parked-trade report

**Files:** `src/moomoo_bot/probability/brackets.py`, `src/moomoo_bot/runtime.py`, `config/config.yaml` (comment only), tests.

### Purpose

Tell the operator, on every bar close, whether the bracket watcher has a fresh positions/quotes read, what is parked, and whether entries are globally blocked. Today the watcher can be throttled, return before any read, and a parked/unknown bracket is invisible. The report must be honest about stale data and must never issue a broker read or mutate watcher state.

### Changes

**`brackets.py` — `poll()`**

- Keep the signature and control flow exactly as today. Do not add a parameter and do not forward a tick clock. `now = self._now()` continues to drive session/throttle/`_last_poll`.
- Stamp `polled_at` and `last_read_at` with the poll's own clock (`self._now()`).
- Return a **superset** of today's dict. Keep these keys and values unchanged:
  - `status`: exactly `"ok" | "throttled" | "outside_session"`.
  - `interval_seconds`, `actions`, `open_trades`.
- Add:
  - `poll_status`: `"throttled" | "outside_session" | "no_active_trades" | "read_ok"`.
  - `active_count`: the active-set count on the read path only; `None` on throttled/outside_session.
  - `positions_ok`: `None` if no positions read was issued; otherwise the read result.
  - `quotes_ok`: `None` if no quotes read was issued; otherwise the read result.
  - `last_read_at`: `None` until the first successful positions+quotes read; otherwise that read's timestamp.
- Compute all new bookkeeping inside a `try/except Exception` with a log-once. It runs at `runtime.py:661`, ahead of the bar close and the execution drain; it must never raise.
- Use the active-set definition at `brackets.py:358-360`, not the open/closing-only count at `:346-348`, for `active_count`.

**`brackets.py` — report method**

- Add a method outside `state()`. Do **not** call `state()`: it calls `effective_quote_interval`, which mutates `_degraded_interval` (`brackets.py:334-335`).
- Consume the **last poll snapshot**. Do not issue a broker read inside `bar_close`.
- Print:
  - `poll_status`, `polled_at`, and the batch stamp (the batch is taken before `_recover_trade`, so say so).
  - `batch_active_count` and the live count from `_current_state()` / `_open_trades()`.
  - `entries_blocked()`.
  - The parked set: trade state `error`/`unknown` and no position.
  - `no_active_trades` only when the last poll was `read_ok` and the active set was empty.
  - `read_failed` only when the last poll was `read_ok` and the positions read returned `None`.
  - `unknown_stale(<age>)` when the last read is stale. Compute age as `self._now() - last_read_at`, using the same clock as the poll. **Never** use the `bar_close(now=...)` argument; it predates the poll, so the age would go negative. Until `last_read_at` exists, print `unknown_stale: None`, not an age.
- Every position/quote-derived field is `None` unless `poll_status == "read_ok"` and that read is not `None`.
- Never touch `_last_poll` or `_degraded_interval`. Never append a record.

**`runtime.py` — call site**

- Call the report inside `Runtime.bar_close` immediately after `runner.on_bar_close` (`runtime.py:474`), **inside** the `probability_runner` / `brackets is not None` scope (`runtime.py:238`, `:473-475`), and **before** `out` is built (`:480`).
- Wrap the call in its own `try/except Exception` with a rate-limited alert. Do not attach anything to `out`; print/log only.
- If `on_bar_close` raises, the report is skipped. Document that; the existing error path at `:663-669` still fires.

**`config/config.yaml`**

- Add a comment only: `probability.policy.require_base_rates` is dead; do not wire it. Do not remove the key (a contract test requires its presence).

### Tests

- For all three branches (throttled, outside_session, normal read), the filtered dict
  `{k: v for k, v in poll.items() if k in ("status", "interval_seconds", "actions", "open_trades")}`
  equals the pre-change dict.
- A throttled tick reports `active_count is None`, `unknown_stale`, and never `no_active_trades`.
- A report failure cannot replace the bar-close payload.

## S1 — Evidence scan break

**File:** `forecaster.py` (`recent_evidence`).

### Change

The query is ordered `recorded_at DESC, seq DESC`. Today an expired row is skipped with `continue`. Make the age cutoff the only `break`.

- Keep the ticker filter and the `strict_before` check as `continue`.
- Do **not** add `since=`: the store filters `effective_at`, not `recorded_at`.
- Do **not** rewrite the query to `subject=ticker`: the subject is the source-item id; the ticker is in `payload["ticker"]`. That rewrite would return zero evidence.
- Do not claim a latency win. `store.query` still materializes up to 2000 rows before the loop; the break only shortens the Python loop.

### Tests

- A row at exactly `now` is excluded; two older rows are returned.
- With an instrumented/monkeypatched iterable, scanning stops at the first expired row.
- No clock change.

## S2 — Forecast-attempt ledger

**Files:** `src/moomoo_bot/probability/runner.py`, `forecaster.py`, `src/moomoo_bot/store/schemas.py`, `tests/test_bars.py`, new runner test.

### Purpose

Record why each candidate did or did not get a forecast, so the next review can measure the loop instead of guessing. Nothing reads this ledger in Phase 1.

### Record

New type `forecast_attempt`, subject = ticker. Payload:

- `outcome`: `dispatched`, `skipped:<no_atr|no_evidence|off_window|geometry_rejected|other>`, `refused:budget`, `refused:concurrency`, `failed:agent`, or `failed:other`.
- `bar_end`: derived **locally** from `now`; audit-only. Do not forward it through the frozen signature and do not import `bar_boundary` at module scope.
- `evidence_digest`.
- `last_attempt_at`.
- `repair_refused`: bool, default `false`.

### `_run_candidate`

- Add **one** `finally` covering every early return. Put the append and any previous-anchor read inside an inner `try/except Exception` + log. The `finally` must not raise, must not change the `bool` return, and must not change `attempted`/backfill order.
- For a non-forecast body exception, record `failed:other` and **re-raise**. Swallowing it would keep looping candidates after a partial failure and suppress the existing bar-close error/alert.
- Add a test that `_run_candidate`'s bool is identical with the ledger on and off for skip, refusal, agent-failure, and success paths.

### Refusal types

- Add `RequestBudgetExhausted(ForecastError)` at the budget refusal in `forecaster.py` (message must keep `"request budget"`).
- Add `ConcurrencyRefused(ForecastError)` at the concurrency refusal (message must keep `"max_concurrent"`).
- Raise them unconditionally. Existing `except ForecastError` handlers catch subclasses, so behavior is unchanged; `ConcurrencyGuard(0)` remains the base class.
- In the existing `except ForecastError` branch in `runner.py`, record `refused:<type>` from the **locally captured exception type**. Do not classify by message text.
- Record `failed:agent` only when `ForecastOutcome.agent_failed` is true.

### `ForecastOutcome`

Add two defaulted fields:

- `agent_failed: bool = False` — set at the existing local agent-failure site.
- `repair_refused: bool = False` — set at the repair-path refusal. Record `repair_refused=True` with `outcome=dispatched` when the repair path refused, so the gap is visible.

The dataclass is constructed by keyword in one place; defaults preserve every caller.

### Registration

- Append `forecast_attempt` to `schemas.RECORD_TYPES`.
- Add it to the exact-set assertion in `tests/test_bars.py` in the **same edit**.
- Leave the replay `probability_trace` type list unchanged.
- Keep existing skip/refuse rows.
- No gate reads this type. No `subject="portfolio"`.

## S3 — Calibration metadata

**Files:** `src/moomoo_bot/store/schemas.py`, `forecaster.py`, `runner.py`, `policy.py` (no logic change), tests.

### `selection_policy_version`

- Add `selection_policy_version: str = ""` to `Forecast` and `ForecastRequest`.
- In Phase 1 it is a **constant `""`**; no selection flag exists yet.
- Write it into the forecast payload at the metadata write site, after `build_context`. Do **not** add it to `build_context`; the prompt bytes must not change.
- Pass it to `CalibrationFit`.
- It must not enter:
  - `FitScope`, `FIT_SCOPE_KEYS`, `fit_scope_hash`
  - the `by_scope` key in `runner._calibration_rows`
  - `build_context`
  - measurement's calibration digest whitelist
- Add it to `_calibration_rows`; never read it in `evaluate_policy`.

### `selection_policy_versions`

- Add `selection_policy_versions: list[str] = field(default_factory=list)` to `CalibrationFit` so `CalibrationFit(**fit)` stays valid.
- Do not add it to `FitScope`; extra fit keys are ignored by the scope comparison and `select_rows`.

### No scope-reset writer

Do **not** add a `probability_scope_reset` writer or record type in Phase 1. No flag can change dispatch, so no event can justify it. If the name must be reserved now, register it in one edit and document `supersedes_fit_id` as a **payload** key, never the envelope `supersedes` (the envelope requires the same type and subject).

### Stale pins

Fix all four known stale assertions:

- `tests/test_probability_s8.py:915-919`: shipped `engine=probability`, `probability.enabled=true`, `orchestrator.research_cycle.enabled=false`.
- `tests/test_probability_contracts.py:135-141`: `research_cycle_enabled` must be `false` for the shipped config.

Test-only; no runtime effect.

## S4 — Geometry study (offline only)

- Study only. Do not change `min_sl_bp`, `max_sl_bp`, `horizon_bars`, `min_edge_r`, or any live geometry path.
- Do not open the live evidence store read-write. `EvidenceStore` issues DDL/PRAGMAs. Copy `.sqlite3`, `.sqlite3-wal`, `.sqlite3-shm` to scratch and open the copy, or use an immutable read-only URI.
- Do not touch `config/config.yaml`.

## Implementation order

1. **Baseline:** commit/checkpoint the existing live-config edits; run the suite; record counts.
2. **S1** (smallest, set-equivalent).
3. **S2** (ledger + refusal subclasses + outcome fields).
4. **S3** (metadata + four stale pins).
5. **S0** (poll snapshot + report).
6. **S4** (offline study, separate; no runtime impact).

Do not combine Phase 1 with Phase 2. Do not add config keys. Each commit should leave the suite at the baseline plus fixed pins.

## Verification

Run and record:

```bash
.venv/Scripts/python.exe -m pytest
```

Then verify by inspection/search:

- No new config keys; `config.hash` equals the baseline. (Phase 1 adds no keys.)
- No `subject="portfolio"` in new code.
- No `exclude_unenterable`, `rotation_enabled`, `dispatch_policy_state`, or policy marker.
- No module-scope `from ..runtime import bar_boundary`.
- The report does not call `state()`.
- `_run_candidate` signature unchanged.
- New `Forecast` keys are defaulted at both `Forecast(**payload)` sites.
- `forecast_attempt` is in `RECORD_TYPES` and the exact-set test.
- The prompt context still contains only the config hash; `selection_policy_version` is not in `build_context`.

Read-only data check before/after:

- 0 `trade` / 0 `order_intent` (Phase 1 cannot create either).
- 278 `forecast` rows = 139 lineages; 10 tickers.
- 21 fits, all `w_model == prior_w == 0.5`.
- No `forecast_attempt` rows before the run.

## Acceptance criteria

- The only diff is audit/report output: a poll superset, a bar-close print/log, a rate-limited alert, a `forecast_attempt` ledger nothing reads, defaulted `selection_policy_version` / `selection_policy_versions` / `agent_failed` / `repair_refused` fields, and a set-equivalent faster evidence scan.
- No change to `config.hash`, `screen_hash`, `FitScope`, selection order, sizing, risk caps, calibration weight, any gate, or the prompt.
- A report or ledger failure cannot lose a bar.
- The book still has 0 buys and negative EV. Phase 1 only measures the loop.

## Known optional polish (audit-only; do not block)

- A repair-path `AgentError` records `dispatched` with `agent_failed=False`; the row is under-informative.
- An exception raised out of `_decide_and_enter` is labeled `failed:other` even though the forecast was dispatched.
- The S0 report is skipped when `on_bar_close` raises; the existing alert still fires.

## Deferred: Phase 2 (do not implement)

For context only. These are deliberate population changes, not instrumentation:

- Exclude unenterable names (held positions + live trade states) from `valid`.
- Rotate coverage across candidates that lost the global five-slot allocation.
- Persist a one-way dispatch-policy marker so scope never reverts.

Enabling any of them changes the forecast population (basket-top-5 names that lost the slot, not rank 6+), starts a new `FitScope`, can produce the first buys, and cold-starts the drift gate. Keep them off until EV is positive and the drift/scope plan is accepted.
