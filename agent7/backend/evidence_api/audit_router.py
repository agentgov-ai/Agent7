"""Operator routes for the audit chain: verify, export and backfill.

Operator-only under the normal management rules (integration tokens cannot
reach ``/audit/``). Export returns newline-delimited JSON so an external
collector or auditor can store it, and the head hash lets them anchor it.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from . import audit_chain, db
from .proxy.router import require_operator

router = APIRouter(tags=["audit"])


@router.get("/audit/verify", dependencies=[Depends(require_operator)])
def verify_chain() -> dict[str, Any]:
    conn = db.connect()
    try:
        return audit_chain.verify(conn)
    finally:
        conn.close()


@router.post("/audit/backfill", dependencies=[Depends(require_operator)])
def backfill_chain() -> dict[str, Any]:
    conn = db.connect()
    try:
        added = audit_chain.backfill(conn)
        return {"added": added, "verification": audit_chain.verify(conn)}
    finally:
        conn.close()


@router.get("/audit/export", dependencies=[Depends(require_operator)])
def export_chain(system_id: str | None = Query(default=None, max_length=120),
                 limit: int = Query(default=1000, ge=1, le=10000)) -> Response:
    conn = db.connect()
    try:
        entries = audit_chain.export_entries(conn, system_id=system_id, limit=limit)
        head = audit_chain.verify(conn)["head_hash"]
    finally:
        conn.close()
    body ="".join(json.dumps(e, sort_keys=True, default=str) + "\n" for e in entries)
    return Response(content=body, media_type="application/x-ndjson",
                    headers={"X-Agent7-Chain-Head": head})
