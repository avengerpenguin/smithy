import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

import factory_worker


def test_max_tokens_default_is_inherited_and_repo_can_override(tmp_path, monkeypatch):
    config_path = tmp_path / "repos.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "defaults": {"model": "test-model", "max_tokens": 4096},
                "repos": [
                    {"repo": "owner/default", "enabled": True},
                    {"repo": "owner/custom", "enabled": True, "max_tokens": 8192},
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(factory_worker, "CONFIG_PATH", config_path)

    defaults, repos = factory_worker.load_config()

    assert defaults["max_tokens"] == 4096
    assert repos["owner/default"]["max_tokens"] == 4096
    assert repos["owner/custom"]["max_tokens"] == 8192


def _run_task(repo_cfg, workspace, *, structured_response):
    class Agent:
        async def astream(self, _input, **_kwargs):
            yield (), "values", {"structured_response": structured_response}

    agent = Agent()
    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", workspace),
        patch.object(factory_worker, "ChatOpenAI") as chat_openai,
        patch.object(factory_worker, "prepare_repository_checkout") as checkout,
        patch.object(factory_worker, "create_deep_agent", return_value=agent),
    ):
        response = asyncio.run(
            factory_worker.run_agent_task(
                "test-token",
                "new_issue",
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body=""),
                {"model": "test-model", "max_local_retries": 1, **repo_cfg},
            )
        )

    return response, chat_openai.call_args.kwargs, checkout


def test_model_call_requests_configured_max_tokens(tmp_path):
    response = factory_worker.AgentRunResult(status="decomposed", summary="done")

    result, model_kwargs, _checkout = _run_task(
        {"max_tokens": 4096}, tmp_path, structured_response=response
    )

    assert result is response
    assert model_kwargs["max_tokens"] == 4096


@pytest.mark.parametrize("config", [{}, {"max_tokens": None}])
def test_unconfigured_max_tokens_uses_gateway_default(tmp_path, config):
    response = factory_worker.AgentRunResult(status="decomposed", summary="done")

    _result, model_kwargs, _checkout = _run_task(
        config, tmp_path, structured_response=response
    )

    assert "max_tokens" not in model_kwargs


@pytest.mark.parametrize("max_tokens", [0, -1, True, 1.5, "4096"])
def test_invalid_max_tokens_fails_before_checkout(tmp_path, max_tokens):
    class Agent:
        async def astream(self, _input, **_kwargs):
            yield (
                (),
                "values",
                {
                    "structured_response": factory_worker.AgentRunResult(
                        status="decomposed", summary="done"
                    )
                },
            )

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI") as chat_openai,
        patch.object(factory_worker, "prepare_repository_checkout") as checkout,
        patch.object(factory_worker, "create_deep_agent", return_value=Agent()),
        pytest.raises(ValueError, match="max_tokens"),
    ):
        asyncio.run(
            factory_worker.run_agent_task(
                "test-token",
                "new_issue",
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body=""),
                {"model": "test-model", "max_tokens": max_tokens},
            )
        )

    checkout.assert_not_called()
    chat_openai.assert_not_called()


def test_failure_log_records_requested_max_tokens(tmp_path):
    _result, _model_kwargs, _checkout = _run_task(
        {"max_tokens": 4096}, tmp_path, structured_response=None
    )

    (log_path,) = (tmp_path / "failure_logs").glob("*.jsonl")
    records = [json.loads(line) for line in log_path.read_text().splitlines()]
    task_started = next(
        record for record in records if record["event"] == "task_started"
    )
    assert task_started["max_tokens"] == 4096
