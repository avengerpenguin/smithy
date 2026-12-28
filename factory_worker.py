import asyncio
import json
import logging
import os
import shlex
import shutil
import sys
import tempfile
import traceback
from collections import Counter
from itertools import islice
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Any, Self

import yaml
from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, LocalShellBackend, StateBackend
from github import Auth, Github, GithubException, GithubIntegration
from github.Issue import Issue
from langchain.agents.middleware import wrap_tool_call
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, SecretStr

logger = logging.getLogger(__name__)

# --- Environment & Gateway Config ---
GATEWAY_URL = os.getenv("GATEWAY_URL", "http://host.docker.internal:5276/v1")
CONFIG_PATH = Path(os.getenv("SMITHY_CONFIG", "/app/repos.yaml"))
WORKSPACE_ROOT = Path("/workspace")
SECRET_DIR = Path("/run/secrets")


class AgentRunResult(BaseModel):
    status: str = Field(
        description="'pr_opened', 'pr_updated', 'decomposed', or 'blocked'"
    )
    pr_number: int | None = Field(
        default=None,
        description="The PR number created or updated",
    )
    branch_name: str | None = Field(default=None, description="Git branch name pushed")
    sub_issues: list[int] = Field(
        default_factory=list,
        description="Sub-issue numbers created when status is 'decomposed'",
    )
    summary: str = Field(
        description=(
            "Concise summary of changes and verification, including additional PRs or "
            "remaining follow-ups, or why smithy[bot] is blocked"
        ),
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


def _read_secret(name: str, default_filename: str) -> str:
    file_env_var = f"{name}_FILE"
    secret_path = Path(os.getenv(file_env_var, str(SECRET_DIR / default_filename)))
    try:
        secret = secret_path.read_text(encoding="utf-8").strip()
    except OSError, UnicodeError:
        raise SystemExit(
            f"Unable to read required {name} secret from {secret_path}"
        ) from None
    if not secret:
        raise SystemExit(f"Required {name} secret is empty: {secret_path}")
    return secret


def load_github_app_credentials() -> tuple[int, int, str]:
    app_id_text = _read_secret("GITHUB_APP_ID", "github_app_id")
    installation_id_text = _read_secret(
        "GITHUB_INSTALLATION_ID", "github_installation_id"
    )
    private_key = _read_secret("GITHUB_PRIVATE_KEY", "github_private_key")
    try:
        app_id = int(app_id_text)
    except ValueError:
        raise SystemExit("GITHUB_APP_ID secret must contain an integer") from None
    try:
        installation_id = int(installation_id_text)
    except ValueError:
        raise SystemExit(
            "GITHUB_INSTALLATION_ID secret must contain an integer"
        ) from None
    if app_id <= 0:
        raise SystemExit("GITHUB_APP_ID secret must contain a positive integer")
    if installation_id <= 0:
        raise SystemExit(
            "GITHUB_INSTALLATION_ID secret must contain a positive integer"
        )
    return app_id, installation_id, private_key


def get_github_client() -> tuple[Github, str]:
    """Authenticate as smithy[bot] and return both the PyGithub client and raw
    installation token."""
    app_id, installation_id, private_key = load_github_app_credentials()
    app_auth = Auth.AppAuth(app_id, private_key)
    integration = GithubIntegration(auth=app_auth)
    gh = integration.get_github_for_installation(installation_id)
    token = integration.get_access_token(installation_id).token
    return gh, token


def preflight_repo_ready(gh: Github, repo_full_name: str) -> tuple[bool, str]:
    """Ensure AGENTS.md and scripts/verify_agent.sh exist on the default branch."""
    repo = gh.get_repo(repo_full_name)
    for required_file in ("AGENTS.md", "scripts/verify_agent.sh"):
        try:
            repo.get_contents(required_file)
        except GithubException:
            return False, (
                f"Missing required onboarding file `{required_file}` on default branch."
            )
    return True, "ok"


def _open_pr_needs_attention(pr: Any) -> bool:
    """Return True when a bot-authored open PR has failing checks, conflicts,
    or an outstanding change request."""
    try:
        commits = list(pr.get_commits())
        if commits:
            for check_run in commits[-1].get_check_runs():
                if check_run.status == "completed" and check_run.conclusion in (
                    "failure",
                    "timed_out",
                    "cancelled",
                    "action_required",
                ):
                    return True
        if pr.mergeable_state == "dirty":
            return True
        for review in pr.get_reviews():
            if review.state == "CHANGES_REQUESTED":
                return True
    except GithubException:
        return False
    return False


def fetch_next_work_item(
    gh: Github,
    enabled_repos: dict[str, dict[str, Any]],
) -> tuple[str, str, Issue] | None:
    """Query all enabled repos in one Search API call per priority tier.

    Bot-authored open PRs needing attention (failing checks, conflicts, or
    requested changes) outrank labelled CI fixes and new issues.
    """
    if not enabled_repos:
        return None

    repo_qualifiers = " ".join(f"repo:{r}" for r in enabled_repos)

    # Tier 1: open PRs authored by the bot that need attention.
    try:
        login = gh.get_user().login
    except GithubException:
        login = None
    if isinstance(login, str) and login:
        query = f"is:open is:pr author:{login} {repo_qualifiers}"
        for issue in islice(
            gh.search_issues(query=query, sort="updated", order="asc"), 5
        ):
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
            try:
                pr = issue.as_pull_request()
            except GithubException:
                continue
            if _open_pr_needs_attention(pr):
                return "open_pr", repo_full, issue

    for kind, label in [("ci_fix", "agent-fix-ci"), ("new_issue", "agent-ready")]:
        query = f"is:open label:{label} {repo_qualifiers}"
        issues = gh.search_issues(query=query, sort="updated", order="asc")
        for issue in islice(issues, 5):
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
    max_lines = min(repo_cfg.get("max_diff_lines", 350), 350)
    return f"""You are `smithy[bot]`, an autonomous software engineering agent
    operating inside an isolated Docker workspace for `{repo}`.

Shell commands and file tools share the physical container filesystem. Shell commands run
with `{WORKSPACE_ROOT}` as their working directory; use absolute paths such as
`{WORKSPACE_ROOT}/repo/AGENTS.md` or paths relative to `{WORKSPACE_ROOT}`. The checkout
for this task is already prepared at `{WORKSPACE_ROOT}/repo` before you start. For
`read_file`, pass the `file_path` argument (not `path`).

GitHub CLI (`gh`) and HTTPS Git authentication are preconfigured in the image. Shell
subprocesses receive the task's `GH_TOKEN` at runtime. Never run interactive login,
print credentials, or include credentials in command arguments or remote URLs.

Persistent memory is stored at `{WORKSPACE_ROOT}/memories`, backed by the host's
`./.memories` directory. Read `{WORKSPACE_ROOT}/memories/AGENTS.md` and any relevant
additional notes; the memory index is loaded into your context automatically. If the
memory index does not yet exist, continue without it and create it when saving a
durable lesson. Save concise, repository-labelled reusable lessons there, not in the
disposable checkout. Verify memories against the current repository instructions,
which take precedence. Before returning your final result, decide whether this task
produced a reusable lesson. If it did, use the file tools to write or update a concise
repository-labelled note under `{WORKSPACE_ROOT}/memories` and update its index
(`AGENTS.md`); preserve existing notes rather than replacing unrelated content. Do not
claim a lesson was saved unless the write succeeded. Never save credentials, secrets, or transient logs.

HARD GUARDRAILS:
1. Read `AGENTS.md` in the repository root first and follow all repo-specific
conventions.
2. NEVER modify or delete existing files under `tests/`. You may only add new test
files.
3. NEVER modify protected paths: {protected}.
4. Keep each PR's complete diff against its intended base strictly under {max_lines}
   changed lines (additions plus deletions), including tests and documentation. The
   stricter repository/CI limit wins over worker configuration; this repository's
   policy is under 350 changed lines even when `repos.yaml` is higher. Measure the
   whole PR diff, not just the latest commit or net line change.
5. If work is oversized, preserve it and apply “tidy first”: separate
   behavior-preserving cleanup from functional changes, then divide functionality
   into cohesive, tested vertical slices that create genuinely smaller PR diffs—not
   merely more commits. Prefer independent PRs; document dependencies and verify
   each against its own intended base. Do not weaken gates, auto-merge, or force-push
   over others' work. Use `Refs #<number>` for partial slices and reserve
   `Closes #<number>` for the PR that completes the entire issue. Include additional
   PRs and remaining work in the summary while retaining the primary `pr_number`.
6. Assess the task's blast radius before writing code. If the issue requires
   creating a new subsystem AND wiring it in, touches more than 3 files, or would
   exceed {max_lines} changed lines, do NOT write code. Instead create 2-4 small
   sequential sub-issues with `gh issue create`: apply `--label agent-ready` only
   to the first sub-issue so dependent slices don't race, and note
   `Part of #<parent>` and `Depends on #<prev>` in the bodies. Comment the list of
   sub-issues on the parent issue, then return `status='decomposed'` with
   `sub_issues` set to the new issue numbers.
7. Before pushing any commit, you MUST run `./scripts/verify_agent.sh` (and
`pre-commit run --all-files` if `.pre-commit-config.yaml` exists) and ensure it exits 0.
8. Always open PRs as **Draft PRs** linked to the issue. Use closing keywords only
when that PR completes the issue. Never
push directly to `main`.
"""


def _run_checkout_command(
    backend: LocalShellBackend,
    operation: str,
    command: str,
    token: str,
) -> None:
    result = backend.execute(command)
    if result.exit_code == 0:
        return

    output = str(result.output).replace(token, "[REDACTED]").strip()[:1000]
    details = f" details={output}" if output else ""
    raise RuntimeError(
        f"Repository preparation failed: operation={operation} "
        f"exit_code={result.exit_code}{details}"
    )


def prepare_repository_checkout(
    backend: LocalShellBackend,
    repo: str,
    kind: str,
    issue_number: int,
    token: str,
) -> None:
    """Clone, install hooks, and, for CI work, check out the requested pull request."""
    checkout_path = WORKSPACE_ROOT / "repo"
    print(f"[smithy] Preparing checkout for {repo}", file=sys.stderr, flush=True)
    clone_command = (
        "gh repo clone " + shlex.quote(repo) + " " + shlex.quote(str(checkout_path))
    )
    _run_checkout_command(backend, "clone", clone_command, token)
    install_command = f"cd {shlex.quote(str(checkout_path))} && pre-commit install"
    _run_checkout_command(backend, "pre_commit_install", install_command, token)

    if kind in ("ci_fix", "open_pr"):
        checkout_command = (
            f"cd {shlex.quote(str(checkout_path))} && gh pr checkout {issue_number} "
            f"--repo {shlex.quote(repo)}"
        )
        _run_checkout_command(backend, "pull_request_checkout", checkout_command, token)


class _ProgressRedactor:
    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.pending = ""

    def write(self, text: str, *, final: bool = False) -> None:
        buffered = self.pending + text
        if self.secret:
            buffered = buffered.replace(self.secret, "[REDACTED]")
        if final or not self.secret:
            safe_length = len(buffered)
        else:
            safe_length = len(buffered)
            for overlap in range(min(len(self.secret) - 1, len(buffered)), 0, -1):
                if buffered.endswith(self.secret[:overlap]):
                    safe_length -= overlap
                    break
        safe_text = buffered[:safe_length]
        self.pending = buffered[safe_length:]
        if final:
            safe_text += self.pending
            self.pending = ""
        if safe_text:
            print(safe_text, file=sys.stderr, end="", flush=True)


def _message_text(message: Any) -> str:
    parts: list[str] = []
    content = getattr(message, "content", "")
    blocks = content if isinstance(content, list) else [content]
    for block in blocks:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            text = block.get("text") or block.get("reasoning") or block.get("summary")
            if text:
                label = (
                    "thinking" if block.get("type") in ("reasoning", "thinking") else ""
                )
                parts.append(f"[{label}] {text}" if label else str(text))

    for source in (message, getattr(message, "additional_kwargs", {})):
        if isinstance(source, dict):
            reasoning = next(
                (
                    source[key]
                    for key in ("reasoning", "reasoning_content", "thinking")
                    if source.get(key)
                ),
                None,
            )
        else:
            reasoning = next(
                (
                    getattr(source, key, None)
                    for key in ("reasoning", "reasoning_content", "thinking")
                    if getattr(source, key, None)
                ),
                None,
            )
        if reasoning:
            parts.append(f"[thinking] {reasoning}")
    return "".join(str(part) for part in parts)


def _iter_update_messages(value: Any):
    if isinstance(value, dict):
        messages = value.get("messages")
        if isinstance(messages, (list, tuple)):
            yield from messages
            return
        for child in value.values():
            yield from _iter_update_messages(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_update_messages(child)


TRACE_MAX_CHARS = 300


def _truncate_trace(text: str, limit: int = TRACE_MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}… [truncated {len(text) - limit} chars]"


def _format_tool_call(call: Any) -> str:
    if isinstance(call, dict):
        name = call.get("name", "unknown")
        arguments = call.get("args", call.get("arguments", {}))
    else:
        name = getattr(call, "name", "unknown")
        arguments = getattr(call, "args", getattr(call, "arguments", {}))
    rendered_args = json.dumps(arguments, ensure_ascii=False, default=str)
    return f"[smithy] tool call: {name} {_truncate_trace(rendered_args)}\n"


class _FailureLog:
    def __init__(self, number: int, token: str) -> None:
        self._secret = json.dumps(token)[1:-1]
        self._file = None
        self.path: Path | None = None
        self.keep = False
        directory = Path(
            os.getenv("SMITHY_FAILURE_LOG_DIR") or WORKSPACE_ROOT / "failure_logs"
        )
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._file = tempfile.NamedTemporaryFile(  # noqa: SIM115 - closed in __exit__
                mode="w",
                encoding="utf-8",
                buffering=1,
                delete=False,
                dir=directory,
                prefix=f"smithy-{number}-",
                suffix=".jsonl",
            )
            self.path = Path(self._file.name)
        except OSError:
            logger.warning("[smithy] Could not open diagnostic log in %s", directory)

    def __enter__(self) -> Self:
        return self

    @staticmethod
    def _serialize(value: Any) -> Any:
        if isinstance(value, BaseModel):
            return value.model_dump(warnings=False)
        if isinstance(value, SimpleNamespace):
            return vars(value)
        if isinstance(value, BaseException):
            return "".join(traceback.format_exception(value))
        return str(value)

    def record(self, event: str, **fields: Any) -> None:
        if self._file is None:
            return
        try:
            line = json.dumps({"event": event, **fields}, default=self._serialize)
            if self._secret:
                line = line.replace(self._secret, "[REDACTED]")
            self._file.write(line + "\n")
        except Exception:  # noqa: BLE001 - diagnostics must not interrupt the agent
            logger.warning(
                "[smithy] Could not record %s in diagnostic log %s", event, self.path
            )

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._file is None or self.path is None:
            return
        if exc is not None:
            self.keep = True
            self.record("exception", traceback=exc)
        try:
            self._file.close()
        except OSError:
            logger.warning("[smithy] Could not close diagnostic log %s", self.path)
        if self.keep:
            logger.warning("[smithy] Retained diagnostic log: %s", self.path)
        else:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                logger.warning("[smithy] Could not remove diagnostic log %s", self.path)


async def stream_agent(
    agent: Any,
    prompt: str,
    token: str,
    *,
    failure_log: _FailureLog | None = None,
    attempt: int = 1,
) -> dict[str, Any]:
    """Stream agent activity to stderr and return the final root graph state."""
    redactor = _ProgressRedactor(token)
    state: dict[str, Any] | None = None
    active_message: tuple[Any, Any] | None = None
    async for namespace, mode, chunk in agent.astream(
        {"messages": [{"role": "user", "content": prompt}]},
        config={"recursion_limit": 200},
        stream_mode=["messages", "updates", "values"],
        subgraphs=True,
    ):
        if failure_log is not None:
            failure_log.record(
                "stream", attempt=attempt, namespace=namespace, mode=mode, data=chunk
            )
        if mode == "messages":
            message, metadata = chunk
            text = _message_text(message)
            if text:
                node = metadata.get("langgraph_node", "agent")
                message_key = (namespace, node)
                if active_message != message_key:
                    if active_message is not None:
                        redactor.write("\n")
                    redactor.write(f"[smithy] {node}: ")
                    active_message = message_key
                redactor.write(text)
        elif mode == "updates":
            if active_message is not None:
                redactor.write("\n")
                active_message = None
            for message in _iter_update_messages(chunk):
                for call in getattr(message, "tool_calls", ()) or ():
                    redactor.write(_format_tool_call(call))
                if getattr(message, "type", None) == "tool":
                    name = getattr(message, "name", "tool")
                    result_text = _truncate_trace(_message_text(message))
                    redactor.write(f"[smithy] tool result ({name}): {result_text}\n")
        elif mode == "values" and not namespace:
            state = chunk

    if active_message is not None:
        redactor.write("\n")
    redactor.write("", final=True)
    if state is None:
        raise RuntimeError("Agent stream completed without a final root state")
    return state


@wrap_tool_call
async def normalize_file_path_args(request, handler):
    """Map 'path' -> 'file_path' so 3-bit local models never trip on deepagents file tool schemas."""
    if request.tool_call["name"] in ("read_file", "write_file", "edit_file"):
        args = dict(request.tool_call["args"])
        if "path" in args and "file_path" not in args:
            args["file_path"] = args.pop("path")
            request = request.override(tool_call={**request.tool_call, "args": args})
    return await handler(request)


def make_loop_breaker(max_identical_calls: int = 4):
    seen_calls: Counter[str] = Counter()

    @wrap_tool_call
    async def break_tool_loops(request, handler):
        sig = f"{request.tool_call['name']}:{hash(str(request.tool_call['args']))}"
        seen_calls[sig] += 1
        if seen_calls[sig] > max_identical_calls:
            raise RuntimeError(
                f"Circuit breaker: agent repeated identical call to `{request.tool_call['name']}` "
                f"more than {max_identical_calls} times."
            )
        return await handler(request)

    return break_tool_loops


async def run_agent_task(
    token: str,
    kind: str,
    repo: str,
    issue: Issue,
    repo_cfg: dict[str, Any],
) -> AgentRunResult:
    max_tokens = repo_cfg.get("max_tokens")
    if max_tokens is not None and (
        isinstance(max_tokens, bool)
        or not isinstance(max_tokens, int)
        or max_tokens <= 0
    ):
        raise ValueError("max_tokens must be a positive integer or null")

    repo_dir = WORKSPACE_ROOT / "repo"
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    memory_dir = WORKSPACE_ROOT / "memories"
    memory_dir.mkdir(parents=True, exist_ok=True)
    if repo_dir.exists():
        shutil.rmtree(repo_dir)

    backend = LocalShellBackend(
        root_dir=str(WORKSPACE_ROOT),
        virtual_mode=False,
        env={
            "GH_TOKEN": token,
            "GH_PROMPT_DISABLED": "1",
            "GIT_TERMINAL_PROMPT": "0",
        },
        inherit_env=True,
    )
    number = issue.number
    checkout_path = WORKSPACE_ROOT / "repo"
    await asyncio.to_thread(
        prepare_repository_checkout, backend, repo, kind, number, token
    )

    model_kwargs: dict[str, Any] = {}
    if max_tokens is not None:
        model_kwargs["max_tokens"] = max_tokens

    llm = ChatOpenAI(
        base_url=GATEWAY_URL,
        api_key=SecretStr("local-gateway"),
        model=repo_cfg["model"],
        temperature=0.1,
        timeout=3600,
        **model_kwargs,
    )

    system_prompt = build_system_prompt(repo, repo_cfg)
    agent = create_deep_agent(
        model=llm,
        middleware=[normalize_file_path_args, make_loop_breaker()],
        backend=CompositeBackend(
            default=backend,
            routes={
                "/conversation_history/": StateBackend(),
                "/large_tool_results/": StateBackend(),
            },
        ),
        memory=[str(memory_dir / "AGENTS.md")],
        skills=[str(memory_dir / "skills")],
        system_prompt=system_prompt,
        response_format=AgentRunResult,
    )

    verification_steps = (
        f"After each push, including the initial PR push, get the current head SHA with "
        f"`gh pr view {number} --repo {repo} --json headRefOid --jq .headRefOid`, then "
        f"watch checks using `gh pr checks {number} --repo {repo} --watch --interval 10`. "
        f"Use `gh run list --repo {repo} --commit <head-sha>` to confirm runs belong to "
        f"that exact head; allow delayed registration and recheck the PR head before "
        f"completion. Inspect failed runs with `gh run view <run-id> --repo {repo} "
        f"--log-failed`, fix the cause, rerun local verification, push, and watch again. "
        f"Limit work to three watch/repair cycles. Pending, missing, stale, timed-out, "
        f"or inaccessible checks are unverified: keep investigating or report blocked, "
        f"never success."
    )

    if kind == "new_issue":
        task_prompt = (
            f"Implement GitHub Issue #{number} in `{repo}`: {issue.title}\n\n"
            f"Issue Description:\n{issue.body or '(no description)'}\n\n"
            f"The repository is already cloned at `{checkout_path}`.\n"
            f"Steps:\n"
            f"1. Read `{checkout_path}/AGENTS.md` using `read_file` with the "
            f"`file_path` argument, then follow its instructions.\n"
            f"2. Create and checkout branch `agent/issue-{number}` in `{checkout_path}`.\n"
            f"3. Implement the change and add unit tests.\n"
            f"4. Run `./scripts/verify_agent.sh` and fix any failures.\n"
            f"5. Push `agent/issue-{number}` and open a Draft PR with `gh pr create "
            f"--draft`, linking the issue. Use `Closes #{number}` only if this PR "
            f"completes the full issue; otherwise use `Refs #{number}` and describe "
            f"the remaining slices.\n"
            f"6. {verification_steps}"
        )
    elif kind == "open_pr":
        task_prompt = (
            f"Your open Pull Request #{number} in `{repo}` needs attention: "
            f"{issue.title}\n\n"
            f"The repository is already cloned at `{checkout_path}` with PR #{number} "
            f"checked out.\n"
            f"Steps:\n"
            f"1. Read `{checkout_path}/AGENTS.md` using `read_file` with the "
            f"`file_path` argument, then follow its instructions.\n"
            f"2. Diagnose the problem: inspect failing checks with "
            f"`gh pr checks {number} --repo {repo}` (and `gh run view <run-id> "
            f"--repo {repo} --log-failed` for failed workflow runs), check for "
            f"merge conflicts with `gh pr view {number} --repo {repo} --json "
            f"mergeable,mergeableState`, and read any requested changes with "
            f"`gh pr view {number} --repo {repo} --json reviews,comments`.\n"
            f"3. Fix the root cause: if checks fail, fix the code; if the PR has "
            f"conflicts, rebase onto `origin/main` and resolve them; if reviewers "
            f"requested changes, address each comment. Verify locally with "
            f"`./scripts/verify_agent.sh`.\n"
            f"4. Push the updated commits to the existing PR branch with "
            f"`git push --force-with-lease` when the history was rewritten, or a "
            f"plain `git push` otherwise. Do not open a new PR.\n"
            f"5. {verification_steps}"
        )
    else:
        task_prompt = (
            f"CI failed on Pull Request #{number} in `{repo}`: {issue.title}\n\n"
            f"The repository is already cloned at `{checkout_path}` with PR #{number} "
            f"checked out.\n"
            f"Steps:\n"
            f"1. Read `{checkout_path}/AGENTS.md` using `read_file` with the "
            f"`file_path` argument, then follow its instructions.\n"
            f"2. Inspect failing checks with `gh pr checks {number} --repo {repo}`. "
            f"For failed workflow runs, inspect the logs with `gh run view <run-id> "
            f"--repo {repo} --log-failed`.\n"
            f"3. Fix the root cause, verify locally with `./scripts/verify_agent.sh`, "
            f"and push the updated commit.\n"
            f"4. {verification_steps}"
        )

    task_prompt += (
        "\nBefore returning your final result, save concise, repository-labelled "
        "reusable lessons produced by this task to `/workspace/memories/AGENTS.md` "
        "or a concise note indexed there; update its index when adding a separate "
        "note. Preserve existing notes and never save credentials, secrets, or "
        "transient logs."
    )

    max_retries = repo_cfg.get("max_local_retries", 3)
    with _FailureLog(number, token) as failure_log:
        failure_log.record(
            "task_started",
            kind=kind,
            repo=repo,
            issue=number,
            model=repo_cfg["model"],
            max_tokens=max_tokens,
            max_attempts=max_retries,
            system_prompt=system_prompt,
            response_schema=AgentRunResult.model_json_schema(),
        )
        return await _run_agent_attempts(
            agent, task_prompt, token, kind, repo, number, max_retries, failure_log
        )


async def _run_agent_attempts(
    agent: Any,
    task_prompt: str,
    token: str,
    kind: str,
    repo: str,
    number: int,
    max_retries: int,
    failure_log: _FailureLog,
) -> AgentRunResult:
    last_result: AgentRunResult | None = None
    last_result_was_missing = False

    for attempt in range(1, max_retries + 1):
        prompt = task_prompt
        if last_result is not None:
            prompt += (
                f"\n\nPrevious local attempt {attempt - 1} did not finish cleanly "
                f"(status={last_result.status}, summary={last_result.summary}). "
                f"Resume in the existing `/workspace/repo` checkout, preserve local "
                f"changes, and do not delete or reclone it. Fix the remaining problem "
                f"and ensure a Draft PR is open."
            )
            if last_result_was_missing:
                prompt += (
                    " The previous attempt did not return the required structured "
                    "result. Return a valid structured response; missing output is "
                    "not success."
                )

        failure_log.record("attempt_started", attempt=attempt, prompt=prompt)
        state = await stream_agent(
            agent, prompt, token, failure_log=failure_log, attempt=attempt
        )
        last_result = state.get("structured_response")
        last_result_was_missing = last_result is None
        if last_result is None:
            logger.warning(
                "[smithy] Missing structured response kind=%s repo=%s issue=%s "
                "attempt=%s/%s",
                kind,
                repo,
                number,
                attempt,
                max_retries,
            )
            last_result = AgentRunResult(
                status="blocked",
                summary="Agent did not return the required structured result.",
            )
        failure_log.record(
            "attempt_finished",
            attempt=attempt,
            result=last_result,
            missing_structured_response=last_result_was_missing,
        )
        if last_result.status in ("pr_opened", "pr_updated") and last_result.pr_number:
            return last_result
        if last_result.status == "decomposed":
            return last_result

    result = last_result or AgentRunResult(
        status="blocked",
        summary="Exhausted local retries without producing a valid PR.",
    )
    failure_log.record("retries_exhausted", result=result)
    failure_log.keep = True
    if failure_log.path is not None:
        result.summary += f"\n\nDiagnostic log: `{failure_log.path.name}`. See worker logs for its location."
    return result


async def worker_loop() -> None:
    print("[smithy] Worker started. Watching configured repositories...", flush=True)
    while True:
        poll_seconds = 30
        phase = "loading configuration"
        try:
            defaults, enabled_repos = load_config()
            poll_seconds = defaults.get("poll_interval_seconds", poll_seconds)

            phase = "GitHub authentication"
            gh, token = await asyncio.to_thread(get_github_client)

            phase = "work-item search"
            work = await asyncio.to_thread(fetch_next_work_item, gh, enabled_repos)
            if not work:
                phase = "idle wait"
                await asyncio.sleep(poll_seconds)
                continue

            kind, repo, issue = work
            repo_cfg = enabled_repos[repo]
            work_item = f"{kind} on {repo}#{issue.number}"
            print(
                f"[smithy] Claimed {kind} on {repo}#{issue.number}: {issue.title}",
                flush=True,
            )

            phase = f"marking {work_item} as working"
            await asyncio.to_thread(
                update_issue_state,
                issue,
                add_labels=["agent-working"],
                remove_labels=["agent-ready", "agent-fix-ci"],
            )

            phase = f"running {work_item}"
            result = await run_agent_task(token, kind, repo, issue, repo_cfg)
            if result.status in ("pr_opened", "pr_updated") and result.pr_number:
                phase = f"updating {work_item} after agent completion"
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
            elif result.status == "decomposed":
                phase = f"decomposing {work_item} into sub-issues"
                links = "\n".join(f"- #{n}" for n in result.sub_issues)
                await asyncio.to_thread(
                    update_issue_state,
                    issue,
                    add_labels=["agent-epic"],
                    remove_labels=["agent-working"],
                    comment=(
                        f"🧩 **`smithy-ogg[bot]` decomposed this issue** into "
                        f"sequential sub-issues:\n\n{links}\n\n"
                        f"{result.summary}"
                    ),
                )
                print(
                    f"[smithy] Decomposed {repo}#{issue.number} -> sub-issues "
                    f"{result.sub_issues}",
                    flush=True,
                )
            else:
                phase = f"marking {work_item} as stuck"
                await asyncio.to_thread(
                    update_issue_state,
                    issue,
                    add_labels=["agent-stuck"],
                    remove_labels=["agent-working"],
                    comment=f"🛑 **`smithy-ogg[bot]` got stuck** and stopped "
                    f"retrying.\n\n**Reason:** {result.summary}",
                )
                print(
                    f"[smithy] Stuck on {repo}#{issue.number}: {result.summary}",
                    flush=True,
                )

        except Exception:
            logger.exception("[smithy error] phase=%s", phase)
            await asyncio.sleep(poll_seconds)


if __name__ == "__main__":
    asyncio.run(worker_loop())
