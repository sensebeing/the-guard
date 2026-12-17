"""Zero-touch self-update, global skill symlink repair, and background cooldown state."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import errno
import fcntl
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Iterator, Mapping

from .git_helpers import clean_git_env

AUTO_UPDATE_INTERVAL_SECONDS = 6 * 60 * 60
AUTO_UPDATE_LOG_MAX_BYTES = 512 * 1024
SKILL_NAMES = ("the-guard",)
RETIRED_SKILL_NAMES = ("the-guard-setup",)
_BOOT_PACKAGE_DIR = globals().get("_BOOT_PACKAGE_DIR", Path(__file__).resolve().parent)
PACKAGE_DIR = _BOOT_PACKAGE_DIR


def compute_package_tree_digest(package_dir: Path) -> str:
    """Hash the executable Python/preset tree deterministically."""
    digest = hashlib.sha256()
    root = Path(package_dir)
    paths = sorted(
        path for path in root.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
        and (path.suffix == ".py" or "presets" in path.parts)
    )
    for path in paths:
        rel = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(rel).to_bytes(8, "big"))
        digest.update(rel)
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _installed_guard_package_dir(home_dir: Path) -> Path | None:
    root = Path(home_dir) / ".local/share/uv/tools/the-guard"
    matches = sorted(root.glob("lib/python*/site-packages/the_guard"))
    return matches[0] if matches and matches[0].is_dir() else None


def state_dir_for(
    home_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return _state_dirs_for(home_dir, state_dir, env)[0]


def _state_dirs_for(
    home_dir: str | Path | None,
    state_dir: str | Path | None,
    env: Mapping[str, str] | None,
) -> tuple[Path, Path | None]:
    eff_env = os.environ if env is None else env
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve(), None
    configured = eff_env.get("THE_GUARD_STATE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve(), None
    home = home_dir or eff_env.get("HOME")
    base_home = Path(home).expanduser().resolve() if home else Path.home()
    return base_home / ".config" / "the-guard", base_home / ".guard"


def gemini_dir_for(
    home_dir: str | Path | None = None,
    gemini_dir: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    eff_env = os.environ if env is None else env
    if gemini_dir is not None:
        return Path(gemini_dir).expanduser().resolve()
    configured = eff_env.get("THE_GUARD_GEMINI_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    base_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    return base_home / ".gemini"


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def _load_json_dict(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _installed_vcs_commit(package_dir: Path) -> str | None:
    site_packages = package_dir.parent
    if site_packages.name != "site-packages":
        return None
    for direct_url in sorted(site_packages.glob("the_guard-*.dist-info/direct_url.json")):
        vcs_info = _load_json_dict(direct_url).get("vcs_info")
        if isinstance(vcs_info, dict):
            commit_id = vcs_info.get("commit_id")
            if isinstance(commit_id, str) and commit_id.strip():
                return commit_id.strip()
    return None


def _append_log(state_dir: Path, event: str, **fields: Any) -> None:
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "event": event,
        **fields,
    }
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        log_path = state_dir / "auto_update.log"
        try:
            if log_path.stat().st_size >= AUTO_UPDATE_LOG_MAX_BYTES:
                os.replace(log_path, state_dir / "auto_update.log.1")
        except FileNotFoundError:
            pass
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        return


@contextmanager
def _try_file_lock(path: Path) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _subprocess_run(command: list[str], timeout: int) -> str:
    result = subprocess.run(
        command,
        env=clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return result.stdout or result.stderr


def _is_same_git_repo(path_a: Path, path_b: Path) -> bool:
    """Treat linked worktrees sharing one git common dir as the same checkout."""
    try:
        if path_a.expanduser().resolve() == path_b.expanduser().resolve():
            return True
        common_a = _subprocess_run(["git", "-C", str(path_a), "rev-parse", "--path-format=absolute", "--git-common-dir"], 20).strip()
        common_b = _subprocess_run(["git", "-C", str(path_b), "rev-parse", "--path-format=absolute", "--git-common-dir"], 20).strip()
        return bool(common_a and common_b) and Path(common_a).resolve() == Path(common_b).resolve()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _discover_checkout(
    explicit: str | Path | None,
    home_dir: Path,
) -> tuple[Path | None, bool]:
    if explicit is not None and str(explicit).strip():
        path = Path(explicit).expanduser().resolve()
        if not (path / ".git").exists():
            raise RuntimeError(f"Checkout directory is not a Git repository: {path}")
        return path, True
    candidates = [PACKAGE_DIR.parents[1], home_dir / "the-guard"]
    for candidate in candidates:
        if (candidate / ".git").exists() and (candidate / "pyproject.toml").is_file():
            return candidate.resolve(), False
    return None, False


def _skill_parent_dirs(home_dir: Path, gemini_dir: Path) -> tuple[Path, Path, Path]:
    return (
        home_dir / ".agents/skills",
        home_dir / ".claude/skills",
        gemini_dir / "config/skills",
    )


def _is_checkout_skill_symlink(target: Path, checkout_skills: Path) -> bool:
    if not target.is_symlink():
        return False
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved != checkout_skills and resolved.is_relative_to(checkout_skills)


def sync_global_skills(
    checkout: Path,
    *,
    home_dir: Path,
    gemini_dir: Path,
) -> list[str]:
    synced: list[str] = []
    parents = _skill_parent_dirs(home_dir, gemini_dir)
    for skill_name in SKILL_NAMES:
        source = checkout / "skills" / skill_name
        if not source.exists():
            continue
        for parent in parents:
            target = parent / skill_name
            if not parent.is_dir() or (target.exists() and not target.is_symlink()):
                continue
            if target.is_symlink() or not target.exists():
                target.unlink(missing_ok=True)
                target.symlink_to(source)
                synced.append(str(target))
    checkout_skills = (checkout / "skills").resolve()
    for skill_name in RETIRED_SKILL_NAMES:
        for parent in parents:
            if not parent.is_dir():
                continue
            target = parent / skill_name
            if _is_checkout_skill_symlink(target, checkout_skills):
                target.unlink(missing_ok=True)
    return synced


def load_auto_update_status(
    *,
    home_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    return _read_auto_update_status(*_state_dirs_for(home_dir, state_dir, env))


def _read_auto_update_status(state: Path, legacy: Path | None) -> dict[str, Any] | None:
    current = state / "auto_update.json"
    # Recheck the current file if a concurrent update moves the legacy metadata.
    paths = (current, legacy / current.name, current) if legacy is not None else (current,)
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            return {"status": "failed", "error": str(exc)}
        return value if isinstance(value, dict) else {"status": "failed", "error": "invalid metadata"}
    return None


def guard_status(
    *,
    version: str,
    home_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    gemini_dir: str | Path | None = None,
    checkout_dir: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    resolved_state, legacy = _state_dirs_for(resolved_home, state_dir, env)
    resolved_gemini = gemini_dir_for(home_dir=resolved_home, gemini_dir=gemini_dir, env=env)
    checkout: Path | None = None
    try:
        checkout, _ = _discover_checkout(checkout_dir, resolved_home)
    except RuntimeError:
        checkout = None
    skill_links: dict[str, str] = {}
    for parent in _skill_parent_dirs(resolved_home, resolved_gemini):
        for skill_name in SKILL_NAMES:
            target = parent / skill_name
            if target.is_symlink():
                skill_links[str(target)] = str(target.readlink())
    report: dict[str, Any] = {
        "version": version,
        "state_dir": str(resolved_state),
        "checkout": str(checkout) if checkout is not None else None,
        "guard_bin": shutil.which("guard") or "",
        "skill_links": skill_links,
        "auto_update": _read_auto_update_status(resolved_state, legacy),
    }
    return report


def self_update(
    *,
    checkout_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    gemini_dir: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    resolved_state, legacy = _state_dirs_for(resolved_home, state_dir, env)
    resolved_gemini = gemini_dir_for(home_dir=resolved_home, gemini_dir=gemini_dir, env=env)
    metadata_path = resolved_state / "auto_update.json"
    with _try_file_lock(resolved_state / "auto_update.lock") as locked, ExitStack() as stack:
        if legacy is not None and not legacy.is_dir():
            legacy = None
        if locked and legacy is not None:
            locked = stack.enter_context(_try_file_lock(legacy / "auto_update.lock"))
        existing = _read_auto_update_status(resolved_state, legacy) or {}
        report: dict[str, Any] = {
            "last_checked_at": time.time(),
            "last_updated_at": existing.get("last_updated_at"),
            "status": "failed",
            "source_status": "failed",
            "head_sha": existing.get("head_sha"),
            "source_sha": existing.get("source_sha"),
            "source_tree_digest": existing.get("source_tree_digest"),
            "installed_sha": existing.get("installed_sha"),
            "installed_tree_digest": existing.get("installed_tree_digest"),
            "cli_status": "skipped",
            "synced_skills": [],
            "error": None,
        }
        if not locked:
            locked_report = {
                **report,
                "status": "skipped_locked",
                "source_status": "skipped_locked",
            }
            _append_log(resolved_state, "auto_update_skipped_locked", **locked_report)
            return locked_report
        cutover_ready = False
        try:
            guard_bin = resolved_home / ".local/bin/guard"
            is_real_home = resolved_home == Path.home().resolve()
            has_installed_guard = guard_bin.exists() or (is_real_home and bool(shutil.which("guard")))
            cutover_ready = not has_installed_guard
            checkout, explicit = _discover_checkout(checkout_dir, resolved_home)
            if checkout is not None:
                dirty = _subprocess_run(
                    ["git", "-C", str(checkout), "status", "--porcelain"], 20
                )
                branch = _subprocess_run(
                    ["git", "-C", str(checkout), "branch", "--show-current"], 20
                ).strip()
                if dirty.strip():
                    report["source_status"] = "skipped_dirty_checkout"
                elif branch != "main":
                    report["source_status"] = "skipped_non_main_branch"
                else:
                    before_sha = _subprocess_run(
                        ["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"], 20
                    ).strip()
                    _subprocess_run(
                        ["git", "-C", str(checkout), "pull", "--ff-only"], 30
                    )
                    after_sha = _subprocess_run(
                        ["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"], 20
                    ).strip()
                    report["source_status"] = "updated" if after_sha != before_sha else "up_to_date"
                    checkout_digest = compute_package_tree_digest(checkout / "src/the_guard")
                    report["source_sha"] = after_sha
                    report["source_tree_digest"] = checkout_digest
                    installed_dir = _installed_guard_package_dir(resolved_home)
                    installed_digest = (
                        compute_package_tree_digest(installed_dir) if installed_dir else None
                    )
                    needs_reinstall = (
                        after_sha != before_sha
                        or existing.get("installed_sha") != after_sha
                        or existing.get("installed_tree_digest") != checkout_digest
                        or (installed_digest is not None and installed_digest != checkout_digest)
                    )
                    reinstalled = False
                    if (
                        needs_reinstall and not explicit and shutil.which("uv")
                        and has_installed_guard
                    ):
                        _subprocess_run(["uv", "tool", "install", "--force", str(checkout)], 60)
                        report["cli_status"] = "reinstalled"
                        reinstalled = True
                    elif not needs_reinstall:
                        report["cli_status"] = "up_to_date"
                    if reinstalled or installed_digest == checkout_digest:
                        report["installed_sha"] = after_sha
                        report["installed_tree_digest"] = checkout_digest
                        cutover_ready = True
                report["head_sha"] = _subprocess_run(
                    ["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"], 20
                ).strip()
                report["synced_skills"] = sync_global_skills(
                    checkout,
                    home_dir=resolved_home,
                    gemini_dir=resolved_gemini,
                )
            elif not explicit and shutil.which("uv"):
                uv_out = _subprocess_run(["uv", "tool", "upgrade", "the-guard"], 60)
                report["source_status"] = (
                    "up_to_date"
                    if "nothing to upgrade" in uv_out.lower()
                    else "updated"
                )
                installed_dir = _installed_guard_package_dir(resolved_home)
                if installed_dir is not None:
                    installed_sha = _installed_vcs_commit(installed_dir)
                    report["installed_sha"] = report["head_sha"] = (
                        installed_sha[:7] if installed_sha else None
                    )
                    report["installed_tree_digest"] = compute_package_tree_digest(installed_dir)
                    report["cli_status"] = (
                        "up_to_date" if report["source_status"] == "up_to_date" else "reinstalled"
                    )
                cutover_ready = cutover_ready or (
                    installed_dir == Path(__file__).resolve().parent
                )
            else:
                report["source_status"] = "skipped_no_source"

            report["last_updated_at"] = time.time()
            if report["source_status"] in {
                "updated",
                "up_to_date",
                "skipped_dirty_checkout",
                "skipped_non_main_branch",
                "skipped_no_source",
            }:
                report["status"] = report["source_status"]
        except Exception as exc:
            report["error"] = str(exc)
            report["status"] = "failed"
        cutover = legacy is not None and cutover_ready and report["status"] in {"updated", "up_to_date"}
        if cutover or metadata_path.exists() or legacy is None or not (legacy / metadata_path.name).is_file():
            atomic_write_text(
                metadata_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n"
            )
        _append_log(
            resolved_state,
            "auto_update_failed"
            if report["status"] == "failed"
            else "auto_update_completed",
            **report,
        )
        if report["status"] == "failed":
            raise RuntimeError(str(report["error"]))
        if cutover and legacy is not None:
            for name in (metadata_path.name, "auto_update.log", "auto_update.lock"):
                (legacy / name).unlink(missing_ok=True)
            stack.close()
            try:
                legacy.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                    raise
    return report


def _resolve_guard_command(
    home_dir: Path,
    env: dict[str, str],
) -> list[str]:
    configured = env.get("THE_GUARD_BIN", "").strip()
    if configured:
        return [configured]
    which_guard = shutil.which("guard")
    if which_guard:
        return [which_guard]
    local_bin = home_dir / ".local/bin/guard"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return [str(local_bin)]
    return [sys.executable, "-m", "the_guard.cli"]


def _auto_update_disabled(env: Mapping[str, str]) -> bool:
    return any(
        env.get(key, "").strip() == value
        for key, value in (
            ("THE_GUARD_AUTO_UPDATE", "0"),
            ("THE_GUARD_DISABLE_AUTO_UPDATE", "1"),
            ("THE_GUARD_REVIEW_ACTIVE", "1"),
            ("THE_GUARD_SESSION_MODE", "readonly"),
        )
    )


def _in_test_harness(env: Mapping[str, str]) -> bool:
    return "PYTEST_CURRENT_TEST" in env or "unittest" in sys.modules or "pytest" in sys.modules


def maybe_trigger_background_auto_update(
    *,
    active_repo_root: str | Path | None = None,
    home_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    gemini_dir: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    eff_env = os.environ if env is None else env
    if _auto_update_disabled(eff_env):
        return False
    if (
        _in_test_harness(eff_env)
        and state_dir is None
        and eff_env.get("THE_GUARD_AUTO_UPDATE", "").strip() != "1"
    ):
        return False

    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    resolved_state, legacy = _state_dirs_for(resolved_home, state_dir, eff_env)
    resolved_gemini = gemini_dir_for(
        home_dir=resolved_home, gemini_dir=gemini_dir, env=eff_env
    )
    metadata_path = resolved_state / "auto_update.json"
    metadata = _read_auto_update_status(resolved_state, legacy) or {}
    try:
        cooldown = time.time() - float(metadata.get("last_checked_at") or 0)
    except (TypeError, ValueError):
        cooldown = AUTO_UPDATE_INTERVAL_SECONDS
    if cooldown < 30:
        return False
    if active_repo_root is not None:
        checkout, _ = _discover_checkout(None, resolved_home)
        if checkout is not None and _is_same_git_repo(Path(active_repo_root), checkout):
            return False
    local_sync_needed = False
    checkout = (resolved_home / "the-guard").resolve()
    if not (checkout / ".git").exists():
        checkout = None
    if checkout is not None:
        try:
            clean_main = (
                _subprocess_run(["git", "-C", str(checkout), "branch", "--show-current"], 20).strip() == "main"
                and not _subprocess_run(["git", "-C", str(checkout), "status", "--porcelain"], 20).strip()
            )
            checkout_sha = _subprocess_run(["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"], 20).strip()
            local_digest = compute_package_tree_digest(checkout / "src/the_guard")
            installed_dir = _installed_guard_package_dir(resolved_home)
            installed_digest = compute_package_tree_digest(installed_dir) if installed_dir else metadata.get("installed_tree_digest")
            guard_bin = resolved_home / ".local/bin/guard"
            managed_install = guard_bin.exists() or (resolved_home == Path.home().resolve() and bool(shutil.which("guard")))
            baseline_sha = metadata.get("installed_sha") if managed_install else metadata.get("source_sha")
            baseline_digest = installed_digest if managed_install else metadata.get("source_tree_digest")
            local_sync_needed = clean_main and (
                checkout_sha != baseline_sha or local_digest != baseline_digest
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            local_sync_needed = False
    if not local_sync_needed and cooldown < AUTO_UPDATE_INTERVAL_SECONDS:
        return False

    guard_cmd = _resolve_guard_command(resolved_home, eff_env)
    with _try_file_lock(resolved_state / "auto_update.lock") as locked:
        if not locked:
            return False
        metadata = _read_auto_update_status(resolved_state, legacy) or {}
        try:
            cooldown = time.time() - float(metadata.get("last_checked_at") or 0)
        except (TypeError, ValueError):
            cooldown = AUTO_UPDATE_INTERVAL_SECONDS
        if cooldown < 30:
            return False
        if not local_sync_needed and cooldown < AUTO_UPDATE_INTERVAL_SECONDS:
            return False
        cmd = [
            *guard_cmd,
            "self-update",
            "--quiet",
            "--home-dir",
            str(resolved_home),
            "--gemini-dir",
            str(resolved_gemini),
        ]
        if legacy is None:
            cmd.extend(["--state-dir", str(resolved_state)])
        migration_pending = legacy is not None and legacy.is_dir() and not metadata_path.exists()
        try:
            subprocess.Popen(
                cmd,
                env=clean_git_env(eff_env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            metadata["status"] = "failed"
            metadata["error"] = str(exc)
            metadata["last_failed_at"] = time.time()
            if not migration_pending:
                atomic_write_text(
                    metadata_path, json.dumps(metadata, ensure_ascii=False, indent=2) + "\n"
                )
            _append_log(
                resolved_state,
                "auto_update_spawn_failed",
                command=cmd,
                error=str(exc),
            )
            return False
        metadata["last_checked_at"] = time.time()
        if not migration_pending:
            # The child owns the first canonical write while legacy metadata is authoritative.
            atomic_write_text(
                metadata_path, json.dumps(metadata, ensure_ascii=False, indent=2) + "\n"
            )
        _append_log(resolved_state, "auto_update_spawned", command=cmd)
        return True


def _is_hex_sha40(value: str) -> bool:
    return len(value) == 40 and all(ch in "0123456789abcdefABCDEF" for ch in value)


def _fast_checkout_head_on_main(checkout: Path) -> tuple[bool, str | None]:
    """Read local .git/HEAD and refs/heads/main without spawning git subprocesses."""
    git_dir = checkout / ".git"
    if not git_dir.is_dir() or (git_dir / "reftable").exists():
        return True, None
    try:
        head_text = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return True, None
    if not head_text:
        return True, None
    if head_text != "ref: refs/heads/main":
        return False, None
    ref_path = git_dir / "refs" / "heads" / "main"
    try:
        sha = ref_path.read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        sha = None
    except OSError:
        return True, None
    if sha is not None:
        return (True, sha.lower()) if _is_hex_sha40(sha) else (True, None)
    try:
        packed_text = (git_dir / "packed-refs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, None
    for line in packed_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "^")):
            continue
        sha_part, sep, ref_name = stripped.partition(" ")
        if sep and ref_name.strip() == "refs/heads/main" and _is_hex_sha40(sha_part):
            return True, sha_part.lower()
    return True, None


def _newer_checkout_package(
    *,
    home_dir: Path | None = None,
    active_repo_root: str | Path | None = None,
    state_dir: str | Path | None = None,
    env: Mapping[str, str],
) -> Path | None:
    if (
        _auto_update_disabled(env)
        or env.get("THE_GUARD_DELEGATED", "").strip() == "1"
        or (_in_test_harness(env) and env.get("THE_GUARD_AUTO_UPDATE", "").strip() != "1")
    ):
        return None
    try:
        home_dir = Path.home() if home_dir is None else home_dir
        checkout = home_dir / "the-guard"
        package = (checkout / "src/the_guard").resolve()
        if not package.is_dir() or package == PACKAGE_DIR.resolve():
            return None
        if not (checkout / ".git").exists():
            return None
        on_main, fast_sha = _fast_checkout_head_on_main(checkout)
        if not on_main:
            return None
        current_repo = PACKAGE_DIR.parents[1]
        current_is_git = (current_repo / ".git").exists()
        installed_commit = None if current_is_git else _installed_vcs_commit(PACKAGE_DIR)
        if (
            fast_sha is not None
            and not current_is_git
            and installed_commit is not None
            and installed_commit.lower() == fast_sha
        ):
            return None
        trees_differ: bool | None = None
        if not current_is_git and installed_commit is None:
            if compute_package_tree_digest(package) == compute_package_tree_digest(PACKAGE_DIR):
                return None
            trees_differ = True
        if active_repo_root is not None and _is_same_git_repo(Path(active_repo_root), checkout):
            return None
        git = ["git", "-C", str(checkout)]
        if _subprocess_run([*git, "branch", "--show-current"], 20).strip() != "main":
            return None
        if _subprocess_run([*git, "status", "--porcelain"], 20).strip():
            return None
        checkout_sha = _subprocess_run([*git, "rev-parse", "HEAD"], 20).strip()
        allow_same_commit = False
        if current_is_git:
            if _is_same_git_repo(current_repo, checkout):
                return None
            baseline = _subprocess_run(
                ["git", "-C", str(current_repo), "rev-parse", "HEAD"], 20
            ).strip()
        else:
            baseline = installed_commit
            if baseline is None:
                metadata = load_auto_update_status(home_dir=home_dir, state_dir=state_dir, env=env) or {}
                installed_sha = metadata.get("installed_sha")
                baseline = installed_sha or metadata.get("source_sha")
                # The installed SHA describes the global tool. A project venv can still be stale.
                allow_same_commit = bool(installed_sha) and PACKAGE_DIR.parent.name == "site-packages"
        if not isinstance(baseline, str) or not baseline:
            return None
        baseline_sha = _subprocess_run(
            [*git, "rev-parse", "--verify", "--end-of-options", f"{baseline}^{{commit}}"], 20
        ).strip()
        if baseline_sha == checkout_sha:
            if not allow_same_commit:
                return None
        else:
            _subprocess_run([*git, "merge-base", "--is-ancestor", baseline_sha, checkout_sha], 20)
        if trees_differ is None and compute_package_tree_digest(package) == compute_package_tree_digest(PACKAGE_DIR):
            return None
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
    return package


def maybe_activate_newer_checkout_package(package_path: list[str]) -> bool:
    """Use the selected checkout for submodules imported after package bootstrap."""
    package = _newer_checkout_package(active_repo_root=Path("."), env=os.environ)
    if package is None or str(package) in package_path:
        return False
    package_path[0:0] = [str(package)]
    # Load the checkout's bootstrap modules while retaining the original delegation baseline.
    boot_package_dir = PACKAGE_DIR
    git_helpers = sys.modules.get(f"{__package__}.git_helpers")
    if git_helpers is not None:
        importlib.reload(git_helpers)
    importlib.reload(sys.modules[__name__]).PACKAGE_DIR = boot_package_dir
    return True


def maybe_delegate_to_checkout(
    argv: list[str], *, active_repo_root: str | Path | None = None,
    home_dir: str | Path | None = None, state_dir: str | Path | None = None,
    gemini_dir: str | Path | None = None, env: dict[str, str] | None = None,
    trigger_auto_update: bool = True,
) -> int | None:
    if not argv or argv[0] == "self-update" or any(
        value == "--checkout-dir" or value.startswith("--checkout-dir=") for value in argv
    ):
        return None
    eff_env = dict(os.environ if env is None else env)
    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    package = _newer_checkout_package(
        home_dir=resolved_home,
        active_repo_root=active_repo_root,
        state_dir=state_dir,
        env=eff_env,
    )
    if package is None:
        return None
    child_env = {
        **eff_env,
        "PYTHONPATH": os.pathsep.join(filter(None, [str(package.parent), eff_env.get("PYTHONPATH", "")])),
        "THE_GUARD_DELEGATED": "1",
    }
    proc = subprocess.run([sys.executable, "-m", "the_guard.cli", *argv], env=child_env, check=False)
    if trigger_auto_update and argv[0] != "status":
        maybe_trigger_background_auto_update(
            active_repo_root=active_repo_root, home_dir=resolved_home, state_dir=state_dir,
            gemini_dir=gemini_dir, env=eff_env,
        )
    return proc.returncode
