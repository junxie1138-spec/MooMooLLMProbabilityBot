"""Strict §10.2 plan contract and the §11.6 universe-policy fingerprint.

The LLM may propose only this shape. Anything else is a rejected plan, never a
coerced one: a lenient parser turns a malformed plan into a trade.
"""

from __future__ import annotations

from typing import Any

STANCES = ("long", "hedge", "watch")
ROLES = ("core", "satellite", "hedge")
ACTIONS = ("add", "remove", "hold")
REGIME_LABELS = ("risk_on", "neutral", "risk_off")
# board metric names the LLM is allowed to cite; anything else is invented
NUMERIC_SUPPORT = ("rel_5d", "rel_20d", "ew_return_5", "ew_return_20",
                   "breadth_up", "pct_above_ma20")

_TOP_KEYS = {"regime", "themes", "changes", "abstain"}
_THEME_KEYS = {"theme", "stance", "confidence", "horizon_days", "numeric_support",
               "story_ids", "tickers"}
_REGIME_KEYS = {"label", "confidence"}
_CHANGE_KEYS = {"action", "ticker", "reason"}
_TICKER_KEYS = {"ticker", "role"}


class PlanError(ValueError):
    pass


def _mapping(value: Any, what: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PlanError(f"{what} must be an object")
    unknown = set(value) - allowed
    if unknown:
        raise PlanError(f"{what} has unknown keys: {sorted(unknown)}")
    return value


def _number(value: Any, what: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanError(f"{what} must be a number")
    if not lo <= float(value) <= hi:
        raise PlanError(f"{what} must be in [{lo}, {hi}]")
    return float(value)


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"{what} must be a non-empty string")
    return value.strip()


def _text_list(value: Any, what: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise PlanError(f"{what} must be a list of strings")
    return [item.strip() for item in value if item.strip()]


def parse_plan(raw: Any) -> dict[str, Any]:
    """Returns the normalized plan or raises PlanError. Semantic checks
    (selectability, quotas, churn) belong to the validator."""
    raw = _mapping(raw, "plan", _TOP_KEYS)
    for key in _TOP_KEYS:
        if key not in raw:
            raise PlanError(f"plan is missing {key!r}")
    regime = _mapping(raw["regime"], "regime", _REGIME_KEYS)
    label = regime.get("label")
    if label not in REGIME_LABELS:
        raise PlanError(f"regime.label must be one of {REGIME_LABELS}")
    confidence = _number(regime.get("confidence", 0.0), "regime.confidence", 0.0, 1.0)
    if not isinstance(raw["abstain"], bool):
        raise PlanError("abstain must be a bool")
    if not isinstance(raw["themes"], list):
        raise PlanError("themes must be a list")
    themes = []
    for i, theme in enumerate(raw["themes"]):
        theme = _mapping(theme, f"themes[{i}]", _THEME_KEYS)
        for key in _THEME_KEYS:
            if key not in theme:
                raise PlanError(f"themes[{i}] is missing {key!r}")
        stance = theme["stance"]
        if stance not in STANCES:
            raise PlanError(f"themes[{i}].stance must be one of {STANCES}")
        horizon = theme["horizon_days"]
        if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
            raise PlanError(f"themes[{i}].horizon_days must be a positive integer")
        tickers = []
        for j, item in enumerate(theme["tickers"]):
            item = _mapping(item, f"themes[{i}].tickers[{j}]", _TICKER_KEYS)
            ticker = _text(item.get("ticker", ""), f"themes[{i}].tickers[{j}].ticker")
            role = item.get("role")
            if role not in ROLES:
                raise PlanError(f"themes[{i}].tickers[{j}].role must be one of {ROLES}")
            tickers.append({"ticker": ticker.upper(), "role": role})
        support = _text_list(theme["numeric_support"],
                             f"themes[{i}].numeric_support")
        bad = [item for item in support if item not in NUMERIC_SUPPORT]
        if bad:
            raise PlanError(f"themes[{i}] cites invented numeric support: {bad}")
        themes.append({
            "theme": _text(theme["theme"], f"themes[{i}].theme"),
            "stance": stance,
            "confidence": _number(theme["confidence"], f"themes[{i}].confidence",
                                  0.0, 1.0),
            "horizon_days": horizon,
            "numeric_support": support,
            "story_ids": _text_list(theme["story_ids"], f"themes[{i}].story_ids"),
            "tickers": tickers,
        })
    if not isinstance(raw["changes"], list):
        raise PlanError("changes must be a list")
    changes = []
    for i, change in enumerate(raw["changes"]):
        change = _mapping(change, f"changes[{i}]", _CHANGE_KEYS)
        action = change.get("action")
        if action not in ACTIONS:
            raise PlanError(f"changes[{i}].action must be one of {ACTIONS}")
        reason = change.get("reason", "")
        if not isinstance(reason, str):
            raise PlanError(f"changes[{i}].reason must be a string")
        changes.append({"action": action,
                        "ticker": _text(change.get("ticker", ""),
                                        f"changes[{i}].ticker").upper(),
                        "reason": reason.strip()})
    return {"regime": {"label": label, "confidence": confidence},
            "themes": themes, "changes": changes, "abstain": raw["abstain"]}


def universe_policy_fingerprint(config, baskets) -> dict[str, Any]:
    """§11.6 stable calibration input: provider, quota version, basket names
    and order, ETF whitelist version. Membership is deliberately absent, so a
    roster rewrite never starts a new pooling scope."""
    return {
        "provider": str(config.get("universe.provider", "discovery")),
        "quota_version": int(config.get("arrangement.quota_version", 1)),
        "baskets": list(baskets.basket_names()),
        "etf_whitelist_version": int(config.get("arrangement.etf_whitelist_version", 1)),
    }
