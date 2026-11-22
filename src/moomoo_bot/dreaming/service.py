"""One-shot offline dreaming service: review, validate, stage, report.

Nothing in this module runs on the live path. A run reads completed forecasts
and their matured labels, asks the offline ``dream_reviewer`` QCA agent for
structured proposals, validates the output in application code, merges it into
a copy of the approved notes, stages a new memory version (never activating
it), appends audit records, and writes a readable report. Failures leave the
active memory untouched.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from ..clock import now_utc, to_utc_iso
from ..config import flag_value
from ..store.store import EvidenceStore
from . import memory
from .packet import build_review_packet
from .proposals import (Proposal, empty_merge_report, merge_notes,
                        validate_reviewer_output)
from .report import render_report
from .review import review_batch, reviewer_versions

PRODUCER = "dreaming"
DEFAULT_MAX_CASES = 40
DEFAULT_PER_TICKER_CAP = 3
DEFAULT_BATCH_SIZE = 8
DEFAULT_MAX_NOTES = 12
DEFAULT_MAX_EVIDENCE = 20


def _limit(config: Any, key: str, default: int) -> int:
    value = config.get(key, default)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


class DreamService:
    def __init__(self, store: EvidenceStore, config: Any, client: Any, *,
                 now=now_utc, report_dir: str | Path | None = None):
        self._store = store
        self._config = config
        self._client = client
        self._now = now
        self._report_dir = report_dir

    # -- run ---------------------------------------------------------------------

    def run(self, *, cutoff: datetime | None = None, max_cases: int | None = None,
            per_ticker_cap: int | None = None,
            batch_size: int | None = None) -> dict[str, Any]:
        started = self._now()
        cutoff = cutoff or started
        # An explicit CLI value wins even when it is 0; only None falls back to
        # config. Clamp, never silently substitute the default.
        max_cases = (max(1, int(max_cases)) if max_cases is not None else _limit(
            self._config, "probability.dreaming.review.max_cases", DEFAULT_MAX_CASES))
        per_ticker_cap = (max(1, int(per_ticker_cap)) if per_ticker_cap is not None
                          else _limit(self._config,
                                      "probability.dreaming.review.per_ticker_cap",
                                      DEFAULT_PER_TICKER_CAP))
        batch_size = (max(1, int(batch_size)) if batch_size is not None else _limit(
            self._config, "probability.dreaming.review.batch_size", DEFAULT_BATCH_SIZE))
        max_evidence = _limit(
            self._config, "probability.dreaming.review.max_evidence_per_case",
            DEFAULT_MAX_EVIDENCE)

        run_id = uuid.uuid4().hex
        created_at = to_utc_iso(started)
        selection = build_review_packet(
            self._store, cutoff=cutoff, max_cases=max_cases,
            per_ticker_cap=per_ticker_cap, max_evidence_per_case=max_evidence)
        reviewer = reviewer_versions(self._config)
        live_enabled = flag_value(
            self._config.get("probability.dreaming.live.enabled", False))

        active = memory.active_memory(self._store)
        base_version = active.get("version") if active else None
        base_notes = list((active or {}).get("notes") or [])

        proposals: list[Proposal] = []
        observations: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        batches_attempted = 0
        batches_ok = 0
        cases_reviewed = 0
        truncated_observations = 0
        truncated_proposals = 0
        cases = selection.cases
        for number, start in enumerate(range(0, len(cases), batch_size)):
            batch = cases[start:start + batch_size]
            batches_attempted += 1
            try:
                raw = review_batch(self._client, batch, active_notes=base_notes,
                                   config=self._config)
            except Exception as exc:  # offline tool: record, never corrupt memory
                errors.append({"batch": number,
                               "error": f"{type(exc).__name__}: {exc}"[:400]})
                continue
            batches_ok += 1
            cases_reviewed += len(batch)
            case_ids = [case.forecast_id for case in batch]
            evidence_ids = [item["id"] for case in batch for item in case.evidence]
            validated = validate_reviewer_output(
                raw, case_ids=case_ids, evidence_ids=evidence_ids,
                tickers=[case.ticker for case in batch])
            proposals.extend(validated.proposals)
            observations.extend(validated.observations)
            rejected.extend(validated.rejected)
            truncated_observations += validated.truncated_observations
            truncated_proposals += validated.truncated_proposals

        max_notes = _limit(
            self._config, "probability.dreaming.memory.max_notes", DEFAULT_MAX_NOTES)
        staged = None
        staging_error: str | None = None
        try:
            notes, merge = merge_notes(base_notes, proposals, max_notes=max_notes)
        except Exception as exc:
            # A corrupt active note must not abort the audit: keep the base
            # snapshot, report no outcomes, and record the failure.
            notes, merge = list(base_notes), empty_merge_report()
            staging_error = f"merge failed: {type(exc).__name__}: {exc}"[:400]
            errors.append({"stage": staging_error})
        finished_at = self._now()
        if staging_error is None and notes != base_notes:
            current = memory.active_memory(self._store)
            current_version = current.get("version") if current else None
            if current_version != base_version:
                staging_error = (f"active memory changed during run "
                                 f"(v{base_version} -> v{current_version}); rerun")
                errors.append({"stage": staging_error[:400]})
            else:
                try:
                    staged = memory.stage_memory(
                        self._store, run_id=run_id, notes=notes,
                        base_version=base_version, diff=merge,
                        conflicts=merge.get("conflicts") or [], now=finished_at)
                except Exception as exc:  # any staging failure is audited, not fatal
                    staging_error = f"{type(exc).__name__}: {exc}"[:400]
                    errors.append({"stage": staging_error})

        outcomes = list((merge.get("outcomes") or {}).values())
        if not cases:
            status = "empty"
        elif not batches_ok:
            status = "failed"
        elif staging_error is not None:
            status = "failed"
        elif not proposals:
            status = "no_proposals"
        elif staged is not None:
            status = "staged"
        elif "conflict" in outcomes:
            status = "conflicts"
        elif "capped" in outcomes:
            status = "capped"
        else:
            status = "no_changes"

        proposal_status = self._proposal_status(proposals, merge)
        if staging_error is not None:
            proposal_status = {
                proposal_id: ("staging failed; not staged"
                              if status in ("added to staged memory",
                                            "merged into existing note",
                                            "merged as duplicate wording")
                              else status)
                for proposal_id, status in proposal_status.items()
            }
        for proposal in proposals:
            self._store.append(
                "dream_proposal",
                {"run_id": run_id, "created_at": created_at,
                 "status": proposal_status[proposal.proposal_id],
                 "proposal": proposal.as_note(), "schema_version": 1},
                producer=PRODUCER, subject=run_id, recorded_at=finished_at)

        run: dict[str, Any] = {
            "run_id": run_id, "created_at": created_at,
            "cutoff": to_utc_iso(cutoff), "status": status,
            "base_version": base_version,
            "staged_version": staged.get("version") if staged else None,
            "selection": selection.report,
            "forecast_ids": selection.report["included_forecast_ids"],
            "reviewer": reviewer, "live_injection_enabled": live_enabled,
            "proposals": [proposal.as_note() for proposal in proposals],
            "observations": observations, "rejected": rejected,
            "truncated": {"observations": truncated_observations,
                          "proposals": truncated_proposals},
            "errors": errors, "merge": merge,
            "counts": {
                "cases_reviewed": cases_reviewed,
                "batches_attempted": batches_attempted,
                "batches_ok": batches_ok, "proposals": len(proposals),
                "observations": len(observations), "rejected": len(rejected),
                "truncated_observations": truncated_observations,
                "truncated_proposals": truncated_proposals,
            },
            "report_path": None, "schema_version": 1,
        }
        try:
            report_text = render_report(
                run=run, selection=selection, merge=merge,
                proposal_status=proposal_status, observations=observations,
                rejected=rejected, errors=errors, reviewer=reviewer)
        except Exception as exc:  # a render bug must not lose the run audit
            render_error = f"{type(exc).__name__}: {exc}"[:400]
            errors.append({"report_render": render_error})
            report_text = (f"# Dream review — {created_at}\n\n"
                           f"Report rendering failed: {render_error}\n")
        try:
            report_path = self._write_report(created_at, report_text)
        except Exception as exc:  # a bad report path must not lose the audit
            errors.append({"report": f"{type(exc).__name__}: {exc}"[:400]})
            report_path = None
        run["report_path"] = str(report_path) if report_path else None
        record_id = self._store.append(
            "dream_run", run, producer=PRODUCER, subject=run_id,
            recorded_at=finished_at)

        return {"record_id": record_id, "report": report_text,
                "report_path": run["report_path"], **run}

    _OUTCOME_TEXT = {
        "added": "added to staged memory",
        "merged": "merged into existing note",
        "unchanged": "already covered; unchanged",
        "duplicate": "merged as duplicate wording",
        "conflict": "conflict (not staged)",
        "capped": "capped by note limit",
    }

    @classmethod
    def _proposal_status(cls, proposals: list[Proposal],
                         merge: dict[str, Any]) -> dict[str, str]:
        outcomes = merge.get("outcomes") or {}
        return {proposal.proposal_id: cls._OUTCOME_TEXT.get(
            outcomes.get(proposal.proposal_id), "not staged")
            for proposal in proposals}

    def _write_report(self, created_at: str, text: str) -> Path | None:
        if self._report_dir is None:
            configured = self._config.get("probability.dreaming.report_dir",
                                          "data/dreams")
            self._report_dir = Path(str(configured))
        directory = Path(self._report_dir)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = created_at.replace("-", "").replace(":", "")
        path = directory / f"dream-{stamp}.md"
        path.write_text(text, encoding="utf-8")
        return path

    # -- operator actions ----------------------------------------------------------

    def approve(self, version: int) -> dict[str, Any]:
        return memory.approve_memory(self._store, version=version, now=self._now())

    def disable(self, reason: str = "operator disabled") -> dict[str, Any]:
        return memory.disable_memory(self._store, reason=reason, now=self._now())

    def rollback(self, version: int) -> dict[str, Any]:
        return memory.rollback_memory(self._store, to_version=version, now=self._now())

    def status(self) -> dict[str, Any]:
        versions = [
            {"version": payload.get("version"), "status": payload.get("status"),
             "created_at": payload.get("created_at"),
             "activated_at": payload.get("activated_at"),
             "source_version": payload.get("source_version"),
             "run_id": payload.get("run_id"),
             "notes": len(payload.get("notes") or []),
             "reason": payload.get("reason")}
            for payload in memory.list_memory_versions(self._store)
        ]
        return {
            "memory": memory.memory_state(self._store),
            "versions": versions,
            "live": {
                "enabled": flag_value(self._config.get(
                    "probability.dreaming.live.enabled", False)),
                "max_notes": self._config.get(
                    "probability.dreaming.live.max_notes", 3),
            },
        }
