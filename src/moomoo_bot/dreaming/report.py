"""Self-contained markdown report for one offline dream run.

The report is the human approval surface: it shows selection counts, the
reconstructed point-in-time packet for every reviewed forecast, the matured
label in a clearly separated retrospective block, validated proposals with
their audit IDs, the merge/dedupe result, and the data limitations. It is
written next to (never instead of) the append-only run record.
"""

from __future__ import annotations

from typing import Any

from .packet import OUTCOMES, ReviewCase, Selection
from .proposals import COUNTEREXAMPLE_MAX, Proposal

_SECTION = "─" * 72


def _cell(value: Any, limit: int = 160) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return text.replace("|", "\\|")[:limit]


def _probs(values: dict[str, float] | None) -> str:
    if not values:
        return "—"
    return " / ".join(f"{name} {values[name]:.2f}" for name in OUTCOMES)


def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return f"{value:.{digits}f}"
    return str(value)


def _skipped_text(skipped: dict[str, Any]) -> str:
    return ", ".join(f"{key}={value}" for key, value in skipped.items()) or "none"


def _status_line(run: dict[str, Any]) -> str:
    status = run.get("status")
    if status == "staged":
        base = run.get("base_version")
        base_text = f"v{base}" if base is not None else "no active memory"
        return (f"staged memory v{run.get('staged_version')} from {base_text} — "
                "report-only, not live until approved; live injection also needs "
                "its own flag")
    if status == "empty":
        return "no eligible completed forecasts at this cutoff — nothing reviewed"
    if status == "failed":
        if any("stage" in error for error in run.get("errors") or []):
            return "staging skipped or failed; this run staged nothing"
        return "reviewer failed; this run staged nothing"
    if status == "no_proposals":
        return "reviewer returned no reusable lessons; memory unchanged"
    if status == "conflicts":
        return "proposals conflicted with approved notes; memory unchanged"
    if status == "capped":
        return "proposals exceeded the note limit; memory unchanged"
    if status == "no_changes":
        return "proposals matched existing approved notes; memory unchanged"
    return str(status)


def _case_block(index: int, case: ReviewCase) -> list[str]:
    lines = [
        f"### {index}. {case.ticker} — forecast `{case.forecast_id}`",
        "",
        f"- forecast_at: `{case.as_of}` · action: `{case.action}` · "
        f"basket: `{case.basket or 'unknown'}`",
        f"- horizon: {case.horizon_bars} bars / {case.horizon_minutes} min · "
        f"screen `{case.screen_hash[:16]}` · geometry `{case.geometry_hash[:16]}`",
        f"- model probabilities: {_probs(case.probabilities)} · "
        f"direction: {_num(case.direction_probability)}",
        f"- recorded base rates: {_probs(case.base_probabilities)} · "
        f"recorded weight: {_num(case.calibration_weight)} · "
        f"blended: {_probs(case.blended_probabilities)}",
        "",
        f"Rationale (as returned): “{_cell(case.rationale, 1200)}”",
        "",
        f"Cited evidence IDs ({len(case.cited_ids)}): "
        f"{', '.join(f'`{i}`' for i in case.cited_ids) or 'none'}",
        "",
        f"Supplied evidence IDs ({len(case.supplied_ids)}): "
        f"{', '.join(f'`{i}`' for i in case.supplied_ids)}",
        "",
    ]
    if case.evidence:
        lines += [
            "| evidence | cited | admitted | published | source | title |",
            "|---|---|---|---|---|---|",
        ]
        for item in case.evidence:
            provenance = item.get("provenance") or {}
            shown = item.get("shown") or {}
            lines.append(
                f"| `{_cell(item.get('id'), 40)}` | "
                f"{'yes' if item.get('cited') else 'no'} | "
                f"{_cell(item.get('admitted_at'), 30)} | "
                f"{_cell(provenance.get('published_at'), 30)} | "
                f"{_cell(shown.get('source'))} | "
                f"{_cell(provenance.get('title') or shown.get('summary'), 120)} |")
        lines.append("")
        lines.append("Shown summaries (exactly the text the forecaster received):")
        lines.append("")
        for item in case.evidence:
            shown = item.get("shown") or {}
            lines.append(f"- `{_cell(item.get('id'), 40)}` "
                         f"[{_cell(shown.get('source'))}, {_cell(shown.get('as_of'), 30)}] "
                         f"{_cell(shown.get('summary'), 500)}")
        lines.append("")
    if case.packet_notes:
        lines += ["Packet notes:"] + [f"- {_cell(note, 300)}"
                                      for note in case.packet_notes] + [""]
    retro = case.retrospective
    lines += [
        "**Retrospective — written after the forecast; not visible to the "
        "forecaster:**",
        f"- matured bracket label `{retro.get('label_id')}`: outcome "
        f"`{retro.get('outcome')}`, direction `{retro.get('direction')}`, "
        f"realized R {_num(retro.get('realized_r'))}, MFE {_num(retro.get('mfe'))}, "
        f"MAE {_num(retro.get('mae'))}, ambiguous {retro.get('ambiguous')}",
        f"- label available at `{retro.get('label_available_at')}`; this is a "
        "forecast label, not trade P&L",
        "",
        _SECTION,
        "",
    ]
    return lines


