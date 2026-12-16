"""Normalisation into the existing evidence pipeline, and what runs after it.

Every integration feeds the *same* ``events`` table and the *same* rules.
This module only adds what an integration knows and the SDK path did not
need: who delivered the event, through which transport, how much it should
be trusted, and which evidence class it belongs to.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sqlite3
from typing import Any

from .. import db
from ..validation import validate_event
from . import catalog, store

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "0.1"
MAX_EVENT_BYTES = 32_768
MAX_ATTRIBUTE_KEYS = 40
MAX_ATTRIBUTE_CHARS = 256

TRUST_SELF_REPORTED = "self_reported"
TRUST_GATEWAY_OBSERVED = "gateway_observed"
TRUST_AGENT7 = "agent7"
TRUST_ENFORCEMENT_POINT = "enforcement_point_reported"


def stable_id(prefix: str, *parts: Any) -> str:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}-{digest}"


def _hash_key() -> bytes | None:
    key = os.environ.get("AGENT7_HASH_KEY", "")
    return key.encode("utf-8") if key else None


def keyed_digest(text: str) -> tuple[str, str]:
    """HMAC-SHA256 with AGENT7_HASH_KEY when set; plain SHA-256 otherwise.

    Argument values and identifiers are often low-entropy (phone numbers,
    short ids), so an unkeyed hash can be reversed by guessing. Deployments
    set AGENT7_HASH_KEY from a secret manager.
    """
    key = _hash_key()
    if key:
        return "hmac-sha256", hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()
    return "sha256", hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_value(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    algo, digest = keyed_digest(text)
    return f"{algo}:{digest}"


def bounded_attributes(attrs: dict[str, Any]) -> dict[str, Any]:
    """Keep a small, flat, truncated attribute set; telemetry is untrusted."""
    out: dict[str, Any] = {}
    for key in sorted(attrs)[:MAX_ATTRIBUTE_KEYS]:
        value = attrs[key]
        if isinstance(value, (int, float, bool)) or value is None:
            out[str(key)[:80]] = value
        else:
            out[str(key)[:80]] = str(value)[:MAX_ATTRIBUTE_CHARS]
    return out


def stamp(
    event: dict[str, Any],
    integration: dict[str, Any],
    *,
    evidence_class: str,
    transport: str,
    trust: str,
    confidence: str = "high",
) -> dict[str, Any]:
    """Attach provenance. The integration's identity always wins over payload."""
    event["system_id"] = integration["system_id"]
    event["organization_id"] = integration["organization_id"]
    event["integration_id"] = integration["integration_id"]
    event.setdefault("deployment_id", integration.get("deployment_id") or "unknown")
    if not event.get("deployment_id"):
        event["deployment_id"] = integration.get("deployment_id") or "unknown"
    if not event.get("environment"):
        event["environment"] = integration.get("environment") or "unknown"
    event["evidence_class"] = evidence_class
    event["provenance"] = {
        "integration_id": integration["integration_id"],
        "integration_type": integration["integration_type"],
        "transport": transport,
        "trust": trust,
        "received_at": store.now_iso(),
    }
    event["confidence"] = confidence
    event.setdefault("schema_version", SCHEMA_VERSION)
    return event


def stamp_sdk_events(events: list[dict[str, Any]], integration: dict[str, Any]) -> None:
    """Provenance for SDK events posted with an integration token."""
    for event in events:
        if not isinstance(event, dict):
            continue
        # Only Agent7 may declare approval evidence uncollectable; a client
        # setting it would silence the approval rule for its own events.
        approval = event.get("approval")
        if isinstance(approval, dict) and approval.get("evidence") == "not_collectable":
            approval.pop("evidence", None)
        etype = str(event.get("event_type") or "")
        if etype == "action_decision":
            cls = catalog.EVIDENCE_EVALUATED
        elif etype.endswith("_end"):
            cls = catalog.EVIDENCE_REPORTED_EXECUTED
        else:
            cls = catalog.EVIDENCE_OBSERVED
        stamp(event, integration, evidence_class=cls, transport="sdk_http", trust=TRUST_SELF_REPORTED)


def ingest(
    conn: sqlite3.Connection, integration: dict[str, Any], events: list[dict[str, Any]]
) -> dict[str, Any]:
    """Validate and store already-normalised events. Never raises on bad data."""
    accepted = duplicates = 0
    rejected: list[dict[str, Any]] = []
    accepted_ids: list[str] = []
    for event in events:
        size = len(json.dumps(event, default=str))
        problems = ["event exceeds 32 KiB"] if size > MAX_EVENT_BYTES else validate_event(event)
        if problems:
            # Keep only the problem names (text before ':'): validation messages
            # can quote the offending value, and these surface in the dashboard.
            rejected.append({"event_id": event.get("event_id"),
                             "errors": sorted({str(p).split(":", 1)[0][:80] for p in problems})[:5]})
            continue
        if db.insert_event(conn, event, session_ref=event.get("session_id") or event.get("trace_id")):
            accepted += 1
            accepted_ids.append(event["event_id"])
        else:
            duplicates += 1
    return {"accepted": accepted, "duplicates": duplicates, "rejected": rejected, "event_ids": accepted_ids}


# ---------------------------------------------------------------------------
# After ingest: re-run the existing rule families
# ---------------------------------------------------------------------------

def latest_acap_version(conn: sqlite3.Connection, system_id: str) -> dict[str, Any] | None:
    versions = db.list_acap_versions(conn, system_id)
    if not versions:
        return None
    return db.get_acap_version(conn, system_id, versions[0]["acap_version_id"])


def run_runtime_rules(conn: sqlite3.Connection, system_id: str) -> dict[str, Any]:
    """Re-evaluate one system's runtime evidence against its latest ACAP.

    Each rule family replaces only its own findings (``upsert_findings``), so
    framework, gateway and cloud findings are never wiped by this run.
    """
    from ..rules import ACAP_RULE_IDS, run_all_acap_rules
    from .rules import GATEWAY_RULE_IDS, run_gateway_rules

    acap = latest_acap_version(conn, system_id)
    events = db.all_events_for_system(conn, system_id)
    summary: dict[str, Any] = {"system_id": system_id, "events": len(events), "acap_version_id": None}
    if acap is not None:
        findings = run_all_acap_rules(events, acap)
        db.upsert_findings(conn, findings, system_id=system_id, rule_ids=list(ACAP_RULE_IDS))
        summary["acap_version_id"] = acap.get("acap_version_id")
        summary["acap_findings"] = len(findings)
    gateway_findings = run_gateway_rules(conn, system_id, events)
    db.upsert_findings(conn, gateway_findings, system_id=system_id, rule_ids=list(GATEWAY_RULE_IDS))
    summary["gateway_findings"] = len(gateway_findings)
    return summary


def after_ingest(system_id: str) -> None:
    """Best-effort re-evaluation. Ingest must succeed even if rules fail."""
    conn = db.connect()
    try:
        run_runtime_rules(conn, system_id)
    except Exception:  # pragma: no cover - never fail an ingest on a rule bug
        logger.warning("post-ingest rule run failed for %s", system_id, exc_info=True)
    finally:
        conn.close()
