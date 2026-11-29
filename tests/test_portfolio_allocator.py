"""Portfolio allocator entry review — fake transport contract.

No test here contacts QCA or a broker. The unit tests call the allocator
directly with a fake client; the integration tests run the normal Runtime with
the fake paper broker and a fake transport. The deterministic path is pinned
by the existing directional tests, which keep the allocator disabled.
"""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest

from helpers import DAY, add_news, config_with, session_bars
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, to_utc_iso
from moomoo_bot.interpret import AgentError
from moomoo_bot.probability.allocator import PortfolioAllocator
from moomoo_bot.probability.geometry import build_directional_geometry
from test_directional_strategy import (directional_config, latest_record,
                                       make_env, prior_sessions, scan_at)
from test_short_side import short_config, short_env

CAL = MarketCalendar()
BOUNDARY = DAY.replace(hour=10, minute=45)
NOW = BOUNDARY + timedelta(seconds=10)
SESSION_DATE = BOUNDARY.date()
CLOSE_DT = CAL.session(SESSION_DATE).close_dt()
CUTOFF = datetime.combine(SESSION_DATE, time(15, 30), tzinfo=ET)


def allocator_config(**overrides):
    base = dict(
        probability__allocator__enabled=True,
        probability__directional__contest_cutoff_et="15:30",
    )
    base.update(overrides)
    return config_with(**base)


def short_allocator_config(**overrides):
    base = dict(
        probability__directional__shorts_enabled=True,
        probability__directional__short_capability_verified=True,
        probability__directional__short_borrow_bp_per_day=8.0,
    )
    base.update(overrides)
    return allocator_config(**base)


def _bars() -> list:
    out = []
    for day in prior_sessions(SESSION_DATE, 2):
        stamp = DAY.replace(year=day.year, month=day.month, day=day.day)
        out.extend(session_bars("AMD", stamp, start=100.0, step=0.05))
    return out


def _decision(cfg, bars: list, *, side: str = "long",
              target_weight: float = 0.2,
              requested_weight: float | None = None,
              max_weight: float = 0.3) -> dict:
    geometry = build_directional_geometry(bars, cfg)
    assert geometry is not None
    price = 100.0
    equity = 100_000.0
    requested_weight = (target_weight if requested_weight is None
                        else requested_weight)
    quantity = round(target_weight * equity / price, 2)
    notional = quantity * price
    risk = notional * geometry.sl_bp / 10_000
    requested_notional = requested_weight * equity
    stats = {
        "supported": True, "ev_gross_bp": 24.0, "cost_bp": 9.5,
        "ev_net_bp": 14.5, "p_net_profit": 0.6, "windows": 120,
        "sessions": 24, "stop_hit_rate": 0.2, "gap_stop_rate": 0.05,
        "time_exit_rate": 0.75,
    }
    return {
        "decision_id": "dec-allocator-test",
        "scan_id": "scan-allocator-test",
        "as_of": to_utc_iso(NOW),
        "bar_end": to_utc_iso(BOUNDARY),
        "deadline": to_utc_iso(BOUNDARY + timedelta(minutes=60)),
        "session_date": SESSION_DATE.isoformat(),
        "ticker": "AMD",
        "side": side,
        "basket": "high_vol",
        "rank": 1,
        "tercile": "top",
        "quote_price": price,
        "stop_bp": geometry.sl_bp,
        "horizon_bars": 4,
        "strategy_version": cfg.get("probability.directional.strategy_version"),
        "model_version": cfg.get("probability.directional.model_version"),
        "geometry_version": cfg.get("probability.directional.geometry_version"),
        "config_hash": cfg.hash,
        "estimate": {
            "probabilities": {"p_up": 0.55, "p_down": 0.30, "p_flat": 0.15},
            "long": stats if side == "long" else {"supported": False},
            "short": stats if side == "short" else {"supported": False},
            "fit_cutoff": to_utc_iso(NOW - timedelta(minutes=15)),
            "training": {"windows": 120, "sessions": 24},
            "root": {"key": "test"}, "cell": {"key": "test"},
            "weight": 1.0, "fallback": None, "input_ids": [],
            "selection_bias": "none",
        },
        "costs": {"entry_bp": 5.5, "stop_exit_bp": 10.0, "time_exit_bp": 4.0},
        "sizing": {
            "target_weight": target_weight,
            "allocation_requested_weight": requested_weight,
            "allocation_requested_notional": requested_notional,
            "allocation_max_weight": max_weight,
            "allocation_max_notional": max_weight * equity,
            "allocation_max_risk_usd": max_weight * equity * geometry.sl_bp / 10_000,
            "quantity": quantity,
            "actual_notional": notional,
            "actual_risk_usd": risk,
            "target_risk_usd": risk,
            "binding": "risk",
            "risk_pct": risk / equity,
            "lot_size": 1,
        },
        "gates": [],
        "evidence_id": None,
    }


