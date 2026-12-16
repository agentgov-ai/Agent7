"""Integration health and freshness.

Health is derived, never stored, so it cannot go stale itself: it is computed
from the last time the integration was heard from and what it last reported.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from . import catalog, store

HEALTH_PENDING = "pending"      # created, never heard from
HEALTH_HEALTHY = "healthy"      # heard from within the freshness window
HEALTH_STALE = "stale"          # was connected, has gone quiet
HEALTH_ERROR = "error"          # last contact reported an error
HEALTH_SUSPENDED = "suspended"
HEALTH_REVOKED = "revoked"


def freshness_window_seconds() -> int:
    try:
        return int(os.environ.get("AGENT7_FRESHNESS_SECONDS", "900"))
    except ValueError:
        return 900


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def age_seconds(ts: str | None, now: datetime | None = None) -> float | None:
    parsed = _parse(ts)
    if parsed is None:
        return None
    return max(0.0, ((now or datetime.now(timezone.utc)) - parsed).total_seconds())


def compute_health(integration: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    status = integration.get("status")
    window = int((integration.get("config") or {}).get("freshness_seconds") or freshness_window_seconds())
    last_seen = integration.get("last_seen_at")
    last_data = integration.get("last_sync_at") if integration.get("integration_type") in (
        catalog.CLOUD_GCP, catalog.CLOUD_AWS) else integration.get("last_event_at")
    seen_age = age_seconds(last_seen, now)
    data_age = age_seconds(last_data, now)
    error_age = age_seconds(integration.get("last_error_at"), now)

    if status == store.STATUS_REVOKED:
        state, why = HEALTH_REVOKED, "Integration revoked; its credentials no longer authenticate."
    elif status == store.STATUS_SUSPENDED:
        state, why = HEALTH_SUSPENDED, "Integration suspended by an operator."
    elif seen_age is None:
        state, why = HEALTH_PENDING, "No contact yet. Install the connector and send a validation request."
    elif error_age is not None and (seen_age is None or error_age <= seen_age + 1) and error_age <= window:
        state, why = HEALTH_ERROR, integration.get("last_error") or "Last contact reported an error."
    elif seen_age > window:
        state, why = HEALTH_STALE, f"No contact for {int(seen_age)} s (freshness window {window} s)."
    else:
        state, why = HEALTH_HEALTHY, "Connected and reporting."

    data_fresh = data_age is not None and data_age <= window
    return {
        "state": state,
        "explanation": why,
        "freshness_window_seconds": window,
        "last_seen_at": last_seen,
        "last_seen_age_seconds": seen_age,
        "last_data_at": last_data,
        "last_data_age_seconds": data_age,
        "data_fresh": data_fresh,
        "last_error": integration.get("last_error"),
        "last_error_at": integration.get("last_error_at"),
        "counters": {
            "accepted": integration.get("events_accepted", 0),
            "rejected": integration.get("events_rejected", 0),
            "duplicates": integration.get("events_duplicate", 0),
            "ignored": integration.get("spans_ignored", 0),
        },
    }


def public_integration(integration: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """API projection: health, capabilities and limits, never credential material."""
    item = {k: v for k, v in integration.items() if k not in {"credential_id"}}
    item["health"] = compute_health(integration, now)
    item["capabilities"] = catalog.describe(integration["integration_type"])
    return item
