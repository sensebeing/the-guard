"""Architecture review session: incremental scope, rebuttals, and carry-forward.

Contract: incremental sessions bind reviewed scope and patch IDs; invalid continuation never issues GO.
"""

from __future__ import annotations

from dataclasses import replace
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock

from the_guard import auto_update, cli as root_cli
from the_guard.review import ReviewPlan, documents as review_docs, plan_architecture_review, provider as review_provider, session
from the_guard.review.cli import main as review_main, should_update_after_review
from the_guard.review.engine import (
    _evaluate_session_contract_invalidation,
    build_review_prompt,
    collect_incremental_scope,
    collect_review_scope,
    evaluate_snapshot_preflight,
    load_review_session,
    resolve_or_carry_forward_receipt,
    run_architecture_review,
    save_review_session,
)
from the_guard.review.contract import CONFIG_SCHEMA, ReviewOutput, ReviewScope
from the_guard.review.documents import (
    architecture_blueprint_paths,
    architecture_document_paths,
    resolve_scope_modules,
)
from the_guard.review.prompt import (
    _DocumentBudget,
    _PriorModuleContextUnavailable,
    _parse_numstat_entries,
    _render_module_context_delta,
    _snapshot_context,
    build_incremental_review_prompt,
)
from the_guard.review.provider import probe_environment, record_provider_cooldown, record_working_provider
from the_guard.review.repository import (
    _collect_branch_delta,
    _is_same_per_file_branch_patch,
    compute_review_contract_digest,
    contract_change_causes,
    diagnose_reviewability_changes,
    load_valid_receipt,
    review_logs_dir,
)
from the_guard.review.session import ReviewResult, ReviewRunLogger
from the_guard.config import (
    GuardConfig,
    effective_instruction_file,
    load_config,
    root_contract_document_paths,
)
from the_guard.hooks import main_push_gate
from the_guard.policy import Policy, PolicyError, Rule, load_policy
from the_guard.topology.configured import check_configured
from architecture_review_support import (
    ArchitectureReviewTestCase,
    _git,
    _write_exec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_CLI = REPO_ROOT / "bin/guard"


class ArchitectureReviewSessionTests(ArchitectureReviewTestCase):
    def test_rule_scope_projects_global_paths_and_glob_descendants(self) -> None:
        applies = session.rule_applies_to_modules
        self.assertTrue(applies({}, set()))
        self.assertTrue(applies({"scope_prefixes": []}, set()))
        self.assertTrue(applies({"scope_prefixes": [""]}, set()))
        self.assertTrue(applies({"scope_prefixes": ["services/a/"]}, {"services/a/module"}))
        self.assertTrue(applies({"scope_prefixes": ["services/a"]}, {"services/ab"}))
        self.assertFalse(applies({"scope_prefixes": ["services/a/"]}, {"services/ab"}))
        self.assertTrue(applies({"scope_prefixes": ["*.py"]}, {"services/a"}))
        self.assertTrue(applies({"scope_prefixes": ["services/a????.py"]}, {"services/a"}))
        self.assertFalse(applies({"scope_prefixes": ["services/a????.py"]}, {"services/b"}))
        self.assertTrue(applies({"scope_prefixes": ["services/a[!b]foo.py"]}, {"services/a"}))
        self.assertFalse(applies({"scope_prefixes": ["services/a[b-z]foo.py"]}, {"services/a"}))
        self.assertTrue(applies({"scope_prefixes": ["services/[ab]/internal/*.py"]}, {"services/a"}))
        self.assertFalse(applies({"scope_prefixes": ["services/[ab]/internal/*.py"]}, {"services/c"}))

    def test_object_only_push_carries_review_from_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, _ = self._init_repo(root)
            review_tree = root / "review"
            _git(repo, "worktree", "add", "-b", "review", str(review_tree), "main")
            (review_tree / "service.py").write_text("VALUE = 1\n", encoding="utf-8")
            _git(review_tree, "add", "service.py")
            _git(review_tree, "commit", "-m", "Reviewed change")
            reviewed = run_architecture_review(review_tree, reviewer_fn=lambda _: {
                "verdict": "GO", "summary": "Reviewed change", "blocking_findings": [],
            })
            base = _git(repo, "rev-parse", "HEAD")
            tree = _git(repo, "rev-parse", f"{reviewed.head_sha}^{{tree}}")
            replay = _git(repo, "commit-tree", tree, "-p", base, "-m", "Replay reviewed change")
            update = f"{replay} {replay} refs/heads/main {base}\n"
            self.assertEqual(main_push_gate(repo, update), 0)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), base)
            self.assertEqual(load_review_session(review_tree).last_head_sha, reviewed.head_sha)
            self.assertIsNone(load_review_session(repo))
            scope = collect_review_scope(repo, main_branch=base, head_ref=replay)
            self.assertEqual(resolve_or_carry_forward_receipt(repo, scope)["head_sha"], replay)
            self.assertEqual(load_review_session(review_tree).last_head_sha, reviewed.head_sha)
            self.assertIsNone(load_review_session(repo))

            (review_tree / "service.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(review_tree, "commit", "-am", "Unreviewed change")
            tree = _git(review_tree, "rev-parse", "HEAD^{tree}")
            unreviewed = _git(repo, "commit-tree", tree, "-p", base, "-m", "Replay unreviewed change")
            with redirect_stderr(StringIO()) as stderr:
                self.assertEqual(main_push_gate(repo, update.replace(replay, unreviewed)), 2)
            self.assertIn("missing review receipt", stderr.getvalue())
            with redirect_stderr(StringIO()) as stderr:
                self.assertEqual(main_push_gate(repo, update.replace(base, "a" * 40)), 2)
            self.assertEqual(stderr.getvalue(), "NO-GO: remote target commit is not fetched locally; run git fetch and retry.\n")

    def test_object_only_push_can_reuse_review_across_an_advanced_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = "docs/plan.md"
            repo, _ = self._init_repo(root, review={"blueprint_globs": [plan]})
            review_tree = root / "review"
            _git(repo, "worktree", "add", "-b", "review", str(review_tree), "main")
            (review_tree / "service.py").write_text("VALUE = 1\n", encoding="utf-8")
            (review_tree / plan).write_text("Keep exactly one owner.\n", encoding="utf-8")
            _git(review_tree, "add", "service.py", plan)
            _git(review_tree, "commit", "-m", "Reviewed change")
            reviewed = run_architecture_review(review_tree, reviewer_fn=lambda _: {
                "verdict": "GO", "summary": "Reviewed change", "blocking_findings": [],
            })

            (repo / "other.py").write_text("UPSTREAM = True\n", encoding="utf-8")
            _git(repo, "add", "other.py")
            _git(repo, "commit", "-m", "Advance remote baseline")
            base = _git(repo, "rev-parse", "HEAD")
            _git(review_tree, "rebase", base)
            (review_tree / "notes.md").write_text("Non-reviewable notes\n", encoding="utf-8")
            _git(review_tree, "add", "notes.md")
            _git(review_tree, "commit", "-m", "Document the replay")
            tree = _git(review_tree, "rev-parse", "HEAD^{tree}")
            replay = _git(repo, "commit-tree", tree, "-p", base, "-m", "Replay on advanced base")
            scope = collect_review_scope(repo, main_branch=base, head_ref=replay)
            self.assertNotEqual(scope.patch_digest, reviewed.patch_digest)
            self.assertNotEqual(scope.merge_base, reviewed.merge_base)
            self.assertEqual(main_push_gate(repo, f"{replay} {replay} refs/heads/main {base}\n"), 0)
            self.assertIsNone(load_valid_receipt(repo, scope.patch_digest))
            self.assertIsNone(load_review_session(repo))
            # Carry the receipt with the recipient commit actually checked out.
            _git(repo, "merge", "--ff-only", replay)
            carried = resolve_or_carry_forward_receipt(repo, scope)
            self.assertEqual(carried["merge_base"], base)
            self.assertEqual(carried["head_sha"], replay)
            self.assertEqual(load_review_session(review_tree).last_patch_digest, reviewed.patch_digest)
            recipient = load_review_session(repo)
            self.assertEqual((recipient.last_head_sha, recipient.last_patch_digest), (replay, scope.patch_digest))
            donor = load_review_session(review_tree)
            self.assertEqual(donor.task_blueprint_anchors, {plan: (reviewed.head_sha,)})
            self.assertEqual(recipient.task_blueprint_anchors, donor.task_blueprint_anchors)

    def test_incremental_blueprint_symlink_change_uses_only_physical_diff_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td), review={"blueprint_globs": ["docs/plan.md"]})
            source = repo / "docs/plan-source.txt"
            source.write_text("Initial owner constraint.\n")
            (repo / "docs/plan.md").symlink_to(source.name)
            _git(repo, "add", "docs")
            _git(repo, "commit", "-m", "Record blueprint")
            run_architecture_review(repo, reviewer_fn=lambda _: {
                "verdict": "GO", "summary": "Reviewed", "blocking_findings": [],
            })
            prior = load_review_session(repo)
            source.write_text("Changed owner constraint.\n" + "Additional detail.\n" * 4200)
            _git(repo, "commit", "-am", "Update blueprint target")
            scope = collect_review_scope(repo)
            delta = collect_incremental_scope(repo, scope, prior)
            self.assertEqual(delta.reviewable_files, ("docs/plan-source.txt",))
            self.assertEqual(delta.changed_blueprints, ("docs/plan.md",))
            prompt = build_incremental_review_prompt(repo, scope, prior, delta)
            self.assertIn("docs/plan.md", prompt)
            self.assertIn("docs/plan-source.txt", prompt)

    def test_object_only_push_checks_retained_blueprint_from_another_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = "docs/plan.md"
            repo, _ = self._init_repo(root, review={"blueprint_globs": [plan]})
            _git(repo, "switch", "main")
            (repo / "obsolete.py").write_text("enabled = False\n")
            _git(repo, "add", "obsolete.py")
            _git(repo, "commit", "-m", "Record obsolete owner")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            donor = root / "donor"
            _git(repo, "worktree", "add", "-b", "review", str(donor), "main")
            (donor / plan).write_text("Keep exactly one owner.\n")
            _git(donor, "add", plan)
            _git(donor, "rm", "obsolete.py")
            _git(donor, "commit", "-m", "Review binding plan")

            def reviewer(_):
                return {"verdict": "GO", "summary": "Reviewed", "blocking_findings": []}

            reviewed = run_architecture_review(donor, reviewer_fn=reviewer)
            (donor / ".guard/config.json").write_text("{}\n")
            _git(donor, "commit", "-am", "Disable new blueprint discovery")
            base = run_architecture_review(donor, reviewer_fn=reviewer).head_sha
            self.assertEqual(load_review_session(donor).task_blueprint_anchors[plan], (reviewed.head_sha,))
            self.assertIsNone(load_review_session(repo))

            _git(donor, "rm", plan)
            tree = _git(donor, "write-tree")
            base_tree = _git(repo, "rev-parse", f"{base}^{{tree}}")
            replayed_base = _git(repo, "commit-tree", base_tree, "-p", "main", "-m", "Replay the baseline")
            for remote in (base, replayed_base):
                with self.subTest(remote=remote):
                    target = _git(repo, "commit-tree", tree, "-p", remote, "-m", "Remove retained blueprint")
                    scope = collect_review_scope(repo, main_branch=remote, head_ref=target)
                    self.assertEqual(scope.reviewable_files, (plan,))
                    prompt = build_review_prompt(repo, scope)
                    self.assertIn("Keep exactly one owner", prompt)
                    self.assertIn("[deleted", prompt.lower())
                    update = f"{target} {target} refs/heads/main {remote}\n"
                    with redirect_stderr(StringIO()) as stderr:
                        self.assertEqual(main_push_gate(repo, update), 2)
                    self.assertIn("missing review receipt", stderr.getvalue())
            self.assertIsNone(load_review_session(repo))

    def test_landed_upstream_blueprints_do_not_pollute_sibling_worktree_reviews(self) -> None:
        upstream_plan = "docs/plans/upstream.md"
        sibling_plan = "docs/plans/sibling.md"

        def go(_):
            return {"verdict": "GO", "summary": "Reviewed", "blocking_findings": []}

        for landing in ("fast-forward", "tree-replay"):
            with self.subTest(landing=landing), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo, _ = self._init_repo(root, review={"blueprint_globs": ["docs/plans/*.md"]})
                _git(repo, "switch", "main")
                baseline = _git(repo, "rev-parse", "HEAD")
                upstream = root / "upstream"
                sibling = root / "sibling"
                _git(repo, "worktree", "add", "-b", "upstream", str(upstream), "main")
                _git(repo, "worktree", "add", "-b", "sibling", str(sibling), "main")

                (sibling / "docs/plans").mkdir(parents=True)
                (sibling / sibling_plan).write_text("Sibling binding plan.\n", encoding="utf-8")
                (sibling / "sibling.py").write_text("SIBLING = 1\n", encoding="utf-8")
                _git(sibling, "add", "docs/plans/sibling.md", "sibling.py")
                _git(sibling, "commit", "-m", "Record sibling blueprint")
                reviewed_sibling = run_architecture_review(sibling, reviewer_fn=go)
                self.assertEqual(
                    load_review_session(sibling).task_blueprint_anchors,
                    {sibling_plan: (reviewed_sibling.head_sha,)},
                )

                (upstream / "docs/plans").mkdir(parents=True)
                (upstream / upstream_plan).write_text("Upstream binding plan.\n", encoding="utf-8")
                (upstream / "upstream.py").write_text("UPSTREAM = 1\n", encoding="utf-8")
                _git(upstream, "add", "docs/plans/upstream.md", "upstream.py")
                _git(upstream, "commit", "-m", "Record upstream blueprint")
                reviewed_upstream = run_architecture_review(upstream, reviewer_fn=go)
                upstream_head = reviewed_upstream.head_sha
                if landing == "fast-forward":
                    _git(repo, "merge", "--ff-only", "upstream")
                else:
                    tree = _git(repo, "rev-parse", f"{upstream_head}^{{tree}}")
                    replay = _git(
                        repo, "commit-tree", tree, "-p", baseline, "-m", "Replay upstream blueprint"
                    )
                    _git(repo, "merge", "--ff-only", replay)
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                landed = _git(repo, "rev-parse", "HEAD")

                _git(sibling, "rebase", "main")
                scope = collect_review_scope(sibling)
                self.assertEqual(scope.merge_base, landed)
                self.assertEqual(
                    scope.task_blueprint_anchors, {sibling_plan: (reviewed_sibling.head_sha,)}
                )
                carried = resolve_or_carry_forward_receipt(sibling, scope)
                self.assertIsNotNone(carried)
                assert carried is not None
                self.assertEqual(
                    (carried["head_sha"], carried["merge_base"], carried["mode"]),
                    (scope.head_sha, landed, "carried-forward"),
                )
                reused = run_architecture_review(
                    sibling, reviewer_fn=lambda _: self.fail("reviewer ran after the upstream landing")
                )
                self.assertEqual((reused.verdict, reused.mode), ("GO", "carried-forward"))

                (sibling / ".guard/config.json").write_text("{}\n", encoding="utf-8")
                _git(sibling, "commit", "-am", "Disable new blueprint discovery")
                self.assertEqual(run_architecture_review(sibling, reviewer_fn=go).verdict, "GO")
                disabled = _git(sibling, "rev-parse", "HEAD")

                for variant in ("delete", "edit"):
                    with self.subTest(landing=landing, variant=variant):
                        if variant == "delete":
                            _git(sibling, "rm", upstream_plan)
                            _git(sibling, "commit", "-m", "Delete the upstream-retained blueprint")
                        else:
                            (sibling / upstream_plan).write_text(
                                "Upstream binding plan, edited by the sibling.\n",
                                encoding="utf-8",
                            )
                            _git(sibling, "commit", "-am", "Edit the upstream-retained blueprint")
                        scope = collect_review_scope(sibling)
                        self.assertEqual(
                            scope.task_blueprint_anchors,
                            {
                                sibling_plan: (reviewed_sibling.head_sha,),
                                upstream_plan: (upstream_head,),
                            },
                        )
                        self.assertIn(upstream_plan, scope.reviewable_files)
                        self.assertIsNone(resolve_or_carry_forward_receipt(sibling, scope))
                        prompt = build_review_prompt(sibling, scope)
                        self.assertIn("Upstream binding plan.", prompt)
                        if variant == "delete":
                            self.assertIn("[deleted", prompt.lower())
                        _git(sibling, "reset", "--hard", disabled)

    def test_cross_worktree_symlink_blueprint_overlap_keeps_sibling_history(self) -> None:
        plan_link = "docs/plan.md"
        plan_target = "docs/plan-source.md"
        plan_retarget = "docs/plan-v2.md"

        def go(_):
            return {"verdict": "GO", "summary": "Reviewed", "blocking_findings": []}

        def disable_discovery(tree: Path, message: str) -> None:
            (tree / ".guard/config.json").write_text("{}\n", encoding="utf-8")
            _git(tree, "commit", "-am", message)

        def retarget(tree: Path, body: str) -> None:
            (tree / plan_retarget).write_text(body, encoding="utf-8")
            (tree / plan_link).unlink()
            (tree / plan_link).symlink_to("plan-v2.md")

        for direction in ("target-body", "symlink-retarget"):
            with self.subTest(direction=direction), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo, _ = self._init_repo(root, review={"blueprint_globs": [plan_link]})
                _git(repo, "switch", "main")
                (repo / plan_target).write_text("Plan body one.\n", encoding="utf-8")
                (repo / plan_link).symlink_to("plan-source.md")
                _git(repo, "add", "docs")
                _git(repo, "commit", "-m", "Record symlinked blueprint")
                baseline = _git(repo, "rev-parse", "HEAD")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                upstream = root / "upstream"
                sibling = root / "sibling"
                _git(repo, "worktree", "add", "-b", "upstream", str(upstream), "main")

                if direction == "target-body":
                    (upstream / plan_target).write_text("Plan body two.\n", encoding="utf-8")
                else:
                    retarget(upstream, "Plan body two.\n")
                _git(upstream, "add", "docs")
                _git(upstream, "commit", "-m", "Review the symlinked blueprint")
                reviewed = run_architecture_review(upstream, reviewer_fn=go)
                self.assertIn(plan_link, load_review_session(upstream).task_blueprint_anchors)
                disable_discovery(upstream, "Disable new blueprint discovery")
                self.assertEqual(run_architecture_review(upstream, reviewer_fn=go).verdict, "GO")
                self.assertEqual(
                    load_review_session(upstream).task_blueprint_anchors,
                    {plan_link: (baseline, reviewed.head_sha)},
                )

                # Discovery is disabled repo-wide before the sibling branches off main.
                disable_discovery(repo, "Disable new blueprint discovery")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "worktree", "add", "-b", "sibling", str(sibling), "main")
                if direction == "target-body":
                    retarget(sibling, "Sibling retarget.\n")
                else:
                    (sibling / plan_target).write_text("Sibling body.\n", encoding="utf-8")
                _git(sibling, "add", "docs")
                _git(sibling, "commit", "-m", "Change the blueprint through the other alias")

                scope = collect_review_scope(sibling)
                self.assertEqual(
                    scope.task_blueprint_anchors, {plan_link: (baseline, reviewed.head_sha)}
                )
                changed_alias = plan_link if direction == "target-body" else plan_target
                self.assertIn(changed_alias, scope.reviewable_files)
                self.assertFalse(scope.is_exempt)
                self.assertIn("Plan body two", build_review_prompt(sibling, scope))
                self.assertIsNone(resolve_or_carry_forward_receipt(sibling, scope))

    def test_advanced_baseline_cannot_carry_receipt_across_changed_blueprint(self) -> None:
        plan = "docs/plan.md"
        for retain_only in (False, True):
            with self.subTest(retain_only=retain_only), tempfile.TemporaryDirectory() as td:
                repo, _ = self._init_repo(Path(td), review={"blueprint_globs": [plan]})
                _git(repo, "switch", "main")
                (repo / plan).write_text("Keep one persistence owner.\n")
                _git(repo, "add", plan)
                _git(repo, "commit", "-m", "Set binding plan")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                (repo / "app.py").write_text("value = 1\n")
                _git(repo, "add", "app.py")
                _git(repo, "commit", "-m", "Implement reviewed patch")

                def reviewer(_):
                    return {"verdict": "GO", "summary": "Reviewed", "blocking_findings": []}

                reviewed = run_architecture_review(repo, reviewer_fn=reviewer, reviewer_note=f"See {plan}")
                if retain_only:
                    (repo / ".guard/config.json").write_text("{}\n")
                    _git(repo, "commit", "-am", "Disable new blueprint discovery")
                    reviewed = run_architecture_review(repo, reviewer_fn=reviewer)
                self.assertIn(plan, load_review_session(repo).task_blueprint_anchors)

                _git(repo, "switch", "main")
                (repo / plan).write_text("Permit a second persistence owner.\n")
                _git(repo, "commit", "-am", "Change upstream blueprint")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                scope = collect_review_scope(repo)
                self.assertEqual(scope.patch_digest, reviewed.patch_digest)
                self.assertIsNone(resolve_or_carry_forward_receipt(repo, scope))
                prompts = []

                def record_review(prompt):
                    prompts.append(prompt)
                    return reviewer(prompt)

                run_architecture_review(repo, reviewer_fn=record_review)
                self.assertIn("Keep one persistence owner", prompts[0])
                self.assertIn("Permit a second persistence owner", prompts[0])

    def test_rebase_ignores_unrelated_blueprint_additions_but_not_retained_edits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plan = "docs/plans/task.md"
            repo, _ = self._init_repo(
                Path(td), review={"blueprint_globs": ["docs/plans/*.md"]}
            )
            _git(repo, "switch", "main")
            (repo / "docs/plans").mkdir(parents=True)
            (repo / plan).write_text("Keep one owner.\n")
            _git(repo, "add", "docs/plans")
            _git(repo, "commit", "-m", "baseline plan")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "app.py").write_text("value = 1\n")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "reviewed patch")
            reviewer = lambda _: {
                "verdict": "GO", "summary": "Reviewed", "blocking_findings": [],
            }
            reviewed = run_architecture_review(
                repo, reviewer_fn=reviewer, reviewer_note=f"See {plan}"
            )
            self.assertIn(plan, load_review_session(repo).task_blueprint_anchors)

            # An unrelated blueprint added on main is outside the replayed branch contract.
            _git(repo, "switch", "main")
            (repo / "docs/plans/unrelated.md").write_text("Unrelated plan.\n")
            _git(repo, "add", "docs/plans/unrelated.md")
            _git(repo, "commit", "-m", "add unrelated blueprint upstream")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            scope = collect_review_scope(repo)
            self.assertEqual(scope.patch_digest, reviewed.patch_digest)
            self.assertNotEqual(scope.merge_base, reviewed.merge_base)
            carried = resolve_or_carry_forward_receipt(repo, scope)
            self.assertIsNotNone(carried)
            assert carried is not None
            self.assertEqual((carried["head_sha"], carried["merge_base"]), (scope.head_sha, scope.merge_base))
            self.assertIn(plan, load_review_session(repo).task_blueprint_anchors)

            # Editing a retained blueprint upstream still fails closed across the rebase.
            _git(repo, "switch", "main")
            (repo / plan).write_text("Permit a second persistence owner.\n")
            _git(repo, "commit", "-am", "edit retained blueprint upstream")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            scope = collect_review_scope(repo)
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, scope))

    def test_receipt_reuse_requires_review_of_retained_blueprint_revisions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = "docs/plan.md"
            repo, _ = self._init_repo(root, review={"blueprint_globs": [plan]})
            base = _git(repo, "rev-parse", "main")
            (repo / "app.py").write_text("value = 1\n")
            (repo / plan).write_text("Keep one owner.\n")
            _git(repo, "add", "app.py", plan)
            _git(repo, "commit", "-m", "Record initial blueprint")

            def go(_):
                return {"verdict": "GO", "summary": "Reviewed", "blocking_findings": []}

            original = run_architecture_review(repo, reviewer_fn=go)
            linked = root / "linked"
            _git(repo, "worktree", "add", "-b", "linked", str(linked), original.head_sha)
            (linked / plan).write_text("Keep one owner and retire the old write path.\n")
            _git(linked, "commit", "-am", "Tighten blueprint")
            tightened = run_architecture_review(linked, reviewer_fn=lambda _: {
                "verdict": "NO-GO", "summary": "Retirement missing", "blocking_findings": [{
                    "rule_id": "guard.single-source-of-truth", "file": "app.py", "line": 1,
                    "issue": "The old write path remains", "required_fix": "Remove it",
                }],
            })
            self.assertEqual(tightened.verdict, "NO-GO")

            _git(linked, "revert", "--no-edit", tightened.head_sha)
            scope = collect_review_scope(linked)
            self.assertEqual(scope.patch_digest, original.patch_digest)
            self.assertIn(tightened.head_sha, scope.task_blueprint_anchors[plan])
            self.assertIn("retire the old write path", build_review_prompt(linked, scope))
            self.assertIsNone(resolve_or_carry_forward_receipt(linked, scope))
            self.assertEqual(load_review_session(linked).last_verdict, "NO-GO")

            _git(linked, "reset", "--hard", original.head_sha)
            scope = collect_review_scope(linked)
            self.assertIn(tightened.head_sha, scope.task_blueprint_anchors[plan])
            with redirect_stderr(StringIO()) as stderr:
                update = f"{original.head_sha} {original.head_sha} refs/heads/main {base}\n"
                self.assertEqual(main_push_gate(linked, update), 2)
            self.assertIn("blueprint-anchor drift", stderr.getvalue())

            fresh = run_architecture_review(linked, reviewer_fn=go)
            self.assertEqual(fresh.verdict, "GO")
            self.assertEqual(main_push_gate(linked, update), 0)

    def test_configured_blueprint_change_is_reviewable_on_its_own(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td), review={"blueprint_globs": ["docs/plan.md"]})
            (repo / "docs/plan.md").write_text("Binding plan.\n")
            (repo / "docs/notes.md").write_text("Unrelated notes.\n")
            _git(repo, "add", "docs")
            _git(repo, "commit", "-m", "Record plan and notes")
            self.assertEqual(collect_review_scope(repo).reviewable_files, ("docs/plan.md",))


    def test_save_review_session_prunes_deleted_worktree_records_below_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            common_dir = root / "git"
            active_worktree = root / "active"
            deleted_worktree = root / "deleted"
            active_worktree.mkdir()
            deleted_worktree.mkdir()
            state = session.ReviewSessionState(
                worktree_path=str(active_worktree),
                branch="topic",
                merge_base="base",
                provider="codex",
                session_id="session",
                last_head_sha="head",
                last_patch_digest="digest",
                last_verdict="GO",
                last_summary="ok",
                last_blocking_findings=(),
                last_submodule_shas={},
            )
            active = session.save_review_session(common_dir, state)
            relative = session.save_review_session(
                common_dir, replace(state, worktree_path="relative-worktree")
            )
            missing_parent = session.save_review_session(
                common_dir, replace(state, worktree_path=str(root / "absent" / "worktree"))
            )
            deleted_state = replace(state, worktree_path=str(deleted_worktree))
            deleted = session.save_review_session(common_dir, deleted_state)
            deleted_worktree.rmdir()

            current = session.save_review_session(
                common_dir, replace(deleted_state, branch="current")
            )

            self.assertEqual(
                set(current.parent.glob("*.json")), {current, active, relative, missing_parent}
            )
            self.assertFalse(deleted.exists())

    def test_contract_digest_change_invalidates_incremental_session_and_carry_forward(self) -> None:
        """Changing repository config prevents carry-forward and forces a full fresh review."""
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td))
            service = repo / "services/catalog/service.py"
            service.parent.mkdir(parents=True, exist_ok=True)
            service.write_text("VALUE = 1\n", encoding="utf-8")
            _git(repo, "add", "services/catalog/service.py")
            _git(repo, "commit", "-m", "initial review scope")
            reviewer = lambda _prompt: {"verdict": "GO", "summary": "ok", "blocking_findings": []}
            first = run_architecture_review(repo, reviewer_fn=reviewer)
            self.assertEqual(first.mode, "full")
            config_path = repo / ".guard/config.json"
            config_path.parent.mkdir(exist_ok=True)
            config_path.write_text('{"main_branch":"main","review":{"project_title":"changed"}}\n', encoding="utf-8")
            service.write_text("VALUE = 2\n", encoding="utf-8")
            _git(repo, "add", ".guard/config.json", "services/catalog/service.py")
            _git(repo, "commit", "-m", "change review contract")
            scope = collect_review_scope(repo)
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, scope))
            second = run_architecture_review(repo, reviewer_fn=reviewer)
            self.assertEqual(second.mode, "full")
            saved = load_review_session(repo)
            self.assertIsNotNone(saved)
            self.assertTrue(saved.contract_digest)

    def _start_module_review(
        self, tmp: Path, *, with_downstream: bool = False
    ) -> tuple[Path, dict[str, str], ReviewResult]:
        repo, _ = self._init_repo(tmp)
        _git(repo, "switch", "main")
        (repo / ".guard").mkdir()
        (repo / ".guard/config.json").write_text(json.dumps({"topology": {
            "modules": [
                {"path": "services/a", "role": "feature owner", "dependencies": ["services/b"]},
                {"path": "services/b", "role": "dependency owner"},
                {
                    "path": "services/c", "role": "other owner",
                    "dependencies": ["services/a"] if with_downstream else [],
                },
            ],
            "retired_tables": [{"tables": ["c_only"], "scope_prefixes": ["services/c"]}],
        }}))
        for module in ("a", "b", "c"):
            directory = repo / "services" / module
            directory.mkdir(parents=True)
            (directory / "main.py").write_text("value = 1\n")
            (directory / "CLAUDE.md").write_text(f"{module} original boundary\n")
        (repo / "services/a/CLAUDE.md").unlink()
        (repo / "services/a/CLAUDE.md").symlink_to("../../docs/a-owner.md")
        (repo / "docs/a-owner.md").write_text("a original boundary\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "declare baseline modules")
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(repo, "switch", "topic")
        _git(repo, "rebase", "main")
        (repo / "services/a/main.py").write_text("value = 2\n")
        _git(repo, "commit", "-am", "round 1")

        fake_home = tmp / "home"
        (fake_home / ".claude").mkdir(parents=True)
        fake_bin = fake_home / ".local/bin"
        _write_exec(
            fake_bin / "claude",
            "#!/usr/bin/env python3\n"
            "import json, subprocess, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.0.0')\n"
            "    raise SystemExit(0)\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'module-session'}))\n"
            "print(json.dumps({'type': 'result', 'result': {'structured_output': {\n"
            "    'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),\n"
            "    'verdict': 'GO', 'summary': 'module review', 'blocking_findings': []\n"
            "}}}))\n",
        )
        env = {
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "HOME": str(fake_home),
            "THE_GUARD_REVIEW_CONFIG": str(fake_home / ".config/the-guard/review-agent.json"),
            "THE_GUARD_REVIEW_LOG_DIR": str(tmp / "logs"),
        }
        first = run_architecture_review(repo, env=env)
        self.assertEqual((first.mode, first.verdict, first.session_id), ("full", "GO", "module-session"))
        return repo, env, first

    def test_boundary_fix_resumes_review_and_replaces_receipt_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, first = self._start_module_review(Path(td))
            prior = load_review_session(repo)
            old_receipt = load_valid_receipt(repo, first.patch_digest)
            self.assertEqual(old_receipt["contract_digest"], prior.contract_digest)

            document = repo / "services/a/CLAUDE.md"
            document.unlink()
            document.write_text("a revised boundary\n")
            _git(repo, "commit", "-am", "clarify owner during review")
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, collect_review_scope(repo)))

            second = run_architecture_review(repo, env=env)
            self.assertEqual((second.mode, second.provider), ("incremental", "claude"))
            prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn("## Updated Module Scope & Boundary Context", prompt)
            self.assertIn("`services/a/CLAUDE.md`", prompt)
            self.assertIn("See the verified incremental scope", prompt)
            self.assertNotIn("## Boundary reference: services/a/CLAUDE.md", prompt)
            self.assertEqual(prompt.count("+a revised boundary"), 1)
            saved = load_review_session(repo)
            self.assertEqual(saved.round_count, 2)
            self.assertTrue(saved.session_contract_digest)
            self.assertEqual(prior.session_contract_digest, saved.session_contract_digest)
            self.assertNotEqual(prior.contract_digest, saved.contract_digest)
            receipt = load_valid_receipt(repo, second.patch_digest)
            self.assertEqual(receipt["contract_digest"], saved.contract_digest)

    def test_owned_config_edits_continue_but_neighbour_edits_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            path = repo / ".guard/config.json"
            config = json.loads(path.read_text())
            config["topology"]["modules"][0]["role"] = "updated feature owner"
            config["topology"]["retired_tables"].append(
                {"tables": ["obsolete"], "scope_prefixes": ["services/a"]},
            )
            path.write_text(json.dumps(config, indent=2))
            _git(repo, "commit", "-am", "Update the touched owner contract")
            result = run_architecture_review(repo, env=env)
            self.assertEqual(result.mode, "incremental")
            config["topology"]["modules"][1]["role"] = "updated neighbour"
            path.write_text(json.dumps(config, indent=2))
            _git(repo, "commit", "-am", "Update a neighbour contract")
            with redirect_stderr(StringIO()) as stderr:
                result = run_architecture_review(repo, env=env)
            self.assertEqual(result.mode, "full")
            self.assertIn(".guard/config.json", stderr.getvalue())
            meta = json.loads(Path(result.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual(meta["contract_change_causes"], [".guard/config.json"])
            entries = (Path(result.log_path).parent / "index.jsonl").read_text().splitlines()
            self.assertEqual(json.loads(entries[-1])["contract_change_causes"], [".guard/config.json"])

    def _add_codex_provider(self, repo: Path, env: dict[str, str]) -> Path:
        home = Path(env["HOME"])
        (home / ".codex").mkdir()
        (home / ".codex/auth.json").write_text("{}")
        _write_exec(home / ".local/bin/codex", "#!/bin/sh\nexit 0\n")
        probe_environment(repo, env=env)
        return Path(env["THE_GUARD_REVIEW_CONFIG"])

    def test_active_session_provider_affinity_leaves_global_preference_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, first = self._start_module_review(Path(td))
            cfg_file = self._add_codex_provider(repo, env)
            before = cfg_file.read_bytes()
            self.assertEqual(json.loads(before)["preferred_provider"], "codex")
            (repo / "services/a/main.py").write_text("value = 3\n")
            _git(repo, "commit", "-am", "round 2")
            result = run_architecture_review(repo, env=env)
            self.assertEqual((result.mode, result.provider), ("incremental", "claude"))
            self.assertEqual(result.session_id, first.session_id)
            self.assertEqual(cfg_file.read_bytes(), before)

    def test_successful_session_continuation_clears_provider_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, first = self._start_module_review(Path(td))
            cfg_file = self._add_codex_provider(repo, env)
            record_provider_cooldown(repo, "claude", reason="quota exceeded", env=env)
            self.assertIn("claude", json.loads(cfg_file.read_bytes())["provider_cooldowns"])
            (repo / "services/a/main.py").write_text("value = 3\n")
            _git(repo, "commit", "-am", "round 2")
            result = run_architecture_review(repo, env=env)
            self.assertEqual((result.mode, result.provider), ("incremental", "claude"))
            self.assertEqual(result.session_id, first.session_id)
            saved = json.loads(cfg_file.read_bytes())
            self.assertEqual(saved["preferred_provider"], "codex")
            self.assertNotIn("provider_cooldowns", saved)

    def test_finishing_old_fallback_session_does_not_overwrite_recovered_provider(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, env, _ = self._start_module_review(tmp)
            codex = tmp / "home/.local/bin/codex"
            _write_exec(codex, "#!/bin/sh\nexit 0\n")
            env = {**env, "OPENAI_API_KEY": "test-credentials"}
            cfg_file = Path(env["THE_GUARD_REVIEW_CONFIG"])
            original = json.loads(cfg_file.read_text())
            self.assertEqual(original["priority_order"][0], "codex")
            self.assertEqual(original["preferred_provider"], "claude")
            (repo / "services/a/main.py").write_text("value = 3\n")
            _git(repo, "commit", "-am", "round 2")

            def finish_after_recovery(*args, **kwargs):
                self.assertEqual(args[0], "claude")
                self.assertEqual(kwargs["resume_session_id"], "module-session")
                record_working_provider(repo, "codex", str(codex), env)
                return ReviewOutput("GO", "ok", (), ""), "module-session", ""

            with mock.patch("the_guard.review.engine._invoke_provider", side_effect=finish_after_recovery):
                result = run_architecture_review(repo, env=env)
            self.assertEqual((result.mode, result.provider), ("incremental", "claude"))
            self.assertEqual(json.loads(cfg_file.read_text())["preferred_provider"], "codex")

    def test_run_index_rotates_atomically_and_retains_recent_logs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = {"THE_GUARD_REVIEW_LOG_DIR": str(root / "logs")}

            def finish_run() -> Path:
                logger = ReviewRunLogger(
                    root, worktree_path=root, branch="topic", provider="codex", mode="full",
                    merge_base="a" * 40, head_sha="b" * 40, patch_digest="c" * 64,
                    reviewable_file_count=1, prompt="Snapshot", env=env,
                )
                logger.finish(status="completed")
                return logger.meta_path

            first = finish_run()
            index = first.parent / "index.jsonl"
            backup = index.with_name("index.jsonl.1")
            backup.write_text("old backup")
            old_index = b"x" * (2 * 1024 * 1024)
            index.write_bytes(old_index)
            with mock.patch.object(session, "MAX_RETAINED_RUN_LOGS", 10):
                recent = [finish_run() for _ in range(11)]
            self.assertEqual(backup.read_bytes(), old_index)
            self.assertEqual(len(index.read_text().splitlines()), 11)
            self.assertEqual(set(first.parent.glob("*.meta.json")), set(recent[-10:]))

    def test_recent_runs_survive_deleted_worktrees_and_old_active_runs_lose_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            deleted_worktree = root / "temporary"
            deleted_worktree.mkdir()
            logger = ReviewRunLogger(
                root, worktree_path=deleted_worktree, branch="topic", provider="codex", mode="full",
                merge_base="a" * 40, head_sha="b" * 40, patch_digest="c" * 64,
                reviewable_file_count=1, prompt="Snapshot",
                env={"THE_GUARD_REVIEW_LOG_DIR": str(root / "logs")},
            )
            logger.finish(status="completed")
            newest = 1_000_000.0
            os.utime(logger.meta_path, (newest, newest))

            def seed(prefix: str, owner: Path, mtime: float) -> Path:
                meta = logger.log_dir / f"{prefix}.meta.json"
                meta.write_text(json.dumps({"worktree": str(owner)}))
                os.utime(meta, (mtime, mtime))
                for suffix in (".prompt.md", ".events.jsonl"):
                    (logger.log_dir / f"{prefix}{suffix}").write_text("evidence")
                return meta

            recent = [
                seed(f"recent-{index}", deleted_worktree, newest - index - 1)
                for index in range(11)
            ]
            deleted_worktree.rmdir()
            active = []
            for index in range(8):
                owner = root / f"active-{index}"
                owner.mkdir()
                active.extend(
                    seed(f"active-{index}-{run}", owner, newest - 100 - run)
                    for run in range(4)
                )
            old = seed("old", root, newest - 7 * 24 * 3600 - 1)

            logger._prune_old_runs()

            self.assertEqual(
                set(logger.log_dir.glob("*.meta.json")), {logger.meta_path, *recent[:9], *active},
            )
            for meta in (*recent[9:], old):
                prefix = meta.name.removesuffix(".meta.json")
                self.assertFalse((logger.log_dir / f"{prefix}.prompt.md").exists())
                self.assertFalse((logger.log_dir / f"{prefix}.events.jsonl").exists())

    def test_transient_primary_retries_before_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            cfg_file = self._add_codex_provider(repo, env)
            before = cfg_file.read_bytes()
            self.assertEqual(json.loads(before)["preferred_provider"], "codex")
            sleep = mock.Mock()
            with (
                mock.patch("the_guard.review.engine._invoke_provider", side_effect=[
                    RuntimeError("429 at capacity"), RuntimeError("503 overloaded"),
                    RuntimeError("stream disconnected"), (ReviewOutput("GO", "ok", (), ""), "", ""),
                ]) as invoke,
                redirect_stderr(StringIO()) as stderr,
            ):
                result = run_architecture_review(repo, env=env, force=True, _sleep_fn=sleep)
            self.assertEqual(result.provider, "claude")
            self.assertEqual([call.args[0] for call in invoke.call_args_list],
                             ["codex", "codex", "codex", "claude"])
            self.assertEqual(sleep.call_args_list, [mock.call(10.0), mock.call(20.0)])
            self.assertIn("--force", stderr.getvalue())
            self.assertEqual(cfg_file.read_bytes(), before)

    def test_newly_touched_declared_module_resumes_review_with_its_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            (repo / "services/c/main.py").write_text("value = 2\n")
            _git(repo, "commit", "-am", "extend fix to another owner")

            second = run_architecture_review(repo, env=env)
            self.assertEqual(second.mode, "incremental")
            prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            update = prompt.split("## Updated Module Scope & Boundary Context", 1)[1].split("\n## ", 1)[0]
            self.assertIn("`services/c`", update)
            self.assertNotIn("`services/a`", update)
            self.assertIn('"role": "other owner"', update)
            self.assertIn('"c_only"', update)
            self.assertIn("## Boundary reference: services/c/CLAUDE.md\nc original boundary", prompt)

    def test_missing_historical_submodule_checkout_falls_back_to_full_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            path = "services/library"
            _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-b", "main", str(repo.parent / "origin.git"), path)
            _git(repo, "commit", "-m", "register library submodule")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            library = repo / path
            _git(library, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "advance library")
            _git(repo, "commit", "-am", "review library update")
            first = run_architecture_review(repo, env=env, force=True)
            self.assertEqual(first.verdict, "GO")

            _git(repo, "rm", "-f", path)
            (repo / "docs/a-owner.md").write_text("a revised boundary\n")
            _git(repo, "commit", "-am", "remove the library and clarify the boundary")
            second = run_architecture_review(repo, env=env)
            self.assertEqual((second.verdict, second.mode), ("GO", "full"))

    def test_rebased_boundary_target_change_has_bounded_diff_with_or_without_branch_delta(self) -> None:
        for branch_delta in (True, False):
            with self.subTest(branch_delta=branch_delta), tempfile.TemporaryDirectory() as td:
                repo, env, first = self._start_module_review(Path(td))
                _git(repo, "switch", "main")
                (repo / "docs/a-owner.md").write_text("a upstream boundary\n" + "more detail\n" * 1_000)
                _git(repo, "commit", "-am", "advance the resolved boundary document upstream")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                rebased = collect_review_scope(repo)
                self.assertEqual(rebased.patch_digest, first.patch_digest)
                self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased))
                if branch_delta:
                    (repo / "services/a/main.py").write_text("value = 3\n")
                    _git(repo, "commit", "-am", "round 2")

                second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), ("incremental", ""))
                self.assertEqual(second.session_id, first.session_id)
                prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                update = prompt.split("## Updated Module Scope & Boundary Context", 1)[1].split("\n## ", 1)[0]
                self.assertIn("`services/a/CLAUDE.md`", update)
                diff = update.split("```diff\n", 1)[1].split("\n```", 1)[0]
                self.assertIn("-a original boundary\n+a upstream boundary", diff)
                self.assertIn("[truncated", diff)
                self.assertLessEqual(len(diff), 8_000)
                if not branch_delta:
                    self.assertIn("Rebased branch patch unchanged", prompt)
                    self.assertNotIn("## Verified incremental scope", prompt)
                    receipt = load_valid_receipt(repo, first.patch_digest)
                    self.assertEqual(receipt["head_sha"], second.head_sha)

    def test_rebased_boundary_doc_list_changes_resume_but_require_a_new_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, reviewed = self._start_module_review(Path(td))
            doc = "docs/a-extra.md"
            config_path = repo / ".guard/config.json"
            for declared, evidence in (
                ([doc], "## Boundary reference: docs/a-extra.md\nAdditional owner context"),
                ([], "Removed from declared boundary_docs (no longer bound as module boundary): `docs/a-extra.md`"),
            ):
                with self.subTest(declared=declared):
                    old_digest = load_valid_receipt(repo, reviewed.patch_digest)["contract_digest"]
                    _git(repo, "switch", "main")
                    if declared:
                        (repo / doc).write_text("Additional owner context\n")
                        _git(repo, "add", doc)
                    config = json.loads(config_path.read_text())
                    config["topology"]["modules"][0]["boundary_docs"] = declared
                    config_path.write_text(json.dumps(config))
                    _git(repo, "commit", "-am", "update upstream boundary declaration")
                    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo, "switch", "topic")
                    _git(repo, "rebase", "main")

                    scope = collect_review_scope(repo)
                    self.assertEqual(scope.patch_digest, reviewed.patch_digest)
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, scope))
                    result = run_architecture_review(repo, env=env)
                    self.assertEqual((result.mode, result.session_id), ("incremental", reviewed.session_id))
                    prompt = Path(result.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    self.assertIn("## Updated Module Scope & Boundary Context", prompt)
                    self.assertIn(evidence, prompt)
                    receipt = load_valid_receipt(repo, result.patch_digest)
                    self.assertNotEqual(receipt["contract_digest"], old_digest)
                    self.assertEqual(receipt["head_sha"], result.head_sha)
                    reviewed = result

    def test_rebased_boundary_doc_transfer_reports_both_module_bindings(self) -> None:
        for branch_delta, document_budget in ((False, 180_000), (True, 180_000), (True, 220)):
            with self.subTest(branch_delta=branch_delta, document_budget=document_budget), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td))
                doc = "docs/shared-boundary.md"
                config_path = repo / ".guard/config.json"
                _git(repo, "switch", "main")
                (repo / doc).write_text("Shared boundary context\n")
                config = json.loads(config_path.read_text())
                a, b, _ = config["topology"]["modules"]
                a["boundary_docs"] = [doc]
                config_path.write_text(json.dumps(config))
                _git(repo, "add", doc)
                _git(repo, "commit", "-am", "bind the shared document to a")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                (repo / "services/b/main.py").write_text("value = 2\n")
                _git(repo, "commit", "-am", "touch both module owners")
                first = run_architecture_review(repo, env=env)

                _git(repo, "switch", "main")
                a["boundary_docs"] = []
                b["boundary_docs"] = [doc]
                config_path.write_text(json.dumps(config))
                _git(repo, "commit", "-am", "transfer the unchanged document from a to b")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                scope = collect_review_scope(repo)
                self.assertEqual(scope.patch_digest, first.patch_digest)
                self.assertIsNone(resolve_or_carry_forward_receipt(repo, scope))
                if branch_delta:
                    (repo / "services/a/main.py").write_text("value = 3\n")
                    _git(repo, "commit", "-am", "add a verified implementation delta")

                with mock.patch("the_guard.review.prompt.MAX_SNAPSHOT_DOCS_TOTAL_BYTES", document_budget):
                    result = run_architecture_review(repo, env=env)
                if document_budget == 220:
                    self.assertEqual(result.mode, "full")
                else:
                    self.assertEqual((result.mode, result.session_id), ("incremental", first.session_id))
                    prompt = Path(result.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    self.assertIn("- `services/a` removed `docs/shared-boundary.md`", prompt)
                    self.assertIn("- `services/b` added `docs/shared-boundary.md`", prompt)

    def test_same_patch_contract_mismatch_without_inspectable_delta_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            config_path = repo / ".guard/config.json"
            config = json.loads(config_path.read_text())
            config["review"] = {"blueprint_globs": ["docs/plan.md"]}
            config_path.write_text(json.dumps(config))
            (repo / "docs/plan.md").write_text("# Branch plan\n")
            _git(repo, "add", ".guard/config.json", "docs/plan.md")
            _git(repo, "commit", "-m", "bind a branch blueprint")
            first = run_architecture_review(repo, env=env)
            prior = load_review_session(repo)
            assert prior is not None
            self.assertIn("docs/plan.md", prior.task_blueprint_anchors)
            save_review_session(repo, replace(prior, contract_digest="different-receipt-contract"))
            _git(repo, "switch", "main")
            (repo / "services/c/CLAUDE.md").write_text("unrelated change\n")
            _git(repo, "commit", "-am", "update unrelated owner")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            rebased = collect_review_scope(repo)
            self.assertEqual(rebased.patch_digest, first.patch_digest)
            with self.assertRaisesRegex(RuntimeError, "No inspectable boundary or blueprint delta"):
                build_incremental_review_prompt(repo, rebased, prior, None)
            second = run_architecture_review(repo, env=env)
            meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((second.mode, meta["full_review_reason"]), ("full", "contract_changed"))

    def test_contract_change_causes_exclude_untouched_module_documents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _, first = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "docs/a-owner.md").write_text("touched owner change\n")
            (repo / "services/c/CLAUDE.md").write_text("unrelated change\n")
            _git(repo, "commit", "-am", "update boundary documents")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            scope = collect_review_scope(repo)
            config = load_config(repo, revision=scope.head_sha)
            policy = load_policy(repo, revision=scope.head_sha, config=config)
            self.assertEqual(
                contract_change_causes(repo, scope, first.head_sha, config, policy),
                ("docs/a-owner.md",),
            )

    def test_root_contract_and_legacy_session_changes_force_full_review(self) -> None:
        for change in ("branch config", "root instructions", "policy detail", "legacy session", "version"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td))
                if change in {"legacy session", "version"}:
                    session_path = next((repo / ".git/the-guard-sessions").glob("*.json"))
                    payload = json.loads(session_path.read_text())
                    if change == "legacy session":
                        payload.pop("session_contract_digest", None)
                    else:
                        payload["session_contract_digest"] = "old-version-digest"
                    session_path.write_text(json.dumps(payload))
                document, content = {
                    "branch config": (".guard/config.json", "\n"),
                    "root instructions": ("AGENTS.md", "\nClarify architecture responsibilities.\n"),
                    "policy detail": ("docs/standards/rules/single-source-of-truth.md", "\nOne writer.\n"),
                    "legacy session": ("docs/a-owner.md", "\nClarify ownership.\n"),
                    "version": ("README.md", "\nOperational note.\n"),
                }[change]
                path = repo / document
                if change == "branch config":
                    config = json.loads(path.read_text())
                    config["review"] = {"project_title": "New project title"}
                    path.write_text(json.dumps(config))
                else:
                    path.write_text(path.read_text() + content)
                (repo / "services/a/main.py").write_text("value = 3\n")
                _git(repo, "commit", "-am", "review contract change")

                second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), ("full", "contract_changed"))
                self.assertEqual(
                    meta["contract_change_causes"],
                    ["contract_version_or_legacy" if change == "version" else document],
                )
                if change == "branch config":
                    reviewed = load_review_session(repo)
                    path.write_text(path.read_text() + "\n")
                    (repo / "services/a/main.py").write_text("value = 4\n")
                    _git(repo, "commit", "-am", "edit the already reviewed configuration")
                    third = run_architecture_review(repo, env=env)
                    meta = json.loads(Path(third.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                    self.assertEqual((third.mode, meta["full_review_reason"]), ("incremental", ""))
                    saved = load_review_session(repo)
                    self.assertEqual(saved.contract_digest, reviewed.contract_digest)
                    self.assertEqual(saved.session_contract_digest, reviewed.session_contract_digest)

    def test_rebase_only_invalidates_for_related_module_declarations(self) -> None:
        for module, mode, reason in (
            ("services/a", "incremental", ""),
            ("touched layer", "full", "contract_changed"),
            ("touched dependencies", "full", "contract_changed"),
            ("services/b", "incremental", ""),
            ("downstream role", "incremental", ""),
            ("services/c", "incremental", ""),
            ("services/new", "full", "contract_changed"),
            ("remove downstream", "full", "contract_changed"),
        ):
            with self.subTest(module=module), tempfile.TemporaryDirectory() as td:
                repo, env, first = self._start_module_review(
                    Path(td), with_downstream=module in {"remove downstream", "downstream role"}
                )
                old_digest = load_valid_receipt(repo, first.patch_digest)["contract_digest"]
                _git(repo, "switch", "main")
                path = repo / ".guard/config.json"
                config = json.loads(path.read_text())
                modules = config["topology"]["modules"]
                if module == "services/new":
                    modules.append({"path": module, "role": "new caller", "dependencies": ["services/a"]})
                    (repo / module).mkdir()
                    (repo / module / "main.py").write_text("value = 1\n")
                    _git(repo, "add", module)
                elif module == "remove downstream":
                    modules[:] = [item for item in modules if item["path"] != "services/c"]
                    _git(repo, "rm", "-r", "services/c")
                elif module == "touched layer":
                    modules[0]["layer"] = "domain"
                elif module == "touched dependencies":
                    modules[0]["dependencies"] = []
                elif module == "downstream role":
                    next(item for item in modules if item["path"] == "services/c")["role"] = "updated owner"
                else:
                    next(item for item in modules if item["path"] == module)["role"] = "updated owner"
                if module == "services/c":
                    # Force a receipt mismatch so this also exercises projection of the historical config.
                    (repo / "docs/a-owner.md").write_text("a updated boundary\n")
                path.write_text(json.dumps(config))
                _git(repo, "commit", "-am", "change a module declaration upstream")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                rebased_scope = collect_review_scope(repo)
                if module == "services/a":
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased_scope))
                elif module in {"services/b", "downstream role"}:
                    self.assertIsNotNone(resolve_or_carry_forward_receipt(repo, rebased_scope, persist=False))
                (repo / "services/a/main.py").write_text("value = 3\n")
                _git(repo, "commit", "-am", "round 2")

                second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), (mode, reason))
                if module in {"services/a", "services/b", "downstream role"}:
                    self.assertEqual(second.session_id, first.session_id)
                    prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    target, relation, prior_role = {
                        "services/a": ("services/a", "touched", "feature owner"),
                        "services/b": ("services/b", "upstream", "dependency owner"),
                        "downstream role": ("services/c", "downstream", "other owner"),
                    }[module]
                    self.assertIn("Declared module role changes", prompt)
                    self.assertIn(f'- `{target}` ({relation}): "{prior_role}" -> "updated owner"', prompt)
                    receipt = load_valid_receipt(repo, second.patch_digest)
                    self.assertIsNotNone(receipt)
                    assert receipt is not None
                    if module == "services/a":
                        self.assertNotEqual(receipt["contract_digest"], old_digest)
                    else:
                        self.assertEqual(receipt["contract_digest"], old_digest)

    def test_rebased_architecture_blueprint_change_resumes_and_replaces_receipt(self) -> None:
        for branch_delta in (False, True):
            with self.subTest(branch_delta=branch_delta), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td))
                _git(repo, "switch", "main")
                (repo / "ARCHITECTURE.md").write_text("original architecture\n")
                _git(repo, "add", "ARCHITECTURE.md")
                _git(repo, "commit", "-m", "add root architecture blueprint")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                first = run_architecture_review(repo, env=env, force=True)
                old_digest = load_valid_receipt(repo, first.patch_digest)["contract_digest"]

                _git(repo, "switch", "main")
                (repo / "ARCHITECTURE.md").write_text("updated architecture\n" + "more topology\n" * 1_000)
                _git(repo, "commit", "-am", "update root architecture blueprint upstream")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                rebased = collect_review_scope(repo)
                self.assertEqual(rebased.patch_digest, first.patch_digest)
                self.assertIsNotNone(resolve_or_carry_forward_receipt(repo, rebased, persist=False))
                if not branch_delta:
                    carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
                    self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))
                    receipt = load_valid_receipt(repo, carried.patch_digest)
                    self.assertIsNotNone(receipt)
                    assert receipt is not None
                    self.assertEqual(receipt["contract_digest"], old_digest)
                    self.assertEqual(receipt["head_sha"], carried.head_sha)
                    continue

                (repo / "services/a/main.py").write_text("value = 3\n")
                _git(repo, "commit", "-am", "round 2")
                second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), ("incremental", ""))
                self.assertEqual(second.session_id, first.session_id)
                prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                update = prompt.split("## Updated Module Scope & Boundary Context", 1)[1].split("\n## ", 1)[0]
                self.assertIn("### Architecture blueprint diff outside the verified branch delta: `ARCHITECTURE.md`", update)
                diff = update.split("```diff\n", 1)[1].split("\n```", 1)[0]
                self.assertIn("-original architecture\n+updated architecture", diff)
                self.assertIn("[truncated", diff)
                self.assertLessEqual(len(diff), 8_000)
                receipt = load_valid_receipt(repo, second.patch_digest)
                self.assertIsNotNone(receipt)
                assert receipt is not None
                self.assertEqual(receipt["contract_digest"], old_digest)
                self.assertEqual(receipt["head_sha"], second.head_sha)

    def test_branch_local_architecture_blueprint_edit_resumes_without_duplicating_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "ARCHITECTURE.md").write_text("original architecture\n")
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "add root architecture blueprint")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            first = run_architecture_review(repo, env=env, force=True)
            old_digest = load_valid_receipt(repo, first.patch_digest)["contract_digest"]

            (repo / "ARCHITECTURE.md").write_text("branch architecture revision\n")
            _git(repo, "commit", "-am", "edit architecture blueprint on branch")
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, collect_review_scope(repo)))

            second = run_architecture_review(repo, env=env)
            meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((second.mode, meta["full_review_reason"]), ("incremental", ""))
            self.assertEqual(second.session_id, first.session_id)
            prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn("Changed architecture blueprint `ARCHITECTURE.md`. See the verified incremental scope.", prompt)
            self.assertNotIn("### Architecture blueprint diff outside the verified branch delta", prompt)
            self.assertEqual(prompt.count("+branch architecture revision"), 1)
            receipt = load_valid_receipt(repo, second.patch_digest)
            self.assertIsNotNone(receipt)
            assert receipt is not None
            self.assertNotEqual(receipt["contract_digest"], old_digest)

    def test_architecture_blueprint_symlink_edit_and_upstream_deletion_resume(self) -> None:
        for scenario in ("symlink_edit", "symlink_dedup_boundary", "upstream_delete", "upstream_create"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td))
                _git(repo, "switch", "main")
                if scenario == "symlink_edit":
                    (repo / "docs/arch-source.md").write_text("original symlinked arch\n")
                    (repo / "ARCHITECTURE.md").symlink_to("docs/arch-source.md")
                    _git(repo, "add", "docs/arch-source.md", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "add symlinked architecture blueprint")
                elif scenario == "symlink_dedup_boundary":
                    (repo / "ARCHITECTURE.md").symlink_to("docs/a-owner.md")
                    _git(repo, "add", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "alias architecture blueprint to touched boundary target")
                elif scenario == "upstream_delete":
                    (repo / "ARCHITECTURE.md").write_text("original architecture\n")
                    _git(repo, "add", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "add root architecture blueprint")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                first = run_architecture_review(repo, env=env, force=True)
                old_digest = load_valid_receipt(repo, first.patch_digest)["contract_digest"]

                _git(repo, "switch", "main")
                if scenario == "symlink_edit":
                    (repo / "docs/arch-source.md").write_text("revised symlinked arch\n")
                    _git(repo, "commit", "-am", "edit symlinked architecture target upstream")
                elif scenario == "symlink_dedup_boundary":
                    (repo / "docs/a-owner.md").write_text("shared boundary and arch revision\n")
                    _git(repo, "commit", "-am", "edit shared boundary and architecture target upstream")
                elif scenario == "upstream_delete":
                    _git(repo, "rm", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "remove architecture blueprint upstream")
                else:
                    (repo / "ARCHITECTURE.md").write_text("new root architecture\n")
                    _git(repo, "add", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "create architecture blueprint upstream")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                if scenario == "symlink_dedup_boundary":
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, collect_review_scope(repo)))
                else:
                    carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
                    self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))
                    carried_session = load_review_session(repo)
                    assert carried_session is not None
                    self.assertEqual(carried_session.context_head_sha, first.head_sha)
                    (repo / "services/a/main.py").write_text("value = 3\n")
                    _git(repo, "commit", "-am", "round 2 code delta after carry-forward")

                second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), ("incremental", ""))
                self.assertEqual(second.session_id, first.session_id)
                prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                if scenario == "symlink_edit":
                    self.assertIn("### Architecture blueprint diff outside the verified branch delta: `ARCHITECTURE.md`", prompt)
                    self.assertIn("-original symlinked arch\n+revised symlinked arch", prompt)
                elif scenario == "symlink_dedup_boundary":
                    self.assertEqual(prompt.count("+shared boundary and arch revision"), 1)
                    self.assertNotIn("### Architecture blueprint diff outside the verified branch delta", prompt)
                elif scenario == "upstream_delete":
                    self.assertIn("Removed architecture blueprint `ARCHITECTURE.md`", prompt)
                else:
                    self.assertIn("## Architecture blueprint: ARCHITECTURE.md\nnew root architecture", prompt)
                receipt = load_valid_receipt(repo, second.patch_digest)
                self.assertIsNotNone(receipt)
                assert receipt is not None
                if scenario == "symlink_dedup_boundary":
                    self.assertNotEqual(receipt["contract_digest"], old_digest)
                else:
                    self.assertEqual(receipt["contract_digest"], old_digest)

    def test_architecture_blueprint_distinct_transitions_never_deduplicated_away(self) -> None:
        for scenario in (
            "retarget_onto_changed_boundary",
            "converging_architecture_blueprints",
            "retarget_onto_branch_edited_target",
            "retarget_both_onto_branch_edited_file",
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td))
                _git(repo, "switch", "main")
                if scenario == "retarget_both_onto_branch_edited_file":
                    (repo / "ARCHITECTURE.md").symlink_to("docs/a-owner.md")
                    (repo / "docs/other-target.md").write_text("prior other body B\n")
                    _git(repo, "add", "ARCHITECTURE.md", "docs/other-target.md")
                else:
                    (repo / "ARCHITECTURE.md").write_text("independent root architecture\n")
                    _git(repo, "add", "ARCHITECTURE.md")
                if scenario == "converging_architecture_blueprints":
                    (repo / "docs/architecture.md").write_text("secondary architecture\n")
                    _git(repo, "add", "docs/architecture.md")
                _git(repo, "commit", "-m", "add distinct baseline architecture blueprints")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                first = run_architecture_review(repo, env=env, force=True)
                old_digest = load_valid_receipt(repo, first.patch_digest)["contract_digest"]

                _git(repo, "switch", "main")
                if scenario == "retarget_onto_changed_boundary":
                    (repo / "docs/a-owner.md").write_text("revised module boundary\n")
                    (repo / "ARCHITECTURE.md").unlink()
                    (repo / "ARCHITECTURE.md").symlink_to("docs/a-owner.md")
                    _git(repo, "add", "docs/a-owner.md", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "retarget architecture blueprint onto changed boundary")
                elif scenario == "converging_architecture_blueprints":
                    (repo / "docs/architecture.md").write_text("converged architecture\n")
                    (repo / "ARCHITECTURE.md").unlink()
                    (repo / "ARCHITECTURE.md").symlink_to("docs/architecture.md")
                    _git(repo, "add", "docs/architecture.md", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "converge two architecture blueprints onto one target")
                elif scenario == "retarget_both_onto_branch_edited_file":
                    (repo / "ARCHITECTURE.md").unlink()
                    (repo / "ARCHITECTURE.md").symlink_to("docs/other-target.md")
                    (repo / "services/a/CLAUDE.md").unlink()
                    (repo / "services/a/CLAUDE.md").symlink_to("../../docs/other-target.md")
                    _git(repo, "add", "ARCHITECTURE.md", "services/a/CLAUDE.md")
                    _git(repo, "commit", "-m", "retarget both architecture and boundary onto other target")
                else:
                    (repo / "ARCHITECTURE.md").unlink()
                    (repo / "ARCHITECTURE.md").symlink_to("docs/a-owner.md")
                    _git(repo, "add", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "retarget architecture blueprint onto boundary target")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                if scenario == "retarget_onto_branch_edited_target":
                    (repo / "docs/a-owner.md").write_text("branch edited boundary target\n")
                    _git(repo, "commit", "-am", "edit retargeted boundary target on branch")
                elif scenario == "retarget_both_onto_branch_edited_file":
                    (repo / "docs/other-target.md").write_text("branch edited body C\n")
                    _git(repo, "commit", "-am", "edit retargeted file B to C on branch")
                if scenario == "converging_architecture_blueprints":
                    carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
                    self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))
                    (repo / "services/a/main.py").write_text("value = 3\n")
                    _git(repo, "commit", "-am", "round 2 code delta after carry-forward")
                else:
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, collect_review_scope(repo)))

                second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), ("incremental", ""))
                self.assertEqual(second.session_id, first.session_id)
                prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                if scenario == "retarget_onto_changed_boundary":
                    self.assertIn("### Boundary diff outside the verified branch delta: `services/a/CLAUDE.md`", prompt)
                    self.assertIn("-a original boundary\n+revised module boundary", prompt)
                    self.assertIn("### Architecture blueprint diff outside the verified branch delta: `ARCHITECTURE.md`", prompt)
                    self.assertIn("-independent root architecture\n+revised module boundary", prompt)
                elif scenario == "converging_architecture_blueprints":
                    self.assertIn("### Architecture blueprint diff outside the verified branch delta: `ARCHITECTURE.md`", prompt)
                    self.assertIn("-independent root architecture\n+converged architecture", prompt)
                    self.assertIn("### Architecture blueprint diff outside the verified branch delta: `docs/architecture.md`", prompt)
                    self.assertIn("-secondary architecture\n+converged architecture", prompt)
                elif scenario == "retarget_both_onto_branch_edited_file":
                    self.assertIn("-a original boundary\n+branch edited body C", prompt)
                else:
                    self.assertIn("### Architecture blueprint diff outside the verified branch delta: `ARCHITECTURE.md`", prompt)
                    self.assertIn("-independent root architecture\n+branch edited boundary target", prompt)
                receipt = load_valid_receipt(repo, second.patch_digest)
                self.assertIsNotNone(receipt)
                assert receipt is not None
                if scenario == "converging_architecture_blueprints":
                    self.assertEqual(receipt["contract_digest"], old_digest)
                else:
                    self.assertNotEqual(receipt["contract_digest"], old_digest)

    def test_architecture_blueprint_and_role_delta_overflow_fail_closed_to_full(self) -> None:
        for kind in ("architecture_blueprint", "module_role"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td))
                _git(repo, "switch", "main")
                if kind == "architecture_blueprint":
                    (repo / "ARCHITECTURE.md").write_text("original architecture\n")
                    _git(repo, "add", "ARCHITECTURE.md")
                    _git(repo, "commit", "-m", "add root architecture blueprint")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                run_architecture_review(repo, env=env, force=True)

                _git(repo, "switch", "main")
                if kind == "architecture_blueprint":
                    (repo / "ARCHITECTURE.md").write_text("updated architecture blueprint details\n")
                else:
                    path = repo / ".guard/config.json"
                    config = json.loads(path.read_text())
                    config["topology"]["modules"][0]["role"] = "updated feature owner role prose"
                    path.write_text(json.dumps(config))
                _git(repo, "commit", "-am", f"upstream {kind} edit")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                if kind == "architecture_blueprint":
                    (repo / "services/a/main.py").write_text("value = 3\n")
                    _git(repo, "commit", "-am", "round 2 code delta")

                with mock.patch("the_guard.review.prompt.MAX_SNAPSHOT_DOCS_TOTAL_BYTES", 220):
                    second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), ("full", "contract_changed"))

    def test_unrelated_module_contract_changes_allow_incremental_rebase_continuation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, first = self._start_module_review(Path(td))
            prior = load_review_session(repo)
            assert prior is not None

            # An unrelated module's boundary document lands on main and the branch rebases.
            _git(repo, "switch", "main")
            (repo / "services/c/CLAUDE.md").write_text("c boundary tightened\n")
            config_path = repo / ".guard/config.json"
            config = json.loads(config_path.read_text())
            config["topology"].update(
                retired_tables=[{"tables": ["retired_elsewhere"], "scope_prefixes": ["services/c"]}],
                forbidden_patterns=[{"literal_or_regex": "never_here", "scope_prefixes": ["services/c*"]}],
                forbidden_imports=[{"imports": ["elsewhere"], "scope_prefixes": ["services/c"]}],
            )
            config_path.write_text(json.dumps(config))
            _git(repo, "commit", "-am", "advance unrelated module contract")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            rebased = collect_review_scope(repo)
            self.assertEqual(rebased.patch_digest, first.patch_digest)
            self.assertNotEqual(rebased.merge_base, first.merge_base)
            self.assertEqual(
                compute_review_contract_digest(
                    load_policy(repo, revision=rebased.head_sha),
                    load_config(repo, revision=rebased.head_sha),
                    repo_root=repo,
                    revision=rebased.head_sha,
                    scope=rebased,
                ),
                prior.contract_digest,
            )
            self.assertIsNotNone(resolve_or_carry_forward_receipt(repo, rebased))
            prompt = build_review_prompt(repo, rebased)
            self.assertNotIn("retired_elsewhere", prompt)
            self.assertNotIn("never_here", prompt)
            self.assertNotIn('"elsewhere"', prompt)

            (repo / "services/a/main.py").write_text("value = 3\n")
            _git(repo, "commit", "-am", "round 2")
            second = run_architecture_review(repo, env=env)
            self.assertEqual((second.mode, second.verdict), ("incremental", "GO"))
            meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual(meta["resume_session_id"], first.session_id)

    def test_contract_digest_changes_when_repository_config_changes(self) -> None:
        """A policy/config change must produce a new digest and invalidate old continuation evidence."""
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td))
            first = compute_review_contract_digest(load_policy(repo), load_config(repo))
            (repo / ".guard").mkdir(exist_ok=True)
            (repo / ".guard/config.json").write_text('{"main_branch":"main","review":{"project_title":"changed"}}\n', encoding="utf-8")
            second = compute_review_contract_digest(load_policy(repo), load_config(repo))
            self.assertNotEqual(first, second)

    def test_contract_digest_changes_with_review_contract_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td))
            policy, config = load_policy(repo), load_config(repo)
            for digest in (compute_review_contract_digest, session.compute_session_contract_digest):
                with self.subTest(digest=digest.__name__):
                    baseline = digest(policy, config)
                    with mock.patch.object(session, "REVIEW_CONTRACT_VERSION", "future"):
                        self.assertNotEqual(baseline, digest(policy, config))

    def test_contract_digest_ignores_runtime_python_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, _ = self._init_repo(root)
            policy, config = load_policy(repo), load_config(repo)
            runtime = root / "installed" / "the_guard"
            review = runtime / "review"
            review.mkdir(parents=True)
            for name in ("config.py", "policy.py", "git_helpers.py"):
                (runtime / name).write_text("# Packaged module\n", encoding="utf-8")
            module = review / "different_name.py"
            for digest in (compute_review_contract_digest, session.compute_session_contract_digest):
                with self.subTest(digest=digest.__name__):
                    baseline = digest(policy, config)
                    module.write_text("# Patched runtime\n", encoding="utf-8")
                    with mock.patch.object(session, "__file__", str(review / "session.py")):
                        self.assertEqual(baseline, digest(policy, config))
                        module.write_text("# Another release\n", encoding="utf-8")
                        self.assertEqual(baseline, digest(policy, config))

    def test_scoped_contract_digest_changes_with_committed_repository_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td), review={})
            config_path = repo / ".guard/config.json"
            config_data = {"topology": {"modules": [{
                "path": "app", "boundary_docs": ["app/README.md"],
            }]}}
            config_path.write_text(json.dumps(config_data), encoding="utf-8")
            app = repo / "app"
            app.mkdir()
            boundary = app / "README.md"
            boundary.write_text("Application owns the source data.\n", encoding="utf-8")
            (app / "main.py").write_text("value = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "Add reviewed application")

            def digest() -> str:
                scope = collect_review_scope(repo)
                config = load_config(repo, revision=scope.head_sha)
                policy = load_policy(repo, revision=scope.head_sha, config=config)
                return compute_review_contract_digest(
                    policy, config, repo_root=repo, revision=scope.head_sha, scope=scope,
                )

            previous = digest()
            policy_path = repo / "docs/standards/rules/single-source-of-truth.md"
            updates = (
                (policy_path, policy_path.read_text() + "\nKeep data ownership explicit.\n"),
                (config_path, json.dumps({**config_data, "review": {"project_title": "App"}})),
                (boundary, "Application owns source data and validation.\n"),
            )
            for path, content in updates:
                with self.subTest(path=path.relative_to(repo)):
                    path.write_text(content, encoding="utf-8")
                    _git(repo, "commit", "-am", f"Update {path.name}")
                    current = digest()
                    self.assertNotEqual(previous, current)
                    previous = current

    def test_scoped_contract_digest_covers_only_touched_and_one_hop_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td))
            for module in ("a", "b", "c", "d"):
                (repo / f"services/{module}").mkdir(parents=True)
                (repo / f"services/{module}/main.py").write_text("value = 1\n")
                (repo / f"services/{module}/CLAUDE.md").write_text(f"{module} owner\n")
            (repo / "docs/a-owner.md").write_text("a explicit owner\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "module baseline")
            base = _git(repo, "rev-parse", "HEAD")
            (repo / "services/a/main.py").write_text("value = 2\n")
            _git(repo, "commit", "-am", "reviewed change")
            head = _git(repo, "rev-parse", "HEAD")
            scope = ReviewScope(
                base_ref="main",
                merge_base=base,
                head_sha=head,
                changed_files=("services/a/main.py",),
                reviewable_files=("services/a/main.py",),
                submodule_changes=(),
                patch_digest="patch",
            )
            modules = [
                {
                    "path": "services/a",
                    "dependencies": ["services/b"],
                    "boundary_docs": ["docs/a-owner.md"],
                },
                {"path": "services/b", "layer": "domain", "role": "upstream owner"},
                {"path": "services/c", "dependencies": ["services/a"], "layer": "workflow"},
                {"path": "services/d", "layer": "surface", "role": "unrelated owner"},
            ]
            config = GuardConfig(topology={"modules": modules})
            policy = load_policy(repo, revision=head)

            def digest(config_value: GuardConfig = config, revision: str = head) -> str:
                return compute_review_contract_digest(
                    policy, config_value, repo_root=repo, revision=revision, scope=scope
                )

            def variant(overrides: dict[str, dict]) -> GuardConfig:
                return GuardConfig(topology={"modules": [
                    {**module, **overrides.get(module["path"], {})}
                    for module in modules
                ]})

            touched, upstream, downstream = resolve_scope_modules(
                repo, scope, config, revision=head
            )
            self.assertEqual(touched, {"services/a"})
            self.assertEqual(upstream, {"services/b"})
            self.assertEqual(downstream, {"services/c"})
            baseline = digest()

            # Unrelated module declarations, unrelated neighbour edges, neighbour role prose,
            # and one-hop boundary prose stay outside the contract.
            self.assertEqual(
                baseline, digest(variant({"services/d": {"layer": "foundation"}}))
            )
            self.assertEqual(
                baseline,
                digest(variant({"services/d": {"dependencies": ["services/b"]}})),
            )
            self.assertEqual(
                baseline,
                digest(variant({"services/b": {"dependencies": ["services/d"]}})),
            )
            self.assertEqual(
                baseline,
                digest(variant({"services/c": {"dependencies": ["services/a", "services/d"]}})),
            )
            self.assertEqual(
                baseline, digest(variant({"services/b": {"role": "tighter owner"}}))
            )
            self.assertEqual(
                baseline, digest(variant({"services/c": {"role": "downstream owner"}}))
            )
            (repo / "services/b/CLAUDE.md").write_text("b owner tightened\n")
            _git(repo, "commit", "-am", "upstream module prose")
            upstream_doc = _git(repo, "rev-parse", "HEAD")
            self.assertEqual(baseline, digest(revision=upstream_doc))
            (repo / "services/c/CLAUDE.md").write_text("c owner tightened\n")
            _git(repo, "commit", "-am", "downstream module prose")
            downstream_doc = _git(repo, "rev-parse", "HEAD")
            self.assertEqual(baseline, digest(revision=downstream_doc))
            (repo / "services/d/CLAUDE.md").write_text("d owner tightened\n")
            _git(repo, "commit", "-am", "unrelated module prose")
            unrelated_doc = _git(repo, "rev-parse", "HEAD")
            self.assertEqual(baseline, digest(revision=unrelated_doc))

            # Touched prose/role and one-hop structural contract changes invalidate.
            (repo / "services/a/CLAUDE.md").write_text("a owner tightened\n")
            _git(repo, "commit", "-am", "touched module prose")
            touched_doc = _git(repo, "rev-parse", "HEAD")
            self.assertNotEqual(baseline, digest(revision=touched_doc))
            (repo / "docs/a-owner.md").write_text("a explicit owner tightened\n")
            _git(repo, "commit", "-am", "touched explicit boundary document")
            touched_explicit_doc = _git(repo, "rev-parse", "HEAD")
            self.assertNotEqual(baseline, digest(revision=touched_explicit_doc))
            self.assertNotEqual(
                baseline, digest(variant({"services/a": {"role": "updated a owner"}}))
            )
            self.assertNotEqual(
                baseline, digest(variant({"services/a": {"dependencies": []}}))
            )
            for upstream_change in (
                {"layer": "workflow"},
                {"dependencies": ["services/a"]},
                {"retired": True},
            ):
                with self.subTest(upstream_change=upstream_change):
                    self.assertNotEqual(
                        baseline, digest(variant({"services/b": upstream_change}))
                    )
            for downstream_change in (
                {"layer": "surface"},
                {"dependencies": []},
                {"retired": True},
            ):
                with self.subTest(downstream_change=downstream_change):
                    self.assertNotEqual(
                        baseline, digest(variant({"services/c": downstream_change}))
                    )

            # A scope touching no declared module keeps the empty scoped projection.
            unbound_scope = replace(
                scope,
                changed_files=("tests/test_x.py",),
                reviewable_files=("tests/test_x.py",),
            )

            def unbound_digest(config_value: GuardConfig = config) -> str:
                return compute_review_contract_digest(
                    policy,
                    config_value,
                    repo_root=repo,
                    revision=head,
                    scope=unbound_scope,
                )

            self.assertEqual(
                unbound_digest(), unbound_digest(variant({"services/d": {"layer": "foundation"}}))
            )
            self.assertEqual(
                unbound_digest(),
                unbound_digest(variant({"services/d": {"dependencies": ["services/b"]}})),
            )
            config_scope = replace(
                unbound_scope,
                changed_files=(".guard/config.json", "tests/test_x.py"),
                reviewable_files=(".guard/config.json", "tests/test_x.py"),
            )
            self.assertNotEqual(
                compute_review_contract_digest(
                    policy, config, repo_root=repo, revision=head, scope=config_scope
                ),
                compute_review_contract_digest(
                    policy,
                    variant({"services/d": {"layer": "foundation"}}),
                    repo_root=repo,
                    revision=head,
                    scope=config_scope,
                ),
            )

            # Standalone callers keep the complete-config behavior.
            full_baseline = compute_review_contract_digest(
                policy, config, repo_root=repo, revision=head
            )
            self.assertNotEqual(
                full_baseline,
                compute_review_contract_digest(
                    policy, config, repo_root=repo, revision=unrelated_doc
                ),
            )

    def test_scope_module_resolution_follows_boundary_document_symlink_targets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td))
            (repo / "docs/owner.md").write_text("Owner contract.\n")
            (repo / "services/a").mkdir(parents=True)
            (repo / "services/a/main.py").write_text("value = 1\n")
            (repo / "services/a/CLAUDE.md").symlink_to("../../docs/owner.md")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "symlinked boundary document")
            head = _git(repo, "rev-parse", "HEAD")
            scope = ReviewScope(
                base_ref="main",
                merge_base=head,
                head_sha=head,
                changed_files=("docs/owner.md",),
                reviewable_files=("docs/owner.md",),
                submodule_changes=(),
                patch_digest="patch",
            )
            config = GuardConfig(topology={"modules": [{"path": "services/a"}]})
            self.assertEqual(
                resolve_scope_modules(repo, scope, config, revision=head),
                ({"services/a"}, set(), set()),
            )

    def test_conversational_incremental_review_resumes_session_and_persists_logs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            (repo / "services/catalog").mkdir(parents=True)
            readers_py = repo / "services/catalog/readers.py"
            readers_py.write_text(
                "def read_qualification_obligations():\n    return []\n",
                encoding="utf-8",
            )
            _git(repo, "add", "services/catalog/readers.py")
            _git(repo, "commit", "-m", "round 1 commit with dead shell")

            fake_home = tmp / "home"
            fake_bin = fake_home / ".local/bin"
            cfg_file = fake_home / ".config/the-guard/review-agent.json"
            calls_file = tmp / "claude_calls.jsonl"
            (fake_home / ".claude").mkdir(parents=True)

            _write_exec(
                fake_bin / "claude",
                "#!/usr/bin/env python3\n"
                "import json, os, sys, subprocess\n"
                "if '--version' in sys.argv:\n"
                "    print('2.0.0')\n"
                "    raise SystemExit(0)\n"
                "args = sys.argv[1:]\n"
                "prompt = sys.stdin.read()\n"
                "resume_id = args[args.index('--resume') + 1] if '--resume' in args else ''\n"
                "session_id = args[args.index('--session-id') + 1] if '--session-id' in args else (resume_id or 'sid-default')\n"
                "with open(os.environ['CLAUDE_CALLS_FILE'], 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'args': args, 'resume_id': resume_id, 'session_id': session_id, 'prompt': prompt}) + '\\n')\n"
                "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': session_id}))\n"
                "if not resume_id:\n"
                "    print(json.dumps({'type': 'result', 'session_id': session_id, 'structured_output': {\n"
                "        'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(), 'verdict': 'NO-GO',\n"
                "        'summary': 'dead shell remained',\n"
                "        'blocking_findings': [{\n"
                "            'rule_id': 'guard.single-source-of-truth',\n"
                "            'file': 'services/catalog/readers.py',\n"
                "            'line': 1,\n"
                "            'issue': 'dead shell read_qualification_obligations',\n"
                "            'required_fix': 'remove dead shell function',\n"
                "        }],\n"
                "    }}))\n"
                "else:\n"
                "    print(json.dumps({'type': 'result', 'session_id': session_id, 'structured_output': {\n"
                "        'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(), 'verdict': 'GO',\n"
                "        'summary': os.environ['PRIOR_HEAD'][:10] + ' problems fixed',\n"
                "        'blocking_findings': [],\n"
                "    }}))\n",
            )

            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(fake_home),
                "THE_GUARD_REVIEW_CONFIG": str(cfg_file),
                "CLAUDE_CALLS_FILE": str(calls_file),
            }

            r1 = run_architecture_review(repo, env=env)
            self.assertEqual(r1.verdict, "NO-GO")
            self.assertEqual(r1.mode, "full")
            self.assertTrue(r1.session_id)
            self.assertTrue(Path(r1.log_path).is_file())

            saved_session = load_review_session(repo)
            self.assertIsNotNone(saved_session)
            assert saved_session is not None
            self.assertEqual(saved_session.session_id, r1.session_id)
            self.assertEqual(saved_session.round_count, 1)
            self.assertEqual(len(saved_session.last_blocking_findings), 1)
            session_file = next((repo / ".git/the-guard-sessions").glob("*.json"))
            legacy_payload = json.loads(session_file.read_text())
            self.assertEqual(legacy_payload.pop("initial_head_sha"), r1.head_sha)
            session_file.write_text(json.dumps(legacy_payload))
            self.assertEqual(load_review_session(repo).initial_head_sha, r1.head_sha)

            readers_py.write_text(
                "def read_completion_tail():\n    return {'tail': 1}\n",
                encoding="utf-8",
            )
            _git(repo, "add", "services/catalog/readers.py")
            _git(repo, "commit", "-m", "round 2 remove dead shell")

            env["PRIOR_HEAD"] = r1.head_sha
            r2 = run_architecture_review(repo, env=env)
            self.assertEqual(r2.verdict, "GO")
            self.assertEqual(r2.mode, "incremental")
            self.assertEqual(r2.session_id, r1.session_id)
            self.assertIsNotNone(load_valid_receipt(repo, r2.patch_digest))

            calls = [
                json.loads(line)
                for line in calls_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["resume_id"], "")
            self.assertEqual(calls[1]["resume_id"], r1.session_id)
            self.assertIn("Continue round 2", calls[1]["prompt"])
            self.assertIn(
                "dead shell read_qualification_obligations", calls[1]["prompt"]
            )
            self.assertIn("read_completion_tail", calls[1]["prompt"])
            self.assertNotIn("Session Batch Read Plan", calls[1]["prompt"])
            for contract_field in (
                "reviewed_head_sha",
                "prior_unresolved",
                "introduced_by_delta",
            ):
                self.assertIn(contract_field, calls[1]["prompt"])
            self.assertEqual(
                saved_session.last_blocking_findings[0].finding_origin,
                "initial_full_scope",
            )

            log_dir = review_logs_dir(repo, env)
            self.assertTrue((log_dir / "latest.json").is_file())
            self.assertTrue((log_dir / "index.jsonl").is_file())
            index_entries = [
                json.loads(l)
                for l in (log_dir / "index.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            self.assertEqual(len(index_entries), 2)
            self.assertEqual(index_entries[0]["mode"], "full")
            self.assertEqual(index_entries[1]["mode"], "incremental")

            logger = ReviewRunLogger(
                repo / ".git",
                worktree_path=repo,
                branch="topic",
                provider="claude",
                mode="full",
                merge_base=r2.merge_base,
                head_sha=r2.head_sha,
                patch_digest=r2.patch_digest,
                reviewable_file_count=1,
                prompt="review",
                env=env,
            )
            logger.finish(status="completed")
            # Quiet worktrees retain their evidence despite a much noisier peer.
            newest = logger.meta_path.stat().st_mtime
            for idx in range(120):
                prefix = f"retention-{idx:03d}"
                meta = log_dir / f"{prefix}.meta.json"
                meta.write_text(
                    json.dumps({"worktree": "quiet" if idx < 12 else "noisy"})
                )
                mtime = newest - 120 + idx
                os.utime(meta, (mtime, mtime))
                for suffix in (".prompt.md", ".events.jsonl"):
                    (log_dir / f"{prefix}{suffix}").write_text("evidence")
            deleted_worktree = str(tmp / "deleted-wt")
            orphan_latest = log_dir / "latest-deleted.json"
            orphan_latest.write_text(json.dumps({"worktree": deleted_worktree}))
            active_latest = log_dir / "latest-active.json"
            active_latest.write_text(json.dumps({"worktree": str(repo)}))
            for idx in range(12):
                meta = log_dir / f"deleted-{idx}.meta.json"
                meta.write_text(json.dumps({"worktree": deleted_worktree}))
                os.utime(meta, (1 + idx, 1 + idx))
            logger._prune_old_runs()
            self.assertFalse(orphan_latest.exists())
            self.assertTrue(active_latest.exists())
            self.assertEqual(list(log_dir.glob("deleted-*.meta.json")), [])
            self.assertEqual(len(list(log_dir.glob("*.meta.json"))), 30)
            for idx in range(12):
                expected = idx >= 8
                for suffix in (".meta.json", ".prompt.md", ".events.jsonl"):
                    self.assertEqual(
                        (log_dir / f"retention-{idx:03d}{suffix}").exists(), expected
                    )

    def test_unverified_session_resume_falls_back_to_full_review_before_issuing_go(
        self,
    ) -> None:
        for failure_mode in ("session", "sha", "missing"):
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                repo, _ = self._init_repo(tmp)
                (repo / "services/catalog").mkdir(parents=True)
                readers_py = repo / "services/catalog/readers.py"
                readers_py.write_text(
                    "def legacy_fn():\n    return []\n", encoding="utf-8"
                )
                _git(repo, "add", "services/catalog/readers.py")
                _git(repo, "commit", "-m", "round 1 commit")

                fake_home = tmp / "home"
                fake_bin = fake_home / ".local/bin"
                cfg_file = fake_home / ".config/the-guard/review-agent.json"
                calls_file = tmp / "agy_calls.jsonl"
                (fake_home / ".gemini/antigravity-cli").mkdir(parents=True)

                _write_exec(
                    fake_bin / "agy",
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys, subprocess\n"
                    "if '--version' in sys.argv:\n"
                    "    print('1.4.2')\n"
                    "    raise SystemExit(0)\n"
                    "args = sys.argv[1:]\n"
                    "prompt = json.loads(sys.stdin.read())['message']['content']\n"
                    "resume_id = args[args.index('--conversation') + 1] if '--conversation' in args else ''\n"
                    "calls_path = os.environ['AGY_CALLS_FILE']\n"
                    "call_idx = len(open(calls_path, encoding='utf-8').read().splitlines()) if os.path.exists(calls_path) else 0\n"
                    "with open(calls_path, 'a', encoding='utf-8') as f:\n"
                    "    f.write(json.dumps({'call_idx': call_idx, 'resume_id': resume_id, 'prompt': prompt}) + '\\n')\n"
                    "if call_idx == 0:\n"
                    "    print(json.dumps({'event': 'init', 'conversation_id': 'conv-round-1'}))\n"
                    "    print(json.dumps({'event': 'result', 'result': {'structured_output': {\n"
                    "        'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(), 'verdict': 'NO-GO',\n"
                    "        'summary': 'legacy shell',\n"
                    "        'blocking_findings': [{\n"
                    "            'rule_id': 'guard.single-source-of-truth',\n"
                    "            'file': 'services/catalog/readers.py',\n"
                    "            'line': 1,\n"
                    "            'issue': 'legacy_fn is dead',\n"
                    "            'required_fix': 'delete legacy_fn',\n"
                    "        }],\n"
                    "    }}}))\n"
                    "elif resume_id:\n"
                    "    mode = os.environ['FAILURE_MODE']\n"
                    "    sid = 'conv-brand-new-unverified' if mode == 'session' else resume_id\n"
                    "    print(json.dumps({'event': 'init', 'conversation_id': sid}))\n"
                    "    payload = {'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(), 'verdict': 'GO', 'summary': 'blind incremental go', 'blocking_findings': []}\n"
                    "    if mode == 'sha':\n"
                    "        payload['reviewed_head_sha'] = os.environ['STALE_HEAD']\n"
                    "    if mode == 'missing':\n"
                    "        del payload['reviewed_head_sha']\n"
                    "    print(json.dumps({'event': 'result', 'result': {'structured_output': payload}}))\n"
                    "else:\n"
                    "    print(json.dumps({'event': 'init', 'conversation_id': 'conv-fresh-full'}))\n"
                    "    print(json.dumps({'event': 'result', 'result': {'structured_output': {\n"
                    "        'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(), 'verdict': 'GO', 'summary': 'verified full review go', 'blocking_findings': []\n"
                    "    }}}))\n",
                )

                env = {
                    "PATH": f"{fake_bin}:/usr/bin:/bin",
                    "HOME": str(fake_home),
                    "THE_GUARD_REVIEW_CONFIG": str(cfg_file),
                    "AGY_CALLS_FILE": str(calls_file),
                }

                r1 = run_architecture_review(repo, env=env)
                self.assertEqual(r1.verdict, "NO-GO")
                self.assertEqual(r1.session_id, "conv-round-1")

                readers_py.write_text(
                    "def active_fn():\n    return {'ok': True}\n", encoding="utf-8"
                )
                _git(repo, "add", "services/catalog/readers.py")
                _git(repo, "commit", "-m", "round 2 replace legacy_fn")

                env["STALE_HEAD"] = r1.head_sha
                env["FAILURE_MODE"] = failure_mode
                r2 = run_architecture_review(repo, env=env)
                self.assertEqual(r2.verdict, "GO")
                self.assertEqual(r2.mode, "full")
                self.assertEqual(r2.session_id, "conv-fresh-full")
                self.assertEqual(r2.summary, "verified full review go")
                self.assertIsNotNone(load_valid_receipt(repo, r2.patch_digest))

                calls = [
                    json.loads(l)
                    for l in calls_file.read_text(encoding="utf-8").splitlines()
                    if l.strip()
                ]
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[1]["resume_id"], "conv-round-1")
                self.assertEqual(calls[2]["resume_id"], "")
                self.assertIn("Full branch scope", calls[2]["prompt"])
                self.assertIn("legacy_fn is dead", calls[2]["prompt"])
                saved = load_review_session(repo)
                self.assertEqual(saved.session_id, "conv-fresh-full")
                self.assertEqual(saved.last_head_sha, r2.head_sha)
                self.assertEqual(saved.initial_head_sha, r1.head_sha)
                self.assertEqual(saved.last_summary, "verified full review go")
                failures = [
                    json.loads(p.read_text())
                    for p in review_logs_dir(repo, env).glob("*.meta.json")
                    if json.loads(p.read_text())["status"] == "failed"
                ]
                self.assertEqual(len(failures), 1)
                expected_error = {
                    "session": "continuation",
                    "sha": "mismatched HEAD",
                    "missing": "requires a non-empty",
                }
                self.assertIn(expected_error[failure_mode], failures[0]["error"])

    def test_session_driven_scope_manifest_folds_tests_and_generates_batch_commands(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            prod_file = repo / "services/catalog/service.py"
            ui_test_file = (
                repo / "services/client/app-ios/SampleUITests/LoginUITests.swift"
            )
            contract_test_file = (
                repo
                / "services/client/app-ios/SampleContractTests/AuthContractTests.swift"
            )
            lock_file = repo / "services/catalog/uv.lock"
            inventory_file = repo / "services/catalog/tests/test_tier_inventory.txt"
            for f in (
                prod_file,
                ui_test_file,
                contract_test_file,
                lock_file,
                inventory_file,
            ):
                f.parent.mkdir(parents=True, exist_ok=True)
            prod_file.write_text(
                "def handle_sync():\n    return 'SECRET_INLINE_DIFF_MARKER'\n",
                encoding="utf-8",
            )
            ui_test_file.write_text("class LoginUITests {}\n", encoding="utf-8")
            contract_test_file.write_text(
                "class AuthContractTests {}\n", encoding="utf-8"
            )
            lock_file.write_text("version = 1\n", encoding="utf-8")
            inventory_file.write_text("tests/unit/test_a.py\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add production and test/lock files")

            scope = collect_review_scope(repo)
            # Branch A: small/medium diff (<=15 files and <=48KB) inlines in full with no redundant Batch 1/
            inlined_prompt = build_review_prompt(repo, scope)
            self.assertIn("SECRET_INLINE_DIFF_MARKER", inlined_prompt)
            self.assertIn("all inlined below; do NOT re-read these diffs via git diff", inlined_prompt)
            self.assertNotIn("Batch 1/", inlined_prompt)
            self.assertNotIn("Test Batch 1/1", inlined_prompt)
            self.assertIn("Git Snapshot Isolation", inlined_prompt)

            # Branch B: over inline budget keeps tier-0 production inlined and generates Test Batch 1/1 for omitted tests
            bounded_prompt = build_review_prompt(
                repo, scope, env={"THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS": "320"}
            )
            self.assertIn("SECRET_INLINE_DIFF_MARKER", bounded_prompt)
            self.assertIn("Session Batch Read Plan", bounded_prompt)
            self.assertIn("Test Batch 1/1", bounded_prompt)
            self.assertIn("Omitted production/contracts 0, tests 2", bounded_prompt)

            # Branch C: THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS=0 disables Turn 1 inline diff completely
            prompt = build_review_prompt(
                repo, scope, env={"THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS": "0"}
            )
            # Raw diff body must NOT be stuffed into Turn 1 prompt when inline is disabled
            self.assertNotIn("SECRET_INLINE_DIFF_MARKER", prompt)
            # Production file is listed in core production manifest and batch git diff command
            self.assertIn("services/catalog/service.py", prompt)
            self.assertIn("Session Batch Read Plan", prompt)
            self.assertIn(
                f"git -C {repo} diff {scope.merge_base}..{scope.head_sha} -- ':(literal)services/catalog/service.py'",
                prompt,
            )
            # UITests and ContractTests are grouped into Tier 2 and Test Batch 1/1
            self.assertIn("tests/fixtures/locks 2", prompt)
            self.assertIn("[Test/fixture/lock directory summary and files]", prompt)
            self.assertIn("services/client/: 2 files (+2/-0)", prompt)
            self.assertIn("Test Batch 1/1", prompt)
            # Snapshot isolation instruction is present
            self.assertIn("Git Snapshot Isolation", prompt)
            # Fail-closed when path list does not match git diff or git revision is invalid
            with self.assertRaises(RuntimeError):
                _parse_numstat_entries(
                    repo,
                    scope.merge_base,
                    scope.head_sha,
                    (*scope.reviewable_files, "nonexistent.py"),
                )
            with self.assertRaises(RuntimeError):
                _parse_numstat_entries(
                    repo, "0000000000000000000000000000000000000000", scope.head_sha
                )

    def test_conversational_rebuttal_on_unchanged_head_resumes_session_and_issues_go(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, origin = self._init_repo(tmp)
            (repo / "services/catalog").mkdir(parents=True)
            service_py = repo / "services/catalog/service.py"
            service_py.write_text("def write_turn():\n    return 1\n", encoding="utf-8")
            _git(repo, "add", "services/catalog/service.py")
            _git(repo, "commit", "-m", "round 1 commit")

            fake_home = tmp / "home"
            fake_bin = fake_home / ".local/bin"
            cfg_file = fake_home / ".config/the-guard/review-agent.json"
            calls_file = tmp / "claude_rebuttal_calls.jsonl"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".claude.json").write_text(
                '{"oauthAccount": {"emailAddress": "dev@example.invalid"}}',
                encoding="utf-8",
            )

            _write_exec(
                fake_bin / "claude",
                "#!/usr/bin/env python3\n"
                "import json, os, sys, subprocess\n"
                "if '--version' in sys.argv:\n"
                "    print('2.1.105 (Claude Code)')\n"
                "    raise SystemExit(0)\n"
                "args = sys.argv[1:]\n"
                "prompt = sys.stdin.read()\n"
                "resume_id = args[args.index('--resume') + 1] if '--resume' in args else ''\n"
                "calls_path = os.environ['CLAUDE_CALLS_FILE']\n"
                "with open(calls_path, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'resume_id': resume_id, 'prompt': prompt}) + '\\n')\n"
                "if not resume_id:\n"
                "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-rebuttal-1'}))\n"
                "    print(json.dumps({\n"
                "        'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': 'sess-rebuttal-1',\n"
                "        'structured_output': {\n"
                "            'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(), 'verdict': 'NO-GO',\n"
                "            'summary': 'suspected missing migration',\n"
                "            'blocking_findings': [{\n"
                "                'rule_id': 'guard.single-source-of-truth',\n"
                "                'file': 'services/catalog/service.py',\n"
                "                'line': 1,\n"
                "                'issue': 'thought legacy table still existed',\n"
                "                'required_fix': 'drop legacy table',\n"
                "            }],\n"
                "        }\n"
                "    }))\n"
                "else:\n"
                "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': resume_id}))\n"
                "    print(json.dumps({\n"
                "        'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': resume_id,\n"
                "        'structured_output': {\n"
                "            'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(), 'verdict': 'GO',\n"
                "            'summary': 'verified rebuttal evidence, legacy table already dropped in migration 699',\n"
                "            'blocking_findings': [],\n"
                "        }\n"
                "    }))\n",
            )

            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(fake_home),
                "THE_GUARD_REVIEW_CONFIG": str(cfg_file),
                "CLAUDE_CALLS_FILE": str(calls_file),
            }

            r1 = run_architecture_review(repo, env=env)
            self.assertEqual(r1.verdict, "NO-GO")
            self.assertEqual(r1.mode, "full")

            # Without changing HEAD, developer submits a conversational rebuttal (--note)
            r2 = run_architecture_review(
                repo,
                env=env,
                reviewer_note="Migration 699 already dropped the legacy table; see migrations/699_drop.sql.",
            )
            self.assertEqual(r2.verdict, "GO")
            self.assertEqual(r2.mode, "incremental")
            self.assertEqual(r2.session_id, "sess-rebuttal-1")
            self.assertIsNotNone(load_valid_receipt(repo, r2.patch_digest))

            calls = [
                json.loads(l)
                for l in calls_file.read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1]["resume_id"], "sess-rebuttal-1")
            self.assertIn("Evidence-Based Rebuttal Resolution", calls[1]["prompt"])
            self.assertIn("HEAD unchanged", calls[1]["prompt"])
            self.assertIn(
                "Migration 699 already dropped the legacy table", calls[1]["prompt"]
            )

            # Advance origin/main (changing merge_base) and merge with only a non-reviewable doc change
            # (so patch_digest changes, but zero reviewable files changed):
            # Must automatically carry forward the GO receipt without invoking the LLM.
            other_clone = tmp / "other_rebuttal"
            subprocess.run(
                ["git", "clone", str(origin), str(other_clone)],
                check=True,
                capture_output=True,
            )
            _git(other_clone, "checkout", "main")
            _git(other_clone, "config", "user.email", "other@example.invalid")
            _git(other_clone, "config", "user.name", "Other")
            (other_clone / "services/other").mkdir(parents=True)
            (other_clone / "services/other/upstream.py").write_text(
                "UPSTREAM = 1\n", encoding="utf-8"
            )
            _git(other_clone, "add", "services/other/upstream.py")
            _git(other_clone, "commit", "-m", "advance main")
            _git(other_clone, "push", "origin", "main")

            _git(repo, "fetch", "origin", "main")
            _git(repo, "merge", "--no-commit", "--no-ff", "origin/main")
            (repo / "WORKING.md").write_text(
                "# updated working note during merge\n", encoding="utf-8"
            )
            _git(repo, "add", "WORKING.md")
            _git(repo, "commit", "-m", "merge origin/main with doc note")
            merged_scope = collect_review_scope(repo)
            self.assertNotEqual(merged_scope.patch_digest, r2.patch_digest)
            preview_carried = resolve_or_carry_forward_receipt(
                repo, merged_scope, persist=False
            )
            self.assertIsNotNone(preview_carried)
            self.assertIsNone(load_valid_receipt(repo, merged_scope.patch_digest))
            carried = resolve_or_carry_forward_receipt(repo, merged_scope, persist=True)
            self.assertIsNotNone(carried)
            assert carried is not None
            self.assertEqual(carried["mode"], "carried-forward")
            self.assertIsNotNone(load_valid_receipt(repo, merged_scope.patch_digest))
            self.assertEqual(load_review_session(repo).initial_head_sha, r1.head_sha)
            self.assertEqual(
                len(
                    [
                        l
                        for l in calls_file.read_text(encoding="utf-8").splitlines()
                        if l.strip()
                    ]
                ),
                2,
            )

            # Now commit a new code change after merging origin/main and pass --note:
            # Cross-merge-base incremental scope resumes the session for only the modified branch file
            # and must NOT claim "HEAD unchanged".
            service_py.write_text("def write_turn():\n    return 2\n", encoding="utf-8")
            _git(repo, "add", "services/catalog/service.py")
            _git(repo, "commit", "-m", "new code after merge")

            r3 = run_architecture_review(
                repo,
                env=env,
                reviewer_note="Note attached alongside new code after merge.",
            )
            self.assertEqual(r3.mode, "incremental")
            calls_after = [
                json.loads(l)
                for l in calls_file.read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            self.assertEqual(len(calls_after), 3)
            self.assertEqual(calls_after[2]["resume_id"], "sess-rebuttal-1")
            self.assertNotIn("HEAD unchanged", calls_after[2]["prompt"])
            self.assertIn(
                "Incremental files (1): `services/catalog/service.py`",
                calls_after[2]["prompt"],
            )
            self.assertNotIn("services/other/upstream.py", calls_after[2]["prompt"])

            # If session.merge_base is not an ancestor of scope.merge_base (while last_patch_digest still
            # points to a valid receipt r3.patch_digest), carry-forward must reject and run must fall back to full.
            service_py.write_text("def write_turn():\n    return 3\n", encoding="utf-8")
            _git(repo, "add", "services/catalog/service.py")
            _git(repo, "commit", "-m", "new code with non-ancestor session merge_base")
            cur_session = load_review_session(repo)
            assert cur_session is not None
            self.assertEqual(cur_session.initial_head_sha, r1.head_sha)
            save_review_session(
                repo,
                type(cur_session)(
                    **{
                        **cur_session.__dict__,
                        "merge_base": "0" * 40,
                        "last_patch_digest": r3.patch_digest,
                    }
                ),
            )
            scope_r4 = collect_review_scope(repo)
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, scope_r4))
            r4 = run_architecture_review(
                repo,
                env=env,
                force=False,
                reviewer_note="Note with non-ancestor merge_base.",
            )
            self.assertEqual(r4.mode, "full")
            self.assertEqual(load_review_session(repo).initial_head_sha, r4.head_sha)
            calls_final = [
                json.loads(l)
                for l in calls_file.read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            self.assertEqual(len(calls_final), 4)
            self.assertEqual(calls_final[3]["resume_id"], "")
            self.assertIn(
                "Different review baseline: review the full current branch scope",
                calls_final[3]["prompt"],
            )

    def test_carry_forward_fails_closed_on_delta_enumeration_error_and_glob_path_diff_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, origin = self._init_repo(tmp)
            glob_dir = repo / "services/catalog/[slug]"
            glob_dir.mkdir(parents=True)
            glob_file = glob_dir / "handler.py"
            glob_file.write_text(
                "def handle():\n    return 'branch_v1'\n", encoding="utf-8"
            )
            _git(repo, "add", "services/catalog/[slug]/handler.py")
            _git(repo, "commit", "-m", "add glob path handler")

            r1 = run_architecture_review(
                repo,
                reviewer_fn=lambda _p: {
                    "verdict": "GO",
                    "summary": "glob ok",
                    "blocking_findings": [],
                },
            )
            self.assertEqual(r1.verdict, "GO")

            other = tmp / "other_glob"
            subprocess.run(
                ["git", "clone", str(origin), str(other)],
                check=True,
                capture_output=True,
            )
            _git(other, "checkout", "main")
            _git(other, "config", "user.email", "other@example.invalid")
            _git(other, "config", "user.name", "Other")
            (other / "services/other").mkdir(parents=True)
            (other / "services/other/base.py").write_text(
                "BASE = 1\n", encoding="utf-8"
            )
            _git(other, "add", "services/other/base.py")
            _git(other, "commit", "-m", "advance main")
            _git(other, "push", "origin", "main")

            _git(repo, "fetch", "origin", "main")
            _git(repo, "merge", "--no-commit", "--no-ff", "origin/main")
            (repo / "WORKING.md").write_text("# merge note\n", encoding="utf-8")
            _git(repo, "add", "WORKING.md")
            _git(repo, "commit", "-m", "merge main with doc note")

            merged_scope = collect_review_scope(repo)
            session = load_review_session(repo)
            assert session is not None

            # 1) Simulate `git diff --raw` failure during _collect_branch_delta:
            # Must raise RuntimeError in _collect_branch_delta, and resolve_or_carry_forward_receipt
            # must fail closed (return None, no receipt written, check-push exits 2).
            real_git = subprocess.run

            def _failing_raw_diff(
                cmd: list[str], *args: object, **kwargs: object
            ) -> subprocess.CompletedProcess[bytes]:
                if (
                    len(cmd) >= 6
                    and cmd[:4] == ["git", "-c", "core.fsmonitor=false", "diff"]
                    and "--raw" in cmd
                    and f"{session.merge_base}..{session.last_head_sha}" in cmd
                ):
                    return subprocess.CompletedProcess(
                        cmd, 128, b"", b"fatal: simulated corrupt pack"
                    )
                return real_git(cmd, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch(
                "the_guard.review.runner.subprocess.run", side_effect=_failing_raw_diff
            ):
                with self.assertRaises(RuntimeError):
                    _collect_branch_delta(repo, merged_scope, session)
                self.assertIsNone(
                    collect_incremental_scope(repo, merged_scope, session)
                )
                self.assertIsNone(resolve_or_carry_forward_receipt(repo, merged_scope))
            self.assertIsNone(load_valid_receipt(repo, merged_scope.patch_digest))

            chk_proc = subprocess.run(
                [sys.executable, str(GATE_CLI), "check-push", "--repo-root", str(repo)],
                capture_output=True,
                text=True,
                check=False,
            )
            # Without the simulated error, check-push succeeds in-memory without writing receipt to disk:
            self.assertEqual(chk_proc.returncode, 0)
            self.assertIn("VERIFIED", chk_proc.stdout)
            self.assertIsNone(load_valid_receipt(repo, merged_scope.patch_digest))

            # 2) Modify the glob-path file after merge so its blob differs from session.last_head_sha:
            # Even if per-file diff is normal or if per-file diff fails, the file must be treated as changed
            # and resolve_or_carry_forward_receipt must refuse to carry forward.
            glob_file.write_text(
                "def handle():\n    return 'branch_v2'\n", encoding="utf-8"
            )
            _git(repo, "add", "services/catalog/[slug]/handler.py")
            _git(repo, "commit", "-m", "modify glob path handler")
            glob_scope = collect_review_scope(repo)
            delta = _collect_branch_delta(repo, glob_scope, session)
            self.assertIsNotNone(delta)
            assert delta is not None
            self.assertIn("services/catalog/[slug]/handler.py", delta.reviewable_files)
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, glob_scope))

            # Even if both per-file diffs returned empty bytes, _is_same_per_file_branch_patch must return False (fail-closed)
            self.assertFalse(
                _is_same_per_file_branch_patch(
                    repo,
                    old_range=f"{session.merge_base}..{session.last_head_sha}",
                    new_range=f"{glob_scope.merge_base}..{glob_scope.head_sha}",
                    path="services/catalog/[slug]/nonexistent.py",
                )
            )

    def test_transient_prompt_too_long_failure_preserves_claude_as_preferred_provider(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            (repo / "services/catalog").mkdir(parents=True)
            (repo / "services/catalog/service.py").write_text(
                "x = 1\n", encoding="utf-8"
            )
            _git(repo, "add", "services/catalog/service.py")
            _git(repo, "commit", "-m", "commit")

            fake_home = tmp / "home"
            fake_bin = fake_home / ".local/bin"
            cfg_file = fake_home / ".config/the-guard/review-agent.json"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".claude.json").write_text(
                '{"oauthAccount": {"emailAddress": "dev@example.invalid"}}',
                encoding="utf-8",
            )
            (fake_home / ".gemini/antigravity-cli").mkdir(parents=True)

            _write_exec(
                fake_bin / "claude",
                "#!/usr/bin/env python3\n"
                "import json, sys, subprocess\n"
                "if '--version' in sys.argv:\n"
                "    print('2.1.105 (Claude Code)')\n"
                "    raise SystemExit(0)\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Prompt is too long'}))\n"
                "raise SystemExit(1)\n",
            )
            _write_exec(
                fake_bin / "agy",
                "#!/usr/bin/env python3\n"
                "import json, sys, subprocess\n"
                "if '--version' in sys.argv:\n"
                "    print('1.4.2')\n"
                "    raise SystemExit(0)\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'event': 'init', 'conversation_id': 'agy-1'}))\n"
                "print(json.dumps({'event': 'result', 'result': {'structured_output': {\n"
                "    'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(), 'verdict': 'GO', 'summary': 'fallback ok', 'blocking_findings': []\n"
                "}}}))\n",
            )

            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(fake_home),
                "THE_GUARD_REVIEW_CONFIG": str(cfg_file),
            }

            probe_environment(repo, env=env, priority_order=["claude", "agy"])
            before = cfg_file.read_bytes()
            result = run_architecture_review(repo, env=env)
            self.assertEqual(result.verdict, "GO")
            self.assertEqual(result.provider, "agy")
            self.assertEqual(cfg_file.read_bytes(), before)

    def test_run_metadata_records_incremental_and_resume_failure_reasons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            service = repo / "services/catalog/service.py"
            service.parent.mkdir(parents=True)
            service.write_text("value = 1\n", encoding="utf-8")
            _git(repo, "add", "services/catalog/service.py")
            _git(repo, "commit", "-m", "round 1")

            fake_home = tmp / "home"
            fake_bin = fake_home / ".local/bin"
            cfg_file = fake_home / ".config/the-guard/review-agent.json"
            log_dir = tmp / "logs"
            (fake_home / ".claude").mkdir(parents=True)
            _write_exec(
                fake_bin / "claude",
                "#!/usr/bin/env python3\n"
                "import json, os, subprocess, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('2.0.0')\n"
                "    raise SystemExit(0)\n"
                "args = sys.argv[1:]\n"
                "sys.stdin.read()\n"
                "if '--resume' in args and os.environ.get('FAIL_RESUME') == '1':\n"
                "    print(json.dumps({'type': 'error', 'message': 'resume transport exploded'}))\n"
                "    raise SystemExit(1)\n"
                "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'reason-session'}))\n"
                "print(json.dumps({'type': 'result', 'result': {'structured_output': {\n"
                "    'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),\n"
                "    'verdict': 'GO', 'summary': 'reason probe', 'blocking_findings': []\n"
                "}}}))\n",
            )
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(fake_home),
                "THE_GUARD_REVIEW_CONFIG": str(cfg_file),
                "THE_GUARD_REVIEW_LOG_DIR": str(log_dir),
            }

            def meta_of(result) -> dict:
                return json.loads(
                    Path(
                        result.log_path.replace(".events.jsonl", ".meta.json")
                    ).read_text(encoding="utf-8")
                )

            first = run_architecture_review(repo, env=env)
            self.assertEqual(first.mode, "full")

            service.write_text("value = 2\n", encoding="utf-8")
            _git(repo, "add", "services/catalog/service.py")
            _git(repo, "commit", "-m", "round 2")
            incremental = run_architecture_review(repo, env=env)
            self.assertEqual(incremental.mode, "incremental")
            self.assertEqual(meta_of(incremental)["full_review_reason"], "")

            service.write_text("value = 3\n", encoding="utf-8")
            _git(repo, "add", "services/catalog/service.py")
            _git(repo, "commit", "-m", "round 3")
            fallback = run_architecture_review(repo, env={**env, "FAIL_RESUME": "1"})
            self.assertEqual(fallback.mode, "full")
            self.assertEqual(meta_of(fallback)["full_review_reason"], "resume_failed")
            failed = [
                payload
                for payload in (
                    json.loads(path.read_text(encoding="utf-8"))
                    for path in log_dir.glob("*.meta.json")
                )
                if payload["status"] == "failed"
            ]
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0]["mode"], "incremental")
            self.assertEqual(failed[0]["full_review_reason"], "")

    def _make_fake_claude_env(
        self, tmp: Path, *, first_verdict: str = "GO"
    ) -> tuple[dict[str, str], Path]:
        fake_home = tmp / "home"
        (fake_home / ".claude").mkdir(parents=True, exist_ok=True)
        fake_bin = fake_home / ".local/bin"
        calls_file = tmp / "claude_calls.jsonl"
        _write_exec(
            fake_bin / "claude",
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.0.0')\n"
            "    raise SystemExit(0)\n"
            "args = sys.argv[1:]\n"
            "prompt = sys.stdin.read()\n"
            "resume_id = args[args.index('--resume') + 1] if '--resume' in args else ''\n"
            "calls_path = os.environ['CLAUDE_CALLS_FILE']\n"
            "with open(calls_path, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'resume_id': resume_id, 'prompt': prompt}) + '\\n')\n"
            "if os.environ.get('FAIL_IF_INVOKED') == '1':\n"
            "    raise SystemExit('provider should not be invoked')\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': resume_id or 'slice-session'}))\n"
            "verdict = os.environ.get('NEXT_VERDICT', 'GO')\n"
            "findings = [] if verdict == 'GO' else [{\n"
            "    'rule_id': 'guard.single-source-of-truth', 'file': 'services/x/main.py', 'line': 1,\n"
            "    'issue': 'needs fix', 'required_fix': 'fix it', 'finding_origin': 'initial_full_scope',\n"
            "}]\n"
            "print(json.dumps({'type': 'result', 'result': {'structured_output': {\n"
            "    'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),\n"
            "    'verdict': verdict, 'summary': 'review complete', 'blocking_findings': findings,\n"
            "}}}))\n",
        )
        env = {
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "HOME": str(fake_home),
            "THE_GUARD_REVIEW_CONFIG": str(fake_home / ".config/the-guard/review-agent.json"),
            "THE_GUARD_REVIEW_LOG_DIR": str(tmp / "logs"),
            "CLAUDE_CALLS_FILE": str(calls_file),
            "NEXT_VERDICT": first_verdict,
        }
        return env, calls_file

    def _init_branch_config_repo(
        self, tmp: Path, *, first_verdict: str = "GO"
    ) -> tuple[Path, dict[str, str], Path, ReviewResult]:
        repo, _ = self._init_repo(tmp)
        _git(repo, "switch", "main")
        (repo / ".guard").mkdir()
        base_config = {
            "topology": {
                "layers": {"core": ["core"], "service": ["core", "service"]},
                "modules": [
                    {"path": "services/b", "layer": "core", "role": "dependency owner", "dependencies": []},
                    {"path": "services/c", "layer": "service", "role": "other owner", "dependencies": ["services/b"]},
                ],
                "retired_tables": [{"tables": ["c_only"], "scope_prefixes": ["services/c"]}],
            }
        }
        (repo / ".guard/config.json").write_text(json.dumps(base_config, indent=2) + "\n")
        for mod in ("b", "c"):
            d = repo / "services" / mod
            d.mkdir(parents=True)
            (d / "main.py").write_text("value = 1\n")
            (d / "CLAUDE.md").write_text(f"{mod} original boundary\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "baseline modules")
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        _git(repo, "switch", "topic")
        _git(repo, "rebase", "main")
        x_dir = repo / "services/x"
        x_dir.mkdir(parents=True)
        (x_dir / "main.py").write_text("value = 1\n")
        (x_dir / "CLAUDE.md").write_text("x owner boundary\n")
        branch_cfg = json.loads((repo / ".guard/config.json").read_text())
        branch_cfg["topology"]["modules"].append(
            {"path": "services/x", "layer": "service", "role": "x owner", "dependencies": ["services/b"]}
        )
        (repo / ".guard/config.json").write_text(json.dumps(branch_cfg, indent=2) + "\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "add services/x module and declaration")

        env, calls_file = self._make_fake_claude_env(tmp, first_verdict=first_verdict)
        first = run_architecture_review(repo, env=env)
        self.assertEqual((first.mode, first.verdict, first.session_id), ("full", first_verdict, "slice-session"))
        return repo, env, calls_file, first

    def _rebase_topic_resolving_config(self, repo: Path, merged_config: dict) -> None:
        proc = subprocess.run(
            ["git", "rebase", "main"], cwd=repo, capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            (repo / ".guard/config.json").write_text(json.dumps(merged_config, indent=2) + "\n")
            _git(repo, "add", ".guard/config.json")
            env = {**os.environ, "GIT_EDITOR": "true"}
            subprocess.run(
                ["git", "rebase", "--continue"], cwd=repo, env=env, check=True, capture_output=True, text=True,
            )

    def test_branch_config_edit_rebase_ignores_unrelated_main_changes_and_comma_shift(self) -> None:
        for verdict in ("GO", "NO-GO"):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as td:
                repo, env, calls_file, first = self._init_branch_config_repo(Path(td), first_verdict=verdict)
                prior = load_review_session(repo)
                assert prior is not None

                _git(repo, "switch", "main")
                cfg = json.loads((repo / ".guard/config.json").read_text())
                cfg["topology"]["modules"][1]["role"] = "other owner updated upstream"
                cfg["topology"]["modules"].append(
                    {"path": "services/z", "layer": "service", "role": "unrelated z owner", "dependencies": []}
                )
                cfg["topology"]["retired_tables"].append(
                    {"tables": ["z_retired"], "scope_prefixes": ["services/z"]}
                )
                (repo / "services/z").mkdir(parents=True)
                (repo / "services/z/main.py").write_text("value = 1\n")
                (repo / "services/c/CLAUDE.md").write_text("c boundary updated upstream\n")
                (repo / ".guard/config.json").write_text(json.dumps(cfg, indent=2) + "\n")
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", "unrelated upstream config and boundary changes")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

                _git(repo, "switch", "topic")
                merged_cfg = json.loads(json.dumps(cfg))
                merged_cfg["topology"]["modules"].append(
                    {"path": "services/x", "layer": "service", "role": "x owner", "dependencies": ["services/b"]}
                )
                self._rebase_topic_resolving_config(repo, merged_cfg)

                rebased = collect_review_scope(repo)
                self.assertNotEqual(rebased.patch_digest, first.patch_digest)
                self.assertFalse(
                    _is_same_per_file_branch_patch(
                        repo,
                        old_range=f"{first.merge_base}..{first.head_sha}",
                        new_range=f"{rebased.merge_base}..{rebased.head_sha}",
                        path=".guard/config.json",
                    )
                )
                current_digest = compute_review_contract_digest(
                    load_policy(repo, revision=rebased.head_sha),
                    load_config(repo, revision=rebased.head_sha),
                    repo_root=repo,
                    revision=rebased.head_sha,
                    scope=rebased,
                )
                self.assertEqual(current_digest, prior.contract_digest)

                if verdict == "GO":
                    carried = resolve_or_carry_forward_receipt(repo, rebased, persist=False)
                    self.assertIsNotNone(carried)
                    reused = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
                    self.assertEqual((reused.verdict, reused.mode), ("GO", "carried-forward"))
                    self.assertEqual(len(calls_file.read_text().splitlines()), 1)
                else:
                    (repo / "services/x/main.py").write_text("value = 2\n")
                    _git(repo, "commit", "-am", "fix finding in services/x")
                    second = run_architecture_review(repo, env={**env, "NEXT_VERDICT": "GO"})
                    meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                    self.assertEqual((second.mode, second.verdict, meta["full_review_reason"]), ("incremental", "GO", ""))
                    self.assertEqual(second.session_id, first.session_id)
                    prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    self.assertIn("Incremental files (1): `services/x/main.py`", prompt)
                    self.assertNotIn("`.guard/config.json`", prompt.split("Incremental files", 1)[1].splitlines()[0])

    def test_branch_config_edit_rebase_resumes_on_related_prose_and_restarts_on_structural(self) -> None:
        scenarios = (
            ("neighbour_role_comma_shift", "incremental", ""),
            ("touched_boundary_doc_comma_shift", "incremental", ""),
            ("neighbour_layer", "full", "contract_changed"),
            ("neighbour_dependencies", "full", "contract_changed"),
            ("neighbour_retired", "full", "contract_changed"),
            ("add_downstream", "full", "contract_changed"),
        )
        for scenario, expected_mode, expected_reason in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as td:
                repo, env, _, first = self._init_branch_config_repo(Path(td), first_verdict="GO")
                if scenario == "touched_boundary_doc_comma_shift":
                    # Move services/x onto main first so main can update its boundary_docs.
                    _git(repo, "switch", "main")
                    cfg_main = json.loads((repo / ".guard/config.json").read_text())
                    cfg_main["topology"]["modules"].append(
                        {"path": "services/a", "layer": "service", "role": "a owner", "dependencies": ["services/b"]}
                    )
                    (repo / "services/a").mkdir(parents=True)
                    (repo / "services/a/main.py").write_text("value = 1\n")
                    (repo / ".guard/config.json").write_text(json.dumps(cfg_main, indent=2) + "\n")
                    _git(repo, "add", ".")
                    _git(repo, "commit", "-m", "add services/a on main")
                    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo, "switch", "topic")
                    merged = json.loads(json.dumps(cfg_main))
                    merged["topology"]["modules"].append(
                        {"path": "services/x", "layer": "service", "role": "x owner", "dependencies": ["services/b"]}
                    )
                    self._rebase_topic_resolving_config(repo, merged)
                    (repo / "services/a/main.py").write_text("value = 2\n")
                    _git(repo, "commit", "-am", "touch services/a too")
                    first = run_architecture_review(repo, env=env, force=True)
                elif scenario == "add_downstream":
                    (repo / "services/c/main.py").write_text("value = 2\n")
                    _git(repo, "commit", "-am", "touch services/c")
                    first = run_architecture_review(repo, env=env, force=True)
                elif scenario == "neighbour_dependencies":
                    (repo / "services/b/main.py").write_text("value = 2\n")
                    _git(repo, "commit", "-am", "touch services/b")
                    first = run_architecture_review(repo, env=env, force=True)

                _git(repo, "switch", "main")
                cfg = json.loads((repo / ".guard/config.json").read_text())
                if scenario == "neighbour_role_comma_shift":
                    cfg["topology"]["modules"][0]["role"] = "refined dependency owner"
                    cfg["topology"]["modules"].append(
                        {"path": "services/z", "layer": "service", "role": "z owner", "dependencies": []}
                    )
                    (repo / "services/z").mkdir(parents=True)
                    (repo / "services/z/main.py").write_text("value = 1\n")
                elif scenario == "touched_boundary_doc_comma_shift":
                    (repo / "docs/a-extra.md").write_text("Extra boundary rule for a.\n")
                    next(m for m in cfg["topology"]["modules"] if m["path"] == "services/a")["boundary_docs"] = ["docs/a-extra.md"]
                    cfg["topology"]["modules"].append(
                        {"path": "services/z", "layer": "service", "role": "z owner", "dependencies": []}
                    )
                    (repo / "services/z").mkdir(parents=True)
                    (repo / "services/z/main.py").write_text("value = 1\n")
                elif scenario == "neighbour_layer":
                    cfg["topology"]["layers"]["infra"] = ["infra"]
                    cfg["topology"]["layers"]["core"] = ["core", "infra"]
                    cfg["topology"]["layers"]["service"] = ["core", "service", "infra"]
                    cfg["topology"]["modules"][0]["layer"] = "infra"
                elif scenario == "neighbour_dependencies":
                    cfg["topology"]["modules"][1]["dependencies"] = []
                elif scenario == "neighbour_retired":
                    cfg["topology"]["modules"][1]["dependencies"] = []
                    cfg["topology"]["modules"][0]["retired"] = True
                elif scenario == "add_downstream":
                    cfg["topology"]["modules"].append(
                        {"path": "services/e", "layer": "service", "role": "new caller", "dependencies": ["services/c"]}
                    )
                    (repo / "services/e").mkdir(parents=True)
                    (repo / "services/e/main.py").write_text("value = 1\n")
                (repo / ".guard/config.json").write_text(json.dumps(cfg, indent=2) + "\n")
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", f"upstream {scenario}")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

                _git(repo, "switch", "topic")
                merged_cfg = json.loads(json.dumps(cfg))
                x_deps = [] if scenario == "neighbour_retired" else ["services/b"]
                merged_cfg["topology"]["modules"].append(
                    {"path": "services/x", "layer": "service", "role": "x owner", "dependencies": x_deps}
                )
                self._rebase_topic_resolving_config(repo, merged_cfg)

                rebased = collect_review_scope(repo)
                if scenario == "neighbour_role_comma_shift":
                    self.assertIsNotNone(resolve_or_carry_forward_receipt(repo, rebased, persist=False))
                    carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
                    self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))
                    (repo / "services/x/main.py").write_text("value = 2\n")
                    _git(repo, "commit", "-am", "follow-up code delta in services/x")
                    second = run_architecture_review(repo, env=env)
                    meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                    self.assertEqual((second.mode, meta["full_review_reason"]), ("incremental", ""))
                    self.assertEqual(second.session_id, first.session_id)
                    prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    self.assertIn("Declared module role changes", prompt)
                    self.assertIn("`services/b` (upstream)", prompt)
                    continue

                self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased))
                second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), (expected_mode, expected_reason))
                if expected_mode == "incremental":
                    self.assertEqual(second.session_id, first.session_id)
                    prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    self.assertIn("docs/a-extra.md", prompt)
                    self.assertIn("Extra boundary rule for a.", prompt)

    def test_branch_editing_unrelated_module_or_unowned_rule_fails_closed(self) -> None:
        for mode in ("same_base", "rebased"):
            for mutation in ("unrelated_module", "neighbour_module", "remove_unowned_rule"):
                with self.subTest(mode=mode, mutation=mutation), tempfile.TemporaryDirectory() as td:
                    repo, env, _, first = self._init_branch_config_repo(Path(td), first_verdict="GO")
                    prior = load_review_session(repo)
                    assert prior is not None

                    if mode == "rebased":
                        _git(repo, "switch", "main")
                        (repo / "README.md").write_text("# main advanced\n")
                        _git(repo, "commit", "-am", "advance main")
                        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                        _git(repo, "switch", "topic")
                        _git(repo, "rebase", "main")

                    cfg = json.loads((repo / ".guard/config.json").read_text())
                    if mutation == "unrelated_module":
                        next(m for m in cfg["topology"]["modules"] if m["path"] == "services/c")["role"] = "tampered c"
                    elif mutation == "neighbour_module":
                        next(m for m in cfg["topology"]["modules"] if m["path"] == "services/b")["role"] = "tampered b"
                    else:
                        cfg["topology"]["retired_tables"] = []
                    (repo / ".guard/config.json").write_text(json.dumps(cfg, indent=2) + "\n")
                    _git(repo, "commit", "-am", f"branch {mutation}")

                    scope = collect_review_scope(repo)
                    current_digest = compute_review_contract_digest(
                        load_policy(repo, revision=scope.head_sha),
                        load_config(repo, revision=scope.head_sha),
                        repo_root=repo,
                        revision=scope.head_sha,
                        scope=scope,
                    )
                    self.assertNotEqual(current_digest, prior.contract_digest)
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, scope))

                    second = run_architecture_review(repo, env=env)
                    meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                    self.assertEqual((second.mode, meta["full_review_reason"]), ("full", "contract_changed"))
                    self.assertEqual(meta["contract_change_causes"], [".guard/config.json"])

    def test_policy_rule_scope_slicing_and_upstream_rule_detail_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            _git(repo, "switch", "main")
            (repo / ".guard").mkdir()
            (repo / ".guard/config.json").write_text(json.dumps({
                "review": {"rule_scope_globs": {"tool": ["**/tools/**"]}},
                "topology": {
                    "modules": [
                        {"path": "services/a", "languages": ["Python"], "role": "backend owner"},
                    ]
                },
            }, indent=2) + "\n")
            (repo / "AGENTS.md").write_text(
                "# Root\n\n"
                "<!-- the-guard-policy:start -->\n"
                "```yaml\n"
                "schema: the-guard-policy/v1\n"
                "rules:\n"
                "  - id: guard.single-source-of-truth\n"
                "    severity: block\n"
                "    scope: [backend]\n"
                "    summary: One canonical owner.\n"
                "    details: docs/standards/rules/single-source-of-truth.md\n"
                "    checker: static-plus-review\n"
                "  - id: guard.frontend-only\n"
                "    severity: block\n"
                "    scope: [frontend]\n"
                "    summary: Frontend UI rule.\n"
                "    details: docs/standards/rules/frontend-only.md\n"
                "    checker: review\n"
                "  - id: guard.skill-only\n"
                "    severity: block\n"
                "    scope: [skill]\n"
                "    summary: Skill authoring rule.\n"
                "    details: docs/standards/rules/skill-only.md\n"
                "    checker: review\n"
                "  - id: guard.tool-authoring\n"
                "    severity: block\n"
                "    scope: [tool]\n"
                "    summary: Tool authoring rule.\n"
                "    details: docs/standards/rules/tool-authoring.md\n"
                "    checker: review\n"
                "```\n"
                "<!-- the-guard-policy:end -->\n",
                encoding="utf-8",
            )
            for rid, title, body in (
                ("guard.frontend-only", "Frontend Only", "FRONTEND_RULE_MARKER"),
                ("guard.skill-only", "Skill Only", "SKILL_RULE_MARKER"),
                ("guard.tool-authoring", "Tool Authoring", "TOOL_RULE_MARKER"),
            ):
                slug = rid.removeprefix("guard.")
                (repo / f"docs/standards/rules/{slug}.md").write_text(
                    f"---\nid: {rid}\ntitle: {title}\nmanifest: AGENTS.md#engineering-quality-policy\n---\n\n{body}\n",
                    encoding="utf-8",
                )
            (repo / "services/a").mkdir(parents=True)
            (repo / "services/a/main.py").write_text("value = 1\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "configure scoped policy rules")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "services/a/main.py").write_text("value = 2\n")
            _git(repo, "commit", "-am", "backend only change")

            env, _ = self._make_fake_claude_env(tmp, first_verdict="GO")
            first = run_architecture_review(repo, env=env)
            self.assertEqual((first.mode, first.verdict), ("full", "GO"))
            full_prompt = Path(first.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn("guard.single-source-of-truth", full_prompt)
            self.assertNotIn("FRONTEND_RULE_MARKER", full_prompt)
            self.assertNotIn("SKILL_RULE_MARKER", full_prompt)
            self.assertNotIn("TOOL_RULE_MARKER", full_prompt)
            self.assertIn("guard.tool-authoring", full_prompt.split("## Output contract", 1)[1])
            prior = load_review_session(repo)
            assert prior is not None

            # 1) Upstream edits to out-of-scope rules keep digests unchanged and carry forward GO.
            _git(repo, "switch", "main")
            for slug in ("frontend-only", "skill-only", "tool-authoring"):
                p = repo / f"docs/standards/rules/{slug}.md"
                p.write_text(p.read_text() + "\nUpdated upstream.\n")
            _git(repo, "commit", "-am", "update out-of-scope rules upstream")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            rebased = collect_review_scope(repo)
            cfg = load_config(repo, revision=rebased.head_sha)
            pol = load_policy(repo, revision=rebased.head_sha, config=cfg)
            self.assertEqual(
                compute_review_contract_digest(pol, cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased),
                prior.contract_digest,
            )
            self.assertEqual(
                session.compute_session_contract_digest(pol, cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased),
                prior.session_contract_digest,
            )
            self.assertEqual(
                contract_change_causes(repo, rebased, first.head_sha, cfg, pol),
                ("contract_version_or_legacy",),
            )
            carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))

            # 2) Upstream small edit to applicable rule detail resumes incremental with ## Updated Policy Rules.
            _git(repo, "switch", "main")
            ssot = repo / "docs/standards/rules/single-source-of-truth.md"
            ssot.write_text(ssot.read_text() + "\nClarify canonical writer invariant.\n")
            _git(repo, "commit", "-am", "small upstream edit to applicable rule")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, collect_review_scope(repo)))
            refreshed = run_architecture_review(repo, env=env)
            meta = json.loads(Path(refreshed.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((refreshed.mode, meta["full_review_reason"]), ("incremental", ""))
            self.assertEqual(refreshed.session_id, first.session_id)
            inc_prompt = Path(refreshed.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn("## Updated Policy Rules", inc_prompt)
            self.assertIn("+Clarify canonical writer invariant.", inc_prompt)
            self.assertIn("Rebased branch patch unchanged", inc_prompt)

            # 3) Upstream >8,000-char diff on applicable rule fails closed to full with contract_change_causes.
            _git(repo, "switch", "main")
            ssot.write_text(ssot.read_text() + ("Expanded normative requirement line.\n" * 300))
            _git(repo, "commit", "-am", "large upstream edit to applicable rule")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            large_fallback = run_architecture_review(repo, env=env)
            meta = json.loads(Path(large_fallback.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((large_fallback.mode, meta["full_review_reason"]), ("full", "contract_changed"))
            self.assertEqual(meta["contract_change_causes"], ["docs/standards/rules/single-source-of-truth.md"])

            # 4) Budget overflow on small upstream rule diff also fails closed to full with contract_change_causes.
            _git(repo, "switch", "main")
            ssot.write_text(ssot.read_text() + "\nAnother short clause.\n")
            _git(repo, "commit", "-am", "short upstream edit for budget test")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            with mock.patch("the_guard.review.prompt.MAX_SNAPSHOT_DOCS_TOTAL_BYTES", 220):
                budget_fallback = run_architecture_review(repo, env=env)
            meta = json.loads(Path(budget_fallback.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((budget_fallback.mode, meta["full_review_reason"]), ("full", "contract_changed"))
            self.assertEqual(meta["contract_change_causes"], ["docs/standards/rules/single-source-of-truth.md"])

            # 5) Branch starts touching a newly matched scope (.tsx) -> session_contract_digest changes -> full.
            saved_topic_head = _git(repo, "rev-parse", "HEAD")
            (repo / "services/a/view.tsx").write_text("export const View = () => <div />;\n")
            _git(repo, "add", "services/a/view.tsx")
            _git(repo, "commit", "-m", "touch frontend scope")
            tsx_res = run_architecture_review(repo, env=env)
            meta = json.loads(Path(tsx_res.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((tsx_res.mode, meta["full_review_reason"]), ("full", "contract_changed"))
            self.assertEqual(meta["contract_change_causes"], ["services/a/view.tsx"])
            self.assertEqual(meta["contract_change_details"], ["applicable_rules_changed:guard.frontend-only"])
            self.assertIn("FRONTEND_RULE_MARKER", Path(tsx_res.log_path.replace(".events.jsonl", ".prompt.md")).read_text())

            # 5b) Adding TypeScript to touched module languages activates frontend-only via .guard/config.json (not module dir).
            _git(repo, "reset", "--hard", saved_topic_head)
            run_architecture_review(repo, env=env, force=True)
            cfg_data = json.loads((repo / ".guard/config.json").read_text(encoding="utf-8"))
            cfg_data["topology"]["modules"][0]["languages"] = ["Python", "TypeScript"]
            (repo / ".guard/config.json").write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "declare TypeScript language on touched module")
            lang_plan = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((lang_plan.mode, lang_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(lang_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(lang_plan.contract_change_details, ("applicable_rules_changed:guard.frontend-only",))

            # 5c) Unrelated rule_scope_globs edit does not suppress actual file trigger (services/a/view.tsx).
            _git(repo, "reset", "--hard", saved_topic_head)
            run_architecture_review(repo, env=env, force=True)
            cfg_data = json.loads((repo / ".guard/config.json").read_text(encoding="utf-8"))
            cfg_data["review"]["rule_scope_globs"]["tool"] = ["**/scripts/**"]
            (repo / ".guard/config.json").write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
            (repo / "services/a/view.tsx").write_text("export const View = () => <div />;\n", encoding="utf-8")
            _git(repo, "add", ".guard/config.json", "services/a/view.tsx")
            _git(repo, "commit", "-m", "unrelated tool glob change plus frontend file")
            mixed_plan = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((mixed_plan.mode, mixed_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(mixed_plan.contract_change_causes, ("services/a/view.tsx",))
            self.assertEqual(mixed_plan.contract_change_details, ("applicable_rules_changed:guard.frontend-only",))

            # 6) Branch-authored applicable rule edit & upstream AGENTS.md metadata edit both fail closed.
            _git(repo, "reset", "--hard", saved_topic_head)
            run_architecture_review(repo, env=env, force=True)
            ssot.write_text(ssot.read_text() + "\nBranch-authored policy edit.\n")
            _git(repo, "commit", "-am", "branch edits applicable rule")
            branch_rule_res = run_architecture_review(repo, env=env)
            meta = json.loads(Path(branch_rule_res.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((branch_rule_res.mode, meta["full_review_reason"]), ("full", "contract_changed"))

            _git(repo, "reset", "--hard", saved_topic_head)
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            agents = repo / "AGENTS.md"
            agents.write_text(agents.read_text().replace("One canonical owner.", "One canonical owner strictly."))
            _git(repo, "commit", "-am", "upstream AGENTS.md rule metadata edit")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            meta_edit_res = run_architecture_review(repo, env=env)
            meta = json.loads(Path(meta_edit_res.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((meta_edit_res.mode, meta["full_review_reason"]), ("full", "contract_changed"))
            self.assertEqual(meta["contract_change_causes"], ["AGENTS.md"])

    def test_go_branch_rebase_with_conflict_resolution_resumes_incremental_with_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, env, _, _ = self._init_branch_config_repo(tmp, first_verdict="GO")
            _git(repo, "switch", "main")
            (repo / "migrations").mkdir(exist_ok=True)
            (repo / "migrations/929_init.sql").write_text("CREATE TABLE items (id INT);\n")
            (repo / "services/b/enums.py").write_text("STATUSES = [\n    'open',\n]\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "baseline migration and enum")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "migrations/930_add_col.sql").write_text("ALTER TABLE items ADD COLUMN x INT;\n")
            (repo / "services/b/enums.py").write_text("STATUSES = [\n    'open',\n    'branch_status',\n]\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "branch migration and enum")
            first = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((first.mode, first.verdict), ("full", "GO"))

            # Main lands a conflicting migration number, enum entry, and unrelated config role edit.
            _git(repo, "switch", "main")
            (repo / "migrations/930_other.sql").write_text("CREATE TABLE other (id INT);\n")
            (repo / "services/b/enums.py").write_text("STATUSES = [\n    'open',\n    'main_status',\n]\n")
            cfg = json.loads((repo / ".guard/config.json").read_text())
            next(m for m in cfg["topology"]["modules"] if m["path"] == "services/c")["role"] = "unrelated updated"
            (repo / ".guard/config.json").write_text(json.dumps(cfg, indent=2) + "\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "main lands 930 migration, enum entry, and unrelated role edit")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            # Rebase topic onto main and resolve conflicts: rename 930->932, merge enum, keep services/x unchanged.
            _git(repo, "switch", "topic")
            proc = subprocess.run(["git", "rebase", "main"], cwd=repo, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                (repo / "services/b/enums.py").write_text(
                    "STATUSES = [\n    'open',\n    'main_status',\n    'branch_status',\n]\n"
                )
                merged_cfg = json.loads(json.dumps(cfg))
                merged_cfg["topology"]["modules"].append(
                    {"path": "services/x", "layer": "service", "role": "x owner", "dependencies": ["services/b"]}
                )
                (repo / ".guard/config.json").write_text(json.dumps(merged_cfg, indent=2) + "\n")
                _git(repo, "add", "services/b/enums.py", ".guard/config.json")
                subprocess.run(
                    ["git", "rebase", "--continue"],
                    cwd=repo,
                    env={**os.environ, "GIT_EDITOR": "true"},
                    check=True,
                    capture_output=True,
                    text=True,
                )
            _git(repo, "mv", "migrations/930_add_col.sql", "migrations/932_add_col.sql")
            _git(repo, "commit", "-m", "renumber migration 930 to 932 after rebase")

            rebased = collect_review_scope(repo)
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased))
            second = run_architecture_review(repo, env=env)
            meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((second.mode, second.verdict, meta["full_review_reason"]), ("incremental", "GO", ""))
            self.assertEqual(second.session_id, first.session_id)

            prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn("## Prior-GO Scope Guardrail", prompt)
            self.assertIn("## High-Signal Blocking & Anti-Escalation", prompt)
            self.assertIn("Anti-Escalation:", prompt)
            inc_section = prompt.split("## Verified incremental scope", 1)[1].split("\n## ", 1)[0]
            self.assertIn("migrations/932_add_col.sql", inc_section)
            self.assertIn("services/b/enums.py", inc_section)
            self.assertNotIn("services/x/main.py", inc_section)
            self.assertNotIn(".guard/config.json", inc_section)

    def test_go_receipt_reused_when_session_contract_digest_changes_on_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, calls_file, first = self._init_branch_config_repo(Path(td), first_verdict="GO")
            prior = load_review_session(repo)
            assert prior is not None
            save_review_session(repo, replace(prior, session_contract_digest="legacy-digest-format"))

            with redirect_stderr(StringIO()) as stderr:
                reused = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((reused.verdict, reused.provider), ("GO", "reused:claude"))
            self.assertEqual(reused.patch_digest, first.patch_digest)
            self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(len(calls_file.read_text().splitlines()), 1)

    def test_applicable_policy_rules_matches_globs_builtins_and_fail_closed_tags(self) -> None:
        rules = (
            Rule("guard.backend", "block", ("backend",), "b", "docs/r/b.md", "review", "b"),
            Rule("guard.frontend", "block", ("frontend",), "f", "docs/r/f.md", "review", "f"),
            Rule("guard.skill", "block", ("skill",), "s", "docs/r/s.md", "review", "s"),
            Rule("guard.tool", "block", ("tool",), "t", "docs/r/t.md", "review", "t"),
            Rule("guard.custom", "block", ("custom_unknown",), "c", "docs/r/c.md", "review", "c"),
        )
        policy = Policy("the-guard-policy/v1", rules)
        config = GuardConfig(
            review={"rule_scope_globs": {"tool": ["**/tools/**", "apps/**"]}},
            topology={"modules": [{"path": "ios_app", "languages": ["Swift"]}]},
        )

        def ids_for(files: tuple[str, ...], touched: set[str] | None = None) -> tuple[str, ...]:
            scope = ReviewScope(
                base_ref="main", merge_base="a" * 40, head_sha="b" * 40,
                changed_files=files, reviewable_files=files,
                submodule_changes=(), patch_digest="p",
            )
            return tuple(
                r.id for r in session.applicable_policy_rules(policy, scope, config, touched or set())
            )

        # Pure backend Python excludes frontend, skill, tool; keeps backend and unknown custom fail-closed.
        self.assertEqual(ids_for(("services/billing/main.py",)), ("guard.backend", "guard.custom"))
        # **/tools/** matches root tools/ and nested services/agent/tools/.
        self.assertIn("guard.tool", ids_for(("tools/run.py",)))
        self.assertIn("guard.tool", ids_for(("services/agent/tools/search.py",)))
        # apps/** matches touched module path "apps".
        self.assertIn("guard.tool", ids_for(("services/other/main.py",), touched={"apps"}))
        # Built-in frontend matches extension, path part, or declared module language.
        self.assertIn("guard.frontend", ids_for(("services/x/view.tsx",)))
        self.assertIn("guard.frontend", ids_for(("web/config.py",)))
        self.assertIn("guard.frontend", ids_for(("ios_app/data.py",), touched={"ios_app"}))
        # Built-in skill matches prefix, marker, or SKILL.md basename.
        self.assertIn("guard.skill", ids_for(("skills/my-skill/run.py",)))
        self.assertIn("guard.skill", ids_for(("packages/foo/SKILL.md",)))
        # Editing a rule's own details file makes that rule applicable.
        self.assertIn("guard.frontend", ids_for(("docs/r/f.md",)))
        # Editing manifest_file fails closed to all rules.
        self.assertEqual(ids_for(("AGENTS.md",)), tuple(r.id for r in rules))

    def test_v3_scoped_contract_carry_forward_and_invalidation_invariants(self) -> None:
        self.assertEqual(session.REVIEW_CONTRACT_VERSION, "v3")
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td), with_downstream=True)
            _git(repo, "switch", "main")
            (repo / "ARCHITECTURE.md").write_text("# Global Architecture Index\n", encoding="utf-8")
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "add global architecture index")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            first = run_architecture_review(repo, env=env, force=True)
            old_receipt = load_valid_receipt(repo, first.patch_digest)
            assert old_receipt is not None
            self.assertEqual(old_receipt["review_contract_version"], "v3")
            old_digest = old_receipt["contract_digest"]

            # 1) Concurrent upstream edits to untouched ARCHITECTURE.md and neighbour role prose
            # keep scoped_contract_document_paths, digest, and contract_change_causes aligned
            # and carry forward the GO receipt across rebase.
            _git(repo, "switch", "main")
            (repo / "ARCHITECTURE.md").write_text("# Global Architecture Index\n- new unrelated service\n", encoding="utf-8")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text())
            next(m for m in cfg["topology"]["modules"] if m["path"] == "services/b")["role"] = "refined upstream prose"
            next(m for m in cfg["topology"]["modules"] if m["path"] == "services/c")["role"] = "refined downstream prose"
            cfg_path.write_text(json.dumps(cfg))
            _git(repo, "commit", "-am", "upstream architecture index and neighbour role prose")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            rebased = collect_review_scope(repo)
            rebased_cfg = load_config(repo, revision=rebased.head_sha)
            rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
            scoped_docs = session.scoped_contract_document_paths(rebased_cfg, rebased, {"services/a"})
            self.assertIn("AGENTS.md", scoped_docs)
            self.assertIn("services/a/CLAUDE.md", scoped_docs)
            self.assertNotIn("ARCHITECTURE.md", scoped_docs)
            self.assertNotIn(
                "ARCHITECTURE.md",
                contract_change_causes(repo, rebased, first.head_sha, rebased_cfg, rebased_pol),
            )
            self.assertEqual(
                compute_review_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                ),
                old_digest,
            )
            carried = resolve_or_carry_forward_receipt(repo, rebased, persist=False)
            self.assertIsNotNone(carried)

            # 2) Branch-modified ARCHITECTURE.md enters scoped_contract_document_paths,
            # invalidates the prior receipt, and is reported by contract_change_causes.
            branch_head = _git(repo, "rev-parse", "HEAD")
            (repo / "ARCHITECTURE.md").write_text("# Global Architecture Index\n- branch change\n", encoding="utf-8")
            _git(repo, "commit", "-am", "branch edits ARCHITECTURE.md")
            branch_arch_scope = collect_review_scope(repo)
            branch_arch_cfg = load_config(repo, revision=branch_arch_scope.head_sha)
            branch_arch_pol = load_policy(repo, revision=branch_arch_scope.head_sha, config=branch_arch_cfg)
            self.assertIn(
                "ARCHITECTURE.md",
                session.scoped_contract_document_paths(branch_arch_cfg, branch_arch_scope, {"services/a"}),
            )
            self.assertEqual(
                contract_change_causes(repo, branch_arch_scope, rebased.head_sha, branch_arch_cfg, branch_arch_pol),
                ("ARCHITECTURE.md",),
            )
            self.assertIn(
                "ARCHITECTURE.md",
                contract_change_causes(repo, branch_arch_scope, first.head_sha, branch_arch_cfg, branch_arch_pol),
            )
            self.assertNotEqual(
                compute_review_contract_digest(
                    branch_arch_pol, branch_arch_cfg, repo_root=repo,
                    revision=branch_arch_scope.head_sha, scope=branch_arch_scope,
                ),
                old_digest,
            )
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, branch_arch_scope))

            # 3) Safety invariants: policy rule body, touched boundary/role, and neighbour structural changes
            # must 100% invalidate the carried receipt.
            _git(repo, "reset", "--hard", branch_head)
            base_main = _git(repo, "rev-parse", "main")
            for invariant in (
                "rule_body",
                "touched_boundary",
                "touched_role",
                "neighbour_layer",
                "neighbour_dependencies",
                "neighbour_retired",
            ):
                with self.subTest(invariant=invariant):
                    _git(repo, "switch", "main")
                    _git(repo, "reset", "--hard", base_main)
                    if invariant == "rule_body":
                        rule = repo / "docs/standards/rules/single-source-of-truth.md"
                        rule.write_text(rule.read_text() + "\nStrict invariant.\n")
                    elif invariant == "touched_boundary":
                        (repo / "docs/a-owner.md").write_text("tightened a boundary\n")
                    else:
                        c = json.loads(cfg_path.read_text())
                        if invariant == "touched_role":
                            next(m for m in c["topology"]["modules"] if m["path"] == "services/a")["role"] = "new a role"
                        elif invariant == "neighbour_layer":
                            next(m for m in c["topology"]["modules"] if m["path"] == "services/b")["layer"] = "service"
                        elif invariant == "neighbour_dependencies":
                            next(m for m in c["topology"]["modules"] if m["path"] == "services/b")["dependencies"] = ["services/a"]
                        elif invariant == "neighbour_retired":
                            mod_c = next(m for m in c["topology"]["modules"] if m["path"] == "services/c")
                            mod_c["dependencies"] = []
                            mod_c["retired"] = True
                        cfg_path.write_text(json.dumps(c))
                    _git(repo, "commit", "-am", f"upstream {invariant}")
                    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo, "switch", "topic")
                    _git(repo, "reset", "--hard", branch_head)
                    _git(repo, "rebase", "main")
                    inv_scope = collect_review_scope(repo)
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, inv_scope, persist=False))

            # 4) Deferred prompt context delivery: both with and without an intervening carry-forward,
            # the next provider invocation emits changed ARCHITECTURE.md and neighbour role context,
            # and a subsequent round on the same merge base does not re-emit already-delivered context.
            for with_carry_forward in (False, True):
                with self.subTest(with_carry_forward=with_carry_forward), tempfile.TemporaryDirectory() as td2:
                    repo2, env2, _ = self._start_module_review(Path(td2), with_downstream=True)
                    _git(repo2, "switch", "main")
                    (repo2 / "ARCHITECTURE.md").write_text("# Index\n- core\n", encoding="utf-8")
                    _git(repo2, "add", "ARCHITECTURE.md")
                    _git(repo2, "commit", "-m", "add architecture index")
                    _git(repo2, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo2, "switch", "topic")
                    _git(repo2, "rebase", "main")
                    round1 = run_architecture_review(repo2, env=env2, force=True)

                    _git(repo2, "switch", "main")
                    (repo2 / "ARCHITECTURE.md").write_text("# Index\n- core\n- payments\n", encoding="utf-8")
                    cfg2_path = repo2 / ".guard/config.json"
                    cfg2 = json.loads(cfg2_path.read_text())
                    next(m for m in cfg2["topology"]["modules"] if m["path"] == "services/b")["role"] = "upstream v2 role"
                    cfg2_path.write_text(json.dumps(cfg2))
                    _git(repo2, "commit", "-am", "upstream blueprint and neighbour role update")
                    _git(repo2, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo2, "switch", "topic")
                    _git(repo2, "rebase", "main")

                    if with_carry_forward:
                        carried2 = run_architecture_review(repo2, env={**env2, "FAIL_IF_INVOKED": "1"})
                        self.assertEqual((carried2.verdict, carried2.mode), ("GO", "carried-forward"))
                        saved2 = load_review_session(repo2)
                        assert saved2 is not None
                        self.assertEqual(saved2.last_head_sha, carried2.head_sha)
                        self.assertEqual(saved2.context_head_sha, round1.head_sha)
                        self.assertEqual(saved2.context_merge_base, round1.merge_base)

                    (repo2 / "services/a/main.py").write_text("value = 3\n")
                    _git(repo2, "commit", "-am", "round 2 edit in services/a")
                    round2 = run_architecture_review(repo2, env=env2)
                    self.assertEqual((round2.verdict, round2.mode, round2.session_id), ("GO", "incremental", round1.session_id))
                    round2_prompt = Path(round2.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    self.assertIn("### Architecture blueprint diff outside the verified branch delta: `ARCHITECTURE.md`", round2_prompt)
                    self.assertIn("+- payments", round2_prompt)
                    self.assertIn("Declared module role changes", round2_prompt)
                    self.assertIn('`services/b` (upstream): "dependency owner" -> "upstream v2 role"', round2_prompt)

                    (repo2 / "services/a/main.py").write_text("value = 4\n")
                    _git(repo2, "commit", "-am", "round 3 edit on same merge base")
                    round3 = run_architecture_review(repo2, env=env2)
                    self.assertEqual((round3.verdict, round3.mode, round3.session_id), ("GO", "incremental", round1.session_id))
                    round3_prompt = Path(round3.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    self.assertNotIn("## Updated Module Scope & Boundary Context", round3_prompt)

            # 5) Carry-forward followed by a branch edit to a distant section of the SAME blueprint
            # (both regular file and symlink target) still emits the deferred A->B upstream diff
            # alongside the verified B->C branch diff.
            for symlinked in (False, True):
                with self.subTest(same_blueprint_after_carry_forward_symlinked=symlinked), tempfile.TemporaryDirectory() as td3:
                    repo3, env3, _ = self._start_module_review(Path(td3))
                    filler = "\n".join(f"section {i}" for i in range(25))
                    initial_body = f"header v1\n{filler}\nfooter v1\n"
                    upstream_body = f"header upstream change\n{filler}\nfooter v1\n"
                    branch_body = f"header upstream change\n{filler}\nfooter branch edit\n"
                    _git(repo3, "switch", "main")
                    if symlinked:
                        target_file = repo3 / "docs/arch-source.md"
                        target_file.write_text(initial_body, encoding="utf-8")
                        (repo3 / "ARCHITECTURE.md").symlink_to("docs/arch-source.md")
                        _git(repo3, "add", "docs/arch-source.md", "ARCHITECTURE.md")
                    else:
                        target_file = repo3 / "ARCHITECTURE.md"
                        target_file.write_text(initial_body, encoding="utf-8")
                        _git(repo3, "add", "ARCHITECTURE.md")
                    _git(repo3, "commit", "-m", "add architecture blueprint")
                    _git(repo3, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo3, "switch", "topic")
                    _git(repo3, "rebase", "main")
                    r1 = run_architecture_review(repo3, env=env3, force=True)

                    _git(repo3, "switch", "main")
                    target_file.write_text(upstream_body, encoding="utf-8")
                    _git(repo3, "commit", "-am", "upstream header change in blueprint")
                    _git(repo3, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo3, "switch", "topic")
                    _git(repo3, "rebase", "main")
                    carried3 = run_architecture_review(repo3, env={**env3, "FAIL_IF_INVOKED": "1"})
                    self.assertEqual((carried3.verdict, carried3.mode), ("GO", "carried-forward"))

                    target_file.write_text(branch_body, encoding="utf-8")
                    _git(repo3, "commit", "-am", "branch edits distant footer of same blueprint")
                    r2 = run_architecture_review(repo3, env=env3)
                    self.assertEqual((r2.verdict, r2.mode, r2.session_id), ("GO", "incremental", r1.session_id))
                    r2_prompt = Path(r2.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
                    self.assertIn("### Architecture blueprint diff outside the verified branch delta: `ARCHITECTURE.md`", r2_prompt)
                    self.assertIn("-header v1\n+header upstream change", r2_prompt)
                    self.assertIn("-footer v1\n+footer branch edit", r2_prompt)
                    self.assertNotIn("Changed architecture blueprint `ARCHITECTURE.md`. See the verified incremental scope.", r2_prompt)

    def test_symlinked_boundary_changed_docs_emits_single_diff_in_incremental_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "services/a/AGENTS.md").symlink_to("CLAUDE.md")
            _git(repo, "add", "services/a/AGENTS.md")
            _git(repo, "commit", "-m", "symlink AGENTS.md to CLAUDE.md in services/a")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            first = run_architecture_review(repo, env=env, force=True)
            self.assertEqual(first.verdict, "GO")

            # Upstream edits CLAUDE.md (which both services/a/AGENTS.md and services/a/CLAUDE.md resolve to).
            _git(repo, "switch", "main")
            (repo / "services/a/CLAUDE.md").write_text("a updated via symlink target\n", encoding="utf-8")
            _git(repo, "commit", "-am", "upstream edit to services/a/CLAUDE.md")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            second = run_architecture_review(repo, env=env)
            self.assertEqual((second.verdict, second.mode, second.session_id), ("GO", "incremental", first.session_id))
            prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text(encoding="utf-8")
            self.assertEqual(prompt.count("Boundary diff outside the verified branch delta:"), 1)
            self.assertEqual(prompt.count("+a updated via symlink target"), 1)

    def test_session_lookup_and_receipt_reuse_across_detached_head_rename_and_stale_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            fake_bin = Path(env["HOME"]) / ".local/bin"
            _write_exec(
                fake_bin / "claude",
                "#!/usr/bin/env python3\n"
                "import json, os, subprocess, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('2.0.0')\n"
                "    raise SystemExit(0)\n"
                "if os.environ.get('FAIL_IF_INVOKED') == '1':\n"
                "    raise SystemExit('provider must not be invoked')\n"
                "sys.stdin.read()\n"
                "if '--resume' in sys.argv:\n"
                "    sid = sys.argv[sys.argv.index('--resume') + 1]\n"
                "elif '--session-id' in sys.argv:\n"
                "    sid = sys.argv[sys.argv.index('--session-id') + 1]\n"
                "else:\n"
                "    sid = 'fresh-session'\n"
                "verdict = os.environ.get('FAKE_VERDICT', 'GO')\n"
                "findings = [] if verdict == 'GO' else [{\n"
                "    'rule_id': 'guard.single-source-of-truth', 'file': 'services/a/main.py', 'line': 1,\n"
                "    'issue': 'needs justification', 'required_fix': 'justify or simplify',\n"
                "    'finding_origin': 'initial_full_scope',\n"
                "}]\n"
                "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': sid}))\n"
                "print(json.dumps({'type': 'result', 'result': {'structured_output': {\n"
                "    'reviewed_head_sha': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),\n"
                "    'verdict': verdict, 'summary': f'review {verdict}', 'blocking_findings': findings,\n"
                "}}}))\n",
            )
            # Round 1: NO-GO on topic branch modifying services/a/main.py (new commit so no prior GO receipt).
            (repo / "services/a/main.py").write_text("value = 3\n", encoding="utf-8")
            _git(repo, "commit", "-am", "round 1 nogo change")
            r1 = run_architecture_review(repo, env={**env, "FAKE_VERDICT": "NO-GO"}, force=True)
            self.assertEqual((r1.verdict, r1.mode), ("NO-GO", "full"))
            self.assertTrue(r1.session_id)

            # 1) Renamed branch with identical patch_digest matches prior session for rebuttal.
            _git(repo, "branch", "-m", "topic", "topic-renamed")
            rebuttal = run_architecture_review(
                repo, env=env, reviewer_note="services/a/main.py:1 satisfies contract"
            )
            self.assertEqual((rebuttal.verdict, rebuttal.mode, rebuttal.session_id), ("GO", "incremental", r1.session_id))

            # 2) Detached HEAD on same patch_digest reuses GO receipt without invoking provider.
            _git(repo, "checkout", "--detach", "HEAD")
            reused = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual(reused.verdict, "GO")
            self.assertTrue(reused.provider.startswith("reused:"))

            # 3) Detached HEAD in same worktree with overlapping edit resumes incrementally.
            (repo / "services/a/main.py").write_text("value = 99\n", encoding="utf-8")
            _git(repo, "commit", "-am", "detached head follow-up edit")
            detached_inc = run_architecture_review(repo, env=env)
            self.assertEqual(
                (detached_inc.verdict, detached_inc.mode, detached_inc.session_id),
                ("GO", "incremental", r1.session_id),
            )

            # 4) Detached HEAD on an UNRELATED branch in the same worktree is NOT mis-matched.
            _git(repo, "checkout", "--detach", "main")
            (repo / "services/c/main.py").write_text("value = 42\n", encoding="utf-8")
            _git(repo, "commit", "-am", "unrelated branch edit on detached head")
            unrelated = run_architecture_review(repo, env=env)
            self.assertEqual(unrelated.mode, "full")
            self.assertNotEqual(unrelated.session_id, r1.session_id)

            # 5) Stale old branch session contract_digest does NOT block valid GO receipt reuse.
            _git(repo, "switch", "topic-renamed")
            stored = load_review_session(repo, "topic-renamed")
            assert stored is not None
            save_review_session(
                repo,
                replace(stored, contract_digest="stale-old-contract-digest"),
            )
            reused_despite_stale = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual(reused_despite_stale.verdict, "GO")
            self.assertTrue(reused_despite_stale.provider.startswith("reused:"))

    def test_unrelated_upstream_review_selectors_preserve_digests_receipt_and_warm_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, first = self._start_module_review(Path(td), with_downstream=True)
            prior = load_review_session(repo)
            assert prior is not None

            _git(repo, "switch", "main")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"] = {
                "integration_mode": "github-pr",
                "github_publish_mode": "check-run",
                "extra_reviewable_paths": ["scripts/check-model-ssot.py"],
                "reviewable_prefixes": ["ops/"],
                "blueprint_globs": ["docs/plans/*.md"],
                "operational_ledgers": ["CHANGELOG.md", "docs/LEDGER.md"],
                "rule_scope_globs": {"ops": ["ops/**"]},
            }
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "upstream adds unrelated review selectors")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            rebased = collect_review_scope(repo)
            rebased_cfg = load_config(repo, revision=rebased.head_sha)
            rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
            self.assertEqual(
                compute_review_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                ),
                prior.contract_digest,
            )
            self.assertEqual(
                session.compute_session_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                ),
                prior.session_contract_digest,
            )
            carried = resolve_or_carry_forward_receipt(repo, rebased, persist=False)
            self.assertIsNotNone(carried)
            reused = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((reused.verdict, reused.mode), ("GO", "carried-forward"))

            (repo / "services/a/helper.py").write_text("helper = 1\n", encoding="utf-8")
            _git(repo, "add", "services/a/helper.py")
            _git(repo, "commit", "-m", "follow-up edit in services/a")
            second = run_architecture_review(repo, env=env)
            meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((second.verdict, second.mode, meta["full_review_reason"]), ("GO", "incremental", ""))
            self.assertEqual(second.session_id, first.session_id)

    def test_upstream_review_selector_newly_covering_branch_file_forces_full_review(self) -> None:
        for variant in (
            "extra_reviewable_paths",
            "blueprint_globs",
            "referenced_blueprint",
            "symlink_blueprint",
        ):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td))
                cfg_path = repo / ".guard/config.json"
                if variant == "blueprint_globs":
                    _git(repo, "switch", "main")
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    cfg["review"] = {"extra_reviewable_paths": ["docs/spec.md"]}
                    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
                    _git(repo, "commit", "-am", "make docs/spec.md reviewable but not a blueprint")
                    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo, "switch", "topic")
                    _git(repo, "rebase", "main")
                    (repo / "docs/spec.md").write_text("# Spec\nKeep single owner.\n", encoding="utf-8")
                    _git(repo, "add", "docs/spec.md")
                    _git(repo, "commit", "-m", "add docs/spec.md on branch")
                elif variant == "referenced_blueprint":
                    _git(repo, "switch", "main")
                    (repo / "docs/design.md").write_text("# Design\nSingle writer invariant.\n", encoding="utf-8")
                    _git(repo, "add", "docs/design.md")
                    _git(repo, "commit", "-m", "add existing design doc on main")
                    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo, "switch", "topic")
                    _git(repo, "rebase", "main")
                    (repo / "notes.md").write_text("Follows docs/design.md.\n", encoding="utf-8")
                    _git(repo, "add", "notes.md")
                    _git(repo, "commit", "-m", "add notes referencing unchanged design doc")
                elif variant == "symlink_blueprint":
                    _git(repo, "switch", "main")
                    (repo / "docs/plan-source.txt").write_text("Initial symlinked plan.\n", encoding="utf-8")
                    (repo / "docs/plan.md").symlink_to("plan-source.txt")
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    cfg["review"] = {"extra_reviewable_paths": ["docs/plan-source.txt"]}
                    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
                    _git(repo, "add", "docs/plan-source.txt", "docs/plan.md", ".guard/config.json")
                    _git(repo, "commit", "-m", "add symlinked plan target reviewable without blueprint_globs")
                    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                    _git(repo, "switch", "topic")
                    _git(repo, "rebase", "main")
                    (repo / "docs/plan-source.txt").write_text("Updated symlinked plan.\n", encoding="utf-8")
                    _git(repo, "commit", "-am", "edit symlinked plan target on branch")
                else:
                    (repo / "scripts").mkdir(exist_ok=True)
                    (repo / "scripts/custom.txt").write_text("opaque config\n", encoding="utf-8")
                    _git(repo, "add", "scripts/custom.txt")
                    _git(repo, "commit", "-m", "modify previously non-reviewable file")

                first = run_architecture_review(repo, env=env, force=True)
                self.assertEqual((first.verdict, first.mode), ("GO", "full"))
                prior = load_review_session(repo)
                assert prior is not None
                self.assertEqual(prior.task_blueprint_anchors, {})

                _git(repo, "switch", "main")
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                review_cfg = dict(cfg.get("review", {}))
                if variant == "extra_reviewable_paths":
                    review_cfg["extra_reviewable_paths"] = ["scripts/custom.txt"]
                elif variant == "referenced_blueprint":
                    review_cfg["blueprint_globs"] = ["docs/design.md"]
                elif variant == "symlink_blueprint":
                    review_cfg["blueprint_globs"] = ["docs/plan.md"]
                else:
                    review_cfg["blueprint_globs"] = ["docs/*.md"]
                cfg["review"] = review_cfg
                cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
                _git(repo, "commit", "-am", f"upstream widens {variant} to cover branch file")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                rebased = collect_review_scope(repo)
                rebased_cfg = load_config(repo, revision=rebased.head_sha)
                rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
                self.assertNotEqual(
                    compute_review_contract_digest(
                        rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                    ),
                    prior.contract_digest,
                )
                self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased))
                second = run_architecture_review(repo, env=env)
                meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                self.assertEqual((second.mode, meta["full_review_reason"]), ("full", "contract_changed"))
                self.assertEqual(meta["contract_change_causes"], [".guard/config.json"])
                updated_session = load_review_session(repo)
                assert updated_session is not None
                if variant == "referenced_blueprint":
                    self.assertIn("docs/design.md", updated_session.task_blueprint_anchors)
                    self.assertIn("Single writer invariant.", Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text())
                elif variant == "symlink_blueprint":
                    self.assertIn("docs/plan.md", updated_session.task_blueprint_anchors)
                    self.assertIn("Updated symlinked plan.", Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text())

    def test_upstream_blueprint_globs_over_historical_retained_reference_invalidates_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            cfg_path = repo / ".guard/config.json"
            _git(repo, "switch", "main")
            (repo / "docs/design.md").write_text("# Design\nHistorical single writer invariant.\n", encoding="utf-8")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"] = {"blueprint_globs": ["docs/plans/*.md"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", "docs/design.md", ".guard/config.json")
            _git(repo, "commit", "-m", "configure plans blueprint glob and existing design doc")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "docs/plans").mkdir(parents=True)
            (repo / "docs/plans/feature.md").write_text(
                "# Feature Plan\nMust satisfy docs/design.md.\n", encoding="utf-8"
            )
            _git(repo, "add", "docs/plans/feature.md")
            _git(repo, "commit", "-m", "round 1 plan references docs/design.md")
            round1 = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((round1.verdict, round1.mode), ("GO", "full"))

            # Round 2 removes the mention of docs/design.md while keeping docs/plans/feature.md modified.
            (repo / "docs/plans/feature.md").write_text(
                "# Feature Plan\nRevised without explicit design link.\n", encoding="utf-8"
            )
            _git(repo, "commit", "-am", "round 2 removes explicit link to docs/design.md")
            round2 = run_architecture_review(repo, env=env)
            self.assertEqual((round2.verdict, round2.mode), ("GO", "incremental"))
            prior = load_review_session(repo)
            assert prior is not None
            self.assertIn("docs/plans/feature.md", prior.task_blueprint_anchors)
            self.assertNotIn("docs/design.md", prior.task_blueprint_anchors)

            # Upstream widens blueprint_globs to include docs/design.md, which only appears in Round 1's body.
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["blueprint_globs"] = ["docs/plans/*.md", "docs/design.md"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "upstream enables blueprint discovery for docs/design.md")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            rebased = collect_review_scope(repo)
            rebased_cfg = load_config(repo, revision=rebased.head_sha)
            rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
            self.assertNotEqual(
                compute_review_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                ),
                prior.contract_digest,
            )
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased))
            round3 = run_architecture_review(repo, env=env)
            meta = json.loads(Path(round3.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((round3.mode, meta["full_review_reason"]), ("full", "contract_changed"))
            self.assertEqual(meta["contract_change_causes"], [".guard/config.json"])
            updated = load_review_session(repo)
            assert updated is not None
            self.assertIn("docs/design.md", updated.task_blueprint_anchors)
            self.assertIn(
                "Historical single writer invariant.",
                Path(round3.log_path.replace(".events.jsonl", ".prompt.md")).read_text(),
            )

    def test_exclusive_sql_owners_scoped_vs_global_invalidation(self) -> None:
        for case, table, rule, should_invalidate in (
            (
                "unrelated_scoped",
                "c_ledger",
                {"table": "c_ledger", "owners": ["services/c/main.py"], "scope_prefixes": ["services/c/"]},
                False,
            ),
            (
                "global_unscoped",
                "shared_ledger",
                {"table": "shared_ledger", "owners": ["services/c/main.py"]},
                True,
            ),
            (
                "touched_scoped",
                "a_ledger",
                {"table": "a_ledger", "owners": ["services/b/main.py"], "scope_prefixes": ["services/a/"]},
                True,
            ),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td), with_downstream=True)
                # Put real SQL on an unchanged line 1 on main, and only modify line 2 on topic,
                # proving static enforcement and review contract hashing agree on applicability.
                _git(repo, "switch", "main")
                (repo / "services/a/main.py").write_text(
                    f'EXISTING_SQL = "SELECT * FROM {table}"\nvalue = 1\n',
                    encoding="utf-8",
                )
                _git(repo, "commit", "-am", f"baseline sql referencing {table} in services/a")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

                _git(repo, "switch", "topic")
                _git(repo, "reset", "--hard", "main")
                (repo / "services/a/main.py").write_text(
                    f'EXISTING_SQL = "SELECT * FROM {table}"\nvalue = 2\n',
                    encoding="utf-8",
                )
                _git(repo, "commit", "-am", "touch only line 2 in services/a")
                first = run_architecture_review(repo, env=env, force=True)
                self.assertEqual((first.verdict, first.mode), ("GO", "full"))
                prior = load_review_session(repo)
                assert prior is not None

                _git(repo, "switch", "main")
                cfg_path = repo / ".guard/config.json"
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                cfg["topology"]["exclusive_sql_owners"] = [rule]
                cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
                _git(repo, "commit", "-am", f"upstream adds {case} exclusive_sql_owners")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                rebased = collect_review_scope(repo)
                rebased_cfg = load_config(repo, revision=rebased.head_sha)
                rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
                a_text = (repo / "services/a/main.py").read_text(encoding="utf-8")
                # Deterministic checker (whole-file) agrees exactly with review applicability.
                static_findings = check_configured("services/a/main.py", a_text, None, None, rebased_cfg)
                self.assertEqual(bool(static_findings), should_invalidate)
                # Changed-line static check on line 2 does not catch unchanged line 1 SQL,
                # so review contract invalidation is what protects applicable rules.
                self.assertEqual(
                    check_configured("services/a/main.py", a_text, a_text, {2}, rebased_cfg),
                    [],
                )

                curr_contract = compute_review_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                )
                curr_session = session.compute_session_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                )
                if not should_invalidate:
                    self.assertEqual(curr_contract, prior.contract_digest)
                    self.assertEqual(curr_session, prior.session_contract_digest)
                    carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
                    self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))
                    (repo / "services/a/main.py").write_text(
                        f'EXISTING_SQL = "SELECT * FROM {table}"\nvalue = 3\n',
                        encoding="utf-8",
                    )
                    _git(repo, "commit", "-am", "follow-up edit in services/a")
                    second = run_architecture_review(repo, env=env)
                    self.assertEqual((second.verdict, second.mode, second.session_id), ("GO", "incremental", first.session_id))
                else:
                    self.assertNotEqual(curr_contract, prior.contract_digest)
                    if case == "global_unscoped":
                        self.assertNotEqual(curr_session, prior.session_contract_digest)
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased))
                    second = run_architecture_review(repo, env=env)
                    meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                    self.assertEqual((second.mode, meta["full_review_reason"]), ("full", "contract_changed"))
                    self.assertIn(table, Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text())

    def test_exclusive_sql_owners_no_trailing_slash_prefix_matches_sibling_module_everywhere(self) -> None:
        for prefix, target_mod, target_file, should_invalidate in (
            ("services/a", "services/ab", "services/ab/main.py", True),
            ("services/a/", "services/ab", "services/ab/main.py", False),
            ("services/a????.py", "services/a", "services/a/foo.py", True),
            ("services/a[b-z]???.py", "services/a", "services/a/foo.py", False),
        ):
            with self.subTest(prefix=prefix, target_file=target_file), tempfile.TemporaryDirectory() as td:
                repo, env, _ = self._start_module_review(Path(td), with_downstream=False)
                _git(repo, "switch", "main")
                cfg_path = repo / ".guard/config.json"
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if target_mod == "services/ab":
                    cfg["topology"]["modules"].append({"path": "services/ab", "role": "sibling ab owner"})
                    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
                    (repo / "services/ab").mkdir(parents=True)
                    (repo / "services/ab/CLAUDE.md").write_text("ab owner\n", encoding="utf-8")
                (repo / target_file).write_text(
                    'EXISTING_SQL = "SELECT * FROM ab_ledger"\nvalue = 1\n',
                    encoding="utf-8",
                )
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", f"add {target_file} with unchanged sql on line 1")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

                _git(repo, "switch", "topic")
                _git(repo, "reset", "--hard", "main")
                (repo / target_file).write_text(
                    'EXISTING_SQL = "SELECT * FROM ab_ledger"\nvalue = 2\n',
                    encoding="utf-8",
                )
                _git(repo, "commit", "-am", f"touch only line 2 in {target_file}")
                first = run_architecture_review(repo, env=env, force=True)
                self.assertEqual((first.verdict, first.mode), ("GO", "full"))
                prior = load_review_session(repo)
                assert prior is not None

                _git(repo, "switch", "main")
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                rule = {
                    "table": "ab_ledger",
                    "owners": ["services/a/owner.py"],
                    "scope_prefixes": [prefix],
                }
                cfg["topology"]["exclusive_sql_owners"] = [rule]
                cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
                _git(repo, "commit", "-am", f"upstream adds exclusive_sql_owners with scope_prefixes=[{prefix}]")
                _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

                _git(repo, "switch", "topic")
                _git(repo, "rebase", "main")
                rebased = collect_review_scope(repo)
                rebased_cfg = load_config(repo, revision=rebased.head_sha)
                rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
                file_text = (repo / target_file).read_text(encoding="utf-8")
                self.assertEqual(
                    bool(check_configured(target_file, file_text, None, None, rebased_cfg)),
                    should_invalidate,
                )
                self.assertEqual(
                    check_configured(target_file, file_text, file_text, {2}, rebased_cfg),
                    [],
                )
                self.assertEqual(session.rule_applies_to_modules(rule, {target_mod}), should_invalidate)

                curr_contract = compute_review_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                )
                if should_invalidate:
                    self.assertNotEqual(curr_contract, prior.contract_digest)
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased))
                    second = run_architecture_review(repo, env=env)
                    meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                    self.assertEqual((second.mode, meta["full_review_reason"]), ("full", "contract_changed"))
                    self.assertIn("ab_ledger", Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text())
                else:
                    self.assertEqual(curr_contract, prior.contract_digest)
                    carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
                    self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))

    def test_branch_review_selector_edit_rebase_preserves_delta_equality_and_restarts_on_self_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            cfg_path = repo / ".guard/config.json"
            branch_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            branch_cfg["review"] = {"extra_reviewable_paths": ["scripts/branch-tool.txt"]}
            cfg_path.write_text(json.dumps(branch_cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "branch adds own extra_reviewable_paths")
            first = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((first.verdict, first.mode), ("GO", "full"))
            prior = load_review_session(repo)
            assert prior is not None

            _git(repo, "switch", "main")
            main_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            main_cfg["review"] = {"extra_reviewable_paths": ["scripts/upstream-tool.txt"]}
            cfg_path.write_text(json.dumps(main_cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "upstream adds unrelated extra_reviewable_paths")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            merged_cfg = json.loads(json.dumps(main_cfg))
            merged_cfg["review"]["extra_reviewable_paths"] = [
                "scripts/upstream-tool.txt",
                "scripts/branch-tool.txt",
            ]
            self._rebase_topic_resolving_config(repo, merged_cfg)
            rebased = collect_review_scope(repo)

            self.assertTrue(
                session.branch_config_delta_equal(
                    repo, first.merge_base, first.head_sha, rebased.merge_base, rebased.head_sha
                )
            )
            rebased_cfg = load_config(repo, revision=rebased.head_sha)
            rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
            self.assertEqual(
                compute_review_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                ),
                prior.contract_digest,
            )
            carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))

            (repo / "services/a/main.py").write_text("value = 3\n", encoding="utf-8")
            _git(repo, "commit", "-am", "follow-up code edit after config rebase")
            warm = run_architecture_review(repo, env=env)
            self.assertEqual((warm.verdict, warm.mode, warm.session_id), ("GO", "incremental", first.session_id))
            warm_prompt = Path(warm.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertNotIn("`.guard/config.json`", warm_prompt.split("Incremental files", 1)[1].splitlines()[0])

            # Branch altering its own review selectors in a subsequent commit fails closed to full.
            merged_cfg["review"]["extra_reviewable_paths"].append("scripts/branch-second.txt")
            cfg_path.write_text(json.dumps(merged_cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "branch changes own extra_reviewable_paths")
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, collect_review_scope(repo)))
            restarted = run_architecture_review(repo, env=env)
            meta = json.loads(Path(restarted.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((restarted.mode, meta["full_review_reason"]), ("full", "contract_changed"))

    def test_downstream_neighbour_unrelated_edge_preserves_receipt_and_warm_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td), with_downstream=True)
            _git(repo, "switch", "main")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["layers"] = {"core": ["core"], "service": ["core", "service"], "tool": ["core", "service", "tool"]}
            for mod in cfg["topology"]["modules"]:
                mod["layer"] = "core" if mod["path"] == "services/b" else "service"
            cfg["topology"]["modules"].append(
                {"path": "services/d", "layer": "core", "role": "shared helper", "dependencies": []}
            )
            (repo / "services/d").mkdir(parents=True)
            (repo / "services/d/main.py").write_text("value = 1\n", encoding="utf-8")
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add layers and unrelated services/d")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            first = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((first.verdict, first.mode), ("GO", "full"))
            prior = load_review_session(repo)
            assert prior is not None

            # 1) Downstream neighbour services/c adds dependency on unrelated services/d -> preserved.
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            next(m for m in cfg["topology"]["modules"] if m["path"] == "services/c")["dependencies"] = [
                "services/a",
                "services/d",
            ]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "downstream neighbour adds unrelated edge to services/d")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            rebased = collect_review_scope(repo)
            rebased_cfg = load_config(repo, revision=rebased.head_sha)
            rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
            self.assertEqual(
                compute_review_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                ),
                prior.contract_digest,
            )
            self.assertEqual(
                session.compute_session_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                ),
                prior.session_contract_digest,
            )
            carried = run_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((carried.verdict, carried.mode), ("GO", "carried-forward"))

            (repo / "services/a/main.py").write_text("value = 3\n", encoding="utf-8")
            _git(repo, "commit", "-am", "follow-up edit in services/a")
            warm = run_architecture_review(repo, env=env)
            self.assertEqual((warm.verdict, warm.mode, warm.session_id), ("GO", "incremental", first.session_id))

            # 2) Removing edge pointing to touched, changing neighbour layer, or retiring neighbour invalidates.
            stable_main = _git(repo, "rev-parse", "main")
            stable_topic = _git(repo, "rev-parse", "HEAD")
            stable_session = load_review_session(repo)
            assert stable_session is not None
            for mutation in ("drop_touched_edge", "change_layer", "retire_downstream"):
                with self.subTest(mutation=mutation):
                    save_review_session(repo, stable_session)
                    _git(repo, "switch", "main")
                    _git(repo, "reset", "--hard", stable_main)
                    c = json.loads(cfg_path.read_text(encoding="utf-8"))
                    mod_c = next(m for m in c["topology"]["modules"] if m["path"] == "services/c")
                    if mutation == "drop_touched_edge":
                        mod_c["dependencies"] = ["services/d"]
                    elif mutation == "change_layer":
                        mod_c["layer"] = "tool"
                    elif mutation == "retire_downstream":
                        mod_c["dependencies"] = []
                        mod_c["retired"] = True
                    cfg_path.write_text(json.dumps(c, indent=2) + "\n", encoding="utf-8")
                    _git(repo, "commit", "-am", f"upstream {mutation}")
                    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

                    _git(repo, "switch", "topic")
                    _git(repo, "reset", "--hard", stable_topic)
                    _git(repo, "rebase", "main")
                    inv_scope = collect_review_scope(repo)
                    self.assertIsNone(resolve_or_carry_forward_receipt(repo, inv_scope, persist=False))
                    res = run_architecture_review(repo, env=env)
                    meta = json.loads(Path(res.log_path.replace(".events.jsonl", ".meta.json")).read_text())
                    self.assertEqual((res.mode, meta["full_review_reason"]), ("full", "contract_changed"))

    def test_separated_instruction_and_manifest_file_equivalence(self) -> None:
        manifest_block = (
            "<!-- the-guard-policy:start -->\n"
            "```yaml\n"
            "schema: the-guard-policy/v1\n"
            "rules:\n"
            "  - id: guard.backend-rule\n"
            "    severity: block\n"
            "    scope: [backend]\n"
            "    summary: Backend single owner.\n"
            "    details: docs/standards/rules/backend-rule.md\n"
            "    checker: review\n"
            "  - id: guard.frontend-rule\n"
            "    severity: block\n"
            "    scope: [frontend]\n"
            "    summary: Frontend surface discipline.\n"
            "    details: docs/standards/rules/frontend-rule.md\n"
            "    checker: review\n"
            "  - id: guard.tool-rule\n"
            "    severity: block\n"
            "    scope: [tool]\n"
            "    summary: Tool contract clarity.\n"
            "    details: docs/standards/rules/tool-rule.md\n"
            "    checker: review\n"
            "```\n"
            "<!-- the-guard-policy:end -->\n"
        )
        all_rule_ids = ("guard.backend-rule", "guard.frontend-rule", "guard.tool-rule")

        def write_rule_details(repo: Path, manifest_ref: str) -> None:
            for rule_id, title in (
                ("guard.backend-rule", "Backend Rule"),
                ("guard.frontend-rule", "Frontend Rule"),
                ("guard.tool-rule", "Tool Rule"),
            ):
                slug = rule_id.removeprefix("guard.")
                path = repo / f"docs/standards/rules/{slug}.md"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    f"---\nid: {rule_id}\ntitle: {title}\nmanifest: {manifest_ref}\n---\n\n# {title}\nBody.\n",
                    encoding="utf-8",
                )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.invalid")

            # Start unseparated (manifest_file=CLAUDE.md, instruction_file omitted) to test
            # backward compatibility and unseparated -> separated transition.
            (repo / ".guard").mkdir()
            (repo / ".guard/config.json").write_text(
                json.dumps(
                    {
                        "manifest_file": "CLAUDE.md",
                        "detail_dir": "docs/standards/rules",
                        "detail_manifest_ref": "CLAUDE.md#engineering-quality-policy",
                        "review": {"blueprint_globs": ["docs/**/*.md"]},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (repo / "CLAUDE.md").write_text(
                "# Root Instructions\nUnseparated instructions prose.\n\n" + manifest_block,
                encoding="utf-8",
            )
            (repo / "AGENTS.md").symlink_to("CLAUDE.md")
            write_rule_details(repo, "CLAUDE.md#engineering-quality-policy")
            (repo / "tools").mkdir()
            (repo / "tools/helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "unseparated base")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            # Verify unseparated defaults and prompt rendering.
            unsep_cfg = load_config(repo, revision="HEAD")
            self.assertIsNone(unsep_cfg.instruction_file)
            self.assertEqual(effective_instruction_file(unsep_cfg), "CLAUDE.md")
            self.assertEqual(root_contract_document_paths(unsep_cfg), {"CLAUDE.md"})
            self.assertNotIn("CLAUDE.md", architecture_blueprint_paths(unsep_cfg))

            _git(repo, "switch", "-c", "transition")
            (repo / "tools/helper.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(repo, "commit", "-am", "edit helper before separation")
            env, _ = self._make_fake_claude_env(root)
            prior_run = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((prior_run.verdict, prior_run.mode), ("GO", "full"))
            prior_session = load_review_session(repo)
            assert prior_session is not None
            prior_scope = collect_review_scope(repo)
            prior_policy = load_policy(repo, revision=prior_scope.head_sha, config=unsep_cfg)
            unsep_prompt = build_review_prompt(repo, prior_scope, policy=prior_policy, config=unsep_cfg)
            self.assertIn("## Root architecture & agent instructions: CLAUDE.md", unsep_prompt)
            self.assertNotIn("<!-- the-guard-policy:start -->", unsep_prompt)

            # Transition branch to separated manifest_file + instruction_file.
            (repo / "docs/engineering-quality").mkdir(parents=True, exist_ok=True)
            (repo / "docs/engineering-quality/policy.md").write_text(
                "# Machine Policy\n\n" + manifest_block,
                encoding="utf-8",
            )
            (repo / "CLAUDE.md").write_text(
                "# Root Instructions\nSeparated root instructions prose.\n",
                encoding="utf-8",
            )
            write_rule_details(repo, "docs/engineering-quality/policy.md#engineering-quality-policy")
            (repo / ".guard/config.json").write_text(
                json.dumps(
                    {
                        "manifest_file": "docs/engineering-quality/policy.md",
                        "instruction_file": "CLAUDE.md",
                        "detail_dir": "docs/standards/rules",
                        "detail_manifest_ref": "docs/engineering-quality/policy.md#engineering-quality-policy",
                        "review": {"blueprint_globs": ["docs/**/*.md"]},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "separate manifest_file and instruction_file")

            sep_scope = collect_review_scope(repo)
            sep_cfg = load_config(repo, revision=sep_scope.head_sha)
            sep_policy = load_policy(repo, revision=sep_scope.head_sha, config=sep_cfg)
            self.assertIsNotNone(session.branch_config_delta(unsep_cfg, sep_cfg).root_diff)
            self.assertNotEqual(
                compute_review_contract_digest(
                    sep_policy, sep_cfg, repo_root=repo, revision=sep_scope.head_sha, scope=sep_scope
                ),
                prior_session.contract_digest,
            )
            self.assertNotEqual(
                session.compute_session_contract_digest(
                    sep_policy, sep_cfg, repo_root=repo, revision=sep_scope.head_sha, scope=sep_scope
                ),
                prior_session.session_contract_digest,
            )
            # Direct incremental context delta comparison across unseparated -> separated fails closed
            # cleanly when rule scope expands (guard.frontend-rule now applicable), and runs cleanly
            # with no blueprint drift when prior_session already covered all rules.
            sep_ctx = _snapshot_context(repo, sep_scope, config=sep_cfg)
            with self.assertRaises(_PriorModuleContextUnavailable):
                _render_module_context_delta(
                    sep_ctx, prior_session, None, _DocumentBudget(), sep_cfg, sep_policy
                )
            transition_run = run_architecture_review(repo, env=env)
            transition_meta = json.loads(
                Path(transition_run.log_path.replace(".events.jsonl", ".meta.json")).read_text()
            )
            self.assertEqual(
                (transition_run.mode, transition_meta["full_review_reason"]),
                ("full", "contract_changed"),
            )

            # Also verify _render_module_context_delta succeeds with zero blueprint noise when
            # prior_config was unseparated and already covered all rules (e.g. edited CLAUDE.md).
            _git(repo, "switch", "-c", "transition-same-rules", "main")
            (repo / "CLAUDE.md").write_text(
                "# Root Instructions\nUnseparated instructions v2.\n\n" + manifest_block,
                encoding="utf-8",
            )
            _git(repo, "commit", "-am", "edit CLAUDE.md before separation")
            same_rules_prior_run = run_architecture_review(repo, env=env, force=True)
            self.assertEqual(same_rules_prior_run.verdict, "GO")
            same_rules_prior_session = load_review_session(repo)
            assert same_rules_prior_session is not None
            (repo / "docs/engineering-quality").mkdir(parents=True, exist_ok=True)
            (repo / "docs/engineering-quality/policy.md").write_text(
                "# Machine Policy\n\n" + manifest_block,
                encoding="utf-8",
            )
            (repo / "CLAUDE.md").write_text(
                "# Root Instructions\nSeparated root instructions prose.\n",
                encoding="utf-8",
            )
            write_rule_details(repo, "docs/engineering-quality/policy.md#engineering-quality-policy")
            (repo / ".guard/config.json").write_text(
                json.dumps(
                    {
                        "manifest_file": "docs/engineering-quality/policy.md",
                        "instruction_file": "CLAUDE.md",
                        "detail_dir": "docs/standards/rules",
                        "detail_manifest_ref": "docs/engineering-quality/policy.md#engineering-quality-policy",
                        "review": {"blueprint_globs": ["docs/**/*.md"]},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "separate after CLAUDE.md edit")
            same_rules_scope = collect_review_scope(repo)
            same_rules_cfg = load_config(repo, revision=same_rules_scope.head_sha)
            same_rules_policy = load_policy(
                repo, revision=same_rules_scope.head_sha, config=same_rules_cfg
            )
            same_rules_budget = _DocumentBudget()
            _render_module_context_delta(
                _snapshot_context(repo, same_rules_scope, config=same_rules_cfg),
                same_rules_prior_session,
                None,
                same_rules_budget,
                same_rules_cfg,
                same_rules_policy,
            )
            rendered_delta = "\n".join(same_rules_budget.render())
            self.assertNotIn("docs/engineering-quality/policy.md", rendered_delta)
            self.assertNotIn("CLAUDE.md", rendered_delta)

            # Promote separated configuration to main as the clean separated baseline.
            _git(repo, "switch", "main")
            _git(repo, "merge", "--ff-only", "transition")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            base_sha = _git(repo, "rev-parse", "HEAD")
            base_cfg = load_config(repo, revision=base_sha)
            base_policy = load_policy(repo, revision=base_sha, config=base_cfg)
            self.assertEqual(
                root_contract_document_paths(base_cfg),
                {"docs/engineering-quality/policy.md", "CLAUDE.md"},
            )
            self.assertTrue(
                {"docs/engineering-quality/policy.md", "CLAUDE.md"}
                <= architecture_document_paths(base_cfg)
            )
            self.assertFalse(
                {"docs/engineering-quality/policy.md", "CLAUDE.md"}
                & architecture_blueprint_paths(base_cfg)
            )

            # Baseline helper branch for digest comparison.
            _git(repo, "switch", "-c", "only-tool")
            (repo / "tools/helper.py").write_text("VALUE = 3\n", encoding="utf-8")
            _git(repo, "commit", "-am", "edit tool helper only")
            tool_scope = collect_review_scope(repo)
            tool_rules = session.applicable_policy_rules(
                base_policy, tool_scope, base_cfg, set(), repo_root=repo, revision=tool_scope.head_sha
            )
            # Normal tool/backend edit must NOT expand to unrelated frontend rules.
            self.assertNotIn("guard.frontend-rule", {r.id for r in tool_rules})
            self.assertIn("guard.backend-rule", {r.id for r in tool_rules})
            self.assertIn("guard.tool-rule", {r.id for r in tool_rules})
            base_review_digest = compute_review_contract_digest(
                base_policy, base_cfg, repo_root=repo, revision=base_sha, scope=tool_scope
            )
            base_session_digest = session.compute_session_contract_digest(
                base_policy, base_cfg, repo_root=repo, revision=base_sha, scope=tool_scope
            )

            # 1) Edit only CLAUDE.md: all rules apply (including frontend), both digests change,
            # prompt renders CLAUDE.md as Root instructions and skips policy.md prose duplication.
            _git(repo, "switch", "-c", "only-claude", "main")
            (repo / "CLAUDE.md").write_text(
                "# Root Instructions\nUpdated root instructions prose.\n",
                encoding="utf-8",
            )
            _git(repo, "commit", "-am", "edit CLAUDE.md only")
            claude_scope = collect_review_scope(repo)
            self.assertEqual(claude_scope.reviewable_files, ("CLAUDE.md",))
            claude_rules = session.applicable_policy_rules(
                base_policy, claude_scope, base_cfg, set(), repo_root=repo, revision=claude_scope.head_sha
            )
            self.assertEqual(tuple(r.id for r in claude_rules), all_rule_ids)
            claude_review_digest = compute_review_contract_digest(
                base_policy, base_cfg, repo_root=repo, revision=claude_scope.head_sha, scope=claude_scope
            )
            claude_session_digest = session.compute_session_contract_digest(
                base_policy, base_cfg, repo_root=repo, revision=claude_scope.head_sha, scope=claude_scope
            )
            self.assertNotEqual(claude_review_digest, base_review_digest)
            self.assertNotEqual(claude_session_digest, base_session_digest)
            claude_prompt = build_review_prompt(repo, claude_scope, policy=base_policy, config=base_cfg)
            self.assertIn("## Root architecture & agent instructions: CLAUDE.md", claude_prompt)
            self.assertIn("Updated root instructions prose.", claude_prompt)
            self.assertNotIn("## Architecture blueprint: docs/engineering-quality/policy.md", claude_prompt)
            self.assertNotIn("# Machine Policy", claude_prompt)

            # 2) Edit only AGENTS.md symlink alias (AGENTS.md -> CLAUDE.md): all rules apply.
            agents_alias_scope = ReviewScope(
                base_ref="main",
                merge_base=base_sha,
                head_sha=base_sha,
                changed_files=("AGENTS.md",),
                reviewable_files=("AGENTS.md",),
                submodule_changes=(),
                patch_digest="alias-digest",
            )
            agents_rules = session.applicable_policy_rules(
                base_policy, agents_alias_scope, base_cfg, set(), repo_root=repo, revision=base_sha
            )
            self.assertEqual(tuple(r.id for r in agents_rules), all_rule_ids)

            # Reverse symlink direction (CLAUDE.md -> AGENTS.md, editing AGENTS.md) also fails closed.
            _git(repo, "switch", "-c", "reverse-symlink", "main")
            (repo / "AGENTS.md").unlink()
            (repo / "CLAUDE.md").rename(repo / "AGENTS.md")
            (repo / "CLAUDE.md").symlink_to("AGENTS.md")
            _git(repo, "add", "AGENTS.md", "CLAUDE.md")
            _git(repo, "commit", "-m", "reverse symlink")
            rev_base = _git(repo, "rev-parse", "HEAD")
            (repo / "AGENTS.md").write_text(
                "# Root Instructions\nEdited through AGENTS target.\n",
                encoding="utf-8",
            )
            _git(repo, "commit", "-am", "edit AGENTS.md target")
            rev_scope = collect_review_scope(repo, main_branch=rev_base)
            self.assertEqual(rev_scope.reviewable_files, ("AGENTS.md",))
            rev_rules = session.applicable_policy_rules(
                base_policy, rev_scope, base_cfg, set(), repo_root=repo, revision=rev_scope.head_sha
            )
            self.assertEqual(tuple(r.id for r in rev_rules), all_rule_ids)

            # 3) Edit only docs/engineering-quality/policy.md: reviewable without reviewable_prefixes,
            # all rules apply, both digests change, and policy.md is not duplicated as prose.
            _git(repo, "switch", "-c", "only-policy", "main")
            (repo / "docs/engineering-quality/policy.md").write_text(
                "# Machine Policy Updated\n\n" + manifest_block,
                encoding="utf-8",
            )
            _git(repo, "commit", "-am", "edit manifest_file only")
            policy_scope = collect_review_scope(repo)
            self.assertEqual(policy_scope.reviewable_files, ("docs/engineering-quality/policy.md",))
            policy_head = policy_scope.head_sha
            updated_policy = load_policy(repo, revision=policy_head, config=base_cfg)
            policy_rules = session.applicable_policy_rules(
                updated_policy, policy_scope, base_cfg, set(), repo_root=repo, revision=policy_head
            )
            self.assertEqual(tuple(r.id for r in policy_rules), all_rule_ids)
            self.assertNotEqual(
                compute_review_contract_digest(
                    updated_policy, base_cfg, repo_root=repo, revision=policy_head, scope=policy_scope
                ),
                base_review_digest,
            )
            self.assertNotEqual(
                session.compute_session_contract_digest(
                    updated_policy, base_cfg, repo_root=repo, revision=policy_head, scope=policy_scope
                ),
                base_session_digest,
            )
            policy_prompt = build_review_prompt(repo, policy_scope, policy=updated_policy, config=base_cfg)
            policy_prompt_docs = policy_prompt.split("## Full branch scope", 1)[0]
            self.assertIn("## Root architecture & agent instructions: CLAUDE.md", policy_prompt_docs)
            self.assertNotIn("# Machine Policy Updated", policy_prompt_docs)

            # 4) Explicitly configured instruction_file must resolve to a readable non-empty file
            # across load_policy, digest consumers, prompt rendering, and run_architecture_review.
            _git(repo, "switch", "-c", "valid-symlink-inst", "main")
            (repo / "docs/root-instructions.md").write_text(
                "# Root Instructions\nLoaded through safe symlink.\n",
                encoding="utf-8",
            )
            (repo / "CLAUDE.md").unlink()
            (repo / "CLAUDE.md").symlink_to("docs/root-instructions.md")
            _git(repo, "add", "CLAUDE.md", "docs/root-instructions.md")
            _git(repo, "commit", "-m", "point instruction_file through safe symlink")
            sym_scope = collect_review_scope(repo)
            sym_cfg = load_config(repo, revision=sym_scope.head_sha)
            sym_policy = load_policy(repo, revision=sym_scope.head_sha, config=sym_cfg)
            self.assertTrue(
                compute_review_contract_digest(
                    sym_policy, sym_cfg, repo_root=repo, revision=sym_scope.head_sha, scope=sym_scope
                )
            )
            self.assertTrue(
                session.compute_session_contract_digest(
                    sym_policy, sym_cfg, repo_root=repo, revision=sym_scope.head_sha, scope=sym_scope
                )
            )
            sym_prompt = build_review_prompt(repo, sym_scope, policy=sym_policy, config=sym_cfg)
            self.assertIn("Loaded through safe symlink.", sym_prompt)

            fail_env = {**env, "FAIL_IF_INVOKED": "1"}
            for case, setup_fn in (
                ("missing", lambda r: (r / "CLAUDE.md").unlink()),
                ("directory", lambda r: None),
                ("empty", lambda r: (r / "CLAUDE.md").write_text("   \n", encoding="utf-8")),
                (
                    "dir_symlink",
                    lambda r: (
                        (r / "CLAUDE.md").unlink(),
                        (r / "CLAUDE.md").symlink_to("docs"),
                    ),
                ),
            ):
                with self.subTest(case=case):
                    _git(repo, "switch", "-C", f"invalid-inst-{case}", "main")
                    if case == "directory":
                        cfg_data = json.loads((repo / ".guard/config.json").read_text(encoding="utf-8"))
                        cfg_data["instruction_file"] = "docs"
                        (repo / ".guard/config.json").write_text(
                            json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8"
                        )
                    else:
                        setup_fn(repo)
                    _git(repo, "add", "-A")
                    _git(repo, "commit", "-m", f"invalid instruction_file: {case}")
                    bad_head = _git(repo, "rev-parse", "HEAD")
                    bad_cfg = load_config(repo, revision=bad_head)
                    if case == "dir_symlink":
                        with self.assertRaises(ValueError):
                            collect_review_scope(repo)
                        bad_scope = ReviewScope(
                            base_ref="main",
                            merge_base=base_sha,
                            head_sha=bad_head,
                            changed_files=("CLAUDE.md",),
                            reviewable_files=("CLAUDE.md",),
                            submodule_changes=(),
                            patch_digest="dir-symlink-digest",
                        )
                    else:
                        bad_scope = collect_review_scope(repo)
                    for rev in (None, bad_scope.head_sha):
                        with self.assertRaises(PolicyError):
                            load_policy(repo, revision=rev, config=bad_cfg)
                    expected_exc = ValueError if case == "dir_symlink" else PolicyError
                    with self.assertRaises(expected_exc):
                        compute_review_contract_digest(
                            base_policy, bad_cfg, repo_root=repo, revision=bad_scope.head_sha, scope=bad_scope
                        )
                    with self.assertRaises(expected_exc):
                        compute_review_contract_digest(
                            base_policy, bad_cfg, repo_root=repo, revision=bad_scope.head_sha
                        )
                    with self.assertRaises(expected_exc):
                        session.compute_session_contract_digest(
                            base_policy, bad_cfg, repo_root=repo, revision=bad_scope.head_sha, scope=bad_scope
                        )
                    with self.assertRaises(expected_exc):
                        build_review_prompt(repo, bad_scope, policy=base_policy, config=bad_cfg)
                    with self.assertRaises(expected_exc):
                        run_architecture_review(
                            repo, scope=bad_scope, config=bad_cfg, policy=base_policy, env=fail_env
                        )

    def test_session_invalidation_attributes_exact_root_config_cause_excluding_blueprints_and_module_docs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, first = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "ARCHITECTURE.md").write_text("# Root Architecture\nBaseline.\n", encoding="utf-8")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["architecture_docs"] = ["ARCHITECTURE.md"]
            cfg["topology"]["layers"] = {"domain": ["domain"]}
            for mod in cfg["topology"]["modules"]:
                mod["layer"] = "domain"
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", "ARCHITECTURE.md", ".guard/config.json")
            _git(repo, "commit", "-m", "add architecture blueprint and layers")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            warm = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm.verdict, warm.mode), ("GO", "full"))

            # 1) Modifying touched module role + ARCHITECTURE.md + touched module CLAUDE.md stays incremental.
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["modules"][0]["role"] = "refined feature owner"
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            (repo / "ARCHITECTURE.md").write_text("# Root Architecture\nUpdated overview.\n", encoding="utf-8")
            (repo / "services/a/CLAUDE.md").write_text("a updated boundary\n", encoding="utf-8")
            _git(repo, "commit", "-am", "edit role, ARCHITECTURE.md, and module CLAUDE.md")

            inc_plan = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual(inc_plan.mode, "incremental")
            self.assertEqual(inc_plan.full_review_reason, "")
            self.assertEqual(inc_plan.contract_change_causes, ())
            self.assertEqual(inc_plan.contract_change_details, ())
            self.assertFalse(inc_plan.will_fallback_from_prior_session)

            inc_res = run_architecture_review(repo, env=env)
            self.assertEqual(inc_res.mode, "incremental")
            self.assertEqual(inc_res.session_id, warm.session_id)

            # 2) Modifying topology.layers + ARCHITECTURE.md + touched module CLAUDE.md invalidates
            #    with ONLY .guard/config.json in causes and root_config:topology.layers in details.
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["layers"]["surface"] = ["domain", "surface"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            (repo / "ARCHITECTURE.md").write_text("# Root Architecture\nSecond overview edit.\n", encoding="utf-8")
            (repo / "services/a/CLAUDE.md").write_text("a second boundary edit\n", encoding="utf-8")
            _git(repo, "commit", "-am", "edit topology.layers alongside ARCHITECTURE.md and CLAUDE.md")

            fallback_plan = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual(fallback_plan.mode, "full")
            self.assertEqual(fallback_plan.full_review_reason, "contract_changed")
            self.assertTrue(fallback_plan.will_fallback_from_prior_session)
            self.assertEqual(fallback_plan.contract_change_causes, (".guard/config.json",))
            self.assertIn("root_config:topology.layers", fallback_plan.contract_change_details)
            self.assertNotIn("ARCHITECTURE.md", fallback_plan.contract_change_causes)
            self.assertNotIn("services/a/CLAUDE.md", fallback_plan.contract_change_causes)

            stderr = StringIO()
            with redirect_stderr(stderr):
                fallback_res = run_architecture_review(repo, env=env)
            self.assertEqual(fallback_res.mode, "full")
            self.assertIn("root_config:topology.layers", stderr.getvalue())
            self.assertNotIn("ARCHITECTURE.md", stderr.getvalue())
            self.assertNotIn("services/a/CLAUDE.md", stderr.getvalue())

            meta = json.loads(Path(fallback_res.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual(meta["full_review_reason"], "contract_changed")
            self.assertEqual(meta["contract_change_causes"], [".guard/config.json"])
            self.assertEqual(meta["contract_change_details"], ["root_config:topology.layers"])
            entries = (Path(fallback_res.log_path).parent / "index.jsonl").read_text().splitlines()
            last_entry = json.loads(entries[-1])
            self.assertEqual(last_entry["contract_change_causes"], [".guard/config.json"])
            self.assertEqual(last_entry["contract_change_details"], ["root_config:topology.layers"])

    def test_prompt_context_unavailable_records_prompt_context_details_without_blaming_unrelated_docs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "ARCHITECTURE.md").write_text("# Root Architecture\nBaseline.\n", encoding="utf-8")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["architecture_docs"] = ["ARCHITECTURE.md"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", "ARCHITECTURE.md", ".guard/config.json")
            _git(repo, "commit", "-m", "add architecture blueprint")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            warm = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm.verdict, warm.mode), ("GO", "full"))

            # Branch edits ARCHITECTURE.md, services/a/CLAUDE.md, and code; upstream edits applicable rule >8000 chars.
            _git(repo, "switch", "main")
            ssot = repo / "docs/standards/rules/single-source-of-truth.md"
            ssot.write_text(ssot.read_text(encoding="utf-8") + ("Expanded rule clause.\n" * 450), encoding="utf-8")
            _git(repo, "commit", "-am", "large upstream rule edit")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "ARCHITECTURE.md").write_text("# Root Architecture\nTouched blueprint.\n", encoding="utf-8")
            (repo / "services/a/CLAUDE.md").write_text("a updated boundary\n", encoding="utf-8")
            (repo / "services/a/main.py").write_text("value = 99\n", encoding="utf-8")
            _git(repo, "commit", "-am", "touch blueprint, module doc, and code after large rule edit")

            rule_plan = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual(rule_plan.mode, "full")
            self.assertEqual(rule_plan.full_review_reason, "contract_changed")
            self.assertTrue(rule_plan.will_fallback_from_prior_session)
            self.assertEqual(
                rule_plan.contract_change_causes,
                ("docs/standards/rules/single-source-of-truth.md",),
            )
            self.assertTrue(
                any(d.startswith("prompt_context:") and "8000" in d for d in rule_plan.contract_change_details)
            )

            rule_res = run_architecture_review(repo, env=env)
            meta = json.loads(Path(rule_res.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual(meta["full_review_reason"], "contract_changed")
            self.assertEqual(
                meta["contract_change_causes"],
                ["docs/standards/rules/single-source-of-truth.md"],
            )
            self.assertEqual(meta["contract_change_details"], list(rule_plan.contract_change_details))

            # Generic _PriorModuleContextUnavailable falls back with prompt_context cause/detail,
            # never dragging in ARCHITECTURE.md or services/a/CLAUDE.md.
            (repo / "ARCHITECTURE.md").write_text("# Root Architecture\nAnother edit.\n", encoding="utf-8")
            (repo / "services/a/CLAUDE.md").write_text("a another edit\n", encoding="utf-8")
            (repo / "services/a/main.py").write_text("value = 100\n", encoding="utf-8")
            _git(repo, "commit", "-am", "modify docs and code")

            with mock.patch(
                "the_guard.review.engine.build_incremental_review_prompt",
                side_effect=_PriorModuleContextUnavailable("synthetic prompt context failure"),
            ):
                generic_plan = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
                self.assertEqual(generic_plan.mode, "full")
                self.assertEqual(generic_plan.full_review_reason, "contract_changed")
                self.assertEqual(generic_plan.contract_change_causes, ("prompt_context",))
                self.assertEqual(
                    generic_plan.contract_change_details,
                    ("prompt_context:synthetic prompt context failure",),
                )
                generic_res = run_architecture_review(repo, env=env)
            meta = json.loads(Path(generic_res.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual(meta["contract_change_causes"], ["prompt_context"])
            self.assertEqual(
                meta["contract_change_details"],
                ["prompt_context:synthetic prompt context failure"],
            )

    def test_review_plan_cli_is_readonly_matches_execution_and_rejects_github_pr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            env, calls_file = self._make_fake_claude_env(tmp)

            def snapshot_state() -> dict[str, set[str]]:
                git_dir = repo / ".git"
                logs_dir = Path(env["THE_GUARD_REVIEW_LOG_DIR"])
                cfg_file = Path(env["THE_GUARD_REVIEW_CONFIG"])
                return {
                    "logs": {p.name for p in logs_dir.glob("*")} if logs_dir.exists() else set(),
                    "receipts": {p.name for p in (git_dir / "the-guard-receipts").glob("*")} if (git_dir / "the-guard-receipts").exists() else set(),
                    "sessions": {p.name for p in (git_dir / "the-guard-sessions").glob("*")} if (git_dir / "the-guard-sessions").exists() else set(),
                    "provider_cfg": {cfg_file.read_text(encoding="utf-8")} if cfg_file.exists() else set(),
                    "calls": {calls_file.read_text(encoding="utf-8")} if calls_file.exists() else set(),
                }

            def run_plan_cli(*extra: str) -> tuple[int, str, str]:
                out, err = StringIO(), StringIO()
                with (
                    mock.patch.dict(os.environ, {**env, "FAIL_IF_INVOKED": "1"}, clear=True),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    code = review_main(["--repo-root", str(repo), "--plan", *extra], _from_root_cli=True)
                return code, out.getvalue(), err.getvalue()

            # 1) Reject --plan combined with --github-pr cleanly.
            before = snapshot_state()
            code, _, err_text = run_plan_cli("--github-pr", "sensebeing/the-guard#1")
            self.assertEqual(code, 2)
            self.assertIn("--plan cannot be combined with --github-pr", err_text)
            self.assertEqual(snapshot_state(), before)

            # 2) Exempt change -> mode="exempt", zero writes (even before review-agent.json exists).
            (repo / "README.md").write_text("docs only\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs only change")
            before = snapshot_state()
            code, out_text, _ = run_plan_cli("--json")
            self.assertEqual(code, 0)
            exempt_payload = json.loads(out_text)
            self.assertEqual(exempt_payload["mode"], "exempt")
            self.assertEqual(exempt_payload["provider"], "exempt")
            self.assertFalse(exempt_payload["will_fallback_from_prior_session"])
            self.assertEqual(snapshot_state(), before)

            # 3) Cold review (no_prior_session) with NO review-agent.json on disk -> zero writes!
            (repo / "services/a").mkdir(parents=True)
            (repo / "services/a/main.py").write_text("value = 1\n", encoding="utf-8")
            _git(repo, "add", "services/a/main.py")
            _git(repo, "commit", "-m", "first code commit")
            self.assertFalse(Path(env["THE_GUARD_REVIEW_CONFIG"]).exists())
            before = snapshot_state()
            code, out_text, _ = run_plan_cli("--json")
            self.assertEqual(code, 0)
            cold_payload = json.loads(out_text)
            self.assertEqual(cold_payload["mode"], "full")
            self.assertEqual(cold_payload["full_review_reason"], "no_prior_session")
            self.assertEqual(cold_payload["provider"], "claude")
            self.assertFalse(cold_payload["will_fallback_from_prior_session"])
            self.assertEqual(cold_payload["reviewable_file_count"], 1)
            self.assertEqual(cold_payload["incremental_file_count"], 0)
            self.assertEqual(snapshot_state(), before)

            first = run_architecture_review(repo, env=env)
            self.assertEqual((first.verdict, first.mode), ("GO", "full"))

            # 4) Reused receipt -> mode="reused", zero writes.
            before = snapshot_state()
            code, out_text, _ = run_plan_cli("--json")
            self.assertEqual(code, 0)
            reused_payload = json.loads(out_text)
            self.assertEqual(reused_payload["mode"], "reused")
            self.assertEqual(reused_payload["full_review_reason"], "")
            self.assertEqual(reused_payload["provider"], "claude")
            self.assertFalse(reused_payload["will_fallback_from_prior_session"])
            self.assertEqual(snapshot_state(), before)

            # 4b) Rebased carry-forward receipt -> mode="reused" with persist=False (zero writes).
            _git(repo, "switch", "main")
            (repo / "UPSTREAM.md").write_text("unrelated upstream note\n", encoding="utf-8")
            _git(repo, "add", "UPSTREAM.md")
            _git(repo, "commit", "-m", "unrelated upstream commit")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            before = snapshot_state()
            code, out_text, _ = run_plan_cli("--json")
            self.assertEqual(code, 0)
            carry_payload = json.loads(out_text)
            self.assertEqual(carry_payload["mode"], "reused")
            self.assertEqual(carry_payload["provider"], "claude")
            self.assertFalse(carry_payload["will_fallback_from_prior_session"])
            self.assertEqual(snapshot_state(), before)

            # 4c) --plan --force -> mode="full", reason="force", zero writes.
            code, out_text, _ = run_plan_cli("--force", "--json")
            self.assertEqual(code, 0)
            force_payload = json.loads(out_text)
            self.assertEqual(force_payload["mode"], "full")
            self.assertEqual(force_payload["full_review_reason"], "force")
            self.assertTrue(force_payload["will_fallback_from_prior_session"])
            self.assertEqual(force_payload["contract_change_causes"], [])
            self.assertEqual(force_payload["contract_change_details"], [])
            self.assertEqual(snapshot_state(), before)

            # 5) Incremental round -> mode="incremental", zero writes, matches actual run.
            (repo / "services/a/main.py").write_text("value = 2\n", encoding="utf-8")
            _git(repo, "commit", "-am", "incremental edit")
            before = snapshot_state()
            code, out_text, _ = run_plan_cli("--json")
            self.assertEqual(code, 0)
            inc_payload = json.loads(out_text)
            self.assertEqual(inc_payload["mode"], "incremental")
            self.assertEqual(inc_payload["full_review_reason"], "")
            self.assertEqual(inc_payload["provider"], "claude")
            self.assertEqual(inc_payload["prior_provider"], "claude")
            self.assertEqual(inc_payload["prior_head_sha"], first.head_sha)
            self.assertEqual(inc_payload["incremental_file_count"], 1)
            self.assertFalse(inc_payload["will_fallback_from_prior_session"])
            self.assertEqual(snapshot_state(), before)

            # 5b) Explicit --provider switch -> mode="full", reason="provider_changed", zero writes.
            home = Path(env["HOME"])
            (home / ".codex").mkdir(exist_ok=True)
            (home / ".codex/auth.json").write_text("{}", encoding="utf-8")
            _write_exec(home / ".local/bin/codex", "#!/bin/sh\nexit 0\n")
            before = snapshot_state()
            code, out_text, _ = run_plan_cli("--provider", "codex", "--json")
            self.assertEqual(code, 0)
            prov_payload = json.loads(out_text)
            self.assertEqual(prov_payload["mode"], "full")
            self.assertEqual(prov_payload["full_review_reason"], "provider_changed")
            self.assertEqual(prov_payload["provider"], "codex")
            self.assertEqual(prov_payload["prior_provider"], "claude")
            self.assertTrue(prov_payload["will_fallback_from_prior_session"])
            self.assertEqual(snapshot_state(), before)

            second = run_architecture_review(repo, env=env)
            self.assertEqual((second.verdict, second.mode), ("GO", "incremental"))

            # 6) Contract change -> mode="full", reason="contract_changed", fallback warning in text mode, zero writes.
            (repo / "AGENTS.md").write_text(
                (repo / "AGENTS.md").read_text(encoding="utf-8") + "\nRoot policy note.\n",
                encoding="utf-8",
            )
            _git(repo, "commit", "-am", "update root AGENTS.md")
            before = snapshot_state()
            code, out_text, _ = run_plan_cli("--json")
            self.assertEqual(code, 0)
            changed_payload = json.loads(out_text)
            self.assertEqual(changed_payload["mode"], "full")
            self.assertEqual(changed_payload["full_review_reason"], "contract_changed")
            self.assertTrue(changed_payload["will_fallback_from_prior_session"])
            self.assertEqual(changed_payload["contract_change_causes"], ["AGENTS.md"])
            self.assertEqual(changed_payload["contract_change_details"], ["root_doc:AGENTS.md"])
            code_txt, txt_out, _ = run_plan_cli()
            self.assertEqual(code_txt, 0)
            self.assertIn("WARNING: warm prior session will fall back to a cold full review", txt_out)
            self.assertIn("root_doc:AGENTS.md", txt_out)
            self.assertEqual(snapshot_state(), before)

            # 7) Deterministic static failure -> mode="static", exit 2, static_findings reported, zero writes.
            (repo / ".guard").mkdir(exist_ok=True)
            (repo / ".guard/config.json").write_text(json.dumps({
                "topology": {
                    "enforce_module_dependencies": True,
                    "modules": [
                        {"path": "services/a", "languages": ["Python"], "dependencies": [], "role": "service a"},
                        {"path": "services/b", "languages": ["Python"], "dependencies": [], "role": "service b"},
                    ],
                },
            }, indent=2) + "\n", encoding="utf-8")
            (repo / "services/b").mkdir(parents=True)
            (repo / "services/b/helper.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "services/a/main.py").write_text("import services.b.helper\nvalue = 3\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "introduce forbidden dependency")
            before = snapshot_state()
            code, out_text, _ = run_plan_cli("--json")
            self.assertEqual(code, 2)
            static_payload = json.loads(out_text)
            self.assertEqual(static_payload["mode"], "static")
            self.assertEqual(static_payload["provider"], "static")
            self.assertTrue(static_payload["static_findings"])
            py_static_plan = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual(py_static_plan.mode, "static")
            self.assertEqual(py_static_plan.provider, "static")
            self.assertTrue(py_static_plan.static_findings)
            self.assertEqual(snapshot_state(), before)

    def test_root_cli_review_plan_never_triggers_background_auto_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            env, _ = self._make_fake_claude_env(tmp)
            (repo / "services/a").mkdir(parents=True)
            (repo / "services/a/main.py").write_text("value = 1\n", encoding="utf-8")
            _git(repo, "add", "services/a/main.py")
            _git(repo, "commit", "-m", "code change for root cli plan")

            self.assertTrue(should_update_after_review([], 0))
            self.assertTrue(should_update_after_review(["run"], 0))
            self.assertTrue(should_update_after_review(["check-push", "--json"], 2))
            self.assertFalse(should_update_after_review(["--plan"], 0))
            self.assertFalse(should_update_after_review(["run", "--plan"], 0))
            self.assertFalse(should_update_after_review(["--json", "--plan"], 0))
            self.assertFalse(should_update_after_review(["--base", "origin/main", "--plan"], 0))

            for argv in (
                ["review", "--plan", "--repo-root", str(repo), "--json"],
                ["review", "run", "--repo-root", str(repo), "--plan", "--json"],
                ["review", "--json", "--repo-root", str(repo), "--plan"],
                ["review", "--base", "origin/main", "--repo-root", str(repo), "--plan", "--json"],
            ):
                with self.subTest(argv=argv):
                    out, err = StringIO(), StringIO()
                    with (
                        mock.patch.dict(os.environ, {**env, "FAIL_IF_INVOKED": "1"}, clear=True),
                        mock.patch.object(root_cli, "maybe_delegate_to_checkout", return_value=None),
                        mock.patch.object(root_cli, "maybe_trigger_background_auto_update") as root_auto,
                        mock.patch("the_guard.review.cli.maybe_trigger_background_auto_update") as review_auto,
                        redirect_stdout(out),
                        redirect_stderr(err),
                    ):
                        code = root_cli.main(argv)
                    self.assertEqual(code, 0, msg=err.getvalue())
                    payload = json.loads(out.getvalue())
                    self.assertEqual(payload["mode"], "full")
                    self.assertEqual(payload["full_review_reason"], "no_prior_session")
                    root_auto.assert_not_called()
                    review_auto.assert_not_called()

            # Delegated execution via both root CLI and direct review CLI must also suppress auto-update for --plan.
            fake_pkg = tmp / "newer-checkout" / "src" / "the_guard"
            fake_pkg.mkdir(parents=True)
            fake_proc = subprocess.CompletedProcess(["python"], 0)
            for label, fn, argv in (
                ("root_plan", root_cli.main, ["review", "--plan", "--repo-root", str(repo), "--json"]),
                ("root_run_plan", root_cli.main, ["review", "run", "--repo-root", str(repo), "--plan"]),
                ("direct_plan", review_main, ["--repo-root", str(repo), "--plan"]),
                ("direct_run_plan", review_main, ["run", "--repo-root", str(repo), "--plan", "--json"]),
            ):
                with self.subTest(delegated=label):
                    with (
                        mock.patch.object(auto_update, "_newer_checkout_package", return_value=fake_pkg),
                        mock.patch.object(auto_update.subprocess, "run", return_value=fake_proc),
                        mock.patch.object(auto_update, "maybe_trigger_background_auto_update") as delegated_auto,
                    ):
                        self.assertEqual(fn(argv), 0)
                    delegated_auto.assert_not_called()

            with (
                mock.patch.object(auto_update, "_newer_checkout_package", return_value=fake_pkg),
                mock.patch.object(auto_update.subprocess, "run", return_value=fake_proc),
                mock.patch.object(auto_update, "maybe_trigger_background_auto_update") as delegated_auto,
            ):
                self.assertEqual(root_cli.main(["review", "run", "--repo-root", str(repo)]), 0)
            delegated_auto.assert_called_once()

    def test_plan_readonly_contracts_dirty_config_no_binary_exec_no_tempfiles_reprobe_and_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            (repo / "services/a").mkdir(parents=True)
            (repo / "services/a/main.py").write_text("value = 1\n", encoding="utf-8")
            _git(repo, "add", "services/a/main.py")
            _git(repo, "commit", "-m", "committed production change")

            # Provider binary fails loudly on ANY execution (including --version).
            fake_home = tmp / "fresh-home"
            (fake_home / ".claude").mkdir(parents=True)
            fake_bin = fake_home / ".local/bin"
            invoked_marker = tmp / "provider_was_executed"
            _write_exec(
                fake_bin / "claude",
                "#!/usr/bin/env python3\n"
                f"from pathlib import Path\n"
                f"Path({str(invoked_marker)!r}).write_text('ran', encoding='utf-8')\n"
                "raise SystemExit(99)\n",
            )
            ro_env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(fake_home),
                "TMPDIR": str(tmp / "nonexistent-ro-tmp"),
            }

            # 1) Dirty working-tree .guard/config.json (both invalid JSON and main_branch=HEAD) cannot alter --plan.
            (repo / ".guard").mkdir(exist_ok=True)
            (repo / ".guard/config.json").write_text("{invalid json", encoding="utf-8")
            out, err = StringIO(), StringIO()
            with (
                mock.patch.dict(os.environ, ro_env, clear=True),
                mock.patch("tempfile.TemporaryFile", side_effect=AssertionError("temp file created")),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = review_main(["--repo-root", str(repo), "--plan", "--json"], _from_root_cli=True)
            self.assertEqual(code, 0, msg=err.getvalue())
            payload = json.loads(out.getvalue())
            self.assertEqual((payload["mode"], payload["provider"]), ("full", "claude"))
            self.assertFalse(invoked_marker.exists())
            self.assertFalse((fake_home / ".config").exists())

            (repo / ".guard/config.json").write_text(json.dumps({"main_branch": "HEAD"}), encoding="utf-8")
            out, err = StringIO(), StringIO()
            with (
                mock.patch.dict(os.environ, ro_env, clear=True),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = review_main(["--repo-root", str(repo), "--plan", "--json"], _from_root_cli=True)
            self.assertEqual(code, 0, msg=err.getvalue())
            self.assertEqual(json.loads(out.getvalue())["mode"], "full")
            (repo / ".guard/config.json").unlink()
            (repo / ".guard").rmdir()

            # 2) Absent creatable ~/.config/the-guard does NOT silently read stale .git/the-guard-review-agent.json.
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex/auth.json").write_text("{}", encoding="utf-8")
            _write_exec(
                fake_bin / "codex",
                "#!/usr/bin/env python3\n"
                f"from pathlib import Path\n"
                f"Path({str(invoked_marker)!r}).write_text('ran-codex', encoding='utf-8')\n"
                "raise SystemExit(99)\n",
            )
            stale_repo_cfg = repo / ".git/the-guard-review-agent.json"
            stale_repo_cfg.write_text(
                json.dumps({
                    "schema": CONFIG_SCHEMA,
                    "priority_order": ["claude", "codex"],
                    "available_providers": ["claude", "codex"],
                    "provider_binaries": {
                        "claude": str(fake_bin / "claude"),
                        "codex": str(fake_bin / "codex"),
                    },
                }),
                encoding="utf-8",
            )
            plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual(plan.provider, "codex")  # default priority order codex > agy > claude
            self.assertFalse(invoked_marker.exists())
            self.assertFalse((fake_home / ".config").exists())
            stale_repo_cfg.unlink()

            # 2b) Existing read-only ~/.config/the-guard without review-agent.json still selects home config,
            #     matching execution's mkdir(exist_ok=True) instead of reading stale .git/the-guard-review-agent.json.
            ro_cfg_dir = fake_home / ".config/the-guard"
            ro_cfg_dir.mkdir(parents=True)
            stale_repo_cfg.write_text(
                json.dumps({
                    "schema": CONFIG_SCHEMA,
                    "priority_order": ["claude", "codex"],
                    "available_providers": ["claude", "codex"],
                    "provider_binaries": {
                        "claude": str(fake_bin / "claude"),
                        "codex": str(fake_bin / "codex"),
                    },
                }),
                encoding="utf-8",
            )
            ro_cfg_dir.chmod(0o555)
            try:
                ro_dir_plan = plan_architecture_review(repo, env=ro_env)
                self.assertEqual(ro_dir_plan.provider, "codex")
                self.assertFalse(invoked_marker.exists())
            finally:
                ro_cfg_dir.chmod(0o755)
                stale_repo_cfg.unlink()

            # 3) --plan --reprobe simulates clearing active cooldown in memory without writing config.
            cfg_file = tmp / "review-agent.json"
            cfg_file.write_text(
                json.dumps({
                    "schema": CONFIG_SCHEMA,
                    "priority_order": ["codex", "claude"],
                    "available_providers": ["codex", "claude"],
                    "provider_binaries": {
                        "codex": str(fake_bin / "codex"),
                        "claude": str(fake_bin / "claude"),
                    },
                    "provider_cooldowns": {
                        "codex": {"until": "2099-01-01T00:00:00+00:00", "reason": "quota exceeded"},
                    },
                }),
                encoding="utf-8",
            )
            cooldown_env = {**ro_env, "THE_GUARD_REVIEW_CONFIG": str(cfg_file)}
            before_cfg = cfg_file.read_text(encoding="utf-8")
            self.assertEqual(plan_architecture_review(repo, env=cooldown_env).provider, "claude")
            self.assertEqual(plan_architecture_review(repo, reprobe=True, env=cooldown_env).provider, "codex")
            out, err = StringIO(), StringIO()
            with (
                mock.patch.dict(os.environ, cooldown_env, clear=True),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = review_main(
                    ["--repo-root", str(repo), "--plan", "--reprobe", "--json"],
                    _from_root_cli=True,
                )
            self.assertEqual(code, 0, msg=err.getvalue())
            self.assertEqual(json.loads(out.getvalue())["provider"], "codex")
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), before_cfg)
            self.assertFalse(invoked_marker.exists())

            # 4) Empty provider candidates reaches provider discovery and raises exact diagnostic in Python & CLI.
            empty_env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(tmp / "no-providers-home"),
                "THE_GUARD_REVIEW_CONFIG": str(tmp / "missing-agent.json"),
            }
            with (
                mock.patch.object(review_provider, "_find_provider_binary", return_value=None),
                mock.patch(
                    "the_guard.review.engine.resolve_provider_order",
                    wraps=review_provider.resolve_provider_order,
                ) as spy_resolve,
            ):
                with self.assertRaisesRegex(RuntimeError, "No available architecture review CLI"):
                    plan_architecture_review(repo, explicit_provider="codex", env=empty_env)
                self.assertEqual(spy_resolve.call_count, 1)

                out, err = StringIO(), StringIO()
                with (
                    mock.patch.dict(os.environ, empty_env, clear=True),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    code = review_main(
                        ["--repo-root", str(repo), "--plan", "--provider", "codex", "--json"],
                        _from_root_cli=True,
                    )
                self.assertEqual(code, 3)
                self.assertIn("No available architecture review CLI", err.getvalue())
                self.assertEqual(spy_resolve.call_count, 2)

            # 5) Committed custom main_branch ("trunk") is shared by both plan_architecture_review and run_architecture_review.
            trunk_repo, _ = self._init_repo(tmp / "trunk-case")
            _git(trunk_repo, "branch", "-m", "main", "trunk")
            _git(trunk_repo, "push", "-u", "origin", "trunk")
            _git(trunk_repo, "checkout", "trunk")
            (trunk_repo / ".guard").mkdir(exist_ok=True)
            (trunk_repo / ".guard/config.json").write_text(
                json.dumps({"main_branch": "trunk"}, indent=2) + "\n", encoding="utf-8"
            )
            _git(trunk_repo, "add", ".guard/config.json")
            _git(trunk_repo, "commit", "-m", "configure trunk default base")
            _git(trunk_repo, "update-ref", "refs/remotes/origin/trunk", "HEAD")
            _git(trunk_repo, "update-ref", "-d", "refs/remotes/origin/main")
            _git(trunk_repo, "checkout", "-B", "topic", "trunk")
            (trunk_repo / "services/a").mkdir(parents=True)
            (trunk_repo / "services/a/main.py").write_text("x = 1\n", encoding="utf-8")
            _git(trunk_repo, "add", "services/a/main.py")
            _git(trunk_repo, "commit", "-m", "topic change against trunk")
            trunk_env, _ = self._make_fake_claude_env(tmp / "trunk-env")
            trunk_plan = plan_architecture_review(trunk_repo, env={**trunk_env, "FAIL_IF_INVOKED": "1"})
            trunk_run = run_architecture_review(trunk_repo, env=trunk_env)
            self.assertEqual(trunk_plan.merge_base, trunk_run.merge_base)
            self.assertEqual((trunk_plan.mode, trunk_run.mode), ("full", "full"))

    def test_prompt_budget_overflow_attributes_exact_omitted_item_and_batches_rule_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "docs/bp1.md").write_text("# BP1\nbase\n", encoding="utf-8")
            (repo / "docs/bp2.md").write_text("# BP2\nbase\n", encoding="utf-8")
            (repo / "docs/standards/rules/rule-two.md").write_text(
                "---\n"
                "id: guard.rule-two\n"
                "title: Rule Two\n"
                "manifest: AGENTS.md#engineering-quality-policy\n"
                "---\n\n# Rule Two\nBase rule two.\n",
                encoding="utf-8",
            )
            agents_path = repo / "AGENTS.md"
            agents_path.write_text(
                agents_path.read_text(encoding="utf-8").replace(
                    "\n```\n<!-- the-guard-policy:end -->",
                    "\n  - id: guard.rule-two\n"
                    "    severity: block\n"
                    "    scope: [backend]\n"
                    "    summary: Second rule.\n"
                    "    details: docs/standards/rules/rule-two.md\n"
                    "    checker: static-plus-review\n"
                    "```\n<!-- the-guard-policy:end -->",
                    1,
                ),
                encoding="utf-8",
            )
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["architecture_docs"] = ["docs/bp1.md", "docs/bp2.md"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add two blueprints and second rule")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            warm = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm.verdict, warm.mode), ("GO", "full"))
            saved_head = _git(repo, "rev-parse", "HEAD")
            saved_main = _git(repo, "rev-parse", "main")

            # Case A: Boundary doc overflow + small blueprint + role change -> blames ONLY omitted boundary doc.
            _git(repo, "switch", "main")
            (repo / "services/a/CLAUDE.md").write_text(
                "a boundary\n" + ("detailed boundary requirement line\n" * 40),
                encoding="utf-8",
            )
            (repo / "docs/bp1.md").write_text("# BP1\ntiny\n", encoding="utf-8")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["modules"][0]["role"] = "slightly updated role"
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "large boundary doc plus tiny bp and role")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            with mock.patch("the_guard.review.prompt.MAX_SNAPSHOT_DOCS_TOTAL_BYTES", 900):
                plan_a = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((plan_a.mode, plan_a.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(plan_a.contract_change_causes, ("services/a/CLAUDE.md",))
            self.assertIn("Module boundary context changes exceed the document budget", plan_a.contract_change_details[0])

            # Case B: Two changed blueprints where bp1 fits and bp2 overflows -> blames ONLY docs/bp2.md.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", saved_main)
            (repo / "docs/bp1.md").write_text("# BP1\nsmall\n", encoding="utf-8")
            (repo / "docs/bp2.md").write_text("# BP2\n" + ("overflow blueprint line\n" * 40), encoding="utf-8")
            _git(repo, "commit", "-am", "small bp1 and large bp2")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", saved_head)
            _git(repo, "rebase", "main")
            (repo / "services/a/main.py").write_text("value = 42\n", encoding="utf-8")
            _git(repo, "commit", "-am", "round 2 code delta for bp budget test")

            with mock.patch("the_guard.review.prompt.MAX_SNAPSHOT_DOCS_TOTAL_BYTES", 600):
                plan_b = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((plan_b.mode, plan_b.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(plan_b.contract_change_causes, ("docs/bp2.md",))

            # Case C: Two changed policy rules where rule 1 fits and rule 2 overflows -> blames ONLY rule-two.md.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", saved_main)
            ssot = repo / "docs/standards/rules/single-source-of-truth.md"
            ssot.write_text(ssot.read_text(encoding="utf-8") + "\nShort clause.\n", encoding="utf-8")
            rule2 = repo / "docs/standards/rules/rule-two.md"
            rule2.write_text(rule2.read_text(encoding="utf-8") + ("Long rule two clause.\n" * 40), encoding="utf-8")
            _git(repo, "commit", "-am", "short rule1 and long rule2")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", saved_head)
            _git(repo, "rebase", "main")

            with mock.patch("the_guard.review.prompt.MAX_SNAPSHOT_DOCS_TOTAL_BYTES", 900):
                plan_c = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((plan_c.mode, plan_c.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(plan_c.contract_change_causes, ("docs/standards/rules/rule-two.md",))

            # Case D: Rebase with two branch-edited applicable rules batches alias resolution in one call.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", saved_main)
            (repo / "README.md").write_text("# main advanced\n", encoding="utf-8")
            _git(repo, "commit", "-am", "advance main")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", saved_head)
            _git(repo, "rebase", "main")
            ssot.write_text(ssot.read_text(encoding="utf-8") + "\nBranch edit 1.\n", encoding="utf-8")
            rule2.write_text(rule2.read_text(encoding="utf-8") + "\nBranch edit 2.\n", encoding="utf-8")
            _git(repo, "commit", "-am", "branch edits both rules")

            with mock.patch(
                "the_guard.review.engine.resolved_document_aliases",
                wraps=review_docs.resolved_document_aliases,
            ) as spy_aliases:
                plan_d = plan_architecture_review(repo, env={**env, "FAIL_IF_INVOKED": "1"})
            self.assertEqual((plan_d.mode, plan_d.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(spy_aliases.call_count, 1)
            self.assertEqual(
                set(plan_d.contract_change_causes),
                {"docs/standards/rules/single-source-of-truth.md", "docs/standards/rules/rule-two.md"},
            )

    def test_unbound_caller_config_cannot_bypass_committed_base_or_selectors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = self._init_repo(tmp)
            (repo / ".guard").mkdir(exist_ok=True)
            (repo / ".guard/config.json").write_text(
                json.dumps(
                    {"main_branch": "main", "review": {"extra_reviewable_paths": ["docs/special.txt"]}},
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (repo / "docs").mkdir(exist_ok=True)
            (repo / "docs/special.txt").write_text("committed extra reviewable artifact\n", encoding="utf-8")
            _git(repo, "add", ".guard/config.json", "docs/special.txt")
            _git(repo, "commit", "-m", "commit extra_reviewable_paths and special file")

            env, _ = self._make_fake_claude_env(tmp / "env")
            ro_env = {**env, "FAIL_IF_INVOKED": "1"}

            # 1) Stale caller config omitting committed extra_reviewable_paths cannot mark scope exempt.
            stale_cfg = GuardConfig()
            preflight = evaluate_snapshot_preflight(repo, config=stale_cfg)
            self.assertIn("docs/special.txt", preflight.scope.reviewable_files)
            self.assertEqual(preflight.config.review.get("extra_reviewable_paths"), ["docs/special.txt"])

            plan_stale = plan_architecture_review(repo, config=stale_cfg, env=ro_env)
            self.assertEqual(plan_stale.mode, "full")
            self.assertEqual(plan_stale.reviewable_file_count, 2)  # .guard/config.json + docs/special.txt

            run_stale = run_architecture_review(
                repo,
                config=stale_cfg,
                reviewer_fn=lambda _: {"verdict": "GO", "summary": "Reviewed", "blocking_findings": []},
            )
            self.assertEqual((run_stale.mode, run_stale.verdict), ("full", "GO"))

            # 2) Uncommitted working-tree main_branch=HEAD loaded via load_config(repo) cannot bypass review.
            (repo / "services/a").mkdir(parents=True)
            (repo / "services/a/main.py").write_text("value = 1\n", encoding="utf-8")
            _git(repo, "add", "services/a/main.py")
            _git(repo, "commit", "-m", "committed production change")

            (repo / ".guard/config.json").write_text(
                json.dumps({"main_branch": "HEAD"}, indent=2) + "\n", encoding="utf-8"
            )
            uncommitted_cfg = load_config(repo)
            self.assertEqual(uncommitted_cfg.main_branch, "HEAD")

            plan_dirty = plan_architecture_review(repo, config=uncommitted_cfg, env=ro_env)
            self.assertEqual(plan_dirty.mode, "full")
            self.assertGreater(plan_dirty.reviewable_file_count, 0)

            run_dirty = run_architecture_review(
                repo,
                config=uncommitted_cfg,
                reviewer_fn=lambda _: {"verdict": "GO", "summary": "Reviewed", "blocking_findings": []},
            )
            self.assertEqual((run_dirty.mode, run_dirty.verdict), ("full", "GO"))
            self.assertNotEqual(run_dirty.merge_base, run_dirty.head_sha)

            # 3) Explicit main_branch override is still respected when scope is None.
            explicit_preflight = evaluate_snapshot_preflight(
                repo, main_branch="HEAD", config=uncommitted_cfg
            )
            self.assertEqual(explicit_preflight.main_branch, "HEAD")
            self.assertTrue(explicit_preflight.scope.is_exempt)

    def test_check_push_unavailable_head_ref_preserves_structured_json_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _ = self._init_repo(Path(td))
            for label, fn in (
                ("direct_review_main", lambda argv: review_main(argv, _from_root_cli=True)),
                ("root_cli_main", root_cli.main),
            ):
                with self.subTest(entrypoint=label):
                    out, err = StringIO(), StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = fn([
                            "check-push",
                            "--repo-root",
                            str(repo),
                            "--head",
                            "nonexistent",
                            "--json",
                        ])
                    self.assertEqual(code, 3, msg=err.getvalue())
                    payload = json.loads(out.getvalue())
                    self.assertEqual(payload["status"], "ERROR")
                    self.assertIn("CHECKER_UNAVAILABLE", payload["detail"])
                    self.assertIn("nonexistent", payload["detail"])

    def test_rule_transition_attributes_module_language_files_multi_tag_selectors_removals_and_bounded_causes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "docs/standards/rules/ui-or-tool.md").write_text(
                "---\n"
                "id: guard.ui-or-tool\n"
                "title: UI or Tool\n"
                "manifest: AGENTS.md#engineering-quality-policy\n"
                "---\n\n# UI or Tool\nApplies to frontend or tool paths.\n",
                encoding="utf-8",
            )
            agents_path = repo / "AGENTS.md"
            agents_path.write_text(
                agents_path.read_text(encoding="utf-8").replace(
                    "\n```\n<!-- the-guard-policy:end -->",
                    "\n  - id: guard.ui-or-tool\n"
                    "    severity: block\n"
                    "    scope: [frontend, tool]\n"
                    "    summary: Applies to frontend or tool.\n"
                    "    details: docs/standards/rules/ui-or-tool.md\n"
                    "    checker: review\n"
                    "```\n<!-- the-guard-policy:end -->",
                    1,
                ),
                encoding="utf-8",
            )
            (repo / "ios_app").mkdir(exist_ok=True)
            (repo / "ios_app/CLAUDE.md").write_text("# iOS App\nSwift boundary.\n", encoding="utf-8")
            (repo / "ios_app/data.py").write_text("base = 0\n", encoding="utf-8")
            (repo / "scripts").mkdir(exist_ok=True)
            (repo / "scripts/helper.py").write_text("base = 0\n", encoding="utf-8")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["modules"].append({
                "path": "ios_app",
                "layer": "service",
                "role": "iOS application",
                "languages": ["Swift"],
                "dependencies": [],
                "boundary_docs": ["ios_app/CLAUDE.md"],
            })
            cfg.setdefault("review", {})["rule_scope_globs"] = {"tool": ["**/old_tools/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add Swift ios_app module and multi-tag rule")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            ro_env = {**env, "FAIL_IF_INVOKED": "1"}

            # Warm baseline on services/a/main.py only (guard.ui-or-tool not applicable).
            warm = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm.verdict, warm.mode), ("GO", "full"))
            base_topic_head = _git(repo, "rev-parse", "HEAD")
            base_main_head = _git(repo, "rev-parse", "main")

            # 1) Newly touched ios_app/data.py in unchanged Swift module -> attributes ios_app/data.py, NOT .guard/config.json.
            (repo / "ios_app/data.py").write_text("base = 1\n", encoding="utf-8")
            _git(repo, "commit", "-am", "touch ios_app/data.py in unchanged Swift module")
            swift_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((swift_add_plan.mode, swift_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(swift_add_plan.contract_change_causes, ("ios_app/data.py",))
            self.assertEqual(swift_add_plan.contract_change_details, ("applicable_rules_changed:guard.ui-or-tool",))

            # 2) Reverting ios_app/data.py removes guard.ui-or-tool -> attributes ios_app/data.py in both invalidation consumers.
            swift_reviewed = run_architecture_review(repo, env=env)
            self.assertEqual((swift_reviewed.verdict, swift_reviewed.mode), ("GO", "full"))
            prior_swift_session = load_review_session(repo)
            assert prior_swift_session is not None
            (repo / "ios_app/data.py").write_text("base = 0\n", encoding="utf-8")
            (repo / "services/a/main.py").write_text("value = 99\n", encoding="utf-8")
            _git(repo, "commit", "-am", "revert ios_app/data.py and update services/a/main.py")
            swift_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((swift_remove_plan.mode, swift_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(swift_remove_plan.contract_change_causes, ("ios_app/data.py",))
            self.assertEqual(swift_remove_plan.contract_change_details, ("applicable_rules_changed:guard.ui-or-tool",))

            # Verify engine's second invalidation consumer also attributes rule removals symmetrically.
            reverted_scope = collect_review_scope(repo)
            reverted_cfg = load_config(repo, revision=reverted_scope.head_sha)
            reverted_pol = load_policy(repo, revision=reverted_scope.head_sha, config=reverted_cfg)
            engine_removal_inv = _evaluate_session_contract_invalidation(
                repo,
                reverted_scope,
                reverted_cfg,
                reverted_pol,
                prior_swift_session,
                session_contract_digest=prior_swift_session.session_contract_digest,
                receipt_contract_changed=True,
            )
            self.assertEqual(engine_removal_inv.causes, ("ios_app/data.py",))
            self.assertIn("applicable_rules_changed:guard.ui-or-tool", engine_removal_inv.details)

            # 3) Multi-tag rule: non-matching edit to rule_scope_globs["tool"] on upstream MUST NOT suppress services/a/view.tsx.
            _git(repo, "reset", "--hard", base_topic_head)
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"]["tool"] = ["**/new_tools/**"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "upstream non-matching tool selector edit")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "services/a/view.tsx").write_text("export const View = () => <div />;\n", encoding="utf-8")
            _git(repo, "add", "services/a/view.tsx")
            _git(repo, "commit", "-m", "add real frontend file alongside non-matching tool selector change")
            non_matching_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((non_matching_plan.mode, non_matching_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(non_matching_plan.contract_change_causes, ("services/a/view.tsx",))
            self.assertEqual(
                non_matching_plan.contract_change_details,
                ("applicable_rules_changed:guard.ui-or-tool",),
            )

            # 4) Effective selector edit expanding rule_scope_globs["tool"] to cover existing branch file scripts/helper.py.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            (repo / "scripts/helper.py").write_text("base = 2\n", encoding="utf-8")
            _git(repo, "commit", "-am", "touch scripts/helper.py before selector expansion")
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"]["tool"] = ["**/old_tools/**", "scripts/**"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "expand tool selector to cover scripts/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            effective_sel_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((effective_sel_plan.mode, effective_sel_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(effective_sel_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                effective_sel_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.ui-or-tool"),
            )

            # 5) Single-source parity & O(N) bounded 5-cause cap preserving all semantic details on large file sets.
            multi_rule = Rule(
                "guard.ui-or-tool",
                "block",
                ("frontend", "tool"),
                "Applies to frontend or tool.",
                "docs/standards/rules/ui-or-tool.md",
                "review",
                "body",
            )
            test_policy = Policy("the-guard-policy/v1", (multi_rule,))
            prior_cfg = GuardConfig(review={"rule_scope_globs": {"tool": ["tools/**"]}})
            curr_cfg = GuardConfig(review={"rule_scope_globs": {"tool": ["tools/**", "scripts/**"]}})
            many_tsx = tuple(f"web/comp_{i:04d}.tsx" for i in range(2000))
            prior_large_scope = ReviewScope(
                base_ref="main",
                merge_base="a" * 40,
                head_sha="b" * 40,
                changed_files=("scripts/helper.py",),
                reviewable_files=("scripts/helper.py",),
                submodule_changes=(),
                patch_digest="p1",
            )
            curr_large_scope = ReviewScope(
                base_ref="main",
                merge_base="a" * 40,
                head_sha="c" * 40,
                changed_files=("scripts/helper.py", *many_tsx),
                reviewable_files=("scripts/helper.py", *many_tsx),
                submodule_changes=(),
                patch_digest="p2",
            )
            fast_rules = session.applicable_policy_rules(test_policy, curr_large_scope, curr_cfg, set())
            ev_rules = session.applicable_policy_rule_evidence(test_policy, curr_large_scope, curr_cfg, set())
            self.assertEqual(tuple(r.id for r in fast_rules), tuple(r.id for r, _ in ev_rules))
            trans_causes, trans_details = session.diagnose_applicable_rule_transition(
                multi_rule,
                ev_rules[0][1],
                prior_config=prior_cfg,
                curr_config=curr_cfg,
                prior_scope=prior_large_scope,
                curr_scope=curr_large_scope,
                prior_touched=set(),
                curr_touched=set(),
                added=True,
                manifest_changed=False,
            )
            self.assertEqual(trans_causes, many_tsx[:5])
            self.assertEqual(
                trans_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.ui-or-tool"),
            )

    def test_rule_transition_boundary_symlink_override_equivalence_and_reviewability_selectors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "docs/standards/rules/frontend-only.md").write_text(
                "---\n"
                "id: guard.frontend-only\n"
                "title: Frontend Only\n"
                "manifest: AGENTS.md#engineering-quality-policy\n"
                "---\n\n# Frontend Only\nApplies to frontend scope.\n",
                encoding="utf-8",
            )
            agents_path = repo / "AGENTS.md"
            agents_path.write_text(
                agents_path.read_text(encoding="utf-8").replace(
                    "\n```\n<!-- the-guard-policy:end -->",
                    "\n  - id: guard.frontend-only\n"
                    "    severity: block\n"
                    "    scope: [frontend]\n"
                    "    summary: Applies to frontend scope.\n"
                    "    details: docs/standards/rules/frontend-only.md\n"
                    "    checker: review\n"
                    "```\n<!-- the-guard-policy:end -->",
                    1,
                ),
                encoding="utf-8",
            )
            (repo / "docs").mkdir(exist_ok=True)
            (repo / "docs/swift-owner.md").write_text("# Swift Owner\nBaseline.\n", encoding="utf-8")
            (repo / "ios_app").mkdir(exist_ok=True)
            (repo / "ios_app/CLAUDE.md").symlink_to("../docs/swift-owner.md")
            (repo / "ios_app/data.py").write_text("base = 0\n", encoding="utf-8")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["modules"].append({
                "path": "ios_app",
                "layer": "service",
                "role": "iOS application",
                "languages": ["Swift"],
                "dependencies": [],
                "boundary_docs": ["ios_app/CLAUDE.md"],
            })
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add Swift ios_app module with symlinked boundary doc")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            ro_env = {**env, "FAIL_IF_INVOKED": "1"}
            warm = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm.verdict, warm.mode), ("GO", "full"))
            base_main_head = _git(repo, "rev-parse", "main")
            base_topic_head = _git(repo, "rev-parse", "HEAD")

            # 1) Finding #1: Boundary-doc symlink target docs/swift-owner.md in unchanged Swift module
            # activates frontend rule -> attributes docs/swift-owner.md, NOT ios_app directory or config.
            (repo / "docs/swift-owner.md").write_text("# Swift Owner\nUpdated boundary.\n", encoding="utf-8")
            _git(repo, "commit", "-am", "edit symlinked boundary doc of Swift module")
            symlink_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((symlink_plan.mode, symlink_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(symlink_plan.contract_change_causes, ("docs/swift-owner.md",))
            self.assertEqual(symlink_plan.contract_change_details, ("applicable_rules_changed:guard.frontend-only",))

            # Verify resolve_scope_modules also records inferred module-root fallback files.
            (repo / "services/unregistered").mkdir(parents=True, exist_ok=True)
            (repo / "services/unregistered/helper.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "services/unregistered/helper.py")
            _git(repo, "commit", "-m", "add unregistered module-root file")
            inferred_scope = collect_review_scope(repo)
            inferred_cfg = load_config(repo, revision=inferred_scope.head_sha)
            inferred_module_files: dict[str, set[str]] = {}
            inferred_touched, _, _ = resolve_scope_modules(
                repo, inferred_scope, inferred_cfg, revision=inferred_scope.head_sha, module_files=inferred_module_files
            )
            self.assertIn("services/unregistered", inferred_touched)
            self.assertEqual(inferred_module_files["services/unregistered"], {"services/unregistered/helper.py"})
            self.assertEqual(inferred_module_files["ios_app"], {"docs/swift-owner.md"})

            # 2a) Finding #2: Removing frontend override ios_app/** while newly touching ios_app/data.py
            # in an unchanged Swift module matches under BOTH configs -> attributes ios_app/data.py ONLY.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg.setdefault("review", {})["rule_scope_globs"] = {"frontend": ["ios_app/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "add frontend override ios_app/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            _git(repo, "rebase", "main")
            run_architecture_review(repo, env=env, force=True)

            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"].pop("rule_scope_globs", None)
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "remove frontend override ios_app/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "ios_app/data.py").write_text("base = 2\n", encoding="utf-8")
            _git(repo, "commit", "-am", "touch ios_app/data.py after removing equivalent override")
            equiv_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((equiv_remove_plan.mode, equiv_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(equiv_remove_plan.contract_change_causes, ("ios_app/data.py",))
            self.assertEqual(equiv_remove_plan.contract_change_details, ("applicable_rules_changed:guard.frontend-only",))

            # 2b) Reverse equivalent transition: adding frontend override ios_app/** while newly touching
            # ios_app/data.py in an unchanged Swift module also matches under BOTH configs -> ios_app/data.py ONLY.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg.setdefault("review", {})["rule_scope_globs"] = {"frontend": ["ios_app/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "add equivalent frontend override ios_app/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "ios_app/data.py").write_text("base = 3\n", encoding="utf-8")
            _git(repo, "commit", "-am", "touch ios_app/data.py alongside equivalent override addition")
            equiv_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((equiv_add_plan.mode, equiv_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(equiv_add_plan.contract_change_causes, ("ios_app/data.py",))
            self.assertEqual(equiv_add_plan.contract_change_details, ("applicable_rules_changed:guard.frontend-only",))

            # 2c) Effective override removal: prior override web/** excluded existing ios_app/data.py;
            # removing it activates built-in Swift match -> attributes .guard/config.json + review_selector:rule_scope_globs.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg.setdefault("review", {})["rule_scope_globs"] = {"frontend": ["web/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "set narrow frontend override web/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            _git(repo, "rebase", "main")
            (repo / "ios_app/data.py").write_text("base = 4\n", encoding="utf-8")
            _git(repo, "commit", "-am", "touch ios_app/data.py while excluded by web/**")
            run_architecture_review(repo, env=env, force=True)

            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"].pop("rule_scope_globs", None)
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "remove narrow frontend override web/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            effective_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((effective_remove_plan.mode, effective_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(effective_remove_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                effective_remove_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.frontend-only"),
            )

            # 2d) Effective override addition (rule removal): re-adding web/** drops frontend rule on existing ios_app/data.py.
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg.setdefault("review", {})["rule_scope_globs"] = {"frontend": ["web/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "re-add narrow frontend override web/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            effective_drop_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((effective_drop_plan.mode, effective_drop_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(effective_drop_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                effective_drop_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.frontend-only"),
            )

            # 3) Finding #3: Existing branch file services/a/view.tsx (already in changed_files under reviewable_extensions=[".py"])
            # activated solely by adding ".tsx" to reviewable_extensions -> attributes .guard/config.json, NOT view.tsx.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg.setdefault("review", {})["reviewable_extensions"] = [".py"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "restrict reviewable_extensions to .py")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            _git(repo, "rebase", "main")
            (repo / "services/a/view.tsx").write_text("export const View = () => <div />;\n", encoding="utf-8")
            _git(repo, "add", "services/a/view.tsx")
            _git(repo, "commit", "-m", "add view.tsx while .tsx is not reviewable")
            run_architecture_review(repo, env=env, force=True)
            prior_ext_session = load_review_session(repo)
            assert prior_ext_session is not None

            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["reviewable_extensions"] = [".py", ".tsx"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "add .tsx to reviewable_extensions")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            ext_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((ext_add_plan.mode, ext_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(ext_add_plan.contract_change_causes, (".guard/config.json",))
            self.assertIn("new_reviewable_files_in_prior_diff", ext_add_plan.contract_change_details)
            self.assertIn("review_selector:reviewable_extensions", ext_add_plan.contract_change_details)
            self.assertIn("applicable_rules_changed:guard.frontend-only", ext_add_plan.contract_change_details)

            # Verify second invalidation consumer also attributes reviewability inclusion to .guard/config.json.
            ext_scope = collect_review_scope(repo)
            ext_cfg = load_config(repo, revision=ext_scope.head_sha)
            ext_pol = load_policy(repo, revision=ext_scope.head_sha, config=ext_cfg)
            engine_ext_inv = _evaluate_session_contract_invalidation(
                repo,
                ext_scope,
                ext_cfg,
                ext_pol,
                prior_ext_session,
                session_contract_digest=prior_ext_session.session_contract_digest,
                receipt_contract_changed=True,
            )
            self.assertEqual(engine_ext_inv.causes, (".guard/config.json",))
            self.assertIn("new_reviewable_files_in_prior_diff", engine_ext_inv.details)
            self.assertIn("review_selector:reviewable_extensions", engine_ext_inv.details)

            # Reverse: removing .tsx from reviewable_extensions while view.tsx stays in changed_files -> .guard/config.json.
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["reviewable_extensions"] = [".py"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "remove .tsx from reviewable_extensions")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            ext_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((ext_remove_plan.mode, ext_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(ext_remove_plan.contract_change_causes, (".guard/config.json",))
            self.assertIn("removed_reviewable_files_in_curr_diff", ext_remove_plan.contract_change_details)
            self.assertIn("review_selector:reviewable_extensions", ext_remove_plan.contract_change_details)
            self.assertIn("applicable_rules_changed:guard.frontend-only", ext_remove_plan.contract_change_details)

    def test_reviewability_symlink_retarget_mixed_selectors_and_disjoint_rule_scope_globs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "docs/standards/rules/frontend-only.md").write_text(
                "---\n"
                "id: guard.frontend-only\n"
                "title: Frontend Only\n"
                "manifest: AGENTS.md#engineering-quality-policy\n"
                "---\n\n# Frontend Only\nApplies to frontend scope.\n",
                encoding="utf-8",
            )
            (repo / "docs/standards/rules/tool-only.md").write_text(
                "---\n"
                "id: guard.tool-only\n"
                "title: Tool Only\n"
                "manifest: AGENTS.md#engineering-quality-policy\n"
                "---\n\n# Tool Only\nApplies to tool scope.\n",
                encoding="utf-8",
            )
            agents_path = repo / "AGENTS.md"
            agents_path.write_text(
                agents_path.read_text(encoding="utf-8").replace(
                    "\n```\n<!-- the-guard-policy:end -->",
                    "\n  - id: guard.frontend-only\n"
                    "    severity: block\n"
                    "    scope: [frontend]\n"
                    "    summary: Applies to frontend scope.\n"
                    "    details: docs/standards/rules/frontend-only.md\n"
                    "    checker: review\n"
                    "  - id: guard.tool-only\n"
                    "    severity: block\n"
                    "    scope: [tool]\n"
                    "    summary: Applies to tool scope.\n"
                    "    details: docs/standards/rules/tool-only.md\n"
                    "    checker: review\n"
                    "```\n<!-- the-guard-policy:end -->",
                    1,
                ),
                encoding="utf-8",
            )
            (repo / "docs").mkdir(exist_ok=True)
            (repo / "docs/swift-owner.md").write_text("# Swift Owner\nBaseline.\n", encoding="utf-8")
            (repo / "docs/other-owner.md").write_text("# Other Owner\nBaseline.\n", encoding="utf-8")
            (repo / "ios_app").mkdir(exist_ok=True)
            (repo / "ios_app/CLAUDE.md").symlink_to("../docs/other-owner.md")
            (repo / "ios_app/data.py").write_text("base = 0\n", encoding="utf-8")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["modules"].append({
                "path": "ios_app",
                "layer": "service",
                "role": "iOS application",
                "languages": ["Swift"],
                "dependencies": [],
                "boundary_docs": ["ios_app/CLAUDE.md"],
            })
            cfg.setdefault("review", {})["rule_scope_globs"] = {"tool": ["tools/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add Swift ios_app module and tool rule")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            ro_env = {**env, "FAIL_IF_INVOKED": "1"}
            base_main_head = _git(repo, "rev-parse", "main")
            base_topic_head = _git(repo, "rev-parse", "HEAD")

            # 1a) Upstream symlink retargeting with unchanged .guard/config.json:
            # ios_app/CLAUDE.md retargeted to already-edited docs/swift-owner.md activates Swift/frontend rule
            # -> attributes ios_app/CLAUDE.md (NEVER .guard/config.json) in BOTH invalidation consumers.
            (repo / "docs/swift-owner.md").write_text("# Swift Owner\nTopic edit.\n", encoding="utf-8")
            _git(repo, "commit", "-am", "edit non-reviewable docs/swift-owner.md")
            warm_symlink = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm_symlink.verdict, warm_symlink.mode), ("GO", "full"))
            prior_retarget_session = load_review_session(repo)
            assert prior_retarget_session is not None

            _git(repo, "switch", "main")
            (repo / "ios_app/CLAUDE.md").unlink()
            (repo / "ios_app/CLAUDE.md").symlink_to("../docs/swift-owner.md")
            _git(repo, "commit", "-am", "retarget ios_app/CLAUDE.md to docs/swift-owner.md")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            retarget_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((retarget_add_plan.mode, retarget_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(retarget_add_plan.contract_change_causes, ("ios_app/CLAUDE.md",))
            self.assertEqual(
                retarget_add_plan.contract_change_details,
                ("new_reviewable_files_in_prior_diff", "applicable_rules_changed:guard.frontend-only"),
            )

            retarget_scope = collect_review_scope(repo)
            retarget_cfg = load_config(repo, revision=retarget_scope.head_sha)
            retarget_pol = load_policy(repo, revision=retarget_scope.head_sha, config=retarget_cfg)
            retarget_engine_inv = _evaluate_session_contract_invalidation(
                repo,
                retarget_scope,
                retarget_cfg,
                retarget_pol,
                prior_retarget_session,
                session_contract_digest=prior_retarget_session.session_contract_digest,
                receipt_contract_changed=True,
            )
            self.assertEqual(retarget_engine_inv.causes, ("ios_app/CLAUDE.md",))
            self.assertEqual(
                retarget_engine_inv.details,
                ("new_reviewable_files_in_prior_diff", "applicable_rules_changed:guard.frontend-only"),
            )

            # Reverse: retargeting ios_app/CLAUDE.md away from docs/swift-owner.md with unchanged config
            # -> attributes ios_app/CLAUDE.md (NEVER .guard/config.json).
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            (repo / "ios_app/CLAUDE.md").unlink()
            (repo / "ios_app/CLAUDE.md").symlink_to("../docs/other-owner.md")
            _git(repo, "commit", "-am", "retarget ios_app/CLAUDE.md back to docs/other-owner.md")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            retarget_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((retarget_remove_plan.mode, retarget_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(retarget_remove_plan.contract_change_causes, ("ios_app/CLAUDE.md",))
            self.assertEqual(
                retarget_remove_plan.contract_change_details,
                ("removed_reviewable_files_in_curr_diff", "applicable_rules_changed:guard.frontend-only"),
            )

            # 1b) Mixed relevant + unrelated reviewability selector edits:
            # changing reviewable_extensions (adds .tsx) alongside unrelated extra_reviewable_paths,
            # reviewable_prefixes, and operational_ledgers emits ONLY review_selector:reviewable_extensions.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["reviewable_extensions"] = [".py"]
            cfg["review"]["extra_reviewable_paths"] = ["docs/old/**"]
            cfg["review"]["reviewable_prefixes"] = ["docs/old-prefix/"]
            cfg["review"]["operational_ledgers"] = ["CHANGELOG.md"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "set baseline mixed reviewability selectors")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            _git(repo, "rebase", "main")
            (repo / "services/a/view.tsx").write_text("export const View = () => <div />;\n", encoding="utf-8")
            _git(repo, "add", "services/a/view.tsx")
            _git(repo, "commit", "-m", "add view.tsx while .tsx is excluded")
            run_architecture_review(repo, env=env, force=True)
            prior_mixed_session = load_review_session(repo)
            assert prior_mixed_session is not None

            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["reviewable_extensions"] = [".py", ".tsx"]
            cfg["review"]["extra_reviewable_paths"] = ["docs/tmp/**"]
            cfg["review"]["reviewable_prefixes"] = ["docs/tmp-prefix/"]
            cfg["review"]["operational_ledgers"] = ["CHANGELOG.md", "docs/tmp-ledger.md"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "add .tsx plus unrelated reviewability selectors")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            mixed_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((mixed_add_plan.mode, mixed_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(mixed_add_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                mixed_add_plan.contract_change_details,
                (
                    "new_reviewable_files_in_prior_diff",
                    "review_selector:reviewable_extensions",
                    "applicable_rules_changed:guard.frontend-only",
                ),
            )

            mixed_scope = collect_review_scope(repo)
            mixed_cfg = load_config(repo, revision=mixed_scope.head_sha)
            mixed_pol = load_policy(repo, revision=mixed_scope.head_sha, config=mixed_cfg)
            mixed_engine_inv = _evaluate_session_contract_invalidation(
                repo,
                mixed_scope,
                mixed_cfg,
                mixed_pol,
                prior_mixed_session,
                session_contract_digest=prior_mixed_session.session_contract_digest,
                receipt_contract_changed=True,
            )
            self.assertEqual(mixed_engine_inv.causes, (".guard/config.json",))
            self.assertEqual(
                mixed_engine_inv.details,
                (
                    "new_reviewable_files_in_prior_diff",
                    "review_selector:reviewable_extensions",
                    "applicable_rules_changed:guard.frontend-only",
                ),
            )

            # Removal direction with unrelated selector edit: still emits ONLY review_selector:reviewable_extensions.
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["reviewable_extensions"] = [".py"]
            cfg["review"]["extra_reviewable_paths"] = ["docs/other-tmp/**"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "remove .tsx plus unrelated extra_reviewable_paths edit")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            mixed_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((mixed_remove_plan.mode, mixed_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(mixed_remove_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                mixed_remove_plan.contract_change_details,
                (
                    "removed_reviewable_files_in_curr_diff",
                    "review_selector:reviewable_extensions",
                    "applicable_rules_changed:guard.frontend-only",
                ),
            )

            # 2a) Disjoint rule_scope_globs addition with simultaneous new file:
            # prior has scripts/helper.py under tool=tools/**; upstream changes tool to scripts/**
            # AND branch simultaneously adds tools/run.py -> attributes .guard/config.json + review_selector:rule_scope_globs.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            (repo / "scripts").mkdir(exist_ok=True)
            (repo / "scripts/helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            _git(repo, "add", "scripts/helper.py")
            _git(repo, "commit", "-m", "add scripts/helper.py under tools/** selector")
            run_architecture_review(repo, env=env, force=True)

            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["scripts/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "switch tool selector from tools/** to scripts/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "tools").mkdir(exist_ok=True)
            (repo / "tools/run.py").write_text("RUN = 1\n", encoding="utf-8")
            _git(repo, "add", "tools/run.py")
            _git(repo, "commit", "-m", "add tools/run.py alongside selector switch")

            disjoint_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((disjoint_add_plan.mode, disjoint_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(disjoint_add_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                disjoint_add_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.tool-only"),
            )

            # 2b) Disjoint rule_scope_globs removal mirror:
            # prior has scripts/helper.py + tools/run.py under tool=scripts/** (applicable via scripts/helper.py);
            # upstream switches tool back to tools/** AND branch removes tools/run.py -> .guard/config.json + review_selector:rule_scope_globs.
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["tools/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "switch tool selector back to tools/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            _git(repo, "rm", "tools/run.py")
            _git(repo, "commit", "-m", "remove tools/run.py alongside selector switch back")

            disjoint_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((disjoint_remove_plan.mode, disjoint_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(disjoint_remove_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                disjoint_remove_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.tool-only"),
            )

            # 2c) Partial-overlap widening & narrowing with simultaneous file change:
            # widening tools/** -> [tools/**, scripts/**] + adding tools/run.py attributes BOTH .guard/config.json and tools/run.py.
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["tools/**", "scripts/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "widen tool selector to tools/** and scripts/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "tools").mkdir(exist_ok=True)
            (repo / "tools/run.py").write_text("RUN = 2\n", encoding="utf-8")
            _git(repo, "add", "tools/run.py")
            _git(repo, "commit", "-m", "add tools/run.py alongside selector widening")

            partial_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((partial_add_plan.mode, partial_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(partial_add_plan.contract_change_causes, (".guard/config.json", "tools/run.py"))
            self.assertEqual(
                partial_add_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.tool-only"),
            )

            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["tools/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "narrow tool selector back to tools/**")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            _git(repo, "rm", "tools/run.py")
            _git(repo, "commit", "-m", "remove tools/run.py alongside selector narrowing")

            partial_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((partial_remove_plan.mode, partial_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(partial_remove_plan.contract_change_causes, (".guard/config.json", "tools/run.py"))
            self.assertEqual(
                partial_remove_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.tool-only"),
            )

    def test_reviewability_paired_contexts_batched_hops_module_globs_and_unrestricted_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "docs/standards/rules/frontend-only.md").write_text(
                "---\n"
                "id: guard.frontend-only\n"
                "title: Frontend Only\n"
                "manifest: AGENTS.md#engineering-quality-policy\n"
                "---\n\n# Frontend Only\nApplies to frontend scope.\n",
                encoding="utf-8",
            )
            (repo / "docs/standards/rules/tool-only.md").write_text(
                "---\n"
                "id: guard.tool-only\n"
                "title: Tool Only\n"
                "manifest: AGENTS.md#engineering-quality-policy\n"
                "---\n\n# Tool Only\nApplies to tool scope.\n",
                encoding="utf-8",
            )
            agents_path = repo / "AGENTS.md"
            agents_path.write_text(
                agents_path.read_text(encoding="utf-8").replace(
                    "\n```\n<!-- the-guard-policy:end -->",
                    "\n  - id: guard.frontend-only\n"
                    "    severity: block\n"
                    "    scope: [frontend]\n"
                    "    summary: Applies to frontend scope.\n"
                    "    details: docs/standards/rules/frontend-only.md\n"
                    "    checker: review\n"
                    "  - id: guard.tool-only\n"
                    "    severity: block\n"
                    "    scope: [tool]\n"
                    "    summary: Applies to tool scope.\n"
                    "    details: docs/standards/rules/tool-only.md\n"
                    "    checker: review\n"
                    "```\n<!-- the-guard-policy:end -->",
                    1,
                ),
                encoding="utf-8",
            )
            (repo / "docs").mkdir(exist_ok=True)
            (repo / "docs/swift-owner.md").write_text("# Swift Owner\nBaseline.\n", encoding="utf-8")
            (repo / "docs/other-owner.md").write_text("# Other Owner\nBaseline.\n", encoding="utf-8")
            (repo / "docs/ext-link.md").symlink_to("other-owner.md")
            (repo / "ios_app").mkdir(exist_ok=True)
            (repo / "ios_app/data.py").write_text("base = 0\n", encoding="utf-8")
            (repo / "services/orders-app").mkdir(parents=True, exist_ok=True)
            (repo / "services/orders-app/README.md").write_text("# Orders App\n", encoding="utf-8")
            (repo / "services/orders-app/run.py").write_text("RUN = 0\n", encoding="utf-8")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["modules"].extend([
                {
                    "path": "ios_app",
                    "layer": "service",
                    "role": "iOS application",
                    "languages": ["Swift"],
                    "dependencies": [],
                    "boundary_docs": ["docs/ext-link.md"],
                },
                {
                    "path": "services/orders-app",
                    "layer": "service",
                    "role": "Orders application",
                    "languages": ["Python"],
                    "dependencies": [],
                    "boundary_docs": ["services/orders-app/README.md"],
                },
            ])
            cfg.setdefault("review", {})["rule_scope_globs"] = {"tool": ["tools/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add ios_app external boundary symlink, orders-app module, and tool rule")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            ro_env = {**env, "FAIL_IF_INVOKED": "1"}
            base_main_head = _git(repo, "rev-parse", "main")
            base_topic_head = _git(repo, "rev-parse", "HEAD")

            # 1) Finding #1: Cross-revision declaration restoration & withdrawal when merge_base still declares docs/ext-link.md.
            # Remove boundary_docs declaration on topic, retarget docs/ext-link.md -> swift-owner.md, edit docs/swift-owner.md.
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            for mod in cfg["topology"]["modules"]:
                if mod["path"] == "ios_app":
                    mod["boundary_docs"] = []
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            (repo / "docs/ext-link.md").unlink()
            (repo / "docs/ext-link.md").symlink_to("swift-owner.md")
            (repo / "docs/swift-owner.md").write_text("# Swift Owner\nEdited while undeclared.\n", encoding="utf-8")
            _git(repo, "commit", "-am", "withdraw ext-link declaration and retarget to edited swift-owner")
            warm_decl = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm_decl.verdict, warm_decl.mode), ("GO", "full"))
            prior_decl_scope = collect_review_scope(repo)
            prior_decl_cfg = load_config(repo, revision=prior_decl_scope.head_sha)
            self.assertNotIn("docs/swift-owner.md", prior_decl_scope.reviewable_files)

            # Restore ONLY the boundary_docs declaration (symlink docs/ext-link.md is unchanged between heads).
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            for mod in cfg["topology"]["modules"]:
                if mod["path"] == "ios_app":
                    mod["boundary_docs"] = ["docs/ext-link.md"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "restore ext-link boundary_docs declaration")

            curr_decl_scope = collect_review_scope(repo)
            curr_decl_cfg = load_config(repo, revision=curr_decl_scope.head_sha)
            self.assertIn("docs/swift-owner.md", curr_decl_scope.reviewable_files)
            restore_diag = diagnose_reviewability_changes(
                repo, prior_decl_scope, prior_decl_cfg, curr_decl_scope, curr_decl_cfg
            )
            self.assertEqual(restore_diag.changes["docs/swift-owner.md"].causes, (".guard/config.json",))
            restore_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((restore_plan.mode, restore_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(restore_plan.contract_change_causes, (".guard/config.json",))
            self.assertIn("new_reviewable_files_in_prior_diff", restore_plan.contract_change_details)
            self.assertIn("applicable_rules_changed:guard.frontend-only", restore_plan.contract_change_details)

            # Withdrawal mirror: warm review while declared, then withdraw ONLY the declaration (merge_base still declares it).
            run_architecture_review(repo, env=env, force=True)
            prior_withdraw_scope = collect_review_scope(repo)
            prior_withdraw_cfg = load_config(repo, revision=prior_withdraw_scope.head_sha)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            for mod in cfg["topology"]["modules"]:
                if mod["path"] == "ios_app":
                    mod["boundary_docs"] = []
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "withdraw ext-link boundary_docs declaration again")

            curr_withdraw_scope = collect_review_scope(repo)
            curr_withdraw_cfg = load_config(repo, revision=curr_withdraw_scope.head_sha)
            withdraw_diag = diagnose_reviewability_changes(
                repo, prior_withdraw_scope, prior_withdraw_cfg, curr_withdraw_scope, curr_withdraw_cfg
            )
            self.assertEqual(withdraw_diag.changes["docs/swift-owner.md"].causes, (".guard/config.json",))
            withdraw_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((withdraw_plan.mode, withdraw_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(withdraw_plan.contract_change_causes, (".guard/config.json",))
            self.assertIn("removed_reviewable_files_in_curr_diff", withdraw_plan.contract_change_details)
            self.assertIn("applicable_rules_changed:guard.frontend-only", withdraw_plan.contract_change_details)

            # 2) Finding #2: Batched counterpart-hop lookups keep Git subprocess count O(1) from N=1 to N=5 symlinks.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["blueprint_globs"] = ["docs/plans/*.md"]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            (repo / "notes").mkdir(exist_ok=True)
            for idx in range(5):
                (repo / f"notes/doc_{idx}.txt").write_text(f"base {idx}\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "enable blueprint_globs and add baseline notes")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            _git(repo, "rebase", "main")
            for idx in range(5):
                (repo / f"notes/doc_{idx}.txt").write_text(f"edited {idx}\n", encoding="utf-8")
            _git(repo, "commit", "-am", "edit 5 non-reviewable note files")
            prior_batch_scope = collect_review_scope(repo)
            prior_batch_cfg = load_config(repo, revision=prior_batch_scope.head_sha)
            prior_batch_base_cfg = load_config(repo, revision=prior_batch_scope.merge_base, allow_historical=True)

            _git(repo, "switch", "main")
            (repo / "docs/plans").mkdir(parents=True, exist_ok=True)
            (repo / "docs/plans/link_0.md").symlink_to("../../notes/doc_0.txt")
            _git(repo, "add", "docs/plans/link_0.md")
            _git(repo, "commit", "-m", "introduce 1 blueprint symlink")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            scope_n1 = collect_review_scope(repo)
            cfg_n1 = load_config(repo, revision=scope_n1.head_sha)
            base_cfg_n1 = load_config(repo, revision=scope_n1.merge_base, allow_historical=True)

            real_run = subprocess.run
            with mock.patch("subprocess.run", wraps=real_run) as run_spy_n1:
                diag_n1 = diagnose_reviewability_changes(
                    repo,
                    prior_batch_scope,
                    prior_batch_cfg,
                    scope_n1,
                    cfg_n1,
                    prior_base_config=prior_batch_base_cfg,
                    curr_base_config=base_cfg_n1,
                )
            git_calls_n1 = run_spy_n1.call_count
            self.assertEqual(diag_n1.changes["notes/doc_0.txt"].causes, ("docs/plans/link_0.md",))

            _git(repo, "switch", "main")
            for idx in range(1, 5):
                (repo / f"docs/plans/link_{idx}.md").symlink_to(f"../../notes/doc_{idx}.txt")
            _git(repo, "add", "docs/plans")
            _git(repo, "commit", "-m", "introduce 4 more blueprint symlinks (total 5)")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            scope_n5 = collect_review_scope(repo)
            cfg_n5 = load_config(repo, revision=scope_n5.head_sha)
            base_cfg_n5 = load_config(repo, revision=scope_n5.merge_base, allow_historical=True)

            with mock.patch("subprocess.run", wraps=real_run) as run_spy_n5:
                diag_n5 = diagnose_reviewability_changes(
                    repo,
                    prior_batch_scope,
                    prior_batch_cfg,
                    scope_n5,
                    cfg_n5,
                    prior_base_config=prior_batch_base_cfg,
                    curr_base_config=base_cfg_n5,
                )
            git_calls_n5 = run_spy_n5.call_count
            for idx in range(5):
                self.assertEqual(diag_n5.changes[f"notes/doc_{idx}.txt"].causes, (f"docs/plans/link_{idx}.md",))
            self.assertEqual(git_calls_n5, git_calls_n1)

            # 3) Finding #3: Glob matches against module directories expand via module_files in BOTH directions.
            # 3a) services/*/run.py -> services/*-app while newly touching services/orders-app/run.py -> file ONLY.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["services/*/run.py"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "set tool selector to services/*/run.py")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            _git(repo, "rebase", "main")
            run_architecture_review(repo, env=env, force=True)

            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["services/*-app"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "switch tool selector to module glob services/*-app")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "services/orders-app/run.py").write_text("RUN = 1\n", encoding="utf-8")
            _git(repo, "commit", "-am", "touch services/orders-app/run.py")

            mod_glob_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((mod_glob_add_plan.mode, mod_glob_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(mod_glob_add_plan.contract_change_causes, ("services/orders-app/run.py",))
            self.assertEqual(mod_glob_add_plan.contract_change_details, ("applicable_rules_changed:guard.tool-only",))

            # 3b) Removal mirror: prior has services/orders-app/run.py under services/*-app;
            # switch back to services/*/run.py AND revert services/orders-app/run.py -> file ONLY.
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["services/*/run.py"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "switch tool selector back to services/*/run.py")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "services/orders-app/run.py").write_text("RUN = 0\n", encoding="utf-8")
            _git(repo, "commit", "-am", "revert services/orders-app/run.py")

            mod_glob_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((mod_glob_remove_plan.mode, mod_glob_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(mod_glob_remove_plan.contract_change_causes, ("services/orders-app/run.py",))
            self.assertEqual(mod_glob_remove_plan.contract_change_details, ("applicable_rules_changed:guard.tool-only",))

            # 3c) Reverse addition: services/*-app -> services/*/run.py while newly touching services/orders-app/run.py -> file ONLY.
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["services/*-app"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "set tool selector to services/*-app")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            run_architecture_review(repo, env=env, force=True)

            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["services/*/run.py"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "switch tool selector to services/*/run.py")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "services/orders-app/run.py").write_text("RUN = 2\n", encoding="utf-8")
            _git(repo, "commit", "-am", "touch services/orders-app/run.py under services/*/run.py")

            mod_glob_rev_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((mod_glob_rev_plan.mode, mod_glob_rev_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(mod_glob_rev_plan.contract_change_causes, ("services/orders-app/run.py",))
            self.assertEqual(mod_glob_rev_plan.contract_change_details, ("applicable_rules_changed:guard.tool-only",))

            # 4) Finding #4: Unrestricted tag partial overlap in BOTH directions.
            # 4a) Removing tools/** override (becoming unrestricted) while simultaneously adding tools/run.py
            # on a branch with existing scripts/helper.py -> preserves .guard/config.json + review_selector:rule_scope_globs.
            _git(repo, "switch", "main")
            _git(repo, "reset", "--hard", base_main_head)
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "reset", "--hard", base_topic_head)
            (repo / "scripts").mkdir(exist_ok=True)
            (repo / "scripts/helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            _git(repo, "add", "scripts/helper.py")
            _git(repo, "commit", "-m", "add scripts/helper.py under tools/** selector")
            run_architecture_review(repo, env=env, force=True)

            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"].pop("rule_scope_globs", None)
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "remove tools/** override so tool tag is unrestricted")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "tools").mkdir(exist_ok=True)
            (repo / "tools/run.py").write_text("RUN = 1\n", encoding="utf-8")
            _git(repo, "add", "tools/run.py")
            _git(repo, "commit", "-m", "add tools/run.py alongside unrestricted tool transition")

            unrestricted_add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((unrestricted_add_plan.mode, unrestricted_add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(unrestricted_add_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                unrestricted_add_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.tool-only"),
            )

            # 4b) Symmetric direction: adding tools/** override (leaving unrestricted) while simultaneously
            # removing tools/run.py on a branch keeping scripts/helper.py -> .guard/config.json + review_selector:rule_scope_globs.
            run_architecture_review(repo, env=env, force=True)
            _git(repo, "switch", "main")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["tools/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "re-add tools/** override restricting tool tag")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            _git(repo, "rm", "tools/run.py")
            _git(repo, "commit", "-m", "remove tools/run.py alongside tools/** restriction")

            unrestricted_remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((unrestricted_remove_plan.mode, unrestricted_remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertEqual(unrestricted_remove_plan.contract_change_causes, (".guard/config.json",))
            self.assertEqual(
                unrestricted_remove_plan.contract_change_details,
                ("review_selector:rule_scope_globs", "applicable_rules_changed:guard.tool-only"),
            )

    def test_module_symlink_retarget_to_existing_reviewable_doc_with_unrelated_scope_glob_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            (repo / "docs/standards/rules/tool-only.md").write_text(
                "---\n"
                "id: guard.tool-only\n"
                "title: Tool Only\n"
                "manifest: AGENTS.md#engineering-quality-policy\n"
                "---\n\n# Tool Only\nApplies to tool scope.\n",
                encoding="utf-8",
            )
            agents_path = repo / "AGENTS.md"
            agents_path.write_text(
                agents_path.read_text(encoding="utf-8").replace(
                    "\n```\n<!-- the-guard-policy:end -->",
                    "\n  - id: guard.tool-only\n"
                    "    severity: block\n"
                    "    scope: [tool]\n"
                    "    summary: Applies to tool scope.\n"
                    "    details: docs/standards/rules/tool-only.md\n"
                    "    checker: review\n"
                    "```\n<!-- the-guard-policy:end -->",
                    1,
                ),
                encoding="utf-8",
            )
            (repo / "docs").mkdir(exist_ok=True)
            (repo / "docs/shared.md").write_text("# Shared\nBaseline.\n", encoding="utf-8")
            (repo / "docs/other.md").write_text("# Other\nBaseline.\n", encoding="utf-8")
            (repo / "services/orders-app").mkdir(parents=True, exist_ok=True)
            (repo / "services/orders-app/run.py").write_text("RUN = 0\n", encoding="utf-8")
            (repo / "services/orders-app/CLAUDE.md").symlink_to("../../docs/other.md")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["modules"].append({
                "path": "services/orders-app",
                "layer": "service",
                "role": "Orders application",
                "languages": ["Python"],
                "dependencies": [],
                "boundary_docs": ["services/orders-app/CLAUDE.md"],
            })
            cfg.setdefault("review", {})["extra_reviewable_paths"] = ["docs/shared.md"]
            cfg["review"]["rule_scope_globs"] = {"tool": ["services/*-app"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add orders-app symlinked CLAUDE.md and extra_reviewable_paths docs/shared.md")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "docs/shared.md").write_text("# Shared\nEdited on branch.\n", encoding="utf-8")
            _git(repo, "commit", "-am", "edit already-reviewable docs/shared.md")

            ro_env = {**env, "FAIL_IF_INVOKED": "1"}
            warm_add = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm_add.verdict, warm_add.mode), ("GO", "full"))
            prior_add_session = load_review_session(repo)
            assert prior_add_session is not None

            # 1) Adding unrelated scripts/** glob alongside services/*-app while upstream retargets
            # services/orders-app/CLAUDE.md -> docs/shared.md must NOT blame .guard/config.json or rule_scope_globs.
            _git(repo, "switch", "main")
            (repo / "services/orders-app/CLAUDE.md").unlink()
            (repo / "services/orders-app/CLAUDE.md").symlink_to("../../docs/shared.md")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["services/*-app", "scripts/**"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "retarget orders-app CLAUDE.md to docs/shared.md and add scripts/** glob")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            add_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((add_plan.mode, add_plan.full_review_reason), ("full", "contract_changed"))
            self.assertNotIn(".guard/config.json", add_plan.contract_change_causes)
            self.assertNotIn("review_selector:rule_scope_globs", add_plan.contract_change_details)
            self.assertEqual(add_plan.contract_change_causes, ("docs/shared.md",))
            self.assertEqual(add_plan.contract_change_details, ("applicable_rules_changed:guard.tool-only",))

            add_scope = collect_review_scope(repo)
            add_cfg = load_config(repo, revision=add_scope.head_sha)
            add_pol = load_policy(repo, revision=add_scope.head_sha, config=add_cfg)
            add_engine_inv = _evaluate_session_contract_invalidation(
                repo,
                add_scope,
                add_cfg,
                add_pol,
                prior_add_session,
                session_contract_digest=prior_add_session.session_contract_digest,
                receipt_contract_changed=True,
            )
            self.assertNotIn(".guard/config.json", add_engine_inv.causes)
            self.assertNotIn("review_selector:rule_scope_globs", add_engine_inv.details)
            self.assertEqual(add_engine_inv.causes, ("docs/shared.md",))
            self.assertEqual(add_engine_inv.details, ("applicable_rules_changed:guard.tool-only",))

            # 2) Mirror: removing unrelated scripts/** glob while upstream retargets
            # services/orders-app/CLAUDE.md back to docs/other.md must NOT blame .guard/config.json or rule_scope_globs.
            warm_remove = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((warm_remove.verdict, warm_remove.mode), ("GO", "full"))
            prior_remove_session = load_review_session(repo)
            assert prior_remove_session is not None

            _git(repo, "switch", "main")
            (repo / "services/orders-app/CLAUDE.md").unlink()
            (repo / "services/orders-app/CLAUDE.md").symlink_to("../../docs/other.md")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"]["rule_scope_globs"] = {"tool": ["services/*-app"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "retarget orders-app CLAUDE.md back to docs/other.md and remove scripts/** glob")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            remove_plan = plan_architecture_review(repo, env=ro_env)
            self.assertEqual((remove_plan.mode, remove_plan.full_review_reason), ("full", "contract_changed"))
            self.assertNotIn(".guard/config.json", remove_plan.contract_change_causes)
            self.assertNotIn("review_selector:rule_scope_globs", remove_plan.contract_change_details)
            self.assertEqual(remove_plan.contract_change_causes, ("docs/shared.md",))
            self.assertEqual(remove_plan.contract_change_details, ("applicable_rules_changed:guard.tool-only",))

            remove_scope = collect_review_scope(repo)
            remove_cfg = load_config(repo, revision=remove_scope.head_sha)
            remove_pol = load_policy(repo, revision=remove_scope.head_sha, config=remove_cfg)
            remove_engine_inv = _evaluate_session_contract_invalidation(
                repo,
                remove_scope,
                remove_cfg,
                remove_pol,
                prior_remove_session,
                session_contract_digest=prior_remove_session.session_contract_digest,
                receipt_contract_changed=True,
            )
            self.assertNotIn(".guard/config.json", remove_engine_inv.causes)
            self.assertNotIn("review_selector:rule_scope_globs", remove_engine_inv.details)
            self.assertEqual(remove_engine_inv.causes, ("docs/shared.md",))
            self.assertEqual(remove_engine_inv.details, ("applicable_rules_changed:guard.tool-only",))

    def test_rebase_upstream_blueprint_drift_resumes_incrementally_instead_of_full(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"] = {"blueprint_globs": ["docs/plans/*.md"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            (repo / "docs/plans").mkdir(parents=True, exist_ok=True)
            (repo / "docs/plans/feature.md").write_text(
                "# Feature Blueprint\nSection A: baseline\n\n\n\nSection B: v1\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".guard/config.json", "docs/plans/feature.md")
            _git(repo, "commit", "-m", "add baseline task blueprint")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            (repo / "docs/plans/feature.md").write_text(
                "# Feature Blueprint\nSection A: baseline\n\n\n\nSection B: branch edit\n",
                encoding="utf-8",
            )
            _git(repo, "commit", "-am", "branch edits Section B of blueprint")
            first = run_architecture_review(repo, env=env, force=True)
            self.assertEqual((first.mode, first.verdict), ("full", "GO"))
            prior = load_review_session(repo)
            assert prior is not None
            self.assertIn("docs/plans/feature.md", prior.task_blueprint_anchors)

            # Upstream edits Section A cleanly; branch rebases keeping identical patch_digest
            # and identical receipt contract_digest (blueprint is outside contract_digest).
            _git(repo, "switch", "main")
            (repo / "docs/plans/feature.md").write_text(
                "# Feature Blueprint\nSection A: UPSTREAM_BLUEPRINT_CHANGE\n\n\n\nSection B: v1\n",
                encoding="utf-8",
            )
            _git(repo, "commit", "-am", "upstream edits Section A of blueprint")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            rebased = collect_review_scope(repo)
            self.assertEqual(rebased.patch_digest, first.patch_digest)
            rebased_cfg = load_config(repo, revision=rebased.head_sha)
            rebased_pol = load_policy(repo, revision=rebased.head_sha, config=rebased_cfg)
            self.assertEqual(
                compute_review_contract_digest(
                    rebased_pol, rebased_cfg, repo_root=repo, revision=rebased.head_sha, scope=rebased
                ),
                prior.contract_digest,
            )
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased, persist=False))

            plan = plan_architecture_review(repo, env=env)
            self.assertEqual((plan.mode, plan.full_review_reason), ("incremental", ""))

            second = run_architecture_review(repo, env=env)
            self.assertEqual((second.mode, second.verdict), ("incremental", "GO"))
            meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual(meta["resume_session_id"], first.session_id)
            self.assertEqual(meta["effort"], "medium")
            prompt_text = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn("## Updated Task Blueprints", prompt_text)
            self.assertIn("UPSTREAM_BLUEPRINT_CHANGE", prompt_text)

    def test_same_head_contract_refresh_resumes_with_delta_and_fails_closed_without_delta(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, first = self._start_module_review(Path(td))
            prior = load_review_session(repo)
            assert prior is not None

            # Advance upstream boundary doc and rebase so HEAD moves to H2, then simulate
            # a same-HEAD session whose context_head_sha is still H1 with stale receipt contract.
            _git(repo, "switch", "main")
            (repo / "docs/a-owner.md").write_text("a boundary SAME_HEAD_REFRESH_DELTA\n", encoding="utf-8")
            _git(repo, "commit", "-am", "upstream edits a-owner.md")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            rebased = collect_review_scope(repo)
            self.assertEqual(rebased.patch_digest, first.patch_digest)

            save_review_session(
                repo,
                replace(
                    prior,
                    last_head_sha=rebased.head_sha,
                    merge_base=rebased.merge_base,
                    last_context_head_sha=prior.last_head_sha,
                    last_context_merge_base=prior.merge_base,
                    contract_digest="stale-same-head-contract",
                ),
            )
            plan = plan_architecture_review(repo, env=env)
            self.assertEqual((plan.mode, plan.full_review_reason), ("incremental", ""))
            refreshed = run_architecture_review(repo, env=env)
            self.assertEqual((refreshed.mode, refreshed.verdict), ("incremental", "GO"))
            prompt_text = Path(refreshed.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn("SAME_HEAD_REFRESH_DELTA", prompt_text)

            # Same-HEAD with contract mismatch (and no reusable receipt) but NO inspectable delta
            # (context_head_sha == head_sha) must fail closed to a full review instead of looping incrementally.
            for receipt_file in (repo / ".git/the-guard-receipts").glob("*.json"):
                receipt_file.unlink()
            updated = load_review_session(repo)
            assert updated is not None
            save_review_session(repo, replace(updated, contract_digest="bogus-contract-no-delta"))
            fallback_plan = plan_architecture_review(repo, env=env)
            self.assertEqual((fallback_plan.mode, fallback_plan.full_review_reason), ("full", "contract_changed"))

            # Pure NO-GO re-run on unchanged HEAD without note/contract/blueprint changes stays no_incremental_delta.
            save_review_session(repo, replace(updated, last_verdict="NO-GO"))
            no_delta_plan = plan_architecture_review(repo, env=env)
            self.assertEqual((no_delta_plan.mode, no_delta_plan.full_review_reason), ("full", "no_incremental_delta"))

    def test_incremental_effort_defaults_to_medium_and_restores_high_on_resume_fallback(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, first = self._start_module_review(Path(td))
            first_meta = json.loads(Path(first.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((first.mode, first_meta["effort"]), ("full", "high"))

            # Round 2 incremental uses medium effort by default and records it in meta & index.jsonl.
            (repo / "services/a/main.py").write_text("value = 3\n", encoding="utf-8")
            _git(repo, "commit", "-am", "round 2 incremental")
            second = run_architecture_review(repo, env=env)
            second_meta = json.loads(Path(second.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual((second.mode, second_meta["effort"]), ("incremental", "medium"))
            index_records = [
                json.loads(line)
                for line in (Path(second.log_path).parent / "index.jsonl").read_text().splitlines()
                if line.strip()
            ]
            self.assertEqual(index_records[-1]["effort"], "medium")

            # Round 3: resume fails -> fallback to full automatically restores effort=high.
            (repo / "services/a/main.py").write_text("value = 4\n", encoding="utf-8")
            _git(repo, "commit", "-am", "round 3 resume fallback")
            observed: list[tuple[str, str, str]] = []
            from the_guard.review import engine as review_engine

            orig_invoke = review_engine._invoke_provider

            def _fail_resume_once(*args, **kwargs):
                observed.append((kwargs["mode"], kwargs["effort"], kwargs["full_review_reason"]))
                if kwargs["mode"] == "incremental":
                    raise RuntimeError("session expired")
                return orig_invoke(*args, **kwargs)

            with mock.patch("the_guard.review.engine._invoke_provider", side_effect=_fail_resume_once):
                third = run_architecture_review(repo, env=env)
            self.assertEqual(
                observed,
                [
                    ("incremental", "medium", ""),
                    ("full", "high", "resume_failed"),
                ],
            )
            third_meta = json.loads(Path(third.log_path.replace(".events.jsonl", ".meta.json")).read_text())
            self.assertEqual(
                (third.mode, third_meta["full_review_reason"], third_meta["effort"]),
                ("full", "resume_failed", "high"),
            )

    def test_rebase_same_branch_patch_upstream_anchored_blueprint_edit_resumes_incrementally(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["review"] = {"blueprint_globs": ["docs/plans/*.md"]}
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            (repo / "docs/plans").mkdir(parents=True, exist_ok=True)
            (repo / "docs/plans/anchored.md").write_text(
                "# Anchored Blueprint\nInvariant: v1\n", encoding="utf-8"
            )
            _git(repo, "add", ".guard/config.json", "docs/plans/anchored.md")
            _git(repo, "commit", "-m", "add anchored task blueprint")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")
            # Reference the blueprint via --note without modifying it on the branch so it is
            # already anchored in prior_session.task_blueprint_anchors.
            first = run_architecture_review(
                repo, env=env, force=True, reviewer_note="Check docs/plans/anchored.md"
            )
            self.assertEqual((first.mode, first.verdict), ("full", "GO"))
            prior = load_review_session(repo)
            assert prior is not None
            self.assertIn("docs/plans/anchored.md", prior.task_blueprint_anchors)

            # Upstream edits the already-anchored blueprint; branch rebases with identical patch.
            _git(repo, "switch", "main")
            (repo / "docs/plans/anchored.md").write_text(
                "# Anchored Blueprint\nInvariant: v2_UPSTREAM_ANCHORED_EDIT\n", encoding="utf-8"
            )
            _git(repo, "commit", "-am", "upstream edits already-anchored blueprint")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            rebased = collect_review_scope(repo)
            self.assertEqual(rebased.patch_digest, first.patch_digest)
            self.assertIsNone(resolve_or_carry_forward_receipt(repo, rebased, persist=False))

            # Exercise both last_patch_digest == scope.patch_digest and same_branch_patch == True.
            from the_guard.review.contract import IncrementalReviewScope

            empty_delta = IncrementalReviewScope(
                base_head_sha=prior.last_head_sha,
                target_head_sha=rebased.head_sha,
                changed_files=(),
                reviewable_files=(),
                submodule_changes=(),
                changed_blueprints=(),
            )
            with mock.patch(
                "the_guard.review.engine._collect_branch_delta", return_value=empty_delta
            ):
                plan = plan_architecture_review(repo, env=env)
                self.assertEqual((plan.mode, plan.full_review_reason), ("incremental", ""))
                second = run_architecture_review(repo, env=env)
            self.assertEqual((second.mode, second.verdict), ("incremental", "GO"))
            prompt_text = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn("## Updated Task Blueprints", prompt_text)
            self.assertIn("v2_UPSTREAM_ANCHORED_EDIT", prompt_text)

    def test_cli_compacted_session_restores_static_constraints_on_direct_api_incremental_resume(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, env, _ = self._start_module_review(Path(td))
            _git(repo, "switch", "main")
            cfg_path = repo / ".guard/config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["topology"]["forbidden_patterns"] = [
                {
                    "scope_prefixes": ["services/a"],
                    "literal_or_regex": "UNCHECKED_API_FORBIDDEN_EXPR",
                    "literal": True,
                }
            ]
            cfg["topology"]["exclusive_sql_owners"] = [
                {
                    "table": "jobs_table",
                    "owners": ["services/b/main.py"],
                    "scope_prefixes": ["services/a"],
                }
            ]
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            _git(repo, "commit", "-am", "add scoped static rules for services/a")
            _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            _git(repo, "switch", "topic")
            _git(repo, "rebase", "main")

            # Round 1: verified preflight (CLI path) folds static rules in full prompt.
            preflight1 = evaluate_snapshot_preflight(repo)
            self.assertEqual(preflight1.static_findings, ())
            first = run_architecture_review(
                repo,
                scope=preflight1.scope,
                config=preflight1.config,
                policy=preflight1.policy,
                preflight=preflight1,
                force=True,
                env=env,
            )
            self.assertEqual((first.mode, first.verdict), ("full", "GO"))
            first_prompt = Path(first.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn('"enforced_statically": true', first_prompt)
            self.assertNotIn("UNCHECKED_API_FORBIDDEN_EXPR", first_prompt)
            self.assertNotIn("services/b/main.py", first_prompt)

            # Round 2: new commit in services/a reviewed via direct Python API WITHOUT preflight.
            # Incremental continuation must explicitly supply the scoped static constraints.
            (repo / "services/a/main.py").write_text("value = 99\n", encoding="utf-8")
            _git(repo, "commit", "-am", "round 2 change without preflight")
            second = run_architecture_review(repo, env=env)
            self.assertEqual((second.mode, second.verdict), ("incremental", "GO"))
            second_prompt = Path(second.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertIn(
                "## Scoped Static Topology Constraints (preflight not verified for this revision)",
                second_prompt,
            )
            self.assertIn("UNCHECKED_API_FORBIDDEN_EXPR", second_prompt)
            self.assertIn("services/b/main.py", second_prompt)

            # Round 3: new commit reviewed WITH a clean SnapshotPreflight omits the extra section.
            (repo / "services/a/main.py").write_text("value = 100\n", encoding="utf-8")
            _git(repo, "commit", "-am", "round 3 change with clean preflight")
            preflight3 = evaluate_snapshot_preflight(repo)
            self.assertEqual(preflight3.static_findings, ())
            third = run_architecture_review(
                repo,
                scope=preflight3.scope,
                config=preflight3.config,
                policy=preflight3.policy,
                preflight=preflight3,
                env=env,
            )
            self.assertEqual((third.mode, third.verdict), ("incremental", "GO"))
            third_prompt = Path(third.log_path.replace(".events.jsonl", ".prompt.md")).read_text()
            self.assertNotIn("Scoped Static Topology Constraints", third_prompt)
            self.assertNotIn("UNCHECKED_API_FORBIDDEN_EXPR", third_prompt)
