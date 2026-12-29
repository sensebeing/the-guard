"""Review orchestration: scope, cached evidence, provider execution and session continuation."""

from __future__ import annotations

import math
import os
import sys
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from subprocess import CalledProcessError
from typing import Any

from ..config import GuardConfig, load_config
from ..git_helpers import clean_git_env, git_ok
from ..policy import Policy, load_policy
from ..topology import check_contract_drift, run_topology_guard
from .contract import (
    BlockingFinding,
    ReviewOutput,
    ReviewScope,
    ReviewShard,
    SnapshotPreflight,
    validate_review_output,
)
from .documents import (
    changed_task_blueprints,
    effective_task_blueprint_paths,
    merge_task_blueprint_anchors,
    resolve_scope_modules,
    resolved_document_aliases,
)
from .prompt import (
    _PriorModuleContextUnavailable,
    _ReviewSnapshotContext,
    _sanitize_reviewer_note,
    _snapshot_context,
    build_incremental_review_prompt,
    build_review_prompt,
    build_shard_review_prompt,
    build_shard_synthesis_prompt,
    partition_review_shards,
)
from .provider import (
    codex_isolation_scope_key,
    codex_shard_scope_key,
    record_provider_cooldown,
    record_working_provider,
    resolve_provider_model_config,
    resolve_provider_order,
)
from .repository import (
    _anchors_cover,
    _collect_branch_delta,
    _find_matching_prior_session,
    _is_ancestor,
    _is_boundary_refresh_round,
    _is_unchanged_rebuttal_round,
    collect_incremental_scope,
    collect_review_scope,
    compute_review_contract_digest,
    contract_change_causes,
    current_branch_name,
    diagnose_reviewability_changes,
    git_common_dir,
    load_review_session,
    load_valid_receipt,
    previous_review_scope,
    resolve_commit_sha,
    resolve_or_carry_forward_receipt,
    review_anchor_session,
    save_receipt,
    save_review_session,
)
from .runner import (
    _invoke_provider,
    _is_persistent_provider_failure,
    _is_transient_provider_failure,
)
from .session import (
    UTC,
    ReviewResult,
    ReviewRunLogger,
    ReviewSessionState,
    SessionContractInvalidation,
    append_bounded_cause,
    applicable_policy_rule_evidence,
    compute_session_contract_digest,
    diagnose_applicable_rule_transition,
    diagnose_session_root_contract_invalidation,
    evaluate_session_config_invalidation,
    is_valid_codex_home_key,
    record_reviewability_invalidation,
)


@dataclass(frozen=True)
class ReviewPlan:
    """Read-only execution plan describing how the next review will run."""

    mode: str
    full_review_reason: str
    contract_change_causes: tuple[str, ...]
    contract_change_details: tuple[str, ...]
    will_fallback_from_prior_session: bool
    provider: str
    prior_provider: str
    prior_head_sha: str
    head_sha: str
    merge_base: str
    patch_digest: str
    reviewable_file_count: int
    incremental_file_count: int
    static_findings: tuple[Any, ...] = ()


@dataclass(frozen=True)
class _PreparedReview:
    """Shared decision pipeline output consumed by both planning and execution."""

    plan: ReviewPlan
    scope: ReviewScope
    contract_config: GuardConfig | None = None
    policy: Policy | None = None
    allowed_rule_ids: tuple[str, ...] = ()
    current_contract_digest: str = ""
    current_session_contract_digest: str = ""
    branch: str = ""
    stored_session: ReviewSessionState | None = None
    prior_session: ReviewSessionState | None = None
    inc_scope: Any = None
    inc_prompt: str | None = None
    snapshot_context: _ReviewSnapshotContext | None = None
    initial_reviewed_sha: str = ""
    existing_receipt: dict[str, Any] | None = None
    change_causes: tuple[str, ...] = ()
    change_details: tuple[str, ...] = ()
    force_bypassed_evidence: bool = False
    forced_provider: str = ""
    candidates: tuple[tuple[str, str], ...] = ()
    config_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class _ProviderReviewPlan:
    """One provider attempt's mode decision with everything its invocation needs."""

    mode: str
    full_review_reason: str
    incremental_prompt: str = ""
    resume_session_id: str = ""


def _provider_review_plan(
    *,
    force: bool,
    stored_session: ReviewSessionState | None,
    prior_session: ReviewSessionState | None,
    inc_prompt: str | None,
    provider: str,
    resume_failed: bool = False,
) -> _ProviderReviewPlan:
    """Decide one provider's mode and own the full-review-reason vocabulary.

    ``mode == "incremental"`` exactly when the stored session can resume for this
    provider and an incremental prompt was built; that plan records an empty
    ``full_review_reason``. Every other plan is a full run whose objective cause is
    ``force``, ``no_prior_session``, ``contract_changed``, ``no_incremental_delta``,
    ``provider_changed``, ``missing_session_id`` or ``resume_failed``.
    """
    if resume_failed:
        return _ProviderReviewPlan("full", "resume_failed")
    if force:
        return _ProviderReviewPlan("full", "force")
    if stored_session is None:
        return _ProviderReviewPlan("full", "no_prior_session")
    if prior_session is None:
        return _ProviderReviewPlan("full", "contract_changed")
    if inc_prompt is None:
        return _ProviderReviewPlan("full", "no_incremental_delta")
    if prior_session.provider != provider:
        return _ProviderReviewPlan("full", "provider_changed")
    if not prior_session.session_id:
        return _ProviderReviewPlan("full", "missing_session_id")
    return _ProviderReviewPlan(
        "incremental",
        "",
        incremental_prompt=inc_prompt,
        resume_session_id=prior_session.session_id,
    )


