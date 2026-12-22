# AGENTS.md — Smithy Repository Guide

## Overview
`smithy` is a multi-repo polling software factory that claims `agent-ready` issues and `agent-fix-ci` pull requests across configured repositories and executes them using `deepagents`.

## Architecture
- `factory_worker.py`: Main polling daemon, GitHub App authentication (`PyGithub`), pre-flight repo checks, and `deepagents` execution loop.
- `repos.yaml`: Registry of managed repositories, model overrides, and guardrail thresholds.
- `scripts/verify_agent.sh`: Deterministic verification gate run both locally before push and in GitHub Actions CI.
- `tests/`: Unit tests using `pytest` and `unittest.mock.MagicMock` (never make live GitHub or LLM network calls in tests).

## Commands
- Install dev dependencies: `uv pip install --system -e ".[dev]"`
- Lint: `ruff check .`
- Typecheck: `mypy factory_worker.py`
- Run tests: `pytest -q`
- Full verification gate: `./scripts/verify_agent.sh`

## Guardrails & Rules
1. Never modify or delete existing files under `tests/golden/`. You may add new test files under `tests/`.
2. Never modify `.github/`, `scripts/verify_agent.sh`, or `.pre-commit-config.yaml`.
3. Keep PRs small and atomic (under 350 changed lines).
4. Always mock `Github` and `GithubIntegration` in unit tests so CI runs offline in under 5 seconds.
