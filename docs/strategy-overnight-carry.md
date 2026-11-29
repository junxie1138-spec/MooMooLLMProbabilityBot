# Strategy: Overnight Carry (v8, post-review 7)

Status: **research-valid, deployment-unverified**. Not approved for live capital.
The contest paper API has no auction order type. Whether a pre-open market order
queues into the opening cross is untested. The fallback's average cost is not
resolved.

Date: 2026-11-25. Data through 2026-11-24.
Primary vehicle: QQQ. Replication: SPY.
Evidence: `scripts/research_overnight.py` -> `data/research/overnight-results.json`;
`scripts/probe_auction_execution.py` -> `data/research/execution-probe.json`;
`scripts/research_trend.py` (trend-gating rejection).

## 0. Verdict up front

- The old 15-minute long-bracket premise is dead. No parameterization of it has
  positive net EV; the probability math was refusing a negative-edge setup.
- Six families and ~100 configurations were tested on up to 27 years of data
  (the single-name families cover 2015-2026 only). Exactly one effect
  survived: QQQ's close-to-open return ("overnight carry").
- Gross effect: +5.61bp/night, t=5.17, 56.0% of 6,971 nights positive. This is
  the well-documented overnight premium, not a novel discovery.
- Net at 2bp/round trip: +3.61bp/night, t=3.33; 8.4%/yr on the QQQ sleeve,
  Sharpe 0.63, sleeve drawdown -39.0%, 61.6% of months positive, monthly
  profit factor 1.76.
- **The 8.4% is not an account return.** The bot's working position cap is 25%
  of equity (`risk.max_position_pct`); the competition's hard single-stock
  ceiling is 40% (`competition.max_single_stock_pct`). At 25%, the rebalanced
  account contributes ~2.2%/yr and ~-10.9% drawdown; at 40%, ~3.5%/yr and
  ~-17.1%. Sharpe is scale-invariant; PF and month hit move slightly with
  compounding. A ~2.2%/yr account contribution is not an attractive contest
  strategy.
- The net edge is not statistically strong on its own: design t=1.63,
  validation t=1.96 at 2bp. At 1bp they are 2.35/2.58; at 0bp, 3.07/3.21.
  The case rests on auction-grade execution.
- It does not beat QQQ buy-and-hold in the modern window: 7.1%/0.57 vs
  17.4%/0.84 (validation). It is a low-vol carry, not alpha.
- Execution is unresolved. The paper API supports only limit/market orders.
  Fallback shortfall vs auction: 5-minute bars, 59 sessions (2026-09-01..11-23),
  median -2.07bp (mean -2.28; one session drives it), or -2.67bp median
  against the daily open; 1-minute bars, 18 high-vol sessions, mean -12.9bp
  (t=-1.96), median -8.9bp; trimmed -8.0bp. The typical shortfall is
  ~2-2.7bp by median; the 5-minute mean is 2.3-3.6bp, the high end driven by
  one session. The high-vol mean is 8-13bp. At 8bp or worse the edge is gone.
- Recommendation: do not deploy on the contest account. If pursued, run a
  20-session, 1-share pilot on account 5830191 testing a pre-open market sell
  with session type 1 (intraday only) and type 0 (unset). A live account with
  AUCTION/AUCTION_LIMIT orders is the clean path, but that is real money and
  out of scope.

## 1. What was tested and rejected

- 15-minute long brackets: negative net EV across the tested grid.
- Daily stock-level signals: no stable edge after costs; survivorship bias in
  the available universe.
- ETF rotation: did not beat simple beta on the validation window.
- Index trend gating (SMA150/200): not significant over 27 years; Sharpe
  difference vs buy-and-hold +0.06, CI [-0.27, +0.40] (`research_trend.py`).
- Diversified TSMOM: lower return; validation Sharpe ~0.6 (exploratory; no
  retained script or result file).
- Dip-buying: decade-unstable (exploratory; no retained script or result
  file).

