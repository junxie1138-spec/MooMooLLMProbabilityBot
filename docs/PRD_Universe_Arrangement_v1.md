# PRD: Universe Arrangement v1

**Status:** Draft for review. Not approved for enablement. Revised 2026-11-22 after an adversarial review; the revision log is in §18.
**Owner:** Trading bot operator
**Date:** 2026-11-22
**Depends on:** sensor board contracts (`quote_plate_list`, `quote_plate_stock`, `quote_stock_screen`, `quote_market_snapshot`), Laya extraction, evidence store, existing leaderboard ranking.
**Related:** `docs/PRD_Phase2_Selection_Coverage.md`, `docs/PRD_Probability_Order_Placement_v2.md`, `docs/implementation-plan-v2.md`, `docs/runbook.md`.

---

## 1. Summary

Today the universe is chosen by liquidity alone: one discovery screen at 09:00 ET rewrites `low_vol`/`high_vol`, and the leaderboard scores those names on price behaviour. The bot has no daily view of what the market is paying attention to.

This PRD adds **Universe Arrangement**: a sensor board that reads the whole US market each day, a deterministic regime vector, a story-level dedup layer, and an LLM synthesis that proposes a **session plan** — 2–4 themes and 80 tickers (20 ETFs, 60 stocks). The plan is validated deterministically, applied to `baskets.yaml`, and consumed by the **existing leaderboard ranking with no code or formula change**. Arrangement feeds membership; ranking decides rank. Theme stance, confidence, and narrative never enter the score.

Membership changes do reach the ranking's *inputs*, by construction: percentile groups, the top-5 per basket, and the probability calibration scope all depend on which names are in which basket. The PRD states each such consequence explicitly (§11.6) rather than claiming byte-identical output for a changed universe. The one algorithmic addition is a `sector_etf` basket, because a 20-ETF universe cannot be scored honestly inside `broad_etf` (§10.4, §10.7).

The arrangement applies from day one with fail-closed validation. Suggestion 8 (shadow-mode rollout) was explicitly rejected. Safety comes from the deterministic validator, golden ranking tests, replay, and retention of the prior valid plan on any failure.

## 2. Locked decisions

| # | Decision | Result |
|---|---|---|
| D1 | Replace daily discovery as the universe writer | **Yes.** Arrangement is the single writer. Discovery becomes a fallback only when no valid arrangement exists or arrangement is disabled. |
| D2 | Inverse ETFs | **Yes.** Housed in a new `sector_etf` basket with a 3% sub-cap, `sector: hedge` label, and no look-through in v1. No separate `hedge` basket — the reason is structural (§10.7). |
| D3 | Freeze the universe daily with sticky membership | **Approved.** T+1 plan staged after the close, pre-open refinement, 09:20 freeze, and a 12:30 sensor refresh that is **read-only and cannot change membership**. |
| D4 | Theme weights affect ranking | **No.** Membership only. Theme weight is quota/audit metadata. |

Approved suggestions: 1 (numbers first, narrative second, with the sensor board), 2 (daily freeze / sticky membership), 3 (story dedup with saturating corroboration), 5 (throughput truth), 6 (token savings), 7 (integration and fail-closed). Suggestion 8 (shadow rollout) is **rejected**. Suggestion 4 (80-slot composition and quotas) was not separately marked; it is included here because the 80-slot and inverse decisions require it. Section 10.4 is the authoritative quota table; the remaining operator confirmations are listed in §18.

## 3. Problem

- The 50-name discovery pool is selected by 5-day dollar volume. It has no concept of sector rotation, defensiveness, credit stress, or a macro theme. A day where gold, staples, and utilities lead is indistinguishable from a day where semis lead until price momentum already reflects it.
- News evidence is clustered **per ticker** inside `NewsVelocity` (`src/moomoo_bot/scoring/news.py:78`). A macro story that names 40 tickers is counted 40 times across the book, and copies of one wire story are collapsed only within one ticker's window. v1 fixes this for **theme selection** only; the ranked `news` component is deliberately untouched (§9.4).
- There is no stored, attributable record of *why* today's universe exists. Discovery stores a snapshot, but not a causal story.
- Candidate selection is capacity-bound: 5 forecasts/bar, 1 entry/bar, 10 entries/session (`config/config.yaml:25`, `:90-91`). A wider universe improves choice, not throughput. The PRD must not promise more trades.
- **Calibration scope is tied to membership, not to the strategy.** `screen_hash` includes the full `baskets` document (`src/moomoo_bot/probability/runner.py:129`, `src/moomoo_bot/probability/hashes.py:49`), so any basket membership change starts a new pooling scope. Discovery rewrites `low_vol`/`high_vol` at 09:00 whenever the liquidity cut moves (`config/config.yaml:163-175`, `src/moomoo_bot/runtime.py:324`), and every such rewrite orphans the history behind the 60-window / 16-day gates (`config/config.yaml:63-65`). A daily arrangement that rotates 30 slots would do this far more often unless the hash input changes (§11.6).

## 4. Goals

- Produce one daily `sensor_snapshot` covering 20 macro axes, 11 sectors, all 145 industry plates, ~32 themes, and the 60–80 tradeable names.
- Produce a versioned `arrangement_snapshot` for the next session: 2–4 long themes (optionally 0–1 hedge), 20 ETFs, 60 stocks, with roles and numeric support.
- Keep every ranking formula, component, percentile rule, persistence rule and `entry_ready` definition unchanged. Membership still moves ranking *inputs*; each consequence is enumerated in §11.6 instead of being waved through as "unchanged".
- Keep the full board daily and the pre-open refresh proportional. Correct the quote-cost premise: with `quote_stock_screen`, a full-market pass is **12–20 pages**, not 145 plate calls. The tiering saves LLM tokens and attention, not quote calls.
- Deduplicate stories across tickers and weight corroboration sublinearly. Ten copies of one wire story are one story, not ten catalysts — for theme selection. The ranked `news` component is out of scope (§9.4).
- Make probability calibration survive a rotating universe, so daily membership changes do not reset the 60-window scope every session (§11.6).
- Fail closed: any sensor, LLM, schema, quota, store, or apply failure keeps the prior valid plan (or the current baskets on first boot).
- Attribute every arrangement plan to the exact board and registry that produced it.

## 5. Non-goals

- No change to `composite`, component formulas, percentile normalization, smoothing, persistence, `entry_ready`, eligibility, or execution.
- No theme, stance, confidence, or news weight in the rank. Membership only (D4).
- No change to `NewsVelocity` scoring and no cross-ticker reweighting inside the ranked `news` component. The story layer feeds the arrangement digest only; the scoring-level fix is a separate, separately-calibrated change (§9.4).
- No intraday universe rebuild and **no membership change after the 09:20 freeze**. The 12:30 run is read-only.
- No LLM writes to `baskets.yaml` or any config file. Only the deterministic applier writes.
- No new broker-side stops or order types.
- No shadow-mode gate (S8 rejected).
- No options, shorts, or fractional shares.
- No change to the competition wall (`competition.*`).
- No new position-size or concentration caps beyond the 3%-NAV inverse sleeve cap in §10.7, and no change to existing caps.

## 6. Users and stories

**Operator**
- See one daily line: board hash, regime, 2–4 themes, universe changes, rejections, tokens/calls.
- See every applied name's role, theme, numeric support, and story IDs.
- Trust that a failed run never empties or silently reshuffles the universe.

**Reviewer**
- Reconstruct any rank from the arrangement version and board hash that produced it.
- Verify that theme stance did not leak into the score.
- Compare arrangement-selected names against discovery's liquidity pool without changing the live population.

## 7. Architecture

```
weekly Fri post-close ──► plate registry (145 plates → members, ticker→plate)
                                    │ registry_hash
daily 16:35 ET ──► full screen ──► 145 industry metrics ──► 11 sectors ──► 32 themes
                                   │
                                   ├──► regime vector (hysteresis) ──► sensor_snapshot
                                   │
feeds ──► Laya extract ──► story clusters ──► digest ──┘
                                                          │
                                       arrangement LLM (numbers + digest + prior + constraints)
                                                          │ proposed plan
                                       deterministic validator (quotas, support, churn, conflicts)
                                                          │ approved 80
                                       applier ──► baskets.yaml (atomic) ──► reload
                                                          │
                                       _sync_universe + recorder.backfill
                                                          │
                                       EXISTING leaderboard ranking (unchanged)
```

