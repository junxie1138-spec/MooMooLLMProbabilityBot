"""S2 capability-probe v2 tests: cleanup race, tool-surface degradation, and
the gate-11 managed-watcher metrics."""

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from moomoo_bot.broker import (
    BrokerError,
    BrokerSession,
    FakeBroker,
    MCPClient,
    RateLimiter,
)

SCRIPT_PATH = Path(os.environ.get(
    "PROBE_GATES_V2_PATH",
    str(Path(__file__).resolve().parents[1] / "scripts" / "probe_gates_v2.py")))


def _load_probe():
    spec = importlib.util.spec_from_file_location("probe_gates_v2", SCRIPT_PATH)
    probe = importlib.util.module_from_spec(spec)
    sys.modules["probe_gates_v2"] = probe  # dataclasses resolves annotations via sys.modules
    spec.loader.exec_module(probe)
    return probe


class _Cfg:
    def __init__(self, **values):
        self._values = values

    def get(self, key, default=None):
        return self._values.get(key, default)


def _cfg(max_brackets=3, quote_calls_per_30s=30):
    return _Cfg(**{
        "probability.sizing.max_open_brackets": max_brackets,
        "broker.rate_limits.quote_calls_per_30s": quote_calls_per_30s,
    })


def _session(fake):
    rl = RateLimiter({"order": (1000, 30.0), "quote": (1000, 30.0)})
    s = BrokerSession(fake, rate_limiter=rl, sleep=lambda _: None)
    s.connect()
    return s


def _fake(**kw):
    fake = FakeBroker(supports_fractional=True, reports_fees=True, fee_per_order=0.0, **kw)
    fake._mcp = SimpleNamespace(list_tools=lambda: [])
    return fake


def _run(probe, session, cfg):
    """Tolerate the pre-fix 2-tuple so the regression copy fails on behaviour."""
    out = probe.run_gates(session, cfg)
    metrics = out[2] if len(out) > 2 else {}
    return out[0], out[1], metrics


def test_run_gates_covers_all_fourteen_and_cleans_up(monkeypatch, tmp_path):
    probe = _load_probe()
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    fake = _fake()
    s = _session(fake)

    results, notes, metrics = _run(probe, s, _cfg())

    assert len(results) == 14
    assert [r.gate for r in results] == list(range(1, 15))
    assert s.get_open_orders() == []
    assert fake.get_positions() == []
    assert metrics["quote"]["measured"] is True
    assert "p95_ms" in metrics["quote"]

    monkeypatch.setattr(probe, "DOCS", tmp_path)
    probe.write_findings(results, notes, metrics)
    text = (tmp_path / "gate-findings-v2.md").read_text(encoding="utf-8")
    assert "Crash exposure (applies to every gate)" in text
    assert "Required rate for a 1-second loop" in text
    assert "Configured wrapper limiter" in text
    assert "Order-count semantics" in text


class _FillThenCancelSucceeds(FakeBroker):
    """A fill races the cancel, yet the broker still acknowledges the cancel.

    This is the cleanup-race failure mode: the cancel call succeeds, so a probe
    that trusts it would leave the filled shares and never flatten them.
    """

    def _fill_and_cancel(self, order):
        if order["state"] in ("submitted", "accepted"):
            self._fill(order, self._prices[order["req"].ticker])
        order["state"] = "cancelled"
        return self._status(order)

    def cancel_order_by_broker_id(self, broker_order_id):
        return self._fill_and_cancel(self._get_by_broker_id(broker_order_id))

    def cancel_order(self, client_order_id):
        return self._fill_and_cancel(self._get(client_order_id))


def test_cleanup_race_flattens_fill_and_is_not_silent(monkeypatch):
    probe = _load_probe()
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    fake = _FillThenCancelSucceeds(supports_fractional=True, reports_fees=True,
                                   fee_per_order=0.0)
    fake._mcp = SimpleNamespace(list_tools=lambda: [])
    s = _session(fake)

    results, notes, _metrics = _run(probe, s, _cfg())

    assert len(results) == 14
    assert fake.get_positions() == []  # every raced fill was sold by the flatten
    assert s.get_open_orders() == []
    assert any("filled" in note or "dealt" in note for note in notes)