def _evaluate_session_contract_invalidation(
    repo_root: Path,
    scope: ReviewScope,
    config: GuardConfig,
    policy: Policy,
    prior_session: ReviewSessionState | None,
    *,
    session_contract_digest: str,
    receipt_contract_changed: bool,
) -> SessionContractInvalidation:
    if prior_session is None:
        return SessionContractInvalidation()
    if not prior_session.session_contract_digest:
        if not receipt_contract_changed:
            return SessionContractInvalidation()
        return SessionContractInvalidation(
            causes=contract_change_causes(
                repo_root, scope, prior_session.context_head_sha, config, policy,
            ),
            details=("legacy_session_missing_digest",),
        )

    prior_head = prior_session.context_head_sha
    prior_merge_base = prior_session.context_merge_base

    if prior_session.session_contract_digest != session_contract_digest:
        try:
            prior_scope, prior_config = previous_review_scope(repo_root, prior_session)
            prior_policy = load_policy(
                repo_root, revision=prior_head, config=prior_config
            )
            prior_module_files: dict[str, set[str]] = {}
            curr_module_files: dict[str, set[str]] = {}
            prior_touched, _, _ = resolve_scope_modules(
                repo_root,
                prior_scope,
                prior_config,
                revision=prior_head,
                module_files=prior_module_files,
            )
            touched, _, _ = resolve_scope_modules(
                repo_root,
                scope,
                config,
                revision=scope.head_sha,
                module_files=curr_module_files,
            )
            reviewability_changes = diagnose_reviewability_changes(
                repo_root, prior_scope, prior_config, scope, config
            )
        except (OSError, RuntimeError, ValueError, CalledProcessError):
            return SessionContractInvalidation(
                causes=("contract_version_or_legacy",),
                details=("prior_contract_unavailable",),
            )
        return diagnose_session_root_contract_invalidation(
            repo_root,
            prior_scope,
            prior_config,
            prior_policy,
            prior_touched,
            scope,
            config,
            policy,
            touched,
            prior_module_files=prior_module_files,
            curr_module_files=curr_module_files,
            reviewability_changes=reviewability_changes,
        )

    if not receipt_contract_changed:
        return SessionContractInvalidation()

    try:
        prior_scope, prior_config = previous_review_scope(repo_root, prior_session)
        prior_policy = load_policy(
            repo_root, revision=prior_head, config=prior_config
        )
        prior_base_config = load_config(
            repo_root, revision=prior_merge_base, allow_historical=True
        )
        curr_base_config = load_config(
            repo_root, revision=scope.merge_base, allow_historical=True
        )
        prior_module_files = {}
        curr_module_files = {}
        prior_touched, prior_upstream, prior_downstream = resolve_scope_modules(
            repo_root,
            prior_scope,
            prior_config,
            revision=prior_head,
            module_files=prior_module_files,
        )
        touched, upstream, downstream = resolve_scope_modules(
            repo_root,
            scope,
            config,
            revision=scope.head_sha,
            module_files=curr_module_files,
        )
        reviewability_changes = diagnose_reviewability_changes(
            repo_root,
            prior_scope,
            prior_config,
            scope,
            config,
            prior_base_config=prior_base_config,
            curr_base_config=curr_base_config,
        )
    except (OSError, RuntimeError, ValueError, CalledProcessError):
        # An unavailable historical contract cannot establish safe continuation.
        return SessionContractInvalidation(
            causes=("contract_version_or_legacy",),
            details=("prior_contract_unavailable",),
        )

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

    record_reviewability_invalidation(
        reviewability_changes,
        causes,
        seen_causes,
        details,
        seen_details,
    )

    pinned_anchors = merge_task_blueprint_anchors(
        prior_session.task_blueprint_anchors, scope.task_blueprint_anchors
    )
    try:
        curr_blueprints = set(
            effective_task_blueprint_paths(
                repo_root, scope, config, retained_anchors=pinned_anchors
            )
        )
        curr_under_prior_config = set(
            effective_task_blueprint_paths(
                repo_root, scope, prior_config, retained_anchors=pinned_anchors
            )
        )
    except (OSError, RuntimeError, ValueError, CalledProcessError):
        _add_detail("prior_contract_unavailable")
        if not causes:
            _add_cause("contract_version_or_legacy")
    else:
        if curr_blueprints - curr_under_prior_config:
            _add_cause(".guard/config.json")
            _add_detail("new_blueprints_under_config")

    same_merge_base = prior_merge_base == scope.merge_base
    curr_applicable = {
        rule.id: (rule, ev)
        for rule, ev in applicable_policy_rule_evidence(
            policy, scope, config, touched,
            repo_root=repo_root, revision=scope.head_sha,
        )
    }
    prior_applicable = {
        rule.id: (rule, ev)
        for rule, ev in applicable_policy_rule_evidence(
            prior_policy, prior_scope, prior_config, prior_touched,
            repo_root=repo_root, revision=prior_head,
        )
    }
    changed_branch_files = set(scope.changed_files)
    changed_detail_rules: list[tuple[str, Any]] = []
    for rule_id in sorted(prior_applicable.keys() | curr_applicable.keys()):
        prior_entry = prior_applicable.get(rule_id)
        curr_entry = curr_applicable.get(rule_id)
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
                prior_module_files=prior_module_files,
                curr_module_files=curr_module_files,
                reviewability_changes=reviewability_changes,
                added=added,
                manifest_changed=False,
            )
            for path in trans_causes:
                if _add_cause(path):
                    break
            for tag in trans_details:
                _add_detail(tag)
            continue
        prior_rule, _ = prior_entry
        curr_rule, _ = curr_entry
        if prior_rule.detail_body != curr_rule.detail_body:
            changed_detail_rules.append((rule_id, curr_rule))

    if changed_detail_rules:
        detail_aliases = (
            {}
            if same_merge_base
            else resolved_document_aliases(
                repo_root,
                scope.head_sha,
                {rule.details for _, rule in changed_detail_rules if rule.details},
            )
        )
        for rule_id, curr_rule in changed_detail_rules:
            if same_merge_base or (
                detail_aliases.get(curr_rule.details, {curr_rule.details})
                & changed_branch_files
            ):
                _add_cause(curr_rule.details)
                _add_detail(f"rule_detail:{rule_id}")

    config_invalidation = evaluate_session_config_invalidation(
        prior_base_config,
        prior_config,
        curr_base_config,
        config,
        owned=touched | prior_touched,
        touched=touched,
        upstream=upstream | prior_upstream,
        downstream=downstream | prior_downstream,
        same_merge_base=same_merge_base,
    )
    for cause in config_invalidation.causes:
        _add_cause(cause)
    for detail in config_invalidation.details:
        _add_detail(detail)

    if not causes and not details:
        return SessionContractInvalidation()
    return SessionContractInvalidation(
        causes=tuple(causes) if causes else ("contract_version_or_legacy",),
        details=tuple(details),
    )


