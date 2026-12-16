"""LLM proxy: an OpenAI-compatible ``POST /v1/chat/completions``.

Callers hold an Agent7 access token, never a provider key. Provider keys are
read from ``AGENT7_PROVIDER_KEY_OPENAI`` / ``AGENT7_PROVIDER_KEY_ANTHROPIC`` on
the Agent7 side. Each call passes these checks, in order, before any provider
is contacted:

1. streaming is refused (not implemented yet, so it is not silently ignored);
2. the model is on the system's allow-list (``proxy_models``);
3. the system has a monthly budget and this call's worst-case cost fits in it
   (hard cap; missing budget means deny);
4. the shared ACAP decision for the ``llm.chat`` capability is ALLOW.

Routing: ``"model": "auto"`` with ``metadata.task`` resolves to the model the
operator routed that task to (``proxy_routes``). The resolved model must still
pass the allow-list; a task with no route is refused. ``metadata.purpose`` is
the agent's own label for the call, recorded for cost reporting.

Prompt text is never stored. Usage rows keep token counts and cost only.
"""
from __future__ import annotations

import os
import re
import time
import uuid
from typing import Any, Callable

from ..enforcement import VERDICT_ALLOW
from ..integrations import store as integration_store
from . import guardrails, policy, store, upstream

CAPABILITY = "llm.chat"
ACTION_TYPE = "llm.chat"
DEFAULT_MAX_TOKENS = 512
HARD_MAX_TOKENS = 4096
ALLOWED_ROLES = {"system", "user", "assistant"}
ANTHROPIC_VERSION = "2023-06-01"
_FINISH_REASONS = {"end_turn": "stop", "max_tokens": "length"}
AUTO_MODEL = "auto"
#: Agent-supplied labels are untrusted: a short, plain charset, and no long digit runs (card or account numbers).
_TASK = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_PURPOSE = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")  # a slug such as "crosswind-check", never free text
_DIGIT_RUN = re.compile(r"[0-9]{7,}")


def _provider_key(provider: str) -> str | None:
    return os.environ.get(f"AGENT7_PROVIDER_KEY_{provider.upper()}") or None


def _openai(model: str, messages: list[dict[str, str]], max_tokens: int, key: str,
            prompt_cache: bool = False) -> dict[str, Any]:
    # prompt_cache is not used for OpenAI; cached-token reporting there is not mapped yet (recorded as 0).
    base = os.environ.get("AGENT7_OPENAI_BASE_URL", "https://api.openai.com").rstrip("/")
    data = upstream.post_json(
        f"{base}/v1/chat/completions",
        {"model": model, "messages": messages, "max_tokens": max_tokens},
        headers={"Authorization": f"Bearer {key}"},
    )
    choice = (data.get("choices") or [{}])[0]
    usage = data.get("usage") or {}
    return {
        "content": (choice.get("message") or {}).get("content") or "",
        "finish_reason": choice.get("finish_reason") or "stop",
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "usage_reported": bool(usage),
    }


def _anthropic(model: str, messages: list[dict[str, str]], max_tokens: int, key: str,
               prompt_cache: bool = False) -> dict[str, Any]:
    base = os.environ.get("AGENT7_ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    convo = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
    payload: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": convo}
    if system:
        payload["system"] = system
    if prompt_cache:
        # Automatic caching: Anthropic places the breakpoint on the last cacheable block (5-minute TTL).
        payload["cache_control"] = {"type": "ephemeral"}
    data = upstream.post_json(
        f"{base}/v1/messages", payload,
        headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION},
    )
    text = "".join(
        block.get("text", "") for block in data.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    )
    usage = data.get("usage") or {}
    return {
        "content": text,
        "finish_reason": _FINISH_REASONS.get(str(data.get("stop_reason")), "stop"),
        "prompt_tokens": int(usage.get("input_tokens") or 0),
        "completion_tokens": int(usage.get("output_tokens") or 0),
        "cache_write_tokens": int(usage.get("cache_creation_input_tokens") or 0),
        "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0),
        "usage_reported": bool(usage),
    }


