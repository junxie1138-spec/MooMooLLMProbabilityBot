"""S14 tests: command semantics, priority preemption, risk exits bypass pause,
liveness, dual-timezone notifications (§13/§15)."""

from datetime import datetime, timedelta

import pytest

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import BrokerError
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import ET
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.execution import ExecutionEngine
from moomoo_bot.operator import ControlState, OperatorControls, TelegramNotifier
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.store.decision_log import append_transition, create_decision, current_state
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.triggers import TriggerEngine
from moomoo_bot.validation import ProposalValidator


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_config():
    return ConfigSnapshot({
        "universe": {"tickers": ["NVDA", "AMD", "GOOGL", "MU", "TSLA"]},
        "risk": {"max_position_pct": 0.25, "max_factor_pct": 0.40, "factor_groups": {},
                 "min_trade_notional": 50, "daily_loss_stop_pct": 0.03, "max_drawdown_pct": 0.10},
        "state": {"state_stale_seconds": 60},
        "trading": {"fractional_shares": "auto"},
        "market": {"allow_extended_hours": False},
        "notifications": {"liveness_alert_minutes": 60, "operator_timezone": "Asia/Singapore",
                          "telegram_enabled": True},
        "execution": {"decision_ttl_seconds": 1800, "overnight_ttl_grace_seconds": 300,
                      "max_adverse_move_pct": 0.015, "order_timeout_seconds": 300,
                      "partial_fill_policy": "cancel_remainder", "partial_fill_grace_seconds": 60},
    })


def approved(store, config, clock, ticker="NVDA", target=0.10, **extra):
    did = create_decision(store, producer="orchestrator", trigger={"kind": "test", "lane": "fast"},
                          config_snapshot=config.as_dict(), evidence_ids=[], ticker=ticker)
    store.append("proposal", {"action": "buy", "ticker": ticker, "target_weight": target,
                              "thesis": "t", "thesis_evidence_ids": [], "invalidation": "i",
                              "horizon": "h", "confidence": 0.7, "cited_evidence_ids": [],
                              "reference_price": 100.0, **extra},
                 producer="orchestrator", subject=did)
    for state in ("validated", "risk_checked", "approved"):
        append_transition(store, did, state, actor="orchestrator", reason="test", recorded_at=clock())
    return did


def buy(engine, store, config, clock, ticker, qty):
    did = create_decision(store, producer="test", trigger={"kind": "test"},
                          config_snapshot=config.as_dict(), evidence_ids=[], ticker=ticker)
    for state in ("validated", "risk_checked", "approved"):
        append_transition(store, did, state, actor="test", reason="buy", recorded_at=clock())
    engine.queue_decision(did, priority="entry", side="buy", quantity=qty)
    engine.drain()
    return did


@pytest.fixture
def env():
    store = EvidenceStore()
    clock = Clock(datetime(2026, 11, 16, 10, 0, tzinfo=ET))
    config = make_config()
    fake = FakeBroker(cash=100000.0)
    session = BrokerSession(fake, rate_limiter=RateLimiter({"order": (1000, 30.0),
                                                           "quote": (1000, 30.0)}),
                            backoff_seconds=[0], sleep=lambda s: None)
    session.connect()
    portfolio = PortfolioState(session, store, tickers=config.get("universe.tickers"),
                               stale_seconds=60, now=clock)
    portfolio.refresh()
    validator = ProposalValidator(store, config, portfolio, MarketCalendar(), now=clock)
    alerts = []
    engine = ExecutionEngine(store, session, portfolio, validator, MarketCalendar(),
                             config, now=clock, alert=alerts.append)
    engine.recover()
    triggers = TriggerEngine(store, config, MarketCalendar(), now=clock)
    sent = []
    notifier = TelegramNotifier(config, send=sent.append, now=clock)
    controls = OperatorControls(store, config, portfolio, engine, validator, MarketCalendar(),
                                trigger_engine=triggers, notifier=notifier, now=clock)
    yield dict(store=store, clock=clock, config=config, fake=fake, portfolio=portfolio,
               engine=engine, triggers=triggers, controls=controls, notifier=notifier,
               sent=sent, validator=validator, alerts=alerts)
    store.close()


