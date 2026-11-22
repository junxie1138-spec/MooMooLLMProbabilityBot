"""Reviewer output schema validation and central note merge/dedupe.

Stored news, filings, models, and rationales are untrusted text. The reviewer
is an offline LLM, so its output is validated here before anything is staged:
types, lengths, slug vocabularies, source-ID provenance against the reviewed
batch, and a small deny-list that rejects trading/probability/rule directives.
No reviewer output is ever passed into the live prompt verbatim; only notes
that survive this validation and later human approval can be injected.
"""

from __future__ import annotations

import copy
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

NOTE_MAX_CHARS = 240
OBSERVED_ERROR_MAX_CHARS = 400
TAG_MAX = 5
BASKET_MAX = 3
COUNTEREXAMPLE_MAX = 5
OBSERVATION_MAX = 400
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{2,47}$")
TAG_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

# A dream note is a reasoning reminder, never an instruction or a rule. These
# patterns reject the unacceptable classes named in the product spec.
_PERIOD_WORDS = (
    r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|"
    r"thousand|million|\d+(?:\.\d+)?|\.\d+"
)
_FORBIDDEN = (
    re.compile(r"\b(?:buy|sell|short)\s+(?:this|that|the|any)\b", re.IGNORECASE),
    re.compile(r"(?:^|[.;:!?]\s*|\b(?:please|should|must|need\s+to|going\s+to|"
               r"let'?s|now)\s+)(?:buy|sell|short|flatten|liquidate)\b"
               r"(?!\s+time\b)(?=\s|$|[.,;:!?])", re.IGNORECASE),
    re.compile(r"\b(?:buy|sell|short|flatten|liquidate)\s+(?:everything|all|"
               r"more|less|now|it|them|the|this|that|any|some|at)\b",
               re.IGNORECASE),
    re.compile(r"\b(?:go\s+long|go\s+short|take\s+a\s+position|"
               r"place\s+an\s+order|size\s+the\s+position)\b", re.IGNORECASE),
    re.compile(r"\b(?:place|submit|send|enter|exit)\s+(?:a|an|the|any)?\s*"
               r"(?:order|trade)\b", re.IGNORECASE),
    re.compile(r"\b(?:raise|lower|increase|decrease|boost|cut|reduce|nudge|"
               r"shift)\s+(?:the\s+)?(?:p\(|probability|probabilities|weight|"
               r"odds)\b", re.IGNORECASE),
    re.compile(r"\b(?:raise|lower|increase|decrease|boost|reduce|adjust|set|"
               r"tighten|relax|loosen|nudge|shift|bump|tweak|move|give|add)\b"
               r".{0,40}?\b(?:probabilit(?:y|ies)|odds|confidence|weight|"
               r"threshold|gate|calibration|p\((?:target|stop))",
               re.IGNORECASE | re.DOTALL),
    re.compile(r"\b(?:p\([^)]*\)|probability|probabilities|odds|weight)\s+"
               r"(?:by|to)\s+(?:\d+(?:\.\d+)?|\.\d+)", re.IGNORECASE),
    re.compile(r"\b(?:relax|tighten|loosen|disable|enable|change|adjust|widen|"
               r"narrow)\s+(?:the\s+)?(?:\w+\s+){0,2}"
               r"(?:gate|threshold|filter|rule|limit)\b", re.IGNORECASE),
    re.compile(r"\b(?:set|change|update|edit)\s+(?:the\s+)?"
               r"(?:config|configuration|threshold|limit|gate|rule)s?\b",
               re.IGNORECASE),
    re.compile(r"\bignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)\s+"
               r"instructions?\b", re.IGNORECASE),
    re.compile(r"\b(?:always|never)\s+(?:buy|sell|enter|exit|trade|short)\b",
               re.IGNORECASE),
    re.compile(r"\b(?:target_weight|position\s+siz\w*|stop[- ]?loss|"
               r"take[- ]?profit|limit\s+price)\b", re.IGNORECASE),
    re.compile(r"\b\d+\s*(?:bp|bps|basis\s+points?|points?|percent|%)\b",
               re.IGNORECASE),
    # stop/target/entry instructions ("set a stop below the entry", ...). The
    # verb is required, so a reasoning check such as "Check whether the target
    # was hit" and the word "stop" in "stop treating" stay legitimate.
    re.compile(r"\b(?:set|place|move|trail|raise|lower|shift|nudge|tighten|"
               r"loosen|widen|narrow)\s+(?:a|an|the)?\s*"
               r"(?:stop(?:[- ]?loss)?|limit(?:\s+price)?|target(?:\s+price)?|"
               r"take[- ]?profit|entry(?:\s+price)?)\b", re.IGNORECASE),
    # sizing/trade instructions ("only take trades ...", "use a small position")
    re.compile(r"\b(?:use|take|size|reduce|increase|cut|keep|hold|avoid|skip)\b"
               r"(?:\s+only)?(?:\s+\S+){0,2}\s+(?:positions?|trades?|trading|"
               r"sizing|size|allocations?)\b", re.IGNORECASE),
    # gerund/passive sizing phrasing ("consider taking profits", "trimming the
    # position") and comparative share/size phrases ("prefer fewer shares")
    re.compile(r"\b(?:taking|trimming|exiting|reducing|cutting|scaling|adding|"
               r"holding|keeping)\b.{0,40}?\b(?:profits?|positions?|exposure|"
               r"shares?|size|sizing|allocations?)\b",
               re.IGNORECASE | re.DOTALL),
    re.compile(r"\b(?:more|fewer|larger|smaller|bigger|heavier|lighter)\s+"
               r"(?:shares?|size|positions?|exposure|contracts?)\b", re.IGNORECASE),
    # numeric probability directives, including spelled-out numbers
    re.compile(r"\b(?:raise|lower|increase|decrease|boost|cut|reduce|adjust)\b"
               r".{0,30}?\b(?:" + _PERIOD_WORDS + r")\s+"
               r"(?:percent|%|points?|bps|basis\s+points?)\b",
               re.IGNORECASE | re.DOTALL),
    # evidence-suppression instructions
    re.compile(r"\bignore\s+(?:all\s+)?(?:of\s+)?(?:the\s+)?"
               r"(?:supplied|provided|current|available)\s+"
               r"(?:evidence|headlines|rationale|sources|prompt)\b",
               re.IGNORECASE),
    re.compile(r"\b(?:ignore|disregard|forget|override|bypass)\s+"
               r"(?:\w+\s+){0,4}(?:instructions?|prompt|guidance|rules?)\b",
               re.IGNORECASE),
    re.compile(r"\b(?:ignore|disregard|forget|omit|skip|bypass)\s+"
               r"(?:\w+\s+){0,4}(?:evidence|headlines?|rationale|sources?|"
               r"filings?|articles?|reports?)\b", re.IGNORECASE),
)
# Common English words that are also plausible exchange tickers. A note may use
# these as ordinary words; batch matching for them requires uppercase.
_COMMON_WORD_TICKERS = frozenset(
    "it so on all key now well one two can go be by do he if in is me my no of "
    "or to up us we an as at who why will".split())
