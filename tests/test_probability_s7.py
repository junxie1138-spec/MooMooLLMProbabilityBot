"""S7 — managed bracket execution: trade aggregate, leg lifecycle, recovery,
precedence (implementation plan v2 S7, PRD §12)."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from moomoo_bot.broker.fake import FakeBroker
from moomoo_bot.broker.rate_limit import RateLimiter
from moomoo_bot.broker.session import BrokerSession
from moomoo_bot.broker.types import BrokerError, NotConnectedError, OrderRequest
from moomoo_bot.calendar import MarketCalendar
from moomoo_bot.clock import to_utc_iso
from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.execution import ExecutionEngine
from moomoo_bot.portfolio import PortfolioState
from moomoo_bot.probability.brackets import PROTECTION_WARNING, BracketManager
from moomoo_bot.probability.geometry import Geometry
from moomoo_bot.store.schemas import derive_client_order_id, derive_leg_client_order_id
from moomoo_bot.store.store import EvidenceStore
from moomoo_bot.validation import ProposalValidator
from helpers import DAY, HALF_DAY, config_with


class Clock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


class FlakyBroker(FakeBroker):
    def __init__(self, *args, fail_submit: str | None = None,
                 fail_quote: bool = False, fail_cancel: bool = False,
                 fail_positions: bool = False, **kw):
        super().__init__(*args, **kw)
        self.fail_submit = fail_submit
        self.fail_quote = fail_quote
        self.fail_cancel = fail_cancel
        self.fail_positions = fail_positions

    def submit_order(self, req):
        if self.fail_submit == "drop":
            raise NotConnectedError("gateway lost before submit")
        status = super().submit_order(req)
        if self.fail_submit == "drop_after_fill":
            self.fail_submit = None
            raise NotConnectedError("response lost after broker accept")
        return status

    def get_quote(self, ticker):
        if self.fail_quote:
            raise BrokerError("quote unavailable")
        return super().get_quote(ticker)

    def cancel_order(self, client_order_id):
        if self.fail_cancel:
            raise BrokerError("cancel unavailable")
        return super().cancel_order(client_order_id)

    def get_positions(self):
        if self.fail_positions:
            raise BrokerError("positions unavailable")
        return super().get_positions()


class DropSellAfterFill(FlakyBroker):
    drop_sell = False

    def submit_order(self, req):
        status = super().submit_order(req)
        if self.drop_sell and req.side == "sell":
            self.drop_sell = False
            raise NotConnectedError("response lost after the sell filled")
        return status


class RejectSells(FlakyBroker):
    reject_sells = False

    def submit_order(self, req):
        if self.reject_sells and req.side == "sell":
            raise BrokerError("broker rejected sell")
        return super().submit_order(req)


class HalfSellBroker(FlakyBroker):
    """Partial-fills the first sell so the grace policy cancels the remainder."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.partials = 0

    def _fill(self, order, price):
        req = order["req"]
        if req.side == "sell" and self.partials < 1 and req.quantity > 2:
            self.partials += 1
            half = req.quantity / 2
            self._positions[req.ticker]["qty"] -= half
            order["filled_qty"] = half
            order["avg_fill_price"] = price
            order["fees"] = self.fee_per_order if self.reports_fees else None
            order["state"] = "partially_filled"
            self._cash += price * half
            return
        super()._fill(order, price)


class ShortSellBroker(FlakyBroker):
    """A margin account without reduce-only: selling past the position flips it."""
    short_events: list[tuple[str, float]]

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.short_events = []

    def _fill(self, order, price):
        req = order["req"]
        if req.side != "sell":
            return super()._fill(order, price)
        pos = self._positions.setdefault(req.ticker, {"qty": 0.0, "cost": 0.0})
        if pos["qty"] < req.quantity:
            self.short_events.append((req.ticker, req.quantity - pos["qty"]))
        pos["qty"] -= req.quantity
        if pos["qty"] == 0:
            del self._positions[req.ticker]
        self._cash += price * req.quantity
        order["state"] = "filled"
        order["filled_qty"] = req.quantity
        order["avg_fill_price"] = price
        order["fees"] = self.fee_per_order if self.reports_fees else None


GEOM = Geometry(
    bracket_mode="atr", sl_bp=150.0, tp_bp=225.0, horizon_bars=4,
    horizon_minutes=60, reward_risk=1.5, geometry_version="test",
    geometry_hash="geom-s7", atr=1.5, atr_pct=1.0, sessions_used=2,
    adjustment_epoch=0,
    cost_snapshot={"entry_bp": 5.5, "target_exit_bp": 2.0, "stop_exit_bp": 10.0,
                   "time_exit_bp": 4.0, "source": "configured"})


def base_config(**overrides) -> ConfigSnapshot:
    values = dict(
        probability__sizing__max_open_brackets=3,
        probability__sizing__max_order_legs_per_session=40,
        probability__session_exit_buffer_minutes=5,
        probability__execution__managed_exit_interval_seconds=1,
        probability__execution__entry_mode="marketable_limit",
        probability__execution__max_entry_slip_bp=10,
        broker__rate_limits__quote_calls_per_30s=300,
    )
    values.update(overrides)
    return config_with(**values)


