"""Governance coverage: what is actually observed, evaluated and enforced.

The output is built to resist overclaiming:

* a capability is "enforced" only if a *healthy* gateway maps a route to it
  and the effective mode is ``enforce``; without configuration evidence that
  the origin cannot be reached around the gateway it reads
  "enforced (bypass unverified)";
* the overall label is never "fully monitored" -- the best possible label is
  "enforced", and only when every approved capability is enforced, observed
  and bypass-verified;
* every gap carries the integration that would close it.
"""
from __future__ import annotations

import sqlite3
from collections import Counter
from typing import Any

from .. import db
from ..enforcement import resolve_enforcement_mode
from . import catalog, health, store
from .cloud import posture
from .pipeline import latest_acap_version

LABEL_ENFORCED = "enforced"
LABEL_ENFORCED_UNVERIFIED = "enforced_bypass_unverified"
LABEL_EVALUATED = "evaluated_not_enforced"
LABEL_OBSERVED = "observed_only"
LABEL_NOT_OBSERVED = "not_observed"

LABEL_TEXT = {
    LABEL_ENFORCED: "Enforced at gateway (bypass protection verified by cloud config)",
    LABEL_ENFORCED_UNVERIFIED: "Enforced at gateway (bypass protection not verified)",
    LABEL_EVALUATED: "Evaluated, not enforced (shadow/observe mode)",
    LABEL_OBSERVED: "Observed only (telemetry, cannot block)",
    LABEL_NOT_OBSERVED: "No evidence: not observed and not gated",
}


def _healthy(integration: dict[str, Any]) -> bool:
    # "pending" (never heard from) is not healthy: a route map alone is
    # configuration, not evidence that requests actually pass the gateway.
    return health.compute_health(integration)["state"] == health.HEALTH_HEALTHY


