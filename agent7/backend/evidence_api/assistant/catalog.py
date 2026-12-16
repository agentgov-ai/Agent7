"""The Copilot's capability catalogue.

Declared as data rather than discovered by a scanner, because the Copilot is
part of this codebase: we know exactly what it can do. The shape deliberately
matches what the capability scanner emits for any other governed application,
so the Copilot registers through the same path, is reviewed through the same
ACAP, and is enforced by the same engine.

Read capabilities are approved and need no approval to run. Write capabilities
are approved *and* approval-gated, so the Copilot can propose a change but a
person commits it. That asymmetry is the whole point: an assistant that can
silently mutate the governance record is a liability, not a feature.
"""
from __future__ import annotations

from typing import Any

#: The Copilot runs as its own governed system, so its activity appears in
#: Governed Actions next to every other agent the platform watches.
COPILOT_SYSTEM_ID = "agent7-copilot"
COPILOT_AGENT_ID = "agent7-copilot/assistant"

READ = "read"
WRITE = "write"


class Tool:
    """One thing the Copilot can do, and the governance facts about it."""

    def __init__(
        self,
        name: str,
        *,
        kind: str,
        summary: str,
        action_type: str,
        approval_required: bool,
        external_side_effect: bool = False,
        data_classes: tuple[str, ...] = (),
        parameters: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self.kind = kind
        self.summary = summary
        self.action_type = action_type
        self.approval_required = approval_required
        self.external_side_effect = external_side_effect
        self.data_classes = list(data_classes)
        self.parameters = parameters or {}

    @property
    def capability_id(self) -> str:
        return f"cap-copilot-{self.name.replace('_', '-')}"

    def as_capability(self) -> dict[str, Any]:
        """Shaped like a scanner candidate, so discovery ingest accepts it."""
        return {
            "capability_id": self.capability_id,
            "name": self.name,
            "module_path": "agent7.backend.evidence_api.assistant.tools",
            "suggested_action_type": self.action_type,
            "suggested_data_classes": self.data_classes,
            "suggested_approval_required": self.approval_required,
            "external_side_effect": self.external_side_effect,
            "risk": "medium" if self.kind == WRITE else "low",
            "confidence": 1.0,
            "confidence_source": "declared_in_source",
            # Approved on registration: these are our own functions, reviewed
            # here in code. A human can still reject one in the dashboard, and
            # the enforcement engine will honour that immediately.
            "review_status": "approved_for_acap",
            "source": "declared_catalog",
        }

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "summary": self.summary,
            "action_type": self.action_type,
            "approval_required": self.approval_required,
            "parameters": self.parameters,
        }


TOOLS: dict[str, Tool] = {}


def _register(tool: Tool) -> Tool:
    TOOLS[tool.name] = tool
    return tool


# --- read capabilities -----------------------------------------------------

_register(Tool(
    "get_system_overview",
    kind=READ,
    summary="Compliance posture for a system: framework summaries, counts, "
            "open findings and evidence coverage.",
    action_type="read",
    approval_required=False,
    parameters={"system_id": "the system to summarise"},
))

_register(Tool(
    "explain_requirement",
    kind=READ,
    summary="Why one published requirement has the status it has, with its "
            "official wording, evidence, limitations and remediation.",
    action_type="read",
    approval_required=False,
    parameters={
        "system_id": "the system",
        "requirement_id": "publisher identifier, e.g. LLM03:2026 or Article 14",
    },
))

_register(Tool(
    "list_gaps",
    kind=READ,
    summary="What is blocking a better posture, worst first: failing controls, "
            "unreviewed source changes, missing evidence, unmapped requirements.",
    action_type="read",
    approval_required=False,
    parameters={"system_id": "the system"},
))

_register(Tool(
    "list_open_findings",
    kind=READ,
    summary="Open findings for a system with their evidence and remediation.",
    action_type="read",
    approval_required=False,
    parameters={"system_id": "the system"},
))

_register(Tool(
    "get_source_health",
    kind=READ,
    summary="Framework source freshness: active version, latest discovered, "
            "last checked, and anything stale, failed or awaiting review.",
    action_type="read",
    approval_required=False,
    parameters={},
))

_register(Tool(
    "list_recent_changes",
    kind=READ,
    summary="What publishers changed recently and which mappings that puts "
            "back in front of a human.",
    action_type="read",
    approval_required=False,
    parameters={"framework_id": "optional framework filter"},
))

_register(Tool(
    "search_requirements",
    kind=READ,
    summary="Find published requirements across frameworks by keyword.",
    action_type="read",
    approval_required=False,
    parameters={"query": "words to look for", "system_id": "optional system"},
))

_register(Tool(
    "explain_concept",
    kind=READ,
    summary="Explain an Agent7 concept -- ACAP, kill switch, enforcement mode, "
            "evidence status -- grounded in how this platform uses it.",
    action_type="read",
    approval_required=False,
    parameters={"topic": "the concept to explain"},
))

# --- write capabilities (approval-gated) -----------------------------------

_register(Tool(
    "run_assessment",
    kind=WRITE,
    summary="Re-evaluate a system against current requirements and evidence.",
    action_type="write",
    approval_required=True,
    parameters={"system_id": "the system to reassess"},
))

_register(Tool(
    "sync_framework_sources",
    kind=WRITE,
    summary="Check framework publishers for updates now.",
    action_type="external_api_call",
    approval_required=True,
    external_side_effect=True,
    parameters={"source_id": "optional single source"},
))

_register(Tool(
    "mark_change_reviewed",
    kind=WRITE,
    summary="Record that a person re-confirmed a mapping after a source change.",
    action_type="write",
    approval_required=True,
    parameters={"change_id": "the change to mark reviewed",
                "reviewed_by": "who reviewed it"},
))


def read_tools() -> list[Tool]:
    return [t for t in TOOLS.values() if t.kind == READ]


def write_tools() -> list[Tool]:
    return [t for t in TOOLS.values() if t.kind == WRITE]


def capabilities() -> list[dict[str, Any]]:
    return [tool.as_capability() for tool in TOOLS.values()]
