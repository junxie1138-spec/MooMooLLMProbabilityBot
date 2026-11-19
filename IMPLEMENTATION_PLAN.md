# Implementation Plan — Basket Leaderboard Strategy for moomoo-bot

**Target repo:** `C:\Users\aiden\Documents\VScode_Work\QoderTradingChallenge` (Python 3.12, asyncio modules wired via Protocols, SQLite bitemporal evidence store, moomoo MCP broker via Qoder proxy — no local OpenD).

**Source spec:** attached design doc — basket leaderboard selection + separate risk layer, 15-minute completed bars, top-5 per basket, correlation/cluster caps, blocked capacity stays cash.

**Competition rules (resolved from `docs/competition-rules.md`):** $100k initial bankroll (sizing uses live equity); **200 executed orders per trading day** (executed = broker-accepted; ledger-derived, restart-safe); max 100 positions (incl. resting buys); ≤40% single-stock exposure; US stocks/ETFs only (options permitted, not traded); price ≥ $1; market cap ≥ $500m; simulator cost reserve; no reset/revival. All already enforced in `competition.py` + `validation.py` + `execution.py` + `risk.py` — **entries only, never blocking exits**. This plan reuses that wall; it does not rebuild it.

**Paper account:** repo pins `broker.paper_acc_id` in `config/config.yaml`, fail-closed in the broker transport. **Verified 2026-11-18** via `sim_trade_account_list` on the re-approved login: 5827152 = "US Margin Account [Paper Trading]" (test book, $1,000,000, flat), 5829978 = the challenge book. The runtime is deliberately pinned to 5827152 while testing; restore 5829978 before the contest. The earlier login's 5830191/5828025 books are not visible here.

---

## 1. What already exists — reuse, don't rebuild

| Design requirement | Existing code |
| --- | --- |
| Eligibility: universe, price/cap floors, tradability, staleness | `competition.py` `instrument_eligibility` (fail-closed), `portfolio.py` snapshot/instruments |
| Order budget 200/day, position cap, 40% ceiling, cost reserve | `competition.py`, `validation.validate`, `execution._submit` re-checks |
| Reconcile before retry (unknown order result) | `execution.py` write-ahead `order_intent` ledger (:418), `recover()` (:602), TTL revalidation |
| News ingestion + dedup | `feeds.py` connectors + `FeedItem.dedupe_key` (:52) |
| Event novelty / re-report discount | `triggers.py` shingle/Jaccard clustering + novelty (:97–134) |
| Sentiment + model confidence | `interpret.py` LLM majority-vote sentiment, abstain-on-tie (:183–203) |
| Time decay | `risk.py` half-life decay machinery (:34–90) |
| Composite-score pattern | `triggers.priority_score` (:28) — template for basket composite |
| Sector/theme caps | `risk.factor_groups` + `risk.max_factor_pct` (config :65–69) |
| 3–4 scheduled checks/day | `reviews.schedule_et: ["08:00","12:30","15:30"]` + `orchestrator.scheduled_reviews_due` (:525), durable fired-tracking |
| Immediate risk exits, kill switch, daily-loss stop | `risk.py` tiers/actions, `validation.py` (:133, :189); exits bypass competition caps |
| Session/time semantics, completed-bar safety foundation | `clock.py`, `calendar.py` (frozen interfaces) |
| Decision audit log | `store/decision_log.py`, citations, config snapshots |
| Control arm / attribution for calibration | `measurement.VirtualBook`, `daily_returns` (:136) |
| Eval harness | `harness.py` (labeled articles; extend for bar replay) |

## 2. Gaps this plan builds

1. **15-minute bar data** — broker wrapper has no kline calls at all; `features.py` builds daily bars from ticks.
2. **ATR / VWAP / RVOL / ROC** intraday features.
3. **Baskets** — assignment, profiles, ceilings; nothing basket-aware exists.
4. **Scoring → smoothing → percentile ranking → top-5** with persistence tracking.
5. **News velocity score** composing existing dedup/novelty/sentiment/decay into the spec formula.
6. **Rolling price correlation + clusters + ETF look-through** (existing clustering is text-based, not returns-based).
7. **Volatility-based sizing × rank multiplier** (current `validation.size_order` is target-weight → delta-qty; keep it as the final step, feed it target weights).
8. **Runtime main loop** — no asyncio entrypoint exists yet; modules are unwired.
9. **Bar replay harness** for calibration.

## 3. Config additions (`config/config.yaml`, hot-reloaded)

New `leaderboard:` block — all spec numbers live here, never hardcoded:

