from datetime import timedelta
import sqlite3

import pytest

from moomoo_bot.clock import now_utc
from moomoo_bot.store import EvidenceStore, SchemaError, StoreError, current_state


@pytest.fixture
def store():
    s = EvidenceStore(":memory:")
    yield s
    s.close()


def test_envelope_fields(store):
    t0 = now_utc()
    rid = store.append("feed_item", {"ticker": "NVDA", "title": "x"},
                       producer="news_connector", effective_at=t0 - timedelta(hours=1),
                       subject="NVDA", links=[{"rel": "source", "id": "src-1"}])
    rec = store.get(rid)
    assert rec.type == "feed_item"
    assert rec.producer == "news_connector"
    assert rec.schema_version == 1
    assert rec.recorded_at >= t0
    assert rec.effective_at < rec.recorded_at
    assert rec.links == [{"rel": "source", "id": "src-1"}]
    d = rec.as_dict()
    assert d["recorded_at"].endswith("Z") and d["effective_at"].endswith("Z")


def test_append_only_no_update_no_delete(store):
    rid = store.append("feed_item", {"ticker": "NVDA"}, producer="p")
    with pytest.raises(Exception, match="append-only|not authorized"):
        store._db.execute("UPDATE records SET payload = '{}' WHERE id = ?", (rid,))
    with pytest.raises(Exception, match="append-only|not authorized"):
        store._db.execute("DELETE FROM records WHERE id = ?", (rid,))


def test_insert_or_replace_rejected(store):
    rid = store.append("feed_item", {"v": 1}, producer="p", id="r1")
    with pytest.raises(sqlite3.DatabaseError):
        store._db.execute(
            "INSERT OR REPLACE INTO records (id, type, recorded_at, effective_at,"
            " producer, schema_version, supersedes, subject, payload, links)"
            " VALUES ('r1','feed_item','2026-01-01T00:00:00.000000Z',"
            "'2026-01-01T00:00:00.000000Z','p',1,NULL,NULL,'{\"v\":2}','[]')")
    assert store.get(rid).payload["v"] == 1


def test_drop_and_alter_store_objects_rejected(store):
    with pytest.raises(sqlite3.DatabaseError):
        store._db.execute("DROP TABLE records")
    with pytest.raises(sqlite3.DatabaseError):
        store._db.execute("DROP TRIGGER records_no_delete")
    with pytest.raises(sqlite3.DatabaseError):
        store._db.execute("DROP TRIGGER records_no_update")
    with pytest.raises(sqlite3.DatabaseError):
        store._db.execute("ALTER TABLE records RENAME TO stolen")
    with pytest.raises(sqlite3.DatabaseError):
        store._db.execute("DROP INDEX idx_records_type_subject")


def test_latest_requires_subject(store):
    store.append("feed_item", {"ticker": "NVDA"}, producer="p", subject="NVDA")
    store.append("feed_item", {"ticker": "TSLA"}, producer="p", subject="TSLA")
    with pytest.raises(StoreError):
        store.latest("feed_item", None)


def test_microsecond_ordering_within_one_second(store):
    t0 = now_utc().replace(microsecond=0)
    store.append("interpretation", {"v": "later"}, producer="p", subject="s",
                 id="late", recorded_at=t0 + timedelta(microseconds=1))
    store.append("interpretation", {"v": "earlier"}, producer="p", subject="s",
                 id="early", recorded_at=t0)
    assert t0.second == (t0 + timedelta(microseconds=1)).second
    assert store.latest("interpretation", "s").id == "late"


def test_unknown_type_rejected(store):
    with pytest.raises(SchemaError):
        store.append("not_a_type", {}, producer="p")


def test_duplicate_id_rejected(store):
    store.append("feed_item", {}, producer="p", id="dup")
    with pytest.raises(StoreError):
        store.append("feed_item", {}, producer="p", id="dup")


def test_supersede_and_latest_resolution(store):
    a = store.append("interpretation", {"ticker": "NVDA", "v": 1},
                     producer="interpreter", subject="item-1")
    b = store.append("interpretation", {"ticker": "NVDA", "v": 2},
                     producer="interpreter", subject="item-1", supersedes=a)
    assert store.is_superseded(a)
    assert not store.is_superseded(b)
    latest = store.latest("interpretation", "item-1")
    assert latest.id == b
    assert latest.payload["v"] == 2
    # default queries hide superseded records
    visible = store.query(type="interpretation", subject="item-1")
    assert [r.id for r in visible] == [b]
    # history keeps everything
    hist = store.history("interpretation", "item-1")
    assert [r.id for r in hist] == [a, b]


