"""Posture rules over cloud configuration observations, and the sync flow.

Findings here describe *configuration*, so each one cites observation ids,
never event ids, and says plainly what it is:

* ``R_CLOUD_public_invoker`` -- an exposure fact: anyone can invoke the
  service. It is not evidence that anyone did.
* ``R_CLOUD_default_service_account`` -- an inferred over-privilege risk: the
  default compute identity commonly carries broad project roles. It is not
  evidence that a permission was used.

If the connector could not read something (permission denied, partial run),
the coverage view says so; absence of a posture finding is never presented
as a clean bill of health.
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any

from ... import db
from ...rules import enrich_findings, finding_id
from .. import store
from .base import CloudConnector, ConnectorResult
from .gcp import GcpCloudRunConnector

RULE_PUBLIC = "R_CLOUD_public_invoker"
RULE_DEFAULT_SA = "R_CLOUD_default_service_account"
CLOUD_RULE_IDS = [RULE_PUBLIC, RULE_DEFAULT_SA]


def latest_snapshots(conn: sqlite3.Connection, system_id: str) -> list[dict[str, Any]]:
    """Newest snapshot per resource."""
    newest: dict[str, dict[str, Any]] = {}
    for obs in store.list_config_observations(conn, system_id=system_id, kind="resource_snapshot", limit=2000):
        name = obs["resource_name"]
        if name not in newest or obs["observed_at"] > newest[name]["observed_at"]:
            newest[name] = obs
    return sorted(newest.values(), key=lambda o: o["resource_name"])


def _is_default_sa(service_account: str | None) -> bool:
    return not service_account or service_account.endswith("-compute@developer.gserviceaccount.com")


def run_posture_rules(system_id: str, snapshots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for obs in snapshots:
        data = obs.get("data") or {}
        service = data.get("service") or obs["resource_name"]
        ids = [obs["observation_id"]]
        base = {
            "system_id": system_id,
            "session": f"cloud:{obs['provider']}",
            "event_ids": ids,
            "evidence_refs_type": "config_observation",
            "evidence_class": "inferred",
            "source_evidence_class": "config_observation",
            "resource_name": obs["resource_name"],
            "trace_ids": [],
        }
        if data.get("invoker_public"):
            who = ", ".join(data.get("invoker_members_public") or []) or "IAM check disabled"
            findings.append({
                **base,
                "finding_id": finding_id(RULE_PUBLIC, ids),
                "rule_id": RULE_PUBLIC,
                "severity": "medium",
                "description": (
                    f"Cloud Run service '{service}' can be invoked without authentication ({who}). "
                    "This is an exposure fact from configuration, not evidence that it was invoked. "
                    "If public access is intended (e.g. the gateway entry point), record that decision."
                ),
            })
        if _is_default_sa(data.get("service_account")):
            findings.append({
                **base,
                "finding_id": finding_id(RULE_DEFAULT_SA, ids),
                "rule_id": RULE_DEFAULT_SA,
                "severity": "medium",
                "description": (
                    f"Cloud Run service '{service}' runs as the default compute service account. "
                    "Inferred risk: that identity often holds broad project roles. Not evidence "
                    "that any permission was used."
                ),
            })
    return enrich_findings(findings)


MAX_BYPASS_EVIDENCE_AGE_SECONDS = 24 * 3600


def bypass_protection(
    snapshots: list[dict[str, Any]], gated_services: list[str], last_run_status: str | None = "ok",
) -> dict[str, Any]:
    """Can the gated service's origin be reached without passing the gateway?

    Verified only from configuration, and only when that configuration is
    fresh and came from a complete connector run: exactly one container
    exposes a port, it is the Envoy gateway, and there is at least one other
    container (the application) with no port. Anything else is "unverified",
    never a failure and never a pass.
    """
    from ..health import age_seconds

    out: dict[str, Any] = {}
    by_service = {(o.get("data") or {}).get("service"): o for o in snapshots}
    for name in gated_services:
        obs = by_service.get(name)
        if obs is None:
            out[name] = {"status": "unverified", "reason": "service not observed by the cloud connector"}
            continue
        if last_run_status != "ok":
            out[name] = {"status": "unverified", "observation_id": obs["observation_id"],
                         "reason": f"last cloud sync was '{last_run_status}', not a complete run"}
            continue
        age = age_seconds(obs.get("observed_at"))
        if age is None or age > MAX_BYPASS_EVIDENCE_AGE_SECONDS:
            out[name] = {"status": "unverified", "observation_id": obs["observation_id"],
                         "reason": "configuration evidence is older than 24 hours"}
            continue
        data = obs["data"]
        containers = data.get("containers") or []
        with_ports = [c for c in containers if c.get("ports")]
        ingress = with_ports[0] if len(with_ports) == 1 else {}
        envoy_front = "envoy" in str(ingress.get("image") or "").lower() or str(ingress.get("name")) == "envoy"
        if envoy_front and len(containers) >= 2:
            out[name] = {"status": "verified_by_config", "observation_id": obs["observation_id"],
                         "reason": "Envoy is the only container with an exposed port; the app is a sidecar."}
        else:
            out[name] = {"status": "unverified", "observation_id": obs["observation_id"],
                         "reason": "ingress container is not the gateway; the origin may be directly reachable"}
    return out


def connector_for(integration: dict[str, Any]) -> CloudConnector:
    if integration.get("provider") == "gcp" or integration["integration_type"] == "cloud_gcp":
        return GcpCloudRunConnector()
    raise ValueError(f"no connector for provider {integration.get('provider')!r}")


def sync(conn: sqlite3.Connection, integration: dict[str, Any], actor: str,
         connector: CloudConnector | None = None) -> dict[str, Any]:
    """Run a connector once, store what it saw and re-run posture rules."""
    started = store.now_iso()
    run_id = f"RUN-{uuid.uuid4().hex[:12]}"
    try:
        result: ConnectorResult = (connector or connector_for(integration)).collect(integration)
    except Exception as exc:  # a connector bug must surface as an error run, not a crash
        result = ConnectorResult(errors=[f"connector failed: {type(exc).__name__}: {str(exc)[:200]}"])
    new = sum(1 for obs in result.observations if store.upsert_config_observation(conn, obs))
    store.insert_connector_run(conn, {
        "run_id": run_id,
        "integration_id": integration["integration_id"],
        "started_at": started,
        "finished_at": store.now_iso(),
        "status": result.status,
        "permissions": result.permissions,
        "summary": {**result.summary, "observations": len(result.observations), "new_observations": new},
        "errors": result.errors,
    })
    snapshots = latest_snapshots(conn, integration["system_id"])
    findings = run_posture_rules(integration["system_id"], snapshots)
    db.upsert_findings(conn, findings, system_id=integration["system_id"], rule_ids=CLOUD_RULE_IDS)
    store.record_activity(
        conn, integration["integration_id"], accepted=new, synced=result.status != "error",
        error="; ".join(result.errors)[:500] if result.errors else None,
    )
    store.audit(conn, integration["integration_id"], "connector.synced", actor,
                {"run_id": run_id, "status": result.status})
    return {
        "run_id": run_id,
        "status": result.status,
        "permissions": result.permissions,
        "errors": result.errors,
        "observations": len(result.observations),
        "new_observations": new,
        "posture_findings": len(findings),
        "bypass_protection": bypass_protection(
            snapshots, (integration.get("config") or {}).get("gated_services") or [], result.status),
    }
