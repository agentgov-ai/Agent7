"""Adapter for the NIST AI Risk Management Framework.

NIST publishes the AI RMF Core as subcategory *outcomes* (GOVERN 1.1, MAP
2.3, ...) in AI 100-1, and publishes the Playbook -- "About" narrative plus
*suggested actions* for each outcome -- through the Trustworthy and
Responsible AI Resource Center, including a structured JSON export.

The distinction this adapter is built around: **an outcome is the framework's
own normative statement; a suggested action is optional implementation
guidance.** The Playbook itself says its actions are voluntary. Importing
them as if each were a mandatory control would manufacture dozens of failing
requirements that NIST never asked anyone to meet, so suggested actions are
carried as supporting guidance attached to the outcome, never as requirements
in their own right.

The resource centre serves ETag and Last-Modified, so a scheduled check of an
unchanged Playbook costs a single conditional request.
"""
from __future__ import annotations

import json
import re
from typing import Any

from ..model import FrameworkSource, Requirement, make_requirement_uid
from .base import FrameworkAdapter, FetchResult, SourceParseError

#: ``GOVERN 1.1`` / ``MEASURE 2.11`` as NIST writes them.
_OUTCOME_ID = re.compile(r"^(?P<function>GOVERN|MAP|MEASURE|MANAGE)\s+(?P<num>[\d.]+)$", re.I)

#: The four Core functions, in NIST's own order.
FUNCTION_ORDER = {"govern": 0, "map": 1, "measure": 2, "manage": 3}

#: Suggested actions are bullets in the Playbook's actions section.
_ACTION_BULLET = re.compile(r"^\s*[\*\-]\s+(?P<body>.+?)\s*$", re.M)


def _suggested_actions(section: str | None) -> list[str]:
    """Split the Playbook's actions blob into individual suggested actions."""
    if not section:
        return []
    found = [m.group("body").strip() for m in _ACTION_BULLET.finditer(section)]
    return [f for f in found if f]


def _anchor(function: str, outcome_id: str) -> str:
    """Direct link to the outcome in the published Playbook."""
    slug = outcome_id.lower().replace(" ", "-").replace(".", "-")
    return (
        f"https://airc.nist.gov/airmf-resources/playbook/{function.lower()}/#{slug}"
    )


class NistPlaybookAdapter(FrameworkAdapter):
    """Parse NIST's official AI RMF Playbook export into Core outcomes.

    Options:
        ``function_field``     record key naming the Core function
        ``id_field``           record key holding the outcome identifier
        ``outcome_field``      record key holding the normative outcome text
        ``about_field``        record key holding the Playbook "About" narrative
        ``actions_field``      record key holding the suggested actions
        ``publication_url``    the underlying NIST publication (AI 100-1)
        ``include_functions``  restrict to these Core functions
    """

    adapter_id = "nist_playbook"
    expected_content_types = ("json", "text/plain")

    def discover_version(self, source: FrameworkSource) -> dict[str, Any]:
        """NIST does not version the Playbook export in its payload.

        The resource centre's Last-Modified header is the only revision
        signal it offers, and the registry already records that from the
        fetch. Returning the configured label keeps the framework version
        honest: AI RMF 1.0 is the published framework, whatever date the
        Playbook export carries.
        """
        return {"version_label": source.version_label or "1.0"}

    def fetch(
        self,
        source: FrameworkSource,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FetchResult:
        return self._fetch_single(
            source, source.fetch_url, etag=etag, last_modified=last_modified,
        )

    def inspect(self, source: FrameworkSource, raw: bytes) -> dict[str, Any]:
        return {"version_label": source.version_label or "1.0"}

    def parse(
        self,
        source: FrameworkSource,
        raw: bytes,
        *,
        framework_version: str,
        snapshot_id: str,
    ) -> list[Requirement]:
        try:
            document = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise SourceParseError(
                f"{source.source_id}: Playbook export is not JSON"
            ) from exc
        if not isinstance(document, list) or not document:
            raise SourceParseError(
                f"{source.source_id}: expected a list of Playbook records"
            )

        options = source.options or {}
        id_field = options.get("id_field", "title")
        function_field = options.get("function_field", "type")
        outcome_field = options.get("outcome_field", "description")
        about_field = options.get("about_field", "section_about")
        actions_field = options.get("actions_field", "section_actions")
        publication_url = options.get(
            "publication_url",
            "https://nvlpubs.nist.gov/nistpubs/ai/nist.ai.100-1.pdf",
        )
        wanted = {f.lower() for f in (options.get("include_functions") or [])}

        requirements: list[Requirement] = []
        seen: set[str] = set()
        for index, record in enumerate(document):
            if not isinstance(record, dict):
                raise SourceParseError(
                    f"{source.source_id}: record {index} is not an object"
                )
            outcome_id = str(record.get(id_field) or "").strip()
            outcome_text = str(record.get(outcome_field) or "").strip()
            if not outcome_id or not outcome_text:
                raise SourceParseError(
                    f"{source.source_id}: record {index} is missing "
                    f"{id_field!r} or {outcome_field!r}; refusing to synthesise one"
                )
            match = _OUTCOME_ID.match(outcome_id)
            if match is None:
                # Not a Core subcategory -- a heading or a category row.
                # Skipping is right; coercing it into an outcome is not.
                continue
            function = (record.get(function_field) or match.group("function")).strip()
            if wanted and function.lower() not in wanted:
                continue
            if outcome_id in seen:
                continue
            seen.add(outcome_id)

            actions = _suggested_actions(record.get(actions_field))
            requirements.append(
                Requirement(
                    requirement_uid=make_requirement_uid(
                        source.framework_id, framework_version, outcome_id
                    ),
                    framework_id=source.framework_id,
                    framework_version=framework_version,
                    requirement_id=outcome_id,
                    title=outcome_id,
                    # The Core outcome, verbatim: this is the normative text.
                    text=outcome_text,
                    source_ref=_anchor(function, outcome_id),
                    snapshot_id=snapshot_id,
                    section=function.upper(),
                    # NIST's suggested actions are guidance, not controls. They
                    # ride along so a reviewer can read what NIST proposes,
                    # and are explicitly labelled as non-normative.
                    official_mitigations=actions,
                    requirement_kind="core_outcome",
                    extra={
                        "function": function.upper(),
                        "category": record.get("category"),
                        "playbook_about": (record.get(about_field) or "").strip() or None,
                        "suggested_action_count": len(actions),
                        "suggested_actions_are_normative": False,
                        "suggested_actions_note": (
                            "NIST publishes these as voluntary suggested actions "
                            "in the AI RMF Playbook. They are implementation "
                            "guidance for the outcome above, not mandatory controls."
                        ),
                        "publication_url": publication_url,
                        "publication": "NIST AI 100-1, AI Risk Management Framework",
                    },
                )
            )

        if not requirements:
            raise SourceParseError(
                f"{source.source_id}: no Core outcome identifiers were recognised "
                "in the Playbook export"
            )
        requirements.sort(
            key=lambda r: (
                FUNCTION_ORDER.get(str(r.section or "").lower(), 9),
                [int(p) for p in r.requirement_id.split()[-1].split(".") if p.isdigit()],
            )
        )
        return requirements
