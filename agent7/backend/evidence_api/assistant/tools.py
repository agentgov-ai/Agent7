"""What the Copilot can actually find out, and do.

Every function here returns structured facts drawn from the database, each
carrying the identifiers a reader can chase: requirement IDs, finding IDs,
action IDs, snapshot IDs, source URLs. Nothing is summarised into prose at
this layer -- prose is the answer layer's job, and keeping them apart is what
stops a narrator inventing a fact that no tool returned.

Where a question cannot be answered from evidence, these return that plainly
rather than an empty result that reads like a clean bill of health.
"""
from __future__ import annotations

from typing import Any

from .. import db
from ..assess import engine as assess_engine
from ..frameworks import registry, store

#: Worst first. A failing control is a demonstrated defect; an unmapped
#: requirement is only an unanswered question, and ranking them together
#: would bury the former under the latter.
GAP_PRIORITY = {
    "failing_control": 0,
    "unreviewed_change": 1,
    "insufficient_evidence": 2,
    "stale_source": 3,
    "unmapped_requirement": 4,
}


def _conn():
    return db.connect()


def get_system_overview(system_id: str) -> dict[str, Any]:
    """Posture for one system, computed from requirement results."""
    conn = _conn()
    try:
        known = db.list_known_system_ids(conn)
        if system_id not in known:
            return {
                "system_id": system_id,
                "known": False,
                "message": (
                    f"No system '{system_id}' is registered. Known systems: "
                    + (", ".join(sorted(known)) or "none")
                ),
                "known_systems": sorted(known),
            }
        assessed = assess_engine.assess_system(conn, system_id)
        findings = [
            f for f in db.list_findings(conn, system_id=system_id)
            if f.get("lifecycle_status") != "resolved"
        ]
        actions = db.action_summary_counts(conn, system_id)
        inputs = db.get_assessment_inputs(conn, system_id) or {}
    finally:
        conn.close()

    results = assessed["requirement_results"]
    counts: dict[str, int] = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1

    return {
        "system_id": system_id,
        "known": True,
        "requirement_counts": counts,
        "requirement_total": len(results),
        "framework_summaries": [
            {
                "framework_id": s["framework_id"],
                "framework_name": s["framework_name"],
                "status": s["status"],
                "version": (s["framework_versions"] or [None])[0],
                "counts": s["counts"],
                "basis": s["basis"],
            }
            for s in assessed["framework_summaries"]
        ],
        "open_findings": [
            {
                "finding_id": f["finding_id"],
                "severity": f.get("severity"),
                "failed_control": f.get("failed_control"),
                "description": f.get("description"),
            }
            for f in findings
        ],
        "governed_actions": actions,
        "declared_context": {
            "jurisdiction": inputs.get("jurisdiction"),
            "eu_role": inputs.get("eu_role"),
            "high_risk_category": inputs.get("high_risk_category"),
            "intended_use": inputs.get("intended_use"),
        },
        # Said explicitly so a summary is never mistaken for a clean result.
        "caveat": (
            "Counts describe what the evidence shows. Requirements reported "
            "not_assessed or insufficient_evidence are unanswered questions, "
            "not passes."
        ),
    }