def make_env(*, clock=None, config=None, broker=None, store_obj=None):
    store = store_obj or EvidenceStore()
    clk = clock or Clock(DAY.replace(hour=10, minute=0))
    cfg = config or base_config()
    fake = broker or FlakyBroker(cash=100_000.0, prices={"NVDA": 100.0})
    session = BrokerSession(
        fake, rate_limiter=RateLimiter({"order": (1000, 30.0), "quote": (1000, 30.0),
                                        "kline": (1000, 30.0)}),
        backoff_seconds=[0], sleep=lambda seconds: None)
    session.connect()
    portfolio = PortfolioState(session, store, tickers=["NVDA"], stale_seconds=600,
                               now=clk)
    portfolio.refresh()
    validator = ProposalValidator(store, cfg, portfolio, MarketCalendar(), now=clk)
    alerts: list[str] = []
    execution = ExecutionEngine(store, session, portfolio, validator, MarketCalendar(),
                                cfg, now=clk, alert=alerts.append)
    execution.recover()
    manager = BracketManager(store, session, execution, portfolio, MarketCalendar(),
                             cfg, now=clk, alert=alerts.append)
    return SimpleNamespace(store=store, clock=clk, config=cfg, fake=fake,
                           session=session, portfolio=portfolio, execution=execution,
                           manager=manager, alerts=alerts)


def open_trade(env, *, quantity: float = 10, planned_entry_price: float | None = 100.0):
    return env.manager.open_trade(forecast_id="f1", ticker="NVDA", quantity=quantity,
                                  geometry=GEOM, planned_entry_price=planned_entry_price)


def sell_orders(env):
    return [o for o in env.store.query(type="order", limit=10000)
            if o.payload["side"] == "sell"]


# -- entry + identity ----------------------------------------------------------

def test_entry_fill_creates_leg_aware_trade_and_intents():
    env = make_env()
    result = open_trade(env)
    assert result["outcome"] == "filled"
    trade = env.manager.trades()[0]
    assert trade["state"] == "open"
    assert trade["entry_price"] == pytest.approx(100.0)
    assert trade["filled_quantity"] == pytest.approx(10.0)
    assert trade["actual_stop"] == pytest.approx(98.5)
    assert trade["actual_target"] == pytest.approx(102.25)
    assert trade["actual_risk_usd"] == pytest.approx(15.0)
    coid = derive_leg_client_order_id(trade["trade_id"], "entry", 1)
    assert trade["leg_client_ids"]["entry"] == coid
    intent = env.store.latest("order_intent", subject=coid)
    assert intent.payload["trade_id"] == trade["trade_id"]
    assert intent.payload["leg"] == "entry"
    order = env.store.latest("order", subject=coid)
    assert order.payload["trade_id"] == trade["trade_id"]
    assert env.execution.leg_status(trade["trade_id"], "entry")["state"] == "filled"
    transitions = env.store.query(type="trade_transition", subject=trade["trade_id"])
    assert transitions[0].payload["to_state"] == "open"
    # a legacy decision-scoped id is never reused for a bracket leg
    assert coid != derive_client_order_id(intent.payload["decision_id"], 1)


def test_partial_entry_bracket_quantity_equals_filled_quantity():
    env = make_env()
    result = open_trade(env, planned_entry_price=99.0)  # buy limit rests below market
    assert result["outcome"] == "accepted"
    assert env.manager.trades()[0]["state"] == "opening"
    env.fake.inject_partial_fill(result["client_order_id"], 4)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "open"
    assert trade["filled_quantity"] == pytest.approx(4.0)
    assert trade["actual_risk_usd"] == pytest.approx(4 * 100 * 150 / 10_000)
    # the unfilled remainder was cancelled, never left to fill unmanaged
    assert env.execution.leg_status(trade["trade_id"], "entry")["state"] == "cancelled"

    env.fake.set_price("NVDA", 97.0)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    sells = sell_orders(env)
    assert len(sells) == 1 and sells[0].payload["quantity"] == 4


# -- managed exits -------------------------------------------------------------

def test_stop_and_target_exits_are_deterministic_market_sells():
    for price, reason, sign in ((102.5, "target level", 1), (98.0, "stop level", -1)):
        env = make_env()
        open_trade(env)
        env.fake.set_price("NVDA", price)
        env.clock.advance(2)
        env.manager.poll()
        trade = env.manager.trades()[0]
        assert trade["state"] == "closed"
        assert trade["exit_reason"] == reason
        assert trade["exit_price"] == pytest.approx(price)
        assert (trade["realized_r"] or 0.0) * sign > 0
        orders = env.store.query(type="order", limit=10000)
        assert len(orders) == 2  # one entry + one exit, no extra sells
        sells = sell_orders(env)
        assert len(sells) == 1 and sells[0].payload["order_type"] == "market"


def test_time_exit_closes_at_deadline():
    env = make_env()
    open_trade(env)
    env.clock.advance(60 * 60 + 1)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["exit_reason"] == "time stop"
    assert len(sell_orders(env)) == 1


def test_entries_refused_near_close_regular_and_half_day():
    env = make_env()
    env.clock.t = DAY.replace(hour=15, minute=0)  # 60m horizon + 5m buffer > 15:55
    assert open_trade(env)["outcome"] == "session_close_refused"

    half = make_env()
    half.clock.t = HALF_DAY.replace(hour=12, minute=0)  # 13:00 close
    assert open_trade(half)["outcome"] == "session_close_refused"

    late = make_env()
    late.clock.t = DAY.replace(hour=17, minute=0)
    assert open_trade(late)["outcome"] == "outside_session"


def test_open_bracket_and_leg_caps_are_enforced():
    env = make_env(config=base_config(probability__sizing__max_open_brackets=1))
    assert open_trade(env)["outcome"] == "filled"
    assert open_trade(env)["outcome"] == "max_open_brackets"

    legs = make_env(config=base_config(
        probability__sizing__max_order_legs_per_session=0))
    assert open_trade(legs)["outcome"] == "max_order_legs_per_session"


def test_null_open_bracket_cap_allows_another_name():
    env = make_env(
        config=base_config(probability__sizing__max_open_brackets=None),
        broker=FlakyBroker(cash=100_000.0, prices={"NVDA": 100.0, "AMD": 50.0}))
    assert open_trade(env)["outcome"] == "filled"
    second = env.manager.open_trade(forecast_id="f2", ticker="AMD",
                                    quantity=10, geometry=GEOM,
                                    planned_entry_price=50.0)
    assert second["outcome"] == "filled"
    assert len(env.manager.trades()) == 2


