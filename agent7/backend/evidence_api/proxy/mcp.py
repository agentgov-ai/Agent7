"""MCP proxy: JSON-RPC 2.0 handler behind ``POST /mcp``.

Supported methods:

* ``tools/list`` returns only tools an operator has approved for the caller's
  system. With no approved ACAP it returns an empty list (fail closed).
* ``tools/call`` runs the gateway pre-checks, then the shared ACAP decision,
  and forwards to the downstream URL only on ALLOW. A REQUIRE_APPROVAL verdict
  is held until a human approves the exact action (see ``store.create_approval``).

Nothing reaches a downstream tool unless a decision was recorded first.
"""
from __future__ import annotations

import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from ..enforcement import VERDICT_ALLOW, VERDICT_REQUIRE_APPROVAL
from . import guardrails, policy, store, upstream

JSONRPC = "2.0"
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_DENIED = -32001
ERR_APPROVAL_REQUIRED = -32002
ERR_UPSTREAM = -32003

ACTION_TYPE = "mcp.tool_call"
TOOL_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


def _result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC, "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data:
        error["data"] = data
    return {"jsonrpc": JSONRPC, "id": req_id, "error": error}


def handle(conn: Any, claims: dict[str, Any], message: Any) -> dict[str, Any]:
    """Handle one JSON-RPC request for the system named in the verified token."""
    if not isinstance(message, dict) or message.get("jsonrpc") != JSONRPC or not isinstance(message.get("method"), str):
        return _error(None, ERR_INVALID_REQUEST, "not a JSON-RPC 2.0 request")
    req_id = message.get("id")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(req_id, ERR_INVALID_PARAMS, "params must be an object")
    system_id = str(claims["system_id"])
    cred = str(claims.get("cred") or "")  # the calling agent: each credential is one agent
    method = message["method"]

    if method == "tools/list":
        if policy.gateway_acap_problem(conn, system_id) is not None:
            return _result(req_id, {"tools": []})
        tools = [t for t in store.list_tools(conn, system_id, approved_only=True)
                 if _agent_may_call(t, cred)]
        return _result(req_id, {"tools": [
            {"name": t["tool_name"], "inputSchema": t["input_schema"]} for t in tools
        ]})
    if method == "tools/call":
        return _tools_call(conn, system_id, req_id, params, cred)
    return _error(req_id, ERR_METHOD_NOT_FOUND, f"method '{method}' is not supported")


def _deny(conn: Any, system_id: str, req_id: Any, name: str, a_hash: str, reason_code: str,
          reason: str, *, code: int = ERR_DENIED) -> dict[str, Any]:
    decision = policy.gateway_decision(system_id, "DENY", reason, reason_code)
    policy.record_decision(conn, system_id=system_id, action_id=decision["action_id"], capability_name=name,
                           action_type=ACTION_TYPE, arguments_hash=a_hash, decision=decision)
    return _error(req_id, code, reason, {"decision_id": decision["decision_id"], "reason_code": reason_code})


def _agent_may_call(tool: dict[str, Any], cred: str) -> bool:
    allowed = tool.get("allowed_credentials")
    return allowed is None or cred in allowed


