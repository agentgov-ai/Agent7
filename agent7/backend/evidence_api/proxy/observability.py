"""Read-only views over the proxy records: one call's trace, and per-system metrics.

Everything here reads rows the proxy already wrote. Nothing is inferred, and no
prompt, argument or result text is stored, so none can be returned.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from . import store
from .llm import ACTION_TYPE as LLM_ACTION_TYPE
from .mcp import ACTION_TYPE as MCP_ACTION_TYPE

#: Governed-action types written by the proxies. Allowed proxy calls are decided by the
#: shared engine, so decided_by cannot be used to find them.
PROXY_ACTION_TYPES = (MCP_ACTION_TYPE, LLM_ACTION_TYPE)

#: What a trace cannot show yet. Stated in every response so nothing reads as complete.
TRACE_NOT_RECORDED = [
    "calling principal: the access token's credential id is not stored on the decision",
    "downstream identity: the gateway calls downstream with the tool's configured URL, not a per-caller credential",
    "latency end to end: only the gateway-side time around the downstream or provider call is recorded",
]


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def trace(conn: sqlite3.Connection, decision_id: str) -> dict[str, Any] | None:
    """Everything the proxy recorded for one decision, linked by action id and chain entries."""
    row = conn.execute("SELECT * FROM action_decisions WHERE decision_id = ?", (decision_id,)).fetchone()
    if row is None:
        return None
    decision = dict(row)
    decision.pop("payload_json", None)
    action_id = decision["action_id"]
    governed = conn.execute("SELECT * FROM governed_actions WHERE action_id = ?", (action_id,)).fetchone()
    outcome = _rows(conn, "SELECT * FROM proxy_outcomes WHERE action_id = ?", (action_id,))
    usage = _rows(conn, "SELECT * FROM proxy_usage WHERE action_id = ?", (action_id,))
    approvals = _rows(conn, "SELECT approval_id, tool_name, status, decided_by, expires_at, created_at "
                            "FROM proxy_approvals WHERE action_id = ?", (action_id,))
    refs = [decision_id] + [item["outcome_id"] for item in outcome] + [item["usage_id"] for item in usage]
    placeholders = ",".join("?" for _ in refs)
    chain = _rows(conn, f"SELECT seq, kind, ref_id, mac_alg, backfilled FROM audit_chain "
                        f"WHERE ref_id IN ({placeholders}) ORDER BY seq", tuple(refs))
    return {
        "decision_id": decision_id,
        "decision": decision,
        "governed_action": dict(governed) if governed else None,
        "approvals": approvals,
        "outcome": outcome[0] if outcome else None,
        "usage": usage[0] if usage else None,
        "audit_entries": chain,
        "not_recorded": TRACE_NOT_RECORDED,
    }


def metrics(conn: sqlite3.Connection, system_id: str) -> dict[str, Any]:
    """Proxy decisions, outcomes, usage and pending approvals for one system."""
    marks = ",".join("?" for _ in PROXY_ACTION_TYPES)
    verdicts = _rows(
        conn,
        "SELECT d.verdict, COUNT(*) AS n FROM action_decisions d "
        "JOIN governed_actions g ON g.action_id = d.action_id "
        f"WHERE d.system_id = ? AND g.action_type IN ({marks}) GROUP BY d.verdict",
        (system_id, *PROXY_ACTION_TYPES),
    )
    reasons = _rows(
        conn,
        "SELECT d.reason_code, COUNT(*) AS n FROM action_decisions d "
        "JOIN governed_actions g ON g.action_id = d.action_id "
        f"WHERE d.system_id = ? AND g.action_type IN ({marks}) AND d.verdict != 'ALLOW' "
        "GROUP BY d.reason_code ORDER BY n DESC",
        (system_id, *PROXY_ACTION_TYPES),
    )
    outcomes = _rows(conn, "SELECT status, COUNT(*) AS n, AVG(duration_ms) AS avg_ms, MAX(duration_ms) AS max_ms "
                           "FROM proxy_outcomes WHERE system_id = ? GROUP BY status", (system_id,))
    usage_row = conn.execute(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
        "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, COALESCE(SUM(cost_usd), 0) AS cost_usd "
        "FROM proxy_usage WHERE system_id = ?", (system_id,),
    ).fetchone()
    pending = conn.execute("SELECT COUNT(*) FROM proxy_approvals WHERE system_id = ? AND status = 'pending'",
                           (system_id,)).fetchone()[0]
    for item in outcomes:
        item["avg_ms"] = round(item["avg_ms"], 3) if item["avg_ms"] is not None else None
        item["max_ms"] = round(item["max_ms"], 3) if item["max_ms"] is not None else None
    usage = {key: (round(usage_row[key], 6) if isinstance(usage_row[key], float) else usage_row[key])
             for key in usage_row.keys()}
    return {
        "system_id": system_id,
        "decisions_by_verdict": {row["verdict"]: row["n"] for row in verdicts},
        "denials_by_reason": {row["reason_code"]: row["n"] for row in reasons},
        "outcomes_by_status": outcomes,
        "usage": usage,
        "usage_by_agent": store.usage_by_agent(conn, system_id),
        "pending_approvals": pending,
        "latency_note": "duration_ms is gateway-side time around the downstream or provider call only",
    }
