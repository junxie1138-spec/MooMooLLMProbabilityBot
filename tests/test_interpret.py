"""S8 tests: chunk/reduce, fan-out bounds, independent retry/repair budgets."""

import pytest

from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.interpret import (
    AgentError,
    BudgetLedger,
    InterpretationWorker,
    QcaClient,
    _coerce_interpretation,
    chunk_text,
    estimate_tokens,
    reduce_chunks,
)
from moomoo_bot.laya import Laya
from moomoo_bot.store.store import EvidenceStore


def make_config(**over):
    values = {
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL"]},
        "laya": {"entities": {"NVDA": ["NVDA", "Nvidia"], "AMD": ["AMD"],
                               "GOOGL": ["GOOGL", "Google"]},
                 "category_keywords": {"earnings": ["earnings", "revenue", "beat"]},
                 "high_reliability_sources": ["sec_filing", "macro_official"],
                 "laya_escalation_hours": 8},
        "interpretation": {"interpret_max_tokens": 4000, "enrich_backlog_threshold": 20,
                           "enrich_fanout": 4, "macro_fanout_min_tickers": 3,
                           "child_evidence_budget": 10, "child_timeout_seconds": 120,
                           "batch_token_budget": 100000},
        "budgets": {"daily_token_budget": 2000000, "monthly_token_budget": 30000000,
                    "agent_retries": 2, "schema_repairs": 1, "agent_timeout_seconds": 180},
        "priority": {"source_reliability": {"news": 0.6, "sec_filing": 1.0}},
    }
    for dotted, val in over.items():
        node = values
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = val
    return ConfigSnapshot(values)


def valid_fields(**over):
    return {"relevant": 1.0, "sentiment": "bullish", "category": "earnings",
            "thesis_impact": "supports", "importance": 0.8,
            "supporting_evidence": ["NVDA beat revenue estimates."],
            "uncertainty": 0.2, "abstain": False,
            "reasoning_summary": "Strong quarter.", **over}


class ScriptedTransport:
    def __init__(self, results=None, fail_times=0, usage=100):
        self.calls = []
        self.results = list(results or [])
        self.fail_times = fail_times
        self.usage = usage

    def dispatch(self, role, task, context, timeout):
        self.calls.append({"role": role, "task": task, "timeout": timeout,
                           "context": context})
        if self.fail_times > 0:
            self.fail_times -= 1
            raise AgentError("simulated timeout")
        if self.results:
            r = self.results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r, self.usage
        return valid_fields(), self.usage


def add_item(store, laya, *, text="NVDA earnings beat revenue estimates.",
             title="NVDA quarterly results", tickers=("NVDA",), event_type="news",
             source="news", url=""):
    rid = store.append("feed_item", {"source": source, "tickers": list(tickers),
                                     "title": title, "text": text, "normalized": text,
                                     "event_type": event_type, "is_official": False,
                                     "url": url},
                       producer="test", subject=f"key-{store.query(type='feed_item', limit=10000).__len__()}")
    rec = store.get(rid)
    laya.process(store, rec)
    return rec


@pytest.fixture
def env():
    store = EvidenceStore()
    config = make_config()
    laya = Laya(config)
    transport = ScriptedTransport()
    ledger = BudgetLedger(config)
    client = QcaClient(transport, ledger, retries=config.get("budgets.agent_retries"))
    worker = InterpretationWorker(config, client, store, http_get=lambda url: b"")
    yield store, config, laya, transport, worker, ledger
    store.close()


def test_short_item_whole_with_links_and_hints(env):
    store, config, laya, transport, worker, ledger = env
    rec = add_item(store, laya)
    rid = worker.interpret_item(rec)
    interp = store.get(rid)
    assert interp.payload["importance"] == 0.8
    assert interp.payload["token_usage"] == 100
    assert {"rel": "source", "id": rec.id} in interp.links
    assert any(l["rel"] == "extraction" for l in interp.links)
    ctx = transport.calls[0]["context"]
    assert ctx["hints_authoritative"] is False
    assert ctx["laya_hints"]["matched_sentences"]
    assert ledger.day_spent == 100