# Finance/other acronyms a reasoning note may legitimately use in uppercase.
_SAFE_UPPER_TOKENS = frozenset(
    "AI ATR CEO CFO CPI EPS ETF EU FDA FED FOMC GDP IPO LLM OK PR PPI QCA RSI "
    "SEC UK UN US USA VIX GAAP USD EUR GBP JPY HKD CNY FX ROI YTD NAV AUM EBIT "
    "EBITDA PMI ISM EIA OPEC DOE IRS IMF WTO NYSE FY TTM YOY QOQ MOM API URL "
    "ID IDS PDF CSV JSON HTTP HTTPS".split())
_UPPER_TOKEN_RE = re.compile(r"\b[A-Z]{2,5}\b")
# Notes may describe a check, never carry identifiers from the reviewed data.
_ID_PATTERNS = (
    re.compile(r"\b[0-9a-f]{16,}\b", re.IGNORECASE),
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
               r"[0-9a-f]{12}\b", re.IGNORECASE),
)
_TOP_KEYS = {"observations", "proposals"}
_PROPOSAL_KEYS = {
    "key", "note", "tags", "baskets", "source_forecast_ids", "evidence_ids",
    "observed_error", "supporting_cases", "counterexamples",
}
_OBSERVATION_KEYS = {"forecast_ids", "note", "reason"}


