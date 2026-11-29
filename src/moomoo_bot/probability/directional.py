"""Deterministic directional entry strategy for the pinned paper account.

One scan per completed bar:

  every eligible, unblocked member of an enabled directional basket
    (stock, broad ETF or leveraged ETF; see probability.directional.baskets)
    -> pooled four-bar distribution for that basket's distribution family
       (probability/estimator.py)
    -> side EV net of configured costs (long; short stays unexecutable)
    -> deterministic ATR stop + four-bar time exit (no target)
    -> the a-f gates, each persisted passed/failed/not_evaluated
    -> one idempotent entry_decision, validated by ProposalValidator
    -> the managed bracket submits at most one paper order.

There is no strategy selector, no forecaster call, no news/LLM dependency, and
no legacy entry path: a proposal without a stored entry_decision is rejected by
the validator. Historical forecast records stay readable but cannot authorize an
order.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta
from typing import Any

import yaml

from ..baskets import BasketManager
from ..calendar import MarketCalendar
from ..clock import ET, now_utc, parse_utc, to_et, to_utc_iso
from ..competition import CompetitionGuard, instrument_eligibility
from ..config import ConfigError
from ..correlation import latest_clusters, look_through_weights
from ..execution import ExecutionEngine
from ..portfolio import PortfolioState
from ..ranking import primary_basket
from ..sensorboard.registry import load_etfs
from ..sizing import SizingContext
from ..store.store import EvidenceStore
from ..validation import DIRECTIONAL_REQUIRED_GATES, ProposalValidator
from .allocator import PortfolioAllocator
from .brackets import BracketManager
from .estimator import DirectionalEstimator, EstimateError
from .geometry import Geometry, GeometryError, build_directional_geometry
from .policy import competition_headroom, entry_caps_report, size_entry

log = logging.getLogger(__name__)

STATUS_ENTRY = "ENTRY_SUBMITTED"
STATUS_NO_SCAN = "NO_SCAN"
STATUS_INSUFFICIENT = "INSUFFICIENT_HISTORY"
STATUS_NO_EDGE = "NO_EDGE"
STATUS_SHORT = "SHORT_UNAVAILABLE"
STATUS_RISK = "RISK_BLOCK"
STATUS_ALLOCATION_NO_TRADE = "ALLOCATION_NO_TRADE"
STATUS_ALLOCATION_REJECTED = "ALLOCATION_REJECTED"
STATUS_REJECTED = "EXECUTION_REJECTED"
LIVE_TRADE_STATES = ("opening", "open", "closing", "error", "unknown")
ACCOUNT_LEVEL_MARKERS = (
    "stale or missing portfolio", "daily loss", "kill switch", "entries blocked",
    "buying power", "position cap", "orders/day", "directional:",
    "probability entry requires", "schema", "citation",
)
ACCOUNT_LEVEL_OUTCOMES = (
    "outside_session", "session_closed", "session_close_refused",
    "max_open_brackets", "max_order_legs_per_session", "entries_blocked",
    "blocked_unknown", "paused", "recovery_pending",
)


def _digest(prefix: str, payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return f"{prefix}-{hashlib.sha256(canonical.encode()).hexdigest()[:24]}"


def directional_scan_id(session_date, boundary: datetime, strategy_version: str) -> str:
    return _digest("dirscan", [session_date.isoformat(), to_utc_iso(boundary),
                               strategy_version])


def entry_decision_id(scan_id: str, ticker: str, side: str,
                      strategy_version: str) -> str:
    return _digest("direntry", [scan_id, ticker, side, strategy_version])


def _cutoff_at(value: Any, day) -> datetime | None:
    parts = str(value or "").strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
        return datetime.combine(day, datetime.min.time(), tzinfo=ET).replace(
            hour=hour, minute=minute)
    except ValueError:
        return None


def ev_clears_buffer(ev_net_bp: float | None, buffer_bp: float) -> bool:
    """Gate (d): the net payoff mean must strictly exceed the entry buffer.
    Win rate is reported for audit but is never a second threshold."""
    return ev_net_bp is not None and float(ev_net_bp) > float(buffer_bp)


def _bar_boundary(now: datetime, calendar: MarketCalendar, minutes: int) -> datetime | None:
    et = to_et(now)
    info = calendar.scheduled_session(et.date())
    open_dt, close_dt = info.open_dt(), info.close_dt()
    if open_dt is None or close_dt is None or et < open_dt:
        return None
    step = timedelta(minutes=max(1, int(minutes)))
    count = int((et - open_dt) // step)
    if count < 1:
        return None
    return min(open_dt + count * step, close_dt)


def _directional_baskets(cfg: Any, baskets) -> tuple[list[str], list[str], list[str]]:
    """(configured, enabled, ignored). A configured name must exist in
    baskets.yaml to be scanned; an unknown name is reported, never guessed."""
    raw = cfg.get("probability.directional.baskets", ["low_vol", "high_vol"])
    configured = ([str(name) for name in raw if str(name)]
                  if isinstance(raw, (list, tuple)) else [])
    known = set(baskets.basket_names())
    ordered = list(dict.fromkeys(configured))
    enabled = [name for name in ordered if name in known]
    ignored = [name for name in ordered if name not in known]
    return configured, enabled, ignored


def _instrument_types(cfg: Any) -> tuple[str, ...]:
    """The directional instrument allowlist. Missing falls back to stock+etf;
    present but unreadable or empty admits nothing, so a config mistake cannot
    silently widen the strategy to options, warrants or unknown types."""
    raw = cfg.get("probability.directional.instrument_types", ["stock", "etf"])
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(
        str(value).strip().lower() for value in raw if str(value).strip()))


def _family_by_basket(cfg: Any, enabled: list[str]) -> dict[str, str]:
    """Basket -> training family. `distribution_families` maps a family name to
    the baskets that share one window pool. A basket listed in no family is its
    own family, so an unlisted ETF class can never pool into stock windows."""
    raw = cfg.get("probability.directional.distribution_families")
    families: dict[str, str] = {}
    if isinstance(raw, dict):
        for family, members in raw.items():
            if not isinstance(members, (list, tuple)):
                continue
            for basket in members:
                name = str(basket)
                if name in enabled:
                    families.setdefault(name, str(family))
    for basket in enabled:
        families.setdefault(basket, basket)
    return families


def _inverse_etfs(cfg: Any) -> set[str]:
    """Tickers the ETF whitelist classes as inverse (plus any configured
    inverse-whitelist entry). Directional entries never open one, so the
    arrangement's `max_inverse_positions` cap cannot be approached."""
    whitelist = {str(ticker).upper() for ticker in (
        cfg.get("arrangement.etf_expression.inverse_whitelist") or [])}
    try:
        nodes = load_etfs(cfg)
    except (ConfigError, OSError, yaml.YAMLError, TypeError, ValueError) as exc:
        log.warning("ETF inverse classification unavailable (%s); using the "
                    "configured inverse whitelist only", exc)
        return whitelist
    return whitelist | {str(ticker).upper() for ticker, node in nodes.items()
                        if isinstance(node, dict) and node.get("class") == "inverse"}


