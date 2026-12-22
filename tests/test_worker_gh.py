import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import factory_worker


def _assert_remote_check_guidance(prompt: str) -> None:
    assert "gh pr view 7 --repo owner/repo --json headRefOid --jq .headRefOid" in prompt
    assert "gh pr checks 7 --repo owner/repo --watch --interval 10" in prompt
    assert "gh run list --repo owner/repo --commit <head-sha>" in prompt
    assert "gh run view <run-id> --repo owner/repo --log-failed" in prompt
    assert "allow delayed registration" in prompt
    assert "recheck the PR head before completion" in prompt
    assert "three watch/repair cycles" in prompt
    assert (
        "Pending, missing, stale, timed-out, or inaccessible checks are unverified"
        in prompt
    )
    assert "report blocked" in prompt
    assert "never success" in prompt


def _assert_memory_persistence_guidance(prompt: str) -> None:
    prompt = prompt.lower()
    assert "before returning your final result" in prompt
    assert "save concise, repository-labelled reusable lessons" in prompt
    assert "/workspace/memories/agents.md" in prompt
    assert "update its index" in prompt
    assert "never save credentials, secrets, or transient logs" in prompt


def test_system_prompt_obeys_repository_size_limit_and_preserves_follow_ups() -> None:
    prompt = factory_worker.build_system_prompt("owner/repo", {"max_diff_lines": 400})

    assert "strictly under 350" in prompt
    assert "additions plus deletions" in prompt
    assert "complete diff against its intended base" in prompt
    assert "including tests and documentation" in prompt
    assert "tidy first" in prompt
    assert "genuinely smaller PR diffs—not" in prompt
    assert "more commits" in prompt
    assert "Use `Refs #<number>` for partial slices" in prompt
    assert "reserve\n   `Closes #<number>`" in prompt
    assert "additional\n   PRs and remaining work in the summary" in prompt
    assert "retaining the primary `pr_number`" in prompt
    _assert_memory_persistence_guidance(prompt)

    stricter_prompt = factory_worker.build_system_prompt(
        "owner/repo", {"max_diff_lines": 240}
    )
    assert "strictly under 240" in stricter_prompt


def test_agent_uses_gh_for_git_without_exposing_token(
    tmp_path, monkeypatch, capsys
) -> None:
    token = "installation-secret"
    monkeypatch.setenv("GH_TOKEN", "host-token")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "smithy@example.com")
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
    captured = {}

    class Agent:
        async def astream(self, agent_input, **_kwargs):
            captured["prompt"] = agent_input["messages"][0]["content"]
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

    def create_agent(**kwargs):
        captured["backend"] = kwargs["backend"]
        captured["system_prompt"] = kwargs["system_prompt"]
        return Agent()

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "prepare_repository_checkout") as prepare_checkout,
        patch.object(factory_worker, "create_deep_agent", side_effect=create_agent),
    ):
        asyncio.run(
            factory_worker.run_agent_task(
                token,
                "new_issue",
                "owner/repo",
                SimpleNamespace(number=7, title="Task", body="Description"),
                {"model": "test-model", "max_local_retries": 1},
            )
        )

    backend = captured["backend"].default
    assert backend.virtual_mode is False
    assert backend.execute(
        'printf "%s\\n" "$GH_TOKEN" "$GH_PROMPT_DISABLED" '
        '"$GIT_TERMINAL_PROMPT" "$GIT_AUTHOR_EMAIL" "$PATH"'
    ).output.splitlines() == [
        token,
        "1",
        "0",
        "smithy@example.com",
        "/usr/local/bin:/usr/bin",
    ]
    prepare_checkout.assert_called_once()
    assert "already cloned" in captured["prompt"]
    assert "read_file` with the `file_path` argument" in captured["prompt"]
    assert "gh repo clone" not in captured["prompt"]
    assert "gh auth setup-git" not in captured["prompt"]
    assert "gh config set git_protocol" not in captured["prompt"]
    assert "gh pr create --draft" in captured["prompt"]
    assert (
        "Use `Closes #7` only if this PR completes the full issue" in captured["prompt"]
    )
    assert "otherwise use `Refs #7`" in captured["prompt"]
    _assert_remote_check_guidance(captured["prompt"])
    _assert_memory_persistence_guidance(captured["prompt"])
    assert (
        "HTTPS Git authentication are preconfigured in the image"
        in captured["system_prompt"]
    )
    assert "`file_path` argument (not `path`)" in captured["system_prompt"]
    assert "gh auth setup-git" not in captured["system_prompt"]
    assert token not in captured["prompt"]
    assert token not in captured["system_prompt"]
    assert "x-access-token:" not in captured["prompt"]
    assert factory_worker.os.environ["GH_TOKEN"] == "host-token"
    assert capsys.readouterr().err == ""


def test_ci_fix_prompt_uses_gh_to_checkout_pull_request(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    captured = {}

    class Agent:
        async def astream(self, agent_input, **_kwargs):
            captured["prompt"] = agent_input["messages"][0]["content"]
            yield (
                (),
                "values",
                {
                    "structured_response": factory_worker.AgentRunResult(
                        status="blocked", summary="done"
                    ),
                    "messages": [],
                },
            )

    with (
        patch.object(factory_worker, "WORKSPACE_ROOT", tmp_path),
        patch.object(factory_worker, "ChatOpenAI"),
        patch.object(factory_worker, "prepare_repository_checkout") as prepare_checkout,
        patch.object(factory_worker, "create_deep_agent", return_value=Agent()),
    ):
        asyncio.run(
            factory_worker.run_agent_task(
                "installation-secret",
                "ci_fix",
                "owner/repo",
                SimpleNamespace(number=7, title="CI failed", body=""),
                {"model": "test-model", "max_local_retries": 1},
            )
        )

    prompt = captured["prompt"]
    prepare_checkout.assert_called_once()
    assert "already cloned" in prompt
    assert "with PR #7 checked out" in prompt
    assert "read_file` with the `file_path` argument" in prompt
    assert "gh repo clone" not in prompt
    assert "gh pr checkout" not in prompt
    assert "gh pr checks 7 --repo owner/repo" in prompt
    assert "gh run view <run-id> --repo owner/repo --log-failed" in prompt
    _assert_remote_check_guidance(prompt)
    _assert_memory_persistence_guidance(prompt)
    assert "GitHub MCP" not in prompt
    assert "gh auth setup-git" not in prompt
    assert "gh config set git_protocol" not in prompt
    assert "x-access-token:" not in prompt
    assert "installation-secret" not in prompt
