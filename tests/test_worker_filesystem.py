import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import factory_worker


@pytest.mark.parametrize("kind", ["new_issue", "ci_fix"])
def test_task_backend_shares_shell_checkout_paths_with_file_tools(
    tmp_path, kind
) -> None:
    captured = {}

    class Agent:
        async def astream(self, _agent_input, **_kwargs):
            result = factory_worker.AgentRunResult(
                status="pr_opened",
                pr_number=23,
                summary="done",
            )
            yield (), "values", {"structured_response": result, "messages": []}

    def prepare_checkout(backend, *_args):
        backend.execute(
            "mkdir -p repo/tests repo/scripts && printf 'repository rules\\n' > repo/AGENTS.md"
        )

    def create_agent(**kwargs):
        backend = kwargs["backend"]
        captured["backend"] = backend
        captured["system_prompt"] = kwargs["system_prompt"]
        assert (
            backend.read(str(tmp_path / "repo" / "AGENTS.md")).file_data["content"]
            == "repository rules\n"
        )
        return Agent()

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(
            factory_worker, "prepare_repository_checkout", side_effect=prepare_checkout
        ),
        patch.object(factory_worker, "create_deep_agent", side_effect=create_agent),
    ):
        result = asyncio.run(
            factory_worker.run_agent_task(
                "installation-token",
                kind,
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": 1},
            )
        )

    assert result.status == "pr_opened"
    backend = captured["backend"].default
    checkout = tmp_path / "repo"
    rules_path = checkout / "AGENTS.md"

    assert backend.virtual_mode is False
    assert f"{checkout}/AGENTS.md" in captured["system_prompt"]
    assert f"relative to `{tmp_path}`" in captured["system_prompt"]
    assert "`file_path` argument (not `path`)" in captured["system_prompt"]
    rules = backend.read(str(rules_path))
    assert rules.file_data["content"] == "repository rules\n"
    assert backend.read("repo/AGENTS.md").file_data["content"] == "repository rules\n"

    notes_path = checkout / "NOTES.md"
    backend.write(str(notes_path), "first version\n")
    backend.edit(str(notes_path), "first version", "updated version")
    shell_result = backend.execute("cat repo/NOTES.md")
    assert shell_result.output.strip() == "updated version"
