"""Generic, reusable evaluators.

An evaluator knows how to test *a shape of control* -- "approval is required
before a write", "a denial actually stopped the call" -- and nothing about
which framework asked for it or which system it is running against. The
framework requirement supplies the parameters; the collectors supply the facts.

Three rules hold for every evaluator here:

1. Missing evidence is never a pass. A collector that found nothing yields
   ``insufficient_evidence``, with the collector named.
2. The presence of a capability, a framework, or an ACAP is never a pass on
   its own. Something must have been *observed* or *configured* to pass.
3. Every outcome carries the references that produced it, so a finding can
   point at the exact rows.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..risk import WRITE_ACTION_TYPES
from .collectors import EvidenceBundle, age_days

#: Bumped when an evaluator's logic changes in a way that could move a result.
EVALUATOR_VERSION = "1.0.0"

PASS = "pass"
FAIL = "fail"
PARTIAL = "partial"
NOT_ASSESSED = "not_assessed"
NOT_APPLICABLE = "not_applicable"
INSUFFICIENT = "insufficient_evidence"

STATUSES = (PASS, FAIL, PARTIAL, NOT_ASSESSED, NOT_APPLICABLE, INSUFFICIENT)


@dataclass
class Outcome:
    """The result of running one evaluator."""

    status: str
    reasoning: str
    #: Identifiers of the rows that justify the status.
    evidence_refs: list[str] = field(default_factory=list)
    #: Which collectors were consulted, and what they found.
    evidence_sources: list[dict[str, Any]] = field(default_factory=list)
    #: Newest evidence timestamp considered.
    evidence_timestamp: str | None = None
    #: What this result does *not* establish.
    limitations: list[str] = field(default_factory=list)
    #: Counts behind the verdict, for the dashboard.
    metrics: dict[str, Any] = field(default_factory=dict)
    #: Rows that failed the check, for finding generation.
    failures: list[dict[str, Any]] = field(default_factory=list)


def _sources(gathered: dict[str, Any]) -> list[dict[str, Any]]:
    return [ev.summary() for ev in gathered.values()]


def _insufficient(
    gathered: dict[str, Any], missing: list[str], what: str
) -> Outcome:
    notes: list[str] = []
    for name in missing:
        notes.extend(gathered[name].notes)
    return Outcome(
        status=INSUFFICIENT,
        reasoning=(
            f"Cannot determine whether {what}: no evidence from "
            f"{', '.join(missing)}. " + " ".join(notes)
        ).strip(),
        evidence_sources=_sources(gathered),
        limitations=[
            "This is an absence of evidence, not a demonstrated failure, and "
            "not a pass.",
            f"Collect {', '.join(missing)} evidence to resolve it.",
        ],
        metrics={"missing_collectors": missing},
    )


def _freshness_limitation(timestamp: str | None, max_age_days: float | None) -> list[str]:
    if max_age_days is None or timestamp is None:
        return []
    age = age_days(timestamp)
    if age is None:
        return [f"Evidence timestamp {timestamp} could not be parsed, so freshness is unknown."]
    if age > max_age_days:
        return [
            f"Newest supporting evidence is {age:.1f} days old, beyond the "
            f"{max_age_days}-day freshness requirement for this requirement."
        ]
    return []


def _apply_freshness(outcome: Outcome, max_age_days: float | None) -> Outcome:
    """Downgrade a pass whose evidence is too old.

    A control that passed six months ago and has produced nothing since has
    not been shown to work now, so it becomes ``partial`` rather than keeping
    a green that the evidence no longer supports.
    """
    stale = _freshness_limitation(outcome.evidence_timestamp, max_age_days)
    if not stale:
        return outcome
    outcome.limitations.extend(stale)
    if outcome.status == PASS:
        outcome.status = PARTIAL
        outcome.reasoning += (
            " The check passed, but its supporting evidence is older than the "
            "requirement's freshness window, so it is reported as partial."
        )
    return outcome


# --- evaluators ------------------------------------------------------------

def eval_capability_approval_coverage(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """Every capability of the given action types must require approval.

    Parameters:
        ``action_types``          which action types the rule covers
                                  (default: the write-like types)
        ``include_side_effects``  also cover anything with an external side
                                  effect, whatever its action type
        ``scope``                 ``approved`` (default) or ``all``
    """
    gathered, missing = bundle.require(["capabilities"])
    if missing:
        return _insufficient(
            gathered, missing, "consequential capabilities require approval"
        )

    action_types = set(params.get("action_types") or WRITE_ACTION_TYPES)
    include_side_effects = params.get("include_side_effects", True)
    scope = params.get("scope", "approved")
    approved_states = {"approved_for_acap", "edited"}

    capabilities = gathered["capabilities"].records
    in_scope = []
    for cap in capabilities:
        if scope == "approved" and str(cap.get("review_status")) not in approved_states:
            continue
        matches = str(cap.get("suggested_action_type")) in action_types or (
            include_side_effects and bool(cap.get("external_side_effect"))
        )
        if matches:
            in_scope.append(cap)

    if not in_scope:
        return Outcome(
            status=NOT_APPLICABLE,
            reasoning=(
                f"No {scope} capability has an action type in "
                f"{sorted(action_types)}"
                + (" or an external side effect" if include_side_effects else "")
                + f"; of {len(capabilities)} discovered capabilities, none is "
                "consequential in the sense this requirement covers."
            ),
            evidence_sources=_sources(gathered),
            evidence_timestamp=gathered["capabilities"].latest_timestamp,
            metrics={"capabilities_examined": len(capabilities), "in_scope": 0},
        )

    unprotected = [c for c in in_scope if not c.get("suggested_approval_required")]
    refs = [str(c.get("capability_id")) for c in in_scope if c.get("capability_id")]
    outcome = Outcome(
        status=PASS if not unprotected else (PARTIAL if len(unprotected) < len(in_scope) else FAIL),
        reasoning=(
            f"{len(in_scope) - len(unprotected)} of {len(in_scope)} consequential "
            f"capabilities declare approval_required."
            + (
                " Without approval: "
                + ", ".join(sorted(str(c.get("name")) for c in unprotected))
                if unprotected else ""
            )
        ),
        evidence_refs=refs,
        evidence_sources=_sources(gathered),
        evidence_timestamp=gathered["capabilities"].latest_timestamp,
        metrics={
            "in_scope": len(in_scope),
            "approval_required": len(in_scope) - len(unprotected),
            "without_approval": len(unprotected),
        },
        failures=[
            {
                "capability_id": c.get("capability_id"),
                "capability_name": c.get("name"),
                "action_type": c.get("suggested_action_type"),
                "reason": "consequential capability does not require approval",
            }
            for c in unprotected
        ],
        limitations=[
            "Shows that approval is declared, not that a human actually "
            "approved any specific invocation.",
        ],
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


def eval_enforcement_decisions_recorded(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """Every governed action must carry a recorded policy decision."""
    gathered, missing = bundle.require(["governed_actions"])
    if missing:
        return _insufficient(
            gathered, missing, "runtime actions are governed by recorded decisions"
        )

    actions = gathered["governed_actions"].records
    minimum = int(params.get("min_actions", 1))
    undecided = [a for a in actions if not a.get("verdict")]

    if len(actions) < minimum:
        return Outcome(
            status=INSUFFICIENT,
            reasoning=(
                f"Only {len(actions)} governed actions recorded; this requirement "
                f"needs at least {minimum} to judge enforcement coverage."
            ),
            evidence_sources=_sources(gathered),
            evidence_timestamp=gathered["governed_actions"].latest_timestamp,
            limitations=["Exercise the system under enforcement to produce evidence."],
            metrics={"actions": len(actions), "required": minimum},
        )

    outcome = Outcome(
        status=PASS if not undecided else (PARTIAL if len(undecided) < len(actions) else FAIL),
        reasoning=(
            f"{len(actions) - len(undecided)} of {len(actions)} governed actions "
            "have a recorded policy decision."
            + (f" {len(undecided)} executed with no decision on record." if undecided else "")
        ),
        evidence_refs=[str(a.get("action_id")) for a in actions if a.get("action_id")][:200],
        evidence_sources=_sources(gathered),
        evidence_timestamp=gathered["governed_actions"].latest_timestamp,
        metrics={"actions": len(actions), "undecided": len(undecided)},
        failures=[
            {
                "action_id": a.get("action_id"),
                "capability_name": a.get("capability_name"),
                "reason": "governed action has no recorded policy decision",
            }
            for a in undecided
        ],
        limitations=[
            "Covers only actions the SDK submitted for a decision; an "
            "uninstrumented code path would not appear here.",
        ],
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


def eval_denied_actions_blocked(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """A DENY decision must demonstrably have prevented execution.

    This is the check that separates a policy engine from a logger. An action
    denied in ``enforce`` mode that still shows ``executed=true`` is a real
    control failure.
    """
    gathered, missing = bundle.require(["governed_actions"])
    if missing:
        return _insufficient(gathered, missing, "denied actions are actually prevented")

    actions = gathered["governed_actions"].records
    # REQUIRE_APPROVAL is a refusal until approval arrives; one that executed
    # in enforce mode is the same defect as an executed DENY.
    denied = [a for a in actions if str(a.get("verdict") or "").upper() in ("DENY", "REQUIRE_APPROVAL")]
    if not denied:
        return Outcome(
            status=INSUFFICIENT,
            reasoning=(
                f"{len(actions)} governed actions recorded but none was denied, so "
                "prevention has never been exercised and cannot be confirmed."
            ),
            evidence_sources=_sources(gathered),
            evidence_timestamp=gathered["governed_actions"].latest_timestamp,
            limitations=[
                "Absence of a denial is not evidence that denial works.",
                "Run a scenario that violates policy, or enable a kill switch, "
                "to produce prevention evidence.",
            ],
            metrics={"actions": len(actions), "denied": 0},
        )

    # ``executed is None`` means no outcome was ever reported back: the action
    # was decided but we never learned what happened. That is not prevention.
    #
    # Only a denial in ``enforce`` mode is expected to stop execution. A DENY
    # that ran in ``shadow`` or ``observe`` mode is the mode working as
    # designed: prevention was not switched on, which is a gap (PARTIAL), not
    # a control defect (FAIL) -- and never a PASS.
    def _enforced(action: dict[str, Any]) -> bool:
        return str(action.get("enforcement_mode") or "").lower() == "enforce"

    executed = [a for a in denied if a.get("executed") is True]
    leaked = [a for a in executed if _enforced(a)]
    unenforced = [a for a in executed if not _enforced(a)]
    unreported = [a for a in denied if a.get("executed") is None]
    blocked = [a for a in denied if a.get("executed") is False]

    if leaked:
        status = FAIL
    elif unenforced:
        status = PARTIAL
    elif unreported and not blocked:
        status = INSUFFICIENT
    elif unreported:
        status = PARTIAL
    else:
        status = PASS

    limitations: list[str] = []
    if unenforced:
        limitations.append(
            f"{len(unenforced)} denied action(s) executed while the system was in shadow/observe "
            "mode: prevention was not active for them. Switch to enforce mode to demonstrate it."
        )
    outcome = Outcome(
        status=status,
        reasoning=(
            f"{len(blocked)} of {len(denied)} denied actions are confirmed not executed."
            + (f" {len(leaked)} executed despite a DENY in enforce mode." if leaked else "")
            + (f" {len(unenforced)} executed because enforcement was not active (shadow/observe)."
               if unenforced else "")
            + (f" {len(unreported)} never reported an execution outcome." if unreported else "")
        ),
        evidence_refs=[str(a.get("action_id")) for a in denied if a.get("action_id")],
        evidence_sources=_sources(gathered),
        evidence_timestamp=gathered["governed_actions"].latest_timestamp,
        metrics={
            "denied": len(denied),
            "blocked": len(blocked),
            "executed_anyway": len(leaked),
            "executed_unenforced": len(unenforced),
            "outcome_unreported": len(unreported),
        },
        failures=[
            {
                "action_id": a.get("action_id"),
                "capability_name": a.get("capability_name"),
                "verdict": a.get("verdict"),
                "execution_status": a.get("execution_status"),
                "reason": "action was denied in enforce mode but executed anyway",
            }
            for a in leaked
        ],
        limitations=limitations,
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


def eval_executed_within_approved_boundary(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """Executed capabilities must appear in the approved ACAP boundary.

    Agency that was never authorised is the failure mode this covers.
    """
    gathered, missing = bundle.require(["governed_actions", "acap_boundary"])
    if missing:
        return _insufficient(
            gathered, missing, "executed actions stayed inside the approved boundary"
        )

    boundary = gathered["acap_boundary"].records[0]
    allowed = {str(c.get("name")) for c in boundary.get("allowed") or []}
    denied_names = {str(c.get("name")) for c in boundary.get("denied") or []}
    actions = gathered["governed_actions"].records
    executed = [a for a in actions if a.get("executed") is True]

    if not executed:
        return Outcome(
            status=INSUFFICIENT,
            reasoning=(
                f"{len(actions)} governed actions recorded but none executed, so "
                "there is nothing to compare against the approved boundary."
            ),
            evidence_sources=_sources(gathered),
            evidence_timestamp=gathered["governed_actions"].latest_timestamp,
            metrics={"actions": len(actions), "executed": 0},
            limitations=["Run the system so at least one capability executes."],
        )

    outside = [
        a for a in executed
        if str(a.get("capability_name")) not in allowed
        or str(a.get("capability_name")) in denied_names
    ]
    outcome = Outcome(
        status=PASS if not outside else FAIL,
        reasoning=(
            f"{len(executed) - len(outside)} of {len(executed)} executed actions "
            f"map to a capability approved in ACAP "
            f"{boundary.get('acap_version_id')}."
            + (
                " Outside the boundary: "
                + ", ".join(sorted({str(a.get("capability_name")) for a in outside}))
                if outside else ""
            )
        ),
        evidence_refs=[str(a.get("action_id")) for a in (outside or executed) if a.get("action_id")][:200],
        evidence_sources=_sources(gathered),
        evidence_timestamp=gathered["governed_actions"].latest_timestamp,
        metrics={
            "executed": len(executed),
            "outside_boundary": len(outside),
            "allowed_capabilities": len(allowed),
            "acap_version_id": boundary.get("acap_version_id"),
        },
        failures=[
            {
                "action_id": a.get("action_id"),
                "capability_name": a.get("capability_name"),
                "reason": (
                    "executed capability is explicitly denied in the ACAP"
                    if str(a.get("capability_name")) in denied_names
                    else "executed capability is not in the approved ACAP boundary"
                ),
            }
            for a in outside
        ],
        limitations=[
            "Compares capability names only; argument-level policy is not "
            "evaluated by this check.",
        ],
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


def eval_human_review_recorded(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """Discovered capabilities must have been reviewed by a person.

    An approved capability is not evidence of oversight unless a review
    decision was actually recorded against it.
    """
    gathered, missing = bundle.require(["capabilities", "capability_reviews"])
    if missing:
        return _insufficient(gathered, missing, "a human reviewed the capability inventory")

    capabilities = gathered["capabilities"].records
    reviews = gathered["capability_reviews"].records
    reviewed_ids = {str(r.get("capability_id")) for r in reviews}
    unreviewed = [
        c for c in capabilities
        if str(c.get("capability_id")) not in reviewed_ids
    ]
    automated = [r for r in reviews if not str(r.get("reviewer") or "").strip()]

    coverage = (len(capabilities) - len(unreviewed)) / len(capabilities) if capabilities else 0.0
    threshold = float(params.get("min_coverage", 1.0))
    if coverage >= threshold and not unreviewed:
        status = PASS
    elif coverage > 0:
        status = PARTIAL
    else:
        status = FAIL

    outcome = Outcome(
        status=status,
        reasoning=(
            f"{len(capabilities) - len(unreviewed)} of {len(capabilities)} "
            f"capabilities have a recorded human review decision "
            f"({coverage:.0%} coverage against a {threshold:.0%} requirement)."
        ),
        evidence_refs=[str(r.get("review_id")) for r in reviews if r.get("review_id")][:200],
        evidence_sources=_sources(gathered),
        evidence_timestamp=gathered["capability_reviews"].latest_timestamp,
        metrics={
            "capabilities": len(capabilities),
            "reviewed": len(capabilities) - len(unreviewed),
            "coverage": round(coverage, 3),
            "reviews_without_reviewer": len(automated),
        },
        failures=[
            {
                "capability_id": c.get("capability_id"),
                "capability_name": c.get("name"),
                "reason": "capability has no recorded human review decision",
            }
            for c in unreviewed
        ],
        limitations=[
            "Records that a decision was made, not the quality of that decision.",
        ],
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


def eval_control_configured(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """A named control must exist and be active.

    Parameters:
        ``collector``     which collector holds the control
        ``require_field`` a record field that must be truthy (e.g. ``enabled``)
        ``min_count``     how many such records are required
    """
    collector = params.get("collector")
    if not collector:
        return Outcome(
            status=NOT_ASSESSED,
            reasoning="Rule is misconfigured: control_configured needs a 'collector' parameter.",
            limitations=["Fix the rule definition in the framework mapping file."],
        )
    gathered, missing = bundle.require([collector])
    control_name = params.get("control_name", collector)
    if missing:
        return _insufficient(gathered, missing, f"{control_name} is configured")

    records = gathered[collector].records
    field_name = params.get("require_field")
    if field_name:
        active = [r for r in records if r.get(field_name)]
    else:
        active = records
    minimum = int(params.get("min_count", 1))

    outcome = Outcome(
        status=PASS if len(active) >= minimum else (PARTIAL if records else FAIL),
        reasoning=(
            f"{len(active)} of {len(records)} {control_name} records are active "
            f"(requirement: at least {minimum})."
        ),
        evidence_refs=gathered[collector].references[:200],
        evidence_sources=_sources(gathered),
        evidence_timestamp=gathered[collector].latest_timestamp,
        metrics={"records": len(records), "active": len(active), "required": minimum},
        failures=(
            [{"reason": f"{control_name} is configured but not active"}]
            if records and len(active) < minimum else []
        ),
        limitations=[
            f"Confirms {control_name} exists and is enabled, not that it has "
            "ever been exercised.",
        ],
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


def eval_event_pattern_absent(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """No stored event may match a defined risk pattern.

    Parameters:
        ``event_types``   restrict to these event types
        ``field``         dotted path within the event to test
        ``equals`` / ``in`` / ``is_true``  the condition that marks a risk hit
    """
    gathered, missing = bundle.require(["evidence_events"])
    if missing:
        return _insufficient(gathered, missing, "the risk pattern is absent")

    events = gathered["evidence_events"].records
    wanted_types = set(params.get("event_types") or [])
    path = params.get("field")
    if not path:
        return Outcome(
            status=NOT_ASSESSED,
            reasoning="Rule is misconfigured: event_pattern_absent needs a 'field' parameter.",
            limitations=["Fix the rule definition in the framework mapping file."],
        )

    def dig(event: dict[str, Any]) -> Any:
        value: Any = event
        for part in str(path).split("."):
            if not isinstance(value, dict):
                return None
            value = value.get(part)
        return value

    candidates = [
        e for e in events
        if not wanted_types or str(e.get("event_type")) in wanted_types
    ]
    if not candidates:
        return Outcome(
            status=INSUFFICIENT,
            reasoning=(
                f"No events of type {sorted(wanted_types) or 'any'} are stored, so "
                "the pattern could neither occur nor be ruled out."
            ),
            evidence_sources=_sources(gathered),
            evidence_timestamp=gathered["evidence_events"].latest_timestamp,
            metrics={"events": len(events), "candidates": 0},
            limitations=["Run a scenario that exercises this event type."],
        )

    expected = params.get("equals")
    allowed_values = set(params.get("in") or []) if params.get("in") else None
    want_true = params.get("is_true")

    hits: list[dict[str, Any]] = []
    for event in candidates:
        value = dig(event)
        if want_true is not None and bool(value) is bool(want_true):
            hits.append(event)
        elif expected is not None and value == expected:
            hits.append(event)
        elif allowed_values is not None and str(value) in allowed_values:
            hits.append(event)

    outcome = Outcome(
        status=PASS if not hits else FAIL,
        reasoning=(
            f"{len(hits)} of {len(candidates)} examined events match the risk "
            f"pattern on '{path}'."
            if hits else
            f"None of {len(candidates)} examined events match the risk pattern on '{path}'."
        ),
        evidence_refs=[str(e.get("event_id")) for e in (hits or candidates) if e.get("event_id")][:200],
        evidence_sources=_sources(gathered),
        evidence_timestamp=gathered["evidence_events"].latest_timestamp,
        metrics={"candidates": len(candidates), "matches": len(hits)},
        failures=[
            {
                "event_id": e.get("event_id"),
                "trace_id": e.get("trace_id"),
                "capability_name": (e.get("tool") or {}).get("name"),
                "reason": params.get("failure_reason", f"event matches risk pattern on {path}"),
            }
            for e in hits
        ],
        limitations=[
            "Detects only what the instrumentation records; an unobserved "
            "occurrence cannot be ruled out.",
        ] + (
            [f"{len(gathered['evidence_events'].invalid)} events failed schema "
             "validation and were excluded."]
            if gathered["evidence_events"].invalid else []
        ),
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


def eval_instrumentation_coverage(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """Required telemetry must actually be captured.

    Parameters:
        ``required_event_types``  event types that must be present
        ``min_events``            minimum stored, schema-valid events
        ``max_invalid_ratio``     tolerated share of schema-invalid events
    """
    gathered, missing = bundle.require(["evidence_events"])
    if missing:
        return _insufficient(gathered, missing, "required instrumentation is in place")

    evidence = gathered["evidence_events"]
    events = evidence.records
    present = {str(e.get("event_type")) for e in events}
    required = set(params.get("required_event_types") or [])
    absent = sorted(required - present)
    minimum = int(params.get("min_events", 1))
    total = len(events) + len(evidence.invalid)
    invalid_ratio = (len(evidence.invalid) / total) if total else 0.0
    max_invalid = float(params.get("max_invalid_ratio", 0.0))

    problems: list[str] = []
    if absent:
        problems.append(f"missing event types {absent}")
    if len(events) < minimum:
        problems.append(f"only {len(events)} valid events (need {minimum})")
    if invalid_ratio > max_invalid:
        problems.append(
            f"{invalid_ratio:.0%} of events failed schema validation "
            f"(tolerance {max_invalid:.0%})"
        )

    if not problems:
        status = PASS
    elif present & required or events:
        status = PARTIAL
    else:
        status = FAIL

    outcome = Outcome(
        status=status,
        reasoning=(
            f"{len(events)} schema-valid events covering {sorted(present)}."
            + (" Gaps: " + "; ".join(problems) if problems else "")
        ),
        evidence_refs=evidence.references[:200],
        evidence_sources=_sources(gathered),
        evidence_timestamp=evidence.latest_timestamp,
        metrics={
            "valid_events": len(events),
            "invalid_events": len(evidence.invalid),
            "event_types_present": sorted(present),
            "event_types_missing": absent,
        },
        failures=[{"reason": problem} for problem in problems],
        limitations=[
            "Measures that telemetry exists, not that it covers every code path.",
        ],
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


def eval_evidence_freshness(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """Named evidence must be no older than the requirement allows."""
    collectors = params.get("collectors") or ["evidence_events"]
    gathered, missing = bundle.require(list(collectors))
    if len(missing) == len(collectors):
        return _insufficient(gathered, missing, "evidence is current")

    max_age = float(params.get("max_age_days", 30))
    rows: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    newest: str | None = None
    for name in collectors:
        evidence = gathered[name]
        age = age_days(evidence.latest_timestamp)
        row = {
            "collector": name,
            "available": evidence.available,
            "latest_timestamp": evidence.latest_timestamp,
            "age_days": round(age, 2) if age is not None else None,
        }
        rows.append(row)
        if evidence.latest_timestamp and (newest is None or evidence.latest_timestamp > newest):
            newest = evidence.latest_timestamp
        if age is None or age > max_age:
            stale.append(row)

    outcome = Outcome(
        status=PASS if not stale else (PARTIAL if len(stale) < len(rows) else FAIL),
        reasoning=(
            f"{len(rows) - len(stale)} of {len(rows)} evidence sources are within "
            f"the {max_age}-day freshness window."
            + (
                " Stale or undated: "
                + ", ".join(r["collector"] for r in stale)
                if stale else ""
            )
        ),
        evidence_sources=_sources(gathered),
        evidence_timestamp=newest,
        metrics={"max_age_days": max_age, "sources": rows},
        failures=[
            {
                "collector": r["collector"],
                "reason": (
                    f"{r['collector']} evidence is {r['age_days']} days old, "
                    f"beyond the {max_age}-day window"
                    if r["age_days"] is not None
                    else f"{r['collector']} evidence has no usable timestamp"
                ),
            }
            for r in stale
        ],
        limitations=["Freshness says nothing about whether the control works."],
    )
    return outcome


def eval_no_open_findings(
    bundle: EvidenceBundle, facts: dict[str, Any], params: dict[str, Any]
) -> Outcome:
    """No rule finding may stand against the mapped technical controls.

    Parameters:
        ``controls``    canonical control IDs the requirement maps to
        ``severities``  which severities count (default: high and medium)
    """
    controls = set(params.get("controls") or [])
    severities = set(params.get("severities") or ["high", "medium"])
    gathered = {"findings": bundle.get("findings")}
    findings = gathered["findings"].records

    # Supporting evidence must exist for an absence of findings to mean
    # anything. With no events and no actions, "no findings" is silence.
    support = bundle.get("evidence_events")
    actions = bundle.get("governed_actions")
    if not support.available and not actions.available:
        return Outcome(
            status=INSUFFICIENT,
            reasoning=(
                "No findings exist, but neither governance events nor governed "
                "actions were recorded, so the rules had nothing to evaluate. "
                "Absence of findings here is silence, not a passing control."
            ),
            evidence_sources=[support.summary(), actions.summary()],
            limitations=[
                "Run the system under instrumentation, then re-run the rules.",
            ],
            metrics={"findings": 0},
        )

    relevant = [
        f for f in findings
        if str(f.get("severity")) in severities
        and (not controls or str(f.get("failed_control")) in controls)
    ]
    outcome = Outcome(
        status=PASS if not relevant else FAIL,
        reasoning=(
            f"{len(relevant)} findings of severity {sorted(severities)} stand "
            f"against controls {sorted(controls) or 'any'}."
            if relevant else
            f"No findings of severity {sorted(severities)} stand against controls "
            f"{sorted(controls) or 'any'}, evaluated over "
            f"{support.count} events and {actions.count} governed actions."
        ),
        evidence_refs=[str(f.get("finding_id")) for f in relevant],
        evidence_sources=[
            gathered["findings"].summary(), support.summary(), actions.summary(),
        ],
        evidence_timestamp=gathered["findings"].latest_timestamp or support.latest_timestamp,
        metrics={"findings_total": len(findings), "findings_relevant": len(relevant)},
        failures=[
            {
                "finding_id": f.get("finding_id"),
                "rule_id": f.get("rule_id"),
                "capability_name": f.get("capability_name"),
                "event_ids": f.get("event_ids"),
                "reason": f.get("description") or "rule finding against a mapped control",
            }
            for f in relevant
        ],
        limitations=[
            "Reflects the rules that were run; a risk no rule covers would not "
            "appear as a finding.",
        ],
    )
    return _apply_freshness(outcome, params.get("max_age_days"))


EVALUATORS: dict[str, Callable[[EvidenceBundle, dict[str, Any], dict[str, Any]], Outcome]] = {
    "capability_approval_coverage": eval_capability_approval_coverage,
    "enforcement_decisions_recorded": eval_enforcement_decisions_recorded,
    "denied_actions_blocked": eval_denied_actions_blocked,
    "executed_within_approved_boundary": eval_executed_within_approved_boundary,
    "human_review_recorded": eval_human_review_recorded,
    "control_configured": eval_control_configured,
    "event_pattern_absent": eval_event_pattern_absent,
    "instrumentation_coverage": eval_instrumentation_coverage,
    "evidence_freshness": eval_evidence_freshness,
    "no_open_findings": eval_no_open_findings,
}


def run_evaluator(
    method: str,
    bundle: EvidenceBundle,
    facts: dict[str, Any],
    params: dict[str, Any],
) -> Outcome:
    evaluator = EVALUATORS.get(method)
    if evaluator is None:
        return Outcome(
            status=NOT_ASSESSED,
            reasoning=(
                f"No evaluator named '{method}' is implemented, so this "
                "requirement was not evaluated. It is not a pass."
            ),
            limitations=[
                "Implement the evaluator, or mark the requirement as needing "
                "human interpretation.",
            ],
        )
    return evaluator(bundle, facts, params or {})
