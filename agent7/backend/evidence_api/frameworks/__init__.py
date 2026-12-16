"""Framework source registry: authoritative sources, snapshots, requirements.

Content retrieved here is the publisher's. Agent7's mapping of a requirement
to a technical control lives in ``agent7/control-library/framework-mappings/`` and is
deliberately kept out of this package so that re-syncing a source can never
rewrite our interpretation, and our interpretation can never be mistaken for
official wording.
"""
from __future__ import annotations

from .model import (
    FrameworkSource,
    Requirement,
    SourceSnapshot,
    content_hash,
    make_requirement_uid,
    make_snapshot_id,
)
from .registry import (
    STALE_AFTER_DAYS,
    active_requirements,
    ensure_bootstrapped,
    frameworks_without_requirements,
    is_stale,
    load_source_config,
    register_sources,
    snapshot_age_days,
    source_status,
    sync_all,
    sync_source,
)

__all__ = [
    "FrameworkSource",
    "Requirement",
    "STALE_AFTER_DAYS",
    "SourceSnapshot",
    "active_requirements",
    "content_hash",
    "ensure_bootstrapped",
    "frameworks_without_requirements",
    "is_stale",
    "load_source_config",
    "make_requirement_uid",
    "make_snapshot_id",
    "register_sources",
    "snapshot_age_days",
    "source_status",
    "sync_all",
    "sync_source",
]
