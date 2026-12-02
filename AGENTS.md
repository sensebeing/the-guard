# Agent instructions

Read the engineering policy and module boundaries before changing code.

## Integration workflow

This repository uses GitHub PR mode (`review.integration_mode=github-pr`): commit changes on a
topic branch, push it to `origin`, open a GitHub PR with `gh pr create`, review it with
`guard review --github-pr sensebeing/the-guard#<number>` (the review is published as
`the-guard-reviewer[bot]`), and merge with `gh pr merge` rather than pushing directly to `main`.
The local `pre-push` hook rejects direct pushes to `main` in this mode.

Review CLI subcommands (`run`, `check-push`, `probe`, `publish-github`) accept `--base` as an
alias for `--main-branch`, and `guard check-push --json` (`guard review check-push --json`)
outputs structured JSON (`status`, `provider`, `digest`, `head_sha`, `merge_base`, `detail`)
across `VERIFIED`, `EXEMPT`, and `NO-GO` paths. After merging review contract or CLI changes to
`main`, run `guard self-update` in the main checkout and synchronize downstream pinned revisions
(such as `tools/alter-ci/pyproject.toml`, `Dockerfile.quality-gates`, and `uv.lock`) so CI and
local hooks stay aligned on the same `the-guard` commit.

## Architecture

The executable module map in `.guard/config.json` is authoritative. Foundation
(`config`, `policy`, `finding`, `git_helpers`, `auto_update`) owns validation,
read-only primitives, checkout selection and the installed tool update lifecycle.
Domain (`topology`, `review`) owns deterministic checks and snapshot review; topology
never imports review. Workflow (`init`, `distill`, `hooks`) composes those owners.
Surface (`cli`, package bootstrap and exports) exposes workflows and is never imported below.
Every module declares its exact dependencies, role, layer and boundary document.
Update that map and `src/the_guard/README.md` together when responsibilities change.
`git_helpers` owns safe file/symlink snapshot reads and changed-line diffs; policy adapts
reader failures to policy diagnostics. Review CLI and push hooks run deterministic checks
on the target commit before provider execution or receipt acceptance. Contract drift owns
missing-module ratchets and rechecks existing sources when module constraints tighten.

## Engineering Quality Policy

<!-- the-guard-policy:start -->
```yaml
schema: the-guard-policy/v1
rules:
  - id: guard.architecture-simplicity
    severity: block
    scope: [backend, frontend, api, schema, shared, tool, skill, prompt, test]
    summary: Every responsibility, business state, and write decision has one explicit owner.
    details: src/the_guard/presets/rules/architecture-simplicity.md
    checker: static-plus-review
  - id: guard.single-source-of-truth
    severity: block
    scope: [backend, frontend, api, schema, shared, tool, skill, prompt, test]
    summary: Each business rule, state, vocabulary, classification and filter has one executable owner.
    details: src/the_guard/presets/rules/single-source-of-truth.md
    checker: static-plus-review
  - id: guard.service-boundaries
    severity: block
    scope: [backend, frontend, api, schema, shared, tool, skill, prompt, test]
    summary: Modules perform only the responsibilities and decisions declared in their owner documentation.
    details: src/the_guard/presets/rules/service-boundaries.md
    checker: static-plus-review
  - id: guard.code-organization
    severity: block
    scope: [backend, frontend, api, schema, shared, tool, skill, prompt, test]
    summary: Modules, files, classes and methods have clear cohesive responsibilities and names.
    details: src/the_guard/presets/rules/code-organization.md
    checker: static-plus-review
```
<!-- the-guard-policy:end -->