def _proposal_block(proposal: Proposal, status: str) -> list[str]:
    lines = [
        f"### `{proposal.key}` — {status}",
        "",
        f"Note: “{_cell(proposal.note, 400)}”",
        "",
        f"- tags: {', '.join(proposal.tags)} · baskets: "
        f"{', '.join(proposal.baskets) or 'all'}",
        f"- source forecasts: {', '.join(f'`{i}`' for i in proposal.source_forecast_ids)}",
        f"- historical evidence: {', '.join(f'`{i}`' for i in proposal.evidence_ids)}",
        f"- supporting cases: {proposal.supporting_cases}",
        f"- observed error: {_cell(proposal.observed_error, 500)}",
        f"- counterexamples in batch: "
        f"{'; '.join(_cell(c, 160) for c in proposal.counterexamples) or 'none'}",
        f"- fingerprint: `{proposal.fingerprint}`",
        "",
    ]
    return lines


def render_report(*, run: dict[str, Any], selection: Selection, merge: dict[str, Any],
                  proposal_status: dict[str, str], observations: list[dict[str, Any]],
                  rejected: list[dict[str, Any]], errors: list[dict[str, Any]],
                  reviewer: dict[str, Any]) -> str:
    lines = [
        f"# Dream review — {run.get('created_at')}",
        "",
        f"- run: `{run.get('run_id')}`",
        f"- input cutoff: `{run.get('cutoff')}`",
        f"- status: {_status_line(run)}",
        f"- reviewer: role `{reviewer.get('role')}` · prompt "
        f"`{reviewer.get('prompt_version')}` · agent "
        f"`{reviewer.get('agent_id') or 'unset'}`"
        f"{' v' + str(reviewer.get('agent_version')) if reviewer.get('agent_version') else ''}",
        f"- live injection flag: "
        f"{'enabled' if run.get('live_injection_enabled') else 'disabled'} "
        "(report-only by default)",
        "",
        "This pass only proposes general evidence-check reminders. It never "
        "changes probabilities, calibration, policy, sizing, orders, or any "
        "rule; proposals remain inert until staged notes are explicitly "
        "approved.",
        "",
        _SECTION,
        "",
        "## Selection",
        "",
        f"- forecast lineages: {selection.report.get('forecast_lineages')}",
        f"- eligible completed/labeled: {selection.report.get('eligible')}",
        f"- included: {selection.report.get('included')}",
        f"- skipped: {_skipped_text(selection.report.get('skipped') or {})}",
        f"- included forecast IDs: "
        f"{', '.join(f'`{i}`' for i in selection.report.get('included_forecast_ids') or []) or 'none'}",
        "",
        _SECTION,
        "",
        "## Reviewed forecasts",
        "",
    ]
    if not selection.cases:
        lines += ["No cases were reviewed in this run.", "", _SECTION, ""]
    for index, case in enumerate(selection.cases, start=1):
        lines += _case_block(index, case)

    lines += ["## Proposals", ""]
    proposals = run.get("proposals") or []
    if not proposals:
        lines += ["No valid proposals. Zero proposals is a valid outcome.", ""]
    for item in proposals:
        proposal = Proposal(
            proposal_id=item["note_id"], key=item["key"], note=item["note"],
            tags=list(item["tags"]), baskets=list(item["baskets"]),
            source_forecast_ids=list(item["source_forecast_ids"]),
            evidence_ids=list(item["evidence_ids"]),
            observed_error=item["observed_error"],
            supporting_cases=int(item["supporting_cases"]),
            counterexamples=list(item["counterexamples"]),
            fingerprint=item["fingerprint"])
        lines += _proposal_block(proposal, proposal_status.get(
            item["note_id"], "not staged"))

    lines += [
        _SECTION,
        "",
        "## Merge and dedupe",
        "",
        f"- added: {', '.join(merge.get('added') or []) or 'none'}",
        f"- merged into existing note: {', '.join(merge.get('merged') or []) or 'none'}",
        f"- unchanged: {', '.join(merge.get('unchanged') or []) or 'none'}",
        f"- duplicates by text under another key: "
        f"{', '.join(merge.get('duplicates') or []) or 'none'}",
        f"- conflicts (not staged): {len(merge.get('conflicts') or [])}",
        f"- capped by note limit (not staged): "
        f"{', '.join(merge.get('capped') or []) or 'none'}",
    ]
    if merge.get("truncated_counterexamples"):
        lines.append(
            f"- truncated counterexamples (capped at {COUNTEREXAMPLE_MAX}): "
            f"{', '.join(merge.get('truncated_counterexamples') or [])}")
    lines += [""]
    for conflict in merge.get("conflicts") or []:
        lines += [
            f"- conflict `{conflict.get('key')}` — existing “{_cell(conflict.get('existing_note'), 240)}” "
            f"vs proposed “{_cell(conflict.get('proposed_note'), 240)}”",
        ]
    lines += [""]

    lines += ["## Observations (not memory notes)", ""]
    if observations:
        for observation in observations:
            lines += [f"- [{observation.get('reason')}] "
                      f"{_cell(observation.get('note'), 400)} "
                      f"({', '.join(observation.get('forecast_ids') or [])})"]
    else:
        lines.append("None.")
    lines += [""]

    lines += ["## Rejected reviewer output", ""]
    truncated = run.get("truncated") or {}
    if (rejected or errors or truncated.get("observations")
            or truncated.get("proposals")):
        for item in rejected:
            lines.append(f"- {_cell(item.get('reason'), 300)}")
        if truncated.get("observations") or truncated.get("proposals"):
            lines.append(
                "- truncated before validation (20-per-type batch cap): "
                f"{truncated.get('observations', 0)} observations, "
                f"{truncated.get('proposals', 0)} proposals")
        for item in errors:
            if "stage" in item:
                lines.append(f"- staging: {_cell(item.get('stage'), 300)}")
            elif "report" in item:
                lines.append(f"- report: {_cell(item.get('report'), 300)}")
            else:
                lines.append(f"- batch {item.get('batch')}: {_cell(item.get('error'), 300)}")
    else:
        lines.append("None.")
    lines += [
        "",
        _SECTION,
        "",
        "## Data limitations",
        "",
        "- Only forecasts with immutable supplied interpretations, a valid "
        "rationale, and a matured label available by the cutoff can be "
        "reconstructed; all others are counted in the skip list above.",
        "- The forecaster saw only the interpreted summaries shown here. Full "
        "item text is reviewer-only provenance and may include admission-time "
        "gaps; it was never visible at forecast time.",
        "- Base rates and calibration weights appear only when they were "
        "recorded with the forecast; they are never recomputed from newer data.",
        "- Retrospective labels are bracket outcomes from the existing labeler, "
        "not trade P&L; no fill or P&L data is substituted for them.",
        "- Staged notes are inert. Approval, rollback, and the separate live "
        "feature flag are required before any note can reach a prompt.",
        "",
    ]
    return "\n".join(lines)
