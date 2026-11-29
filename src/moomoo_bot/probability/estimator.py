"""Deterministic directional estimator for 15-minute, 4-bar horizons.

No model is asked for a probability. The estimate is a pooled historical
distribution of the exact trade the strategy would have taken:

- a window is four contiguous regular-session bars entered at the first bar's
  open after a completed snapshot bar;
- direction uses r = 10,000 x (C4 / E - 1) bp, classified >0 / <0 / ==0;
- payoff applies the protective stop (from that window's pre-entry ATR) and
  otherwise exits at C4, then deducts the configured costs once;
- training windows come only from sessions strictly before the scan session,
  from bars available at the fit cutoff, in one adjustment epoch, and never
  overlap inside one ticker/session;
- when the caller supplies a family map, the pool is restricted to windows
  whose ticker shares the candidate's distribution family (stock, broad ETF,
  leveraged ETF, ...), so instrument classes are never pooled together and a
  thin family fails the unchanged root minimums instead of borrowing windows;
- the root group is the session segment plus the sign of SPY's trailing four
  completed same-session bars (segment-only when SPY history is insufficient);
- the refined cell is the candidate's as-of basket and rank tercile, pooled
  with w = d / (d + shrink_sessions) where d is distinct cell sessions.

Everything here is a pure function of stored records plus config.
"""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping

from ..bars import Bar, common_adjustment_epoch, newest_bars_by_end, regime_of
from ..clock import to_et, to_utc_iso
from .geometry import multi_session_atr

READ_ALL = 100_000
HORIZON_BARS = 4
CALIBRATED_HORIZONS = frozenset({HORIZON_BARS})


class EstimateError(ValueError):
    """The fit produced probabilities that cannot be acted on."""


@dataclass(frozen=True)
class Window:
    ticker: str
    session: date
    snapshot_end: datetime
    entry_bar_start: datetime
    deadline: datetime
    entry: float
    c4: float
    r_bp: float
    segment: str | None
    spy_sign: str | None
    stop_bp: float | None
    long_exit: float | None
    long_kind: str | None
    short_exit: float | None
    short_kind: str | None
    basket: str | None
    tercile: int | None

    @property
    def root_key(self) -> tuple[str | None, str | None]:
        return (self.segment, self.spy_sign)


@dataclass
class Dataset:
    session: date
    cutoff: datetime
    windows_by_ticker: dict[str, list[Window]]
    spy_sign_by_end: dict[datetime, str]
    as_of_rows: dict[str, list[tuple[datetime, dict[str, Any]]]]
    batch_sizes: dict[tuple[str, str], int]
    bar_ids: set[str]
    latest_bar_ids: dict[str, str]
    citation_bar_ids: dict[str, str]
    bar_count: int

    def all_windows(self, tickers: Iterable[str]) -> list[Window]:
        out: list[Window] = []
        for ticker in tickers:
            out.extend(self.windows_by_ticker.get(ticker, []))
        return out


def trailing_sign(bars: list[Bar]) -> str | None:
    """Sign of SPY's four completed same-session bars: close(last) - open(first)."""
    if len(bars) < HORIZON_BARS:
        return None
    window = bars[-HORIZON_BARS:]
    if any(a.end != b.start for a, b in zip(window, window[1:])):
        return None
    delta = window[-1].close - window[0].open
    return "up" if delta > 0 else "down" if delta < 0 else "flat"


def sign_map(spy_bars: list[Bar]) -> dict[datetime, str]:
    """End timestamp -> trailing-four sign, only where the four bars are contiguous."""
    out: dict[datetime, str] = {}
    for index in range(HORIZON_BARS - 1, len(spy_bars)):
        window = spy_bars[index - HORIZON_BARS + 1:index + 1]
        if all(a.end == b.start for a, b in zip(window, window[1:])):
            delta = window[-1].close - window[0].open
            out[window[-1].end] = ("up" if delta > 0
                                   else "down" if delta < 0 else "flat")
    return out


