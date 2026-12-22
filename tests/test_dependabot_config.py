"""Unit tests for the repository Dependabot configuration.

These tests run fully offline and only inspect the checked-out files.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPENDABOT_CANDIDATES = (
    REPO_ROOT / ".github" / "dependabot.yml",
    REPO_ROOT / ".github" / "dependabot.yaml",
    REPO_ROOT / "dependabot.yml",
)


def _load_dependabot_config() -> dict:
    for candidate in DEPENDABOT_CANDIDATES:
        if candidate.is_file():
            return yaml.safe_load(candidate.read_text(encoding="utf-8"))
    raise AssertionError(
        "No dependabot config found in any of the GitHub-supported locations: "
        + ", ".join(str(p) for p in DEPENDABOT_CANDIDATES)
    )


def test_dependabot_config_exists() -> None:
    assert any(p.is_file() for p in DEPENDABOT_CANDIDATES)


def test_dependabot_config_has_version_2() -> None:
    config = _load_dependabot_config()
    assert config.get("version") == 2


def test_dependabot_covers_uv_docker_and_github_actions() -> None:
    config = _load_dependabot_config()
    updates = config.get("updates", [])
    ecosystems = {entry.get("package-ecosystem") for entry in updates}
    assert "uv" in ecosystems, "Dependabot must bump uv.lock (uv ecosystem)"
    assert "docker" in ecosystems, "Dependabot must bump the Dockerfile"
    assert "github-actions" in ecosystems, "Dependabot must bump GitHub Actions"


def test_dependabot_runs_daily() -> None:
    config = _load_dependabot_config()
    updates = config.get("updates", [])
    assert updates, "Dependabot config must contain at least one update entry"
    for entry in updates:
        schedule = entry.get("schedule", {})
        assert schedule.get("interval") == "daily", (
            f"Dependabot entry for {entry.get('package-ecosystem')!r} must run daily"
        )
