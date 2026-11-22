"""§10 arrangement: cadence, validator quotas/churn, applier, service pass."""

from __future__ import annotations

import copy
from datetime import datetime

import pytest
import yaml

from helpers import config_with, store
from moomoo_bot.arrangement import (ArrangementService, PlanError, apply_universe,
                                    parse_plan, run_kind, session_date)
from moomoo_bot.arrangement.applier import build_document
from moomoo_bot.arrangement.schedule import may_write
from moomoo_bot.arrangement.service import _digest_fingerprint
from moomoo_bot.arrangement.validator import validate_plan
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET, now_utc
from moomoo_bot.config import ConfigError, config_hash
from moomoo_bot.interpret import BudgetLedger, QcaClient
from moomoo_bot.sensorboard.board import SensorBoard
from moomoo_bot.sensorboard.registry import load_etfs

DAILY = datetime(2026, 11, 16, 16, 35, tzinfo=ET)      # Monday close
FREEZE = datetime(2026, 11, 17, 9, 10, tzinfo=ET)      # Tuesday pre-open


def _stocks(n: int = 60) -> list[str]:
    return [f"S{i:02d}" for i in range(n)]


def _sector_etfs(n: int = 10) -> list[str]:
    """Whitelisted sector funds with distinct exposure keys, deterministic."""
    nodes = load_etfs(config_with())
    seen: set[str] = set()
    out: list[str] = []
    for ticker in sorted(t for t, node in nodes.items() if node.get("class") == "sector"):
        key = str(nodes[ticker].get("exposure") or nodes[ticker].get("theme") or ticker)
        if key in seen:
            continue
        seen.add(key)
        out.append(ticker)
        if len(out) == n:
            break
    return out


def _board(stocks: list[str]) -> dict:
    themes = {
        name: {"rel_5d": 2.0, "rel_20d": 3.0, "breadth_up": 0.7,
               "data_quality": "ok", "tradable_members": stocks[i * 8:(i + 1) * 8]}
        for i, name in enumerate(("alpha", "beta", "delta"))
    }
    themes["gamma"] = {"rel_5d": -3.0, "rel_20d": -4.0, "breadth_up": 0.2,
                       "data_quality": "ok", "tradable_members": []}
    return {
        "as_of": "2026-11-17T14:35:00+00:00",
        "board_hash": "board-test",
        "data_quality": [],
        "degraded": [],
        "regime": {"label": "neutral", "confidence": 0.2, "states": {}},
        "macros": {}, "sectors": {},
        "themes": themes,
        "story_digest": {
            "stories": [{"story_id": "st1", "title": "semis bid",
                         "signed_strength": 0.4,
                         "source_families": ["wire"], "themes": ["alpha"],
                         "tickers": stocks[:3]}],
            "theme_strength": {},
        },
    }


def _pool(stocks: list[str]) -> dict:
    return {t: {"selectable": True, "sector": "Technology", "plate": "Semis",
                "range_pct": 10.0 + i, "turnover_usd": 1e9 - i,
                "rel_5d": 1.0}
            for i, t in enumerate(stocks)}


def _theme(name: str, members: list[str], *, stance: str = "long",
           support: list[str] | None = None) -> dict:
    return {"theme": name, "stance": stance, "confidence": 0.5,
            "horizon_days": 5, "numeric_support": support or ["rel_5d"],
            "story_ids": ["st1"] if stance == "long" else [],
            "tickers": [{"ticker": t, "role": "core"} for t in members]}


def _plan(alpha: list[str] | None = None, beta: list[str] | None = None,
          delta: list[str] | None = None, etfs: list[str] | None = None) -> dict:
    stocks = _stocks()
    alpha = stocks[:24] if alpha is None else alpha
    beta = stocks[24:48] if beta is None else beta
    delta = stocks[48:60] if delta is None else delta
    etfs = _sector_etfs(10) if etfs is None else etfs
    first = _theme("alpha", alpha)
    first["tickers"] += [{"ticker": t, "role": "core"} for t in etfs]
    return {
        "regime": {"label": "neutral", "confidence": 0.5},
        "themes": [first, _theme("beta", beta), _theme("delta", delta)],
        "changes": [], "abstain": False,
    }


