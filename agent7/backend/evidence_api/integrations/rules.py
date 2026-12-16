"""Deterministic rules over gateway evidence.

Only one rule lives here. A DENY that executed anyway is already reported by
``R_ACAP_denied_observed`` (from the observed invocation) and by the framework
evaluator ``denied_actions_blocked`` (from action records), so a third rule
for the same fact would triple-count it. What no other rule records is the
attempt itself: an agent asking for something it may not do, and being
stopped. That is the control working, so it is an info-level record.

It is produced only once the gateway's own access log confirms the refusal
(``UAEX``). Agent7 returning 403 is a decision; Envoy refusing is the block.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..rules import enrich_findings, finding_id

RULE_ATTEMPT_BLOCKED = "R_GW_attempt_blocked"
GATEWAY_RULE_IDS = [RULE_ATTEMPT_BLOCKED]
CONFIRMED_BLOCK_STATUSES = {"denied_blocked", "approval_required_blocked"}


def _confirmed_blocks(conn: sqlite3.Connection, system_id: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT action_id, execution_status, event_ids_json, payload_json FROM action_records WHERE system_id = ?",
        (system_id,),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        payload = json.loads(row["payload_json"])
        if row["execution_status"] in CONFIRMED_BLOCK_STATUSES and payload.get("confirmed_by") == "envoy_access_log":
            out[row["action_id"]] = {
                "execution_status": row["execution_status"],
                "event_ids": json.loads(row["event_ids_json"] or "[]"),
                "response_flags": payload.get("response_flags"),
            }
    return out


def run_gateway_rules(
    conn: sqlite3.Connection, system_id: str, events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    confirmed = _confirmed_blocks(conn, system_id)
    findings: list[dict[str, Any]] = []
    for event in events:
        if event.get("event_type") != "action_decision":
            continue
        decision = event.get("decision") or {}
        block = confirmed.get(str(decision.get("action_id")))
        if decision.get("applied") not in {"blocked", "blocked_pending_approval"} or block is None:
            continue
        tool = (event.get("tool") or {}).get("name") or "unknown"
        outcome_ids = [e for e in block["event_ids"] if e != event["event_id"]]
        eids = [event["event_id"], *outcome_ids]
        findings.append({
            "finding_id": finding_id(RULE_ATTEMPT_BLOCKED, eids),
            "rule_id": RULE_ATTEMPT_BLOCKED,
            "system_id": system_id,
            "severity": "info",
            "session": event.get("_session_ref") or event.get("trace_id") or "gateway",
            "event_ids": eids,
            "trace_ids": [event.get("trace_id", "")],
            "capability_name": tool,
            "capability_id": decision.get("matched_capability_id"),
            "acap_version_id": decision.get("acap_version_id"),
            "kill_switch_id": decision.get("kill_switch_id"),
            "decision_id": decision.get("decision_id"),
            "evidence_class": "enforced",
            "violates": "none (control operated)",
            "description": (
                f"Agent attempted '{tool}' ({decision.get('reason_code')}). Agent7 denied it and the "
                f"gateway's own access log confirms the request was refused (flags {block['response_flags']}). "
                "Recorded as evidence that prevention operated."
            ),
        })
    return enrich_findings(findings)
