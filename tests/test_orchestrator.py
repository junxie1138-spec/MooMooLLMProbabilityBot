"""S12 tests: full cycle with stub agents, critic-revision-once, budget
transitions, decision reconstruction from config snapshot, thesis lifecycle (§7/§8/§11/§12)."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import NotConnectedError, OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, parse_utc
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.execution import ExecutionEngine, PRIORITY_RANK
from moomoo_bot.interpret import AgentError, BudgetLedger, QcaClient
from moomoo_bot.orchestrator import Orchestrator, horizon_review_deadline
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.store.decision_log import append_transition, current_state
from moomoo_bot.store.schemas import TERMINAL_DECISION_STATES, SchemaError
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.triggers import CycleInput, TriggerEngine
from moomoo_bot.validation import ProposalValidator


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_config(**over):
    values = {
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]},
        "risk": {"max_position_pct": 0.25, "max_factor_pct": 0.40, "factor_groups": {},
                 "min_trade_notional": 50, "daily_loss_stop_pct": 0.03, "max_drawdown_pct": 0.10,
                 "half_life_hours": {"news": 6, "structural": 24}, "risk_single_cap": 0.6},
        "state": {"state_stale_seconds": 60},
        "trading": {"fractional_shares": "auto"},
        "market": {"allow_extended_hours": False},
        "budgets": {"daily_token_budget": 2000000, "monthly_token_budget": 30000000,
                    "per_cycle_token_budget": 150000, "governor_demote_fraction": 0.8,
                    "agent_retries": 2, "schema_repairs": 1, "critic_revisions": 1,
                    "agent_timeout_seconds": 180},
        "agents": {"technical_view": {"enabled": False},
                   "critic": {"scope": "exposure_changing", "revise_min_severity": 0.6}},
        "reviews": {"schedule_et": ["08:00", "12:30", "15:30"]},
        "execution": {"decision_ttl_seconds": 1800, "overnight_ttl_grace_seconds": 300,
                      "max_adverse_move_pct": 0.015, "order_timeout_seconds": 300,
                      "partial_fill_policy": "cancel_remainder", "partial_fill_grace_seconds": 60},
    }
    for dotted, val in over.items():
        node = values
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
    return ConfigSnapshot(values)


def proposal(iid, action="buy", target=0.10, **over):
    return {"action": action, "ticker": "NVDA", "target_weight": target,
            "thesis": "datacenter demand strong", "thesis_evidence_ids": [iid],
            "invalidation": "demand collapses", "horizon": "weeks", "confidence": 0.7,
            "cited_evidence_ids": [iid], "reference_price": 100.0, **over}


class CycleTransport:
    def __init__(self, prop, revised=None, critic=None, fail_role=None, fail_task=None,
                 repair=None):
        self.calls = []
        self.contexts = []
        self.prop = prop
        self.revised = revised
        self.critic = critic if critic is not None else {
            "summary": "check demand", "failure_modes": [], "contradictory_evidence": [],
            "missing_assumptions": [], "evidence_gaps": [], "missing_evidence_queries": [],
            "severity": 0.7, "recommend_revision": True, "evidence_ids": []}
        self.fail_role = fail_role
        self.fail_task = fail_task
        self.repair = repair

    def dispatch(self, role, task, context, timeout):
        self.calls.append((role, task))
        self.contexts.append((role, task, deepcopy(context)))
        if self.fail_role == role or self.fail_task == task:
            raise AgentError(f"{task} unavailable")
        if task == "analyze":
            examples = json.loads((Path(__file__).parent / "fixtures" / "agent-role-examples.json")
                                  .read_text(encoding="utf-8"))
            report = examples[role]
            report["ticker"] = context["ticker"]
            supplied_id = context["evidence"][0]["id"]
            for source_id in ("e1", "f1"):
                report = json.loads(json.dumps(report).replace(f'"{source_id}"', f'"{supplied_id}"'))
            return report, 50
        if task == "propose":
            return self.prop, 100
        if task == "critique":
            return self.critic, 80
        if task == "revise":
            return (self.revised if self.revised is not None else self.prop), 100
        if task == "repair":
            return (self.repair if self.repair is not None else self.prop), 100
        return {}, 10


def seed_evidence(store, clock):
    sid = store.append("feed_item", {"source": "news", "tickers": ["NVDA"],
                                     "title": "NVDA earnings", "text": "NVDA beat revenue estimates.",
                                     "normalized": "NVDA beat revenue estimates.",
                                     "event_type": "earnings", "is_official": False},
                       producer="test", subject="k1", recorded_at=clock() - timedelta(seconds=60))
    iid = store.append("interpretation", {"ticker": "NVDA", "relevant": True, "sentiment": "bullish",
                                          "category": "earnings", "thesis_impact": "supports",
                                          "importance": 0.8, "supporting_evidence": [], "uncertainty": 0.2,
                                          "abstain": False, "reasoning_summary": "strong",
                                          "source_item_id": sid, "source": "news", "token_usage": 100},
                       producer="test", subject=sid, recorded_at=clock() - timedelta(seconds=30))
    return sid, iid


PRICES = {"NVDA": 100.0, "AMD": 120.0, "GOOGL": 170.0, "MU": 90.0, "TSLA": 240.0}


def seed_position(e, ticker="NVDA", qty=5.0):
    e["fake"].submit_order(OrderRequest(ticker=ticker, side="buy", quantity=qty,
                                        order_type="market", client_order_id=f"seed-{ticker}"))
    e["portfolio"].refresh()


@pytest.fixture
def env():
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    config = make_config()
    fake = FakeBroker(cash=100000.0)
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (1000, 30.0),
                                                           "quote": (1000, 30.0)}),
                            backoff_seconds=[0], sleep=lambda s: None)
    session.connect()
    portfolio = PortfolioState(session, store, tickers=config.get("universe.tickers"),
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    alerts = []
    engine = ExecutionEngine(store, session, portfolio, validator, MarketCalendar(),
                             config, now=clock, alert=alerts.append)
    engine.recover()
    triggers = TriggerEngine(store, config, MarketCalendar(), now=clock)
    sid, iid = seed_evidence(store, clock)
    ledger = BudgetLedger(config, now=clock)
    transport = CycleTransport(proposal(iid))
    client = QcaClient(transport, ledger)
    orch = Orchestrator(store, config, client, portfolio, validator, engine, MarketCalendar(),
                        trigger_engine=triggers, now=clock, alert=alerts.append)
    cycle = CycleInput(cycle_id="c1", ticker="NVDA", lane="fast",
                       interpretation_ids=[iid], source_item_ids=[sid],
                       triggers=[{"kind": "interpretation", "priority": 0.8}])
    yield dict(store=store, clock=clock, config=config, fake=fake, portfolio=portfolio,
               engine=engine, triggers=triggers, orch=orch, client=client, transport=transport,
               ledger=ledger, cycle=cycle, sid=sid, iid=iid, alerts=alerts, validator=validator)
    store.close()


def test_full_cycle_to_approved_and_filled(env):
    e = env
    e["orch"].run(e["cycle"])
    e["engine"].drain()
    decisions = e["store"].query(type="decision", limit=100)
    assert len(decisions) == 1
    did = decisions[0].id
    assert current_state(e["store"], did) == "filled"
    assert e["store"].latest("proposal", subject=did) is not None
    assert e["fake"].submit_count == 1
    # critic ran (exposure-changing) → criticized + revised transitions present
    states = [t.payload["to_state"] for t in e["store"].query(type="decision_transition", subject=did, limit=100)]
    assert "criticized" in states and "revised" in states and "approved" in states
    # thesis recorded
    assert e["store"].latest("thesis", subject="NVDA") is not None


def test_config_snapshot_embedded(env):
    e = env
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    snap = e["store"].get(did).payload["config_snapshot"]
    assert snap["hash"] == e["config"].hash
    assert snap["values"]["risk"]["max_position_pct"] == 0.25


def test_critic_revision_once_enforced(env):
    e = env
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    # a second critic pass is an illegal transition (budget enforced by the store)
    with pytest.raises(SchemaError):
        append_transition(e["store"], did, "criticized", actor="critic", reason="again")


def test_hold_terminates_abandoned(env):
    e = env
    e["transport"].prop = proposal(e["iid"], action="hold", target=0.0)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert e["fake"].submit_count == 0


def test_research_agent_failure_abstains(env):
    e = env
    e["transport"].fail_role = "research_decision"
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert e["fake"].submit_count == 0


def test_invalid_proposal_one_repair_then_abstain(env):
    e = env
    bad = proposal(e["iid"], target=0.99)  # exceeds max_position_pct → schema invalid
    e["transport"].prop = bad
    e["transport"].repair = bad  # repair still invalid → abstain
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "repair") in e["transport"].calls
    assert e["fake"].submit_count == 0


def test_budget_exhausted_no_new_cycle(env):
    e = env
    e["ledger"].debit(2000000)  # 100% of daily budget
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert e["fake"].submit_count == 0
    assert ("research_decision", "propose") not in e["transport"].calls


def test_budget_exhausted_still_handles_safety_critical_cycle(env):
    e = env
    e["ledger"].debit(2000000)  # 100% of daily budget
    cycle = CycleInput(cycle_id="c-safety", ticker="NVDA", lane="fast",
                       interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                       triggers=[{"kind": "hard_event", "event_type": "halt",
                                  "safety_critical": True}])
    e["orch"].run(cycle)
    did = e["store"].query(type="decision", limit=1)[0].id
    reasons = [t.payload.get("reason", "") for t in
               e["store"].query(type="decision_transition", subject=did, limit=100)]
    # the governor's blanket drop must not swallow a halt: the cycle is attempted
    assert not any("no new cycles" in r for r in reasons)
    assert e["triggers"].demote_fast_lane is True  # demotion still armed for news


def test_governor_demotes_at_80_percent(env):
    e = env
    e["ledger"].debit(int(2000000 * 0.8))
    gov = e["orch"].governor()
    assert gov["demote"] and gov["critic_large_only"] and gov["fanout_cap"] == 1
    assert gov["allow_new"]  # 80% still allows cycles
    # small proposal (target 0.10 < half max 0.125) skips critic under demotion
    e["orch"].run(e["cycle"])
    assert e["triggers"].demote_fast_lane is True
    assert ("critic", "critique") not in e["transport"].calls


def test_contradicting_interpretation_invalidates_thesis(env):
    e = env
    # establish an active thesis first
    e["orch"].run(e["cycle"])
    assert e["store"].latest("thesis", subject="NVDA").payload["status"] == "active"
    # a new contradicting interpretation arrives in a later cycle
    cid = e["store"].append("interpretation", {"ticker": "NVDA", "relevant": True,
                                               "sentiment": "bearish", "category": "earnings",
                                               "thesis_impact": "contradicts", "importance": 0.9,
                                               "supporting_evidence": [], "uncertainty": 0.1,
                                               "abstain": False, "reasoning_summary": "demand fading",
                                               "source_item_id": e["sid"], "source": "news"},
                            producer="test", subject=e["sid"], recorded_at=e["clock"]())
    cycle2 = CycleInput(cycle_id="c2", ticker="NVDA", lane="fast",
                        interpretation_ids=[cid], source_item_ids=[e["sid"]], triggers=[])
    e["transport"].prop = proposal(cid, action="hold", target=0.0)
    e["orch"].run(cycle2)
    assert e["store"].latest("thesis", subject="NVDA").payload["status"] == "invalidated"


def test_scheduled_reviews_enqueue_cycles(env):
    e = env
    seed_position(e)  # reviews re-check open positions (§11)
    e["clock"].t = datetime(2026, 11, 16, 12, 30, tzinfo=ET)  # midday review due
    due = e["orch"].scheduled_reviews_due()
    assert any(d["schedule_et"].startswith("2026-11-16T12:30") for d in due)
    queued = e["triggers"].dequeue()
    assert queued is not None
    assert queued.ticker == "NVDA"
    assert queued.triggers[0]["kind"] == "scheduled_review"
    assert "resolved_utc" in queued.triggers[0]
    # same schedule does not fire twice the same day
    assert e["orch"].scheduled_reviews_due() == [] or all(
        not d["schedule_et"].startswith("2026-11-16T12:30") for d in e["orch"].scheduled_reviews_due())


def test_scheduled_reviews_skip_non_trading_days(env):
    e = env
    seed_position(e)
    e["clock"].t = datetime(2026, 11, 14, 12, 30, tzinfo=ET)  # Saturday
    assert e["orch"].scheduled_reviews_due() == []
    e["clock"].t = datetime(2026, 11, 26, 12, 30, tzinfo=ET)  # Thanksgiving
    assert e["orch"].scheduled_reviews_due() == []
    assert e["triggers"].dequeue() is None


def test_scheduled_reviews_no_positions_no_cycles(env):
    e = env
    e["clock"].t = datetime(2026, 11, 16, 12, 30, tzinfo=ET)
    assert e["orch"].scheduled_reviews_due() == []
    assert e["triggers"].dequeue() is None


def test_scheduled_review_dedup_survives_restart(env):
    e = env
    seed_position(e)
    e["clock"].t = datetime(2026, 11, 16, 12, 31, tzinfo=ET)
    assert e["orch"].scheduled_reviews_due()  # 08:00 + 12:30 both due
    cycle = e["triggers"].dequeue()
    assert cycle is not None
    e["orch"].run(cycle)  # decision records the scheduled_review trigger
    restarted = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                             e["validator"], e["engine"], MarketCalendar(),
                             trigger_engine=e["triggers"], now=e["clock"],
                             alert=e["alerts"].append)
    # fired-at state comes from the decision log, not just process memory
    assert restarted.scheduled_reviews_due() == []
    assert e["triggers"].dequeue() is None


def test_horizon_review_deadline_buckets(env):
    e = env
    config = make_config()
    now = e["clock"]()
    assert horizon_review_deadline("a few hours", now, config) == now + timedelta(hours=4)
    assert horizon_review_deadline("2-5 trading days", now, config) == now + timedelta(days=3)
    assert horizon_review_deadline("weeks", now, config) == now + timedelta(days=14)
    assert horizon_review_deadline("sometime", now, config) == now + timedelta(days=3)
    assert horizon_review_deadline("", now, config) is None


def test_thesis_stores_horizon_review_deadline(env):
    e = env
    e["orch"].run(e["cycle"])
    thesis = e["store"].latest("thesis", subject="NVDA")
    assert thesis.payload["horizon"] == "weeks"
    assert parse_utc(thesis.payload["review_by"]) == e["clock"]() + timedelta(days=14)


def test_horizon_review_fires_once_and_hold_renews(env):
    e = env
    seed_position(e)
    e["orch"].run(e["cycle"])
    review_by = parse_utc(e["store"].latest("thesis", subject="NVDA").payload["review_by"])
    e["clock"].t = review_by + timedelta(seconds=1)
    due = e["orch"].horizon_reviews_due()
    assert [d["ticker"] for d in due] == ["NVDA"]
    assert e["orch"].horizon_reviews_due() == []  # one review per thesis
    cycle = e["triggers"].dequeue()
    assert cycle is not None and cycle.triggers[0]["kind"] == "horizon_review"
    e["transport"].prop = proposal(e["iid"], action="hold", target=0.10, horizon="days")
    e["orch"].run(cycle)  # an explicit hold renews the thesis deadline
    renewed = e["store"].latest("thesis", subject="NVDA")
    assert renewed.payload["status"] == "active"
    assert renewed.payload["horizon"] == "days"
    assert parse_utc(renewed.payload["review_by"]) == e["clock"]() + timedelta(days=3)


def test_horizon_review_bypasses_research_cooldown(env):
    e = env
    now = e["clock"]()
    e["orch"]._research_seen["NVDA"] = (now, frozenset())
    cycle = CycleInput(cycle_id="c-hz", ticker="NVDA", lane="slow",
                       interpretation_ids=[], source_item_ids=[],
                       triggers=[{"kind": "horizon_review"}])
    assert e["orch"]._cooldown_reason(cycle, now, 900.0, False) is None


def test_revision_failure_abandons_from_criticized(env):
    e = env
    e["transport"].fail_task = "revise"
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" in states and "validated" not in states
    assert any("revision failed" in a for a in e["alerts"])
    assert e["fake"].submit_count == 0


@pytest.mark.parametrize("bad", [None, ["not", "an", "object"], "just text"])
def test_non_dict_proposal_never_crashes(env, bad):
    e = env
    e["transport"].prop = bad
    e["transport"].repair = bad
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "repair") in e["transport"].calls
    assert e["fake"].submit_count == 0


def test_non_dict_proposal_repaired_to_good(env):
    e = env
    e["transport"].prop = None
    e["transport"].repair = proposal(e["iid"])
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"
    assert e["store"].latest("proposal", subject=did).payload["ticker"] == "NVDA"


def test_critic_non_dict_skipped(env):
    e = env
    e["transport"].critic = ["findings", "as", "a", "list"]
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" not in states


def critic_findings(*, severity=0.0, recommend_revision=False, contradictory_evidence=None,
                    summary="ok"):
    return {"summary": summary, "failure_modes": [],
            "contradictory_evidence": contradictory_evidence or [],
            "missing_assumptions": [], "evidence_gaps": [], "missing_evidence_queries": [],
            "severity": severity, "recommend_revision": recommend_revision, "evidence_ids": []}


def test_critic_below_threshold_skips_revision(env):
    e = env
    e["transport"].critic = critic_findings(severity=0.3, summary="minor wording")
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"  # proposal validated as written
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" not in states and "revised" not in states
    assert ("critic", "critique") in e["transport"].calls
    assert ("research_decision", "revise") not in e["transport"].calls
    records = [r.payload for r in e["store"].query(type="extraction", limit=200)]
    # the critique is still auditable even though no revision ran (§12)
    assert any(p.get("task") == "critique" for p in records)
    gate = [p for p in records if p.get("kind") == "critic_gate"]
    assert gate and gate[0]["output"]["revision_warranted"] is False


@pytest.mark.parametrize("min_severity,warranted", [(0.6, True), (0.8, False)])
def test_revision_threshold_comes_from_config(env, min_severity, warranted):
    e = env
    e["orch"] = Orchestrator(
        e["store"], make_config(**{"agents.critic.revise_min_severity": min_severity}),
        e["client"], e["portfolio"], e["validator"], e["engine"], MarketCalendar(),
        trigger_engine=e["triggers"], now=e["clock"], alert=e["alerts"].append)
    e["transport"].critic = critic_findings(severity=0.7)  # flagged by neither boolean path
    e["orch"].run(e["cycle"])
    revised = ("research_decision", "revise") in e["transport"].calls
    assert revised is warranted


@pytest.mark.parametrize("critic", [
    {"recommend_revision": True},  # critic's own contract flag
    {"contradictory_evidence": [{"description": "guidance lowered", "evidence_ids": []}]},
])
def test_revision_forced_by_critic_contract(env, critic):
    e = env
    e["transport"].critic = critic_findings(**critic)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" in states and "revised" in states
    assert ("research_decision", "revise") in e["transport"].calls


def test_run_clears_running_cycle(env):
    e = env
    e["triggers"].request_cycle("NVDA", {"kind": "interpretation", "priority": 0.8})
    cycle = e["triggers"].dequeue()
    assert cycle is not None
    e["transport"].fail_role = "research_decision"  # failure must clear too
    e["orch"].run(cycle)
    assert e["triggers"]._running == {}
    e["triggers"].request_cycle("NVDA", {"kind": "interpretation"})
    assert e["triggers"].dequeue() is not None


def test_ticker_mismatch_repairable_then_abandon(env):
    e = env
    wrong = proposal(e["iid"], ticker="AMD")  # NVDA cycle, AMD proposal
    e["transport"].prop = wrong
    e["transport"].repair = wrong  # repair keeps the wrong ticker
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "repair") in e["transport"].calls
    assert e["fake"].submit_count == 0


def test_ticker_mismatch_repaired_to_cycle_ticker(env):
    e = env
    e["transport"].prop = proposal(e["iid"], ticker="AMD")
    e["transport"].repair = proposal(e["iid"])  # repaired to the cycle ticker
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"
    assert e["store"].latest("proposal", subject=did).payload["ticker"] == "NVDA"


def test_citation_failure_gets_one_repair(env):
    e = env
    bad = proposal(e["iid"])
    bad["cited_evidence_ids"] = ["no-such-id"]
    bad["thesis_evidence_ids"] = ["also-missing"]
    e["transport"].prop = bad
    e["transport"].repair = proposal(e["iid"])  # re-cite from the given evidence
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "approved"
    repairs = [c for c in e["transport"].calls if c == ("research_decision", "repair")]
    assert len(repairs) == 1  # still exactly one repair attempt


def test_critic_scope_large_counts_big_sell(env):
    e = env
    e["orch"] = Orchestrator(e["store"], make_config(**{"agents.critic.scope": "large"}),
                             e["client"], e["portfolio"], e["validator"], e["engine"],
                             MarketCalendar(), trigger_engine=e["triggers"],
                             now=e["clock"], alert=e["alerts"].append)
    seed_position(e, "NVDA", 200.0)  # 20% position; max position 25% -> half is 12.5%
    e["transport"].prop = proposal(e["iid"], action="sell", target=0.0)
    e["transport"].revised = proposal(e["iid"], action="sell", target=0.0)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    states = [t.payload["to_state"] for t in e["store"].query(
        type="decision_transition", subject=did, limit=100)]
    assert "criticized" in states  # 20% de-risking change is large
    # a small change stays below "large" and skips the critic
    e["transport"].calls.clear()
    e["transport"].prop = proposal(e["iid"], target=0.22)
    e["transport"].revised = None
    e["orch"].run(e["cycle"])
    assert ("critic", "critique") not in e["transport"].calls


def test_inflight_config_pinned(env):
    e = env
    config_a = make_config(**{"agents.technical_view.enabled": True})
    config_b = make_config()  # technical_view disabled

    class FlippingConfig:
        def __init__(self):
            self.calls = 0

        def current(self):
            self.calls += 1
            return config_a if self.calls == 1 else config_b

    flipping = FlippingConfig()
    orch = Orchestrator(e["store"], flipping, e["client"], e["portfolio"], e["validator"],
                        e["engine"], MarketCalendar(), trigger_engine=e["triggers"],
                        now=e["clock"], alert=e["alerts"].append)
    orch.run(e["cycle"])
    assert flipping.calls == 1  # one snapshot pins the whole cycle (§12)
    assert ("technical_view", "analyze") in e["transport"].calls
    did = e["store"].query(type="decision", limit=1)[0].id
    assert e["store"].get(did).payload["config_snapshot"]["hash"] == config_a.hash


def test_agent_outputs_and_rejected_proposal_persisted(env):
    e = env
    e["orch"].run(e["cycle"])
    outputs = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("kind") == "agent_output"]
    roles = {p["agent_role"] for p in outputs}
    assert {"news_macro_analyst", "fundamental_analyst", "critic", "research_decision"} <= roles
    critique = [p for p in outputs if p["task"] == "critique"]
    assert critique and critique[0]["output"]["summary"] == "check demand"
    assert all(p["latency_ms"] is not None for p in outputs)
    # rejected proposal is still auditable
    e["transport"].prop = proposal(e["iid"], target=0.99)
    e["transport"].repair = None
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=100)[0].id  # newest first
    assert current_state(e["store"], did) == "abandoned"
    assert e["store"].latest("proposal", subject=did) is not None


def test_cycle_token_usage_recorded(env):
    e = env
    e["orch"].run(e["cycle"])
    usage = [r.payload for r in e["store"].query(type="extraction", limit=200)
             if r.payload.get("kind") == "agent_usage"]
    assert len(usage) == 1
    # analysts 50+50, propose 100, critic 80, revise 100
    assert usage[0]["token_usage"] == 380
    assert usage[0]["per_role"]["critic"] == 80
    assert usage[0]["token_usage"] == e["ledger"].total_spent


def test_per_cycle_budget_abandons(env):
    e = env

    class BigUsage(CycleTransport):
        def dispatch(self, role, task, context, timeout):
            result, _ = super().dispatch(role, task, context, timeout)
            return result, 1_000_000  # one call blows the 150k cycle budget

    big = BigUsage(proposal(e["iid"]))
    e["client"] = QcaClient(big, e["ledger"])
    e["transport"] = big
    e["orch"] = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                             e["validator"], e["engine"], MarketCalendar(),
                             trigger_engine=e["triggers"], now=e["clock"],
                             alert=e["alerts"].append)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "propose") not in e["transport"].calls
    assert any("per-cycle token budget" in a for a in e["alerts"])


def test_critic_and_revision_receive_validated_analysts(env):
    e = env
    e["orch"].run(e["cycle"])
    contexts = {task: context for _, task, context in e["transport"].contexts
                if task in ("propose", "critique", "revise")}
    assert set(contexts) == {"propose", "critique", "revise"}
    assert set(contexts["propose"]["analyst_outputs"]) == {"news_macro_analyst", "fundamental_analyst"}
    assert contexts["propose"]["analyst_outputs"] == contexts["critique"]["analyst_outputs"]
    assert contexts["critique"]["analyst_outputs"] == contexts["revise"]["analyst_outputs"]


@pytest.mark.parametrize("fault", ["shape", "ticker", "extra_field"])
def test_invalid_analyst_is_logged_and_not_used(env, fault):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        raw, tokens = original(role, task, context, timeout)
        if role == "news_macro_analyst" and task == "analyze":
            if fault == "shape":
                raw = []
            elif fault == "ticker":
                raw["ticker"] = "MADE_UP"
            else:
                raw["action"] = "buy"
        return raw, tokens

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    assert "news_macro_analyst" not in context["analyst_outputs"]
    assert "fundamental_analyst" in context["analyst_outputs"]
    output = next(r.payload for r in e["store"].query(type="extraction", limit=200)
                  if r.payload.get("agent_role") == "news_macro_analyst")
    assert output["error"]


def test_unknown_analyst_citations_are_stripped_without_a_repair(env):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        raw, tokens = original(role, task, context, timeout)
        if role == "news_macro_analyst" and task == "analyze":
            raw["material_events"][0]["evidence_ids"] = ["e99"]
        return raw, tokens

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    output = context["analyst_outputs"]["news_macro_analyst"]
    assert output["material_events"][0]["evidence_ids"] == []
    assert ("news_macro_analyst", "repair") not in e["transport"].calls
    dropped = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("kind") == "evidence_ids_dropped"]
    assert dropped and dropped[0]["output"]["dropped_evidence_ids"] == ["e99"]


def test_string_factor_lists_are_coerced_without_a_repair(env):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        raw, tokens = original(role, task, context, timeout)
        if role == "fundamental_analyst" and task == "analyze":
            raw["positive_factors"] = ["datacenter demand"]
        return raw, tokens

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    output = context["analyst_outputs"]["fundamental_analyst"]
    assert output["positive_factors"] == [{"factor": "datacenter demand", "evidence_ids": []}]
    assert ("fundamental_analyst", "repair") not in e["transport"].calls


def test_analyst_schema_failure_gets_one_repair(env):
    e = env
    original = e["transport"].dispatch
    seen = []

    def dispatch(role, task, context, timeout):
        seen.append((role, task))
        if role == "fundamental_analyst" and task == "analyze" \
                and seen.count((role, task)) == 1:
            raw, tokens = original(role, task, context, timeout)
            del raw["confidence"]
            return raw, tokens
        if role == "fundamental_analyst" and task == "repair":
            return original(role, "analyze", context, timeout)
        return original(role, task, context, timeout)

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    assert "fundamental_analyst" in context["analyst_outputs"]
    assert ("fundamental_analyst", "repair") in seen
    invalid = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("kind") == "agent_output_invalid"]
    assert invalid and invalid[0]["agent_role"] == "fundamental_analyst"
    assert "confidence" in invalid[0]["error"]


def test_unrepairable_citations_are_dropped_not_the_analyst(env):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        if role == "fundamental_analyst" and task == "repair":
            raw, tokens = original(role, "analyze", context, timeout)
        else:
            raw, tokens = original(role, task, context, timeout)
        if role == "fundamental_analyst" and task in ("analyze", "repair"):
            raw["positive_factors"][0]["evidence_ids"] = ["e99"]
        return raw, tokens

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    context = next(c for _, task, c in e["transport"].contexts if task == "propose")
    output = context["analyst_outputs"]["fundamental_analyst"]
    assert output["positive_factors"][0]["evidence_ids"] == []
    dropped = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("kind") == "evidence_ids_dropped"]
    assert dropped and dropped[0]["output"]["dropped_evidence_ids"] == ["e99"]


@pytest.mark.parametrize("repair", [False, True])
def test_app_stamps_reference_price_including_repair(env, repair):
    e = env
    e["transport"].prop = proposal(e["iid"], target=0.99 if repair else 0.1,
                                   reference_price=1.0)
    e["transport"].repair = proposal(e["iid"], reference_price=99999.0)
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert e["store"].latest("proposal", subject=did).payload["reference_price"] == 100.0
    assert e["transport"].prop["reference_price"] == 1.0


def test_reference_price_stays_pinned_when_quote_changes(env):
    e = env
    original = e["transport"].dispatch

    def dispatch(role, task, context, timeout):
        result = original(role, task, context, timeout)
        if task == "critique":
            e["fake"].set_price("NVDA", 110.0)
            e["portfolio"].refresh()
        return result

    e["transport"].dispatch = dispatch
    e["orch"].run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert e["store"].latest("proposal", subject=did).payload["reference_price"] == 100.0
    e["engine"].drain()
    assert e["fake"].submit_count == 0


def test_context_supplies_feature_record_id(env):
    e = env
    fid = e["store"].append("feature_snapshot", {"ticker": "NVDA", "momentum": 0.3},
                            producer="test", subject="NVDA")
    context = e["orch"]._builder.build(e["cycle"], e["config"])
    assert context["features_id"] == fid
    assert context["features"]["momentum"] == 0.3


def test_agent_identity_metadata_logged(env):
    e = env
    config = make_config(**{"agents.research_decision.agent_id": "agent_test",
                            "agents.research_decision.agent_version": 3})
    orch = Orchestrator(e["store"], config, e["client"], e["portfolio"], e["validator"],
                        e["engine"], MarketCalendar(), now=e["clock"])
    orch.run(e["cycle"])
    outputs = [r.payload for r in e["store"].query(type="extraction", limit=200)
               if r.payload.get("agent_role") == "research_decision"]
    assert outputs and all(p["agent_id"] == "agent_test" and p["agent_version"] == 3
                           for p in outputs)
    assert e["fake"].submit_count == 0


def test_sell_queued_as_risk_priority(env):
    e = env
    seed_position(e, "NVDA", 10.0)
    e["transport"].prop = proposal(e["iid"], action="sell", target=0.0)
    e["transport"].revised = proposal(e["iid"], action="sell", target=0.0)
    e["orch"].run(e["cycle"])
    pending = e["engine"]._gate._pending
    assert pending and pending[0][0] == PRIORITY_RANK["risk"]


def test_terminal_decision_mid_cycle_aborts_cleanly(env):
    e = env

    class KillDuringPropose(CycleTransport):
        def dispatch(self, role, task, context, timeout):
            if task == "propose":
                for rec in e["store"].query(type="decision"):
                    if current_state(e["store"], rec.id) not in TERMINAL_DECISION_STATES:
                        append_transition(e["store"], rec.id, "abandoned",
                                          actor="operator", reason="operator kill")
            return super().dispatch(role, task, context, timeout)

    killer = KillDuringPropose(proposal(e["iid"]))
    e["client"] = QcaClient(killer, e["ledger"])
    e["transport"] = killer
    e["orch"] = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                             e["validator"], e["engine"], MarketCalendar(),
                             trigger_engine=e["triggers"], now=e["clock"],
                             alert=e["alerts"].append)
    e["triggers"].request_cycle("NVDA", {"kind": "interpretation"})
    cycle = e["triggers"].dequeue()
    e["orch"].run(cycle)  # must not raise SchemaError out of run()
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert e["fake"].submit_count == 0
    assert e["triggers"]._running == {}


def test_dst_gap_schedule_logged_and_alerted(env):
    e = env
    seed_position(e)
    e["orch"]._calendar.is_trading_day = lambda d: True  # force the DST-gap path
    e["config"] = make_config(**{"reviews.schedule_et": ["02:30"]})
    e["orch"] = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                             e["validator"], e["engine"], e["orch"]._calendar,
                             trigger_engine=e["triggers"], now=e["clock"],
                             alert=e["alerts"].append)
    e["clock"].t = datetime(2027, 3, 14, 10, 0, tzinfo=ET)  # 02:30 does not exist
    assert e["orch"].scheduled_reviews_due() == []
    assert any("02:30" in a and "2027-03-14" in a for a in e["alerts"])


def _orch_with_budget(e, **over):
    return Orchestrator(e["store"], make_config(**over), e["client"], e["portfolio"],
                        e["validator"], e["engine"], MarketCalendar(),
                        trigger_engine=e["triggers"], now=e["clock"],
                        alert=e["alerts"].append)


def _halt_cycle(e):
    return CycleInput(cycle_id="c-halt", ticker="NVDA", lane="fast",
                      interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
                      triggers=[{"kind": "hard_event", "event_type": "halt",
                                 "safety_critical": True}])


def test_ordinary_cycle_abandons_when_per_cycle_budget_spent(env):
    e = env
    # analyze(50) + analyze(50) reaches the 100 cap before propose is dispatched
    orch = _orch_with_budget(e, **{"budgets.per_cycle_token_budget": 100,
                                   "budgets.safety_cycle_token_reserve": 1000})
    orch.run(e["cycle"])
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert ("research_decision", "propose") not in e["transport"].calls


def test_safety_cycle_finishes_on_the_reserved_budget(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.per_cycle_token_budget": 100,
                                   "budgets.safety_cycle_token_reserve": 1000})
    orch.run(_halt_cycle(e))
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) != "abandoned"
    assert ("research_decision", "propose") in e["transport"].calls
    assert not any("per-cycle token budget" in a for a in e["alerts"])


def test_safety_reserve_is_bounded_not_an_exemption(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.per_cycle_token_budget": 100,
                                   "budgets.safety_cycle_token_reserve": 0})
    orch.run(_halt_cycle(e))
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    assert any("per-cycle token budget" in a for a in e["alerts"])


# -- repeat-research cooldown --------------------------------------------------


def _cycle_with(e, cycle_id, interp_ids=None):
    return CycleInput(cycle_id=cycle_id, ticker="NVDA", lane="fast",
                      interpretation_ids=interp_ids or [e["iid"]],
                      source_item_ids=[e["sid"]],
                      triggers=[{"kind": "interpretation", "priority": 0.8}])


def test_repeat_cycle_without_new_evidence_skips_research(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.research_cooldown_seconds": 900})
    orch.run(_cycle_with(e, "c-first"))
    assert ("research_decision", "propose") in e["transport"].calls

    e["transport"].calls.clear()
    orch.run(_cycle_with(e, "c-repeat"))
    assert e["transport"].calls == []
    did = e["store"].query(type="decision", limit=1)[0].id
    assert current_state(e["store"], did) == "abandoned"
    reasons = [t.payload.get("reason", "") for t in
               e["store"].query(type="decision_transition", subject=did, limit=100)]
    assert any("research cooldown" in r for r in reasons)

    # new evidence in the cycle bypasses the cooldown
    cid = e["store"].append(
        "interpretation", {"ticker": "NVDA", "relevant": True, "sentiment": "bullish",
                           "category": "earnings", "thesis_impact": "supports",
                           "importance": 0.8, "supporting_evidence": [], "uncertainty": 0.2,
                           "abstain": False, "reasoning_summary": "more detail",
                           "source_item_id": e["sid"], "source": "news"},
        producer="test", subject=e["sid"], recorded_at=e["clock"]())
    orch.run(_cycle_with(e, "c-new-evidence", [e["iid"], cid]))
    assert ("research_decision", "propose") in e["transport"].calls

    # the window expires even with no new evidence
    e["transport"].calls.clear()
    e["clock"].advance(901)
    orch.run(_cycle_with(e, "c-expired"))
    assert ("research_decision", "propose") in e["transport"].calls


def test_risk_reducing_cycle_bypasses_research_cooldown(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.research_cooldown_seconds": 900})
    orch.run(_cycle_with(e, "c-first"))
    e["transport"].calls.clear()
    reduce_cycle = CycleInput(
        cycle_id="c-reduce", ticker="NVDA", lane="slow",
        interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
        triggers=[{"kind": "leaderboard_reduce", "priority": 0.8}])
    orch.run(reduce_cycle)
    assert ("research_decision", "propose") in e["transport"].calls


def test_entry_cycle_bypasses_research_cooldown(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.research_cooldown_seconds": 900})
    orch.run(_cycle_with(e, "c-first"))
    e["transport"].calls.clear()
    entry_cycle = CycleInput(
        cycle_id="c-entry", ticker="NVDA", lane="slow",
        interpretation_ids=[e["iid"]], source_item_ids=[e["sid"]],
        triggers=[{"kind": "leaderboard_entry", "priority": 0.8}])
    orch.run(entry_cycle)
    assert ("research_decision", "propose") in e["transport"].calls


def test_safety_critical_cycle_bypasses_research_cooldown(env):
    e = env
    orch = _orch_with_budget(e, **{"budgets.research_cooldown_seconds": 900})
    orch.run(_cycle_with(e, "c-first"))
    e["transport"].calls.clear()
    orch.run(_halt_cycle(e))
    assert ("research_decision", "propose") in e["transport"].calls


# -- critic skipped when a buy cannot execute ----------------------------------


def test_critic_skipped_outside_regular_session(env):
    e = env
    e["clock"].t = datetime(2026, 11, 16, 17, 0, tzinfo=ET)
    e["portfolio"].refresh()
    e["orch"].run(e["cycle"])
    assert ("research_decision", "propose") in e["transport"].calls
    assert ("critic", "critique") not in e["transport"].calls


def test_critic_still_runs_outside_session_when_extended_hours_enabled(env):
    e = env
    e["clock"].t = datetime(2026, 11, 16, 17, 0, tzinfo=ET)
    e["portfolio"].refresh()
    orch = _orch_with_budget(e, **{"market.allow_extended_hours": True})
    orch.run(e["cycle"])
    assert ("critic", "critique") in e["transport"].calls


def test_critic_skipped_when_entry_gate_blocks(env):
    e = env
    orch = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                        e["validator"], e["engine"], MarketCalendar(),
                        trigger_engine=e["triggers"], now=e["clock"],
                        alert=e["alerts"].append,
                        entry_gate=lambda ticker: "rank 9 is outside the tradeable top 5")
    orch.run(e["cycle"])
    assert ("research_decision", "propose") in e["transport"].calls
    assert ("critic", "critique") not in e["transport"].calls


def test_critic_never_skipped_for_sell_even_when_entry_gate_blocks(env):
    e = env
    seed_position(e, "NVDA", 10.0)
    e["transport"].prop = proposal(e["iid"], action="sell", target=0.0)
    e["transport"].revised = proposal(e["iid"], action="sell", target=0.0)
    orch = Orchestrator(e["store"], e["config"], e["client"], e["portfolio"],
                        e["validator"], e["engine"], MarketCalendar(),
                        trigger_engine=e["triggers"], now=e["clock"],
                        alert=e["alerts"].append,
                        entry_gate=lambda ticker: "rank 9 is outside the tradeable top 5")
    orch.run(e["cycle"])
    assert ("critic", "critique") in e["transport"].calls


def test_stale_snapshot_is_refreshed_so_the_critic_runs(env):
    e = env
    e["clock"].advance(120)  # fixture refreshed at 10:00, stale window is 60s
    e["orch"].run(e["cycle"])
    assert ("research_decision", "propose") in e["transport"].calls
    assert ("critic", "critique") in e["transport"].calls  # agent latency, not a gateway outage


def test_critic_skipped_when_gateway_is_down(env):
    e = env
    e["clock"].advance(120)

    def refuse():
        raise NotConnectedError("gateway down")

    e["fake"].connect = refuse
    e["fake"].drop_connection()
    e["orch"].run(e["cycle"])
    assert ("research_decision", "propose") in e["transport"].calls
    assert ("critic", "critique") not in e["transport"].calls
