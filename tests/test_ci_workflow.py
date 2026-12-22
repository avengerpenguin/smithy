"""Offline tests for CI workflow routing and verification requirements."""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-and-feedback.yml"
DEPENDABOT = "${{ github.event.pull_request.user.login == 'dependabot[bot]' }}"
NON_DEPENDABOT = "${{ github.event.pull_request.user.login != 'dependabot[bot]' }}"


def _steps() -> list[dict]:
    assert WORKFLOW.is_file(), "CI workflow must exist"
    with WORKFLOW.open(encoding="utf-8") as handle:
        workflow = yaml.load(handle, Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["verify"]["steps"]
    assert isinstance(steps, list)
    return steps


def _step_named(steps: list[dict], name: str) -> dict:
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"Expected exactly one step named {name!r}"
    return matches[0]


def test_dependabot_skips_only_agent_specific_guards() -> None:
    steps = _steps()

    size_guard = _step_named(steps, "Enforce max PR diff size")
    verification_gate = _step_named(steps, "Run Deterministic Verification Gate")
    assert size_guard.get("if") == NON_DEPENDABOT
    assert verification_gate.get("if") == NON_DEPENDABOT
    assert verification_gate["run"] == "./scripts/verify_agent.sh"


def test_dependabot_runs_tests_and_precommit_as_required_checks() -> None:
    steps = _steps()
    test_step = _step_named(steps, "Run unit tests (Dependabot)")
    precommit_step = _step_named(steps, "Run pre-commit (Dependabot)")

    assert test_step.get("if") == DEPENDABOT
    assert test_step.get("run") == "python -m pytest -q"
    assert precommit_step.get("if") == (
        "${{ !cancelled() && github.event.pull_request.user.login == 'dependabot[bot]' }}"
    )
    assert precommit_step.get("run") == (
        'pre-commit run --from-ref "origin/${{ github.base_ref }}" --to-ref HEAD'
    )
    assert "continue-on-error" not in test_step
    assert "continue-on-error" not in precommit_step
    assert steps.index(test_step) < steps.index(precommit_step)


def test_dependabot_jobs_keep_dependency_install_and_normal_gate() -> None:
    steps = _steps()
    install_step = _step_named(steps, "Install uv and dependencies")

    assert 'python -m pip install -e ".[dev]"' in install_step["run"]
    assert (
        _step_named(steps, "Run Deterministic Verification Gate")["if"]
        == NON_DEPENDABOT
    )
