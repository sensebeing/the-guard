# Package boundaries

This is the root architecture blueprint declared by `topology.architecture_docs`.
The 12 owners in `.guard/config.json` include both single-file modules and subpackages.

| Layer | Owners | Permitted layers |
| --- | --- | --- |
| foundation | `finding.py`, `git_helpers.py`, `config.py`, `policy.py`, `auto_update.py` | foundation |
| domain | `topology/`, `review/` | foundation, domain |
| workflow | `distill.py`, `hooks.py`, `init.py` | foundation, domain, workflow |
| surface | `__init__.py`, `cli.py` | foundation, domain, workflow |

Layer ceilings do not grant dependencies: each module has a minimal explicit allowlist.
`review` may consume `topology`; `topology` cannot import `review`. Lower layers never
import package exports or CLI. `config.VERSION` owns the version re-exported by the surface.


- `config` validates repository-owned settings (including optional `instruction_file`,
  `review.integration_mode`, `review.github_publish_mode` and `review.rule_scope_globs`) and reads
  committed configuration through `git_helpers`.
  `policy` validates manifest, configured `instruction_file`, and rule documents.
- `finding` defines the static diagnostic contract. `git_helpers` owns Git subprocess repository
  isolation, batched tree and blob reads (`BaseFileReader` + `tree_entries_map`), batched snapshot
  symlink resolution (`resolve_revision_symlinks`, resolving `120000` link targets without reading
  regular-file bodies), batched safe snapshot reads (`read_repository_files_batch`), disk-free stable
  patch-ID streaming (draining producer stderr in bounded memory without temp files), local-vs-origin branch staleness checks (`local_branch_behind_origin`),
  lossless NUL-delimited `.gitignore`-aware worktree file listing (`list_worktree_files`, failing
  closed on Git listing errors inside confirmed worktrees) and byte-exact subprocess reads
  (`git_stdout_bytes`), and
  changed-line diffs. Snapshot readers reuse their tree inventory across
  preload calls. `policy`, `review/documents`, `review/session`, and `review/prompt` share those
  batched primitives so contract validation, symlink alias resolution, and snapshot body reads stay
  O(1) in Git subprocesses.
- `topology/imports` owns Python/JS/TS import extraction and longest-prefix module resolution;
  `paths` owns production exclusions; `discovery` reports inventory (using
  `git_helpers.list_worktree_files` and shared `visible_worktree_files` in Git worktrees to respect
  `.gitignore` while preserving `IGNORED` directory pruning and symlink isolation, falling back to
  `os.walk` outside Git worktrees, filtering binaries with bounded 8 KiB streaming `is_text_file`,
  deriving module candidates via `discover_module_candidates`, and discovering boundary docs from
  the eligible worktree inventory); `configured` enforces declared
  dependencies and layer ceilings at touched import lines and enforces delete-only module retirements.
  Its import-only API compares owner-edge permissions for constraint rechecks.
  `runner` applies installed language diagnostics, batches target snapshot reads and reads baseline
  bodies for files present in the target. `audit` owns dependency evidence for full scans and
  baseline-aware contract drift. Full scans reuse one bounded 8 KiB streaming binary-filtered
  worktree inventory and shared candidate discovery without rereading excluded binaries, and
  worktree contract-drift checks share Git-aware visibility and binary classification. It skips inert assets before reading import evidence and checks
  changed sources and remaining dependency witnesses when ownership is stable. Import permission
  checks reuse parsed imports when the parser input and resolution roots permit it. Audit rechecks production imports
  when dependency, layer, or owner-resolution constraints tighten. `sync` owns the inventory merge
  shared by sync and init without granting observed imports permission. Both validate merged
  configuration before writing. `config` rejects invalid layer edges before these run.