def test_watcher_degrades_under_quote_limit_and_surfaces_crash_exposure():
    env = make_env(config=base_config(broker__rate_limits__quote_calls_per_30s=30))
    open_trade(env)
    assert any("managed protection" in alert for alert in env.alerts)
    state = env.manager.state()
    assert state["crash_exposure"] is True
    assert "crash" in state["warning"].lower()
    # one batched quote + one batched position read per tick, minus the
    # portfolio refresh's four calls per 15s full tick
    assert state["quote_interval_seconds"] == pytest.approx(2.73)
    assert PROTECTION_WARNING == state["warning"] or state["warning"]


def test_watcher_quote_cost_does_not_grow_with_open_brackets():
    env = make_env(config=base_config(broker__rate_limits__quote_calls_per_30s=60))
    for ticker in ("AMD", "TSLA"):
        env.fake.set_price(ticker, 100.0)
    for ticker in ("NVDA", "AMD", "TSLA"):
        assert env.manager.open_trade(forecast_id=f"f-{ticker}", ticker=ticker,
                                      quantity=1, geometry=GEOM,
                                      planned_entry_price=100.0)["outcome"] == "filled"
    assert env.manager.state()["open_trades"] == 3
    # 60/30 s = 2.0/s; 2 batched reads per poll fit in 30/15 s of refresh headroom
    assert env.manager.state()["quote_interval_seconds"] == pytest.approx(1.15)


def test_quote_failure_never_submits_an_exit():
    env = make_env()
    open_trade(env)
    env.fake.fail_quote = True
    env.clock.advance(2)
    actions = env.manager.poll()["actions"]
    assert actions[0]["action"] == "quote_unavailable"
    assert env.manager.trades()[0]["state"] == "open"
    assert sell_orders(env) == []


# -- unknown + recovery --------------------------------------------------------

def test_unknown_entry_blocks_entries_until_reconciliation():
    env = make_env(broker=FlakyBroker(cash=100_000.0,
                                      prices={"NVDA": 100.0},
                                      fail_submit="drop"))
    assert open_trade(env)["outcome"] == "unknown"
    assert env.manager.trades()[0]["state"] == "unknown"
    assert "NVDA" in env.execution.blocked_tickers
    assert env.manager.entries_blocked()
    assert open_trade(env)["outcome"] == "entries_blocked"

    env.manager.recover()
    assert env.manager.trades()[0]["state"] == "cancelled"
    assert "NVDA" not in env.execution.blocked_tickers
    assert not env.manager.entries_blocked()


def test_unknown_after_fill_is_flattened_at_recovery():
    env = make_env(broker=FlakyBroker(cash=100_000.0, prices={"NVDA": 100.0},
                                      fail_submit="drop_after_fill"))
    assert open_trade(env)["outcome"] == "unknown"
    assert env.manager.trades()[0]["state"] == "unknown"
    env.portfolio.refresh()
    env.manager.recover()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert env.fake.get_positions() == []
    assert any("unresolved protection" in alert for alert in env.alerts)


def test_restart_rearms_known_trade_and_closes_at_stop(tmp_path):
    path = tmp_path / "evidence.sqlite3"
    first = make_env(store_obj=EvidenceStore(path))
    assert open_trade(first)["outcome"] == "filled"
    first.store.close()

    restarted = make_env(store_obj=EvidenceStore(path), broker=first.fake,
                         clock=first.clock)
    report = restarted.manager.recover()
    assert report["trades"][0]["action"] == "rearmed"
    assert restarted.manager.trades()[0]["state"] == "open"
    assert not restarted.manager.entries_blocked()

    restarted.fake.set_price("NVDA", 98.0)
    restarted.clock.advance(2)
    restarted.manager.poll()
    assert restarted.manager.trades()[0]["state"] == "closed"


# -- precedence + double-sell --------------------------------------------------

def test_preempt_flatten_closes_position_and_cancels_legs():
    for priority in ("flatten", "risk"):
        env = make_env()
        open_trade(env)
        result = env.manager.preempt("NVDA", reason=f"operator {priority}",
                                     priority=priority)
        trade = env.manager.trades()[0]
        assert trade["state"] == "closed"
        assert trade["exit_reason"] == f"operator {priority}"
        assert env.fake.get_positions() == []
        assert result["outcomes"][0]["quantity"] == pytest.approx(10.0)


def test_live_exit_leg_is_never_double_sold():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    trade_id = trade["trade_id"]
    env.manager._transition(trade_id, "closing", "test resting protection")
    env.execution.submit_leg(trade_id=trade_id, leg="stop", ticker="NVDA", side="sell",
                             quantity=10, reference_price=110.0, reason="test rest",
                             order_type="marketable_limit", limit_price=110.0)
    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "closing"
    assert len(sell_orders(env)) == 1


def test_preempt_cancel_failure_alerts_and_refuses_a_second_sell():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    env.manager._transition(trade["trade_id"], "closing", "test resting protection")
    env.execution.submit_leg(trade_id=trade["trade_id"], leg="stop", ticker="NVDA",
                             side="sell", quantity=10, reference_price=110.0,
                             reason="test rest", order_type="marketable_limit",
                             limit_price=110.0)
    env.fake.fail_cancel = True
    orders_before = len(sell_orders(env))
    decisions_before = len(env.store.query(type="decision", limit=10000))
    result = env.manager.preempt("NVDA", reason="kill switch", priority="kill")
    assert any("cancel failed" in alert for alert in env.alerts)
    outcome = result["outcomes"][0]
    assert outcome["refused"] == "live_exit_legs"
    assert outcome["quantity"] == 0
    assert outcome["cancelled_legs"] == 1
    assert outcome["live_after_cancel"] == 1
    # the live leg still owns its unfilled shares: no second sell may exist
    assert len(sell_orders(env)) == orders_before
    assert len(env.store.query(type="decision", limit=10000)) == decisions_before
    assert env.fake.get_positions()[0].quantity == pytest.approx(10.0)
    assert "NVDA" in env.execution.blocked_tickers
    assert env.manager.trades()[0]["state"] == "closing"

    # once the cancel succeeds, a retry sells exactly the reconciled position
    env.fake.fail_cancel = False
    env.manager.preempt("NVDA", reason="kill switch retry", priority="kill")
    assert env.fake.get_positions() == []
    assert env.manager.trades()[0]["state"] == "closed"
    assert not env.manager.entries_blocked()