Post-close: 16:35 stages the T+1 plan as a store record only — no basket write. Pre-open: 05:00–08:45 proxy refreshes, 09:05–09:20 full pass and freeze, then the single basket write. 12:30: read-only sensor refresh. In-session: no sensor refresh; the existing quote/bar poll continues. 15:30: nothing (close-window forecasts are already skipped).

## 8. Sensor board

### 8.1 Layer 0 — 20 macro axes

| Group | Instruments | What it answers |
|---|---|---|
| Equity / style | SPY, QQQ, IWM, DIA, VTI | broad vs growth vs small; DIA = price-weighted old-economy divergence; VTI = total-market confirmation |
| Rates | TLT, IEF, SHY | duration (TLT), belly (IEF), short end (SHY); curve legs IEF/SHY, TLT/SHY |
| Credit | HYG, LQD | risk appetite (HYG), quality spread HYG/LQD |
| Dollar | UUP | multinational earnings and commodity pressure |
| Commodities | GLD, SLV, USO, UNG, CPER, URA | gold, silver beta, oil, gas, copper/growth, uranium |
| Vol | VIX, VIX3M | level and term structure VIX/VIX3M |
| Crypto | IBIT | COIN/MSTR/HOOD driver |

Per-axis metrics: 1d/5d/20d return, 20d z-score, 20d MA distance, realized-vol percentile, correlation to SPY, and the ratio pairs `IEF/SHY`, `TLT/SHY`, `HYG/LQD`, `HYG/IEF`, `VIX/VIX3M`, `GLD/CPER`.

VIX and VIX3M use the index path already used by `MacroContextService` (`src/moomoo_bot/macro_context.py:46`); the ETF symbols use `quote_market_snapshot`. Confirm VIX3M's symbol mapping in the spike.

### 8.2 Layer 1 — 11 sector roll-ups (derived, not ETFs)

Technology, Communication Services, Consumer Discretionary, Consumer Staples, Health Care, Financials, Real Estate, Industrials, Materials, Energy, Utilities.

Each is computed from its plates: equal-weight and median return, breadth (% up, % above 20d MA), dispersion, volume ratio, top-3 contribution, and relative to SPY. Sector ETFs remain tradeable instruments and a cross-check, but the daily sensor is derived from plates.

**Hourly sector coverage is a deliberate mode, not an assumption.** A full market pass is 12–20 screen pages, so a full hourly sector roll-up does not fit the quote budget. The default is:
- 05:00–08:45 and the 12:30 read-only run: `hourly_sector_mode: proxy` — 11 sector ETF quotes stand in for the derived roll-up; the industry table is carried forward from the last full pass with `industries_stale_minutes`; `breadth_coverage: partial`.
- 09:05–09:20 freeze: `hourly_sector_mode: full` — full screen pass; all 145 industries and 11 sectors recomputed before the plan is frozen.

The proxy is price-only: it carries direction but not breadth, dispersion or adv/decl, which are exactly the plate-derived numbers that make a theme defensible. Two rules follow. A **new** theme may only be added at a full pass (16:35 or the 09:05 freeze); a proxy run may confirm, hold, or demote an existing theme. And any theme whose numeric support depends on an industry block older than `arrangement.max_industry_age_minutes` is downgraded to `watch`, so a proxy can never *promote* a theme on stale detail. The LLM receives the coverage flag and must lower confidence on partial breadth.

### 8.3 Layer 2 — all 145 industry plates (retained)

All 145 are computed and present in the daily table, grouped by parent sector. The full taxonomy is in Appendix A. The micro/slow plates are retained for two jobs even when untradeable: they are the breadth denominator for their sector (excluding them biases breadth toward large caps), and they carry defensive rotation signals (staples, utilities, REITs) that lead the tape.

Every plate gets the same metric block:

`ew_return 1/5/20/60 · median_return · cap_weight_return · breadth_up · pct_above_ma20 · adv_decl · volume_ratio · amplitude · dispersion · top3_contribution · rel_to_spy · rel_to_parent · corr_parent_60d · n_members · n_tradable · median_addv · data_quality`

### 8.4 Layer 3 — themes (~32)

Configured themes become synthetic equal-weight indices over their members: `ai_hardware`, `memory`, `semis_equipment`, `banks`, `payments`, `crypto`, `mega_cap_tech`, `streaming_entertainment`, `biotech`, `managed_care`, `retail`, `restaurants`, `machinery`, `renewable`, `cybersecurity`, `observability`, `edge`, `ecommerce`, `ev`, `airlines`, `defense`, `homebuilders`, `gold_miners`, `oil_gas`, `uranium`, `solar`, `gaming`, `staples`, `utilities`, `reits`, `industrials`, `small_caps`.

Same metric block as industries, plus `members` and `no_liquid_etf`. Themes are seeded from `baskets.yaml` labels and a new `config/sensorboard/themes.yaml`; they are not a second basket taxonomy. Theme membership is metadata for quotas and narrative, never for ranking.

### 8.5 Layer 4 — names (60–80)

The names layer is not part of the sensor refresh. It is the arrangement output, scored continuously on the existing bar clock by the existing leaderboard. Each name carries `role` (`core`, `satellite`, `hedge`, `probe`, `held`) and `theme`.

### 8.6 Metric definitions and scaling

All values are converted to bot units at the broker boundary, never in the LLM prompt.

| Metric | Definition | Backend field / note |
|---|---|---|
| `ew_return_N` | equal-weight mean of member N-session cumulative change | screen `3102` with `days=N`, ÷1000 |
| `median_return_N` | median member N-session change | same |
| `cap_weight_return_N` | Σ(mktcap_i × ret_i) / Σ mktcap_i | `2301` and `3102`, both ÷1000 |
| `breadth_up` | % members with 1d change > 0 | `3102` days 1 |
| `pct_above_ma20` | % members with last > MA20 | `2201` and `indicator_property` name 11, period 11, params [20], both ÷1000 |
| `adv_decl` | count up / count down (1d) | `3102` days 1 |
| `volume_ratio` | `turnover_rate_1d / mean(turnover_rate_5d)` proxy | `3106` days 1 and 5; replace with true volume ratio if the field is confirmed |
| `amplitude` | median 1d amplitude % | `3103` days 1, ÷1000 |
| `dispersion` | cross-sectional std of 5d returns | `3102` days 5 |
| `top3_contribution` | share of cap-weighted return from the top 3 cap members | `2301`, `3102` |
| `rel_to_spy` | N-session return − SPY N-session return | `3102`, macro SPY |
| `rel_to_parent` | N-session return − parent sector return | sector roll-up |
| `corr_parent_60d` | Pearson corr of daily industry EW return vs parent sector EW return over 60 sessions; `null` until 60 sessions exist | rolling index; not available on day 1 |
| `n_members` | member count | weekly registry |
| `n_tradable` | count passing price/cap/ADDV; spread unverified outside the 80 | screen floors |
| `median_addv` | median 5-session average dollar volume | `3105` days 5 ÷ 5, then ÷1000 |
| `data_quality` | `ok`, `no_60d_history`, `partial_breadth`, `missing_cap`, `stale`, `thin`, `spread_unverified` | derived |

**Verified backend quirks.** Cumulative fields are window totals on this backend and `period_average` is ignored (verified live 2026-11-18; see `src/moomoo_bot/broker/moomoo_mcp.py:392-394`). Divide `3105` by the window before treating it as average daily dollar volume. `3103` days 20 is the 20-session high-low range, matching the existing `ScreenRow.range_pct`.

### 8.7 Regime vector (recomputed each refresh)

| Axis | Formula |
|---|---|
| Risk appetite | `z(SPY 5d) − z(TLT 5d) + z(HYG 5d) + breadth` |
| Rates | `z(IEF/SHY)` or the 10y–2y proxy from `SHY`/`IEF` |
| Credit | `HYG/LQD` spread change |
| Dollar | `z(UUP 5d)` |
| Commodities | `z(GLD) + z(USO) + z(CPER) + z(SLV) + z(UNG)` |
| Vol | VIX level + `VIX/VIX3M` ratio |
| Leadership | cross-sector dispersion of 5d relative return |
| Breadth | % of pool above 20d MA, advance/decline |

Each axis is a z-score with **hysteresis**: entering `risk_on`/`risk_off` requires a threshold beyond the neutral band, and exiting requires a tighter threshold. Persist the prior state in the store so the arrangement sees a state, not a slope flicker. The LLM receives the state; it does not compute it.