def _snapshot():
    return SimpleNamespace(
        as_of=NOW,
        account=SimpleNamespace(
            equity=100_000.0, cash=100_000.0, buying_power=200_000.0,
            market_val=0.0),
        positions=(),
    )


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []
        self.ledger = SimpleNamespace(total_spent=0)

    def dispatch(self, role: str, task: str, context: dict, *, timeout: float):
        self.calls.append((role, task, context))
        if not self.responses:
            raise AssertionError("unexpected dispatch")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        self.ledger.total_spent += 23
        return response


def allocation(**changes) -> dict:
    raw = {
        "action": "allocate",
        "size_action": "downsize",
        "target_weight": 0.1,
        "horizon_bars": 4,
        "rationale": "net EV and the cited bar support a half-size long",
        "cited_evidence_ids": [],
        "ticker": "AMD",
        "side": "long",
    }
    raw.update(changes)
    return raw


def run_review(client: FakeClient, st, *, cfg=None, decision=None, bars=None):
    cfg = cfg or allocator_config()
    bars = bars if bars is not None else _bars()
    decision = decision or _decision(cfg, bars)
    allocator = PortfolioAllocator(st, client, now=lambda: NOW)
    outcome = allocator.review(
        cfg=cfg, decision=decision,
        candidate={"ticker": decision["ticker"], "side": decision["side"],
                   "summary": {"bars": bars}},
        snapshot=_snapshot(), open_trades=[], now=NOW, boundary=BOUNDARY,
        session_date=SESSION_DATE, close_dt=CLOSE_DT, cutoff=CUTOFF,
        buffer_minutes=5.0)
    return outcome


def records(st):
    return st.query(type="portfolio_allocation", limit=20)


@pytest.fixture()
def _store():
    from helpers import store
    st = store()
    try:
        yield st
    finally:
        st.close()


def test_allocate_inside_envelope_is_accepted(_store):
    cfg = allocator_config()
    client = FakeClient(allocation())
    outcome = run_review(client, _store, cfg=cfg)

    assert outcome.action == "allocate"
    assert outcome.size_action == "downsize"
    assert outcome.requested_weight == pytest.approx(0.2)
    assert outcome.max_weight == pytest.approx(0.3)
    assert outcome.target_weight == pytest.approx(0.1)
    assert outcome.horizon_bars == 4
    assert outcome.deadline == BOUNDARY + timedelta(minutes=60)
    assert outcome.quantity == pytest.approx(100.0)
    assert outcome.notional == pytest.approx(10_000.0)
    assert outcome.geometry is not None
    assert outcome.geometry.horizon_bars == 4
    assert outcome.request_hash

    record = records(_store)[0].payload
    assert record["action"] == "allocate"
    assert record["validation_result"] == "accepted"
    assert record["decision_id"] == "dec-allocator-test"
    assert record["scan_id"] == "scan-allocator-test"
    assert record["horizon_bars"] == 4
    assert record["request_hash"] == outcome.request_hash
    assert record["request"]["allowed_horizons"] == [{
        "horizon_bars": 4, "horizon_minutes": 60,
        "deadline": to_utc_iso(BOUNDARY + timedelta(minutes=60)), "fits": True}]
    assert record["size_action"] == "downsize"
    assert record["requested_weight"] == pytest.approx(0.2)
    assert record["max_weight"] == pytest.approx(0.3)
    assert record["request"]["envelope"]["max_weight"] == pytest.approx(0.3)
    assert record["request"]["portfolio"]["equity"] == pytest.approx(100_000.0)
    assert record["token_usage"] == 23
    assert record["raw_output"]
    assert record["parsed_output"]["size_action"] == "downsize"
    assert record["parsed_output"]["target_weight"] == pytest.approx(0.1)
    assert record["prompt_version"] == "portfolio-manager-v2"
    assert record["agent_version"] == cfg.get("agents.portfolio_manager.agent_version")
    assert record["evidence_ids"] == []


