"""Architecture document inventory and snapshot reads shared by review consumers."""

from __future__ import annotations

import difflib
import os
import posixpath
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

from ..config import GuardConfig, repository_path, root_contract_document_paths
from ..git_helpers import (
    BaseFileReader,
    git_stdout,
    git_stdout_bytes,
    read_repository_file,
    resolve_revision_symlinks,
    tree_entries_map,
)
from ..topology.imports import owner_module
from .contract import CODE_EXTENSIONS, ReviewScope

MAX_TASK_DESIGN_DOCS = 4
_TASK_DESIGN_REFERENCE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])[A-Za-z0-9_./-]+\.md(?![\w/-]|\.[\w.])"
)


def architecture_document_paths(config: GuardConfig) -> set[str]:
    return root_contract_document_paths(config) | {
        "ARCHITECTURE.md",
        "docs/architecture.md",
        *config.topology.get("architecture_docs", []),
    }


def architecture_blueprint_paths(config: GuardConfig) -> set[str]:
    return architecture_document_paths(config) - root_contract_document_paths(config)


_SUBPACKAGE_DOC_NAMES = frozenset({"AGENTS.md", "CLAUDE.md", "README.md"})


def boundary_document_paths(module: dict) -> set[str]:
    if module.get("retired", False):
        return set()
    return {
        *module.get("boundary_docs", []),
        *(
            module["path"] + "/" + name
            for name in ("AGENTS.md", "CLAUDE.md", "README.md")
            if PurePosixPath(module["path"]).suffix.lower() not in CODE_EXTENSIONS
        ),
    }