- `baskets:` per-ticker assignment + sector/theme labels + ETF look-through holdings maps (separate `config/baskets.yaml` if large). Ceilings: broad ETFs 0.35, low-vol 0.25, high-vol 0.15, leveraged 0.0 (disabled).
- `cash:` target 0.25, hard floor 0.15.
- `weights:` conformity/momentum base-score weights per basket — ETF (0.625/0.375), low-vol (0.50/0.50), high-vol (0.455/0.545). News is not weighted into the base score.
- `conformity_profiles:` per-basket ATR/VWAP/RVOL fit weights.
- `eligibility:` min ADDV $20M, max spread/execution cost, bar freshness max age.
- `smoothing:` median over 3 completed bars (EMA alternative).
- `correlation:` window 60 bars, min_obs 40, cluster_threshold 0.70, near_duplicate 0.85.
- `caps:` cluster ≤ 0.10 NAV and ≤ 0.60 of basket budget; sector ≤ 0.25 NAV (wire into existing `risk.factor_groups`); single-name working cap (tighter than competition 40%).
- `sizing:` risk_per_name (propose 0.25–0.5% equity), stop = ATR×2; rank multipliers ≥90th→1.25, 70–90th→1.00, 40–70th→0.75 hold/reduce-only, <40th→0 exit-review.
- `entry:` top-5 for 2 consecutive completed bars; execute no earlier than bar t+1.
- `budget:` internal ~100 order events/day target, 50–75 ring-fenced for rank changes (competition 200/day ledger remains the hard outer wall).
- `regimes:` time-of-day buckets (open/midday/close) for score normalization.
- Reuse `reviews.schedule_et` for the 3–4 rank-based portfolio checks; add a slot if 4 are wanted.

## 4. Phases

### P1 — Intraday data layer
- Add `quote_cur_kline` / `quote_history_kline` to `broker/moomoo_mcp.py` (15-min period); new `Bar` type in `broker/types.py` (OHLCV, bar-start/end, completed flag); fake-broker support + rate-limit budgeting in `session.py`.
- Completed-bars-only rule: a bar is usable only after its end timestamp passes against `clock.py`; drop the forming bar everywhere.
- Persist bars to the evidence store. **Frozen-schema caution:** `store/schemas.py` is frozen (rename = migration); add new record/state names additively and document them, never mutate existing ones.
- Bar recorder runs from day one so P8 replay has data.
- Universe: expand `universe.tickers` (currently 5 names) into per-basket seed lists in `baskets.yaml`, screened through existing `instrument_eligibility`. Intraday price-floor re-check already handled by the live-quote gate.
- Tests: forming-bar exclusion, stale-bar rejection, kline wrapper against fake broker, schema-addition invariants.

### P2 — Intraday features
- Extend `features.py`: ATR%, session VWAP, VWAP distance/ATR, VWAP adherence, RVOL vs same-time-of-day baseline, 1–3 bar ROC, intraday vol profile — all on completed 15-min bars, split-adjusted like existing features.
- Tests: known-value fixtures; RVOL baseline uses regime buckets, not flat average.

### P3 — Component scores
- New `scoring/` package:
  - **Conformity**: per-basket profile functions (high ATR good for high-vol basket, bad for ETF basket — no generic formula). Leveraged profile stubbed, basket disabled.
  - **News velocity**: compose `feeds` dedup + `triggers` novelty + `interpret` sentiment/confidence + `risk` half-life decay into `sentiment × novelty × decay × source_quality × confidence`; `news_score = 50 + 50 × clamp(net, -1, +1)`; strong negative → `block_new_longs` risk observation through the existing `RiskEngine` provenance machinery; min quality/confidence threshold before news can add risk. Source-quality table in config.
  - **Momentum**: ROC + VWAP-distance + direction + news-agreement gate (positive headline + price sharply below VWAP ⇒ no strong confirmation).
- Normalize each component 0–100 within basket × regime.
- Tests: conformity direction flips across baskets; 10 copies of one headline = one catalyst; negative-news block; agreement gate.

### P4 — Composite, ranking, leaderboard
- Basket-weighted composite → 3-bar median → within-basket percentile → rank; top-5 flag + consecutive-bar persistence + score age. Rank 6+ never promoted.
- New `ranking.py`; persist leaderboard snapshots as evidence records (additive states).
- Read-only leaderboard view (CLI table from the store): raw/smoothed score, rank, percentile, components, score age, persistence, freshness, spread/liquidity, sector + cluster, eligibility failure reason. Surface via `operator.py` notifications.
- Tests: per-basket independence; blocked top-5 name leaves a hole.