def _prompt_context_invalidation(
    exc: _PriorModuleContextUnavailable,
) -> SessionContractInvalidation:
    message = str(exc).strip() or "unavailable"
    causes = tuple(exc.causes[:5]) if exc.causes else ("prompt_context",)
    return SessionContractInvalidation(
        causes=causes,
        details=(f"prompt_context:{message}",),
    )


def _format_contract_invalidation_notice(
    causes: tuple[str, ...], details: tuple[str, ...]
) -> str:
    causes_text = ", ".join(causes)
    if details and details != causes:
        return f"[arch-review] review contract changed: {causes_text} ({', '.join(details)})"
    return f"[arch-review] review contract changed: {causes_text}"


def _resolve_review_target(
    repo_root: Path,
    *,
    head_ref: str = "HEAD",
    main_branch: str | None = None,
    scope: ReviewScope | None = None,
    config: GuardConfig | None = None,
) -> tuple[ReviewScope, GuardConfig, str]:
    """Resolve target ref once to an immutable SHA and load its committed config and scope.

    Preloaded ``config`` is reused only when paired with a snapshot-bound ``scope``.
    """
    if scope is not None:
        contract_config = (
            config
            if config is not None
            else load_config(repo_root, revision=scope.head_sha)
        )
        return scope, contract_config, main_branch or contract_config.main_branch
    head_sha = resolve_commit_sha(repo_root, head_ref)
    contract_config = load_config(repo_root, revision=head_sha)
    eff_main_branch = main_branch or contract_config.main_branch
    resolved_scope = collect_review_scope(
        repo_root,
        main_branch=eff_main_branch,
        head_ref=head_sha,
        config=contract_config,
    )
    return resolved_scope, contract_config, eff_main_branch


def evaluate_snapshot_preflight(
    repo_root: Path,
    *,
    head_ref: str = "HEAD",
    main_branch: str | None = None,
    scope: ReviewScope | None = None,
    config: GuardConfig | None = None,
    policy: Policy | None = None,
) -> SnapshotPreflight:
    """Single owner for snapshot-bound scope, policy, and deterministic static checks."""
    snapshot_bound = scope is not None
    resolved_scope, contract_config, eff_main_branch = _resolve_review_target(
        repo_root,
        head_ref=head_ref,
        main_branch=main_branch,
        scope=scope,
        config=config,
    )
    eff_policy = (
        policy
        if snapshot_bound and policy is not None
        else load_policy(repo_root, revision=resolved_scope.head_sha, config=contract_config)
    )
    static_findings = tuple([
        *run_topology_guard(
            repo_root,
            list(resolved_scope.changed_files),
            base=resolved_scope.merge_base,
            config=contract_config,
            revision=resolved_scope.head_sha,
        ),
        *check_contract_drift(
            repo_root,
            list(resolved_scope.changed_files),
            base=resolved_scope.merge_base,
            config=contract_config,
            revision=resolved_scope.head_sha,
        ),
    ])
    return SnapshotPreflight(
        scope=resolved_scope,
        config=contract_config,
        policy=eff_policy,
        main_branch=eff_main_branch,
        static_findings=static_findings,
    )


