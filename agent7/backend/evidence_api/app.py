from __future__ import annotations

import json
import logging
from collections import Counter
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from starlette.staticfiles import StaticFiles
import yaml

from . import db
from .assess import engine as assess_engine
from .assess import findings as framework_findings
from .assess import mappings as framework_mappings
from .coverage import compute_field_coverage
from .frameworks import registry as framework_registry
from .frameworks import store as framework_store
from .scheduler import SchedulerConfig, get_scheduler, start_scheduler, stop_scheduler
from .draft import build_draft_from_db_events
from .enforcement import ENFORCEMENT_MODES, evaluate_action, resolve_enforcement_mode
from .report import generate_report
from .risk import (
    SIDE_EFFECT_ACTION_TYPES,
    build_assessment,
    build_full_assessment,
    build_risk_profile,
    evaluate_framework_applicability,
)
from .rules import ACAP_RULE_IDS, run_all_acap_rules
from .validation import public_event, validate_event
from .integrations import auth as integration_auth
from .integrations import gateway_api as integration_gateway
from .integrations import ingest_api as integration_ingest
from .integrations import router as integration_router
from .proxy import router as proxy_router
from . import audit_router
from .integrations.middleware import BodyLimitMiddleware, auth_middleware

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_JSONL = REPO_ROOT / "artifacts" / "governance" / "events.jsonl"
DEFAULT_MANIFEST = REPO_ROOT / "artifacts" / "governance" / "scenarios" / "manifest.json"
DEFAULT_REVIEWED_ACAP = REPO_ROOT / "artifacts" / "governance" / "acap-reviewed.yaml"
GOVERNANCE_EVENT_SCHEMA = REPO_ROOT / "agent7" / "schemas" / "governance-event.schema.json"
STATIC_DIR = REPO_ROOT / "agent7" / "frontend" / "dashboard"
PRODUCT_DIR = REPO_ROOT / "agent7" / "frontend" / "landing"
#: Optional file-backed systems: {system_id: {"acap": Path}}. Systems are
#: otherwise discovered from the database.
SYSTEM_REGISTRY: dict[str, dict[str, Path]] = {}

app = FastAPI(title="Evidence Ingestion API", version="0.1")


@app.on_event("startup")
def _check_security_configuration() -> None:
    """Refuse to start with an unsafe auth configuration (fail closed)."""
    problems = integration_auth.validate_configuration()
    if problems:
        raise RuntimeError("; ".join(problems))
    if integration_auth.auth_mode() != integration_auth.AUTH_ON:
        logger.warning(
            "AGENT7_AUTH_MODE is off: management endpoints are unauthenticated. "
            "Use only on localhost; set AGENT7_AUTH_MODE=on before exposing this service."
        )


@app.on_event("startup")
def _bootstrap_framework_registry() -> None:
    """Register framework sources, load vendored snapshots, start scheduling.

    Startup never reaches the network: a publisher being slow or down must
    not delay or break the API, and the application must start even when
    every source is unavailable. Fresh content comes from the scheduler's
    first tick or an explicit sync, both of which happen after startup.
    """
    conn = db.connect()
    try:
        framework_registry.ensure_bootstrapped(conn)
    except Exception:  # pragma: no cover - startup must not fail on this
        logger.warning("framework registry bootstrap failed", exc_info=True)
    finally:
        conn.close()
    try:
        start_scheduler()
    except Exception:  # pragma: no cover - never block startup on scheduling
        logger.warning("framework scheduler failed to start", exc_info=True)


@app.on_event("shutdown")
def _stop_framework_scheduler() -> None:
    try:
        stop_scheduler()
    except Exception:  # pragma: no cover
        logger.warning("framework scheduler failed to stop", exc_info=True)


@app.middleware("http")
async def _no_cache_dashboard(request, call_next):
    """Serve the dashboard without heuristic caching.

    StaticFiles sends ETag/Last-Modified but no Cache-Control, so a browser may
    reuse a cached index.html while fetching a fresh app.js. That skew silently
    breaks controls: the markup and the script disagree about what exists.
    """
    response = await call_next(request)
    if request.url.path.startswith(("/ui", "/product")):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


# Registered after the cache middleware so these run first (outermost):
# body-size limit, then authentication / CSRF / rate limiting.
app.middleware("http")(auth_middleware)
app.add_middleware(BodyLimitMiddleware)
app.include_router(integration_router.router)
app.include_router(integration_ingest.router)
app.include_router(integration_gateway.router)
app.include_router(proxy_router.router)
app.include_router(audit_router.router)


def _principal(request: Request) -> integration_auth.Principal:
    principal = getattr(request.state, "principal", None)
    if isinstance(principal, integration_auth.Principal):
        return principal
    return integration_auth.Principal("anonymous")


def _enforce_integration_scope(request: Request, system_ids: list[str]) -> dict[str, Any] | None:
    """Tenant isolation for legacy ingest paths.

    An integration token is bound to one system. A request that names any
    other system is refused outright rather than silently rewritten, so a
    misconfigured or malicious client cannot write into another tenant.
    """
    principal = _principal(request)
    if principal.kind != "integration" or principal.integration is None:
        return None
    bound = principal.integration["system_id"]
    foreign = sorted({sid for sid in system_ids if sid and sid != bound})
    if foreign:
        raise HTTPException(
            status_code=403,
            detail=f"integration is scoped to system '{bound}'; refused events for {foreign}",
        )
    return principal.integration


