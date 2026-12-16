"""Validation of per-integration configuration.

Configuration is customer input and drives security decisions (which route is
which capability), so it is validated strictly and rejected rather than
"fixed up" when malformed.
"""
from __future__ import annotations

import re
from typing import Any

from . import catalog

HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
_SEGMENT = re.compile(r"^(\{[a-z_][a-z0-9_]{0,40}\}|[A-Za-z0-9._~-]{1,80})$")
_CAPABILITY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,120}$")
_PROJECT = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_REGION = re.compile(r"^[a-z]+-[a-z]+[0-9]$")
#: Cost-attribution labels an operator puts on an agent (integration), e.g. department "finance".
_LABEL = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
COST_LABELS = ("department", "team")
UNMAPPED_POLICIES = ("deny", "record_only")


class ConfigError(ValueError):
    pass


def _validate_route_map(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 200:
        raise ConfigError("route_map must be a list of at most 200 entries")
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"route_map[{index}] must be an object")
        method = str(item.get("method") or "").upper()
        path = str(item.get("path") or "")
        capability = str(item.get("capability") or "")
        if method not in HTTP_METHODS:
            raise ConfigError(f"route_map[{index}].method must be one of {sorted(HTTP_METHODS)}")
        if not path.startswith("/") or path != path.rstrip("/") and path != "/":
            raise ConfigError(f"route_map[{index}].path must start with '/' and not end with '/'")
        segments = [s for s in path.split("/")[1:]]
        if not segments or any(not _SEGMENT.match(s) for s in segments):
            raise ConfigError(
                f"route_map[{index}].path segments must be literals or {{param}} placeholders"
            )
        if not _CAPABILITY.match(capability):
            raise ConfigError(f"route_map[{index}].capability is not a valid capability name")
        key = (method, path)
        if key in seen:
            raise ConfigError(f"route_map has a duplicate entry for {method} {path}")
        seen.add(key)
        out.append({"method": method, "path": path, "capability": capability})
    return out


def validate_config(integration_type: str, raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(raw or {})
    out: dict[str, Any] = {}
    if "freshness_seconds" in cfg:
        try:
            fresh = int(cfg["freshness_seconds"])
        except (TypeError, ValueError) as exc:
            raise ConfigError("freshness_seconds must be an integer") from exc
        if not 60 <= fresh <= 86_400:
            raise ConfigError("freshness_seconds must be between 60 and 86400")
        out["freshness_seconds"] = fresh
    for label in COST_LABELS:
        if cfg.get(label) in (None, ""):
            continue
        value = str(cfg[label]).strip().lower()
        if not _LABEL.match(value):
            raise ConfigError(f"{label} must be 1-64 characters: lowercase letters, digits, '.', '_' or '-'")
        out[label] = value

    if integration_type == catalog.GATEWAY:
        out["route_map"] = _validate_route_map(cfg.get("route_map"))
        policy = str(cfg.get("unmapped_policy") or "deny")
        if policy not in UNMAPPED_POLICIES:
            raise ConfigError(f"unmapped_policy must be one of {UNMAPPED_POLICIES}")
        out["unmapped_policy"] = policy
        max_body = int(cfg.get("max_body_bytes") or 8192)
        if not 0 <= max_body <= 65_536:
            raise ConfigError("max_body_bytes must be between 0 and 65536")
        out["max_body_bytes"] = max_body
        out["enforcement_point"] = str(cfg.get("enforcement_point") or "envoy_ext_authz")[:64]
    elif integration_type == catalog.OTEL_COLLECTOR:
        out["route_map"] = _validate_route_map(cfg.get("route_map"))
    elif integration_type == catalog.CLOUD_GCP:
        project = str(cfg.get("project_id") or "")
        if not _PROJECT.match(project):
            raise ConfigError("project_id must be a valid GCP project id")
        regions = cfg.get("regions") or ["us-central1"]
        if not isinstance(regions, list) or not 1 <= len(regions) <= 10:
            raise ConfigError("regions must be a list of 1-10 regions")
        for region in regions:
            if not _REGION.match(str(region)):
                raise ConfigError(f"invalid region: {region!r}")
        out["project_id"] = project
        out["regions"] = [str(r) for r in regions]
        if cfg.get("service_account"):
            out["service_account"] = str(cfg["service_account"])[:200]
        # Services whose ingress must be the governed gateway (bypass check).
        gated = cfg.get("gated_services") or []
        if not isinstance(gated, list):
            raise ConfigError("gated_services must be a list of Cloud Run service names")
        out["gated_services"] = [str(s)[:63] for s in gated]
        audit_hours = int(cfg.get("audit_lookback_hours") or 24)
        if not 1 <= audit_hours <= 720:
            raise ConfigError("audit_lookback_hours must be between 1 and 720")
        out["audit_lookback_hours"] = audit_hours
    elif integration_type == catalog.SDK:
        pass
    else:
        raise ConfigError(f"integration type {integration_type!r} is not implemented")
    return out


def match_route(route_map: list[dict[str, str]], method: str, path: str) -> dict[str, Any] | None:
    """Strict template match. Returns the entry plus extracted params, or None.

    Matching is segment-for-segment on an already-normalised path: no
    wildcards, no prefix matches, no case folding. A path that is ambiguous
    or unusual simply does not match, and an unmatched path is denied in
    enforce mode -- the safe direction for a security boundary.
    """
    if not path.startswith("/") or "//" in path or "/./" in path or "/../" in path or path.endswith("/.."):
        return None
    if "%" in path or "\\" in path:
        return None
    parts = path.split("/")[1:]
    for entry in route_map:
        if entry["method"] != method.upper():
            continue
        template = entry["path"].split("/")[1:]
        if len(template) != len(parts):
            continue
        params: dict[str, str] = {}
        for tseg, pseg in zip(template, parts):
            if tseg.startswith("{") and tseg.endswith("}"):
                if not pseg or not _SEGMENT.match(pseg):
                    break
                params[tseg[1:-1]] = pseg
            elif tseg != pseg:
                break
        else:
            return {**entry, "params": params}
    return None
