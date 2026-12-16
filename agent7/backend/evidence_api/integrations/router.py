"""HTTP API for integrations: management (operators) and self-service (connectors).

Routes stay thin: validation, then a call into ``store`` / ``health`` /
``onboarding``. Authentication has already happened in the middleware; the
principal is on ``request.state.principal``.
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .. import db
from . import catalog, health, onboarding, store
from .auth import Principal
from .config import ConfigError, validate_config

router = APIRouter(tags=["integrations"])


class IntegrationCreateRequest(BaseModel):
    system_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    name: str = Field(min_length=1, max_length=120)
    integration_type: str
    organization_id: str = Field(default=store.DEFAULT_ORGANIZATION, max_length=120,
                                 pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    deployment_id: str | None = Field(default=None, max_length=120)
    environment: str | None = Field(default=None, max_length=40)
    provider: str | None = Field(default=None, max_length=40)
    config: dict[str, Any] = Field(default_factory=dict)
    issue_credential: bool = True


class IntegrationConfigRequest(BaseModel):
    config: dict[str, Any]


class StatusChangeRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


def principal_of(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    return principal if isinstance(principal, Principal) else Principal("anonymous")


def agent7_url(request: Request) -> str:
    configured = os.environ.get("AGENT7_PUBLIC_URL")
    if configured:
        return configured.rstrip("/")
    return str(request.base_url).rstrip("/")


def _load(conn: Any, integration_id: str) -> dict[str, Any]:
    integration = store.get_integration(conn, integration_id)
    if integration is None:
        raise HTTPException(status_code=404, detail=f"integration not found: {integration_id}")
    return integration


@router.get("/integrations/catalog")
def get_catalog() -> dict[str, Any]:
    return {
        "types": [catalog.describe(t) for t in catalog.CATALOG],
        "implemented": list(catalog.IMPLEMENTED_TYPES),
        "evidence_classes": list(catalog.EVIDENCE_CLASSES),
    }


@router.get("/integrations")
def list_integrations_endpoint(
    system_id: str | None = Query(default=None),
    organization_id: str | None = Query(default=None),
) -> dict[str, Any]:
    conn = db.connect()
    try:
        items = store.list_integrations(conn, system_id=system_id, organization_id=organization_id)
        orgs = store.list_organizations(conn)
    finally:
        conn.close()
    public = [health.public_integration(i) for i in items]
    return {"count": len(public), "integrations": public, "organizations": orgs}


@router.post("/integrations")
def create_integration_endpoint(body: IntegrationCreateRequest, request: Request) -> dict[str, Any]:
    if body.integration_type not in catalog.IMPLEMENTED_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"integration_type must be one of {list(catalog.IMPLEMENTED_TYPES)}",
        )
    try:
        config = validate_config(body.integration_type, body.config)
    except ConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    actor = principal_of(request).actor
    conn = db.connect()
    try:
        integration = store.create_integration(
            conn,
            organization_id=body.organization_id,
            system_id=body.system_id,
            name=body.name,
            integration_type=body.integration_type,
            created_by=actor,
            deployment_id=body.deployment_id,
            environment=body.environment,
            provider=body.provider or ("gcp" if body.integration_type == catalog.CLOUD_GCP else None),
            config=config,
        )
        credential: dict[str, Any] | None = None
        # Cloud connectors authenticate with Agent7's own workload identity,
        # so they need no inbound credential at all.
        if body.issue_credential and body.integration_type != catalog.CLOUD_GCP:
            credential = store.issue_credential(conn, integration["integration_id"], actor)
    finally:
        conn.close()
    token = credential["token"] if credential else None
    return {
        "integration": health.public_integration(integration),
        "credential": (
            {"credential_id": credential["credential_id"], "token": token,
             "notice": "This token is shown once. Store it in a secret manager now."}
            if credential else None
        ),
        "setup": onboarding.setup_steps(integration, agent7_url(request), token),
    }


@router.get("/integrations/audit")
def list_audit_endpoint(limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
    conn = db.connect()
    try:
        entries = store.list_audit(conn, None, limit)
    finally:
        conn.close()
    return {"count": len(entries), "audit": entries}


@router.get("/integrations/{integration_id}")
def get_integration_endpoint(integration_id: str, request: Request) -> dict[str, Any]:
    conn = db.connect()
    try:
        integration = _load(conn, integration_id)
        credentials = store.list_credentials(conn, integration_id)
        audit = store.list_audit(conn, integration_id, 50)
        runs = store.list_connector_runs(conn, integration_id, 10)
    finally:
        conn.close()
    return {
        "integration": health.public_integration(integration),
        "credentials": credentials,
        "audit": audit,
        "connector_runs": runs,
        "setup": onboarding.setup_steps(integration, agent7_url(request)),
    }


@router.patch("/integrations/{integration_id}/config")
def patch_integration_config(
    integration_id: str, body: IntegrationConfigRequest, request: Request
) -> dict[str, Any]:
    conn = db.connect()
    try:
        integration = _load(conn, integration_id)
        if integration["status"] == store.STATUS_REVOKED:
            raise HTTPException(status_code=409, detail="revoked integrations cannot be changed")
        try:
            config = validate_config(integration["integration_type"], body.config)
        except ConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        updated = store.update_integration_config(conn, integration_id, config, principal_of(request).actor)
    finally:
        conn.close()
    assert updated is not None
    return {"integration": health.public_integration(updated)}


@router.post("/integrations/{integration_id}/credentials")
def issue_credential_endpoint(integration_id: str, request: Request) -> dict[str, Any]:
    conn = db.connect()
    try:
        integration = _load(conn, integration_id)
        if integration["status"] != store.STATUS_ACTIVE:
            raise HTTPException(status_code=409, detail=f"integration is {integration['status']}")
        if integration["integration_type"] == catalog.CLOUD_GCP:
            raise HTTPException(status_code=409, detail="cloud connectors use workload identity, not tokens")
        credential = store.issue_credential(conn, integration_id, principal_of(request).actor)
    finally:
        conn.close()
    return {
        "credential_id": credential["credential_id"],
        "token": credential["token"],
        "notice": "This token is shown once. Rotate by issuing a new one, deploying it, then revoking the old one.",
        "setup": onboarding.setup_steps(integration, agent7_url(request), credential["token"]),
    }


@router.post("/integrations/{integration_id}/credentials/{credential_id}/revoke")
def revoke_credential_endpoint(integration_id: str, credential_id: str, request: Request) -> dict[str, Any]:
    conn = db.connect()
    try:
        _load(conn, integration_id)
        revoked = store.revoke_credential(conn, integration_id, credential_id, principal_of(request).actor)
    finally:
        conn.close()
    if not revoked:
        raise HTTPException(status_code=404, detail="credential not found or already revoked")
    return {"revoked": True, "credential_id": credential_id}


def _set_status(integration_id: str, status: str, body: StatusChangeRequest | None, request: Request) -> dict[str, Any]:
    conn = db.connect()
    try:
        _load(conn, integration_id)
        try:
            updated = store.set_integration_status(
                conn, integration_id, status, principal_of(request).actor, body.reason if body else None
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        conn.close()
    assert updated is not None
    return {"integration": health.public_integration(updated)}


@router.post("/integrations/{integration_id}/suspend")
def suspend_integration(integration_id: str, request: Request, body: StatusChangeRequest | None = None) -> dict[str, Any]:
    return _set_status(integration_id, store.STATUS_SUSPENDED, body, request)


@router.post("/integrations/{integration_id}/resume")
def resume_integration(integration_id: str, request: Request, body: StatusChangeRequest | None = None) -> dict[str, Any]:
    return _set_status(integration_id, store.STATUS_ACTIVE, body, request)


@router.post("/integrations/{integration_id}/revoke")
def revoke_integration(integration_id: str, request: Request, body: StatusChangeRequest | None = None) -> dict[str, Any]:
    return _set_status(integration_id, store.STATUS_REVOKED, body, request)


@router.get("/integrations/{integration_id}/setup")
def get_setup(integration_id: str, request: Request) -> dict[str, Any]:
    conn = db.connect()
    try:
        integration = _load(conn, integration_id)
    finally:
        conn.close()
    return onboarding.setup_steps(integration, agent7_url(request))


# ---------------------------------------------------------------------------
# Self-service: called by a connector with its own token
# ---------------------------------------------------------------------------

@router.post("/integrations/self/validate")
def validate_self(request: Request) -> dict[str, Any]:
    """Connectivity check. Proves the token works and records first contact."""
    principal = principal_of(request)
    integration = principal.integration
    if integration is None:  # pragma: no cover - middleware guarantees this
        raise HTTPException(status_code=401, detail="integration token required")
    conn = db.connect()
    try:
        store.record_activity(conn, integration["integration_id"])
        store.audit(conn, integration["integration_id"], "integration.validated", principal.actor, {})
        refreshed = store.get_integration(conn, integration["integration_id"])
    finally:
        conn.close()
    assert refreshed is not None
    return {
        "ok": True,
        "integration_id": refreshed["integration_id"],
        "system_id": refreshed["system_id"],
        "organization_id": refreshed["organization_id"],
        "integration_type": refreshed["integration_type"],
        "health": health.compute_health(refreshed),
        "capabilities": catalog.describe(refreshed["integration_type"]),
    }


# ---------------------------------------------------------------------------
# Cloud connectors
# ---------------------------------------------------------------------------

@router.post("/integrations/{integration_id}/sync")
def sync_cloud_integration(integration_id: str, request: Request) -> dict[str, Any]:
    from .cloud import posture

    conn = db.connect()
    try:
        integration = _load(conn, integration_id)
        if integration["integration_type"] != catalog.CLOUD_GCP:
            raise HTTPException(status_code=409, detail="only cloud connectors can be synced")
        if integration["status"] != store.STATUS_ACTIVE:
            raise HTTPException(status_code=409, detail=f"integration is {integration['status']}")
        result = posture.sync(conn, integration, principal_of(request).actor)
    finally:
        conn.close()
    return result


@router.get("/integrations/{integration_id}/observations")
def list_observations(
    integration_id: str,
    kind: str | None = Query(default=None, pattern="^(resource_snapshot|audit_log_entry)$"),
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    from .cloud import posture

    conn = db.connect()
    try:
        integration = _load(conn, integration_id)
        items = store.list_config_observations(conn, integration_id=integration_id, kind=kind, limit=limit)
        snapshots = posture.latest_snapshots(conn, integration["system_id"])
    finally:
        conn.close()
    gated = (integration.get("config") or {}).get("gated_services") or []
    conn = db.connect()
    try:
        runs = store.list_connector_runs(conn, integration_id, 1)
    finally:
        conn.close()
    return {
        "count": len(items),
        "observations": items,
        "bypass_protection": posture.bypass_protection(snapshots, gated, runs[0]["status"] if runs else None),
        "note": "Configuration observations describe how resources are set up. They are not evidence "
                "that any application action occurred.",
    }


# ---------------------------------------------------------------------------
# Coverage, evidence chain, re-assessment
# ---------------------------------------------------------------------------

@router.get("/systems/{system_id}/governance-coverage")
def get_governance_coverage(system_id: str) -> dict[str, Any]:
    from .coverage_view import build_coverage

    conn = db.connect()
    try:
        return build_coverage(conn, system_id)
    finally:
        conn.close()


@router.get("/findings/{finding_id}/evidence-chain")
def get_evidence_chain(finding_id: str) -> dict[str, Any]:
    from .coverage_view import evidence_chain

    conn = db.connect()
    try:
        chain = evidence_chain(conn, finding_id)
    finally:
        conn.close()
    if chain is None:
        raise HTTPException(status_code=404, detail=f"finding not found: {finding_id}")
    return chain


@router.post("/systems/{system_id}/reassess")
def reassess_system(system_id: str) -> dict[str, Any]:
    """Re-run rules and the requirement assessment now (dashboard button)."""
    from ..assessment_runner import run_assessment_for_system
    from .pipeline import run_runtime_rules

    conn = db.connect()
    try:
        rules = run_runtime_rules(conn, system_id)
    finally:
        conn.close()
    assessment = run_assessment_for_system(system_id, reason="manual_reassess")
    return {"rules": rules, "assessment_id": assessment.get("assessment_id"),
            "overall_status": assessment.get("overall_status")}