def _validate(plan: dict, *, stocks: list[str], config=None, prior=None,
              held: set[str] | None = None, baskets_values: dict | None = None,
              pool: dict | None = None):
    board = _board(stocks)
    return validate_plan(
        parse_plan(plan), board=board, pool=pool or _pool(stocks),
        config=config or config_with(),
        etf_nodes=load_etfs(config_with()), baskets_values=baskets_values or {},
        prior=prior, held=held or set())


def test_schedule_cadence_and_write_window():
    cal = MarketCalendar()
    assert run_kind(DAILY, cal) == "daily"
    assert session_date(DAILY, cal).isoformat() == "2026-11-17"
    assert run_kind(FREEZE, cal) == "freeze"
    assert session_date(FREEZE, cal).isoformat() == "2026-11-17"
    assert may_write(FREEZE, "freeze", cal) is True
    assert run_kind(datetime(2026, 11, 17, 9, 20, tzinfo=ET), cal) is None
    assert may_write(datetime(2026, 11, 17, 9, 20, tzinfo=ET), "freeze", cal) is True
    assert may_write(datetime(2026, 11, 17, 9, 21, tzinfo=ET), "freeze", cal) is True
    assert may_write(datetime(2026, 11, 17, 9, 25, tzinfo=ET), "freeze", cal) is False
    assert run_kind(datetime(2026, 11, 17, 5, 2, tzinfo=ET), cal) == "proxy"
    assert run_kind(datetime(2026, 11, 17, 12, 31, tzinfo=ET), cal) == "narrow"
    assert run_kind(datetime(2026, 11, 27, 12, 31, tzinfo=ET), cal) is None  # half day
    assert run_kind(datetime(2026, 11, 26, 9, 10, tzinfo=ET), cal) is None  # holiday


def test_validator_fills_exact_20_and_60():
    stocks = _stocks()
    result = _validate(_plan(), stocks=stocks)
    assert result.accepted, result.reasons
    assert {k: len(v) for k, v in result.universe.items()} == {
        "broad_etf": 5, "leveraged": 5, "sector_etf": 10,
        "low_vol": 30, "high_vol": 30}
    assert len({t for v in result.universe.values() for t in v}) == 80
    assert result.roles["SPY"] == "broad"
    assert result.roles[stocks[0]] == "core"


def test_underfilled_plan_is_rejected_not_backfilled():
    stocks = _stocks()
    plan = _plan(alpha=stocks[:8], beta=stocks[8:16])
    plan["themes"].append(_theme("delta", stocks[16:24]))
    result = _validate(plan, stocks=stocks)
    assert not result.accepted
    assert result.reasons == ("stocks_unfillable",)
    assert not result.universe, "a 24-name plan must never grow to 60 by turnover"


def test_plan_without_sector_funds_is_rejected_not_backfilled():
    result = _validate(_plan(etfs=[]), stocks=_stocks())
    assert not result.accepted
    assert "etf_quota_unfillable" in result.reasons


def test_duplicate_exposure_funds_do_not_fill_two_slots():
    plan = _plan(etfs=["GDX", "IBIT", "IGV", "ITA", "JETS", "KRE",
                       "SMH", "SOXX", "TAN", "XBI"])
    result = _validate(plan, stocks=_stocks())
    assert not result.accepted
    assert "etf_quota_unfillable" in result.reasons
    assert any("duplicate exposure" in str(r) for r in result.rejected)


def test_duplicate_share_classes_are_rejected():
    stocks = _stocks()
    plan = _plan()
    plan["themes"][0]["tickers"][0] = {"ticker": "GOOG", "role": "core"}
    plan["themes"][1]["tickers"][0] = {"ticker": "GOOGL", "role": "core"}
    pool = _pool(stocks)
    pool["GOOG"] = {**pool[stocks[0]]}
    pool["GOOGL"] = {**pool[stocks[1]]}
    result = _validate(plan, stocks=stocks, pool=pool)
    assert not result.accepted
    assert any("duplicate_share_class" in r for r in result.reasons)

    suffixed = _plan()
    suffixed["themes"][0]["tickers"][0] = {"ticker": "ZZZ.A", "role": "core"}
    suffixed["themes"][1]["tickers"][0] = {"ticker": "ZZZ.B", "role": "core"}
    pool["ZZZ.A"] = {**pool[stocks[2]]}
    pool["ZZZ.B"] = {**pool[stocks[3]]}
    result = _validate(suffixed, stocks=stocks, pool=pool)
    assert not result.accepted
    assert any("ZZZ.A/ZZZ.B" in r for r in result.reasons)