def explain_requirement(system_id: str, requirement_id: str) -> dict[str, Any]:
    """One requirement's result, with its published wording and evidence."""
    conn = _conn()
    try:
        assessed = assess_engine.assess_system(conn, system_id)
        findings = db.list_findings(conn, system_id=system_id)
    finally:
        conn.close()

    wanted = requirement_id.strip().lower()
    matches = [
        r for r in assessed["requirement_results"]
        if r["requirement_id"].lower() == wanted
    ]
    if not matches:
        matches = [
            r for r in assessed["requirement_results"]
            if wanted in r["requirement_id"].lower()
            or wanted in (r.get("requirement_title") or "").lower()
        ]
    if not matches:
        return {
            "found": False,
            "requirement_id": requirement_id,
            "message": (
                f"No requirement matching '{requirement_id}' is loaded. "
                "Check the Requirements table, or sync the framework source."
            ),
        }

    result = matches[0]
    linked = [
        {
            "finding_id": f["finding_id"],
            "severity": f.get("severity"),
            "description": f.get("description"),
            "remediation": f.get("remediation"),
            "lifecycle_status": f.get("lifecycle_status"),
        }
        for f in findings
        if any(
            r.get("requirement_uid") == result["requirement_uid"]
            for r in (f.get("framework_requirements") or [])
        )
    ]
    return {
        "found": True,
        "requirement_id": result["requirement_id"],
        "requirement_uid": result["requirement_uid"],
        "title": result.get("requirement_title"),
        "framework_id": result["framework_id"],
        "framework_version": result["framework_version"],
        "publisher": result.get("publisher"),
        "published_text": result.get("requirement_text"),
        "source_ref": result.get("source_ref"),
        "status": result["status"],
        "reasoning": result.get("reasoning"),
        "applicability": result.get("applicability"),
        "controls": [c["control_id"] for c in (result.get("controls") or [])],
        "evaluation_method": result.get("evaluation_method"),
        "evidence_sources": result.get("evidence_sources"),
        "evidence_refs": (result.get("evidence_refs") or [])[:20],
        "evidence_timestamp": result.get("evidence_timestamp"),
        "limitations": result.get("limitations"),
        "evidence_gap": result.get("evidence_gap"),
        "remediation": result.get("remediation"),
        "mapping_confidence": result.get("mapping_confidence"),
        "review_status": result.get("review_status"),
        "snapshot": result.get("source_snapshot"),
        "findings": linked,
        "alternatives": [m["requirement_id"] for m in matches[1:6]],
    }


def list_gaps(system_id: str) -> dict[str, Any]:
    """Everything standing between this system and a defensible posture."""
    conn = _conn()
    try:
        assessed = assess_engine.assess_system(conn, system_id)
        findings = [
            f for f in db.list_findings(conn, system_id=system_id)
            if f.get("lifecycle_status") != "resolved"
        ]
        pending = store.requirements_needing_review(conn)
        sources = registry.source_status(conn)
    finally:
        conn.close()

    gaps: list[dict[str, Any]] = []

    for finding in findings:
        gaps.append({
            "kind": "failing_control",
            "severity": finding.get("severity", "medium"),
            "title": f"{finding.get('failed_control')} is failing",
            "detail": finding.get("description"),
            "remediation": finding.get("remediation"),
            "references": {"finding_id": finding["finding_id"],
                           "action_ids": finding.get("action_ids") or []},
            "requirements": [
                f"{r['framework_id']} {r['requirement_id']}"
                for r in (finding.get("framework_requirements") or [])
            ],
        })

    for change in pending:
        gaps.append({
            "kind": "unreviewed_change",
            "severity": "medium",
            "title": (
                f"{change['framework_id']} {change['requirement_id']} "
                f"was {change['change_kind']} upstream"
            ),
            "detail": change.get("detail"),
            "remediation": (
                "Re-confirm the mapping against the new wording, then mark the "
                "change reviewed."
            ),
            "references": {"change_id": change["change_id"]},
        })

    for result in assessed["requirement_results"]:
        if result["status"] == "insufficient_evidence":
            gaps.append({
                "kind": "insufficient_evidence",
                "severity": result.get("severity", "medium"),
                "title": (
                    f"{result['framework_id']} {result['requirement_id']} "
                    "cannot be evaluated"
                ),
                "detail": result.get("reasoning"),
                "remediation": result.get("remediation")
                or "Produce the evidence this check needs, then reassess.",
                "references": {"requirement_uid": result["requirement_uid"]},
            })
        elif result["status"] == "not_assessed" and result.get("requirement_text"):
            gaps.append({
                "kind": "unmapped_requirement",
                "severity": "low",
                "title": (
                    f"{result['framework_id']} {result['requirement_id']} "
                    "has no mapping"
                ),
                "detail": result.get("reasoning"),
                "remediation": result.get("remediation"),
                "references": {"requirement_uid": result["requirement_uid"]},
            })

    for source in sources:
        if source["health"] in ("stale", "failed", "blocked"):
            gaps.append({
                "kind": "stale_source",
                "severity": "medium",
                "title": f"{source['framework_name']} source is {source['health']}",
                "detail": source.get("last_error")
                or f"Last checked {source.get('last_checked_at') or 'never'}.",
                "remediation": "Run a source sync, or vendor an official snapshot.",
                "references": {"source_id": source["source_id"]},
            })

    gaps.sort(key=lambda g: (
        GAP_PRIORITY.get(g["kind"], 9),
        {"high": 0, "medium": 1, "low": 2}.get(g["severity"], 3),
    ))
    return {
        "system_id": system_id,
        "gap_count": len(gaps),
        "gaps": gaps[:40],
        "by_kind": {
            kind: sum(1 for g in gaps if g["kind"] == kind)
            for kind in GAP_PRIORITY
        },
    }


