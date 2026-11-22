"""Append-only dream memory versions, staged separately from trading records.

A memory version is one ``dream_memory`` record under the single subject
``memory``. Appends only: staging never rewrites the approved snapshot, an
approval appends a new active version, disabling appends a disabled state, and
a rollback appends a new active version whose notes are restored from an older
one. The live forecaster preloads the newest active version once at startup;
staged, disabled, or invalid versions never reach a prompt.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..clock import now_utc, parse_utc, to_utc_iso
from ..store.store import EvidenceStore
from .proposals import ProposalError, validate_note

SUBJECT = "memory"
PRODUCER = "dreaming"
STATUSES = ("staged", "active", "disabled")
LIVE_GUIDANCE = ("General reasoning reminders from an offline review of past "
                 "forecasts. They are not evidence for this decision and their "
                 "historical IDs must not be cited.")


class DreamMemoryError(RuntimeError):
    pass


@dataclass(frozen=True)
class MemorySnapshot:
    version: int
    activated_at: datetime
    notes: list[dict[str, Any]]
    record_id: str


def _payloads(store: EvidenceStore) -> list[dict[str, Any]]:
    """Every memory version, newest first (append-only, one subject)."""
    out = []
    for rec in store.query(type="dream_memory", subject=SUBJECT, limit=10000):
        payload = dict(rec.payload)
        payload["record_id"] = rec.id
        out.append(payload)
    return out


def _latest_version(store: EvidenceStore) -> int:
    return max((int(p.get("version") or 0) for p in _payloads(store)), default=0)


@contextlib.contextmanager
def _memory_lock(store: EvidenceStore):
    """Cross-process, non-blocking lock for dream-memory mutations.

    Mirrors the runtime instance lock (never imports runtime). An in-memory
    store is single-process by construction, so it uses a no-op lock; a file
    store locks ``<store.path>.dream.lock`` with the OS. Contention is an
    error, not a wait: the CLI is manual and two writers must serialize.
    """
    path = str(getattr(store, "path", ":memory:"))
    if path == ":memory:":
        yield None
        return
    lock_path = Path(path + ".dream.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise DreamMemoryError(
            "another dream memory operation is in progress") from exc
    try:
        yield lock_path
    finally:
        handle.close()


def _newest_payload(store: EvidenceStore) -> dict[str, Any] | None:
    return max(_payloads(store), key=lambda p: int(p.get("version") or 0),
               default=None)


def _guard_monotonic(store: EvidenceStore, now: datetime) -> None:
    """Reject a caller-supplied ``now`` older than the newest version.

    Versions are ordered by append, so a backdated stage/approval would let an
    older snapshot look newer. An unreadable stored timestamp is corruption and
    also refuses the mutation rather than guessing.
    """
    newest = _newest_payload(store)
    if newest is None:
        return
    raw = newest.get("created_at")
    try:
        created_at = parse_utc(str(raw))
    except (TypeError, ValueError) as exc:
        raise DreamMemoryError(
            f"memory version {newest.get('version')} has an unreadable "
            "created_at; refusing to mutate memory") from exc
    if now < created_at:
        raise DreamMemoryError(
            f"refusing backdated memory mutation: {to_utc_iso(now)} precedes "
            f"memory version {newest.get('version')} created at {raw}")


def _find_version(store: EvidenceStore, version: int) -> dict[str, Any] | None:
    return next((p for p in _payloads(store) if p.get("version") == version), None)


def active_memory(store: EvidenceStore) -> dict[str, Any] | None:
    """The active approved version, unless a later disable superseded it.

    Staged versions are skipped: staging new proposals must not disturb the
    notes live forecasts currently use.
    """
    for payload in _payloads(store):
        status = payload.get("status")
        if status == "active":
            return payload
        if status == "disabled":
            return None
    return None


def staged_version(store: EvidenceStore, version: int | None = None
                   ) -> dict[str, Any] | None:
    """The current pending stage: the newest staged record before the newest
    active/disabled state. Older stages are superseded and cannot be approved."""
    pending: dict[str, Any] | None = None
    for payload in _payloads(store):
        if payload.get("status") in ("active", "disabled"):
            break
        if payload.get("status") == "staged" and pending is None:
            pending = payload
    if pending is None:
        return None
    if version is not None and pending.get("version") != version:
        return None
    return pending


def list_memory_versions(store: EvidenceStore) -> list[dict[str, Any]]:
    return _payloads(store)


def memory_state(store: EvidenceStore) -> dict[str, Any]:
    """Small digest/status summary; never used by the forecast path."""
    state = "none"
    active_version = None
    active_notes = 0
    for payload in _payloads(store):
        status = payload.get("status")
        if status == "active":
            state = "active"
            active_version = payload.get("version")
            active_notes = len(payload.get("notes") or [])
            break
        if status == "disabled":
            state = "disabled"
            break
    pending = staged_version(store)
    staged = pending.get("version") if pending else None
    return {"state": state, "active_version": active_version,
            "active_notes": active_notes, "staged_version": staged}


def _validated_notes(payload: dict[str, Any]) -> list[dict[str, Any]]:
    notes = payload.get("notes")
    if not isinstance(notes, list):
        raise ProposalError("memory notes must be a list")
    return [validate_note(note) for note in notes]


def stage_memory(store: EvidenceStore, *, run_id: str,
                 notes: list[dict[str, Any]], base_version: int | None,
                 diff: dict[str, Any], conflicts: list[dict[str, Any]],
                 now: datetime | None = None) -> dict[str, Any]:
    """Append one staged version; the active snapshot is left untouched.

    The active-version comparison, the single-pending-stage check, the version
    assignment, and the append all happen under the cross-process lock, so two
    reviewers cannot fork the version chain or stage over a pending approval.
    """
    now = now or now_utc()
    checked = [validate_note(note) for note in notes]
    with _memory_lock(store):
        _guard_monotonic(store, now)
        current = active_memory(store)
        current_version = current.get("version") if current else None
        if base_version != current_version:
            raise DreamMemoryError(
                f"approved memory changed (v{base_version} -> v{current_version}); "
                "rerun")
        pending = staged_version(store)
        if pending is not None:
            raise DreamMemoryError(
                f"memory version {pending.get('version')} is already staged; "
                "approve or disable it before staging another")
        version = _latest_version(store) + 1
        payload = {
            "version": version, "status": "staged", "notes": checked,
            "created_at": to_utc_iso(now), "activated_at": None,
            "base_version": base_version, "source_version": None,
            "run_id": run_id, "diff": diff, "conflicts": conflicts,
            "reason": None, "schema_version": 1,
        }
        record_id = store.append("dream_memory", payload, producer=PRODUCER,
                                 subject=SUBJECT, recorded_at=now)
    return {"record_id": record_id, **payload}


def approve_memory(store: EvidenceStore, *, version: int,
                   now: datetime | None = None) -> dict[str, Any]:
    """Activate a staged version as a new immutable active version."""
    now = now or now_utc()
    with _memory_lock(store):
        _guard_monotonic(store, now)
        staged = staged_version(store, version)
        if staged is None:
            raise DreamMemoryError(f"no staged memory version {version}")
        notes = _validated_notes(staged)
        payload = {
            "version": _latest_version(store) + 1, "status": "active", "notes": notes,
            "created_at": to_utc_iso(now), "activated_at": to_utc_iso(now),
            "base_version": staged.get("base_version"), "source_version": version,
            "run_id": staged.get("run_id"), "diff": staged.get("diff"),
            "conflicts": staged.get("conflicts") or [], "reason": "approved",
            "schema_version": 1,
        }
        record_id = store.append("dream_memory", payload, producer=PRODUCER,
                                 subject=SUBJECT, recorded_at=now)
    return {"record_id": record_id, **payload}


def disable_memory(store: EvidenceStore, *, reason: str = "operator disabled",
                   now: datetime | None = None) -> dict[str, Any]:
    """Stop injecting approved notes without deleting any version."""
    now = now or now_utc()
    with _memory_lock(store):
        _guard_monotonic(store, now)
        payload = {
            "version": _latest_version(store) + 1, "status": "disabled", "notes": [],
            "created_at": to_utc_iso(now), "activated_at": None,
            "base_version": None, "source_version": None, "run_id": None,
            "diff": None, "conflicts": [], "reason": str(reason)[:200],
            "schema_version": 1,
        }
        record_id = store.append("dream_memory", payload, producer=PRODUCER,
                                 subject=SUBJECT, recorded_at=now)
    return {"record_id": record_id, **payload}


def rollback_memory(store: EvidenceStore, *, to_version: int,
                    now: datetime | None = None) -> dict[str, Any]:
    """Append an active version restoring the notes of an older version."""
    now = now or now_utc()
    with _memory_lock(store):
        _guard_monotonic(store, now)
        target = _find_version(store, to_version)
        if target is None:
            raise DreamMemoryError(f"unknown memory version {to_version}")
        if target.get("status") == "staged":
            raise DreamMemoryError(
                f"version {to_version} is staged; approve it instead of rolling "
                "back to it")
        status = "disabled" if target.get("status") == "disabled" else "active"
        notes = [] if status == "disabled" else _validated_notes(target)
        payload = {
            "version": _latest_version(store) + 1, "status": status, "notes": notes,
            "created_at": to_utc_iso(now),
            "activated_at": to_utc_iso(now) if status == "active" else None,
            "base_version": None, "source_version": to_version, "run_id": None,
            "diff": None, "conflicts": [],
            "reason": f"rollback to version {to_version}", "schema_version": 1,
        }
        record_id = store.append("dream_memory", payload, producer=PRODUCER,
                                 subject=SUBJECT, recorded_at=now)
    return {"record_id": record_id, **payload}


def load_live_snapshot(store: EvidenceStore) -> MemorySnapshot | None:
    """Validate the newest approved version once, for preloading at startup.

    Any missing/invalid field returns None so the forecaster falls back to the
    original prompt. This is the only dream-memory read on the runtime path and
    it happens at construction, never per forecast.
    """
    payload = active_memory(store)
    if payload is None:
        return None
    try:
        version = payload.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            return None
        activated_at = parse_utc(str(payload.get("activated_at")))
        notes = _validated_notes(payload)
    except (ProposalError, TypeError, ValueError):
        return None
    return MemorySnapshot(version=version, activated_at=activated_at,
                          notes=notes, record_id=str(payload.get("record_id") or ""))


def _int_setting(config: Any, key: str, default: int) -> int:
    """A malformed live setting must not crash the forecast path; it falls
    back to the shipped default instead."""
    value = config.get(key, default)
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def select_live_notes(snapshot: MemorySnapshot | None, *, now: datetime,
                      basket: str, config: Any) -> dict[str, Any] | None:
    """The preloaded, flag-gated note block for one forecast; None means the
    prompt must stay exactly as it was.

    The newest approved notes are preferred when the cap is smaller than the
    approved list, so a newly approved note is not starved by older ones. Only
    the note id and text reach the prompt; tags stay in the audit/report.
    """
    if snapshot is None or snapshot.activated_at > now:
        return None
    max_notes = max(0, _int_setting(
        config, "probability.dreaming.live.max_notes", 3))
    if max_notes <= 0:
        return None
    max_chars = max(40, _int_setting(
        config, "probability.dreaming.live.max_note_chars", 240))
    notes = []
    for note in reversed(snapshot.notes):
        baskets = note.get("baskets") or []
        if baskets and basket not in baskets:
            continue
        notes.append({
            "id": note["note_id"],
            "note": str(note["note"])[:max_chars],
        })
        if len(notes) >= max_notes:
            break
    if not notes:
        return None
    return {"version": snapshot.version, "guidance": LIVE_GUIDANCE, "notes": notes}
