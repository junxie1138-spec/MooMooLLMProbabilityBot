# Probability model, daily inputs, leaderboard, and the no-trade record

> **Historical design record (superseded).** This document describes the retired
> QCA long-bracket/forecaster path. The running application now uses the
> deterministic directional strategy in `src/moomoo_bot/probability/directional.py`;
> the QCA probability forecaster is unregistered and cannot authorize an entry.
> See the [README](../README.md) and [runbook](runbook.md) for current operation.

Status: factual reference. Every number below was read from the code or from
`data/evidence.sqlite3` on 2026-11-25. No forecasts, no opinions, no assumptions.
Items that could not be verified are listed in §12 and labelled as such.

Store window covered: `2026-11-19T15:57:52Z` → `2026-11-25T14:07Z`
(≈942,800 records, 587 MB database + 20 MB WAL).

---

## 1. The pipeline in one paragraph

Each 15-minute bar close the runtime refreshes quotes, bars, news and the
leaderboard. The leaderboard scores and ranks the active universe. The
probability runner takes the top candidates, builds an ATR bracket geometry,
asks an LLM forecaster two questions (bracket outcome probabilities and
direction probability), builds historical base rates for the same geometry,
blends model and base probabilities with a calibrated weight, computes expected
value in stop-risk units (R), and runs a fail-closed gate chain. Only a forecast
that passes every gate becomes an order intent. Every step — including every
rejection — is persisted as an append-only record.

Code path: `src/moomoo_bot/runtime.py` (bar-close sweep) →
`src/moomoo_bot/ranking.py` (leaderboard) →
`src/moomoo_bot/probability/runner.py` (per-candidate orchestration) →
`brackets.py` / `geometry.py` (geometry) → `forecaster.py` + `parser.py` (LLM) →
`labels.py` (base rates) → `calibration.py` (blend weight) → `policy.py`
(EV + gates + sizing) → `validation.py` (final authority check) →
`execution.py` (managed bracket).

---

## 2. What the bot sees every day

### 2.1 Price bars

| Fact | Value | Source |
|---|---|---|
| Bar size | 15 minutes | `config/config.yaml:14`, `broker/moomoo_mcp.py:669,679` (`KLINE_15M`) |
| Adjustment | forward-adjusted (`autype: 1`) | `broker/moomoo_mcp.py:669,679` |
| Session | regular only, extended hours excluded | `config/config.yaml:17`, `:549-550` |
| Per-bar sweep | `cur_bars: 30` | `bars.py:219-227`, `config/config.yaml:552` |
| Startup backfill | `history_bars: 370` | `bars.py:240-245`, `config/config.yaml:15,553` |
| Analysis read | all stored bars, completed only, limit 1,000,000 | `probability/runner.py:242` |
| Stored as | `bar` records | `bars.py:208` |

Stored coverage (read from DB): **58,532 bars, 72 tickers**, all `completed`,
`session_date` from **2026-04-28 to 2026-11-24**, **147 distinct session days**.
Days per ticker: min 4, median 34, max 139. The backfill is what gives a ticker
more days than the bot has been running.

### 2.2 Quotes

`portfolio.refresh` → `get_quotes` → `quote` records
(`portfolio.py:155,188`). Freshness gate: `state.state_stale_seconds: 60`
(`config/config.yaml:322`). Stored: **835,710 quote records across 72 subjects**.
Payload keys: `event_type, is_official, normalized, price, quote_type, source,
tickers, title, volume`.

### 2.3 Universe discovery (daily, whole market)

- Provider `discovery` (`config/config.yaml:171`), enabled (`:184`).
- Runs after **09:00 ET** (`:185`), retry 900 s (`:186`).
- Screens **300 largest caps** (`screen_limit: 300`, `:187`), re-ranked by 5-day
  dollar volume; thresholds `min_market_cap 500M`, `min_price 1.0`,
  `min_turnover 20M`.
- Selects **50 active names**: 25 `low_vol` + 25 `high_vol`
  (`active_names: 50`, `high_vol_share: 0.5`, `:190,194`); held names kept;
  fail-closed (`runtime.py:407-479`).
- Stored as `discovery_snapshot` (`runtime.py:479`).

Stored: **12 snapshots**, each screening 300 names. Active set was 30 (15+15)
through 2026-11-20, then 50 (25+25) from 2026-11-23. Latest snapshot
(2026-11-25T14:00) active names:

```
AAPL ADI AMAT AMD AMZN ANT ASML AVGO BRK.B CAT COST CRWD CSCO CVX DELL GEV
GOOG GOOGL GS HD INTC JNJ JPM KLAC KO LLY LRCX MA META MRVL MSFT MU NFLX
NVDA ORCL PANW PLTR QCOM SKHY SNDK SPCX STX TSLA TSM TXN UNH V WDC WMT XOM
```

Hand-maintained baskets `broad_etf` (5) and `leveraged` (5) live in
`config/baskets.yaml:23-95`. Universe Arrangement v1 and the sensor board are
**disabled** (`config/config.yaml:251`); stored `arrangement_run` = 0,
`sensor_snapshot` = 0.

### 2.4 News and filings

Connectors (`feeds.py:344-390`, config `:473-496`): SEC EDGAR (8-K/10-K/10-Q),
Google News RSS, Fed/SEC/BLS macro RSS, Alpaca News. X and Reddit are off.
Poll every 60 s; item age cap 7 days. Stored `feed_item` (`feeds.py:434`),
then `extraction` (entity/keyword admission) and `interpretation`
(LLM sentiment/importance) via `runtime.py:489-528`.