def tercile_of(rank: int | None, population: int) -> int | None:
    """0 = top third, 1 = middle, 2 = bottom; None when rank is unusable."""
    if rank is None or population <= 0 or rank < 1 or rank > population:
        return None
    third = math.ceil(population / 3)
    if rank <= third:
        return 0
    if rank <= 2 * third:
        return 1
    return 2


def _session_groups(bars: list[Bar]) -> list[tuple[date, list[Bar]]]:
    groups: dict[date, list[Bar]] = {}
    for bar in bars:
        groups.setdefault(to_et(bar.end).date(), []).append(bar)
    return [(day, groups[day]) for day in sorted(groups)]


def _contiguous(bars: list[Bar], period_minutes: int) -> bool:
    return all(a.end == b.start and a.period_minutes == period_minutes
               and b.period_minutes == period_minutes
               for a, b in zip(bars, bars[1:]))


def _simulate_long(bars: list[Bar], entry: float, stop: float
                   ) -> tuple[float, str]:
    """Stop first, gap at the adverse open, otherwise the fourth close."""
    for index, bar in enumerate(bars):
        if index > 0 and bar.open <= stop:
            return bar.open, "gap_stop"
        if bar.low <= stop:
            return min(bar.open, stop) if index == 0 else stop, "stop"
    return bars[-1].close, "time"


def _simulate_short(bars: list[Bar], entry: float, stop: float
                    ) -> tuple[float, str]:
    for index, bar in enumerate(bars):
        if index > 0 and bar.open >= stop:
            return bar.open, "gap_stop"
        if bar.high >= stop:
            return max(bar.open, stop) if index == 0 else stop, "stop"
    return bars[-1].close, "time"


