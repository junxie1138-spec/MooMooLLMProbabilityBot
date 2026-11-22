# Offline dream review

A separate, manual post-mortem pass over **completed** probability forecasts. It
looks for repeated evidence-use mistakes and proposes short, general reminders.
It is never part of the tick, watcher, bar-close, risk, or execution path.

What it is not:

- not a second calibration loop — Brier scores, weights, and drift remain the
  only owners of probability trust;
- not a rule engine — proposals are text reminders with no thresholds, sizing,
  prices, gates, or orders;
- not a trade review — the matured forecast label is used, never trade P&L;
- not automatic — a run stages notes, a human approves them, and a separate
  config flag is still required before any note reaches a prompt.

## Data used

A review case joins existing immutable records:

```text
forecast (lineage head, newest non-superseded)
  evidence_ids -> interpretation records (strictly admitted before as_of)
      -> source_item_id -> feed_item (title/times/excerpt, reviewer-only)
  base_rate_snapshot_id -> base_rate_snapshot (if recorded)
  calibration_weights.w_model recorded on the forecast (never today's fit)
forecast_label (subject = forecast record id, matured and recorded <= cutoff)
```

Each case shows the exact summaries the forecaster received (the
`reasoning_summary[:400]` from `recent_evidence`), the IDs it cited versus all
IDs it was supplied, and its rationale/probabilities. The base rate and weight
appear only if recorded with the forecast; blended probabilities are computed
from those contemporaneous numbers. The label sits in a separate
`retrospective` section marked `not_visible_to_forecaster`.

The packet is skipped, not guessed, when:

- the forecast is unlabeled, unlabelable, or its label was recorded after the
  cutoff;
- a supplied interpretation record is missing, belongs to another ticker, or
  was admitted at/after the forecast;
- model probabilities, direction, rationale, supplied IDs, or cited IDs are
  missing/invalid, or a cited ID was not supplied;
- the evidence packet exceeds the per-case cap or the per-ticker/total caps.

Every skip is counted with a stable reason in the run report.

## Workflow

Register `qoder-agents/dream-reviewer` as a QCA agent, bind the skill, put its
`agent_id` in `agents.dream_reviewer` in `config/config.yaml`, and set
`agents.dream_reviewer.enabled: true`. The shipped default is `false`; until
both are set, `scripts/dream.py run` refuses to dispatch and records nothing
(read-only commands still work).

Run manually, preferably after the close:

```bash
# review completed forecasts before the cutoff (defaults to now)
uv run python scripts/dream.py run --cutoff 2026-11-21T21:30:00Z

# read data/dreams/dream-<timestamp>.md, then approve the staged version
uv run python scripts/dream.py approve 4

# optional: allow approved notes into prompts (restart the runtime after)
#   probability.dreaming.live.enabled: true

uv run python scripts/dream.py status
uv run python scripts/dream.py disable --reason "review quality"
uv run python scripts/dream.py rollback 2
```

A running process keeps its preloaded memory snapshot: `approve` and `disable`
take effect only after a runtime restart. That is deliberate — a live prompt
never changes mid-session.

Version semantics (append-only records under subject `memory`):

| State | Meaning |
| --- | --- |
| `staged` | generated from a run; inert; only the newest stage is pending |
| `active` | approved snapshot the runtime may preload, subject to the live flag |
| `disabled` | no notes injected; all versions remain readable |

- Staging never changes the active snapshot. At most one version may be pending
  at a time: a second stage is refused until the pending one is approved or
  disabled (that refusal is recorded as a failed run).
- Staging, approval, disable, and rollback take a cross-process OS lock on
  `<store>.dream.lock`; a concurrent dream-memory operation fails fast instead
  of forking the version chain.
- A supplied `now` earlier than the newest version's `created_at` is rejected,
  so approval cannot be backdated and version order stays monotonic.
- Approving a staged version appends a new active version; the stage is no
  longer pending and cannot be approved twice.
- Re-running the same batch does not add a second note: merge is by concept key,
  then by normalized text. The same key with different wording is reported as a
  conflict and is not staged. A full note list caps additions and reports what
  was capped.
- Rollback appends a new version restoring an older non-staged version; it never
  rewrites history. Disable appends a disabled state.
- Runs, proposals, and memory versions are separate record types
  (`dream_run`, `dream_proposal`, `dream_memory`). The pass never updates or
  deletes forecasts, labels, orders, trades, calibration, or evidence. A failed
  stage, merge, or report write is audited; the run record is always appended.

## Live prompt integration (single optional point)

When `probability.dreaming.live.enabled` is true:

