"""Privacy-safe governance instrumentation for Python AI agents and workflows.

The package is framework-neutral by default. Optional adapters add integration
support for providers and frameworks without making them base dependencies.
Events contain governance metadata and hashes rather than raw prompts,
responses, arguments, or results by default.
"""

from .approval import ApprovalSigner
from .client import (
    ApprovalContext,
    GovernanceClient,
    ManualActionContext,
    UnmanagedToolSurfaceError,
)
from .core import EventBuilder, SessionTracker, fingerprint, sanitize, utc_now, validate_event
from .discovery import discover_tools, write_tool_discovery
from .enforcement import Agent7Blocked, EnforcementPolicy, blocked_result
from .sinks import HttpSink, JsonlSink
from .writer import EvidenceApiSink, GovernanceEventWriter

try:
    from .callback import GovernanceCallback
except ModuleNotFoundError as exc:
    if exc.name != "langchain_core":
        raise
    _callback_import_error = exc

    class GovernanceCallback:  # type: ignore[no-redef]
        def __init__(self, *args, **kwargs) -> None:
            raise ImportError("GovernanceCallback requires langchain-core") from _callback_import_error

__all__ = [
    "Agent7Blocked",
    "ApprovalSigner",
    "ApprovalContext",
    "EnforcementPolicy",
    "EventBuilder",
    "EvidenceApiSink",
    "GovernanceClient",
    "ManualActionContext",
    "UnmanagedToolSurfaceError",
    "GovernanceCallback",
    "GovernanceEventWriter",
    "HttpSink",
    "JsonlSink",
    "SessionTracker",
    "blocked_result",
    "discover_tools",
    "fingerprint",
    "sanitize",
    "utc_now",
    "validate_event",
    "write_tool_discovery",
]