def test_preempt_adopts_a_partial_entry_fill_cancelled_before_the_poll():
    env = make_env()
    result = open_trade(env, planned_entry_price=99.0)  # buy limit rests below market
    assert result["outcome"] == "accepted"
    assert env.manager.trades()[0]["state"] == "opening"
    env.fake.inject_partial_fill(result["client_order_id"], 5)  # dealt 5 of 10
    env.fake.set_price("NVDA", 101.0)
    preempted = env.manager.preempt("NVDA", reason="operator flatten",
                                    priority="flatten")
    outcome = preempted["outcomes"][0]
    assert outcome["quantity"] == pytest.approx(5.0)
    assert env.execution.leg_status(result["trade_id"], "entry")["filled_qty"] == \
        pytest.approx(5.0)
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["filled_quantity"] == pytest.approx(5.0)
    sells = sell_orders(env)
    assert len(sells) == 1 and sells[0].payload["quantity"] == pytest.approx(5.0)
    assert env.fake.get_positions() == []
    assert trade["exit_price"] == pytest.approx(101.0)
    assert trade["realized_pnl"] == pytest.approx(5.0)
    assert trade["realized_r"] == pytest.approx(5.0 / 7.5)
    assert not env.manager.entries_blocked()


def test_preempt_moo_exit_is_not_double_sold_by_the_next_watch():
    env = make_env(broker=ShortSellBroker(cash=100_000.0, prices={"NVDA": 100.0}))
    open_trade(env)
    env.clock.t = DAY.replace(hour=16, minute=30)  # outside the regular session
    env.portfolio.refresh()
    preempted = env.manager.preempt("NVDA", reason="after hours flatten",
                                    priority="flatten")
    assert preempted["outcomes"][0]["drained"] == ["queued_moo"]
    assert env.manager.trades()[0]["state"] == "closing"
    assert len(sell_orders(env)) == 1  # created MOO, not yet at the broker

    env.clock.t = (DAY + timedelta(days=1)).replace(hour=9, minute=45)
    env.portfolio.refresh()
    actions = env.manager.poll()["actions"]
    assert actions[0]["action"] == "closing" and actions[0]["pending"] is True
    assert len(sell_orders(env)) == 1  # the watcher authored nothing

    assert env.execution.submit_moo_exits() == ["filled"]
    assert env.fake.get_positions() == []
    assert env.fake.short_events == []
    assert len(sell_orders(env)) == 1

    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["exit_price"] == pytest.approx(100.0)
    assert trade["realized_pnl"] is not None and trade["realized_r"] is not None


def test_preempt_refuses_to_sell_when_the_position_is_unknown():
    env = make_env()
    open_trade(env)
    env.fake.fail_positions = True
    result = env.manager.preempt("NVDA", reason="operator flatten", priority="flatten")
    outcome = result["outcomes"][0]
    assert outcome["refused"] == "position_unavailable"
    assert outcome["quantity"] == 0
    assert sell_orders(env) == []
    assert env.execution._moo_queue == []
    assert "NVDA" in env.execution.blocked_tickers
    assert any("position unavailable" in alert for alert in env.alerts)
    assert env.manager.trades()[0]["state"] == "open"


def test_preempt_exit_records_exit_price_and_realized_r():
    env = make_env()
    open_trade(env)
    env.fake.set_price("NVDA", 103.0)
    env.portfolio.refresh()
    result = env.manager.preempt("NVDA", reason="risk close", priority="risk")
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["preempt_decision_id"] == result["outcomes"][0]["decision_id"]
    assert trade["exit_price"] == pytest.approx(103.0)
    assert trade["realized_pnl"] == pytest.approx(30.0)
    assert trade["realized_r"] == pytest.approx(30.0 / 15.0)
    assert len(sell_orders(env)) == 1


def test_preempt_decision_identity_and_flat_ticker_is_not_resold():
    for priority in ("flatten", "risk"):
        env = make_env()
        open_trade(env)
        assert env.manager.tracked_tickers() == ["NVDA"]
        result = env.manager.preempt("NVDA", reason=f"operator {priority}",
                                     priority=priority)
        outcome = result["outcomes"][0]
        decision = env.store.get(outcome["decision_id"])
        assert decision.type == "decision"
        assert decision.producer == "bracket_manager"
        assert decision.payload["trigger"]["kind"] == priority
        assert env.manager.trades()[0]["state"] == "closed"
        assert len(sell_orders(env)) == 1

        second = env.manager.preempt("NVDA", reason="again", priority=priority)
        assert second["outcomes"] == []
        assert len(sell_orders(env)) == 1
        assert env.fake.get_positions() == []


