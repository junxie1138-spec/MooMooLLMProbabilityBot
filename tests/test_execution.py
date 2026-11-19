"""S11 tests: crash replay, unknown-is-a-state, partial fills, TTL, recovery (§10)."""

from datetime import datetime, timedelta

import pytest

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import BrokerError, OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.execution import ExecutionEngine
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.store.decision_log import append_transition, create_decision, current_state
from moomoo_bot.store.schemas import derive_client_order_id
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import ProposalValidator


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_config():
    return ConfigSnapshot({
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]},
        "risk": {"max_position_pct": 0.25, "max_factor_pct": 0.40, "factor_groups": {},
                 "min_trade_notional": 50, "daily_loss_stop_pct": 0.03,
                 "max_drawdown_pct": 0.10},
        "state": {"state_stale_seconds": 60},
        "trading": {"fractional_shares": "auto"},
        "market": {"allow_extended_hours": False},
        "execution": {"decision_ttl_seconds": 1800, "overnight_ttl_grace_seconds": 300,
                      "max_adverse_move_pct": 0.015, "order_timeout_seconds": 300,
                      "partial_fill_policy": "cancel_remainder",
                      "partial_fill_grace_seconds": 60},
    })


def make_approved(store, config, clock, ticker="NVDA", target=0.10, ref=100.0,
                  approved_at=None, **proposal_extra):
    did = create_decision(store, producer="orchestrator", trigger={"kind": "test"},
                          config_snapshot=config.as_dict(), evidence_ids=[], ticker=ticker)
    store.append("proposal", {"action": "buy", "ticker": ticker, "target_weight": target,
                              "thesis": "t", "thesis_evidence_ids": [], "invalidation": "i",
                              "horizon": "h", "confidence": 0.7, "cited_evidence_ids": [],
                              "reference_price": ref, **proposal_extra},
                 producer="orchestrator", subject=did)
    for state in ("validated", "risk_checked", "approved"):
        append_transition(store, did, state, actor="orchestrator", reason="test",
                          recorded_at=approved_at or clock())
    return did


@pytest.fixture
def env():
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))  # Monday regular session
    config = make_config()
    fake = FakeBroker(cash=10000.0)
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (1000, 30.0),
                                                           "quote": (1000, 30.0)}),
                            backoff_seconds=[0], sleep=lambda s: None)
    session.connect()
    portfolio = PortfolioState(session, store,
                               tickers=["NVDA", "AMD", "GOOGL", "MU", "TSLA"],
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    alerts = []
    engine = ExecutionEngine(store, session, portfolio, validator, MarketCalendar(),
                             config, now=clock, alert=alerts.append)
    engine.recover()
    yield store, clock, config, fake, session, portfolio, engine, alerts
    store.close()


def test_write_ahead_intent_then_fill(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    engine.queue_decision(did)
    assert engine.drain() == ["filled"]
    coid = derive_client_order_id(did, 1)
    intent = store.latest("order_intent", subject=coid)
    assert intent is not None
    assert intent.payload["client_order_id"] == coid
    assert intent.payload["portfolio_state_version"] == portfolio.snapshot().state_version
    order = store.latest("order", subject=coid)
    assert {"rel": "intent", "id": intent.id} in order.links
    assert current_state(store, did) == "filled"
    assert fake.submit_count == 1
    assert portfolio.refresh().positions[0].quantity == 10.0


LINKAGE_DEFAULTS = {"trade_id": None, "leg": None, "trigger_price": None,
                    "trigger_basis": None, "protection_mode": None, "reduce_only": False}


def test_order_payloads_carry_linkage_keys(env):
    """§12.3/§13.4: every persisted order record carries the linkage keys."""
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    engine.queue_decision(did)
    assert engine.drain() == ["filled"]
    order = store.latest("order", subject=derive_client_order_id(did, 1))
    assert {k: order.payload[k] for k in LINKAGE_DEFAULTS} == LINKAGE_DEFAULTS
    # queued market-on-open exits carry the same keys with the same defaults
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=5.0,
                                   order_type="market", client_order_id="seed"))
    clock.t = datetime(2026, 11, 16, 3, 0, tzinfo=ET)  # pre-market
    portfolio.refresh()
    engine.author_exit("NVDA", 5.0, priority="risk", reason="sustained severity")
    assert engine.drain() == ["queued_moo"]
    moo = [r for r in store.query(type="order") if r.payload.get("queued_moo")][0]
    assert {k: moo.payload[k] for k in LINKAGE_DEFAULTS} == LINKAGE_DEFAULTS