- `review/contract` owns the explicit review contract version, reviewer types, wire schema and
  output validation. `review/github` owns GitHub PR target parsing, publish mode resolution
  (`check-run` default for silent Check Runs, `pr-review` explicit fallback), commit SHA
  preservation/resolution, attributable formatting (`the-guard review` for independent reviews and
  `the-guard check` for deterministic checks), and publication. `repository` owns Git scope, patch identity, receipt carry-forward and
  fsmonitor-isolated snapshot Git calls. `documents` owns review document inventory and binding
  blueprint selection, batching regular-file reads and following safe snapshot symlinks.
  `session` owns scoped contract hashes, rule scope projection, session contract invalidation
  diagnostics (`SessionContractInvalidation`, `diagnose_session_root_contract_invalidation`,
  `evaluate_session_config_invalidation`), and local evidence persistence.
  `provider` owns CLI discovery, priority, read-only candidate resolution (inspecting config,
  binaries, and credentials without launching provider subprocesses or creating config directories),
  isolated Codex home keys (including per-shard 16-hex `codex_shard_scope_key`),
  and cooldowns. `runner`
  owns process execution, stdin prompt delivery and provider stream decoding. `prompt` owns
  snapshot-bound instructions, bounded full-diff inlining, deterministic cross-module shard
  partitioning (`partition_review_shards`), shard/synthesis prompt construction, individual
  blueprint revision indexes, exact per-item budget-omission
  attribution on `_PriorModuleContextUnavailable`, and directory inspection
  commands for eligible bulk deletions. `engine` composes snapshot-bound read-only planning
  (`plan_architecture_review` / `ReviewPlan`, evaluating deterministic topology and contract-drift
  checks before exemption, receipt reuse, or provider selection) with review execution, parallel
  Map-Reduce sharded full reviews for large cross-module branches, and continuation. These modules
  do not implement product policy semantics.
- `init`, `distill`, `hooks` and CLI modules compose those APIs for user workflows. The managed
  `pre-push` hook resolves the push worktree before clearing repository selectors such as
  `GIT_DIR` using the list from `git_helpers`. It finds `guard` on `PATH` or falls back to
  `~/.local/bin/guard` and passes the complete ref update stream.
- `auto_update` owns checkout selection, package-tree digest verification, package activation, `guard self-update`, installed uv-tool repair, global skill symlink repair (including safe cleanup of retired checkout skill symlinks), and background update state in `~/.config/the-guard`. The default installation migrates legacy update metadata and rotates the update log at 512 KiB, keeping one backup. Both CLI entry points use the same checkout selection as package bootstrap. A Git source compares against its own HEAD, and a VCS install compares against its PEP 610 commit. Without per-install provenance, an installed package can use a clean `~/the-guard` checkout at the globally installed commit if its own package digest differs. Bootstrap redirects submodule imports to the checkout, then reloads the Git helpers and updater in dependency order. The original package remains the baseline for CLI delegation. CLI workflows and hooks schedule background updates. Snapshot-bound inspection of the guard checkout from its worktree remains local.
- Review Contract `v3` retains the first reviewed head and binding task blueprint revisions.
  Receipt reuse and carry-forward require the scoped `contract_digest`, which covers
  `REVIEW_CONTRACT_VERSION`, repository configuration, applicable policy rules, root instructions,
  touched-module scoped boundary documents (`scoped_boundary_document_paths` keeps module-root,
  external, non-`AGENTS`/`CLAUDE`/`README`, and `docs/`-subfolder docs always inlined while
  scoping nested sub-package `AGENTS.md`/`CLAUDE.md`/`README.md` docs to touched sub-packages or
  changed symlink targets/aliases in both prompt loading and receipt hashing), global architecture blueprints only when modified in
  `scope.changed_files` (shared via `scoped_contract_document_paths` between receipt hashing and
  `contract_change_causes`), touched module declarations (including `role` and `boundary_docs`),
  one-hop neighbour structural projections (`path`, `layer`, `dependencies`, `retired`, omitting
  free-text neighbour `role` prose from the receipt digest while full prompts still include
  neighbour `role`), and any branch-authored
  `.guard/config.json` delta (`branch_changed` modules and `branch_changed_rules` scoped-rule diffs)
  computed against the merge base. Concurrent upstream edits to untouched global blueprints (such as
  `ARCHITECTURE.md`) or neighbour `role` prose preserve `GO` receipts across rebases; carry-forward
  preserves the last prompt-context snapshot (`last_context_head_sha` / `last_context_merge_base`)
  delivered to the reviewer so the next provider invocation still emits any deferred upstream
  blueprint or neighbour-role deltas even when `contract_digest` is unchanged. Unrelated upstream
  module declarations and unrelated scoped rules stay outside the digest even when the branch
  itself edits `.guard/config.json`, and mechanical `.guard/config.json` rebases with semantically
  identical branch deltas carry forward `GO` receipts and resume incremental sessions without false
  `contract_changed` resets. Routine upgrades preserve `GO` receipts whenever `contract_digest`
  matches (independent of `session_contract_digest` format changes). Scoped retired-table,
  forbidden-pattern and forbidden-import rules affect receipts for the applicable modules. Policy
  rule scope slicing filters out-of-scope rules using optional `review.rule_scope_globs` plus
  fail-closed built-in matchers for `frontend` and `skill` tags (all other tags and manifest/rule
  edits fail closed as applicable). The session digest covers `REVIEW_CONTRACT_VERSION`,
  applicable policy rules' structural metadata (without `detail_body`), global rules, root
  configuration (including `topology.architecture_docs` and `review.rule_scope_globs`) and root
  contract documents (`manifest_file` and optional `instruction_file`). Narrative architecture blueprint bodies
  (`architecture_blueprint_paths`) modified by the branch, touched-module `role` prose edits, and strictly
  upstream applicable rule-detail prose edits preserve an eligible warm session while invalidating
  the receipt and delivering bounded deltas (`## Updated Policy Rules` for rule details) for
  incremental refresh, failing closed to a full review on >8,000-char rule diffs, document-budget
  overflow, branch-authored rule edits, or unreadable history. Branch configuration edits can
  resume when branch-authored declaration and scoped-rule deltas outside currently or previously
  touched modules are unchanged, and across rebases when upstream structural projections on
  touched modules and one-hop neighbours are unchanged. Sessions saved before the root digest was
  introduced require an exact scoped digest match to continue. A full review retains binding
  blueprint revisions for a valid branch baseline.

