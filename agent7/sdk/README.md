# Agent7 Python SDK (`ai_governance`)

Privacy-safe governance evidence and runtime authorization for AI agents and Python apps.
Python 3.10+, no required dependencies.

## Install

```bash
pip install -e ./agent7/sdk
pip install -e "./agent7/sdk[all]"   # extras: openai, anthropic, fastapi, langchain, acap
```

## Govern a function

```python
from ai_governance import GovernanceClient

gov = GovernanceClient(
    system_id="support-agent",
    jsonl_path="events.jsonl",
    api_endpoint="http://127.0.0.1:8077",  # optional
    enforcement_mode="observe",            # observe | shadow | enforce
)

@gov.tool(name="send_email", action_type="write", approval_required=True)
def send_email(to: str, body: str) -> dict:
    return {"sent": True}

with gov.trace(name="support_workflow", session_id="session-001"):
    send_email("user@example.com", "Hello")
```

In `enforce` mode, a denied or unapproved action does not run. By default a blocked result is
returned; pass `on_deny="raise"` to raise `Agent7Blocked` instead.

## Features

- `@gov.tool` decorator, `gov.trace` sessions, `gov.approval` and `gov.authorize`
- Local policy that stays in force if the backend is unreachable
- Wrappers: `gov.openai_client()`, `gov.anthropic_client()`; LangChain `GovernanceCallback`; FastAPI adapter
- Manifest setup: `GovernanceClient.from_config("governance.yaml")` and `instrument_from_config()`
- Local JSONL evidence, plus optional delivery to the Agent7 API
- Argument values are inspected in memory and not stored raw
- Codebase scanner: `agent-governance scan <path>`

Set `GOVERNANCE_API_ENDPOINT` to configure the API address from the environment, and
`AGENT7_INTEGRATION_TOKEN` when the API requires a token.