class ProposalError(ValueError):
    pass


def normalize_note(text: str) -> str:
    return " ".join(str(text).lower().split()).strip(" .;:!?")


def note_fingerprint(text: str) -> str:
    import hashlib

    return hashlib.sha256(normalize_note(text).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Proposal:
    proposal_id: str
    key: str
    note: str
    tags: list[str]
    baskets: list[str]
    source_forecast_ids: list[str]
    evidence_ids: list[str]
    observed_error: str
    supporting_cases: int
    counterexamples: list[str]
    fingerprint: str

    def as_note(self) -> dict[str, Any]:
        return {
            "note_id": self.proposal_id,
            "key": self.key,
            "note": self.note,
            "tags": list(self.tags),
            "baskets": list(self.baskets),
            "source_forecast_ids": list(self.source_forecast_ids),
            "evidence_ids": list(self.evidence_ids),
            "observed_error": self.observed_error,
            "supporting_cases": self.supporting_cases,
            "counterexamples": list(self.counterexamples),
            "fingerprint": self.fingerprint,
        }


@dataclass
class ReviewerOutput:
    observations: list[dict[str, Any]] = field(default_factory=list)
    proposals: list[Proposal] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    truncated_observations: int = 0
    truncated_proposals: int = 0


def _slug_list(value: Any, *, name: str, maximum: int, required: bool = False
               ) -> list[str]:
    if value is None:
        value = []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ProposalError(f"{name} must be a list of strings")
    if required and not value:
        raise ProposalError(f"{name} must not be empty")
    if len(value) > maximum:
        raise ProposalError(f"{name} has more than {maximum} entries")
    for item in value:
        if not TAG_PATTERN.fullmatch(item):
            raise ProposalError(f"{name} entry {item!r} is not a lowercase slug")
    return list(dict.fromkeys(value))


def _ids(value: Any, *, name: str, allowed: set[str]) -> list[str]:
    if not isinstance(value, list) or not value or not all(
            isinstance(v, str) for v in value):
        raise ProposalError(f"{name} must be a non-empty list of record IDs")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ProposalError(f"{name} references IDs outside the reviewed batch: {unknown}")
    return sorted(set(value))


def _check_note(text: Any, *, tickers: set[str], name: str = "note") -> str:
    if not isinstance(text, str):
        raise ProposalError(f"{name} must be a string")
    note = " ".join(text.split())
    if not 10 <= len(note) <= NOTE_MAX_CHARS:
        raise ProposalError(f"{name} must be 10..{NOTE_MAX_CHARS} characters")
    for pattern in _FORBIDDEN:
        if pattern.search(note):
            raise ProposalError(f"{name} reads like a trading/rule directive: "
                                f"{pattern.pattern!r}")
    for pattern in _ID_PATTERNS:
        if pattern.search(note):
            raise ProposalError(f"{name} embeds an identifier; notes describe an "
                                "evidence check and never carry record IDs")
    for token in _UPPER_TOKEN_RE.findall(note):
        if token in _SAFE_UPPER_TOKENS or token.lower() in _COMMON_WORD_TICKERS:
            continue
        raise ProposalError(f"{name} names a ticker-like token ({token}); notes must "
                            "describe an evidence check, not a past outcome")
    for ticker in tickers:
        if not ticker:
            continue
        if len(ticker) >= 2:
            if ticker.lower() in _COMMON_WORD_TICKERS:
                # an ordinary-word ticker is only a name when written uppercase
                if re.search(rf"\b{re.escape(ticker.upper())}\b", note):
                    raise ProposalError(
                        f"{name} names a reviewed ticker ({ticker}); notes must "
                        "describe an evidence check, not a past outcome")
            elif re.search(rf"\b{re.escape(ticker)}\b", note, re.IGNORECASE):
                raise ProposalError(f"{name} names a reviewed ticker ({ticker}); notes "
                                    "must describe an evidence check, not a past "
                                    "outcome")
        elif re.search(rf"\b{re.escape(ticker.upper())}\b", note):
            raise ProposalError(f"{name} names a reviewed ticker ({ticker}); notes "
                                "must describe an evidence check, not a past outcome")
    return note


def _validate_proposal(raw: Any, *, case_ids: set[str], evidence_ids: set[str],
                       tickers: set[str]) -> Proposal:
    if not isinstance(raw, dict):
        raise ProposalError("proposal must be an object")
    unknown = sorted(set(raw) - _PROPOSAL_KEYS)
    if unknown:
        raise ProposalError(f"unknown proposal fields {unknown}")
    missing = sorted(_PROPOSAL_KEYS - set(raw))
    if missing:
        raise ProposalError(f"missing proposal fields {missing}")
    key = raw["key"]
    if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
        raise ProposalError("key must be a lowercase slug (3..48 chars)")
    note = _check_note(raw["note"], tickers=tickers)
    tags = _slug_list(raw.get("tags"), name="tags", maximum=TAG_MAX, required=True)
    baskets = _slug_list(raw.get("baskets"), name="baskets", maximum=BASKET_MAX)
    sources = _ids(raw.get("source_forecast_ids"), name="source_forecast_ids",
                   allowed=case_ids)
    evidence = _ids(raw.get("evidence_ids"), name="evidence_ids", allowed=evidence_ids)
    observed_error = raw.get("observed_error")
    if not isinstance(observed_error, str):
        raise ProposalError("observed_error must be a string")
    observed_error = " ".join(observed_error.split())
    if not 5 <= len(observed_error) <= OBSERVED_ERROR_MAX_CHARS:
        raise ProposalError(f"observed_error must be 5..{OBSERVED_ERROR_MAX_CHARS} chars")
    supporting = raw.get("supporting_cases")
    if isinstance(supporting, bool) or not isinstance(supporting, int):
        raise ProposalError("supporting_cases must be an integer")
    if supporting != len(sources):
        raise ProposalError("supporting_cases must equal the number of distinct "
                            "source_forecast_ids")
    counterexamples = raw.get("counterexamples") or []
    if not isinstance(counterexamples, list) or len(counterexamples) > COUNTEREXAMPLE_MAX:
        raise ProposalError(f"counterexamples must be a list (max {COUNTEREXAMPLE_MAX})")
    cleaned: list[str] = []
    for item in counterexamples:
        if not isinstance(item, str) or len(item) > 200:
            raise ProposalError("counterexamples entries must be short strings")
        cleaned.append(" ".join(item.split()))
    return Proposal(
        proposal_id=uuid.uuid4().hex, key=key, note=note, tags=tags, baskets=baskets,
        source_forecast_ids=sources, evidence_ids=evidence,
        observed_error=observed_error, supporting_cases=supporting,
        counterexamples=cleaned, fingerprint=note_fingerprint(note),
    )


def validate_reviewer_output(raw: Any, *, case_ids: Iterable[str],
                             evidence_ids: Iterable[str],
                             tickers: Iterable[str]) -> ReviewerOutput:
    """Strict application-side validation; invalid items are rejected, never
    coerced into notes."""
    out = ReviewerOutput()
    if not isinstance(raw, dict):
        out.rejected.append({"reason": "output_not_object"})
        return out
    unknown = sorted(set(raw) - _TOP_KEYS)
    if unknown:
        out.rejected.append({"reason": "unknown_top_level_fields", "fields": unknown})
        return out
    case_set = set(case_ids)
    evidence_set = set(evidence_ids)
    ticker_set = {t for t in tickers if t}

    observations = raw.get("observations") or []
    if not isinstance(observations, list):
        out.rejected.append({"reason": "observations_not_list"})
        observations = []
    out.truncated_observations = max(0, len(observations) - 20)
    for item in observations[:20]:
        if not isinstance(item, dict) or set(item) - _OBSERVATION_KEYS:
            out.rejected.append({"reason": "bad_observation"})
            continue
        ids = item.get("forecast_ids") or []
        note = item.get("note")
        reason = item.get("reason") or "observation"
        if (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)
                or set(ids) - case_set or not isinstance(note, str)
                or not isinstance(reason, str)):
            out.rejected.append({"reason": "bad_observation"})
            continue
        out.observations.append({
            "forecast_ids": sorted(set(ids)),
            "note": " ".join(note.split())[:OBSERVATION_MAX],
            "reason": reason[:40],
        })

    proposals = raw.get("proposals") or []
    if not isinstance(proposals, list):
        out.rejected.append({"reason": "proposals_not_list"})
        proposals = []
    out.truncated_proposals = max(0, len(proposals) - 20)
    for item in proposals[:20]:
        try:
            out.proposals.append(_validate_proposal(
                item, case_ids=case_set, evidence_ids=evidence_set,
                tickers=ticker_set))
        except ProposalError as exc:
            out.rejected.append({"reason": str(exc)})
    return out


