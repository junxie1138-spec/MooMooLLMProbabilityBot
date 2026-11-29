from datetime import timedelta

import pytest

from moomoo_bot.clock import now_utc
from moomoo_bot.config import ConfigManager
from moomoo_bot.store import (
    EvidenceStore,
    SchemaError,
    StoreError,
    append_transition,
    create_decision,
    current_state,
    decision_history,
    validate_citations,
)


@pytest.fixture
def store():
    s = EvidenceStore(":memory:")
    yield s
    s.close()


def snap():
    return ConfigManager().current().as_dict()


def test_decision_lifecycle_and_materialized_state(store):
    e1 = store.append("feed_item", {"ticker": "NVDA"}, producer="p")
    did = create_decision(store, producer="orchestrator",
                          trigger={"lane": "fast", "priority": 0.8,
                                   "components": {"novelty": 1.0}},
                          config_snapshot=snap(), evidence_ids=[e1], ticker="NVDA")
    assert current_state(store, did) == "proposed"
    append_transition(store, did, "criticized", actor="critic", reason="gap found")
    append_transition(store, did, "revised", actor="research_decision", reason="added evidence")
    append_transition(store, did, "validated", actor="validator", reason="ok")
    append_transition(store, did, "risk_checked", actor="risk", reason="ok")
    append_transition(store, did, "approved", actor="risk", reason="ok")
    assert current_state(store, did) == "approved"
    hist = decision_history(store, did)
    assert len(hist) == 5
    assert all(h["payload"]["actor"] and h["payload"]["reason"] for h in hist)
    # config snapshot embedded on the decision record
    decision = store.get(did)
    assert decision.payload["config_snapshot"]["hash"]
    assert decision.payload["evidence_ids"] == [e1]


def test_illegal_transition_rejected(store):
    did = create_decision(store, producer="o", trigger={}, config_snapshot=snap(),
                          evidence_ids=[])
    with pytest.raises(SchemaError):
        append_transition(store, did, "approved", actor="o", reason="skip")


def test_one_critic_pass_one_revision(store):
    did = create_decision(store, producer="o", trigger={}, config_snapshot=snap(),
                          evidence_ids=[])
    append_transition(store, did, "criticized", actor="critic", reason="r")
    append_transition(store, did, "revised", actor="rd", reason="r")
    append_transition(store, did, "validated", actor="v", reason="r")  # legal after revision
    assert current_state(store, did) == "validated"
    # a second critic pass is illegal even where the state graph would allow it
    did2 = create_decision(store, producer="o", trigger={}, config_snapshot=snap(),
                           evidence_ids=[])
    append_transition(store, did2, "criticized", actor="critic", reason="r")
    with pytest.raises(SchemaError):
        append_transition(store, did2, "criticized", actor="critic", reason="again")


def test_terminal_state_locked(store):
    did = create_decision(store, producer="o", trigger={}, config_snapshot=snap(),
                          evidence_ids=[])
    append_transition(store, did, "abandoned", actor="o", reason="hold")
    assert current_state(store, did) == "abandoned"
    with pytest.raises(SchemaError):
        append_transition(store, did, "proposed", actor="o", reason="retry")


def test_config_snapshot_required(store):
    with pytest.raises(StoreError):
        create_decision(store, producer="o", trigger={}, config_snapshot={"values": {}},
                        evidence_ids=[])


def test_unknown_decision_rejected(store):
    with pytest.raises(StoreError):
        append_transition(store, "missing", "validated", actor="a", reason="r")


def test_create_decision_without_id_uses_id_as_subject(store):
    did = create_decision(store, producer="o", trigger={}, config_snapshot=snap(),
                          evidence_ids=[])
    assert store.get(did).subject == did
    assert store.latest("decision", did).id == did
    assert current_state(store, did) == "proposed"


def test_submitted_decision_can_be_abandoned(store):
    did = create_decision(store, producer="o", trigger={}, config_snapshot=snap(),
                          evidence_ids=[])
    for state in ("validated", "risk_checked", "approved", "submitted"):
        append_transition(store, did, state, actor="a", reason="r")
    append_transition(store, did, "abandoned", actor="supervisor", reason="flatten")
    assert current_state(store, did) == "abandoned"


