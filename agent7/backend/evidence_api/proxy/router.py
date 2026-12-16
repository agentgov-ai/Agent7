"""HTTP routes for the MCP and LLM proxies. Kept thin: logic lives in the modules beside it.

Callers (integrations):

* ``POST /v1/auth/token``       exchange an ``a7i_`` credential for a short-lived token
* ``POST /mcp``                  JSON-RPC 2.0 tools/list and tools/call
* ``POST /v1/chat/completions``  OpenAI-compatible chat completion

Operators (management API, Basic auth when AGENT7_AUTH_MODE=on):

* register and approve tools, set the model allow-list and monthly budgets,
  and approve or reject held tool calls.

Proxy routes authenticate in the handler with the access token. They are
listed in ``auth.SELF_AUTHENTICATED_PATHS`` so the middleware does not also
apply the integration type rules to them.
"""
from __future__ import annotations

import csv
import io
import re
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from .. import db
from ..integrations import auth, catalog, store as integration_store
from . import llm, mcp, observability, store, tokens, upstream

router = APIRouter(tags=["proxy"])

_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")

#: Proxy calls carry JWTs, which the integration middleware cannot key on, so the
#: proxy limits each credential here. Keyed on the credential, not the token, so
#: fetching a new token does not reset the limit.
PROXY_RATE_LIMITER = auth.RateLimiter(rate_per_second=5.0, burst=20)


def _verified_claims(request: Request) -> dict[str, Any]:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="access token required",
                            headers={"WWW-Authenticate": 'Bearer realm="agent7-gateway"'})
    conn = db.connect()
    try:
        claims = tokens.verify(header[7:].strip(), conn)
    except tokens.TokenError as exc:
        if exc.reason == "signing_key_unconfigured":
            raise HTTPException(status_code=503, detail="token signing is not configured") from exc
        raise HTTPException(status_code=401, detail=f"access token rejected: {exc.reason}",
                            headers={"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{exc.reason}"'}
                            ) from exc
    finally:
        conn.close()
    ok, retry_after = PROXY_RATE_LIMITER.allow(str(claims["cred"]))
    if not ok:
        raise HTTPException(status_code=429, detail="rate limit exceeded",
                            headers={"Retry-After": str(max(1, int(retry_after + 0.999)))})
    return claims


def require_operator(request: Request) -> None:
    """Operator routes need AGENT7_AUTH_MODE=on and valid operator credentials.

    With auth off the middleware lets every caller through, so an agent could
    register and approve its own tools. Refuse instead of trusting the caller.
    """
    if auth.auth_mode() != auth.AUTH_ON or not auth.check_admin(request.headers):
        raise HTTPException(status_code=403,
                            detail="operator routes require AGENT7_AUTH_MODE=on and operator credentials")


async def _json_body(request: Request) -> tuple[Any, JSONResponse | None]:
    try:
        return await request.json(), None
    except ValueError:
        return None, JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
            status_code=400,
        )


# ---------------------------------------------------------------------------
# Token exchange
# ---------------------------------------------------------------------------

@router.post("/v1/auth/token")
def exchange_token(request: Request, ttl_seconds: int = Query(default=tokens.DEFAULT_TTL_SECONDS, ge=1,
                                                             le=tokens.MAX_TTL_SECONDS)) -> dict[str, Any]:
    """Trade a long-lived integration credential for a short-lived access token."""
    presented = auth.extract_integration_token(request.headers)
    if not presented:
        raise HTTPException(status_code=401, detail="integration credential required")
    conn = db.connect()
    try:
        integration, _reason = integration_store.resolve_token(conn, presented)
        if integration is None:
            # One message for every failure, so a probe learns nothing about the token.
            raise HTTPException(status_code=401, detail="credential rejected")
        if integration["integration_type"] != catalog.GATEWAY:
            # Observe-only types (SDK, OTel collector, cloud) never get gateway tokens.
            raise HTTPException(status_code=403, detail="this integration type cannot call the gateway")
        try:
            issued = tokens.issue(integration, integration["credential_id"], ttl=ttl_seconds)
        except tokens.TokenError as exc:
            raise HTTPException(status_code=503, detail="token signing is not configured") from exc
        integration_store.audit(conn, integration["integration_id"], "proxy.token_issued",
                                f"integration:{integration['integration_id']}", {"ttl_seconds": ttl_seconds})
    finally:
        conn.close()
    return issued


# ---------------------------------------------------------------------------
# Integration-facing proxies
# ---------------------------------------------------------------------------

@router.post("/mcp")
async def mcp_endpoint(request: Request) -> Response:
    claims = _verified_claims(request)
    body, parse_error = await _json_body(request)
    if parse_error is not None:
        return parse_error
    if isinstance(body, dict) and "id" not in body:
        return Response(status_code=202)  # JSON-RPC notification: no response body
    conn = db.connect()
    try:
        return JSONResponse(mcp.handle(conn, claims, body))
    finally:
        conn.close()


