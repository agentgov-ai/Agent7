"""Setup instructions per integration type.

Each snippet is what a customer with *that* role's permissions can apply:
a service owner edits deployment config, a platform engineer places a proxy,
a cloud admin grants a read-only role. The token placeholder is filled only in
the one response that also reveals the token; afterwards it is never shown.
"""
from __future__ import annotations

from typing import Any

from . import catalog

TOKEN_PLACEHOLDER = "<paste the integration token shown once at creation>"


def _route_map_yaml(route_map: list[dict[str, Any]]) -> str:
    if not route_map:
        return "  # (no routes mapped yet -- add them in the Integrations tab)\n"
    return "".join(
        f"  - {r.get('method', 'POST')} {r.get('path')} -> {r.get('capability')}\n" for r in route_map
    )


def setup_steps(integration: dict[str, Any], agent7_url: str, token: str | None = None) -> dict[str, Any]:
    itype = integration["integration_type"]
    shown_token = token or TOKEN_PLACEHOLDER
    iid = integration["integration_id"]
    system_id = integration["system_id"]
    cfg = integration.get("config") or {}
    base = agent7_url.rstrip("/")
    host = base.split("://", 1)[-1].split("/", 1)[0]

    if itype == catalog.OTEL_COLLECTOR:
        snippet = f"""# otel-collector config excerpt -- no application code changes required.
# The app only needs OpenTelemetry enabled at deploy time, e.g. Python:
#   pip install opentelemetry-distro opentelemetry-exporter-otlp
#   opentelemetry-instrument uvicorn app:app   (OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318)
exporters:
  otlp_http/agent7:
    traces_endpoint: {base}/v1/traces
    logs_endpoint: {base}/v1/logs
    encoding: json
    compression: none
    headers:
      Authorization: "Bearer ${{env:AGENT7_TOKEN}}"
service:
  pipelines:
    traces: {{receivers: [otlp], processors: [memory_limiter, batch], exporters: [otlp_http/agent7]}}
    logs:   {{receivers: [otlp], processors: [memory_limiter, batch], exporters: [otlp_http/agent7]}}

# Collector environment:
AGENT7_TOKEN={shown_token}"""
        steps = [
            "Deploy the collector next to the service (sidecar, DaemonSet or gateway).",
            "Set AGENT7_TOKEN from a secret manager; never bake it into an image.",
            "Enable OpenTelemetry in the service via deployment config (auto-instrumentation).",
            "Click Validate: Agent7 waits for the first accepted span or log.",
        ]
    elif itype == catalog.GATEWAY:
        snippet = f"""# Envoy ext_authz filter -- the tool API itself is unchanged.
http_filters:
- name: envoy.filters.http.ext_authz
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.ext_authz.v3.ExtAuthz
    failure_mode_allow: false          # fail closed: Agent7 unreachable => 403
    with_request_body: {{max_request_bytes: 8192, allow_partial_message: false}}
    allowed_headers:
      patterns: [{{exact: x-agent-id}}, {{exact: x-request-id}}, {{exact: traceparent}}, {{exact: content-type}}]
    http_service:
      server_uri: {{uri: "{base}", cluster: agent7_authz, timeout: 3s}}
      path_prefix: /authz/envoy
      authorization_request:
        headers_to_add:
        - {{key: x-agent7-token, value: "{shown_token}"}}
      authorization_response:
        allowed_upstream_headers:
          patterns: [{{exact: x-agent7-decision-id}}]

# Agent7 cluster host: {host} (TLS, SNI={host}). See operations/gateway/envoy/ for a complete config.
# Route map (method + path -> approved capability) configured in Agent7:
{_route_map_yaml(cfg.get('route_map') or [])}"""
        steps = [
            "Make Envoy the only way to reach the API (localhost-only origin or internal ingress).",
            "Add the ext_authz filter above with failure_mode_allow: false.",
            "Map each API route to a capability in Agent7; unmapped routes are denied in enforce mode.",
            "Send one request through Envoy: the decision appears in Governed Actions.",
        ]
    elif itype == catalog.CLOUD_GCP:
        project = cfg.get("project_id") or "<PROJECT_ID>"
        sa = cfg.get("service_account") or "<agent7 service account email>"
        snippet = f"""# Read-only roles for the Agent7 service identity. No keys are created or shared.
gcloud projects add-iam-policy-binding {project} \\
  --member="serviceAccount:{sa}" --role="roles/run.viewer"
gcloud projects add-iam-policy-binding {project} \\
  --member="serviceAccount:{sa}" --role="roles/logging.viewer"
# Regions scanned: {', '.join(cfg.get('regions') or ['us-central1'])}"""
        steps = [
            "A cloud administrator grants the two read-only roles above.",
            "Agent7 runs as its own service account (workload identity) -- nothing to paste.",
            "Click Sync: Agent7 lists Cloud Run services and recent Admin Activity audit entries.",
            "Any permission that is missing is reported as a coverage gap, not silently skipped.",
        ]
    elif itype == catalog.SDK:
        snippet = f"""# Developer path: highest fidelity, needs a code change in one service.
pip install agent-governance-sdk
export GOVERNANCE_API_ENDPOINT={base}
export AGENT7_INTEGRATION_TOKEN={shown_token}
# governance.yaml: system_id: {system_id}"""
        steps = [
            "Install the SDK and add governance.yaml (system_id above).",
            "Call instrument_from_config() at startup.",
            "Run one governed action; it appears in Governed Actions.",
        ]
    else:
        snippet = "Not implemented. See docs/cloud-integration/AWS_CONNECTOR_DESIGN.md."
        steps = []

    return {
        "integration_id": iid,
        "integration_type": itype,
        "agent7_url": base,
        "permissions_required": catalog.describe(itype).get("permissions", []),
        "steps": steps,
        "snippet": snippet,
        "token_included": token is not None,
    }