def scoped_boundary_document_paths(
    module: Mapping[str, Any],
    changed_files: Collection[str] | None = None,
    *,
    repo_root: Path | None = None,
    revision: str | None = None,
    snapshot_modes: dict[str, str] | None = None,
    tree_entries: dict[str, tuple[str, str]] | None = None,
    symlink_chains: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[set[str], set[str]]:
    """Partition module boundary docs into inline docs and untouched nested sub-package pointers.

    When `symlink_chains` (preferred, batched via `resolve_scope_modules`) or snapshot context
    (`repo_root` and `revision`) is provided, symlink-backed nested sub-package boundary docs
    whose resolved targets or aliases appear in `changed_files` are placed in `inline_docs`
    (consistent with `_boundary_alias_owners`).
    """
    all_docs = boundary_document_paths(dict(module))
    if changed_files is None or not changed_files:
        return all_docs, set()

    raw_module_path = str(module.get("path") or "").strip("/")
    if not raw_module_path:
        return all_docs, set()

    module_path = PurePosixPath(raw_module_path)
    changed_set = set(changed_files)
    inline_docs: set[str] = set()
    unmatched_nested: list[str] = []

    for doc_path in all_docs:
        doc = PurePosixPath(doc_path)
        is_nested_subpkg = (
            doc.is_relative_to(module_path)
            and doc.parent != module_path
            and doc.name in _SUBPACKAGE_DOC_NAMES
            and all(part.lower() != "docs" for part in doc.relative_to(module_path).parts[:-1])
        )
        if not is_nested_subpkg:
            inline_docs.add(doc_path)
            continue
        subpkg_dir = doc.parent.as_posix()
        subpkg_prefix = subpkg_dir + "/"
        if doc_path in changed_set or any(
            cf == subpkg_dir or cf.startswith(subpkg_prefix) for cf in changed_set
        ):
            inline_docs.add(doc_path)
        else:
            unmatched_nested.append(doc_path)

    if not unmatched_nested:
        return inline_docs, set()

    chains: Mapping[str, tuple[str, ...]] = symlink_chains if symlink_chains is not None else {}
    if symlink_chains is None and repo_root is not None and revision:
        modes = snapshot_modes
        entries = tree_entries
        if modes is None:
            fetched = _tree_entries(repo_root, unmatched_nested, revision)
            if entries is not None:
                entries.update(fetched)
            else:
                entries = fetched
            modes = {path: mode for path, (mode, _) in fetched.items()}
        symlink_paths = [path for path in unmatched_nested if modes.get(path) == "120000"]
        if symlink_paths:
            chains = resolve_revision_symlinks(
                repo_root,
                symlink_paths,
                revision=revision,
                tree_entries=entries,
                snapshot_modes=modes,
            )

    pointer_docs: set[str] = set()
    for doc_path in unmatched_nested:
        if doc_path in chains and (set(chains[doc_path]) & changed_set):
            inline_docs.add(doc_path)
        else:
            pointer_docs.add(doc_path)

    return inline_docs, pointer_docs


def contract_document_paths(config: GuardConfig) -> set[str]:
    paths = architecture_document_paths(config)
    for module in config.topology.get("modules", []):
        paths.update(boundary_document_paths(module))
    return paths


def is_architecture_contract(path: str, config: GuardConfig) -> bool:
    return path in contract_document_paths(config)


def _declared_module_owners(
    paths: Iterable[str],
    declared_paths: list[str],
    config: GuardConfig,
    *,
    module_files: dict[str, set[str]] | None = None,
) -> set[str]:
    owners: set[str] = set()
    for path in paths:
        owner = owner_module(path, declared_paths)
        if owner is not None:
            owners.add(owner)
            if module_files is not None:
                module_files.setdefault(owner, set()).add(path)
            continue
        parts = PurePosixPath(path).parts
        if len(parts) >= 2 and parts[0] in config.module_doc_roots:
            inferred = "/".join(parts[:2])
            owners.add(inferred)
            if module_files is not None:
                module_files.setdefault(inferred, set()).add(path)
    return owners


def _boundary_alias_owners(
    repo_root: Path,
    revision: str,
    declared_modules: Mapping[str, dict],
    changed_paths: set[str],
    modes: dict[str, str],
    *,
    tree_entries: dict[str, tuple[str, str]] | None = None,
    extra_symlink_paths: Iterable[str] = (),
    symlink_chains: dict[str, tuple[str, ...]] | None = None,
    module_files: dict[str, set[str]] | None = None,
) -> set[str]:
    """Bind modules whose boundary documents or symlink targets are reviewed paths."""
    module_boundaries = {
        module: boundary_document_paths(declaration)
        for module, declaration in declared_modules.items()
    }
    symlink_paths = list(
        dict.fromkeys(
            path
            for path in (
                *(p for boundary_paths in module_boundaries.values() for p in boundary_paths),
                *extra_symlink_paths,
            )
            if modes.get(path) == "120000"
        )
    )
    chains = (
        resolve_revision_symlinks(
            repo_root,
            symlink_paths,
            revision=revision,
            tree_entries=tree_entries,
            snapshot_modes=modes,
        )
        if symlink_paths
        else {}
    )
    if symlink_chains is not None:
        symlink_chains.update(chains)
    owners: set[str] = set()
    for module, boundary_paths in module_boundaries.items():
        aliases = set(boundary_paths)
        for path in boundary_paths:
            if path in chains:
                aliases.update(chains[path])
        matched = aliases & changed_paths
        if matched:
            owners.add(module)
            if module_files is not None:
                module_files.setdefault(module, set()).update(matched)
    return owners


def resolve_module_neighbours(
    touched: set[str], declared_modules: Mapping[str, dict]
) -> tuple[set[str], set[str]]:
    """Return one-hop dependencies and dependants outside the touched set."""
    upstream = {
        dependency
        for module in touched
        for dependency in declared_modules.get(module, {}).get("dependencies", ())
        if dependency not in touched and dependency in declared_modules
    }
    downstream = {
        path
        for path, declaration in declared_modules.items()
        if path not in touched and bool(set(declaration.get("dependencies", ())) & touched)
    }
    return upstream, downstream


def resolve_scope_modules(
    repo_root: Path,
    scope: ReviewScope,
    config: GuardConfig,
    *,
    revision: str | None = None,
    snapshot_modes: dict[str, str] | None = None,
    tree_entries: dict[str, tuple[str, str]] | None = None,
    symlink_chains: dict[str, tuple[str, ...]] | None = None,
    module_files: dict[str, set[str]] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Resolve reviewed files onto the touched module set and its one-hop neighbours.

    `snapshot_modes`, `tree_entries`, `symlink_chains`, and `module_files` optionally
    collect the batched document inventory, resolved symlink chains, and contributing
    reviewable paths per touched module so callers reuse snapshot resolution without
    repeating `git ls-tree` or reconstructing ownership.
    """
    rev = revision or scope.head_sha
    declared_modules = {m["path"]: m for m in config.topology.get("modules", [])}
    changed_paths = set(scope.reviewable_files)
    touched = _declared_module_owners(
        changed_paths, list(declared_modules), config, module_files=module_files
    )
    modes = snapshot_modes if snapshot_modes is not None else {}
    candidates = contract_document_paths(config)
    for module in touched:
        candidates.update(
            boundary_document_paths(declared_modules.get(module, {"path": module}))
        )
    entries = _tree_entries(repo_root, candidates, rev)
    if tree_entries is not None:
        tree_entries.update(entries)
        entries = tree_entries
    modes.update({path: mode for path, (mode, _) in entries.items()})
    touched.update(
        _boundary_alias_owners(
            repo_root,
            rev,
            declared_modules,
            changed_paths,
            modes,
            tree_entries=entries,
            extra_symlink_paths=candidates,
            symlink_chains=symlink_chains,
            module_files=module_files,
        )
    )
    upstream, downstream = resolve_module_neighbours(touched, declared_modules)
    return touched, upstream, downstream


def _blueprint_filters(config: GuardConfig) -> tuple[tuple[str, ...], frozenset[str]]:
    return (
        tuple(config.review.get("blueprint_globs", ())),
        frozenset(config.review.get("operational_ledgers", ["CHANGELOG.md"])),
    )


def _matches_blueprint(path: str, patterns: tuple[str, ...], ledgers: frozenset[str]) -> bool:
    return path.endswith(".md") and path not in ledgers and any(
        fnmatchcase(path, pattern) for pattern in patterns
    )


def is_configured_blueprint_path(path: str, config: GuardConfig) -> bool:
    return _matches_blueprint(path, *_blueprint_filters(config))


def _configured_blueprint_paths(root: Path, config: GuardConfig, revision: str) -> set[str]:
    patterns, ledgers = _blueprint_filters(config)
    if not patterns:
        return set()
    entries = git_stdout_bytes(
        root, ["git", "-c", "core.fsmonitor=false", "ls-tree", "-r", "--name-only", "-z", revision]
    )
    if entries is None:
        raise ValueError(f"Cannot inventory configured task blueprints at {revision}")
    return {
        path
        for raw in entries.split(b"\0")
        if raw and _matches_blueprint(path := os.fsdecode(raw), patterns, ledgers)
    }


def resolved_contract_paths(
    root: Path, config: GuardConfig, revision: str, *, retained_blueprints: Iterable[str] = ()
) -> set[str]:
    """Declared/implicit contracts plus safe snapshot symlink targets, including absent paths."""
    paths = contract_document_paths(config) | _configured_blueprint_paths(root, config, revision)
    paths.update(retained_blueprints)
    return resolved_document_paths(root, revision, paths)


def resolved_document_aliases(
    root: Path,
    revision: str,
    paths: Iterable[str],
    *,
    ignore_invalid: bool = False,
    tree_entries: dict[str, tuple[str, str]] | None = None,
    symlink_chains: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, set[str]]:
    """Map each candidate path to itself plus any safe snapshot symlink chain targets in one batch."""
    path_set = set(paths)
    aliases: dict[str, set[str]] = {path: {path} for path in path_set}
    if not path_set:
        return aliases
    fetched = _tree_entries(root, path_set, revision)
    entries = tree_entries if tree_entries is not None else {}
    entries.update(fetched)
    symlink_paths = [
        path for path in path_set if entries.get(path, (None,))[0] == "120000"
    ]
    if symlink_paths:
        chains = resolve_revision_symlinks(
            root,
            symlink_paths,
            revision=revision,
            ignore_invalid=ignore_invalid,
            tree_entries=entries,
        )
        if symlink_chains is not None:
            symlink_chains.update(chains)
        for path, chain in chains.items():
            aliases.setdefault(path, {path}).update(chain)
    return aliases


def resolved_document_paths(
    root: Path,
    revision: str,
    paths: Iterable[str],
    *,
    ignore_invalid: bool = False,
) -> set[str]:
    resolved: set[str] = set()
    for alias_set in resolved_document_aliases(
        root, revision, paths, ignore_invalid=ignore_invalid
    ).values():
        resolved.update(alias_set)
    return resolved


def changed_document_paths(
    root: Path,
    configured_paths: Collection[str],
    previous: str,
    target: str,
    branch_changed_paths: Collection[str],
) -> set[str]:
    """Keep documents whose paths or resolved targets were changed by the branch."""
    if not configured_paths:
        return set()
    branch_changed = set(branch_changed_paths)
    selected: set[str] = set()
    for revision in dict.fromkeys((previous, target)):
        entries = _tree_entries(root, configured_paths, revision)
        symlink_paths = [
            path
            for path in configured_paths
            if entries.get(path, (None,))[0] == "120000"
        ]
        chains = (
            resolve_revision_symlinks(
                root, symlink_paths, revision=revision, tree_entries=entries
            )
            if symlink_paths
            else {}
        )
        for path in configured_paths:
            aliases = set(chains.get(path, (path,)))
            if aliases & branch_changed:
                selected.add(path)
    return selected


def changed_task_blueprints(
    root: Path,
    config: GuardConfig,
    previous: str,
    target: str,
    retained_paths: Collection[str],
    *,
    branch_changed_paths: Collection[str] | None = None,
    _snapshot_readers: Mapping[str, _SnapshotDocuments] | None = None,
) -> set[str]:
    """Compare resolved bodies even when branch diffs omit upstream blueprint changes.

    Across a rebase (`branch_changed_paths` supplied) upstream blueprint additions that the
    replayed branch never touched are outside the branch contract; retained blueprints stay
    fail-closed. Identical regular-file entries skip snapshot reads entirely.
    """
    configured_paths = _configured_blueprint_paths(
        root, config, previous
    ) | _configured_blueprint_paths(root, config, target)
    paths = (
        configured_paths
        if branch_changed_paths is None
        else changed_document_paths(
            root, configured_paths, previous, target, branch_changed_paths
        )
    )
    paths.update(retained_paths)
    retained = set(retained_paths)
    before = _tree_entries(root, paths, previous)
    after = _tree_entries(root, paths, target)
    compare_paths = [
        path for path in paths
        if path in retained or before.get(path) != after.get(path)
        or before.get(path, (None,))[0] == "120000"
    ]
    readers = _snapshot_readers or {
        revision: _SnapshotDocuments(root, revision) for revision in (previous, target)
    }
    before_reader, after_reader = readers[previous], readers[target]
    for reader, entries in ((before_reader, before), (after_reader, after)):
        reader.inventoried_paths.update(paths)
        reader.modes.update({path: mode for path, (mode, _) in entries.items()})
        reader.preload(compare_paths)
    return {path for path in compare_paths if before_reader.read(path) != after_reader.read(path)}


@dataclass(frozen=True)
class TaskBlueprintSnapshot:
    path: str
    baseline_sha: str | None
    baseline_body: str | None
    head_body: str | None
    follows_symlink: bool = False
    in_merge_base: bool = False
    reviewed_revisions: tuple[tuple[str, str], ...] = ()
    prior_body: str | None = None

    @property
    def has_modifications(self) -> bool:
        return self.baseline_body is not None and (
            self.baseline_body != self.head_body
            or any(body != self.head_body for _, body in self.reviewed_revisions)
        )


@dataclass(frozen=True)
class TaskBlueprintSelection:
    """Bounded prompt previews and the snapshots to retain across reviews."""

    previews: list[TaskBlueprintSnapshot] = field(default_factory=list)
    anchor_snapshots: list[TaskBlueprintSnapshot] = field(default_factory=list)
    discovered_paths: tuple[str, ...] = ()


def normalize_task_blueprint_anchors(value: object) -> dict[str, tuple[str, ...]]:
    """Load ordered anchor histories, including legacy single-revision records."""
    if not isinstance(value, Mapping):
        return {}
    anchors = {}
    for path, revisions in value.items():
        if isinstance(revisions, str):
            revisions = (revisions,)
        if (
            isinstance(path, str)
            and isinstance(revisions, (tuple, list))
            and revisions
            and all(isinstance(revision, str) for revision in revisions)
        ):
            anchors[path] = tuple(dict.fromkeys(revisions))
    return anchors


def merge_task_blueprint_anchors(*histories: Mapping[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    merged: dict[str, tuple[str, ...]] = {}
    for history in histories:
        for path, revisions in history.items():
            merged[path] = tuple(dict.fromkeys((*merged.get(path, ()), *revisions)))
    return merged


def _task_design_references(body: str, source: str) -> Iterable[tuple[str, ...]]:
    parent = PurePosixPath(source).parent
    for match in _TASK_DESIGN_REFERENCE.finditer(body):
        path = match.group()
        if posixpath.isabs(path):
            continue
        relative = posixpath.normpath(posixpath.join(parent, path))
        candidates = (relative,) if path.startswith(("./", "../")) else (
            posixpath.normpath(path), relative,
        )
        yield tuple(
            candidate for candidate in dict.fromkeys(candidates)
            if candidate != ".." and not candidate.startswith("../")
        )


def resolve_task_design_blueprints(
    repo_root: Path,
    changed_files: Iterable[str],
    *,
    base_sha: str,
    head_sha: str,
    config: GuardConfig | None = None,
    initial_reviewed_sha: str = "",
    prior_reviewed_sha: str = "",
    retained_anchors: Mapping[str, str | tuple[str, ...]] | None = None,
    reviewer_note: str = "",
    excluded_paths: Iterable[str] = (),
) -> TaskBlueprintSelection:
    """Resolve changed Markdown and direct references against binding Git snapshots."""
    config = config or GuardConfig()
    blueprint_globs, operational_ledgers = _blueprint_filters(config)
    anchors = normalize_task_blueprint_anchors(retained_anchors)
    if not blueprint_globs and not anchors:
        return TaskBlueprintSelection()

    @cache
    def matches_blueprint(path: str) -> bool:
        return _matches_blueprint(path, blueprint_globs, operational_ledgers)

    recorded_revisions = dict.fromkeys(rev for revisions in anchors.values() for rev in revisions)
    verified_revisions = {}
    for revision in dict.fromkeys((initial_reviewed_sha, *recorded_revisions, prior_reviewed_sha)):
        if revision in (base_sha, head_sha):
            commit = revision
        else:
            commit = revision and git_stdout(
                repo_root,
                ["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
            )
        if commit:
            verified_revisions[revision] = commit.strip()
        elif revision in recorded_revisions:
            raise ValueError(f"Cannot inspect recorded task blueprint revision {revision}")
    anchors = {
        path: tuple(verified_revisions[revision] for revision in revisions)
        for path, revisions in anchors.items()
    }
    reviewed_commits = dict.fromkeys(
        commit for commit in verified_revisions.values() if commit != base_sha
    )
    initial_commit = verified_revisions.get(initial_reviewed_sha)
    prior_commit = verified_revisions.get(prior_reviewed_sha)

    excluded_set = set(excluded_paths)
    excluded = operational_ledgers | (excluded_set - anchors.keys())
    # A plan introduced in a reviewed round and later removed is absent from the
    # current branch diff. Use each reviewed branch's change list so an upstream
    # deletion during a rebase is not attributed to the reviewed branch.
    historical_changes = []
    for revision in reviewed_commits if blueprint_globs else ():
        if revision == head_sha:
            continue
        changed = git_stdout_bytes(
            repo_root,
            [
                "git", "-c", "core.fsmonitor=false", "diff", "--name-only", "-z", "--no-renames",
                f"{base_sha}...{revision}", "--", "*.md",
            ],
        )
        if changed is None:
            raise ValueError(f"Cannot inspect task blueprint changes at {base_sha}...{revision}")
        historical_changes.extend(
            path
            for raw in changed.split(b"\0")
            if raw and matches_blueprint(path := os.fsdecode(raw))
        )
    readers = {
        revision: _SnapshotDocuments(repo_root, revision)
        for revision in dict.fromkeys((base_sha, *reviewed_commits, head_sha))
    }
    modes_by_revision = {revision: reader.modes for revision, reader in readers.items()}
    head_changes = dict.fromkeys(changed_files)
    if blueprint_globs:
        head_changes.update(dict.fromkeys(sorted(changed_task_blueprints(
            repo_root, config, base_sha, head_sha, (), _snapshot_readers=readers,
        ))))
    markdown_changes = dict.fromkeys(
        path for path in (*head_changes, *historical_changes)
        if blueprint_globs and path.endswith(".md") and path not in excluded
    )
    discovered_changed = dict.fromkeys(path for path in markdown_changes if matches_blueprint(path))
    changed_candidates = dict(discovered_changed)
    changed_candidates.update(dict.fromkeys(anchors))

    def inventory(paths: Collection[str]) -> None:
        for revision, reader in readers.items():
            pending = set(paths).difference(reader.inventoried_paths)
            existing_document_paths(repo_root, pending, revision, snapshot_modes=reader.modes)
            reader.inventoried_paths.update(pending)
            reader.preload(paths)

    @cache
    def read_body(path: str, revision: str) -> str | None:
        return readers[revision].read(path)

    def resolve_candidates(paths: Iterable[str]) -> list[TaskBlueprintSnapshot]:
        snapshots = []
        for path in paths:
            pinned_revisions = anchors.get(path, ())
            path_revisions = dict.fromkeys((*pinned_revisions, *reviewed_commits))
            baseline_sha = next(
                (
                    rev for rev in dict.fromkeys((base_sha, initial_commit, *path_revisions))
                    if rev is not None and path in modes_by_revision[rev]
                ),
                None,
            )
            head_body = read_body(path, head_sha)
            baseline_body = read_body(path, baseline_sha) if baseline_sha is not None else None
            if head_body is None and baseline_body is None:
                continue
            reviewed_revisions = []
            seen_bodies = {baseline_body}
            for revision in path_revisions:
                if revision == base_sha or revision == baseline_sha:
                    continue
                body = read_body(path, revision)
                if body is not None and body not in seen_bodies:
                    reviewed_revisions.append((revision, body))
                    seen_bodies.add(body)
            snapshots.append(
                TaskBlueprintSnapshot(
                    path, baseline_sha, baseline_body, head_body,
                    follows_symlink=any(
                        modes_by_revision[rev].get(path) == "120000"
                        for rev in (
                            baseline_sha, *(rev for rev, _ in reviewed_revisions), prior_commit, head_sha,
                        )
                        if rev is not None
                    ),
                    in_merge_base=baseline_sha is not None and baseline_sha == base_sha,
                    reviewed_revisions=tuple(reviewed_revisions),
                    prior_body=read_body(path, prior_commit) if prior_commit is not None else None,
                )
            )
        return snapshots

    inventory(markdown_changes.keys() | anchors.keys())
    for path, revisions in anchors.items():
        for revision in revisions:
            if path not in modes_by_revision[revision]:
                raise ValueError(f"Recorded task blueprint missing at {revision}: {path}")
    changed_docs = resolve_candidates(changed_candidates)
    reference_candidates = {}
    for path in markdown_changes:
        if matches_blueprint(path):
            sources = ((revision, read_body(path, revision)) for revision in modes_by_revision)
        else:
            # Only current branch changes can add non-blueprint paths to this inventory.
            lines = difflib.unified_diff(
                (read_body(path, base_sha) or "").splitlines(),
                (read_body(path, head_sha) or "").splitlines(),
                n=0,
            )
            # Skip the two file headers without dropping changed lines that start with +++ or ---.
            next(lines, None)
            next(lines, None)
            sources = (
                (head_sha if line.startswith("+") else base_sha, line[1:])
                for line in lines if line.startswith(("+", "-"))
            )
        for revision, body in sources:
            if body is not None:
                reference_candidates.update(dict.fromkeys(
                    (revision, candidates) for candidates in _task_design_references(body, path)
                ))
    if blueprint_globs:
        reference_candidates.update(dict.fromkeys(
            (None, candidates) for candidates in _task_design_references(reviewer_note, "")
        ))
    inventory({
        path for _, candidates in reference_candidates for path in candidates
        if matches_blueprint(path) and path not in excluded and path not in markdown_changes and path not in anchors
    })
    note_revisions = dict.fromkeys((head_sha, base_sha, *reviewed_commits))
    references = {}
    for source_revision, candidates in reference_candidates:
        revisions = note_revisions if source_revision is None else (source_revision,)
        reference = next((
            path for revision in revisions for path in candidates
            if matches_blueprint(path) and path not in excluded and path in modes_by_revision[revision]
        ), None)
        if reference is not None:
            references[reference] = None
    changed_paths = {snapshot.path for snapshot in changed_docs}
    referenced_docs = resolve_candidates(path for path in references if path not in changed_paths)

    def preview_priority(snapshot: TaskBlueprintSnapshot) -> int:
        if not snapshot.in_merge_base:
            return 2
        if (
            snapshot.path not in head_changes
            and not snapshot.has_modifications
            and (snapshot.path in references or snapshot.path in anchors)
        ):
            return 0
        return 1

    ordered = sorted((*changed_docs, *referenced_docs), key=preview_priority)
    previews = [
        snapshot for snapshot in ordered
        if snapshot.path not in excluded_set or snapshot.has_modifications
    ][:MAX_TASK_DESIGN_DOCS]
    preview_paths = {snapshot.path for snapshot in previews}
    return TaskBlueprintSelection(
        previews,
        [
            snapshot for snapshot in ordered
            if snapshot.path in changed_paths or snapshot.in_merge_base or snapshot.path in preview_paths
        ],
        tuple(
            sorted(
                {
                    snapshot.path
                    for snapshot in ordered
                    if snapshot.path in discovered_changed or snapshot.path in references
                }
            )
        ),
    )


def effective_task_blueprint_paths(
    repo_root: Path,
    scope: ReviewScope,
    config: GuardConfig,
    *,
    revision: str | None = None,
    retained_anchors: Mapping[str, str | tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    """Return sorted effective task blueprint paths discovered for a review scope.

    Delegates directly to ``resolve_task_design_blueprints`` with applicable
    ``retained_anchors`` so historical reviewed bodies are scanned for newly
    matching references while excluding standalone ``--note`` anchors (verified
    separately on receipts via ``task_blueprint_anchors``).
    """
    selection = resolve_task_design_blueprints(
        repo_root,
        scope.changed_files,
        base_sha=scope.merge_base,
        head_sha=revision or scope.head_sha,
        config=config,
        retained_anchors=(
            scope.task_blueprint_anchors
            if retained_anchors is None
            else retained_anchors
        ),
    )
    return selection.discovered_paths


class _SnapshotDocuments:
    """Batch regular file bodies while retaining safe symlink resolution."""

    def __init__(self, root: Path, revision: str):
        self.modes: dict[str, str] = {}
        self.inventoried_paths: set[str] = set()
        self.reader = BaseFileReader(root, revision, exact=True, strict_text=True)

    def preload(self, paths: Iterable[str]) -> None:
        self.reader.preload(path for path in paths if self.modes.get(path) in {"100644", "100755"})

    def read(self, path: str) -> str | None:
        if self.modes.get(path) in {"100644", "100755"}:
            body = self.reader.read(path)
            if body is None:
                raise ValueError(f"Cannot read {path} at revision {self.reader.base}")
            return body
        return read_document(
            self.reader.root, path, self.reader.base, snapshot_modes=self.modes,
        )


def _tree_entries(
    root: Path, paths: Iterable[str], revision: str | None
) -> dict[str, tuple[str, str]]:
    """Map candidate paths to their snapshot mode and blob object id in one tree query."""
    return {
        path: entry for path, entry in tree_entries_map(root, paths, revision).items()
        if entry[0] != "040000"
    }


def existing_document_paths(
    root: Path,
    paths: Iterable[str],
    revision: str | None,
    *,
    snapshot_modes: dict[str, str] | None = None,
) -> set[str]:
    """Inspect candidates in one tree query; retain modes for safe snapshot reads."""
    entries = _tree_entries(root, paths, revision)
    if snapshot_modes is not None:
        snapshot_modes.update(
            {path: mode for path, (mode, _) in entries.items()}
        )
    return set(entries)


def read_document(
    root: Path,
    path: str,
    revision: str | None = None,
    *,
    loaded_paths: set[str] | None = None,
    snapshot_modes: dict[str, str] | None = None,
) -> str | None:
    """Absence is optional; unsafe links, invalid content and unavailable history are errors."""
    if revision is None:
        if not repository_path(root, path).is_file():
            return None
    elif snapshot_modes is None:
        snapshot_modes = {}
        if path not in existing_document_paths(
            root, [path], revision, snapshot_modes=snapshot_modes
        ):
            return None
    elif path not in snapshot_modes:
        return None
    return read_repository_file(
        root,
        path,
        revision=revision,
        loaded_paths=loaded_paths,
        snapshot_modes=snapshot_modes,
    )
