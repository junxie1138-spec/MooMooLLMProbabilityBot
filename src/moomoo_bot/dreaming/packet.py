"""Point-in-time review packets for the offline dreaming pass.

A packet reconstructs what the probability forecaster could actually see when
it ran: the immutable interpretation records it was handed (admitted strictly
before the forecast), the rationale and probabilities it returned, and the
base-rate/weight context recorded with it. The matured label lives in a
separate ``retrospective`` section — it was written after the forecast and is
never presented as forecaster input.

If a supplied interpretation is missing, belongs to another ticker, or was
admitted at/after the forecast, the case is skipped: the review must not claim
the model ignored evidence it may never have seen. Full article text was not
shown to the forecaster; it is included as reviewer-only provenance so a
reviewer can check whether headlines trace back to one announcement.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..clock import parse_utc, to_utc_iso
from ..store.store import EvidenceStore, Record

OUTCOMES = ("target_first", "stop_first", "neither")
SHOWN_SUMMARY_CHARS = 400          # exactly what recent_evidence() hands the model
ITEM_EXCERPT_CHARS = 300
RATIONALE_CHARS = 2000
PROB_SUM_TOL = 0.021


class PacketError(Exception):
    """A case cannot be reconstructed from the records; carries a stable reason."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _line(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _probabilities(value: Any) -> dict[str, float] | None:
    if not isinstance(value, dict) or set(value) != set(OUTCOMES):
        return None
    numbers: dict[str, float] = {}
    for name in OUTCOMES:
        raw = value[name]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        number = float(raw)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            return None
        numbers[name] = number
    if abs(sum(numbers.values()) - 1.0) > PROB_SUM_TOL:
        return None
    return numbers


def _recorded_base(payload: dict[str, Any]) -> dict[str, float] | None:
    """Contemporaneous base rates as recorded; never recomputed from today's data."""
    base = payload.get("base_rates")
    if not isinstance(base, dict):
        return None
    if "probabilities" in base:
        return _probabilities(base.get("probabilities"))
    return _probabilities(base)


def _recorded_weight(payload: dict[str, Any]) -> float | None:
    weights = payload.get("calibration_weights")
    if not isinstance(weights, dict):
        return None
    value = weights.get("w_model")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and 0.0 <= number <= 1.0 else None


def _blend(model: dict[str, float], base: dict[str, float],
           weight: float) -> dict[str, float]:
    values = {name: weight * model[name] + (1.0 - weight) * base[name]
              for name in OUTCOMES}
    total = sum(values.values())
    return {name: values[name] / total for name in OUTCOMES}


@dataclass(frozen=True)
class ReviewCase:
    forecast_id: str
    ticker: str
    basket: str
    as_of: str
    action: str
    horizon_bars: int
    horizon_minutes: int
    screen_hash: str
    geometry_hash: str
    probabilities: dict[str, float]
    direction_probability: float
    rationale: str
    cited_ids: list[str]
    supplied_ids: list[str]
    base_probabilities: dict[str, float] | None
    calibration_weight: float | None
    blended_probabilities: dict[str, float] | None
    evidence: list[dict[str, Any]]
    retrospective: dict[str, Any]
    packet_notes: list[str] = field(default_factory=list)

    def reviewer_dict(self) -> dict[str, Any]:
        """The compact case handed to the offline reviewer (retrospective kept
        in its own clearly-labelled key)."""
        return {
            "forecast_id": self.forecast_id,
            "ticker": self.ticker,
            "basket": self.basket,
            "forecast_at": self.as_of,
            "action": self.action,
            "horizon": {"bars": self.horizon_bars, "minutes": self.horizon_minutes},
            "model_probabilities": dict(self.probabilities),
            "direction_probability": self.direction_probability,
            "base_rate_probabilities": (dict(self.base_probabilities)
                                        if self.base_probabilities else None),
            "calibration_weight": self.calibration_weight,
            "blended_probabilities": (dict(self.blended_probabilities)
                                      if self.blended_probabilities else None),
            "rationale": self.rationale,
            "cited_evidence_ids": list(self.cited_ids),
            "supplied_evidence_ids": list(self.supplied_ids),
            "evidence": [dict(item) for item in self.evidence],
            "retrospective": dict(self.retrospective),
            "packet_notes": list(self.packet_notes),
        }


@dataclass
class Selection:
    cases: list[ReviewCase]
    report: dict[str, Any]


