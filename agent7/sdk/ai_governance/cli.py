from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``agent-governance``."""
    parser = argparse.ArgumentParser(
        prog="agent-governance",
        description="AI Governance SDK — local codebase scanner and utilities",
    )
    subparsers = parser.add_subparsers(dest="command")

    scan_p = subparsers.add_parser(
        "scan",
        help="Scan a Python codebase for governance capability candidates",
    )
    scan_p.add_argument("path", help="Root directory to scan")
    scan_p.add_argument(
        "--output", "-o",
        default="governance-discovery.json",
        help="Output file path (default: governance-discovery.json)",
    )
    scan_p.add_argument(
        "--format", "-f",
        choices=["json", "yaml"],
        default="json",
        dest="fmt",
        help="Output format (default: json)",
    )
    scan_p.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Print detailed progress",
    )
    scan_p.add_argument(
        "--include-tests",
        action="store_true",
        help="Include test_*.py and *_test.py files in discovery",
    )

    lint_p = subparsers.add_parser(
        "lint",
        help="Validate Python syntax, registered tools, and an optional manifest",
    )
    lint_p.add_argument("path", help="Root directory to lint")
    lint_p.add_argument(
        "--manifest", "-m", default=None,
        help="Optional governance.yaml to validate and resolve",
    )
    lint_p.add_argument(
        "--include-tests", action="store_true",
        help="Include test_*.py and *_test.py files in tool discovery",
    )

    test_p = subparsers.add_parser(
        "test",
        help="Run policy decisions against a JSON fixture file",
    )
    test_p.add_argument("policy", help="Path to governance.yaml")
    test_p.add_argument("--fixtures", "-f", required=True, help="Path to decision fixtures JSON")

    upload_p = subparsers.add_parser(
        "upload-discovery",
        help="Upload a governance-discovery.json to the Evidence API",
    )
    upload_p.add_argument("file", help="Path to governance-discovery.json")
    upload_p.add_argument(
        "--api",
        default="http://127.0.0.1:8000",
        help="Evidence API base URL (default: http://127.0.0.1:8000)",
    )
    upload_p.add_argument(
        "--system-id",
        default=None,
        help="Override system_id (default: read from discovery file)",
    )

    args = parser.parse_args(argv)

    if args.command == "scan":
        return _run_scan(args)
    if args.command == "lint":
        return _run_lint(args)
    if args.command == "test":
        return _run_policy_tests(args)
    if args.command == "upload-discovery":
        return _run_upload(args)

    parser.print_help()
    return 1


def _run_scan(args: argparse.Namespace) -> int:
    from ai_governance.scanner import (
        discover_registered_tools,
        format_discovery,
        scan_codebase,
        write_governance_discovery,
    )

    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        return 1

    if args.verbose:
        print(f"Scanning {root} …")

    candidates, model_surface, files_scanned, functions_seen, ignored = scan_codebase(
        root, verbose=args.verbose, include_tests=args.include_tests,
    )

    discovery = format_discovery(
        candidates=candidates,
        model_surface=model_surface,
        agent_tools=discover_registered_tools(root, include_tests=args.include_tests),
        files_scanned=files_scanned,
        functions_seen=functions_seen,
        ignored_helpers_count=ignored,
        root_path=root,
    )

    write_governance_discovery(discovery, args.output, fmt=args.fmt)

    summary = discovery["scan_summary"]
    print(f"Scan complete: {summary['files_scanned']} files, "
          f"{summary['candidates_found']} candidates, "
          f"{summary['model_surface_found']} model-usage entries")
    print(f"  high={summary['high_risk_count']}  "
          f"medium={summary['medium_risk_count']}  "
          f"low={summary['low_risk_count']}")
    print(f"Output: {args.output}")
    return 0


def _run_lint(args: argparse.Namespace) -> int:
    from ai_governance.scanner.ast_scanner import _walk_python_files
    from ai_governance.scanner import discover_registered_tools

    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        return 1

    errors: list[str] = []
    files = list(_walk_python_files(root, include_tests=args.include_tests))
    for path in files:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as exc:
            errors.append(f"{path}: {exc}")

    registrations = discover_registered_tools(root, include_tests=args.include_tests)
    unresolved = [
        item for item in registrations if item.get("resolution_status") != "resolved"
    ]

    manifest_names: set[str] = set()
    if args.manifest:
        from ai_governance.manifest import load_manifest

        try:
            config = load_manifest(args.manifest)
            manifest_names = {
                str(cap["name"])
                for cap in config.get("capabilities", [])
                if cap.get("status") not in {"false_positive", "not_a_capability"}
            }
            print(f"Manifest valid: {args.manifest}")
            print(f"  capabilities: {len(config.get('capabilities', []))}")
        except (OSError, SystemExit, ValueError) as exc:
            errors.append(f"manifest: {exc}")

    print(f"Linted {len(files)} Python files")
    print(f"  registered tools: {len(registrations)}")
    print(f"  unresolved registrations: {len(unresolved)}")
    if args.manifest:
        registered_names = {str(item["name"]) for item in registrations}
        ungoverned = sorted(registered_names - manifest_names)
        print(f"  registered tools missing from manifest: {len(ungoverned)}")
        if ungoverned:
            errors.append(
                "registered tools missing from manifest: " + ", ".join(ungoverned)
            )
    for item in unresolved:
        print(
            f"  warning: {item['name']} at {item['file_path']}:{item['line']} "
            f"({item['resolution_status']})"
        )
    if errors:
        for error in errors:
            print(f"  error: {error}", file=sys.stderr)
        return 1
    print("Lint passed")
    return 0


def _run_policy_tests(args: argparse.Namespace) -> int:
    import json

    from ai_governance.core import fingerprint, sanitize
    from ai_governance.enforcement import (
        authorize_action_local,
        build_action_request,
        build_policy_from_manifest,
    )
    from ai_governance.manifest import load_manifest

    try:
        config = load_manifest(args.policy)
        fixtures = json.loads(Path(args.fixtures).read_text(encoding="utf-8"))
    except (OSError, SystemExit, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: could not load policy fixtures: {exc}", file=sys.stderr)
        return 1

    cases = fixtures.get("cases") if isinstance(fixtures, dict) else fixtures
    if not isinstance(cases, list):
        print("Error: fixtures must be a list or an object with a 'cases' list", file=sys.stderr)
        return 1

    policy = build_policy_from_manifest(config)
    capabilities = {str(cap["name"]): cap for cap in config.get("capabilities", [])}
    failures = 0
    for index, case in enumerate(cases, start=1):
        name = str(case.get("name", f"case-{index}"))
        capability_name = str(case.get("capability", ""))
        raw_arguments = case.get("arguments") or {}
        cap = capabilities.get(capability_name, {})
        request = build_action_request(
            system_id=str(config["system_id"]),
            deployment_id=str(config.get("deployment_id", "local-test")),
            environment=str(config.get("environment", "local")),
            agent_id=str(config.get("agent_id", config["system_id"])),
            capability_name=capability_name,
            enforcement_mode=policy.mode,
            raw_arguments=raw_arguments,
            arguments_hash=fingerprint(sanitize(raw_arguments)),
            capability_id=cap.get("capability_id"),
            capability_status=cap.get("status"),
            module_path=cap.get("module_path"),
            action_type=cap.get("action_type"),
            approval_required=cap.get("approval_required"),
        )
        decision = authorize_action_local(request, policy, raw_arguments=raw_arguments)
        expected = str(case.get("expected", "")).upper()
        passed = decision.verdict.upper() == expected
        print(f"{'PASS' if passed else 'FAIL'} {name}: {decision.verdict} (expected {expected})")
        if not passed:
            failures += 1

    print(f"Policy tests: {len(cases) - failures} passed, {failures} failed")
    return 1 if failures else 0


def _run_upload(args: argparse.Namespace) -> int:
    import json
    from urllib.request import Request, urlopen
    from urllib.error import URLError

    fpath = Path(args.file)
    if not fpath.is_file():
        print(f"Error: {fpath} not found", file=sys.stderr)
        return 1

    discovery = json.loads(fpath.read_text(encoding="utf-8"))
    system_id = args.system_id or discovery.get("system_id")
    if not system_id:
        # Derive from scan summary or use filename
        system_id = fpath.stem.replace("governance-discovery", "").strip("-_") or "unknown-system"

    payload = json.dumps({"system_id": system_id, "discovery": discovery}).encode("utf-8")
    url = f"{args.api.rstrip('/')}/discovery/upload"

    try:
        req = Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except URLError as exc:
        print(f"Error: could not reach {url}: {exc}", file=sys.stderr)
        return 1

    print(f"Upload complete:")
    print(f"  system_id:        {result.get('system_id')}")
    print(f"  upload_id:        {result.get('upload_id')}")
    print(f"  candidates:       {result.get('candidates_stored')}")
    print(f"  reviews carried:  {result.get('reviews_carried_forward', 0)}")
    print(f"  dashboard:        {args.api.rstrip('/')}/ui/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