def test_keepalive_runs_before_every_attempt():
    transport = ScriptedTransport(fail_times=1)
    ledger = BudgetLedger(make_config())
    refreshes = []
    client = QcaClient(transport, ledger, retries=2,
                       keepalive=lambda: refreshes.append(1))
    client.dispatch("analyst", "analyze", {}, timeout=5)
    assert len(refreshes) == 2  # first attempt plus the retry
    assert len(transport.calls) == 2


def test_macro_backdrop_is_attached_only_when_available(env):
    store, config, laya, transport, worker, _ = env
    rec = add_item(store, laya)
    worker.interpret_item(rec)
    assert "macro_context" not in transport.calls[-1]["context"]
    worker._macro_context = lambda: {"summary": "SPX +1% (not evidence)"}
    worker.interpret_item(rec)
    assert transport.calls[-1]["context"]["macro_context"]["summary"] == \
        "SPX +1% (not evidence)"
    worker._macro_context = lambda: None
    worker.interpret_item(rec)
    assert "macro_context" not in transport.calls[-1]["context"]


def test_unadmitted_item_never_interpreted(env):
    store, config, laya, transport, worker, _ = env
    # entity match but no keyword and low-reliability source -> gate failure
    rec = add_item(store, laya, text="NVDA mentioned in passing.", title="NVDA spot")
    assert worker.interpret_item(rec) is None
    assert transport.calls == []


def test_long_filing_chunk_reduce_with_offsets(env):
    store, config, laya, transport, worker, _ = env
    para = ("NVDA earnings revenue beat expectations this quarter. "
            "The datacenter segment grew strongly. ")
    doc = "\n\n".join(para for _ in range(200))  # ~19k chars > 4k tokens
    assert estimate_tokens(doc) > 4000
    fetched = {}

    def http_get(url):
        fetched["url"] = url
        return doc.encode()

    worker._http = http_get
    rec = add_item(store, laya, text="10-K filed by NVDA.", title="10-K filing — NVDA",
                   event_type="filing", source="sec_filing", url="https://sec.example/doc")
    rid = worker.interpret_item(rec)
    interp = store.get(rid).payload
    assert fetched["url"] == "https://sec.example/doc"
    # the WORKER's actual offsets must be verbatim spans of the raw cited source
    offsets = interp["chunk_offsets"]
    assert len(offsets) > 1
    assert offsets[0]["start"] == 0 and offsets[-1]["end"] == len(doc)  # nothing truncated
    assert len(offsets) == len(transport.calls)
    for off, call in zip(offsets, transport.calls):
        assert doc[off["start"]:off["end"]] == call["context"]["article"]
    assert interp["source_item_id"] != rec.id  # full-text record supersedes metadata
    assert store.is_superseded(rec.id)
    # deterministic reduce: replay gives identical merged output
    chunks = [{"chunk": o["chunk"], "start": o["start"], "end": o["end"]} for o in offsets]
    results = [valid_fields() for _ in chunks]
    assert reduce_chunks(results, chunks) == reduce_chunks(results, chunks)


def test_reduce_rules_deterministic():
    chunks = [{"chunk": i, "start": i * 10, "end": i * 10 + 10} for i in range(3)]
    results = [
        valid_fields(sentiment="bullish", importance=0.4, thesis_impact="supports"),
        valid_fields(sentiment="bearish", importance=0.9, thesis_impact="contradicts"),
        valid_fields(sentiment="bullish", importance=0.9, thesis_impact="no_effect",
                     abstain=True),
    ]
    merged = reduce_chunks(results, chunks)
    assert merged["sentiment"] == "neutral"  # 1 bullish vs 1 bearish among active
    assert merged["category"] == "earnings"
    assert merged["thesis_impact"] == "contradicts"
    assert merged["importance"] == 0.9
    assert merged["abstain"] is False
    assert [o["chunk"] for o in merged["chunk_offsets"]] == [0, 1]
    all_abstain = reduce_chunks([valid_fields(abstain=True)] * 3, chunks)
    assert all_abstain["abstain"] is True


