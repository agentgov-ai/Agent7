"""Runs the Copilot's tool calls through Agent7's own enforcement engine.

The Copilot is an AI agent that reads and writes governance data, which makes
it exactly the kind of thing this platform exists to govern. So it is not
special-cased: it registers as a system, its tools are capabilities, and every
call goes through :func:`evaluate_action` before it runs and is recorded
afterwards.

What that buys, concretely:

* the Copilot's activity appears in Governed Actions beside every other agent;
* a kill switch aimed at ``sync_framework_sources`` stops it immediately,
  with no code change and no redeploy;
* a write the Copilot proposes is held at ``REQUIRE_APPROVAL`` until a person
  commits it, so the assistant can never silently mutate the record;
* if the Copilot misbehaves, the evidence of that is in the same place as the
  evidence for everything else.

The decision is taken *before* the function runs. A DENY means the function is
never called -- not called and then discarded.
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from .. import db
from ..enforcement import (
    VERDICT_ALLOW,
    VERDICT_DENY,
    VERDICT_REQUIRE_APPROVAL,
    evaluate_action,
    resolve_enforcement_mode,
)
from .catalog import COPILOT_AGENT_ID, COPILOT_SYSTEM_ID, TOOLS, capabilities

logger = logging.getLogger(__name__)

#: Enforcement posture the Copilot asks for. Enforce means a DENY really
#: stops the call, which is the only honest setting for an assistant that
#: ships inside the thing it is governed by.
COPILOT_MODE = "enforce"

_registered = False


def ensure_registered(conn: Any, *, force: bool = False) -> dict[str, Any]:
    """Make the Copilot a governed system with a reviewed capability set.

    Idempotent, and cheap enough to call on every request. Registration is
    discovery plus review, exactly as for a scanned application -- there is no
    private path for our own agent.
    """
    global _registered
    if _registered and not force:
        return {"registered": True, "cached": True}

    discovery = db.get_discovery(conn, COPILOT_SYSTEM_ID)
    declared = capabilities()
    existing = {c["capability_id"] for c in (discovery or {}).get("capabilities", [])}
    if discovery and existing == {c["capability_id"] for c in declared}:
        _registered = True
        return {"registered": True, "cached": False, "upload_id": discovery["upload_id"]}

    upload_id = f"copilot-{uuid.uuid4().hex[:12]}"
    db.insert_discovery_upload(
        conn, upload_id, COPILOT_SYSTEM_ID,
        "assistant-catalog/1.0", "1.0", "declared",
        len(declared), 0,
        '{"source": "declared_catalog"}', None,
    )
    db.insert_capabilities(conn, upload_id, COPILOT_SYSTEM_ID, declared)
    _registered = True
    logger.info("registered Agent7 Copilot with %d capabilities", len(declared))
    return {"registered": True, "cached": False, "upload_id": upload_id}


class ToolDenied(RuntimeError):
    """Policy refused the call. The function was not run."""

    def __init__(self, decision: dict[str, Any]) -> None:
        super().__init__(decision.get("reason") or "denied by policy")
        self.decision = decision


class ApprovalRequired(RuntimeError):
    """The call is authorised in principle but needs a person to commit it."""

    def __init__(self, decision: dict[str, Any], action_id: str) -> None:
        super().__init__(decision.get("reason") or "approval required")
        self.decision = decision
        self.action_id = action_id


def _argument_digest(arguments: dict[str, Any]) -> str:
    import hashlib
    import json

    return hashlib.sha256(
        json.dumps(arguments, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]


def call_tool(
    conn: Any,
    tool_name: str,
    arguments: dict[str, Any],
    implementation: Callable[..., Any],
    *,
    session_id: str | None = None,
    approved_action_id: str | None = None,
) -> dict[str, Any]:
    """Authorise, run and record one Copilot tool call.

    ``approved_action_id`` replays a call a person has since approved; the
    approval is re-checked against the stored decision rather than trusted
    from the caller, so an approval cannot be asserted into existence.
    """
    tool = TOOLS.get(tool_name)
    if tool is None:
        raise ToolDenied({
            "verdict": VERDICT_DENY,
            "reason": f"'{tool_name}' is not a declared Copilot capability",
            "reason_code": "unknown_capability",
        })

    ensure_registered(conn)

    action_id = approved_action_id or f"ACT-{uuid.uuid4().hex[:16]}"
    request = {
        "action_id": action_id,
        "system_id": COPILOT_SYSTEM_ID,
        "agent_id": COPILOT_AGENT_ID,
        "deployment_id": "agent7-local",
        "environment": "local",
        "capability_id": tool.capability_id,
        "capability_name": tool.name,
        "module_path": "agent7.backend.evidence_api.assistant.tools",
        "action_type": tool.action_type,
        "enforcement_mode": COPILOT_MODE,
        "requested_enforcement_mode": COPILOT_MODE,
        "session_id": session_id,
        "arguments_hash": _argument_digest(arguments),
        "external_side_effect": tool.external_side_effect,
        "approval_required": tool.approval_required,
        "created_at": datetime.now(timezone.utc).isoformat(),
        # Stored so an approval can only ever replay the exact call that was
        # shown to the approver. Taking arguments from the later request
        # would let an approval for one system be redirected at another.
        "tool_arguments": arguments,
    }

    if approved_action_id:
        decision = _replay_approved(conn, approved_action_id, tool)
    else:
        decision = evaluate_action(conn, request)
        mode = resolve_enforcement_mode(conn, COPILOT_SYSTEM_ID, COPILOT_MODE)
        request["enforcement_mode"] = mode["mode"]
        request["requested_enforcement_mode"] = mode["sdk_mode"]
        request.setdefault("action_id", decision["action_id"])
        action_id = request["action_id"]
        db.insert_governed_action(conn, request)
        db.insert_action_decision(conn, decision, system_id=COPILOT_SYSTEM_ID)

    verdict = decision.get("verdict")
    if verdict == VERDICT_DENY:
        _record(conn, action_id, decision, executed=False, status="denied_blocked")
        raise ToolDenied(decision)
    if verdict == VERDICT_REQUIRE_APPROVAL and not approved_action_id:
        # Held, not executed. The function has not run.
        _record(conn, action_id, decision, executed=False, status="awaiting_approval")
        raise ApprovalRequired(decision, action_id)

    started = time.monotonic()
    try:
        result = implementation(**arguments)
    except Exception as exc:
        _record(
            conn, action_id, decision, executed=True, status="error",
            duration_ms=(time.monotonic() - started) * 1000,
            error_type=type(exc).__name__,
        )
        raise
    _record(
        conn, action_id, decision, executed=True, status="executed",
        duration_ms=(time.monotonic() - started) * 1000,
    )
    return {
        "tool": tool_name,
        "action_id": action_id,
        "verdict": verdict,
        "arguments": arguments,
        "result": result,
    }


def approved_arguments(conn: Any, action_id: str) -> dict[str, Any]:
    """The arguments a person actually approved, read back from the record."""
    stored = db.get_governed_action(conn, COPILOT_SYSTEM_ID, action_id)
    request = (stored or {}).get("request") or {}
    return dict(request.get("tool_arguments") or {})


def _replay_approved(conn: Any, action_id: str, tool: Any) -> dict[str, Any]:
    """Re-check a held action against what was actually approved.

    The approval lives in the database, not in the request, so a caller
    cannot grant themselves one by asserting it.
    """
    stored = db.get_governed_action(conn, COPILOT_SYSTEM_ID, action_id)
    if stored is None:
        raise ToolDenied({
            "verdict": VERDICT_DENY,
            "reason": f"no held action {action_id} for this system",
            "reason_code": "unknown_action",
        })
    request = stored.get("request") or {}
    if request.get("capability_name") != tool.name:
        raise ToolDenied({
            "verdict": VERDICT_DENY,
            "reason": (
                f"action {action_id} was held for "
                f"'{request.get('capability_name')}', not '{tool.name}'"
            ),
            "reason_code": "approval_mismatch",
        })
    record = stored.get("record") or {}
    if record.get("execution_status") != "approved":
        raise ToolDenied({
            "verdict": VERDICT_DENY,
            "reason": (
                f"action {action_id} has not been approved "
                f"(status: {record.get('execution_status') or 'unknown'})"
            ),
            "reason_code": "not_approved",
        })
    return {
        "action_id": action_id,
        "verdict": VERDICT_ALLOW,
        "reason": "replaying an action approved by a person",
        "reason_code": "human_approved",
        "decision_id": (stored.get("decision") or {}).get("decision_id"),
        "decided_by": "human_approval",
    }


def approve_action(conn: Any, action_id: str, approved_by: str) -> dict[str, Any]:
    """Mark a held Copilot action as approved by a person."""
    stored = db.get_governed_action(conn, COPILOT_SYSTEM_ID, action_id)
    if stored is None:
        raise ToolDenied({
            "verdict": VERDICT_DENY,
            "reason": f"no held action {action_id}",
            "reason_code": "unknown_action",
        })
    request = stored.get("request") or {}
    db.upsert_action_record(conn, {
        "record_id": f"REC-{uuid.uuid4().hex[:12]}",
        "action_id": action_id,
        "decision_id": (stored.get("decision") or {}).get("decision_id"),
        "system_id": COPILOT_SYSTEM_ID,
        "executed": False,
        "execution_status": "approved",
        "approved_by": approved_by,
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "request": request,
    })
    return {
        "action_id": action_id,
        "capability_name": request.get("capability_name"),
        "approved_by": approved_by,
        "status": "approved",
    }


def pending_approvals(conn: Any) -> list[dict[str, Any]]:
    """Copilot actions waiting on a person."""
    held: list[dict[str, Any]] = []
    for action in db.list_governed_actions(conn, COPILOT_SYSTEM_ID, limit=100):
        if action.get("execution_status") == "awaiting_approval":
            held.append({
                "action_id": action["action_id"],
                "capability_name": action.get("capability_name"),
                "reason": action.get("reason"),
                "created_at": action.get("created_at"),
            })
    return held


def _record(
    conn: Any,
    action_id: str,
    decision: dict[str, Any],
    *,
    executed: bool,
    status: str,
    duration_ms: float | None = None,
    error_type: str | None = None,
) -> None:
    db.upsert_action_record(conn, {
        "record_id": f"REC-{uuid.uuid4().hex[:12]}",
        "action_id": action_id,
        "decision_id": decision.get("decision_id"),
        "system_id": COPILOT_SYSTEM_ID,
        "executed": executed,
        "execution_status": status,
        "would_have_blocked": decision.get("verdict") == VERDICT_DENY,
        "duration_ms": round(duration_ms, 2) if duration_ms is not None else None,
        "error_type": error_type,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