### 8.8 Refresh and cost

| When | Mode | Coverage | Calls (quote budget) |
|---|---|---|---|
| Weekly, Friday post-close | registry sweep | `quote_plate_list` + one `quote_plate_stock(plate_code, limit=1000)` per plate; diff new/removed plates | ~145 calls, ~2–3 min at 60/30s |
| Daily, 16:35 ET | full | 20 macro axes + all 145 industries + 11 sectors + all themes; one `sensor_snapshot` | 1 snapshot + 12–20 screen pages |
| Hourly 05:00–08:45 | proxy (default) | macro snapshot + 11 sector quotes + all themes from the story layer; industry table carried forward from the last full pass with its age | 1 snapshot, **0 screen pages** |
| 09:05–09:20 ET | full freeze | full screen pass; all sectors/industries recomputed; write by 09:20, hard deadline 09:25 | 1 snapshot + 12–20 screen pages |
| 12:30 ET | narrow, read-only | macro snapshot + sector quotes + stories; any industry metric older than the tolerance is flagged; **never writes baskets** | 1 snapshot, 0 screen pages |
| In-session | none | existing quote/bar poll | existing |

Active rule: top/bottom 20 plates by `|5d rel_to_spy|` plus every plate containing a pool candidate.

**Correction to the original cost premise.** One `quote_plate_stock` call returns membership only (verified live, 2026-11-22), so computing metrics from 145 plate calls is not possible without a second call per member. The full sensor is therefore a **market-wide `quote_stock_screen` pass** (12–20 pages), joined locally to the weekly plate membership. That is 12–20 calls, not 145. The 145-call weekly sweep populates membership; the daily screen populates metrics.

**Deviation from the original hourly spec, stated plainly.** The spec asked the hourly run to recompute 11 sectors plus ~30 active industries in 2–4 calls. That is not achievable: industry metrics require the screen pass (12–20 pages), and the unverified `plate_query` path cannot supply them (§8.10). v1 therefore defines the hourly proxy as **macro + sector quotes + themes only**, with the industry table carried forward and aged. Consequences: hourly theme selection reasons from sector-level numbers plus stories, not fresh per-industry numbers; a theme whose industry detail moved but whose sector level did not will not be picked up until the next full pass. The `coverage` block records `industries_stale_minutes`, and any theme whose support depends on an industry older than `arrangement.max_industry_age_minutes` is downgraded to `watch`. If a full hourly pass is wanted later, it costs 12–20 pages per run and must be budgeted explicitly.

### 8.9 Tracked versus selectable

All 145 plates are tracked and appear in the daily table. A plate is **selectable** only if:
- it has ≥3 members passing the selectable floors (`min_price`, `min_market_cap`, `min_addv_usd`);
- its `data_quality` is `ok` or only `spread_unverified`;
- it is not in `structural_monitor_only` (default: `Shell Companies`).

Monitor-only plates are visible to the arrangement and count in breadth; they can never consume one of the 80 slots. This is the “tracked ≠ selectable” rule.

### 8.10 MCP contract findings (verified 2026-11-22)

- `quote_plate_list(US, INDUSTRY)` returns `code` (`US.LIST2015`), `plate_id` string (`LIST2015`), and names. It does **not** return a numeric plate ID.
- `quote_stock_screen` `plate_query` with `parent_plate_id: 0, plate_id_list: [2015]` returned **zero rows**. The `LIST2015 → 2015` mapping is unverified. Do not build on it.
- `quote_plate_stock` returns membership rows only (`code`, `stock_id`, names, `stock_type`), not metrics. Use it for the weekly registry, not for the daily metric block.
- `quote_stock_screen` market-wide works. Total US rows ~9,537; price ≥ $1 ~7,577. The retrieve fields confirmed live: `1101` symbol, `2201` last, `2301` market cap, `3102` days 1/5/20/60, `3103` amplitude, `3105` avg turnover, `3106` turnover rate, and MA20 via `indicator_property` name 11/period 11/params [20].
- `quote_market_snapshot` accepts up to 400 codes per call and returns index/plate breadth fields; subscription is required for each symbol.
- ETFs do not reliably appear in industry plates. The 20 ETF slots are selected from a **benchmark/ETF whitelist**, not from plate membership.

**Primary path:** weekly `quote_plate_stock` membership + daily market-wide screen joined locally by ticker. **Optimization path:** resolve numeric plate IDs and use `plate_query` for active-only hourly passes. The optimization must not block v1.

### 8.11 Screen filters and expected volume

Two distinct universes:

- **Sensor universe** (breadth denominator): US common stock, price ≥ $1, market cap ≥ `sensorboard.screen.min_market_cap_usd` (default $10M), no ADDV floor. Joined to the 145 plate membership; expect ~4,000–6,000 rows and 15–20 pages at 300/page.
- **Selectable universe** (the 80 slots): competition floors $1/$500M/$20M ADDV, plus `n_tradable ≥ 3` per plate, plus the live spread/cost gate for the selected names.

**The market-wide screen is not stock-only.** A live page returned a convertible bond (`US.SONN`), so a row is admitted only if its `stock_type` is `STOCK` or `ETF` and it survives the plate-membership join. Bonds, preferreds, warrants and units are excluded from both universes; they would otherwise inflate a plate's breadth and could reach the selectable pool through a symbol collision.

The sensor floor is configurable. Lowering it improves micro-plate breadth but increases pages. Raising it reduces calls but biases breadth toward large caps. The default $10M is a deliberate breadth choice; tune it to the observed plate membership count during the spike.

### 8.12 History and warm-up

The 1/5/20/60-session returns come from the screen, so they are available on day 1. `corr_parent_60d` is the only history-dependent metric: maintain a rolling daily industry index from `sensor_snapshot` records and return `null`/`no_60d_history` until 60 sessions accumulate. Optional seed: fetch 60d klines for a liquid representative ETF per industry where one exists; not required for v1. Never fabricate a correlation from a single return pair.

## 9. Story layer and deduplication

### 9.1 Story clusters

Build story clusters **once** at extraction, not per ticker per query:

- Canonicalize title + first two sentences; strip tickers/aliases; shingle.
- Match to an open story when Jaccard ≥ `triggers.cluster_similarity` (0.6).
- Assign `story_id`, `first_seen`, `last_seen`, `source_families`, and `members` (feed item ids).
- A story may map to many tickers and many themes. A ticker's news score consumes the story once, regardless of how many tickers it names.

Reuse Laya's deterministic `extract()` (`src/moomoo_bot/laya.py:71`) for entities/keywords/topics. Do not call `LayaIndex.similar()` in the hot path; it rebuilds features over the full feed and is O(n²) per query.

### 9.2 Saturating corroboration

```
story_strength = max(|sentiment_i| × relevance_i × quality_i)
                 × (1 − exp(−λ × distinct_source_families))
                 × 0.5^(age_hours / 6)
```

- λ = 0.7; one family ≈ 0.50, two ≈ 0.75, four ≈ 0.94.
- Source families: official/SEC/earnings, major wire, general news, social (reuse `priority.source_reliability`).
- **Copies do not increase the family count.** A wire syndicated 12 times is one family.
- Duplicates may raise *confidence*; they must not multiply conviction linearly.

### 9.3 Theme news

For each theme, take the top 5 story strengths by absolute value, preserve sign, sum, clamp to ±1. Add a saturating breadth term `min(1, log(1 + n_tickers) / log(21))` as a small multiplier, not a linear count. Cap each theme's contribution so one story cannot dominate the whole board.

### 9.4 Scope of the story layer

The story layer is an **arrangement input, not a scorer**. It produces `story_digest` for the LLM and theme-strength numbers for §10.1. `NewsVelocity`, `composite`, and the `news` component are not called differently, not reweighted, and not patched in v1.

That leaves the cross-ticker amplification inside the ranked score in place: `NewsVelocity.for_ticker` still reads items per ticker (`src/moomoo_bot/scoring/news.py:194-206`). The reason is that fixing it there changes the ranked `news` component for every name, which breaks the "ranking formulas unchanged" decision and the golden test. It also re-scopes calibration. So v1 records the gap and defers it:

- **Deferred change (v2 candidate):** feed `NewsVelocity` the story-level deduped families instead of per-item catalysts, so one macro story over 40 tickers is one catalyst per ticker rather than 40 corpus-wide copies. Required with it: a rewritten golden test, a one-time calibration re-scope, and a before/after comparison of block rates.
- **What v1 does instead:** news blocks that originate from arrangement never exist; the arrangement cannot raise or lower a risk block. Only the existing per-ticker `NewsVelocity` path can, exactly as today.

## 10. Arrangement

### 10.1 Numbers first, narrative second

The LLM receives the **already-computed** board and digest. It does not see raw articles and does not compute returns.

A theme is selectable only when:

- **Long:** `rel_5d > 0` and (`rel_20d > −1%` or `breadth_up > 0.55`), with `data_quality` not `stale`/`thin`.
- **Hedge:** underlying `rel_5d < −2%` and `breadth_up < 0.40`, and the inverse ETF passes the liquidity whitelist.
- **Watch:** anything else. Watch themes get 0 slots and remain in the plan for the next run.

If the LLM's stance conflicts with the numbers, the validator downgrades the theme to `watch` and retains the prior plan for that theme. The LLM cannot override the board.

### 10.2 LLM contract

Input:
- `sensor_snapshot` (compact, no raw news), `story_digest` (top stories per active sector/theme with IDs and source-family counts), `prior_plan`, `constraints` (quotas, ceilings, held names, ETF whitelist, calendar), `regime_state`.

Output (strict schema):
```json
{
  "regime": {"label": "risk_on|neutral|risk_off", "confidence": 0.0},
  "themes": [
    {"theme": "semis_equipment", "stance": "long|hedge|watch", "confidence": 0.0,
     "horizon_days": 1, "numeric_support": ["rel_5d", "breadth_up"],
     "story_ids": [], "tickers": [{"ticker": "AMAT", "role": "satellite"}]}
  ],
  "changes": [{"action": "add|remove|hold", "ticker": "AMAT", "reason": ""}],
  "abstain": false
}
```

The LLM may propose only tickers from the selectable pool and ETF whitelist. It may not set weights, sizes, stops, or order instructions. It may not invent story IDs or numeric support.

### 10.3 Deterministic validator

Reject or downgrade on any of:
- schema violation, unknown ticker, non-selectable plate, monitor-only plate;
- quota violation (section 10.4);
- an ETF or stock that does not sum into the exact 20/60 shape;
- long + inverse of the same underlying;
- duplicate share classes or duplicate exposure;
- earnings within 2 sessions unless the theme is explicitly earnings-driven — **only when an earnings date is known**. `feeds.earnings_urls` is empty (`config/config.yaml:386`), so today the connector emits nothing; `arrangement.earnings_guard_enabled` defaults to `false` and unknown dates pass with `data_quality: earnings_unverified`. A date is never fabricated. Enabling the guard requires a named source (open spike 8).
- churn limits (section 10.5);
- stale board, partial coverage beyond the configured tolerance, or unknown held state;
- numeric support missing.

Every rejection is stored as `arrangement_rejection` with a reason. If no theme survives, keep the prior plan; if no prior plan exists, use discovery/current baskets. Never apply an empty universe.

### 10.4 80-slot composition and quotas

One authoritative rule set. `L` = leveraged count, `H` = inverse count.

| Slot group | Count | Basket |
|---|---|---|
| Broad/core ETFs | 5 | `broad_etf` |
| Leveraged ETFs | L ∈ [3, 5] | `leveraged` |
| Sector/thematic + inverse ETFs | 15 − L (i.e. 10–12), of which H ∈ [0, 2] are inverse | `sector_etf` |
| **ETF total** | **exactly 20** | |
| Stocks | 60 | `low_vol` / `high_vol` by 20-session range, discovery's relative split |

Constraints that make the table close:
- Sector/thematic ETFs (non-inverse) = `15 − L − H`, so the minimum is 15 − 5 − 2 = **8** and the maximum is 15 − 3 − 0 = **12**. A plan that does not sum to 20 ETFs and 60 stocks is rejected by the validator; the ranges are inputs to the LLM, not an accepted output shape.
- Inverse ETFs: `H ≤ 2` in the universe and at most **1 position** (§10.7).
- Theme quotas: 2–4 long themes, each carrying 10–30% of the 80 names (8–24 names), `max_names_per_theme: 24`. When the two rules disagree the tighter binds; `theme_share_max: 0.30` was lowered from 0.40 precisely so it cannot exceed the cap.
- Held names are always included and keep their prior basket. Theme weight is metadata; it is not read by ranking.

### 10.5 Sticky membership

- 50 core + 30 rotating slots; track `days_in_universe`.
- Max 10 changes/day.
- A name enters or leaves only after two consecutive plans agree, unless a hard regime break occurs.
- Held names never leave; they keep bars, features, spreads, and exit paths.
- **No membership change after the 09:20 freeze.** The 12:30 run refreshes sensors and can flag a deteriorating theme, but it cannot add, remove, or move a ticker. No run at 15:30.
- Half-day: skip the 12:30 refresh; freeze at 09:20 as usual.
- Holiday/weekend: no runs; the prior session's plan remains the last valid plan.

Rationale: every added name needs a completed bar, ADDV history, a persistence streak, and calibration windows (`src/moomoo_bot/eligibility.py:81`, `src/moomoo_bot/bars.py:325`). Churn starves candidate readiness.

Churn and calibration are separate problems, and sticky membership does not solve the second one. `screen_hash` includes the full basket roster, so **even one change per day resets the pooling scope**, and one change per day is what a rotating 30-slot tail does by design. §11.6 defines the fix; without it, "sticky membership preserves readiness" would be false for the probability engine even though it is true for bars and ADDV.

### 10.6 Cadence

| Time (ET) | Run | May change membership? |
|---|---|---|
| 16:35 prior session | T+1 plan v0, **stored only** | no basket write; describes the next session |
| 05:00, 06:00, 07:00, 08:20, 08:45 | proxy refresh + LLM diff | yes, under churn limits — removals/demotions only; a new theme needs a full pass (§8.2) |
| 09:05–09:20 | full pass, then freeze | yes, final; write by 09:20 (hard deadline 09:25) |
| 12:30 | read-only sensor refresh | **no** |
| 15:30 | none | no |
| in-session | none | no |

The 08:20/08:45 runs coincide with the existing macro calendar slots. The 09:20 freeze is after the 08:30 BLS prints; the original “one hour before open” (08:30) collides with CPI/NFP. The full pass must **start at 09:05** to finish by 09:20 — a 12–20 page screen plus compute does not fit in zero minutes. If the full pass misses 09:25, keep the last pre-open plan and alert; do not write after the open.

The 16:35 run produces a plan and an audit record, not a live roster change. Writing baskets after the close would resubscribe the new list overnight, and a plan that is wrong at 16:35 has nine hours of pre-open refinement to be corrected. The first basket write of the day is the pre-open apply.

### 10.7 The `sector_etf` basket and inverse ETFs

The 20-ETF half needs a home that is neither `broad_etf` nor `leveraged`, and inverse ETFs need a cap. Two earlier options were tested against the code and rejected:

- **A separate `hedge` basket (6th basket).** `probability.candidates._overlay_candidates` sets `basket_cap = max(1, ceil(limit / len(baskets)))` (`src/moomoo_bot/probability/candidates.py:113`) and fills **one slot per basket first, in priority order** (`:133-136`). With `max_forecasts_per_bar: 5` (`config/config.yaml:25`) and six baskets, cap is 1 and the five highest-priority baskets consume all five slots; the sixth — which would have to be `hedge`, ordered last — is structurally guaranteed zero forecasts. The feature would ship dead.
- **Sector ETFs inside `broad_etf`.** `broad_etf`'s conformity profile is `atr_pct: prefer low, low 0.0010, high 0.0060` (`config/config.yaml:478`). Sector ETFs routinely run 1.0–3.0% ATR, scoring 0 on 40% of conformity; they would never rank top-5 against SPY. The 0.35 ceiling would also have to cover 17–19 funds.

**Decision: one new basket, `sector_etf`**, ordered after `leveraged` in `baskets.yaml` and in `basket_priority`. Five ranked baskets total, so overlay's one-slot-per-basket yields exactly one candidate per basket per bar — a fixed 1/1/1/1/1 mix when all five have candidates, and nothing starves. The cost of that mix is recorded in §11.6 and §18.

