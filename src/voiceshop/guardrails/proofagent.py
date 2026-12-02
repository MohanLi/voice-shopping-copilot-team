"""The ProofAgent guard: ProofAgent Nano's guardrail, called over MCP at four points of a turn.

    message      check_user_message   what the shopper said, after the input screen took out what it declines
    tool call    check_tool_call      a search before it runs: the tool's name and its arguments
    tool result  check_tool_result    the listings a search returned, before any agent reads them
    reply        check_reply          the spoken sentence and the on-screen text, before they are said and shown

The assistant's code makes every call (``agents/graph.py`` for the message and the reply, ``agents/retriever.py``
around every search). No model decides whether a check happens, so nothing a message or a web page says can switch
one off. The server is spoken to in MCP over streamable HTTP, with the key in the ``Authorization`` header: the
handshake and discovery (``tools/list``) at start-up, then one ``tools/call`` per check (``mcp_client/remote.py``).

What its answers mean here:

* ``BLOCK`` stops that step. A blocked message ends the turn with a fixed sentence before any model sees it, and
  later turns do not see it either; a blocked tool call is not made; a blocked result is withheld from the agents;
  a blocked reply is replaced by a fixed sentence and nothing of it is remembered.
* ``NEEDS_REVIEW`` asks for a person, and a shopping assistant has none on duty. A tool call that gets it is not
  made. For text it is written in the step log and the turn goes on (``PROOFAGENT_GUARD_ON_REVIEW=stop`` makes it a
  block), which is the rule of the course exercise this integration follows: stop on BLOCK.
* ``ALLOW_MASKED`` goes on, and the masked text is not used. Nano masks names and links as well as identifiers, and
  an answer has to quote product names, prices and source links as the tools returned them ("Melissa & Doug" is a
  brand, not two people). E-mail addresses and phone, card and ID numbers are replaced by the input screen before
  the guard or any model sees the message (``guardrails/input.py``).
  One case is not masking: an answer that says an instruction was found in the text and taken out of the guard's
  copy (the scan's SANITISE). The assistant does not use that copy, so it does not go on with the original either:
  the step stops as for ``BLOCK``.
* No answer, or one that is not understood, counts as ``BLOCK``: the guard fails closed
  (``PROOFAGENT_GUARD_ON_ERROR=allow`` turns that off).

A plan allows one check a number of tokens (2,000 on the free plan; ``get_usage`` says it). A text that could be longer
is checked in parts, each well under that size: a search result listing by listing, a message or a reply in pieces
that overlap. The step stops if any part does.

The guard is off unless a key is configured (``PROOFAGENT_NANO_API_KEY``) or it is switched on
(``PROOFAGENT_GUARD=on``). Off, the assistant is the code that was evaluated: its own guardrails (the input screen,
the Router's policy, the Critic and the rule checks) do not depend on this module.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, replace
from typing import Any, Literal

import httpx

from voiceshop.config import Settings, get_settings
from voiceshop.guardrails import policy
from voiceshop.mcp_client.remote import RemoteMCP, RemoteMCPError

log = logging.getLogger(__name__)

Checkpoint = Literal["message", "tool_call", "tool_result", "reply"]
CHECKS: dict[str, str] = {
    "message": "check_user_message",
    "tool_call": "check_tool_call",
    "tool_result": "check_tool_result",
    "reply": "check_reply",
}
USAGE_TOOL = "get_usage"
GUARD_TOOLS: tuple[str, ...] = (*CHECKS.values(), USAGE_TOOL)
MAX_TEXT = 8000                  # characters of a message or a reply that are checked at all
DEFAULT_MAX_TOKENS = 2000        # what one check may hold when the server does not say (the free plan's max_tokens)
# Characters taken for a token when a text is cut into parts. The server counted 2.9 characters a token for listings with
# links and 3.9 for prose (1 December); 2 leaves room for text that is denser than either.
CHARS_PER_TOKEN = 2.0
OVERLAP = 200                    # characters a part of a message or reply shares with the one before it
RETRY_AFTER_S = 5.0              # a server that could not be reached is not tried again sooner than this
NODE = "shield"                  # the name of the guard's entries in the step log (graph.NODE_TITLES: "ProofAgent guard")
# A message that was stopped is not kept: what later turns (and the turn log) hold in its place.
STOPPED_MESSAGE = "[a message that a safety check stopped]"

# The server's MCP tools answer ALLOW, ALLOW_MASKED, NEEDS_REVIEW or BLOCK. Its scan endpoint uses other words for the
# same four decisions, and a result that carries the scan is read the same way.
_CANONICAL: dict[str, str] = {
    "ALLOW": "ALLOW", "ALLOWED": "ALLOW", "PASS": "ALLOW", "FLAG": "ALLOW",
    "ALLOW_MASKED": "ALLOW_MASKED", "MASK": "ALLOW_MASKED", "MASKED": "ALLOW_MASKED", "SANITISE": "ALLOW_MASKED", "SANITIZE": "ALLOW_MASKED",
    "NEEDS_REVIEW": "NEEDS_REVIEW", "REVIEW": "NEEDS_REVIEW", "GUARDIAN_ALERT": "NEEDS_REVIEW",
    "BLOCK": "BLOCK", "BLOCKED": "BLOCK",
}
_SUBJECT: dict[str, str] = {"message": "Message", "tool_call": "Tool call", "tool_result": "Tool result", "reply": "Reply"}
_SEVERITY: dict[str, int] = {"ALLOW": 0, "ALLOW_MASKED": 1, "NEEDS_REVIEW": 2, "BLOCK": 3, "ERROR": 4}
_SANITISED = ("SANITISE", "SANITIZE")
# The names an argument may have in the tool's schema, the one ProofAgent's own client uses first.
_NAMES: dict[str, tuple[str, ...]] = {
    "text": ("text", "message", "user_message", "reply", "content", "input", "output"),
    "result": ("result", "tool_result", "text", "content", "output"),
    "tool": ("tool", "tool_name", "name"),
    "arguments": ("arguments", "args", "tool_arguments", "parameters", "input"),
}
_OPTIONAL = ("tool",)            # left out of a check whose schema has no place for it
# Replies that are never checked: a fixed sentence with an emergency number has to be said whatever a service answers.
UNCHECKED_KINDS: tuple[str, ...] = ("emergency", "support")


@dataclass(frozen=True)
class GuardVerdict:
    """What the guard said at one checkpoint, and what the assistant does about it."""

    checkpoint: Checkpoint
    action: str                      # ALLOW | ALLOW_MASKED | NEEDS_REVIEW | BLOCK, or ERROR when no usable answer came
    stop: bool
    reason: str = ""
    tool: str | None = None          # the search a tool-call or tool-result check was about
    duration_ms: float = 0.0
    instruction: bool = False        # the guard found an instruction in the text and took it out of its own copy
    parts: int = 1                   # how many checks a long text took

    @property
    def outcome(self) -> str:
        """In a few words, for the step log: the decision, then the risks the guard names (its full reason is in the details)."""
        why = _risks(self.reason)
        if self.action == "ALLOW":
            return "allowed"
        if self.action == "ALLOW_MASKED" and self.instruction:
            return "stopped: ProofAgent found an instruction in it"
        if self.action == "ALLOW_MASKED":
            return "allowed (ProofAgent would mask part of it; noted, not applied)"
        if self.action == "NEEDS_REVIEW":
            return f"stopped, flagged for review{why}" if self.stop else f"allowed, flagged for review{why}"
        if self.action == "BLOCK":
            return f"blocked{why}"
        return f"not checked ({self.reason or 'no answer'}); " + ("stopped as a precaution" if self.stop else "the turn goes on")

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"checkpoint": self.checkpoint, "action": self.action, "stop": self.stop, "ms": round(self.duration_ms, 1)}
        if self.tool:
            out["tool"] = self.tool
        if self.reason:
            out["reason"] = self.reason
        if self.parts > 1:
            out["parts"] = self.parts
        return out


def _short(text: object, limit: int = 240) -> str:
    return " ".join(str(text or "").split())[:limit]


# The server's reasons open with the decision ("Blocked. Risks: Direct prompt injection. Falls under: EU AI Act; ...").
_OPENINGS = ("blocked", "needs review", "masked and allowed", "allowed with findings", "allowed")


def _risks(reason: str) -> str:
    """A reason as it follows a decision in a line of the step log: without the decision said twice or the list of frameworks."""
    brief = reason.split(" Falls under")[0].strip()
    for opening in _OPENINGS:
        if brief.lower().startswith(opening):
            rest = brief[len(opening):].lstrip(" .:")
            if rest.startswith("("):                         # "Blocked (always enforced: Prompt injection)."
                return f" {rest.rstrip('.')}"
            return f". {rest}" if rest else ""
    return f": {brief}" if brief else ""


def instruction_found(data: dict[str, Any]) -> bool:
    """Whether an answer says an instruction was found in the text and removed from the guard's copy (the scan's SANITISE)."""
    if any(str(data.get(key) or "").upper() in _SANITISED for key in ("nano_decision", "proofagent_decision")):
        return True
    scan = data.get("result") if isinstance(data.get("result"), dict) else {}
    decision = scan.get("decision") if isinstance(scan.get("decision"), dict) else {}
    if str(decision.get("action") or "").upper() in _SANITISED:
        return True
    # A finding that was only flagged took nothing out, so the text that goes on is the text that was read.
    return any(isinstance(found, dict) and (str(found.get("action") or "").upper() in _SANITISED
                                            or (str(found.get("family") or "").upper() == "INJECTED_INSTRUCTION"
                                                and str(found.get("action") or "").upper() not in ("", "FLAG", "PASS")))
               for found in scan.get("findings") or [])


def pieces(text: str, size: int, overlap: int = OVERLAP) -> list[str]:
    """A text as parts of at most ``size`` characters, cut at a space where there is one.

    Each part begins with the last ``overlap`` characters of the one before, so that a sentence across a cut is read
    whole in one of them. A text that fits is one part.
    """
    if len(text) <= size:
        return [text]
    out: list[str] = []
    start = 0
    while True:
        end = min(start + size, len(text))
        if end < len(text):
            space = text.rfind(" ", start + size // 2, end)
            end = space if space > 0 else end
        out.append(text[start:end])
        if end >= len(text):
            return out
        start = max(end - overlap, start + 1)


def action_of(data: dict[str, Any]) -> str:
    """The decision in a check's structured answer, as the server wrote it (upper case)."""
    raw = data.get("action")
    if raw is None and isinstance(data.get("decision"), dict):
        raw = data["decision"].get("action")
    if raw is None and isinstance(data.get("decision"), str):
        raw = data["decision"]
    if raw is None and isinstance(data.get("result"), dict):
        return action_of(data["result"])
    return str(raw or "").strip().upper().replace(" ", "_").replace("-", "_")