def test_no_trade_is_accepted_and_records_zero(_store):
    client = FakeClient(allocation(action="no_trade", size_action="no_trade",
                                   target_weight=0, horizon_bars=0))
    outcome = run_review(client, _store)

    assert outcome.action == "no_trade"
    assert outcome.size_action == "no_trade"
    assert outcome.target_weight == 0
    assert outcome.horizon_bars == 0
    assert outcome.deadline is None
    record = records(_store)[0].payload
    assert record["action"] == "no_trade"
    assert record["size_action"] == "no_trade"
    assert record["validation_result"] == "accepted"
    assert record["target_weight"] == 0
    assert record["horizon_bars"] == 0


def test_oversized_weight_is_rejected_without_repair(_store):
    client = FakeClient(allocation(size_action="upsize", target_weight=0.31))
    outcome = run_review(client, _store)

    assert outcome.action == "rejected"
    assert len(client.calls) == 1
    record = records(_store)[0].payload
    assert record["validation_result"] == "rejected"
    assert record["repair_attempted"] is False
    assert any("exceeds the hard allocation envelope" in reason
               for reason in record["validation_reasons"])
    assert outcome.request_hash


def test_upsizing_inside_hard_envelope_is_accepted(_store):
    cfg = allocator_config()
    bars = _bars()
    decision = _decision(cfg, bars, target_weight=0.05,
                         requested_weight=0.05, max_weight=0.2)
    client = FakeClient(allocation(size_action="upsize", target_weight=0.15))
    outcome = run_review(client, _store, cfg=cfg, decision=decision, bars=bars)

    assert outcome.action == "allocate"
    assert outcome.size_action == "upsize"
    assert outcome.target_weight == pytest.approx(0.15)
    assert outcome.quantity == pytest.approx(150.0)
    record = records(_store)[0].payload
    assert record["requested_weight"] == pytest.approx(0.05)
    assert record["max_weight"] == pytest.approx(0.2)
    assert record["size_action"] == "upsize"


def test_room_limited_envelope_downsizes_below_the_requested_weight(_store):
    cfg = allocator_config()
    bars = _bars()
    decision = _decision(cfg, bars, target_weight=0.02,
                         requested_weight=0.08, max_weight=0.02)
    client = FakeClient(allocation(size_action="downsize", target_weight=0.02))
    outcome = run_review(client, _store, cfg=cfg, decision=decision, bars=bars)

    assert outcome.action == "allocate"
    assert outcome.size_action == "downsize"
    assert outcome.requested_weight == pytest.approx(0.08)
    assert outcome.max_weight == pytest.approx(0.02)
    assert outcome.target_weight == pytest.approx(0.02)
    record = records(_store)[0].payload
    assert record["envelope"]["requested_weight"] == pytest.approx(0.08)
    assert record["envelope"]["max_weight"] == pytest.approx(0.02)


