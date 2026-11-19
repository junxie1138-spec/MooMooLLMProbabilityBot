"""Strict parser for the minimal equity probability forecast (PRD §7.2).

Never coerces: a question with any issue is dropped from the parsed answers and
recorded in `issues`; the runner treats any issue as no-action after one repair.
The published contract (`contracts/probability_forecast.schema.json`) is the
floor: each answer requires its `type`, `cited_evidence_ids` is required and
unique, and the probability sum tolerance (±0.02) is inclusive.
"""

from __future__ import annotations

import math
from typing import Any

BRACKET_OPTIONS = ("target_first", "stop_first", "neither")
REQUIRED_QUESTIONS = ("long_bracket", "direction")
PROB_SUM_TOL = 0.02
_ALLOWED_ANSWER_KEYS = {
    "long_bracket": {"type", "probabilities", "choice"},
    "direction": {"type", "noul"},
}
_EXPECTED_TYPES = {"long_bracket": "choice", "direction": "noul"}


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_forecast(raw: Any, *, evidence_ids: set[str] | None = None,
                      ) -> tuple[dict[str, Any], list[str]]:
    """Return strictly parsed answers and every issue found.

    A question appears in the parsed output only when its whole answer is
    valid; any defect (missing/unknown/non-finite/out-of-range/non-summing/
    non-argmax/wrong-type) records an issue and omits that question.
    """
    parsed: dict[str, Any] = {}
    issues: list[str] = []
    if not isinstance(raw, dict):
        return {}, [f"forecast must be an object, got {type(raw).__name__}"]

    for qid in REQUIRED_QUESTIONS:
        answer = raw.get(qid)
        if not isinstance(answer, dict):
            issues.append(f"{qid}: missing answer")
            continue
        unexpected = sorted(set(answer) - _ALLOWED_ANSWER_KEYS[qid])
        if unexpected:
            issues.append(f"{qid}: unexpected answer fields {unexpected}")
            continue
        if "type" not in answer:
            issues.append(f"{qid}: type is required")
            continue
        if answer["type"] != _EXPECTED_TYPES[qid]:
            issues.append(f"{qid}: type must be {_EXPECTED_TYPES[qid]!r}")
            continue
        if qid == "direction":
            probability = answer.get("noul")
            if not _finite(probability) or not 0 <= probability <= 1:
                issues.append(f"{qid}: probability must be finite and in [0,1]")
                continue
            parsed[qid] = {"p": float(probability)}
            continue
        probabilities = answer.get("probabilities")
        if not isinstance(probabilities, dict):
            issues.append(f"{qid}: probabilities missing")
            continue
        extra = set(probabilities) - set(BRACKET_OPTIONS)
        missing = [option for option in BRACKET_OPTIONS if option not in probabilities]
        if extra:
            issues.append(f"{qid}: unknown options {sorted(extra)}")
        if missing:
            issues.append(f"{qid}: missing options {missing}")
        if extra or missing:
            continue
        if not all(_finite(probabilities[option]) and 0 <= probabilities[option] <= 1
                   for option in BRACKET_OPTIONS):
            issues.append(f"{qid}: probabilities must be finite and in [0,1]")
            continue
        total = sum(float(probabilities[option]) for option in BRACKET_OPTIONS)
        if abs(total - 1) > PROB_SUM_TOL + 1e-9:
            issues.append(f"{qid}: probabilities sum to {total:.4f}")
            continue
        choice = answer.get("choice")
        argmax = max(BRACKET_OPTIONS, key=lambda option: probabilities[option])
        if choice not in BRACKET_OPTIONS:
            issues.append(f"{qid}: choice {choice!r} is not an option")
            continue
        if probabilities[choice] + 1e-9 < probabilities[argmax]:
            issues.append(f"{qid}: choice {choice!r} is not the argmax ({argmax!r})")
            continue
        parsed[qid] = {
            "choice": choice,
            "probs": {option: float(probabilities[option]) for option in BRACKET_OPTIONS},
        }

    if "cited_evidence_ids" not in raw:
        issues.append("cited_evidence_ids: is required")
    else:
        cited = raw["cited_evidence_ids"]
        if not isinstance(cited, list) or not all(isinstance(value, str) for value in cited):
            issues.append("cited_evidence_ids: must be a list of strings")
        elif len(set(cited)) != len(cited):
            duplicates = sorted({value for value in cited if cited.count(value) > 1})
            issues.append(f"cited_evidence_ids: duplicates {duplicates}")
        elif evidence_ids is not None:
            unknown = sorted(set(cited) - evidence_ids)
            if unknown:
                issues.append(f"cited_evidence_ids: unknown IDs {unknown}")

    rationale = raw.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        issues.append("rationale: must be a non-empty string")

    allowed = set(REQUIRED_QUESTIONS) | {"rationale", "cited_evidence_ids"}
    unexpected = sorted(set(raw) - allowed)
    if unexpected:
        issues.append(f"unexpected forecast fields {unexpected}")
    return parsed, issues


def forecast_is_tradeable(parsed: dict[str, Any], issues: list[str]) -> bool:
    """A tradeable forecast has every required question and zero issues."""
    return not issues and all(question in parsed for question in REQUIRED_QUESTIONS)
