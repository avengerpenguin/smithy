"""Offline tests for the onboarding templates in templates/."""

import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = REPO_ROOT / "templates"

AGENTS_TEMPLATE = TEMPLATES / "AGENTS.md.template"
VERIFY_TEMPLATE = TEMPLATES / "verify_agent.sh.template"
CI_TEMPLATE = TEMPLATES / "ci-and-feedback.yml"

PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")

SAMPLE_CONTEXT = {
    "PROJECT_NAME": "example-project",
    "DESCRIPTION": "An example project.",
    "LANGUAGE": "Python",
    "INSTALL_COMMAND": 'python -m pip install -e ".[dev]"',
    "LINT_COMMAND": "ruff check .",
    "TYPECHECK_COMMAND": "mypy .",
    "TEST_COMMAND": "python -m pytest -q",
    "VERIFY_COMMAND": "./scripts/verify_agent.sh",
    "REPO_SPECIFIC_GUIDANCE": "Keep modules small.",
    "SETUP_COMMAND": "python -m pip install uv",
    "EXTRA_CHECKS": "pre-commit run -a",
}


def render(template: Path, context: dict[str, str]) -> str:
    def substitute(match: re.Match[str]) -> str:
        return context[match.group(1)]

    return PLACEHOLDER.sub(substitute, template.read_text(encoding="utf-8"))


def placeholders(template: Path) -> set[str]:
    return set(PLACEHOLDER.findall(template.read_text(encoding="utf-8")))


def test_all_templates_exist() -> None:
    for template in (AGENTS_TEMPLATE, VERIFY_TEMPLATE, CI_TEMPLATE):
        assert template.is_file(), f"Missing template: {template}"


def test_templates_use_expected_placeholders() -> None:
    assert placeholders(AGENTS_TEMPLATE) == {
        "PROJECT_NAME",
        "DESCRIPTION",
        "LANGUAGE",
        "INSTALL_COMMAND",
        "LINT_COMMAND",
        "TYPECHECK_COMMAND",
        "TEST_COMMAND",
        "VERIFY_COMMAND",
        "REPO_SPECIFIC_GUIDANCE",
    }
    assert placeholders(VERIFY_TEMPLATE) == {
        "PROJECT_NAME",
        "LANGUAGE",
        "LINT_COMMAND",
        "TYPECHECK_COMMAND",
        "TEST_COMMAND",
        "EXTRA_CHECKS",
    }
    assert placeholders(CI_TEMPLATE) == {
        "LANGUAGE",
        "SETUP_COMMAND",
        "INSTALL_COMMAND",
        "TEST_COMMAND",
    }


def test_rendering_substitutes_every_placeholder() -> None:
    for template in (AGENTS_TEMPLATE, VERIFY_TEMPLATE, CI_TEMPLATE):
        rendered = render(template, SAMPLE_CONTEXT)
        # GitHub Actions ${{ ... }} expressions are not placeholders.
        assert not PLACEHOLDER.search(rendered), template


def test_rendering_with_missing_key_raises() -> None:
    with_missing = {k: v for k, v in SAMPLE_CONTEXT.items() if k != "LANGUAGE"}
    try:
        render(AGENTS_TEMPLATE, with_missing)
    except KeyError:
        return
    raise AssertionError("Expected KeyError for missing placeholder value")


def test_rendered_agents_template_contains_context() -> None:
    rendered = render(AGENTS_TEMPLATE, SAMPLE_CONTEXT)
    assert "# AGENTS.md — example-project Guide" in rendered
    assert "This repository uses Python." in rendered
    assert "python -m pytest -q" in rendered
    assert "Keep modules small." in rendered


def test_rendered_verify_script_is_valid_bash() -> None:
    rendered = render(VERIFY_TEMPLATE, SAMPLE_CONTEXT)
    assert rendered.startswith("#!/usr/bin/env bash")
    assert "ruff check ." in rendered
    assert "python -m pytest -q" in rendered
    result = subprocess.run(
        ["bash", "-n", "-c", rendered], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_rendered_ci_workflow_is_valid_yaml() -> None:
    rendered = render(CI_TEMPLATE, SAMPLE_CONTEXT)
    workflow = yaml.safe_load(rendered)
    assert workflow["name"] == "CI & Smithy Feedback Loop"
    steps = workflow["jobs"]["verify"]["steps"]
    assert isinstance(steps, list) and steps
    runs = [step.get("run", "") for step in steps if isinstance(step, dict)]
    assert any("python -m pytest -q" in run for run in runs)
    assert any("./scripts/verify_agent.sh" in run for run in runs)
    scripts = [
        step.get("with", {}).get("script", "")
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("with"), dict)
    ]
    assert any(
        "agent-fix-ci" in script and "agent-green" in script for script in scripts
    )
