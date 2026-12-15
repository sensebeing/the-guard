"""Deterministic module inventory; discovery reports facts, never invents ownership."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from ..config import GuardConfig, load_config
from ..git_helpers import list_worktree_files
from .imports import (
    DETERMINISTIC_IMPORT_EXTENSIONS,
    extract_imports,
    owner_module,
    resolve_target_module,
)
from .paths import is_excluded_topology_path

IGNORED = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".build",
    "dist",
    "build",
    ".worktrees",
    ".guard",
}
NON_MODULE_TOP_DIRS = {
    "docs",
    "examples",
    "benchmarks",
    "scripts",
    "tests",
    "test",
    "bin",
    "migrations",
    "alembic",
    "skills",
}
LANGUAGES = {
    ".py": "Python",
    ".swift": "Swift",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
}


_BINARY_SNIFF_BYTES = 8192


def is_ignored_dir(name: str) -> bool:
    return name in IGNORED or name.endswith((".egg-info", ".dist-info"))


def is_text_content(text: str | None) -> bool:
    return text is not None and "\x00" not in text


def is_text_file(path: Path) -> bool:
    """Classify text vs binary via bounded 8 KiB streaming NUL checks."""
    with path.open("rb") as handle:
        while chunk := handle.read(_BINARY_SNIFF_BYTES):
            if b"\x00" in chunk:
                return False
    return True


def visible_worktree_files(root: Path, rel_paths: Iterable[str]) -> Iterator[Path]:
    """Filter repository-relative paths by IGNORED directories, symlink isolation, and file presence."""
    root = Path(root).resolve()
    dir_safe: dict[tuple[str, ...], bool] = {(): True}
    for rel in rel_paths:
        parts = PurePosixPath(rel).parts
        parent_parts = parts[:-1]
        if any(is_ignored_dir(part) for part in parent_parts):
            continue
        safe = dir_safe.get(parent_parts)
        if safe is None:
            safe = True
            current = root
            prefix: list[str] = []
            for part in parent_parts:
                prefix.append(part)
                key = tuple(prefix)
                current = current / part
                cached = dir_safe.get(key)
                if cached is None:
                    cached = not current.is_symlink()
                    dir_safe[key] = cached
                if not cached:
                    safe = False
                    break
            dir_safe[parent_parts] = safe
        if not safe:
            continue
        path = root / Path(*parts)
        if not path.is_symlink() and path.is_file():
            yield path


def source_files(root: Path) -> Iterator[Path]:
    root = Path(root).resolve()
    worktree_files = list_worktree_files(root)
    if worktree_files is not None:
        yield from visible_worktree_files(root, worktree_files)
        return
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d
            for d in dirs
            if not is_ignored_dir(d)
            and not (Path(directory) / d).is_symlink()
        )
        for name in sorted(files):
            path = Path(directory) / name
            if not path.is_symlink():
                yield path


def candidate_module_for_path(
    rel_posix: str, module_doc_roots: Sequence[str]
) -> str | None:
    """Propose an owner for uncovered production source using inventory rules."""
    path = PurePosixPath(rel_posix)
    if path.suffix not in LANGUAGES or is_excluded_topology_path(rel_posix):
        return None
    parts = path.parts
    if (
        len(parts) >= 3
        and parts[0] in module_doc_roots
        and not parts[1].startswith(".")
        and parts[1] not in {"tests", "test"}
    ):
        return "/".join(parts[:2])
    if (
        len(parts) >= 2
        and not parts[0].startswith(".")
        and parts[0] not in NON_MODULE_TOP_DIRS
    ):
        return parts[0]
    return None


def discover_module_candidates(
    root: Path, config: GuardConfig, text_files: Sequence[str]
) -> set[str]:
    """Derive declared and uncovered production module candidates from filtered text paths."""
    declarations = {m["path"]: m for m in config.topology.get("modules", [])}
    declared = list(declarations)
    retired = {path for path, module in declarations.items() if module.get("retired", False)}
    rooted_candidates = set()
    fallback_candidates = set()
    for rel in text_files:
        if (
            is_excluded_topology_path(rel)
            or PurePosixPath(rel).suffix not in LANGUAGES
            or owner_module(rel, declared) is not None
        ):
            continue
        candidate = candidate_module_for_path(rel, config.module_doc_roots)
        if candidate is not None:
            (rooted_candidates if "/" in candidate else fallback_candidates).add(
                candidate
            )
    candidates = rooted_candidates | (
        fallback_candidates - {p.split("/")[0] for p in rooted_candidates}
    )
    candidates.update(path for path in declared if (root / path).exists())
    candidates.update(retired)
    return candidates


def discover_topology(
    root: Path, config: GuardConfig | None = None
) -> dict[str, list[dict[str, Any]]]:
    # Declared owners anchor inventory; only uncovered production source proposes new owners.
    root = Path(root).resolve()
    config = config or load_config(root)
    inventory_files = list(source_files(root))
    inventory_rel = {p.relative_to(root).as_posix() for p in inventory_files}
    source_text_files = [
        p
        for p in inventory_files
        if not is_excluded_topology_path(p.relative_to(root).as_posix())
        and p.suffix in LANGUAGES
        and is_text_file(p)
    ]
    declarations = {m["path"]: m for m in config.topology.get("modules", [])}
    retired = {path for path, module in declarations.items() if module.get("retired", False)}
    candidates = discover_module_candidates(
        root, config, [p.relative_to(root).as_posix() for p in source_text_files]
    )
    sorted_candidates = sorted(candidates)
    modules = []
    for directory in sorted_candidates:
        if directory in retired:
            modules.append(dict(declarations[directory]))
            continue
        owned = [
            p
            for p in source_text_files
            if owner_module(p.relative_to(root).as_posix(), sorted_candidates)
            == directory
        ]
        imports = set()
        for path in owned:
            if path.suffix not in DETERMINISTIC_IMPORT_EXTENSIONS:
                continue
            relative = path.relative_to(root).as_posix()
            for _, _, spec in extract_imports(
                relative, path.read_text(errors="replace"), config.module_doc_roots
            ):
                target = resolve_target_module(
                    relative, spec, sorted_candidates, config.module_doc_roots
                )
                if target:
                    imports.add(target)
        modules.append(
            {
                "path": directory,
                "languages": sorted(
                    {LANGUAGES[p.suffix] for p in owned if p.suffix in LANGUAGES}
                ),
                "boundary_docs": [
                    f"{directory}/{name}"
                    for name in ("AGENTS.md", "CLAUDE.md", "README.md")
                    if f"{directory}/{name}" in inventory_rel
                ],
                "dependencies": sorted(imports),
            }
        )
    return {"modules": modules}
