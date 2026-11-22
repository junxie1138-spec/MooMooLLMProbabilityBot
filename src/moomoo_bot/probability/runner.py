"""Probability engine integration (plan S8): the single entry path.

One bar close: leaderboard screen -> candidates -> fixed geometry -> base rates
-> forecast -> deterministic policy -> validated proposal -> managed bracket.
Nothing here can create a leaderboard-style buy: a buy forecast must pass the
policy gate trace, deterministic sizing, and the extended ProposalValidator.

After new forecasts, pending forecasts are labelled from completed bars (both
traded and untraded), and calibration refit/drift run on the accumulated
labels. The managed watcher polls every runtime tick.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from ..baskets import BasketManager
from ..calendar import MarketCalendar
from ..clock import now_utc, parse_utc, to_et
from ..competition import CompetitionGuard
from ..correlation import latest_clusters, look_through_weights
from ..execution import ExecutionEngine
from ..arrangement.policy import universe_policy_fingerprint
from ..portfolio import PortfolioState
from ..ranking import primary_basket
from ..sizing import SizingContext
from ..store.store import EvidenceStore
from ..validation import ProposalValidator
from .brackets import BracketManager
from .calibration import FitScope, calibrate, drift_report, refit_due, store_fit
from .candidates import allocation_fingerprint, select_with_coverage
from .forecaster import (
    ForecastError,
    ForecastRequest,
    ForecastRunner,
    bar_features,
    recent_evidence,
)
from .geometry import Geometry, GeometryError, build_geometry
from .hashes import screen_hash as derive_screen_hash
from .labels import base_rate_snapshot, label_forecast
from .policy import (
    PolicyDecision,
    build_proposal,
    competition_headroom,
    entry_caps_report,
    evaluate_policy,
    record_policy,
    size_entry,
)

log = logging.getLogger(__name__)

QUESTION = "long_bracket"
LEGACY_POLICIES = ("leave_until_flat",)  # operator decision recorded in config
LIVE_TRADE_STATES = ("opening", "open", "closing", "error", "unknown")


class ProbabilityRunner:
    def __init__(self, store: EvidenceStore, config: Any, calendar: MarketCalendar,
                 portfolio: PortfolioState, recorder: Any, baskets: BasketManager,
                 execution: ExecutionEngine, validator: ProposalValidator,
                 brackets: BracketManager, forecaster: ForecastRunner, *,
                 controls: Any = None, alert=None, now=now_utc):
        self._store = store
        self._config = config
        self._calendar = calendar
        self._portfolio = portfolio
        self._recorder = recorder
        self._baskets = baskets
        self._execution = execution
        self._validator = validator
        self._brackets = brackets
        self._forecaster = forecaster
        self._controls = controls
        self._now = now
        self._alert = alert or (lambda message: log.warning("%s", message))
        policy = str(config.get("probability.cutover.legacy_position",
                                "leave_until_flat"))
        if policy not in LEGACY_POLICIES:
            # An unimplemented cutover must fail closed, never half-adopt.
            raise ValueError(
                f"probability.cutover.legacy_position {policy!r} is not implemented "
                f"(supported: {LEGACY_POLICIES})")
        self._competition = CompetitionGuard(store, calendar, config, now=now)
        self._drift: dict[str, dict[str, Any]] = {}
        self._fits: dict[str, dict[str, Any]] = {}
        self._restored = False
        self._bar_entries = 0

    # -- helpers ---------------------------------------------------------------

    def _cfg(self) -> Any:
        return self._config.current() if hasattr(self._config, "current") else self._config

    def _forecaster_version(self) -> str:
        return str(self._cfg().get("probability.forecaster.prompt_version", "v1"))

    def _readiness(self, rows: list[Any]) -> dict[str, dict[str, Any]]:
        """Last persisted base-rate coverage per ticker, used by overlay ranking."""
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            ticker = getattr(row, "ticker", "")
            if ticker and ticker not in out:
                rec = self._store.latest("base_rate_snapshot", ticker)
                out[ticker] = dict(rec.payload) if rec is not None else {}
        return out

    def _drawdown(self, equity: float) -> float:
        """Drawdown from the same persisted peak the kill switch reads."""
        peak = self._store.latest("feature_snapshot", subject="equity_peak")
        value = float(peak.payload.get("equity") or 0.0) if peak is not None else 0.0
        return max(0.0, (value - equity) / value) if value > 0 else 0.0

    def _screen_hash(self) -> str:
        cfg = self._cfg()
        baskets = self._baskets.current()
        return derive_screen_hash(
            source=str(cfg.get("probability.candidates.source", "leaderboard")),
            top_n=int(cfg.get("probability.candidates.top_n",
                              cfg.get("leaderboard.entry.top_n", 5))),
            require_persistence=bool(
                cfg.get("probability.candidates.require_persistence", False)),
            include_held=bool(cfg.get("probability.candidates.include_held", True)),
            basket_priority=list(cfg.get("probability.candidates.basket_priority", []) or []),
            leaderboard_weights=cfg.get("leaderboard.weights", {}) or {},
            eligibility=cfg.get("leaderboard.eligibility", {}) or {},
            universe_policy=universe_policy_fingerprint(cfg, baskets),
            candidate_allocation=allocation_fingerprint(cfg))

    def _scope(self, geometry: Geometry, screen: str) -> FitScope:
        return FitScope(question=QUESTION, forecaster_version=self._forecaster_version(),
                        horizon_bars=geometry.horizon_bars,
                        geometry_hash=geometry.geometry_hash, screen_hash=screen)

    def _open_trade(self, ticker: str) -> dict[str, Any] | None:
        return next((trade for trade in self._brackets.trades()
                     if trade["ticker"] == ticker
                     and trade["state"] in LIVE_TRADE_STATES), None)

    def _legacy_position(self, ticker: str) -> bool:
        snap = self._portfolio.snapshot()
        pos = next((p for p in snap.positions if p.ticker == ticker), None) \
            if snap is not None else None
        if pos is None or pos.quantity <= 0:
            return False
        # leave_until_flat: a holding with no bracket trade is legacy and blocks.
        return self._open_trade(ticker) is None

    def _session_entry_allowed(self, geometry: Geometry, now: datetime) -> bool:
        if not self._calendar.is_regular_session(now):
            return False
        close_dt = self._calendar.session(to_et(now).date()).close_dt()
        if close_dt is None:
            return False
        buffer = float(self._cfg().get("probability.session_exit_buffer_minutes", 5))
        return now + timedelta(minutes=geometry.horizon_minutes + buffer) <= close_dt

    def _competition_facts(self) -> tuple[bool, str | None]:
        snap = self._portfolio.snapshot()
        if snap is None:
            return False, "no portfolio snapshot"
        if not self._competition.order_budget_available():
            return False, "competition executed-orders/day budget reached"
        return True, None

    # -- startup ---------------------------------------------------------------

    def recover(self) -> dict[str, Any]:
        """Startup: managed-bracket reconciliation before any entry unlocks."""
        report = self._brackets.recover()
        self.restore()
        return report

    def restore(self) -> None:
        """Load the newest stored fit per scope so the first bar after a restart
        does not need a refit to use the learned weight."""
        if self._restored:
            return
        self._restored = True
        for rec in self._store.query(type="calibration_fit", limit=10000):
            scope_hash = rec.payload.get("scope_hash")
            if scope_hash and scope_hash not in self._fits:
                self._fits[scope_hash] = dict(rec.payload)

    # -- bar close -------------------------------------------------------------

    def on_bar_close(self, rows: list[Any], *, now: datetime | None = None
                     ) -> dict[str, Any]:
        now = now or self._now()
        self.restore()
        self._bar_entries = 0
        cfg = self._cfg()
        snap = self._portfolio.snapshot()
        held = {p.ticker for p in (snap.positions if snap is not None else [])
                if p.quantity > 0}
        readiness = self._readiness(rows) if allocation_fingerprint(cfg) else None
        selection = select_with_coverage(rows, cfg, held_tickers=held,
                                         readiness=readiness)
        out: dict[str, Any] = {
            "candidates": [row.ticker for row in selection["candidates"]],
            "coverage_warning": selection["coverage_warning"],
            "forecasts": [], "decisions": [],
        }
        if selection["coverage_warning"]:
            self._store.append(
                "extraction",
                {"kind": "coverage_warning", "warning": selection["coverage_warning"],
                 "scored": selection["scored"], "source": selection["source"]},
                producer="probability_runner", subject="screen", recorded_at=now)
            self._alert(f"probability screen: {selection['coverage_warning']}")
        out["labels"] = self.label_pending(now=now)
        out["refit"] = self.refit_due_scopes(now=now)
        if not selection["entries_allowed"]:
            return out
        screen = self._screen_hash()
        limit = max(0, int(cfg.get("probability.candidates.max_forecasts_per_bar", 5)))
        selected_ids = {id(row) for row in selection["candidates"]}
        queue = list(selection["candidates"]) + list(selection.get("deferred_rows") or [])
        attempted = 0
        for row in queue:
            if attempted >= limit:
                break
            if id(row) not in selected_ids:
                out.setdefault("backfilled", []).append(row.ticker)
            if self._run_candidate(row, screen=screen, now=now, out=out):
                attempted += 1
        return out

    def _run_candidate(self, row: Any, *, screen: str, now: datetime,
                       out: dict[str, Any]) -> bool:
        """Run one candidate; True once a forecast call is attempted (including
        a refusal), False when geometry or evidence rejects it first."""
        cfg = self._cfg()
        ticker = row.ticker
        # history_bars caps the broker backfill only (S3); analysis reads all stored bars
        bars = self._recorder.completed(ticker, limit=1_000_000)
        try:
            geometry = build_geometry(bars, cfg)
        except GeometryError as exc:
            self._skip(ticker, f"geometry rejected: {exc}", now)
            out["decisions"].append({"ticker": ticker, "action": "skipped",
                                     "reason": f"geometry rejected: {exc}"})
            return False
        if geometry is None:
            self._skip(ticker, "no measurable ATR", now)
            out["decisions"].append({"ticker": ticker, "action": "skipped",
                                     "reason": "no measurable ATR"})
            return False
        if not self._session_entry_allowed(geometry, now):
            # The same rule as the policy session_window gate, applied before the
            # forecast so an untradeable window never produces a label that can
            # only end as cross_close.
            reason = "outcome window does not fit before the close"
            self._skip(ticker, reason, now)
            out["decisions"].append({"ticker": ticker, "action": "skipped",
                                     "reason": reason})
            return False
        base = base_rate_snapshot(ticker, bars, geometry, cfg,
                                  calendar=self._calendar, as_of=now)
        base_id = self._store.append("base_rate_snapshot", base,
                                     producer="probability_runner", subject=ticker,
                                     recorded_at=now)
        scope = self._scope(geometry, screen)
        fit = self._fits.get(scope.hash)
        if fit is not None:
            # the fit's objective is audit metadata; the live config gates entries
            fit = {**fit, "objective": cfg.get(
                "probability.calibration.objective", fit.get("objective", "base_rate"))}
        drift = self._drift.get(scope.hash)
        snap = self._portfolio.snapshot()
        quote = snap.quotes.get(ticker) if snap is not None else None
        stale_seconds = float(cfg.get("state.state_stale_seconds", 60))
        quote_fresh = (quote is not None
                       and (now - quote.timestamp).total_seconds() <= stale_seconds)
        evidence = recent_evidence(self._store, ticker, now=now, strict_before=now)
        evidence_ids = [item["id"] for item in evidence]
        if not evidence_ids:
            self._skip(ticker, "no recent evidence", now)
            out["decisions"].append({"ticker": ticker, "action": "skipped",
                                     "reason": "no recent evidence"})
            return False
        position = next((p for p in (snap.positions if snap is not None else [])
                         if p.ticker == ticker), None)
        request = ForecastRequest(
            ticker=ticker, rank=int(row.rank or 10**6),
            percentile=float(row.percentile or 0.0), basket=row.basket,
            leaderboard_row=row.as_dict(),
            geometry=geometry, screen_hash=screen, base_rates=base,
            base_rate_snapshot_id=base_id,
            question_set_version=str(cfg.get("probability.questions.version", "equity-v2.0")),
            forecaster_version=self._forecaster_version(),
            session_date=to_et(now).date().isoformat(),
            evidence_ids=evidence_ids, evidence=evidence,
            bar_features=bar_features(bars, cfg, as_of=now),
            portfolio_facts={
                "as_of": snap.as_of.isoformat(),
                "equity": snap.account.equity, "cash": snap.account.cash,
                "current_weight": (position.market_val / snap.account.equity
                                   if position is not None and snap.account.equity > 0
                                   else 0.0),
            },
            config_snapshot={"hash": self._config_hash(cfg)},
            calibration_scope=scope.as_dict() if fit else {},
            calibration_weights={"w_model": fit.get("w_model")} if fit else {},
        )
        try:
            outcome = self._forecaster.run(request)
        except ForecastError as exc:
            # budget/concurrency refusals are auditable, never silent.
            self._store.append("extraction",
                               {"kind": "forecast_refused", "ticker": ticker,
                                "reason": str(exc)},
                               producer="probability_runner", subject=ticker,
                               recorded_at=now)
            out["forecasts"].append({"ticker": ticker, "refused": str(exc)})
            return True
        out["forecasts"].append({"ticker": ticker, "record": outcome.record_id,
                                 "tradeable": outcome.tradeable,
                                 "issues": list(outcome.issues)})
        self._decide_and_enter(
            row, outcome, geometry=geometry, screen=screen, scope=scope, fit=fit,
            drift=drift, base=base, quote=quote, quote_fresh=quote_fresh,
            now=now, out=out)
        return True

    def _decide_and_enter(self, row: Any, outcome: Any, *, geometry: Geometry,
                          screen: str, scope: FitScope, fit: dict | None,
                          drift: dict | None, base: dict, quote: Any,
                          quote_fresh: bool, now: datetime,
                          out: dict[str, Any]) -> None:
        cfg = self._cfg()
        ticker = row.ticker
        snap = self._portfolio.snapshot()
        caps = entry_caps_report(
            self._store, cfg, self._calendar, now, bar_entries=self._bar_entries,
            token_remaining=(self._forecaster.client.ledger.remaining()
                             if getattr(self._forecaster, "client", None) is not None
                             else None))
        competition_ok, competition_reason = self._competition_facts()
        room = (competition_headroom(self._competition.rules, ticker, snap)
                if snap is not None else 0.0)
        if snap is not None and room <= 0:
            competition_ok, competition_reason = (
                False, "competition position/single-stock cap reached")
        if not caps["allowed"]:
            competition_ok = False
            competition_reason = "; ".join(caps["reasons"])
        operator_blocked = (self._controls is not None
                            and self._controls.control_state.entries_blocked())
        decision = evaluate_policy(
            forecast=outcome.payload, forecast_id=outcome.record_id,
            candidate={"ticker": ticker, "eligible": bool(row.eligible),
                       "blocked": bool(row.blocked)},
            base_rates=base, calibration_fit=fit, config=cfg,
            quote_price=(quote.price if quote is not None else None),
            quote_fresh=quote_fresh,
            portfolio_fresh=bool(snap is not None and snap.is_fresh(
                now, float(cfg.get("state.state_stale_seconds", 60)))),
            legacy_position=self._legacy_position(ticker),
            open_bracket=self._open_trade(ticker) is not None,
            unknown_orders=((ticker in self._execution.blocked_tickers)
                            or self._brackets.entries_blocked()),
            operator_blocked=operator_blocked,
            competition_ok=competition_ok, competition_reason=competition_reason,
            session_entry_allowed=self._session_entry_allowed(geometry, now),
            drift=drift)
        if decision.action != "buy":
            record_policy(self._store, forecast_record_id=outcome.record_id,
                          decision=decision, sizing=None, now=now)
            out["decisions"].append({"ticker": ticker, "action": "no-action",
                                     "reasons": list(decision.reasons)})
            return
        parsed = outcome.payload.get("parsed_answers") or {}
        confidence = float((parsed.get("direction") or {}).get("p") or 0.5)
        clusters = latest_clusters(self._store, as_of=now)
        baskets = self._baskets.current()
        equity = snap.account.equity
        direct = {p.ticker: p.market_val / equity for p in snap.positions
                  if p.quantity > 0 and equity > 0}
        position = next((p for p in snap.positions if p.ticker == ticker), None)
        cluster = (clusters.get(ticker) or {})
        sector = row.sector or baskets.sector(ticker)
        theme = row.theme or baskets.theme(ticker)
        sector_members = tuple(t for t in baskets.tickers()
                               if sector and baskets.sector(t) == sector)
        cluster_key = cluster.get("cluster") or row.cluster
        cluster_members = tuple(cluster.get("cluster_members") or ())
        if not cluster_key:
            # cold start: no learned cluster yet, so the sector is the only
            # correlation proxy — sizing must not assume these names are independent
            if sector:
                cluster_key = f"sector:{sector}"
                cluster_members = sector_members
            elif theme:
                cluster_key = f"theme:{theme}"
                cluster_members = tuple(t for t in baskets.tickers()
                                        if baskets.theme(t) == theme)
        ctx = SizingContext(
            ticker=ticker, basket=row.basket, equity=equity,
            cash=snap.account.cash, price=quote.price, atr=geometry.atr,
            atr_pct=geometry.atr_pct, percentile=row.percentile, rank=row.rank,
            entry_ready=row.entry_ready, eligible=row.eligible, blocked=row.blocked,
            spread_bps=row.spread_bps,
            current_weight=(position.market_val / equity
                            if position is not None and equity > 0 else 0.0),
            effective_weights=look_through_weights(direct, baskets),
            cluster=cluster_key, cluster_members=cluster_members,
            sector=sector, sector_members=sector_members,
            basket_members=tuple(t for t in baskets.tickers()
                                 if primary_basket(t, baskets) == row.basket),
            basket_ceiling=float(cfg.get(f"leaderboard.ceilings.{row.basket}", 0.0)),
            eligibility_reason=row.eligibility_reason, block_reason=row.block_reason)
        known = cluster.get("cluster") or row.cluster

        def same_bet(other: str) -> bool:
            other_cluster = (clusters.get(other) or {}).get("cluster")
            if known and other_cluster:
                return known == other_cluster
            other_sector = sector if other == ticker else baskets.sector(other)
            if sector and other_sector == sector:
                return True
            other_theme = theme if other == ticker else baskets.theme(other)
            return bool(theme and other_theme == theme)

        correlated = any(p.ticker != ticker and p.quantity > 0 and same_bet(p.ticker)
                         for p in snap.positions)
        vol_band = cfg.get("leaderboard.conformity_profiles.high_vol.atr_pct", {}) or {}
        vol_floor = vol_band.get("low")
        high_volatility = (vol_floor is not None
                           and geometry.atr_pct / 100.0 >= float(vol_floor))
        sizing = size_entry(config=cfg, ctx=ctx, sl_bp=geometry.sl_bp,
                            confidence=confidence, correlated=bool(correlated),
                            high_volatility=high_volatility,
                            drawdown=self._drawdown(equity),
                            competition_room=room)
        if sizing.get("blocked"):
            decision = PolicyDecision(
                action="no-action",
                gates=list(decision.gates) + [{
                    "gate": "deterministic_sizing", "passed": False,
                    "reason": sizing.get("blocked_reason") or "sizing blocked"}],
                ev=decision.ev,
                reasons=list(decision.reasons) + [sizing.get("blocked_reason")
                                                  or "sizing blocked"])
            record_policy(self._store, forecast_record_id=outcome.record_id,
                          decision=decision, sizing=None, now=now)
            out["decisions"].append({"ticker": ticker, "action": "no-action",
                                     "reasons": decision.reasons})
            return
        policy_id = record_policy(self._store, forecast_record_id=outcome.record_id,
                                  decision=decision, sizing=sizing, now=now)
        allowed = set(outcome.payload.get("evidence_ids") or [])
        cited = [i for i in ((parsed.get("cited_evidence_ids")
                              if isinstance(parsed, dict) else None) or [])
                 if i in allowed]
        proposal = build_proposal(
            forecast_id=policy_id, ticker=ticker, sizing=sizing, ev=decision.ev,
            evidence_ids=cited,
            geometry_hash=geometry.geometry_hash, screen_hash=screen,
            horizon_bars=geometry.horizon_bars, reference_price=quote.price,
            confidence=confidence)
        validation = self._validator.validate(proposal, policy_id, now,
                                              expected_ticker=ticker)
        if not validation.approved:
            self._store.append(
                "extraction",
                {"kind": "probability_entry_rejected", "ticker": ticker,
                 "forecast_id": policy_id, "reasons": list(validation.reasons)},
                producer="probability_runner", subject=ticker, recorded_at=now)
            self._alert(f"{ticker}: probability entry rejected after validation: "
                        f"{'; '.join(validation.reasons)}")
            out["decisions"].append({"ticker": ticker, "action": "no-action",
                                     "reasons": list(validation.reasons)})
            return
        result = self._brackets.open_trade(
            forecast_id=policy_id, ticker=ticker, quantity=sizing["quantity"],
            geometry=geometry, planned_entry_price=quote.price,
            session_date=to_et(now).date().isoformat())
        if result.get("outcome") not in ("rejected", "no_quantity", "paused",
                                         "blocked_unknown", "recovery_pending",
                                         "no_reference_price", "entries_blocked",
                                         "outside_session", "session_closed",
                                         "session_close_refused", "max_open_brackets",
                                         "open_bracket_exists", "max_order_legs_per_session",
                                         "no_quote"):
            self._bar_entries += 1
        out["decisions"].append({"ticker": ticker, "action": "buy", **result,
                                 "proposal": proposal})

    def _skip(self, ticker: str, reason: str, now: datetime) -> None:
        self._store.append("extraction",
                           {"kind": "forecast_skipped", "ticker": ticker,
                            "reason": reason},
                           producer="probability_runner", subject=ticker,
                           recorded_at=now)

    def _config_hash(self, cfg: Any) -> str:
        return getattr(cfg, "hash", "") or ""

    # -- tick -------------------------------------------------------------------

    def on_tick(self, *, now: datetime | None = None) -> dict[str, Any]:
        return self._brackets.poll()

    # -- labels and calibration ---------------------------------------------------

    def label_pending(self, *, now: datetime | None = None) -> dict[str, int]:
        """Label every stored forecast lineage once its same-session window is
        available; structural impossibilities persist as unlabelable."""
        now = now or self._now()
        cfg = self._cfg()
        counts = {"written": 0, "unlabelable": 0, "deferred": 0}
        lineages: dict[tuple, Any] = {}
        for rec in self._store.query(type="forecast", limit=100000):
            key = (rec.subject, rec.payload.get("as_of"),
                   rec.payload.get("geometry_hash"))
            lineages.setdefault(key, rec)  # newest-first: first seen is latest
        for rec in lineages.values():
            if self._store.latest("forecast_label", subject=rec.id) is not None:
                continue
            if self._store.is_superseded(rec.id):
                continue
            ticker = rec.payload.get("ticker") or rec.subject
            bars = self._recorder.completed(
                ticker, limit=int(cfg.get("probability.history_bars", 370)))
            try:
                label = label_forecast(rec.id, rec.payload, bars, config=cfg,
                                       calendar=self._calendar)
            except (KeyError, ValueError):
                continue
            if label.get("unlabelable") and label.get("reason") == "insufficient_bars":
                counts["deferred"] += 1
                continue
            self._store.append("forecast_label", label,
                               producer="probability_runner", subject=rec.id,
                               recorded_at=now)
            if label.get("unlabelable"):
                counts["unlabelable"] += 1
            else:
                counts["written"] += 1
        return counts

    def _calibration_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for label in self._store.query(type="forecast_label", limit=100000):
            payload = label.payload
            if payload.get("unlabelable"):
                continue
            forecast = self._store.get(str(payload.get("forecast_id")))
            if forecast is None or forecast.type != "forecast":
                continue
            fp = forecast.payload
            parsed = fp.get("parsed_answers") or {}
            model = (parsed.get("long_bracket") or {}).get("probs")
            base = (fp.get("base_rates") or {}).get("probabilities")
            if not isinstance(model, dict) or not isinstance(base, dict):
                continue
            try:
                as_of = parse_utc(str(fp["as_of"]))
                horizon_seconds = float(fp["horizon_minutes"]) * 60.0
            except (KeyError, TypeError, ValueError):
                continue
            rows.append({
                "ticker": fp.get("ticker"), "timestamp": as_of.timestamp(),
                "recorded_at": label.recorded_at.timestamp(),
                "horizon_seconds": horizon_seconds,
                "outcome": payload.get("outcome"), "model": dict(model),
                "base": dict(base),
                "session_date": payload.get("session_date"),
                "adjustment_epoch": payload.get("adjustment_epoch"),
                "geometry_hash": fp.get("geometry_hash"),
                "screen_hash": fp.get("screen_hash"),
                "forecaster_version": fp.get("forecaster_version"),
                "horizon_bars": fp.get("horizon_bars"),
                "basket": fp.get("basket"),
            })
        return rows

    def refit_due_scopes(self, *, now: datetime | None = None) -> list[str]:
        """One scoped refit + drift refresh per pooled scope when due."""
        now = now or self._now()
        cfg = self._cfg()
        rows = self._calibration_rows()
        if not rows:
            return []
        by_scope: dict[tuple, list[dict[str, Any]]] = {}
        for row in rows:
            if row.get("geometry_hash") is None or row.get("screen_hash") is None:
                continue
            key = (row.get("forecaster_version"), row.get("horizon_bars"),
                   row.get("geometry_hash"), row.get("screen_hash"))
            by_scope.setdefault(key, []).append(row)
        refitted: list[str] = []
        for (version, horizon, geometry_hash, screen), scope_rows in by_scope.items():
            scope = FitScope(question=QUESTION, forecaster_version=str(version),
                             horizon_bars=int(horizon),
                             geometry_hash=str(geometry_hash),
                             screen_hash=str(screen))
            epochs = sorted({row["adjustment_epoch"] for row in scope_rows
                             if row.get("adjustment_epoch") is not None})
            if epochs:  # labels never pool across a corporate-action epoch
                scope_rows = [row for row in scope_rows
                              if row["adjustment_epoch"] == epochs[-1]]
            latest = self._fits.get(scope.hash)
            last_at = parse_utc(latest["fitted_at"]) if latest else None
            new_labels = sum(1 for row in scope_rows
                             if last_at is None or row["recorded_at"] > last_at.timestamp())
            if refit_due(last_at, new_labels, now, cfg):
                report = calibrate(scope_rows, scope=scope, config=cfg, now=now,
                                   epoch=epochs[-1] if epochs else None)
                store_fit(self._store, report["fit"], recorded_at=now)
                self._fits[scope.hash] = dict(report["fit"])
                previous = self._drift.get(scope.hash)
                self._drift[scope.hash] = dict(report["drift"])
                drift = report["drift"]
                if (drift.get("status") != "ok"
                        and (previous or {}).get("status") != drift.get("status")):
                    self._record_drift(scope, drift, now)
                refitted.append(scope.hash)
            else:
                previous = self._drift.get(scope.hash)
                drift = drift_report(scope_rows, scope=scope,
                                     action=str(cfg.get(
                                         "probability.calibration.drift_action", "base")))
                self._drift[scope.hash] = drift
                if (drift.get("status") != "ok"
                        and (previous or {}).get("status") != drift.get("status")):
                    self._record_drift(scope, drift, now)
        return refitted

    def _record_drift(self, scope: FitScope, drift: dict[str, Any],
                      now: datetime) -> None:
        self._store.append(
            "extraction",
            {"kind": "probability_drift", "scope_hash": scope.hash,
             "status": drift.get("status"),
             "entries_blocked": drift.get("entries_blocked"),
             "model_weight_zero": drift.get("model_weight_zero"),
             "current": drift.get("current")},
            producer="probability_runner", subject=scope.hash,
            recorded_at=now)
        self._alert(f"probability calibration drift "
                    f"({drift.get('status')}) on scope {scope.hash}")