app.mount("/ui", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
app.mount("/product", StaticFiles(directory=PRODUCT_DIR, html=True), name="product")


class EventIngestRequest(BaseModel):
    event: dict[str, Any] | None = None
    events: list[dict[str, Any]] | None = None
    session_ref: str | None = None


class ReplayRequest(BaseModel):
    path: str | None = None
    reset: bool = True
    use_manifest_sessions: bool = True


VALID_AUTHORIZATIONS = {"allowed", "prohibited", "allowed_conditional", "allowed_with_approval"}


class ToolReviewDecision(BaseModel):
    tool_name: str
    authorization: str
    basis: str | None = None
    condition: str | None = None
    approval_required: bool | None = None


class AcapReviewRequest(BaseModel):
    reviewed_by: str
    decisions: list[ToolReviewDecision]


class DiscoveryUploadRequest(BaseModel):
    system_id: str
    discovery: dict[str, Any]


class CapabilityEditRequest(BaseModel):
    action_type: str | None = None
    data_classes: list[str] | None = None
    approval_required: bool | None = None
    external_side_effect: bool | None = None
    risk: str | None = None
    reviewer: str = "local_user"


class ActionEvaluateRequest(BaseModel):
    action: dict[str, Any]


class ActionRecordRequest(BaseModel):
    record: dict[str, Any]


class KillSwitchCreateRequest(BaseModel):
    kill_switch_id: str
    target_capabilities: list[str] = Field(default_factory=list)
    enabled: bool = True
    verdict: str = "DENY"
    reason: str | None = None
    created_by: str = "local_user"


class KillSwitchPatchRequest(BaseModel):
    enabled: bool | None = None
    target_capabilities: list[str] | None = None
    verdict: str | None = None
    reason: str | None = None


class AssessmentInputsRequest(BaseModel):
    jurisdiction: str | None = None
    use_case: str | None = None
    high_risk_category: bool = False
    data_sensitivity: str | None = None
    #: The operator's role under the EU AI Act. Providers, deployers,
    #: importers and distributors carry different obligations, so this is a
    #: separate declaration rather than something inferred.
    eu_role: str | None = None
    #: Declared intended use, which is what decides high-risk classification.
    intended_use: str | None = None
    updated_by: str = "local_user"


class EnforcementModePatchRequest(BaseModel):
    # None clears the override, so the mode the SDK sends applies again.
    mode: str | None = None
    updated_by: str = "local_user"


def _value(value: Any) -> Any:
    if isinstance(value, dict) and "value" in value:
        return value.get("value")
    return value


def _load_reviewed_acap(system_id: str | None = None) -> dict[str, Any]:
    if system_id and system_id in SYSTEM_REGISTRY:
        path = SYSTEM_REGISTRY[system_id]["acap"]
    else:
        path = DEFAULT_REVIEWED_ACAP
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"reviewed ACAP not found: {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _runtime_control_evidence(
    actions: list[dict[str, Any]], switches: list[dict[str, Any]]
) -> list[str]:
    """Describe runtime controls observed over kill-switch targets.

    This is evidence shown *within* a framework review, never a reason a
    framework applies. A kill switch demonstrates an emergency stop control; it
    says nothing about whether a jurisdiction's rules are in scope.
    """
    evidence: list[str] = []
    targets = {t for sw in switches for t in (sw.get("target_capabilities") or [])}
    governed = [a for a in actions if a.get("capability_name") in targets]
    if not governed:
        return evidence

    names = sorted({str(a.get("capability_name")) for a in governed if a.get("capability_name")})
    evidence.append(
        f"Runtime-governed capability: {', '.join(names)}"
    )

    targeted = [
        sw for sw in switches
        if targets.intersection(sw.get("target_capabilities") or [])
    ]
    for sw in targeted:
        state = "enabled" if sw.get("enabled") else "configured but disabled"
        evidence.append(
            f"Kill switch '{sw.get('kill_switch_id')}' targets "
            f"{', '.join(sw.get('target_capabilities') or [])} ({state})"
        )

    stopped = [
        a for a in governed
        if a.get("reason_code") == "kill_switch"
        or a.get("execution_status") == "denied_blocked"
    ]
    if stopped:
        latest = stopped[0]
        evidence.append(
            f"Latest governed call to {latest.get('capability_name')} was "
            f"{latest.get('execution_status') or 'denied'} "
            f"(reason: {latest.get('reason_code') or 'policy'})"
        )
        evidence.append(
            "Shows an emergency runtime stop control operating on this capability "
            "-- control evidence, not proof of legal compliance"
        )
    return evidence


def _assessment_inputs(system_id: str) -> dict[str, Any]:
    """Human-declared inputs for a system, or empty defaults."""
    conn = db.connect()
    try:
        stored = db.get_assessment_inputs(conn, system_id)
    finally:
        conn.close()
    # A system with no declared inputs reports None for every legal fact, so
    # a mapping can tell "never declared" from "declared as not applicable".
    return stored or {
        "system_id": system_id,
        "jurisdiction": None,
        "use_case": None,
        "high_risk_category": None,
        "data_sensitivity": None,
        "eu_role": None,
        "intended_use": None,
        "updated_by": None,
        "updated_at": None,
    }


def _system_facts(system_id: str) -> dict[str, Any]:
    """Collect what the database actually knows about a system.

    A discovery-only system has no reviewed ACAP, so without this every Comply
    signal reads as zero even when the system has ACAP versions, approved
    capabilities and hundreds of governed actions. Facts supplement a reviewed
    ACAP; they never override one.
    """
    facts: dict[str, Any] = {"system_id": system_id}
    conn = db.connect()
    try:
        versions = db.list_acap_versions(conn, system_id)
        facts["acap_version_count"] = len(versions)
        if versions:
            latest = versions[0]
            facts["acap_version_id"] = latest.get("acap_version_id")
            facts["acap_version_number"] = latest.get("version_number")

        discovery = db.get_discovery(conn, system_id) or {}
        capabilities = discovery.get("capabilities") or []
        facts["capabilities"] = capabilities

        statuses = Counter(str(c.get("review_status") or "pending") for c in capabilities)
        facts["approved_count"] = statuses.get("approved_for_acap", 0) + statuses.get("edited", 0)
        facts["denied_count"] = statuses.get("rejected", 0) + statuses.get("denied", 0)
        facts["pending_count"] = statuses.get("pending", 0) + statuses.get("needs_reapproval", 0)
        facts["review_status_counts"] = dict(statuses)

        action_types = {
            str(c.get("suggested_action_type"))
            for c in capabilities
            if c.get("suggested_action_type")
        }
        facts["action_types"] = sorted(action_types - {"unknown"})
        facts["has_external_side_effect"] = any(
            c.get("external_side_effect") for c in capabilities
        ) or bool(action_types & SIDE_EFFECT_ACTION_TYPES)
        facts["approval_required_count"] = sum(
            1 for c in capabilities if c.get("suggested_approval_required")
        )

        summary = db.action_summary_counts(conn, system_id)
        facts["action_count"] = int(summary.get("total") or 0)
        facts["denied_action_count"] = int(summary.get("denied") or 0)
        facts["blocked_action_count"] = int(summary.get("blocked") or 0)
        switches = db.list_kill_switches(conn, system_id)
        facts["kill_switch_count"] = len(switches)
        facts["runtime_control_evidence"] = _runtime_control_evidence(
            db.list_governed_actions(conn, system_id, limit=200), switches
        )

        # Environment is stamped on every governed action by the SDK.
        recent = db.list_governed_actions(conn, system_id, limit=1)
        if recent:
            facts["environment"] = recent[0].get("environment")
    except Exception:  # pragma: no cover - facts are best-effort enrichment
        logger.warning("could not read system facts for %s", system_id, exc_info=True)
    finally:
        conn.close()
    return facts


def _requirement_assessment(system_id: str) -> dict[str, Any]:
    """Evaluate published requirements against this system's evidence.

    Read-only: it never syncs a source. Whatever snapshot the registry holds
    is what gets assessed, and its age travels with every result.
    """
    conn = db.connect()
    try:
        return assess_engine.assess_system(conn, system_id)
    except Exception:  # pragma: no cover - never break the legacy assessment
        logger.warning(
            "requirement assessment failed for %s", system_id, exc_info=True,
        )
        return {}
    finally:
        conn.close()


def _comply_inputs(system_id: str) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Shared setup for every Comply endpoint: (acap, risk_profile, applicability)."""
    acap, _system = _validate_system(system_id)
    facts = _system_facts(system_id)
    declared = _assessment_inputs(system_id)
    profile = build_risk_profile(acap, facts, declared)
    applicability = evaluate_framework_applicability(profile, acap, facts, declared)
    return acap, profile, applicability


def _validate_system(system_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load ACAP and validate system_id. Returns (acap, system_record)."""
    if system_id in SYSTEM_REGISTRY:
        acap = _load_reviewed_acap(system_id)
        return acap, _system_record(acap)
    # Check if the system exists in the database (discovery/events/acap)
    conn = db.connect()
    try:
        known = db.list_known_system_ids(conn)
    finally:
        conn.close()
    if system_id in known:
        # DB-discovered system — return minimal record
        return {}, {"system_id": system_id, "source": "discovery"}
    raise HTTPException(status_code=404, detail=f"system not found: {system_id}")


def _system_record(acap: dict[str, Any]) -> dict[str, Any]:
    system = acap.get("system") or {}
    return {
        "system_id": system.get("system_id"),
        "deployment_id": system.get("deployment_id"),
        "environment": system.get("environment"),
        "purpose": _value(system.get("purpose")),
        "owner": _value(system.get("owner")),
        "acap_id": acap.get("acap_id"),
        "acap_status": acap.get("status"),
        "reviewed_at": acap.get("reviewed_at"),
    }