Stored volumes:

| Day (UTC) | feed_item | interpretation |
|---|---|---|
| 2026-11-19 | 3,422 | 393 |
| 2026-11-20 | 2,330 | 222 |
| 2026-11-21 | 879 | 71 |
| 2026-11-22 | 2,533 | 180 |
| 2026-11-23 | 3,731 | 330 |
| 2026-11-24 | 3,057 | 195 |
| 2026-11-25 (partial) | 1,469 | 104 |
| **total** | **17,421** | **1,495** |

`extraction` total 17,764. Payload keys:
- `feed_item`: `event_type, is_official, normalized, source, text, tickers, title, url`
- `extraction`: `admitted, entities, entity_matches, hints, keywords, reason, source_item_id, tickers, topics`
- `interpretation`: `abstain, category, chunk_offsets, event_time, extraction_id, importance, reasoning_summary, relevant, sentiment, source, source_item_id, supporting_evidence, thesis_impact, ticker, token_usage, uncertainty`

### 2.5 Macro context

SPX/VIX snapshots every 1800 s plus an economic calendar at 08:20 / 08:45 /
10:05 / 14:05 / 16:35 ET (`config/config.yaml:503-515`); stored
`macro_context` (`macro_context.py:348-357`). **41 records.** Payload keys:
`as_of, calendar_as_of, calendar_keywords, events, index_tickers, indices,
indices_as_of, summary`. Calendar keywords: CPI, PCE, Nonfarm Payrolls, Fed
Interest Rate Decision. Macro is interpreter backdrop only, never forecast
evidence (`config/config.yaml:499-501`).

### 2.6 Correlation

Refreshed each bar close; stored `correlation_snapshot`
(`correlation.py:300-303`, `runtime.py:551`). **5,080 records, 60 subjects.**
Sample: cluster `AAPL`, label `broad_market`, 30 members, degraded `min_obs`
pairs. Used for cluster dedupe in candidates and the correlation sizing
multiplier.

### 2.7 Daily schedule (ET)

| Time | Event | Source |
|---|---|---|
| ≥09:00 | discovery screen | `config/config.yaml:185` |
| 09:05–09:20 | sensor-board freeze window (board disabled) | `:231-234` |
| 09:30–16:00 | regular session (half-day close 13:00) | `:163-167` |
| every 15 min | bar close → leaderboard + correlation + probability sweep | `runtime.py:544-568`, `:146-158,733-758` |
| every 15 s | runtime tick | `config/config.yaml:731` |
| every 1 s | managed bracket watcher | `:117` |
| 08:00 / 12:30 / 15:30 | scheduled reviews | `:518` |
| 16:35 | sensor board daily (disabled) | `:231-234` |
| at close | daily state features | `runtime.py:580-594` |

---

## 3. Feature inventory (what is computed, where it lives)

### 3.1 Daily state features → `feature_snapshot`

Computed at session close (`runtime.py:580-594`), written by `features.py`:

| Feature | Code |
|---|---|
| return 1d / 5d | `features.py:113-116` |
| moving averages 5 / 20 | `features.py:117-120` (windows `config/config.yaml` `features.ma_windows [5,20]`) |
| volatility (20-bar window) | `features.py:121` |
| momentum (10-bar window) | `features.py:123` |
| volume_change | `features.py:126` |
| position_qty, position_weight, cash, equity, gross_exposure | `features.py:138-144` |
| split-degraded flagging | `features.py:104` |

Stored: **296 `feature_snapshot` records.** Recorded `inputs.bar_count`:
2 → 167 records, 1 → 110, 3 → 15, 4 → 2, null → 2. Each of `returns`,
`moving_averages`, `volatility`, `momentum`, `volume_change` is marked
`degraded` on 294 records; `adjustments_available: false` on 294. Sample (XOM):
equity 100,000, cash 100,000, gross_exposure 0.

### 3.2 Intraday features (inside each leaderboard snapshot)

| Feature | Code |
|---|---|
| atr / atr_pct | `features.py:187,194` |
| session VWAP | `features.py:201-217` |
| vwap_adherence | `features.py:220` |
| vwap_distance_atr | `features.py:230` |
| rate-of-change 1 / 2 / 3 bars | `features.py:240` |
| rvol vs same-slot baseline | `features.py:250` |
| vol_profile | `features.py:278` |
| assembly | `features.py:325-338` |

These are persisted inside `leaderboard_snapshot` payloads (the `detail` /
`components` fields), not as separate records.

### 3.3 Bar features sent to the forecaster

Built at `probability/forecaster.py:243-257`; persisted in each forecast's
`input_packet.bar_features`. Observed keys:

```
adjustment_epoch, atr, atr_pct, bars, epoch_bars, last_bar_end, last_close,
regime, return_1_bar, return_4_bar, return_session, session_date
```

Sample (2026-11-24T19:45Z bar): atr 0.9432, atr_pct 0.3420, bars 417,
last_close 275.7975, regime `midday`, return_1_bar −0.000987,
return_4_bar +0.000717, return_session +0.009951.

### 3.4 Bracket geometry

- Multi-session ATR over **10 sessions**, overnight gaps excluded:
  `probability/geometry.py:51-95` (`atr_sessions: 10`, `config/config.yaml:34`).
- `sl_bp = clamp(1.5 × atr_pct × 100, 100, 300)`; `tp_bp = 1.5 × sl_bp`:
  `geometry.py:146-156` (`sl_atr 1.5`, `min_sl_bp 100`, `max_sl_bp 300`,
  `reward_risk 1.5`, `config/config.yaml:35-38`).
