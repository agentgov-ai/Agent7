"""Adapter for frameworks published as a structured JSON document.

Publishers differ in field names, so the mapping from their keys to ours is
declared per source in ``options.fields`` rather than guessed. Nothing is
defaulted into existence: a source whose document lacks an ID field fails to
parse instead of being assigned a synthetic ID.

Works both for a live official download (``source_url``) and for a vendored
snapshot of that same download.
"""
from __future__ import annotations

import json
from typing import Any

from ..model import FrameworkSource, Requirement, make_requirement_uid
from .base import FetchResult, FrameworkAdapter, SourceParseError

DEFAULT_FIELDS = {
    "id": "id",
    "title": "title",
    "text": "text",
    "section": "section",
    "mitigations": "mitigations",
    "source_ref": "source_ref",
}


def _dig(record: dict[str, Any], path: str) -> Any:
    """Read ``a.b.c`` out of a nested record."""
    value: Any = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


class StructuredJsonAdapter(FrameworkAdapter):
    """Parse an official JSON publication into normalized requirements.

    Options:
        ``records``  dotted path to the list of requirement records
                     (default: the document root must already be a list)
        ``fields``   mapping of our field name -> the publisher's key path
        ``version``  dotted path to the publisher's version identifier
    """

    adapter_id = "structured_json"
    expected_content_types = ("json", "text/plain")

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
        """Read the publisher's own version identifier out of the document.

        Applied to vendored bytes too, so an offline sync of a revised
        publication produces a genuinely new framework version rather than
        reusing the configured label and colliding with the previous one.
        """
        version_path = (source.options or {}).get("version")
        if not version_path:
            return {}
        try:
            document = json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}
        if not isinstance(document, dict):
            return {}
        found = _dig(document, version_path)
        return {"version_label": str(found)} if found else {}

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
            raise SourceParseError(f"{source.source_id}: content is not JSON") from exc

        options = source.options or {}
        records_path = options.get("records")
        records = _dig(document, records_path) if records_path else document
        if not isinstance(records, list) or not records:
            raise SourceParseError(
                f"{source.source_id}: no requirement records at "
                f"{records_path or '<root>'}"
            )

        fields = {**DEFAULT_FIELDS, **(options.get("fields") or {})}
        requirements: list[Requirement] = []
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                raise SourceParseError(f"{source.source_id}: record {index} is not an object")
            requirement_id = _dig(record, fields["id"])
            text = _dig(record, fields["text"])
            if not requirement_id or not text:
                raise SourceParseError(
                    f"{source.source_id}: record {index} is missing an id or text; "
                    "refusing to synthesise one"
                )
            mitigations = _dig(record, fields["mitigations"]) or []
            if isinstance(mitigations, str):
                mitigations = [mitigations]
            requirements.append(
                Requirement(
                    requirement_uid=make_requirement_uid(
                        source.framework_id, framework_version, str(requirement_id)
                    ),
                    framework_id=source.framework_id,
                    framework_version=framework_version,
                    requirement_id=str(requirement_id),
                    title=str(_dig(record, fields["title"]) or requirement_id),
                    text=str(text),
                    source_ref=str(_dig(record, fields["source_ref"]) or source.source_url),
                    snapshot_id=snapshot_id,
                    section=(lambda s: str(s) if s else None)(_dig(record, fields["section"])),
                    official_mitigations=[str(m) for m in mitigations],
                    extra={},
                )
            )
        return requirements
