"""Tests for the high-level tool-registry wrapper."""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from tempfile import TemporaryDirectory

from ai_governance import GovernanceClient, UnmanagedToolSurfaceError
from ai_governance.enforcement import build_policy_from_manifest


@dataclass(frozen=True)
class FakeTool:
    name: str
    fn: Callable[..., Any]


class ToolRegistryWrapperTest(unittest.TestCase):
    def make_client(self, *, capabilities: list[dict[str, Any]], mode: str) -> GovernanceClient:
        policy = build_policy_from_manifest(
            {"system_id": "tool-registry-test", "capabilities": capabilities},
            mode=mode,
        )
        return GovernanceClient(
            system_id="tool-registry-test",
            enforcement_mode=mode,
            policy=policy,
            jsonl_path=Path(self.tempdir.name) / "events.jsonl",
        )

    def setUp(self) -> None:
        self.tempdir = TemporaryDirectory()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_wraps_dataclass_tool_and_blocks_denied_function(self) -> None:
        calls: list[int] = []

        def delete_application(application_id: int) -> str:
            calls.append(application_id)
            return "deleted"

        gov = self.make_client(
            capabilities=[
                {
                    "name": "delete_application",
                    "module_path": "app.delete_application",
                    "status": "denied",
                    "action_type": "delete",
                }
            ],
            mode="enforce",
        )

        wrapped = gov.wrap_tools(
            {"delete_application": FakeTool("delete_application", delete_application)}
        )

        result = wrapped["delete_application"].fn(42)

        self.assertTrue(result["agent7_blocked"])
        self.assertEqual(calls, [])

    def test_wraps_plain_callable_mapping(self) -> None:
        gov = self.make_client(
            capabilities=[
                {
                    "name": "lookup",
                    "module_path": "app.lookup",
                    "status": "approved",
                    "action_type": "read",
                }
            ],
            mode="enforce",
        )

        wrapped = gov.wrap_tools({"lookup": lambda value: value.upper()})

        self.assertEqual(wrapped["lookup"]("ok"), "OK")

    def test_enforce_rejects_unmanaged_tool(self) -> None:
        gov = self.make_client(
            capabilities=[
                {
                    "name": "lookup",
                    "module_path": "app.lookup",
                    "status": "approved",
                }
            ],
            mode="enforce",
        )

        with self.assertRaises(UnmanagedToolSurfaceError):
            gov.wrap_tools({"lookup": lambda: "ok", "send_email": lambda: "sent"})