def test_reduce_takes_maximum_chunk_relevance():
    chunks = [{"chunk": i, "start": i * 10, "end": i * 10 + 10} for i in range(3)]
    results = [valid_fields(relevant=0.2), valid_fields(relevant=0.9),
               valid_fields(relevant=0.5)]
    merged = reduce_chunks(results, chunks)
    assert merged["relevant"] == 0.9
    assert reduce_chunks(results, chunks) == merged  # deterministic


def test_reduce_relevance_generalises_legacy_boolean_or():
    chunks = [{"chunk": i, "start": i * 10, "end": i * 10 + 10} for i in range(2)]
    mixed = reduce_chunks([valid_fields(relevant=False), valid_fields(relevant=True)], chunks)
    assert mixed["relevant"] == 1.0
    none = reduce_chunks([valid_fields(relevant=False)] * 2, chunks)
    assert none["relevant"] == 0.0


def test_reduce_all_abstain_has_zero_relevance_and_no_event_time():
    chunks = [{"chunk": 0, "start": 0, "end": 10}]
    merged = reduce_chunks([valid_fields(abstain=True)], chunks)
    assert merged["abstain"] is True
    assert merged["relevant"] == 0.0
    assert merged["event_time"] is None


def test_reduce_event_time_takes_earliest_valid():
    chunks = [{"chunk": i, "start": i * 10, "end": i * 10 + 10} for i in range(3)]
    results = [valid_fields(event_time="2026-11-16T15:00:00Z"),
               valid_fields(event_time="2026-11-16T14:00:00Z"),
               valid_fields(event_time=None)]
    assert reduce_chunks(results, chunks)["event_time"] == "2026-11-16T14:00:00Z"


def test_reduce_skips_unparseable_event_time():
    chunks = [{"chunk": i, "start": i * 10, "end": i * 10 + 10} for i in range(2)]
    results = [valid_fields(event_time="garbage"),
               valid_fields(event_time="2026-11-16T14:00:00Z")]
    assert reduce_chunks(results, chunks)["event_time"] == "2026-11-16T14:00:00Z"


def test_coerce_interpretation_threads_event_time_and_continuous_relevance():
    fields, err = _coerce_interpretation(
        valid_fields(relevant=0.4, event_time="2026-11-16T14:00:00Z"), "NVDA")
    assert err is None
    assert fields["relevant"] == 0.4
    assert fields["event_time"] == "2026-11-16T14:00:00Z"
    fields, err = _coerce_interpretation(valid_fields(), "NVDA")
    assert err is None and fields["event_time"] is None


@pytest.mark.parametrize("over", [{"relevant": 1.4}, {"relevant": float("nan")},
                                  {"relevant": "high"},
                                  {"event_time": "2026-11-16T14:00:00"},
                                  {"event_time": "yesterday"}])
def test_coerce_interpretation_rejects_invalid_values(over):
    fields, err = _coerce_interpretation(valid_fields(**over), "NVDA")
    assert err is not None and fields == {}


def test_worker_stores_event_time_and_float_relevance(env):
    store, config, laya, transport, worker, _ = env
    transport.results = [valid_fields(relevant=0.4, event_time="2026-11-16T14:00:00Z")]
    rec = add_item(store, laya)
    interp = store.get(worker.interpret_item(rec))
    assert interp.payload["relevant"] == 0.4
    assert interp.payload["event_time"] == "2026-11-16T14:00:00Z"
    # the bitemporal envelope is untouched: receipt time is still the store's own
    assert interp.recorded_at is not None
    assert interp.effective_at is not None


