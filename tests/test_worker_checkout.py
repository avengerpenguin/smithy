import asyncio
import shlex
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import factory_worker


@pytest.mark.parametrize("kind", ["new_issue", "ci_fix"])
def test_checkout_is_ready_before_agent_creation_and_old_checkout_is_removed(
    tmp_path, kind
) -> None:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    (checkout / "stale.txt").write_text("old checkout", encoding="utf-8")
    events = []
    captured = {}
    token = "installation-secret"

    class Agent:
        async def astream(self, agent_input, **_kwargs):
            captured["prompt"] = agent_input["messages"][0]["content"]
            yield (
                (),
                "values",
                {
                    "structured_response": factory_worker.AgentRunResult(
                        status="pr_opened", pr_number=23, summary="done"
                    ),
                    "messages": [],
                },
            )

    def execute(_backend, command):
        if command.startswith("gh repo clone "):
            events.append(("clone", command))
            assert not (checkout / "stale.txt").exists()
            checkout.mkdir()
            (checkout / "AGENTS.md").write_text("repository rules\n", encoding="utf-8")
            return SimpleNamespace(output="", exit_code=0)
        if command.endswith("&& pre-commit install"):
            events.append(("pre_commit_install", command))
            assert command == f"cd {shlex.quote(str(checkout))} && pre-commit install"
            assert (checkout / "AGENTS.md").is_file()
            return SimpleNamespace(output="", exit_code=0)
        if "gh pr checkout" in command:
            events.append(("pull_request_checkout", command))
            assert (checkout / "AGENTS.md").is_file()
            return SimpleNamespace(output="", exit_code=0)
        raise AssertionError(f"Unexpected shell command: {command}")

    def create_agent(**kwargs):
        events.append(("agent", ""))
        captured["system_prompt"] = kwargs["system_prompt"]
        captured["backend"] = kwargs["backend"]
        rules = kwargs["backend"].read(str(checkout / "AGENTS.md"))
        assert rules.file_data["content"] == "repository rules\n"
        return Agent()

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker.LocalShellBackend, "execute", new=execute),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "create_deep_agent", side_effect=create_agent),
    ):
        result = asyncio.run(
            factory_worker.run_agent_task(
                token,
                kind,
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": 1},
            )
        )

    expected_operations = ["clone", "pre_commit_install"]
    if kind == "ci_fix":
        expected_operations.append("pull_request_checkout")
    expected_operations.append("agent")
    assert [operation for operation, _ in events] == expected_operations
    assert result.status == "pr_opened"
    assert all(token not in command for _, command in events)
    assert "already cloned" in captured["prompt"]
    assert "gh repo clone" not in captured["prompt"]
    assert "`file_path` argument (not `path`)" in captured["system_prompt"]
    if kind == "ci_fix":
        assert "gh pr checkout 7 --repo owner/repo" in events[2][1]
        assert "with PR #7 checked out" in captured["prompt"]


@pytest.mark.parametrize(
    ("kind", "failed_operation"),
    [
        ("new_issue", "clone"),
        ("new_issue", "pre_commit_install"),
        ("ci_fix", "pre_commit_install"),
        ("ci_fix", "pull_request_checkout"),
    ],
)
def test_checkout_failure_is_actionable_redacted_and_stops_agent_setup(
    tmp_path, kind, failed_operation
) -> None:
    token = "installation-secret"

    def execute(_backend, command):
        if command.startswith("gh repo clone "):
            if failed_operation == "clone":
                return SimpleNamespace(output=f"remote rejected {token}", exit_code=17)
            checkout = tmp_path / "repo"
            checkout.mkdir()
            (checkout / "AGENTS.md").write_text("rules\n", encoding="utf-8")
            return SimpleNamespace(output="", exit_code=0)
        if command.endswith("&& pre-commit install"):
            if failed_operation == "pre_commit_install":
                return SimpleNamespace(output=f"install rejected {token}", exit_code=17)
            return SimpleNamespace(output="", exit_code=0)
        if "gh pr checkout" in command:
            assert failed_operation == "pull_request_checkout"
            return SimpleNamespace(output=f"checkout rejected {token}", exit_code=17)
        raise AssertionError(f"Unexpected shell command: {command}")

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker.LocalShellBackend, "execute", new=execute),
        patch.object(factory_worker, "ChatOpenAI") as chat_model,
        patch.object(factory_worker, "create_deep_agent") as create_agent,
        pytest.raises(
            RuntimeError, match=f"operation={failed_operation} exit_code=17"
        ) as error,
    ):
        asyncio.run(
            factory_worker.run_agent_task(
                token,
                kind,
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": 1},
            )
        )

    assert token not in str(error.value)
    assert "[REDACTED]" in str(error.value)
    chat_model.assert_not_called()
    create_agent.assert_not_called()


def test_local_retry_reuses_checkout_and_preserves_changes(tmp_path) -> None:
    checkout = tmp_path / "repo"
    events = []

    class Agent:
        async def astream(self, _agent_input, **_kwargs):
            attempt = sum(1 for event, _ in events if event == "attempt") + 1
            events.append(("attempt", attempt))
            local_change = checkout / "local-change.txt"
            if attempt == 1:
                local_change.write_text("keep me", encoding="utf-8")
                response = factory_worker.AgentRunResult(
                    status="blocked", summary="retry"
                )
            else:
                assert local_change.read_text(encoding="utf-8") == "keep me"
                response = factory_worker.AgentRunResult(
                    status="pr_opened", pr_number=23, summary="done"
                )
            yield (), "values", {"structured_response": response, "messages": []}

    def execute(_backend, command):
        if command.endswith("&& pre-commit install"):
            events.append(("pre_commit_install", command))
            return SimpleNamespace(output="", exit_code=0)
        assert command.startswith("gh repo clone ")
        events.append(("clone", command))
        checkout.mkdir()
        (checkout / "AGENTS.md").write_text("rules\n", encoding="utf-8")
        return SimpleNamespace(output="", exit_code=0)

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker.LocalShellBackend, "execute", new=execute),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "create_deep_agent", return_value=Agent()),
    ):
        result = asyncio.run(
            factory_worker.run_agent_task(
                "installation-token",
                "new_issue",
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": 2},
            )
        )

    assert result.status == "pr_opened"
    assert [event for event, _ in events].count("clone") == 1
    assert [event for event, _ in events].count("pre_commit_install") == 1
    assert [event for event, _ in events].count("attempt") == 2


def test_checkout_installs_real_precommit_hook_in_path_with_spaces(tmp_path) -> None:
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    checkout = workspace / "repo"
    backend = factory_worker.LocalShellBackend(
        root_dir=str(workspace), virtual_mode=False, inherit_env=True
    )
    real_execute = backend.execute

    def execute(command):
        if command.startswith("gh repo clone "):
            return real_execute(f"git init {shlex.quote(str(checkout))}")
        return real_execute(command)

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", workspace),
        patch.object(backend, "execute", side_effect=execute),
    ):
        factory_worker.prepare_repository_checkout(
            backend, "owner/repo", "new_issue", 7, "installation-token"
        )

    hook = checkout / ".git" / "hooks" / "pre-commit"
    assert hook.is_file()
    assert "pre_commit" in hook.read_text(encoding="utf-8")