def test_preempt_adopts_broker_excess_when_the_ledger_is_fully_exited():
    env = make_env()
    result = open_trade(env, planned_entry_price=99.0)  # rests below market
    coid = result["client_order_id"]
    env.fake.fail_cancel = True
    env.fake.inject_partial_fill(coid, 4)
    env.clock.advance(2)
    env.manager.poll()  # adopts 4; the remainder cancel fails and stays live
    trade = env.manager.trades()[0]
    assert trade["state"] == "open"
    assert trade["filled_quantity"] == pytest.approx(4.0)
    env.execution.submit_leg(trade_id=trade["trade_id"], leg="time_exit",
                             ticker="NVDA", side="sell", quantity=4,
                             reference_price=100.0, reason="setup: ledger exit")
    assert env.fake.get_positions() == []
    env.fake.inject_partial_fill(coid, 2)  # late entry fill, not polled locally
    env.fake.fail_cancel = False
    env.clock.advance(2)
    preempted = env.manager.preempt("NVDA", reason="risk close", priority="risk")
    assert preempted["outcomes"][0]["quantity"] == pytest.approx(2.0)
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["filled_quantity"] == pytest.approx(6.0)
    assert env.fake.get_positions() == []
    assert sorted(o.payload["quantity"] for o in sell_orders(env)) == [2.0, 4.0]


def test_preempt_refuses_broker_excess_above_the_trade_quantity():
    env = make_env()
    open_trade(env, quantity=6)
    trade = env.manager.trades()[0]
    env.execution.submit_leg(trade_id=trade["trade_id"], leg="time_exit",
                             ticker="NVDA", side="sell", quantity=6,
                             reference_price=100.0, reason="setup: ledger exit")
    assert env.fake.get_positions() == []
    env.session.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=9,
                                          order_type="market",
                                          client_order_id="foreign-buy"))
    env.clock.advance(2)
    preempted = env.manager.preempt("NVDA", reason="risk close", priority="risk")
    assert preempted["outcomes"][0]["refused"] == "position_exceeds_trade"
    assert [o.payload["quantity"] for o in sell_orders(env)] == [6.0]
    assert "NVDA" in env.execution.blocked_tickers
    assert any("exceeds" in alert for alert in env.alerts)


def test_watcher_does_not_double_sell_an_open_trade_with_a_queued_exit():
    env = make_env()
    open_trade(env)
    assert env.manager.trades()[0]["state"] == "open"
    env.clock.t = DAY.replace(hour=16, minute=0)  # outside the regular session
    env.execution.author_exit("NVDA", 10, priority="flatten",
                              reason="operator flatten")
    env.execution.drain()  # queues a market-on-open sell
    assert env.manager.trades()[0]["state"] == "open"
    env.clock.t = (DAY + timedelta(days=1)).replace(hour=10, minute=0)
    env.clock.advance(2)
    env.portfolio.refresh()
    actions = env.manager.poll()["actions"]
    assert actions[0]["action"] == "exit_pending"
    assert [o.payload["quantity"] for o in sell_orders(env)] == [10.0]
    assert env.execution.submit_moo_exits() == ["filled"]
    assert env.fake.get_positions() == []
    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "closed"


# -- F1/F9: broker excess adoption, exit position safety -----------------------

def test_partial_entry_cancel_failure_adopts_remainder_fill_and_sells_it_all():
    env = make_env()
    result = open_trade(env, planned_entry_price=99.0)  # rests below market
    assert result["outcome"] == "accepted"
    coid = result["client_order_id"]
    env.fake.fail_cancel = True
    env.fake.inject_partial_fill(coid, 4)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "open"
    assert trade["filled_quantity"] == pytest.approx(4.0)
    assert env.execution.leg_status(trade["trade_id"], "entry")["state"] == \
        "partially_filled"
    assert any("partial entry remainder cancel failed" in alert for alert in env.alerts)

    env.fake.inject_partial_fill(coid, 5)  # remainder fills behind the manager
    env.fake.set_price("NVDA", 98.0)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    # the refused entry remainder is still live: the trade must not close
    # underneath it, or its late fill would land on an untracked trade
    assert trade["state"] == "closing"
    assert trade["filled_quantity"] == pytest.approx(9.0)
    assert env.fake.get_positions() == []
    sells = sell_orders(env)
    assert sum(o.payload["quantity"] for o in sells) == pytest.approx(9.0)
    assert sum(o.payload["quantity"] for o in sells) == pytest.approx(
        trade["filled_quantity"])

    env.fake.fail_cancel = False
    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "closed"
    assert not env.manager.entries_blocked()


def test_position_query_failure_during_exit_never_submits_a_sell():
    broker = FlakyBroker(cash=100_000.0, prices={"NVDA": 100.0})
    env = make_env(broker=broker)
    open_trade(env)
    trade = env.manager.trades()[0]
    env.manager._transition(trade["trade_id"], "closing", "test close posture")
    broker.fail_positions = True
    env.clock.advance(2)
    actions = env.manager.poll()["actions"]
    assert actions[0]["action"] == "position_unavailable"
    assert sell_orders(env) == []
    assert env.manager.trades()[0]["state"] == "closing"
    assert "NVDA" in env.execution.blocked_tickers
    assert env.manager.entries_blocked()
    assert any("position unavailable" in alert for alert in env.alerts)


# -- F2: preempt handles a resting entry ---------------------------------------

def test_preempt_cancels_a_resting_entry_and_the_trade_never_rearms():
    env = make_env()
    result = open_trade(env, planned_entry_price=99.0)
    assert result["outcome"] == "accepted"
    trade = env.manager.trades()[0]
    assert trade["state"] == "opening"
    preempted = env.manager.preempt("NVDA", reason="kill switch", priority="kill")
    trade = env.manager.trades()[0]
    assert trade["state"] == "cancelled"
    assert env.execution.leg_status(trade["trade_id"], "entry")["state"] == "cancelled"
    assert env.fake.get_positions() == []
    assert env.fake.get_open_orders() == []
    assert preempted["outcomes"][0]["trade_id"] == trade["trade_id"]

    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "cancelled"
    assert sell_orders(env) == []
    assert not env.manager.entries_blocked()
    assert open_trade(env)["outcome"] == "filled"


