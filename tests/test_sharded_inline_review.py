"""Regression tests for full-mode small diff inlining and large-diff Map-Reduce sharded review."""

from __future__ import annotations

import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from architecture_review_support import ArchitectureReviewTestCase, _git
from the_guard.config import load_config
from the_guard.policy import load_policy
from the_guard.review.contract import (
    BlockingFinding,
    ReviewOutput,
    ReviewScope,
    SubmoduleChange,
)
from the_guard.review.engine import run_architecture_review
from the_guard.review.prompt import (
    _render_bounded_diff_section,
    build_review_prompt,
    build_shard_review_prompt,
    build_shard_synthesis_prompt,
    partition_review_shards,
)
from the_guard.review.provider import (
    codex_isolation_scope_key,
    codex_shard_scope_key,
    isolated_codex_home,
)
from the_guard.review.repository import (
    collect_review_scope,
    load_review_session,
    load_valid_receipt,
)
from the_guard.review.session import (
    ReviewRunLogger,
    is_valid_codex_home_key,
    worktree_session_key,
)


def _setup_multi_module_repo(
    test_case: ArchitectureReviewTestCase,
    tmp: Path,
    *,
    module_file_counts: dict[str, int],
    include_foundation_deps: bool = True,
    unbound_files: int = 0,
    modify_root_contracts: bool = False,
) -> Path:
    repo, _ = test_case._init_repo(tmp)
    modules = []
    module_names = sorted(module_file_counts)
    has_foundation = "services/foundation" in module_file_counts
    for mod in module_names:
        is_foundation = mod == "services/foundation"
        deps = (
            ["services/foundation"]
            if (include_foundation_deps and has_foundation and not is_foundation)
            else []
        )
        modules.append(
            {
                "path": mod,
                "layer": "foundation" if is_foundation else "domain",
                "dependencies": deps,
                "role": f"Owner of {mod}",
            }
        )
        (repo / mod).mkdir(parents=True, exist_ok=True)
        (repo / mod / "AGENTS.md").write_text(
            f"# Boundary for {mod}\nUNIQUE_BOUNDARY_MARKER_{mod.replace('/', '_')}\n",
            encoding="utf-8",
        )
    (repo / "ARCHITECTURE.md").write_text("# Root Architecture\n", encoding="utf-8")
    (repo / ".guard").mkdir(exist_ok=True)
    (repo / ".guard/config.json").write_text(
        json.dumps(
            {
                "topology": {
                    "architecture_docs": ["ARCHITECTURE.md"],
                    "layers": {
                        "foundation": ["foundation"],
                        "domain": ["foundation", "domain"],
                    },
                    "modules": modules,
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "declare modules")
    _git(repo, "update-ref", "refs/remotes/origin/main", _git(repo, "rev-parse", "HEAD"))

    for mod, count in sorted(module_file_counts.items()):
        for idx in range(count):
            file_path = repo / mod / f"file_{idx:02d}.py"
            file_path.write_text(
                f"MODULE = {mod!r}\nVALUE_{idx} = {idx}\n",
                encoding="utf-8",
            )
    for idx in range(unbound_files):
        file_path = repo / "scripts" / f"helper_{idx:02d}.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(f"SCRIPT_VAL = {idx}\n", encoding="utf-8")
    if modify_root_contracts:
        (repo / "ARCHITECTURE.md").write_text(
            "# Root Architecture\nUpdated root blueprint.\n", encoding="utf-8"
        )
        cfg = json.loads((repo / ".guard/config.json").read_text(encoding="utf-8"))
        cfg["review"] = {"project_title": "Sharded Repo"}
        (repo / ".guard/config.json").write_text(
            json.dumps(cfg, indent=2), encoding="utf-8"
        )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "branch changes across modules")
    return repo


class ShardedInlineReviewTests(ArchitectureReviewTestCase):
    # Counterexample 1: Concurrent threads calling ReviewRunLogger must not collide on
    # run_id, corrupt index.jsonl, or overwrite latest*.json from intermediate shards.
    def test_concurrent_run_logger_unique_ids_intact_index_and_latest_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_dir = root / "logs"
            log_dir.mkdir(parents=True)
            env = {"THE_GUARD_REVIEW_LOG_DIR": str(log_dir)}
            worktree_key = worktree_session_key(root, "topic")
            sentinel = json.dumps({"sentinel": "preserve-me"}) + "\n"
            (log_dir / "latest.json").write_text(sentinel, encoding="utf-8")
            (log_dir / f"latest-{worktree_key}.json").write_text(sentinel, encoding="utf-8")

            barrier = threading.Barrier(4)

            def run_shard_logger(shard_idx: int) -> tuple[str, Path, Path, Path]:
                barrier.wait(timeout=5.0)
                logger = ReviewRunLogger(
                    root,
                    worktree_path=root,
                    branch="topic",
                    provider="codex",
                    mode="full",
                    merge_base="a" * 40,
                    head_sha="b" * 40,
                    patch_digest="c" * 64,
                    reviewable_file_count=32,
                    prompt=f"Shard {shard_idx} prompt",
                    env=env,
                    update_latest=False,
                    run_tag=f"s{shard_idx}",
                )
                logger.append_stream_chunk("stdout", json.dumps({"shard": shard_idx}) + "\n")
                barrier.wait(timeout=5.0)
                logger.finish(status="completed", verdict="GO", summary=f"Shard {shard_idx} GO")
                return logger.run_id, logger.meta_path, logger.prompt_path, logger.events_path

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(run_shard_logger, range(1, 5)))

            run_ids = [r[0] for r in results]
            meta_paths = [r[1] for r in results]
            prompt_paths = [r[2] for r in results]
            events_paths = [r[3] for r in results]
            self.assertEqual(len(set(run_ids)), 4)
            self.assertEqual(len(set(meta_paths)), 4)
            self.assertEqual(len(set(prompt_paths)), 4)
            self.assertEqual(len(set(events_paths)), 4)
            for path in (*meta_paths, *prompt_paths, *events_paths):
                self.assertTrue(path.is_file())

            index_lines = (log_dir / "index.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(index_lines), 4)
            parsed = [json.loads(line) for line in index_lines]
            self.assertEqual({entry["run_id"] for entry in parsed}, set(run_ids))

            # Intermediate shard runs with update_latest=False must not clobber latest*.json
            self.assertEqual((log_dir / "latest.json").read_text(encoding="utf-8"), sentinel)
            self.assertEqual(
                (log_dir / f"latest-{worktree_key}.json").read_text(encoding="utf-8"),
                sentinel,
            )

            # Final synthesis run with update_latest=True atomically updates latest*.json
            synth_logger = ReviewRunLogger(
                root,
                worktree_path=root,
                branch="topic",
                provider="codex",
                mode="full",
                merge_base="a" * 40,
                head_sha="b" * 40,
                patch_digest="c" * 64,
                reviewable_file_count=32,
                prompt="Synthesis prompt",
                env=env,
                update_latest=True,
                run_tag="synth",
            )
            synth_logger.finish(status="completed", verdict="GO", summary="Synthesis GO")
            latest_global = json.loads((log_dir / "latest.json").read_text(encoding="utf-8"))
            latest_wt = json.loads(
                (log_dir / f"latest-{worktree_key}.json").read_text(encoding="utf-8")
            )
            self.assertEqual(latest_global["run_id"], synth_logger.run_id)
            self.assertEqual(latest_wt["run_id"], synth_logger.run_id)
            self.assertEqual(len((log_dir / "index.jsonl").read_text(encoding="utf-8").splitlines()), 5)

    # Counterexample 2: Per-shard Codex home keys must be valid 16-hex, mutually distinct,
    # and allow concurrent isolated_codex_home entry without lock contention.
    def test_codex_shard_scope_keys_valid_distinct_and_lock_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source_codex = root / "codex_src"
            source_codex.mkdir()
            (source_codex / "auth.json").write_text('{"token":"ok"}', encoding="utf-8")
            (source_codex / "config.toml").write_text('model = "o3"\n', encoding="utf-8")
            common_dir = root / "common.git"
            common_dir.mkdir()
            worktree = root / "wt"
            worktree.mkdir()
            env = {"CODEX_HOME": str(source_codex)}

            base_key = codex_isolation_scope_key(worktree, "topic", env)
            self.assertTrue(is_valid_codex_home_key(base_key))

            shard_keys = [codex_shard_scope_key(base_key, idx) for idx in range(1, 9)]
            self.assertEqual(len(set(shard_keys)), 8)
            for key in shard_keys:
                self.assertTrue(is_valid_codex_home_key(key))
                self.assertNotEqual(key, base_key)
            # Deterministic across repeated calls
            self.assertEqual(
                shard_keys,
                [codex_shard_scope_key(base_key, idx) for idx in range(1, 9)],
            )

            # 4 concurrent threads enter isolated_codex_home simultaneously; if any pair
            # fell back to the same lock directory, the barrier inside would time out.
            barrier = threading.Barrier(4)

            def enter_isolated(idx: int) -> Path:
                key = codex_shard_scope_key(base_key, idx)
                with isolated_codex_home(
                    common_dir,
                    worktree_path=worktree,
                    branch="topic",
                    env=env,
                    scope_key=key,
                ) as home_dir:
                    barrier.wait(timeout=5.0)
                    return home_dir

            with ThreadPoolExecutor(max_workers=4) as pool:
                homes = list(pool.map(enter_isolated, range(1, 5)))
            self.assertEqual(len(set(homes)), 4)
            self.assertEqual(
                {h.name for h in homes},
                {codex_shard_scope_key(base_key, idx) for idx in range(1, 5)},
            )

    # Counterexample 3: Deterministic sharding guarantees exact disjoint cover, no torn
    # modules, shared context identification, and refuses single-module / submodule / disabled cases.
    def test_partition_review_shards_cover_module_integrity_and_opt_out_guards(self) -> None:
        # 3a. 36 files across 4 modules (including foundation depended on by 3 domain modules) + root contracts
        with tempfile.TemporaryDirectory() as td:
            repo = _setup_multi_module_repo(
                self,
                Path(td),
                module_file_counts={
                    "services/foundation": 6,
                    "services/alpha": 10,
                    "services/beta": 10,
                    "services/gamma": 10,
                },
                unbound_files=2,
                modify_root_contracts=True,
            )
            scope = collect_review_scope(repo)
            config = load_config(repo, revision=scope.head_sha)
            shards = partition_review_shards(repo, scope, config)
            self.assertGreaterEqual(len(shards), 2)
            self.assertLessEqual(len(shards), 4)

            all_owned = [p for s in shards for p in s.owned_files]
            self.assertEqual(len(all_owned), len(set(all_owned)))
            self.assertEqual(set(all_owned), set(scope.reviewable_files))

            # Same module files never split across shards
            for mod in ("services/foundation", "services/alpha", "services/beta", "services/gamma"):
                owners = [
                    s.index
                    for s in shards
                    if any(f.startswith(f"{mod}/") for f in s.owned_files)
                ]
                self.assertEqual(len(owners), 1, f"Module {mod} was split across shards {owners}")

            # Non-foundation shards see foundation tier-0 files and .guard/config.json in shared_context_files
            foundation_shard = next(s for s in shards if "services/foundation" in s.modules)
            for s in shards:
                if s.index != foundation_shard.index:
                    self.assertIn("services/foundation/file_00.py", s.shared_context_files)
                else:
                    self.assertNotIn("services/foundation/file_00.py", s.shared_context_files)
                if ".guard/config.json" not in s.owned_files:
                    self.assertIn(".guard/config.json", s.shared_context_files)

            # Shard prompt only includes boundary docs for its own modules, not distant shards
            alpha_shard = next(s for s in shards if "services/alpha" in s.modules)
            alpha_prompt = build_shard_review_prompt(repo, scope, alpha_shard, config=config)
            self.assertIn("UNIQUE_BOUNDARY_MARKER_services_alpha", alpha_prompt)
            for mod in ("services/beta", "services/gamma"):
                if mod not in alpha_shard.modules:
                    self.assertNotIn(
                        f"UNIQUE_BOUNDARY_MARKER_{mod.replace('/', '_')}", alpha_prompt
                    )
            self.assertIn("Full Branch Compact File Inventory", alpha_prompt)

            # Disabled via THE_GUARD_SHARD_MIN_FILES=0
            self.assertEqual(
                partition_review_shards(repo, scope, config, env={"THE_GUARD_SHARD_MIN_FILES": "0"}),
                (),
            )
            # Disabled when submodule_changes is non-empty
            sub_scope = ReviewScope(
                base_ref=scope.base_ref,
                merge_base=scope.merge_base,
                head_sha=scope.head_sha,
                changed_files=scope.changed_files,
                reviewable_files=scope.reviewable_files,
                submodule_changes=(SubmoduleChange("vendor/sub", "1" * 40, "2" * 40),),
                patch_digest=scope.patch_digest,
            )
            self.assertEqual(partition_review_shards(repo, sub_scope, config), ())

        # 3b. 72 files across 6 modules -> balanced into 4 shards with exact disjoint cover
        with tempfile.TemporaryDirectory() as td:
            repo = _setup_multi_module_repo(
                self,
                Path(td),
                module_file_counts={f"services/mod{i}": 12 for i in range(6)},
                include_foundation_deps=False,
            )
            scope = collect_review_scope(repo)
            config = load_config(repo, revision=scope.head_sha)
            shards = partition_review_shards(repo, scope, config)
            self.assertEqual(len(shards), 4)
            all_owned = [p for s in shards for p in s.owned_files]
            self.assertEqual(len(all_owned), 72)
            self.assertEqual(set(all_owned), set(scope.reviewable_files))
            self.assertEqual([s.index for s in shards], [1, 2, 3, 4])
            self.assertTrue(all(s.total == 4 for s in shards))

        # 3c. Single module with >25 files (28 files) must NOT mis-shard
        with tempfile.TemporaryDirectory() as td:
            repo = _setup_multi_module_repo(
                self,
                Path(td),
                module_file_counts={"services/monolith": 28},
                include_foundation_deps=False,
            )
            scope = collect_review_scope(repo)
            config = load_config(repo, revision=scope.head_sha)
            self.assertEqual(partition_review_shards(repo, scope, config), ())

    # Counterexample 4: Single Map shard failure must fail closed (never GO, no Synthesis, no receipt).
    def test_sharded_map_single_shard_failure_is_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _setup_multi_module_repo(
                self,
                Path(td),
                module_file_counts={
                    "services/alpha": 10,
                    "services/beta": 10,
                    "services/gamma": 10,
                    "services/delta": 10,
                },
                include_foundation_deps=False,
            )
            scope = collect_review_scope(repo)
            seen_tags: list[str] = []
            lock = threading.Lock()

            def fake_invoke(provider, binary_path, prompt, repo_root, env, **kwargs):
                tag = kwargs.get("run_tag", "")
                with lock:
                    seen_tags.append(tag)
                if tag == "s2":
                    raise RuntimeError("shard 2 crashed")
                return (
                    ReviewOutput("GO", f"{tag} clean", (), scope.head_sha),
                    f"sess-{tag}",
                    f"/tmp/{tag}.jsonl",
                )

            with (
                mock.patch(
                    "the_guard.review.engine.resolve_provider_order",
                    return_value=([("codex", "/usr/bin/codex")], {}),
                ),
                mock.patch("the_guard.review.engine._invoke_provider", side_effect=fake_invoke),
                mock.patch("the_guard.review.engine.record_working_provider"),
                mock.patch("the_guard.review.engine.record_provider_cooldown"),
            ):
                with self.assertRaisesRegex(RuntimeError, "shard 2 crashed"):
                    run_architecture_review(repo, force=True, _sleep_fn=lambda _: None)

            self.assertNotIn("synth", seen_tags)
            self.assertIsNone(load_valid_receipt(repo, scope.patch_digest))

    # Counterexample 5: Synthesis failure branches:
    # (5a) all Map shards GO + Synthesis fails -> must raise (never bypass cross-module check to GO)
    # (5b) any Map shard NO-GO + Synthesis fails -> deterministic deduplicated NO-GO, session_id=""
    def test_sharded_synthesis_failure_fail_closed_and_nogo_dedup_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _setup_multi_module_repo(
                self,
                Path(td),
                module_file_counts={
                    "services/alpha": 10,
                    "services/beta": 10,
                    "services/gamma": 10,
                    "services/delta": 10,
                },
                include_foundation_deps=False,
            )
            scope = collect_review_scope(repo)

            # 5a: All shards GO, synthesis fails -> must raise, no receipt
            def all_go_synth_fail(provider, binary_path, prompt, repo_root, env, **kwargs):
                tag = kwargs.get("run_tag", "")
                if tag == "synth":
                    raise RuntimeError("synthesis service unavailable")
                return (
                    ReviewOutput("GO", f"{tag} clean", (), scope.head_sha),
                    f"sess-{tag}",
                    f"/tmp/{tag}.jsonl",
                )

            with (
                mock.patch(
                    "the_guard.review.engine.resolve_provider_order",
                    return_value=([("codex", "/usr/bin/codex")], {}),
                ),
                mock.patch("the_guard.review.engine._invoke_provider", side_effect=all_go_synth_fail),
                mock.patch("the_guard.review.engine.record_working_provider"),
                mock.patch("the_guard.review.engine.record_provider_cooldown"),
            ):
                with self.assertRaisesRegex(RuntimeError, "synthesis service unavailable"):
                    run_architecture_review(repo, force=True, _sleep_fn=lambda _: None)
            self.assertIsNone(load_valid_receipt(repo, scope.patch_digest))

            # 5b: Shards 1 & 2 return NO-GO (with 1 overlapping duplicate finding), synthesis fails
            dup_finding = BlockingFinding(
                rule_id="guard.single-source-of-truth",
                file="services/alpha/file_00.py",
                line=1,
                issue="Duplicate registry owner",
                required_fix="Keep one owner",
            )
            f2 = BlockingFinding(
                rule_id="guard.single-source-of-truth",
                file="services/alpha/file_01.py",
                line=2,
                issue="Second alpha issue",
                required_fix="Fix alpha",
            )
            f3 = BlockingFinding(
                rule_id="guard.single-source-of-truth",
                file="services/beta/file_00.py",
                line=1,
                issue="Beta issue",
                required_fix="Fix beta",
            )

            def nogo_synth_fail(provider, binary_path, prompt, repo_root, env, **kwargs):
                tag = kwargs.get("run_tag", "")
                if tag == "synth":
                    raise RuntimeError("synthesis timeout")
                if tag == "s1":
                    return (
                        ReviewOutput("NO-GO", "s1 found 2", (dup_finding, f2), scope.head_sha),
                        "sess-s1",
                        "/tmp/s1.jsonl",
                    )
                if tag == "s2":
                    return (
                        ReviewOutput("NO-GO", "s2 found dup+1", (dup_finding, f3), scope.head_sha),
                        "sess-s2",
                        "/tmp/s2.jsonl",
                    )
                return (
                    ReviewOutput("GO", f"{tag} clean", (), scope.head_sha),
                    f"sess-{tag}",
                    f"/tmp/{tag}.jsonl",
                )

            with (
                mock.patch(
                    "the_guard.review.engine.resolve_provider_order",
                    return_value=([("codex", "/usr/bin/codex")], {}),
                ),
                mock.patch("the_guard.review.engine._invoke_provider", side_effect=nogo_synth_fail),
                mock.patch("the_guard.review.engine.record_working_provider"),
                mock.patch("the_guard.review.engine.record_provider_cooldown"),
            ):
                result = run_architecture_review(repo, force=True, _sleep_fn=lambda _: None)

            self.assertEqual(result.verdict, "NO-GO")
            self.assertEqual(result.session_id, "")
            self.assertEqual(result.blocking_findings, (dup_finding, f2, f3))
            self.assertIsNone(load_valid_receipt(repo, scope.patch_digest))

    # End-to-end happy path: Round 1 parallel Map + Synthesis saves single session_id on main
    # codex_home_key, and Round 2 automatically resumes incrementally into GO receipt.
    def test_sharded_round1_then_round2_incremental_resume_and_v3_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _setup_multi_module_repo(
                self,
                Path(td),
                module_file_counts={
                    "services/alpha": 10,
                    "services/beta": 10,
                    "services/gamma": 10,
                    "services/delta": 10,
                },
                include_foundation_deps=False,
            )
            scope1 = collect_review_scope(repo)
            calls: list[dict] = []
            lock = threading.Lock()

            finding = BlockingFinding(
                rule_id="guard.single-source-of-truth",
                file="services/alpha/file_00.py",
                line=1,
                issue="Split owner across shards",
                required_fix="Consolidate owner",
            )

            def fake_invoke(provider, binary_path, prompt, repo_root, env, **kwargs):
                with lock:
                    calls.append(
                        {
                            "provider": provider,
                            "mode": kwargs.get("mode"),
                            "effort": kwargs.get("effort"),
                            "run_tag": kwargs.get("run_tag"),
                            "update_latest": kwargs.get("update_latest"),
                            "codex_home_key": kwargs.get("codex_home_key"),
                            "resume_session_id": kwargs.get("resume_session_id"),
                            "prompt": prompt,
                        }
                    )
                tag = kwargs.get("run_tag", "")
                head = kwargs["scope"].head_sha
                if kwargs.get("mode") == "incremental":
                    return (
                        ReviewOutput("GO", "Resolved in round 2", (), head),
                        kwargs.get("resume_session_id") or "synth-sess-1",
                        "/tmp/inc.jsonl",
                    )
                if tag == "synth":
                    return (
                        ReviewOutput("NO-GO", "Merged 1 blocker", (finding,), head),
                        "synth-sess-1",
                        "/tmp/synth.jsonl",
                    )
                if tag == "s1":
                    return (
                        ReviewOutput("NO-GO", "s1 blocker", (finding,), head),
                        "sess-s1",
                        "/tmp/s1.jsonl",
                    )
                return (
                    ReviewOutput("GO", f"{tag} clean", (), head),
                    f"sess-{tag}",
                    f"/tmp/{tag}.jsonl",
                )

            with (
                mock.patch(
                    "the_guard.review.engine.resolve_provider_order",
                    return_value=([("codex", "/usr/bin/codex")], {}),
                ),
                mock.patch("the_guard.review.engine._invoke_provider", side_effect=fake_invoke),
                mock.patch("the_guard.review.engine.record_working_provider"),
                mock.patch("the_guard.review.engine.record_provider_cooldown"),
            ):
                r1 = run_architecture_review(repo, _sleep_fn=lambda _: None)

            self.assertEqual(r1.verdict, "NO-GO")
            self.assertEqual(r1.mode, "full")
            self.assertEqual(r1.session_id, "synth-sess-1")
            shard_calls = [c for c in calls if c["run_tag"].startswith("s") and c["run_tag"] != "synth"]
            synth_calls = [c for c in calls if c["run_tag"] == "synth"]
            self.assertGreaterEqual(len(shard_calls), 2)
            self.assertEqual(len(synth_calls), 1)
            self.assertTrue(all(c["update_latest"] is False for c in shard_calls))
            self.assertTrue(all(c["effort"] == "high" for c in shard_calls))
            self.assertTrue(synth_calls[0]["update_latest"])
            self.assertEqual(synth_calls[0]["effort"], "medium")
            self.assertIn("Anti-Silent-Drop", synth_calls[0]["prompt"])
            self.assertIn("Cross-Shard Contract Consistency", synth_calls[0]["prompt"])
            self.assertIn("## Declared topology", synth_calls[0]["prompt"])
            self.assertIn("## Root architecture & agent instructions: AGENTS.md", synth_calls[0]["prompt"])
            self.assertIn("UNIQUE_BOUNDARY_MARKER_services_alpha", synth_calls[0]["prompt"])
            self.assertIn("## Blocking policy (authoritative manifest and rule details)", synth_calls[0]["prompt"])
            self.assertIn("Every business rule has a single executable owner.", synth_calls[0]["prompt"])
            self.assertIn("Split owner across shards", synth_calls[0]["prompt"])

            main_key = synth_calls[0]["codex_home_key"]
            self.assertTrue(is_valid_codex_home_key(main_key))
            shard_keys = [c["codex_home_key"] for c in shard_calls]
            self.assertEqual(len(set(shard_keys)), len(shard_calls))
            for k in shard_keys:
                self.assertTrue(is_valid_codex_home_key(k))
                self.assertNotEqual(k, main_key)

            session = load_review_session(repo)
            self.assertIsNotNone(session)
            assert session is not None
            self.assertEqual(session.session_id, "synth-sess-1")
            self.assertEqual(session.codex_home_key, main_key)

            # Round 2 fix -> incremental continuation reuses synth-sess-1 and main_key
            (repo / "services/alpha/file_00.py").write_text(
                "MODULE = 'services/alpha'\nVALUE_0 = 999\n", encoding="utf-8"
            )
            _git(repo, "add", "services/alpha/file_00.py")
            _git(repo, "commit", "-m", "fix finding")
            scope2 = collect_review_scope(repo)
            calls.clear()

            with (
                mock.patch(
                    "the_guard.review.engine.resolve_provider_order",
                    return_value=([("codex", "/usr/bin/codex")], {}),
                ),
                mock.patch("the_guard.review.engine._invoke_provider", side_effect=fake_invoke),
                mock.patch("the_guard.review.engine.record_working_provider"),
                mock.patch("the_guard.review.engine.record_provider_cooldown"),
            ):
                r2 = run_architecture_review(repo, _sleep_fn=lambda _: None)

            self.assertEqual(r2.verdict, "GO")
            self.assertEqual(r2.mode, "incremental")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["mode"], "incremental")
            self.assertEqual(calls[0]["resume_session_id"], "synth-sess-1")
            self.assertEqual(calls[0]["codex_home_key"], main_key)
            receipt = load_valid_receipt(repo, scope2.patch_digest)
            self.assertIsNotNone(receipt)
            assert receipt is not None
            self.assertEqual(receipt["review_contract_version"], "v3")

    # Counterexample 6: Full-mode inline boundaries (small inlined, >48KB tier-spilled with
    # Test Batch 1/1, >15 files falls back to manifest, MAX_CHARS=0 disables inline).
    def test_full_mode_inline_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td))
            (repo / "services/core").mkdir(parents=True)
            (repo / "services/core/tests").mkdir(parents=True)
            (repo / "services/core/handler.py").write_text(
                "def handle():\n    return 'CORE_PROD_INLINE_TOKEN'\n", encoding="utf-8"
            )
            (repo / "services/core/tests/test_handler.py").write_text(
                "def test_handle():\n" + "    assert 'TEST_BODY_LINE' == 'TEST_BODY_LINE'\n" * 15,
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "small prod and test diff")
            scope = collect_review_scope(repo)

            # 6a. Small diff (<=15 files, <=48KB): complete inline, no Batch 1/
            small_prompt = build_review_prompt(repo, scope)
            self.assertIn("Full branch scope: 2 changed files (all inlined below", small_prompt)
            self.assertIn("CORE_PROD_INLINE_TOKEN", small_prompt)
            self.assertIn("TEST_BODY_LINE", small_prompt)
            self.assertNotIn("Batch 1/", small_prompt)
            self.assertNotIn("Test Batch 1/1", small_prompt)

            # 6b. Exceeds inline char limit -> tier-0 prod inlined, test omitted into Test Batch 1/1
            capped_prompt = build_review_prompt(
                repo, scope, env={"THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS": "300"}
            )
            self.assertIn("CORE_PROD_INLINE_TOKEN", capped_prompt)
            self.assertNotIn("TEST_BODY_LINE", capped_prompt)
            self.assertIn("Session Batch Read Plan", capped_prompt)
            self.assertIn("Test Batch 1/1", capped_prompt)
            self.assertIn("Omitted production/contracts 0, tests 1", capped_prompt)

            # 6c. THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS=0 disables inline completely
            disabled_prompt = build_review_prompt(
                repo, scope, env={"THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS": "0"}
            )
            self.assertNotIn("CORE_PROD_INLINE_TOKEN", disabled_prompt)
            self.assertNotIn("TEST_BODY_LINE", disabled_prompt)
            self.assertIn("Session Batch Read Plan", disabled_prompt)
            self.assertIn("Batch 1/1", disabled_prompt)
            self.assertIn("Test Batch 1/1", disabled_prompt)

            # 6d. Exceeding THE_GUARD_FULL_INLINE_MAX_FILES (e.g. 16 files > 15) falls back to manifest
            for idx in range(14):
                (repo / f"services/core/extra_{idx:02d}.py").write_text(
                    f"EXTRA_{idx} = {idx}\n", encoding="utf-8"
                )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "16 total reviewable files")
            scope16 = collect_review_scope(repo)
            self.assertEqual(len(scope16.reviewable_files), 16)
            manifest_prompt = build_review_prompt(repo, scope16)
            self.assertNotIn("CORE_PROD_INLINE_TOKEN", manifest_prompt)
            self.assertIn("Session Batch Read Plan", manifest_prompt)
            self.assertIn("Batch 1/1", manifest_prompt)
            self.assertIn("Test Batch 1/1", manifest_prompt)

            # 6e. build_shard_synthesis_prompt compact structure check
            shards = (
                partition_review_shards(repo, scope16, min_files=10)
            )
            # Single unbound/unconfigured repo with 1 module won't shard, so test explicit ReviewShard
            from the_guard.review.contract import ReviewShard

            s1 = ReviewShard(1, 2, ("services/core",), scope16.reviewable_files[:8], ())
            s2 = ReviewShard(2, 2, ("services/other",), scope16.reviewable_files[8:], ("AGENTS.md",))
            cfg16 = load_config(repo, revision=scope16.head_sha)
            pol16 = load_policy(repo, revision=scope16.head_sha, config=cfg16)
            synth = build_shard_synthesis_prompt(
                repo,
                scope16,
                (s1, s2),
                (
                    ReviewOutput("GO", "s1 ok", (), scope16.head_sha),
                    ReviewOutput("GO", "s2 ok", (), scope16.head_sha),
                ),
                allowed_rule_ids=("guard.single-source-of-truth",),
                config=cfg16,
                policy=pol16,
            )
            self.assertIn("Anti-Silent-Drop", synth)
            self.assertIn("Cross-Shard Contract Consistency", synth)
            self.assertIn("## Declared topology", synth)
            self.assertIn("## Root architecture & agent instructions: AGENTS.md", synth)
            self.assertIn("## Blocking policy (authoritative manifest and rule details)", synth)
            self.assertIn("Every business rule has a single executable owner.", synth)
            self.assertIn("s1 ok", synth)
            self.assertIn("s2 ok", synth)
            self.assertEqual(shards, ())

    # Regression for Codex Finding 1 & 2: non-reviewable branch Markdown referencing an
    # unchanged Anchor 0 blueprint must be delivered to both shard prompts and synthesis,
    # matching persisted ReviewSessionState / GO receipt task_blueprint_anchors.
    def test_sharded_review_delivers_non_reviewable_markdown_blueprint_anchors_to_shards_and_synthesis(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _setup_multi_module_repo(
                self,
                Path(td),
                module_file_counts={
                    "services/alpha": 14,
                    "services/beta": 14,
                },
                include_foundation_deps=False,
            )
            # Reset to origin/main to configure blueprint_globs and commit Anchor 0 at merge base
            _git(repo, "reset", "--hard", "origin/main")
            cfg = json.loads((repo / ".guard/config.json").read_text(encoding="utf-8"))
            cfg["review"] = {"blueprint_globs": ["docs/plans/*.md"]}
            (repo / ".guard/config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            (repo / "docs/plans").mkdir(parents=True, exist_ok=True)
            (repo / "docs/plans/anchor0.md").write_text(
                "# Immutable Anchor 0\nANCHOR0_INVARIANT_MARKER_42\n", encoding="utf-8"
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "add blueprint_globs and Anchor 0")
            base_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)

            # Branch touches 28 code files across 2 modules PLUS a non-reviewable ordinary Markdown note
            # referencing docs/plans/anchor0.md.
            for mod in ("services/alpha", "services/beta"):
                for idx in range(14):
                    (repo / mod / f"file_{idx:02d}.py").write_text(
                        f"MOD = {mod!r}\nVAL = {idx}\n", encoding="utf-8"
                    )
            (repo / "notes").mkdir(exist_ok=True)
            (repo / "notes/context.md").write_text(
                "Implemented according to docs/plans/anchor0.md\n", encoding="utf-8"
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "code across 2 modules plus note referencing anchor0")

            scope = collect_review_scope(repo)
            self.assertNotIn("notes/context.md", scope.reviewable_files)
            self.assertIn("notes/context.md", scope.changed_files)

            captured: dict[str, str] = {}
            lock = threading.Lock()

            def fake_invoke(provider, binary_path, prompt, repo_root, env, **kwargs):
                tag = kwargs.get("run_tag", "")
                with lock:
                    captured[tag] = prompt
                return (
                    ReviewOutput("GO", f"{tag} ok", (), scope.head_sha),
                    f"sess-{tag}",
                    f"/tmp/{tag}.jsonl",
                )

            with (
                mock.patch(
                    "the_guard.review.engine.resolve_provider_order",
                    return_value=([("codex", "/usr/bin/codex")], {}),
                ),
                mock.patch("the_guard.review.engine._invoke_provider", side_effect=fake_invoke),
                mock.patch("the_guard.review.engine.record_working_provider"),
                mock.patch("the_guard.review.engine.record_provider_cooldown"),
            ):
                result = run_architecture_review(repo, _sleep_fn=lambda _: None)

            self.assertEqual(result.verdict, "GO")
            self.assertIn("s1", captured)
            self.assertIn("s2", captured)
            self.assertIn("synth", captured)
            # Every shard AND synthesis must have received Anchor 0 evidence
            for tag in ("s1", "s2", "synth"):
                self.assertIn("ANCHOR0_INVARIANT_MARKER_42", captured[tag], f"Missing Anchor 0 in {tag}")
            # Synthesis must have authoritative context for incremental continuation
            self.assertIn("## Declared topology", captured["synth"])
            self.assertIn("## Blocking policy (authoritative manifest and rule details)", captured["synth"])
            self.assertIn("UNIQUE_BOUNDARY_MARKER_services_alpha", captured["synth"])
            self.assertIn("UNIQUE_BOUNDARY_MARKER_services_beta", captured["synth"])

            receipt = load_valid_receipt(repo, scope.patch_digest)
            self.assertIsNotNone(receipt)
            assert receipt is not None
            self.assertEqual(receipt["task_blueprint_anchors"], {"docs/plans/anchor0.md": [base_sha]})

    # Regression for Codex Finding 3: valid paths containing spaces / " b/" / Unicode must
    # never corrupt overflow batch_paths or falsely claim all files were inlined.
    def test_bounded_diff_overflow_preserves_paths_with_spaces_and_fails_closed_on_mismatch(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td))
            spaced_path = "src/a b/owner.py"
            tricky_spaced_path = "src/dir b/other owner.py"
            (repo / spaced_path).parent.mkdir(parents=True, exist_ok=True)
            (repo / tricky_spaced_path).parent.mkdir(parents=True, exist_ok=True)
            (repo / spaced_path).write_text(
                "def spaced_owner():\n" + "    value = 'SPACED_BODY_LINE'\n" * 30,
                encoding="utf-8",
            )
            (repo / tricky_spaced_path).write_text(
                "def other_owner():\n" + "    value = 'TRICKY_BODY_LINE'\n" * 30,
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "add files with spaces and b-slash segments")
            scope = collect_review_scope(repo)
            self.assertEqual(set(scope.reviewable_files), {spaced_path, tricky_spaced_path})

            # Force overflow in full-mode prompt
            prompt = build_review_prompt(
                repo, scope, env={"THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS": "250"}
            )
            self.assertIn("Files omitted from inline preview (must read):", prompt)
            self.assertIn(f"- `{spaced_path}`", prompt)
            self.assertIn(f"- `{tricky_spaced_path}`", prompt)
            self.assertNotIn("owner.py b/src/a b/owner.py", prompt)
            self.assertNotIn("All changed files are inlined in full below", prompt)
            self.assertIn("Batch 1/1", prompt)
            self.assertIn(f"':(literal){spaced_path}'", prompt)
            self.assertIn(f"':(literal){tricky_spaced_path}'", prompt)

            # Fail closed when paths contains an entry absent from the Git diff
            with self.assertRaisesRegex(RuntimeError, "Bounded diff path mismatch"):
                _render_bounded_diff_section(
                    repo,
                    scope.merge_base,
                    scope.head_sha,
                    title="Full branch scope",
                    max_chars=100,
                    paths=(*scope.reviewable_files, "src/a b/nonexistent.py"),
                )
