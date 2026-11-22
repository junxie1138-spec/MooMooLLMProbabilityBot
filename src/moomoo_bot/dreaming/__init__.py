"""Offline "dreaming": turn completed forecasts into evidence-check reminders.

The package is deliberately separate from the live pipeline. Everything here
is invoked by the one-shot ``scripts/dream.py`` command or by tests; nothing in
the tick, watcher, bar-close, risk, or execution path imports it for work.
"""

from .memory import (
    MemorySnapshot,
    active_memory,
    approve_memory,
    disable_memory,
    list_memory_versions,
    load_live_snapshot,
    rollback_memory,
    select_live_notes,
    stage_memory,
)
from .packet import ReviewCase, Selection, build_review_packet
from .proposals import Proposal, merge_notes, validate_reviewer_output
from .service import DreamService

__all__ = [
    "DreamService", "MemorySnapshot", "Proposal", "ReviewCase", "Selection",
    "active_memory", "approve_memory", "build_review_packet", "disable_memory",
    "list_memory_versions", "load_live_snapshot", "merge_notes",
    "rollback_memory", "select_live_notes", "stage_memory",
    "validate_reviewer_output",
]