The overnight carry is the only survivor. It also has an external, published
prior (the overnight/close-to-open premium; e.g., Cliff, Cooper & Gulen 2008;
Lou, Polk & Skouras 2019), which is why it is taken seriously despite the
multiple-testing discount below.

## 2. The effect and what is being predicted

For session `t` with official open `O_t` and close `C_t`:

    overnight_t = O_t / C_{t-1} - 1

The strategy predicts "positive" for every night. It is not a per-night
classifier and has no discretionary exits. The prediction is the unconditional
positive mean of the overnight return.

- 6,971 nights, 1999-03 to 2026-11: mean +5.61bp, median +7.37bp, t=5.17,
  56.0% positive, worst -9.46%, best +7.81%.
- At 2bp cost: mean +3.61bp, median +5.37bp, 54.5% of nights positive.
- The left tail is fat: 128 nights below -2% net. This is a carry with crash
  risk, not a positive-skew strategy.

"Profit means profit, loss means loss" is satisfied mechanically: each night's
P&L is the realized close-to-open move; there are no stops, targets, or
discretionary overrides. The sign is right 54.5% of nights, but the monthly
aggregation is positive 61.6% of months. The average winning night is +57.4bp
and the average losing night is -60.7bp (payoff ratio 0.95); the monthly hit
rate is higher than the nightly hit rate because ~21 nights are averaged.

## 3. Core logic (ungated)

Every session, without exception:

1. At 15:45-15:50 ET on session `d`, submit a MOC buy for the QQQ sleeve
   (target 25% of account equity, `risk.max_position_pct`; hard single-stock
   ceiling 40%, `competition.max_single_stock_pct`).
2. At 09:28 ET on session `d+1`, submit a MOO sell of the entire sleeve.
3. Repeat. The sleeve is in cash intraday. No leverage, no short, no stop.

There are no parameters and no signal. This is the version the evidence
supports. Any gate or filter is an optional overlay (section 5), not part of
the core.

## 4. Evidence

All return/drawdown figures below are per 100% QQQ sleeve notional, not per
account equity. Scale by the position cap for account-level figures.

### 4.1 Cost sensitivity (QQQ, full sample, 1999-2026)

| round-trip cost | ann. return | Sharpe | max DD | month hit | month PF |
|---|---|---|---|---|---|
| 0bp | +14.0% | 0.98 | -33.5% | 68.5% | 2.39 |
| 1bp | +11.1% | 0.81 | -36.2% | 66.4% | 2.05 |
| 2bp | +8.4% | 0.63 | -39.0% | 61.6% | 1.76 |
| 3bp | +5.7% | 0.46 | -41.8% | 58.9% | 1.50 |
| 4bp | +3.1% | 0.28 | -46.6% | 55.3% | 1.28 |

Break-even is the gross mean, 5.6bp. The strategy is entirely a cost bet.

### 4.2 Temporal windows (2bp)

| window | nights | ann. | Sharpe | max DD | month hit | month PF | night t |
|---|---|---|---|---|---|---|---|
| full 1999-2026 | 6,971 | +8.4% | 0.63 | -39.0% | 61.6% | 1.76 | 3.33 |
| design 2005-2014 | 2,517 | +5.2% | 0.52 | -29.0% | 63.3% | 1.65 | 1.63 |
| validation 2015-2026 | 2,992 | +7.1% | 0.57 | -30.8% | 60.1% | 1.66 | 1.96 |
| dotcom 1999-2004 | 1,462 | +16.8% | 0.89 | -39.0% | 61.4% | 1.98 | 2.15 |
| GFC 2007-2009 | 756 | -0.5% | 0.04 | -29.0% | 66.7% | 1.00 | 0.06 |

The design and validation halves are individually weak at 2bp. The full-sample
t is carried by 1999-2004 (6.90bp mean) plus 2020 and 2024 (8.3 and 9.3bp).
At 0bp the halves are t=3.07/3.21; at 1bp, t=2.35/2.58. Execution cost
determines whether this is statistically defensible.