- Membership: 10–12 funds = sector/thematic (8–12) + inverse (0–2), per §10.4.
- Ceiling: `0.10`, carved from `broad_etf` (`0.35 → 0.25`); `broad_etf 0.25 + sector_etf 0.10 + low_vol 0.25 + high_vol 0.10 + leveraged 0.05 = 0.75`, preserving the cash floor. This is a portfolio-sizing change and is listed for sign-off in §18.
- Weights `0.455 / 0.545`; conformity profile cloned from `leveraged` (`atr_pct: prefer high, 0.0050–0.0300`), because sector funds and 3x products share the high-ATR regime and `broad_etf`'s low-ATR profile is wrong for both.
- Labels: each fund gets its `sector`/`theme` in `baskets.yaml` so `_correlated` and the sector caps work. Inverse funds get `sector: hedge`.
- **No `top_n_by_basket` override.** The percentile group is `sector_etf` (10–12 names, top 5 tradeable), which is a normal group, not a 4-name basket where "top 5" would be everything. The inverse cap is enforced by label, not by shrinking the group.
- Inverse exposure: at most 2 inverse ETFs in the universe and **at most 1 position**. `_correlated` rejects a second name sharing `sector: hedge` (`src/moomoo_bot/probability/candidates.py:50-64`), which covers forecasts; the 3%-NAV position cap is a factor group injected through the existing `cluster_factors(store, config, baskets)` seam (`src/moomoo_bot/runtime.py:207`, `src/moomoo_bot/validation.py:459-463`). No change to the validator's core.
- Tickers: vetted liquid inverses only (`SH`, `SDS`, `PSQ`, `SQQQ`, `SPXU`); sector inverses (`SKF`, `SSG`) are expected to fail ADDV/spread and must be verified before whitelisting.
- Look-through: inverse ETFs are **excluded** in v1. Signed exposure is deferred because `etf_holdings` weights must be in `[0, 1]` (`src/moomoo_bot/baskets.py:50-55`). A long bank plus an inverse bank is therefore not netted; the sleeve is capped instead. Long + inverse of the same underlying is rejected by the validator.
- Portfolios and reports must not treat a short fund as long sector exposure: no inverse ticker may enter `risk.factor_groups` or a long sector cap, and the applier must never classify one into `low_vol`/`high_vol`.

## 11. Integration

### 11.1 Single writer

Add `universe.provider: arrangement | discovery` (default `arrangement`). When `arrangement`:
- `maybe_discover()` does not rewrite baskets.
- Discovery runs as the fallback **only** when no valid plan exists at 09:00 ET — first boot, a failed overnight stage, or an explicit operator disablement. The 09:00 cut-off is deliberate: the first session write must happen before the market opens, and the freeze lands at 09:20, so the fallback decision cannot wait for it. Exactly one writer acts per session; the log records which.
- Ordering within a tick: macro refresh → sensor refresh → arrangement → apply → `_sync_universe()`. Arrangement is evaluated before any discovery fallback check so a valid plan always wins.
- The last valid arrangement is retained on any failure.
- The arrangement applier is the only writer of `low_vol`, `high_vol`, `broad_etf`, `sector_etf`, `leveraged`.

### 11.2 Modules and files

- `src/moomoo_bot/sensorboard/` — registry, screen client, metric computation, regime vector, snapshot builder.
- `src/moomoo_bot/stories.py` — story clustering, corroboration, digest.
- `src/moomoo_bot/arrangement/` — policy prompt/contract, validator, quotas, applier, service, schedule.
- `src/moomoo_bot/broker/moomoo_mcp.py` — add `quote_plate_list`, `quote_plate_stock`, `screen_market_factors` (paginated), `market_snapshot_batch`.
- `src/moomoo_bot/store/schemas.py` — record schemas.
- `src/moomoo_bot/runtime.py` — `maybe_arrange()`, ordering before `maybe_discover()`, `_sync_universe()` + backfill.
- `src/moomoo_bot/probability/runner.py` — `_screen_hash()` input change (§11.6).
- `src/moomoo_bot/correlation.py` — the `hedge` factor group from `cluster_factors`.
- `src/moomoo_bot/ranking.py` — **no change**.
- `config/config.yaml`, `config/baskets.yaml`, `config/sensorboard/*.yaml`.

### 11.3 Broker additions

- `quote_plate_list(market, plate_class)` — weekly registry.
- `quote_plate_stock(plate_code, limit=1000, next_key)` — membership, paginated.
- `screen_market_factors(...)` — reuse the existing screen query builder and `ScreenRow` conversion (`src/moomoo_bot/broker/moomoo_mcp.py:386`), add pagination and the extra retrieve fields. Do not duplicate the competition-floor logic.
- `market_snapshot_batch(codes)` — up to 400 codes per call; macro axes and sector ETFs.
- All calls share the existing quote quota (`broker.rate_limits.quote_calls_per_30s: 60`).

### 11.4 Store records

- `plate_registry` — `registry_hash`, as_of, plates, members, ticker→plate, source.
- `sensor_snapshot` — `board_hash`, `registry_hash`, mode (`full|proxy|narrow`), coverage, macros, sectors, industries, themes, regime, data_quality. One per refresh; the daily full record is the canonical table.
- `story_cluster` / `story_member` — story_id, fingerprint, first/last seen, source families, members.
- `arrangement_run` — digest hash, prompt hash, model, tokens, latency, output hash, accepted/rejected.
- `arrangement_snapshot` — plan hash, session date, sensor_snapshot_id, registry_hash, themes, universe by basket, roles, changes, validator summary, supersedes.
- `arrangement_rejection` — candidate, reason.

Link `arrangement_snapshot` into each `leaderboard_snapshot` as `detail.arrangement_hash` (metadata only). This is the attribution chain.

### 11.5 Config

Add:
- `sensorboard:` (Appendix B) with macros, registry, metrics, refresh, selectability, screen floors.
- `arrangement:` with cadence, quotas, churn, LLM, provider, ETF expression, earnings guard, industry-age tolerance.
- `leaderboard.ceilings.broad_etf: 0.25` (was 0.35) and `ceilings.sector_etf: 0.10`; `weights.sector_etf`; `conformity_profiles.sector_etf`.
- `risk.caps.sector_nav_overrides: {hedge: 0.03}` consumed by `cluster_factors`, not a new cap mechanism.
- `probability.candidates.basket_priority: [broad_etf, low_vol, high_vol, leveraged, sector_etf]`.
- `baskets.yaml`: add `sector_etf` after `leveraged`; add sector/theme labels for the 60 stocks, the sector/thematic ETFs, and `sector: hedge` for inverses; add `etf_holdings` entries or a declared `primary_sector` for every ETF in the whitelist (§11.7).
- `universe.provider: arrangement`.

### 11.6 Ranking and calibration impact

**Ranking code: no change.** `Leaderboard.refresh`, `composite`, the percentile rule, persistence and `entry_ready` are untouched. An earlier draft added a per-basket `top_n` override for a 4-name hedge basket; with the design in §10.7 that basket does not exist, so the override is dropped and `ranking.py` needs no edit at all.

Membership still changes ranking *inputs*, and those consequences are the real deliverable here:

1. **New percentile group.** `sector_etf` becomes a fifth `(basket, regime)` group (`src/moomoo_bot/ranking.py:257-259`). That is intended: sector ETFs should be ranked against each other, not against SPY. It also means `broad_etf` no longer contains them, so its percentile roster shrinks to the 5 core funds.
2. **Ceiling reallocation.** `broad_etf 0.35 → 0.25` and a new `sector_etf 0.10`. Per-name target weights inside `broad_etf` can rise (fewer members, smaller ceiling); this is sizing, not scoring. Sign-off item (§18).
3. **Overlay allocation gets tighter, and this is live.** `allocation_mode: overlay` is the current setting (`config/config.yaml:29`), and `basket_cap = ceil(5 / len(baskets))` goes from 2 (four baskets) to 1 (five baskets) (`src/moomoo_bot/probability/candidates.py:113`). Combined with the one-slot-per-basket pass (`:133-136`), the forecast mix becomes **exactly one per basket** whenever all five have candidates: no basket can double up, and total stays at 5/bar. Breadth is gained, conviction is lost. Sign-off item (§18); the alternative is raising `max_forecasts_per_bar` to 6, which changes the throughput contract.
4. **A golden test still applies, with a corrected claim.** Byte-identical output for a *fixed* universe: run the current code and the new code on the same baskets document (with and without `sector_etf`) and assert identical rows. The test cannot assert identity across a *changed* roster, because percentile rank is roster-dependent by definition.
5. **Calibration scope must stop tracking membership.** `screen_hash` currently hashes the full `baskets` document (`src/moomoo_bot/probability/runner.py:129`, `src/moomoo_bot/probability/hashes.py:49-71`), so any roster change starts a fresh pooling scope. Discovery changes the roster on any day the liquidity cut moves (`config/config.yaml:163-175`), and those rewrites orphan the history behind the 60-window/16-day gates (`config/config.yaml:63-65`). Replace the `baskets` input with a stable `universe_policy` fingerprint — provider, quota table version, basket names/order, ETF whitelist version — and keep weights, eligibility, `top_n` and priority hashed as they are. Consequences, stated openly:
   - One-time re-scope when this lands (the input set changes once).
   - Historic rows from a different roster will pool with new ones under the same policy fingerprint. That is the intended trade: the question ("does a long bracket work for a name in this screening regime?") is roster-independent, and the features are already per-name.
   - If that pooling is unacceptable, the alternative is per-ticker fit scopes, which multiplies the window requirement by the universe size and is out of scope here. §18 asks the operator to pick.

