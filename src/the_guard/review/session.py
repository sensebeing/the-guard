"""Persistence for architecture review receipts, incremental review sessions, and bounded run logs."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import IO, Any

from ..auto_update import (
    _installed_vcs_commit,
    compute_package_tree_digest,
    load_auto_update_status,
)
from ..config import GuardConfig, load_config, root_contract_document_paths
from ..git_helpers import (
    git_stdout,
    read_repository_files_batch,
    resolve_revision_symlinks,
)
from ..policy import Policy, Rule, validate_instruction_file
from ..topology.configured import rule_applies_to_modules
from .contract import (
    PROMPT_SKILL_PATH_MARKERS,
    REVIEW_CONTRACT_VERSION,
    BlockingFinding,
    ReviewScope,
)
from .documents import (
    _tree_entries,
    architecture_blueprint_paths,
    boundary_document_paths,
    contract_document_paths,
    effective_task_blueprint_paths,
    existing_document_paths,
    normalize_task_blueprint_anchors,
    read_document,
    resolve_scope_modules,
    scoped_boundary_document_paths,
)

RECEIPT_SCHEMA = "the-guard-receipt/v1"
SESSION_SCHEMA = "the-guard-session/v1"
LOG_META_SCHEMA = "the-guard-log-meta/v1"
UTC = timezone.utc
MAX_RETAINED_RUN_LOGS = 30
MAX_RETAINED_LOGS_PER_WORKTREE = 4
MIN_RETAINED_RECENT_RUNS = 10
MAX_RETAINED_WORKTREE_LOG_AGE_SECONDS = 7 * 24 * 3600
MAX_INDEX_LOG_BYTES = 2 * 1024 * 1024
MAX_RETAINED_SESSIONS = 32
MAX_RETAINED_RECEIPTS = 200
_CODEX_HOME_KEY_RE = re.compile(r"[0-9a-f]{16}")
_LOGGER = logging.getLogger(__name__)
_LOG_INDEX_LOCK = threading.Lock()
_SCOPED_RULE_KEYS = (
    "retired_tables",
    "forbidden_patterns",
    "forbidden_imports",
    "exclusive_sql_owners",
)
_REVIEW_SELECTOR_KEYS = frozenset({
    "integration_mode",
    "github_publish_mode",
    "reviewable_extensions",
    "reviewable_prefixes",
    "extra_reviewable_paths",
    "service_config_roots",
    "blueprint_globs",
    "operational_ledgers",
    "rule_scope_globs",
})
_EMPTY_DEFAULT_LIST_REVIEW_SELECTORS = frozenset({
    "extra_reviewable_paths",
    "reviewable_prefixes",
    "blueprint_globs",
})
_FRONTEND_EXTENSIONS = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".swift", ".kt", ".kts",
    ".css", ".scss", ".sass", ".less",
    ".html", ".htm", ".vue", ".svelte", ".astro",
    ".strings", ".stringsdict", ".xcstrings", ".storyboard", ".xib", ".svg",
})
_FRONTEND_PATH_PARTS = frozenset({
    "frontend", "web", "ui", "client", "ios", "macos", "android", "mobile", "apps",
})
_FRONTEND_LANGUAGES = frozenset({
    "swift", "typescript", "javascript", "kotlin", "dart", "objective-c", "html", "css",
})
_SKILL_PREFIXES = ("skills/", ".agents/", ".claude/", ".codex/")


def is_valid_codex_home_key(value: Any) -> bool:
    return isinstance(value, str) and bool(_CODEX_HOME_KEY_RE.fullmatch(value))


def _snapshot_document_bodies(
    repo_root: Path | None,
    paths: set[str],
    revision: str | None,
    *,
    snapshot_modes: dict[str, str] | None = None,
    tree_entries: dict[str, tuple[str, str]] | None = None,
    config: GuardConfig | None = None,
) -> dict[str, str]:
    documents: dict[str, str] = {}
    if repo_root is None:
        return documents
    if paths:
        if revision is not None:
            entries = tree_entries
            if snapshot_modes is None and entries is None:
                entries = _tree_entries(repo_root, paths, revision)
                modes = {path: mode for path, (mode, _) in entries.items()}
                existing = sorted(entries)
            elif snapshot_modes is None:
                assert entries is not None
                modes = {path: mode for path, (mode, _) in entries.items()}
                existing = sorted(path for path in paths if path in entries)
            else:
                modes = snapshot_modes
                existing = sorted(path for path in paths if path in modes)
            if existing:
                documents = read_repository_files_batch(
                    repo_root,
                    existing,
                    revision=revision,
                    tree_entries=entries,
                    snapshot_modes=modes,
                )
        else:
            if snapshot_modes is None:
                modes = {}
                existing_set = existing_document_paths(
                    repo_root, paths, revision, snapshot_modes=modes
                )
            else:
                modes = snapshot_modes
                existing_set = {path for path in paths if path in modes}
            for path in sorted(existing_set):
                body = read_document(repo_root, path, revision, snapshot_modes=modes)
                if body is not None:
                    documents[path] = body
    if config is not None:
        validate_instruction_file(
            repo_root, config, revision=revision, loaded_documents=documents
        )
    return documents


def _rule_entries(topology: Mapping[str, Any], key: str) -> Collection[dict[str, Any]]:
    entries = topology.get(key, ())
    return (entries,) if isinstance(entries, dict) else entries


def scoped_topology_rules(
    topology: Mapping[str, Any], modules: Collection[str],
) -> dict[str, list[dict[str, Any]]]:
    return {
        key: [rule for rule in _rule_entries(topology, key) if rule_applies_to_modules(rule, modules)]
        for key in _SCOPED_RULE_KEYS
    }


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _strip_review_selectors(review: dict[str, Any]) -> None:
    for key in _REVIEW_SELECTOR_KEYS:
        review.pop(key, None)


def _config_digest_dict(config: GuardConfig) -> dict[str, Any]:
    """Serialize GuardConfig for contract digests without perturbing legacy unseparated configs."""
    payload = asdict(config)
    if payload.get("instruction_file") is None:
        payload.pop("instruction_file", None)
    return payload


def _root_config_projection(config: GuardConfig) -> dict[str, Any]:
    payload = _config_digest_dict(config)
    _strip_review_selectors(payload.get("review", {}))
    topology = payload.get("topology", {})
    topology.pop("modules", None)
    topology.update(scoped_topology_rules(topology, ()))
    return payload


@dataclass(frozen=True)
class BranchConfigDelta:
    root_diff: tuple[str, str] | None
    changed_modules: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]]
    changed_scoped_rules: dict[str, tuple[tuple[str, ...], tuple[str, ...]]]
    changed_review_selectors: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = field(
        default_factory=dict
    )


def branch_config_delta(
    base_config: GuardConfig, head_config: GuardConfig,
) -> BranchConfigDelta:
    base_root = _canonical_json(_root_config_projection(base_config))
    head_root = _canonical_json(_root_config_projection(head_config))
    root_diff = None if base_root == head_root else (base_root, head_root)

    base_modules = {m["path"]: m for m in base_config.topology.get("modules", ())}
    head_modules = {m["path"]: m for m in head_config.topology.get("modules", ())}
    changed_modules: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
    for path in sorted(base_modules.keys() | head_modules.keys()):
        base_decl = base_modules.get(path)
        head_decl = head_modules.get(path)
        if base_decl != head_decl:
            changed_modules[path] = (base_decl, head_decl)

    changed_scoped_rules: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for key in _SCOPED_RULE_KEYS:
        base_counts = Counter(
            _canonical_json(rule) for rule in _rule_entries(base_config.topology, key)
        )
        head_counts = Counter(
            _canonical_json(rule) for rule in _rule_entries(head_config.topology, key)
        )
        removed = tuple(sorted((base_counts - head_counts).elements()))
        added = tuple(sorted((head_counts - base_counts).elements()))
        if removed or added:
            changed_scoped_rules[key] = (removed, added)

    changed_review_selectors: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for key in sorted(_REVIEW_SELECTOR_KEYS):
        in_base = key in base_config.review
        in_head = key in head_config.review
        if not in_base and not in_head:
            continue
        base_val = base_config.review.get(key)
        head_val = head_config.review.get(key)
        if (
            isinstance(base_val, (list, tuple)) and isinstance(head_val, (list, tuple))
        ) or (
            key in _EMPTY_DEFAULT_LIST_REVIEW_SELECTORS
            and (not in_base or isinstance(base_val, (list, tuple)))
            and (not in_head or isinstance(head_val, (list, tuple)))
        ):
            base_counts = Counter(_canonical_json(item) for item in (base_val or ()))
            head_counts = Counter(_canonical_json(item) for item in (head_val or ()))
            removed = tuple(sorted((base_counts - head_counts).elements()))
            added = tuple(sorted((head_counts - base_counts).elements()))
            if removed or added:
                changed_review_selectors[key] = (removed, added)
        elif in_base != in_head or base_val != head_val:
            removed = (_canonical_json(base_val),) if in_base else ()
            added = (_canonical_json(head_val),) if in_head else ()
            changed_review_selectors[key] = (removed, added)

    return BranchConfigDelta(
        root_diff=root_diff,
        changed_modules=changed_modules,
        changed_scoped_rules=changed_scoped_rules,
        changed_review_selectors=changed_review_selectors,
    )


def branch_config_delta_equal(
    repo_root: Path, old_base: str, old_head: str, new_base: str, new_head: str,
) -> bool:
    try:
        old_base_cfg = load_config(repo_root, revision=old_base, allow_historical=True)
        old_head_cfg = load_config(repo_root, revision=old_head, allow_historical=True)
        new_base_cfg = load_config(repo_root, revision=new_base, allow_historical=True)
        new_head_cfg = load_config(repo_root, revision=new_head, allow_historical=True)
    except (OSError, RuntimeError, ValueError):
        return False
    return branch_config_delta(old_base_cfg, old_head_cfg) == branch_config_delta(
        new_base_cfg, new_head_cfg
    )


def _glob_matches_path(path: str, pattern: str) -> bool:
    norm_path = path.strip("/")
    norm_pattern = pattern.strip("/")
    if not norm_path or not norm_pattern:
        return False
    if not any(ch in norm_pattern for ch in "*?["):
        return norm_path == norm_pattern or norm_path.startswith(norm_pattern + "/")
    if fnmatchcase(norm_path, norm_pattern):
        return True
    path_parts = norm_path.split("/")
    pattern_parts = norm_pattern.split("/")
    failed: set[tuple[int, int]] = set()

    def _match(pi: int, qi: int) -> bool:
        if (pi, qi) in failed:
            return False
        start = (pi, qi)
        while pi < len(path_parts) and qi < len(pattern_parts):
            if pattern_parts[qi] == "**":
                while qi + 1 < len(pattern_parts) and pattern_parts[qi + 1] == "**":
                    qi += 1
                if qi == len(pattern_parts) - 1:
                    return True
                for skip in range(pi, len(path_parts) + 1):
                    if _match(skip, qi + 1):
                        return True
                failed.add(start)
                return False
            if not fnmatchcase(path_parts[pi], pattern_parts[qi]):
                failed.add(start)
                return False
            pi += 1
            qi += 1
        while qi < len(pattern_parts) and pattern_parts[qi] == "**":
            qi += 1
        if pi == len(path_parts) and qi == len(pattern_parts):
            return True
        failed.add(start)
        return False

    return _match(0, 0)


MAX_INVALIDATION_CAUSES = 5


def append_bounded_cause(causes: list[str], seen: set[str], path: str) -> bool:
    """Record a distinct non-empty invalidation cause up to MAX_INVALIDATION_CAUSES."""
    if path and path not in seen and len(causes) < MAX_INVALIDATION_CAUSES:
        seen.add(path)
        causes.append(path)
    return len(causes) >= MAX_INVALIDATION_CAUSES


@dataclass(frozen=True)
class TagMatchEvidence:
    """Structured evidence for one matching scope tag on a policy rule."""

    tag: str
    file_paths: tuple[str, ...] = ()
    module_paths: tuple[str, ...] = ()
    unrestricted: bool = False


@dataclass(frozen=True)
class RuleApplicabilityEvidence:
    """Structured evidence explaining why a policy rule applies to a reviewed scope."""

    direct_paths: tuple[str, ...] = ()
    tag_matches: tuple[TagMatchEvidence, ...] = ()


def _is_frontend_file_path(path: str) -> bool:
    posix = PurePosixPath(path)
    return posix.suffix.lower() in _FRONTEND_EXTENSIONS or any(
        part.lower() in _FRONTEND_PATH_PARTS for part in posix.parts
    )


def _is_frontend_module_path(module_path: str) -> bool:
    return any(
        part.lower() in _FRONTEND_PATH_PARTS
        for part in PurePosixPath(module_path).parts
    )


def _module_has_frontend_language(module_decl: Mapping[str, Any] | None) -> bool:
    if not module_decl:
        return False
    return any(
        isinstance(lang, str) and lang.strip().lower() in _FRONTEND_LANGUAGES
        for lang in module_decl.get("languages", ())
    )


def _is_skill_file_path(path: str) -> bool:
    return (
        any(marker in f"/{path}" for marker in PROMPT_SKILL_PATH_MARKERS)
        or path.startswith(_SKILL_PREFIXES)
        or PurePosixPath(path).name == "SKILL.md"
    )


def _iter_frontend_paths(
    reviewable: tuple[str, ...], sorted_touched: tuple[str, ...]
) -> Iterator[str]:
    for path in reviewable:
        if _is_frontend_file_path(path):
            yield path
    for module_path in sorted_touched:
        if _is_frontend_module_path(module_path):
            yield module_path


def _iter_frontend_language_modules(
    sorted_touched: tuple[str, ...],
    declared_modules: Mapping[str, Mapping[str, Any]],
) -> Iterator[str]:
    for module_path in sorted_touched:
        if _module_has_frontend_language(declared_modules.get(module_path)):
            yield module_path


def _match_scope_tag(
    tag: str,
    reviewable: tuple[str, ...],
    sorted_touched: tuple[str, ...],
    config: GuardConfig,
    *,
    include_evidence: bool,
    declared_modules: Mapping[str, Mapping[str, Any]] | None = None,
) -> TagMatchEvidence | None:
    """Single owner for matching one policy scope tag against reviewed files and touched modules."""
    rule_scope_globs = config.review.get("rule_scope_globs", {})
    if tag in rule_scope_globs:
        globs = rule_scope_globs[tag]
        matches = (
            path
            for path in (*reviewable, *sorted_touched)
            if any(_glob_matches_path(path, pattern) for pattern in globs)
        )
        if include_evidence:
            paths = tuple(dict.fromkeys(matches))
            return TagMatchEvidence(tag=tag, file_paths=paths) if paths else None
        return TagMatchEvidence(tag=tag) if next(matches, None) is not None else None
    if tag == "frontend":
        modules_by_path = (
            declared_modules
            if declared_modules is not None
            else {m["path"]: m for m in config.topology.get("modules", ())}
        )
        lang_modules = _iter_frontend_language_modules(sorted_touched, modules_by_path)
        fe_paths = _iter_frontend_paths(reviewable, sorted_touched)
        if include_evidence:
            paths = tuple(dict.fromkeys(fe_paths))
            modules = tuple(dict.fromkeys(lang_modules))
            return (
                TagMatchEvidence(tag=tag, file_paths=paths, module_paths=modules)
                if (paths or modules)
                else None
            )
        has_match = (
            next(lang_modules, None) is not None or next(fe_paths, None) is not None
        )
        return TagMatchEvidence(tag=tag) if has_match else None
    if tag == "skill":
        matches = (path for path in reviewable if _is_skill_file_path(path))
        if include_evidence:
            paths = tuple(dict.fromkeys(matches))
            return TagMatchEvidence(tag=tag, file_paths=paths) if paths else None
        return TagMatchEvidence(tag=tag) if next(matches, None) is not None else None
    return TagMatchEvidence(tag=tag, unrestricted=True)


def _evaluate_applicable_policy_rules(
    policy: Policy,
    scope: ReviewScope | None,
    config: GuardConfig,
    touched: Collection[str],
    *,
    repo_root: Path | None = None,
    revision: str | None = None,
    include_evidence: bool = False,
) -> tuple[tuple[Rule, RuleApplicabilityEvidence | None], ...]:
    """Single owner for policy rule applicability and optional structured trigger evidence."""
    if scope is None:
        return tuple((rule, RuleApplicabilityEvidence() if include_evidence else None) for rule in policy.rules)
    if scope.submodule_changes:
        ev = (
            RuleApplicabilityEvidence(direct_paths=tuple(sub.path for sub in scope.submodule_changes))
            if include_evidence
            else None
        )
        return tuple((rule, ev) for rule in policy.rules)
    changed = set(scope.changed_files)
    root_paths = root_contract_document_paths(config)
    eff_rev = revision or scope.head_sha
    if repo_root is not None and eff_rev:
        doc_paths = root_paths | {rule.details for rule in policy.rules}
        entries = _tree_entries(repo_root, doc_paths | changed, eff_rev)
        modes = {path: mode for path, (mode, _) in entries.items()}
        doc_symlinks = [path for path in doc_paths if modes.get(path) == "120000"]
        chains = (
            resolve_revision_symlinks(
                repo_root,
                doc_symlinks,
                revision=eff_rev,
                tree_entries=entries,
                snapshot_modes=modes,
            )
            if doc_symlinks
            else {}
        )
        changed_symlinks = [
            path
            for path in changed
            if path not in doc_paths and modes.get(path) == "120000"
        ]
        if changed_symlinks:
            chains.update(
                resolve_revision_symlinks(
                    repo_root,
                    changed_symlinks,
                    revision=eff_rev,
                    ignore_invalid=True,
                    tree_entries=entries,
                    snapshot_modes=modes,
                )
            )

        def _doc_aliases(path: str) -> set[str]:
            return set(chains.get(path, (path,)))

        changed_aliases = set(changed)
        for path in changed:
            if path in chains:
                changed_aliases.update(chains[path])
    else:
        def _doc_aliases(path: str) -> set[str]:
            return {path}

        changed_aliases = changed

    changed_root_docs = tuple(
        sorted(path for path in root_paths if _doc_aliases(path) & changed_aliases)
    )
    if changed_root_docs:
        ev = RuleApplicabilityEvidence(direct_paths=changed_root_docs) if include_evidence else None
        return tuple((rule, ev) for rule in policy.rules)

    sorted_touched = tuple(sorted(set(touched)))
    reviewable = scope.reviewable_files
    declared_modules = {m["path"]: m for m in config.topology.get("modules", ())}
    tag_cache: dict[str, TagMatchEvidence | None] = {}

    def _match_tag(tag: str) -> TagMatchEvidence | None:
        if tag not in tag_cache:
            tag_cache[tag] = _match_scope_tag(
                tag,
                reviewable,
                sorted_touched,
                config,
                include_evidence=include_evidence,
                declared_modules=declared_modules,
            )
        return tag_cache[tag]

    selected: list[tuple[Rule, RuleApplicabilityEvidence | None]] = []
    for rule in policy.rules:
        rule_doc_changed = bool(_doc_aliases(rule.details) & changed_aliases)
        if not include_evidence:
            if rule_doc_changed or any(_match_tag(tag) is not None for tag in rule.scope):
                selected.append((rule, None))
            continue
        direct_paths = (rule.details,) if (rule_doc_changed and rule.details) else ()
        tag_matches = tuple(
            tag_ev
            for tag in rule.scope
            if (tag_ev := _match_tag(tag)) is not None
        )
        if rule_doc_changed or tag_matches:
            selected.append((
                rule,
                RuleApplicabilityEvidence(
                    direct_paths=direct_paths,
                    tag_matches=tag_matches,
                ),
            ))
    return tuple(selected)


def applicable_policy_rule_evidence(
    policy: Policy,
    scope: ReviewScope | None,
    config: GuardConfig,
    touched: Collection[str],
    *,
    repo_root: Path | None = None,
    revision: str | None = None,
) -> tuple[tuple[Rule, RuleApplicabilityEvidence], ...]:
    """Return applicable manifest rules paired with structured trigger evidence."""
    return tuple(
        (rule, ev if ev is not None else RuleApplicabilityEvidence())
        for rule, ev in _evaluate_applicable_policy_rules(
            policy,
            scope,
            config,
            touched,
            repo_root=repo_root,
            revision=revision,
            include_evidence=True,
        )
    )


def applicable_policy_rules(
    policy: Policy,
    scope: ReviewScope | None,
    config: GuardConfig,
    touched: Collection[str],
    *,
    repo_root: Path | None = None,
    revision: str | None = None,
) -> tuple[Rule, ...]:
    """Filter manifest policy rules to those applicable to the reviewed scope (fail-closed)."""
    return tuple(
        rule
        for rule, _ in _evaluate_applicable_policy_rules(
            policy,
            scope,
            config,
            touched,
            repo_root=repo_root,
            revision=revision,
            include_evidence=False,
        )
    )


@dataclass(frozen=True)
class ReviewabilityPathChange:
    """Exact causes and details explaining why one existing branch file flipped reviewability."""

    added: bool
    causes: tuple[str, ...] = ()
    details: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewabilityChangeDiagnosis:
    """Per-path reviewability transitions computed by the scope owner."""

    changes: Mapping[str, ReviewabilityPathChange] = field(default_factory=dict)

    @property
    def has_changes(self) -> bool:
        return bool(self.changes)


def record_reviewability_invalidation(
    reviewability_changes: ReviewabilityChangeDiagnosis | None,
    causes: list[str],
    seen_causes: set[str],
    details: list[str],
    seen_details: set[str],
) -> None:
    """Record scope-owner reviewability transition causes and details."""
    if reviewability_changes is None or not reviewability_changes.changes:
        return
    for path in sorted(reviewability_changes.changes):
        change = reviewability_changes.changes[path]
        for cause in change.causes:
            append_bounded_cause(causes, seen_causes, cause)
        for detail in change.details:
            if detail and detail not in seen_details:
                seen_details.add(detail)
                details.append(detail)


def diagnose_applicable_rule_transition(
    rule: Rule,
    evidence: RuleApplicabilityEvidence,
    *,
    prior_config: GuardConfig,
    curr_config: GuardConfig,
    prior_scope: ReviewScope,
    curr_scope: ReviewScope,
    prior_touched: Collection[str] = (),
    curr_touched: Collection[str] = (),
    prior_module_files: Mapping[str, Collection[str]] | None = None,
    curr_module_files: Mapping[str, Collection[str]] | None = None,
    reviewability_changes: ReviewabilityChangeDiagnosis | None = None,
    added: bool,
    manifest_changed: bool,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Attribute a single rule entering or leaving the applicable set to exact paths/details."""
    if manifest_changed:
        return (), (f"applicable_rules_changed:{rule.id}",)

    causes: list[str] = []
    seen_causes: set[str] = set()
    details: list[str] = []
    seen_details: set[str] = set()

    def _add_cause(path: str) -> bool:
        return append_bounded_cause(causes, seen_causes, path)

    def _add_detail(tag: str) -> None:
        if tag and tag not in seen_details:
            seen_details.add(tag)
            details.append(tag)

    active_scope = curr_scope if added else prior_scope
    other_scope = prior_scope if added else curr_scope
    active_config = curr_config if added else prior_config
    other_config = prior_config if added else curr_config
    active_touched = set(curr_touched if added else prior_touched)
    other_touched = set(prior_touched if added else curr_touched)
    active_sorted_touched = tuple(sorted(active_touched))
    active_module_files = (curr_module_files if added else prior_module_files) or {}
    other_module_files = (prior_module_files if added else curr_module_files) or {}

    active_reviewable = set(active_scope.reviewable_files)
    other_reviewable = set(other_scope.reviewable_files)
    active_changed = set(active_scope.changed_files)
    other_changed = set(other_scope.changed_files)
    diff_reviewable = active_reviewable - other_reviewable
    diff_changed = active_changed - other_changed
    diff_touched = active_touched - other_touched
    has_reviewability_overlap = bool(diff_reviewable & other_changed)

    active_globs = active_config.review.get("rule_scope_globs", {})
    other_globs = other_config.review.get("rule_scope_globs", {})
    active_declared_modules = {m["path"]: m for m in active_config.topology.get("modules", ())}
    other_declared_modules = {m["path"]: m for m in other_config.topology.get("modules", ())}

    effective_selector_changed = False

    def _attribute_reviewable_path(path: str) -> bool:
        if path in diff_changed:
            _add_cause(path)
            return True
        if path in other_changed:
            change = (
                reviewability_changes.changes.get(path)
                if reviewability_changes is not None
                else None
            )
            if change is not None:
                for cause in change.causes:
                    _add_cause(cause)
                for detail in change.details:
                    _add_detail(detail)
                return bool(change.causes)
            _add_detail(
                "new_reviewable_files_in_prior_diff"
                if added
                else "removed_reviewable_files_in_curr_diff"
            )
            return False
        return False

    def _attribute_module_files(module_path: str) -> bool:
        mod_files = sorted(active_module_files.get(module_path, ()))
        if not mod_files:
            return False
        attributed = False
        for mod_file in mod_files:
            if mod_file in diff_reviewable and _attribute_reviewable_path(mod_file):
                attributed = True
                if len(causes) >= MAX_INVALIDATION_CAUSES and not has_reviewability_overlap:
                    break
        if not attributed:
            if active_declared_modules.get(module_path) != other_declared_modules.get(module_path):
                _add_cause(".guard/config.json")
            else:
                for mod_file in mod_files:
                    if _add_cause(mod_file):
                        break
            attributed = True
        return attributed

    if evidence.direct_paths:
        matched_direct = False
        for path in evidence.direct_paths:
            if path in diff_changed:
                matched_direct = True
                if _add_cause(path):
                    break
        if not matched_direct:
            for path in evidence.direct_paths:
                if _add_cause(path):
                    break

    fallback_paths: list[str] = []
    seen_fallback: set[str] = set()

    for tag_ev in evidence.tag_matches:
        tag = tag_ev.tag
        selector_changed = active_globs.get(tag) != other_globs.get(tag)
        tag_attributed = False

        if selector_changed:
            if tag_ev.unrestricted:
                ev_reviewable = active_scope.reviewable_files
                ev_touched = active_sorted_touched
                direct_ev_files: set[str] = set()
                direct_ev_modules: set[str] = set()
            else:
                direct_ev_files = {
                    path for path in tag_ev.file_paths if path in active_reviewable
                }
                ev_file_set = set(direct_ev_files)
                direct_ev_modules = set(tag_ev.module_paths) | {
                    path for path in tag_ev.file_paths if path in active_touched
                }
                ev_module_set = set(direct_ev_modules)
                for module_path in direct_ev_modules:
                    ev_file_set.update(active_module_files.get(module_path, ()))
                if ev_file_set:
                    for module_path, mod_files in active_module_files.items():
                        if ev_file_set.intersection(mod_files):
                            ev_module_set.add(module_path)
                ev_reviewable = tuple(sorted(ev_file_set))
                ev_touched = tuple(sorted(ev_module_set))

            other_match = _match_scope_tag(
                tag,
                ev_reviewable,
                ev_touched,
                other_config,
                include_evidence=False,
                declared_modules=other_declared_modules,
            )
            if other_match is None:
                effective_selector_changed = True
                _add_cause(".guard/config.json")
                tag_attributed = True
            else:
                if tag_ev.unrestricted:
                    existing_ev_files = tuple(
                        path for path in ev_reviewable if path not in diff_reviewable
                    )
                    existing_ev_modules = tuple(
                        module_path for module_path in ev_touched if module_path not in diff_touched
                    )
                else:
                    existing_direct_modules = {
                        module_path
                        for module_path in direct_ev_modules
                        if module_path not in diff_touched
                    }
                    existing_ev_file_set = {
                        path for path in direct_ev_files if path not in diff_reviewable
                    }
                    for module_path in existing_direct_modules:
                        active_files = active_module_files.get(module_path, ())
                        owned_files = (
                            set(active_files).intersection(
                                other_module_files.get(module_path, ())
                            )
                            if other_module_files
                            else active_files
                        )
                        existing_ev_file_set.update(
                            path for path in owned_files if path not in diff_reviewable
                        )
                    existing_ev_module_set = set(existing_direct_modules)
                    if existing_ev_file_set:
                        for module_path, mod_files in active_module_files.items():
                            other_files = (
                                other_module_files.get(module_path, ())
                                if other_module_files
                                else mod_files
                            )
                            if module_path not in diff_touched and existing_ev_file_set.intersection(
                                other_files
                            ):
                                existing_ev_module_set.add(module_path)
                    existing_ev_files = tuple(sorted(existing_ev_file_set))
                    existing_ev_modules = tuple(sorted(existing_ev_module_set))
                if (existing_ev_files or existing_ev_modules) and _match_scope_tag(
                    tag,
                    existing_ev_files,
                    existing_ev_modules,
                    other_config,
                    include_evidence=False,
                    declared_modules=other_declared_modules,
                ) is None:
                    effective_selector_changed = True
                    _add_cause(".guard/config.json")
                    tag_attributed = True

        if tag_ev.file_paths:
            for path in tag_ev.file_paths:
                if path in diff_reviewable:
                    if len(causes) >= MAX_INVALIDATION_CAUSES and path not in other_changed:
                        continue
                    if _attribute_reviewable_path(path):
                        tag_attributed = True
                elif path in diff_touched:
                    if _attribute_module_files(path):
                        tag_attributed = True
                if len(causes) >= MAX_INVALIDATION_CAUSES and not has_reviewability_overlap:
                    break
            if not tag_attributed:
                for path in tag_ev.file_paths:
                    if path in active_reviewable:
                        if append_bounded_cause(fallback_paths, seen_fallback, path):
                            break

        if tag_ev.module_paths:
            for module_path in tag_ev.module_paths:
                if module_path in diff_touched:
                    if _attribute_module_files(module_path):
                        tag_attributed = True
                if not _module_has_frontend_language(other_declared_modules.get(module_path)):
                    _add_cause(".guard/config.json")
                    tag_attributed = True
                if len(causes) >= MAX_INVALIDATION_CAUSES and not has_reviewability_overlap:
                    break

        if tag_ev.unrestricted and not tag_attributed:
            for path in sorted(diff_reviewable):
                if len(causes) >= MAX_INVALIDATION_CAUSES and path not in other_changed:
                    continue
                _attribute_reviewable_path(path)
                if len(causes) >= MAX_INVALIDATION_CAUSES and not has_reviewability_overlap:
                    break

    if effective_selector_changed:
        _add_detail("review_selector:rule_scope_globs")
    _add_detail(f"applicable_rules_changed:{rule.id}")

    if not causes:
        for path in fallback_paths:
            if _add_cause(path):
                break
    if not causes:
        _add_cause(curr_config.manifest_file)
    return tuple(causes), tuple(details)


