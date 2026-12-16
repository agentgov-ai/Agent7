"""Envoy ext_authz endpoint and versioned argument policies.

``ANY /authz/envoy/{path}`` -- Envoy's HTTP ext_authz service. Envoy calls
``path_prefix + original path``, so ``/authz/envoy/orders/cancel``
authorizes ``/orders/cancel``. 200 allows; 403 denies. Any error here
surfaces to Envoy as a 5xx, which a fail-closed filter also turns into a
denial: there is no path on which an Agent7 failure lets a request through.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import db
from ..enforcement import _latest_acap
from . import catalog, gateway, refresh, store
from .pipeline import run_runtime_rules
from .router import principal_of

router = APIRouter(tags=["gateway"])

AUTHZ_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]


@router.api_route("/authz/envoy/{full_path:path}", methods=AUTHZ_METHODS, include_in_schema=True)
async def envoy_authz(full_path: str, request: Request) -> JSONResponse:
    integration = principal_of(request).integration
    if integration is None or integration["integration_type"] != catalog.GATEWAY:
        return JSONResponse({"allowed": False, "detail": "gateway integration token required"}, status_code=403)
    body = await request.body()
    path = "/" + full_path
    conn = db.connect()
    try:
        result = gateway.decide(
            conn, integration,
            method=request.method, path=path, query=request.url.query,
            headers=request.headers, body=body,
        )
        if result["blocked"]:
            run_runtime_rules(conn, integration["system_id"])
    finally:
        conn.close()
    refresh.schedule_assessment(integration["system_id"])
    return JSONResponse(result["body"], status_code=result["status"], headers=result["headers"])


# ---------------------------------------------------------------------------
# Argument policy: a new ACAP version, never an in-place edit
# ---------------------------------------------------------------------------

class ArgumentPattern(BaseModel):
    id: str = Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_.-]+$")
    pattern: str = Field(min_length=1, max_length=gateway.MAX_PATTERN_LENGTH)
    description: str | None = Field(default=None, max_length=300)


class ArgumentPolicyRequest(BaseModel):
    denied_argument_patterns: list[ArgumentPattern] = Field(default_factory=list, max_length=20)
    reason: str | None = Field(default=None, max_length=500)


@router.put("/systems/{system_id}/acap/capabilities/{capability_ref}/argument-policy")
def put_argument_policy(system_id: str, capability_ref: str, body: ArgumentPolicyRequest,
                        request: Request) -> dict[str, Any]:
    """Create ACAP v(n+1) with new argument rules for one allowed capability.

    Policy is versioned and append-only: every evaluation records the ACAP
    version it used, so a change is auditable and takes effect on the next
    request without redeploying anything.
    """
    from ..validation import SCHEMA_PATH  # noqa: F401
    from ai_governance.enforcement import _compile_patterns

    patterns = [p.model_dump(exclude_none=True) for p in body.denied_argument_patterns]
    try:
        _compile_patterns(patterns)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    actor = principal_of(request).actor
    conn = db.connect()
    try:
        acap = _latest_acap(conn, system_id)
        if acap is None:
            raise HTTPException(status_code=404, detail=f"no ACAP version for system: {system_id}")
        allowed = [dict(c) for c in acap.get("allowed_capabilities") or []]
        target = next((c for c in allowed if capability_ref in (c.get("capability_id"), c.get("name"))), None)
        if target is None:
            raise HTTPException(status_code=404,
                                detail=f"{capability_ref} is not an allowed capability in {acap['acap_version_id']}")
        previous = target.get("denied_argument_patterns") or []
        target["denied_argument_patterns"] = patterns
        number = db.next_acap_version_number(conn, system_id)
        version = {
            **{k: v for k, v in acap.items() if k not in ("acap_version_id", "version_number")},
            "acap_version_id": f"ACAP-{system_id}-v{number}",
            "system_id": system_id,
            "version_number": number,
            "status": "edited",
            "generated_at": store.now_iso(),
            "allowed_capabilities": allowed,
            "derived_from": {
                "acap_version_id": acap["acap_version_id"],
                "change": "argument_policy",
                "capability_id": target.get("capability_id"),
                "changed_by": actor,
                "reason": body.reason,
            },
        }
        db.insert_acap_version(conn, version)
        store.audit(conn, None, "policy.argument_policy_changed", actor, {
            "system_id": system_id,
            "capability_id": target.get("capability_id"),
            "from_version": acap["acap_version_id"],
            "to_version": version["acap_version_id"],
            "previous_pattern_ids": [p.get("id") if isinstance(p, dict) else None for p in previous],
            "pattern_ids": [p["id"] for p in patterns],
        })
    finally:
        conn.close()
    return {
        "acap_version_id": version["acap_version_id"],
        "version_number": number,
        "capability": {"capability_id": target.get("capability_id"), "name": target.get("name"),
                       "denied_argument_patterns": patterns},
    }
