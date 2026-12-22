import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import factory_worker


@pytest.mark.parametrize("kind", ["new_issue", "ci_fix"])
def test_agent_uses_builtin_tools_and_gh_prompts_without_mcp(tmp_path, kind) -> None:
    captured = {}

    class Agent:
        async def astream(self, agent_input, **_kwargs):
            captured["prompt"] = agent_input["messages"][0]["content"]
            yield (
                (),
                "values",
                {
                    "structured_response": factory_worker.AgentRunResult(
                        status="blocked", summary="done"
                    ),
                    "messages": [],
                },
            )

    def create_agent(**kwargs):
        captured["agent_options"] = kwargs
        return Agent()

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "prepare_repository_checkout"),
        patch.object(factory_worker, "create_deep_agent", side_effect=create_agent),
    ):
        asyncio.run(
            factory_worker.run_agent_task(
                "installation-token",
                kind,
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": 1},
            )
        )

    options = captured["agent_options"]
    prompt = captured["prompt"]
    assert "tools" not in options
    assert "middleware" in options
    assert "GitHub MCP" not in prompt
    if kind == "ci_fix":
        assert "gh pr checks 7 --repo owner/repo" in prompt
        assert "gh run view <run-id> --repo owner/repo --log-failed" in prompt
    else:
        assert "gh pr create --draft" in prompt
