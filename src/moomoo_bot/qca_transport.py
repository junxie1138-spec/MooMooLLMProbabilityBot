"""Live QCA transport (S17): one fresh cloud session per dispatched turn.

The bearer token stays inside the HTTP layer; contexts, results and logs never
see it. Each turn is a new session so prior turns cannot pollute the answer and
input size stays bounded. QCA reports credits per session; the shared ledger
keeps counting estimated tokens for the existing budgets.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from typing import Any

from .clock import now_utc
from .config import ConfigSnapshot
from .interpret import AgentError, estimate_tokens

API_BASE = "https://api.qoder.com/api/v1/cloud"
_FAILED_STATUSES = {"failed", "error", "canceled", "cancelled", "terminated"}
_HttpJson = Callable[[str, str, dict[str, Any] | None, float], dict[str, Any]]


def _json_object(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise AgentError("agent returned no JSON object")
        text = text[start:end + 1]
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AgentError(f"agent returned invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise AgentError("agent returned non-object JSON")
    return value


def _item(body: Any) -> dict[str, Any]:
    if isinstance(body, dict) and isinstance(body.get("item"), dict):
        return body["item"]
    return body if isinstance(body, dict) else {}


class QcaTransport:
    def __init__(self, config: ConfigSnapshot, api_key: str, *, base_url: str = API_BASE,
                 request: _HttpJson | None = None, poll_seconds: float = 2.0,
                 now: Callable[[], datetime] = now_utc):
        if not api_key:
            raise AgentError("qoder_cloud.api_key is empty")
        self._config = config
        self._key = api_key
        self._base = base_url.rstrip("/")
        self._request = request or self._http
        self._poll = poll_seconds
        self._now = now

    # -- AgentTransport ---------------------------------------------------------

    def dispatch(self, role: str, task: str, context: dict[str, Any],
                 timeout: float) -> tuple[dict[str, Any], int]:
        agent_id = self._config.get(f"agents.{role}.agent_id")
        environment = self._config.get("agents.environment_id")
        if not agent_id or not environment:
            raise AgentError(f"agents.{role}.agent_id / agents.environment_id unset")
        deadline = time.monotonic() + timeout
        created = self._request("POST", "/sessions", {
            "agent": self._agent_ref(role, agent_id),
            "environment_id": environment,
            "title": f"moomoo-bot {role} {self._now().isoformat(timespec='seconds')}",
            "metadata": {"role": role, "pipeline": "moomoo-paper-trading"},
        }, min(60.0, timeout))
        session_id = _item(created).get("id")
        if not session_id:
            raise AgentError("QCA session creation returned no id")
        message = (f"Task: {task}\n\nContext JSON:\n"
                   f"{json.dumps(context, separators=(',', ':'), default=str)}\n\n"
                   "Return only the JSON contract.")
        self._request("POST", f"/sessions/{session_id}/events", {
            "events": [{"type": "user.message",
                        "content": [{"type": "text", "text": message}]}],
        }, min(60.0, timeout))
        text = self._wait(session_id, deadline, timeout)
        return _json_object(text), max(1, estimate_tokens(message) + estimate_tokens(text))

    # -- session helpers ---------------------------------------------------------

    def _agent_ref(self, role: str, agent_id: str) -> dict[str, Any]:
        ref: dict[str, Any] = {"type": "agent", "id": agent_id}
        version = self._config.get(f"agents.{role}.agent_version")
        if version:
            ref["version"] = int(version)
        return ref

    def _wait(self, session_id: str, deadline: float, timeout: float) -> str:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentError(f"QCA {session_id} timed out after {timeout}s")
            doc = _item(self._request("GET", f"/sessions/{session_id}", None,
                                      min(30.0, remaining)))
            status = str(doc.get("status", "")).lower()
            if status in _FAILED_STATUSES:
                raise AgentError(f"QCA {session_id} {status}")
            if status == "idle":
                text = self._agent_text(session_id, min(30.0, remaining))
                if text is not None:
                    return text
            time.sleep(min(self._poll, max(0.0, deadline - time.monotonic())))

    def _agent_text(self, session_id: str, timeout: float) -> str | None:
        body = self._request(
            "GET", f"/sessions/{session_id}/events?order=desc&limit=20", None, timeout)
        items = (body.get("items") or body.get("data") or []) if isinstance(body, dict) else body
        for item in items if isinstance(items, list) else []:
            if item.get("type") != "agent.message":
                continue
            content = (item.get("payload") or item).get("content") or []
            text = "".join(block.get("text") or "" for block in content
                           if isinstance(block, dict) and block.get("type") == "text")
            if text.strip():
                return text
        return None

    # -- HTTP --------------------------------------------------------------------

    def _http(self, method: str, path: str, payload: dict[str, Any] | None,
              timeout: float) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self._base + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self._key}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            raise AgentError(f"QCA HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AgentError(f"QCA request failed: {exc}") from exc
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            raise AgentError("QCA returned invalid JSON") from exc
