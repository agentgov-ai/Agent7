"""Persistence for framework sources, snapshots and normalized requirements.

Snapshots and requirements are append-only. Re-syncing a source that has
changed upstream writes a *new* snapshot with a new ``framework_version`` and
leaves every earlier snapshot -- and therefore every historical assessment
that referenced it -- exactly as it was.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .model import Requirement, SourceSnapshot

SCHEMA = """
CREATE TABLE IF NOT EXISTS framework_sources (
    source_id TEXT PRIMARY KEY,
    framework_id TEXT NOT NULL,
    framework_name TEXT NOT NULL,
    publisher TEXT NOT NULL,
    source_url TEXT NOT NULL,
    adapter TEXT NOT NULL,
    version_label TEXT,
    authority_note TEXT,
    options_json TEXT NOT NULL DEFAULT '{}',
    fallback_snapshot TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    sync_status TEXT NOT NULL DEFAULT 'never_synced',
    last_sync_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    current_snapshot_id TEXT,
    registered_at TEXT NOT NULL,
    source_name TEXT,
    authority_type TEXT,
    canonical_url TEXT,
    fetch_url TEXT,
    source_format TEXT,
    licence_or_attribution TEXT,
    version_strategy TEXT,
    latest_discovered_version TEXT,
    last_successful_version TEXT,
    last_checked_at TEXT,
    last_changed_at TEXT,
    next_check_at TEXT,
    check_interval_seconds INTEGER NOT NULL DEFAULT 86400,
    etag TEXT,
    last_modified TEXT,
    content_hash TEXT,
    created_at TEXT,
    updated_at TEXT
);

