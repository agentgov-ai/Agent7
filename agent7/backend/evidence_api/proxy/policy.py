"""Gateway pre-checks shared by the MCP and LLM proxies.

The decision itself is still :func:`enforcement.evaluate_action`, the same
engine the SDK and Envoy use. This module adds only what a gateway must do on
top of it:

* fail closed when a system has no approved ACAP (``evaluate_action`` alone
  returns ALLOW for a system with no governance record, which is right for the
  SDK but wrong for a gateway that sits in front of real systems);
* record every decision, denials included, in the existing governed-action
  tables so the dashboard shows what the proxy saw;
* hash argument values in memory. Values are never stored.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from typing import Any

from .. import db, enforcement
from ..enforcement import VERDICT_DENY, VERDICT_REQUIRE_APPROVAL

REASON_NO_APPROVED_ACAP = "no_approved_acap"
REASON_SYNTHETIC_APPROVAL = "synthetic_approval"
REASON_CAPABILITY_NOT_IN_ACAP = "capability_not_in_acap"
REASON_APPROVED_CALL = "approved_call"
REASON_GUARDRAIL_PII = "guardrail_pii"
REASON_TOOL_DENIED = "tool_denied"
REASON_RATE_LIMITED = "rate_limited"
REASON_AGENT_NOT_AUTHORIZED = "agent_not_authorized"
REASON_UNKNOWN_TOOL = "unknown_tool"
REASON_TOOL_NOT_APPROVED = "tool_not_approved"
REASON_INVALID_ARGUMENTS = "invalid_arguments"
REASON_MODEL_NOT_ALLOWED = "model_not_allowed"
REASON_BUDGET_EXCEEDED = "budget_exceeded"
REASON_AGENT_BUDGET_EXCEEDED = "agent_budget_exceeded"
REASON_NO_ROUTE = "no_route_for_task"
REASON_DEPARTMENT_BUDGET_EXCEEDED = "department_budget_exceeded"
REASON_BUDGET_NOT_CONFIGURED = "budget_not_configured"
REASON_APPROVAL_INVALID = "approval_invalid"
REASON_GATEWAY = "gateway"

DECIDED_BY_GATEWAY = "gateway"


def canonical_hash(value: Any) -> str:
    """Stable SHA-256 over canonical JSON."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def action_hash(system_id: str, tool_name: str, arguments: dict[str, Any]) -> str:
    """Binds an approval to one exact action: system, tool and every argument value."""
    return canonical_hash({"system_id": system_id, "tool_name": tool_name, "arguments": arguments})


def argument_keys(arguments: dict[str, Any]) -> list[str]:
    """Argument names only. Value hashes are not stored: a short value such as a party size is easy to guess from its hash."""
    return sorted(str(key) for key in arguments)


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "number": (int, float),
    "integer": (int,),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> str | None:
    """Check arguments against a small JSON-Schema subset. Returns an error text or None.

    Supported: ``required``, ``properties`` with ``type``, and
    ``additionalProperties: false``. Anything else in the schema is ignored, so
    a tool author should keep schemas to this subset.
    """
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    for key in schema.get("required") or []:
        if key not in arguments:
            return f"missing required argument '{key}'"
    properties = schema.get("properties") or {}
    if schema.get("additionalProperties") is False:
        unknown = sorted(set(arguments) - set(properties))
        if unknown:
            return "unknown argument (not in the tool's schema)"
    for key, value in arguments.items():
        spec = properties.get(key)
        if not spec or "type" not in spec:
            continue
        expected = _JSON_TYPES.get(spec["type"])
        if expected is None:
            return f"unsupported schema type for '{key}'"
        # bool is a subclass of int in Python; keep "integer" from accepting true/false.
        if isinstance(value, bool) and spec["type"] != "boolean":
            return f"argument '{key}' must be {spec['type']}"
        if not isinstance(value, expected):
            return f"argument '{key}' must be {spec['type']}"
    return None