- Horizon **4 bars** (`horizon_bars: 4`, `config/config.yaml:33`; marked
  provisional — see §12).
- Cost floor: total cost must be ≤ `max_cost_r 0.20` of the stop distance
  (`geometry.py:119-130`, `config/config.yaml:39`).
- Geometry version `equity-atr-v1` (`config/config.yaml:40`).

Observed geometries across the 586 forecasts: `sl 100 / tp 150 / horizon 4`
×432, `sl 300 / tp 450` ×40, remainder other ATR-derived values. All
`reward_risk 1.5`.

---

## 4. The probability model, step by step

### 4.1 Candidate selection

`probability/candidates.py:24-147`, config `:20-29`.

- Source: leaderboard (`candidates.source: leaderboard`).
- `top_n: 5` per basket; `include_held: true`; `require_persistence: false`;
  `max_forecasts_per_bar: 5`.
- Basket priority: `broad_etf, low_vol, high_vol, leveraged`.
- Allocation mode **overlay** (`overlay-v1`): every basket with candidates gets
  a forecast slot; within-basket ordering by
  `rank 0.40 / quality 0.25 / liquidity 0.15 / readiness 0.20`
  (`candidates.py:24-26`).
- Cluster / sector / theme dedupe applied.

### 4.2 The forecaster (LLM)

- Agent `probability_forecaster`, model `efficient`, prompt `v1`
  (`config/config.yaml:54,60-61`; observed `forecaster_settings` in every
  forecast: `agent_version 1`, `model efficient`, `prompt_version v1`).
- Question set **`equity-v2.0`** (`config/config.yaml:43`). Only two questions
  enabled: `long_bracket: true`, `direction: true`; all others false (`:44-51`).
- Prompt context built at `forecaster.py:107-156`: geometry, base rates,
  evidence, portfolio, session semantics, ground rules ("never size or price").
- Evidence = **last 20 interpretations ≤48 h old** for the ticker
  (`forecaster.py:185-211`), IDs included for citation; records stamped at or
  after the decision instant are excluded (`strict_before`).
- Dispatch limits: timeout 180 s, 2 retries, 1 repair, 2 concurrent,
  40 requests/hour (`forecaster.py:268-281`, `config/config.yaml:55-59`).
- Parser: strict, no coercion, probability sums within ±0.02, choice = argmax,
  citation check (`parser.py:29-119`). Raw answers, parsed answers and
  validation issues all persisted (`forecaster.py:362-401`).

Observed `parsed_answers` shape (every forecast):

```json
{
  "cited_evidence_ids": ["…", "…"],
  "direction": {"p": 0.51},
  "long_bracket": {"choice": "neither",
                   "probs": {"neither": 0.91, "stop_first": 0.06, "target_first": 0.03}}
}
```

`raw_answers` additionally carries `rationale`. Sample forecast cited 2
evidence IDs; `state_features_id` was null on that record.

### 4.3 Base rates (historical, same geometry)

`probability/labels.py`.

- Window selection: greedy **non-overlapping**, **same-session only**,
  **contiguous bars only**, **single adjustment epoch**
  (`labels.py:120-167`; config `:104-110`: `same_session_only true`,
  `contiguous_only true`, `exclude_halts true`, `exclude_missing_bars true`,
  `adjustment_epoch_required true`).
- Outcome labelling: `tie_policy: stop_first`, `gap_fill_policy: bar_open`
  (`config/config.yaml:108-109`).
- Laplace smoothing: `p(outcome) = (count + 1) / (n + 3)`
  (`labels.py:222`, three outcomes).
- Warm-start gate: `n ≥ min_independent_windows (60)` and
  `days ≥ min_effective_days` (**config 16**, code default 20)
  (`labels.py:224-230`, `config/config.yaml:64-65`).
- Stored as `base_rate_snapshot` (`runner.py:266`), with `entry_blocked`,
  `gate_reasons`, counts, exclusions.

Stored: **482 snapshots, 29 tickers.** `entry_blocked`: false 390, true 92.
Recorded `gate_reasons` (counts):

| Reason | Count |
|---|---|
| `effective_days 16 < 20` | 45 |
| `independent_windows 6 < 60` | 12 |
| `effective_days 1 < 16` | 12 |
| `effective_days 2 < 16` | 11 |
| `effective_days 4 < 16` | 10 |
| `effective_days 3 < 16` | 9 |
| `effective_days 15 < 16` | 5 |
| `independent_windows 7 < 60` | 5 |
| `independent_windows 8 < 60` | 4 |
| `independent_windows 15 < 60` | 4 |

(The `< 20` strings were written before `min_effective_days` was set to 16;
both appear in the store.) Distinct days per snapshot: min 1, median 31, max 34.
Exclusion totals: overlapping windows 192,290; cross-close 50,400;
insufficient bars 1,742.

Valid sample (JNJ): 349 valid windows, 96 independent, 17 days; counts
neither 90 / stop 5 / target 1 → probabilities 0.9192 / 0.0606 / 0.0202.

### 4.4 Calibration (the blend weight)

`probability/calibration.py`.

- Fits `w_model` by Brier score on a 100-step grid, day-clustered bootstrap
  400 samples, per-ticker horizon thinning
  (`calibration.py:30-40,104-178`; config `:72-74`).
- Objective `llm_skill`; refit every 900 s or ≥20 new labels
  (`config/config.yaml:67-70`).