### 4.3 Benchmark

| window | overnight carry (2bp) | QQQ buy-and-hold |
|---|---|---|
| full | +8.4% / 0.63 / -39.0% | +10.2% / 0.50 / -83.0% |
| design 2005-2014 | +5.2% / 0.52 / -29.0% | +10.8% / 0.59 / -53.4% |
| validation 2015-2026 | +7.1% / 0.57 / -30.8% | +17.4% / 0.84 / -35.1% |

Format: annualized return / Sharpe / max drawdown. The carry has a better
Sharpe over the full sample (it avoids the dot-com crash) but loses to beta on
return and on validation Sharpe. It is not a beta replacement. At the same
25% cap (rebalanced for the carry, linear for buy-and-hold), the comparison is
~2.2%/yr vs ~2.6%/yr full, and ~1.9%/yr vs ~4.4%/yr validation.

### 4.4 Drawdown attribution (2bp, equity dates = opens)

| variant | scope | peak open | trough open | DD | QQQ close-to-close | held nights | mean held night | t |
|---|---|---|---|---|---|---|---|---|
| ungated | full worst | 2001-05-02 | 2003-03-31 | -39.0% | -48.4% | 477 | -9.4bp | -1.51 |
| ungated | validation worst | 2021-12-10 | 2023-03-02 | -30.8% | -25.6% | 306 | -11.5bp | -1.89 |
| ungated | 2020 | 2020-02-12 | 2020-03-19 | -27.8% | -24.2% | 25 | -123.3bp | -1.74 |
| gated | full worst | 2015-07-21 | 2016-07-06 | -23.1% | -3.9% | 137 | -18.7bp | -2.28 |
| gated | 2020 | 2020-02-12 | 2020-04-13 | -20.6% | -13.2% | 20 | -111.0bp | -1.81 |
| gated | dotcom worst | 2000-03-08 | 2003-03-31 | -17.6% | -77.3% | 152 | -11.8bp | -1.08 |

The ungated drawdown is a crash-beta drawdown: smaller than the index drop in
2001-03, larger than the index in 2021-23. The gate's full-sample worst was
2015-16, and during COVID it was only 48.8% exposed yet still lost 20.6% while
QQQ fell 13.2% over the same span. The gate is not a general crash shield.

Dates are equity dates (opens). A drawdown night runs from the prior close to
that open; e.g. the 2001-03 episode's first losing night is 2001-05-02 to
2001-05-03. The 2020 rows are stored as `drawdown.QQQ.ungated_y2020` and
`drawdown.QQQ.gated_lag1_y2020` in `overnight-results.json`.

### 4.5 Replication: SPY

SPY gross: +3.49bp, t=4.17, 55.4% positive. At 2bp: full +3.2%/0.34/-38.9%;
design +2.3%/0.26/-27.6% (night t=0.81); validation +3.9%/0.40/-29.8%.
Bootstrap net mean +1.49bp, CI [-0.13, +2.89] - not significant. The effect is
weaker and not independently validated outside QQQ.

### 4.6 Yearly returns (ungated, 2bp)

22 of 28 calendar years positive (1999 and 2026 partial). Losing years:
2001 -10%, 2002 -19%, 2008 -20%, 2011 -3%, 2016 -5%, 2022 -25%. Best:
1999 +86% (from March), 2000 +38%, 2003 +20%, 2020 +20%, 2024 +26%. The GFC
is flat: the premium can disappear for years.

### 4.7 Statistical caveats

- Block bootstrap (21-day blocks, 2,000 reps): net mean +3.61bp, CI
  [+1.42, +5.41].
- Multiple testing: ~100 configurations. The gross t=5.17 clears a Bonferroni
  threshold of ~3.48 (100 tests, two-sided 5%); the net t=3.33 does not. At
  1bp, t=4.25 clears both 100 (~3.48) and 1,000 (~4.06) tests.
