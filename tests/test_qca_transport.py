"""Live QCA transport: session pinning, bounded polling, JSON parsing."""

import pytest

from moomoo_bot.config import ConfigSnapshot
from moomoo_bot.interpret import AgentError
from moomoo_bot.qca_transport import QcaTransport


class FakeQca:
    def __init__(self, text='{"ok": true}', statuses=None):
        self.calls = []
        self.text = text
        self.statuses = list(statuses or ["running", "idle"])
        self.message = None

    def __call__(self, method, path, payload, timeout):
        self.calls.append((method, path, payload))
        if method == "POST" and path == "/sessions":
            return {"item": {"id": "sess_test"}}
        if method == "POST" and path == "/sessions/sess_test/events":
            self.message = payload["events"][0]["content"][0]["text"]
            return {}
        if method == "GET" and path == "/sessions/sess_test":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return {"item": {"status": status}}
        if method == "GET" and path.startswith("/sessions/sess_test/events"):
            return {"data": [
                {"type": "user.message", "content": [
                    {"type": "text", "text": '{"not": "the answer"}'}]},
                {"type": "agent.message", "content": [
                    {"type": "text", "text": self.text}]},
            ]}
        raise AssertionError(f"unexpected request {method} {path}")


def make_config():
    return ConfigSnapshot({
        "agents": {
            "environment_id": "env_test",
            "critic": {"agent_id": "agent_test", "agent_version": 2},
        },
    })


def test_dispatch_pins_agent_and_parses_fenced_json():
    fake = FakeQca(text='```json\n{"ok": true}\n```')
    transport = QcaTransport(make_config(), "secret", request=fake, poll_seconds=0)

    result, tokens = transport.dispatch("critic", "critique", {"ticker": "NVDA"}, 5)

    assert result == {"ok": True}
    assert tokens > 0
    created = fake.calls[0][2]
    assert created["environment_id"] == "env_test"
    assert created["agent"] == {"type": "agent", "id": "agent_test", "version": 2}
    assert "Task: critique" in fake.message
    assert '"ticker":"NVDA"' in fake.message


def test_failed_session_raises():
    fake = FakeQca(statuses=["failed"])
    transport = QcaTransport(make_config(), "secret", request=fake, poll_seconds=0)

    with pytest.raises(AgentError, match="failed"):
        transport.dispatch("critic", "critique", {}, 5)
