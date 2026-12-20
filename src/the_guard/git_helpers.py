"""Read-only Git plumbing for changed files, historical blobs and submodule ownership."""

from __future__ import annotations

import os
import difflib
import posixpath
import subprocess
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal

GIT_TIMEOUT_SECONDS = 30
GIT_REPO_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
)
_CAT_FILE_BATCH_SIZE = 2000
_MAX_SYMLINK_HOPS = 40
_SNAPSHOT_GIT = ("git", "-c", "core.fsmonitor=false")


def clean_git_env(
    env: Mapping[str, str] | None = None,
    *,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Let the child Git command select its repository from its working directory or arguments."""
    cleaned = dict(os.environ if env is None else env)
    for name in GIT_REPO_ENV_VARS:
        cleaned.pop(name, None)
    if extra is not None:
        cleaned.update(extra)
    return cleaned


def submodule_paths(repo_root: Path, *, revision: str | None = None) -> tuple[str, ...]:
    if revision is not None:
        entry = BaseFileReader(repo_root, revision, exact=True).read(".gitmodules")
        if entry is None:
            return ()
        text = entry
    else:
        gitmodules = repo_root / ".gitmodules"
        if not gitmodules.is_file():
            return ()
        text = gitmodules.read_text(encoding="utf-8", errors="replace")
    paths: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("path"):
            continue
        _, separator, value = line.partition("=")
        if not separator:
            continue
        path = value.strip()
        if path:
            paths.append(path)
    return tuple(sorted(paths, key=len, reverse=True))


def owning_submodule(path: str, submodules: tuple[str, ...]) -> str | None:
    for submodule in submodules:
        if path == submodule or path.startswith(f"{submodule}/"):
            return submodule
    return None


def resolve_changed_file(root: Path, changed_file: str) -> tuple[str, Path] | None:
    path = Path(changed_file)
    candidate = path if path.is_absolute() else root / path
    absolute_path = candidate.resolve()
    try:
        rel_path = absolute_path.relative_to(root)
    except ValueError:
        return None
    lexical_path = Path(os.path.abspath(candidate))
    if lexical_path.is_relative_to(root):
        rel_path = lexical_path.relative_to(root)
    return rel_path.as_posix(), absolute_path


def git_ok(cwd: Path, command: list[str]) -> bool:
    completed = git(cwd, command)
    return completed is not None and completed.returncode == 0


def git_stdout(cwd: Path, command: list[str]) -> str | None:
    completed = git(cwd, command)
    if completed is None or completed.returncode != 0:
        return None
    return completed.stdout


def git_bytes(
    cwd: Path, command: Sequence[str]
) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            env=clean_git_env(extra={"GIT_NO_LAZY_FETCH": "1"}),
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def git_stdout_bytes(cwd: Path, command: Sequence[str]) -> bytes | None:
    completed = git_bytes(cwd, command)
    if completed is None or completed.returncode != 0:
        return None
    return completed.stdout


def git(cwd: Path, command: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            env=clean_git_env(extra={"GIT_NO_LAZY_FETCH": "1"}),
            check=False,
            text=True,
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


_MAX_CAPTURED_STDERR_BYTES = 65_536


def _drain_stream_bounded(
    stream: IO[bytes], limit: int = _MAX_CAPTURED_STDERR_BYTES
) -> list[bytes]:
    chunks: list[bytes] = []
    captured = 0
    while True:
        chunk = stream.read(8192)
        if not chunk:
            break
        if captured < limit:
            remaining = limit - captured
            chunks.append(chunk[:remaining])
            captured += min(len(chunk), remaining)
    return chunks


def stream_patch_id(repo_root: Path, diff_args: Sequence[str], *, check: bool = True) -> str:
    """Compute a stable patch ID without buffering the binary diff or opening temp files."""
    diff_command = [*_SNAPSHOT_GIT, "diff", *diff_args]
    patch_command = [*_SNAPSHOT_GIT, "patch-id", "--stable"]
    env = clean_git_env()
    stderr_chunks: list[bytes] = []
    with subprocess.Popen(
        diff_command, cwd=repo_root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as diff:
        assert diff.stdout is not None and diff.stderr is not None

        def _drain() -> None:
            stderr_chunks.extend(_drain_stream_bounded(diff.stderr))

        drainer = threading.Thread(target=_drain, daemon=True)
        drainer.start()
        try:
            with subprocess.Popen(
                patch_command, cwd=repo_root, env=env, stdin=diff.stdout,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as patch:
                diff.stdout.close()
                output, patch_errors = patch.communicate()
            diff_status = diff.wait()
        finally:
            diff.stdout.close()
            if diff.poll() is None:
                diff.kill()
                diff.wait()
            drainer.join()
            diff.stderr.close()
        if check and patch.returncode:
            raise subprocess.CalledProcessError(patch.returncode, patch_command, output, patch_errors)
        if check and diff_status:
            raise subprocess.CalledProcessError(
                diff_status, diff_command, stderr=b"".join(stderr_chunks)
            )
        if not diff_status and not patch.returncode and output.strip():
            return output.decode("ascii").split()[0]
    return "0" * 40


def diff_has_content(repo_root: Path, diff_args: Sequence[str]) -> bool:
    """Distinguish an empty diff from non-patch output without opening temp files."""
    command = [*_SNAPSHOT_GIT, "diff", *diff_args]
    stderr_chunks: list[bytes] = []
    has_content = False
    with subprocess.Popen(
        command, cwd=repo_root, env=clean_git_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as proc:
        assert proc.stdout is not None and proc.stderr is not None

        def _drain() -> None:
            stderr_chunks.extend(_drain_stream_bounded(proc.stderr))

        drainer = threading.Thread(target=_drain, daemon=True)
        drainer.start()
        try:
            for chunk in iter(lambda: proc.stdout.read(65_536), b""):
                if not has_content and chunk.strip():
                    has_content = True
            status = proc.wait()
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            drainer.join()
            proc.stderr.close()
        if status:
            raise subprocess.CalledProcessError(
                status, command, stderr=b"".join(stderr_chunks)
            )
    return has_content


def _list_tree_entries(
    root: Path, revision: str, candidates: set[str] | None = None,
) -> dict[str, tuple[str, str]]:
    command = [*_SNAPSHOT_GIT, "ls-tree", "-z"]
    if candidates is None:
        command.extend(("-r", revision))
    elif len(candidates) > 128:
        # Include directories when testing whether a deleted file path was reused.
        command.extend(("-r", "-t", revision))
    else:
        command.extend(("-t", revision, "--", *(f":(literal){path}" for path in sorted(candidates))))
    output = git_stdout_bytes(root, command)
    if output is None:
        raise ValueError(f"Cannot inspect tree entries at {revision}")
    entries = {}
    for record in output.split(b"\0"):
        metadata, separator, raw_path = record.partition(b"\t")
        if not separator:
            continue
        path = os.fsdecode(raw_path)
        if candidates is None or path in candidates:
            mode, _, oid = metadata.decode("ascii").split()
            entries[path] = (mode, oid)
    return entries


def list_worktree_files(root: Path) -> list[str] | None:
    """List tracked and non-ignored untracked worktree paths relative to ``root``."""
    root_real = Path(root).resolve()
    if not root_real.is_dir():
        return None
    env = clean_git_env(
        extra={"GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C", "LANGUAGE": "C"}
    )
    try:
        inside = subprocess.run(
            [*_SNAPSHOT_GIT, "rev-parse", "--is-inside-work-tree"],
            cwd=root_real,
            capture_output=True,
            env=env,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Cannot inspect Git worktree in {root_real}: {exc}") from exc
    if inside.returncode != 0:
        detail = inside.stderr.decode("utf-8", errors="replace").strip()
        if "not a git repository" in detail.lower():
            return None
        raise ValueError(
            f"Cannot inspect Git worktree in {root_real}: git rev-parse exited {inside.returncode}"
            + (f" ({detail})" if detail else "")
        )
    if inside.stdout.strip() != b"true":
        return None
    try:
        listed = subprocess.run(
            [*_SNAPSHOT_GIT, "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=root_real,
            capture_output=True,
            env=env,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Cannot list Git worktree files in {root_real}: {exc}") from exc
    if listed.returncode != 0:
        detail = listed.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(
            f"Cannot list Git worktree files in {root_real}: git ls-files exited {listed.returncode}"
            + (f" ({detail})" if detail else "")
        )
    return sorted({os.fsdecode(raw) for raw in listed.stdout.split(b"\0") if raw})


def tree_entries_map(
    root: Path, paths: Iterable[str], revision: str | None,
) -> dict[str, tuple[str, str]]:
    """Inspect candidate paths in one Git tree query, or inspect working-tree files."""
    candidates = set(paths)
    if revision is not None:
        return _list_tree_entries(root, revision, candidates) if candidates else {}
    root = root.resolve()
    entries = {}
    for path in sorted(candidates):
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"Path must stay inside repository: {path}")
        resolved = resolve_changed_file(root, path)
        if resolved is None:
            raise ValueError(f"Path escapes repository: {path}")
        _, target = resolved
        if target.is_file():
            entries[path] = ("120000" if (root / path).is_symlink() else "100644", "")
    return entries


def repository_path_exists(root: Path, rel_path: str, revision: str | None) -> bool:
    """Check for a repository entry, distinguishing absence from an unreadable revision."""
    if revision is None:
        path = root / rel_path
        return path.exists() or path.is_symlink()
    entries = git_stdout(root, [
        "git", "ls-tree", "-z", f"{revision}^{{commit}}", "--", f":(literal){rel_path}",
    ])
    if entries is None:
        raise ValueError(f"Cannot inspect {rel_path} at revision {revision}")
    return bool(entries)


def imported_submodule_trees(root: Path, base: str) -> dict[str, str]:
    """Map retired gitlinks to their original imported trees, not today's content."""
    revision = git_stdout(root, ["git", "merge-base", base, "HEAD"])
    if not revision:
        revision = git_stdout(
            root, ["git", "rev-parse", "--verify", f"{base}^{{commit}}"]
        )
    if not revision:
        return {}
    revision = revision.strip()
    entries = git_stdout(root, ["git", "ls-tree", "-r", "-z", revision])
    if entries is None:
        raise RuntimeError("Cannot inspect base gitlinks")
    result: dict[str, str] = {}
    for entry in entries.split("\0"):
        metadata, separator, path = entry.partition("\t")
        fields = metadata.split()
        if not separator or fields[:2] != ["160000", "commit"]:
            continue
        current = git_stdout(root, ["git", "ls-tree", "HEAD", "--", path])
        if current is None:
            raise RuntimeError(f"Cannot inspect imported path {path}")
        if current.split()[:2] != ["040000", "tree"]:
            continue
        tree = git_stdout(
            root, ["git", "rev-parse", "--verify", f"{fields[2]}^{{tree}}"]
        )
        if not tree:
            commits = git_stdout(
                root,
                [
                    "git",
                    "rev-list",
                    "--reverse",
                    "--ancestry-path",
                    f"{revision}..HEAD",
                    "--",
                    path,
                ],
            )
            if commits is None:
                raise RuntimeError(f"Cannot inspect import history for {path}")
            for commit in commits.splitlines():
                imported = git_stdout(root, ["git", "ls-tree", commit, "--", path])
                if imported is None:
                    raise RuntimeError(f"Cannot inspect import commit for {path}")
                values = imported.split()
                if values[:2] == ["040000", "tree"]:
                    tree = values[2]
                    break
        if not tree:
            raise RuntimeError(f"Imported baseline unavailable for {path}")
        result[path] = tree.strip()
    return result


@dataclass(frozen=True)
class BaseFileEntry:
    status: Literal["present", "absent", "unavailable"]
    content: str | None = None
    detail: str | None = None


class BaseFileReader:
    """Read base files with proven absence distinct from unavailable Git history.

    Caches belong to one check. The content-only read API remains available to
    callers that do not distinguish absence from unavailable history. Exact snapshot
    reads disable rename/import inference and fail closed on unavailable content.
    """

    def __init__(
        self,
        root: Path,
        base: str,
        submodules: tuple[str, ...] = (),
        *,
        exact: bool = False,
        strict_text: bool = False,
    ):
        self.root = root
        self.exact = exact
        self.strict_text = strict_text
        self.base = base
        self.submodules = submodules
        self._base_revision: str | None = None
        self._base_checked = False
        self._renames: dict[tuple[Path, str], dict[str, str] | None] = {}
        self._entries: dict[str, BaseFileEntry] = {}
        self._tree_blobs: dict[str, str] | None = None
        self._imported_trees: dict[str, str] | None = {} if exact else None

    def read(self, path: str) -> str | None:
        entry = self.read_entry(path)
        if self.exact and entry.status == "unavailable":
            raise ValueError(entry.detail or f"Cannot read snapshot file {path}")
        return entry.content

    def read_entry(self, path: str) -> BaseFileEntry:
        if path not in self._entries:
            self._entries[path] = self._read_entry(path)
        return self._entries[path]

    def preload(self, paths: Iterable[str]) -> None:
        """Batch the base-snapshot reads that ``_read_entry`` resolves tree-side.

        One recursive tree listing maps paths to blob ids, and bounded
        ``git cat-file --batch`` chunks read the unique blobs. Submodules,
        imported trees and rename inference keep their per-path fallback.
        Exact readers cache proven absence, while a missing blob or failed
        ``git cat-file`` batch caches ``unavailable`` entries so reads fail
        closed instead of guessing.
        """
        pending = [
            path
            for path in dict.fromkeys(paths)
            if path not in self._entries
            and owning_submodule(path, self.submodules) is None
        ]
        if not pending:
            return
        revision = self._resolve_base_revision()
        if revision is None:
            return
        if self._imported_trees is None:
            try:
                self._imported_trees = imported_submodule_trees(self.root, self.base)
            except RuntimeError:
                return
        imported = tuple(self._imported_trees)
        pending = [
            path for path in pending if owning_submodule(path, imported) is None
        ]
        if not pending:
            return
        if self._tree_blobs is None:
            try:
                entries = _list_tree_entries(self.root, revision)
            except ValueError:
                return
            self._tree_blobs = {
                path: oid for path, (mode, oid) in entries.items() if mode != "160000"
            }
        by_oid: dict[str, list[str]] = {}
        absent: list[str] = []
        for path in pending:
            oid = self._tree_blobs.get(path)
            if oid is None:
                absent.append(path)
            else:
                by_oid.setdefault(oid, []).append(path)
        if self.exact:
            for path in absent:
                self._entries[path] = BaseFileEntry("absent")
        oids = list(by_oid)
        contents = self.read_blobs(oids)
        for oid in oids:
            content = contents.get(oid)
            for path in by_oid[oid]:
                self._entries[path] = (
                    BaseFileEntry("present", content=content)
                    if content is not None
                    else BaseFileEntry(
                        "unavailable", detail=f"Cannot read base blob for {path}"
                    )
                )

    def read_blobs(self, oids: Iterable[str]) -> dict[str, str | None]:
        """Read unique blob OIDs in bounded ``git cat-file --batch`` chunks."""
        unique = list(dict.fromkeys(oids))
        result: dict[str, str | None] = {}
        for start in range(0, len(unique), _CAT_FILE_BATCH_SIZE):
            chunk = unique[start : start + _CAT_FILE_BATCH_SIZE]
            contents = self._batch_contents(chunk)
            if contents is None:
                for oid in chunk:
                    result[oid] = None
            else:
                result.update(contents)
        return result

    def _batch_contents(self, oids: list[str]) -> dict[str, str | None] | None:
        """Read exact blob bodies without splitting them on embedded newlines."""
        try:
            completed = subprocess.run(
                ["git", "cat-file", "--batch"],
                cwd=self.root,
                input="".join(f"{oid}\n" for oid in oids).encode(),
                capture_output=True,
                env=clean_git_env(extra={"GIT_NO_LAZY_FETCH": "1"}),
                check=False,
                timeout=GIT_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if completed.returncode != 0:
            return None
        data = completed.stdout
        contents: dict[str, str | None] = {}
        position = 0
        for oid in oids:
            header_end = data.find(b"\n", position)
            if header_end < 0:
                return None
            fields = data[position:header_end].split(b" ")
            position = header_end + 1
            if len(fields) == 2 and fields[1] == b"missing":
                contents[oid] = None
                continue
            if (
                len(fields) != 3
                or fields[0] != oid.encode()
                or fields[1] != b"blob"
            ):
                return None
            try:
                size = int(fields[2])
            except ValueError:
                return None
            body_end = position + size
            if body_end >= len(data) or data[body_end : body_end + 1] != b"\n":
                return None
            body = data[position:body_end]
            if self.strict_text:
                try:
                    contents[oid] = body.decode("utf-8")
                except UnicodeDecodeError:
                    contents[oid] = None
            else:
                contents[oid] = body.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            position = body_end + 1
        return contents

    def _resolve_base_revision(self) -> str | None:
        if not self._base_checked:
            value = git_stdout(
                self.root,
                [
                    "git",
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"{self.base}^{{commit}}",
                ],
            )
            self._base_revision = value.strip() if value else None
            self._base_checked = True
        return self._base_revision

    def _read_entry(self, path: str) -> BaseFileEntry:
        if self._resolve_base_revision() is None:
            return BaseFileEntry(
                "unavailable", detail=f"Base commit {self.base!r} is unavailable"
            )
        cwd, revision, inner = self.root, self._base_revision, path
        if self._imported_trees is None:
            try:
                self._imported_trees = imported_submodule_trees(self.root, self.base)
            except RuntimeError as exc:
                return BaseFileEntry("unavailable", detail=str(exc))
        imported = owning_submodule(path, tuple(self._imported_trees))
        if imported is not None:
            revision = self._imported_trees[imported]
            inner = path[len(imported) + 1 :]
        submodule = (
            None if imported is not None else owning_submodule(path, self.submodules)
        )
        if submodule is not None:
            tree = git_stdout(
                self.root,
                [
                    "git",
                    "ls-tree",
                    "--full-tree",
                    "-z",
                    revision,
                    "--",
                    submodule,
                ],
            )
            if tree is None:
                return BaseFileEntry(
                    "unavailable", detail=f"Cannot read base gitlink for {submodule}"
                )
            if not tree:
                return BaseFileEntry("absent")
            metadata = tree.split("\t", 1)[0].split()
            if len(metadata) != 3 or metadata[:2] != ["160000", "commit"]:
                return BaseFileEntry(
                    "unavailable", detail=f"Base path {submodule} is not a gitlink"
                )
            revision = metadata[2]
            cwd, inner = self.root / submodule, path[len(submodule) + 1 :]
            if not (cwd / ".git").exists() or not git_ok(
                cwd,
                [
                    "git",
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"{revision}^{{commit}}",
                ],
            ):
                return BaseFileEntry(
                    "unavailable",
                    detail=f"Submodule base commit {revision} unavailable in {submodule}",
                )
        tree = git_stdout(
            cwd, ["git", "ls-tree", "--full-tree", "-z", revision, "--", inner]
        )
        if tree is None:
            return BaseFileEntry(
                "unavailable", detail=f"Cannot inspect base path {path}"
            )
        if not tree:
            if self.exact:
                return BaseFileEntry("absent")
            key = (cwd, revision)
            if key not in self._renames:
                self._renames[key] = self._rename_sources(
                    cwd,
                    revision,
                    f"HEAD:{imported}" if imported is not None else None,
                )
            renames = self._renames[key]
            if renames is None:
                return BaseFileEntry(
                    "unavailable", detail=f"Cannot inspect base renames for {path}"
                )
            previous = renames.get(inner)
            if previous is None:
                return BaseFileEntry("absent")
            inner = previous
        if self.strict_text:
            try:
                content = read_repository_file(cwd, inner, revision=revision, require_regular=True)
            except ValueError as exc:
                return BaseFileEntry("unavailable", detail=str(exc))
        else:
            content = git_stdout(cwd, ["git", "show", f"{revision}:{inner}"])
        if content is None:
            return BaseFileEntry(
                "unavailable", detail=f"Cannot read base blob for {path}"
            )
        return BaseFileEntry("present", content=content)

    @staticmethod
    def _rename_sources(
        cwd: Path, revision: str, current: str | None = None
    ) -> dict[str, str] | None:
        command = [
            "git",
            "diff",
            "--find-renames",
            "--diff-filter=R",
            "--name-status",
            "-z",
            revision,
        ]
        if current is not None:
            command.append(current)
        output = git_stdout_bytes(cwd, command)
        if output is None:
            return None
        if not output:
            return {}
        fields = [os.fsdecode(field) for field in output.rstrip(b"\0").split(b"\0")]
        renames: dict[str, str] = {}
        for offset in range(0, len(fields), 3):
            entry = fields[offset : offset + 3]
            if len(entry) != 3 or not entry[0].startswith("R"):
                return None
            _, old, new = entry
            renames[new] = old
        return renames


def local_branch_behind_origin(repo_root: Path, ref: str) -> str | None:
    """Return local branch name if `refs/heads/<name>` is strictly behind `refs/remotes/origin/<name>`."""
    branch_name = ref.removeprefix("refs/heads/")
    if not branch_name:
        return None
    local_sha = (
        git_stdout(
            repo_root,
            [*_SNAPSHOT_GIT, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}^{{commit}}"],
        )
        or ""
    ).strip()
    if not local_sha:
        return None
    remote_sha = (
        git_stdout(
            repo_root,
            [*_SNAPSHOT_GIT, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch_name}^{{commit}}"],
        )
        or ""
    ).strip()
    if not remote_sha or local_sha == remote_sha:
        return None
    return (
        branch_name
        if git_ok(
            repo_root,
            [*_SNAPSHOT_GIT, "merge-base", "--is-ancestor", local_sha, remote_sha],
        )
        else None
    )


def resolve_changed_base(
    root: Path, base: str | None = None, *, main_branch: str = "main"
) -> str:
    candidates = (
        (base,) if base is not None else (f"origin/{main_branch}", main_branch, "HEAD")
    )
    for candidate in candidates:
        if git_ok(
            root, ["git", "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"]
        ):
            return candidate
    raise ValueError(
        f"Invalid Git base reference: {base if base is not None else 'HEAD'}"
    )


def changed_files(
    root: Path,
    base: str | None = None,
    *,
    main_branch: str = "main",
    head: str | None = None,
) -> list[str]:
    reference = resolve_changed_base(root, base, main_branch=main_branch)
    outputs = []
    commands = [
        [
            "diff",
            "--name-only",
            "--diff-filter=ACMRT",
            "-z",
            reference,
            *([head] if head is not None else []),
            "--",
        ]
    ]
    if head is None:
        commands.append(["ls-files", "--others", "--exclude-standard", "-z"])
    for args in commands:
        result = subprocess.run(
            ["git", *args],
            cwd=root,
            env=clean_git_env(),
            capture_output=True,
            check=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        outputs.append(result.stdout)
    return sorted(
        {
            path.decode("utf-8")
            for output in outputs
            for path in output.split(b"\0")
            if path
        }
    )


def _validate_repo_rel_path(rel_path: str) -> None:
    if "\x00" in rel_path or Path(rel_path).is_absolute() or ".." in Path(rel_path).parts:
        raise ValueError(f"Unsafe policy path: {rel_path}")


def resolve_revision_symlinks(
    repo_root: Path,
    paths: Iterable[str],
    *,
    revision: str,
    require_regular: bool = False,
    allow_missing: bool = False,
    ignore_invalid: bool = False,
    tree_entries: dict[str, tuple[str, str]] | None = None,
    snapshot_modes: dict[str, str] | None = None,
    reader: BaseFileReader | None = None,
) -> dict[str, tuple[str, ...]]:
    """Resolve committed paths and symlink chains in batched tree/blob queries.

    Only ``120000`` symlink target blobs are read; regular file bodies are never read.
    Returns a map from each resolved input path to its traversal chain ending at the
    terminal regular file path. When ``ignore_invalid`` is True, individual invalid or
    non-regular entries are dropped without failing the rest of the batch.
    """
    unique_paths = list(dict.fromkeys(paths))
    if not unique_paths:
        return {}
    if ignore_invalid:
        valid_paths: list[str] = []
        for path in unique_paths:
            try:
                _validate_repo_rel_path(path)
            except ValueError:
                continue
            valid_paths.append(path)
        unique_paths = valid_paths
        if not unique_paths:
            return {}
    else:
        for path in unique_paths:
            _validate_repo_rel_path(path)

    entries = tree_entries if tree_entries is not None else {}
    missing_lookup = [path for path in unique_paths if path not in entries]
    if missing_lookup:
        fetched = tree_entries_map(repo_root, missing_lookup, revision)
        entries.update(fetched)
        if snapshot_modes is not None:
            snapshot_modes.update(
                {path: mode for path, (mode, _) in fetched.items() if mode != "040000"}
            )

    chains: dict[str, list[str]] = {}
    active: dict[str, str] = {}
    for start in unique_paths:
        entry = entries.get(start)
        if entry is None or entry[0] == "040000":
            if allow_missing or ignore_invalid:
                continue
            if require_regular:
                raise ValueError(
                    f"Expected a regular file at revision {revision}: {start}"
                )
            raise ValueError(
                f"Rule or policy file does not exist at revision {revision}: {start}"
            )
        mode = entry[0]
        if require_regular and mode not in {"100644", "100755"}:
            if ignore_invalid:
                continue
            raise ValueError(
                f"Expected a regular file at revision {revision}: {start}"
            )
        if mode == "120000":
            chains[start] = [start]
            active[start] = start
        elif mode in {"100644", "100755"}:
            chains[start] = [start]
        else:
            if ignore_invalid:
                continue
            raise ValueError(
                f"Expected a regular file at revision {revision}: {start}"
            )

    hops = 0
    while active:
        hops += 1
        if hops > _MAX_SYMLINK_HOPS:
            if ignore_invalid:
                for start in active:
                    chains.pop(start, None)
                break
            first_target = next(iter(active.values()))
            raise ValueError(f"Cyclic policy symlink: {first_target}")
        if reader is None:
            reader = BaseFileReader(repo_root, revision, exact=True, strict_text=True)
        symlink_oids = [entries[current][1] for current in dict.fromkeys(active.values())]
        blob_texts = reader.read_blobs(symlink_oids)

        next_active: dict[str, str] = {}
        new_targets: set[str] = set()
        for start, current in active.items():
            oid = entries[current][1]
            link = blob_texts.get(oid)
            if link is None:
                if ignore_invalid:
                    chains.pop(start, None)
                    continue
                raise ValueError(
                    f"Invalid UTF-8 or unreadable symlink {current} at revision {revision}"
                )
            if posixpath.isabs(link):
                if ignore_invalid:
                    chains.pop(start, None)
                    continue
                raise ValueError(f"Policy symlink escapes repository: {current}")
            target = posixpath.normpath(
                posixpath.join(posixpath.dirname(current), link)
            )
            try:
                _validate_repo_rel_path(target)
            except ValueError:
                if ignore_invalid:
                    chains.pop(start, None)
                    continue
                raise
            if target in chains[start]:
                if ignore_invalid:
                    chains.pop(start, None)
                    continue
                raise ValueError(f"Cyclic policy symlink: {target}")
            chains[start].append(target)
            next_active[start] = target
            if target not in entries:
                new_targets.add(target)

        if new_targets:
            fetched = tree_entries_map(repo_root, new_targets, revision)
            entries.update(fetched)
            if snapshot_modes is not None:
                snapshot_modes.update(
                    {path: mode for path, (mode, _) in fetched.items() if mode != "040000"}
                )

        still_active: dict[str, str] = {}
        for start, target in next_active.items():
            entry = entries.get(target)
            if entry is None:
                if ignore_invalid:
                    chains.pop(start, None)
                    continue
                raise ValueError(
                    f"Rule or policy file does not exist at revision {revision}: {target}"
                )
            mode = entry[0]
            if mode == "120000":
                still_active[start] = target
            elif mode not in {"100644", "100755"}:
                if ignore_invalid:
                    chains.pop(start, None)
                    continue
                raise ValueError(
                    f"Expected a regular file at revision {revision}: {target}"
                )
        active = still_active

    return {start: tuple(chain) for start, chain in chains.items()}


def read_repository_files_batch(
    repo_root: Path,
    paths: Iterable[str],
    *,
    revision: str | None,
    require_regular: bool = False,
    allow_missing: bool = False,
    tree_entries: dict[str, tuple[str, str]] | None = None,
    snapshot_modes: dict[str, str] | None = None,
    loaded_paths_by_input: dict[str, tuple[str, ...]] | None = None,
    reader: BaseFileReader | None = None,
) -> dict[str, str]:
    """Read multiple repository files with the same safety invariants as ``read_repository_file``."""
    unique_paths = list(dict.fromkeys(paths))
    if not unique_paths:
        return {}

    if revision is None:
        root = repo_root.resolve()
        result: dict[str, str] = {}
        for path in unique_paths:
            _validate_repo_rel_path(path)
            if allow_missing:
                try:
                    target = repo_root / path
                    resolved = target.resolve()
                    if not resolved.is_relative_to(root):
                        raise ValueError(f"Path escapes repository: {path}")
                except (ValueError, RuntimeError) as exc:
                    raise ValueError(str(exc)) from exc
                if not target.is_file():
                    continue
            seen_paths: set[str] = set()
            result[path] = read_repository_file(
                repo_root,
                path,
                revision=None,
                require_regular=require_regular,
                loaded_paths=seen_paths,
            )
            if loaded_paths_by_input is not None:
                loaded_paths_by_input[path] = tuple(sorted(seen_paths))
        return result

    entries = tree_entries if tree_entries is not None else {}
    batch_reader = reader or BaseFileReader(
        repo_root, revision, exact=True, strict_text=True
    )
    chains = resolve_revision_symlinks(
        repo_root,
        unique_paths,
        revision=revision,
        require_regular=require_regular,
        allow_missing=allow_missing,
        tree_entries=entries,
        snapshot_modes=snapshot_modes,
        reader=batch_reader,
    )
    if loaded_paths_by_input is not None:
        loaded_paths_by_input.update(chains)
    if not chains:
        return {}

    terminal_by_input = {start: chain[-1] for start, chain in chains.items()}
    oids = [entries[target][1] for target in terminal_by_input.values()]
    blob_texts = batch_reader.read_blobs(oids)
    result = {}
    for start, target in terminal_by_input.items():
        text = blob_texts.get(entries[target][1])
        if text is None:
            raise ValueError(
                f"Invalid UTF-8 in {target} at revision {revision}"
            )
        result[start] = text
    return result


def read_repository_file(
    repo_root: Path,
    rel_path: str,
    *,
    revision: str | None,
    require_regular: bool = False,
    _seen: frozenset[str] = frozenset(),
    loaded_paths: set[str] | None = None,
    snapshot_modes: dict[str, str] | None = None,
) -> str:
    if Path(rel_path).is_absolute() or ".." in Path(rel_path).parts:
        raise ValueError(f"Unsafe policy path: {rel_path}")
    if rel_path in _seen:
        raise ValueError(f"Cyclic policy symlink: {rel_path}")
    if loaded_paths is not None:
        loaded_paths.add(rel_path)
    if revision is not None:
        try:
            mode = (snapshot_modes or {}).get(rel_path)
            if mode is None:
                entry = subprocess.run(
                    ["git", "ls-tree", revision, "--", f":(literal){rel_path}"],
                    cwd=repo_root,
                    env=clean_git_env(),
                    capture_output=True,
                    check=True,
                    timeout=15,
                )
                mode = entry.stdout.split(b" ", 1)[0].decode("ascii")
            if require_regular and mode not in {"100644", "100755"}:
                raise ValueError(f"Expected a regular file at revision {revision}: {rel_path}")
            if mode and mode not in {"100644", "100755", "120000"}:
                raise ValueError(f"Expected a regular file at revision {revision}: {rel_path}")
            if mode == "120000":
                link = subprocess.run(
                    ["git", "show", f"{revision}:{rel_path}"],
                    cwd=repo_root,
                    env=clean_git_env(),
                    capture_output=True,
                    check=True,
                    timeout=15,
                ).stdout.decode("utf-8")
                if posixpath.isabs(link):
                    raise ValueError(f"Policy symlink escapes repository: {rel_path}")
                target = posixpath.normpath(
                    posixpath.join(posixpath.dirname(rel_path), link)
                )
                return read_repository_file(
                    repo_root,
                    target,
                    revision=revision,
                    _seen=_seen | {rel_path},
                    loaded_paths=loaded_paths,
                    snapshot_modes=snapshot_modes,
                )
            proc = subprocess.run(
                ["git", "show", f"{revision}:{rel_path}"],
                cwd=repo_root,
                env=clean_git_env(),
                check=False,
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(
                f"Cannot read {rel_path} at revision {revision}: {exc}"
            ) from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(
                f"Rule or policy file does not exist at revision {revision}: {rel_path} ({err})"
            )
        try:
            return proc.stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"Invalid UTF-8 in {rel_path} at revision {revision}: {exc}"
            ) from exc

    try:
        target = repo_root / rel_path
        resolved = target.resolve()
        root = repo_root.resolve()
        if require_regular and (resolved != root / rel_path or not target.is_file()):
            raise ValueError(f"Expected a regular file: {rel_path}")
        if not resolved.is_relative_to(root):
            raise ValueError(f"Path escapes repository: {rel_path}")
    except (ValueError, RuntimeError) as exc:
        raise ValueError(str(exc)) from exc
    if not target.is_file():
        raise ValueError(f"Policy or rule details file does not exist: {rel_path}")
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Cannot read policy file {target}: {exc}") from exc


def compute_changed_lines(base_text: str, current_text: str) -> set[int]:
    if base_text == current_text:
        return set()
    base_lines = base_text.splitlines()
    current_lines = current_text.splitlines()
    matcher = difflib.SequenceMatcher(None, base_lines, current_lines)
    changed: set[int] = set()
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in {"replace", "insert"}:
            changed.update(range(j1 + 1, j2 + 1))
    return changed


_compute_changed_lines = compute_changed_lines
