"""OTLP/HTTP JSON → Agent7 governance events.

Pure functions: no database, no network. Telemetry is untrusted input, so
every value read here is type-checked, bounded and, for content, dropped.

What is mapped
--------------
* GenAI ``execute_tool`` spans → ``tool_start`` + ``tool_end``/``tool_error``.
  Function-level evidence (``confidence: high``) when ``gen_ai.tool.name`` is set.
* HTTP *server* spans whose method + ``http.route`` match the integration's
  route map → the same tool events, labelled route-level
  (``confidence: medium``). An HTTP span shows a route was served; it does
  not show which internal function or SQL statement ran.
* Everything else is counted as ignored, and unmapped server routes are
  returned as "discovered routes" for a person to classify.

OTLP JSON specifics (verified against the OTLP spec): trace and span ids are
hex strings, 64-bit integers are JSON strings, enums may arrive as numbers.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from . import catalog
from .config import match_route
from .pipeline import (
    TRUST_SELF_REPORTED,
    bounded_attributes,
    hash_value,
    stable_id,
    stamp,
)

MAX_SPANS = 5000
MAX_LOG_RECORDS = 5000
_HEX = re.compile(r"^[0-9a-f]{8,64}$")

#: Content-bearing attributes. Dropped on arrival, never stored; their
#: presence is recorded so a reviewer knows capture was enabled upstream.
CONTENT_ATTRIBUTES = (
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "gen_ai.prompt",
    "gen_ai.completion",
)
CONTENT_PREFIXES = ("gen_ai.prompt.", "gen_ai.completion.", "http.request.body", "http.response.body")

SPAN_KIND_SERVER = 2
STATUS_ERROR = 2


class OtlpError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Generic OTLP JSON helpers
# ---------------------------------------------------------------------------

def any_value(value: Any, depth: int = 0) -> Any:
    if not isinstance(value, dict) or depth > 4:
        return None
    if "stringValue" in value:
        return str(value["stringValue"])
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "intValue" in value:
        try:
            return int(value["intValue"])
        except (TypeError, ValueError):
            return None
    if "doubleValue" in value:
        try:
            return float(value["doubleValue"])
        except (TypeError, ValueError):
            return None
    if "arrayValue" in value:
        values = (value.get("arrayValue") or {}).get("values") or []
        return [any_value(v, depth + 1) for v in values[:20]]
    return None


def attributes(items: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(items, list):
        return out
    for item in items[:256]:
        if isinstance(item, dict) and isinstance(item.get("key"), str):
            out[item["key"][:120]] = any_value(item.get("value"))
    return out


def nanos_to_iso(value: Any) -> str | None:
    try:
        nanos = int(value)
    except (TypeError, ValueError):
        return None
    if nanos <= 0:
        return None
    return datetime.fromtimestamp(nanos / 1e9, tz=timezone.utc).isoformat()


def _hex_id(value: Any) -> str | None:
    text = str(value or "").lower()
    return text if _HEX.match(text) else None


def _status_code(span: dict[str, Any]) -> int:
    code = (span.get("status") or {}).get("code", 0)
    if isinstance(code, str):
        return STATUS_ERROR if code.upper().endswith("ERROR") else 0
    try:
        return int(code)
    except (TypeError, ValueError):
        return 0


def _span_kind(span: dict[str, Any]) -> int:
    kind = span.get("kind", 0)
    if isinstance(kind, str):
        return SPAN_KIND_SERVER if kind.upper().endswith("SERVER") else 0
    try:
        return int(kind)
    except (TypeError, ValueError):
        return 0


def _first(attrs: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = attrs.get(key)
        if value not in (None, "", []):
            return value[0] if isinstance(value, list) and value else value
    return None


def _content_present(attrs: dict[str, Any]) -> list[str]:
    found = [k for k in attrs if k in CONTENT_ATTRIBUTES or k.startswith(CONTENT_PREFIXES)]
    return sorted(found)[:20]


# ---------------------------------------------------------------------------
# Traces
# ---------------------------------------------------------------------------

def _tool_events(
    *,
    integration: dict[str, Any],
    resource: dict[str, Any],
    scope: dict[str, Any],
    span: dict[str, Any],
    attrs: dict[str, Any],
    tool_name: str,
    level: str,
    confidence: str,
    route: dict[str, Any] | None,
    action_type: str,
) -> list[dict[str, Any]]:
    trace_id = _hex_id(span.get("traceId"))
    span_id = _hex_id(span.get("spanId"))
    if not trace_id or not span_id:
        raise OtlpError("span is missing a valid traceId/spanId")
    start = nanos_to_iso(span.get("startTimeUnixNano"))
    end = nanos_to_iso(span.get("endTimeUnixNano")) or start
    if not start:
        raise OtlpError("span is missing startTimeUnixNano")
    try:
        duration_ms = round((int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"])) / 1e6, 3)
    except (KeyError, TypeError, ValueError):
        duration_ms = None
    errored = _status_code(span) == STATUS_ERROR
    agent_id = _first(attrs, "gen_ai.agent.id", "gen_ai.agent.name")
    arguments = attrs.get("gen_ai.tool.call.arguments")
    decision_ref = _first(
        attrs,
        "agent7.decision_id",
        "http.request.header.x_agent7_decision_id",
        "http.request.header.x-agent7-decision-id",
    )
    system_id = integration["system_id"]
    env = _first(resource, "deployment.environment.name", "deployment.environment")
    common: dict[str, Any] = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": _hex_id(span.get("parentSpanId")),
        "environment": str(env)[:40] if env else None,
        "deployment_id": integration.get("deployment_id") or str(resource.get("service.name") or "")[:120] or None,
        "component": {"kind": "tool" if level == "function" else "http_route", "name": tool_name[:120]},
        "tool": {
            "name": tool_name[:120],
            "action_type": action_type,
            "arguments_hash": hash_value(arguments) if arguments is not None else None,
        },
        "source": {
            "type": "otel_collector",
            "name": str(scope.get("name") or "")[:120] or None,
            "version": str(scope.get("version") or "")[:40] or None,
        },
        "evidence_level": level,
        "service_name": str(resource.get("service.name") or "")[:120] or None,
    }
    if agent_id:
        common["actor"] = {"agent_id": str(agent_id)[:120], "identity_type": "agent"}
    if route is not None:
        common["resource"] = {"http_method": route["method"], "http_route": route["path"]}
    if decision_ref:
        common["decision_ref"] = str(decision_ref)[:64]
    extra = bounded_attributes({
        k: v for k, v in attrs.items()
        if k in ("gen_ai.operation.name", "gen_ai.tool.type", "gen_ai.tool.call.id", "http.route",
                 "http.request.method", "http.method", "http.response.status_code", "http.status_code",
                 "error.type")
    })
    dropped = _content_present(attrs)
    if dropped:
        extra["content_dropped"] = ",".join(dropped)
    # Approval cannot be observed from telemetry; say so instead of leaving
    # the approval rules to read its absence as a missing approval.
    common["approval"] = {"evidence": "not_collectable"}

    start_event = {
        **common,
        "event_id": stable_id("ev-otel", system_id, trace_id, span_id, "start"),
        "timestamp": start,
        "event_type": "tool_start",
        "outcome": {"status": "started"},
        "attributes": extra,
    }
    end_event = {
        **common,
        "event_id": stable_id("ev-otel", system_id, trace_id, span_id, "end"),
        "timestamp": end,
        "event_type": "tool_error" if errored else "tool_end",
        "outcome": {
            "status": "error" if errored else "success",
            "duration_ms": duration_ms,
            "error_type": str(_first(attrs, "error.type") or "")[:80] or None if errored else None,
        },
        "attributes": extra,
    }
    stamp(start_event, integration, evidence_class=catalog.EVIDENCE_OBSERVED,
          transport="otlp_http_json", trust=TRUST_SELF_REPORTED, confidence=confidence)
    stamp(end_event, integration, evidence_class=catalog.EVIDENCE_REPORTED_EXECUTED,
          transport="otlp_http_json", trust=TRUST_SELF_REPORTED, confidence=confidence)
    return [start_event, end_event]


def map_traces(
    payload: dict[str, Any],
    integration: dict[str, Any],
    route_map: list[dict[str, str]],
    capability_action_types: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Map an ExportTraceServiceRequest. Returns events, counts and discoveries."""
    if not isinstance(payload, dict) or not isinstance(payload.get("resourceSpans"), list):
        raise OtlpError("body must be an OTLP ExportTraceServiceRequest with resourceSpans")
    action_types = capability_action_types or {}
    events: list[dict[str, Any]] = []
    rejected: list[str] = []
    ignored = 0
    discovered: dict[tuple[str, str], int] = {}
    total = 0
    for resource_spans in payload["resourceSpans"]:
        if not isinstance(resource_spans, dict):
            continue
        resource = attributes((resource_spans.get("resource") or {}).get("attributes"))
        declared_system = resource.get("agent7.system_id")
        for scope_spans in resource_spans.get("scopeSpans") or []:
            if not isinstance(scope_spans, dict):
                continue
            scope = scope_spans.get("scope") or {}
            for span in scope_spans.get("spans") or []:
                total += 1
                if total > MAX_SPANS:
                    raise OtlpError(f"more than {MAX_SPANS} spans in one request")
                if not isinstance(span, dict):
                    rejected.append("span is not an object")
                    continue
                if declared_system and declared_system != integration["system_id"]:
                    rejected.append(f"span declares system {str(declared_system)[:60]!r}, "
                                    f"integration is scoped to {integration['system_id']!r}")
                    continue
                attrs = attributes(span.get("attributes"))
                try:
                    operation = _first(attrs, "gen_ai.operation.name")
                    name = str(span.get("name") or "")
                    if operation == "execute_tool" or (operation is None and name.startswith("execute_tool ")):
                        tool = _first(attrs, "gen_ai.tool.name") or name.partition(" ")[2].strip()
                        if not tool:
                            rejected.append("execute_tool span without gen_ai.tool.name")
                            continue
                        confidence = "high" if attrs.get("gen_ai.tool.name") else "medium"
                        events.extend(_tool_events(
                            integration=integration, resource=resource, scope=scope, span=span,
                            attrs=attrs, tool_name=str(tool), level="function", confidence=confidence,
                            route=None, action_type=action_types.get(str(tool), "unknown"),
                        ))
                        continue
                    method = _first(attrs, "http.request.method", "http.method")
                    route_template = _first(attrs, "http.route")
                    if _span_kind(span) == SPAN_KIND_SERVER and method and route_template:
                        entry = match_route(route_map, str(method), str(route_template)) or _match_template(
                            route_map, str(method), str(route_template))
                        if entry is None:
                            key = (str(method).upper()[:10], str(route_template)[:200])
                            discovered[key] = discovered.get(key, 0) + 1
                            ignored += 1
                            continue
                        events.extend(_tool_events(
                            integration=integration, resource=resource, scope=scope, span=span,
                            attrs=attrs, tool_name=entry["capability"], level="route",
                            confidence="medium", route=entry,
                            action_type=action_types.get(entry["capability"], "unknown"),
                        ))
                        continue
                    ignored += 1
                except OtlpError as exc:
                    rejected.append(str(exc))
    return {
        "events": events,
        "rejected": rejected,
        "ignored": ignored,
        "spans": total,
        "discovered_routes": [
            {"method": m, "route": r, "count": c} for (m, r), c in sorted(discovered.items())
        ],
    }