class DirectionalEstimator:
    """Builds and caches the pooled history for one bar boundary."""

    def __init__(self, store, config, *, now=None):
        self._store = store
        self._config = config
        self._cache_key: tuple | None = None
        self._dataset: Dataset | None = None

    # -- data loading ---------------------------------------------------------

    def _cfg(self, key: str, default: Any) -> Any:
        return self._config.get(f"probability.directional.{key}", default)

    def load_dataset(self, *, session: date, cutoff: datetime,
                     tickers: Iterable[str]) -> Dataset:
        wanted = tuple(sorted(dict.fromkeys(tickers)))
        key = (session, to_utc_iso(cutoff), wanted, self._config.hash)
        if self._cache_key == key and self._dataset is not None:
            return self._dataset
        as_of_rows: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}
        batch_members: dict[tuple[str, str], set[str]] = {}
        for rec in self._store.query(type="leaderboard_snapshot", limit=READ_ALL,
                                     include_superseded=True):
            if rec.recorded_at > cutoff:
                continue
            payload = rec.payload
            ticker = payload.get("ticker")
            if not ticker:
                continue
            as_of_rows.setdefault(ticker, []).append((rec.recorded_at, payload))
            bar_end, basket = payload.get("bar_end"), payload.get("basket")
            if bar_end and basket:
                batch_members.setdefault((bar_end, basket), set()).add(ticker)
        for rows in as_of_rows.values():
            rows.sort(key=lambda item: item[0])
        batch_sizes = {key_batch: len(members)
                       for key_batch, members in batch_members.items()}
        spy_bars = self._bars_for("SPY", cutoff)
        signs = sign_map(spy_bars)
        windows: dict[str, list[Window]] = {}
        bar_ids: set[str] = set()
        latest_bar_ids: dict[str, str] = {}
        citation_bar_ids: dict[str, str] = {}
        bar_count = 0
        for ticker in wanted:
            bars, ids = self._bars_with_ids(ticker, cutoff)
            bar_ids.update(f"{ticker}:{rid}" for rid in ids)
            if ids:
                latest_bar_ids[ticker] = ids[-1]
            citation = self._latest_bar_id_before(ticker, cutoff)
            if citation:
                citation_bar_ids[ticker] = citation
            bar_count += len(bars)
            windows[ticker] = self._windows_for(
                ticker, bars, signs, as_of_rows, batch_sizes, session)
        spy_bars, spy_ids = self._bars_with_ids("SPY", cutoff)
        if spy_ids:
            latest_bar_ids["SPY"] = spy_ids[-1]
        dataset = Dataset(session=session, cutoff=cutoff,
                          windows_by_ticker=windows, spy_sign_by_end=signs,
                          as_of_rows=as_of_rows, batch_sizes=batch_sizes,
                          bar_ids=bar_ids, latest_bar_ids=latest_bar_ids,
                          citation_bar_ids=citation_bar_ids,
                          bar_count=bar_count)
        self._cache_key, self._dataset = key, dataset
        return dataset

    def _record_bars(self, ticker: str, cutoff: datetime):
        return [rec for rec in self._store.query(type="bar", subject=ticker,
                                                 limit=READ_ALL)
                if rec.recorded_at <= cutoff]

    def _bars_for(self, ticker: str, cutoff: datetime) -> list[Bar]:
        recs = self._record_bars(ticker, cutoff)
        return newest_bars_by_end(recs, now=cutoff)

    def _bars_with_ids(self, ticker: str, cutoff: datetime
                       ) -> tuple[list[Bar], list[str]]:
        recs = self._record_bars(ticker, cutoff)
        bars = newest_bars_by_end(recs, now=cutoff)
        best: dict[str, tuple[int, str]] = {}
        for rec in recs:
            end = rec.payload.get("end")
            if not end:
                continue
            epoch = int(rec.payload.get("adjustment_epoch", 0))
            if end not in best or epoch >= best[end][0]:
                best[end] = (epoch, rec.id)
        ids = [best[to_utc_iso(bar.end)][1]
               for bar in bars if to_utc_iso(bar.end) in best]
        return bars, ids

    def _latest_bar_id_before(self, ticker: str, cutoff: datetime) -> str | None:
        """Newest bar recorded strictly before the decision instant — the only
        bar a proposal may cite (citations reject recorded_at >= decision start)."""
        recs = [rec for rec in self._store.query(type="bar", subject=ticker,
                                                 limit=READ_ALL)
                if rec.recorded_at < cutoff]
        bars = newest_bars_by_end(recs, now=cutoff)
        if not bars:
            return None
        end = to_utc_iso(bars[-1].end)
        best: tuple[int, str] | None = None
        for rec in recs:
            if rec.payload.get("end") != end:
                continue
            epoch = int(rec.payload.get("adjustment_epoch", 0))
            if best is None or epoch >= best[0]:
                best = (epoch, rec.id)
        return best[1] if best else None

    def _row_at(self, ticker: str, snapshot_end: datetime,
                dataset_rows: Mapping[str, list[tuple[datetime, dict]]],
                batch_sizes: Mapping[tuple[str, str], int]) -> tuple[str | None, int | None]:
        """Latest snapshot known within 5 minutes after the bar close whose
        bar_end is not later than the window's snapshot."""
        rows = dataset_rows.get(ticker) or []
        if not rows:
            return None, None
        times = [item[0] for item in rows]
        index = bisect_right(times, snapshot_end + timedelta(minutes=5)) - 1
        while index >= 0:
            payload = rows[index][1]
            try:
                bar_end = payload.get("bar_end")
                if bar_end is None or _leq(bar_end, snapshot_end):
                    basket = payload.get("basket")
                    rank = payload.get("rank")
                    if not basket or rank is None:
                        return None, None
                    population = batch_sizes.get((bar_end or "", basket), 0)
                    return basket, tercile_of(int(rank), population)
            except (TypeError, ValueError):
                pass
            index -= 1
        return None, None

    def _stop_bp_for(self, prior: list[Bar]) -> float | None:
        stats = multi_session_atr(
            prior, sessions=int(self._config.get("probability.bracket.atr_sessions", 10)),
            period_minutes=int(self._config.get("probability.bar_minutes", 15)))
        if stats is None:
            return None
        sl_atr = float(self._config.get("probability.bracket.sl_atr", 1.5))
        min_sl = float(self._config.get("probability.bracket.min_sl_bp", 100.0))
        max_sl = float(self._config.get("probability.bracket.max_sl_bp", 300.0))
        return min(max(sl_atr * stats["atr_pct"] * 100.0, min_sl), max_sl)

    def _windows_for(self, ticker: str, bars: list[Bar],
                     signs: Mapping[datetime, str],
                     as_of_rows: Mapping[str, list[tuple[datetime, dict]]],
                     batch_sizes: Mapping[tuple[str, str], int],
                     current_session: date) -> list[Window]:
        """Non-overlapping windows, one adjustment epoch, prior sessions only."""
        ordered = [bar for bar in bars if bar.completed]
        if not ordered:
            return []
        epoch = common_adjustment_epoch(ordered)
        if epoch is None:
            newest = ordered[-1].adjustment_epoch
            ordered = [bar for bar in ordered if bar.adjustment_epoch == newest]
        groups = [(day, group) for day, group in _session_groups(ordered)
                  if day < current_session]
        period = int(self._config.get("probability.bar_minutes", 15))
        atr_sessions = int(self._config.get("probability.bracket.atr_sessions", 10))
        out: list[Window] = []
        for index, (day, group) in enumerate(groups):
            prior = [bar for _, earlier in groups[max(0, index - atr_sessions):index]
                     for bar in earlier]
            stop_bp = self._stop_bp_for(prior)
            pos = 1
            while pos + HORIZON_BARS - 1 < len(group):
                window = group[pos:pos + HORIZON_BARS]
                if (not _contiguous(window, period)
                        or group[pos - 1].end != group[pos].start):
                    pos += 1
                    continue
                snapshot_end = group[pos - 1].end
                entry = float(window[0].open)
                c4 = float(window[-1].close)
                if entry <= 0 or c4 <= 0:
                    pos += HORIZON_BARS
                    continue
                long_exit = long_kind = short_exit = short_kind = None
                if stop_bp is not None:
                    long_exit, long_kind = _simulate_long(
                        window, entry, entry * (1 - stop_bp / 10_000))
                    short_exit, short_kind = _simulate_short(
                        window, entry, entry * (1 + stop_bp / 10_000))
                basket, tercile = self._row_at(
                    ticker, snapshot_end, as_of_rows, batch_sizes)
                out.append(Window(
                    ticker=ticker, session=day, snapshot_end=snapshot_end,
                    entry_bar_start=window[0].start, deadline=window[-1].end,
                    entry=entry, c4=c4, r_bp=10_000 * (c4 / entry - 1),
                    segment=regime_of(snapshot_end, self._config),
                    spy_sign=signs.get(snapshot_end), stop_bp=stop_bp,
                    long_exit=long_exit, long_kind=long_kind,
                    short_exit=short_exit, short_kind=short_kind,
                    basket=basket, tercile=tercile))
                pos += HORIZON_BARS
        return out

    # -- estimate -------------------------------------------------------------

    def estimate(self, *, ticker: str, basket: str, rank: int | None,
                 population: int, snapshot_end: datetime, dataset: Dataset,
                 families: Mapping[str, str] | None = None) -> dict[str, Any]:
        """`families` maps every ticker the dataset loaded to its distribution
        family. When given, only windows whose ticker shares the candidate's
        family enter the pool; a candidate with no family gets none (fail
        closed). Direct callers that omit it keep the legacy pooled behavior."""
        segment = regime_of(snapshot_end, self._config)
        sign = dataset.spy_sign_by_end.get(snapshot_end)
        family = families.get(ticker) if families is not None else None
        all_windows = dataset.all_windows(dataset.windows_by_ticker)
        if families is not None:
            all_windows = [window for window in all_windows
                           if family is not None
                           and families.get(window.ticker) == family]
        if families is None:
            selection_bias = (
                "training windows use today's low_vol/high_vol pool; historical "
                "basket/rank cells exist only where leaderboard snapshots were "
                "stored, and only names with bar history are represented")
        elif family is not None:
            selection_bias = (
                f"training windows are restricted to the {family!r} distribution "
                "family; windows from other families are never pooled")
        else:
            selection_bias = ("the ticker has no configured distribution "
                              "family; no windows are pooled")
        root_windows, root_mode = self._root_windows(
            all_windows, segment, sign)
        min_windows = int(self._cfg("min_root_windows", 60))
        min_sessions = int(self._cfg("min_root_sessions", 10))
        root_direction = _direction_stats(root_windows)
        if root_direction is None or root_direction["windows"] < min_windows \
                or root_direction["sessions"] < min_sessions:
            return self._insufficient(
                ticker, segment, sign, root_windows, dataset, root_mode,
                reason=(f"root has {root_direction['windows'] if root_direction else 0} "
                        f"windows across {root_direction['sessions'] if root_direction else 0} "
                        f"sessions; need {min_windows}/{min_sessions}"),
                family=family,
                selection_bias=f"insufficient root history; {selection_bias}")
        tercile = tercile_of(rank, population)
        cell_windows = [window for window in root_windows
                        if basket and tercile is not None
                        and window.basket == basket and window.tercile == tercile]
        cell_direction = _direction_stats(cell_windows)
        shrink = float(self._cfg("shrink_sessions", 10))
        d_sessions = cell_direction["sessions"] if cell_direction else 0
        weight = d_sessions / (d_sessions + shrink) if shrink > 0 else 0.0
        if cell_direction is None or d_sessions == 0:
            weight = 0.0
        cell_mode = "cell" if weight > 0 else "root_only"
        probabilities = {
            key: (1 - weight) * root_direction[key] + weight * cell_direction[key]
            for key in ("p_up", "p_down", "p_flat")
        } if weight > 0 else {key: root_direction[key]
                              for key in ("p_up", "p_down", "p_flat")}
        _validate_mass(probabilities)
        cost_snapshot = self._cost_snapshot()
        long_stats = self._side_stats(
            root_windows, cell_windows, weight, "long", cost_snapshot)
        short_stats = self._side_stats(
            root_windows, cell_windows, weight, "short", cost_snapshot)
        fallback = ("segment_only" if root_mode == "segment_only"
                    else ("root_only" if cell_mode == "root_only" else "none"))
        return {
            "status": "OK",
            "reason": None,
            "ticker": ticker,
            "root_key": {"segment": segment, "spy_sign": sign},
            "root_mode": root_mode,
            "cell_mode": cell_mode,
            "fallback": fallback,
            "root": _public_direction(root_direction),
            "cell": _public_direction(cell_direction) if cell_direction else None,
            "weight": weight,
            "probabilities": {
                "p_up": probabilities["p_up"],
                "p_down": probabilities["p_down"],
                "p_flat": probabilities["p_flat"],
            },
            "tercile": tercile,
            "long": long_stats,
            "short": short_stats,
            "fit_cutoff": to_utc_iso(dataset.cutoff),
            "training": {
                "family": family,
                "windows": root_direction["windows"],
                "sessions": root_direction["sessions"],
                "tickers": len({window.ticker for window in root_windows}),
                "bars": dataset.bar_count,
                "window_hash": _window_hash(root_windows),
            },
            "input_ids": {
                "fit_cutoff": to_utc_iso(dataset.cutoff),
                "bar_count": dataset.bar_count,
                "bar_ids_hash": hashlib.sha256(
                    "\n".join(sorted(dataset.bar_ids)).encode()).hexdigest()[:24],
            },
            "selection_bias": selection_bias,
        }

    def _root_windows(self, windows: list[Window], segment: str | None,
                      sign: str | None) -> tuple[list[Window], str]:
        if segment is None:
            return [], "none"
        if sign is not None:
            exact = [window for window in windows
                     if window.segment == segment and window.spy_sign == sign]
            min_windows = int(self._cfg("min_root_windows", 60))
            min_sessions = int(self._cfg("min_root_sessions", 10))
            if (len({window.session for window in exact}) >= min_sessions
                    and len(exact) >= min_windows):
                return exact, "exact"
        return [window for window in windows if window.segment == segment], \
            "segment_only"

    def _insufficient(self, ticker: str, segment: str | None, sign: str | None,
                      windows: list[Window], dataset: Dataset, fallback: str,
                      *, reason: str, family: str | None = None,
                      selection_bias: str = "insufficient root history; "
                                            "no probabilities emitted"
                      ) -> dict[str, Any]:
        return {
            "status": "INSUFFICIENT_HISTORY",
            "reason": reason,
            "ticker": ticker,
            "root_key": {"segment": segment, "spy_sign": sign},
            "fallback": ("segment_only" if fallback == "segment_only"
                         else "insufficient"),
            "root": None,
            "cell": None,
            "tercile": None,
            "weight": 0.0,
            "probabilities": None,
            "long": None,
            "short": None,
            "fit_cutoff": to_utc_iso(dataset.cutoff),
            "training": {
                "family": family,
                "windows": len(windows),
                "sessions": len({window.session for window in windows}),
                "tickers": len({window.ticker for window in windows}),
                "bars": dataset.bar_count,
                "window_hash": _window_hash(windows),
            },
            "input_ids": {
                "fit_cutoff": to_utc_iso(dataset.cutoff),
                "bar_count": dataset.bar_count,
                "bar_ids_hash": hashlib.sha256(
                    "\n".join(sorted(dataset.bar_ids)).encode()).hexdigest()[:24],
            },
            "selection_bias": selection_bias,
        }

    def _cost_snapshot(self) -> dict[str, Any]:
        return {
            "entry_bp": self._config.get("probability.costs.entry_bp"),
            "stop_exit_bp": self._config.get("probability.costs.stop_exit_bp"),
            "time_exit_bp": self._config.get("probability.costs.time_exit_bp"),
            "borrow_bp_per_day": self._cfg("short_borrow_bp_per_day", None),
            "source": "configured",
        }

    def _side_stats(self, root_windows: list[Window], cell_windows: list[Window],
                    weight: float, side: str, costs: dict[str, Any]
                    ) -> dict[str, Any]:
        supported, reason = self._cost_supported(side, costs)
        gross_costs = {"entry_bp": 0.0, "stop_exit_bp": 0.0,
                       "time_exit_bp": 0.0, "borrow_bp_per_day": 0.0}
        values_gross = _payoff_values(root_windows, side, gross_costs, gross=True)
        gross_stats = _session_mean(values_gross) if values_gross else None
        audit = {"side": side, "borrow_bp_per_day": costs.get("borrow_bp_per_day")}
        if not supported:
            return {"supported": False,
                    "reason": reason or "no payoff windows with a pre-entry stop",
                    "p_net_profit": None, "ev_net_bp": None,
                    "ev_gross_bp": (gross_stats["ev_gross_bp"]
                                    if gross_stats else None),
                    "cost_bp": None,
                    "windows": len(values_gross),
                    "sessions": len({value["session"] for value in values_gross}),
                    "stop_hit_rate": (gross_stats["stop_hit_rate"]
                                      if gross_stats else None),
                    "gap_stop_rate": (gross_stats["gap_stop_rate"]
                                      if gross_stats else None),
                    "time_exit_rate": (gross_stats["time_exit_rate"]
                                       if gross_stats else None),
                    **audit}
        values_root = _payoff_values(root_windows, side, costs)
        if not values_root:
            return {"supported": False,
                    "reason": "no payoff windows with a pre-entry stop",
                    "p_net_profit": None, "ev_net_bp": None,
                    "ev_gross_bp": (gross_stats["ev_gross_bp"]
                                    if gross_stats else None),
                    "cost_bp": None,
                    "windows": len(values_gross),
                    "sessions": len({value["session"] for value in values_gross}),
                    "stop_hit_rate": (gross_stats["stop_hit_rate"]
                                      if gross_stats else None),
                    "gap_stop_rate": (gross_stats["gap_stop_rate"]
                                      if gross_stats else None),
                    "time_exit_rate": (gross_stats["time_exit_rate"]
                                       if gross_stats else None),
                    **audit}
        values_cell = _payoff_values(cell_windows, side, costs) if weight > 0 else []
        root_stats = _session_mean(values_root)
        cell_stats = _session_mean(values_cell) if values_cell else None
        use_cell = cell_stats is not None and weight > 0
        stats = {
            key: ((1 - weight) * root_stats[key] + weight * cell_stats[key])
            if use_cell else root_stats[key]
            for key in ("p_net_profit", "ev_net_bp", "ev_gross_bp", "cost_bp",
                        "stop_hit_rate", "gap_stop_rate", "time_exit_rate")
        }
        for key in ("p_net_profit", "stop_hit_rate", "gap_stop_rate", "time_exit_rate"):
            _unit(stats[key], key)
        for key in ("ev_net_bp", "ev_gross_bp", "cost_bp"):
            _finite(stats[key], key)
        return {
            "supported": True,
            "reason": None,
            "p_net_profit": stats["p_net_profit"],
            "ev_net_bp": stats["ev_net_bp"],
            "ev_gross_bp": stats["ev_gross_bp"],
            "cost_bp": stats["cost_bp"],
            "windows": len(values_root),
            "sessions": len({value["session"] for value in values_root}),
            "stop_hit_rate": stats["stop_hit_rate"],
            "gap_stop_rate": stats["gap_stop_rate"],
            "time_exit_rate": stats["time_exit_rate"],
            **audit,
        }

    def _cost_supported(self, side: str, costs: dict[str, Any]
                        ) -> tuple[bool, str | None]:
        for key in ("entry_bp", "stop_exit_bp", "time_exit_bp"):
            value = costs.get(key)
            if value is None or not _positive(value):
                return False, f"configured {key} is missing or not positive"
        if side == "short":
            borrow = costs.get("borrow_bp_per_day")
            if borrow is None or not _positive(borrow):
                return False, "short borrow cost is not configured"
        return True, None