def _prepare_review_execution(
    repo_root: Path,
    *,
    scope: ReviewScope | None = None,
    config: GuardConfig | None = None,
    policy: Policy | None = None,
    main_branch: str | None = None,
    explicit_provider: str | None = None,
    reprobe: bool = False,
    force: bool = False,
    reviewer_note: str = "",
    env: dict[str, str],
    persist_receipt: bool,
    read_only_providers: bool,
    need_snapshot_context: bool,
    resolve_providers: bool,
    preflight: SnapshotPreflight | None = None,
) -> _PreparedReview:
    eff_note = _sanitize_reviewer_note(reviewer_note)
    snapshot_bound = scope is not None
    scope, contract_config, _ = _resolve_review_target(
        repo_root,
        main_branch=main_branch,
        scope=scope,
        config=config,
    )

    if scope.is_exempt:
        return _PreparedReview(
            plan=ReviewPlan(
                mode="exempt",
                full_review_reason="",
                contract_change_causes=(),
                contract_change_details=(),
                will_fallback_from_prior_session=False,
                provider="exempt",
                prior_provider="",
                prior_head_sha="",
                head_sha=scope.head_sha,
                merge_base=scope.merge_base,
                patch_digest=scope.patch_digest,
                reviewable_file_count=0,
                incremental_file_count=0,
            ),
            scope=scope,
        )

    policy = (
        policy
        if snapshot_bound and policy is not None
        else load_policy(repo_root, revision=scope.head_sha, config=contract_config)
    )
    allowed_rule_ids = tuple(rule.id for rule in policy.rules)
    current_contract_digest = compute_review_contract_digest(
        policy, contract_config, repo_root=repo_root, revision=scope.head_sha, scope=scope
    )
    current_session_contract_digest = compute_session_contract_digest(
        policy, contract_config, repo_root=repo_root, revision=scope.head_sha, scope=scope
    )
    branch = current_branch_name(repo_root)
    stored_session = (
        None if branch == "HEAD" else load_review_session(repo_root, branch)
    ) or _find_matching_prior_session(repo_root, scope, branch)
    prior_session = stored_session
    receipt_contract_changed = prior_session is not None and (
        not prior_session.contract_digest or prior_session.contract_digest != current_contract_digest
    )
    if not force:
        existing = resolve_or_carry_forward_receipt(
            repo_root,
            scope,
            config=contract_config,
            policy=policy,
            contract_digest=current_contract_digest,
            persist=persist_receipt,
        )
        if existing is not None:
            return _PreparedReview(
                plan=ReviewPlan(
                    mode="reused",
                    full_review_reason="",
                    contract_change_causes=(),
                    contract_change_details=(),
                    will_fallback_from_prior_session=False,
                    provider=str(existing.get("provider") or "unknown"),
                    prior_provider=stored_session.provider if stored_session is not None else "",
                    prior_head_sha=stored_session.last_head_sha if stored_session is not None else "",
                    head_sha=scope.head_sha,
                    merge_base=scope.merge_base,
                    patch_digest=scope.patch_digest,
                    reviewable_file_count=len(scope.reviewable_files),
                    incremental_file_count=0,
                ),
                scope=scope,
                contract_config=contract_config,
                policy=policy,
                allowed_rule_ids=allowed_rule_ids,
                current_contract_digest=current_contract_digest,
                current_session_contract_digest=current_session_contract_digest,
                branch=branch,
                stored_session=stored_session,
                existing_receipt=existing,
            )

    invalidation = _evaluate_session_contract_invalidation(
        repo_root, scope, contract_config, policy, prior_session,
        session_contract_digest=current_session_contract_digest,
        receipt_contract_changed=receipt_contract_changed,
    )
    change_causes: tuple[str, ...] = ()
    change_details: tuple[str, ...] = ()
    if invalidation.invalidated and prior_session is not None:
        if not force:
            change_causes = invalidation.causes
            change_details = invalidation.details
        prior_session = None

    try:
        branch_delta = _collect_branch_delta(
            repo_root, scope, prior_session, config=contract_config
        )
    except RuntimeError:
        branch_delta = None
    inc_scope = branch_delta if (branch_delta is not None and branch_delta.has_changes) else None
    same_branch_patch = branch_delta is not None and not branch_delta.has_changes
    blueprint_refresh = False
    if (
        prior_session is not None
        and inc_scope is None
        and not receipt_contract_changed
        and (prior_session.last_patch_digest == scope.patch_digest or same_branch_patch)
    ):
        same_base = prior_session.merge_base == scope.merge_base
        if not _anchors_cover(
            prior_session.task_blueprint_anchors, scope.task_blueprint_anchors
        ):
            blueprint_refresh = True
        elif (
            (same_base or _is_ancestor(repo_root, prior_session.merge_base, scope.merge_base))
            and prior_session.last_head_sha
            and git_ok(
                repo_root,
                ["git", "cat-file", "-e", f"{prior_session.last_head_sha}^{{commit}}"],
            )
        ):
            try:
                blueprint_refresh = bool(
                    changed_task_blueprints(
                        repo_root,
                        contract_config,
                        prior_session.last_head_sha,
                        scope.head_sha,
                        prior_session.task_blueprint_anchors.keys()
                        | scope.task_blueprint_anchors.keys(),
                        branch_changed_paths=None if same_base else scope.changed_files,
                    )
                )
            except (OSError, RuntimeError, ValueError):
                blueprint_refresh = False
    can_incremental = prior_session is not None and (
        inc_scope is not None
        or _is_unchanged_rebuttal_round(scope, prior_session, eff_note)
        or _is_boundary_refresh_round(
            repo_root, scope, prior_session,
            receipt_contract_changed=receipt_contract_changed,
            same_branch_patch=same_branch_patch,
            blueprint_refresh=blueprint_refresh,
        )
    )
    force_bypassed_evidence = False
    if force:
        direct_receipt = load_valid_receipt(repo_root, scope.patch_digest)
        has_direct_receipt = (
            direct_receipt is not None
            and direct_receipt.get("head_sha") == scope.head_sha
            and direct_receipt.get("merge_base") == scope.merge_base
            and direct_receipt.get("contract_digest") == current_contract_digest
        )
        force_bypassed_evidence = bool(
            has_direct_receipt or (can_incremental and prior_session and prior_session.session_id)
        )
        prior_session = None
        inc_scope = None
        can_incremental = False

    snapshot_context: _ReviewSnapshotContext | None = None
    initial_reviewed_sha = ""
    if need_snapshot_context or (can_incremental and prior_session is not None):
        anchor_session = review_anchor_session(
            repo_root, scope, stored_session, config=contract_config
        )
        initial_reviewed_sha = anchor_session.initial_head_sha if anchor_session else ""
        snapshot_context = _snapshot_context(
            repo_root,
            scope,
            config=contract_config,
            reviewer_note=eff_note,
            initial_reviewed_sha=initial_reviewed_sha,
            prior_reviewed_sha=(
                prior_session.last_head_sha
                if prior_session
                else anchor_session.last_head_sha if anchor_session else ""
            ),
            task_blueprint_anchors=anchor_session.task_blueprint_anchors if anchor_session else None,
            preflight=preflight,
        )

    inc_prompt = None
    if can_incremental and prior_session is not None:
        try:
            inc_prompt = build_incremental_review_prompt(
                repo_root,
                scope,
                prior_session,
                inc_scope,
                snapshot_context=snapshot_context,
                receipt_contract_changed=receipt_contract_changed,
                same_branch_patch=same_branch_patch,
                blueprint_refresh=blueprint_refresh,
                reviewer_note=eff_note,
                policy=policy,
                config=contract_config,
                preflight=preflight,
            )
        except _PriorModuleContextUnavailable as exc:
            if not force and not change_causes:
                prompt_invalidation = _prompt_context_invalidation(exc)
                change_causes = prompt_invalidation.causes
                change_details = prompt_invalidation.details
            prior_session = None
            inc_scope = None

    forced_provider = (explicit_provider or env.get("THE_GUARD_REVIEW_PROVIDER", "")).strip()
    candidates: list[tuple[str, str]] = []
    config_payload: dict[str, Any] | None = None
    if resolve_providers:
        candidates, config_payload = resolve_provider_order(
            repo_root,
            explicit_provider=explicit_provider,
            reprobe=reprobe,
            env=env,
            read_only=read_only_providers,
        )
        if not candidates:
            raise RuntimeError(
                "No available architecture review CLI; check provider installation and credentials."
            )
        if not forced_provider and prior_session and prior_session.session_id and inc_prompt is not None:
            candidates = sorted(
                candidates, key=lambda candidate: candidate[0] != prior_session.provider
            )

    primary_provider = candidates[0][0] if candidates else ""
    provider_plan = _provider_review_plan(
        force=force,
        stored_session=stored_session,
        prior_session=prior_session,
        inc_prompt=inc_prompt,
        provider=primary_provider,
    )
    incremental_file_count = (
        len(inc_scope.reviewable_files)
        if (provider_plan.mode == "incremental" and inc_scope is not None)
        else 0
    )
    plan = ReviewPlan(
        mode=provider_plan.mode,
        full_review_reason=provider_plan.full_review_reason,
        contract_change_causes=change_causes,
        contract_change_details=change_details,
        will_fallback_from_prior_session=(
            stored_session is not None and provider_plan.mode == "full"
        ),
        provider=primary_provider,
        prior_provider=stored_session.provider if stored_session is not None else "",
        prior_head_sha=stored_session.last_head_sha if stored_session is not None else "",
        head_sha=scope.head_sha,
        merge_base=scope.merge_base,
        patch_digest=scope.patch_digest,
        reviewable_file_count=len(scope.reviewable_files),
        incremental_file_count=incremental_file_count,
    )
    return _PreparedReview(
        plan=plan,
        scope=scope,
        contract_config=contract_config,
        policy=policy,
        allowed_rule_ids=allowed_rule_ids,
        current_contract_digest=current_contract_digest,
        current_session_contract_digest=current_session_contract_digest,
        branch=branch,
        stored_session=stored_session,
        prior_session=prior_session,
        inc_scope=inc_scope,
        inc_prompt=inc_prompt,
        snapshot_context=snapshot_context,
        initial_reviewed_sha=initial_reviewed_sha,
        change_causes=change_causes,
        change_details=change_details,
        force_bypassed_evidence=force_bypassed_evidence,
        forced_provider=forced_provider,
        candidates=tuple(candidates),
        config_payload=config_payload,
    )