- Prior `w_model = 0.5` (`config/config.yaml:66`).
- Drift: Page-Hinkley; `drift_action: base` zeroes `w_model`
  (`calibration.py:279-312`, `config/config.yaml:69`).
- Stored as `calibration_fit` (`calibration.py:404-407`).

Stored: **62 fits. Every one has `w_model = 0.5`** (the prior),
`model_weight_zero: false`, `n_windows` 0–32, `effective_days` 0–2,
`prior_w 0.5`, objective `llm_skill`, Brier fields null. No fit ever moved the
weight off the prior.

Blend (`policy.py:19-29`): `p = w·p_model + (1−w)·p_base`, renormalized.
Every forecast's `calibration_weights` records `{w_model: 0.5}`.

### 4.5 Expected value (in R, stop-risk units)

`policy.py:32-48`, exact formula:

```python
rr = tp_bp / sl_bp
EV = (p_target * (rr - target_cost_bp / sl_bp)
      - p_stop  * (1  + stop_cost_bp   / sl_bp)
      - p_neither * (time_cost_bp      / sl_bp))
```

Three EVs are persisted (`policy.py:57-66`):
- `ev_raw_r` — model probabilities only
- `ev_base_r` — base-rate probabilities only
- `ev_calibrated_r` — blended probabilities
- `model_contribution_r = ev_calibrated_r − ev_base_r`

Costs (`config/config.yaml:95-99`, `geometry.py:98-116`): entry 5.5 bp,
target exit 2.0 bp, stop exit 10.0 bp, time exit 4.0 bp. Every forecast's
`cost_snapshot` records `{entry_bp 5.5, source "configured", stop_exit_bp 10,
target_exit_bp 2, time_exit_bp 4}`.

### 4.6 The gate chain (fail-closed, full trace persisted)

`policy.py:89-255`. A forecast gets `action: buy` **only if the reason list is
empty** (`policy.py:252-255`). Gates in order:

1. parser / `forecast_valid`
2. `ticker_match`
3. `candidate_eligible`
4. `no_open_bracket`
5. `legacy_position_cutover` (`leave_until_flat`, `config/config.yaml:133`)
6. `fresh_quote_and_state` (60 s)
7. `no_unknown_orders`
8. `operator_clear`
9. `competition_caps`
10. `session_window` — regular session only, and
    `now + horizon_minutes + session_exit_buffer_minutes (5) ≤ close`
    (`runner.py:155-163`, `config/config.yaml:18`)
11. `base_rates_valid` (warm-start gates above)
12. `geometry_match` (base rates must be for this geometry)
13. `cost_floor`
14. `drift_not_paused`
15. `min_edge` — `ev_calibrated_r ≥ 0.15` (`config/config.yaml:77`, `policy.py:211`)
16. `model_contribution` — `≥ 0.02 R` under `llm_skill`
    (`config/config.yaml:70-71`, `policy.py:219-224`)
17. `direction_margin` — `p ≥ 0.53` (`direction_margin 0.03`,
    `config/config.yaml:78`, `policy.py:227-230`)
18. `direction_consistency` (`policy.py:231-234`)
19. `validated_skill` — optional, **off** (`require_validated_skill false`,
    `config/config.yaml:80`, `policy.py:235-244`)

Pre-forecast skips (recorded as `extraction/forecast_skipped`,
`runner.py:520-525`): geometry cost floor, no ATR, close-window does not fit
("outcome window does not fit before the close"), no recent evidence
(`runner.py:283-287`).

The full gate trace is persisted on every forecast, pass or fail
(`policy.py:399-428`, write at `:426`).

### 4.7 Sizing and entry caps

- Risk per trade **0.35%** of equity, confidence clip [0.5, 1.5],
  high-volatility multiplier 0.5, drawdown multiplier 0.5 below 1% drawdown
  (`config/config.yaml:83-87`, `policy.py:263-284`).
- Correlation method `positive_same_side_rho` (`config/config.yaml:88`).
- Cap headrooms (`sizing.py:132-158`): single name **8%**, sector **25%**,
  cluster **10%** (and cluster ≤60% of its basket budget), basket ceilings
  **35% broad ETF / 25% low-vol / 10% high-vol / 5% leveraged**, total-gross
  **75%**, cash hard floor **25%** (`config/config.yaml:556-566,643-648`).
  Look-through: ETF holdings count against the underlying name; total gross uses
  direct weights so ETF holdings are not double counted.
- Min trade notional **$50** (`config/config.yaml:335`).
- Entry caps: **1 per bar, 10 per session, open brackets uncapped by default
  (nullable), 40 order legs per session** (`config/config.yaml:89-92`,
  `policy.py:476-502`).
- Sizing blocks recorded at `policy.py:298-353`.

### 4.8 Execution

- `protection_mode: managed` — bot-side bracket watcher, no broker-side stop
  (`config/config.yaml:114`).
- `entry_mode: marketable_limit`, max entry slip 10 bp (`:115-116`).
- Watcher interval 1 s; stop exit slip 10 bp; exit chase step 10 bp, max
  150 bp; time stop on; **overnight positions not allowed**;
  `native_capability_required: true` (`:117-123`).
- Final validator: forecast authority, TTL, sizing match, all gates passed
  (`validation.py:411-456`); rejection → `extraction/probability_entry_rejected`
  (`runner.py:495-503`).
- Risk kill switches: **3% daily loss stop, 10% max drawdown**
  (`config/config.yaml:336-337`, `validation.py:222-293`).

---

## 5. The leaderboard system