def test_size_action_must_match_the_reported_weight(_store):
    client = FakeClient(allocation(size_action="retain", target_weight=0.1))
    outcome = run_review(client, _store)

    assert outcome.action == "rejected"
    assert len(client.calls) == 1
    record = records(_store)[0].payload
    assert record["repair_attempted"] is False
    assert any("does not match" in reason
               for reason in record["validation_reasons"])


def test_envelope_below_deterministic_target_is_rejected(_store):
    cfg = allocator_config()
    bars = _bars()
    decision = _decision(cfg, bars, target_weight=0.2,
                         requested_weight=0.2, max_weight=0.1)
    client = FakeClient()
    outcome = run_review(client, _store, cfg=cfg, decision=decision, bars=bars)

    assert outcome.action == "rejected"
    assert client.calls == []
    record = records(_store)[0].payload
    assert any("below the deterministic target weight" in reason
               for reason in record["validation_reasons"])


def test_allocation_must_be_whole_lots(_store):
    cfg = allocator_config()
    bars = _bars()
    decision = _decision(cfg, bars, target_weight=0.2)
    decision["sizing"]["lot_size"] = 100
    client = FakeClient(allocation(target_weight=0.05))
    outcome = run_review(client, _store, cfg=cfg, decision=decision, bars=bars)

    assert outcome.action == "rejected"
    assert len(client.calls) == 1
    record = records(_store)[0].payload
    assert record["repair_attempted"] is False
    assert any("below the minimum" in reason
               for reason in record["validation_reasons"])


def test_malformed_raw_values_cannot_bloat_the_audit(_store):
    client = FakeClient(allocation(
        ticker="X" * 100_000, cited_evidence_ids="Y" * 100_000))
    outcome = run_review(client, _store)

    assert outcome.action == "rejected"
    record = records(_store)[0].payload
    assert len(record["raw_output"]) <= 20_000
    assert len(json.dumps(record["parsed_output"])) < 2_000
    assert record["cited_evidence_ids"] == []


@pytest.mark.parametrize("change, expected", [
    ({"side": "short"}, "side must match"),
    ({"ticker": "NVDA"}, "ticker must match"),
])
def test_wrong_side_or_ticker_is_terminal(_store, change, expected):
    client = FakeClient(allocation(**change))
    outcome = run_review(client, _store)

    assert outcome.action == "rejected"
    assert len(client.calls) == 1
    record = records(_store)[0].payload
    assert record["repair_attempted"] is False
    assert any(expected in reason for reason in record["validation_reasons"])


def test_hallucinated_evidence_is_terminal(_store):
    client = FakeClient(allocation(cited_evidence_ids=["never-supplied"]))
    outcome = run_review(client, _store)

    assert outcome.action == "rejected"
    assert len(client.calls) == 1
    record = records(_store)[0].payload
    assert record["repair_attempted"] is False
    assert any("reference supplied evidence" in reason
               for reason in record["validation_reasons"])


def test_timeout_is_rejected(_store):
    client = FakeClient(AgentError("timeout"))
    outcome = run_review(client, _store)

    assert outcome.action == "rejected"
    assert len(client.calls) == 1
    record = records(_store)[0].payload
    assert record["validation_result"] == "rejected"
    assert record["request_hash"] == outcome.request_hash
    assert any("agent failed: timeout" in reason
               for reason in record["validation_reasons"])
    assert outcome.request_hash


def test_interrupted_review_does_not_dispatch_or_record_twice(_store):
    first = FakeClient(allocation())
    assert run_review(first, _store).action == "allocate"

    second = FakeClient()
    outcome = run_review(second, _store)

    assert outcome.action == "rejected"
    assert second.calls == []
    assert len(records(_store)) == 1
    assert any("already recorded" in reason for reason in outcome.reasons)