def _direction_stats(windows: list[Window]) -> dict[str, Any] | None:
    if not windows:
        return None
    sessions: dict[date, list[int]] = {}
    for window in windows:
        category = 0 if window.r_bp > 0 else 1 if window.r_bp < 0 else 2
        sessions.setdefault(window.session, [0, 0, 0])[category] += 1
    means = []
    for counts in sessions.values():
        total = sum(counts)
        means.append([count / total for count in counts])
    avg = [sum(column) / len(means) for column in zip(*means)]
    return {"p_up": avg[0], "p_down": avg[1], "p_flat": avg[2],
            "windows": len(windows), "sessions": len(sessions)}


def _public_direction(stats: dict[str, Any] | None) -> dict[str, Any] | None:
    if stats is None:
        return None
    return {"p_up": stats["p_up"], "p_down": stats["p_down"],
            "p_flat": stats["p_flat"], "windows": stats["windows"],
            "sessions": stats["sessions"]}


def _payoff_values(windows: list[Window], side: str, costs: dict[str, Any],
                   *, gross: bool = False) -> list[dict[str, Any]]:
    """Net payoffs require every leg of the cost stack. A short without a
    configured borrow rate has no net estimate at all: missing borrow is never
    treated as zero. The gross audit path subtracts nothing by construction."""
    out: list[dict[str, Any]] = []
    borrow = costs.get("borrow_bp_per_day")
    if not gross and side == "short" and (borrow is None or not _positive(borrow)):
        return out
    entry_cost = 0.0 if gross else float(costs["entry_bp"])
    borrow_rate = 0.0 if gross or borrow is None else float(borrow)
    for window in windows:
        if side == "long":
            exit_price, kind = window.long_exit, window.long_kind
            payoff = 10_000 * (exit_price / window.entry - 1) if exit_price else None
        else:
            exit_price, kind = window.short_exit, window.short_kind
            payoff = 10_000 * (1 - exit_price / window.entry) if exit_price else None
        if exit_price is None or payoff is None or kind is None:
            continue
        exit_cost = 0.0 if gross else float(
            costs["stop_exit_bp"] if kind in ("stop", "gap_stop")
            else costs["time_exit_bp"])
        held_minutes = (window.deadline - window.entry_bar_start).total_seconds() / 60
        borrow_fraction = held_minutes / 390.0 if side == "short" else 0.0
        cost = entry_cost + exit_cost + borrow_rate * borrow_fraction
        out.append({
            "session": window.session,
            "net": payoff - cost, "gross": payoff, "cost": cost,
            "stop_hit": kind in ("stop", "gap_stop"),
            "gap_stop": kind == "gap_stop",
            "time_exit": kind == "time",
        })
    return out