Without a local checkout, `guard self-update` runs `uv tool upgrade the-guard` and records the
installed package's PEP 610 commit, package-tree digest and CLI update status.
The background scheduler checks its 30-second debounce before Git or digest work. After that
pause, a stale global installation can trigger an immediate background repair. A stale consumer
venv can delegate while the current global installation follows the six-hour update interval.

Provider processes receive an environment cleared of inherited Git repository selectors.
Codex isolation homes trust the worktree and common repository root, pin
`approval_policy = "never"` in isolated `config.toml` and `-c approval_policy="never"` on both
`codex exec` and `codex exec resume`, and provider stream decoding combines stderr with structured
stdout errors so quota or auth failures trigger provider cooldowns.

For both `codex exec` and `codex exec resume`, static reviews disable each `[mcp_servers]`
entry discovered in `.codex/config.toml` layers up to the active worktree's Git root. A single
`-c` override sets `enabled=false` for each discovered server in a TOML inline table, preserving
literal names that contain dots. The isolated Codex home omits user MCP configuration, and a
linked worktree uses its own project configuration layers.

Iterative fix-and-re-review rounds rerun plain `guard review`. An eligible incremental review
prefers its current session provider. New reviews follow `priority_order`, which defaults to
`codex > agy > claude`. Persistent failures defer providers using `provider_cooldowns` for
15 minutes by default. The TTL is configurable through `THE_GUARD_REVIEW_COOLDOWN_SECONDS`.
Providers still in cooldown follow the active choices and become eligible in their original
order at expiration. `guard probe --reprobe` clears cooldowns. `--provider` and
`THE_GUARD_REVIEW_PROVIDER` set the first choice for one invocation and leave the provider
configuration untouched. Transient failures retry twice with 10- and 20-second backoff before
failover. The retry count (up to three)
and backoff are configurable through `THE_GUARD_REVIEW_TRANSIENT_RETRIES` and
`THE_GUARD_REVIEW_RETRY_BACKOFF_SECONDS`. The default stall and runaway limits are 600 and 1800
seconds. `--force` starts a full review and prints a warning when it bypasses reusable evidence.
All providers receive prompts on stdin; full reviews default to `high` effort and incremental
reviews default to `medium` effort (`THE_GUARD_INCREMENTAL_EFFORT` > `THE_GUARD_REVIEW_EFFORT` >
`provider_models.<provider>.incremental_effort` > explicit `effort: "low"` > `"medium"`, automatically
restoring full-mode effort when `resume_failed` falls back to a full run). Agy receives a
`stream-json` user event and resumes via `--conversation`. Every `repository` snapshot Git call injects
`-c core.fsmonitor=false`, so a wedged worktree fsmonitor cannot stall review. Full runs record the
objective cause in bounded run metadata as `full_review_reason`: `force`, `no_prior_session`,
`contract_changed`, `no_incremental_delta`, `provider_changed`, `missing_session_id` or
`resume_failed`. Session contract invalidation records up to five exact triggering paths in
`contract_change_causes` and structured semantic tags (such as `root_config:<key>`, `root_doc:<path>`,
`review_selector:<key>`, `non_owned_module:<path>`, `non_owned_rule:<key>`, `rule_detail:<id>`,
`applicable_rules_changed:<id>`, `upstream_base_config`, `new_reviewable_files_in_prior_diff`,
`new_blueprints_under_config`, `legacy_session_missing_digest`, `prior_contract_unavailable`, or
`prompt_context:<message>`) in `contract_change_details` (omitted when empty), without blaming
unrelated touched blueprints or module boundary docs; `repository.contract_change_causes` remains
the receipt-level diagnostic helper. `guard review --plan [--json]` (and `plan_architecture_review`)
runs the same decision pipeline read-only—checking committed-snapshot static gates, exemptions,
receipt reuse, session invalidation, branch deltas, incremental prompt construction, and read-only
provider selection (including in-memory `--reprobe` simulation and matching unavailable-provider
errors) with zero LLM calls, zero provider binary launches, zero temp-file writes, and zero
local or delegated auto-update triggers—and rejects `--github-pr`. Run metadata and `index.jsonl` record `prompt_bytes`
and the selected `model` and `effort` when set. Log retention protects the ten newest runs
globally, including runs from deleted worktrees, and up to four runs per active worktree
within seven days of the newest run. Other runs fill the remaining slots in the 30-run
target. `index.jsonl` rotates at 2 MiB with a single backup. `ReviewRunLogger` appends unique
per-run suffixes, synchronizes `index.jsonl` writes with an in-process thread lock plus
`fcntl.flock`, atomically replaces `latest*.json`, and allows intermediate Map shard runs
(`update_latest=False`) to leave `latest.json` / `latest-{worktree_key}.json` pointing at the
top-level or Synthesis run.
Isolated Codex homes remove `tmp/`, retain up to 32 sessions, and protect rollout directories
referenced by retained sessions whose worktrees still exist on disk (carrying `codex_home_key`
across detached-`HEAD` and branch-rename incremental resumes).