- `ForecastRunner` preloads and validates the newest active memory **once at
  construction**. There is no store lookup, network call, or model call per
  forecast. A missing, malformed, disabled, or older-than-now snapshot yields
  the original prompt.
- `build_context` adds a small `review_notes` block with the memory version,
  fixed guidance ("general reminders, not evidence"), and at most
  `live.max_notes` short notes filtered by the note's optional basket tags.
  When the cap is smaller than the approved list, the newest approved notes are
  preferred, so a newly approved note is not starved by older ones. Each block
  note carries only its ID and text; tags stay in the audit/report.
- The block carries **no historical forecast/evidence IDs**. The forecaster
  still cites only currently supplied evidence; the existing parser rejects
  anything else and the bounded repair path is unchanged.
- Historical IDs stay in the reviewer audit record (an `extraction` record with
  `kind="forecast_review_notes"`, subject = forecast record ID, carrying
  `memory_version` and `note_ids`).
- A replayed forecast dated before a version's `activated_at` never receives
  that version, because the selection checks activation against the runner
  clock.
- Schema, probabilities, direction, rationale, citations, screens, geometry,
  base rates, blend weights, entry gates, sizing, and execution are untouched.

Set the flag to `false` (the shipped default) for report-only operation.

## Reviewer safety

The reviewer is a new QCA role (`dream_reviewer`) and an offline LLM. Its output
is untrusted:

- strict top-level/proposal schemas, length bounds, lowercase slugs;
- source forecast IDs must belong to the reviewed batch; evidence IDs must be
  historical evidence supplied in that batch; `supporting_cases` must match;
- notes are rejected if they read like buy/sell/order instructions, probability
  or weight changes with numbers (digits or spelled out), gate/threshold/config
  changes, stop/target/entry or sizing/trade instructions, evidence-suppression
  requests, if they name a reviewed ticker, or if they carry any other uppercase
  ticker-like token (common words and known acronyms excepted);
- only validated notes that survive human approval can be supplied to the live
  forecaster.

A run with zero proposals is valid and leaves memory unchanged. A reviewer
failure writes a failed run and a report, and leaves active memory untouched.

## Evaluation without self-confirmation

Keep the existing LLM-vs-base-rate experiment separate. To evaluate a note:

1. Compare the same forecaster with and without the approved note snapshot on
   matched point-in-time inputs from **later** bars.
2. Reuse the existing replay/evaluation harness; do not build a second one.
3. Keep every other setting unchanged and measure forecast skill (Brier/label
   outcomes) separately from paper P&L.
4. Never evaluate a note on the cases that created it and report that as
   out-of-sample improvement. Record the creation-case IDs in the note's audit
   fields and exclude them from the comparison.

## Config keys

| Key | Default | Purpose |
| --- | --- | --- |
| `probability.dreaming.report_dir` | `data/dreams` | Markdown reports |
| `...review.prompt_version` | `dream-review-v1` | Reviewer audit metadata |
| `...review.timeout_seconds` | `240` | Per batch dispatch timeout |
| `...review.max_cases` | `40` | Included cases per run |
| `...review.per_ticker_cap` | `3` | Per-ticker inclusion cap |
| `...review.max_evidence_per_case` | `20` | Skip larger evidence packets |
| `...review.batch_size` | `8` | Sequential reviewer batches |
| `...memory.max_notes` | `12` | Hard active-note list cap |
| `...live.enabled` | `false` | Separate prompt-injection opt-in; only a real boolean or an explicit `"true"`/`"1"`/`"yes"`/`"on"` string enables it (quoted `"false"` stays off) |
| `...live.max_notes` | `3` | Notes per forecast prompt |
| `...live.max_note_chars` | `240` | Per-note prompt cap |

Agent: `agents.dream_reviewer` (`agent_id`, `agent_version`, `prompt_version`,
`model`, `enabled`; shipped default `false`). The runtime never constructs this
role; only `scripts/dream.py` does, and only when `enabled` is true.

## Files

- `src/moomoo_bot/dreaming/` — packet reconstruction, proposal validation/merge,
  memory versions, offline reviewer call, service, report renderer.
- `scripts/dream.py` — one-shot CLI (run/approve/disable/rollback/status).
- `src/moomoo_bot/probability/forecaster.py` — preloaded snapshot + optional
  `review_notes` block + audit record; no other live changes.
- `qoder-agents/dream-reviewer/SKILL.md`, `docs/qca-agent-prompts.yaml`,
  `qoder-agents/probability-forecaster/SKILL.md` — agent contracts/prompts.
- `tests/test_dreaming.py` — deterministic acceptance coverage.
- [Synthetic sample report](dreaming-sample-report.md) — fixture output, not a
  live run.