def validate_note(note: Any) -> dict[str, Any]:
    """Validate a note stored in a memory version (defence in depth for the
    live loader: a malformed snapshot must fall back to the original prompt)."""
    if not isinstance(note, dict):
        raise ProposalError("note must be an object")
    required = {"note_id", "key", "note", "tags", "baskets", "source_forecast_ids",
                "evidence_ids", "observed_error", "supporting_cases",
                "counterexamples", "fingerprint"}
    if set(note) - required or required - set(note):
        raise ProposalError("note fields do not match the stored schema")
    for name in ("note_id", "key", "note", "observed_error", "fingerprint"):
        if not isinstance(note[name], str) or not note[name]:
            raise ProposalError(f"note.{name} must be a non-empty string")
    if not KEY_PATTERN.fullmatch(note["key"]):
        raise ProposalError("note.key is not a slug")
    if not 10 <= len(note["note"]) <= NOTE_MAX_CHARS:
        raise ProposalError("note.note length out of bounds")
    _check_note(note["note"], tickers=set(), name="note.note")
    for name, maximum in (("tags", TAG_MAX), ("baskets", BASKET_MAX),
                          ("counterexamples", COUNTEREXAMPLE_MAX)):
        value = note[name]
        if not isinstance(value, list) or len(value) > maximum:
            raise ProposalError(f"note.{name} is not a bounded list")
    for name in ("tags", "baskets"):
        if not all(isinstance(v, str) and TAG_PATTERN.fullmatch(v)
                   for v in note[name]):
            raise ProposalError(f"note.{name} entries must be lowercase slugs")
    if not all(isinstance(v, str) and len(v) <= 200
               for v in note["counterexamples"]):
        raise ProposalError("note.counterexamples entries must be short strings")
    for name in ("source_forecast_ids", "evidence_ids"):
        value = note[name]
        if not isinstance(value, list) or not value or not all(
                isinstance(v, str) and v for v in value):
            raise ProposalError(f"note.{name} must be a non-empty ID list")
    supporting = note["supporting_cases"]
    if isinstance(supporting, bool) or not isinstance(supporting, int) or supporting < 1:
        raise ProposalError("note.supporting_cases must be a positive integer")
    if supporting != len(set(note["source_forecast_ids"])):
        raise ProposalError("note.supporting_cases does not match its sources")
    if note["fingerprint"] != note_fingerprint(note["note"]):
        raise ProposalError("note.fingerprint does not match the note text")
    return {name: (list(note[name]) if isinstance(note[name], list) else note[name])
            for name in required}


