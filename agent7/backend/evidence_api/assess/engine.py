"""Requirement-level assessment engine.

Runs the full path for one system:

    published requirement
        -> applicability (from this system's own facts)
            -> mapped technical control
                -> evidence collectors
                    -> generic evaluator
                        -> requirement result
                            -> framework summary + evidence-linked findings

Nothing in here is specific to a system ID, a tool name, or a framework. The
only inputs are the normalized requirements held by the registry, the mapping
files, and rows from this system's database.
"""
from __future__ import annotations

import hashlib
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from ..control_library import load_control_library
from ..frameworks import registry
from . import mappings as mapping_layer
from .collectors import EvidenceBundle, build_system_facts
from .evaluators import (
    EVALUATOR_VERSION,
    FAIL,
    INSUFFICIENT,
    NOT_APPLICABLE,
    NOT_ASSESSED,
    PARTIAL,
    PASS,
    run_evaluator,
)

#: Bumped when the engine changes how a result is produced.
ENGINE_VERSION = "1.0.0"

#: Statuses that mean "a control was shown not to hold".
FAILING = {FAIL}
#: Statuses that mean "we could not tell". Never counted as compliant.
UNDETERMINED = {INSUFFICIENT, NOT_ASSESSED}


def _result_id(system_id: str, requirement_uid: str) -> str:
    digest = hashlib.sha256(f"{system_id}|{requirement_uid}".encode()).hexdigest()[:16]
    return f"RR-{digest}"


def _control_details(control_ids: list[str]) -> list[dict[str, Any]]:
    library = load_control_library()
    catalogue = {c["control_id"]: c for c in (library.get("controls") or [])}
    details: list[dict[str, Any]] = []
    for control_id in control_ids:
        control = catalogue.get(control_id)
        details.append({
            "control_id": control_id,
            "title": control.get("title") if control else None,
            "category": control.get("category") if control else None,
            "known": control is not None,
        })
    return details


def _base_result(requirement: dict[str, Any], system_id: str) -> dict[str, Any]:
    """The provenance every result carries, whatever its status."""
    return {
        "result_id": _result_id(system_id, requirement["requirement_uid"]),
        "system_id": system_id,
        "requirement_uid": requirement["requirement_uid"],
        "framework_id": requirement["framework_id"],
        "framework_name": requirement.get("framework_name"),
        "framework_version": requirement["framework_version"],
        "requirement_id": requirement["requirement_id"],
        "requirement_title": requirement.get("title"),
        "requirement_text": requirement.get("text"),
        "source_ref": requirement.get("source_ref"),
        "publisher": requirement.get("publisher"),
        "official_mitigations": requirement.get("official_mitigations") or [],
        "source_snapshot": {
            "snapshot_id": requirement.get("snapshot_id"),
            "source_id": requirement.get("source_id"),
            "retrieved_at": requirement.get("snapshot_retrieved_at"),
            "age_days": requirement.get("snapshot_age_days"),
            "stale": requirement.get("snapshot_stale"),
            "sync_status": requirement.get("source_sync_status"),
        },
        "engine_version": ENGINE_VERSION,
        "evaluator_version": EVALUATOR_VERSION,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }


def evaluate_requirement(
    requirement: dict[str, Any],
    mapping: mapping_layer.RequirementMapping | None,
    bundle: EvidenceBundle,
    facts: dict[str, Any],
    mapping_version: str | None,
) -> dict[str, Any]:
    """Produce one requirement result, with its full reasoning chain."""
    result = _base_result(requirement, bundle.system_id)
    result["mapping_version"] = mapping_version
    result["limitations"] = []

    if mapping is None:
        result.update({
            "status": NOT_ASSESSED,
            "evaluation_method": "none",
            "controls": [],
            "applicability": {"applicable": None, "basis": "no mapping defined"},
            "reasoning": (
                "No Agent7 control mapping exists for this published requirement, "
                "so it was not evaluated. This is an unassessed requirement, "
                "not a passing one."
            ),
            "evidence_refs": [],
            "evidence_sources": [],
            "evidence_timestamp": None,
            "limitations": [
                "Requires human interpretation to decide which technical "
                "control, if any, satisfies this requirement.",
            ],
            "remediation": (
                "Add a mapping for this requirement in "
                "agent7/control-library/framework-mappings/, or record a reasoned "
                "decision that it is out of scope."
            ),
            "review_status": "pending_review",
            "severity": "unknown",
            "failures": [],
        })
        return result

    result["controls"] = _control_details(mapping.controls)
    result["tested_control"] = mapping.failing_control
    result["related_controls"] = mapping.related_controls
    result["mapping_confidence"] = mapping.mapping_confidence
    result["evidence_gap"] = mapping.evidence_gap
    result["severity"] = mapping.severity
    result["review_status"] = mapping.review_status
    result["interpretation_note"] = mapping.interpretation_note
    result["remediation"] = mapping.remediation
    result["required_evidence"] = mapping.required_evidence
    result["evidence_max_age_days"] = mapping.evidence_max_age_days

    # Applicability can be undecidable, which is distinct from being false.
    undeclared = mapping.undeclared_facts(facts)
    if undeclared:
        result.update({
            "status": NOT_ASSESSED,
            "evaluation_method": mapping.evaluation_method or "none",
            "applicability": {
                "applicable": None,
                "basis": "required facts not declared",
                "undeclared_facts": undeclared,
                "conditions": [],
            },
            "reasoning": (
                mapping.applicability_unknown_reason
                or "Applicability depends on facts that have not been declared "
                   "for this system."
            ).strip() + " Undeclared: " + ", ".join(undeclared) + ".",
            "evidence_refs": [],
            "evidence_sources": [],
            "evidence_timestamp": None,
            "limitations": [
                "Applicability is unknown, which is not the same as the "
                "requirement not applying. It is also not a pass.",
                "Declare " + ", ".join(undeclared) + " in Assessment Inputs to "
                "resolve it.",
            ],
            "failures": [],
        })
        return result

    applicable, condition_facts = mapping.check_applicability(facts)
    result["applicability"] = {
        "applicable": applicable,
        "mode": mapping.applies_when_mode,
        "conditions": condition_facts,
        "basis": "system facts" if condition_facts else "no conditions declared",
    }

    if not applicable:
        unmet = [c for c in condition_facts if not c.get("met")]
        result.update({
            "status": NOT_APPLICABLE,
            "evaluation_method": mapping.evaluation_method or "none",
            "reasoning": " ".join(
                (
                    mapping.not_applicable_reason
                    or "This requirement's applicability conditions are not met "
                      "for this system."
                ).split()
            ) + " Decided from: " + "; ".join(
                f"{c['fact']}={c['actual']!r} (needed {c['operator']} {c['expected']!r})"
                for c in unmet
            ) + ".",
            "evidence_refs": [],
            "evidence_sources": [],
            "evidence_timestamp": None,
            "limitations": [
                "Not applicable is a statement about this system's current "
                "facts, not about the framework. Changing the system can make "
                "it applicable again.",
            ],
            "failures": [],
        })
        return result

    if not mapping.evaluation_method:
        result.update({
            "status": NOT_ASSESSED,
            "evaluation_method": "none",
            "reasoning": (
                "This requirement applies to the system, but no automated "
                "evaluation method is defined for it. It needs human assessment."
            ),
            "evidence_refs": [],
            "evidence_sources": [],
            "evidence_timestamp": None,
            "limitations": [
                "Applicability was established from system facts; control "
                "effectiveness was not evaluated.",
            ],
            "failures": [],
        })
        return result

    outcome = run_evaluator(
        mapping.evaluation_method, bundle, facts, mapping.evaluation_params
    )
    result.update({
        "status": outcome.status,
        "evaluation_method": mapping.evaluation_method,
        "evaluation_params": mapping.evaluation_params,
        "reasoning": outcome.reasoning,
        "evidence_refs": outcome.evidence_refs,
        "evidence_sources": outcome.evidence_sources,
        "evidence_timestamp": outcome.evidence_timestamp,
        "metrics": outcome.metrics,
        "failures": outcome.failures,
        "limitations": list(outcome.limitations),
    })

    if mapping.evidence_gap:
        result["limitations"].append(
            "Evidence gap: " + " ".join(mapping.evidence_gap.split())
        )
    if mapping.mapping_confidence == "low":
        result["limitations"].append(
            "The author recorded low confidence that this check evidences the "
            "published requirement."
        )
    if mapping.review_status == "pending_review":
        result["limitations"].append(
            "The mapping from this published requirement to the Agent7 control "
            "tested here has not been confirmed by a human reviewer."
        )
    if requirement.get("snapshot_stale"):
        result["limitations"].append(
            f"Assessed against a source snapshot retrieved "
            f"{requirement.get('snapshot_age_days')} days ago, which is marked "
            "stale; the publisher may have revised this requirement."
        )
    return result


