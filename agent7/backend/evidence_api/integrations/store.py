"""Persistence for integrations, credentials and cloud observations.

Credentials are stored as SHA-256 hashes of high-entropy random tokens. The
plaintext token is returned exactly once, at creation or rotation, and never
logged or stored. A slow password hash is unnecessary here: the tokens carry
256 bits of randomness, so an attacker holding the hash cannot brute force it.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS organizations (
    organization_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS integrations (
    integration_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL,
    system_id TEXT NOT NULL,
    deployment_id TEXT,
    environment TEXT,
    name TEXT NOT NULL,
    integration_type TEXT NOT NULL,
    provider TEXT,
    status TEXT NOT NULL,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_seen_at TEXT,
    last_event_at TEXT,
    last_sync_at TEXT,
    last_error TEXT,
    last_error_at TEXT,
    events_accepted INTEGER NOT NULL DEFAULT 0,
    events_rejected INTEGER NOT NULL DEFAULT 0,
    events_duplicate INTEGER NOT NULL DEFAULT 0,
    spans_ignored INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS integration_credentials (
    credential_id TEXT PRIMARY KEY,
    integration_id TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    revoked_at TEXT,
    revoked_by TEXT,
    last_used_at TEXT
);

CREATE TABLE IF NOT EXISTS integration_audit (
    audit_id TEXT PRIMARY KEY,
    integration_id TEXT,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gateway_requests (
    integration_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    action_id TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (integration_id, request_key)
);

CREATE TABLE IF NOT EXISTS discovered_routes (
    system_id TEXT NOT NULL,
    method TEXT NOT NULL,
    route TEXT NOT NULL,
    source TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (system_id, method, route, source)
);

CREATE TABLE IF NOT EXISTS connector_runs (
    run_id TEXT PRIMARY KEY,
    integration_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    permissions_json TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    errors_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS config_observations (
    observation_id TEXT PRIMARY KEY,
    integration_id TEXT NOT NULL,
    organization_id TEXT NOT NULL,
    system_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    kind TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_name TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_integrations_system ON integrations(system_id);
CREATE INDEX IF NOT EXISTS idx_credentials_integration ON integration_credentials(integration_id);
CREATE INDEX IF NOT EXISTS idx_config_obs_integration ON config_observations(integration_id, observed_at);
"""

STATUS_ACTIVE = "active"
STATUS_SUSPENDED = "suspended"
STATUS_REVOKED = "revoked"
INTEGRATION_STATUSES = (STATUS_ACTIVE, STATUS_SUSPENDED, STATUS_REVOKED)

DEFAULT_ORGANIZATION = "default"
TOKEN_PREFIX = "a7i_"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