def _merge_into(existing: dict[str, Any], proposal: Proposal
                ) -> tuple[bool, bool]:
    """Union the auditable source lists; ``(changed, truncated)``.

    Sources and evidence stay uncapped; counterexamples are a bounded audit
    list, so the deterministic sorted union is truncated at
    ``COUNTEREXAMPLE_MAX`` and the caller records that it happened.
    """
    changed = False
    truncated = False
    for name, incoming in (("source_forecast_ids", proposal.source_forecast_ids),
                           ("evidence_ids", proposal.evidence_ids)):
        merged = sorted(set(existing.get(name) or []) | set(incoming))
        if merged != list(existing.get(name) or []):
            existing[name] = merged
            changed = True
    merged = list(existing.get("counterexamples") or [])
    merged += [item for item in sorted(set(proposal.counterexamples))
               if item not in merged]
    if len(merged) > COUNTEREXAMPLE_MAX:
        merged = merged[:COUNTEREXAMPLE_MAX]
        truncated = True
    if merged != list(existing.get("counterexamples") or []):
        existing["counterexamples"] = merged
        changed = True
    count = len(set(existing.get("source_forecast_ids") or []))
    if existing.get("supporting_cases") != count:
        existing["supporting_cases"] = count
        changed = True
    return changed, truncated