### P5 — Correlation + clusters
- New `correlation.py`: log returns on completed 15-min bars, pairwise rolling Pearson (60 bars, ≥40 valid obs), recompute per bar close, consume only at scheduled checks. Bucket into spec bands (<0.50 / 0.50–0.70 / >0.70 / >0.85) — treat ρ as noisy.
- Clusters: ρ ≥ 0.70 OR shared sector/theme with similar behavior; integrate with `risk.factor_groups` so cluster caps reuse the existing factor-cap enforcement path in `validation.py`.
- ETF look-through: config holdings maps; direct + look-through counted together; multi-basket ticker counted once.
- Correlation never enters the leaderboard score — caps and sizing only.
- Tests: min-obs gate, look-through no double-count, sector fallback when ρ dips.

### P6 — Sizing + risk layer
- New `sizing.py`: `base = risk_per_name / stop_distance` → `× rank_multiplier` → `min(single-name, sector, cluster, look-through, basket, cash-floor headrooms)` → **target weight handed to existing `validation.size_order`/`validate`**, so competition caps, cost reserve, daily-loss stop and kill switch remain the outer wall.
- Percentile 40–70th: hold/reduce only. <40th: exit review via existing risk tiers. Blocked capacity stays cash; <5 names per basket is fine.
- Expected-edge check vs spread + slippage before proposing a trade.
- Pure functions, heaviest unit-test coverage in the plan.

### P7 — Execution integration
- Entry pipeline in `triggers.py`/`orchestrator.py`: rank at bar t close → top-5 on 2 consecutive completed bars → propose at bar t+1; timestamp-safety assertion (never act on forming bar).
- Extend `scheduled_reviews_due` to run basket leaderboard checks (currently held-tickers-only); ranking itself updates every bar close.
- Internal event budget on top of the competition ledger: ~100/day target, 50–75 reserved for rank changes; ignore small tier changes unless persistent.
- Exits unchanged: immediate risk exits bypass rank confirmation and caps (existing behavior — preserve it).
- Reconciliation already satisfies the spec's unknown-result rule (`order_intent` + `recover()`); verify gate-findings fallback: if client-order-ID dedup fails at S1 gate, intent-ledger reconciliation is mandatory.

### P8 — Runtime wiring + replay/calibration
- asyncio entrypoint wiring `portfolio.refresh`, `FeedRunner`, bar-close scheduler, ranking, scheduled checks, `execution` poll loop — the repo has no main loop yet; this is the integration story.
- Extend `harness.py` + `measurement.VirtualBook` into a bar-replay harness feeding recorded bars/news through the same scoring/risk code with a spread+slippage fill model.
- Calibrate the spec's unvalidated knobs: 60-bar window, 0.70 threshold, basket weights, rank multipliers, ROC-vs-VWAP redundancy. No parameter change ships without a logged replay comparison.
- Supervised paper run; daily audit-log review; stress check that spiking correlations bind cluster caps and excess goes to cash.

## 5. Invariants (code + tests)

1. Completed bars only; no forming-bar decisions.
2. Eligibility before scoring; failed gate = no score, not a low score.
3. Only ranks 1–5 tradeable; rank 6 never promoted; blocked capacity → cash.
4. Correlation affects sizing/caps only, never the leaderboard score.
5. Rank multiplier never overrides a cap; bot caps fire before competition caps; **no cap ever blocks an exit** (repo principle).
6. Cash ≥ 15%; leveraged basket 0%.
7. Orders only to the pinned paper account (currently 5827152; contest 5829978); transport fails closed.
8. Competition wall untouched: 200 accepted orders/day, 100 positions, 40% ceiling, universe gates, cost reserve, no reset.
9. No order retry without intent-ledger reconciliation (existing `recover()`).
10. Frozen interfaces stay frozen: record envelope, state names, time semantics, provenance keys — leaderboard additions are additive.
11. Every decision logged with inputs (existing decision log).

## 6. Open items

- **Basket seed lists**: screen eligible universe, classify by ATR%/vol, review manually into `baskets.yaml`.
- **S1 live gates still pending** (README): moomoo connector OAuth + `probe_gates.py` must pass before any live-paper run; fee placeholder (`fee_per_order: 0.0`) awaits gate 4.
- **Sentiment confidence calibration**: `interpret.py` abstains on ties but confidence isn't calibrated — needed before news can increase risk.
- **ETF look-through data**: static holdings snapshots, refreshed weekly to start.
- **Stop/risk-per-name**: ATR×2 stop, 0.25–0.5% equity risk per name — replay-test.
- **Frozen store schemas**: confirm additive state names for bars/leaderboard records are acceptable under the migration policy.

## 7. Order of work

P1 → P2 → P3 → P4 deliver a read-only leaderboard on the existing store. P5 → P6 add the risk layer, still read-only. P7 turns on paper proposals through the existing validation/execution wall. P8's recorder starts in P1; runtime wiring can land in parallel with P4–P6 since modules are Protocol-wired.