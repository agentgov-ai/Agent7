# Agent7 API

FastAPI service for evidence ingestion, ACAP review, findings, enforcement, framework
assessment, integrations and the LLM and MCP proxy.

From the repository root:

```bash
python -m uvicorn agent7.backend.evidence_api.app:app --host 127.0.0.1 --port 8077
```

API reference: `/docs`. Data is stored in SQLite; set `EVIDENCE_DB_PATH` to choose the file.
See the [product README](../../README.md) for features and usage.