def _lineage_heads(store: EvidenceStore, cutoff: datetime) -> list[Record]:
    """Newest non-superseded forecast record per lineage as of the cutoff,
    mirroring ProbabilityRunner.label_pending (labels attach to this record's
    id). A later supersede must not rewrite what the cutoff saw."""
    lineages: dict[tuple, Record] = {}
    for rec in store.query(type="forecast", as_of=cutoff, limit=100000):
        key = (rec.subject, rec.payload.get("as_of"),
               rec.payload.get("geometry_hash"))
        lineages.setdefault(key, rec)  # newest-first: first seen is the head
    return list(lineages.values())


def _evidence_view(store: EvidenceStore, interp: Record, *, cited: bool,
                   forecast_at: datetime, notes: list[str]) -> dict[str, Any]:
    payload = interp.payload
    item_id = payload.get("source_item_id")
    item = store.get(str(item_id)) if item_id else None
    provenance = None
    if item is not None and item.type == "feed_item":
        if item.recorded_at >= forecast_at:
            notes.append(f"source item for {interp.id} was admitted after the "
                         "forecast; provenance withheld")
        else:
            excerpt = (item.payload.get("normalized") or item.payload.get("text")
                       or item.payload.get("title") or "")
            provenance = {
                "reviewer_only": True,
                "id": item.id,
                "title": _line(item.payload.get("title"), 200),
                "event_type": item.payload.get("event_type"),
                "is_official": bool(item.payload.get("is_official")),
                "published_at": to_utc_iso(item.effective_at),
                "admitted_at": to_utc_iso(item.recorded_at),
                "excerpt": _line(excerpt, ITEM_EXCERPT_CHARS),
            }
    elif item_id:
        notes.append(f"source item for {interp.id} is missing; provenance withheld")
    return {
        "id": interp.id,
        "cited": cited,
        "admitted_at": to_utc_iso(interp.recorded_at),
        # exactly the shape recent_evidence() supplies to the forecaster
        "shown": {
            "as_of": to_utc_iso(interp.effective_at),
            "source": payload.get("source", "unknown"),
            "sentiment": payload.get("sentiment"),
            "importance": payload.get("importance"),
            "summary": str(payload.get("reasoning_summary", ""))[:SHOWN_SUMMARY_CHARS],
        },
        "provenance": provenance,
    }


def _build_case(store: EvidenceStore, head: Record, label: Record,
                cutoff: datetime) -> ReviewCase:
    payload = head.payload
    as_of = parse_utc(str(payload["as_of"]))
    ticker = str(payload.get("ticker") or "")
    parsed = payload.get("parsed_answers") or {}
    bracket = parsed.get("long_bracket") or {}
    probabilities = _probabilities(bracket.get("probs"))
    if probabilities is None:
        raise PacketError("model_probabilities_missing")
    direction = (parsed.get("direction") or {}).get("p")
    if (isinstance(direction, bool) or not isinstance(direction, (int, float))
            or not math.isfinite(float(direction))
            or not 0.0 <= float(direction) <= 1.0):
        raise PacketError("direction_probability_missing")
    raw = payload.get("raw_answers")
    rationale = raw.get("rationale") if isinstance(raw, dict) else None
    if not isinstance(rationale, str) or not rationale.strip():
        raise PacketError("rationale_missing")
    supplied = payload.get("evidence_ids")
    if not isinstance(supplied, list) or not supplied or not all(
            isinstance(value, str) for value in supplied):
        raise PacketError("evidence_ids_missing")
    if len(set(supplied)) != len(supplied):
        raise PacketError("evidence_ids_duplicated")
    cited = raw.get("cited_evidence_ids") if isinstance(raw, dict) else None
    if not isinstance(cited, list) or not all(isinstance(value, str) for value in cited):
        raise PacketError("cited_evidence_ids_missing")
    if len(set(cited)) != len(cited):
        raise PacketError("cited_evidence_ids_duplicated")
    unknown = sorted(set(cited) - set(supplied))
    if unknown:
        raise PacketError("cited_evidence_not_supplied", ",".join(unknown))

    notes: list[str] = []
    evidence: list[dict[str, Any]] = []
    for evidence_id in supplied:
        record = store.get(evidence_id)
        if record is None or record.type != "interpretation":
            raise PacketError("evidence_record_missing", evidence_id)
        if record.recorded_at >= as_of:
            raise PacketError("evidence_admitted_after_forecast", evidence_id)
        if str(record.payload.get("ticker")) != ticker:
            raise PacketError("evidence_ticker_mismatch", evidence_id)
        evidence.append(_evidence_view(
            store, record, cited=evidence_id in set(cited), forecast_at=as_of,
            notes=notes))

    base = _recorded_base(payload)
    weight = _recorded_weight(payload)
    blended = (_blend(probabilities, base, weight)
               if base is not None and weight is not None else None)
    if base is None:
        notes.append("base rates were not recorded with this forecast")
    if weight is None:
        notes.append("no calibration weight was recorded at forecast time; "
                     "blended probabilities omitted")
    if payload.get("base_rate_snapshot_id") and store.get(
            str(payload["base_rate_snapshot_id"])) is None:
        notes.append("base-rate snapshot record referenced by the forecast is missing")

    label_payload = label.payload
    retrospective = {
        "not_visible_to_forecaster": True,
        "label_id": label.id,
        "outcome": label_payload.get("outcome"),
        "direction": label_payload.get("direction"),
        "realized_r": label_payload.get("realized_r"),
        "mfe": label_payload.get("mfe"),
        "mae": label_payload.get("mae"),
        "ambiguous": label_payload.get("ambiguous"),
        "label_available_at": to_utc_iso(label.recorded_at),
        "note": ("matured bracket label (forecast outcome), not trade P&L; it "
                 "was written after the forecast and was not visible to it"),
    }
    return ReviewCase(
        forecast_id=head.id, ticker=ticker,
        basket=str(payload.get("basket") or ""), as_of=to_utc_iso(as_of),
        action=str(payload.get("action") or "unknown"),
        horizon_bars=int(payload.get("horizon_bars") or 0),
        horizon_minutes=int(payload.get("horizon_minutes") or 0),
        screen_hash=str(payload.get("screen_hash") or ""),
        geometry_hash=str(payload.get("geometry_hash") or ""),
        probabilities=probabilities,
        direction_probability=float(direction),
        rationale=_line(rationale, RATIONALE_CHARS),
        cited_ids=sorted(set(cited)), supplied_ids=sorted(set(supplied)),
        base_probabilities=base, calibration_weight=weight,
        blended_probabilities=blended, evidence=evidence,
        retrospective=retrospective, packet_notes=notes,
    )