def _plan_from_preflight(
    repo_root: Path,
    preflight: SnapshotPreflight,
    *,
    explicit_provider: str | None = None,
    reprobe: bool = False,
    force: bool = False,
    reviewer_note: str = "",
    env: dict[str, str] | None = None,
) -> ReviewPlan:
    if preflight.static_findings:
        return ReviewPlan(
            mode="static",
            full_review_reason="",
            contract_change_causes=(),
            contract_change_details=(),
            will_fallback_from_prior_session=False,
            provider="static",
            prior_provider="",
            prior_head_sha="",
            head_sha=preflight.scope.head_sha,
            merge_base=preflight.scope.merge_base,
            patch_digest=preflight.scope.patch_digest,
            reviewable_file_count=len(preflight.scope.reviewable_files),
            incremental_file_count=0,
            static_findings=preflight.static_findings,
        )
    eff_env = clean_git_env(os.environ if env is None else env)
    prepared = _prepare_review_execution(
        repo_root,
        scope=preflight.scope,
        config=preflight.config,
        policy=preflight.policy,
        main_branch=preflight.main_branch,
        explicit_provider=explicit_provider,
        reprobe=reprobe,
        force=force,
        reviewer_note=reviewer_note,
        env=eff_env,
        persist_receipt=False,
        read_only_providers=True,
        need_snapshot_context=False,
        resolve_providers=True,
        preflight=preflight,
    )
    return prepared.plan


def plan_architecture_review(
    repo_root: Path,
    *,
    scope: ReviewScope | None = None,
    config: GuardConfig | None = None,
    policy: Policy | None = None,
    main_branch: str | None = None,
    explicit_provider: str | None = None,
    reprobe: bool = False,
    force: bool = False,
    reviewer_note: str = "",
    env: dict[str, str] | None = None,
) -> ReviewPlan:
    """Compute the snapshot-bound, read-only execution plan for the next architecture review."""
    preflight = evaluate_snapshot_preflight(
        repo_root,
        main_branch=main_branch,
        scope=scope,
        config=config,
        policy=policy,
    )
    return _plan_from_preflight(
        repo_root,
        preflight,
        explicit_provider=explicit_provider,
        reprobe=reprobe,
        force=force,
        reviewer_note=reviewer_note,
        env=env,
    )


def _run_with_transient_retries(
    invoke: Callable[[], tuple[ReviewOutput, str, str]],
    *,
    provider: str,
    env: dict[str, str],
    sleep: Callable[[float], None],
) -> tuple[ReviewOutput, str, str]:
    try:
        retries = min(3, max(0, int(env.get("THE_GUARD_REVIEW_TRANSIENT_RETRIES", "2"))))
    except ValueError:
        retries = 2
    try:
        backoff = max(0.0, float(env.get("THE_GUARD_REVIEW_RETRY_BACKOFF_SECONDS", "10.0")))
    except ValueError:
        backoff = 10.0
    if not math.isfinite(backoff):
        backoff = 10.0
    for attempt in range(retries):
        try:
            return invoke()
        except Exception as exc:
            if not _is_transient_provider_failure(exc):
                raise
            delay = backoff * 2**attempt
            print(
                f"[arch-review][{provider}] transient failure ({exc}); retry {attempt + 1}/{retries} in {delay:g}s",
                file=sys.stderr,
            )
            sleep(delay)
    return invoke()