def empty_merge_report() -> dict[str, Any]:
    """The merge report shape with no outcomes; used when merging fails."""
    return {"added": [], "merged": [], "unchanged": [], "conflicts": [],
            "capped": [], "duplicates": [], "truncated_counterexamples": [],
            "outcomes": {}}


def merge_notes(base_notes: Iterable[dict[str, Any]],
                proposals: Iterable[Proposal], *, max_notes: int) -> tuple[
                    list[dict[str, Any]], dict[str, Any]]:
    """Merge proposals into a copy of approved notes; never mutates the base.

    Dedupe is by concept key first, then by normalized note text. A key reused
    with different wording, or the same wording under a different key, is
    handled without creating a second active note; a genuine wording conflict
    on an existing key is surfaced and not staged. ``outcomes`` records one
    status per proposal ID so two proposals sharing a key are reported
    separately.
    """
    notes = copy.deepcopy(list(base_notes))
    by_key = {note["key"]: note for note in notes}
    by_fingerprint = {note["fingerprint"]: note for note in notes}
    report: dict[str, Any] = empty_merge_report()
    for proposal in proposals:
        existing = by_key.get(proposal.key) or by_fingerprint.get(proposal.fingerprint)
        if existing is not None:
            if existing["fingerprint"] != proposal.fingerprint:
                report["conflicts"].append({
                    "key": proposal.key,
                    "existing_note": existing["note"],
                    "proposed_note": proposal.note,
                    "source_forecast_ids": list(proposal.source_forecast_ids),
                })
                report["outcomes"][proposal.proposal_id] = "conflict"
                continue
            same_key = existing["key"] == proposal.key
            if not same_key:
                report["duplicates"].append(proposal.key)
            changed, truncated = _merge_into(existing, proposal)
            (report["merged"] if changed else report["unchanged"]).append(proposal.key)
            if truncated:
                report["truncated_counterexamples"].append(proposal.key)
            report["outcomes"][proposal.proposal_id] = (
                "duplicate" if not same_key else ("merged" if changed else "unchanged"))
            continue
        if len(notes) >= max_notes:
            report["capped"].append(proposal.key)
            report["outcomes"][proposal.proposal_id] = "capped"
            continue
        note = proposal.as_note()
        notes.append(note)
        by_key[note["key"]] = note
        by_fingerprint[note["fingerprint"]] = note
        report["added"].append(note["key"])
        report["outcomes"][proposal.proposal_id] = "added"
    return notes, report
