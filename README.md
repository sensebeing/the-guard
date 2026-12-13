# the-guard

[![MIT license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![Zero runtime dependencies](https://img.shields.io/badge/runtime_dependencies-0-green.svg)](pyproject.toml)
[![skills.sh](https://img.shields.io/badge/skills.sh-sensebeing%2Fthe--guard-black)](https://skills.sh/sensebeing/the-guard)
[![GitHub stars](https://img.shields.io/github/stars/sensebeing/the-guard?style=social)](https://github.com/sensebeing/the-guard/stargazers)

**Let your whole team build with AI.**

Architecture guardrails for teams building software with AI.

When anyone can generate a working patch with an AI agent, the hard part is keeping the codebase coherent. A feature can pass tests while placing a business rule in the wrong service, duplicating a state machine, or leaving a replaced code path alive.

`the-guard` puts your team's architecture rules in the repository so coding agents read them before writing code, deterministic checks catch structural regressions during edits, and a separate reviewer agent challenges committed changes before merge.

| Without `the-guard` | With `the-guard` |
| --- | --- |
| A coding agent adds an order-status badge by recalculating status rules inside a UI component, or fixes a bug by wrapping a broken query in a retry loop. Unit tests and linters pass, so the shortcut merges into `main`. | The agent reads `AGENTS.md` and module owner docs before editing. `guard check` blocks forbidden imports and SQL ownership violations during edits, and `guard review` runs a separate reviewer agent before merge that cites `guard.single-source-of-truth` and requires a root-cause fix at the owner boundary. |

[中文文档](README.zh-CN.md) · [Quick start](#quick-start) · [Presets & rules](#presets-and-the-14-engineering-quality-rules) · [Workflow](#workflow) · [Configuration](#configuration) · [Skill](skills/the-guard/SKILL.md) · [Onboarding guide](skills/the-guard/references/setup.md) · [Benchmarks](#benchmarks)

## Get started in 30 seconds: paste to your agent

Paste this into Claude Code, Codex, Cursor, Antigravity, or Orca:

```text
Install and set up https://github.com/sensebeing/the-guard for this repository.
Install the global CLI (`uv tool install git+https://github.com/sensebeing/the-guard`),
install the skill (`npx skills add sensebeing/the-guard --global --agent '*'` or symlink from a checkout),
then follow skills/the-guard/references/setup.md to help me choose an onboarding mode (core, full, distill, or hybrid) and verify guard check.
```

## Why we built it

On our team, our product designer uses her own ChatGPT and coding agent to ship production code every day. Once designers, product managers, domain experts, and engineers all contribute through their own agents, a senior architect cannot sit behind every pull request.

Tests check behavior, and linters, formatters, and static analyzers catch style issues and local bug patterns. A green CI pipeline still cannot tell whether a UI component recreated a backend state machine, or whether a bug fix stacked a retry loop over a broken data model.

`the-guard` records those expectations in the repository: which module owns each business decision, which old tables and code paths must be deleted when a replacement lands, and whether a change fixes the root cause at the owner boundary.

## Three defenses, one set of rules

| Stage | Defense | What it does |
| --- | --- | --- |
| 1. Before coding | Rules in `AGENTS.md` / `CLAUDE.md` | Gives the coding agent the policy manifest and module ownership contracts before implementation starts. |
| 2. During editing | Deterministic topology checks and ratchets | Checks module import boundaries, exclusive SQL table ownership, retired-table ratchets, and AST or lexical anti-patterns via `guard check`. |
| 3. Before merge | Independent adversarial agent review | Runs a separate reviewer agent (`codex`, `claude`, or `agy`) on committed Git snapshots to challenge ownership, call topology, and root-cause design before issuing a push receipt. |

## Quick start

### 1. Install

With Python 3.11+ and Git, install one global `guard` CLI for local reviews and hooks,
outside the project's `.venv`.

```sh
uv tool install git+https://github.com/sensebeing/the-guard
```

Install the agent skill (`$the-guard`) for Claude Code, Codex, Cursor, Gemini CLI, GitHub Copilot, or Windsurf:

```sh
npx skills add sensebeing/the-guard --global --agent '*'
```

In Claude Code, you can also install via the plugin marketplace:

```text
/plugin marketplace add sensebeing/the-guard
/plugin install the-guard@the-guard
```

The CLI has no external runtime dependencies. Independent review uses a locally installed `codex`, `claude`, or `agy` CLI.

### 2. Initialize

Inside your Git repository:

```sh
guard init --preset core
guard topology sync
guard check --policy-only
```

This installs the four core rules (Architecture Simplicity, Single Source of Truth, Service Boundaries, and Code Organization), discovers your module inventory, and validates the policy manifest.

To install all 14 rules and enable the local `pre-push` gate:

```sh
guard init --preset full --with-hooks
```

Choose how reviewed changes reach `main`; `--integration-mode` sets the mode explicitly, otherwise
`init` derives it from the install flags:

| Mode | Install | Integration boundary |
| --- | --- | --- |
| `local-hooks` | `guard init --with-hooks` | The local `pre-push` hook verifies a `GO` receipt for the pushed range before a push to the main branch. |
| `github-pr` | `guard init --with-github-workflow` | Push topic branches, open a GitHub PR, publish `guard review --github-pr <owner/repo#number>` silently as a `"the-guard review"` GitHub Check Run (`the-guard-reviewer[bot]`), and merge with `gh pr merge`; the local `pre-push` hook still rejects direct pushes to the main branch. |
| `both` | `guard init --with-hooks --with-github-workflow` | The GitHub PR review workflow is installed, and direct pushes to the main branch still require a local `GO` receipt. |

GitHub PR mode writes `.github/workflows/the-guard-review.yml` (with `checks: write` and
`pull-requests: write`) and expects the `THE_GUARD_APP_ID` and `THE_GUARD_PRIVATE_KEY` repository
secrets. By default `--github-pr` publishes a silent **GitHub Check Run** (`check-run`) with inline
annotations and full findings output so repeated runs do not spam PR review emails (`the-guard review`
for independent reviews, `the-guard check` for snapshot-bound deterministic `guard check` runs); the
GitHub App or Actions token must grant `checks: write`. Set `review.github_publish_mode: "pr-review"` in
`.guard/config.json` or pass `--github-publish-mode pr-review` to opt into PR review comments.

If you maintain a custom `pre-push` hook, resolve the worktree root with
`git rev-parse --show-toplevel` before clearing inherited [Git repository selectors](src/the_guard/git_helpers.py)
such as `GIT_DIR` and `GIT_WORK_TREE`. Invoke the global `guard hook main-push-gate --repo-root "$top"`
with Git's complete stdin update stream.

### 3. Or onboard interactively with the skill

Invoke `$the-guard` (or `/the-guard`) in your coding agent and follow [skills/the-guard/references/setup.md](skills/the-guard/references/setup.md) to choose `core`, `full`, `distill`, or `hybrid` interactively.

## Presets and the 14 engineering quality rules

| Mode | Best fit | What you get |
| --- | --- | --- |
| `core` | Recommended default (4 rules) | Universal architectural invariants: Single Source of Truth, Architecture Simplicity, Service Boundaries, and Code Organization. |
| `full` | Production full-stack (14 rules) | All 4 Core rules plus 10 rules covering data modeling, SQL and call-topology efficiency, event-driven execution, process metadata separation, explicit failure handling, frontend design systems, agent/skill/prompt contracts, LLM contracts, tool schemas, and test quality. |
| `distill` | Codebase-derived | `guard distill` inspects existing modules, tooling, and code samples so your agent can draft rules tailored to your codebase. |
| `hybrid` | Core + codebase topology | The 4 Core rules combined with codebase-distilled module boundaries, SQL table owners, and retired-table ratchets. |

`core` and `full` are built-in `guard init --preset` values; `distill` and `hybrid` are agent-guided workflows. Confirm discovered module boundaries before enforcing them as blocking rules.

### Core preset (4 rules)

| Rule | Focus area | Core invariant |
| --- | --- | --- |
| `guard.architecture-simplicity`<br>[Architecture Simplicity](src/the_guard/presets/rules/architecture-simplicity.md) | Ownership and write convergence | One explicit owner per responsibility and write decision; converge on write, read directly without write locks or reverse-fetching; delete replaced mechanisms instead of stacking defensive rechecks. |
| `guard.single-source-of-truth`<br>[Single Source of Truth](src/the_guard/presets/rules/single-source-of-truth.md) | Canonical state and cutover | One executable definition per business rule, state machine, vocabulary, and filter; complete reader cutover and legacy deletion in the same change without dual-track fallback reads. |
| `guard.service-boundaries`<br>[Service Boundaries](src/the_guard/presets/rules/service-boundaries.md) | Module boundary contracts | Each module performs only the responsibilities declared in its owner contract; shared libraries and UI never duplicate vertical domain logic. |
| `guard.code-organization`<br>[Code Organization](src/the_guard/presets/rules/code-organization.md) | Cohesion and acyclic structure | Cohesive module, class, and method responsibilities, acyclic dependencies, top-level imports, and dead-code deletion; no mechanical file splitting or MRO method shadowing. |

### Full preset additions (10 rules)

| Rule | Focus area | Core invariant |
| --- | --- | --- |
| `guard.data-modeling`<br>[Data Modeling](src/the_guard/presets/rules/data-modeling.md) | Schema and retired tables | Explicit schema owner and stable semantics; derived data never becomes a competing truth; retired tables are delete-only. |
| `guard.database-query-efficiency`<br>[Database Query Efficiency](src/the_guard/presets/rules/database-query-efficiency.md) | Call fan-out, N+1, and locks | Control end-to-end call fan-out and SQL cost; no duplicate read-only fetches in one action, no N+1 awaited reads in loops, no RPC/LLM calls inside DB locks, and CAS/version checks on lock-free settlement. |
| `guard.event-driven-execution`<br>[Event-driven Execution](src/the_guard/presets/rules/event-driven-execution.md) | Events, watermarks, and queues | Real events or messages drive execution; async work queues guarantee single-watermark discovery, terminal settlement per row, and starvation prevention; no unapproved polling or timers. |
| `guard.process-adjunct-not-truth`<br>[Process Adjunct, Not Truth](src/the_guard/presets/rules/process-adjunct-not-truth.md) | Business truth vs. metadata | Build fingerprints, prompt versions, and runtime metadata are process adjuncts, not business truth; recovery and continuation rely on business obligations and safe retryability. |
| `guard.no-silent-fallback`<br>[No Silent Fallback](src/the_guard/presets/rules/no-silent-fallback.md) | Explicit failure handling | Never fabricate facts or mask failures behind silent defaults; isolate unknown parts and block only affected unsafe operations. |
| `guard.frontend-product-surface`<br>[Frontend Product Surface](src/the_guard/presets/rules/frontend-product-surface.md) | Design system consumption | Consume design system, components, and pages in order; keep business state, navigation, and presentation in their respective owners. |
| `guard.agent-skill-prompt`<br>[Agent, Skill and Prompt Contracts](src/the_guard/presets/rules/agent-skill-prompt.md) | Prompt and runtime symmetry | Keep skills, prompts, tool schemas, and runtime gates symmetric; runtime injects deterministic context, code enforces hard safety gates, and prompts never copy state machines or schemas. |
| `guard.llm-contract-quality`<br>[LLM Input and Contract Quality](src/the_guard/presets/rules/llm-contract-quality.md) | Model input and output schemas | Distinguish confirmed facts from candidates in model inputs; normalize valid variants, preserve parse/refusal diagnostics, and never guess identity or business facts. |
| `guard.tool-authoring`<br>[Tool Authoring](src/the_guard/presets/rules/tool-authoring.md) | Flat tool schemas and lifecycle | One domain resource and homogeneous authorization per tool; flat action-discriminated schemas (no nested envelopes, parallel arrays, or open dicts); expose intent parameters only and remove retired tools end-to-end. |
| `guard.test-case-quality`<br>[Test Case Quality](src/the_guard/presets/rules/test-case-quality.md) | High-signal invariant tests | Resident tests protect core business invariants and state what failure means; assert observable behavior rather than mock-only calls or source-text mirrors. |

## Workflow

```mermaid
flowchart TD
    A["Contributor (Designer / PM / Engineer) + Coding AI"] --> B["Read AGENTS.md & module contracts"]
    B --> C["Implement change & run guard check"]
    C --> D["Commit on topic branch"]
    D --> E["Run independent guard review"]
    E -->|Blocking architectural findings| F["Refactor root cause or supply contract rebuttal"]
    F --> D
    E -->|GO receipt issued| G["Verify receipt via guard check-push / pre-push hook"]
    G --> H["Merge & ship with confidence"]
```

1. The coding agent reads root policies in `AGENTS.md` and touched modules' owner docs before editing.
2. Run `guard check --base origin/main` during development to catch boundary or AST violations early.
3. Commit changes on a topic branch and run `guard review` so a separate reviewer agent audits the committed diff against your rules.
4. When the reviewer flags a structural issue, fix the root cause across the pattern, or rebut with code and contract evidence via `guard review --note "<evidence>"`.
5. Run `guard check-push` (or use the `pre-push` hook installed by `--with-hooks`) to verify that a valid `GO` receipt matches the committed patch before pushing to `main`.
6. In GitHub PR mode (`review.integration_mode=github-pr`), push the topic branch, open a PR with `gh pr create`, publish the independent review with `guard review --github-pr <owner/repo#number>`, and merge with `gh pr merge`; direct pushes to `main` are rejected. With `both`, the PR workflow is available and direct pushes to `main` remain gated by the local `GO` receipt check.

### An example from daily work

Suppose a designer asks her coding agent to add an order-status badge to a screen, and the agent computes the status rule inside the UI component instead of using the orders service that already owns that logic.

A linter sees valid syntax and types. `guard check` blocks forbidden cross-layer imports deterministically, and `guard review` cites the orders service contract under `guard.single-source-of-truth` and asks the agent to consume the backend's canonical status field. The designer hands that feedback to her agent, switches the UI to read the backend field, reruns `guard review` for a `GO` receipt, and merges cleanly.

### GitHub Action

Use `sensebeing/the-guard@main` in a workflow to run checks and publish attributable PR reviews.
`guard init --with-github-workflow` writes this template to `.github/workflows/the-guard-review.yml`.

```yaml
- uses: sensebeing/the-guard@main
```

## Where it fits

| Tool category | What it does best | What `the-guard` adds |
| --- | --- | --- |
| Linters and formatters ([Ruff](https://github.com/astral-sh/ruff), ESLint) | Fast checks for syntax, style, formatting, and local bug patterns. | Semantic ownership rules and cross-module architectural review. |
| Static and security analyzers ([Semgrep](https://github.com/semgrep/semgrep)) | Pattern-based security and correctness rules. | A shared contract linking agent instructions, module docs, and pre-merge design review. |
| Dependency validators ([dependency-cruiser](https://github.com/sverweij/dependency-cruiser)) | Language-specific dependency graphs and import rules. | Python and Swift topology ratchets paired with LLM architectural review. |
| Coding agents (ChatGPT, Claude Code, Codex) | Write features, refactor code, and fix bugs quickly. | A separate reviewer session that challenges shortcuts before code lands on `main`. |
| AI PR reviewers and context graphs (CodeRabbit, Greptile, PR-Agent, code-review-graph) | Diff bug hunting, PR summaries, and AST call-graph retrieval on pull requests. | One shared contract across pre-coding `AGENTS.md` and module owner docs, zero-token topology and debt ratchets during edits, and adversarial pre-merge review with local push receipts. |

## Benchmarks

The complete 50-PR Martian evaluation artifacts are published at [sensebeing/code-review-benchmark](https://github.com/sensebeing/code-review-benchmark), including [benchmark_data.json](https://github.com/sensebeing/code-review-benchmark/blob/main/offline/results/benchmark_data.json) and the [interactive dashboard](https://github.com/sensebeing/code-review-benchmark/blob/main/offline/analysis/benchmark_dashboard.html).


This README uses two tracks. Track 1 is the reproducible GuardBench in [benchmarks/guardbench.py](benchmarks/guardbench.py) (Codex 6.1 `gpt-6.1-sol`, `effort=medium`); Track 2 evaluates all 50 real open-source PRs in Martian's public [code-review-benchmark](https://github.com/withmartian/code-review-benchmark). Full details and per-repository breakdowns are in [benchmarks/README.md](benchmarks/README.md).

### Track 1 - GuardBench

Seven multi-service commits contain 12 violations across seven tools: Ruff, Semgrep 1.185, code-review-graph, deterministic guard check, Claude Code raw, Codex 6.1 raw, and the complete the-guard path.

| Tool | Corrupt cases caught | Violation recall | Clean case-7 false positives | Noise / anti-architectural fixes | Rule-ID attribution |
| --- | ---: | ---: | ---: | --- | ---: |
| Ruff | 0/6 | 0/12 | 0 | 0 | 0% |
| Semgrep 1.185.0 | 0/6 | 0/12 | 0 | 0 | 0% |
| code-review-graph | 0/6 | 0/12 | 0 | 0 | 0% |
| guard check | 4/6 (66.7%) | 5/12 (41.7%) | 0 | 0 | 100% |
| Claude Code raw | 6/6 | 11/12 (91.7%) | 0 | 6 speculative findings (24%) | 0% |
| Codex 6.1 raw (gpt-6.1-sol) | 6/6 | 7/12 (58.3%) | 0 | 1 anti-architectural build_sha fix (case-6) | 0% |
| the-guard full (gpt-6.1-sol) | 6/6 | 12/12 (100%) | 0 | 0 (12/12 root-cause aligned) | 100% |

### Track 2 - real open-source PRs

Comparison across all 50 real open-source PRs from Martian's public [code-review-benchmark](https://github.com/withmartian/code-review-benchmark) (Sentry, Grafana, Cal.com, Discourse, and Keycloak):

| Product | Evaluated scope | Precision | Recall | F1 |
| --- | --- | ---: | ---: | ---: |
| **the-guard (full + agy gemini-4-carbon-high, Core 158)** | **Martian 50-PR Code Review Bench** | **59.1%** | **75.9% (#1)** | **66.5% (#1)** |
| **the-guard (full + agy gemini-4-carbon-high, All-173)** | **Martian 50-PR Code Review Bench** | **59.7% (#1)** | **71.1% (#1)** | **64.9% (#1)** |
| **the-guard (full + agy gemini-4-carbon-high, Strict 139)** | **Martian 50-PR Code Review Bench** | **56.9%** | **77.0%** | **65.4%** |
| Cubic v2 | Martian 50-PR aggregate | 57.8% | 57.8% | 57.8% |
| Qodo Extended v2 / PR-Agent | Martian 50-PR aggregate | 58.9% | 55.5% | 57.1% |
| Augment | Martian 50-PR aggregate | 50.8% | 58.4% | 54.3% |
| Qodo v2 | Martian 50-PR aggregate | 47.5% | 59.5% | 52.8% |
| Cursor BugBot | Martian 50-PR aggregate | 52.8% | 43.4% | 47.6% |
| GitLab Duo | Martian 50-PR aggregate | 46.9% | 47.4% | 47.1% |
| Devin Review | Martian 50-PR aggregate | 59.3% | 38.7% | 46.9% |
| Greptile v4.1 | Martian 50-PR aggregate | 44.7% | 48.6% | 46.5% |
| Gemini Code Assist v2 | Martian 50-PR aggregate | 40.3% | 51.4% | 45.2% |
| GitHub Copilot Review v2 | Martian 50-PR aggregate | 35.2% | 63.0% | 45.1% |
| Sourcery | Martian 50-PR aggregate | 38.1% | 49.7% | 43.1% |
| Claude Code | Martian 50-PR aggregate | 42.3% | 41.0% | 41.6% |
| CodeRabbit | Martian 50-PR aggregate | 30.7% | 60.1% | 40.6% |

Reproduce Track 1 with python3 benchmarks/guardbench.py; the command uses no model tokens unless --with-review is supplied.

## Design principles

1. `guard.single-source-of-truth`: Every business rule, state machine, vocabulary, and classification has a single canonical owner. Consumers render or forward results instead of recalculating them.
2. `guard.architecture-simplicity`: Fix root causes at the owner boundary. Delete replaced code paths, legacy tables, and compatibility shims in the same change rather than stacking retries or fallback branches.
3. Preserve real safety boundaries: Simplification keeps authentication, tenant isolation, concurrency locks, idempotency, and transactional integrity at the write boundary.
4. Evidence over ceremony: Reviewers must cite concrete file paths and contract violations. When the code is already right, a factual rebuttal (`guard review --note`) resolves the finding without cosmetic edits.

See the [core rule definitions](src/the_guard/presets/rules/architecture-simplicity.md) and the full 14-rule [preset catalog](skills/the-guard/references/preset-catalog.md).

## Independent review

`the-guard` discovers locally available agent CLIs (`codex > agy > claude` by default) and reviews committed Git snapshots:

```sh
guard probe --priority-order codex,agy,claude
guard probe --provider-model codex=gpt-6.1-sol:high
guard review --provider codex
guard review --json --github-pr owner/repo#123
guard review publish-github --pr owner/repo#123 --input-json review.json --json
guard review run --force
guard review check-push
```

Initial reviews inspect the full changed file scope before reporting high-confidence blockers, and follow-up runs on the same branch resume the verified reviewer session to check fixes and new deltas. Review prompts bind reads to committed Git refs (`base..head`) and forbid file writes, test execution, or subagent spawning. Linked worktrees share receipts and retained sessions under the Git common directory. The local pre-push gate checks the commit Git is pushing, including object-only replays, and can carry verified `GO` evidence forward from another linked worktree when the contract and patch match or the replay introduces no reviewable delta on an advanced baseline.

All providers default to `high` effort. Agy reads prompts over stdin as `stream-json`, so prompt size is independent of the OS argument limit. Persistent provider failures add a 15-minute entry to `provider_cooldowns`. During that window new reviews try non-cooled providers first in configured priority order. `guard probe --reprobe` clears cooldowns. Both `--provider` and `THE_GUARD_REVIEW_PROVIDER` set the first choice for one invocation and leave the provider configuration untouched.

When a rebase keeps the branch patch identical and updates a touched module's boundary documents or its declared `boundary_docs` list, an eligible review session resumes with the changed context and requires a fresh receipt. If the refresh lacks an inspectable delta, review starts a new full session. Snapshot document budgets count UTF-8 bytes, with 60,000 bytes for each primary owner document, 24,000 for each secondary document, and 180,000 in total.

Review run metadata and `index.jsonl` record `prompt_bytes` and the selected `model` and `effort` when set. The ten most recent runs remain available even after their worktrees are deleted. Each active worktree also keeps up to four runs within seven days of the newest run.

## Configuration

`.guard/config.json` is optional and must be a regular file when present. By default, `guard`
reads the policy block in `AGENTS.md`. Configuration supports custom paths, review scopes, and
declarative topology constraints. See the multi-service [configuration example](examples/config.example.json).

```json
{
  "manifest_file": "AGENTS.md",
  "detail_dir": "docs/standards/rules",
  "main_branch": "main",
  "review": {
    "blueprint_globs": ["docs/design/*.md"],
    "operational_ledgers": ["CHANGELOG.md"]
  },
  "topology": {
    "modules": [{"path": "src/legacy_jobs", "retired": true}],
    "forbidden_imports": [{"scope_prefixes": ["src/ui/"], "imports": ["internal.storage"]}],
    "exclusive_sql_owners": [
      {
        "table": "jobs",
        "owners": ["src/storage/jobs.py"],
        "rule_id": "guard.single-source-of-truth",
        "message": "Use the jobs owner API."
      }
    ],
    "retired_tables": [
      {"scope_prefixes": ["src/"], "tables": ["old_jobs"], "rule_id": "guard.data-modeling"}
    ],
    "forbidden_patterns": [
      {
        "scope_prefixes": ["src/ui/"],
        "literal_or_regex": "/private-owner-state",
        "literal": true,
        "rule_id": "guard.service-boundaries",
        "message": "Consume the public owner projection."
      }
    ]
  }
}
```

The optional `review.integration_mode` key accepts `local-hooks`, `github-pr`, or `both` and
selects the integration boundary that `guard init` records and the `pre-push` gate enforces.
The optional `review.github_publish_mode` key accepts `check-run` (default, silent GitHub Check
Runs requiring `checks: write`) or `pr-review` (explicit PR review comments); CLI
`--github-publish-mode` overrides the configured value.

`review.blueprint_globs` opts task blueprint discovery into repository-relative glob patterns.
The default empty array skips discovery. `review.operational_ledgers` lists repository-relative
files to exclude from discovery and defaults to `["CHANGELOG.md"]`. Previously reviewed
blueprints retain their revision history after discovery settings change.
One-hop discovery reads matching blueprints in full and uses only added or removed lines from
other Markdown in the current branch diff. Incremental reviews show bounded diffs for modified
blueprints first, preview up to four newly discovered blueprints, and index overflow by revision.
The prompt summarizes unchanged anchors when they exceed 12 entries or 4,000 UTF-8 bytes.
Changes to a configured blueprint require review. Receipt reuse requires coverage of the
applicable retained revisions and equivalent blueprint bodies across replayed snapshots.

The policy manifest lives between `<!-- the-guard-policy:start -->` and `<!-- the-guard-policy:end -->` in `AGENTS.md`:

```yaml
schema: the-guard-policy/v1
rules:
  - id: guard.service-boundaries
    severity: block
    scope: [backend, frontend]
    summary: Each module owns only its declared responsibilities.
    details: docs/standards/rules/service-boundaries.md
    checker: static-plus-review
```

To suppress a specific static finding inline, add a comment with at least 8 characters of explanation:
`# guard-exempt guard.architecture-simplicity: concrete reason here`

Reviewer behavior can be configured with `THE_GUARD_REVIEW_CONFIG`, `THE_GUARD_REVIEW_PROVIDER`, `THE_GUARD_REVIEW_MODEL`, `THE_GUARD_REVIEW_EFFORT`, `THE_GUARD_REVIEW_COOLDOWN_SECONDS`, `THE_GUARD_REVIEW_STALL_SECONDS`, `THE_GUARD_REVIEW_HEARTBEAT_SECONDS`, `THE_GUARD_REVIEW_MAX_SECONDS`, and `THE_GUARD_REVIEW_LOG_DIR`. Provider discovery persists to `~/.config/the-guard/review-agent.json`.
The same directory holds updater metadata and logs by default. Legacy updater metadata in
`~/.guard` migrates during the next update using the default state directory after any running
legacy updater releases its lock. `THE_GUARD_STATE_DIR` and
`--state-dir` override the updater location. The updater rotates `auto_update.log` at 512 KiB and
keeps one backup. Background checks avoid Git and package hashing during the first 30 seconds
after a scheduled update and honor a six-hour interval when the global tool is current.

## Topology checks and CLI reference

```sh
guard distill --repo-root . --json
guard topology sync --repo-root .
guard topology check --base origin/main
guard topology audit --repo-root . --json
guard check --file src/api.py --file app/Screen.swift --json
```

Declare `topology.layers` as allowed target layers, for example
`{"core": [], "plugin": ["core"]}`; sibling plugin imports are forbidden unless explicitly
allowed. Module paths support directories and single files such as `src/core/config.py`.
Give modules a `layer`, single-owner `role`, `dependencies`, and `boundary_docs`; declare root
blueprints in `topology.architecture_docs` using safe repository-relative paths.
Use `retired: true` to reserve a module path for deletion. Retired modules may omit `layer`,
`languages`, `boundary_docs`, and `role`. They cannot declare dependencies or receive declared
dependencies or inbound imports. Checks block additions and modifications under the retired path.
Retiring a module also checks unchanged callers throughout the repository. Active module
declarations cannot use paths within a retired module.
Set `enforce_module_dependencies: true` to reject undeclared internal imports. Declared
edges must also obey the layer ceiling at config load; editing dependencies cannot legalize
an upward import. Python AST and JS/TS literal imports (including relative paths, multiline
imports, re-exports, `require` and dynamic `import`) share module resolution. Ambiguous
package aliases and computed imports are not resolved; use explicit paths for enforceable edges.

`topology sync` preserves roles and boundary documents, and preserves curated dependencies
whenever layers or dependency enforcement are configured. With both enabled, newly discovered
modules are reported as `unregistered_modules` until you assign their layers explicitly.
`topology audit` scans repository text files, including unchanged legacy code, and reports
violations, missing declared boundary documents, unregistered modules and unused declared
dependencies. Stale-dependency checks apply only to modules with Python/JS/TS production
source whose remaining files have inert documentation/configuration extensions; unsupported
component files also prevent assuming zero imports. Built-in Python and Swift checks emit only
rule IDs declared in the target policy. Production exclusions apply to built-in language
and active-module dependency checks. Explicit rules apply to their declared scopes. Violations or missing documents fail the audit; unregistered modules and stale
dependencies additionally fail governed repositories. Exit codes are 0 (pass) and 2 (fail).
Branch-wide `guard check` and `guard topology check` reject newly missing declared documents
and newly stale dependencies while grandfathering untouched legacy declarations. With governance
enabled, edited production files must have a registered owner, including in the edit hook;
protected pushes run deterministic checks before review exemptions or receipts.
Audit also fails on missing module paths. Sync prunes deleted governed modules and their incoming
dependency edges. Branch checks reject newly nonexistent module declarations and require nonempty
roles on new modules in established layer/dependency governance. Tightening dependencies or layers
rechecks affected existing production imports even when those source files are unchanged.
`guard review` and `guard check-push` run deterministic checks against the committed snapshot before
invoking a provider or accepting a receipt. Protected pushes use the same snapshot checks without
temporary worktrees. The edit hook ignores external paths and validates policy/configuration edits.
Update configuration and authoritative documents together when responsibilities change.
Review loads root agent instructions, `architecture_docs`, existing `ARCHITECTURE.md` /
`docs/architecture.md`, the complete module/layer map and touched modules' boundary documents
from the reviewed snapshot, capped at 24,000 characters per document. Document changes invalidate
prior review evidence.

| Check layer | What it enforces |
| --- | --- |
| Python AST checks | Write locks inside read-only functions or endpoints; duplicate awaited reads on the same execution path without an intervening write; single-entity awaited reads inside loops or comprehensions. |
| Swift lexical checks | Duplicate awaited reads within the same function scope. |
| Declared topology rules | Layer ceilings, enforced module dependencies, retired modules, `forbidden_imports`, `exclusive_sql_owners`, `retired_tables`, and `forbidden_patterns`. |
| Legacy debt ratchets | Baseline-aware line and function-signature matching so legacy files only fail when a change introduces new violations or fails to reduce touched `retired_tables` references. |

### Commands and exit codes

| Command | Purpose |
| --- | --- |
| `guard init` | Initialize policy manifest and rule files (`--preset core\|full`, `--with-hooks`, `--with-github-workflow`, `--integration-mode`, `--rules-dir`, `--manifest-file`). |
| `guard check` | Validate policy manifest and run deterministic topology checks on changed files (`--policy-only`, `--base`, `--file`, `--github-pr`, `--github-publish-mode`, `--json`). |
| `guard topology sync` / `check` / `audit` | Safely refresh inventory, check changed scope, or audit the whole repository. |
| `guard distill` | Emit repository module inventory, tooling signals, and code samples for agent-assisted rule distillation. |
| `guard review` / `guard review run` | Run independent agent architecture review on committed changes (`--base`/`--main-branch`, `--provider`, `--force`, `--note`, `--github-pr`, `--github-publish-mode`, `--json`). |
| `guard check-push` | Verify that current `HEAD` (or `--head <rev>`) has a matching `GO` review receipt or is review-exempt (`--base`/`--main-branch`, `--json`). |
| `guard review publish-github` | Publish an attributable GitHub Check Run or PR review from JSON input (`--pr`, `--base`/`--main-branch`, `--input-json`, `--github-publish-mode`, `--dry-run`, `--json`). |
| `guard probe` | Discover and configure local reviewer agent CLIs (`--base`/`--main-branch`, `--priority-order`, `--provider-model`, `--reprobe`). |
| `guard hook edit-guard` | Post-edit hook for coding agents (reads `tool_input.file_path` from JSON stdin). |
| `guard hook main-push-gate` | Git `pre-push` hook enforcing valid review receipts before pushing to protected branches. |
| `guard status` | Inspect local checkout, global skill symlinks, and persisted auto-update status (`--json`). |
| `guard self-update` | Fast-forward clean `main` source checkout, reinstall `guard` via `uv`, and repair global skill symlinks (`--checkout-dir`, `--quiet`, `--json`). |

Exit codes: `0` pass (`GO` or exempt), `2` blocking policy, topology, or review findings, `3` checker or reviewer provider unavailable.

## Development

`the-guard` dogfoods its own core preset and deterministic checks:

```sh
uv run python -m unittest discover -s tests -v
uv run guard check --base origin/main
```

See [src/the_guard/README.md](src/the_guard/README.md) for package structure and module boundaries, [Contributing](CONTRIBUTING.md) for setup and review requirements, [Security](SECURITY.md) for vulnerability reporting, and [Changelog](CHANGELOG.md) for release history.

## Related projects

`the-guard` is part of the SenseBeing open-source toolkit for AI-native engineering teams:

| Project | What it does |
| --- | --- |
| [the-pilot](https://github.com/sensebeing/the-pilot) | Scene-based Turn Autopilot and multi-agent orchestration for coding agents in Orca. |
| [the-dealer](https://github.com/sensebeing/the-dealer) | Same-machine multi-agent dispatch and encrypted P2P task collaboration across machines and teams. |

If `the-guard` helps your team build with AI, a star on GitHub helps other teams find it.

## License

[MIT](LICENSE)