@router.post("/v1/chat/completions")
async def chat_completions_endpoint(request: Request) -> JSONResponse:
    claims = _verified_claims(request)
    body, parse_error = await _json_body(request)
    if parse_error is not None:
        return JSONResponse({"detail": "request body is not valid JSON"}, status_code=400)
    conn = db.connect()
    try:
        status, payload = llm.chat_completions(conn, claims, body)
    finally:
        conn.close()
    return JSONResponse(payload, status_code=status)


# ---------------------------------------------------------------------------
# Operator management
# ---------------------------------------------------------------------------

class ToolRegisterRequest(BaseModel):
    system_id: str = Field(min_length=1, max_length=120)
    tool_name: str = Field(pattern=_TOOL_NAME.pattern)
    downstream_url: str = Field(min_length=8, max_length=500)
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})


class AgentsRequest(BaseModel):
    credential_ids: list[str] | None = Field(default=None, max_length=200)


class QuotaRequest(BaseModel):
    max_calls_per_hour: int | None = Field(default=None, ge=1, le=100000)


class ModelRequest(BaseModel):
    system_id: str = Field(min_length=1, max_length=120)
    model: str = Field(min_length=1, max_length=120)
    provider: Literal["openai", "anthropic"]
    input_usd_per_mtok: float = Field(ge=0, le=1000)
    output_usd_per_mtok: float = Field(ge=0, le=1000)
    status: Literal["allowed", "blocked"] = "allowed"
    # Prompt caching (Anthropic only). Off by default. Prices are per million tokens; when not given,
    # writes are charged at 1.25x input and reads at the full input price (an overestimate).
    prompt_cache: bool = False
    cache_write_usd_per_mtok: float | None = Field(default=None, ge=0, le=1000)
    cache_read_usd_per_mtok: float | None = Field(default=None, ge=0, le=1000)


class BudgetRequest(BaseModel):
    system_id: str = Field(min_length=1, max_length=120)
    monthly_usd: float = Field(gt=0, le=1_000_000)


class RouteRequest(BaseModel):
    system_id: str = Field(min_length=1, max_length=120)
    task: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    model: str | None = Field(default=None, min_length=1, max_length=120)  # None removes the rule


class DepartmentBudgetRequest(BaseModel):
    organization_id: str = Field(default=integration_store.DEFAULT_ORGANIZATION, min_length=1, max_length=120)
    department: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    monthly_usd: float | None = Field(default=None, gt=0, le=1_000_000)  # None removes the cap


class AgentBudgetRequest(BaseModel):
    system_id: str = Field(min_length=1, max_length=120)
    integration_id: str = Field(min_length=1, max_length=120)
    monthly_usd: float | None = Field(default=None, gt=0, le=1_000_000)  # None removes the agent cap


@router.post("/proxy/tools", dependencies=[Depends(require_operator)])
def register_tool(body: ToolRegisterRequest) -> dict[str, Any]:
    problem = upstream.validate_downstream_url(body.downstream_url)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    conn = db.connect()
    try:
        return store.register_tool(conn, system_id=body.system_id, tool_name=body.tool_name,
                                   downstream_url=body.downstream_url, input_schema=body.input_schema,
                                   registered_by=auth.admin_user())
    finally:
        conn.close()