def test_pause_stop_entries_blocks_without_liquidating(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    e["controls"].pause("stop_entries")
    assert e["controls"].control_state.entries_blocked()
    did = approved(e["store"], e["config"], e["clock"])
    e["engine"].queue_decision(did, priority="entry")
    assert e["engine"].drain() == ["paused"]
    assert current_state(e["store"], did) == "abandoned"
    # position untouched — pause is not a silent flatten
    assert next(p.quantity for p in e["portfolio"].refresh().positions if p.ticker == "NVDA") == 100


def test_pause_cancel_orders(env):
    e = env
    did = approved(e["store"], e["config"], e["clock"], order_type="marketable_limit", limit_price=50.0)
    e["engine"].queue_decision(did, priority="entry")
    e["engine"].drain()  # buy limit 50 < price 100 → rests accepted
    assert e["fake"].get_open_orders(), "order should be resting"
    result = e["controls"].pause("cancel_orders")
    assert result["cancelled_orders"] >= 1
    assert not e["fake"].get_open_orders()


def test_pause_flatten_exits(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    result = e["controls"].pause("flatten")
    assert result["exited"]
    assert not [p for p in e["portfolio"].refresh().positions if p.quantity > 0]


def test_resume_clears_pause_and_kill(env):
    e = env
    e["controls"].kill()
    assert e["controls"].control_state.killed
    e["controls"].resume()
    assert not e["controls"].control_state.entries_blocked()
    assert not e["controls"].control_state.killed


def test_flatten_preempts_and_exits(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    pending = create_decision(e["store"], producer="orchestrator", trigger={"kind": "test"},
                              config_snapshot=e["config"].as_dict(), evidence_ids=[], ticker="AMD")
    e["triggers"].request_cycle("AMD", {"kind": "interpretation"})
    entry = approved(e["store"], e["config"], e["clock"], ticker="AMD")
    e["engine"].queue_decision(entry, priority="entry")
    result = e["controls"].flatten()
    assert result["cancelled_cycles"]
    assert pending in result["abandoned"]
    assert current_state(e["store"], pending) == "abandoned"
    assert result["dropped_entries"] >= 1
    assert not [p for p in e["portfolio"].refresh().positions if p.quantity > 0]


def test_kill_blocks_dequeue(env):
    e = env
    e["triggers"].request_cycle("NVDA", {"kind": "interpretation"})
    e["controls"].kill()
    assert e["triggers"].dequeue() is None  # kill blocks new cycles
    assert e["controls"].control_state.cycles_blocked()


def test_risk_exit_bypasses_pause(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    e["controls"].pause("stop_entries")
    did = e["engine"].author_exit("NVDA", 100, priority="risk", reason="risk close")
    outcomes = e["engine"].drain()
    assert "filled" in outcomes  # risk-reducing exit not blocked by pause (§9.4)
    assert not [p for p in e["portfolio"].refresh().positions if p.ticker == "NVDA" and p.quantity > 0]


def test_flatten_exit_preempts_entry_in_gate(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    entry = approved(e["store"], e["config"], e["clock"], ticker="AMD")
    e["engine"].queue_decision(entry, priority="entry")
    e["engine"].author_exit("NVDA", 100, priority="flatten", reason="flatten")
    # gate orders flatten (rank 0) ahead of entry (rank 2)
    first = e["engine"]._gate.next()
    assert first["priority"] == "flatten"


def test_liveness_alert_during_session(env):
    e = env
    e["controls"].record_activity()
    e["clock"].advance(61 * 60)
    assert e["controls"].check_liveness() is True
    assert any("No trading activity" in s for s in e["sent"])
    assert e["controls"].check_liveness() is False  # no repeat alert
    e["controls"].record_activity()
    e["clock"].advance(61 * 60)
    assert e["controls"].check_liveness() is True  # re-armed by activity


def test_liveness_silent_outside_session(env):
    e = env
    e["clock"].t = datetime(2026, 11, 16, 17, 0, tzinfo=ET)  # after close
    e["controls"].record_activity()
    e["clock"].advance(120 * 60)
    assert e["controls"].check_liveness() is False


def test_notification_dual_timezone(env):
    e = env
    text = e["notifier"].notify("trade filled", "trade")
    assert " ET " in text and "Asia/Singapore" in text
    assert e["sent"] == [text]  # enabled transport received it


# -- C1: kill/flatten must never abandon a MOO-queued exit -------------------------

def test_kill_preserves_moo_queued_exit(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    e["clock"].t = datetime(2026, 11, 16, 17, 0, tzinfo=ET)  # after the close
    e["portfolio"].refresh()
    risk = e["engine"].author_exit("NVDA", 100, priority="risk", reason="after-hours close")
    assert e["engine"].drain() == ["queued_moo"]
    e["controls"].kill()
    assert current_state(e["store"], risk) == "approved"  # queued exit is never abandoned
    assert len(e["engine"]._moo_queue) == 1  # and no duplicate exit is queued
    e["clock"].t = datetime(2026, 11, 17, 10, 0, tzinfo=ET)  # next open
    e["portfolio"].refresh()
    assert e["engine"].submit_moo_exits() == ["filled"]
    assert not [p for p in e["portfolio"].refresh().positions if p.quantity > 0]


# -- C2: flatten must refresh before enumerating positions --------------------------

def test_flatten_refreshes_positions_before_exiting(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    buy(e["engine"], e["store"], e["config"], e["clock"], "AMD", 50)  # fill after refresh
    result = e["controls"].flatten()
    assert len(result["exited"]) == 2
    assert not [p for p in e["portfolio"].refresh().positions if p.quantity > 0]


# -- C3: flatten/kill cancel live entry orders --------------------------------------

def test_flatten_cancels_live_entry_orders(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    did = approved(e["store"], e["config"], e["clock"], ticker="AMD",
                   order_type="marketable_limit", limit_price=50.0, reference_price=120.0)
    e["engine"].queue_decision(did, priority="entry")
    assert e["engine"].drain() == ["accepted"]  # resting buy, 50 < 120
    result = e["controls"].flatten()
    assert result["cancelled_orders"] == 1
    assert not e["fake"].get_open_orders()  # nothing can fill and re-create a position


# -- C8: flatten is idempotent and reports truthful outcomes ------------------------

def test_flatten_is_idempotent(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    first = e["controls"].flatten()
    second = e["controls"].flatten()
    assert len(first["exited"]) == 1
    assert all(current_state(e["store"], did) == "filled" for did in first["exited"])
    assert second["exited"] == []  # broker already flat: nothing re-authored


# -- C9: flatten without any snapshot is a failure, never a silent no-op ------------

def test_flatten_without_snapshot_alerts(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    e["fake"].drop_connection()

    def refuse():
        raise BrokerError("gateway down")

    e["fake"].connect = refuse
    e["portfolio"]._snapshot = None
    result = e["controls"].flatten()
    assert result["exited"] == []
    assert any("no portfolio data" in s for s in e["sent"])


# -- C6: pause cancel-orders keeps risk-reducing exits (§9.4) ------------------------

def test_pause_cancel_orders_keeps_risk_exits(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    risk = e["engine"].author_exit("NVDA", 100, priority="risk", reason="risk close")
    e["store"].append("proposal", {"action": "sell", "ticker": "NVDA", "target_weight": 0.0,
                                   "thesis": "risk exit", "thesis_evidence_ids": [],
                                   "invalidation": "i", "horizon": "h", "confidence": 0.9,
                                   "cited_evidence_ids": [], "order_type": "marketable_limit",
                                   "limit_price": 200.0},
                      producer="risk_engine", subject=risk)
    assert e["engine"].drain() == ["accepted"]  # sell 200 > price 100: rests
    result = e["controls"].pause("cancel_orders")
    assert result["cancelled_orders"] == 0
    assert e["fake"].get_open_orders()  # the risk exit survives the pause
    assert current_state(e["store"], risk) == "accepted"


# -- C7: cancelled count only reflects successful broker cancels ---------------------

def test_cancel_orders_counts_only_successes(env):
    e = env
    did = approved(e["store"], e["config"], e["clock"], order_type="marketable_limit",
                   limit_price=50.0)
    e["engine"].queue_decision(did, priority="entry")
    assert e["engine"].drain() == ["accepted"]
    e["fake"].drop_connection()

    def refuse():
        raise BrokerError("reconnect refused")

    e["fake"].connect = refuse
    result = e["controls"].pause("cancel_orders")
    assert result["cancelled_orders"] == 0
    assert any("Could not cancel" in alert for alert in e["alerts"])
    del e["fake"].connect
    e["fake"].connect()
    assert e["fake"].get_open_orders()  # still live, honestly reported


# -- C10: a bad operator_timezone never raises out of notify -------------------------

def test_notify_never_raises_on_bad_timezone():
    config = ConfigSnapshot({"notifications": {"telegram_enabled": True,
                                               "operator_timezone": "Mars/Olympus"}})
    sent = []
    notifier = TelegramNotifier(config, send=sent.append)
    text = notifier.notify("trade filled", "trade")
    assert "trade filled" in text
    assert sent == [text]


# -- C5: a healthy cycle loop never trips the liveness alert -------------------------

def test_liveness_no_alert_during_healthy_cycles(env):
    e = env
    for _ in range(8):  # 80 minutes of healthy 10-minute cycles
        e["clock"].advance(600)
        e["portfolio"].refresh()
        e["triggers"].request_cycle("NVDA", {"kind": "interpretation"})
        cycle = e["triggers"].dequeue()
        if cycle is not None:
            e["triggers"].cycle_done(cycle.cycle_id)
        assert e["controls"].check_liveness() is False


# -- C12: the heartbeat re-arms at the next session ---------------------------------

def test_liveness_rearms_next_session(env):
    e = env
    e["controls"].record_activity()
    e["clock"].advance(61 * 60)
    assert e["controls"].check_liveness() is True
    e["clock"].t = datetime(2026, 11, 17, 10, 30, tzinfo=ET)  # next session
    assert e["controls"].check_liveness() is False  # fresh grace, no stale suppression
    e["clock"].advance(61 * 60)
    assert e["controls"].check_liveness() is True


# -- C11: kill/flatten count dropped settle-window triggers --------------------------

def test_kill_reports_buffered_trigger_drops(env):
    e = env
    e["triggers"]._buffers[("NVDA", "c1")] = {"triggers": [{}, {}]}
    result = e["controls"].kill()
    assert result["buffered_dropped"] == 2
    assert any("queued trigger" in s for s in e["sent"])


# -- A13: dropped pending entries are abandoned, not left approved --------------------

def test_flatten_abandons_dropped_pending_entries(env):
    e = env
    did = approved(e["store"], e["config"], e["clock"], ticker="AMD")
    e["engine"].queue_decision(did, priority="entry")
    result = e["controls"].flatten()
    assert result["dropped_entries"] == 1
    assert current_state(e["store"], did) == "abandoned"
    assert any("Pending buy dropped" in alert for alert in e["alerts"])


def test_flatten_cancels_fragile_pending_exit(env):
    # R2 (§13): a resting marketable-limit sell is policy-cancelable; flatten
    # must cancel it and re-author a preempting exit so the book ends flat
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    did = approved(e["store"], e["config"], e["clock"], ticker="NVDA", target=0.0,
                   action="sell", order_type="marketable_limit", limit_price=200.0)
    e["engine"].queue_decision(did, priority="risk", side="sell", quantity=100)
    e["engine"].drain()  # rests accepted (limit 200 > price 100)
    assert e["engine"].has_pending_exit("NVDA")
    assert e["engine"].pending_exit_is_fragile("NVDA")
    result = e["controls"].flatten()
    assert result["exited"]
    assert not [p for p in e["portfolio"].refresh().positions if p.quantity > 0]


# -- S17: live Telegram transport (§13 wiring) -----------------------------------


def test_transport_send_chunks_and_never_raises():
    from moomoo_bot.operator import TelegramTransport
    posts = []

    def post(url, payload):
        posts.append((url, payload))
        if len(posts) == 2:
            raise OSError("telegram down")
        return b'{"ok": true}'

    t = TelegramTransport("TOKEN", "42", http_post=post)
    t.send("x" * 9000)
    assert len(posts) == 3  # 4000-char chunks; the failed chunk did not stop the rest
    assert all(url.endswith("/sendMessage") and p["chat_id"] == "42" for url, p in posts)
    assert [len(p["text"]) for _, p in posts] == [4000, 4000, 1000]


def test_transport_polls_only_operator_chat_and_advances_offset():
    import json as _json
    import urllib.parse
    from moomoo_bot.operator import TelegramTransport
    urls = []
    updates = [
        {"update_id": 10, "message": {"chat": {"id": 42}, "text": "/pause flatten"}},
        {"update_id": 11, "message": {"chat": {"id": 99}, "text": "/kill"}},
        {"update_id": 12, "message": {"chat": {"id": 42}, "text": "hello"}},
        {"update_id": 13, "message": {"chat": {"id": 42}, "text": "/kill@my_bot"}},
    ]

    def get(url):
        urls.append(url)
        offset = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["offset"][0])
        pending = [u for u in updates if u["update_id"] >= offset]
        return _json.dumps({"ok": True, "result": pending}).encode()

    t = TelegramTransport("TOKEN", "42", http_get=get)
    assert t.poll_commands() == [("pause", "flatten"), ("kill", "")]
    assert t.poll_commands() == []
    assert "offset=14" in urls[-1]


def test_transport_drain_discards_offline_commands():
    import json as _json
    import urllib.parse
    from moomoo_bot.operator import TelegramTransport
    updates = [{"update_id": 5, "message": {"chat": {"id": 42}, "text": "/flatten"}}]

    def get(url):
        offset = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["offset"][0])
        pending = [u for u in updates if u["update_id"] >= offset]
        return _json.dumps({"ok": True, "result": pending}).encode()

    t = TelegramTransport("TOKEN", "42", http_get=get)
    t.drain()
    assert t.poll_commands() == []  # stale /flatten never fires after a restart


def test_transport_outage_returns_no_commands_and_logs():
    from moomoo_bot.operator import TelegramTransport

    def broken(url):
        raise OSError("network down")

    t = TelegramTransport("TOKEN", "42", http_get=broken)
    assert t.poll_commands() == []
    t.send("hello")  # must not raise either


# -- QA3 M6: kill/flatten preempt bracket tickers that hold no position yet ---------

def test_kill_preempts_zero_position_resting_entry(env):
    e = env
    calls = []
    author_calls = []
    orig = e["engine"].author_exit

    def spy(*args, **kwargs):
        author_calls.append(args)
        return orig(*args, **kwargs)

    e["engine"].author_exit = spy

    def preempt(ticker, *, reason, priority):
        calls.append((ticker, reason, priority))
        return {"ticker": ticker, "reason": reason,
                "outcomes": [{"trade_id": "t1", "quantity": 0.0}]}  # entry cancelled

    e["controls"].bracket_preempt = preempt
    e["controls"].bracket_tickers = lambda: ["NVDA"]
    result = e["controls"].kill()
    assert calls == [("NVDA", "operator kill", "kill")]  # preempted despite qty 0
    assert result["exited"] == []
    assert author_calls == []  # no legacy exit for a zero-position ticker


def test_preempt_authored_decision_skips_the_legacy_exit(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    did = create_decision(e["store"], producer="bracket_manager",
                          trigger={"kind": "risk", "reason": "close: test"},
                          config_snapshot=e["config"].as_dict(), evidence_ids=[],
                          ticker="NVDA", recorded_at=e["clock"]())
    for state in ("validated", "risk_checked", "approved", "submitted", "accepted",
                  "filled"):
        append_transition(e["store"], did, state, actor="bracket_manager",
                          reason="preempt exit", recorded_at=e["clock"]())
    calls = []
    author_calls = []
    orig = e["engine"].author_exit

    def spy(*args, **kwargs):
        author_calls.append(args)
        return orig(*args, **kwargs)

    e["engine"].author_exit = spy

    def preempt(ticker, *, reason, priority):
        calls.append(ticker)
        return {"ticker": ticker, "reason": reason,
                "outcomes": [{"trade_id": "t1", "decision_id": did, "quantity": 100.0}]}

    e["controls"].bracket_preempt = preempt
    e["controls"].bracket_tickers = lambda: ["NVDA"]
    result = e["controls"].kill()
    assert calls == ["NVDA"]  # held position plus tracked ticker, deduped
    assert result["exited"] == [did]
    assert author_calls == []  # the preempt already owns this ticker
    assert not [o for o in e["store"].query(type="order", limit=10000)
                if o.payload["side"] == "sell"]  # no second order


def test_legacy_positions_still_exit_without_bracket_hooks(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    assert e["controls"].bracket_preempt is None
    assert e["controls"].bracket_tickers is None
    result = e["controls"].kill()
    assert len(result["exited"]) == 1
    assert not [p for p in e["portfolio"].refresh().positions if p.quantity > 0]


# -- QA3-eval F1: wired preempt hooks must still flatten a legacy position -----------

def test_kill_exits_legacy_position_under_wired_preempt_hooks(env):
    # the shipped probability cutover leaves leaderboard positions with no bracket
    # trade; kill/flatten must still exit them through the legacy author_exit path
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    preempt_calls, author_calls = [], []
    orig = e["engine"].author_exit

    def spy(*args, **kwargs):
        author_calls.append(args)
        return orig(*args, **kwargs)

    e["engine"].author_exit = spy

    def preempt(ticker, *, reason, priority):
        preempt_calls.append((ticker, priority))
        return {"ticker": ticker, "reason": reason, "outcomes": []}  # no bracket trade

    e["controls"].bracket_preempt = preempt
    e["controls"].bracket_tickers = lambda: []
    result = e["controls"].kill()
    assert preempt_calls == [("NVDA", "kill")]  # preempt consulted first
    assert len(author_calls) == 1 and author_calls[0][0] == "NVDA"  # legacy fallback ran
    [did] = result["exited"]
    assert current_state(e["store"], did) == "filled"
    assert not [p for p in e["portfolio"].refresh().positions if p.quantity > 0]


def test_refused_preempt_never_falls_back_to_the_legacy_exit(env):
    e = env
    buy(e["engine"], e["store"], e["config"], e["clock"], "NVDA", 100)
    e["portfolio"].refresh()
    author_calls = []
    orig = e["engine"].author_exit

    def spy(*args, **kwargs):
        author_calls.append(args)
        return orig(*args, **kwargs)

    e["engine"].author_exit = spy
    e["controls"].bracket_preempt = lambda ticker, *, reason, priority: {
        "ticker": ticker, "reason": reason,
        "outcomes": [{"trade_id": "t1", "quantity": 0.0, "refused": "unknown_position"}]}
    e["controls"].bracket_tickers = lambda: []
    result = e["controls"].kill()
    assert result["exited"] == []
    assert author_calls == []  # the refusal block owns the ticker; never re-exited
    assert next(p.quantity for p in e["portfolio"].refresh().positions
                if p.ticker == "NVDA") == 100  # untouched
