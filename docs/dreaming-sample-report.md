# SYNTHETIC SAMPLE REPORT

> Generated from fixture records and a scripted reviewer to show the report format.
> It is not a live run, not evidence about model behavior, and not a trading recommendation.

# Dream review — 2026-11-16T18:00:00.000000Z

- run: `751b3ae996864300ba1edacd7377afea`
- input cutoff: `2026-11-16T18:00:00.000000Z`
- status: staged memory v1 from no active memory — report-only, not live until approved; live injection also needs its own flag
- reviewer: role `dream_reviewer` · prompt `dream-review-v1` · agent `unset` v1
- live injection flag: disabled (report-only by default)

This pass only proposes general evidence-check reminders. It never changes probabilities, calibration, policy, sizing, orders, or any rule; proposals remain inert until staged notes are explicitly approved.

────────────────────────────────────────────────────────────────────────

## Selection

- forecast lineages: 2
- eligible completed/labeled: 2
- included: 2
- skipped: none
- included forecast IDs: `6bdf81e49e2b4f918d001e17d14ab93b`, `15a0883ef425414aa86dd1afb5d2029f`

────────────────────────────────────────────────────────────────────────

## Reviewed forecasts

### 1. NVDA — forecast `6bdf81e49e2b4f918d001e17d14ab93b`

- forecast_at: `2026-11-16T16:00:00.000000Z` · action: `no-action` · basket: `high_vol`
- horizon: 4 bars / 60 min · screen `screen-demo` · geometry `geom-demo`
- model probabilities: target_first 0.55 / stop_first 0.25 / neither 0.20 · direction: 0.60
- recorded base rates: target_first 0.40 / stop_first 0.35 / neither 0.25 · recorded weight: 0.50 · blended: target_first 0.48 / stop_first 0.30 / neither 0.23

Rationale (as returned): “Repeated confirmation of the guidance raise supports target-first.”

Cited evidence IDs (1): `d77730ef7bc04e91bc80cd9bbd721883`

Supplied evidence IDs (1): `d77730ef7bc04e91bc80cd9bbd721883`

| evidence | cited | admitted | published | source | title |
|---|---|---|---|---|---|
| `d77730ef7bc04e91bc80cd9bbd721883` | yes | 2026-11-16T15:00:00.000000Z | 2026-11-16T14:55:00.000000Z | news | Wire story repeats NVDA guidance report |

Shown summaries (exactly the text the forecaster received):

- `d77730ef7bc04e91bc80cd9bbd721883` [news, 2026-11-16T14:55:00.000000Z] A second outlet repeats the same guidance report without new detail.

**Retrospective — written after the forecast; not visible to the forecaster:**
- matured bracket label `952c521d849c4031b3169ad727ce20b3`: outcome `stop_first`, direction `down`, realized R -1.00, MFE 0.20, MAE -1.00, ambiguous False
- label available at `2026-11-16T17:00:00.000000Z`; this is a forecast label, not trade P&L

────────────────────────────────────────────────────────────────────────

### 2. NVDA — forecast `15a0883ef425414aa86dd1afb5d2029f`

- forecast_at: `2026-11-16T15:30:00.000000Z` · action: `no-action` · basket: `high_vol`
- horizon: 4 bars / 60 min · screen `screen-demo` · geometry `geom-demo`
- model probabilities: target_first 0.55 / stop_first 0.25 / neither 0.20 · direction: 0.60
- recorded base rates: target_first 0.40 / stop_first 0.35 / neither 0.25 · recorded weight: 0.50 · blended: target_first 0.48 / stop_first 0.30 / neither 0.23

Rationale (as returned): “Guidance raise is bullish; the second wire item independently confirms it.”

Cited evidence IDs (1): `ea606ff775474b919f7cc6d249499b64`

Supplied evidence IDs (1): `ea606ff775474b919f7cc6d249499b64`

| evidence | cited | admitted | published | source | title |
|---|---|---|---|---|---|
| `ea606ff775474b919f7cc6d249499b64` | yes | 2026-11-16T14:00:00.000000Z | 2026-11-16T13:55:00.000000Z | news | NVDA raises full-year guidance |

Shown summaries (exactly the text the forecaster received):

- `ea606ff775474b919f7cc6d249499b64` [news, 2026-11-16T13:55:00.000000Z] NVDA raised full-year revenue guidance on data-center demand.

**Retrospective — written after the forecast; not visible to the forecaster:**
- matured bracket label `0371625e8b1946949d0c61f24e595d7f`: outcome `stop_first`, direction `down`, realized R -1.00, MFE 0.20, MAE -1.00, ambiguous False
- label available at `2026-11-16T16:30:00.000000Z`; this is a forecast label, not trade P&L

────────────────────────────────────────────────────────────────────────

## Proposals

### `check_duplicate_announcements` — added to staged memory

Note: “Before calling multiple headlines independent confirmation, check whether they trace back to the same original filing or announcement.”

- tags: provenance_check, confirmation · baskets: all
- source forecasts: `15a0883ef425414aa86dd1afb5d2029f`, `6bdf81e49e2b4f918d001e17d14ab93b`
- historical evidence: `d77730ef7bc04e91bc80cd9bbd721883`, `ea606ff775474b919f7cc6d249499b64`
- supporting cases: 2
- observed error: Treated a repeated wire story as an independent confirmation of the same guidance item.
- counterexamples in batch: A case citing two distinct filings was not flagged.
- fingerprint: `7629e687316bb528`

────────────────────────────────────────────────────────────────────────

## Merge and dedupe

- added: check_duplicate_announcements
- merged into existing note: none
- unchanged: none
- duplicates by text under another key: none
- conflicts (not staged): 0
- capped by note limit (not staged): none


## Observations (not memory notes)

- [single_case] single repeated item alone (6bdf81e49e2b4f918d001e17d14ab93b)

## Rejected reviewer output

None.

────────────────────────────────────────────────────────────────────────

## Data limitations

- Only forecasts with immutable supplied interpretations, a valid rationale, and a matured label available by the cutoff can be reconstructed; all others are counted in the skip list above.
- The forecaster saw only the interpreted summaries shown here. Full item text is reviewer-only provenance and may include admission-time gaps; it was never visible at forecast time.
- Base rates and calibration weights appear only when they were recorded with the forecast; they are never recomputed from newer data.
- Retrospective labels are bracket outcomes from the existing labeler, not trade P&L; no fill or P&L data is substituted for them.
- Staged notes are inert. Approval, rollback, and the separate live feature flag are required before any note can reach a prompt.