def test_kill_with_failed_entry_cancel_flattens_the_late_fill():
    env = make_env()
    env.fake.fail_cancel = True
    result = open_trade(env, planned_entry_price=99.0)  # marketable_limit rests below market
    assert result["outcome"] == "accepted"
    preempted = env.manager.preempt("NVDA", reason="kill switch", priority="kill")
    assert preempted["outcomes"][0]["quantity"] == 0
    trade = env.manager.trades()[0]
    assert trade["state"] == "opening"
    assert trade["force_exit"] == "kill switch"
    assert "NVDA" in env.execution.blocked_tickers
    assert any("resting entry" in a for a in env.alerts)

    env.fake.inject_partial_fill(result["client_order_id"], 5)
    env.clock.advance(2)
    env.manager.poll()  # opening -> open, then the forced exit sells the fill
    assert [o.payload["quantity"] for o in sell_orders(env)] == [5.0]
    assert env.fake.get_positions() == []
    # the refused entry remainder is still live: never close underneath it
    assert env.manager.trades()[0]["state"] == "closing"

    env.fake.fail_cancel = False
    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "closed"
    assert [o.payload["quantity"] for o in sell_orders(env)] == [5.0]
    assert not env.manager.entries_blocked()


def test_restart_keeps_the_forced_exit_and_flattens_the_late_fill():
    env = make_env()
    env.fake.fail_cancel = True
    result = open_trade(env, planned_entry_price=99.0)
    env.manager.preempt("NVDA", reason="kill switch", priority="kill")
    env.fake.inject_partial_fill(result["client_order_id"], 5)

    manager = BracketManager(env.store, env.session, env.execution, env.portfolio,
                             MarketCalendar(), env.config, now=env.clock,
                             alert=env.alerts.append)
    env.execution.recover()  # Runtime.start: order reconciliation runs first
    report = manager.recover()
    assert report["trades"]  # the trade is re-armed, not lost

    env.clock.advance(2)
    manager.poll()  # the watcher adopts the fill and honors force_exit
    assert env.fake.get_positions() == []
    assert [o.payload["quantity"] for o in sell_orders(env)] == [5.0]


# -- F3: never finish while a sell is live -------------------------------------

def test_finish_cancels_live_exit_legs_before_closing():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    trade_id = trade["trade_id"]
    env.manager._transition(trade_id, "closing", "test resting protection")
    env.execution.submit_leg(trade_id=trade_id, leg="stop", ticker="NVDA", side="sell",
                             quantity=10, reference_price=110.0, reason="test rest",
                             order_type="marketable_limit", limit_price=110.0)
    env.session.submit_order(OrderRequest(ticker="NVDA", side="sell", quantity=10,
                                          order_type="market", client_order_id="external-flat"))
    env.fake.fail_cancel = True
    env.clock.advance(2)
    actions = env.manager.poll()["actions"]
    assert actions[0]["action"] == "not_closing"
    assert env.manager.trades()[0]["state"] == "closing"
    assert "NVDA" in env.execution.blocked_tickers
    assert "NVDA" in env.manager._unresolved
    assert any("pending exits remain" in alert for alert in env.alerts)

    env.fake.fail_cancel = False
    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "closed"
    assert env.execution.leg_status(trade_id, "stop")["state"] == "cancelled"
    assert not env.manager.entries_blocked()


# -- F4: a lost exit response that actually filled keeps the P&L ----------------

def test_lost_exit_response_with_fill_recovers_pnl():
    env = make_env(broker=DropSellAfterFill(cash=100_000.0, prices={"NVDA": 100.0}))
    open_trade(env)
    env.fake.drop_sell = True
    env.fake.set_price("NVDA", 98.0)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "unknown"
    assert env.fake.get_positions() == []

    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["exit_price"] == pytest.approx(98.0)
    assert trade["realized_pnl"] == pytest.approx(-20.0)
    assert trade["realized_r"] == pytest.approx(-20.0 / 15.0)
    assert not env.manager.entries_blocked()


# -- F5: an opening trade with no intent reaches a terminal state --------------

def test_recovery_cancels_an_opening_trade_with_no_entry_intent():
    env = make_env()
    trade_id = "deadbeefcafebabe0000000000000001"
    env.store.append("trade", {
        "trade_id": trade_id, "ticker": "NVDA", "side": "buy", "state": "opening",
        "forecast_id": "f1", "entry_quantity": 10.0, "filled_quantity": 0.0,
        "planned_stop": 98.5, "planned_target": 102.25, "horizon_bars": 4,
        "deadline": to_utc_iso(env.clock.t + timedelta(minutes=60)),
        "session_date": "2026-11-16", "protection_mode": "managed",
        "trigger_basis": "unknown", "sl_bp": 150.0, "tp_bp": 225.0,
    }, producer="test", subject=trade_id, recorded_at=env.clock.t)
    first = env.manager.recover()
    assert env.manager.trades()[0]["state"] == "cancelled"
    assert any(t["trade_id"] == trade_id and t["action"] == "cancelled"
               for t in first["trades"])
    env.manager.recover()
    assert env.manager.trades()[0]["state"] == "cancelled"
    assert not env.manager.entries_blocked()


# -- F6: an error trade with a flat position can close -------------------------

def test_error_trade_with_flat_position_closes():
    env = make_env(broker=RejectSells(cash=100_000.0, prices={"NVDA": 100.0}))
    open_trade(env)
    env.fake.reject_sells = True
    env.fake.set_price("NVDA", 98.0)
    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "error"

    env.fake.reject_sells = False
    env.session.submit_order(OrderRequest(ticker="NVDA", side="sell", quantity=10,
                                          order_type="market", client_order_id="manual-flat"))
    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "closed"
    assert env.manager.recover()["unresolved"] == []


# -- F7: exit P&L is quantity-weighted across filled legs ----------------------

