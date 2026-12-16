"""Agent7's interpretation layer: requirement -> technical control -> check.

Kept in ``agent7/control-library/framework-mappings/`` and loaded here, deliberately
separate from the retrieved source content. Three consequences follow from
that separation, and all three matter:

* re-syncing a publisher can never silently rewrite our interpretation;
* our interpretation can never be mistaken for the publisher's wording;
* a requirement whose mapping is still under human review can say so.

Many-to-many is native: one mapping lists several ``controls``, and several
mappings may name the same control.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[4]
MAPPINGS_DIR = REPO_ROOT / "agent7/control-library" / "framework-mappings"

#: ``reviewed`` -- a person confirmed the interpretation.
#: ``pending_review`` -- usable, but the result must say a human has not
#: confirmed that this check really satisfies the requirement.
#: ``not_required`` -- the mapping is mechanical (an ID-for-ID restatement).
REVIEW_STATUSES = ("reviewed", "pending_review", "not_required")

_OPERATORS = {
    "equals": lambda actual, expected: actual == expected,
    "not_equals": lambda actual, expected: actual != expected,
    "gt": lambda actual, expected: _num(actual) > _num(expected),
    "gte": lambda actual, expected: _num(actual) >= _num(expected),
    "lt": lambda actual, expected: _num(actual) < _num(expected),
    "lte": lambda actual, expected: _num(actual) <= _num(expected),
    "in": lambda actual, expected: actual in (expected or []),
    "not_in": lambda actual, expected: actual not in (expected or []),
    "contains_any": lambda actual, expected: bool(
        set(actual or []) & set(expected or [])
    ),
    "contains_all": lambda actual, expected: set(expected or []).issubset(
        set(actual or [])
    ),
    "is_true": lambda actual, expected: bool(actual) is bool(expected),
}


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("-inf")


@dataclass
class Condition:
    """One ``applies_when`` clause, evaluated against the system fact set."""

    fact: str
    operator: str
    value: Any
    description: str | None = None

    def evaluate(self, facts: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        actual = facts.get(self.fact)
        test = _OPERATORS.get(self.operator)
        if test is None:
            return False, {
                "fact": self.fact,
                "operator": self.operator,
                "expected": self.value,
                "actual": actual,
                "met": False,
                "error": f"unknown operator '{self.operator}'",
            }
        try:
            met = bool(test(actual, self.value))
        except TypeError:
            met = False
        return met, {
            "fact": self.fact,
            "operator": self.operator,
            "expected": self.value,
            "actual": actual,
            "met": met,
            "description": self.description,
        }


@dataclass
class RequirementMapping:
    """How Agent7 proposes to test one published requirement."""

    framework_id: str
    requirement_id: str
    controls: list[str] = field(default_factory=list)
    applies_when: list[Condition] = field(default_factory=list)
    #: ``all`` (default) or ``any``.
    applies_when_mode: str = "all"
    not_applicable_reason: str | None = None
    #: Facts that must be declared before applicability can be decided at all.
    #: Legal applicability turns on human determinations -- jurisdiction, role,
    #: intended use, risk classification -- that no telemetry can supply. When
    #: one is missing the requirement is ``not_assessed``, never
    #: ``not_applicable``: "nobody told us" and "the law does not apply" are
    #: different statements, and only a person can turn the first into the
    #: second.
    applicability_requires_facts: list[str] = field(default_factory=list)
    applicability_unknown_reason: str | None = None
    #: How much confidence the author has that this check really evidences
    #: the requirement. Travels onto every result.
    mapping_confidence: str = "medium"
    #: What this mapping cannot evidence and a person must supply.
    evidence_gap: str | None = None
    evaluation_method: str | None = None
    evaluation_params: dict[str, Any] = field(default_factory=dict)
    #: Which of ``controls`` the evaluation method actually tests. A
    #: requirement often rests on several controls while one automated check
    #: covers exactly one of them; attributing the failure to all of them
    #: would blame controls the check never looked at.
    tested_control: str | None = None
    required_evidence: list[str] = field(default_factory=list)
    evidence_max_age_days: float | None = None
    severity: str = "medium"
    remediation: str | None = None
    review_status: str = "pending_review"
    reviewed_by: str | None = None
    reviewed_at: str | None = None
    interpretation_note: str | None = None
    mapping_version: str = "0"

    @property
    def key(self) -> str:
        return f"{self.framework_id}#{self.requirement_id}"

    @property
    def failing_control(self) -> str | None:
        """The control a failure of this check should be recorded against."""
        if self.tested_control:
            return self.tested_control
        return self.controls[0] if self.controls else None

    @property
    def related_controls(self) -> list[str]:
        """Mapped controls this check does not itself test."""
        failing = self.failing_control
        return [c for c in self.controls if c != failing]

    def undeclared_facts(self, facts: dict[str, Any]) -> list[str]:
        """Required applicability facts this system has not declared."""
        missing: list[str] = []
        for name in self.applicability_requires_facts:
            value = facts.get(name)
            if value is None or value == "":
                missing.append(name)
        return missing

    def check_applicability(
        self, facts: dict[str, Any]
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Decide applicability and return the facts that decided it.

        With no conditions declared, a mapping applies. "We did not state a
        condition" is not a reason to skip a requirement.
        """
        if not self.applies_when:
            return True, []
        evaluated = [condition.evaluate(facts) for condition in self.applies_when]
        details = [detail for _, detail in evaluated]
        results = [met for met, _ in evaluated]
        if self.applies_when_mode == "any":
            return any(results), details
        return all(results), details