@dataclass(frozen=True)
class SessionContractInvalidation:
    """Exact repository paths and structured causes invalidating warm session continuation."""

    causes: tuple[str, ...] = ()
    details: tuple[str, ...] = ()

    @property
    def invalidated(self) -> bool:
        return bool(self.causes or self.details)


def root_config_projection_diff_keys(
    prior_config: GuardConfig, curr_config: GuardConfig,
) -> tuple[str, ...]:
    """Return dotted root-config keys whose session projection changed."""
    prior_root = _root_config_projection(prior_config)
    curr_root = _root_config_projection(curr_config)
    changed: list[str] = []
    for key in sorted(prior_root.keys() | curr_root.keys()):
        prior_val = prior_root.get(key)
        curr_val = curr_root.get(key)
        if prior_val == curr_val:
            continue
        if (
            key in {"topology", "review"}
            and isinstance(prior_val, dict)
            and isinstance(curr_val, dict)
        ):
            for subkey in sorted(prior_val.keys() | curr_val.keys()):
                if prior_val.get(subkey) != curr_val.get(subkey):
                    changed.append(f"{key}.{subkey}")
        else:
            changed.append(key)
    return tuple(changed)


def _rule_structural_payload(rule: Rule) -> dict[str, Any]:
    payload = asdict(rule)
    payload.pop("detail_body", None)
    return payload