def test_only_approved_may_create_orders(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = create_decision(store, producer="o", trigger={}, config_snapshot=config.as_dict(),
                          evidence_ids=[], ticker="NVDA")
    engine.queue_decision(did)
    assert engine.drain() == ["not_approved"]
    assert fake.submit_count == 0


def test_crash_between_intent_and_submit_replays_without_duplicates(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    coid = derive_client_order_id(did, 1)
    # simulate: intent flushed + order created, then crash before the broker call
    store.append("order_intent", {"intent_id": "i1", "decision_id": did, "ticker": "NVDA",
                                  "side": "buy", "quantity": 10.0, "order_type": "market",
                                  "limit_price": None, "client_order_id": coid,
                                  "portfolio_state_version": 1, "reference_price": 100.0,
                                  "expires_at": "2026-11-16T15:30:00.000000Z", "attempt": 1},
                 producer="execution", subject=coid)
    store.append("order", {"client_order_id": coid, "decision_id": did, "ticker": "NVDA",
                           "side": "buy", "quantity": 10.0, "order_type": "market",
                           "initial_state": "created", "queued_moo": False},
                 producer="execution", subject=coid)
    append_transition(store, did, "submitted", actor="execution", reason="crash next",
                      recorded_at=clock())
    report = engine.recover()
    assert report["orphans"] == [coid]
    assert current_state(store, did) == "abandoned"
    assert fake.submit_count == 0  # never blindly resubmitted
    # a fresh decision still trades normally afterwards
    did2 = make_approved(store, config, clock)
    engine.queue_decision(did2)
    assert engine.drain() == ["filled"]
    assert fake.submit_count == 1


def test_crash_after_broker_accept_reconciles_no_resubmit(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    coid = derive_client_order_id(did, 1)
    # the broker call succeeded but the process died before recording the result
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=10.0,
                                   order_type="market", client_order_id=coid))
    store.append("order", {"client_order_id": coid, "decision_id": did, "ticker": "NVDA",
                           "side": "buy", "quantity": 10.0, "order_type": "market",
                           "initial_state": "created", "queued_moo": False},
                 producer="execution", subject=coid)
    append_transition(store, did, "submitted", actor="execution", reason="crash next",
                      recorded_at=clock())
    report = engine.recover()
    assert report["matched"] == [coid]
    assert current_state(store, did) == "filled"
    assert fake.submit_count == 1  # reconciled, not resubmitted


def test_gate2_fallback_match_and_operator_confirm(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    fake.rejects_duplicates = False  # gate-2-fail world: client ids not echoed
    did = make_approved(store, config, clock)
    coid = derive_client_order_id(did, 1)
    # broker holds a resting order under its own id, not ours
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=10.0,
                                   order_type="marketable_limit", limit_price=90.0,
                                   client_order_id="broker-side-1"))
    store.append("order", {"client_order_id": coid, "decision_id": did, "ticker": "NVDA",
                           "side": "buy", "quantity": 10.0, "order_type": "market",
                           "initial_state": "created", "queued_moo": False},
                 producer="execution", subject=coid)
    append_transition(store, did, "submitted", actor="execution", reason="crash next",
                      recorded_at=clock())
    report = engine.recover()
    assert report["matched"] == [coid]  # unique (ticker, side, qty) match adopted
    assert current_state(store, did) == "accepted"
    assert fake.submit_count == 1

    # ambiguous: two identical broker orders -> operator must confirm
    did2 = make_approved(store, config, clock, ticker="AMD", ref=120.0)
    coid2 = derive_client_order_id(did2, 1)
    for i in (1, 2):
        fake.submit_order(OrderRequest(ticker="AMD", side="buy", quantity=5.0,
                                       order_type="marketable_limit", limit_price=110.0,
                                       client_order_id=f"amb-{i}"))
    store.append("order", {"client_order_id": coid2, "decision_id": did2, "ticker": "AMD",
                           "side": "buy", "quantity": 5.0, "order_type": "market",
                           "initial_state": "created", "queued_moo": False},
                 producer="execution", subject=coid2)
    append_transition(store, did2, "submitted", actor="execution", reason="crash next",
                      recorded_at=clock())
    report = engine.recover()
    assert report["ambiguous"] == [coid2]
    assert "AMD" in engine.blocked_tickers
    confirmations = []

    def confirm(payload, candidates):
        confirmations.append(payload["client_order_id"])
        return candidates[0].broker_order_id

    engine._operator_confirm = confirm
    report = engine.recover()
    assert report["matched"] == [coid2] and confirmations == [coid2]
    assert "AMD" not in engine.blocked_tickers
    assert fake.submit_count == 3  # nothing resubmitted by reconciliation


