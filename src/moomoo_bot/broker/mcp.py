"""Minimal MCP (JSON-RPC 2.0) client for the moomoo OpenAPI MCP server.

The moomoo connector is a remote MCP server. Qoder's MCP proxy sits in front of
it, authenticates callers with the Qoder API key, and owns the moomoo OAuth
session — so there is no OpenD daemon and no local socket in this path.

Transport failures map onto the broker's fault model: unreachable endpoint ⇒
NotConnectedError (supervised reconnect applies), operator consent pending ⇒
MCPAuthRequired (a stop condition, not a transient fault).
"""

from __future__ import annotations

import itertools
import json
import logging
import urllib.error
import urllib.request

from .types import BrokerError, NotConnectedError

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-03-26"


class MCPAuthRequired(BrokerError):
    """The moomoo connection needs a one-time operator OAuth consent."""

    def __init__(self, message: str, url: str | None = None):
        super().__init__(message)
        self.url = url


class MCPClient:
    def __init__(self, url: str, token: str, *, timeout: float = 30.0):
        if not url:
            raise BrokerError("MCP endpoint URL is unset")
        if not token:
            raise BrokerError("MCP bearer token is unset")
        self.url = url
        self._token = token
        self._timeout = timeout
        self._session_id: str | None = None
        self._ids = itertools.count(1)
        self._initialized = False

    # -- lifecycle ----------------------------------------------------------

    def initialize(self) -> None:
        payload = {
            "jsonrpc": "2.0", "id": next(self._ids), "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "moomoo-bot", "version": "0.1.0"},
            },
        }
        session_id, _ = self._post(payload)
        if not session_id:
            raise BrokerError("MCP initialize returned no Mcp-Session-Id")
        self._session_id = session_id
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True

    def close(self) -> None:
        self._session_id = None
        self._initialized = False

    def is_connected(self) -> bool:
        return self._initialized and self._session_id is not None

    # -- calls ---------------------------------------------------------------

    def list_tools(self) -> list[dict]:
        """Tool surface advertised by the server (used by the S2 capability
        probe to answer schema-level gate questions)."""
        if not self.is_connected():
            self.initialize()
        payload = {"jsonrpc": "2.0", "id": next(self._ids),
                   "method": "tools/list", "params": {}}
        _, out = self._post(payload)
        if out is None or "error" in out:
            raise BrokerError(f"tools/list failed: {out}")
        return (out.get("result") or {}).get("tools") or []

    def call(self, name: str, arguments: dict | None = None) -> dict:
        if not self.is_connected():
            self.initialize()
        payload = {
            "jsonrpc": "2.0", "id": next(self._ids), "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        try:
            _, out = self._post(payload)
        except BrokerError as exc:
            # A lost MCP session fails before the tool runs, so re-initializing
            # and retrying once cannot duplicate an order placement.
            if "session" not in str(exc).lower():
                raise
            log.warning("MCP session lost (%s) — re-initializing", exc)
            self.initialize()
            _, out = self._post(payload)
        if out is None:
            raise BrokerError(f"{name}: empty MCP response")
        if "error" in out:
            raise BrokerError(f"{name}: {out['error'].get('message', out['error'])}")
        result = out.get("result") or {}
        text = "".join(part.get("text", "") for part in result.get("content") or []
                       if part.get("type") == "text")
        if result.get("isError"):
            raise BrokerError(f"{name}: {text[:300] or 'tool error'}")
        if not text:
            raise BrokerError(f"{name}: MCP response carried no content")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise BrokerError(f"{name}: non-JSON tool response {text[:200]!r}") from exc

    # -- HTTP ----------------------------------------------------------------

    def _post(self, payload: dict) -> tuple[str | None, dict | None]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self._token}",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read()
                session_id = resp.headers.get("Mcp-Session-Id")
                content_type = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            self._raise_http(exc.code, exc.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NotConnectedError(f"MCP endpoint unreachable: {exc}") from exc
        if not raw:
            return session_id, None
        text = raw.decode("utf-8")
        if content_type.startswith("text/event-stream"):
            events = [line[5:].strip() for line in text.splitlines()
                      if line.startswith("data:")]
            if not events:
                raise BrokerError("MCP returned an empty event stream")
            text = events[-1]
        return session_id, json.loads(text)

    def _raise_http(self, code: int, body: str) -> None:
        if code == 401:
            raise BrokerError("MCP token rejected (401) — check qoder_cloud.api_key")
        if code == 409:
            try:
                detail = json.loads(body)
            except json.JSONDecodeError:
                detail = {}
            if detail.get("error") == "connection_authorization_required":
                url = (detail.get("action") or {}).get("url")
                raise MCPAuthRequired(
                    "moomoo MCP connection requires operator authorization"
                    + (f": {url}" if url else ""), url)
            raise BrokerError(f"MCP conflict (409): {body[:300]}")
        raise BrokerError(f"MCP HTTP {code}: {body[:300]}")
