"""A small MCP client for a remote server that is asked one question at a time (the ProofAgent guard).

The assistant's own tools are reached through :class:`~voiceshop.mcp_client.client.MCPToolClient`: one long-lived
session, opened at start-up, which suits a server the assistant starts itself. A remote guard that every turn depends
on is different in three ways, and this client is built for them:

* A request must never take the connection down with it. Here every ``tools/call`` is one HTTP POST, and a failed one
  fails alone, with a reason.
* A rate limit (HTTP 429) is answered by waiting as long as the server asks and asking again, up to four times and
  ten seconds in all for one request. A server that asks for longer than that is not asked again early, which
  would only spend the allowance: the request fails with the reason, and a spoken turn is not left hanging.
* A session the server no longer knows (it answers 404, or 400 for a missing session id) is opened again, once, and
  the call is repeated.

It speaks MCP over streamable HTTP as the specification describes it: ``initialize``, ``notifications/initialized``,
``tools/list``, ``tools/call``. A reply may be plain JSON or a server-sent event, and the server may or may not hand out
a session id; a server that answers without the handshake is used without it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from voiceshop import __version__

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
SESSION_HEADER = "mcp-session-id"
MAX_PARALLEL = 2                 # requests in flight at once: a turn's tool checks come in small bursts


class RemoteMCPError(RuntimeError):
    """The server could not be reached, refused, or answered something that is not a result."""


@dataclass(frozen=True)
class RemoteTool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)


def _short(text: object, limit: int = 200) -> str:
    return " ".join(str(text or "").split())[:limit]


def _wait_asked(response: httpx.Response) -> float | None:
    try:
        return float(response.headers.get("retry-after", ""))
    except ValueError:
        return None


class RemoteMCP:
    def __init__(self, url: str, *, headers: dict[str, str] | None = None, timeout_s: float = 8.0,
                 transport: httpx.AsyncBaseTransport | None = None, max_waits: int = 4, wait_budget_s: float = 10.0) -> None:
        self.url = url
        self.timeout_s = timeout_s
        self.max_waits, self.wait_budget_s = max_waits, wait_budget_s
        self.rate_limited, self.waited_s = 0, 0.0      # how often the server asked to slow down, and how long that took
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=min(5.0, timeout_s)), transport=transport,
                                       headers={"Accept": "application/json, text/event-stream", **(headers or {})})
        self._gate: asyncio.Semaphore | None = None
        self._session_id: str | None = None
        self._protocol: str | None = None
        self._next_id = 0
        self.server_info: dict[str, Any] = {}
        self.handshake: str = "not tried"          # "done", or why the server is used without one
        self.tools: dict[str, RemoteTool] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ wire
    async def _post(self, payload: dict[str, Any]) -> httpx.Response:
        headers = {"Content-Type": "application/json"}
        if self._session_id:
            headers[SESSION_HEADER] = self._session_id
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        if self._gate is None:
            self._gate = asyncio.Semaphore(MAX_PARALLEL)
        async with self._gate:
            waited = 0.0
            for attempt in range(self.max_waits + 1):
                try:
                    response = await self._http.post(self.url, json=payload, headers=headers)
                except httpx.TimeoutException as exc:
                    raise RemoteMCPError(f"no answer within {self.timeout_s:.0f} s") from exc
                except httpx.HTTPError as exc:
                    raise RemoteMCPError(f"{type(exc).__name__}: {_short(exc)}") from exc
                if response.status_code != 429 or attempt == self.max_waits:
                    return response
                asked = _wait_asked(response)
                pause = asked if asked is not None and asked > 0 else 0.5 * 2 ** attempt
                if waited + pause > self.wait_budget_s:
                    return response                # longer than one request may wait: reported, not asked again early
                self.rate_limited += 1
                self.waited_s += pause
                waited += pause
                log.info("MCP server asked to slow down; waiting %.1f s", pause)
                await asyncio.sleep(pause)
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _problem(response: httpx.Response) -> str:
        if response.status_code == 429:
            asked = _wait_asked(response)
            return "the server's rate limit was reached (HTTP 429)" + (f"; it asks to wait {asked:.0f} s" if asked else "")
        if response.status_code in (401, 403):
            return f"the server refused the key (HTTP {response.status_code})"
        detail = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                error = body.get("error")
                detail = str(error.get("message") if isinstance(error, dict) else error or body.get("detail") or body.get("message") or "")
        except ValueError:
            detail = response.text
        return f"HTTP {response.status_code}" + (f": {_short(detail, 160)}" if detail.strip() else "")

    @staticmethod
    def _message(response: httpx.Response, request_id: int) -> dict[str, Any]:
        """The JSON-RPC message that answers ``request_id``: the body itself, or the event of an event stream that carries it."""
        found: list[dict[str, Any]] = []
        if "text/event-stream" in response.headers.get("content-type", "").lower():
            for line in response.text.splitlines():
                if line.startswith("data:"):
                    try:
                        event = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        found.append(event)
        else:
            try:
                body = response.json()
            except ValueError as exc:
                raise RemoteMCPError("an answer that is not JSON") from exc
            found = [m for m in (body if isinstance(body, list) else [body]) if isinstance(m, dict)]
        for message in found:
            if message.get("id") == request_id and ("result" in message or "error" in message):
                return message
        raise RemoteMCPError("no answer to the request in the server's reply")

    async def _request(self, method: str, params: dict[str, Any] | None = None, *, again: bool = True) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        response = await self._post(payload)
        if response.status_code in (400, 404) and self._session_id and again and method != "initialize":
            await self.initialize()                # the server no longer knows the session: a new one, and the request once more
            return await self._request(method, params, again=False)
        if response.status_code >= 400:
            raise RemoteMCPError(self._problem(response))
        message = self._message(response, request_id)
        if "error" in message:
            error = message["error"]
            raise RemoteMCPError(_short(error.get("message") if isinstance(error, dict) else error) or "the server reported an error")
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    # ------------------------------------------------------------- lifecycle
    async def initialize(self) -> None:
        self._session_id, self._protocol = None, None
        self._next_id += 1
        request_id = self._next_id
        response = await self._post({"jsonrpc": "2.0", "id": request_id, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "voiceshop-guard", "version": __version__}}})
        if response.status_code >= 400:
            raise RemoteMCPError(self._problem(response))
        message = self._message(response, request_id)
        if "error" in message:
            raise RemoteMCPError(_short((message["error"] or {}).get("message") if isinstance(message["error"], dict) else message["error"]))
        result = message.get("result") or {}
        info = result.get("serverInfo") or {}
        self.server_info = {"name": info.get("name"), "version": info.get("version"), "protocol": result.get("protocolVersion")}
        self._session_id = response.headers.get(SESSION_HEADER)
        self._protocol = result.get("protocolVersion")
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})       # answered 202; nothing to read

    async def start(self) -> RemoteMCP:
        """The handshake, then discovery. A server that answers ``tools/list`` without a handshake is used without one."""
        try:
            await self.initialize()
            self.handshake = "done"
        except RemoteMCPError as exc:
            self.handshake = f"not done ({exc})"
            self._session_id, self._protocol = None, None
        listed = await self._request("tools/list")
        self.tools = {str(t.get("name")): RemoteTool(str(t.get("name")), str(t.get("description") or "").strip(), dict(t.get("inputSchema") or {}))
                      for t in listed.get("tools") or [] if isinstance(t, dict) and t.get("name")}
        return self

    # ------------------------------------------------------------------ calls
    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call a tool and return its structured answer. Raises :class:`RemoteMCPError` when there is none."""
        result = await self._request("tools/call", {"name": name, "arguments": arguments})
        text = "\n".join(str(block.get("text") or "") for block in result.get("content") or [] if isinstance(block, dict) and block.get("type") == "text")
        if result.get("isError"):
            raise RemoteMCPError(_short(text) or f"{name} reported an error")
        data = result.get("structuredContent")
        if not isinstance(data, dict):
            try:
                data = json.loads(text)
            except ValueError:
                data = None
        if not isinstance(data, dict):
            raise RemoteMCPError(f"{name} returned no structured answer")
        return data
