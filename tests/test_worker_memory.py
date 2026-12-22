import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from deepagents.backends import CompositeBackend
from deepagents.middleware.memory import MemoryMiddleware
from langchain.agents.middleware import ModelRequest

import factory_worker


def _load_memory_prompt(backend, source: str, system_prompt: str) -> str:
    middleware = MemoryMiddleware(backend=backend, sources=[source])
    update = middleware.before_agent({}, None, {})
    memory_contents = update["memory_contents"] if update else {}
    request = ModelRequest(
        model=None,
        messages=[],
        system_prompt=system_prompt,
        state={"messages": [], "memory_contents": memory_contents},
    )
    return middleware.modify_request(request).system_prompt


@pytest.mark.parametrize("kind", ["new_issue", "ci_fix"])
def test_task_loads_existing_persistent_memory_into_system_prompt(
    tmp_path, kind
) -> None:
    memory_dir = tmp_path / "memories"
    memory_dir.mkdir()
    memory_file = memory_dir / "AGENTS.md"
    memory_file.write_text(
        "## owner/repo\nRemember the stable test command.\n", encoding="utf-8"
    )
    captured = {}

    class Agent:
        async def astream(self, _agent_input, **_kwargs):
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

    def prepare_checkout(_backend, *_args) -> None:
        checkout = tmp_path / "repo"
        checkout.mkdir()
        (checkout / "AGENTS.md").write_text("Repository rules\n", encoding="utf-8")

    def create_agent(**kwargs):
        captured["memory"] = kwargs["memory"]
        captured["system_prompt"] = kwargs["system_prompt"]
        backend = kwargs["backend"]
        assert isinstance(backend, CompositeBackend)
        captured["loaded_prompt"] = _load_memory_prompt(
            backend, kwargs["memory"][0], kwargs["system_prompt"]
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
    assert captured["memory"] == [str(memory_file)]
    assert "Remember the stable test command." in captured["loaded_prompt"]
    assert f"{tmp_path}/memories" in captured["system_prompt"]
    assert (
        "Never save credentials, secrets, or transient logs."
        in captured["system_prompt"]
    )


def test_missing_first_run_memory_is_writable_and_survives_checkout_cleanup(
    tmp_path,
) -> None:
    memory_file = tmp_path / "memories" / "AGENTS.md"
    task_count = 0

    class Agent:
        async def astream(self, _agent_input, **_kwargs):
            yield (
                (),
                "values",
                {
                    "structured_response": factory_worker.AgentRunResult(
                        status="blocked", summary="no PR in memory test"
                    ),
                    "messages": [],
                },
            )

    def prepare_checkout(_backend, *_args) -> None:
        checkout = tmp_path / "repo"
        checkout.mkdir()
        (checkout / "checkout-marker").write_text("fresh checkout", encoding="utf-8")

    def create_agent(**kwargs):
        nonlocal task_count
        task_count += 1
        backend = kwargs["backend"]
        assert isinstance(backend, CompositeBackend)
        source = kwargs["memory"][0]
        assert source == str(memory_file)
        assert Path(source).parent.is_dir()

        loaded_prompt = _load_memory_prompt(backend, source, kwargs["system_prompt"])
        if task_count == 1:
            assert (
                "memory index does not yet exist, continue without it"
                in kwargs["system_prompt"]
            )
            assert (
                "Repository lesson: use the documented test command."
                not in loaded_prompt
            )
            backend.default.write(
                source,
                "## owner/repo\nRepository lesson: use the documented test command.\n",
            )
        else:
            assert (
                "Repository lesson: use the documented test command." in loaded_prompt
            )
            assert (
                tmp_path / "repo" / "checkout-marker"
            ).read_text() == "fresh checkout"
        return Agent()

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(
            factory_worker, "prepare_repository_checkout", side_effect=prepare_checkout
        ),
        patch.object(factory_worker, "create_deep_agent", side_effect=create_agent),
    ):
        for _ in range(2):
            result = asyncio.run(
                factory_worker.run_agent_task(
                    "installation-token",
                    "new_issue",
                    "owner/repo",
                    SimpleNamespace(number=7, title="Task", body="Description"),
                    {"model": "test-model", "max_local_retries": 1},
                )
            )
            assert result.status == "blocked"

    assert task_count == 2
    assert memory_file.read_text(encoding="utf-8").startswith("## owner/repo")
