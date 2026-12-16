"""Source-specific adapters, keyed by the ``adapter`` field in the registry."""
from __future__ import annotations

from .base import (
    FetchResult,
    FrameworkAdapter,
    SourceBlocked,
    SourceChallenged,
    SourceParseError,
    SourceUnavailable,
)
from .csv_table import CsvTableAdapter
from .eurlex import EurLexAdapter
from .git_markdown import GitMarkdownAdapter
from .legal_html import LegalHtmlAdapter
from .nist_playbook import NistPlaybookAdapter
from .structured_json import StructuredJsonAdapter

ADAPTERS: dict[str, type[FrameworkAdapter]] = {
    GitMarkdownAdapter.adapter_id: GitMarkdownAdapter,
    StructuredJsonAdapter.adapter_id: StructuredJsonAdapter,
    CsvTableAdapter.adapter_id: CsvTableAdapter,
    LegalHtmlAdapter.adapter_id: LegalHtmlAdapter,
    NistPlaybookAdapter.adapter_id: NistPlaybookAdapter,
    EurLexAdapter.adapter_id: EurLexAdapter,
}


def get_adapter(adapter_id: str) -> FrameworkAdapter:
    try:
        return ADAPTERS[adapter_id]()
    except KeyError:
        raise SourceParseError(f"unknown adapter: {adapter_id}") from None


__all__ = [
    "ADAPTERS",
    "CsvTableAdapter",
    "EurLexAdapter",
    "FetchResult",
    "FrameworkAdapter",
    "GitMarkdownAdapter",
    "LegalHtmlAdapter",
    "NistPlaybookAdapter",
    "SourceBlocked",
    "SourceChallenged",
    "SourceParseError",
    "SourceUnavailable",
    "StructuredJsonAdapter",
    "get_adapter",
]
