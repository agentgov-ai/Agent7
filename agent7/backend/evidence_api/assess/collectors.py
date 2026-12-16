"""Reusable evidence collectors.

Every collector answers the same question in the same shape: *what does the
database actually hold for this system, and is it enough to decide anything?*

The distinction that matters is between **no evidence** and **evidence showing
a problem**. A collector that finds nothing returns ``available=False``; an
evaluator reading that must emit ``insufficient_evidence``, never ``pass``.
That one rule is what keeps a system with no instrumentation from reading as
compliant.

Collectors never import framework code. They know about this application's
database and nothing about NIST, OWASP or the AI Act.
"""
from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .. import db
from ..risk import SIDE_EFFECT_ACTION_TYPES, WRITE_ACTION_TYPES
from ..validation import validate_event

#: Reviewer names written by the synthetic seed. Such reviews are synthetic and are
#: excluded wherever evidence of *human* review is required.
SYNTHETIC_REVIEWER_PREFIX = "synthetic_seed"


@dataclass
class Evidence:
    """What one collector found.

    ``available`` is False when the collector could not observe anything at
    all -- the control was never exercised, or was never instrumented. The
    difference between those two is recorded in ``notes``, not guessed at.
    """

    collector: str
    available: bool
    records: list[dict[str, Any]] = field(default_factory=list)
    #: Stable identifiers a finding can point at (event ids, action ids, ...).
    references: list[str] = field(default_factory=list)
    #: Newest observation, so freshness can be judged.
    latest_timestamp: str | None = None
    #: Records the collector had to discard, with the reason.
    invalid: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.records)

    def summary(self) -> dict[str, Any]:
        return {
            "collector": self.collector,
            "available": self.available,
            "record_count": len(self.records),
            "invalid_count": len(self.invalid),
            "latest_timestamp": self.latest_timestamp,
            "references": self.references[:50],
            "notes": self.notes,
        }


def _newest(values: list[str | None]) -> str | None:
    present = sorted(v for v in values if v)
    return present[-1] if present else None


def age_days(timestamp: str | None) -> float | None:
    if not timestamp:
        return None
    try:
        then = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() / 86400.0


# --- individual collectors -------------------------------------------------

def collect_capabilities(conn: sqlite3.Connection, system_id: str) -> Evidence:
    """Discovered capabilities and their review state."""
    discovery = db.get_discovery(conn, system_id) or {}
    capabilities = discovery.get("capabilities") or []
    if not capabilities:
        return Evidence(
            collector="capabilities",
            available=False,
            notes=[
                "no discovery upload exists for this system, so no capability "
                "inventory is available"
            ],
        )
    return Evidence(
        collector="capabilities",
        available=True,
        records=list(capabilities),
        references=[str(c.get("capability_id")) for c in capabilities if c.get("capability_id")],
        latest_timestamp=discovery.get("uploaded_at"),
        notes=[f"{len(capabilities)} capabilities from discovery upload "
               f"{discovery.get('upload_id')}"],
    )


def collect_acap_versions(conn: sqlite3.Connection, system_id: str) -> Evidence:
    """Generated ACAP versions -- the approved authorization boundary."""
    versions = db.list_acap_versions(conn, system_id)
    if not versions:
        return Evidence(
            collector="acap_versions",
            available=False,
            notes=["no ACAP version has been generated for this system"],
        )
    return Evidence(
        collector="acap_versions",
        available=True,
        records=list(versions),
        references=[str(v.get("acap_version_id")) for v in versions],
        latest_timestamp=_newest([v.get("generated_at") for v in versions]),
        notes=[f"latest ACAP version {versions[0].get('acap_version_id')} "
               f"(v{versions[0].get('version_number')})"],
    )


