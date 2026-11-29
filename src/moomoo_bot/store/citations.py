"""Citation validator (§3): cited IDs must (a) exist, (b) not be superseded,
(c) reference the proposal's ticker or a ticker-correlated macro item,
(d) have been recorded before the decision started.

"Valid ID" is not "relevant evidence" — this validator only claims the former.
"""

from __future__ import annotations

from datetime import datetime

from ..clock import to_utc
from .store import EvidenceStore


def validate_citations(
    store: EvidenceStore,
    cited_ids: list[str],
    ticker: str,
    decision_started_at: datetime,
    correlated_macro_tickers: set[str] | None = None,
) -> list[str]:
    """Returns a list of violation reasons; empty list means citations valid."""
    violations: list[str] = []
    started = to_utc(decision_started_at)
    for rid in cited_ids:
        rec = store.get(rid)
        if rec is None:
            violations.append(f"{rid}: does not exist")
            continue
        if store.is_superseded(rid, as_of=started):
            violations.append(f"{rid}: superseded")
        reason = _rejected_by_gate(store, rec, as_of=started)
        if reason:
            violations.append(f"{rid}: {reason}")
        if rec.recorded_at >= started:
            violations.append(f"{rid}: recorded at/after decision start")
        if not _ticker_matches(rec.payload, ticker, correlated_macro_tickers):
            violations.append(f"{rid}: references neither {ticker} nor correlated macro")
    return violations


def _rejected_by_gate(store: EvidenceStore, rec, *,
                      as_of: datetime | None = None) -> str | None:
    """An item the Laya gate rejected cannot support a trade, even though the
    record exists. Defense in depth: retrieval already hides these. The verdict
    is read as of the decision instant so a replay sees what the decision saw."""
    if rec.type == "feed_item":
        verdict = store.latest("extraction", subject=rec.id, as_of=as_of)
        if verdict is not None and verdict.payload.get("admitted") is False:
            return "rejected by the evidence gate"
    elif rec.type == "extraction" and rec.payload.get("admitted") is False:
        return "rejected by the evidence gate"
    return None


def _ticker_matches(payload: dict, ticker: str, correlated: set[str] | None) -> bool:
    if payload.get("ticker") == ticker:
        return True
    tickers = payload.get("tickers")
    if isinstance(tickers, list) and ticker in tickers:
        return True
    if payload.get("category") == "macro" or payload.get("event_type") in (
            "macro", "macro_print", "macro print"):
        # Broad macro (no ticker list) affects the whole universe; a macro item
        # with an explicit ticker list must include the ticker or an explicitly
        # configured correlated ticker.
        if not tickers:
            return True
        if correlated and (set(tickers) & correlated):
            return True
    return False