ADAPTERS: dict[str, Callable[..., dict[str, Any]]] = {
    "openai": _openai,
    "anthropic": _anthropic,
}


CACHE_WRITE_DEFAULT_MULTIPLIER = 1.25  # 5-minute cache writes, as a multiple of the input price


def cache_prices(model_row: dict[str, Any]) -> tuple[float, float]:
    """(write, read) USD per million tokens. Without operator prices: writes at 1.25x input, reads at the
    full input price. Read rates differ by model, so the fallback overstates cost rather than understating it."""
    base = float(model_row["input_usd_per_mtok"])
    write = model_row.get("cache_write_usd_per_mtok")
    read = model_row.get("cache_read_usd_per_mtok")
    return (float(write) if write is not None else base * CACHE_WRITE_DEFAULT_MULTIPLIER,
            float(read) if read is not None else base)


def cost_usd(model_row: dict[str, Any], prompt_tokens: int, completion_tokens: int,
             cache_write_tokens: int = 0, cache_read_tokens: int = 0) -> float:
    write, read = cache_prices(model_row)
    return (prompt_tokens * model_row["input_usd_per_mtok"]
            + completion_tokens * model_row["output_usd_per_mtok"]
            + cache_write_tokens * write + cache_read_tokens * read) / 1_000_000