def _tools_call(conn: Any, system_id: str, req_id: Any, params: dict[str, Any], cred: str) -> dict[str, Any]:
    name = params.get("name")
    arguments = params.get("arguments", {})
    approval_id = params.get("approval_id")
    if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
        # Do not echo the value: it is caller-controlled and would be stored in the audit trail.
        return _error(req_id, ERR_INVALID_PARAMS, "params.name is required and must be a valid tool name")
    if not isinstance(arguments, dict):
        return _error(req_id, ERR_INVALID_PARAMS, "params.arguments must be an object")
    if approval_id is not None and not isinstance(approval_id, str):
        return _error(req_id, ERR_INVALID_PARAMS, "params.approval_id must be a string")

    a_hash = policy.action_hash(system_id, name, arguments)
    tool = store.get_tool(conn, system_id, name)
    if tool is None:
        return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_UNKNOWN_TOOL,
                     f"Tool '{name}' is not registered for this system")
    if tool["status"] == "denied":
        return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_TOOL_DENIED,
                     f"Tool '{name}' has been denied by an operator")
    if tool["status"] != "approved":
        return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_TOOL_NOT_APPROVED,
                     f"Tool '{name}' is registered but not approved")
    if not _agent_may_call(tool, cred):
        return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_AGENT_NOT_AUTHORIZED,
                     f"This agent is not authorized to call tool '{name}'")
    limit = tool.get("max_calls_per_hour")
    if limit:
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        if store.recent_allowed_calls(conn, system_id, name, since) >= limit:
            return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_RATE_LIMITED,
                         f"Tool '{name}' has reached its limit of {limit} calls per hour")
    args_scan = guardrails.scan_arguments(arguments)
    if args_scan.deny_kinds:
        return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_GUARDRAIL_PII,
                     f"Arguments contain {' and '.join(args_scan.deny_kinds)} data, which is refused before any "
                     f"downstream call ({guardrails.summary(args_scan)})")
    url_problem = upstream.validate_downstream_url(tool["downstream_url"])
    if url_problem:
        return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_GATEWAY, url_problem)
    schema_error = policy.validate_arguments(tool["input_schema"], arguments)
    if schema_error:
        return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_INVALID_ARGUMENTS,
                     schema_error, code=ERR_INVALID_PARAMS)

    decision = policy.authorize(conn, system_id=system_id, capability_name=name, action_type=ACTION_TYPE,
                                arguments_hash=a_hash)
    verdict = decision["verdict"]
    if verdict == VERDICT_REQUIRE_APPROVAL:
        if approval_id is None:
            # Reuse an open request for the same exact action: a retrying agent must not flood the queue.
            approval = store.find_open_approval(conn, system_id, name, a_hash) or store.create_approval(
                conn,
                approval_id=f"APR-{uuid.uuid4().hex[:16]}",
                system_id=system_id, tool_name=name, action_hash=a_hash,
                argument_keys=policy.argument_keys(arguments),
                requested_by=system_id, action_id=decision["action_id"],
            )
            return _error(req_id, ERR_APPROVAL_REQUIRED,
                          f"Tool '{name}' needs human approval before it can run",
                          {"approval_id": approval["approval_id"], "expires_at": approval["expires_at"],
                           "decision_id": decision["decision_id"]})
        # Check first, then spend atomically: a second concurrent use finds it consumed.
        problem = _approval_problem(conn, approval_id, system_id, name, a_hash)
        if problem is not None or not store.consume_approval(conn, approval_id):
            return _deny(conn, system_id, req_id, name, a_hash, policy.REASON_APPROVAL_INVALID,
                         f"Approval rejected: {problem or 'already used or expired'}")
        # The hold recorded REQUIRE_APPROVAL. This call runs on the approval, so it gets its own
        # ALLOW decision that names the approval, and the outcome links to that decision.
        decision = _approved_decision(conn, system_id, name, a_hash, approval_id)
        verdict = decision["verdict"]
    elif verdict != VERDICT_ALLOW:
        return _error(req_id, ERR_DENIED, decision["reason"],
                      {"decision_id": decision["decision_id"], "reason_code": decision["reason_code"]})

    started = time.monotonic()
    outcome = {"system_id": system_id, "action_id": decision["action_id"],
               "decision_id": decision["decision_id"], "capability": name}
    try:
        reply = upstream.post_json(tool["downstream_url"], {
            "jsonrpc": JSONRPC, "id": req_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
    except upstream.UpstreamError as exc:
        # A failed call may still have run the tool, so the outcome says unknown, not "did not run".
        store.best_effort(conn, store.record_outcome, **outcome, executed=None, status="upstream_error", error_code="upstream_error",
                             duration_ms=_elapsed_ms(started))
        return _error(req_id, ERR_UPSTREAM, str(exc), {"decision_id": decision["decision_id"]})
    if "result" not in reply or not isinstance(reply["result"], dict):
        store.best_effort(conn, store.record_outcome, **outcome, executed=None, status="no_result", error_code="no_result",
                             duration_ms=_elapsed_ms(started))
        return _error(req_id, ERR_UPSTREAM, "downstream tool returned no result", {"decision_id": decision["decision_id"]})
    if reply["result"].get("isError") is True:
        # MCP convention for a failed tool call. Whether it changed anything is unknown.
        store.best_effort(conn, store.record_outcome, **outcome, executed=None, status="tool_error", error_code="tool_error",
                             result_hash=policy.canonical_hash(reply["result"]), duration_ms=_elapsed_ms(started))
    else:
        # Downstream-reported, not independently proven: recorded as reported success.
        store.best_effort(conn, store.record_outcome, **outcome, executed=True, status="downstream_reported_success",
                             result_hash=policy.canonical_hash(reply["result"]), duration_ms=_elapsed_ms(started))
    result = dict(reply["result"])
    result["_meta"] = {"agent7": {"decision_id": decision["decision_id"], "verdict": verdict,
                                  "guardrails": {"flags": args_scan.flags}}}
    return _result(req_id, result)


def _approved_decision(conn: Any, system_id: str, name: str, a_hash: str, approval_id: str) -> dict[str, Any]:
    decision = policy.gateway_decision(system_id, VERDICT_ALLOW,
                                       f"Allowed: human approval {approval_id} was used for this exact action",
                                       policy.REASON_APPROVED_CALL)
    policy.record_decision(conn, system_id=system_id, action_id=decision["action_id"], capability_name=name,
                           action_type=ACTION_TYPE, arguments_hash=a_hash, decision=decision)
    return decision


def _elapsed_ms(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 3)


def _approval_problem(conn: Any, approval_id: str, system_id: str, name: str, a_hash: str) -> str | None:
    """Why an approval cannot authorize this exact call, or None if it can."""
    approval = store.get_approval(conn, approval_id)
    if approval is None:
        return "unknown approval"
    if approval["system_id"] != system_id or approval["tool_name"] != name:
        return "approval is for a different tool or system"
    if approval["action_hash"] != a_hash:
        return "arguments changed since approval; request approval again"
    if approval["status"] == "consumed":
        return "already used"
    if approval["status"] != "approved":
        return f"approval is {approval['status']}"
    expires = datetime.fromisoformat(approval["expires_at"])
    if expires <= datetime.now(timezone.utc):
        return "approval expired"
    return None