def test_fanout_bounds_enforced_by_application(env):
    store, config, laya, transport, worker, _ = env
    recs = [add_item(store, laya, title=f"NVDA earnings story {i}",
                     text=f"NVDA earnings beat revenue estimates, detail {i}.")
            for i in range(30)]
    rids = worker.interpret_batch(recs)
    assert len(rids) == 30
    batch_ids = {store.get(r).payload.get("parent_batch_id") for r in rids}
    assert len(batch_ids) == 1 and None not in batch_ids
    # children get the child hard timeout, not the adult one; depth 1: one
    # interpret call per item, no child ever spawns its own batch
    assert all(c["timeout"] == 120 for c in transport.calls)
    assert len(transport.calls) == 30
    # a prompt asking for more fan-out cannot change the partition
    assert len({c["context"]["article"] for c in transport.calls}) == 30


def test_macro_wide_item_triggers_fanout_and_cap(env):
    store, config, laya, transport, worker, _ = env
    recs = [add_item(store, laya, tickers=("NVDA", "AMD", "GOOGL"),
                     event_type="macro", source="macro_official",
                     title="CPI inflation print",
                     text="CPI inflation rose; NVDA AMD GOOGL affected.")]
    rids = worker.interpret_batch(recs)
    assert store.get(rids[0]).payload.get("parent_batch_id")
    # governor cap fanout->1 disables fan-out
    transport.calls.clear()
    rids2 = worker.interpret_batch(recs, fanout_cap=1)
    assert store.get(rids2[0]).payload.get("parent_batch_id") is None


def test_retry_budget_two_then_abstain(env):
    store, config, laya, transport, worker, _ = env
    rec = add_item(store, laya)
    transport.fail_times = 2
    rid = worker.interpret_item(rec)
    assert store.get(rid).payload["abstain"] is False
    assert len(transport.calls) == 3
    transport.calls.clear()
    transport.fail_times = 3
    rid = worker.interpret_item(rec)
    p = store.get(rid).payload
    assert p["abstain"] is True and "agent failed" in p["reasoning_summary"]
    assert len(transport.calls) == 3  # 1 + 2 retries, never more


def test_repair_budget_independent_of_retries(env):
    store, config, laya, transport, worker, _ = env
    rec = add_item(store, laya)
    # one transport failure (retry), then invalid output, then one valid repair
    transport.fail_times = 1
    transport.results = [{"bad": "output"}, valid_fields()]
    rid = worker.interpret_item(rec)
    assert store.get(rid).payload["abstain"] is False
    tasks = [c["task"] for c in transport.calls]
    assert tasks == ["interpret", "interpret", "repair"]
    # invalid twice -> abstain after exactly one repair
    transport.calls.clear()
    transport.results = [{"bad": 1}, {"still_bad": 2}]
    rid = worker.interpret_item(rec)
    p = store.get(rid).payload
    assert p["abstain"] is True and "repair" in p["reasoning_summary"]
    assert [c["task"] for c in transport.calls] == ["interpret", "repair"]


def test_budget_exhaustion_abstains(env):
    store, config, laya, transport, worker, ledger = env
    rec = add_item(store, laya)
    ledger.debit(2000000)
    rid = worker.interpret_item(rec)
    p = store.get(rid).payload
    assert p["abstain"] is True and "budget" in p["reasoning_summary"]
    assert transport.calls == []


def test_child_token_budget_defers_remaining(env):
    store, config, laya, transport, worker, ledger = env
    # enforced pre-check: an item starts only if spent + estimate fits the
    # child's share; with usage 30 and est 9, the second item (30+9 > 37) defers
    worker._config = make_config(**{"interpretation.batch_token_budget": 150})
    transport.usage = 30
    recs = [add_item(store, laya, title=f"NVDA earnings {i}") for i in range(8)]
    rids = worker.interpret_batch(recs, backlog=25)
    assert len(rids) == 4
    assert all(not store.get(r).payload["abstain"] for r in rids)
    assert len(transport.calls) == 4
    assert ledger.day_spent == 120 <= 150  # batch spend stays within budget


