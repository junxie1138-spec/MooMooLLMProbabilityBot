"""Per-basket conformity profiles (plan P3).

There is no generic "good volatility" formula: high ATR is what the high-vol
basket is hunting and exactly what disqualifies a broad-market ETF. The
direction lives in the profile (`prefer: low|high|band`), so flipping a basket
flips the meaning of the same feature value without touching this code.

A basket profile marked `stub: true` is never scored; a basket whose ceiling is
0 is also blocked from entries upstream.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..config import ConfigSnapshot
from .normalize import fit, to_100, weighted_mean


@dataclass(frozen=True)
class ConformityScore:
    basket: str
    score: float | None                     # 0–100, None when nothing could be fit
    components: dict[str, dict[str, Any]] = field(default_factory=dict)
    degraded: list[str] = field(default_factory=list)
    disabled: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"basket": self.basket, "score": self.score, "components": self.components,
                "degraded": self.degraded, "disabled": self.disabled}


def profile_for(basket: str, config: ConfigSnapshot) -> dict[str, Any]:
    return dict(config.get(f"leaderboard.conformity_profiles.{basket}", {}) or {})


def conformity_score(features: Mapping[str, Any], basket: str,
                     config: ConfigSnapshot) -> ConformityScore:
    """`features` is the IntradayFeatures.compute payload's `features` dict."""
    profile = profile_for(basket, config)
    if not profile:
        return ConformityScore(basket, None, degraded=["no_conformity_profile"])
    if profile.get("stub"):
        return ConformityScore(basket, None, degraded=["basket_disabled"], disabled=True)

    components: dict[str, dict[str, Any]] = {}
    degraded: list[str] = []
    parts: list[tuple[float, float]] = []
    for name, spec in sorted(profile.items()):
        if name == "stub" or not isinstance(spec, Mapping):
            continue
        value = features.get(name)
        value = float(value) if isinstance(value, (int, float)) else None
        scored = fit(value, spec)
        weight = float(spec.get("weight", 0.0))
        if scored is None:
            degraded.append(name)
            continue
        components[name] = {"value": value, "fit": scored, "weight": weight,
                            "prefer": spec.get("prefer", "high")}
        parts.append((scored, weight))
    combined = weighted_mean(parts)
    if combined is None:
        degraded.append("no_conformity_features")
        return ConformityScore(basket, None, components, degraded)
    return ConformityScore(basket, to_100(combined), components, degraded)