import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

import yaml
from deepagents import create_deep_agent
from deepagents.backends import LocalShellBackend
from github import Auth, Github, GithubException, GithubIntegration
from github.Issue import Issue
from langchain.mcp import MCPAdapter
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field
from keyring import get_password

# --- Environment & Gateway Config ---
GITHUB_APP_ID = get_password("smithy", "GITHUB_APP_ID")
GITHUB_INSTALLATION_ID = get_password("smithy", "GITHUB_INSTALLATION_ID")
GITHUB_PRIVATE_KEY = get_password("smithy", "GITHUB_PRIVATE_KEY")

GATEWAY_URL = os.getenv("GATEWAY_URL", "http://docker.internal.local:5276/v1")
CONFIG_PATH = Path(os.getenv("SMITHY_CONFIG", "/app/repos.yaml"))
WORKSPACE_ROOT = Path("/workspace")


class AgentRunResult(BaseModel):
    status: str = Field(description="'pr_opened', 'pr_updated', or 'blocked'")
    pr_number: int | None = Field(
        default=None,
        description="The PR number created or updated",
    )
branch_name: str | None = Field(default=None, description="Git branch name pushed")
summary: str = Field(
    description="Concise summary of changes made or why smithy[bot] is blocked",
)


def load_config() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Load repos.yaml dynamically so repos can be toggled without restarting."""
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    defaults = raw.get("defaults", {})
    enabled_repos = {
        entry["repo"]: {**defaults, **entry}
        for entry in raw.get("repos", [])
        if entry.get("enabled", False)
    }
    return defaults, enabled_repos


def get_github_client() -> tuple[Github, str]:
    """Authenticate as smithy[bot] and return both the PyGithub client and raw
    installation token."""
    app_auth = Auth.AppAuth(GITHUB_APP_ID, GITHUB_PRIVATE_KEY)
    integration = GithubIntegration(auth=app_auth)
    gh = integration.get_github_for_installation(GITHUB_INSTALLATION_ID)
    token = integration.get_access_token(GITHUB_INSTALLATION_ID).token
    return gh, token


def preflight_repo_ready(gh: Github, repo_full_name: str) -> tuple[bool, str]:
    """Ensure AGENTS.md and scripts/verify_agent.sh exist on the default branch."""
    repo = gh.get_repo(repo_full_name)
    for required_file in ("AGENTS.md", "scripts/verify_agent.sh"):
        try:
            repo.get_contents(required_file)
        except GithubException:
            return False, (f"Missing required onboarding file `{required_file}` on "
                           f"default branch.")
    return True, "ok"


def fetch_next_work_item(
    gh: Github, enabled_repos: dict[str, dict[str, Any]],
) -> tuple[str, str, Issue] | None:
    """Query all enabled repos in one Search API call per priority tier."""
    if not enabled_repos:
        return None

    repo_qualifiers = " ".join(f"repo:{r}" for r in enabled_repos)

    for kind, label in [("ci_fix", "agent-fix-ci"), ("new_issue", "agent-ready")]:
        query = f"is:open label:{label} {repo_qualifiers}"
        for issue in gh.search_issues(query=query, sort="updated", order="asc")[:5]:
            repo_full = issue.repository.full_name
            if repo_full not in enabled_repos:
                continue

            ok, reason = preflight_repo_ready(gh, repo_full)
            if not ok:
                print(
                    f"[smithy] Skipping {repo_full}#{issue.number}: {reason}",
                    flush=True,
                )
                continue

            return kind, repo_full, issue

    return None


def update_issue_state(
    issue: Issue,
    add_labels: list[str] | None = None,
    remove_labels: list[str] | None = None,
    comment: str | None = None,
) -> None:
    """Safely update labels and optionally post a comment on an issue/PR."""
    for lbl in remove_labels or []:
        try:
            issue.remove_from_labels(lbl)
        except GithubException:
            pass  # Label wasn't present
    if add_labels:
        issue.add_to_labels(*add_labels)
    if comment:
        issue.create_comment(comment)


def build_system_prompt(repo: str, repo_cfg: dict[str, Any]) -> str:
    protected = ", ".join(f"`{p}`" for p in repo_cfg.get("protected_paths", []))
    max_lines = repo_cfg.get("max_diff_lines", 400)
    return f"""You are `smithy[bot]`, an autonomous software engineering agent 
    operating inside an isolated Docker workspace for `{repo}`.

