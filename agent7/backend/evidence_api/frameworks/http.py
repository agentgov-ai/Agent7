"""Hardened HTTP retrieval for framework sources.

Agent7 fetches documents from the open internet and then renders them in a
governance dashboard, so every byte that arrives here is untrusted input. The
rules this module enforces:

* only configured, trusted HTTPS hosts may be contacted;
* every redirect hop is re-validated against that allowlist, which is what
  stops an allowed host from bouncing us at ``169.254.169.254`` or ``file://``;
* responses are size-capped while streaming, so a hostile or broken server
  cannot exhaust memory;
* content types are checked against what the adapter expects;
* conditional requests are used when the publisher supports them, so a daily
  check of an unchanged document costs one ``304``.

Nothing here interprets the retrieved content. Parsing happens in the
adapters, and neither layer may ever treat source text as instructions.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Iterable

logger = logging.getLogger(__name__)

USER_AGENT = "Agent7-FrameworkRegistry/1.0 (+governance evidence tooling)"

DEFAULT_TIMEOUT = 30
#: Hard ceiling on a single retrieval. The largest document we currently
#: ingest is the consolidated AI Act at roughly 1 MB.
DEFAULT_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_RETRIES = 3
#: Seconds between retries; doubled each attempt.
DEFAULT_BACKOFF = 1.5

#: Hosts Agent7 is permitted to retrieve framework content from. A source
#: whose host is not listed here cannot be fetched, however it is configured.
#: Adding a framework means adding its publisher here deliberately.
DEFAULT_ALLOWED_HOSTS: frozenset[str] = frozenset({
    # OWASP GenAI Security Project
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "genai.owasp.org",
    # NIST
    "airc.nist.gov",
    "nvlpubs.nist.gov",
    "www.nist.gov",
    # European Union
    "eur-lex.europa.eu",
    "digital-strategy.ec.europa.eu",
})

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

#: Markers of a bot-protection interstitial served in place of the document.
#: Recognising these matters for honesty: a challenge page is not the
#: publication, and reporting it as "empty body" or -- far worse -- parsing it
#: as content would put a WAF error page into a governance record. Agent7
#: reports the challenge and falls back to its last good snapshot. It does
#: not attempt to solve or evade the challenge.
_CHALLENGE_MARKERS = (
    b"awsWafCookieDomainList",
    b"gokuProps",
    b"/.well-known/captcha",
    b"challenge-platform",
    b"cf_chl_opt",
)
#: A challenge page is small; a real publication is not. Used only to avoid
#: scanning a multi-megabyte document for markers.
_CHALLENGE_MAX_BYTES = 64 * 1024


class SourceUnavailable(RuntimeError):
    """The publisher could not be reached, or returned unusable content."""


class SourceBlocked(SourceUnavailable):
    """The request was refused by Agent7's own egress policy.

    Kept distinct from a publisher outage: a blocked request is a
    configuration or security event, not a transient network problem, and
    must never be retried into submission.
    """


class SourceChallenged(SourceUnavailable):
    """The publisher served an anti-bot challenge instead of the document.

    Distinct from an outage so operators can tell "the publisher is down"
    from "the publisher is refusing automated clients right now". Agent7
    neither solves nor evades such challenges; the correct response is to
    keep the last good snapshot and report the source stale.
    """


def _looks_like_challenge(body: bytes) -> bool:
    if len(body) > _CHALLENGE_MAX_BYTES:
        return False
    return any(marker in body for marker in _CHALLENGE_MARKERS)


@dataclass
class FetchResult:
    """One retrieval attempt.

    ``not_modified`` is the success case for a scheduled check: the publisher
    confirmed nothing changed, and ``raw`` is deliberately empty because
    there is nothing new to parse.
    """

    url: str
    status: int
    raw: bytes = b""
    etag: str | None = None
    last_modified: str | None = None
    content_type: str | None = None
    not_modified: bool = False
    #: Every URL actually contacted, including redirect hops, for the audit trail.
    redirect_chain: list[str] = field(default_factory=list)
    elapsed_ms: float | None = None

    @property
    def ok(self) -> bool:
        return self.not_modified or bool(self.raw)


def _is_public_address(host: str) -> bool:
    """Resolve a host and reject private, loopback and link-local targets.

    This is the SSRF check proper. An allowlisted name that resolves into
    internal address space is refused rather than fetched -- DNS is not under
    our control, so the allowlist alone is not sufficient.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise SourceUnavailable(f"cannot resolve {host}: {exc}") from exc
    for info in infos:
        address = info[4][0]
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:  # pragma: no cover - getaddrinfo returns valid IPs
            return False
        if (
            parsed.is_private
            or parsed.is_loopback
            or parsed.is_link_local
            or parsed.is_reserved
            or parsed.is_multicast
            or parsed.is_unspecified
        ):
            raise SourceBlocked(
                f"{host} resolves to the non-public address {address}; "
                "refusing to fetch"
            )
    return True