def test_configured_horizon_must_match_the_estimator_calibration(_store):
    cfg = allocator_config(probability__directional__horizon_bars=8)
    client = FakeClient()
    outcome = run_review(client, _store, cfg=cfg)

    assert outcome.action == "rejected"
    assert client.calls == []
    record = records(_store)[0].payload
    assert any("not the estimator's calibrated horizon" in reason
               for reason in record["validation_reasons"])


def test_quoted_false_flag_keeps_allocator_disabled(_store):
    cfg = allocator_config(probability__allocator__enabled="false")
    client = FakeClient()
    outcome = run_review(client, _store, cfg=cfg)

    assert outcome.action == "disabled"
    assert client.calls == []
    assert records(_store) == []


def test_non_object_output_gets_one_repair(_store):
    client = FakeClient(["not-an-object"], allocation())
    outcome = run_review(client, _store)

    assert outcome.action == "allocate"
    assert [task for _, task, _ in client.calls] == ["allocate", "repair"]
    assert "invalid_output" in client.calls[1][2]
    assert "validation_error" in client.calls[1][2]
    record = records(_store)[0].payload
    assert record["repair_attempted"] is True
    assert record["repair_succeeded"] is True
    assert record["validation_result"] == "accepted"


def test_non_object_output_twice_is_rejected(_store):
    client = FakeClient(["not-an-object"], ["still-not-an-object"])
    outcome = run_review(client, _store)

    assert outcome.action == "rejected"
    assert [task for _, task, _ in client.calls] == ["allocate", "repair"]
    record = records(_store)[0].payload
    assert record["repair_attempted"] is True
    assert record["repair_succeeded"] is False
    assert any("repair still invalid" in reason
               for reason in record["validation_reasons"])


def test_uncalibrated_horizon_is_terminal(_store):
    cfg = allocator_config(probability__allocator__allowed_horizons=[4, 8])
    client = FakeClient(allocation(horizon_bars=8))
    outcome = run_review(client, _store, cfg=cfg)

    assert outcome.action == "rejected"
    assert len(client.calls) == 1
    record = records(_store)[0].payload
    assert record["repair_attempted"] is False
    assert [entry["horizon_bars"]
            for entry in record["request"]["allowed_horizons"]] == [4]
    assert any("not in the calibrated allowed set" in reason
               for reason in record["validation_reasons"])


def test_short_decision_is_rejected_while_shorts_are_disabled(_store):
    cfg = allocator_config(probability__directional__shorts_enabled=False)
    decision = _decision(cfg, _bars(), side="short")
    client = FakeClient()
    outcome = run_review(client, _store, cfg=cfg, decision=decision)

    assert outcome.action == "rejected"
    assert client.calls == []
    record = records(_store)[0].payload
    assert record["action"] == "rejected"
    assert record["side"] == "short"
    assert any("shorts are disabled" in reason
               for reason in record["validation_reasons"])


@pytest.mark.parametrize("overrides, expected", [
    ({"probability__directional__short_borrow_bp_per_day": None},
     "borrow cost is not configured"),
    ({"probability__directional__short_capability_verified": False},
     "not been verified"),
])
def test_short_decision_needs_borrow_and_verified_capability(
        _store, overrides, expected):
    cfg = short_allocator_config(**overrides)
    decision = _decision(cfg, _bars(), side="short")
    client = FakeClient()
    outcome = run_review(client, _store, cfg=cfg, decision=decision)

    assert outcome.action == "rejected"
    assert client.calls == []
    assert any(expected in reason for reason in outcome.reasons)


def test_short_decision_without_a_supported_estimate_dispatches_nothing(_store):
    cfg = short_allocator_config()
    decision = _decision(cfg, _bars(), side="short")
    decision["estimate"]["short"] = {
        "supported": False, "reason": "borrow cost missing"}
    client = FakeClient()
    outcome = run_review(client, _store, cfg=cfg, decision=decision)

    assert outcome.action == "rejected"
    assert client.calls == []
    assert any("short EV is not supported" in reason
               for reason in outcome.reasons)