@dataclass
class MappingSet:
    """All mappings loaded for one framework, plus their provenance."""

    framework_id: str
    mapping_version: str
    source_file: str
    mappings: dict[str, RequirementMapping] = field(default_factory=dict)
    description: str | None = None


def _condition(entry: dict[str, Any]) -> Condition:
    for operator in _OPERATORS:
        if operator in entry:
            return Condition(
                fact=entry["fact"],
                operator=operator,
                value=entry[operator],
                description=entry.get("description"),
            )
    raise ValueError(
        f"applies_when entry for fact '{entry.get('fact')}' names no known "
        f"operator (one of {sorted(_OPERATORS)})"
    )


def load_mapping_file(path: Path) -> MappingSet:
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    framework_id = document["framework_id"]
    mapping_version = str(document.get("mapping_version", "0"))
    mapping_set = MappingSet(
        framework_id=framework_id,
        mapping_version=mapping_version,
        source_file=str(path.relative_to(REPO_ROOT)).replace("\\", "/"),
        description=(document.get("description") or "").strip() or None,
    )
    for entry in document.get("mappings") or []:
        evaluation = entry.get("evaluation") or {}
        conditions = [_condition(c) for c in (entry.get("applies_when") or [])]
        mapping = RequirementMapping(
            framework_id=framework_id,
            requirement_id=str(entry["requirement_id"]),
            controls=list(entry.get("controls") or []),
            applies_when=conditions,
            applies_when_mode=entry.get("applies_when_mode", "all"),
            not_applicable_reason=entry.get("not_applicable_reason"),
            applicability_requires_facts=list(
                entry.get("applicability_requires_facts") or []
            ),
            applicability_unknown_reason=(
                entry.get("applicability_unknown_reason") or ""
            ).strip() or None,
            mapping_confidence=entry.get("mapping_confidence", "medium"),
            evidence_gap=(entry.get("evidence_gap") or "").strip() or None,
            evaluation_method=evaluation.get("method"),
            evaluation_params=evaluation.get("params") or {},
            tested_control=evaluation.get("control"),
            required_evidence=list(entry.get("required_evidence") or []),
            evidence_max_age_days=entry.get("evidence_max_age_days"),
            severity=entry.get("severity", "medium"),
            remediation=(entry.get("remediation") or "").strip() or None,
            review_status=entry.get("review_status", "pending_review"),
            reviewed_by=entry.get("reviewed_by"),
            reviewed_at=entry.get("reviewed_at"),
            interpretation_note=(entry.get("interpretation_note") or "").strip() or None,
            mapping_version=mapping_version,
        )
        if mapping.evidence_max_age_days is not None:
            mapping.evaluation_params.setdefault(
                "max_age_days", mapping.evidence_max_age_days
            )
        mapping_set.mappings[mapping.requirement_id] = mapping
    return mapping_set


_cache: dict[str, dict[str, MappingSet]] = {}


def load_mappings(directory: Path | None = None) -> dict[str, MappingSet]:
    """Load every mapping file, keyed by framework ID."""
    resolved = directory or MAPPINGS_DIR
    cache_key = str(resolved)
    if cache_key in _cache:
        return _cache[cache_key]
    loaded: dict[str, MappingSet] = {}
    if resolved.exists():
        for path in sorted(resolved.glob("*.yaml")):
            try:
                mapping_set = load_mapping_file(path)
            except Exception:
                logger.warning("could not load framework mapping %s", path, exc_info=True)
                continue
            existing = loaded.get(mapping_set.framework_id)
            if existing:
                existing.mappings.update(mapping_set.mappings)
            else:
                loaded[mapping_set.framework_id] = mapping_set
    _cache[cache_key] = loaded
    return loaded


def clear_cache() -> None:
    _cache.clear()


def controls_for_requirement(
    framework_id: str, requirement_id: str, directory: Path | None = None
) -> list[str]:
    mapping_set = load_mappings(directory).get(framework_id)
    if not mapping_set:
        return []
    mapping = mapping_set.mappings.get(requirement_id)
    return list(mapping.controls) if mapping else []


def requirements_for_control(
    control_id: str, directory: Path | None = None
) -> list[dict[str, str]]:
    """Reverse index: which published requirements rest on this control.

    This is what lets a single failing control explain itself across every
    framework that depends on it, instead of being reported once per framework
    as if they were unrelated problems.
    """
    found: list[dict[str, str]] = []
    for framework_id, mapping_set in load_mappings(directory).items():
        for requirement_id, mapping in mapping_set.mappings.items():
            if control_id in mapping.controls:
                found.append({
                    "framework_id": framework_id,
                    "requirement_id": requirement_id,
                    "mapping_version": mapping_set.mapping_version,
                    "severity": mapping.severity,
                })
    return sorted(found, key=lambda f: (f["framework_id"], f["requirement_id"]))
