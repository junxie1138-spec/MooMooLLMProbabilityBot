# Implementation PRD v2 — Probability-Assignment Order Engine

> **Historical design record (superseded).** The QCA long-bracket entry path
> described here was replaced by the deterministic directional strategy. The
> probability forecaster is unregistered, and no entry can be authorized without
> a stored `entry_decision` from the directional scan. See the
> [README](../README.md) and [runbook](runbook.md) for current operation.

**Status:** v2 design baseline; implementation and operational acceptance are tracked separately

**Version:** 2.0  
**Date:** 2026-11-19  
**Supersedes:** `docs/PRD_Probability_Order_Placement.md` v1.0 for the probability-entry migration  
**Source pattern:** [`zadescoxp/calibrain-harness`](https://github.com/zadescoxp/calibrain-harness)  
**Primary platform:** US equities in the MooMoo paper account

> **How to read this PRD:** the requirements below remain the intended contract,
> not a claim that every item is implemented or broker-verified. The probability
> pipeline is wired into the current code; the checked-in config still selects
> the legacy engine. See the [implemented pipeline and flowchart](../README.md),
> [implementation limits](../README.md#current-limitations-versus-the-prd),
> [story-to-code status](implementation-plan-v2.md#implementation-reading-guide),
> and [operator runbook](runbook.md). In particular, policy can use a prior model
> weight before a ready fit, direction is not separately calibrated in the runtime,
> and managed polling is not an independent crash-protected exit service. The
> checked-in capability and horizon findings do not establish live acceptance.

## 1. Executive decision

Keep the existing leaderboard. It remains the deterministic **candidate screen** that ranks tickers and limits data and LLM spend.

Replace only the downstream decision and order path:

```text
leaderboard candidate screen
  -> equity-specific probability forecast
  -> session-safe base rates and calibration
  -> deterministic EV and gates
  -> risk-based sizing
  -> existing validation and competition controls
  -> managed bracket execution
  -> deterministic risk/operator exits
  -> forecast labels and evaluation
```

The LLM assigns probabilities to observable outcomes. Application code owns:

- candidate selection limits;
- bracket geometry;
- base rates and calibration;
- expected value and trade/no-trade decisions;
- side, quantity, prices, and order types;
- risk caps and execution;
- labels, scoring, and drift controls.

The LLM must never choose `target_weight`, share quantity, order type, entry price, stop price, or target price.

### 1.1 v2 changes from v1

| v1 assumption | v2 decision |
|---|---|
| Leaderboard entry path is replaced wholesale | Leaderboard scoring/ranking remains the candidate screen; only rank-based entry and sizing are replaced |
| Old entry path removal implied but not specified | Probability mode has one entry path; legacy rank/agent buys are rejected |
| Native TP/SL preferred, managed fallback | Managed brackets are the first-release default; native protection is a later capability-gated upgrade |
| `(decision_id, attempt)` can identify bracket orders | Order identity is leg-aware: `trade_id + leg + attempt` |
| 15-minute bars can be indexed continuously | Labels and base rates require same-session, contiguous, gap-free bars |
| 370 bars is plentiful history | 370 bars is approximately 14 sessions; both independent windows and trading days are required |
| Calibration can pool all bracket geometries | Initial strategy uses fixed geometry; later fits are scoped by geometry buckets |
| Five questions are active | First release uses `long_bracket` and `direction`; other questions are deferred or diagnostic |
| `big_move` is useful for long-only entries | Disabled by default because a large downward move also satisfies it |
| `setup_quality` can be a quality gate | Report-only until it has a validated label relationship |
| Base-rate EV can pass without an explicit product decision | Config explicitly chooses base-rate trading or requires model contribution |
| Sizing example is risk-consistent | Actual capped notional and actual stop risk are recorded after all caps |
| Risk/operator exits can coexist with bracket legs | They cancel affected legs before submitting their deterministic exit |

## 2. Scope and invariants

### 2.1 In scope

- Preserve and reuse the leaderboard candidate screen.
- Add an equity-specific probability forecaster.
- Build session-safe long-bracket base rates.
- Blend forecasts with base rates using Brier-fitted weights.
- Decide entries with deterministic after-cost EV.
- Size from stop risk, not rank multiplier.
- Execute managed long brackets with entry, stop, target, and time/session exit.
- Keep risk-engine and operator exits deterministic and higher priority.
- Label every forecast, whether traded or not.
- Add forecast skill, calibration, and drift to measurement.
- Maintain compatibility with existing evidence, order, decision, and risk records.

### 2.2 Out of scope

- Short selling, borrow, options, leverage, and crypto-specific features.
- Funding, open interest, liquidations, perpetual-market crowding, or mark-price logic.
- Native conditional orders in the first implementation unless capability gates pass and a separate implementation is approved.
- GARCH/volatility bracket mode in the first implementation.
- Symmetrized mirror prompts in the first implementation.
- A learned playbook or multi-strategy framework.
- Historical backtesting as a product feature.
- Exploration mode. Forecasts are labelled without trading, so trading is not required to collect labels.

### 2.3 Safety invariants

1. Risk-reducing exits never depend on the probability forecaster.
2. Operator `flatten` and `kill` preempt all entries and bracket legs.
3. Risk exits cancel affected bracket legs before submitting their own exit.
4. An unknown order blocks new entries for its ticker until reconciled.
5. A stale or missing quote blocks an entry but never cancels an already-required exit.
6. The broker remains authoritative for positions and fills.
7. Every broker order has a write-ahead intent record.
8. Probability mode has no second discretionary entry path.
9. An uncalibrated or unlabelled forecast is recorded but cannot create an entry.
10. A candidate-screen failure is visible through a coverage warning; it never silently becomes an all-universe scan.

## 3. Existing architecture and migration boundary

### 3.1 Components retained

| Component | Role after migration |
|---|---|
| `src/moomoo_bot/ranking.py` | Computes leaderboard scores, percentiles, ranks, persistence, eligibility, and candidate rows |
| `src/moomoo_bot/features.py` | Provides deterministic equity features; extended with session-safe probability inputs |
| `src/moomoo_bot/bars.py` | Stores and retrieves completed bars; extended with session and adjustment-epoch semantics |
| `src/moomoo_bot/portfolio.py` | Single owner of broker portfolio state |
| `src/moomoo_bot/validation.py` | Schema, citations, stale-state, caps, competition, and probability-entry validation |
| `src/moomoo_bot/execution.py` | Intent ledger, decision/order state transitions, broker submission, recovery; extended for bracket legs |
| `src/moomoo_bot/risk.py` | Risk observations, decay, trend confirmation, deterministic reductions/closes |
| `src/moomoo_bot/operator.py` | Pause, resume, flatten, kill; extended to cancel bracket legs |
| Evidence store | Append-only audit history and retrieval |
| Measurement/control arm | P&L, attribution, exposure, control comparison, weekly digest |

### 3.2 Components replaced for entries

These remain available for advisory or compatibility work but cannot create discretionary buys in probability mode:

- `orchestrator.py:EntryPipeline.on_bar_close` as a rank-driven order trigger;
- `orchestrator.py:_anchor_entry`;
- rank multipliers in `sizing.py`;
- `research_decision` agent output as an entry authorization;
- any event-driven agent cycle that returns a buy without a valid probability forecast.

### 3.3 Single entry path

When `strategy.engine: probability`:

1. `Runtime.bar_close` refreshes the leaderboard.
2. A new `ProbabilityRunner` receives the selected candidate rows.
3. `ProbabilityRunner` creates forecasts and deterministic proposals.
4. Only proposals carrying a valid `probability_forecast_id` and passing the probability-entry gate may enter `ExecutionEngine`.
5. `Orchestrator` may run research or advisory cycles, but `research_decision` cannot create a buy.

When `strategy.engine: leaderboard` during migration, the old path may run only in an explicitly separate test configuration. It must never run simultaneously with probability mode.

## 4. Leaderboard candidate screen

### 4.1 Purpose

The leaderboard is a resource-allocation layer, not the final trade decision. It prevents the probability system from asking an LLM about every eligible ticker.

The leaderboard continues to:

- score conformity, news, and momentum;
- smooth recent completed-bar scores;
- rank within basket and regime;
- apply eligibility, freshness, spread, ADDV, and instrument gates;
- track persistence and blocked names;
- provide candidate metadata to the probability runner.

Rank does **not** determine:

- whether the ticker trades;
- trade direction;
- target weight;
- stop or target distance;
- share quantity;
- order type.

### 4.2 Candidate selection contract

Default candidate set:

- top `N` eligible names per enabled basket, using existing leaderboard rank and percentile;
- optionally require existing persistence (`require_persistence`);
- include held names for monitoring and forecast labelling, subject to the legacy-position policy;
- exclude names with stale bars, stale portfolio state, unknown orders, suspended instruments, or failed competition eligibility.

The leaderboard has three enabled baskets in the current config, so `top_n: 5` can produce up to 15 candidates. The probability runner must apply a deterministic total cap:

1. sort by configured basket priority;
2. within a basket, sort by rank ascending, percentile descending, ticker ascending;
3. include held names first when they require monitoring;
4. take at most `max_forecasts_per_bar` across all baskets.

The selection rule and candidate rows are stored with every forecast.

### 4.3 Screen failure

If no leaderboard rows are scored:

- write a coverage warning with the reason;
- evaluate held names only for monitoring and labels;
- create no new entries.

Evaluating all eligible tickers requires an explicit operator/config override:

```yaml
probability:
  candidates:
    source: all
```

This override is visible in the effective config and forecast records. It is not a silent fallback.

### 4.4 Screen-conditioned calibration

Forecast skill depends on the names admitted by the screen. Each calibration scope records a `screen_hash` derived from:

- basket definitions and order;
- leaderboard score weights and thresholds;
- eligibility settings;
- candidate `top_n` and persistence settings;
- the `source` mode.

A screen change starts a new calibration scope. Forecasts from different screen hashes are not pooled.

## 5. Equity data and session semantics

### 5.1 Authoritative data frequency

The first implementation uses the repository's available completed 15-minute bars. It must not claim 1-minute labels until a 1-minute source is implemented, rate-limited, and verified against the paper account.

The current 370-bar history is approximately 14 regular sessions at 26 fifteen-minute bars per day. It is sufficient for a cold-start prototype but not for strong statistical claims.

### 5.2 Sessions

All session logic uses the existing `America/New_York` calendar utilities:

- regular session: 09:30–16:00 ET;
- half-day close: 13:00 ET;
- holidays and DST handled by `MarketCalendar`;
- extended hours excluded by default;
- opening and closing auction windows treated as separate risk regimes;
- no new bracket entry in the final `horizon + session_exit_buffer` minutes;
- overnight positions disabled by default.

### 5.3 Bar validity

A bar is valid for probability features only when:

- it is completed;
- its timestamps are UTC-aware and map to the expected ET session date;
- it belongs to a regular session;
- it is not superseded by a newer adjustment epoch;
- its OHLC values are finite and positive;
- the next bar is contiguous in the same session;
- no known halt or missing-bar interval occurs inside the label window.

### 5.4 Corporate actions and adjustment epochs

Forward-adjusted bars are not enough if previously stored bars remain at an older adjustment scale. Add an `adjustment_epoch` to bar identity or store raw bars with the adjustment factor.

When a split or material adjustment is detected:

- start a new adjustment epoch;
- do not form base-rate or feature windows across epochs;
- mark affected forecasts and labels as degraded/unlabelable where necessary;
- backfill the new epoch before resuming normal probability forecasts.

## 6. Bracket geometry

### 6.1 First-release geometry

Use one fixed ATR geometry for the first production implementation. Do not mix geometries in calibration.

```text
sl_bp = clamp(sl_atr * multi_session_ATR_pct * 100, min_sl_bp, max_sl_bp)
tp_bp = sl_bp * reward_risk
horizon_bars = configured fixed horizon
```

The ATR used for stop geometry must be computed from multi-session regular-session bars, not only the current day's partial bars.

Initial candidates for evaluation are 2 bars (30 minutes) and 4 bars (1 hour). S19 must compare their cost clearance and label availability before freezing one. The first live default is 4 bars only if the cost floor and session-boundary rules permit it.

### 6.2 Cost floor

A bracket is invalid when expected friction is too large relative to the planned stop. The system must reject or enlarge the stop when:

```text
max(all_in_target_cost, all_in_stop_cost, all_in_time_cost) / sl_bp > max_cost_r
```

`min_sl_bp` is not allowed to be lower than the configured cost floor. The default v1 value of 40 bp is removed because it can be smaller than spread plus entry and stop friction for the configured universe.

### 6.3 Fixed geometry identity

Every forecast stores:

- `bracket_mode`;
- `sl_bp` and `tp_bp`;
- `horizon_bars` and `horizon_minutes`;
- `reward_risk`;
- `geometry_hash`;
- cost snapshot;
- session/adjustment epoch.

If geometry later becomes dynamic, calibration scope must include stop-distance and reward/risk buckets.

## 7. Minimal probability forecast

### 7.1 First-release questions

The first release asks only questions that are directly useful and labelable:

| Question | Type | Use |
|---|---|---|
| `long_bracket` | 3-way choice | Drives expected value and is labelled from target/stop/neither |
| `direction` | binary probability | Sanity gate and calibration diagnostic: price higher at horizon |

Optional later questions:

- `return_distribution`: only if a downstream policy actually uses it;
- `big_move`: disabled by default; if reintroduced, redefine it as upward movement relevant to a long entry rather than either-direction movement;
- `setup_quality`: report-only until a validated outcome relationship exists;
- `short_bracket`: out of scope;
- `mean_reversion`: out of scope.

### 7.2 Question contract

The forecaster receives:

- candidate ticker and leaderboard row;
- quote and completed-bar features;
- current portfolio facts and risk state;
- recent evidence IDs and interpretations;
- fixed bracket geometry;
- ticker-specific base rates;
- screen hash and config snapshot;
- explicit US-equity session and gap semantics.

It returns only:

```json
{
  "long_bracket": {
    "type": "choice",
    "probabilities": {
      "target_first": 0.41,
      "stop_first": 0.34,
      "neither": 0.25
    },
    "choice": "target_first"
  },
  "direction": {"type": "noul", "noul": 0.57},
  "rationale": "One short evidence-backed paragraph.",
  "cited_evidence_ids": ["evt_..."]
}
```

The role cannot return `action`, `target_weight`, quantity, prices, or order type.

### 7.3 Forecaster role

Add `qoder-agents/probability-forecaster/SKILL.md` and a probability forecast schema. Reuse the existing QCA client, token ledger, timeout, retry, and one-repair behavior.

The existing `research_decision` role remains available for advisory/review cycles but cannot authorize an entry in probability mode. The existing `technical_view` role remains descriptive and cannot forecast or trade.

Symmetrization and multiple-model ensembling are deferred until the single-model equity path has enough data to identify a persistent problem.

## 8. Session-safe base rates and labels

### 8.1 Base-rate construction

For each ticker and fixed geometry, use only historical windows that satisfy all conditions:

- entry bar is completed and precedes the forecast time;
- all horizon bars belong to the same ET trading session;
- bars are contiguous with no missing interval or known halt;
- all bars share the same adjustment epoch;
- the horizon ends before the regular-session close;
- the window is not an opening/closing auction window when the strategy excludes that regime.

Use non-overlapping windows for the base-rate sample: after a window is selected, the next eligible start is after its horizon ends.

For each valid window:

1. entry is the prior completed close;
2. target and stop are derived from the fixed geometry;
3. a same-bar touch of both levels is `stop_first` and `ambiguous: true`;
4. if the next bar opens through a level, the outcome is recorded at the open and `gap_through: true`;
5. record the horizon close return and whether the price was higher at the horizon.

Apply Laplace smoothing:

```text
p_k = (count_k + 1) / (n_windows + number_of_outcomes)
```

A base-rate record includes:

- raw counts and smoothed probabilities;
- valid windows;
- independent windows;
- distinct trading days;
- excluded windows and reasons;
- geometry hash;
- screen-independent source history hash;
- adjustment epoch.

### 8.2 Base-rate gate

The initial gate requires both:

- `min_independent_windows`;
- `min_effective_days`.

If either is missing, the forecast is stored and labelled when possible but cannot create a new entry.

The exact defaults are configured only after S19 measures the available history. The system must not call 60 overlapping windows equivalent to 60 independent observations.

### 8.3 Forecast labelling

Label every valid forecast, traded or not, using the available 15-minute OHLC path.

Record:

- `target_first`, `stop_first`, or `neither`;
- `ambiguous` for same-bar target/stop touches;
- `gap_through` and effective fill price when applicable;
- horizon return and direction label;
- MFE and MAE;
- realized R under the forecast's cost snapshot;
- `unlabelable` and a reason when the path crosses a session boundary, contains a halt/missing bar, or lacks sufficient data.

Because 15-minute OHLC does not reveal intrabar order, same-bar target/stop ambiguity is conservatively treated as stop-first and reported separately. A later verified 1-minute source may improve this, but it cannot silently change historical label semantics.

## 9. Calibration and statistical evaluation

### 9.1 Blend

For each fitted scope:

```text
p_used = w_model * p_model + (1 - w_model) * p_base
```

The model weight may be zero. Raw, base-only, and calibrated probabilities are all retained.

### 9.2 Fit scope

The initial fixed-geometry fit scope is:

```text
question
forecaster_version
horizon
geometry_hash
screen_hash
```

If geometry becomes variable, add `bracket_mode`, stop-distance bucket, and reward/risk bucket.

Weights are pooled across tickers only within the same scope, while results are separately reported per ticker, basket, regime, and session bucket.

### 9.3 Independence and fit gates

Calibration rows are selected by:

- non-overlapping windows per ticker;
- no label leakage from a horizon that has not ended;
- no cross-adjustment-epoch windows;
- a minimum number of independent windows;
- a minimum number of distinct trading days.

Because five tickers can share the same market move, cross-sectional rows are not treated as independent evidence for confidence intervals.

### 9.4 Confidence intervals and drift

Use day-clustered bootstrap or block bootstrap, not i.i.d. row bootstrap. Report:

- Brier score and Brier skill against base rates;
- reliability by question;
- walk-forward skill;
- skill by ticker, basket, regime, and session bucket;
- effective trading days;
- calibration weight history;
- Page-Hinkley or equivalent drift on geometry-stratified residuals.

A screen change, geometry change, or forecaster version change starts a new fit scope.

### 9.5 Model-contribution policy decision

The configuration must explicitly choose one product objective:

**Base-rate strategy mode:** base-rate EV may pass; the model is an optional calibrated tilt.

**LLM-skill mode:** require a minimum model contribution:

```text
calibrated_ev - base_rate_ev >= min_model_contribution_r
```

The first implementation defaults to **LLM-skill mode** so the project tests its stated edge thesis. If the operator chooses base-rate mode, the report must say that the strategy can trade with model weight zero.

## 10. Deterministic policy and sizing

### 10.1 Expected value

All costs are all-in outcome costs, including entry cost:

```text
EV_long = P(target_first) * (RR - c_target / SL)
        - P(stop_first)   * (1 + c_stop / SL)
        - P(neither)      * (c_time / SL)
```

Where `c_target`, `c_stop`, and `c_time` each include entry and the corresponding exit cost. The policy stores the cost source: configured default or measured broker data.

### 10.2 Hard gates

Never bypass:

- long-only policy;
- valid leaderboard candidate and instrument eligibility;
- no open probability bracket on the ticker;
- no legacy position unless adopted by the cutover policy;
- fresh quote and fresh portfolio snapshot;
- no unknown order or unresolved bracket leg;
- no operator pause/kill entry block;
- no competition or daily entry cap breach;
- valid base rates and fixed geometry;
- no drift pause;
- stop distance above the cost floor;
- no entry in the prohibited session-boundary window.

### 10.3 Quality gates

Initial first-release gates:

- calibrated EV ≥ `min_edge_r`;
- model contribution ≥ `min_model_contribution_r` in LLM-skill mode;
- calibrated direction probability ≥ `0.5 + direction_margin`;
- no contradictory direction/long-bracket result;
- optional validated-skill gate only after the minimum effective-day requirement is met.

No `big_move` or `setup_quality` gate is active in the first release.

A rejected forecast still produces an auditable `no-action` forecast record with all gate reasons.

### 10.4 Risk-based sizing

The sizing formula is:

```text
risk_pct = base_risk_pct
         * confidence_multiplier
         * volatility_multiplier
         * drawdown_multiplier
         * correlation_multiplier

risk_usd_target = equity * risk_pct
raw_notional = risk_usd_target / (sl_bp / 10000)
actual_notional = min(
    raw_notional,
    available_cash_after_reserve,
    single_name_headroom,
    factor_headroom,
    basket_headroom,
    competition_headroom,
    configured_notional_cap_if_any
)
actual_risk_usd = actual_notional * (sl_bp / 10000)
quantity = floor(actual_notional / entry_price / lot_size) * lot_size
target_weight = actual_notional / equity
```

`actual_risk_usd`, not target risk, is recorded and used by the open-risk cap.

The first release does not use leverage. `max_leverage` is removed from the probability sizing contract. If a notional cap binds, the sizing record says so and reports actual risk.

Use the existing `headrooms()` logic for portfolio, sector, cluster, ETF look-through, and cash-floor caps. Rank does not appear in the size formula.

### 10.5 Entry limits

Add explicit deterministic caps:

- `max_forecasts_per_bar`;
- `max_entries_per_bar`;
- `max_entries_per_session`;
- `max_open_brackets`;
- `max_order_legs_per_session`;
- token and broker request budgets.

These caps must account for the actual order-count semantics discovered in S18. Bracket legs and cancel/replace operations cannot be treated as free.

## 11. Proposal and validation contract

The probability runner creates a deterministic proposal containing:

- `action: buy` or `no-action`;
- ticker;
- deterministic `target_weight`;
- forecast ID;
- calibrated, raw, and base EV;
- geometry and cost snapshot;
- sizing breakdown;
- evidence IDs and screen metadata;
- reference quote stamped by the application.

The agent does not create this proposal.

`ProposalValidator` must additionally require for any probability-mode buy:

- forecast exists;
- forecast is valid and not superseded;
- forecast ticker matches proposal ticker;
- forecast is within TTL;
- forecast action is `buy`;
- gate trace passed;
- base-rate and calibration scope hashes match the proposal;
- target weight was produced by the deterministic sizing function;
- current state remains valid at submission.

A generic agent proposal without a valid probability forecast is rejected in probability mode.

## 12. Bracket execution

### 12.1 First-release mode: managed protection

The current MooMoo abstractions expose market and marketable-limit orders but do not expose verified stop, conditional, attached TP/SL, or reduce-only primitives. Therefore the first implementation is **managed mode**, subject to a capability probe and explicit operator warning.

Native protection is not selected by `auto` unless S18 verifies the complete contract. No implementation may imply crash protection that the broker has not demonstrated.

### 12.2 Bracket lifecycle

After an entry fill:

1. Record the filled entry quantity and actual fill price.
2. Create a `trade` aggregate with the fixed geometry and forecast ID.
3. Derive stop and target from the actual fill:

```text
stop = fill * (1 - sl_bp / 10000)
target = fill * (1 + tp_bp / 10000)
```

4. Start the managed exit watcher.
5. At the stop, submit a capped marketable-limit sell or market sell according to the verified broker contract.
6. At the target, submit a sell at/through the target according to the verified contract.
7. At the time stop, submit a deterministic exit for remaining quantity.
8. Reconcile the broker position after every exit event.

The system must never submit a sell that can increase a long position or unintentionally flip short. If reduce-only is unavailable, the managed exit implementation must query the current position and cap every sell to the remaining long quantity. This limitation is recorded as a capability risk.

### 12.3 Leg-aware order identity

Every order and intent has:

- `trade_id`;
- `leg`: `entry`, `stop`, `target`, or `time_exit`;
- `attempt`;
- `client_order_id = derive(trade_id, leg, attempt)`;
- `decision_id` where applicable;
- quantity and remaining quantity;
- reference and limit/trigger price;
- trigger basis;
- protection mode.

The existing `(decision_id, attempt)` identity is not sufficient for bracket legs and must not be reused for all legs.

Add a bracket-level trade state machine:

```text
opening -> open -> closing -> closed
opening -> cancelled | error | unknown
open -> closing | error | unknown
closing -> closed | error | unknown
```

Each leg continues to use the existing order state machine. The aggregate trade state cannot become `closed` until the broker position is reconciled at zero.

### 12.4 Write-ahead and recovery

Before every leg submission:

1. append and flush the leg-specific `OrderIntent`;
2. append the order aggregate with `trade_id` and `leg`;
3. transition the decision/trade/order state;
4. call the broker;
5. reconcile status and position.

On restart:

- recover all open trades;
- list broker open orders and positions;
- match every leg by client ID, broker order ID, or the documented fallback tuple;
- identify missing protection;
- block new entries until every open trade has a known exit posture;
- alert and route unresolved protection to deterministic flatten/recovery logic.

### 12.5 Time and session exits

- Do not open a bracket if its horizon crosses the regular-session close and overnight positions are disabled.
- Exit before the configured close buffer on regular and half-days.
- A halt, missing quote, or gateway disconnect does not cancel the requirement to exit; it changes the action to queued/reconciled exit according to the existing execution policy.
- Managed mode has an explicit crash/unprotected-position warning until native protection is verified.

### 12.6 Risk/operator precedence

Before a risk reduction, risk close, flatten, or kill exit:

1. identify all legs for the trade;
2. cancel target/stop/time-exit legs where possible;
3. record cancellation outcomes;
4. submit the deterministic risk/operator sell through the risk-priority gate;
5. reconcile the remaining position.

If cancellation fails, the deterministic exit still proceeds only after quantity is capped against the current broker position and the condition is alerted.

## 13. Persistence changes

All changes are additive; existing state names and provenance-key construction remain unchanged.

### 13.1 New record types

Add:

- `forecast`;
- `forecast_label`;
- `base_rate_snapshot`;
- `calibration_fit`;
- `trade`;
- `trade_transition`.

### 13.2 Forecast fields

A forecast stores:

- ticker and as-of time;
- leaderboard row, rank, percentile, basket, and screen hash;
- state/features ID;
- question-set and forecaster versions;
- geometry hash and cost snapshot;
- base-rate snapshot ID and values;
- raw answers, parsed answers, validation issues;
- calibration scope and weights;
- raw/base/calibrated EV;
- gate trace and action;
- sizing output when action is buy;
- decision ID if handed to execution;
- evidence IDs.

### 13.3 Label fields

A label stores:

- forecast ID;
- outcome and direction label;
- return, MFE, MAE, realized R;
- ambiguous/tie flag;
- gap-through flag and effective fill price;
- session and adjustment epoch;
- unlabelable flag and reason.

### 13.4 Trade and order fields

A trade stores:

- trade ID, decision ID, forecast ID;
- ticker, side, entry quantity, filled quantity;
- entry price and actual risk;
- planned stop/target and actual stop/target;
- horizon/deadline/session boundary;
- protection mode and trigger basis;
- leg IDs and client IDs;
- exit reason, exit price, fees, slippage, realized P&L/R;
- current bracket state.

Order and intent payloads gain `trade_id`, `leg`, `reduce_only` when supported, `trigger_price`, `trigger_basis`, and bracket linkage.

## 14. Configuration v2

The following block replaces the v1 probability block. Existing `leaderboard`, `risk`, `competition`, `execution`, `state`, `budgets`, and `measurement` settings remain unless explicitly changed below.

```yaml
strategy:
  engine: probability              # probability | leaderboard (migration only)

probability:
  enabled: true
  bar_minutes: 15
  history_bars: 370                # current broker limit until paging is verified
  bar_max_age_seconds: 1200
  include_extended_hours: false
  session_exit_buffer_minutes: 5

  candidates:
    source: leaderboard            # leaderboard | all
    top_n: 5                       # per basket
    include_held: true
    require_persistence: false
    max_forecasts_per_bar: 5       # total across baskets
    basket_priority: [broad_etf, low_vol, high_vol]

  bracket:
    mode: atr                      # atr only in v2 first release
    horizon_bars: 4                # evaluate 2 and 4 in S19 before freeze
    sl_atr: 1.5
    reward_risk: 1.5
    min_sl_bp: 100                  # provisional; must clear measured cost floor
    max_sl_bp: 300
    max_cost_r: 0.20
    geometry_version: equity-atr-v1

  questions:
    version: equity-v2.0
    long_bracket: true
    direction: true
    return_distribution: false
    big_move: false
    setup_quality: false
    short_bracket: false
    mean_reversion: false
    symmetrize: false

  forecaster:
    agent: probability_forecaster
    timeout_seconds: 180
    retries: 2
    repairs: 1
    max_concurrent: 2
    max_requests_per_hour: 40
    prompt_version: v1
    model: default

  calibration:
    min_independent_windows: 60
    min_effective_days: 20
    prior_w: 0.5
    refit_seconds: 900
    min_new_labels: 20
    drift_action: base             # base | pause | alert
    objective: llm_skill            # llm_skill | base_rate
    min_model_contribution_r: 0.02
    bootstrap: day_clustered
    bootstrap_samples: 400
    rolling_days: 60

  policy:
    min_edge_r: 0.15
    direction_margin: 0.03
    require_base_rates: true
    require_validated_skill: false  # enable only after effective-day gate

  sizing:
    risk_per_trade_pct: 0.35
    confidence_clip: [0.5, 1.5]
    high_volatility_multiplier: 0.5
    drawdown_multiplier: 0.5
    drawdown_throttle_pct: 0.01
    correlation_method: positive_same_side_rho
    max_open_brackets: 3
    max_entries_per_bar: 1
    max_entries_per_session: 10
    max_order_legs_per_session: 40
    max_notional_usd: null           # no arbitrary cap until risk-consistent cap is defined

  costs:
    entry_bp: 5.5
    target_exit_bp: 2.0
    stop_exit_bp: 10.0
    time_exit_bp: 4.0
    measured_min_trades: 8
    refresh_seconds: 300

  labels:
    same_session_only: true
    contiguous_only: true
    exclude_halts: true
    exclude_missing_bars: true
    tie_policy: stop_first
    gap_fill_policy: bar_open
    adjustment_epoch_required: true

  execution:
    protection_mode: managed       # managed first; native only after capability gate
    entry_mode: marketable_limit
    max_entry_slip_bp: 10
    managed_exit_interval_seconds: 1
    stop_exit_slip_bp: 10
    exit_chase_step_bp: 10
    exit_chase_max_bp: 150
    time_stop: true
    allow_overnight_positions: false
    native_capability_required: true
```

### 14.1 Removed or changed settings

Remove from the probability path:

- `leaderboard.sizing.rank_multipliers`;
- `orchestrator._anchor_entry`;
- agent-provided entry `target_weight`;
- exploration mode;
- `max_leverage` from probability sizing;
- `tp_atr` when `reward_risk` is the sole target geometry input;
- `protection_mode: auto` unless it is implemented as a verified capability gate.

Keep:

- leaderboard scoring/ranking, eligibility, caps, cash floor, and candidate persistence;
- existing risk observations, risk tiers, operator controls, and competition rules;
- existing decision/order states for compatibility;
- state freshness, TTL, partial-fill, unknown-order, and restart-recovery controls;
- measurement/control arm.

## 15. Capability gates before execution freeze

S18 must produce a findings document before S23 can be considered complete.

1. Does the MCP/broker support stop or conditional orders?
2. Does it support attached target/stop orders?
3. Does it support reduce-only or position-effect constraints for sells?
4. Are client order IDs persisted and echoed for every leg?
5. How are conditional/armed/triggered orders represented in status responses?
6. What is the trigger basis: last, bid, ask, or another equity-valid price?
7. Does a stop fill at its trigger or at the opening price after a gap?
8. What happens to DAY orders at close, halt, and reconnect?
9. Are cancel and replace atomic enough to avoid an unprotected interval?
10. What are the actual fee, partial-fill, lot-size, and fractional-share rules?
11. Does the broker expose enough depth and quote rate to run a one-second managed loop?
12. Are historical bars pageable beyond 370?
13. How does the competition count resting target/stop legs and replacements?
14. Can the broker recover all open legs after process restart?

Until these are answered, the system must use managed mode, must warn about crash exposure, and must not claim native protection.

## 16. Failure behaviour

| Failure | Required behaviour |
|---|---|
| Leaderboard empty/stale | Coverage warning; held names only; no new entries |
| Candidate cap exceeded | Deterministic basket-priority selection; remainder logged as deferred |
| Forecaster timeout/error | Bounded retries, then forecast error and no-action |
| Invalid probability output | One repair, then recorded error and no-action; never coerce |
| Missing base rates | Forecast stored; entry blocked |
| Insufficient effective days | Forecast stored; entry blocked |
| Drift `base` | Set model weight to zero; apply objective rule; record status |
| Drift `pause` | Block new entries; exits continue |
| Stale quote/state | Entry blocked; required exits continue or queue |
| Unknown order/leg | Ticker entry blocked; recovery required |
| Managed watcher failure | Alert; block new entries; deterministic risk/operator exits remain available |
| Stop/target submission failure | Mark trade protection failure; alert; reconcile and flatten/re-arm according to policy |
| Partial entry | Bracket quantity equals filled quantity |
| Partial exit | Recompute remaining quantity and update bracket state |
| Risk/operator exit | Cancel affected legs, submit deterministic exit, reconcile |
| Gateway drop during submit | Unknown state; never blindly retry; reconcile first |
| Restart mid-bracket | Recover trade and every leg before unlocking entry gate |
| Session close approaching | Refuse new bracket or schedule deterministic session exit |
| Broker order cap | Block new entries; risk/operator exits unaffected |
| Token budget exhausted | Stop new forecasts; labels and exits continue |
| Split/adjustment epoch change | Invalidate affected windows; pause probability entries until rebuilt |

## 17. Implementation phases

### S18 — Capability gates, mode switch, and contracts

- Add `strategy.engine` and v2 probability config.
- Produce broker capability findings.
- Add forecast, label, base-rate, calibration, trade, and trade-transition schemas.
- Add leg-aware order identity and intent fields.
- Add adjustment epoch to bar identity.
- Define candidate selection, basket priority, and order-budget semantics.
- **Exit criterion:** old and probability modes are mutually exclusive; schemas and findings are reviewed.

### S19 — Equity state, geometry, base rates, and labels

- Build multi-session ATR geometry.
- Implement session-bounded, contiguous, gap-free base-rate windows.
- Implement same-session labeler with gap-through-at-open and tie-to-stop semantics.
- Measure 2-bar versus 4-bar horizon availability and cost clearance.
- Add min independent-window and effective-day reporting.
- **Exit criterion:** fixture tests prove no overnight leakage, no cross-epoch windows, and correct gap/tie labels.

### S20 — Minimal forecaster and strict parser

- Add `probability_forecaster` role and schema.
- Implement `long_bracket` and `direction` only.
- Reuse QCA dispatch, budget, timeout, retry, repair, and evidence validation.
- **Exit criterion:** invalid answers never become trades; agent cannot provide sizing/order fields.

### S21 — Calibration and evaluation

- Implement geometry/screen/version-scoped Brier fit.
- Thin overlapping windows per ticker.
- Use day-clustered bootstrap and effective-day gates.
- Add rolling calibration, walk-forward reporting, reliability, and drift.
- Add model-contribution objective and report raw/base/calibrated EV.
- **Exit criterion:** synthetic no-skill and known-skill fixtures recover expected weight behavior.

### S22 — Policy, sizing, and probability-entry validator

- Implement all-in cost EV.
- Implement hard and quality gates.
- Replace rank multiplier with actual stop-risk sizing and existing headrooms.
- Add probability forecast validation and deterministic proposal construction.
- Add per-bar/session/bracket caps.
- **Exit criterion:** no probability gate can be bypassed by an agent proposal; worked sizing example reconciles actual risk.

### S23 — Managed bracket execution

- Implement trade aggregate and leg-aware state machine.
- Implement managed entry/stop/target/time-exit lifecycle.
- Integrate write-ahead intent per leg, partial fills, unknown states, and recovery.
- Integrate risk/operator cancellation and precedence.
- Add rate-aware quote polling/batching.
- **Exit criterion:** fake-broker tests cover entry, partial fill, target, stop, time exit, unknown leg, restart, flatten, and risk close.

### S24 — Integration, cutover, and paper soak

- Disable `EntryPipeline.on_bar_close` in probability mode.
- Make `Orchestrator` advisory-only for entries.
- Remove `_anchor_entry` from probability execution.
- Apply legacy-position policy.
- Run failure injection and a full paper-session soak.
- Confirm no duplicate or dual-path entries.
- Add forecast quality to the weekly digest.
- **Exit criterion:** one full session completes with traceable candidates, forecasts, labels, brackets, exits, and recovery outcomes.

### S25 — Optional native protection upgrade

Only after S18 confirms support:

- extend broker types and transport for native conditional/attached orders;
- model trigger/armed/triggered states;
- verify reduce-only semantics;
- implement atomic cancel/replace behavior;
- test restart protection and competition order counting;
- compare native and managed execution quality.

Native protection is not a dependency for S18–S24 completion.

## 18. Acceptance test matrix

| Area | Acceptance test |
|---|---|
| Leaderboard screen | Only top-N plus explicitly included held names receive forecasts; lower-ranked names do not consume LLM budget |
| Screen failure | Empty/stale leaderboard logs coverage warning and produces no new entries |
| Single entry path | Probability mode cannot create a buy through `EntryPipeline`, `research_decision`, or an unlinked event cycle |
| Session windows | Base-rate and label fixtures reject overnight, halt, missing-bar, and cross-close windows |
| Adjustment epochs | Forecast windows never cross split/dividend adjustment epochs |
| Gap labels | A bar opening beyond a level uses the open as effective fill and sets `gap_through` |
| Intrabar ambiguity | Same-bar target/stop touch is stop-first and flagged |
| Geometry | Fixed geometry produces stable `geometry_hash`; cost floor rejects invalid stops |
| Parser | Missing, unknown, non-finite, out-of-range, non-summing, and non-argmax answers are rejected |
| Evidence | Unknown or foreign evidence IDs reject the forecast |
| Calibration | Fit scope contains geometry, screen, horizon, and forecaster version |
| Calibration independence | Overlapping windows are thinned per ticker; confidence intervals cluster by day |
| No-skill model | Model weight reaches zero or the configured base-rate objective is reported correctly |
| Model contribution | LLM-skill mode blocks a base-rate-only trade below `min_model_contribution_r` |
| EV | Hand-computed all-in cost examples match implementation |
| Sizing | Actual notional and actual stop risk reflect every cap; no undefined leverage input |
| Candidate caps | Cross-basket ordering is deterministic and max forecasts/entries are enforced |
| Bracket identity | Entry, stop, target, and time-exit legs have distinct client IDs and intents |
| Bracket quantity | Partial entry/exit never creates orders above the reconciled position quantity |
| Managed exit | Stop, target, and time exit submit deterministic long-closing orders |
| Exit precedence | Risk/flatten/kill cancel affected legs and submit exits without double-selling |
| Unknown/recovery | Unknown leg blocks entries until reconciliation; restart verifies every open trade |
| Session close | New trades are refused too near close; half-days use the correct close |
| Order budget | Entry/legs/replacements consume the actual competition budget; exits remain available |
| Forecast labels | Traded and untraded forecasts both receive labels or explicit unlabelable reasons |
| Measurement | Digest reports forecast skill separately from P&L/control attribution |
| Regression | Existing risk, competition, store, calendar, and execution tests continue to pass |

## 19. Open decisions

These must be resolved during implementation, not hidden in defaults:

1. Is the product testing LLM skill or operating a base-rate strategy with an LLM overlay? v2 defaults to LLM-skill mode.
2. Should the first live horizon be 30 minutes or 1 hour after cost-floor measurement? S19 decides.
3. What are the exact MooMoo stop, conditional, reduce-only, and order-count capabilities? S18 decides native eligibility.
4. Is a managed watcher with the broker's rate limits acceptable for paper operation?
5. What is the legacy-position cutover: adopt at current price or leave on legacy risk path until flat? v2 requires an explicit choice before S24.
6. How should split/dividend adjustment epochs be detected and persisted by the feed/bars path?
7. Should base rates remain unconditional or be conditioned on leaderboard screen and regime? v2 keeps base rates per ticker and versions calibration by screen; S21 reports both where possible.
8. When will enough effective days exist to enable `require_validated_skill`?

## Appendix A — formulas

```text
# Laplace-smoothed base rate
p_k = (count_k + 1) / (n_windows + K)

# Calibration blend
p_used = w_model * p_model + (1 - w_model) * p_base

# Brier score
B = sum((p_k - 1[k == realised])^2 for k)

# Long expected value in R, all-in outcome costs
EV = P(target) * (RR - c_target / SL)
   - P(stop) * (1 + c_stop / SL)
   - P(neither) * (c_time / SL)

# Risk-based notional
risk_usd_target = equity * risk_pct
raw_notional = risk_usd_target / (SL_bp / 10000)
actual_risk_usd = actual_notional * (SL_bp / 10000)

# Bracket levels from actual fill
stop = fill * (1 - SL_bp / 10000)
target = fill * (1 + TP_bp / 10000)
```

## Appendix B — corrected sizing example

```text
Ticker: NVDA
Equity: $100,000
Fill: $180.00
Planned stop: 135 bp
Base risk: 0.35%
Confidence multiplier: 1.5
Other multipliers: 1.0
Target risk: $525
Raw notional: $525 / 0.0135 = $38,889
Configured cash/cap headroom: $5,000
Actual notional: $5,000
Actual stop risk: $5,000 * 0.0135 = $67.50
Whole-share quantity: floor(5,000 / 180) = 27 shares
Stop: $177.57
Target at RR 1.5: $183.64
```

The system records both target risk ($525) and actual risk ($67.50), but the open-risk cap and measurement use actual risk. The cap binding is explicit in the sizing record.

## Appendix C — implementation references

- Original architecture: `docs/Project_PRD_MooMoo.md`
- Original implementation plan: `docs/implementation-plan.md`
- Prior proposal: `docs/PRD_Probability_Order_Placement.md`
- Candidate screen: `src/moomoo_bot/ranking.py`
- Existing sizing/caps: `src/moomoo_bot/sizing.py`
- Existing orchestration: `src/moomoo_bot/orchestrator.py`
- Existing validation: `src/moomoo_bot/validation.py`
- Existing execution and recovery: `src/moomoo_bot/execution.py`
- Risk actions: `src/moomoo_bot/risk.py`
- Runtime wiring: `src/moomoo_bot/runtime.py`
- Broker abstraction: `src/moomoo_bot/broker/types.py`, `session.py`, `moomoo_mcp.py`
- Calibrain reference: `/tmp/calibrain-harness/ctb/calibration.py`, `policy.py`, `features.py`, `evaluation/labeler.py`
