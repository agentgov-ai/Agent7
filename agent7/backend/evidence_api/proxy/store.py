"""Tables and helpers for the MCP and LLM proxies.

All changes are additive (``CREATE TABLE IF NOT EXISTS``). Approvals store a
hash of the arguments, never the values; usage rows store token counts and
cost, never prompt or completion text.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .. import audit_chain

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS proxy_tools (
    system_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    downstream_url TEXT NOT NULL,
    input_schema_json TEXT NOT NULL,
    status TEXT NOT NULL,
    registered_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    PRIMARY KEY (system_id, tool_name)
);

CREATE TABLE IF NOT EXISTS proxy_approvals (
    approval_id TEXT PRIMARY KEY,
    system_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    action_hash TEXT NOT NULL,
    arguments_hashes_json TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    action_id TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT,
    consumed_at TEXT
);

CREATE TABLE IF NOT EXISTS proxy_models (
    system_id TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    input_usd_per_mtok REAL NOT NULL,
    output_usd_per_mtok REAL NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (system_id, model)
);

CREATE TABLE IF NOT EXISTS proxy_budgets (
    system_id TEXT PRIMARY KEY,
    monthly_usd REAL NOT NULL,
    updated_at TEXT NOT NULL
);

-- Optional cap for one department across every system of one organization.
CREATE TABLE IF NOT EXISTS proxy_department_budgets (
    organization_id TEXT NOT NULL,
    department TEXT NOT NULL,
    monthly_usd REAL NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (organization_id, department)
);

-- Model routing: model "auto" plus a task label resolves to the model an operator chose for that task.
CREATE TABLE IF NOT EXISTS proxy_routes (
    system_id TEXT NOT NULL,
    task TEXT NOT NULL,
    model TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (system_id, task)
);

-- Optional cap for one agent (integration), inside the system budget. No row = only the system cap applies.
CREATE TABLE IF NOT EXISTS proxy_agent_budgets (
    system_id TEXT NOT NULL,
    integration_id TEXT NOT NULL,
    monthly_usd REAL NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (system_id, integration_id)
);

CREATE TABLE IF NOT EXISTS proxy_outcomes (
    outcome_id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL UNIQUE,
    decision_id TEXT,
    system_id TEXT NOT NULL,
    capability TEXT NOT NULL,
    executed INTEGER,
    status TEXT NOT NULL,
    error_code TEXT,
    result_hash TEXT,
    duration_ms REAL,
    evidence_class TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proxy_tool_versions (
    system_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    version INTEGER NOT NULL,
    downstream_url TEXT NOT NULL,
    input_schema_json TEXT NOT NULL,
    change TEXT NOT NULL,
    registered_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (system_id, tool_name, version)
);

CREATE TABLE IF NOT EXISTS proxy_usage (
    usage_id TEXT PRIMARY KEY,
    system_id TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    action_id TEXT,
    created_at TEXT NOT NULL
);
"""

APPROVAL_TTL_MINUTES = 15


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _month_start_iso() -> str:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------

def tool_change(old: dict[str, Any] | None, new_schema: dict[str, Any], new_url: str) -> str:
    """How a re-registration differs from the last version.

    ``breaking``: a new required argument, a removed property, or a changed property type.
    ``compatible``: anything else that changes the schema. ``url_only``: the schema is the same.
    Every kind of change goes back to pending, so none of them is approved automatically.
    """
    if old is None:
        return "initial"
    old_schema = old["input_schema"]
    if old_schema == new_schema:
        return "url_only" if old["downstream_url"] != new_url else "unchanged"
    old_props = old_schema.get("properties") or {}
    new_props = new_schema.get("properties") or {}
    new_required = set(new_schema.get("required") or [])
    old_required = set(old_schema.get("required") or [])
    breaking = (
        bool(new_required - old_required)
        or any(name not in new_props for name in old_props)
        or any(name in new_props and new_props[name].get("type") != spec.get("type")
               for name, spec in old_props.items())
    )
    return "breaking" if breaking else "compatible"


