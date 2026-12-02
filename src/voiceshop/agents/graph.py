"""The LangGraph workflow.

::

    begin -> listen --nothing usable was heard-------------------------------.
               |                                                              |
             guard --blocked---------------------------.                      |
               |                                        |                     |
             router --chitchat / out of scope / unsafe--+                     |
               |                                        v                     v
             planner --clarify----------------------> respond ------------> voice -> END
               |    \\--from_memory--> recall --.                             ^
               v                               v                             |
           retriever -> reconcile ---------> answerer --> critic --pass / fallback--> finalize
                            ^                 |  ^          |
                            |                 |  '--revise--'
                          widen <-------------'
                          (the first draft found nothing suitable in the catalog results)

With the ProofAgent guard on (``guardrails/proofagent.py``) the graph is the same and four of its steps do one thing
more: ``guard`` asks the guard about the message that goes on, ``retriever`` and ``widen`` about every tool call and
its result, ``finalize`` and ``respond`` about the reply. A step the guard stops ends the same way a step of the
assistant's own does: with a fixed sentence, or with a search that is reported as not having worked.

``listen`` only does something on a voice turn (it records what the recogniser heard).
``widen`` is the web fallback: when the first draft finds nothing suitable in what the catalog
returned, the live web is searched for the product and the Answerer writes again, at most once
a turn (``retriever.fallback_after_abstention``). Each box is one node; ``docs/architecture.md``
describes them and ``prompts/README.md`` maps each prompt to its node. The checkpointer keeps
conversation memory per ``thread_id``.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from voiceshop.agents.answerer import make_answerer_node, make_critic_node
from voiceshop.agents.deps import Deps
from voiceshop.agents.finalize import make_finalize_node, remember, respond_node
from voiceshop.agents.listen import after_listen, listen_node
from voiceshop.agents.planner import make_planner_node
from voiceshop.agents.reconcile import reconcile_node
from voiceshop.agents.retriever import fallback_after_abstention, make_retriever_node, make_widen_node
from voiceshop.agents.router import begin_node, guard_node, make_router_node
from voiceshop.agents.state import Evidence, FinalAnswer, TurnState, step
from voiceshop.guardrails import policy, proofagent

NODE_TITLES = {
    "listen": "Speech recognition",
    "guard": "Input guard",
    "router": "Router",
    "planner": "Planner",
    "recall": "Memory",
    "retriever": "Retriever (MCP tools)",
    "widen": "Web fallback (MCP tools)",
    "reconcile": "Reconcile sources",
    "answerer": "Answerer",
    "critic": "Critic",
    "finalize": "Final answer",
    "respond": "Direct reply",
    "voice": "Text to speech",
    proofagent.NODE: "ProofAgent guard",
}


def recall_node(state: TurnState) -> dict[str, Any]:
    """A follow-up that the products already on screen can answer: reuse the last evidence."""
    started = time.perf_counter()
    evidence: Evidence = state.get("last_evidence") or Evidence()
    return {"evidence": evidence, "tool_log": [],
            "trace": [step("recall", f"Answering from the {len(evidence.catalog) + len(evidence.web)} item(s) retrieved earlier", started=started)]}


def make_voice_node(deps: Deps):  # type: ignore[no-untyped-def]
    async def voice_node(state: TurnState) -> dict[str, Any]:
        started = time.perf_counter()
        answer = state.get("answer")
        text = answer.spoken if answer is not None else ""
        if deps.speech is None or not text:
            return {"speech": {"text": text, "audio": None},
                    "trace": [step("voice", "Speech synthesis is off; the spoken text is returned as text", started=started)]}
        turn_id = state.get("turn_id", "")
        loop = asyncio.get_running_loop()
        writer = get_stream_writer()

        def on_sentence(sentence: dict[str, Any]) -> None:
            """Called from the synthesis thread as each sentence is ready: lets a client start playing before the rest exists."""
            loop.call_soon_threadsafe(writer, {"type": "speech_sentence", "turn_id": turn_id, **sentence})

        try:
            speech = await deps.speech.speak(text, turn_id=turn_id, on_sentence=on_sentence)
        except Exception as exc:
            return {"speech": {"text": text, "audio": None, "error": f"{type(exc).__name__}: {exc}"},
                    "trace": [step("voice", f"Speech synthesis failed: {type(exc).__name__}", status="error", started=started)]}
        summary = f"{speech.get('duration_s', 0):.1f} s of audio at speed {speech.get('speed', 1.0):g} ({speech.get('voice', 'default voice')})"
        if speech.get("dropped_sentences"):
            summary += f"; {len(speech['dropped_sentences'])} closing sentence(s) left on screen only to stay within {speech.get('max_seconds', 15):g} s"
        return {"speech": speech, "trace": [step("voice", summary, started=started, **{k: v for k, v in speech.items() if k not in ("audio", "text")})]}

    return voice_node


def _guard_entry(verdict: proofagent.GuardVerdict, started: float) -> dict[str, Any]:
    return step(proofagent.NODE, proofagent.describe(verdict), status="warn" if verdict.stop or verdict.action == "ERROR" else "ok",
                started=started, **verdict.summary())


def with_message_check(deps: Deps, screen: Any):  # type: ignore[no-untyped-def]
    """The input screen, followed by the ProofAgent guard's check of the message (checkpoint 1).

    What is checked is what would go on to the agents: the message without the parts the screen took out and without
    personal details. A message the screen refused whole is checked as it was written, for the record; its refusal stands
    whatever the guard says. When the guard stops a message, the turn ends with a fixed sentence, after the sentences for
    the parts the screen declined, and the message is not kept: later turns show the models a placeholder in its place.
    A message the screen answers with an emergency or a support line is not sent to the guard: that line is said at
    once, and a service that is slow to answer must not hold it back.
    """
    async def node(state: TurnState) -> dict[str, Any]:
        update = screen(state)
        text = str(update.get("user_text", state.get("user_text") or ""))
        answered: FinalAnswer | None = update.get("answer")
        if not text.strip() or (answered is not None and answered.kind in proofagent.UNCHECKED_KINDS):
            return update                                     # nothing was said (the screen has asked for it again), or an emergency
        started = time.perf_counter()
        verdict = await deps.guard.check_message(text)
        update = {**update, "trace": [*(update.get("trace") or []), _guard_entry(verdict, started)]}
        if not verdict.stop:
            return update
        update["user_text"] = proofagent.STOPPED_MESSAGE
        if update.get("answer") is None:
            declined = list(update.get("preface") or [])
            said = " ".join(part for part in (policy.say(declined, offer=False), proofagent.stopped_text(verdict)) if part)
            update["answer"] = FinalAnswer(spoken=said, text=said, kind="refusal" if verdict.action != "ERROR" else "error", declined=declined)
        return update

    return node


def reply_text(answer: FinalAnswer) -> str:
    """What a reply says and shows as text: the spoken sentences, then the on-screen wording where it differs."""
    parts = [answer.spoken, answer.text if answer.text != answer.spoken else ""]
    return "\n".join(part.strip() for part in parts if part and part.strip())


def with_reply_check(deps: Deps, write: Any):  # type: ignore[no-untyped-def]
    """A step that writes the reply (``finalize``, ``respond``), followed by the ProofAgent guard's check of it (checkpoint 4).

    The check comes before anything is spoken. A reply the guard stops is replaced by a fixed sentence, and nothing of it
    is remembered: the list on screen, the record of products shown and the evidence stay as they were before the turn.
    Two replies are not asked about: an emergency or a support line, which is said whatever a service answers, and the
    fixed sentence of a turn the guard has already stopped at the message.
    """
    async def node(state: TurnState) -> dict[str, Any]:
        update = write(state)
        answer: FinalAnswer | None = update.get("answer")
        stopped_before = any(e.get("node") == proofagent.NODE and (e.get("details") or {}).get("stop") for e in state.get("trace") or [])
        if answer is None or stopped_before or answer.kind in proofagent.UNCHECKED_KINDS or not reply_text(answer):
            return update
        started = time.perf_counter()
        verdict = await deps.guard.check_reply(reply_text(answer))
        trace = [*(update.get("trace") or []), _guard_entry(verdict, started)]
        if not verdict.stop:
            return {**update, "trace": trace}
        said = proofagent.stopped_text(verdict)
        stopped = FinalAnswer(spoken=said, text=said, kind="refusal" if verdict.action != "ERROR" else "error")
        return {"answer": stopped, **remember(state, stopped), "trace": trace}

    return node


def _after_guard(state: TurnState) -> Literal["respond", "router"]:
    return "respond" if state.get("answer") is not None else "router"


def _after_router(state: TurnState) -> Literal["respond", "planner"]:
    route = state.get("route")
    return "planner" if route is not None and route.intent in ("product_search", "follow_up", "compare") else "respond"


def _after_planner(state: TurnState) -> Literal["respond", "recall", "retriever"]:
    plan = state.get("plan")
    if plan is None or plan.strategy == "clarify":
        return "respond"
    return "recall" if plan.strategy == "from_memory" else "retriever"


def make_after_answerer(deps: Deps):  # type: ignore[no-untyped-def]
    def after_answerer(state: TurnState) -> Literal["widen", "critic"]:
        """To the Critic, unless the first draft found nothing suitable and the live web has not been asked for the product yet."""
        return "widen" if fallback_after_abstention(state, deps) else "critic"

    return after_answerer


def _after_critic(state: TurnState) -> Literal["answerer", "finalize"]:
    critique = state.get("critique")
    return "answerer" if critique is not None and critique.verdict == "revise" else "finalize"


def build_graph(deps: Deps, checkpointer: Any = None) -> Any:
    """Compile the workflow. ``checkpointer`` (a LangGraph saver) gives it memory across turns."""
    graph = StateGraph(TurnState)
    finalize, respond, screen = make_finalize_node(deps), respond_node, guard_node
    if deps.guarded:                                          # the same steps, each followed by the ProofAgent guard's check
        screen = with_message_check(deps, guard_node)
        finalize, respond = with_reply_check(deps, finalize), with_reply_check(deps, respond_node)
    graph.add_node("begin", begin_node)
    graph.add_node("listen", listen_node)
    graph.add_node("guard", screen)
    graph.add_node("router", make_router_node(deps))
    graph.add_node("planner", make_planner_node(deps))
    graph.add_node("recall", recall_node)
    graph.add_node("retriever", make_retriever_node(deps))
    graph.add_node("widen", make_widen_node(deps))
    graph.add_node("reconcile", reconcile_node)
    graph.add_node("answerer", make_answerer_node(deps))
    graph.add_node("critic", make_critic_node(deps))
    graph.add_node("finalize", finalize)
    graph.add_node("respond", respond)
    graph.add_node("voice", make_voice_node(deps))

    graph.add_edge(START, "begin")
    graph.add_edge("begin", "listen")
    graph.add_conditional_edges("listen", after_listen, ["voice", "guard"])
    graph.add_conditional_edges("guard", _after_guard, ["respond", "router"])
    graph.add_conditional_edges("router", _after_router, ["respond", "planner"])
    graph.add_conditional_edges("planner", _after_planner, ["respond", "recall", "retriever"])
    graph.add_edge("retriever", "reconcile")
    graph.add_edge("reconcile", "answerer")
    graph.add_edge("recall", "answerer")
    graph.add_conditional_edges("answerer", make_after_answerer(deps), ["widen", "critic"])
    graph.add_edge("widen", "reconcile")
    graph.add_conditional_edges("critic", _after_critic, ["answerer", "finalize"])
    graph.add_edge("finalize", "voice")
    graph.add_edge("respond", "voice")
    graph.add_edge("voice", END)
    return graph.compile(checkpointer=checkpointer)
