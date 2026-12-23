import asyncio
import logging
from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import patch

import pytest
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, StateGraph

import factory_worker


def _message(content="", *, message_type="ai", tool_calls=None, name=None):
    return SimpleNamespace(
        content=content,
        type=message_type,
        tool_calls=tool_calls or [],
        additional_kwargs={},
        name=name,
    )


def _values(state):
    return (), "values", state


class CounterState(TypedDict, total=False):
    count: int
    messages: list


def _counter_graph(target: int):
    graph = StateGraph(CounterState)

    def increment(state: CounterState) -> dict[str, int]:
        return {"count": state.get("count", 0) + 1}

    graph.add_node("increment", increment)
    graph.set_entry_point("increment")
    graph.add_conditional_edges(
        "increment",
        lambda state: END if state["count"] >= target else "increment",
    )
    return graph.compile()


def test_stream_agent_prints_live_text_thinking_tools_and_returns_root_state(
    capsys,
) -> None:
    root_state = {"structured_response": "final", "messages": []}
    streamed_before_completion = []

    class Agent:
        async def astream(self, _input, **kwargs):
            assert kwargs["config"] == {"recursion_limit": 200}
            assert kwargs["stream_mode"] == ["messages", "updates", "values"]
            assert kwargs["subgraphs"] is True
            yield (), "messages", (_message("Working"), {"langgraph_node": "model"})
            streamed_before_completion.append(capsys.readouterr().err)
            yield (
                ("child:1",),
                "messages",
                (
                    _message(
                        [{"type": "reasoning", "reasoning": "Checking the request"}]
                    ),
                    {"langgraph_node": "subagent"},
                ),
            )
            yield (
                (),
                "updates",
                {
                    "model": {
                        "messages": [
                            _message(
                                tool_calls=[
                                    {"name": "shell", "args": {"command": "pwd"}}
                                ]
                            )
                        ]
                    }
                },
            )
            yield (
                ("child:1",),
                "updates",
                {
                    "tools": {
                        "messages": [
                            _message(
                                "directory listing", message_type="tool", name="shell"
                            )
                        ]
                    }
                },
            )
            yield ("child:1",), "values", {"not": "the root state"}
            yield _values(root_state)

    result = asyncio.run(
        factory_worker.stream_agent(Agent(), "do work", "installation-secret")
    )
    output = capsys.readouterr().err

    assert streamed_before_completion == ["[smithy] model: Working"]
    assert "[smithy] subagent: [thinking] Checking the request" in output
    assert '[smithy] tool call: shell {"command": "pwd"}' in output
    assert "[smithy] tool result (shell): directory listing" in output
    assert result is root_state


def test_stream_agent_completes_after_previous_recursion_limit() -> None:
    state = asyncio.run(factory_worker.stream_agent(_counter_graph(100), "do work", ""))

    assert state["count"] == 100


def test_stream_agent_retains_finite_recursion_limit() -> None:
    with pytest.raises(GraphRecursionError):
        asyncio.run(factory_worker.stream_agent(_counter_graph(201), "do work", ""))


def test_stream_agent_redacts_token_split_across_message_chunks(capsys) -> None:
    token = "installation-secret"
    streamed_before_completion = []

    class Agent:
        async def astream(self, _input, **_kwargs):
            yield (
                (),
                "messages",
                (_message("Before install"), {"langgraph_node": "model"}),
            )
            streamed_before_completion.append(capsys.readouterr().err)
            yield (
                (),
                "messages",
                (_message("ation-secret after"), {"langgraph_node": "model"}),
            )
            yield _values({"structured_response": "done"})

    asyncio.run(factory_worker.stream_agent(Agent(), "do work", token))
    output = capsys.readouterr().err
    combined_output = "".join(streamed_before_completion) + output

    assert streamed_before_completion == ["[smithy] model: Before "]
    assert token not in combined_output
    assert "[REDACTED]" in combined_output
    assert "Before " in combined_output
    assert " after" in combined_output


