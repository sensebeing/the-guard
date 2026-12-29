---
name: the-guard
description: Onboard repositories to the-guard and run static topology checks, independent pre-merge architecture review, evidence-backed rebuttals, and push receipt verification.
---

# Developing and onboarding with the-guard

Use this skill for both repository onboarding and daily development. For first-time installation
or a change of onboarding mode (`core`, `full`, `distill`, or `hybrid`), follow
[references/setup.md](references/setup.md). Run commands in the target repository;
its policy and module contracts define the rules, not this skill.

Checks, reviews, and `guard hook` workflows may schedule a non-blocking background update. A
clean newer `~/the-guard` checkout is delegated immediately and the installed uv tool is repaired
when its commit or package-tree digest is stale; inspection of the guard checkout remains
snapshot-bound. Changes to the review contract version or root review contract require a fresh
full review. Routine fixes and automatic upgrades preserve existing `GO` receipts when the
version and scoped repository contract match.
Updater state and reviewer discovery default to `~/.config/the-guard`. The updater migrates
legacy metadata on first default-path use and retains one rotated 512 KiB log backup.
Background checks skip Git and hashing for 30 seconds after scheduling. The six-hour interval
applies when the global installation is current, including when delegation serves a stale project venv.
Review Contract `v3` sends the verified delta, prior findings and changed boundary, policy rule
detail, or blueprint context when resuming. Scoped receipt digests (`scoped_contract_document_paths`)
always cover the root manifest and touched modules' boundary documents, while global architecture
blueprints (such as `ARCHITECTURE.md`) enter the receipt digest only when modified by the branch;
one-hop neighbour declarations retain structural fields (`path`, `layer`, `dependencies`, `retired`)
while excluding free-text neighbour `role` prose from receipt digests (without shrinking reviewer
prompts), so concurrent upstream `ARCHITECTURE.md` or neighbour `role` prose updates carry forward
`GO` receipts across rebases. Branch-authored `.guard/config.json` edits are sliced
by merge-base delta so unrelated upstream module or scoped-rule edits do not trigger
`contract_changed` resets, and mechanical `.guard/config.json` rebases with semantically identical
branch deltas carry forward `GO` receipts directly. Optional `review.rule_scope_globs` plus
fail-closed built-in `frontend` and `skill` matchers exclude out-of-scope policy rules from
digests and full prompts. A same-patch rebase with updated touched-module boundary documents,
`boundary_docs` declarations, touched module `role` prose, strictly upstream applicable
policy rule details, or drifted/updated task blueprints — as well as same-`HEAD` contract
refreshes — can resume with the inspectable delta (failing closed to a full review on
>8,000-char rule diffs, budget overflow, missing inspectable delta, or branch-authored rule edits)
and requires a fresh receipt. When prompt construction receives a clean snapshot-bound
`SnapshotPreflight` (as on the `guard review` CLI path), non-empty preflight-enforced static rule
arrays (`retired_tables`, `forbidden_patterns`, `exclusive_sql_owners`) are folded into compact
statically-enforced summaries in rendered LLM prompts while keeping `modules` projections and `v3`
scoped receipt digests unchanged (direct Python API calls without a matching clean preflight
retain complete rule entries on full prompts and include scoped static constraints on incremental
continuations). Incremental prompts enforce high-signal blocking, anti-escalation, and prior-`GO`
anti-reopen guardrails. Full prompts prioritize owner documents within a 180,000 UTF-8 byte
budget and use heading indexes with committed read commands for oversized documents. Small and
medium `full` reviews (`<=15` reviewable files, configurable via `THE_GUARD_FULL_INLINE_MAX_FILES`)
inline diffs up to 48,000 chars (`THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS`, `0` to disable) via
`_render_bounded_diff_section` to avoid redundant `git diff` round-trips, spilling overflow into
tier-ordered batch plans. Large cross-module `full` reviews (`>25` reviewable files across `>=2`
module groups with no submodule changes; configurable via `THE_GUARD_SHARD_MIN_FILES` and
`THE_GUARD_MAX_SHARDS`, `0` to disable) automatically run 2–4 isolated parallel Map shards (each
with its own 16-hex `CODEX_HOME` key, fail-closed on any shard error) followed by one compact
`medium`-effort cross-module Synthesis Reduce pass that retains all valid blockers, audits
cross-shard contracts, and records a single `ReviewSessionState` for incremental Round 2 resume
(if Synthesis fails, `NO-GO` shard findings merge fail-closed, while all-`GO` shards fail rather
than bypassing cross-module verification). Findings
use manifest rule IDs, and a `NO-GO` verdict requires a concrete blocking finding.

