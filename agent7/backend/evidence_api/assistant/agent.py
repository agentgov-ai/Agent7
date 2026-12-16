"""The Copilot loop: route a question, gather facts under policy, answer.

Sequence for every question:

1. classify intent and any requested action;
2. call the tools that intent needs -- each one through the enforcement
   engine, so a denied or approval-gated tool stops here;
3. compose a deterministic answer from what the tools returned;
4. optionally let a model rephrase it, discarding the rephrasing if it adds
   a claim the facts do not support.

The ordering matters. Facts are established before any model is involved, so
a model outage or a model hallucination can cost phrasing but never accuracy.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from .. import db
from . import answers, governed
from .catalog import TOOLS
from .llm import LlmConfig, narrate
from .tools import IMPLEMENTATIONS

logger = logging.getLogger(__name__)

#: Which tool each intent needs, and how to build its arguments.
_INTENT_TOOLS: dict[str, str] = {
    "overview": "get_system_overview",
    "explain_requirement": "explain_requirement",
    "gaps": "list_gaps",
    "findings": "list_open_findings",
    "source_health": "get_source_health",
    "recent_changes": "list_recent_changes",
    "search": "search_requirements",
    "concept": "explain_concept",
}


def _arguments(intent: str, question: str, system_id: str | None) -> dict[str, Any]:
    if intent in ("overview", "gaps", "findings"):
        return {"system_id": system_id or ""}
    if intent == "explain_requirement":
        return {
            "system_id": system_id or "",
            "requirement_id": answers.extract_requirement_id(question) or question,
        }
    if intent == "search":
        return {
            "query": answers.extract_search_terms(question),
            "system_id": system_id,
        }
    if intent == "concept":
        return {"topic": answers.extract_search_terms(question)}
    return {}


def _needs_system(intent: str) -> bool:
    return intent in ("overview", "gaps", "findings", "explain_requirement")


def _resolve_system(conn: Any, question: str, selected: str | None) -> str | None:
    """A system named in the question beats the one selected in the UI.

    Someone who types "re-assess billing-agent" while looking at another
    system means the one they typed; silently acting on the selected tab
    instead would be the kind of surprise a governance tool cannot afford.
    """
    lowered = question.lower()
    named = [
        system_id for system_id in db.list_known_system_ids(conn)
        if system_id.lower() in lowered
    ]
    if named:
        # Longest match wins, so "payments-agent" is not shadowed by "agent".
        return max(named, key=len)
    return selected


def ask(
    question: str,
    system_id: str | None = None,
    *,
    session_id: str | None = None,
    approved_action_id: str | None = None,
) -> dict[str, Any]:
    """Answer one question, under governance."""
    session = session_id or f"copilot-{uuid.uuid4().hex[:10]}"
    asked_at = datetime.now(timezone.utc).isoformat()
    question = (question or "").strip()
    if not question and not approved_action_id:
        return _reply(
            "Ask me about a requirement, a finding, what to fix next, or the "
            "freshness of a framework source.",
            session, asked_at, intent="empty",
        )

    conn = db.connect()
    try:
        governed.ensure_registered(conn)

        # A previously approved write is replayed first: the person has
        # already said yes, and the question that prompted it is secondary.
        if approved_action_id:
            return _run_approved(conn, approved_action_id, session, asked_at)

        system_id = _resolve_system(conn, question, system_id)

        requested_action = answers.classify_action(question)
        if requested_action:
            return _run_action(
                conn, requested_action, question, system_id, session, asked_at,
            )

        intent = answers.classify(question)
        if _needs_system(intent) and not system_id:
            known = sorted(db.list_known_system_ids(conn))
            return _reply(
                "Which system do you mean? Known systems: "
                + (", ".join(known) or "none registered yet."),
                session, asked_at, intent=intent,
                followups=[f"Status of {s}" for s in known[:3]],
            )

        tool_name = _INTENT_TOOLS[intent]
        arguments = _arguments(intent, question, system_id)
        try:
            call = governed.call_tool(
                conn, tool_name, arguments,
                IMPLEMENTATIONS[tool_name], session_id=session,
            )
        except governed.ToolDenied as denied:
            return _denied_reply(denied, tool_name, session, asked_at)

        facts = call["result"]
        composed = answers.RENDERERS[intent](facts)
        narrated = narrate(question, facts, composed["answer"])

        return _reply(
            narrated["answer"], session, asked_at,
            intent=intent,
            citations=composed.get("citations"),
            followups=composed.get("followups"),
            tool_calls=[{
                "tool": tool_name,
                "action_id": call["action_id"],
                "verdict": call["verdict"],
                "arguments": arguments,
            }],
            narrated=narrated.get("narrated", False),
            model=narrated.get("model"),
        )
    finally:
        conn.close()


def _run_action(
    conn: Any,
    tool_name: str,
    question: str,
    system_id: str | None,
    session: str,
    asked_at: str,
) -> dict[str, Any]:
    """Attempt a write. Expected to be held for approval."""
    if tool_name == "run_assessment":
        if not system_id:
            return _reply(
                "Tell me which system to reassess.", session, asked_at,
                intent="run_assessment",
            )
        arguments: dict[str, Any] = {"system_id": system_id}
    else:
        arguments = {}

    try:
        call = governed.call_tool(
            conn, tool_name, arguments,
            IMPLEMENTATIONS[tool_name], session_id=session,
        )
    except governed.ApprovalRequired as held:
        tool = TOOLS[tool_name]
        return _reply(
            f"**{tool.summary}**\n\n"
            f"This changes the governance record, so it is held for your "
            f"approval rather than run. Policy said: _{held.decision.get('reason')}_\n\n"
            f"Approve it and I will run it.",
            session, asked_at,
            intent=tool_name,
            pending_approval={
                "action_id": held.action_id,
                "tool": tool_name,
                "summary": tool.summary,
                "arguments": arguments,
                "reason": held.decision.get("reason"),
            },
        )
    except governed.ToolDenied as denied:
        return _denied_reply(denied, tool_name, session, asked_at)

    return _action_result_reply(call, session, asked_at)


def _run_approved(
    conn: Any, action_id: str, session: str, asked_at: str,
) -> dict[str, Any]:
    stored = db.get_governed_action(conn, governed.COPILOT_SYSTEM_ID, action_id)
    request = (stored or {}).get("request") or {}
    tool_name = request.get("capability_name")
    if tool_name not in IMPLEMENTATIONS:
        return _reply(
            f"No approved Copilot action `{action_id}` to run.",
            session, asked_at, intent="approved_action",
        )
    # Replay exactly what was approved, read from the stored action rather
    # than rebuilt from the current request.
    arguments = governed.approved_arguments(conn, action_id)
    try:
        call = governed.call_tool(
            conn, tool_name, arguments, IMPLEMENTATIONS[tool_name],
            session_id=session, approved_action_id=action_id,
        )
    except governed.ToolDenied as denied:
        return _denied_reply(denied, tool_name, session, asked_at)
    return _action_result_reply(call, session, asked_at)


def _action_result_reply(
    call: dict[str, Any], session: str, asked_at: str,
) -> dict[str, Any]:
    tool_name = call["tool"]
    result = call["result"]

    if tool_name == "run_assessment":
        counts = result.get("requirement_counts") or {}
        lifecycle = result.get("finding_lifecycle") or {}
        text = (
            f"Reassessed **{result['system_id']}** - overall "
            f"**{result['overall_status']}** (`{result['assessment_id']}`).\n\n"
            f"- {counts.get('pass', 0)} pass, {counts.get('fail', 0)} fail, "
            f"{counts.get('insufficient_evidence', 0) + counts.get('not_assessed', 0)} undetermined\n"
            f"- findings: {len(lifecycle.get('opened') or [])} new, "
            f"{len(lifecycle.get('recurring') or [])} recurring, "
            f"{len(lifecycle.get('resolved') or [])} resolved"
        )
    elif tool_name == "sync_framework_sources":
        lines = [f"Checked {result['checked']} framework source(s).", ""]
        for item in result.get("results", []):
            lines.append(
                f"- **{item['source_id']}** - {item['status']}"
                + (f", version {item['framework_version']}"
                   if item.get("framework_version") else "")
                + (f" ({item['error'][:90]})" if item.get("error") else "")
            )
        text = "\n".join(lines)
    else:
        text = result.get("message") or f"`{tool_name}` completed."

    return _reply(
        text, session, asked_at, intent=tool_name,
        tool_calls=[{
            "tool": tool_name,
            "action_id": call["action_id"],
            "verdict": call["verdict"],
        }],
        followups=["What should I fix first?", "What is my overall status?"],
    )


def _denied_reply(
    denied: governed.ToolDenied, tool_name: str, session: str, asked_at: str,
) -> dict[str, Any]:
    decision = denied.decision
    return _reply(
        f"I am not permitted to run `{tool_name}` right now.\n\n"
        f"Policy decision: **{decision.get('verdict')}** - "
        f"_{decision.get('reason')}_ (`{decision.get('reason_code')}`)\n\n"
        f"This is Agent7 governing its own assistant: the call was refused "
        f"before it ran, and the refusal is recorded in Governed Actions "
        f"under `{governed.COPILOT_SYSTEM_ID}`.",
        session, asked_at, intent=tool_name, denied=decision,
    )


def _reply(
    answer: str,
    session: str,
    asked_at: str,
    *,
    intent: str,
    citations: list[dict[str, str]] | None = None,
    followups: list[str] | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    pending_approval: dict[str, Any] | None = None,
    denied: dict[str, Any] | None = None,
    narrated: bool = False,
    model: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session,
        "asked_at": asked_at,
        "intent": intent,
        "answer": answer,
        "citations": citations or [],
        "followups": followups or [],
        "tool_calls": tool_calls or [],
        "pending_approval": pending_approval,
        "denied": denied,
        "narrated": narrated,
        "model": model,
        "governed_by": governed.COPILOT_SYSTEM_ID,
    }


def status() -> dict[str, Any]:
    """What the Copilot is and how it is constrained."""
    conn = db.connect()
    try:
        governed.ensure_registered(conn)
        pending = governed.pending_approvals(conn)
        switches = db.list_kill_switches(conn, governed.COPILOT_SYSTEM_ID)
        actions = db.action_summary_counts(conn, governed.COPILOT_SYSTEM_ID)
    finally:
        conn.close()
    return {
        "system_id": governed.COPILOT_SYSTEM_ID,
        "llm": LlmConfig().describe(),
        "capabilities": [tool.describe() for tool in TOOLS.values()],
        "pending_approvals": pending,
        "kill_switches": [
            {
                "kill_switch_id": s["kill_switch_id"],
                "enabled": s.get("enabled"),
                "targets": s.get("target_capabilities"),
            }
            for s in switches
        ],
        "action_counts": actions,
        "governance_note": (
            "The Copilot runs as a governed system. Every tool call is "
            "authorised by the same engine that governs your agents, appears "
            "in Governed Actions, and can be stopped with a kill switch. "
            "Anything that writes is held until a person approves it."
        ),
    }
