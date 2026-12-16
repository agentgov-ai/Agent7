"""Adapter for frameworks published as an official CSV/TSV download.

Several standards bodies publish their control catalogue as a spreadsheet
export rather than an API. Column names are declared per source; a row whose
ID or text column is empty aborts the parse rather than becoming a blank
requirement.
"""
from __future__ import annotations

import csv
import io
from ..model import FrameworkSource, Requirement, make_requirement_uid
from .base import FetchResult, FrameworkAdapter, SourceParseError


class CsvTableAdapter(FrameworkAdapter):
    """Parse an official CSV publication into normalized requirements.

    Options:
        ``columns``    mapping of our field name -> the publisher's column
                       header (``id`` and ``text`` are required)
        ``delimiter``  defaults to ``,``
        ``split``      character that separates multiple mitigations in a cell
    """

    adapter_id = "csv_table"
    expected_content_types = ("csv", "text/plain", "octet-stream")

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

    def parse(
        self,
        source: FrameworkSource,
        raw: bytes,
        *,
        framework_version: str,
        snapshot_id: str,
    ) -> list[Requirement]:
        options = source.options or {}
        columns = options.get("columns") or {}
        id_column = columns.get("id")
        text_column = columns.get("text")
        if not id_column or not text_column:
            raise SourceParseError(
                f"{source.source_id}: options.columns must name an 'id' and a 'text' column"
            )

        reader = csv.DictReader(
            io.StringIO(raw.decode("utf-8-sig")),
            delimiter=options.get("delimiter", ","),
        )
        separator = options.get("split", "\n")
        requirements: list[Requirement] = []
        for index, row in enumerate(reader):
            requirement_id = (row.get(id_column) or "").strip()
            text = (row.get(text_column) or "").strip()
            if not requirement_id or not text:
                raise SourceParseError(
                    f"{source.source_id}: row {index} is missing {id_column} or {text_column}"
                )
            mitigation_cell = (row.get(columns.get("mitigations", "")) or "").strip()
            requirements.append(
                Requirement(
                    requirement_uid=make_requirement_uid(
                        source.framework_id, framework_version, requirement_id
                    ),
                    framework_id=source.framework_id,
                    framework_version=framework_version,
                    requirement_id=requirement_id,
                    title=(row.get(columns.get("title", "")) or requirement_id).strip(),
                    text=text,
                    source_ref=(row.get(columns.get("source_ref", "")) or source.source_url).strip(),
                    snapshot_id=snapshot_id,
                    section=(row.get(columns.get("section", "")) or "").strip() or None,
                    official_mitigations=[
                        part.strip() for part in mitigation_cell.split(separator) if part.strip()
                    ],
                    extra={},
                )
            )
        if not requirements:
            raise SourceParseError(f"{source.source_id}: CSV contained no rows")
        return requirements
