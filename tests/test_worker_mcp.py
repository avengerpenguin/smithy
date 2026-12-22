import asyncio
import logging
from unittest.mock import AsyncMock, Mock, patch

import pytest

import factory_worker


def test_discover_github_tools_uses_bearer_token_and_returns_tools() -> None:
    token = "installation-token"
    tools = [Mock(name="github_tool")]
    adapter = Mock()
    adapter.list_tools = AsyncMock(return_value=tools)

    with patch.object(factory_worker, "MCPAdapter", return_value=adapter) as mcp_adapter:
        result = asyncio.run(factory_worker.discover_github_tools(token))

    mcp_adapter.assert_called_once_with({
        "mcpServers": {
            "github": {
                "transport": "http",
                "url": "https://api.githubcopilot.com/mcp/",
                "headers": {"Authorization": f"Bearer {token}"},
            },
        },
    })
    adapter.list_tools.assert_awaited_once_with()
    assert result == tools


def test_discover_github_tools_logs_safe_jsonrpc_error_and_reraises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = "sensitive-installation-token"
    error = RuntimeError("Server returned an error response")
    error.code = -32600
    error.message = f"Rejected {token}"
    error.data = {"detail": token}
    adapter = Mock()
    adapter.list_tools = AsyncMock(side_effect=error)

    caplog.set_level(logging.ERROR)
    with (
        patch.object(factory_worker, "MCPAdapter", return_value=adapter),
        pytest.raises(RuntimeError) as raised,
    ):
        asyncio.run(factory_worker.discover_github_tools(token))

    assert raised.value is error
    assert factory_worker.GITHUB_MCP_URL in caplog.text
    assert "operation=list_tools" in caplog.text
    assert "code=-32600" in caplog.text
    assert "Rejected [REDACTED]" in caplog.text
    assert "detail': '[REDACTED]'" in caplog.text
    assert token not in caplog.text


def test_discover_github_tools_propagates_cancellation_without_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = Mock()
    adapter.list_tools = AsyncMock(side_effect=asyncio.CancelledError)

    caplog.set_level(logging.ERROR)
    with (
        patch.object(factory_worker, "MCPAdapter", return_value=adapter),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(factory_worker.discover_github_tools("installation-token"))

    assert not caplog.records