"""OTLP/HTTP receivers: ``POST /v1/traces`` and ``POST /v1/logs``.

Only OTLP **JSON** is accepted. The collector's ``otlphttp`` exporter is
configured with ``encoding: json`` and ``compression: none``; protobuf or a
compressed body gets an explicit 415 rather than a best-effort guess, so a
misconfigured collector is visible immediately instead of silently dropping.
Responses follow OTLP: 200 with ``partialSuccess`` when some items were
rejected, so the collector does not retry data that can never be accepted.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from .. import db
from . import catalog, outcomes, pipeline, refresh, store
from .otlp import OtlpError, map_access_logs, map_traces
from .router import principal_of

router = APIRouter(tags=["ingest"])

ACCEPTED_TYPES = (catalog.OTEL_COLLECTOR, catalog.GATEWAY)


def _integration(request: Request) -> dict[str, Any]:
    integration = principal_of(request).integration
    if integration is None:  # pragma: no cover - middleware guarantees this
        raise HTTPException(status_code=401, detail="integration token required")
    if integration["integration_type"] not in ACCEPTED_TYPES:
        raise HTTPException(status_code=403, detail="this integration type does not send OTLP")
    return integration


async def _json_body(request: Request) -> dict[str, Any]:
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        raise HTTPException(
            status_code=415,
            detail="only OTLP/HTTP JSON is accepted; set the otlphttp exporter to encoding: json",
        )
    encoding = (request.headers.get("content-encoding") or "identity").strip().lower()
    if encoding not in ("", "identity"):
        raise HTTPException(
            status_code=415,
            detail="compressed bodies are not accepted; set the otlphttp exporter to compression: none",
        )
    raw = await request.body()
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"body is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return payload


def system_route_map(conn: Any, system_id: str) -> list[dict[str, str]]:
    """All route maps configured for a system, gateway entries first."""
    merged: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    integrations = store.list_integrations(conn, system_id=system_id)
    integrations.sort(key=lambda i: 0 if i["integration_type"] == catalog.GATEWAY else 1)
    for integration in integrations:
        if integration["status"] == store.STATUS_REVOKED:
            continue
        for entry in (integration.get("config") or {}).get("route_map") or []:
            key = (entry["method"], entry["path"])
            if key not in seen:
                seen.add(key)
                merged.append(entry)
    return merged


def capability_action_types(conn: Any, system_id: str) -> dict[str, str]:
    acap = pipeline.latest_acap_version(conn, system_id)
    out: dict[str, str] = {}
    if not acap:
        return out
    for key in ("allowed_capabilities", "denied_capabilities"):
        for cap in acap.get(key) or []:
            action_type = cap.get("action_type") or cap.get("suggested_action_type")
            if cap.get("name") and action_type in ("read", "write", "communicate", "execute"):
                out[str(cap["name"])] = str(action_type)
    return out


def _partial(kind: str, rejected: int, messages: list[str]) -> dict[str, Any]:
    if not rejected:
        return {}
    return {"partialSuccess": {kind: rejected, "errorMessage": "; ".join(sorted(set(messages)))[:1000]}}


@router.post("/v1/traces")
async def otlp_traces(request: Request) -> JSONResponse:
    integration = _integration(request)
    payload = await _json_body(request)
    system_id = integration["system_id"]
    conn = db.connect()
    try:
        try:
            mapped = map_traces(
                payload, integration, system_route_map(conn, system_id),
                capability_action_types(conn, system_id),
            )
        except OtlpError as exc:
            store.record_activity(conn, integration["integration_id"], rejected=1, error=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        events: list[dict[str, Any]] = []
        correlated = 0
        for event in mapped["events"]:
            ref = event.get("decision_ref")
            if ref:
                entry = outcomes.verify_span_decision_ref(
                    conn, system_id, str(ref), (event.get("tool") or {}).get("name", ""),
                    level=str(event.get("evidence_level")),
                )
                if entry is None:
                    # Unverifiable reference: keep the event, drop the claim.
                    event.pop("decision_ref", None)
                    event.setdefault("attributes", {})["decision_ref_rejected"] = True
                elif event.get("evidence_level") == "route":
                    # The gateway access log already records this request; the
                    # app's route span would double-count it.
                    correlated += 1
                    continue
            events.append(event)

        result = pipeline.ingest(conn, integration, events)
        for route in mapped["discovered_routes"]:
            store.record_discovered_route(conn, system_id, route["method"], route["route"],
                                          "otel_http_span", route["count"])
        rejected_messages = mapped["rejected"] + [
            "; ".join(r["errors"]) for r in result["rejected"]
        ]
        rejected_count = len(mapped["rejected"]) + len(result["rejected"])
        store.record_activity(
            conn, integration["integration_id"],
            accepted=result["accepted"], rejected=rejected_count, duplicates=result["duplicates"],
            ignored=mapped["ignored"] + correlated,
            error=rejected_messages[0] if rejected_count and not result["accepted"] else None,
        )
        if result["accepted"]:
            pipeline.run_runtime_rules(conn, system_id)
    finally:
        conn.close()
    if result["accepted"]:
        refresh.schedule_assessment(system_id)
    body = _partial("rejectedSpans", rejected_count, rejected_messages)
    return JSONResponse(body, status_code=200)


@router.post("/v1/logs")
async def otlp_logs(request: Request) -> JSONResponse:
    integration = _integration(request)
    payload = await _json_body(request)
    system_id = integration["system_id"]
    conn = db.connect()
    accepted_total = 0
    try:
        try:
            mapped = map_access_logs(payload)
        except OtlpError as exc:
            store.record_activity(conn, integration["integration_id"], rejected=1, error=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rejected = list(mapped["rejected"])
        ignored = mapped["ignored"]
        for record in mapped["records"]:
            outcome = outcomes.apply_access_log(conn, integration, record)
            if outcome["status"] == "no_decision":
                ignored += 1  # not forwarded and no decision, e.g. Envoy's own /healthz
                continue
            if outcome["status"] == "mismatch":
                rejected.append("access log does not match the decision recorded for its request id")
            result = pipeline.ingest(conn, integration, outcome["events"])
            accepted_total += result["accepted"]
            rejected.extend("; ".join(r["errors"]) for r in result["rejected"])
        store.record_activity(
            conn, integration["integration_id"], accepted=accepted_total,
            rejected=len(rejected), ignored=ignored,
        )
        if accepted_total:
            pipeline.run_runtime_rules(conn, system_id)
    finally:
        conn.close()
    if accepted_total:
        refresh.schedule_assessment(system_id)
    return JSONResponse(_partial("rejectedLogRecords", len(rejected), rejected), status_code=200)