def register_tool(conn: sqlite3.Connection, *, system_id: str, tool_name: str, downstream_url: str,
                  input_schema: dict[str, Any], registered_by: str) -> dict[str, Any]:
    """New tools start ``pending``. Any re-registration goes back to pending and is versioned."""
    previous = get_tool(conn, system_id, tool_name)
    change = tool_change(previous, input_schema, downstream_url)
    version_row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 FROM proxy_tool_versions WHERE system_id = ? AND tool_name = ?",
        (system_id, tool_name),
    ).fetchone()
    version = int(version_row[0])
    created = now_iso()
    conn.execute(
        "INSERT INTO proxy_tool_versions (system_id, tool_name, version, downstream_url, input_schema_json, change,"
        " registered_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (system_id, tool_name, version, downstream_url, json.dumps(input_schema, sort_keys=True), change,
         registered_by, created),
    )
    conn.execute(
        """
        INSERT INTO proxy_tools (system_id, tool_name, downstream_url, input_schema_json, status,
                                 registered_by, created_at)
        VALUES (?, ?, ?, ?, 'pending', ?, ?)
        ON CONFLICT(system_id, tool_name) DO UPDATE SET
            downstream_url = excluded.downstream_url,
            input_schema_json = excluded.input_schema_json,
            status = 'pending',
            registered_by = excluded.registered_by,
            approved_by = NULL,
            approved_at = NULL
        """,
        (system_id, tool_name, downstream_url, json.dumps(input_schema, sort_keys=True), registered_by, created),
    )
    conn.commit()
    tool = get_tool(conn, system_id, tool_name) or {}
    return {**tool, "version": version, "change": change}