def test_exit_pnl_is_quantity_weighted_across_filled_legs():
    env = make_env(broker=HalfSellBroker(cash=100_000.0, prices={"NVDA": 100.0}))
    open_trade(env)
    env.fake.set_price("NVDA", 98.0)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert env.execution.leg_status(trade["trade_id"], "stop")["filled_qty"] == \
        pytest.approx(5.0)
    assert env.fake.get_positions()[0].quantity == pytest.approx(5.0)

    env.fake.set_price("NVDA", 97.0)
    env.clock.advance(120)  # past partial_fill_grace_seconds
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert env.fake.get_positions() == []
    # 5 @ 98 and 5 @ 97 from an entry at 100 => weighted exit 97.5, P&L -25
    assert trade["exit_price"] == pytest.approx(97.5)
    assert trade["realized_pnl"] == pytest.approx(-25.0)
    assert trade["actual_risk_usd"] == pytest.approx(15.0)
    assert trade["realized_r"] == pytest.approx(-25.0 / trade["actual_risk_usd"])


# -- F8: one live trade per ticker ---------------------------------------------

def test_second_open_trade_on_the_same_ticker_is_refused():
    env = make_env()
    assert open_trade(env)["outcome"] == "filled"
    assert open_trade(env)["outcome"] == "open_bracket_exists"


def test_finish_does_not_release_a_ticker_with_another_nonterminal_trade():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    other = {**trade, "trade_id": "legacy-same-ticker"}
    env.store.append("trade", other, producer="test", subject="legacy-same-ticker",
                     recorded_at=env.clock.t)
    env.execution.block_ticker("NVDA", "test block")
    env.manager._unresolved.add("NVDA")

    env.manager._finish(trade["trade_id"], "test finish")
    assert env.manager._current_state(trade["trade_id"]) == "closed"
    assert "NVDA" in env.execution.blocked_tickers
    assert "NVDA" in env.manager._unresolved
    assert env.manager.entries_blocked()


# -- F10/F11: decision linkage and outside-session deferral --------------------

def test_trade_records_the_entry_leg_decision():
    env = make_env()
    result = open_trade(env)
    trade = env.manager.trades()[0]
    assert trade["decision_id"] == result["decision_id"]
    decision = env.store.get(result["decision_id"])
    assert decision is not None and decision.type == "decision"
    assert decision.payload["trigger"]["trade_id"] == trade["trade_id"]
    assert decision.payload["trigger"]["leg"] == "entry"


def test_exits_defer_outside_the_session_and_flatten_inside_it():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    env.manager._mark_unknown(trade["trade_id"], "simulated crash window")
    env.clock.t = (DAY + timedelta(days=1)).replace(hour=8, minute=0)
    report = env.manager.recover()
    assert report["trades"][0]["action"] == "exit_deferred_outside_session"
    assert sell_orders(env) == []
    assert any("deferred outside the regular session" in alert for alert in env.alerts)
    assert env.manager.entries_blocked()

    env.clock.t = (DAY + timedelta(days=1)).replace(hour=9, minute=35)
    env.manager.recover()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert env.fake.get_positions() == []
    assert len(sell_orders(env)) == 1


# -- unpinned guards -------------------------------------------------------------

def test_exit_quantity_is_capped_to_the_reconciled_position():
    env = make_env()
    open_trade(env)
    env.session.submit_order(OrderRequest(ticker="NVDA", side="sell", quantity=6,
                                          order_type="market", client_order_id="external-1"))
    env.fake.set_price("NVDA", 98.0)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    sells = sell_orders(env)
    assert len(sells) == 1
    assert sells[0].payload["quantity"] == pytest.approx(4.0)
    assert env.fake.get_positions() == []


def test_stop_is_checked_before_target_on_the_same_quote():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    env.manager._save(trade["trade_id"], actual_stop=101.0, actual_target=99.0)
    env.fake.set_price("NVDA", 100.0)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["exit_reason"] == "stop level"
    assert len(sell_orders(env)) == 1


def test_fees_are_subtracted_from_realized_pnl():
    env = make_env(broker=FlakyBroker(cash=100_000.0, prices={"NVDA": 100.0},
                                      fee_per_order=1.5))
    open_trade(env)
    env.fake.set_price("NVDA", 102.5)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["fees"] == pytest.approx(3.0)
    assert trade["realized_pnl"] == pytest.approx(25.0 - 3.0)


def test_leg_attempts_get_distinct_client_order_ids_and_intents():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    trade_id = trade["trade_id"]
    first = env.execution.submit_leg(trade_id=trade_id, leg="time_exit", ticker="NVDA",
                                     side="sell", quantity=1, reference_price=100.0,
                                     reason="attempt one", order_type="market")
    second = env.execution.submit_leg(trade_id=trade_id, leg="time_exit", ticker="NVDA",
                                      side="sell", quantity=1, reference_price=100.0,
                                      reason="attempt two", order_type="market")
    assert (first["attempt"], second["attempt"]) == (1, 2)
    assert first["client_order_id"] != second["client_order_id"]
    assert first["client_order_id"] == derive_leg_client_order_id(trade_id, "time_exit", 1)
    assert second["client_order_id"] == derive_leg_client_order_id(trade_id, "time_exit", 2)
    intents = [r for r in env.store.query(type="order_intent", limit=10000)
               if r.payload.get("trade_id") == trade_id
               and r.payload.get("leg") == "time_exit"]
    assert len({r.payload["client_order_id"] for r in intents}) == 2


def test_finish_unblocks_the_ticker_when_the_position_is_flat():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    env.session.submit_order(OrderRequest(ticker="NVDA", side="sell", quantity=10,
                                          order_type="market", client_order_id="external-2"))
    env.execution.block_ticker("NVDA", "test block")
    env.manager._unresolved.add("NVDA")
    env.manager._finish(trade["trade_id"], "test finish")
    assert env.manager._current_state(trade["trade_id"]) == "closed"
    assert "NVDA" not in env.execution.blocked_tickers
    assert "NVDA" not in env.manager._unresolved
    assert not env.manager.entries_blocked()


