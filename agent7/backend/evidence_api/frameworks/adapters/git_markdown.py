"""Adapter for frameworks published as markdown in an official Git repository.

Used for the OWASP GenAI Security Project's Top 10 for LLM Applications,
whose canonical Markdown lives in the project's own repository. A Git source
suits governance because it is versioned by construction: every retrieval can
be pinned to a commit SHA, so "which words did we assess against" always has
an answer.

Release discovery matters here. The project ships each annual release in its
own directory (``2025/``, ``2026/final/``), so the newest published release is
discoverable from the repository tree rather than assumed from configuration.
A release that moves an entry to a different number -- Excessive Agency was
LLM06:2025 and is LLM03:2026 -- must surface as a change, not as a silent
remap, which is why identifiers always carry their release year.
"""
from __future__ import annotations

import json
import re
from typing import Any

from ..model import FrameworkSource, Requirement, make_requirement_uid
from .base import (
    FrameworkAdapter,
    FetchResult,
    SourceParseError,
    SourceUnavailable,
    http_get,
)

GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"

#: ``## LLM03:2026 Excessive Agency`` -> id ``LLM03:2026``, title the rest.
_HEADING = re.compile(r"^##\s+(?P<id>[A-Za-z]+\d+:\d{4})\s+(?P<title>.+?)\s*$", re.M)
_SECTION = re.compile(r"^###\s+(?P<name>.+?)\s*$", re.M)
_BULLET = re.compile(r"^(?:\*|-|\d+\.)\s+(?P<body>.+?)\s*$", re.M)
_SUBHEAD = re.compile(r"^####\s+(?:\d+\.\s*)?(?P<body>.+?)\s*$", re.M)
#: A release directory named for its year.
_RELEASE_DIR = re.compile(r"^(?P<year>20\d{2})$")
#: ``* **Status:** Published`` in a release README.
_STATUS = re.compile(r"^\s*\*\s*\*\*Status:\*\*\s*(?P<status>.+?)\s*$", re.M | re.I)
_RELEASE_DATE = re.compile(
    r"^\s*\*\s*\*\*Release date:\*\*\s*(?P<date>.+?)\s*$", re.M | re.I
)


def _split_sections(body: str) -> dict[str, str]:
    """Split a requirement document into its ``###`` sections."""
    sections: dict[str, str] = {}
    matches = list(_SECTION.finditer(body))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        sections[match.group("name").strip()] = body[match.end():end].strip()
    return sections


def _mitigations(section: str) -> list[str]:
    """Publisher-authored mitigation headings, verbatim.

    These are the publisher's words. We keep them so a requirement result can
    quote what the publisher actually asks for rather than our paraphrase.
    """
    found = [m.group("body").strip() for m in _SUBHEAD.finditer(section)]
    if found:
        return found
    return [m.group("body").strip() for m in _BULLET.finditer(section)]