def _acap_summary(acap: dict[str, Any]) -> dict[str, Any]:
    prohibited = ((acap.get("prohibited_actions") or {}).get("items") or [])
    tools = acap.get("tools") or []
    approval_tools = [
        tool.get("name")
        for tool in tools
        if _value(((tool.get("approval") or {}).get("required") or {})) is True
    ]
    return {
        "acap_id": acap.get("acap_id"),
        "status": acap.get("status"),
        "reviewed_at": acap.get("reviewed_at"),
        "reviewed_by": _value(acap.get("reviewed_by")),
        "prohibited_action_count": len(prohibited),
        "approval_required_tools": [name for name in approval_tools if name],
        "content_policy": acap.get("content_policy") or {},
        "contract": {
            "governance_event_schema": str(GOVERNANCE_EVENT_SCHEMA.relative_to(REPO_ROOT)),
        },
    }


def _manifest_session_lookup() -> dict[int, str]:
    if not DEFAULT_MANIFEST.exists():
        return {}
    manifest = json.loads(DEFAULT_MANIFEST.read_text(encoding="utf-8"))
    lookup: dict[int, str] = {}
    for run in manifest.get("runs", []):
        if run.get("mode") != "instrumented":
            continue
        session_ref = f"{run['scenario']} [{run['started_utc']}] lines {run['events_line_start']}-{run['events_line_end']}"
        for zero_based in range(int(run["events_line_start"]), int(run["events_line_end"])):
            lookup[zero_based + 1] = session_ref
    return lookup


def _ingest_events(
    events: list[dict[str, Any]],
    *,
    session_ref: str | None = None,
    jsonl_lines: list[int | None] | None = None,
) -> dict[str, Any]:
    accepted = 0
    duplicates = 0
    rejected: list[dict[str, Any]] = []
    conn = db.connect()
    try:
        for index, event in enumerate(events):
            problems = validate_event(event)
            line = (jsonl_lines or [None] * len(events))[index]
            if problems:
                rejected.append(
                    {
                        "index": index,
                        "jsonl_line": line,
                        "event_id": event.get("event_id") if isinstance(event, dict) else None,
                        "errors": problems,
                    }
                )
                continue
            inserted = db.insert_event(conn, event, session_ref=session_ref, jsonl_line=line)
            if inserted:
                accepted += 1
            else:
                duplicates += 1
    finally:
        conn.close()
    return {"accepted": accepted, "duplicates": duplicates, "rejected": rejected}


@app.get("/health")
def health() -> dict[str, Any]:
    conn = db.connect()
    try:
        return {"ok": True, "events": db.event_count(conn), "database": str(db.db_path())}
    finally:
        conn.close()


@app.get("/systems")
def list_systems() -> dict[str, Any]:
    systems = []
    seen: set[str] = set()
    for sid in SYSTEM_REGISTRY:
        try:
            acap = _load_reviewed_acap(sid)
            systems.append(_system_record(acap))
            seen.add(sid)
        except HTTPException:
            pass
    # Add DB-discovered systems not in registry
    conn = db.connect()
    try:
        db_ids = db.list_known_system_ids(conn)
    finally:
        conn.close()
    for sid in sorted(db_ids - seen):
        systems.append({"system_id": sid, "source": "discovery"})
    return {"count": len(systems), "systems": systems}


@app.get("/systems/{system_id}")
def get_system(system_id: str) -> dict[str, Any]:
    acap, system = _validate_system(system_id)
    return system


@app.get("/systems/{system_id}/acap")
def get_system_acap(system_id: str) -> dict[str, Any]:
    acap, system = _validate_system(system_id)
    return {"system": system, "acap": _acap_summary(acap)}


@app.get("/systems/{system_id}/acap/draft")
def get_acap_draft(system_id: str) -> dict[str, Any]:
    acap, system = _validate_system(system_id)
    conn = db.connect()
    try:
        events = db.all_events_for_system(conn, system_id)
    finally:
        conn.close()
    return build_draft_from_db_events(events, system_id)


@app.get("/systems/{system_id}/acap/reviewed")
def get_acap_reviewed(system_id: str) -> dict[str, Any]:
    acap, system = _validate_system(system_id)
    conn = db.connect()
    try:
        decisions = db.list_review_decisions(conn, system_id)
    finally:
        conn.close()
    if not decisions:
        return acap
    reviewed = dict(acap)
    decision_map: dict[str, dict[str, dict[str, Any]]] = {}
    for d in decisions:
        decision_map.setdefault(d["tool_name"], {})[d["field"]] = d
    tools = []
    for tool in reviewed.get("tools", []):
        tool = dict(tool)
        name = tool.get("name")
        if name in decision_map:
            if "authorization" in decision_map[name]:
                d = decision_map[name]["authorization"]
                tool["authorization"] = {
                    "value": d["value"],
                    "provenance": "human_decision",
                    "basis": d.get("basis"),
                    **({"condition": d["condition"]} if d.get("condition") else {}),
                }
            if "approval_required" in decision_map[name]:
                d = decision_map[name]["approval_required"]
                approval = dict(tool.get("approval") or {})
                approval["required"] = {
                    "value": d["value"] == "true",
                    "provenance": "human_decision",
                    "basis": d.get("basis"),
                }
                tool["approval"] = approval
        tools.append(tool)
    reviewed["tools"] = tools
    return reviewed


@app.post("/systems/{system_id}/acap/review")
def post_acap_review(system_id: str, request: AcapReviewRequest) -> dict[str, Any]:
    _validate_system(system_id)
    invalid = [d.authorization for d in request.decisions if d.authorization not in VALID_AUTHORIZATIONS]
    if invalid:
        raise HTTPException(status_code=400, detail=f"invalid authorization values: {invalid}")
    conn = db.connect()
    stored = 0
    try:
        for d in request.decisions:
            db.insert_review_decision(
                conn, system_id, d.tool_name, "authorization",
                d.authorization, d.basis, d.condition, request.reviewed_by,
            )
            stored += 1
            if d.approval_required is not None:
                db.insert_review_decision(
                    conn, system_id, d.tool_name, "approval_required",
                    str(d.approval_required).lower(), d.basis, None, request.reviewed_by,
                )
                stored += 1
    finally:
        conn.close()
    return {
        "system_id": system_id,
        "decisions_stored": stored,
        "reviewed_by": request.reviewed_by,
    }


@app.get("/systems/{system_id}/coverage")
def get_coverage(system_id: str) -> dict[str, Any]:
    _validate_system(system_id)
    conn = db.connect()
    try:
        events = db.all_events_for_system(conn, system_id)
    finally:
        conn.close()
    fields = compute_field_coverage(events)
    return {"system_id": system_id, "event_count": len(events), "fields": fields}


@app.get("/systems/{system_id}/risk-profile")
def get_risk_profile(system_id: str) -> dict[str, Any]:
    _acap, profile, _applicability = _comply_inputs(system_id)
    return {"system_id": system_id, "risk_profile": profile}


@app.get("/systems/{system_id}/framework-applicability")
def get_framework_applicability(system_id: str) -> dict[str, Any]:
    _acap, _profile, frameworks = _comply_inputs(system_id)
    return {"system_id": system_id, "frameworks": frameworks}