def test_supersede_requires_existing_same_type_same_subject(store):
    a = store.append("feed_item", {}, producer="p", subject="s1")
    with pytest.raises(StoreError):
        store.append("feed_item", {}, producer="p", supersedes="missing")
    with pytest.raises(StoreError):
        store.append("interpretation", {}, producer="p", supersedes=a)
    with pytest.raises(StoreError):
        store.append("feed_item", {}, producer="p", subject="s2", supersedes=a)


def test_double_supersede_rejected(store):
    a = store.append("feed_item", {}, producer="p", subject="s")
    store.append("feed_item", {}, producer="p", supersedes=a)
    with pytest.raises(StoreError):
        store.append("feed_item", {}, producer="p", supersedes=a)


def test_point_in_time_reconstruction(store):
    t0 = now_utc()
    a = store.append("interpretation", {"v": 1}, producer="p", subject="s",
                     recorded_at=t0)
    t1 = t0 + timedelta(minutes=5)
    b = store.append("interpretation", {"v": 2}, producer="p", subject="s",
                     supersedes=a, recorded_at=t1)
    t2 = t1 + timedelta(minutes=5)
    store.append("interpretation", {"v": 3}, producer="p", subject="s",
                 supersedes=b, recorded_at=t2)

    # as of t0+1min: only v1 known, not superseded yet
    view = store.latest("interpretation", "s", as_of=t0 + timedelta(minutes=1))
    assert view.id == a and view.payload["v"] == 1
    assert not store.is_superseded(a, as_of=t0 + timedelta(minutes=1))
    # as of t1+1min: v2 is current
    view = store.latest("interpretation", "s", as_of=t1 + timedelta(minutes=1))
    assert view.id == b and view.payload["v"] == 2
    # now: v3
    assert store.latest("interpretation", "s").payload["v"] == 3
    # records recorded later are invisible at earlier as_of
    assert store.query(type="interpretation", as_of=t0 + timedelta(minutes=1)) == [
        store.get(a)
    ]


def test_effective_at_window_filter(store):
    t0 = now_utc()
    old = store.append("feed_item", {"title": "old"}, producer="p",
                       effective_at=t0 - timedelta(days=2))
    new = store.append("feed_item", {"title": "new"}, producer="p",
                       effective_at=t0)
    rows = store.query(type="feed_item", since=t0 - timedelta(hours=1))
    assert [r.id for r in rows] == [new]
    rows = store.query(type="feed_item", until=t0 - timedelta(hours=1))
    assert [r.id for r in rows] == [old]


def test_persistence_roundtrip(tmp_path):
    path = tmp_path / "ev.sqlite3"
    s1 = EvidenceStore(path)
    rid = s1.append("feed_item", {"ticker": "NVDA"}, producer="p", subject="NVDA")
    s1.close()
    s2 = EvidenceStore(path)
    assert s2.get(rid).payload["ticker"] == "NVDA"
    s2.close()


# -- raw transition appends go through the same state machine -------------------


def _decision(store, did="d1"):
    store.append("decision", {"initial_state": "proposed"}, producer="o",
                 subject=did, id=did)
    return did


def _trans_payload(did, from_state, to_state):
    return {"decision_id": did, "from_state": from_state, "to_state": to_state,
            "actor": "a", "reason": "r"}


def test_raw_illegal_transition_rejected(store):
    did = _decision(store)
    with pytest.raises(SchemaError):
        store.append("decision_transition", _trans_payload(did, "proposed", "approved"),
                     producer="a", subject=did)
    assert current_state(store, did) == "proposed"


def test_raw_transition_missing_fields_rejected(store):
    did = _decision(store)
    for field in ("decision_id", "from_state", "to_state", "actor", "reason"):
        payload = _trans_payload(did, "proposed", "criticized")
        payload[field] = ""
        with pytest.raises(SchemaError):
            store.append("decision_transition", payload, producer="a", subject=did)


def test_raw_legal_transition_materializes(store):
    did = _decision(store)
    store.append("decision_transition", _trans_payload(did, "proposed", "criticized"),
                 producer="a")  # subject defaults to decision_id
    assert current_state(store, did) == "criticized"
    store.append("decision_transition", _trans_payload(did, "criticized", "revised"),
                 producer="a", subject=did)
    assert current_state(store, did) == "revised"


def test_raw_second_revision_rejected(store):
    did = _decision(store)
    store.append("decision_transition", _trans_payload(did, "proposed", "criticized"),
                 producer="a", subject=did)
    store.append("decision_transition", _trans_payload(did, "criticized", "revised"),
                 producer="a", subject=did)
    with pytest.raises(SchemaError):
        store.append("decision_transition", _trans_payload(did, "revised", "revised"),
                     producer="a", subject=did)


