import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import factory_worker


def test_agent_uses_gh_for_git_without_exposing_token(
    tmp_path, monkeypatch, capsys
) -> None:
    token = "installation-secret"
    monkeypatch.setenv("GH_TOKEN", "host-token")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "smithy@example.com")
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
    captured = {}

    class Agent:
        async def astream(self, agent_input, **_kwargs):
            captured["prompt"] = agent_input["messages"][0]["content"]
            yield (), "values", {
                "structured_response": factory_worker.AgentRunResult(
                    status="pr_opened", pr_number=23, summary="done"
                ),
                "messages": [],
            }

    def create_agent(**kwargs):
        captured["backend"] = kwargs["backend"]
        captured["system_prompt"] = kwargs["system_prompt"]
        return Agent()

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "prepare_repository_checkout") as prepare_checkout,
        patch.object(factory_worker, "create_deep_agent", side_effect=create_agent),
    ):
        asyncio.run(
            factory_worker.run_agent_task(
                token,
                "new_issue",
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": 1},
            )
        )

    backend = captured["backend"].default
    assert backend.virtual_mode is False
    assert backend.execute(
        'printf "%s\\n" "$GH_TOKEN" "$GH_PROMPT_DISABLED" '
        '"$GIT_TERMINAL_PROMPT" "$GIT_AUTHOR_EMAIL" "$PATH"'
    ).output.splitlines() == [
        token,
        "1",
        "0",
        "smithy@example.com",
        "/usr/local/bin:/usr/bin",
    ]
    prepare_checkout.assert_called_once()
    assert "already cloned" in captured["prompt"]
    assert "read_file` with the `file_path` argument" in captured["prompt"]
    assert "gh repo clone" not in captured["prompt"]
    assert "gh auth setup-git" not in captured["prompt"]
    assert "gh config set git_protocol" not in captured["prompt"]
    assert "gh pr create --draft" in captured["prompt"]
    assert "HTTPS Git authentication are preconfigured in the image" in captured["system_prompt"]
    assert "`file_path` argument (not `path`)" in captured["system_prompt"]
    assert "gh auth setup-git" not in captured["system_prompt"]
    assert token not in captured["prompt"]
    assert token not in captured["system_prompt"]
    assert "x-access-token:" not in captured["prompt"]
    assert factory_worker.os.environ["GH_TOKEN"] == "host-token"
    assert capsys.readouterr().err == ""


def test_ci_fix_prompt_uses_gh_to_checkout_pull_request(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    captured = {}

    class Agent:
        async def astream(self, agent_input, **_kwargs):
            captured["prompt"] = agent_input["messages"][0]["content"]
            yield (), "values", {
                "structured_response": factory_worker.AgentRunResult(
                    status="blocked", summary="done"
                ),
                "messages": [],
            }

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "prepare_repository_checkout") as prepare_checkout,
        patch.object(factory_worker, "create_deep_agent", return_value=Agent()),
    ):
        asyncio.run(
            factory_worker.run_agent_task(
                "installation-secret",
                "ci_fix",
                "owner/repo",
                SimpleNamespace(number=7, title="CI failed", body=""),
                {"model": "test-model", "max_local_retries": 1},
            )
        )

    prompt = captured["prompt"]
    prepare_checkout.assert_called_once()
    assert "already cloned" in prompt
    assert "with PR #7 checked out" in prompt
    assert "read_file` with the `file_path` argument" in prompt
    assert "gh repo clone" not in prompt
    assert "gh pr checkout" not in prompt
    assert "gh pr checks 7 --repo owner/repo" in prompt
    assert "gh run view <run-id> --repo owner/repo --log-failed" in prompt
    assert "GitHub MCP" not in prompt
    assert "gh auth setup-git" not in prompt
    assert "gh config set git_protocol" not in prompt
    assert "x-access-token:" not in prompt
    assert "installation-secret" not in prompt