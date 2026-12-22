import asyncio
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import factory_worker


def test_agent_run_result_defaults_sub_issues_to_empty_list() -> None:
    result = factory_worker.AgentRunResult(status="blocked", summary="stuck")
    assert result.sub_issues == []


def test_system_prompt_instructs_decomposition_for_oversized_issues() -> None:
    prompt = factory_worker.build_system_prompt("owner/repo", {"max_diff_lines": 400})

    assert "Assess the task's blast radius before writing code" in prompt
    assert "creating a new subsystem AND wiring it in" in prompt
    assert "touches more than 3 files" in prompt
    assert "would\n   exceed 350 changed lines" in prompt
    assert "do NOT write code" in prompt
    assert "2-4 small\n   sequential sub-issues with `gh issue create`" in prompt
    assert "`--label agent-ready` only\n   to the first sub-issue" in prompt
    assert "`Part of #<parent>` and `Depends on #<prev>`" in prompt
    assert "Comment the list of\n   sub-issues on the parent issue" in prompt
    assert "`status='decomposed'`" in prompt
    assert "`sub_issues` set to the new issue numbers" in prompt

    stricter_prompt = factory_worker.build_system_prompt(
        "owner/repo", {"max_diff_lines": 240}
    )
    assert "would\n   exceed 240 changed lines" in stricter_prompt


def _run_worker_once(run_agent_task: AsyncMock) -> list:
    issue = SimpleNamespace(number=25, title="Big issue")
    enabled_repos = {"owner/repo": {"model": "test-model"}}
    client_calls = count()

    def get_client():
        if next(client_calls) == 0:
            return object(), "tok"
        raise asyncio.CancelledError

    async def direct_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    with (
        patch.object(
            factory_worker,
            "load_config",
            return_value=({"poll_interval_seconds": 0}, enabled_repos),
        ),
        patch.object(factory_worker, "get_github_client", side_effect=get_client),
        patch.object(
            factory_worker,
            "fetch_next_work_item",
            return_value=("new_issue", "owner/repo", issue),
        ),
        patch.object(factory_worker, "update_issue_state") as update_state,
        patch.object(factory_worker, "run_agent_task", run_agent_task),
        patch.object(factory_worker.asyncio, "to_thread", new=direct_to_thread),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(factory_worker.worker_loop())
    return update_state.call_args_list


def test_worker_loop_marks_decomposed_issue_as_epic_with_sub_issue_links() -> None:
    run_agent_task = AsyncMock(
        return_value=factory_worker.AgentRunResult(
            status="decomposed",
            sub_issues=[26, 27, 28],
            summary="Split into three sequential slices.",
        )
    )

    calls = _run_worker_once(run_agent_task)

    assert len(calls) == 2
    claim_kwargs = calls[0].kwargs
    assert claim_kwargs["add_labels"] == ["agent-working"]
    assert claim_kwargs["remove_labels"] == ["agent-ready", "agent-fix-ci"]

    decompose_kwargs = calls[1].kwargs
    assert decompose_kwargs["add_labels"] == ["agent-epic"]
    assert decompose_kwargs["remove_labels"] == ["agent-working"]
    comment = decompose_kwargs["comment"]
    assert "decomposed this issue" in comment
    assert "- #26\n- #27\n- #28" in comment
    assert "Split into three sequential slices." in comment
    assert "agent-stuck" not in str(calls[1])


def test_worker_loop_does_not_retry_decomposed_results() -> None:
    run_agent_task = AsyncMock(
        return_value=factory_worker.AgentRunResult(
            status="decomposed", sub_issues=[26], summary="One slice."
        )
    )

    _run_worker_once(run_agent_task)

    assert run_agent_task.call_count == 1