HARD GUARDRAILS:
1. Read `AGENTS.md` in the repository root first and follow all repo-specific 
conventions.
2. NEVER modify or delete existing files under `tests/`. You may only add new test 
files.
3. NEVER modify protected paths: {protected}.
4. Keep changes atomic and strictly under {max_lines} changed lines (`git diff 
--shortstat`). If a task is larger, implement the cleanest vertical slice and 
document follow-ups in the PR body.
5. Before pushing any commit, you MUST run `./scripts/verify_agent.sh` (and 
`pre-commit run --all-files` if `.pre-commit-config.yaml` exists) and ensure it exits 0.
6. Always open PRs as **Draft PRs** linked to the issue (`Closes #<number>`). Never 
push directly to `main`.
"""


async def run_agent_task(
    token: str, kind: str, repo: str, issue: Issue, repo_cfg: dict[str, Any],
) -> AgentRunResult:
    repo_dir = WORKSPACE_ROOT / "repo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir)

    llm = ChatOpenAI(
        base_url=GATEWAY_URL,
        api_key="local-gateway",
        model=repo_cfg["model"],
        temperature=0.1,
    )

    adapter = MCPAdapter({
        "mcpServers": {
            "github": {
                "transport": "http",
                "url": "https://api.githubcopilot.com/mcp/",
                "headers": {
                    "Authorization": f"Bearer ${token}"
                }
            },
        },
    })
    tools = await adapter.list_tools()

    agent = create_deep_agent(
        model=llm,
        tools=tools,
        backend=LocalShellBackend(root_dir=str(WORKSPACE_ROOT)),
        system_prompt=build_system_prompt(repo, repo_cfg),
        response_format=AgentRunResult,
    )

    clone_url = f"https://x-access-token:{token}@github.com{repo}.git"
    number = issue.number

    if kind == "new_issue":
        task_prompt = (
            f"Implement GitHub Issue #{number} in `{repo}`: {issue.title}\n\n"
            f"Issue Description:\n{issue.body or '(no description)'}\n\n"
            f"Steps:\n"
            f"1. Clone `{clone_url}` into `/workspace/repo`.\n"
            f"2. Create and checkout branch `agent/issue-{number}`.\n"
            f"3. Read `AGENTS.md`, implement the change, and add unit tests.\n"
            f"4. Run `./scripts/verify_agent.sh` and fix any failures.\n"
            f"5. Push `agent/issue-{number}` and open a Draft PR referencing `Closes "
            f"#{number}`."
        )
    else:
        task_prompt = (
            f"CI failed on Pull Request #{number} in `{repo}`: {issue.title}\n\n"
            f"Steps:\n"
            f"1. Use the GitHub MCP tools to inspect the failing check runs and error "
            f"logs on PR #{number}.\n"
            f"2. Clone `{clone_url}` into `/workspace/repo` and checkout the PR's "
            f"head branch.\n"
            f"3. Fix the root cause, verify locally with `./scripts/verify_agent.sh`, "
            f"and push the updated commit."
        )

    max_retries = repo_cfg.get("max_local_retries", 3)
    last_result: AgentRunResult | None = None

    for attempt in range(1, max_retries + 1):
        prompt = task_prompt
        if last_result is not None:
            prompt += (
                f"\n\nPrevious local attempt {attempt - 1} did not finish cleanly "
                f"(status={last_result.status}, summary={last_result.summary}). "
                f"Inspect `/workspace/repo`, fix the remaining problem, and ensure a "
                f"Draft PR is open."
            )

        state = await agent.ainvoke(
            {"messages": [{"role": "user", "content": prompt}]},
            config={"recursion_limit": 80},
        )
        last_result = state["structured_response"]
        if last_result.status in ("pr_opened", "pr_updated") and last_result.pr_number:
            return last_result

    return last_result or AgentRunResult(
        status="blocked",
        summary="Exhausted local retries without producing a valid PR.",
    )


async def worker_loop() -> None:
    print("[smithy] Worker started. Watching configured repositories...", flush=True)
    while True:
        defaults, enabled_repos = load_config()
        poll_seconds = defaults.get("poll_interval_seconds", 30)

        try:
            gh, token = await asyncio.to_thread(get_github_client)
            work = await asyncio.to_thread(fetch_next_work_item, gh, enabled_repos)
            if not work:
                await asyncio.sleep(poll_seconds)
                continue

            kind, repo, issue = work
            repo_cfg = enabled_repos[repo]
            print(
                f"[smithy] Claimed {kind} on {repo}#{issue.number}: {issue.title}",
                flush=True,
            )

            await asyncio.to_thread(
                update_issue_state,
                issue,
                add_labels=["agent-working"],
                remove_labels=["agent-ready", "agent-fix-ci"],
            )

            result = await run_agent_task(token, kind, repo, issue, repo_cfg)
            if result.status in ("pr_opened", "pr_updated") and result.pr_number:
                await asyncio.to_thread(
                    update_issue_state,
                    issue,
                    remove_labels=["agent-working"],
                )
                print(
                    f"[smithy] Completed {repo}#{issue.number} -> PR #"
                    f"{result.pr_number}",
                    flush=True,
                )
            else:
                await asyncio.to_thread(
                    update_issue_state,
                    issue,
                    add_labels=["agent-stuck"],
                    remove_labels=["agent-working"],
                    comment=f"🛑 **`smithy[bot]` got stuck** and stopped "
                            f"retrying.\n\n**Reason:** {result.summary}",
                )
                print(
                    f"[smithy] Stuck on {repo}#{issue.number}: {result.summary}",
                    flush=True,
                )

        except Exception as exc:
            print(f"[smithy error] {exc}", flush=True)
            await asyncio.sleep(poll_seconds)


if __name__ == "__main__":
    asyncio.run(worker_loop())