### 11.7 Risk and look-through

- Inverse ETFs are excluded from look-through in v1 (see 10.7) and capped at 3% NAV.
- **Unmodeled long ETFs fail closed.** `look_through_weights` only expands ETFs present in `etf_holdings` (`src/moomoo_bot/correlation.py:212-227`); an unmodeled fund contributes zero exposure, which silently understates sector concentration. Every ETF in the arrangement whitelist must therefore carry either a full `etf_holdings` entry or a declared `primary_sector` that is charged at 100% of its weight against that sector's cap. An ETF with neither is rejected by the validator — never silently treated as zero.
- Sector caps count long exposure only; hedge names carry `sector: hedge` and a 3% group cap.
- Cluster/correlation treats all hedge names as one bet via `sector: hedge`.
- No inverse ticker may appear in `risk.factor_groups` or in a long sector cap.
- `competition.instrument_eligibility` and the spread/ADDV gates still apply.

### 11.8 Universe adoption and backfill

After a successful apply:
1. `baskets.reload()`.
2. `_sync_universe()` updates `self.tickers` and `portfolio.set_tickers`; feeds and Laya read `self.tickers` through lambdas (`src/moomoo_bot/runtime.py:221`, `:261`).
3. `recorder.backfill(added)` for every newly added name. Without this, ADDV is unknown and the name fails eligibility.
4. Verify the probability runner/readiness sees the new names; new names remain ineligible until the first completed bar of the session (~09:45). That is expected; do not relax the gate.
5. These steps run once, pre-open, after the 09:20 freeze. There is no mid-session apply.

### 11.9 Schedule and calendar

- Use `MarketCalendar` for trading days, half-days, and holidays.
- Run macro refresh before the sensorboard/arrangement so the plan sees the latest prints.
- No writes at 15:30 or after the close-window forecast cutoff. The 16:35 run stores a plan only.
- On a half-day, skip the 12:30 refresh.
- On a holiday, no run; the prior valid plan remains.
- The store lives under OneDrive; sync/checkpoint locks can briefly block writers outside market hours. Retry with backoff; never write mid-session. Alert on the Nth consecutive failure, with `arrangement.store_lock_alert_attempts` as the knob (default 3).

## 12. Budgets

### 12.1 Tokens

- ~8 LLM runs/day. A compact digest plus prompt plus output is ~6–8k tokens, so ~50–65k/day, under 3% of the 2M daily budget (`config/config.yaml:351`).
- Hash the digest; unchanged → skip the LLM and log `no_material_change`.
- Send the prior plan and ask for a diff (`change`/`no_change` per theme).
- Efficient model hourly; `arrangement.freeze_model: strong` only for the 09:05–09:20 pass. Appendix B must name an actual model key; `default` is the hourly tier and defeats the point.
- Per-run cap 20k; skip when `BudgetLedger.fraction_used() > 0.8` (`src/moomoo_bot/interpret.py:77`).
- Never send raw articles; send top-K stories per active sector/theme.

### 12.2 Quotes, feeds, subscriptions

- Weekly: ~145 plate calls.
- Daily: 1 snapshot + 12–20 screen pages.
- Hourly proxy: 1 snapshot, 0 screen pages (industry table carried forward).
- 09:05–09:20 full: 1 snapshot + 12–20 screen pages.
- 12:30 read-only: 1 snapshot, 0 screen pages.
- In-session: existing bar/quote/spread calls; 80 names is ~33% more than 60. Verify the 60/30s budget and the bar-close deadline.
- Subscription budget 100 (`config/config.yaml:216`): 20 ETFs + 60 stocks + ~15 net-new macro symbols = ~95, leaving ~5 for held names and the 5 tickers in `universe.tickers` (`config/config.yaml:151`), which are unioned into the polled set (`src/moomoo_bot/runtime.py:186`, `:314`) and must be counted. That is a 0–5 name buffer, not a comfortable one.
- **The priority policy is not implemented today.** `broker.rate_limits.subscribe_max_tickers` is not read anywhere in `src/`, and `portfolio.refresh` re-subscribes the whole list (`src/moomoo_bot/portfolio.py:134-135`). v1 must add an explicit ordered subscription list — held > arranged universe > macro — and drop macro first, marking `sensor_degraded`. Until that exists, the budget line is a plan, not a guarantee.
- Feeds: 6 tickers/poll at 60s; 80 names ≈ 13 minutes for a full rotation. No mechanism change; verify the connectors' ticker lambda sees the new list.

## 13. Failure modes

| Failure | Detection | Action |
|---|---|---|
| `quote_plate_list` empty/partial | ret_code, missing plates | keep last registry; mark stale; no membership change |
| Screen thin or failed | row count < `min_rows`, broker error | keep last sensor snapshot; retain prior plan; alert |
| LLM invalid/abstain/timeout | schema/transport error | retain prior plan; if none, discovery/current baskets |
| Validator rejects all themes | no surviving theme | retain prior plan; alert |
| Board stale beyond tolerance | `as_of` age > `arrangement.max_stale_minutes` | no membership change; refresh-only |
| Industry detail stale in proxy mode | `industries_stale_minutes` > `arrangement.max_industry_age_minutes` | themes depending on it downgraded to `watch`; sector-level themes unaffected |
| Partial coverage | `data_quality` flags | LLM confidence penalty; no new theme in that sector |
| Store lock (OneDrive) | SQLite busy/locked | retry/backoff; no mid-session write; alert after `store_lock_alert_attempts` |
| Subscription over budget | subscription count > cap | drop macro sensors first; mark degraded; never drop held or arranged names |
| New name has no bar/ADDV | eligibility reason | ineligible until first bar; backfill pre-open |
| Held name absent from plan | held set vs universe | retain it in its prior basket; never drop |
| Earnings date unknown | no source configured | pass with `data_quality: earnings_unverified`; never invent a date (§10.3) |
| Half-day/holiday | calendar | skip 12:30 / no run; keep prior plan |
| Apply failure | write/reload error | keep prior baskets; alert; do not leave a partial file |
| Whitelisted ETF has no holdings or sector | validator | reject the ticker; never charge zero exposure |

## 14. Observability and attribution

No shadow mode (S8 rejected). The arrangement applies directly, but every run is auditable:

- Daily operator line: board hash, registry hash, mode/coverage, regime state, 2–4 themes, applied additions/removals, rejections, tokens, calls.
- `arrangement_hash`, `sensor_snapshot_id`, and `registry_hash` on every `leaderboard_snapshot` and forecast lineage.
- Weekly digest: theme stance vs sector ETF return (hit rate), universe turnover, overlap with the discovery pool (audit only), coverage, token/call cost, and arrangement-origin forecast hit rate.
- A “why this name” view: role, theme, numeric support values, story IDs, and validator decision.

## 15. Build plan

