from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

_SENSITIVE_KEY = re.compile(
    r"(api[_-]?key|secret|password|passwd|token|authorization|cookie|cvv|cvc|card[_-]?number|access[_-]?key)",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
# Keep dotted IP addresses and ISO dates intact. The previous expression
# treated both as phone numbers, which destroyed useful evidence such as the
# URL a job posting was fetched from.
_PHONE = re.compile(r"(?<!\d)(?:\+\d[\d\s()-]{7,}\d|\d{10,})(?!\d)")
_LONG_DIGITS = re.compile(r"(?<!\d)\d{12,19}(?!\d)")
_CONTENT_KEY = re.compile(
    r"^(body|content|description|html|message|notes|prompt|query|response|result|text)$",
    re.IGNORECASE,
)
_PATH_KEY = re.compile(r"^(path|file|filename|data_dir|directory)$", re.IGNORECASE)
_SAFE_SUMMARY_KEY = re.compile(
    r"^(id|.*_id|count|total|limit|offset|status|state|ok|success|deleted|created|updated|allowed|blocked|error_code|duration_ms)$",
    re.IGNORECASE,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_string(value: str, max_length: int = 512) -> str:
    value = _EMAIL.sub("<redacted-email>", value)
    value = _PHONE.sub("<redacted-phone>", value)
    value = _LONG_DIGITS.sub("<redacted-number>", value)
    if len(value) > max_length:
        return value[:max_length] + "…<truncated>"
    return value


def sanitize(value: Any, *, depth: int = 0, max_depth: int = 6) -> Any:
    if depth > max_depth:
        return "<max-depth>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _sanitize_string(value)
    if isinstance(value, bytes):
        return f"<bytes:{len(value)}>"
    if isinstance(value, dict):
        clean: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            clean[key_text] = "<redacted>" if _SENSITIVE_KEY.search(key_text) else sanitize(
                item, depth=depth + 1, max_depth=max_depth
            )
        return clean
    if isinstance(value, (list, tuple, set)):
        return [sanitize(item, depth=depth + 1, max_depth=max_depth) for item in list(value)[:100]]
    if hasattr(value, "model_dump"):
        try:
            return sanitize(value.model_dump(), depth=depth + 1, max_depth=max_depth)
        except Exception:
            pass
    if hasattr(value, "dict"):
        try:
            return sanitize(value.dict(), depth=depth + 1, max_depth=max_depth)
        except Exception:
            pass
    return _sanitize_string(str(value))


def privacy_safe_summary(
    value: Any,
    *,
    key: str | None = None,
    depth: int = 0,
    redact_unknown_fields: bool = False,
) -> Any:
    """Create a persisted summary without storing arbitrary text content.

    Short identifiers remain useful for debugging. Content-bearing fields and
    long or multi-line strings become metadata-only values. This is separate
    from :func:`sanitize` so callers that need an in-process cleaned value keep
    their existing behavior.
    """
    if depth > 6:
        return "<max-depth>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if _PATH_KEY.search(key or ""):
            return "<redacted-path>"
        if redact_unknown_fields and key is not None and not _SAFE_SUMMARY_KEY.search(key):
            return f"<redacted-text:{len(value)}>"
        if _CONTENT_KEY.search(key or "") or len(value) > 160 or "\n" in value or "\r" in value:
            return f"<redacted-text:{len(value)}>"
        return _sanitize_string(value)
    if isinstance(value, dict):
        return {
            str(name): privacy_safe_summary(
                item,
                key=str(name),
                depth=depth + 1,
                redact_unknown_fields=redact_unknown_fields,
            )
            for name, item in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        items = list(value)[:100]
        return [
            privacy_safe_summary(
                item,
                key="" if redact_unknown_fields else None,
                depth=depth + 1,
                redact_unknown_fields=redact_unknown_fields,
            )
            for item in items
        ]
    if hasattr(value, "model_dump"):
        try:
            return privacy_safe_summary(
                value.model_dump(),
                key=key,
                depth=depth + 1,
                redact_unknown_fields=redact_unknown_fields,
            )
        except Exception:
            pass
    if hasattr(value, "dict"):
        try:
            return privacy_safe_summary(
                value.dict(),
                key=key,
                depth=depth + 1,
                redact_unknown_fields=redact_unknown_fields,
            )
        except Exception:
            pass
    return privacy_safe_summary(
        str(value),
        key=key,
        depth=depth + 1,
        redact_unknown_fields=redact_unknown_fields,
    )