def test_entry_marketable_limit_price_applies_the_slippage_cap():
    env = make_env(config=base_config(probability__execution__max_entry_slip_bp=25))
    result = open_trade(env, planned_entry_price=100.0)
    order = env.store.latest("order", subject=result["client_order_id"]).payload
    assert order["order_type"] == "marketable_limit"
    assert order["limit_price"] == pytest.approx(100.25)
    intent = env.store.latest("order_intent", subject=result["client_order_id"]).payload
    assert intent["limit_price"] == pytest.approx(100.25)


def test_error_trade_with_position_rearms_and_manages():
    env = make_env(broker=RejectSells(cash=100_000.0, prices={"NVDA": 100.0}))
    open_trade(env)
    env.fake.reject_sells = True
    env.fake.set_price("NVDA", 98.0)
    env.clock.advance(2)
    env.manager.poll()
    assert env.manager.trades()[0]["state"] == "error"

    env.fake.reject_sells = False
    env.fake.set_price("NVDA", 97.0)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["exit_reason"] == "stop level"
    assert env.fake.get_positions() == []
    assert len(sell_orders(env)) == 2  # rejected attempt + filled retry


def test_partial_exit_fill_is_never_double_sold():
    env = make_env(broker=HalfSellBroker(cash=100_000.0, prices={"NVDA": 100.0}))
    open_trade(env)
    env.fake.set_price("NVDA", 98.0)
    env.clock.advance(2)
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert env.execution.leg_status(trade["trade_id"], "stop")["filled_qty"] == \
        pytest.approx(5.0)

    env.clock.advance(120)  # cancel the resting remainder after the grace
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert sorted(o.payload["quantity"] for o in sell_orders(env)) == [5, 10]
    assert trade["state"] == "closed"
    assert env.fake.get_positions() == []


def test_partially_filled_exit_leg_is_live_and_not_double_sold():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    trade_id = trade["trade_id"]
    env.manager._transition(trade_id, "closing", "test resting protection")
    result = env.execution.submit_leg(trade_id=trade_id, leg="stop", ticker="NVDA",
                                      side="sell", quantity=10, reference_price=110.0,
                                      reason="test rest", order_type="marketable_limit",
                                      limit_price=110.0)
    env.fake.inject_partial_fill(result["client_order_id"], 5)
    env.clock.advance(2)  # still inside the partial-fill grace
    actions = env.manager.poll()["actions"]
    assert actions[0]["action"] == "closing"
    assert actions[0]["legs"] == ["stop"]
    assert len(sell_orders(env)) == 1
    assert env.fake.get_positions()[0].quantity == pytest.approx(5.0)


def test_session_close_buffer_forces_a_time_exit():
    env = make_env()
    env.clock.t = DAY.replace(hour=14, minute=50)
    assert open_trade(env)["outcome"] == "filled"
    env.clock.t = DAY.replace(hour=15, minute=56)  # inside the final 5m buffer
    env.manager.poll()
    trade = env.manager.trades()[0]
    assert trade["state"] == "closed"
    assert trade["exit_reason"] == "session close buffer"
    assert len(sell_orders(env)) == 1


def test_submit_leg_decision_trigger_records_trade_and_leg():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    result = env.execution.submit_leg(trade_id=trade["trade_id"], leg="time_exit",
                                      ticker="NVDA", side="sell", quantity=1,
                                      reference_price=100.0, reason="audit")
    decision = env.store.get(result["decision_id"])
    assert decision.type == "decision"
    assert decision.payload["trigger"]["trade_id"] == trade["trade_id"]
    assert decision.payload["trigger"]["leg"] == "time_exit"


def test_actual_levels_derive_from_the_fill_not_the_planned_price():
    env = make_env()
    result = open_trade(env, planned_entry_price=100.2)
    assert result["outcome"] == "filled"
    trade = env.manager.trades()[0]
    assert trade["entry_price"] == pytest.approx(100.0)
    assert trade["planned_stop"] == pytest.approx(100.2 * (1 - 150 / 10_000))
    assert trade["actual_stop"] == pytest.approx(100.0 * (1 - 150 / 10_000))
    assert trade["actual_target"] == pytest.approx(100.0 * (1 + 225 / 10_000))


def test_mark_unknown_blocks_the_ticker():
    env = make_env()
    open_trade(env)
    trade = env.manager.trades()[0]
    calls = []
    original = env.execution.block_ticker

    def record(ticker, reason=""):
        calls.append((ticker, reason))
        original(ticker, reason)

    env.execution.block_ticker = record
    env.manager._mark_unknown(trade["trade_id"], "test unknown")
    assert calls and calls[0][0] == "NVDA"
    assert "NVDA" in env.execution.blocked_tickers
    assert env.manager.entries_blocked()


def test_broker_position_above_the_trade_quantity_is_never_sold():
    env = make_env()
    open_trade(env, quantity=6)
    trade = env.manager.trades()[0]
    assert trade["filled_quantity"] == pytest.approx(6.0)
    # shares the trade cannot attribute (only possible via a shared or foreign
    # position) must never be sold by this bracket
    env.session.submit_order(OrderRequest(ticker="NVDA", side="buy", quantity=3,
                                          order_type="market",
                                          client_order_id="foreign-buy"))
    assert env.fake.get_positions()[0].quantity == pytest.approx(9.0)
    env.fake.set_price("NVDA", 98.0)
    env.clock.advance(2)
    actions = env.manager.poll()["actions"]
    assert actions[0]["action"] == "position_unreconciled"
    assert sell_orders(env) == []
    assert env.manager.trades()[0]["state"] == "open"
    assert "NVDA" in env.execution.blocked_tickers
    assert any("exceeds" in alert for alert in env.alerts)