def validate_url(
    url: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
    check_dns: bool = True,
) -> str:
    """Return ``url`` if Agent7's egress policy permits it, else raise.

    Called for the initial URL and again for every redirect target.
    """
    allowed = frozenset(h.lower() for h in (allowed_hosts or DEFAULT_ALLOWED_HOSTS))
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise SourceBlocked(
            f"only https sources may be fetched; {url!r} uses "
            f"{parsed.scheme or 'no'} scheme"
        )
    host = (parsed.hostname or "").lower()
    if not host:
        raise SourceBlocked(f"no host in {url!r}")
    if host not in allowed:
        raise SourceBlocked(
            f"{host} is not in the trusted framework-source allowlist; "
            "add it deliberately if this publisher is authoritative"
        )
    if parsed.port not in (None, 443):
        raise SourceBlocked(f"non-standard port {parsed.port} in {url!r}")
    if check_dns:
        _is_public_address(host)
    return url


class _AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect target before following it."""

    def __init__(self, allowed_hosts: Iterable[str] | None, chain: list[str]) -> None:
        self._allowed = allowed_hosts
        self._chain = chain

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        validate_url(newurl, allowed_hosts=self._allowed)
        self._chain.append(newurl)
        if len(self._chain) > DEFAULT_MAX_REDIRECTS:
            raise SourceBlocked(
                f"more than {DEFAULT_MAX_REDIRECTS} redirects from {req.full_url}"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_capped(response: Any, max_bytes: int, url: str) -> bytes:
    """Stream the body, refusing to buffer more than ``max_bytes``."""
    declared = response.headers.get("Content-Length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise SourceUnavailable(
            f"{url} declares {declared} bytes, over the {max_bytes}-byte limit"
        )
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise SourceUnavailable(
                f"{url} exceeded the {max_bytes}-byte response limit"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _content_type_ok(actual: str | None, expected: Iterable[str] | None) -> bool:
    if not expected:
        return True
    if not actual:
        return False
    base = actual.split(";", 1)[0].strip().lower()
    return any(base == e.lower() or base.endswith("/" + e.lower()) for e in expected)


def fetch(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    allowed_hosts: Iterable[str] | None = None,
    expect_content_types: Iterable[str] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    retries: int = DEFAULT_RETRIES,
    check_dns: bool = True,
) -> FetchResult:
    """Retrieve a framework source document under Agent7's egress policy.

    Passing ``etag`` / ``last_modified`` turns this into a conditional
    request: an unchanged document comes back as ``not_modified`` without a
    body, which is what makes a daily check of every source cheap.
    """
    validate_url(url, allowed_hosts=allowed_hosts, check_dns=check_dns)

    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "identity",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    delay = DEFAULT_BACKOFF
    last_error: Exception | None = None

    for attempt in range(1, max(1, retries) + 1):
        chain: list[str] = []
        opener = urllib.request.build_opener(
            _AllowlistRedirectHandler(allowed_hosts, chain)
        )
        request = urllib.request.Request(url, headers=headers)
        started = time.monotonic()
        try:
            with opener.open(request, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                content_type = response.headers.get("Content-Type")
                if not _content_type_ok(content_type, expect_content_types):
                    raise SourceUnavailable(
                        f"{url} returned content type {content_type!r}; "
                        f"expected one of {sorted(expect_content_types or [])}"
                    )
                body = _read_capped(response, max_bytes, url)
                if not body:
                    # Some anti-bot front ends answer 2xx with no body at all.
                    raise SourceChallenged(
                        f"{url} returned status {status} with an empty body, "
                        "which is how its bot protection refuses automated "
                        "clients; the publication was not served"
                    )
                if _looks_like_challenge(body):
                    raise SourceChallenged(
                        f"{url} served a bot-protection challenge page "
                        f"({len(body)} bytes) instead of the publication"
                    )
                return FetchResult(
                    url=url,
                    status=status,
                    raw=body,
                    etag=response.headers.get("ETag"),
                    last_modified=response.headers.get("Last-Modified"),
                    content_type=content_type,
                    redirect_chain=chain,
                    elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                )
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return FetchResult(
                    url=url,
                    status=304,
                    not_modified=True,
                    etag=etag,
                    last_modified=last_modified,
                    redirect_chain=chain,
                    elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                )
            last_error = SourceUnavailable(f"HTTP {exc.code} from {url}")
            if exc.code not in RETRYABLE_STATUS:
                raise last_error from exc
        except SourceBlocked:
            # An egress-policy refusal is never retried.
            raise
        except SourceUnavailable as exc:
            last_error = exc
        except Exception as exc:  # pragma: no cover - network dependent
            last_error = SourceUnavailable(f"{type(exc).__name__} from {url}: {exc}")

        if attempt < retries:
            logger.info(
                "retrying %s after %s (attempt %d/%d)", url, last_error, attempt, retries,
            )
            time.sleep(delay)
            delay *= 2

    raise last_error or SourceUnavailable(f"could not retrieve {url}")


def fetch_bytes(url: str, **kwargs: Any) -> bytes:
    """Convenience wrapper for callers that only want the body.

    Resolves ``fetch`` through the module namespace so a test that patches
    the retrieval layer reaches this path too.
    """
    import sys

    result = getattr(sys.modules[__name__], "fetch")(url, **kwargs)
    if result.not_modified:
        raise SourceUnavailable(f"{url} returned 304 but no cached body was supplied")
    return result.raw
