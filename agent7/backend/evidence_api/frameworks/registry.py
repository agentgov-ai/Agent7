"""The framework source registry.

Responsibilities, and deliberately nothing else:

* read the configured sources,
* ask each publisher which release is current,
* retrieve it, conditionally where the publisher supports that,
* cache the raw bytes of every successful retrieval,
* diff it against the previous snapshot and record what moved,
* fall back to the last known snapshot when a publisher is unreachable and
  say so, with the snapshot's age,
* never write an empty or invented snapshot over a good one.

Assessment is a separate operation. Nothing here evaluates a system.
"""
from __future__ import annotations

import logging
import os
import socket
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from . import diff, store
from .adapters import SourceBlocked, SourceParseError, SourceUnavailable, get_adapter
from .model import (
    FrameworkSource,
    SourceSnapshot,
    content_hash,
    make_snapshot_id,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_SOURCES_PATH = REPO_ROOT / "agent7/control-library" / "framework-sources.yaml"
CACHE_DIR = REPO_ROOT / "artifacts" / "governance" / "framework-cache"

#: A snapshot older than this is reported stale. It stays usable -- an
#: out-of-date requirement with a visible age beats no requirement at all.
STALE_AFTER_DAYS = int(os.environ.get("AGENT7_FRAMEWORK_STALE_DAYS", "90"))

#: Default seconds between scheduled checks of one source.
DEFAULT_CHECK_INTERVAL = int(
    os.environ.get("AGENT7_FRAMEWORK_CHECK_INTERVAL_SECONDS", str(24 * 3600))
)

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


def load_source_config(path: Path | None = None) -> list[FrameworkSource]:
    """Read ``framework-sources.yaml`` into :class:`FrameworkSource` objects."""
    resolved = path or DEFAULT_SOURCES_PATH
    if not resolved.exists():
        logger.warning("framework source config not found at %s", resolved)
        return []
    document = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    sources: list[FrameworkSource] = []
    for entry in document.get("sources") or []:
        canonical = entry.get("canonical_url") or entry.get("source_url")
        fetch_url = entry.get("fetch_url") or entry.get("source_url") or canonical
        sources.append(
            FrameworkSource(
                source_id=entry["source_id"],
                framework_id=entry["framework_id"],
                framework_name=entry["framework_name"],
                publisher=entry["publisher"],
                canonical_url=canonical,
                fetch_url=fetch_url,
                adapter=entry["adapter"],
                source_format=entry.get("source_format", "unknown"),
                authority_type=entry.get("authority_type", "industry_consortium"),
                licence_or_attribution=entry.get("licence_or_attribution"),
                version_strategy=entry.get("version_strategy", "content_hash"),
                version_label=entry.get("version_label"),
                options=entry.get("options") or {},
                fallback_snapshot=entry.get("fallback_snapshot"),
                authority_note=(entry.get("authority_note") or "").strip() or None,
                check_interval_seconds=int(
                    entry.get("check_interval_seconds") or DEFAULT_CHECK_INTERVAL
                ),
                enabled=entry.get("enabled", True),
            )
        )
    return sources


def register_sources(
    conn: sqlite3.Connection, path: Path | None = None
) -> list[FrameworkSource]:
    """Make the configured sources visible in the database.

    Registration records *where content comes from*. It does not retrieve
    anything, so a freshly registered source is honestly ``never_synced``.
    """
    sources = load_source_config(path)
    for source in sources:
        store.upsert_source(conn, source)
    return sources


def _framework_version(source: FrameworkSource, metadata: dict[str, Any]) -> str:
    """The version label we assess against.

    Prefer the publisher's own identifier. Fall back to the configured label,
    then to the retrieval date -- never to a bare counter, which would hide
    which words were actually evaluated.
    """
    label = metadata.get("version_label") or source.version_label
    revision = metadata.get("upstream_revision") or metadata.get("revision")
    if label and revision and not str(label).startswith(str(revision)[:12]):
        return f"{label}+{str(revision)[:12]}"
    if label:
        return str(label)
    if revision:
        return str(revision)[:12]
    return datetime.now(timezone.utc).date().isoformat()


def _write_cache(source_id: str, snapshot_id: str, raw: bytes) -> str | None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = CACHE_DIR / f"{source_id}.{snapshot_id}.cache"
        target.write_bytes(raw)
        return str(target.relative_to(REPO_ROOT)).replace("\\", "/")
    except OSError:  # pragma: no cover - cache is best effort
        logger.warning("could not cache snapshot for %s", source_id, exc_info=True)
        return None


def read_cached_bytes(cache_ref: str | None) -> bytes | None:
    """Raw bytes of a stored snapshot, when the cache still holds them."""
    if not cache_ref:
        return None
    candidate = REPO_ROOT / cache_ref
    return candidate.read_bytes() if candidate.exists() else None


def _read_vendored(source: FrameworkSource) -> bytes | None:
    if not source.fallback_snapshot:
        return None
    candidate = REPO_ROOT / source.fallback_snapshot
    return candidate.read_bytes() if candidate.exists() else None


def snapshot_age_days(retrieved_at: str | None) -> float | None:
    if not retrieved_at:
        return None
    try:
        then = datetime.fromisoformat(retrieved_at)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() / 86400.0


def is_stale(retrieved_at: str | None, *, max_age_days: int = STALE_AFTER_DAYS) -> bool:
    age = snapshot_age_days(retrieved_at)
    return age is not None and age > max_age_days


def _next_check(source: FrameworkSource) -> str:
    interval = source.check_interval_seconds or DEFAULT_CHECK_INTERVAL
    return (datetime.now(timezone.utc) + timedelta(seconds=interval)).isoformat()


def _result(source_id: str, status: str, **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "source_id": source_id,
        "status": status,
        "error": None,
        "snapshot_id": None,
        "framework_version": None,
        "retrieved_at": None,
        "age_days": None,
        "requirement_count": 0,
        "created_new_version": False,
        "changes": {},
        "review_required": 0,
        "notes": [],
    }
    base.update(fields)
    return base


def sync_source(
    conn: sqlite3.Connection,
    source: FrameworkSource,
    *,
    allow_network: bool = True,
    trigger: str = "manual",
    force: bool = False,
) -> dict[str, Any]:
    """Check one source and store a snapshot of it if it changed.

    Outcomes:

    ``ok``         fresh content retrieved and stored
    ``unchanged``  the publisher confirmed nothing changed (a 304, or
                   identical content)
    ``stale``      publisher unreachable, an older snapshot is still in use
    ``failed``     publisher unreachable and we have nothing cached
    ``blocked``    the request was refused by Agent7's own egress policy
    """
    store.upsert_source(conn, source)
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    started = datetime.now(timezone.utc).isoformat()
    stored = store.get_source(conn, source.source_id) or {}
    existing = store.latest_snapshot(conn, source.source_id)

    def finish(
        result: dict[str, Any],
        *,
        http_status: int | None = None,
        fetch_url: str | None = None,
    ) -> dict[str, Any]:
        counts = result.get("changes") or {}
        store.record_sync_run(conn, {
            "run_id": run_id,
            "source_id": source.source_id,
            "started_at": started,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "status": result["status"],
            "trigger": trigger,
            "http_status": http_status,
            "fetch_url": fetch_url or source.fetch_url,
            "snapshot_id": result.get("snapshot_id"),
            "created_new_version": result.get("created_new_version"),
            "added_count": counts.get("added", 0),
            "changed_count": counts.get("changed", 0) + counts.get("renumbered", 0),
            "removed_count": counts.get("removed", 0),
            "error": result.get("error"),
            "payload": {"notes": result.get("notes", [])},
        })
        result["run_id"] = run_id
        return result

    try:
        adapter = get_adapter(source.adapter)
    except SourceParseError as exc:
        store.record_sync_result(
            conn, source.source_id, status="failed", error=str(exc),
            next_check_at=_next_check(source),
        )
        return finish(_result(source.source_id, "failed", error=str(exc)))

    raw: bytes | None = None
    metadata: dict[str, Any] = {}
    retrieval_mode = "network"
    notes: list[str] = []
    fetch_error: str | None = None
    http_status: int | None = None
    fetch_url = source.fetch_url
    etag = None if force else stored.get("etag")
    last_modified = None if force else stored.get("last_modified")
    discovered_version: str | None = None

    if allow_network:
        try:
            discovery = adapter.discover_version(source)
            notes.extend(discovery.get("notes") or [])
            discovered_version = discovery.get("version_label")

            fetched = adapter.fetch(source, etag=etag, last_modified=last_modified)
            http_status = fetched.status
            fetch_url = fetched.url or fetch_url

            if fetched.not_modified and existing:
                # The publisher confirmed nothing changed. This is the normal
                # outcome of a scheduled check and must not read as a failure.
                store.record_sync_result(
                    conn, source.source_id, status="unchanged",
                    snapshot_id=existing["snapshot_id"],
                    latest_discovered_version=discovered_version,
                    successful_version=existing["framework_version"],
                    next_check_at=_next_check(source),
                )
                age = snapshot_age_days(existing["retrieved_at"])
                return finish(_result(
                    source.source_id, "unchanged",
                    snapshot_id=existing["snapshot_id"],
                    framework_version=existing["framework_version"],
                    retrieved_at=existing["retrieved_at"],
                    age_days=round(age, 2) if age is not None else None,
                    requirement_count=existing["requirement_count"],
                    notes=notes + ["publisher returned 304 Not Modified"],
                ), http_status=304, fetch_url=fetch_url)

            raw = fetched.raw
            metadata = {
                **adapter.inspect(source, raw),
                "etag": fetched.etag,
                "last_modified": fetched.last_modified,
            }
            if discovered_version:
                metadata.setdefault("version_label", discovered_version)
            if discovery.get("revision"):
                metadata.setdefault("upstream_revision", discovery["revision"])
        except SourceBlocked as exc:
            # An egress-policy refusal is a configuration or security event,
            # never a transient outage, so it gets its own status.
            fetch_error = str(exc)
            notes.append(f"egress policy refused the request: {exc}")
            store.record_sync_result(
                conn, source.source_id, status="blocked", error=fetch_error,
                next_check_at=_next_check(source),
            )
            return finish(_result(
                source.source_id, "blocked", error=fetch_error, notes=notes,
                snapshot_id=existing["snapshot_id"] if existing else None,
            ), fetch_url=fetch_url)
        except (SourceUnavailable, SourceParseError) as exc:
            fetch_error = str(exc)
            notes.append(f"live retrieval failed: {exc}")
    else:
        fetch_error = "network retrieval disabled for this sync"
        notes.append(fetch_error)

    if raw is None:
        vendored = _read_vendored(source)
        if vendored is not None:
            raw = vendored
            retrieval_mode = "vendored"
            metadata = adapter.inspect(source, raw)
            notes.append(
                f"using vendored snapshot {source.fallback_snapshot}; "
                "requirement text is the publisher's as of that file's retrieval date"
            )

    if raw is None:
        if existing:
            age = snapshot_age_days(existing["retrieved_at"])
            store.record_sync_result(
                conn, source.source_id, status="stale", error=fetch_error,
                snapshot_id=existing["snapshot_id"],
                next_check_at=_next_check(source),
            )
            return finish(_result(
                source.source_id, "stale", error=fetch_error,
                snapshot_id=existing["snapshot_id"],
                framework_version=existing["framework_version"],
                retrieved_at=existing["retrieved_at"],
                age_days=round(age, 2) if age is not None else None,
                requirement_count=existing["requirement_count"],
                notes=notes + [
                    "retained the last successful snapshot; it was not replaced"
                ],
            ), http_status=http_status, fetch_url=fetch_url)

        store.record_sync_result(
            conn, source.source_id, status="failed", error=fetch_error,
            next_check_at=_next_check(source),
        )
        return finish(_result(
            source.source_id, "failed", error=fetch_error,
            notes=notes + [
                "no cached snapshot exists; requirements for this framework "
                "are not available and will be reported not_assessed"
            ],
        ), http_status=http_status, fetch_url=fetch_url)

    digest = content_hash(raw)
    snapshot_id = make_snapshot_id(source.source_id, digest)
    already = store.get_snapshot(conn, snapshot_id)
    if already:
        store.record_sync_result(
            conn, source.source_id, status="unchanged", snapshot_id=snapshot_id,
            latest_discovered_version=discovered_version,
            successful_version=already["framework_version"],
            etag=metadata.get("etag"), last_modified=metadata.get("last_modified"),
            content_hash=digest, next_check_at=_next_check(source),
        )
        age = snapshot_age_days(already["retrieved_at"])
        return finish(_result(
            source.source_id, "unchanged", snapshot_id=snapshot_id,
            framework_version=already["framework_version"],
            retrieved_at=already["retrieved_at"],
            age_days=round(age, 2) if age is not None else None,
            requirement_count=already["requirement_count"],
            notes=notes + ["source content unchanged since the last sync"],
        ), http_status=http_status, fetch_url=fetch_url)

    framework_version = _framework_version(source, metadata)
    try:
        requirements = adapter.parse(
            source, raw,
            framework_version=framework_version,
            snapshot_id=snapshot_id,
        )
    except SourceParseError as exc:
        store.record_sync_result(
            conn, source.source_id, status="failed", error=str(exc),
            snapshot_id=existing["snapshot_id"] if existing else None,
            next_check_at=_next_check(source),
        )
        return finish(_result(
            source.source_id, "failed", error=str(exc),
            snapshot_id=existing["snapshot_id"] if existing else None,
            framework_version=existing["framework_version"] if existing else None,
            retrieved_at=existing["retrieved_at"] if existing else None,
            requirement_count=existing["requirement_count"] if existing else 0,
            notes=notes + [
                "content was retrieved but could not be parsed; "
                "the previous snapshot was left untouched"
            ],
        ), http_status=http_status, fetch_url=fetch_url)

    previous_requirements = (
        store.list_requirements(conn, existing["snapshot_id"]) if existing else []
    )
    changes = diff.compare_snapshots(
        previous_requirements, requirements,
        previous_snapshot_id=existing["snapshot_id"] if existing else None,
        new_snapshot_id=snapshot_id,
        previous_version=existing["framework_version"] if existing else None,
        new_version=framework_version,
    )
    counts = diff.summarize(changes)
    review = diff.needs_review(changes)

    retrieved_at = datetime.now(timezone.utc).isoformat()
    cache_ref = _write_cache(source.source_id, snapshot_id, raw)
    snapshot = SourceSnapshot(
        snapshot_id=snapshot_id,
        source_id=source.source_id,
        framework_id=source.framework_id,
        framework_version=framework_version,
        retrieved_at=retrieved_at,
        source_hash=digest,
        cache_ref=cache_ref,
        retrieval_mode=retrieval_mode,
        requirement_count=len(requirements),
        upstream_revision=metadata.get("upstream_revision"),
        fetch_url=fetch_url,
        etag=metadata.get("etag"),
        last_modified=metadata.get("last_modified"),
        notes=notes,
    )
    created = store.insert_snapshot(conn, snapshot, requirements)
    store.insert_requirement_changes(
        conn, source.source_id, source.framework_id, changes,
        review_required_kinds=diff.REVIEW_REQUIRED_KINDS,
    )
    store.record_sync_result(
        conn, source.source_id, status="ok", snapshot_id=snapshot_id,
        latest_discovered_version=discovered_version or framework_version,
        successful_version=framework_version,
        etag=metadata.get("etag"), last_modified=metadata.get("last_modified"),
        content_hash=digest, changed=bool(existing),
        next_check_at=_next_check(source),
    )
    return finish(_result(
        source.source_id, "ok", snapshot_id=snapshot_id,
        framework_version=framework_version, retrieved_at=retrieved_at,
        age_days=0.0, requirement_count=len(requirements),
        created_new_version=created, changes=counts,
        review_required=len(review),
        retrieval_mode=retrieval_mode,
        upstream_revision=metadata.get("upstream_revision"),
        notes=notes,
    ), http_status=http_status, fetch_url=fetch_url)


def sync_all(
    conn: sqlite3.Connection,
    path: Path | None = None,
    *,
    allow_network: bool = True,
    trigger: str = "manual",
    due_only: bool = False,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Check every enabled source, or only those whose next check is due."""
    results: list[dict[str, Any]] = []
    for source in register_sources(conn, path):
        if not source.enabled:
            continue
        if due_only and not is_due(conn, source):
            continue
        results.append(sync_source(
            conn, source, allow_network=allow_network, trigger=trigger, force=force,
        ))
    return results


def is_due(conn: sqlite3.Connection, source: FrameworkSource) -> bool:
    """Whether this source's next scheduled check has arrived."""
    stored = store.get_source(conn, source.source_id)
    if not stored or not stored.get("next_check_at"):
        return True
    try:
        due = datetime.fromisoformat(stored["next_check_at"])
    except ValueError:
        return True
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= due


def ensure_bootstrapped(
    conn: sqlite3.Connection, path: Path | None = None
) -> None:
    """Register sources and load vendored snapshots, without touching the network.

    Called on API startup so a fresh database can serve requirements offline
    and so a publisher being slow can never delay startup. Fresh content
    comes from a check, not from importing this module.
    """
    for source in register_sources(conn, path):
        if not source.enabled:
            continue
        if store.latest_snapshot(conn, source.source_id):
            continue
        if not source.fallback_snapshot:
            continue
        if not (REPO_ROOT / source.fallback_snapshot).exists():
            continue
        try:
            sync_source(conn, source, allow_network=False, trigger="bootstrap")
        except Exception:  # pragma: no cover - bootstrap must never break startup
            logger.warning(
                "could not bootstrap framework source %s", source.source_id,
                exc_info=True,
            )


def source_status(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Registry view for the API and dashboard, with health and age attached."""
    rows = store.list_sources(conn)
    for row in rows:
        snapshot = (
            store.get_snapshot(conn, row["current_snapshot_id"])
            if row["current_snapshot_id"] else None
        ) or store.latest_snapshot(conn, row["source_id"])
        if snapshot:
            age = snapshot_age_days(snapshot["retrieved_at"])
            row["snapshot"] = {
                **snapshot,
                "age_days": round(age, 2) if age is not None else None,
                "stale": is_stale(snapshot["retrieved_at"]),
            }
            row["change_counts"] = store.change_counts(conn, snapshot["snapshot_id"])
        else:
            row["snapshot"] = None
            row["change_counts"] = {}
        row["snapshot_count"] = len(store.list_snapshots(conn, row["source_id"]))
        runs = store.list_sync_runs(conn, row["source_id"], limit=1)
        row["last_run"] = runs[0] if runs else None
        row["pending_review_count"] = len(
            store.requirements_needing_review(conn, row["framework_id"])
        )
        # One flag the dashboard can colour on, rather than re-deriving the
        # rule in JavaScript where it would drift from this one.
        row["health"] = (
            "blocked" if row["sync_status"] == "blocked"
            else "failed" if row["sync_status"] == "failed"
            else "stale" if (row["snapshot"] or {}).get("stale")
            else "never_synced" if row["sync_status"] == "never_synced"
            else "review_required" if row["pending_review_count"]
            else "ok"
        )
    return rows


def active_requirements(
    conn: sqlite3.Connection, framework_id: str | None = None
) -> list[dict[str, Any]]:
    """Requirements from each source's current snapshot.

    Each requirement carries the snapshot's freshness and any outstanding
    change review, so a caller can decide whether to trust it rather than
    having that decision made for them.
    """
    collected: list[dict[str, Any]] = []
    for row in store.list_sources(conn):
        if framework_id and row["framework_id"] != framework_id:
            continue
        snapshot_id = row["current_snapshot_id"]
        snapshot = store.get_snapshot(conn, snapshot_id) if snapshot_id else None
        if snapshot is None:
            snapshot = store.latest_snapshot(conn, row["source_id"])
        if snapshot is None:
            continue
        age = snapshot_age_days(snapshot["retrieved_at"])
        changes = {
            c["requirement_id"]: c
            for c in store.list_requirement_changes(
                conn, snapshot_id=snapshot["snapshot_id"]
            )
        }
        for requirement in store.list_requirements(conn, snapshot["snapshot_id"]):
            requirement["source_id"] = row["source_id"]
            requirement["publisher"] = row["publisher"]
            requirement["framework_name"] = row["framework_name"]
            requirement["authority_type"] = row["authority_type"]
            requirement["canonical_url"] = row["canonical_url"]
            requirement["licence_or_attribution"] = row["licence_or_attribution"]
            requirement["snapshot_retrieved_at"] = snapshot["retrieved_at"]
            requirement["snapshot_age_days"] = round(age, 2) if age is not None else None
            requirement["snapshot_stale"] = is_stale(snapshot["retrieved_at"])
            requirement["source_sync_status"] = row["sync_status"]
            requirement["source_last_checked_at"] = row["last_checked_at"]
            requirement["source_next_check_at"] = row["next_check_at"]
            change = changes.get(requirement["requirement_id"])
            requirement["last_change"] = change
            requirement["change_review_required"] = bool(
                change and change.get("review_status") == "review_required"
            )
            collected.append(requirement)
    return collected


def frameworks_without_requirements(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Registered sources that currently hold no requirements, and why.

    These must surface as ``not_assessed``; silently omitting them would read
    as "nothing to check here".
    """
    gaps: list[dict[str, Any]] = []
    for row in store.list_sources(conn):
        if not row["enabled"]:
            continue
        if store.latest_snapshot(conn, row["source_id"]):
            continue
        gaps.append({
            "source_id": row["source_id"],
            "framework_id": row["framework_id"],
            "framework_name": row["framework_name"],
            "publisher": row["publisher"],
            "sync_status": row["sync_status"],
            "last_error": row["last_error"],
            "last_checked_at": row["last_checked_at"],
            "canonical_url": row["canonical_url"],
            "reason": (
                row["last_error"]
                or "source has never been synced; run an explicit sync to retrieve it"
            ),
        })
    return gaps