- No clean holdout remains. The validation window was observed during the
  search. All t-stats are effectively in-sample. The external prior for the
  overnight premium is the main defense against data mining; the QQQ test is a
  replication, not a discovery.
- Data: Yahoo adjusted daily OHLC, total-return convention. QQQ's dividend
  yield is ~0.5%/yr (~0.2bp/night); the strategy holds every night, so it
  captures the dividend on ex-dates. Cross-checked against stored 15-minute
  bars on 30 QQQ / 43 SPY nights in 2026: corr 0.9999/0.9998, mean diff
  -0.05/-0.48bp. Early decades are unverified against a second source.
- Taxes, financing, and real auction fill quality are unmodeled beyond the
  flat round-trip cost.

## 5. Optional trend gate (not recommended)

Rule: hold overnight only if `C_{d-1} > SMA200_{d-1}`, evaluated at the close
of `d-1`; the MOC buy on `d` and MOO sell on `d+1` harvest the night after the
signal. This adds one session of lag and requires 200 daily closes.

At 2bp: full +7.0%/0.76/-23.1%, month hit 52.6%, PF 2.03; design
+6.5%/0.86/-8.8%; validation +7.0%/0.69/-23.1%. Exposure 71.8% of nights,
190 switches.

Why it is not the core:

- Sharpe difference vs ungated: CI [-0.12, +0.45]; not significant.
- Worst gated drawdown was 2015-16: -23.1% while QQQ was -3.9%, with 137 held
  nights averaging -18.7bp (t=-2.28). It also lost 20.6% in COVID while QQQ
  fell 13.2%. The gate is not a general crash shield.
- It reduces full-sample drawdown from -39.0% to -23.1%, but gives up return
  and monthly hit rate, and its benefit is regime-specific (excellent in
  2000-02 and 2008, poor in 2015-16 and COVID).
- Cold start: the bot has no 200 daily closes; the current client hard-codes
  15-minute bars and a 370-bar limit. Enabling the gate requires a daily
  backfill and a ktype change.

If a risk overlay is required, the gate is a reasonable candidate, but it must
be sold as an unproven drawdown control, not as alpha.

## 6. Execution and deployment

### 6.1 API reality

- Paper: `sim_trade_input_order` supports `order_type` 1 (limit) and 3
  (market), with `order_trade_time_type` 0 (not set), 1 (intraday only), 2
  (pre-market/after-hours, US margin accounts). There is no MOC/MOO/AUCTION
  order type.
- The untested path: a market sell submitted at 09:29:50 with session type 1
  (or 0) may queue and fill in the opening cross. This is plausible but not
  documented. Type 2 is expected to fill in the pre-market continuous session,
  which is likely worse; this has not been measured.
- The core's MOO sell is submitted by the 09:28 Nasdaq cutoff. The 09:29:50
  timestamp is only the pilot's market-order test, not the core timing.
- Live: `trading_order_place` supports `AUCTION` and `AUCTION_LIMIT`, but the
  client's `submit_order` maps only market/limit (`broker/moomoo_mcp.py`), and
  live trading is real money and out of scope.

### 6.2 Measured fallback cost

The fallback is: buy near the close with a market order, sell near the open
with a market order.

- 5-minute bars, 59 sessions, QQQ: buy 15:55, sell at the close of the 09:35
  bar (~09:40). Fallback minus official overnight = -2.28bp (t=-0.42), median
  -2.07bp. Entry drift -0.51bp; exit drift -1.76bp; p10/p90 -38.7/+41.5bp.
  These use the 09:30 5-minute bar open as "official"; against the daily open
  the same rows give -3.59bp mean and -2.67bp median, and that mean is driven
  by 2026-11-20 (ex-night -0.05bp). SPY: -1.60bp. This sample cannot resolve
  a 2bp cost.
- 1-minute bars, 18 sessions (2026-10-28..2026-11-23, a high-volatility
  window), QQQ: buy 15:59, sell 09:31. Fallback minus official = mean -12.9bp
  (t=-1.96), median -8.9bp. Excluding the 2026-11-20 weekend rebound: mean
  -8.0bp (t=-1.72). Sell 09:35: mean -21.7bp, median -25.4bp, ex-outlier
  -14.0bp. Entry median -0.66bp, mean -2.12bp (worst -26.1bp on 11-20).