def test_missing_range_pct_fails_closed():
    stocks = _stocks()
    pool = _pool(stocks)
    pool[stocks[0]] = {**pool[stocks[0]], "range_pct": None}
    result = _validate(_plan(), stocks=stocks, pool=pool)
    assert not result.accepted
    assert "range_pct_missing" in result.reasons


def test_tied_ranges_split_exactly_by_ticker():
    stocks = _stocks()
    pool = {t: {**info, "range_pct": 10.0} for t, info in _pool(stocks).items()}
    result = _validate(_plan(), stocks=stocks, pool=pool)
    assert result.accepted, result.reasons
    assert result.universe["high_vol"] == sorted(stocks[:30])
    assert result.universe["low_vol"] == sorted(stocks[30:])


def test_duplicate_theme_and_ticker_count_once():
    stocks = _stocks()
    plan = _plan()
    plan["themes"].append(copy.deepcopy(plan["themes"][1]))
    plan["themes"][0]["tickers"].append({"ticker": stocks[0], "role": "core"})
    result = _validate(plan, stocks=stocks)
    assert result.accepted, result.reasons
    assert any("duplicate theme" in str(r) for r in result.rejected)
    assert len(result.universe["low_vol"]) + len(result.universe["high_vol"]) == 60


def test_validator_rejects_invented_story_and_thin_theme():
    stocks = _stocks()
    plan = _plan()
    plan["themes"][0]["story_ids"] = ["story_invented"]
    result = _validate(plan, stocks=stocks)
    assert not result.accepted
    assert any("invented story" in str(r) for r in result.rejected)


def test_validator_rejects_metric_absent_from_the_board():
    stocks = _stocks()
    plan = _plan()
    plan["themes"][0]["numeric_support"] = ["pct_above_ma20"]
    result = _validate(plan, stocks=stocks)
    assert not result.accepted
    assert any("absent on board" in str(r) for r in result.rejected)


def test_hedge_theme_does_not_count_toward_the_long_minimum():
    stocks = _stocks()
    plan = _plan()
    plan["themes"] = [plan["themes"][0], _theme("gamma", ["SH"], stance="hedge")]
    result = _validate(plan, stocks=stocks)
    assert not result.accepted
    assert "long_themes:1" in result.reasons


def test_held_sector_etf_is_kept_in_the_universe():
    stocks = _stocks()
    result = _validate(_plan(), stocks=stocks, held={"XRT"})
    assert result.accepted, result.reasons
    assert "XRT" in result.universe["sector_etf"]


def test_validator_confirms_churn_only_after_two_plans():
    stocks = _stocks(61)
    prior = {"session_date": "2026-11-17", "universe": {
        "broad_etf": [], "leveraged": [], "sector_etf": [],
        "low_vol": _stocks(30), "high_vol": [f"S{i:02d}" for i in range(30, 60)]},
        "pending": [{"action": "add", "ticker": "S60"},
                    {"action": "remove", "ticker": "S59"}],
        "themes": []}
    plan = _plan(delta=[f"S{i:02d}" for i in range(48, 59)] + ["S60"])
    result = _validate(plan, stocks=stocks, prior=prior)
    assert result.accepted, result.reasons
    assert {c["action"] for c in result.changes} == {"add", "remove"}
    members = {t for v in result.universe.values() for t in v}
    assert "S60" in members and "S59" not in members


def _universe() -> dict:
    stocks = _stocks()
    return {"broad_etf": tuple(_etfs("broad")), "leveraged": tuple(_etfs("lev")),
            "sector_etf": tuple(_etfs("sector")),
            "low_vol": tuple(stocks[:30]), "high_vol": tuple(stocks[30:])}


def _etfs(kind: str) -> list[str]:
    nodes = load_etfs(config_with())
    if kind == "broad":
        return sorted(t for t, n in nodes.items() if n.get("class") == "broad")[:5]
    if kind == "lev":
        return sorted(t for t, n in nodes.items() if n.get("class") == "leveraged")[:5]
    return sorted(t for t, n in nodes.items() if n.get("class") == "sector")[:10]


