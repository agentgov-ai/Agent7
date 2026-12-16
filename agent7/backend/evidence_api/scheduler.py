"""Background scheduling for source checks and reassessment.

Two operations, deliberately separate:

**Source synchronisation** asks each publisher whether its publication
changed, and imports it if so. It touches the network.

**Reassessment** evaluates current requirements against current evidence. It
touches only the database.

They are separate because they fail differently and are wanted at different
times: a publisher being unreachable must never stop a system from being
reassessed against the requirements we already hold, and a reassessment must
never silently pick up half-imported requirements.

Deployment shape: a daemon thread inside the API process, plus a CLI that
does the same work for operators who would rather drive it from cron or a
systemd timer. There is no new infrastructure here on purpose -- this project
has no broker and does not need one for a once-a-day check.

Multiple workers are handled with a short-lived database lock, so two API
processes starting at the same second do not both sync the same source.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import db
from .frameworks import registry, store

logger = logging.getLogger(__name__)


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _seconds(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


class SchedulerConfig:
    """Everything the scheduler reads from the environment.

    Read once at construction so a running scheduler has stable settings,
    and so the effective configuration can be shown in the API.
    """

    def __init__(self) -> None:
        #: Master switch. Set false to disable all background work; manual
        #: sync through the API and CLI keeps working.
        self.enabled = _flag("AGENT7_SCHEDULER_ENABLED", True)
        #: How often the loop wakes up to look for due work.
        self.tick_seconds = _seconds("AGENT7_SCHEDULER_TICK_SECONDS", 3600)
        #: Default gap between checks of one source, overridable per source.
        self.source_interval_seconds = _seconds(
            "AGENT7_FRAMEWORK_CHECK_INTERVAL_SECONDS", 24 * 3600
        )
        #: Gap between periodic reassessments of a system.
        self.assess_interval_seconds = _seconds(
            "AGENT7_ASSESS_INTERVAL_SECONDS", 24 * 3600
        )
        #: Checking publishers during startup would make the API's readiness
        #: depend on third-party availability, so it is off by default.
        self.sync_on_startup = _flag("AGENT7_SYNC_ON_STARTUP", False)
        #: Delay before the first tick, so startup is never blocked.
        self.initial_delay_seconds = _seconds("AGENT7_SCHEDULER_INITIAL_DELAY", 30)
        self.lock_ttl_seconds = _seconds("AGENT7_SCHEDULER_LOCK_TTL", 900)
        #: Allows tests and air-gapped deployments to schedule without egress.
        self.allow_network = _flag("AGENT7_SCHEDULER_ALLOW_NETWORK", True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "tick_seconds": self.tick_seconds,
            "source_interval_seconds": self.source_interval_seconds,
            "assess_interval_seconds": self.assess_interval_seconds,
            "sync_on_startup": self.sync_on_startup,
            "initial_delay_seconds": self.initial_delay_seconds,
            "allow_network": self.allow_network,
        }


SYNC_LOCK = "framework_sync"
ASSESS_LOCK = "framework_assess"


def run_due_syncs(
    config: SchedulerConfig | None = None,
    *,
    trigger: str = "scheduled",
    force_all: bool = False,
) -> dict[str, Any]:
    """Check every source whose next check is due.

    Returns a summary including whether a meaningful change was imported,
    which is what decides whether a reassessment follows.
    """
    settings = config or SchedulerConfig()
    conn = db.connect()
    try:
        if not store.acquire_lock(
            conn, SYNC_LOCK, registry.WORKER_ID, settings.lock_ttl_seconds
        ):
            # Another worker is already doing this. Skipping is correct:
            # duplicating the work would race to write the same snapshot.
            return {
                "ran": False,
                "reason": "another worker holds the synchronisation lock",
                "results": [],
            }
        try:
            results = registry.sync_all(
                conn,
                allow_network=settings.allow_network,
                trigger=trigger,
                due_only=not force_all,
            )
        finally:
            store.release_lock(conn, SYNC_LOCK, registry.WORKER_ID)
    finally:
        conn.close()

    changed = [
        r for r in results
        if r["status"] == "ok" and r.get("created_new_version")
    ]
    return {
        "ran": True,
        "checked": len(results),
        "changed": [r["source_id"] for r in changed],
        "requires_reassessment": bool(changed),
        "results": results,
    }


def systems_needing_assessment(
    conn: Any, interval_seconds: int, *, force: bool = False
) -> list[str]:
    """Systems whose last assessment is older than the interval.

    A system that has never been assessed is always included: never having
    looked is not the same as having looked and found nothing.
    """
    known = sorted(db.list_known_system_ids(conn))
    if force:
        return known
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=interval_seconds)
    due: list[str] = []
    for system_id in known:
        assessments = db.list_assessments(conn, system_id)
        if not assessments:
            due.append(system_id)
            continue
        created = assessments[0].get("created_at") or assessments[0].get("assessed_at")
        try:
            when = datetime.fromisoformat(str(created))
        except (TypeError, ValueError):
            due.append(system_id)
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when < cutoff:
            due.append(system_id)
    return due


def run_due_assessments(
    config: SchedulerConfig | None = None,
    *,
    force: bool = False,
    reason: str = "scheduled",
    assess: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    """Reassess every system that is due.

    ``assess`` is injected so this module never imports the API, which would
    be circular. The default resolves the real assessment runner lazily.
    """
    settings = config or SchedulerConfig()
    if assess is None:
        from .assessment_runner import run_assessment_for_system as assess

    conn = db.connect()
    try:
        if not store.acquire_lock(
            conn, ASSESS_LOCK, registry.WORKER_ID, settings.lock_ttl_seconds
        ):
            return {
                "ran": False,
                "reason": "another worker holds the assessment lock",
                "assessed": [],
            }
        try:
            due = systems_needing_assessment(
                conn, settings.assess_interval_seconds, force=force
            )
        finally:
            store.release_lock(conn, ASSESS_LOCK, registry.WORKER_ID)
    finally:
        conn.close()

    assessed: list[dict[str, Any]] = []
    for system_id in due:
        try:
            result = assess(system_id, reason)
            assessed.append({
                "system_id": system_id,
                "assessment_id": (result or {}).get("assessment_id"),
                "overall_status": (result or {}).get("overall_status"),
            })
        except Exception:  # pragma: no cover - one bad system must not stop the rest
            logger.warning(
                "scheduled assessment failed for %s", system_id, exc_info=True,
            )
            assessed.append({"system_id": system_id, "error": "assessment failed"})
    return {"ran": True, "due": len(due), "assessed": assessed}


class FrameworkScheduler:
    """Daemon thread that checks sources and reassesses systems."""

    def __init__(self, config: SchedulerConfig | None = None) -> None:
        self.config = config or SchedulerConfig()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_sync: dict[str, Any] | None = None
        self.last_assessment: dict[str, Any] | None = None
        self.started_at: str | None = None
        self.tick_count = 0

    # --- lifecycle --------------------------------------------------------

    def start(self) -> bool:
        if not self.config.enabled:
            logger.info("framework scheduler disabled by configuration")
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="agent7-framework-scheduler", daemon=True,
        )
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._thread.start()
        logger.info(
            "framework scheduler started: tick %ss, source interval %ss",
            self.config.tick_seconds, self.config.source_interval_seconds,
        )
        return True

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # --- the loop ---------------------------------------------------------

    def _loop(self) -> None:
        # Never check publishers while the API is still coming up: readiness
        # must not depend on a third party being reachable.
        if self._stop.wait(self.config.initial_delay_seconds):
            return
        if self.config.sync_on_startup:
            self.tick()
        while not self._stop.wait(self.config.tick_seconds):
            self.tick()

    def tick(self) -> dict[str, Any]:
        """One scheduling pass. Safe to call directly from a test or the CLI."""
        self.tick_count += 1
        summary: dict[str, Any] = {"tick": self.tick_count}
        try:
            sync = run_due_syncs(self.config)
            self.last_sync = sync
            summary["sync"] = {
                "ran": sync["ran"],
                "checked": sync.get("checked", 0),
                "changed": sync.get("changed", []),
            }
            # A source that actually changed forces reassessment now; nothing
            # else should wait a day to notice a new requirement.
            assessment = run_due_assessments(
                self.config,
                force=sync.get("requires_reassessment", False),
                reason=(
                    "framework_source_changed"
                    if sync.get("requires_reassessment") else "scheduled"
                ),
            )
            self.last_assessment = assessment
            summary["assessment"] = {
                "ran": assessment["ran"],
                "due": assessment.get("due", 0),
            }
        except Exception:  # pragma: no cover - the loop must survive anything
            logger.warning("scheduler tick failed", exc_info=True)
            summary["error"] = "tick failed; see logs"
        return summary

    # --- introspection ----------------------------------------------------

    def status(self) -> dict[str, Any]:
        conn = db.connect()
        try:
            sources = registry.source_status(conn)
            locks = store.list_locks(conn)
        finally:
            conn.close()
        next_checks = [
            s["next_check_at"] for s in sources if s.get("next_check_at")
        ]
        return {
            "enabled": self.config.enabled,
            "running": self.running,
            "started_at": self.started_at,
            "tick_count": self.tick_count,
            "config": self.config.to_dict(),
            "next_source_check_at": min(next_checks) if next_checks else None,
            "last_sync": self.last_sync,
            "last_assessment": self.last_assessment,
            "active_locks": locks,
        }


#: Process-wide scheduler, started by the API's startup hook.
_scheduler: FrameworkScheduler | None = None


def get_scheduler() -> FrameworkScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = FrameworkScheduler()
    return _scheduler


def start_scheduler() -> FrameworkScheduler:
    scheduler = get_scheduler()
    scheduler.start()
    return scheduler


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.stop()
        _scheduler = None
