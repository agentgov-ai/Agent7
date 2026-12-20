from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ai_governance import (
    Agent7Blocked,
    ApprovalSigner,
    GovernanceClient,
    UnmanagedToolSurfaceError,
)
from ai_governance.cli import main as cli_main
from ai_governance.enforcement import build_policy_from_manifest
from ai_governance.scanner import discover_registered_tools, format_discovery, scan_codebase


class ScannerReleaseTest(unittest.TestCase):
    def test_registered_tools_are_resolved_and_test_files_are_excluded(self):
        root = Path(__file__).resolve().parents[1] / "fixtures" / "scanner"
        registrations = discover_registered_tools(root)
        names = {item["name"] for item in registrations}
        self.assertEqual(names, {"delete_application", "list_applications"})
        delete = next(item for item in registrations if item["name"] == "delete_application")
        self.assertEqual(
            delete["implementation_path"],
            "realistic_agent.api.ApplyTrackAPI.delete_application",
        )
        self.assertEqual(delete["resolution_status"], "resolved")
        self.assertNotIn("delete_fixture_data", names)

    def test_discovery_reports_agent_surface_and_coverage(self):
        root = Path(__file__).resolve().parents[1] / "fixtures" / "scanner"
        candidates, model_surface, files, functions, ignored = scan_codebase(root)
        registrations = discover_registered_tools(root)
        discovery = format_discovery(
            candidates=candidates,
            model_surface=model_surface,
            agent_tools=registrations,
            files_scanned=files,
            functions_seen=functions,
            ignored_helpers_count=ignored,
            root_path=root,
        )
        self.assertEqual(discovery["scan_summary"]["agent_tools_found"], 2)
        self.assertEqual(discovery["scan_summary"]["coverage_status"], "complete")