For small and medium `full` reviews (up to `DEFAULT_FULL_INLINE_MAX_FILES=15` reviewable files,
configurable via `THE_GUARD_FULL_INLINE_MAX_FILES`), `build_review_prompt` directly reuses
`_render_bounded_diff_section` up to `DEFAULT_FULL_INLINE_DIFF_MAX_CHARS=48_000` characters
(configurable via `THE_GUARD_FULL_INLINE_DIFF_MAX_CHARS`; `0` disables inlining and falls back to
the pure manifest), avoiding redundant shell diff round-trips while falling back to tier-ordered
inline previews plus batch read plans for omitted files when the diff exceeds the character budget.
Both `_parse_numstat_entries` and `_render_bounded_diff_section` pair diff chunks with losslessly
obtained NUL-delimited Git path identities (`--numstat -z` / `--name-only -z` with
`-c core.quotePath=false`) and fail closed on any path/chunk mismatch so valid paths containing
spaces or special characters always appear either completely inline or in overflow batch commands.
For large cross-module `full` reviews (`>25` reviewable files across `>=2` module groups without
submodule changes, configurable via `THE_GUARD_SHARD_MIN_FILES` and `THE_GUARD_MAX_SHARDS`, with
`0` disabling sharding), `partition_review_shards` deterministically bin-packs whole modules into
2–4 disjoint `ReviewShard` partitions (never splitting a module across shards) and identifies
tier-0 shared contract/foundation context files. Shard prompts resolve task blueprints from the
complete branch `scope.changed_files` (preserving non-reviewable Markdown references) while
restricting owned diff and boundary scope to the shard. `engine` runs the Map shards concurrently in a
`ThreadPoolExecutor` (each with a distinct 16-hex `codex_shard_scope_key` and `update_latest=False`,
failing closed if any shard errors) and then executes one Reduce Synthesis pass on the main
`codex_home_key` at incremental effort (`medium` by default) delivering the bounded authoritative
snapshot context (`_ReviewSnapshotContext.sections` including root instructions, declared topology,
owner boundaries, and binding task blueprint history) and applicable blocking policy details
alongside shard outputs to deduplicate findings without silent drops and audit cross-shard contracts,
storing its `session_id` in the single `ReviewSessionState` for seamless incremental Round 2
continuation. If Synthesis fails after Map completes, `engine`
deterministically merges and deduplicates shard `NO-GO` findings (`session_id=""`) when any shard
found blockers, and re-raises (never returning `GO`) when all shards were `GO`.