def _event_sources(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per tool name: which kinds of evidence exist, and when last seen."""
    out: dict[str, dict[str, Any]] = {}
    for event in events:
        tool = (event.get("tool") or {}).get("name")
        if not tool:
            continue
        entry = out.setdefault(tool, {"sources": set(), "classes": Counter(), "last_seen": None, "events": 0})
        prov = event.get("provenance") or {}
        source = (event.get("source") or {}).get("type") or prov.get("transport") or "sdk"
        entry["sources"].add(str(source))
        entry["classes"][str(event.get("evidence_class") or "observed")] += 1
        entry["events"] += 1
        ts = event.get("timestamp")
        if ts and (entry["last_seen"] is None or ts > entry["last_seen"]):
            entry["last_seen"] = ts
    return out


def build_coverage(conn: sqlite3.Connection, system_id: str) -> dict[str, Any]:
    integrations = store.list_integrations(conn, system_id=system_id)
    live = [i for i in integrations if i["status"] == store.STATUS_ACTIVE]
    gateways = [i for i in live if i["integration_type"] == catalog.GATEWAY]
    telemetry = [i for i in live if i["integration_type"] in (catalog.OTEL_COLLECTOR, catalog.SDK)]
    clouds = [i for i in live if i["integration_type"] == catalog.CLOUD_GCP]

    acap = latest_acap_version(conn, system_id)
    events = db.all_events_for_system(conn, system_id)
    by_tool = _event_sources(events)
    mode = resolve_enforcement_mode(conn, system_id, "observe")["mode"]

    snapshots = posture.latest_snapshots(conn, system_id)
    gated_services = sorted({s for i in clouds for s in (i.get("config") or {}).get("gated_services") or []})
    last_runs = [store.list_connector_runs(conn, c["integration_id"], 1) for c in clouds]
    last_status = next((r[0]["status"] for r in last_runs if r), None)
    bypass = posture.bypass_protection(snapshots, gated_services, last_status) if gated_services else {}
    bypass_verified = bool(bypass) and all(v["status"] == "verified_by_config" for v in bypass.values())

    route_owner: dict[str, list[dict[str, Any]]] = {}
    for gw in gateways:
        for entry in (gw.get("config") or {}).get("route_map") or []:
            route_owner.setdefault(entry["capability"], []).append(
                {"integration_id": gw["integration_id"], "method": entry["method"], "path": entry["path"],
                 "gateway_healthy": _healthy(gw)})

    actions = db.list_governed_actions(conn, system_id, limit=5000)
    decisions_by_cap: dict[str, Counter] = {}
    for action in actions:
        counter = decisions_by_cap.setdefault(str(action.get("capability_name")), Counter())
        counter[str(action.get("verdict") or "UNDECIDED")] += 1
        if action.get("execution_status"):
            counter[f"status:{action['execution_status']}"] += 1

    capabilities: list[dict[str, Any]] = []
    approved_names: set[str] = set()
    known_names: set[str] = set()
    if acap:
        rows = [(c, "approved") for c in acap.get("allowed_capabilities") or []] + \
               [(c, "denied") for c in acap.get("denied_capabilities") or []]
        for cap, status in rows:
            name = str(cap.get("name"))
            known_names.add(name)
            if status == "approved":
                approved_names.add(name)
            routes = route_owner.get(name, [])
            gated = any(r["gateway_healthy"] for r in routes)
            seen = by_tool.get(name)
            if gated and mode == "enforce":
                label = LABEL_ENFORCED if bypass_verified else LABEL_ENFORCED_UNVERIFIED
            elif gated:
                label = LABEL_EVALUATED
            elif seen:
                label = LABEL_OBSERVED
            else:
                label = LABEL_NOT_OBSERVED
            counts = decisions_by_cap.get(name, Counter())
            capabilities.append({
                "capability_id": cap.get("capability_id"),
                "name": name,
                "policy_status": status,
                "action_type": cap.get("action_type") or cap.get("suggested_action_type"),
                "approval_required": bool(cap.get("approval_required") or cap.get("suggested_approval_required")),
                "argument_rules": len(cap.get("denied_argument_patterns") or []),
                "routes": routes,
                "coverage": label,
                "coverage_text": LABEL_TEXT[label],
                "observed_via": sorted(seen["sources"]) if seen else [],
                "evidence_classes": dict(seen["classes"]) if seen else {},
                "last_seen": seen["last_seen"] if seen else None,
                "decisions": {k: v for k, v in counts.items() if not k.startswith("status:")},
                "outcomes": {k[7:]: v for k, v in counts.items() if k.startswith("status:")},
                "approval_evidence": (
                    "not_collectable" if seen and not ({"sdk_http", "sdk"} & seen["sources"]) else
                    ("sdk" if seen else "none")
                ),
            })

    # Discovered but not yet in an ACAP: known to exist, awaiting a human decision.
    discovery = db.get_discovery(conn, system_id) or {}
    for cap in discovery.get("capabilities") or []:
        name = str(cap.get("name"))
        if name in known_names or cap.get("review_status") in ("false_positive",):
            continue
        known_names.add(name)
        routes = route_owner.get(name, [])
        seen = by_tool.get(name)
        counts = decisions_by_cap.get(name, Counter())
        gated = any(r["gateway_healthy"] for r in routes)
        label = (LABEL_EVALUATED if gated and mode != "enforce" else
                 LABEL_ENFORCED_UNVERIFIED if gated else LABEL_OBSERVED if seen else LABEL_NOT_OBSERVED)
        if gated and mode == "enforce" and bypass_verified:
            label = LABEL_ENFORCED
        capabilities.append({
            "capability_id": cap.get("capability_id"),
            "name": name,
            "policy_status": "pending_review",
            "action_type": cap.get("suggested_action_type"),
            "approval_required": bool(cap.get("suggested_approval_required")),
            "argument_rules": 0,
            "routes": routes,
            "coverage": label,
            "coverage_text": LABEL_TEXT[label] + ("; not approved, so denied in enforce mode" if gated else ""),
            "observed_via": sorted(seen["sources"]) if seen else [],
            "evidence_classes": dict(seen["classes"]) if seen else {},
            "last_seen": seen["last_seen"] if seen else None,
            "decisions": {k: v for k, v in counts.items() if not k.startswith("status:")},
            "outcomes": {k[7:]: v for k, v in counts.items() if k.startswith("status:")},
            "approval_evidence": "none",
        })

    unknown = [
        {"name": name, "observed_via": sorted(v["sources"]), "last_seen": v["last_seen"], "events": v["events"]}
        for name, v in sorted(by_tool.items())
        if name not in known_names and not name.startswith("unmapped:")
    ]
    discovered = store.list_discovered_routes(conn, system_id)

    gaps: list[dict[str, str]] = []
    if not acap:
        gaps.append({"severity": "high", "gap": "No approved ACAP: nothing to compare behaviour against.",
                     "fix": "Review discovered capabilities and generate an ACAP."})
    if not gateways:
        gaps.append({"severity": "high", "gap": "No gateway integration: no action can be blocked.",
                     "fix": "Place Envoy ext_authz in front of the API (Gateway integration)."})
    elif mode != "enforce":
        gaps.append({"severity": "medium", "gap": f"Enforcement mode is '{mode}': denials are recorded, not applied.",
                     "fix": "Switch the system to enforce in Governed Actions."})
    if not telemetry and not gateways:
        gaps.append({"severity": "high", "gap": "No telemetry integration: behaviour is not observed.",
                     "fix": "Connect an OpenTelemetry Collector or the SDK."})
    if gateways and not bypass_verified:
        gaps.append({"severity": "medium",
                     "gap": "Gateway bypass protection is not verified from cloud configuration.",
                     "fix": "Connect the GCP integration and list the gated service in gated_services."})
    for cap in capabilities:
        if cap["policy_status"] == "approved" and cap["coverage"] == LABEL_NOT_OBSERVED:
            gaps.append({"severity": "low", "gap": f"Approved capability '{cap['name']}' has no evidence yet.",
                         "fix": "Map its route in the gateway or emit telemetry for it."})
        if cap["approval_required"] and cap["approval_evidence"] == "not_collectable":
            gaps.append({"severity": "medium",
                         "gap": f"'{cap['name']}' requires approval, which telemetry cannot evidence.",
                         "fix": "Use the SDK approval flow, or keep it blocked (REQUIRE_APPROVAL) at the gateway."})
    for item in unknown:
        gaps.append({"severity": "high", "gap": f"Observed action '{item['name']}' is not in the ACAP.",
                     "fix": "Review it: approve, deny, or investigate why the agent can reach it."})
    undecided = [e for e in events if (e.get("attributes") or {}).get("undecided")]
    if undecided:
        gaps.append({"severity": "high",
                     "gap": f"{len(undecided)} request(s) were logged by the gateway without an Agent7 decision.",
                     "fix": "Check that ext_authz is enabled on every route and the log matches its decision."})
    unknown_exposure = [s for s in snapshots if (s.get("data") or {}).get("invoker_public") is None]
    if unknown_exposure:
        gaps.append({"severity": "medium",
                     "gap": f"Public exposure unknown for {len(unknown_exposure)} cloud service(s): IAM policy unreadable.",
                     "fix": "Grant roles/run.viewer (includes run.services.getIamPolicy)."})
    synthetic = int(((acap or {}).get("review_summary") or {}).get("synthetic_review_count") or 0)
    if synthetic:
        gaps.append({"severity": "high",
                     "gap": f"The ACAP includes {synthetic} synthetic approval(s), not human decisions.",
                     "fix": "Review the capabilities in Agents / Discovery and regenerate the ACAP."})
    if discovered:
        gaps.append({"severity": "medium",
                     "gap": f"{len(discovered)} route(s) seen in traffic are not mapped to a capability.",
                     "fix": "Map them in the gateway route map (unmapped routes are denied in enforce mode)."})
    for integration in integrations:
        state = health.compute_health(integration)["state"]
        if state in (health.HEALTH_STALE, health.HEALTH_ERROR):
            gaps.append({"severity": "medium",
                         "gap": f"Integration '{integration['name']}' is {state}: its evidence may be out of date.",
                         "fix": health.compute_health(integration)["explanation"]})
    if not clouds:
        gaps.append({"severity": "low", "gap": "Cloud posture not assessed: no cloud connector.",
                     "fix": "Connect Google Cloud (read-only)."})
    else:
        for cloud in clouds:
            runs = store.list_connector_runs(conn, cloud["integration_id"], 1)
            if not runs:
                gaps.append({"severity": "low", "gap": f"'{cloud['name']}' has never synced.", "fix": "Run Sync."})
            elif runs[0]["status"] != "ok":
                missing = [p for p, s in runs[0]["permissions"].items() if s != "granted"]
                gaps.append({"severity": "medium",
                             "gap": f"Cloud posture is partial: {', '.join(missing) or 'errors'} unavailable.",
                             "fix": "Grant roles/run.viewer and roles/logging.viewer to the Agent7 identity."})

    approved = [c for c in capabilities if c["policy_status"] == "approved"]
    enforced = [c for c in approved if c["coverage"] in (LABEL_ENFORCED, LABEL_ENFORCED_UNVERIFIED)]
    if not live:
        overall, text = "not_connected", "No integration is connected for this system."
    elif (approved and all(c["coverage"] == LABEL_ENFORCED for c in approved) and not unknown
          and db.action_summary_counts(conn, system_id).get("blocked", 0) > 0):
        overall, text = ("enforced", "Every approved capability is gated in enforce mode with verified bypass "
                         "protection, and the gateway has confirmed at least one block.")
    elif enforced:
        reasons = []
        if len(enforced) < len(approved):
            reasons.append(f"{len(approved) - len(enforced)} approved capabilities are not gated")
        if not bypass_verified:
            reasons.append("gateway bypass protection is not verified")
        if unknown:
            reasons.append(f"{len(unknown)} action(s) were observed outside the ACAP")
        overall = "partially_enforced"
        text = (f"{len(enforced)} of {len(approved)} approved capabilities are gated in enforce mode"
                + (f"; {'; '.join(reasons)}." if reasons else "."))
    elif any(c["coverage"] != LABEL_NOT_OBSERVED for c in capabilities):
        overall, text = "observed_not_enforced", "Behaviour is observed or evaluated, but nothing is being blocked."
    else:
        overall, text = "connected_no_evidence", "Integrations are connected but no evidence has arrived yet."

    findings = db.list_findings(conn, system_id=system_id)
    sev = Counter(str(f.get("severity")) for f in findings)
    lifecycle = Counter(str(f.get("lifecycle_status") or "open") for f in findings)
    by_class = Counter(str(f.get("evidence_refs_type") or f.get("evidence_class") or "runtime") for f in findings)

    return {
        "system_id": system_id,
        "generated_at": store.now_iso(),
        "overall": {"label": overall, "text": text},
        "enforcement_mode": mode,
        "integrations": [health.public_integration(i) for i in integrations],
        "capabilities": capabilities,
        "unknown_actions": unknown,
        "discovered_routes": discovered,
        "decisions": db.action_summary_counts(conn, system_id),
        "findings": {
            "total": len(findings),
            "by_severity": dict(sev),
            "by_lifecycle": dict(lifecycle),
            "by_evidence": dict(by_class),
        },
        "cloud": {"bypass_protection": bypass, "services_observed": len(snapshots)},
        "gaps": gaps,
        "acap_version_id": (acap or {}).get("acap_version_id"),
        "statement": (
            "Coverage reflects connected integrations only. Runtime evidence shows whether controls "
            "operate; it is not a determination of legal compliance."
        ),
    }


def evidence_chain(conn: sqlite3.Connection, finding_id: str) -> dict[str, Any] | None:
    """Everything a reviewer needs to trust (or challenge) one finding."""
    row = conn.execute("SELECT payload_json, system_id FROM findings WHERE finding_id = ?", (finding_id,)).fetchone()
    if row is None:
        return None
    import json

    from ..validation import public_event

    finding = json.loads(row["payload_json"])
    system_id = row["system_id"] or finding.get("system_id")
    refs = finding.get("event_ids") or []
    events: list[dict[str, Any]] = []
    observations: list[dict[str, Any]] = []
    if finding.get("evidence_refs_type") == "config_observation":
        wanted = set(refs)
        observations = [o for o in store.list_config_observations(conn, system_id=system_id, limit=2000)
                        if o["observation_id"] in wanted]
    else:
        for ref in refs:
            r = conn.execute("SELECT payload_json FROM events WHERE event_id = ?", (ref,)).fetchone()
            if r is not None:
                events.append(public_event(json.loads(r["payload_json"])))

    decisions: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    seen_decisions: set[str] = set()
    for event in events:
        decision_id = (event.get("decision") or {}).get("decision_id") or event.get("decision_ref")
        if decision_id and decision_id not in seen_decisions:
            seen_decisions.add(decision_id)
            d = conn.execute("SELECT payload_json, action_id FROM action_decisions WHERE decision_id = ?",
                             (decision_id,)).fetchone()
            if d is not None:
                decisions.append(json.loads(d["payload_json"]))
                action = db.get_governed_action(conn, system_id, d["action_id"])
                if action:
                    actions.append(action)

    acap_version_id = finding.get("acap_version_id") or next(
        (d.get("acap_version_id") for d in decisions if d.get("acap_version_id")), None)
    acap = db.get_acap_version(conn, system_id, acap_version_id) if acap_version_id else None
    requirements = finding.get("framework_requirements") or []
    linked = []
    if requirements:
        # Evaluated live so the chain shows the requirement's current state,
        # with the reasoning and source that produced it.
        from ..assess import engine as assess_engine

        live = {
            (r.get("framework_id"), r.get("requirement_id")): r
            for r in assess_engine.assess_system(conn, system_id)["requirement_results"]
        }
        for req in requirements:
            result = live.get((req.get("framework_id"), req.get("requirement_id"))) or {}
            linked.append({
                **req,
                "status": result.get("status", "not_assessed"),
                "framework_name": result.get("framework_name"),
                "framework_version": result.get("framework_version"),
                "requirement_title": result.get("requirement_title"),
                "mapping_review_status": result.get("review_status"),
                "source_ref": result.get("source_ref"),
                "reasoning": result.get("reasoning"),
                "evidence_sources": result.get("evidence_sources"),
                "limitations": result.get("limitations"),
                "remediation": result.get("remediation"),
                "evaluated_at": result.get("evaluated_at"),
            })
    return {
        "finding": finding,
        "events": events,
        "config_observations": observations,
        "decisions": decisions,
        "actions": actions,
        "policy": {
            "acap_version_id": acap_version_id,
            "version_number": (acap or {}).get("version_number"),
            "kill_switch_id": finding.get("kill_switch_id") or next(
                (d.get("kill_switch_id") for d in decisions if d.get("kill_switch_id")), None),
        },
        "control": {"control_id": finding.get("failed_control"), "title": finding.get("failed_control_title")},
        "framework_requirements": linked,
        "certainty": {
            "evidence_classes": sorted({str(e.get("evidence_class")) for e in events if e.get("evidence_class")}
                                       | ({"config_observation"} if observations else set())),
            "trust": sorted({str((e.get("provenance") or {}).get("trust")) for e in events if e.get("provenance")}),
            "note": (
                "Configuration evidence: describes setup, not actions." if observations else
                "Self-reported telemetry is the application's own account; gateway-observed evidence "
                "comes from the enforcement point." if events else "No underlying evidence rows were found."
            ),
        },
    }
