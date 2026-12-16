"""Evidence-driven requirement assessment.

``collectors``  query this system's database and say plainly when they found
                nothing;
``evaluators``  generic, parameterised checks that never pass on absent
                evidence;
``mappings``    Agent7's interpretation of a published requirement, versioned
                and kept apart from the publisher's text;
``engine``      runs requirement -> applicability -> control -> evidence ->
                status;
``findings``    deduplicates failures into evidence-linked findings.
"""
from __future__ import annotations

from .collectors import COLLECTORS, Evidence, EvidenceBundle, build_system_facts
from .engine import ENGINE_VERSION, assess_system, evaluate_requirement, summarize_frameworks
from .evaluators import (
    EVALUATORS,
    EVALUATOR_VERSION,
    FAIL,
    INSUFFICIENT,
    NOT_APPLICABLE,
    NOT_ASSESSED,
    PARTIAL,
    PASS,
    STATUSES,
    Outcome,
    run_evaluator,
)
from .findings import RULE_ID, RULE_VERSION, findings_from_results
from .mappings import (
    MappingSet,
    RequirementMapping,
    clear_cache,
    controls_for_requirement,
    load_mappings,
    requirements_for_control,
)

__all__ = [
    "COLLECTORS",
    "ENGINE_VERSION",
    "EVALUATORS",
    "EVALUATOR_VERSION",
    "FAIL",
    "INSUFFICIENT",
    "NOT_APPLICABLE",
    "NOT_ASSESSED",
    "PARTIAL",
    "PASS",
    "RULE_ID",
    "RULE_VERSION",
    "STATUSES",
    "Evidence",
    "EvidenceBundle",
    "MappingSet",
    "Outcome",
    "RequirementMapping",
    "assess_system",
    "build_system_facts",
    "clear_cache",
    "controls_for_requirement",
    "evaluate_requirement",
    "findings_from_results",
    "load_mappings",
    "requirements_for_control",
    "run_evaluator",
    "summarize_frameworks",
]