def diagnose_session_root_contract_invalidation(
    repo_root: Path,
    prior_scope: ReviewScope,
    prior_config: GuardConfig,
    prior_policy: Policy,
    prior_touched: Collection[str],
    scope: ReviewScope,
    config: GuardConfig,
    policy: Policy,
    touched: Collection[str],
    *,
    prior_module_files: Mapping[str, Collection[str]] | None = None,
    curr_module_files: Mapping[str, Collection[str]] | None = None,
    reviewability_changes: ReviewabilityChangeDiagnosis | None = None,
) -> SessionContractInvalidation:
    """Identify exact paths and structured causes behind a session_contract_digest mismatch."""
    causes: list[str] = []
    seen_causes: set[str] = set()
    details: list[str] = []
    seen_details: set[str] = set()

    def _add_cause(path: str) -> bool:
        return append_bounded_cause(causes, seen_causes, path)

    def _add_detail(tag: str) -> None:
        if tag and tag not in seen_details:
            seen_details.add(tag)
            details.append(tag)

    for key in root_config_projection_diff_keys(prior_config, config):
        _add_cause(".guard/config.json")
        _add_detail(f"root_config:{key}")

    record_reviewability_invalidation(
        reviewability_changes,
        causes,
        seen_causes,
        details,
        seen_details,
    )

    resolved_prior_module_files = prior_module_files
    if resolved_prior_module_files is None:
        computed_prior_files: dict[str, set[str]] = {}
        resolve_scope_modules(
            repo_root,
            prior_scope,
            prior_config,
            revision=prior_scope.head_sha,
            module_files=computed_prior_files,
        )
        resolved_prior_module_files = computed_prior_files

    resolved_curr_module_files = curr_module_files
    if resolved_curr_module_files is None:
        computed_curr_files: dict[str, set[str]] = {}
        resolve_scope_modules(
            repo_root,
            scope,
            config,
            revision=scope.head_sha,
            module_files=computed_curr_files,
        )
        resolved_curr_module_files = computed_curr_files

    prior_root_docs = _snapshot_document_bodies(
        repo_root,
        root_contract_document_paths(prior_config),
        prior_scope.head_sha,
        config=prior_config,
    )
    curr_root_docs = _snapshot_document_bodies(
        repo_root,
        root_contract_document_paths(config),
        scope.head_sha,
        config=config,
    )
    for path in sorted(prior_root_docs.keys() | curr_root_docs.keys()):
        if prior_root_docs.get(path) != curr_root_docs.get(path):
            _add_cause(path)
            _add_detail(f"root_doc:{path}")

    prior_rule_entries = applicable_policy_rule_evidence(
        prior_policy, prior_scope, prior_config, prior_touched,
        repo_root=repo_root, revision=prior_scope.head_sha,
    )
    curr_rule_entries = applicable_policy_rule_evidence(
        policy, scope, config, touched,
        repo_root=repo_root, revision=scope.head_sha,
    )
    prior_rules = tuple(rule for rule, _ in prior_rule_entries)
    curr_rules = tuple(rule for rule, _ in curr_rule_entries)
    if prior_policy.schema != policy.schema:
        _add_cause(config.manifest_file)
        _add_detail("applicable_rules_changed:manifest_schema")

    prior_by_id = {rule.id: (rule, ev) for rule, ev in prior_rule_entries}
    curr_by_id = {rule.id: (rule, ev) for rule, ev in curr_rule_entries}
    manifest_changed = (
        prior_config.manifest_file != config.manifest_file
        or prior_root_docs.get(config.manifest_file) != curr_root_docs.get(config.manifest_file)
    )
    for rule_id in sorted(prior_by_id.keys() | curr_by_id.keys()):
        prior_entry = prior_by_id.get(rule_id)
        curr_entry = curr_by_id.get(rule_id)
        if prior_entry is None or curr_entry is None:
            added = curr_entry is not None
            entry = curr_entry if added else prior_entry
            assert entry is not None
            rule_obj, rule_ev = entry
            trans_causes, trans_details = diagnose_applicable_rule_transition(
                rule_obj,
                rule_ev,
                prior_config=prior_config,
                curr_config=config,
                prior_scope=prior_scope,
                curr_scope=scope,
                prior_touched=prior_touched,
                curr_touched=touched,
                prior_module_files=resolved_prior_module_files,
                curr_module_files=resolved_curr_module_files,
                reviewability_changes=reviewability_changes,
                added=added,
                manifest_changed=manifest_changed,
            )
            for path in trans_causes:
                if _add_cause(path):
                    break
            for tag in trans_details:
                _add_detail(tag)
        elif _rule_structural_payload(prior_entry[0]) != _rule_structural_payload(curr_entry[0]):
            _add_detail(f"applicable_rules_changed:{rule_id}")
            _add_cause(config.manifest_file)

    if not details and [rule.id for rule in prior_rules] != [rule.id for rule in curr_rules]:
        _add_cause(config.manifest_file)
        _add_detail("applicable_rules_changed")

    if not causes and not details:
        return SessionContractInvalidation(
            causes=("contract_version_or_legacy",),
            details=("contract_version_or_legacy",),
        )
    return SessionContractInvalidation(
        causes=tuple(causes) if causes else ("contract_version_or_legacy",),
        details=tuple(details),
    )


