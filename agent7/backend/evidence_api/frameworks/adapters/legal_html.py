"""Adapter for frameworks published as an official legal text in HTML.

Used for the EU AI Act as published in the Official Journal. Legal publishers
rarely offer an API, and EUR-Lex answers non-browser clients with an empty
``202``; that surfaces as :class:`SourceUnavailable` so the registry keeps the
last good snapshot and marks it stale, which is the correct behaviour for a
legal source -- an out-of-date article is useful, an invented one is not.

Only the article structure is parsed. Article numbers and their titles are the
publisher's; the body text is the publisher's. Nothing is summarised here.
"""
from __future__ import annotations

import html
import re
from ..model import FrameworkSource, Requirement, make_requirement_uid
from .base import FetchResult, FrameworkAdapter, SourceParseError

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\r\f\v]+")
_BLANK = re.compile(r"\n{3,}")
#: ``Article 14`` followed by its title on the next non-empty line.
_ARTICLE = re.compile(r"^Article\s+(?P<number>\d+[a-z]?)\s*$", re.M)


def _to_text(raw: bytes) -> str:
    document = raw.decode("utf-8", errors="replace")
    document = re.sub(r"(?is)<(script|style).*?</\1>", " ", document)
    document = re.sub(r"(?i)<(br|/p|/div|/h\d|/tr|/li)[^>]*>", "\n", document)
    document = _TAG.sub(" ", document)
    document = html.unescape(document)
    document = _WS.sub(" ", document)
    document = "\n".join(line.strip() for line in document.splitlines())
    return _BLANK.sub("\n\n", document).strip()


class LegalHtmlAdapter(FrameworkAdapter):
    """Parse an official legal publication into per-article requirements.

    Options:
        ``articles``  optional list of article numbers to keep; omit to take
                      every article the publication contains
    """

    adapter_id = "legal_html"
    expected_content_types = ("html", "xhtml+xml")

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
        text = _to_text(raw)
        matches = list(_ARTICLE.finditer(text))
        if not matches:
            raise SourceParseError(
                f"{source.source_id}: no 'Article N' headings found in the publication"
            )

        wanted = {str(a) for a in ((source.options or {}).get("articles") or [])}
        requirements: list[Requirement] = []
        for index, match in enumerate(matches):
            number = match.group("number")
            if wanted and number not in wanted:
                continue
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            body = text[match.end():end].strip()
            if not body:
                raise SourceParseError(
                    f"{source.source_id}: Article {number} has no body text"
                )
            lines = [line for line in body.splitlines() if line.strip()]
            title = lines[0].strip() if lines else f"Article {number}"
            requirement_id = f"Article {number}"
            requirements.append(
                Requirement(
                    requirement_uid=make_requirement_uid(
                        source.framework_id, framework_version, requirement_id
                    ),
                    framework_id=source.framework_id,
                    framework_version=framework_version,
                    requirement_id=requirement_id,
                    title=title,
                    text=body,
                    source_ref=source.source_url,
                    snapshot_id=snapshot_id,
                    section=None,
                    official_mitigations=[],
                    extra={},
                )
            )
        if not requirements:
            raise SourceParseError(
                f"{source.source_id}: none of the requested articles were present"
            )
        return requirements