def test_applier_preserves_header_order_and_other_baskets(tmp_path):
    path = tmp_path / "baskets.yaml"
    values = {
        "version": 1,
        "baskets": {name: {"label": name, "tickers": ["OLD"]}
                    for name in ("broad_etf", "low_vol", "high_vol", "leveraged")},
        "labels": {"SPY": {"sector": "broad_market", "theme": "broad_market"}},
        "etf_holdings": {},
    }
    path.write_text("# keep me\n\n" + yaml.safe_dump(values, sort_keys=False),
                    encoding="utf-8")
    universe = _universe()
    assert apply_universe(path, values, universe,
                          {"S00": {"sector": "Technology", "theme": "alpha"}}) is True
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# keep me")
    saved = yaml.safe_load(text)
    assert list(saved["baskets"]) == ["broad_etf", "low_vol", "high_vol",
                                      "leveraged", "sector_etf"]
    assert saved["baskets"]["broad_etf"]["tickers"] == list(universe["broad_etf"])
    assert saved["labels"]["S00"]["theme"] == "alpha"
    assert saved["labels"]["SPY"]["theme"] == "broad_market"
    assert apply_universe(path, saved, universe, {}) is False
    with pytest.raises(ConfigError):
        build_document(values, {**universe, "sector_etf": ()}, {})


class _Transport:
    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0

    def dispatch(self, role, task, context, timeout):
        self.calls += 1
        self.last_context = context
        return self.payload, 75


class _Boards:
    def __init__(self, board: SensorBoard):
        self.board = board

    def refresh(self, mode, *, now=None, with_registry=False):
        return self.board


def _service(tmp_path, stocks: list[str], payload: dict, *, config=None,
             evidence=None, now=None, apply_fn=None):
    config = config or config_with(arrangement__enabled=True)
    evidence = evidence or store()
    transport = _Transport(payload)
    client = QcaClient(transport, BudgetLedger(config))
    applied: list[dict] = []

    def apply(universe, labels):
        applied.append({"universe": universe, "labels": labels})

    service = ArrangementService(
        boards=_Boards(SensorBoard(_board(stocks), _pool(stocks))),
        store=evidence, config=config, client=client, calendar=MarketCalendar(),
        apply_membership=apply_fn or apply, values_source=lambda: {},
        now=now or (lambda: FREEZE))
    return service, evidence, transport, applied


def test_freeze_past_the_hard_deadline_is_dropped_and_recorded(tmp_path):
    stocks = _stocks()
    late = datetime(2026, 11, 17, 9, 26, tzinfo=ET)
    service, evidence, _, applied = _service(
        tmp_path, stocks, _plan(), now=lambda: late)
    out = service.maybe_run(now=FREEZE, held=set())
    assert out["applied"] is False
    assert out["apply_error"] == "write_window_closed"
    assert applied == []
    snap = evidence.query(type="arrangement_snapshot")[0].payload
    assert snap["applied"] is False
    assert snap["apply_error"] == "write_window_closed"
    run = evidence.query(type="arrangement_run")[0].payload
    assert run["accepted"] is False and run["reasons"] == ["write_window_closed"]


def test_freeze_plan_applies_and_daily_stores_only(tmp_path):
    stocks = _stocks()
    payload = _plan()
    service, evidence, transport, applied = _service(tmp_path, stocks, payload)
    out = service.maybe_run(now=FREEZE, held=set())
    assert out["applied"] is True, out
    assert applied and "SPY" in applied[0]["universe"]["broad_etf"]
    assert applied[0]["labels"][stocks[0]]["sector"] == "Technology"
    assert applied[0]["labels"]["SOXL"]["sector"] == "Technology"
    snap = evidence.query(type="arrangement_snapshot")[0]
    assert snap.payload["applied"] is True
    assert snap.payload["themes"][0]["numeric_support"] == ["rel_5d"]
    assert snap.payload["session_date"] == "2026-11-17"
    assert snap.subject == "2026-11-17"
    assert snap.payload["universe"]["low_vol"]
    assert service.maybe_run(now=FREEZE, held=set()) is None  # one run per kind
    assert transport.calls == 1

    daily_service, daily_store, _, daily_applied = _service(
        tmp_path, stocks, payload, config=config_with(arrangement__enabled=True))
    out = daily_service.maybe_run(now=DAILY, held=set())
    assert out["applied"] is False
    assert daily_applied == []
    assert daily_store.query(type="arrangement_snapshot")[0].payload["applied"] is False


