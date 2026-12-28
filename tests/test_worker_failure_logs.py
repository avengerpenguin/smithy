import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

import factory_worker

TOKEN = "installation-secret"


@pytest.fixture
def run_task(tmp_path, monkeypatch):
    monkeypatch.delenv("SMITHY_FAILURE_LOG_DIR", raising=False)

    def run(agent, retries=2):
        with (
            patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
            patch.object(factory_worker, "ChatOpenAI"),
            patch.object(factory_worker, "prepare_repository_checkout"),
            patch.object(factory_worker, "create_deep_agent", return_value=agent),
        ):
            return asyncio.run(
                factory_worker.run_agent_task(
                    TOKEN,
                    "new_issue",
                    "owner/repo",
                    SimpleNamespace(number=7, title="Task", body=f"Body {TOKEN}"),
                    {"model": "test-model", "max_local_retries": retries},
                )
            )

    return run


def test_exhaustion_keeps_one_untruncated_trace(run_task, tmp_path, capsys, caplog):
    arguments = {"command": "long arguments " * 300}
    output = "long output " * 300
    call = AIMessage(
        content="", tool_calls=[{"name": "shell", "args": arguments, "id": "call-1"}]
    )
    result = ToolMessage(content=f"{output}{TOKEN}", tool_call_id="call-1")
    blocked = factory_worker.AgentRunResult(status="blocked", summary="try again")

    class Agent:
        attempts = 0

        async def astream(self, _input, **_kwargs):
            self.attempts += 1
            yield (), "updates", {"model": {"messages": [call]}}
            yield ("child:1",), "messages", (AIMessageChunk(content="thinking"), {})
            yield ("child:1",), "updates", {"tools": {"messages": [result]}}
            yield (
                (),
                "values",
                {
                    "messages": [call, result],
                    "structured_response": blocked if self.attempts == 1 else None,
                },
            )

    response = run_task(Agent())
    (path,) = (tmp_path / "failure_logs").glob("*.jsonl")
    raw = path.read_text()
    records = [json.loads(line) for line in raw.splitlines()]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert response.status == "blocked"
    assert path.name in response.summary
    assert str(path) in caplog.text
    assert TOKEN not in raw
    assert records[0]["model"] == "test-model"
    assert "owner/repo" in records[0]["system_prompt"]
    starts = [record for record in records if record["event"] == "attempt_started"]
    assert [start["attempt"] for start in starts] == [1, 2]
    assert "Body [REDACTED]" in starts[0]["prompt"]
    assert "summary=try again" in starts[1]["prompt"]
    attempts = [record for record in records if record["event"] == "attempt_finished"]
    assert attempts[0]["result"]["summary"] == "try again"
    assert attempts[1]["missing_structured_response"] is True
    assert records[-1]["event"] == "retries_exhausted"
    events = [record for record in records if record["event"] == "stream"]
    assert [event["attempt"] for event in events] == [1] * 4 + [2] * 4
    assert (
        events[0]["data"]["model"]["messages"][0]["tool_calls"][0]["args"] == arguments
    )
    assert events[1]["namespace"] == ["child:1"]
    assert events[1]["data"][0]["content"] == "thinking"
    assert events[2]["data"]["tools"]["messages"][0]["content"] == f"{output}[REDACTED]"
    console = capsys.readouterr().err
    assert "[truncated" in console
    assert output not in console


@pytest.mark.parametrize("status", ["pr_opened", "decomposed"])
def test_success_discards_trace_after_retry(run_task, tmp_path, status):
    response = factory_worker.AgentRunResult(status=status, pr_number=5, summary="done")

    class Agent:
        attempts = 0

        async def astream(self, _input, **_kwargs):
            self.attempts += 1
            yield (
                (),
                "values",
                {"structured_response": response if self.attempts == 2 else None},
            )

    assert run_task(Agent()) is response
    assert not list((tmp_path / "failure_logs").iterdir())


def test_stream_error_keeps_partial_trace_and_propagates(
    run_task, tmp_path, monkeypatch, caplog
):
    directory = tmp_path / "custom-logs"
    monkeypatch.setenv("SMITHY_FAILURE_LOG_DIR", str(directory))
    failure = RuntimeError(f"stream failed with {TOKEN}")

    class Agent:
        async def astream(self, _input, **_kwargs):
            yield (), "messages", (AIMessageChunk(content="partial output"), {})
            raise failure

    for _ in range(2):
        with pytest.raises(RuntimeError) as raised:
            run_task(Agent())
        assert raised.value is failure

    paths = sorted(directory.glob("*.jsonl"))
    assert len(paths) == 2
    for path in paths:
        raw = path.read_text()
        records = [json.loads(line) for line in raw.splitlines()]
        assert TOKEN not in raw
        assert records[-2]["data"][0]["content"] == "partial output"
        assert records[-1]["event"] == "exception"
        assert "Traceback" in records[-1]["traceback"]
        assert "RuntimeError: stream failed with [REDACTED]" in records[-1]["traceback"]
        assert str(path) in caplog.text


def test_unwritable_log_location_does_not_break_retries(
    run_task, tmp_path, monkeypatch
):
    not_a_directory = tmp_path / "file"
    not_a_directory.touch()
    monkeypatch.setenv("SMITHY_FAILURE_LOG_DIR", str(not_a_directory))

    class Agent:
        attempts = 0

        async def astream(self, _input, **_kwargs):
            self.attempts += 1
            yield (), "values", {}

    agent = Agent()
    response = run_task(agent)
    assert agent.attempts == 2
    assert response.status == "blocked"
    assert "Diagnostic log" not in response.summary


def test_compose_persists_failure_logs_outside_checkout():
    root = Path(factory_worker.__file__).parent
    worker = yaml.safe_load((root / "compose.yml").read_text())["services"]["smithy"]
    assert "./.failure-logs:/workspace/failure_logs:rw" in worker["volumes"]
    assert "/.failure-logs/" in (root / ".gitignore").read_text().splitlines()