def test_gateway_loss_mid_submit_unknown_blocks_entries(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    engine.queue_decision(did)
    fake.drop_connection()

    def refuse():
        raise BrokerError("gateway down")

    fake.connect = refuse  # reconnect fails while the daemon is down
    assert engine.drain() == ["unknown"]
    assert current_state(store, did) == "unknown"
    assert "NVDA" in engine.blocked_tickers
    assert alerts and "status unclear" in alerts[0]
    # entries for the ticker are blocked; the order is never blindly resubmitted
    did2 = make_approved(store, config, clock)
    engine.queue_decision(did2)
    assert engine.drain() == ["blocked_unknown"]
    assert fake.submit_count == 0
    # gateway returns: reconciliation finds no broker order -> orphan, unblock
    del fake.connect
    report = engine.recover()
    assert report["orphans"] == [derive_client_order_id(did, 1)]
    assert "NVDA" not in engine.blocked_tickers
    engine.queue_decision(did2)
    assert engine.drain() == ["filled"]


def test_partial_fill_cancel_remainder_after_grace(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock, order_type="marketable_limit", limit_price=90.0)
    engine.queue_decision(did)
    assert engine.drain() == ["accepted"]  # buy limit 90 < ask 100: rests
    coid = derive_client_order_id(did, 1)
    fake.inject_partial_fill(coid, 4.0)
    engine.poll_orders()
    assert current_state(store, did) == "partially_filled"
    order = store.latest("order", subject=coid)
    transitions = store.query(type="order_transition", subject=order.id)
    partial = [t for t in transitions if t.payload["to_state"] == "partially_filled"][0]
    assert partial.payload["filled_qty"] == 4.0
    assert partial.payload["remaining_qty"] == 6.0
    clock.advance(59)
    engine.poll_orders()
    assert current_state(store, did) == "partially_filled"  # grace not elapsed
    clock.advance(2)
    engine.poll_orders()
    assert current_state(store, did) == "abandoned"  # remainder cancelled by policy
    assert portfolio.refresh().positions[0].quantity == 4.0  # broker-authoritative


def test_marketable_limit_expiry(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock, order_type="marketable_limit", limit_price=90.0)
    engine.queue_decision(did)
    assert engine.drain() == ["accepted"]
    clock.advance(301)
    engine.poll_orders()
    assert current_state(store, did) == "expired"
    coid = derive_client_order_id(did, 1)
    assert fake.get_order_status(coid).state == "cancelled"


def test_ttl_expiry_and_overnight_grace(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    old = make_approved(store, config, clock,
                        approved_at=clock() - timedelta(seconds=1801))
    engine.queue_decision(old)
    assert engine.drain() == ["expired"]
    assert fake.submit_count == 0
    # overnight approval (03:00 ET): valid until next open 09:30 + 300s grace
    overnight = make_approved(store, config, clock,
                              approved_at=datetime(2026, 11, 16, 3, 0, tzinfo=ET))
    clock.t = datetime(2026, 11, 16, 9, 40, tzinfo=ET)  # past grace
    portfolio.refresh()
    engine.queue_decision(overnight)
    assert engine.drain() == ["expired"]
    fresh = make_approved(store, config, clock,
                          approved_at=datetime(2026, 11, 16, 3, 0, tzinfo=ET))
    clock.t = datetime(2026, 11, 16, 9, 32, tzinfo=ET)  # within grace, session open
    portfolio.refresh()
    engine.queue_decision(fresh)
    assert engine.drain() == ["filled"]


def test_adverse_move_abandons_not_force_fits(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock, ref=100.0)
    fake.set_price("NVDA", 103.0)  # +3% > 1.5% max adverse move
    portfolio.refresh()
    engine.queue_decision(did)
    assert engine.drain() == ["adverse_move"]
    assert current_state(store, did) == "abandoned"
    assert fake.submit_count == 0


def test_state_version_drift_rederives_target(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock, target=0.10)
    fake._cash = 9000.0  # equity 9000 now: 10% target = 9 shares, not 10
    portfolio.refresh()
    engine.queue_decision(did)
    assert engine.drain() == ["filled"]
    assert portfolio.refresh().positions[0].quantity == 9.0


def test_outside_session_exit_queues_moo(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=5.0,
                                   order_type="market", client_order_id="seed"))
    clock.t = datetime(2026, 11, 16, 3, 0, tzinfo=ET)  # pre-market
    portfolio.refresh()
    engine.author_exit("NVDA", 5.0, priority="risk", reason="sustained severity")
    assert engine.drain() == ["queued_moo"]
    assert fake.submit_count == 1  # only the seed position buy
    moo_order = [r for r in store.query(type="order") if r.payload.get("queued_moo")][0]
    assert moo_order.payload["side"] == "sell"
    clock.t = datetime(2026, 11, 16, 10, 0, tzinfo=ET)
    portfolio.refresh()
    assert engine.submit_moo_exits() == ["filled"]
    assert portfolio.refresh().positions == ()


def test_risk_exit_survives_stale_data(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=5.0,
                                   order_type="market", client_order_id="seed"))
    portfolio.refresh()
    clock.advance(120)  # snapshot stale; no refresh
    engine.author_exit("NVDA", 5.0, priority="risk", reason="hard event")
    assert engine.drain() == ["queued_moo"]  # queued, never abandoned
    assert engine.submit_moo_exits() == []  # still stale: waits
    portfolio.refresh()
    assert engine.submit_moo_exits() == ["filled"]


