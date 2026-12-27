# AGENTS.md — Smithy Repository Guide

## Overview
`smithy` is a multi-repo polling software factory that claims `agent-ready` issues, `agent-fix-ci` pull requests, and bot-authored open PRs needing attention (failing checks, merge conflicts, or requested changes) across configured repositories and executes them using `deepagents`.

## Architecture
- `factory_worker.py`: Main polling daemon, GitHub App authentication (`PyGithub`), pre-flight repo checks, and `deepagents` execution loop.
  Checkout preparation runs `pre-commit install` after cloning, before the agent starts;
  local retries reuse the checkout and installed hooks.
- `repos.yaml`: Registry of managed repositories, model overrides, and guardrail thresholds.
- Set `defaults.max_tokens` in `repos.yaml` to choose the requested model output limit
  (currently 4096); individual repository entries can override it. The worker passes
  this as `max_tokens` to `ChatOpenAI`, which sends `max_completion_tokens` to the
  OpenAI-compatible gateway. Omit the setting or use `null` to leave the limit to the
  gateway; configured values must be positive integers. This is the requested limit,
  not a guarantee of the effective gateway/model limit.
- `scripts/verify_agent.sh`: Deterministic verification gate run both locally before push and in GitHub Actions CI.
- `tests/`: Unit tests using `pytest` and `unittest.mock.MagicMock` (never make live GitHub or LLM network calls in tests).

## Commands
Run commands from the repository root. Inside the worker container, use
`cd /workspace/repo` (the cloned checkout), not `/app`. The image includes runtime
dependencies only; install development dependencies before running verification.

- Install dev dependencies: `uv pip install --system -e ".[dev]"`
- Lint: `ruff check .`
- Typecheck: `mypy factory_worker.py`
- Run tests: `python -m pytest -q`
- Full verification gate: `PYTHONPATH=. ./scripts/verify_agent.sh`
- Dependabot-authored PRs skip the agent-specific size and deterministic-gate steps;
  CI instead runs `python -m pytest -q` and
  `pre-commit run --from-ref origin/<base> --to-ref HEAD` on changed files.

Use `python -m pytest` from the repository root so tests can import the local
modules. The verification script invokes bare `pytest`, so it needs `PYTHONPATH=.`
for the same imports.

## Persistent Memory
The worker loads `/workspace/memories/AGENTS.md` into agent context. This directory
is backed by the host's `./.memories` bind mount and persists across checkout cleanup
and container recreation; it is separate from the disposable `/workspace/repo`
checkout. Read the memory index and any relevant additional notes before work. Save
concise, repository-labelled, reusable commands, pitfalls, and lessons in this
directory, updating its `AGENTS.md` index when adding notes. Current repository
instructions take precedence over stale memories. A missing index on first use is
normal; continue without it and create it when saving the first reusable lesson.
Before returning a final result, decide whether the task produced a reusable lesson;
when it did, write or update a concise repository-labelled note under `/workspace/memories`
and update its `AGENTS.md` index. Preserve unrelated existing notes, confirm the write
succeeded, and never store credentials, secrets, or transient logs.

## Failure Diagnostics
When the agent exhausts its local attempts or its stream raises, the worker retains
one private JSONL file under `/workspace/failure_logs` (host `./.failure-logs` in
Compose). Recover it using the filename in the blocked summary or the full path
in the worker warning. Set `SMITHY_FAILURE_LOG_DIR` in the worker environment
to override the directory; in Docker, keep the override on persistent storage.
Files contain the configured prompts, response schema, all emitted graph events
before console truncation, attempt outcomes, and any traceback. Successful or
decomposed tasks discard their traces. The worker masks the installation token
when it occurs in a record, but logs may contain private code, split or encoded
credentials, or other secrets. Review and sanitize them before sharing with a
model, and delete old logs when no longer needed.

## Remote PR Verification
After creating a PR or pushing any update, require passing checks for the latest
pushed head before reporting success:

1. Record the PR's current head SHA with `gh pr view <pr-number> --repo <owner/repo>
   --json headRefOid --jq .headRefOid`.
2. Watch checks with `gh pr checks <pr-number> --repo <owner/repo> --watch
   --interval 10`. Confirm the checks correspond to the recorded head. Allow for
   delayed registration and use `gh run list --repo <owner/repo> --commit <head-sha>`
   to find runs for that exact commit; recheck the PR head before completion.
3. For failed workflow runs, inspect targeted logs with
   `gh run view <run-id> --repo <owner/repo> --log-failed`. Fix the cause, rerun
   `PYTHONPATH=. ./scripts/verify_agent.sh`, push, and watch the new head again.
4. Keep watch/repair attempts bounded. Pending, missing, stale, timed-out, or
   inaccessible checks are unverified: continue investigating or report the work as
   blocked. Never report success until checks for the latest pushed head pass.

## Reviewable PRs
Keep each complete PR diff under 350 changed lines. CI enforces this limit for
non-Dependabot PRs; Dependabot-authored PRs skip the agent-specific size check but
should still remain reviewable. A stricter repository-specific limit takes precedence
over a worker or `repos.yaml` default. Measure the full diff against the PR's intended
base, counting additions plus deletions, including tests and documentation; do not
count only the latest commit or use net line change. For example, use
`git diff --shortstat <base>...HEAD` and add the reported insertions and deletions.

If the diff is too large, preserve the work and apply “tidy first”: separate
behavior-preserving cleanup from functional changes, using a focused cleanup PR when
it helps. Then divide behavior into cohesive, tested vertical slices that produce
genuinely smaller PR diffs; adding more commits to one oversized PR does not split
it. Prefer independent slices. Document dependencies and intended bases for linked
PRs, and verify each against its own base. Do not weaken gates, merge automatically,
or force-push over others' work. Use `Refs #<number>` for partial slices and reserve
`Closes #<number>` for the PR that completes the issue. Include additional PRs and
remaining work in the agent summary while retaining the primary `pr_number`.

## Guardrails & Rules
1. Never modify or delete existing files under `tests/golden/`. You may add new test files under `tests/`.
2. Never modify `.github/`, `scripts/verify_agent.sh`, or `.pre-commit-config.yaml`.
3. Keep PRs small and atomic (under 350 changed lines).
4. Always mock `Github` and `GithubIntegration` in unit tests so CI runs offline in under 5 seconds.
5. Always update `AGENTS.md` in the same change whenever it makes any guidance here outdated (e.g., renamed files, architecture changes, or revised commands).