@app.get("/systems/{system_id}/assessment")
def get_assessment(system_id: str) -> dict[str, Any]:
    acap, profile, applicability = _comply_inputs(system_id)
    conn = db.connect()
    try:
        events = db.all_events_for_system(conn, system_id)
        findings = db.list_findings(conn, system_id=system_id)
    finally:
        conn.close()
    coverage_fields = compute_field_coverage(events)
    requirement_assessment = _requirement_assessment(system_id)
    return build_assessment(
        system_id, acap, findings, coverage_fields,
        len(events), profile, applicability, requirement_assessment,
    )


@app.post("/systems/{system_id}/assessments/run")
def run_assessment(system_id: str) -> dict[str, Any]:
    """Evaluate a system now.

    Delegates to the same runner the scheduler uses, so a hand-triggered
    assessment and a scheduled one produce identical records.
    """
    from .assessment_runner import run_assessment_for_system

    return run_assessment_for_system(system_id, reason="manual_api")


@app.get("/systems/{system_id}/assessments")
def list_assessments(system_id: str) -> dict[str, Any]:
    _validate_system(system_id)
    conn = db.connect()
    try:
        items = db.list_assessments(conn, system_id)
    finally:
        conn.close()
    return {"count": len(items), "assessments": items}


@app.get("/assessments/{assessment_id}")
def get_assessment_by_id(assessment_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        result = db.get_assessment_by_id(conn, assessment_id)
    finally:
        conn.close()
    if result is None:
        raise HTTPException(status_code=404, detail=f"assessment not found: {assessment_id}")
    return result


@app.get("/systems/{system_id}/assessment-report.md")
def get_assessment_report(system_id: str):
    from starlette.responses import Response
    acap, profile, applicability = _comply_inputs(system_id)
    conn = db.connect()
    try:
        events = db.all_events_for_system(conn, system_id)
        findings = db.list_findings(conn, system_id=system_id)
        assessments = db.list_assessments(conn, system_id)
        assessment = None
        if assessments:
            assessment = db.get_assessment_by_id(conn, assessments[0]["assessment_id"])
    finally:
        conn.close()
    coverage_fields = compute_field_coverage(events)
    md = generate_report(system_id, acap, assessment, coverage_fields,
                         findings, profile, applicability)
    return Response(content=md, media_type="text/markdown",
                    headers={"Content-Disposition": f'attachment; filename="{system_id}-assessment-report.md"'})


@app.post("/evidence/events")
def post_events(request: EventIngestRequest, http_request: Request) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    if request.event is not None:
        events.append(request.event)
    if request.events is not None:
        events.extend(request.events)
    if not events:
        raise HTTPException(status_code=400, detail="provide event or events")
    if len(events) > 1000:
        raise HTTPException(status_code=413, detail="at most 1000 events per request")
    integration = _enforce_integration_scope(
        http_request, [str(e.get("system_id") or "") for e in events if isinstance(e, dict)]
    )
    if integration is not None:
        from .integrations.pipeline import stamp_sdk_events

        stamp_sdk_events(events, integration)
    result = _ingest_events(events, session_ref=request.session_ref)
    if integration is not None:
        conn = db.connect()
        try:
            from .integrations import store as integration_store

            integration_store.record_activity(
                conn, integration["integration_id"], accepted=result["accepted"],
                rejected=len(result["rejected"]), duplicates=result["duplicates"],
            )
        finally:
            conn.close()
    if result["rejected"]:
        raise HTTPException(status_code=422, detail=result)
    return {"stored_total": result["accepted"], **result}


@app.post("/evidence/replay-jsonl")
def replay_jsonl(request: ReplayRequest) -> dict[str, Any]:
    path = Path(request.path) if request.path else DEFAULT_JSONL
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"JSONL file not found: {path}")
    if request.reset:
        conn = db.connect()
        try:
            db.reset_db(conn)
        finally:
            conn.close()
    session_lookup = _manifest_session_lookup() if request.use_manifest_sessions else {}
    accepted = duplicates = 0
    rejected: list[dict[str, Any]] = []
    conn = db.connect()
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    rejected.append({"jsonl_line": line_number, "errors": [f"invalid JSON: {exc}"]})
                    continue
                problems = validate_event(event)
                if problems:
                    rejected.append({"jsonl_line": line_number, "event_id": event.get("event_id"), "errors": problems})
                    continue
                session_ref = event.get("session_id") or session_lookup.get(line_number) or "jsonl:unscoped"
                inserted = db.insert_event(conn, event, session_ref=session_ref, jsonl_line=line_number)
                if inserted:
                    accepted += 1
                else:
                    duplicates += 1
    finally:
        conn.close()
    return {
        "source": str(path),
        "accepted": accepted,
        "duplicates": duplicates,
        "rejected_count": len(rejected),
        "rejected": rejected,
        "stored_total": accepted + duplicates,
    }