-- Every synchronisation attempt, successful or not. The dashboard reads the
-- latest row per source; operators read the history when a source starts
-- failing intermittently.
CREATE TABLE IF NOT EXISTS framework_sync_runs (
    run_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    trigger TEXT NOT NULL,
    http_status INTEGER,
    fetch_url TEXT,
    snapshot_id TEXT,
    created_new_version INTEGER NOT NULL DEFAULT 0,
    added_count INTEGER NOT NULL DEFAULT 0,
    changed_count INTEGER NOT NULL DEFAULT 0,
    removed_count INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_sync_runs_source
    ON framework_sync_runs (source_id, started_at DESC);

-- What moved between two snapshots. Append-only: a change record is evidence
-- that a publisher revised something on a date, and stays true afterwards.
CREATE TABLE IF NOT EXISTS framework_requirement_changes (
    change_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    framework_id TEXT NOT NULL,
    previous_snapshot_id TEXT,
    new_snapshot_id TEXT,
    previous_version TEXT,
    new_version TEXT,
    requirement_id TEXT NOT NULL,
    change_kind TEXT NOT NULL,
    previous_hash TEXT,
    new_hash TEXT,
    previous_title TEXT,
    new_title TEXT,
    source_ref TEXT,
    detail TEXT,
    detected_at TEXT NOT NULL,
    review_status TEXT NOT NULL DEFAULT 'not_required',
    reviewed_by TEXT,
    reviewed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_requirement_changes_snapshot
    ON framework_requirement_changes (new_snapshot_id, change_kind);
CREATE INDEX IF NOT EXISTS idx_requirement_changes_source
    ON framework_requirement_changes (source_id, detected_at DESC);

-- A single-row-per-key advisory lock, so two workers cannot sync or assess
-- the same thing at once. SQLite has no advisory locks of its own.
CREATE TABLE IF NOT EXISTS framework_job_locks (
    lock_key TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS framework_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    framework_id TEXT NOT NULL,
    framework_version TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    cache_ref TEXT,
    retrieval_mode TEXT NOT NULL,
    upstream_revision TEXT,
    requirement_count INTEGER NOT NULL DEFAULT 0,
    notes_json TEXT NOT NULL DEFAULT '[]',
    fetch_url TEXT,
    etag TEXT,
    last_modified TEXT,
    status TEXT NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS framework_requirements (
    requirement_uid TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    framework_id TEXT NOT NULL,
    framework_version TEXT NOT NULL,
    requirement_id TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    section TEXT,
    official_mitigations_json TEXT NOT NULL DEFAULT '[]',
    extra_json TEXT NOT NULL DEFAULT '{}',
    requirement_kind TEXT NOT NULL DEFAULT 'core_outcome',
    normative_hash TEXT,
    PRIMARY KEY (snapshot_id, requirement_uid)
);

CREATE INDEX IF NOT EXISTS idx_requirements_snapshot
    ON framework_requirements (snapshot_id);
CREATE INDEX IF NOT EXISTS idx_snapshots_source
    ON framework_snapshots (source_id, retrieved_at DESC);

CREATE TABLE IF NOT EXISTS requirement_results (
    result_id TEXT PRIMARY KEY,
    assessment_id TEXT,
    system_id TEXT NOT NULL,
    requirement_uid TEXT NOT NULL,
    framework_id TEXT NOT NULL,
    framework_version TEXT NOT NULL,
    requirement_id TEXT NOT NULL,
    status TEXT NOT NULL,
    evaluation_method TEXT NOT NULL,
    rule_version TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_requirement_results_system
    ON requirement_results (system_id, created_at DESC);
"""


#: Marks the requirement-row keying fixed below. Bumped only when a stored
#: table must be rebuilt rather than migrated in place.
REQUIREMENTS_TABLE_KEY = "PRIMARY KEY (snapshot_id, requirement_uid)"


#: Columns added after the tables first shipped. Each is applied with ALTER
#: TABLE so an existing database keeps every row it already holds.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("framework_sources", "source_name", "TEXT"),
    ("framework_sources", "authority_type", "TEXT"),
    ("framework_sources", "canonical_url", "TEXT"),
    ("framework_sources", "fetch_url", "TEXT"),
    ("framework_sources", "source_format", "TEXT"),
    ("framework_sources", "licence_or_attribution", "TEXT"),
    ("framework_sources", "version_strategy", "TEXT"),
    ("framework_sources", "latest_discovered_version", "TEXT"),
    ("framework_sources", "last_successful_version", "TEXT"),
    ("framework_sources", "last_checked_at", "TEXT"),
    ("framework_sources", "last_changed_at", "TEXT"),
    ("framework_sources", "next_check_at", "TEXT"),
    ("framework_sources", "check_interval_seconds", "INTEGER NOT NULL DEFAULT 86400"),
    ("framework_sources", "etag", "TEXT"),
    ("framework_sources", "last_modified", "TEXT"),
    ("framework_sources", "content_hash", "TEXT"),
    ("framework_sources", "created_at", "TEXT"),
    ("framework_sources", "updated_at", "TEXT"),
    ("framework_snapshots", "fetch_url", "TEXT"),
    ("framework_snapshots", "etag", "TEXT"),
    ("framework_snapshots", "last_modified", "TEXT"),
    ("framework_snapshots", "status", "TEXT NOT NULL DEFAULT 'active'"),
    ("framework_requirements", "requirement_kind", "TEXT NOT NULL DEFAULT 'core_outcome'"),
    ("framework_requirements", "normative_hash", "TEXT"),
)


def init_framework_tables(conn: sqlite3.Connection) -> None:
    _rebuild_requirements_if_mis_keyed(conn)
    conn.executescript(SCHEMA)
    _migrate_columns(conn)
    conn.commit()


def _migrate_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created.

    ALTER TABLE ADD COLUMN rather than a rebuild, so existing sources,
    snapshots, requirements and results survive the upgrade untouched.
    """
    for table, column, column_type in _ADDED_COLUMNS:
        try:
            conn.execute(f"SELECT {column} FROM {table} LIMIT 0")
        except sqlite3.OperationalError:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")
            except sqlite3.OperationalError:  # pragma: no cover - table absent
                continue
    # Backfill the provenance fields a pre-migration row could not have had,
    # using what that row does hold rather than inventing values.
    conn.execute(
        """
        UPDATE framework_sources
           SET fetch_url = COALESCE(fetch_url, source_url),
               canonical_url = COALESCE(canonical_url, source_url),
               source_name = COALESCE(source_name, framework_name),
               created_at = COALESCE(created_at, registered_at),
               updated_at = COALESCE(updated_at, registered_at),
               last_checked_at = COALESCE(last_checked_at, last_sync_at)
        """
    )


def _rebuild_requirements_if_mis_keyed(conn: sqlite3.Connection) -> None:
    """Drop a ``framework_requirements`` table keyed by requirement_uid alone.

    The first cut of this table made ``requirement_uid`` the primary key. Two
    snapshots that share a framework_version then collide, and writing the
    newer one silently empties the older -- which is precisely the history
    rewrite the registry exists to prevent. The rows are fully re-derivable
    from the cached snapshots, so the safe repair is to drop both tables and
    let the next sync repopulate them.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' "
        "AND name = 'framework_requirements'"
    ).fetchone()
    if row is None:
        return
    sql = row["sql"] if isinstance(row, sqlite3.Row) else row[0]
    if sql and REQUIREMENTS_TABLE_KEY in sql:
        return
    conn.execute("DROP TABLE IF EXISTS framework_requirements")
    conn.execute("DROP TABLE IF EXISTS framework_snapshots")
    conn.execute("UPDATE framework_sources SET current_snapshot_id = NULL")
    conn.commit()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- sources ---------------------------------------------------------------

def upsert_source(conn: sqlite3.Connection, source: Any) -> None:
    """Register a configured source, preserving its existing sync state."""
    init_framework_tables(conn)
    existing = conn.execute(
        "SELECT source_id FROM framework_sources WHERE source_id = ?",
        (source.source_id,),
    ).fetchone()
    now = _now()
    common = (
        source.framework_id, source.framework_name, source.publisher,
        source.fetch_url, source.adapter, source.version_label,
        source.authority_note, json.dumps(source.options or {}),
        source.fallback_snapshot, 1 if source.enabled else 0,
        source.framework_name, source.authority_type, source.canonical_url,
        source.fetch_url, source.source_format, source.licence_or_attribution,
        source.version_strategy, int(source.check_interval_seconds), now,
    )
    if existing:
        # Configuration is refreshed; sync state and discovered versions are
        # left alone, because re-registering a source is not a re-check of it.
        conn.execute(
            """
            UPDATE framework_sources SET
                framework_id = ?, framework_name = ?, publisher = ?,
                source_url = ?, adapter = ?, version_label = ?,
                authority_note = ?, options_json = ?, fallback_snapshot = ?,
                enabled = ?, source_name = ?, authority_type = ?,
                canonical_url = ?, fetch_url = ?, source_format = ?,
                licence_or_attribution = ?, version_strategy = ?,
                check_interval_seconds = ?, updated_at = ?
            WHERE source_id = ?
            """,
            (*common, source.source_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO framework_sources (
                framework_id, framework_name, publisher, source_url, adapter,
                version_label, authority_note, options_json, fallback_snapshot,
                enabled, source_name, authority_type, canonical_url, fetch_url,
                source_format, licence_or_attribution, version_strategy,
                check_interval_seconds, updated_at,
                source_id, sync_status, registered_at, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'never_synced',?,?)
            """,
            (*common, source.source_id, now, now),
        )
    conn.commit()


def record_sync_result(
    conn: sqlite3.Connection,
    source_id: str,
    *,
    status: str,
    error: str | None = None,
    snapshot_id: str | None = None,
    latest_discovered_version: str | None = None,
    successful_version: str | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    content_hash: str | None = None,
    changed: bool = False,
    next_check_at: str | None = None,
) -> None:
    """Persist the outcome of one check.

    ``last_checked_at`` moves on every attempt; ``last_success_at`` only on a
    successful retrieval; ``last_changed_at`` only when the content actually
    differed. Keeping the three apart is what lets the dashboard distinguish
    "we checked and nothing changed" from "we have not been able to check".
    """
    init_framework_tables(conn)
    now = _now()
    succeeded = status in ("ok", "unchanged")
    conn.execute(
        """
        UPDATE framework_sources
           SET sync_status = ?,
               last_sync_at = ?,
               last_checked_at = ?,
               last_success_at = CASE WHEN ? THEN ? ELSE last_success_at END,
               last_changed_at = CASE WHEN ? THEN ? ELSE last_changed_at END,
               last_error = CASE WHEN ? THEN NULL ELSE ? END,
               current_snapshot_id = COALESCE(?, current_snapshot_id),
               latest_discovered_version = COALESCE(?, latest_discovered_version),
               last_successful_version = COALESCE(?, last_successful_version),
               etag = COALESCE(?, etag),
               last_modified = COALESCE(?, last_modified),
               content_hash = COALESCE(?, content_hash),
               next_check_at = COALESCE(?, next_check_at),
               updated_at = ?
         WHERE source_id = ?
        """,
        (
            status, now, now,
            1 if succeeded else 0, now,
            1 if changed else 0, now,
            1 if succeeded else 0, error,
            snapshot_id, latest_discovered_version, successful_version,
            etag, last_modified, content_hash, next_check_at, now,
            source_id,
        ),
    )
    conn.commit()


def _source_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "source_id": row["source_id"],
        "framework_id": row["framework_id"],
        "framework_name": row["framework_name"],
        "publisher": row["publisher"],
        "source_url": row["source_url"],
        "adapter": row["adapter"],
        "version_label": row["version_label"],
        "authority_note": row["authority_note"],
        "options": json.loads(row["options_json"] or "{}"),
        "fallback_snapshot": row["fallback_snapshot"],
        "enabled": bool(row["enabled"]),
        "sync_status": row["sync_status"],
        "last_sync_at": row["last_sync_at"],
        "last_success_at": row["last_success_at"],
        "last_error": row["last_error"],
        "current_snapshot_id": row["current_snapshot_id"],
        "registered_at": row["registered_at"],
        "source_name": _col(row, "source_name") or row["framework_name"],
        "authority_type": _col(row, "authority_type"),
        "canonical_url": _col(row, "canonical_url") or row["source_url"],
        "fetch_url": _col(row, "fetch_url") or row["source_url"],
        "source_format": _col(row, "source_format"),
        "licence_or_attribution": _col(row, "licence_or_attribution"),
        "version_strategy": _col(row, "version_strategy"),
        "latest_discovered_version": _col(row, "latest_discovered_version"),
        "last_successful_version": _col(row, "last_successful_version"),
        "last_checked_at": _col(row, "last_checked_at"),
        "last_changed_at": _col(row, "last_changed_at"),
        "next_check_at": _col(row, "next_check_at"),
        "check_interval_seconds": _col(row, "check_interval_seconds") or 86400,
        "etag": _col(row, "etag"),
        "last_modified": _col(row, "last_modified"),
        "content_hash": _col(row, "content_hash"),
        "created_at": _col(row, "created_at") or row["registered_at"],
        "updated_at": _col(row, "updated_at") or row["registered_at"],
    }


def _col(row: sqlite3.Row, name: str) -> Any:
    """Read a column that may be absent on a pre-migration row."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def list_sources(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    init_framework_tables(conn)
    rows = conn.execute(
        "SELECT * FROM framework_sources ORDER BY framework_id, source_id"
    ).fetchall()
    return [_source_row(row) for row in rows]


def get_source(conn: sqlite3.Connection, source_id: str) -> dict[str, Any] | None:
    init_framework_tables(conn)
    row = conn.execute(
        "SELECT * FROM framework_sources WHERE source_id = ?", (source_id,)
    ).fetchone()
    return _source_row(row) if row else None


# --- snapshots -------------------------------------------------------------

def insert_snapshot(
    conn: sqlite3.Connection,
    snapshot: SourceSnapshot,
    requirements: list[Requirement],
) -> bool:
    """Write a snapshot and its requirements. Returns False if already stored.

    Identical bytes produce an identical ``snapshot_id``, so a no-change
    re-sync is a no-op rather than a duplicate version.
    """
    init_framework_tables(conn)
    exists = conn.execute(
        "SELECT 1 FROM framework_snapshots WHERE snapshot_id = ?",
        (snapshot.snapshot_id,),
    ).fetchone()
    if exists:
        return False

    conn.execute(
        """
        INSERT INTO framework_snapshots (
            snapshot_id, source_id, framework_id, framework_version,
            retrieved_at, source_hash, cache_ref, retrieval_mode,
            upstream_revision, requirement_count, notes_json,
            fetch_url, etag, last_modified, status
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            snapshot.snapshot_id, snapshot.source_id, snapshot.framework_id,
            snapshot.framework_version, snapshot.retrieved_at,
            snapshot.source_hash, snapshot.cache_ref, snapshot.retrieval_mode,
            snapshot.upstream_revision, len(requirements),
            json.dumps(snapshot.notes), snapshot.fetch_url, snapshot.etag,
            snapshot.last_modified, snapshot.status,
        ),
    )
    # A newer snapshot supersedes its predecessors for *reading*, but the old
    # rows stay exactly as they are so historical results still resolve.
    conn.execute(
        "UPDATE framework_snapshots SET status = 'superseded' "
        "WHERE source_id = ? AND snapshot_id != ?",
        (snapshot.source_id, snapshot.snapshot_id),
    )
    for requirement in requirements:
        conn.execute(
            """
            INSERT INTO framework_requirements (
                requirement_uid, snapshot_id, framework_id, framework_version,
                requirement_id, title, text, source_ref, section,
                official_mitigations_json, extra_json,
                requirement_kind, normative_hash
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                requirement.requirement_uid, requirement.snapshot_id,
                requirement.framework_id, requirement.framework_version,
                requirement.requirement_id, requirement.title, requirement.text,
                requirement.source_ref, requirement.section,
                json.dumps(requirement.official_mitigations),
                json.dumps(requirement.extra),
                requirement.requirement_kind, requirement.normative_hash,
            ),
        )
    conn.commit()
    return True


def _snapshot_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "snapshot_id": row["snapshot_id"],
        "source_id": row["source_id"],
        "framework_id": row["framework_id"],
        "framework_version": row["framework_version"],
        "retrieved_at": row["retrieved_at"],
        "source_hash": row["source_hash"],
        "cache_ref": row["cache_ref"],
        "retrieval_mode": row["retrieval_mode"],
        "upstream_revision": row["upstream_revision"],
        "requirement_count": row["requirement_count"],
        "notes": json.loads(row["notes_json"] or "[]"),
        "fetch_url": _col(row, "fetch_url"),
        "etag": _col(row, "etag"),
        "last_modified": _col(row, "last_modified"),
        "status": _col(row, "status") or "active",
    }


def list_snapshots(
    conn: sqlite3.Connection, source_id: str | None = None
) -> list[dict[str, Any]]:
    init_framework_tables(conn)
    if source_id:
        rows = conn.execute(
            "SELECT * FROM framework_snapshots WHERE source_id = ? "
            "ORDER BY retrieved_at DESC",
            (source_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM framework_snapshots ORDER BY retrieved_at DESC"
        ).fetchall()
    return [_snapshot_row(row) for row in rows]


def get_snapshot(conn: sqlite3.Connection, snapshot_id: str) -> dict[str, Any] | None:
    init_framework_tables(conn)
    row = conn.execute(
        "SELECT * FROM framework_snapshots WHERE snapshot_id = ?", (snapshot_id,)
    ).fetchone()
    return _snapshot_row(row) if row else None


def latest_snapshot(conn: sqlite3.Connection, source_id: str) -> dict[str, Any] | None:
    snapshots = list_snapshots(conn, source_id)
    return snapshots[0] if snapshots else None


# --- requirements ----------------------------------------------------------

def _requirement_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "requirement_uid": row["requirement_uid"],
        "snapshot_id": row["snapshot_id"],
        "framework_id": row["framework_id"],
        "framework_version": row["framework_version"],
        "requirement_id": row["requirement_id"],
        "title": row["title"],
        "text": row["text"],
        "source_ref": row["source_ref"],
        "section": row["section"],
        "official_mitigations": json.loads(row["official_mitigations_json"] or "[]"),
        "extra": json.loads(row["extra_json"] or "{}"),
        "requirement_kind": _col(row, "requirement_kind") or "core_outcome",
        "normative_hash": _col(row, "normative_hash"),
    }


def list_requirements(
    conn: sqlite3.Connection, snapshot_id: str
) -> list[dict[str, Any]]:
    init_framework_tables(conn)
    rows = conn.execute(
        "SELECT * FROM framework_requirements WHERE snapshot_id = ? "
        "ORDER BY requirement_id",
        (snapshot_id,),
    ).fetchall()
    return [_requirement_row(row) for row in rows]


def get_requirement(
    conn: sqlite3.Connection,
    requirement_uid: str,
    snapshot_id: str | None = None,
) -> dict[str, Any] | None:
    """One requirement. Without ``snapshot_id`` the newest snapshot wins."""
    init_framework_tables(conn)
    if snapshot_id:
        row = conn.execute(
            "SELECT * FROM framework_requirements "
            "WHERE requirement_uid = ? AND snapshot_id = ?",
            (requirement_uid, snapshot_id),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT r.* FROM framework_requirements AS r
            JOIN framework_snapshots AS s ON s.snapshot_id = r.snapshot_id
            WHERE r.requirement_uid = ?
            ORDER BY s.retrieved_at DESC LIMIT 1
            """,
            (requirement_uid,),
        ).fetchone()
    return _requirement_row(row) if row else None


# --- requirement results ---------------------------------------------------

def insert_requirement_results(
    conn: sqlite3.Connection,
    system_id: str,
    assessment_id: str | None,
    results: list[dict[str, Any]],
) -> int:
    init_framework_tables(conn)
    now = _now()
    written = 0
    for result in results:
        result_id = result.get("result_id")
        if not result_id:
            continue
        conn.execute(
            """
            INSERT OR REPLACE INTO requirement_results (
                result_id, assessment_id, system_id, requirement_uid,
                framework_id, framework_version, requirement_id, status,
                evaluation_method, rule_version, payload_json, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                result_id, assessment_id, system_id, result["requirement_uid"],
                result["framework_id"], result["framework_version"],
                result["requirement_id"], result["status"],
                result.get("evaluation_method", "unknown"),
                result.get("rule_version"), json.dumps(result), now,
            ),
        )
        written += 1
    conn.commit()
    return written


def list_requirement_results(
    conn: sqlite3.Connection,
    system_id: str,
    assessment_id: str | None = None,
) -> list[dict[str, Any]]:
    init_framework_tables(conn)
    if assessment_id:
        rows = conn.execute(
            "SELECT payload_json FROM requirement_results "
            "WHERE system_id = ? AND assessment_id = ? ORDER BY requirement_id",
            (system_id, assessment_id),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT payload_json FROM requirement_results "
            "WHERE system_id = ? ORDER BY created_at DESC, requirement_id",
            (system_id,),
        ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def reset_framework_data(conn: sqlite3.Connection) -> None:
    """Clear assessment-side data. Sources and snapshots are reference data
    and survive a reset -- re-syncing them needs the network."""
    init_framework_tables(conn)
    conn.execute("DELETE FROM requirement_results")
    conn.commit()


# --- requirement changes ---------------------------------------------------

def insert_requirement_changes(
    conn: sqlite3.Connection,
    source_id: str,
    framework_id: str,
    changes: list[Any],
    *,
    review_required_kinds: tuple[str, ...] = ("changed", "removed", "unable_to_compare"),
) -> int:
    """Record what moved between two snapshots.

    Append-only. A change record states that a publisher revised something on
    a date; that stays true no matter what happens afterwards.
    """
    init_framework_tables(conn)
    now = _now()
    written = 0
    for change in changes:
        data = change.to_dict() if hasattr(change, "to_dict") else dict(change)
        if data["change_kind"] == "unchanged":
            # Recording every unchanged requirement on every daily check would
            # bury the real changes. The counts still report them.
            continue
        change_id = "chg-" + hashlib.sha256(
            "|".join([
                source_id,
                str(data.get("previous_snapshot_id")),
                str(data.get("new_snapshot_id")),
                data["requirement_id"],
                data["change_kind"],
            ]).encode()
        ).hexdigest()[:16]
        conn.execute(
            """
            INSERT OR REPLACE INTO framework_requirement_changes (
                change_id, source_id, framework_id, previous_snapshot_id,
                new_snapshot_id, previous_version, new_version, requirement_id,
                change_kind, previous_hash, new_hash, previous_title, new_title,
                source_ref, detail, detected_at, review_status
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                change_id, source_id, framework_id,
                data.get("previous_snapshot_id"), data.get("new_snapshot_id"),
                data.get("previous_version"), data.get("new_version"),
                data["requirement_id"], data["change_kind"],
                data.get("previous_hash"), data.get("new_hash"),
                data.get("previous_title"), data.get("new_title"),
                data.get("source_ref"), data.get("detail"), now,
                "review_required"
                if data["change_kind"] in review_required_kinds
                else "not_required",
            ),
        )
        written += 1
    conn.commit()
    return written


def _change_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "change_id": row["change_id"],
        "source_id": row["source_id"],
        "framework_id": row["framework_id"],
        "previous_snapshot_id": row["previous_snapshot_id"],
        "new_snapshot_id": row["new_snapshot_id"],
        "previous_version": row["previous_version"],
        "new_version": row["new_version"],
        "requirement_id": row["requirement_id"],
        "change_kind": row["change_kind"],
        "previous_hash": row["previous_hash"],
        "new_hash": row["new_hash"],
        "previous_title": row["previous_title"],
        "new_title": row["new_title"],
        "source_ref": row["source_ref"],
        "detail": row["detail"],
        "detected_at": row["detected_at"],
        "review_status": row["review_status"],
        "reviewed_by": row["reviewed_by"],
        "reviewed_at": row["reviewed_at"],
    }


