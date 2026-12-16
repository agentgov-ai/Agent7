"""Keep findings and framework results current after new evidence arrives.

Rules re-run synchronously (cheap, deterministic). The full requirement
assessment is heavier, so it is debounced per system on a background thread:
a burst of telemetry triggers one assessment, a few seconds after it settles.

``AGENT7_ASSESS_AFTER_INGEST``: ``async`` (default) | ``sync`` | ``off``.
"""
from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

_timers: dict[str, threading.Timer] = {}
_lock = threading.Lock()


def _mode() -> str:
    return os.environ.get("AGENT7_ASSESS_AFTER_INGEST", "async").strip().lower()


def _delay() -> float:
    try:
        return float(os.environ.get("AGENT7_ASSESS_DEBOUNCE_SECONDS", "5"))
    except ValueError:
        return 5.0


def _run(system_id: str) -> None:
    with _lock:
        _timers.pop(system_id, None)
    try:
        from ..assessment_runner import run_assessment_for_system

        run_assessment_for_system(system_id, reason="evidence_ingested")
    except Exception:  # pragma: no cover - background work must not crash the API
        logger.warning("post-ingest assessment failed for %s", system_id, exc_info=True)


def schedule_assessment(system_id: str) -> None:
    mode = _mode()
    if mode == "off":
        return
    if mode == "sync":
        _run(system_id)
        return
    with _lock:
        existing = _timers.get(system_id)
        if existing is not None:
            existing.cancel()
        timer = threading.Timer(_delay(), _run, args=(system_id,))
        timer.daemon = True
        _timers[system_id] = timer
        timer.start()
