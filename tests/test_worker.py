from unittest.mock import MagicMock

import pytest
from github import GithubException

import factory_worker


def _write_config(monkeypatch: pytest.MonkeyPatch, tmp_path, content: str):
    config_path = tmp_path / "repos.yaml"
    config_path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(factory_worker, "CONFIG_PATH", config_path)
    return config_path


def test_load_config_merges_defaults_with_repo_overrides(
    monkeypatch, tmp_path
) -> None:
    _write_config(
        monkeypatch,
        tmp_path,
        """
defaults:
  model: "default-model"
  max_diff_lines: 400
  max_local_retries: 3
  poll_interval_seconds: 30
  protected_paths:
    - ".github/"
repos:
  - repo: owner/enabled-repo
    enabled: true
    model: "override-model"
    protected_paths:
      - "tests/golden/"
  - repo: owner/disabled-repo
    enabled: false
    model: "disabled-model"
""",
    )

    defaults, enabled_repos = factory_worker.load_config()

    assert defaults == {
        "model": "default-model",
        "max_diff_lines": 400,
        "max_local_retries": 3,
        "poll_interval_seconds": 30,
        "protected_paths": [".github/"],
    }
    assert enabled_repos == {
        "owner/enabled-repo": {
            "model": "override-model",
            "max_diff_lines": 400,
            "max_local_retries": 3,
            "poll_interval_seconds": 30,
            "protected_paths": ["tests/golden/"],
            "repo": "owner/enabled-repo",
            "enabled": True,
        }
    }


def test_load_config_returns_empty_when_no_repos_enabled(
    monkeypatch, tmp_path
) -> None:
    _write_config(
        monkeypatch,
        tmp_path,
        """
defaults:
  model: "default-model"
repos:
  - repo: owner/disabled-repo
    enabled: false
""",
    )

    defaults, enabled_repos = factory_worker.load_config()

    assert defaults == {"model": "default-model"}
    assert enabled_repos == {}


def test_load_config_treats_missing_enabled_as_disabled(
    monkeypatch, tmp_path
) -> None:
    _write_config(
        monkeypatch,
        tmp_path,
        """
defaults:
  model: "default-model"
repos:
  - repo: owner/no-enabled-key
    model: "some-model"
""",
    )

    defaults, enabled_repos = factory_worker.load_config()

    assert defaults == {"model": "default-model"}
    assert enabled_repos == {}


def _mock_repo_with_files(present_files: set[str]) -> MagicMock:
    repo = MagicMock()

    def get_contents(path: str):
        if path not in present_files:
            raise GithubException(404, "Not Found")
        return MagicMock()

    repo.get_contents.side_effect = get_contents
    return repo


def test_preflight_repo_ready_ok_when_required_files_exist() -> None:
    gh = MagicMock()
    gh.get_repo.return_value = _mock_repo_with_files(
        {"AGENTS.md", "scripts/verify_agent.sh"}
    )

    ok, reason = factory_worker.preflight_repo_ready(gh, "owner/repo")

    assert ok is True
    assert reason == "ok"
    gh.get_repo.assert_called_once_with("owner/repo")


def test_preflight_repo_ready_false_when_agents_md_missing() -> None:
    gh = MagicMock()
    gh.get_repo.return_value = _mock_repo_with_files({"scripts/verify_agent.sh"})

    ok, reason = factory_worker.preflight_repo_ready(gh, "owner/repo")

    assert ok is False
    assert "AGENTS.md" in reason


def test_preflight_repo_ready_false_when_verify_script_missing() -> None:
    gh = MagicMock()
    gh.get_repo.return_value = _mock_repo_with_files({"AGENTS.md"})

    ok, reason = factory_worker.preflight_repo_ready(gh, "owner/repo")

    assert ok is False
    assert "scripts/verify_agent.sh" in reason


def test_preflight_repo_ready_false_when_both_files_missing() -> None:
    gh = MagicMock()
    gh.get_repo.return_value = _mock_repo_with_files(set())

    ok, reason = factory_worker.preflight_repo_ready(gh, "owner/repo")

    assert ok is False
    assert "AGENTS.md" in reason