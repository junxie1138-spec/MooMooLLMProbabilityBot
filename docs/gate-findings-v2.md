# S18 capability gate findings — PRD v2 §15 (14 gates)

Generated: 2026-11-19T11:46:08.690114Z

Managed mode is the default; native protection stays disabled until these answers are confirmed on the live paper account.

**Crash exposure (applies to every gate): until native protection is verified, a process crash leaves open positions with managed-only protection — there is no broker-side stop. Managed mode is mandatory, and this document never claims native protection.**

| Gate | Status | Finding | Affected PRD |
| --- | --- | --- | --- |
| 1. Stop / conditional order support | **fail** | conditional-order tools=[]; sim_trade_input_order trigger fields=[] (schema-level evidence only; behavior unverified) | §15.1, §12.1 |
| 2. Attached target/stop (bracket) orders | **fail** | attached target/stop fields on sim_trade_input_order=[] (schema-level evidence only) | §15.2, §12.1 |
| 3. Reduce-only or position-effect constraints for sells | **fail** | reduce-only/position-effect fields on sim_trade_input_order=[]; exit sells must cap quantity to the reconciled long until verified | §15.3, §12.3 |
| 4. Client order IDs persisted and echoed for every leg | **pass** | persistence-by-client-id lookup verified={'entry': True, 'stop': True}; submit status returned the request client id={'entry': True, 'stop': True}; raw: entry no echo field in the submit response, stop no echo field in the submit response | §15.4, §12.3 |
| 5. Conditional/armed/triggered status representation | **pending** | requires a working conditional order to observe armed/triggered states; connector order states map only working/filled/cancelled today | §15.5, §12.2 |
| 6. Trigger basis (last / bid / ask / other) | **fail** | trigger fields=[]; basis (last/bid/ask) cannot be verified without a printed conditional execution | §15.6, §12.1 |
| 7. Stop fill at trigger vs opening price after a gap | **pending** | requires a live opening gap through a resting stop; labels conservatively use bar_open | §15.7, §8.3 |
| 8. DAY orders at close, halt, and reconnect | **pending** | requires a close/halt boundary; the managed watcher exits before close and no DAY order is assumed to survive overnight | §15.8, §12.5 |
| 9. Cancel/replace atomicity (no unprotected interval) | **pending** | modify tool(s)=['crypto_account_modify_order', 'quote_modify_user_security', 'sim_trade_modify_order']; atomicity against a zero-protection window needs a timed replace test, so S7 always submits-then-cancels | §15.9, §12.3 |
| 10. Fee, partial-fill, lot-size, and fractional-share rules | **fail** | sim_trade_input_order: ret_code=-5 backend business error | §15.10, §6.2, §10.5 |
| 11. Quote depth and rate for a one-second managed loop | **pass** | depth=bid/ask; transport quote calls=10 errors=0; latency p50=170.5ms p95=488.2ms max=488.2ms; broker throughput=5.0/s (required 2.27/s = 2 batched reads + 4-call refresh every 15s); configured wrapper limiter=2.0/s | §15.11, §12.1, §19.4 |
| 12. Historical bar paging beyond 370 | **pass** | recent=370 bars, older_window=370 bars ⇒ beyond-370 windows reachable | §15.12, §8.1 |
| 13. Competition counting of resting legs and replacements | **pending** | competition rulings must confirm whether resting legs and replacements count as executed orders; conservative count applied to S6 caps | §15.13, §10.5, §19.3 |
| 14. Open-leg recovery after process restart | **pass** | 1/1 open probe legs recovered after a transport restart (matched by client id / broker id in the open-order snapshot, then the tracked broker id in order history) | §15.14, §12.4 |

## Fallback decisions (apply on fail/pending)