def test_gate_priority_flatten_risk_entry(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    for ticker, qty, price in (("AMD", 5.0, 120.0), ("GOOGL", 4.0, 170.0)):
        fake.submit_order(OrderRequest(ticker=ticker, side="buy", quantity=qty,
                                       order_type="market", client_order_id=f"seed-{ticker}"))
    portfolio.refresh()
    entry = make_approved(store, config, clock)
    engine.queue_decision(entry, priority="entry")
    engine.author_exit("AMD", 5.0, priority="risk", reason="reduce")
    engine.author_exit("GOOGL", 4.0, priority="flatten", reason="operator flatten")
    outcomes = engine.drain()
    assert outcomes == ["filled", "filled", "filled"]
    submitted = [o["req"].ticker for o in fake._orders.values()]
    assert submitted[-3:] == ["GOOGL", "AMD", "NVDA"]  # flatten > risk > entry


def test_moo_exit_survives_restart(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=5.0,
                                   order_type="market", client_order_id="seed"))
    clock.t = datetime(2026, 11, 16, 3, 0, tzinfo=ET)  # pre-market
    portfolio.refresh()
    did = engine.author_exit("NVDA", 5.0, priority="risk", reason="hard event")
    assert engine.drain() == ["queued_moo"]
    # restart: brand-new engine on the same store and broker
    clock.t = datetime(2026, 11, 16, 10, 0, tzinfo=ET)
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    engine2 = ExecutionEngine(store, session, portfolio, validator, MarketCalendar(),
                              config, now=clock, alert=alerts.append)
    portfolio.refresh()
    engine2.recover()
    engine2.recover()  # repeated recovery must not duplicate the queued exit
    assert engine2.submit_moo_exits() == ["filled"]
    assert current_state(store, did) == "filled"
    assert portfolio.refresh().positions == ()
    assert fake.submit_count == 2  # seed buy + the one MOO sell, never resubmitted
    moo_orders = [r for r in store.query(type="order") if r.payload.get("queued_moo")]
    assert len(moo_orders) == 1
    transitions = store.query(type="order_transition", subject=moo_orders[0].id)
    assert transitions[0].payload["to_state"] == "filled"


def test_unknown_decision_reconciles_to_filled(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    engine.queue_decision(did)
    fake.drop_connection()

    def refuse():
        raise BrokerError("gateway down")

    fake.connect = refuse
    assert engine.drain() == ["unknown"]
    assert current_state(store, did) == "unknown"
    del fake.connect
    fake.connect()
    # the broker actually filled the order before the response was lost
    coid = derive_client_order_id(did, 1)
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=10.0,
                                   order_type="market", client_order_id=coid))
    report = engine.recover()
    assert report["matched"] == [coid]
    assert current_state(store, did) == "filled"
    assert "NVDA" not in engine.blocked_tickers


