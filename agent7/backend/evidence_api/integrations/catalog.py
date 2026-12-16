"""What each integration type can and cannot do.

This table is the single source for the dashboard's capability claims. A view
that says an integration "enforces" or "sees tool arguments" must read it from
here, so the claim cannot drift from what the code actually implements.
"""
from __future__ import annotations

from typing import Any

SDK = "sdk"
OTEL_COLLECTOR = "otel_collector"
GATEWAY = "gateway"
CLOUD_GCP = "cloud_gcp"
CLOUD_AWS = "cloud_aws"

#: Types that can be created today. ``cloud_aws`` is documented but not built.
IMPLEMENTED_TYPES = (SDK, OTEL_COLLECTOR, GATEWAY, CLOUD_GCP)

#: Evidence classes. Each event carries exactly one, so a reader always knows
#: whether a statement was observed, decided, enforced or merely inferred.
EVIDENCE_OBSERVED = "observed"            # telemetry saw it start / happen
EVIDENCE_REPORTED_EXECUTED = "reported_executed"  # completion reported (app span or gateway access log)
EVIDENCE_EVALUATED = "evaluated"          # Agent7 issued a policy decision
EVIDENCE_ENFORCED = "enforced"            # a decision was applied at an enforcement point
EVIDENCE_CONFIG = "config_observation"    # cloud configuration, not an action
EVIDENCE_INFERRED = "inferred"            # a risk derived from other evidence
EVIDENCE_CLASSES = (
    EVIDENCE_OBSERVED,
    EVIDENCE_REPORTED_EXECUTED,
    EVIDENCE_EVALUATED,
    EVIDENCE_ENFORCED,
    EVIDENCE_CONFIG,
    EVIDENCE_INFERRED,
)

CATALOG: dict[str, dict[str, Any]] = {
    SDK: {
        "title": "Agent7 SDK",
        "persona": "Developer who can change one service's code",
        "mode": "observe_and_enforce_in_process",
        "can_observe": [
            "tool and capability calls (by function)",
            "model calls, prompt fingerprints, token usage",
            "argument hashes and sanitized summaries",
            "run hierarchy (trace / span / parent)",
        ],
        "can_enforce": ["in-process allow/deny before the function runs"],
        "cannot": [
            "govern code paths that are not instrumented",
            "prevent a process that bypasses the SDK",
        ],
        "permissions": ["Outbound HTTPS to Agent7", "One integration token"],
        "evidence_classes": [EVIDENCE_OBSERVED, EVIDENCE_REPORTED_EXECUTED, EVIDENCE_EVALUATED, EVIDENCE_ENFORCED],
        "latency": "One HTTP call per governed action (1 s timeout, local policy floor)",
    },
    OTEL_COLLECTOR: {
        "title": "OpenTelemetry Collector",
        "persona": "Service owner who can change deployment config, not source",
        "mode": "observe_only",
        "can_observe": [
            "GenAI execute_tool spans (tool name, outcome, duration)",
            "GenAI model spans (provider, model, token usage)",
            "agent identity when gen_ai.agent.* attributes are set",
        ],
        "can_enforce": [],
        "cannot": [
            "block anything -- telemetry arrives after the action",
            "see tools the application does not emit GenAI spans for",
            "prove which SQL or internal function ran from generic HTTP spans",
        ],
        "permissions": ["Outbound HTTPS from the collector to Agent7", "One integration token"],
        "evidence_classes": [EVIDENCE_OBSERVED, EVIDENCE_REPORTED_EXECUTED],
        "latency": "None on the request path (batched, asynchronous)",
        "semconv_note": "OpenTelemetry GenAI semantic conventions are at Development stability.",
    },
    GATEWAY: {
        "title": "Envoy gateway (ext_authz)",
        "persona": "Platform engineer who can route tool traffic through a proxy",
        "mode": "enforce",
        "can_observe": [
            "every HTTP tool request routed through the proxy (method, path, agent header)",
            "request body up to the configured byte limit (hashed, never stored)",
            "outcome of each request from Envoy's own access log (blocked / forwarded)",
        ],
        "can_enforce": [
            "deny a tool request before it reaches the application (HTTP 403)",
            "fail closed when Agent7 is unreachable or the credential is revoked",
        ],
        "cannot": [
            "govern calls that do not pass through the proxy",
            "see what the application did internally -- Envoy's access log only confirms the request reached it",
        ],
        "permissions": [
            "Ability to place Envoy in front of the tool API",
            "Origin must not be reachable directly (localhost-only or internal ingress)",
            "One integration token",
        ],
        "evidence_classes": [EVIDENCE_EVALUATED, EVIDENCE_ENFORCED, EVIDENCE_REPORTED_EXECUTED],
        "latency": "One synchronous round trip per tool request (Envoy timeout configurable)",
    },
    CLOUD_GCP: {
        "title": "Google Cloud (read-only)",
        "persona": "Cloud administrator who can grant a read-only role",
        "mode": "inventory_only",
        "can_observe": [
            "Cloud Run services: ingress, invoker IAM, runtime service account, revision",
            "Admin Activity audit log entries for Cloud Run (who changed what, when)",
        ],
        "can_enforce": [],
        "cannot": [
            "see what an agent did -- configuration is not action evidence",
            "read Data Access audit logs (off by default; needs privateLogViewer)",
        ],
        "permissions": [
            "roles/run.viewer on the project",
            "roles/logging.viewer on the project",
            "No keys: uses the Agent7 service's own identity (or Workload Identity Federation)",
        ],
        "evidence_classes": [EVIDENCE_CONFIG, EVIDENCE_INFERRED],
        "latency": "Polling; minutes",
    },
    CLOUD_AWS: {
        "title": "AWS (design only -- not implemented)",
        "persona": "Cloud administrator",
        "mode": "not_implemented",
        "can_observe": [],
        "can_enforce": [],
        "cannot": ["anything yet -- see docs/cloud-integration/AWS_CONNECTOR_DESIGN.md"],
        "permissions": ["Cross-account read-only role with an Agent7-issued ExternalId"],
        "evidence_classes": [],
        "latency": "n/a",
    },
}


def describe(integration_type: str) -> dict[str, Any]:
    entry = CATALOG.get(integration_type)
    if entry is None:
        return {"title": integration_type, "mode": "unknown", "can_observe": [], "can_enforce": [],
                "cannot": [], "permissions": [], "evidence_classes": []}
    return {"integration_type": integration_type, **entry}


def can_enforce(integration_type: str) -> bool:
    return bool(CATALOG.get(integration_type, {}).get("can_enforce"))