@pytest.mark.parametrize(
    "failure", [RuntimeError("stream failed"), asyncio.CancelledError()]
)
def test_stream_agent_propagates_stream_failures(failure) -> None:
    class Agent:
        async def astream(self, _input, **_kwargs):
            raise failure
            yield  # Make this an async generator.

    with pytest.raises(type(failure)) as raised:
        asyncio.run(factory_worker.stream_agent(Agent(), "do work", ""))

    assert raised.value is failure


def test_stream_agent_requires_final_root_state() -> None:
    class Agent:
        async def astream(self, _input, **_kwargs):
            yield ("child:1",), "values", {"structured_response": "subgraph only"}

    with pytest.raises(RuntimeError, match="final root state"):
        asyncio.run(factory_worker.stream_agent(Agent(), "do work", ""))


def test_run_agent_task_keeps_structured_result_and_retry_behavior(tmp_path) -> None:
    blocked = SimpleNamespace(status="blocked", pr_number=None, summary="try again")
    complete = SimpleNamespace(status="pr_opened", pr_number=23, summary="done")
    attempts = []

    class Agent:
        async def astream(self, agent_input, **kwargs):
            attempts.append((agent_input, kwargs))
            response = blocked if len(attempts) == 1 else complete
            yield _values({"structured_response": response, "messages": []})

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "prepare_repository_checkout") as prepare_checkout,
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

    assert result is complete
    prepare_checkout.assert_called_once()
    assert len(attempts) == 2
    assert (
        "Previous local attempt 1 did not finish cleanly"
        in attempts[1][0]["messages"][0]["content"]
    )
    assert (
        "preserve local changes, and do not delete or reclone it"
        in attempts[1][0]["messages"][0]["content"]
    )
    assert attempts[0][1]["config"] == {"recursion_limit": 200}


def _run_task_with_states(tmp_path, kind, states, retry_count=2):
    attempts = []

    class Agent:
        async def astream(self, agent_input, **_kwargs):
            attempts.append(agent_input)
            state = states[min(len(attempts) - 1, len(states) - 1)]
            yield _values(state)

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "prepare_repository_checkout"),
        patch.object(factory_worker, "create_deep_agent", return_value=Agent()),
    ):
        result = asyncio.run(
            factory_worker.run_agent_task(
                "installation-token",
                kind,
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": retry_count},
            )
        )

    return result, attempts


@pytest.mark.parametrize("kind", ["new_issue", "ci_fix"])
@pytest.mark.parametrize("missing_state", [None, "absent"])
def test_run_agent_task_retries_missing_structured_response_and_recovers(
    tmp_path, kind, missing_state
) -> None:
    completed = SimpleNamespace(status="pr_opened", pr_number=23, summary="done")
    missing = {"messages": []}
    if missing_state is None:
        missing["structured_response"] = None

    result, attempts = _run_task_with_states(
        tmp_path,
        kind,
        [missing, {"structured_response": completed, "messages": []}],
    )

    assert result is completed
    assert len(attempts) == 2
    retry_prompt = attempts[1]["messages"][0]["content"]
    assert "required structured result" in retry_prompt
    assert "preserve local changes" in retry_prompt


@pytest.mark.parametrize("kind", ["new_issue", "ci_fix"])
@pytest.mark.parametrize("missing_state", [None, "absent"])
def test_run_agent_task_returns_blocked_after_missing_results(
    tmp_path, caplog, kind, missing_state
) -> None:
    caplog.set_level(logging.WARNING, logger=factory_worker.__name__)
    missing = {"messages": []}
    if missing_state is None:
        missing["structured_response"] = None

    result, attempts = _run_task_with_states(tmp_path, kind, [missing])

    assert result.status == "blocked"
    assert "structured result" in result.summary.lower()
    assert len(attempts) == 2
    assert f"kind={kind}" in caplog.text
    assert "repo=owner/repo" in caplog.text
    assert "issue=7" in caplog.text
    assert "attempt=1/2" in caplog.text
    assert "attempt=2/2" in caplog.text
    assert "installation-token" not in caplog.text
