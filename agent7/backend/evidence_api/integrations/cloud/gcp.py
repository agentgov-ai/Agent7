"""Google Cloud read-only connector: Cloud Run inventory + Admin Activity logs.

APIs used (verified against Google's REST reference, 2026-10-23):

* ``GET https://run.googleapis.com/v2/projects/{p}/locations/{region}/services``
  -- needs ``run.services.list``; the ``-`` wildcard location is NOT supported,
  so each configured region is listed separately.
* ``GET https://run.googleapis.com/v2/{service}:getIamPolicy``
  -- needs ``run.services.getIamPolicy`` (included in ``roles/run.viewer``).
* ``POST https://logging.googleapis.com/v2/entries:list``
  -- needs ``logging.logEntries.list`` (``roles/logging.viewer``); Admin
  Activity audit logs are always written and cannot be disabled.

Credentials: the access token comes from the metadata server of the runtime
Agent7 itself runs on (workload identity). Nothing is pasted or stored. For
local development only, ``AGENT7_GCP_ACCESS_TOKEN`` may hold a short-lived
token from ``gcloud auth print-access-token``.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from .base import (
    PERMISSION_DENIED,
    PERMISSION_ERROR,
    PERMISSION_OK,
    ConnectorResult,
    HttpFn,
    default_http,
)

RUN_API = "https://run.googleapis.com/v2"
LOGGING_API = "https://logging.googleapis.com/v2/entries:list"
METADATA_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"

PERM_LIST = "run.services.list"
PERM_IAM = "run.services.getIamPolicy"
PERM_LOGS = "logging.logEntries.list"
REQUIRED_PERMISSIONS = (PERM_LIST, PERM_IAM, PERM_LOGS)

PUBLIC_MEMBERS = {"allUsers", "allAuthenticatedUsers"}
MAX_SERVICES_PER_REGION = 500
MAX_AUDIT_ENTRIES = 200


def _oid(*parts: Any) -> str:
    return "OBS-" + hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:20]


def _redact_principal(principal: str | None) -> str | None:
    """Keep service accounts readable; hash people's email addresses."""
    if not principal:
        return None
    if principal.endswith(".gserviceaccount.com"):
        return principal
    from ..pipeline import keyed_digest

    domain = principal.split("@", 1)[1] if "@" in principal else "unknown"
    algo, digest = keyed_digest(principal.lower())
    return f"user:{algo}:{digest[:16]}@{domain}"


