"""Regression coverage for snapshot review and static checks on mass deletions."""

import hashlib
import json
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from architecture_review_support import ArchitectureReviewTestCase, _git
from the_guard import git_helpers
from the_guard.config import load_config
from the_guard.policy import load_policy
from the_guard.review import cli as review_cli
from the_guard.review.contract import REVIEW_CONTRACT_VERSION
from the_guard.review.documents import (
    changed_document_paths,
    resolve_task_design_blueprints,
    resolved_document_paths,
    scoped_boundary_document_paths,
)
from the_guard.review.prompt import (
    _DocumentBudget,
    _group_entries_into_batches,
    _render_bounded_diff_section,
    _render_document_or_index,
    _render_scope_manifest_section,
    build_incremental_review_prompt,
    build_review_prompt,
)
from the_guard.review.engine import plan_architecture_review, run_architecture_review
from the_guard.review.repository import (
    _branch_change_overlaps_scope,
    _collect_branch_delta,
    _session_landed_in_merge_base,
    collect_review_scope,
    collect_incremental_scope,
    load_review_session,
    load_valid_receipt,
    resolve_or_carry_forward_receipt,
)
from the_guard.review.session import (
    ReviewSessionState,
    _snapshot_document_bodies,
    applicable_policy_rules,
    compute_review_contract_digest,
    scoped_contract_document_paths,
)
from the_guard.topology import check_contract_drift, run_topology_guard
from the_guard.topology.imports import extract_imports