### 5.1 What it is

A per-bar-close cross-sectional screen of the active universe. It scores,
ranks, smooths and gates names; it does **not** trade. Config block
`leaderboard:` (`config/config.yaml:539-686`), enabled (`:539`),
`bar_minutes` (`:541`).

### 5.2 Eligibility (a failed gate means NO score, not a low score)

`eligibility.py:42-90`, `config/config.yaml:600-607`, `ranking.py:212-214`:

| Gate | Threshold |
|---|---|
| average daily dollar volume | ≥ $20M (5-session lookback) |
| spread | ≤ 25 bp (only when the book is known) |
| execution cost (spread + 2× slippage reserve) | ≤ 60 bp |
| bar age | ≤ 1200 s |
| price | ≥ $1.0 |
| instrument eligibility | competition rules first (`competition.py:69-85`) |
| basket ceiling | basket must have budget > 0 |

Competition instrument gates: stock/ETF only, min cap $500M, metadata stale
> 3600 s fails closed (`competition.py:69-85`, `config/config.yaml:283-290`).

### 5.3 Score components and weights

- Components: `conformity`, `news`, `momentum` (`ranking.py:39`).
- Shipped weights: **conformity 0.5, momentum 0.5, news 0.0**
  (`config/config.yaml:572-576`; comment at `:568-571` states the base score is
  the weighted mean of conformity and momentum only).
- Component sub-weights include `rvol weight 0.30, prefer high, low 1.00,
  high 2.50` (`config/config.yaml:640`).
- Normalization within group: `ranking.py:258-265`, `scoring/normalize.py:84-92`.
- Basket weighting applied; smoothing = median/EMA over **3 bars**
  (`ranking.py:98-107,233-241`, `config/config.yaml:629-632`).

### 5.4 Rank, percentile, persistence, entry_ready

- Rank and percentile computed within `(basket, regime)`
  (`ranking.py:265-273`).
- `persistence` = consecutive bars in top-N (`ranking.py:110-120`).
- `entry_ready = rank ≤ top_n AND streak ≥ needed AND eligible AND not blocked`
  (`ranking.py:269-273`); `top_n 5`, `consecutive 2`
  (`config/config.yaml:662-668`).
- Snapshot write / supersede / links: `ranking.py:285-297`.

### 5.5 Baskets and ceilings

`config/baskets.yaml:23-95`; ceilings `config/config.yaml:558-566`:

| Basket | NAV ceiling |
|---|---|
| broad_etf | 0.35 |
| low_vol | 0.25 |
| high_vol | 0.10 |
| leveraged | 0.05 |

Cash target 0.25, hard floor 0.15 (`config/config.yaml:564-566`). Ceilings sum
to 0.75 = 1 − cash target.

### 5.6 What is actually stored

**5,080 `leaderboard_snapshot` records, 60 subjects**, last at
2026-11-24T21:00Z.

- eligible 4,758 / ineligible 322; blocked 73; `entry_ready: true` 1,486.
- Regimes: midday 3,528 / close 1,078 / open 474.
- Baskets: low_vol 2,075 / high_vol 2,075 / broad_etf 515 / leveraged 415.
- Recorded eligibility reasons: "basket disabled (ceiling 0)" ×150,
  "bar stale (1473s > 1200s)" ×60, "bar stale (7364s)" ×35, several
  "spread above 25bps", "instrument metadata unavailable" ×2.

`LeaderboardRow` fields (`ranking.py:42-71`): `ticker, as_of, bar_end,
bar_age_seconds, basket, regime, sector, cluster, theme, components, weights,
raw_score, score, score_age_seconds, rank, percentile, top_n, persistence,
entry_ready, eligible, eligibility_reason, blocked, block_reason, degraded,
detail, spread_bps, cost_bps, addv_usd`.

Worked sample (WMT, low_vol, close regime): score 69.31, raw 83.89, rank 6,
percentile 70.59, persistence 0; components conformity 90.39 / momentum 77.39 /
news 50.0; weights conformity 0.5 / momentum 0.5; cost 14.54 bp, spread
4.54 bp, ADDV $2.70B; sector consumer_staples, cluster AAPL;
`entry_ready: false`.

### 5.7 Read-only CLI

`scripts/leaderboard.py` — no broker connection, no scoring, no orders.

```
uv run python scripts/leaderboard.py
uv run python scripts/leaderboard.py --basket high_vol --rows 10
uv run python scripts/leaderboard.py --ticker NVDA --json
uv run python scripts/leaderboard.py --summary
uv run python scripts/leaderboard.py --as-of 2026-11-24T19:45:00Z
```

Flags: `--config --store --basket --ticker --as-of --rows --json --summary`.
Default store from `store.path`; default row limit `leaderboard.view.cli_rows`
25 (`config/config.yaml:686`).

---

## 6. Why there are no trades — the recorded facts

This section reports only what is in the store and the config. Counts were
computed by read-only SQL on 2026-11-25 (queries in §11).

### 6.1 Headline counts

| Record | Count |
|---|---|
| `trade` | **0** |
| `forecast` | **586** (23 tickers) |
| forecasts with `action: no-action` | **586 / 586** |
| forecasts with `action: buy` | **0** |
| `decision` (legacy lane) | 10, all 2026-11-19, all `proposed` |
| `decision_transition` | 9, all → `abandoned` |