def evaluate_session_config_invalidation(
    prior_base_config: GuardConfig,
    prior_config: GuardConfig,
    curr_base_config: GuardConfig,
    curr_config: GuardConfig,
    *,
    owned: set[str],
    touched: set[str],
    upstream: set[str],
    downstream: set[str],
    same_merge_base: bool,
) -> SessionContractInvalidation:
    """Return exact invalidation causes and details when config changes break warm continuation."""
    prior_delta = branch_config_delta(prior_base_config, prior_config)
    curr_delta = branch_config_delta(curr_base_config, curr_config)
    details: list[str] = []

    for key in sorted(
        prior_delta.changed_review_selectors.keys()
        | curr_delta.changed_review_selectors.keys()
    ):
        if prior_delta.changed_review_selectors.get(
            key
        ) != curr_delta.changed_review_selectors.get(key):
            details.append(f"review_selector:{key}")

    for module_path in sorted(
        (prior_delta.changed_modules.keys() | curr_delta.changed_modules.keys()) - owned
    ):
        if prior_delta.changed_modules.get(
            module_path
        ) != curr_delta.changed_modules.get(module_path):
            details.append(f"non_owned_module:{module_path}")

    outside_modules = {
        module["path"]
        for cfg in (prior_base_config, prior_config, curr_base_config, curr_config)
        for module in cfg.topology.get("modules", ())
        if module["path"] not in owned
    }

    def _is_owned_rule(rule: Mapping[str, Any]) -> bool:
        prefixes = rule.get("scope_prefixes", ())
        return (
            bool(prefixes)
            and not rule_applies_to_modules(rule, outside_modules)
            and all(
                rule_applies_to_modules({"scope_prefixes": (prefix,)}, owned)
                for prefix in prefixes
            )
        )

    def _non_owned_rule_delta(
        delta: BranchConfigDelta, key: str
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        removed, added = delta.changed_scoped_rules.get(key, ((), ()))
        return (
            tuple(raw for raw in removed if not _is_owned_rule(json.loads(raw))),
            tuple(raw for raw in added if not _is_owned_rule(json.loads(raw))),
        )

    for key in _SCOPED_RULE_KEYS:
        if _non_owned_rule_delta(prior_delta, key) != _non_owned_rule_delta(curr_delta, key):
            details.append(f"non_owned_rule:{key}")

    if not same_merge_base:
        prior_upstream_projection = _scoped_config_payload(
            prior_base_config,
            touched,
            upstream,
            downstream,
            include_touched_boundary_docs=False,
            include_module_roles=False,
            include_neighbour_roles=False,
        )
        curr_upstream_projection = _scoped_config_payload(
            curr_base_config,
            touched,
            upstream,
            downstream,
            include_touched_boundary_docs=False,
            include_module_roles=False,
            include_neighbour_roles=False,
        )
        if prior_upstream_projection != curr_upstream_projection:
            details.append("upstream_base_config")

    if not details:
        return SessionContractInvalidation()
    return SessionContractInvalidation(
        causes=(".guard/config.json",),
        details=tuple(details),
    )


def scoped_contract_document_paths(
    config: GuardConfig,
    scope: ReviewScope,
    touched: Collection[str],
    *,
    repo_root: Path | None = None,
    revision: str | None = None,
    snapshot_modes: dict[str, str] | None = None,
    tree_entries: dict[str, tuple[str, str]] | None = None,
    symlink_chains: Mapping[str, tuple[str, ...]] | None = None,
) -> set[str]:
    """Return document paths participating in the scoped review contract.

    Always includes the root contract documents (manifest and optional instruction files)
    and touched modules' scoped boundary documents.
    Global architecture blueprints (such as ``ARCHITECTURE.md``) are included
    only when modified by ``scope.changed_files`` (or via their symlink target
    when snapshot context is supplied), so concurrent upstream updates to global
    index docs do not invalidate receipts for unrelated branches.
    """
    declared_modules = {m["path"]: m for m in config.topology.get("modules", ())}
    eff_rev = revision or scope.head_sha
    changed = set(scope.changed_files)
    blueprint_paths = architecture_blueprint_paths(config)
    modes = snapshot_modes
    entries = tree_entries
    chains: Mapping[str, tuple[str, ...]]
    if symlink_chains is not None:
        chains = symlink_chains
    elif repo_root is not None and eff_rev:
        all_candidates = set(blueprint_paths)
        for module in touched:
            all_candidates.update(
                boundary_document_paths(declared_modules.get(module, {"path": module}))
            )
        if modes is None:
            fetched = _tree_entries(repo_root, all_candidates, eff_rev)
            if entries is not None:
                entries.update(fetched)
            else:
                entries = fetched
            modes = {path: mode for path, (mode, _) in fetched.items()}
        symlink_paths = [
            path
            for path in all_candidates
            if path not in changed and modes.get(path) == "120000"
        ]
        chains = (
            resolve_revision_symlinks(
                repo_root,
                symlink_paths,
                revision=eff_rev,
                tree_entries=entries,
                snapshot_modes=modes,
            )
            if symlink_paths
            else {}
        )
    else:
        chains = {}

    paths: set[str] = root_contract_document_paths(config)
    for module in touched:
        inline_docs, _ = scoped_boundary_document_paths(
            declared_modules.get(module, {"path": module}),
            scope.changed_files,
            symlink_chains=chains,
        )
        paths.update(inline_docs)
    for path in blueprint_paths:
        if path in changed or (path in chains and set(chains[path]) & changed):
            paths.add(path)
    return paths


def _scoped_config_payload(
    config: GuardConfig,
    touched: set[str],
    upstream: set[str],
    downstream: set[str],
    *,
    include_touched_boundary_docs: bool = True,
    include_module_roles: bool = True,
    include_neighbour_roles: bool = True,
    scope: ReviewScope | None = None,
    effective_blueprints: Collection[str] = (),
    branch_delta: BranchConfigDelta | None = None,
) -> dict[str, Any]:
    """Keep the reviewed module contract while dropping unrelated module declarations."""
    payload = _config_digest_dict(config)
    review = payload.setdefault("review", {})
    _strip_review_selectors(review)
    if scope is not None:
        review["effective_reviewable_files"] = sorted(scope.reviewable_files)
        review["effective_blueprints"] = sorted(effective_blueprints)
        if branch_delta is not None and branch_delta.changed_review_selectors:
            review["branch_changed_review"] = {
                key: {"removed": list(removed), "added": list(added)}
                for key, (removed, added) in sorted(
                    branch_delta.changed_review_selectors.items()
                )
            }
    topology = payload.get("topology", {})
    modules = topology.pop("modules", [])
    declared_modules = {module["path"]: module for module in modules}

    rule_modules = (
        touched | branch_delta.changed_modules.keys()
        if branch_delta is not None
        else touched
    )
    topology.update(scoped_topology_rules(topology, rule_modules))
    if branch_delta is not None and branch_delta.changed_scoped_rules:
        topology["branch_changed_rules"] = {
            key: {"removed": list(removed), "added": list(added)}
            for key, (removed, added) in sorted(branch_delta.changed_scoped_rules.items())
        }

    def neighbour_projection(module_path: str) -> dict[str, Any]:
        declared = declared_modules.get(module_path)
        if declared is None:
            return {"path": module_path, "missing": True}
        projection = {
            "path": module_path,
            "layer": declared.get("layer"),
            "dependencies": sorted(
                dep for dep in declared.get("dependencies", ()) if dep in touched
            ),
            "retired": declared.get("retired", False),
        }
        if include_module_roles and include_neighbour_roles:
            projection["role"] = declared.get("role")
        return projection

    touched_modules = [dict(declared_modules.get(module, {"path": module})) for module in sorted(touched)]
    if not include_touched_boundary_docs:
        for module in touched_modules:
            module.pop("boundary_docs", None)
    if not include_module_roles:
        for module in touched_modules:
            module.pop("role", None)
    modules_payload: dict[str, Any] = {
        "touched": touched_modules,
        "upstream": [neighbour_projection(module) for module in sorted(upstream)],
        "downstream": [neighbour_projection(module) for module in sorted(downstream)],
    }
    if branch_delta is not None:
        branch_changed: list[dict[str, Any]] = []
        for module_path in sorted(branch_delta.changed_modules):
            if module_path in touched:
                continue
            _, head_decl = branch_delta.changed_modules[module_path]
            if head_decl is None:
                branch_changed.append({"path": module_path, "removed": True})
            else:
                entry = dict(head_decl)
                if not include_touched_boundary_docs:
                    entry.pop("boundary_docs", None)
                if not include_module_roles:
                    entry.pop("role", None)
                branch_changed.append(entry)
        if branch_changed:
            modules_payload["branch_changed"] = branch_changed
    topology["modules"] = modules_payload
    return payload


def _scoped_contract_payload(
    repo_root: Path, config: GuardConfig, scope: ReviewScope, revision: str | None
) -> tuple[dict[str, str], dict[str, Any], set[str]]:
    eff_rev = revision or scope.head_sha
    modes: dict[str, str] = {}
    entries: dict[str, tuple[str, str]] = {}
    chains: dict[str, tuple[str, ...]] = {}
    touched, upstream, downstream = resolve_scope_modules(
        repo_root,
        scope,
        config,
        revision=eff_rev,
        snapshot_modes=modes,
        tree_entries=entries,
        symlink_chains=chains,
    )
    paths = scoped_contract_document_paths(
        config,
        scope,
        touched,
        repo_root=repo_root,
        revision=eff_rev,
        snapshot_modes=modes,
        tree_entries=entries,
        symlink_chains=chains,
    )
    documents = _snapshot_document_bodies(
        repo_root,
        paths,
        eff_rev,
        snapshot_modes=modes,
        tree_entries=entries,
        config=config,
    )
    branch_delta: BranchConfigDelta | None = None
    if ".guard/config.json" in scope.changed_files:
        if scope.merge_base == eff_rev:
            return documents, _config_digest_dict(config), touched
        try:
            base_config = load_config(
                repo_root, revision=scope.merge_base, allow_historical=True
            )
        except (OSError, RuntimeError, ValueError):
            return documents, _config_digest_dict(config), touched
        branch_delta = branch_config_delta(base_config, config)
    effective_blueprints = effective_task_blueprint_paths(
        repo_root, scope, config, revision=eff_rev
    )
    return (
        documents,
        _scoped_config_payload(
            config,
            touched,
            upstream,
            downstream,
            include_neighbour_roles=False,
            scope=scope,
            effective_blueprints=effective_blueprints,
            branch_delta=branch_delta,
        ),
        touched,
    )


def _hash_contract(
    policy: Policy,
    config_payload: dict[str, Any],
    documents: dict[str, str],
    *,
    include_rule_checker: bool,
    include_rule_detail_body: bool = True,
    rules: Collection[Rule] | None = None,
) -> str:
    selected_rules = policy.rules if rules is None else rules
    rule_payloads = [asdict(rule) for rule in selected_rules]
    if not include_rule_checker:
        # The existing receipt payload never included the checker field.
        for rule in rule_payloads:
            del rule["checker"]
    if not include_rule_detail_body:
        for rule in rule_payloads:
            del rule["detail_body"]
    payload = {
        "contract_version": REVIEW_CONTRACT_VERSION,
        "documents": documents,
        "config": config_payload,
        "policy": {
            "manifest_schema": policy.schema,
            "rules": rule_payloads,
        },
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_review_contract_digest(
    policy: Policy,
    config: GuardConfig,
    *,
    repo_root: Path | None = None,
    revision: str | None = None,
    scope: ReviewScope | None = None,
) -> str:
    """Hash the review contract version and the applicable repository contract.

    With a review scope, the configuration, policy rules and document contract are limited to
    the touched modules, branch-authored config deltas and one-hop dependency neighbours so
    unrelated changes cannot invalidate it.
    """
    if repo_root is not None and scope is not None:
        documents, config_payload, touched = _scoped_contract_payload(
            repo_root, config, scope, revision
        )
        rules = applicable_policy_rules(
            policy, scope, config, touched,
            repo_root=repo_root, revision=revision or scope.head_sha,
        )
    else:
        documents = _snapshot_document_bodies(
            repo_root,
            contract_document_paths(config),
            revision,
            config=config,
        )
        config_payload = _config_digest_dict(config)
        rules = policy.rules
    return _hash_contract(
        policy, config_payload, documents,
        include_rule_checker=False,
        include_rule_detail_body=True,
        rules=rules,
    )


def compute_session_contract_digest(
    policy: Policy,
    config: GuardConfig,
    *,
    repo_root: Path | None = None,
    revision: str | None = None,
    scope: ReviewScope | None = None,
) -> str:
    """Hash the review contract version and root contract for provider session continuation."""
    config_payload = _root_config_projection(config)
    eff_rev = revision or (scope.head_sha if scope is not None else None)
    documents = _snapshot_document_bodies(
        repo_root,
        root_contract_document_paths(config),
        eff_rev,
        config=config,
    )
    if scope is not None:
        if repo_root is not None:
            touched, _, _ = resolve_scope_modules(
                repo_root, scope, config, revision=eff_rev
            )
        else:
            touched = set()
        rules = applicable_policy_rules(
            policy, scope, config, touched,
            repo_root=repo_root, revision=eff_rev,
        )
    else:
        rules = policy.rules
    return _hash_contract(
        policy, config_payload, documents,
        include_rule_checker=True,
        include_rule_detail_body=False,
        rules=rules,
    )


def contract_digest_matches(
    stored_digest: str,
    policy: Policy,
    config: GuardConfig,
    *,
    repo_root: Path | None = None,
    revision: str | None = None,
    scope: ReviewScope | None = None,
) -> bool:
    """Return whether persisted session evidence belongs to the current contract."""
    return bool(stored_digest) and stored_digest == compute_review_contract_digest(
        policy, config, repo_root=repo_root, revision=revision, scope=scope
    )


@dataclass(frozen=True)
class ReviewResult:
    verdict: str
    summary: str
    blocking_findings: tuple[BlockingFinding, ...]
    provider: str
    patch_digest: str
    head_sha: str
    merge_base: str
    mode: str = "full"
    session_id: str = ""
    log_path: str = ""


@dataclass(frozen=True)
class ReviewSessionState:
    worktree_path: str
    branch: str
    merge_base: str
    provider: str
    session_id: str
    last_head_sha: str
    last_patch_digest: str
    last_verdict: str
    last_summary: str
    last_blocking_findings: tuple[BlockingFinding, ...]
    last_submodule_shas: dict[str, str]
    contract_digest: str = ""
    round_count: int = 1
    updated_at: str = ""
    initial_head_sha: str = ""
    task_blueprint_anchors: dict[str, tuple[str, ...]] = field(default_factory=dict)
    session_contract_digest: str = ""
    last_context_head_sha: str = ""
    last_context_merge_base: str = ""
    codex_home_key: str = ""

    @property
    def context_head_sha(self) -> str:
        """Last commit whose prompt context was actually delivered to the reviewer."""
        return self.last_context_head_sha or self.last_head_sha

    @property
    def context_merge_base(self) -> str:
        """Merge base paired with ``context_head_sha``."""
        return self.last_context_merge_base or self.merge_base


def worktree_session_key(worktree_path: Path, branch: str) -> str:
    resolved_root = str(worktree_path.resolve())
    eff_branch = branch or "HEAD"
    return hashlib.sha256(f"{resolved_root}:{eff_branch}".encode("utf-8")).hexdigest()[
        :16
    ]


def load_valid_receipt(common_dir: Path, patch_digest: str) -> dict[str, Any] | None:
    path = common_dir / "the-guard-receipts" / f"{patch_digest}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        isinstance(payload, dict)
        and payload.get("schema") == RECEIPT_SCHEMA
        and payload.get("patch_digest") == patch_digest
        and payload.get("verdict") == "GO"
    ):
        return payload
    return None


def active_guard_runtime() -> dict[str, str]:
    """Collect best-effort provenance for the package running this review code."""
    module_path = Path(__file__)
    with suppress(OSError, RuntimeError):
        module_path = module_path.resolve()
    package_dir = module_path.parents[1]
    tree_digest = ""
    with suppress(OSError):
        tree_digest = compute_package_tree_digest(package_dir)

    sha = ""
    with suppress(OSError):
        sha = _installed_vcs_commit(package_dir) or ""
    if not sha:
        with suppress(OSError):
            checkout = package_dir.parent.parent
            if (checkout / ".git").exists():
                sha = (git_stdout(checkout, [
                    "git", "-c", "core.fsmonitor=false", "rev-parse", "--short", "HEAD",
                ]) or "").strip()
    if not sha and tree_digest:
        with suppress(OSError, RuntimeError, ValueError):
            status = load_auto_update_status() or {}
            for origin in ("installed", "source"):
                candidate = status.get(f"{origin}_sha")
                if status.get(f"{origin}_tree_digest") == tree_digest and isinstance(candidate, str):
                    sha = candidate.strip()
                    if sha:
                        break
    return {
        "guard_package_dir": str(package_dir),
        "guard_tree_digest": tree_digest,
        "guard_sha": sha,
    }


def receipt_payload(
    result: ReviewResult, *, contract_digest: str,
    task_blueprint_anchors: Mapping[str, tuple[str, ...]],
) -> dict[str, Any]:
    return {
        "schema": RECEIPT_SCHEMA,
        "verdict": result.verdict,
        "summary": result.summary,
        "provider": result.provider,
        "patch_digest": result.patch_digest,
        "head_sha": result.head_sha,
        "merge_base": result.merge_base,
        "mode": result.mode,
        "session_id": result.session_id,
        "log_path": result.log_path,
        "contract_digest": contract_digest,
        "review_contract_version": REVIEW_CONTRACT_VERSION,
        "task_blueprint_anchors": dict(task_blueprint_anchors),
        "reviewed_at": datetime.now(UTC).isoformat(),
        **active_guard_runtime(),
    }


def save_receipt(
    common_dir: Path, result: ReviewResult, *, contract_digest: str,
    task_blueprint_anchors: Mapping[str, tuple[str, ...]],
) -> Path:
    path = common_dir / "the-guard-receipts" / f"{result.patch_digest}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = receipt_payload(
        result, contract_digest=contract_digest, task_blueprint_anchors=task_blueprint_anchors,
    )
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    _prune_directory_files(path.parent, "*.json", MAX_RETAINED_RECEIPTS)
    return path