def test_gate2_unique_fallback_unblocks_ticker(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    fake.rejects_duplicates = False  # gate-2-fail world: client ids not echoed
    did = make_approved(store, config, clock)
    coid = derive_client_order_id(did, 1)
    # broker holds a resting order under its own id, not our coid
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=10.0,
                                   order_type="marketable_limit", limit_price=90.0,
                                   client_order_id="broker-side-1"))
    store.append("order", {"client_order_id": coid, "decision_id": did, "ticker": "NVDA",
                           "side": "buy", "quantity": 10.0, "order_type": "market",
                           "initial_state": "created", "queued_moo": False},
                 producer="execution", subject=coid)
    append_transition(store, did, "submitted", actor="execution", reason="crash next",
                      recorded_at=clock())
    engine._blocked_tickers.add("NVDA")
    report = engine.recover()
    assert report["matched"] == [coid]
    assert current_state(store, did) == "accepted"
    assert "NVDA" not in engine.blocked_tickers
    did2 = make_approved(store, config, clock)
    engine.queue_decision(did2)
    assert engine.drain() == ["filled"]


def test_partial_fill_avg_price_is_vwap(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock, order_type="marketable_limit", limit_price=90.0)
    engine.queue_decision(did)
    assert engine.drain() == ["accepted"]
    coid = derive_client_order_id(did, 1)
    fake.inject_partial_fill(coid, 4.0)  # 4 @ 100
    fake.set_price("NVDA", 110.0)
    status = fake.inject_partial_fill(coid, 3.0)  # 3 @ 110
    assert status.filled_qty == 7.0
    assert status.avg_fill_price == pytest.approx((4 * 100.0 + 3 * 110.0) / 7)


def test_poll_vanished_order_mirrors_decision_unknown(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock, order_type="marketable_limit", limit_price=90.0)
    engine.queue_decision(did)
    assert engine.drain() == ["accepted"]
    fake._orders.clear()  # broker forgets the order
    engine.poll_orders()
    coid = derive_client_order_id(did, 1)
    order = store.latest("order", subject=coid)
    transitions = store.query(type="order_transition", subject=order.id)
    assert transitions[0].payload["to_state"] == "unknown"
    assert current_state(store, did) == "unknown"
    assert "NVDA" in engine.blocked_tickers

def test_recovery_unknown_order_with_pending_broker_ack_stays_unknown(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    engine.queue_decision(did)
    fake.drop_connection()

    def refuse():
        raise BrokerError("gateway down")

    fake.connect = refuse
    assert engine.drain() == ["unknown"]
    del fake.connect
    fake.connect()
    # broker actually holds the order, pending ack ("submitted" — live client
    # maps SUBMITTED/WAITING_SUBMIT there); unknown->submitted is illegal
    coid = derive_client_order_id(did, 1)
    fake.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=10.0,
                                   order_type="marketable_limit", limit_price=90.0,
                                   client_order_id=coid))
    fake._find_by_client(coid)["state"] = "submitted"
    engine.recover()  # must not crash the recovery gate
    order = store.latest("order", subject=coid)
    assert engine._order_state(order.id) == "unknown"
    assert "NVDA" in engine.blocked_tickers
    assert current_state(store, did) == "unknown"