def test_transition_supersede_rejected(store):
    did = _decision(store)
    t1 = store.append("decision_transition", _trans_payload(did, "proposed", "criticized"),
                      producer="a", subject=did)
    t2 = store.append("decision_transition", _trans_payload(did, "criticized", "revised"),
                      producer="a", subject=did)
    with pytest.raises(StoreError):
        store.append("decision_transition", _trans_payload(did, "proposed", "criticized"),
                     producer="a", subject=did, supersedes=t2)
    with pytest.raises(StoreError):
        store.append("decision_transition", _trans_payload(did, "proposed", "criticized"),
                     producer="a", subject=did, supersedes=t1)
    assert current_state(store, did) == "revised"


def test_raw_order_transition_validation(store):
    store.append("order", {"initial_state": "created"}, producer="exec",
                 subject="o1", id="o1")
    payload = {"from_state": "created", "to_state": "filled",
               "actor": "exec", "reason": "skip"}
    with pytest.raises(SchemaError):
        store.append("order_transition", payload, producer="exec", subject="o1")
    with pytest.raises(StoreError):
        store.append("order_transition", payload, producer="exec")  # no subject
    ok = {"from_state": "created", "to_state": "submitted", "actor": "exec", "reason": "r"}
    store.append("order_transition", ok, producer="exec", subject="o1")
    cancel = {"from_state": "submitted", "to_state": "cancelled", "actor": "exec", "reason": "r"}
    store.append("order_transition", cancel, producer="exec", subject="o1")
    hist = store.query(type="order_transition", subject="o1")
    assert hist[0].payload["to_state"] == "cancelled"


def test_raw_decision_transition_lying_from_state_rejected(store):
    did = _decision(store)  # current state: proposed
    # to_state would be legal from the lied-from state (criticized -> revised)
    with pytest.raises(SchemaError, match="from_state"):
        store.append("decision_transition", _trans_payload(did, "criticized", "revised"),
                     producer="a", subject=did)
    with pytest.raises(SchemaError, match="from_state"):
        store.append("decision_transition", _trans_payload(did, "filled", "criticized"),
                     producer="a", subject=did)
    assert current_state(store, did) == "proposed"
    # honest from_state still accepted
    store.append("decision_transition", _trans_payload(did, "proposed", "criticized"),
                 producer="a", subject=did)
    assert current_state(store, did) == "criticized"


def test_raw_order_transition_lying_from_state_rejected(store):
    store.append("order", {"initial_state": "created"}, producer="exec",
                 subject="o1", id="o1")
    # submitted -> cancelled is legal, but the order is still 'created'
    lie = {"from_state": "submitted", "to_state": "cancelled", "actor": "exec", "reason": "r"}
    with pytest.raises(SchemaError, match="from_state"):
        store.append("order_transition", lie, producer="exec", subject="o1")
    lie2 = {"from_state": "filled", "to_state": "cancelled", "actor": "exec", "reason": "r"}
    with pytest.raises(SchemaError, match="from_state"):
        store.append("order_transition", lie2, producer="exec", subject="o1")
    assert store.query(type="order_transition", subject="o1") == []
    honest = {"from_state": "created", "to_state": "submitted", "actor": "exec", "reason": "r"}
    store.append("order_transition", honest, producer="exec", subject="o1")
    assert store.query(type="order_transition", subject="o1")[0].payload["to_state"] == "submitted"


# -- raw trade_transition appends mirror the order/decision enforcement --------


def _trade(store, tid="t1", state="opening"):
    store.append("trade", {"trade_id": tid, "state": state}, producer="exec",
                 subject=tid, id=tid)
    return tid


def _trade_trans(tid, from_state, to_state):
    return {"trade_id": tid, "from_state": from_state, "to_state": to_state,
            "actor": "exec", "reason": "r"}


def test_raw_illegal_trade_transition_rejected(store):
    _trade(store)
    with pytest.raises(SchemaError):
        store.append("trade_transition", _trade_trans("t1", "opening", "closed"),
                     producer="exec", subject="t1")
    assert store.query(type="trade_transition", subject="t1") == []


def test_raw_trade_transition_unknown_states_rejected(store):
    _trade(store)
    with pytest.raises(SchemaError):
        store.append("trade_transition", _trade_trans("t1", "bogus", "open"),
                     producer="exec", subject="t1")
    with pytest.raises(SchemaError):
        store.append("trade_transition", _trade_trans("t1", "opening", "bogus"),
                     producer="exec", subject="t1")
    assert store.query(type="trade_transition", subject="t1") == []


