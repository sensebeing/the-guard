"""Git pre-push integration anchored to the actual ref updates supplied by Git."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import load_config, root_contract_document_paths
from .git_helpers import GIT_REPO_ENV_VARS, changed_files, clean_git_env, git_ok, resolve_changed_file
from .policy import PolicyError, load_policy
from .review.repository import (
    collect_review_scope,
    diagnose_missing_receipt,
    resolve_or_carry_forward_receipt,
)
from .review.session import compute_review_contract_digest
from .topology import check_contract_drift, run_topology_guard


_LEGACY_HOOK_CONTENT = (
    "#!/bin/sh\n# Managed by the-guard\n"
    'exec guard hook main-push-gate --repo-root "$(git rev-parse --show-toplevel)"\n'
)
HOOK_CONTENT = (
    "#!/bin/sh\n"
    "# Managed by the-guard\n"
    "if ! top=$(git rev-parse --show-toplevel 2>/dev/null); then\n"
    "    echo 'the-guard pre-push: could not resolve the Git worktree root.' >&2\n"
    "    exit 1\n"
    "fi\n"
    f"unset {' '.join(GIT_REPO_ENV_VARS)}\n"
    'if ! guard_bin=$(command -v guard 2>/dev/null) || [ ! -f "$guard_bin" ] || [ ! -x "$guard_bin" ]; then\n'
    '    guard_bin="$HOME/.local/bin/guard"\n'
    "fi\n"
    'if [ ! -f "$guard_bin" ] || [ ! -x "$guard_bin" ]; then\n'
    "    echo 'the-guard pre-push: install guard with uv tool install git+https://github.com/sensebeing/the-guard' >&2\n"
    "    exit 1\n"
    "fi\n"
    'exec "$guard_bin" hook main-push-gate --repo-root "$top"\n'
)


def hook_install_plan(root: Path | str) -> Path:
    """Resolve the managed pre-push hook without writing; refuse to replace a customized one."""
    root = Path(root).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--git-path", "hooks"],
        cwd=root,
        env=clean_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    directory = Path(proc.stdout.strip())
    if not directory.is_absolute():
        directory = root / directory
    hook = directory / "pre-push"
    if hook.exists() and hook.read_text() not in (HOOK_CONTENT, _LEGACY_HOOK_CONTENT):
        raise ValueError(
            f"Refusing to overwrite existing hook: {hook}; chain guard hook main-push-gate explicitly"
        )
    return hook


def install_hooks(root: Path | str) -> Path:
    hook = hook_install_plan(root)
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(HOOK_CONTENT)
    hook.chmod(0o755)
    return hook


def main_push_gate(root: Path | str, input_text: str) -> int:
    root = Path(root).resolve()
    for line in input_text.splitlines():
        fields = line.split()
        if len(fields) != 4:
            raise ValueError("Invalid git pre-push input")
        _, local_sha, remote_ref, remote_sha = fields
        if not remote_ref.startswith("refs/heads/"):
            continue
        deleting = set(local_sha) == {"0"}
        snapshot_config = load_config(root, revision="HEAD" if deleting else local_sha)
        if remote_ref != "refs/heads/" + snapshot_config.main_branch:
            continue
        if snapshot_config.review.get("integration_mode") == "github-pr":
            print(
                "NO-GO: repository uses GitHub PR mode (review.integration_mode=github-pr); "
                "direct push to refs/heads/"
                + snapshot_config.main_branch
                + " is disabled. Push a topic branch, open a PR with gh pr create, "
                "run guard review --github-pr <owner/repo#number>, and merge via gh pr merge.",
                file=sys.stderr,
            )
            return 2
        if deleting:
            continue
        if set(remote_sha) == {"0"}:
            raise ValueError(
                "Protected branch creation needs an explicit reviewed baseline; initialize the remote before enabling this hook"
            )
        if not git_ok(root, ["git", "cat-file", "-e", f"{remote_sha}^{{commit}}"]):
            print(
                "NO-GO: remote target commit is not fetched locally; run git fetch and retry.",
                file=sys.stderr,
            )
            return 2
        try:
            snapshot_policy = load_policy(
                root, revision=local_sha, config=snapshot_config
            )
            changed = changed_files(root, remote_sha, head=local_sha)
            findings = run_topology_guard(
                root,
                changed,
                base=remote_sha,
                config=snapshot_config,
                revision=local_sha,
            )
            findings.extend(
                check_contract_drift(
                    root,
                    changed,
                    base=remote_sha,
                    config=snapshot_config,
                    revision=local_sha,
                )
            )
        except PolicyError as exc:
            print(f"NO-GO: {exc}", file=sys.stderr)
            return 2
        for finding in findings:
            print(
                f"{finding.path}:{finding.line}: {finding.rule_id}: {finding.message}",
                file=sys.stderr,
            )
        if findings:
            return 2
        scope = collect_review_scope(
            root, main_branch=remote_sha, head_ref=local_sha, config=snapshot_config
        )
        if scope.is_exempt:
            continue
        current_contract_digest = compute_review_contract_digest(
            snapshot_policy, snapshot_config, repo_root=root, revision=scope.head_sha, scope=scope,
        )
        receipt = resolve_or_carry_forward_receipt(
            root,
            scope,
            persist=False,
            config=snapshot_config,
            policy=snapshot_policy,
            contract_digest=current_contract_digest,
        )
        if receipt is None:
            print(
                diagnose_missing_receipt(root, scope, contract_digest=current_contract_digest),
                file=sys.stderr,
            )
            return 2
    return 0


_APPLY_PATCH_HEADERS = (
    "*** Add File: ",
    "*** Update File: ",
    "*** Delete File: ",
    "*** Move to: ",
)


def _extract_edit_paths(payload: dict[str, Any]) -> list[str]:
    if not isinstance(payload, dict):
        return []
    tool_input = payload.get("tool_input", payload)
    if isinstance(tool_input, dict):
        path = tool_input.get("file_path") or tool_input.get("path")
        if isinstance(path, str) and path.strip():
            return [path]
        patch_text = next(
            (
                value
                for key in ("patch", "input", "command")
                if isinstance(value := tool_input.get(key), str) and value
            ),
            None,
        )
    elif isinstance(tool_input, str):
        patch_text = tool_input
    else:
        return []
    if not patch_text:
        return []
    is_apply_patch = payload.get("tool_name") == "apply_patch"
    if (
        not is_apply_patch
        and "*** Begin Patch" not in patch_text
        and not any(header in patch_text for header in _APPLY_PATCH_HEADERS)
    ):
        return []
    paths: list[str] = []
    for line in patch_text.splitlines():
        for header in _APPLY_PATCH_HEADERS:
            if line.startswith(header):
                candidate = line.removeprefix(header).strip()
                if candidate and candidate not in paths:
                    paths.append(candidate)
                break
    return paths


def edit_guard(root: Path | str, input_text: str) -> int:
    root = Path(root).resolve()
    payload = json.loads(input_text or "{}")
    raw_paths = _extract_edit_paths(payload)
    if not raw_paths:
        return 0
    rel_paths: list[str] = []
    for raw_path in raw_paths:
        resolved = resolve_changed_file(root, raw_path)
        if resolved is None:
            continue
        rel_path, _ = resolved
        if rel_path not in rel_paths:
            rel_paths.append(rel_path)
    if not rel_paths:
        return 0
    try:
        cfg = load_config(root)
        root_contract_paths = root_contract_document_paths(cfg)
        if any(
            rel_path == ".guard/config.json"
            or rel_path in {"AGENTS.md", "CLAUDE.md"}
            or rel_path in root_contract_paths
            or rel_path.endswith(".md")
            for rel_path in rel_paths
        ):
            load_policy(root, config=cfg)
        findings = run_topology_guard(root, rel_paths, config=cfg)
        if ".guard/config.json" in rel_paths:
            findings.extend(
                check_contract_drift(root, [".guard/config.json"], config=cfg)
            )
    except (PolicyError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    for finding in findings:
        print(
            f"{finding.path}:{finding.line}: {finding.rule_id}: {finding.message}",
            file=sys.stderr,
        )
    return 2 if findings else 0