def test_restart_inside_freeze_does_not_apply_twice(tmp_path):
    stocks = _stocks()
    payload = _plan()
    service, evidence, _, applied = _service(tmp_path, stocks, payload)
    assert service.maybe_run(now=FREEZE, held=set())["applied"] is True
    again, _, transport, applied_again = _service(
        tmp_path, stocks, payload, evidence=evidence)
    out = again.maybe_run(now=FREEZE, held=set())
    assert out["skipped"] == "already_applied"
    assert applied and applied_again == []
    assert transport.calls == 0


def test_restart_after_lost_audit_replays_the_same_roster_without_llm(tmp_path):
    stocks = _stocks()
    payload = _plan()
    service, evidence, _, applied = _service(tmp_path, stocks, payload)
    real_append = service._append

    def flaky(type_, payload_, now, *, subject, supersedes=None):
        if supersedes is not None:
            raise OSError("audit disk full")
        return real_append(type_, payload_, now, subject=subject,
                           supersedes=supersedes)

    service._append = flaky
    out = service.maybe_run(now=FREEZE, held=set())
    assert out["applied"] is True and len(applied) == 1
    resume, _, transport, applied_again = _service(
        tmp_path, stocks, payload, evidence=evidence)
    out2 = resume.maybe_run(now=FREEZE, held=set())
    assert out2["resumed"] is True and out2["applied"] is True
    assert transport.calls == 0
    assert len(applied_again) == 1
    assert "SPY" in applied_again[0]["universe"]["broad_etf"]
    assert applied_again[0]["labels"][stocks[0]]["sector"] == "Technology"


def test_failed_apply_is_recorded_and_not_retried(tmp_path):
    stocks = _stocks()
    payload = _plan()

    def boom(universe, labels):
        raise OSError("read-only filesystem")

    service, evidence, _, applied = _service(
        tmp_path, stocks, payload, apply_fn=boom)
    out = service.maybe_run(now=FREEZE, held=set())
    assert out["applied"] is False and "read-only" in out["apply_error"]
    snap = evidence.query(type="arrangement_snapshot")[0].payload
    assert snap["applied"] is False and "read-only" in snap["apply_error"]
    again, _, transport, applied_again = _service(
        tmp_path, stocks, payload, evidence=evidence, apply_fn=boom)
    out2 = again.maybe_run(now=FREEZE, held=set())
    assert out2["skipped"] == "prior_apply_failed"
    assert transport.calls == 0
    assert applied == [] and applied_again == []


def test_digest_hash_ignores_decay_and_tracks_structure():
    story = {"story_id": "st1", "signed_strength": 0.31,
             "source_families": ["news"], "themes": ["alpha"], "tickers": ["NVDA"]}
    faded = {**story, "signed_strength": 0.12}
    assert (config_hash(_digest_fingerprint({"stories": [story]}))
            == config_hash(_digest_fingerprint({"stories": [faded]})))
    flipped = {**story, "signed_strength": -0.12}
    assert (config_hash(_digest_fingerprint({"stories": [story]}))
            != config_hash(_digest_fingerprint({"stories": [flipped]})))
    wider = {**story, "tickers": ["AMD", "NVDA"]}
    assert (config_hash(_digest_fingerprint({"stories": [story]}))
            != config_hash(_digest_fingerprint({"stories": [wider]})))


def test_disabled_service_never_runs(tmp_path):
    stocks = _stocks()
    service, evidence, transport, _ = _service(
        tmp_path, stocks, _plan(),
        config=config_with(arrangement__enabled=False))
    assert service.maybe_run(now=FREEZE, held=set()) is None
    assert transport.calls == 0
    assert evidence.query(type="arrangement_snapshot") == []


def test_bad_schema_is_rejected_not_coerced():
    with pytest.raises(PlanError):
        parse_plan({"regime": {"label": "risk_on", "confidence": 1},
                    "themes": [], "changes": [], "abstain": False,
                    "extra": 1})


def test_service_records_schema_rejection(tmp_path):
    stocks = _stocks()
    service, evidence, _, applied = _service(tmp_path, stocks, {"abstain": False})
    out = service.maybe_run(now=FREEZE, held=set())
    assert out["error"] == "plan_schema"
    assert applied == []
    assert evidence.query(type="arrangement_rejection")
    assert evidence.query(type="arrangement_run")[0].payload["accepted"] is False