@router.post("/proxy/tools/{system_id}/{tool_name}/approve", dependencies=[Depends(require_operator)])
def approve_tool(system_id: str, tool_name: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        tool = store.approve_tool(conn, system_id, tool_name, approved_by=auth.admin_user())
    finally:
        conn.close()
    if tool is None:
        raise HTTPException(status_code=404, detail="no pending tool with that name")
    return tool


@router.get("/proxy/tools", dependencies=[Depends(require_operator)])
def list_tools(system_id: str = Query(min_length=1)) -> dict[str, Any]:
    conn = db.connect()
    try:
        tools = store.list_tools(conn, system_id)
        for tool in tools:
            ids = tool.get("allowed_credentials")
            tool["allowed_agents"] = store.agents_for_credentials(conn, ids) if ids is not None else None
        return {"tools": [{**t, "downstream_url": upstream.redacted_url(t["downstream_url"])} for t in tools]}
    finally:
        conn.close()


@router.post("/proxy/tools/{system_id}/{tool_name}/deny", dependencies=[Depends(require_operator)])
def deny_tool_endpoint(system_id: str, tool_name: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        tool = store.deny_tool(conn, system_id, tool_name, decided_by=auth.admin_user())
    finally:
        conn.close()
    if tool is None:
        raise HTTPException(status_code=404, detail="no tool with that name")
    return tool


@router.put("/proxy/tools/{system_id}/{tool_name}/quota", dependencies=[Depends(require_operator)])
def set_tool_quota_endpoint(system_id: str, tool_name: str, body: QuotaRequest) -> dict[str, Any]:
    conn = db.connect()
    try:
        if not store.set_tool_quota(conn, system_id, tool_name, body.max_calls_per_hour):
            raise HTTPException(status_code=404, detail="no tool with that name")
        return store.get_tool(conn, system_id, tool_name) or {}
    finally:
        conn.close()


@router.put("/proxy/tools/{system_id}/{tool_name}/agents", dependencies=[Depends(require_operator)])
def set_tool_agents_endpoint(system_id: str, tool_name: str, body: AgentsRequest) -> dict[str, Any]:
    conn = db.connect()
    try:
        if not store.set_tool_agents(conn, system_id, tool_name, body.credential_ids):
            raise HTTPException(status_code=404, detail="no tool with that name")
        return store.get_tool(conn, system_id, tool_name) or {}
    finally:
        conn.close()


@router.get("/proxy/tools/{system_id}/{tool_name}/versions", dependencies=[Depends(require_operator)])
def tool_versions(system_id: str, tool_name: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        return {"versions": store.list_tool_versions(conn, system_id, tool_name)}
    finally:
        conn.close()


@router.put("/proxy/models", dependencies=[Depends(require_operator)])
def set_model(body: ModelRequest) -> dict[str, Any]:
    conn = db.connect()
    try:
        store.upsert_model(conn, system_id=body.system_id, model=body.model, provider=body.provider,
                           input_usd_per_mtok=body.input_usd_per_mtok,
                           output_usd_per_mtok=body.output_usd_per_mtok, status=body.status,
                           cache_write_usd_per_mtok=body.cache_write_usd_per_mtok,
                           cache_read_usd_per_mtok=body.cache_read_usd_per_mtok, prompt_cache=body.prompt_cache)
        return store.get_model(conn, body.system_id, body.model) or {}
    finally:
        conn.close()


@router.put("/proxy/budgets", dependencies=[Depends(require_operator)])
def set_budget(body: BudgetRequest) -> dict[str, Any]:
    conn = db.connect()
    try:
        store.set_budget(conn, body.system_id, body.monthly_usd)
        return {"system_id": body.system_id, "monthly_usd": body.monthly_usd,
                "spent_this_month_usd": round(store.monthly_spend(conn, body.system_id), 6)}
    finally:
        conn.close()


@router.put("/proxy/budgets/agents", dependencies=[Depends(require_operator)])
def set_agent_budget(body: AgentBudgetRequest) -> dict[str, Any]:
    """Cap one agent's monthly model spend. It applies on top of the system budget, never instead of it."""
    conn = db.connect()
    try:
        integration = integration_store.get_integration(conn, body.integration_id)
        if integration is None or integration.get("system_id") != body.system_id:
            raise HTTPException(status_code=404, detail="no agent (integration) with that id in this system")
        store.set_agent_budget(conn, body.system_id, body.integration_id, body.monthly_usd)
        return {"system_id": body.system_id, "integration_id": body.integration_id,
                "agent_name": integration.get("name"), "monthly_usd": body.monthly_usd,
                "spent_this_month_usd": round(store.monthly_spend(conn, body.system_id, body.integration_id), 6)}
    finally:
        conn.close()


@router.put("/proxy/budgets/departments", dependencies=[Depends(require_operator)])
def set_department_budget(body: DepartmentBudgetRequest) -> dict[str, Any]:
    """Cap one department's monthly model spend across all systems of the organization."""
    conn = db.connect()
    try:
        store.set_department_budget(conn, body.organization_id, body.department, body.monthly_usd)
        return {"organization_id": body.organization_id, "department": body.department,
                "monthly_usd": body.monthly_usd,
                "spent_this_month_usd": round(store.department_spend(conn, body.organization_id,
                                                                     body.department), 6)}
    finally:
        conn.close()


@router.get("/proxy/budgets/departments", dependencies=[Depends(require_operator)])
def list_department_budgets(organization_id: str = Query(default=integration_store.DEFAULT_ORGANIZATION,
                                                         min_length=1, max_length=120)) -> dict[str, Any]:
    conn = db.connect()
    try:
        return {"organization_id": organization_id,
                "budgets": store.list_department_budgets(conn, organization_id)}
    finally:
        conn.close()


@router.get("/proxy/usage/agents", dependencies=[Depends(require_operator)])
def usage_by_agent(system_id: str = Query(min_length=1, max_length=120)) -> dict[str, Any]:
    """Model tokens and cost per agent. Costs use the operator-entered model prices."""
    conn = db.connect()
    try:
        return {"system_id": system_id, "agents": store.usage_by_agent(conn, system_id),
                "cost_note": "computed from provider-reported tokens and the prices set in /proxy/models"}
    finally:
        conn.close()


@router.put("/proxy/routes", dependencies=[Depends(require_operator)])
def set_route(body: RouteRequest) -> dict[str, Any]:
    """Route model "auto" + task to a model. The model must still be on the allow-list at call time."""
    if body.model == llm.AUTO_MODEL:
        raise HTTPException(status_code=400, detail="a route must name a real model, not 'auto'")
    conn = db.connect()
    try:
        store.set_route(conn, body.system_id, body.task, body.model)
        row = store.get_model(conn, body.system_id, body.model) if body.model else None
        return {"system_id": body.system_id, "task": body.task, "model": body.model,
                "model_allowed": bool(row and row["status"] == "allowed")}
    finally:
        conn.close()


@router.get("/proxy/routes", dependencies=[Depends(require_operator)])
def list_routes(system_id: str = Query(min_length=1, max_length=120)) -> dict[str, Any]:
    conn = db.connect()
    try:
        return {"system_id": system_id, "routes": store.list_routes(conn, system_id)}
    finally:
        conn.close()


_CSV_FIELDS = ("month", "department", "team", "system_id", "agent_name", "integration_id", "model", "calls",
               "prompt_tokens", "completion_tokens", "cache_write_tokens", "cache_read_tokens", "cost_usd", "estimated_calls")


def _csv_cell(value: Any) -> Any:
    # Spreadsheet formula injection: a text cell must not start with = + - @ (or tab/CR).
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@router.get("/proxy/chargeback", dependencies=[Depends(require_operator)])
def chargeback(month: str = Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
               system_id: str | None = Query(default=None, min_length=1, max_length=120),
               organization_id: str = Query(default=integration_store.DEFAULT_ORGANIZATION, min_length=1,
                                            max_length=120),
               format: Literal["json", "csv"] = "json") -> Response:
    """One month of model spend by department, team, agent and model (all systems unless system_id is given)."""
    conn = db.connect()
    try:
        rows = store.chargeback(conn, month, system_id, organization_id)
    finally:
        conn.close()
    if format == "csv":
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=_CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _csv_cell(value) for key, value in {"month": month, **row}.items()})
        return Response(buffer.getvalue(), media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="agent7-chargeback-{month}.csv"'})
    by_department: dict[str, float] = {}
    for row in rows:
        by_department[row["department"]] = round(by_department.get(row["department"], 0.0) + row["cost_usd"], 6)
    return JSONResponse({
        "month": month, "organization_id": organization_id, "system_id": system_id, "rows": rows,
        "total_by_department": by_department,
        "estimated_calls": sum(int(r["estimated_calls"]) for r in rows),
        "total_usd": round(sum(by_department.values()), 6),
        "cost_note": "computed from provider-reported tokens (or the worst case when not reported) and the "
                     "operator-entered prices in /proxy/models; not an invoice",
    })


@router.get("/proxy/approvals", dependencies=[Depends(require_operator)])
def list_approvals(system_id: str = Query(min_length=1)) -> dict[str, Any]:
    conn = db.connect()
    try:
        return {"approvals": store.list_approvals(conn, system_id)}
    finally:
        conn.close()


@router.get("/proxy/trace", dependencies=[Depends(require_operator)])
def proxy_trace(decision_id: str = Query(min_length=1, max_length=80)) -> dict[str, Any]:
    """One decision end to end: approval, governed action, outcome, usage and the audit entries covering them."""
    conn = db.connect()
    try:
        found = observability.trace(conn, decision_id)
    finally:
        conn.close()
    if found is None:
        raise HTTPException(status_code=404, detail="no decision with that id")
    return found


@router.get("/proxy/metrics", dependencies=[Depends(require_operator)])
def proxy_metrics(system_id: str = Query(min_length=1, max_length=120)) -> dict[str, Any]:
    conn = db.connect()
    try:
        return observability.metrics(conn, system_id)
    finally:
        conn.close()


def _decide(approval_id: str, decision: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        if not store.decide_approval(conn, approval_id, decision, decided_by=auth.admin_user()):
            raise HTTPException(status_code=409, detail="approval is not pending or has expired")
        item = store.get_approval(conn, approval_id)
        return store.public_approval(item) if item else {}
    finally:
        conn.close()


@router.post("/proxy/approvals/{approval_id}/approve", dependencies=[Depends(require_operator)])
def approve_call(approval_id: str) -> dict[str, Any]:
    return _decide(approval_id, "approved")


@router.post("/proxy/approvals/{approval_id}/reject", dependencies=[Depends(require_operator)])
def reject_call(approval_id: str) -> dict[str, Any]:
    return _decide(approval_id, "rejected")
