"""One place that runs an assessment, whoever asked for it.

The API endpoint, the scheduler and the CLI all call
:func:`run_assessment_for_system`, so a scheduled assessment and a
hand-triggered one produce exactly the same record. Before this existed the
endpoint held the only copy of the sequence, which meant the scheduler could
not reuse it without duplicating -- and drifting from -- the logic.
"""
from __future__ import annotations

import logging
from typing import Any

from . import db
from .assess import engine as assess_engine
from .assess import findings as framework_findings
from .coverage import compute_field_coverage
from .frameworks import store as framework_store

logger = logging.getLogger(__name__)


def run_assessment_for_system(
    system_id: str,
    reason: str = "manual",
) -> dict[str, Any]:
    """Evaluate one system and persist the result.

    Order matters: requirements are evaluated and their findings written
    *before* findings are read back, so a failure discovered in this run
    appears in this run's assessment rather than only in the next one.
    """
    # Imported here to keep this module free of a circular import with app.
    from .app import _comply_inputs
    from .risk import build_full_assessment

    acap, profile, applicability = _comply_inputs(system_id)
    conn = db.connect()
    try:
        requirement_assessment = assess_engine.assess_system(conn, system_id)
        produced = framework_findings.findings_from_results(
            system_id, requirement_assessment["requirement_results"],
        )
        lifecycle = framework_findings.reconcile_findings(
            conn, system_id, produced, reason=reason,
            results=requirement_assessment["requirement_results"],
        )

        events = db.all_events_for_system(conn, system_id)
        findings = db.list_findings(conn, system_id=system_id)
        coverage_fields = compute_field_coverage(events)
        assessment = build_full_assessment(
            system_id, acap, findings, coverage_fields,
            len(events), profile, applicability, requirement_assessment,
        )
        assessment["assessment_reason"] = reason
        assessment["finding_lifecycle"] = lifecycle
        framework_store.insert_requirement_results(
            conn, system_id, assessment["assessment_id"],
            requirement_assessment["requirement_results"],
        )
        db.insert_assessment(conn, assessment)
    finally:
        conn.close()
    return assessment
