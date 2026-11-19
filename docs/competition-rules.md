# Competition rules — Moomoo x Qoder AI Paper Trading Agent Challenge

The challenge's guardrails are enforced in code, not just documented. They are the
outer wall; the bot's own risk limits (`config.yaml: risk`) stay tighter and fire
first. Every rule below is checked on **entries only** — no cap ever blocks an
exit, because a rule that traps a losing position is worse than the breach it
prevents and the bankroll cannot be reset or revived.

Rules live in `config.yaml: competition` and are parsed by
`CompetitionRules.from_config` (`src/moomoo_bot/competition.py`). Defaults in code
match the shipped config, so a missing block still enforces the challenge limits.

| Rule | Value | Enforced at |
| --- | --- | --- |
| Virtual funds | $100,000 | `universe.capital`; sizing uses live broker equity |
| Executed orders / day | 200 | validation + execution re-check |
| Maximum positions | 100 | validation + execution re-check |
| Single-stock exposure | ≤ 40% | validation + execution re-check + risk drift monitor |
| Eligible instruments | US stocks, ETFs (options permitted, not traded) | validation universe gate |
| Minimum price | $1.00 | validation universe gate |
| Minimum market cap | $500m | validation universe gate |
| Simulator costs | fee + slippage reserve | validation buying-power check |
| No reset or revival | — | invariant, tested (see below) |

## $100k virtual funds

`universe.capital: 100000` records the starting stake and must match the contest
book when it is pinned (`broker.paper_acc_id: 5829978`). The runtime currently
pins the `5827152` test book ($1,000,000), where live sizing reads broker equity
instead. It is an **initial bankroll only**:
live sizing always reads broker equity from the portfolio snapshot, never this
constant, so gains and losses flow through. The buy-and-hold control arm
(`measurement.VirtualBook`) starts at the same stake and is never topped up.

## 200 executed orders per trading session

"Executed" means **the broker accepted the order** — state `accepted`,
`partially_filled` or `filled`. A rejected order, or a write-ahead intent that
never reached the broker, consumes no budget. One order counts once no matter how
many fill transitions it accumulates.

The count is derived from the append-only `order` / `order_transition` ledger, not
an in-memory tally, so a restart cannot reset it. The session day comes from the
**acceptance instant** (`MarketCalendar.trading_session_date`, which rolls at
09:30 ET), so an order queued overnight counts against the day it actually
executes. The count is memoized on `(session_day, newest order_transition id)`.

At the cap, new entries are rejected; risk, kill and flatten exits still submit.

### Probability brackets: two separate counters

In probability mode, each broker-accepted bracket leg is an order in the same
competition ledger. The application also imposes a tighter
`probability.sizing.max_order_legs_per_session: 40` entry gate, counted from
trade-linked `order_intent` records. A replacement attempt with a new intent
consumes this internal budget even if it is not accepted by the broker. A cancel
alone does not create another leg intent or another broker-accepted order.

Other defaults are one entry per bar, ten trade openings per session, and three
open brackets. These limits stop **new entries**, not required exit legs. A
restart reconstructs the counters from stored records rather than resetting them.

The [v2 capability findings](gate-findings-v2.md) call for conservative counting
of cancels/replacements until the competition semantics are measured. The
current accepted-order and leg-intent counters are **not** a verified
cancel-inclusive broker-budget implementation. Gate 13 remains pending in the
checked-in report; do not describe that fallback requirement as measured or fully
implemented behavior.

## 100 maximum positions

Counts distinct held tickers **plus tickers with a non-terminal buy order resting
at the broker** — a pending buy will open a position, so it counts before it
fills. Adding to an existing holding does not consume another competition
position slot, but strategy gates can still reject it: probability mode permits
one live bracket per ticker and blocks legacy holdings until flat.

## ≤ 40% single-stock exposure

A hard competition ceiling (`competition.max_single_stock_pct: 0.40`), separate
from the bot's working target (`risk.max_position_pct: 0.25`). A buy is rejected
when `(current market value + order notional) / equity` would exceed 40%.

Blocking buys alone does not cure a holding that **appreciates** past the ceiling.
`RiskEngine._monitor_single_stock_ceiling` therefore raises a `concentration`
observation (provenance `<ticker>:concentration:competition_ceiling`) that reuses
the existing structural-risk decay and tier machinery to reduce the position:

- severity `min(1.0, 0.6 + (weight − ceiling) / ceiling)` — at the ceiling this is
  already reduce-tier (0.6); twice the ceiling is a hard event (1.0) that bypasses
  persistence and the action caps.