# -- citation validator ---------------------------------------------------------


def _setup_citations(store):
    t0 = now_utc()
    start = t0 + timedelta(minutes=10)
    good = store.append("feed_item", {"ticker": "NVDA", "title": "ok"},
                        producer="p", recorded_at=t0)
    foreign = store.append("feed_item", {"ticker": "TSLA", "title": "tesla"},
                           producer="p", recorded_at=t0)
    macro_broad = store.append("feed_item", {"category": "macro", "title": "CPI"},
                               producer="p", recorded_at=t0)
    macro_related = store.append("feed_item", {"category": "macro", "tickers": ["AMD"],
                                               "title": "chip tariffs"},
                                 producer="p", recorded_at=t0)
    late = store.append("feed_item", {"ticker": "NVDA", "title": "late"},
                        producer="p", recorded_at=start + timedelta(minutes=1))
    stale = store.append("feed_item", {"ticker": "NVDA", "title": "stale"},
                         producer="p", recorded_at=t0)
    store.append("feed_item", {"ticker": "NVDA", "title": "corrected"},
                 producer="p", recorded_at=t0 + timedelta(minutes=1), supersedes=stale)
    return start, good, foreign, macro_broad, macro_related, late, stale


def test_citation_valid(store):
    start, good, _, macro_broad, _, _, _ = _setup_citations(store)
    assert validate_citations(store, [good, macro_broad], "NVDA", start) == []


def test_citation_rejections(store):
    start, good, foreign, _, macro_related, late, stale = _setup_citations(store)
    v = validate_citations(store, ["missing"], "NVDA", start)
    assert any("does not exist" in x for x in v)
    v = validate_citations(store, [stale], "NVDA", start)
    assert any("superseded" in x for x in v)
    v = validate_citations(store, [foreign], "NVDA", start)
    assert any("neither NVDA" in x for x in v)
    v = validate_citations(store, [late], "NVDA", start)
    assert any("at/after decision start" in x for x in v)
    # macro with explicit other-ticker list is foreign unless correlated
    v = validate_citations(store, [macro_related], "NVDA", start)
    assert any("neither NVDA" in x for x in v)
    assert validate_citations(store, [macro_related], "NVDA", start,
                              correlated_macro_tickers={"AMD"}) == []
    # valid + invalid mixed: only invalid reported
    v = validate_citations(store, [good, foreign], "NVDA", start)
    assert len(v) == 1


def test_citation_rejected_by_gate(store):
    t0 = now_utc()
    start = t0 + timedelta(minutes=10)
    rid = store.append("feed_item", {"ticker": "NVDA", "title": "NVDA in passing"},
                       producer="p", recorded_at=t0)
    store.append("extraction", {"source_item_id": rid, "admitted": False, "reason": "no"},
                 producer="laya", subject=rid, recorded_at=t0)
    v = validate_citations(store, [rid], "NVDA", start)
    assert any("rejected by the evidence gate" in x for x in v)


def test_citation_superseded_after_the_decision_start_is_not_flagged(store):
    t0 = now_utc()
    start = t0 + timedelta(minutes=10)
    rid = store.append("feed_item", {"ticker": "NVDA", "title": "as the model saw it"},
                       producer="p", recorded_at=t0)
    store.append("feed_item", {"ticker": "NVDA", "title": "later correction"},
                 producer="p", recorded_at=start + timedelta(minutes=1),
                 supersedes=rid)
    assert validate_citations(store, [rid], "NVDA", start) == []


def test_citation_recorded_at_equal_start_rejected(store):
    start = now_utc()
    rid = store.append("feed_item", {"ticker": "NVDA", "title": "simultaneous"},
                       producer="p", recorded_at=start)
    v = validate_citations(store, [rid], "NVDA", start)
    assert any("at/after decision start" in x for x in v)


def test_citation_event_type_macro(store):
    t0 = now_utc()
    start = t0 + timedelta(minutes=10)
    for event_type in ("macro", "macro_print", "macro print"):
        rid = store.append("feed_item", {"event_type": event_type, "title": "CPI"},
                           producer="p", recorded_at=t0)
        assert validate_citations(store, [rid], "NVDA", start) == []