"""Bar-replay harness (plan P8) — calibration without a live account.

Drives the REAL runtime steps over recorded bars and news with a virtual clock
and a spread+slippage fill model, so two parameter sets are compared on identical
data through identical code. Nothing here connects to a broker, and every run
gets its own in-memory store: a replay can never touch the live evidence or the
paper account.

It extends the two existing evaluation tools instead of replacing them:
`measurement.VirtualBook` is the buy-and-hold control arm priced from the same
recorded quotes, and `harness.EvalHarness` still owns the labeled news/LLM
evaluation. Scripted forecasts and bar-close execution test runtime mechanics,
not forecast skill, intrabar protection, or trading edge.

No parameter change ships without a logged comparison — `compare_configs`
appends the report, the two config hashes and the exact changed keys to
data/replay-comparisons.jsonl.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .bars import READ_ALL, newest_bars_by_end
from .baskets import BasketManager, BasketSnapshot, resolve_baskets_path
from .broker.fake import FakeBroker
from .broker.rate_limit import RateLimiter
from .broker.session import BrokerSession
from .broker.types import Bar, BrokerError, InstrumentInfo, OrderRequest, Quote
from .calendar import MarketCalendar
from .clock import now_utc, parse_utc, to_et, to_utc_iso
from .config import DEFAULT_CONFIG_PATH, ConfigManager, ConfigSnapshot
from .interpret import BudgetLedger, QcaClient, UnconfiguredTransport
from .measurement import VirtualBook, generate_digest, returns_by_day, strategy_minus_control
from .runtime import REPO_ROOT, Runtime
from .store.store import EvidenceStore

log = logging.getLogger(__name__)

DEFAULT_COMPARISON_LOG = REPO_ROOT / "data" / "replay-comparisons.jsonl"


class ReplayClock:
    """Virtual wall clock: the replay advances it bar by bar, never backwards."""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def set(self, when: datetime) -> None:
        if when < self.now:
            raise ValueError(f"replay clock cannot go backwards: {when} < {self.now}")
        self.now = when

    def advance(self, **kwargs: float) -> None:
        self.set(self.now + timedelta(**kwargs))


class ReplayBroker(FakeBroker):
    """The transport protocol over recorded bars, with a pessimistic fill model.

    Prices, klines and books are all derived from the recorded bars at the
    virtual clock, so no future bar can leak into a quote, a feature or a fill.
    A buy crosses the ask plus slippage, a sell hits the bid minus slippage, and
    a limit that does not reach the book rests instead of filling at the mid.
    """

    def __init__(self, bars: Mapping[str, Sequence[Bar]], *, cash: float = 100_000.0,
                 spread_bps: float = 5.0, slippage_bps: float = 5.0,
                 fee_per_order: float = 0.0,
                 instruments: dict[str, dict] | None = None,
                 now: Callable[[], datetime] = now_utc):
        super().__init__(cash=cash, prices={t: bs[0].close for t, bs in bars.items() if bs},
                         reports_fees=True, fee_per_order=fee_per_order,
                         spread_bps=spread_bps, instruments=instruments, now=now)
        self._replay_bars = {t: sorted(bs, key=lambda b: b.end) for t, bs in bars.items()}
        self.slippage_bps = float(slippage_bps)

    # -- recorded market data ----------------------------------------------------

    def _completed(self, ticker: str) -> list[Bar]:
        now = self._now()
        return [replace(b, completed=True) for b in self._replay_bars.get(ticker, ())
                if b.end <= now]

    def close_at(self, ticker: str, when: datetime) -> float | None:
        for bar in reversed(self._replay_bars.get(ticker, ())):
            if bar.end <= when:
                return bar.close
        return None

    def _sync_prices(self) -> None:
        for ticker in self._replay_bars:
            close = self.close_at(ticker, self._now())
            if close is None:
                self._prices.pop(ticker, None)
            else:
                self._prices[ticker] = close

    def get_quote(self, ticker: str) -> Quote:
        self._require_up()
        self._sync_prices()
        bars = self._completed(ticker)
        if not bars:
            raise BrokerError(f"no completed recorded bar for {ticker}")
        return Quote(ticker=ticker, price=bars[-1].close, volume=bars[-1].volume,
                     timestamp=bars[-1].end, quote_type="replay_bar")

    def get_instrument_info(self, tickers: list[str]) -> list[InstrumentInfo]:
        self._require_up()
        self._sync_prices()
        out = []
        for ticker in tickers:
            if ticker not in self._prices:
                continue  # no recorded price ⇒ eligibility fails closed
            meta = self._instruments.get(ticker, {})
            out.append(InstrumentInfo(
                ticker=ticker,
                instrument_type=meta.get("instrument_type", "stock"),
                market_cap=float(meta.get("market_cap", 10_000_000_000.0)),
                sec_status=meta.get("sec_status", "NORMAL"),
                suspended=bool(meta.get("suspended", False)),
                lot_size=int(meta.get("lot_size", 1)),
                timestamp=self._now(),
            ))
        return out

    def get_cur_bars(self, ticker: str, num: int = 30, *, autype: int = 1,
                     extended_time: int = 0) -> list[Bar]:
        self._require_up()
        bars = self._completed(ticker)
        if not bars:
            raise BrokerError(f"no kline history for {ticker}")
        return bars[-max(1, int(num)):]

    def get_history_bars(self, ticker: str, *, end: date, start: date | None = None,
                         num: int = 370, autype: int = 1,
                         extended_time: int = 0) -> list[Bar]:
        self._require_up()
        out = [b for b in self._completed(ticker)
               if to_et(b.end).date() <= end
               and (start is None or to_et(b.end).date() >= start)]
        return out[-max(1, int(num)):]

    def get_order_book(self, ticker: str):
        self._require_up()
        self._sync_prices()
        return super().get_order_book(ticker)

    # -- fills -------------------------------------------------------------------

    def submit_order(self, req: OrderRequest):
        self._require_up()
        self._sync_prices()
        return super().submit_order(req)

    def execution_price(self, req: OrderRequest, price: float) -> float | None:
        book = self.get_order_book(req.ticker)
        ask = book.ask if book.ask is not None else price
        bid = book.bid if book.bid is not None else price
        slip = price * self.slippage_bps / 10_000.0
        limit = req.limit_price if req.order_type == "marketable_limit" else None
        if req.side == "buy":
            if limit is not None and limit < ask:
                return None  # a limit below the ask rests; it never buys the mid
            return min(ask + slip, limit) if limit is not None else ask + slip
        if limit is not None and limit > bid:
            return None
        return max(bid - slip, limit) if limit is not None else bid - slip

    def get_account(self):
        self._sync_prices()
        return super().get_account()

    def get_positions(self):
        self._sync_prices()
        return super().get_positions()


class _ReplayBaskets:
    """The real basket classification restricted to the recorded names, so a
    three-stock replay does not score (and fail) twenty unrecorded ones."""

    def __init__(self, snapshot: BasketSnapshot):
        self._snapshot = snapshot

    def current(self) -> BasketSnapshot:
        return self._snapshot


def _restrict_baskets(manager: BasketManager, tickers: Iterable[str],
                      pinned: Mapping[str, Iterable[str]] | None = None) -> _ReplayBaskets:
    """`pinned` replaces file membership so a scenario keeps the classification
    it was written against after discovery rotates the live baskets."""
    keep = set(tickers)
    values = manager.current().values
    specs = (values.get("baskets") or {}) if pinned is None else {
        name: {"label": name, "tickers": list(names)} for name, names in pinned.items()}
    baskets = {name: {**spec, "tickers": [t for t in (spec.get("tickers") or []) if t in keep]}
               for name, spec in specs.items()}
    restricted = {**values,
                  "baskets": {name: spec for name, spec in baskets.items() if spec["tickers"]},
                  "labels": {t: v for t, v in (values.get("labels") or {}).items() if t in keep},
                  "etf_holdings": {t: v for t, v in (values.get("etf_holdings") or {}).items()
                                   if t in keep}}
    return _ReplayBaskets(BasketSnapshot(restricted))


class BarReplay:
    """One recorded path through the live code. `news` items are
    `{"at": datetime, "item": feed_item_payload, "interpretation": payload|None}`;
    a recorded interpretation is seeded verbatim (deterministic, no LLM call),
    otherwise the item runs the real laya → interpretation → trigger path."""

    def __init__(self, bars: Mapping[str, Sequence[Bar]], *,
                 config: ConfigSnapshot | None = None,
                 news: Sequence[dict[str, Any]] = (),
                 capital: float | None = None,
                 client: QcaClient | None = None,
                 transport: Any = None,
                 spread_bps: float | None = None,
                 slippage_bps: float | None = None,
                 fee_per_order: float | None = None,
                 instruments: dict[str, dict] | None = None,
                 start_at: datetime | None = None,
                 broker_type: type[ReplayBroker] = ReplayBroker,
                 baskets: Mapping[str, Iterable[str]] | None = None,
                 http_get: Callable[..., bytes] | None = None):
        base = config if config is not None else ConfigManager(DEFAULT_CONFIG_PATH).current()
        self.bars = {t: sorted(bs, key=lambda b: b.end) for t, bs in bars.items() if bs}
        if not self.bars:
            raise ValueError("replay needs at least one recorded bar")
        self.tickers = sorted(self.bars)
        values = base.values
        values["universe"]["tickers"] = list(self.tickers)
        self.config = ConfigSnapshot(values)
        cfg = self.config
        self.capital = float(capital if capital is not None
                             else cfg.get("universe.capital", 100_000))
        self.boundaries = sorted({b.end for bs in self.bars.values() for b in bs
                                  if start_at is None or b.end >= start_at})
        if not self.boundaries:
            raise ValueError("replay start_at is after the last recorded bar")
        self.clock = ReplayClock(start_at or self.boundaries[0])
        self.broker = broker_type(
            self.bars, cash=self.capital,
            spread_bps=float(spread_bps if spread_bps is not None
                             else cfg.get("replay.spread_bps", 5.0)),
            slippage_bps=float(slippage_bps if slippage_bps is not None
                               else cfg.get("replay.slippage_bps",
                                            cfg.get("execution.cost_model.slippage_bps", 5.0))),
            fee_per_order=float(fee_per_order if fee_per_order is not None
                                else cfg.get("replay.fee_per_order",
                                             cfg.get("execution.cost_model.fee_per_order", 0.0))),
            instruments=instruments, now=self.clock)
        # A recorded path has no gateway quota: the live limiter would only make
        # the replay sleep in real time. The live runtime keeps its own limiter.
        self.session = BrokerSession(
            self.broker,
            rate_limiter=RateLimiter({"order": (10_000, 30.0), "quote": (10_000, 30.0)}),
            sleep=lambda _: None)
        self.store = EvidenceStore(":memory:")
        self.calendar = MarketCalendar()
        # the ledger must run on the virtual clock too, or a multi-day replay
        # measures every day's token spend against one real-world date
        self.client = client if client is not None else QcaClient(
            transport if transport is not None else UnconfiguredTransport(),
            BudgetLedger(cfg, now=self.clock))
        self._http_get = http_get
        runtime_kwargs = {"http_get": http_get} if http_get is not None else {}
        self.runtime = Runtime(
            self.store, cfg, self.session, calendar=self.calendar,
            baskets=_restrict_baskets(BasketManager(resolve_baskets_path(cfg)),
                                      self.tickers, baskets),
            client=self.client, connectors={}, now=self.clock, **runtime_kwargs)
        self.news = sorted(news, key=lambda n: n["at"])
        self._news_done = 0
        self.equity_curve: dict[date, float] = {}
        self.cash_pct: list[float] = []
        self.gross_pct: list[float] = []
        self.single_max: list[float] = []
        self.steps: list[dict[str, Any]] = []

    # -- news --------------------------------------------------------------------

    def _seed_news(self, now: datetime) -> int:
        seeded = 0
        while self._news_done < len(self.news) and self.news[self._news_done]["at"] <= now:
            entry = self.news[self._news_done]
            self._news_done += 1
            payload = dict(entry["item"])
            subject = payload.get("url") or payload.get("title") or f"replay-{self._news_done}"
            rid = self.store.append("feed_item", payload, producer="replay",
                                    effective_at=entry["at"], recorded_at=now, subject=subject)
            rec = self.store.get(rid)
            self.runtime.triggers.on_feed_item(rec)
            interpretation = entry.get("interpretation")
            if interpretation is None:
                self.runtime.laya.process(self.store, rec)
                iid = self.runtime.worker.interpret_item(rec)
            else:
                eid = self.store.append(
                    "extraction", {"source_item_id": rid, "admitted": True, "reason": "recorded",
                                   "tickers": payload.get("tickers", []),
                                   "entities": payload.get("tickers", []), "keywords": {},
                                   "topics": [], "hints": None},
                    producer="replay", subject=rid, effective_at=entry["at"], recorded_at=now,
                    links=[{"rel": "source", "id": rid}])
                iid = self.store.append(
                    "interpretation", {**interpretation, "source_item_id": rid,
                                       "extraction_id": eid},
                    producer="replay", subject=rid, effective_at=entry["at"], recorded_at=now,
                    links=[{"rel": "source", "id": rid}, {"rel": "extraction", "id": eid}])
            if iid:
                interp = self.store.get(iid)
                if interp is not None:
                    self.runtime.triggers.on_interpretation(interp)
            seeded += 1
        return seeded

    # -- run -----------------------------------------------------------------------

    def step(self, boundary: datetime) -> dict[str, Any]:
        self.clock.set(boundary)
        self._seed_news(boundary)
        report = self.runtime.tick(now=boundary)
        self.steps.append(report)
        snap = self.runtime.portfolio.snapshot()
        if snap is not None and snap.account.equity > 0:
            equity = snap.account.equity
            self.cash_pct.append(snap.account.cash / equity)
            self.gross_pct.append(snap.account.market_val / equity)
            self.single_max.append(max((p.market_val / equity for p in snap.positions),
                                       default=0.0))
        day = to_et(boundary).date()
        close_dt = self.calendar.scheduled_session(day).close_dt()
        if close_dt is not None and boundary >= close_dt:
            self.equity_curve[day] = self.broker.get_account().equity
        return report

    def restart(self) -> dict[str, Any]:
        runtime_kwargs = ({"http_get": self._http_get}
                          if self._http_get is not None else {})
        self.runtime = Runtime(
            self.store, self.config, self.session, calendar=self.calendar,
            baskets=self.runtime.baskets, client=self.client, connectors={},
            now=self.clock, **runtime_kwargs)
        return self.runtime.start()

    def run(self) -> dict[str, Any]:
        self.runtime.start()
        for boundary in self.boundaries:
            self.step(boundary)
        if self.runtime.probability_runner is not None:
            self.runtime.probability_runner.label_pending(now=self.clock())
        return self.report()

    # -- report ----------------------------------------------------------------------

    def _fills(self) -> list[dict[str, Any]]:
        out = []
        for order in self.store.query(type="order", limit=100000):
            payload = order.payload
            transitions = self.store.query(type="order_transition", subject=order.id, limit=100)
            filled = [t for t in transitions
                      if t.payload.get("to_state") in ("filled", "partially_filled")]
            if not filled:
                continue
            newest = filled[0]  # cumulative qty/avg price, newest first
            qty = float(newest.payload.get("filled_qty") or payload.get("quantity") or 0.0)
            price = float(newest.payload.get("avg_fill_price") or 0.0)
            if qty <= 0 or price <= 0:
                continue
            reference = self.broker.close_at(payload["ticker"], newest.recorded_at)
            out.append({
                "ticker": payload["ticker"], "side": payload["side"], "quantity": qty,
                "price": price, "at": to_utc_iso(newest.recorded_at),
                "fees": float(newest.payload.get("fees") or 0.0),
                "reference_close": reference,
                "slippage_cost": (abs(price - reference) * qty if reference else 0.0),
                "decision_id": payload.get("decision_id"),
                "order_id": order.id, "client_order_id": payload.get("client_order_id"),
                "trade_id": payload.get("trade_id"), "leg": payload.get("leg"),
            })
        return sorted(out, key=lambda f: f["at"])

    def probability_trace(self) -> dict[str, Any]:
        record_types = ("bar", "quote", "feed_item", "interpretation", "leaderboard_snapshot",
                        "base_rate_snapshot", "forecast", "forecast_label", "calibration_fit",
                        "trade", "trade_transition", "proposal", "decision", "decision_transition",
                        "order_intent", "order", "order_transition", "risk_observation", "extraction")
        return {kind: [rec.as_dict() for rec in self.store.query(
            type=kind, limit=READ_ALL, include_superseded=True)] for kind in record_types}

    def probability_report(self) -> dict[str, Any]:
        digest = generate_digest(self.store, self.config, self.calendar,
                                 end=to_et(self.clock()).date(), now=self.clock)
        section = digest["probability"]
        forecasts = self.store.query(type="forecast", limit=READ_ALL)
        labels = self.store.query(type="forecast_label", limit=READ_ALL)
        labelled = {r.payload["forecast_id"] for r in labels}
        pending = [r for r in forecasts if r.id not in labelled]
        due = [r for r in pending if parse_utc(r.payload["as_of"])
               + timedelta(minutes=r.payload["horizon_minutes"]) <= self.clock()]
        gates: dict[str, int] = {}
        for rec in forecasts:
            for gate in rec.payload.get("gate_trace") or []:
                if not gate["passed"]:
                    name = gate["gate"]
                    gates[name] = gates.get(name, 0) + 1
        trades = self.runtime.brackets.trades()
        skips = Counter(r.payload.get("reason") for r in
                        self.store.query(type="extraction", limit=READ_ALL)
                        if r.payload.get("kind") == "forecast_skipped")
        return {**section,
                "forecasts_by_ticker": dict(Counter(r.payload["ticker"] for r in forecasts)),
                "forecast_skips": dict(skips),
                "exit_reasons": dict(Counter(t["exit_reason"] for t in trades if t.get("exit_reason"))),
                "unlabelable_reasons": dict(Counter(r.payload["reason"] for r in labels
                                                   if r.payload.get("unlabelable"))),
                "objective": self.config.get("probability.calibration.objective"),
                "pending_labels": len(pending), "overdue_labels": len(due),
                "gate_failures": gates,
                "calibration_fits": len(self.store.query(type="calibration_fit", limit=READ_ALL)),
                "trades": trades,
                "protection": self.runtime.brackets.state()}

    def report(self) -> dict[str, Any]:
        days = sorted(self.equity_curve)
        fills = self._fills()
        decisions = self.store.query(type="decision", limit=100000)
        kinds: dict[str, int] = {}
        for rec in decisions:
            trigger = rec.payload.get("trigger") or {}
            triggers = trigger.get("triggers")
            if isinstance(triggers, list) and triggers:
                for item in triggers:
                    kind = item.get("kind", "unknown")
                    kinds[kind] = kinds.get(kind, 0) + 1
            elif trigger.get("kind") is not None:
                kind = trigger["kind"]
                kinds[kind] = kinds.get(kind, 0) + 1
        comparison = None
        control_note = None
        if days:
            control = VirtualBook(self.store, self.config, self.calendar,
                                  tickers=self.tickers, capital=self.capital, now=self.clock)
            control.initialize(days[0])
            control_note = control.note
            comparison = strategy_minus_control(
                returns_by_day([(d, self.equity_curve[d]) for d in days]),
                returns_by_day(control.daily_values(days[0], days[-1])))
        final = self.equity_curve[days[-1]] if days else self.broker.get_account().equity
        return {
            "engine": "probability",
            "probability": self.probability_report(),
            "runtime_errors": [s["bar_close"]["error"] for s in self.steps
                               if "error" in s.get("bar_close", {})],
            "positions": {p.ticker: p.quantity for p in self.broker.get_positions()},
            "blocked_tickers": sorted(self.runtime.execution.blocked_tickers),
            "bars": len(self.boundaries), "days": len(days),
            "start": days[0].isoformat() if days else None,
            "end": days[-1].isoformat() if days else None,
            "tickers": list(self.tickers),
            "capital": self.capital, "final_equity": final,
            "return_pct": final / self.capital - 1.0,
            "equity_curve": {d.isoformat(): v for d, v in self.equity_curve.items()},
            "orders": len(self.store.query(type="order", limit=100000)),
            "fills": len(fills), "fill_detail": fills,
            "fees": sum(f["fees"] for f in fills),
            "slippage_cost": sum(f["slippage_cost"] for f in fills),
            "decisions": len(decisions), "decision_kinds": kinds,
            "avg_cash_pct": (sum(self.cash_pct) / len(self.cash_pct)) if self.cash_pct else 1.0,
            "min_cash_pct": min(self.cash_pct) if self.cash_pct else 1.0,
            "avg_gross_pct": (sum(self.gross_pct) / len(self.gross_pct)) if self.gross_pct else 0.0,
            "max_single_pct": max(self.single_max) if self.single_max else 0.0,
            "vs_control": comparison, "control_note": control_note,
            "config_hash": self.config.hash,
            "fill_model": {"spread_bps": self.broker.spread_bps,
                           "slippage_bps": self.broker.slippage_bps,
                           "fee_per_order": self.broker.fee_per_order},
            "limitation": "synthetic/recorded bar-close quotes, not an intrabar price path; "
                          "no live one-second watcher, broker protection, queue position or "
                          "partial-fill timing verification; not an estimate of trading edge",
        }

    def close(self) -> None:
        self.store.close()


# -- calibration comparison ---------------------------------------------------------


def _leaves(values: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(values, dict):
        out: dict[str, Any] = {}
        for key, value in values.items():
            out.update(_leaves(value, f"{prefix}.{key}" if prefix else str(key)))
        return out
    return {prefix: values}


def changed_keys(baseline: ConfigSnapshot, candidate: ConfigSnapshot) -> dict[str, Any]:
    a, b = _leaves(baseline.values), _leaves(candidate.values)
    return {key: {"baseline": a.get(key), "candidate": b.get(key)}
            for key in sorted(set(a) | set(b)) if a.get(key) != b.get(key)}


def compare_configs(bars: Mapping[str, Sequence[Bar]], *,
                    baseline: ConfigSnapshot, candidate: ConfigSnapshot,
                    news: Sequence[dict[str, Any]] = (),
                    label: str = "", log_path: str | Path | None = DEFAULT_COMPARISON_LOG,
                    **replay_kwargs: Any) -> dict[str, Any]:
    """Run both parameter sets over the SAME recorded path and log the comparison.
    `log_path=None` skips the durable log (used by tests)."""
    runs = {}
    for name, config in (("baseline", baseline), ("candidate", candidate)):
        replay = BarReplay(bars, config=config, news=news, **replay_kwargs)
        try:
            runs[name] = replay.run()
        finally:
            replay.close()
    keys = ("return_pct", "final_equity", "orders", "fills", "fees", "slippage_cost",
            "decisions", "avg_cash_pct", "min_cash_pct", "max_single_pct")
    report = {
        "label": label, "generated_at": to_utc_iso(now_utc()),
        "config_hash": {"baseline": baseline.hash, "candidate": candidate.hash},
        "changed_keys": changed_keys(baseline, candidate),
        "baseline": {k: runs["baseline"][k] for k in keys},
        "candidate": {k: runs["candidate"][k] for k in keys},
        "delta": {k: runs["candidate"][k] - runs["baseline"][k] for k in keys},
        "baseline_vs_control": runs["baseline"]["vs_control"],
        "candidate_vs_control": runs["candidate"]["vs_control"],
        "bars": runs["baseline"]["bars"], "days": runs["baseline"]["days"],
        "fill_model": runs["baseline"]["fill_model"],
        "limitation": runs["baseline"]["limitation"],
    }
    if log_path is not None:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(report, sort_keys=True, default=str) + "\n")
        report["logged_to"] = str(path)
    return report


def render_comparison(report: Mapping[str, Any]) -> str:
    # ASCII only: this is printed to a Windows console (cp1252) as well as a log.
    lines = [f"Replay comparison - {report['label'] or '(unlabeled)'} "
             f"({report['bars']} bars, {report['days']} days)",
             f"Changed keys: {json.dumps(report['changed_keys'], sort_keys=True, default=str)}"]
    for key in ("return_pct", "final_equity", "orders", "fills", "fees", "slippage_cost",
                "avg_cash_pct", "min_cash_pct", "max_single_pct"):
        lines.append(f"  {key}: baseline {report['baseline'][key]:.6g} -> "
                     f"candidate {report['candidate'][key]:.6g} "
                     f"(delta {report['delta'][key]:+.6g})")
    for name in ("baseline", "candidate"):
        comparison = report[f"{name}_vs_control"]
        if comparison:
            lines.append(f"  {name} vs control: {comparison['statement']}")
    lines.append(report["limitation"])
    if report.get("logged_to"):
        lines.append(f"logged to {report['logged_to']}")
    return "\n".join(lines)


def recorded_bars(store: EvidenceStore, tickers: Iterable[str], *,
                  now: datetime | None = None,
                  limit: int = 100000) -> dict[str, list[Bar]]:
    """Read the bars a live session already persisted, so a replay reproduces
    exactly what the runtime saw — no re-fetch, no look-ahead beyond `now`.
    Each bar end appears once, at its newest adjustment epoch, ascending.
    `limit` is applied AFTER epoch dedupe (the last N bars), mirroring
    BarRecorder.completed: a stale-epoch backfill can never fill the window."""
    now = now or now_utc()
    out: dict[str, list[Bar]] = {}
    for ticker in tickers:
        recs = store.query(type="bar", subject=ticker, until=now, limit=READ_ALL)
        bars = newest_bars_by_end(recs, now=now)
        out[ticker] = bars[-limit:] if limit > 0 else []
    return out