def load_review_session(
    common_dir: Path, worktree_path: Path, branch: str
) -> ReviewSessionState | None:
    key = worktree_session_key(worktree_path, branch)
    return _read_review_session(common_dir / "the-guard-sessions" / f"{key}.json")


def list_review_sessions(common_dir: Path) -> list[ReviewSessionState]:
    """Return retained session records, most recently updated first."""
    sessions = (
        _read_review_session(path)
        for path in (common_dir / "the-guard-sessions").glob("*.json")
    )
    return sorted(
        (state for state in sessions if state is not None),
        key=lambda state: (state.updated_at, state.worktree_path, state.branch),
        reverse=True,
    )


def _read_review_session(path: Path) -> ReviewSessionState | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != SESSION_SCHEMA:
        return None
    worktree_path, branch = raw.get("worktree_path"), raw.get("branch")
    if (
        not isinstance(worktree_path, str) or not worktree_path
        or not isinstance(branch, str) or not branch
        or raw.get("last_verdict") not in ("GO", "NO-GO")
        or not all(isinstance(raw.get(key), str) and raw[key]
                   for key in ("merge_base", "last_head_sha", "last_patch_digest"))
    ):
        return None
    raw_findings = raw.get("last_blocking_findings") or []
    if not isinstance(raw_findings, list):
        return None
    try:
        if path.stem != worktree_session_key(Path(worktree_path), branch):
            return None
        round_count = int(raw.get("round_count") or 1)
        updated_at = ""
        if raw.get("updated_at"):
            timestamp = datetime.fromisoformat(raw["updated_at"])
            updated_at = (timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
        findings = tuple(
            BlockingFinding(
                rule_id=str(item.get("rule_id") or "guard.architecture-simplicity"),
                file=str(item.get("file") or "<unknown>"),
                line=int(item.get("line") or 1),
                issue=str(item.get("issue") or ""),
                required_fix=str(item.get("required_fix") or ""),
                finding_origin=str(item.get("finding_origin") or "initial_full_scope"),
            )
            for item in raw_findings
            if isinstance(item, dict)
        )
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return None

    def string_map(key: str) -> dict[str, str]:
        value = raw.get(key)
        if not isinstance(value, dict):
            return {}
        return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}

    raw_codex_home_key = raw.get("codex_home_key")
    codex_home_key = (
        raw_codex_home_key if is_valid_codex_home_key(raw_codex_home_key) else ""
    )

    return ReviewSessionState(
        worktree_path=worktree_path,
        branch=branch,
        merge_base=str(raw.get("merge_base") or ""),
        provider=str(raw.get("provider") or ""),
        session_id=str(raw.get("session_id") or ""),
        last_head_sha=str(raw.get("last_head_sha") or ""),
        last_patch_digest=str(raw.get("last_patch_digest") or ""),
        last_verdict=str(raw.get("last_verdict") or ""),
        last_summary=str(raw.get("last_summary") or ""),
        last_blocking_findings=findings,
        last_submodule_shas=string_map("last_submodule_shas"),
        contract_digest=str(raw.get("contract_digest") or ""),
        round_count=round_count,
        updated_at=updated_at,
        initial_head_sha=str(raw.get("initial_head_sha") or raw.get("last_head_sha") or ""),
        task_blueprint_anchors=normalize_task_blueprint_anchors(raw.get("task_blueprint_anchors")),
        session_contract_digest=str(raw.get("session_contract_digest") or ""),
        last_context_head_sha=str(raw.get("last_context_head_sha") or raw.get("last_head_sha") or ""),
        last_context_merge_base=str(raw.get("last_context_merge_base") or raw.get("merge_base") or ""),
        codex_home_key=codex_home_key,
    )