Policy meanings live in the installed rule Markdown, not duplicate Python rule dictionaries.
Discovery reports observed structure; it never grants ownership or changes declared constraints.
Review reads committed snapshots. Only the local workflow writes receipts, logs and configuration.

Full prompts read the committed root instructions (`instruction_file`, falling back to `manifest_file` prose; an explicitly configured `instruction_file` is validated by `policy.validate_instruction_file` across policy, digest, and prompt consumers), architecture blueprints and touched
module scoped boundary documents (emitting a compact single-line pointer for untouched nested
sub-package boundary docs). `## Declared topology` always projects module entries by scope and
renders compact JSON (including when `.guard/config.json` is modified by the branch, with a note
to inspect `.guard/config.json` via its batch diff instead of dumping the full file): touched
modules retain full declarations (including `role` and `boundary_docs`), one-hop
upstream/downstream neighbours retain `path`, `layer`, `dependencies`, `retired`, and `role`, and
unrelated modules keep structural fields (`path`, `layer`, `dependencies`, `retired`) while
directing reviewers not to dump full `.guard/config.json` or `ARCHITECTURE.md`; when prompt
construction receives a clean `SnapshotPreflight` bound to the same snapshot, scope, and config
(as passed by the CLI review path), non-empty preflight-enforced static rule arrays
(`retired_tables`, `forbidden_patterns`, `exclusive_sql_owners`) are folded into compact
statically-enforced summaries in rendered prompts without altering scoped receipt digests
(`_scoped_config_payload`), whereas direct Python API calls without a matching clean preflight
retain the complete constraint entries (and incremental API continuations without a matching clean
preflight explicitly include scoped static topology constraints for the target snapshot). Root instructions, root `ARCHITECTURE.md` and touched module
`AGENTS.md` / `CLAUDE.md` have priority with a 60,000 UTF-8 byte per-file limit. Other reference
documents have a 24,000 UTF-8 byte limit. The document section has a 180,000 UTF-8 byte budget.
Oversized documents use a heading index with `<start>-<end>` line ranges and bounded `sed -n` /
`git grep -n` snapshot read commands (directing reviewers not to dump full oversized documents with
bare `git show`).
Incremental prompts send prior findings, rebuttal evidence, the verified change, and new or
changed boundary, architecture blueprint, declared module `role`, applicable policy rule detail
(`## Updated Policy Rules`), and task blueprint context.
A same-patch rebase (including mechanical `.guard/config.json` rebases with semantically identical
branch deltas) with updated touched boundaries, architecture blueprints, touched/one-hop-neighbour
`role` prose, upstream applicable policy rule details, or drifted/updated task blueprints — as well as
same-`HEAD` contract/blueprint refreshes — resumes when the verified session can
inspect the bounded delta without exceeding the 8,000-character rule-diff limit or document budget
(failing closed to a full review with exact `contract_change_causes` and `contract_change_details` otherwise). Both full and
incremental prompts enforce High-Signal Blocking tiering (separating hard-blocking defects from
non-blocking suggestions); incremental prompts add anti-escalation guardrails and, when continuing
from a prior `GO` round, a prior-`GO` scope guardrail keeping untouched approved code settled. The
prompt shows declared boundary additions and removals by module, including
transfers of unchanged documents, as well as declared module role changes and bounded
architecture blueprint diffs. An unchanged-head rebuttal uses the session history.
The manifest supplies the allowed finding IDs for prompts, output schemas and verdict validation.
A `NO-GO` verdict requires at least one blocking finding.

