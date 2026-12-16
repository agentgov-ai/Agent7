"""Gateway decisions for Envoy ext_authz.

The decision itself is the existing :func:`enforcement.evaluate_action`
(kill switch -> denied -> not approved -> approval -> allow) and the mode is
the existing :func:`enforcement.resolve_enforcement_mode`, where the dashboard
can only tighten. This module adds only what a gateway needs that an SDK did
not:

* the capability comes from a **route map** (``METHOD /path/{param}``), so an
  unchanged HTTP API can be governed without touching its code;
* **pre-checks** for cases the SDK resolves locally: no backend policy at all,
  unmapped routes, unparseable arguments when argument rules exist;
* **argument rules** (``denied_argument_patterns``) applied to the request
  body using the SDK's own pattern compiler. Values are inspected in memory
  and discarded; only a hash is stored;
* the decision is **applied**: in enforce mode anything but ALLOW is a 403,
  which Envoy (``failure_mode_allow: false``) turns into a refused request.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any
from urllib.parse import parse_qsl

from .. import db
from ..enforcement import (
    REASON_ALLOWED_BY_POLICY,
    VERDICT_ALLOW,
    VERDICT_DENY,
    VERDICT_REQUIRE_APPROVAL,
    _decision,
    _latest_acap,
    evaluate_action,
    resolve_enforcement_mode,
)
from ..validation import SCHEMA_PATH  # noqa: F401  (puts agent7/sdk on sys.path)
from ai_governance.enforcement import _compile_patterns  # noqa: E402
from . import catalog, store
from .config import match_route
from .pipeline import TRUST_AGENT7, hash_value, stable_id, stamp

REASON_NO_BACKEND_POLICY = "no_backend_policy"
REASON_UNMAPPED_ROUTE = "unmapped_route"
REASON_ARGUMENT_PATTERN_DENIED = "argument_pattern_denied"
REASON_ARGUMENTS_UNINSPECTABLE = "arguments_uninspectable"
REASON_BODY_TOO_LARGE = "body_too_large"

APPLIED_ALLOWED = "allowed"
APPLIED_BLOCKED = "blocked"
APPLIED_BLOCKED_APPROVAL = "blocked_pending_approval"
APPLIED_WOULD_BLOCK = "would_block"

_ID_SEGMENT = re.compile(
    r"^(\d+|[0-9a-fA-F-]{16,}|.*@.*|.{33,})$"
)


def redact_path(path: str) -> str:
    """Replace segments that look like identifiers or personal data with {id}.

    Unmapped request paths are stored only in this redacted form (plus a
    keyed hash); a raw path can carry emails, phone numbers or record ids.
    """
    parts = path.split("?", 1)[0].split("/")
    return "/".join("{id}" if p and _ID_SEGMENT.match(p) else p[:40] for p in parts)[:200]


_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_SAFE_HEADER = re.compile(r"^[A-Za-z0-9._:@/-]{1,120}$")
MAX_PATTERN_LENGTH = 300
MAX_FLATTENED_VALUES = 500
MAX_VALUE_CHARS = 4096


class _Truncated(Exception):
    """Arguments exceeded what can be inspected completely."""


def _clean_header(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    return value if _SAFE_HEADER.match(value) else None


def _flatten(value: Any, out: list[str]) -> None:
    """Collect every key and scalar leaf; nested arguments must not hide from rules.

    Inspection is all-or-nothing: if anything would have to be skipped (too
    many values, a value too long to scan), ``_Truncated`` is raised and the
    caller treats the arguments as uninspectable, which is denied whenever
    argument rules exist. Partial inspection would be a fail-open path.
    """
    if len(out) >= MAX_FLATTENED_VALUES:
        raise _Truncated()
    if isinstance(value, dict):
        for key, item in value.items():
            _flatten(str(key), out)
            _flatten(item, out)
    elif isinstance(value, list):
        for item in value:
            _flatten(item, out)
    elif value is not None:
        text = value if isinstance(value, str) else str(value)
        if len(text) > MAX_VALUE_CHARS:
            raise _Truncated()
        out.append(text)


def _capability_entry(acap: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    if not acap:
        return None
    for key in ("allowed_capabilities", "denied_capabilities"):
        for cap in acap.get(key) or []:
            if cap.get("name") == name:
                return cap
    return None


def _match_patterns(cap: dict[str, Any] | None, values: list[str]) -> str | None:
    if not cap or not cap.get("denied_argument_patterns"):
        return None
    patterns = [p for p in cap["denied_argument_patterns"]
                if len(str((p or {}).get("pattern") if isinstance(p, dict) else p)) <= MAX_PATTERN_LENGTH]
    for pattern_id, pattern in _compile_patterns(patterns):
        compiled = re.compile(pattern)
        for text in values:
            if compiled.search(text):
                return pattern_id
    return None


def decide(
    conn: Any,
    integration: dict[str, Any],
    *,
    method: str,
    path: str,
    query: str,
    headers: Any,
    body: bytes,
) -> dict[str, Any]:
    """Evaluate one gateway request and record it. Returns status + headers + body."""
    system_id = integration["system_id"]
    cfg = integration.get("config") or {}
    method = method.upper()
    request_id = _clean_header(headers.get("x-request-id")) or f"agent7-{uuid.uuid4().hex}"
    agent_id = _clean_header(headers.get("x-agent-id"))
    trace_id = span_id = None
    tp = _TRACEPARENT.match((headers.get("traceparent") or "").strip().lower())
    if tp:
        trace_id, span_id = tp.group(1), tp.group(2)
    body_hash = hash_value(body.decode("utf-8", "replace")) if body else None
    action_id = f"ACT-{uuid.uuid4().hex[:16]}"

    route = match_route(cfg.get("route_map") or [], method, path)
    acap = _latest_acap(conn, system_id)
    safe_path = redact_path(path)
    path_hash = hash_value(path)
    capability_name = route["capability"] if route else f"unmapped:{method} {safe_path}"
    cap = _capability_entry(acap, capability_name) if route else None
    capability_id = cap.get("capability_id") if cap else None
    action_type = (cap or {}).get("action_type") or (cap or {}).get("suggested_action_type") or "unknown"
    if action_type not in ("read", "write", "communicate", "execute"):
        action_type = "unknown"

    # Arguments: JSON body, query string and path parameters. Inspected in
    # memory only; the stored request carries a hash, never the values.
    values: list[str] = []
    uninspectable = False
    encoding = (headers.get("content-encoding") or "identity").strip().lower()
    try:
        _flatten(list((route or {}).get("params", {}).values()), values)
        _flatten([[k, v] for k, v in parse_qsl(query, keep_blank_values=True)], values)
        if body:
            if encoding not in ("", "identity"):
                uninspectable = True
            else:
                _flatten(json.loads(body), values)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, _Truncated):
        uninspectable = True
    arguments_hash = hash_value({"query": query, "body": body_hash, "params": (route or {}).get("params")})

    action = {
        "action_id": action_id,
        "system_id": system_id,
        "deployment_id": integration.get("deployment_id"),
        "environment": integration.get("environment"),
        "agent_id": agent_id,
        "capability_id": capability_id,
        "capability_name": capability_name,
        "action_type": action_type,
        # The gateway asks for the weakest mode; only the dashboard override
        # tightens it, so an operator controls posture without redeploying.
        "enforcement_mode": "observe",
        "trace_id": trace_id,
        "parent_span_id": span_id,
        "arguments_hash": arguments_hash,
        "external_side_effect": (cap or {}).get("external_side_effect"),
        "request_source": "gateway",
        "integration_id": integration["integration_id"],
        "http_method": method,
        "http_route": (route or {}).get("path"),
        "request_id": request_id,
    }

    # --- pre-checks (gateway-only cases), then the shared evaluator -------
    vid = (acap or {}).get("acap_version_id")
    vnum = (acap or {}).get("version_number")
    if len(body) > int(cfg.get("max_body_bytes") or 8192):
        decision = _decision(action_id, VERDICT_DENY, "Request body exceeds the inspectable limit",
                             REASON_BODY_TOO_LARGE, acap_version_id=vid, acap_version_number=vnum)
    elif acap is None:
        decision = _decision(
            action_id, VERDICT_DENY,
            "No approved ACAP exists for this system; the gateway has no local manifest to defer to",
            REASON_NO_BACKEND_POLICY,
        )
    elif route is None:
        verdict = VERDICT_DENY if cfg.get("unmapped_policy", "deny") == "deny" else VERDICT_ALLOW
        decision = _decision(action_id, verdict,
                             f"{method} {safe_path} is not mapped to any capability", REASON_UNMAPPED_ROUTE,
                             acap_version_id=vid, acap_version_number=vnum)
        store.record_discovered_route(conn, system_id, method, safe_path, "gateway")
    else:
        decision = evaluate_action(conn, action)
        if decision["verdict"] == VERDICT_ALLOW and decision["reason_code"] == REASON_ALLOWED_BY_POLICY:
            has_rules = bool((cap or {}).get("denied_argument_patterns"))
            if has_rules and uninspectable:
                decision = _decision(action_id, VERDICT_DENY,
                                     "Argument rules exist but the request body could not be inspected",
                                     REASON_ARGUMENTS_UNINSPECTABLE, matched_capability_id=capability_id,
                                     acap_version_id=vid, acap_version_number=vnum)
            else:
                matched = _match_patterns(cap, values)
                if matched:
                    decision = _decision(action_id, VERDICT_DENY,
                                         f"Argument matched denied pattern '{matched}'",
                                         REASON_ARGUMENT_PATTERN_DENIED, matched_capability_id=capability_id,
                                         acap_version_id=vid, acap_version_number=vnum)
                    decision["matched_pattern_id"] = matched
    decision["decided_by"] = "backend_gateway"

    mode_info = resolve_enforcement_mode(conn, system_id, "observe")
    mode = mode_info["mode"]
    verdict = decision["verdict"]
    if verdict == VERDICT_ALLOW:
        applied = APPLIED_ALLOWED
    elif mode == "enforce":
        applied = APPLIED_BLOCKED_APPROVAL if verdict == VERDICT_REQUIRE_APPROVAL else APPLIED_BLOCKED
    else:
        applied = APPLIED_WOULD_BLOCK

    action["requested_enforcement_mode"] = "observe"
    action["enforcement_mode"] = mode
    db.insert_governed_action(conn, action)
    db.insert_action_decision(conn, decision, system_id=system_id)

    event_id = stable_id("ev-gw", integration["integration_id"], request_id, method, path, body_hash or "")
    blocked = applied in (APPLIED_BLOCKED, APPLIED_BLOCKED_APPROVAL)
    event = {
        "event_id": event_id,
        "timestamp": decision["created_at"],
        "event_type": "action_decision",
        "trace_id": trace_id or request_id,
        "span_id": span_id or stable_id("sp", request_id)[3:19],
        "component": {"kind": "gateway", "name": cfg.get("enforcement_point") or "envoy_ext_authz"},
        "tool": {"name": capability_name[:120], "action_type": action_type, "arguments_hash": arguments_hash},
        "source": {"type": "gateway"},
        "outcome": {"status": "success"},
        "correlation_id": request_id,
        "resource": {"http_method": method, "http_route": (route or {}).get("path") or safe_path,
                     "path_hash": path_hash},
        "decision": {
            "decision_id": decision["decision_id"],
            "action_id": action_id,
            "verdict": verdict,
            "reason_code": decision["reason_code"],
            "reason": decision.get("reason"),
            "matched_capability_id": decision.get("matched_capability_id"),
            "matched_pattern_id": decision.get("matched_pattern_id"),
            "kill_switch_id": decision.get("kill_switch_id"),
            "acap_version_id": decision.get("acap_version_id"),
            "policy_version": decision.get("acap_version_id") or (
                f"kill_switch:{decision['kill_switch_id']}" if decision.get("kill_switch_id") else None),
            "enforcement_point": cfg.get("enforcement_point") or "envoy_ext_authz",
            "mode": mode,
            "mode_source": mode_info["source"],
            "applied": applied,
        },
    }
    if agent_id:
        # Supplied by the caller in a header: an assertion, not an identity.
        event["actor"] = {"agent_id": agent_id, "identity_type": "self_asserted_header"}
    # Agent7 reporting its own decision is "evaluated". The "enforced" class
    # is earned only by the gateway's access log confirming the refusal.
    stamp(event, integration, evidence_class=catalog.EVIDENCE_EVALUATED,
          transport="envoy_ext_authz_http", trust=TRUST_AGENT7)
    from .pipeline import ingest

    ingest(conn, integration, [event])

    # No action record yet: a 403 from Agent7 is a decision, not proof that
    # the request was stopped. Envoy's access log (UAEX) writes the record.

    store.put_gateway_decision(conn, integration["integration_id"], request_id, action_id, {
        "decision_id": decision["decision_id"],
        "verdict": verdict,
        "applied": applied,
        "mode": mode,
        "tool": capability_name,
        "action_type": action_type,
        "method": method,
        "path_hash": path_hash,
        "route": (route or {}).get("path") or safe_path,
        "trace_id": trace_id or request_id,
        "agent_id": agent_id,
        "arguments_hash": arguments_hash,
        "decided_at": decision["created_at"],
        "event_id": event_id,
        "enforcement_point": cfg.get("enforcement_point") or "envoy_ext_authz",
    })
    store.record_activity(conn, integration["integration_id"], accepted=1)

    response_headers = {
        "x-agent7-decision-id": decision["decision_id"],
        "x-agent7-verdict": verdict,
        "x-agent7-mode": mode,
    }
    if blocked:
        return {
            "status": 403,
            "headers": response_headers,
            "body": {
                "allowed": False,
                "decision_id": decision["decision_id"],
                "verdict": verdict,
                "reason_code": decision["reason_code"],
                "message": "Blocked by Agent7 policy",
            },
            "blocked": True,
            "event_id": event_id,
        }
    return {"status": 200, "headers": response_headers, "body": {"allowed": True,
            "decision_id": decision["decision_id"], "verdict": verdict, "applied": applied},
            "blocked": False, "event_id": event_id}