def _session_mean(values: list[dict[str, Any]]) -> dict[str, float]:
    sessions: dict[date, list[dict[str, Any]]] = {}
    for value in values:
        sessions.setdefault(value["session"], []).append(value)
    means = []
    for rows in sessions.values():
        count = len(rows)
        means.append({
            "p_net_profit": sum(1 for row in rows if row["net"] > 0) / count,
            "ev_net_bp": sum(row["net"] for row in rows) / count,
            "ev_gross_bp": sum(row["gross"] for row in rows) / count,
            "cost_bp": sum(row["cost"] for row in rows) / count,
            "stop_hit_rate": sum(1 for row in rows if row["stop_hit"]) / count,
            "gap_stop_rate": sum(1 for row in rows if row["gap_stop"]) / count,
            "time_exit_rate": sum(1 for row in rows if row["time_exit"]) / count,
        })
    return {key: sum(row[key] for row in means) / len(means) for key in means[0]}


def _window_hash(windows: list[Window]) -> str:
    keys = sorted(f"{w.ticker}:{w.entry_bar_start.isoformat()}" for w in windows)
    return hashlib.sha256("\n".join(keys).encode()).hexdigest()[:24]


def _validate_mass(probabilities: dict[str, float]) -> None:
    for key, value in probabilities.items():
        _unit(value, key)
    if abs(sum(probabilities.values()) - 1.0) > 1e-6:
        raise EstimateError(
            f"probability mass {sum(probabilities.values()):.9f} does not sum to 1")


def _leq(value: Any, moment: datetime) -> bool:
    from ..clock import parse_utc
    parsed = parse_utc(str(value))
    return parsed <= moment


def _unit(value: float, name: str) -> None:
    if not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
        raise EstimateError(f"{name} is not a finite probability: {value!r}")


def _finite(value: float, name: str) -> None:
    if not math.isfinite(float(value)):
        raise EstimateError(f"{name} is not finite: {value!r}")


def _positive(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def dataset_fingerprint(dataset: Dataset, tickers: Iterable[str]) -> str:
    """Stable digest of one fit's windows, used in records and replays."""
    payload = [[window.ticker, window.entry_bar_start.isoformat(),
                round(window.r_bp, 9)] for window in dataset.all_windows(tickers)]
    return hashlib.sha256(json.dumps(sorted(payload)).encode()).hexdigest()[:24]