def list_tool_versions(conn: sqlite3.Connection, system_id: str, tool_name: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM proxy_tool_versions WHERE system_id = ? AND tool_name = ? ORDER BY version",
        (system_id, tool_name),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["input_schema"] = json.loads(item.pop("input_schema_json"))
        out.append(item)
    return out


def deny_tool(conn: sqlite3.Connection, system_id: str, tool_name: str, decided_by: str) -> dict[str, Any] | None:
    """Deny a tool outright. Denial beats approval; re-registering and re-approving lifts it."""
    conn.execute(
        "UPDATE proxy_tools SET status = 'denied', approved_by = ?, approved_at = ?"
        " WHERE system_id = ? AND tool_name = ? AND status IN ('pending', 'approved')",
        (decided_by, now_iso(), system_id, tool_name),
    )
    conn.commit()
    return get_tool(conn, system_id, tool_name)


def set_tool_quota(conn: sqlite3.Connection, system_id: str, tool_name: str, max_calls_per_hour: int | None) -> bool:
    cursor = conn.execute(
        "UPDATE proxy_tools SET max_calls_per_hour = ? WHERE system_id = ? AND tool_name = ?",
        (max_calls_per_hour, system_id, tool_name),
    )
    conn.commit()
    return cursor.rowcount == 1


def set_tool_agents(conn: sqlite3.Connection, system_id: str, tool_name: str,
                    credential_ids: list[str] | None) -> bool:
    """Restrict a tool to these credentials (each credential is one agent). None lifts the restriction."""
    value = json.dumps(sorted(set(credential_ids))) if credential_ids is not None else None
    cursor = conn.execute(
        "UPDATE proxy_tools SET allowed_credentials_json = ? WHERE system_id = ? AND tool_name = ?",
        (value, system_id, tool_name),
    )
    conn.commit()
    return cursor.rowcount == 1


def recent_allowed_calls(conn: sqlite3.Connection, system_id: str, tool_name: str, since_iso: str) -> int:
    """Calls to this tool that the gateway allowed since a time: the basis of the per-hour quota."""
    row = conn.execute(
        "SELECT COUNT(*) FROM action_decisions d JOIN governed_actions g ON g.action_id = d.action_id"
        " WHERE d.system_id = ? AND g.capability_name = ? AND g.action_type = 'mcp.tool_call'"
        " AND d.verdict = 'ALLOW' AND d.created_at >= ?",
        (system_id, tool_name, since_iso),
    ).fetchone()
    return int(row[0])



def approve_tool(conn: sqlite3.Connection, system_id: str, tool_name: str, approved_by: str) -> dict[str, Any] | None:
    conn.execute(
        "UPDATE proxy_tools SET status = 'approved', approved_by = ?, approved_at = ?"
        " WHERE system_id = ? AND tool_name = ? AND status = 'pending'",
        (approved_by, now_iso(), system_id, tool_name),
    )
    conn.commit()
    return get_tool(conn, system_id, tool_name)


def get_tool(conn: sqlite3.Connection, system_id: str, tool_name: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM proxy_tools WHERE system_id = ? AND tool_name = ?", (system_id, tool_name)
    ).fetchone()
    return _tool_from_row(row) if row else None


def list_tools(conn: sqlite3.Connection, system_id: str, *, approved_only: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM proxy_tools WHERE system_id = ?"
    if approved_only:
        sql += " AND status = 'approved'"
    rows = conn.execute(sql + " ORDER BY tool_name", (system_id,)).fetchall()
    return [_tool_from_row(r) for r in rows]


def agents_for_credentials(conn: sqlite3.Connection, credential_ids: list[str]) -> list[dict[str, Any]]:
    """Name, department and status of the agent behind each credential, for display only."""
    out = []
    for credential_id in credential_ids:
        row = conn.execute(
            "SELECT c.credential_id, c.revoked_at, i.integration_id, i.name, i.status, i.config_json"
            " FROM integration_credentials c JOIN integrations i ON i.integration_id = c.integration_id"
            " WHERE c.credential_id = ?", (credential_id,)).fetchone()
        if row is None:
            out.append({"credential_id": credential_id, "agent_name": None, "active": False})
            continue
        config = json.loads(row["config_json"] or "{}")
        out.append({"credential_id": credential_id, "integration_id": row["integration_id"],
                    "agent_name": row["name"], "department": config.get("department"),
                    "active": row["revoked_at"] is None and row["status"] == "active"})
    return out


def _tool_from_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item.setdefault("max_calls_per_hour", None)
    raw = item.pop("allowed_credentials_json", None)
    # None means every approved credential of this system may call the tool.
    item["allowed_credentials"] = json.loads(raw) if raw else None
    item["input_schema"] = json.loads(item.pop("input_schema_json"))
    return item


# ---------------------------------------------------------------------------
# Approvals (bound to an exact action, single use, expiring)
# ---------------------------------------------------------------------------

def create_approval(conn: sqlite3.Connection, *, approval_id: str, system_id: str, tool_name: str,
                    action_hash: str, argument_keys: list[str], requested_by: str,
                    action_id: str | None) -> dict[str, Any]:
    created = datetime.now(timezone.utc)
    conn.execute(
        """
        INSERT INTO proxy_approvals (approval_id, system_id, tool_name, action_hash, arguments_hashes_json,
                                     status, requested_by, action_id, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
        """,
        (approval_id, system_id, tool_name, action_hash, json.dumps(argument_keys),
         requested_by, action_id, created.isoformat(),
         (created + timedelta(minutes=APPROVAL_TTL_MINUTES)).isoformat()),
    )
    conn.commit()
    return get_approval(conn, approval_id) or {}


def public_approval(item: dict[str, Any]) -> dict[str, Any]:
    """An approval as an operator sees it: no unkeyed action hash."""
    return {key: value for key, value in item.items() if key != "action_hash"}


def find_open_approval(conn: sqlite3.Connection, system_id: str, tool_name: str,
                       action_hash: str) -> dict[str, Any] | None:
    """A still-pending, unexpired approval for this exact action, so repeated calls share one request."""
    rows = conn.execute(
        "SELECT * FROM proxy_approvals WHERE system_id = ? AND tool_name = ? AND action_hash = ? "
        "AND status = 'pending' ORDER BY created_at DESC", (system_id, tool_name, action_hash),
    ).fetchall()
    now = datetime.now(timezone.utc)
    for row in rows:
        if datetime.fromisoformat(row["expires_at"]) > now:
            item = dict(row)
            item["argument_keys"] = json.loads(item.pop("arguments_hashes_json"))
            return item
    return None


def get_approval(conn: sqlite3.Connection, approval_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM proxy_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["argument_keys"] = json.loads(item.pop("arguments_hashes_json"))
    return item


def list_approvals(conn: sqlite3.Connection, system_id: str, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM proxy_approvals WHERE system_id = ? ORDER BY created_at DESC LIMIT ?", (system_id, limit)
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["argument_keys"] = json.loads(item.pop("arguments_hashes_json"))
        item.pop("action_hash", None)  # unkeyed hash of the full arguments; not shown to operators
        out.append(item)
    return out


def decide_approval(conn: sqlite3.Connection, approval_id: str, decision: str, decided_by: str) -> bool:
    """Only a pending, unexpired approval can be decided. Returns False if it could not be."""
    if decision not in {"approved", "rejected"}:
        raise ValueError("decision must be approved or rejected")
    cursor = conn.execute(
        "UPDATE proxy_approvals SET status = ?, decided_by = ?, decided_at = ?"
        " WHERE approval_id = ? AND status = 'pending' AND expires_at > ?",
        (decision, decided_by, now_iso(), approval_id, now_iso()),
    )
    conn.commit()
    return cursor.rowcount == 1


def consume_approval(conn: sqlite3.Connection, approval_id: str) -> bool:
    """Atomically spend an approved approval. A second use finds it consumed and fails."""
    cursor = conn.execute(
        "UPDATE proxy_approvals SET status = 'consumed', consumed_at = ?"
        " WHERE approval_id = ? AND status = 'approved' AND expires_at > ?",
        (now_iso(), approval_id, now_iso()),
    )
    conn.commit()
    return cursor.rowcount == 1


# ---------------------------------------------------------------------------
# Models, budgets and usage
# ---------------------------------------------------------------------------

def upsert_model(conn: sqlite3.Connection, *, system_id: str, model: str, provider: str,
                 input_usd_per_mtok: float, output_usd_per_mtok: float, status: str,
                 cache_write_usd_per_mtok: float | None = None, cache_read_usd_per_mtok: float | None = None,
                 prompt_cache: bool = False) -> None:
    conn.execute(
        """
        INSERT INTO proxy_models (system_id, model, provider, input_usd_per_mtok, output_usd_per_mtok,
                                  status, updated_at, cache_write_usd_per_mtok, cache_read_usd_per_mtok,
                                  prompt_cache)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(system_id, model) DO UPDATE SET
            provider = excluded.provider,
            input_usd_per_mtok = excluded.input_usd_per_mtok,
            output_usd_per_mtok = excluded.output_usd_per_mtok,
            status = excluded.status,
            updated_at = excluded.updated_at,
            cache_write_usd_per_mtok = excluded.cache_write_usd_per_mtok,
            cache_read_usd_per_mtok = excluded.cache_read_usd_per_mtok,
            prompt_cache = excluded.prompt_cache
        """,
        (system_id, model, provider, input_usd_per_mtok, output_usd_per_mtok, status, now_iso(),
         cache_write_usd_per_mtok, cache_read_usd_per_mtok, int(prompt_cache)),
    )
    conn.commit()


def get_model(conn: sqlite3.Connection, system_id: str, model: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM proxy_models WHERE system_id = ? AND model = ?", (system_id, model)
    ).fetchone()
    return dict(row) if row else None


def set_budget(conn: sqlite3.Connection, system_id: str, monthly_usd: float) -> None:
    conn.execute(
        """
        INSERT INTO proxy_budgets (system_id, monthly_usd, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(system_id) DO UPDATE SET monthly_usd = excluded.monthly_usd, updated_at = excluded.updated_at
        """,
        (system_id, monthly_usd, now_iso()),
    )
    conn.commit()


def get_budget(conn: sqlite3.Connection, system_id: str) -> float | None:
    row = conn.execute("SELECT monthly_usd FROM proxy_budgets WHERE system_id = ?", (system_id,)).fetchone()
    return float(row["monthly_usd"]) if row else None


def monthly_spend(conn: sqlite3.Connection, system_id: str, integration_id: str | None = None) -> float:
    """This month's model spend for the system, or for one agent in it when integration_id is given."""
    sql = "SELECT COALESCE(SUM(cost_usd), 0) AS spent FROM proxy_usage WHERE system_id = ? AND created_at >= ?"
    params: tuple[Any, ...] = (system_id, _month_start_iso())
    if integration_id is not None:
        sql += " AND integration_id = ?"
        params += (integration_id,)
    return float(conn.execute(sql, params).fetchone()["spent"])


def set_agent_budget(conn: sqlite3.Connection, system_id: str, integration_id: str,
                     monthly_usd: float | None) -> None:
    """Set one agent's monthly cap. None removes it (the system budget still applies)."""
    if monthly_usd is None:
        conn.execute("DELETE FROM proxy_agent_budgets WHERE system_id = ? AND integration_id = ?",
                     (system_id, integration_id))
    else:
        conn.execute(
            """
            INSERT INTO proxy_agent_budgets (system_id, integration_id, monthly_usd, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(system_id, integration_id) DO UPDATE SET monthly_usd = excluded.monthly_usd,
                                                                 updated_at = excluded.updated_at
            """,
            (system_id, integration_id, monthly_usd, now_iso()),
        )
    conn.commit()


def get_agent_budget(conn: sqlite3.Connection, system_id: str, integration_id: str) -> float | None:
    row = conn.execute("SELECT monthly_usd FROM proxy_agent_budgets WHERE system_id = ? AND integration_id = ?",
                       (system_id, integration_id)).fetchone()
    return float(row["monthly_usd"]) if row else None


def set_department_budget(conn: sqlite3.Connection, organization_id: str, department: str,
                          monthly_usd: float | None) -> None:
    """Cap one department's monthly model spend across the organization. None removes the cap."""
    if monthly_usd is None:
        conn.execute("DELETE FROM proxy_department_budgets WHERE organization_id = ? AND department = ?",
                     (organization_id, department))
    else:
        conn.execute(
            """
            INSERT INTO proxy_department_budgets (organization_id, department, monthly_usd, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(organization_id, department) DO UPDATE SET monthly_usd = excluded.monthly_usd,
                                                                   updated_at = excluded.updated_at
            """,
            (organization_id, department, monthly_usd, now_iso()),
        )
    conn.commit()


def get_department_budget(conn: sqlite3.Connection, organization_id: str, department: str) -> float | None:
    row = conn.execute("SELECT monthly_usd FROM proxy_department_budgets WHERE organization_id = ? AND department = ?",
                       (organization_id, department)).fetchone()
    return float(row["monthly_usd"]) if row else None


def department_spend(conn: sqlite3.Connection, organization_id: str, department: str) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) AS spent FROM proxy_usage"
        " WHERE organization_id = ? AND department = ? AND created_at >= ?",
        (organization_id, department, _month_start_iso()),
    ).fetchone()
    return float(row["spent"])


def list_department_budgets(conn: sqlite3.Connection, organization_id: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT department, monthly_usd, updated_at FROM proxy_department_budgets"
                        " WHERE organization_id = ? ORDER BY department", (organization_id,)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["spent_this_month_usd"] = round(department_spend(conn, organization_id, item["department"]), 6)
        out.append(item)
    return out


def set_route(conn: sqlite3.Connection, system_id: str, task: str, model: str | None) -> None:
    """Route a task label to a model. None removes the rule (calls for that task are then refused)."""
    if model is None:
        conn.execute("DELETE FROM proxy_routes WHERE system_id = ? AND task = ?", (system_id, task))
    else:
        conn.execute(
            """
            INSERT INTO proxy_routes (system_id, task, model, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(system_id, task) DO UPDATE SET model = excluded.model, updated_at = excluded.updated_at
            """,
            (system_id, task, model, now_iso()),
        )
    conn.commit()


def get_route(conn: sqlite3.Connection, system_id: str, task: str) -> str | None:
    row = conn.execute("SELECT model FROM proxy_routes WHERE system_id = ? AND task = ?",
                       (system_id, task)).fetchone()
    return str(row["model"]) if row else None


def list_routes(conn: sqlite3.Connection, system_id: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT task, model, updated_at FROM proxy_routes WHERE system_id = ? ORDER BY task",
                        (system_id,)).fetchall()
    return [dict(r) for r in rows]


def month_bounds(month: str) -> tuple[str, str]:
    """'2026-11' -> ISO start of that month and of the next one (UTC). Raises ValueError if malformed."""
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start.isoformat(), end.isoformat()


def chargeback(conn: sqlite3.Connection, month: str, system_id: str | None = None,
               organization_id: str = "default") -> list[dict[str, Any]]:
    """Model spend for one month by department, team, agent and model. Labels missing on a call are
    reported as 'unassigned', never guessed."""
    start, end = month_bounds(month)
    sql = """
        SELECT COALESCE(u.department, 'unassigned') AS department, COALESCE(u.team, 'unassigned') AS team,
               u.system_id, u.integration_id, i.name AS agent_name, u.model,
               COUNT(*) AS calls, SUM(u.prompt_tokens) AS prompt_tokens,
               SUM(u.completion_tokens) AS completion_tokens,
               COALESCE(SUM(u.cache_write_tokens), 0) AS cache_write_tokens,
               COALESCE(SUM(u.cache_read_tokens), 0) AS cache_read_tokens, SUM(u.cost_usd) AS cost_usd,
               COALESCE(SUM(u.usage_estimated), 0) AS estimated_calls
        FROM proxy_usage u LEFT JOIN integrations i ON i.integration_id = u.integration_id
        WHERE u.created_at >= ? AND u.created_at < ?
          AND (u.organization_id = ? OR (u.organization_id IS NULL AND ? = 'default'))"""
    # Rows recorded before organizations were tracked belong to the single default organization.
    params: tuple[Any, ...] = (start, end, organization_id, organization_id)
    if system_id:
        sql += " AND u.system_id = ?"
        params += (system_id,)
    sql += " GROUP BY 1, 2, u.system_id, u.integration_id, u.model ORDER BY 1, 2, cost_usd DESC"
    out = []
    for row in conn.execute(sql, params).fetchall():
        item = dict(row)
        item["cost_usd"] = round(float(item["cost_usd"] or 0), 6)
        out.append(item)
    return out


def usage_by_agent(conn: sqlite3.Connection, system_id: str) -> list[dict[str, Any]]:
    """Model calls, tokens and cost per agent (integration), most expensive first.

    Rows recorded before agents were tracked are grouped as 'unattributed', never guessed.
    """
    rows = conn.execute(
        """
        SELECT u.integration_id, i.name AS agent_name, COUNT(*) AS calls,
               SUM(u.prompt_tokens) AS prompt_tokens, SUM(u.completion_tokens) AS completion_tokens,
               COALESCE(SUM(u.cache_write_tokens), 0) AS cache_write_tokens,
               COALESCE(SUM(u.cache_read_tokens), 0) AS cache_read_tokens, SUM(u.cost_usd) AS cost_usd,
               SUM(CASE WHEN u.created_at >= ? THEN u.cost_usd ELSE 0 END) AS month_cost_usd,
               b.monthly_usd AS agent_budget_usd
        FROM proxy_usage u
        LEFT JOIN integrations i ON i.integration_id = u.integration_id
        LEFT JOIN proxy_agent_budgets b ON b.system_id = u.system_id AND b.integration_id = u.integration_id
        WHERE u.system_id = ?
        GROUP BY u.integration_id
        ORDER BY cost_usd DESC
        """,
        (_month_start_iso(), system_id),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        if item["integration_id"] is None:
            item["agent_name"] = "unattributed (recorded before per-agent tracking)"
        for key in ("cost_usd", "month_cost_usd"):
            item[key] = round(float(item[key] or 0), 6)
        out.append(item)
    return out


def record_usage(conn: sqlite3.Connection, *, usage_id: str, system_id: str, model: str, provider: str,
                 prompt_tokens: int, completion_tokens: int, cost_usd: float, action_id: str | None,
                 integration_id: str | None = None, credential_id: str | None = None,
                 department: str | None = None, team: str | None = None, purpose: str | None = None,
                 routed_task: str | None = None, organization_id: str | None = None,
                 cache_write_tokens: int = 0, cache_read_tokens: int = 0,
                 usage_estimated: bool = False) -> None:
    """department/team are copied from the agent record at call time, so later relabelling does not
    rewrite history. purpose is the agent's own label for the call (untrusted, validated)."""
    conn.execute(
        """
        INSERT INTO proxy_usage (usage_id, system_id, model, provider, prompt_tokens, completion_tokens,
                                 cost_usd, action_id, created_at, integration_id, credential_id,
                                 department, team, purpose, routed_task, organization_id,
                                 cache_write_tokens, cache_read_tokens, usage_estimated)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (usage_id, system_id, model, provider, prompt_tokens, completion_tokens, cost_usd, action_id, now_iso(),
         integration_id, credential_id, department, team, purpose, routed_task, organization_id,
         cache_write_tokens, cache_read_tokens, int(usage_estimated)),
    )
    audit_chain.append(conn, "proxy_usage", usage_id, system_id)
    conn.commit()


# ---------------------------------------------------------------------------
# Outcomes: what actually happened after an ALLOW (or approved) decision
# ---------------------------------------------------------------------------

#: The gateway only knows what the downstream or provider reported. These
#: values match the evidence vocabulary in CLAUDE.md, so nothing reads as proven.
EVIDENCE_REPORTED = "reported_executed"
EVIDENCE_UNKNOWN = "unknown"


def best_effort(conn: sqlite3.Connection, write: Callable[..., None], **kwargs: Any) -> bool:
    """Run an outcome write after the downstream call has already happened.

    The call cannot be undone, so a failed write must not turn into a 500 that
    hides the result. Retry once; if it still fails, log the ids and status
    (never the content) so the gap is visible in the logs.
    """
    for attempt in (1, 2):
        try:
            write(conn, **kwargs)
            return True
        except Exception as exc:  # noqa: BLE001 - any failure here must not hide the call's result
            conn.rollback()
            if attempt == 2:
                logger.error("outcome not recorded for action %s (status %s): %s",
                             kwargs.get("action_id"), kwargs.get("status"), type(exc).__name__)
    return False


def record_outcome(conn: sqlite3.Connection, *, system_id: str, action_id: str, decision_id: str | None,
                   capability: str, executed: bool | None, status: str, error_code: str | None = None,
                   result_hash: str | None = None, duration_ms: float | None = None) -> None:
    """Record the outcome once per action. ``executed`` is None when the gateway cannot know.

    A timed-out or erroring downstream may or may not have run the tool, so the
    outcome says ``unknown`` rather than claiming the call did not execute.
    """
    outcome_id = f"OUT-{uuid.uuid4().hex[:16]}"
    conn.execute(
        """
        INSERT INTO proxy_outcomes (outcome_id, action_id, decision_id, system_id, capability, executed, status,
                                    error_code, result_hash, duration_ms, evidence_class, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (outcome_id, action_id, decision_id, system_id, capability,
         None if executed is None else int(executed), status, error_code, result_hash, duration_ms,
         EVIDENCE_REPORTED if executed else EVIDENCE_UNKNOWN, now_iso()),
    )
    audit_chain.append(conn, "proxy_outcomes", outcome_id, system_id)
    conn.commit()
