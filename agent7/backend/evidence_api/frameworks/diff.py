"""Compare two snapshots of the same framework source.

The question this answers is the one a governance reviewer actually asks when
a publisher updates: *what moved, and does any of it invalidate what we
already decided?*

Two kinds of movement are distinguished deliberately:

**Textual change** -- the publisher reworded a requirement. Detected from a
whitespace-normalized hash of title plus text, so re-wrapping a paragraph is
not treated as a revision of meaning.

**Renumbering** -- the publisher kept a requirement but moved it to a new
identifier. The OWASP 2026 release does exactly this: Excessive Agency was
``LLM06:2025`` and is ``LLM03:2026``. Matching on identifier alone would
report that as one removal plus one addition and quietly leave the old
mapping pointing at whatever now occupies LLM06. Titles are therefore matched
across the gap so the pair is reported as a renumbering that needs review.
"""
from __future__ import annotations

from typing import Any, Iterable

from .model import RequirementChange, text_hash

#: Change kinds that must put a mapping back in front of a person.
REVIEW_REQUIRED_KINDS = ("changed", "renumbered", "removed", "unable_to_compare")


def _normalize_title(value: str | None) -> str:
    return " ".join((value or "").lower().split())


def _as_record(requirement: Any) -> dict[str, Any]:
    """Accept either a Requirement dataclass or a stored row dict."""
    if hasattr(requirement, "to_dict"):
        record = requirement.to_dict()
        record["normative_hash"] = requirement.normative_hash
        return record
    record = dict(requirement)
    if not record.get("normative_hash"):
        record["normative_hash"] = text_hash(
            f"{record.get('title')}\n{record.get('text')}"
        )
    return record


def compare_snapshots(
    previous: Iterable[Any],
    current: Iterable[Any],
    *,
    previous_snapshot_id: str | None,
    new_snapshot_id: str | None,
    previous_version: str | None,
    new_version: str | None,
) -> list[RequirementChange]:
    """Classify every requirement as added, changed, unchanged or removed.

    When ``previous`` is empty this is a first import: every requirement is
    reported ``added`` rather than silently accepted, so the first sync is as
    auditable as every later one.
    """
    old = {r["requirement_id"]: r for r in (_as_record(x) for x in previous)}
    new = {r["requirement_id"]: r for r in (_as_record(x) for x in current)}

    changes: list[RequirementChange] = []
    matched_old: set[str] = set()

    for requirement_id, record in sorted(new.items()):
        prior = old.get(requirement_id)
        if prior is None:
            continue
        matched_old.add(requirement_id)
        same = prior.get("normative_hash") == record.get("normative_hash")
        changes.append(RequirementChange(
            change_kind="unchanged" if same else "changed",
            requirement_id=requirement_id,
            previous_snapshot_id=previous_snapshot_id,
            new_snapshot_id=new_snapshot_id,
            previous_version=previous_version,
            new_version=new_version,
            previous_hash=prior.get("normative_hash"),
            new_hash=record.get("normative_hash"),
            previous_title=prior.get("title"),
            new_title=record.get("title"),
            source_ref=record.get("source_ref"),
            detail=None if same else (
                "The published wording changed. Any mapping that relied on the "
                "previous wording must be re-confirmed before its results are "
                "trusted."
            ),
        ))

    unmatched_new = {k: v for k, v in new.items() if k not in old}
    unmatched_old = {k: v for k, v in old.items() if k not in matched_old}

    # Renumbering: the same titled requirement under a new identifier.
    by_title = {_normalize_title(v.get("title")): k for k, v in unmatched_old.items()}
    renumbered: set[str] = set()
    for requirement_id, record in sorted(unmatched_new.items()):
        old_id = by_title.get(_normalize_title(record.get("title")))
        if old_id is None:
            continue
        prior = unmatched_old[old_id]
        renumbered.add(requirement_id)
        matched_old.add(old_id)
        same = prior.get("normative_hash") == record.get("normative_hash")
        changes.append(RequirementChange(
            change_kind="renumbered",
            requirement_id=requirement_id,
            previous_snapshot_id=previous_snapshot_id,
            new_snapshot_id=new_snapshot_id,
            previous_version=previous_version,
            new_version=new_version,
            previous_hash=prior.get("normative_hash"),
            new_hash=record.get("normative_hash"),
            previous_title=prior.get("title"),
            new_title=record.get("title"),
            source_ref=record.get("source_ref"),
            detail=(
                f"{prior.get('title')!r} moved from {old_id} to {requirement_id}"
                + ("" if same else ", and its wording also changed")
                + ". A mapping keyed on the old identifier now points at a "
                "different requirement and must be re-confirmed."
            ),
        ))

    for requirement_id, record in sorted(unmatched_new.items()):
        if requirement_id in renumbered:
            continue
        changes.append(RequirementChange(
            change_kind="added",
            requirement_id=requirement_id,
            previous_snapshot_id=previous_snapshot_id,
            new_snapshot_id=new_snapshot_id,
            previous_version=previous_version,
            new_version=new_version,
            new_hash=record.get("normative_hash"),
            new_title=record.get("title"),
            source_ref=record.get("source_ref"),
            detail=(
                "New in this release. It has no mapping yet and will report "
                "not_assessed until one is written."
            ),
        ))

    for requirement_id, record in sorted(old.items()):
        if requirement_id in matched_old:
            continue
        changes.append(RequirementChange(
            change_kind="removed",
            requirement_id=requirement_id,
            previous_snapshot_id=previous_snapshot_id,
            new_snapshot_id=new_snapshot_id,
            previous_version=previous_version,
            new_version=new_version,
            previous_hash=record.get("normative_hash"),
            previous_title=record.get("title"),
            source_ref=record.get("source_ref"),
            detail=(
                "Withdrawn in this release. Historical results that cite it "
                "remain valid for the version they were run against."
            ),
        ))

    return changes


def summarize(changes: Iterable[RequirementChange]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for change in changes:
        counts[change.change_kind] = counts.get(change.change_kind, 0) + 1
    return counts


def needs_review(changes: Iterable[RequirementChange]) -> list[RequirementChange]:
    return [c for c in changes if c.change_kind in REVIEW_REQUIRED_KINDS]