- **Gate 1** (fail): No conditional/stop support ⇒ managed mode only (already the default). Stop and target exits are managed marketable sells; native protection stays disabled.
- **Gate 2** (fail): No attached TP/SL ⇒ submit and manage each leg separately; the managed-mode crash exposure warning must be surfaced in state and logs.
- **Gate 3** (fail): No reduce-only ⇒ every exit sell queries the current position and caps quantity to the remaining long before submission (S7); never assume position-effect semantics.
- **Gate 4** (pass): Client IDs not echoed per leg ⇒ intent-ledger reconciliation is mandatory: match client ID, then broker ID, then (ticker, side, qty, price, time window); never blindly resubmit an ambiguous leg.
- **Gate 5** (pending): Conditional states unrepresented ⇒ treat armed/triggered as unknown states, reconcile from fills, and block new entries for that ticker on any unknown leg.
- **Gate 6** (fail): Trigger basis unverified ⇒ managed exits use market sells only; never submit native triggers until the basis is verified against a printed execution.
- **Gate 7** (pending): Gap behavior unverified ⇒ assume a stop fills at the opening price after a gap; labels use bar_open and never assume a trigger-price fill.
- **Gate 8** (pending): DAY-at-close/halt behavior unverified ⇒ the managed watcher exits before close (session_exit_buffer_minutes); no DAY order is assumed to survive overnight.
- **Gate 9** (pending): Cancel/replace atomicity unverified ⇒ never replace a protection leg in place: submit the new leg first, cap quantity to the position, then cancel the old leg; any zero-protection window is alerted.
- **Gate 10** (fail): Fee/lot/fractional rules unverified ⇒ configured probability.costs model applies; whole-share floor in sizing; zero/unknown paper fees stated as a limitation.
- **Gate 11** (pass): Quote rate/depth insufficient for a 1s loop ⇒ degrade the managed interval to the measured rate, block entries on stale quotes, and keep the crash-exposure warning.
- **Gate 12** (pass): History capped at 370 bars ⇒ base-rate gates may stay blocked until enough sessions accumulate; never fabricate older windows.
- **Gate 13** (pending): Order-count semantics unverified ⇒ conservatively count every submitted leg and every cancel/replacement against competition.max_executed_orders_per_day; exits are never blocked (S6 caps, S7 budget).
- **Gate 14** (pass): Restart recovery unverified ⇒ on restart match every leg by client ID, then broker ID, then fallback tuple; unknown posture blocks entries, alerts, and flattens unresolved protection.

## Order-count semantics (S6 caps / S7 budget)

Conservative default until gate 13 is measured: every submitted leg (entry, stop, target, time_exit) and every cancel+replacement counts as one executed order against competition.max_executed_orders_per_day. Exit orders are never blocked by the budget; S6/S7 use this count until the competition ruling answers resting-leg semantics.

## Managed watcher feasibility (PRD §19.4)

- Required rate for a 1-second loop: **2.27 quotes/s** (2 batched watcher reads + 4 portfolio-refresh calls every runtime.tick_seconds); cost is constant for 1..max_open_brackets (3) open trades.
- Configured wrapper limiter: **2.0 quotes/s** (broker.rate_limits.quote_calls_per_30s = 60 calls/30 s).
- Measured broker throughput: 5.0 quotes/s; per-call latency p50=170.5 ms, p95=488.2 ms, max=488.2 ms (depth=bid/ask, errors=0).
- One-second loop feasible under the shipped config: **no** (required 2.27/s vs configured 2.0/s; measured broker throughput 5.0/s; effective managed interval 1.15s).

Managed mode is the default regardless of gate results (native protection stays disabled until S2 findings and a separate approval). The watcher makes one batched quote read and one batched position read per poll, so its cost does not grow with open brackets. Compare the two-call-per-poll requirement plus the portfolio refresh draw with the observed transport rate in gate 11 and the configured wrapper limiter (broker.rate_limits.quote_calls_per_30s). If the configured limiter is below the requirement, raise it only after gate 11 measures headroom, or degrade the watcher interval and surface the crash-exposure warning. Never restore per-bracket quote reads in the poll loop.

**Crash exposure (applies to every gate): until native protection is verified, a process crash leaves open positions with managed-only protection — there is no broker-side stop. Managed mode is mandatory, and this document never claims native protection.**

## Cleanup

All probe orders cancelled and probe buys flattened; nothing left open. (Pending run: no orders were placed.)

## Smoke test

The wrapper place/cancel path is verified against FakeBroker in `tests/test_broker.py` (same BrokerSession code path). Live smoke runs as part of gates 4/14 when the moomoo MCP connector is authorized.