An eligible session resumes with its existing provider. New reviews follow `priority_order`
(default `codex > agy > claude`). Transient failures retry with bounded backoff. Persistent failures
defer providers using `provider_cooldowns` for 15 minutes by default, or until `guard probe --reprobe`
clears them. `--provider` and `THE_GUARD_REVIEW_PROVIDER` set the first choice for one invocation
and leave the provider configuration untouched. Full reviews default to `high` effort; incremental reviews default to `medium` effort and respect
`THE_GUARD_INCREMENTAL_EFFORT` > `THE_GUARD_REVIEW_EFFORT` > `provider_models.<provider>.incremental_effort`
(preserving an explicit `effort: "low"` and automatically restoring full-mode effort if resume fails). Agy reads
prompts as `stream-json` on stdin. Snapshot Git reads run with
`-c core.fsmonitor=false`, so a wedged or cross-version worktree fsmonitor daemon cannot stall
them. Each run's `.meta.json` and `index.jsonl` record `prompt_bytes` and the selected `model`
and `effort` when set. Full runs set `full_review_reason` to `force`, `no_prior_session`,
`contract_changed`, `no_incremental_delta`, `provider_changed`, `missing_session_id` or
`resume_failed`. Session contract invalidation records exact triggering paths in
`contract_change_causes` and structured semantic causes in `contract_change_details`.
`guard review --plan` (or `guard review --plan --json`) performs a zero-cost, zero-side-effect
preflight showing whether the next review will be `reused`, `incremental`, `exempt`, `static`, or
fall back to a cold `full` review along with exact causes and details (cannot be combined with
`--github-pr`).
Log retention protects the ten newest runs across all worktrees and up to four runs per active
worktree within seven days of the newest run. `index.jsonl` rotates at 2 MiB. Isolated Codex
homes clear `tmp/` while retaining sessions.

## Daily loop

1. **Read before editing.** Read the root policy in `AGENTS.md` (or the manifest selected by
   `.guard/config.json`) and touched modules' owner documents. Trace affected producers and
   consumers so the change preserves the sole owner of each business decision.
2. **Check while editing.** Run `guard check --base origin/main` for the changed scope, or
   `guard check --file <path>` for focused feedback. Use the repository's actual base when it
   differs from `origin/main`. Fix policy and topology regressions before requesting review.
3. **Commit and review.** Commit the intended changes on the topic branch. Optionally run
   `guard review --plan` (or `--plan --json`) first for a zero-cost preflight verifying whether
   the next review will run `reused`, `incremental`, or fall back to cold `full` and why. Then run
   `guard review` (omit `--base` to use the configured default, or pass `--base origin/<main>`
   rather than a potentially stale local `--base main`) for an independent pre-merge architecture
   review of committed snapshots. All `guard review` subcommands (`run`, `check-push`, `probe`,
   `publish-github`) accept `--base` as an alias for `--main-branch`.
   A clean static check, `--plan` preview, or successful `guard probe` is not an independent review receipt.
4. **Resolve or rebut.** Fix blocking findings at the architectural root cause across the affected
   pattern, preserving real safety boundaries. Commit fixes and rerun plain `guard review`; the prior
   session resumes incrementally, which is several times faster than a cold run. Do not pass `--force`
   during iterative fix-and-re-review; reserve it for discarding a corrupted session or forcing an
   explicit cold re-audit. When the implementation already satisfies the contract, submit factual
   evidence with `guard review --note "<file:line and owner contract evidence>"` instead of changing
   correct code merely to appease a reviewer. A rebuttal requests reassessment; it does not bypass
   review.
5. **Verify integration readiness.** After `guard review` returns `GO` on the target commit, if
   the repository lands via a guarded landing command (such as `scripts/git-land.py`) or native
   `pre-push` hook that already enforces `guard check-push`, proceed directly to landing without
   running a redundant standalone `guard check-push`. Run standalone `guard check-push` (or
   `guard check-push --json` / `guard review check-push --base origin/<main> --json` for structured
   `status`/`provider`/`digest`/`detail` output; omit `--base` or pass `--base origin/<main>`
   instead of a potentially stale local `--base main`) when verifying readiness before a direct
   push or checking receipt carry-forward after a rebase/merge without invoking a reviewer. If the
   committed patch changes, obtain matching review evidence again. A local receipt establishes
   review readiness, not permission to merge, push, or publish; follow the user's authorization
   and repository integration process. When upgrading `the-guard` itself across a contract or CLI
   release, run `guard self-update` and synchronize downstream pinned `the-guard` revisions (such
   as `tools/alter-ci/pyproject.toml`, `Dockerfile`, and `uv.lock`) to prevent runtime version drift.