def _validate(body: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(body, dict):
        return None, "request body must be a JSON object"
    if body.get("stream"):
        return None, "streaming is not supported by the Agent7 proxy yet"
    model = body.get("model")
    if not isinstance(model, str) or not model.strip() or len(model.strip()) > 120:
        return None, "model is required (1 to 120 characters)"
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return None, "messages must be a non-empty list"
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ALLOWED_ROLES \
                or not isinstance(message.get("content"), str):
            return None, "each message needs a role (system, user or assistant) and string content"
    max_tokens = body.get("max_tokens", DEFAULT_MAX_TOKENS)
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1 <= max_tokens <= HARD_MAX_TOKENS:
        return None, f"max_tokens must be an integer from 1 to {HARD_MAX_TOKENS}"
    metadata = body.get("metadata") or {}
    if not isinstance(metadata, dict):
        return None, "metadata must be an object"
    task, purpose = metadata.get("task"), metadata.get("purpose")
    if task is not None and (not isinstance(task, str) or not _TASK.match(task)):
        return None, "metadata.task must be 1-32 characters: lowercase letters, digits, '_' or '-'"
    if purpose is not None and (not isinstance(purpose, str) or not _PURPOSE.match(purpose)
                                or _DIGIT_RUN.search(purpose)):
        return None, "metadata.purpose must be a short slug (1-48 characters: lowercase letters, digits, '_' or '-')"
    if model.strip() == AUTO_MODEL and task is None:
        return None, "model 'auto' needs metadata.task so Agent7 can route it"
    return {"model": model.strip(), "messages": messages, "max_tokens": max_tokens,
            "task": task, "purpose": purpose}, None


def _refuse(status: int, detail: str, decision_id: str | None = None,
            reason_code: str | None = None) -> tuple[int, dict[str, Any]]:
    payload: dict[str, Any] = {"detail": detail}
    if decision_id:
        payload["decision_id"] = decision_id
    if reason_code:
        payload["reason_code"] = reason_code
    return status, payload


def _deny(conn: Any, system_id: str, a_hash: str, reason_code: str, detail: str) -> tuple[int, dict[str, Any]]:
    decision = policy.gateway_decision(system_id, "DENY", detail, reason_code)
    policy.record_decision(conn, system_id=system_id, action_id=decision["action_id"], capability_name=CAPABILITY,
                           action_type=ACTION_TYPE, arguments_hash=a_hash, decision=decision)
    return _refuse(403, detail, decision["decision_id"], reason_code)


def chat_completions(conn: Any, claims: dict[str, Any], body: Any) -> tuple[int, dict[str, Any]]:
    """Run one chat completion for the system named in the verified token."""
    request, problem = _validate(body)
    if request is None:
        return _refuse(400, problem or "invalid request")
    system_id = str(claims["system_id"])
    # The calling agent comes from the verified token, never from the request body.
    subject = str(claims.get("sub") or "")
    integration_id = subject.split(":", 1)[1] if subject.startswith("integration:") else None
    credential_id = str(claims.get("cred") or "") or None
    if not integration_id:
        # Every Agent7 token names its agent. One that does not cannot be charged or capped: fail closed.
        return _refuse(403, "token does not identify an agent", reason_code="agent_identity_missing")
    model = request["model"]
    routing = None
    a_hash = policy.canonical_hash({"model": model, "messages": request["messages"],
                                    "max_tokens": request["max_tokens"], "task": request["task"],
                                    "purpose": request["purpose"]})
    if model == AUTO_MODEL:
        routed = store.get_route(conn, system_id, request["task"])
        if routed is None:
            return _deny(conn, system_id, a_hash, policy.REASON_NO_ROUTE,
                         f"No routing rule for task '{request['task']}' in this system")
        routing = {"requested": AUTO_MODEL, "task": request["task"], "model": routed, "rule": "operator route"}
        model = routed  # still has to pass the allow-list below
    integration = integration_store.get_integration(conn, integration_id) or {}
    labels = {key: (integration.get("config") or {}).get(key) for key in ("department", "team")}

    model_row = store.get_model(conn, system_id, model)
    if model_row is None or model_row["status"] != "allowed":
        return _deny(conn, system_id, a_hash, policy.REASON_MODEL_NOT_ALLOWED,
                     "This model is not allowed for this system")

    # Guardrails run before any provider call. Card and SSN data is refused; email and phone are
    # redacted before the provider sees them; injection phrases are flagged for the record only.
    messages, scan = guardrails.scan_messages(request["messages"])
    if scan.deny_kinds:
        return _deny(conn, system_id, a_hash, policy.REASON_GUARDRAIL_PII,
                     f"Prompt contains {' and '.join(scan.deny_kinds)} data, which is refused before any provider "
                     f"call ({guardrails.summary(scan)})")
    request["messages"] = messages

    budget = store.get_budget(conn, system_id)
    if budget is None:
        return _deny(conn, system_id, a_hash, policy.REASON_BUDGET_NOT_CONFIGURED,
                     "No monthly budget is configured for this system")
    prompt_estimate = sum(len(m["content"]) for m in request["messages"]) // 4 + 1
    prompt_cache = bool(model_row.get("prompt_cache")) and model_row["provider"] == "anthropic"
    # Worst case: with caching on, the whole prompt may be written to the cache, which costs more than input.
    worst_case = (cost_usd(model_row, 0, request["max_tokens"], cache_write_tokens=prompt_estimate)
                  if prompt_cache else cost_usd(model_row, prompt_estimate, request["max_tokens"]))
    if store.monthly_spend(conn, system_id) + worst_case > budget:
        return _deny(conn, system_id, a_hash, policy.REASON_BUDGET_EXCEEDED,
                     "This call would exceed the system's monthly budget")
    # Budgets are checked against recorded spend before the call, so parallel calls can overshoot slightly.
    agent_budget = store.get_agent_budget(conn, system_id, integration_id)
    if agent_budget is not None and \
            store.monthly_spend(conn, system_id, integration_id) + worst_case > agent_budget:
        return _deny(conn, system_id, a_hash, policy.REASON_AGENT_BUDGET_EXCEEDED,
                     "This call would exceed this agent's monthly budget")
    organization_id = str(claims.get("tenant_id") or "") or None
    department = labels["department"]
    if department and not organization_id:
        # A department cap cannot be checked without the organization: refuse rather than skip it.
        return _deny(conn, system_id, a_hash, policy.REASON_DEPARTMENT_BUDGET_EXCEEDED,
                     "Token has no organization, so the department budget cannot be checked")
    department_budget = store.get_department_budget(conn, organization_id, department) \
        if organization_id and department else None
    if department_budget is not None and organization_id and \
            store.department_spend(conn, organization_id, department) + worst_case > department_budget:
        return _deny(conn, system_id, a_hash, policy.REASON_DEPARTMENT_BUDGET_EXCEEDED,
                     f"This call would exceed the '{department}' department's monthly budget")

    decision = policy.authorize(conn, system_id=system_id, capability_name=CAPABILITY,
                                action_type=ACTION_TYPE, arguments_hash=a_hash)
    if decision["verdict"] != VERDICT_ALLOW:
        return _refuse(403, decision["reason"], decision["decision_id"], decision["reason_code"])

    provider = model_row["provider"]
    adapter = ADAPTERS.get(provider)
    key = _provider_key(provider)
    if adapter is None or key is None:
        return _refuse(503, f"provider '{provider}' is not configured on this Agent7 instance")
    outcome = {"system_id": system_id, "action_id": decision["action_id"],
               "decision_id": decision["decision_id"], "capability": CAPABILITY}
    try:
        out = adapter(model, request["messages"], request["max_tokens"], key, prompt_cache=prompt_cache)
    except upstream.UpstreamError as exc:
        store.best_effort(conn, store.record_outcome, **outcome, executed=None, status="provider_error", error_code="provider_error")
        return _refuse(502, f"provider call failed: {exc}", decision["decision_id"], "provider_error")

    usage_estimated = not out["usage_reported"]
    if usage_estimated:
        # Missing usage is missing evidence: charge the worst case instead of zero.
        out["prompt_tokens"], out["completion_tokens"] = prompt_estimate, request["max_tokens"]
    cache_write, cache_read = int(out.get("cache_write_tokens") or 0), int(out.get("cache_read_tokens") or 0)
    spent = cost_usd(model_row, out["prompt_tokens"], out["completion_tokens"], cache_write, cache_read)
    store.record_usage(
        conn, usage_id=f"USE-{uuid.uuid4().hex[:16]}", system_id=system_id, model=model, provider=provider,
        prompt_tokens=out["prompt_tokens"], completion_tokens=out["completion_tokens"], cost_usd=spent,
        action_id=decision["action_id"], integration_id=integration_id, credential_id=credential_id,
        department=labels["department"], team=labels["team"], purpose=request["purpose"],
        routed_task=request["task"] if routing else None, organization_id=organization_id,
        cache_write_tokens=cache_write, cache_read_tokens=cache_read, usage_estimated=usage_estimated,
    )
    # Provider-reported, not independently proven. The hash covers the reply text; the text itself is not stored.
    store.best_effort(conn, store.record_outcome, **outcome, executed=True, status="provider_reported_success",
                         result_hash=policy.canonical_hash(out["content"]))
    return 200, {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": out["content"]},
            "finish_reason": out["finish_reason"],
        }],
        "usage": {
            "prompt_tokens": out["prompt_tokens"],
            "completion_tokens": out["completion_tokens"],
            "total_tokens": out["prompt_tokens"] + out["completion_tokens"],
        },
        "agent7": {"decision_id": decision["decision_id"], "cost_usd": round(spent, 6), "agent": integration_id,
                   "usage_estimated": usage_estimated, "routing": routing,
                   "cache": {"enabled": prompt_cache, "write_tokens": cache_write, "read_tokens": cache_read},
                   "department": labels["department"], "team": labels["team"],
                   "guardrails": {"redacted": scan.counts, "flags": scan.flags}},
    }