def list_open_findings(system_id: str) -> dict[str, Any]:
    conn = _conn()
    try:
        findings = db.list_findings(conn, system_id=system_id)
    finally:
        conn.close()
    open_findings = [
        f for f in findings if f.get("lifecycle_status") != "resolved"
    ]
    return {
        "system_id": system_id,
        "open_count": len(open_findings),
        "resolved_count": len(findings) - len(open_findings),
        "findings": [
            {
                "finding_id": f["finding_id"],
                "rule_id": f.get("rule_id"),
                "severity": f.get("severity"),
                "failed_control": f.get("failed_control"),
                "failed_control_title": f.get("failed_control_title"),
                "description": f.get("description"),
                "remediation": f.get("remediation"),
                "first_detected_at": f.get("first_detected_at"),
                "last_detected_at": f.get("last_detected_at"),
                "detection_count": f.get("detection_count"),
                "event_ids": (f.get("event_ids") or [])[:10],
                "action_ids": (f.get("action_ids") or [])[:10],
                "framework_requirements": [
                    f"{r['framework_id']} {r['requirement_id']}"
                    for r in (f.get("framework_requirements") or [])
                ],
            }
            for f in open_findings
        ],
    }


def get_source_health() -> dict[str, Any]:
    conn = _conn()
    try:
        sources = registry.source_status(conn)
    finally:
        conn.close()
    return {
        "sources": [
            {
                "source_id": s["source_id"],
                "framework_id": s["framework_id"],
                "framework_name": s["framework_name"],
                "publisher": s["publisher"],
                "health": s["health"],
                "sync_status": s["sync_status"],
                "active_version": (s["snapshot"] or {}).get("framework_version"),
                "latest_discovered_version": s.get("latest_discovered_version"),
                "requirement_count": (s["snapshot"] or {}).get("requirement_count", 0),
                "last_checked_at": s.get("last_checked_at"),
                "next_check_at": s.get("next_check_at"),
                "age_days": (s["snapshot"] or {}).get("age_days"),
                "stale": (s["snapshot"] or {}).get("stale"),
                "last_error": s.get("last_error"),
                "canonical_url": s.get("canonical_url"),
                "pending_review_count": s.get("pending_review_count", 0),
            }
            for s in sources
        ],
        "unhealthy": [s["source_id"] for s in sources if s["health"] != "ok"],
    }


def list_recent_changes(framework_id: str | None = None) -> dict[str, Any]:
    conn = _conn()
    try:
        changes = store.list_requirement_changes(conn, limit=100)
        pending = store.requirements_needing_review(conn, framework_id)
    finally:
        conn.close()
    if framework_id:
        changes = [c for c in changes if c["framework_id"] == framework_id]
    return {
        "change_count": len(changes),
        "review_required_count": len(pending),
        "changes": [
            {
                "change_id": c["change_id"],
                "framework_id": c["framework_id"],
                "requirement_id": c["requirement_id"],
                "change_kind": c["change_kind"],
                "previous_version": c.get("previous_version"),
                "new_version": c.get("new_version"),
                "detail": c.get("detail"),
                "detected_at": c.get("detected_at"),
                "review_status": c.get("review_status"),
            }
            for c in changes[:40]
        ],
    }


