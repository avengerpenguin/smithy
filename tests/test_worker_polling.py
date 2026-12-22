import asyncio
import logging
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from github.PaginatedList import PaginatedList

import factory_worker


class SearchIssue:
    def __init__(self, requester, headers, attributes) -> None:
        self.number = attributes["number"]
        self.repository = SimpleNamespace(full_name=attributes["repository"])


def _paginated_search(items: list[dict]):
    requester = Mock()
    requester.per_page = 30
    requester.requestJsonAndCheck.return_value = (
        {},
        {"total_count": len(items), "incomplete_results": False, "items": items},
    )
    return PaginatedList(SearchIssue, requester, firstUrl="/search/issues"), requester


def _search_item(number: int, repo: str = "owner/repo") -> dict:
    return {"number": number, "repository": repo}


def _github_with_searches(*searches):
    gh = Mock()
    gh.search_issues.side_effect = [search for search, _ in searches]
    return gh


def test_empty_search_results_query_both_priority_tiers() -> None:
    ci_fixes, ci_requester = _paginated_search([])
    new_issues, issue_requester = _paginated_search([])
    gh = _github_with_searches((ci_fixes, ci_requester), (new_issues, issue_requester))

    assert factory_worker.fetch_next_work_item(gh, {"owner/repo": {}}) is None

    assert [call.kwargs["query"] for call in gh.search_issues.call_args_list] == [
        "is:open label:agent-fix-ci repo:owner/repo",
        "is:open label:agent-ready repo:owner/repo",
    ]
    ci_requester.requestJsonAndCheck.assert_called_once()
    issue_requester.requestJsonAndCheck.assert_called_once()


def test_empty_ci_fix_search_falls_back_to_new_issue() -> None:
    ci_fixes, _ = _paginated_search([])
    new_issues, _ = _paginated_search([_search_item(12)])
    gh = _github_with_searches((ci_fixes, Mock()), (new_issues, Mock()))

    with patch.object(
        factory_worker, "preflight_repo_ready", return_value=(True, "ok")
    ):
        work = factory_worker.fetch_next_work_item(gh, {"owner/repo": {}})

    assert work is not None
    kind, repo, issue = work
    assert kind == "new_issue"
    assert repo == "owner/repo"
    assert issue.number == 12
    assert gh.search_issues.call_count == 2


def test_short_search_results_and_skipped_candidates_exhaust_safely() -> None:
    ci_fixes, _ = _paginated_search(
        [_search_item(1, "unmanaged/repo"), _search_item(2)]
    )
    new_issues, _ = _paginated_search([])
    gh = _github_with_searches((ci_fixes, Mock()), (new_issues, Mock()))

    with patch.object(
        factory_worker, "preflight_repo_ready", return_value=(False, "not ready")
    ) as preflight:
        assert factory_worker.fetch_next_work_item(gh, {"owner/repo": {}}) is None

    assert preflight.call_count == 1
    assert gh.search_issues.call_count == 2


def test_ci_fix_priority_is_preserved() -> None:
    ci_fixes, _ = _paginated_search([_search_item(1)])
    new_issues, _ = _paginated_search([_search_item(2)])
    gh = _github_with_searches((ci_fixes, Mock()), (new_issues, Mock()))

    with patch.object(
        factory_worker, "preflight_repo_ready", return_value=(True, "ok")
    ):
        work = factory_worker.fetch_next_work_item(gh, {"owner/repo": {}})

    assert work is not None
    assert work[0] == "ci_fix"
    assert work[2].number == 1
    gh.search_issues.assert_called_once()


def test_search_considers_at_most_five_candidates() -> None:
    candidates, _ = _paginated_search([_search_item(number) for number in range(1, 7)])
    new_issues, _ = _paginated_search([])
    gh = _github_with_searches((candidates, Mock()), (new_issues, Mock()))

    with patch.object(
        factory_worker, "preflight_repo_ready", return_value=(False, "not ready")
    ) as preflight:
        assert factory_worker.fetch_next_work_item(gh, {"owner/repo": {}}) is None

    assert preflight.call_count == 5
    assert gh.search_issues.call_count == 2


@pytest.mark.parametrize(
    ("failure", "expected_phase"),
    [
        ("authentication", "GitHub authentication"),
        ("search", "work-item search"),
        ("agent", "running new_issue on owner/repo#7"),
    ],
)
def test_worker_logs_traceback_context_and_retries(
    failure: str,
    expected_phase: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    issue = SimpleNamespace(number=7, title="Test issue")
    enabled_repos = {"owner/repo": {"model": "test-model"}}
    client_calls = count()

    def get_client():
        if next(client_calls) == 0:
            if failure == "authentication":
                raise RuntimeError("authentication failed")
            return Mock(), "test-token"
        raise asyncio.CancelledError

    def search(*args):
        if failure == "search":
            raise RuntimeError("search failed")
        return "new_issue", "owner/repo", issue

    async def no_sleep(_seconds: float) -> None:
        return None

    async def direct_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    agent = AsyncMock()
    if failure == "agent":
        agent.side_effect = RuntimeError("agent failed")

    caplog.set_level(logging.ERROR)
    with (
        patch.object(
            factory_worker,
            "load_config",
            return_value=({"poll_interval_seconds": 0}, enabled_repos),
        ),
        patch.object(
            factory_worker, "get_github_client", side_effect=get_client
        ) as get_client_mock,
        patch.object(factory_worker, "fetch_next_work_item", side_effect=search),
        patch.object(factory_worker, "update_issue_state"),
        patch.object(factory_worker, "run_agent_task", agent),
        patch.object(factory_worker.asyncio, "to_thread", new=direct_to_thread),
        patch.object(factory_worker.asyncio, "sleep", new=no_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(factory_worker.worker_loop())

    assert get_client_mock.call_count == 2
    assert f"phase={expected_phase}" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert f"RuntimeError: {failure} failed" in caplog.text


def test_worker_propagates_cancellation_without_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def direct_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    caplog.set_level(logging.ERROR)
    with (
        patch.object(factory_worker, "load_config", return_value=({}, {})),
        patch.object(
            factory_worker, "get_github_client", side_effect=asyncio.CancelledError
        ),
        patch.object(factory_worker.asyncio, "to_thread", new=direct_to_thread),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(factory_worker.worker_loop())

    assert "[smithy error]" not in caplog.text