def test_trade_transition_requires_an_existing_trade(store):
    with pytest.raises(StoreError):
        store.append("trade_transition", _trade_trans("t1", "opening", "open"),
                     producer="exec")
    store.append("decision", {"initial_state": "proposed"}, producer="o",
                 subject="d9", id="d9")
    with pytest.raises(StoreError):
        store.append("trade_transition", _trade_trans("d9", "opening", "open"),
                     producer="exec", subject="d9")
    with pytest.raises(SchemaError):
        store.append("trade_transition", {"from_state": "opening", "to_state": "open",
                                          "actor": "a", "reason": "r"}, producer="exec")


def test_trade_transition_subject_must_be_the_trade_id(store):
    _trade(store)
    with pytest.raises(StoreError):
        store.append("trade_transition", _trade_trans("t1", "opening", "open"),
                     producer="exec", subject="other")


def test_trade_transition_supersede_rejected(store):
    _trade(store)
    first = store.append("trade_transition", _trade_trans("t1", "opening", "open"),
                         producer="exec", subject="t1")
    with pytest.raises(StoreError):
        store.append("trade_transition", _trade_trans("t1", "opening", "cancelled"),
                     producer="exec", subject="t1", supersedes=first)
    assert not store.is_superseded(first)


def test_raw_trade_transition_valid_chain_materializes(store):
    _trade(store)  # trade snapshot state: opening
    store.append("trade_transition", _trade_trans("t1", "opening", "open"),
                 producer="exec")  # subject defaults to trade_id
    store.append("trade_transition", _trade_trans("t1", "open", "closing"),
                 producer="exec", subject="t1")
    store.append("trade_transition", _trade_trans("t1", "closing", "closed"),
                 producer="exec", subject="t1")
    hist = store.history("trade_transition", "t1")
    assert [r.payload["to_state"] for r in hist] == ["open", "closing", "closed"]
    with pytest.raises(SchemaError):
        store.append("trade_transition", _trade_trans("t1", "closed", "opening"),
                     producer="exec", subject="t1")
    # a trade snapshot without a state starts from the implicit 'opening'
    store.append("trade", {"trade_id": "t2"}, producer="exec", subject="t2", id="t2")
    store.append("trade_transition", _trade_trans("t2", "opening", "open"), producer="exec")


def test_raw_trade_transition_missing_fields_rejected(store):
    _trade(store)
    for field in ("from_state", "to_state", "actor", "reason"):
        payload = _trade_trans("t1", "opening", "open")
        payload[field] = ""
        with pytest.raises(SchemaError):
            store.append("trade_transition", payload, producer="exec", subject="t1")


def test_raw_trade_transition_lying_from_state_rejected(store):
    _trade(store)  # current state: opening (from the trade snapshot)
    with pytest.raises(SchemaError, match="from_state"):
        store.append("trade_transition", _trade_trans("t1", "open", "closing"),
                     producer="exec", subject="t1")
    assert store.query(type="trade_transition", subject="t1") == []


def test_first_trade_transition_reads_the_snapshot_state(store):
    _trade(store, state="open")  # the snapshot already says open: skip is a lie
    with pytest.raises(SchemaError, match="from_state"):
        store.append("trade_transition", _trade_trans("t1", "opening", "open"),
                     producer="exec", subject="t1")
    store.append("trade_transition", _trade_trans("t1", "open", "closing"),
                 producer="exec", subject="t1")
    assert store.latest("trade_transition", "t1").payload["to_state"] == "closing"


def test_trade_fallback_state_uses_the_latest_superseding_snapshot(store):
    store.append("trade", {"trade_id": "t1", "state": "opening"}, producer="exec",
                 subject="t1", id="t1")
    store.append("trade", {"trade_id": "t1", "state": "open"}, producer="exec",
                 subject="t1", supersedes="t1")
    with pytest.raises(SchemaError, match="from_state"):
        store.append("trade_transition", _trade_trans("t1", "opening", "open"),
                     producer="exec", subject="t1")
    store.append("trade_transition", _trade_trans("t1", "open", "closing"),
                 producer="exec", subject="t1")


def test_trade_payload_requires_a_non_empty_trade_id(store):
    with pytest.raises(SchemaError):
        store.append("trade", {"state": "opening"}, producer="exec")


def test_trade_record_id_must_equal_trade_id(store):
    with pytest.raises(StoreError):
        store.append("trade", {"trade_id": "t1", "state": "opening"},
                     producer="exec", id="1f6a2c66-uuid")
    assert store.get("1f6a2c66-uuid") is None


def test_trade_record_id_defaults_to_trade_id_and_transitions_resolve(store):
    rid = store.append("trade", {"trade_id": "t7", "state": "opening"},
                       producer="exec")
    assert rid == "t7"
    assert store.get("t7").subject == "t7"
    store.append("trade_transition", _trade_trans("t7", "opening", "open"),
                 producer="exec")
    assert store.latest("trade_transition", "t7").payload["to_state"] == "open"