def list_requirement_changes(
    conn: sqlite3.Connection,
    source_id: str | None = None,
    snapshot_id: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    init_framework_tables(conn)
    clauses: list[str] = []
    params: list[Any] = []
    if source_id:
        clauses.append("source_id = ?")
        params.append(source_id)
    if snapshot_id:
        clauses.append("new_snapshot_id = ?")
        params.append(snapshot_id)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM framework_requirement_changes {where} "
        "ORDER BY detected_at DESC, requirement_id LIMIT ?",
        params,
    ).fetchall()
    return [_change_row(row) for row in rows]


def change_counts(conn: sqlite3.Connection, snapshot_id: str) -> dict[str, int]:
    """Added / changed / removed counts for one snapshot transition."""
    init_framework_tables(conn)
    rows = conn.execute(
        "SELECT change_kind, COUNT(*) AS n FROM framework_requirement_changes "
        "WHERE new_snapshot_id = ? GROUP BY change_kind",
        (snapshot_id,),
    ).fetchall()
    return {row["change_kind"]: int(row["n"]) for row in rows}


def requirements_needing_review(
    conn: sqlite3.Connection, framework_id: str | None = None
) -> list[dict[str, Any]]:
    """Changes a person still has to look at before their mapping is trusted."""
    init_framework_tables(conn)
    if framework_id:
        rows = conn.execute(
            "SELECT * FROM framework_requirement_changes "
            "WHERE review_status = 'review_required' AND framework_id = ? "
            "ORDER BY detected_at DESC",
            (framework_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM framework_requirement_changes "
            "WHERE review_status = 'review_required' ORDER BY detected_at DESC"
        ).fetchall()
    return [_change_row(row) for row in rows]


def mark_change_reviewed(
    conn: sqlite3.Connection, change_id: str, reviewed_by: str
) -> bool:
    init_framework_tables(conn)
    cursor = conn.execute(
        "UPDATE framework_requirement_changes "
        "SET review_status = 'reviewed', reviewed_by = ?, reviewed_at = ? "
        "WHERE change_id = ?",
        (reviewed_by, _now(), change_id),
    )
    conn.commit()
    return cursor.rowcount > 0


# --- synchronisation run history -------------------------------------------

def record_sync_run(conn: sqlite3.Connection, run: dict[str, Any]) -> None:
    init_framework_tables(conn)
    conn.execute(
        """
        INSERT OR REPLACE INTO framework_sync_runs (
            run_id, source_id, started_at, finished_at, status, trigger,
            http_status, fetch_url, snapshot_id, created_new_version,
            added_count, changed_count, removed_count, error, payload_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            run["run_id"], run["source_id"], run["started_at"],
            run.get("finished_at"), run["status"], run.get("trigger", "manual"),
            run.get("http_status"), run.get("fetch_url"), run.get("snapshot_id"),
            1 if run.get("created_new_version") else 0,
            int(run.get("added_count") or 0), int(run.get("changed_count") or 0),
            int(run.get("removed_count") or 0), run.get("error"),
            json.dumps(run.get("payload") or {}, default=str),
        ),
    )
    conn.commit()


def list_sync_runs(
    conn: sqlite3.Connection, source_id: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    init_framework_tables(conn)
    if source_id:
        rows = conn.execute(
            "SELECT * FROM framework_sync_runs WHERE source_id = ? "
            "ORDER BY started_at DESC LIMIT ?",
            (source_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM framework_sync_runs ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["created_new_version"] = bool(item["created_new_version"])
        item["payload"] = json.loads(item.pop("payload_json") or "{}")
        out.append(item)
    return out


# --- cross-worker job locking ----------------------------------------------

def acquire_lock(
    conn: sqlite3.Connection, key: str, owner: str, ttl_seconds: int = 900
) -> bool:
    """Take an advisory lock, or return False if another worker holds it.

    SQLite has no advisory locks, and the scheduler may run in several
    workers. Without this, two of them would sync the same source at the same
    second and race to write the same snapshot. The TTL means a worker that
    dies holding a lock does not block the next check forever.
    """
    init_framework_tables(conn)
    now = datetime.now(timezone.utc)
    conn.execute(
        "DELETE FROM framework_job_locks WHERE expires_at < ?", (now.isoformat(),)
    )
    try:
        conn.execute(
            "INSERT INTO framework_job_locks (lock_key, owner, acquired_at, expires_at) "
            "VALUES (?,?,?,?)",
            (
                key, owner, now.isoformat(),
                (now + timedelta(seconds=ttl_seconds)).isoformat(),
            ),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        conn.rollback()
        return False


def release_lock(conn: sqlite3.Connection, key: str, owner: str) -> bool:
    init_framework_tables(conn)
    cursor = conn.execute(
        "DELETE FROM framework_job_locks WHERE lock_key = ? AND owner = ?",
        (key, owner),
    )
    conn.commit()
    return cursor.rowcount > 0


def list_locks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    init_framework_tables(conn)
    return [dict(r) for r in conn.execute(
        "SELECT * FROM framework_job_locks ORDER BY lock_key"
    ).fetchall()]
