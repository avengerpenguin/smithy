from types import SimpleNamespace
from unittest.mock import Mock, patch

from github import GithubException

import factory_worker


def _issue(number: int, repo: str = "owner/repo") -> Mock:
    issue = Mock()
    issue.number = number
    issue.repository = SimpleNamespace(full_name=repo)
    return issue


def _pr(
    *,
    check_runs=(),
    mergeable_state: str = "clean",
    reviews=(),
    fail: bool = False,
) -> Mock:
    pr = Mock()
    commit = Mock()
    if fail:
        commit.get_check_runs.side_effect = GithubException(500, {})
    else:
        commit.get_check_runs.return_value = [
            SimpleNamespace(status=status, conclusion=conclusion)
            for status, conclusion in check_runs
        ]
    pr.get_commits.return_value = [commit]
    pr.mergeable_state = mergeable_state
    pr.get_reviews.return_value = [SimpleNamespace(state=state) for state in reviews]
    return pr


def _gh_with_open_prs(open_pr_issues, *label_searches):
    """Mock gh: get_user -> bot, first search_issues call is the open-PR tier."""
    gh = Mock()
    gh.get_user.return_value = SimpleNamespace(login="smithy[bot]")
    gh.search_issues.side_effect = [iter(open_pr_issues), *label_searches]
    return gh


def _fetch(gh, enabled_repos=None):
    with patch.object(
        factory_worker, "preflight_repo_ready", return_value=(True, "ok")
    ):
        return factory_worker.fetch_next_work_item(
            gh, enabled_repos or {"owner/repo": {}}
        )


def test_open_pr_with_failing_check_outranks_new_issue() -> None:
    issue = _issue(9)
    issue.as_pull_request.return_value = _pr(check_runs=[("completed", "failure")])
    gh = _gh_with_open_prs([issue], iter([_issue(12)]), iter([]))

    work = _fetch(gh)

    assert work is not None
    kind, repo, found = work
    assert kind == "open_pr"
    assert repo == "owner/repo"
    assert found is issue
    assert gh.search_issues.call_count == 1
    assert gh.search_issues.call_args_list[0].kwargs["query"] == (
        "is:open is:pr author:smithy[bot] repo:owner/repo"
    )


def test_open_pr_with_conflicts_is_claimed() -> None:
    issue = _issue(9)
    issue.as_pull_request.return_value = _pr(mergeable_state="dirty")
    gh = _gh_with_open_prs([issue], iter([]), iter([]))

    work = _fetch(gh)

    assert work is not None
    assert work[0] == "open_pr"
    assert work[2].number == 9


def test_open_pr_with_requested_changes_is_claimed() -> None:
    issue = _issue(9)
    issue.as_pull_request.return_value = _pr(reviews=["CHANGES_REQUESTED"])
    gh = _gh_with_open_prs([issue], iter([]), iter([]))

    work = _fetch(gh)

    assert work is not None
    assert work[0] == "open_pr"


def test_healthy_open_pr_falls_through_to_new_issue() -> None:
    issue = _issue(9)
    issue.as_pull_request.return_value = _pr(
        check_runs=[("completed", "success")], reviews=["APPROVED"]
    )
    gh = _gh_with_open_prs([issue], iter([]), iter([_issue(12)]))

    work = _fetch(gh)

    assert work is not None
    assert work[0] == "new_issue"
    assert work[2].number == 12
    assert gh.search_issues.call_count == 3


def test_open_pr_detection_failure_falls_through() -> None:
    issue = _issue(9)
    issue.as_pull_request.return_value = _pr(fail=True)
    gh = _gh_with_open_prs([issue], iter([]), iter([_issue(12)]))

    work = _fetch(gh)

    assert work is not None
    assert work[0] == "new_issue"


def test_open_pr_skips_unmanaged_repos() -> None:
    issue = _issue(9, "unmanaged/repo")
    issue.as_pull_request.return_value = _pr(check_runs=[("completed", "failure")])
    gh = _gh_with_open_prs([issue], iter([]), iter([_issue(12)]))

    work = _fetch(gh)

    assert work is not None
    assert work[0] == "new_issue"
    assert work[2].number == 12


def test_open_pr_skips_repo_failing_preflight() -> None:
    issue = _issue(9)
    issue.as_pull_request.return_value = _pr(check_runs=[("completed", "failure")])
    gh = _gh_with_open_prs([issue], iter([]), iter([_issue(12)]))

    with patch.object(
        factory_worker, "preflight_repo_ready", return_value=(False, "not ready")
    ):
        work = factory_worker.fetch_next_work_item(gh, {"owner/repo": {}})

    assert work is None


class _StrictCommit:
    def __init__(self, check_runs) -> None:
        self._check_runs = check_runs

    def get_check_runs(self):
        return [
            SimpleNamespace(status=status, conclusion=conclusion)
            for status, conclusion in self._check_runs
        ]


class _StrictPullRequest:
    """Exposes only the real PyGithub PullRequest API used by the worker.

    A bare Mock() would silently invent pr.get_commit(), hiding the fact
    that PyGithub has no such method; this stub fails loudly instead.
    """

    def __init__(self, *, check_runs=(), mergeable_state="clean", reviews=()) -> None:
        self._check_runs = check_runs
        self.mergeable_state = mergeable_state
        self._reviews = reviews

    def get_commits(self):
        return [_StrictCommit(self._check_runs)]

    def get_reviews(self):
        return [SimpleNamespace(state=state) for state in self._reviews]


def test_open_pr_detection_uses_real_pygithub_api() -> None:
    assert factory_worker._open_pr_needs_attention(
        _StrictPullRequest(check_runs=[("completed", "failure")])
    )
    assert factory_worker._open_pr_needs_attention(
        _StrictPullRequest(mergeable_state="dirty")
    )
    assert factory_worker._open_pr_needs_attention(
        _StrictPullRequest(reviews=["CHANGES_REQUESTED"])
    )
    assert not factory_worker._open_pr_needs_attention(
        _StrictPullRequest(check_runs=[("completed", "success")])
    )


def test_open_pr_tier_skipped_when_identity_lookup_fails() -> None:
    gh = Mock()
    gh.get_user.side_effect = GithubException(403, {})
    gh.search_issues.side_effect = [iter([]), iter([_issue(12)])]

    with patch.object(
        factory_worker, "preflight_repo_ready", return_value=(True, "ok")
    ):
        work = factory_worker.fetch_next_work_item(gh, {"owner/repo": {}})

    assert work is not None
    assert work[0] == "new_issue"
    assert gh.search_issues.call_count == 2