def _prune_directory_files(
    directory: Path, pattern: str, max_keep: int, *, keep: Path | None = None
) -> None:
    if keep is not None:
        max_keep -= 1
    try:
        files = sorted(
            (path for path in directory.glob(pattern) if path != keep),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for old_file in files[max_keep:]:
            old_file.unlink(missing_ok=True)
    except OSError:
        pass


def _prune_orphaned_review_sessions(sessions_dir: Path, keep: Path) -> None:
    for session_path in sessions_dir.glob("*.json"):
        if session_path == keep:
            continue
        try:
            raw = json.loads(session_path.read_text(encoding="utf-8"))
            worktree_path = raw.get("worktree_path") if isinstance(raw, dict) else None
            if not isinstance(worktree_path, str):
                continue
            worktree = Path(worktree_path)
            if worktree.is_absolute() and worktree.parent.is_dir() and not worktree.exists():
                session_path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            _LOGGER.warning("Could not inspect or prune review session %s: %s", session_path, exc)


def save_review_session(common_dir: Path, state: ReviewSessionState) -> Path:
    sessions_dir = common_dir / "the-guard-sessions"
    key = worktree_session_key(Path(state.worktree_path), state.branch)
    path = sessions_dir / f"{key}.json"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": SESSION_SCHEMA,
        "worktree_path": state.worktree_path,
        "branch": state.branch,
        "merge_base": state.merge_base,
        "provider": state.provider,
        "session_id": state.session_id,
        "last_head_sha": state.last_head_sha,
        "last_context_head_sha": state.context_head_sha,
        "last_context_merge_base": state.context_merge_base,
        "initial_head_sha": state.initial_head_sha,
        "task_blueprint_anchors": state.task_blueprint_anchors,
        "last_patch_digest": state.last_patch_digest,
        "last_verdict": state.last_verdict,
        "last_summary": state.last_summary,
        "last_blocking_findings": [asdict(f) for f in state.last_blocking_findings],
        "last_submodule_shas": dict(state.last_submodule_shas),
        "contract_digest": state.contract_digest,
        "session_contract_digest": state.session_contract_digest,
        "codex_home_key": (
            state.codex_home_key if is_valid_codex_home_key(state.codex_home_key) else ""
        ),
        "round_count": state.round_count,
        "updated_at": state.updated_at or datetime.now(UTC).isoformat(),
    }
    try:
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        _prune_orphaned_review_sessions(sessions_dir, keep=path)
        _prune_directory_files(sessions_dir, "*.json", MAX_RETAINED_SESSIONS, keep=path)
    except OSError:
        pass
    return path


