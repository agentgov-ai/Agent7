# AI Governance Python SDK

Reusable governance evidence instrumentation lives in `ai_governance`.

## Installation

Install the published package:

```powershell
python -m pip install agent-governance-sdk
```

For YAML policy files, install the YAML extra:

```powershell
python -m pip install "agent-governance-sdk[acap]"
```

For optional framework integrations:

```powershell
python -m pip install "agent-governance-sdk[openai]"
python -m pip install "agent-governance-sdk[anthropic]"
python -m pip install "agent-governance-sdk[fastapi]"
python -m pip install "agent-governance-sdk[langchain]"
python -m pip install "agent-governance-sdk[all]"
```

For local development from a source checkout:

```powershell
python -m pip install -e ".[all]"
```

## Discovery and policy fixtures

Before writing a manifest, scan the agent's source. Explicit `Tool(...)`
registrations and `@*.tool` functions are reported separately from heuristic
side-effect candidates. The scan is review evidence, not automatic approval.

```powershell
agent-governance scan path\to\agent -o governance-discovery.json --verbose
agent-governance lint path\to\agent --manifest governance.yaml
agent-governance test governance.yaml --fixtures policy-cases.json
```

`lint` checks Python syntax, reports unresolved registrations, validates an
optional manifest, and fails when an explicit registered tool is missing from
that manifest. `test` evaluates JSON cases such as `ALLOW`, `DENY`, and
`REQUIRE_APPROVAL` without calling application functions. In `enforce` or
`shadow` mode, startup fails if a declared capability cannot be imported or
wrapped, so an integration cannot silently run with a missing guard.

At runtime, model adapter events include a privacy-safe `tool_surface` status.
An `incomplete` status means at least one tool offered to the model is not
governed; the event lists names and statuses, never the tool schemas.

In `enforce` mode, unmanaged offered tools are blocked before the provider
request by default. Set `block_unmanaged_tools: false` only when deliberately
rolling out in a compatibility mode; `observe` and `shadow` always report the
gap without blocking the model request.

Generic SDK primitives are now available from the reusable package layout:

```python
from ai_governance.core import EventBuilder, SessionTracker, fingerprint, sanitize, validate_event
from ai_governance.sinks import HttpSink, JsonlSink
from ai_governance.discovery import discover_tools, write_tool_discovery
from ai_governance import GovernanceClient
```

Optional LangChain callback support remains available when `langchain-core` is
installed:

```python
from ai_governance import GovernanceCallback, GovernanceEventWriter
```

`GovernanceEventWriter` writes local JSONL. A remote Evidence API can be
configured with `api_endpoint=` on `GovernanceClient` or the
`GOVERNANCE_API_ENDPOINT` environment variable; finalized events are posted on
a best-effort, fail-open path.

Custom Python functions can emit governance evidence without LangChain:

```python
gov = GovernanceClient(system_id="custom-refund-agent", jsonl_path="events.jsonl")

@gov.tool(name="refund_execute", action_type="write", approval_required=True)
def refund_execute(order_id: str, amount_cents: int) -> dict:
    return {"refund_id": "rfnd_001", "order_id": order_id}

with gov.trace(name="refund_workflow", session_id="example-session-001", user_id="example-user"):
    refund_execute("ORD-1001", 2599)
```

For an existing tool registry, use the higher-level adapter instead of wrapping
each function manually. It accepts plain callables or tool objects exposing a
callable `fn` attribute and returns the same registry shape with governed
functions:

```python
gov = GovernanceClient.from_config("governance.yaml")
tools = gov.wrap_tools(build_tools(api, data_dir))
```

In an enforcing mode, `wrap_tools` requires every supplied tool to have a
matching capability in the policy by default. Pass `strict=False` for a staged
rollout in which unmanaged tools should be reported at call time instead.

For a third-party or dynamically selected function that cannot be decorated,
use the lower-level context API. Authorization happens before the body; call
`complete` after the external operation returns:

```python
with gov.action(
    name="send_email",
    action_type="external_send",
    arguments={"to": recipient, "body": message},
    approval_required=True,
) as action:
    response = email_provider.send(recipient, message)
    action.complete(response)
```

For a human approval button, the button must call a trusted server endpoint
that issues a request-bound token. The signing secret stays on the server and
must never be sent to browser code:

```python
import os

gov = GovernanceClient(
    system_id="custom-refund-agent",
    enforcement_mode="enforce",
    approval_secret=os.environ["AGENT7_APPROVAL_SECRET"],
)

# Run this only after the authenticated reviewer approved the pending action.
token = gov.issue_approval(
    name="send_email",
    arguments={"to": recipient, "body": message},
    action_type="external_send",
    approver_id=reviewer_id,
)
send_email(recipient, message, agent7_approval=token)
```

The token expires quickly and is bound to the exact arguments. A browser-side
`Allow` flag, or a caller-supplied `{"granted": true}`, is not an approval.
`GovernanceClient.from_config(...)` also reads the secret from the
`AGENT7_APPROVAL_SECRET` environment variable. Do not put that secret in YAML,
source code, events, or client-side JavaScript.

The OpenAI and Anthropic adapters also record the names and count of tools
offered to the model, plus the names of tool calls requested in the response.
They do not persist tool schemas, arguments, prompts, or response content.

Direct SDK wrappers are optional and instance-scoped:

```python
openai_client = gov.openai_client()
anthropic_client = gov.anthropic_client()
```