def test_short_allocation_inside_envelope_is_accepted(_store):
    cfg = short_allocator_config()
    decision = _decision(cfg, _bars(), side="short")
    client = FakeClient(allocation(side="short"))
    outcome = run_review(client, _store, cfg=cfg, decision=decision)

    assert outcome.action == "allocate"
    assert outcome.target_weight == pytest.approx(0.1)
    assert len(client.calls) == 1
    request = client.calls[0][2]
    assert request["side"] == "short"
    assert request["ev"]["side"] == "short"
    assert request["costs"]["borrow_bp_per_day"] == pytest.approx(8.0)

    record = records(_store)[0].payload
    assert record["validation_result"] == "accepted"
    assert record["side"] == "short"
    assert record["request"]["side"] == "short"


def test_bounded_request_never_dispatches(_store):
    cfg = allocator_config(probability__allocator__max_request_tokens=10)
    client = FakeClient(allocation())
    outcome = run_review(client, _store, cfg=cfg)

    assert outcome.action == "rejected"
    assert client.calls == []
    record = records(_store)[0].payload
    assert record["request"] is None
    assert any("bounded request exceeds" in reason
               for reason in record["validation_reasons"])


def test_evidence_is_same_ticker_recent_and_prior_only(_store):
    same_item, same_interp = add_news(
        _store, "AMD backlog update", ticker="AMD", now=NOW,
        age_hours=1.0, seq=1)
    add_news(_store, "NVDA backlog update", ticker="NVDA", now=NOW,
             age_hours=1.0, seq=2)
    add_news(_store, "AMD future item", ticker="AMD",
             now=NOW + timedelta(hours=2), age_hours=0.0, seq=3)
    add_news(_store, "AMD stale item", ticker="AMD", now=NOW,
             age_hours=49.0, seq=4)

    client = FakeClient(allocation())
    outcome = run_review(client, _store)
    assert outcome.action == "allocate"
    request = client.calls[0][2]
    assert [item["id"] for item in request["evidence"]] == [same_interp]
    assert request["evidence"][0]["source_item_id"] == same_item
    assert request["evidence"][0]["source_title"] == "AMD backlog update"
    assert request["evidence_meta"]["available"] == 1
    text = json.dumps(request, default=str)
    assert "5830191" not in text
    assert "api_key" not in text
    assert "secret" not in text.lower()


def test_disabled_allocator_makes_no_call_or_record(_store):
    cfg = allocator_config(probability__allocator__enabled=False)
    client = FakeClient()
    outcome = run_review(client, _store, cfg=cfg)

    assert outcome.action == "disabled"
    assert client.calls == []
    assert records(_store) == []


class AllocatingTransport:
    """Fake QCA transport: only the portfolio-manager role is allowed."""

    def __init__(self, response=None):
        self.calls: list[tuple[str, str, dict]] = []
        self.chosen: float | None = None
        self.response = response

    def dispatch(self, role: str, task: str, context: dict, timeout: float):
        self.calls.append((role, task, context))
        assert role == "portfolio_manager"
        if self.response == "timeout":
            raise AgentError("timeout")
        if self.response == "no_trade":
            return {
                "action": "no_trade", "size_action": "no_trade",
                "target_weight": 0, "horizon_bars": 0,
                "rationale": "evidence conflicts with the long",
                "cited_evidence_ids": [], "ticker": context["ticker"],
                "side": context["side"],
            }, 31
        requested = float(context["envelope"]["requested_weight"])
        max_weight = float(context["envelope"]["max_weight"])
        self.chosen = min(requested, max_weight) / 2.0
        return {
            "action": "allocate", "size_action": "downsize",
            "target_weight": self.chosen, "horizon_bars": 4,
            "rationale": "half the deterministic request",
            "cited_evidence_ids": [], "ticker": context["ticker"],
            "side": context["side"],
        }, 31