def _merge_shard_blocking_findings(
    shard_outputs: Sequence[ReviewOutput],
) -> tuple[BlockingFinding, ...]:
    seen: set[tuple[str, str, int, str]] = set()
    merged: list[BlockingFinding] = []
    for output in shard_outputs:
        for finding in output.blocking_findings:
            key = (finding.rule_id, finding.file, finding.line, finding.issue)
            if key not in seen:
                seen.add(key)
                merged.append(finding)
    return tuple(merged)


def _run_sharded_full_review(
    repo_root: Path,
    *,
    provider: str,
    binary_path: str,
    scope: ReviewScope,
    shards: Sequence[ReviewShard],
    shard_prompts: Sequence[str],
    config: GuardConfig,
    policy: Policy | None = None,
    snapshot_context: _ReviewSnapshotContext | None = None,
    preflight: SnapshotPreflight | None = None,
    config_payload: dict[str, Any] | None,
    env: dict[str, str],
    full_review_reason: str,
    attempt_codex_home_key: str,
    prev_head_sha: str | None,
    reviewer_note: str,
    model: str,
    effort: str,
    allowed_rule_ids: tuple[str, ...],
    contract_change_causes: tuple[str, ...],
    contract_change_details: tuple[str, ...],
    sleep: Callable[[float], None],
) -> tuple[ReviewOutput, str, str]:
    print(
        f"[arch-review][{provider}] running {len(shards)}-shard parallel map-reduce full review "
        f"across {len(scope.reviewable_files)} files...",
        file=sys.stderr,
    )

    def _run_shard(
        shard: ReviewShard, shard_prompt: str
    ) -> tuple[ReviewOutput, str, str]:
        shard_home_key = (
            codex_shard_scope_key(attempt_codex_home_key, shard.index)
            if provider == "codex" and attempt_codex_home_key
            else None
        )
        return _run_with_transient_retries(
            lambda: _invoke_provider(
                provider,
                binary_path,
                shard_prompt,
                repo_root,
                env,
                scope=scope,
                mode="full",
                full_review_reason=full_review_reason,
                resume_session_id=None,
                codex_home_key=shard_home_key,
                prev_head_sha=prev_head_sha,
                reviewer_note=reviewer_note,
                model=model,
                effort=effort,
                allowed_rule_ids=allowed_rule_ids,
                contract_change_causes=contract_change_causes,
                contract_change_details=contract_change_details,
                update_latest=False,
                run_tag=f"s{shard.index}",
            ),
            provider=provider,
            env=env,
            sleep=sleep,
        )

    shard_results: dict[int, tuple[ReviewOutput, str, str]] = {}
    first_error: Exception | None = None
    with ThreadPoolExecutor(max_workers=len(shards)) as executor:
        future_to_shard = {
            executor.submit(_run_shard, shard, shard_prompt): shard
            for shard, shard_prompt in zip(shards, shard_prompts, strict=True)
        }
        for future in as_completed(future_to_shard):
            shard = future_to_shard[future]
            try:
                shard_results[shard.index] = future.result()
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                    for pending in future_to_shard:
                        pending.cancel()
    if first_error is not None:
        raise first_error

    ordered_results = [shard_results[shard.index] for shard in shards]
    shard_outputs = [result[0] for result in ordered_results]
    synthesis_prompt = build_shard_synthesis_prompt(
        repo_root,
        scope,
        shards,
        shard_outputs,
        allowed_rule_ids=allowed_rule_ids,
        config=config,
        policy=policy,
        snapshot_context=snapshot_context,
        preflight=preflight,
        reviewer_note=reviewer_note,
    )
    synth_model, synth_effort = resolve_provider_model_config(
        provider, config_payload, env, mode="incremental"
    )
    try:
        return _run_with_transient_retries(
            lambda: _invoke_provider(
                provider,
                binary_path,
                synthesis_prompt,
                repo_root,
                env,
                scope=scope,
                mode="full",
                full_review_reason=full_review_reason,
                resume_session_id=None,
                codex_home_key=attempt_codex_home_key or None,
                prev_head_sha=prev_head_sha,
                reviewer_note=reviewer_note,
                model=synth_model,
                effort=synth_effort,
                allowed_rule_ids=allowed_rule_ids,
                contract_change_causes=contract_change_causes,
                contract_change_details=contract_change_details,
                update_latest=True,
                run_tag="synth",
            ),
            provider=provider,
            env=env,
            sleep=sleep,
        )
    except Exception as exc:
        merged_findings = _merge_shard_blocking_findings(shard_outputs)
        if not merged_findings:
            raise
        print(
            f"[arch-review][{provider}] synthesis failed ({exc}); returning fail-closed "
            f"merged NO-GO findings from {len(shards)} shards.",
            file=sys.stderr,
        )
        merged_output = ReviewOutput(
            verdict="NO-GO",
            summary=(
                f"Synthesis failed ({exc}); fail-closed merge retained "
                f"{len(merged_findings)} blocking finding(s) from {len(shards)} parallel shards."
            ),
            blocking_findings=merged_findings,
            reviewed_head_sha=scope.head_sha,
        )
        fallback_log_path = ordered_results[-1][2] if ordered_results else ""
        return merged_output, "", fallback_log_path


