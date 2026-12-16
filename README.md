# Agent7: AI governance platform

Agent7 collects evidence about what an AI system does, compares it with the capabilities and
policies a human approved (ACAP), reports security and governance gaps, checks framework
requirements and shows the results in one dashboard. Where an enforcement integration is in
place, it can block prohibited actions.

| Part | What it is |
|---|---|
| [`agent7/`](agent7/README.md) | The product: API, dashboard, control library, schemas |
| [`agent7/sdk/`](agent7/sdk/README.md) | The Python SDK (`ai_governance`) |

## Quick start

```bash
pip install -r requirements.txt
pip install -e "./agent7/sdk[all]"
python -m uvicorn agent7.backend.evidence_api.app:app --host 127.0.0.1 --port 8077
```

Dashboard: `http://127.0.0.1:8077/ui/` · API reference: `http://127.0.0.1:8077/docs`

Authentication is off by default, for localhost only. Before exposing the service, set
`AGENT7_AUTH_MODE=on`, `AGENT7_ADMIN_USER` and `AGENT7_ADMIN_PASSWORD`.