Forecasts per session: 11-19 → 68, 11-20 → 210, 11-23 → 156, 11-24 → 152.
All carry `question_set equity-v2.0`, `forecaster_version v1`.
The 10 legacy decisions (NVDA, IWM, DIA, VTI, QQQ, SPY, SNDK, INTC, MU, AMD;
lane slow, trigger scheduled_review 08:00 ET) were all abandoned on 11-19.

### 6.2 Every calibrated EV on record is negative

237 forecasts carry EV fields (the other 349 record an EV-unavailable reason,
§6.4). Across those 237:

| Metric | min | median | max |
|---|---|---|---|
| `ev_raw_r` (model only) | −0.2614 | −0.1125 | **+0.0501** |
| `ev_base_r` (base only) | −0.1713 | −0.1153 | −0.0572 |
| `ev_calibrated_r` (blended) | −0.2049 | −0.1166 | **−0.0287** |

Configured threshold: `min_edge_r = 0.15` (`config/config.yaml:77`).
The maximum calibrated EV observed (−0.0287 R) is below that threshold.
The maximum raw model EV (+0.0501 R) is also below it.

### 6.3 Gate failures recorded in the traces

Counts of failed gates across all 586 forecasts (a forecast can fail several):

| Gate | Failures |
|---|---|
| `min_edge` | 293 |
| `model_contribution` | 264 |
| `direction_margin` | 196 |
| `base_rates_valid` | 56 |
| `geometry_match` | 56 |
| `direction_consistency` | 56 |
| `legacy_position_cutover` | 20 |
| `session_window` | 20 |
| `fresh_quote_and_state` | 5 |

Recorded reason strings (counts):

| Reason | Count |
|---|---|
| "direction probability unavailable" | 112 |
| "base rates were built for a different geometry" | 56 |
| "EV unavailable: invalid model/base probabilities" | 56 |
| "EV unavailable" | 56 |
| "legacy position not adopted by the cutover policy" | 20 |
| "inside the prohibited session-boundary window" | 20 |
| direction p 0.42 below 0.53 | 19 |
| direction p 0.52 below 0.53 | 16 |
| direction p 0.44 below 0.53 | 14 |
| direction p 0.38 below 0.53 | 12 |
| "independent_windows 6 < 60; effective_days 1 < 16" | 12 |
| "model contribution −0.001R below the llm_skill minimum" | 11 |

Example — the most recent forecast's trace:
`min_edge` false ("calibrated EV −0.121R below min_edge_r"),
`model_contribution` false ("0.008R below the llm_skill minimum"),
`direction_margin` false ("0.51 below 0.53").

### 6.4 The model never earned calibration weight

All 62 `calibration_fit` records have `w_model = 0.5` (the prior),
`n_windows` 0–32, `effective_days` 0–2, Brier fields null (§4.4). The
`llm_skill` objective requires `model_contribution ≥ 0.02 R`
(`config/config.yaml:70-71`); 264 forecasts failed that gate.

### 6.5 Base-rate warm start blocked entries

92 of 482 base-rate snapshots have `entry_blocked: true`, with the
`effective_days` / `independent_windows` reasons tabulated in §4.3. The
thresholds are `min_independent_windows 60` and `min_effective_days 16`
(config; code default 20). 56 forecasts failed `base_rates_valid` and 56
failed `geometry_match`.

### 6.6 Realized outcomes of the labelled forecasts

293 `forecast_label` records:

| Outcome | Count |
|---|---|
| neither (time exit) | 240 |
| stop_first | 32 |
| target_first | 3 |
| unlabelable (reason `cross_close`) | 18 |

`realized_r` (n = 275): mean **−0.2867**, min −1.155, max +1.475.

### 6.7 Session-boundary and legacy blocks

