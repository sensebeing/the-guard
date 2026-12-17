"""Public command surface."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .auto_update import (
    guard_status,
    maybe_delegate_to_checkout,
    maybe_trigger_background_auto_update,
    self_update,
)
from .config import (
    GITHUB_PUBLISH_MODES,
    REVIEW_INTEGRATION_MODES,
    VERSION,
    load_config,
)
from .distill import distill
from .finding import Finding
from .git_helpers import (
    changed_files,
    clean_git_env,
    local_branch_behind_origin,
    resolve_changed_base,
)
from .hooks import edit_guard, main_push_gate
from .init import initialize
from .policy import PolicyError, load_policy
from .review.cli import main as review_main, should_update_after_review
from .review.github import (
    DETERMINISTIC_CHECK_RUN_NAME,
    DETERMINISTIC_CHECK_TITLE,
    publish_github_pr_review,
    resolve_github_publish_mode,
)
from .topology import check_contract_drift, audit_topology, run_topology_guard, sync_topology


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="guard",
        description="Upfront engineering policy and independent pre-merge review",
        epilog="Independent review: guard review [run|check-push|probe]. Aliases: guard check-push, guard probe.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in (
        "check",
        "init",
        "distill",
        "topology",
        "hook",
        "status",
        "self-update",
    ):
        p = sub.add_parser(name)
        if name != "self-update":
            p.add_argument("--repo-root", default=".")
        if name in {"check", "distill", "topology", "status", "self-update"}:
            p.add_argument("--json", action="store_true")
        if name in {"check", "topology"}:
            p.add_argument("--base", default=None)
            p.add_argument("--file", action="append", default=[])
        if name == "check":
            p.add_argument("--policy-only", action="store_true")
            p.add_argument("--github-pr", default=None)
            p.add_argument("--github-dry-run", action="store_true")
            p.add_argument(
                "--github-publish-mode",
                choices=list(GITHUB_PUBLISH_MODES),
                default=None,
            )
        if name == "init":
            p.add_argument("--preset", choices=["core", "full"], default="core")
            p.add_argument("--rules-dir", default="docs/standards/rules")
            p.add_argument("--manifest-file", default="AGENTS.md")
            p.add_argument("--with-hooks", action="store_true")
            p.add_argument("--with-github-workflow", action="store_true")
            p.add_argument(
                "--integration-mode",
                choices=list(REVIEW_INTEGRATION_MODES),
                default=None,
            )
        if name == "topology":
            p.add_argument("action", choices=["sync", "check", "audit"])
        if name == "hook":
            p.add_argument("action", choices=["edit-guard", "main-push-gate"])
        if name in {"status", "self-update"}:
            p.add_argument("--checkout-dir", default=None)
            p.add_argument("--home-dir", default=None)
            p.add_argument("--state-dir", default=None)
            p.add_argument("--gemini-dir", default=None)
        if name == "self-update":
            p.add_argument("--quiet", action="store_true")
    return parser


def _extract_repo_root(values: list[str]) -> Path:
    for idx, token in enumerate(values):
        if token == "--repo-root" and idx + 1 < len(values):
            return Path(values[idx + 1]).resolve()
        if token.startswith("--repo-root="):
            return Path(token.partition("=")[2]).resolve()
    return Path(".").resolve()


def _extract_optional_path(values: list[str], option: str) -> str | None:
    for idx, token in enumerate(values):
        if token == option and idx + 1 < len(values):
            return values[idx + 1]
        if token.startswith(option + "="):
            return token.partition("=")[2]
    return None


def _resolve_head_commit(root: Path) -> str:
    try:
        head_sha = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"],
            cwd=root,
            env=clean_git_env(),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            "Cannot publish GitHub check without a resolvable committed HEAD"
        ) from exc
    if not head_sha:
        raise RuntimeError(
            "Cannot publish GitHub check without a resolvable committed HEAD"
        )
    return head_sha


def _publish_check_github_review(
    target: str | None,
    *,
    base: str,
    findings: Sequence[Finding],
    head_sha: str | None,
    policy_only: bool,
    dry_run: bool,
    publish_mode: str,
) -> dict[str, Any] | None:
    if not target:
        return None
    verdict = "NO-GO" if findings else "GO"
    if policy_only:
        summary = "Policy manifest validation passed (topology checks skipped via --policy-only)."
    elif findings:
        summary = f"Deterministic policy and topology check found {len(findings)} blocking violation(s) (base {base})."
    else:
        summary = f"Deterministic policy and topology check passed with 0 findings (base {base})."
    return publish_github_pr_review(
        target,
        verdict=verdict,
        summary=summary,
        findings=findings,
        commit_id=head_sha,
        dry_run=dry_run,
        publish_mode=publish_mode,
        check_name=DETERMINISTIC_CHECK_RUN_NAME,
        title_prefix=DETERMINISTIC_CHECK_TITLE,
    )


def _should_trigger_delegated_auto_update(values: list[str]) -> bool:
    command = values[0] if values else ""
    if command == "status":
        return False
    if command in {"review", "check-push", "probe"}:
        sub_values = values[1:] if command == "review" else values
        return should_update_after_review(sub_values, 0)
    return True


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    command = values[0] if values else ""
    root = _extract_repo_root(values)
    should_trigger_auto_update = False
    try:
        if command != "self-update":
            delegated_code = maybe_delegate_to_checkout(
                values,
                active_repo_root=root,
                home_dir=_extract_optional_path(values, "--home-dir"),
                state_dir=_extract_optional_path(values, "--state-dir"),
                gemini_dir=_extract_optional_path(values, "--gemini-dir"),
                trigger_auto_update=_should_trigger_delegated_auto_update(values),
            )
            if delegated_code is not None:
                return delegated_code
        if command in {"review", "check-push", "probe"}:
            sub_values = values[1:] if command == "review" else values
            code = review_main(sub_values, _from_root_cli=True)
            should_trigger_auto_update = should_update_after_review(sub_values, code)
            return code
        parser = build_parser()
        args = parser.parse_args(values)
        command = args.command
        if args.command == "self-update":
            report = self_update(
                checkout_dir=args.checkout_dir,
                home_dir=args.home_dir,
                state_dir=args.state_dir,
                gemini_dir=args.gemini_dir,
            )
            if not args.quiet:
                if args.json:
                    print(json.dumps(report, indent=2))
                else:
                    print(
                        f"guard self-update: {report['status']} "
                        f"(source={report['source_status']}, head={report.get('head_sha') or 'none'})"
                    )
            return 0
        if args.command == "status":
            report = guard_status(
                version=VERSION,
                home_dir=args.home_dir,
                state_dir=args.state_dir,
                gemini_dir=args.gemini_dir,
                checkout_dir=args.checkout_dir,
            )
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                auto_state = (report.get("auto_update") or {}).get("status", "never")
                print(
                    f"guard {report['version']}: checkout={report.get('checkout') or 'none'}, "
                    f"auto_update={auto_state}"
                )
            return 0
        root = Path(args.repo_root).resolve()
        if args.command == "init":
            print(
                json.dumps(
                    initialize(
                        root,
                        preset=args.preset,
                        rules_dir=args.rules_dir,
                        manifest_file=args.manifest_file,
                        with_hooks=args.with_hooks,
                        with_github_workflow=args.with_github_workflow,
                        integration_mode=args.integration_mode,
                    ),
                    indent=2,
                )
            )
            return 0
        if args.command == "distill":
            print(json.dumps(distill(root), indent=2))
            return 0
        if args.command == "hook":
            should_trigger_auto_update = True
            return (edit_guard if args.action == "edit-guard" else main_push_gate)(
                root, sys.stdin.read()
            )
        if (
            args.command == "topology"
            and args.action in {"sync", "audit"}
            and (args.base is not None or args.file)
        ):
            raise ValueError(f"topology {args.action} does not accept --base or --file")
        if args.command == "topology" and args.action == "sync":
            print(json.dumps(sync_topology(root), indent=2))
            return 0
        if args.command == "topology" and args.action == "audit":
            report = audit_topology(root)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                for finding in report["findings"]:
                    print(
                        f"{finding['path']}:{finding['line']}: {finding['rule_id']}: {finding['message']}"
                    )
                for module in report["unregistered_modules"]:
                    print(f"Unregistered module: {module}")
                for module in report["retired_modules"]:
                    print(f"Retired module: {module}")
                for path in report["missing_modules"]:
                    print(f"Missing module: {path}")
                for item in report["missing_boundary_docs"]:
                    print(f"Missing boundary doc: {item['module']}: {item['doc']}")
                for item in report["stale_dependencies"]:
                    print(
                        f"Stale dependency: {item['module']} -> {item['unused_dependency']}"
                    )
                print(
                    "Topology audit: PASS"
                    if report["passed"]
                    else "Topology audit: FAIL"
                )
            return 0 if report["passed"] else 2
        check_revision = (
            _resolve_head_commit(root)
            if args.command == "check" and args.github_pr
            else None
        )
        cfg = load_config(root, revision=check_revision)
        if args.command == "check":
            load_policy(root, revision=check_revision, config=cfg)
        if args.command == "check" and args.base is not None and not args.policy_only:
            stale_branch = local_branch_behind_origin(root, args.base)
            if stale_branch is not None:
                print(
                    f"[the-guard] warning: local branch '{stale_branch}' is behind 'origin/{stale_branch}'; "
                    f"use '--base origin/{stale_branch}' or omit '--base'.",
                    file=sys.stderr,
                )
        base = (
            args.base or cfg.main_branch
            if args.command == "check" and args.policy_only
            else resolve_changed_base(root, args.base, main_branch=cfg.main_branch)
        )
        if args.command == "check" and args.policy_only:
            findings: list[Finding] = []
        else:
            target_files = (
                list(args.file)
                if args.file
                else changed_files(
                    root, base, main_branch=cfg.main_branch, head=check_revision
                )
            )
            findings = run_topology_guard(
                root, target_files, base=base, config=cfg, revision=check_revision
            )
            if not args.file:
                findings.extend(
                    check_contract_drift(
                        root, target_files, base=base, config=cfg, revision=check_revision
                    )
                )
        should_trigger_auto_update = args.command == "check"
        gh_receipt = _publish_check_github_review(
            args.github_pr if args.command == "check" else None,
            base=base,
            findings=findings,
            head_sha=check_revision,
            policy_only=args.policy_only if args.command == "check" else False,
            dry_run=args.github_dry_run if args.command == "check" else False,
            publish_mode=resolve_github_publish_mode(
                args.github_publish_mode if args.command == "check" else None,
                cfg,
            ),
        )
        if args.json:
            output = {
                "status": "NO-GO" if findings else "GO",
                "findings": [asdict(f) for f in findings],
            }
            if gh_receipt is not None:
                output["github_review"] = gh_receipt
            print(json.dumps(output, indent=2))
        else:
            for f in findings:
                print(f"{f.path}:{f.line}: {f.rule_id}: {f.message}")
            print("## The Guard: NO-GO" if findings else "## The Guard: GO")
        return 2 if findings else 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        if command == "self-update" and "--quiet" in values:
            return 3
        print(f"guard: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, (PolicyError, ValueError)) else 3
    finally:
        if should_trigger_auto_update:
            maybe_trigger_background_auto_update(active_repo_root=root)


if __name__ == "__main__":
    raise SystemExit(main())