1. **Spike (read-only):** confirm screen filters/row counts/pages, `volume_ratio` field or proxy, VIX/VIX3M symbols and subscription, ETF liquidity whitelist, 60d history seed, and whether numeric plate IDs can be resolved. Exit with captured fixtures for one plate, one screen page, and one macro snapshot.
2. **Sensorboard deterministic layer:** registry, screen client, metric math, regime vector, `sensor_snapshot`, CLI. Tests: scaling, filters, data-quality flags, fail-closed, board hash stability.
3. **Story layer:** cross-ticker clusters, saturating corroboration, digest. Tests: 12 copies = 1 family; one macro story over 40 tickers = 1 story; digest is deterministic. The scorer is untouched, so there is no block-severity test here.
4. **Arrangement policy:** contract, numeric-support rules, quotas, exact 20/60 arithmetic, churn, inverse sleeve, validator. Scripted-transport tests; no live LLM required.
5. **Applier and integration:** atomic basket rewrite, reload, sync, backfill, `sector_etf` basket and labels, hedge factor group, unmodeled-ETF policy, schedule. Golden ranking test on a fixed roster; replay scenario.
6. **Calibration scope:** replace the `baskets` input to `screen_hash` with the `universe_policy` fingerprint, record the one-time re-scope, and show the gate counting forward across a membership change. This is the make-or-break step: without it, every session starts at zero windows.
7. **Enablement:** arrangement provider, disable discovery writer, alerts, failure injection. Direct apply (no shadow gate). Verify the test suite; anything beyond the known 27 stale cutover-pin failures (baseline 2026-11-20) is a regression.
8. **Measurement:** daily/weekly attribution; tune the sensor floors, churn limits, and the inverse whitelist.

## 16. Acceptance criteria

- Daily `sensor_snapshot` computes all 145 industries, 11 sectors, ~32 themes, and 20 macro axes; every metric is present or explicitly flagged; `board_hash`/`registry_hash` stored.
- Hourly proxy uses 0 screen pages and 1 snapshot, and records `industries_stale_minutes`; the 09:05–09:20 full run writes by 09:20 with full sector coverage, or the last pre-open plan is kept and an alert fires.
- Arrangement output always validates or falls back; zero unknown/unselectable tickers applied.
- Quotas: exactly 20 ETFs and 60 stocks, with `L ∈ [3,5]`, `H ∈ [0,2]`, sector/thematic `= 15 − L − H`; 2–4 themes; each theme 8–24 names; `max_names_per_theme` 24.
- Membership changes ≤10/day; two-plan confirmation; held names retained; **zero membership changes after the 09:20 freeze**, including at 12:30.
- New names backfilled before the open; eligible by their first completed bar; no eligibility gate relaxed.
- Ranking golden test: identical rows for the same roster before and after the change; the `sector_etf` group and the `broad_etf` ceiling split are asserted as intentional deltas, not regressions.
- Calibration: crossing a membership change does not change `screen_hash`; the window counter continues. A rules change (weights, top_n, eligibility) does change it.
- Inverse sleeve ≤3% NAV, ≤1 position, ≤2 in the universe, excluded from look-through, no long+inverse same underlying, never in a long sector cap.
- Every ETF in the applied universe has either `etf_holdings` coverage or a `primary_sector`; one without either is rejected.
- Token use ≤65k/day; quote calls within 60/30s; subscriptions ≤100 with the priority list actually enforced.
- Failure injection (screen, plate list, LLM, validator, store lock, stale board, unknown earnings, holiday) retains the prior plan and never empties the universe.
- No new test failures beyond the known baseline.

## 17. Open spikes

1. Numeric plate-ID mapping (`LIST2015 → int`); optional optimization only.
2. VIX/VIX3M symbol and subscription behavior.
3. True `volume_ratio` retrieve field vs the turnover-rate proxy (`volume_ratio = 3106₁ / (3106₅ / 5)`; `3106` is a window total, not a mean).
4. 60d correlation seed (rolling index vs representative ETFs).
5. ETF liquidity whitelist for sector/thematic/leveraged/inverse (ADDV, spread, fund size).
6. Subscription-budget fallback when snapshots require subscriptions — and the not-yet-implemented priority list.
7. Screen floor/row-count tuning to hit 12–20 pages without losing micro-plate breadth.
8. Earnings calendar source, so the 2-session guard can be turned on.
9. OneDrive store-lock behavior at 16:35 and pre-open.
10. Half-day/holiday schedule and the 12:30 skip.
11. `etf_holdings` seed for the sector/thematic ETF whitelist (or a `primary_sector` table) so look-through is not zero.
12. Whether the probability engine accepts roster-independent pooling, or needs per-ticker fit scopes (§11.6, §18).

## 18. Revision log and open confirmations

**2026-11-22 — revised after an adversarial review against the code and the operator's brief.** Changes:

1. **ETF housing.** Removed the separate `hedge` basket and the `top_n_by_basket` ranking edit. Sector/thematic and inverse ETFs now share one new `sector_etf` basket. Reason: a 6th basket guarantees the last-priority basket zero forecasts given `max_forecasts_per_bar: 5`; and `broad_etf`'s low-ATR profile would have made sector ETFs unrankable (§10.7).
2. **12:30 is read-only.** The draft allowed a mid-session membership edit, which contradicted D3, the spec, and its own no-mid-session-write rule.
3. **Quota table closes.** The old ranges summed to 15–22 ETFs; the table now yields exactly 20 by deriving sector/thematic from `15 − L − H`, and `theme_share_max` was lowered to 0.30 to match `max_names_per_theme`.
4. **Hourly coverage corrected.** The proxy cannot recompute ~30 industry metrics in 2–4 calls; industries are carried forward and aged, and dependent themes downgrade to `watch`.
5. **Story dedup scoped.** The layer feeds arrangement only. `NewsVelocity` is untouched; the cross-ticker scoring fix is a named v2 candidate with its own re-scope.
6. **Calibration scope surfaced.** `screen_hash` hashes the basket roster, so daily membership churn resets the 60-window gate — today, under discovery, too. §11.6 changes the hash input to a `universe_policy` fingerprint.
7. **Smaller corrections:** earnings guard now has defined unknown behaviour; subscription priority is documented as not-yet-implemented; unmodeled ETFs fail closed; the freeze starts 09:05; `volume_ratio` is written as a ratio of window totals; `freeze_model` is a real stronger tier.

**Open confirmations before build:**

1. **`sector_etf` ceiling split** — accept `broad_etf 0.35 → 0.25` plus `sector_etf 0.10` (sum still 0.75), or choose different ceilings.
2. **Forecast mix** — accept one forecast per basket per bar (1/1/1/1/1), or raise `max_forecasts_per_bar` to 6 to keep a second slot.
3. **Calibration pooling** — accept roster-independent `screen_hash` pooling (one-time re-scope), or require per-ticker fit scopes (much longer warm-up).
4. **Hourly industry staleness** — accept carried-forward industry metrics between full passes, or budget a full 12–20 page pass every hour.
5. **Sector ETF holdings** — provide/approve `etf_holdings` seeds or a `primary_sector` table; otherwise those names cannot be applied.

---

## Appendix A — 145 industry plates by parent sector

**Technology (11):** Semiconductors; Semiconductor Equipment & Materials; Software – Infrastructure; Software – Application; Information Technology Services; Computer Hardware; Electronic Components; Consumer Electronics; Communication Equipment; Scientific & Technical Instruments; Electronics & Computer Distribution.

**Communication Services (7):** Internet Content & Information; Entertainment; Broadcasting; Publishing; Advertising Agencies; Telecom Services; Electronic Gaming & Multimedia.

**Consumer Discretionary (23):** Auto Manufacturers; Auto Parts; Auto & Truck Dealerships; Apparel Retail; Apparel Manufacturing; Footwear & Accessories; Luxury Goods; Department Stores; Specialty Retail; Internet Retail; Home Improvement Retail; Restaurants; Lodging; Leisure; Resorts & Casinos; Gambling; Travel Services; Recreational Vehicles; Furnishings, Fixtures & Appliances; Residential Construction; Textile Manufacturing; Education & Training Services; Personal Services.

**Consumer Staples (12):** Grocery Stores; Discount Stores; Beverages – Brewers; Beverages – Non-Alcoholic; Beverages – Wineries & Distilleries; Packaged Foods; Confectioners; Tobacco; Household & Personal Products; Food Distribution; Pharmaceutical Retailers; Farm Products.

**Health Care (10):** Biotechnology; Drug Manufacturers – General; Drug Manufacturers – Specialty & Generic; Medical Devices; Medical Instruments & Supplies; Medical Distribution; Diagnostics & Research; Health Information Services; Medical Care Facilities; Healthcare Plans.

**Financials (14):** Banks – Diversified; Banks – Regional; Capital Markets; Asset Management; Credit Services; Financial Data & Stock Exchanges; Insurance – P&C; Insurance – Life; Insurance – Diversified; Insurance – Reinsurance; Insurance – Specialty; Insurance Brokers; Financial Conglomerates; Mortgage Finance.

