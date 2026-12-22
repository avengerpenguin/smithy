import asyncio
from types import SimpleNamespace

import factory_worker


def _message(content="", *, message_type="ai", tool_calls=None, name=None):
    return SimpleNamespace(
        content=content,
        type=message_type,
        tool_calls=tool_calls or [],
        additional_kwargs={},
        name=name,
    )


def test_truncate_trace_keeps_short_text_unchanged() -> None:
    assert factory_worker._truncate_trace("short text") == "short text"


def test_truncate_trace_limits_long_text() -> None:
    long_text = "x" * 1000
    truncated = factory_worker._truncate_trace(long_text)

    assert truncated.startswith("x" * factory_worker.TRACE_MAX_CHARS)
    assert f"[truncated {1000 - factory_worker.TRACE_MAX_CHARS} chars]" in truncated
    assert len(truncated) < len(long_text)


def test_format_tool_call_truncates_large_arguments() -> None:
    call = {"name": "shell", "args": {"command": "y" * 2000}}
    line = factory_worker._format_tool_call(call)

    assert line.startswith('[smithy] tool call: shell {"command": "yyy')
    assert "[truncated" in line
    assert "yyy" * 2000 not in line


def test_format_tool_call_keeps_small_arguments_intact() -> None:
    call = {"name": "shell", "args": {"command": "pwd"}}
    assert (
        factory_worker._format_tool_call(call)
        == '[smithy] tool call: shell {"command": "pwd"}\n'
    )


def test_stream_agent_truncates_large_tool_results(capsys) -> None:
    big_result = "data" * 500

    class Agent:
        async def astream(self, _input, **_kwargs):
            yield (
                (),
                "updates",
                {
                    "tools": {
                        "messages": [
                            _message(big_result, message_type="tool", name="shell")
                        ]
                    }
                },
            )
            yield (), "values", {"structured_response": "done"}

    asyncio.run(factory_worker.stream_agent(Agent(), "do work", ""))
    output = capsys.readouterr().err

    assert big_result not in output
    assert "[smithy] tool result (shell): " in output
    assert "[truncated" in output
    assert output.count("data") * 4 <= factory_worker.TRACE_MAX_CHARS + 100


def test_stream_agent_keeps_small_tool_results_intact(capsys) -> None:
    class Agent:
        async def astream(self, _input, **_kwargs):
            yield (
                (),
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
            yield (), "values", {"structured_response": "done"}

    asyncio.run(factory_worker.stream_agent(Agent(), "do work", ""))
    output = capsys.readouterr().err

    assert "[smithy] tool result (shell): directory listing" in output
    assert "[truncated" not in output