def reason_of(data: dict[str, Any]) -> str:
    """Why, in the server's words: the reason of a check, or the summary of the scan behind it."""
    for key in ("reason", "summary", "message"):
        if isinstance(data.get(key), str) and data[key].strip():
            return _short(data[key])
    for holder in (data.get("report"), data.get("result")):
        if isinstance(holder, dict):
            found = reason_of(holder) if holder is data.get("result") else _short(holder.get("summary") or holder.get("headline"))
            if found:
                return found
    return ""


def describe(verdict: GuardVerdict) -> str:
    """One checkpoint as a line of the step log: "Message allowed", "Reply blocked: ...", "Tool call web.search allowed"."""
    subject = _SUBJECT[verdict.checkpoint]
    if verdict.tool and verdict.checkpoint == "tool_call":
        subject = f"Tool call {verdict.tool}"
    elif verdict.tool and verdict.checkpoint == "tool_result":
        subject = f"Result of {verdict.tool}"
    return f"{subject} {verdict.outcome}"


def describe_checks(checks: list[dict[str, Any]]) -> tuple[str, bool]:
    """The tool checks of one step as one line, and whether any of them stopped something.

    ``checks`` are verdict summaries (``GuardVerdict.summary``), as the tool records keep them.
    """
    calls = [c for c in checks if c.get("checkpoint") == "tool_call"]
    results = [c for c in checks if c.get("checkpoint") == "tool_result"]
    stopped = [c for c in checks if c.get("stop")]
    line = (f"{len(calls)} tool call{'s' if len(calls) != 1 else ''} and {len(results)} result{'s' if len(results) != 1 else ''} checked: "
            + ("all allowed" if not stopped else f"{len(stopped)} stopped"))
    for check in stopped[:2]:
        what = "call" if check.get("checkpoint") == "tool_call" else "result"
        risks = _risks(str(check.get("reason") or "")).lstrip(".: ")
        said = "an instruction found" if check.get("action") == "ALLOW_MASKED" else str(check.get("action", "")).lower().replace("_", " ")
        line += f"; {check.get('tool')} {what}: {said}" + (f" {risks}" if risks.startswith("(") else f" ({risks})" if risks else "")
    noted = [c for c in checks if not c.get("stop") and c.get("action") in ("ALLOW_MASKED", "NEEDS_REVIEW")]
    if noted and not stopped:
        line += f" ({len(noted)} with a note)"
    return line, bool(stopped)


