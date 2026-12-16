"""Tamper-evident audit chain over action decisions.

Each chained row (currently ``action_decisions``) gets an entry in
``audit_chain``: a digest over the row's canonical contents and the previous
entry's digest. Changing a stored decision, deleting one, or removing or
reordering chain entries breaks verification at a specific sequence number.

Two limits, stated plainly:

* Without ``AGENT7_AUDIT_KEY`` the digest is plain SHA-256. Anyone who can write
  the database can recompute it. With the key set, the digest is HMAC-SHA256,
  and verification without the key reports ``cannot_verify`` rather than
  passing. Either way, anchor the head hash somewhere the database writer
  cannot reach (GET /audit/verify returns it) for real immutability.
* Rows written before the chain existed have no entry. Verification counts them
  as ``unchained`` and reports ``incomplete``, never ``intact``, until
  POST /audit/backfill links them.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any

GENESIS = "GENESIS"
MAC_SHA256 = "sha256"
MAC_HMAC = "hmac-sha256"

#: table -> (key column). Only tables listed here are chained. All are insert-only:
#: the SDK's delete-and-replace outcome table (action_records) is deliberately not chained.
CHAINED_TABLES: dict[str, str] = {
    "action_decisions": "decision_id",
    "proxy_outcomes": "outcome_id",
    "proxy_usage": "usage_id",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_chain (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ref_id TEXT NOT NULL UNIQUE,
    system_id TEXT,
    prev_hash TEXT NOT NULL UNIQUE,
    row_hash TEXT NOT NULL,
    mac_alg TEXT NOT NULL,
    created_at TEXT NOT NULL,
    backfilled INTEGER NOT NULL DEFAULT 0
);
"""


class ChainError(Exception):
    pass


def _key() -> bytes | None:
    raw = os.environ.get("AGENT7_AUDIT_KEY", "")
    return raw.encode("utf-8") if len(raw) >= 32 else None


#: Columns added after rows of a table were already chained. NULL there means "not recorded", so it is
#: left out of the hash, which keeps older digests valid. A non-NULL value is always hashed.
_LATE_COLUMNS: dict[str, frozenset[str]] = {
    "*": frozenset({"evidence_class"}),  # every table
    "proxy_usage": frozenset({"evidence_class", "integration_id", "credential_id", "department", "team",
                              "purpose", "routed_task", "organization_id", "cache_write_tokens",
                              "cache_read_tokens", "usage_estimated"}),
}


def _canonical(row: dict[str, Any], table: str = "*") -> str:
    late = _LATE_COLUMNS.get(table, _LATE_COLUMNS["*"])
    row = {key: value for key, value in row.items() if not (key in late and value is None)}
    return json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _digest(prev_hash: str, kind: str, ref_id: str, canonical: str, mac_alg: str,
            system_id: str | None, backfilled: bool) -> str:
    # system_id and backfilled are hashed too: changing either one must break the chain.
    message = f"{prev_hash}\n{kind}\n{ref_id}\n{system_id or ''}\n{int(backfilled)}\n{canonical}".encode("utf-8")
    if mac_alg == MAC_HMAC:
        key = _key()
        if key is None:
            raise ChainError("audit key unavailable for an HMAC-chained entry")
        return hmac.new(key, message, hashlib.sha256).hexdigest()
    return hashlib.sha256(message).hexdigest()


