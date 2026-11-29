# Dream-note benchmark (offline, post-session)

> **Retired forecaster:** the QCA probability forecaster agent has been retired
> (the runtime now uses the deterministic directional scan, which never asks an
> LLM). The offline counterfactual arm therefore cannot dispatch: a `run` that
> would need a new offline call stops with an error instead of calling another
> agent. Already-saved live arms and their stored results remain fully
> reportable (`report`), and a run whose cases are all already saved or
> no-treatment can still complete without any model call.

Measures whether the notes the dreaming system injects into forecasts actually
help. Paired design: the **live forecast is one arm** (reused, never rerun); at
most **one offline counterfactual** comes from the same frozen input packet.

| live had notes | treatment | offline call |
| --- | --- | --- |
| yes | control (notes removed) | 1 |
| no, notes would apply | dreaming (frozen notes added) | 1 |
| no, nothing applies | none | 0, counted as no-treatment |

The live arm is identified from the recorded `forecast_review_notes` audit
(note IDs actually applied), not from today's feature flag.

Runs after the US session, writes only to its own results store
(`data/benchmark_results.sqlite3` by default; override with `--results PATH`
after `run` or `report`), never to the evidence store. It does not initialize a
broker client, submit orders, publish memory, update calibration, or write
trading state; it cannot affect the bot whether it is disabled, slow, or broken.

## Run

```bash
uv run python scripts/benchmark_dreaming.py run --session 2026-11-20
uv run python scripts/benchmark_dreaming.py report --session 2026-11-20
```

`run` selects the session's forecast lineages (deterministically; `--max-cases`
caps N by `sha256(forecast id)` before any outcome is inspected), builds missing
arms, joins whatever labels have matured, and persists each case. `report`
regenerates the markdown/JSON/JSONL exports and both SVG charts from stored
results only — no model calls.

Resume is the same command: saved offline arms are reused, labels are re-joined
whenever they mature, and case/daily totals are replaced, never duplicated.
A changed config, prompt version, or agent settings yields a new variant
fingerprint, so old results are preserved side by side. Each case records the
memory version it was built under, and each session manifest records the
version frozen at the open, so charts keep accumulating (with version markers)
across note changes. A per-results lock file prevents two runs from overlapping;
a crashed run leaves it behind — delete it once no run is active.

## Cost

One offline model call per case (plus at most one repair, exactly like the live
path). No call for no-treatment cases. Tokens are recorded per case and summed
per session; dollar cost is only shown when
`probability.benchmark.token_cost_usd_per_million` is configured.

## Matching before an offline call

The offline call is allowed only when the saved live packet can be proven
equivalent on every verifiable input:

- rebuilt pre-notes context hash equals the recorded `packet.context_hash`
- prompt version, agent ID/version/model settings match today's config
- saved raw answer re-parses to the saved parse under today's parser
- the notes block is the only intentional difference

Otherwise the case is skipped (`prompt_version_changed`,
`forecaster_settings_changed`, `parser_or_contract_changed`,
`context_hash_mismatch`, `no_input_packet`, ...).

`--full-replay` is the explicit opt-in: it regenerates **both** arms offline
under one shared config, tagged as a separate `full_replay` variant and counted
separately in reports. It is never used implicitly: a case is either paired or
fully replayed, never silently two calls in paired mode.

## Scoring and limitations

- Forecast: multiclass Brier on `target_first` / `stop_first` / `neither`; lift
  = Brier(control) − Brier(dreaming) on the same matured label pairs. A
  base-rate reference and a fixed-`w_model` blend are shown, no refit.
- Decisions: both arms re-run side-effect-free `evaluate_policy` / `size_entry`
  from the recorded market-state and sizing inputs; simulated fills use the
  completed bracket label (`realized_r × actual_risk_usd`, after costs).
  Dollars are labeled **simulated decision impact**, not portfolio P&L: same
  recorded state per opportunity, no carry-over positions.
- The live arm keeps its recorded action and size; replay is audit only. A live
  buy that the validator rejected after the decision (recorded
  `probability_entry_rejected`) is scored as no-entry; bracket-open refusals are
  not recorded, so a live buy is simulated unless the store proves no entry.
- QCA exposes no seed/temperature: model sampling is not pinned. Same model
  identifier and agent version are required, not proven identical.
- A refused forecast is preserved as the live arm; refusals produce no action.
- Missing data or unverified shared gates make dollars `null`, never `0.0`.
  A genuine skip is `0.0`; pending labels are shown, not scored.

## Sample

`docs/benchmark-sample/` holds a fixture-generated daily report, case JSONL,
daily totals, and both charts. It is synthetic (three matured cases, one
pending) and exists to show the output format.