def search_requirements(query: str, system_id: str | None = None) -> dict[str, Any]:
    """Keyword search over published requirement text and titles."""
    conn = _conn()
    try:
        requirements = registry.active_requirements(conn)
        statuses: dict[str, str] = {}
        if system_id:
            assessed = assess_engine.assess_system(conn, system_id)
            statuses = {
                r["requirement_uid"]: r["status"]
                for r in assessed["requirement_results"]
            }
    finally:
        conn.close()

    terms = [t for t in query.lower().split() if len(t) > 2]
    scored: list[tuple[int, dict[str, Any]]] = []
    for requirement in requirements:
        haystack = " ".join([
            requirement["requirement_id"],
            requirement.get("title") or "",
            requirement.get("text") or "",
        ]).lower()
        score = sum(haystack.count(term) for term in terms)
        if requirement["requirement_id"].lower() in query.lower():
            score += 50
        if terms and all(term in haystack for term in terms):
            score += 10
        if score:
            scored.append((score, requirement))

    scored.sort(key=lambda pair: -pair[0])
    return {
        "query": query,
        "match_count": len(scored),
        "matches": [
            {
                "requirement_id": r["requirement_id"],
                "title": r.get("title"),
                "framework_id": r["framework_id"],
                "framework_version": r["framework_version"],
                "source_ref": r.get("source_ref"),
                "excerpt": " ".join((r.get("text") or "").split())[:260],
                "status": statuses.get(r["requirement_uid"]),
            }
            for _, r in scored[:12]
        ],
    }


#: Concepts explained in terms of how *this* platform uses them, not generic
#: definitions a reader could get anywhere.
CONCEPTS: dict[str, dict[str, Any]] = {
    "acap": {
        "title": "ACAP - Approved Capability and Action Profile",
        "body": (
            "The authorisation boundary for one system: which capabilities a "
            "person approved, which they denied, and which need approval "
            "before they run. Discovery proposes it; a human approves it. "
            "Observed behaviour is never authorisation -- a capability running "
            "is not the same as being allowed to run."
        ),
        "see_also": ["kill switch", "enforcement mode"],
    },
    "kill switch": {
        "title": "Kill switch",
        "body": (
            "An emergency stop over named capabilities. It outranks everything "
            "else in the decision order, including an approved capability, so "
            "a running agent can be halted from the dashboard without a "
            "redeploy. Agent7 maps it to OWASP LLM06:2026 (Unbounded "
            "Consumption) and NIST MANAGE 2.3."
        ),
        "see_also": ["enforcement mode", "acap"],
    },
    "enforcement mode": {
        "title": "Enforcement mode",
        "body": (
            "How seriously a DENY is taken. 'observe' records and allows; "
            "'shadow' reports what would have been blocked; 'enforce' actually "
            "blocks. Only enforce-mode denials demonstrate prevention, which "
            "is why a control can only pass its prevention check on enforce."
        ),
        "see_also": ["kill switch", "governed action"],
    },
    "governed action": {
        "title": "Governed action",
        "body": (
            "One capability invocation submitted for a policy decision before "
            "it runs, plus the outcome afterwards. An action recorded as "
            "executed after a DENY is a live enforcement defect -- that is the "
            "single most serious finding this platform produces."
        ),
        "see_also": ["enforcement mode", "finding"],
    },
    "insufficient_evidence": {
        "title": "insufficient_evidence",
        "body": (
            "The control could not be evaluated because the evidence it needs "
            "does not exist. It is not a pass and not a failure: it is an "
            "unanswered question. Absence of evidence is never treated as "
            "evidence of compliance anywhere in this platform."
        ),
        "see_also": ["not_assessed", "not_applicable"],
    },
    "not_assessed": {
        "title": "not_assessed",
        "body": (
            "No evaluation was completed -- usually because the requirement "
            "has no mapping to an Agent7 control, or because the facts that "
            "decide its applicability were never declared. A legal provision "
            "whose jurisdiction and role are undeclared reports not_assessed, "
            "never not_applicable: 'nobody told us' and 'the law does not "
            "apply' are different statements."
        ),
        "see_also": ["not_applicable", "insufficient_evidence"],
    },
    "not_applicable": {
        "title": "not_applicable",
        "body": (
            "The requirement genuinely does not apply, decided from this "
            "system's own facts, and the result records which facts decided "
            "it. It is a statement about the system, not about the framework: "
            "changing the system can make it applicable again."
        ),
        "see_also": ["not_assessed"],
    },
    "finding": {
        "title": "Finding",
        "body": (
            "An evidence-linked defect. Findings are keyed by (control, "
            "failing evidence), so one broken control failing requirements in "
            "several frameworks is one finding citing them all, not three "
            "unrelated ones. A finding resolves only when a later assessment "
            "re-evaluated the same requirement and did not fail it."
        ),
        "see_also": ["governed action", "insufficient_evidence"],
    },
    "snapshot": {
        "title": "Source snapshot",
        "body": (
            "An immutable copy of a publisher's text at one moment, "
            "identified by its content hash. Re-syncing unchanged content is "
            "a no-op; changed content becomes a new version alongside the old "
            "one, so a historical assessment still resolves to the exact "
            "wording it was run against."
        ),
        "see_also": ["requirement"],
    },
    "copilot": {
        "title": "The Copilot itself",
        "body": (
            "This assistant runs as a governed system inside Agent7. Every "
            "question it answers and every action it takes goes through the "
            "same enforcement engine as any other agent: it appears in "
            "Governed Actions, a kill switch stops it, and anything that "
            "writes to the governance record is held until a person approves "
            "it. It can propose a change; it cannot commit one."
        ),
        "see_also": ["governed action", "enforcement mode"],
    },
}