**Real Estate (12):** REIT – Mortgage; REIT – Hotel & Motel; REIT – Healthcare Facilities; REIT – Office; REIT – Diversified; REIT – Residential; REIT – Industrial; REIT – Retail; REIT – Specialty; Real Estate Services; Real Estate – Development; Real Estate – Diversified.

**Industrials (25):** Aerospace & Defense; Airlines; Airports & Air Services; Marine Shipping; Trucking; Railroads; Integrated Freight & Logistics; Industrial Distribution; Consulting Services; Specialty Business Services; Staffing & Employment Services; Security & Protection Services; Rental & Leasing Services; Waste Management; Pollution & Treatment Controls; Infrastructure Operations; Engineering & Construction; Building Products & Equipment; Specialty Industrial Machinery; Farm & Heavy Construction Machinery; Tools & Accessories; Metal Fabrication; Electrical Equipment & Parts; Conglomerates; Business Equipment & Supplies.

**Materials (14):** Specialty Chemicals; Chemicals; Steel; Aluminum; Copper; Gold; Silver; Other Precious Metals & Mining; Other Industrial Metals & Mining; Lumber & Wood Production; Paper & Paper Products; Packaging & Containers; Agricultural Inputs; Building Materials.

**Energy (9):** Oil & Gas E&P; Oil & Gas Integrated; Oil & Gas Midstream; Oil & Gas Refining & Marketing; Oil & Gas Drilling; Oil & Gas Equipment & Services; Uranium; Coking Coal; Thermal Coal.

**Utilities (7):** Utilities – Regulated Electric; Regulated Gas; Regulated Water; Diversified; Renewable; Independent Power Producers; Solar.

**Structural (1):** Shell Companies.

The weekly registry sweep reconciles this canonical grouping with the live `quote_plate_list` result and stores new/removed plates. Plate codes are cached; names can drift.

## Appendix B — config sketch

```yaml
# Delta sketch: only new or changed keys. Everything else stays as it is.
sensorboard:
  version: 1
  macros:
    equity: [SPY, QQQ, IWM, DIA, VTI]
    rates: [TLT, IEF, SHY]
    credit: [HYG, LQD]
    dollar: [UUP]
    commodities: [GLD, SLV, USO, UNG, CPER, URA]
    vol: [VIX, VIX3M]
    crypto: [IBIT]
  registry:
    source: moomoo.quote_plate_list
    market: US
    plate_class: INDUSTRY
    retain_all: true
    refresh: weekly
  metrics:
    windows: [1, 5, 20, 60]
    ratios: [IEF/SHY, TLT/SHY, HYG/LQD, HYG/IEF, VIX/VIX3M, GLD/CPER]
  screen:
    min_price: 1.0
    min_market_cap_usd: 10000000     # sensor breadth floor; tunable
    page_limit: 300
    min_rows: 2500
  refresh:
    daily: "16:35"
    hourly: ["05:00", "06:00", "07:00", "08:20", "08:45"]
    freeze_start: "09:05"
    freeze_deadline: "09:20"         # hard stop 09:25; otherwise keep the last plan
    narrow: "12:30"
    hourly_sector_mode: proxy        # proxy = macro + sector quotes, industries carried forward
  selectability:
    min_tradable_members: 3
    min_addv_usd: 20000000
    structural_monitor_only: [Shell Companies]

arrangement:
  enabled: true
  sticky_core: 50
  rotating: 30
  max_changes_per_day: 10
  confirmations: 2
  max_llm_tokens_per_run: 20000
  hourly_model: efficient
  freeze_model: strong              # must name a real stronger tier, not `default`
  themes_min: 2
  themes_max: 4
  theme_share_min: 0.10
  theme_share_max: 0.30
  max_names_per_theme: 24
  max_stale_minutes: 90
  max_industry_age_minutes: 240     # proxy mode: older industry detail ⇒ downgrade to watch
  store_lock_alert_attempts: 3
  earnings_guard_enabled: false
  earnings_guard_sessions: 2
  etf_expression:
    broad_etf: 5
    leveraged: [3, 5]
    sector_etf_derived: true        # sector_etf count = 15 - leveraged
    max_inverse_in_universe: 2
    max_inverse_positions: 1
    inverse_whitelist: [SH, SDS, PSQ, SQQQ, SPXU]

universe:
  provider: arrangement             # arrangement | discovery

probability:
  candidates:
    basket_priority: [broad_etf, low_vol, high_vol, leveraged, sector_etf]

leaderboard:
  entry:
    top_n: 5                        # unchanged; no per-basket override exists
  ceilings:
    broad_etf: 0.25                 # was 0.35
    sector_etf: 0.10
  weights:
    sector_etf: {conformity: 0.455, momentum: 0.545}
  conformity_profiles:
    sector_etf:  # cloned from leveraged: high-ATR funds, not broad-index funds
      atr_pct:        {weight: 0.40, prefer: high, low: 0.0050, high: 0.0300}
      vwap_adherence: {weight: 0.30, prefer: high, low: 0.45,   high: 0.90}
      rvol:           {weight: 0.30, prefer: high, low: 1.00,   high: 2.50}

risk:
  caps:
    sector_nav_overrides: {hedge: 0.03}
```

## Appendix C — record schemas (payload outline)

```json
// plate_registry
{"as_of":"...","registry_hash":"...","source":"quote_plate_list",
 "plates":[{"code":"US.LIST2015","name":"Semiconductors","sector":"Technology",
           "members":["NVDA","AMD"],"n_members":69}], "added":[], "removed":[]}

// sensor_snapshot
{"as_of":"...","mode":"full|proxy|narrow","board_hash":"...","registry_hash":"...",
 "coverage":{"industries":145,"sectors":11,"themes":32,"macros":20,
             "breadth":"full|partial"},
 "regime":{"state":"risk_on","confidence":0.0,"axes":{...}},
 "macros":{...},"sectors":{...},"industries":{...},"themes":{...},
 "data_quality":["..."]}

// arrangement_snapshot
{"as_of":"...","session_date":"...","plan_hash":"...","sensor_snapshot_id":"...",
 "registry_hash":"...","themes":[{"theme":"...","stance":"long","confidence":0.0,
 "numeric_support":["rel_5d"],"story_ids":["..."],"weight":0.25}],
 "universe":{"broad_etf":[],"sector_etf":[],"low_vol":[],"high_vol":[],"leveraged":[]},
 "roles":{"AMAT":"satellite"},"changes":[{"action":"add","ticker":"AMAT"}],
 "validator":{"accepted":true,"downgraded":[],"rejected":[]}}

// arrangement_rejection
{"ticker":"SKF","reason":"below ADDV / spread gate","theme":"banks"}
```

## Appendix D — requirement trace

| Requirement | PRD section |
|---|---|
| Sensorboard layers 0–4, counts, instruments, metric block, refresh cadence, config sketch | 8.1–8.12, Appendix A/B |
| “All 145 computed daily; hourly detail tiered” | 8.2, 8.8, 8.9 |
| Hourly industry coverage reduced to carried-forward, with the reason | 8.8 |
| “Tracked ≠ selectable; structural monitor-only” | 8.9, 10.4 |
| Plate ID mapping caveat; ETF slots by benchmark | 8.10 |
| Numbers first, narrative second | 10.1 |
| Daily freeze / sticky membership / approved cadence | 10.5, 10.6 |
| 12:30 read-only | 2, 5, 8.8, 10.5, 10.6, 11.8 |
| Story dedup, saturating corroboration, no linear copy weight | 9.1–9.4 |
| Scoring-level dedup explicitly deferred | 9.4, 5 |
| Replace discovery; one writer | 11.1 |
| Inverse ETFs via `sector_etf`, 3% sleeve | 10.7, 11.5, 11.7 |
| Membership only; no theme weight in rank | 5, 10.4, 11.6 |
| Ranking formulas unchanged; membership-input deltas enumerated | 11.6 |
| Calibration scope independent of roster | 3, 11.6, 15, 16 |
| Throughput truth (80 names ≠ 80 trades) | 3, 5, 12.2 |
| Token savings / Laya reuse | 9.1, 12.1 |
| Integration, attribution, fail-closed | 11.1–11.9, 13, 14 |
| No shadow rollout (S8 rejected) | 1, 2, 14 |
| 80-slot composition/quotas | 10.4 |

---