def collect_acap_boundary(conn: sqlite3.Connection, system_id: str) -> Evidence:
    """The allowed/denied capability lists of the latest ACAP version."""
    versions = db.list_acap_versions(conn, system_id)
    if not versions:
        return Evidence(
            collector="acap_boundary",
            available=False,
            notes=["no ACAP version, so no approved boundary to compare against"],
        )
    payload = db.get_acap_version(conn, system_id, versions[0]["acap_version_id"])
    if payload is None:
        return Evidence(
            collector="acap_boundary",
            available=False,
            notes=[f"ACAP version {versions[0]['acap_version_id']} has no stored payload"],
        )
    allowed = payload.get("allowed_capabilities") or []
    denied = payload.get("denied_capabilities") or []
    return Evidence(
        collector="acap_boundary",
        available=True,
        records=[{"allowed": allowed, "denied": denied,
                  "acap_version_id": payload.get("acap_version_id"),
                  "version_number": payload.get("version_number")}],
        references=[str(payload.get("acap_version_id"))],
        latest_timestamp=payload.get("generated_at"),
        notes=[f"{len(allowed)} allowed and {len(denied)} denied capabilities"],
    )


def collect_governed_actions(conn: sqlite3.Connection, system_id: str) -> Evidence:
    """Runtime actions the SDK submitted for a governance decision."""
    actions = db.list_governed_actions(conn, system_id, limit=5000)
    if not actions:
        return Evidence(
            collector="governed_actions",
            available=False,
            notes=[
                "no governed action has been recorded; either the system has "
                "not run under enforcement, or it is not instrumented"
            ],
        )
    return Evidence(
        collector="governed_actions",
        available=True,
        records=list(actions),
        references=[str(a.get("action_id")) for a in actions if a.get("action_id")],
        latest_timestamp=_newest([a.get("created_at") for a in actions]),
        notes=[f"{len(actions)} governed actions recorded"],
    )


def collect_evidence_events(conn: sqlite3.Connection, system_id: str) -> Evidence:
    """Governance events, validated against the published event schema.

    Events that fail validation are counted separately rather than quietly
    dropped -- an evaluator should be able to distinguish "no telemetry" from
    "telemetry we could not trust".
    """
    events = db.all_events_for_system(conn, system_id)
    if not events:
        return Evidence(
            collector="evidence_events",
            available=False,
            notes=["no governance events stored for this system"],
        )
    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for event in events:
        problems = validate_event(event)
        if problems:
            invalid.append({"event_id": event.get("event_id"), "errors": problems})
        else:
            valid.append(event)
    notes = [f"{len(valid)} schema-valid events"]
    if invalid:
        notes.append(
            f"{len(invalid)} events failed schema validation and were excluded "
            "from evaluation"
        )
    return Evidence(
        collector="evidence_events",
        available=bool(valid),
        records=valid,
        references=[str(e.get("event_id")) for e in valid if e.get("event_id")],
        latest_timestamp=_newest([e.get("timestamp") for e in valid]),
        invalid=invalid,
        notes=notes,
    )


def collect_kill_switches(conn: sqlite3.Connection, system_id: str) -> Evidence:
    switches = db.list_kill_switches(conn, system_id)
    if not switches:
        return Evidence(
            collector="kill_switches",
            available=False,
            notes=["no kill switch is configured for this system"],
        )
    return Evidence(
        collector="kill_switches",
        available=True,
        records=list(switches),
        references=[str(s.get("kill_switch_id")) for s in switches],
        latest_timestamp=_newest([s.get("updated_at") or s.get("created_at") for s in switches]),
        notes=[f"{len(switches)} kill switches configured, "
               f"{sum(1 for s in switches if s.get('enabled'))} enabled"],
    )


def collect_capability_reviews(conn: sqlite3.Connection, system_id: str) -> Evidence:
    """Human review decisions over discovered capabilities."""
    all_reviews = db.list_capability_reviews(conn, system_id)
    # Reviews written by the synthetic seed stand in for a person so a test can
    # start quickly. They are synthetic and must never count as human review.
    reviews = [r for r in all_reviews if not str(r.get("reviewer") or "").startswith(SYNTHETIC_REVIEWER_PREFIX)]
    synthetic = len(all_reviews) - len(reviews)
    synthetic_note = (
        [f"{synthetic} synthetic synthetic-seed review(s) excluded: they are not human decisions"]
        if synthetic else []
    )
    if not reviews:
        return Evidence(
            collector="capability_reviews",
            available=False,
            notes=["no human review decision has been recorded for any capability", *synthetic_note],
        )
    return Evidence(
        collector="capability_reviews",
        available=True,
        records=list(reviews),
        references=[str(r.get("review_id")) for r in reviews if r.get("review_id")],
        latest_timestamp=_newest([r.get("reviewed_at") for r in reviews]),
        notes=[f"{len(reviews)} capability review decisions recorded", *synthetic_note],
    )


