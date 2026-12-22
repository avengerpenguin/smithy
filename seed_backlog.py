import argparse
import asyncio
import getpass
import os
from pathlib import Path
from typing import Any

import keyring
import yaml
from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from github import (
    Auth,
    Github,
    GithubIntegration,  # noqa: F401  (imported for test patching)
)
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

CONFIG_PATH = Path(os.getenv("SMITHY_CONFIG", "repos.yaml"))
GATEWAY_URL = os.getenv("GATEWAY_URL", "http://localhost:5276/v1")


class PlannedIssue(BaseModel):
    title: str = Field(description="Imperative, concise GitHub issue title")
    body: str = Field(
        description="Markdown body with Context, Files to Reference, and Acceptance Criteria"
    )
    estimated_lines: int = Field(description="Estimated diff size; must be <= 350")
    ready: bool = Field(
        description="True if unambiguous enough to label 'agent-ready' immediately"
    )


class BacklogPlan(BaseModel):
    issues: list[PlannedIssue]


SEEDER_PROMPT = """You are a technical lead decomposing rough goals into atomic GitHub issues for `smithy-ogg[bot]`.

Before outputting the plan:
1. Read `AGENTS.md` and inspect existing source and test files to learn the repo's exact patterns.
2. Slice the goals into small, independent vertical slices (strictly under 350 lines of diff each).
3. In each issue body, name the exact existing files/tests to follow and state deterministic acceptance criteria (e.g., exact `pytest` command).
"""


def get_github_client() -> Github:
    username = getpass.getuser()
    token = keyring.get_password("GITHUB_TOKEN", username)
    if not token:
        raise SystemExit(
            f"GitHub token not found in the macOS keychain for account {username!r}. "
            f"Add it with: security add-generic-password -a {username} -s GITHUB_TOKEN -w"
        )
    return Github(auth=Auth.Token(token))


def get_repo_config(repo_arg: str | None) -> tuple[str, dict[str, Any]]:
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    defaults = raw.get("defaults", {})
    repos = raw.get("repos", [])
    if not repos:
        raise SystemExit("No repositories defined in repos.yaml")

    target = repo_arg or next(
        (r["repo"] for r in repos if r.get("enabled")), repos[0]["repo"]
    )
    entry = next((r for r in repos if r["repo"] == target), {"repo": target})
    return target, {**defaults, **entry}


def create_single_issue(
    gh: Github, repo_name: str, title: str, body: str, ready: bool
) -> None:
    repo = gh.get_repo(repo_name)
    labels = ["agent-ready"] if ready else []
    issue = repo.create_issue(title=title, body=body, labels=labels)
    tag = " [agent-ready]" if ready else ""
    print(f"Created {repo_name}#{issue.number}{tag}: {issue.html_url}")


async def expand_goals_and_create(
    gh: Github,
    repo_name: str,
    repo_cfg: dict[str, Any],
    repo_path: str,
    goals: str,
    auto_label: bool,
) -> None:
    llm = ChatOpenAI(
        base_url=GATEWAY_URL,
        api_key="local-gateway",
        model=repo_cfg["model"],
        temperature=0.2,
    )
    agent = create_deep_agent(
        model=llm,
        backend=FilesystemBackend(root_dir=repo_path, virtual_mode=True),
        system_prompt=SEEDER_PROMPT,
        response_format=BacklogPlan,
    )

    state = await agent.ainvoke(
        {
            "messages": [
                {"role": "user", "content": f"Repo: {repo_name}\n\nGoals:\n{goals}"}
            ]
        }
    )
    plan: BacklogPlan = state["structured_response"]

    for item in plan.issues:
        apply_ready = auto_label and item.ready
        create_single_issue(gh, repo_name, item.title, item.body, ready=apply_ready)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Seed GitHub issues for smithy-ogg[bot]"
    )
    parser.add_argument(
        "-r",
        "--repo",
        help="Target owner/repo (defaults to first enabled repo in repos.yaml)",
    )
    parser.add_argument(
        "--ready", action="store_true", help="Apply 'agent-ready' label immediately"
    )

    # Mode 1: Direct single issue
    parser.add_argument(
        "-t", "--title", help="Create a single issue directly with this title"
    )
    parser.add_argument("-b", "--body", default="", help="Issue body for --title")

    # Mode 2: AI expansion of a rough bullet list
    parser.add_argument(
        "-g",
        "--goals",
        help="Rough bullet list to expand into multiple issues via local LLM",
    )
    parser.add_argument(
        "-f",
        "--goals-file",
        type=Path,
        help="Path to a markdown/text file of rough goals",
    )
    parser.add_argument(
        "--repo-path", default=".", help="Local checkout path for AI context inspection"
    )

    args = parser.parse_args()
    repo_name, repo_cfg = get_repo_config(args.repo)
    gh = get_github_client()

    if args.title:
        create_single_issue(gh, repo_name, args.title, args.body, ready=args.ready)
    elif args.goals or args.goals_file:
        goals_text = (
            args.goals_file.read_text(encoding="utf-8")
            if args.goals_file
            else args.goals
        )
        asyncio.run(
            expand_goals_and_create(
                gh, repo_name, repo_cfg, args.repo_path, goals_text, args.ready
            )
        )
    else:
        parser.error(
            "Provide either --title for a single issue or --goals / --goals-file to expand a list."
        )


if __name__ == "__main__":
    main()