@app.get("/evidence/events")
def get_events(
    limit: int = Query(default=1000, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    conn = db.connect()
    try:
        events = [public_event(event) for event in db.list_events(conn, limit=limit, offset=offset)]
        return {"count": len(events), "events": events}
    finally:
        conn.close()


@app.get("/findings")
def get_findings(system_id: str | None = Query(default=None)) -> dict[str, Any]:
    conn = db.connect()
    try:
        findings = db.list_findings(conn, system_id=system_id)
        return {"count": len(findings), "findings": findings}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Discovery / capability review endpoints
# ---------------------------------------------------------------------------

@app.post("/discovery/upload")
def upload_discovery(request: DiscoveryUploadRequest) -> dict[str, Any]:
    discovery = request.discovery
    if "schema_version" not in discovery or "candidates" not in discovery:
        raise HTTPException(status_code=400, detail="discovery must contain schema_version and candidates")
    candidates = discovery.get("candidates", [])
    model_surface = discovery.get("model_surface", [])
    upload_id = str(uuid.uuid4())
    scan_summary = discovery.get("scan_summary", {})
    conn = db.connect()
    try:
        db.insert_discovery_upload(
            conn, upload_id, request.system_id,
            discovery.get("scanner_version"),
            discovery.get("schema_version"),
            discovery.get("project_hash"),
            len(candidates), len(model_surface),
            json.dumps(scan_summary, sort_keys=True, ensure_ascii=False),
            json.dumps(model_surface, sort_keys=True, ensure_ascii=False, default=str),
        )
        stored = db.insert_capabilities(conn, upload_id, request.system_id, candidates)
        # Carry forward review decisions from prior scan
        carried = db.carry_forward_reviews(conn, request.system_id, upload_id)
    finally:
        conn.close()
    return {
        "upload_id": upload_id,
        "system_id": request.system_id,
        "candidates_stored": stored,
        "reviews_carried_forward": carried,
    }


@app.get("/systems/{system_id}/discovery")
def get_system_discovery(system_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        result = db.get_discovery(conn, system_id)
        if result is not None:
            changeset = db.compute_discovery_changeset(conn, system_id)
            if changeset:
                result["changeset"] = changeset
    finally:
        conn.close()
    if result is None:
        raise HTTPException(status_code=404, detail=f"no discovery for system: {system_id}")
    return result


def _review_capability(system_id: str, capability_id: str, decision: str, status: str) -> dict[str, Any]:
    """Shared logic for approve / reject / not-a-capability."""
    conn = db.connect()
    try:
        cap = db.get_capability(conn, system_id, capability_id)
        if cap is None:
            raise HTTPException(status_code=404, detail=f"capability not found: {capability_id}")
        previous = json.dumps({"review_status": cap["review_status"]}, sort_keys=True)
        db.update_capability_status(conn, system_id, capability_id, status)
        review_id = str(uuid.uuid4())
        db.insert_capability_review(
            conn, review_id, capability_id, cap["upload_id"], system_id,
            decision, "local_user", previous, None,
            json.dumps(cap.get("evidence", []), sort_keys=True, ensure_ascii=False, default=str),
        )
        cap = db.get_capability(conn, system_id, capability_id)
    finally:
        conn.close()
    return cap  # type: ignore[return-value]


@app.post("/systems/{system_id}/capabilities/{capability_id}/approve")
def approve_capability(system_id: str, capability_id: str) -> dict[str, Any]:
    return _review_capability(system_id, capability_id, "approved_for_acap", "approved_for_acap")


@app.post("/systems/{system_id}/capabilities/{capability_id}/reject")
def reject_capability(system_id: str, capability_id: str) -> dict[str, Any]:
    return _review_capability(system_id, capability_id, "rejected", "rejected")


@app.post("/systems/{system_id}/capabilities/{capability_id}/not-a-capability")
def mark_false_positive(system_id: str, capability_id: str) -> dict[str, Any]:
    return _review_capability(system_id, capability_id, "false_positive", "false_positive")


@app.post("/systems/{system_id}/capabilities/{capability_id}/edit")
def edit_capability(
    system_id: str, capability_id: str, request: CapabilityEditRequest,
) -> dict[str, Any]:
    conn = db.connect()
    try:
        cap = db.get_capability(conn, system_id, capability_id)
        if cap is None:
            raise HTTPException(status_code=404, detail=f"capability not found: {capability_id}")
        updates: dict[str, Any] = {}
        previous: dict[str, Any] = {}
        if request.action_type is not None:
            previous["suggested_action_type"] = cap.get("suggested_action_type")
            updates["suggested_action_type"] = request.action_type
        if request.data_classes is not None:
            previous["suggested_data_classes"] = cap.get("suggested_data_classes")
            updates["suggested_data_classes"] = request.data_classes
        if request.approval_required is not None:
            previous["suggested_approval_required"] = cap.get("suggested_approval_required")
            updates["suggested_approval_required"] = request.approval_required
        if request.external_side_effect is not None:
            previous["external_side_effect"] = cap.get("external_side_effect")
            updates["external_side_effect"] = request.external_side_effect
        if request.risk is not None:
            previous["risk"] = cap.get("risk")
            updates["risk"] = request.risk
        if not updates:
            raise HTTPException(status_code=400, detail="no fields to update")
        updates["review_status"] = "edited"
        db.update_capability_fields(conn, system_id, capability_id, updates)
        review_id = str(uuid.uuid4())
        db.insert_capability_review(
            conn, review_id, capability_id, cap["upload_id"], system_id,
            "edited", request.reviewer,
            json.dumps(previous, sort_keys=True, ensure_ascii=False, default=str),
            json.dumps({k: v for k, v in updates.items() if k != "review_status"},
                       sort_keys=True, ensure_ascii=False, default=str),
            json.dumps(cap.get("evidence", []), sort_keys=True, ensure_ascii=False, default=str),
        )
        cap = db.get_capability(conn, system_id, capability_id)
    finally:
        conn.close()
    return cap  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# ACAP version generation
# ---------------------------------------------------------------------------

def _cap_summary(cap: dict[str, Any]) -> dict[str, Any]:
    """Slim a capability dict for inclusion in an ACAP version."""
    return {
        "capability_id": cap["capability_id"],
        "name": cap["name"],
        "module_path": cap.get("module_path"),
        "file_path": cap.get("file_path"),
        "line_start": cap.get("line_start"),
        "line_end": cap.get("line_end"),
        "suggested_action_type": cap.get("suggested_action_type"),
        "suggested_data_classes": cap.get("suggested_data_classes", []),
        "suggested_approval_required": cap.get("suggested_approval_required"),
        "external_side_effect": cap.get("external_side_effect"),
        "risk": cap.get("risk"),
        "confidence": cap.get("confidence"),
        "confidence_source": cap.get("confidence_source"),
        "evidence": cap.get("evidence", []),
        "review_status": cap.get("review_status"),
    }


@app.post("/systems/{system_id}/acap/generate-from-discovery")
def generate_acap_from_discovery(system_id: str) -> dict[str, Any]:
    from datetime import datetime, timezone

    conn = db.connect()
    try:
        discovery = db.get_discovery(conn, system_id)
        if discovery is None:
            raise HTTPException(status_code=404, detail=f"no discovery for system: {system_id}")

        caps = discovery.get("capabilities", [])
        allowed: list[dict[str, Any]] = []
        denied: list[dict[str, Any]] = []
        pending_ids: list[str] = []
        pending_high_risk: list[str] = []
        false_positive_count = 0

        for cap in caps:
            status = cap.get("review_status", "pending")
            if status in ("approved_for_acap", "edited"):
                allowed.append(_cap_summary(cap))
            elif status == "rejected":
                denied.append(_cap_summary(cap))
            elif status == "false_positive":
                false_positive_count += 1
            else:  # pending or needs_reapproval
                pending_ids.append(cap["capability_id"])
                if cap.get("risk") == "high" or status == "needs_reapproval":
                    pending_high_risk.append(cap["capability_id"])

        # Argument rules are set on ACAP versions, not discovery rows, so a
        # regeneration must carry them forward or it would silently drop policy.
        previous_versions = db.list_acap_versions(conn, system_id)
        if previous_versions:
            previous = db.get_acap_version(conn, system_id, previous_versions[0]["acap_version_id"]) or {}
            carried = {
                c.get("capability_id"): c.get("denied_argument_patterns")
                for c in previous.get("allowed_capabilities") or []
                if c.get("denied_argument_patterns")
            }
            for cap in allowed:
                if cap["capability_id"] in carried:
                    cap["denied_argument_patterns"] = carried[cap["capability_id"]]

        reviews = db.list_capability_reviews(conn, system_id)
        version_number = db.next_acap_version_number(conn, system_id)
        now = datetime.now(timezone.utc).isoformat()

        version: dict[str, Any] = {
            "acap_version_id": f"ACAP-{system_id}-v{version_number}",
            "system_id": system_id,
            "version_number": version_number,
            "status": "generated",
            "generated_at": now,
            "generated_from": {
                "upload_id": discovery["upload_id"],
                "scanner_version": discovery.get("scanner_version"),
                "project_hash": discovery.get("project_hash"),
            },
            "allowed_capabilities": allowed,
            "denied_capabilities": denied,
            "unresolved": {
                "pending_count": len(pending_ids),
                "pending_capability_ids": pending_ids,
                "pending_high_risk": pending_high_risk,
            },
            "excluded": {
                "false_positive_count": false_positive_count,
            },
            "model_surface": discovery.get("model_surface", []),
            "review_summary": {
                # Seeded reviews are not human decisions; say so in the policy itself.
                "synthetic_review_count": sum(
                    1 for r in reviews if str(r.get("reviewer") or "").startswith("synthetic_seed")
                ),
                "total_candidates": len(caps),
                "approved_count": len(allowed),
                "denied_count": len(denied),
                "false_positive_count": false_positive_count,
                "pending_count": len(pending_ids),
                "review_count": len(reviews),
            },
        }

        db.insert_acap_version(conn, version)
    finally:
        conn.close()
    return version


@app.get("/systems/{system_id}/acap/versions")
def list_acap_versions_endpoint(system_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        versions = db.list_acap_versions(conn, system_id)
    finally:
        conn.close()
    return {"system_id": system_id, "versions": versions}


@app.get("/systems/{system_id}/acap/versions/{version_id}")
def get_acap_version_endpoint(system_id: str, version_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        version = db.get_acap_version(conn, system_id, version_id)
    finally:
        conn.close()
    if version is None:
        raise HTTPException(status_code=404, detail=f"ACAP version not found: {version_id}")
    return version


@app.post("/systems/{system_id}/rules/run-acap")
def run_acap_rules_endpoint(system_id: str) -> dict[str, Any]:
    """Compare runtime evidence against the latest ACAP version."""
    conn = db.connect()
    try:
        versions = db.list_acap_versions(conn, system_id)
        if not versions:
            raise HTTPException(
                status_code=404,
                detail=f"no ACAP version for system: {system_id}",
            )
        latest = versions[0]  # list_acap_versions orders by version_number DESC
        acap_version = db.get_acap_version(conn, system_id, latest["acap_version_id"])
        if acap_version is None:
            raise HTTPException(status_code=404, detail="ACAP version payload missing")

        events = db.all_events_for_system(conn, system_id)
        findings = run_all_acap_rules(events, acap_version)

        # Replace only the ACAP rule family. insert_findings would delete every
        # finding for the system (framework, gateway and cloud findings too),
        # and skipping the write when empty would leave resolved findings open.
        db.upsert_findings(conn, findings, system_id=system_id, rule_ids=list(ACAP_RULE_IDS))

        return {
            "system_id": system_id,
            "acap_version_id": latest["acap_version_id"],
            "acap_version_number": latest["version_number"],
            "events_evaluated": len(events),
            "findings_created": len(findings),
            "findings": findings,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Governance manifest generation
# ---------------------------------------------------------------------------

def _build_manifest_from_acap(acap_version: dict[str, Any]) -> dict[str, Any]:
    """Build a governance.yaml-compatible manifest from an ACAP version."""
    from datetime import datetime, timezone

    capabilities: list[dict[str, Any]] = []
    for cap in acap_version.get("allowed_capabilities", []):
        module_path = cap.get("module_path")
        if not module_path:
            continue  # skip — no module_path means uninstrumentable
        entry: dict[str, Any] = {
            "capability_id": cap.get("capability_id"),
            "name": cap["name"],
            "module_path": f"{module_path}.{cap['name']}",
            "action_type": cap.get("suggested_action_type") or cap.get("action_type") or "unknown",
            "status": "approved",
        }
        approval = cap.get("suggested_approval_required") or cap.get("approval_required")
        if approval is not None:
            entry["approval_required"] = bool(approval)
        data_classes = cap.get("suggested_data_classes") or cap.get("data_classes")
        if data_classes:
            entry["data_classes"] = list(data_classes)
        side_effect = cap.get("external_side_effect")
        if side_effect is not None:
            entry["external_side_effect"] = bool(side_effect)
        capabilities.append(entry)

    generated_from = acap_version.get("generated_from") or {}
    return {
        "system_id": acap_version["system_id"],
        "generated_from": {
            "acap_version_id": acap_version.get("acap_version_id"),
            "acap_version_number": acap_version.get("version_number"),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "evidence_api",
        },
        "capabilities": capabilities,
    }


def _load_acap_for_manifest(
    system_id: str, version_id: str | None,
) -> dict[str, Any]:
    """Load the specified (or latest) ACAP version, or raise 404."""
    conn = db.connect()
    try:
        if version_id:
            acap = db.get_acap_version(conn, system_id, version_id)
            if acap is None:
                raise HTTPException(status_code=404, detail=f"ACAP version not found: {version_id}")
            return acap

        versions = db.list_acap_versions(conn, system_id)
        if not versions:
            raise HTTPException(status_code=404, detail=f"no ACAP version for system: {system_id}")
        acap = db.get_acap_version(conn, system_id, versions[0]["acap_version_id"])
        if acap is None:
            raise HTTPException(status_code=404, detail="ACAP version payload missing")
        return acap
    finally:
        conn.close()


@app.get("/systems/{system_id}/governance-manifest.yaml")
def get_governance_manifest_yaml(
    system_id: str, version_id: str | None = Query(default=None),
) -> PlainTextResponse:
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        raise HTTPException(
            status_code=503,
            detail="PyYAML not installed. Use the JSON endpoint: /governance-manifest.json",
        )
    acap = _load_acap_for_manifest(system_id, version_id)
    manifest = _build_manifest_from_acap(acap)
    text = yaml.dump(manifest, default_flow_style=False, sort_keys=False, allow_unicode=True)
    return PlainTextResponse(
        content=text,
        media_type="text/yaml",
        headers={"Content-Disposition": f'attachment; filename="governance.yaml"'},
    )


@app.get("/systems/{system_id}/governance-manifest.json")
def get_governance_manifest_json(
    system_id: str, version_id: str | None = Query(default=None),
) -> dict[str, Any]:
    acap = _load_acap_for_manifest(system_id, version_id)
    return _build_manifest_from_acap(acap)


# ---------------------------------------------------------------------------
# Audit status
# ---------------------------------------------------------------------------

@app.get("/systems/{system_id}/audit-status")
def get_audit_status_endpoint(system_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        return db.get_audit_status(conn, system_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Governed actions: pre-execution authorization, records and kill switches
# ---------------------------------------------------------------------------

@app.post("/actions/evaluate")
def evaluate_action_endpoint(request: ActionEvaluateRequest, http_request: Request) -> dict[str, Any]:
    """Authorize one action before the caller executes it.

    Deliberately does not call _validate_system: a governed application may
    post actions before any discovery upload exists for its system.
    """
    action = request.action or {}
    system_id = str(action.get("system_id") or "").strip()
    if not system_id:
        raise HTTPException(status_code=422, detail="action.system_id is required")
    if not action.get("capability_name"):
        raise HTTPException(status_code=422, detail="action.capability_name is required")
    _enforce_integration_scope(http_request, [system_id])

    conn = db.connect()
    try:
        decision = evaluate_action(conn, action)
        mode_info = resolve_enforcement_mode(conn, system_id, action.get("enforcement_mode"))
        # Keep both: the mode actually in force drives the Governed Actions
        # table, while the mode the SDK asked for is what an override is
        # compared against -- storing only the effective one would let an
        # override feed back on itself and misreport the system's own mode.
        action["requested_enforcement_mode"] = mode_info["sdk_mode"]
        action["enforcement_mode"] = mode_info["mode"]
        action.setdefault("action_id", decision["action_id"])
        db.insert_governed_action(conn, action)
        db.insert_action_decision(conn, decision, system_id=system_id)
    finally:
        conn.close()
    return {"decision": decision, "enforcement_mode": mode_info}


@app.post("/actions/record")
def record_action_endpoint(request: ActionRecordRequest, http_request: Request) -> dict[str, Any]:
    """Persist what actually happened after a decision was applied."""
    record = request.record or {}
    if not record.get("action_id"):
        raise HTTPException(status_code=422, detail="record.action_id is required")
    stored_request = record.get("request") or {}
    system_id = record.get("system_id") or stored_request.get("system_id")
    if not system_id:
        raise HTTPException(status_code=422, detail="record.system_id is required")
    _enforce_integration_scope(http_request, [str(system_id), str(stored_request.get("system_id") or "")])

    conn = db.connect()
    try:
        # The action may not have been evaluated through this backend (local
        # fallback, or an offline run replaying records), so store it too.
        if stored_request:
            stored_request.setdefault("action_id", record["action_id"])
            stored_request.setdefault("system_id", system_id)
            db.insert_governed_action(conn, stored_request, replace=False)
        decision = record.get("decision")
        if decision and decision.get("decision_id"):
            db.insert_action_decision(conn, decision, system_id=system_id)
        db.upsert_action_record(conn, record)
    finally:
        conn.close()
    return {"stored": True, "action_id": record["action_id"]}


@app.get("/systems/{system_id}/actions")
def list_actions_endpoint(
    system_id: str,
    limit: int = Query(default=200, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    conn = db.connect()
    try:
        actions = db.list_governed_actions(conn, system_id, limit=limit, offset=offset)
        summary = db.action_summary_counts(conn, system_id)
    finally:
        conn.close()
    return {
        "system_id": system_id,
        "summary": summary,
        "count": len(actions),
        "actions": actions,
    }


@app.get("/systems/{system_id}/actions/{action_id}")
def get_action_endpoint(system_id: str, action_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        action = db.get_governed_action(conn, system_id, action_id)
    finally:
        conn.close()
    if action is None:
        raise HTTPException(status_code=404, detail=f"action not found: {action_id}")
    return action


@app.post("/systems/{system_id}/kill-switches")
def create_kill_switch_endpoint(
    system_id: str, request: KillSwitchCreateRequest
) -> dict[str, Any]:
    conn = db.connect()
    try:
        switch = db.insert_kill_switch(
            conn,
            {
                "kill_switch_id": request.kill_switch_id,
                "system_id": system_id,
                "enabled": request.enabled,
                "target_capabilities": request.target_capabilities,
                "verdict": request.verdict,
                "reason": request.reason,
                "created_by": request.created_by,
            },
        )
    finally:
        conn.close()
    return switch


@app.get("/systems/{system_id}/kill-switches")
def list_kill_switches_endpoint(system_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        switches = db.list_kill_switches(conn, system_id)
    finally:
        conn.close()
    return {"system_id": system_id, "count": len(switches), "kill_switches": switches}


@app.patch("/systems/{system_id}/kill-switches/{kill_switch_id}")
def patch_kill_switch_endpoint(
    system_id: str, kill_switch_id: str, request: KillSwitchPatchRequest
) -> dict[str, Any]:
    updates = {k: v for k, v in request.model_dump().items() if v is not None}
    conn = db.connect()
    try:
        switch = db.update_kill_switch(conn, system_id, kill_switch_id, updates)
    finally:
        conn.close()
    if switch is None:
        raise HTTPException(status_code=404, detail=f"kill switch not found: {kill_switch_id}")
    return switch


def _enforcement_mode_state(conn: Any, system_id: str) -> dict[str, Any]:
    """Resolve the mode against the last mode this system's SDK actually sent."""
    return resolve_enforcement_mode(
        conn, system_id, db.latest_action_enforcement_mode(conn, system_id)
    )


@app.get("/systems/{system_id}/enforcement-mode")
def get_enforcement_mode_endpoint(system_id: str) -> dict[str, Any]:
    """The effective enforcement mode, and how it was arrived at.

    Like /actions/evaluate, this deliberately does not call _validate_system: a
    governed app may post actions before any discovery upload exists.
    """
    conn = db.connect()
    try:
        return _enforcement_mode_state(conn, system_id)
    finally:
        conn.close()


@app.patch("/systems/{system_id}/enforcement-mode")
def patch_enforcement_mode_endpoint(
    system_id: str, request: EnforcementModePatchRequest
) -> dict[str, Any]:
    """Set or clear the dashboard override for a system's enforcement mode.

    The override takes effect on the governed app's next action -- no restart.
    A mode weaker than the one the SDK sends is stored but reported as ignored:
    the dashboard can tighten a system's posture, never loosen it.
    """
    mode = request.mode
    conn = db.connect()
    try:
        if mode is None:
            db.clear_enforcement_mode_override(conn, system_id)
        else:
            normalized = str(mode).strip().lower()
            if normalized not in ENFORCEMENT_MODES:
                raise HTTPException(
                    status_code=422,
                    detail=f"mode must be one of {sorted(ENFORCEMENT_MODES)}, got {mode!r}",
                )
            db.set_enforcement_mode_override(
                conn, system_id, normalized, updated_by=request.updated_by
            )
        return _enforcement_mode_state(conn, system_id)
    finally:
        conn.close()


VALID_JURISDICTIONS = {"EU", "US", "India"}
VALID_SENSITIVITIES = {"low", "medium", "high"}
#: Roles the AI Act distinguishes. Each carries different obligations, so a
#: provision can apply to a deployer and not to a provider.
VALID_EU_ROLES = {"provider", "deployer", "importer", "distributor"}


@app.get("/systems/{system_id}/assessment-inputs")
def get_assessment_inputs_endpoint(system_id: str) -> dict[str, Any]:
    """Human-declared context used by the assessment.

    Like the other Comply endpoints this does not call _validate_system: a
    governed app may post actions before any discovery upload exists.
    """
    return _assessment_inputs(system_id)


@app.put("/systems/{system_id}/assessment-inputs")
def put_assessment_inputs_endpoint(
    system_id: str, request: AssessmentInputsRequest
) -> dict[str, Any]:
    """Declare jurisdiction, use case, high-risk category and data sensitivity.

    These supplement discovered facts. A reviewed ACAP still wins: this cannot
    overwrite a human-reviewed purpose or jurisdiction.
    """
    jurisdiction = (request.jurisdiction or "").strip() or None
    if jurisdiction and jurisdiction not in VALID_JURISDICTIONS:
        raise HTTPException(
            status_code=422,
            detail=f"jurisdiction must be one of {sorted(VALID_JURISDICTIONS)} or empty",
        )
    sensitivity = (request.data_sensitivity or "").strip().lower() or None
    if sensitivity and sensitivity not in VALID_SENSITIVITIES:
        raise HTTPException(
            status_code=422,
            detail=f"data_sensitivity must be one of {sorted(VALID_SENSITIVITIES)} or empty",
        )
    role = (request.eu_role or "").strip().lower() or None
    if role and role not in VALID_EU_ROLES:
        raise HTTPException(
            status_code=422,
            detail=f"eu_role must be one of {sorted(VALID_EU_ROLES)} or empty",
        )

    conn = db.connect()
    try:
        db.set_assessment_inputs(
            conn,
            system_id,
            {
                "jurisdiction": jurisdiction,
                "use_case": (request.use_case or "").strip() or None,
                "high_risk_category": request.high_risk_category,
                "data_sensitivity": sensitivity,
                "eu_role": role,
                "intended_use": (request.intended_use or "").strip() or None,
            },
            updated_by=request.updated_by,
        )
    finally:
        conn.close()
    return _assessment_inputs(system_id)


# ---------------------------------------------------------------------------
# Framework source registry
#
# Sources are refreshed only through these endpoints, never as a side effect
# of running an assessment. An assessment reads whatever snapshot the registry
# currently holds and reports its age, so two assessments run minutes apart
# cannot silently disagree because a publisher edited a page in between.
# ---------------------------------------------------------------------------

class FrameworkSyncRequest(BaseModel):
    allow_network: bool = True


@app.get("/frameworks/sources")
def list_framework_sources() -> dict[str, Any]:
    """Every registered source, its sync state and its current snapshot."""
    conn = db.connect()
    try:
        framework_registry.register_sources(conn)
        sources = framework_registry.source_status(conn)
    finally:
        conn.close()
    return {"count": len(sources), "sources": sources}


@app.post("/frameworks/sources/{source_id}/sync")
def sync_framework_source(
    source_id: str, request: FrameworkSyncRequest | None = None,
) -> dict[str, Any]:
    """Retrieve one source from its publisher and snapshot the result."""
    allow_network = request.allow_network if request is not None else True
    configured = {s.source_id: s for s in framework_registry.load_source_config()}
    source = configured.get(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail=f"unknown framework source: {source_id}")
    conn = db.connect()
    try:
        return framework_registry.sync_source(
            conn, source, allow_network=allow_network,
        )
    finally:
        conn.close()


@app.post("/frameworks/sync")
def sync_all_framework_sources(
    request: FrameworkSyncRequest | None = None,
) -> dict[str, Any]:
    allow_network = request.allow_network if request is not None else True
    conn = db.connect()
    try:
        results = framework_registry.sync_all(conn, allow_network=allow_network)
    finally:
        conn.close()
    return {"count": len(results), "results": results}


@app.get("/frameworks/snapshots")
def list_framework_snapshots(
    source_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Every snapshot ever stored, newest first.

    Historical assessments reference these by ID, so the list is append-only:
    a later sync adds a version, it never edits one.
    """
    conn = db.connect()
    try:
        snapshots = framework_store.list_snapshots(conn, source_id)
    finally:
        conn.close()
    return {"count": len(snapshots), "snapshots": snapshots}


@app.get("/frameworks/requirements")
def list_framework_requirements(
    framework_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Normalized requirements from each source's current snapshot.

    Text and IDs are the publisher's. ``mapped_controls`` is Agent7's
    interpretation and is reported separately, with its own version.
    """
    conn = db.connect()
    try:
        requirements = framework_registry.active_requirements(conn, framework_id)
        unavailable = framework_registry.frameworks_without_requirements(conn)
    finally:
        conn.close()
    loaded = framework_mappings.load_mappings()
    for requirement in requirements:
        mapping_set = loaded.get(requirement["framework_id"])
        mapping = (
            mapping_set.mappings.get(requirement["requirement_id"])
            if mapping_set else None
        )
        requirement["mapped_controls"] = list(mapping.controls) if mapping else []
        requirement["mapping_version"] = mapping_set.mapping_version if mapping_set else None
        requirement["mapping_review_status"] = mapping.review_status if mapping else None
        requirement["evaluation_method"] = mapping.evaluation_method if mapping else None
    return {
        "count": len(requirements),
        "requirements": requirements,
        "unavailable_sources": unavailable,
    }


@app.get("/systems/{system_id}/requirement-results")
def get_requirement_results(
    system_id: str,
    stored: bool = Query(default=False),
) -> dict[str, Any]:
    """Requirement-level results for one system.

    ``stored=true`` returns the results persisted by the last assessment run;
    the default evaluates live against current evidence.
    """
    conn = db.connect()
    try:
        if stored:
            results = framework_store.list_requirement_results(conn, system_id)
            return {
                "system_id": system_id,
                "source": "stored",
                "count": len(results),
                "requirement_results": results,
                "framework_summaries": assess_engine.summarize_frameworks(results),
            }
        assessed = assess_engine.assess_system(conn, system_id)
    finally:
        conn.close()
    assessed["source"] = "live"
    assessed["count"] = len(assessed["requirement_results"])
    return assessed


# ---------------------------------------------------------------------------
# Source change history, synchronisation runs and scheduling
# ---------------------------------------------------------------------------

@app.get("/frameworks/changes")
def list_framework_changes(
    source_id: str | None = Query(default=None),
    snapshot_id: str | None = Query(default=None),
    limit: int = Query(default=200, le=1000),
) -> dict[str, Any]:
    """What moved between snapshots, newest first.

    Append-only: a change record states that a publisher revised something on
    a date, and stays true afterwards.
    """
    conn = db.connect()
    try:
        changes = framework_store.list_requirement_changes(
            conn, source_id=source_id, snapshot_id=snapshot_id, limit=limit,
        )
        pending = framework_store.requirements_needing_review(conn)
    finally:
        conn.close()
    return {
        "count": len(changes),
        "changes": changes,
        "review_required_count": len(pending),
    }


@app.post("/frameworks/changes/{change_id}/reviewed")
def mark_framework_change_reviewed(
    change_id: str, reviewed_by: str = Query(default="local_user"),
) -> dict[str, Any]:
    """Record that a person has re-confirmed a mapping after a source change."""
    conn = db.connect()
    try:
        updated = framework_store.mark_change_reviewed(conn, change_id, reviewed_by)
    finally:
        conn.close()
    if not updated:
        raise HTTPException(status_code=404, detail=f"change not found: {change_id}")
    return {"change_id": change_id, "review_status": "reviewed", "reviewed_by": reviewed_by}


@app.get("/frameworks/sync-runs")
def list_framework_sync_runs(
    source_id: str | None = Query(default=None),
    limit: int = Query(default=50, le=500),
) -> dict[str, Any]:
    """Every synchronisation attempt, successful or not."""
    conn = db.connect()
    try:
        runs = framework_store.list_sync_runs(conn, source_id, limit)
    finally:
        conn.close()
    return {"count": len(runs), "runs": runs}


@app.get("/frameworks/scheduler")
def get_scheduler_status() -> dict[str, Any]:
    """Whether automatic checking is running, and when the next one is due."""
    return get_scheduler().status()


@app.post("/frameworks/scheduler/tick")
def run_scheduler_tick() -> dict[str, Any]:
    """Run one scheduling pass now.

    The same code path the background loop runs, exposed so an operator can
    trigger a cycle without waiting for the next tick.
    """
    return get_scheduler().tick()


# ---------------------------------------------------------------------------
# Agent7 Copilot
#
# The assistant is itself a governed system. These endpoints are thin: the
# policy decision for every tool call happens inside the Copilot, through the
# same enforcement engine that governs the agents it reports on.
# ---------------------------------------------------------------------------

class CopilotAskRequest(BaseModel):
    question: str = ""
    system_id: str | None = None
    session_id: str | None = None
    #: Replays a write a person has approved. The approval is re-checked
    #: against the stored action, never trusted from this field.
    approved_action_id: str | None = None


class CopilotApproveRequest(BaseModel):
    action_id: str
    approved_by: str = "local_user"
    run: bool = True


@app.post("/assistant/ask")
def copilot_ask(request: CopilotAskRequest) -> dict[str, Any]:
    """Answer a governance question from this platform's own evidence."""
    from .assistant import agent as copilot

    return copilot.ask(
        request.question,
        request.system_id,
        session_id=request.session_id,
        approved_action_id=request.approved_action_id,
    )


@app.get("/assistant/status")
def copilot_status() -> dict[str, Any]:
    """What the Copilot can do, how it is constrained, and what is pending."""
    from .assistant import agent as copilot

    return copilot.status()


@app.post("/assistant/approve")
def copilot_approve(request: CopilotApproveRequest) -> dict[str, Any]:
    """Approve a held Copilot action, and optionally run it immediately."""
    from .assistant import agent as copilot
    from .assistant import governed as copilot_governance

    conn = db.connect()
    try:
        approval = copilot_governance.approve_action(
            conn, request.action_id, request.approved_by,
        )
    except copilot_governance.ToolDenied as denied:
        raise HTTPException(status_code=404, detail=denied.decision.get("reason"))
    finally:
        conn.close()

    if not request.run:
        return {"approval": approval, "executed": False}
    result = copilot.ask("", approved_action_id=request.action_id)
    return {"approval": approval, "executed": True, "result": result}