def collect_enforcement_mode(conn: sqlite3.Connection, system_id: str) -> Evidence:
    """The configured enforcement mode, and the mode runtime actually used."""
    override = db.get_enforcement_mode_override(conn, system_id)
    observed = db.latest_action_enforcement_mode(conn, system_id)
    if not override and not observed:
        return Evidence(
            collector="enforcement_mode",
            available=False,
            notes=["no enforcement mode is configured and none was observed at runtime"],
        )
    record = {
        "configured_mode": (override or {}).get("mode"),
        "observed_mode": observed,
        "updated_at": (override or {}).get("updated_at"),
        "updated_by": (override or {}).get("updated_by"),
    }
    return Evidence(
        collector="enforcement_mode",
        available=True,
        records=[record],
        references=[system_id],
        latest_timestamp=(override or {}).get("updated_at"),
        notes=[f"configured={record['configured_mode'] or 'default'}, "
               f"observed={observed or 'none'}"],
    )


def collect_findings(conn: sqlite3.Connection, system_id: str) -> Evidence:
    findings = db.list_findings(conn, system_id=system_id)
    if not findings:
        return Evidence(
            collector="findings",
            available=False,
            notes=["no rule findings have been produced for this system"],
        )
    return Evidence(
        collector="findings",
        available=True,
        records=list(findings),
        references=[str(f.get("finding_id")) for f in findings if f.get("finding_id")],
        latest_timestamp=_newest([f.get("created_at") for f in findings]),
        notes=[f"{len(findings)} findings"],
    )


def collect_assessment_inputs(conn: sqlite3.Connection, system_id: str) -> Evidence:
    """Human-declared context: jurisdiction, use case, high-risk flag."""
    stored = db.get_assessment_inputs(conn, system_id)
    if not stored:
        return Evidence(
            collector="assessment_inputs",
            available=False,
            notes=["no human has declared jurisdiction, use case or risk category"],
        )
    return Evidence(
        collector="assessment_inputs",
        available=True,
        records=[stored],
        references=[system_id],
        latest_timestamp=stored.get("updated_at"),
        notes=[f"declared by {stored.get('updated_by') or 'unknown'}"],
    )


COLLECTORS: dict[str, Callable[[sqlite3.Connection, str], Evidence]] = {
    "capabilities": collect_capabilities,
    "acap_versions": collect_acap_versions,
    "acap_boundary": collect_acap_boundary,
    "governed_actions": collect_governed_actions,
    "evidence_events": collect_evidence_events,
    "kill_switches": collect_kill_switches,
    "capability_reviews": collect_capability_reviews,
    "enforcement_mode": collect_enforcement_mode,
    "findings": collect_findings,
    "assessment_inputs": collect_assessment_inputs,
}


class EvidenceBundle:
    """Lazily collected evidence for one system, cached per collector."""

    def __init__(self, conn: sqlite3.Connection, system_id: str) -> None:
        self._conn = conn
        self.system_id = system_id
        self._cache: dict[str, Evidence] = {}

    def get(self, name: str) -> Evidence:
        if name not in self._cache:
            collector = COLLECTORS.get(name)
            if collector is None:
                self._cache[name] = Evidence(
                    collector=name,
                    available=False,
                    notes=[f"no collector named '{name}' is implemented"],
                )
            else:
                self._cache[name] = collector(self._conn, self.system_id)
        return self._cache[name]

    def require(self, names: list[str]) -> tuple[dict[str, Evidence], list[str]]:
        """Collect each named source; return it plus the names that found nothing."""
        gathered = {name: self.get(name) for name in names}
        missing = [name for name, ev in gathered.items() if not ev.available]
        return gathered, missing