`review.blueprint_globs` defaults to an empty array. When configured, `review/documents` selects
matching Markdown blueprints and discovers one-hop references from their full bodies at the
merge base, reviewed revisions, and HEAD. Other Markdown contributes references from added or
removed lines in the current branch diff. `--note` also contributes references. Persisted anchors
without branch changes are retained as evidence and their outgoing links are skipped. Links
beginning with `./` or `../` resolve against the source document directory. Other links try the
repository root first and then the source directory, using the tree where the link appears.
Selection excludes unchanged, already loaded contracts before allocating up to four inline
preview slots. Previews prioritize unchanged referenced merge-base evidence, then changed
merge-base blueprints, then branch blueprints. The merge base supplies immutable Anchor 0.
Each changed blueprint and referenced merge-base document retains ordered revisions for every
distinct reviewed body. Inline previews include the bounded baseline body and a bounded diff
from that baseline to each subsequent distinct reviewed revision. Any reviewed body that differs
from HEAD also includes a bounded diff to HEAD or a deletion marker. Symlink-backed blueprints
compare resolved bodies.
Incremental prompts show modified blueprint diffs first and preview up to four newly discovered
blueprints in priority order. They index overflow by revision. Unchanged anchors are shown
individually up to 12 entries and 4,000 UTF-8 bytes, then summarized as a count.
The prompt indexes revisions outside the inline previews. For bulk deletions it groups eligible
merge-base blueprints by directory with commands to recover their paths. Pinned deletions join
the group when their eligible count exceeds the bulk threshold and their recorded bodies match
Anchor 0. The prompt lists the distinct prior revisions for those grouped pins once and states
that their bodies matched Anchor 0. Small pinned sets, symlink-backed blueprints, blueprints
present at HEAD or absent from the merge base, and blueprints with distinct reviewed bodies
keep individual revision entries. The stored anchor history retains every applicable revision
and survives provider restarts, verified rebases, and changes to discovery settings.
`review.operational_ledgers` excludes explicit repository-relative paths from discovery and
defaults to `["CHANGELOG.md"]`. A `GO` receipt records the review contract digest and the
blueprint revisions it covered. Reuse requires coverage of the applicable retained revisions
and equivalent configured and retained blueprint bodies across replayed snapshots; across a
rebase, configured blueprints count only when the replayed branch changed them or their symlink
targets, while retained blueprint revisions remain fail-closed. Scope,
exemptions and prompts share applicable
retained history across linked worktrees, including when new discovery is disabled. Sessions
already landed in the target merge base contribute only retained blueprints whose resolved
paths the candidate branch changes, so merged unrelated branches cannot pollute new scopes or
invalidate rebased receipts. An unlanded linked-worktree session contributes its history only
when its branch changed files overlap the candidate scope, comparing safe snapshot symlink
targets so either alias of a blueprint counts. Changes
limited to non-contract reports or plans remain review-exempt.

