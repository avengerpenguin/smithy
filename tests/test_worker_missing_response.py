import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import factory_worker


def _fake_execute(tmp_path):
    def execute(_backend, command):
        if command.startswith("gh repo clone "):
            checkout = tmp_path / "repo"
            checkout.mkdir()
            (checkout / "AGENTS.md").write_text("rules\n", encoding="utf-8")
            return SimpleNamespace(output="", exit_code=0)
        if command.endswith("&& pre-commit install"):
            return SimpleNamespace(output="", exit_code=0)
        raise AssertionError(f"Unexpected shell command: {command}")

    return execute


class _SequencedAgent:
    """Fake deep agent yielding one canned root state per attempt."""

    def __init__(self, states):
        self._states = list(states)
        self.prompts = []

    async def astream(self, agent_input, **_kwargs):
        self.prompts.append(agent_input["messages"][0]["content"])
        yield (), "values", self._states.pop(0)


def _run(agent, tmp_path, max_local_retries):
    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(
            factory_worker.LocalShellBackend, "execute", new=_fake_execute(tmp_path)
        ),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "create_deep_agent", return_value=agent),
    ):
        return asyncio.run(
            factory_worker.run_agent_task(
                "token",
                "new_issue",
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": max_local_retries},
            )
        )


def test_missing_structured_response_retries_then_returns_pr(tmp_path) -> None:
    agent = _SequencedAgent(
        [
            {"messages": []},
            {
                "structured_response": factory_worker.AgentRunResult(
                    status="pr_opened", pr_number=42, summary="done"
                ),
                "messages": [],
            },
        ]
    )

    result = _run(agent, tmp_path, max_local_retries=2)

    assert result.status == "pr_opened"
    assert result.pr_number == 42
    assert len(agent.prompts) == 2
    assert "did not return the required structured result" in agent.prompts[1]


def test_all_attempts_missing_structured_response_returns_blocked(tmp_path) -> None:
    agent = _SequencedAgent([{"messages": []}, {"messages": []}])

    result = _run(agent, tmp_path, max_local_retries=2)

    assert result.status == "blocked"
    assert "structured result" in result.summary
    assert len(agent.prompts) == 2