class LargeDiffTests(ArchitectureReviewTestCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo, _ = self._init_repo(
            Path(temp.name), review={"blueprint_globs": ["docs/plans/*.md"]}
        )

    def write(self, path, body):
        target = self.repo / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(body)

    def commit(self, message):
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def record_git(self, commands):
        real_run = subprocess.run

        def record(args, *rest, **kwargs):
            commands.append(args)
            return real_run(args, *rest, **kwargs)

        return patch("subprocess.run", new=record)

    def test_review_prompt_batches_snapshot_reads_and_bounds_git_output(self):
        self.write("service/app.py", b"value = 1\n")
        self.commit("Add a file to review")
        prompt = build_review_prompt(self.repo, collect_review_scope(self.repo))
        batch_plan = prompt.split("## Session Batch Read Plan\n", 1)[1].split("\n## ", 1)[0]

        assert "Run each supplied Batch N/M command as provided" in batch_plan
        assert "Do not split it into per-file `git diff` or `git show` calls" in batch_plan
        assert "Combine related snapshot file reads and searches in a single bounded read-only shell command" in batch_plan
        assert "Scope `git ls-tree` to touched module directories" in batch_plan
        assert "pass `-n` to `git log`" in batch_plan
        assert "Bound `git diff` by the batch plan or with `-- <paths>`" in batch_plan
        assert "Read every listed production/contract/configuration batch at full depth" in batch_plan

    def test_full_budget_keeps_owner_body_and_indexes_secondary_only_once(self):
        self.write(".guard/config.json", json.dumps({"topology": {"modules": [
            {"path": "service", "role": "owner", "boundary_docs": ["docs/large.md"]},
        ]}}).encode())
        self.write("service/AGENTS.md", b"# Owner\n" + b"A" * 42_000 + b"\nOWNER END\n")
        self.write("docs/large.md", b"# Reference\n" + b"B" * 33_000 + b"\n## Late section\n")
        self.commit("Declare large boundary documents")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.write("service/app.py", b"value = 1\n")
        head = self.commit("Review the owner")
        scope = collect_review_scope(self.repo)
        full = build_review_prompt(self.repo, scope)
        assert "OWNER END" in full
        assert "B" * 100 not in full
        assert "3: ## Late section" in full
        assert f"git show {head}:docs/large.md" in full

        run_architecture_review(self.repo, reviewer_fn=lambda _: {
            "verdict": "GO", "summary": "Reviewed owner", "blocking_findings": [],
        })
        session = load_review_session(self.repo)
        self.write("service/app.py", b"value = 2\n")
        self.commit("Refine the owner")
        scope = collect_review_scope(self.repo)
        delta = collect_incremental_scope(self.repo, scope, session)
        incremental = build_incremental_review_prompt(self.repo, scope, session, delta)
        assert "## Blocking policy" not in incremental
        assert "## Boundary reference" not in incremental
        assert "## Declared topology" not in incremental
        assert "## Session Context Continuity Note" in incremental
        assert len(incremental) < len(full) * 0.2

    def test_snapshot_budget_indexes_documents_after_primary_bodies(self):
        self.write("ARCHITECTURE.md", b"# Architecture\n" + b"P" * 42_000)
        modules = [{"path": f"service{index}", "role": "owner"} for index in range(5)]
        self.write(".guard/config.json", json.dumps({"topology": {"modules": modules}}).encode())
        for module in modules:
            path = module["path"]
            self.write(f"{path}/AGENTS.md", f"# {path}\n".encode() + b"A" * 42_000 + b"\nOWNER END\n")
            self.write(f"{path}/README.md", b"# Reference\n" + b"R" * 20_000)
        self.commit("Declare owners and reference documents")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        for module in modules:
            self.write(f"{module['path']}/app.py", b"value = 1\n")
        head = self.commit("Review all owners")
        prompt = build_review_prompt(self.repo, collect_review_scope(self.repo))
        documents = prompt.split("## Root architecture & agent instructions", 1)[1].split("## Blocking policy", 1)[0]
        assert len(documents) <= 180_000
        assert documents.count("OWNER END") == 3
        assert "P" * 42_000 in documents
        assert f"git show {head}:service4/AGENTS.md" in documents
        assert f"git show {head}:service0/README.md" in documents

    def test_batch_reader_reuses_tree_across_preloads(self):
        reader = git_helpers.BaseFileReader(self.repo, "HEAD", exact=True)
        commands = []
        with self.record_git(commands):
            reader.preload(["README.md", "absent.py"])
            reader.preload(["AGENTS.md"])
            assert reader.read("README.md") == "# base\n"
            assert reader.read("absent.py") is None
            assert "# Root" in reader.read("AGENTS.md")
        assert len([cmd for cmd in commands if "ls-tree" in cmd and "-r" in cmd]) == 1

    def test_identical_snapshot_text_needs_no_line_diff(self):
        body = "def unchanged():\n    return 42\n" * 1_000
        with patch("difflib.SequenceMatcher", side_effect=AssertionError("unchanged file was diffed")):
            assert git_helpers.compute_changed_lines(body, body) == set()

    def test_topology_does_not_read_deleted_baseline_blobs(self):
        deleted = [f"src/removal/{i}.py" for i in range(160)]
        for path in deleted:
            self.write(path, b"value = 1\n")
        self.write("src/live.py", b"value = 2\n")
        base = self.commit("baseline sources")
        for path in deleted:
            (self.repo / path).unlink()
        self.write("src/live.py", b"value = 3\n")
        head = self.commit("delete obsolete sources")
        commands = []
        batches = []
        read_batch = git_helpers.BaseFileReader._batch_contents

        def record_batch(reader, oids):
            batches.extend(oids)
            return read_batch(reader, oids)

        with self.record_git(commands), patch.object(
            git_helpers.BaseFileReader, "_batch_contents", new=record_batch
        ):
            assert run_topology_guard(self.repo, [*deleted, "src/live.py"], base, revision=head) == []
        assert len([cmd for cmd in commands if "ls-tree" in cmd]) < 10
        assert _git(self.repo, "rev-parse", f"{base}:{deleted[0]}") not in batches
        assert _git(self.repo, "rev-parse", f"{base}:src/live.py") in batches

    def test_stream_patch_id_matches_binary_and_empty_reference(self):
        self.write("image.bin", bytes(range(256)))
        self.write("code.py", b"x = 2\n")
        commit = self.commit("binary and text")
        for revision_range in (f"HEAD^..{commit}", f"{commit}..{commit}"):
            args = ["--binary", "--full-index", "--find-renames", revision_range]
            diff = subprocess.check_output(["git", "diff", *args], cwd=self.repo)
            reference = subprocess.check_output(
                ["git", "patch-id", "--stable"], cwd=self.repo, input=diff
            ).decode("ascii").split()
            assert git_helpers.stream_patch_id(self.repo, args) == (
                reference[0] if reference else "0" * 40
            )
        with self.assertRaises(subprocess.CalledProcessError):
            git_helpers.stream_patch_id(self.repo, ["missing-ref..HEAD"])
        assert git_helpers.stream_patch_id(self.repo, ["missing-ref..HEAD"], check=False) == "0" * 40

    def test_submodule_patch_digest_distinguishes_empty_and_unparseable_diff(self):
        origin = self.repo.parent / "dependency"
        origin.mkdir()
        _git(origin, "init", "-b", "main")
        _git(origin, "config", "user.name", "Test")
        _git(origin, "config", "user.email", "test@example.invalid")
        (origin / "data.bin").write_bytes(b"\0before")
        _git(origin, "add", "data.bin")
        _git(origin, "commit", "-m", "submodule baseline")
        path = "vendor/dependency"
        _git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", str(origin), path)
        submodule = self.repo / path
        _git(submodule, "config", "user.name", "Test")
        _git(submodule, "config", "user.email", "test@example.invalid")
        base = self.commit("register submodule")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)
        old_sub = _git(submodule, "rev-parse", "HEAD")
        driver = self.repo.parent / "diff-driver"
        driver.write_text("#!/bin/sh\nprintf 'opaque external diff\\n'\n")
        driver.chmod(0o755)
        _git(submodule, "config", "diff.external", str(driver))
        for changed in (False, True):
            if changed:
                (submodule / "data.bin").write_bytes(b"\0after")
                _git(submodule, "add", "data.bin")
            _git(submodule, "commit", "--allow-empty", "-m", "new submodule revision")
            new_sub = _git(submodule, "rev-parse", "HEAD")
            head = self.commit("update submodule revision")
            root_patch = git_helpers.stream_patch_id(self.repo, ["--binary", "--full-index", "--find-renames", f"{base}..{head}"])
            sub_patch = "0" * 40 if changed else f"{old_sub}->{new_sub}"
            expected = hashlib.sha256(f"root:{root_patch}\nsub:{path}:{sub_patch}\n".encode()).hexdigest()
            assert collect_review_scope(self.repo).patch_digest == expected

    def test_tree_entries_map_uses_one_query_at_both_sizes(self):
        path = "docs/literal[1].md"
        self.write(path, b"# plan\n")
        self.write("docs/literal1.md", b"# another plan\n")
        self.commit("documents")
        expected = {
            path: ("100644", _git(self.repo, "rev-parse", f"HEAD:{path}")),
            "docs": ("040000", _git(self.repo, "rev-parse", "HEAD:docs")),
        }
        for count in (2, 129):
            commands = []
            with self.record_git(commands):
                assert git_helpers.tree_entries_map(
                    self.repo, [path, "docs", *(f"absent/{i}" for i in range(count - 2))], "HEAD"
                ) == expected
            assert len(commands) == 1
            assert ("-r" in commands[0]) == (count > 128)

    def test_replayed_deletions_share_one_tree_lookup(self):
        paths = [f"src/old/{i}.py" for i in range(160)]
        for path in paths:
            self.write(path, b"value = 1\n")
        base = self.commit("baseline sources")
        _git(self.repo, "branch", "-f", "main", base)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)
        for path in paths:
            (self.repo / path).unlink()
        reviewed = collect_review_scope(self.repo, head_ref=self.commit("reviewed mass deletion"))
        session = ReviewSessionState(
            str(self.repo), "topic", base, "codex", "session", reviewed.head_sha,
            reviewed.patch_digest, "GO", "", (), {},
        )
        _git(self.repo, "switch", "main")
        for path in paths:
            (self.repo / path).unlink()
        landed = self.commit("land the same deletion as a different commit")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", landed)
        _git(self.repo, "switch", "-c", "replayed")
        self.write("src/live.py", b"value = 2\n")
        scope = collect_review_scope(self.repo, head_ref=self.commit("add live code"))
        commands = []
        with self.record_git(commands):
            assert _session_landed_in_merge_base(self.repo, scope, session, None)
            delta = _collect_branch_delta(self.repo, scope, session)
        assert delta.changed_files == ("src/live.py",)
        assert len([cmd for cmd in commands if "ls-tree" in cmd]) < 15

    def test_contract_drift_skips_inert_binary_blobs(self):
        self.write(".guard/config.json", b'{"topology": {"enforce_module_dependencies": true, "modules": [{"path": "src"}]}}')
        self.write("src/live.py", b"value = 1\n")
        paths = ["src/clip.MP4", "src/logo.SVG", "src/archive.ZIP", "src/font.WOFF2"]
        for path in paths:
            self.write(path, path.encode() + b"\0")
        base = self.commit("tracked assets")
        for path in paths:
            (self.repo / path).unlink()
        head = self.commit("drop assets")
        batches = []
        read_batch = git_helpers.BaseFileReader._batch_contents

        def record_batch(reader, oids):
            batches.extend(oids)
            return read_batch(reader, oids)

        with patch.object(git_helpers.BaseFileReader, "_batch_contents", new=record_batch):
            assert check_contract_drift(self.repo, paths, base=base, revision=head) == []
        assert not set(batches).intersection(_git(self.repo, "rev-parse", f"{base}:{p}") for p in paths)

    def test_contract_drift_reuses_imports_without_weakening_retirement_checks(self):
        config_path = ".guard/config.json"
        archived = {"path": "services/archived", "retired": True}
        legacy = {"path": "services/legacy", "retired": True}
        self.write(config_path, json.dumps({"topology": {"modules": [archived, legacy]}}).encode())
        self.write("services/archived/index.ts", b"export const value = 1;\n")
        self.write("tools/unchanged.ts", b'import {old} from "services/legacy";\n')
        base = self.commit("retirement declarations")
        (self.repo / "services/archived/index.ts").unlink()
        self.write(config_path, json.dumps({"topology": {"modules": [legacy]}}).encode())
        self.write("tools/new.ts", b'import {value} from "services/legacy";\n')
        head = self.commit("remove isolated retirement and add caller")
        parsed_paths = []

        def record_parse(path, text, roots):
            parsed_paths.append(path)
            return extract_imports(path, text, roots)

        with (
            patch("the_guard.topology.audit.extract_imports", new=record_parse),
            patch("the_guard.topology.configured.extract_imports", new=record_parse),
        ):
            findings = check_contract_drift(self.repo, [config_path], base=base, revision=head)
        assert {finding.path for finding in findings} == {"tools/new.ts"}
        assert parsed_paths.count("tools/unchanged.ts") == 1
        assert parsed_paths.count("tools/new.ts") == 1

    def test_removing_retirement_rechecks_unchanged_callers_when_alias_becomes_unique(self):
        config_path = ".guard/config.json"
        archived = {"path": "packages/legacy", "retired": True}
        legacy = {"path": "services/legacy", "retired": True}
        self.write(config_path, json.dumps({"topology": {"modules": [archived, legacy]}}).encode())
        self.write("tools/unchanged.ts", b'import {value} from "legacy/api";\n')
        base = self.commit("ambiguous alias")
        self.write(config_path, json.dumps({"topology": {"modules": [legacy]}}).encode())
        head = self.commit("remove colliding retirement")
        findings = check_contract_drift(self.repo, [config_path], base=base, revision=head)
        assert {finding.path for finding in findings} == {"tools/unchanged.ts"}

    def test_small_manifest_keeps_exact_text(self):
        base = _git(self.repo, "rev-parse", "HEAD")
        self.write("src/live.py", b"value = 1\n")
        head = self.commit("source change")
        manifest = _render_scope_manifest_section(self.repo, base, head, title="Full branch scope")
        assert manifest == (
            "\n## Full branch scope: 1 changed files (production/contracts 1, tests/fixtures/locks 0)\n"
            "```text\n+1 -0 src/live.py [tier=0]\n```\n### Session Batch Read Plan\n"
            f"Batch 1/1 (+1/-0): `git -C {self.repo} diff {base}..{head} -- ':(literal)src/live.py'`"
        )

    def test_small_omitted_blueprint_index_keeps_exact_json(self):
        paths = [f"docs/plans/task_{i}.md" for i in range(5)]
        for path in paths:
            self.write(path, b"# task\n")
        head = self.commit("add plans")
        prompt = build_review_prompt(self.repo, collect_review_scope(self.repo))
        section = prompt.split("## Additional previously reviewed task blueprints\n", 1)[1]
        inventory = section[section.index("{"):].split("\n## ", 1)[0].rstrip()
        self.assertEqual(inventory, json.dumps({paths[-1]: (head,)}, indent=2))

    def test_large_omitted_blueprint_index_keeps_compact_full_anchors(self):
        paths = [f"docs/plans/task_{i:02d}.md" for i in range(50)]
        for path in paths:
            self.write(path, b"# task\n")
        head = self.commit("add plans")
        prompt = build_review_prompt(self.repo, collect_review_scope(self.repo))
        section = prompt.split("## Additional previously reviewed task blueprints\n", 1)[1]
        inventory = section[section.index("{"):]
        entries, end = json.JSONDecoder().raw_decode(inventory)
        self.assertEqual(entries, {path: [head] for path in paths[4:]})
        self.assertEqual(inventory[:end], json.dumps(entries, separators=(",", ":")))

    def test_document_budget_counts_utf8_bytes_for_bodies_headings_and_total(self):
        budget = _DocumentBudget()
        heading = "# " + "界" * 10_000
        budget.document("## 所有者", "边界.md", heading, "a" * 40, 24_000)
        title, index = budget.render()[0].split("\n", 1)
        self.assertEqual(title, "## 所有者")
        self.assertIn("Document index (30,002 bytes", index)
        self.assertLessEqual(len(index.encode("utf-8")), 2_000)
        self.assertTrue(index.endswith("界…"))

        for _ in range(7):
            budget.append("界" * 10_000)
        self.assertLessEqual(len("\n".join(budget.render()).encode("utf-8")), 180_000)
        self.assertIn("Document budget exhausted", budget.render()[-1])

    def test_document_index_renders_heading_line_ranges_and_anti_bare_dump_guidance(self):
        rev = "b" * 40
        body_lines = [
            "# Service Guide",
            "intro line",
            "## Auth Boundaries",
            *(f"auth detail {i} " + "x" * 120 for i in range(60)),
            "## Billing Lifecycle",
            *(f"billing detail {i} " + "y" * 120 for i in range(60)),
            "### Nested Subsection Ignored",
            "tail line",
        ]
        body = "\n".join(body_lines) + "\n"
        rendered = _render_document_or_index(
            "services/CLAUDE.md",
            body,
            rev,
            max_bytes=4_000,
            remaining_budget=20_000,
        )
        self.assertIsNotNone(rendered)
        assert rendered is not None
        self.assertNotIn("Read the complete snapshot", rendered)
        self.assertIn(f"git show {rev}:services/CLAUDE.md | sed -n '<start>,<end>p'", rendered)
        self.assertIn(f"git grep -n <term> {rev} -- services/CLAUDE.md", rendered)
        self.assertIn("do NOT dump the full >4,000-byte document with bare `git show`.", rendered)
        self.assertIn("1-2: # Service Guide", rendered)
        self.assertIn("3-63: ## Auth Boundaries", rendered)
        self.assertIn(f"64-{len(body_lines)}: ## Billing Lifecycle", rendered)

        # Prompt methodology also carries anti-bare-dump guidance.
        self.write("src/app.py", b"value = 1\n")
        self.commit("add app")
        prompt = build_review_prompt(self.repo, collect_review_scope(self.repo))
        self.assertIn("Never dump >40 KB files bare with `git show`", prompt)
        self.assertIn("sed -n '<start>,<end>p'", prompt)

    def test_bulk_prompt_groups_deletions_keeps_pins_and_bounds_commands(self):
        deleted = [f"docs/plans/retired_{i:03d}.md" for i in range(160)]
        for path in deleted:
            self.write(path, b"# original plan\n")
        pinned = deleted[-1]
        self.write("docs/plans/related.md", b"# unchanged one-hop anchor\n")
        self.write(deleted[0], b"# original plan\nSee docs/plans/related.md\n")
        base = self.commit("committed plans")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)
        for path in deleted:
            (self.repo / path).unlink()
        nested = "/".join(["d" * 198] * 3)
        added = [f"src/{nested}/{'f' * 200}{i:03d}.py" for i in range(70)]
        for path in added:
            self.write(path, b"value = 42\n")
        head = self.commit("retire plans and add sources")
        scope = collect_review_scope(self.repo)
        session = ReviewSessionState(
            str(self.repo), "topic", base, "codex", "session", base, "previous", "GO", "", (), {},
            task_blueprint_anchors={pinned: (base,)},
        )
        commands = []
        with self.record_git(commands):
            prompt = build_review_prompt(self.repo, scope, prior_session=session)
        items = re.findall(r"`(git -C [^`]+)`", prompt)
        assert items and max(map(len, items)) <= 8_000
        batched_paths = {
            arg.removeprefix(":(literal)") for command in items for arg in shlex.split(command)
            if arg.startswith(":(literal)src/")
        }
        assert batched_paths == set(added)
        assert all(f"+1 -0 {path} [tier=0]" in prompt for path in added)
        assert "docs/plans/: 160 deleted files (-161 lines)" in prompt
        assert "# unchanged one-hop anchor" in prompt
        assert f'"{pinned}": [' in prompt
        assert deleted[80] not in prompt
        inventory = next(cmd for cmd in items if "--diff-filter=D" in cmd and "--name-only" in cmd)
        actual = subprocess.check_output(shlex.split(inventory), text=True).splitlines()
        assert set(actual) == set(deleted)
        assert len([cmd for cmd in commands if "show" in cmd]) < 30
        assert f"{base}..{head}" in prompt

    def test_rebased_bulk_blueprint_deletions_keep_receipt_history(self):
        deleted = [f"docs/plans/retired_{i:03d}.md" for i in range(160)]
        changed = "docs/plans/z_changed.md"
        active = "docs/plans/z_active.md"
        symlink = "docs/plans/z_link.md"
        branch_only = "docs/plans/z_branch_only.md"
        _git(self.repo, "checkout", "main")
        for path in [*deleted, changed, active]:
            self.write(path, b"# Original plan\n")
        self.write("docs/linked-plan.txt", b"# Linked plan\n")
        (self.repo / symlink).symlink_to("../linked-plan.txt")
        base1 = self.commit("publish plans")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base1)
        _git(self.repo, "checkout", "topic")
        _git(self.repo, "rebase", "main")
        for path in [*deleted, symlink]:
            (self.repo / path).unlink()
        self.write(branch_only, b"# Branch-only plan\n")
        self.write("src/live.py", b"value = 1\n")
        self.commit("retire plans and add a branch plan")

        prompts = []

        def reviewer(prompt):
            prompts.append(prompt)
            if len(prompts) == 3:
                return {"verdict": "GO", "summary": "Review complete", "blocking_findings": []}
            return {
                "verdict": "NO-GO",
                "summary": "Retirement incomplete",
                "blocking_findings": [{
                    "rule_id": "guard.single-source-of-truth", "file": branch_only, "line": 1,
                    "issue": "The branch still carries a superseded plan.",
                    "required_fix": "Remove the superseded plan.",
                }],
            }

        first = run_architecture_review(self.repo, reviewer_fn=reviewer, reviewer_note=f"See {changed}")
        _git(self.repo, "checkout", "main")
        self.write(changed, b"# Upstream plan revision\n")
        base2 = self.commit("revise an upstream plan")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base2)
        _git(self.repo, "checkout", "topic")
        _git(self.repo, "rebase", "main")
        run_architecture_review(self.repo, reviewer_fn=reviewer)

        _git(self.repo, "checkout", "main")
        self.write("README.md", b"# Updated upstream README\n")
        base3 = self.commit("advance upstream again")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base3)
        _git(self.repo, "checkout", "topic")
        _git(self.repo, "rebase", "main")
        for path in (changed, branch_only):
            (self.repo / path).unlink()
        self.write(active, b"# Plan still active at HEAD\n")
        head = self.commit("retire two more plans and revise an active plan")
        result = run_architecture_review(self.repo, reviewer_fn=reviewer)
        self.assertEqual(result.merge_base, base3)
        self.assertEqual(len(prompts), 3)
        prompt = prompts[-1]
        self.assertLess(len(prompt), 20_000)

        section = prompt.split("## Additional previously reviewed task blueprints\n", 1)[1]
        individual, bulk = section.split("### Deleted merge-base task blueprints\n", 1)
        inventory, _ = json.JSONDecoder().raw_decode(individual[individual.index("{"):])
        self.assertTrue(set(deleted).isdisjoint(inventory))
        expected_individual = {
            changed: (base3, base1, base2),
            active: (base3, head),
            symlink: (base3, base2, base1),
            branch_only: (first.head_sha,),
        }
        self.assertEqual(inventory, {path: list(revisions) for path, revisions in expected_individual.items()})
        grouped = bulk.split("\n## ", 1)[0]
        self.assertIn(f"docs/plans/: {len(deleted)} deleted task blueprints.", grouped)
        note, = (line for line in grouped.splitlines() if base1 in line or base2 in line)
        for revision in (base1, base2):
            self.assertEqual(note.count(revision), 1)
        self.assertIn(f"matched their Anchor 0 bodies at {base3}", note)

        expected = dict.fromkeys(deleted, (base3, base2, base1)) | expected_individual
        self.assertEqual(load_review_session(self.repo).task_blueprint_anchors, expected)
        receipt = load_valid_receipt(self.repo, result.patch_digest)
        self.assertEqual(receipt["task_blueprint_anchors"], {path: list(revisions) for path, revisions in expected.items()})

    def test_non_blueprint_references_come_only_from_current_branch_diff_lines(self):
        archive = "docs/plans/archive.md"
        added = "docs/plans/added.md"
        removed = "docs/plans/removed.md"
        historical = "docs/plans/historical.md"
        old_notes = "services/retired/CLAUDE.md"
        retired = "docs/plans/retired.md"
        for path in (archive, added, removed, historical):
            self.write(path, b"# Evidence\n")
        self.write("CLAUDE.md", f"See {archive}\n\n-- Old: {removed}\n".encode())
        base = self.commit("publish archive and review documents")
        self.write(old_notes, f"See {historical}\n".encode())
        self.write(retired, b"# Reviewed and later retired\n")
        prior = self.commit("publish the first review round")
        for path in (old_notes, retired):
            (self.repo / path).unlink()
        self.write("CLAUDE.md", f"See {archive}\n\n++ New: {added}\n".encode())
        head = self.commit("change the current link and retire the first-round files")

        selection = resolve_task_design_blueprints(
            self.repo, ["CLAUDE.md"], base_sha=base, head_sha=head,
            config=load_config(self.repo, revision=head), prior_reviewed_sha=prior,
        )
        self.assertEqual(
            {snapshot.path for snapshot in selection.anchor_snapshots},
            {added, removed, retired},
        )

    def test_incremental_blueprints_prioritize_modified_and_index_preview_overflow(self):
        self.write("docs/plans/reference.md", b"# Existing evidence\n")
        base = self.commit("publish base evidence")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)
        modified = "docs/plans/modified.md"
        self.write(modified, b"# First reviewed body\n")
        prior = self.commit("start the branch plan")
        session = ReviewSessionState(
            str(self.repo), "topic", base, "codex", "session", prior, "previous", "GO", "", (), {},
            task_blueprint_anchors={modified: (prior,)},
        )
        paths = [f"docs/plans/task_{index:02d}.md" for index in range(45)]
        for path in paths:
            self.write(path, b"# New plan\n")
        self.write(modified, b"# Revised body\nSee docs/plans/reference.md\n")
        head = self.commit("revise the branch plan and add new plans")
        scope = collect_review_scope(self.repo)
        delta = collect_incremental_scope(self.repo, scope, session)
        prompt = build_incremental_review_prompt(self.repo, scope, session, delta)
        section = prompt.split("## Updated Task Blueprints\n", 1)[1].split("\n## ", 1)[0]
        self.assertTrue(section.startswith(f"### Task blueprint modifications on reviewed branch: {modified}"))
        self.assertEqual(
            re.findall(r"^### Task design & architecture blueprint: (.*)$", section, re.MULTILINE),
            ["docs/plans/reference.md", *paths[:3]],
        )
        index = prompt.split("## Additional previously reviewed task blueprints\n", 1)[1]
        inventory = index[index.index("{"):]
        entries, end = json.JSONDecoder().raw_decode(inventory)
        self.assertEqual(entries, {path: [head] for path in paths[3:]})
        self.assertEqual(inventory[:end], json.dumps(entries, separators=(",", ":")))

    def test_incremental_unchanged_anchors_have_line_and_byte_limits(self):
        for count, nested in ((12, ""), (13, ""), (12, "長" * 56 + "/" + "文" * 56 + "/")):
            with self.subTest(count=count, nested=bool(nested)):
                _git(self.repo, "reset", "--hard", "origin/main")
                paths = [f"docs/plans/{nested}task_{index:02d}.md" for index in range(count)]
                for path in paths:
                    self.write(path, b"# Reviewed plan\n")
                prior = self.commit("record reviewed blueprints")
                base = _git(self.repo, "rev-parse", "origin/main")
                session = ReviewSessionState(
                    str(self.repo), "topic", base, "codex", "session", prior, "previous", "GO", "", (), {},
                    task_blueprint_anchors=dict.fromkeys(paths, (prior,)),
                )
                self.write("app.py", b"value = 1\n")
                self.commit("update implementation")
                scope = collect_review_scope(self.repo)
                delta = collect_incremental_scope(self.repo, scope, session)
                prompt = build_incremental_review_prompt(self.repo, scope, session, delta)
                anchors = prompt.split("### Unchanged task blueprint anchors (use session history)\n", 1)[1]
                anchors = anchors.split("\n## ", 1)[0].rstrip()
                if count == 12 and not nested:
                    self.assertEqual(anchors, "\n".join(f"- `{path}` @ {prior}" for path in paths))
                else:
                    self.assertEqual(
                        anchors,
                        f"{count} unchanged task blueprint anchors retained from prior session history "
                        "(inspect recorded revisions with `git show <rev>:<path>` if needed after compaction).",
                    )

    def test_batched_blueprints_preserve_bytes_and_validate_utf8(self):
        self.write("docs/plans/active.md", b"# line\r\nnext\r")
        base = _git(self.repo, "rev-parse", "HEAD")
        head = self.commit("line endings")
        from_config = git_helpers.read_repository_file(self.repo, "docs/plans/active.md", revision=head)
        config = load_config(self.repo, revision=head)
        kwargs = {"base_sha": base, "config": config}
        result = resolve_task_design_blueprints(self.repo, ["docs/plans/active.md"], head_sha=head, **kwargs)
        assert result.previews[0].head_body == from_config == "# line\r\nnext\r"
        self.write("docs/plans/active.md", b"# invalid\xff")
        head = self.commit("invalid UTF-8")
        with self.assertRaises(ValueError):
            resolve_task_design_blueprints(self.repo, ["docs/plans/active.md"], head_sha=head, **kwargs)

    def test_batched_repository_reads_match_single_file_safety_invariants(self):
        self.write("docs/real.md", b"line1\r\nline2\r\n")
        self.write("scripts/run.sh", b"#!/bin/sh\necho ok\n")
        (self.repo / "scripts/run.sh").chmod(0o755)
        (self.repo / "b").mkdir(parents=True, exist_ok=True)
        (self.repo / "a").mkdir(parents=True, exist_ok=True)
        (self.repo / "b/link2.md").symlink_to("../docs/real.md")
        (self.repo / "a/link1.md").symlink_to("../b/link2.md")
        (self.repo / "abs_escape.md").symlink_to("/tmp/outside-guard-file")
        (self.repo / "sub").mkdir(parents=True, exist_ok=True)
        (self.repo / "sub/rel_escape.md").symlink_to("../../outside.md")
        (self.repo / "cycle.md").symlink_to("cycle.md")
        (self.repo / "c1.md").symlink_to("c2.md")
        (self.repo / "c2.md").symlink_to("c1.md")
        (self.repo / "dangling.md").symlink_to("missing_target.md")
        self.write("invalid.md", b"\xff\xfe")
        head = self.commit("batch safety fixtures")

        valid_paths = ["docs/real.md", "scripts/run.sh", "a/link1.md"]
        for revision in (head, None):
            with self.subTest(revision=revision):
                chains = {}
                batched = git_helpers.read_repository_files_batch(
                    self.repo,
                    valid_paths,
                    revision=revision,
                    loaded_paths_by_input=chains,
                )
                for path in valid_paths:
                    single_loaded = set()
                    single = git_helpers.read_repository_file(
                        self.repo, path, revision=revision, loaded_paths=single_loaded
                    )
                    self.assertEqual(batched[path], single)
                    if revision is not None:
                        self.assertEqual(set(chains[path]), single_loaded)
                if revision is not None:
                    self.assertEqual(batched["a/link1.md"], "line1\r\nline2\r\n")
                    self.assertEqual(
                        chains["a/link1.md"], ("a/link1.md", "b/link2.md", "docs/real.md")
                    )

                # require_regular accepts regular/executable files and rejects symlinks.
                regular_batch = git_helpers.read_repository_files_batch(
                    self.repo,
                    ["docs/real.md", "scripts/run.sh"],
                    revision=revision,
                    require_regular=True,
                )
                self.assertEqual(set(regular_batch), {"docs/real.md", "scripts/run.sh"})
                with self.assertRaisesRegex(ValueError, "regular file"):
                    git_helpers.read_repository_files_batch(
                        self.repo, ["a/link1.md"], revision=revision, require_regular=True
                    )

                # Unsafe, escaping, cyclic, non-UTF-8 and missing paths are all rejected.
                for bad_path in (
                    "/tmp/outside",
                    "../outside.md",
                    "abs_escape.md",
                    "sub/rel_escape.md",
                    "cycle.md",
                    "c1.md",
                    "invalid.md",
                    "missing.md",
                ):
                    with self.subTest(revision=revision, bad_path=bad_path):
                        with self.assertRaises(ValueError):
                            git_helpers.read_repository_files_batch(
                                self.repo, [bad_path], revision=revision
                            )

        # Dangling symlinks fail closed at a revision even with allow_missing=True.
        with self.assertRaises(ValueError):
            git_helpers.resolve_revision_symlinks(
                self.repo, ["dangling.md"], revision=head, allow_missing=True
            )
        # Non-existent initial paths are skipped when allow_missing=True.
        self.assertEqual(
            git_helpers.resolve_revision_symlinks(
                self.repo, ["absent.md", "a/link1.md"], revision=head, allow_missing=True
            ),
            {"a/link1.md": ("a/link1.md", "b/link2.md", "docs/real.md")},
        )

    def test_symlink_resolution_and_snapshot_reads_stay_o1_subprocesses(self):
        module_count = 25
        modules = []
        for idx in range(module_count):
            mod = f"services/m{idx:02d}"
            modules.append({"path": mod, "layer": "domain", "dependencies": [], "role": f"owner {idx}"})
            self.write(f"{mod}/CLAUDE.md", f"# Owner {idx}\nBody for module {idx}\n".encode())
            (self.repo / f"{mod}/AGENTS.md").symlink_to("CLAUDE.md")
            self.write(f"{mod}/app.py", f"VALUE = {idx}\n".encode())

        rule_lines = []
        for idx in range(12):
            rule_id = f"guard.rule-{idx:02d}"
            detail_path = f"docs/rules/rule-{idx:02d}.md"
            if idx == 11:
                self.write(
                    "docs/rules/shared-rule.md",
                    (
                        f"---\nid: {rule_id}\ntitle: Rule {idx}\n"
                        "manifest: AGENTS.md#engineering-quality-policy\n---\n\n# Rule body\n"
                    ).encode(),
                )
                (self.repo / detail_path).symlink_to("shared-rule.md")
            else:
                self.write(
                    detail_path,
                    (
                        f"---\nid: {rule_id}\ntitle: Rule {idx}\n"
                        "manifest: AGENTS.md#engineering-quality-policy\n---\n\n# Rule body\n"
                    ).encode(),
                )
            rule_lines.append(
                f"  - id: {rule_id}\n"
                "    severity: block\n"
                "    scope: [backend]\n"
                f"    summary: Rule {idx} summary.\n"
                f"    details: {detail_path}\n"
                "    checker: review"
            )
        manifest = (
            "# Root\n\n<!-- the-guard-policy:start -->\n```yaml\n"
            "schema: the-guard-policy/v1\nrules:\n"
            + "\n".join(rule_lines)
            + "\n```\n<!-- the-guard-policy:end -->\n"
        )
        self.write("AGENTS.md", manifest.encode())
        self.write(
            ".guard/config.json",
            json.dumps({"topology": {"layers": {"domain": ["domain"]}, "modules": modules}}).encode(),
        )
        base = self.commit("25 symlinked modules and 12 rules")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)

        self.write("services/m00/app.py", b"VALUE = 999\n")
        head = self.commit("touch one module")

        candidate_paths = {
            path
            for idx in range(module_count)
            for path in (f"services/m{idx:02d}/AGENTS.md", f"services/m{idx:02d}/CLAUDE.md")
        }
        claude_oids = {
            _git(self.repo, "rev-parse", f"{head}:services/m{idx:02d}/CLAUDE.md")
            for idx in range(module_count)
        }

        # 1) resolved_document_paths uses O(1) subprocesses and never reads regular CLAUDE.md bodies.
        commands = []
        batched_oids = []
        real_batch = git_helpers.BaseFileReader._batch_contents

        def record_batch(reader, oids):
            batched_oids.extend(oids)
            return real_batch(reader, oids)

        with self.record_git(commands), patch.object(
            git_helpers.BaseFileReader, "_batch_contents", new=record_batch
        ):
            resolved = resolved_document_paths(self.repo, head, candidate_paths)
        self.assertTrue(all(f"services/m{idx:02d}/CLAUDE.md" in resolved for idx in range(module_count)))
        self.assertLessEqual(len(commands), 8)
        self.assertFalse(claude_oids.intersection(batched_oids))

        # 2) changed_document_paths also resolves symlinks in O(1) subprocesses without reading regular bodies.
        commands.clear()
        batched_oids.clear()
        agents_paths = [f"services/m{idx:02d}/AGENTS.md" for idx in range(module_count)]
        with self.record_git(commands), patch.object(
            git_helpers.BaseFileReader, "_batch_contents", new=record_batch
        ):
            changed = changed_document_paths(
                self.repo, agents_paths, base, head, ["services/m03/CLAUDE.md"]
            )
        self.assertEqual(changed, {"services/m03/AGENTS.md"})
        self.assertLessEqual(len(commands), 8)
        self.assertFalse(claude_oids.intersection(batched_oids))

        # 3) _snapshot_document_bodies reads all 25 symlinked docs in O(1) subprocesses with exact bodies.
        commands.clear()
        with self.record_git(commands):
            bodies = _snapshot_document_bodies(self.repo, set(agents_paths), head)
        self.assertLessEqual(len(commands), 8)
        self.assertEqual(len(bodies), module_count)
        for idx in range(module_count):
            self.assertEqual(
                bodies[f"services/m{idx:02d}/AGENTS.md"],
                f"# Owner {idx}\nBody for module {idx}\n",
            )

        # 4) load_policy batches all 12 rule detail files (including symlink) in O(1) subprocesses.
        config = load_config(self.repo, revision=head)
        commands.clear()
        with self.record_git(commands):
            policy = load_policy(self.repo, revision=head, config=config)
        self.assertEqual(len(policy.rules), 12)
        self.assertLessEqual(len(commands), 8)

        # 5) Full check-push scope + policy + contract digest pipeline stays O(1), not O(N),
        #    and matches single-file reads byte-for-byte.
        commands.clear()
        with self.record_git(commands):
            config = load_config(self.repo, revision=head)
            scope = collect_review_scope(self.repo, config=config)
            pol = load_policy(self.repo, revision=head, config=config)
            digest = compute_review_contract_digest(
                pol, config, repo_root=self.repo, revision=head, scope=scope
            )
        self.assertEqual(len(digest), 64)
        self.assertLess(len(commands), 35)
        with patch(
            "the_guard.review.session.read_repository_files_batch",
            side_effect=lambda root, paths, *, revision, **kw: {
                p: git_helpers.read_repository_file(root, p, revision=revision) for p in paths
            },
        ):
            single_digest = compute_review_contract_digest(
                pol, config, repo_root=self.repo, revision=head, scope=scope
            )
        self.assertEqual(digest, single_digest)

    def test_full_prompt_projects_declared_topology_by_scope_and_keeps_full_on_config_edit(self):
        self.assertEqual(REVIEW_CONTRACT_VERSION, "v3")
        unrelated_prose = "UNRELATED_PROSE_MARKER " + ("z" * 1500)
        retired_prose = "RETIRED_PROSE_MARKER"
        topology = {
            "layers": {
                "foundation": ["foundation"],
                "domain": ["foundation", "domain"],
                "surface": ["foundation", "domain", "surface"],
            },
            "modules": [
                {
                    "path": "services/touched",
                    "layer": "domain",
                    "dependencies": ["services/upstream"],
                    "role": "Touched domain owner",
                    "boundary_docs": ["docs/touched.md"],
                },
                {
                    "path": "services/upstream",
                    "layer": "foundation",
                    "dependencies": [],
                    "role": "Upstream foundation owner",
                    "boundary_docs": ["docs/upstream.md"],
                },
                {
                    "path": "services/downstream",
                    "layer": "surface",
                    "dependencies": ["services/touched"],
                    "role": "Downstream surface owner",
                    "boundary_docs": ["docs/downstream.md"],
                },
                {
                    "path": "services/unrelated",
                    "layer": "domain",
                    "dependencies": ["services/upstream"],
                    "role": unrelated_prose,
                    "boundary_docs": ["docs/unrelated.md"],
                },
                {
                    "path": "services/retired_mod",
                    "dependencies": [],
                    "retired": True,
                    "role": retired_prose,
                },
            ],
        }
        self.write("docs/touched.md", b"# Touched\n")
        self.write("docs/upstream.md", b"# Upstream\n")
        self.write("docs/downstream.md", b"# Downstream\n")
        self.write("docs/unrelated.md", b"# Unrelated\n")
        self.write("services/touched/app.py", b"x = 1\n")
        self.write(".guard/config.json", json.dumps({"topology": topology}).encode())
        base = self.commit("declare topology")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)

        # Case 1: .guard/config.json untouched -> project modules by (touched, neighbours, unrelated).
        self.write("services/touched/app.py", b"x = 2\n")
        self.commit("modify touched module only")
        prompt = build_review_prompt(self.repo, collect_review_scope(self.repo))
        topo_section = prompt.split("## Declared topology\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn(".guard/config.json", topo_section)
        self.assertIn("ARCHITECTURE.md", topo_section)
        self.assertNotIn("UNRELATED_PROSE_MARKER", prompt)
        self.assertNotIn("RETIRED_PROSE_MARKER", prompt)
        self.assertNotIn("docs/unrelated.md", prompt)
        rendered, _ = json.JSONDecoder().raw_decode(topo_section[topo_section.index("{"):])
        by_path = {m["path"]: m for m in rendered["modules"]}
        self.assertEqual(by_path["services/touched"]["role"], "Touched domain owner")
        self.assertEqual(by_path["services/touched"]["boundary_docs"], ["docs/touched.md"])
        self.assertEqual(by_path["services/upstream"]["role"], "Upstream foundation owner")
        self.assertNotIn("boundary_docs", by_path["services/upstream"])
        self.assertEqual(by_path["services/downstream"]["role"], "Downstream surface owner")
        self.assertNotIn("boundary_docs", by_path["services/downstream"])
        self.assertEqual(
            by_path["services/unrelated"],
            {"path": "services/unrelated", "layer": "domain", "dependencies": ["services/upstream"]},
        )
        self.assertEqual(
            by_path["services/retired_mod"],
            {"path": "services/retired_mod", "dependencies": [], "retired": True},
        )

        # Case 2: .guard/config.json modified -> STILL projects topology and adds diff-instead-of-dump guidance.
        topology["modules"][0]["role"] = "Touched domain owner v2"
        self.write(".guard/config.json", json.dumps({"topology": topology}).encode())
        self.commit("update config")
        prompt_full = build_review_prompt(self.repo, collect_review_scope(self.repo))
        topo_full_section = prompt_full.split("## Declared topology\n", 1)[1].split("\n## ", 1)[0]
        rendered_full, _ = json.JSONDecoder().raw_decode(
            topo_full_section[topo_full_section.index("{"):]
        )
        by_path_full = {m["path"]: m for m in rendered_full["modules"]}
        self.assertEqual(by_path_full["services/touched"]["role"], "Touched domain owner v2")
        self.assertNotIn("UNRELATED_PROSE_MARKER", topo_full_section)
        self.assertNotIn("RETIRED_PROSE_MARKER", topo_full_section)
        self.assertEqual(
            by_path_full["services/unrelated"],
            {"path": "services/unrelated", "layer": "domain", "dependencies": ["services/upstream"]},
        )
        self.assertEqual(
            by_path_full["services/retired_mod"],
            {"path": "services/retired_mod", "dependencies": [], "retired": True},
        )
        self.assertIn("Do NOT dump full `.guard/config.json` or full `ARCHITECTURE.md`", topo_full_section)
        self.assertIn(
            "Note: .guard/config.json changed in this branch; inspect its diff directly via the batch diff rather than dumping the entire file.",
            topo_full_section,
        )

    def test_scoped_boundary_docs_inline_only_touched_subpackages_and_keep_digest_symmetric(self):
        module_decl = {
            "path": "services/_shared",
            "layer": "foundation",
            "role": "Shared helpers",
            "boundary_docs": [
                "services/_shared/README.md",
                "services/_shared/docs/README.md",
                "services/_shared/auth/README.md",
                "services/_shared/auth/CLAUDE.md",
                "services/_shared/billing/README.md",
                "services/_shared/payments/AGENTS.md",
                "services/_shared/payments/guide.md",
                "docs/shared-contract.md",
            ],
        }
        inline_docs, pointer_docs = scoped_boundary_document_paths(
            module_decl, ["services/_shared/auth/tokens.py"]
        )
        self.assertIn("services/_shared/README.md", inline_docs)
        self.assertIn("services/_shared/docs/README.md", inline_docs)
        self.assertIn("services/_shared/auth/README.md", inline_docs)
        self.assertIn("services/_shared/auth/CLAUDE.md", inline_docs)
        self.assertIn("services/_shared/payments/guide.md", inline_docs)
        self.assertIn("docs/shared-contract.md", inline_docs)
        self.assertEqual(
            pointer_docs,
            {"services/_shared/billing/README.md", "services/_shared/payments/AGENTS.md"},
        )

        # End-to-end prompt loading + contract_digest symmetry + incremental delta scoping.
        self.write(".guard/config.json", json.dumps({"topology": {"modules": [module_decl]}}).encode())
        self.write("services/_shared/README.md", b"# Root Shared\nROOT_SHARED_BODY\n")
        self.write("services/_shared/docs/README.md", b"# Shared Docs\nDOCS_SUBFOLDER_BODY\n")
        self.write("services/_shared/auth/README.md", b"# Auth Subpkg\nAUTH_SUBPKG_BODY\n")
        self.write("services/_shared/auth/CLAUDE.md", b"# Auth Claude\nAUTH_CLAUDE_BODY\n")
        self.write("services/_shared/billing/README.md", b"# Billing Subpkg\nBILLING_SUBPKG_BODY\n")
        self.write("services/_shared/payments/AGENTS.md", b"# Payments Subpkg\nPAYMENTS_SUBPKG_BODY\n")
        self.write("services/_shared/payments/guide.md", b"# Payments Guide\nPAYMENTS_GUIDE_BODY\n")
        self.write("docs/shared-contract.md", b"# External Ref\nEXTERNAL_REF_BODY\n")
        self.write("services/_shared/auth/tokens.py", b"v = 1\n")
        self.write("services/_shared/billing/invoice.py", b"v = 1\n")
        base = self.commit("seed shared multi-subpackage module")
        _git(self.repo, "branch", "-f", "main", base)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)
        _git(self.repo, "switch", "-C", "topic")

        self.write("services/_shared/auth/tokens.py", b"v = 2\n")
        head1 = self.commit("touch auth subpackage only")
        scope1 = collect_review_scope(self.repo)
        cfg1 = load_config(self.repo, revision=head1)
        pol1 = load_policy(self.repo, revision=head1, config=cfg1)
        digest1 = compute_review_contract_digest(pol1, cfg1, repo_root=self.repo, revision=head1, scope=scope1)
        prompt1 = build_review_prompt(self.repo, scope1)
        self.assertIn("ROOT_SHARED_BODY", prompt1)
        self.assertIn("DOCS_SUBFOLDER_BODY", prompt1)
        self.assertIn("AUTH_SUBPKG_BODY", prompt1)
        self.assertIn("AUTH_CLAUDE_BODY", prompt1)
        self.assertIn("PAYMENTS_GUIDE_BODY", prompt1)
        self.assertIn("EXTERNAL_REF_BODY", prompt1)
        self.assertNotIn("BILLING_SUBPKG_BODY", prompt1)
        self.assertNotIn("PAYMENTS_SUBPKG_BODY", prompt1)
        self.assertIn(
            f"Untouched nested sub-package boundary docs (read on demand with `git show {head1}:<path>`):",
            prompt1,
        )
        self.assertIn("`services/_shared/billing/README.md`", prompt1)
        self.assertIn("`services/_shared/payments/AGENTS.md`", prompt1)

        # Editing an untouched sibling sub-package README upstream does NOT change contract_digest.
        _git(self.repo, "switch", "main")
        self.write("services/_shared/billing/README.md", b"# Billing Subpkg v2\nBILLING_UPDATED\n")
        main2 = self.commit("upstream edits untouched billing subpkg readme")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", main2)
        _git(self.repo, "switch", "topic")
        _git(self.repo, "rebase", "main")
        scope2 = collect_review_scope(self.repo)
        cfg2 = load_config(self.repo, revision=scope2.head_sha)
        pol2 = load_policy(self.repo, revision=scope2.head_sha, config=cfg2)
        digest2 = compute_review_contract_digest(pol2, cfg2, repo_root=self.repo, revision=scope2.head_sha, scope=scope2)
        self.assertEqual(digest2, digest1)

        # Editing the touched auth sub-package README upstream DOES change contract_digest.
        _git(self.repo, "switch", "main")
        self.write("services/_shared/auth/README.md", b"# Auth Subpkg v2\nAUTH_UPDATED\n")
        main3 = self.commit("upstream edits touched auth subpkg readme")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", main3)
        _git(self.repo, "switch", "topic")
        _git(self.repo, "rebase", "main")
        scope3 = collect_review_scope(self.repo)
        cfg3 = load_config(self.repo, revision=scope3.head_sha)
        pol3 = load_policy(self.repo, revision=scope3.head_sha, config=cfg3)
        digest3 = compute_review_contract_digest(pol3, cfg3, repo_root=self.repo, revision=scope3.head_sha, scope=scope3)
        self.assertNotEqual(digest3, digest1)

        # Incremental round touching billing injects billing/README.md without dumping untouched payments/AGENTS.md.
        run_architecture_review(self.repo, reviewer_fn=lambda _: {
            "verdict": "GO", "summary": "ok", "blocking_findings": [],
        })
        session = load_review_session(self.repo)
        assert session is not None
        self.write("services/_shared/billing/invoice.py", b"v = 2\n")
        self.commit("touch billing subpackage in round 2")
        scope4 = collect_review_scope(self.repo)
        delta4 = collect_incremental_scope(self.repo, scope4, session)
        inc_prompt = build_incremental_review_prompt(self.repo, scope4, session, delta4)
        self.assertIn("BILLING_UPDATED", inc_prompt)
        self.assertNotIn("PAYMENTS_SUBPKG_BODY", inc_prompt)

    def test_bounded_diff_excludes_inlined_files_from_batch_plan_and_coarser_batching_reduces_count(self):
        base = _git(self.repo, "rev-parse", "HEAD")
        self.write("services/a/first.py", ("a = " + "'x' * 50\n" * 12).encode())
        self.write("services/a/second.py", ("b = " + "'y' * 50\n" * 28).encode())
        self.write("services/a/third.py", ("c = " + "'z' * 50\n" * 28).encode())
        head = self.commit("three files for bounded diff")
        paths = ("services/a/first.py", "services/a/second.py", "services/a/third.py")

        rendered = _render_bounded_diff_section(
            self.repo, base, head, title="Delta", max_chars=500, paths=paths
        )
        batch_plan = rendered.split("### Session Batch Read Plan\n", 1)[1].split("\n```diff\n", 1)[0]
        self.assertNotIn("services/a/first.py", batch_plan)
        self.assertIn("services/a/second.py", batch_plan)
        self.assertIn("services/a/third.py", batch_plan)
        self.assertIn("do NOT re-read these already-inlined file(s) via `git diff`", rendered)

        all_inlined = _render_scope_manifest_section(
            self.repo, base, head, title="Delta", paths=paths, batch_paths=()
        )
        self.assertIn("services/a/first.py", all_inlined)
        self.assertIn("All changed files are inlined in full below", all_inlined)
        self.assertNotIn("Batch 1/", all_inlined)

        # Coarser batching defaults (max_files=20, max_lines=1800, max_batches=8) collapse 30 small files into <= 2 batches.
        synthetic_entries = [(50, 10, f"services/mod/file_{i:02d}.py", 0) for i in range(30)]
        batches = _group_entries_into_batches(
            synthetic_entries, command_prefix="git -C /repo diff a..b --"
        )
        self.assertLessEqual(len(batches), 2)

    def test_scoped_boundary_external_symlink_target_edit_invalidates_rebased_carry_forward(self):
        module_decl = {
            "path": "services/_shared",
            "layer": "foundation",
            "role": "Shared helpers",
            "boundary_docs": [
                "services/_shared/auth/README.md",
                "services/_shared/billing/README.md",
            ],
        }
        filler = "\n".join(f"rule line {i}" for i in range(25))
        initial_auth = f"auth header v1\n{filler}\nauth footer v1\n"
        self.write(".guard/config.json", json.dumps({"topology": {"modules": [module_decl]}}).encode())
        self.write("docs/auth-owner.md", initial_auth.encode())
        self.write("docs/billing-owner.md", b"# Billing Owner\nUNTOUCHED_BILLING_SYMLINK_BODY\n")
        (self.repo / "services/_shared/auth").mkdir(parents=True, exist_ok=True)
        (self.repo / "services/_shared/billing").mkdir(parents=True, exist_ok=True)
        (self.repo / "services/_shared/auth/README.md").symlink_to("../../../docs/auth-owner.md")
        (self.repo / "services/_shared/billing/README.md").symlink_to("../../../docs/billing-owner.md")
        base = self.commit("seed external symlink subpackage boundaries")
        _git(self.repo, "branch", "-f", "main", base)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)
        _git(self.repo, "switch", "-C", "topic")

        # Branch edits ONLY the external symlink target docs/auth-owner.md (footer).
        branch_auth = f"auth header v1\n{filler}\nauth footer branch edit\n"
        self.write("docs/auth-owner.md", branch_auth.encode())
        head1 = self.commit("edit external symlink target footer")
        scope1 = collect_review_scope(self.repo)
        cfg1 = load_config(self.repo, revision=head1)
        pol1 = load_policy(self.repo, revision=head1, config=cfg1)

        scoped_docs = scoped_contract_document_paths(
            cfg1, scope1, {"services/_shared"}, repo_root=self.repo, revision=head1
        )
        self.assertIn("services/_shared/auth/README.md", scoped_docs)
        self.assertNotIn("services/_shared/billing/README.md", scoped_docs)

        prompt1 = build_review_prompt(self.repo, scope1)
        self.assertIn("auth footer branch edit", prompt1)
        self.assertNotIn("UNTOUCHED_BILLING_SYMLINK_BODY", prompt1)
        self.assertIn("`services/_shared/billing/README.md`", prompt1)

        digest1 = compute_review_contract_digest(pol1, cfg1, repo_root=self.repo, revision=head1, scope=scope1)
        first = run_architecture_review(self.repo, reviewer_fn=lambda _: {
            "verdict": "GO", "summary": "reviewed external symlink boundary", "blocking_findings": [],
        })
        self.assertEqual(first.verdict, "GO")
        session = load_review_session(self.repo)
        assert session is not None

        # Upstream main edits the remaining contract text (header) of docs/auth-owner.md,
        # and topic rebases cleanly keeping the exact same branch patch_digest.
        _git(self.repo, "switch", "main")
        upstream_auth = f"auth header UPSTREAM CONTRACT CHANGE\n{filler}\nauth footer v1\n"
        self.write("docs/auth-owner.md", upstream_auth.encode())
        main2 = self.commit("upstream edits external symlink target header")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", main2)
        _git(self.repo, "switch", "topic")
        _git(self.repo, "rebase", "main")

        scope2 = collect_review_scope(self.repo)
        self.assertEqual(scope2.patch_digest, scope1.patch_digest)
        cfg2 = load_config(self.repo, revision=scope2.head_sha)
        pol2 = load_policy(self.repo, revision=scope2.head_sha, config=cfg2)
        digest2 = compute_review_contract_digest(pol2, cfg2, repo_root=self.repo, revision=scope2.head_sha, scope=scope2)
        self.assertNotEqual(digest2, digest1)
        self.assertIsNone(
            resolve_or_carry_forward_receipt(self.repo, scope2, persist=False, config=cfg2, policy=pol2)
        )

        # Incremental boundary refresh delivers the upstream contract change diff for the symlinked doc.
        inc_prompt = build_incremental_review_prompt(
            self.repo,
            scope2,
            session,
            None,
            receipt_contract_changed=True,
            same_branch_patch=True,
            policy=pol2,
            config=cfg2,
        )
        self.assertIn("auth header UPSTREAM CONTRACT CHANGE", inc_prompt)
        self.assertNotIn("UNTOUCHED_BILLING_SYMLINK_BODY", inc_prompt)

    def test_multi_module_nested_symlink_boundaries_keep_git_cat_file_constant(self):
        modules = []
        for idx in range(8):
            mod = f"services/mod{idx}"
            modules.append({
                "path": mod,
                "layer": "domain",
                "role": f"Owner {idx}",
                "boundary_docs": [f"{mod}/untouched/README.md"],
            })
            self.write(f"docs/mod{idx}-untouched.md", f"# Untouched {idx}\n".encode())
            (self.repo / mod / "untouched").mkdir(parents=True, exist_ok=True)
            (self.repo / mod / "untouched/README.md").symlink_to(f"../../../docs/mod{idx}-untouched.md")
            self.write(f"{mod}/live/app.py", b"x = 1\n")
        self.write(".guard/config.json", json.dumps({"topology": {"modules": modules}}).encode())
        base = self.commit("seed 8 modules with nested symlink boundaries")
        _git(self.repo, "branch", "-f", "main", base)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)
        _git(self.repo, "switch", "-C", "topic")

        for idx in range(8):
            self.write(f"services/mod{idx}/live/app.py", b"x = 2\n")
        head = self.commit("touch all 8 modules without touching nested symlinks")
        scope = collect_review_scope(self.repo)
        cfg = load_config(self.repo, revision=head)
        pol = load_policy(self.repo, revision=head, config=cfg)

        digest_cmds: list[list[str]] = []
        with (
            self.record_git(digest_cmds),
            patch(
                "the_guard.review.documents.resolve_revision_symlinks",
                wraps=git_helpers.resolve_revision_symlinks,
            ) as doc_symlinks,
            patch(
                "the_guard.review.session.resolve_revision_symlinks",
                wraps=git_helpers.resolve_revision_symlinks,
            ) as sess_symlinks,
        ):
            compute_review_contract_digest(pol, cfg, repo_root=self.repo, revision=head, scope=scope)
        self.assertEqual(doc_symlinks.call_count, 1)
        self.assertEqual(sess_symlinks.call_count, 0)
        self.assertLessEqual(len([cmd for cmd in digest_cmds if "cat-file" in cmd]), 3)

        prompt_cmds: list[list[str]] = []
        with (
            self.record_git(prompt_cmds),
            patch(
                "the_guard.review.documents.resolve_revision_symlinks",
                wraps=git_helpers.resolve_revision_symlinks,
            ) as prompt_symlinks,
        ):
            prompt = build_review_prompt(self.repo, scope, config=cfg, policy=pol)
        self.assertLessEqual(prompt_symlinks.call_count, 3)
        self.assertLessEqual(len([cmd for cmd in prompt_cmds if "cat-file" in cmd]), 4)
        for idx in range(8):
            self.assertIn(f"`services/mod{idx}/untouched/README.md`", prompt)
            self.assertNotIn(f"# Untouched {idx}", prompt)

        run_architecture_review(self.repo, reviewer_fn=lambda _: {
            "verdict": "GO", "summary": "reviewed 8 modules", "blocking_findings": [],
        })
        session = load_review_session(self.repo)
        assert session is not None
        self.write("services/mod0/live/app.py", b"x = 3\n")
        self.commit("round 2 edit in mod0")
        scope2 = collect_review_scope(self.repo)
        delta2 = collect_incremental_scope(self.repo, scope2, session)
        inc_cmds: list[list[str]] = []
        with (
            self.record_git(inc_cmds),
            patch(
                "the_guard.review.documents.resolve_revision_symlinks",
                wraps=git_helpers.resolve_revision_symlinks,
            ) as inc_symlinks,
        ):
            build_incremental_review_prompt(
                self.repo, scope2, session, delta2, receipt_contract_changed=True
            )
        self.assertLessEqual(inc_symlinks.call_count, 4)
        self.assertLessEqual(len([cmd for cmd in inc_cmds if "cat-file" in cmd]), 8)

    def test_resolve_revision_symlinks_strict_vs_ignore_invalid_and_o1_batching(self):
        self.write(".claude/skills/demo/SKILL.md", b"# Demo skill\n")
        self.write("docs/real.md", b"# Real doc\n")
        (self.repo / ".agents").mkdir(parents=True, exist_ok=True)
        (self.repo / ".agents/skills").symlink_to("../.claude/skills")
        (self.repo / "dangling.md").symlink_to("missing.md")
        (self.repo / "abs_escape.md").symlink_to("/tmp/outside-file")
        (self.repo / "sub").mkdir(parents=True, exist_ok=True)
        (self.repo / "sub/rel_escape.md").symlink_to("../../outside.md")
        (self.repo / "c1.md").symlink_to("c2.md")
        (self.repo / "c2.md").symlink_to("c1.md")
        (self.repo / "b").mkdir(parents=True, exist_ok=True)
        (self.repo / "a").mkdir(parents=True, exist_ok=True)
        (self.repo / "b/link2.md").symlink_to("../docs/real.md")
        (self.repo / "a/link1.md").symlink_to("../b/link2.md")

        # Build a 41-hop symlink chain exceeding _MAX_SYMLINK_HOPS (40).
        hop_count = git_helpers._MAX_SYMLINK_HOPS + 1
        for idx in range(hop_count):
            target = f"h{idx + 1}.md" if idx + 1 < hop_count else "../docs/real.md"
            (self.repo / "hops").mkdir(parents=True, exist_ok=True)
            (self.repo / f"hops/h{idx}.md").symlink_to(target)

        # Add multiple valid and directory symlinks to verify O(1) subprocess batching.
        for idx in range(12):
            self.write(f"batch/real_{idx:02d}.md", f"# Real {idx}\n".encode())
            (self.repo / f"batch/valid_{idx:02d}.md").symlink_to(f"real_{idx:02d}.md")
            (self.repo / f"batch/dir_{idx:02d}").symlink_to("../.claude/skills")

        base_commit = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "add", "-A")
        # Inject non-UTF-8 symlink target blob and a gitlink + symlink-to-gitlink directly into index.
        bad_utf8_oid = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo,
            input=b"\xff\xfe/bad.md",
            capture_output=True,
            check=True,
        ).stdout.decode("ascii").strip()
        _git(
            self.repo,
            "update-index",
            "--add",
            "--cacheinfo",
            f"120000,{bad_utf8_oid},bad_utf8_link",
        )
        _git(
            self.repo,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{base_commit},vendor/submod",
        )
        submod_link_oid = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo,
            input=b"vendor/submod",
            capture_output=True,
            check=True,
        ).stdout.decode("ascii").strip()
        _git(
            self.repo,
            "update-index",
            "--add",
            "--cacheinfo",
            f"120000,{submod_link_oid},link_to_submod",
        )
        _git(self.repo, "commit", "-m", "mixed valid and invalid symlinks")
        head = _git(self.repo, "rev-parse", "HEAD")

        # 1) Strict mode (default ignore_invalid=False) fails closed on every invalid/non-regular target.
        for bad_path in (
            ".agents/skills",
            "dangling.md",
            "abs_escape.md",
            "sub/rel_escape.md",
            "c1.md",
            "hops/h0.md",
            "bad_utf8_link",
            "vendor/submod",
            "link_to_submod",
            ".claude/skills",
            "../outside.md",
            "/tmp/abs.md",
        ):
            with self.subTest(strict_bad=bad_path):
                with self.assertRaises(ValueError):
                    git_helpers.resolve_revision_symlinks(
                        self.repo, [bad_path], revision=head
                    )
        with self.assertRaisesRegex(ValueError, "regular file"):
            resolved_document_paths(self.repo, head, [".agents/skills"])

        # 2) ignore_invalid=True drops every invalid entry while keeping valid chains in O(1) subprocesses.
        mixed_paths = [
            ".agents/skills",
            "dangling.md",
            "abs_escape.md",
            "sub/rel_escape.md",
            "c1.md",
            "bad_utf8_link",
            "vendor/submod",
            "link_to_submod",
            ".claude/skills",
            "missing.md",
            "../outside.md",
            "/tmp/abs.md",
            "a/link1.md",
            "docs/real.md",
            *(f"batch/dir_{idx:02d}" for idx in range(12)),
            *(f"batch/valid_{idx:02d}.md" for idx in range(12)),
        ]
        commands: list[list[str]] = []
        with self.record_git(commands):
            resolved = git_helpers.resolve_revision_symlinks(
                self.repo, mixed_paths, revision=head, ignore_invalid=True
            )
        expected = {
            "a/link1.md": ("a/link1.md", "b/link2.md", "docs/real.md"),
            "docs/real.md": ("docs/real.md",),
            **{
                f"batch/valid_{idx:02d}.md": (
                    f"batch/valid_{idx:02d}.md",
                    f"batch/real_{idx:02d}.md",
                )
                for idx in range(12)
            },
        }
        self.assertEqual(resolved, expected)
        self.assertLessEqual(len(commands), 8)

        # Over-hop symlink chain is dropped under ignore_invalid=True without breaking valid siblings.
        over_hop_resolved = git_helpers.resolve_revision_symlinks(
            self.repo,
            ["hops/h0.md", "a/link1.md", ".agents/skills"],
            revision=head,
            ignore_invalid=True,
        )
        self.assertEqual(
            over_hop_resolved,
            {"a/link1.md": ("a/link1.md", "b/link2.md", "docs/real.md")},
        )

        # resolved_document_paths(..., ignore_invalid=True) keeps direct paths and resolves valid symlinks.
        doc_paths = resolved_document_paths(
            self.repo,
            head,
            [".agents/skills", "dangling.md", "a/link1.md"],
            ignore_invalid=True,
        )
        self.assertEqual(
            doc_paths,
            {".agents/skills", "dangling.md", "a/link1.md", "b/link2.md", "docs/real.md"},
        )

    def test_directory_symlink_in_sibling_and_branch_changes_does_not_fail_review_scope_or_plan(self):
        self.write(
            ".guard/config.json",
            json.dumps(
                {
                    "topology": {
                        "layers": {"domain": ["domain"]},
                        "modules": [
                            {"path": "services/a", "layer": "domain", "dependencies": [], "role": "owner a"},
                            {"path": "services/b", "layer": "domain", "dependencies": [], "role": "owner b"},
                        ],
                    },
                    "review": {"blueprint_globs": ["docs/plans/*.md"]},
                }
            ).encode(),
        )
        self.write(".claude/skills/demo/SKILL.md", b"# Skill\n")
        self.write("services/a/app.py", b"A = 1\n")
        self.write("services/b/app.py", b"B = 1\n")
        self.write("docs/plans/shared.md", b"# Shared plan\n")
        base = self.commit("base with skills directory and modules")
        _git(self.repo, "branch", "-f", "main", base)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", base)

        # Sibling branch commits a directory symlink (.agents/skills -> ../.claude/skills)
        # alongside a task blueprint and gets reviewed so a retained session exists.
        _git(self.repo, "switch", "-C", "sibling-dir-symlink", base)
        (self.repo / ".agents").mkdir(parents=True, exist_ok=True)
        (self.repo / ".agents/skills").symlink_to("../.claude/skills")
        self.write("docs/plans/sibling.md", b"# Sibling blueprint\n")
        self.write("services/a/app.py", b"A = 2\n")
        self.commit("sibling adds directory symlink and blueprint")
        run_architecture_review(
            self.repo,
            reviewer_fn=lambda _: {
                "verdict": "GO",
                "summary": "reviewed sibling",
                "blocking_findings": [],
            },
        )
        sibling_session = load_review_session(self.repo, branch="sibling-dir-symlink")
        assert sibling_session is not None
        self.assertIn("docs/plans/sibling.md", sibling_session.task_blueprint_anchors)

        # Candidate branch starts from main, adds its own directory symlink and dangling symlink
        # alongside a valid symlink and production edit (disjoint from sibling branch).
        _git(self.repo, "switch", "-C", "topic-with-dir-symlink", base)
        (self.repo / ".cursor").mkdir(parents=True, exist_ok=True)
        (self.repo / ".cursor/skills").symlink_to("../.claude/skills")
        (self.repo / "dangling-note.txt").symlink_to("no-such-file.txt")
        (self.repo / "docs/plans/shared-alias.md").symlink_to("shared.md")
        self.write("services/b/app.py", b"B = 2\n")
        head = self.commit("topic adds directory symlink and edits module b")

        # 1) collect_review_scope and _branch_change_overlaps_scope succeed without CHECKER_UNAVAILABLE.
        scope = collect_review_scope(self.repo)
        self.assertIn(".cursor/skills", scope.changed_files)
        self.assertIn("services/b/app.py", scope.reviewable_files)
        self.assertNotIn("docs/plans/sibling.md", scope.task_blueprint_anchors)
        self.assertFalse(_branch_change_overlaps_scope(self.repo, scope, sibling_session))

        # 2) Valid regular-file symlink alias overlap still works when sibling touches the target.
        _git(self.repo, "switch", "-C", "sibling-alias-overlap", base)
        self.write("docs/plans/shared.md", b"# Shared plan updated\n")
        self.commit("sibling updates shared plan")
        run_architecture_review(
            self.repo,
            reviewer_fn=lambda _: {
                "verdict": "GO",
                "summary": "reviewed shared plan",
                "blocking_findings": [],
            },
        )
        overlap_session = load_review_session(self.repo, branch="sibling-alias-overlap")
        assert overlap_session is not None
        _git(self.repo, "switch", "topic-with-dir-symlink")
        self.assertTrue(_branch_change_overlaps_scope(self.repo, scope, overlap_session))

        # 3) applicable_policy_rules resolves changed_symlinks in one batched ignore_invalid=True call.
        cfg = load_config(self.repo, revision=head)
        pol = load_policy(self.repo, revision=head, config=cfg)
        with patch(
            "the_guard.review.session.resolve_revision_symlinks",
            wraps=git_helpers.resolve_revision_symlinks,
        ) as sess_symlinks:
            applicable_policy_rules(
                pol, scope, cfg, {"services/b"}, repo_root=self.repo, revision=head
            )
        self.assertEqual(sess_symlinks.call_count, 1)
        self.assertTrue(sess_symlinks.call_args.kwargs.get("ignore_invalid"))

        # 4) plan_architecture_review and `guard review --plan --json` succeed (exit 0, not exit 3).
        with tempfile.TemporaryDirectory() as fake_td:
            fake_home = Path(fake_td) / "home"
            (fake_home / ".claude").mkdir(parents=True)
            fake_bin = fake_home / ".local/bin"
            fake_bin.mkdir(parents=True)
            claude_bin = fake_bin / "claude"
            claude_bin.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            claude_bin.chmod(0o755)
            (fake_home / ".claude/.credentials.json").write_text(
                json.dumps({"claudeAiOauth": {"accessToken": "tok"}}),
                encoding="utf-8",
            )
            ro_env = {
                "HOME": str(fake_home),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "THE_GUARD_REVIEW_PROVIDER": "claude",
            }
            plan = plan_architecture_review(self.repo, env=ro_env)
            self.assertEqual(plan.mode, "full")
            self.assertEqual(plan.provider, "claude")
            self.assertEqual(plan.static_findings, ())
            with patch.dict("os.environ", ro_env, clear=False):
                code = review_cli.main(
                    ["--repo-root", str(self.repo), "--plan", "--json"],
                    _from_root_cli=True,
                )
            self.assertEqual(code, 0)