class GcpCloudRunConnector:
    provider = "gcp"

    def __init__(self, http: HttpFn | None = None, token: str | None = None) -> None:
        self._http = http or default_http
        self._token = token

    # -- auth -----------------------------------------------------------------
    def _access_token(self) -> str | None:
        if self._token:
            return self._token
        dev = os.environ.get("AGENT7_GCP_ACCESS_TOKEN")
        if dev:
            return dev.strip()
        status, body = self._http("GET", METADATA_TOKEN, {"Metadata-Flavor": "Google"}, None)
        if status == 200 and isinstance(body, dict) and body.get("access_token"):
            return str(body["access_token"])
        return None

    def _call(self, result: ConnectorResult, permission: str, method: str, url: str,
              headers: dict[str, str], body: dict[str, Any] | None = None) -> Any:
        status, payload = self._http(method, url, headers, body)
        if status == 200:
            result.mark(permission, PERMISSION_OK)
            return payload if payload is not None else {}
        message = ""
        if isinstance(payload, dict):
            message = str((payload.get("error") or {}).get("message") or "")[:300]
        if status in (401, 403):
            result.mark(permission, PERMISSION_DENIED)
            result.errors.append(f"{permission}: HTTP {status} {message}".strip())
        else:
            result.mark(permission, PERMISSION_ERROR)
            result.errors.append(f"{permission}: HTTP {status or 'unreachable'} {message}".strip())
        return None

    # -- collection -----------------------------------------------------------
    def collect(self, integration: dict[str, Any]) -> ConnectorResult:
        cfg = integration.get("config") or {}
        project = cfg["project_id"]
        regions = cfg.get("regions") or ["us-central1"]
        result = ConnectorResult()
        token = self._access_token()
        if not token:
            for perm in REQUIRED_PERMISSIONS:
                result.permissions[perm] = PERMISSION_ERROR
            result.errors.append(
                "no credentials: Agent7 is not running with a Google workload identity "
                "(metadata server unavailable) and AGENT7_GCP_ACCESS_TOKEN is not set"
            )
            return result
        headers = {"Authorization": f"Bearer {token}"}
        observed_at = datetime.now(timezone.utc).isoformat()
        services_seen = 0

        for region in regions:
            page_token = None
            listed = 0
            while True:
                url = f"{RUN_API}/projects/{quote(project)}/locations/{quote(region)}/services?pageSize=100"
                if page_token:
                    url += f"&pageToken={quote(page_token)}"
                payload = self._call(result, PERM_LIST, "GET", url, headers)
                if payload is None:
                    break
                for service in payload.get("services") or []:
                    listed += 1
                    if listed > MAX_SERVICES_PER_REGION:
                        result.errors.append(f"{region}: more than {MAX_SERVICES_PER_REGION} services; truncated")
                        break
                    services_seen += 1
                    result.observations.append(
                        self._service_observation(result, integration, region, service, headers, observed_at)
                    )
                page_token = payload.get("nextPageToken")
                if not page_token or listed > MAX_SERVICES_PER_REGION:
                    break

        audit = self._audit_entries(result, integration, project, headers, cfg)
        result.observations.extend(audit)
        result.summary = {
            "project_id": project,
            "regions": regions,
            "services": services_seen,
            "audit_entries": len(audit),
        }
        return result

    def _service_observation(
        self, result: ConnectorResult, integration: dict[str, Any], region: str,
        service: dict[str, Any], headers: dict[str, str], observed_at: str,
    ) -> dict[str, Any]:
        name = str(service.get("name") or "")
        short = name.rsplit("/", 1)[-1]
        template = service.get("template") or {}
        containers = []
        ingress_container = None
        for container in template.get("containers") or []:
            ports = [p.get("containerPort") for p in container.get("ports") or [] if isinstance(p, dict)]
            entry = {"name": container.get("name"), "image": str(container.get("image") or "")[:300],
                     "ports": ports}
            containers.append(entry)
            if ports:
                ingress_container = entry
        policy = self._call(result, PERM_IAM, "GET", f"{RUN_API}/{name}:getIamPolicy", headers)
        invoker_members: list[str] | None = None
        if policy is not None:
            invoker_members = []
            for binding in policy.get("bindings") or []:
                if binding.get("role") == "roles/run.invoker":
                    invoker_members.extend(str(m) for m in binding.get("members") or [])
        public = (
            bool(service.get("invokerIamDisabled"))
            or (invoker_members is not None and bool(PUBLIC_MEMBERS & set(invoker_members)))
        )
        payload = {
            "service": short,
            "resource": name,
            "region": region,
            "uri": service.get("uri"),
            "ingress": service.get("ingress"),
            "invoker_iam_disabled": bool(service.get("invokerIamDisabled")),
            "invoker_public": public if invoker_members is not None or service.get("invokerIamDisabled") else None,
            "invoker_members_public": sorted(PUBLIC_MEMBERS & set(invoker_members or [])),
            "iam_policy_readable": policy is not None,
            "service_account": template.get("serviceAccount") or None,
            "containers": containers,
            "container_count": len(containers),
            "ingress_container": ingress_container,
            "default_uri_disabled": bool(service.get("defaultUriDisabled")),
            "update_time": service.get("updateTime"),
            "last_modifier": _redact_principal(service.get("lastModifier")),
            "labels": {k: str(v)[:63] for k, v in (service.get("labels") or {}).items()},
        }
        content_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
        return {
            "observation_id": _oid(integration["integration_id"], name, content_hash),
            "integration_id": integration["integration_id"],
            "organization_id": integration["organization_id"],
            "system_id": integration["system_id"],
            "provider": "gcp",
            "kind": "resource_snapshot",
            "resource_type": "run.googleapis.com/Service",
            "resource_name": name,
            "observed_at": observed_at,
            "evidence_class": "config_observation",
            "trust": "provider_api",
            "data": payload,
        }

    def _audit_entries(
        self, result: ConnectorResult, integration: dict[str, Any], project: str,
        headers: dict[str, str], cfg: dict[str, Any],
    ) -> list[dict[str, Any]]:
        since = datetime.now(timezone.utc) - timedelta(hours=int(cfg.get("audit_lookback_hours") or 24))
        log_name = f"projects/{project}/logs/cloudaudit.googleapis.com%2Factivity"
        body = {
            "resourceNames": [f"projects/{project}"],
            "filter": (
                f'logName="{log_name}" AND protoPayload.serviceName="run.googleapis.com" '
                f'AND timestamp>="{since.strftime("%Y-%m-%dT%H:%M:%SZ")}"'
            ),
            "orderBy": "timestamp desc",
            "pageSize": 100,
        }
        payload = self._call(result, PERM_LOGS, "POST", LOGGING_API, headers, body)
        if payload is None:
            return []
        out = []
        for entry in (payload.get("entries") or [])[:MAX_AUDIT_ENTRIES]:
            proto = entry.get("protoPayload") or {}
            insert_id = str(entry.get("insertId") or "")
            out.append({
                "observation_id": _oid(integration["integration_id"], "audit", insert_id, entry.get("timestamp")),
                "integration_id": integration["integration_id"],
                "organization_id": integration["organization_id"],
                "system_id": integration["system_id"],
                "provider": "gcp",
                "kind": "audit_log_entry",
                "resource_type": "cloudaudit.googleapis.com/activity",
                "resource_name": str(proto.get("resourceName") or "")[:300],
                "observed_at": str(entry.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                "evidence_class": "config_observation",
                "trust": "provider_api",
                "data": {
                    "method": str(proto.get("methodName") or "")[:200],
                    "principal": _redact_principal((proto.get("authenticationInfo") or {}).get("principalEmail")),
                    "status_code": (proto.get("status") or {}).get("code", 0),
                    "severity": entry.get("severity"),
                    "insert_id": insert_id[:120],
                },
            })
        return out
