# S1 gate findings — PRD §17.2 verification

Generated: 2026-11-17T19:24:13.405296Z

| Gate | Status | Finding | Affected PRD |
| --- | --- | --- | --- |
| 1. Paper (SIMULATE) reachable; quote type (real-time/delayed/synthetic) | **pass** | SIMULATE reachable; NVDA last=153.965 roundtrip=769ms quote_age=0s ⇒ real-time | §17.2, §10.1 |
| 2. Client order IDs persisted + echoed; duplicate submission rejected/detectable | **fail** | id_echoed=True duplicate_rejected=False | §10.1 |
| 3. Fractional share support in paper | **fail** | 0.5-share order error: sim_trade_input_order: ret_code=-5 backend business error | §8.1 |
| 4. Fee reporting in paper trades | **fail** | no fill during probe window (outside session?) | §16.1 |
| 5. Quote latency and entitlement tier | **pass** | quote age 0s; MCP data_time is exchange epoch ms normalized to UTC; entitlement tier is reported as observed latency only | §5.1, §9.1 |
| 6. Extended-hours order support | **pass** | extended-hours flag accepted (state=submitted); verify fill behavior outside session before enabling allow_extended_hours | §15, §9.4 |
| 7. Order modify/cancel APIs | **pass** | modify ok; cancel ok | §10.2 |
| 8. Rate limits on order and quote calls | **pass** | 15 order queries in 4.6s (3.3/s, 0 err); 10 quote calls in 1.8s (5.6/s, 0 err); set broker.rate_limits at or below observed throughput | §17.1 |
| 9. Market-state / calendar endpoint reliability | **pass** | broker open=True local open=True agree=True | §15 |

## Fallback decisions (apply on fail/pending)

- **Gate 1** (pass): No paper reachability ⇒ S1 cannot complete; do not build execution against assumptions. Transient MCP transport faults are bounded by BrokerSession's supervised reconnect; an unapproved moomoo OAuth consent is a stop condition, not a gateway fault.
- **Gate 2** (fail): Client IDs not persisted/echoed or duplicates not rejected ⇒ §10.1 intent-ledger reconciliation becomes MANDATORY in S11: match (ticker, side, qty, price, time window) + operator confirmation before resubmitting anything ambiguous.
- **Gate 3** (fail): No fractional shares ⇒ round target-weight sizing to whole shares in S10; min_trade_notional prevents dust orders.
- **Gate 4** (fail): No fee reporting ⇒ §16.1 control arm uses an explicit configured fee model; results stated as gross of fees (upper bound on edge).
- **Gate 5** (pass): Delayed quotes ⇒ state_stale_seconds must exceed the delay or every order blocks; re-tune staleness gate in S4/S10 against measured latency. MCP quote timestamps are exchange epoch milliseconds (data_time) normalized to UTC, so no timezone assumption is needed; entitlement tier is reported as observed latency only.
- **Gate 6** (pass): No extended-hours support ⇒ allow_extended_hours stays false; outside-session exits queue as market-on-open (§9.4, §10.4).
- **Gate 7** (pass): No cancel ⇒ order expiry (§10.2) cannot cancel; switch partial_fill_policy to leave-tracked-with-expiry and rely on DAY TIF; re-verify S11 design. Modify is optional: §10.2 only needs cancel, so modify-unsupported with working cancel still passes.
- **Gate 8** (pass): Observed rate limits ⇒ update broker.rate_limits config; wrapper already throttles.
- **Gate 9** (pass): Unreliable market-state endpoint ⇒ local calendar table is authoritative; broker mismatches logged, conservative closed wins (§15). The endpoint reports the CURRENT state only, so it is queried for today in ET; the local table owns every other date.

## Cleanup

All probe orders cancelled and probe buys flattened; nothing left open. (Pending run: no orders were placed.)

## Smoke test

Wrapper place+cancel of a 1-share paper order: verified against FakeBroker in
`tests/test_broker.py` (same BrokerSession code path). Live smoke runs as part
of gates 2/7 above when the moomoo MCP connector is authorized.