- The two probes do not measure the same timestamps: the 5-minute sell is
  ~09:40, the 1-minute sells are 09:31/09:35. On the 17 overlapping sessions
  excluding the 2026-11-20 rebound, the 5-minute estimate is -5.3bp (rebased
  to the daily open) and the 1-minute estimate at 09:31 is -8.0bp; they still
  do not agree.

The fallback cost is variable, and its average is unresolved between roughly
2bp and 13bp. The 18-session 1-minute sample is dominated by the 2026-11-20
crash session and the weekend rebound that followed: the full-sample fallback
mean P&L is +25.4bp (official +38.3bp, 09:31 shortfall -12.9bp). Excluding
the rebound night (buy 2026-11-20, official +781.2bp, shortfall -96.5bp), the
mean is -13.4bp; excluding both that night and the crash gap into 2026-10-30
(buy 2026-10-29, official -253.4bp), it is +2.2bp (official +10.1bp,
shortfall -7.9bp). The
single largest shortfall (-96.5bp) fell on the largest-gap night; the
-253.4bp gap cost only -9.9bp. An 18-session sample cannot establish a
regime pattern. The defensible claim is narrower: fallback cost has a tail
that can exceed the 3.6bp edge, and the sample is too small to pin the mean.

### 6.3 The only viable paths

1. **Live auction orders.** Implement `AUCTION`/`AUCTION_LIMIT` on the live
   account. Real money; requires explicit authorization and a separate risk
   review. Not in scope.
2. **Prove a pre-open paper market sell queues into the opening cross.**
   Test with 1 share on account 5830191: buy 15:59:50 market, sell 09:29:50
   market with `order_trade_time_type=1` (and a control run with 0); record
   fill vs official close/open for 20 sessions. Abort if median exit shortfall
   >3bp or any unexplained session >15bp. This has not been run.
3. **Accept the fallback.** Not approved. At -8bp or worse the edge is
   negative; at -2bp it is roughly 1.6bp on the sleeve (0.4bp on a 25%
   account position), which is too small for the operational risk.

Do not paper over the blocker by assuming auction fills. The research P&L is
an auction P&L; the paper account has not been shown to reproduce it.

## 7. Risks

- Account-level return is small at the 25% cap (~2.2%/yr rebalanced); the 8.4%
  headline is per sleeve, not per account.
- Underperforms beta in the modern window; it is a carry, not alpha.
- Crash gaps: 128 nights below -2%, worst -9.48% net; no stop is possible.
- GFC-style flat periods: three years at ~0%.
- 2022: -25% while the index fell ~33%; the carry does not hedge.
- Cost-dominated: break-even 5.6bp.
- Single instrument; SPY replication is weak and not significant at 2bp.
- Multiple testing and no clean holdout; treat the t-stats as in-sample.
- Taxes, financing, and real auction fill quality are unmodeled.
- The paper API path is unverified; the 1-minute sample is 18 sessions
  (untrimmed shortfall mean -12.9bp), and one weekend rebound drives much of
  the estimate.

## 8. Kill criteria

- Pilot: median exit shortfall >3bp, or any unexplained session >15bp, over 20
  sessions.
- Extended review: after a passing pilot, review after 40 nights; abort if the
  average round-trip cost exceeds 4bp.
- Live: sleeve drawdown >50% (~12.5% of account at the 25% cap, 20% at 40%,
  fixed-dollar; the rebalanced -39.0% episode mapped to -10.9%/-17.1%). This
  clears the 2bp full-sample envelope (-39.0%) and the 4bp one (-46.6%), the
  latter by only 3.4pp; the stop is only safe if execution is verified
  at <=2bp. A 25% sleeve stop would have triggered in 2001-03 (-39.0%),
  2020 (-27.8%) and 2021-23 (-30.8%); the abort must sit outside the
  historical envelope, or the backtest is not attainable.