def test_no_edge_candidate_never_calls_the_allocator(tmp_path, monkeypatch):
    cfg = directional_config(
        probability__allocator__enabled=True,
        probability__directional__ev_buffer_bp=10_000.0)
    transport = AllocatingTransport()
    env = make_env(tmp_path, monkeypatch, config=cfg, transport=transport)
    try:
        env.rt.start()
        _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
        assert scan["status"] == "NO_EDGE"
        assert transport.calls == []
        assert env.store.query(type="portfolio_allocation") == []
        assert env.fake.submit_count == 0
    finally:
        env.store.close()


def test_flag_off_keeps_deterministic_path_unchanged(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    try:
        env.rt.start()
        _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
        assert scan["status"] == "ENTRY_SUBMITTED"
        assert env.transport.calls == []
        assert env.store.query(type="portfolio_allocation") == []
        assert env.fake.submit_count == 1
    finally:
        env.store.close()


def test_integration_allocates_half_size_and_keeps_horizon(tmp_path, monkeypatch):
    cfg = directional_config(
        probability__allocator__enabled=True)
    transport = AllocatingTransport()
    env = make_env(tmp_path, monkeypatch, config=cfg, transport=transport)
    try:
        env.rt.start()
        _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
        assert scan["status"] == "ENTRY_SUBMITTED", (
            scan["status"], scan["first_blocking_reason"])
        assert len(transport.calls) == 1
        role, task, request = transport.calls[0]
        assert (role, task) == ("portfolio_manager", "allocate")
        assert request["envelope"]["requested_weight"] >= 0
        assert request["envelope"]["max_weight"] >= 0
        assert request["allowed_horizons"][0]["horizon_bars"] == 4
        assert request["evidence"][0]["type"] == "bar"
        assert request["evidence"][0]["ticker"] == request["ticker"]
        assert transport.chosen is not None

        ticker = scan["selected_intent"]["ticker"]
        decisions = env.store.query(type="entry_decision", subject=ticker, limit=20)
        decision = decisions[0].payload
        assert decision["status"] == "filled"
        assert decision["allocation_id"]
        assert decision["sizing"]["target_weight"] == pytest.approx(
            transport.chosen)
        assert decision["horizon_bars"] == 4
        assert decision["deadline"] == to_utc_iso(
            env.today.replace(hour=10, minute=45) + timedelta(minutes=60))

        allocation_record = env.store.query(
            type="portfolio_allocation", limit=1)[0].payload
        assert allocation_record["action"] == "allocate"
        assert allocation_record["validation_result"] == "accepted"
        assert allocation_record["request_hash"]
        assert allocation_record["decision_id"] == decision["decision_id"]
        assert allocation_record["horizon_bars"] == 4

        trade = env.rt.brackets.trades()[0]
        assert trade["horizon_bars"] == 4
        assert trade["deadline"] == decision["deadline"]
        assert trade["filled_quantity"] == pytest.approx(
            decision["sizing"]["quantity"])
        assert env.fake.submit_count == 1
    finally:
        env.store.close()


def test_integration_short_allocation_submits_sell_to_open(
        tmp_path, monkeypatch):
    cfg = short_config(probability__allocator__enabled=True)
    transport = AllocatingTransport()
    env = short_env(tmp_path, monkeypatch, config=cfg, transport=transport)
    try:
        env.rt.start()
        _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
        assert scan["status"] == "ENTRY_SUBMITTED", (
            scan["status"], scan["first_blocking_reason"])
        assert scan["side"] == "short"
        assert len(transport.calls) == 1
        role, task, request = transport.calls[0]
        assert (role, task) == ("portfolio_manager", "allocate")
        assert request["side"] == "short"
        assert request["ev"]["side"] == "short"
        assert request["costs"]["borrow_bp_per_day"] == pytest.approx(8.0)
        assert transport.chosen is not None

        ticker = scan["selected_intent"]["ticker"]
        decision = env.store.query(
            type="entry_decision", subject=ticker, limit=20)[0].payload
        assert decision["side"] == "short"
        assert decision["action"] == "short"
        assert decision["status"] == "filled"
        assert decision["allocation_id"]
        assert decision["sizing"]["target_weight"] == pytest.approx(
            transport.chosen)

        allocation_record = env.store.query(
            type="portfolio_allocation", limit=1)[0].payload
        assert allocation_record["validation_result"] == "accepted"
        assert allocation_record["side"] == "short"
        assert allocation_record["decision_id"] == decision["decision_id"]

        trade = env.rt.brackets.trades()[0]
        assert trade["side"] == "sell"
        assert trade["filled_quantity"] == pytest.approx(
            decision["sizing"]["quantity"])
        positions = {p.ticker: p.quantity for p in env.fake.get_positions()}
        assert positions[ticker] == pytest.approx(-trade["filled_quantity"])
        assert env.fake.submit_count == 1
    finally:
        env.store.close()


def test_integration_no_trade_blocks_submission(tmp_path, monkeypatch):
    cfg = directional_config(
        probability__allocator__enabled=True)
    transport = AllocatingTransport(response="no_trade")
    env = make_env(tmp_path, monkeypatch, config=cfg, transport=transport)
    try:
        env.rt.start()
        _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
        assert scan["status"] == "ALLOCATION_NO_TRADE"
        assert len(transport.calls) == 1
        ticker = scan["selected_intent"]["ticker"]
        decision = env.store.query(
            type="entry_decision", subject=ticker, limit=1)[0].payload
        assert decision["status"] == "no_trade"
        assert decision["allocation_id"]
        allocation_record = env.store.query(
            type="portfolio_allocation", limit=1)[0].payload
        assert allocation_record["action"] == "no_trade"
        assert env.fake.submit_count == 0
    finally:
        env.store.close()


def test_integration_allocator_timeout_blocks_submission(tmp_path, monkeypatch):
    cfg = directional_config(
        probability__allocator__enabled=True)
    transport = AllocatingTransport(response="timeout")
    env = make_env(tmp_path, monkeypatch, config=cfg, transport=transport)
    try:
        env.rt.start()
        _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
        assert scan["status"] == "ALLOCATION_REJECTED"
        assert transport.calls
        assert env.fake.submit_count == 0
        ticker = scan["selected_intent"]["ticker"]
        decision = env.store.query(
            type="entry_decision", subject=ticker, limit=1)[0].payload
        assert decision["status"] == "rejected"
        allocation_record = env.store.query(
            type="portfolio_allocation", limit=1)[0].payload
        assert allocation_record["validation_result"] == "rejected"
        assert any("agent failed" in reason
                   for reason in allocation_record["validation_reasons"])
    finally:
        env.store.close()


def test_slow_allocator_cannot_outlive_the_decision_ttl(tmp_path, monkeypatch):
    cfg = directional_config(
        probability__allocator__enabled=True)

    class SlowTransport(AllocatingTransport):
        def __init__(self):
            super().__init__()
            self.clock = None

        def dispatch(self, role, task, context, timeout):
            result = super().dispatch(role, task, context, timeout)
            self.clock.now += timedelta(minutes=20)
            return result

    transport = SlowTransport()
    env = make_env(tmp_path, monkeypatch, config=cfg, transport=transport)
    transport.clock = env.clock
    try:
        env.rt.start()
        _, scan = scan_at(env, env.today.replace(hour=10, minute=45))
        assert scan["status"] == "EXECUTION_REJECTED"
        assert env.fake.submit_count == 0
        intent = scan["selected_intent"]
        assert intent["submitted"] is False
        ticker = intent["ticker"]
        decision = env.store.query(
            type="entry_decision", subject=ticker, limit=1)[0].payload
        assert decision["status"] == "rejected"
        assert any("outside its TTL" in reason
                   for reason in decision["validation_reasons"])
    finally:
        env.store.close()