# --- system facts ----------------------------------------------------------

def build_system_facts(bundle: EvidenceBundle) -> dict[str, Any]:
    """Flatten collected evidence into the fact namespace used by
    ``applies_when`` conditions.

    Every value here is counted from this system's own rows. No fact is
    derived from the system's name or from a hardcoded list of demo tools.
    """
    capabilities = bundle.get("capabilities")
    actions = bundle.get("governed_actions")
    events = bundle.get("evidence_events")
    acaps = bundle.get("acap_versions")
    switches = bundle.get("kill_switches")
    reviews = bundle.get("capability_reviews")
    inputs = bundle.get("assessment_inputs")
    mode = bundle.get("enforcement_mode")

    caps = capabilities.records
    statuses = Counter(str(c.get("review_status") or "pending") for c in caps)
    action_types = {
        str(c.get("suggested_action_type"))
        for c in caps
        if c.get("suggested_action_type")
    } - {"unknown", "None"}
    data_classes: set[str] = set()
    for cap in caps:
        for value in cap.get("suggested_data_classes") or []:
            data_classes.add(str(value))

    declared = inputs.records[0] if inputs.records else {}
    event_types = Counter(str(e.get("event_type")) for e in events.records)
    model_providers = {
        str((e.get("model") or {}).get("provider"))
        for e in events.records
        if (e.get("model") or {}).get("provider")
    }

    return {
        "system_id": bundle.system_id,
        "capability_count": len(caps),
        "approved_capability_count": statuses.get("approved_for_acap", 0) + statuses.get("edited", 0),
        "denied_capability_count": statuses.get("rejected", 0) + statuses.get("denied", 0),
        "pending_capability_count": statuses.get("pending", 0) + statuses.get("needs_reapproval", 0),
        "write_capability_count": sum(
            1 for c in caps
            if str(c.get("suggested_action_type")) in WRITE_ACTION_TYPES
        ),
        "external_side_effect_capability_count": sum(
            1 for c in caps if c.get("external_side_effect")
        ),
        "approval_required_capability_count": sum(
            1 for c in caps if c.get("suggested_approval_required")
        ),
        "action_types": sorted(action_types),
        "data_classes": sorted(data_classes),
        "has_external_side_effect": any(c.get("external_side_effect") for c in caps)
        or bool(action_types & SIDE_EFFECT_ACTION_TYPES),
        "acap_version_count": acaps.count,
        "action_count": actions.count,
        "kill_switch_count": switches.count,
        "capability_review_count": reviews.count,
        "event_count": events.count,
        "invalid_event_count": len(events.invalid),
        "tool_event_count": event_types.get("tool_start", 0),
        "llm_event_count": event_types.get("llm_start", 0),
        "retrieval_event_count": event_types.get("retriever_start", 0),
        "model_provider_count": len(model_providers),
        "enforcement_mode": (mode.records[0]["configured_mode"] if mode.records else None),
        "observed_enforcement_mode": (mode.records[0]["observed_mode"] if mode.records else None),
        # Legal facts are kept as four distinct inputs rather than one
        # conflated flag, because the AI Act turns on all of them separately
        # and none can be inferred from telemetry. A missing value stays
        # None so a mapping can report exactly what was never declared.
        "jurisdiction": declared.get("jurisdiction"),
        "jurisdiction_is_eu": (
            None if not declared.get("jurisdiction")
            else "eu" in str(declared["jurisdiction"]).lower()
        ),
        "eu_role": declared.get("eu_role"),
        "intended_use": declared.get("intended_use"),
        "use_case": declared.get("use_case"),
        "high_risk_category": (
            None if declared.get("high_risk_category") is None
            else bool(declared.get("high_risk_category"))
        ),
        "data_sensitivity": declared.get("data_sensitivity"),
    }