- Live net-mean kill: no contest-timescale test can separate a 3.6bp nightly
  edge from zero at 5% significance. At the full-sample vol (~90bp/night),
  1,000 nights give t~1.26 (~24% power); ~2,400 nights would be needed for
  50% power (~4,900 for 80%). Use
  a -6bp interim abort at 250 nights (SE ~5.7bp; ~4.7% false-trip if the true
  edge is 3.6bp) and treat the 1,000-night review as a business decision:
  stop if gross mean <1bp.
- Any change in auction access invalidates the cost model; re-probe before
  resuming.

## 9. Bot mapping (if ever approved)

- New module, e.g. `src/moomoo_bot/strategies/overnight_carry.py`; config
  disabled by default. No changes to the probability engine or dreaming flags.
- Position cap: 25% of equity (working cap; hard ceiling 40%). The sleeve is
  not 100% of the account.
- Auction mode: live account only; one buy at 15:45-15:50, one sell by the
  09:28 MOO cutoff; no retries after the cutoff. The fallback pilot submits a
  market sell at 09:29:50 to test queueing; that is not the core timing.
- Fallback mode: rejected in config unless a pilot flag is set; logs fill vs
  official close/open for every night.
- Gate: optional, disabled; needs daily kline backfill and a ktype parameter.

## 10. Review rounds 1-7 response

Round 1 fixes: paper API auction blocker documented; drawdown claim replaced
with attribution; cold start demoted (core has no SMA); number errors fixed
(worst month, best month, round trips, sessions/pairs, SPY design); data
overclaim narrowed; Bonferroni and no-holdout caveats added.

Round 2 fixes:

- Verdict changed from "deployment-blocked" to "deployment-unverified"; added
  session type 1 (intraday only) and type 0 (unset) as the untested queue path;
  noted type 2 is pre-market and the margin-account condition.
- Added the 25% working cap / 40% hard ceiling and re-quoted account-level
  returns; the 8.4% headline is now explicitly per sleeve.
- Added the gated 2020 row and scope labels to the drawdown table; the
  "gate is not a crash shield" claim now covers 2020 as well as 2015-16.
- Corrected the payoff explanation: average win +57.4bp, average loss -60.7bp,
  ratio 0.95; the monthly hit rate comes from averaging, not from larger wins.
- Added t-stats and ex-outlier means to the fallback section; downgraded the
  "systematically taxes the best nights" claim.
- Relabelled the 5-minute sell as ~09:40 and removed the false "the probes
  agree" claim.
- Added 2024 and 2003 to the year attributions; cited `research_trend.py` for
  the trend-gating CI; unified the pilot at 20 sessions (40-night review after
  a pass); stated the dividend convention.
- Drawdown dates: clarified that they are equity dates (opens). The code's
  mapping is consistent: the peak equity is at the open before the first
  losing night; the reviewer's one-day-later dates are the first lower open,
  not the peak.

Round 3 fixes:

- Kill rule moved outside the historical envelope: sleeve drawdown >50%
  (~12.5% account at 25%, 20% at 40%). Documented that a 25% sleeve stop would
  have fired in 2001-03 and 2021-23.
- Fallback range widened to 2-13bp; the untrimmed 1-minute mean -12.9bp is now
  quoted as the intended-schedule estimate; -8.0bp is labelled a trimmed
  typical cost.
- Corrected the 1,000-test Bonferroni threshold: t=4.25 clears 100 (~3.48) and
  1,000 (~4.06).
- Year attribution corrected: 1999-2004 (6.90bp) plus 2020 and 2024, not 2021.
- Added `ungated_y2020` and `gated_lag1_y2020` drawdown keys to the results
  JSON.
- Distinguished the core's 09:28 MOO cutoff from the pilot's 09:29:50 market
  order; marked the type-2 pre-market comparison as expected, not measured.

Round 4 fixes:

- Corrected §6.2: the -8.0bp ex-crash figure is the 09:31 fallback shortfall,
  not the official premium. (Round 5 refined the sample labels and P&L
  figures; see below.)
- Removed "59 calm sessions": the 5-minute window (2026-09-01..11-23) was
  high-vol, median -2.07bp, and its mean is one-session-driven.
- Replaced the linear account drawdown scaling with rebalanced figures:
  ~2.2%/-10.9% at 25%, ~3.5%/-17.1% at 40%; §4.3 labels the buy-and-hold
  side linear.
- Added 2020 (-27.8%) to the 25%-stop list; noted the 50% stop clears the
  2bp envelope (-39.0%) but only by 3.4pp versus the 4bp envelope (-46.6%).
- Replaced the 250-night net-mean kill (SE ~5.7bp; a true 3.6bp edge trips a
  0 threshold ~26% of the time) with a 1,000-night test and a -6bp interim
  abort.

Round 5 fixes:

- §6.2: the 2026-11-20 night was the +781.2bp weekend rebound, not the crash.
  Full-sample fallback mean P&L +25.4bp; ex-rebound -13.4bp; ex-rebound and
  ex-2026-10-30 crash gap +2.2bp. The -253.4bp gap cost -9.9bp; the largest
  shortfall (-96.5bp) fell on the rebound.
- Kill-rule power corrected: 1,000 nights t~1.26 (~24% power; ~2,400 nights
  for 5% significance); the 250-night -6bp abort has a ~4.7% false-trip.
- Propagated rebalanced figures: §4.3 validation ~1.9%/yr, §7 ~2.2%/yr;
  §8 labels the 12.5%/20% account mapping as fixed-dollar.
- Narrowed the data-window claim (single-name families 2015-2026); cited the
  external overnight-premium literature; §7 worst night is -9.48% net.
- Verified the payoff figures against the data: net average win +57.4bp,
  average loss -60.72bp, ratio 0.945; the reviewer's +57.8/-60.8 values are
  gross, not net.

Round 6 nitpick fixes:

- §0/§6.2: the 5-minute shortfall is quoted against the 09:30 bar open, with
  the daily-open rebase (-3.59bp mean, -2.67bp median; -5.3bp on the 17
  overlap nights) now stated; typical shortfall revised to ~2-3.6bp.
- §8: fixed the envelope sentence (the 50% stop clears the 4bp envelope by
  only 3.4pp) and clarified the 40-night review as an average-cost abort.
- §0: "Sharpe and PF are unchanged" replaced with "Sharpe is scale-invariant;
  PF and month hit move slightly with compounding."
- §6.2: the -253.4bp gap is keyed to its buy date (2026-10-29, open 10-30).
- §1: TSMOM and dip-buying marked exploratory, with no retained script or
  result file.

Round 7 review: PASS. Remaining non-material wording fixes applied: drift and
p10/p90 labeled as the 09:30-bar series, with the daily-open rebase and its
2026-11-20 driver; typical shortfall quoted by median; account-vs-sleeve
wording corrected; power target stated (50%/80%).

## 11. Open questions (not review blockers)

1. Is "deployment-unverified" the right status, or is there documented paper
   behavior showing that a 09:29:50 market sell with session type 1/0 does or
   does not reach the opening cross?
2. Is the 50% sleeve kill rule acceptable given it sits only 3.4pp outside the
   4bp envelope, or should execution verification at <=2bp be a hard
   precondition for any live deployment?
3. Does a ~2.2%/yr account-level carry at Sharpe 0.63 meet the "reasonable
   ratio" bar, or is the honest answer that there is no deployable strategy?
4. Any remaining factual mismatch between this document, the JSON and the
   scripts?
5. Is the external-prior argument for the overnight premium sound, or does it
   double-count the same data?
6. Is the revised reading of the 1-minute sample sound: full +25.4bp,
   ex-rebound -13.4bp, ex-rebound-and-crash-gap +2.2bp?