def build_review_packet(store: EvidenceStore, *, cutoff: datetime,
                        max_cases: int, per_ticker_cap: int = 2,
                        max_evidence_per_case: int = 20) -> Selection:
    """Bounded selection of completed, labeled forecasts before ``cutoff``.

    Eligibility is structural (reconstructable inputs, matured label available
    by the cutoff); inclusion then applies a per-ticker cap and ``max_cases``,
    newest first. Every skipped case is counted with a stable reason.
    """
    heads = _lineage_heads(store, cutoff)
    skipped: Counter = Counter()
    eligible: list[ReviewCase] = []
    absent_label = 0
    for head in heads:
        try:
            as_of = parse_utc(str(head.payload.get("as_of")))
        except (KeyError, TypeError, ValueError):
            skipped["bad_as_of"] += 1
            continue
        if as_of > cutoff:
            skipped["after_cutoff"] += 1
            continue
        # Labels are point-in-time too: a label recorded after the cutoff (even
        # one that later superseded an earlier label) must not be used.
        label = store.latest("forecast_label", subject=head.id, as_of=cutoff)
        if label is None:
            latest_any = store.latest("forecast_label", subject=head.id)
            if latest_any is not None and latest_any.recorded_at > cutoff:
                skipped["label_after_cutoff"] += 1
            else:
                absent_label += 1
                skipped["unlabeled"] += 1
            continue
        if label.payload.get("unlabelable"):
            skipped[f"unlabelable:{label.payload.get('reason') or 'unknown'}"] += 1
            continue
        supplied = head.payload.get("evidence_ids")
        if isinstance(supplied, list) and len(supplied) > max_evidence_per_case:
            skipped["evidence_packet_too_large"] += 1
            continue
        try:
            eligible.append(_build_case(store, head, label, cutoff))
        except PacketError as exc:
            skipped[exc.reason] += 1
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            # A stored payload can carry corrupt scalar fields (e.g. a string
            # horizon); skip that case instead of aborting the whole review.
            skipped["invalid_forecast_payload"] += 1

    eligible.sort(key=lambda case: (case.as_of, case.forecast_id), reverse=True)
    included: list[ReviewCase] = []
    per_ticker: Counter = Counter()
    for case in eligible:
        if per_ticker[case.ticker] >= per_ticker_cap:
            skipped["per_ticker_cap"] += 1
            continue
        if len(included) >= max_cases:
            skipped["max_cases"] += 1
            continue
        included.append(case)
        per_ticker[case.ticker] += 1

    report = {
        "cutoff": to_utc_iso(cutoff),
        "forecast_lineages": len(heads),
        "eligible": len(eligible),
        "included": len(included),
        "skipped": dict(sorted(skipped.items())),
        "included_forecast_ids": [case.forecast_id for case in included],
        "unlabeled": absent_label,
    }
    return Selection(cases=included, report=report)