class SignedApprovalReleaseTest(unittest.TestCase):
    def _client(self, tmp: Path) -> GovernanceClient:
        policy = build_policy_from_manifest(
            {
                "system_id": "approval-release-test",
                "enforcement_mode": "enforce",
                "capabilities": [
                    {
                        "name": "send_email",
                        "status": "approved",
                        "approval_required": True,
                    }
                ],
            }
        )
        return GovernanceClient(
            system_id="approval-release-test",
            enforcement_mode="enforce",
            policy=policy,
            jsonl_path=tmp / "events.jsonl",
            on_deny="raise",
            approval_secret="test-only-secret",
        )

    def test_signed_approval_is_bound_to_arguments_and_does_not_log_token(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            gov = self._client(tmp)
            calls: list[str] = []

            @gov.tool(name="send_email", action_type="external_send", approval_required=True)
            def send_email(to: str, body: str) -> str:
                calls.append(to)
                return "sent"

            token = gov.issue_approval(
                name="send_email",
                arguments={"to": "hr@example.com", "body": "Follow up"},
                action_type="external_send",
                approver_id="reviewer-1",
            )

            self.assertEqual(
                send_email(
                    "hr@example.com",
                    "Follow up",
                    agent7_approval=token,
                ),
                "sent",
            )
            with self.assertRaises(Agent7Blocked):
                send_email(
                    "other@example.com",
                    "Follow up",
                    agent7_approval=token,
                )
            self.assertEqual(calls, ["hr@example.com"])
            self.assertNotIn(token, (tmp / "events.jsonl").read_text(encoding="utf-8"))

    def test_signed_approval_expires(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            gov = self._client(tmp)
            signer = ApprovalSigner("test-only-secret")
            token = signer.issue(
                system_id="approval-release-test",
                capability_name="send_email",
                arguments_hash="sha256:not-a-real-call",
                expires_in=-1,
            )
            self.assertFalse(
                signer.verify(
                    token,
                    system_id="approval-release-test",
                    capability_name="send_email",
                    arguments_hash="sha256:not-a-real-call",
                )
            )

    def test_enforce_startup_fails_if_an_approved_capability_cannot_be_wrapped(self):
        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "governance.yaml"
            manifest.write_text(
                yaml.safe_dump(
                    {
                        "system_id": "startup-safety-test",
                        "enforcement_mode": "enforce",
                        "capabilities": [
                            {
                                "name": "missing_tool",
                                "module_path": "does_not_exist.missing_tool",
                                "status": "approved",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            gov = GovernanceClient.from_config(
                manifest, jsonl_path=Path(tmp) / "events.jsonl"
            )
            with self.assertRaises(RuntimeError):
                gov.instrument_from_config()


class PrivacyReleaseTest(unittest.TestCase):
    def test_structured_results_do_not_persist_short_content_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            gov = GovernanceClient(system_id="privacy-test", jsonl_path=path)

            @gov.tool(name="list_applications", action_type="read")
            def list_applications():
                return [
                    {
                        "id": 7,
                        "company_name": "Wingtip Software",
                        "job_title": "Backend Engineer",
                        "status": "applied",
                    }
                ]

            list_applications()
            payload = path.read_text(encoding="utf-8")
            self.assertNotIn("Wingtip Software", payload)
            self.assertNotIn("Backend Engineer", payload)
            self.assertIn('"status": "applied"', payload)

    def test_long_content_fields_are_not_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            gov = GovernanceClient(system_id="privacy-test", jsonl_path=path)

            @gov.tool(name="send_email", action_type="communicate")
            def send_email(to: str, subject: str, body: str):
                return {"status": "sent", "body": body}

            body = "Private recruiter message: " + ("do not persist this sentence. " * 30)
            send_email("hr@example.com", "Follow up", body)
            payload = path.read_text(encoding="utf-8")
            self.assertNotIn(body, payload)
            self.assertNotIn("Private recruiter message", payload)

    def test_ip_and_iso_date_are_not_misclassified_as_phone_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            gov = GovernanceClient(system_id="privacy-test", jsonl_path=path)

            @gov.tool(name="fetch_job", action_type="read")
            def fetch_job(url: str):
                return {"url": url}

            fetch_job("http://127.0.0.1:8010/job/2026-12-19")
            event = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
            self.assertNotIn("<redacted-phone>", json.dumps(event))


class DeveloperCommandTest(unittest.TestCase):
    def test_lint_and_policy_fixture_commands(self):
        scanner_root = Path(__file__).resolve().parents[1] / "fixtures" / "scanner"
        policy_root = Path(__file__).resolve().parents[1] / "fixtures" / "policy_cases"
        self.assertEqual(cli_main(["lint", str(scanner_root)]), 0)
        self.assertEqual(
            cli_main(
                [
                    "test",
                    str(policy_root / "governance.yaml"),
                    "--fixtures",
                    str(policy_root / "cases.json"),
                ]
            ),
            0,
        )

    def test_lint_fails_when_a_registered_tool_is_missing_from_manifest(self):
        import yaml

        scanner_root = Path(__file__).resolve().parents[1] / "fixtures" / "scanner"
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "governance.yaml"
            manifest.write_text(
                yaml.safe_dump(
                    {
                        "system_id": "coverage-test",
                        "capabilities": [
                            {
                                "name": "list_applications",
                                "module_path": "realistic_agent.api.ApplyTrackAPI.list_applications",
                                "status": "approved",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                cli_main(["lint", str(scanner_root), "--manifest", str(manifest)]),
                1,
            )


class ManualInstrumentationTest(unittest.TestCase):
    def test_manual_action_records_success_without_persisting_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            gov = GovernanceClient(system_id="manual-test", jsonl_path=path)

            with gov.action(
                name="send_email",
                action_type="external_send",
                arguments={"to": "hr@example.com", "body": "private message"},
            ) as action:
                self.assertTrue(action.allowed)
                action.complete({"status": "sent", "body": "private message"})

            payload = path.read_text(encoding="utf-8")
            self.assertIn('"event_type": "tool_start"', payload)
            self.assertIn('"event_type": "tool_end"', payload)
            self.assertNotIn("private message", payload)

    def test_manual_action_blocks_before_entering_body(self):
        policy = build_policy_from_manifest(
            {
                "system_id": "manual-test",
                "enforcement_mode": "enforce",
                "capabilities": [
                    {"name": "delete_application", "status": "denied"}
                ],
            }
        )
        gov = GovernanceClient(
            system_id="manual-test",
            enforcement_mode="enforce",
            policy=policy,
        )
        side_effects: list[str] = []
        with self.assertRaises(Agent7Blocked):
            with gov.action(name="delete_application", action_type="delete", arguments={"id": 7}):
                side_effects.append("deleted")
        self.assertEqual(side_effects, [])

    def test_verified_approval_is_visible_without_persisting_the_token(self):
        policy = build_policy_from_manifest(
            {
                "system_id": "approval-test",
                "enforcement_mode": "enforce",
                "capabilities": [
                    {
                        "name": "send_email",
                        "status": "approved",
                        "approval_required": True,
                    }
                ],
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            gov = GovernanceClient(
                system_id="approval-test",
                enforcement_mode="enforce",
                policy=policy,
                jsonl_path=path,
            )

            @gov.tool(name="send_email", action_type="external_send", approval_required=True)
            def send_email(to: str) -> str:
                return to

            self.assertEqual(send_email("hr@example.com", agent7_approval={"verified": True}), "hr@example.com")
            payload = path.read_text(encoding="utf-8")
            self.assertNotIn('"verified"', payload)
            event = json.loads(payload.splitlines()[0])
            self.assertTrue(event["approval"]["granted"])


class ModelToolSurfaceTest(unittest.TestCase):
    def test_openai_records_offered_tools_and_response_tool_calls(self):
        from types import SimpleNamespace

        class Completions:
            def create(self, **kwargs):
                return SimpleNamespace(
                    model=kwargs["model"],
                    usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
                    choices=[
                        SimpleNamespace(
                            finish_reason="tool_calls",
                            message=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        function=SimpleNamespace(name="delete_application")
                                    )
                                ],
                            ),
                        )
                    ],
                )

        fake = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            client = GovernanceClient(system_id="model-test", jsonl_path=path).openai_client(client=fake)
            client.chat.completions.create(
                model="test-model",
                messages=[{"role": "user", "content": "private prompt"}],
                tools=[
                    {"type": "function", "function": {"name": "list_applications", "description": "private schema"}},
                    {"type": "function", "function": {"name": "delete_application"}},
                ],
            )
            events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            start, end = events
            self.assertEqual(start["attributes"]["tool_surface"]["count"], 2)
            self.assertEqual(
                start["attributes"]["tool_surface"]["names"],
                ["delete_application", "list_applications"],
            )
            self.assertEqual(end["attributes"]["tool_calls"]["names"], ["delete_application"])
            self.assertNotIn("private schema", path.read_text(encoding="utf-8"))

    def test_runtime_surface_reports_unmanaged_offered_tool(self):
        from types import SimpleNamespace

        class Completions:
            def create(self, **kwargs):
                return SimpleNamespace(
                    model=kwargs["model"],
                    usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
                    choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="ok"))],
                )

        fake = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            gov = GovernanceClient(system_id="model-test", jsonl_path=path)
            client = gov.openai_client(client=fake)
            client.chat.completions.create(
                model="test-model",
                messages=[{"role": "user", "content": "hello"}],
                tools=[{"type": "function", "function": {"name": "unmanaged_tool"}}],
            )
            event = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
            surface = event["attributes"]["tool_surface"]
            self.assertEqual(surface["coverage_status"], "incomplete")
            self.assertEqual(surface["uncovered"], ["unmanaged_tool"])

    def test_enforce_blocks_model_request_with_unmanaged_tool(self):
        from types import SimpleNamespace

        class Completions:
            def __init__(self):
                self.calls = 0

            def create(self, **kwargs):
                self.calls += 1
                return SimpleNamespace(model=kwargs["model"], usage=None, choices=[])

        completions = Completions()
        fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            gov = GovernanceClient(
                system_id="model-test",
                enforcement_mode="enforce",
                jsonl_path=path,
            )
            client = gov.openai_client(client=fake)
            with self.assertRaises(UnmanagedToolSurfaceError):
                client.chat.completions.create(
                    model="test-model",
                    messages=[{"role": "user", "content": "hello"}],
                    tools=[{"type": "function", "function": {"name": "unmanaged_tool"}}],
                )
            self.assertEqual(completions.calls, 0)
            events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([event["event_type"] for event in events], ["llm_error"])
            self.assertEqual(events[0]["attributes"]["policy_gap"], "unmanaged_model_tool")