20 forecasts failed `session_window` ("inside the prohibited session-boundary
window"); the runner pre-skips candidates whose horizon + 5-minute buffer does
not fit before the close (`runner.py:155-163`). 20 failed
`legacy_position_cutover` ("legacy position not adopted by the cutover
policy"); the cutover policy is `leave_until_flat` (`config/config.yaml:133`).

### 6.8 Summary of the recorded state

Zero trades. Zero buy actions. Every calibrated EV negative and below the
0.15 R floor. The blend weight never left its 0.5 prior. The labelled outcomes
are 240 neither / 32 stop / 3 target with mean realized R −0.2867. These are
the measurements; no cause beyond the recorded gate reasons is asserted here.

---

## 7. Competition and risk walls

Pinned paper account **5830191** (`config/config.yaml:311`); hard transport pin
`ALLOWED_ACCOUNT_ID` (`broker/moomoo_mcp.py:194`). Market id 100; quote calls
60/30 s, order calls 10/30 s.

Competition rules (`competition.py:37-60`, `config/config.yaml:283-290`,
`docs/competition-rules.md`):

| Rule | Limit |
|---|---|
| stake | $100,000 |
| executed orders / day | 200 |
| open positions | 100 |
| single stock | ≤ 40% |
| instrument types | stock, etf |
| min price | $1.0 |
| min market cap | $500M |
| instrument metadata staleness | > 3600 s fails closed |

Exits are never blocked (`competition.py:8-9`). Ledger counting
`competition.py:114-132`; positions `:139-160`; single-stock `:164-175`;
cost reserve `:186-188`.

Bot risk is tighter than the competition wall: max position 25%, max factor
40% (`config/config.yaml:330-331`), factor groups `semis_ai_hardware`
[NVDA, AMD, MU] and `mega_cap_tech` [GOOGL, TSLA]; daily loss stop 3%, max
drawdown 10% (`:336-337`). Trading is long-only, fractional shares disabled
(`config/config.yaml` trading block; gate 3 failed 2026-11-18).

---

## 8. Storage map

### 8.1 The store

Single SQLite file `data/evidence.sqlite3` (`store.path`,
`config/config.yaml:723`). **Gitignored** (`.gitignore` ignores `data/`); it is
not pulled by `git pull`. OneDrive sync is the only other transport.

One append-only table `records` (`store/store.py:31-44`):

```
seq, id, type, recorded_at, effective_at, producer, schema_version,
supersedes, subject, payload, links
```

- Bitemporal: `recorded_at` (when written) vs `effective_at` (when true).
- Corrections use `supersedes`, never edits.
- WAL journal, `synchronous FULL` (`store.py:100-101`).
- Authorizer denies UPDATE / DELETE / DROP / ALTER (`store.py:50-56,107-118`).
- Append `store.py:125-138`; query `:314-327`; get/latest/history `:300-366`.
- `as_of` reconstruction supported by the query API and the leaderboard CLI.

### 8.2 Record types, counts, writers

37 registered types (`store/schemas.py:19-66`). Counts as of 2026-11-25:

| Type | Count | Writer (file:line) |
|---|---|---|
| quote | 835,710 | `portfolio.py:155,188` |
| bar | 58,532 | `bars.py:208` |
| extraction | 17,764 | feeds/interpret pipeline; skips `runner.py:520-525`, rejections `:495-503` |
| feed_item | 17,421 | `feeds.py:434` |
| correlation_snapshot | 5,080 | `correlation.py:300-303` |
| leaderboard_snapshot | 5,080 | `ranking.py:285-297` |
| interpretation | 1,495 | `runtime.py:489-528` |
| forecast | 586 | `probability/policy.py:426` |
| base_rate_snapshot | 482 | `probability/runner.py:266` |
| feature_snapshot | 296 | `features.py` via `runtime.py:580-594` |
| forecast_label | 293 | `probability/runner.py:564` |
| calibration_fit | 62 | `probability/calibration.py:404-407` |
| macro_context | 41 | `macro_context.py:348-357` |
| risk_observation | 20 | `risk.py` |
| discovery_snapshot | 12 | `runtime.py:479` |
| decision | 10 | `decision_log.py:25-109` |
| decision_transition | 9 | `decision_log.py:25-109` |
| dream_proposal | 9 | `dreaming/` |
| proposal | 9 | orchestrator |
| risk_resolution | 5 | `risk.py` |
| dream_memory | 3 | `dreaming/` (status staged, `activated_at` null, base_version 2) |
| dream_run | 2 | `dreaming/` (status staged) |
| digest | 1 | `runtime.py:670` |
| thesis | 1 | stories/thesis layer |
| trade | **0** | `execution.py` |
| sensor_snapshot | **0** | sensorboard (disabled) |
| arrangement_run | **0** | arrangement (disabled) |

Key payload schemas: `Forecast` `store/schemas.py:336-408`; `ForecastLabel`
`:412-455`; `BaseRateSnapshot` `:459-510`; `CalibrationFit` `:514-557`;
`Trade` `:561-629`; `OrderIntent` `:714-788`; deterministic client order ids
`:791-810`. Decision states `:70-74`.

Evidence citation helpers: `citations.py:16-40`, retrieval
`retrieval.py:86-170`.

### 8.3 Dreaming (offline, report-only)

`scripts/dream.py`; report dir `data/dreams` (`config/config.yaml:139`);
review `dream-review-v1` (`:141`). **Live injection disabled**:
`probability.dreaming.live.enabled: false` (`:150`), max 3 notes × 240 chars
(`:151-152`). Notes never change probabilities or policy (`:135-137`).
Stored: 2 `dream_run` (staged), 3 `dream_memory` (staged, not activated),
9 `dream_proposal`.

---

## 9. Code index (module → responsibility)

| Module | Responsibility |
|---|---|
| `runtime.py` | bar-close sweep, discovery, feeds, features, digest; tick loop |
| `ranking.py` | leaderboard scoring, smoothing, rank/percentile/persistence/entry_ready, snapshot persistence |
| `eligibility.py` | leaderboard eligibility gates |
| `scoring/normalize.py` | within-group normalization |
| `features.py` | daily state + intraday features |
| `bars.py` | bar sweep/backfill, `bar` writes |
| `feeds.py` | news/filing connectors, `feed_item` writes |
| `interpret.py` | extraction + interpretation |
| `macro_context.py` | indices + economic calendar |
| `correlation.py` | cluster/correlation snapshots |
| `discovery.py` | whole-market screen |
| `baskets.py` | basket membership |
| `competition.py` | contest rules, ledger, instrument gates |
| `probability/candidates.py` | overlay candidate selection |
| `probability/geometry.py` | ATR bracket geometry + cost floor |
| `probability/brackets.py` | bracket lifecycle |
| `probability/forecaster.py` | prompt build, dispatch, evidence, persistence |
| `probability/parser.py` | strict answer parsing |
| `probability/labels.py` | base-rate windows, Laplace probs, warm-start gate |
| `probability/calibration.py` | w_model fit, drift, `calibration_fit` |
| `probability/policy.py` | EV, blend, gate chain, sizing, forecast write |
| `probability/runner.py` | per-candidate orchestration, session window, labels |
| `probability/hashes.py` | geometry/screen/context hashes |
| `probability/dream_benchmark.py` | offline dream replay instrumentation (WIP, uncommitted) |
| `sizing.py` | cap headrooms, look-through |
| `validation.py` | final entry authority + risk kill switches |
| `execution.py` | managed bracket execution |
| `portfolio.py` | quotes, account state |
| `risk.py` | risk observations/resolutions |
| `operator.py` | operator clear flag |
| `store/store.py`, `store/schemas.py` | append-only store + record schemas |
| `decision_log.py` | legacy decision lane |
| `dreaming/` | offline dream runs, proposals, staged memory |
| `arrangement/`, `sensorboard/`, `stories.py` | disabled layers (config:251) |
| `broker/moomoo_mcp.py` | transport, account pin, kline/quote calls |
| `config.py`, `clock.py`, `calendar.py` | config snapshot, UTC helpers, session calendar |

---

## 10. Scripts index

| Script | Reads | Writes | Places orders? |
|---|---|---|---|
| `scripts/leaderboard.py` | store | stdout only | no |
| `scripts/audit_trace.py` | store | stdout only | no |
| `scripts/discover.py` | broker quotes | `discovery_snapshot` | no |
| `scripts/backfill_history.py` | broker klines | `bar` | no |
| `scripts/calibrate.py` | store | `data/replay-comparisons.jsonl` | no |
| `scripts/measure_horizon.py` | stored bars | `docs/horizon-findings-v2.*` | no |
| `scripts/dream.py` | store | `data/dreams`, dream records | no |
| `scripts/benchmark_dreaming.py` | store | benchmark artifacts | no |
| `scripts/research_*.py` | stored bars/quotes | research docs/json | no |
| `scripts/probe_auction_execution.py` | stored QQQ data | probe json | no |
| `scripts/probe_gates.py` / `probe_gates_v2.py` | broker | `docs/gate-findings*.*` | **yes — live paper orders on 5830191** |
| `scripts/localagentsweeper.py` | sweep loop | logs | no |

`probe_gates_v2.py` is the only script that places orders; it requires explicit
authorization.

---

## 11. Reproducible queries

Read-only connection (never opens the writer):

```python
import sqlite3, json
con = sqlite3.connect("file:data/evidence.sqlite3?mode=ro", uri=True)
```

Counts by type:

```sql
SELECT type, COUNT(*) FROM records GROUP BY type ORDER BY 2 DESC;
```

Forecasts and actions:

```sql
SELECT json_extract(payload,'$.session_date') d,
       json_extract(payload,'$.action') a, COUNT(*)
FROM records WHERE type='forecast' GROUP BY d, a;
```

Calibrated EV distribution:

```sql
SELECT MIN(json_extract(payload,'$.ev_calibrated_r')),
       AVG(json_extract(payload,'$.ev_calibrated_r')),
       MAX(json_extract(payload,'$.ev_calibrated_r'))
FROM records WHERE type='forecast'
  AND json_extract(payload,'$.ev_calibrated_r') IS NOT NULL;
```

Failed-gate counts (`gate_trace` is a list of `{gate, passed, reasons[]}`;
`records.type` must be qualified because `json_each` also exposes a `type`
column):

```sql
SELECT json_extract(g.value,'$.gate') gate, COUNT(*)
FROM records, json_each(json_extract(records.payload,'$.gate_trace')) g
WHERE records.type='forecast' AND json_extract(g.value,'$.passed')=0
GROUP BY gate ORDER BY 2 DESC;
```

Label outcomes:

```sql
SELECT json_extract(payload,'$.outcome'), COUNT(*)
FROM records WHERE type='forecast_label' GROUP BY 1;
```

Leaderboard eligibility:

```sql
SELECT json_extract(payload,'$.eligible'), COUNT(*)
FROM records WHERE type='leaderboard_snapshot' GROUP BY 1;
```

CLI equivalents: `scripts/leaderboard.py --summary`, `--ticker NVDA --json`,
`--as-of <UTC ISO>`; `scripts/audit_trace.py` for a single forecast lineage.

---

## 12. Unverified / flagged items (not assumptions)

These are explicitly **not** established facts; they are open items observed
while writing this document:

1. `horizon_bars: 4` (`config/config.yaml:33`) is marked provisional;
   `docs/horizon-findings-v2.md:12` recommends 2 bars. The config still says 4.
2. `min_effective_days: 16` (config:65) differs from the code default 20
   (`labels.py:225`, `calibration.py:334`, `candidates.py:43,103`,
   `policy.py:238`). Both `< 20` and `< 16` reason strings exist in the store.
3. `fee_per_order: 0.0` (`config/config.yaml:452`) is a placeholder.
4. Competition gate 13 (cancel-counting semantics,
   `docs/competition-rules.md:61-66`) was not verified against the broker.
5. `config/baskets.yaml` ETF holdings are approximate seeds, not live
   look-through data.
6. Sensorboard / arrangement / stories internals were not fully read; those
   layers are disabled (`config/config.yaml:251`) and have zero records.
7. `docs/runbook.md` has cadence notes (`:129`) but no ET timeline table; the
   schedule in §2.7 was assembled from config and runtime code.

---

## 13. Related documents

- `docs/PRD_Probability_Order_Placement_v2.md` — engine PRD
- `docs/implementation-plan-v2.md` — build plan
- `docs/competition-rules.md` — contest wall
- `docs/horizon-findings-v2.md` / `.json` — horizon measurement
- `docs/gate-findings-v2.md` / `.json` — gate probe results
- `docs/dreaming.md`, `docs/dream-benchmark.md` — offline dreaming
- `docs/strategy-overnight-carry.md` — overnight-carry research (v8, PASS)
- `docs/runbook.md` — operations