## Continuous boundary governance

Read the full module/layer map and each touched module's `role`, `dependencies` and
`boundary_docs`. Do not deepen host/plugin/adapter coupling in core modules merely because
legacy coupling exists. Owners may be directories or single files. Keep their declarations and
boundary docs synchronized with responsibility changes. Review reads root agent instructions,
`topology.architecture_docs` and detected root blueprints from the committed snapshot, alongside
touched boundaries. Root contract changes require a full review. Changes to a touched module's
boundary can resume with updated evidence.
Task blueprint discovery runs when `review.blueprint_globs` is configured. It selects matching
Markdown paths and excludes `review.operational_ledgers`, which defaults to `["CHANGELOG.md"]`.
One-hop discovery scans changed blueprints in full and only added or removed lines in other
branch Markdown. Incremental review shows modified blueprint diffs first, previews up to four
newly discovered blueprints, and indexes overflow. It summarizes unchanged anchors beyond
12 entries or 4,000 UTF-8 bytes.
Branch-wide `guard check` / `guard topology check` block newly broken document declarations and
stale dependencies while grandfathering untouched legacy declarations. Edit checks reject changed unregistered
production source under governance; protected pushes run static checks before exemptions/receipts.
Run `guard topology audit --json` to inspect whole-repository debt independently of changed-line
ratchets: it reports violations, missing documents, unregistered modules and stale dependencies.
A clean changed-scope check is not a clean whole-repository audit. `topology sync` preserves
curated dependencies when layers or enforcement are enabled; never use discovery to bless a
forbidden import. With both enabled, assign layers and nonempty roles to reported new modules before registering them.

Missing active module paths fail audit. Sync prunes deleted active owners and preserves paths
declared with `retired: true`. Retired paths allow deletions and block additions, modifications,
and inbound imports. Built-in lexical diagnostics apply to rule IDs installed in the target policy.
Branch checks ratchet newly nonexistent module declarations and missing roles in established
layer/dependency governance. Tightened constraints recheck unchanged sources in affected modules.
Review CLI and check-push run deterministic checks against the committed snapshot before providers
or receipts; protected pushes read that snapshot directly without temporary worktrees. Edit guard
ignores paths outside the repository and validates edited policy/configuration contracts.
In local-hook mode, the gate checks the pushed Git ref even if its commit differs from `HEAD`.
A matching `GO` receipt from a retained linked-worktree session can carry forward when the
contract digest and merge-base and patch checks pass.

## GitHub PR mode

When `.guard/config.json` sets `review.integration_mode` to `github-pr`, the main branch is
integrated through GitHub pull requests rather than direct pushes:

1. Commit on the topic branch, push it, and open a PR with `gh pr create`.
2. Run `guard review --github-pr <owner/repo#number>` to audit the committed diff and publish a
   silent `"the-guard review"` GitHub Check Run as `the-guard-reviewer[bot]` (snapshot-bound
   `guard check --github-pr` publishes a separate `"the-guard check"` Check Run; requires
   `checks: write` on the GitHub App or Actions token; use `review.github_publish_mode: "pr-review"`
   or `--github-publish-mode pr-review` for explicit PR review comments). Resolve blocking findings
   or submit `--note` evidence and rerun until `GO`.
3. Merge with `gh pr merge`. In `github-pr` mode the local `pre-push` hook rejects direct pushes
   to the main branch; do not bypass it.

With `both`, the PR workflow is available for review and merge, while direct pushes to the main
branch remain gated by the local `GO` receipt check.

## Report the evidence

Report the checked scope, static result, committed revision, independent review verdict, and
push/landing verification (`guard check-push` or guarded landing gate) result separately. If a
provider is unavailable or a command fails, report the blocker without claiming a `GO` receipt.
Preserve existing instructions and hooks; a local receipt or `pre-push` hook is not server-side
branch protection.

See the [workflow](../../README.md#workflow) and [CLI reference](../../README.md#topology-checks-and-cli-reference)
for command options, exit codes, and configuration.
