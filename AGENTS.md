# AGENTS.md — Smithy Repository Guide

## Overview
`smithy` is a multi-repo polling software factory that claims `agent-ready` issues and `agent-fix-ci` pull requests across configured repositories and executes them using `deepagents`.

## Architecture
- `factory_worker.py`: Main polling daemon, GitHub App authentication (`PyGithub`), pre-flight repo checks, and `deepagents` execution loop.
- `repos.yaml`: Registry of managed repositories, model overrides, and guardrail thresholds.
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
instructions take precedence over stale memories. Never store credentials, secrets,
or transient logs.

## Guardrails & Rules
1. Never modify or delete existing files under `tests/golden/`. You may add new test files under `tests/`.
2. Never modify `.github/`, `scripts/verify_agent.sh`, or `.pre-commit-config.yaml`.
3. Keep PRs small and atomic (under 350 changed lines).
4. Always mock `Github` and `GithubIntegration` in unit tests so CI runs offline in under 5 seconds.
5. Always update `AGENTS.md` in the same change whenever it makes any guidance here outdated (e.g., renamed files, architecture changes, or revised commands).
