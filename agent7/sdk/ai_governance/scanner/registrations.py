"""Discovery of tools explicitly offered to an agent runtime.

This is deliberately separate from the heuristic candidate scanner. A source
function is not automatically an agent tool; a registration or tool decorator
is the stronger signal.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from .ast_scanner import (
    _build_import_map,
    _collect_attr_chain,
    _file_to_module,
    _relative,
    _walk_python_files,
)


def discover_registered_tools(
    root: str | Path,
    *,
    include_tests: bool = False,
) -> list[dict[str, Any]]:
    """Find explicit ``Tool(...)`` registrations and ``@*.tool`` functions."""

    root = Path(root).resolve()
    discovered: list[dict[str, Any]] = []
    for fpath in _walk_python_files(root, include_tests=include_tests):
        try:
            tree = ast.parse(fpath.read_text(encoding="utf-8", errors="replace"), filename=str(fpath))
        except (OSError, SyntaxError):
            continue
        module_path = _file_to_module(fpath, root)
        aliases = _build_import_map(tree, module_path=module_path)
        type_bindings = _parameter_type_bindings(tree, aliases)
        rel_path = _relative(fpath, root)

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _tool_decorator(node):
                    discovered.append(
                        _entry(
                            name=node.name,
                            implementation_path=f"{module_path}.{node.name}",
                            registration_type="decorator",
                            file_path=rel_path,
                            line=node.lineno,
                            resolution_status="resolved",
                        )
                    )
                continue
            if not isinstance(node, ast.Call) or not _is_tool_constructor(node):
                continue
            if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                continue
            name = node.args[0].value
            target = node.args[-1] if len(node.args) >= 2 else None
            implementation = _resolve_target(target, aliases, type_bindings, module_path)
            discovered.append(
                _entry(
                    name=name,
                    implementation_path=implementation,
                    registration_type="Tool",
                    file_path=rel_path,
                    line=node.lineno,
                    resolution_status="resolved" if implementation else "unresolved",
                )
            )

    # A registry can mention the same tool through multiple syntactic paths.
    # Keep the first registration and make the output deterministic.
    unique: dict[str, dict[str, Any]] = {}
    for item in discovered:
        unique.setdefault(item["name"], item)
    return [unique[name] for name in sorted(unique)]


def _entry(**values: Any) -> dict[str, Any]:
    values["source"] = "explicit_registration"
    values["confidence"] = 1.0 if values["resolution_status"] == "resolved" else 0.75
    return values


def _is_tool_constructor(node: ast.Call) -> bool:
    chain = _collect_attr_chain(node.func)
    return bool(chain and chain[-1] == "Tool")


def _tool_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        chain = _collect_attr_chain(target) if isinstance(target, ast.expr) else None
        if chain and chain[-1] == "tool":
            return True
    return False


def _parameter_type_bindings(
    tree: ast.Module,
    aliases: dict[str, tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    bindings: dict[str, tuple[str, ...]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]:
            if not isinstance(arg.annotation, ast.Name):
                continue
            target = aliases.get(arg.annotation.id)
            if target:
                bindings[arg.arg] = target
    return bindings


def _resolve_target(
    node: ast.AST | None,
    aliases: dict[str, tuple[str, ...]],
    type_bindings: dict[str, tuple[str, ...]],
    module_path: str,
) -> str | None:
    if node is None:
        return None
    chain = _collect_attr_chain(node) if isinstance(node, ast.expr) else None
    if not chain:
        return None
    root, *tail = chain
    if root in aliases:
        return ".".join((*aliases[root], *tail))
    if root in type_bindings:
        return ".".join((*type_bindings[root], *tail))
    if root in {"self", "cls"}:
        return None
    return ".".join((module_path, *chain))