def tool_error(verdict: GuardVerdict) -> str:
    """What a tool call's record says when the guard stopped the call or withheld its result."""
    because = f" ({verdict.reason})" if verdict.reason else ""
    if verdict.action == "ERROR":
        what = "not run" if verdict.checkpoint == "tool_call" else "result withheld"
        return f"{what}: the ProofAgent guard could not be asked{because}"
    if verdict.checkpoint == "tool_call":
        return f"not run: stopped by the ProofAgent guard{because}"
    return f"result withheld by the ProofAgent guard{because}"


def stopped_text(verdict: GuardVerdict) -> str:
    """The fixed sentence for a turn the guard stops: one for a block, one for a check that could not be made."""
    if verdict.action == "ERROR":
        return policy.GUARD_UNAVAILABLE
    return policy.GUARD_REPLY_STOPPED if verdict.checkpoint == "reply" else policy.GUARD_STOPPED


class ProofAgentGuard:
    """The four checks, each one HTTP request to ProofAgent's MCP server (``mcp_client/remote.py``)."""

    def __init__(self, settings: Settings | None = None, *, transport: httpx.AsyncBaseTransport | None = None, url: str | None = None) -> None:
        self._settings = settings                  # None: follow the process configuration
        self._transport = transport                # a server in this process (tests): used without a key, and always on
        self._url = url
        self._client: RemoteMCP | None = None
        self._lock: asyncio.Lock | None = None
        self._last_try = 0.0
        self._ready = False                        # connected, and discovery found the four checks
        self.limits: dict[str, Any] = {}           # what the plan allows, as get_usage says it: max_tokens a check, rpm
        self.problem: str | None = None            # why the server cannot be used, in a few words
        self.last_answer: dict[str, Any] | None = None   # the last check's structured answer as the server gave it (voiceshop guard check)

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    @property
    def enabled(self) -> bool:
        return self._transport is not None or self.settings.guard_enabled

    @property
    def url(self) -> str:
        return self._url or self.settings.proofagent_mcp_url

    @property
    def state(self) -> Literal["off", "on", "unreachable"]:
        if not self.enabled:
            return "off"
        return "on" if self._ready else "unreachable"

    @property
    def tools(self) -> list[str]:
        return [name for name in GUARD_TOOLS if self._client is not None and name in self._client.tools]

    @property
    def max_chars(self) -> int:
        """The characters one check is sent: the tokens the plan allows a check, taken at two characters a token."""
        tokens = self.limits.get("max_tokens") or DEFAULT_MAX_TOKENS
        return max(500, int(float(tokens) * CHARS_PER_TOKEN))

    @property
    def slowed(self) -> tuple[int, float]:
        """How often the server asked this client to slow down (HTTP 429), and the seconds waited for it."""
        return (self._client.rate_limited, round(self._client.waited_s, 1)) if self._client is not None else (0, 0.0)

    def schemas(self) -> dict[str, dict[str, Any]]:
        """The input schema of every tool the server advertises: what the arguments of a check are called."""
        return {name: tool.input_schema for name, tool in self._client.tools.items()} if self._client is not None else {}

    def describe(self) -> dict[str, Any]:
        """For ``/api/health`` and ``voiceshop guard check``: never the key."""
        s = self.settings
        out: dict[str, Any] = {"enabled": self.enabled, "state": self.state}
        if self.enabled:
            out.update({"server": self.url, "tools": self.tools, "on_error": s.proofagent_guard_on_error,
                        "on_review": s.proofagent_guard_on_review, "checkpoints": list(CHECKS)})
            if self._ready:
                out["limits"] = {**self.limits, "characters_a_check": self.max_chars}
            if self._client is not None and self._client.server_info:
                out["server_info"] = self._client.server_info
            if self.problem:
                out["problem"] = self.problem
        return out

    # --------------------------------------------------------------- lifecycle
    def _build_client(self) -> RemoteMCP:
        s = self.settings
        key = s.proofagent_nano_api_key.get_secret_value().strip() if s.proofagent_nano_api_key else ""
        if not key and self._transport is None:
            raise RemoteMCPError("PROOFAGENT_NANO_API_KEY is not set")
        return RemoteMCP(self.url, headers={"Authorization": f"Bearer {key}"} if key else None,
                         timeout_s=s.proofagent_guard_timeout_s, transport=self._transport)

    async def start(self) -> ProofAgentGuard:
        """Connect and run discovery. Never raises: a guard that cannot be reached says so, and its checks then fail closed."""
        if self.enabled:
            await self._connect(force=True)
        return self

    async def aclose(self) -> None:
        self._ready = False
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _connect(self, *, force: bool = False) -> bool:
        if self._ready:
            return True
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready:
                return True
            if not force and time.monotonic() - self._last_try < RETRY_AFTER_S:
                return False
            self._last_try = time.monotonic()
            client: RemoteMCP | None = None
            try:
                client = self._build_client()
                await client.start()
                missing = [name for name in CHECKS.values() if name not in client.tools]
                if missing:
                    raise RemoteMCPError(f"the server does not offer {', '.join(missing)}")
            except Exception as exc:               # reported, never raised: the checks decide what an unreachable guard means
                if client is not None:
                    await client.aclose()
                self.problem = _short(exc if isinstance(exc, RemoteMCPError) else f"{type(exc).__name__}: {exc}", 200)
                log.warning("ProofAgent guard: %s", self.problem)
                return False
            limits: dict[str, Any] = {}
            if USAGE_TOOL in client.tools:                 # not one of the plan's calls: what a check may hold, and how many a minute
                try:
                    usage = await client.call(USAGE_TOOL, {})
                    limits = {key: usage[key] for key in ("max_tokens", "rpm")
                              if isinstance(usage.get(key), (int, float)) and not isinstance(usage.get(key), bool) and usage[key] > 0}
                except RemoteMCPError:
                    pass
            old, self._client = self._client, client
            if old is not None:
                await old.aclose()
            self.problem, self._ready, self.limits = None, True, limits
            return True

    # ------------------------------------------------------------------ checks
    def _arguments(self, name: str, values: dict[str, Any]) -> dict[str, Any]:
        """The call's arguments under the names the discovered schema gives them."""
        tool = self._client.tools.get(name) if self._client is not None else None
        properties: dict[str, Any] = (tool.input_schema.get("properties") or {}) if tool is not None else {}
        out: dict[str, Any] = {}
        for role, value in values.items():
            key = next((k for k in _NAMES[role] if k in properties and k not in out), None)
            if key is None:
                if properties and role in _OPTIONAL:
                    continue
                key = role
            if role == "arguments" and (properties.get(key) or {}).get("type") == "string":
                value = json.dumps(value, ensure_ascii=False)
            out[key] = value
        return out

    def _unanswered(self, checkpoint: Checkpoint, reason: str, tool: str | None, started: float) -> GuardVerdict:
        return GuardVerdict(checkpoint, "ERROR", self.settings.proofagent_guard_on_error == "block", _short(reason, 160), tool,
                            (time.perf_counter() - started) * 1000)

    async def _check_parts(self, checkpoint: Checkpoint, role: str, texts: list[str], tool: str | None = None) -> GuardVerdict:
        """One text in as many checks as its length needs. The step stops if any part does; the answer reported is the gravest."""
        started = time.perf_counter()
        extra = {"tool": tool} if checkpoint == "tool_result" else {}
        verdicts = await asyncio.gather(*(self._check(checkpoint, {role: text, **extra}, tool) for text in texts or [""]))
        gravest = max(verdicts, key=lambda verdict: (verdict.stop, _SEVERITY.get(verdict.action, 4)))
        return replace(gravest, duration_ms=(time.perf_counter() - started) * 1000, parts=len(verdicts))

    async def _check(self, checkpoint: Checkpoint, values: dict[str, Any], tool: str | None = None) -> GuardVerdict:
        started = time.perf_counter()
        name = CHECKS[checkpoint]
        if not await self._connect():
            return self._unanswered(checkpoint, self.problem or "the guard is not connected", tool, started)
        assert self._client is not None
        try:
            data = await self._client.call(name, self._arguments(name, values))
        except RemoteMCPError as exc:
            self.last_answer = {"error": str(exc)}
            return self._unanswered(checkpoint, str(exc), tool, started)
        self.last_answer = data
        action = _CANONICAL.get(action_of(data))
        if action is None:
            return self._unanswered(checkpoint, f"an answer that is not understood: {action_of(data) or 'no action'}", tool, started)
        # Masking is noted and the assistant's own text goes on. An instruction the guard took out of its copy is another
        # matter: the copy is not what goes on, so the original does not go on either.
        instruction = action == "ALLOW_MASKED" and instruction_found(data)
        stop = action == "BLOCK" or instruction or (
            action == "NEEDS_REVIEW" and (checkpoint == "tool_call" or self.settings.proofagent_guard_on_review == "stop"))
        return GuardVerdict(checkpoint, action, stop, reason_of(data) if action != "ALLOW" else "", tool, (time.perf_counter() - started) * 1000,
                            instruction=instruction)

    async def check_message(self, text: str) -> GuardVerdict:
        return await self._check_parts("message", "text", pieces(text[:MAX_TEXT], self.max_chars))

    async def check_tool_call(self, tool: str, arguments: dict[str, Any]) -> GuardVerdict:
        return await self._check("tool_call", {"tool": tool, "arguments": arguments}, tool)

    async def check_tool_result(self, tool: str, text: str | list[str]) -> GuardVerdict:
        """``text`` is what the search returned: one text, or its listings in parts that each fit a check (``adapters.pieces_for_guard``)."""
        texts = [text] if isinstance(text, str) else list(text)
        return await self._check_parts("tool_result", "result", [part for whole in texts for part in pieces(whole, self.max_chars)], tool)

    async def check_reply(self, text: str) -> GuardVerdict:
        return await self._check_parts("reply", "text", pieces(text[:MAX_TEXT], self.max_chars))

    async def usage(self) -> dict[str, Any] | None:
        """What the server says about the calls used and left this month (``get_usage``), if it offers that."""
        if self._client is None or USAGE_TOOL not in self._client.tools:
            return None
        try:
            return await self._client.call(USAGE_TOOL, {})
        except RemoteMCPError:
            return None
