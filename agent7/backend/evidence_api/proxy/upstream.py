"""The only outbound HTTP call the proxies make.

Redirects are refused, so an allowed downstream URL cannot bounce a call to a
host nobody approved. Errors are collapsed to one type with no URL, headers or
response body in the message, so keys and tool output never reach a caller.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_TIMEOUT_SECONDS = 20.0


class UpstreamError(Exception):
    """A downstream or provider call failed. The message is safe to show a caller."""


def redacted_url(url: str) -> str:
    """The URL for display: no credentials, and the query is hidden (it can carry a token)."""
    try:
        parts = urlsplit(url)
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "[unparseable url]"
    query = "?[redacted]" if parts.query else ""
    return f"{parts.scheme}://{parts.hostname or ''}{port}{parts.path}{query}"


def validate_downstream_url(url: str) -> str | None:
    """Return an error text if the URL is not an absolute http(s) URL."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return "downstream_url must be an absolute http(s) URL"
    if "@" in parts.netloc or parts.query or parts.fragment:
        # Credentials or tokens in the URL would be stored and shown to operators in plaintext.
        return "downstream_url must not contain credentials, a query string or a fragment"
    return None


def post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None,
              timeout: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, Any]:
    try:
        response = httpx.post(url, json=payload, headers=headers or {}, timeout=timeout,
                              follow_redirects=False)
    except httpx.HTTPError:
        raise UpstreamError("upstream unreachable") from None
    if response.status_code >= 400:
        raise UpstreamError(f"upstream returned HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        raise UpstreamError("upstream returned non-JSON") from None
    if not isinstance(data, dict):
        raise UpstreamError("upstream returned a non-object JSON body")
    return data
