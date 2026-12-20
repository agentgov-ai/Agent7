from __future__ import annotations

from typing import Any

from ai_governance.core import fingerprint


def get_value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def message_count(messages: Any) -> int:
    return len(messages) if isinstance(messages, list) else 0


def message_roles(messages: Any) -> list[str]:
    if not isinstance(messages, list):
        return []
    roles: set[str] = set()
    for message in messages:
        role = get_value(message, "role", None)
        if role is not None:
            roles.add(str(role))
    return sorted(roles)


def token_usage(value: Any) -> dict[str, Any]:
    usage = get_value(value, "usage", value) or {}
    return {
        "prompt_tokens": get_value(usage, "prompt_tokens", get_value(usage, "input_tokens", None)),
        "completion_tokens": get_value(usage, "completion_tokens", get_value(usage, "output_tokens", None)),
        "total_tokens": get_value(usage, "total_tokens", None),
    }


def finish_reasons(response: Any) -> list[str]:
    reasons: list[str] = []
    for choice in get_value(response, "choices", []) or []:
        reason = get_value(choice, "finish_reason", None)
        if reason is not None:
            reasons.append(str(reason))
    return reasons


def tool_surface(tools: Any) -> dict[str, Any]:
    """Return names/counts for tools offered to a model, never their schemas."""
    names: list[str] = []
    for item in tools if isinstance(tools, list) else []:
        function = get_value(item, "function", item)
        name = get_value(function, "name", None)
        if name is None:
            name = get_value(item, "name", None)
        if name is not None:
            names.append(str(name))
    unique = sorted(set(names))
    return {
        "count": len(names),
        "names": unique,
        "names_hash": fingerprint(unique),
    }


def response_tool_calls(response: Any) -> dict[str, Any]:
    """Summarize model-requested tool calls without arguments or schemas."""
    names: list[str] = []
    for choice in get_value(response, "choices", []) or []:
        for call in get_value(get_value(choice, "message", None), "tool_calls", []) or []:
            function = get_value(call, "function", call)
            name = get_value(function, "name", None)
            if name is not None:
                names.append(str(name))
    unique = sorted(set(names))
    return {"count": len(names), "names": unique, "names_hash": fingerprint(unique)}


def anthropic_tool_calls(response: Any) -> dict[str, Any]:
    """Summarize Anthropic ``tool_use`` blocks without input values."""
    names: list[str] = []
    for block in get_value(response, "content", []) or []:
        if get_value(block, "type", None) == "tool_use":
            name = get_value(block, "name", None)
            if name is not None:
                names.append(str(name))
    unique = sorted(set(names))
    return {"count": len(names), "names": unique, "names_hash": fingerprint(unique)}