class _FillButCancelFails(FakeBroker):
    """The leg fills and the cancel call itself fails: the status read says
    'filled', which is terminal, so cleanup must report the dealt/flattened
    branch — never 'remainder left open'."""

    def _fill_and_fail(self, order):
        if order["state"] in ("submitted", "accepted"):
            self._fill(order, self._prices[order["req"].ticker])
        raise BrokerError(f"cancel failed (state={order['state']})")

    def cancel_order_by_broker_id(self, broker_order_id):
        return self._fill_and_fail(self._get_by_broker_id(broker_order_id))

    def cancel_order(self, client_order_id):
        return self._fill_and_fail(self._get(client_order_id))


def test_cleanup_reports_a_filled_leg_as_dealt_not_still_open(monkeypatch):
    probe = _load_probe()
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    fake = _FillButCancelFails(supports_fractional=True, reports_fees=True,
                               fee_per_order=0.0)
    fake._mcp = SimpleNamespace(list_tools=lambda: [])
    s = _session(fake)

    results, notes, _metrics = _run(probe, s, _cfg())

    assert len(results) == 14
    assert not any("remainder left open" in note for note in notes)
    assert any("dealt" in note for note in notes)
    assert fake.get_positions() == []
    assert s.get_open_orders() == []


class _FillOnReconnect(FakeBroker):
    """Tracked legs fill while the process is down: after the transport restart
    the open-order snapshot no longer lists them, but order history still can."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._connects = 0

    def connect(self):
        super().connect()
        if self._connects:
            for order in list(self._orders.values()):
                if order["state"] in ("submitted", "accepted"):
                    self._fill(order, self._prices[order["req"].ticker])
        self._connects += 1


def test_gate14_recovers_a_leg_that_filled_during_the_restart(monkeypatch):
    probe = _load_probe()
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    fake = _FillOnReconnect(supports_fractional=True, reports_fees=True,
                            fee_per_order=0.0)
    fake._mcp = SimpleNamespace(list_tools=lambda: [])
    s = _session(fake)

    results, _notes, _metrics = _run(probe, s, _cfg())
    by_gate = {r.gate: r for r in results}

    assert by_gate[14].status == "pass", by_gate[14].detail
    assert "recovered after a transport restart" in by_gate[14].detail
    # the fill that happened while down was still flattened by cleanup
    assert fake.get_positions() == []


def test_gate10_without_reported_fees_stays_pending(monkeypatch):
    probe = _load_probe()
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    fake = FakeBroker(supports_fractional=True, reports_fees=False)
    fake._mcp = SimpleNamespace(list_tools=lambda: [])
    s = _session(fake)

    results, _notes, _metrics = _run(probe, s, _cfg())
    gate10 = {r.gate: r for r in results}[10]

    assert gate10.status == "pending"
    assert "fees=None" in gate10.detail
    assert "partial-fill rules were not probed" in gate10.detail


def test_tools_list_failure_leaves_schema_gates_pending(monkeypatch):
    probe = _load_probe()
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)

    def boom():
        raise BrokerError("tools/list failed: boom")

    fake = _fake()
    fake._mcp = SimpleNamespace(list_tools=boom)
    s = _session(fake)

    results, notes, _metrics = _run(probe, s, _cfg())
    by_gate = {r.gate: r for r in results}

    for gate in (1, 2, 3, 6, 9):
        assert by_gate[gate].status == "pending"
        assert "tool surface unavailable (tools/list failed)" in by_gate[gate].detail
    assert any("tool surface unavailable (tools/list failed)" in n for n in notes)
    assert fake.get_positions() == []


def test_mcp_list_tools_reads_the_advertised_surface():
    client = MCPClient("https://example.invalid/mcp", "token")
    client._session_id, client._initialized = "session", True
    client._post = lambda payload: (None, {"jsonrpc": "2.0", "id": 1, "result": {
        "tools": [{"name": "sim_trade_input_order",
                   "inputSchema": {"properties": {"client_order_id": {"type": "string"}}}}]}})

    tools = client.list_tools()

    assert [tool["name"] for tool in tools] == ["sim_trade_input_order"]
