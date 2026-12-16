"""Turn failed requirement results into evidence-linked findings.

Deduplication is the point of this module. One broken technical control can
fail requirements in three frameworks at once; reporting that as three
unrelated findings makes the backlog look three times worse and hides the
fact that one fix closes all of them. So findings are keyed by
``(control, failing evidence)`` and carry the full list of framework
requirements that depend on them.

A finding is only produced from a ``fail``. ``insufficient_evidence`` and
``not_assessed`` describe a gap in our knowledge, not a demonstrated defect,
and are reported through the requirement results instead.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from ..control_library import load_control_library
from .evaluators import FAIL

RULE_ID = "R_FRAMEWORK_control_failed"
#: Bumped when finding identity or content changes shape.
RULE_VERSION = "1.0.0"

_SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def _evidence_key(failures: list[dict[str, Any]]) -> list[str]:
    """Stable identifiers for the rows that failed.

    Drawn from whichever identifier the evaluator produced, so a finding
    always points at real rows rather than at a summary.
    """
    keys: list[str] = []
    for failure in failures:
        for field in ("event_id", "action_id", "capability_id", "finding_id", "collector"):
            value = failure.get(field)
            if value:
                keys.append(f"{field}:{value}")
                break
        else:
            keys.append("reason:" + str(failure.get("reason", "unspecified")))
    return sorted(set(keys))


def _finding_id(system_id: str, control_id: str, evidence_keys: list[str]) -> str:
    digest = hashlib.sha256(
        "|".join([RULE_ID, system_id, control_id, *evidence_keys]).encode()
    ).hexdigest()[:12]
    return f"F-{digest}"


def _max_severity(values: list[str]) -> str:
    return max(values, key=lambda s: _SEVERITY_RANK.get(s, 0)) if values else "medium"


def _control_title(control_id: str) -> str | None:
    library = load_control_library()
    for control in library.get("controls") or []:
        if control.get("control_id") == control_id:
            return control.get("title")
    return None


def _legacy_framework_mappings(control_id: str) -> dict[str, Any]:
    """The control library's own framework references.

    Kept so existing consumers of ``framework_mappings`` keep working. The
    authoritative, versioned mapping is ``framework_requirements`` below.
    """
    library = load_control_library()
    for control in library.get("controls") or []:
        if control.get("control_id") == control_id:
            return control.get("framework_mappings") or {}
    return {}


def findings_from_results(
    system_id: str,
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Group failing requirement results into deduplicated findings."""
    # control_id -> evidence signature -> accumulating finding
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    now = datetime.now(timezone.utc).isoformat()

    for result in results:
        if result.get("status") != FAIL:
            continue
        failures = result.get("failures") or []
        evidence_keys = _evidence_key(failures)
        # Blame only the control the evaluator actually examined. The other
        # controls the requirement rests on were not tested by this check and
        # must not be reported as failing because of it.
        tested = result.get("tested_control")
        controls = [tested] if tested else ["UNMAPPED"]

        for control_id in controls:
            signature = "|".join(evidence_keys) or result["requirement_uid"]
            key = (control_id, signature)
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "finding_id": _finding_id(system_id, control_id, evidence_keys),
                    "rule_id": RULE_ID,
                    "rule_version": RULE_VERSION,
                    "system_id": system_id,
                    "session": f"system:{system_id}",
                    "severity": result.get("severity", "medium"),
                    "failed_control": control_id,
                    "failed_control_title": _control_title(control_id),
                    "related_controls": list(result.get("related_controls") or []),
                    "framework_mappings": _legacy_framework_mappings(control_id),
                    "framework_requirements": [],
                    "event_ids": [],
                    "trace_ids": [],
                    "action_ids": [],
                    "capability_ids": [],
                    "affected_capabilities": [],
                    "evidence_refs": [],
                    "evidence_timestamps": [],
                    "remediation": result.get("remediation"),
                    "engine": "framework_assessment",
                    "created_at": now,
                    "_severities": [],
                    "_descriptions": [],
                }
                grouped[key] = entry

            entry["_severities"].append(result.get("severity", "medium"))
            entry["framework_requirements"].append({
                "framework_id": result["framework_id"],
                "framework_name": result.get("framework_name"),
                "framework_version": result["framework_version"],
                "requirement_id": result["requirement_id"],
                "requirement_uid": result["requirement_uid"],
                "requirement_title": result.get("requirement_title"),
                "source_ref": result.get("source_ref"),
                "snapshot_id": (result.get("source_snapshot") or {}).get("snapshot_id"),
                "mapping_version": result.get("mapping_version"),
                "review_status": result.get("review_status"),
            })
            entry["_descriptions"].append(result.get("reasoning") or "")
            if result.get("evidence_timestamp"):
                entry["evidence_timestamps"].append(result["evidence_timestamp"])
            if result.get("remediation") and not entry.get("remediation"):
                entry["remediation"] = result["remediation"]

            for failure in failures:
                for field, bucket in (
                    ("event_id", "event_ids"),
                    ("trace_id", "trace_ids"),
                    ("action_id", "action_ids"),
                    ("capability_id", "capability_ids"),
                    ("capability_name", "affected_capabilities"),
                ):
                    value = failure.get(field)
                    if value and value not in entry[bucket]:
                        entry[bucket].append(value)
            for ref in result.get("evidence_refs") or []:
                if ref not in entry["evidence_refs"]:
                    entry["evidence_refs"].append(ref)

    findings: list[dict[str, Any]] = []
    for entry in grouped.values():
        severities = entry.pop("_severities")
        descriptions = entry.pop("_descriptions")
        entry["severity"] = _max_severity(severities)
        requirement_labels = ", ".join(
            f"{r['framework_id']} {r['requirement_id']}"
            for r in entry["framework_requirements"]
        )
        entry["description"] = (
            f"Control {entry['failed_control']} failed. "
            + (descriptions[0] if descriptions else "")
            + f" This control is required by: {requirement_labels}."
        ).strip()
        entry["requirement_count"] = len(entry["framework_requirements"])
        entry["evidence_timestamps"] = sorted(set(entry["evidence_timestamps"]))
        findings.append(entry)

    findings.sort(
        key=lambda f: (-_SEVERITY_RANK.get(f["severity"], 0), f["failed_control"])
    )
    return findings


