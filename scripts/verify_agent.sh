#!/usr/bin/env bash
set -euo pipefail

BASE_REF="${GITHUB_BASE_REF:-main}"
git fetch origin "$BASE_REF" --quiet 2>/dev/null || true

# 1. Block modification or deletion of existing golden tests
if [ -d "tests/golden" ]; then
  MODIFIED_GOLDEN=$(git diff --diff-filter=MD --name-only "origin/${BASE_REF}" -- 'tests/golden/')
  if [ -n "$MODIFIED_GOLDEN" ]; then
    echo "GUARDRAIL VIOLATION: Existing golden tests modified or deleted:"
    echo "$MODIFIED_GOLDEN"
    exit 1
  fi
fi

# 2. Block edits to protected workflow and guardrail files
PROTECTED=$(git diff --name-only "origin/${BASE_REF}" -- '.github/' 'scripts/verify_agent.sh' '.pre-commit-config.yaml')
if [ -n "$PROTECTED" ]; then
  echo "GUARDRAIL VIOLATION: Protected infrastructure files modified:"
  echo "$PROTECTED"
  exit 1
fi

# 3. Run deterministic static checks & unit tests
ruff check .
mypy factory_worker.py
pytest -q
pre-commit run -a