def _match_template(route_map: list[dict[str, str]], method: str, template: str) -> dict[str, Any] | None:
    """``http.route`` is already a template (``/items/{id}``): compare literally."""
    for entry in route_map:
        if entry["method"] == method.upper() and entry["path"] == template:
            return {**entry, "params": {}}
    return None


# ---------------------------------------------------------------------------
# Logs (Envoy access log records)
# ---------------------------------------------------------------------------

ACCESS_LOG_SOURCE = "envoy_access_log"


def map_access_logs(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract Envoy access-log records. Non-Envoy log records are ignored.

    Records are identified by the ``agent7.source=envoy_access_log`` attribute
    that the shipped Envoy config sets; nothing else is interpreted.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("resourceLogs"), list):
        raise OtlpError("body must be an OTLP ExportLogsServiceRequest with resourceLogs")
    records: list[dict[str, Any]] = []
    ignored = 0
    rejected: list[str] = []
    total = 0
    for resource_logs in payload["resourceLogs"]:
        if not isinstance(resource_logs, dict):
            continue
        for scope_logs in resource_logs.get("scopeLogs") or []:
            if not isinstance(scope_logs, dict):
                continue
            for record in scope_logs.get("logRecords") or []:
                total += 1
                if total > MAX_LOG_RECORDS:
                    raise OtlpError(f"more than {MAX_LOG_RECORDS} log records in one request")
                if not isinstance(record, dict):
                    rejected.append("log record is not an object")
                    continue
                attrs = attributes(record.get("attributes"))
                if attrs.get("agent7.source") != ACCESS_LOG_SOURCE:
                    ignored += 1
                    continue
                request_id = str(attrs.get("request_id") or "")
                if not request_id or request_id == "-" or len(request_id) > 128:
                    # Envoy refused the request before assigning an id (e.g. a
                    # malformed or escaped path). No decision exists to reconcile.
                    ignored += 1
                    continue
                try:
                    code = int(str(attrs.get("response_code") or "0"))
                except ValueError:
                    code = 0
                flags = str(attrs.get("response_flags") or "-")[:120]
                upstream = str(attrs.get("upstream_host") or "-")[:120]
                records.append({
                    "request_id": request_id,
                    "timestamp": nanos_to_iso(record.get("timeUnixNano"))
                    or nanos_to_iso(record.get("observedTimeUnixNano"))
                    or datetime.now(timezone.utc).isoformat(),
                    "method": str(attrs.get("method") or "")[:10].upper(),
                    "path": str(attrs.get("path") or "")[:300],
                    "response_code": code,
                    "response_flags": flags,
                    "upstream_host": upstream,
                    "duration_ms": attrs.get("duration_ms"),
                    "decision_id": str(attrs.get("decision_id") or "")[:64] or None,
                    # UAEX: "The request was denied by the external authorization service."
                    "denied_by_ext_authz": "UAEX" in flags.split(","),
                    "forwarded_upstream": upstream not in ("", "-"),
                })
    return {"records": records, "ignored": ignored, "rejected": rejected, "total": total}