def test_child_budget_precheck_defers_every_item_when_tiny(env):
    store, config, laya, transport, worker, ledger = env
    # share of 1 token < any item estimate: zero items run, all deferred
    worker._config = make_config(**{"interpretation.batch_token_budget": 4})
    recs = [add_item(store, laya, title=f"NVDA earnings {i}") for i in range(8)]
    rids = worker.interpret_batch(recs, backlog=25)
    assert rids == []
    assert transport.calls == []
    assert ledger.day_spent == 0


def test_reinterpret_filing_original_and_latest(env):
    store, config, laya, transport, worker, ledger = env
    doc = "NVDA earnings revenue beat. " * 50
    worker._http = lambda url: doc.encode()
    rec = add_item(store, laya, text="10-K filed by NVDA.", title="10-K filing — NVDA",
                   event_type="filing", source="sec_filing", url="https://sec.example/doc")
    r1 = worker.interpret_item(rec)
    assert r1 is not None and store.is_superseded(rec.id)
    # re-triggering the superseded original must not raise (batch loops survive)
    r2 = worker.interpret_item(rec)
    assert r2 is not None
    # re-triggering via the latest full-text record must interpret, not no-op
    latest = store.latest("feed_item", subject=rec.subject)
    assert latest.id != rec.id
    r3 = worker.interpret_item(latest)
    assert r3 is not None
    assert len(worker.interpret_batch([rec, rec], backlog=25)) == 2
    # with the laya kwarg, the appended full-text record gets its own
    # extraction so LayaIndex keeps keywords for the superseding record
    laya_worker = InterpretationWorker(config, QcaClient(transport, ledger), store,
                                       http_get=lambda url: doc.encode(), laya=laya)
    r4 = laya_worker.interpret_item(rec)
    full_id = store.get(r4).payload["source_item_id"]
    ext = store.latest("extraction", subject=full_id)
    assert ext is not None and ext.payload["keywords"]


def test_sentence_offsets_exact_with_multichar_separators():
    from moomoo_bot.interpret import _atomic_units
    sents = [f"Sentence number {i} about NVDA earnings revenue and datacenter growth."
             for i in range(400)]
    for sep in ("  ", " \n"):
        para = sep.join(sents)  # one oversized paragraph, multi-char separators
        units = _atomic_units(para, 4000)
        assert units[0] == (0, len(sents[0]), sents[0])
        for start, end, piece in units:
            assert para[start:end] == piece
        chunks = chunk_text(para, 4000)
        assert chunks[0]["start"] == 0
        for c in chunks:
            assert para[c["start"]:c["end"]] == c["text"]


def test_abstain_record_reports_spent_tokens(env):
    store, config, laya, transport, worker, ledger = env
    worker._config = make_config(**{"interpretation.interpret_max_tokens": 50})
    worker._max_tokens = 50
    # first chunk succeeds (100 tokens), next chunk fails all attempts -> abstain
    transport.results = [valid_fields(), AgentError("down"), AgentError("down"),
                         AgentError("down")]
    rec = add_item(store, laya, text="NVDA earnings revenue beat. " * 200)
    rid = worker.interpret_item(rec)
    p = store.get(rid).payload
    assert p["abstain"] is True
    assert p["token_usage"] == 100 == ledger.total_spent

def test_reinterpret_inherits_admission_when_laya_rejects_full_text(env):
    store, config, laya, transport, worker, _ = env
    worker._laya = laya
    # metadata admitted via entity+keyword in text; title carries no alias, so
    # laya rejects the entity-free fetched document (no high-reliability rescue)
    rec = add_item(store, laya, text="NVDA earnings revenue beat.", title="8-K",
                   event_type="filing", source="sec_filing", url="https://sec.example/doc")
    worker._http = lambda url: b"completely unrelated text with no entities at all"
    assert worker.interpret_item(rec) is not None
    latest = store.latest("feed_item", subject=rec.subject)
    ext = store.latest("extraction", subject=latest.id)
    assert ext is not None and not ext.payload["admitted"]  # laya rejected the fetch
    # re-interpret must inherit the root's admission, not silently no-op
    assert worker.interpret_item(latest) is not None
    assert worker.interpret_item(rec) is not None  # original id still works too