def _head(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT row_hash FROM audit_chain ORDER BY seq DESC LIMIT 1").fetchone()
    return row["row_hash"] if row else GENESIS


def _read_row(conn: sqlite3.Connection, table: str, key_col: str, key: str) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT * FROM {table} WHERE {key_col} = ?", (key,)).fetchone()
    return dict(row) if row else None


def append(conn: sqlite3.Connection, table: str, key: str, system_id: str | None, *,
           backfilled: bool = False) -> bool:
    """Chain one row. Call after its INSERT and before the caller commits.

    Idempotent: a row that is already chained is left alone. Rewriting a chained
    row later is therefore detected by verify, not silently re-chained.
    Returns True if an entry was written.
    """
    key_col = CHAINED_TABLES[table]
    if conn.execute("SELECT 1 FROM audit_chain WHERE ref_id = ?", (key,)).fetchone():
        return False
    row = _read_row(conn, table, key_col, key)
    if row is None:
        raise ChainError(f"cannot chain missing {table} row {key}")
    mac_alg = MAC_HMAC if _key() else MAC_SHA256
    prev = _head(conn)
    digest = _digest(prev, table, key, _canonical(row, table), mac_alg, system_id, backfilled)
    # prev_hash is UNIQUE: two writers racing on the same head cannot both link to it.
    conn.execute(
        "INSERT INTO audit_chain (kind, ref_id, system_id, prev_hash, row_hash, mac_alg, created_at, backfilled)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (table, key, system_id, prev, digest, mac_alg, datetime.now(timezone.utc).isoformat(), int(backfilled)),
    )
    return True


def verify(conn: sqlite3.Connection) -> dict[str, Any]:
    """Walk the whole chain. Returns a status and the first problem found.

    status: ``intact`` (chain consistent and every chained row unchanged, and no
    unchained rows), ``empty`` (no chain entries and no rows to chain: nothing
    was verified, so this is not "intact"), ``incomplete`` (consistent, but some
    rows are not chained), ``broken`` (a link, row or digest failed), or
    ``cannot_verify`` (an HMAC entry exists and no key is configured).

    ``scope`` says what the chain covers. Rows outside ``CHAINED_TABLES`` are
    not covered by ``intact``.
    """
    entries = conn.execute("SELECT * FROM audit_chain ORDER BY seq").fetchall()
    expected_prev = GENESIS
    problems: list[dict[str, Any]] = []
    key_missing = False
    seen_hmac = False
    for entry in entries:
        seq = entry["seq"]
        if entry["prev_hash"] != expected_prev:
            problems.append({"seq": seq, "ref_id": entry["ref_id"], "problem": "link_broken"})
            break
        if entry["mac_alg"] == MAC_HMAC:
            seen_hmac = True
        elif seen_hmac and _key() is not None:
            # Plain SHA-256 after keyed entries: someone rewrote the algorithm to avoid the key.
            problems.append({"seq": seq, "ref_id": entry["ref_id"], "problem": "algorithm_downgrade"})
            break
        table = entry["kind"]
        key_col = CHAINED_TABLES.get(table)
        row = _read_row(conn, table, key_col, entry["ref_id"]) if key_col else None
        if row is None:
            problems.append({"seq": seq, "ref_id": entry["ref_id"], "problem": "row_missing"})
            break
        if entry["mac_alg"] == MAC_HMAC and _key() is None:
            key_missing = True
            break
        digest = _digest(entry["prev_hash"], table, entry["ref_id"], _canonical(row, table), entry["mac_alg"],
                         entry["system_id"], bool(entry["backfilled"]))
        if not hmac.compare_digest(digest, entry["row_hash"]):
            problems.append({"seq": seq, "ref_id": entry["ref_id"], "problem": "row_altered"})
            break
        expected_prev = entry["row_hash"]

    unchained = _unchained_count(conn)
    backfilled = conn.execute("SELECT COUNT(*) FROM audit_chain WHERE backfilled = 1").fetchone()[0]
    head = entries[-1]["row_hash"] if entries else GENESIS
    if problems:
        status = "broken"
    elif key_missing:
        status = "cannot_verify"
    elif unchained:
        status = "incomplete"
    elif not entries:
        status = "empty"
    elif backfilled:
        # Consistent now, but these rows were chained after they were written: the chain
        # cannot show what they looked like at write time.
        status = "backfilled"
    else:
        status = "intact"
    return {
        "status": status,
        "entries": len(entries),
        "unchained_rows": unchained,
        "backfilled_entries": backfilled,
        "head_hash": head,
        "keyed": _key() is not None,
        "scope": {"tables": sorted(CHAINED_TABLES), "not_covered": list(NOT_COVERED)},
        "problems": problems,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


#: Evidence the chain does NOT cover. Stated in every verify response.
NOT_COVERED = (
    "action_records", "evidence events", "integration and token tables",
    "proxy approvals, tools, models and budgets (human approvals are not chained)",
    "ACAP versions and governed actions",
    "deletion of the newest entries together with their rows (detectable only against an external anchor "
    "such as the head hash)",
)


def _unchained_count(conn: sqlite3.Connection) -> int:
    total = 0
    for table, key_col in CHAINED_TABLES.items():
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE {key_col} NOT IN (SELECT ref_id FROM audit_chain)"
        ).fetchone()
        total += int(row["n"])
    return total


def backfill(conn: sqlite3.Connection) -> int:
    """Chain rows written before the chain existed, in creation order. Returns how many."""
    added = 0
    for table, key_col in CHAINED_TABLES.items():
        rows = conn.execute(
            f"SELECT {key_col} AS k, system_id FROM {table} WHERE {key_col} NOT IN "
            "(SELECT ref_id FROM audit_chain) ORDER BY created_at, rowid"
        ).fetchall()
        for row in rows:
            if append(conn, table, row["k"], row["system_id"], backfilled=True):
                added += 1
    conn.commit()
    return added


def export_entries(conn: sqlite3.Connection, system_id: str | None = None,
                   limit: int = 1000) -> list[dict[str, Any]]:
    """Chain entries with the chained row they cover, in sequence order."""
    sql = "SELECT * FROM audit_chain"
    params: list[Any] = []
    if system_id:
        sql += " WHERE system_id = ?"
        params.append(system_id)
    sql += " ORDER BY seq LIMIT ?"
    params.append(limit)
    out = []
    for entry in conn.execute(sql, params).fetchall():
        item = dict(entry)
        table = item["kind"]
        key_col = CHAINED_TABLES.get(table)
        item["record"] = _read_row(conn, table, key_col, item["ref_id"]) if key_col else None
        out.append(item)
    return out
