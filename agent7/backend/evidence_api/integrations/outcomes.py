"""What actually happened after a gateway decision.

Agent7 decides; Envoy applies. These are two different facts, and only the
second says whether the tool ran. The evidence for it is Envoy's own access
log, delivered through the collector:

* ``UAEX`` response flag  -> Envoy refused the request because ext_authz said
  no. The block is confirmed by the enforcement point itself.
* an upstream host + response code -> Envoy forwarded the request and the
  application answered. Execution is *gateway observed* (the request reached
  the app); what the app did internally is still not known.

Every outcome updates the existing ``action_records`` row, so the framework
evaluator ``denied_actions_blocked`` judges real outcomes, and a DENY that was
forwarded anyway (a leak) flips the record to executed=True.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from . import catalog, store
from .pipeline import TRUST_GATEWAY_OBSERVED, stable_id, stamp

# Execution statuses (existing SDK values reused where they mean the same thing).
STATUS_ALLOWED_EXECUTED = "allowed_executed"
STATUS_DENIED_BLOCKED = "denied_blocked"
STATUS_APPROVAL_BLOCKED = "approval_required_blocked"
STATUS_SHADOW_ALLOWED = "shadow_allowed"
STATUS_OBSERVE_ONLY = "observe_only"
STATUS_DENIED_BUT_FORWARDED = "denied_but_forwarded"
STATUS_REJECTED_BY_APP = "rejected_by_application"
STATUS_NOT_FORWARDED = "not_forwarded"


def write_action_record(
    conn: sqlite3.Connection,
    *,
    system_id: str,
    action_id: str,
    decision_id: str | None,
    executed: bool,
    execution_status: str,
    would_have_blocked: bool | None,
    event_ids: list[str],
    extra: dict[str, Any] | None = None,
) -> None:
    db.upsert_action_record(conn, {
        "record_id": stable_id("REC", system_id, action_id),
        "action_id": action_id,
        "decision_id": decision_id,
        "system_id": system_id,
        "executed": executed,
        "execution_status": execution_status,
        "would_have_blocked": would_have_blocked,
        "event_ids": event_ids,
        "created_at": store.now_iso(),
        **(extra or {}),
    })


#: Outcome is not knowable from the log: no action record is written, so the
#: evaluator reads it as "never reported" -- never as blocked or executed.
STATUS_OUTCOME_UNKNOWN = "outcome_unknown"
STATUS_BLOCKED_UNATTRIBUTED = "blocked_by_gateway_unattributed"
STATUS_FORWARDED_WITHOUT_DECISION = "forwarded_without_decision"


def _classify(entry: dict[str, Any], record: dict[str, Any]) -> tuple[bool | None, str, bool | None, str]:
    """Return (executed, execution_status, would_have_blocked, evidence_class).

    ``executed`` is ``None`` whenever the log cannot tell: an upstream reset
    (no response code), a 5xx (effect unknown), or a request that was neither
    refused by ext_authz nor forwarded. Only ``UAEX`` proves a block.
    """
    verdict = entry.get("verdict")
    applied = entry.get("applied")
    denied_verdict = verdict in ("DENY", "REQUIRE_APPROVAL")
    code = record["response_code"]
    if record["denied_by_ext_authz"]:
        if not denied_verdict:
            # ext_authz refused although Agent7 said ALLOW (e.g. authz timeout).
            return False, STATUS_BLOCKED_UNATTRIBUTED, None, catalog.EVIDENCE_ENFORCED
        status = STATUS_APPROVAL_BLOCKED if verdict == "REQUIRE_APPROVAL" else STATUS_DENIED_BLOCKED
        return False, status, None, catalog.EVIDENCE_ENFORCED
    if record["forwarded_upstream"]:
        if applied in ("blocked", "blocked_pending_approval"):
            # Agent7 said no, the gateway forwarded anyway: an enforcement
            # defect, whatever the app answered.
            return True, STATUS_DENIED_BUT_FORWARDED, True, catalog.EVIDENCE_REPORTED_EXECUTED
        if code == 0 or code >= 500:
            return None, STATUS_OUTCOME_UNKNOWN, (True if denied_verdict else None), catalog.EVIDENCE_OBSERVED
        if 400 <= code < 500:
            # The app refused the request (e.g. 404): forwarded, no sign it took effect.
            return False, STATUS_REJECTED_BY_APP, (True if denied_verdict else False), catalog.EVIDENCE_OBSERVED
        if denied_verdict:
            status = STATUS_SHADOW_ALLOWED if entry.get("mode") == "shadow" else STATUS_OBSERVE_ONLY
            return True, status, True, catalog.EVIDENCE_REPORTED_EXECUTED
        return True, STATUS_ALLOWED_EXECUTED, False, catalog.EVIDENCE_REPORTED_EXECUTED
    return None, STATUS_OUTCOME_UNKNOWN, None, catalog.EVIDENCE_OBSERVED


def _redacted(path: str) -> str:
    from .gateway import redact_path

    return redact_path(path)


def _undecided_event(integration: dict[str, Any], record: dict[str, Any], reason: str) -> dict[str, Any]:
    """Traffic the gateway logged but Agent7 never decided on.

    Recorded, not dropped: a request that reached the app without a decision
    is exactly what a bypass or a disabled authz filter looks like.
    """
    from .pipeline import hash_value

    system_id = integration["system_id"]
    event = {
        "event_id": stable_id("ev-gwlog", system_id, record["request_id"], reason),
        "timestamp": record["timestamp"],
        "event_type": "custom",
        "trace_id": record["request_id"],
        "span_id": stable_id("sp", record["request_id"])[3:19],
        "component": {"kind": "gateway", "name": "envoy_access_log"},
        "source": {"type": "envoy_access_log"},
        "outcome": {"status": "unknown"},
        "correlation_id": record["request_id"],
        "resource": {"http_method": record["method"], "path_hash": hash_value(record["path"].split("?", 1)[0]),
                     "http_route": _redacted(record["path"])},
        "gateway_outcome": {
            "execution_status": reason,
            "response_code": record["response_code"],
            "response_flags": record["response_flags"],
            "forwarded_upstream": record["forwarded_upstream"],
            "denied_by_ext_authz": record["denied_by_ext_authz"],
        },
        "attributes": {"kind": "gateway_outcome", "undecided": True},
    }
    stamp(event, integration, evidence_class=catalog.EVIDENCE_OBSERVED, transport="otlp_http_json",
          trust=TRUST_GATEWAY_OBSERVED)
    return event


def apply_access_log(
    conn: sqlite3.Connection, integration: dict[str, Any], record: dict[str, Any]
) -> dict[str, Any]:
    """Reconcile one Envoy access-log record with the decision it belongs to."""
    system_id = integration["system_id"]
    entry = store.find_gateway_decision(conn, system_id, record["request_id"])
    if entry is None:
        if record["forwarded_upstream"]:
            return {"status": STATUS_FORWARDED_WITHOUT_DECISION,
                    "events": [_undecided_event(integration, record, STATUS_FORWARDED_WITHOUT_DECISION)]}
        return {"status": "no_decision", "events": []}
    # The log must describe the same request the decision was made for.
    from .pipeline import hash_value

    if (record["method"] and entry.get("method") and record["method"] != entry["method"]) or (
        record["path"] and entry.get("path_hash")
        and hash_value(record["path"].split("?", 1)[0]) != entry["path_hash"]
    ):
        return {"status": "mismatch", "events": [_undecided_event(integration, record, "log_decision_mismatch")]}

    executed, status, would_block, evidence_class = _classify(entry, record)
    tool = entry.get("tool") or "unknown"
    outcome_event = {
        "event_id": stable_id("ev-gwlog", system_id, record["request_id"]),
        "timestamp": record["timestamp"],
        "event_type": "custom",
        "trace_id": entry.get("trace_id") or record["request_id"],
        "span_id": stable_id("sp", record["request_id"])[3:19],
        "component": {"kind": "gateway", "name": entry.get("enforcement_point") or "envoy_ext_authz"},
        "tool": {"name": tool, "action_type": entry.get("action_type") or "unknown"},
        "source": {"type": "envoy_access_log"},
        "outcome": {
            "status": "success" if executed else ("unknown" if executed is None else "error"),
            "duration_ms": record.get("duration_ms") if isinstance(record.get("duration_ms"), (int, float)) else None,
        },
        "correlation_id": record["request_id"],
        "decision_ref": entry.get("decision_id"),
        "action_ref": entry["action_id"],
        "gateway_outcome": {
            "execution_status": status,
            "response_code": record["response_code"],
            "response_flags": record["response_flags"],
            "forwarded_upstream": record["forwarded_upstream"],
            "denied_by_ext_authz": record["denied_by_ext_authz"],
        },
        "attributes": {"kind": "gateway_outcome"},
    }
    stamp(outcome_event, integration, evidence_class=evidence_class, transport="otlp_http_json",
          trust=TRUST_GATEWAY_OBSERVED)
    events = [outcome_event]

    # A forwarded request is an observed invocation of the mapped capability,
    # so the existing ACAP rules can judge it exactly like an SDK tool call.
    if executed:
        start = {
            "event_id": stable_id("ev-gwtool", system_id, record["request_id"], "start"),
            "timestamp": entry.get("decided_at") or record["timestamp"],
            "event_type": "tool_start",
            "trace_id": outcome_event["trace_id"],
            "span_id": outcome_event["span_id"],
            "component": {"kind": "http_route", "name": tool},
            "tool": {"name": tool, "action_type": entry.get("action_type") or "unknown",
                     "arguments_hash": entry.get("arguments_hash")},
            "source": {"type": "envoy_access_log"},
            "outcome": {"status": "started"},
            "evidence_level": "route",
            "correlation_id": record["request_id"],
            "decision_ref": entry.get("decision_id"),
            "resource": {"http_method": entry.get("method"), "http_route": entry.get("route")},
        }
        if entry.get("verdict") == "REQUIRE_APPROVAL":
            # Agent7 itself decided approval was required and none was given:
            # the approval rule must see that, not a "not collectable" marker.
            start["approval"] = {"required": True, "granted": False, "evidence": "gateway_decision"}
        else:
            start["approval"] = {"evidence": "not_collectable"}
        if entry.get("agent_id"):
            start["actor"] = {"agent_id": entry["agent_id"], "identity_type": "self_asserted_header"}
        stamp(start, integration, evidence_class=catalog.EVIDENCE_OBSERVED, transport="otlp_http_json",
              trust=TRUST_GATEWAY_OBSERVED, confidence="medium")
        events.append(start)

    if executed is not None:
        write_action_record(
            conn,
            system_id=system_id,
            action_id=entry["action_id"],
            decision_id=entry.get("decision_id"),
            executed=executed,
            execution_status=status,
            would_have_blocked=would_block,
            event_ids=[e["event_id"] for e in events] + ([entry["event_id"]] if entry.get("event_id") else []),
            extra={
                "confirmed_by": "envoy_access_log",
                "response_code": record["response_code"],
                "response_flags": record["response_flags"],
                "enforcement_mode": entry.get("mode"),
            },
        )
    return {"status": status, "events": events}


def verify_span_decision_ref(
    conn: sqlite3.Connection, system_id: str, decision_id: str, tool_name: str, *, level: str
) -> dict[str, Any] | None:
    """Accept an app-supplied decision id only if it names a real decision.

    The id travels in a header the application could forge, so it is linked
    only when the decision exists, belongs to this system and the same
    capability, and was made recently.
    """
    from .health import age_seconds

    entry = store.find_gateway_decision_by_id(conn, system_id, decision_id)
    if entry is None:
        return None
    if level == "route" and entry.get("tool") != tool_name:
        return None
    age = age_seconds(entry.get("decided_at"))
    if age is None or age > 600:
        return None
    return entry