def explain_concept(topic: str) -> dict[str, Any]:
    key = topic.strip().lower()
    if key in CONCEPTS:
        return {"found": True, "topic": key, **CONCEPTS[key]}
    for name, entry in CONCEPTS.items():
        if name in key or key in name:
            return {"found": True, "topic": name, **entry}
    for name, entry in CONCEPTS.items():
        if any(word in entry["body"].lower() for word in key.split() if len(word) > 4):
            return {"found": True, "topic": name, **entry}
    return {
        "found": False,
        "topic": topic,
        "known_topics": sorted(CONCEPTS),
        "message": (
            f"No grounded explanation for '{topic}'. Known concepts: "
            + ", ".join(sorted(CONCEPTS))
        ),
    }


# --- write capabilities ----------------------------------------------------

def run_assessment(system_id: str) -> dict[str, Any]:
    from ..assessment_runner import run_assessment_for_system

    assessment = run_assessment_for_system(system_id, reason="copilot")
    return {
        "system_id": system_id,
        "assessment_id": assessment["assessment_id"],
        "overall_status": assessment["overall_status"],
        "finding_lifecycle": assessment.get("finding_lifecycle"),
        "requirement_counts": (
            assessment.get("requirement_assessment") or {}
        ).get("counts"),
    }


def sync_framework_sources(source_id: str | None = None) -> dict[str, Any]:
    conn = _conn()
    try:
        configured = {s.source_id: s for s in registry.load_source_config()}
        if source_id:
            source = configured.get(source_id)
            if source is None:
                return {"error": f"unknown source '{source_id}'",
                        "known": sorted(configured)}
            results = [registry.sync_source(conn, source, trigger="copilot")]
        else:
            results = registry.sync_all(conn, trigger="copilot")
    finally:
        conn.close()
    return {
        "checked": len(results),
        "results": [
            {
                "source_id": r["source_id"],
                "status": r["status"],
                "framework_version": r.get("framework_version"),
                "requirement_count": r.get("requirement_count"),
                "changes": r.get("changes"),
                "created_new_version": r.get("created_new_version"),
                "error": r.get("error"),
            }
            for r in results
        ],
    }


def mark_change_reviewed(change_id: str, reviewed_by: str = "copilot_user") -> dict[str, Any]:
    conn = _conn()
    try:
        updated = store.mark_change_reviewed(conn, change_id, reviewed_by)
    finally:
        conn.close()
    return {
        "change_id": change_id,
        "reviewed": updated,
        "reviewed_by": reviewed_by if updated else None,
        "message": "marked reviewed" if updated else f"no change '{change_id}'",
    }


IMPLEMENTATIONS = {
    "get_system_overview": get_system_overview,
    "explain_requirement": explain_requirement,
    "list_gaps": list_gaps,
    "list_open_findings": list_open_findings,
    "get_source_health": get_source_health,
    "list_recent_changes": list_recent_changes,
    "search_requirements": search_requirements,
    "explain_concept": explain_concept,
    "run_assessment": run_assessment,
    "sync_framework_sources": sync_framework_sources,
    "mark_change_reviewed": mark_change_reviewed,
}