class DirectionalRunner:
    def __init__(self, store: EvidenceStore, config: Any, calendar: MarketCalendar,
                 portfolio: PortfolioState, recorder: Any, baskets: BasketManager,
                 execution: ExecutionEngine, validator: ProposalValidator,
                 brackets: BracketManager, *, controls: Any = None,
                 allocator: PortfolioAllocator | None = None,
                 alert=None, now=now_utc):
        self._store = store
        self._config = config
        self._calendar = calendar
        self._portfolio = portfolio
        self._recorder = recorder
        self._baskets = baskets
        self._execution = execution
        self._validator = validator
        self._brackets = brackets
        self._controls = controls
        self._allocator = allocator
        self._now = now
        self._alert = alert or (lambda message: log.warning("%s", message))
        self._competition = CompetitionGuard(store, calendar, self._cfg(), now=now)
        self._clusters_cache: tuple[datetime, dict[str, Any]] | None = None
        self._bar_entries = 0
        self._estimator: DirectionalEstimator | None = None
        self._estimator_hash: str | None = None

    # -- helpers ---------------------------------------------------------------

    def _cfg(self) -> Any:
        return self._config.current() if hasattr(self._config, "current") else self._config

    def _version(self, cfg: Any, key: str, default: str) -> str:
        return str(cfg.get(f"probability.directional.{key}", default))

    def _estimator_for(self, cfg: Any) -> DirectionalEstimator:
        if self._estimator is None or self._estimator_hash != cfg.hash:
            self._estimator = DirectionalEstimator(self._store, cfg, now=self._now)
            self._estimator_hash = cfg.hash
        return self._estimator

    def _open_trade(self, ticker: str) -> dict[str, Any] | None:
        return next((trade for trade in self._brackets.trades()
                     if trade["ticker"] == ticker
                     and trade["state"] in LIVE_TRADE_STATES), None)

    def _legacy_position(self, ticker: str, snapshot) -> bool:
        """A broker position with no managed bracket is not adopted. Either sign
        counts: a short without a short trade is just as unmanaged as a long."""
        pos = next((p for p in snapshot.positions if p.ticker == ticker), None) \
            if snapshot is not None else None
        return (pos is not None and pos.quantity != 0
                and self._open_trade(ticker) is None)

    def _drawdown(self, equity: float) -> float:
        peak = self._store.latest("feature_snapshot", subject="equity_peak")
        value = float(peak.payload.get("equity") or 0.0) if peak is not None else 0.0
        return max(0.0, (value - equity) / value) if value > 0 else 0.0

    def _clusters(self, now: datetime) -> dict[str, Any]:
        if self._clusters_cache is None or self._clusters_cache[0] != now:
            self._clusters_cache = (now, latest_clusters(self._store, as_of=now))
        return self._clusters_cache[1]

    def _sizing_context(self, row: Any, geometry: Geometry, quote: Any,
                        snapshot, cfg: Any, now: datetime, side: str = "long"
                        ) -> tuple[SizingContext, bool, bool]:
        baskets = self._baskets.current()
        clusters = self._clusters(now)
        equity = snapshot.account.equity
        # Absolute weights so a short's exposure counts exactly like a long's
        # under every group cap; short proceeds are not long buying power.
        direct = {p.ticker: abs(p.market_val) / equity for p in snapshot.positions
                  if p.quantity != 0 and equity > 0}
        gross_weight = (sum(abs(p.market_val) for p in snapshot.positions
                            if p.quantity != 0) / equity) if equity > 0 else 0.0
        position = next((p for p in snapshot.positions if p.ticker == row.ticker), None)
        short_proceeds = sum(-p.market_val for p in snapshot.positions
                             if p.quantity < 0)
        cash = snapshot.account.cash - (short_proceeds if side == "long" else 0.0)
        cluster = clusters.get(row.ticker) or {}
        sector = row.sector or baskets.sector(row.ticker)
        theme = row.theme or baskets.theme(row.ticker)
        sector_members = tuple(t for t in baskets.tickers()
                               if sector and baskets.sector(t) == sector)
        cluster_key = cluster.get("cluster") or row.cluster
        cluster_members = tuple(cluster.get("cluster_members") or ())
        if not cluster_key:
            if sector:
                cluster_key = f"sector:{sector}"
                cluster_members = sector_members
            elif theme:
                cluster_key = f"theme:{theme}"
                cluster_members = tuple(t for t in baskets.tickers()
                                        if baskets.theme(t) == theme)
        ctx = SizingContext(
            ticker=row.ticker, basket=row.basket, equity=equity,
            cash=max(0.0, cash), price=quote.price, atr=geometry.atr,
            atr_pct=geometry.atr_pct, percentile=row.percentile, rank=row.rank,
            entry_ready=row.entry_ready, eligible=row.eligible, blocked=row.blocked,
            spread_bps=row.spread_bps,
            current_weight=(abs(position.market_val) / equity
                            if position is not None and equity > 0 else 0.0),
            gross_weight=gross_weight,
            effective_weights=look_through_weights(direct, baskets),
            cluster=cluster_key, cluster_members=cluster_members,
            sector=sector, sector_members=sector_members,
            basket_members=tuple(t for t in baskets.tickers()
                                 if primary_basket(t, baskets) == row.basket),
            basket_ceiling=float(cfg.get(f"leaderboard.ceilings.{row.basket}", 0.0)),
            eligibility_reason=row.eligibility_reason,
            block_reason=row.block_reason)
        known = cluster.get("cluster") or row.cluster

        def same_bet(other: str) -> bool:
            other_cluster = (clusters.get(other) or {}).get("cluster")
            if known and other_cluster:
                return known == other_cluster
            other_sector = sector if other == row.ticker else baskets.sector(other)
            if sector and other_sector == sector:
                return True
            other_theme = theme if other == row.ticker else baskets.theme(other)
            return bool(theme and other_theme == theme)

        correlated = any(p.ticker != row.ticker
                         and (p.quantity < 0 if side == "short" else p.quantity > 0)
                         and same_bet(p.ticker) for p in snapshot.positions)
        vol_band = cfg.get("leaderboard.conformity_profiles.high_vol.atr_pct", {}) or {}
        floor = vol_band.get("low")
        high_vol = floor is not None and geometry.atr_pct / 100.0 >= float(floor)
        return ctx, correlated, high_vol

    # -- startup ---------------------------------------------------------------

    def recover(self) -> dict[str, Any]:
        """Managed-bracket reconciliation before entries unlock."""
        return self._brackets.recover()

    def on_tick(self, *, now: datetime | None = None) -> dict[str, Any]:
        return self._brackets.poll()

    def label_pending(self, *, now: datetime | None = None) -> list[str]:
        """The directional strategy labels its own pooled windows; it never
        attaches QCA forecast labels. Kept as a no-op for the replay harness."""
        return []

    # -- one scan --------------------------------------------------------------

    def on_bar_close(self, rows: list[Any], *, now: datetime | None = None
                     ) -> dict[str, Any]:
        now = now or self._now()
        cfg = self._cfg()
        self._bar_entries = 0
        self._clusters_cache = None
        self._competition = CompetitionGuard(
            self._store, self._calendar, cfg, now=self._now)
        boundary = _bar_boundary(now, self._calendar, int(
            cfg.get("probability.bar_minutes", 15)))
        if boundary is None:
            return {"status": STATUS_NO_SCAN, "reason": "no completed bar",
                    "candidates": [], "counts": {}, "best_long": None,
                    "best_short": None, "selected_intent": None}
        session_date = to_et(boundary).date()
        strategy_version = self._version(cfg, "strategy_version", "directional-v1")
        scan_id = directional_scan_id(session_date, boundary, strategy_version)
        existing = self._store.get(scan_id)
        if existing is not None:
            payload = dict(existing.payload)
            payload["replayed"] = True
            return self._summary(payload)

        baskets = self._baskets.current()
        configured, enabled, ignored = _directional_baskets(cfg, baskets)
        family_by_basket = _family_by_basket(cfg, enabled)
        allowed_types = _instrument_types(cfg)
        inverse_etfs = _inverse_etfs(cfg)
        universe = [row for row in rows
                    if row.basket in family_by_basket and row.ticker]
        eligible = [row for row in universe if row.eligible and not row.blocked]
        families = {row.ticker: family_by_basket[row.basket] for row in universe}
        snapshot = self._portfolio.ensure_fresh()
        stale_seconds = float(cfg.get("state.state_stale_seconds", 60))
        estimator = self._estimator_for(cfg)
        dataset = estimator.load_dataset(
            session=session_date, cutoff=now,
            tickers=[row.ticker for row in universe]) if universe else None
        populations: dict[str, int] = {}
        for row in universe:
            if row.rank is not None:
                populations[row.basket] = populations.get(row.basket, 0) + 1
        estimates: dict[str, dict[str, Any]] = {}
        for row in eligible:
            if dataset is None:
                continue
            try:
                estimates[row.ticker] = estimator.estimate(
                    ticker=row.ticker, basket=row.basket, rank=row.rank,
                    population=populations.get(row.basket, 0),
                    snapshot_end=boundary, dataset=dataset, families=families)
            except (EstimateError, ValueError, KeyError) as exc:
                estimates[row.ticker] = {
                    "status": STATUS_INSUFFICIENT, "reason": str(exc),
                    "probabilities": None, "long": None, "short": None}

        deadline = boundary + timedelta(minutes=int(
            cfg.get("probability.directional.horizon_bars", 4))
            * int(cfg.get("probability.bar_minutes", 15)))
        buffer_minutes = float(cfg.get("probability.session_exit_buffer_minutes", 5))
        cutoff = _cutoff_at(cfg.get(
            "probability.directional.contest_cutoff_et", ""), session_date)
        close_dt = self._calendar.session(session_date).close_dt()
        global_gates = self._global_gates(
            cfg, snapshot, now, deadline, cutoff, buffer_minutes,
            session_date, stale_seconds)
        short_permitted, short_reason = self._short_permission(cfg)
        best_long = self._best(estimates, "long")
        best_short = self._best(estimates, "short")
        ev_buffer = float(cfg.get("probability.directional.ev_buffer_bp", 5.0))
        short_blocked = sum(
            1 for est in estimates.values()
            if self._theoretical_short(est, ev_buffer) and not short_permitted)

        prepared: dict[tuple[str, str], dict[str, Any]] = {}
        side_gates: dict[tuple[str, str], dict[str, dict[str, str]]] = {}
        gate_by_ticker: dict[str, dict[str, dict[str, str]]] = {}
        if self._first_blocking(global_gates) is None:
            for row in eligible:
                shared_gates, shared = self._name_inputs(
                    cfg, row, estimates.get(row.ticker), snapshot, now,
                    stale_seconds, dataset,
                    allowed_types=allowed_types, inverse_etfs=inverse_etfs)
                for side in (("long", "short") if short_permitted else ("long",)):
                    gates, side_summary = self._side_gates(
                        cfg, row, estimates.get(row.ticker), snapshot, now,
                        {**global_gates, **shared_gates}, shared,
                        side=side, short_permitted=short_permitted,
                        short_reason=short_reason)
                    side_gates[(row.ticker, side)] = gates
                    prepared[(row.ticker, side)] = side_summary
                gate_by_ticker[row.ticker] = side_gates[
                    (row.ticker, "long")]
        candidates: list[dict[str, Any]] = []
        if self._first_blocking(global_gates) is None:
            for row in eligible:
                est = estimates.get(row.ticker) or {}
                chosen: dict[str, Any] | None = None
                for side in (("long", "short") if short_permitted else ("long",)):
                    gates = side_gates.get((row.ticker, side))
                    if gates is None or self._first_blocking(gates) is not None:
                        continue
                    stats = est.get(side) or {}
                    ev = float(stats["ev_net_bp"])
                    # One side per ticker, highest qualifying net EV; a tie
                    # stays long because long is evaluated first.
                    if chosen is None or ev > chosen["ev"]:
                        chosen = {
                            "ticker": row.ticker, "side": side, "row": row,
                            "estimate": est, "gates": gates,
                            "summary": prepared.get((row.ticker, side)) or {},
                            "ev": ev,
                            "cost": float(stats.get("cost_bp") or 0.0)}
                if chosen is not None:
                    candidates.append(chosen)
            candidates.sort(key=lambda item: (-item["ev"], item["cost"],
                                              item["ticker"]))

        attempts: list[dict[str, Any]] = []
        selected: dict[str, Any] | None = None
        chosen_deadline = deadline
        submit_now = now
        first_blocking = self._blocking_detail(global_gates)
        status: str | None = None
        if first_blocking is not None:
            failure = self._first_blocking(global_gates)
            status = STATUS_NO_SCAN if failure in (
                "exchange_open", "horizon_fits") else STATUS_RISK
        elif not estimates:
            status = STATUS_NO_SCAN
            first_blocking = "no eligible names in the directional baskets"
        elif not any(est.get("status") == "OK" for est in estimates.values()):
            status = STATUS_INSUFFICIENT
            first_blocking = "no candidate has enough pooled history"
        elif not candidates:
            if short_blocked:
                status = STATUS_SHORT
                first_blocking = (f"best theoretical short is not executable: "
                                  f"{short_reason}")
            else:
                status = STATUS_NO_EDGE
                scored = [row for row in eligible
                          if (estimates.get(row.ticker) or {}).get("status") == "OK"]
                first_blocking = self._first_row_blocking(
                    scored or eligible, gate_by_ticker, global_gates) \
                    or "no permitted side clears the EV buffer"
        else:
            for candidate in candidates:
                decision = self._build_decision(
                    cfg, candidate, snapshot, boundary, deadline, now, scan_id,
                    session_date, dataset)
                existing_decision = self._store.get(decision["decision_id"])
                if existing_decision is not None:
                    selected = {
                        "decision_id": decision["decision_id"],
                        "ticker": candidate["ticker"], "side": candidate["side"],
                        "status": existing_decision.payload.get("status"),
                        "detail": "decision already recorded; no resubmission"}
                    status = STATUS_REJECTED
                    first_blocking = selected["detail"]
                    break
                if self._allocator is not None and self._allocator.enabled(cfg):
                    allocation_reasons: list[str] = []
                    try:
                        allocation = self._allocator.review(
                            cfg=cfg, decision=decision, candidate=candidate,
                            snapshot=snapshot,
                            open_trades=self._brackets.trades(), now=now,
                            boundary=boundary, session_date=session_date,
                            close_dt=close_dt, cutoff=cutoff,
                            buffer_minutes=buffer_minutes)
                    except Exception as exc:  # noqa: BLE001 - fail closed, no buy
                        log.exception("portfolio allocator failed for %s",
                                      candidate["ticker"])
                        allocation = None
                        allocation_reasons = [f"allocator failed: {exc}"]
                    if allocation is None:
                        self._append_decision(
                            decision, status="rejected", now=now,
                            allocation_reasons=allocation_reasons)
                        selected = {
                            "decision_id": decision["decision_id"],
                            "ticker": candidate["ticker"],
                            "side": candidate["side"], "status": "rejected",
                            "detail": "; ".join(allocation_reasons)}
                        status = STATUS_ALLOCATION_REJECTED
                        first_blocking = selected["detail"]
                        break
                    if allocation.action == "allocate":
                        try:
                            self._apply_allocation(decision, candidate, allocation)
                            chosen_deadline = allocation.deadline or deadline
                            submit_now = self._now()
                        except Exception as exc:  # noqa: BLE001 - fail closed
                            log.exception(
                                "allocator outcome could not be applied for %s",
                                candidate["ticker"])
                            reason = (f"allocator outcome could not be applied: "
                                      f"{exc}")
                            decision["allocation_id"] = allocation.allocation_id
                            decision["allocation_reasons"] = [reason]
                            self._append_decision(
                                decision, status="rejected", now=now,
                                allocation_reasons=[reason])
                            selected = {
                                "decision_id": decision["decision_id"],
                                "ticker": candidate["ticker"],
                                "side": candidate["side"], "status": "rejected",
                                "allocation_id": allocation.allocation_id,
                                "detail": reason}
                            status = STATUS_ALLOCATION_REJECTED
                            first_blocking = reason
                            break
                    else:
                        no_trade = allocation.action == "no_trade"
                        decision["allocation_id"] = allocation.allocation_id
                        decision["allocation_reasons"] = allocation.reasons
                        decision["allocation"] = self._allocation_summary(allocation)
                        self._append_decision(
                            decision,
                            status="no_trade" if no_trade else "rejected",
                            now=now)
                        selected = {
                            "decision_id": decision["decision_id"],
                            "ticker": candidate["ticker"],
                            "side": candidate["side"],
                            "status": "no_trade" if no_trade else "rejected",
                            "allocation_id": allocation.allocation_id,
                            "detail": "; ".join(allocation.reasons)}
                        status = (STATUS_ALLOCATION_NO_TRADE if no_trade
                                  else STATUS_ALLOCATION_REJECTED)
                        first_blocking = (
                            f"allocator {'no_trade' if no_trade else 'rejected'}: "
                            f"{'; '.join(allocation.reasons) or 'no reason given'}")
                        break
                self._append_decision(decision, status="pending", now=submit_now)
                result = self._validate_and_submit(
                    decision, candidate, cfg, submit_now)
                if decision.get("allocation_id"):
                    result["allocation_id"] = decision["allocation_id"]
                    result["horizon_bars"] = decision["horizon_bars"]
                attempts.append(result)
                selected = result
                if result.get("submitted"):
                    status = STATUS_ENTRY
                    first_blocking = None
                    self._bar_entries += 1
                    break
                status = STATUS_REJECTED
                first_blocking = result.get("detail") or "entry rejected"
                if not result.get("retry"):
                    break
            if status is None:
                status = STATUS_NO_EDGE
                first_blocking = first_blocking or "no candidate passed the entry gates"

        row_reports = [self._row_report(
            row, estimates.get(row.ticker),
            gate_by_ticker.get(row.ticker) or global_gates)
            for row in eligible]
        scan = {
            "scan_id": scan_id,
            "as_of": to_utc_iso(now),
            "session_date": session_date.isoformat(),
            "bar_end": to_utc_iso(boundary),
            "entry_bar_start": to_utc_iso(boundary),
            "deadline": to_utc_iso(chosen_deadline),
            "strategy_version": strategy_version,
            "model_version": self._version(cfg, "model_version", "directional-hist-v1"),
            "config_hash": cfg.hash,
            "basket_provenance": {
                "baskets_hash": baskets.hash,
                "configured": configured,
                "enabled": enabled,
                "ignored": ignored,
                "members": {name: list(baskets.baskets.get(name, ()))
                            for name in enabled},
                "instrument_types": list(allowed_types),
                "distribution_families": family_by_basket,
                "inverse_etfs": sorted(inverse_etfs),
            },
            "status": status,
            "side": (selected or {}).get("side"),
            "first_blocking_reason": first_blocking,
            "contest_cutoff_et": cfg.get(
                "probability.directional.contest_cutoff_et", ""),
            "short_permission": {"permitted": short_permitted,
                                 "reason": short_reason},
            "counts": {
                "universe": len(universe),
                "eligible": len(eligible),
                "scored": sum(1 for est in estimates.values()
                              if est.get("status") == "OK"),
                "insufficient_history": sum(
                    1 for est in estimates.values()
                    if est.get("status") != "OK"),
                "executable": len(candidates),
                "long_executable": sum(1 for candidate in candidates
                                       if candidate["side"] == "long"),
                "short_executable": sum(1 for candidate in candidates
                                        if candidate["side"] == "short"),
                "short_blocked": short_blocked,
                "entries_attempted": len(attempts),
                "submitted": sum(1 for attempt in attempts
                                 if attempt.get("submitted")),
                "filled": sum(1 for attempt in attempts
                              if attempt.get("filled")),
            },
            "gates": {name: value["status"] for name, value in global_gates.items()},
            "rows": row_reports,
            "best_long": best_long,
            "best_short": (dict(best_short, permitted=short_permitted,
                                permission_reason=short_reason)
                           if best_short else None),
            "selected_intent": selected,
            "attempts": attempts,
            "fit": {
                "cutoff": to_utc_iso(now),
                "training_bars": dataset.bar_count if dataset else 0,
                "pool": len(universe),
                "root_minimum": {
                    "windows": int(cfg.get(
                        "probability.directional.min_root_windows", 60)),
                    "sessions": int(cfg.get(
                        "probability.directional.min_root_sessions", 10)),
                },
            },
        }
        self._store.append(
            "directional_scan", scan, producer="directional_runner",
            subject=session_date.isoformat(), effective_at=boundary, recorded_at=now,
            id=scan_id)
        return self._summary(scan)

    # -- gates -----------------------------------------------------------------

    def _global_gates(self, cfg: Any, snapshot, now: datetime, deadline: datetime,
                      cutoff: datetime | None, buffer_minutes: float,
                      session_date, stale_seconds: float
                      ) -> dict[str, dict[str, str]]:
        pin = str(cfg.get("broker.paper_acc_id", "") or "")
        close_dt = self._calendar.session(session_date).close_dt()
        buffer = timedelta(minutes=buffer_minutes)
        caps = entry_caps_report(
            self._store, cfg, self._calendar, now, bar_entries=self._bar_entries)
        gates: dict[str, dict[str, str]] = {}

        def put(name: str, ok: bool | None, detail: str = "") -> None:
            status = "not_evaluated" if ok is None else ("passed" if ok else "failed")
            gates[name] = {"gate": name, "status": status, "detail": detail}

        blocked = (self._controls is not None
                   and self._controls.control_state.entries_blocked())
        put("account_pinned", bool(pin), f"paper account {pin or 'UNSET'}")
        put("operator_clear", not blocked,
            "operator pause/kill active" if blocked else "entries permitted")
        regular = self._calendar.is_regular_session(now)
        put("exchange_open", regular,
            "regular session" if regular else "outside the regular session")
        put("contest_cutoff", cutoff is not None,
            (f"cutoff {cutoff.strftime('%H:%M')} ET" if cutoff is not None else
             "contest cutoff is not documented; set "
             "probability.directional.contest_cutoff_et"))
        fits_close = (close_dt is not None and now < deadline
                      and deadline + buffer <= close_dt)
        fits_cutoff = cutoff is not None and deadline + buffer <= cutoff
        close_detail = (f"deadline {deadline.strftime('%H:%M')} ET, close buffer "
                        f"{buffer_minutes:g}m" if close_dt is not None
                        else "session close unavailable")
        if cutoff is None:
            close_detail += "; no contest cutoff"
        put("horizon_fits", fits_close and (cutoff is None or fits_cutoff),
            close_detail)
        fresh = snapshot is not None and snapshot.is_fresh(now, stale_seconds)
        put("fresh_portfolio", fresh,
            "portfolio snapshot fresh" if fresh else "stale or missing portfolio")
        put("order_budget", self._competition.order_budget_available(),
            f"{self._competition.executed_orders_today()} executed orders today")
        if fresh:
            loss = self._validator.daily_loss_blocked(snapshot)
            kill = self._validator.kill_switch_blocked(snapshot)
            put("daily_loss", not loss, "daily loss stop active" if loss else "")
            put("drawdown", not kill,
                "drawdown kill switch active" if kill else "")
        else:
            put("daily_loss", None, "portfolio unavailable")
            put("drawdown", None, "portfolio unavailable")
        unknown = self._brackets.entries_blocked()
        put("unknown_orders", not unknown,
            "unresolved order state blocks entries" if unknown else "")
        put("entry_caps", caps["allowed"], "; ".join(caps["reasons"]))
        return gates

    def _name_inputs(self, cfg: Any, row: Any, estimate: dict[str, Any] | None,
                     snapshot, now: datetime, stale_seconds: float,
                     dataset, *, allowed_types: tuple[str, ...] = ("stock", "etf"),
                     inverse_etfs: set[str] | None = None,
                     ) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
        """Facts shared by every side of one name: metadata, eligibility, quote
        freshness, history, stop geometry and the citation bar."""
        gates: dict[str, dict[str, str]] = {}
        ticker = row.ticker

        def put(name: str, ok: bool | None, detail: str = "") -> None:
            status = "not_evaluated" if ok is None else ("passed" if ok else "failed")
            gates[name] = {"gate": name, "status": status, "detail": detail}

        est = estimate or {}
        info = snapshot.instruments.get(ticker) if snapshot is not None else None
        quote = snapshot.quotes.get(ticker) if snapshot is not None else None
        metadata_age = ((now - info.timestamp).total_seconds()
                        if info is not None else None)
        stale_metadata = float(self._competition.rules.instrument_stale_seconds)
        put("fresh_metadata",
            metadata_age is not None and metadata_age <= stale_metadata,
            f"metadata age {metadata_age:.0f}s" if metadata_age is not None
            else "instrument metadata unavailable")
        if quote is not None:
            eligible, why = instrument_eligibility(info, quote.price,
                                                   self._competition.rules, now)
        else:
            eligible, why = instrument_eligibility(
                info, 0.0, self._competition.rules, now)
        type_ok = info is not None and info.instrument_type in allowed_types
        type_detail = ("" if type_ok else
                       f"instrument type "
                       f"{getattr(info, 'instrument_type', None)!r} is not in "
                       f"{list(allowed_types)}")
        put("instrument_eligible", eligible and type_ok, why or type_detail)
        inverse = (inverse_etfs or set()) & {ticker.upper()}
        put("inverse_etf", not inverse,
            "inverse ETF: the directional sleeve never opens one"
            if inverse else "")
        put("leaderboard_row", bool(row.eligible and not row.blocked),
            row.block_reason or row.eligibility_reason)
        quote_age = (now - quote.timestamp).total_seconds() if quote is not None else None
        put("fresh_quote", quote_age is not None and quote_age <= stale_seconds,
            f"quote age {quote_age:.0f}s" if quote_age is not None else "no quote")
        history_ok = est.get("status") == "OK"
        put("history", history_ok, self._estimate_reason(estimate))
        bars = self._recorder.completed(ticker, limit=400, now=now)
        geometry = None
        geometry_error = ""
        if bars:
            try:
                geometry = build_directional_geometry(bars, cfg)
            except GeometryError as exc:
                geometry_error = str(exc)
        else:
            geometry_error = "no completed bars for stop geometry"
        bar_id = (dataset.citation_bar_ids.get(ticker)
                  if dataset is not None else None)
        valid = (history_ok and geometry is not None and quote is not None
                 and quote.price > 0 and bar_id is not None)
        put("valid_inputs", valid,
            geometry_error or ("" if valid else
                               "no bar recorded before the decision instant"))
        prepared = {"geometry": geometry, "quote": quote, "bar_id": bar_id,
                    "evidence_id": bar_id, "info": info, "bars": bars}
        return gates, prepared

    def _side_gates(self, cfg: Any, row: Any, estimate: dict[str, Any] | None,
                    snapshot, now: datetime,
                    shared_gates: dict[str, dict[str, str]],
                    shared: dict[str, Any], *, side: str, short_permitted: bool,
                    short_reason: str
                    ) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
        """Costs, permission, EV, sizing and cash differ by side, so each side
        gets its own gate set and its own sizing derived from the same shared
        inputs."""
        gates = dict(shared_gates)
        ticker = row.ticker

        def put(name: str, ok: bool | None, detail: str = "") -> None:
            status = "not_evaluated" if ok is None else ("passed" if ok else "failed")
            gates[name] = {"gate": name, "status": status, "detail": detail}

        est = estimate or {}
        stats = est.get(side) or {}
        put("costs_supported", bool(stats.get("supported")),
            stats.get("reason") or "")
        permitted = side == "long" or short_permitted
        put("side_permitted", permitted, "" if permitted else short_reason)
        ev_buffer = float(cfg.get("probability.directional.ev_buffer_bp", 5.0))
        ev = stats.get("ev_net_bp")
        put("ev_buffer", ev_clears_buffer(ev, ev_buffer),
            f"{side} EV net {ev} bp vs buffer {ev_buffer} bp")
        quote = shared.get("quote")
        info = shared.get("info")
        geometry = shared.get("geometry")
        quote_price = quote.price if quote is not None else 0.0
        sizing = None
        if geometry is not None and quote is not None and snapshot is not None \
                and snapshot.account.equity > 0:
            ctx, correlated, high_vol = self._sizing_context(
                row, geometry, quote, snapshot, cfg, now, side)
            room = competition_headroom(self._competition.rules, ticker, snapshot)
            lot_size = int((info.lot_size if info is not None else 1) or 1)
            sizing = size_entry(
                config=cfg, ctx=ctx, sl_bp=geometry.sl_bp,
                confidence=float(cfg.get("probability.directional.sizing_confidence", 0.5)),
                correlated=correlated, high_volatility=high_vol,
                drawdown=self._drawdown(snapshot.account.equity),
                competition_room=room, lot_size=lot_size, side=side)
        sizing_ok = sizing is not None and not sizing.get("blocked")
        put("deterministic_sizing", sizing_ok,
            (sizing or {}).get("blocked_reason") or "")
        quantity = float((sizing or {}).get("quantity") or 0.0)
        notional = quantity * quote_price
        minimum = float(cfg.get("risk.min_trade_notional", 50))
        put("min_notional", quantity > 0 and notional >= minimum,
            f"order notional {notional:.2f} vs minimum {minimum:.2f}")
        if snapshot is None:
            put("buying_power", None, "portfolio unavailable")
            put("exposure", None, "portfolio unavailable")
            put("correlation", None, "portfolio unavailable")
        elif not sizing_ok:
            put("buying_power", None, "sizing unavailable")
            put("exposure", None, "sizing unavailable")
            put("correlation", None, "sizing unavailable")
        else:
            if side == "long":
                reserve = self._competition.cost_reserve(notional)
                needed = notional + reserve
                short_proceeds = sum(-p.market_val for p in snapshot.positions
                                     if p.quantity < 0)
                available_cash = max(0.0, snapshot.account.cash - short_proceeds)
                put("buying_power", needed <= available_cash,
                    f"need {needed:.2f} (incl. {reserve:.2f} reserve), "
                    f"cash {available_cash:.2f} net of short proceeds "
                    f"{short_proceeds:.2f}")
            else:
                put("buying_power", True,
                    "sell-to-open; short proceeds are not counted as free cash")
            position_cap = self._competition.position_cap_breach(ticker, snapshot)
            single = self._competition.single_stock_breach(
                ticker, snapshot, notional)
            put("exposure", not position_cap and not single,
                "position cap reached" if position_cap else
                f"weight after add "
                f"{self._competition.single_stock_weight(ticker, snapshot, notional):.3f}"
                if single else "")
            breach = self._validator.factor_breach(
                ticker, float(sizing.get("target_weight") or 0.0), snapshot)
            put("correlation", breach is None, breach or "")
        ticker_blocked = ticker in self._execution.blocked_tickers
        put("unknown_orders", not ticker_blocked,
            "unknown order state for this ticker" if ticker_blocked else "")
        duplicate = self._open_trade(ticker) is not None \
            or self._legacy_position(ticker, snapshot)
        put("duplicate_position", not duplicate,
            "open bracket or unmanaged broker position" if duplicate else "")
        return gates, {**shared, "sizing": sizing}

    def _short_permission(self, cfg: Any) -> tuple[bool, str]:
        """Shorting is shipped OFF and needs three independent operator facts:
        the feature switch, a positive borrow rate and a verified capability
        flag. No runtime probe and no order is ever placed to discover these."""
        if not bool(cfg.get("probability.directional.shorts_enabled", False)):
            return False, ("shorts are disabled "
                           "(probability.directional.shorts_enabled is false)")
        borrow = cfg.get("probability.directional.short_borrow_bp_per_day", None)
        try:
            borrow_ok = borrow is not None and float(borrow) > 0
        except (TypeError, ValueError):
            borrow_ok = False
        if not borrow_ok:
            return False, ("short borrow cost is not configured "
                           "(short_borrow_bp_per_day must be positive)")
        if not bool(cfg.get(
                "probability.directional.short_capability_verified", False)):
            return False, ("short capability has not been verified by the "
                           "operator (short_capability_verified is false)")
        return True, "short execution enabled by explicit operator configuration"

    # -- decisions -------------------------------------------------------------

    def _apply_allocation(self, decision: dict[str, Any],
                          candidate: dict[str, Any],
                          allocation: Any) -> None:
        """Adopt the portfolio manager's decision: it may downsize, retain or
        upsize inside the hard envelope and pick a calibrated horizon; the ATR
        stop and time exit are rebuilt for that horizon before validation."""
        sizing = dict(decision.get("sizing") or {})
        for key in ("target_weight", "quantity", "actual_notional",
                    "actual_risk_usd", "target_risk_usd", "binding",
                    "allocation_requested_weight", "allocation_max_weight"):
            if key in sizing:
                sizing[f"deterministic_{key}"] = sizing[key]
        sizing["target_weight"] = allocation.target_weight
        sizing["quantity"] = allocation.quantity
        sizing["actual_notional"] = allocation.notional
        sizing["actual_risk_usd"] = allocation.risk_usd
        sizing["allocation_id"] = allocation.allocation_id
        sizing["requested_weight"] = allocation.requested_weight
        sizing["size_action"] = allocation.size_action
        sizing["allocation_max_weight"] = allocation.max_weight
        decision["sizing"] = sizing
        decision["horizon_bars"] = allocation.horizon_bars
        decision["deadline"] = to_utc_iso(allocation.deadline)
        decision["stop_bp"] = allocation.geometry.sl_bp
        decision["allocation_id"] = allocation.allocation_id
        decision["size_action"] = allocation.size_action
        decision["allocation"] = self._allocation_summary(allocation)
        decision["gates"] = list(decision.get("gates") or []) + [{
            "gate": "allocation", "status": "passed",
            "detail": (f"portfolio manager {allocation.size_action} to "
                       f"{allocation.target_weight:.4f} "
                       f"({allocation.allocation_id})")}]
        summary = candidate.setdefault("summary", {})
        summary["geometry"] = allocation.geometry
        summary["sizing"] = sizing

    @staticmethod
    def _allocation_summary(allocation: Any) -> dict[str, Any]:
        return {
            "allocation_id": allocation.allocation_id,
            "action": allocation.action,
            "size_action": allocation.size_action,
            "requested_weight": allocation.requested_weight,
            "max_weight": allocation.max_weight,
            "target_weight": allocation.target_weight,
            "horizon_bars": allocation.horizon_bars,
            "deadline": (to_utc_iso(allocation.deadline)
                         if allocation.deadline is not None else None),
            "geometry_hash": (allocation.geometry.geometry_hash
                              if allocation.geometry is not None else None),
            "stop_bp": (allocation.geometry.sl_bp
                        if allocation.geometry is not None else None),
            "quantity": allocation.quantity,
            "notional": allocation.notional,
            "risk_usd": allocation.risk_usd,
            "cited_evidence_ids": list(allocation.cited_evidence_ids),
            "rationale": allocation.rationale,
            "reasons": list(allocation.reasons),
            "request_hash": allocation.request_hash,
        }

    def _build_decision(self, cfg: Any, candidate: dict[str, Any], snapshot,
                        boundary: datetime, deadline: datetime, now: datetime,
                        scan_id: str, session_date, dataset) -> dict[str, Any]:
        row = candidate["row"]
        side = candidate["side"]
        estimate = candidate["estimate"]
        prepared = candidate["summary"]
        strategy_version = self._version(cfg, "strategy_version", "directional-v1")
        decision_id = entry_decision_id(scan_id, row.ticker, side, strategy_version)
        stats = estimate[side]
        sizing = prepared.get("sizing") or {}
        quote = snapshot.quotes[row.ticker]
        ttl = float(cfg.get("probability.directional.decision_ttl_seconds", 900))
        gates = [candidate["gates"][name] for name in DIRECTIONAL_REQUIRED_GATES]
        return {
            "decision_id": decision_id,
            "scan_id": scan_id,
            "as_of": to_utc_iso(now),
            "expires_at": to_utc_iso(now + timedelta(seconds=ttl)),
            "session_date": session_date.isoformat(),
            "bar_end": to_utc_iso(boundary),
            "entry_bar_start": to_utc_iso(boundary),
            "deadline": to_utc_iso(deadline),
            "account_id": str(cfg.get("broker.paper_acc_id", "")),
            "strategy_version": strategy_version,
            "model_version": self._version(cfg, "model_version", "directional-hist-v1"),
            "geometry_version": self._version(
                cfg, "geometry_version", "directional-atr-stop-v1"),
            "exit_policy": self._version(
                cfg, "exit_policy", "protective_stop_time_exit_no_target"),
            "config_hash": cfg.hash,
            "ticker": row.ticker,
            "side": side,
            "action": "short" if side == "short" else "buy",
            "basket": row.basket,
            "rank": row.rank,
            "tercile": estimate.get("tercile"),
            "segment": (estimate.get("root_key") or {}).get("segment"),
            "spy_sign": (estimate.get("root_key") or {}).get("spy_sign"),
            "quote_price": quote.price,
            "stop_bp": (prepared.get("geometry").sl_bp
                        if prepared.get("geometry") is not None else None),
            "horizon_bars": int(cfg.get("probability.directional.horizon_bars", 4)),
            "estimate": {
                "probabilities": estimate.get("probabilities"),
                "root": estimate.get("root"),
                "cell": estimate.get("cell"),
                "weight": estimate.get("weight"),
                "fallback": estimate.get("fallback"),
                "long": estimate.get("long"),
                "short": estimate.get("short"),
                "fit_cutoff": estimate.get("fit_cutoff"),
                "training": estimate.get("training"),
                "input_ids": estimate.get("input_ids"),
                "selection_bias": estimate.get("selection_bias"),
            },
            "costs": {
                "entry_bp": cfg.get("probability.costs.entry_bp"),
                "stop_exit_bp": cfg.get("probability.costs.stop_exit_bp"),
                "time_exit_bp": cfg.get("probability.costs.time_exit_bp"),
                "borrow_bp_per_day": cfg.get(
                    "probability.directional.short_borrow_bp_per_day"),
                "exit_policy": self._version(
                    cfg, "exit_policy", "protective_stop_time_exit_no_target"),
            },
            "sizing": sizing,
            "gates": gates,
            "status": "pending",
            "evidence_id": prepared.get("evidence_id"),
        }

    def _append_decision(self, payload: dict[str, Any], *, status: str,
                         now: datetime, supersedes: str | None = None,
                         **changes: Any) -> str:
        body = {**payload, **changes, "status": status}
        kwargs = {"id": payload["decision_id"]} if supersedes is None else {}
        return self._store.append(
            "entry_decision", body, producer="directional_runner",
            subject=payload["ticker"], effective_at=parse_utc(payload["as_of"]),
            recorded_at=now, supersedes=supersedes, **kwargs)

    def _validate_and_submit(self, decision: dict[str, Any],
                             candidate: dict[str, Any], cfg: Any,
                             now: datetime) -> dict[str, Any]:
        row = candidate["row"]
        short = candidate["side"] == "short"
        order_side = "sell" if short else "buy"
        sizing = decision.get("sizing") or {}
        evidence_id = decision.get("evidence_id")
        proposal = {
            "action": "short" if short else "buy",
            "ticker": row.ticker,
            "target_weight": float(sizing.get("target_weight") or 0.0),
            "thesis": (f"deterministic directional "
                       f"{'short' if short else 'long'}: net EV "
                       f"{candidate['ev']:.1f} bp over "
                       f"{(decision.get('estimate') or {}).get('training', {}).get('windows', 0)} "
                       f"pooled windows"),
            "thesis_evidence_ids": [evidence_id] if evidence_id else [],
            "invalidation": (f"protective stop or {decision['horizon_bars']}-bar "
                             f"time exit"),
            "horizon": f"{decision['horizon_bars']} bars",
            "confidence": float(cfg.get("probability.directional.sizing_confidence", 0.5)),
            "cited_evidence_ids": [evidence_id] if evidence_id else [],
            "reference_price": decision["quote_price"],
            "directional_decision_id": decision["decision_id"],
        }
        validation = self._validator.validate(
            proposal, decision["decision_id"], now, expected_ticker=row.ticker)
        if not validation.approved:
            reasons = list(validation.reasons)
            self._append_decision(
                decision, status="rejected", now=now,
                supersedes=decision["decision_id"], validation_reasons=reasons)
            self._alert(f"{row.ticker}: directional entry rejected after validation: "
                        f"{'; '.join(reasons)}")
            retry = not any(marker in reason
                            for reason in reasons
                            for marker in ACCOUNT_LEVEL_MARKERS)
            return {"ticker": row.ticker, "side": candidate["side"],
                    "decision_id": decision["decision_id"], "submitted": False,
                    "reasons": reasons, "retry": retry,
                    "detail": "; ".join(reasons)}
        orders = [order for order in validation.orders
                  if order.get("side") == order_side]
        if not orders:
            self._append_decision(
                decision, status="no_action", now=now,
                supersedes=decision["decision_id"],
                detail="validator sized no order at the current price")
            return {"ticker": row.ticker, "side": candidate["side"],
                    "decision_id": decision["decision_id"], "submitted": False,
                    "retry": False, "detail": "validator sized no order"}
        quantity = float(orders[0]["quantity"])
        price = float(orders[0]["price"])
        authorized_id = self._append_decision(
            decision, status="authorized", now=now,
            supersedes=decision["decision_id"], authorized_quantity=quantity,
            validator_price=price)
        prepared = candidate.get("summary") or {}
        geometry = prepared.get("geometry")
        result = self._brackets.open_trade(
            forecast_id=decision["decision_id"], ticker=row.ticker,
            quantity=quantity, geometry=geometry,
            planned_entry_price=price,
            session_date=decision["session_date"],
            deadline=parse_utc(decision["deadline"]),
            extra_trigger={"directional_decision_id": decision["decision_id"]},
            reason=f"directional {candidate['side']} EV {candidate['ev']:.1f}bp",
            side=order_side)
        outcome = str(result.get("outcome"))
        unknown = outcome == "unknown"
        filled = outcome in ("filled", "partially_filled")
        failed = outcome in (
            "rejected", "no_quantity", "paused", "blocked_unknown",
            "recovery_pending", "no_reference_price", "entries_blocked",
            "outside_session", "session_closed", "session_close_refused",
            "max_open_brackets", "open_bracket_exists",
            "max_order_legs_per_session", "no_quote")
        submitted = not failed and not unknown
        self._append_decision(
            decision, status=("unknown" if unknown else
                              "filled" if filled else
                              "submitted" if submitted else "rejected"),
            now=now, supersedes=authorized_id,
            broker_outcome=outcome, trade_id=result.get("trade_id"),
            client_order_id=result.get("client_order_id"),
            execution_decision_id=result.get("decision_id"),
            quantity=quantity)
        if not submitted:
            self._alert(f"{row.ticker}: directional entry not submitted ({outcome})")
        return {"ticker": row.ticker, "side": candidate["side"],
                "decision_id": decision["decision_id"],
                "trade_id": result.get("trade_id"),
                "client_order_id": result.get("client_order_id"),
                "outcome": outcome, "submitted": submitted, "filled": filled,
                "unknown": unknown, "quantity": quantity,
                "retry": outcome not in ACCOUNT_LEVEL_OUTCOMES,
                "detail": ("" if submitted else
                           ("submission outcome unknown; reconciliation required"
                            if unknown else f"bracket outcome {outcome}"))}

    # -- reporting -------------------------------------------------------------

    def _row_report(self, row: Any, estimate: dict[str, Any] | None,
                    gates: dict[str, dict[str, str]]) -> dict[str, Any]:
        est = estimate or {}
        failed = self._first_blocking(gates)
        return {
            "ticker": row.ticker, "basket": row.basket, "rank": row.rank,
            "estimate_status": est.get("status", "NOT_SCORED"),
            "probabilities": est.get("probabilities"),
            "fallback": est.get("fallback"),
            "training": est.get("training"),
            "long": self._compact_side(est.get("long")),
            "short": self._compact_side(est.get("short")),
            "gates": {name: value["status"] for name, value in gates.items()},
            "first_blocking": self._blocking_detail(gates) if failed else None,
            "reason": self._estimate_reason(estimate),
        }

    @staticmethod
    def _compact_side(stats: dict[str, Any] | None) -> dict[str, Any] | None:
        if not stats:
            return None
        return {key: stats.get(key) for key in (
            "supported", "p_net_profit", "ev_net_bp", "ev_gross_bp",
            "cost_bp", "windows", "sessions", "reason", "audit")}

    @staticmethod
    def _estimate_reason(estimate: dict[str, Any] | None) -> str:
        if not estimate:
            return "not scored (no eligible row)"
        if estimate.get("status") == "OK":
            return ""
        return estimate.get("reason") or "insufficient history"

    @staticmethod
    def _first_row_blocking(eligible: list[Any],
                            gate_by_ticker: dict[str, dict[str, dict[str, str]]],
                            global_gates: dict[str, dict[str, str]]) -> str | None:
        for row in eligible:
            gates = gate_by_ticker.get(row.ticker) or global_gates
            detail = DirectionalRunner._blocking_detail(gates)
            if detail:
                return f"{row.ticker}: {detail}"
        return None

    @staticmethod
    def _first_blocking(gates: dict[str, dict[str, str]]) -> str | None:
        for name in DIRECTIONAL_REQUIRED_GATES:
            gate = gates.get(name)
            if gate is not None and gate["status"] != "passed":
                return name
        for name, gate in gates.items():
            if gate["status"] != "passed":
                return name
        return None

    @classmethod
    def _blocking_detail(cls, gates: dict[str, dict[str, str]]) -> str | None:
        name = cls._first_blocking(gates)
        if name is None:
            return None
        detail = (gates.get(name) or {}).get("detail") or ""
        return f"{name}: {detail}" if detail else name

    @staticmethod
    def _theoretical_short(estimate: dict[str, Any], ev_buffer: float) -> bool:
        if estimate.get("status") != "OK":
            return False
        probabilities = estimate.get("probabilities") or {}
        if (probabilities.get("p_down") or 0.0) <= (probabilities.get("p_up") or 0.0):
            return False
        stats = estimate.get("short") or {}
        if stats.get("supported"):
            return float(stats.get("ev_net_bp") or -1e9) > ev_buffer
        return float(stats.get("ev_gross_bp") or -1e9) > ev_buffer

    @staticmethod
    def _best(estimates: dict[str, dict[str, Any]], side: str
              ) -> dict[str, Any] | None:
        best = None
        best_score = None
        for ticker, estimate in estimates.items():
            stats = estimate.get(side) or {}
            if not stats:
                continue
            probabilities = estimate.get("probabilities")
            supported = bool(stats.get("supported"))
            if side == "short":
                score = ((probabilities or {}).get("p_down")
                         if probabilities else None)
            else:
                score = stats.get("ev_net_bp") if supported else None
            if score is None:
                continue
            if best is None or float(score) > float(best_score):
                best = {"ticker": ticker, "supported": supported,
                        "ev_net_bp": stats.get("ev_net_bp"),
                        "gross_bp": stats.get("ev_gross_bp"),
                        "cost_bp": stats.get("cost_bp"),
                        "p_net_profit": stats.get("p_net_profit"),
                        "windows": stats.get("windows"),
                        "sessions": stats.get("sessions"),
                        "probabilities": probabilities,
                        "fallback": estimate.get("fallback"),
                        "reason": stats.get("reason")}
                best_score = score
        return best

    @staticmethod
    def _summary(scan: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": scan.get("status"),
            "reason": scan.get("first_blocking_reason"),
            "side": scan.get("side"),
            "scan_id": scan.get("scan_id"),
            "bar_end": scan.get("bar_end"),
            "counts": scan.get("counts"),
            "best_long": scan.get("best_long"),
            "best_short": scan.get("best_short"),
            "selected_intent": scan.get("selected_intent"),
            "candidates": [row.get("ticker") for row in scan.get("rows", [])
                           if row.get("estimate_status") == "OK"],
            "replayed": scan.get("replayed", False),
        }
