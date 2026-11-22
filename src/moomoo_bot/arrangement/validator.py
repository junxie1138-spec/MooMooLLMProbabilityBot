"""Deterministic §10.4/§10.5 validator: plan in, exact 80-slot universe out.

The LLM proposes; this module decides. It never trusts a ticker, a stance, a
story id or a count from the plan. On any doubt it fails closed to the prior
plan instead of shipping a half-valid roster.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..sensorboard.metrics import theme_selectability
from ..sensorboard.registry import load_share_classes

ETF_BASKETS = ("broad_etf", "leveraged", "sector_etf")
STOCK_BASKETS = ("low_vol", "high_vol")

_CLASS_TICKER = re.compile(r"^(?P<root>[A-Z]{1,5})[./-][A-Z]$")


def _share_family(ticker: str, families: dict[str, str]) -> str:
    family = families.get(ticker)
    if family:
        return family
    match = _CLASS_TICKER.match(ticker)
    return f"class:{match.group('root')}" if match else ticker


@dataclass(frozen=True)
class PlanValidation:
    accepted: bool
    reasons: tuple[str, ...] = ()
    universe: dict[str, tuple[str, ...]] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)
    themes: tuple[dict[str, Any], ...] = ()
    changes: tuple[dict[str, Any], ...] = ()
    pending: tuple[dict[str, Any], ...] = ()
    downgraded: tuple[str, ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()


def _fail(reason: str, rejected: list[dict[str, Any]] | None = None) -> PlanValidation:
    return PlanValidation(accepted=False, reasons=(reason,),
                          rejected=tuple(rejected or ()))


def _etf_underlying(node: dict[str, Any]) -> str:
    return str(node.get("inverse_of") or node.get("exposure") or "")


def _long_etf_conflict(ticker: str, node: dict[str, Any],
                       long_etfs: dict[str, dict[str, Any]]) -> bool:
    inverse_of = str(node.get("inverse_of", ""))
    if not inverse_of:
        return False
    # Broad and leveraged core funds coexist with the hedge sleeve by design
    # (§10.7); the conflict rule covers a long *sector* fund and its inverse.
    for other, other_node in long_etfs.items():
        if other == ticker or other_node.get("class") != "sector":
            continue
        if _etf_underlying(other_node) == inverse_of:
            return True
    return False


def _select_etfs(plan_themes: list[dict[str, Any]], *, config, etf_nodes: dict,
                 holdings: set[str], rejected: list[dict[str, Any]],
                 held: set[str] = frozenset(),
                 prior_funds: list[str] | tuple[str, ...] = ()
                 ) -> tuple[dict[str, list[str]], dict[str, str]] | None:
    broad = sorted(t for t, n in etf_nodes.items() if n.get("class") == "broad")
    leveraged = sorted(t for t, n in etf_nodes.items() if n.get("class") == "leveraged")
    if len(broad) < 5 or len(leveraged) < 3:
        return None
    broad = broad[:5]
    lev = leveraged[:min(5, len(leveraged))]
    target = 15 - len(lev)
    whitelist = {str(t).upper() for t in
                 (config.get("arrangement.etf_expression.inverse_whitelist") or [])}
    max_inverse = int(config.get("arrangement.etf_expression.max_inverse_in_universe", 2))

    proposed: list[str] = []
    for theme in plan_themes:
        for item in theme["tickers"]:
            ticker = item["ticker"]
            if ticker in etf_nodes and ticker not in proposed:
                proposed.append(ticker)
    long_etfs = {t: etf_nodes[t] for t in broad + lev}
    sector: list[str] = []
    inverse: list[str] = []
    used_exposure: set[str] = set()

    def usable(ticker: str, want_inverse: bool) -> bool:
        node = etf_nodes[ticker]
        cls = node.get("class")
        if want_inverse:
            if cls != "inverse" or ticker not in whitelist:
                rejected.append({"ticker": ticker, "reason": "inverse not whitelisted"})
                return False
            if len(inverse) >= max_inverse:
                rejected.append({"ticker": ticker, "reason": "inverse quota exceeded"})
                return False
            if _long_etf_conflict(ticker, node, long_etfs):
                rejected.append({"ticker": ticker,
                                 "reason": "long and inverse of the same underlying"})
                return False
        else:
            if cls != "sector":
                rejected.append({"ticker": ticker, "reason": "ETF class not selectable"})
                return False
            if not node.get("primary_sector") and ticker not in holdings:
                rejected.append({"ticker": ticker,
                                 "reason": "unmodeled ETF: no holdings or primary_sector"})
                return False
        # `exposure` is the declared duplicate-exposure key; sector funds that
        # do not declare one fall back to their theme, which is the same
        # underlying basket (e.g. SMH/SOXX share semis_equipment).
        exposure = str(node.get("exposure") or node.get("theme") or "")
        if exposure and exposure in used_exposure:
            rejected.append({"ticker": ticker, "reason": "duplicate exposure"})
            return False
        if exposure:
            used_exposure.add(exposure)
        return True

    for ticker in sorted(t for t in held
                         if etf_nodes.get(t, {}).get("class") in ("sector", "inverse")):
        node = etf_nodes[ticker]
        if node.get("class") == "inverse":
            if usable(ticker, True):
                inverse.append(ticker)
                long_etfs[ticker] = node
        elif len(sector) + len(inverse) < target and usable(ticker, False):
            sector.append(ticker)
            long_etfs[ticker] = node
    for ticker in proposed:
        if ticker in sector or ticker in inverse:
            continue
        node = etf_nodes[ticker]
        if node.get("class") == "inverse":
            if usable(ticker, True):
                inverse.append(ticker)
                long_etfs[ticker] = node
        elif node.get("class") == "sector" and len(sector) + len(inverse) < target:
            if usable(ticker, False):
                sector.append(ticker)
                long_etfs[ticker] = node
    for ticker in sorted(t for t in prior_funds
                         if etf_nodes.get(t, {}).get("class") in ("sector", "inverse")):
        if len(sector) + len(inverse) >= target:
            break
        if ticker in sector or ticker in inverse:
            continue
        node = etf_nodes[ticker]
        if node.get("class") == "inverse":
            if usable(ticker, True):
                inverse.append(ticker)
                long_etfs[ticker] = node
        elif usable(ticker, False):
            sector.append(ticker)
            long_etfs[ticker] = node
    if len(sector) + len(inverse) != target:
        # no whitelist back-fill: a plan that cannot staff the sleeve from
        # held, proposed and prior funds is rejected, never manufactured
        return None
    universe = {"broad_etf": broad, "leveraged": lev,
                "sector_etf": sector + inverse}
    roles = {t: "broad" for t in broad}
    roles.update({t: "leveraged" for t in lev})
    roles.update({t: "sector" for t in sector})
    roles.update({t: "hedge" for t in inverse})
    return universe, roles


def _confirm_churn(adds: list[str], removals: list[str],
                   pending: set[tuple[str, str]],
                   must_keep: set[str]) -> tuple[list[str], list[str], int, int]:
    """Two-plan confirmation, except a held name outside the prior roster is
    reality: keeping it would need an add that can only be confirmed by a plan
    that can never be accepted, and a removal nothing proposed. Returns
    (adds, removals, pairs, held_pairs); adoption pairs are reconciliation and
    must not count against the daily churn cap."""
    ok_adds = ([t for t in adds if t in must_keep]
               + [t for t in adds if t not in must_keep and ("add", t) in pending])
    ok_removals = [t for t in removals if ("remove", t) in pending]
    forced = sum(1 for t in ok_adds if t in must_keep) - len(ok_removals)
    if forced > 0:
        ok_removals += [t for t in removals if t not in ok_removals][:forced]
    pairs = min(len(ok_adds), len(ok_removals))
    return ok_adds, ok_removals, pairs, sum(1 for t in ok_adds[:pairs]
                                            if t in must_keep)


def _prior_universe(prior: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for basket, tickers in ((prior or {}).get("universe") or {}).items():
        for ticker in tickers or ():
            out.setdefault(str(ticker), basket)
    return out


def _split_stocks(chosen: list[str], *, pool: dict[str, dict], prior_basket: dict[str, str],
                  high_share: float) -> dict[str, list[str]] | None:
    """Prior basket wins; fresh names split by 20-session range. A fresh name
    without a range cannot be classified: fail closed (returns None) instead of
    silently biasing every unknown to low_vol. Ties are broken by ticker so the
    split is deterministic and hits the relative share exactly instead of
    sending a whole tie cohort to high_vol."""
    low: list[str] = []
    high: list[str] = []
    fresh: list[str] = []
    for ticker in chosen:
        basket = prior_basket.get(ticker)
        if basket in STOCK_BASKETS:
            (high if basket == "high_vol" else low).append(ticker)
        else:
            fresh.append(ticker)
    if any(pool.get(t, {}).get("range_pct") is None for t in fresh):
        return None
    share = max(0.0, min(1.0, float(high_share)))
    target_high = int(len(fresh) * share + 0.5)
    ordered = sorted(fresh, key=lambda t: (-float(pool[t]["range_pct"]), t))
    high_set = set(ordered[:target_high])
    for ticker in fresh:
        (high if ticker in high_set else low).append(ticker)
    return {"low_vol": sorted(low), "high_vol": sorted(high)}


def validate_plan(plan: dict[str, Any], *, board: dict[str, Any],
                  pool: dict[str, dict], config, etf_nodes: dict[str, dict],
                  baskets_values: dict[str, Any], prior: dict[str, Any] | None,
                  held: set[str], earnings_within: set[str] | None = None
                  ) -> PlanValidation:
    rejected: list[dict[str, Any]] = []
    downgraded: list[str] = []
    quality = set(board.get("data_quality") or [])
    if quality & {"truncated_screen", "industries_thin"}:
        return _fail(f"board_data_quality:{sorted(quality)}", rejected)
    if not plan["themes"]:
        return _fail("no_themes", rejected)
    if plan["abstain"]:
        return _fail("abstain", rejected)
    digest = board.get("story_digest") or {}
    known_stories = {s.get("story_id") for s in digest.get("stories") or []}
    guard = bool(config.get("arrangement.earnings_guard_enabled", False))
    guard_hits = earnings_within or set()

    themes_out: list[dict[str, Any]] = []
    long_themes: list[dict[str, Any]] = []
    seen_themes: set[str] = set()
    for theme in plan["themes"]:
        name = theme["theme"]
        if name in seen_themes:
            rejected.append({"theme": name, "reason": "duplicate theme"})
            continue
        seen_themes.add(name)
        metrics = (board.get("themes") or {}).get(name)
        if not metrics:
            rejected.append({"theme": name, "reason": "theme not on the board"})
            continue
        verdict = theme_selectability(metrics, long_min_rel=float(
            config.get("arrangement.theme_long_rel_5d", 0.0)))
        stance = theme["stance"]
        if stance != "watch" and stance != verdict:
            downgraded.append(name)
            themes_out.append({**theme, "stance": "watch", "verdict": verdict})
            continue
        if stance == "watch":
            themes_out.append({**theme, "verdict": verdict})
            continue
        if not theme["numeric_support"]:
            rejected.append({"theme": name, "reason": "numeric support missing"})
            continue
        absent = [k for k in theme["numeric_support"] if metrics.get(k) is None]
        if absent:
            rejected.append({"theme": name,
                             "reason": f"cited metrics absent on board: {absent}"})
            continue
        invented = [sid for sid in theme["story_ids"] if sid not in known_stories]
        if invented:
            rejected.append({"theme": name, "reason": f"invented story ids {invented}"})
            continue
        good: list[dict[str, str]] = []
        for item in theme["tickers"]:
            ticker = item["ticker"]
            node = etf_nodes.get(ticker)
            if node is not None:
                if stance == "hedge" and node.get("class") != "inverse":
                    rejected.append({"ticker": ticker,
                                     "reason": "hedge theme requires an inverse ETF"})
                    continue
                if stance == "long" and node.get("class") != "sector":
                    rejected.append({"ticker": ticker,
                                     "reason": "structural ETF is not theme-selectable"})
                    continue
                good.append(item)
                continue
            if stance == "hedge":
                rejected.append({"ticker": ticker, "reason": "stock in a hedge theme"})
                continue
            info = pool.get(ticker)
            if info is None:
                rejected.append({"ticker": ticker, "reason": "not in the selectable pool"})
                continue
            if not info.get("selectable"):
                rejected.append({"ticker": ticker, "reason": "plate not selectable"})
                continue
            if guard and ticker in guard_hits:
                rejected.append({"ticker": ticker,
                                 "reason": "earnings inside the guard window"})
                continue
            good.append(item)
        unique: dict[str, dict[str, str]] = {}
        for item in good:
            unique.setdefault(item["ticker"], item)
        good = list(unique.values())
        stocks = [item for item in good if item["ticker"] not in etf_nodes]
        if stance == "long" and not 8 <= len(stocks) <= int(
                config.get("arrangement.max_names_per_theme", 24)):
            rejected.append({"theme": name,
                             "reason": f"theme names {len(stocks)} outside 8-24"})
            continue
        if stance == "hedge" and not [i for i in good if i["ticker"] in etf_nodes]:
            rejected.append({"theme": name, "reason": "hedge theme without an inverse"})
            continue
        validated = {**theme, "tickers": good, "verdict": verdict}
        themes_out.append(validated)
        long_themes.append(validated)

    long_only = [t for t in long_themes if t["stance"] == "long"]
    if len(long_themes) - len(long_only) > 1:
        return _fail("hedge_themes>1", rejected)
    if not int(config.get("arrangement.themes_min", 2)) <= len(long_only) <= int(
            config.get("arrangement.themes_max", 4)):
        return _fail(f"long_themes:{len(long_only)}", rejected)

    prior_sector = list(((prior or {}).get("universe") or {}).get("sector_etf") or ())
    chosen_etfs = _select_etfs([t for t in themes_out if t.get("stance") in
                                ("long", "hedge")],
                               config=config, etf_nodes=etf_nodes,
                               holdings=set((baskets_values.get("etf_holdings") or {})),
                               rejected=rejected, held=held, prior_funds=prior_sector)
    if chosen_etfs is None:
        return _fail("etf_quota_unfillable", rejected)
    etf_universe, etf_roles = chosen_etfs
    placed_etfs = {t for tickers in etf_universe.values() for t in tickers}
    unplaced_held = sorted(t for t in held if t in etf_nodes and t not in placed_etfs)
    if unplaced_held:
        return _fail(f"held_etf_unplaced:{unplaced_held}", rejected)
    etf_basket_tickers = {
        t for name, node in (baskets_values.get("baskets") or {}).items()
        if name in ETF_BASKETS
        for t in (node.get("tickers") if isinstance(node, dict) else node) or ()}
    smuggled = sorted(t for t in held
                      if t in etf_basket_tickers and t not in etf_nodes)
    if smuggled:
        # a held fund outside the whitelist cannot be modeled as a stock; the
        # roster fails closed instead of letting it ride in without a sleeve
        return _fail(f"held_name_unplaced:{smuggled}", rejected)

    planned: list[str] = []
    for theme in long_themes:
        for item in theme["tickers"]:
            ticker = item["ticker"]
            if ticker not in etf_nodes and ticker not in planned:
                planned.append(ticker)
    if len(planned) > 60:
        return _fail("themed_stocks_over_60", rejected)

    prior_basket = _prior_universe(prior)
    prior_stocks = [t for t, b in prior_basket.items() if b in STOCK_BASKETS]
    held_stocks = sorted(t for t in held if t not in etf_nodes)
    if len(held_stocks) > 60:
        return _fail("held_stocks_over_60", rejected)
    chosen: list[str] = []
    for group in (held_stocks, planned, prior_stocks):
        for ticker in group:
            if len(chosen) >= 60:
                break
            if ticker not in chosen and (ticker not in pool or
                                         pool[ticker].get("selectable")
                                         or ticker in held_stocks
                                         or ticker in prior_stocks):
                chosen.append(ticker)
    if len(chosen) < 60:
        # no turnover back-fill: plan + held + prior must staff the 60 slots
        return _fail("stocks_unfillable", rejected)

    changes: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    effective = chosen
    prior_pending = {(str(p.get("action")), str(p.get("ticker")))
                     for p in (prior or {}).get("pending") or ()}
    stock_pairs = 0
    stock_held = 0
    stock_removals: list[str] = []
    stock_adds: list[str] = []
    stock_pending: list[dict[str, Any]] = []
    if prior_stocks:
        prior_set = set(prior_stocks)
        proposed_set = set(chosen)
        adds = sorted(proposed_set - prior_set)
        removals = sorted(prior_set - proposed_set - set(held_stocks))
        ok_adds, ok_removals, stock_pairs, stock_held = _confirm_churn(
            adds, removals, prior_pending, held)
        if stock_pairs:
            stock_removals = ok_removals[:stock_pairs]
            stock_adds = ok_adds[:stock_pairs]
            effective = ([t for t in prior_stocks if t not in set(stock_removals)]
                         + stock_adds)
        stock_pending = ([{"action": "add", "ticker": t} for t in adds
                          if t not in stock_adds]
                         + [{"action": "remove", "ticker": t} for t in removals
                            if t not in set(stock_removals)])
    if len(effective) != 60:
        return _fail(f"stock_count:{len(effective)}", rejected)
    # checked on the roster that would ship, after churn confirmation: a plan
    # that stages a legal swap may still list both classes during the wait
    families = load_share_classes(config)
    seen_families: dict[str, str] = {}
    duplicate_classes: list[str] = []
    for ticker in effective:
        family = _share_family(ticker, families)
        if family in seen_families:
            duplicate_classes.append(f"{seen_families[family]}/{ticker}")
        else:
            seen_families[family] = ticker
    if duplicate_classes:
        return _fail(f"duplicate_share_class:{','.join(sorted(duplicate_classes))}", rejected)

    # sector/inverse funds follow the same two-plan confirmation as stocks;
    # broad/leveraged are fixed by the whitelist and never churn
    final_sector = list(etf_universe["sector_etf"])
    etf_pairs = 0
    etf_held = 0
    etf_pending: list[dict[str, Any]] = []
    if prior_sector and len(prior_sector) == len(final_sector):
        prior_funds, final_funds = set(prior_sector), set(final_sector)
        adds = sorted(final_funds - prior_funds)
        removals = sorted(prior_funds - final_funds)
        ok_adds, ok_removals, etf_pairs, etf_held = _confirm_churn(
            adds, removals, prior_pending, held)
        kept = prior_funds - set(ok_removals[:etf_pairs])
        etf_universe["sector_etf"] = sorted(kept | set(ok_adds[:etf_pairs]))
        etf_pending = ([{"action": "add", "ticker": t} for t in adds
                        if t not in ok_adds[:etf_pairs]]
                       + [{"action": "remove", "ticker": t} for t in removals
                          if t not in ok_removals[:etf_pairs]])
    elif prior_sector:
        # a whitelist resize is a policy event, not a churn wish; shipping the
        # whole sleeve at once must never bypass the two-plan gate and the cap
        return _fail("sector_sleeve_resized", rejected)
    if 2 * ((stock_pairs - stock_held) + (etf_pairs - etf_held)) > int(
            config.get("arrangement.max_changes_per_day", 10)):
        return _fail("churn_limit_exceeded", rejected)
    applied_funds = set(prior_sector) ^ set(etf_universe["sector_etf"])
    changes = ([{"action": "remove", "ticker": t} for t in stock_removals]
               + [{"action": "add", "ticker": t} for t in stock_adds]
               + [{"action": "remove", "ticker": t}
                  for t in sorted(applied_funds - set(etf_universe["sector_etf"]))]
               + [{"action": "add", "ticker": t}
                  for t in sorted(applied_funds & set(etf_universe["sector_etf"]))])
    pending = stock_pending + etf_pending

    stocks = _split_stocks(effective, pool=pool, prior_basket=prior_basket,
                           high_share=float(config.get("discovery.high_vol_share", 0.5)))
    if stocks is None:
        return _fail("range_pct_missing", rejected)
    universe = {**etf_universe,
                "low_vol": stocks["low_vol"], "high_vol": stocks["high_vol"]}
    roles = {t: "core" for t in effective}
    roles.update({item["ticker"]: item["role"] for theme in long_themes
                  for item in theme["tickers"] if item["ticker"] in roles})
    roles.update({t: "held" for t in held_stocks})
    roles.update(etf_roles)
    for ticker in etf_universe["sector_etf"]:
        roles.setdefault(ticker, "hedge" if etf_nodes.get(
            ticker, {}).get("class") == "inverse" else "sector")
    placed = {t for tickers in universe.values() for t in tickers}
    if len(placed) != 80:
        return _fail("universe_not_80_unique", rejected)
    unplaced = sorted(t for t in held if t not in placed
                      or (t in etf_basket_tickers and t not in etf_nodes))
    if unplaced:
        return _fail(f"held_name_unplaced:{unplaced}", rejected)
    return PlanValidation(
        accepted=True, universe=universe, roles=roles,
        themes=tuple(themes_out), changes=tuple(changes), pending=tuple(pending),
        downgraded=tuple(sorted(set(downgraded))), rejected=tuple(rejected))