- re-observed only when severity worsens by ≥ 0.1, to avoid per-tick store flooding.
- resolved (and the operator notified) when the holding returns under the ceiling.

## Eligible universe

US-listed stocks and ETFs are traded. **Options are permitted by the challenge
rules but not traded by this MVP** — `competition.eligible_types: [stock, etf]`.
Widening that list to include `option` is a config change, but the MVP has no
option-chain or contract-sizing path, so it would not produce valid orders.
Indices, warrants and futures are never eligible.

Instrument facts come from `quote_market_snapshot` (market cap, `sec_status`,
suspension, lot size and the `*_valid` type flags) via
`MoomooMCPClient.get_instrument_info`, carried on `PortfolioSnapshot.instruments`
because `PortfolioState` is the single owner of broker facts. Type classification
(`_instrument_type`) checks contract flags before equity flags: a row is an option
before it is anything else, and a fund row is an ETF rather than an equity.

`instrument_eligibility` is a pure function that **fails closed**:

- missing metadata → rejected ("instrument metadata unavailable")
- metadata older than `competition.instrument_stale_seconds` (3600) → rejected
- type not in `eligible_types` → rejected
- suspended, or `sec_status != NORMAL` → rejected ("not tradable")
- live quote price < $1.00 → rejected
- market cap ≤ 0 (unknown) → rejected; market cap < $500m → rejected

A failed metadata batch keeps the last known rows; they age out through the stale
window, so a prolonged outage blocks entries rather than trading on stale facts.
The price floor uses the **live quote**, which is fresher than the instrument row.

## Simulator costs, partial fills, instrument availability

`execution.cost_model` reserves cash against buying power so a buy never
over-commits: `cost_reserve(notional) = fee_per_order + notional × slippage_bps / 10⁴`.
A buy whose notional fits cash exactly but whose reserve does not is rejected with
an explicit "simulator cost reserve" reason.

`fee_per_order: 0.0` is a placeholder until S1 gate 4 reports real paper fees;
`slippage_bps: 5.0` is a conservative reserve, not a price prediction. Partial
fills follow `execution.partial_fill_policy: cancel_remainder`, and instrument
availability is the fail-closed eligibility gate above.

## No reset or revival

The bankroll cannot be reset or topped up. This is enforced as a **tested
invariant**, not a runtime reset-detector:

- the daily-loss baseline (`equity_baseline:<window start>`) is derived from
  prior-close quotes and is never rewritten after a loss, and never re-baselined
  to the $100k stake;
- the drawdown peak (`equity_peak`) only ratchets upward — a loss never resets it;
- the control arm starts at the stake and is never topped up.

A reset-detection entry blocker was deliberately **not** added: it would invent
semantics the challenge does not define, and the ledger-derived counters above
already make a restart unable to clear the daily budget.

## Where the checks run

1. `ProposalValidator.validate` — universe gate, order budget, position cap,
   single-stock ceiling, then the cost-reserve buying-power check. Buy branch only.
2. `ExecutionEngine._submit` — re-checks order budget, position cap and ceiling at
   submission, because equity, holdings and the daily count all move between
   validation and here. A breach abandons the decision (`competition_order_cap`,
   `competition_position_cap`, `competition_single_stock`). Exits skip this entirely.
3. `ProbabilityRunner` — evaluates competition and probability entry caps, sizes
   within headroom, and calls `ProposalValidator` before opening a bracket.
   `BracketManager` also checks the session window, duplicate/open-bracket caps,
   and leg-intent budget before submitting a new entry. Managed legs use
   `ExecutionEngine.submit_leg`, not the legacy `_submit` queue path above;
   do not assume `_submit`'s competition re-check is repeated for every leg.
4. `RiskEngine.monitor_portfolio` — drift above the ceiling raises a concentration
   risk that reduces the holding; probability-mode exits preempt bracket legs.

## Tests

`tests/test_competition.py` covers rules parsing and the shipped config, instrument
classification, every eligibility rejection, order-budget counting / session
rollover / restart derivation / overnight acceptance, the position cap including
pending buys, the ceiling (buy rejection, at-ceiling allowance, drift detection,
worsening breach), the cost reserve, exits never trapped (at a zero order cap, for
a halted holding, and via a deterministic risk exit), the no-reset invariants, and
drift feeding the risk engine.

Two pre-existing suites relax `competition.max_single_stock_pct` to 1.0 in their
fixtures because they deliberately build 100%-one-name books to test unrelated
invariants (`tests/test_risk.py` news-severity mechanics, and
`test_validation.py::test_batch_buys_cannot_exceed_cash_plus_proceeds` sell-first
funding). The ceiling itself is covered here.