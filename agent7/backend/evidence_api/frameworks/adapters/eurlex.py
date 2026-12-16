"""Adapter for EU legal acts published on EUR-Lex.

Used for Regulation (EU) 2024/1689, the AI Act.

**Version discovery.** A dated consolidated URL such as
``CELEX:02024R1689-20260727`` is a permanent pointer to one consolidated
version; it never updates itself, and treating it as "latest" would silently
freeze Agent7 on an superseded text the first time the Act is amended. EUR-Lex
does not serve a date-less consolidated alias (``CELEX:02024R1689`` is a 404),
so this adapter discovers the newest version the way EUR-Lex itself exposes
it: the **base act page** for the original regulation lists every consolidated
version by its dated CELEX identifier. The adapter reads that list and takes
the newest date, falling back to the configured identifier when the listing
cannot be retrieved.

**What is and is not binding.** Only the Official Journal text is law. The
Commission's implementation and enforcement pages carry guidance, FAQs, codes
of practice and proposals, and are deliberately *not* ingested as
requirements -- a proposed amendment is not enacted law. Those pages are
registered separately as guidance sources so the dashboard can show that they
were checked, without their content ever becoming a requirement.
"""
from __future__ import annotations

import html
import json
import re
from typing import Any

from ..model import FrameworkSource, Requirement, make_requirement_uid
from .base import FrameworkAdapter, FetchResult, SourceParseError, SourceUnavailable

EURLEX = "https://eur-lex.europa.eu/legal-content/EN/TXT"

#: ``02024R1689-20260727`` -- a dated consolidated version identifier.
_CONSOLIDATED = re.compile(r"\b(?P<base>0\d{4}R\d{4})-(?P<date>\d{8})\b")
#: Each article is an ``eli-subdivision`` div.
_ARTICLE_DIV = re.compile(
    r'<div[^>]*class="[^"]*eli-subdivision[^"]*"[^>]*id="art_(?P<num>\d+[a-z]?)"',
    re.I,
)
_ARTICLE_TITLE = re.compile(
    r'<p[^>]*class="[^"]*title-article-norm[^"]*"[^>]*>(?P<body>.*?)</p>', re.I | re.S
)
_ARTICLE_SUBTITLE = re.compile(
    r'<p[^>]*class="[^"]*stitle-article-norm[^"]*"[^>]*>(?P<body>.*?)</p>', re.I | re.S
)
_ANNEX_DIV = re.compile(
    r'<div[^>]*id="(?P<id>anx_[IVXLC]+)"[^>]*>', re.I
)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\r\f\v]+")


