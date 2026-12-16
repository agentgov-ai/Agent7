"""The Agent7 Copilot: a governed assistant inside the governance platform.

It answers questions about a system's compliance posture from the platform's
own data, and can propose changes. It is not privileged: it registers as a
governed system, its tools are capabilities, and every call is authorised by
the same engine that governs the agents it reports on.
"""
from __future__ import annotations

from .agent import ask, status
from .catalog import COPILOT_SYSTEM_ID, TOOLS
from .governed import ApprovalRequired, ToolDenied, approve_action, pending_approvals

__all__ = [
    "COPILOT_SYSTEM_ID",
    "ApprovalRequired",
    "TOOLS",
    "ToolDenied",
    "approve_action",
    "ask",
    "pending_approvals",
    "status",
]