def review_logs_dir(common_dir: Path, env: dict[str, str] | None = None) -> Path:
    eff_env = dict(os.environ if env is None else env)
    override = eff_env.get("THE_GUARD_REVIEW_LOG_DIR", "").strip()
    if override:
        return Path(override)
    return common_dir / "the-guard-logs"


def _atomic_write_text(path: Path, text: str) -> None:
    fd, tmp_str = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    tmp_path = Path(tmp_str)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with handle:
            handle.write(text)
        os.replace(tmp_path, path)
    finally:
        if fd != -1:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)


class ReviewRunLogger:
    """Streams real-time reviewer CLI events and metadata to a bounded fixed log directory."""

    def __init__(
        self,
        common_dir: Path,
        *,
        worktree_path: Path,
        branch: str,
        provider: str,
        mode: str,
        merge_base: str,
        head_sha: str,
        patch_digest: str,
        reviewable_file_count: int,
        prompt: str,
        resume_session_id: str | None = None,
        prev_head_sha: str | None = None,
        reviewer_note: str = "",
        full_review_reason: str = "",
        model: str = "",
        effort: str = "",
        contract_change_causes: tuple[str, ...] = (),
        contract_change_details: tuple[str, ...] = (),
        env: dict[str, str] | None = None,
        update_latest: bool = True,
        run_tag: str = "",
    ) -> None:
        self.worktree = str(worktree_path.resolve())
        self.branch = branch
        self.worktree_key = worktree_session_key(worktree_path, branch)
        self.provider = provider
        self.mode = mode
        self.merge_base = merge_base
        self.head_sha = head_sha
        self.patch_digest = patch_digest
        self.reviewable_file_count = reviewable_file_count
        self.resume_session_id = resume_session_id or ""
        self.prev_head_sha = prev_head_sha or ""
        self.reviewer_note = reviewer_note.strip()
        self.full_review_reason = full_review_reason
        self.model = model
        self.effort = effort
        self.prompt_bytes = len(prompt.encode("utf-8"))
        self.contract_change_causes = contract_change_causes
        self.contract_change_details = contract_change_details
        self.update_latest = update_latest
        self.started_at = datetime.now(UTC).isoformat()
        self._start_mono = time.monotonic()

        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        clean_tag = re.sub(r"[^A-Za-z0-9_-]+", "", run_tag.strip())
        unique = uuid.uuid4().hex[:6]
        suffix = f"{clean_tag}-{unique}" if clean_tag else unique
        self.run_id = (
            f"{ts}-{os.getpid()}-{head_sha[:10]}-{patch_digest[:8]}-{provider}-{mode}-{suffix}"
        )
        self.log_dir = review_logs_dir(common_dir, env)
        self.prompt_path = self.log_dir / f"{self.run_id}.prompt.md"
        self.events_path = self.log_dir / f"{self.run_id}.events.jsonl"
        self.meta_path = self.log_dir / f"{self.run_id}.meta.json"
        self.event_count = 0
        self._stdout_line_buf = ""
        self._events_fp: IO[str] | None = None

        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self.prompt_path.write_text(prompt, encoding="utf-8")
            self._events_fp = self.events_path.open("a", encoding="utf-8")
            self._write_meta(status="running")
        except OSError:
            self._events_fp = None

    @staticmethod
    def _is_high_frequency_delta_line(line: str) -> bool:
        s = line.strip()
        if not s.startswith("{"):
            return False
        return (
            '"subtype":"thinking_tokens"' in s
            or '"subtype": "thinking_tokens"' in s
            or '"type":"stream_event"' in s
            or '"type": "stream_event"' in s
        )

    def append_stream_chunk(self, stream_name: str, text: str) -> None:
        if self._events_fp is None or not text:
            return
        try:
            if stream_name == "stdout":
                self._stdout_line_buf += text
                while "\n" in self._stdout_line_buf:
                    line, self._stdout_line_buf = self._stdout_line_buf.split("\n", 1)
                    if not self._is_high_frequency_delta_line(line):
                        self._events_fp.write(line + "\n")
            else:
                for line in text.splitlines(keepends=True):
                    self._events_fp.write(
                        json.dumps(
                            {"stream": "stderr", "text": line.rstrip("\r\n")},
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
            self._events_fp.flush()
        except OSError:
            pass

    def finish(
        self,
        *,
        status: str,
        session_id: str = "",
        event_count: int = 0,
        verdict: str = "",
        summary: str = "",
        blocking_findings: tuple[BlockingFinding, ...] = (),
        error: str = "",
    ) -> Path:
        if self._events_fp is not None:
            try:
                if (
                    self._stdout_line_buf.strip()
                    and not self._is_high_frequency_delta_line(self._stdout_line_buf)
                ):
                    self._events_fp.write(self._stdout_line_buf.rstrip("\r\n") + "\n")
                self._stdout_line_buf = ""
                self._events_fp.flush()
                self._events_fp.close()
            except OSError:
                pass
            self._events_fp = None
        meta = self._write_meta(
            status=status,
            session_id=session_id,
            event_count=event_count or self.event_count,
            verdict=verdict,
            summary=summary,
            blocking_findings=blocking_findings,
            error=error,
        )
        try:
            with _LOG_INDEX_LOCK:
                index_path = self.log_dir / "index.jsonl"
                with index_path.with_suffix(".lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    with suppress(FileNotFoundError):
                        if index_path.stat().st_size >= MAX_INDEX_LOG_BYTES:
                            os.replace(index_path, index_path.with_name("index.jsonl.1"))
                    with index_path.open("a", encoding="utf-8") as fp:
                        fp.write(json.dumps(meta, ensure_ascii=False) + "\n")
                    self._prune_old_runs()
        except OSError:
            pass
        return self.events_path

    def _prune_old_runs(self) -> None:
        meta_files = sorted(
            (
                (p.stat().st_mtime, p)
                for p in self.log_dir.glob("*.meta.json")
                if not p.name.startswith("latest")
            ),
            reverse=True,
        )
        newest_mtime = meta_files[0][0] if meta_files else 0.0
        protected = {path for _, path in meta_files[:MIN_RETAINED_RECENT_RUNS]}
        worktree_counts: dict[str, int] = {}
        for mtime, meta_file in meta_files:
            if newest_mtime - mtime > MAX_RETAINED_WORKTREE_LOG_AGE_SECONDS:
                break
            prefix = meta_file.name.removesuffix(".meta.json")
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                worktree = (
                    str(meta.get("worktree") or prefix)
                    if isinstance(meta, dict)
                    else prefix
                )
            except (OSError, ValueError):
                worktree = prefix
            count = worktree_counts.get(worktree, 0)
            worktree_path = Path(worktree)
            worktree_active = not worktree_path.is_absolute() or worktree_path.is_dir()
            if worktree_active and count < MAX_RETAINED_LOGS_PER_WORKTREE:
                protected.add(meta_file)
            worktree_counts[worktree] = count + 1
        # Both retention floors take precedence over the global target.
        spare_slots = max(0, MAX_RETAINED_RUN_LOGS - len(protected))
        unprotected = [path for _, path in meta_files if path not in protected]
        for old_meta in unprotected[spare_slots:]:
            prefix = old_meta.name[: -len(".meta.json")]
            for suffix in (".meta.json", ".prompt.md", ".events.jsonl"):
                (self.log_dir / f"{prefix}{suffix}").unlink(missing_ok=True)

        for latest in self.log_dir.glob("latest-*.json"):
            try:
                meta = json.loads(latest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict):
                worktree_path = Path(str(meta.get("worktree") or ""))
                if worktree_path.is_absolute() and not worktree_path.is_dir():
                    latest.unlink(missing_ok=True)

    def _write_meta(
        self,
        *,
        status: str,
        session_id: str = "",
        event_count: int = 0,
        verdict: str = "",
        summary: str = "",
        blocking_findings: tuple[BlockingFinding, ...] = (),
        error: str = "",
    ) -> dict[str, Any]:
        duration = round(time.monotonic() - self._start_mono, 2)
        payload: dict[str, Any] = {
            "schema": LOG_META_SCHEMA,
            "run_id": self.run_id,
            "status": status,
            "started_at": self.started_at,
            "updated_at": datetime.now(UTC).isoformat(),
            "duration_seconds": duration,
            "worktree": self.worktree,
            "branch": self.branch,
            "provider": self.provider,
            "mode": self.mode,
            "full_review_reason": self.full_review_reason,
            "resume_session_id": self.resume_session_id,
            "session_id": session_id,
            "merge_base": self.merge_base,
            "prev_head_sha": self.prev_head_sha,
            "head_sha": self.head_sha,
            "patch_digest": self.patch_digest,
            "reviewable_file_count": self.reviewable_file_count,
            "prompt_bytes": self.prompt_bytes,
            "reviewer_note": self.reviewer_note,
            "event_count": event_count,
            "verdict": verdict,
            "summary": summary,
            "blocking_findings": [asdict(f) for f in blocking_findings],
            "error": error,
            "prompt_file": str(self.prompt_path),
            "events_file": str(self.events_path),
            "meta_file": str(self.meta_path),
        }
        if self.model:
            payload["model"] = self.model
        if self.effort:
            payload["effort"] = self.effort
        if self.contract_change_causes:
            payload["contract_change_causes"] = list(self.contract_change_causes)
        if self.contract_change_details:
            payload["contract_change_details"] = list(self.contract_change_details)
        try:
            serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
            _atomic_write_text(self.meta_path, serialized)
            if self.update_latest:
                _atomic_write_text(
                    self.log_dir / f"latest-{self.worktree_key}.json", serialized
                )
                _atomic_write_text(self.log_dir / "latest.json", serialized)
        except OSError:
            pass
        return payload