def audit(
    conn: sqlite3.Connection,
    integration_id: str | None,
    action: str,
    actor: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """Append-only record of every management change. Never holds a token."""
    conn.execute(
        "INSERT INTO integration_audit (audit_id, integration_id, action, actor, detail_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (f"AUD-{uuid.uuid4().hex[:16]}", integration_id, action, actor, _json(detail or {}), now_iso()),
    )
    conn.commit()


def list_audit(conn: sqlite3.Connection, integration_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    if integration_id:
        rows = conn.execute(
            "SELECT * FROM integration_audit WHERE integration_id = ? ORDER BY created_at DESC LIMIT ?",
            (integration_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM integration_audit ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["detail"] = json.loads(item.pop("detail_json"))
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Organizations
# ---------------------------------------------------------------------------

def ensure_organization(conn: sqlite3.Connection, organization_id: str, name: str | None = None) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO organizations (organization_id, name, created_at) VALUES (?, ?, ?)",
        (organization_id, name or organization_id, now_iso()),
    )
    conn.commit()


def list_organizations(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM organizations ORDER BY organization_id").fetchall()]


# ---------------------------------------------------------------------------
# Integrations
# ---------------------------------------------------------------------------

def _integration_from_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["config"] = json.loads(item.pop("config_json") or "{}")
    return item


def create_integration(
    conn: sqlite3.Connection,
    *,
    organization_id: str,
    system_id: str,
    name: str,
    integration_type: str,
    created_by: str,
    deployment_id: str | None = None,
    environment: str | None = None,
    provider: str | None = None,
    config: dict[str, Any] | None = None,
    integration_id: str | None = None,
) -> dict[str, Any]:
    ensure_organization(conn, organization_id)
    iid = integration_id or f"INT-{uuid.uuid4().hex[:12]}"
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO integrations (
            integration_id, organization_id, system_id, deployment_id, environment, name,
            integration_type, provider, status, config_json, created_at, created_by, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (iid, organization_id, system_id, deployment_id, environment, name, integration_type,
         provider, STATUS_ACTIVE, _json(config or {}), ts, created_by, ts),
    )
    conn.commit()
    audit(conn, iid, "integration.created", created_by, {
        "organization_id": organization_id, "system_id": system_id,
        "integration_type": integration_type, "config": config or {},
    })
    found = get_integration(conn, iid)
    assert found is not None
    return found


def get_integration(conn: sqlite3.Connection, integration_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM integrations WHERE integration_id = ?", (integration_id,)).fetchone()
    return _integration_from_row(row) if row else None


def list_integrations(
    conn: sqlite3.Connection,
    *,
    system_id: str | None = None,
    organization_id: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM integrations WHERE 1=1"
    params: list[Any] = []
    if system_id:
        sql += " AND system_id = ?"
        params.append(system_id)
    if organization_id:
        sql += " AND organization_id = ?"
        params.append(organization_id)
    sql += " ORDER BY created_at, integration_id"
    return [_integration_from_row(r) for r in conn.execute(sql, params).fetchall()]


def update_integration_config(
    conn: sqlite3.Connection, integration_id: str, config: dict[str, Any], actor: str
) -> dict[str, Any] | None:
    before = get_integration(conn, integration_id)
    if before is None:
        return None
    conn.execute(
        "UPDATE integrations SET config_json = ?, updated_at = ? WHERE integration_id = ?",
        (_json(config), now_iso(), integration_id),
    )
    conn.commit()
    audit(conn, integration_id, "integration.config_updated", actor,
          {"before": before["config"], "after": config})
    return get_integration(conn, integration_id)


def set_integration_status(
    conn: sqlite3.Connection, integration_id: str, status: str, actor: str, reason: str | None = None
) -> dict[str, Any] | None:
    if status not in INTEGRATION_STATUSES:
        raise ValueError(f"status must be one of {INTEGRATION_STATUSES}")
    current = get_integration(conn, integration_id)
    if current is None:
        return None
    if current["status"] == STATUS_REVOKED and status != STATUS_REVOKED:
        # Revocation is terminal: a revoked integration must be re-created,
        # so a leaked credential can never be silently brought back to life.
        raise ValueError("a revoked integration cannot be reactivated")
    conn.execute(
        "UPDATE integrations SET status = ?, updated_at = ? WHERE integration_id = ?",
        (status, now_iso(), integration_id),
    )
    if status == STATUS_REVOKED:
        conn.execute(
            "UPDATE integration_credentials SET revoked_at = ?, revoked_by = ?"
            " WHERE integration_id = ? AND revoked_at IS NULL",
            (now_iso(), actor, integration_id),
        )
    conn.commit()
    audit(conn, integration_id, f"integration.{status}", actor,
          {"previous_status": current["status"], "reason": reason})
    return get_integration(conn, integration_id)


def record_activity(
    conn: sqlite3.Connection,
    integration_id: str,
    *,
    accepted: int = 0,
    rejected: int = 0,
    duplicates: int = 0,
    ignored: int = 0,
    error: str | None = None,
    synced: bool = False,
) -> None:
    """Update health counters. Called on every authenticated request."""
    ts = now_iso()
    sets = [
        "last_seen_at = ?",
        "events_accepted = events_accepted + ?",
        "events_rejected = events_rejected + ?",
        "events_duplicate = events_duplicate + ?",
        "spans_ignored = spans_ignored + ?",
    ]
    params: list[Any] = [ts, accepted, rejected, duplicates, ignored]
    if accepted:
        sets.append("last_event_at = ?")
        params.append(ts)
    if synced:
        sets.append("last_sync_at = ?")
        params.append(ts)
    if error:
        sets.extend(["last_error = ?", "last_error_at = ?"])
        params.extend([error[:500], ts])
    params.append(integration_id)
    conn.execute(f"UPDATE integrations SET {', '.join(sets)} WHERE integration_id = ?", params)
    conn.commit()


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

def issue_credential(
    conn: sqlite3.Connection,
    integration_id: str,
    actor: str,
    *,
    token: str | None = None,
) -> dict[str, Any]:
    """Create a credential and return the plaintext token once.

    ``token`` lets a deployment pin a known token (for example one held in a
    secret manager and re-seeded after a restart). It must still be long and
    random; short tokens are refused.
    """
    plaintext = token or new_token()
    if len(plaintext) < 32:
        raise ValueError("integration tokens must be at least 32 characters")
    credential_id = f"CRED-{uuid.uuid4().hex[:12]}"
    token_hash = hash_token(plaintext)
    existing = conn.execute(
        "SELECT credential_id, integration_id FROM integration_credentials WHERE token_hash = ?",
        (token_hash,),
    ).fetchone()
    if existing is not None:
        if existing["integration_id"] != integration_id:
            raise ValueError("token already bound to another integration")
        return {"credential_id": existing["credential_id"], "token": None, "already_present": True}
    conn.execute(
        """
        INSERT INTO integration_credentials (
            credential_id, integration_id, token_prefix, token_hash, created_at, created_by
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (credential_id, integration_id, plaintext[:10], token_hash, now_iso(), actor),
    )
    conn.commit()
    audit(conn, integration_id, "credential.issued", actor,
          {"credential_id": credential_id, "token_prefix": plaintext[:10]})
    return {"credential_id": credential_id, "token": plaintext, "token_prefix": plaintext[:10]}


def list_credentials(conn: sqlite3.Connection, integration_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT credential_id, integration_id, token_prefix, created_at, created_by,
               revoked_at, revoked_by, last_used_at
        FROM integration_credentials WHERE integration_id = ? ORDER BY created_at
        """,
        (integration_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def revoke_credential(
    conn: sqlite3.Connection, integration_id: str, credential_id: str, actor: str
) -> bool:
    cur = conn.execute(
        "UPDATE integration_credentials SET revoked_at = ?, revoked_by = ?"
        " WHERE integration_id = ? AND credential_id = ? AND revoked_at IS NULL",
        (now_iso(), actor, integration_id, credential_id),
    )
    conn.commit()
    if cur.rowcount:
        audit(conn, integration_id, "credential.revoked", actor, {"credential_id": credential_id})
    return bool(cur.rowcount)


def resolve_token(conn: sqlite3.Connection, token: str) -> tuple[dict[str, Any] | None, str]:
    """Map a presented token to its integration.

    Returns ``(integration, reason)``. ``integration`` is None unless the
    credential is live and the integration is active; ``reason`` says why,
    without revealing whether the token ever existed to an unauthenticated
    caller (the API layer collapses every failure into a single 401).
    """
    if not token or not token.startswith(TOKEN_PREFIX):
        return None, "malformed"
    row = conn.execute(
        "SELECT credential_id, integration_id, revoked_at, last_used_at"
        " FROM integration_credentials WHERE token_hash = ?",
        (hash_token(token),),
    ).fetchone()
    if row is None:
        return None, "unknown"
    if row["revoked_at"]:
        return None, "credential_revoked"
    integration = get_integration(conn, row["integration_id"])
    if integration is None:
        return None, "unknown"
    if integration["status"] != STATUS_ACTIVE:
        return None, f"integration_{integration['status']}"
    # Throttled: one write per credential per minute keeps SQLite out of the
    # hot path when a gateway calls in on every request.
    last_used = row["last_used_at"]
    stale = True
    if last_used:
        try:
            stale = (datetime.now(timezone.utc) - datetime.fromisoformat(last_used)).total_seconds() > 60
        except ValueError:
            stale = True
    if stale:
        conn.execute(
            "UPDATE integration_credentials SET last_used_at = ? WHERE credential_id = ?",
            (now_iso(), row["credential_id"]),
        )
        conn.commit()
    integration["credential_id"] = row["credential_id"]
    return integration, "ok"


# ---------------------------------------------------------------------------
# Gateway decision index
#
# Not a response cache: every check is evaluated fresh. The index lets an
# Envoy access-log record (keyed by Envoy's x-request-id) be matched back to
# the decision Agent7 made for that request.
# ---------------------------------------------------------------------------

def put_gateway_decision(
    conn: sqlite3.Connection, integration_id: str, request_id: str, action_id: str, summary: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO gateway_requests (integration_id, request_key, action_id, response_json, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (integration_id, request_id, action_id, _json(summary), now_iso()),
    )
    conn.commit()


def find_gateway_decision(conn: sqlite3.Connection, system_id: str, request_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT g.integration_id, g.action_id, g.response_json, g.created_at
        FROM gateway_requests AS g JOIN integrations AS i ON i.integration_id = g.integration_id
        WHERE i.system_id = ? AND g.request_key = ?
        ORDER BY g.created_at DESC LIMIT 1
        """,
        (system_id, request_id),
    ).fetchone()
    if row is None:
        return None
    return {**json.loads(row["response_json"]), "integration_id": row["integration_id"],
            "action_id": row["action_id"], "indexed_at": row["created_at"]}


def find_gateway_decision_by_id(conn: sqlite3.Connection, system_id: str, decision_id: str) -> dict[str, Any] | None:
    rows = conn.execute(
        """
        SELECT g.integration_id, g.action_id, g.request_key, g.response_json, g.created_at
        FROM gateway_requests AS g JOIN integrations AS i ON i.integration_id = g.integration_id
        WHERE i.system_id = ? ORDER BY g.created_at DESC LIMIT 2000
        """,
        (system_id,),
    ).fetchall()
    for row in rows:
        summary = json.loads(row["response_json"])
        if summary.get("decision_id") == decision_id:
            return {**summary, "integration_id": row["integration_id"], "action_id": row["action_id"],
                    "request_id": row["request_key"], "indexed_at": row["created_at"]}
    return None


# ---------------------------------------------------------------------------
# Discovered routes: traffic seen that no route map classifies
# ---------------------------------------------------------------------------

def record_discovered_route(
    conn: sqlite3.Connection, system_id: str, method: str, route: str, source: str, count: int = 1
) -> None:
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO discovered_routes (system_id, method, route, source, first_seen, last_seen, count)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(system_id, method, route, source)
        DO UPDATE SET last_seen = excluded.last_seen, count = count + excluded.count
        """,
        (system_id, method[:10], route[:300], source[:40], ts, ts, count),
    )
    conn.commit()


def list_discovered_routes(conn: sqlite3.Connection, system_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM discovered_routes WHERE system_id = ? ORDER BY last_seen DESC LIMIT 500",
        (system_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Cloud connector runs and observations
# ---------------------------------------------------------------------------

def insert_connector_run(conn: sqlite3.Connection, run: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO connector_runs (
            run_id, integration_id, started_at, finished_at, status,
            permissions_json, summary_json, errors_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (run["run_id"], run["integration_id"], run["started_at"], run.get("finished_at"),
         run["status"], _json(run.get("permissions") or {}), _json(run.get("summary") or {}),
         _json(run.get("errors") or [])),
    )
    conn.commit()


def list_connector_runs(conn: sqlite3.Connection, integration_id: str, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM connector_runs WHERE integration_id = ? ORDER BY started_at DESC LIMIT ?",
        (integration_id, limit),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["permissions"] = json.loads(item.pop("permissions_json"))
        item["summary"] = json.loads(item.pop("summary_json"))
        item["errors"] = json.loads(item.pop("errors_json"))
        out.append(item)
    return out


def upsert_config_observation(conn: sqlite3.Connection, obs: dict[str, Any]) -> bool:
    """Insert an observation; returns False when the identical one exists."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO config_observations (
            observation_id, integration_id, organization_id, system_id, provider, kind,
            resource_type, resource_name, observed_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (obs["observation_id"], obs["integration_id"], obs["organization_id"], obs["system_id"],
         obs["provider"], obs["kind"], obs["resource_type"], obs["resource_name"],
         obs["observed_at"], _json(obs)),
    )
    conn.commit()
    return bool(cur.rowcount)


def list_config_observations(
    conn: sqlite3.Connection,
    *,
    system_id: str | None = None,
    integration_id: str | None = None,
    kind: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    sql = "SELECT payload_json FROM config_observations WHERE 1=1"
    params: list[Any] = []
    if system_id:
        sql += " AND system_id = ?"
        params.append(system_id)
    if integration_id:
        sql += " AND integration_id = ?"
        params.append(integration_id)
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY observed_at DESC LIMIT ?"
    params.append(limit)
    return [json.loads(r["payload_json"]) for r in conn.execute(sql, params).fetchall()]


def reset(conn: sqlite3.Connection) -> None:
    for table in ("gateway_requests", "connector_runs", "config_observations", "discovered_routes"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