class GitMarkdownAdapter(FrameworkAdapter):
    """Retrieve markdown requirement documents from a public Git repository.

    Options:
        ``repo``            ``owner/name``
        ``path``            directory holding one file per requirement
        ``ref``             branch or pinned commit SHA (default ``main``)
        ``include``         regex a filename must match to count as a
                            requirement document (skips prefaces, templates
                            and appendices)
        ``release_root``    when set, the adapter looks for year-named release
                            directories under this path and uses the newest
                            one, appending ``release_subdir`` if configured
        ``release_subdir``  subdirectory holding the canonical files of a
                            release (``final`` for OWASP 2026)
        ``require_status``  only accept a release whose README declares this
                            status (``Published``), so a draft is never
                            mistaken for the current release
    """

    adapter_id = "git_markdown"

    # --- release discovery ------------------------------------------------

    def _list(self, repo: str, path: str, ref: str) -> list[dict[str, Any]]:
        url = f"{GITHUB_API}/repos/{repo}/contents/{path.strip('/')}?ref={ref}"
        listing = json.loads(http_get(url).decode("utf-8"))
        if not isinstance(listing, list):
            raise SourceUnavailable(f"unexpected listing at {url}")
        return listing

    def discover_version(self, source: FrameworkSource) -> dict[str, Any]:
        """Find the newest published release directory in the repository.

        Returns the release label, the path its canonical files live under,
        and the commit that last touched them. A release directory whose
        README does not declare the required status is skipped, so an
        in-progress draft never displaces a published release.
        """
        options = source.options or {}
        repo = options.get("repo")
        release_root = options.get("release_root")
        if not repo or release_root is None:
            return {}
        ref = options.get("ref") or "main"
        subdir = options.get("release_subdir") or ""
        required_status = (options.get("require_status") or "").strip().lower()

        try:
            listing = self._list(repo, release_root, ref)
        except (SourceUnavailable, ValueError) as exc:
            return {"notes": [f"release discovery failed: {exc}"]}

        years = sorted(
            (e["name"] for e in listing
             if e.get("type") == "dir" and _RELEASE_DIR.match(e["name"])),
            reverse=True,
        )
        notes: list[str] = []
        for year in years:
            base = "/".join(p for p in (release_root, year) if p)
            readme_url = f"{GITHUB_RAW}/{repo}/{ref}/{base}/README.md"
            status = None
            release_date = None
            try:
                readme = http_get(readme_url).decode("utf-8")
                match = _STATUS.search(readme)
                status = match.group("status").strip() if match else None
                date_match = _RELEASE_DATE.search(readme)
                release_date = date_match.group("date").strip() if date_match else None
            except (SourceUnavailable, UnicodeDecodeError):
                # A release directory need not carry a README; fall back to
                # accepting it only when no status is demanded.
                pass

            if required_status:
                if status is None:
                    notes.append(
                        f"{year}: no README status found, skipped because "
                        f"'{options['require_status']}' is required"
                    )
                    continue
                if status.lower() != required_status:
                    notes.append(f"{year}: status is {status!r}, not the required "
                                 f"{options['require_status']!r}")
                    continue

            path = "/".join(p for p in (base, subdir) if p)
            discovered: dict[str, Any] = {
                "version_label": year,
                "fetch_path": path,
                "notes": notes + [
                    f"current published release is {year}"
                    + (f", released {release_date}" if release_date else "")
                ],
            }
            if status:
                discovered["release_status"] = status
            if release_date:
                discovered["release_date"] = release_date
            revision = self._resolve_revision(repo, path, ref)
            if revision:
                discovered["revision"] = revision
            return discovered

        return {"notes": notes or ["no release directory matched"]}

    # --- retrieval --------------------------------------------------------

    def fetch(
        self,
        source: FrameworkSource,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FetchResult:
        """Assemble the release into a single JSON bundle.

        A release is many small files, so conditional requests per file would
        cost more than they save. Change is detected from the commit SHA and
        the bundle hash instead.
        """
        options = source.options or {}
        repo = options.get("repo")
        if not repo:
            raise SourceParseError(f"{source.source_id}: options.repo is required")
        ref = options.get("ref") or "main"

        discovered = self.discover_version(source)
        path = (discovered.get("fetch_path") or options.get("path") or "").strip("/")

        include = options.get("include")
        pattern = re.compile(include) if include else None
        names = sorted(
            entry["name"]
            for entry in self._list(repo, path, ref)
            if entry.get("type") == "file"
            and entry["name"].endswith(".md")
            and (pattern is None or pattern.search(entry["name"]))
        )
        if not names:
            raise SourceUnavailable(
                f"{source.source_id}: no requirement documents matched in "
                f"{repo}/{path}@{ref}"
            )

        documents: dict[str, str] = {}
        for name in names:
            raw_url = f"{GITHUB_RAW}/{repo}/{ref}/{path}/{name}" if path else f"{GITHUB_RAW}/{repo}/{ref}/{name}"
            documents[name] = http_get(raw_url).decode("utf-8")

        revision = discovered.get("revision") or self._resolve_revision(repo, path, ref)
        bundle = {
            "repo": repo,
            "path": path,
            "ref": ref,
            "revision": revision,
            "release": discovered.get("version_label"),
            "release_status": discovered.get("release_status"),
            "release_date": discovered.get("release_date"),
            "documents": documents,
        }
        payload = json.dumps(bundle, sort_keys=True, indent=2).encode("utf-8")
        return FetchResult(
            url=f"https://github.com/{repo}/tree/{revision or ref}/{path}",
            status=200,
            raw=payload,
            content_type="application/json",
        )

    def _resolve_revision(self, repo: str, path: str, ref: str) -> str | None:
        """Pin the retrieval to a commit SHA when GitHub will tell us one."""
        url = f"{GITHUB_API}/repos/{repo}/commits?path={path}&sha={ref}&per_page=1"
        try:
            commits = json.loads(http_get(url).decode("utf-8"))
        except (SourceUnavailable, ValueError):  # pragma: no cover - best effort
            return None
        if isinstance(commits, list) and commits:
            return commits[0].get("sha")
        return None

    def inspect(self, source: FrameworkSource, raw: bytes) -> dict[str, Any]:
        try:
            bundle = json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}
        return {
            "upstream_revision": bundle.get("revision"),
            "version_label": bundle.get("release") or source.version_label,
            "release_status": bundle.get("release_status"),
            "release_date": bundle.get("release_date"),
        }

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
        except ValueError as exc:
            raise SourceParseError(f"{source.source_id}: cached bundle is not JSON") from exc

        repo = bundle.get("repo", "")
        ref = bundle.get("revision") or bundle.get("ref") or "main"
        path = bundle.get("path", "")
        documents: dict[str, str] = bundle.get("documents") or {}
        if not documents:
            raise SourceParseError(f"{source.source_id}: bundle contains no documents")

        requirements: list[Requirement] = []
        for name in sorted(documents):
            body = documents[name]
            heading = _HEADING.search(body)
            if heading is None:
                # A preface, template or appendix, not a requirement. Skipping
                # is correct; inventing an ID for it would not be.
                continue
            requirement_id = heading.group("id").strip()
            title = heading.group("title").strip()
            sections = _split_sections(body[heading.end():])
            description = sections.get("Description", "").strip()
            if not description:
                raise SourceParseError(
                    f"{source.source_id}: {name} has no Description section"
                )
            mitigation_section = next(
                (value for key, value in sections.items() if "Mitigation" in key), ""
            )
            blob_path = f"{path}/{name}" if path else name
            source_ref = f"https://github.com/{repo}/blob/{ref}/{blob_path}"
            requirements.append(
                Requirement(
                    requirement_uid=make_requirement_uid(
                        source.framework_id, framework_version, requirement_id
                    ),
                    framework_id=source.framework_id,
                    framework_version=framework_version,
                    requirement_id=requirement_id,
                    title=title,
                    text=description,
                    source_ref=source_ref,
                    snapshot_id=snapshot_id,
                    section=name.rsplit(".", 1)[0],
                    official_mitigations=_mitigations(mitigation_section),
                    requirement_kind="risk_entry",
                    extra={
                        "document": name,
                        "release": bundle.get("release"),
                        "release_status": bundle.get("release_status"),
                    },
                )
            )
        if not requirements:
            raise SourceParseError(
                f"{source.source_id}: no document carried a recognisable requirement heading"
            )
        return requirements