def attach_framework_requirements(finding: dict[str, Any]) -> dict[str, Any]:
    """Add the published requirements that rest on a finding's failed control.

    A rule finding knows which Agent7 control broke. What a reviewer needs
    next is which framework requirements that control was carrying, and at
    which versions -- otherwise the finding and the compliance view read as
    two unrelated systems.
    """
    from .mappings import requirements_for_control

    control_id = finding.get("failed_control")
    if not control_id:
        return finding
    requirements = requirements_for_control(control_id)
    if requirements:
        finding["framework_requirements"] = requirements
        finding["requirement_count"] = len(requirements)
    return finding


# ---------------------------------------------------------------------------
# Finding lifecycle
#
# A scheduled assessment runs daily. Without a lifecycle, the same broken
# control would produce a fresh finding every single day, and a control that
# was fixed would keep its finding forever. Both make the backlog useless.
#
# The rules:
#   * a finding is identified by (control, failing evidence), so the same
#     defect recurring is the same finding with a later last_detected_at;
#   * first_detected_at never moves, because "how long has this been broken"
#     is the question a reviewer actually asks;
#   * a finding is resolved only when a later assessment evaluated the same
#     requirement and did not fail it -- not merely when it stops appearing,
#     which also happens when evidence disappears.
# ---------------------------------------------------------------------------

OPEN = "open"
RESOLVED = "resolved"
#: The control stopped failing, but only because it can no longer be
#: evaluated. That is not a fix, and must not read as one.
UNVERIFIABLE = "open_evidence_lost"

LIFECYCLE_STATUSES = (OPEN, RESOLVED, UNVERIFIABLE)


def _requirement_statuses(results: list[dict[str, Any]]) -> dict[str, str]:
    return {r["requirement_uid"]: r.get("status", "not_assessed") for r in results}


def reconcile_findings(
    conn: Any,
    system_id: str,
    produced: list[dict[str, Any]],
    *,
    reason: str = "manual",
    results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge this run's findings with what is already on record.

    Returns a summary of what opened, recurred and resolved, which the
    assessment carries so a reader can see movement rather than only a count.
    """
    from .. import db as _db

    now = datetime.now(timezone.utc).isoformat()
    existing = {
        f["finding_id"]: f
        for f in _db.list_findings(conn, system_id=system_id)
        if f.get("rule_id") == RULE_ID
    }
    produced_by_id = {f["finding_id"]: f for f in produced}

    opened: list[str] = []
    recurring: list[str] = []
    resolved: list[str] = []
    evidence_lost: list[str] = []

    merged: list[dict[str, Any]] = []

    for finding_id, finding in produced_by_id.items():
        prior = existing.get(finding_id)
        if prior:
            # Same control, same failing evidence: one finding that is still
            # happening, not a new one.
            finding["first_detected_at"] = prior.get("first_detected_at") or prior.get(
                "created_at"
            ) or now
            finding["detection_count"] = int(prior.get("detection_count") or 1) + 1
            finding["previous_status"] = prior.get("lifecycle_status", OPEN)
            recurring.append(finding_id)
        else:
            finding["first_detected_at"] = now
            finding["detection_count"] = 1
            opened.append(finding_id)
        finding["last_detected_at"] = now
        finding["lifecycle_status"] = OPEN
        finding["resolved_at"] = None
        finding["resolution_reason"] = None
        finding["last_assessment_reason"] = reason
        merged.append(finding)

    status_by_uid = _requirement_statuses(results or [])
    for finding_id, prior in existing.items():
        if finding_id in produced_by_id:
            continue
        # The finding did not recur. Whether that is a fix depends on whether
        # the requirement behind it was actually evaluated this time.
        uids = [
            r.get("requirement_uid")
            for r in (prior.get("framework_requirements") or [])
        ]
        evaluated = [status_by_uid.get(u) for u in uids if u in status_by_uid]
        reevaluated_clean = bool(evaluated) and all(
            s in ("pass", "partial", "not_applicable") for s in evaluated
        )

        closed = dict(prior)
        closed["last_assessment_reason"] = reason
        if reevaluated_clean or not status_by_uid:
            closed["lifecycle_status"] = RESOLVED
            closed["resolved_at"] = now
            closed["resolution_reason"] = (
                "The control was re-evaluated against current evidence and no "
                "longer fails."
                if reevaluated_clean else
                "The control no longer produces a failure."
            )
            resolved.append(finding_id)
        else:
            closed["lifecycle_status"] = UNVERIFIABLE
            closed["resolved_at"] = None
            closed["resolution_reason"] = (
                "This finding stopped recurring, but its requirement was not "
                "re-evaluated against evidence, so it is not treated as fixed."
            )
            evidence_lost.append(finding_id)
        merged.append(closed)

    _db.upsert_findings(conn, merged, system_id=system_id, rule_ids=[RULE_ID])
    return {
        "opened": opened,
        "recurring": recurring,
        "resolved": resolved,
        "open_evidence_lost": evidence_lost,
        "open_total": len(produced_by_id) + len(evidence_lost),
        "reason": reason,
        "reconciled_at": now,
    }