def assess_system(
    conn: sqlite3.Connection,
    system_id: str,
    *,
    framework_id: str | None = None,
    mappings_dir: Any = None,
    sources_path: Any = None,
) -> dict[str, Any]:
    """Evaluate every active requirement against one system's own evidence."""
    # Load vendored snapshots if nothing is registered yet. This is reference
    # data, not a refresh: it never reaches the network, so an assessment
    # still cannot be changed by a publisher editing a page mid-run.
    registry.ensure_bootstrapped(conn, sources_path)

    bundle = EvidenceBundle(conn, system_id)
    facts = build_system_facts(bundle)
    loaded = mapping_layer.load_mappings(mappings_dir)

    requirements = registry.active_requirements(conn, framework_id)
    results: list[dict[str, Any]] = []
    for requirement in requirements:
        mapping_set = loaded.get(requirement["framework_id"])
        mapping = (
            mapping_set.mappings.get(requirement["requirement_id"])
            if mapping_set else None
        )
        results.append(
            evaluate_requirement(
                requirement, mapping, bundle, facts,
                mapping_set.mapping_version if mapping_set else None,
            )
        )

    # A registered source holding no requirements must still be visible. Left
    # out, it would read as "nothing to check" instead of "not retrieved".
    gaps = registry.frameworks_without_requirements(conn)
    for gap in gaps:
        if framework_id and gap["framework_id"] != framework_id:
            continue
        results.append({
            "result_id": _result_id(system_id, f"{gap['framework_id']}#unavailable"),
            "system_id": system_id,
            "requirement_uid": f"{gap['framework_id']}#source-unavailable",
            "framework_id": gap["framework_id"],
            "framework_name": gap["framework_name"],
            "framework_version": "unavailable",
            "requirement_id": "source-unavailable",
            "requirement_title": "Framework source not retrieved",
            "requirement_text": None,
            "source_ref": None,
            "publisher": gap["publisher"],
            "status": NOT_ASSESSED,
            "evaluation_method": "none",
            "controls": [],
            "applicability": {"applicable": None, "basis": "source not retrieved"},
            "reasoning": (
                f"No requirements are available for {gap['framework_name']}: "
                f"{gap['reason']} Requirements were not invented to fill the gap, "
                "so nothing about this framework is being asserted."
            ),
            "evidence_refs": [],
            "evidence_sources": [],
            "evidence_timestamp": None,
            "limitations": [
                "Sync the framework source, or vendor an official snapshot, "
                "before this framework can be assessed.",
            ],
            "remediation": (
                f"POST /frameworks/sources/{gap['source_id']}/sync to retrieve "
                "the authoritative text."
            ),
            "severity": "unknown",
            "review_status": "pending_review",
            "failures": [],
            "source_snapshot": {
                "snapshot_id": None,
                "source_id": gap["source_id"],
                "retrieved_at": None,
                "age_days": None,
                "stale": None,
                "sync_status": gap["sync_status"],
            },
            "engine_version": ENGINE_VERSION,
            "evaluator_version": EVALUATOR_VERSION,
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        })

    results.sort(key=lambda r: (r["framework_id"], r["requirement_id"]))
    return {
        "system_id": system_id,
        "engine_version": ENGINE_VERSION,
        "system_facts": facts,
        "requirement_results": results,
        "framework_summaries": summarize_frameworks(results),
        "unavailable_sources": gaps,
    }


def summarize_frameworks(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Roll requirement results up into per-framework summaries.

    The summary is *computed*, never labelled. A framework reads ``passed``
    only when at least one requirement actually passed and nothing failed or
    went undetermined -- so a framework whose requirements were all skipped
    cannot show green.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        grouped.setdefault(result["framework_id"], []).append(result)

    summaries: list[dict[str, Any]] = []
    for framework_id, group in sorted(grouped.items()):
        counts = Counter(r["status"] for r in group)
        assessable = [r for r in group if r["status"] != NOT_APPLICABLE]
        passed = counts.get(PASS, 0)
        failed = counts.get(FAIL, 0)
        partial = counts.get(PARTIAL, 0)
        undetermined = counts.get(INSUFFICIENT, 0) + counts.get(NOT_ASSESSED, 0)

        if not assessable:
            status = NOT_APPLICABLE
        elif failed:
            status = "failed"
        elif partial:
            status = "partial"
        elif passed and not undetermined:
            status = "passed"
        elif passed:
            status = "partial"
        else:
            status = "insufficient_evidence" if counts.get(INSUFFICIENT) else NOT_ASSESSED

        versions = sorted({r["framework_version"] for r in group})
        snapshots = sorted({
            (r.get("source_snapshot") or {}).get("snapshot_id")
            for r in group
            if (r.get("source_snapshot") or {}).get("snapshot_id")
        })
        stale = any((r.get("source_snapshot") or {}).get("stale") for r in group)
        summaries.append({
            "framework_id": framework_id,
            "framework_name": next(
                (r.get("framework_name") for r in group if r.get("framework_name")),
                framework_id,
            ),
            "framework_versions": versions,
            "snapshot_ids": snapshots,
            "source_stale": stale,
            "status": status,
            "requirement_count": len(group),
            "counts": {
                "pass": passed,
                "fail": failed,
                "partial": partial,
                "insufficient_evidence": counts.get(INSUFFICIENT, 0),
                "not_assessed": counts.get(NOT_ASSESSED, 0),
                "not_applicable": counts.get(NOT_APPLICABLE, 0),
            },
            "coverage": {
                "assessable": len(assessable),
                "evaluated": passed + failed + partial,
                "undetermined": undetermined,
            },
            "basis": (
                f"Computed from {len(group)} requirement results "
                f"({passed} pass, {failed} fail, {partial} partial, "
                f"{undetermined} undetermined, {counts.get(NOT_APPLICABLE, 0)} "
                "not applicable)."
            ),
        })
    return summaries