Full and incremental prompts direct reviewers to inspect the complete touched subsystem at the
target snapshot and compare it with the immutable merge-base Anchor 0, prior reviewed branch
blueprints, and referenced evidence. Rule Markdown supplies the blocking criteria, including
binding scope and authorized simplification in [Architecture Simplicity](presets/rules/architecture-simplicity.md).

`guard check`, branch-wide `guard topology check`, and protected-push hooks reject
new missing declared documents and newly stale dependency edges. An edited production
file without a declared module also fails the edit guard. Untouched baseline debt stays
grandfathered; `guard topology audit` reports the full repository debt. Changes to module
responsibilities require synchronized configuration and authoritative boundary docs.
With stable ownership and import resolution, the stale-dependency ratchet checks
changed files first and scans unchanged sources only for edges that may have lost their last import.
`guard topology sync` refreshes inventory without granting observed imports permission.
Modules declared with `retired: true` keep their reserved paths after the last file is deleted.
They have no declared dependency edges or active boundary documents. Changed files under retired
paths and inbound imports trigger service-boundary checks. A new retirement also rechecks
unchanged inbound imports throughout the repository. Active declarations cannot be nested
within a retired path.

Review CLI, `guard check --github-pr`, check-push and protected-push checks read the exact target Git snapshot directly,
without creating temporary worktrees. Review CLI subcommands (`run`, `check-push`, `probe`, `publish-github`)
accept `--base` as an alias for `--main-branch`; because `resolve_base_ref` already prefers
`refs/remotes/origin/<name>` for bare names, review CLI warns on stderr only when an explicit
`refs/heads/<name>` override is strictly behind `origin/<name>`, whereas `guard check --base <ref>`
warns on stderr (preserving `--json` stdout) whenever `<ref>` resolves to a stale local branch behind
`origin/<name>`. When exact
`(worktree, branch)` session lookup misses, `engine` falls back via `_find_matching_prior_session`
(exact `patch_digest` across branch rename/detached `HEAD`, or same-worktree detached-`HEAD`
overlapping paths) without bypassing contract or delta checks, and receipt resolution runs
whenever `not force` even if an old branch session has a stale contract digest. Bounded diff
previews exclude already-inlined files from `Session Batch Read Plan` commands. `guard review check-push --head <rev>` verifies a
specific commit or ref and defaults to `HEAD` when omitted, and `--json` emits structured status output
(`status`, `provider`, `digest`, `head_sha`, `merge_base`, `detail`, plus `findings` on static failure). Exact snapshot reads use committed
submodule metadata, reject unavailable blobs and disable working-tree rename inference for both
baseline and target reads. Binary assets do not count as import coverage. Dirty local files
cannot alter the verdict. Deterministic
findings block provider execution and receipt acceptance; the Python review engine remains the
pure independent-review entry point. Loaded configuration, policy and contract digests pass
directly to review consumers instead of being reloaded by each helper.
`config.py` requires a regular configuration file and normalizes legacy import declarations only
when a consumer explicitly loads a historical baseline.
During default-state migration, `auto_update` holds both locks through the checkout, tool, skills
and metadata writes. It retires the legacy files only after a successful update that replaces or
verifies the installed guard. The cutover assumes older executables are no longer launched
after that replacement.
The protected-push hook uses Git's local and remote commit IDs, including object-only replayed
commits. Repository review can carry forward a matching `GO` receipt from a retained session in
another linked worktree when its contract digest and applicable merge-base and patch checks pass.
Audit reports all missing module paths. Drift blocks modules deleted since the baseline or newly
registered at nonexistent paths, while grandfathering baseline debt. Newly registered modules
require roles once layer/dependency governance is established; sync prunes deleted owners and
incoming dependency edges. Edit guard accepts single-path (`file_path` / `path`) and Codex `apply_patch` multi-file payloads (`Add File`, `Update File`, `Delete File`, `Move to`), ignores external paths, validates edited policy/configuration, and batches topology checks across all in-repo paths. Contract classification includes implicit module README
files and safe symlink targets; changing those documents selects their declaring modules for
review context. Dependency drift retains baseline language coverage when the final source file
is deleted, without treating unsupported-language modules as fully observable.
