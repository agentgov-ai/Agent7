# Agent7 product

## How it works

1. **Discover.** The SDK scanner lists the capabilities in a codebase.
2. **Review.** A person approves, rejects or edits each capability. This produces the ACAP.
3. **Collect.** Evidence arrives from the SDK, OpenTelemetry, a gateway or a cloud connector.
4. **Evaluate.** Rules compare behaviour with the ACAP and create findings linked to evidence.
5. **Assess.** Findings are mapped to framework requirements through versioned mappings.
6. **Enforce.** In `enforce` mode, denied actions are stopped before they run.

## Features

| Feature | Notes |
|---|---|
| Evidence ingestion | `POST /evidence/events`; raw prompts, responses and arguments are not stored by default |
| Capability review and ACAP versions | `/discovery/upload`, `/systems/{id}/capabilities/...`, `/systems/{id}/acap/...` |
| Findings and evidence chain | `/findings`, `/findings/{id}/evidence-chain` |
| Runtime enforcement | `/actions/evaluate`; modes `observe`, `shadow`, `enforce`; approvals |
| Kill switches | `/systems/{id}/kill-switches` |
| Framework assessment | NIST AI RMF, OWASP LLM Top 10, EU AI Act; Markdown report export |
| Audit chain | `/audit/verify`, `/audit/export` |
| Integrations | Scoped, revocable tokens: SDK, OpenTelemetry (`/v1/traces`, observe only), Envoy ext_authz (`/authz/envoy/...`, can block), GCP read-only connector |
| LLM and MCP proxy | `/v1/chat/completions`, `/mcp`; tool approval, quotas and budgets |
| Assistant | `/assistant/ask`, governed by the same controls |

## Using it

1. Start the API (see the [root README](../README.md)) and open `/ui/`.
2. Scan your project and upload the result:
   ```bash
   agent-governance scan path/to/project -o governance-discovery.json
   agent-governance upload-discovery governance-discovery.json --api http://127.0.0.1:8077
   ```
3. Review the capabilities in the dashboard and generate the ACAP.
4. Instrument the app with the [SDK](sdk/README.md), or create an integration in the dashboard.
5. Run an assessment and review the findings.
6. Start in `observe`, check decisions in `shadow`, then switch to `enforce`.

The Envoy gateway needs your own Envoy deployment with `failure_mode_allow: false`, and the
protected service must not be reachable except through it.

## What the results mean

- Missing telemetry reports `insufficient_evidence` or `not_assessed`, never `pass`.
- A telemetry span is self-reported. It does not prove that an action ran.
- Runtime evidence shows that a control works. It does not prove legal compliance.

## Layout

| Folder | Contents |
|---|---|
| `backend/evidence_api/` | FastAPI service |
| `frontend/dashboard/` | Operator console (`/ui/`) |
| `frontend/landing/` | Product page (`/product/`) |
| `sdk/` | Python library |
| `control-library/` | Controls, framework mappings and snapshots |
| `schemas/` | Governance event schema |