def _strip(fragment: str) -> str:
    """HTML fragment to plain text, preserving paragraph breaks."""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", fragment)
    text = re.sub(r"(?i)<(br|/p|/div|/tr|/li|/h\d)[^>]*>", "\n", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    text = _WS.sub(" ", text)
    lines = [line.strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(l for l in lines if l)).strip()


class EurLexAdapter(FrameworkAdapter):
    """Parse an EUR-Lex consolidated act into per-article requirements.

    Options:
        ``base_celex``    CELEX of the original act (``32024R1689``), used to
                          discover consolidated versions
        ``celex``         dated consolidated CELEX to use when discovery fails
        ``articles``      article numbers to import; omit for all
        ``annexes``       annex numerals to import as well
    """

    adapter_id = "eurlex"
    expected_content_types = ("html", "xhtml+xml")

    # --- version discovery ------------------------------------------------

    def _consolidated_url(self, celex: str) -> str:
        return f"{EURLEX}/HTML/?uri=CELEX:{celex}"

    def discover_version(self, source: FrameworkSource) -> dict[str, Any]:
        """Find the newest consolidated version EUR-Lex lists for this act."""
        options = source.options or {}
        base_celex = options.get("base_celex")
        configured = options.get("celex")
        if not base_celex:
            return {"version_label": configured, "notes": ["no base_celex configured"]}

        listing_url = f"{EURLEX}/?uri=CELEX:{base_celex}"
        try:
            result = self._fetch_single(source, listing_url)
            body = result.raw.decode("utf-8", errors="replace")
        except (SourceUnavailable, SourceParseError) as exc:
            return {
                "version_label": configured,
                "notes": [
                    f"could not read the consolidated-version listing: {exc}; "
                    f"falling back to the configured identifier {configured}"
                ],
            }

        found = sorted({f"{m.group('base')}-{m.group('date')}"
                        for m in _CONSOLIDATED.finditer(body)})
        if not found:
            return {
                "version_label": configured,
                "notes": [
                    "the base act page listed no consolidated versions; "
                    f"keeping the configured identifier {configured}"
                ],
            }
        latest = found[-1]
        notes = [f"EUR-Lex lists consolidated versions {', '.join(found)}"]
        if configured and latest != configured:
            notes.append(
                f"newest consolidated version {latest} supersedes the "
                f"configured {configured}"
            )
        return {
            "version_label": latest,
            "revision": latest,
            "fetch_url": self._consolidated_url(latest),
            "available_versions": found,
            "notes": notes,
        }

    # --- retrieval --------------------------------------------------------

    def fetch(
        self,
        source: FrameworkSource,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FetchResult:
        discovered = self.discover_version(source)
        url = discovered.get("fetch_url") or source.fetch_url
        result = self._fetch_single(
            source, url, etag=etag, last_modified=last_modified,
        )
        if result.not_modified:
            return result
        # Wrap the legal text with the version facts, so the snapshot carries
        # which consolidated version it is even when read back from cache.
        bundle = {
            "celex": discovered.get("version_label"),
            "available_versions": discovered.get("available_versions") or [],
            "fetch_url": url,
            "html": result.raw.decode("utf-8", errors="replace"),
        }
        return FetchResult(
            url=url,
            status=result.status,
            raw=json.dumps(bundle, sort_keys=True, indent=2).encode("utf-8"),
            etag=result.etag,
            last_modified=result.last_modified,
            content_type="application/json",
            redirect_chain=result.redirect_chain,
        )

    def inspect(self, source: FrameworkSource, raw: bytes) -> dict[str, Any]:
        try:
            bundle = json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}
        celex = bundle.get("celex")
        return {"version_label": celex, "upstream_revision": celex}

    # --- parsing ----------------------------------------------------------

    def parse(
        self,
        source: FrameworkSource,
        raw: bytes,
        *,
        framework_version: str,
        snapshot_id: str,
    ) -> list[Requirement]:
        try:
            bundle = json.loads(raw.decode("utf-8"))
            document = bundle["html"]
            celex = bundle.get("celex") or framework_version
            fetch_url = bundle.get("fetch_url") or source.fetch_url
        except (ValueError, KeyError) as exc:
            raise SourceParseError(
                f"{source.source_id}: consolidated bundle is malformed"
            ) from exc

        options = source.options or {}
        wanted_articles = {str(a) for a in (options.get("articles") or [])}
        wanted_annexes = {str(a).upper() for a in (options.get("annexes") or [])}

        requirements: list[Requirement] = []
        matches = list(_ARTICLE_DIV.finditer(document))
        if not matches:
            raise SourceParseError(
                f"{source.source_id}: no article subdivisions found in the "
                "consolidated text"
            )

        for index, match in enumerate(matches):
            number = match.group("num")
            if wanted_articles and number not in wanted_articles:
                continue
            end = matches[index + 1].start() if index + 1 < len(matches) else len(document)
            fragment = document[match.start():end]

            label_match = _ARTICLE_TITLE.search(fragment)
            label = _strip(label_match.group("body")) if label_match else f"Article {number}"
            title_match = _ARTICLE_SUBTITLE.search(fragment)
            title = _strip(title_match.group("body")) if title_match else label

            body = _strip(fragment)
            if not body:
                raise SourceParseError(
                    f"{source.source_id}: Article {number} has no body text"
                )

            requirements.append(
                Requirement(
                    requirement_uid=make_requirement_uid(
                        source.framework_id, framework_version, f"Article {number}"
                    ),
                    framework_id=source.framework_id,
                    framework_version=framework_version,
                    requirement_id=f"Article {number}",
                    title=title,
                    text=body,
                    source_ref=f"{fetch_url}#art_{number}",
                    snapshot_id=snapshot_id,
                    section="Articles",
                    requirement_kind="legal_provision",
                    extra={
                        "celex": celex,
                        "article_number": number,
                        "is_amendment_insertion": bool(re.search(r"[a-z]$", number)),
                        "binding": True,
                        "note": (
                            "Binding text of the Official Journal consolidated "
                            "version. Commission guidance, FAQs and codes of "
                            "practice are not part of this text."
                        ),
                    },
                )
            )

        for match in _ANNEX_DIV.finditer(document):
            numeral = match.group("id").split("_", 1)[1].upper()
            if wanted_annexes and numeral not in wanted_annexes:
                continue
            start = match.start()
            nxt = _ANNEX_DIV.search(document, match.end())
            fragment = document[start:nxt.start() if nxt else len(document)]
            body = _strip(fragment)
            if not body:
                continue
            first_line = next((l for l in body.splitlines() if l.strip()), f"ANNEX {numeral}")
            requirements.append(
                Requirement(
                    requirement_uid=make_requirement_uid(
                        source.framework_id, framework_version, f"Annex {numeral}"
                    ),
                    framework_id=source.framework_id,
                    framework_version=framework_version,
                    requirement_id=f"Annex {numeral}",
                    title=first_line[:200],
                    text=body,
                    source_ref=f"{fetch_url}#{match.group('id')}",
                    snapshot_id=snapshot_id,
                    section="Annexes",
                    requirement_kind="legal_provision",
                    extra={"celex": celex, "annex": numeral, "binding": True},
                )
            )

        if not requirements:
            raise SourceParseError(
                f"{source.source_id}: none of the requested articles or annexes "
                "were present in the consolidated text"
            )
        return requirements
