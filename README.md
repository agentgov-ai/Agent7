<div align="center">

# Agent7

### Evidence-first governance for AI agents

Make agent capabilities visible, apply explicit policy, and keep a privacy-safe record of what happened.

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Apache-2.0 License](https://img.shields.io/badge/license-Apache--2.0-22C55E)](agent7/sdk/LICENSE)
[![TestPyPI](https://img.shields.io/badge/TestPyPI-0.1.2-0A7BBB?logo=pypi&logoColor=white)](https://test.pypi.org/project/agent-governance-sdk/0.1.2/)
[![Typed](https://img.shields.io/badge/typing-typed-8B5CF6)](agent7/sdk/ai_governance/py.typed)

</div>

---

## What Agent7 does

Agent7 helps teams answer four practical questions about an AI system:

| Question | Agent7 capability |
| --- | --- |
| **What can the agent do?** | Discovers registered tools and reviewable capability candidates. |
| **What is the agent allowed to do?** | Evaluates a YAML policy in observe, shadow, or enforce mode. |
| **What actually happened?** | Emits structured, privacy-safe governance evidence. |
| **What was missed?** | Reports unmanaged tools and unresolved policy capabilities instead of hiding the gap. |

The SDK works with plain Python functions and common agent integrations. The product also includes an evidence API and an operator dashboard for reviewing events, findings, and controls.

## How it fits together

```mermaid
flowchart LR
    A[Agent code] --> B[Discovery scanner]
    B --> C[Human-reviewed YAML policy]
    C --> D[GovernanceClient]
    D --> E{Policy decision}
    E -->|allow| F[Run capability]
    E -->|deny| G[Block capability]
    E -->|approval required| H[Verify approval]
    D --> I[Privacy-safe evidence]
    I --> J[JSONL or Evidence API]

    classDef source fill:#E0F2FE,stroke:#0284C7,color:#0C4A6E
    classDef policy fill:#FEF3C7,stroke:#D97706,color:#78350F
    classDef decision fill:#F3E8FF,stroke:#9333EA,color:#581C87
    classDef output fill:#DCFCE7,stroke:#16A34A,color:#14532D
    class A,B source
    class C policy
    class D,E,F,G,H decision
    class I,J output
```

The scanner produces discovery evidence, not automatic approval. A developer or reviewer decides what belongs in the policy. In `enforce` mode, a declared capability that cannot be imported or wrapped fails startup rather than silently running unprotected.

## Python SDK

The reusable library is published as `agent-governance-sdk` and imported as `ai_governance`.

### Install

The current release is available on TestPyPI while the first public PyPI release is being finalized:

```powershell
python -m pip install `
  --index-url https://test.pypi.org/simple/ `
  --no-deps `
  agent-governance-sdk==0.1.1
```

Optional integrations are installed explicitly:

```powershell
python -m pip install "agent-governance-sdk[openai]"
python -m pip install "agent-governance-sdk[anthropic]"
python -m pip install "agent-governance-sdk[fastapi]"
python -m pip install "agent-governance-sdk[langchain]"
python -m pip install "agent-governance-sdk[acap]"       # YAML policy support
```

### Protect an existing tool registry

```python
from ai_governance import GovernanceClient

gov = GovernanceClient.from_config(
    "governance.yaml",
    jsonl_path="governance-events.jsonl",
)

# build_tools(api) returns the tools offered to the model.
tools = gov.wrap_tools(build_tools(api))
```

### Govern a plain Python function

```python
from ai_governance import GovernanceClient

gov = GovernanceClient(
    system_id="support-agent",
    jsonl_path="events.jsonl",
)

@gov.tool(
    name="send_email",
    action_type="external_send",
    approval_required=True,
)
def send_email(to: str, subject: str, body: str) -> dict:
    return mail_client.send(to=to, subject=subject, body=body)
```

By default, persisted events contain decision metadata, hashes, summaries, and timing—not raw prompts, email bodies, tool arguments, or tool results.

## CLI workflow

```powershell
# Discover tools and capability candidates
agent-governance scan path\to\agent `
  -o governance-discovery.json --verbose

# Check syntax, registrations, and optional policy coverage
agent-governance lint path\to\agent `
  --manifest governance.yaml

# Evaluate policy fixtures without executing application functions
agent-governance test governance.yaml `
  --fixtures policy-cases.json
```

Use discovery as a review starting point. It should be compared with the tools actually offered to the model and with the final policy manifest.

## What is included in this repository

| Path | Purpose |
| --- | --- |
| [`agent7/sdk/`](agent7/sdk/README.md) | Standalone Python SDK published as `agent-governance-sdk`. |
| [`agent7/backend/`](agent7/backend/evidence_api/README.md) | FastAPI evidence API, findings, controls, and enforcement services. |
| `agent7/frontend/` | Dashboard, landing page, and public website assets. |
| `agent7/control-library/` | Governance controls and framework mappings. |
| `agent7/schemas/` | JSON schemas for governance events. |
| `tests/` | SDK, backend, scanner, and integration tests. |

The SDK is intentionally independent: the backend may import `ai_governance`, but the SDK does not depend on this repository's application code.

## Local development

```powershell
# Install the SDK from source
python -m pip install -e "agent7/sdk[all]"

# Run the SDK test suite
python -m pytest tests/sdk -q

# Build the package
python -m build agent7/sdk
```

To run the evidence API and dashboard:

```powershell
python -m uvicorn agent7.backend.evidence_api.app:app `
  --host 127.0.0.1 --port 8077
```

Then open `http://127.0.0.1:8077/ui/` for the operator dashboard or `http://127.0.0.1:8077/docs` for the API documentation.

## Documentation

- [SDK guide](agent7/sdk/README.md)
- [Agent7 product layout](agent7/README.md)
- [Evidence API guide](agent7/backend/evidence_api/README.md)

## License

Agent7 is released under the [Apache License 2.0](agent7/sdk/LICENSE).

<div align="center">

**Make every capability reviewable. Make every decision explainable.**

</div>