def test_poll_skips_created_orders(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    coid = derive_client_order_id(did, 1)
    oid = store.append("order", {"client_order_id": coid, "decision_id": did,
                                 "ticker": "NVDA", "side": "buy", "quantity": 10.0,
                                 "order_type": "market", "initial_state": "created",
                                 "queued_moo": False},
                       producer="execution", subject=coid)
    engine.poll_orders()  # crash-window order: created->unknown would be illegal
    assert engine._order_state(oid) == "created"


def test_moo_submit_skips_stale_item_without_dropping_rest(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    for ticker, qty in (("NVDA", 5.0), ("AMD", 4.0)):
        fake.submit_order(OrderRequest(ticker=ticker, side="buy", quantity=qty,
                                       order_type="market", client_order_id=f"seed-{ticker}"))
    clock.t = datetime(2026, 11, 16, 3, 0, tzinfo=ET)  # pre-market
    portfolio.refresh()
    stale = engine.author_exit("NVDA", 5.0, priority="risk", reason="risk close")
    valid = engine.author_exit("AMD", 4.0, priority="risk", reason="risk close")
    assert engine.drain() == ["queued_moo", "queued_moo"]
    append_transition(store, stale, "abandoned", actor="operator",
                      reason="legacy kill abandoned a queued exit", recorded_at=clock())
    clock.t = datetime(2026, 11, 16, 10, 0, tzinfo=ET)
    portfolio.refresh()
    assert engine.submit_moo_exits() == ["filled"]  # no SchemaError; queue survives
    assert current_state(store, valid) == "filled"
    assert engine._moo_queue == []
    assert {p.ticker for p in portfolio.refresh().positions} == {"NVDA"}


def test_cancel_pending_entries_abandons_approved_decisions(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    did = make_approved(store, config, clock)
    engine.queue_decision(did, priority="entry")
    assert engine.cancel_pending_entries() == [did]
    assert current_state(store, did) == "abandoned"
    assert fake.submit_count == 0
    assert alerts and "dropped" in alerts[0]


def test_drain_reports_activity(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    calls = []
    engine.on_activity = lambda: calls.append(1)
    engine.queue_decision(make_approved(store, config, clock))
    assert engine.drain() == ["filled"]
    assert calls == [1]


def test_stale_sell_queues_moo_not_abandoned(env):
    # R1 (§9.4): a proposal-derived sell with no preset quantity must be sized
    # from the last known state and queued when stale — never abandoned
    store, clock, config, fake, session, portfolio, engine, alerts = env
    engine.queue_decision(make_approved(store, config, clock))
    engine.drain()  # establish an NVDA position
    portfolio.refresh()
    did = create_decision(store, producer="orchestrator", trigger={"kind": "test"},
                          config_snapshot=config.as_dict(), evidence_ids=[], ticker="NVDA")
    store.append("proposal", {"action": "sell", "ticker": "NVDA", "target_weight": 0.0,
                              "thesis": "t", "thesis_evidence_ids": [], "invalidation": "i",
                              "horizon": "h", "confidence": 0.7, "cited_evidence_ids": [],
                              "reference_price": 100.0}, producer="orchestrator", subject=did)
    for state in ("validated", "risk_checked", "approved"):
        append_transition(store, did, state, actor="o", reason="t", recorded_at=clock())
    engine.queue_decision(did, priority="risk")  # side/quantity unset
    clock.advance(120)  # snapshot goes stale (no refresh)
    assert engine.drain() == ["queued_moo"]
    assert current_state(store, did) == "approved"  # exit kept, not abandoned
    portfolio.refresh()
    assert engine.submit_moo_exits() == ["filled"]
    assert current_state(store, did) == "filled"


def _lose_gateway(fake):
    fake.drop_connection()

    def refuse():
        raise BrokerError("gateway down")

    fake.connect = refuse


def test_gateway_loss_reports_a_reconciliation_anomaly(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    seen = []
    engine.on_reconciliation_anomaly = lambda t, r: seen.append((t, r))
    did = make_approved(store, config, clock)
    engine.queue_decision(did)
    _lose_gateway(fake)
    assert engine.drain() == ["unknown"]
    assert seen and seen[0][0] == "NVDA"
    assert "unknown" in seen[0][1]
    assert "NVDA" in engine.blocked_tickers


def test_unwired_anomaly_hook_keeps_the_alert_path(env):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    assert engine.on_reconciliation_anomaly is None
    did = make_approved(store, config, clock)
    engine.queue_decision(did)
    _lose_gateway(fake)
    assert engine.drain() == ["unknown"]
    assert alerts and "status unclear" in alerts[0]


def test_duplicate_with_unfindable_prior_order_reports_anomaly(env, monkeypatch):
    store, clock, config, fake, session, portfolio, engine, alerts = env
    seen = []
    engine.on_reconciliation_anomaly = lambda t, r: seen.append((t, r))
    did = make_approved(store, config, clock)
    engine.queue_decision(did)

    def duplicate(*a, **kw):
        raise BrokerError("duplicate client order id")

    def missing(*a, **kw):
        raise BrokerError("not found")

    monkeypatch.setattr(fake, "submit_order", duplicate)
    monkeypatch.setattr(engine._session, "get_order_status", missing)
    assert engine.drain() == ["unknown"]
    assert seen and seen[0][0] == "NVDA"
    assert "prior order not found" in seen[0][1]