def _prior_with_funds(sector: list[str]) -> dict:
    stocks = _stocks()
    return {"session_date": "2026-11-16", "themes": [], "pending": [],
            "universe": {"broad_etf": _etfs("broad"), "leveraged": _etfs("lev"),
                         "sector_etf": sector,
                         "low_vol": stocks[:30], "high_vol": stocks[30:]}}


def test_held_name_outside_the_whitelist_fails_closed():
    stocks = _stocks()
    prior = _prior_with_funds(_sector_etfs(10))
    baskets = {"baskets": {"leveraged": {"tickers": ["TECL"]}}}
    result = _validate(_plan(), stocks=stocks,
                       prior=prior, held={"TECL"}, baskets_values=baskets)
    assert not result.accepted
    assert any("held_name_unplaced" in reason for reason in result.reasons)
    bootstrap = _validate(_plan(), stocks=stocks,
                          held={"TECL"}, baskets_values=baskets)
    assert not bootstrap.accepted, "known ETF must not be smuggled in as a stock"


def test_etf_rotation_needs_two_plans_and_counts_against_the_cap():
    stocks = _stocks()
    sectors = _sector_etfs(12)
    prior = _prior_with_funds(sectors[:8] + sectors[10:12])
    silent = _validate(_plan(etfs=sectors[:8] + sectors[10:12]),
                       stocks=stocks, prior=prior)
    assert silent.accepted, silent.reasons
    assert silent.universe["sector_etf"] == list(sorted(sectors[:8] + sectors[10:12]))
    assert silent.changes == () and silent.pending == ()

    plan = _plan(etfs=sectors[8:10])
    first = _validate(plan, stocks=stocks, prior=prior)
    assert first.accepted, first.reasons
    assert first.universe["sector_etf"] == list(sorted(sectors[:8] + sectors[10:12]))
    assert first.changes == ()
    assert {p["ticker"] for p in first.pending} == set(sectors[8:12])

    confirmed = {**prior, "universe": {k: list(v)
                                       for k, v in first.universe.items()},
                 "pending": [dict(p) for p in first.pending]}
    second = _validate(plan, stocks=stocks, prior=confirmed)
    assert second.accepted, second.reasons
    assert set(sectors[8:10]) <= set(second.universe["sector_etf"])
    assert not set(sectors[10:12]) & set(second.universe["sector_etf"])
    assert {c["action"] for c in second.changes} == {"add", "remove"}
    assert len(second.changes) == 4


def test_held_name_outside_the_prior_universe_is_adopted_not_wedged():
    stocks = _stocks(61)
    prior = _prior_with_funds(_sector_etfs(10))
    result = _validate(_plan(), stocks=stocks,
                       prior=prior, held={"S60", "XRT"})
    assert result.accepted, result.reasons
    assert "XRT" in result.universe["sector_etf"]
    assert "S60" in {t for v in result.universe.values() for t in v}
    assert result.roles["S60"] == "held"
    assert len(result.changes) <= 4


def test_held_adoption_is_reconciliation_not_churn():
    stocks = _stocks(66)
    prior = _prior_with_funds(_sector_etfs(10))
    held = set(stocks[60:66])
    result = _validate(_plan(), stocks=stocks, prior=prior, held=held)
    assert result.accepted, result.reasons
    members = {t for v in result.universe.values() for t in v}
    assert held <= members
    assert len(result.changes) == 12  # six adoption pairs, cap-exempt


def test_prior_sector_sleeve_resize_fails_closed():
    stocks = _stocks()
    prior = _prior_with_funds(_sector_etfs(12)[:9])
    result = _validate(_plan(), stocks=stocks, prior=prior)
    assert not result.accepted
    assert "sector_sleeve_resized" in result.reasons


def test_churn_cap_counts_each_add_and_remove():
    stocks = _stocks(66)
    prior = {"session_date": "2026-11-16", "themes": [],
             "universe": {"broad_etf": [], "leveraged": [], "sector_etf": [],
                          "low_vol": _stocks(30),
                          "high_vol": [f"S{i:02d}" for i in range(30, 60)]},
             "pending": ([{"action": "add", "ticker": f"S{i:02d}"}
                          for i in range(60, 66)]
                         + [{"action": "remove", "ticker": f"S{i:02d}"}
                            for i in range(54, 60)])}
    plan = _plan(delta=stocks[48:54] + stocks[60:66])
    result = _validate(plan, stocks=stocks, prior=prior)
    assert not result.accepted
    assert "churn_limit_exceeded" in result.reasons
