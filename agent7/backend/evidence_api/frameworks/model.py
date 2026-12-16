"""Normalized data model for framework sources, snapshots and requirements.

Four things are kept deliberately separate:

``FrameworkSource``
    Where authoritative content comes from and how to retrieve it. Configuration.

``SourceSnapshot``
    One successful retrieval of that source: its hash, its timestamp, the
    publisher's own version identifier. Immutable once written.

``Requirement``
    One normalized requirement parsed out of a snapshot. Carries the
    publisher's original ID and text verbatim. It never carries Agent7
    mappings -- those live in a separate mapping file so that re-syncing a
    source can never silently rewrite our interpretation of it, and so that
    our interpretation can never be mistaken for official wording.

``RequirementChange``
    What moved between two snapshots of the same source.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

SCHEMA_VERSION = "1.1"

#: Lifecycle of a source as the registry sees it.
SYNC_STATUSES = ("never_synced", "ok", "unchanged", "stale", "failed", "blocked")

#: What a human still owes a requirement before its result can be trusted.
REVIEW_STATUSES = ("not_required", "pending_review", "reviewed", "rejected")

#: How a requirement relates to its framework. The distinction matters most
#: for NIST, where a Core outcome is the framework's own normative statement
#: and a Playbook suggested action is optional implementation guidance that
#: must never be evaluated as if it were mandatory.
REQUIREMENT_KINDS = (
    "core_outcome",       # a normative framework outcome
    "legal_provision",    # binding legal text (article, annex)
    "risk_entry",         # a named risk/vulnerability entry (OWASP)
    "suggested_action",   # optional implementation guidance
    "guidance",           # non-binding publisher guidance
)

#: How the registry decides which release is current.
VERSION_STRATEGIES = (
    "release_directory",   # newest year-named release dir in a git repo
    "content_hash",        # no published version; change is hash change
    "consolidated_date",   # newest dated consolidated legal version
    "pinned",              # operator pinned an explicit version
)

#: Classification of the publisher's standing, so the dashboard can say
#: whether a requirement is law, a standard, or guidance.
AUTHORITY_TYPES = (
    "regulator",            # binding legal text
    "standards_body",       # national/international standard
    "industry_consortium",  # community/industry publication
)

CHANGE_KINDS = ("added", "changed", "unchanged", "removed", "unable_to_compare")


def content_hash(payload: str | bytes) -> str:
    """Stable SHA-256 over retrieved source content.

    Line endings are normalized to LF before hashing. A vendored snapshot
    checked out on Windows under ``core.autocrlf`` is byte-different from the
    same content fetched over the wire, and without this every such checkout
    would present itself as a new framework version -- inventing history
    where the publisher changed nothing. The raw bytes are still cached
    exactly as retrieved; only the identity is normalized.
    """
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def text_hash(value: str | None) -> str:
    """Hash of one requirement's normative text, for change detection.

    Whitespace is collapsed first: a publisher re-wrapping a paragraph is not
    a change of meaning and must not force every mapping back into review.
    """
    normalized = " ".join((value or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class FrameworkSource:
    """An authoritative publication we retrieve requirements from."""

    source_id: str
    framework_id: str
    framework_name: str
    publisher: str
    #: Stable human-facing landing page for the publication.
    canonical_url: str
    #: Machine-readable endpoint actually retrieved.
    fetch_url: str
    adapter: str
    source_format: str = "unknown"
    authority_type: str = "industry_consortium"
    licence_or_attribution: str | None = None
    version_strategy: str = "content_hash"
    #: The publisher's own version/publication identifier, when they state one.
    version_label: str | None = None
    #: Adapter-specific retrieval parameters (repo, path, pinned ref, ...).
    options: dict[str, Any] = field(default_factory=dict)
    #: Vendored snapshot used when the network is unavailable or blocked.
    fallback_snapshot: str | None = None
    #: Why this source is authoritative, for the audit trail.
    authority_note: str | None = None
    #: Minimum seconds between scheduled checks of this source.
    check_interval_seconds: int = 86_400
    enabled: bool = True

    @property
    def source_url(self) -> str:
        """Backwards-compatible alias for the retrieved URL."""
        return self.fetch_url

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SourceSnapshot:
    """One successful retrieval of a :class:`FrameworkSource`."""

    snapshot_id: str
    source_id: str
    framework_id: str
    framework_version: str
    retrieved_at: str
    source_hash: str
    #: Where the raw bytes were cached, relative to the repo root.
    cache_ref: str | None
    #: ``network`` when freshly fetched, ``vendored`` when read from the
    #: fallback snapshot shipped with the repo.
    retrieval_mode: str
    requirement_count: int = 0
    #: Publisher-reported revision (a git SHA, an OJ number, a doc revision).
    upstream_revision: str | None = None
    #: The exact URL retrieved, which may differ from the configured one when
    #: the adapter discovered a newer release.
    fetch_url: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    #: ``active`` snapshots are what assessments read; ``superseded`` ones are
    #: retained so historical results still resolve.
    status: str = "active"
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Requirement:
    """A single normalized requirement, as published.

    ``requirement_id`` and ``text`` are the publisher's, preserved verbatim.
    Everything Agent7 adds about *how to test it* lives in the mapping layer.
    """

    #: Globally unique: ``<framework_id>@<framework_version>#<requirement_id>``
    requirement_uid: str
    framework_id: str
    framework_version: str
    requirement_id: str
    title: str
    text: str
    source_ref: str
    snapshot_id: str
    #: Publisher's own grouping (chapter, function, article, category).
    section: str | None = None
    #: Verbatim publisher text listing mitigations/controls, when present.
    official_mitigations: list[str] = field(default_factory=list)
    #: One of :data:`REQUIREMENT_KINDS`. Drives whether a requirement is
    #: treated as normative or as optional guidance.
    requirement_kind: str = "core_outcome"
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def normative_hash(self) -> str:
        """Hash of title plus text, used to detect a material change."""
        return text_hash(f"{self.title}\n{self.text}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RequirementChange:
    """One requirement's movement between two snapshots of a source."""

    change_kind: str
    requirement_id: str
    previous_snapshot_id: str | None
    new_snapshot_id: str | None
    previous_version: str | None
    new_version: str | None
    previous_hash: str | None = None
    new_hash: str | None = None
    previous_title: str | None = None
    new_title: str | None = None
    source_ref: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def make_requirement_uid(
    framework_id: str, framework_version: str, requirement_id: str
) -> str:
    return f"{framework_id}@{framework_version}#{requirement_id}"


def make_snapshot_id(source_id: str, source_hash: str) -> str:
    """Deterministic: the same bytes from the same source are one snapshot.

    This is what makes a re-sync that changes nothing a no-op, and a re-sync
    that changes something a genuinely new version.
    """
    digest = hashlib.sha256(f"{source_id}|{source_hash}".encode()).hexdigest()[:16]
    return f"snap-{digest}"


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))