def gateway_decision(system_id: str, verdict: str, reason: str, reason_code: str,
                     action_id: str | None = None) -> dict[str, Any]:
    """A decision the gateway made itself (not from the ACAP engine), same shape as enforcement's."""
    return {
        "decision_id": f"DEC-{uuid.uuid4().hex[:16]}",
        "action_id": action_id or f"ACT-{uuid.uuid4().hex[:16]}",
        "verdict": verdict,
        "reason": reason,
        "reason_code": reason_code,
        "decided_by": DECIDED_BY_GATEWAY,
        "matched_capability_id": None,
        "kill_switch_id": None,
        "matched_pattern_id": None,
        "acap_version_id": None,
        "acap_version_number": None,
        "policy_version_id": None,
        "approval_required": verdict == VERDICT_REQUIRE_APPROVAL,
        "system_id": system_id,
    }


def gateway_acap_problem(conn: sqlite3.Connection, system_id: str) -> str | None:
    """Why the gateway cannot authorize anything for this system, or None.

    An ACAP built from synthetic-seed reviews is not human approval (CLAUDE.md), so
    the gateway fails closed on it, the same as on no ACAP at all.
    """
    acap = enforcement._latest_acap(conn, system_id)
    if acap is None:
        return REASON_NO_APPROVED_ACAP
    summary = acap.get("review_summary")
    # A missing marker is unknown provenance, not clean: fail closed.
    if not isinstance(summary, dict) or "synthetic_review_count" not in summary:
        return REASON_SYNTHETIC_APPROVAL
    if int(summary.get("synthetic_review_count") or 0):
        return REASON_SYNTHETIC_APPROVAL
    return None


def approved_capability_names(conn: sqlite3.Connection, system_id: str) -> set[str]:
    """Capability names the latest ACAP lists as allowed."""
    acap = enforcement._latest_acap(conn, system_id) or {}
    return {str(c["name"]) for c in acap.get("allowed_capabilities") or [] if c.get("name")}


_ACAP_PROBLEM_TEXT = {
    REASON_NO_APPROVED_ACAP: "No approved ACAP exists for this system; the gateway fails closed.",
    REASON_SYNTHETIC_APPROVAL: "The latest ACAP has synthetic-seed or unknown review provenance, which is not human "
                               "approval; the gateway fails closed.",
}


def authorize(conn: sqlite3.Connection, *, system_id: str, capability_name: str, action_type: str,
              arguments_hash: str, approval_required_hint: bool = False) -> dict[str, Any]:
    """Run the gateway pre-checks, then the shared ACAP decision, and record the result.

    Returns the decision dict. Its ``action_id`` ties the proxy call to the
    governed-action row written here.
    """
    action_id = f"ACT-{uuid.uuid4().hex[:16]}"
    problem = gateway_acap_problem(conn, system_id)
    if problem is not None:
        decision = gateway_decision(system_id, VERDICT_DENY, _ACAP_PROBLEM_TEXT[problem], problem, action_id)
    else:
        request = {
            "action_id": action_id,
            "system_id": system_id,
            "capability_name": capability_name,
            "action_type": action_type,
            "arguments_hash": arguments_hash,
            "approval_required": approval_required_hint,
            "enforcement_mode": "enforce",
        }
        decision = enforcement.evaluate_action(conn, request)
        decision["system_id"] = system_id
        if capability_name not in approved_capability_names(conn, system_id):
            # The shared engine can match a review row the latest ACAP never listed. The gateway will not.
            decision = gateway_decision(system_id, VERDICT_DENY,
                                        "This capability is not on the latest approved ACAP; the gateway fails closed.",
                                        REASON_CAPABILITY_NOT_IN_ACAP, action_id)
    record_decision(conn, system_id=system_id, action_id=action_id, capability_name=capability_name,
                    action_type=action_type, arguments_hash=arguments_hash, decision=decision)
    return decision


def record_decision(conn: sqlite3.Connection, *, system_id: str, action_id: str, capability_name: str,
                    action_type: str, arguments_hash: str, decision: dict[str, Any]) -> None:
    """Write the governed-action and decision rows. Argument values are never included."""
    db.insert_governed_action(conn, {
        "action_id": action_id,
        "system_id": system_id,
        "capability_name": capability_name,
        "action_type": action_type,
        "enforcement_mode": "enforce",
        "requested_enforcement_mode": "enforce",
        "arguments_hash": arguments_hash,
        "approval_required": bool(decision.get("approval_required")),
    })
    db.insert_action_decision(conn, {**decision, "action_id": action_id}, system_id=system_id)