def run_architecture_review(
    repo_root: Path,
    *,
    scope: ReviewScope | None = None,
    config: GuardConfig | None = None,
    policy: Policy | None = None,
    main_branch: str | None = None,
    explicit_provider: str | None = None,
    reprobe: bool = False,
    force: bool = False,
    reviewer_note: str = "",
    env: dict[str, str] | None = None,
    reviewer_fn: Callable[[str], dict[str, Any]] | None = None,
    _sleep_fn: Callable[[float], None] = time.sleep,
    preflight: SnapshotPreflight | None = None,
) -> ReviewResult:
    """Run independent architecture review; `reviewer_fn` is a Python-only unit-test seam."""
    eff_env = clean_git_env(os.environ if env is None else env)
    eff_note = _sanitize_reviewer_note(reviewer_note)
    prepared = _prepare_review_execution(
        repo_root,
        scope=scope,
        config=config,
        policy=policy,
        main_branch=main_branch,
        explicit_provider=explicit_provider,
        reprobe=reprobe,
        force=force,
        reviewer_note=eff_note,
        env=eff_env,
        persist_receipt=True,
        read_only_providers=False,
        need_snapshot_context=True,
        resolve_providers=(reviewer_fn is None),
        preflight=preflight,
    )
    scope = prepared.scope

    if prepared.plan.mode == "exempt":
        return ReviewResult(
            verdict="GO",
            summary="EXEMPT: documentation and non-code configuration only.",
            blocking_findings=(),
            provider="exempt",
            patch_digest=scope.patch_digest,
            head_sha=scope.head_sha,
            merge_base=scope.merge_base,
            mode="exempt",
        )

    if prepared.existing_receipt is not None:
        existing = prepared.existing_receipt
        return ReviewResult(
            verdict="GO",
            summary=str(
                existing.get("summary")
                or "Reused verified architecture review receipt."
            ),
            blocking_findings=(),
            provider=f"reused:{existing.get('provider', 'unknown')}",
            patch_digest=scope.patch_digest,
            head_sha=scope.head_sha,
            merge_base=scope.merge_base,
            mode=str(existing.get("mode") or "reused"),
            session_id=str(existing.get("session_id") or ""),
            log_path=str(existing.get("log_path") or ""),
        )

    assert prepared.contract_config is not None
    assert prepared.policy is not None
    assert prepared.snapshot_context is not None
    contract_config = prepared.contract_config
    policy = prepared.policy
    allowed_rule_ids = prepared.allowed_rule_ids
    current_contract_digest = prepared.current_contract_digest
    current_session_contract_digest = prepared.current_session_contract_digest
    branch = prepared.branch
    stored_session = prepared.stored_session
    prior_session = prepared.prior_session
    inc_scope = prepared.inc_scope
    inc_prompt = prepared.inc_prompt
    snapshot_context = prepared.snapshot_context
    initial_reviewed_sha = prepared.initial_reviewed_sha
    change_causes = prepared.change_causes
    change_details = prepared.change_details

    if change_causes and not force:
        print(
            _format_contract_invalidation_notice(change_causes, change_details),
            file=sys.stderr,
        )
    if force and prepared.force_bypassed_evidence:
        print(
            "[arch-review] --force bypasses reusable review evidence; starting a full review.",
            file=sys.stderr,
        )

    full_prompt_cache: str | None = None
    shards_cache: tuple[ReviewShard, ...] | None = None
    shard_prompts_cache: tuple[str, ...] | None = None

    def _get_full_prompt() -> str:
        nonlocal full_prompt_cache
        if full_prompt_cache is None:
            full_prompt_cache = build_review_prompt(
                repo_root,
                scope,
                prior_session=prior_session,
                incremental_scope=inc_scope,
                snapshot_context=snapshot_context,
                reviewer_note=eff_note,
                policy=policy,
                config=contract_config,
                preflight=preflight,
                env=eff_env,
            )
        return full_prompt_cache

    def _get_shards_and_prompts() -> tuple[tuple[ReviewShard, ...], tuple[str, ...]]:
        nonlocal shards_cache, shard_prompts_cache
        if shards_cache is None:
            shards_cache = partition_review_shards(
                repo_root, scope, contract_config, env=eff_env
            )
        if shard_prompts_cache is None:
            if len(shards_cache) >= 2:
                shard_prompts_cache = tuple(
                    build_shard_review_prompt(
                        repo_root,
                        scope,
                        shard,
                        prior_session=prior_session,
                        reviewer_note=eff_note,
                        policy=policy,
                        config=contract_config,
                        preflight=preflight,
                        env=eff_env,
                    )
                    for shard in shards_cache
                )
            else:
                shard_prompts_cache = ()
        return shards_cache, shard_prompts_cache

    prev_head_sha = prior_session.last_head_sha if prior_session is not None else None
    resolved_session_id = ""
    log_path = ""
    effective_mode = "full"
    effective_codex_home_key = ""

    if reviewer_fn is not None:
        full_prompt = _get_full_prompt()
        run_logger = ReviewRunLogger(
            git_common_dir(repo_root),
            worktree_path=repo_root,
            branch=branch,
            provider="test-fn",
            mode="full",
            merge_base=scope.merge_base,
            head_sha=scope.head_sha,
            patch_digest=scope.patch_digest,
            reviewable_file_count=len(scope.reviewable_files),
            prompt=full_prompt,
            prev_head_sha=prev_head_sha,
            reviewer_note=eff_note,
            contract_change_causes=change_causes,
            contract_change_details=change_details,
            env=eff_env,
        )
        payload = validate_review_output(
            {"reviewed_head_sha": scope.head_sha, **reviewer_fn(full_prompt)},
            expected_head_sha=scope.head_sha,
            allow_implicit_origin=True,
            allowed_rule_ids=allowed_rule_ids,
        )
        chosen_provider = "test-fn"
        log_path = str(
            run_logger.finish(
                status="completed",
                session_id="",
                event_count=1,
                verdict=payload.verdict,
                summary=payload.summary,
                blocking_findings=payload.blocking_findings,
            )
        )
    else:
        candidates = prepared.candidates
        config_payload = prepared.config_payload
        if not candidates:
            raise RuntimeError(
                "No available architecture review CLI; check provider installation and credentials."
            )
        errors: list[str] = []
        payload = None
        chosen_provider = ""
        forced_provider = prepared.forced_provider
        for provider, binary_path in candidates:
            plan_inputs = {
                "force": force,
                "stored_session": stored_session,
                "prior_session": prior_session,
                "inc_prompt": inc_prompt,
                "provider": provider,
            }
            for resume_failed in (False, True):
                plan = _provider_review_plan(**plan_inputs, resume_failed=resume_failed)
                model, effort = resolve_provider_model_config(
                    provider, config_payload, eff_env, mode=plan.mode
                )
                attempt_codex_home_key = ""
                if provider == "codex":
                    if plan.mode == "incremental" and prior_session is not None:
                        attempt_codex_home_key = (
                            prior_session.codex_home_key
                            if is_valid_codex_home_key(prior_session.codex_home_key)
                            else codex_isolation_scope_key(
                                Path(prior_session.worktree_path), prior_session.branch, eff_env
                            )
                        )
                    else:
                        attempt_codex_home_key = codex_isolation_scope_key(
                            repo_root, branch, eff_env
                        )
                try:
                    shards, shard_prompts = (
                        _get_shards_and_prompts() if plan.mode == "full" else ((), ())
                    )
                    if plan.mode == "full" and len(shards) >= 2:
                        payload, resolved_session_id, log_path = _run_sharded_full_review(
                            repo_root,
                            provider=provider,
                            binary_path=binary_path,
                            scope=scope,
                            shards=shards,
                            shard_prompts=shard_prompts,
                            config=contract_config,
                            policy=policy,
                            snapshot_context=snapshot_context,
                            preflight=preflight,
                            config_payload=config_payload,
                            env=eff_env,
                            full_review_reason=plan.full_review_reason,
                            attempt_codex_home_key=attempt_codex_home_key,
                            prev_head_sha=prev_head_sha,
                            reviewer_note=eff_note,
                            model=model,
                            effort=effort,
                            allowed_rule_ids=allowed_rule_ids,
                            contract_change_causes=change_causes,
                            contract_change_details=change_details,
                            sleep=_sleep_fn,
                        )
                    else:
                        prompt = (
                            plan.incremental_prompt
                            if plan.mode == "incremental"
                            else _get_full_prompt()
                        )
                        payload, resolved_session_id, log_path = _run_with_transient_retries(
                            lambda: _invoke_provider(
                                provider,
                                binary_path,
                                prompt,
                                repo_root,
                                eff_env,
                                scope=scope,
                                mode=plan.mode,
                                full_review_reason=plan.full_review_reason,
                                resume_session_id=plan.resume_session_id or None,
                                codex_home_key=attempt_codex_home_key or None,
                                prev_head_sha=prev_head_sha,
                                reviewer_note=eff_note,
                                model=model,
                                effort=effort,
                                allowed_rule_ids=allowed_rule_ids,
                                contract_change_causes=change_causes,
                                contract_change_details=change_details,
                            ),
                            provider=provider, env=eff_env, sleep=_sleep_fn,
                        )
                except Exception as exc:
                    persistent = _is_persistent_provider_failure(exc)
                    if plan.mode == "incremental" and not (persistent or _is_transient_provider_failure(exc)):
                        print(
                            f"[arch-review][{provider}] incremental session resume ({plan.resume_session_id}) "
                            f"failed ({exc}); falling back to full session...",
                            file=sys.stderr,
                        )
                        continue
                    if persistent and not forced_provider:
                        record_provider_cooldown(repo_root, provider, reason=str(exc), env=eff_env)
                    print(f"[arch-review][{provider}] failed: {exc}", file=sys.stderr)
                    errors.append(f"{provider}: {exc}")
                    break

                chosen_provider = provider
                effective_mode = plan.mode
                effective_codex_home_key = attempt_codex_home_key if provider == "codex" else ""
                if not forced_provider:
                    record_working_provider(repo_root, provider, binary_path, eff_env)
                break
            if payload is not None:
                break
        if payload is None:
            raise RuntimeError("All review providers failed: " + " | ".join(errors))

    result = ReviewResult(
        verdict=payload.verdict,
        summary=payload.summary,
        blocking_findings=payload.blocking_findings,
        provider=chosen_provider,
        patch_digest=scope.patch_digest,
        head_sha=scope.head_sha,
        merge_base=scope.merge_base,
        mode=effective_mode,
        session_id=resolved_session_id,
        log_path=log_path,
    )
    save_review_session(
        repo_root,
        ReviewSessionState(
            worktree_path=str(repo_root.resolve()),
            branch=branch,
            merge_base=scope.merge_base,
            provider=chosen_provider,
            session_id=resolved_session_id,
            last_head_sha=scope.head_sha,
            last_patch_digest=scope.patch_digest,
            last_verdict=result.verdict,
            last_summary=result.summary,
            last_blocking_findings=result.blocking_findings,
            last_submodule_shas={
                sub.path: sub.new_sha for sub in scope.submodule_changes
            },
            contract_digest=current_contract_digest,
            round_count=(prior_session.round_count + 1)
            if (prior_session and effective_mode == "incremental")
            else 1,
            updated_at=datetime.now(UTC).isoformat(),
            initial_head_sha=initial_reviewed_sha or scope.head_sha,
            task_blueprint_anchors=snapshot_context.task_blueprint_anchors,
            session_contract_digest=current_session_contract_digest,
            last_context_head_sha=scope.head_sha,
            last_context_merge_base=scope.merge_base,
            codex_home_key=effective_codex_home_key if chosen_provider == "codex" else "",
        ),
    )
    if result.verdict == "GO":
        save_receipt(
            repo_root, result, contract_digest=current_contract_digest,
            task_blueprint_anchors=snapshot_context.task_blueprint_anchors,
        )
    return result
