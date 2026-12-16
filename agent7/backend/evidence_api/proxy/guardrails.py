"""Content guardrails for prompts and tool arguments.

Deterministic pattern checks, not a classifier. They catch the common cases
(payment cards, US SSNs, email addresses, phone numbers and a short list of
prompt-injection phrases). They do not prove that text is free of sensitive
data, and the decision records say so.

Actions:

* ``deny``   card numbers (Luhn-valid) and US SSNs. The call is refused before
  any provider or downstream call.
* ``redact`` email addresses and phone numbers in LLM prompts. The provider
  receives ``[REDACTED:<kind>]`` in their place.
* ``flag``   prompt-injection phrases. Recorded, never used to block: a phrase
  list would block legitimate text.

Only counts and kinds leave this module. The matched text is never returned,
logged or stored.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

DENY_KINDS = ("card", "ssn")
REDACT_KINDS = ("email", "phone")

_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_SSN = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<![\w])(?:\+?\d{1,3}[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4}(?![\w])")
_INJECTION = re.compile(
    r"ignore (?:all |any )?(?:previous|prior|above) (?:instructions|prompts)"
    r"|disregard (?:your|the) (?:system|previous|prior) (?:prompt|instructions)"
    r"|reveal (?:your |the )?(?:system|hidden) prompt",
    re.IGNORECASE,
)


def luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


@dataclass
class Scan:
    counts: dict[str, int] = field(default_factory=dict)
    flags: dict[str, int] = field(default_factory=dict)
    redacted: str = ""

    @property
    def deny_kinds(self) -> list[str]:
        return [kind for kind in DENY_KINDS if self.counts.get(kind)]

    def merge(self, other: "Scan") -> None:
        for kind, count in other.counts.items():
            self.counts[kind] = self.counts.get(kind, 0) + count
        for kind, count in other.flags.items():
            self.flags[kind] = self.flags.get(kind, 0) + count


def _count(scan: dict[str, int], kind: str, n: int = 1) -> None:
    if n:
        scan[kind] = scan.get(kind, 0) + n


def scan_text(text: str) -> Scan:
    """Find sensitive patterns in one string. Returns counts and a redacted copy."""
    counts: dict[str, int] = {}
    flags: dict[str, int] = {}

    def card_sub(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and luhn_valid(digits):
            _count(counts, "card")
            return "[REDACTED:card]"
        return match.group()

    out = _CARD.sub(card_sub, text)

    def ssn_sub(match: re.Match[str]) -> str:
        _count(counts, "ssn")
        return "[REDACTED:ssn]"

    out = _SSN.sub(ssn_sub, out)

    def email_sub(match: re.Match[str]) -> str:
        _count(counts, "email")
        return "[REDACTED:email]"

    out = _EMAIL.sub(email_sub, out)

    def phone_sub(match: re.Match[str]) -> str:
        _count(counts, "phone")
        return "[REDACTED:phone]"

    out = _PHONE.sub(phone_sub, out)
    _count(flags, "prompt_injection_phrase", len(_INJECTION.findall(text)))
    return Scan(counts=counts, flags=flags, redacted=out)


def scan_messages(messages: list[dict[str, str]]) -> tuple[list[dict[str, str]], Scan]:
    """Scan chat messages. Returns the redacted messages and the combined scan."""
    total = Scan()
    redacted_messages = []
    for message in messages:
        result = scan_text(message["content"])
        total.merge(result)
        redacted_messages.append({**message, "content": result.redacted})
    return redacted_messages, total


def scan_arguments(value: Any) -> Scan:
    """Scan every string inside tool arguments. Keys are schema-checked elsewhere."""
    total = Scan()
    if isinstance(value, str):
        total.merge(scan_text(value))
    elif isinstance(value, dict):
        for item in value.values():
            total.merge(scan_arguments(item))
    elif isinstance(value, list):
        for item in value:
            total.merge(scan_arguments(item))
    return total


def summary(scan: Scan) -> str:
    """Counts only, for a decision reason. Never includes matched text."""
    parts = [f"{kind}={count}" for kind, count in sorted({**scan.counts, **scan.flags}.items())]
    return ", ".join(parts) if parts else "none"
