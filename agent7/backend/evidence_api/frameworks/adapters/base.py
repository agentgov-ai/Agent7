"""Adapter contract for retrieving and parsing an authoritative framework source.

An adapter does three things and never more:

``discover_version``  ask the publisher which release is current, without
                      downloading the whole publication.
``fetch``             obtain raw bytes, honouring ETag / Last-Modified.
``parse``             turn those bytes into :class:`Requirement` objects whose
                      IDs and text are the publisher's own.

An adapter must never invent a requirement, never substitute a summary for
official wording, and never return an empty list to paper over a retrieval
failure -- it raises :class:`SourceUnavailable` so the registry can fall back
to the last good snapshot and mark it stale.
"""
from __future__ import annotations

from typing import Any

from .. import http
from ..http import (  # re-exported: adapters import these from here
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT,
    FetchResult,
    SourceBlocked,
    SourceChallenged,
    SourceUnavailable,
    USER_AGENT,
)
from ..model import FrameworkSource, Requirement


class SourceParseError(RuntimeError):
    """Content was retrieved but did not match the shape the adapter expects."""


class FrameworkAdapter:
    """Base class. Subclasses implement :meth:`fetch` and :meth:`parse`."""

    #: Registry key used in ``sources.yaml``.
    adapter_id = "base"

    #: Content types the publisher is expected to serve, or None to accept any.
    expected_content_types: tuple[str, ...] | None = None

    # --- retrieval --------------------------------------------------------

    def discover_version(self, source: FrameworkSource) -> dict[str, Any]:
        """Report the publisher's current release without a full download.

        Returns a dict that may carry ``version_label``, ``revision``,
        ``fetch_url`` (when the current release lives at a different URL than
        the configured one) and ``notes``. An adapter that cannot cheaply
        determine this returns an empty dict; the registry then relies on the
        content hash to notice change.
        """
        return {}

    def fetch(
        self,
        source: FrameworkSource,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FetchResult:
        """Retrieve the publication.

        Implementations should pass ``etag`` / ``last_modified`` through to
        :func:`~agent7.backend.evidence_api.frameworks.http.fetch` wherever the
        publisher serves a single document, so an unchanged source costs one
        conditional request.
        """
        raise NotImplementedError

    def inspect(self, source: FrameworkSource, raw: bytes) -> dict[str, Any]:
        """Metadata recoverable from already-retrieved bytes.

        Lets a vendored or cached snapshot keep the pinned revision the live
        fetch recorded, so an offline assessment names the same framework
        version a networked one would.
        """
        return {}

    # --- parsing ----------------------------------------------------------

    def parse(
        self,
        source: FrameworkSource,
        raw: bytes,
        *,
        framework_version: str,
        snapshot_id: str,
    ) -> list[Requirement]:
        raise NotImplementedError

    # --- helper -----------------------------------------------------------

    def _fetch_single(
        self,
        source: FrameworkSource,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FetchResult:
        """Conditional retrieval of one document, with this adapter's limits."""
        options = source.options or {}
        return http.fetch(
            url,
            etag=etag,
            last_modified=last_modified,
            expect_content_types=self.expected_content_types,
            timeout=int(options.get("timeout", DEFAULT_TIMEOUT)),
            max_bytes=int(options.get("max_bytes", DEFAULT_MAX_BYTES)),
        )


def http_get(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> bytes:
    """Unconditional GET under the egress policy.

    Retained for adapters that assemble a publication from many small files,
    where per-file conditional requests would cost more than they save.
    """
    return http.fetch_bytes(url, timeout=timeout)


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TIMEOUT",
    "FetchResult",
    "FrameworkAdapter",
    "SourceBlocked",
    "SourceChallenged",
    "SourceParseError",
    "SourceUnavailable",
    "USER_AGENT",
    "http",
    "http_get",
]
