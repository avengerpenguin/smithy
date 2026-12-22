"""Unit tests for the pytest hook in the pre-commit configuration.

These tests run fully offline and only inspect the checked-out files.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PRECOMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"


def _load_config() -> dict:
    assert PRECOMMIT_CONFIG.is_file(), ".pre-commit-config.yaml must exist"
    with PRECOMMIT_CONFIG.open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    assert isinstance(config, dict), "pre-commit config must be a mapping"
    return config


def _local_hook_repos(config: dict) -> list[dict]:
    return [
        repo
        for repo in config.get("repos", [])
        if repo.get("repo") in ("local", "meta")
    ]


def _entry_text(hook: dict) -> str:
    entry = hook.get("entry", "")
    if isinstance(entry, list):
        return " ".join(entry)
    return str(entry)


def _pytest_hooks(config: dict) -> list[dict]:
    hooks = []
    for repo in _local_hook_repos(config):
        for hook in repo.get("hooks", []):
            if "pytest" in hook.get("name", "") or "pytest" in _entry_text(hook):
                hooks.append(hook)
    return hooks


def test_precommit_config_exists() -> None:
    assert PRECOMMIT_CONFIG.is_file()


def test_precommit_config_has_local_repo() -> None:
    local_repos = _local_hook_repos(_load_config())
    assert local_repos, (
        "pre-commit config must contain a 'local' repo for custom hooks"
    )


def test_precommit_config_runs_pytest_on_python_files() -> None:
    config = _load_config()
    hooks = _pytest_hooks(config)
    assert hooks, "pre-commit config must contain a custom hook that runs pytest"
    hook = hooks[0]
    entry = _entry_text(hook)
    assert "pytest" in entry, f"hook entry must invoke pytest, got {entry!r}"
    assert hook.get("language") in ("python", "system"), (
        f"pytest hook must use python or system language, got {hook.get('language')!r}"
    )
    assert hook.get("types") == ["python"], (
        f"pytest hook must run on python files, got types={hook.get('types')!r}"
    )
    assert hook.get("pass_filenames") is False, (
        "pytest hook must not pass filenames so the full suite runs on each commit"
    )